# Checklists in the chat workflow: taxonomy resources

DwC-DP 1.0 has no table for a taxon or a name usage. Taxon fields (`taxonID`,
`scientificName`, `vernacularName`, ranks) exist only on `occurrence`, `material`,
`identification` and `identification-taxon`, and `taxonID` points to an external
record. A checklist (accepted names, synonyms, vernacular names, distributions) has
nothing to describe, so earlier chat datasets stretched standalone `identification`
rows or `organism-assertion` to hold names (datasets 539, 643, 651). Dataset 657,
an Ocimum checklist with vernacular names in about 20 languages, was blocked by this.

The TDWG guide (section 3.2.3) lets a package carry other resources whose names are
not reserved table names. The chat workflow now uses that for checklists.

## Resources

`back-end/api/taxonomy_resources.py` defines them:

| Resource | Fields from | Keys |
| --- | --- | --- |
| `taxonomy-name-usage` | Darwin Core Taxon core (`cores/dwc_taxon_*.xml`), plus GBIF's `verbatimScientificName` | `nameUsage_pk`; local links `parentNameUsage_fk`, `acceptedNameUsage_fk`, `originalNameUsage_fk` |
| `taxonomy-vernacular-name`, `taxonomy-distribution`, `taxonomy-reference`, `taxonomy-types-and-specimen`, `taxonomy-species-profile`, `taxonomy-description`, `taxonomy-identifier`, `taxonomy-multimedia`, `taxonomy-measurement-or-fact` | the matching GBIF extension | `nameUsage_fk` → `taxonomy-name-usage` |

- Fields are generated from the same pinned core and extension XML files that the
  DwC-A projection uses. Each field records its term IRI in `dcterms:isVersionOf`.
  All terms are typed as text: registered types such as `modified: date` don't match
  how they are documented, and DwC-DP keeps comparable terms as strings.
- Synonyms are separate name-usage rows. The `*_fk` links are local links that
  validation proves. Supplied identifier strings stay in `parentNameUsageID`,
  `acceptedNameUsageID` and `originalNameUsageID`.
- `scientificName` is required. Required extension terms follow the XML. Key values
  may not carry surrounding spaces, so the serialized links match exactly.
- Every taxonomy resource has a ChatIPT `sourceLocation` field (no Darwin Core term)
  recording where the row came from in the upload, such as file and line. It stays in
  the package. Without it, the first end-to-end run (local dataset 103, from dataset
  657's LIST.TXT) put line references in the vernacular `source` field, which GBIF reads
  as a citation, and repeated them in every `taxonRemarks`.
- These names don't overlap the archive converter's verbatim `taxonomy-taxon` and
  `taxonomy-extension-N` tables (`dwca_taxon.py`), which have a different contract.

## Package and validation

- `PACKAGE_TABLE_NAMES` (reserved DwC-DP tables plus taxonomy resources) decides which
  tables belong to the authoritative package. Validation, export, the completion gate,
  staging cleanup, source-coverage reconciliation, artifact invalidation, prompt
  snapshots, the schema ledger, serializers and the explorer all use it.
- `validate_dwc_dp_resources` checks taxonomy fields, required values, keys and links.
  The checks that only know DwC-DP tables (shared-resource use, publication safety,
  semantic warnings) still run on the standard tables only.
- On export, taxonomy resources become additional tabular resources with their own
  schemas. A package holding only taxonomy resources uses the generic Data Package
  profile and is shown as a **taxonomy data package**. Mixed with standard tables, it
  keeps the DwC-DP profile. Frictionless checks the serialized keys and links.
- Validation and export fingerprints include a digest of the taxonomy schemas.

## Projection

`UploadDwCA(core_type=taxon, project_taxonomy_resources=true)` builds the Taxon core
and its extensions deterministically (`taxon_archive`):

- `taxonID` is the supplied `taxonID` when supplied and generated keys stay unique
  ignoring case. Otherwise every row uses its `nameUsage_pk`. If those also collide
  ignoring case, the rows are numbered (`name-usage-1`, …).
- Local links are rewritten to archive `taxonID`s. A supplied identifier stays where
  there is no local link. The result notes when supplied identifiers were replaced or
  when `taxonRank` is missing (GBIF asks for `taxonID`, `scientificName` and `taxonRank`).
- Each extension row gets the `taxonID` of its name usage as `_coreid`.
- The result names every populated field with no archive term (`verbatimScientificName`,
  `sourceLocation`), so the agent records it as a projection limitation. In the first
  end-to-end run, the build dropped `verbatimScientificName` without saying so, and the
  agent pushed the names through the Description extension instead; GBIF indexed none
  of those rows.
- The agent can add prepared tables for other extensions a Taxon core accepts (for
  example Resource Relationship, Audiovisual, Occurrence) in `extension_tables`. Each
  row names its name usage by `nameUsage_pk` in `core_id_column`, and ChatIPT replaces
  it with the archive `taxonID`, so the agent never needs to know the ID rule.
  Columns listed in `name_usage_columns` (such as `relatedResourceID`) are resolved the
  same way; values that aren't name usage keys stay as external identifiers.
- An archive holds one table per extension. To represent a taxonomy resource's facts
  differently (for example Audiovisual instead of Simple Multimedia), the agent lists
  it in `omit_taxonomy_resources` and supplies its own table. The omitted resource
  stays in the package, and the agent accounts for it in the projection coverage.

The refinement stage's provisional GBIF check builds the same Taxon archive for a
package without occurrence or material records.

A mixed package still chooses one core. Taxonomy resources are projected only when
the agent chooses this Taxon core; otherwise they stay authoritative in the package
and the agent records them as not projected. Facts in standard tables reach a Taxon
core only through the agent's own extension tables, because no DwC-DP table has a key
that points to a name usage.

## Name review

The shared Catalogue of Life review (`MatchTaxonNames`, `RequestTaxonReview`,
`ApplyTaxonDecisions`) runs on `taxonomy-name-usage`. Other taxonomy resources are
not reviewed.

- The review always writes COL's matched usage, never its accepted name, so a synonym
  the checklist gives stays that synonym.
- Matching uses `verbatimScientificName`. `MatchTaxonNames` copies `scientificName`
  into it where it is blank, and never overwrites a value already there.
- `taxonID` is the checklist's own identifier and the archive join key. The reviewed
  link to the matching COL taxon goes to `taxonConceptID` instead (`review_id_field`),
  and the archive export translates it to `col:<id>`. A name match approved by the
  user is taken as that concept alignment; it doesn't prove the source used the same
  circumscription.
- Rows the checklist treats as synonyms get no concept link. The local
  `acceptedNameUsage_fk` decides first (pointing at another row), then a supplied
  `acceptedNameUsageID` that differs from the row's `taxonID`, then a
  `taxonomicStatus` naming a synonym or misapplied name (`treated_as_synonyms`). Rows
  sharing a label are decided one by one, and the apply result reports skipped rows.
- COL fills no classification: the checklist's parent links decide its hierarchy.
- The local `taxonID` is never sent to the matcher as an identifier hint.
- "Don't publish a name" is not offered, and is refused by the backend:
  `scientificName` is required in a name usage.
- The review modal and its wording name the column where the original text stays.
  The archive conversion's review is unchanged.

## Not done yet

- **Free-text provenance.** Source coverage still compares values. A checklist
  extracted from free text (such as dataset 657's 403 lines) has no per-row link back
  to its source line.
- No vocabulary checks (ISO 639-1 language, rank, status) before GBIF validation.
