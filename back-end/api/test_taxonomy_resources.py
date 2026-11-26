"""ChatIPT taxonomy resources: checklists modelled beside DwC-DP tables and projected to a Taxon core."""
import json
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from django.test import SimpleTestCase, TestCase

from api.dwc_dp_specs import (
    DWC_DP_PROFILE_URL,
    RESERVED_TABLE_NAMES,
    build_dwc_dp_explorer_model,
    create_dwc_dp_archive,
    validate_dwc_dp_resources,
)
from api.dwc_specs import DarwinCoreCoreType, DarwinCoreExtensionType
from api.taxonomy_resources import (
    NAME_USAGE,
    PACKAGE_TABLE_NAMES,
    TAXONOMY_TABLE_NAMES,
    TAXONOMY_TABLE_SPECS,
    TaxonomyProjectionError,
    package_table_spec,
    taxon_archive,
)


def checklist():
    usage = pd.DataFrame([
        {"nameUsage_pk": "u1", "taxonID": "ocimum", "scientificName": "Ocimum", "taxonRank": "genus",
         "taxonomicStatus": "accepted", "sourceLocation": "LIST.TXT line 1"},
        {"nameUsage_pk": "u2", "taxonID": "afr", "scientificName": "Ocimum × africanum Lour.",
         "taxonRank": "species", "taxonomicStatus": "accepted", "parentNameUsage_fk": "u1"},
        {"nameUsage_pk": "u3", "taxonID": "cit", "scientificName": "Ocimum × citriodorum Vis.",
         "taxonRank": "species", "taxonomicStatus": "synonym", "acceptedNameUsage_fk": "u2",
         "acceptedNameUsageID": "source-afr"},
    ])
    vernacular = pd.DataFrame([
        {"nameUsage_fk": "u2", "vernacularName": "Lemon basil", "language": "en"},
        {"nameUsage_fk": "u2", "vernacularName": "Citroenbasilicum", "language": "nl"},
    ])
    return {NAME_USAGE: usage, "taxonomy-vernacular-name": vernacular}


class RegistryTests(SimpleTestCase):
    def test_taxonomy_resources_extend_the_package_without_reserved_names(self):
        self.assertFalse(TAXONOMY_TABLE_NAMES & RESERVED_TABLE_NAMES)
        self.assertEqual(PACKAGE_TABLE_NAMES, RESERVED_TABLE_NAMES | TAXONOMY_TABLE_NAMES)
        # The archive conversion's verbatim tables keep their own contract.
        self.assertNotIn("taxonomy-taxon", PACKAGE_TABLE_NAMES)

    def test_fields_come_from_the_taxon_core_and_extension_definitions(self):
        usage = package_table_spec(NAME_USAGE)
        for term in ("taxonID", "scientificName", "acceptedNameUsageID", "taxonomicStatus", "vernacularName"):
            self.assertIn(term, usage.fields)
        self.assertEqual(usage.primary_key, ["nameUsage_pk"])
        self.assertTrue(usage.field_descriptors["scientificName"]["constraints"]["required"])
        self.assertEqual(usage.field_descriptors["taxonomicStatus"]["dcterms:isVersionOf"],
                         "http://rs.tdwg.org/dwc/terms/taxonomicStatus")
        vernacular = package_table_spec("taxonomy-vernacular-name")
        self.assertTrue(vernacular.field_descriptors["vernacularName"]["constraints"]["required"])
        self.assertTrue(vernacular.field_descriptors["nameUsage_fk"]["constraints"]["required"])
        self.assertIn("language", vernacular.fields)
        for spec in TAXONOMY_TABLE_SPECS.values():
            self.assertIn("sourceLocation", spec.fields)
            for name, descriptor in spec.field_descriptors.items():
                if not name.endswith(("_pk", "_fk")) and name != "sourceLocation":
                    self.assertTrue(descriptor["dcterms:isVersionOf"], (spec.name, name))

    def test_taxon_measurements_have_a_resource(self):
        spec = package_table_spec("taxonomy-measurement-or-fact")
        self.assertTrue(spec.field_descriptors["measurementType"]["constraints"]["required"])
        self.assertEqual(spec.foreign_keys[0]["reference"], {"resource": NAME_USAGE, "fields": "nameUsage_pk"})

    def test_unknown_names_list_both_kinds_of_table(self):
        with self.assertRaises(KeyError) as raised:
            package_table_spec("taxon")
        self.assertIn("taxonomy-name-usage", str(raised.exception))


class ValidationTests(SimpleTestCase):
    def test_a_checklist_alone_validates(self):
        result = validate_dwc_dp_resources(checklist())
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["resources"], [NAME_USAGE, "taxonomy-vernacular-name"])

    def test_taxonomy_keys_names_and_fields_are_enforced(self):
        resources = checklist()
        resources[NAME_USAGE].loc[2, "acceptedNameUsage_fk"] = "missing"
        resources[NAME_USAGE].loc[1, "scientificName"] = None
        resources["taxonomy-vernacular-name"]["nameUsage_fk"] = ["u2", "u9"]
        resources["taxonomy-vernacular-name"]["vernacularNameLanguage"] = "x"
        errors = "\n".join(validate_dwc_dp_resources(resources)["errors"])
        self.assertIn("acceptedNameUsage_fk", errors)
        self.assertIn("blank values in required field 'scientificName'", errors)
        self.assertIn("u9", errors)
        self.assertIn("vernacularNameLanguage", errors)

    def test_taxonomy_keys_must_not_carry_surrounding_spaces(self):
        resources = checklist()
        resources[NAME_USAGE].loc[1, "nameUsage_pk"] = " u2 "
        errors = "\n".join(validate_dwc_dp_resources(resources)["errors"])
        self.assertIn("'nameUsage_pk' has values with surrounding spaces", errors)

    def test_checklist_and_standard_tables_validate_together(self):
        resources = checklist()
        resources["bibliographic-resource"] = pd.DataFrame([{"reference_pk": "r1", "bibliographicCitation": "POWO"}])
        result = validate_dwc_dp_resources(resources)
        self.assertTrue(result["valid"], result["errors"])


class ExportTests(SimpleTestCase):
    def _export(self, resources):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.tar.gz"
            descriptor = create_dwc_dp_archive(path, resources, "Ocimum", "Checklist", include_eml=False)
            with tarfile.open(path) as archive:
                names = archive.getnames()
        return descriptor, names

    def test_a_checklist_alone_is_a_generic_data_package_with_enforced_links(self):
        descriptor, names = self._export(checklist())
        self.assertEqual(descriptor["profile"], "data-package")
        self.assertIn("taxonomy-name-usage.csv", names)
        resources = {resource["name"]: resource for resource in descriptor["resources"]}
        usage_schema = resources[NAME_USAGE]["schema"]
        self.assertEqual(usage_schema["primaryKey"], ["nameUsage_pk"])
        self.assertEqual({key["fields"] for key in usage_schema["foreignKeys"]},
                         {"parentNameUsage_fk", "acceptedNameUsage_fk"})
        self.assertEqual(resources["taxonomy-vernacular-name"]["schema"]["foreignKeys"][0]["reference"],
                         {"resource": NAME_USAGE, "fields": "nameUsage_pk"})

    def test_export_validates_taxonomy_resources_against_their_schemas(self):
        resources = checklist()
        resources[NAME_USAGE] = resources[NAME_USAGE].drop(columns=["scientificName"])
        with self.assertRaisesRegex(ValueError, "missing required field 'scientificName'"):
            self._export(resources)
        with self.assertRaisesRegex(ValueError, "referenced resource 'taxonomy-name-usage' is absent"):
            self._export({"taxonomy-vernacular-name": checklist()["taxonomy-vernacular-name"]})

    def test_a_mixed_package_keeps_the_dwc_dp_profile(self):
        resources = checklist()
        resources["bibliographic-resource"] = pd.DataFrame([{"reference_pk": "r1", "bibliographicCitation": "POWO"}])
        descriptor, names = self._export(resources)
        self.assertEqual(descriptor["profile"], DWC_DP_PROFILE_URL)
        self.assertIn("bibliographic-resource.csv", names)
        self.assertIn("taxonomy-vernacular-name.csv", names)


class ProjectionTests(SimpleTestCase):
    def test_links_and_extensions_use_the_archive_taxon_ids(self):
        archive = taxon_archive(checklist())
        core = archive.core.set_index("taxonID")
        self.assertEqual(list(core.index), ["ocimum", "afr", "cit"])
        self.assertEqual(core.loc["afr", "parentNameUsageID"], "ocimum")
        self.assertEqual(core.loc["cit", "acceptedNameUsageID"], "afr")
        self.assertNotIn("nameUsage_pk", archive.core)
        self.assertNotIn("sourceLocation", archive.core)
        self.assertIn("taxonomy-name-usage: sourceLocation (1 values) has no term in the archive", "\n".join(archive.notes))
        self.assertTrue(any("acceptedNameUsageID" in note for note in archive.notes))
        (rows, extension_type, core_id), = archive.extensions
        self.assertEqual(extension_type, DarwinCoreExtensionType.VERNACULAR_NAME)
        self.assertEqual(list(rows[core_id]), ["afr", "afr"])
        self.assertNotIn("nameUsage_fk", rows)

    def test_duplicate_supplied_ids_fall_back_to_package_keys(self):
        resources = checklist()
        resources[NAME_USAGE]["taxonID"] = ["same", "Same", "other"]
        archive = taxon_archive(resources)
        self.assertEqual(list(archive.core["taxonID"]), ["u1", "u2", "u3"])
        self.assertEqual(list(archive.extensions[0][0]["_coreid"]), ["u2", "u2"])

    def test_keys_that_differ_only_in_case_are_numbered(self):
        resources = checklist()
        resources[NAME_USAGE]["taxonID"] = None
        resources[NAME_USAGE]["nameUsage_pk"] = ["u1", "U1", "u3"]
        resources[NAME_USAGE]["parentNameUsage_fk"] = [None, "u1", None]
        resources[NAME_USAGE]["acceptedNameUsage_fk"] = [None, None, "U1"]
        resources["taxonomy-vernacular-name"]["nameUsage_fk"] = ["U1", "U1"]
        archive = taxon_archive(resources)
        self.assertEqual(list(archive.core["taxonID"]), ["name-usage-1", "name-usage-2", "name-usage-3"])
        self.assertEqual(archive.core.loc[1, "parentNameUsageID"], "name-usage-1")
        self.assertEqual(archive.core.loc[2, "acceptedNameUsageID"], "name-usage-2")
        self.assertEqual(list(archive.extensions[0][0]["_coreid"]), ["name-usage-2", "name-usage-2"])

    def test_a_supplied_external_link_stays_when_there_is_no_local_one(self):
        resources = checklist()
        resources[NAME_USAGE].loc[0, "parentNameUsageID"] = "gbif:6"
        archive = taxon_archive(resources)
        self.assertEqual(archive.core.loc[0, "parentNameUsageID"], "gbif:6")

    def test_no_name_usages_cannot_be_projected(self):
        with self.assertRaises(TaxonomyProjectionError):
            taxon_archive({"taxonomy-vernacular-name": checklist()["taxonomy-vernacular-name"]})


class WorkflowTests(TestCase):
    def setUp(self):
        from api.models import Agent, Dataset, Table, Task

        task = Task.objects.create(name="Data validation and refinement", text="Validate", order=1)
        self.dataset = Dataset.objects.create(title="Ocimum", description="Checklist")
        self.agent = Agent.objects.create(dataset=self.dataset, task=task)
        self.tables = {name: Table.objects.create(dataset=self.dataset, title=name, df=df)
                       for name, df in checklist().items()}
        self.source = Table.objects.create(dataset=self.dataset, title="LIST.TXT",
                                           df=pd.DataFrame({"Source text": ["a", "b"]}))

    def test_cleanup_keeps_taxonomy_resources_and_removes_working_tables(self):
        from api.agent_tools import _remove_final_staging_tables

        self.assertEqual(_remove_final_staging_tables(self.dataset), ["LIST.TXT"])
        self.assertEqual(set(self.dataset.table_set.values_list("title", flat=True)), set(self.tables))

    def test_editing_or_deleting_a_taxonomy_resource_invalidates_the_package(self):
        from api.models import Dataset

        Dataset.objects.filter(pk=self.dataset.pk).update(dwc_dp_url="https://example.org/dp.tar.gz")
        table = self.tables["taxonomy-vernacular-name"]
        table.df = table.df.iloc[:1]
        table.save()
        self.dataset.refresh_from_db()
        self.assertFalse(self.dataset.dwc_dp_url)

        Dataset.objects.filter(pk=self.dataset.pk).update(dwc_dp_url="https://example.org/dp.tar.gz")
        table.delete()
        self.dataset.refresh_from_db()
        self.assertFalse(self.dataset.dwc_dp_url)

    def test_validation_uses_taxonomy_resources_by_title(self):
        from api.agent_tools import ValidateDwcDp

        result = json.loads(ValidateDwcDp(agent_id=self.agent.id).run())
        self.assertTrue(result["valid"], result)
        self.assertEqual(result["resources"], [NAME_USAGE, "taxonomy-vernacular-name"])

    def test_schema_lookup_lists_and_describes_taxonomy_resources(self):
        from api.agent_tools import GetDwcDpTableInfo

        self.assertIn("taxonomy-name-usage", GetDwcDpTableInfo().run())
        manifest = GetDwcDpTableInfo(table_name="taxonomy-vernacular-name").run()
        self.assertIn("nameUsage_fk -> taxonomy-name-usage.nameUsage_pk", manifest.replace("→", "->"))

    @patch("api.agent_tools.upload_dwca", return_value="https://example.org/taxon.zip")
    def test_upload_projects_taxonomy_resources_as_a_taxon_core(self, upload_mock):
        from api.agent_tools import UploadDwCA

        result = UploadDwCA(agent_id=self.agent.id, core_type=DarwinCoreCoreType.TAXON,
                            project_taxonomy_resources=True).run()

        self.assertIn("https://example.org/taxon.zip", result)
        self.assertIn("Taxon core: 3 name usages.", result)
        core, = upload_mock.call_args.args[:1]
        self.assertEqual(list(core["taxonID"]), ["ocimum", "afr", "cit"])
        self.assertEqual(upload_mock.call_args.kwargs["core_type"], DarwinCoreCoreType.TAXON)
        (_, extension_type, _), = upload_mock.call_args.kwargs["extensions"]
        self.assertEqual(extension_type, DarwinCoreExtensionType.VERNACULAR_NAME)
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.dwca_url, "https://example.org/taxon.zip")

    @patch("api.agent_tools.upload_dwca", return_value="https://example.org/taxon.zip")
    def test_agent_extensions_join_the_coded_build_by_name_usage_key(self, upload_mock):
        from api.agent_tools import DwcaExtensionTable, UploadDwCA
        from api.models import Table

        relations = Table.objects.create(dataset=self.dataset, title="relations", df=pd.DataFrame([
            {"usage": "u3", "relationshipOfResource": "host of", "relatedResourceID": "u2"},
            {"usage": "u3", "relationshipOfResource": "host of", "relatedResourceID": "gbif:2927304"},
        ]))
        usage_table = self.tables[NAME_USAGE]
        for supplied, expected in ((["ocimum", "afr", "cit"], (["cit", "cit"], "afr")),
                                   (["same", "Same", "other"], (["u3", "u3"], "u2"))):
            usage_table.df = usage_table.df.assign(taxonID=supplied)
            usage_table.save()
            result = UploadDwCA(
                agent_id=self.agent.id, core_type=DarwinCoreCoreType.TAXON, project_taxonomy_resources=True,
                extension_tables=[DwcaExtensionTable(
                    table_id=relations.id, core_id_column="usage", name_usage_columns=["relatedResourceID"],
                    extension_type=DarwinCoreExtensionType.RESOURCE_RELATIONSHIP)],
            ).run()

            self.assertIn("from table", result)
            self.assertIn("1 'relatedResourceID' values are not name usage keys", result)
            rows, extension_type, core_id = upload_mock.call_args.kwargs["extensions"][-1]
            self.assertEqual(extension_type, DarwinCoreExtensionType.RESOURCE_RELATIONSHIP)
            self.assertEqual((list(rows[core_id]), rows["relatedResourceID"].iloc[0]), expected)
            self.assertEqual(rows["relatedResourceID"].iloc[1], "gbif:2927304")
            self.assertNotIn("usage", rows)

    @patch("api.agent_tools.upload_dwca", return_value="https://example.org/taxon.zip")
    def test_a_coded_extension_can_be_omitted_and_replaced(self, upload_mock):
        from api.agent_tools import DwcaExtensionTable, UploadDwCA
        from api.models import Table

        names = Table.objects.create(dataset=self.dataset, title="names", df=pd.DataFrame([
            {"usage": "u2", "vernacularName": "Lemon basil", "language": "en", "source": "POWO"}]))
        result = UploadDwCA(
            agent_id=self.agent.id, core_type=DarwinCoreCoreType.TAXON, project_taxonomy_resources=True,
            omit_taxonomy_resources=["taxonomy-vernacular-name"],
            extension_tables=[DwcaExtensionTable(table_id=names.id, core_id_column="usage",
                                                 extension_type=DarwinCoreExtensionType.VERNACULAR_NAME)],
        ).run()

        self.assertIn("taxonomy-vernacular-name (2 rows) was left out of the archive", result)
        (rows, extension_type, _), = upload_mock.call_args.kwargs["extensions"]
        self.assertEqual((extension_type, list(rows["source"])), (DarwinCoreExtensionType.VERNACULAR_NAME, ["POWO"]))
        self.assertIn("cannot be omitted", UploadDwCA(
            agent_id=self.agent.id, core_type=DarwinCoreCoreType.TAXON, project_taxonomy_resources=True,
            omit_taxonomy_resources=[NAME_USAGE]).run())

    @patch("api.agent_tools.upload_dwca")
    def test_agent_extensions_must_link_and_not_repeat_a_coded_extension(self, upload_mock):
        from api.agent_tools import DwcaExtensionTable, UploadDwCA
        from api.models import Table

        names = Table.objects.create(dataset=self.dataset, title="names",
                                     df=pd.DataFrame([{"usage": "u9", "vernacularName": "Basil"}]))
        for extension_type, expected in ((DarwinCoreExtensionType.VERNACULAR_NAME, "already comes from the taxonomy resources"),
                                         (DarwinCoreExtensionType.MEASUREMENT_OR_FACT, "u9")):
            result = UploadDwCA(
                agent_id=self.agent.id, core_type=DarwinCoreCoreType.TAXON, project_taxonomy_resources=True,
                extension_tables=[DwcaExtensionTable(table_id=names.id, core_id_column="usage",
                                                     extension_type=extension_type)],
            ).run()
            self.assertIn(expected, result)
        upload_mock.assert_not_called()

    def test_upload_projection_needs_a_taxon_core(self):
        from api.agent_tools import UploadDwCA

        result = UploadDwCA(agent_id=self.agent.id, core_type=DarwinCoreCoreType.OCCURRENCE,
                            project_taxonomy_resources=True).run()
        self.assertIn("set core_type to taxon", result)

    @patch("api.quality_report._delete_archive")
    @patch("api.quality_report.agent_tools.submit_gbif_validation", return_value="key-1")
    @patch("api.helpers.publish.upload_dwca", return_value="https://example.org/provisional.zip")
    def test_refinement_validates_a_provisional_taxon_core(self, upload_mock, _submit, _delete):
        from api.quality_report import start_refinement_report

        payload = json.loads(start_refinement_report(self.agent))

        self.assertEqual(payload["status"], "RUNNING")
        self.assertEqual(upload_mock.call_args.args[3], DarwinCoreCoreType.TAXON)
        self.assertEqual(len(upload_mock.call_args.kwargs["extensions"]), 1)

    def test_record_count_uses_the_name_usages(self):
        from api.serializers import DatasetListSerializer

        self.source.delete()
        self.assertEqual(DatasetListSerializer().get_record_count(self.dataset), 3)

    def test_explorer_shows_a_taxonomy_data_package(self):
        model = build_dwc_dp_explorer_model(self.dataset)
        self.assertEqual(model["packageType"], "taxonomy-data-package")
        self.assertEqual({node["id"] for node in model["nodes"]}, set(self.tables))
        self.assertIn(("taxonomy-vernacular-name", NAME_USAGE),
                      {(edge["source"], edge["target"]) for edge in model["edges"]})


class SynonymRowTests(SimpleTestCase):
    def test_the_checklist_decides_which_rows_are_synonyms(self):
        from api.taxonomy_resources import treated_as_synonyms

        df = pd.DataFrame([
            {"nameUsage_pk": "a", "acceptedNameUsage_fk": None, "taxonID": "1", "acceptedNameUsageID": None, "taxonomicStatus": "accepted"},
            {"nameUsage_pk": "b", "acceptedNameUsage_fk": "a", "taxonID": "2", "acceptedNameUsageID": None, "taxonomicStatus": None},
            {"nameUsage_pk": "c", "acceptedNameUsage_fk": "c", "taxonID": "3", "acceptedNameUsageID": "9", "taxonomicStatus": "synonym"},
            {"nameUsage_pk": "d", "acceptedNameUsage_fk": None, "taxonID": "4", "acceptedNameUsageID": "1", "taxonomicStatus": None},
            {"nameUsage_pk": "e", "acceptedNameUsage_fk": None, "taxonID": "5", "acceptedNameUsageID": "5", "taxonomicStatus": None},
            {"nameUsage_pk": "f", "acceptedNameUsage_fk": None, "taxonID": "6", "acceptedNameUsageID": None, "taxonomicStatus": "Misapplied"},
        ])
        # The local link wins over a conflicting supplied ID; then the supplied ID; then the status.
        self.assertEqual(treated_as_synonyms(df), [False, True, False, True, False, True])


@patch("api.taxon_matching.parse_names", side_effect=__import__("api.taxon_matching", fromlist=["x"]).TaxonServiceError("parser down"))
@patch("api.taxon_matching.col_release", return_value={"checklistKey": "col", "alias": "COL26.6 XR", "checklistBankDatasetKey": "315557"})
@patch("api.taxon_matching.review_aids", return_value={})
@patch("api.taxon_matching.match_col")
class ChecklistNameReviewTests(TestCase):
    def setUp(self):
        from api.models import Agent, Dataset, Table, Task

        task = Task.objects.create(name="Data validation and refinement", text="Validate", order=1)
        self.dataset = Dataset.objects.create(title="Spiders")
        self.agent = Agent.objects.create(dataset=self.dataset, task=task)
        self.table = Table.objects.create(dataset=self.dataset, title=NAME_USAGE, df=pd.DataFrame([
            {"nameUsage_pk": "u1", "taxonID": "loc-1", "scientificName": "Araneae", "taxonRank": "order",
             "verbatimScientificName": None},
            {"nameUsage_pk": "u2", "taxonID": "loc-2", "scientificName": "Araneae", "taxonRank": "order",
             "acceptedNameUsage_fk": "u3", "verbatimScientificName": None},
            {"nameUsage_pk": "u3", "taxonID": "loc-3", "scientificName": "Araneida", "taxonRank": "order",
             "verbatimScientificName": "Araneida (as written)"},
        ]))

    def _match(self, match_col):
        from api import taxon_matching

        def fake(queries, deadline=None, verbose_exact=False):
            payload = {"usage": {"key": "5W", "name": "Araneae", "canonicalName": "Araneae", "authorship": "",
                                 "rank": "ORDER", "status": "ACCEPTED"},
                       "classification": [{"key": "N", "name": "Animalia", "rank": "KINGDOM"}],
                       "diagnostics": {"matchType": "EXACT", "confidence": 99}}
            return [taxon_matching.summarize_match(payload if query["scientificName"] == "Araneae" else {})
                    for query in queries]
        match_col.side_effect = fake

    def test_matching_keeps_original_names_and_never_sends_the_local_taxon_id(self, match_col, *_):
        from api.agent_tools import MatchTaxonNames

        self._match(match_col)
        self.assertIn("verbatim_column `verbatimScientificName`",
                      MatchTaxonNames(agent_id=self.agent.id, table_id=self.table.id, verbatim_column="scientificName").run())
        result = MatchTaxonNames(agent_id=self.agent.id, table_id=self.table.id,
                                 verbatim_column="verbatimScientificName").run()

        self.assertIn("Copied 2 original names from scientificName into verbatimScientificName.", result)
        self.table.refresh_from_db()
        self.assertEqual(list(self.table.df["verbatimScientificName"]), ["Araneae", "Araneae", "Araneida (as written)"])
        for query in match_col.call_args.args[0]:
            self.assertNotIn("taxonID", query)

    def test_review_links_accepted_rows_in_taxon_concept_id_and_keeps_the_checklist(self, match_col, *_):
        from api import name_review, taxon_matching
        from api.agent_tools import MatchTaxonNames
        from api.models import TaxonNameMatch

        self._match(match_col)
        MatchTaxonNames(agent_id=self.agent.id, table_id=self.table.id, verbatim_column="verbatimScientificName").run()
        araneae = TaxonNameMatch.objects.get(dataset=self.dataset, verbatim_label="Araneae")
        taxon_matching.decide(araneae, TaxonNameMatch.Decision.ACCEPTED, usage_id="5W")
        with self.assertRaises(name_review.NameDecisionError):
            taxon_matching.decide(araneae, TaxonNameMatch.Decision.EMPTY)

        self.table.refresh_from_db()
        result = taxon_matching.apply_decisions(self.dataset, self.table, "verbatimScientificName")

        self.table.refresh_from_db()
        df = self.table.df.set_index("nameUsage_pk")
        self.assertEqual(df.loc["u1", "taxonConceptID"], "https://api.checklistbank.org/dataset/315557/taxon/5W")
        self.assertTrue(pd.isna(df.loc["u2", "taxonConceptID"]))  # the checklist's synonym gets no COL link
        self.assertEqual(list(df["taxonID"]), ["loc-1", "loc-2", "loc-3"])
        self.assertNotIn("kingdom", df.columns)  # COL fills none of the checklist's classification
        self.assertEqual((result["id_field"], result["synonym_rows_without_link"]), ("taxonConceptID", 1))
        self.assertIn("taxonConceptID", taxon_matching.describe_apply_result(result, self.table))
        from api.dwc_dp_specs import validate_dwc_dp_resources
        self.assertTrue(validate_dwc_dp_resources({NAME_USAGE: self.table.df})["valid"])

    def test_other_taxonomy_resources_are_not_reviewed(self, match_col, *_):
        from api.agent_tools import MatchTaxonNames
        from api.models import Table

        types = Table.objects.create(dataset=self.dataset, title="taxonomy-types-and-specimen",
                                     df=pd.DataFrame([{"nameUsage_fk": "u1", "scientificName": "Araneae"}]))
        self.assertIn("covers taxonomy-name-usage only",
                      MatchTaxonNames(agent_id=self.agent.id, table_id=types.id, verbatim_column="scientificName").run())
