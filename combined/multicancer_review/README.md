# Reviewed multisite evidence release

The checkpoint contains 10 reviewed contexts and 17 directly reported effect rows. Seven rows are newly eligible for pooling: EPIC and UK Biobank UPF lung estimates, NIH-AARP male/female dairy and dietary-calcium estimates, and the female Uruguay processed-meat lung estimate. Ten rows remain display-only because of Fair JBI quality, overlapping male cohorts, unresolved laryngeal denominators, or correlated calcium alternatives.

Primary numeric tables, source-specific criterion-level JBI appraisals, all nine-paper dispositions, and preexisting context snapshots are retained under `data/manual_evidence/multicancer_2026-09-29/`. Historical screening/model ledgers are unchanged. Sex-stratified effects are disjoint; categorical CIs are directly reported.

Reproduce from the committed source checkpoint:

```sh
python scripts/install_multicancer_revision.py --skip-summaries
python scripts/refresh_multicancer_summaries.py --workers 2
python scripts/validate_multicancer_release.py
```

The application report binds all summary inputs and workbook/manifests by SHA-256. Release validation compares workbook values against saved rows in both subexposure modes and both source/provisional views. Built in an isolated checkout of the recorded base commit; committed trend-CI corrections from faa3ca3 are included and preserved. Focused source-integrity and study-selection tests, including committed trend-CI regressions: 24 passed. Representative regenerated forest PDF rendered and visually checked.
