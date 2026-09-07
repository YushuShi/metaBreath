# Human screening corrections — September 5, 2026

The user's reviewed CSV is applied by `scripts/apply_manual_review_20260905.py`.
`adjudications.json` records every before/after context and the exact human note.
`application_report.json` lists modified app caches and their original backups.
`source_verification_manifest.json` identifies primary-source checks and hashes.

For current effective screening results, read `human_effective_results.json` in
each of the two monthly-update runs and the Claude/Gemini run. For status, read
the adjacent `human_adjudication_status.json`. These human layers supersede the
specified historical unresolved problems; raw R2, R3, receipts, model-response
caches, sealed partial packets, and machine problem ledgers remain unchanged.
Human adjudication does not mean a missing Luna response has been generated.

The app reads the updated `Cached_results` materializations. Human provenance,
sample-size scope, reported outcome, and poolability are retained on saved rows.
The meta-analysis and summary-plot readers enforce `manual_poolable=false` and
deduplicate matching `shared_outcome_estimate_id` values if broad lung and NSCLC
projections are combined. Separate male and female processed-meat estimates
represent disjoint populations and have distinct record identities.

The selected apigenin/luteolin estimates in PMID 19158208 concern total invasive
cancer. The user subsequently instructed: "Exclude both lung-cancer entries."
Both tracks carry this explicit human exclusion. PMID 28742456 is excluded as a
meta-analysis. Glycine PMID 38567154 is saved as the requested diagnostic OR but
does not enter incidence pooling. The DASH estimate in PMID 33982106 is labelled
squamous-cell lung cancer. Whole-study sample sizes supplied by the user are
labelled when the estimate concerns a subtype or sex-specific subgroup.

Existing JBI answers and grades were not changed. New exposure rows use only a
clearly identified existing same-article appraisal; no new model appraisal was
created. Values with an insufficient existing grade remain saved but unpooled.

Rerunning the application script uses the checksum-verified CSV and replaces
only affected PMID/context rows in current caches, preserving unrelated rows.
Repeated runs do not duplicate corrections; original cache backups remain
available for audit or reversal.
After reapplying corrections, run `python scripts/build_summary_plots.py` to
refresh cross-exposure workbooks and plots. The September 5 application rebuilt
all current summary exports; the prior `Plot` folder is retained under `before`.
