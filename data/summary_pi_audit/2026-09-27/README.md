# Visible prediction intervals in summary forests

Summary forests show saved 95% prediction intervals on a separate dashed line below each confidence interval, with visible end caps. Only finite, positive, ordered prediction bounds are drawn. Missing or unestimable intervals remain absent, as the localized caption explains. The axis considers both CI and PI bounds; arrows identify intervals clipped by the existing display limits.

The targeted renderer reads existing summary workbook cells. Statistical recalculation is explicitly disabled. Only active served forest PDFs and their presentation/integrity manifests are refreshed, including both subexposure modes, combined/dietary summaries and every supported language. Saved scientific JSON, workbooks, scatterplots and superseded views remain unchanged.

- `plan.json`: active figure coverage, saved row/PI counts, source hashes and original figure hashes.
- `refresh.json`: final figure/manifest hashes and rendering recipe.
- `protected_artifact_hashes.json`: byte-preservation evidence for scientific results, workbooks and unrelated figures.
- `api_verification.json`: each language/mode API response matched to its final PDF hash.
- `validation.json`: final preservation and endpoint counts.
- `previews/`: representative multilingual visual review evidence where present.

Population-filtered summaries use a separate numerical recipe and figure signature. A source-hash-bound compatibility path reuses existing saved numerical rows when the numerical recipe is unchanged. Only stale forest figures are redrawn; existing diagnostic figures remain reusable.

`integrity_link_repair.json` records three preexisting stale source checksums that caused the saved-view readiness check to return HTTP 503. Their targets exactly match the previously committed release audit and Git contents. Only those checksum links changed; the scientific files did not. `integrity_manifest_preimages.json` preserves the original integrity metadata for replay after commit.

`preexisting_change_check.json` documents the initial unstaged tomato-cache change: executable permission only (100644 to 100755), with bytes identical to Git HEAD. Its mode remains untouched and unstaged. No active manifest references its path or hash, so the published integrity chain does not depend on an uncommitted cache representation.
