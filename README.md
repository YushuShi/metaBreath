# MetaBreath

The **Minimum cases** control defaults to **0** (no case-count cutoff). A positive
cutoff uses reported cases, or a labelled estimate of `round(N × selected baseline
risk)` when cases are unreported. Estimates update with the applicable sex,
race/ethnicity, starting-age and observation-period settings. Missing N or an
unavailable baseline leaves the estimate unknown; a cutoff of 0 still passes the
case-count filter. Other study eligibility rules continue to apply. Visitor
estimates do not overwrite reported counts or saved evidence caches.

MetaBreath is a respiratory-system-cancer nutrition evidence platform. It
searches and screens epidemiologic evidence for nutritional exposures, performs
random-effects meta-analysis on eligible studies, and serves the saved results
through a multilingual Flask application.

This repository starts with a clean respiratory-system-cancer evidence store.
Saved results outside that disease scope are intentionally not included.

## Respiratory-system cancer scope

The authoritative disease catalog is
[`respiratory_cancers_lifetime_incidence_aliases.csv`](respiratory_cancers_lifetime_incidence_aliases.csv).
Canonical names and aliases are matched without regard to case or punctuation;
unknown or ambiguous names are rejected rather than assigned another disease's
baseline risk.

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

- Adjusted and unadjusted OR, RR, HR, and IRR labels are normalized to their
  base measure. The saved offline analyses retain their existing lifetime-risk
  defaults above. The interactive UI uses the finite-interval reference risk
  selected in **Settings → Baseline incidence** for ratio conversion, estimated
  cases and prospective sample-size planning.
- The interface uses a pearl/light-gray theme.
- The public app is cache-only. New evidence reaches the web platform only
  through the audited monthly workflow.

### Ethnicity-specific reference risk

The UI offers all eight published SEER race/ethnicity definitions, matching
MetaGut: all races/ethnicities, Hispanic (any race), non-Hispanic American
Indian/Alaska Native, non-Hispanic Asian/Pacific Islander, non-Hispanic Black,
non-Hispanic White, Black including Hispanic, and White including Hispanic.
The last two categories overlap the mutually exclusive non-Hispanic/Hispanic
categories; the selected definition is preserved exactly.

Published finite-interval risks are available for lung and bronchus cancer and
laryngeal cancer, using the directly reported Both Sexes population. Changing
ethnicity updates the reference risk and the calculations based on it without
changing each article's extracted population or effects. The default remains
all races/ethnicities, age 60, with 10 years of follow-up.

The source is the [NCI SEER Explorer November 2025 submission](https://seer.cancer.gov/statistics-network/explorer/revisions.html),
released April 22, 2026, with risk estimates for 2021–2023. Exact values and source
keys are saved in `static/seer-baseline.json` and `incidenceRate/published_seer/`.
Age and follow-up use five-year steps, ending by age 90. No parent-site estimate
is substituted for an unsupported subtype, and no smoking-specific or
unpublished ethnicity risk is inferred. A manual reference risk remains
available in Settings.

## Evidence screening

Each monthly PubMed candidate packet is currently screened by the ChatGPT
primary track:

| Track | Role | First screen | Detailed screen | Conditional full text |
| --- | --- | --- | --- | --- |
| ChatGPT | Primary/canonical | `gpt-5.6-luna` (lenient) | `gpt-5.6-sol` | `gpt-5.6-luna` |
| DeepSeek | Validation pending Cornell V4 access | — | — | — |

Luna applies a sensitive first pass to title, abstract, and MeSH: uncertain
records pass to Sol rather than being prematurely excluded. Sol repeats the
title/abstract/MeSH review, performs quantitative extraction and JBI appraisal,
and records gender plus smoking status when available. Smoking status is
normalized to `past smoker`, `never smoker`, or `current smoker`; missing or
unsupported gender and smoking fields are `NA`. Distinct estimates by gender or
smoking status become separate study records. Distinct dietary-intake
quantifications or comparisons also become separate records, while non-dietary
measurements are not split solely by quantification. All such records remain
visible and exportable, but only the canonical primary estimate from each study
context is selected for automated pooling by default; reviewers can explicitly
select a different record.

For ratio effects, deterministic post-processing imputes a missing 95% CI from
an effect and an exact two-sided Wald p-value matched to that coefficient and model, or a missing two-sided p-value from
an effect and coherent 95% CI, using Wald's method on the log scale. Reported
values are never overwritten. After that imputation, Luna reads usable PMC
text, or an explicitly authorized run-local copy for a non-PMC article, when
the study still lacks key evidence or Sol assigns a Fair JBI grade. Local text
is never fetched from a publisher URL: the run manifest must bind the PMID and
context to a confined UTF-8 file, provenance URL, and documented access basis.
See [the monthly evidence workflow](docs/monthly-evidence-workflow.md#authorized-run-local-full-text)
for the strict manifest format.

Excluded records retain their PMID and a one-sentence reason. Included fields
retain original-article sources and supporting excerpts when a match is
available. Written quantities, exact totals inferred from separately reported
groups, and range dashes are handled explicitly. If an excerpt cannot be
matched to an extracted key value, the extracted value remains authoritative
and the excerpt may temporarily be `NA`. ChatGPT is canonical for saved web
results. DeepSeek never writes evidence to the web cache. Until Cornell enables
DeepSeek V4 Flash/Pro, no DeepSeek client is constructed and each run records
validation as pending rather than claiming agreement or producing a fabricated
discrepancy comparison.

The repository-root `cost.txt` has one summary row for every configured
exposure, including zero-candidate exposures. Each row reports Luna and Sol
input, cached-input, output, reasoning, and total tokens; separate Luna and Sol
estimated costs; and the combined cost. It updates after every retained API
response. Token counts come from gateway response metadata, while dollar
amounts use public list prices and may differ from Cornell billing.

In addition to the bounded monthly job, the pipeline supports a resumable
historical backfill with `--all-history-through YYYY-MM-DD`. Historical packets
record no lower publication-date limit and are kept in a separate
`all_history_through_YYYY-MM-DD` directory, so they cannot overwrite monthly
artifacts.

The exposure catalog includes Tomato, Pepper (Capsicum), Ketogenic diet, and the
following added synonym groups. The machine-readable catalog is
`data/synonyms_cache.json`.

| Exposure | Accepted aliases |
| --- | --- |
| Sesame | sesame seed; sesame seeds; Sesamum indicum; Sesamum indicum L.; Sesamum orientale; gingelly; beniseed |
| Fo-ti | Fo ti; He Shou Wu; He-Shou-Wu; Heshouwu; Ho Shou Wu; Chinese fleeceflower; Chinese fleeceflower root; fleeceflower root; fleece-flower root; tuber fleeceflower; Polygoni Multiflori Radix; Polygonum multiflorum; Polygonum multiflorum Thunb.; Fallopia multiflora; Reynoutria multiflora; Pleuropterus multiflorus |
| Oleic acid | cis-oleic acid; cis-9-octadecenoic acid; (9Z)-octadec-9-enoic acid; (Z)-octadec-9-enoic acid; oleinic acid; 18:1 n-9; C18:1 n-9 |
| Omega-9 fatty acids | Omega 9; omega-9; omega 9 fatty acid; omega 9 fatty acids; omega-9 fatty acid; omega-9 fatty acids; omega-9 monounsaturated fatty acid(s); omega-9 MUFA(s); n-9 fatty acid(s); n-9 MUFA(s); ω-9 fatty acid(s) |
| Avocado | avocados; avocado fruit; avocado pear; alligator pear; Persea americana; Persea americana Mill.; Persea gratissima; aguacate; palta |

## Cross-exposure summary

**Ethnicity** in Extracted Studies defaults to All, including Unknown. Selecting
a category reloads the matching studies and pooled analysis. Recorded ethnicity
and explicit population descriptions take precedence; otherwise mapped study
countries provide a labeled proxy (for example, Korea → Asian and Denmark →
White). Unmapped or ambiguous populations remain Unknown. Legacy Mixed defaults
are not treated as evidence of a mixed population. The classification basis and
supporting text appear in study details and CSV exports. These annotations are
computed from saved metadata at read time without rewriting published evidence.
This study filter is separate from the reference-risk population in Settings.

**Gender** in Extracted Studies offers All (default), Male, and Female. All
includes mixed and unknown populations. Male and Female use only explicit saved
gender labels, including equivalent labels such as men and women; missing or
ambiguous labels are not inferred. Changing the selection reloads the matching
studies and pooled analysis, together with the ethnicity and smoking filters.
Study details show the normalized group, while CSV exports preserve the recorded
gender and identify the selected scope. Published evidence remains unchanged.

**Smoking status** in Extracted Studies offers All (default), Never, Never or
past, Past smoker, Past or current smoker, and Current smoker, in that order.
The combined options include studies recorded in either named group. Changing
the selection reloads the matching saved estimates and analysis. The Summary
selector supports the same six groups alongside Ethnicity and Gender selectors.
All three default to All, including unknown and mixed populations. Summary
estimates use studies matching all three selections together, with the same
ethnicity classification and recorded gender groups as Extracted Studies.
Navigation, plot, and workbook links preserve the selected population filters
and subexposure setting. PDFs and workbook metadata identify the combination;
combinations without eligible evidence display an unavailable panel.

These filters use recorded smoking strata; previous/former smoker is displayed
as Past smoker. Mixed, ambiguous, or unreported status appears only in All.
Existing scientific and quality restrictions still apply. Filtered summaries
select one eligible estimate per study unless independent populations and their
stratum denominators are explicitly documented, so repeated cohort totals are
not added across smoking groups. Missing subgroup case counts are not estimated
from a general-population risk; the main page can still use a user-supplied
manual risk. Ratio conversions retain the selected reference risk.

Filtered summary statistics are calculated from the installed saved evidence
and cached separately in `Plot/smoking_status/`. Requested PDFs and workbooks are
generated from those statistics. Cache identities include source evidence,
all three selections, subexposure mode, classification policies, and calculation
code. When all three filters are All, the existing saved summary is used without
changing its evidence selection.

**Study selection** offers the same smoking status, ethnicity, and gender
choices. Its population branch starts from the current saved direct-exposure
pool: the box on the right counts reports without a matching eligible estimate,
and the box below counts reports pooled for the selected combination. Both
counts use unique PMIDs and add up to the original pool. Smoking-specific
selections can use eligible saved alternative estimates within those reports.
All three filters default to All, including mixed and unknown values. The
screening and eligibility counts above the population branch stay unchanged.
If the optional local R1 overlay is absent, the screening counts are reconstructed
read-only from the released precedence manifest and checksum-verified source
ledgers. The diagram records the source files actually used in its provenance.

The header's **Summary** link opens `/summary`, between the language selector
and About. It presents protective and harmful forest plots across nutritional
exposure categories, dietary-intake-only versions, and heterogeneity
diagnostics. Downloadable MetaFemina-style workbooks and the PDF figures are
stored in `Plot/` and can be rebuilt from the saved cache with:

```bash
python scripts/build_summary_plots.py
```

The scheduled monthly workflow runs this command after applying new evidence,
so the summary page and workbooks stay synchronized with `Cached_results/`.

See [MONTHLY_UPDATE.md](MONTHLY_UPDATE.md) and
[docs/monthly-evidence-workflow.md](docs/monthly-evidence-workflow.md) for the
pipeline contract and generated artifacts.

## Local setup

Requires Python 3.12 or newer.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

Each meta-analysis repository uses a distinct default local port so multiple apps
can run together. Use the address printed at startup. Setting `PORT` overrides
this default; choose an unused port.

## Reviewed website evidence, 28 December 2026

The active analysis views are under `combined/reviewed_2026_12_28/`.
Their manifest binds the cancer and interim respiratory releases to the reviewed
decisions in `data/december_review/`. The original screening and human-review
files remain historical records. The December review covered 556 pairs for
289 papers with eligible local full text. Another 42 papers had no eligible
text. The manual evidence file covers 142 additional review questions, with
the other nine questions already covered by R3. No decisions remain pending
in this review set. COPD and IPF screening remains incomplete.

The website retains the latest eligible publication for each identified
cohort. Reports can contribute separate estimates for explicitly disjoint
populations. For Both, the analysis prefers a reported overall effect.
Otherwise it combines comparable sex estimates using equal population shares
and sex-specific baseline risks, or their arithmetic mean when either risk
is unavailable. Single-sex studies remain eligible. Sex-specific analyses
prefer the matching sex, then combined, then unspecified. Each comparison
uses its actual measurement. Dietary intake or supplement only includes food,
beverage, supplement and total intake. In PMID 3366489, recent iron use is
supplementation and plasma iron-binding capacity is a biospecimen measure.

Rebuild in a release checkout with the tracked decision files. The full text
and private model transcripts stay outside Git. These commands regenerate
the evidence views and the combined and intake-only summary data. The
website uses the same data for plots and workbook downloads.

```sh
python -m scripts.build_reviewed_release
python scripts/build_default_summaries.py
python -m scripts.build_reviewed_release --check
python scripts/build_default_summaries.py --check
```

Follow [the sample size release steps](docs/sample-size-defaults.md) after
committing the release inputs locally and before pushing the release.
The application uses a reviewed view only while the original campaign
manifest matches. A new campaign requires rebuilding and validating its
corresponding decision set.

## Configuration

For local PubMed discovery and monthly screening, keep the following entries in
the ignored `mykey.env` file. `python-dotenv` reads this file directly; do not
shell-source it.

```text
NCBI_API_KEY=
NCBI_EMAIL=
Cornell_API_Key =
API_Base_URI =
```

The ChatGPT track uses the Cornell LiteLLM gateway credential and base URI.
GitHub Actions uses the normalized secret names `NCBI_API_KEY`, `NCBI_EMAIL`,
`CORNELL_API_KEY`, and `CORNELL_API_BASE_URL`.

Crowdsourced review reports require a stable `REPORTER_ID_SECRET` and durable
`VERIFICATIONS_FILE`. SMTP settings are optional locally and required if review
thresholds or workflow failures should email maintainers:

```text
REPORTER_ID_SECRET=
VERIFICATIONS_FILE=/path/to/verifications.json
SMTP_HOST=
SMTP_PORT=587
SMTP_USE_TLS=true
SMTP_USERNAME=
SMTP_PASSWORD=
SMTP_FROM=
```

`render.yaml` declares a persistent Render disk for review state. Before
scaling to multiple web instances, move that state to a shared transactional
store.

## Tests

```bash
python -m unittest discover -s tests -p 'test_*.py'
```

## Repository layout

```text
app.py                         Flask web application
meta_analysis.py               statistical pooling and diagnostic plots
effect_measure.py              disease-specific OR/HR/IRR-to-RR conversion
scripts/dual_screening.py      independent model-track implementation
scripts/monthly_evidence_update.py
                                monthly discovery, screening, audit, and apply
scripts/build_summary_plots.py  cross-exposure workbooks and summary figures
Cached_results/                generated respiratory-system cancer evidence caches
Plot/                          summary workbooks, PDFs, and UI manifest
data/                          curated synonyms and review-state seed
static/ and templates/         multilingual web interface
tests/                         unit and regression tests
```
