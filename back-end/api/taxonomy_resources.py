"""ChatIPT taxonomy resources: checklist tables carried alongside DwC-DP tables.

DwC-DP 1.0 has no table for a taxon or name usage, so a checklist (accepted names, synonyms,
vernacular names, distributions...) has no standard home. The TDWG guide (section 3.2.3) lets a
package carry other resources whose names are not reserved table names. These resources are those:
one name-usage table shaped as a Darwin Core Taxon core row, and one table per GBIF Taxon extension.
Their fields are generated from the same pinned core and extension definitions the DwC-A projection
uses, so no parallel term list is maintained, plus ChatIPT keys that make the links enforceable.

A package holding only these resources is exported with the generic Data Package profile and called
a taxonomy data package; mixed with standard tables it keeps the DwC-DP profile. The archive
conversion workflow's lossless `taxonomy-taxon` / `taxonomy-extension-N` tables (dwca_taxon.py) are a
different, verbatim contract and deliberately use other names.
"""
from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping

import pandas as pd

from api.dwc_dp_specs import RESERVED_TABLE_NAMES, DwcDpTableSpec, normalize_resource_name
from api.dwc_specs import CORE_SCHEMAS, EXTENSION_SCHEMAS, DarwinCoreCoreType, DarwinCoreExtensionType

_TEMPLATES_ROOT = Path(__file__).resolve().parent / "templates"
_DCTERMS = "{http://purl.org/dc/terms/}"

# Bump when the generated schemas change without a change to the pinned XML files.
SCHEMA_VERSION = 2

NAME_USAGE = "taxonomy-name-usage"
NAME_USAGE_PK = "nameUsage_pk"
NAME_USAGE_FK = "nameUsage_fk"
VERBATIM_NAME = "verbatimScientificName"
SOURCE_LOCATION = "sourceLocation"
# Local links between name usages, each beside the Darwin Core term that holds a supplied identifier.
NAME_USAGE_LINKS = {
    "parentNameUsage_fk": "parentNameUsageID",
    "acceptedNameUsage_fk": "acceptedNameUsageID",
    "originalNameUsage_fk": "originalNameUsageID",
}
_LINK_ROLES = {
    "parentNameUsage_fk": "the direct, most proximate higher-rank parent",
    "acceptedNameUsage_fk": "the accepted (botanical) or valid (zoological) name",
    "originalNameUsage_fk": "the name usage in which this name was originally established (basionym or basonym)",
}

EXTENSION_RESOURCES: Dict[str, DarwinCoreExtensionType] = {
    "taxonomy-vernacular-name": DarwinCoreExtensionType.VERNACULAR_NAME,
    "taxonomy-distribution": DarwinCoreExtensionType.DISTRIBUTION,
    "taxonomy-reference": DarwinCoreExtensionType.REFERENCES,
    "taxonomy-types-and-specimen": DarwinCoreExtensionType.TYPES_AND_SPECIMEN,
    "taxonomy-species-profile": DarwinCoreExtensionType.SPECIES_PROFILE,
    "taxonomy-description": DarwinCoreExtensionType.DESCRIPTION,
    "taxonomy-identifier": DarwinCoreExtensionType.IDENTIFIER,
    "taxonomy-multimedia": DarwinCoreExtensionType.MULTIMEDIA,
    "taxonomy-measurement-or-fact": DarwinCoreExtensionType.MEASUREMENT_OR_FACT,
}

TAXONOMY_PACKAGE_TYPE = "taxonomy-data-package"


def _xml_root(local_filename: str) -> ET.Element:
    return ET.parse(_TEMPLATES_ROOT / local_filename).getroot()


def _title(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).replace("_", " ").strip().capitalize()


def _term_fields(root: ET.Element) -> list[Dict[str, Any]]:
    """Every registered term of a core or extension definition, typed as text.

    Registered types are not copied: `modified` declares a date but documents timestamps and
    intervals, and DwC-DP itself keeps terms such as namePublishedInYear as strings.
    """
    fields: Dict[str, Dict[str, Any]] = {}
    for element in root:
        if element.tag.rsplit("}", 1)[-1] != "property" or not element.attrib.get("name"):
            continue
        name = element.attrib["name"]
        if name in fields:
            continue
        descriptor: Dict[str, Any] = {
            "name": name,
            "title": element.attrib.get("label") or _title(name),
            "description": element.attrib.get(f"{_DCTERMS}description", ""),
            "type": "string",
            "dcterms:isVersionOf": element.attrib.get("qualName", ""),
        }
        if element.attrib.get("comments"):
            descriptor["notes"] = element.attrib["comments"]
        if element.attrib.get("examples"):
            descriptor["examples"] = element.attrib["examples"]
        if element.attrib.get("thesaurus"):
            descriptor["vocabulary"] = element.attrib["thesaurus"]
        if element.attrib.get("required") == "true":
            descriptor["constraints"] = {"required": True}
        fields[name] = descriptor
    return list(fields.values())


def _source_location_field() -> Dict[str, Any]:
    """Where a row came from in the upload, so extraction from free text can be traced and checked.

    A ChatIPT field with no Darwin Core term: it stays in the package and is not published in the archive.
    Without it, agents put line references into terms such as `source`, which GBIF reads as a citation.
    """
    return {
        "name": SOURCE_LOCATION,
        "title": "Source location",
        "description": "Where this row's facts are in the uploaded source, such as file, sheet, and row or line. "
                       "ChatIPT field: kept in the package, not published in the archive.",
        "type": "string",
    }


def _key_field(name: str, description: str, **constraints) -> Dict[str, Any]:
    descriptor = {"name": name, "title": _title(name), "description": description, "type": "string"}
    if constraints:
        descriptor["constraints"] = constraints
    return descriptor


def _name_usage_spec() -> DwcDpTableSpec:
    root = _xml_root(CORE_SCHEMAS[DarwinCoreCoreType.TAXON].local_filename)
    fields = [_key_field(
        NAME_USAGE_PK,
        "ChatIPT key for this name usage within the package. Enforced primary key.",
        required=True, unique=True,
    )]
    fields += [
        _key_field(link, f"Local link to the {NAME_USAGE_PK} of {role}. Keep any supplied identifier in "
                   f"{NAME_USAGE_LINKS[link]}.")
        for link, role in _LINK_ROLES.items()
    ]
    fields.append({
        "name": VERBATIM_NAME,
        "title": "Verbatim scientific name",
        "description": "The name exactly as the source wrote it, before any correction or name review. "
                       "Kept in the package; the Taxon core has no term for it.",
        "type": "string",
        "dcterms:isVersionOf": "http://rs.gbif.org/terms/1.0/verbatimScientificName",
    })
    for descriptor in _term_fields(root):
        if descriptor["name"] == "scientificName":
            descriptor["constraints"] = {"required": True}
        fields.append(descriptor)
    fields.append(_source_location_field())
    schema = {
        "title": "Name Usage (Taxon)",
        "description": "A scientific name as used for a taxon, accepted or not.",
        "notes": (
            "ChatIPT taxonomy resource, not a DwC-DP 1.0 table. One row per name usage the source "
            "states: accepted taxa, synonyms and other names, each its own row, as in a Darwin Core "
            "Archive Taxon core. Fields are the Darwin Core Taxon terms."
        ),
        "fields": fields,
        "primaryKey": NAME_USAGE_PK,
        "weakPrimaryKey": "taxonID",
        "foreignKeys": [
            {"fields": link, "predicate": NAME_USAGE_LINKS[link].removesuffix("ID"),
             "reference": {"resource": "", "fields": NAME_USAGE_PK}}
            for link in NAME_USAGE_LINKS
        ],
    }
    return DwcDpTableSpec(NAME_USAGE, schema["title"], schema["description"], schema)


def _extension_spec(name: str, extension_type: DarwinCoreExtensionType) -> DwcDpTableSpec:
    definition = EXTENSION_SCHEMAS[extension_type]
    root = _xml_root(definition.local_filename)
    title = root.attrib.get(f"{_DCTERMS}title") or definition.title
    description = root.attrib.get(f"{_DCTERMS}description", "")
    schema = {
        "title": title,
        "description": description,
        "notes": (
            f"ChatIPT taxonomy resource, not a DwC-DP 1.0 table. Fields are the terms of GBIF's "
            f"{title} extension. Each row belongs to one name usage through {NAME_USAGE_FK}."
        ),
        "fields": [
            _key_field(NAME_USAGE_FK, f"The {NAME_USAGE_PK} of the name usage this row describes.", required=True),
            *_term_fields(root),
            _source_location_field(),
        ],
        "foreignKeys": [{"fields": NAME_USAGE_FK, "predicate": "describes",
                         "reference": {"resource": NAME_USAGE, "fields": NAME_USAGE_PK}}],
    }
    return DwcDpTableSpec(name, title, description, schema)


TAXONOMY_TABLE_SPECS: Dict[str, DwcDpTableSpec] = {
    NAME_USAGE: _name_usage_spec(),
    **{name: _extension_spec(name, extension_type) for name, extension_type in EXTENSION_RESOURCES.items()},
}
TAXONOMY_TABLE_NAMES = frozenset(TAXONOMY_TABLE_SPECS)
if TAXONOMY_TABLE_NAMES & RESERVED_TABLE_NAMES:
    raise RuntimeError("ChatIPT taxonomy resources must not use reserved DwC-DP table names.")
PACKAGE_TABLE_NAMES = RESERVED_TABLE_NAMES | TAXONOMY_TABLE_NAMES


def is_taxonomy_table(title: Any) -> bool:
    return normalize_resource_name(title) in TAXONOMY_TABLE_NAMES


def is_package_table(title: Any) -> bool:
    """True for a table that belongs to the authoritative package: a DwC-DP table or a taxonomy resource."""
    return normalize_resource_name(title) in PACKAGE_TABLE_NAMES


def package_table_spec(name: str) -> DwcDpTableSpec:
    from api.dwc_dp_specs import TABLE_SPECS

    normalized = str(name or "").strip()
    spec = TABLE_SPECS.get(normalized) or TAXONOMY_TABLE_SPECS.get(normalized)
    if spec is None:
        raise KeyError(
            f"Unknown DwC-DP table '{name}'. Reserved table names are: {', '.join(sorted(RESERVED_TABLE_NAMES))}. "
            f"ChatIPT taxonomy resources are: {', '.join(sorted(TAXONOMY_TABLE_NAMES))}."
        )
    return spec


def treated_as_synonyms(df: pd.DataFrame) -> list[bool]:
    """Per name usage row: does the checklist itself treat it as a synonym (or other non-accepted usage)?

    A local acceptedNameUsage_fk decides first (pointing at another row), then a supplied acceptedNameUsageID
    that differs from the row's own taxonID, then a taxonomicStatus naming a synonym or misapplied name.
    """
    def column(name):
        return _text(df[name]) if name in df else pd.Series([""] * len(df), index=df.index)

    rows = zip(column(NAME_USAGE_PK), column("acceptedNameUsage_fk"), column("taxonID"),
               column("acceptedNameUsageID"), column("taxonomicStatus").str.casefold())
    result = []
    for key, accepted_link, own_id, accepted_id, status in rows:
        if accepted_link:
            result.append(accepted_link != key)
        elif accepted_id:
            result.append(accepted_id != own_id)
        else:
            result.append("synonym" in status or "misapplied" in status)
    return result


def schema_digest() -> str:
    """Changes when any pinned definition behind the taxonomy schemas, or their generation, changes."""
    digest = hashlib.sha256(f"taxonomy-resources:{SCHEMA_VERSION}".encode())
    filenames = [CORE_SCHEMAS[DarwinCoreCoreType.TAXON].local_filename] + [
        EXTENSION_SCHEMAS[extension_type].local_filename for extension_type in EXTENSION_RESOURCES.values()
    ]
    for filename in filenames:
        digest.update(filename.encode())
        digest.update((_TEMPLATES_ROOT / filename).read_bytes())
    return digest.hexdigest()


def additional_table(name: str, df: pd.DataFrame, present: Mapping[str, Any]) -> Dict[str, Any]:
    """The `additional_tables` entry create_dwc_dp_archive expects for one taxonomy resource.

    `present` maps each packaged taxonomy resource to its columns; a foreign key is declared only
    when both ends exist, as for standard tables.
    """
    spec = TAXONOMY_TABLE_SPECS[name]
    descriptors = spec.field_descriptors
    columns = [column for column in df.columns if column in descriptors]
    schema: Dict[str, Any] = {"fields": [dict(descriptors[column]) for column in columns]}
    if all(field in columns for field in spec.primary_key) and spec.primary_key:
        schema["primaryKey"] = spec.primary_key
    foreign_keys = []
    for foreign_key in spec.foreign_keys:
        source = foreign_key["fields"]
        target = foreign_key["reference"]["resource"] or name
        if source in columns and NAME_USAGE_PK in set(present.get(target, ())):
            foreign_keys.append(dict(foreign_key))
    if foreign_keys:
        schema["foreignKeys"] = foreign_keys
    return {
        "dataframe": df[columns],
        "schema": schema,
        "title": spec.title,
        "description": spec.schema.get("notes") or spec.description,
        "chatiptTaxonomyResource": SCHEMA_VERSION,
    }


# ---------------------------------------------------------------------------
# Taxon-core DwC-A projection


class TaxonomyProjectionError(ValueError):
    """The taxonomy resources cannot be projected to a Taxon-core archive."""


@dataclass
class TaxonArchive:
    core: pd.DataFrame
    extensions: list = field(default_factory=list)  # (DataFrame, DarwinCoreExtensionType, core id column)
    notes: list = field(default_factory=list)
    ids: dict = field(default_factory=dict)  # nameUsage_pk -> archive taxonID

    def link_extension(self, df: pd.DataFrame, name_usage_column: str, reference_columns=()) -> tuple[pd.DataFrame, list]:
        """An agent-built extension table whose rows name their name usage by nameUsage_pk, linked to the core.

        `reference_columns` (such as relatedResourceID) may also refer to name usages: values that are a
        nameUsage_pk become that name usage's archive taxonID, and any other value is kept as an external
        identifier. Returns the linked table and notes on kept values.
        """
        links = _text(df[name_usage_column])
        missing = sorted({value for value in links if value not in self.ids})
        if missing:
            raise TaxonomyProjectionError(
                f"Column '{name_usage_column}' must hold the {NAME_USAGE_PK} of a name usage on every row; "
                f"{len(missing):,} value(s) do not: {', '.join(missing[:10])}."
            )
        linked = df.drop(columns=[column for column in {name_usage_column, CORE_ID_COLUMN} if column in df]).copy()
        notes = []
        for column in reference_columns:
            if column not in linked:
                raise TaxonomyProjectionError(f"There is no column '{column}' to resolve.")
            values = _text(linked[column])
            kept = int(((values != "") & ~values.isin(self.ids.keys())).sum())
            linked[column] = [self.ids.get(value, original) if value else original
                              for value, original in zip(values, linked[column])]
            if kept:
                notes.append(f"{kept:,} '{column}' values are not name usage keys and were kept as written.")
        linked[CORE_ID_COLUMN] = [self.ids[value] for value in links]
        return linked, notes


CORE_ID_COLUMN = "_coreid"


def _text(series: pd.Series) -> pd.Series:
    return series.astype("string").fillna("").str.strip()


def _package_only_note(name: str, df: pd.DataFrame, published) -> str | None:
    """Name the populated fields that have no archive term, so they are recorded rather than forced elsewhere."""
    left = [f"{column} ({int((_text(df[column]) != '').sum()):,} values)" for column in df.columns
            if column not in published and not str(column).endswith(("_pk", "_fk")) and (_text(df[column]) != "").any()]
    if not left:
        return None
    one = len(left) == 1
    return (f"{name}: {', '.join(left)} {'has' if one else 'have'} no term in the archive and "
            f"{'stays' if one else 'stay'} in the authoritative package; record that in the projection coverage "
            "rather than moving these values into another term or extension.")


def _drop_blank_columns(df: pd.DataFrame, keep=()) -> pd.DataFrame:
    blank = [column for column in df.columns if column not in keep and (_text(df[column]) == "").all()]
    return df.drop(columns=blank)


def taxon_archive(resources: Mapping[str, pd.DataFrame], omit=()) -> TaxonArchive:
    """Project taxonomy resources onto a Taxon core and its extensions, without a modelling decision.

    The archive join key is the supplied taxonID when every name usage's supplied or generated key
    stays unique (case-insensitively); otherwise every row uses its nameUsage_pk. Local links are
    rewritten to that key, and a supplied identifier stays where no local link exists. Extension
    resources named in `omit` are left out of the archive (they stay in the package).
    """
    usage = resources.get(NAME_USAGE)
    if usage is None or usage.empty:
        raise TaxonomyProjectionError(f"The package has no {NAME_USAGE} rows to project as a Taxon core.")
    if NAME_USAGE_PK not in usage:
        raise TaxonomyProjectionError(f"{NAME_USAGE} has no {NAME_USAGE_PK} column.")
    notes = []
    keys = _text(usage[NAME_USAGE_PK])
    if (keys == "").any() or not keys.is_unique:
        raise TaxonomyProjectionError(f"{NAME_USAGE}.{NAME_USAGE_PK} must be populated and unique; validate the package first.")
    supplied = _text(usage["taxonID"]) if "taxonID" in usage else pd.Series([""] * len(usage), index=usage.index)
    candidate = supplied.where(supplied != "", keys)
    if candidate.str.casefold().is_unique:
        archive_ids = candidate
        if (supplied == "").any() and (supplied != "").any():
            notes.append(f"{int((supplied == '').sum()):,} name usages without a supplied taxonID use their {NAME_USAGE_PK} as taxonID.")
    elif keys.str.casefold().is_unique:
        archive_ids = keys
        notes.append(f"Supplied taxonID values are not unique, so every name usage uses its {NAME_USAGE_PK} as taxonID; "
                     "the supplied values stay in the authoritative package.")
    else:
        # GBIF treats IDs that differ only in case as duplicates, so number the rows instead.
        archive_ids = pd.Series([f"name-usage-{position}" for position in range(1, len(keys) + 1)], index=keys.index)
        notes.append(f"Neither the supplied taxonID values nor the {NAME_USAGE_PK} values are unique ignoring case, so "
                     "name usages are numbered as taxonID; the supplied values stay in the authoritative package.")
    archive_id = dict(zip(keys, archive_ids))

    taxon_terms = set(CORE_SCHEMAS[DarwinCoreCoreType.TAXON].terms)
    core = usage[[column for column in usage.columns if column in taxon_terms]].copy()
    core["taxonID"] = archive_ids.values
    for link, term in NAME_USAGE_LINKS.items():
        if link not in usage:
            continue
        linked = _text(usage[link])
        rewritten = [archive_id.get(value, "") if value else "" for value in linked]
        original = _text(core[term]) if term in core else pd.Series([""] * len(core), index=core.index)
        replaced = sum(1 for new, old in zip(rewritten, original) if new and old and new != old)
        core[term] = [new or old for new, old in zip(rewritten, original)]
        if replaced:
            notes.append(f"{replaced:,} supplied {term} values were replaced by the archive taxonID of their local link; "
                         "the supplied values stay in the authoritative package.")
    core = _drop_blank_columns(core, keep=("taxonID", "scientificName"))
    note = _package_only_note(NAME_USAGE, usage, taxon_terms)
    if note:
        notes.append(note)
    if "taxonRank" not in core or (_text(core["taxonRank"]) == "").any():
        notes.append("Some name usages have no taxonRank; GBIF's checklist requirements ask for taxonID, "
                     "scientificName and taxonRank.")

    extensions = []
    for name, extension_type in EXTENSION_RESOURCES.items():
        df = resources.get(name)
        if df is None or df.empty:
            continue
        if name in omit:
            notes.append(f"{name} ({len(df):,} rows) was left out of the archive as requested; it stays in the package.")
            continue
        if NAME_USAGE_FK not in df:
            raise TaxonomyProjectionError(f"{name} has no {NAME_USAGE_FK} column.")
        terms = set(EXTENSION_SCHEMAS[extension_type].terms)
        rows = df[[column for column in df.columns if column in terms]].copy()
        links = _text(df[NAME_USAGE_FK])
        missing = sorted({value for value in links if value not in archive_id})
        if missing:
            raise TaxonomyProjectionError(
                f"{name}.{NAME_USAGE_FK} values do not resolve to {NAME_USAGE}: {', '.join(missing[:10])}."
            )
        rows = _drop_blank_columns(rows)
        rows[CORE_ID_COLUMN] = [archive_id[value] for value in links]
        note = _package_only_note(name, df, terms)
        if note:
            notes.append(note)
        extensions.append((rows, extension_type, CORE_ID_COLUMN))
    return TaxonArchive(core=core.reset_index(drop=True), extensions=extensions, notes=list(dict.fromkeys(notes)),
                        ids=archive_id)


def describe(archive: TaxonArchive) -> str:
    lines = [f"Taxon core: {len(archive.core):,} name usages."]
    for rows, extension_type, _ in archive.extensions:
        lines.append(f"{EXTENSION_SCHEMAS[extension_type].title} extension: {len(rows):,} rows.")
    lines.extend(archive.notes)
    return "\n".join(lines)
