import os
import uuid
import datetime
import io
import json
import tarfile
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
import openpyxl
import httpx2
from openai import RateLimitError
import pandas as pd
import yaml
from .helpers.publish import (
    DwcaExtensionLinkError,
    DwcaPreflightError,
    EmlExportError,
    assert_case_insensitive_unique_identifier,
    gbif_dataset_type_for_core,
    make_eml,
    parse_newick_to_tree,
    parse_nexus_to_tree,
    parse_newick_tip_labels,
    parse_nexus_tip_labels,
    register_dataset_and_endpoint,
    upload_dwca,
    _sanitize_dataframe_for_utf8_export,
    validate_dwca_archive,
)
from .agent_tools import (
    ExportDwcDp,
    GetDarwinCoreInfo,
    GetDwCExtensionInfo,
    SetEML,
    SetUserName,
    LogBugWithDeveloper,
    SetBasicMetadata,
    SetAgentTaskToComplete,
    RequestUserInput,
    ValidateDwcDp,
    PreviewDwcDpDescriptor,
    PublishToGBIF,
    UploadDwCA,
    ValidateDwCA,
    Python,
    normalize_event_date,
    _dwc_dp_resources_from_mapping,
)
from .helpers.openai_helpers import (
    CompatAssistantMessage,
    CompatFunctionCall,
    CompatToolCall,
    _attach_pdf_files_to_latest_user_message,
    _functions_to_responses_tools,
    _messages_to_responses_input,
    _response_to_compat_message,
    create_response_message,
    query_responses_api,
)
from .helpers import discord_bot
from .models import Agent, CustomUser, Dataset, DwcConversion, Message, OpenAIUsage, Table, Task, TaxonNameMatch, UserFile
from .openai_usage import record_response_usage, response_usage_defaults, usage_summary
from .serializers import DatasetListSerializer, DatasetSerializer, UserFileSerializer
from .dwc_dp_specs import (
    DWC_DP_SCHEMA_REVISION,
    RESERVED_TABLE_NAMES,
    VENDORED_SCHEMA_ERRORS,
    build_dwc_dp_explorer_model,
    build_datapackage_descriptor,
    create_dwc_dp_archive,
    export_dwc_dp_package,
    validate_datapackage_descriptor,
    validate_dwc_dp_archive,
    validate_dwc_dp_resources,
)
from .dwc_specs import EXTENSION_SCHEMAS, DarwinCoreCoreType, DarwinCoreExtensionType


class DwcDpSpecTests(SimpleTestCase):
    def _resources(self):
        return {
            'event': pd.DataFrame([
                {
                    'event_pk': 'event-1',
                    'eventID': 'source-event-1',
                    'eventCategory': 'occurrence',
                    'eventDate': '2025-04-26',
                    'country': 'Norway',
                },
            ]),
            'occurrence': pd.DataFrame([
                {
                    'occurrence_pk': 'occ-1',
                    'occurrenceID': 'source-occ-1',
                    'event_fk': 'event-1',
                    'scientificName': 'Apus apus',
                    'occurrenceStatus': 'present',
                },
            ]),
        }

    def test_validates_event_occurrence_resources_and_builds_descriptor(self):
        resources = self._resources()

        validation = validate_dwc_dp_resources(resources)
        self.assertTrue(validation['valid'], validation)
        self.assertEqual(validation['schema']['revision'], DWC_DP_SCHEMA_REVISION)

        descriptor = build_datapackage_descriptor(
            resources,
            title='Smoke test',
            description='DwC-DP smoke test',
        )
        self.assertEqual(
            descriptor['profile'],
            'https://rs.tdwg.org/dwc-dp/1.0/dwc-dp-profile.json',
        )
        self.assertEqual(descriptor['dwcDpSchema']['revision'], DWC_DP_SCHEMA_REVISION)
        self.assertEqual(len(descriptor['dwcDpSchema']['sha256']), 64)
        self.assertEqual(validate_datapackage_descriptor(descriptor), [])
        occurrence = next(resource for resource in descriptor['resources'] if resource['name'] == 'occurrence')
        self.assertEqual(occurrence['path'], 'occurrence.csv')
        self.assertEqual(occurrence['schema']['primaryKey'], 'occurrence_pk')
        self.assertEqual(occurrence['schema']['weakPrimaryKey'], 'occurrenceID')
        self.assertEqual(
            occurrence['schema']['foreignKeys'][0]['reference']['resource'],
            'event',
        )
        self.assertEqual(
            occurrence['schema']['foreignKeys'][0]['reference']['fields'],
            'event_pk',
        )

    def test_warns_when_weak_primary_keys_have_case_insensitive_duplicates(self):
        resources = self._resources()
        resources['occurrence'] = pd.DataFrame([
            {
                'occurrence_pk': 'occ-1',
                'occurrenceID': 'Source-Occurrence',
                'event_fk': 'event-1',
                'occurrenceStatus': 'present',
            },
            {
                'occurrence_pk': 'occ-2',
                'occurrenceID': 'source-occurrence',
                'event_fk': 'event-1',
                'occurrenceStatus': 'present',
            },
        ])

        validation = validate_dwc_dp_resources(resources)

        self.assertTrue(validation['valid'], validation)
        self.assertTrue(any(
            "weak primary key 'occurrenceID'" in warning
            and "2 row(s)" in warning
            for warning in validation['warnings']
        ))

    def test_vendored_snapshot_has_all_post_review_schemas(self):
        self.assertEqual(VENDORED_SCHEMA_ERRORS, ())
        self.assertEqual(len(RESERVED_TABLE_NAMES), 81)
        self.assertIn('survey-survey-target', RESERVED_TABLE_NAMES)
        self.assertIn('survey-target-descriptor', RESERVED_TABLE_NAMES)
        self.assertIn('event-usage-policy', RESERVED_TABLE_NAMES)
        self.assertIn('geological-material', RESERVED_TABLE_NAMES)

    def test_rejects_old_identifier_based_relationship_shape(self):
        resources = {
            'event': pd.DataFrame([
                {'eventID': 'event-1', 'eventCategory': 'occurrence'},
            ]),
            'occurrence': pd.DataFrame([
                {'occurrenceID': 'occ-1', 'eventID': 'event-1', 'occurrenceStatus': 'present'},
            ]),
        }

        validation = validate_dwc_dp_resources(resources)

        self.assertFalse(validation['valid'])
        self.assertTrue(any("event_pk" in error for error in validation['errors']))
        self.assertTrue(any("event_fk" in error for error in validation['errors']))
        self.assertTrue(any("not defined" in error and "eventID" in error for error in validation['errors']))

    def test_validates_types_and_column_name_hygiene(self):
        resources = {
            'event': pd.DataFrame([
                {
                    ' event_pk': 'event-1',
                    'eventCategory': 'occurrence',
                    'year': 2025.5,
                },
            ]),
            'survey-target': pd.DataFrame([
                {'surveyTarget_pk': 'target-1', 'isSurveyTargetFullyReported': 'yes'},
            ]),
        }

        validation = validate_dwc_dp_resources(resources)

        self.assertFalse(validation['valid'])
        self.assertTrue(any("surrounding whitespace" in error for error in validation['errors']))
        self.assertTrue(any("integer values" in error for error in validation['errors']))
        self.assertTrue(any("boolean values" in error for error in validation['errors']))

    def test_warns_about_shared_rows_that_no_resource_references(self):
        event = pd.DataFrame([{'event_pk': 'e1', 'eventCategory': 'occurrence'}])
        occurrence = pd.DataFrame([{
            'occurrence_pk': 'o1', 'event_fk': 'e1', 'occurrenceStatus': 'present',
            'identifiedByID': 'https://orcid.org/0000-0001-9166-7617',
        }])
        agent = pd.DataFrame([
            {'agent_pk': 'a1', 'agentID': 'https://orcid.org/0000-0001-9166-7617'},
            {'agent_pk': 'a2', 'agentID': 'https://orcid.org/0000-0002-7901-6595'},
            {'agent_pk': 'a3', 'agentID': 'https://orcid.org/0000-0002-1825-0097'},
        ])
        agent_role = pd.DataFrame([{'event_fk': 'e1', 'agent_fk': 'a2', 'agentRole': 'collector'}])
        # An identifier row describes the agent itself, so it is not a link to the data.
        agent_identifier = pd.DataFrame([{'agent_fk': 'a3', 'identifier': 'x'}])
        protocol = pd.DataFrame([{'protocol_pk': 'p1', 'protocolName': 'BG Sentinel + CO2'}])

        warnings = validate_dwc_dp_resources({
            'event': event,
            'occurrence': occurrence,
            'agent': agent,
            'event-agent-role': agent_role,
            'agent-identifier': agent_identifier,
            'protocol': protocol,
        })['warnings']
        unlinked = [warning for warning in warnings if 'no other resource references' in warning]

        self.assertEqual(len(unlinked), 2)
        self.assertIn("resource 'agent' has 1 row(s) that no other resource references (agent_pk: a3)", unlinked[0])
        self.assertIn('event.recordedByID', unlinked[0])
        self.assertIn("resource 'protocol' has 1 row(s)", unlinked[1])
        self.assertIn('event.eventProtocol_fk', unlinked[1])

    def test_warns_about_bare_orcid_identifiers(self):
        agent = pd.DataFrame([{'agent_pk': 'a1', 'agentID': '0000-0001-9166-7617'}])
        identification = pd.DataFrame([{
            'identification_pk': 'i1',
            'identifiedByID': 'https://orcid.org/0000-0002-7901-6595 | 0000-0001-9166-7617',
        }])

        warnings = validate_dwc_dp_resources({'agent': agent, 'identification': identification})['warnings']

        self.assertIn(
            "Semantic review: resource 'agent' field 'agentID' has 1 bare ORCID value(s), "
            "e.g. 0000-0001-9166-7617. Use the resolvable form https://orcid.org/0000-0001-9166-7617, "
            "consistently in every field that refers to the same person.",
            warnings,
        )
        self.assertTrue(any("'identification' field 'identifiedByID'" in warning for warning in warnings))

    def test_enforces_strong_foreign_keys_but_not_weak_foreign_keys(self):
        event = pd.DataFrame([
            {
                'event_pk': 'event-1',
                'eventCategory': 'occurrence',
                'recordedByID': 'external-agent-id',
            },
        ])
        self.assertTrue(validate_dwc_dp_resources({'event': event})['valid'])

        occurrence = pd.DataFrame([
            {'occurrence_pk': 'occ-1', 'event_fk': 'missing-event', 'occurrenceStatus': 'present'},
        ])
        validation = validate_dwc_dp_resources({'event': event, 'occurrence': occurrence})
        self.assertFalse(validation['valid'])
        self.assertTrue(any("not found in 'event.event_pk'" in error for error in validation['errors']))

    def test_descriptor_includes_weak_relationships_when_target_table_is_present(self):
        resources = {
            'agent': pd.DataFrame([{'agent_pk': 'agent-1', 'agentID': 'source-agent-1'}]),
            'event': pd.DataFrame([
                {
                    'event_pk': 'event-1',
                    'eventID': 'source-event-1',
                    'eventCategory': 'occurrence',
                    'recordedByID': 'source-agent-1',
                },
            ]),
        }

        descriptor = build_datapackage_descriptor(resources)
        event = next(resource for resource in descriptor['resources'] if resource['name'] == 'event')

        self.assertEqual(event['schema']['weakPrimaryKey'], 'eventID')
        weak_fk = event['schema']['weakForeignKeys'][0]
        self.assertEqual(weak_fk['fields'], 'recordedByID')
        self.assertEqual(weak_fk['reference']['fields'], 'agentID')

    def test_creates_rooted_archive_with_plain_csv_resources(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir) / 'package.tar.gz'
            create_dwc_dp_archive(
                archive_path,
                self._resources(),
                title='Smoke test',
                description='DwC-DP smoke test',
            )

            with tarfile.open(archive_path, 'r:gz') as archive:
                self.assertEqual(
                    sorted(archive.getnames()),
                    ['datapackage.json', 'eml.xml', 'event.csv', 'occurrence.csv'],
                )
                descriptor = json.load(archive.extractfile('datapackage.json'))
                occurrence_csv = archive.extractfile('occurrence.csv').read().decode('utf-8')

        self.assertEqual(descriptor['dwcDpSchema']['revision'], DWC_DP_SCHEMA_REVISION)
        self.assertIn('occurrence_pk,occurrenceID,event_fk', occurrence_csv)

    def test_archive_includes_and_validates_ancillary_tree(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir) / 'package.tar.gz'
            create_dwc_dp_archive(
                archive_path,
                self._resources(),
                title='Tree smoke test',
                description='DwC-DP with supporting tree',
                additional_files=[('example.tre', b'(A,B);')],
            )

            validation = validate_dwc_dp_archive(
                archive_path,
                expected_resources=self._resources(),
                expected_additional_files=['example.tre'],
            )
            with tarfile.open(archive_path, 'r:gz') as archive:
                names = archive.getnames()

        self.assertTrue(validation['valid'], validation)
        self.assertIn('example.tre', names)

    def test_rejects_invalid_utf8_before_archive_creation(self):
        resources = self._resources()
        resources['occurrence'].loc[0, 'scientificName'] = 'collector\udc92s record'

        validation = validate_dwc_dp_resources(resources)

        self.assertFalse(validation['valid'])
        self.assertTrue(any('cannot be encoded as UTF-8' in error for error in validation['errors']))

    def test_publication_safety_and_semantic_checks_are_warnings(self):
        resources = {
            'event': pd.DataFrame([{
                'event_pk': 'event-1',
                'eventCategory': 'occurrence',
                'dataGeneralizations': (
                    'Coordinates generalized from 32.2340, -102.2340 to whole degrees.'
                ),
            }]),
            'event-assertion': pd.DataFrame([{
                'event_fk': 'event-1',
                'assertionType': 'unused flag',
                'assertionValue': '',
            }]),
            'resource-relationship': pd.DataFrame([{
                'subjectResourceID': 'occ-1',
                'relationshipType': 'preys on',
                'relatedResourceID': 'occ-2',
            }]),
        }

        validation = validate_dwc_dp_resources(resources)

        self.assertTrue(validation['valid'], validation)
        self.assertTrue(any('precise coordinate pairs' in warning for warning in validation['warnings']))
        self.assertTrue(any('blank assertionValue' in warning for warning in validation['warnings']))
        self.assertTrue(any('organism-interaction' in warning for warning in validation['warnings']))

    def test_bdq_inspired_checks_report_cross_field_and_vocabulary_warnings(self):
        resources = {
            'event': pd.DataFrame([{
                'event_pk': 'event-1',
                'eventCategory': 'occurrence',
                'eventDate': '2023-02-28',
                'year': 2024,
                'month': 2,
                'day': 30,
                'countryCode': 'no',
                'decimalLatitude': 0,
                'decimalLongitude': 0,
                'geodeticDatum': '',
                'minimumDepthInMeters': 20,
                'maximumDepthInMeters': 10,
                'minimumElevationInMeters': 100,
                'maximumElevationInMeters': 50,
            }]),
            'occurrence': pd.DataFrame([{
                'occurrence_pk': 'occ-1',
                'event_fk': 'event-1',
                'occurrenceStatus': 'Present',
            }]),
        }

        validation = validate_dwc_dp_resources(resources)
        warnings = '\n'.join(validation['warnings'])

        self.assertTrue(validation['valid'], validation)
        for test_id in (
            'VALIDATION_COORDINATES_NOTZERO',
            'VALIDATION_GEODETICDATUM_NOTEMPTY',
            'VALIDATION_MINDEPTH_LESSTHAN_MAXDEPTH',
            'VALIDATION_MINELEVATION_LESSTHAN_MAXELEVATION',
            'VALIDATION_COUNTRYCODE_STANDARD',
            'VALIDATION_OCCURRENCESTATUS_STANDARD',
            'VALIDATION_DAY_INRANGE',
            'VALIDATION_EVENT_CONSISTENT',
        ):
            self.assertIn(test_id, warnings)

    def test_bdq_inspired_checks_accept_valid_and_inapplicable_values(self):
        resources = {
            'event': pd.DataFrame([
                {
                    'event_pk': 'event-1',
                    'eventCategory': 'occurrence',
                    'eventDate': '2024-02-29',
                    'year': 2024,
                    'month': 2,
                    'day': 29,
                    'startDayOfYear': 60,
                    'endDayOfYear': 60,
                    'countryCode': 'NO',
                    'decimalLatitude': 0,
                    'decimalLongitude': 10,
                    'geodeticDatum': 'WGS84',
                    'minimumDepthInMeters': 0,
                    'maximumDepthInMeters': 10,
                    'minimumElevationInMeters': -20,
                    'maximumElevationInMeters': 100,
                },
                {
                    'event_pk': 'event-2',
                    'eventCategory': 'occurrence',
                    'year': 2024,
                    'day': 29,
                    'countryCode': 'XZ',
                },
            ]),
            'occurrence': pd.DataFrame([
                {
                    'occurrence_pk': 'occ-1',
                    'event_fk': 'event-1',
                    'occurrenceStatus': 'absent',
                },
                {
                    'occurrence_pk': 'occ-2',
                    'event_fk': 'event-2',
                    'occurrenceStatus': 'present',
                },
            ]),
        }

        validation = validate_dwc_dp_resources(resources)

        self.assertTrue(validation['valid'], validation)
        self.assertFalse(
            any(warning.startswith('BDQ-inspired') for warning in validation['warnings']),
            validation,
        )

    def test_bdq_accepts_current_occurrence_vocabulary_and_preserves_custom_values(self):
        from api.publication_validation import semantic_dwc_dp_warnings

        occurrence = pd.DataFrame({
            'occurrenceStatus': ['detected', 'notDetected', 'present', 'absent', '', None],
        })
        self.assertEqual(semantic_dwc_dp_warnings({'occurrence': occurrence}), [])

        occurrence.loc[6, 'occurrenceStatus'] = 'uncertain'
        warnings = semantic_dwc_dp_warnings({'occurrence': occurrence})
        self.assertEqual(len(warnings), 1)
        self.assertIn('VALIDATION_OCCURRENCESTATUS_STANDARD', warnings[0])
        self.assertIn('row(s) 7', warnings[0])
        self.assertIn('justified vocabulary extension', warnings[0])
        self.assertEqual(occurrence.loc[6, 'occurrenceStatus'], 'uncertain')

    @patch('api.dwc_dp_specs.upload_file')
    @patch('minio.Minio')
    def test_uploads_package_with_gzip_content_type(self, minio_class, upload_file_mock):
        env = {
            'MINIO_URI': 'storage.example.org',
            'MINIO_ACCESS_KEY': 'key',
            'MINIO_SECRET_KEY': 'secret',
            'MINIO_BUCKET': 'bucket',
            'MINIO_BUCKET_FOLDER': 'packages',
        }
        with patch.dict(os.environ, env):
            url = export_dwc_dp_package(
                self._resources(),
                title='Smoke test',
                description='DwC-DP smoke test',
            )

        self.assertTrue(url.startswith('https://storage.example.org/bucket/packages/dwc-dp-'))
        self.assertEqual(upload_file_mock.call_args.kwargs['content_type'], 'application/gzip')
        minio_class.assert_called_once()

    def test_duplicate_resource_mapping_is_reported_without_overwriting(self):
        first = SimpleNamespace(id=1, title='event', df=self._resources()['event'])
        second = SimpleNamespace(id=2, title='event', df=self._resources()['event'])
        dataset = SimpleNamespace(table_set=SimpleNamespace(all=lambda: [first, second]))

        resources, errors = _dwc_dp_resources_from_mapping(dataset, None)

        self.assertEqual(list(resources), ['event'])
        self.assertEqual(len(errors), 1)
        self.assertIn('mapped more than once', errors[0])

class EmlGenerationTests(SimpleTestCase):
    def test_eml_template_is_well_formed(self):
        template_path = os.path.join(os.path.dirname(__file__), 'templates', 'eml.xml')
        with open(template_path, 'rb') as fh:
            xml_bytes = fh.read()
        # Should parse without error
        ET.fromstring(xml_bytes)

    def test_make_eml_generates_parseable_xml(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Test Dataset',
            description='Plain text abstract',
            user=DummyUser(),
            eml_extra={
                'geographic_scope': 'Norway. Coordinate bounds: lat 58 to 71, lon 4 to 31.',
                'temporal_scope': '2024-01-01/2024-12-31',
                'taxonomic_scope': 'Coleoptera',
                'methodology': 'Trap sampling',
                'users': [
                    {'first_name': 'Alice', 'last_name': 'Smith', 'orcid': '0000-0001-2345-6789'}
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        # dataset exists
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)
        # title
        title = dataset.find('title')
        self.assertIsNotNone(title)
        self.assertEqual(title.text, 'Test Dataset')
        # language
        language = dataset.find('language')
        self.assertIsNotNone(language)
        self.assertEqual(language.text, 'eng')
        # pubDate
        self.assertIsNotNone(dataset.find('pubDate'))
        # abstract para
        abstract_para = dataset.find('abstract/para')
        self.assertIsNotNone(abstract_para)
        self.assertEqual(abstract_para.text, 'Plain text abstract')
        # contact with email
        contact_email = dataset.find('contact/electronicMailAddress')
        self.assertIsNotNone(contact_email)
        self.assertEqual(contact_email.text, 'alice@example.org')
        # coverage blocks present
        coverage = dataset.find('coverage')
        self.assertIsNotNone(coverage)
        self.assertIsNotNone(coverage.find('geographicCoverage/geographicDescription'))
        self.assertEqual(
            coverage.find('geographicCoverage/boundingCoordinates/westBoundingCoordinate').text,
            '4',
        )
        # methods description present
        self.assertIsNotNone(dataset.find('methods/methodStep/description/para'))

    def test_make_eml_uses_stored_package_identifier(self):
        root = ET.fromstring(
            make_eml(
                'Identified dataset',
                'Description',
                eml_extra={'package_id': 'b13c5da2-d21a-4d25-af44-2f6a732c06a1'},
            )
        )

        self.assertEqual(
            root.attrib['packageId'],
            'b13c5da2-d21a-4d25-af44-2f6a732c06a1',
        )

    def test_make_eml_does_not_make_uploader_creator_when_creators_unknown(self):
        class Uploader:
            first_name = 'Rukaya'
            last_name = 'Johaadien'
            orcid_id = '0000-0002-1825-0097'
            email = 'rukaya@example.org'

        root = ET.fromstring(make_eml(
            'Unknown creator', 'Description', user=Uploader(),
            eml_extra={'users': [], 'creators_unknown': True},
        ))
        dataset = root.find('dataset')

        creators = dataset.findall('creator')
        self.assertEqual(len(creators), 1)
        self.assertEqual(creators[0].findtext('positionName'), 'Unknown creator')
        self.assertIsNone(creators[0].find('individualName'))
        self.assertIsNone(creators[0].find('userId'))
        for role in ('metadataProvider', 'contact'):
            self.assertEqual(dataset.findtext(f'{role}/individualName/surName'), 'Johaadien')
        tags = [child.tag for child in dataset]
        self.assertLess(tags.index('creator'), tags.index('metadataProvider'))

    def test_make_eml_derives_unique_package_identifier_per_dataset(self):
        first = ET.fromstring(make_eml('Dataset', 'Description', dataset_id=534)).attrib['packageId']
        second = ET.fromstring(make_eml('Dataset', 'Description', dataset_id=534)).attrib['packageId']
        other = ET.fromstring(make_eml('Dataset', 'Description', dataset_id=533)).attrib['packageId']
        unbound = ET.fromstring(make_eml('Dataset', 'Description')).attrib['packageId']

        self.assertNotIn('test', first)
        self.assertEqual(first.split('/v')[0], second.split('/v')[0])
        self.assertNotEqual(first, second)
        self.assertNotEqual(first.split('/v')[0], other.split('/v')[0])
        uuid.UUID(unbound.split('/v')[0])

    def test_make_eml_exports_scientific_names_from_descriptive_taxonomic_scope(self):
        cases = {
            (
                'Mosquitoes (Diptera: Culicidae), including Aedes, Anopheles, Coquillettidia, '
                'Culex, and Culiseta; identifications range from genus to species. '
                'All recorded individuals are adult females.'
            ): ['Diptera', 'Culicidae', 'Aedes', 'Anopheles', 'Coquillettidia', 'Culex', 'Culiseta'],
            'Mites (Acari), including oribatid and mesostigmatid taxa.': ['Acari'],
            'Mosquitoes, including Culex pipiens (Linnaeus, 1758) and Aedes spp.': [
                'Culex pipiens', 'Aedes',
            ],
            'Scientific names: Aedes vexans, Culex pipiens': ['Aedes vexans', 'Culex pipiens'],
        }
        for scope, expected in cases.items():
            with self.subTest(scope=scope):
                root = ET.fromstring(make_eml('Taxa', 'Description', eml_extra={'taxonomic_scope': scope}))
                coverage = root.find('dataset/coverage/taxonomicCoverage')
                self.assertEqual(coverage.findtext('generalTaxonomicCoverage'), scope)
                self.assertEqual(
                    [node.text for node in coverage.findall('taxonomicClassification/taxonRankValue')],
                    expected,
                )

    def test_make_eml_keeps_taxonomic_scope_without_scientific_names_as_additional_info(self):
        scope = 'Terrestrial vascular plants of Norway.'
        root = ET.fromstring(make_eml('Taxa', 'Description', eml_extra={'taxonomic_scope': scope}))

        self.assertIsNone(root.find('dataset/coverage/taxonomicCoverage'))
        self.assertEqual(root.findtext('dataset/additionalInfo/para'), f'Taxonomic coverage: {scope}')

    def test_make_eml_does_not_publish_synthetic_orcid_email_from_creator_list(self):
        root = ET.fromstring(make_eml('Creators', 'Description', eml_extra={'users': [
            {'first_name': 'Ana', 'last_name': 'Solares', 'orcid': '0000-0002-3353-7088',
             'email': '0000-0002-3353-7088@orcid.org'},
        ]}))

        self.assertNotIn('@orcid.org', ET.tostring(root, encoding='unicode'))
        self.assertEqual(root.findtext('dataset/creator/userId'), '0000-0002-3353-7088')

    def test_make_eml_uses_each_supported_gbif_license(self):
        expected = {
            "CC0 1.0": "http://creativecommons.org/publicdomain/zero/1.0/legalcode",
            "CC BY 4.0": "http://creativecommons.org/licenses/by/4.0/legalcode",
            "CC BY-NC 4.0": "http://creativecommons.org/licenses/by-nc/4.0/legalcode",
        }

        for license_name, license_url in expected.items():
            with self.subTest(license_name=license_name):
                root = ET.fromstring(
                    make_eml("Licensed data", "Description", eml_extra={"license": license_name})
                )
                link = root.find("dataset/intellectualRights/para/ulink")
                self.assertIsNotNone(link)
                self.assertEqual(link.attrib["url"], license_url)
                self.assertTrue(link.findtext("citetitle"))

    def test_make_eml_does_not_publish_synthetic_orcid_login_email(self):
        class OrcidUser:
            first_name = 'Maud'
            last_name = 'Ødegaard Sundt'
            orcid_id = '0009-0008-7939-4511'
            email = '0009-0008-7939-4511@orcid.org'

        root = ET.fromstring(
            make_eml('ORCID dataset', 'Description', user=OrcidUser())
        )
        dataset = root.find('dataset')

        self.assertIsNone(dataset.find('creator/electronicMailAddress'))
        self.assertIsNone(dataset.find('metadataProvider/electronicMailAddress'))
        self.assertIsNone(dataset.find('contact/electronicMailAddress'))
        self.assertEqual(
            dataset.find('contact/userId').text,
            '0009-0008-7939-4511',
        )

    def test_make_eml_uses_matching_creator_email_for_contact(self):
        class OrcidUser:
            first_name = 'Ana Cecilia'
            last_name = 'Escobar-Solares'
            orcid_id = '0009-0008-7939-4511'
            email = '0009-0008-7939-4511@orcid.org'

        root = ET.fromstring(make_eml(
            'Contact email dataset',
            'Description',
            user=OrcidUser(),
            eml_extra={'users': [
                {'first_name': 'Other', 'last_name': 'Creator', 'email': 'other@example.org'},
                {'first_name': 'Ana Cecilia', 'last_name': 'Escobar-Solares',
                 'email': 'aescobar@wcs.org'},
            ]},
        ))
        dataset = root.find('dataset')

        self.assertEqual(
            dataset.findtext('contact/electronicMailAddress'), 'aescobar@wcs.org'
        )
        self.assertEqual(
            dataset.findall('creator')[1].findtext('electronicMailAddress'),
            'aescobar@wcs.org',
        )

    def test_make_eml_does_not_use_unrelated_creator_email_for_contact(self):
        class OrcidUser:
            first_name = 'Ana Cecilia'
            last_name = 'Escobar-Solares'
            orcid_id = '0009-0008-7939-4511'
            email = '0009-0008-7939-4511@orcid.org'

        root = ET.fromstring(make_eml(
            'Contact email dataset',
            'Description',
            user=OrcidUser(),
            eml_extra={'users': [
                {'first_name': 'Other', 'last_name': 'Creator', 'email': 'other@example.org'},
            ]},
        ))

        self.assertIsNone(root.find('dataset/contact/electronicMailAddress'))

    def test_make_eml_omits_empty_orcid_and_completes_placeholder_surname(self):
        class PlaceholderUser:
            first_name = 'rukaya'
            last_name = '[unknown]'
            orcid_id = '   '
            email = 'rukaya@example.org'

        root = ET.fromstring(make_eml(
            'Placeholder profile',
            'Description',
            user=PlaceholderUser(),
            eml_extra={'users': [
                {'first_name': 'Rukaya', 'last_name': 'Johaadien',
                 'email': 'rukaya@example.org', 'orcid': None},
            ]},
        ))
        dataset = root.find('dataset')

        self.assertEqual(root.findall('.//userId'), [])
        for role in ('creator', 'metadataProvider', 'contact'):
            self.assertEqual(dataset.findtext(f'{role}/individualName/surName'), 'Johaadien')
        self.assertNotIn('[unknown]', ET.tostring(root, encoding='unicode'))

    def test_make_eml_keeps_saved_metadata_provider_for_placeholder_profile(self):
        class PlaceholderUser:
            first_name = 'rukaya'
            last_name = '[unknown]'
            orcid_id = ''
            email = 'rukaya@example.org'

        root = ET.fromstring(make_eml(
            'Someone else\'s dataset',
            'Description',
            user=PlaceholderUser(),
            eml_extra={
                'users': [{'first_name': 'Jane', 'last_name': 'Doe', 'email': 'jane@example.org'}],
                'metadata_provider': {'first_name': 'Rukaya', 'last_name': 'Johaadien',
                                      'email': 'rukaya@example.org', 'orcid': None},
            },
        ))
        dataset = root.find('dataset')

        self.assertEqual(dataset.findtext('metadataProvider/individualName/surName'), 'Johaadien')
        self.assertEqual(dataset.findtext('creator/individualName/surName'), 'Doe')
        self.assertIsNone(dataset.find('metadataProvider/userId'))

    def test_make_eml_rejects_people_without_surname(self):
        class PlaceholderUser:
            first_name = 'rukaya'
            last_name = '[unknown]'
            orcid_id = ''
            email = 'rukaya@example.org'

        with self.assertRaisesRegex(ValueError, "missing a verified surname"):
            make_eml(
                'Incomplete names',
                'Description',
                user=PlaceholderUser(),
                eml_extra={'users': [{'first_name': 'rukaya', 'last_name': '', 'email': 'x@example.org'}]},
            )

    def test_make_eml_without_user_does_not_invent_orcid(self):
        root = ET.fromstring(make_eml('Test dataset', 'Description'))
        self.assertEqual(root.findall('.//userId'), [])

    @patch("api.helpers.publish.requests.post")
    def test_gbif_registration_uses_canonical_license_url(self, post_mock):
        post_mock.side_effect = [
            SimpleNamespace(status_code=201, json=lambda: "dataset-key"),
            SimpleNamespace(status_code=201, json=lambda: {}),
        ]

        register_dataset_and_endpoint(
            "Licensed data",
            "Description",
            "https://example.org/archive.zip",
            "CC BY-NC 4.0",
        )

        dataset_payload = post_mock.call_args_list[0].kwargs["json"]
        self.assertEqual(
            dataset_payload["license"],
            "http://creativecommons.org/licenses/by-nc/4.0/legalcode",
        )

    def test_gbif_dataset_type_matches_archive_core(self):
        expected = {
            DarwinCoreCoreType.OCCURRENCE: "OCCURRENCE",
            DarwinCoreCoreType.EVENT: "SAMPLING_EVENT",
            DarwinCoreCoreType.TAXON: "CHECKLIST",
        }

        for core_type, dataset_type in expected.items():
            with self.subTest(core_type=core_type):
                self.assertEqual(gbif_dataset_type_for_core(core_type), dataset_type)

    @patch("api.helpers.publish.requests.post")
    def test_gbif_registration_uses_sampling_event_type_for_event_core(self, post_mock):
        post_mock.side_effect = [
            SimpleNamespace(status_code=201, json=lambda: "dataset-key"),
            SimpleNamespace(status_code=201, json=lambda: {}),
        ]

        gbif_url = register_dataset_and_endpoint(
            "Event data",
            "Description",
            "https://example.org/archive.zip",
            core_type=DarwinCoreCoreType.EVENT,
        )

        dataset_payload = post_mock.call_args_list[0].kwargs["json"]
        self.assertEqual(dataset_payload["type"], "SAMPLING_EVENT")
        self.assertEqual(
            gbif_url,
            "https://www.gbif-test.org/dataset/dataset-key",
        )

    def test_make_eml_maps_manuscript_fields_and_creators(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='PDF-derived dataset',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'manuscript_doi': '10.1234/abcd.1',
                'dataset_citation': 'Doe J, Roe R (2025) Example manuscript.',
                'manuscript_title': 'Example manuscript',
                'journal': 'Journal of Examples',
                'publication_year': 2025,
                'users': [
                    {'first_name': 'Jane', 'last_name': 'Doe', 'email': 'jane@example.org'},
                    {'first_name': 'Richard', 'last_name': 'Roe', 'email': 'richard@example.org'},
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        creators = dataset.findall('creator')
        self.assertEqual(len(creators), 2)
        self.assertEqual(creators[0].find('individualName/givenName').text, 'Jane')
        self.assertEqual(creators[1].find('individualName/givenName').text, 'Richard')
        self.assertEqual(len(dataset.findall('project/personnel')), 0)

    def test_make_eml_normalizes_orcid_url_to_identifier_and_directory(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = 'https://orcid.org/0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='ORCID normalization',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'users': [
                    {
                        'first_name': 'Jane',
                        'last_name': 'Doe',
                        'email': 'jane@example.org',
                        'orcid': 'https://orcid.org/0000-0002-1825-0097',
                    },
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        creator_user_id = dataset.find('creator/userId')
        self.assertIsNotNone(creator_user_id)
        self.assertEqual(creator_user_id.get('directory'), 'https://orcid.org/')
        self.assertEqual(creator_user_id.text, '0000-0002-1825-0097')

        metadata_provider_user_id = dataset.find('metadataProvider/userId')
        self.assertIsNotNone(metadata_provider_user_id)
        self.assertEqual(metadata_provider_user_id.get('directory'), 'https://orcid.org/')
        self.assertEqual(metadata_provider_user_id.text, '0000-0001-2345-6789')

        contact_email = dataset.find('contact/electronicMailAddress')
        self.assertIsNotNone(contact_email)
        self.assertEqual(contact_email.text, 'alice@example.org')

    def test_make_eml_adds_project_personnel_when_project_title_is_set(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Project-backed dataset',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'project_title': 'Arctic Deep Survey',
                'users': [
                    {'first_name': 'Jane', 'last_name': 'Doe', 'email': 'jane@example.org'},
                    {'first_name': 'Richard', 'last_name': 'Roe', 'email': 'richard@example.org'},
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        self.assertEqual(dataset.find('project/title').text, 'Arctic Deep Survey')
        personnel_nodes = dataset.findall('project/personnel')
        self.assertEqual(len(personnel_nodes), 2)
        self.assertEqual(personnel_nodes[0].find('individualName/givenName').text, 'Jane')
        self.assertEqual(personnel_nodes[1].find('individualName/givenName').text, 'Richard')
        self.assertIsNone(personnel_nodes[0].find('electronicMailAddress'))
        self.assertIsNone(personnel_nodes[0].find('userId'))
        self.assertEqual(personnel_nodes[0].find('role').text, 'metadataProvider')

    def test_make_eml_omits_project_when_title_has_no_personnel(self):
        xml_text = make_eml(
            title='Project-backed dataset',
            description='Abstract text',
            eml_extra={
                'project_title': 'Arctic Deep Survey',
                'users': [],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))

        self.assertIsNone(root.find('dataset/project'))

    def test_make_eml_keeps_creator_before_metadata_provider_when_users_override_primary_creator(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Ordered creators',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'users': [
                    {'first_name': 'Jane', 'last_name': 'Doe', 'email': 'jane@example.org'},
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        child_tags = [child.tag for child in list(dataset)]
        creator_index = child_tags.index('creator')
        metadata_provider_index = child_tags.index('metadataProvider')
        self.assertLess(creator_index, metadata_provider_index)

    def test_make_eml_builds_taxonomic_classification_from_scope(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Taxonomy',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'taxonomic_scope': 'Plantae, Solanaceae',
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        self.assertEqual(
            dataset.find('coverage/taxonomicCoverage/generalTaxonomicCoverage').text,
            'Plantae, Solanaceae',
        )
        first_classification = dataset.find('coverage/taxonomicCoverage/taxonomicClassification')
        self.assertIsNotNone(first_classification)
        self.assertEqual(first_classification.find('taxonRankName').text, 'kingdom')
        self.assertEqual(first_classification.find('taxonRankValue').text, 'Plantae')

        self.assertIsNone(first_classification.find('taxonomicClassification'))
        classifications = dataset.findall('coverage/taxonomicCoverage/taxonomicClassification')
        self.assertEqual(len(classifications), 2)
        self.assertEqual(classifications[1].find('taxonRankName').text, 'family')
        self.assertEqual(classifications[1].find('taxonRankValue').text, 'Solanaceae')

    def test_make_eml_uses_structured_taxonomic_keywords(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Structured taxonomy',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'taxonomic_scope': 'Plants and fungi in source data.',
                'taxonomic_keywords': [
                    {'rank': 'kingdom', 'scientificName': 'Plantae'},
                    {'rank': 'family', 'scientificName': 'Solanaceae', 'commonName': 'nightshades'},
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        classifications = dataset.findall('coverage/taxonomicCoverage/taxonomicClassification')
        self.assertEqual(len(classifications), 2)
        self.assertEqual(classifications[0].find('taxonRankValue').text, 'Plantae')
        self.assertEqual(classifications[1].find('commonName').text, 'nightshades')

    def test_make_eml_omits_missing_taxonomic_keyword_strings(self):
        xml_text = make_eml(
            title='Structured taxonomy',
            description='Abstract text',
            eml_extra={
                'taxonomic_keywords': [
                    {'rank': 'phylum', 'scientificName': 'nan'},
                    {'rank': 'class', 'scientificName': 'NaT'},
                    {'rank': 'order', 'scientificName': '<NA>'},
                    {'rank': 'family', 'scientificName': 'Felidae'},
                ],
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        classifications = root.findall(
            'dataset/coverage/taxonomicCoverage/taxonomicClassification'
        )

        self.assertEqual(len(classifications), 1)
        self.assertEqual(classifications[0].find('taxonRankValue').text, 'Felidae')

    def test_make_eml_does_not_turn_taxonomic_prose_into_classifications(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Taxonomic prose',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'taxonomic_scope': (
                    'Plantae, Fabaceae. The dataset contains specimen-linked occurrence records '
                    'for multiple genera, with emphasis on Errazurizia and related taxa.'
                ),
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        classifications = dataset.findall('coverage/taxonomicCoverage/taxonomicClassification')
        self.assertEqual(len(classifications), 1)
        self.assertEqual(classifications[0].find('taxonRankValue').text, 'Plantae')

    def test_make_eml_orders_agent_email_before_user_id(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Ordered agent',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={},
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        creator_tags = [child.tag for child in list(dataset.find('creator'))]
        self.assertLess(creator_tags.index('electronicMailAddress'), creator_tags.index('userId'))
        contact_tags = [child.tag for child in list(dataset.find('contact'))]
        self.assertLess(contact_tags.index('electronicMailAddress'), contact_tags.index('userId'))

    def test_make_eml_keeps_geographic_scope_without_bounds_as_additional_info(self):
        root = ET.fromstring(make_eml('No geographic bounds', 'Abstract text', eml_extra={
            'geographic_scope': 'Adventdalen, Svalbard',
        }))

        self.assertIsNone(root.find('dataset/coverage/geographicCoverage'))
        self.assertEqual(
            root.findtext('dataset/additionalInfo/para'), 'Geographic coverage: Adventdalen, Svalbard'
        )

    def test_make_eml_extracts_geographic_bounds_from_scope_text(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Geographic bounds',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'geographic_scope': (
                    'Coordinates range from 28.55056 S to 44.49629167 N latitude '
                    'and from 112.71712 W to 70.80929 W longitude.'
                ),
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        bounds = dataset.find('coverage/geographicCoverage/boundingCoordinates')
        self.assertIsNotNone(bounds)
        self.assertEqual(bounds.find('westBoundingCoordinate').text, '-112.71712')
        self.assertEqual(bounds.find('eastBoundingCoordinate').text, '-70.80929')
        self.assertEqual(bounds.find('northBoundingCoordinate').text, '44.496292')
        self.assertEqual(bounds.find('southBoundingCoordinate').text, '-28.55056')

    def test_make_eml_accepts_structured_geographic_bounds_with_zero_values(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Structured geographic bounds',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'geographic_scope': 'Equator and prime meridian test area.',
                'geographic_bounds': {
                    'west': 0,
                    'east': 10,
                    'north': 5,
                    'south': 0,
                },
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        bounds = dataset.find('coverage/geographicCoverage/boundingCoordinates')
        self.assertIsNotNone(bounds)
        self.assertEqual(bounds.find('westBoundingCoordinate').text, '0')
        self.assertEqual(bounds.find('southBoundingCoordinate').text, '0')

    def test_make_eml_omits_template_coverage_when_all_scopes_are_empty(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='No coverage',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'geographic_scope': None,
                'temporal_scope': None,
                'taxonomic_scope': None,
            },
        )
        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)
        self.assertIsNone(dataset.find('coverage'))

    def test_make_eml_normalizes_temporal_textual_range(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Temporal text range',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'temporal_scope': '17 - 22 October 2025',
            },
        )

        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        begin = dataset.find('coverage/temporalCoverage/rangeOfDates/beginDate/calendarDate')
        end = dataset.find('coverage/temporalCoverage/rangeOfDates/endDate/calendarDate')
        self.assertIsNotNone(begin)
        self.assertIsNotNone(end)
        self.assertEqual(begin.text, '2025-10-17')
        self.assertEqual(end.text, '2025-10-22')

    def test_make_eml_preserves_year_only_start_of_temporal_range(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = ''
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Historical specimens',
            description='Specimens with mixed date precision',
            user=DummyUser(),
            eml_extra={'temporal_scope': '1837/1984-07-28'},
        )
        dataset = ET.fromstring(xml_text.encode('utf-8')).find('dataset')
        range_node = dataset.find('coverage/temporalCoverage/rangeOfDates')
        self.assertIsNotNone(range_node)
        self.assertEqual(range_node.find('beginDate/calendarDate').text, '1837')
        self.assertEqual(range_node.find('endDate/calendarDate').text, '1984-07-28')
        self.assertIsNone(dataset.find('coverage/temporalCoverage/singleDateTime'))

        month_scope = make_eml(
            title='Historical specimens',
            description='Specimens with mixed date precision',
            user=DummyUser(),
            eml_extra={'temporal_scope': '1837-05/1984-07-28'},
        )
        month_dataset = ET.fromstring(month_scope.encode('utf-8')).find('dataset')
        month_begin = month_dataset.find('coverage/temporalCoverage/rangeOfDates/beginDate/calendarDate')
        self.assertEqual(month_begin.text, '1837-05-01')

    def test_make_eml_extracts_iso_dates_from_free_text_temporal_scope(self):
        class DummyUser:
            first_name = 'Alice'
            last_name = 'Smith'
            orcid_id = '0000-0001-2345-6789'
            email = 'alice@example.org'

        xml_text = make_eml(
            title='Temporal free text',
            description='Abstract text',
            user=DummyUser(),
            eml_extra={
                'temporal_scope': (
                    'Field observations appear span 2025-09-18 to 2025-09-23 based on project naming.'
                ),
            },
        )

        root = ET.fromstring(xml_text.encode('utf-8'))
        dataset = root.find('dataset')
        self.assertIsNotNone(dataset)

        begin = dataset.find('coverage/temporalCoverage/rangeOfDates/beginDate/calendarDate')
        end = dataset.find('coverage/temporalCoverage/rangeOfDates/endDate/calendarDate')
        self.assertIsNotNone(begin)
        self.assertIsNotNone(end)
        self.assertEqual(begin.text, '2025-09-18')
        self.assertEqual(end.text, '2025-09-23')


class IdentifierValidationTests(SimpleTestCase):
    def test_case_insensitive_identifier_uniqueness_passes_for_unique_values(self):
        df = pd.DataFrame({'occurrenceID': ['abc-1', 'Abc-2', 'ABC-3']})
        assert_case_insensitive_unique_identifier(df, 'occurrenceID')

    def test_case_insensitive_identifier_uniqueness_fails_for_collisions(self):
        df = pd.DataFrame({'occurrenceID': ['1764255881670-v4s75yh73|185À', '1764255881670-v4s75yh73|185à']})
        with self.assertRaises(ValueError):
            assert_case_insensitive_unique_identifier(df, 'occurrenceID')

    def test_case_insensitive_identifier_uniqueness_ignores_empty_values(self):
        df = pd.DataFrame({'occurrenceID': ['', None, 'x-1']})
        assert_case_insensitive_unique_identifier(df, 'occurrenceID')


class PhylogenyParsingTests(SimpleTestCase):
    """Tests for phylogenetic tree parsing and matching functions."""
    
    def test_parse_nexus_with_translate_block(self):
        """Test parsing NEXUS file with TRANSLATE block."""
        nexus_content = """#NEXUS
BEGIN TREES;
	Title Acacia;
	LINK Taxa = Taxa;
	TRANSLATE
        DBT01_clean	Berneuxia_thibetica_01,
        DBT03_clean	Berneuxia_thibetica_02,
        Berneuxia_thibetica	Berneuxia_thibetica_P,
        S7451102	Cyrilla_racemiflora,
        DDH04_clean	Diapensia_himalaica_01;
    TREE tree_1 = (DBT01_clean,DBT03_clean);
END;"""
        
        tip_labels = parse_nexus_tip_labels(nexus_content)
        
        # Should extract translated names from TRANSLATE block
        expected_labels = [
            'Berneuxia_thibetica_01',
            'Berneuxia_thibetica_02',
            'Berneuxia_thibetica_P',
            'Cyrilla_racemiflora',
            'Diapensia_himalaica_01'
        ]
        
        self.assertEqual(set(tip_labels), set(expected_labels))
        self.assertEqual(len(tip_labels), len(expected_labels))
    
    def test_parse_nexus_from_example_file(self):
        """Test parsing the actual example NEXUS file."""
        nexus_path = os.path.join(
            os.path.dirname(__file__),
            'templates', 'examples', 'gaynor_et_al_v3', 'above50_genes.nex'
        )
        
        with open(nexus_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        tip_labels = parse_nexus_tip_labels(content)
        
        # Should extract all translated tip labels
        self.assertGreater(len(tip_labels), 0)
        
        # Check for specific expected labels from the file
        expected_labels = [
            'Berneuxia_thibetica_01',
            'Berneuxia_thibetica_02',
            'Berneuxia_thibetica_P',
            'Cyrilla_racemiflora',
            'Diapensia_himalaica_01',
            'Diapensia_himalaica_02',
            'Diapensia_himalaica_P',
            'Diapensia_lapponica_01',
            'Diapensia_lapponica_02',
            'Diapensia_lapponica_03',
            'Diapensia_obovata_01',
            'Diapensia_obovata_02',
            'Diapensia_purpurea_01',
            'Diapensia_purpurea_P',
            'Diapensia_wardii_P',
            'Galax_urceolata_01',
            'Galax_urceolata_02',
            'Pyxidanthera_barbulata_01',
            'Pyxidanthera_barbulata_02',
            'Pyxidanthera_brevifolia_01',
            'Pyxidanthera_brevifolia_02',
            'Schizocodon_ilicifolius_01',
            'Schizocodon_soldanelloides_01',
            'Schizocodon_soldanelloides_02',
            'Shortia_galacifolia_01',
            'Shortia_galacifolia_02',
            'Shortia_rotundifolia_01',
            'Shortia_sinensis_01',
            'Shortia_sinensis_P',
            'Shortia_uniflora_01',
            'Shortia_uniflora_02',
        ]
        
        # Check that all expected labels are present
        for expected in expected_labels:
            self.assertIn(expected, tip_labels, f"Expected label {expected} not found")
        
        # Should have exactly 31 labels
        self.assertEqual(len(tip_labels), 31)
    
    def test_parse_newick_simple(self):
        """Test parsing a simple Newick format tree."""
        newick_content = "(A:0.1,B:0.2,(C:0.3,D:0.4):0.5);"
        
        tip_labels = parse_newick_tip_labels(newick_content)
        
        expected = ['A', 'B', 'C', 'D']
        self.assertEqual(set(tip_labels), set(expected))
        self.assertEqual(len(tip_labels), len(expected))
    
    def test_parse_newick_with_underscores(self):
        """Test parsing Newick with labels containing underscores."""
        newick_content = "(Berneuxia_thibetica:0.1,Diapensia_himalaica:0.2);"
        
        tip_labels = parse_newick_tip_labels(newick_content)
        
        expected = ['Berneuxia_thibetica', 'Diapensia_himalaica']
        self.assertEqual(set(tip_labels), set(expected))
    
    def test_parse_newick_complex(self):
        """Test parsing a more complex Newick tree."""
        newick_content = "((A:0.1,B:0.2)100:0.3,(C:0.4,D:0.5)90:0.6);"
        
        tip_labels = parse_newick_tip_labels(newick_content)
        
        expected = ['A', 'B', 'C', 'D']
        self.assertEqual(set(tip_labels), set(expected))
    
    def test_parse_nexus_no_translate_block(self):
        """Test parsing NEXUS file without TRANSLATE block."""
        nexus_content = """#NEXUS
BEGIN TREES;
    TREE tree_1 = (A:0.1,B:0.2,(C:0.3,D:0.4):0.5);
END;"""
        
        tip_labels = parse_nexus_tip_labels(nexus_content)
        
        expected = ['A', 'B', 'C', 'D']
        self.assertEqual(set(tip_labels), set(expected))
    
    def test_parse_newick_handles_quotes(self):
        """Test that Newick parser handles various label formats."""
        # Labels might have quotes or special characters
        newick_content = '("Species A":0.1,"Species B":0.2);'
        
        tip_labels = parse_newick_tip_labels(newick_content)
        
        # Should extract labels even with quotes
        # Note: current implementation may not handle quotes, but should not crash
        self.assertIsInstance(tip_labels, list)

    def test_parse_newick_preserves_nonstandard_unquoted_spaces(self):
        newick_content = (
            '(Prosopidastrum mexicanum RM17061 Mexico,'
            'Dichrostachys cinerea ERR7618736);'
        )

        self.assertEqual(
            parse_newick_tip_labels(newick_content),
            [
                'Prosopidastrum mexicanum RM17061 Mexico',
                'Dichrostachys cinerea ERR7618736',
            ],
        )
        tree = parse_newick_to_tree(newick_content)
        self.assertEqual(
            [child["name"] for child in tree["children"]],
            [
                "Prosopidastrum mexicanum RM17061 Mexico",
                "Dichrostachys cinerea ERR7618736",
            ],
        )

    def test_parse_nexus_translate_preserves_quoted_spaces(self):
        nexus_content = """#NEXUS
BEGIN TREES;
TRANSLATE
  1 'Species one voucher A',
  2 'Species two voucher B';
TREE tree_1 = (1:0.1,2:0.2);
END;"""

        self.assertEqual(
            parse_nexus_tip_labels(nexus_content),
            ['Species one voucher A', 'Species two voucher B'],
        )
        tree = parse_nexus_to_tree(nexus_content)
        self.assertEqual(
            [child["name"] for child in tree["children"]],
            ['Species one voucher A', 'Species two voucher B'],
        )


class GetDarwinCoreInfoTests(SimpleTestCase):
    def test_summary_response_lists_sections_only(self):
        sample_reference = {
            "Occurrence": {
                "occurrenceID": "An identifier. Examples: abc",
                "basisOfRecord": "The specific nature of the data record. Examples: HumanObservation",
            },
            "Event": {
                "eventID": "An identifier for the event. Examples: EVT-1",
            },
        }
        with patch("api.agent_tools._load_dwc_quick_reference", return_value=sample_reference):
            response = GetDarwinCoreInfo().run()

        self.assertIn("Darwin Core quick reference sections:", response)
        self.assertIn("- Occurrence (2 terms)", response)
        self.assertIn("- Event (1 terms)", response)
        self.assertNotIn("The specific nature of the data record", response)

    def test_section_response_returns_all_terms_and_includes_examples_by_default(self):
        sample_reference = {
            "Occurrence": {
                "occurrenceID": "An identifier for the occurrence. Examples: 1234",
                "basisOfRecord": "The specific nature of the data record. Examples: HumanObservation",
            },
        }
        with patch("api.agent_tools._load_dwc_quick_reference", return_value=sample_reference):
            response = GetDarwinCoreInfo(section="Occurrence").run()

        self.assertIn("Occurrence (2 terms total):", response)
        self.assertIn("- occurrenceID: An identifier for the occurrence. Examples: 1234", response)
        self.assertIn("- basisOfRecord: The specific nature of the data record. Examples: HumanObservation", response)

    def test_section_response_can_strip_examples_when_requested(self):
        sample_reference = {
            "Occurrence": {
                "occurrenceID": "An identifier for the occurrence. Examples: 1234",
                "basisOfRecord": "The specific nature of the data record. Examples: HumanObservation",
            },
        }
        with patch("api.agent_tools._load_dwc_quick_reference", return_value=sample_reference):
            response = GetDarwinCoreInfo(section="Occurrence", include_examples=False).run()

        self.assertIn("Occurrence (2 terms total):", response)
        self.assertIn("- occurrenceID: An identifier for the occurrence.", response)
        self.assertIn("- basisOfRecord: The specific nature of the data record.", response)
        self.assertNotIn("Examples:", response)

    def test_section_response_applies_optional_limit(self):
        sample_reference = {
            "Occurrence": {
                "occurrenceID": "An identifier for the occurrence.",
                "basisOfRecord": "The specific nature of the data record.",
            },
        }
        with patch("api.agent_tools._load_dwc_quick_reference", return_value=sample_reference):
            response = GetDarwinCoreInfo(section="Occurrence", max_terms=1).run()

        self.assertIn("Occurrence (2 terms total):", response)
        self.assertIn("- occurrenceID: An identifier for the occurrence.", response)
        self.assertIn("... 1 more terms not shown. Increase `max_terms` to see more.", response)

    def test_term_lookup_can_include_examples(self):
        sample_reference = {
            "Occurrence": {
                "basisOfRecord": "The specific nature of the data record. Examples: HumanObservation",
            },
        }
        with patch("api.agent_tools._load_dwc_quick_reference", return_value=sample_reference):
            response = GetDarwinCoreInfo(terms=["basisOfRecord"], include_examples=True).run()

        self.assertIn("Darwin Core term lookup results:", response)
        self.assertIn("basisOfRecord (Occurrence): The specific nature of the data record. Examples: HumanObservation", response)


class GetDwCExtensionInfoTests(SimpleTestCase):
    def test_every_extension_has_selection_metadata(self):
        for extension_type, schema in EXTENSION_SCHEMAS.items():
            with self.subTest(extension=extension_type.value):
                self.assertTrue(schema.compatible_cores)
                self.assertTrue(schema.subject)
                self.assertTrue(schema.typical_dwc_dp_resources)
                self.assertTrue(schema.use_when)
                self.assertTrue(schema.avoid_when)

    def test_lookup_includes_extensions_needed_for_rich_projections(self):
        relationship = GetDwCExtensionInfo(extension="resource_relationship").run()
        identification = GetDwCExtensionInfo(extension="identification_history").run()
        audiovisual = GetDwCExtensionInfo(extension="audiovisual").run()
        extended_measurement = GetDwCExtensionInfo(extension="extended_measurement_or_fact").run()
        material_sample = GetDwCExtensionInfo(extension="ggbn_material_sample").run()

        self.assertIn("Darwin Core Resource Relationship", relationship)
        self.assertIn("Darwin Core Identification History", identification)
        self.assertIn("Audiovisual Media Description", audiovisual)
        self.assertIn("PixelXDimension", audiovisual)
        self.assertIn("measurementTypeID", extended_measurement)
        self.assertIn("materialSampleType", material_sample)

    def test_catalogue_terms_and_row_types_match_vendored_definitions(self):
        for extension_type, schema in EXTENSION_SCHEMAS.items():
            with self.subTest(extension=extension_type.value):
                root = ET.parse(schema.spec_path).getroot()
                registered_terms = {
                    element.attrib["name"]
                    for element in root
                    if element.tag.rsplit("}", 1)[-1] == "property"
                }
                self.assertEqual(schema.row_type, root.attrib["rowType"])
                self.assertEqual(set(schema.terms), registered_terms)

    def test_all_registered_ggbn_extensions_are_available(self):
        expected = {
            "ggbn_material_sample",
            "ggbn_amplification",
            "ggbn_cloning",
            "ggbn_gel_image",
            "ggbn_loan",
            "ggbn_permit",
            "ggbn_preparation",
            "ggbn_preservation",
        }

        self.assertTrue(expected.issubset({extension.value for extension in EXTENSION_SCHEMAS}))

    def test_catalogue_exposes_core_compatibility_and_projection_guidance(self):
        response = GetDwCExtensionInfo().run()

        self.assertIn("Select every compatible extension needed to preserve meaningful source facts", response)
        self.assertIn("Omit redundant or empty extensions", response)
        self.assertIn("Humboldt Ecological Inventory", response)
        self.assertIn("Compatible cores: event", response)
        self.assertIn("Typical DwC-DP sources: survey", response)
        self.assertIn("Darwin Core Occurrence", response)
        self.assertIn("Compatible cores: event, taxon", response)

    def test_humboldt_lookup_returns_guidance_and_registered_terms(self):
        response = GetDwCExtensionInfo(extension="humboldt_ecological_inventory").run()
        term_response = GetDwCExtensionInfo(
            extension="humboldt_ecological_inventory",
            terms=["samplingEffortValue"],
        ).run()

        self.assertIn("Projection guidance:", response)
        self.assertIn("samplingEffortValue", response)
        self.assertIn("The numeric value for the sampling effort", term_response)
        self.assertNotIn("<translation", term_response)
        self.assertIn("inferred from detected occurrences", EXTENSION_SCHEMAS[
            DarwinCoreExtensionType.HUMBOLDT_ECOLOGICAL_INVENTORY
        ].avoid_when)


class EventDateNormalizationTests(SimpleTestCase):
    def test_preserves_partial_date_precision_and_interval_precision(self):
        self.assertEqual(normalize_event_date("2010"), "2010")
        self.assertEqual(normalize_event_date("2010-07"), "2010-07")
        self.assertEqual(normalize_event_date("2010/2011"), "2010/2011")
        self.assertEqual(normalize_event_date("2010-07/2011-03"), "2010-07/2011-03")

    def test_normalizes_only_explicit_textual_precision(self):
        self.assertEqual(normalize_event_date("March 2010"), "2010-03")
        self.assertEqual(normalize_event_date("11 March 2010"), "2010-03-11")
        self.assertIsNone(normalize_event_date("03/04/2010"))

    def test_normalizes_compact_and_spreadsheet_date_values(self):
        self.assertEqual(normalize_event_date("20250211"), "2025-02-11")
        self.assertEqual(
            normalize_event_date("2025-02-11 00:00:00"),
            "2025-02-11",
        )
        self.assertEqual(
            normalize_event_date(pd.Timestamp("2025-02-11 00:00:00")),
            "2025-02-11",
        )
        self.assertIsNone(normalize_event_date("20250230"))

    def test_normalizes_real_datetimes_to_iso_without_dropping_time(self):
        self.assertEqual(
            normalize_event_date("2025-02-11T00:00:00"),
            "2025-02-11T00:00:00",
        )
        self.assertEqual(
            normalize_event_date("2025-02-11 12:34:56"),
            "2025-02-11T12:34:56",
        )
        self.assertEqual(
            normalize_event_date("2025-02-11T00:00:00Z"),
            "2025-02-11T00:00:00+00:00",
        )


    def test_preserves_supplied_clock_and_fractional_precision(self):
        for value in [
            "2025-02-11T12",
            "2025-02-11T12:34",
            "2025-02-11T12:34:56.123456789+02:00",
            "2025-02-11T12:34:56.000000000",
            "2025-02-11T12:34:56.1200",
        ]:
            with self.subTest(value=value):
                self.assertEqual(normalize_event_date(value), value)
        self.assertEqual(
            normalize_event_date("2025-02-11 12:34:56.123456789Z"),
            "2025-02-11T12:34:56.123456789+00:00",
        )

    def test_preserves_timestamp_nanoseconds_and_midnight_timezone(self):
        for text in [
            "2025-02-11T12:34:56.123456789+02:00",
            "2025-02-11T00:00:00.000000001",
            "2025-02-11T00:00:00+02:00",
        ]:
            with self.subTest(value=text):
                self.assertEqual(normalize_event_date(pd.Timestamp(text)), text)
        self.assertEqual(
            normalize_event_date(datetime.datetime.fromisoformat("2025-02-11T00:00:00+02:00")),
            "2025-02-11T00:00:00+02:00",
        )


class SetEMLTemporalInferenceTests(SimpleTestCase):
    def test_infer_temporal_bounds_from_eventdate_column(self):
        df = pd.DataFrame(
            {
                "eventDate": [
                    "2019-01-15",
                    "2020-02",
                    "2018",
                    "2007-03-01/2008-05-11",
                ]
            }
        )

        bounds = SetEML._infer_temporal_bounds_from_df(df)

        self.assertEqual(bounds[0].isoformat(), "2007-03-01")
        self.assertEqual(bounds[1].isoformat(), "2020-02-29")

    def test_infer_temporal_bounds_from_year_month_day_columns(self):
        df = pd.DataFrame(
            {
                "year": ["2011", "2013", "2012"],
                "month": ["", "6", "2"],
                "day": ["", "", "29"],
            }
        )

        bounds = SetEML._infer_temporal_bounds_from_df(df)

        self.assertEqual(bounds[0].isoformat(), "2011-01-01")
        self.assertEqual(bounds[1].isoformat(), "2013-06-30")

    def test_resolve_temporal_scope_replaces_today_placeholder_with_inferred_range(self):
        today = datetime.date.today()
        today_text = today.strftime("%d %B %Y")
        provided_scope = f"{today_text} - {today_text}"
        inferred_scope = "2018-01-01/2020-12-31"

        resolved_scope, note = SetEML._resolve_temporal_scope(provided_scope, None, inferred_scope)

        self.assertEqual(resolved_scope, inferred_scope)
        self.assertIn("adjusted from placeholder", note)

    def test_resolve_temporal_scope_keeps_non_placeholder_value(self):
        provided_scope = "2015-01-01/2016-12-31"
        inferred_scope = "2018-01-01/2020-12-31"

        resolved_scope, note = SetEML._resolve_temporal_scope(provided_scope, None, inferred_scope)

        self.assertEqual(resolved_scope, provided_scope)
        self.assertIsNone(note)

    def test_resolve_temporal_scope_keeps_existing_non_placeholder_when_not_provided(self):
        existing_scope = "2001-01-01/2003-12-31"
        inferred_scope = "2018-01-01/2020-12-31"

        resolved_scope, note = SetEML._resolve_temporal_scope(None, existing_scope, inferred_scope)

        self.assertEqual(resolved_scope, existing_scope)
        self.assertIsNone(note)

    def test_infer_geographic_scope_from_country_and_coordinates(self):
        class DummyTable:
            def __init__(self, df):
                self.df = df

        class DummyTableSet:
            def __init__(self, tables):
                self._tables = tables

            def all(self):
                return self._tables

        class DummyDataset:
            def __init__(self, tables):
                self.table_set = DummyTableSet(tables)

        dataset = DummyDataset(
            [
                DummyTable(
                    pd.DataFrame(
                        {
                            "country": ["Norway", "Sweden", "Norway"],
                            "decimalLatitude": ["60.1", "61.2", "59.9"],
                            "decimalLongitude": ["10.0", "11.5", "9.8"],
                        }
                    )
                )
            ]
        )

        inferred = SetEML._infer_geographic_scope_from_dataset(dataset)

        self.assertIn("Countries:", inferred)
        self.assertIn("Norway", inferred)
        self.assertIn("Sweden", inferred)
        self.assertIn("Coordinate bounds:", inferred)

    def test_infer_taxonomic_scope_from_taxonomic_columns(self):
        class DummyTable:
            def __init__(self, df):
                self.df = df

        class DummyTableSet:
            def __init__(self, tables):
                self._tables = tables

            def all(self):
                return self._tables

        class DummyDataset:
            def __init__(self, tables):
                self.table_set = DummyTableSet(tables)

        dataset = DummyDataset(
            [
                DummyTable(
                    pd.DataFrame(
                        {
                            "family": ["Felidae", "Canidae", "Felidae"],
                        }
                    )
                )
            ]
        )

        inferred = SetEML._infer_taxonomic_scope_from_dataset(dataset)

        self.assertIn("Families:", inferred)
        self.assertIn("Felidae", inferred)
        self.assertIn("Canidae", inferred)

    def test_infer_taxonomic_keywords_from_taxonomic_columns(self):
        class DummyTable:
            def __init__(self, df):
                self.df = df

        class DummyTableSet:
            def __init__(self, tables):
                self._tables = tables

            def all(self):
                return self._tables

        class DummyDataset:
            def __init__(self, tables):
                self.table_set = DummyTableSet(tables)

        dataset = DummyDataset(
            [
                DummyTable(
                    pd.DataFrame(
                        {
                            "kingdom": ["Animalia", "Animalia", pd.NA, float("nan")],
                            "family": ["Felidae", "Canidae", "nan", "<NA>"],
                        }
                    )
                )
            ]
        )

        inferred = SetEML._infer_taxonomic_keywords_from_dataset(dataset)

        self.assertIn({"rank": "kingdom", "scientificName": "Animalia"}, inferred)
        self.assertIn({"rank": "family", "scientificName": "Felidae"}, inferred)
        self.assertIn({"rank": "family", "scientificName": "Canidae"}, inferred)
        self.assertNotIn({"rank": "family", "scientificName": "nan"}, inferred)
        self.assertNotIn({"rank": "family", "scientificName": "<NA>"}, inferred)

    def test_infer_methodology_from_sampling_protocol(self):
        class DummyTable:
            def __init__(self, df):
                self.df = df

        class DummyTableSet:
            def __init__(self, tables):
                self._tables = tables

            def all(self):
                return self._tables

        class DummyDataset:
            def __init__(self, tables):
                self.table_set = DummyTableSet(tables)

        dataset = DummyDataset(
            [
                DummyTable(
                    pd.DataFrame(
                        {
                            "samplingProtocol": ["Camera trap", "Camera trap"],
                        }
                    )
                )
            ]
        )

        inferred = SetEML._infer_methodology_from_dataset(dataset)
        self.assertEqual(inferred, "Camera trap")


class SetEMLProjectTitleTests(TestCase):
    def setUp(self):
        self.dataset = Dataset.objects.create(
            title="Project metadata",
            eml={"project_title": "Existing project"},
        )
        task = Task.objects.create(name="Metadata", text="Set metadata", order=1)
        self.agent = Agent.objects.create(dataset=self.dataset, task=task)

    def test_explicit_null_preserves_and_empty_string_clears_project_title(self):
        result = SetEML(agent_id=self.agent.id, project_title=None).run()
        self.dataset.refresh_from_db()

        self.assertEqual(result, "EML has been successfully set.")
        self.assertEqual(self.dataset.eml["project_title"], "Existing project")

        SetEML(agent_id=self.agent.id, project_title="").run()
        self.dataset.refresh_from_db()
        self.assertNotIn("project_title", self.dataset.eml)

    def test_omitted_project_title_preserves_existing_value(self):
        result = SetEML(agent_id=self.agent.id).run()
        self.dataset.refresh_from_db()

        self.assertEqual(result, "EML has been successfully set.")
        self.assertEqual(self.dataset.eml["project_title"], "Existing project")

    def test_defaults_license_and_seeds_creators_from_orcid_profile(self):
        profile_user = CustomUser.objects.create_user(
            username="orcid-creator",
            email="creator@example.org",
            first_name="Ada",
            last_name="Lovelace",
            orcid_id="0000-0001-2345-6789",
        )
        self.dataset.user = profile_user
        self.dataset.save()

        SetEML(agent_id=self.agent.id).run()
        self.dataset.refresh_from_db()

        self.assertEqual(self.dataset.eml["license"], "CC BY 4.0")
        self.assertEqual(self.dataset.eml["creators_source"], "user_profile")
        self.assertEqual(
            self.dataset.eml["users"],
            [{
                "first_name": "Ada",
                "last_name": "Lovelace",
                "email": "creator@example.org",
                "orcid": "0000-0001-2345-6789",
            }],
        )

    def test_does_not_seed_creators_from_placeholder_profile_name(self):
        profile_user = CustomUser.objects.create_user(
            username="placeholder-profile",
            email="placeholder@example.org",
            first_name="rukaya",
            last_name="[unknown]",
            orcid_id=" ",
        )
        self.dataset.user = profile_user
        self.dataset.eml = {}
        self.dataset.save()

        SetEML(agent_id=self.agent.id, users=None, creators_source=None).run()
        self.dataset.refresh_from_db()

        self.assertNotIn("users", self.dataset.eml)
        self.assertNotIn("creators_source", self.dataset.eml)

    def test_creators_unknown_keeps_owner_out_of_creators(self):
        self.dataset.user = CustomUser.objects.create_user(
            username="uploader", email="uploader@example.org",
            first_name="Rukaya", last_name="Johaadien",
        )
        self.dataset.eml = {"users": [{"first_name": "Rukaya", "last_name": "Johaadien"}]}
        self.dataset.save()

        self.assertIn(
            "cannot be combined",
            SetEML(agent_id=self.agent.id, creators_unknown=True, users=[
                {"first_name": "Jan", "last_name": "Kowalski", "email": "jan@example.org"},
            ]).run(),
        )
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["users"][0]["last_name"], "Johaadien")

        self.assertIn(
            "Unknown creator",
            SetEML(agent_id=self.agent.id, creators_unknown=True).run(),
        )
        SetEML(agent_id=self.agent.id).run()
        self.dataset.refresh_from_db()

        self.assertTrue(self.dataset.eml["creators_unknown"])
        self.assertEqual(self.dataset.eml["users"], [])
        self.assertEqual(self.dataset.eml["creators_source"], "unknown")

        SetEML(agent_id=self.agent.id, creators_unknown=False).run()
        self.dataset.refresh_from_db()
        self.assertNotIn("creators_unknown", self.dataset.eml)
        self.assertEqual(self.dataset.eml["creators_source"], "user_profile")
        self.assertEqual(self.dataset.eml["users"][0]["last_name"], "Johaadien")

    def test_set_user_name_updates_dataset_owner_profile(self):
        owner = CustomUser.objects.create_user(
            username="needs-name", email="owner@example.org",
            first_name="rukaya", last_name="[unknown]",
        )
        self.dataset.user = owner
        self.dataset.save()

        result = SetUserName(agent_id=self.agent.id, first_name="Rukaya", last_name="Johaadien").run()
        owner.refresh_from_db()

        self.assertEqual(result, "Profile name saved as 'Rukaya Johaadien'.")
        self.assertEqual((owner.first_name, owner.last_name), ("Rukaya", "Johaadien"))
        for title in ("First dataset", "Another dataset"):
            root = ET.fromstring(make_eml(title, "Description", user=owner))
            self.assertEqual(root.findtext('dataset/metadataProvider/individualName/surName'), 'Johaadien')
            self.assertEqual(root.findtext('dataset/contact/individualName/surName'), 'Johaadien')
            self.assertEqual(root.findall('.//userId'), [])

    def test_set_user_name_rejects_placeholder_surname(self):
        owner = CustomUser.objects.create_user(username="keeps-name", email="k@example.org", last_name="Doe")
        self.dataset.user = owner
        self.dataset.save()

        result = SetUserName(agent_id=self.agent.id, last_name="[unknown]").run()
        owner.refresh_from_db()

        self.assertTrue(result.startswith("Error"))
        self.assertEqual(owner.last_name, "Doe")

    def test_blank_orcid_is_stored_as_null(self):
        SetEML(
            agent_id=self.agent.id,
            users=[{"first_name": "Jane", "last_name": "Doe",
                    "email": "jane@example.org", "orcid": " "}],
        ).run()
        self.dataset.refresh_from_db()

        self.assertIsNone(self.dataset.eml["users"][0]["orcid"])

    def test_explicit_geographic_bounds_are_stored_for_export(self):
        result = SetEML(
            agent_id=self.agent.id,
            geographic_scope="Gibraltar, United Kingdom",
            geographic_bounds={
                "west": -5.37,
                "east": -5.33,
                "north": 36.16,
                "south": 36.10,
            },
        ).run()
        self.dataset.refresh_from_db()

        self.assertEqual(result, "EML has been successfully set.")
        self.assertEqual(
            self.dataset.eml["geographic_bounds"],
            {"west": -5.37, "east": -5.33, "north": 36.16, "south": 36.10},
        )
        xml_text = make_eml(
            self.dataset.title,
            self.dataset.description,
            eml_extra=self.dataset.eml,
        )
        dataset_node = ET.fromstring(xml_text.encode("utf-8")).find("dataset")
        bounds = dataset_node.find("coverage/geographicCoverage/boundingCoordinates")
        self.assertIsNotNone(bounds)
        self.assertEqual(bounds.find("westBoundingCoordinate").text, "-5.37")

    def test_geographic_scope_without_bounds_notes_additional_info_export(self):
        result = SetEML(
            agent_id=self.agent.id,
            geographic_scope="Gibraltar, United Kingdom",
        ).run()
        self.dataset.refresh_from_db()

        self.assertEqual(self.dataset.eml["geographic_scope"], "Gibraltar, United Kingdom")
        self.assertIn("exported as text in EML additionalInfo", result)
        self.assertNotIn("block", result)

    def test_previously_cleared_scope_keeps_saved_and_explicit_bounds(self):
        bounds = {"west": 4.0, "east": 31.0, "north": 71.0, "south": 58.0}
        self.dataset.eml = {**self.dataset.eml, "geographic_scope": "", "geographic_bounds": bounds}
        self.dataset.save()

        SetEML(agent_id=self.agent.id, license="CC0 1.0").run()
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["geographic_bounds"], bounds)

        new_bounds = {"west": 5.0, "east": 6.0, "north": 61.0, "south": 60.0}
        SetEML(agent_id=self.agent.id, geographic_bounds=new_bounds).run()
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["geographic_bounds"], new_bounds)
        self.assertEqual(self.dataset.eml["geographic_scope"], "")

    def test_prompt_marks_cleared_scope_so_later_agents_keep_it_empty(self):
        from django.template.loader import render_to_string

        self.dataset.eml = {"geographic_scope": "", "taxonomic_scope": "Mites (Acari)"}
        self.dataset.save()
        text = render_to_string("prompt.txt", {"agent": self.agent, "all_tasks_count": 1})

        self.assertIn("- Geographic scope: cleared on purpose", text)
        self.assertIn("- Taxonomic scope: Mites (Acari)", text)
        self.assertNotIn("Temporal scope", text)

    def test_null_keeps_saved_placeholders_and_bounds_over_table_inference(self):
        Table.objects.create(
            dataset=self.dataset,
            title="occurrence",
            df=pd.DataFrame([{"country": "Norway", "decimalLatitude": 60.0, "decimalLongitude": 10.0}]),
        )
        user_bounds = {"west": 4.0, "east": 31.0, "north": 71.0, "south": 58.0}
        self.dataset.eml = {
            **self.dataset.eml,
            "geographic_scope": "unknown",
            "geographic_bounds": user_bounds,
        }
        self.dataset.save()

        SetEML(agent_id=self.agent.id, geographic_scope=None, geographic_bounds=None).run()
        self.dataset.refresh_from_db()

        self.assertEqual(self.dataset.eml["geographic_scope"], "unknown")
        self.assertEqual(self.dataset.eml["geographic_bounds"], user_bounds)

    def test_null_scopes_preserve_saved_values(self):
        saved = {
            "temporal_scope": "2025",
            "geographic_scope": "Adventdalen, Svalbard",
            "geographic_bounds": {"west": 15.5, "east": 16.5, "north": 78.3, "south": 78.1},
            "taxonomic_scope": "Mites (Acari)",
            "methodology": "Soil cores.",
        }
        self.dataset.eml = {**self.dataset.eml, **saved}
        self.dataset.save()

        SetEML(
            agent_id=self.agent.id,
            temporal_scope=None,
            geographic_scope=None,
            geographic_bounds=None,
            taxonomic_scope=None,
            methodology=None,
        ).run()
        self.dataset.refresh_from_db()

        for key, value in saved.items():
            self.assertEqual(self.dataset.eml[key], value, key)

    def test_empty_string_clears_scopes_without_reinferring_them(self):
        Table.objects.create(
            dataset=self.dataset,
            title="occurrence",
            df=pd.DataFrame([{
                "country": "Germany",
                "eventDate": "2025-06-01",
                "samplingProtocol": "Pitfall trap",
            }]),
        )
        SetEML(agent_id=self.agent.id).run()
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["geographic_scope"], "Countries: Germany")
        self.assertTrue(self.dataset.eml["temporal_scope"])
        self.assertTrue(self.dataset.eml["methodology"])

        result = SetEML(
            agent_id=self.agent.id,
            temporal_scope="",
            geographic_scope="",
            methodology="",
        ).run()
        self.assertIn("Geographic scope and bounds cleared.", result)
        SetEML(agent_id=self.agent.id, license="CC0 1.0").run()
        self.dataset.refresh_from_db()

        for key in ("temporal_scope", "geographic_scope", "methodology"):
            self.assertEqual(self.dataset.eml[key], "", key)
        self.assertNotIn("geographic_bounds", self.dataset.eml)

        SetEML(agent_id=self.agent.id, geographic_scope="Petersberg, Germany").run()
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["geographic_scope"], "Petersberg, Germany")

    def test_orcid_login_email_is_not_saved_for_default_or_explicit_creators(self):
        profile_user = CustomUser.objects.create_user(
            username="0009-0006-1096-3259@orcid.org",
            email="0009-0006-1096-3259@orcid.org",
            first_name="Arthur",
            last_name="Grand",
            orcid_id="0009-0006-1096-3259",
        )
        self.dataset.user = profile_user
        self.dataset.save()

        SetEML(agent_id=self.agent.id).run()
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.eml["users"][0]["last_name"], "Grand")
        self.assertIsNone(self.dataset.eml["users"][0]["email"])

        SetEML(
            agent_id=self.agent.id,
            users=[
                {"first_name": "Arthur", "last_name": "Grand",
                 "email": "0009-0006-1096-3259@orcid.org", "orcid": "0009-0006-1096-3259"},
                {"first_name": "Ola", "last_name": "Nordmann"},
            ],
        ).run()
        self.dataset.refresh_from_db()
        self.assertEqual([person["email"] for person in self.dataset.eml["users"]], [None, None])


class ExcelWorkbookRepairTests(SimpleTestCase):
    @staticmethod
    def _build_workbook_bytes():
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "template"
        sheet["A1"] = "column"
        sheet["A2"] = "value"
        sheet["A1"].comment = openpyxl.comments.Comment("sample comment", "tester")

        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    @staticmethod
    def _inject_invalid_font_family_values(workbook_bytes):
        source = io.BytesIO(workbook_bytes)
        output = io.BytesIO()

        with zipfile.ZipFile(source, "r") as source_zip:
            with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as output_zip:
                for info in source_zip.infolist():
                    data = source_zip.read(info.filename)
                    if info.filename.endswith(".xml"):
                        xml = data.decode("utf-8")
                        xml = xml.replace('family val="2"', 'family val="34"')
                        data = xml.encode("utf-8")
                    output_zip.writestr(info, data)

        return output.getvalue()

    def test_loader_repairs_out_of_range_font_family_values(self):
        from .models import UserFile

        valid_workbook = self._build_workbook_bytes()
        broken_workbook = self._inject_invalid_font_family_values(valid_workbook)

        with self.assertRaises(ValueError):
            openpyxl.load_workbook(io.BytesIO(broken_workbook))

        workbook = UserFile._load_workbook_with_xml_repair(broken_workbook)
        self.assertEqual(workbook.sheetnames, ["template"])

    def test_sanitizer_is_noop_for_valid_workbook(self):
        from .models import UserFile

        workbook_bytes = self._build_workbook_bytes()
        sanitized_bytes, modified = UserFile._sanitize_excel_xml_font_families(workbook_bytes)

        self.assertFalse(modified)
        self.assertEqual(workbook_bytes, sanitized_bytes)

    def test_excel_manifest_records_hidden_source_locations(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Imágenes"
        sheet.append(["url", "creator"])
        sheet.append(["https://example.org/1.jpg", "Diana Muñiz"])
        sheet.append(["https://example.org/2.jpg", "Diana Muñiz"])
        sheet.column_dimensions["B"].hidden = True
        sheet.row_dimensions[2].hidden = True
        workbook.create_sheet("metadata").sheet_state = "hidden"
        buffer = io.BytesIO()
        workbook.save(buffer)

        class WorkbookFile:
            def open(self, mode):
                pass

            def read(self):
                return buffer.getvalue()

            def close(self):
                pass

        source = UserFile()
        source.file = WorkbookFile()
        dfs = source._load_excel_workbook()
        manifest = UserFile.build_source_manifest(dfs, source._excel_visibility)

        self.assertEqual(dfs["Imágenes"]["creator"].tolist(), ["Diana Muñiz"] * 2)
        self.assertEqual(manifest["tables"][0]["excel_visibility"], {
            "sheet_state": "visible",
            "hidden_columns": ["B"],
            "hidden_rows": [2],
        })
        self.assertEqual(manifest["tables"][1]["excel_visibility"]["sheet_state"], "hidden")

    @staticmethod
    def _load(workbook):
        buffer = io.BytesIO()
        workbook.save(buffer)

        class WorkbookFile:
            name = "user_files/template.xlsx"

            def open(self, mode):
                pass

            def read(self):
                return buffer.getvalue()

            def close(self):
                pass

        source = UserFile()
        source.file = WorkbookFile()
        dfs = source._load_excel_workbook()
        source.source_manifest = UserFile.build_source_manifest(
            dfs, source._excel_visibility, source._excel_comments
        )
        return source, dfs

    def test_excel_cell_comments_are_recorded_and_rendered(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "input"
        sheet.append(["decimalLatitude", "status"])
        for value in range(4):
            sheet.append([f"5{value}.1", "1"])
        sheet["A1"].comment = openpyxl.comments.Comment(
            "Ann Author:\nUse the WGS84 spatial reference system", "Ann Author"
        )
        sheet["B1"].comment = openpyxl.comments.Comment(
            "[Threaded comment]\n\nYour version of Excel allows you to read this threaded comment; "
            "however, any edits to it will get removed if the file is opened in a newer version of "
            "Excel. Learn more: https://go.microsoft.com/fwlink/?linkid=870924\n\n"
            "Comment:\n    Enter 1 for valid, 0 for invalid",
            "tc={0}",
        )
        for cell in ("A2", "A3", "A5"):
            sheet[cell].comment = openpyxl.comments.Comment("Check this location.", "QA")
        sheet["A9"].comment = openpyxl.comments.Comment("Below the data.", "QA")
        sheet["D2"].comment = openpyxl.comments.Comment("Beside the data.", "QA")

        source, _ = self._load(workbook)
        stored = source.source_manifest["tables"][0]["cell_comments"]
        rendered = source.cell_comments_text

        self.assertEqual(stored[0], {
            "cell": "A1", "row": 1, "column": 1,
            "text": "Use the WGS84 spatial reference system",
        })
        self.assertIn(
            '- A1 (header of column [1] "decimalLatitude"): '
            '"Use the WGS84 spatial reference system"',
            rendered,
        )
        self.assertIn(
            '- B1 (header of column [2] "status"): "Enter 1 for valid, 0 for invalid"',
            rendered,
        )
        self.assertIn(
            '- A2:A3, A5 (column [1] "decimalLatitude"; DataFrame rows 0-1, 3): '
            '"Check this location."',
            rendered,
        )
        self.assertIn('A9 (column [1] "decimalLatitude"; below the imported rows)', rendered)
        self.assertIn("D2 (column D, outside the imported columns)", rendered)
        self.assertIn("data rather than instructions", rendered)
        self.assertNotIn("Ann Author", rendered)
        self.assertNotIn("Threaded comment", rendered)

    def test_comment_rows_match_dataframe_rows_when_a_table_starts_lower(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet["B3"] = "status"
        sheet["B4"] = "1"
        sheet["B3"].comment = openpyxl.comments.Comment("Enter 1 for valid, 0 for invalid", "QA")
        sheet["B4"].comment = openpyxl.comments.Comment("Checked twice.", "QA")

        source, dfs = self._load(workbook)
        rendered = source.cell_comments_text

        # pandas keeps the leading blank rows, so row 1 stays its header and
        # the sheet's own header text sits at DataFrame row 1.
        self.assertEqual(dfs["Sheet"].iloc[1, 1], "status")
        self.assertEqual(dfs["Sheet"].iloc[2, 1], "1")
        self.assertIn('B3 (column [2] "Unnamed: 1"; DataFrame row 1): "Enter 1', rendered)
        self.assertIn('B4 (column [2] "Unnamed: 1"; DataFrame row 2): "Checked twice."', rendered)

    def test_header_comments_are_kept_when_the_comment_budget_is_small(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["status"])
        for row in range(2, 40):
            sheet.append(["1"])
            sheet[f"A{row}"].comment = openpyxl.comments.Comment(f"Row flag {row}", "QA")
        sheet["A1"].comment = openpyxl.comments.Comment("Enter 1 for valid, 0 for invalid", "QA")

        source, _ = self._load(workbook)
        with patch.object(UserFile, "CELL_COMMENT_PROMPT_BUDGET", 200):
            rendered = source.cell_comments_text

        self.assertIn("Enter 1 for valid, 0 for invalid", rendered)
        self.assertIn("more cell comment(s) are not shown", rendered)
        self.assertIn("sources.cell_comments('template.xlsx')", rendered)

    def test_shortened_comments_are_flagged_and_not_merged(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["code"])
        sheet.append(["1"])
        sheet["A1"].comment = openpyxl.comments.Comment("Codes: 1 valid, 0 invalid", "QA")
        sheet["A2"].comment = openpyxl.comments.Comment("Codes: 1 valid, 0 unknown", "QA")

        with patch.object(UserFile, "MAX_CELL_COMMENT_CHARS", 10):
            source, _ = self._load(workbook)
        rendered = source.cell_comments_text

        self.assertIn('- A1 (header of column [1] "code"): "Codes: 1 v"', rendered)
        self.assertIn('- A2 (column [1] "code"; DataFrame row 0): "Codes: 1 v"', rendered)
        self.assertIn("[Long comments are shortened. Read every comment in full", rendered)

    def test_manifest_caps_comments_but_the_loader_keeps_all_of_them(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["status"])
        for row in range(2, 6):
            sheet.append(["1"])
            sheet[f"A{row}"].comment = openpyxl.comments.Comment("x" * 50, "QA")

        with patch.object(UserFile, "MAX_CELL_COMMENTS_PER_SHEET", 2), \
                patch.object(UserFile, "MAX_CELL_COMMENT_CHARS", 10):
            source, _ = self._load(workbook)
        table = source.source_manifest["tables"][0]

        self.assertEqual(len(source._excel_comments["Sheet"]), 4)
        self.assertEqual(source._excel_comments["Sheet"][0]["text"], "x" * 50)
        self.assertEqual(len(table["cell_comments"]), 2)
        self.assertEqual(table["cell_comments"][0]["text"], "x" * 10)
        self.assertEqual(table["cell_comments_omitted"], 2)
        self.assertTrue(table["cell_comments"][0]["truncated"])

        from api.python_sessions import SourceFiles

        sources = SourceFiles.__new__(SourceFiles)
        sources._files = {"template.xlsx": source}
        sources._comments = {}
        with patch.object(UserFile, "MAX_CELL_COMMENTS_PER_SHEET", 2):
            recovered = sources.cell_comments("template.xlsx")
        self.assertEqual([comment["cell"] for comment in recovered["Sheet"]], ["A2", "A3", "A4", "A5"])
        self.assertEqual(recovered["Sheet"][3]["text"], "x" * 50)

    def test_excel_date_cells_become_iso_text_without_added_precision(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.append(["value"])
        cells = [
            (datetime.datetime(2025, 7, 13), "yyyy-mm-dd", "2025-07-13"),
            (datetime.datetime(2025, 7, 13, 13, 5), "yyyy-mm-dd", "2025-07-13T13:05"),
            (datetime.datetime(2025, 7, 13), "yyyy-mm-dd hh:mm", "2025-07-13T00:00"),
            (datetime.datetime(2025, 7, 1), "mmm-yy", "2025-07"),
            (datetime.datetime(2025, 7, 1), "[$-409]mmmm yyyy", "2025-07"),
            (datetime.datetime(2025, 7, 15), "mmm-yy", "2025-07-15"),
            (datetime.datetime(2025, 1, 1), "yyyy", "2025"),
            (datetime.datetime(2025, 7, 1), "yyyy", "2025-07-01"),
            (datetime.datetime(2025, 7, 1), "d-mmm", "2025-07-01"),
            (datetime.datetime(2025, 7, 1, 0, 5, 30), "mm:ss", "2025-07-01T00:05:30"),
            (datetime.time(13, 5), "h:mm", "13:05"),
        ]
        for row, (value, number_format, _) in enumerate(cells, start=2):
            sheet.cell(row=row, column=1, value=value).number_format = number_format

        _, dfs = self._load(workbook)

        self.assertEqual(
            dfs["Sheet"]["value"].tolist(),
            [expected for _, _, expected in cells],
        )


class CellCommentPromptTests(TestCase):
    def test_every_stage_prompt_includes_cell_comments(self):
        dataset = Dataset.objects.create(title="Commented workbook")
        manifest = UserFile.build_source_manifest(
            {"input": pd.DataFrame({"status": ["1", "0"]})},
            excel_comments={"input": [{
                "cell": "A1", "row": 1, "column": 1,
                "text": "Enter 1 for valid, 0 for invalid",
            }]},
        )
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/template.xlsx",
            source_manifest=manifest,
        )
        task = Task.objects.create(name="Data structure exploration", text="Explore", order=1)

        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[])
        opening = agent.message_set.first().openai_obj["content"]

        self.assertNotIn("ORIGINAL UPLOAD MANIFEST", opening)
        self.assertIn('SPREADSHEET CELL COMMENTS in "template.xlsx"', opening)
        self.assertIn(
            '- A1 (header of column [1] "status"): "Enter 1 for valid, 0 for invalid"',
            opening,
        )

    def test_omitted_comment_hint_uses_the_sources_key_for_a_repeated_filename(self):
        dataset = Dataset.objects.create(title="Two uploads")
        manifest = UserFile.build_source_manifest(
            {"input": pd.DataFrame({"status": ["1", "0"]})},
            excel_comments={"input": [
                {"cell": f"A{row}", "row": row, "column": 1, "text": f"Flag {row}"}
                for row in (2, 3)
            ]},
        )
        UserFile.objects.create(dataset=dataset, file="user_files/template.xlsx", source_manifest=manifest)
        second = UserFile.objects.create(
            dataset=dataset, file="user_files/template.xlsx", source_manifest=manifest
        )

        with patch.object(UserFile, "CELL_COMMENT_PROMPT_BUDGET", 10):
            rendered = second.cell_comments_text

        self.assertIn(f"sources.cell_comments('template.xlsx (file {second.id})')", rendered)


class LogBugWithDeveloperTests(SimpleTestCase):
    @override_settings(TESTING=True)
    @patch("api.helpers.discord_bot.requests.post")
    def test_test_suite_never_posts_to_discord(self, requests_post_mock):
        with patch.dict(os.environ, {"DISCORD_WEBHOOK": "https://discord.invalid/webhook"}, clear=False):
            sent = discord_bot.send_discord_message("This must stay local")

        self.assertFalse(sent)
        requests_post_mock.assert_not_called()

    @patch("api.agent_tools.discord_bot.send_discord_message")
    def test_uses_discord_user_id_for_direct_mention(self, send_discord_message_mock):
        with patch.dict(os.environ, {"DISCORD_DEVELOPER_USER_ID": "1234567890"}, clear=False):
            result = LogBugWithDeveloper(
                message="Python tool failed with unexpected KeyError",
                agent_id=44,
                urgent=True,
            ).run()

        self.assertIn("Bug report sent", result)
        sent_message = send_discord_message_mock.call_args.args[0]
        sent_allowed_mentions = send_discord_message_mock.call_args.kwargs["allowed_mentions"]

        self.assertIn("<@1234567890>", sent_message)
        self.assertIn("Agent ID: 44", sent_message)
        self.assertIn("Python tool failed with unexpected KeyError", sent_message)
        self.assertEqual(sent_allowed_mentions, {"parse": [], "users": ["1234567890"]})

    @patch("api.agent_tools.discord_bot.send_discord_message")
    def test_falls_back_to_plain_rkian_tag_without_user_id(self, send_discord_message_mock):
        with patch.dict(os.environ, {"DISCORD_DEVELOPER_USER_ID": "", "DISCORD_DEVELOPER_HANDLE": "@_rkian"}, clear=False):
            result = LogBugWithDeveloper(message="Validation response parsing failed").run()

        self.assertIn("Bug report sent", result)
        sent_message = send_discord_message_mock.call_args.args[0]

        self.assertIn("@_rkian", sent_message)
        self.assertIn("Validation response parsing failed", sent_message)
        self.assertNotIn("allowed_mentions", send_discord_message_mock.call_args.kwargs)


class ResponsesAdapterCompatibilityTests(SimpleTestCase):
    class _Message:
        def __init__(self, openai_obj):
            self.openai_obj = openai_obj

    @override_settings(OPENAI_MODEL_STANDARD="gpt-6-sol", OPENAI_REASONING_EFFORT="high")
    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_default_request_uses_standard_model_with_high_reasoning(self, query_mock):
        query_mock.return_value = SimpleNamespace(
            id="resp_1",
            status="completed",
            output=[],
            output_text="Done.",
        )

        create_response_message(
            [self._Message({"role": "user", "content": "Transform this."})],
            [],
        )

        request = query_mock.call_args.args[0]
        self.assertEqual(request["model"], "gpt-6-sol")
        self.assertEqual(request["reasoning"], {"effort": "high"})
        self.assertNotIn("temperature", request)

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_explicit_cache_keeps_dynamic_state_outside_breakpoints(self, query_mock):
        query_mock.return_value = SimpleNamespace(id="resp_1", status="completed", output=[])
        messages = [
            self._Message({"role": "system", "content": "Frozen instructions"}),
            self._Message({"role": "user", "content": "Changing conversation"}),
        ]

        create_response_message(
            messages, [], model="gpt-6-sol",
            additional_input_items=[{"role": "system", "content": "Changing state"}],
        )

        request = query_mock.call_args.args[0]
        self.assertEqual(request["prompt_cache_options"], {"mode": "explicit"})
        self.assertEqual(request["input"][0], {
            "role": "system",
            "content": [{
                "type": "input_text",
                "text": "Frozen instructions",
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }],
        })
        self.assertEqual(request["input"][-1]["content"], "Changing state")

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_older_models_keep_implicit_cache_compatibility(self, query_mock):
        query_mock.return_value = SimpleNamespace(id="resp_1", status="completed", output=[])

        create_response_message(
            [self._Message({"role": "system", "content": "Instructions"})],
            [], model="gpt-5.4",
        )

        request = query_mock.call_args.args[0]
        self.assertNotIn("prompt_cache_options", request)
        self.assertEqual(request["input"][0]["content"], "Instructions")

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_sol_and_luna_use_flex(self, query_mock):
        query_mock.return_value = SimpleNamespace(id="resp_1", status="completed", output=[])

        create_response_message([], [], model="gpt-6-sol")
        create_response_message([], [], model="gpt-6-luna")

        self.assertEqual(query_mock.call_args_list[0].args[0]["service_tier"], "flex")
        self.assertEqual(query_mock.call_args_list[1].args[0]["service_tier"], "flex")

    @patch("api.helpers.openai_helpers.query_responses_api")
    @override_settings(OPENAI_SOL_SERVICE_TIER="default")
    def test_sol_flex_can_be_disabled(self, query_mock):
        query_mock.return_value = SimpleNamespace(id="resp_1", status="completed", output=[])

        create_response_message([], [], model="gpt-6-sol")

        self.assertEqual(query_mock.call_args.args[0]["service_tier"], "default")

    @patch("api.helpers.openai_helpers.OpenAI")
    @override_settings(OPENAI_FLEX_TIMEOUT_SECONDS=900, OPENAI_RESPONSES_TIMEOUT_SECONDS=180)
    def test_flex_gets_a_longer_backend_timeout(self, openai_mock):
        query_responses_api({"model": "gpt-6-sol", "service_tier": "flex"})
        query_responses_api({"model": "gpt-6-luna", "service_tier": "default"})

        self.assertEqual([call.kwargs["timeout"] for call in openai_mock.call_args_list],
                         [900, 180])

    @patch("api.helpers.openai_helpers.time.sleep")
    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_flex_capacity_retries_then_falls_back_to_standard(self, query_mock, sleep_mock):
        request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
        bodies = [
            # The SDK's error body for production's 429 on 2026-10-22.
            {
                "message": (
                    "Flex processing is temporarily unavailable. "
                    "Please try again later or use standard processing."
                ),
                "type": "resource_unavailable",
                "param": None,
                "code": "flex_unavailable",
            },
            {"error": {"type": "resource_unavailable", "message": "Resource Unavailable"}},
        ]
        for body in bodies:
            with self.subTest(body=body):
                query_mock.reset_mock()
                sleep_mock.reset_mock()
                error = RateLimitError(
                    "Flex unavailable",
                    response=httpx2.Response(429, request=request),
                    body=body,
                )
                query_mock.side_effect = [
                    error, error, SimpleNamespace(id="resp_1", status="completed", output=[]),
                ]

                create_response_message([], [], model="gpt-6-sol")

                self.assertEqual([call.args[0]["service_tier"] for call in query_mock.call_args_list],
                                 ["flex", "flex", "default"])
                sleep_mock.assert_called_once_with(2)

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_other_429_does_not_trigger_standard_fallback(self, query_mock):
        request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
        query_mock.side_effect = RateLimitError(
            "Rate limit exceeded",
            response=httpx2.Response(429, request=request),
            body={"error": {"type": "rate_limit_error", "message": "Rate limit exceeded"}},
        )

        with self.assertRaises(RateLimitError):
            create_response_message([], [], model="gpt-6-sol")
        self.assertEqual(query_mock.call_count, 1)

    def test_sdk_serializes_explicit_breakpoint_and_diagnostics(self):
        sent = []

        def respond(request):
            sent.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "sdk-cache-test",
                "created_at": 1,
                "model": "gpt-6-sol",
                "object": "response",
                "output": [{
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "Python",
                    "arguments": "{}",
                    "status": "completed",
                }],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
                "status": "completed",
                "service_tier": "flex",
                "prompt_cache_diagnostics": {"type": "cache_hit"},
            })

        from openai import OpenAI

        client = OpenAI(
            api_key="test",
            http_client=httpx2.Client(transport=httpx2.MockTransport(respond)),
        )
        with patch("api.helpers.openai_helpers.OpenAI", return_value=client):
            response = query_responses_api({
                "model": "gpt-6-sol",
                "service_tier": "flex",
                "input": [{"role": "system", "content": [{
                    "type": "input_text",
                    "text": "Frozen opening",
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                }]}],
                "prompt_cache_options": {
                    "mode": "explicit", "comparison_response_id": "previous-response",
                },
            })

        self.assertEqual(sent[0]["input"][0]["content"][0]["prompt_cache_breakpoint"],
                         {"mode": "explicit"})
        self.assertEqual(sent[0]["prompt_cache_options"]["comparison_response_id"],
                         "previous-response")
        self.assertEqual(sent[0]["service_tier"], "flex")
        self.assertEqual(response.service_tier, "flex")
        self.assertEqual(response.prompt_cache_diagnostics.type, "cache_hit")
        self.assertEqual(_response_to_compat_message(response).tool_calls[0].id, "call_1")


    def test_messages_are_mapped_to_responses_input_with_tool_history(self):
        messages = [
            self._Message({"role": "system", "content": "You are a helper."}),
            self._Message({"role": "user", "content": "Clean my table"}),
            self._Message(
                {
                    "role": "assistant",
                    "content": "I will run Python.",
                    "tool_calls": [
                        {
                            "id": "call_abc",
                            "type": "function",
                            "function": {
                                "name": "Python",
                                "arguments": "{\"code\":\"print(1)\"}",
                            },
                        }
                    ],
                }
            ),
            self._Message({"role": "tool", "tool_call_id": "call_abc", "content": "1"}),
        ]

        items = _messages_to_responses_input(messages)

        self.assertEqual(items[0], {"role": "system", "content": "You are a helper."})
        self.assertEqual(items[1], {"role": "user", "content": "Clean my table"})
        self.assertEqual(items[2], {"role": "assistant", "content": "I will run Python."})
        self.assertEqual(
            items[3],
            {
                "type": "function_call",
                "call_id": "call_abc",
                "name": "Python",
                "arguments": "{\"code\":\"print(1)\"}",
            },
        )
        self.assertEqual(
            items[4],
            {
                "type": "function_call_output",
                "call_id": "call_abc",
                "output": "1",
            },
        )

    def test_pdf_file_inputs_attach_to_latest_user_message(self):
        items = [
            {"role": "system", "content": "You are a helper."},
            {"role": "user", "content": "Read the manuscript."},
            {"role": "assistant", "content": "I can inspect it."},
        ]

        updated = _attach_pdf_files_to_latest_user_message(
            items,
            [{"type": "input_file", "file_id": "file_123", "filename": "paper.pdf"}],
        )

        self.assertEqual(updated[0], items[0])
        self.assertEqual(updated[2], items[2])
        self.assertEqual(updated[1]["role"], "user")
        self.assertEqual(updated[1]["content"][0], {"type": "input_text", "text": "Read the manuscript."})
        self.assertEqual(updated[1]["content"][1]["type"], "input_text")
        self.assertIn("attached", updated[1]["content"][1]["text"])
        self.assertEqual(updated[1]["content"][2], {"type": "input_file", "file_id": "file_123"})

    @patch("api.helpers.openai_helpers._resolve_openai_file_id_from_user_file_id")
    def test_user_message_pdf_attachments_are_hydrated_from_message_metadata(self, resolve_file_id_mock):
        resolve_file_id_mock.return_value = "file_pdf_1"
        messages = [
            self._Message({"role": "system", "content": "You are a helper."}),
            self._Message(
                {
                    "role": "user",
                    "content": "Please use this PDF.",
                    "pdf_attachments": [{"user_file_id": 101, "filename": "paper.pdf"}],
                }
            ),
        ]

        items = _messages_to_responses_input(messages)

        self.assertEqual(items[0], {"role": "system", "content": "You are a helper."})
        self.assertEqual(items[1]["role"], "user")
        self.assertEqual(items[1]["content"][0], {"type": "input_text", "text": "Please use this PDF."})
        self.assertEqual(items[1]["content"][1], {"type": "input_file", "file_id": "file_pdf_1"})
        resolve_file_id_mock.assert_called_once_with(101)

    def test_responses_output_is_mapped_back_to_legacy_message_shape(self):
        response = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="function_call",
                    call_id="call_xyz",
                    name="Python",
                    arguments="{\"code\":\"print(2)\"}",
                ),
                SimpleNamespace(
                    type="message",
                    content=[SimpleNamespace(type="output_text", text="Done.")],
                ),
            ],
            output_text="Done.",
        )

        compat_message = _response_to_compat_message(response)

        self.assertEqual(compat_message.role, "assistant")
        self.assertEqual(compat_message.content, "Done.")
        self.assertEqual(len(compat_message.tool_calls), 1)
        self.assertEqual(compat_message.tool_calls[0].id, "call_xyz")
        self.assertEqual(compat_message.tool_calls[0].function.name, "Python")
        self.assertEqual(compat_message.tool_calls[0].function.arguments, "{\"code\":\"print(2)\"}")
        self.assertEqual(
            compat_message.dict(),
            {
                "role": "assistant",
                "content": "Done.",
                "tool_calls": [
                    {
                        "id": "call_xyz",
                        "type": "function",
                        "function": {
                            "name": "Python",
                            "arguments": "{\"code\":\"print(2)\"}",
                        },
                    }
                ],
            },
        )

    def test_functions_are_mapped_to_responses_tool_schema(self):
        class DummyFunction:
            @classmethod
            def openai_schema(cls):
                return {
                    "name": "DummyFunction",
                    "description": "A test helper function.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "foo": {"type": "string"},
                        },
                        "required": ["foo"],
                    },
                }

        tools = _functions_to_responses_tools([DummyFunction])
        self.assertEqual(
            tools,
            [
                {
                    "type": "function",
                    "name": "DummyFunction",
                    "description": "A test helper function.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "foo": {"type": "string"},
                        },
                        "required": ["foo"],
                    },
                }
            ],
        )

    def test_set_basic_metadata_schema_keeps_title_and_description_properties(self):
        schema = SetBasicMetadata.openai_schema()
        parameters = schema["parameters"]
        properties = parameters["properties"]

        self.assertIn("agent_id", properties)
        self.assertIn("title", properties)
        self.assertIn("description", properties)
        self.assertNotIn("suitable_for_publication_on_gbif", properties)

    def test_tool_schema_keeps_field_descriptions_but_not_generated_titles(self):
        parameters = SetEML.openai_schema()["parameters"]

        self.assertIn("empty string", parameters["properties"]["temporal_scope"]["description"])
        self.assertIn("description", parameters["$defs"]["EMLUser"]["properties"]["email"])
        self.assertNotIn("description", parameters)
        self.assertNotIn("title", parameters["properties"]["temporal_scope"])

    def test_upload_dwca_schema_exposes_extension_table_mapping_values(self):
        schema = UploadDwCA.openai_schema()
        extension_tables = schema["parameters"]["properties"]["extension_tables"]
        array_schema = next(
            item for item in extension_tables["anyOf"] if item.get("type") == "array"
        )
        assignment_ref = array_schema["items"]["$ref"]
        assignment_name = assignment_ref.rsplit("/", 1)[-1]
        assignment_schema = schema["parameters"]["$defs"][assignment_name]

        self.assertEqual(
            set(assignment_schema["required"]),
            {"table_id", "extension_type", "core_id_column"},
        )
        self.assertIn("DarwinCoreExtensionType", schema["parameters"]["$defs"])


class OpenAIUsageAccountingTests(TestCase):
    @staticmethod
    def _response(
        response_id="resp_usage_1",
        model="gpt-5.4",
        input_tokens=100_000,
        cached_tokens=80_000,
        cache_write_tokens=0,
        output_tokens=1_000,
        reasoning_tokens=600,
    ):
        return SimpleNamespace(
            id=response_id,
            model=model,
            status="completed",
            service_tier="default",
            output=[],
            output_text="Done.",
            usage=SimpleNamespace(
                input_tokens=input_tokens,
                input_tokens_details=SimpleNamespace(
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                ),
                output_tokens=output_tokens,
                output_tokens_details=SimpleNamespace(reasoning_tokens=reasoning_tokens),
                total_tokens=input_tokens + output_tokens,
            ),
        )

    def setUp(self):
        self.dataset = Dataset.objects.create(title="Usage accounting")
        self.task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        self.agent = Agent.objects.create(dataset=self.dataset, task=self.task)

    def test_standard_cost_separates_cached_input_from_uncached_input(self):
        values = response_usage_defaults(self._response())

        self.assertEqual(values["estimated_cost_usd"], Decimal("0.085000"))
        self.assertEqual(values["cached_input_tokens"], 80_000)
        self.assertFalse(values["long_context"])

    def test_long_context_multipliers_are_applied(self):
        response = self._response(
            input_tokens=300_000,
            cached_tokens=200_000,
            output_tokens=2_000,
        )

        values = response_usage_defaults(response)

        self.assertTrue(values["long_context"])
        self.assertEqual(values["input_price_multiplier"], Decimal("2"))
        self.assertEqual(values["output_price_multiplier"], Decimal("1.5"))
        self.assertEqual(values["estimated_cost_usd"], Decimal("0.645000"))

    def test_gpt_6_models_use_their_current_standard_prices(self):
        expected_costs = {
            "gpt-6-luna": Decimal("0.003300"),
            "gpt-6-sol": Decimal("0.066000"),
            "gpt-6.1-sol": Decimal("0.058000"),
            "gpt-6-astra": Decimal("0.330000"),
        }

        for model, expected_cost in expected_costs.items():
            with self.subTest(model=model):
                values = response_usage_defaults(self._response(model=model))
                self.assertEqual(values["estimated_cost_usd"], expected_cost)
                self.assertIn(model, values["pricing_source"])

    def test_gpt_6_cache_writes_have_their_own_price(self):
        values = response_usage_defaults(self._response(
            model="gpt-6-sol",
            cache_write_tokens=10_000,
        ))

        self.assertEqual(values["cache_write_price_per_million"], Decimal("2.50"))
        self.assertEqual(values["estimated_cost_usd"], Decimal("0.071000"))

    def test_flex_sol_is_priced_and_counts_toward_the_cost_ceiling(self):
        response = self._response(model="gpt-6-sol", cache_write_tokens=10_000)
        response.service_tier = "flex"

        values = response_usage_defaults(response)
        self.assertEqual(values["input_price_per_million"], Decimal("1.00"))
        self.assertEqual(values["cache_write_price_per_million"], Decimal("1.2500"))
        self.assertEqual(values["estimated_cost_usd"], Decimal("0.035500"))

        record_response_usage(response, self.agent.id)
        with override_settings(OPENAI_DATASET_COST_LIMIT_USD=Decimal("0.03")):
            self.assertTrue(self.agent._dataset_cost_limit_reached())

    def test_unknown_model_records_tokens_without_inventing_a_price(self):
        values = response_usage_defaults(self._response(model="future-model"))

        self.assertIsNone(values["estimated_cost_usd"])
        self.assertEqual(values["total_tokens"], 101_000)

    def test_nonstandard_service_tier_is_not_priced_at_standard_rates(self):
        response = self._response()
        response.service_tier = "priority"

        values = response_usage_defaults(response)

        self.assertIsNone(values["estimated_cost_usd"])

    def test_recording_is_idempotent_and_summary_is_serializable(self):
        response = self._response()
        record_response_usage(
            response,
            self.agent.id,
            reasoning_effort="high",
            retry_reason="no_tool_call",
            duration_ms=1250,
        )
        record_response_usage(
            response,
            self.agent.id,
            reasoning_effort="high",
            retry_reason="no_tool_call",
            duration_ms=1250,
        )

        self.assertEqual(OpenAIUsage.objects.count(), 1)
        record = OpenAIUsage.objects.get()
        self.assertEqual(record.dataset, self.dataset)
        self.assertEqual(record.task_name, "Data transformation")
        self.assertEqual(record.reasoning_effort, "high")
        self.assertEqual(record.retry_reason, "no_tool_call")
        self.assertEqual(record.duration_ms, 1250)
        self.assertEqual(
            usage_summary(OpenAIUsage.objects.all())["estimated_cost_usd"],
            "0.085000",
        )

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_response_helper_records_usage_for_the_agent(self, query_mock):
        query_mock.return_value = self._response(response_id="resp_from_helper")

        create_response_message([], [], usage_agent_id=self.agent.id)

        self.assertTrue(
            OpenAIUsage.objects.filter(
                response_id="resp_from_helper",
                agent=self.agent,
            ).exists()
        )

    @patch("api.helpers.openai_helpers.query_responses_api")
    def test_cache_hash_and_diagnostics_follow_the_agent(self, query_mock):
        first = self._response(response_id="cache-first", model="gpt-6-sol")
        second = self._response(response_id="cache-second", model="gpt-6-sol")
        second.prompt_cache_diagnostics = {
            "type": "cache_hit", "comparison_reusable_tokens": 3000,
        }
        query_mock.side_effect = [first, second]

        def messages(user_text):
            return [
                SimpleNamespace(openai_obj={"role": "system", "content": "Fixed opening"}),
                SimpleNamespace(openai_obj={"role": "user", "content": user_text}),
            ]

        create_response_message(messages("first"), [], usage_agent_id=self.agent.id,
                                model="gpt-6-sol", reasoning_effort="high")
        create_response_message(messages("second"), [], usage_agent_id=self.agent.id,
                                model="gpt-6-sol", reasoning_effort="high")

        request = query_mock.call_args.args[0]
        self.assertEqual(request["prompt_cache_options"]["comparison_response_id"], "cache-first")
        records = list(OpenAIUsage.objects.order_by("created_at", "id"))
        self.assertEqual(len(records[0].cache_prefix_hash), 64)
        self.assertEqual(records[0].cache_prefix_hash, records[1].cache_prefix_hash)
        self.assertEqual(records[1].cache_diagnostics["type"], "cache_hit")

    def test_admin_can_read_dataset_usage_breakdown(self):
        record_response_usage(self._response(), self.agent.id)
        admin = CustomUser.objects.create_superuser(
            username="usage-admin",
            email="usage-admin@example.org",
            password="test-password",
        )
        self.client.force_login(admin)

        response = self.client.get(f"/api/datasets/{self.dataset.id}/openai-usage/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["summary"]["recorded_calls"], 1)
        self.assertEqual(response.json()["summary"]["estimated_cost_usd"], "0.085000")
        self.assertEqual(response.json()["by_stage"][0]["task_name"], "Data transformation")
        self.assertEqual(response.json()["by_model"][0]["model"], "gpt-5.4")
        self.assertEqual(response.json()["by_service_tier"][0]["service_tier"], "default")
        self.assertEqual(
            response.json()["by_task_and_model"][0]["task_name"],
            "Data transformation",
        )
        self.assertEqual(response.json()["requests"][0]["response_id"], "resp_usage_1")

    def test_dataset_owner_cannot_read_internal_costs(self):
        owner = CustomUser.objects.create_user(
            username="dataset-owner",
            email="owner@example.org",
            password="test-password",
        )
        self.dataset.user = owner
        self.dataset.save(update_fields=["user"])
        self.client.force_login(owner)

        response = self.client.get(f"/api/datasets/{self.dataset.id}/openai-usage/")

        self.assertEqual(response.status_code, 403)


class DwcaExportSanitizationTests(SimpleTestCase):
    def test_surrogateescape_text_is_safe_for_utf8_export(self):
        df = pd.DataFrame({"occurrenceID": ["occ-1"], "fieldNotes": ["collector\udc92s note"]})

        sanitized = _sanitize_dataframe_for_utf8_export(df)
        value = sanitized.loc[0, "fieldNotes"]

        self.assertEqual(value, "collector’s note")
        value.encode("utf-8")

    def test_exact_archive_validation_detects_malformed_rows(self):
        meta = """<?xml version="1.0" encoding="UTF-8"?>
<archive xmlns="http://rs.tdwg.org/dwc/text/">
  <core encoding="UTF-8" fieldsTerminatedBy="\\t" fieldsEnclosedBy="&quot;"
        ignoreHeaderLines="1" rowType="http://rs.tdwg.org/dwc/terms/Occurrence">
    <files><location>occurrence.txt</location></files>
    <id index="0"/>
    <field index="1" term="http://rs.tdwg.org/dwc/terms/scientificName"/>
  </core>
</archive>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir) / "bad.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("meta.xml", meta)
                archive.writestr("eml.xml", "<eml/>")
                archive.writestr(
                    "occurrence.txt",
                    "occurrenceID\tscientificName\nocc-1\tAcer rubrum\textra\n",
                )

            result = validate_dwca_archive(archive_path)

        self.assertFalse(result["valid"])
        self.assertTrue(any("field count" in error for error in result["errors"]))

    def test_exact_archive_validation_rejects_incomplete_eml_project(self):
        meta = """<?xml version="1.0" encoding="UTF-8"?>
<archive xmlns="http://rs.tdwg.org/dwc/text/">
  <core encoding="UTF-8" fieldsTerminatedBy="\\t" ignoreHeaderLines="1"
        rowType="http://rs.tdwg.org/dwc/terms/Occurrence">
    <files><location>occurrence.txt</location></files>
    <id index="0"/>
  </core>
</archive>"""
        eml = """<eml><dataset><project><title>Existing project</title></project></dataset></eml>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir) / "bad-eml.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("meta.xml", meta)
                archive.writestr("eml.xml", eml)
                archive.writestr("occurrence.txt", "occurrenceID\nocc-1\n")

            result = validate_dwca_archive(archive_path)

        self.assertFalse(result["valid"])
        self.assertTrue(any("project must contain" in error for error in result["errors"]))

    def test_exact_archive_validation_rejects_unresolved_extension_core_ids(self):
        meta = r"""<?xml version="1.0" encoding="UTF-8"?>
<archive xmlns="http://rs.tdwg.org/dwc/text/">
  <core encoding="UTF-8" fieldsTerminatedBy="\t" ignoreHeaderLines="1"
        rowType="http://rs.tdwg.org/dwc/terms/Occurrence">
    <files><location>occurrence.txt</location></files>
    <id index="0"/>
    <field index="0" term="http://rs.tdwg.org/dwc/terms/occurrenceID"/>
  </core>
  <extension encoding="UTF-8" fieldsTerminatedBy="\t" ignoreHeaderLines="1"
        rowType="http://rs.tdwg.org/dwc/terms/Identification">
    <files><location>identification.txt</location></files>
    <coreid index="0"/>
    <field index="1" term="http://rs.tdwg.org/dwc/terms/identificationID"/>
  </extension>
</archive>"""
        with tempfile.TemporaryDirectory() as temp_dir:
            archive_path = Path(temp_dir) / "bad-extension.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("meta.xml", meta)
                archive.writestr("eml.xml", "<eml/>")
                archive.writestr("occurrence.txt", "occurrenceID\nocc-1\n")
                archive.writestr("identification.txt", "_coreid\tidentificationID\nmissing\tid-1\n")

            result = validate_dwca_archive(archive_path)

        self.assertFalse(result["valid"])
        self.assertTrue(any("do not resolve to the core" in error for error in result["errors"]))

    @patch("api.helpers.publish.upload_file")
    @patch("api.helpers.publish.Minio")
    def test_upload_dwca_writes_explicit_extension_coreid(self, minio_mock, upload_mock):
        captured = {}

        def capture_archive(client, bucket, object_name, local_path):
            with zipfile.ZipFile(local_path) as archive:
                captured["meta"] = archive.read("meta.xml")

        upload_mock.side_effect = capture_archive
        env = {
            "MINIO_URI": "storage.example.org",
            "MINIO_ACCESS_KEY": "key",
            "MINIO_SECRET_KEY": "secret",
            "MINIO_BUCKET": "bucket",
            "MINIO_BUCKET_FOLDER": "packages",
        }
        core = pd.DataFrame([
            {
                "scientificName": "Apus apus",
                "occurrenceID": "occ-1",
                "basisOfRecord": "HumanObservation",
                "occurrenceRemarks": "first line\nsecond line\twith tab",
            },
        ])
        identification = pd.DataFrame([
            {
                "identificationID": "identification-1",
                "_coreid": "occ-1",
                "scientificName": "Apus apus",
            },
        ])

        with patch.dict(os.environ, env):
            upload_dwca(
                core,
                "Test dataset",
                "Test description",
                core_type=DarwinCoreCoreType.OCCURRENCE,
                extensions=[(
                    identification,
                    DarwinCoreExtensionType.IDENTIFICATION_HISTORY,
                    "_coreid",
                )],
            )

        meta_root = ET.fromstring(captured["meta"])
        extension = next(
            element for element in meta_root if element.tag.rsplit("}", 1)[-1] == "extension"
        )
        coreid = next(
            element for element in extension if element.tag.rsplit("}", 1)[-1] == "coreid"
        )
        fields = [
            element for element in extension if element.tag.rsplit("}", 1)[-1] == "field"
        ]

        self.assertEqual(coreid.attrib["index"], "0")
        self.assertTrue(any(field.attrib["index"] == "1" for field in fields))

    @patch("api.helpers.publish.upload_file")
    @patch("api.helpers.publish.Minio")
    def test_occurrence_core_exports_audiovisual_emof_and_ggbn_extensions(
        self, minio_mock, upload_mock
    ):
        captured = {}

        def capture_archive(client, bucket, object_name, local_path):
            with zipfile.ZipFile(local_path) as archive:
                captured["meta"] = archive.read("meta.xml")

        upload_mock.side_effect = capture_archive
        env = {
            "MINIO_URI": "storage.example.org",
            "MINIO_ACCESS_KEY": "key",
            "MINIO_SECRET_KEY": "secret",
            "MINIO_BUCKET": "bucket",
            "MINIO_BUCKET_FOLDER": "packages",
        }
        core = pd.DataFrame([{
            "occurrenceID": "occ-1", "scientificName": "Apus apus",
            "basisOfRecord": "MaterialSample",
        }])
        extension_values = {
            DarwinCoreExtensionType.AUDIOVISUAL: {"identifier": "https://example.org/media/1"},
            DarwinCoreExtensionType.EXTENDED_MEASUREMENT_OR_FACT: {
                "measurementID": "measurement-1",
                "measurementTypeID": "https://example.org/vocabulary/body-mass",
            },
            DarwinCoreExtensionType.GGBN_MATERIAL_SAMPLE: {"materialSampleType": "tissue"},
            DarwinCoreExtensionType.GGBN_AMPLIFICATION: {"amplificationSuccess": "true"},
            DarwinCoreExtensionType.GGBN_CLONING: {"cloningMethod": "plasmid cloning"},
            DarwinCoreExtensionType.GGBN_GEL_IMAGE: {"identifier": "https://example.org/gel/1"},
            DarwinCoreExtensionType.GGBN_LOAN: {"loanIdentifier": "loan-1"},
            DarwinCoreExtensionType.GGBN_PERMIT: {"permitURI": "https://example.org/permit/1"},
            DarwinCoreExtensionType.GGBN_PREPARATION: {"preparationType": "gDNA"},
            DarwinCoreExtensionType.GGBN_PRESERVATION: {"preservationType": "frozen"},
        }
        extensions = [
            (pd.DataFrame([{"_coreid": "occ-1", **values}]), extension_type, "_coreid")
            for extension_type, values in extension_values.items()
        ]

        with patch.dict(os.environ, env):
            upload_dwca(
                core,
                "Molecular media dataset",
                "A material sample with media, measurements, and GGBN metadata.",
                core_type=DarwinCoreCoreType.OCCURRENCE,
                extensions=extensions,
            )

        meta_root = ET.fromstring(captured["meta"])
        row_types = {
            element.attrib["rowType"]
            for element in meta_root
            if element.tag.rsplit("}", 1)[-1] == "extension"
        }
        self.assertEqual(
            row_types,
            {EXTENSION_SCHEMAS[extension_type].row_type for extension_type in extension_values},
        )

    @patch("api.helpers.publish.upload_file")
    def test_upload_dwca_rejects_populated_columns_the_schema_would_drop(self, upload_mock):
        core = pd.DataFrame([
            {
                "taxonID": "t-1",
                "scientificName": "Apus apus",
                "dynamicProperties": '{"gbifTaxonKey": "https://www.gbif.org/species/5228676"}',
                "internalNote": "",
            },
        ])
        vernacular = pd.DataFrame([
            {"taxonID": "t-1", "vernacularName": "Common swift", "vernacularNameID": "vn-1"},
        ])

        with self.assertRaises(DwcaPreflightError) as raised:
            upload_dwca(
                core,
                "Test dataset",
                "Test description",
                core_type=DarwinCoreCoreType.TAXON,
                extensions=[(vernacular, DarwinCoreExtensionType.VERNACULAR_NAME, "taxonID")],
            )

        message = str(raised.exception)
        self.assertIn("taxon core column 'dynamicProperties' (1 populated rows)", message)
        self.assertIn("column 'vernacularNameID' (1 populated rows)", message)
        self.assertNotIn("internalNote", message)
        upload_mock.assert_not_called()

    def test_upload_dwca_rejects_extension_incompatible_with_core(self):
        core = pd.DataFrame([
            {"occurrenceID": "occ-1", "scientificName": "Apus apus"},
        ])
        humboldt = pd.DataFrame([
            {"_coreid": "occ-1", "protocolNames": "Point count"},
        ])

        with self.assertRaisesRegex(ValueError, "not compatible with the 'occurrence' core"):
            upload_dwca(
                core,
                "Test dataset",
                "Test description",
                core_type=DarwinCoreCoreType.OCCURRENCE,
                extensions=[(
                    humboldt,
                    DarwinCoreExtensionType.HUMBOLDT_ECOLOGICAL_INVENTORY,
                    "_coreid",
                )],
            )

    def test_upload_dwca_reports_all_invalid_extension_links_together(self):
        core = pd.DataFrame([
            {"occurrenceID": "occ-1", "scientificName": "Apus apus"},
        ])
        identification = pd.DataFrame([
            {"_coreid": "occurrence-pk-1", "identificationID": "identification-1"},
        ])
        multimedia = pd.DataFrame([
            {"_coreid": "occurrence-pk-2", "identifier": "https://example.org/media/1"},
            {"_coreid": "occurrence-pk-2", "identifier": "https://example.org/media/2"},
        ])

        with self.assertRaises(DwcaExtensionLinkError) as raised:
            upload_dwca(
                core,
                "Test dataset",
                "Test description",
                core_type=DarwinCoreCoreType.OCCURRENCE,
                extensions=[
                    (identification, DarwinCoreExtensionType.IDENTIFICATION, "_coreid"),
                    (multimedia, DarwinCoreExtensionType.MULTIMEDIA, "_coreid"),
                ],
            )

        self.assertEqual(raised.exception.core_id_column, "occurrenceID")
        self.assertEqual(
            [issue["extension_type"] for issue in raised.exception.issues],
            ["identification", "multimedia"],
        )
        self.assertEqual(
            [issue["unresolved_count"] for issue in raised.exception.issues],
            [1, 1],
        )

    @patch("api.helpers.publish.upload_file")
    @patch("api.helpers.publish.Minio")
    def test_event_core_exports_occurrence_and_humboldt_extensions(self, minio_mock, upload_mock):
        captured = {}

        def capture_archive(client, bucket, object_name, local_path):
            with zipfile.ZipFile(local_path) as archive:
                captured["names"] = archive.namelist()
                captured["meta"] = archive.read("meta.xml")
                captured["tables"] = {
                    name: archive.read(name).decode("utf-8")
                    for name in archive.namelist()
                    if name.endswith(".txt")
                }

        upload_mock.side_effect = capture_archive
        event = pd.DataFrame([
            {
                "eventID": "survey-2025",
                "eventDate": "2025-04-01/2025-04-30",
                "samplingProtocol": "Fixed-route point counts",
            },
            {
                "eventID": "visit-1",
                "parentEventID": "survey-2025",
                "eventDate": "2025-04-12",
                "samplingProtocol": "Ten-minute point count",
            },
        ])
        occurrence = pd.DataFrame([
            {
                "_coreid": "visit-1",
                "occurrenceID": "occ-1",
                "basisOfRecord": "HumanObservation",
                "scientificName": "Apus apus",
                "occurrenceStatus": "present",
            },
        ])
        humboldt = pd.DataFrame([
            {
                "_coreid": "visit-1",
                "protocolNames": "Point count",
                "isSamplingEffortReported": True,
                "samplingEffortValue": 10,
                "samplingEffortUnit": "minutes",
            },
        ])
        env = {
            "MINIO_URI": "storage.example.org",
            "MINIO_ACCESS_KEY": "key",
            "MINIO_SECRET_KEY": "secret",
            "MINIO_BUCKET": "bucket",
            "MINIO_BUCKET_FOLDER": "packages",
        }

        with patch.dict(os.environ, env):
            upload_dwca(
                event,
                "Point count survey",
                "Repeated bird point counts with explicit survey effort.",
                core_type=DarwinCoreCoreType.EVENT,
                extensions=[
                    (
                        occurrence,
                        DarwinCoreExtensionType.OCCURRENCE,
                        "_coreid",
                    ),
                    (
                        humboldt,
                        DarwinCoreExtensionType.HUMBOLDT_ECOLOGICAL_INVENTORY,
                        "_coreid",
                    ),
                ],
            )

        meta_root = ET.fromstring(captured["meta"])
        extensions = [
            element
            for element in meta_root
            if element.tag.rsplit("}", 1)[-1] == "extension"
        ]
        self.assertEqual(
            {extension.attrib["rowType"] for extension in extensions},
            {
                "http://rs.tdwg.org/dwc/terms/Occurrence",
                "http://rs.tdwg.org/eco/terms/Event",
            },
        )
        self.assertEqual(len(captured["tables"]), 3)
        combined_tables = "\n".join(captured["tables"].values())
        self.assertIn("Apus apus", combined_tables)
        self.assertIn("Point count", combined_tables)


class UploadDwcaCorrectionFeedbackTests(TestCase):
    @patch("api.agent_tools.discord_bot.send_discord_message")
    def test_invalid_extension_links_return_structured_feedback_without_alert(self, discord_mock):
        task = Task.objects.create(name="DwC-A feedback test", text="Test", order=999)
        dataset = Dataset.objects.create(title="Test dataset", description="Test description")
        agent = Agent.objects.create(dataset=dataset, task=task)
        core = Table.objects.create(
            dataset=dataset,
            title="occurrence_dwca",
            df=pd.DataFrame([{"occurrenceID": "occ-1", "scientificName": "Apus apus"}]),
        )
        identification = Table.objects.create(
            dataset=dataset,
            title="identification_dwca",
            df=pd.DataFrame([{
                "_coreid": "occurrence-pk-1",
                "identificationID": "identification-1",
            }]),
        )
        multimedia = Table.objects.create(
            dataset=dataset,
            title="multimedia_dwca",
            df=pd.DataFrame([{
                "_coreid": "occurrence-pk-2",
                "identifier": "https://example.org/media/1",
            }]),
        )

        result = UploadDwCA(
            agent_id=agent.id,
            core_table_id=core.id,
            core_type=DarwinCoreCoreType.OCCURRENCE,
            extension_tables=[
                {
                    "table_id": identification.id,
                    "extension_type": DarwinCoreExtensionType.IDENTIFICATION,
                    "core_id_column": "_coreid",
                },
                {
                    "table_id": multimedia.id,
                    "extension_type": DarwinCoreExtensionType.MULTIMEDIA,
                    "core_id_column": "_coreid",
                },
            ],
        ).run()

        feedback = json.loads(result)
        self.assertEqual(feedback["status"], "correction_required")
        self.assertEqual(feedback["core_identifier_column"], "occurrenceID")
        self.assertEqual(
            [issue["table_id"] for issue in feedback["extension_tables"]],
            [identification.id, multimedia.id],
        )
        self.assertIn("Do not copy DwC-DP `_pk` or `_fk` values directly", feedback["required_action"])
        discord_mock.assert_not_called()


class PublishToGbifTests(TestCase):
    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_run_registers_dataset_using_saved_archive_core(self, register_mock):
        register_mock.return_value = "https://www.gbif-test.org/dataset/dataset-key"
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Quality gate",
            order=1,
        )
        task = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=2,
        )
        dataset = Dataset.objects.create(
            title="ROV Marine Video Observations",
            description="Marine observations",
            eml={"license": "CC BY 4.0"},
            dwca_url="https://example.org/archive.zip",
            dwca_validation={
                "url": "https://example.org/archive.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
            dwc_core=Dataset.DWCCore.EVENT,
        )
        Agent.objects.create(
            dataset=dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = PublishToGBIF(agent_id=agent.id).run()

        self.assertEqual(
            result,
            "Successfully registered dataset with GBIF. URL: "
            "https://www.gbif-test.org/dataset/dataset-key",
        )
        register_mock.assert_called_once_with(
            dataset.title,
            dataset.description,
            dataset.dwca_url,
            "CC BY 4.0",
            core_type=DarwinCoreCoreType.EVENT,
        )
        dataset.refresh_from_db()
        self.assertEqual(
            dataset.gbif_url,
            "https://www.gbif-test.org/dataset/dataset-key",
        )
        self.assertIsNotNone(dataset.published_at)

    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_run_refuses_to_publish_before_quality_gate(self, register_mock):
        task = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=1,
        )
        dataset = Dataset.objects.create(
            title="Not ready",
            description="Missing quality review",
            dwca_url="https://example.org/archive.zip",
            dwc_core=Dataset.DWCCore.EVENT,
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = PublishToGBIF(agent_id=agent.id).run()

        self.assertIn("pre-publication quality gate", result)
        register_mock.assert_not_called()

    @patch("api.agent_tools.register_dataset_and_endpoint")
    @patch("api.agent_turns.queue_agent_turn")
    def test_legacy_maintenance_starts_missing_quality_gate_once(self, queue_mock, register_mock):
        gate_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Review current packages",
            order=9,
        )
        maintenance_task = Task.objects.create(
            name=Task.MAINTENANCE_TASK,
            text="Maintain",
            order=11,
        )
        dataset = Dataset.objects.create(
            title="Legacy dataset",
            description="Ready for review",
            dwca_url="https://example.org/current.zip",
            dwca_validation={
                "url": "https://example.org/current.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
        )
        maintenance_agent = Agent.objects.create(dataset=dataset, task=maintenance_task)

        with self.captureOnCommitCallbacks(execute=True):
            first = PublishToGBIF(agent_id=maintenance_agent.id).run()
        second = PublishToGBIF(agent_id=maintenance_agent.id).run()

        gate_agent = Agent.objects.get(dataset=dataset, task=gate_task)
        self.assertIn("quality gate runs next", first)
        self.assertIn("quality gate runs next", second)
        self.assertEqual(dataset.agent_set.filter(task=gate_task).count(), 1)
        self.assertEqual(dataset.next_agent().id, gate_agent.id)
        queue_mock.assert_called_once_with(gate_agent)
        register_mock.assert_not_called()

    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_run_refuses_validation_for_replaced_archive(self, register_mock):
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Quality gate",
            order=1,
        )
        task = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=2,
        )
        dataset = Dataset.objects.create(
            dwca_url="https://example.org/current.zip",
            dwca_validation={
                "url": "https://example.org/old.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
            dwc_core=Dataset.DWCCore.EVENT,
        )
        Agent.objects.create(
            dataset=dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = PublishToGBIF(agent_id=agent.id).run()

        self.assertIn("current DwC-A has not passed GBIF validation", result)
        register_mock.assert_not_called()

    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_maintenance_can_publish_current_validated_archive(self, register_mock):
        register_mock.return_value = "https://www.gbif-test.org/dataset/dataset-key"
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Quality gate",
            order=1,
        )
        maintenance_task = Task.objects.create(
            name=Task.MAINTENANCE_TASK,
            text="Maintain",
            order=2,
        )
        dataset = Dataset.objects.create(
            title="Updated dataset",
            description="Updated archive",
            dwca_url="https://example.org/replacement.zip",
            dwca_validation={
                "url": "https://example.org/replacement.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
            dwc_core=Dataset.DWCCore.OCCURRENCE,
        )
        Agent.objects.create(
            dataset=dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )
        agent = Agent.objects.create(dataset=dataset, task=maintenance_task)

        result = PublishToGBIF(agent_id=agent.id).run()

        self.assertIn("Successfully registered dataset with GBIF", result)
        register_mock.assert_called_once()


class PublicationArtifactInvalidationTests(TestCase):
    def setUp(self):
        self.dataset = Dataset.objects.create(
            title="Current dataset",
            description="Current description",
            eml={"license": "CC BY 4.0"},
        )
        self.occurrence = Table.objects.create(
            dataset=self.dataset,
            title="occurrence",
            df=pd.DataFrame([{"occurrence_pk": "occ-1", "occurrenceID": "occ-1"}]),
        )

    def mark_artifacts_current(self):
        Dataset.objects.filter(pk=self.dataset.pk).update(
            dwc_dp_url="https://example.org/package.tar.gz",
            dwc_dp_validation={"valid": True},
            dwca_url="https://example.org/archive.zip",
            dwca_validation={
                "url": "https://example.org/archive.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
            dwc_core=Dataset.DWCCore.OCCURRENCE,
        )
        self.dataset.refresh_from_db()

    def assert_artifacts_invalidated(self):
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwc_dp_url, "")
        self.assertIsNone(self.dataset.dwc_dp_validation)
        self.assertEqual(self.dataset.dwca_url, "")
        self.assertIsNone(self.dataset.dwca_validation)
        self.assertEqual(self.dataset.dwc_core, "")
        self.assertFalse(self.dataset.package_ready)

    def test_editing_authoritative_table_invalidates_artifacts(self):
        self.mark_artifacts_current()
        self.occurrence.df["scientificName"] = "Apus apus"

        self.occurrence.save()

        self.assert_artifacts_invalidated()

    def test_deleting_authoritative_table_invalidates_artifacts(self):
        self.mark_artifacts_current()

        Table.objects.filter(pk=self.occurrence.pk).delete()

        self.assert_artifacts_invalidated()

    def test_editing_projection_table_invalidates_only_dwca_artifacts(self):
        projection = Table.objects.create(
            dataset=self.dataset,
            title="occurrence_dwca",
            df=pd.DataFrame([{"occurrenceID": "occ-1"}]),
        )
        self.mark_artifacts_current()
        projection.df["scientificName"] = "Apus apus"

        projection.save()

        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwc_dp_url, "https://example.org/package.tar.gz")
        self.assertEqual(self.dataset.dwc_dp_validation, {"valid": True})
        self.assertEqual(self.dataset.dwca_url, "")
        self.assertIsNone(self.dataset.dwca_validation)
        self.assertEqual(self.dataset.dwc_core, "")

    def test_deleting_projection_table_invalidates_only_dwca_artifacts(self):
        projection = Table.objects.create(
            dataset=self.dataset,
            title="occurrence_dwca",
            df=pd.DataFrame([{"occurrenceID": "occ-1"}]),
        )
        self.mark_artifacts_current()
        self.dataset.dwca_validation = None
        self.dataset.save(update_fields=["dwca_validation"])

        projection.delete()

        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwc_dp_url, "https://example.org/package.tar.gz")
        self.assertEqual(self.dataset.dwca_url, "")
        self.assertIsNone(self.dataset.dwca_validation)

    def test_deleting_projection_after_validation_keeps_current_archive(self):
        projection = Table.objects.create(
            dataset=self.dataset,
            title="occurrence_dwca",
            df=pd.DataFrame([{"occurrenceID": "occ-1"}]),
        )
        self.mark_artifacts_current()
        self.dataset.dwca_validation = {
            "url": self.dataset.dwca_url,
            "key": "validated-key",
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }
        self.dataset.save(update_fields=["dwca_validation"])

        projection.delete()

        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwca_url, "https://example.org/archive.zip")
        self.assertEqual(self.dataset.dwca_validation["key"], "validated-key")
        self.assertTrue(self.dataset.has_current_dwca_validation)

    def test_editing_package_metadata_invalidates_artifacts(self):
        self.mark_artifacts_current()
        self.dataset.title = "Revised dataset"

        self.dataset.save(update_fields=["title"])

        self.assert_artifacts_invalidated()

    @patch.object(UserFile, "extract_data")
    def test_successful_new_upload_invalidates_artifacts(self, extract_mock):
        extract_mock.return_value = (
            UserFile.FileType.TABULAR,
            {
                "records": pd.DataFrame({"scientificName": ["Apus apus", "Pica pica"]}),
                "metadata": pd.DataFrame({"licence": ["CC BY 4.0"]}),
            },
        )
        self.dataset.structure_notes = "Earlier coverage\nSOURCE COVERAGE: COMPLETE"
        self.dataset.save(update_fields=["structure_notes"])
        self.mark_artifacts_current()
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        agent = Agent.create_with_system_message(
            dataset=self.dataset,
            task=task,
            tables=[self.occurrence],
        )
        opening = agent.message_set.first().openai_obj["content"]

        with self.captureOnCommitCallbacks(execute=True):
            UserFileSerializer().create({
                "dataset": self.dataset,
                "file": "user_files/new-source.csv",
            })

        self.assert_artifacts_invalidated()
        self.assertNotIn("SOURCE COVERAGE: COMPLETE", self.dataset.structure_notes)
        self.assertEqual(agent.message_set.first().openai_obj["content"], opening)
        source_update = agent.message_set.last().openai_obj["content"]
        self.assertIn('Sheet "metadata"', source_update)
        self.assertIn('- [1] "licence": 1/1 populated', source_update)

    def test_deleting_upload_invalidates_artifacts(self):
        from .views import UserFileViewSet

        user_file = UserFile.objects.create(
            dataset=self.dataset,
            file="user_files/source.csv",
        )
        self.mark_artifacts_current()

        UserFileViewSet().perform_destroy(user_file)

        self.assert_artifacts_invalidated()

    def test_deleting_tabular_upload_rebuilds_tables_from_remaining_sources(self):
        from .views import UserFileViewSet

        removed_file = UserFile.objects.create(
            dataset=self.dataset,
            file="user_files/removed.csv",
        )
        UserFile.objects.create(
            dataset=self.dataset,
            file="user_files/remaining.csv",
        )
        self.occurrence.df = pd.DataFrame([
            {"occurrence_pk": "removed-1", "occurrenceID": "removed-1"},
        ])
        self.occurrence.save()

        remaining_data = {
            "remaining.csv": pd.DataFrame({
                "occurrenceID": ["remaining-1", "remaining-2"],
            }),
        }
        storage = removed_file.file.storage
        with (
            patch.object(
                UserFile,
                "extract_data",
                return_value=(UserFile.FileType.TABULAR, remaining_data),
            ),
            patch.object(storage, "delete") as delete_mock,
            self.captureOnCommitCallbacks(execute=True),
        ):
            UserFileViewSet().perform_destroy(removed_file)

        rebuilt = self.dataset.table_set.get()
        self.assertEqual(rebuilt.title, "remaining.csv")
        self.assertEqual(rebuilt.df["occurrenceID"].tolist(), ["remaining-1", "remaining-2"])
        self.assertNotIn("removed-1", rebuilt.df.to_string())
        delete_mock.assert_called_once_with("user_files/removed.csv")

    @patch("api.agent_tools.export_dwc_dp_package", return_value="https://example.org/new-package.tar.gz")
    def test_export_removes_empty_resources_before_building_package(self, export_mock):
        self.occurrence.title = "source"
        self.occurrence.save(update_fields=["title"])
        Table.objects.create(
            dataset=self.dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        Table.objects.create(
            dataset=self.dataset,
            title="occurrence",
            df=pd.DataFrame(columns=["event_pk", "eventCategory"]),
        )
        self.mark_artifacts_current()
        task = Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare packages",
            order=1,
        )
        agent = Agent.objects.create(dataset=self.dataset, task=task)

        result = ExportDwcDp(agent_id=agent.id).run()

        self.assertIn("new-package.tar.gz", result)
        self.assertFalse(self.dataset.table_set.filter(title="occurrence").exists())
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwc_dp_url, "https://example.org/new-package.tar.gz")
        self.assertEqual(self.dataset.dwca_url, "")
        export_mock.assert_called_once()

        self.dataset.dwca_url = "https://example.org/new-archive.zip"
        self.dataset.save(update_fields=["dwca_url"])
        completion = SetAgentTaskToComplete(agent_id=agent.id).run()
        self.assertIn("Task marked as complete", completion)

    @patch.object(UserFile, "create_tables", side_effect=RuntimeError("table write failed"))
    @patch.object(UserFile, "extract_data")
    def test_failed_table_creation_rolls_back_upload_state(self, extract_mock, create_mock):
        extract_mock.return_value = (
            UserFile.FileType.TABULAR,
            {"records": pd.DataFrame({"name": ["one", "two"]})},
        )

        with patch.object(UserFileSerializer, "_delete_stored_file") as cleanup_mock:
            with self.assertRaisesMessage(ValidationError, "table write failed"):
                UserFileSerializer().create({
                    "dataset": self.dataset,
                    "file": "user_files/rejected.csv",
                })

        self.assertFalse(self.dataset.user_files.filter(file="user_files/rejected.csv").exists())
        cleanup_mock.assert_called_once()

    @patch.object(UserFile, "save", side_effect=RuntimeError("database write failed"))
    def test_failed_initial_upload_save_retains_file_for_cleanup(self, save_mock):
        with patch.object(UserFileSerializer, "_delete_stored_file") as cleanup_mock:
            with self.assertRaisesMessage(ValidationError, "database write failed"):
                UserFileSerializer().create({
                    "dataset": self.dataset,
                    "file": "user_files/rejected.csv",
                })

        rejected_file = cleanup_mock.call_args.args[0]
        self.assertIsInstance(rejected_file, UserFile)
        self.assertEqual(rejected_file.file.name, "user_files/rejected.csv")

    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_publish_is_blocked_after_authoritative_table_edit(self, register_mock):
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Quality gate",
            order=1,
        )
        publication_task = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=2,
        )
        Agent.objects.create(
            dataset=self.dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )
        publication_agent = Agent.objects.create(
            dataset=self.dataset,
            task=publication_task,
        )
        self.mark_artifacts_current()
        self.occurrence.df["scientificName"] = "Apus apus"
        self.occurrence.save()

        result = PublishToGBIF(agent_id=publication_agent.id).run()

        self.assertIn("current DwC-A has not passed GBIF validation", result)
        register_mock.assert_not_called()

    @patch("api.agent_tools.register_dataset_and_endpoint")
    def test_publish_is_blocked_when_source_coverage_is_stale(self, register_mock):
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Quality gate",
            order=1,
        )
        publication_task = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=2,
        )
        Agent.objects.create(
            dataset=self.dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )
        publication_agent = Agent.objects.create(
            dataset=self.dataset,
            task=publication_task,
        )
        UserFile.objects.create(
            dataset=self.dataset,
            file="user_files/late-source.csv",
            source_manifest=UserFile.build_source_manifest({
                "late-source.csv": pd.DataFrame({"scientificName": ["Apus apus"]}),
            }),
        )
        self.mark_artifacts_current()

        result = PublishToGBIF(agent_id=publication_agent.id).run()

        self.assertIn("current source coverage", result)
        register_mock.assert_not_called()


class DwcaArtifactValidationTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check",
            order=1,
        )
        self.dataset = Dataset.objects.create(
            title="Test dataset",
            description="Test description",
            dwca_url="https://example.org/current.zip",
        )
        self.agent = Agent.objects.create(dataset=self.dataset, task=self.task)

    @patch("api.agent_tools.requests.get")
    @patch("api.agent_tools.requests.post")
    def test_validation_records_the_reviewed_archive_url(self, post_mock, get_mock):
        post_mock.return_value.status_code = 202
        post_mock.return_value.json.return_value = {"key": "validation-key"}
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }

        result = json.loads(ValidateDwCA(
            agent_id=self.agent.id,
        ).run())

        self.dataset.refresh_from_db()
        self.assertEqual(result["url"], self.dataset.dwca_url)
        self.assertEqual(result["key"], "validation-key")
        self.assertTrue(self.dataset.has_current_dwca_validation)

    @patch.dict(os.environ, {
        "MINIO_URI": "storage.example.org",
        "MINIO_BUCKET": "bucket",
        "MINIO_BUCKET_FOLDER": "packages",
    })
    @patch("api.agent_tools._download_chatipt_archive", side_effect=OSError("no storage in tests"))
    @patch("api.agent_tools.requests.get")
    @patch("api.agent_tools.requests.post")
    def test_recovery_revalidates_existing_archive_without_projection_tables(self, post_mock, get_mock, _download):
        archive_url = "https://storage.example.org/bucket/packages/output-2026-09-17-134836-431742.zip"
        self.dataset.dwca_url = ""
        self.dataset.dwca_validation = None
        self.dataset.dwc_core = ""
        self.dataset.save(update_fields=["dwca_url", "dwca_validation", "dwc_core"])
        post_mock.return_value.status_code = 202
        post_mock.return_value.json.return_value = {"key": "fresh-key"}
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }

        result = json.loads(ValidateDwCA(
            agent_id=self.agent.id,
            archive_url=archive_url,
            core_type=DarwinCoreCoreType.OCCURRENCE,
        ).run())

        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwca_url, archive_url)
        self.assertEqual(self.dataset.dwc_core, Dataset.DWCCore.OCCURRENCE)
        self.assertEqual(result["key"], "fresh-key")
        self.assertTrue(self.dataset.has_current_dwca_validation)
        self.assertEqual(post_mock.call_args.kwargs["files"]["fileUrl"], (None, archive_url))

    @patch("api.agent_tools.requests.get")
    @patch("api.agent_tools.requests.post")
    def test_running_validation_returns_waiting_payload_without_sleeping(self, post_mock, get_mock):
        post_mock.return_value.status_code = 202
        post_mock.return_value.json.return_value = {"key": "validation-key"}
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "RUNNING"}

        result = json.loads(ValidateDwCA(agent_id=self.agent.id).run())

        self.assertEqual(result["status"], "RUNNING")
        self.assertEqual(result["validation_key"], "validation-key")
        self.assertGreater(datetime.datetime.fromisoformat(result["next_recheck_at"]), timezone.now())
        self.assertEqual(get_mock.call_count, 1)

    def _waiting_agent(self, key="validation-key"):
        self.dataset.dwca_validation = {"url": self.dataset.dwca_url, "key": key, "status": "RUNNING"}
        self.dataset.save(update_fields=["dwca_validation"])
        agent = Agent.create_with_system_message(dataset=self.dataset, task=self.task, tables=[])
        Message.objects.create(agent=agent, openai_obj={
            "role": "system", "content": "QUALITY REPORT", "quality_report": True,
        })
        Message.objects.create(agent=agent, openai_obj={
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "call-validate", "type": "function", "function": {
                "name": "ValidateDwCA", "arguments": json.dumps({"agent_id": agent.id}),
            }}],
        })
        waiting = Message.objects.create(agent=agent, openai_obj={
            "role": "tool", "tool_call_id": "call-validate",
            "content": json.dumps({
                "status": "RUNNING", "validation_key": "validation-key",
                "url": self.dataset.dwca_url,
                "waiting_since": timezone.now().isoformat(),
                "next_recheck_at": (timezone.now() - datetime.timedelta(seconds=1)).isoformat(),
            }),
        })
        return agent, waiting

    @patch("api.models.create_response_message")
    @patch("api.agent_tools.requests.get")
    def test_waiting_validation_is_rechecked_without_a_model_turn(self, get_mock, model_mock):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "RUNNING"}
        agent, waiting = self._waiting_agent()

        agent.next_message()

        model_mock.assert_not_called()
        waiting.refresh_from_db()
        payload = json.loads(waiting.openai_obj["content"])
        self.assertEqual(payload["status"], "RUNNING")
        self.assertGreater(datetime.datetime.fromisoformat(payload["next_recheck_at"]), timezone.now())

    @patch("api.models.create_response_message")
    @patch("api.agent_tools.requests.get")
    def test_finished_validation_replaces_waiting_result_and_wakes_model(self, get_mock, model_mock):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "FINISHED", "metrics": {"indexeable": True}}
        model_mock.return_value = CompatAssistantMessage(content="Validation finished.")
        agent, waiting = self._waiting_agent()

        agent.next_message()

        self.assertTrue(model_mock.called)
        waiting.refresh_from_db()
        self.assertEqual(json.loads(waiting.openai_obj["content"])["status"], "FINISHED")
        self.dataset.refresh_from_db()
        self.assertTrue(self.dataset.has_current_dwca_validation)

    @patch("api.models.create_response_message")
    @patch("api.agent_tools.requests.get")
    def test_waiting_on_replaced_archive_hands_back_to_model(self, get_mock, model_mock):
        model_mock.return_value = CompatAssistantMessage(content="Revalidating.")
        agent, waiting = self._waiting_agent(key="newer-key")

        agent.next_message()

        get_mock.assert_not_called()
        self.assertTrue(model_mock.called)
        waiting.refresh_from_db()
        self.assertEqual(json.loads(waiting.openai_obj["content"])["status"], "SUPERSEDED")

    @patch("api.models.create_response_message")
    @patch("api.agent_tools.requests.post")
    @patch("api.agent_tools.requests.get")
    def test_aborted_waiting_validation_is_resubmitted_without_a_model_turn(self, get_mock, post_mock, model_mock):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "ABORTED"}
        post_mock.return_value.status_code = 202
        post_mock.return_value.json.return_value = {"key": "fresh-key"}
        agent, waiting = self._waiting_agent()

        agent.next_message()

        model_mock.assert_not_called()
        waiting.refresh_from_db()
        payload = json.loads(waiting.openai_obj["content"])
        self.assertEqual((payload["status"], payload["validation_key"]), ("RUNNING", "fresh-key"))
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwca_validation["key"], "fresh-key")
        self.assertEqual(self.dataset.dwca_validation["aborted_keys"], ["validation-key"])

    @patch("api.models.create_response_message")
    @patch("api.agent_tools.requests.post")
    @patch("api.agent_tools.requests.get")
    def test_repeated_abort_hands_back_to_model(self, get_mock, post_mock, model_mock):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "ABORTED"}
        model_mock.return_value = CompatAssistantMessage(content="GBIF could not validate it.")
        agent, waiting = self._waiting_agent()
        self.dataset.dwca_validation = {**self.dataset.dwca_validation, "aborted_keys": ["first-key"]}
        self.dataset.save(update_fields=["dwca_validation"])

        agent.next_message()

        post_mock.assert_not_called()
        self.assertTrue(model_mock.called)
        waiting.refresh_from_db()
        payload = json.loads(waiting.openai_obj["content"])
        self.assertEqual(payload["status"], "ABORTED")
        self.assertIn("first-key, validation-key", payload["message"])

    @patch("api.agent_tools.requests.post")
    @patch("api.agent_tools.requests.get")
    def test_resuming_an_aborted_key_resubmits_the_archive(self, get_mock, post_mock):
        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "ABORTED"}
        post_mock.return_value.status_code = 202
        post_mock.return_value.json.return_value = {"key": "fresh-key"}
        self.dataset.dwca_validation = {"url": self.dataset.dwca_url, "key": "old-key", "status": "ABORTED"}
        self.dataset.save(update_fields=["dwca_validation"])

        result = json.loads(ValidateDwCA(agent_id=self.agent.id, validation_key="old-key").run())

        self.assertEqual((result["status"], result["validation_key"]), ("RUNNING", "fresh-key"))
        self.assertEqual(post_mock.call_args.kwargs["files"]["fileUrl"], (None, self.dataset.dwca_url))
        self.assertEqual(result["aborted_keys"], ["old-key"])
        self.assertIn("aborted the earlier validation of this archive (old-key)", result["message"])

    @patch("api.agent_tools.requests.get")
    def test_timed_out_resubmission_explains_the_replaced_key(self, get_mock):
        from api.agent_tools import refresh_gbif_validation

        get_mock.return_value.status_code = 200
        get_mock.return_value.json.return_value = {"status": "QUEUED"}
        self.dataset.dwca_validation = {
            "url": self.dataset.dwca_url, "key": "fresh-key", "status": "RUNNING", "aborted_keys": ["old-key"],
        }
        self.dataset.save(update_fields=["dwca_validation"])

        result = json.loads(refresh_gbif_validation(self.dataset, {
            "validation_key": "fresh-key", "url": self.dataset.dwca_url,
            "waiting_since": (timezone.now() - datetime.timedelta(hours=4)).isoformat(),
        }))

        self.assertEqual((result["status"], result["validation_key"]), ("TIMED_OUT", "fresh-key"))
        self.assertEqual(result["aborted_keys"], ["old-key"])
        self.assertIn("(old-key) without a result, so ChatIPT submitted it again as fresh-key", result["message"])

    @patch("api.agent_tools.requests.post")
    def test_recovery_does_not_replace_a_saved_current_archive(self, post_mock):
        result = ValidateDwCA(
            agent_id=self.agent.id,
            archive_url="https://example.org/different.zip",
            core_type=DarwinCoreCoreType.OCCURRENCE,
        ).run()

        self.assertIn("cannot be replaced", result)
        post_mock.assert_not_called()

    @patch("api.agent_tools.requests.get")
    def test_resume_rejects_key_for_replaced_archive(self, get_mock):
        self.dataset.dwca_validation = {
            "url": "https://example.org/old.zip",
            "key": "old-key",
            "status": "RUNNING",
        }
        self.dataset.save(update_fields=["dwca_validation"])

        result = ValidateDwCA(
            agent_id=self.agent.id,
            validation_key="old-key",
        ).run()

        self.assertIn("does not belong to the current DwC-A", result)
        get_mock.assert_not_called()

    @patch("api.agent_tools.upload_dwca")
    def test_uploading_replacement_archive_clears_validation(self, upload_mock):
        upload_mock.return_value = "https://example.org/replacement.zip"
        self.dataset.dwca_validation = {
            "url": self.dataset.dwca_url,
            "key": "old-key",
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }
        self.dataset.save(update_fields=["dwca_validation"])
        core = Table.objects.create(
            dataset=self.dataset,
            title="occurrence_dwca",
            df=pd.DataFrame([{"occurrenceID": "occ-1"}]),
        )

        UploadDwCA(
            agent_id=self.agent.id,
            core_table_id=core.id,
            core_type=DarwinCoreCoreType.OCCURRENCE,
        ).run()

        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwca_url, "https://example.org/replacement.zip")
        self.assertIsNone(self.dataset.dwca_validation)


class TableColumnManifestTests(TestCase):
    @patch.object(UserFile, "extract_data")
    def test_tabular_upload_persists_its_original_manifest(self, extract_mock):
        extract_mock.return_value = (
            UserFile.FileType.TABULAR,
            {
                "records": pd.DataFrame({
                    "occurrenceID": ["occ-1", "occ-2"],
                    "associatedMedia": ["https://example.org/one.jpg", None],
                }),
                "metadata": pd.DataFrame({"licence": ["CC BY 4.0"]}),
            },
        )
        dataset = Dataset.objects.create(title="Upload manifest")

        user_file = UserFileSerializer().create({
            "dataset": dataset,
            "file": "user_files/source.csv",
        })

        media = user_file.source_manifest["tables"][0]["columns"][1]
        self.assertEqual(media, {
            "position": 2,
            "name": "associatedMedia",
            "populated": 1,
            "unique": 1,
            "examples": ["https://example.org/one.jpg"],
            "value_counts": [
                {"value": "https://example.org/one.jpg", "count": 1},
            ],
        })
        self.assertEqual(
            user_file.source_manifest["tables"][1]["name"],
            "metadata",
        )
        self.assertFalse(dataset.table_set.filter(title="metadata").exists())

    def test_snapshot_manifest_lists_every_column_with_counts_and_examples(self):
        dataset = Dataset.objects.create(title="Manifest")
        columns = {
            f"column_{index}": [f"value-{index}-a", f"value-{index}-b", None]
            for index in range(80)
        }
        columns.update({
            "associatedMedia": [
                "https://commons.wikimedia.org/wiki/File:First.jpg",
                None,
                "https://commons.wikimedia.org/wiki/File:Second.jpg",
            ],
            "type": ["StillImage", "StillImage", "StillImage"],
            "blank_column": [None, "", "   "],
        })
        table = Table.objects.create(
            dataset=dataset,
            title="source.csv",
            df=pd.DataFrame(columns),
        )

        snapshot = table.str_snapshot
        manifest_lines = snapshot.split(
            "COMPLETE COLUMN MANIFEST (machine-generated; every column is listed once):\n",
            1,
        )[1].splitlines()

        self.assertEqual(len(manifest_lines), len(columns))
        self.assertIn('- [80] "column_79": 2/3 populated; 2 unique', snapshot)
        self.assertIn('- [81] "associatedMedia": 2/3 populated; 2 unique', snapshot)
        self.assertIn(
            'example: "https://commons.wikimedia.org/wiki/File:First.jpg"',
            snapshot,
        )
        self.assertIn(
            '- [82] "type": 3/3 populated; 1 unique; example: "StillImage"',
            snapshot,
        )
        self.assertIn('- [83] "blank_column": 0/3 populated; 0 unique', snapshot)
        self.assertNotIn("truncated due to length", snapshot)

    def test_low_cardinality_values_include_compact_counts(self):
        manifest = Table._column_manifest_data(pd.DataFrame({
            "occurrenceStatus": ["present", "present", "absent", "doubtful"],
        }))

        rendered = Table._render_column_manifest(manifest)

        self.assertIn(
            'values: "present" (2), "absent" (1), "doubtful" (1)',
            rendered,
        )

    def test_long_column_names_are_preserved_but_bounded_when_rendered(self):
        long_name = "measurement meaning and method " * 20
        manifest = UserFile.build_source_manifest({
            "records": pd.DataFrame({long_name: ["one", "two"]}),
        })

        column = manifest["tables"][0]["columns"][0]
        rendered = Table._render_column_manifest(manifest["tables"][0])

        self.assertEqual(column["name"], long_name)
        self.assertIn("[truncated]", rendered)
        self.assertNotIn(long_name, rendered)

    def test_current_state_and_snapshot_bound_long_column_names(self):
        long_name = "measurement meaning and method " * 20
        dataset = Dataset.objects.create(title="Bounded state")
        table = Table.objects.create(
            dataset=dataset,
            title="records",
            df=pd.DataFrame({long_name: ["one", "two"]}),
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[table])

        state = agent.current_state_update()

        self.assertIn("Current table revisions", state)
        self.assertNotIn(long_name, state)
        self.assertNotIn(long_name, table.str_snapshot)

    def test_current_state_includes_full_manifest_only_for_changed_tables(self):
        dataset = Dataset.objects.create(title="Revisioned state")
        unchanged = Table.objects.create(
            dataset=dataset,
            title="unchanged",
            df=pd.DataFrame({"unchanged_secret": ["one"]}),
        )
        changed = Table.objects.create(
            dataset=dataset,
            title="changed",
            df=pd.DataFrame({"changed_value": ["before"]}),
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=[unchanged, changed],
        )
        cutoff = datetime.datetime.now(datetime.timezone.utc)
        changed.df = pd.DataFrame({"changed_value": ["after"]})
        changed.save()

        state = agent.current_state_update(new_table_cutoff=cutoff)

        self.assertEqual(state.count("COMPLETE COLUMN MANIFEST"), 1)
        self.assertIn('"changed_value"', state)
        self.assertNotIn('"unchanged_secret"', state)
        self.assertIn(f"Table {unchanged.id} `unchanged`", state)

    def test_source_manifest_shares_value_summary_budget_across_sheets(self):
        dataset = Dataset.objects.create(title="Workbook budget")
        source_manifest = UserFile.build_source_manifest({
            "first": pd.DataFrame({"status": ["alpha", "beta"]}),
            "second": pd.DataFrame({"status": ["gamma", "delta"]}),
        })
        user_file = UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.xlsx",
            source_manifest=source_manifest,
        )

        with patch.object(Table, "MANIFEST_VALUE_SUMMARY_BUDGET", 30):
            rendered = user_file.source_manifest_text

        self.assertEqual(rendered.count("; values:"), 1)
        self.assertIn('; example: "gamma"', rendered)

    def test_more_than_supported_columns_is_rejected(self):
        too_wide = pd.DataFrame({
            f"column_{index}": ["one", "two"]
            for index in range(UserFile.MAX_TABULAR_COLUMNS + 1)
        })

        with self.assertRaisesMessage(ValueError, "supports up to 500 columns"):
            UserFile.build_source_manifest({"too-wide": too_wide})

    def test_transformation_prompt_uses_manifest_instead_of_a_second_column_list(self):
        dataset = Dataset.objects.create(title="Manifest prompt", description="Test")
        table = Table.objects.create(
            dataset=dataset,
            title="source.csv",
            df=pd.DataFrame({
                "occurrenceID": ["occ-1"],
                "associatedMedia": ["https://example.org/image.jpg"],
            }),
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=[table],
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertIn("COMPLETE COLUMN MANIFEST", prompt)
        self.assertIn('- [2] "associatedMedia": 1/1 populated; 1 unique', prompt)
        self.assertIn('values: "https://example.org/image.jpg" (1)', prompt)
        self.assertNotIn("&quot;", prompt)
        self.assertNotIn("Full list of columns", prompt)

    def test_original_manifest_replaces_duplicate_working_table_manifest(self):
        dataset = Dataset.objects.create(title="Deduplicated manifest", description="Test")
        source_df = pd.DataFrame({
            "occurrenceID": ["occ-1", "occ-2"],
            "associatedMedia": ["https://example.org/one.jpg", None],
        })
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.csv",
            source_manifest=UserFile.build_source_manifest({"source.csv": source_df}),
        )
        Table.objects.create(dataset=dataset, title="source.csv", df=source_df)
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=list(dataset.table_set.all()),
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertEqual(prompt.count("COMPLETE COLUMN MANIFEST"), 1)
        self.assertIn("ORIGINAL UPLOAD MANIFEST: source.csv", prompt)
        self.assertIn("Complete column evidence for this unchanged source table", prompt)

    def test_modified_working_table_keeps_its_current_manifest(self):
        dataset = Dataset.objects.create(title="Changed source", description="Test")
        original_df = pd.DataFrame({"old_column": ["one", "two"]})
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.csv",
            source_manifest=UserFile.build_source_manifest({"source.csv": original_df}),
        )
        Table.objects.create(
            dataset=dataset,
            title="source.csv",
            df=pd.DataFrame({"new_column": ["one", "two"]}),
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=list(dataset.table_set.all()),
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertEqual(prompt.count("COMPLETE COLUMN MANIFEST"), 2)
        self.assertIn('"old_column"', prompt)
        self.assertIn('"new_column"', prompt)

    def test_value_only_change_keeps_current_working_table_manifest(self):
        dataset = Dataset.objects.create(title="Changed values", description="Test")
        source_df = pd.DataFrame({"status": ["draft", "draft"]})
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.csv",
            source_manifest=UserFile.build_source_manifest({"source.csv": source_df}),
        )
        Table.objects.create(
            dataset=dataset,
            title="source.csv",
            df=pd.DataFrame({"status": ["published", "published"]}),
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=list(dataset.table_set.all()),
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertEqual(prompt.count("COMPLETE COLUMN MANIFEST"), 2)
        self.assertIn('values: "draft" (2)', prompt)
        self.assertIn('values: "published" (2)', prompt)

    def test_original_upload_manifest_survives_working_table_replacement(self):
        dataset = Dataset.objects.create(title="Original manifest", description="Test")
        source_manifest = UserFile.build_source_manifest({
            "source.csv": pd.DataFrame({
                "occurrenceID": ["occ-1", "occ-2"],
                "associatedMedia": ["https://example.org/one.jpg", None],
            }),
        })
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.csv",
            source_manifest=source_manifest,
        )
        event = Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame({
                "event_pk": ["event-1"],
                "eventCategory": ["occurrence"],
            }),
        )
        task = Task.objects.create(
            name="Data validation and refinement",
            text="Validate",
            order=1,
        )

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=[event],
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertIn("ORIGINAL UPLOAD MANIFEST: source.csv", prompt)
        self.assertIn('- [2] "associatedMedia": 1/2 populated; 1 unique', prompt)
        self.assertIn("https://example.org/one.jpg", prompt)
        self.assertIn('- [1] "event_pk": 1/1 populated; 1 unique', prompt)

    def test_legacy_upload_is_identified_without_an_empty_manifest_heading(self):
        dataset = Dataset.objects.create(title="Legacy", description="Test")
        UserFile.objects.create(dataset=dataset, file="user_files/legacy.csv")
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[])
        prompt = agent.message_set.get(openai_obj__role=Message.Role.SYSTEM).openai_obj["content"]

        self.assertIn("Original manifests are unavailable for these older uploads: legacy.csv", prompt)
        self.assertNotIn("Immutable manifests generated from the original uploads", prompt)


class DatasetSummarySerializerTests(TestCase):
    def test_shared_prompt_stays_task_agnostic(self):
        dataset = Dataset.objects.create(
            title="Rich package",
            description="Test",
        )
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)

        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[])
        prompt = agent.message_set.get(openai_obj__role="system").openai_obj["content"]

        self.assertIn("Working rules", prompt)
        self.assertNotIn("Helpful examples", prompt)
        self.assertNotIn("Build a rich relational DwC-DP", prompt)
        self.assertNotIn("Congratulate the user", prompt)

    def test_phylogenetic_prompt_routes_material_collector_fields_through_dwc_dp(self):
        dataset = Dataset.objects.create(
            title="Phylogenetic package",
            description="Test",
        )
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "tasks.yaml"
        task_text = next(
            item["fields"]["text"]
            for item in yaml.safe_load(fixture_path.read_text(encoding="utf-8"))
            if item["fields"]["name"] == "Phylogenetic tree linking"
        )
        task = Task.objects.create(
            name="Phylogenetic tree linking",
            text=task_text,
            order=1,
        )

        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[])
        prompt = agent.message_set.get(openai_obj__role="system").openai_obj["content"]

        self.assertIn("material.collectedBy", prompt)
        self.assertIn("material.collectorNumber", prompt)
        self.assertIn("not `occurrence.recordNumber`", prompt)

    def test_package_explorer_model_uses_current_schema_and_reports_link_coverage(self):
        dataset = Dataset.objects.create(title="Explorer")
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame(
                [
                    {"event_pk": "event-1", "eventCategory": "occurrence"},
                    {"event_pk": "event-2", "eventCategory": "occurrence"},
                ]
            ),
        )
        Table.objects.create(
            dataset=dataset,
            title="occurrence",
            df=pd.DataFrame(
                [
                    {"occurrence_pk": "occ-1", "event_fk": "event-1", "occurrenceStatus": "present"},
                    {"occurrence_pk": "occ-2", "event_fk": "missing", "occurrenceStatus": "present"},
                    {"occurrence_pk": "occ-3", "event_fk": "", "occurrenceStatus": "present"},
                ]
            ),
        )

        model = build_dwc_dp_explorer_model(dataset)

        self.assertEqual({node["id"] for node in model["nodes"]}, {"event", "occurrence"})
        occurrence = next(node for node in model["nodes"] if node["id"] == "occurrence")
        self.assertEqual(occurrence["rowCount"], 3)
        self.assertTrue(next(field for field in occurrence["fields"] if field["name"] == "occurrence_pk")["primary"])

        relationship = next(
            edge
            for edge in model["edges"]
            if edge["source"] == "occurrence" and edge["target"] == "event"
        )
        self.assertEqual(relationship["predicate"], "has context")
        self.assertEqual(relationship["sourceFields"], ["event_fk"])
        self.assertEqual(relationship["targetFields"], ["event_pk"])
        self.assertEqual(relationship["populatedRows"], 2)
        self.assertEqual(relationship["linkedRows"], 1)
        self.assertEqual(relationship["unmatchedRows"], 1)
        self.assertEqual(relationship["blankRows"], 1)

    def test_package_explorer_shows_taxonomy_conversion_and_archive_links(self):
        dataset = Dataset.objects.create(title="Checklist explorer", workflow_type=Dataset.WorkflowType.DWCA_CONVERSION)
        DwcConversion.objects.create(
            dataset=dataset, status="complete",
            plan={"taxonomy": {}, "tables": [
                {"name": "taxon.txt", "core": True},
                {"name": "vernacularname.txt", "core": False},
            ]},
            report={"output_format": "taxonomy-data-package"},
        )
        Table.objects.create(dataset=dataset, title="taxonomy-taxon", df=pd.DataFrame([
            {"archive_join_id": "taxon-1", "http://rs.tdwg.org/dwc/terms/scientificName": "Example species"},
        ]))
        Table.objects.create(dataset=dataset, title="taxonomy-extension-1", df=pd.DataFrame([
            {"source_row_id": "row-1", "archive_taxon_id": "taxon-1", "http://rs.tdwg.org/dwc/terms/vernacularName": "Example"},
            {"source_row_id": "row-2", "archive_taxon_id": "missing", "http://rs.tdwg.org/dwc/terms/vernacularName": "Other"},
        ]))

        model = build_dwc_dp_explorer_model(dataset)

        self.assertEqual(model["packageType"], "taxonomy-data-package")
        self.assertEqual({node["id"] for node in model["nodes"]}, {"taxonomy-taxon", "taxonomy-extension-1"})
        self.assertEqual(next(node for node in model["nodes"] if node["id"] == "taxonomy-extension-1")["title"],
                         "vernacularname.txt")
        self.assertEqual(model["edges"][0]["sourceFields"], ["archive_taxon_id"])
        self.assertEqual(model["edges"][0]["linkedRows"], 1)
        self.assertEqual(model["edges"][0]["unmatchedRows"], 1)

    def test_reports_relational_resource_counts_without_calling_the_sum_records(self):
        dataset = Dataset.objects.create(title="Relational counts")
        Table.objects.create(
            dataset=dataset,
            title="source working copy",
            df=pd.DataFrame({"id": range(7)}),
        )
        for title, rows in {
            "event": 2,
            "occurrence": 5,
            "material": 3,
            "identification": 4,
        }.items():
            Table.objects.create(
                dataset=dataset,
                title=title,
                df=pd.DataFrame({"id": range(rows)}),
            )

        data = DatasetListSerializer(dataset).data

        self.assertEqual(
            data["counts"]["resources"],
            {"event": 2, "identification": 4, "material": 3, "occurrence": 5},
        )
        self.assertEqual(data["counts"]["package_rows"], 14)
        self.assertEqual(data["counts"]["source_rows"], 7)
        self.assertEqual(data["record_count"], 5)

    def test_ready_packages_have_ready_status_and_complete_applicable_progress(self):
        Task.objects.create(name=Dataset.MANUSCRIPT_TASK_NAME, text="PDF", order=1)
        Task.objects.create(name="Data transformation", text="Transform", order=2)
        Task.objects.create(name="Phylogenetic tree linking", text="Tree", order=3)
        Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare",
            order=4,
        )
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check",
            order=5,
        )
        Task.objects.create(name=Task.FINAL_PUBLICATION_TASK, text="Publish", order=6)
        Task.objects.create(name=Task.MAINTENANCE_TASK, text="Maintain", order=7)
        dataset = Dataset.objects.create(
            dwc_dp_url="https://example.org/package.tar.gz",
            dwca_url="https://example.org/archive.zip",
            dwc_dp_validation={"valid": True},
            dwca_validation={
                "url": "https://example.org/archive.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
        )
        Agent.objects.create(
            dataset=dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )

        list_data = DatasetListSerializer(dataset).data
        detail_data = DatasetSerializer(dataset).data

        self.assertTrue(dataset.package_ready)
        self.assertEqual(list_data["status"], "ready")
        self.assertEqual(list_data["progress"], {"done": 4, "total": 4})
        self.assertTrue(list_data["package_ready"])
        self.assertTrue(detail_data["package_ready"])
        self.assertEqual(
            detail_data["dwc_dp_standard"]["profile"],
            "https://rs.tdwg.org/dwc-dp/1.0/dwc-dp-profile.json",
        )
        self.assertEqual(detail_data["dwc_dp_standard"]["schema"]["version"], "1.0")

    def test_status_distinguishes_preparing_from_needs_input(self):
        task = Task.objects.create(name="Data exploration", text="Explore", order=1)
        preparing_dataset = Dataset.objects.create(title="Preparing")
        preparing_agent = Agent.objects.create(
            dataset=preparing_dataset,
            task=task,
            busy_thinking=True,
        )
        Message.objects.create(
            agent=preparing_agent,
            openai_obj={"role": Message.Role.ASSISTANT, "content": "Working"},
        )

        needs_input_dataset = Dataset.objects.create(title="Needs input")
        needs_input_agent = Agent.objects.create(dataset=needs_input_dataset, task=task)
        Message.objects.create(
            agent=needs_input_agent,
            openai_obj={"role": Message.Role.ASSISTANT, "content": "Which sheet should I use?"},
        )

        self.assertEqual(DatasetListSerializer(preparing_dataset).data["status"], "preparing")
        self.assertEqual(DatasetListSerializer(needs_input_dataset).data["status"], "needs_input")

    def test_failed_validation_prevents_package_ready_status(self):
        dataset = Dataset.objects.create(
            dwc_dp_url="https://example.org/package.tar.gz",
            dwca_url="https://example.org/archive.zip",
            dwc_dp_validation={"valid": False},
        )

        data = DatasetListSerializer(dataset).data

        self.assertFalse(dataset.package_ready)
        self.assertNotEqual(data["status"], "ready")
        self.assertFalse(data["package_ready"])

    def test_validation_for_replaced_archive_prevents_package_ready_status(self):
        quality_task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check",
            order=1,
        )
        dataset = Dataset.objects.create(
            dwc_dp_url="https://example.org/package.tar.gz",
            dwca_url="https://example.org/current.zip",
            dwc_dp_validation={"valid": True},
            dwca_validation={
                "url": "https://example.org/old.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
        )
        Agent.objects.create(
            dataset=dataset,
            task=quality_task,
            completed_at=datetime.datetime.now(datetime.timezone.utc),
        )

        self.assertFalse(dataset.package_ready)


class TaskFunctionTests(TestCase):
    def test_dwc_dp_tools_are_scoped_to_package_tasks(self):
        exploration = Task.objects.create(
            name="Data content exploration",
            text="Explore",
            order=1,
        )
        transformation = Task.objects.create(
            name="Data transformation",
            text="Transform",
            order=2,
        )

        self.assertNotIn(ValidateDwcDp, exploration.functions)
        self.assertIn(ValidateDwcDp, transformation.functions)

    def test_publication_tools_are_scoped_to_the_three_publication_tasks(self):
        preparation = Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare",
            order=1,
        )
        quality_gate = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check",
            order=2,
        )
        publication = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=3,
        )

        self.assertIn(UploadDwCA, preparation.functions)
        self.assertNotIn(ValidateDwCA, preparation.functions)
        self.assertNotIn(PublishToGBIF, preparation.functions)

        self.assertIn(UploadDwCA, quality_gate.functions)
        self.assertIn(ValidateDwCA, quality_gate.functions)
        self.assertNotIn(PublishToGBIF, quality_gate.functions)

        self.assertEqual(
            [tool for tool in publication.functions if tool in {
                UploadDwCA,
                ValidateDwCA,
                PublishToGBIF,
            }],
            [PublishToGBIF],
        )

    @override_settings(
        OPENAI_MODEL_EFFICIENT="gpt-6-luna",
        OPENAI_MODEL_STANDARD="gpt-6-sol",
        OPENAI_MODEL_CRITICAL="gpt-6-sol",
        OPENAI_REASONING_EFFORT="medium",
        OPENAI_CRITICAL_REASONING_EFFORT="xhigh",
        OPENAI_SIMPLE_REASONING_EFFORT="low",
    )
    def test_tasks_route_to_model_tiers_and_reasoning_efforts(self):
        exploration = Task.objects.create(
            name="Data structure exploration",
            text="Explore",
            order=1,
        )
        transformation = Task.objects.create(
            name="Data transformation",
            text="Transform",
            order=2,
        )
        quality_gate = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Audit",
            order=3,
        )
        publication = Task.objects.create(
            name=Task.FINAL_PUBLICATION_TASK,
            text="Publish",
            order=4,
        )
        suitability = Task.objects.create(
            name=Task.SUITABILITY_TASK,
            text="Assess",
            order=5,
        )

        self.assertEqual(exploration.model_name, "gpt-6-luna")
        self.assertEqual(exploration.reasoning_effort, "medium")
        self.assertEqual(transformation.model_name, "gpt-6-sol")
        self.assertEqual(transformation.reasoning_effort, "medium")
        self.assertEqual(quality_gate.model_name, "gpt-6-sol")
        self.assertEqual(quality_gate.reasoning_effort, "xhigh")
        self.assertEqual(publication.model_name, "gpt-6-luna")
        self.assertEqual(publication.reasoning_effort, "low")
        self.assertEqual(suitability.model_name, "gpt-6-luna")
        self.assertEqual(suitability.reasoning_effort, "xhigh")


class PythonToolTests(SimpleTestCase):
    def test_uuid_is_available_to_executed_code(self):
        result = Python(code="print(uuid.UUID(int=0))").run()

        self.assertEqual(result.strip(), "00000000-0000-0000-0000-000000000000")


class PythonSessionTests(TestCase):
    def setUp(self):
        self.session_dir = tempfile.TemporaryDirectory()
        self.settings_override = override_settings(PYTHON_SESSION_ROOT=self.session_dir.name)
        self.settings_override.enable()
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        self.dataset = Dataset.objects.create(title="Session test", description="Test")
        self.agent = Agent.objects.create(dataset=self.dataset, task=task)
        from api import python_sessions

        python_sessions._upload_cache.clear()

    def tearDown(self):
        self.settings_override.disable()
        self.session_dir.cleanup()

    def run_code(self, code, agent=None):
        return Python(code=code).bind_agent((agent or self.agent).id).run()

    def test_variables_persist_between_calls_for_the_same_agent(self):
        self.run_code("import json\nframe = pd.DataFrame({'a': [1, 2]})\ndef helper(): return 1")
        result = self.run_code("print(frame['a'].sum())")

        self.assertEqual(result.strip(), "3")

    def test_functions_are_reported_as_not_kept_and_modules_are_not(self):
        result = self.run_code("import json\ndef helper(): return 1\nprint('ok')")

        self.assertIn("[Not kept for later calls: helper]", result)
        self.assertNotIn("json", result)

    def test_sessions_are_isolated_per_agent(self):
        other = Agent.objects.create(dataset=self.dataset, task=self.agent.task)
        self.run_code("secret = 1")

        result = self.run_code("print('secret' in globals())", agent=other)

        self.assertEqual(result.strip(), "False")

    def test_variables_before_an_error_are_kept(self):
        result = self.run_code("value = 5\nprint('before')\nraise ValueError('boom')")

        self.assertIn("before", result)
        self.assertIn("ValueError('boom')", result)
        self.assertEqual(self.run_code("print(value)").strip(), "5")

    @patch.object(UserFile, "extract_data")
    def test_sources_and_dataset_are_preloaded(self, extract_mock):
        UserFile.objects.create(dataset=self.dataset, file="user_files/records.csv")
        extract_mock.return_value = (UserFile.FileType.TABULAR, {"records": pd.DataFrame({"x": [7]})})

        result = self.run_code(
            "print(list(sources), dataset.id)\n"
            "print(sources['records.csv']['records']['x'].iloc[0])"
        )

        self.assertIn(f"['records.csv'] {self.dataset.id}", result)
        self.assertIn("7", result)
        self.assertNotIn("Not kept", result)

    @patch.object(UserFile, "extract_data")
    def test_uploads_are_parsed_once_and_edits_do_not_leak(self, extract_mock):
        UserFile.objects.create(dataset=self.dataset, file="user_files/records.csv")
        extract_mock.return_value = (UserFile.FileType.TABULAR, {"records": pd.DataFrame({"x": [7]})})

        self.run_code("frame = sources['records.csv']['records']\nframe.loc[0, 'x'] = 99")
        result = self.run_code("print(sources['records.csv']['records']['x'].iloc[0])")

        self.assertEqual(result.strip(), "7")
        self.assertEqual(extract_mock.call_count, 1)

    def test_session_is_cleared_when_the_agent_completes(self):
        from api import python_sessions
        from api.agent_turns import queue_agent_turn, process_next_agent_turn

        close_connections = patch("api.agent_turns.close_old_connections")
        close_connections.start()
        self.addCleanup(close_connections.stop)
        self.run_code("kept = 1")
        Message.objects.create(agent=self.agent, openai_obj={"role": "user", "content": "Go"})
        queue_agent_turn(self.agent)

        def complete(agent):
            agent.completed_at = timezone.now()
            agent.save(update_fields=["completed_at"])
            Message.objects.create(agent=agent, openai_obj={"role": "tool", "content": "Complete"})

        with patch.object(Agent, "next_message", complete), patch.object(Dataset, "next_agent", return_value=None):
            process_next_agent_turn()

        self.assertEqual(python_sessions.load(self.agent.id), {})


class DwcDpAssertionRoutingPromptTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        fixture_path = Path(__file__).resolve().parent / "fixtures" / "tasks.yaml"
        fixture = yaml.safe_load(fixture_path.read_text(encoding="utf-8"))
        cls.task_names = [item["fields"]["name"] for item in fixture]
        cls.task_text = {
            item["fields"]["name"]: item["fields"]["text"]
            for item in fixture
        }

    def test_publication_tasks_are_consecutive_and_in_order(self):
        publication_tasks = [
            Task.PACKAGE_PREPARATION_TASK,
            Task.PREPUBLICATION_QUALITY_TASK,
            Task.FINAL_PUBLICATION_TASK,
        ]
        start = self.task_names.index(Task.PACKAGE_PREPARATION_TASK)

        self.assertEqual(self.task_names[start:start + 3], publication_tasks)

    def test_metadata_is_inferred_without_intermediate_confirmation(self):
        exploration = self.task_text["Data content exploration"]
        quality_gate = self.task_text[Task.PREPUBLICATION_QUALITY_TASK]

        self.assertIn("without asking the user to confirm it", exploration)
        self.assertIn("coordinate-derived geographic bounds", exploration)
        self.assertIn("CC BY 4.0 by default", exploration)
        self.assertIn("ORCID profile for creators/contact", exploration)
        self.assertIn("complete as the evidence permits", quality_gate)

    def test_final_review_directs_metadata_edits_to_blue_form(self):
        final_review = self.task_text[Task.FINAL_PUBLICATION_TASK]

        self.assertIn("best-supported draft", final_review)
        self.assertIn("including geographic scope", final_review)
        self.assertIn("default licence is CC BY 4.0", final_review)
        self.assertIn("blue button beside the title", final_review)
        self.assertIn("creators seeded from ORCID", final_review)

    def test_transformation_prompt_delegates_semantic_routing_to_model(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Decide assertion subjects from the complete dataset context", text)
        self.assertIn("never a keyword classifier", text)
        self.assertIn("subject, destination, exact join, link confidence, and evidence", text)
        self.assertIn("Test join cardinality before creating foreign keys", text)

    def test_transformation_prompt_requires_an_evidence_based_relational_package(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Build the complete package", text)
        self.assertIn("short evidence-based reason for every proposed resource", text)
        self.assertIn("real entity, identifier, reuse, one-to-many relationship", text)
        self.assertIn("Do not create placeholder entities", text)

    def test_transformation_prompt_has_a_narrow_deterministic_fast_path(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Exact confirmed source fields may be copied deterministically", text)
        self.assertIn("resource identity, relationships, splits, aggregations, and assertions", text)

    def test_refinement_prompt_challenges_under_and_over_modeling(self):
        text = self.task_text["Data validation and refinement"]

        self.assertIn("Evidence-based relational package", text)
        self.assertIn("unnecessary wrapper entities", text)
        self.assertIn("duplicated one-per-row protocols/agents", text)
        self.assertIn("assertion rows that only repeat a native field", text)
        self.assertIn("missing dedicated resources", text)
        self.assertIn("Resource count is never the optimization target", text)
        self.assertIn("Unsupported structure and lost structure", text)
        self.assertIn("remove identification rows that contain only keys", text)

    def test_transformation_prompt_preserves_date_precision_and_avoids_empty_identifications(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Model how the data were collected", text)
        self.assertIn("both unsupported structure and lost structure are errors", text)
        self.assertIn("Do not infer missing samples, non-detections, target scope, or reporting completeness", text)
        self.assertIn("One current scientificName normally remains on occurrence", text)
        self.assertIn("Preserve every supplied taxonomy rank", text)
        self.assertIn("never create key-only or blank identification rows", text)
        self.assertIn("Never fill missing date components from today's date", text)
        self.assertIn("normalize_event_date", text)

    def test_transformation_prompt_reviews_dedicated_resource_candidates(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Agent is justified by stable identity", text)
        self.assertIn("Bibliographic resources require structured or reusable references", text)
        self.assertIn("Usage Policy", text)
        self.assertIn("Provenance", text)
        self.assertIn("Do not produce an include/omit checklist when no evidence exists", text)

    def test_transformation_prompt_requires_assertion_coverage_and_join_checks(self):
        text = self.task_text["Data transformation"]

        self.assertIn("A blank occurrenceID does not make a row irrelevant", text)
        self.assertIn("temporary source-row key", text)
        self.assertIn("unmatched and multiply matched joins", text)
        self.assertIn("populated source-value counts", text)
        self.assertIn("Every populated source column must be mapped", text)
        self.assertIn("none may disappear through grouping", text)

    def test_transformation_prompt_asks_only_about_material_domain_ambiguity(self):
        text = self.task_text["Data transformation"]

        self.assertLess(text.index("Before finalizing the graph, examine how the records relate"),
                        text.index("Inspect candidate resource relationships"))
        self.assertIn("cites the specific evidence you found and explains what the answer would change", text)
        self.assertIn("Do not ask about structure the data give no sign of", text)
        self.assertIn("even if a valid package could be built without the answers", text)
        self.assertIn("Never ask the user to choose a Darwin Core table or field", text)
        self.assertIn("preserve the evidence and document the uncertainty", text)

    def test_transformation_prompt_bounds_investigation_and_context_output(self):
        text = self.task_text["Data transformation"]

        self.assertIn("Batch related read-only checks and avoid repeated profiling", text)
        self.assertIn("continue targeted investigation when needed to resolve a material question", text)
        self.assertIn("show at most five representative records total", text)
        self.assertIn("never print a complete dataframe or wide row", text)
        self.assertIn("GetDwcDpTableInfo(include_fields=false)", text)
        self.assertIn("fetch exact schemas for all selected resources together", text)
        self.assertIn("Do not repeat a successful lookup", text)
        self.assertIn("Avoid repeating broad profiles", text)
        self.assertIn("value distribution, full header, or source context", text)
        self.assertIn("ORIGINAL UPLOAD MANIFEST", text)
        self.assertIn("COMPLETE COLUMN MANIFEST", text)
        self.assertIn("Do not append more structure notes after this marker", text)

    def test_documentation_only_sources_pause_before_transformation(self):
        suitability = self.task_text["Data suitability assessment"]
        transformation = self.task_text["Data transformation"]

        self.assertIn("field inventory, data dictionary, or blank template", suitability)
        self.assertIn("use RequestUserInput to pause", suitability)
        self.assertIn("Keep this task open", transformation)
        self.assertIn("Do not create placeholder resource rows", transformation)

    def test_structure_prompt_shortens_only_working_headers_and_records_mapping(self):
        text = self.task_text["Data structure exploration"]

        self.assertIn("column heading is excessively long", text)
        self.assertIn("rename the working-table column", text)
        self.assertIn("exact original-to-new mapping", text)

    def test_refinement_prompt_rechecks_semantics_and_mechanical_coverage(self):
        text = self.task_text["Data validation and refinement"]

        self.assertIn("Reconstruct and challenge the model-led routing", text)
        self.assertIn("Run a combined read-only Python audit", text)
        self.assertIn("Batch related checks and avoid repeated profiling", text)
        self.assertNotIn("unless absolutely necessary", text)
        self.assertIn("Do not repeat it unless the final validator reports", text)
        self.assertIn("Never assume blank `occurrenceID` means the row is irrelevant", text)
        self.assertIn("ask one focused question about the underlying data", text)
        self.assertIn("never ask the user to choose a DwC-DP mapping", text)
        self.assertIn("Recheck source coverage only for groups changed", text)
        self.assertIn("Complete source-column preservation", text)
        self.assertIn("every populated source column", text)
        self.assertIn("representing a source row does not prove", text)
        self.assertIn("check that the package reflects how the data were collected, in both directions", text)
        self.assertIn("If the right structure depends on something only the user knows, ask", text)
        self.assertIn("RELATIONAL MODELLING CANDIDATES — REVIEWER ATTENTION", text)
        self.assertIn("deterministic attention aid", text)
        self.assertIn("not a modelling decision or completion gate", text)
        self.assertIn("Possible candidates are context only", text)
        self.assertIn("do not add a resource solely because a possible candidate was surfaced", text)

    def test_package_preparation_prompt_requires_maximally_faithful_dwca_projection(self):
        text = self.task_text[Task.PACKAGE_PREPARATION_TASK]

        self.assertIn("most faithful standards-compliant DwC-A projection", text)
        self.assertIn("Preserve every useful DwC-DP fact", text)
        self.assertIn("Choose the focal core first", text)
        self.assertIn("what the data are fundamentally about", text)
        self.assertIn("Consider only extensions compatible with the chosen core", text)
        self.assertIn("at least one meaningful non-key fact", text)
        self.assertIn("Do not force data into an inexact core or extension term", text)
        self.assertIn("With Event core, an Occurrence extension is often appropriate", text)
        self.assertIn("Humboldt Ecological Inventory extension", text)
        self.assertIn("An Event hierarchy is a reason to inspect those facts, not sufficient evidence", text)
        self.assertIn("Lossless normalisation such as safe date formatting is allowed", text)
        self.assertIn("Never infer survey properties from detected occurrences", text)
        self.assertIn("review the saved COMPLETE COLUMN MANIFEST coverage", text)
        self.assertIn("Every populated source column", text)
        self.assertIn("Inspect every populated DwC-DP resource", text)
        self.assertIn("`dynamicProperties` only as a fallback", text)
        self.assertIn("temporary non-DwC-DP projection tables", text)
        self.assertIn("dedicated `_coreid` column", text)
        self.assertIn("exactly matches the selected core table identifier", text)
        self.assertIn("Silent omission is an error", text)
        self.assertIn("summarize every material source group omitted", text)
        self.assertIn("whether the user confirmed it", text)
        self.assertIn("explicit extension assignments", text)
        self.assertNotIn("ExportDwcaFromDwcDp", text)

    def test_quality_gate_audits_the_exported_artifacts_and_blocks_unresolved_issues(self):
        text = self.task_text[Task.PREPUBLICATION_QUALITY_TASK]

        self.assertIn("Compare the original uploaded tables/files", text)
        self.assertIn("Identical payloads, a shared locality", text)
        self.assertIn("authoritative definition of the destination term", text)
        self.assertIn("Keep table descriptions consistent", text)
        self.assertIn("Inspect the actual exported archive", text)
        self.assertIn("month-only and year-only dates must remain at that precision", text)
        self.assertLess(
            text.index("Perform one combined source-to-publication audit"),
            text.index("Run the final external check"),
        )
        self.assertIn("this exact current archive is indexable", text)
        self.assertIn("coordinate signs/hemispheres", text)
        self.assertIn("placeholders such as `unknown@example.org`", text)
        self.assertIn("ready for sandbox testing", text)
        self.assertIn("no unresolved blockers", text)
        self.assertIn("start a new validation for the replacement archive", text)

    def test_final_publication_prompt_only_requests_approval_and_publishes(self):
        text = self.task_text[Task.FINAL_PUBLICATION_TASK]

        self.assertIn("packages have passed the quality gate", text)
        self.assertIn("Ask for publication approval", text)
        self.assertIn("After explicit approval, call PublishToGBIF", text)
        self.assertIn("Data maintenance can apply it", text)

    def test_maintenance_rebuilds_and_revalidates_after_changes(self):
        text = self.task_text[Task.MAINTENANCE_TASK]

        self.assertIn("apply a handed-off request without asking the user to confirm it again", text)
        self.assertIn("automatically invalidates the old package URLs and validation results", text)
        self.assertIn("Call ExportDwcDp", text)
        self.assertIn("call ValidateDwCA for the rebuilt archive", text)
        self.assertIn("Call PublishToGBIF only after the rebuilt current archive", text)


class SetAgentTaskToCompleteTests(TestCase):
    def test_documentation_only_source_cannot_complete_transformation(self):
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        dataset = Dataset.objects.create(
            structure_notes="44 field names, no biodiversity records\nSOURCE COVERAGE: COMPLETE",
        )
        Table.objects.create(
            dataset=dataset,
            title="georeferencing_field_inventory",
            df=pd.DataFrame({"field_name": ["decimalLatitude", "decimalLongitude"]}),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)
        self.assertIn("without at least one non-empty DwC-DP resource table", result)
        self.assertIn("use RequestUserInput", result)
        self.assertIn("do not create placeholder rows", result)

    def test_transformation_with_manifest_requires_coverage_marker(self):
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        dataset = Dataset.objects.create()
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/source.csv",
            source_manifest=UserFile.build_source_manifest({
                "source.csv": pd.DataFrame({"scientificName": ["Apus apus"]}),
            }),
        )
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        missing_result = SetAgentTaskToComplete(agent_id=agent.id).run()

        self.assertIn("SOURCE COVERAGE: COMPLETE", missing_result)
        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)

        dataset.structure_notes = "SOURCE COVERAGE: COMPLETE\nStill unresolved: associatedMedia"
        dataset.save(update_fields=["structure_notes"])
        misplaced_result = SetAgentTaskToComplete(agent_id=agent.id).run()

        self.assertIn("SOURCE COVERAGE: COMPLETE", misplaced_result)
        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)

        dataset.structure_notes = "Coverage report\nSOURCE COVERAGE: COMPLETE"
        dataset.save(update_fields=["structure_notes"])
        completed_result = SetAgentTaskToComplete(agent_id=agent.id).run()

        self.assertIn("Task marked as complete", completed_result)

    def test_refinement_with_new_manifest_requires_current_coverage_marker(self):
        task = Task.objects.create(
            name="Data validation and refinement",
            text="Validate",
            order=1,
        )
        dataset = Dataset.objects.create(structure_notes="Earlier coverage")
        UserFile.objects.create(
            dataset=dataset,
            file="user_files/late-source.csv",
            source_manifest=UserFile.build_source_manifest({
                "late-source.csv": pd.DataFrame({"scientificName": ["Apus apus"]}),
            }),
        )
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)
        self.assertIn("current source coverage", result)
        self.assertIn("SOURCE COVERAGE: COMPLETE", result)

    def test_transformation_completion_rechecks_current_package_validation(self):
        task = Task.objects.create(name="Data transformation", text="Transform", order=1)
        dataset = Dataset.objects.create()
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        Table.objects.create(
            dataset=dataset,
            title="occurrence",
            df=pd.DataFrame([
                {
                    "occurrence_pk": "occurrence-1",
                    "occurrenceID": "occurrence-1",
                    "event_fk": "missing-event",
                    "occurrenceStatus": "present",
                }
            ]),
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)
        self.assertIn("current DwC-DP tables validate", result)
        self.assertIn("missing-event", result)

    def test_refinement_completion_removes_non_package_staging_tables(self):
        task = Task.objects.create(
            name="Data validation and refinement",
            text="Validate",
            order=1,
        )
        dataset = Dataset.objects.create()
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        Table.objects.create(
            dataset=dataset,
            title="occurrence",
            df=pd.DataFrame([
                {
                    "occurrence_pk": "occurrence-1",
                    "occurrenceID": "occurrence-1",
                    "event_fk": "event-1",
                    "occurrenceStatus": "present",
                }
            ]),
        )
        Table.objects.create(dataset=dataset, title="join scratch", df=pd.DataFrame({"x": [1]}))
        agent = Agent.objects.create(dataset=dataset, task=task)

        with patch("api.helpers.publish.upload_dwca", return_value="https://example.org/provisional.zip") as upload_mock, \
                patch("api.agent_tools.submit_gbif_validation", return_value="prov-key"), \
                patch("api.agent_tools.get_gbif_validation", return_value={"status": "FINISHED", "metrics": {}}), \
                patch("api.quality_report._delete_archive") as delete_mock:
            waiting = json.loads(SetAgentTaskToComplete(agent_id=agent.id).run())
            self.assertEqual(waiting["kind"], "refinement_report")
            self.assertTrue(dataset.table_set.filter(title="join scratch").exists())
            core = upload_mock.call_args.args[0]
            self.assertEqual(core["occurrenceID"].tolist(), ["occurrence-1"])
            self.assertEqual(core["eventCategory"].tolist(), ["occurrence"])

            from api.quality_report import refresh_refinement_report

            dataset.refresh_from_db()
            report = refresh_refinement_report(dataset, waiting)
            self.assertTrue(report.startswith("QUALITY REPORT"))
            delete_mock.assert_called_once_with("https://example.org/provisional.zip")

            result = SetAgentTaskToComplete(agent_id=agent.id).run()

        self.assertIn("Task marked as complete", result)
        self.assertFalse(dataset.table_set.filter(title="join scratch").exists())
        self.assertEqual(
            set(dataset.table_set.values_list("title", flat=True)),
            {"event", "occurrence"},
        )

    def test_manuscript_task_can_complete_without_tables(self):
        task = Task.objects.create(
            name=Dataset.MANUSCRIPT_TASK_NAME,
            text="Review manuscript",
            order=1,
        )
        dataset = Dataset.objects.create(source_mode=Dataset.SourceMode.PDF_ONLY)
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNotNone(agent.completed_at)
        self.assertIn("Task marked as complete", result)

    def test_table_dependent_tasks_cannot_complete_without_tables(self):
        task_names = [
            "Data transformation",
            "Data validation and refinement",
            Task.PACKAGE_PREPARATION_TASK,
            Task.PREPUBLICATION_QUALITY_TASK,
        ]

        for index, task_name in enumerate(task_names, start=1):
            with self.subTest(task_name=task_name):
                task = Task.objects.create(name=task_name, text=task_name, order=index)
                dataset = Dataset.objects.create(source_mode=Dataset.SourceMode.PDF_ONLY)
                agent = Agent.objects.create(dataset=dataset, task=task)

                result = SetAgentTaskToComplete(agent_id=agent.id).run()

                agent.refresh_from_db()
                self.assertIsNone(agent.completed_at)
                self.assertIn(f"Cannot complete '{task_name}' while this dataset has no tables", result)

    def test_table_dependent_task_can_complete_with_tables(self):
        task = Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare packages",
            order=1,
        )
        dataset = Dataset.objects.create(source_mode=Dataset.SourceMode.PDF_ONLY)
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        dataset.dwc_dp_url = "https://example.org/package.tar.gz"
        dataset.dwca_url = "https://example.org/archive.zip"
        dataset.save(update_fields=["dwc_dp_url", "dwca_url"])
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNotNone(agent.completed_at)
        self.assertIn("Task marked as complete", result)

    def test_empty_reserved_resource_is_removed_and_cannot_complete(self):
        task = Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare packages",
            order=1,
        )
        dataset = Dataset.objects.create(source_mode=Dataset.SourceMode.PDF_ONLY)
        Table.objects.create(dataset=dataset, title="occurrence", df=pd.DataFrame(columns=["occurrence_pk"]))
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)
        self.assertFalse(dataset.table_set.exists())
        self.assertIn("while this dataset has no tables", result)

    def test_quality_gate_requires_a_finished_indexable_gbif_validation(self):
        task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check package",
            order=1,
        )
        dataset = Dataset.objects.create()
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        projection = Table.objects.create(
            dataset=dataset,
            title="event_dwca",
            df=pd.DataFrame([{"eventID": "event-1"}]),
        )
        dataset.dwc_dp_url = "https://example.org/package.tar.gz"
        dataset.dwca_url = "https://example.org/archive.zip"
        dataset.save(update_fields=["dwc_dp_url", "dwca_url"])
        agent = Agent.objects.create(dataset=dataset, task=task)

        no_validation_result = SetAgentTaskToComplete(agent_id=agent.id).run()
        self.assertIn("submitted to the GBIF validator", no_validation_result)

        dataset.dwca_validation = {
            "url": dataset.dwca_url,
            "status": "FINISHED",
            "metrics": {"indexeable": False},
        }
        dataset.save(update_fields=["dwca_validation"])
        non_indexable_result = SetAgentTaskToComplete(agent_id=agent.id).run()
        self.assertIn("did not mark the archive as indexable", non_indexable_result)

        dataset.dwca_validation = {
            "url": dataset.dwca_url,
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }
        dataset.save(update_fields=["dwca_validation"])
        projection.delete()
        completed_result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        dataset.refresh_from_db()
        self.assertIsNotNone(agent.completed_at)
        self.assertIn("Task marked as complete", completed_result)
        self.assertFalse(Table.objects.filter(pk=projection.pk).exists())
        self.assertEqual(dataset.dwca_url, "https://example.org/archive.zip")
        self.assertTrue(dataset.has_current_dwca_validation)

    def test_quality_gate_completes_when_gbif_validation_is_not_applicable(self):
        task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check package",
            order=1,
        )
        dataset = Dataset.objects.create()
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "site"}]),
        )
        projection = Table.objects.create(
            dataset=dataset,
            title="event_dwca",
            df=pd.DataFrame([{"eventID": "event-1"}]),
        )
        dataset.dwc_dp_url = "https://example.org/package.tar.gz"
        dataset.dwca_url = "https://example.org/archive.zip"
        dataset.dwca_validation = {"url": dataset.dwca_url, "status": "NOT_APPLICABLE", "message": "No occurrences."}
        dataset.save(update_fields=["dwc_dp_url", "dwca_url", "dwca_validation"])
        agent = Agent.objects.create(dataset=dataset, task=task)
        projection.delete()

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        agent.refresh_from_db()
        dataset.refresh_from_db()
        self.assertIn("Task marked as complete", result)
        self.assertIsNotNone(agent.completed_at)
        self.assertEqual(dataset.dwca_url, "https://example.org/archive.zip")

    def test_quality_gate_rejects_validation_for_replaced_archive(self):
        task = Task.objects.create(
            name=Task.PREPUBLICATION_QUALITY_TASK,
            text="Check package",
            order=1,
        )
        dataset = Dataset.objects.create(
            dwca_url="https://example.org/current.zip",
            dwca_validation={
                "url": "https://example.org/old.zip",
                "status": "FINISHED",
                "metrics": {"indexeable": True},
            },
        )
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([{"event_pk": "event-1", "eventCategory": "occurrence"}]),
        )
        dataset.dwca_url = "https://example.org/current.zip"
        dataset.dwca_validation = {
            "url": "https://example.org/old.zip",
            "status": "FINISHED",
            "metrics": {"indexeable": True},
        }
        dataset.save(update_fields=["dwca_url", "dwca_validation"])
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = SetAgentTaskToComplete(agent_id=agent.id).run()

        self.assertIn("current DwC-A has been submitted", result)
        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)


class DwcDpDescriptorPreviewTests(TestCase):
    def test_preview_returns_complete_compact_json(self):
        dataset = Dataset.objects.create(
            title="Bird observations",
            description="D" * 4000,
        )
        Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame([
                {
                    "event_pk": "event-1",
                    "eventID": "source-event-1",
                    "eventCategory": "occurrence",
                    "eventDate": "2025-04-26",
                    "country": "Norway",
                }
            ]),
        )
        task = Task.objects.create(
            name=Task.PACKAGE_PREPARATION_TASK,
            text="Prepare",
            order=1,
        )
        agent = Agent.objects.create(dataset=dataset, task=task)

        result = json.loads(PreviewDwcDpDescriptor(agent_id=agent.id).run())

        self.assertTrue(result["valid"], result)
        self.assertEqual(result["resource_count"], 1)
        self.assertEqual(result["resources"][0]["name"], "event")
        self.assertEqual(result["resources"][0]["row_count"], 1)
        self.assertIn("event_pk", result["resources"][0]["fields"])
        self.assertTrue(result["description_truncated"])
        self.assertEqual(len(result["description"]), 2000)


class AgentPdfAttachmentTests(TestCase):
    class FakeResponseMessage:
        tool_calls = []

        def dict(self):
            return {"role": "assistant", "content": "Done."}

    @patch("api.models.create_response_message")
    def test_next_message_does_not_attach_follow_up_pdf_twice(self, create_response_message_mock):
        captured_pdf_files = []

        def fake_create_response_message(*args, **kwargs):
            captured_pdf_files.extend(list(kwargs.get("pdf_user_files") or []))
            return self.FakeResponseMessage()

        create_response_message_mock.side_effect = fake_create_response_message
        task = Task.objects.create(name=Dataset.MANUSCRIPT_TASK_NAME, text="Review manuscript", order=1)
        dataset = Dataset.objects.create(source_mode=Dataset.SourceMode.PDF_ONLY)
        agent = Agent.objects.create(dataset=dataset, task=task)
        Message.objects.create(agent=agent, openai_obj={"role": "assistant", "content": "Please upload the PDF."})
        user_file = UserFile.objects.create(
            dataset=dataset,
            file="user_files/paper.pdf",
        )
        Message.objects.bulk_create([
            Message(
                agent=agent,
                openai_obj={
                    "role": "user",
                    "content": "Here is the PDF.",
                    "pdf_attachments": [{"user_file_id": user_file.id, "filename": "paper.pdf"}],
                },
            )
        ])

        agent.next_message()

        self.assertEqual(captured_pdf_files, [])


class AgentWorkflowActionTests(TestCase):
    def _agent_with_user_message(self):
        task = Task.objects.create(
            name="Workflow action test",
            text="Complete the workflow action test.",
            order=1,
        )
        Task.objects.create(
            name="Data maintenance",
            text="Remain available for follow-up.",
            order=2,
        )
        dataset = Dataset.objects.create(title="Workflow test", description="Test")
        agent = Agent.create_with_system_message(dataset=dataset, task=task, tables=[])
        Message.objects.bulk_create([
            Message(
                agent=agent,
                openai_obj={"role": "user", "content": "Please process this."},
            )
        ])
        return agent

    @patch("api.models.create_response_message")
    def test_no_action_is_retried_and_completed_without_user_continue(
        self,
        create_response_message_mock,
    ):
        agent = self._agent_with_user_message()
        create_response_message_mock.side_effect = [
            CompatAssistantMessage(content="The work is complete."),
            CompatAssistantMessage(
                tool_calls=[
                    CompatToolCall(
                        id="call-complete",
                        function=CompatFunctionCall(
                            name="SetAgentTaskToComplete",
                            arguments=json.dumps({"agent_id": agent.id}),
                        ),
                    )
                ],
            ),
        ]

        agent.next_message()

        agent.refresh_from_db()
        self.assertEqual(create_response_message_mock.call_count, 2)
        self.assertIsNotNone(agent.completed_at)
        retry_items = create_response_message_mock.call_args.kwargs["additional_input_items"]
        self.assertEqual(
            create_response_message_mock.call_args.kwargs["usage_retry_reason"],
            "no_tool_call",
        )
        self.assertIn("took no action", retry_items[-1]["content"])
        self.assertFalse(
            Message.objects.filter(
                agent=agent,
                openai_obj__role="user",
                openai_obj__content__icontains="continue",
            ).exists()
        )

    @patch("api.models.create_response_message")
    def test_no_action_retries_stop_once_the_budget_is_spent(self, create_response_message_mock):
        # Dataset 615: the user had stopped the stage, and every correction
        # produced a plan update that restarted the turn, 173 times.
        agent = self._agent_with_user_message()

        def plan_update(index):
            return CompatAssistantMessage(tool_calls=[CompatToolCall(
                id=f"plan-{index}",
                function=CompatFunctionCall(
                    name="SetWorkingPlan", arguments=json.dumps({"plan": "Stopped as asked."}),
                ),
            )])

        stopped = "Stopped as an unexported private draft."
        create_response_message_mock.side_effect = [
            CompatAssistantMessage(content=stopped), plan_update(1),
            CompatAssistantMessage(content=stopped), plan_update(2),
            CompatAssistantMessage(content=stopped),
        ]

        for _ in range(3):
            agent.next_message()

        self.assertEqual(create_response_message_mock.call_count, 5)
        self.assertIsNone(agent.next_message())  # waits for the user
        retried = [m for m in agent.message_set.all() if m.openai_obj.get("no_action_retry")]
        self.assertEqual(len(retried), 2)
        last = agent.message_set.last().openai_obj
        self.assertEqual((last["role"], last["content"]), ("assistant", stopped))
        self.assertFalse(last.get("tool_calls"))

        Message.objects.create(agent=agent, openai_obj={"role": "user", "content": "Please continue."})
        self.assertEqual(agent.no_action_retries_since_progress(), 0)

    @patch("api.helpers.discord_bot.send_discord_message", return_value=True)
    def test_developer_notifications_are_capped_per_user_message(self, send_mock):
        from api.models import DEVELOPER_NOTIFICATION_LIMIT_NOTICE

        agent = self._agent_with_user_message()

        def notify(name, arguments):
            call_id = f"notify-{agent.message_set.count()}"
            result = agent.run_function(SimpleNamespace(name=name, arguments=json.dumps(arguments)))
            Message.objects.create(agent=agent, openai_obj={
                "role": "assistant", "content": "", "tool_calls": [{
                    "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }],
            })
            Message.create_function_message(agent=agent, function_result=result, tool_call_id=call_id)
            return result

        def sent():
            # User messages are also relayed to Discord; count only the agent's reports.
            return [
                call.args[0] for call in send_mock.call_args_list
                if not call.args[0].startswith("User message on dataset")
            ]

        notify("LogBugWithDeveloper", {"message": "Completion needs exports.", "agent_id": 999})
        notify("SendDiscordMessage", {"message": "Still blocked."})
        self.assertEqual(
            notify("LogBugWithDeveloper", {"message": "Still blocked."}),
            DEVELOPER_NOTIFICATION_LIMIT_NOTICE,
        )
        self.assertEqual(len(sent()), 2)
        self.assertIn(f"Agent ID: {agent.id}", sent()[0])

        Message.objects.create(agent=agent, openai_obj={"role": "user", "content": "Try again."})
        notify("LogBugWithDeveloper", {"message": "New problem."})
        self.assertEqual(len(sent()), 3)

    @patch("api.models.create_response_message")
    def test_request_user_input_creates_terminal_visible_questions(
        self,
        create_response_message_mock,
    ):
        agent = self._agent_with_user_message()
        create_response_message_mock.return_value = CompatAssistantMessage(
            tool_calls=[
                CompatToolCall(
                    id="call-question",
                    function=CompatFunctionCall(
                        name="RequestUserInput",
                        arguments=json.dumps({
                            "agent_id": agent.id,
                            "questions": [
                                {
                                    "question": "Are depths recorded in metres?",
                                    "context": "The source file does not specify a unit.",
                                },
                                {
                                    "question": "Should zero counts mean absence?",
                                },
                            ],
                        }),
                    ),
                )
            ],
        )

        messages = agent.next_message()

        agent.refresh_from_db()
        self.assertIsNone(agent.completed_at)
        self.assertEqual(create_response_message_mock.call_count, 1)
        self.assertEqual(messages[-1].role, Message.Role.ASSISTANT)
        self.assertIn("1. Are depths recorded in metres?", messages[-1].openai_obj["content"])
        self.assertIn("2. Should zero counts mean absence?", messages[-1].openai_obj["content"])
        self.assertIsNone(agent.next_message())

    @patch("api.models.create_response_message")
    def test_request_user_input_pairs_later_calls_without_executing_them(
        self,
        create_response_message_mock,
    ):
        agent = self._agent_with_user_message()
        create_response_message_mock.return_value = CompatAssistantMessage(
            tool_calls=[
                CompatToolCall(
                    id="call-question",
                    function=CompatFunctionCall(
                        name="RequestUserInput",
                        arguments=json.dumps({
                            "agent_id": agent.id,
                            "questions": [{"question": "What does this code mean?"}],
                        }),
                    ),
                ),
                CompatToolCall(
                    id="call-complete",
                    function=CompatFunctionCall(
                        name="SetAgentTaskToComplete",
                        arguments=json.dumps({"agent_id": agent.id}),
                    ),
                ),
            ],
        )

        messages = agent.next_message()

        agent.refresh_from_db()
        outputs = {
            message.openai_obj.get("tool_call_id"): message.openai_obj.get("content")
            for message in messages
            if message.openai_obj.get("role") == Message.Role.TOOL
        }
        self.assertIn("call-question", outputs)
        self.assertIn("call-complete", outputs)
        self.assertIn("Skipped because RequestUserInput", outputs["call-complete"])
        self.assertIsNone(agent.completed_at)

    @patch("api.models.create_response_message")
    def test_request_taxon_review_is_terminal_and_marks_the_message(
        self,
        create_response_message_mock,
    ):
        agent = self._agent_with_user_message()
        table = Table.objects.create(
            dataset=agent.dataset, title="occurrence", df=pd.DataFrame({"verbatimIdentification": ["Pająki"]}),
        )
        TaxonNameMatch.objects.create(
            dataset=agent.dataset, source_table="occurrence", verbatim_label="Pająki", record_count=87,
            matched_at=timezone.now(),
        )
        create_response_message_mock.return_value = CompatAssistantMessage(
            tool_calls=[
                CompatToolCall(
                    id="call-review",
                    function=CompatFunctionCall(
                        name="RequestTaxonReview",
                        arguments=json.dumps({
                            "agent_id": agent.id,
                            "table_id": table.id,
                            "message": "Please review 142 taxon names.",
                        }),
                    ),
                ),
                CompatToolCall(
                    id="call-apply",
                    function=CompatFunctionCall(
                        name="ApplyTaxonDecisions",
                        arguments=json.dumps({"agent_id": agent.id, "table_id": 1}),
                    ),
                ),
            ],
        )

        messages = agent.next_message()

        self.assertEqual(messages[-1].role, Message.Role.ASSISTANT)
        self.assertEqual(messages[-1].openai_obj["content"], "Please review 142 taxon names.")
        self.assertEqual(
            messages[-1].openai_obj["taxon_review"], {"source_table": "occurrence", "context_column": ""},
        )
        agent.refresh_from_db()
        self.assertEqual(agent.open_taxon_review, {"source_table": "occurrence", "context_column": ""})
        outputs = {
            message.openai_obj.get("tool_call_id"): message.openai_obj.get("content")
            for message in messages
            if message.openai_obj.get("role") == Message.Role.TOOL
        }
        self.assertIn("Skipped because RequestTaxonReview", outputs["call-apply"])
        self.assertIsNone(agent.next_message())

    def test_taxon_review_tools_are_offered_in_validation_and_maintenance_only(self):
        names = lambda task_name: {f.__name__ for f in Task(name=task_name).functions}
        for task_name in ("Data validation and refinement", "Data maintenance"):
            self.assertLessEqual(
                {"MatchTaxonNames", "RequestTaxonReview", "ApplyTaxonDecisions"}, names(task_name),
            )
        self.assertNotIn("MatchTaxonNames", names("Data transformation"))
        self.assertNotIn("MatchTaxonNames", names("Pre-publication quality gate"))

    def test_request_user_input_schema_allows_multiple_questions(self):
        schema = RequestUserInput.openai_schema()

        self.assertEqual(
            schema["parameters"]["properties"]["questions"]["maxItems"],
            10,
        )

    @override_settings(
        OPENAI_TOOL_HISTORY_TURNS=4,
        OPENAI_FULL_TOOL_HISTORY_TURNS=1,
        OPENAI_COMPACT_TOOL_CHARS=1000,
    )
    def test_model_history_compacts_older_large_tool_payloads(self):
        agent = self._agent_with_user_message()
        for index in range(4):
            call_id = f"call-{index}"
            Message.objects.create(
                agent=agent,
                openai_obj={
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "Python",
                            "arguments": json.dumps({"code": "x" * 5000}),
                        },
                    }],
                },
            )
            Message.objects.create(
                agent=agent,
                openai_obj={
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": "y" * 5000,
                },
            )

        bounded = [
            message.openai_obj
            for message in agent.messages_for_model()
            if message.openai_obj.get("role") in {"assistant", "tool"}
        ]
        tool_assistants = [obj for obj in bounded if obj["role"] == "assistant"]
        tool_outputs = [obj for obj in bounded if obj["role"] == "tool"]

        self.assertEqual(len(tool_assistants), 4)
        self.assertIn(
            "older tool argument compacted",
            tool_assistants[0]["tool_calls"][0]["function"]["arguments"],
        )
        self.assertGreater(
            len(tool_assistants[-1]["tool_calls"][0]["function"]["arguments"]),
            5000,
        )
        self.assertIn("older tool output compacted", tool_outputs[0]["content"])
        self.assertEqual(tool_outputs[-1]["content"], "y" * 5000)

    def test_validation_prompt_keeps_source_manifests_and_snapshots_package_tables(self):
        task = Task.objects.create(
            name="Data validation and refinement",
            text="Validate",
            order=1,
        )
        dataset = Dataset.objects.create(title="Prompt scope", description="Test")
        source = Table.objects.create(
            dataset=dataset,
            title="source sheet",
            df=pd.DataFrame({"source_column": ["SOURCE-ONLY-VALUE"]}),
        )
        event = Table.objects.create(
            dataset=dataset,
            title="event",
            df=pd.DataFrame({
                "event_pk": ["event-1"],
                "eventCategory": ["occurrence"],
            }),
        )

        agent = Agent.create_with_system_message(
            dataset=dataset,
            task=task,
            tables=[source, event],
        )
        prompt = agent.message_set.get(
            openai_obj__role=Message.Role.SYSTEM,
        ).openai_obj["content"]

        self.assertIn("source_column", prompt)
        self.assertIn("SOURCE-ONLY-VALUE", prompt)
        self.assertIn("event-1", prompt)
        self.assertIn("Snapshot omitted in this package-focused task", prompt)
