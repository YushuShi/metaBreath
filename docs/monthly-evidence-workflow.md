# MetaBreath monthly evidence workflow

The monthly job discovers one immutable PubMed candidate set and currently runs
the ChatGPT primary/canonical track only.

## Disease scope and effect conversion

The authoritative scope is the 10-row
[`respiratory_cancers_lifetime_incidence_aliases.csv`](../respiratory_cancers_lifetime_incidence_aliases.csv)
catalog. Canonical names and aliases are matched case- and
punctuation-insensitively; an unknown or ambiguous disease label is rejected.

| Canonical disease | Accepted aliases | Lifetime incidence |
| --- | --- | ---: |
| Lung and bronchus cancer | lung cancer; bronchus cancer; bronchial cancer; bronchogenic carcinoma; pulmonary cancer; pulmonary carcinoma; malignant lung tumor; malignant lung tumour | 5.20% |
| Non-small cell lung cancer | NSCLC; non-small-cell lung cancer; non-small cell lung carcinoma; non-small-cell lung carcinoma; non-small cell carcinoma of the lung; non-small-cell carcinoma of the lung | 4.20% |
| Lung adenocarcinoma | pulmonary adenocarcinoma; adenocarcinoma of the lung; lung adenocarcinoma; bronchogenic adenocarcinoma; bronchioloalveolar carcinoma; bronchoalveolar carcinoma | 2.40% |
| Lung squamous cell carcinoma | pulmonary squamous cell carcinoma; squamous cell carcinoma of the lung; squamous carcinoma of the lung; lung squamous carcinoma; epidermoid carcinoma of the lung | 1.20% |
| Large cell carcinoma of the lung | pulmonary large cell carcinoma; lung large cell carcinoma; large-cell carcinoma of the lung; large-cell lung carcinoma; undifferentiated large cell carcinoma of the lung | 0.07% |
| Small cell lung cancer | SCLC; small-cell lung cancer; small cell lung carcinoma; small-cell lung carcinoma; small cell carcinoma of the lung; oat cell carcinoma; oat-cell carcinoma | 0.71% |
| Laryngeal cancer | larynx cancer; cancer of the larynx; laryngeal carcinoma; carcinoma of the larynx; voice box cancer; malignant laryngeal tumor; malignant laryngeal tumour | 0.30% |
| Nasal cavity and paranasal sinus cancer | nasal cavity cancer; paranasal sinus cancer; sinonasal cancer; sinonasal carcinoma; nasal cancer; cancer of the nasal cavity; cancer of the paranasal sinuses; malignant sinonasal tumor; malignant sinonasal tumour | 0.03% |
| Tracheal cancer | trachea cancer; cancer of the trachea; tracheal carcinoma; carcinoma of the trachea; windpipe cancer; malignant tracheal tumor; malignant tracheal tumour | 0.01% |
| Pleural mesothelioma | malignant pleural mesothelioma; pleural malignant mesothelioma; mesothelioma of the pleura; pleural mesothelioma cancer; malignant pleural tumor; malignant pleural tumour | 0.04% |

Adjusted and unadjusted ratio labels are normalized before pooling. For the
matched disease's lifetime-incidence probability `p0`, RR remains unchanged,
OR is converted as `OR / (1 - p0 + p0 * OR)`, and HR or IRR is converted as
`[1 - (1 - p0)^estimate] / p0`. No common respiratory-cancer baseline is used.

## Screening stages

| Track | Role | First title/abstract/MeSH screen | Detailed title/abstract/MeSH screen | Conditional full text |
| --- | --- | --- | --- | --- |
| ChatGPT | Primary/canonical | `gpt-5.6-luna` (lenient) | `gpt-5.6-sol` | `gpt-5.6-luna` |
| DeepSeek | Validation pending Cornell V4 access | — | — | — |

Luna's first round uses only the title, abstract, and MeSH terms and deliberately
maximizes sensitivity. Uncertainty, a null result, or missing quantitative
detail passes; only a clear mismatch or clearly ineligible outcome fails. Sol's
second round re-reads the title, abstract, and MeSH terms, applies the detailed
eligibility codes, extracts quantitative evidence, and performs JBI appraisal.

ChatGPT calls use the Responses API with a strict JSON schema through the
Cornell LiteLLM gateway, authenticated by `CORNELL_API_KEY` and
`CORNELL_API_BASE_URL`; direct-provider endpoints are not used. No DeepSeek
client is constructed until Cornell enables V4 Flash/Pro. Local
`mykey.env` files may retain the aliases `Cornell_API_Key` and `API_Base_URI`.
The canonical ChatGPT track is deliberately pinned to Luna → Sol → Luna; model
environment overrides are ignored so an audited run cannot drift from the
required contract.
The public [LiteLLM model catalog](https://models.litellm.ai/) documents model
capabilities, but Cornell's authenticated `/models` response is authoritative
for which aliases the gateway credential may actually call.

For OR, RR, IRR, and HR estimates, deterministic post-processing uses Wald's
method on the log scale in either direction: an effect plus an exact, invertible
two-sided p-value (not a reported inequality) can supply a missing 95% CI, and an effect plus a coherent 95%
CI can supply a missing two-sided p-value. Each imputed field records its method
and never overwrites a reported value.

After Wald imputation, full text is requested exactly when the detailed-screen
JBI grade is **Fair** or one of effect value/type, either CI bound, total sample
size, case count, or comparison direction remains missing. It is sent to Luna
when usable text can be fetched through a PMCID or when a non-PMC context has an
explicitly authorized run-local source. Luna attempts to recover missing key
evidence and re-performs JBI so a Fair study can improve to Moderate or Good. A
missing source, an NCBI error, malformed XML, or a partial PMC record is
persisted as an unavailable-source result and does not abort the run.
Complete Moderate and Good studies can be pooled; Fair studies can only become
poolable after full-text appraisal upgrades them to Moderate or Good.

### Authorized run-local full text

PMC remains the only automatic full-text retrieval path. For a context with no
PMCID, a reviewer may place an already-authorized UTF-8 text copy inside the
run's `full_text_manual/` directory and create
`full_text_manual_sources.json` beside the screening packets:

```json
{
  "schema_version": 1,
  "sources": [
    {
      "context_id": "12345678|Tomato|Lung and bronchus cancer",
      "pmid": "12345678",
      "text_file": "full_text_manual/pmid-12345678.txt",
      "provenance_url": "https://doi.org/10.1000/example",
      "authorized_access_basis": "author_or_publisher_provided"
    }
  ]
}
```

The manifest and every source entry are strict: no extra fields are accepted;
the context and PMID must match the second-screen packet; a manual source cannot
override a PMCID; the path must be a relative `.txt` path confined below that
run's `full_text_manual/` directory; and the decoded article must contain at
least 2,000 characters with no NUL bytes. `provenance_url` must be a public HTTPS
URL and is recorded as provenance only—the workflow never downloads it or
scrapes a paywall. `authorized_access_basis` must be exactly one of:

- `open_access`
- `author_or_publisher_provided`
- `licensed_access_with_text_analysis_permission`
- `other_documented_permission`

The exact text, source binding, provenance URL, access basis, and relative path
are hashed into the full-text input lineage. Runs with this manifest re-read and
re-hash the local file before packet reuse, so changing the file invalidates the
prior full-text packet. Durable artifacts retain the hash and provenance, not a
second copy of the article. The local file is not deleted by cleanup. A
`full_text_manual_adjudications.json` resolution is accepted for the same
non-PMC context only when its authorized local source passes these checks and is
complete enough for full-text review.

The extraction validator searches for the best original-article source window,
but an unmatched excerpt does not invalidate otherwise usable extracted key
information; its excerpt may temporarily be `NA`. Quantities written in words
(for example, "sixty percent") are valid. A total sample can be inferred from
nearby sentences that separately report cases and controls, matched pairs, or
study arms when the exact sum is retained. Hyphens, en dashes, and em dashes
between range bounds are not interpreted as minus signs.

Saved estimates record gender as `Male`, `Female`, `Mixed`, or `NA`. Smoking
status is normalized to `past smoker`, `never smoker`, `current smoker`, or
`NA`. Distinct estimates by gender or smoking status become separate records.
For `dietary_intake` exposures only, distinct exposure quantifications or
comparisons also become separate records; non-dietary measurements are not
split solely by quantification, and a redundant overall record is not created
when an article reports only strata. Every record is saved for review and
export. The first canonical record is marked `Primary Estimate` and is the sole
default contribution from that study context to automated pooling; additional
strata remain user-selectable in the UI.

For a recoverable Cornell gateway error, malformed model response, or strict
validation failure, the current PMID batch or PMCID is durably deferred instead
of aborting the stage. Screening/extraction continues through later work, then
revisits every deferred location at the end of that stage.
`screening_problem_ledger.json` retains both pending and resolved events,
including stage, model, location, explicit PMID, exposure, disease scope,
timestamps, problem type, and the sanitized error. A dependent stage cannot
start while a required deferred result remains unresolved.

For recovery from a grouped Sol failure, the historical runner accepts
`SECOND_SCREEN_BATCH_SIZE=1`. The same digest-bound checkpoint is reused, each
remaining PMID is attempted independently, and older grouped ledger entries are
resolved as all of their individual contexts complete.

Mendelian-randomization and genotype-interaction reports are exclusions with
the explicit codes `S2-MENDELIAN-RANDOMIZATION` and
`S2-GENOTYPE-INTERACTION`. Every exclusion, including a full-text exclusion,
retains its PMID and one-sentence reason in `exclusions.json`.

Every saved quantitative field carries its own original-article source, URL,
and location, plus an excerpt when one can be matched. Saved rows also retain
PMCID, population, country, gender, smoking status, exposure quantification, and
ethnicity. Without field-specific evidence, ethnicity is `NA`; with evidence
but no mapped specific category it remains `Mixed`. Audited country rules
include Sweden → `White` and China → `Asian` when supporting evidence is
available.

The final artifacts are:

- `chatgpt_{first_screen,second_screen,full_text_review,final_screening}.json`
- `full_text_manual_sources.json` plus `full_text_manual/*.txt` — optional,
  reviewer-supplied authorized inputs for non-PMC contexts; never generated or
  downloaded by the workflow
- `validation_status.json` — DeepSeek validation state and required future V4 models
- `final_screening.json` — the ChatGPT-primary/canonical packet used for cache updates
- `exclusions.json` — all canonical exclusions
- `discrepancies.json` and `modelDiscrepancies.txt` — explicit pending-validation audit; these contain comparisons only after validation becomes available
- `exposure_subtype_review.json` — related Tomato evidence that is retained but
  not pooled automatically across whole-food, dietary-component, biomarker, and
  supplement strata
- `cost.txt` — one summary row per configured exposure, including exposures with
  no candidates or cost. Each row contains separate Luna and Sol input,
  cached-input, output, reasoning, and total token counts; separate model costs;
  and combined cost. The detailed ledger also allocates tokens by screening
  stage and model. Cached input is priced separately; shared-call tokens are
  allocated by exposure context count without changing exact call totals.
  Dollar amounts use supplied public list prices and may differ from Cornell
  gateway billing. The repository-root copy is atomically refreshed after each
  retained response so an interrupted run remains auditable.
- `screening_problem_ledger.json` — recoverable-problem PMID batches or PMCIDs
  with explicit PMID, exposure, and disease scope plus their deferred/resolved
  audit history; present only after at least one such problem

Run the complete previous-month workflow with:

```bash
python scripts/monthly_evidence_update.py \
  --previous-month --stage all \
  --report-dir data/monthly_reports --monthly-report-subdir
```

For the complete historical evidence base through June 2026, use the resumable
historical mode. It records a null lower publication-date bound, enforces the
inclusive upper bound both in PubMed and after metadata retrieval, and writes
to `data/monthly_updates/all_history_through_2026-06-30/`:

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

Continue with `report`, `full-text`, `finalize`, `apply`, and `cost-report`.
Historical mode rejects `--force`; repeating a stage resumes only from
digest-bound checkpoints. Discovery atomically checkpoints every completed
exposure–cancer ESearch in `discovery_progress.json`. Reuse requires the exact
cutoff, selected catalog and vocabulary digest, cancer/outcome queries, search
protocol, and PMID/request audit; altered or malformed query entries are rerun.

`scripts/run_historical_backfill.sh 2026-06-30` performs that same staged,
resumable sequence and runs the historical artifact validator at the end.

Only `final_screening.json` can mutate `Cached_results`; the apply stage rejects
any packet that is not explicitly marked `canonical_track: chatgpt`.
