# PMID 1897503 vitamin E CI correction

The [PubMed abstract](https://pubmed.ncbi.nlm.nih.gov/1897503/) gives three
exposure gradients. It labels the carotenoid P=.04 as a trend test. The vitamin
E P=.12 occurs in the same ordered series, but its own test is not labeled.
The abstract supplies no confidence interval for the vitamin E two-tertile
contrast and no proof that P=.12 is a two-sided test of that exact contrast.
The saved 0.0774858809–1.3429320466 interval was instead calculated from
P=.12 and RR=0.3225806452. We therefore removed the unsupported interval
without asserting that the vitamin E P is definitively a trend-test P.

The correction retains the source point estimate and reported P value, the
prior values in row-level receipts, immutable source and inversion history,
and the two manual-review shortlist rows (`metaBreath-0197`, `-0199`). It
updates 36 current saved-result copies, 10 effective extraction copies, both
provisional review decisions, 12 pooled results, and their dependent summary
workbooks and plots. `gradient_ci_validation.json` records the final checks.

The earlier September 27 audit remains valid for seven other PMIDs. Its 350
audited current result copies have no remaining active interval. The present
release addresses the unlabelled vitamin E P=.12 that the strict trend-label
matcher intentionally did not call proven.

Reproducible correction code is in `scripts/retract_unverified_gradient_ci.py`
and `scripts/reconcile_unverified_gradient_review.py`. The first script plans
the change without `--apply` and verifies its existing release after `--apply`.
The corresponding release records are `refresh.json`, `review_refresh.json`,
and `summary_payload.json`. Summary figures can be reproduced with
`scripts/refresh_trend_ci_summaries.py --audit-dir
data/trend_ci_audit/2026-09-30 --figures` after the workbooks are authored.
