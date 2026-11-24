"""GBIF identifier formatting must preserve data and archive joins."""
import csv
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from django.test import SimpleTestCase

from api.taxon_projection import project_col_ids, reviewed_col_ids


class ReviewedColProjectionTests(SimpleTestCase):
    def test_only_owned_col_urls_are_translated_and_join_columns_are_excluded(self):
        link = 'https://api.checklistbank.org/dataset/316691/taxon/45CS7'
        supplied = 'https://api.checklistbank.org/dataset/999/taxon/45CS7'
        identifiers = reviewed_col_ids([
            SimpleNamespace(reviewed_taxon_ids={'i1': link, 'i2': 'https://example.org/taxon/123'}),
            SimpleNamespace(reviewed_taxon_ids={}),
        ])
        self.assertEqual(identifiers, {link: 'col:45CS7'})
        frame = pd.DataFrame({'taxonID': [link, supplied, pd.NA],
                              'taxonConceptID': [link, supplied, pd.NA],
                              'scientificNameID': [link, supplied, pd.NA]})
        before = frame.copy()
        # In a Taxon core, and in an extension using taxonID as its foreign key,
        # that column must keep its identifiers even when they resemble COL URLs.
        projected = project_col_ids(frame, identifiers, exclude=('TAXONID',))
        self.assertEqual(projected['taxonID'].iloc[0], link)
        self.assertEqual(projected['taxonConceptID'].iloc[0], 'col:45CS7')
        self.assertEqual(projected['taxonConceptID'].iloc[1], supplied)
        self.assertTrue(pd.isna(projected['taxonConceptID'].iloc[2]))
        self.assertEqual(projected['scientificNameID'].iloc[0], link)
        pd.testing.assert_frame_equal(frame, before)

    def test_malformed_ownership_metadata_does_not_block_other_reviewed_ids(self):
        link = 'https://api.checklistbank.org/dataset/316691/taxon/45CS7'
        identifiers = reviewed_col_ids([
            SimpleNamespace(reviewed_taxon_ids={'valid': link, 'empty': None, 'number': 123,
                                               'object': {'url': link}, 'list': [link]}),
            SimpleNamespace(reviewed_taxon_ids=None),
            SimpleNamespace(reviewed_taxon_ids=[link]),
        ])
        self.assertEqual(identifiers, {link: 'col:45CS7'})

    @patch('api.helpers.publish.Minio')
    @patch('api.helpers.publish.upload_file')
    def test_serialized_extension_ids_are_formatted_without_rewriting_archive_joins(self, upload_mock, _minio):
        from api.dwc_specs import DarwinCoreCoreType, DarwinCoreExtensionType
        from api.helpers.publish import upload_dwca

        link = 'https://api.checklistbank.org/dataset/316691/taxon/45CS7'
        written = {}

        def capture_archive(client, bucket, object_name, local_path):
            with zipfile.ZipFile(local_path) as archive:
                for name in archive.namelist():
                    if name.endswith('.txt'):
                        written[name] = list(csv.reader(io.StringIO(archive.read(name).decode())))

        upload_mock.side_effect = capture_archive
        # A Taxon-core URL is a join key, even when the same URL is a reviewed concept.
        core = pd.DataFrame([{'taxonID': link, 'scientificName': 'Myrmica sabuleti', 'taxonConceptID': link}])
        extension = pd.DataFrame([{'taxonID': link, 'measurementType': 'habitat', 'measurementValue': 'wet'}])
        upload_dwca(core, 'Example', 'Description', DarwinCoreCoreType.TAXON,
                    extensions=[(extension, DarwinCoreExtensionType.MEASUREMENT_OR_FACT, 'taxonID')],
                    reviewed_taxon_ids={link: 'col:45CS7'})
        taxon = dict(zip(written['taxon.txt'][0], written['taxon.txt'][1]))
        self.assertEqual(taxon['taxonID'], link)
        self.assertEqual(taxon['taxonConceptID'], 'col:45CS7')
        measurement = next(rows for name, rows in written.items() if 'measurements_or_facts' in name)
        self.assertEqual(measurement[1][0], link)

        written.clear()
        # Occurrence extensions may use taxonID as a Taxon-core foreign key too.
        extension = pd.DataFrame([{'taxonID': link, 'occurrenceID': 'o1', 'taxonConceptID': link,
                                   'scientificName': 'Myrmica sabuleti', 'basisOfRecord': 'HumanObservation'}])
        upload_dwca(core, 'Example', 'Description', DarwinCoreCoreType.TAXON,
                    extensions=[(extension, DarwinCoreExtensionType.OCCURRENCE, 'taxonID')],
                    reviewed_taxon_ids={link: 'col:45CS7'})
        taxon = dict(zip(written['taxon.txt'][0], written['taxon.txt'][1]))
        self.assertEqual(taxon['taxonID'], link)
        occurrence = next(rows for name, rows in written.items() if 'occurrence' in name)
        row = dict(zip(occurrence[0], occurrence[1]))
        self.assertEqual(occurrence[1][0], link)
        self.assertEqual(row['taxonConceptID'], 'col:45CS7')

        written.clear()
        # An occurrence extension has an external taxonID independently of its Event-core link.
        core = pd.DataFrame([{'eventID': 'e1'}])
        extension = pd.DataFrame([{'_coreid': 'e1', 'occurrenceID': 'o1', 'taxonID': link,
                                   'scientificName': 'Myrmica sabuleti', 'basisOfRecord': 'HumanObservation'}])
        upload_dwca(core, 'Example', 'Description', DarwinCoreCoreType.EVENT,
                    extensions=[(extension, DarwinCoreExtensionType.OCCURRENCE, '_coreid')],
                    reviewed_taxon_ids={link: 'col:45CS7'})
        occurrence = next(rows for name, rows in written.items() if 'occurrence' in name)
        row = dict(zip(occurrence[0], occurrence[1]))
        self.assertEqual(occurrence[1][0], 'e1')
        self.assertEqual(row['taxonID'], 'col:45CS7')
        self.assertEqual(extension['taxonID'].iloc[0], link)
