# MetaBreath monthly evidence update

**Human corrections (2026-09-05):** Current saved results include the user's
adjudications. For effective status, use each run's `human_adjudication_status.json`
and `human_effective_results.json`; historical machine failures remain unchanged.
See [the correction audit](data/manual_review_2026-09-05/README.md). After rebuilding
the corresponding original run's caches, reapply with
`python scripts/apply_manual_review_20260905.py` before using these saved results.
Then regenerate served summaries with `python scripts/build_summary_plots.py`.

The scheduled job screens PubMed records after the last completed publication
cutoff for nutritional exposures and incident respiratory-system cancers. It is
a Python-only pipeline scoped to the 10 canonical diseases, their aliases, and
their lifetime incidences in
[`respiratory_cancers_lifetime_incidence_aliases.csv`](respiratory_cancers_lifetime_incidence_aliases.csv).
The full disease/alias/incidence table is reproduced in [README.md](README.md).
Mendelian-randomization and genotype-interaction reports are retained as
explicit exclusions rather than a separate evidence stream.

## Screening contract

R1 screens titles, abstracts and MeSH terms with `gpt-6-luna` at `xhigh`.
For records that pass R1, `gpt-6.1-sol` and `claude-opus-5-5` independently
assess eligibility and extract estimates at `xhigh`. When a track requires
full text and a usable source is available, its R3 reviewer is `gpt-6-luna`
at `xhigh` for the Sol track or `gemini-3.8-flash` at `high` for the Opus
track. These settings also apply to extraction from the full text.

Both screening rounds use the same title, abstract, and MeSH packet. Luna's
first round is deliberately sensitive: uncertainty, null findings, and missing
quantitative details pass to the second round. Sol's second round applies the
detailed eligibility rules, extracts evidence, and performs JBI appraisal.

After deterministic Wald imputation, the full-text stage runs when JBI is Fair
or a key quantitative field is still missing, and only when usable article text
can be retrieved through PMCID. The Luna full-text pass attempts to recover the
missing evidence and improve the appraisal. ChatGPT is the primary and
canonical source for web-cache changes. DeepSeek never updates caches. Each run
explicitly records DeepSeek validation as pending and does not imply agreement
while validation results are unavailable.

All exclusions retain PMID plus a one-sentence reason. Included quantitative
fields retain article excerpts and their source locations when a matching
source window is available. The extracted key value remains authoritative when
the excerpt cannot be matched, and the excerpt may temporarily remain `NA`.
The validator recognizes quantities written in words, treats a hyphen, en dash,
or em dash between CI bounds as a range separator rather than a minus sign, and
can infer a total sample from separately reported case/control or study-arm
counts across adjacent sentences when their audited sum exactly equals the
extracted total.

Adjusted and unadjusted OR, RR, HR, and IRR labels are normalized to their base
measure. RR is retained directly. OR, HR, and IRR are converted to RR using the
lifetime incidence for the matched disease—not a shared global baseline.
Unknown or ambiguous disease labels are rejected. Saved study rows also retain
population and the pipeline's evidence-backed ethnicity classification. With
no field-specific evidence ethnicity is `NA`; with evidence but no mapped
specific category it remains `Mixed`.

When available, each estimate records gender (`Male`, `Female`, or `Mixed`) and
smoking status (`past smoker`, `never smoker`, or `current smoker`); unavailable
values are `NA`. Different estimates by gender or smoking status become
separate records. For dietary-intake exposures only, distinct exposure
quantifications or comparisons also become separate records; non-dietary
measurements are not split solely by quantification.

For ratio effects (OR, RR, IRR, or HR), deterministic post-processing fills a
missing 95% confidence interval from the effect and an exact, invertible
two-sided p-value—not a reported inequality—using Wald's method on the log
scale. It also fills a missing two-sided
p-value from a coherent effect and 95% confidence interval. Every computed
field retains method provenance; reported values are never overwritten.

## Run locally

```bash
python scripts/monthly_evidence_update.py \
  --previous-month \
  --stage all \
  --report-dir data/monthly_reports \
  --monthly-report-subdir
```

You can replace `--previous-month` with explicit `--start-date YYYY-MM-DD` and
`--end-date YYYY-MM-DD`. Stage-level resumability is available through
`--stage`; run `--help` for the supported values.

Recoverable Cornell gateway, malformed-response, and strict-validation problems
do not stop the main pass. The affected PMID batch or PMCID is written to
`screening_problem_ledger.json` with its PMID, exposure, and disease scope;
later work in the same stage continues, and deferred locations are revisited
after that stage's main pass. The next dependent stage begins only after every
required context has a validated result. If a deferred location still fails on
the revisit, rerunning the same command resumes only unresolved contexts.

For a one-time search of the complete PubMed history through an inclusive end
date, use `--all-history-through`. This is a true semantic no-lower-limit run:
the candidate packet stores `publication_date_start: null`. PubMed requires an
earliest-date transport sentinel for its upper date bound to take effect, and
every fetched publication date is checked again locally. The historical mode
uses a separate `all_history_through_YYYY-MM-DD` directory and deliberately
rejects `--force`; rerun the same stage command to resume its validated
checkpoints. The discovery checkpoint is written after every completed
exposure–cancer query and is reusable only when its cutoff, vocabulary,
outcome-query fingerprint, recursive-window audit, request counts, and PMID
digest all remain exact.

Use separate stage invocations so the inexpensive first screen and detailed
screen retain their intended batch sizes:

```bash
python scripts/monthly_evidence_update.py \
  --all-history-through 2026-06-30 --stage discover \
  --report-dir data/monthly_reports --monthly-report-subdir
python scripts/monthly_evidence_update.py \
  --all-history-through 2026-06-30 --stage first-screen --batch-size 20 \
  --report-dir data/monthly_reports --monthly-report-subdir
python scripts/monthly_evidence_update.py \
  --all-history-through 2026-06-30 --stage second-screen --batch-size 8 \
  --report-dir data/monthly_reports --monthly-report-subdir
```

Then run `report`, `full-text`, `finalize`, `apply`, and `cost-report` in that
order with the same historical and report arguments. Do not add `--force`.
The equivalent resumable end-to-end runner is:

```bash
scripts/run_historical_backfill.sh 2026-06-30
```

It uses Luna batches of 20, Sol batches of 8, and validates the completed
historical artifact graph after cache application.

## Required configuration

- NCBI: `NCBI_API_KEY` and `NCBI_EMAIL`.
- LLM gateway: `CORNELL_API_KEY` and `CORNELL_API_BASE_URL`. ChatGPT uses this
  Cornell LiteLLM gateway; direct-provider keys are not used.
- Local `mykey.env` may use the existing aliases `Cornell_API_Key` and
  `API_Base_URI`; GitHub Actions uses the normalized names above.
- Failure alerts in GitHub Actions: the `SMTP_*` secrets declared in the
  workflow.

The standalone historical run uses `gpt-5.6-luna` → `gpt-5.6-sol` →
`gpt-5.6-luna`. ChatGPT model environment overrides are intentionally ignored
so the live run and cache-application audit gate cannot diverge.

## Durable outputs

Each bounded run writes `data/monthly_updates/START_END/`; a historical run
writes `data/monthly_updates/all_history_through_END/`. Both contain the shared
candidate packet, all four ChatGPT stage packets, PMCID source status,
the ChatGPT-primary/canonical final packet, exclusions, pending validation status,
subtype-safety review, and applied changes. Human-readable summaries,
exclusions, discrepancies, and a cost report go to the matching
`data/monthly_reports/START_END/` directory. The repository-root `cost.txt` is
also rewritten after each retained ChatGPT response. Its summary ledger has one
row per configured exposure, including zero-cost/no-candidate exposures. Every
row reports separate Luna and Sol input, cached-input, output, reasoning, and
total tokens; separate Luna and Sol estimated costs; and the combined cost.
Actual gateway-reported tokens are allocated by exposure and screening stage.
Dollar amounts are public-list-price estimates and may differ from Cornell
billing.
`screening_problem_ledger.json` is created after the first recoverable screening
problem and retains both unresolved and successfully revisited locations.

If a grouped Sol batch remains unresolved, resume the historical runner with
`SECOND_SCREEN_BATCH_SIZE=1`. This isolates each PMID so one invalid extraction
cannot block the other papers from that batch. Completed individual records
automatically close their older grouped problem entries.

Raw PMC text is transient and is removed after screening. API keys are never
written to an artifact. See
[docs/monthly-evidence-workflow.md](docs/monthly-evidence-workflow.md) for the
field-level contract.
