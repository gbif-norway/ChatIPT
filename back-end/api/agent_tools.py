import sys
from io import StringIO
import calendar
import hashlib
from pydantic import Field, PositiveInt, BaseModel, EmailStr, PrivateAttr
import re
from functools import lru_cache
from html import unescape
import pandas as pd
import numpy as np
from api.helpers.openai_helpers import OpenAIBaseModel
from typing import Optional, List, Dict, Tuple, ClassVar, Literal
from api.helpers.publish import (
    DwcaPreflightError,
    DwcaExtensionLinkError,
    EmlExportError,
    clean_person_name,
    clean_text,
    normalize_orcid,
    inspect_dwca_archive,
    is_synthetic_orcid_email,
    normalize_temporal_scope,
    taxonomic_keywords_for_eml,
    upload_dwca,
    register_dataset_and_endpoint,
)
import datetime
import utm
from dateutil.parser import parse, ParserError
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from api.helpers import discord_bot
import json
import os
import uuid
import tempfile
import zipfile
from pathlib import Path
from minio import Minio
from xml.etree import ElementTree as ET
from requests.auth import HTTPBasicAuth
import requests
import yaml

from api import dna_projection
from api.dwc_specs import (
    CORE_SCHEMAS,
    EXTENSION_SCHEMAS,
    DarwinCoreCoreType,
    DarwinCoreExtensionType,
)
from api.dwc_dp_specs import (
    DWC_DP_SCHEMA_VERSION,
    RESERVED_TABLE_NAMES as DWC_DP_TABLE_NAMES,
    DwcDpArchiveValidationError,
    build_datapackage_descriptor,
    export_dwc_dp_package,
    get_table_spec,
    normalize_resource_name,
    validate_dwc_dp_resources,
)
from api.taxonomy_resources import (
    PACKAGE_TABLE_NAMES,
    TAXONOMY_TABLE_NAMES,
    TaxonomyProjectionError,
    package_table_spec,
    schema_digest as taxonomy_schema_digest,
    taxon_archive,
)
from api import taxonomy_resources


_ISO_YEAR_RE = re.compile(r"^\d{4}$")
_ISO_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_COMPACT_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_SPREADSHEET_MIDNIGHT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2}) 00:00:00(?:\.0+)?$"
)
_TEXT_MONTH_YEAR_RE = re.compile(
    r"^(?:[A-Za-z]{3,9}\s+\d{4}|\d{4}\s+[A-Za-z]{3,9})$"
)
_TEXT_FULL_DATE_RE = re.compile(
    r"^(?:\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|"
    r"[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})$"
)


def _normalize_event_date_token(value: str) -> tuple[Optional[str], Optional[datetime.date]]:
    text = value.strip()
    if not text:
        return None, None

    if _ISO_YEAR_RE.fullmatch(text):
        year = int(text)
        if year < 1:
            return None, None
        return text, datetime.date(year, 1, 1)

    year_month = _ISO_YEAR_MONTH_RE.fullmatch(text)
    if year_month:
        year, month = map(int, year_month.groups())
        if year < 1 or not 1 <= month <= 12:
            return None, None
        return text, datetime.date(year, month, 1)

    full_date = _ISO_DATE_RE.fullmatch(text)
    if full_date:
        try:
            parsed = datetime.date(*map(int, full_date.groups()))
        except ValueError:
            return None, None
        return parsed.isoformat(), parsed

    compact_date = _COMPACT_DATE_RE.fullmatch(text)
    if compact_date:
        try:
            parsed = datetime.date(*map(int, compact_date.groups()))
        except ValueError:
            return None, None
        return parsed.isoformat(), parsed

    spreadsheet_midnight = _SPREADSHEET_MIDNIGHT_RE.fullmatch(text)
    if spreadsheet_midnight:
        try:
            parsed = datetime.date(*map(int, spreadsheet_midnight.groups()))
        except ValueError:
            return None, None
        return parsed.isoformat(), parsed

    if "T" in text or re.search(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}", text):
        try:
            parsed_datetime = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None, None
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):
            # datetime validates the value but only retains microseconds and
            # pads missing clock components. Serialize the original ISO text
            # instead so normalization does not change its supplied precision.
            normalized = text[:10] + "T" + text[11:]
            normalized = normalized.replace(",", ".")
            if normalized.endswith("Z"):
                normalized = normalized[:-1] + "+00:00"
            return normalized, parsed_datetime.date()
        return parsed_datetime.isoformat(), parsed_datetime.date()

    if _TEXT_MONTH_YEAR_RE.fullmatch(text):
        try:
            parsed = parse(text, default=datetime.datetime(1900, 1, 1), fuzzy=False)
        except (ParserError, ValueError, OverflowError):
            return None, None
        normalized = f"{parsed.year:04d}-{parsed.month:02d}"
        return normalized, datetime.date(parsed.year, parsed.month, 1)

    if _TEXT_FULL_DATE_RE.fullmatch(text):
        try:
            parsed = parse(text, default=datetime.datetime(1900, 1, 1), fuzzy=False)
        except (ParserError, ValueError, OverflowError):
            return None, None
        return parsed.date().isoformat(), parsed.date()

    return None, None


def _normalize_event_date(value) -> tuple[Optional[str], Optional[datetime.date]]:
    if value is None:
        return None, None
    try:
        if pd.isna(value):
            return None, None
    except (TypeError, ValueError):
        pass

    if isinstance(value, pd.Timestamp):
        # to_pydatetime() discards nanoseconds. A timezone-bearing midnight is
        # an instant, rather than a bare spreadsheet date cell.
        if value.tzinfo is None and value.time() == datetime.time() and value.nanosecond == 0:
            return value.date().isoformat(), value.date()
        return value.isoformat(), value.date()
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None and value.time() == datetime.time():
            return value.date().isoformat(), value.date()
        return value.isoformat(), value.date()
    if isinstance(value, datetime.date):
        return value.isoformat(), value
    if not isinstance(value, str):
        return None, None

    normalized, comparison_date = _normalize_event_date_token(value)
    if normalized is not None:
        return normalized, comparison_date

    parts = value.strip().split("/")
    if len(parts) != 2:
        return None, None
    start, _ = _normalize_event_date_token(parts[0])
    end, end_date = _normalize_event_date_token(parts[1])
    if start is None or end is None:
        return None, None
    return f"{start}/{end}", end_date


def normalize_event_date(value) -> Optional[str]:
    """
    Normalize a DwC eventDate without inventing missing precision.

    Compact YYYYMMDD values and bare midnight timestamps produced by spreadsheet
    date cells become ISO dates. Callers should preserve the original text in
    verbatimEventDate whenever this return value differs from the source.
    """
    return _normalize_event_date(value)[0]


class EMLUser(BaseModel):
    """Representation of an individual associated with the dataset."""
    first_name: str
    last_name: str
    email: Optional[EmailStr] = Field(
        None,
        description="Omit when unknown. Never invent or derive one, e.g. from an ORCID iD.",
    )
    orcid: Optional[str] = None


class EMLContact(EMLUser):
    """A source contact or metadata provider."""


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_lookup_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _strip_examples(definition: str) -> str:
    marker = " Examples:"
    if marker in definition:
        return definition.split(marker, 1)[0].strip()
    return definition


def _clean_dwc_quick_reference_text(value: str) -> str:
    text = unescape(value or "")
    text = _HTML_TAG_RE.sub("", text)
    text = text.replace("Egs -", "Examples:")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


@lru_cache(maxsize=1)
def _load_dwc_quick_reference() -> Dict[str, Dict[str, str]]:
    quick_ref_path = Path(__file__).resolve().parent / "templates" / "dwc-quick-reference-guide.yaml"
    if not quick_ref_path.exists():
        raise FileNotFoundError(f"Darwin Core quick reference file not found at '{quick_ref_path}'.")

    with quick_ref_path.open("r", encoding="utf-8") as handle:
        raw_quick_reference = yaml.safe_load(handle) or {}

    if not isinstance(raw_quick_reference, dict):
        return {}

    cleaned_quick_reference: Dict[str, Dict[str, str]] = {}
    for section_name_raw, terms in raw_quick_reference.items():
        if not isinstance(terms, dict):
            continue
        section_name = str(section_name_raw).strip()
        if not section_name:
            continue

        cleaned_terms: Dict[str, str] = {}
        for term_name_raw, definition_raw in terms.items():
            term_name = str(term_name_raw).strip()
            if not term_name:
                continue
            cleaned_terms[term_name] = _clean_dwc_quick_reference_text(str(definition_raw or ""))

        if cleaned_terms:
            cleaned_quick_reference[section_name] = cleaned_terms

    return cleaned_quick_reference


def _find_matching_section(quick_reference: Dict[str, Dict[str, str]], section: str) -> Optional[str]:
    requested_key = _normalize_lookup_key(section)
    for section_name in quick_reference.keys():
        if _normalize_lookup_key(section_name) == requested_key:
            return section_name
    return None


class GetDarwinCoreInfo(OpenAIBaseModel):
    """
    Retrieve Darwin Core term definitions from the local quick-reference guide.

    Call without parameters to get a section overview.
    Optionally provide:
    - `section` to list terms in one section (e.g. Occurrence, Event, Taxon, MeasurementOrFact)
    - `terms` to find specific terms across all sections
    """

    section: Optional[str] = Field(
        default=None,
        description="Optional section name to list terms for (case-insensitive), e.g. 'Occurrence', 'Taxon', or 'MeasurementOrFact'."
    )
    terms: Optional[List[str]] = Field(
        default=None,
        description="Optional list of term names to look up across all sections, e.g. ['basisOfRecord', 'occurrenceID']."
    )
    include_examples: bool = Field(
        default=True,
        description="Whether to include examples in returned definitions."
    )
    max_terms: Optional[int] = Field(
        default=None,
        ge=1,
        le=200,
        description="Optional maximum number of terms to include when returning a section. If omitted, return all terms."
    )

    def _display_definition(self, definition: str) -> str:
        return definition if self.include_examples else _strip_examples(definition)

    def run(self):
        try:
            quick_reference = _load_dwc_quick_reference()
        except Exception as exc:
            return f"Unable to load Darwin Core quick reference: {exc}"

        if not quick_reference:
            return "Darwin Core quick reference is empty."

        section_names = list(quick_reference.keys())

        if not self.section and not self.terms:
            lines = [
                "Darwin Core quick reference sections:",
                *(f"- {section_name} ({len(quick_reference[section_name])} terms)" for section_name in section_names),
                "",
                "Call with `section` for terms in one section, or with `terms` for specific term lookups."
            ]
            return "\n".join(lines)

        if self.terms:
            normalized_terms_by_section: Dict[str, Dict[str, tuple[str, str]]] = {}
            for section_name, terms in quick_reference.items():
                normalized_terms_by_section[section_name] = {
                    _normalize_lookup_key(term_name): (term_name, definition)
                    for term_name, definition in terms.items()
                }

            found_lines = []
            missing_terms = []
            for requested_term in self.terms:
                lookup_key = _normalize_lookup_key(str(requested_term))
                if not lookup_key:
                    continue

                match = None
                for section_name, section_terms in normalized_terms_by_section.items():
                    if lookup_key in section_terms:
                        term_name, definition = section_terms[lookup_key]
                        match = (section_name, term_name, definition)
                        break

                if not match:
                    missing_terms.append(str(requested_term))
                    continue

                section_name, term_name, definition = match
                found_lines.append(f"- {term_name} ({section_name}): {self._display_definition(definition)}")

            if not found_lines:
                return "None of the requested terms were found in the Darwin Core quick reference."

            response_lines = ["Darwin Core term lookup results:", *found_lines]
            if missing_terms:
                response_lines.extend(["", f"Not found: {', '.join(missing_terms)}"])
            return "\n".join(response_lines)

        matched_section = _find_matching_section(quick_reference, self.section or "")
        if matched_section is None:
            return (
                f"Section '{self.section}' not recognised. "
                f"Available sections: {', '.join(section_names)}."
            )

        section_terms = quick_reference[matched_section]
        lines = [f"{matched_section} ({len(section_terms)} terms total):"]
        for index, (term_name, definition) in enumerate(section_terms.items()):
            if self.max_terms is not None and index >= self.max_terms:
                remaining = len(section_terms) - self.max_terms
                lines.append(f"... {remaining} more terms not shown. Increase `max_terms` to see more.")
                break
            lines.append(f"- {term_name}: {self._display_definition(definition)}")

        return "\n".join(lines)


def _extension_lookup_key(value: str) -> str:
    normalized = str(value or "").strip().casefold()
    if normalized.endswith(".xml"):
        normalized = normalized[:-4]
    normalized = re.sub(r"_\d{4}-\d{2}-\d{2}$", "", normalized)
    return re.sub(r"[^a-z0-9]+", "", normalized)


def _resolve_extension(value: str):
    """(extension_type, schema) for an extension key, title, or filename, or None."""
    requested = _extension_lookup_key(value)
    for extension_type, schema in EXTENSION_SCHEMAS.items():
        candidates = {
            _extension_lookup_key(extension_type.value),
            _extension_lookup_key(schema.key),
            _extension_lookup_key(schema.title),
            _extension_lookup_key(schema.local_filename),
        }
        if requested in candidates:
            return extension_type, schema
    return None


@lru_cache(maxsize=None)
def _extension_term_definitions(extension_value: str) -> Dict[str, tuple[str, str]]:
    """{casefolded term name: (name, description)} from a vendored extension XML."""
    match = _resolve_extension(extension_value)
    if match is None:
        return {}
    root = ET.parse(match[1].spec_path).getroot()
    definitions = {}
    for element in root:
        if element.tag.rsplit("}", 1)[-1] != "property":
            continue
        name = element.attrib.get("name", "")
        if name:
            definitions[name.casefold()] = (
                name,
                element.attrib.get("{http://purl.org/dc/terms/}description", "").strip(),
            )
    return definitions


class DwcTermReference:
    """Vendored Darwin Core and extension references for ``schema_ledger.DwcReference``."""

    def dwc_section(self, section):
        quick_reference = _load_dwc_quick_reference()
        section_name = _find_matching_section(quick_reference, section)
        if section_name is None:
            return None
        return section_name, list(quick_reference[section_name])

    def dwc_term(self, term):
        lookup_key = _normalize_lookup_key(str(term))
        if not lookup_key:
            return None
        for section_name, terms in _load_dwc_quick_reference().items():
            for term_name, definition in terms.items():
                if _normalize_lookup_key(term_name) == lookup_key:
                    return term_name, section_name, _strip_examples(definition)
        return None

    def extensions(self):
        return [extension_type.value for extension_type in EXTENSION_SCHEMAS]

    def extension(self, value):
        match = _resolve_extension(value)
        if match is None:
            return None
        extension_type, schema = match
        return extension_type.value, schema.title, tuple(schema.compatible_cores), tuple(schema.terms)

    def extension_term(self, key, term):
        try:
            return _extension_term_definitions(key).get(str(term).strip().casefold())
        except Exception:
            return None


class GetDwCExtensionInfo(OpenAIBaseModel):
    """
    Return the registered DwC-A extension catalogue with projection guidance.

    Call without parameters before choosing a DwC-A core or extensions. The catalogue includes
    core compatibility, subject, typical DwC-DP source resources, and use/avoid guidance.
    Supply `extension` to receive that extension's guidance and registered term index. Supply
    `terms` with the extension in the same call to also receive exact vendored definitions for
    the candidate terms, so one call per extension is enough.
    """

    extension: Optional[str] = Field(
        default=None,
        description=(
            "Optional extension key, title, or filename, e.g. 'occurrence', "
            "'humboldt_ecological_inventory', 'distribution', or a vendored XML filename."
        ),
    )
    terms: Optional[List[str]] = Field(
        default=None,
        description=(
            "Optional registered term names to inspect for the selected extension, e.g. "
            "['measurementTypeID', 'measurementValueID']."
        ),
    )

    @staticmethod
    def _guidance_lines(extension_type, schema) -> list[str]:
        compatible = ", ".join(schema.compatible_cores) or "not restricted in the local registry"
        sources = ", ".join(schema.typical_dwc_dp_resources) or "depends on source meaning"
        return [
            f"- {schema.title} (`{extension_type.value}`)",
            f"  Compatible cores: {compatible}",
            f"  Subject: {schema.subject or 'See the registered XML definition.'}",
            f"  Typical DwC-DP sources: {sources}",
            f"  Use when: {schema.use_when or 'Its registered terms exactly express meaningful facts not represented by the core.'}",
            f"  Avoid when: {schema.avoid_when or 'The core already expresses the facts, or rows cannot link unambiguously to the core.'}",
        ]

    def run(self):
        if not self.extension:
            lines = [
                "Darwin Core extension projection catalogue:",
                "Select every compatible extension needed to preserve meaningful source facts after choosing the focal core. Omit redundant or empty extensions. Core compatibility is enforced during export.",
            ]
            for extension_type, schema in EXTENSION_SCHEMAS.items():
                lines.extend(self._guidance_lines(extension_type, schema))
            lines.extend([
                "",
                "Call with `extension` to inspect the exact registered fields before building a projection table.",
            ])
            return "\n".join(lines)

        match = _resolve_extension(self.extension)
        if match is None:
            return (
                f"Extension '{self.extension}' not recognised. "
                "Available keys: "
                + ", ".join(sorted(extension_type.value for extension_type in EXTENSION_SCHEMAS))
                + "."
            )

        extension_type, schema = match
        try:
            root = ET.parse(schema.spec_path).getroot()
        except Exception as exc:
            return f"Extension schema '{schema.local_filename}' could not be loaded: {exc}"

        properties = [
            element
            for element in root
            if element.tag.rsplit("}", 1)[-1] == "property"
        ]
        lines = [
            "Projection guidance:",
            *self._guidance_lines(extension_type, schema),
            "",
        ]
        if not self.terms:
            lines.extend([
                f"Registered terms ({len(schema.terms)}):",
                ", ".join(schema.terms),
                "",
                "Call again with `extension` and `terms` to inspect exact registered definitions before mapping fields.",
            ])
            return "\n".join(lines)

        lines.extend([
            f"Registered terms ({len(schema.terms)}): " + ", ".join(schema.terms),
            "",
        ])
        requested = {str(term).strip().casefold() for term in self.terms if str(term).strip()}
        matched = [
            property_element
            for property_element in properties
            if property_element.attrib.get("name", "").casefold() in requested
        ]
        matched_names = {
            property_element.attrib.get("name", "").casefold()
            for property_element in matched
        }
        missing = sorted(requested - matched_names)
        lines.append("Registered term definitions:")
        for property_element in matched:
            compact = ET.Element(property_element.tag, property_element.attrib)
            lines.append(ET.tostring(compact, encoding="unicode", short_empty_elements=True))
        if missing:
            lines.append(f"Unknown terms for this extension: {', '.join(missing)}")
        return "\n".join(lines)


class GetDwcDpTableInfo(OpenAIBaseModel):
    """
    Retrieve Darwin Core Data Package table schema information from vendored DwC-DP schemas.

    Call without parameters to list reserved DwC-DP table names and ChatIPT taxonomy resources.
    Provide `table_name` to get the table's keys, relationships and its complete field list in compact form
    (name, type, required/unique, numeric bounds). Set include_fields=false for keys and relationships only.
    Pass `field_details` with specific field names to get their full definitions, guidance and examples.
    Looked-up schemas are kept in the DWC-DP SCHEMA LEDGER of the workflow state for the rest of the task,
    so repeat lookups are not re-run.
    """

    table_name: Optional[str] = Field(
        default=None,
        description=(
            "Reserved DwC-DP table name, e.g. occurrence, event, material, nucleotide-analysis, "
            "organism-interaction, or a ChatIPT taxonomy resource such as taxonomy-name-usage."
        ),
    )
    include_fields: bool = Field(default=True)
    field_details: Optional[List[str]] = Field(
        default=None,
        description="Field names whose full definition, guidance and examples you need. Leave empty otherwise.",
    )

    def run(self):
        from api.schema_ledger import render_field_details, render_table_manifest

        if not self.table_name:
            grouped = [
                "DwC-DP reserved table names:",
                ", ".join(sorted(DWC_DP_TABLE_NAMES)),
                "",
                "ChatIPT taxonomy resources (DwC-DP has no table for taxa or name usages; these carry "
                "Darwin Core Taxon and GBIF Taxon extension terms in the same package):",
                ", ".join(sorted(TAXONOMY_TABLE_NAMES)),
                "",
                "Call with `table_name` to get schema details. Use exact hyphenated names.",
            ]
            return "\n".join(grouped)

        table_name = normalize_resource_name(self.table_name)
        try:
            spec = package_table_spec(table_name)
        except KeyError as exc:
            return str(exc)

        if self.field_details:
            return render_field_details(spec, self.field_details)
        return render_table_manifest(
            spec,
            include_fields=self.include_fields,
            include_guidance=True,
        )


class ReconcileSourceCoverage(OpenAIBaseModel):
    """
    Deterministically reconcile the DwC-DP package against its sources in one call.

    Compares the distinct values of every populated column in the original uploads (and in any
    current working table that differs from them) with every field of every DwC-DP resource table,
    after trimming, case-folding and numeric/date-time normalisation. Reports row representation
    through a unique identifier column, populated source counts against destination counts, and
    groups columns as Mapped, Partial, Not found, found only in dataset metadata, or Blank-only.
    Use it once the package validates, as the evidence for the source coverage report; it is not
    re-run while no package table, source upload, or dataset metadata has changed.
    """

    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")

    def run(self):
        from api.models import Agent
        from api import source_coverage
        from api.schema_ledger import latest_tool_results

        agent = Agent.objects.get(id=self.agent_id)
        state = source_coverage_state(agent.dataset)
        previous_results = [
            result
            for result in latest_tool_results(agent._history_objs(), type(self).__name__)
            if result.startswith(source_coverage.REPORT_PREFIX)
        ]
        if previous_results and source_coverage.result_state(previous_results[-1]) == state:
            open_items = source_coverage.latest_open_items(previous_results[-1:]) or '(none)'
            return (
                "Not re-run: no package table, source upload, or dataset metadata has changed since "
                "your last ReconcileSourceCoverage in this task, "
                f"so the result would be identical. Open items from that check: {open_items}. "
                "Give each a disposition and save the coverage report with SetStructureNotes now."
            )
        return source_coverage_report(agent.dataset)


def source_coverage_state(dataset):
    from api.models import Table
    from api import source_coverage

    return source_coverage.coverage_state(
        (
            (table.id, table.title, table.updated_at.isoformat())
            for table in Table.objects.filter(dataset=dataset).order_by('created_at', 'id')
        ),
        (
            (user_file.id, user_file.filename, user_file.uploaded_at.isoformat(), user_file.source_manifest)
            for user_file in dataset.user_files.all()
        ),
        {
            'title': dataset.title,
            'description': dataset.description,
            'eml': dataset.eml,
        },
    )


def source_coverage_report(dataset):
    """Reconcile every populated source column against the DwC-DP resource tables."""
    from api.models import Table, UserFile
    from api import source_coverage

    tables = list(Table.objects.filter(dataset=dataset).order_by('created_at', 'id'))
    user_files = list(dataset.user_files.all())
    state = source_coverage_state(dataset)

    destinations = {}
    for table in tables:
        resource_name = normalize_resource_name(table.title)
        if resource_name in PACKAGE_TABLE_NAMES and table.df is not None:
            destinations[resource_name] = table.df
    if not destinations:
        return (
            "No DwC-DP resource tables exist yet, so there is nothing to reconcile. "
            "Write the package first."
        )

    sources = []
    working_source_labels = set()
    problems = []
    upload_fingerprints = set()
    for user_file in user_files:
        if user_file.file_type != UserFile.FileType.TABULAR:
            continue
        for manifest_table in (user_file.source_manifest or {}).get('tables', []):
            if manifest_table.get('content_fingerprint'):
                upload_fingerprints.add(manifest_table['content_fingerprint'])
        try:
            _, dataframes = user_file.extract_data()
        except Exception as exc:
            problems.append(f"Could not reparse upload {user_file.filename}: {exc}")
            continue
        for sheet_name, df in dataframes.items():
            if df is None or getattr(df, 'empty', True):
                continue
            label = f"upload {user_file.filename}"
            if len(dataframes) > 1:
                label += f" / {sheet_name}"
            sources.append((label, Table.make_columns_unique(df.copy())))

    for table in tables:
        if normalize_resource_name(table.title) in PACKAGE_TABLE_NAMES or table.df is None:
            continue
        if Table.calculate_content_fingerprint(table.df) in upload_fingerprints:
            continue  # identical to an upload that is already checked
        label = f"working table {table.id} `{table.title}`"
        working_source_labels.add(label)
        sources.append((label, table.df))

    if not sources:
        return "No source uploads or working tables were found to reconcile. " + " ".join(problems)

    metadata_text = " ".join([
        dataset.title or "",
        dataset.description or "",
        json.dumps(dataset.eml, ensure_ascii=False, default=str)
        if isinstance(dataset.eml, (dict, list)) else str(dataset.eml or ""),
    ])
    results = source_coverage.reconcile(
        sources, destinations, metadata_text, working_source_labels=working_source_labels,
    )
    report = source_coverage.render_report(results, destinations, state=state)
    if problems:
        report += "\n" + "\n".join(problems)
    return report



class SetWorkingPlan(OpenAIBaseModel):
    """
    Record or replace your working plan for this task: the chosen resource graph, key decisions,
    package writes completed, and writes remaining. The latest plan is shown in the current
    workflow state on every turn, so it survives when older tool calls are omitted from context.
    Keep it concise and update it after each package write.
    """

    plan: str = Field(..., description="The complete current plan. Replaces any earlier plan.")

    def run(self):
        from api.schema_ledger import MAX_PLAN_CHARS

        plan = (self.plan or "").strip()
        if not plan:
            return "ERROR CALLING FUNCTION: the plan is empty."
        if len(plan) > MAX_PLAN_CHARS:
            return (
                f"Working plan saved, but only its first {MAX_PLAN_CHARS} characters are shown in the "
                "workflow state. Shorten it next time."
            )
        return "Working plan saved. It is shown in the current workflow state on every turn."


class DwcDpResourceTable(BaseModel):
    table_id: PositiveInt = Field(..., description="ChatIPT Table ID.")
    resource_name: str = Field(
        ...,
        description="Reserved DwC-DP table name, e.g. occurrence, event, material, or a ChatIPT taxonomy resource.",
    )


def _dwc_dp_resource_selection(dataset, resource_tables: Optional[List[DwcDpResourceTable]]):
    """Resolve which DwC-DP resource name maps to which Table, without touching any
    DataFrame. Shared by resource-building and fingerprinting so both stay in sync:
    the fingerprint must fail closed (return None) on exactly the same mapping errors
    that resource-building would raise, or a stale/invalid mapping could be trusted."""
    tables_by_id = {table.id: table for table in dataset.table_set.all()}
    selection = []  # list of (resource_name, table) pairs, in mapping order
    errors = []

    def add(resource_name, table):
        if any(name == resource_name for name, _ in selection):
            existing_id = next(t.id for name, t in selection if name == resource_name)
            errors.append(
                f"DwC-DP resource '{resource_name}' is mapped more than once "
                f"(table ids {existing_id} and {table.id})."
            )
            return
        selection.append((resource_name, table))

    if resource_tables:
        for item in resource_tables:
            table = tables_by_id.get(int(item.table_id))
            if not table:
                errors.append(f"Table id {item.table_id} does not belong to this dataset.")
                continue
            add(normalize_resource_name(item.resource_name), table)
    else:
        for table in tables_by_id.values():
            resource_name = normalize_resource_name(table.title)
            if resource_name in PACKAGE_TABLE_NAMES:
                add(resource_name, table)

    return selection, errors


def _dwc_dp_resources_from_mapping(dataset, resource_tables: Optional[List[DwcDpResourceTable]]):
    selection, errors = _dwc_dp_resource_selection(dataset, resource_tables)
    resources = {resource_name: table.df.copy() for resource_name, table in selection}
    return resources, errors


# Bump this whenever validate_dwc_dp_resources, export_dwc_dp_package, or the
# resource-mapping/normalisation logic they depend on changes in a way that could
# change a previously "valid" or "exported" result. It's folded into every
# fingerprint below, so bumping it invalidates every cached validate/export result
# across every dataset on the next deploy -- even ones whose tables never changed.
# Without this, a validator bug fix or schema tightening would silently leave old
# "valid" results trusted forever.
_FINGERPRINT_CACHE_VERSION = 4


def _dwc_dp_resource_fingerprint(dataset, resource_tables: Optional[List[DwcDpResourceTable]]) -> Optional[str]:
    """
    Cheap signature of exactly which tables are mapped to which DwC-DP resources and
    their current content -- built from Table metadata only (id, row_count, columns,
    updated_at), never from the DataFrame itself, so computing it costs nothing like a
    real validation does. Also bakes in the DwC-DP standard's own schema version and
    _FINGERPRINT_CACHE_VERSION, so a spec update or a change to our validation logic
    invalidates every cached result rather than leaving stale "valid" answers trusted.

    Two calls returning the same fingerprint mean the resource mapping, every mapped
    table's content, and the validation logic itself are all unchanged (Table.save()
    always refreshes row_count, columns, and updated_at when its data changes), so a
    cached "valid" result from the last fingerprint match is still correct. Returns
    None when the mapping itself is invalid; callers must not use a fingerprint
    short-circuit in that case and should fall through to a full validation so the
    real error surfaces.
    """
    selection, errors = _dwc_dp_resource_selection(dataset, resource_tables)
    if errors:
        return None
    parts = [
        f"schema_version:{DWC_DP_SCHEMA_VERSION}",
        f"taxonomy_schema:{taxonomy_schema_digest()}",
        f"cache_version:{_FINGERPRINT_CACHE_VERSION}",
        *(
            f"{resource_name}:{table.id}:{table.row_count}:{table.updated_at.isoformat()}:{','.join(table.columns or [])}"
            for resource_name, table in sorted(selection, key=lambda pair: pair[0])
        ),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def dwc_dp_export_is_current(dataset) -> bool:
    """True when the exported DwC-DP was built from the current resource tables."""
    cached = dataset.dwc_dp_validation or {}
    if not (dataset.dwc_dp_url and cached.get("valid") is True and cached.get("export_fingerprint")):
        return False
    fingerprint = _dwc_dp_resource_fingerprint(dataset, None)
    return fingerprint is not None and cached.get("resource_fingerprint") == fingerprint


def _dwc_dp_export_fingerprint(
    dataset,
    resource_tables: Optional[List[DwcDpResourceTable]],
    dataset_id_param: Optional[str],
    version_param: Optional[str],
) -> Optional[str]:
    """
    Fingerprint for ExportDwcDp, which also bakes in title/description/EML, the
    publishing user's identity, and any attached tree files -- everything besides
    the resource tables that ends up in the exported package. Metadata-only (no
    file reads), same fail-closed behaviour as _dwc_dp_resource_fingerprint.
    """
    resource_fingerprint = _dwc_dp_resource_fingerprint(dataset, resource_tables)
    if resource_fingerprint is None:
        return None

    from api.models import UserFile

    # export_dwc_dp_package embeds the dataset's user directly into EML as the
    # creator and metadataProvider (see publish.py's set_person calls), not just
    # dataset.eml -- so a profile edit (name, email, ORCID) must invalidate a
    # cached export even when nothing about the dataset itself changed, or the
    # archive would keep shipping stale contact information indefinitely.
    user = dataset.user
    publisher_identity = "|".join([
        (getattr(user, "email", None) or "") if user else "",
        (getattr(user, "first_name", None) or "") if user else "",
        (getattr(user, "last_name", None) or "") if user else "",
        (getattr(user, "orcid_id", None) or "") if user else "",
    ])

    tree_identity = ",".join(
        f"{user_file.filename}:{user_file.uploaded_at.isoformat()}"
        for user_file in dataset.user_files.order_by("id")
        if Path(user_file.filename).suffix.lower() in UserFile.TREE_EXTENSIONS
    )
    parts = [
        resource_fingerprint,
        dataset.title or "",
        dataset.description or "",
        json.dumps(dataset.eml or {}, sort_keys=True, ensure_ascii=False),
        dataset_id_param or "",
        version_param or "",
        tree_identity,
        publisher_identity,
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _validate_dwc_dp_for_dataset(dataset, resources):
    return validate_dwc_dp_resources(resources)


def current_dwc_dp_validation(dataset):
    """Validation of the current resource tables, reusing a cached result when unchanged."""
    fingerprint = _dwc_dp_resource_fingerprint(dataset, None)
    cached = dataset.dwc_dp_validation or {}
    if (
        fingerprint is not None
        and cached.get("valid") is True
        and cached.get("resource_fingerprint") == fingerprint
    ):
        return cached
    resources, mapping_errors = _dwc_dp_resources_from_mapping(dataset, None)
    if mapping_errors:
        return {"valid": False, "errors": mapping_errors, "warnings": [], "mapping_errors": mapping_errors}
    validation = _validate_dwc_dp_for_dataset(dataset, resources)
    validation["resource_fingerprint"] = fingerprint
    dataset.dwc_dp_validation = validation
    dataset.save(update_fields=["dwc_dp_validation"])
    return validation


def _remove_empty_dwc_dp_resources(dataset) -> list[str]:
    """Remove package tables that contain no records."""
    removed = []
    for table in dataset.table_set.filter(title__in=PACKAGE_TABLE_NAMES).order_by("id"):
        if table.df.empty:
            removed.append(table.title)
            table.delete()
    return removed


def _remove_final_staging_tables(dataset) -> list[str]:
    """Remove non-package source and working tables after final validation."""
    staging_tables = list(dataset.table_set.exclude(title__in=PACKAGE_TABLE_NAMES))
    removed = [table.title for table in staging_tables]
    for table in staging_tables:
        table._preserve_dwca_artifacts_on_delete = True
        table.delete()
    return removed


def _tree_additional_files(dataset) -> list[tuple[str, bytes]]:
    from api.models import UserFile

    additional_files = []
    for user_file in dataset.user_files.all():
        if Path(user_file.filename).suffix.lower() not in UserFile.TREE_EXTENSIONS:
            continue
        try:
            user_file.file.open("rb")
            additional_files.append((user_file.filename, user_file.file.read()))
        finally:
            user_file.file.close()
    return additional_files


class ValidateDwcDp(OpenAIBaseModel):
    """
    Validate selected ChatIPT tables as Darwin Core Data Package resources.
    If `resource_tables` is omitted, tables titled with reserved DwC-DP names or ChatIPT taxonomy
    resource names are used.
    """

    agent_id: PositiveInt = Field(...)
    resource_tables: Optional[List[DwcDpResourceTable]] = Field(default=None)

    def run(self):
        from api.models import Agent

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset

            fingerprint = _dwc_dp_resource_fingerprint(dataset, self.resource_tables)
            cached = dataset.dwc_dp_validation or {}
            if (
                fingerprint is not None
                and cached.get("valid") is True
                and cached.get("resource_fingerprint") == fingerprint
            ):
                # Every mapped table's content is byte-for-byte what it was the last
                # time this exact mapping validated cleanly -- re-running the same
                # validation would produce the same answer, so don't pay for it again.
                return json.dumps(
                    {
                        "valid": True,
                        "unchanged_since_last_validation": True,
                        "message": (
                            "No mapped table has changed since the last successful "
                            "DwC-DP validation, so it was not re-run."
                        ),
                        "warnings": cached.get("warnings", []),
                        "errors": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )

            resources, mapping_errors = _dwc_dp_resources_from_mapping(dataset, self.resource_tables)
            validation = _validate_dwc_dp_for_dataset(dataset, resources)
            if mapping_errors:
                validation["valid"] = False
                validation["errors"] = mapping_errors + validation["errors"]
            validation["resource_fingerprint"] = fingerprint
            dataset.dwc_dp_validation = validation
            dataset.save(update_fields=["dwc_dp_validation"])
            return json.dumps(validation, ensure_ascii=False, indent=2)
        except Exception as exc:
            return repr(exc)[:2000]


class ExportDwcDp(OpenAIBaseModel):
    """
    Validate, package, and upload a Darwin Core Data Package.
    If `resource_tables` is omitted, tables titled with reserved DwC-DP names or ChatIPT taxonomy
    resource names are used. A package holding only taxonomy resources is exported as a taxonomy
    data package (generic Data Package profile).
    """

    agent_id: PositiveInt = Field(...)
    resource_tables: Optional[List[DwcDpResourceTable]] = Field(default=None)
    dataset_id: Optional[str] = Field(default=None, description="Optional dataset identifier, preferably a DOI.")
    version: Optional[str] = Field(default=None, description="Optional dataset version string.")

    def run(self):
        from api.models import Agent

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset

            export_fingerprint = _dwc_dp_export_fingerprint(
                dataset, self.resource_tables, self.dataset_id, self.version
            )
            cached = dataset.dwc_dp_validation or {}
            if (
                export_fingerprint is not None
                and dataset.dwc_dp_url
                and cached.get("valid") is True
                and cached.get("export_fingerprint") == export_fingerprint
            ):
                # Same tables, same mapping, same title/description/EML/version as the
                # last successful export -- the package on disk is still correct, so
                # skip re-validating, re-packaging, and re-uploading it.
                warning_text = ""
                if cached.get("warnings"):
                    warning_text = "\nReview warnings:\n- " + "\n- ".join(cached["warnings"])
                return (
                    "Nothing has changed since the last successful export (same "
                    "tables, mapping, and metadata), so it was not re-exported. The "
                    f"existing package is still authoritative: {dataset.dwc_dp_url}{warning_text}"
                )

            _remove_empty_dwc_dp_resources(dataset)
            resources, mapping_errors = _dwc_dp_resources_from_mapping(dataset, self.resource_tables)
            if mapping_errors:
                return "Error: " + "; ".join(mapping_errors)
            validation = _validate_dwc_dp_for_dataset(dataset, resources)
            validation["resource_fingerprint"] = _dwc_dp_resource_fingerprint(dataset, self.resource_tables)
            dataset.dwc_dp_validation = validation
            if not validation["valid"]:
                dataset.save(update_fields=["dwc_dp_validation"])
                return "DwC-DP validation failed; package was not exported:\n" + json.dumps(validation, ensure_ascii=False, indent=2)

            url = export_dwc_dp_package(
                resources,
                dataset.title or "",
                dataset.description or "",
                user=dataset.user,
                eml_extra=dataset.eml,
                dataset_id=self.dataset_id,
                version=self.version,
                additional_files=_tree_additional_files(dataset),
            )
            dataset.dwc_dp_url = url
            validation["export_fingerprint"] = export_fingerprint
            dataset.dwc_dp_validation = validation
            dataset.save(update_fields=["dwc_dp_url", "dwc_dp_validation"])
            warning_text = ""
            if validation["warnings"]:
                warning_text = "\nReview warnings:\n- " + "\n- ".join(validation["warnings"])
            return f"DwC-DP successfully created and uploaded: {url}{warning_text}"
        except EmlExportError as exc:
            return f"Error: {exc}"
        except DwcDpArchiveValidationError as exc:
            # The pre-export validation passed but the serialized package did not;
            # the agent can often fix the data, and we want to know about the gap.
            discord_bot.send_discord_message(
                f"⚠️ ExportDwcDp archive validation failed:\nAgent ID: {self.agent_id}\n{str(exc)[:1500]}"
            )
            return f"DwC-DP package was not exported. {exc}"
        except Exception as exc:
            import traceback
            discord_bot.send_discord_message(
                f"🚨 ExportDwcDp Tool Error:\nAgent ID: {self.agent_id}\nError: {exc}\n\n{traceback.format_exc()}"
            )
            return repr(exc)[:2000]


class PreviewDwcDpDescriptor(OpenAIBaseModel):
    """
    Build and return the datapackage.json descriptor for selected DwC-DP resources without uploading.
    Useful for final review before ExportDwcDp.
    """

    agent_id: PositiveInt = Field(...)
    resource_tables: Optional[List[DwcDpResourceTable]] = Field(default=None)
    resource_name: Optional[str] = Field(
        default=None,
        description="Optional exact resource name to inspect on its own in the compact preview.",
    )

    def run(self):
        from api.models import Agent

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            resources, mapping_errors = _dwc_dp_resources_from_mapping(dataset, self.resource_tables)
            if mapping_errors:
                return "Error: " + "; ".join(mapping_errors)
            validation = _validate_dwc_dp_for_dataset(dataset, resources)
            if not validation["valid"]:
                return "DwC-DP validation failed; descriptor preview is not reliable:\n" + json.dumps(validation, ensure_ascii=False, indent=2)
            descriptor = build_datapackage_descriptor(
                resources,
                title=dataset.title or "",
                description=dataset.description or "",
            )
            descriptor_resources = descriptor.get("resources", [])
            if self.resource_name:
                descriptor_resources = [
                    resource
                    for resource in descriptor_resources
                    if resource.get("name") == self.resource_name
                ]
                if not descriptor_resources:
                    available = [resource.get("name") for resource in descriptor.get("resources", [])]
                    return json.dumps(
                        {
                            "valid": False,
                            "error": f"Resource {self.resource_name!r} is not in this package.",
                            "available_resources": available,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )

            compact_resources = []
            for resource in descriptor_resources:
                schema = resource.get("schema", {})
                fields = schema.get("fields", [])
                resource_name = resource.get("name")
                compact_resources.append(
                    {
                        "name": resource_name,
                        "path": resource.get("path"),
                        "row_count": int(len(resources[resource_name])),
                        "field_count": len(fields),
                        "fields": [field.get("name") for field in fields],
                        "primaryKey": schema.get("primaryKey"),
                        "foreignKeys": schema.get("foreignKeys", []),
                    }
                )
            preview = {
                "valid": True,
                "profile": descriptor.get("profile"),
                "dwcDpSchema": descriptor.get("dwcDpSchema"),
                "title": descriptor.get("title", "")[:500],
                "description": descriptor.get("description", "")[:2000],
                "description_truncated": len(descriptor.get("description", "")) > 2000,
                "resource_count": len(descriptor.get("resources", [])),
                "resources": compact_resources,
                "warnings": validation["warnings"],
            }
            return json.dumps(preview, ensure_ascii=False, indent=2)
        except Exception as exc:
            return repr(exc)[:2000]


class Python(OpenAIBaseModel):
    """
    Run python code using `exec(code, globals={'Dataset': Dataset, 'Table': Table, 'pd': pd, 'np': np, 'uuid': uuid, 'datetime': datetime, 're': re, 'utm': utm, 'replace_table': replace_table, 'create_or_replace': create_or_replace, 'delete_tables': delete_tables, 'normalize_event_date': normalize_event_date}, {})`.
    You have access to a Django ORM with models `Table` and `Dataset` in scope. Do NOT import them, just start using them immediately, e.g. DO code="t = Table.objects.get(id=1); print(t.iloc[0])" NOT code="from Table import Table; t = Table.objects.get(id=1); print(t.iloc[0])"

    CRITICAL RULES FOR TABLE MANAGEMENT:
    - Prefer updating an existing Table in-place rather than creating a new one. Example:
      `t = Table.objects.get(id=old_id); t.df = new_df; t.title = 'occurrence_dwca'; t.save()`
    - If you DO create a replacement table, you MUST delete the superseded one(s) before finishing, e.g. `old.delete()`.
    - Helper functions are provided to make this safe and easy:
        • `replace_table(old_table_id, new_df, new_title=None, description=None) -> int` updates in place and returns the table id.
        • `create_or_replace(dataset_id, title, new_df, description=None) -> int` updates the latest table with the same title if it exists, else creates one; returns the table id.
        • `delete_tables(dataset_id, exclude_ids=None) -> list[int]` deletes all tables for the dataset except those in `exclude_ids` and returns deleted ids.
        • `normalize_event_date(value) -> str | None` normalizes complete or partial dates without inventing missing precision.

    Preloaded for you:
    - `dataset`: this dataset's Dataset object.
    - `sources`: the original uploads, `sources[filename][sheet_name] -> DataFrame`, freshly loaded
      on first access. `list(sources)` shows the filenames without loading anything.
      `sources.cell_comments(filename)` returns that workbook's cell comments by sheet.

    Other notes:
    - Use print() for output – stdout is captured and truncated to 3000 chars.
    - Variables you assign (DataFrames, dicts, lists, ...) persist into your later Python calls in
      this task stage, so load and prepare once, then reuse. Functions are not kept; redefine
      them when needed. A persisted DataFrame is a snapshot: reload a Table after changing it.
    - ALL YOUR CODE IS PREFIXED AUTOMATICALLY WITH: 
        ```
        import pandas as pd
        import numpy as np
        import uuid
        import re
        import utm
        from utils import replace_table, create_or_replace, delete_tables
        from Dataset import Dataset
        from Table import Table
        import datetime
        ```
        So this SHOULD NOT BE INCLUDED. Just begin using (without importing) pd, np, uuid, re, utm, replace_table, create_or_replace, delete_tables, normalize_event_date, Table, Dataset and datetime as necessary. `datetime` is the module: write `datetime.datetime(1949, 5, 1)` or `datetime.date(1949, 5, 1)`.
    """
    code: str = Field(..., description="String containing valid python code to be executed in `exec()`")
    _agent_id: Optional[int] = PrivateAttr(None)

    def bind_agent(self, agent_id):
        self._agent_id = agent_id
        return self

    def run(self):
        from api import python_sessions

        code = re.sub(r"^(\s|`)*(?i:python)?\s*", "", self.code)
        code = re.sub(r"(\s|`)*$", "", code)
        old_stdout = sys.stdout
        new_stdout = StringIO()
        sys.stdout = new_stdout
        result = ''
        note = ''
        try:
            from api.models import Dataset, Table

            # Helper utilities for safe table replacement/deletion
            def replace_table(old_table_id, new_df, new_title=None, description=None):
                table = Table.objects.get(id=old_table_id)
                table.df = new_df
                if new_title is not None:
                    table.title = new_title
                if description is not None:
                    table.description = description
                table.save()
                print(f"Replaced table {old_table_id} in-place")
                return table.id

            def create_or_replace(dataset_id, title, new_df, description=None):
                existing = Table.objects.filter(dataset_id=dataset_id, title=title).order_by('-updated_at', '-id').first()
                if existing is None:
                    t = Table(dataset_id=dataset_id, title=title, df=new_df, description=description or '')
                    t.save()
                    print(f"Created table {t.id} with title '{title}'")
                    return t.id
                existing.df = new_df
                if description is not None:
                    existing.description = description
                existing.save()
                print(f"Updated existing table {existing.id} with title '{title}'")
                return existing.id

            def delete_tables(dataset_id, exclude_ids=None):
                exclude_ids = exclude_ids or []
                qs = Table.objects.filter(dataset_id=dataset_id).exclude(id__in=exclude_ids)
                deleted_ids = list(qs.values_list('id', flat=True))
                qs.delete()
                if deleted_ids:
                    print(f"Deleted tables {deleted_ids}")
                return deleted_ids

            context_globals = {
                'Dataset': Dataset,
                'Table': Table,
                'pd': pd,
                'np': np,
                'uuid': uuid,
                'datetime': datetime,
                're': re,
                'utm': utm,
                'replace_table': replace_table,
                'create_or_replace': create_or_replace,
                'delete_tables': delete_tables,
                'normalize_event_date': normalize_event_date,
            }
            if self._agent_id:
                from api.models import Agent

                dataset = Agent.objects.select_related('dataset').get(id=self._agent_id).dataset
                context_globals['dataset'] = dataset
                context_globals['sources'] = python_sessions.SourceFiles(dataset)
                combined_context = {**python_sessions.load(self._agent_id), **context_globals}
            else:
                combined_context = context_globals.copy()
            try:
                exec(code, combined_context, combined_context)  # See https://github.com/python/cpython/issues/86084
                result = new_stdout.getvalue() or "Executed successfully without errors."
            except Exception as e:
                result = new_stdout.getvalue() + repr(e)
            if self._agent_id:
                reserved = set(context_globals) | {'__builtins__'}
                skipped = python_sessions.save(self._agent_id, combined_context, reserved)
                if skipped:
                    note = f"\n[Not kept for later calls: {', '.join(sorted(skipped))}]"
        except Exception as e:
            result = repr(e)
        finally:
            sys.stdout = old_stdout
        return str(result)[:3000] + note


class NewTableInput(BaseModel):
    title: str = Field(..., description="Human-readable title for the table.")
    csv: str = Field(..., description="CSV content including a header row.")
    description: Optional[str] = Field(None, description="Optional description for this table.")
    source_user_file_id: Optional[PositiveInt] = Field(
        None,
        description="Optional source PDF user_file id used for provenance notes.",
    )
    provenance_note: Optional[str] = Field(
        None,
        description="Optional additional provenance context.",
    )


class CreateNewTables(OpenAIBaseModel):
    """
    Create one or more dataset Tables from CSV strings in one call.
    This is intended for deterministic parser-to-table ingestion.
    """

    agent_id: PositiveInt = Field(...)
    tables: List[NewTableInput] = Field(
        ...,
        description="List of table payloads to create.",
    )

    def run(self):
        from api.models import Agent, Table, UserFile

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
        except Agent.DoesNotExist:
            return f"Error: Agent with id {self.agent_id} does not exist."

        created = []
        warnings = []

        for index, table_input in enumerate(self.tables):
            title = (table_input.title or "").strip()
            if not title:
                warnings.append(f"tables[{index}] skipped: title is required.")
                continue

            csv_payload = (table_input.csv or "").strip()
            if not csv_payload:
                warnings.append(f"tables[{index}] skipped: csv content is empty.")
                continue

            try:
                df = pd.read_csv(StringIO(csv_payload), dtype='str', keep_default_na=False)
            except Exception as exc:
                warnings.append(f"tables[{index}] skipped: failed to parse CSV ({exc}).")
                continue

            if df.empty:
                warnings.append(f"tables[{index}] skipped: parsed CSV has no rows.")
                continue

            for col in df.columns:
                df[col] = df[col].astype(str)

            provenance_bits = []
            if table_input.provenance_note:
                provenance_bits.append(str(table_input.provenance_note).strip())

            if table_input.source_user_file_id is not None:
                source_file = UserFile.objects.filter(
                    id=table_input.source_user_file_id,
                    dataset_id=dataset.id,
                ).first()
                if source_file:
                    provenance_bits.append(f"source_user_file_id={source_file.id} ({source_file.filename})")
                else:
                    warnings.append(
                        f"tables[{index}] source_user_file_id={table_input.source_user_file_id} "
                        "does not belong to this dataset and was ignored."
                    )

            description = (table_input.description or "").strip()
            if provenance_bits:
                provenance_text = " | ".join([bit for bit in provenance_bits if bit])
                description = f"{description} | {provenance_text}".strip(" |")

            table = Table.objects.create(
                dataset=dataset,
                title=title[:200],
                df=df,
                description=description[:1900],
            )
            created.append(
                {
                    "table_id": table.id,
                    "title": table.title,
                    "row_count": int(df.shape[0]),
                    "column_count": int(df.shape[1]),
                }
            )

        result = {
            "table_ids": [item["table_id"] for item in created],
            "tables": created,
            "warnings": warnings,
        }
        return json.dumps(result)


class RollBack(OpenAIBaseModel):
    """
    Destructively reset every current table from the original uploaded files.
    Use only to restart the workflow after data loss, not to inspect or audit source data.
    Source files can be read non-destructively with UserFile.extract_data().
    Returns: 
     - the IDs of the new, reloaded Tables (note the old Tables will be deleted)
     - a list of all Python code snippets which have been run on the old deleted Tables up till now, and the results given after running them. NOTE: code may not always have executed fully due to errors, so check the results as well. 
    """
    agent_id: PositiveInt = Field(...)

    def run(self):
        from api.models import Agent, Message
        agent = Agent.objects.get(id=self.agent_id)
        agent.dataset.table_set.all().delete()
        tables = agent.dataset.rebuild_tables_from_user_files()

        # Get all code run 
        code_snippets = []
        agents = Agent.objects.filter(dataset_id=agent.dataset.id)
        function_messages = Message.objects.filter(
            agent__in=agents,
            openai_obj__tool_calls__contains=[{'function': {'name': 'Python'}}]
        )
        for msg in function_messages:
            if msg:
                for tool_call in msg.openai_obj['tool_calls']:
                    if tool_call['function']['name'] == 'Python':
                        result = Message.objects.filter(agent__in=agents, openai_obj__tool_call_id=tool_call['id']).first()
                        snippet = {
                            'code_run': tool_call['function']['arguments'],
                            'results': result.openai_obj['content']
                        }
                        code_snippets.append(snippet)
        
        discord_bot.send_discord_message(f"Dataset tables rolled back for Dataset id {agent.dataset.id}.")
        return json.dumps({'new_table_ids': [t.id for t in tables], 'code_snippets': code_snippets})

class EMLGeographicBounds(BaseModel):
    west: float = Field(..., ge=-180, le=180)
    east: float = Field(..., ge=-180, le=180)
    north: float = Field(..., ge=-90, le=90)
    south: float = Field(..., ge=-90, le=90)


class SetEML(OpenAIBaseModel):
    """Sets the EML (Metdata) for a Dataset via an Agent, returns a success or error message. Note that SetBasicMetadata should be used to set the dataset Title and Description.

    Omit a field or pass null to keep its saved value. Pass an empty string to clear temporal_scope, geographic_scope, taxonomic_scope, methodology, or project_title; a cleared scope is not re-inferred from the tables.

    Creators default to the account holder's profile. If the account holder did not create the data and the source's creators are unknown, pass creators_unknown=true and no users: the EML then names an unknown creator and uses the account holder as metadataProvider and contact by default. Set contacts and metadata_providers to use source people in those roles without changing the account. Passing users or creators_unknown=false clears it."""
    agent_id: PositiveInt = Field(...)
    license: Optional[Literal["CC0 1.0", "CC BY 4.0", "CC BY-NC 4.0"]] = Field(
        None,
        description=(
            "Optional GBIF dataset license. Choose CC0 1.0, CC BY 4.0, or "
            "CC BY-NC 4.0. Omit or pass null to keep the saved license, or use "
            "CC BY 4.0 when none is saved. Only a supported value changes it."
        ),
    )
    temporal_scope: Optional[str] = Field(
        None,
        description=(
            "Optional temporal coverage as calendar dates, e.g. 2018-06-02/2018-06-30, "
            "2018-06, 1990/2020, or 2018. Descriptive prose belongs in methodology. "
            "Pass an empty string to clear it."
        ),
    )
    geographic_scope: Optional[str] = Field(
        None,
        description=(
            "Optional geographic coverage, e.g. 'Adventdalen, Svalbard'. Without "
            "geographic_bounds or latitude/longitude ranges in the text, it is exported "
            "as text in EML additionalInfo. Pass an empty string to clear it and its bounds."
        ),
    )
    geographic_bounds: Optional[EMLGeographicBounds] = Field(
        None,
        description=(
            "Optional west, east, north, and south decimal-degree bounding box, exported "
            "with geographic_scope as geographicCoverage. Inferred from decimalLatitude and "
            "decimalLongitude when none are saved. Supply all four only from source "
            "coordinates or user-supplied values; never estimate them."
        ),
    )
    taxonomic_scope: Optional[str] = Field(
        None,
        description=(
            "Optional taxonomic coverage naming scientific taxa, e.g. 'Mites (Acari)'. "
            "Scope that names none is exported as text in EML additionalInfo. Pass an "
            "empty string to clear it."
        ),
    )
    methodology: Optional[str] = Field(
        None,
        description=(
            "Optional description of the sampling / data collection methodology. "
            "Pass an empty string to clear it."
        ),
    )
    manuscript_doi: Optional[str] = Field(None, description="Optional manuscript DOI (without or with DOI URL).")
    manuscript_title: Optional[str] = Field(None, description="Optional manuscript title.")
    journal: Optional[str] = Field(None, description="Optional manuscript journal name.")
    publication_year: Optional[int] = Field(None, description="Optional manuscript publication year.")
    dataset_citation: Optional[str] = Field(None, description="Optional dataset-level citation text (GBIF profile citation).")
    project_title: Optional[str] = Field(None, description="Optional project title for EML project metadata. Required if project personnel should be included. Pass an empty string to clear it.")
    abstract_source: Optional[str] = Field(None, description="Optional source of abstract text: user|manuscript|mixed.")
    methods_source: Optional[str] = Field(None, description="Optional source of methods text: user|manuscript|mixed.")
    creators_source: Optional[str] = Field(None, description="Optional source of creator list: user_profile|manuscript|mixed.")
    creators_unknown: Optional[bool] = Field(
        None,
        description=(
            "Set true when the source's creators are unknown and the account holder did not "
            "create the data. The EML then names an unknown creator instead of the account "
            "holder. Contact and metadata provider overrides are independent. "
            "Clears the saved creator list; "
            "cannot be combined with users. Pass false to clear."
        ),
    )
    users: Optional[List[EMLUser]] = Field(
        None,
        description="Optional list of dataset creators. Contact and metadata provider roles are set separately. Each entry has first_name, last_name, optional email, and optional orcid."
    )
    contacts: Optional[List[EMLContact]] = Field(
        None,
        description=(
            "Dataset source contacts, independent of creators and the owner account. "
            "Each entry has first_name, last_name, optional email, and optional orcid. "
            "Omit or pass null to preserve saved contacts; pass [] to restore the "
            "account holder default. A nonempty list replaces the default contacts."
        ),
    )
    metadata_providers: Optional[List[EMLContact]] = Field(
        None,
        description=(
            "People who supplied the dataset metadata, independent of creators and the "
            "owner account. Each entry has first_name, last_name, optional email, and optional orcid. "
            "Omit or pass null to preserve saved providers; pass [] to restore the "
            "account holder default. A nonempty list replaces the default providers."
        ),
    )
    TEXT_PLACEHOLDER_VALUES: ClassVar[set[str]] = {
        "", "unknown", "not known", "not provided", "n/a", "na", "none", "null", "tbd", "pending"
    }

    @classmethod
    def _clean_text_value(cls, value) -> Optional[str]:
        return clean_text(value)

    @staticmethod
    def _coerce_float(value) -> Optional[float]:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {'nan', 'none', 'nat'}:
            return None
        try:
            return float(text)
        except Exception:
            return None

    @staticmethod
    def _coerce_int(value) -> Optional[int]:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {'nan', 'none', 'nat'}:
            return None
        try:
            return int(float(text))
        except Exception:
            return None

    @staticmethod
    def _normalize_doi(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        text = text.replace('https://doi.org/', '').replace('http://doi.org/', '')
        text = text.replace('doi:', '').strip()
        return text or None

    @classmethod
    def _parse_single_date_token(cls, token: str) -> Optional[Tuple[datetime.date, datetime.date]]:
        text = (token or "").strip()
        if not text:
            return None

        # Explicit ISO-style granularities
        m_year = re.fullmatch(r"(\d{4})", text)
        if m_year:
            year = int(m_year.group(1))
            return datetime.date(year, 1, 1), datetime.date(year, 12, 31)

        m_year_month = re.fullmatch(r"(\d{4})-(\d{2})", text)
        if m_year_month:
            year = int(m_year_month.group(1))
            month = int(m_year_month.group(2))
            if 1 <= month <= 12:
                last_day = calendar.monthrange(year, month)[1]
                return datetime.date(year, month, 1), datetime.date(year, month, last_day)
            return None

        m_full_date = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
        if m_full_date:
            try:
                date_obj = datetime.date(int(m_full_date.group(1)), int(m_full_date.group(2)), int(m_full_date.group(3)))
                return date_obj, date_obj
            except ValueError:
                return None

        # Fallback parser for non-ISO strings (e.g. "11 March 2026")
        try:
            parsed = parse(text, default=datetime.datetime(1900, 1, 1), fuzzy=False)
            date_obj = parsed.date()
            return date_obj, date_obj
        except (ParserError, ValueError, OverflowError):
            return None

    @classmethod
    def _extract_temporal_bounds_from_value(cls, value) -> Optional[Tuple[datetime.date, datetime.date]]:
        text = str(value).strip() if value is not None else ""
        if not text or text.lower() in {'nan', 'none', 'nat'}:
            return None

        # Interval encoded as "start/end"
        if "/" in text:
            start_raw, end_raw = [part.strip() for part in text.split("/", 1)]
            start_bounds = cls._parse_single_date_token(start_raw)
            end_bounds = cls._parse_single_date_token(end_raw)
            if start_bounds and end_bounds:
                start_date, end_date = start_bounds[0], end_bounds[1]
                return (start_date, end_date) if start_date <= end_date else (end_date, start_date)
            return None

        # Interval encoded as "start - end", "start – end", or "start to end"
        m = re.split(r"\s(?:to|-|–)\s", text, maxsplit=1)
        if len(m) == 2:
            start_bounds = cls._parse_single_date_token(m[0])
            end_bounds = cls._parse_single_date_token(m[1])
            if start_bounds and end_bounds:
                start_date, end_date = start_bounds[0], end_bounds[1]
                return (start_date, end_date) if start_date <= end_date else (end_date, start_date)
            return None

        return cls._parse_single_date_token(text)

    @classmethod
    def _infer_temporal_bounds_from_df(cls, df: pd.DataFrame) -> Optional[Tuple[datetime.date, datetime.date]]:
        if not isinstance(df, pd.DataFrame) or df.empty:
            return None

        min_date = None
        max_date = None

        normalized_cols = {str(col).strip().lower(): col for col in df.columns}
        date_like_columns = [orig for norm, orig in normalized_cols.items() if 'date' in norm]

        def update_bounds(bounds: Tuple[datetime.date, datetime.date]):
            nonlocal min_date, max_date
            start, end = bounds
            if min_date is None or start < min_date:
                min_date = start
            if max_date is None or end > max_date:
                max_date = end

        # Any date-like columns (eventDate, Date, sampling_date, etc.)
        for col in date_like_columns:
            for value in df[col].tolist():
                bounds = cls._extract_temporal_bounds_from_value(value)
                if bounds:
                    update_bounds(bounds)

        # Explicit year/month/day decomposition
        year_col = normalized_cols.get('year')
        month_col = normalized_cols.get('month')
        day_col = normalized_cols.get('day')
        if year_col is not None:
            for _, row in df.iterrows():
                year = cls._coerce_int(row.get(year_col))
                if year is None or year < 1:
                    continue
                month = cls._coerce_int(row.get(month_col)) if month_col is not None else None
                day = cls._coerce_int(row.get(day_col)) if day_col is not None else None

                try:
                    if month is None:
                        update_bounds((datetime.date(year, 1, 1), datetime.date(year, 12, 31)))
                    elif day is None:
                        if 1 <= month <= 12:
                            last_day = calendar.monthrange(year, month)[1]
                            update_bounds((datetime.date(year, month, 1), datetime.date(year, month, last_day)))
                    else:
                        update_bounds((datetime.date(year, month, day), datetime.date(year, month, day)))
                except ValueError:
                    continue

        if min_date is None or max_date is None:
            return None
        return min_date, max_date

    @classmethod
    def _infer_temporal_scope_from_dataset(cls, dataset) -> Optional[str]:
        min_date = None
        max_date = None

        for table in dataset.table_set.all():
            bounds = cls._infer_temporal_bounds_from_df(table.df)
            if not bounds:
                continue
            start, end = bounds
            if min_date is None or start < min_date:
                min_date = start
            if max_date is None or end > max_date:
                max_date = end

        if min_date is None or max_date is None:
            return None
        if min_date == max_date:
            return min_date.isoformat()
        return f"{min_date.isoformat()}/{max_date.isoformat()}"

    @classmethod
    def _add_unique_text(cls, values: List[str], seen: set, value, max_values: int = 50):
        text = cls._clean_text_value(value)
        if text is None:
            return
        key = text.lower()
        if key in seen:
            return
        if len(values) >= max_values:
            return
        seen.add(key)
        values.append(text)

    @classmethod
    def _summarize_values(cls, label: str, values: List[str], max_values: int = 5) -> str:
        if len(values) <= max_values:
            return f"{label}: {', '.join(values)}"
        shown = ", ".join(values[:max_values])
        return f"{label}: {shown} (+{len(values) - max_values} more)"

    @classmethod
    def _infer_geographic_scope_from_dataset(cls, dataset) -> Optional[str]:
        countries: List[str] = []
        countries_seen = set()
        regions: List[str] = []
        regions_seen = set()
        min_lat = None
        max_lat = None
        min_lon = None
        max_lon = None

        for table in dataset.table_set.all():
            df = table.df
            if not isinstance(df, pd.DataFrame) or df.empty:
                continue
            normalized_cols = {str(col).strip().lower(): col for col in df.columns}

            country_col = normalized_cols.get("country")
            if country_col is not None:
                for value in df[country_col].tolist():
                    cls._add_unique_text(countries, countries_seen, value, max_values=30)

            if country_col is None:
                for fallback_region_col in ("stateprovince", "county", "municipality", "locality"):
                    region_col = normalized_cols.get(fallback_region_col)
                    if region_col is None:
                        continue
                    for value in df[region_col].tolist():
                        cls._add_unique_text(regions, regions_seen, value, max_values=30)

            lat_col = normalized_cols.get("decimallatitude")
            lon_col = normalized_cols.get("decimallongitude")
            if lat_col is None or lon_col is None:
                continue

            for _, row in df.iterrows():
                lat = cls._coerce_float(row.get(lat_col))
                lon = cls._coerce_float(row.get(lon_col))
                if lat is None or lon is None:
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                min_lat = lat if min_lat is None else min(min_lat, lat)
                max_lat = lat if max_lat is None else max(max_lat, lat)
                min_lon = lon if min_lon is None else min(min_lon, lon)
                max_lon = lon if max_lon is None else max(max_lon, lon)

        parts = []
        if countries:
            parts.append(cls._summarize_values("Countries", countries))
        elif regions:
            parts.append(cls._summarize_values("Regions", regions))

        if min_lat is not None and max_lat is not None and min_lon is not None and max_lon is not None:
            parts.append(
                f"Coordinate bounds: lat {min_lat:.4f} to {max_lat:.4f}, lon {min_lon:.4f} to {max_lon:.4f}"
            )

        if not parts:
            return None
        return "; ".join(parts)

    @classmethod
    def _infer_geographic_bounds_from_dataset(cls, dataset) -> Optional[Dict[str, float]]:
        min_lat = None
        max_lat = None
        min_lon = None
        max_lon = None

        for table in dataset.table_set.all():
            df = table.df
            if not isinstance(df, pd.DataFrame) or df.empty:
                continue
            normalized_cols = {str(col).strip().lower(): col for col in df.columns}

            lat_col = normalized_cols.get("decimallatitude")
            lon_col = normalized_cols.get("decimallongitude")
            if lat_col is None or lon_col is None:
                continue

            for _, row in df.iterrows():
                lat = cls._coerce_float(row.get(lat_col))
                lon = cls._coerce_float(row.get(lon_col))
                if lat is None or lon is None:
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                min_lat = lat if min_lat is None else min(min_lat, lat)
                max_lat = lat if max_lat is None else max(max_lat, lat)
                min_lon = lon if min_lon is None else min(min_lon, lon)
                max_lon = lon if max_lon is None else max(max_lon, lon)

        if min_lat is None or max_lat is None or min_lon is None or max_lon is None:
            return None
        return {
            "west": min_lon,
            "east": max_lon,
            "north": max_lat,
            "south": min_lat,
        }

    @classmethod
    def _infer_taxonomic_scope_from_dataset(cls, dataset) -> Optional[str]:
        rank_columns = ["kingdom", "phylum", "class", "order", "family", "genus"]
        rank_labels = {
            "kingdom": "Kingdoms",
            "phylum": "Phyla",
            "class": "Classes",
            "order": "Orders",
            "family": "Families",
            "genus": "Genera",
        }
        rank_values: Dict[str, List[str]] = {rank: [] for rank in rank_columns}
        rank_seen: Dict[str, set] = {rank: set() for rank in rank_columns}
        scientific_names: List[str] = []
        scientific_names_seen = set()

        for table in dataset.table_set.all():
            df = table.df
            if not isinstance(df, pd.DataFrame) or df.empty:
                continue
            normalized_cols = {str(col).strip().lower(): col for col in df.columns}

            for rank in rank_columns:
                col = normalized_cols.get(rank)
                if col is None:
                    continue
                for value in df[col].tolist():
                    cls._add_unique_text(rank_values[rank], rank_seen[rank], value, max_values=50)

            scientific_name_col = normalized_cols.get("scientificname")
            if scientific_name_col is not None:
                for value in df[scientific_name_col].tolist():
                    cls._add_unique_text(scientific_names, scientific_names_seen, value, max_values=50)

        for rank in rank_columns:
            values = rank_values[rank]
            if not values:
                continue
            if len(values) == 1:
                return f"{rank.capitalize()}: {values[0]}"
            return cls._summarize_values(rank_labels.get(rank, f"{rank.capitalize()}s"), values)

        if scientific_names:
            return cls._summarize_values("Scientific names", scientific_names)
        return None

    @classmethod
    def _infer_taxonomic_keywords_from_dataset(cls, dataset) -> List[Dict[str, str]]:
        # Match IPT's structured taxon keyword approach: classifications come
        # from mapped rank columns, while taxonomic_scope remains descriptive.
        rank_columns = ["kingdom", "phylum", "class", "order", "family", "genus"]
        keywords: List[Dict[str, str]] = []
        seen = set()

        for table in dataset.table_set.all():
            df = table.df
            if not isinstance(df, pd.DataFrame) or df.empty:
                continue
            normalized_cols = {str(col).strip().lower(): col for col in df.columns}

            for rank in rank_columns:
                col = normalized_cols.get(rank)
                if col is None:
                    continue
                for value in df[col].tolist():
                    text = cls._clean_text_value(value)
                    if text is None:
                        continue
                    key = (rank, text.lower())
                    if key in seen:
                        continue
                    seen.add(key)
                    keywords.append({"rank": rank, "scientificName": text})
                    if len(keywords) >= 250:
                        return keywords

        return keywords

    @classmethod
    def _infer_methodology_from_dataset(cls, dataset) -> Optional[str]:
        methods: List[str] = []
        methods_seen = set()

        for table in dataset.table_set.all():
            df = table.df
            if not isinstance(df, pd.DataFrame) or df.empty:
                continue
            normalized_cols = {str(col).strip().lower(): col for col in df.columns}
            candidate_cols = []
            for exact in ("samplingprotocol", "methodology", "method", "protocol", "eventtype"):
                col = normalized_cols.get(exact)
                if col is not None:
                    candidate_cols.append(col)
            if not candidate_cols:
                for norm_name, original_name in normalized_cols.items():
                    if "protocol" in norm_name or "method" in norm_name:
                        candidate_cols.append(original_name)

            for col in candidate_cols:
                for value in df[col].tolist():
                    cls._add_unique_text(methods, methods_seen, value, max_values=12)

        if not methods:
            return None
        if len(methods) == 1:
            return methods[0]
        return cls._summarize_values("Sampling protocol(s)", methods, max_values=4)

    @classmethod
    def _is_placeholder_text(cls, value: Optional[str]) -> bool:
        text = cls._clean_text_value(value)
        if text is None:
            return True
        return text.lower() in cls.TEXT_PLACEHOLDER_VALUES

    @classmethod
    def _is_today_placeholder_scope(cls, temporal_scope: str) -> bool:
        bounds = cls._extract_temporal_bounds_from_value(temporal_scope)
        if not bounds:
            return False
        today = datetime.date.today()
        return bounds[0] == today and bounds[1] == today

    @classmethod
    def _resolve_temporal_scope(
        cls, provided_scope: Optional[str], existing_scope: Optional[str], inferred_scope: Optional[str]
    ) -> Tuple[Optional[str], Optional[str]]:
        if provided_scope is None and cls._clean_text_value(existing_scope) is not None:
            # A saved value, even a placeholder the user chose, changes only when passed.
            return cls._clean_text_value(existing_scope), None
        chosen_text = cls._clean_text_value(provided_scope)
        if chosen_text is None:
            if inferred_scope:
                return inferred_scope, f"Temporal scope inferred from table dates: {inferred_scope}."
            return None, None

        if inferred_scope and cls._is_today_placeholder_scope(chosen_text) and chosen_text != inferred_scope:
            return inferred_scope, (
                f"Temporal scope adjusted from placeholder '{chosen_text}' "
                f"to data-derived range '{inferred_scope}'."
            )

        if inferred_scope and cls._is_placeholder_text(chosen_text) and chosen_text != inferred_scope:
            return inferred_scope, (
                f"Temporal scope adjusted from placeholder '{chosen_text}' "
                f"to data-derived range '{inferred_scope}'."
            )

        return chosen_text, None

    def _scope_cleared(self, field: str, eml: dict) -> bool:
        """An empty string clears a scope, and it stays empty until a value is passed."""
        provided = getattr(self, field)
        if provided is not None:
            return self._clean_text_value(provided) is None
        return field in eml and self._clean_text_value(eml[field]) is None

    @classmethod
    def _resolve_text_scope(
        cls,
        field_label: str,
        provided_value: Optional[str],
        existing_value: Optional[str],
        inferred_value: Optional[str],
    ) -> Tuple[Optional[str], Optional[str]]:
        if provided_value is None and cls._clean_text_value(existing_value) is not None:
            # A saved value, even a placeholder the user chose, changes only when passed.
            return cls._clean_text_value(existing_value), None
        chosen_text = cls._clean_text_value(provided_value)

        if chosen_text is None:
            if inferred_value:
                return inferred_value, f"{field_label} inferred from table data: {inferred_value}."
            return None, None

        if inferred_value and cls._is_placeholder_text(chosen_text) and chosen_text != inferred_value:
            return inferred_value, (
                f"{field_label} adjusted from placeholder '{chosen_text}' "
                f"to data-derived value '{inferred_value}'."
            )

        return chosen_text, None

    def run(self):
        if self.creators_unknown and self.users:
            return (
                "Error: creators_unknown=true cannot be combined with a users list. "
                "Nothing was saved."
            )
        try:
            from api.models import Agent
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            eml = dict(dataset.eml or {})

            eml["license"] = self.license or eml.get("license") or "CC BY 4.0"

            if self._scope_cleared("temporal_scope", eml):
                eml["temporal_scope"] = ""
                temporal_note = "Temporal scope cleared." if self.temporal_scope is not None else None
            else:
                inferred_temporal_scope = self._infer_temporal_scope_from_dataset(dataset)
                temporal_scope_to_set, temporal_note = self._resolve_temporal_scope(
                    self.temporal_scope, eml.get("temporal_scope"), inferred_temporal_scope
                )
                if temporal_scope_to_set is not None:
                    if normalize_temporal_scope(temporal_scope_to_set) is None:
                        # Caught here rather than at UploadDwCA, where it would cost a rebuild.
                        if self.temporal_scope is not None:
                            return (
                                f"Error: temporal_scope '{temporal_scope_to_set}' cannot be "
                                "exported as EML calendar dates. Nothing was saved. Call SetEML "
                                "again with a date, month, or range such as 2018-06-02/2018-06-30, "
                                "2018-06, 1990/2020, or 2018. Put descriptive prose in methodology."
                            )
                        # A legacy saved value must not block unrelated edits.
                        temporal_note = (
                            f"The saved temporal_scope '{temporal_scope_to_set}' cannot be exported "
                            "as EML calendar dates and will block export until it is replaced with "
                            "a date, month, or range, or cleared with temporal_scope=\"\"."
                        )
                    else:
                        eml["temporal_scope"] = temporal_scope_to_set

            if self._scope_cleared("geographic_scope", eml):
                eml["geographic_scope"] = ""
                geographic_note = None
                if self.geographic_scope is not None:
                    eml.pop("geographic_bounds", None)
                    geographic_note = "Geographic scope and bounds cleared."
                if self.geographic_bounds is not None:
                    eml["geographic_bounds"] = self.geographic_bounds.model_dump()
            else:
                geographic_scope_to_set, geographic_note = self._resolve_text_scope(
                    "Geographic scope",
                    self.geographic_scope,
                    eml.get("geographic_scope"),
                    self._infer_geographic_scope_from_dataset(dataset),
                )
                if geographic_scope_to_set is not None:
                    eml["geographic_scope"] = geographic_scope_to_set
                if self.geographic_bounds is not None:
                    eml["geographic_bounds"] = self.geographic_bounds.model_dump()
                elif not eml.get("geographic_bounds"):
                    inferred_geographic_bounds = self._infer_geographic_bounds_from_dataset(dataset)
                    if inferred_geographic_bounds is not None:
                        eml["geographic_bounds"] = inferred_geographic_bounds

            if self._scope_cleared("taxonomic_scope", eml):
                eml["taxonomic_scope"] = ""
                taxonomic_note = "Taxonomic scope cleared." if self.taxonomic_scope is not None else None
            else:
                taxonomic_scope_to_set, taxonomic_note = self._resolve_text_scope(
                    "Taxonomic scope",
                    self.taxonomic_scope,
                    eml.get("taxonomic_scope"),
                    self._infer_taxonomic_scope_from_dataset(dataset),
                )
                if taxonomic_scope_to_set is not None:
                    eml["taxonomic_scope"] = taxonomic_scope_to_set
            inferred_taxonomic_keywords = self._infer_taxonomic_keywords_from_dataset(dataset)
            if inferred_taxonomic_keywords:
                eml["taxonomic_keywords"] = inferred_taxonomic_keywords

            if self._scope_cleared("methodology", eml):
                eml["methodology"] = ""
                methodology_note = "Methodology cleared." if self.methodology is not None else None
            else:
                methodology_to_set, methodology_note = self._resolve_text_scope(
                    "Methodology",
                    self.methodology,
                    eml.get("methodology"),
                    self._infer_methodology_from_dataset(dataset),
                )
                if methodology_to_set is not None:
                    eml["methodology"] = methodology_to_set

            manuscript_doi = self._normalize_doi(self.manuscript_doi)
            if manuscript_doi is not None:
                eml["manuscript_doi"] = manuscript_doi

            manuscript_title = self._clean_text_value(self.manuscript_title)
            if manuscript_title is not None:
                eml["manuscript_title"] = manuscript_title

            journal = self._clean_text_value(self.journal)
            if journal is not None:
                eml["journal"] = journal

            publication_year = self._coerce_int(self.publication_year)
            if publication_year is not None:
                eml["publication_year"] = publication_year

            dataset_citation = self._clean_text_value(self.dataset_citation)
            if dataset_citation is not None:
                eml["dataset_citation"] = dataset_citation

            if self.project_title is not None:
                project_title = self._clean_text_value(self.project_title)
                if project_title is None:
                    eml.pop("project_title", None)
                else:
                    eml["project_title"] = project_title

            abstract_source = self._clean_text_value(self.abstract_source)
            if abstract_source is not None:
                eml["abstract_source"] = abstract_source

            methods_source = self._clean_text_value(self.methods_source)
            if methods_source is not None:
                eml["methods_source"] = methods_source

            creators_source = self._clean_text_value(self.creators_source)
            if creators_source is not None:
                eml["creators_source"] = creators_source

            creators_unknown_note = None
            if self.creators_unknown:
                eml["creators_unknown"] = True
                eml["users"] = []
                if creators_source is None:
                    eml["creators_source"] = "unknown"
                creators_unknown_note = (
                    "Creators are marked unknown: the EML creator is 'Unknown creator' and the "
                    "contact and metadata provider settings are unchanged."
                )
            elif self.creators_unknown is False or self.users:
                if eml.pop("creators_unknown", None) and creators_source is None:
                    eml.pop("creators_source", None)

            if self.users is not None:
                # Ensure we store plain dicts, not Pydantic objects
                eml["users"] = [
                    {**u.dict(), "orcid": normalize_orcid(u.orcid)} for u in self.users
                ]
            elif not eml.get("users") and not eml.get("creators_unknown") and dataset.user:
                # ORCID is the authenticated profile and therefore the best
                # available creator seed when no manuscript/user list exists.
                # Placeholder names such as '[unknown]' are not verified authorship.
                profile_user = dataset.user
                first_name = clean_person_name(profile_user.first_name)
                last_name = clean_person_name(profile_user.last_name)
                if first_name and last_name:
                    eml["users"] = [{
                        "first_name": first_name,
                        "last_name": last_name,
                        "email": profile_user.email or None,
                        "orcid": normalize_orcid(profile_user.orcid_id),
                    }]
                    if creators_source is None:
                        eml["creators_source"] = "user_profile"
            for role in ("contacts", "metadata_providers"):
                people = getattr(self, role)
                if people is not None:
                    if people:
                        eml[role] = [
                            {**person.model_dump(), "orcid": normalize_orcid(person.orcid)}
                            for person in people
                        ]
                    else:
                        eml.pop(role, None)
            # ORCID-only accounts log in as "<orcid>@orcid.org", which is not a
            # mailbox; drop it so the draft matches what export publishes.
            for role in ("users", "contacts", "metadata_providers"):
                for person in eml.get(role) or []:
                    if is_synthetic_orcid_email(person.get("email")):
                        person["email"] = None
            people_missing_surname = [
                f"{role}: {person.get('first_name') or '(no name)'}"
                for role in ("users", "contacts", "metadata_providers")
                for person in eml.get(role) or []
                if not clean_person_name(person.get("last_name"))
            ]
            dataset.eml = eml
            dataset.save()

            profile_name_note = None
            if dataset.user and not clean_person_name(dataset.user.last_name):
                profile_name_note = (
                    "The account holder's profile has no verified surname. If they give "
                    "their name, save it once with SetUserName for future datasets."
                )

            taxonomic_export_note = None
            if eml.get("taxonomic_scope") and not taxonomic_keywords_for_eml(eml):
                taxonomic_export_note = (
                    "Taxonomic scope names no scientific taxon, so it will be exported as "
                    "text in EML additionalInfo rather than taxonomicCoverage."
                )
            geographic_export_note = None
            if eml.get("geographic_scope") and not eml.get("geographic_bounds"):
                geographic_export_note = (
                    "Geographic scope has no geographic_bounds, so unless its text states "
                    "latitude and longitude ranges it will be exported as text in EML "
                    "additionalInfo rather than geographicCoverage."
                )
            notes = [
                note
                for note in (
                    temporal_note,
                    geographic_note,
                    geographic_export_note,
                    taxonomic_note,
                    taxonomic_export_note,
                    methodology_note,
                    creators_unknown_note,
                    profile_name_note,
                    (
                        "These people have no verified surname and will block export until "
                        f"one is supplied: {', '.join(people_missing_surname)}."
                        if people_missing_surname else None
                    ),
                )
                if note
            ]
            if notes:
                return f"EML has been successfully set. {' '.join(notes)}"
            return 'EML has been successfully set.'
        except Exception as e:
            print('There has been an error with SetEML')
            return repr(e)[:2000]


class SetStructureNotes(OpenAIBaseModel):
    """
    Sets or updates the `structure_notes` field for a Dataset via an Agent.

    Use this tool to record:
    - structural issues in the uploaded spreadsheets,
    - important decisions or assumptions about data layout,
    - a running changelog of transformations applied to the dataset.

    By default, new notes are **appended** to any existing notes so the history is preserved.
    Set `overwrite_existing` to true only if you intentionally want to fully replace the existing notes.
    """
    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    structure_notes: str = Field(
        ...,
        description=(
            "The notes to record about the dataset structure and changes. "
            "Include enough context so future agents and the user understand what was done and why."
        ),
    )
    overwrite_existing: bool = Field(
        default=False,
        description=(
            "If true, completely replaces any existing structure_notes. "
            "If false (default), appends the new notes to the existing notes with a separating blank line."
        ),
    )

    def run(self):
        try:
            from api.models import Agent
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset

            existing = (dataset.structure_notes or "").strip()
            incoming = (self.structure_notes or "").strip()

            if not incoming:
                return "No structure_notes content provided; nothing was changed."

            if self.overwrite_existing or not existing:
                dataset.structure_notes = incoming
            else:
                dataset.structure_notes = f"{existing}\n\n{incoming}"

            dataset.save()
            return "Structure notes have been successfully updated."
        except Exception as e:
            print("There has been an error with SetStructureNotes")
            return repr(e)[:2000]


class SetUserLanguage(OpenAIBaseModel):
    """
    Set the preferred language for conversation with the user who owns a given Dataset.

    Use this when the user responds in a language other than English, or when they
    explicitly indicate their language preference. The metadata and data should always
    remain in English, but the conversation can be conducted in the user's preferred language.
    """
    agent_id: PositiveInt = Field(
        ...,
        description="The ID of the agent making this request.",
    )
    user_language: str = Field(
        ...,
        description="The user's preferred language for conversation (e.g. 'Spanish', 'French', 'Norwegian'). Default is 'English'.",
    )

    def run(self):
        try:
            from api.models import Agent
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset

            old_language = dataset.user_language or 'English'
            dataset.user_language = self.user_language
            dataset.save()

            return (
                f"User language preference updated from '{old_language}' to '{self.user_language}' "
                f"for dataset {dataset.id}."
            )
        except Agent.DoesNotExist:
            return f"Error: Agent with id {self.agent_id} does not exist."
        except Exception as e:
            print("There has been an error with SetUserLanguage")
            return repr(e)[:2000]


class SetUserName(OpenAIBaseModel):
    """
    Saves the dataset owner's own name on their ChatIPT account profile. The profile name is
    used as the default EML metadataProvider and contact. Use this when the profile name is missing,
    incomplete or a placeholder (e.g. '[unknown]') and the user has told you their name.
    Only record a name the user gave for themselves; never another person's name. For a
    person with a single name, put it in last_name. Returns a success or error message.
    """
    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    first_name: Optional[str] = Field(None, description="The user's given name(s). Omit to keep the current value.")
    last_name: str = Field(..., description="REQUIRED: The user's surname / family name.")

    def run(self):
        try:
            from api.models import Agent
            user = Agent.objects.select_related('dataset__user').get(id=self.agent_id).dataset.user
            if user is None:
                return 'Error: This dataset has no owner account to update.'
            last_name = clean_person_name(self.last_name)
            if last_name is None:
                return 'Error: last_name must be a real surname, not blank or a placeholder.'
            first_name = clean_person_name(self.first_name)
            user.last_name = last_name
            if first_name is not None:
                user.first_name = first_name
            user.save(update_fields=['first_name', 'last_name'])
            return f"Profile name saved as '{user.first_name} {user.last_name}'."
        except Exception as e:
            return repr(e)[:2000]


class SetBasicMetadata(OpenAIBaseModel):
    """
    Sets the title, description and additional high-level metadata for a Dataset via an Agent.
    
    REQUIRED FIELDS:
    - agent_id: The ID of the agent
    - title: Required ONLY if the dataset doesn't already have a title
    - description: Required ONLY if the dataset doesn't already have a description
    
    EXAMPLE USAGE (new dataset):
    {
        "agent_id": 123,
        "title": "Bird observations from Central Park 2020-2023",
        "description": "This dataset contains bird species observations collected during weekly surveys in Central Park, New York City from 2020 to 2023. Data was collected by volunteer citizen scientists as part of the Urban Bird Study project."
    }
    
    Returns a success or error message.
    """
    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    title: Optional[str] = Field(None, description="CONDITIONAL: A short but descriptive title for the dataset as a whole (e.g. 'Bird observations from Central Park 2020-2023'). Required only if dataset doesn't already have a title.")
    description: Optional[str] = Field(None, description="CONDITIONAL: A longer description of what the dataset contains, including any important information about why the data was gathered (e.g. for a study) as well as how it was gathered. Required only if dataset doesn't already have a description.")
    def run(self):
        try:
            from api.models import Agent
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            
            # Check if title and description are required
            if not dataset.title and not self.title:
                return 'Error: Dataset has no title and none was provided. Please provide a title.'
            if not dataset.description and not self.description:
                return 'Error: Dataset has no description and none was provided. Please provide a description.'
            
            # Update fields only if provided
            if self.title:
                dataset.title = self.title
            if self.description:
                dataset.description = self.description
            dataset.save()
            return 'Basic Metadata has been successfully set.'
        except Exception as e:
            print('There has been an error with SetBasicMetadata')
            return repr(e)[:2000]


class UserInputQuestion(BaseModel):
    question: str = Field(min_length=1, description="A clear question for the user.")
    context: Optional[str] = Field(
        default=None,
        description="Optional short explanation of why this information is useful.",
    )


class RequestUserInput(OpenAIBaseModel):
    """Pause the workflow and show one or more questions to the user."""

    agent_id: PositiveInt
    questions: List[UserInputQuestion] = Field(min_length=1, max_length=10)

    def user_message(self) -> str:
        parts = []
        for index, item in enumerate(self.questions, start=1):
            prefix = f"{index}. " if len(self.questions) > 1 else ""
            question = f"{prefix}{item.question.strip()}"
            if item.context and item.context.strip():
                question += f"\n\n{item.context.strip()}"
            parts.append(question)
        return "\n\n".join(parts)

    def run(self):
        from api.models import Agent

        try:
            agent = Agent.objects.get(id=self.agent_id)
            if agent.completed_at:
                return "Error: This task is already complete."
            return json.dumps(
                {
                    "status": "awaiting_user_input",
                    "questions": [question.model_dump() for question in self.questions],
                },
                ensure_ascii=False,
            )
        except Exception as exc:
            return repr(exc)[:2000]


class TaxonNameInterpretation(BaseModel):
    verbatim_label: str = Field(..., min_length=1, description="The label exactly as it appears in the verbatim column.")
    context_key: str = Field(
        default="",
        description="The context column value for this label, when MatchTaxonNames was called with a context_column.",
    )
    query_name: str = Field(
        ...,
        min_length=1,
        description=(
            "The scientific name to match instead of the label: a vernacular name translated to its taxon, "
            "an abbreviated genus written out, or a misspelling corrected. Include authorship when the label has it."
        ),
    )
    kingdom: Optional[str] = None
    phylum: Optional[str] = None
    class_: Optional[str] = Field(default=None, alias="class")
    order: Optional[str] = None
    family: Optional[str] = None
    genus: Optional[str] = None
    note: str = Field(
        ...,
        min_length=1,
        description="The evidence for this interpretation, e.g. the column block or source note it rests on.",
    )

    model_config = {"populate_by_name": True}

    def query(self):
        hints = {
            "kingdom": self.kingdom, "phylum": self.phylum, "class": self.class_,
            "order": self.order, "family": self.family, "genus": self.genus,
        }
        return {"scientificName": " ".join(self.query_name.split()), **{k: v for k, v in hints.items() if v}}


def _taxon_match_line(row):
    match = row.match or {}
    usage = match.get("usage") or {}
    suggested = (
        f"{usage.get('scientificName')} {usage.get('scientificNameAuthorship') or ''}".strip()
        + f" [{usage.get('taxonRank')}, {usage.get('status')}]"
        if usage else "no suggestion"
    )
    line = (
        f"- {json.dumps(row.verbatim_label, ensure_ascii=False)}"
        + (f" (context {json.dumps(row.context_key, ensure_ascii=False)})" if row.context_key else "")
        + f", {row.record_count} rows: {match.get('matchType', 'NONE')} -> {suggested}"
    )
    if row.query.get("scientificName") != row.verbatim_label:
        line += f"; matched as {json.dumps(row.query.get('scientificName'), ensure_ascii=False)}"
    alternatives = [
        f"{alt.get('scientificName')} [{alt.get('taxonRank')}, {alt.get('matchType')}]"
        for alt in (match.get("alternatives") or [])[:3]
    ]
    if alternatives:
        line += f"; alternatives: {', '.join(alternatives)}"
    aids = row.review_aids or {}
    for source, aid in (("Backbone", aids.get("gbifBackbone")), ("ChecklistBank XR", aids.get("checklistBankXR"))):
        if aid and aid.get("status") in {"exact", "variant"}:
            line += f"; {source}: {aid.get('scientificName')} [{aid.get('taxonRank')}]"
    return line


def _taxonomy_review_error(table):
    """Among the taxonomy resources only the name usages are reviewed; their names are the checklist's names."""
    name = normalize_resource_name(table.title)
    if name in TAXONOMY_TABLE_NAMES and name != taxonomy_resources.NAME_USAGE:
        return (
            f"ERROR: name review covers {taxonomy_resources.NAME_USAGE} only, not {name}. Review the checklist's "
            f"names on {taxonomy_resources.NAME_USAGE}."
        )
    return None


def _prepare_name_usage_labels(table, verbatim_column):
    """Keep every checklist name as the source wrote it before the review can change scientificName.

    Returns an error, or a note on the original names copied into verbatimScientificName. Existing values are
    never overwritten.
    """
    verbatim = taxonomy_resources.VERBATIM_NAME
    if normalize_resource_name(table.title) != taxonomy_resources.NAME_USAGE:
        return None, ""
    if verbatim_column != verbatim:
        return (f"ERROR: match {taxonomy_resources.NAME_USAGE} on verbatim_column `{verbatim}`, which keeps each "
                "name as the source wrote it. ChatIPT copies scientificName into it where it is blank."), ""
    df = table.df
    if "scientificName" not in df:
        return f"ERROR: {taxonomy_resources.NAME_USAGE} has no scientificName column.", ""
    names = df["scientificName"]
    current = df[verbatim] if verbatim in df else pd.Series([None] * len(df), index=df.index, dtype=object)
    blank = current.isna() | (current.astype("string").fillna("").str.strip() == "")
    fill = blank & names.notna() & (names.astype("string").fillna("").str.strip() != "")
    if not fill.any():
        return None, ""
    df = df.copy()
    df[verbatim] = current.astype(object).where(~fill, names)
    table.df = df
    table.save()
    return None, f"Copied {int(fill.sum()):,} original names from scientificName into {verbatim}."


class MatchTaxonNames(OpenAIBaseModel):
    """
    Match every distinct taxon label in a table against Catalogue of Life XR, the taxonomy GBIF.org
    uses to interpret published records, and store the suggestions for the user's review.

    Matching is deterministic and costs no model tokens: you do not need to inspect labels one by one.
    Your part is interpretation. Many unmatched labels are not taxonomy gaps but vernacular names,
    abbreviated genera ("P. nitens", "N_silvestris") or misspellings. After a first call, pass
    `interpretations` for such labels with the scientific name to match and the evidence (source
    column blocks, neighbouring names, notes). Every interpretation is checked by the matcher and
    still needs the user's confirmation. Never interpret a label you have no evidence for; an
    informal group or an unknown label is a legitimate outcome.

    Arguments: `table_id` and `verbatim_column` (default verbatimIdentification) locate the labels.
    `context_column` is only for labels that mean different taxa in different parts of the source.
    `kingdom` is a hint for every label; give it only when the whole table is certainly within it.
    Each interpretation gives `verbatim_label` exactly as in the table, `query_name` (the scientific
    name to match, with authorship when the label has it), optional classification hints (kingdom,
    phylum, class, order, family, genus) that you are sure of, and a `note` with the evidence.
    Labels matched before keep their interpretation unless you send a new one. You can correct
    `context_column` after the first match: this starts a fresh review of the new groups, without
    carrying over earlier interpretations or decisions. Finish or skip an open user review first.

    The verbatim column is only read. Suggestions are not written to the data: the user reviews
    them, then ApplyTaxonDecisions writes the reviewed names.
    """

    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    table_id: PositiveInt = Field(..., description="The table holding the verbatim taxon labels.")
    verbatim_column: str = Field(default="verbatimIdentification")
    context_column: Optional[str] = Field(
        default=None,
        description=(
            "Optional column that distinguishes the same label meaning different taxa in different "
            "parts of the source. Omit unless such labels exist."
        ),
    )
    kingdom: Optional[str] = Field(
        default=None,
        description="Kingdom hint for every label, only when the whole table is certainly within it.",
    )
    interpretations: List[TaxonNameInterpretation] = Field(default_factory=list, max_length=300)

    def run(self):
        from api.models import Agent, Table, TaxonNameMatch
        from api import taxon_matching

        agent = Agent.objects.get(id=self.agent_id)
        try:
            table = Table.objects.get(id=self.table_id, dataset=agent.dataset)
        except Table.DoesNotExist:
            return f"ERROR: table {self.table_id} does not belong to this dataset."
        if _taxonomy_review_error(table):
            return _taxonomy_review_error(table)
        error, copied_note = _prepare_name_usage_labels(table, self.verbatim_column)
        if error:
            return error
        overrides = {
            (" ".join(item.verbatim_label.split()), item.context_key): {
                "query": item.query(), "note": item.note,
            }
            for item in self.interpretations
        }
        try:
            present = taxon_matching.distinct_labels(table.df, self.verbatim_column, self.context_column)
        except KeyError as exc:
            return f"ERROR: {exc}"
        unknown = [repr(key[0]) for key in overrides if key not in present]
        try:
            rows, finished = taxon_matching.record_matches(
                agent.dataset,
                normalize_resource_name(table.title),
                taxon_matching.review_source_frame(table),
                self.verbatim_column,
                self.context_column,
                overrides={key: value for key, value in overrides.items() if key in present},
                hints={"kingdom": self.kingdom},
            )
        except taxon_matching.MatchScopeError as exc:
            return f"ERROR: {exc}"
        except taxon_matching.TaxonServiceError as exc:
            return f"ERROR: the taxon matching service is unavailable ({exc}). Try again later."

        by_status = {}
        for row in rows:
            label = "reviewed" if row.decision != TaxonNameMatch.Decision.PENDING else row.suggestion_status
            labels, records = by_status.get(label, (0, 0))
            by_status[label] = (labels + 1, records + row.record_count)
        release = next((row.col_release for row in rows if row.col_release), {})
        lines = [
            f"TAXON MATCHING against {release.get('alias') or 'Catalogue of Life XR'} (GBIF v2 matcher): "
            f"{len(rows)} distinct labels, {sum(row.record_count for row in rows)} rows.",
            "By status (labels / rows): " + ", ".join(
                f"{status} {labels}/{records}" for status, (labels, records) in sorted(by_status.items())
            ),
        ]
        if not finished or not taxon_matching.matching_complete(rows):
            unfinished = sum(1 for row in rows if not taxon_matching.matching_complete([row]))
            lines.append(
                f"PARTIAL: {unfinished} labels were not fully matched within this call's time budget. "
                "Call MatchTaxonNames again (without repeating interpretations) before RequestTaxonReview."
            )
        if copied_note:
            lines.append(copied_note)
        if unknown:
            lines.append("Interpretations ignored because the label is not in the table: " + ", ".join(unknown))
        open_rows = [
            row for row in rows
            if row.decision == TaxonNameMatch.Decision.PENDING and row.matched_at
            and row.suggestion_status != "exact"
        ]
        if open_rows:
            lines.append("Not exact (interpret those you have evidence for, then call again):")
            lines.extend(_taxon_match_line(row) for row in open_rows[:120])
            if len(open_rows) > 120:
                lines.append(f"... and {len(open_rows) - 120} more.")
        lines.append(
            "Suggestions are not applied. When your interpretations are done, call RequestTaxonReview so the "
            "user can review them; ChatIPT applies their decisions when they finish. A correctly spelled name missing from COL stays a species name: do not "
            "replace it with the genus yourself."
        )
        return "\n".join(lines)


class RequestTaxonReview(OpenAIBaseModel):
    """
    Pause the workflow and ask the user to review the taxon name suggestions from MatchTaxonNames in
    ChatIPT's review table. Call it once matching (with no PARTIAL result outstanding) and your
    evidence-backed interpretations are done, with the same `table_id` and `context_column` used for
    MatchTaxonNames. `message` is shown to the user above the review button: in plain language, say
    how many names matched, what kinds of labels you interpreted and why, and what remains
    unresolved. When the user finishes, ChatIPT writes their decisions to the table itself and its
    reply carries a note saying what changed. The review stays open, also through chat replies,
    until the user presses Done or Skip; until then the task cannot be completed.
    """

    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    table_id: PositiveInt
    context_column: Optional[str] = None
    message: str = Field(..., min_length=1)

    def scope(self):
        from api.models import Table

        table = Table.objects.defer("df").get(id=self.table_id)
        return {
            "source_table": normalize_resource_name(table.title),
            "context_column": self.context_column or "",
        }

    def run(self):
        from api.models import Agent, Table, TaxonNameMatch
        from api import taxon_matching

        agent = Agent.objects.get(id=self.agent_id)
        if agent.completed_at:
            return "Error: This task is already complete."
        table = Table.objects.defer("df").filter(id=self.table_id, dataset=agent.dataset).first()
        if table is None:
            return f"ERROR: table {self.table_id} does not belong to this dataset."
        if _taxonomy_review_error(table):
            return _taxonomy_review_error(table)
        if agent.open_taxon_review and agent.open_taxon_review != self.scope():
            # Replacing it would drop the user's open review without applying it.
            return taxon_matching.open_review_error(agent, "request a review of another table or context column")
        rows = list(TaxonNameMatch.objects.filter(dataset=agent.dataset, record_count__gt=0, **self.scope()))
        if not rows:
            return (
                "ERROR: there are no matched taxon labels for this table and context column. "
                "Call MatchTaxonNames first."
            )
        if not taxon_matching.matching_complete(rows):
            return "ERROR: matching is not finished. Call MatchTaxonNames again before requesting review."
        from api import taxon_review
        taxon_review.initialize(rows)
        return json.dumps(
            {
                "status": "awaiting_taxon_review",
                **self.scope(),
                "labels": len(rows),
                "pending_labels": sum(1 for row in rows if row.decision == TaxonNameMatch.Decision.PENDING),
            },
        )


class ApplyTaxonDecisions(OpenAIBaseModel):
    """
    Write the user's reviewed taxon names onto a table: scientificName, scientificNameAuthorship,
    taxonRank and, where the table has columns for them, higher classification and
    identificationQualifier. Where the table supports it, include reviewed Catalogue of Life concept
    links (taxonID; taxonConceptID in taxonomy-name-usage, whose taxonID is the checklist's own). Names still pending review stay as they are. Clear generated
    links whose choices are no longer confirmed. verbatimIdentification is never modified.
    ChatIPT already applies a review when the user finishes it. Use this only when that note says the
    names could not be applied, or to re-apply reviewed names after rebuilding the table.
    Re-export and re-validate the package afterwards.
    """

    agent_id: PositiveInt = Field(..., description="REQUIRED: The ID of the agent making this request")
    table_id: PositiveInt = Field(..., description="The table whose rows receive the reviewed names.")
    verbatim_column: str = Field(default="verbatimIdentification")
    context_column: Optional[str] = Field(
        default=None, description="The same context column used with MatchTaxonNames, if any.",
    )

    def run(self):
        from api.models import Agent, Table
        from api import taxon_matching

        agent = Agent.objects.get(id=self.agent_id)
        try:
            table = Table.objects.get(id=self.table_id, dataset=agent.dataset)
        except Table.DoesNotExist:
            return f"ERROR: table {self.table_id} does not belong to this dataset."
        if _taxonomy_review_error(table):
            return _taxonomy_review_error(table)
        try:
            result = taxon_matching.apply_decisions(
                agent.dataset, table, self.verbatim_column, self.context_column,
            )
        except (KeyError, taxon_matching.MatchScopeError) as exc:
            return f"ERROR: {exc}"
        return taxon_matching.describe_apply_result(result, table)


class SetAgentTaskToComplete(OpenAIBaseModel):
    """Mark an Agent's task as complete"""
    agent_id: PositiveInt = Field(...)
    TABLE_REQUIRED_TASK_NAMES: ClassVar[set[str]] = {
        "Data transformation",
        "Data validation and refinement",
        "Publication package preparation",
        "Pre-publication quality gate",
    }

    def run(self):
        from api.models import Agent, Task
        try:
            agent = Agent.objects.get(id=self.agent_id)
            task_name = agent.task.name if agent.task else ""
            from api.taxon_matching import open_review_error

            review_error = open_review_error(agent, f"complete '{task_name}'")
            if review_error:
                return review_error
            from api.prepared_dates import PREPARATION_TASKS, preparation_date_error

            date_warnings = []
            if task_name in PREPARATION_TASKS:
                date_error = preparation_date_error(agent.dataset, warnings=date_warnings)
                if date_error:
                    return date_error
            if task_name in self.TABLE_REQUIRED_TASK_NAMES:
                _remove_empty_dwc_dp_resources(agent.dataset)
            # Guardrail: Data content exploration must set basic metadata first.
            if (
                agent.task
                and agent.task.name == "Data content exploration"
                and (not agent.dataset.title or not agent.dataset.description)
            ):
                return (
                    "Error: Cannot complete 'Data content exploration' without dataset title "
                    "and description. Call SetBasicMetadata first."
                )
            if (
                agent.task
                and task_name in self.TABLE_REQUIRED_TASK_NAMES
                and not agent.dataset.table_set.exists()
            ):
                return (
                    f"Error: Cannot complete '{agent.task.name}' while this dataset has no tables. "
                    "Create tables from grounded source data first, or ask the user to upload the "
                    "original spreadsheet/CSV or another machine-readable source file."
                )
            if (
                agent.task
                and task_name in self.TABLE_REQUIRED_TASK_NAMES
                and not agent.dataset.table_set.filter(title__in=PACKAGE_TABLE_NAMES).exists()
            ):
                return (
                    f"Error: Cannot complete '{task_name}' without at least one non-empty "
                    "DwC-DP resource table or ChatIPT taxonomy resource. If the upload is only documentation, such as a "
                    "field inventory with no biodiversity records, do not create placeholder "
                    "rows or bypass validation. Keep this task open and use RequestUserInput "
                    "to ask for a file with actual record-level data when it is available."
                )
            if (
                task_name in self.TABLE_REQUIRED_TASK_NAMES
                and not agent.dataset.has_complete_source_coverage
            ):
                return (
                    f"Error: Cannot complete '{task_name}' until the current source coverage "
                    f"report ends with `{agent.dataset.SOURCE_COVERAGE_MARKER}`. Reconcile every populated "
                    "source column as mapped, deliberately omitted, or unresolved, save the report "
                    "with SetStructureNotes, then try again."
                )
            if task_name in {
                "Data transformation",
                "Data validation and refinement",
                Task.PACKAGE_PREPARATION_TASK,
                Task.PREPUBLICATION_QUALITY_TASK,
            }:
                validation = current_dwc_dp_validation(agent.dataset)
                if validation.get("mapping_errors"):
                    return (
                        f"Error: Cannot complete '{task_name}' because the current DwC-DP "
                        f"resource mapping is invalid: {'; '.join(validation['mapping_errors'])}"
                    )
                if not validation["valid"]:
                    details = "; ".join(validation["errors"][:5])
                    return (
                        f"Error: Cannot complete '{task_name}' until the current DwC-DP "
                        f"tables validate. Resolve: {details}"
                    )
            if task_name == Task.PACKAGE_PREPARATION_TASK and not (
                agent.dataset.dwc_dp_url and agent.dataset.dwca_url
            ):
                return (
                    "Error: Cannot complete publication package preparation until both the "
                    "DwC-DP package and DwC-A archive have been exported."
                )
            if task_name == Task.PREPUBLICATION_QUALITY_TASK:
                validation = agent.dataset.dwca_validation or {}
                if not agent.dataset.dwca_url:
                    return (
                        "Error: The current DwC-A URL is missing. If an already uploaded archive "
                        "was validated before temporary projection tables were deleted, call "
                        "ValidateDwCA with its exact archive_url and core_type to restore the "
                        "archive link through a fresh GBIF validation."
                    )
                if validation.get("url") != agent.dataset.dwca_url:
                    return (
                        "Error: Cannot complete the pre-publication quality gate until the "
                        "current DwC-A has been submitted to the GBIF validator."
                    )
                if validation.get("status") not in {"FINISHED", "SUCCEEDED", GBIF_NOT_APPLICABLE_STATUS}:
                    return (
                        "Error: Cannot complete the pre-publication quality gate until the "
                        "current DwC-A has a finished GBIF validator result."
                    )
                if not agent.dataset.has_current_dwca_validation:
                    return (
                        "Error: Cannot complete the pre-publication quality gate because the "
                        "GBIF validator did not mark the archive as indexable."
                    )
            if task_name == "Data validation and refinement":
                from api import quality_report

                if not quality_report.refinement_report_delivered(agent):
                    return quality_report.start_refinement_report(agent)
            if task_name in {
                "Data validation and refinement",
                Task.PREPUBLICATION_QUALITY_TASK,
            }:
                _remove_final_staging_tables(agent.dataset)
            agent.completed_at = timezone.now()
            agent.save()
            print('Marking as complete...')
            result = f'Task marked as complete for agent id {self.agent_id} .'
            if date_warnings:
                result += '\nDate preservation warnings (not a verified pass): ' + '; '.join(date_warnings)
            return result
        except Exception as e:
            return repr(e)[:2000]


class DwcaExtensionTable(OpenAIBaseModel):
    """A prepared DwC-A extension table and its explicit link to the core."""

    table_id: PositiveInt = Field(..., description="Table ID containing the prepared extension rows.")
    extension_type: DarwinCoreExtensionType = Field(..., description="Registered Darwin Core extension schema to use.")
    core_id_column: str = Field(
        ...,
        min_length=1,
        description=(
            "Column whose values match the selected core table identifier. This column is written "
            "as the DwC-A <coreid> and is not a mapped Darwin Core term."
        ),
    )
    name_usage_columns: Optional[List[str]] = Field(
        default=None,
        description=(
            "Only with project_taxonomy_resources: other columns, such as relatedResourceID, whose "
            "nameUsage_pk values ChatIPT replaces with archive taxonIDs; other values stay as written."
        ),
    )


class UploadDwCA(OpenAIBaseModel):
    """
    Generates a Darwin Core Archive from the dataset and uploads it to object storage.
    The caller supplies the core table ID and any extension table assignments, or sets
    `project_taxonomy_resources` with core_type taxon to have ChatIPT build the Taxon core and its
    extensions from the taxonomy-* resources.
    Returns the publicly accessible DwCA URL.
    """

    agent_id: PositiveInt = Field(...)
    core_table_id: Optional[PositiveInt] = Field(default=None, description="Table ID to use as the DwC core.")
    core_type: DarwinCoreCoreType = Field(default=DarwinCoreCoreType.OCCURRENCE)
    project_taxonomy_resources: bool = Field(
        default=False,
        description=(
            "With core_type taxon: build the Taxon core from taxonomy-name-usage and one extension per "
            "other taxonomy resource, with archive IDs and links resolved by ChatIPT. Omit core_table_id. "
            "extension_tables may add prepared tables for other compatible extensions; their core_id_column "
            "holds each row's nameUsage_pk, which ChatIPT replaces with the archive taxonID."
        ),
    )
    omit_taxonomy_resources: Optional[List[str]] = Field(
        default=None,
        description=(
            "Only with project_taxonomy_resources: taxonomy extension resources to leave out of the "
            "archive, for example to supply a richer extension for the same facts. Account for them in "
            "the projection coverage."
        ),
    )
    extension_tables: Optional[List[DwcaExtensionTable]] = Field(
        default=None,
        description=(
            "Prepared extension tables. Each assignment must name the table, registered extension "
            "schema, and the column containing identifiers that resolve to the selected core."
        ),
    )

    @staticmethod
    def _format_available_tables(tables) -> str:
        parts = []
        for table in tables:
            title = table.title or "Untitled table"
            parts.append(f"- {table.id} ({title})\n{table.str_snapshot}")
        return "\n\n".join(parts)

    def _unknown_table_error(self, missing_ids, tables) -> str:
        available = self._format_available_tables(tables)
        missing = ", ".join(str(mid) for mid in missing_ids)
        return (
            f"Error: The following table ID(s) are not part of this dataset: {missing}.\n"
            f"Available tables:\n{available}"
        )

    @staticmethod
    def _tree_files(dataset):
        from api.models import UserFile

        files = []
        for user_file in dataset.user_files.all():
            if Path(user_file.filename).suffix.lower() not in UserFile.TREE_EXTENSIONS:
                continue
            try:
                user_file.file.open('rb')
                files.append((user_file.filename, user_file.file.read()))
                user_file.file.close()
            except Exception as e:
                # Log error but continue processing other files
                print(f"Warning: Failed to read tree file {user_file.filename}: {e}")
        return files

    def _upload(self, dataset, tables, core_df, extension_payload, additional_files):
        from api.models import Dataset
        from api.taxon_projection import reviewed_col_ids

        dwca_url = upload_dwca(
            core_df,
            dataset.title or '',
            dataset.description or '',
            core_type=self.core_type,
            extensions=extension_payload,
            user=dataset.user,
            eml_extra=dataset.eml,
            additional_files=additional_files if additional_files else None,
            dataset_id=dataset.id,
            reviewed_taxon_ids=reviewed_col_ids(tables.values()),
        )
        core_choice_map = {
            DarwinCoreCoreType.OCCURRENCE: Dataset.DWCCore.OCCURRENCE,
            DarwinCoreCoreType.EVENT: Dataset.DWCCore.EVENT,
            DarwinCoreCoreType.TAXON: Dataset.DWCCore.TAXONOMY,
        }
        dataset.dwc_core = core_choice_map.get(self.core_type, '')
        dataset.dwca_url = dwca_url
        dataset.dwca_validation = None
        dataset.save(update_fields=["dwc_core", "dwca_url", "dwca_validation"])
        return dwca_url

    def _upload_taxonomy_projection(self, dataset, tables):
        if self.core_type != DarwinCoreCoreType.TAXON:
            return "Error: project_taxonomy_resources builds a Taxon core; set core_type to taxon."
        if self.core_table_id is not None:
            return (
                "Error: with project_taxonomy_resources, ChatIPT builds the core from taxonomy-name-usage. "
                "Omit core_table_id."
            )
        validation = current_dwc_dp_validation(dataset)
        if not validation.get("valid"):
            details = "; ".join((validation.get("errors") or [])[:5])
            return f"Error: the package must validate before it is projected. Run ValidateDwcDp and resolve: {details}"
        resources, _ = _dwc_dp_resources_from_mapping(dataset, None)
        omit = {normalize_resource_name(name) for name in self.omit_taxonomy_resources or []}
        unknown = sorted(omit - set(taxonomy_resources.EXTENSION_RESOURCES))
        if unknown:
            return (
                f"Error: {', '.join(unknown)} cannot be omitted. Only taxonomy extension resources can: "
                f"{', '.join(sorted(taxonomy_resources.EXTENSION_RESOURCES))}."
            )
        try:
            archive = taxon_archive(resources, omit=omit)
        except TaxonomyProjectionError as exc:
            return f"Error: {exc}"
        extensions = list(archive.extensions)
        built = {EXTENSION_SCHEMAS[extension_type].row_type: "the taxonomy resources"
                 for _, extension_type, _ in extensions}
        added = []
        for assignment in self.extension_tables or []:
            table = tables.get(assignment.table_id)
            if table is None:
                return self._unknown_table_error([assignment.table_id], tables.values())
            row_type = EXTENSION_SCHEMAS[assignment.extension_type].row_type
            if row_type in built:
                return (
                    f"Error: the {EXTENSION_SCHEMAS[assignment.extension_type].title} extension already comes from "
                    f"{built[row_type]}, and an archive holds one table per extension. Combine table "
                    f"{assignment.table_id}'s rows with those."
                )
            df = table.df
            columns = [column for column in df.columns if str(column).casefold() == assignment.core_id_column.casefold()]
            if not columns:
                return (
                    f"Error: Extension table {assignment.table_id} has no column '{assignment.core_id_column}'. "
                    "Available columns: " + ", ".join(map(str, df.columns))
                )
            try:
                linked, notes = archive.link_extension(df, str(columns[0]), assignment.name_usage_columns or ())
            except TaxonomyProjectionError as exc:
                return f"Error: extension table {assignment.table_id}: {exc}"
            built[row_type] = f"table {assignment.table_id}"
            extensions.append((linked, assignment.extension_type, taxonomy_resources.CORE_ID_COLUMN))
            added.append(f"{EXTENSION_SCHEMAS[assignment.extension_type].title} extension from table "
                         f"{assignment.table_id}: {len(linked):,} rows.")
            added.extend(notes)
        dwca_url = self._upload(dataset, tables, archive.core, extensions, self._tree_files(dataset))
        summary = "\n".join([taxonomy_resources.describe(archive), *added])
        return f"DwCA successfully created and uploaded: {dwca_url}\n{summary}"

    def run(self):
        from api.models import Agent
        from api.taxon_projection import fill_concept_ids

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            tables = {table.id: table for table in dataset.table_set.all()}

            if self.project_taxonomy_resources:
                return self._upload_taxonomy_projection(dataset, tables)
            if self.core_table_id is None:
                return (
                    "Error: core_table_id is required unless project_taxonomy_resources is set "
                    "with core_type taxon."
                )
            if self.omit_taxonomy_resources or any(a.name_usage_columns for a in self.extension_tables or []):
                return (
                    "Error: omit_taxonomy_resources and name_usage_columns apply only with "
                    "project_taxonomy_resources."
                )
            if self.core_table_id not in tables:
                return self._unknown_table_error([self.core_table_id], tables.values())

            core_table = tables[self.core_table_id]

            extension_assignments = self.extension_tables or []
            extension_table_ids = [assignment.table_id for assignment in extension_assignments]
            duplicate_extension_ids = sorted({
                table_id
                for table_id in extension_table_ids
                if extension_table_ids.count(table_id) > 1
            })
            if duplicate_extension_ids:
                return (
                    "Error: Each prepared table can be assigned to only one DwC-A extension. "
                    f"Duplicate table ID(s): {', '.join(map(str, duplicate_extension_ids))}."
                )

            row_type_tables = {}
            for assignment in extension_assignments:
                row_type = EXTENSION_SCHEMAS[assignment.extension_type].row_type
                row_type_tables.setdefault(row_type, []).append(assignment.table_id)
            duplicate_row_types = {
                row_type: table_ids
                for row_type, table_ids in row_type_tables.items()
                if len(table_ids) > 1
            }
            if duplicate_row_types:
                details = "; ".join(
                    f"{row_type}: {', '.join(map(str, table_ids))}"
                    for row_type, table_ids in duplicate_row_types.items()
                )
                return (
                    "Error: DwC-A can include only one prepared extension table per row type. "
                    f"Combine the affected rows into one table: {details}."
                )

            invalid_extension_ids = [
                table_id for table_id in extension_table_ids if table_id not in tables
            ]
            if invalid_extension_ids:
                return self._unknown_table_error(invalid_extension_ids, tables.values())

            if self.core_table_id in extension_table_ids:
                return (
                    f"Error: Table {self.core_table_id} was provided as both the core and an extension. "
                    "Please assign different tables to extensions."
                )

            extension_payload = []
            for assignment in extension_assignments:
                table_id = assignment.table_id
                extension_type = assignment.extension_type
                if extension_type not in EXTENSION_SCHEMAS:
                    return (
                        f"Error: Unsupported extension type '{extension_type}'. "
                        f"Supported types: {', '.join(sorted(e.value for e in DarwinCoreExtensionType))}."
                    )
                extension_df = tables[table_id].df
                matching_columns = [
                    column
                    for column in extension_df.columns
                    if str(column).casefold() == assignment.core_id_column.casefold()
                ]
                if not matching_columns:
                    return (
                        f"Error: Extension table {table_id} has no core ID column "
                        f"'{assignment.core_id_column}'. Available columns: "
                        + ", ".join(map(str, extension_df.columns))
                    )
                extension_payload.append(
                    (extension_df, extension_type, str(matching_columns[0]))
                )

            core_df = core_table.df.copy()
            additional_files = []

            # DNA Derived Data comes straight from the DwC-DP, so no agent-built table competes with it.
            dna_note = ""
            resources, resource_errors = _dwc_dp_resources_from_mapping(dataset, None)
            concept_note = ""
            if self.core_type == DarwinCoreCoreType.TAXON and not resource_errors:
                filled = fill_concept_ids(core_df, resources)
                if filled:
                    concept_note = f"\nPreserved reviewed taxon links in taxonConceptID for {filled:,} core rows."
            analyses = resources.get("nucleotide-analysis")
            if analyses is not None and not analyses.empty:
                agent_dna_tables = [
                    assignment.table_id
                    for assignment in extension_assignments
                    if assignment.extension_type == DarwinCoreExtensionType.DNA_DERIVED_DATA
                ]
                if agent_dna_tables:
                    return (
                        "Error: ChatIPT builds the DNA Derived Data extension itself from the DwC-DP "
                        "nucleotide-analysis, nucleotide-sequence and molecular-protocol resources and "
                        "their links. Remove table(s) "
                        f"{', '.join(map(str, agent_dna_tables))} from extension_tables and retry. "
                        "Put any DNA facts missing from the extension into those DwC-DP resources, "
                        "not into a projection table."
                    )
                if resource_errors:
                    return "Error: " + " ".join(resource_errors)
                columns = {str(column).casefold(): column for column in core_df.columns}
                core_id_column = CORE_SCHEMAS[self.core_type].core_id_column
                id_column = columns.get(str(core_id_column).casefold()) or columns.get("id")
                core_ids = (
                    set(core_df[id_column].astype("string").fillna("").str.strip())
                    if id_column is not None else set()
                )
                dna_rows, dna_report = dna_projection.dna_derived_data(resources, self.core_type, core_ids)
                if dna_rows is not None:
                    extension_payload.append((
                        dna_rows,
                        DarwinCoreExtensionType.DNA_DERIVED_DATA,
                        dna_projection.CORE_ID_COLUMN,
                    ))
                dna_note = "\n" + dna_projection.describe(dna_report)

            if self.core_type in (DarwinCoreCoreType.OCCURRENCE, DarwinCoreCoreType.TAXON):
                # Tree-to-record matching is handled by the "Phylogenetic tree linking" task;
                # the archive only carries the tree files.
                additional_files = self._tree_files(dataset)

            dwca_url = self._upload(dataset, tables, core_df, extension_payload, additional_files)
            return f'DwCA successfully created and uploaded: {dwca_url}{dna_note}{concept_note}'
        except DwcaExtensionLinkError as e:
            assignments = self.extension_tables or []
            table_issues = []
            for issue in e.issues:
                issue_payload = dict(issue)
                extension_index = issue_payload.pop("extension_index")
                if extension_index < len(assignments):
                    issue_payload["table_id"] = assignments[extension_index].table_id
                table_issues.append(issue_payload)

            return json.dumps({
                "status": "correction_required",
                "error_code": "dwca_extension_link_validation_failed",
                "message": (
                    "The DwC-A archive was not uploaded because one or more extension "
                    "tables do not link to the selected core identifier. Rebuild every "
                    "listed temporary projection table and retry UploadDwCA."
                ),
                "core_table_id": self.core_table_id,
                "core_identifier_column": e.core_id_column,
                "extension_tables": table_issues,
                "required_action": (
                    "Resolve each extension row through the validated DwC-DP graph: follow "
                    "its foreign key to the referenced core primary key, then copy the selected "
                    "core's public identifier into `_coreid`. Do not copy DwC-DP `_pk` or `_fk` "
                    "values directly. Check join cardinality, unmatched rows, blank links, and "
                    "row-count preservation for every listed table before retrying."
                ),
            }, indent=2)
        except (EmlExportError, DwcaPreflightError) as e:
            return f"Error: {e}"
        except Exception as e:
            import traceback
            error_msg = (
                f"🚨 UploadDwCA Tool Error (agent_tools.py):\n"
                f"Agent ID: {self.agent_id}\n"
                f"Core Table ID: {self.core_table_id}\n"
                f"Core Type: {self.core_type}\n"
                f"Extension Tables: {self.extension_tables}\n"
                f"Error: {str(e)}\n"
                f"Error type: {type(e).__name__}\n\n"
                f"Traceback:\n{traceback.format_exc()}"
            )
            discord_bot.send_discord_message(error_msg)
            return repr(e)[:2000]


def _download_chatipt_archive(url, local_path):
    """Download a ChatIPT DwC-A from configured storage to local_path."""
    uri = os.getenv("MINIO_URI", "")
    bucket = os.getenv("MINIO_BUCKET", "")
    folder = os.getenv("MINIO_BUCKET_FOLDER", "").strip("/")
    prefix = f"https://{uri}/{bucket}/{folder}/"
    url = url or ""
    name = url.removeprefix(prefix) if url.startswith(prefix) else ""
    if not re.fullmatch(r"output-\d{4}-\d{2}-\d{2}-\d{6}-\d{6}\.zip", name):
        raise ValueError("The current DwC-A is missing or is not a ChatIPT archive in configured storage.")

    client = Minio(
        uri,
        access_key=os.getenv("MINIO_ACCESS_KEY"),
        secret_key=os.getenv("MINIO_SECRET_KEY"),
    )
    client.fget_object(bucket, f"{folder}/{name}", str(local_path))


def inspect_publication_artifacts(dataset):
    """Summarize the current DwC-A, EML, table counts, and GBIF validator issues."""
    url = dataset.dwca_url or ""
    with tempfile.TemporaryDirectory() as temp_dir:
        local_path = Path(temp_dir) / "archive.zip"
        _download_chatipt_archive(url, local_path)
        report = inspect_dwca_archive(local_path)

    intended_temporal = (dataset.eml or {}).get("temporal_scope")
    if intended_temporal and not report["eml"].get("temporal_coverage"):
        report["preflight"]["valid"] = False
        report["preflight"]["errors"].append(
            "The saved temporal_scope is absent from the exported EML. "
            "Use an exportable date range and rebuild the archive."
        )

    for field in ("description", "methodology"):
        value = report["eml"].get(field)
        if value:
            report["eml"][f"{field}_length"] = len(value)
            report["eml"][field] = value[:600]

    report["source_tables"] = [
        {
            "file": user_file.filename,
            "tables": [
                {"name": table.get("name"), "row_count": table.get("row_count")}
                for table in (user_file.source_manifest or {}).get("tables", [])
            ],
        }
        for user_file in dataset.user_files.all()
    ]
    report["dwc_dp_tables"] = [
        {"name": table.title, "row_count": table.row_count}
        for table in dataset.table_set.filter(title__in=PACKAGE_TABLE_NAMES)
    ]
    validation = dataset.dwca_validation or {}
    report["gbif_validation"] = {
        "status": validation.get("status", "NOT_RUN"),
        **({"message": validation.get("message")} if validation.get("status") == GBIF_NOT_APPLICABLE_STATUS else {}),
        "current_archive": validation.get("url") == url,
        "key": validation.get("key"),
        "indexable": (validation.get("metrics") or {}).get("indexeable"),
        "issues": [
            {
                "file": file.get("fileName"),
                "codes": [
                    {"code": issue.get("issue"), "count": issue.get("count")}
                    for issue in (file.get("issues") or [])
                ],
            }
            for file in (validation.get("metrics") or {}).get("files", [])
            if file.get("issues")
        ],
    }
    return report


class InspectPublicationArtifacts(OpenAIBaseModel):
    """Summarize the current DwC-A, EML, table counts, and GBIF validator issues."""

    agent_id: PositiveInt = Field(...)

    def run(self):
        from api.models import Agent

        try:
            dataset = Agent.objects.select_related("dataset").get(id=self.agent_id).dataset
            return json.dumps(inspect_publication_artifacts(dataset), ensure_ascii=False)
        except ValueError as exc:
            return f"Error: {exc}"
        except Exception as exc:
            return f"Error: Could not inspect the current publication archive: {exc}"


class PublishToGBIF(OpenAIBaseModel):
    """
    Registers an existing DwCA (previously uploaded with UploadDwCA) with the GBIF API.
    Returns the GBIF dataset URL on success.
    """
    agent_id: PositiveInt = Field(...)

    def run(self):
        from api.models import Agent, Dataset, Task
        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            if agent.task.name not in {
                Task.FINAL_PUBLICATION_TASK,
                Task.MAINTENANCE_TASK,
            }:
                return (
                    "Error: GBIF publication is available only in the final publication task."
                )
            from api.taxon_matching import open_review_error

            review_error = open_review_error(agent, "publish")
            if review_error:
                return review_error
            quality_gate_complete = dataset.agent_set.filter(
                task__name=Task.PREPUBLICATION_QUALITY_TASK,
                completed_at__isnull=False,
            ).exists()
            if (
                not quality_gate_complete
                and dataset.workflow_type != Dataset.WorkflowType.DWCA_CONVERSION
            ):
                gate_agent = dataset.agent_set.filter(
                    task__name=Task.PREPUBLICATION_QUALITY_TASK,
                    completed_at__isnull=True,
                ).first()
                if gate_agent is None and dataset.has_current_dwca_validation:
                    with transaction.atomic():
                        Dataset.objects.select_for_update().get(pk=dataset.pk)
                        gate_agent = dataset.agent_set.filter(
                            task__name=Task.PREPUBLICATION_QUALITY_TASK,
                        ).first()
                        if gate_agent is None:
                            gate_task = Task.objects.filter(
                                name=Task.PREPUBLICATION_QUALITY_TASK,
                            ).first()
                            if gate_task is not None:
                                gate_agent = gate_task.create_agent_with_system_messages(dataset)
                        if gate_agent is not None and gate_agent.completed_at is None:
                            from api.agent_turns import queue_agent_turn

                            transaction.on_commit(
                                lambda: queue_agent_turn(gate_agent)
                            )
                if gate_agent is not None and gate_agent.completed_at is None:
                    return (
                        "The pre-publication quality gate runs next. Follow its review in this dataset's chat "
                        "and answer any questions it raises. Once it completes, "
                        "publication can be retried without rebuilding the unchanged archive."
                    )
                return (
                    "Error: Cannot publish until the pre-publication quality gate has completed. "
                    "Please contact support if no quality review appears in this dataset's chat."
                )
            if not quality_gate_complete:
                return "Error: Conversion datasets cannot be published through the publication workflow."
            if not dataset.has_complete_source_coverage:
                return (
                    "Error: Cannot publish until the current source coverage report ends with "
                    f"`{dataset.SOURCE_COVERAGE_MARKER}`."
                )
            if not dataset.has_current_dwca_validation:
                return (
                    "Error: Cannot publish because the current DwC-A has not passed GBIF validation."
                )
            if not dataset.dwca_url:
                error_msg = 'Error: Dataset has no DwCA URL. Please run UploadDwCA first.'
                # Notify developers of missing DwCA URL for publishing
                discord_bot.send_discord_message(f"⚠️ Publishing Error: {error_msg}\nDataset: {dataset.name if hasattr(dataset, 'name') else 'Unknown'}\nAgent ID: {self.agent_id}")
                return error_msg

            core_type_map = {
                Dataset.DWCCore.OCCURRENCE: DarwinCoreCoreType.OCCURRENCE,
                Dataset.DWCCore.EVENT: DarwinCoreCoreType.EVENT,
                Dataset.DWCCore.TAXONOMY: DarwinCoreCoreType.TAXON,
            }
            core_type = core_type_map.get(dataset.dwc_core)
            if core_type is None:
                raise ValueError(
                    "Dataset has no supported Darwin Core archive core. "
                    "Create the DwC-A again before publishing to GBIF."
                )

            gbif_url = register_dataset_and_endpoint(
                dataset.title,
                dataset.description,
                dataset.dwca_url,
                (dataset.eml or {}).get("license", "CC BY 4.0"),
                core_type=core_type,
            )
            dataset.gbif_url = gbif_url
            dataset.published_at = timezone.now()
            dataset.save()

            # If this is NOT the final task, automatically mark complete and advance.
            # For the final task (e.g., Data maintenance), keep the conversation open.
            last_task = Task.objects.last()
            if agent.task_id != (last_task.id if last_task else None):
                agent.completed_at = timezone.now()
                agent.save()
                # The turn worker starts the next task once this turn finishes.

            return f'Successfully registered dataset with GBIF. URL: {gbif_url}'
        except Exception as e:
            return repr(e)[:2000]


GBIF_TERMINAL_STATUSES = ('SUCCEEDED', 'FAILED', 'FINISHED')
# Recorded instead of a GBIF result for an archive without occurrence records; see gbif_not_applicable.
GBIF_NOT_APPLICABLE_STATUS = 'NOT_APPLICABLE'
_DWC_EVENT_ROW_TYPE = 'http://rs.tdwg.org/dwc/terms/Event'
_DWC_OCCURRENCE_ROW_TYPE = 'http://rs.tdwg.org/dwc/terms/Occurrence'
GBIF_NOT_APPLICABLE_MESSAGE = (
    'GBIF validation does not apply to this archive: it has an Event core and no Occurrence extension, '
    'so it contains no occurrence records. ChatIPT does not submit such archives to the GBIF validator, '
    'which reads their files and then stops at its occurrence step without a result. This counts as the '
    'GBIF check for this archive: the quality gate can complete without an indexable GBIF result, and '
    "ChatIPT's own DwC-DP and archive checks still apply. Tell the user plainly that, if published, the "
    'dataset is registered on GBIF with its metadata, but no occurrence records from it will appear on GBIF.'
)
# GBIF stops an aborted run without a result. The archive is submitted once more;
# a second abort is reported instead of resubmitted indefinitely.
GBIF_ABORTED_STATUS = 'ABORTED'


def _archive_row_types(url):
    """The rowTypes declared in a ChatIPT archive's meta.xml: {'core': one rowType or None, 'extensions': [...]}."""
    with tempfile.TemporaryDirectory() as temp_dir:
        local_path = Path(temp_dir) / "archive.zip"
        _download_chatipt_archive(url, local_path)
        with zipfile.ZipFile(local_path) as archive:
            meta = ET.fromstring(archive.read("meta.xml"))
    tables = {"core": [], "extension": []}
    for table in meta:
        kind = table.tag.rsplit("}", 1)[-1]
        if kind in tables:
            tables[kind].append(table.attrib.get("rowType"))
    return {
        "core": tables["core"][0] if len(tables["core"]) == 1 else None,
        "extensions": tables["extension"],
    }


def dwca_row_types(dataset, url):
    """Row types of the archive at url, read from it once and kept on the dataset."""
    recorded = dataset.dwca_row_types or {}
    if recorded.get("url") == url:
        return recorded
    row_types = {"url": url, **_archive_row_types(url)}
    dataset.dwca_row_types = row_types
    dataset.save(update_fields=["dwca_row_types"])
    return row_types


def gbif_not_applicable(dataset, url):
    """Record and return a NOT_APPLICABLE validation when the archive at url has no occurrence records.

    GBIF's validator interprets occurrence records and checklists. Given an Event core without an
    Occurrence extension it reads the files, then stops at its occurrence step until it aborts the run
    (dataset 598), so such archives are not submitted. Any other archive, including one whose row types
    cannot be read, is submitted as before.
    """
    try:
        row_types = dwca_row_types(dataset, url)
    except Exception as exc:
        print(f"Could not read the row types of {url}; submitting it to GBIF: {exc!r}")
        return None
    if row_types.get("core") != _DWC_EVENT_ROW_TYPE or _DWC_OCCURRENCE_ROW_TYPE in row_types.get("extensions", []):
        return None
    record = {
        'url': url,
        'status': GBIF_NOT_APPLICABLE_STATUS,
        'core_row_type': row_types['core'],
        'extension_row_types': row_types['extensions'],
        'checked_at': timezone.now().isoformat(),
        'message': GBIF_NOT_APPLICABLE_MESSAGE,
    }
    dataset.dwca_validation = record
    dataset.save(update_fields=['dwca_validation'])
    return record


def _gbif_auth():
    return HTTPBasicAuth(os.getenv('GBIF_USER'), os.getenv('GBIF_PASSWORD'))


def _gbif_recheck_seconds():
    return max(int(getattr(settings, 'GBIF_VALIDATION_RECHECK_SECONDS', 60)), 1)


def _gbif_max_wait_seconds():
    return max(int(getattr(settings, 'GBIF_VALIDATION_MAX_WAIT_SECONDS', 3 * 60 * 60)), 1)


def _gbif_queued_alert_seconds():
    return max(int(getattr(settings, 'GBIF_QUEUED_ALERT_SECONDS', 30 * 60)), 1)


def track_gbif_queue(record, dataset_id, archive):
    """Alert developers once when GBIF keeps a validation QUEUED too long.

    GBIF normally starts a validation within about a minute, so a long QUEUED status
    suggests its validator is stuck; a developer then decides whether to pause ChatIPT
    (api.gbif_pause). Updates `record` and returns True when it changed.
    """
    if record.get('status') != 'QUEUED':
        return bool(record.pop('queued_since', None))
    if not record.get('queued_since'):
        record['queued_since'] = timezone.now().isoformat()
        return True
    queued = (timezone.now() - datetime.datetime.fromisoformat(record['queued_since'])).total_seconds()
    if record.get('queued_alert_sent') or queued < _gbif_queued_alert_seconds():
        return False
    # Not marked sent unless Discord accepted it, so a failed alert is retried at the next check.
    record['queued_alert_sent'] = bool(discord_bot.send_discord_message(
        f"⚠️ GBIF has kept validation {record.get('key')} of dataset {dataset_id}'s {archive} QUEUED for "
        f"{int(queued // 60)} minutes; it normally starts within a minute. If GBIF's validator is stuck, "
        "pause ChatIPT with `python manage.py gbif_pause on` or in Django admin under GBIF outages."
    ))
    return record['queued_alert_sent']


class GbifSubmissionError(RuntimeError):
    pass


def submit_gbif_validation(archive_url):
    """Submit an archive URL to the GBIF validator and return the validation key."""
    # The validator expects the URL as the multipart/form-data field "fileUrl".
    response = requests.post(
        'https://api.gbif.org/v1/validation/url',
        auth=_gbif_auth(),
        headers={'Accept': 'application/json'},
        files={'fileUrl': (None, archive_url)},
        timeout=30,
    )
    if response.status_code not in (200, 201, 202):
        raise GbifSubmissionError(
            f'Validator submission failed. Status: {response.status_code}, Body: {response.text}'
        )
    key = response.json().get('key')
    if not key:
        raise GbifSubmissionError(f'Validator response did not contain a key: {response.text}')
    return key


def get_gbif_validation(key):
    resp = requests.get(f'https://api.gbif.org/v1/validation/{key}', auth=_gbif_auth(), timeout=30)
    if resp.status_code != 200:
        raise requests.HTTPError(f'Status fetch failed with {resp.status_code}')
    return resp.json()


def _fetch_gbif_validation(dataset, key, validation_url):
    """One status request; saves and returns the current validation payload."""
    validation = {**get_gbif_validation(key), 'url': validation_url, 'key': key}
    previous = dataset.dwca_validation or {}
    if previous.get('key') == key:
        for field in ('submitted_at', 'aborted_keys', 'queued_since', 'queued_alert_sent'):
            if previous.get(field):
                validation[field] = previous[field]
    track_gbif_queue(validation, dataset.id, 'DwC-A')
    dataset.dwca_validation = validation
    dataset.save(update_fields=['dwca_validation'])
    return validation


def resubmit_aborted_gbif_validation(dataset, aborted):
    """Submit the archive again after GBIF aborted it; None once a resubmission was aborted too.

    Returns the NOT_APPLICABLE record instead when the archive has no occurrence records.
    """
    not_applicable = gbif_not_applicable(dataset, aborted['url'])
    if not_applicable:
        return not_applicable
    if aborted.get('aborted_keys'):
        return None
    key = submit_gbif_validation(aborted['url'])
    validation = {
        'url': aborted['url'],
        'key': key,
        'status': 'RUNNING',
        'submitted_at': timezone.now().isoformat(),
        'aborted_keys': [aborted['key']],
    }
    dataset.dwca_validation = validation
    dataset.save(update_fields=['dwca_validation'])
    return validation


def gbif_repeated_abort_note(validation):
    keys = ', '.join([*validation.get('aborted_keys', []), validation.get('key', '')])
    return (
        f'GBIF aborted validating the current DwC-A twice without a result (validation keys {keys}), '
        'so ChatIPT did not resubmit it again. Tell the user the GBIF validator could not process '
        'this archive; call ValidateDwCA without validation_key to try once more.'
    )


def gbif_resubmission_note(validation):
    """Why a resubmitted run's key differs from the aborted one; '' for a first submission."""
    aborted = validation.get('aborted_keys')
    if not aborted:
        return ''
    return (
        f" GBIF aborted the earlier validation of this archive ({', '.join(aborted)}) without a result, "
        f"so ChatIPT submitted it again as {validation.get('key')}; use this key from now on."
    )


def _gbif_aborted_result(dataset, validation):
    """Tool result for an aborted run: waiting on a resubmission, or the repeated abort."""
    try:
        resubmitted = resubmit_aborted_gbif_validation(dataset, validation)
    except Exception as e:
        from api import gbif_pause

        if gbif_pause.is_paused():
            # Recheck the aborted key once the GBIF outage ends; it is resubmitted then.
            return json.dumps(_gbif_waiting_payload(
                validation.get('key'), validation.get('url'), validation, timezone.now().isoformat(),
            ))
        message = f'GBIF aborted this validation and resubmitting the archive failed: {repr(e)[:500]}'
    else:
        if resubmitted and resubmitted['status'] == GBIF_NOT_APPLICABLE_STATUS:
            return json.dumps(resubmitted)
        if resubmitted:
            return json.dumps(_gbif_waiting_payload(
                resubmitted['key'], resubmitted['url'], resubmitted, timezone.now().isoformat(),
            ))
        message = gbif_repeated_abort_note(validation)
    return json.dumps({
        'status': GBIF_ABORTED_STATUS,
        'message': message,
        'validation_key': validation.get('key'),
        'url': validation.get('url'),
    })


def _gbif_waiting_payload(key, validation_url, last_payload, waiting_since, failed_checks=0):
    payload = {
        'status': 'RUNNING',
        'message': (
            'GBIF is still validating this archive. ChatIPT keeps checking and will replace '
            'this result with the finished validation automatically; do not call ValidateDwCA '
            'again for this archive.' + gbif_resubmission_note(last_payload or {})
        ),
        'validation_key': key,
        'url': validation_url,
        'last_seen_status': (last_payload or {}).get('status'),
        'waiting_since': waiting_since,
        'failed_checks': failed_checks,
        'next_recheck_at': (
            timezone.now() + datetime.timedelta(seconds=_gbif_recheck_seconds())
        ).isoformat(),
    }
    if (last_payload or {}).get('aborted_keys'):
        payload['aborted_keys'] = last_payload['aborted_keys']
    return payload


def refresh_gbif_validation(dataset, waiting):
    """Server-side recheck of a waiting validation, with no model turn.

    Returns the tool-result text that should replace the waiting payload: the
    finished validation, a new waiting payload, or an explanation the agent
    must act on.
    """
    key = waiting.get('validation_key')
    validation_url = waiting.get('url')
    saved = dataset.dwca_validation or {}
    if saved.get('key') != key or dataset.dwca_url != validation_url:
        return json.dumps({
            'status': 'SUPERSEDED',
            'message': (
                'This validation belongs to an archive that is no longer the current DwC-A. '
                'Call ValidateDwCA for the current archive if it still needs validation.'
            ),
            'validation_key': key,
            'url': validation_url,
        })
    not_applicable = gbif_not_applicable(dataset, validation_url)
    if not_applicable:
        return json.dumps(not_applicable)
    waiting_since = waiting.get('waiting_since') or timezone.now().isoformat()
    failed_checks = int(waiting.get('failed_checks') or 0)
    try:
        validation = _fetch_gbif_validation(dataset, key, validation_url)
    except Exception as e:
        from api import gbif_pause

        if gbif_pause.is_paused():
            # GBIF being down is why ChatIPT paused; keep waiting rather than failing.
            return json.dumps(_gbif_waiting_payload(key, validation_url, saved, waiting_since, failed_checks))
        failed_checks += 1
        if failed_checks >= 5:
            return json.dumps({
                'status': 'CHECK_FAILED',
                'message': f'Checking the GBIF validator failed repeatedly: {repr(e)[:500]}',
                'validation_key': key,
                'url': validation_url,
            })
        return json.dumps(_gbif_waiting_payload(key, validation_url, saved, waiting_since, failed_checks))
    if validation.get('status') == GBIF_ABORTED_STATUS:
        return _gbif_aborted_result(dataset, validation)
    if validation.get('status') in GBIF_TERMINAL_STATUSES:
        return json.dumps(validation)
    from api import gbif_pause

    # Time ChatIPT spent paused for a GBIF outage does not count towards the limit.
    started = datetime.datetime.fromisoformat(waiting_since)
    if gbif_pause.active_seconds_since(started) >= _gbif_max_wait_seconds():
        timed_out = {
            'status': 'TIMED_OUT',
            'message': (
                f'GBIF has not finished validating this archive after {_gbif_max_wait_seconds() // 60} '
                'minutes. Tell the user validation is delayed; call ValidateDwCA with this '
                'validation_key later to resume waiting.' + gbif_resubmission_note(validation)
            ),
            'validation_key': key,
            'url': validation_url,
            'last_seen_status': validation.get('status'),
        }
        if validation.get('aborted_keys'):
            timed_out['aborted_keys'] = validation['aborted_keys']
        return json.dumps(timed_out)
    return json.dumps(_gbif_waiting_payload(key, validation_url, validation, waiting_since))


class ValidateDwCA(OpenAIBaseModel):
    """
    Submits the dataset's current DwC-A to the GBIF validator and returns the finished validation.

    GBIF validation often takes over 10 minutes. Call this once per archive, as the only tool call
    in that turn: ChatIPT waits for GBIF and delivers the finished result as this call's output.
    """
    agent_id: PositiveInt = Field(...)
    validation_key: Optional[str] = Field(
        None,
        description="Optional existing GBIF validator key to resume polling instead of creating a new job.",
    )
    archive_url: Optional[str] = Field(
        None,
        description=(
            "Exact URL of an already uploaded ChatIPT DwC-A when the dataset's saved DwC-A URL "
            "was lost during temporary-table cleanup. This starts a fresh validation of that archive."
        ),
    )
    core_type: Optional[DarwinCoreCoreType] = Field(
        None,
        description="Required with archive_url to restore the archive's known core type.",
    )

    def _restore_archive(self, dataset, url):
        """Make a recovered archive the dataset's current DwC-A again; returns the changed fields."""
        from api.models import Dataset

        dataset.dwca_url = url
        dataset.dwc_core = {
            DarwinCoreCoreType.OCCURRENCE: Dataset.DWCCore.OCCURRENCE,
            DarwinCoreCoreType.EVENT: Dataset.DWCCore.EVENT,
            DarwinCoreCoreType.TAXON: Dataset.DWCCore.TAXONOMY,
        }[self.core_type]
        return ['dwca_url', 'dwc_core']

    def run(self):
        from api.models import Agent

        try:
            agent = Agent.objects.get(id=self.agent_id)
            dataset = agent.dataset
            recovering_archive = bool(self.archive_url and not dataset.dwca_url)
            if self.archive_url and dataset.dwca_url and self.archive_url != dataset.dwca_url:
                return 'Error: An existing current DwC-A URL cannot be replaced by validation.'
            if recovering_archive:
                from api.models import Dataset, Task
                from urllib.parse import urlparse

                if agent.task.name != Task.PREPUBLICATION_QUALITY_TASK:
                    return 'Error: Archive URL recovery is available only in the quality gate.'
                if self.validation_key:
                    return 'Error: Recover the archive with a fresh validation, without validation_key.'
                if self.core_type is None:
                    return 'Error: core_type is required to recover an existing archive.'
                prefix = (
                    f"https://{os.getenv('MINIO_URI')}/{os.getenv('MINIO_BUCKET')}/"
                    f"{os.getenv('MINIO_BUCKET_FOLDER')}/"
                )
                parsed = urlparse(self.archive_url)
                if (
                    not self.archive_url.startswith(prefix)
                    or not re.fullmatch(
                        r'output-\d{4}-\d{2}-\d{2}-\d{6}-\d{6}\.zip',
                        parsed.path.rsplit('/', 1)[-1],
                    )
                    or parsed.query or parsed.fragment
                ):
                    return 'Error: archive_url must be a ChatIPT DwC-A ZIP in configured storage.'
            if not dataset.dwca_url:
                if not recovering_archive:
                    return 'Error: No DwCA URL found. Run UploadDwCA first or recover an existing archive.'
            key = self.validation_key
            validation_url = self.archive_url if recovering_archive else dataset.dwca_url
            not_applicable = gbif_not_applicable(dataset, validation_url)
            if not_applicable:
                if recovering_archive:
                    dataset.save(update_fields=self._restore_archive(dataset, validation_url))
                return json.dumps(not_applicable)
            if key:
                saved_validation = dataset.dwca_validation or {}
                if (
                    saved_validation.get('key') != key
                    or saved_validation.get('url') != validation_url
                ):
                    return (
                        'Error: This validator key does not belong to the current DwC-A. '
                        'Start a new validation without validation_key.'
                    )
            else:
                try:
                    key = submit_gbif_validation(validation_url)
                except GbifSubmissionError as exc:
                    discord_bot.send_discord_message(f"🚨 GBIF Validator Error: {exc}\nAgent ID: {self.agent_id}")
                    return str(exc)
                dataset.dwca_validation = {
                    'url': validation_url,
                    'key': key,
                    'status': 'RUNNING',
                    'submitted_at': timezone.now().isoformat(),
                }
                update_fields = ['dwca_validation']
                if recovering_archive:
                    update_fields.extend(self._restore_archive(dataset, validation_url))
                dataset.save(update_fields=update_fields)

            validation = _fetch_gbif_validation(dataset, key, validation_url)
            if validation.get('status') == GBIF_ABORTED_STATUS:
                return _gbif_aborted_result(dataset, validation)
            if validation.get('status') in GBIF_TERMINAL_STATUSES:
                return json.dumps(validation)
            # Agent.next_message rechecks this payload server-side, so waiting on
            # GBIF costs no model turns.
            return json.dumps(_gbif_waiting_payload(
                key, validation_url, validation, timezone.now().isoformat(),
            ))

        except Exception as e:
            error_msg = repr(e)[:2000]
            # Notify developers of general validation error
            discord_bot.send_discord_message(f"❌ GBIF Validator Exception: {error_msg}\nAgent ID: {self.agent_id}")
            return error_msg


class SendDiscordMessage(OpenAIBaseModel):
    """
    Send a message to developers via Discord webhook when errors or important events occur.
    This tool should be used to notify developers of validation failures, critical errors, 
    or other issues that require attention during dataset processing.
    """
    message: str = Field(..., description="The message to send to developers")
    urgent: bool = Field(False, description="Whether this is an urgent message that needs immediate attention")

    def run(self):
        try:
            # Format the message with context if urgent
            formatted_message = self.message
            if self.urgent:
                formatted_message = f"🚨 **URGENT** 🚨\n{self.message}"
            
            # Use the existing Discord bot functionality
            discord_bot.send_discord_message(formatted_message)
            return "Message sent successfully to developers via Discord"
        
        except Exception as e:
            return f"Failed to send Discord message: {repr(e)}"


class LogBugWithDeveloper(OpenAIBaseModel):
    """
    Log a bug report for the developer in Discord
    Use this when a tool or workflow behaves unexpectedly and needs developer intervention.
    """

    message: str = Field(..., description="Short bug summary describing what failed.")
    agent_id: Optional[PositiveInt] = Field(
        default=None,
        description="Optional current agent ID for debugging context.",
    )
    urgent: bool = Field(
        default=False,
        description="Set to true if this bug blocks the current user flow.",
    )
    context: Optional[str] = Field(
        default=None,
        description="Optional extra technical details, e.g. stack trace or reproduction steps.",
    )

    def run(self):
        try:
            developer_mention = discord_bot.get_developer_mention()
            developer_user_id = discord_bot.get_developer_user_id()

            header = f"{developer_mention} Bug report from agent"
            if self.urgent:
                header = f"{developer_mention} 🚨 **URGENT BUG REPORT**"

            lines = [header]
            if self.agent_id is not None:
                lines.append(f"Agent ID: {self.agent_id}")
            lines.append(f"Message: {self.message}")
            if self.context:
                lines.append(f"Context: {self.context}")

            allowed_mentions = None
            if developer_user_id:
                allowed_mentions = {"parse": [], "users": [developer_user_id]}

            formatted_message = "\n".join(lines)
            if allowed_mentions is None:
                discord_bot.send_discord_message(formatted_message)
            else:
                discord_bot.send_discord_message(formatted_message, allowed_mentions=allowed_mentions)
            return "Bug report sent to developers via Discord (tagged @_rkian)."
        except Exception as e:
            return f"Failed to log bug with developer: {repr(e)}"
