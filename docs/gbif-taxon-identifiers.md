# Reviewed COL identifiers and GBIF projections

Dataset 656's provisional validation `60caf0a0-89db-4eec-a6bd-a39b05370ad9`
finished on 23 November 2026 with 286/286 occurrences indexed and 225
`TAXON_ID_NOT_FOUND` flags. The sampled IDs were release-specific ChecklistBank
URLs issued by ChatIPT's scientific-name review, rather than supplied source IDs.

## Cause and evidence

The two sampled concepts exist and are accepted in ChecklistBank dataset 316691,
the COL26.10 XR release served by GBIF's COL matcher:

| COL ID | Scientific name |
| --- | --- |
| 45CS7 | Myrmica sabuleti Meinert, 1861 |
| 3SGY8 | Lasius paralienus Seifert, 1992 |

On 24 November 2026, direct calls to GBIF's v2 species matcher showed that
`https://api.checklistbank.org/dataset/316691/taxon/45CS7` and the corresponding
`3SGY8` URL failed identifier lookup. `col:45CS7` and `col:3SGY8` each resolved
exactly with confidence 100 against checklist
`7ddf754f-d193-4cc9-b351-99906754a03b`. The responses explicitly listed `col:` and
`colxr:` as recognized variants. Both URL and `col:` forms failed against the
legacy GBIF backbone when tested without names.

A separate six-record archive submitted to the GBIF validator compared the URL,
`col:` and name-only forms for each taxon. Validation
`1e3f05b4-17c3-4726-9618-a69400e1c064` finished with 6/6 occurrences indexed;
only the two URL records received `TAXON_ID_NOT_FOUND`. Neither `col:` record
received a taxonomic issue. The synthetic archive also received two EML metadata
flags, which were unrelated to the identifier experiment.

This establishes an identifier-format mismatch, rather than a sandbox-only
limitation or evidence that the source identifications are wrong. Successful
indexing does not establish successful identifier matching: GBIF can match by name
after identifier lookup fails. GBIF documents the supported COL identifier scheme
in [Processing of Taxonomic Identifiers](https://techdocs.gbif.org/en/data-publishing/LSID-lookup)
and explains identifier-first matching in
[Taxonomy interpretation](https://techdocs.gbif.org/en/data-processing/taxonomy-interpretation).

## Export behavior

Reviews continue to retain release-specific URLs and release provenance in the
authoritative DwC-DP and saved review decisions. `upload_dwca` translates a URL to
`col:<id>` only when `Table.reviewed_taxon_ids` records it as review-generated.
The same map covers copies synchronized from identification to an occurrence
projection. Arbitrary ChecklistBank URLs are not assumed to belong to COL.

The translation happens on export copies for both the provisional quality check
and the final publication archive, including extension records. A Taxon core
keeps its `taxonID` join key; a reviewed external concept in `taxonConceptID` uses
the supported COL form. Extension foreign keys are excluded from translation.
The quality report retains all issue counts and samples, and explains when a
sample belongs to a generated review ID so that agents address the projection
without changing source identifications just to remove a flag.

## Existing datasets and limits

Existing archives must be regenerated and revalidated to receive the new format.
Dataset 656 was absent from the local database; its saved GBIF validation was
read, but its production tables and archives were not modified or revalidated.
No source-data correction is justified by this identifier flag. Its separate
`TAXON_MATCH_HIGHERRANK` finding remains a separate taxonomic question.

A future validator or checklist release can differ from the release used in a
review. A `col:` identifier that still fails needs a check of the actual taxonomy
and release, and name/ID inconsistencies remain actionable. The patch does not
suppress identifier flags or globally mark them informational. Older records
without review ownership metadata are preserved and need provenance checking
before any identifier translation.
