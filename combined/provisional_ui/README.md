# Saved temporary combined UI view

Pairs for which neither source can be pooled display the ChatGPT extraction without entering a pool or the review queue. Other pending pairs use the complete eligible pipeline when the other is incomplete or excluded; when both are complete, ChatGPT is selected. A saved higher JBI assessment applies only to a pending poolable candidate. Independent scientific and cohort restrictions still govern pooling. These choices do not resolve reviews.

`effective_results.json` retains adjudicated records and adds explicit provisional candidates; `review_audit.json` records selections and actual UI outcomes. Both hierarchy modes are saved under `subexposure_views`. Original tracks and authoritative human/Astra combined results are unchanged. The app refuses stale views when a protected source changes. Rebuild offline with `python scripts/build_provisional_review_ui.py --output <new-empty-audit-folder> --apply`. Review pending metadata is retained in files without adding visible UI badges.

The pending source snapshots for `metaBreath-0664` and `metaBreath-0665` were remapped by unchanged ChatGPT source estimate indices after pair assignment changed. Their IDs and full-text adjudications are preserved. The current saved pooled selections and displayed estimates were not rematerialized by this snapshot refresh.
