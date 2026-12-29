"""Auditable ChatGPT screening with a dormant DeepSeek validation track.

This module deliberately contains no PubMed discovery or cache mutation code.
It consumes the immutable ``candidates.json`` packet, writes model-specific
screening packets, and creates a ChatGPT-canonical final packet. DeepSeek V4 is
retained as a validation contract, but is inactive until Cornell enables those
models. Keeping the model runner here prevents provider-specific patches from
leaking through the rest of the application.
"""

from __future__ import annotations

from scripts import dietary_only_policy as dietary_policy

from scripts import relaxed_poolability as relaxed_policy
from scripts import p_value_guard

import copy
import json
import math
import hashlib
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from itertools import combinations
from pathlib import Path
from statistics import NormalDist
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from dotenv import load_dotenv
from openai import OpenAI
from effect_measure import canonical_disease_name, normalize_effect_type
from scripts.screening_contract import (
    ESTIMATE_BUNDLE_FIELDS,
    ESTIMATE_IDENTITY_FIELDS,
    SEMANTIC_CONTRACT_VERSION,
    digest_json,
    digest_strings,
    estimate_bundle_digest,
    estimate_identity_digest,
    exact_model_results,
    has_new_r3_estimate,
    merge_r3_estimate_bundle,
    normalize_and_apply_inversion,
    result_units,
    strict_bool,
    validate_and_extract_jats,
    validate_pmc_receipt,
    validate_result_units,
)


from automation import monthly_profile


CHATGPT_FIRST_MODEL = monthly_profile.MODELS["r1"] if monthly_profile.enabled() else "gpt-5.6-luna"
CHATGPT_SECOND_MODEL = monthly_profile.MODELS["sol"] if monthly_profile.enabled() else "gpt-5.6-sol"
CHATGPT_FULL_TEXT_MODEL = monthly_profile.MODELS["luna"] if monthly_profile.enabled() else "gpt-5.6-luna"
DEEPSEEK_FIRST_MODEL = "deepseek-v4-flash"
DEEPSEEK_SECOND_MODEL = "deepseek-v4-pro"
DEEPSEEK_FULL_TEXT_MODEL = "deepseek-v4-flash"

TRACK_NAMES = ("chatgpt", "deepseek")
DEFAULT_ACTIVE_TRACK_NAMES = ("chatgpt",)
DEEPSEEK_VALIDATION_STATUS = "pending_gateway_enablement"
DEEPSEEK_VALIDATION_REASON = (
    "DeepSeek V4 validation is pending because Cornell has not enabled "
    "deepseek-v4-flash and deepseek-v4-pro on the gateway."
)
# Try to recover participant counts from full text even when a ratio and CI
# already support inverse-variance pooling. Never infer N from the CI width.
POOLING_FIELDS = ("effect_size", "effect_type", "ci_lower", "ci_upper")
KEY_EVIDENCE_FIELDS = (*POOLING_FIELDS, "total_n")
EXTRACTION_FIELDS = (
    "effect_size",
    "effect_type",
    "ci_lower",
    "ci_upper",
    "p_value",
    "total_n",
    "cases",
    "comparison_type",
    "comparison_direction",
    "comparison_group",
    "reference_group",
    "unit",
    "scale",
    "adjusted_model",
    "subgroup",
    "stratum",
    "standard_error",
    "design",
    "timing",
    "continent",
    "country",
    "population",
    "gender",
    "smoking_status",
    "exposure_quantification",
    "exposure_subtype",
    "exposure_measurement_type",
    "needs_inversion",
)
EVIDENCE_FIELDS = (
    "sample_size",
    "cases",
    "effect_size",
    "confidence_interval",
    "p_value",
    "comparison",
    "design",
    "timing",
    "continent",
    "ethnicity",
    "gender",
    "smoking_status",
    "exposure_quantification",
    "exposure_measurement",
)
EXCLUSION_CODES = frozenset(
    {
        "S2-REVIEW",
        "S2-NONPRIMARY",
        "S2-ANIMAL",
        "S2-EXPOSURE-MISMATCH",
        "S2-COMPOUND",
        "S2-CANCER-MISMATCH",
        "S2-WRONG-OUTCOME",
        "S2-POSTDIAGNOSIS",
        "S2-BENIGN-ONLY",
        "S2-MENDELIAN-RANDOMIZATION",
        "S2-GENOTYPE-INTERACTION",
        "S2-GENETIC-FOCUS",
        "S2-DIAGNOSTIC-MECHANISTIC",
        "S2-NO-TARGET-ESTIMATE",
        "S2-DUPLICATE",
    }
)
JBI_TOTALS = {"cohort": 11, "case_control": 10, "cross_sectional": 8, "rct": 13}
SCREENING_PROTOCOL_VERSION = 8
SCREENING_PACKET_SCHEMA_VERSION = 3
PMC_MINIMUM_BODY_CHARACTERS = 5_000
WALD_RATIO_EFFECT_TYPES = frozenset({"OR", "RR", "IRR", "HR"})
WALD_95_Z = NormalDist().inv_cdf(0.975)
WALD_CONFIDENCE_INTERVAL_METHOD = (
    "95% Wald CI from effect and two-sided p value on the log scale"
)
WALD_P_VALUE_METHOD = "two-sided Wald test from effect and 95% CI on the log scale"
FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME = "full_text_manual_adjudications.json"
FULL_TEXT_SOURCE_PROBLEMS_SUFFIX = "full_text_source_problems.json"
RECLASSIFICATION_ROLE_INSTRUCTIONS = """
When a context supplies reclassification_roles, those roles and its
classification_instruction are binding. Judge the source and every approved
target independently; never infer a direct parent/family exposure from an atomic
name alone. In particular, DHA/EPA-only wording can support the corresponding
atomic exposure but is not direct Fish oil or direct Omega-3 evidence. Accepted
atomic evidence reaches its parent only through the post-screen hierarchy roll-up.
"""
FULL_TEXT_MANUAL_SOURCES_FILENAME = "full_text_manual_sources.json"
FULL_TEXT_MANUAL_DIRECTORY = "full_text_manual"
FULL_TEXT_MANUAL_ACCESS_BASES = frozenset(
    {
        "open_access",
        "author_or_publisher_provided",
        "licensed_access_with_text_analysis_permission",
        "other_documented_permission",
    }
)


FIRST_SYSTEM = (
    "You are the sensitive first screening layer for a systematic review of "
    "nutritional exposures and incident respiratory-system cancers. Return only the "
    "requested JSON."
)
FIRST_INSTRUCTIONS = """
Judge every context using ONLY the supplied article title, abstract, and MeSH
terms. PASS when the requested nutritional exposure and the requested incident
respiratory-system cancer are plausibly connected. A null result or missing quantitative detail is
not a reason to fail. When uncertain, PASS to the detailed screen.

FAIL only for a clear lexical false match, incidental exposure, clearly wrong cancer,
or treatment/survival/prognosis/recurrence/mechanism without incident-cancer
risk. Potential Mendelian-randomization and genotype-interaction reports must
PASS here so the detailed screen can assign their explicit protocol code.

Return one result per context_id. Each reason must be one complete sentence.
"""

SECOND_SYSTEM = (
    "You are the detailed abstract screening, extraction, and JBI layer for an "
    "incident respiratory-system-cancer systematic review. Return only the requested JSON."
)
SECOND_INSTRUCTIONS = """
Re-read ONLY the supplied title, abstract, and MeSH terms. Include original human
studies of the requested nutritional exposure and the requested incident
respiratory-system cancer.
Apply exactly one of these codes to every exclusion:

S2-REVIEW: systematic, scoping, narrative, umbrella, or meta-analysis review.
S2-NONPRIMARY: editorial, commentary, guideline, protocol, non-comparative case
report/series, correction without original results, or retracted publication.
S2-ANIMAL: exclusively animal, cell-line, organoid, xenograft, or preclinical.
S2-EXPOSURE-MISMATCH: requested exposure is absent, incidental, another concept,
or a medical treatment instead of the nutritional exposure.
S2-COMPOUND: target is inseparable from an index, mixture, multi-nutrient
intervention, or combined exposure with no target-specific estimate.
S2-CANCER-MISMATCH: incidence results for the requested respiratory-system cancer
are absent or inseparable.
S2-WRONG-OUTCOME: only survival, mortality, recurrence, progression, treatment
response, prognosis, prevalence, or another non-incidence endpoint.
S2-POSTDIAGNOSIS: exposure is measured/administered only after diagnosis/treatment.
S2-BENIGN-ONLY: only benign or nonmalignant disease.
S2-MENDELIAN-RANDOMIZATION: Mendelian randomization or genetic-instrument analysis.
S2-GENOTYPE-INTERACTION: genotype-stratified exposure effect or gene/SNP-exposure
interaction rather than a population-wide exposure effect.
S2-GENETIC-FOCUS: other gene, mutation, SNP, expression, or genetic focus without
a population-wide exposure estimate.
S2-DIAGNOSTIC-MECHANISTIC: diagnostic, tumor-tissue, molecular mechanism, imaging,
or biomarker discrimination without evidence about developing the requested cancer.
S2-NO-TARGET-ESTIMATE: target incidence result cannot be separated.
S2-DUPLICATE: supplied metadata establishes a duplicate/overlapping analysis.

Do not exclude because an effect, CI, p value, sample size, or case count is
missing. For included contexts, extract only explicit evidence. Classify
exposure_subtype as whole_food, dietary_component, human_biomarker, supplement,
or mixed_or_unclear; in particular, do not treat tomato food intake, dietary
lycopene, circulating lycopene, and lycopene supplements as interchangeable.
Provide a field-specific verbatim excerpt (short, never an invented paraphrase), source
(abstract), PubMed URL, and location for every non-null value. Use null when
absent. The extracted values are authoritative: if an exact supporting excerpt
cannot be matched, return the value and use null evidence temporarily. Written
numbers such as "sixty percent" are valid quantitative evidence. A hyphen, en
dash, or em dash used as a range separator is not a minus sign. Total sample size
may be inferred from two adjacent sentences that separately report cases and
controls. Report country and population only when stated.

Record gender as Male, Female, Mixed, or NA. Normalize smoking status to exactly
never smoker, previous smoker, current smoker, or NA. Prefer a reported overall
estimate for the population. Within the selected population, prefer the highest
versus lowest eligible categories and then the most fully adjusted model.
Put every additional distinct estimate in
additional_records. Generate separate records whenever an article reports
different estimates by gender or smoking status. For dietary_intake only, also
generate separate records for distinct exposure quantifications or comparisons;
do not split non-dietary measurements solely by quantification. Do not add a
redundant overall record when only stratified estimates are reported.

For every non-null effect, explicitly report comparison_direction as exactly
higher_vs_lower, lower_vs_higher, or per_unit_increase, together with distinct
comparison_group and reference_group labels. Also report unit, scale,
adjusted_model, subgroup, stratum, and standard_error when stated. Set
needs_inversion=true only when an explicitly lower_vs_higher ratio must be
reciprocated to the higher_vs_lower direction; never guess a direction or
reference group.

Leave a missing CI or p value null; code applies the pre-specified two-sided
Wald derivation after extraction. Report a p value only when it is the exact
two-sided Wald p value for the same target effect, comparison, model, outcome,
and stratum. Do not put a trend, global, interaction, heterogeneity, one-sided, or
inequality-bounded p value in the target p_value field.

Appraise JBI with cohort q1-q11, case_control q1-q10, cross_sectional q1-q8, or
rct q1-q13. Use Yes, No, Unclear, or NA; unreported methods are Unclear. Supply
q1-q13 and mark questions beyond the selected checklist NA.

Full-text escalation is determined in code after the Wald checkpoint. It occurs
only for an included context with a PMCID when JBI is Fair, required quantitative
evidence is missing or invalid, or exposure classification remains ambiguous.
Each reason must be one sentence.
"""

FULL_TEXT_SYSTEM = (
    "You are a full-text evidence extractor and JBI appraiser for an incident "
    "respiratory-system-cancer systematic review. Return only the requested JSON."
)
FULL_TEXT_INSTRUCTIONS = """
Use ONLY the supplied NCBI PMC full text. Re-evaluate each context, recover missing
sample size/case/effect/CI information, and reperform JBI. Exclude only when the
full text establishes one of the detailed-screen S2 codes. Mendelian
randomization and genotype-interaction papers use their explicit exclusion codes.

For every value recovered or revised here, provide a short field-specific
original-article excerpt, source full_text, the supplied PMC URL, and a
section/table/paragraph location. Return null for unchanged abstract values;
the code merges them from the prior extraction. Retain every distinct estimate
by gender and dietary-intake quantification using
the same primary-plus-additional_records contract as the detailed screen.
Smoking status is exclusively an R2 Sol extraction: return NA for smoking_status
in every R3 record. Code restores an R2 value only for an exactly bound Sol
stratum; R3 must never introduce or revise it.
Prefer the highest versus lowest eligible exposure categories and the most
fully adjusted model for that comparison. Retain valid strata. Never invent
values. Written numbers, multi-sentence sample totals, range dashes,
and temporarily unmatched excerpts follow the detailed-screen rules. Supply q1-q13, with
non-applicable questions marked NA. Each reason must be one sentence. The code
will determine poolability: complete key evidence plus Moderate or Good JBI is
poolable; Fair evidence is not.

Each context supplies the exact R2 estimate identity digest. Set
reaffirms_r2_estimate=true and echo that digest only when every identity member
in the returned primary estimate is the same normalized estimate. If any effect,
comparison/reference, unit/scale, model, subgroup/stratum, sample size, or case
count changes, set it false and return a complete new atomic estimate; missing
uncertainty is never inherited from R2.
"""


class ScreeningValidationError(ValueError):
    """A model response violated the screening packet contract."""


class ScreeningGatewayError(RuntimeError):
    """A transient model-gateway failure exhausted its immediate retries."""


class ScreeningResponseError(RuntimeError):
    """A model response could not be parsed after its repair attempts."""


class UnresolvedScreeningProblems(RuntimeError):
    """Recoverable work-unit problems remained after the deferred revisit."""


RECOVERABLE_SCREENING_PROBLEMS = (
    ScreeningGatewayError,
    ScreeningResponseError,
    ScreeningValidationError,
)


def _p_value_relation(value: Any) -> str | None:
    """Preserve a reported p-value comparator after numeric normalization."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return None
    text = str(value).strip().replace("≤", "<=").replace("≥", ">=")
    match = re.search(r"([<>]=?)", text)
    return match.group(1) if match else None


def _wald_p_value_input(value: Any) -> float | None:
    """Return an exact, invertible two-sided p value.

    Inequalities only bound the standard error and therefore cannot support an
    apparently exact Wald confidence interval.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        p_value = float(value)
    else:
        text = str(value).strip().lower().replace("−", "-")
        if any(operator in text for operator in ("<", ">", "≤", "≥")):
            return None
        match = re.fullmatch(r"(?:p\s*[:=]?\s*)?((?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)", text)
        if not match:
            return None
        p_value = float(match.group(1))
    return p_value if math.isfinite(p_value) and 0 < p_value <= 1 else None


def _p_value_supports_exact_two_sided(extraction: dict[str, Any]) -> bool:
    """Reject p values that cannot identify the target coefficient's Wald SE."""
    if extraction.get("p_value_relation"):
        return False
    evidence = ((extraction.get("evidence") or {}).get("p_value") or {})
    excerpt = one_line(evidence.get("excerpt")).casefold()
    if any(operator in excerpt for operator in ("<", ">", "≤", "≥")):
        return False
    non_target = re.compile(
        r"\b(?:p\s*(?:for|-)?\s*trend|trend\s+p|interaction|heterogeneity|"
        r"global\s+(?:test|p)|overall\s+(?:test|p)|one[- ]sided|one[- ]tailed)\b"
    )
    return not non_target.search(excerpt)


def _ci_supports_two_sided_wald(extraction: dict[str, Any]) -> bool:
    """Require a conventional, approximately log-symmetric 95% ratio CI."""
    evidence = ((extraction.get("evidence") or {}).get("confidence_interval") or {})
    excerpt = one_line(evidence.get("excerpt")).casefold()
    stated_levels = {
        float(value)
        for value in re.findall(
            r"\b(\d+(?:\.\d+)?)\s*%\s*(?:confidence\s+interval|ci)\b",
            excerpt,
        )
    }
    if stated_levels and stated_levels != {95.0}:
        return False
    if re.search(
        r"\b(?:profile[- ]likelihood|bootstrap(?:ped)?|credible|bayesian|exact)\b",
        excerpt,
    ):
        return False
    try:
        effect = float(extraction.get("effect_size"))
        lower = float(extraction.get("ci_lower"))
        upper = float(extraction.get("ci_upper"))
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(value) and value > 0 for value in (effect, lower, upper)):
        return False
    if not lower < upper or not lower <= effect <= upper:
        return False
    log_midpoint = (math.log(lower) + math.log(upper)) / 2.0
    log_half_width = (math.log(upper) - math.log(lower)) / 2.0
    return abs(math.log(effect) - log_midpoint) <= max(
        0.15 * log_half_width,
        0.01,
    )


def wald_ratio_ci_from_effect_p(
    effect_size: Any,
    p_value: Any,
    effect_type: Any,
) -> tuple[float, float] | None:
    """Derive a 95% Wald CI for a ratio effect from a two-sided p value."""
    if str(effect_type or "").strip().upper() not in WALD_RATIO_EFFECT_TYPES:
        return None
    try:
        effect = float(effect_size)
    except (TypeError, ValueError):
        return None
    p_numeric = _wald_p_value_input(p_value)
    if (
        p_numeric is None
        or not math.isfinite(effect)
        or effect <= 0
        or math.isclose(effect, 1.0, rel_tol=0.0, abs_tol=1e-15)
    ):
        return None
    z_score = -NormalDist().inv_cdf(max(p_numeric / 2.0, 5e-324))
    if not math.isfinite(z_score) or z_score <= 0:
        return None
    log_effect = math.log(effect)
    standard_error = abs(log_effect) / z_score
    if not math.isfinite(standard_error) or standard_error <= 0:
        return None
    margin = WALD_95_Z * standard_error
    try:
        lower, upper = math.exp(log_effect - margin), math.exp(log_effect + margin)
    except OverflowError:
        return None
    return (lower, upper) if 0 < lower < upper and math.isfinite(upper) else None


def wald_p_value_from_ratio_ci(
    effect_size: Any,
    ci_lower: Any,
    ci_upper: Any,
    effect_type: Any,
) -> float | None:
    """Derive a two-sided Wald p value from a coherent ratio estimate and CI."""
    if str(effect_type or "").strip().upper() not in WALD_RATIO_EFFECT_TYPES:
        return None
    try:
        effect = float(effect_size)
        lower = float(ci_lower)
        upper = float(ci_upper)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in (effect, lower, upper)):
        return None
    if not lower < upper or not lower <= effect <= upper:
        return None
    standard_error = (math.log(upper) - math.log(lower)) / (2.0 * WALD_95_Z)
    if not math.isfinite(standard_error) or standard_error <= 0:
        return None
    z_score = abs(math.log(effect)) / standard_error
    return math.erfc(z_score / math.sqrt(2.0))


def add_wald_derivations(extraction):
    if not isinstance(extraction, dict):
        return False, False
    before_ci = extraction.get("ci_lower") is None and extraction.get("ci_upper") is None
    before_p = extraction.get("p_value") is None
    relaxed_policy.complete(extraction)
    return before_ci and extraction.get("ci_lower") is not None, before_p and extraction.get("p_value") is not None



def validate_wald_derivation_binding(extraction: dict[str, Any]) -> bool:
    """Require every derived uncertainty value to bind the current estimate."""
    if not isinstance(extraction, dict):
        return False
    try:
        identity_digest = estimate_identity_digest(extraction)
    except ValueError:
        return False
    if extraction.get("estimate_identity_digest") != identity_digest:
        return False
    if extraction.get("estimate_bundle_digest") != estimate_bundle_digest(extraction):
        return False
    ci_method = extraction.get("ci_method")
    ci_binding = extraction.get("ci_wald_source_estimate_identity_digest")
    if ci_method == WALD_CONFIDENCE_INTERVAL_METHOD:
        if (
            ci_binding != identity_digest
            or extraction.get("ci_source_p_value_role")
            != "exact_two_sided_target_effect"
            or extraction.get("p_value_relation") is not None
            or extraction.get("ci_source_p_value") != extraction.get("p_value")
            or not relaxed_policy._exact_target_wald(extraction)
        ):
            return False
        interval = wald_ratio_ci_from_effect_p(
            extraction.get("effect_size"),
            extraction.get("ci_source_p_value"),
            extraction.get("effect_type"),
        )
        if interval is None or any(
            not math.isclose(float(actual), float(expected), rel_tol=1e-10, abs_tol=1e-12)
            for actual, expected in zip(
                (extraction.get("ci_lower"), extraction.get("ci_upper")), interval
            )
        ):
            return False
        expected_se = abs(math.log(float(extraction["effect_size"]))) / (-NormalDist().inv_cdf(max(float(extraction["ci_source_p_value"]) / 2.0, 5e-324)))
        if extraction.get("standard_error") is None or not math.isclose(
            float(extraction["standard_error"]),
            expected_se,
            rel_tol=1e-10,
            abs_tol=1e-12,
        ):
            return False
    elif any(
        extraction.get(field) is not None
        for field in (
            "ci_method",
            "ci_source_p_value",
            "ci_source_p_value_role",
            "ci_wald_source_estimate_identity_digest",
        )
    ):
        return False
    p_method = extraction.get("p_value_method")
    p_binding = extraction.get("p_value_wald_source_estimate_identity_digest")
    if p_method == WALD_P_VALUE_METHOD:
        if (
            p_binding != identity_digest
            or extraction.get("p_source_ci_role")
            != "approximately_log_symmetric_95_percent_target_effect"
            or extraction.get("p_value_relation") is not None
        ):
            return False
        expected_p = wald_p_value_from_ratio_ci(
            extraction.get("effect_size"),
            extraction.get("ci_lower"),
            extraction.get("ci_upper"),
            extraction.get("effect_type"),
        )
        if expected_p is None or not math.isclose(
            float(extraction.get("p_value")), expected_p, rel_tol=1e-10, abs_tol=1e-12
        ):
            return False
        expected_se = (
            math.log(float(extraction["ci_upper"]))
            - math.log(float(extraction["ci_lower"]))
        ) / (2.0 * WALD_95_Z)
        if extraction.get("standard_error") is None or not math.isclose(
            float(extraction["standard_error"]),
            expected_se,
            rel_tol=1e-10,
            abs_tol=1e-12,
        ):
            return False
    elif p_method is not None:
        # A reported test label describes the source coefficient. It is not
        # a claim that a p-value was derived from a reported CI.
        if (p_binding != identity_digest or extraction.get("p_value_imputed")
                or extraction.get("p_source_ci_role") is not None):
            return False
    elif p_binding is not None or extraction.get("p_source_ci_role") is not None:
        return False
    return True


@dataclass(frozen=True)
class TrackRuntime:
    name: str
    client: Any
    first_model: str
    second_model: str
    full_text_model: str
    api_style: str

    def model_for(self, stage: str) -> str:
        return {
            "first": self.first_model,
            "second": self.second_model,
            "full_text": self.full_text_model,
        }[stage]


def configure_runtime(
    name: str,
    repo_root: Path,
    client_factory: Callable[..., Any] = OpenAI,
) -> TrackRuntime:
    """Create an isolated track client on the shared Cornell LiteLLM gateway."""
    if name not in TRACK_NAMES:
        raise ValueError(f"Unknown screening track: {name}")
    credentials_override = one_line(os.getenv("SCREENING_CREDENTIALS_FILE"))
    credentials_file = (
        Path(credentials_override).expanduser()
        if credentials_override
        else repo_root / "mykey.env"
    )
    if credentials_override and not credentials_file.is_file():
        raise RuntimeError(
            "SCREENING_CREDENTIALS_FILE does not identify a readable file"
        )
    # The override is read in place. Credentials are never copied into this
    # repository, and the local mykey.env remains the default for ordinary runs.
    load_dotenv(credentials_file, override=True)
    key = os.getenv("CORNELL_API_KEY") or os.getenv("Cornell_API_Key")
    base_url = os.getenv("CORNELL_API_BASE_URL") or os.getenv("API_Base_URI")
    if not key:
        raise RuntimeError(
            "CORNELL_API_KEY (or Cornell_API_Key in mykey.env) is not configured"
        )
    if not base_url:
        raise RuntimeError(
            "CORNELL_API_BASE_URL (or API_Base_URI in mykey.env) is not configured"
        )
    client = client_factory(api_key=key, base_url=base_url, timeout=180)

    if name == "chatgpt":
        return TrackRuntime(
            name="chatgpt",
            client=client,
            # The audited protocol and downstream cache guard require this
            # exact Luna -> Sol -> Luna contract.  Keeping it non-overridable
            # prevents an expensive run from failing only at apply time.
            first_model=CHATGPT_FIRST_MODEL,
            second_model=CHATGPT_SECOND_MODEL,
            full_text_model=CHATGPT_FULL_TEXT_MODEL,
            api_style="responses",
        )
    if name == "deepseek":
        return TrackRuntime(
            name="deepseek",
            client=client,
            first_model=os.getenv("DEEPSEEK_FIRST_SCREEN_MODEL", DEEPSEEK_FIRST_MODEL),
            second_model=os.getenv("DEEPSEEK_SECOND_SCREEN_MODEL", DEEPSEEK_SECOND_MODEL),
            full_text_model=os.getenv("DEEPSEEK_FULL_TEXT_MODEL", DEEPSEEK_FULL_TEXT_MODEL),
            api_style="chat_completions",
        )
    raise AssertionError("validated screening track was not configured")


def utc_now() -> str:
    return datetime.now().astimezone().isoformat()


def load_json(path: Path, default: Any) -> Any:
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return default


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    temporary.replace(path)


def validation_status_packet(
    candidates: dict[str, Any],
    active_tracks: Iterable[str] = DEFAULT_ACTIVE_TRACK_NAMES,
    *,
    completed: bool = False,
) -> dict[str, Any]:
    """Describe the primary/validation state without fabricating model results."""
    tracks = tuple(dict.fromkeys(str(name) for name in active_tracks))
    unknown = sorted(set(tracks) - set(TRACK_NAMES))
    if unknown or "chatgpt" not in tracks:
        raise ValueError(
            "Active screening tracks must include chatgpt and contain only known tracks"
        )
    deepseek_active = "deepseek" in tracks
    status = "completed" if deepseek_active and completed else (
        "active" if deepseek_active else DEEPSEEK_VALIDATION_STATUS
    )
    return {
        "schema_version": 1,
        "created_at": utc_now(),
        "publication_date_start": candidates.get("publication_date_start"),
        "publication_date_end": candidates.get("publication_date_end"),
        "screening_mode": "dual" if deepseek_active else "chatgpt_only",
        "canonical_track": "chatgpt",
        "active_tracks": list(tracks),
        "validation": {
            "track": "deepseek",
            "role": "validation_only",
            "status": status,
            "reason": "" if deepseek_active else DEEPSEEK_VALIDATION_REASON,
            "results_available": bool(deepseek_active and completed),
            "required_models": {
                "first": DEEPSEEK_FIRST_MODEL,
                "second": DEEPSEEK_SECOND_MODEL,
                "full_text": DEEPSEEK_FULL_TEXT_MODEL,
            },
        },
    }


def write_validation_status(
    output_dir: Path,
    candidates: dict[str, Any],
    active_tracks: Iterable[str] = DEFAULT_ACTIVE_TRACK_NAMES,
    *,
    completed: bool = False,
) -> dict[str, Any]:
    packet = validation_status_packet(
        candidates, active_tracks, completed=completed
    )
    save_json(output_dir / "validation_status.json", packet)
    return packet


def screening_input_digest(stage: str, model: str, payload: Any) -> str:
    """Bind resumable packets to their exact source data and screening contract."""
    contracts = {
        "first": (FIRST_SYSTEM, FIRST_INSTRUCTIONS),
        "second": (SECOND_SYSTEM, SECOND_INSTRUCTIONS),
        "full_text": (FULL_TEXT_SYSTEM, FULL_TEXT_INSTRUCTIONS),
    }
    system, instructions = contracts[stage]
    canonical = {
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "stage": stage,
        "model": model,
        **monthly_profile.effort_record(model),
        "system": system,
        "instructions": instructions,
        "response_schema": response_schema(stage),
        "payload": payload,
    }
    encoded = json.dumps(
        canonical,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def first_input_digest(candidates: dict[str, Any], model: str) -> str:
    """Return the canonical first-screen digest for an immutable candidate packet."""
    return screening_input_digest(
        "first",
        model,
        {"candidates": candidates},
    )


def second_input_digest(
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    model: str,
) -> str:
    """Bind a second screen to the exact candidate and first-screen packets."""
    return screening_input_digest(
        "second",
        model,
        {
            "candidates": candidates,
            "first_model": first_packet.get("model"),
            "first_input_digest": first_packet.get("input_digest"),
            "first_results": first_packet.get("results", []),
        },
    )


def manual_full_text_source_key(context_id: Any) -> str:
    """Return the stable run-local source key for one screened context."""
    return f"manual:{one_line(context_id)}"


def full_text_source_key(
    context: dict[str, Any],
    sources: dict[str, dict[str, Any]],
) -> str:
    """Select PMC first, otherwise the explicitly bound authorized local source."""
    pmcid = one_line(context.get("pmcid"))
    if pmcid:
        return pmcid
    manual_key = manual_full_text_source_key(context.get("context_id"))
    return manual_key if manual_key in sources else ""


def full_text_source_manifest(
    sources: dict[str, dict[str, Any]],
    relevant_source_keys: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Create a durable, content- and provenance-bound source manifest."""
    manifest: dict[str, dict[str, Any]] = {}
    for source_key in sorted({str(value or "") for value in relevant_source_keys}):
        source = sources.get(source_key) or {
            "status": "no_pmcid" if not source_key else "unavailable",
            "text": "",
            "error": "",
        }
        text = str(source.get("text") or "")
        inferred_pmc = bool(source_key and source_key.upper().startswith("PMC"))
        source_type = one_line(source.get("source_type")) or (
            "pmc" if inferred_pmc else "unavailable"
        )
        provenance_url = one_line(source.get("provenance_url"))
        if not provenance_url and inferred_pmc:
            provenance_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{source_key}/"
        receipt = source.get("receipt") if isinstance(source.get("receipt"), dict) else {}
        manifest[source_key] = {
            "status": str(source.get("status") or "unavailable"),
            "characters": len(text),
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "error": one_line(source.get("error") or "")[:500],
            "source_type": source_type,
            "source_identifier": one_line(source.get("source_identifier"))
            or source_key,
            "pmid": one_line(source.get("pmid")),
            "context_id": one_line(source.get("context_id")),
            "provenance_url": provenance_url,
            "authorized_access_basis": one_line(
                source.get("authorized_access_basis")
            ),
            "text_file": one_line(source.get("text_file")),
            "raw_xml_file": one_line(source.get("raw_xml_file")),
            "receipt_file": one_line(source.get("receipt_file")),
            "receipt_sha256": one_line(receipt.get("receipt_sha256")),
            "raw_xml_sha256": one_line(receipt.get("raw_xml_sha256")),
            "matched_article_sha256": one_line(
                receipt.get("matched_article_sha256")
            ),
            "direct_body_sha256": one_line(receipt.get("direct_body_sha256")),
            "body_text_sha256": one_line(receipt.get("body_text_sha256")),
            "nested_articles_excluded": receipt.get("nested_articles_excluded")
            is True,
            "direct_main_article_body": receipt.get("direct_main_article_body")
            is True,
        }
    return manifest


def full_text_input_digest(
    second_packet: dict[str, Any],
    model: str,
    source_manifest: dict[str, dict[str, Any]],
    manual_adjudications: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Bind a full-text screen to its second screen and hashed source inputs."""
    return screening_input_digest(
        "full_text",
        model,
        {
            "second_model": second_packet.get("model"),
            "second_input_digest": second_packet.get("input_digest"),
            "second_results": second_packet.get("results", []),
            "source_manifest": source_manifest,
            "manual_adjudications": manual_adjudications or {},
        },
    )


def empty_usage(model: str) -> dict[str, Any]:
    return {
        "model": model,
        **monthly_profile.effort_record(model),
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "by_exposure": {},
        "call_ledger": [],
    }


_USAGE_LOCK = threading.Lock()


def _usage_value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _allocated_tokens(total: int, weights: dict[str, int]) -> dict[str, int]:
    """Allocate integer tokens by context count while preserving the exact total."""
    positive = {
        str(name): int(weight)
        for name, weight in weights.items()
        if str(name) and int(weight) > 0
    }
    denominator = sum(positive.values())
    if total <= 0 or denominator <= 0:
        return {name: 0 for name in positive}
    allocated = {
        name: total * weight // denominator for name, weight in positive.items()
    }
    remainder = total - sum(allocated.values())
    order = sorted(
        positive,
        key=lambda name: (-(total * positive[name] % denominator), name.casefold()),
    )
    for name in order[:remainder]:
        allocated[name] += 1
    return allocated


def _add_usage(
    usage: dict[str, Any],
    response: Any,
    exposure_weights: dict[str, int] | None = None,
) -> None:
    raw = getattr(response, "usage", None)
    input_tokens = int(
        _usage_value(raw, "input_tokens")
        or _usage_value(raw, "prompt_tokens")
        or 0
    )
    output_tokens = int(
        _usage_value(raw, "output_tokens")
        or _usage_value(raw, "completion_tokens")
        or 0
    )
    input_details = (
        _usage_value(raw, "input_tokens_details")
        or _usage_value(raw, "prompt_tokens_details")
    )
    cached_input = int(
        _usage_value(input_details, "cached_tokens")
        or _usage_value(raw, "cache_read_input_tokens")
        or _usage_value(raw, "prompt_cache_hit_tokens")
        or 0
    )
    cached_input = min(max(0, cached_input), max(0, input_tokens))
    output_details = (
        _usage_value(raw, "output_tokens_details")
        or _usage_value(raw, "completion_tokens_details")
    )
    reasoning = int(_usage_value(output_details, "reasoning_tokens", 0) or 0)
    weights = exposure_weights or {}
    cached_allocated = _allocated_tokens(cached_input, weights)
    uncached_allocated = _allocated_tokens(input_tokens - cached_input, weights)
    output_allocated = _allocated_tokens(output_tokens, weights)
    reasoning_allocated = _allocated_tokens(reasoning, weights)
    with _USAGE_LOCK:
        call_number = int(usage.get("calls") or 0) + 1
        usage["calls"] = call_number
        usage["input_tokens"] = int(usage.get("input_tokens") or 0) + input_tokens
        usage["cached_input_tokens"] = (
            int(usage.get("cached_input_tokens") or 0) + cached_input
        )
        usage["output_tokens"] = int(usage.get("output_tokens") or 0) + output_tokens
        usage["reasoning_tokens"] = int(usage.get("reasoning_tokens") or 0) + reasoning
        by_exposure = usage.setdefault("by_exposure", {})
        for exposure in sorted(weights, key=str.casefold):
            entry = by_exposure.setdefault(
                exposure,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
            )
            entry["calls"] = int(entry.get("calls") or 0) + 1
            entry["input_tokens"] = int(entry.get("input_tokens") or 0) + (
                cached_allocated.get(exposure, 0)
                + uncached_allocated.get(exposure, 0)
            )
            entry["cached_input_tokens"] = int(
                entry.get("cached_input_tokens") or 0
            ) + cached_allocated.get(exposure, 0)
            entry["output_tokens"] = int(entry.get("output_tokens") or 0) + (
                output_allocated.get(exposure, 0)
            )
            entry["reasoning_tokens"] = int(
                entry.get("reasoning_tokens") or 0
            ) + reasoning_allocated.get(exposure, 0)
        usage.setdefault("call_ledger", []).append(
            {
                "call": call_number,
                "model": str(usage.get("model") or ""),
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input,
                "output_tokens": output_tokens,
                "reasoning_tokens": reasoning,
                "by_exposure": {
                    exposure: {
                        "input_tokens": cached_allocated.get(exposure, 0)
                        + uncached_allocated.get(exposure, 0),
                        "cached_input_tokens": cached_allocated.get(exposure, 0),
                        "output_tokens": output_allocated.get(exposure, 0),
                        "reasoning_tokens": reasoning_allocated.get(exposure, 0),
                    }
                    for exposure in sorted(weights, key=str.casefold)
                },
            }
        )


def validate_usage_semantics(usage: Any, model: str) -> None:
    """Reconcile aggregate token accounting against an immutable call ledger."""
    expected_fields = {
        "model",
        "calls",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "by_exposure",
        "call_ledger",
    }
    if not isinstance(usage, dict) or set(usage) != expected_fields:
        raise ScreeningValidationError("Screening usage has invalid fields")
    if usage.get("model") != model:
        raise ScreeningValidationError("Screening usage has the wrong model")
    numeric_fields = (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_tokens",
    )
    for field in ("calls", *numeric_fields):
        value = usage.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ScreeningValidationError(f"Screening usage {field} is invalid")
    ledger = usage.get("call_ledger")
    if not isinstance(ledger, list) or len(ledger) != usage["calls"]:
        raise ScreeningValidationError(
            "Screening usage call count does not match its ledger"
        )
    totals = {field: 0 for field in numeric_fields}
    by_exposure: dict[str, dict[str, int]] = {}
    for index, entry in enumerate(ledger, start=1):
        if not isinstance(entry, dict) or set(entry) != {
            "call",
            "model",
            *numeric_fields,
            "by_exposure",
        }:
            raise ScreeningValidationError("Screening usage ledger entry is invalid")
        if entry.get("call") != index or entry.get("model") != model:
            raise ScreeningValidationError("Screening usage ledger sequence is invalid")
        for field in numeric_fields:
            value = entry.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ScreeningValidationError(
                    f"Screening usage ledger {field} is invalid"
                )
            totals[field] += value
        if entry["cached_input_tokens"] > entry["input_tokens"]:
            raise ScreeningValidationError(
                "Cached input tokens exceed total input tokens"
            )
        allocations = entry.get("by_exposure")
        if not isinstance(allocations, dict):
            raise ScreeningValidationError("Screening usage exposure ledger is invalid")
        allocated_totals = {field: 0 for field in numeric_fields}
        for exposure, raw in allocations.items():
            if not str(exposure).strip() or not isinstance(raw, dict) or set(raw) != set(
                numeric_fields
            ):
                raise ScreeningValidationError(
                    "Screening usage exposure allocation is invalid"
                )
            target = by_exposure.setdefault(
                str(exposure), {"calls": 0, **{field: 0 for field in numeric_fields}}
            )
            target["calls"] += 1
            for field in numeric_fields:
                value = raw.get(field)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ScreeningValidationError(
                        "Screening usage exposure token allocation is invalid"
                    )
                allocated_totals[field] += value
                target[field] += value
        if allocations and allocated_totals != {
            field: entry[field] for field in numeric_fields
        }:
            raise ScreeningValidationError(
                "Screening usage exposure allocation does not preserve call totals"
            )
    if totals != {field: usage[field] for field in numeric_fields}:
        raise ScreeningValidationError(
            "Screening usage aggregates do not match the call ledger"
        )
    if usage.get("by_exposure") != by_exposure:
        raise ScreeningValidationError(
            "Screening usage exposure aggregates do not match the call ledger"
        )


def _stage_results(packet: dict[str, Any], *, progress: bool) -> list[dict[str, Any]]:
    if progress:
        mapping = packet.get("results_by_context")
        if not isinstance(mapping, dict):
            raise ScreeningValidationError("Progress packet lacks results_by_context")
        results: list[dict[str, Any]] = []
        for key, item in mapping.items():
            if not isinstance(item, dict) or str(key) != str(
                item.get("context_id") or ""
            ):
                raise ScreeningValidationError(
                    "Progress result key/context binding is invalid"
                )
            results.append(item)
        return results
    results = packet.get("results")
    if not isinstance(results, list) or any(
        not isinstance(item, dict) for item in results
    ):
        raise ScreeningValidationError("Completed packet lacks valid results")
    return list(results)


def prompt_contract_digest(stage: str, model: str) -> str:
    return screening_input_digest(
        stage,
        model,
        {"semantic_prompt_contract_only": True},
    )


def seal_stage_packet(
    packet: dict[str, Any],
    *,
    stage: str,
    model: str,
    results: list[dict[str, Any]],
    expected_context_ids: Iterable[str],
    progress: bool = False,
) -> dict[str, Any]:
    expected = {str(value) for value in expected_context_ids}
    actual = [str(item.get("context_id") or "") for item in results]
    actual_set = set(actual)
    if (
        len(actual) != len(actual_set)
        or not actual_set.issubset(expected)
        or (not progress and actual_set != expected)
    ):
        raise ScreeningValidationError(f"Cannot seal invalid {stage} context set")
    validate_usage_semantics(packet.get("usage"), model)
    packet["schema_version"] = SCREENING_PACKET_SCHEMA_VERSION
    packet["semantic_contract_version"] = SEMANTIC_CONTRACT_VERSION
    packet["prompt_contract_digest"] = prompt_contract_digest(stage, model)
    packet["expected_context_ids_digest"] = digest_strings(expected)
    packet["completed_context_ids_digest"] = digest_strings(actual_set)
    packet["results_digest"] = digest_json(
        sorted(results, key=lambda item: item["context_id"])
    )
    packet["usage_digest"] = digest_json(packet.get("usage"))
    packet["result_units"] = result_units(
        results,
        stage=stage,
        model=model,
        input_digest=str(packet.get("input_digest") or ""),
    )
    unsigned = {key: value for key, value in packet.items() if key != "packet_digest"}
    packet["packet_digest"] = digest_json(unsigned)
    return packet


def validate_stage_packet_seal(
    packet: dict[str, Any],
    *,
    stage: str,
    model: str,
    expected_context_ids: Iterable[str],
    progress: bool = False,
) -> list[dict[str, Any]]:
    results = _stage_results(packet, progress=progress)
    expected = {str(value) for value in expected_context_ids}
    actual = [str(item.get("context_id") or "") for item in results]
    actual_set = set(actual)
    if packet.get("schema_version") != SCREENING_PACKET_SCHEMA_VERSION:
        raise ScreeningValidationError(f"{stage} packet schema is stale")
    if packet.get("semantic_contract_version") != SEMANTIC_CONTRACT_VERSION:
        raise ScreeningValidationError(f"{stage} semantic contract is stale")
    if packet.get("prompt_contract_digest") != prompt_contract_digest(stage, model):
        raise ScreeningValidationError(f"{stage} prompt contract is stale")
    if packet.get("model") != model:
        raise ScreeningValidationError(f"{stage} packet model is invalid")
    validate_usage_semantics(packet.get("usage"), model)
    if (
        len(actual) != len(actual_set)
        or not actual_set.issubset(expected)
        or (not progress and actual_set != expected)
    ):
        raise ScreeningValidationError(
            f"{stage} context lineage mismatch: wrong exact context set"
        )
    if packet.get("expected_context_ids_digest") != digest_strings(expected):
        raise ScreeningValidationError(f"{stage} expected-context digest is invalid")
    if packet.get("completed_context_ids_digest") != digest_strings(actual_set):
        raise ScreeningValidationError(f"{stage} completed-context digest is invalid")
    if packet.get("results_digest") != digest_json(
        sorted(results, key=lambda item: item["context_id"])
    ):
        raise ScreeningValidationError(f"{stage} results digest is invalid")
    if packet.get("usage_digest") != digest_json(packet.get("usage")):
        raise ScreeningValidationError(f"{stage} usage digest is invalid")
    try:
        validate_result_units(
            results,
            packet.get("result_units"),
            stage=stage,
            model=model,
            input_digest=str(packet.get("input_digest") or ""),
        )
    except ValueError as exc:
        raise ScreeningValidationError(str(exc)) from exc
    unsigned = {key: value for key, value in packet.items() if key != "packet_digest"}
    if packet.get("packet_digest") != digest_json(unsigned):
        raise ScreeningValidationError(f"{stage} packet digest is invalid")
    return results


def json_from_text(value: str) -> dict[str, Any]:
    text = str(value or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        payload = json.loads(text[start : end + 1])
    if not isinstance(payload, dict):
        raise ScreeningValidationError("Model response must be a JSON object")
    return payload


def _nullable(*types: str) -> dict[str, Any]:
    return {"type": list(types) + ["null"]}


def _evidence_schema() -> dict[str, Any]:
    entry = {
        "type": ["object", "null"],
        "properties": {
            "excerpt": {"type": "string"},
            "source": {"type": "string", "enum": ["abstract", "full_text"]},
            "url": {"type": "string"},
            "location": {"type": "string"},
        },
        "required": ["excerpt", "source", "url", "location"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {field: entry for field in EVIDENCE_FIELDS},
        "required": list(EVIDENCE_FIELDS),
        "additionalProperties": False,
    }


def _extraction_schema(*, allow_additional_records: bool = True) -> dict[str, Any]:
    properties = {
        "effect_size": _nullable("number"),
        "effect_type": _nullable("string"),
        "ci_lower": _nullable("number"),
        "ci_upper": _nullable("number"),
        "p_value": _nullable("number", "string"),
        "total_n": _nullable("number"),
        "cases": _nullable("number"),
        "comparison_type": _nullable("string"),
        "comparison_direction": {
            "type": ["string", "null"],
            "enum": [
                "higher_vs_lower",
                "lower_vs_higher",
                "per_unit_increase",
                None,
            ],
        },
        "comparison_group": _nullable("string"),
        "reference_group": _nullable("string"),
        "unit": _nullable("string"),
        "scale": _nullable("string"),
        "adjusted_model": _nullable("string"),
        "subgroup": _nullable("string"),
        "stratum": _nullable("string"),
        "standard_error": _nullable("number"),
        "design": _nullable("string"),
        "timing": _nullable("string"),
        "continent": _nullable("string"),
        "country": _nullable("string"),
        "population": _nullable("string"),
        "gender": {
            "type": "string",
            "enum": ["Male", "Female", "Mixed", "NA"],
        },
        "smoking_status": {
            "type": "string",
            "enum": ["never smoker", "previous smoker", "current smoker", "NA"],
        },
        "exposure_quantification": _nullable("string"),
        "exposure_subtype": {
            "type": "string",
            "enum": [
                "whole_food",
                "dietary_component",
                "human_biomarker",
                "supplement",
                "mixed_or_unclear",
            ],
        },
        "exposure_measurement_type": {
            "type": "string",
            "enum": ["dietary_intake", "human_biospecimen", "unclear"],
        },
        "needs_inversion": {"type": "boolean"},
        "evidence": _evidence_schema(),
    }
    if allow_additional_records:
        additional_record_schema = _extraction_schema(
            allow_additional_records=False
        )
        additional_record_schema["type"] = "object"
        properties["additional_records"] = {
            "type": "array",
            "items": additional_record_schema,
        }
    return {
        "type": ["object", "null"],
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _jbi_schema() -> dict[str, Any]:
    answers = {f"q{index}": {"type": "string", "enum": ["Yes", "No", "Unclear", "NA"]} for index in range(1, 14)}
    return {
        "type": ["object", "null"],
        "properties": {
            "checklist_type": {
                "type": "string",
                "enum": list(JBI_TOTALS),
            },
            "answers": {
                "type": "object",
                "properties": answers,
                "required": list(answers),
                "additionalProperties": False,
            },
        },
        "required": ["checklist_type", "answers"],
        "additionalProperties": False,
    }


def response_schema(stage: str) -> dict[str, Any]:
    if stage == "first":
        item_properties = {
            "context_id": {"type": "string"},
            "decision": {"type": "string", "enum": ["PASS", "FAIL"]},
            "reason": {"type": "string"},
        }
    elif stage == "second":
        item_properties = {
            "context_id": {"type": "string"},
            "eligibility": {"type": "string", "enum": ["INCLUDE", "EXCLUDE"]},
            "exclusion_code": {"type": ["string", "null"]},
            "reason": {"type": "string"},
            "extraction": _extraction_schema(),
            "jbi": _jbi_schema(),
        }
    elif stage == "full_text":
        item_properties = {
            "context_id": {"type": "string"},
            "status": {"type": "string", "enum": ["INCLUDE", "EXCLUDE"]},
            "exclusion_code": {"type": ["string", "null"]},
            "reason": {"type": "string"},
            "reaffirms_r2_estimate": {"type": "boolean"},
            "r2_estimate_identity_digest": {"type": ["string", "null"]},
            "extraction": _extraction_schema(),
            "jbi": _jbi_schema(),
        }
    else:
        raise ValueError(stage)
    schema = {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": item_properties,
                    "required": list(item_properties),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    }
    return {
        "type": "json_schema",
        "name": f"monthly_{stage}_screen",
        "strict": True,
        "schema": schema,
    }


def _validate_raw_model_response_shape(payload: Any, stage: str) -> None:
    """Enforce the strict JSON schema for providers without schema enforcement."""
    stage_fields = {
        "first": {"context_id", "decision", "reason"},
        "second": {
            "context_id",
            "eligibility",
            "exclusion_code",
            "reason",
            "extraction",
            "jbi",
        },
        "full_text": {
            "context_id",
            "status",
            "exclusion_code",
            "reason",
            "reaffirms_r2_estimate",
            "r2_estimate_identity_digest",
            "extraction",
            "jbi",
        },
    }
    if stage not in stage_fields:
        raise ScreeningValidationError(f"Unknown screening stage: {stage}")
    if not isinstance(payload, dict) or set(payload) != {"results"}:
        raise ScreeningValidationError(
            "Model response must contain exactly the results array"
        )
    results = payload.get("results")
    if not isinstance(results, list):
        raise ScreeningValidationError("Model results must be an array")

    extraction_fields = {*EXTRACTION_FIELDS, "evidence"}
    evidence_entry_fields = {"excerpt", "source", "url", "location"}

    def validate_extraction(raw: Any, *, allow_additional: bool) -> None:
        if raw is None:
            return
        expected_fields = set(extraction_fields)
        if allow_additional:
            expected_fields.add("additional_records")
        if not isinstance(raw, dict) or set(raw) != expected_fields:
            raise ScreeningValidationError(
                "Model extraction has missing or unexpected fields"
            )
        evidence = raw.get("evidence")
        if not isinstance(evidence, dict) or set(evidence) != set(EVIDENCE_FIELDS):
            raise ScreeningValidationError(
                "Model extraction evidence has missing or unexpected fields"
            )
        for field, entry in evidence.items():
            if entry is not None and (
                not isinstance(entry, dict) or set(entry) != evidence_entry_fields
            ):
                raise ScreeningValidationError(
                    f"Model evidence for {field} has missing or unexpected fields"
                )
        if allow_additional:
            additional = raw.get("additional_records")
            if not isinstance(additional, list):
                raise ScreeningValidationError(
                    "Model additional_records must be an array"
                )
            for record in additional:
                validate_extraction(record, allow_additional=False)

    for item in results:
        if not isinstance(item, dict) or set(item) != stage_fields[stage]:
            raise ScreeningValidationError(
                f"Model {stage} result has missing or unexpected fields"
            )
        if stage == "first":
            continue
        validate_extraction(item.get("extraction"), allow_additional=True)
        jbi = item.get("jbi")
        if jbi is not None:
            if not isinstance(jbi, dict) or set(jbi) != {
                "checklist_type",
                "answers",
            }:
                raise ScreeningValidationError(
                    "Model JBI appraisal has missing or unexpected fields"
                )
            answers = jbi.get("answers")
            expected_answers = {f"q{index}" for index in range(1, 14)}
            if not isinstance(answers, dict) or set(answers) != expected_answers:
                raise ScreeningValidationError(
                    "Model JBI answers have missing or unexpected fields"
                )


def call_json(
    runtime: TrackRuntime,
    stage: str,
    system: str,
    prompt: str,
    usage: dict[str, Any],
    *,
    exposure_weights: dict[str, int] | None = None,
    on_usage: Callable[[], None] | None = None,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """Call Responses for ChatGPT and an isolated compatible client for DeepSeek."""
    model = runtime.model_for(stage)
    schema = response_schema(stage)
    contracted_prompt = (
        prompt
        + "\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. "
        "Include every required property, use null for unavailable values, and do not add prose.\n"
        + json.dumps(schema["schema"], ensure_ascii=False, separators=(",", ":"))
    )
    last_error: Exception | None = None
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")
    for attempt in range(max_attempts):
        try:
            if runtime.api_style == "responses":
                response = runtime.client.responses.create(
                    model=model,
                    **monthly_profile.request_options(model, responses=True),
                    instructions=system,
                    input=contracted_prompt,
                    text={"format": schema},
                    store=False,
                )
                content = response.output_text
            elif runtime.api_style == "chat_completions":
                response = runtime.client.chat.completions.create(
                    model=model,
                    **monthly_profile.request_options(model),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": contracted_prompt},
                    ],
                    response_format={"type": "json_object"},
                    max_tokens=8192 if stage == "first" else 32768,
                )
                content = response.choices[0].message.content
            else:
                raise RuntimeError(f"Unsupported API style: {runtime.api_style}")
            reported = monthly_profile.reported_effort(response)
            if monthly_profile.requested_effort(model):
                with _USAGE_LOCK:
                    counts = usage.setdefault("reasoning_effort_reported_counts", {})
                    key = reported if reported is not None else "unreported"
                    counts[key] = counts.get(key, 0) + 1
            _add_usage(usage, response, exposure_weights)
            if on_usage is not None:
                try:
                    on_usage()
                except OSError as exc:  # never repeat a billed call for a local I/O error
                    print(f"WARNING: usage checkpoint could not be written: {exc}", flush=True)
            monthly_profile.verify_reported(model, getattr(response, "model", None), reported)
            return json_from_text(content)
        except monthly_profile.ResponsePolicyMismatch:
            raise
        except Exception as exc:  # pragma: no cover - retry timing is integration-only
            last_error = exc
            if _is_transient_gateway_error(exc):
                raise ScreeningGatewayError(
                    f"{runtime.name} {stage} gateway call failed: {exc}"
                ) from exc
            if attempt + 1 < max_attempts:
                time.sleep(2**attempt)
    message = f"{runtime.name} {stage} call failed after retries: {last_error}"
    if _is_transient_gateway_error(last_error):
        raise ScreeningGatewayError(message) from last_error
    if isinstance(last_error, (json.JSONDecodeError, ScreeningValidationError)):
        raise ScreeningResponseError(message) from last_error
    raise RuntimeError(message) from last_error


def _is_transient_gateway_error(error: Exception | None) -> bool:
    """Distinguish retryable transport/gateway failures from bad model output."""
    if error is None:
        return False
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    module = type(error).__module__.casefold()
    name = type(error).__name__.casefold()
    message = str(error).casefold()
    if module.startswith(("httpx", "httpcore")):
        return True
    if any(
        token in name
        for token in (
            "apiconnection",
            "apitimeout",
            "ratelimit",
            "internalserver",
            "serviceunavailable",
        )
    ):
        return True
    status_code = getattr(error, "status_code", None)
    if status_code == 429 or isinstance(status_code, int) and status_code >= 500:
        return True
    return any(
        token in message
        for token in (
            "connection error",
            "connection reset",
            "connection refused",
            "timed out",
            "timeout",
            "rate limit",
            "too many requests",
            "bad gateway",
            "service unavailable",
            "gateway timeout",
            "temporarily unavailable",
        )
    )


def context_id(pmid: str, exposure: str, cancer: str) -> str:
    return f"{pmid}|{exposure}|{cancer}"


def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def one_sentence(value: Any) -> str:
    result = one_line(value)
    if not result:
        raise ScreeningValidationError("A non-empty one-sentence reason is required")
    # ``St. John's wort`` and the catalog spelling ``St. John wort`` contain
    # an abbreviation period, not a sentence boundary.  Mask only that exact
    # botanical-name prefix for boundary detection and preserve the reason.
    boundary_text = re.sub(
        r"\bSt\.(?=\s+John(?:['’]s)?\b)",
        "St",
        result,
        flags=re.IGNORECASE,
    )
    boundary_text = re.sub(
        r"\bvs\.(?=\s+[A-Z0-9])",
        "vs",
        boundary_text,
        flags=re.IGNORECASE,
    )
    # ``U.S. Preventive Services Task Force`` is one proper-name phrase.  Mask
    # only this exact institutional prefix so a genuine sentence ending in
    # ``U.S.`` is still detected normally.
    boundary_text = re.sub(
        r"\bU\.S\.(?=\s+Preventive\s+Services\s+Task\s+Force\b)",
        "US",
        boundary_text,
        flags=re.IGNORECASE,
    )
    if re.search(r"[.!?]\s+[A-Z]", boundary_text):
        raise ScreeningValidationError(f"Reason contains multiple sentences: {result!r}")
    if result[-1] not in ".!?":
        result += "."
    return result


def protocol_exclusion(article: dict[str, Any]) -> tuple[str, str] | None:
    text = " ".join(
        [
            str(article.get("title") or ""),
            str(article.get("abstract") or ""),
            " ".join(str(value) for value in article.get("mesh", [])),
        ]
    ).casefold()
    text = text.translate(str.maketrans({"–": "-", "—": "-", "−": "-", "×": "x"}))
    if re.search(
        r"\bmendelian randomi[sz]ation\b|"
        r"\b(?:two[- ]sample|bidirectional|multivariable)\s+mr\b|"
        r"\bmr\s+(?:analysis|study|design|approach)\b|"
        r"\bgenetically\s+(?:predicted|proxied|instrumented)\b|"
        r"\bgenetic(?:ally derived)?\s+instrument(?:al variable)?s?\b|"
        r"\b(?:genetic variants?|snps?)\b.{0,80}\binstrumental variables?\b|"
        r"\binstrumental[- ]variable(?:s| analysis)?\b.{0,80}\b(?:genetic variants?|snps?)\b",
        text,
    ):
        return (
            "S2-MENDELIAN-RANDOMIZATION",
            "The report uses Mendelian randomization or genetic instruments, which this protocol excludes.",
        )
    if re.search(
        r"\b(?:gene|genotype|snp|polymorphism|rs\d+)\s*[-x ]\s*"
        r"(?:diet|nutrient|exposure|environment)\s+interaction\b|"
        r"\b(?:diet|nutrient|exposure|environment)\s*[-x ]\s*"
        r"(?:gene|genotype|snp|polymorphism|rs\d+)\s+interaction\b|"
        r"\bgenotype[- ]stratified\b|"
        r"\bstratif(?:ied|ication)\b.{0,100}\b(?:gene|genotype|snp|polymorphism|rs\d+)\b|"
        r"\beffect\s+modification\s+by\s+(?:gene|genotype|snp|polymorphism|rs\d+)\b|"
        r"\b(?:association|effect)\b.{0,60}\b(?:differed|varied|modified)\b.{0,40}\b(?:gene|genotype|snp|polymorphism|rs\d+)\b|"
        r"\b(?:gene|genotype|snp|polymorphism|rs\d+)\b.{0,40}\bmodif(?:y|ies|ied|ication)\b.{0,60}\bassociation\b|"
        r"\b(?:gene|genotype|snp|polymorphism)\s+by\s+(?:diet|nutrient|exposure|environment)\s+interaction\b|"
        r"\binteraction\b.{0,100}\b(?:gene|genotype|snp|polymorphism|rs\d+)\b|"
        r"\bg\s*[*x]\s*e\b",
        text,
    ):
        return (
            "S2-GENOTYPE-INTERACTION",
            "The report centers on a genotype-stratified or gene-exposure interaction, which this protocol excludes.",
        )
    return None


_protocol_exclusion = protocol_exclusion


def expected_contexts(candidates: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return canonical, respiratory-cancer-only contexts from a candidate packet.

    Candidate disease aliases are accepted at this trust boundary and replaced
    with the canonical name from the authoritative lifetime-incidence CSV.
    Unknown, ambiguous, malformed, and duplicate canonical contexts are
    rejected before any model call can be made.
    """
    if not isinstance(candidates, dict):
        raise ScreeningValidationError("Candidate packet must be an object")
    articles = candidates.get("articles", [])
    if not isinstance(articles, list):
        raise ScreeningValidationError("Candidate packet articles must be an array")

    expected: dict[str, dict[str, Any]] = {}
    for article_index, article in enumerate(articles, start=1):
        if not isinstance(article, dict):
            raise ScreeningValidationError(
                f"Candidate article {article_index} must be an object"
            )
        pmid = str(article.get("pmid") or "")
        protocol_exclusion_value = protocol_exclusion(article)
        contexts = article.get("candidate_contexts", [])
        if not isinstance(contexts, list):
            raise ScreeningValidationError(
                f"Candidate article {article_index} contexts must be an array"
            )
        for context_index, context in enumerate(contexts, start=1):
            if not isinstance(context, dict):
                raise ScreeningValidationError(
                    f"Candidate article {article_index} context {context_index} must be an object"
                )
            exposure = one_line(context.get("exposure"))
            if not exposure:
                raise ScreeningValidationError(
                    f"Candidate article {article_index} context {context_index} lacks an exposure"
                )
            raw_disease = context.get("cancer")
            try:
                cancer = canonical_disease_name(raw_disease)
            except ValueError as exc:
                raise ScreeningValidationError(
                    f"Candidate article {article_index} context {context_index} is outside "
                    f"the respiratory cancer allowlist: {exc}"
                ) from exc
            outcome = one_line(context.get("outcome") or "Incidence")
            if outcome.casefold() != "incidence":
                raise ScreeningValidationError(
                    f"Candidate article {article_index} context {context_index} has unsupported "
                    f"outcome {outcome!r}; only respiratory cancer incidence is allowed"
                )
            cid = context_id(pmid, exposure, cancer)
            if cid in expected:
                raise ScreeningValidationError(
                    f"Duplicate canonical candidate context: {cid}"
                )
            expected[cid] = {
                "context_id": cid,
                "pmid": pmid,
                "pmcid": article.get("pmcid") or "",
                "published_date": article.get("published_date") or "Unknown",
                "title": article.get("title") or "",
                "authors": article.get("authors") or [],
                "journal": article.get("journal") or "",
                "pubmed_url": article.get("pubmed_url")
                or (f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/" if pmid else ""),
                "exposure": exposure,
                "cancer": cancer,
                "outcome": "Incidence",
                "reclassification_roles": context.get(
                    "reclassification_roles"
                ) or [],
                "approved_target_for_sources": context.get(
                    "approved_target_for_sources"
                ) or [],
                "classification_instruction": context.get(
                    "classification_instruction"
                ) or "",
                "protocol_exclusion": protocol_exclusion_value,
                "_abstract_text": " ".join(
                    [str(article.get("title") or ""), str(article.get("abstract") or "")]
                ),
            }
    return expected


def validate_packet_disease_scope(
    packet: dict[str, Any],
    *,
    stage: str,
) -> list[dict[str, Any]]:
    """Validate and canonically copy every result in a screening packet.

    This is a second trust boundary for resumable/stale packets.  A result must
    carry enough identity fields to reconstruct its canonical context ID, and
    that ID must already use the canonical respiratory disease name.  The
    returned copies normalize any accepted alias in the redundant ``cancer``
    field for safe downstream cache grouping.
    """
    if not isinstance(packet, dict):
        raise ScreeningValidationError(f"{stage} packet must be an object")
    results = packet.get("results")
    if not isinstance(results, list):
        raise ScreeningValidationError(f"{stage} packet results must be an array")

    normalized: list[dict[str, Any]] = []
    identifiers: set[str] = set()
    for index, item in enumerate(results, start=1):
        if not isinstance(item, dict):
            raise ScreeningValidationError(
                f"{stage} result {index} must be an object"
            )
        actual_cid = str(item.get("context_id") or "")
        cid_parts = actual_cid.split("|", 2)
        if len(cid_parts) != 3 or not all(cid_parts):
            raise ScreeningValidationError(
                f"{stage} result {index} has malformed context_id {actual_cid!r}"
            )
        cid_pmid, cid_exposure, cid_cancer = cid_parts
        pmid = str(item.get("pmid") or cid_pmid)
        exposure = one_line(item.get("exposure") or cid_exposure)
        raw_cancer = item.get("cancer") or cid_cancer
        try:
            cancer = canonical_disease_name(raw_cancer)
        except ValueError as exc:
            raise ScreeningValidationError(
                f"{stage} result {index} is outside the respiratory cancer allowlist: {exc}"
            ) from exc
        expected_cid = context_id(pmid, exposure, cancer)
        if actual_cid != expected_cid:
            raise ScreeningValidationError(
                f"{stage} result {index} has noncanonical context_id {actual_cid!r}; "
                f"expected {expected_cid!r}"
            )
        if actual_cid in identifiers:
            raise ScreeningValidationError(
                f"{stage} packet contains duplicate context_id {actual_cid!r}"
            )
        outcome = one_line(item.get("outcome") or "Incidence")
        if outcome.casefold() != "incidence":
            raise ScreeningValidationError(
                f"{stage} result {index} has unsupported outcome {outcome!r}; "
                "only respiratory cancer incidence is allowed"
            )
        identifiers.add(actual_cid)
        normalized.append({**item, "cancer": cancer, "outcome": "Incidence"})
    return normalized


def _exact_results(payload: dict[str, Any], expected: Iterable[str]) -> dict[str, dict[str, Any]]:
    try:
        results = exact_model_results(payload, expected)
    except ValueError as exc:
        raise ScreeningValidationError(str(exc)) from exc
    return {str(item["context_id"]): item for item in results}


def _strict_jbi(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreeningValidationError("Included records require a JBI object")
    checklist = str(raw.get("checklist_type") or "").lower()
    if checklist not in JBI_TOTALS:
        raise ScreeningValidationError(f"Invalid JBI checklist_type: {checklist!r}")
    supplied = raw.get("answers")
    if not isinstance(supplied, dict):
        raise ScreeningValidationError("JBI answers must be an object")
    answers: dict[str, str] = {}
    allowed = {"Yes", "No", "Unclear", "NA"}
    for index in range(1, 14):
        key = f"q{index}"
        answer = supplied.get(key)
        if answer not in allowed:
            raise ScreeningValidationError(f"Missing or invalid JBI answer {key}: {answer!r}")
        if index > JBI_TOTALS[checklist] and answer != "NA":
            raise ScreeningValidationError(
                f"JBI {key} is beyond the {checklist} checklist and must be NA"
            )
        answers[key] = answer
    total = JBI_TOTALS[checklist]
    applicable = [answers[f"q{index}"] for index in range(1, total + 1)]
    # NA/Unclear/No receive no credit. Removing NA from the denominator allowed
    # a response with one Yes and ten NA answers to be mislabeled Good and skip
    # the required Fair full-text escalation.
    score = round(100 * sum(answer == "Yes" for answer in applicable) / total, 1)
    grade = "Good" if score > 80 else "Moderate" if score >= 51 else "Fair"
    return {
        "checklist_type": checklist,
        "answers": answers,
        "score_percent": score,
        "grade": grade,
    }


def _number_or_none(value: Any, field: str) -> int | float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ScreeningValidationError(f"Boolean is not a valid {field} value")
    cleaned = (
        str(value)
        .strip()
        .replace(",", "")
        .replace("−", "-")
        .replace("≤", "<=")
        .replace("≥", ">=")
    )
    if field == "p_value" and cleaned.casefold() in {
        "ns",
        "not significant",
        "not statistically significant",
        "non-significant",
        "nonsignificant",
    }:
        return None
    if cleaned.casefold() in {
        "na",
        "n/a",
        "nr",
        "not reported",
        "not available",
        "unknown",
        "unclear",
        "none",
        "null",
    }:
        return None
    if field == "p_value":
        cleaned = re.sub(
            r"^p\s*(?:(?:-\s*)?(?:value|trend)|for\s+trend)?\s*[:=]?\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"^[<>]=?\s*", "", cleaned)
        cleaned = re.sub(
            r"\s*(?:\(\s*(?:p\s*[- ]?\s*)?trend\s*\)|(?:p\s*[- ]?\s*)?trend)\s*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    try:
        number = float(cleaned)
    except ValueError as exc:
        raise ScreeningValidationError(f"{field} must be numeric or null, not {value!r}") from exc
    if not math.isfinite(number):
        raise ScreeningValidationError(f"{field} must be finite")
    if field in {"total_n", "cases"}:
        if number <= 0 or not number.is_integer():
            raise ScreeningValidationError(f"{field} must be a positive whole number")
        return int(number)
    if field == "p_value":
        if not 0 < number <= 1:
            raise ScreeningValidationError(
                "p_value must be greater than zero and at most one"
            )
    elif field in {"effect_size", "ci_lower", "ci_upper"} and number <= 0:
        # A ratio and its confidence limits cannot be non-positive.  Treat a
        # model's zero placeholder as missing so the context can be retained
        # for audit/full-text follow-up instead of failing the whole screen.
        return None
    elif number <= 0:
        raise ScreeningValidationError(f"{field} must be greater than zero")
    return int(number) if number.is_integer() else number


def _normalise_evidence(
    raw: Any,
    *,
    required_source: str | None = None,
    source_text: str | None = None,
    source_identifier: str | None = None,
    source_url: str | None = None,
) -> dict[str, dict[str, str] | None]:
    if not isinstance(raw, dict):
        raise ScreeningValidationError("Extraction evidence must be an object")
    evidence: dict[str, dict[str, str] | None] = {}
    for field in EVIDENCE_FIELDS:
        value = raw.get(field)
        if value is None:
            evidence[field] = None
            continue
        if not isinstance(value, dict):
            raise ScreeningValidationError(f"Evidence for {field} must be an object or null")
        entry = {key: one_line(value.get(key)) for key in ("excerpt", "source", "url", "location")}
        if not all(entry[key] for key in ("source", "url", "location")):
            raise ScreeningValidationError(f"Evidence for {field} is missing source/url/location")
        if entry["source"] not in {"abstract", "full_text"}:
            raise ScreeningValidationError(f"Invalid evidence source for {field}: {entry['source']}")
        if required_source and entry["source"] != required_source:
            raise ScreeningValidationError(
                f"Evidence for {field} must cite {required_source}, not {entry['source']}"
            )
        if not entry["url"].startswith("https://"):
            raise ScreeningValidationError(f"Evidence URL for {field} must be HTTPS")
        parsed = urlparse(entry["url"])
        # Canonicalize only the official legacy route for this exact PMC article.
        legacy_pmc = re.fullmatch(r"/pmc/articles/(PMC[0-9]+)/?", parsed.path, flags=re.IGNORECASE)
        if (
            entry["source"] == "full_text"
            and parsed.netloc in {"www.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov"}
            and legacy_pmc and source_identifier
            and legacy_pmc.group(1).casefold() == source_identifier.casefold()
            and not parsed.query
        ):
            entry["url"] = f"https://pmc.ncbi.nlm.nih.gov/articles/{source_identifier.upper()}/"
            if parsed.fragment:
                entry["url"] += "#" + parsed.fragment
            parsed = urlparse(entry["url"])
        if entry["source"] == "full_text" and source_url:
            if entry["url"] != source_url:
                raise ScreeningValidationError(
                    f"Evidence URL for {field} must match the supplied full-text provenance URL"
                )
        else:
            required_host = (
                "pubmed.ncbi.nlm.nih.gov"
                if entry["source"] == "abstract"
                else "pmc.ncbi.nlm.nih.gov"
            )
            if parsed.hostname != required_host:
                raise ScreeningValidationError(
                    f"Evidence URL for {field} must use {required_host}"
                )
            path_segments = {
                segment.casefold() for segment in parsed.path.split("/") if segment
            }
            if source_identifier and source_identifier.casefold() not in path_segments:
                raise ScreeningValidationError(
                    f"Evidence URL for {field} does not identify {source_identifier}"
                )
        if (
            source_text is not None
            and entry["excerpt"]
            and one_line(entry["excerpt"]).casefold()
            not in one_line(source_text).casefold()
        ):
            # Extracted values drive the analysis.  Excerpts are an audit aid;
            # when a supplied quotation cannot be verified, preserve the
            # source metadata but leave the excerpt blank.
            entry["excerpt"] = ""
        evidence[field] = entry
    return evidence


NUMERIC_TOKEN_PATTERN = re.compile(
    r"(?:(?<![A-Za-z0-9.\-])[-+]|(?<![A-Za-z0-9.]))(?:"
    r"\d{1,3}(?:[, \u00a0\u2009\u202f]\d{3})+|"
    r"\d+(?:\.\d*)?|\.\d+"
    r")(?:[eE][-+]?\d+)?"
)


def _numeric_value(token: str) -> float:
    compact = re.sub(r"[, \u00a0\u2009\u202f]", "", token)
    return float(compact)


def _numbers_in_text(value: Any) -> list[float]:
    numbers = []
    text = str(value or "")
    normalized = re.sub(r"(?<=\d)[·∙](?=\d)", ".", text)
    normalized = re.sub(r"(?<=\d)\.\s+(?=\d{1,2}\b)", ".", normalized)
    for match in NUMERIC_TOKEN_PATTERN.finditer(normalized):
        try:
            number = _numeric_value(match.group(0))
        except ValueError:
            continue
        if match.group(0).startswith("-"):
            previous = normalized[: match.start()].rstrip()
            if previous and (previous[-1].isdigit() or previous[-1] == "."):
                number = abs(number)
        numbers.append(number)
    return numbers


WORD_NUMBER_ONES = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
WORD_NUMBER_TENS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
WORD_NUMBER_PATTERN = re.compile(
    r"\b(?:"
    + "|".join((*WORD_NUMBER_ONES, *WORD_NUMBER_TENS))
    + r")(?:[- ](?:"
    + "|".join(key for key in WORD_NUMBER_ONES if WORD_NUMBER_ONES[key] < 10)
    + r"))?\b",
    flags=re.IGNORECASE,
)


def _word_numbers_in_text(value: Any) -> list[float]:
    numbers = []
    for match in WORD_NUMBER_PATTERN.finditer(str(value or "")):
        parts = re.split(r"[- ]", match.group(0).casefold())
        number = WORD_NUMBER_ONES.get(parts[0], WORD_NUMBER_TENS.get(parts[0], 0))
        if len(parts) == 2:
            number += WORD_NUMBER_ONES[parts[1]]
        numbers.append(float(number))
    return numbers


def _sample_numbers_in_text(value: Any) -> list[float]:
    return _numbers_in_text(value) + _word_numbers_in_text(value)


def _percent_mentions(value: Any) -> list[tuple[float, int]]:
    """Return numeric and written percentages with their source positions."""
    text = str(value or "")
    mentions: list[tuple[float, int]] = []
    for match in re.finditer(
        r"(\d+(?:\.\d+)?)\s*(?:%|percent\b|per\s+cent\b)",
        text,
        flags=re.IGNORECASE,
    ):
        mentions.append((float(match.group(1)), match.start(1)))
    for match in re.finditer(
        rf"({WORD_NUMBER_PATTERN.pattern})\s*(?:%|percent\b|per\s+cent\b)",
        text,
        flags=re.IGNORECASE,
    ):
        values = _word_numbers_in_text(match.group(1))
        if values:
            mentions.append((values[0], match.start(1)))
    return sorted(set(mentions), key=lambda item: item[1])


def _source_windows(source_text: str) -> list[str]:
    """Return one- and two-sentence verbatim windows from supplied article text."""
    text = str(source_text or "")
    if not text:
        return []
    spans = []
    start = 0
    for boundary in re.finditer(r"[.!?](?:\s+|$)|\n+", text):
        end = boundary.end()
        if one_line(text[start:end]):
            spans.append((start, end))
        start = end
    if one_line(text[start:]):
        spans.append((start, len(text)))
    windows = [one_line(text[start:end]) for start, end in spans]
    windows.extend(
        one_line(text[spans[index][0] : spans[index + 1][1]])
        for index in range(len(spans) - 1)
    )
    return windows


def _field_relevance_score(field: str, excerpt: str) -> int:
    text = excerpt.casefold()
    cue_patterns = {
        "effect_size": (
            r"\bodds ratio\b|\bor\b",
            r"\brisk ratio\b|\brelative risk\b|\brr\b",
            r"\bhazard ratio\b|\bhr\b",
            r"\brisk\b|\bassociation\b",
        ),
        "ci_lower": (r"confidence interval|\bci\b", r"95\s*%"),
        "ci_upper": (r"confidence interval|\bci\b", r"95\s*%"),
        "total_n": (
            r"\bparticipants?\b|\bsubjects?\b|\bpatients?\b|\bmen\b|\bwomen\b",
            r"\bcases?\b|\bcontrols?\b|\bcohort\b|\bsample\b",
            r"\bincluded\b|\benrolled\b|\brecruited\b|\bfollowed\b",
        ),
        "cases": (r"\bcases?\b|\bcancers?\b|\bevents?\b", r"diagnosed|developed|incident"),
        "p_value": (r"\bp(?:\s*value)?\b|p\s*\(?trend\)?",),
    }
    return sum(
        4 if index == 0 else 2
        for index, pattern in enumerate(cue_patterns.get(field, ()))
        if re.search(pattern, text, flags=re.IGNORECASE)
    )


def _reported_sample_components(excerpt: str, total_n: float) -> tuple[float, ...]:
    """Find reported group counts that exactly sum to an extracted total sample."""
    if not float(total_n).is_integer() or total_n <= 0:
        return ()
    labels = re.findall(
        r"\b(?:cases?|controls?|participants?|subjects?|patients?|men|women|groups?|arms?)\b",
        excerpt,
        flags=re.IGNORECASE,
    )
    if len(labels) < 2:
        return ()
    integers = [
        number
        for number in _sample_numbers_in_text(excerpt)
        if number > 0 and float(number).is_integer() and number < total_n
    ]
    half = total_n / 2
    if any(math.isclose(number, half, rel_tol=0, abs_tol=1e-9) for number in integers):
        if re.search(r"\bpairs?\b|\bequal number\b", excerpt, flags=re.IGNORECASE):
            return (half, half)
    ratio = re.search(
        r"\b(\d+)\s*:\s*(\d+)\s+matched\s+case-control\b",
        excerpt,
        flags=re.IGNORECASE,
    )
    if ratio:
        case_units, control_units = map(int, ratio.groups())
        denominator = case_units + control_units
        cases = total_n * case_units / denominator
        controls = total_n * control_units / denominator
        if (
            cases in integers
            and cases.is_integer()
            and controls.is_integer()
        ):
            return (cases, controls)
    for count in (2, 3):
        for values in combinations(integers, count):
            if math.isclose(sum(values), total_n, rel_tol=0, abs_tol=1e-9):
                return tuple(values)
    return ()


def _reported_case_components(excerpt: str, cases: float) -> tuple[float, ...]:
    """Find arm-specific event counts that exactly sum to extracted cases."""
    if not float(cases).is_integer() or cases <= 0:
        return ()
    if not re.search(r"\bcases?\b|\bcancers?\b", excerpt, flags=re.IGNORECASE):
        return ()
    integers = [
        number
        for number in _sample_numbers_in_text(excerpt)
        if number > 0 and float(number).is_integer() and number < cases
    ]
    for count in (2, 3):
        for values in combinations(integers, count):
            if math.isclose(sum(values), cases, rel_tol=0, abs_tol=1e-9):
                return tuple(values)
    return ()


def _source_excerpt_for_numeric_field(
    field: str,
    value: Any,
    source_text: str,
    extraction: dict[str, Any] | None = None,
) -> tuple[str, tuple[float, ...]]:
    """Find the most relevant source window for a numeric extraction."""
    target = float(value)
    extraction = extraction or {}
    companions = {
        "effect_size": (extraction.get("ci_lower"), extraction.get("ci_upper")),
        "ci_lower": (extraction.get("effect_size"), extraction.get("ci_upper")),
        "ci_upper": (extraction.get("effect_size"), extraction.get("ci_lower")),
        "total_n": (extraction.get("cases"),),
    }.get(field, ())
    direct = []
    derived = []
    percent_derived = []
    for excerpt in _source_windows(source_text):
        numbers = (
            _sample_numbers_in_text(excerpt)
            if field in {"total_n", "cases"}
            else _numbers_in_text(excerpt)
        )
        score = _field_relevance_score(field, excerpt)
        score += 2 * sum(
            companion is not None
            and any(
                math.isclose(float(companion), number, rel_tol=1e-9, abs_tol=1e-12)
                for number in numbers
            )
            for companion in companions
        )
        if any(
            math.isclose(target, number, rel_tol=1e-9, abs_tol=1e-12)
            for number in numbers
        ):
            direct.append((score, -len(excerpt), excerpt, ()))
        elif field in {"total_n", "cases"}:
            components = (
                _reported_sample_components(excerpt, target)
                if field == "total_n"
                else _reported_case_components(excerpt, target)
            )
            if components:
                if extraction.get("cases") in components:
                    score += 4
                derived.append((score, -len(excerpt), excerpt, components))
        elif field == "effect_size":
            for percent, percent_position in _percent_mentions(excerpt):
                directions = list(
                    re.finditer(
                        r"\b(?:higher|lower|increas\w*|decreas\w*|reduc\w*|more likely|less likely)\b",
                        excerpt,
                        flags=re.IGNORECASE,
                    )
                )
                if not directions:
                    continue
                direction = min(
                    directions,
                    key=lambda match: abs(match.start() - percent_position),
                ).group(0).casefold()
                increase = (
                    direction == "higher"
                    or direction == "more likely"
                    or direction.startswith("increas")
                )
                implied = 1 + percent / 100 if increase else 1 - percent / 100
                if math.isclose(target, implied, rel_tol=1e-9, abs_tol=1e-12):
                    percent_derived.append((score, -len(excerpt), excerpt, ()))
    candidates = direct or percent_derived or derived
    if not candidates:
        return "", ()
    _score, _negative_length, excerpt, components = max(candidates)
    return excerpt, components


def _percentage_statement_to_ratio(
    value: Any,
    raw_effect_type: Any,
    source_text: str | None,
) -> Any:
    """Convert a raw percentage change to its ratio when the article supports it.

    Models sometimes return ``91`` for a reported 91% risk increase and
    sometimes return the already-derived ``1.91``.  Only convert the former,
    and use the stated direction in the source sentence so decreases become
    ratios below one.
    """
    if value is None:
        return None
    label = one_line(raw_effect_type)
    if not ("%" in label or re.search(r"\b(?:percent|pct)\b", label, re.IGNORECASE)):
        return value
    target = float(value)
    for excerpt in _source_windows(source_text or ""):
        directions = list(
            re.finditer(
                r"\b(?:higher|lower|increas\w*|decreas\w*|reduc\w*|more likely|less likely)\b",
                excerpt,
                flags=re.IGNORECASE,
            )
        )
        if not directions:
            continue
        for percent, percent_position in _percent_mentions(excerpt):
            if not math.isclose(target, percent, rel_tol=1e-9, abs_tol=1e-12):
                continue
            direction = min(
                directions,
                key=lambda match: abs(match.start() - percent_position),
            ).group(0).casefold()
            increase = (
                direction == "higher"
                or direction == "more likely"
                or direction.startswith("increas")
            )
            return 1 + percent / 100 if increase else 1 - percent / 100
    return value


def _format_numeric_component(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _require_numeric_support(
    field: str,
    value: Any,
    evidence: dict[str, Any] | None,
    *,
    source_text: str | None = None,
    extraction: dict[str, Any] | None = None,
) -> None:
    if value is None:
        return
    if source_text and field in {"effect_size", "ci_lower", "ci_upper", "total_n", "cases"}:
        repaired_excerpt, components = _source_excerpt_for_numeric_field(
            field,
            value,
            source_text,
            extraction,
        )
        if repaired_excerpt and evidence is not None:
            evidence["excerpt"] = repaired_excerpt
            if components:
                equation = " + ".join(_format_numeric_component(item) for item in components)
                derivation = one_line(
                    f"{field} derived from reported group counts {equation} = "
                    f"{_format_numeric_component(float(value))}"
                )
                location = one_line(evidence.get("location"))
                # Normalisation is also used to reconstruct and validate a sealed
                # packet.  Do not append the same deterministic audit note again
                # when the already-normalised extraction is validated.
                location_parts = {
                    one_line(part)
                    for part in location.split(";")
                    if one_line(part)
                }
                if derivation not in location_parts:
                    location = one_line(f"{location}; {derivation}")
                evidence["location"] = location
            return
    excerpt_numbers = _numbers_in_text((evidence or {}).get("excerpt"))
    if any(math.isclose(float(value), number, rel_tol=1e-9, abs_tol=1e-12) for number in excerpt_numbers):
        return
    repaired_excerpt, _components = _source_excerpt_for_numeric_field(
        field,
        value,
        source_text or "",
        extraction,
    )
    if repaired_excerpt and evidence is not None:
        evidence["excerpt"] = repaired_excerpt
        return
    if evidence is not None:
        evidence["excerpt"] = ""
    # The extracted value is the analysis input; an excerpt is optional audit
    # assistance and must not block an otherwise usable record.
    return


def _is_absolute_mean_difference(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    effect_type = one_line(raw.get("effect_type")).casefold()
    return bool(re.search(r"\b(?:absolute\s+)?mean\s+difference\b", effect_type))


def _unsupported_target_effect_types(raw: Any) -> list[str]:
    """Return non-poolable measures named by a primary or additional estimate."""
    if not isinstance(raw, dict):
        return []
    records = [raw]
    records.extend(
        record
        for record in (raw.get("additional_records") or [])
        if isinstance(record, dict)
    )
    return [
        effect_type
        for record in records
        if (effect_type := one_line(record.get("effect_type")))
        and normalize_effect_type(effect_type) is None
    ]


def _has_unsupported_target_effect_type(raw: Any) -> bool:
    """Return whether an included extraction names a non-poolable measure."""
    return bool(_unsupported_target_effect_types(raw))


def _unrepresentable_extraction_reason(
    error: ScreeningValidationError,
) -> str | None:
    """Return an auditable exclusion reason for non-coercible target estimates."""
    message = one_line(error)
    if "Unsupported effect_type for pooling" in message:
        return (
            "The reported target-incidence effect measure is not a supported "
            "OR, RR, IRR, or HR for this meta-analysis."
        )
    if "effect_size must be numeric or null" in message:
        return (
            "The reported target-incidence effect size cannot be represented "
            "numerically without guessing."
        )
    if "Each additional record must represent a distinct" in message:
        return (
            "The target result cannot be represented as distinct supported gender, "
            "smoking-status, measurement, or dietary-intake strata without guessing."
        )
    return None


def _normalise_protocol_exclusion_code(value: Any) -> str | None:
    """Normalize unambiguous formatting variants without guessing opaque codes."""
    code = re.sub(r"[_\s]+", "-", one_line(value).upper())
    aliases = {
        "S2-GENETIC-INTERACTION": "S2-GENOTYPE-INTERACTION",
    }
    code = aliases.get(code, code)
    return code if code in EXCLUSION_CODES else None


def _full_text_nonpoolable_disposition(
    error: ScreeningValidationError,
) -> tuple[str, str] | None:
    """Fail closed when a full-text extraction cannot be represented safely."""
    message = one_line(error)
    if "Unsupported effect_type for pooling" in message:
        return (
            "unsupported_effect_measure",
            "The full text reports an effect measure outside the supported OR, RR, "
            "IRR, or HR set, so the article is eligible but not poolable.",
        )
    if "Each additional record must represent a distinct" in message:
        return (
            "unrepresentable_full_text_strata",
            "The full-text estimates cannot be represented as distinct protocol "
            "strata without guessing, so the article is eligible but not poolable.",
        )
    if "effect_size must be numeric or null" in message:
        return (
            "unrepresentable_full_text_result",
            "The full-text effect estimate cannot be represented numerically without "
            "guessing, so the article is eligible but not poolable.",
        )
    if "cases cannot exceed total_n" in message:
        return (
            "inconsistent_full_text_sample_counts",
            "The full-text case and sample counts are internally inconsistent, so "
            "the article is eligible but not poolable without manual adjudication.",
        )
    if "explicit comparison_group and reference_group are required" in message:
        return (
            "missing_full_text_comparison_identity",
            "The full-text response does not identify both comparison groups, so "
            "the article remains eligible but is not poolable without guessing.",
        )
    return None


def infer_ethnicity(extraction: dict[str, Any]) -> tuple[str, str, str]:
    """Apply auditable ethnicity imputation, or return NA without evidence."""
    country = one_line(extraction.get("country"))
    population = one_line(extraction.get("population"))
    haystack = f"{country} {population}".casefold()
    evidence = (extraction.get("evidence") or {}).get("ethnicity") or {}
    if not evidence:
        return (
            "NA",
            "NA: no field-specific ethnicity evidence was available",
            "NA",
        )
    support = one_line(evidence.get("excerpt")) or country or population
    population_rules = (
        (r"\b(?:white|caucasian|european ancestry)\b|\b(?:sweden|swedish|finland|finnish|norway|norwegian|denmark|danish|iceland|icelandic|germany|german|netherlands|dutch|poland|polish|france|french|italy|italian|spain|spanish|portugal|portuguese)\b", "White", "stated White/European population"),
        (r"\b(?:asian|east asian|south asian)\b|\b(?:china|chinese|japan|japanese|korea|korean|taiwan|taiwanese|india|indian|pakistan|pakistani|bangladesh|bangladeshi|vietnam|vietnamese|thailand|thai)\b", "Asian", "stated Asian country/population"),
        (r"\bafrican[- ]american\b|\bblack\b|\b(?:nigeria|nigerian|ghana|ghanaian|kenya|kenyan|ethiopia|ethiopian|sub[- ]saharan african)\b", "Black", "stated Black/African population"),
        (r"\bhispanic\b|\blatin[oa]x?\b|\bmexic(?:o|an)\b|\bpuerto rican\b", "Hispanic/Latino", "stated Hispanic/Latino population"),
        (r"\b(?:iran|iranian|saudi arabia|saudi|turkey|turkish|middle eastern|north african)\b", "Middle Eastern/North African", "stated Middle Eastern/North African population"),
        (r"\b(?:aboriginal|first nations|native american|american indian|indigenous)\b", "Indigenous", "stated Indigenous population"),
    )
    matches = [
        (label, description)
        for pattern, label, description in population_rules
        if re.search(pattern, haystack)
    ]
    labels = {label for label, _ in matches}
    if len(labels) > 1:
        return (
            "Mixed",
            "Mixed: the article explicitly indicates multiple mapped populations",
            support,
        )
    if re.search(r"\bsweden\b|\bswedish\b", haystack):
        return "White", "Country imputation: Sweden -> White", support
    if re.search(r"\bchina\b|\bchinese\b", haystack):
        return "Asian", "Country imputation: China -> Asian", support
    if matches:
        label, description = matches[0]
        return label, f"Population imputation: {description} -> {label}", support
    return (
        "Mixed",
        "Default: no protocol-mapped specific country or population was established",
        support,
    )


def _normalise_gender(value: Any) -> str:
    text = one_line(value).casefold()
    if text in {"male", "males", "man", "men"}:
        return "Male"
    if text in {"female", "females", "woman", "women"}:
        return "Female"
    if text in {"mixed", "both", "male and female", "men and women"}:
        return "Mixed"
    if text in {"", "na", "n/a", "nr", "unknown", "unclear", "not reported", "none", "null"}:
        return "NA"
    raise ScreeningValidationError(
        f"gender must be Male, Female, Mixed, or NA, not {value!r}"
    )


def _normalise_smoking_status(value: Any) -> str:
    text = re.sub(r"[_-]+", " ", one_line(value).casefold())
    text = re.sub(r"\s+", " ", text).strip()
    if text in {
        "previous smoker", "previous smokers", "past smoker", "past smokers",
        "former smoker", "former smokers", "ex smoker", "ex smokers",
    }:
        return "previous smoker"
    if text in {"never smoker", "never smokers", "non smoker", "non smokers", "nonsmoker", "nonsmokers"}:
        return "never smoker"
    if text in {"current smoker", "current smokers", "active smoker", "active smokers"}:
        return "current smoker"
    if text in {
        "", "na", "n/a", "nr", "unknown", "unclear", "not reported", "none", "null",
        "mixed", "all", "ever smoker", "ever smokers",
    }:
        return "NA"
    raise ScreeningValidationError(
        "smoking_status must be never smoker, previous smoker, current smoker, or NA, "
        f"not {value!r}"
    )


def extraction_records(extraction: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return the primary and additional estimate records without nested lists."""
    if not isinstance(extraction, dict):
        return []
    primary = {key: value for key, value in extraction.items() if key != "additional_records"}
    records = [primary]
    for raw in extraction.get("additional_records") or []:
        if isinstance(raw, dict):
            records.append({key: value for key, value in raw.items() if key != "additional_records"})
    return records


def _record_stratum_key(
    record: dict[str, Any],
    *,
    allow_full_text_unchanged_marker: bool = False,
) -> tuple[str, ...]:
    measurement = one_line(record.get("exposure_measurement_type")) or "unclear"
    values = [
        measurement.casefold(),
        one_line(record.get("exposure_subtype") or "mixed_or_unclear").casefold(),
        _normalise_gender(record.get("gender")),
        _normalise_smoking_status(record.get("smoking_status")),
    ]
    if measurement == "dietary_intake" or (
        allow_full_text_unchanged_marker and measurement == "unclear"
    ):
        values.extend(
            [
                one_line(record.get("exposure_quantification") or "NA").casefold(),
                one_line(record.get("comparison_type") or "NA").casefold(),
            ]
        )
    return tuple(values)


def smoking_status_binding_digest(record: dict[str, Any]) -> str:
    """Bind one Sol smoking label to the exact quantitative/stratum identity."""
    return digest_json(
        {
            "estimate_identity_digest": estimate_identity_digest(record),
            "gender": _normalise_gender(record.get("gender")),
            "smoking_status": _normalise_smoking_status(
                record.get("smoking_status")
            ),
            "exposure_quantification": one_line(
                record.get("exposure_quantification")
            )
            or None,
            "exposure_subtype": one_line(record.get("exposure_subtype")) or None,
            "exposure_measurement_type": one_line(
                record.get("exposure_measurement_type")
            )
            or None,
        }
    )


def validate_smoking_status_lineage(
    extraction: dict[str, Any] | None,
    r2_extraction: dict[str, Any] | None,
) -> None:
    """Require every non-NA label to come from an exact Sol-bound stratum."""
    r2_by_digest: dict[str, str] = {}
    for record in extraction_records(r2_extraction):
        digest = smoking_status_binding_digest(record)
        if (
            record.get("smoking_status_source_stage") != "second"
            or record.get("smoking_status_source_identity_digest") != digest
        ):
            raise ScreeningValidationError("R2 smoking-status lineage is invalid")
        r2_by_digest[digest] = _normalise_smoking_status(
            record.get("smoking_status")
        )
    for record in extraction_records(extraction):
        smoking = _normalise_smoking_status(record.get("smoking_status"))
        stage = record.get("smoking_status_source_stage")
        binding = record.get("smoking_status_source_identity_digest")
        current = smoking_status_binding_digest(record)
        if smoking != "NA":
            if (
                stage != "second"
                or binding != current
                or r2_by_digest.get(current) != smoking
            ):
                raise ScreeningValidationError(
                    "Final smoking status is not bound to the exact R2 Sol stratum"
                )
        elif stage == "second":
            if binding != current or r2_by_digest.get(current) != "NA":
                raise ScreeningValidationError(
                    "Final NA smoking status has stale R2 Sol lineage"
                )
        elif stage != "NA_no_exact_sol_identity" or binding is not None:
            raise ScreeningValidationError(
                "Final NA smoking status has invalid provenance"
            )



def _replay_extraction_input(raw: Any) -> Any:
    """Recover policy inputs from a sealed R2 result without editing that result.

    Derived p values and inverted estimates are outputs, not newly reported
    source values. Reconstruct their recorded inputs and run the same scientific
    normalization again; the packet validator still requires exact equality.
    This helper is used only after the durable packet seal has been checked.
    """
    if not isinstance(raw, dict):
        return raw
    restored = copy.deepcopy(raw)
    if not restored.get("estimate_identity_digest") or not restored.get("estimate_bundle_digest"):
        return restored
    if (
        restored["estimate_identity_digest"] != estimate_identity_digest(restored)
        or restored["estimate_bundle_digest"] != estimate_bundle_digest(restored)
    ):
        raise ScreeningValidationError("Saved estimate digest does not match its fields")
    if restored.get("inversion_applied") is True:
        # Validate both the transformed bundle and its independently replayed
        # reciprocal before quoting numbers from the original source again.
        normalize_and_apply_inversion(restored)
        restored.update(restored["inversion_provenance"]["original"])
        restored["needs_inversion"] = True
    for field in (
        "inversion_applied", "inversion_provenance", "needs_inversion_original",
        "estimate_identity_digest", "estimate_bundle_digest",
    ):
        restored.pop(field, None)
    if restored.get("reported_effect_type"):
        restored["effect_type"] = restored["reported_effect_type"]
    if restored.get("p_value_imputed"):
        restored["p_value"] = None
        for field in (
            "p_value_method", "p_source_ci_role", "p_value_wald_source_estimate_identity_digest",
        ):
            restored.pop(field, None)
    if restored.get("direction_imputed"):
        restored["comparison_type"] = restored.get("direction_original_comparison")
        restored["comparison_direction"] = restored.get("direction_original_value")
        restored["needs_inversion"] = False
    if restored.get("comparison_labels_imputed"):
        for field in ("comparison_group", "reference_group"):
            # The flag can describe only one absent label. Retain any label
            # actually reported in the source instead of clearing both.
            if restored.get(field) in {"higher", "lower"}:
                restored[field] = None
    superseded = restored.pop("superseded_unadjusted_estimates", [])
    additional = restored.pop("additional_records", [])
    original_primary = next(
        (record for record in superseded if "additional_records" not in record), None
    )
    if original_primary is not None:
        # A superseded primary has no nested-record field; additional estimates
        # do. Preserve that original shape when rerunning adjusted preference.
        restored["additional_records"] = []
        original = copy.deepcopy(original_primary)
        original["additional_records"] = [
            *(record for record in superseded if record is not original_primary),
            restored, *additional,
        ]
        return _replay_extraction_input(original)
    restored["additional_records"] = [*additional, *superseded]
    return restored


def _normalise_extraction(
    raw: Any,
    *,
    required_source: str | None = None,
    context: dict[str, Any] | None = None,
    source_text: str | None = None,
    source_identifier: str | None = None,
    source_url: str | None = None,
    allow_additional_records: bool = True,
    replay: bool = False,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ScreeningValidationError("Included records require an extraction object")
    if replay:
        raw = _replay_extraction_input(raw)
    # Signed log-ratio bounds must be converted before positive-ratio parsing.
    # Keep the complete original evidence and raw p syntax available to the policy.
    if isinstance(raw, dict) and any(str(raw.get(k) or "").lower() in {"log", "ln", "log_ratio", "log scale", "log-ratio"} for k in ("ci_scale", "confidence_interval_scale", "effect_scale")):
        raw = dict(raw)
        relaxed_policy.complete(raw, direction=False)
    raw = copy.deepcopy(raw)
    p_value_guard.attach_context(raw, context)
    extraction: dict[str, Any] = {}
    numeric = {
        "effect_size",
        "ci_lower",
        "ci_upper",
        "p_value",
        "total_n",
        "cases",
        "standard_error",
    }
    optional_fields = {
        "total_n",
        "gender",
        "smoking_status",
        "exposure_quantification",
        "comparison_direction",
        "comparison_group",
        "reference_group",
        "unit",
        "scale",
        "adjusted_model",
        "subgroup",
        "stratum",
        "standard_error",
    }
    for field in EXTRACTION_FIELDS:
        if field not in raw:
            if field in optional_fields:
                extraction[field] = (
                    "NA" if field in {"gender", "smoking_status"} else None
                )
                continue
            raise ScreeningValidationError(f"Extraction is missing required field: {field}")
        if field in numeric:
            extraction[field] = _number_or_none(raw.get(field), field)
        elif field == "needs_inversion":
            try:
                extraction[field] = strict_bool(raw.get(field), field)
            except ValueError as exc:
                raise ScreeningValidationError(str(exc)) from exc
        else:
            text = one_line(raw.get(field))
            missing_values = {
                "",
                "na",
                "n/a",
                "nr",
                "not reported",
                "not available",
                "unknown",
                "none",
                "null",
            }
            if field in {
                "comparison_type",
                "comparison_direction",
                "comparison_group",
                "reference_group",
            }:
                missing_values.update(
                    {
                        "unclear",
                        "not stated",
                        "not clear",
                        "cannot determine",
                        "indeterminate",
                    }
                )
            extraction[field] = (
                None
                if text.casefold() in missing_values
                else text
            )
    extraction["p_value_relation"] = (
        one_line(raw.get("p_value_relation"))
        or _p_value_relation(raw.get("p_value"))
        or None
    )
    extraction["gender"] = _normalise_gender(extraction.get("gender"))
    extraction["smoking_status"] = _normalise_smoking_status(
        extraction.get("smoking_status")
    )
    raw_effect_type = extraction.get("effect_type")
    if raw_effect_type is not None:
        extraction["reported_effect_type"] = raw_effect_type
        extraction["effect_is_adjusted"] = relaxed_policy.is_adjusted(extraction)
    if raw_effect_type is not None:
        extraction["effect_type"] = normalize_effect_type(raw_effect_type)
        if extraction["effect_type"] is None:
            raise ScreeningValidationError(
                f"Unsupported effect_type for pooling: {raw_effect_type!r}"
            )
        extraction["effect_size"] = _percentage_statement_to_ratio(
            extraction.get("effect_size"),
            raw_effect_type,
            source_text,
        )
    effect = extraction.get("effect_size")
    lower = extraction.get("ci_lower")
    upper = extraction.get("ci_upper")
    if lower is not None and upper is not None and lower > upper:
        raise ScreeningValidationError("ci_lower cannot exceed ci_upper")
    if effect is not None and lower is not None and effect < lower:
        raise ScreeningValidationError("effect_size cannot be below ci_lower")
    if effect is not None and upper is not None and effect > upper:
        raise ScreeningValidationError("effect_size cannot exceed ci_upper")
    if (
        extraction.get("cases") is not None
        and extraction.get("total_n") is not None
        and extraction["cases"] > extraction["total_n"]
    ):
        raise ScreeningValidationError("cases cannot exceed total_n")
    measurement = extraction.get("exposure_measurement_type")
    if measurement not in {None, "NA", "dietary_intake", "human_biospecimen", "unclear"}:
        raise ScreeningValidationError(f"Invalid exposure_measurement_type: {measurement!r}")
    if extraction.get("exposure_subtype") not in {
        "whole_food",
        "dietary_component",
        "human_biomarker",
        "supplement",
        "mixed_or_unclear",
    }:
        raise ScreeningValidationError(
            f"Invalid exposure_subtype: {extraction.get('exposure_subtype')!r}"
        )
    evidence = _normalise_evidence(
        raw.get("evidence"),
        required_source=required_source,
        source_text=source_text,
        source_identifier=source_identifier,
        source_url=source_url,
    )
    extraction["evidence"] = evidence
    for key in ("ci_scale", "ci_original_log_bounds", "ci_scale_conversion", "effect_original_log_value", "effect_scale_conversion", "effect_size_imputed", "effect_size_imputation_method", "ci_level_assumed", "ci_original_confidence_level", "ci_original_reported_bounds", "ci_level_conversion"):
        if key in raw:
            extraction[key] = raw[key]

    relation = extraction.get("p_value_relation")
    if relation not in {None, "<", "<=", ">", ">="}:
        raise ScreeningValidationError("p_value_relation is invalid")
    if extraction.get("p_value") is None and relation is not None:
        raise ScreeningValidationError(
            "p_value_relation cannot be retained without a numeric p_value"
        )
    p_excerpt = one_line((evidence.get("p_value") or {}).get("excerpt"))
    evidence_relation = _p_value_relation(p_excerpt)
    if evidence_relation is not None or relation is not None:
        # An inequality bounds rather than identifies the target p value.  The
        # screening prompt already forbids treating it as exact; normalize a
        # model's numeric placeholder to missing instead of spending retries or
        # manufacturing precision.  The untouched raw R3 response retains the
        # cited bound for audit.
        extraction["p_value"] = None
        extraction["p_value_relation"] = None
        evidence["p_value"] = None
        relation = None
    # Field-specific evidence is retained when available, but it is no longer
    # a prerequisite for retaining an extracted value.  Null evidence renders
    # as an empty excerpt in downstream audit/UI helpers.
    for field, evidence_field in {
        "effect_size": "effect_size",
        "ci_lower": "confidence_interval",
        "ci_upper": "confidence_interval",
        "p_value": "p_value",
        "total_n": "sample_size",
        "cases": "cases",
    }.items():
        _require_numeric_support(
            field,
            extraction.get(field),
            evidence.get(evidence_field),
            source_text=source_text,
            extraction=extraction,
        )
    # Preserve only recognized deterministic quantitative lineage when a
    # canonical result is revalidated during resume/final/apply.
    for field in (
        "ci_method",
        "ci_source_p_value",
        "ci_source_p_value_role",
        "p_value_method",
        *relaxed_policy.P_VALUE_BINDING_FIELDS,
        "p_source_ci_role",
        "ci_wald_source_estimate_identity_digest",
        "p_value_wald_source_estimate_identity_digest",
        "inversion_applied",
        "needs_inversion_original",
        "inversion_provenance",
        "estimate_identity_digest",
        "estimate_bundle_digest",
    ):
        if field in raw and (field not in relaxed_policy.P_VALUE_BINDING_FIELDS or raw[field] is not None):
            extraction[field] = copy.deepcopy(raw[field])
    for field in ("ci_method", "ci_imputed", "ci_source_p_value",
                  "p_value_ci_retraction", "p_value_ci_ineligible_reason", "p_value_ci_guard_version"):
        if field in raw:
            extraction[field] = copy.deepcopy(raw[field])
    # Field-specific evidence is retained and canonically normalized below.
    # Carry separate parent/supporting excerpts without copying pre-normalized
    # evidence fields into a second, diverging replay representation.
    p_value_guard.attach_context(extraction, {key: value for key, value in raw.items()
                                             if key not in {"evidence", "extraction_evidence"}})
    add_wald_derivations(extraction)
    try:
        extraction = normalize_and_apply_inversion(extraction)
    except ValueError as exc:
        raise ScreeningValidationError(
            f"Invalid quantitative direction/inversion contract: {exc}"
        ) from exc
    if extraction.get("estimate_identity_digest") != estimate_identity_digest(
        extraction
    ) or extraction.get("estimate_bundle_digest") != estimate_bundle_digest(
        extraction
    ):
        raise ScreeningValidationError("Quantitative estimate digests are invalid")
    if required_source == "full_text":
        # Luna is not an authorized smoking-status source in MetaBreath.
        extraction["smoking_status"] = "NA"
        extraction["smoking_status_source_stage"] = "NA_no_exact_sol_identity"
        extraction["smoking_status_source_identity_digest"] = None
    else:
        extraction["smoking_status_source_stage"] = "second"
        extraction["smoking_status_source_identity_digest"] = (
            smoking_status_binding_digest(extraction)
        )
    ethnicity, basis, support = infer_ethnicity(extraction)
    extraction["ethnicity"] = ethnicity
    extraction["ethnicity_basis"] = basis
    extraction["ethnicity_supporting_text"] = support
    additional_records: list[dict[str, Any]] = []
    if allow_additional_records:
        raw_additional = raw.get("additional_records", [])
        if raw_additional is None:
            raw_additional = []
        if not isinstance(raw_additional, list):
            raise ScreeningValidationError("additional_records must be an array")
        for index, record in enumerate(raw_additional, start=1):
            try:
                additional_records.append(
                    _normalise_extraction(
                        record,
                        required_source=required_source,
                        context=context,
                        source_text=source_text,
                        source_identifier=source_identifier,
                        source_url=source_url,
                        allow_additional_records=False,
                        replay=replay,
                    )
                )
            except ScreeningValidationError as exc:
                raise ScreeningValidationError(
                    f"Invalid additional extraction record {index}: {exc}"
                ) from exc
    # Keep only the adjusted member when models return both raw and adjusted
    # estimates for the exact same recorded contrast and stratum.
    original_records = [extraction] + additional_records
    preferred = relaxed_policy.prefer_adjusted(original_records)
    superseded = [r for r in original_records if r.get("superseded_by_adjusted")]
    extraction = preferred[0]
    extraction["additional_records"] = preferred[1:]
    if superseded:
        extraction["superseded_unadjusted_estimates"] = superseded
    keys = [
        _record_stratum_key(
            record,
            allow_full_text_unchanged_marker=required_source == "full_text",
        )
        for record in extraction_records(extraction)
    ]
    if len(keys) != len(set(keys)):
        raise ScreeningValidationError(
            "Each additional record must represent a distinct gender, smoking-status, "
            "measurement subtype, or dietary-intake quantification stratum"
        )
    return extraction


def apply_poolability_policy(extraction):
    if not isinstance(extraction, dict):
        return extraction
    additional = extraction.pop("additional_records", None)
    relaxed_policy.complete(extraction)
    # Legacy accepted packets predate digest-bound Wald metadata. Rebind only
    # when independently replayed values match this exact saved estimate.
    if extraction.get("inversion_applied") is not True:
        if extraction.get("p_value_method") == WALD_P_VALUE_METHOD:
            calculated = wald_p_value_from_ratio_ci(extraction.get("effect_size"), extraction.get("ci_lower"), extraction.get("ci_upper"), extraction.get("effect_type"))
            if calculated is not None and extraction.get("p_value") is not None and math.isclose(float(extraction["p_value"]), calculated, rel_tol=1e-10, abs_tol=1e-12):
                extraction["p_source_ci_role"] = "approximately_log_symmetric_95_percent_target_effect"
                extraction["standard_error"] = (math.log(extraction["ci_upper"])-math.log(extraction["ci_lower"]))/ (2*WALD_95_Z)
        if extraction.get("ci_method") == WALD_CONFIDENCE_INTERVAL_METHOD:
            source_p = extraction.get("ci_source_p_value")
            calculated = wald_ratio_ci_from_effect_p(extraction.get("effect_size"), source_p, extraction.get("effect_type"))
            if calculated is not None and all(extraction.get(k) is not None and math.isclose(float(extraction[k]), v, rel_tol=1e-10, abs_tol=1e-12) for k,v in zip(("ci_lower","ci_upper"),calculated)):
                extraction["ci_source_p_value_role"] = "exact_two_sided_target_effect"
                extraction["standard_error"] = abs(math.log(extraction["effect_size"])) / (-NormalDist().inv_cdf(max(float(source_p)/2,5e-324)))
    try:
        canonical = normalize_and_apply_inversion(extraction)
    except ValueError as exc:
        extraction["poolability_policy_validation_error"] = str(exc)
    else:
        extraction.clear()
        extraction.update(canonical)
        extraction.pop("poolability_policy_validation_error", None)
    if additional is not None:
        extraction["additional_records"] = [apply_poolability_policy(r) for r in additional]
    return extraction


def missing_key_fields(extraction: dict[str, Any] | None) -> list[str]:
    apply_poolability_policy(extraction)
    records = extraction_records(extraction)
    if not records:
        return list(KEY_EVIDENCE_FIELDS)
    return [
        field
        for field in KEY_EVIDENCE_FIELDS
        if any(record.get(field) is None for record in records)
    ]


def invalid_key_fields(extraction: dict[str, Any] | None) -> list[str]:
    """Return required quantitative fields that are present but incoherent."""
    records = extraction_records(extraction)
    if not records:
        return []
    invalid: set[str] = set()
    for record in records:
        try:
            canonical = normalize_and_apply_inversion(record)
        except ValueError:
            invalid.add("comparison_type")
            canonical = None
        if canonical is not None and (
            canonical != record or not validate_wald_derivation_binding(record)
        ):
            invalid.add("comparison_type")
        effect_type = record.get("effect_type")
        if effect_type is not None and effect_type not in WALD_RATIO_EFFECT_TYPES:
            invalid.add("effect_type")
        coherent_ratio_value: dict[str, bool] = {}
        for field in ("effect_size", "ci_lower", "ci_upper"):
            value = record.get(field)
            coherent_ratio_value[field] = bool(
                value is not None
                and isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
                and float(value) > 0
            )
            if value is not None and not coherent_ratio_value[field]:
                invalid.add(field)
        p_value = record.get("p_value")
        if p_value is not None and (
            not isinstance(p_value, (int, float))
            or isinstance(p_value, bool)
            or not math.isfinite(float(p_value))
            or not 0 < float(p_value) <= 1
        ):
            invalid.add("p_value")
        effect = record.get("effect_size")
        lower = record.get("ci_lower")
        upper = record.get("ci_upper")
        if (
            coherent_ratio_value["ci_lower"]
            and coherent_ratio_value["ci_upper"]
            and not float(lower) < float(upper)
        ):
            invalid.update({"ci_lower", "ci_upper"})
        if (
            coherent_ratio_value["effect_size"]
            and coherent_ratio_value["ci_lower"]
            and float(effect) < float(lower)
        ):
            invalid.update({"effect_size", "ci_lower"})
        if (
            coherent_ratio_value["effect_size"]
            and coherent_ratio_value["ci_upper"]
            and float(effect) > float(upper)
        ):
            invalid.update({"effect_size", "ci_upper"})
        total_n, cases = record.get("total_n"), record.get("cases")
        if total_n is not None and (
            not isinstance(total_n, int) or isinstance(total_n, bool) or total_n <= 0
        ):
            invalid.add("total_n")
        if cases is not None and (
            not isinstance(cases, int) or isinstance(cases, bool) or cases <= 0
        ):
            invalid.add("cases")
        if (
            isinstance(total_n, int)
            and not isinstance(total_n, bool)
            and isinstance(cases, int)
            and not isinstance(cases, bool)
            and cases > total_n
        ):
            invalid.add("cases")
    return sorted(invalid & (set(KEY_EVIDENCE_FIELDS) | {"comparison_type"}))


def required_quantitative_issues(
    extraction: dict[str, Any] | None, *, for_pooling: bool = False
) -> list[str]:
    """Check each estimate independently. Missing N only affects retrieval."""
    apply_poolability_policy(extraction)
    records = extraction_records(extraction)
    if not records:
        return list(POOLING_FIELDS if for_pooling else KEY_EVIDENCE_FIELDS)
    def issues(record):
        missing = set(missing_key_fields(record))
        if for_pooling:
            missing.discard("total_n")
        return sorted(missing | set(invalid_key_fields(record)))
    return min(map(issues, records), key=len)


def exposure_classification_ambiguous(extraction: dict[str, Any] | None) -> bool:
    return any(
        record.get("exposure_subtype") == "mixed_or_unclear"
        or record.get("exposure_measurement_type") == "unclear"
        for record in extraction_records(extraction)
    )


def needs_full_text(extraction: dict[str, Any] | None, jbi: dict[str, Any] | None) -> bool:
    """Apply the post-Wald condition; PMCID eligibility is checked separately."""
    return bool(
        (jbi or {}).get("grade") == "Fair"
        or required_quantitative_issues(extraction)
    )


def is_poolable(extraction: dict[str, Any] | None, jbi: dict[str, Any] | None) -> bool:
    records = extraction_records(extraction)
    return bool(
        (jbi or {}).get("grade") in {"Moderate", "Good"}
        and records
        and not required_quantitative_issues(extraction, for_pooling=True)
    )


def full_text_gate(item: dict[str, Any]) -> bool:
    """Return the exact included + PMCID + post-Wald Luna eligibility gate."""
    return bool(
        item.get("eligibility") == "INCLUDE"
        and item.get("pmcid")
        and needs_full_text(item.get("extraction"), item.get("jbi"))
    )


def validate_first(payload: dict[str, Any], expected: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    returned = _exact_results(payload, expected)
    results = []
    for cid, base in expected.items():
        raw = returned[cid]
        decision = str(raw.get("decision") or "").upper()
        if decision not in {"PASS", "FAIL"}:
            raise ScreeningValidationError(f"Invalid first-screen decision for {cid}: {decision!r}")
        reason = one_sentence(raw.get("reason"))
        if base.get("protocol_exclusion"):
            decision = "PASS"
            reason = "Potential protocol exclusion requires explicit coding at the detailed screen."
        results.append(
            {
                "context_id": cid,
                "pmid": base["pmid"],
                "exposure": base["exposure"],
                "cancer": base["cancer"],
                "outcome": "Incidence",
                "reclassification_roles": base.get(
                    "reclassification_roles"
                ) or [],
                "approved_target_for_sources": base.get(
                    "approved_target_for_sources"
                ) or [],
                "classification_instruction": base.get(
                    "classification_instruction"
                ) or "",
                "decision": decision,
                "reason": reason,
            }
        )
    return sorted(results, key=lambda item: item["context_id"])


def validate_second(
    payload: dict[str, Any], expected: dict[str, dict[str, Any]], *, replay: bool = False,
) -> list[dict[str, Any]]:
    returned = _exact_results(payload, expected)
    results = []
    for cid, base in expected.items():
        raw = returned[cid]
        eligibility = str(raw.get("eligibility") or "").upper()
        code = raw.get("exclusion_code")
        reason = one_sentence(raw.get("reason"))
        if base.get("protocol_exclusion"):
            eligibility = "EXCLUDE"
            code, reason = base["protocol_exclusion"]
        elif eligibility == "INCLUDE" and _is_absolute_mean_difference(
            raw.get("extraction")
        ):
            eligibility = "EXCLUDE"
            code = "S2-NO-TARGET-ESTIMATE"
            reason = (
                "The article reports an absolute mean difference that cannot be "
                "incorporated into this ratio-based meta-analysis."
            )
        elif eligibility == "INCLUDE" and _has_unsupported_target_effect_type(
            raw.get("extraction")
        ):
            eligibility = "EXCLUDE"
            code = "S2-NO-TARGET-ESTIMATE"
            reason = (
                "The reported target-incidence effect measure is not a supported "
                "OR, RR, IRR, or HR for this meta-analysis."
            )
        if eligibility not in {"INCLUDE", "EXCLUDE"}:
            raise ScreeningValidationError(f"Invalid eligibility for {cid}: {eligibility!r}")
        if eligibility == "EXCLUDE":
            if code not in EXCLUSION_CODES:
                raise ScreeningValidationError(f"Invalid exclusion code for {cid}: {code!r}")
            extraction = None
            jbi = None
            missing = []
            invalid = []
            ambiguous = False
            escalate = False
        else:
            if code not in (None, ""):
                raise ScreeningValidationError(f"Included context {cid} has exclusion code {code!r}")
            try:
                extraction = _normalise_extraction(
                    raw.get("extraction"),
                    context=raw,
                    required_source="abstract",
                    source_text=base.get("_abstract_text") or "",
                    source_identifier=base["pmid"],
                    replay=replay,
                )
            except ScreeningValidationError as exc:
                fallback_reason = _unrepresentable_extraction_reason(exc)
                if fallback_reason is None:
                    raise
                eligibility = "EXCLUDE"
                code = "S2-NO-TARGET-ESTIMATE"
                reason = fallback_reason
                extraction = None
                jbi = None
                missing = []
                invalid = []
                ambiguous = False
                escalate = False
            else:
                jbi = _strict_jbi(raw.get("jbi"))
                missing = missing_key_fields(extraction)
                invalid = invalid_key_fields(extraction)
                ambiguous = exposure_classification_ambiguous(extraction)
                escalate = needs_full_text(extraction, jbi)
                code = None
        results.append(
            {
                **{
                    key: value
                    for key, value in base.items()
                    if key != "protocol_exclusion" and not key.startswith("_")
                },
                "eligibility": eligibility,
                "exclusion_code": code,
                "reason": reason,
                "missing_key_fields": missing,
                "invalid_key_fields": invalid,
                "exposure_classification_ambiguous": ambiguous,
                "needs_full_text": escalate,
                "full_text_eligible": bool(
                    eligibility == "INCLUDE" and escalate and base.get("pmcid")
                ),
                "extraction": extraction,
                "jbi": jbi,
            }
        )
    return sorted(results, key=lambda item: item["context_id"])


def validate_first_stage_packet(
    candidates: dict[str, Any],
    packet: dict[str, Any],
    runtime: TrackRuntime,
    *,
    progress: bool = False,
) -> dict[str, dict[str, Any]]:
    """Validate every reusable R1 byte semantically and by exact context lineage."""
    expected = expected_contexts(candidates)
    if packet.get("track") != runtime.name:
        raise ScreeningValidationError("first packet track is invalid")
    if packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION:
        raise ScreeningValidationError("first packet protocol_version is stale")
    if packet.get("model") != runtime.first_model:
        raise ScreeningValidationError(
            f"first packet uses model {packet.get('model')!r}; "
            f"expected {runtime.first_model!r}"
        )
    if packet.get("input_digest") != first_input_digest(candidates, runtime.first_model):
        raise ScreeningValidationError(
            "first packet input_digest does not match candidates.json"
        )
    results = validate_stage_packet_seal(
        packet,
        stage="first",
        model=runtime.first_model,
        expected_context_ids=expected,
        progress=progress,
    )
    subset = {item["context_id"]: expected[item["context_id"]] for item in results}
    canonical = validate_first({"results": results}, subset)
    if sorted(results, key=lambda item: item["context_id"]) != canonical:
        raise ScreeningValidationError("first packet results are not canonical")
    validate_packet_disease_scope(
        {"results": results}, stage=f"{runtime.name} first-screen"
    )
    if not progress:
        if packet.get("source_candidates") != len(candidates.get("articles", [])):
            raise ScreeningValidationError("first source-candidate count is invalid")
        if packet.get("source_contexts") != len(expected):
            raise ScreeningValidationError("first source-context count is invalid")
        if packet.get("pass") != sum(item["decision"] == "PASS" for item in results):
            raise ScreeningValidationError("first PASS count is invalid")
        if packet.get("fail") != sum(item["decision"] == "FAIL" for item in results):
            raise ScreeningValidationError("first FAIL count is invalid")
    return {item["context_id"]: item for item in results}


def validate_second_stage_packet(
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    packet: dict[str, Any],
    runtime: TrackRuntime,
    *,
    progress: bool = False,
) -> dict[str, dict[str, Any]]:
    """Validate every reusable R2 byte and its exact R1/candidate semantics."""
    first_by_context = validate_first_stage_packet(candidates, first_packet, runtime)
    expected_all = expected_contexts(candidates)
    expected = {
        cid: expected_all[cid]
        for cid, item in first_by_context.items()
        if item.get("decision") == "PASS"
    }
    if packet.get("track") != runtime.name:
        raise ScreeningValidationError("second packet track is invalid")
    if packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION:
        raise ScreeningValidationError("second packet protocol_version is stale")
    if packet.get("model") != runtime.second_model:
        raise ScreeningValidationError(
            f"second packet uses model {packet.get('model')!r}; "
            f"expected {runtime.second_model!r}"
        )
    if packet.get("source_first_model") != first_packet.get("model"):
        raise ScreeningValidationError("second packet first-model lineage is invalid")
    if packet.get("source_first_input_digest") != first_packet.get("input_digest"):
        raise ScreeningValidationError(
            "second packet is not linked to the current first-screen digest"
        )
    if packet.get("input_digest") != second_input_digest(
        candidates, first_packet, runtime.second_model
    ):
        raise ScreeningValidationError("second packet input digest is stale")
    results = validate_stage_packet_seal(
        packet,
        stage="second",
        model=runtime.second_model,
        expected_context_ids=expected,
        progress=progress,
    )
    subset = {item["context_id"]: expected[item["context_id"]] for item in results}
    canonical = validate_second({"results": results}, subset, replay=True)
    if sorted(results, key=lambda item: item["context_id"]) != canonical:
        raise ScreeningValidationError("second packet results are not canonical")
    validate_packet_disease_scope(
        {"results": results}, stage=f"{runtime.name} second-screen"
    )
    if not progress:
        if packet.get("source_first_screen_pass") != len(expected):
            raise ScreeningValidationError("second source-context count is invalid")
        checks = {
            "include": sum(item["eligibility"] == "INCLUDE" for item in results),
            "exclude": sum(item["eligibility"] == "EXCLUDE" for item in results),
            "needs_full_text": sum(bool(item.get("needs_full_text")) for item in results),
            "pmcid_full_text_candidates": sum(
                bool(item.get("full_text_eligible")) for item in results
            ),
        }
        if any(packet.get(field) != value for field, value in checks.items()):
            raise ScreeningValidationError("second disposition/gate counts are invalid")
    return {item["context_id"]: item for item in results}



def _chunks(values: list[Any], size: int) -> Iterable[list[Any]]:
    if size < 1:
        raise ValueError("batch size must be positive")
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


def _problem_unit_key(track: str, stage: str, context_ids: Iterable[str]) -> str:
    material = "\n".join([track, stage, *sorted(str(value) for value in context_ids)])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _safe_problem_error(error: Exception) -> str:
    value = one_line(error)
    value = re.sub(
        r"(?i)(api[_ -]?key|authorization|bearer)(\s*[:=]?\s*)\S+",
        r"\1\2[REDACTED]",
        value,
    )
    return value[:500]


def _problem_type(error: Exception) -> str:
    if isinstance(error, ScreeningGatewayError):
        return "gateway"
    if isinstance(error, ScreeningValidationError):
        return "strict_validation"
    if isinstance(error, ScreeningResponseError):
        return "malformed_response"
    raise TypeError(f"Unsupported recoverable screening problem: {type(error).__name__}")


def _context_audit(context_ids: Iterable[str]) -> dict[str, Any]:
    contexts: list[dict[str, str]] = []
    for value in sorted(str(item) for item in context_ids):
        parts = value.split("|", 2)
        pmid, exposure, disease_scope = (parts + [""] * 3)[:3]
        contexts.append(
            {
                "context_id": value,
                "pmid": pmid,
                "exposure": exposure,
                "disease_scope": disease_scope,
            }
        )
    return {
        "context_ids": [item["context_id"] for item in contexts],
        "contexts": contexts,
        "pmids": sorted({item["pmid"] for item in contexts if item["pmid"]}),
        "exposures": sorted(
            {item["exposure"] for item in contexts if item["exposure"]}
        ),
        "disease_scopes": sorted(
            {
                item["disease_scope"]
                for item in contexts
                if item["disease_scope"]
            }
        ),
    }


def _write_problem_event(
    output_dir: Path,
    record: dict[str, Any],
    event: str,
) -> None:
    """Keep a durable run-level audit of deferred and later resolved work."""
    path = output_dir / "screening_problem_ledger.json"
    ledger = load_json(path, {})
    if not isinstance(ledger, dict):
        ledger = {}
    pending = {
        str(item.get("unit_key")): item
        for item in ledger.get("pending", [])
        if isinstance(item, dict) and item.get("unit_key")
    }
    event_record = {
        "event": event,
        "at": utc_now(),
        **record,
    }
    if event == "deferred":
        pending[record["unit_key"]] = record
    elif event == "resolved":
        pending.pop(record["unit_key"], None)
    else:  # pragma: no cover - internal programming guard
        raise ValueError(f"Unknown screening-problem ledger event: {event}")
    events = [item for item in ledger.get("events", []) if isinstance(item, dict)]
    events.append(event_record)
    save_json(
        path,
        {
            "schema_version": 1,
            "updated_at": utc_now(),
            "pending_count": len(pending),
            "pending": sorted(pending.values(), key=lambda item: item["unit_key"]),
            "events": events,
        },
    )


def _active_deferred_problems(
    output_dir: Path,
    checkpoint: dict[str, Any],
    progress: dict[str, dict[str, Any]],
    *,
    track: str,
    stage: str,
    model: str,
) -> dict[str, dict[str, Any]]:
    active: dict[str, dict[str, Any]] = {}
    records = checkpoint.get("deferred_screening_problems")
    if records is None:  # resume checkpoints created by the earlier gateway-only contract
        records = checkpoint.get("deferred_gateway_batches", [])
    for record in records or []:
        if not isinstance(record, dict) or not record.get("unit_key"):
            continue
        active[str(record["unit_key"])] = record
    # A changed input digest legitimately resets a stage checkpoint, but the
    # run-level problem ledger is intentionally durable across that boundary.
    # Rehydrate matching pending units so completing the new lineage records
    # their resolution instead of leaving orphaned pending audit entries.
    ledger = load_json(output_dir / "screening_problem_ledger.json", {})
    for record in ledger.get("pending", []) if isinstance(ledger, dict) else []:
        if (
            isinstance(record, dict)
            and record.get("unit_key")
            and one_line(record.get("track")) == track
            and one_line(record.get("stage")) == stage
            and one_line(record.get("model")) == model
        ):
            active[str(record["unit_key"])] = record
    _resolve_completed_deferred_problems(output_dir, active, progress)
    return active


def _resolve_completed_deferred_problems(
    output_dir: Path,
    deferred_by_key: dict[str, dict[str, Any]],
    progress: dict[str, dict[str, Any]],
) -> None:
    """Close old grouped failures when a finer-grained resume completes them."""
    for unit_key, record in list(deferred_by_key.items()):
        context_ids = [str(value) for value in record.get("context_ids", [])]
        if not context_ids or not all(context_id in progress for context_id in context_ids):
            continue
        deferred_by_key.pop(unit_key, None)
        _write_problem_event(
            output_dir,
            {**record, "resolved_at": utc_now()},
            "resolved",
        )


def _run_units_with_problem_deferral(
    output_dir: Path,
    runtime: TrackRuntime,
    stage: str,
    units: list[Any],
    process_unit: Callable[[Any], None],
    context_ids_for: Callable[[Any], list[str]],
    label_for: Callable[[Any], str],
    deferred_by_key: dict[str, dict[str, Any]],
    persist_progress: Callable[[], None],
    *,
    revisit_deferred: bool = True,
) -> None:
    """Finish ordinary work, optionally revisiting recoverable problem units."""

    def metadata(unit: Any) -> tuple[str, list[str], str]:
        context_ids = sorted(context_ids_for(unit))
        return (
            _problem_unit_key(runtime.name, stage, context_ids),
            context_ids,
            label_for(unit),
        )

    # A resumed run must continue with untouched work before revisiting the
    # locations already marked as recoverable screening problems.
    ordered_units = sorted(
        units,
        key=lambda unit: (metadata(unit)[0] in deferred_by_key,),
    )
    deferred_this_pass: list[Any] = []

    def defer(unit: Any, error: Exception) -> None:
        unit_key, context_ids, label = metadata(unit)
        previous = deferred_by_key.get(unit_key) or {}
        record = {
            "unit_key": unit_key,
            "track": runtime.name,
            "stage": stage,
            "model": runtime.model_for(stage),
            "location": label,
            **_context_audit(context_ids),
            "problem_type": _problem_type(error),
            "deferrals": int(previous.get("deferrals") or 0) + 1,
            "first_deferred_at": previous.get("first_deferred_at") or utc_now(),
            "last_deferred_at": utc_now(),
            "last_error": _safe_problem_error(error),
        }
        deferred_by_key[unit_key] = record
        _write_problem_event(output_dir, record, "deferred")
        persist_progress()
        print(
            f"{runtime.name} {stage}: deferred {record['problem_type']} problem at "
            f"{label}; "
            "continuing with later work",
            flush=True,
        )

    def resolve(unit: Any) -> None:
        unit_key, _context_ids, label = metadata(unit)
        record = deferred_by_key.pop(unit_key, None)
        if record is None:
            return
        resolved = {**record, "location": label, "resolved_at": utc_now()}
        _write_problem_event(output_dir, resolved, "resolved")
        persist_progress()
        print(
            f"{runtime.name} {stage}: resolved deferred screening problem at {label}",
            flush=True,
        )

    for unit in ordered_units:
        try:
            process_unit(unit)
        except RECOVERABLE_SCREENING_PROBLEMS as exc:
            defer(unit, exc)
            deferred_this_pass.append(unit)
        else:
            resolve(unit)

    if deferred_this_pass and revisit_deferred:
        print(
            f"{runtime.name} {stage}: retrying {len(deferred_this_pass)} deferred "
            "screening-problem work unit(s) after the main pass",
            flush=True,
        )

    unresolved: list[Any] = [] if revisit_deferred else list(deferred_this_pass)
    for unit in deferred_this_pass if revisit_deferred else []:
        try:
            process_unit(unit)
        except RECOVERABLE_SCREENING_PROBLEMS as exc:
            defer(unit, exc)
            unresolved.append(unit)
        else:
            resolve(unit)

    if unresolved:
        locations = ", ".join(label_for(unit) for unit in unresolved[:10])
        suffix = "" if len(unresolved) <= 10 else f" and {len(unresolved) - 10} more"
        raise UnresolvedScreeningProblems(
            f"{runtime.name} {stage} has {len(unresolved)} unresolved deferred screening "
            f"work unit(s) after the end-of-stage retry: {locations}{suffix}; rerun "
            "the same stage to resume only the missing contexts"
        )


def _validated_call(
    runtime: TrackRuntime,
    stage: str,
    system: str,
    prompt: str,
    usage: dict[str, Any],
    validator: Callable[[dict[str, Any]], list[dict[str, Any]]],
    *,
    exposure_weights: dict[str, int] | None = None,
    on_usage: Callable[[], None] | None = None,
    fallback_validator: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    errors: list[str] = []
    retry_prompt = prompt
    last_payload: dict[str, Any] | None = None
    for _ in range(2):
        payload = call_json(
            runtime,
            stage,
            system,
            retry_prompt,
            usage,
            exposure_weights=exposure_weights,
            on_usage=on_usage,
        )
        last_payload = payload
        try:
            _validate_raw_model_response_shape(payload, stage)
            return validator(payload)
        except ScreeningValidationError as exc:
            errors.append(str(exc))
            retry_prompt = (
                prompt
                + "\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n"
                + str(exc)
                + "\nCorrect every listed contract violation and return the complete result set again."
            )
    if fallback_validator is not None and last_payload is not None:
        try:
            _validate_raw_model_response_shape(last_payload, stage)
            return fallback_validator(last_payload)
        except ScreeningValidationError as exc:
            errors.append(f"conservative fallback failed: {exc}")
    raise ScreeningValidationError(
        f"{runtime.name} {stage} response failed strict validation twice: {'; '.join(errors)}"
    )


def _exposure_weights(contexts: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Count contexts so shared-call token allocation is explicit and reproducible."""
    return dict(
        Counter(
            str(context.get("exposure") or "").strip()
            for context in contexts
            if str(context.get("exposure") or "").strip()
        )
    )


def _update_cost_report(output_dir: Path, runtime: TrackRuntime) -> None:
    if runtime.name != "chatgpt":
        return
    # Lazy import avoids coupling the standalone accounting helper to model code.
    from scripts import cost_accounting

    cost_accounting.update_cost_report_for_run(output_dir)


def _article_lookup(candidates: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(article.get("pmid") or ""): article for article in candidates.get("articles", [])}


def _first_prompt(
    articles: list[dict[str, Any]],
    contexts: dict[str, dict[str, Any]],
) -> str:
    compact = []
    for article in articles:
        pmid = str(article.get("pmid") or "")
        article_contexts = [
            {
                "context_id": cid,
                "exposure": value["exposure"],
                "cancer": value["cancer"],
                "outcome": "Incidence",
            }
            for cid, value in contexts.items()
            if value["pmid"] == pmid
        ]
        if article_contexts:
            compact.append(
                {
                    "pmid": pmid,
                    "title": article.get("title") or "",
                    "abstract": str(article.get("abstract") or ""),
                    "mesh": article.get("mesh") or [],
                    "contexts": article_contexts,
                }
            )
    return FIRST_INSTRUCTIONS + RECLASSIFICATION_ROLE_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
    )


def run_first_track(
    output_dir: Path,
    candidates: dict[str, Any],
    runtime: TrackRuntime,
    batch_size: int = 20,
    force: bool = False,
    *,
    revisit_deferred: bool = True,
) -> dict[str, Any]:
    output_path = output_dir / f"{runtime.name}_first_screen.json"
    progress_path = output_dir / f"{runtime.name}_first_screen_progress.json"
    expected = expected_contexts(candidates)
    input_digest = first_input_digest(candidates, runtime.first_model)
    existing = {} if force else load_json(output_path, {})
    if existing:
        existing_results = validate_first_stage_packet(
            candidates, existing, runtime
        )
        if set(existing_results) == set(expected):
            return existing
    checkpoint = {} if force else load_json(progress_path, {})
    if checkpoint:
        progress = validate_first_stage_packet(
            candidates, checkpoint, runtime, progress=True
        )
        usage = copy.deepcopy(checkpoint.get("usage"))
    else:
        progress = {}
        usage = empty_usage(runtime.first_model)
    deferred_by_key = _active_deferred_problems(
        output_dir,
        checkpoint,
        progress,
        track=runtime.name,
        stage="first",
        model=runtime.first_model,
    )

    def persist_progress() -> None:
        _resolve_completed_deferred_problems(output_dir, deferred_by_key, progress)
        progress_packet = {
                "updated_at": utc_now(),
                "track": runtime.name,
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": runtime.first_model,
                "input_digest": input_digest,
                "usage": usage,
                "results_by_context": progress,
                "deferred_screening_problems": sorted(
                    deferred_by_key.values(), key=lambda item: item["unit_key"]
                ),
            }
        seal_stage_packet(
            progress_packet,
            stage="first",
            model=runtime.first_model,
            results=list(progress.values()),
            expected_context_ids=expected,
            progress=True,
        )
        save_json(progress_path, progress_packet)
        _update_cost_report(output_dir, runtime)

    article_by_pmid = _article_lookup(candidates)
    pending_pmids = sorted(
        {base["pmid"] for cid, base in expected.items() if cid not in progress},
        key=lambda value: (not value.isdigit(), int(value) if value.isdigit() else value),
    )
    pending_articles = [article_by_pmid[pmid] for pmid in pending_pmids]
    work_units = list(enumerate(_chunks(pending_articles, batch_size), start=1))

    def context_ids_for(unit: tuple[int, list[dict[str, Any]]]) -> list[str]:
        _batch_number, article_batch = unit
        pmids = {str(article.get("pmid") or "") for article in article_batch}
        return [
            cid
            for cid, value in expected.items()
            if value["pmid"] in pmids
        ]

    def label_for(unit: tuple[int, list[dict[str, Any]]]) -> str:
        _batch_number, article_batch = unit
        pmids = [str(article.get("pmid") or "") for article in article_batch]
        return "PMIDs " + ",".join(pmids)

    def process_unit(unit: tuple[int, list[dict[str, Any]]]) -> None:
        batch_number, article_batch = unit
        batch_expected = {
            cid: expected[cid]
            for cid in context_ids_for(unit)
            if cid not in progress
        }
        if not batch_expected:
            return
        prompt = _first_prompt(article_batch, batch_expected)
        results = _validated_call(
            runtime,
            "first",
            FIRST_SYSTEM,
            prompt,
            usage,
            lambda payload, values=batch_expected: validate_first(payload, values),
            exposure_weights=_exposure_weights(batch_expected.values()),
            on_usage=persist_progress,
        )
        progress.update({item["context_id"]: item for item in results})
        persist_progress()
        print(
            f"{runtime.name} first screen: batch {batch_number}; {len(progress)}/{len(expected)} contexts",
            flush=True,
        )

    _run_units_with_problem_deferral(
        output_dir,
        runtime,
        "first",
        work_units,
        process_unit,
        context_ids_for,
        label_for,
        deferred_by_key,
        persist_progress,
        revisit_deferred=revisit_deferred,
    )

    results = sorted(progress.values(), key=lambda item: item["context_id"])
    if len(results) != len(expected):
        raise ScreeningValidationError(f"{runtime.name} first screen is incomplete")
    packet = {
        "schema_version": SCREENING_PACKET_SCHEMA_VERSION,
        "created_at": utc_now(),
        "track": runtime.name,
        "model": runtime.first_model,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "input_digest": input_digest,
        "source_candidates": len(candidates.get("articles", [])),
        "source_contexts": len(expected),
        "pass": sum(item["decision"] == "PASS" for item in results),
        "fail": sum(item["decision"] == "FAIL" for item in results),
        "usage": usage,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="first",
        model=runtime.first_model,
        results=results,
        expected_context_ids=expected,
    )
    save_json(output_path, packet)
    progress_path.unlink(missing_ok=True)
    _update_cost_report(output_dir, runtime)
    return packet


def _second_prompt(
    articles: list[dict[str, Any]],
    contexts: dict[str, dict[str, Any]],
) -> str:
    compact = []
    for article in articles:
        pmid = str(article.get("pmid") or "")
        article_contexts = [
            {
                "context_id": cid,
                "exposure": value["exposure"],
                "cancer": value["cancer"],
                "outcome": "Incidence",
                "reclassification_roles": value.get(
                    "reclassification_roles"
                ) or [],
                "approved_target_for_sources": value.get(
                    "approved_target_for_sources"
                ) or [],
                "classification_instruction": value.get(
                    "classification_instruction"
                ) or "",
            }
            for cid, value in contexts.items()
            if value["pmid"] == pmid
        ]
        if article_contexts:
            compact.append(
                {
                    "pmid": pmid,
                    "title": article.get("title") or "",
                    "abstract": str(article.get("abstract") or ""),
                    "mesh": article.get("mesh") or [],
                    "contexts": article_contexts,
                }
            )
    return SECOND_INSTRUCTIONS + RECLASSIFICATION_ROLE_INSTRUCTIONS + "\n\nARTICLES:\n" + json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
    )


def run_second_track(
    output_dir: Path,
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    runtime: TrackRuntime,
    batch_size: int = 8,
    force: bool = False,
) -> dict[str, Any]:
    output_path = output_dir / f"{runtime.name}_second_screen.json"
    progress_path = output_dir / f"{runtime.name}_second_screen_progress.json"
    all_expected = expected_contexts(candidates)
    first_by_context = validate_first_stage_packet(candidates, first_packet, runtime)
    passing = {
        context_id: item
        for context_id, item in first_by_context.items()
        if item.get("decision") == "PASS"
    }
    expected = {cid: all_expected[cid] for cid in passing if cid in all_expected}
    input_digest = second_input_digest(candidates, first_packet, runtime.second_model)
    existing = {} if force else load_json(output_path, {})
    if existing:
        existing_results = validate_second_stage_packet(
            candidates, first_packet, existing, runtime
        )
        if set(existing_results) == set(expected):
            return existing
    checkpoint = {} if force else load_json(progress_path, {})
    if checkpoint:
        progress = validate_second_stage_packet(
            candidates, first_packet, checkpoint, runtime, progress=True
        )
        usage = copy.deepcopy(checkpoint.get("usage"))
    else:
        progress = {}
        usage = empty_usage(runtime.second_model)
    deferred_by_key = _active_deferred_problems(
        output_dir,
        checkpoint,
        progress,
        track=runtime.name,
        stage="second",
        model=runtime.second_model,
    )

    def persist_progress() -> None:
        _resolve_completed_deferred_problems(output_dir, deferred_by_key, progress)
        progress_packet = {
                "updated_at": utc_now(),
                "track": runtime.name,
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": runtime.second_model,
                "input_digest": input_digest,
                "source_first_model": first_packet.get("model"),
                "source_first_input_digest": first_packet.get("input_digest"),
                "usage": usage,
                "results_by_context": progress,
                "deferred_screening_problems": sorted(
                    deferred_by_key.values(), key=lambda item: item["unit_key"]
                ),
            }
        seal_stage_packet(
            progress_packet,
            stage="second",
            model=runtime.second_model,
            results=list(progress.values()),
            expected_context_ids=expected,
            progress=True,
        )
        save_json(progress_path, progress_packet)
        _update_cost_report(output_dir, runtime)

    article_by_pmid = _article_lookup(candidates)
    pending_pmids = sorted({base["pmid"] for cid, base in expected.items() if cid not in progress})
    pending_articles = [article_by_pmid[pmid] for pmid in pending_pmids]
    work_units = list(enumerate(_chunks(pending_articles, batch_size), start=1))

    def context_ids_for(unit: tuple[int, list[dict[str, Any]]]) -> list[str]:
        _batch_number, article_batch = unit
        pmids = {str(article.get("pmid") or "") for article in article_batch}
        return [cid for cid, value in expected.items() if value["pmid"] in pmids]

    def label_for(unit: tuple[int, list[dict[str, Any]]]) -> str:
        _batch_number, article_batch = unit
        pmids = [str(article.get("pmid") or "") for article in article_batch]
        return "PMIDs " + ",".join(pmids)

    def process_unit(unit: tuple[int, list[dict[str, Any]]]) -> None:
        batch_number, article_batch = unit
        batch_expected = {
            cid: expected[cid]
            for cid in context_ids_for(unit)
            if cid not in progress
        }
        if not batch_expected:
            return
        prompt = _second_prompt(article_batch, batch_expected)
        results = _validated_call(
            runtime,
            "second",
            SECOND_SYSTEM,
            prompt,
            usage,
            lambda payload, values=batch_expected: validate_second(payload, values),
            exposure_weights=_exposure_weights(batch_expected.values()),
            on_usage=persist_progress,
        )
        progress.update({item["context_id"]: item for item in results})
        persist_progress()
        print(
            f"{runtime.name} second screen: batch {batch_number}; {len(progress)}/{len(expected)} contexts",
            flush=True,
        )

    _run_units_with_problem_deferral(
        output_dir,
        runtime,
        "second",
        work_units,
        process_unit,
        context_ids_for,
        label_for,
        deferred_by_key,
        persist_progress,
    )

    results = sorted(progress.values(), key=lambda item: item["context_id"])
    if len(results) != len(expected):
        raise ScreeningValidationError(f"{runtime.name} second screen is incomplete")
    packet = {
        "schema_version": SCREENING_PACKET_SCHEMA_VERSION,
        "created_at": utc_now(),
        "track": runtime.name,
        "model": runtime.second_model,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "input_digest": input_digest,
        "source_first_model": first_packet.get("model"),
        "source_first_input_digest": first_packet.get("input_digest"),
        "source_first_screen_pass": len(expected),
        "include": sum(item["eligibility"] == "INCLUDE" for item in results),
        "exclude": sum(item["eligibility"] == "EXCLUDE" for item in results),
        "needs_full_text": sum(bool(item.get("needs_full_text")) for item in results),
        "pmcid_full_text_candidates": sum(bool(item.get("full_text_eligible")) for item in results),
        "usage": usage,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="second",
        model=runtime.second_model,
        results=results,
        expected_context_ids=expected,
    )
    save_json(output_path, packet)
    progress_path.unlink(missing_ok=True)
    _update_cost_report(output_dir, runtime)
    return packet


def _merge_extraction_record(
    abstract: dict[str, Any],
    full_text: dict[str, Any],
    *,
    reaffirms_r2_estimate: bool = False,
    claimed_r2_identity_digest: str | None = None,
) -> dict[str, Any]:
    """Merge one R3 record without synthesizing an estimate across stages."""
    try:
        quantitative, estimate_source = merge_r3_estimate_bundle(
            abstract,
            full_text,
            reaffirms_r2_estimate=reaffirms_r2_estimate,
            claimed_r2_identity_digest=claimed_r2_identity_digest,
        )
    except ValueError as exc:
        raise ScreeningValidationError(f"Invalid atomic R3 estimate bundle: {exc}") from exc
    merged = {
        key: copy.deepcopy(value)
        for key, value in (abstract or {}).items()
        if key not in {"additional_records", *ESTIMATE_BUNDLE_FIELDS}
    }
    for field in ESTIMATE_BUNDLE_FIELDS:
        merged[field] = copy.deepcopy(quantitative.get(field))
    full_evidence = full_text.get("evidence") or {}
    for field in EXTRACTION_FIELDS:
        if field in ESTIMATE_BUNDLE_FIELDS:
            continue
        value = full_text.get(field)
        if value is None:
            continue
        if field == "smoking_status":
            # Smoking status is an R2-Sol field for MetaBreath.  R3 Luna may
            # recover quantitative/JBI evidence but must not replace Sol's
            # value, including NA/unavailable.
            continue
        if field == "exposure_subtype" and value == "mixed_or_unclear" and merged.get(field):
            continue
        if field == "exposure_measurement_type" and value == "unclear" and merged.get(field):
            continue
        if field in {"gender", "smoking_status"} and value == "NA" and merged.get(field) not in {None, "", "NA"}:
            continue
        merged[field] = value

    for field in (
        "ci_method",
        "ci_source_p_value",
        "ci_source_p_value_role",
        "p_value_method",
        "p_source_ci_role",
        "ci_wald_source_estimate_identity_digest",
        "p_value_wald_source_estimate_identity_digest",
        "inversion_applied",
        "needs_inversion_original",
        "inversion_provenance",
        "estimate_identity_digest",
        "estimate_bundle_digest",
    ):
        if field in quantitative:
            merged[field] = copy.deepcopy(quantitative[field])

    merged_evidence = dict((abstract or {}).get("evidence") or {})
    for field, evidence in full_evidence.items():
        if evidence:
            merged_evidence[field] = evidence
    merged["evidence"] = merged_evidence
    merged["r3_estimate_source"] = estimate_source
    merged["r3_reaffirms_r2_estimate"] = bool(reaffirms_r2_estimate)
    merged["source_r2_estimate_identity_digest"] = estimate_identity_digest(abstract)
    r2_smoking_digest = abstract.get("smoking_status_source_identity_digest")
    if (
        abstract.get("smoking_status_source_stage") == "second"
        and r2_smoking_digest == smoking_status_binding_digest(abstract)
        and smoking_status_binding_digest(merged) == r2_smoking_digest
    ):
        merged["smoking_status"] = _normalise_smoking_status(
            abstract.get("smoking_status")
        )
        merged["smoking_status_source_stage"] = "second"
        merged["smoking_status_source_identity_digest"] = r2_smoking_digest
    else:
        merged["smoking_status"] = "NA"
        merged["smoking_status_source_stage"] = "NA_no_exact_sol_identity"
        merged["smoking_status_source_identity_digest"] = None
    if not validate_wald_derivation_binding(merged):
        raise ScreeningValidationError("Merged R3 estimate has invalid Wald lineage")
    ethnicity, basis, support = infer_ethnicity(merged)
    merged["ethnicity"] = ethnicity
    merged["ethnicity_basis"] = basis
    merged["ethnicity_supporting_text"] = support
    return merged


def _stratum_dimensions(record: dict[str, Any]) -> dict[str, str]:
    """Return the explicitly known fields used to align estimate records."""
    dimensions: dict[str, str] = {}
    measurement = one_line(record.get("exposure_measurement_type")).casefold()
    subtype = one_line(record.get("exposure_subtype")).casefold()
    gender = _normalise_gender(record.get("gender"))
    smoking = _normalise_smoking_status(record.get("smoking_status"))
    if measurement and measurement != "unclear":
        dimensions["measurement"] = measurement
    if subtype and subtype != "mixed_or_unclear":
        dimensions["subtype"] = subtype
    if gender != "NA":
        dimensions["gender"] = gender.casefold()
    if smoking != "NA":
        dimensions["smoking"] = smoking.casefold()
    # ``unclear`` is also the full-text schema's practical unchanged marker.
    # If quantification/comparison is supplied alongside it, use those labels
    # to align with an abstract dietary stratum. They are ignored for an
    # explicitly non-dietary human-biospecimen record.
    if measurement != "human_biospecimen":
        quantification = one_line(record.get("exposure_quantification")).casefold()
        comparison = one_line(record.get("comparison_type")).casefold()
        if quantification and quantification not in {"na", "n/a"}:
            dimensions["quantification"] = quantification
        if comparison and comparison not in {"na", "n/a"}:
            dimensions["comparison"] = comparison
    return dimensions


def _stratum_match_score(
    abstract: dict[str, Any],
    full_text: dict[str, Any],
) -> int | None:
    """Score compatible strata, treating full-text unchanged markers as wildcards."""
    abstract_dimensions = _stratum_dimensions(abstract)
    full_dimensions = _stratum_dimensions(full_text)
    shared = abstract_dimensions.keys() & full_dimensions.keys()
    if any(abstract_dimensions[field] != full_dimensions[field] for field in shared):
        return None
    return len(shared)


def _prepare_merged_record(
    record: dict[str, Any], *, source_stage: str = "full_text"
) -> dict[str, Any]:
    prepared = {
        key: value
        for key, value in (record or {}).items()
        if key != "additional_records"
    }
    prepared["evidence"] = dict((record or {}).get("evidence") or {})
    if source_stage == "second":
        if (
            prepared.get("smoking_status_source_stage") != "second"
            or prepared.get("smoking_status_source_identity_digest")
            != smoking_status_binding_digest(prepared)
        ):
            raise ScreeningValidationError("R2 smoking-status lineage is invalid")
        prepared["r3_estimate_source"] = "r2_no_r3_estimate"
    else:
        prepared["smoking_status"] = "NA"
        prepared["smoking_status_source_stage"] = "NA_no_exact_sol_identity"
        prepared["smoking_status_source_identity_digest"] = None
        prepared["r3_estimate_source"] = "r3_new_estimate_unmatched"
    if not validate_wald_derivation_binding(prepared):
        raise ScreeningValidationError("Unmatched R3 estimate has invalid Wald lineage")
    ethnicity, basis, support = infer_ethnicity(prepared)
    prepared["ethnicity"] = ethnicity
    prepared["ethnicity_basis"] = basis
    prepared["ethnicity_supporting_text"] = support
    return prepared


def _merge_extractions(
    abstract: dict[str, Any],
    full_text: dict[str, Any],
    *,
    reaffirms_r2_estimate: bool = False,
    claimed_r2_identity_digest: str | None = None,
) -> dict[str, Any]:
    """Merge primary/additional estimates without dropping either source's strata."""
    abstract_records = extraction_records(abstract)
    full_text_records = extraction_records(full_text)

    # Prefer the most specifically aligned records, then preserve source order.
    # This makes a full-text record with explicit Female/current-smoker labels
    # match that abstract stratum before an otherwise compatible NA record.
    candidate_pairs: list[tuple[int, int, int]] = []
    for abstract_index, abstract_record in enumerate(abstract_records):
        for full_index, full_record in enumerate(full_text_records):
            score = _stratum_match_score(abstract_record, full_record)
            if score is not None:
                candidate_pairs.append((score, abstract_index, full_index))
    candidate_pairs.sort(
        key=lambda item: (
            -item[0],
            abs(item[1] - item[2]),
            item[2],
            item[1],
        )
    )
    abstract_to_full: dict[int, int] = {}
    matched_full: set[int] = set()
    for _score, abstract_index, full_index in candidate_pairs:
        if abstract_index in abstract_to_full or full_index in matched_full:
            continue
        abstract_to_full[abstract_index] = full_index
        matched_full.add(full_index)

    merged_records = []
    for index, abstract_record in enumerate(abstract_records):
        if index in abstract_to_full:
            merged_records.append(
                _merge_extraction_record(
                    abstract_record,
                    full_text_records[abstract_to_full[index]],
                    reaffirms_r2_estimate=(
                        reaffirms_r2_estimate
                        if index == 0 and abstract_to_full[index] == 0
                        else False
                    ),
                    claimed_r2_identity_digest=(
                        claimed_r2_identity_digest
                        if index == 0 and abstract_to_full[index] == 0
                        else None
                    ),
                )
            )
        else:
            merged_records.append(
                _prepare_merged_record(abstract_record, source_stage="second")
            )
    for index, full_record in enumerate(full_text_records):
        if index not in matched_full:
            merged_records.append(
                _prepare_merged_record(full_record, source_stage="full_text")
            )

    # Normalised model packets reject duplicates within a source. A duplicate
    # appearing only after cross-source matching is ambiguous: silently choosing
    # the later estimate could change the meta-analysis input. Fail closed so the
    # full-text fallback can retain the validated abstract result as not poolable.
    deduplicated: list[dict[str, Any]] = []
    positions: dict[tuple[str, ...], int] = {}
    for record in merged_records:
        key = _record_stratum_key(record)
        if key in positions:
            raise ScreeningValidationError(
                "Each additional record must represent a distinct gender, "
                "smoking-status, measurement subtype, or dietary-intake "
                "quantification stratum"
            )
        else:
            positions[key] = len(deduplicated)
            deduplicated.append(
                _prepare_merged_record(
                    record,
                    source_stage=(
                        "second"
                        if record.get("smoking_status_source_stage") == "second"
                        else "full_text"
                    ),
                )
            )

    if not deduplicated:
        return {}
    merged = deduplicated[0]
    merged["additional_records"] = deduplicated[1:]
    return merged


def validate_full_text(
    payload: dict[str, Any],
    expected: dict[str, dict[str, Any]],
    *,
    source_text: str | None = None,
    source_identifier: str | None = None,
    source_url: str | None = None,
    allow_nonpoolable_fallback: bool = False,
) -> list[dict[str, Any]]:
    returned = _exact_results(payload, expected)
    results = []
    for cid, base in expected.items():
        raw = returned[cid]
        status = str(raw.get("status") or "").upper()
        code = raw.get("exclusion_code")
        reason = one_sentence(raw.get("reason"))
        try:
            reaffirms_r2 = strict_bool(
                raw.get("reaffirms_r2_estimate"), "reaffirms_r2_estimate"
            )
        except ValueError as exc:
            raise ScreeningValidationError(str(exc)) from exc
        claimed_r2_digest = one_line(raw.get("r2_estimate_identity_digest")) or None
        if claimed_r2_digest is not None and not re.fullmatch(
            r"[0-9a-f]{64}", claimed_r2_digest
        ):
            raise ScreeningValidationError("r2_estimate_identity_digest is invalid")
        pooling_block: str | None = None
        fallback_applied = False
        if status not in {"INCLUDE", "EXCLUDE"}:
            raise ScreeningValidationError(f"Invalid full-text status for {cid}: {status!r}")
        if status == "EXCLUDE":
            if reaffirms_r2 or claimed_r2_digest is not None:
                raise ScreeningValidationError(
                    "Excluded R3 results cannot reaffirm an R2 estimate"
                )
            extraction = None
            jbi = None
            normalized_code = _normalise_protocol_exclusion_code(code)
            if normalized_code is None:
                if not allow_nonpoolable_fallback:
                    raise ScreeningValidationError(
                        f"Invalid full-text exclusion code for {cid}: {code!r}"
                    )
                code = None
                final_status = "ELIGIBLE_NOT_POOLABLE"
                extraction = copy.deepcopy(base.get("extraction") or {})
                jbi = copy.deepcopy(base.get("jbi"))
                pooling_block = "unsupported_full_text_exclusion_code"
                fallback_applied = True
                reason = (
                    "The full-text response supplied no supported protocol exclusion "
                    "code, so the article remains eligible but is not poolable pending "
                    "manual adjudication."
                )
            else:
                code = normalized_code
                final_status = "EXCLUDE"
        else:
            # Quality appraisal is an independent full-text result. Validate it
            # even when the estimate itself must later be retained as not
            # poolable; malformed JBI data must never be swallowed by fallback.
            jbi = _strict_jbi(raw.get("jbi"))
            if code not in (None, ""):
                if not allow_nonpoolable_fallback:
                    raise ScreeningValidationError(
                        f"Included full-text context {cid} has exclusion code"
                    )
                extraction = copy.deepcopy(base.get("extraction") or {})
                code = None
                final_status = "ELIGIBLE_NOT_POOLABLE"
                pooling_block = "conflicting_full_text_disposition"
                fallback_applied = True
                reason = (
                    "The full-text response supplied conflicting inclusion and "
                    "exclusion fields, so the article is eligible but not poolable "
                    "pending manual adjudication."
                )
            elif _has_unsupported_target_effect_type(raw.get("extraction")):
                extraction = copy.deepcopy(base.get("extraction") or {})
                code = None
                final_status = "ELIGIBLE_NOT_POOLABLE"
                pooling_block = "unsupported_effect_measure"
                fallback_applied = True
                reason = (
                    "The full text reports an effect measure outside the supported OR, "
                    "RR, IRR, or HR set, so the article is eligible but not poolable."
                )
            else:
                try:
                    full_extraction = _normalise_extraction(
                        raw.get("extraction"),
                        context=raw,
                        required_source="full_text",
                        source_text=source_text,
                        source_identifier=source_identifier,
                        source_url=source_url,
                    )
                    extraction = _merge_extractions(
                        base.get("extraction") or {},
                        full_extraction,
                        reaffirms_r2_estimate=reaffirms_r2,
                        claimed_r2_identity_digest=claimed_r2_digest,
                    )
                except ScreeningValidationError as exc:
                    if not allow_nonpoolable_fallback:
                        raise
                    disposition = _full_text_nonpoolable_disposition(exc)
                    if disposition is None:
                        raise
                    pooling_block, reason = disposition
                    fallback_applied = True
                    extraction = copy.deepcopy(base.get("extraction") or {})
                    code = None
                    final_status = "ELIGIBLE_NOT_POOLABLE"
                else:
                    code = None
                    final_status = (
                        "INCLUDE_META"
                        if is_poolable(extraction, jbi)
                        else "ELIGIBLE_NOT_POOLABLE"
                    )
        results.append(
            {
                **base,
                "final_status": final_status,
                "full_text_status": final_status,
                "exclusion_code": code,
                "reason": reason,
                "missing_key_fields": missing_key_fields(extraction),
                "invalid_key_fields": invalid_key_fields(extraction),
                "exposure_classification_ambiguous": (
                    exposure_classification_ambiguous(extraction)
                ),
                "extraction": extraction,
                "jbi": jbi,
                "reaffirms_r2_estimate": reaffirms_r2,
                "r2_estimate_identity_digest": estimate_identity_digest(
                    base.get("extraction") or {}
                ),
                "r3_estimate_source": (
                    (extraction or {}).get("r3_estimate_source")
                    if isinstance(extraction, dict)
                    else None
                ),
                "r3_model_result": copy.deepcopy(raw),
                "pmc_source_status": "full_text",
                "full_text_validation_fallback": fallback_applied,
                "full_text_pooling_block": pooling_block,
            }
        )
    return sorted(results, key=lambda item: item["context_id"])


def full_text_result_source_metadata(
    context: dict[str, Any],
    sources: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Return durable source provenance for a full-text result row."""
    source_key = full_text_source_key(context, sources)
    source = sources.get(source_key) or {
        "status": "no_pmcid" if not source_key else "unavailable",
        "source_type": "unavailable",
    }
    return {
        # Keep the established field for downstream compatibility; the
        # full_text_source_* fields disambiguate PMC from authorized local text.
        "pmc_source_status": one_line(source.get("status")) or "unavailable",
        "full_text_source_key": source_key,
        "full_text_source_type": one_line(source.get("source_type"))
        or ("pmc" if source_key.upper().startswith("PMC") else "unavailable"),
        "full_text_source_identifier": one_line(source.get("source_identifier"))
        or source_key,
        "full_text_provenance_url": one_line(source.get("provenance_url")),
        "full_text_authorized_access_basis": one_line(
            source.get("authorized_access_basis")
        ),
        "pmc_source_receipt_sha256": one_line(
            (source.get("receipt") or {}).get("receipt_sha256")
        ),
    }


def unavailable_full_text_record(
    context: dict[str, Any],
    source_status: str,
    error: str = "",
    *,
    source_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pmcid = context.get("pmcid")
    if not pmcid:
        reason = (
            "Full text was indicated but neither a PMCID nor an authorized "
            "run-local source was available, so missing evidence could not be recovered."
        )
    elif source_status == "fetch_failed":
        reason = "The PMC full text could not be retrieved after retries, so missing evidence could not be recovered."
    else:
        reason = "The PMC record did not contain usable full article text, so missing evidence could not be recovered."
    return {
        **context,
        "final_status": "ELIGIBLE_NOT_POOLABLE",
        "full_text_status": "ELIGIBLE_NOT_POOLABLE",
        "exclusion_code": None,
        "reason": reason,
        "missing_key_fields": missing_key_fields(context.get("extraction")),
        "pmc_source_status": source_status,
        "pmc_error": one_line(error)[:500],
        **(source_metadata or {}),
    }


def _complete_pmc_manifest_entry(entry: dict[str, Any]) -> bool:
    """Return whether a manifest row is a replayable direct-body PMC receipt."""
    return bool(
        entry.get("status") == "full_text"
        and entry.get("source_type") == "pmc"
        and entry.get("receipt_sha256")
        and entry.get("nested_articles_excluded") is True
        and entry.get("direct_main_article_body") is True
    )


def _r2_context_audit_snapshot(context: dict[str, Any]) -> dict[str, Any]:
    """Bind an unresolved source row to its exact R2 science and demographics."""
    extraction = context.get("extraction") or {}
    smoking_bindings = [
        {
            "smoking_status": record.get("smoking_status"),
            "smoking_status_source_stage": record.get(
                "smoking_status_source_stage"
            ),
            "smoking_status_source_identity_digest": record.get(
                "smoking_status_source_identity_digest"
            ),
        }
        for record in extraction_records(extraction)
    ]
    return {
        "context_id": one_line(context.get("context_id")),
        "r2_context_digest": digest_json(context),
        "r2_extraction_digest": digest_json(extraction),
        "r2_jbi_digest": digest_json(context.get("jbi")),
        "r2_smoking_bindings": smoking_bindings,
    }


def _raw_r3_has_inequality_bounded_p_value(result: dict[str, Any]) -> bool:
    """Identify the one conservative checkpoint migration authorized in R3."""
    raw = result.get("r3_model_result") or {}
    for record in extraction_records(raw.get("extraction")):
        evidence = record.get("evidence") or {}
        excerpt = one_line((evidence.get("p_value") or {}).get("excerpt"))
        if _p_value_relation(record.get("p_value")) or _p_value_relation(excerpt):
            return True
    return False


def _record_full_text_normalization_migrations(
    output_dir: Path,
    track: str,
    model: str,
    migrations: list[dict[str, Any]],
) -> None:
    """Retain old/new hashes when a bounded-p checkpoint is reconstructed."""
    if not migrations:
        return
    path = output_dir / f"{track}_full_text_normalization_migrations.json"
    existing = load_json(path, {})
    prior = {
        one_line(item.get("context_id")): item
        for item in (existing.get("migrations") or [])
        if isinstance(item, dict) and one_line(item.get("context_id"))
    }
    changed = False
    for migration in migrations:
        context_id = one_line(migration.get("context_id"))
        previous = prior.get(context_id) or {}
        candidate = {
            **migration,
            "first_recorded_at": previous.get("first_recorded_at") or utc_now(),
            "last_verified_at": previous.get("last_verified_at") or utc_now(),
        }
        if previous and all(previous.get(key) == value for key, value in migration.items()):
            continue
        prior[context_id] = candidate
        changed = True
    if existing and not changed:
        return
    save_json(
        path,
        {
            "schema_version": 1,
            "updated_at": utc_now(),
            "track": track,
            "stage": "full_text",
            "model": model,
            "normalization": "inequality_bounded_target_p_to_missing_then_wald_if_supported",
            "scientific_rationale": (
                "An inequality bounds but does not identify an exact target p value. "
                "The numeric placeholder is discarded; a p value is reconstructed "
                "only when a valid 95% target-effect CI supports the pre-specified "
                "two-sided Wald calculation."
            ),
            "migrations": [prior[key] for key in sorted(prior)],
        },
    )


def _write_full_text_source_problems(
    output_dir: Path,
    second_packet: dict[str, Any],
    runtime: TrackRuntime,
    contexts: dict[str, dict[str, Any]],
    source_manifest: dict[str, dict[str, Any]],
) -> tuple[set[str], set[str]]:
    """Ledger source-unresolved R3 contexts without assigning a decision.

    A PMCID can be genuine while its EFetch JATS record contains no direct
    article body.  That is a retryable source-format problem, not an exclusion.
    Ready contexts may continue to Luna in a sealed partial checkpoint; these
    rows remain absent from model results and therefore incur zero model cost.
    """
    by_source: dict[str, list[dict[str, Any]]] = {}
    for context in contexts.values():
        source_key = full_text_source_key(context, {})
        by_source.setdefault(source_key, []).append(context)

    ready_context_ids: set[str] = set()
    unresolved_context_ids: set[str] = set()
    problems: list[dict[str, Any]] = []
    for source_key, source_contexts in sorted(by_source.items()):
        entry = source_manifest.get(source_key) or {}
        context_ids = sorted(
            one_line(context.get("context_id")) for context in source_contexts
        )
        if _complete_pmc_manifest_entry(entry):
            ready_context_ids.update(context_ids)
            continue
        unresolved_context_ids.update(context_ids)
        error = one_line(entry.get("error"))
        problem_type = (
            "pmc_jats_missing_direct_body"
            if "exactly one direct body" in error
            else "pmc_source_unavailable_or_invalid"
        )
        problems.append(
            {
                "source_key": source_key,
                "pmid": one_line(source_contexts[0].get("pmid")),
                "context_ids": context_ids,
                "source_status": one_line(entry.get("status")) or "unavailable",
                "problem_type": problem_type,
                "reason": error or "Verified complete PMC article text was not retrieved.",
                "retryable": True,
                "later_retry_strategy": (
                    "Use an audited official PMC HTML or PDF fallback only after "
                    "that source contract is implemented and validated."
                ),
                "scientific_decision": None,
                "exclusion_code": None,
                "r3_model_calls": 0,
                "r2_context_snapshots": [
                    _r2_context_audit_snapshot(context)
                    for context in sorted(
                        source_contexts,
                        key=lambda item: one_line(item.get("context_id")),
                    )
                ],
            }
        )

    second_path = output_dir / f"{runtime.name}_second_screen.json"
    second_file_sha256 = (
        hashlib.sha256(second_path.read_bytes()).hexdigest()
        if second_path.is_file()
        else None
    )
    packet = {
        "schema_version": 1,
        "updated_at": utc_now(),
        "track": runtime.name,
        "stage": "full_text",
        "model": runtime.full_text_model,
        "status": "source_unresolved" if problems else "resolved",
        "source_second_model": second_packet.get("model"),
        "source_second_input_digest": second_packet.get("input_digest"),
        "source_second_packet_digest": second_packet.get("packet_digest"),
        "source_second_results_digest": second_packet.get("results_digest"),
        "source_second_file_sha256": second_file_sha256,
        "expected_context_count": len(contexts),
        "ready_context_count": len(ready_context_ids),
        "source_unresolved_context_count": len(unresolved_context_ids),
        "ready_context_ids": sorted(ready_context_ids),
        "source_unresolved_context_ids": sorted(unresolved_context_ids),
        "ready_context_ids_digest": digest_strings(ready_context_ids),
        "source_unresolved_context_ids_digest": digest_strings(
            unresolved_context_ids
        ),
        "scientific_decisions_for_source_unresolved": 0,
        "exclusions_for_source_unresolved": 0,
        "model_calls_for_source_unresolved": 0,
        "problems": problems,
    }
    save_json(
        output_dir / f"{runtime.name}_{FULL_TEXT_SOURCE_PROBLEMS_SUFFIX}",
        packet,
    )
    return ready_context_ids, unresolved_context_ids


def load_full_text_manual_sources(
    output_dir: Path,
    contexts: dict[str, dict[str, Any]],
) -> dict[str, dict[str, str]]:
    """Load explicitly authorized, context-bound local full text for this run.

    The JSON manifest is only metadata.  It may point to UTF-8 ``.txt`` files
    below ``full_text_manual/`` in the same run, never to an external path or a
    URL to fetch.  Entries are restricted to contexts without a PMCID so PMC
    remains the sole automatic retrieval path.
    """
    path = output_dir / FULL_TEXT_MANUAL_SOURCES_FILENAME
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8") as handle:
            packet = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ScreeningValidationError(
            f"Invalid manual full-text source manifest: {path}"
        ) from exc
    if not isinstance(packet, dict) or set(packet) != {"schema_version", "sources"}:
        raise ScreeningValidationError(
            f"Manual full-text source manifest has unexpected fields: {path}"
        )
    records = packet.get("sources")
    if packet.get("schema_version") != 1 or not isinstance(records, list):
        raise ScreeningValidationError(
            f"Invalid manual full-text source manifest: {path}"
        )

    manual_root = (output_dir / FULL_TEXT_MANUAL_DIRECTORY).resolve()
    allowed_fields = {
        "context_id",
        "pmid",
        "text_file",
        "provenance_url",
        "authorized_access_basis",
    }
    sources: dict[str, dict[str, str]] = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != allowed_fields:
            raise ScreeningValidationError(
                "Each manual full-text source must contain exactly context_id, "
                "pmid, text_file, provenance_url, and authorized_access_basis"
            )
        context_id = one_line(record.get("context_id"))
        pmid = one_line(record.get("pmid"))
        context = contexts.get(context_id)
        source_key = manual_full_text_source_key(context_id)
        if not context_id or context is None or source_key in sources:
            raise ScreeningValidationError(
                f"Unknown or duplicate manual full-text context: {context_id!r}"
            )
        if pmid != one_line(context.get("pmid")):
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} does not match its PMID"
            )
        if one_line(context.get("pmcid")):
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} cannot override an available PMCID"
            )

        text_file = one_line(record.get("text_file"))
        relative = Path(text_file)
        if (
            not text_file
            or relative.is_absolute()
            or relative.suffix.casefold() != ".txt"
            or not relative.parts
            or relative.parts[0] != FULL_TEXT_MANUAL_DIRECTORY
            or any(part in {"", ".", ".."} for part in relative.parts)
            or relative.as_posix() != text_file
        ):
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} has an unsafe text_file"
            )
        text_path = (output_dir / relative).resolve()
        try:
            text_path.relative_to(manual_root)
        except ValueError as exc:
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} escapes {FULL_TEXT_MANUAL_DIRECTORY}/"
            ) from exc
        if not text_path.is_file():
            raise ScreeningValidationError(
                f"Manual full-text source file does not exist: {text_file}"
            )
        try:
            text = text_path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} must be a readable UTF-8 file"
            ) from exc
        if "\x00" in text or len(text) < 2000:
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} is not usable full article text"
            )

        provenance_url = one_line(record.get("provenance_url"))
        parsed_url = urlparse(provenance_url)
        if (
            parsed_url.scheme != "https"
            or not parsed_url.hostname
            or parsed_url.username is not None
            or parsed_url.password is not None
        ):
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} requires a public HTTPS provenance URL"
            )
        access_basis = one_line(record.get("authorized_access_basis"))
        if access_basis not in FULL_TEXT_MANUAL_ACCESS_BASES:
            raise ScreeningValidationError(
                f"Manual full-text source {context_id} has an invalid authorized access basis"
            )
        sources[source_key] = {
            "status": "full_text",
            "text": text,
            "error": "",
            "source_type": "manual_local",
            "source_identifier": context_id,
            "pmid": pmid,
            "context_id": context_id,
            "provenance_url": provenance_url,
            "authorized_access_basis": access_basis,
            "text_file": text_file,
        }
    return sources


def load_full_text_manual_adjudications(
    output_dir: Path,
    contexts: dict[str, dict[str, Any]],
) -> dict[str, dict[str, str | None]]:
    """Load conservative, run-specific resolutions for repeatedly deferred contexts."""
    path = output_dir / FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME
    if not path.exists():
        return {}
    packet = load_json(path, {})
    if not isinstance(packet, dict) or set(packet) != {
        "schema_version",
        "recorded_at",
        "adjudications",
    }:
        raise ScreeningValidationError(
            f"Manual adjudication packet has unexpected fields: {path}"
        )
    records = packet.get("adjudications")
    if packet.get("schema_version") != 1 or not isinstance(records, list):
        raise ScreeningValidationError(f"Invalid manual adjudication packet: {path}")
    recorded_at = one_line(packet.get("recorded_at"))
    if not recorded_at:
        raise ScreeningValidationError(f"Manual adjudication packet lacks recorded_at: {path}")
    try:
        recorded_time = datetime.fromisoformat(recorded_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ScreeningValidationError(
            f"Manual adjudication packet has invalid recorded_at: {path}"
        ) from exc
    if recorded_time.tzinfo is None or recorded_time.utcoffset() is None:
        raise ScreeningValidationError(
            f"Manual adjudication packet recorded_at must include a timezone: {path}"
        )
    adjudications: dict[str, dict[str, str | None]] = {}
    allowed_fields = {
        "context_id",
        "full_text_status",
        "exclusion_code",
        "reason",
    }
    for record in records:
        if not isinstance(record, dict) or set(record) != allowed_fields:
            raise ScreeningValidationError(f"Invalid manual adjudication record: {record!r}")
        context_id = one_line(record.get("context_id"))
        status = one_line(record.get("full_text_status")).upper()
        code = one_line(record.get("exclusion_code")) or None
        reason = one_sentence(record.get("reason"))
        if context_id not in contexts or context_id in adjudications:
            raise ScreeningValidationError(
                f"Unknown or duplicate manual adjudication context: {context_id!r}"
            )
        if status not in {"ELIGIBLE_NOT_POOLABLE", "EXCLUDE"}:
            raise ScreeningValidationError(
                f"Manual adjudication {context_id} has invalid status: {status!r}"
            )
        if status == "EXCLUDE" and code not in EXCLUSION_CODES:
            raise ScreeningValidationError(
                f"Manual adjudication {context_id} has invalid exclusion code: {code!r}"
            )
        if status != "EXCLUDE" and code is not None:
            raise ScreeningValidationError(
                f"Non-excluded manual adjudication {context_id} cannot have an exclusion code"
            )
        adjudications[context_id] = {
            "full_text_status": status,
            "exclusion_code": code,
            "reason": reason,
            "recorded_at": recorded_at,
        }
    return adjudications


def apply_full_text_manual_adjudications(
    results_by_context: dict[str, dict[str, Any]],
    adjudications: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Apply a timestamped human disposition only after every Luna review exists."""
    updated = copy.deepcopy(results_by_context)
    for cid, adjudication in adjudications.items():
        if cid not in updated:
            raise ScreeningValidationError(
                f"Manual adjudication cannot replace missing Luna result {cid}"
            )
        item = updated[cid]
        status = str(adjudication["full_text_status"])
        item["final_status"] = status
        item["full_text_status"] = status
        item["exclusion_code"] = adjudication.get("exclusion_code")
        item["reason"] = one_sentence(adjudication.get("reason"))
        item["manual_full_text_adjudication"] = True
        item["manual_full_text_adjudication_source"] = (
            FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME
        )
        item["manual_full_text_adjudication_recorded_at"] = adjudication[
            "recorded_at"
        ]
        if status == "EXCLUDE":
            item["extraction"] = None
            item["jbi"] = None
            item["missing_key_fields"] = []
            item["invalid_key_fields"] = []
            item["exposure_classification_ambiguous"] = False
        updated[cid] = item
    return updated



def run_full_text_track(
    output_dir: Path,
    second_packet: dict[str, Any],
    sources: dict[str, dict[str, Any]],
    runtime: TrackRuntime,
    force: bool = False,
) -> dict[str, Any]:
    output_path = output_dir / f"{runtime.name}_full_text_review.json"
    progress_path = output_dir / f"{runtime.name}_full_text_review_progress.json"
    validate_packet_disease_scope(
        second_packet,
        stage=f"{runtime.name} second-screen",
    )
    contexts = {
        item["context_id"]: item
        for item in second_packet.get("results", [])
        if full_text_gate(item)
    }
    relevant_source_keys = {
        full_text_source_key(item, sources) for item in contexts.values()
    }
    source_manifest = full_text_source_manifest(sources, relevant_source_keys)
    retrieval_failures = [
        {
            "source_key": source_key,
            "status": entry.get("status") or "unavailable",
            "reason": entry.get("error") or "Verified full PMC article text was not retrieved.",
        }
        for source_key, entry in source_manifest.items()
        if not _complete_pmc_manifest_entry(entry)
    ]
    if retrieval_failures:
        save_json(
            output_dir / f"{runtime.name}_full_text_retrieval_failures.json",
            {
                "schema_version": 1,
                "recorded_at": utc_now(),
                "model": runtime.full_text_model,
                "failures": retrieval_failures,
            },
        )
    _ready_context_ids, source_unresolved_context_ids = (
        _write_full_text_source_problems(
            output_dir,
            second_packet,
            runtime,
            contexts,
            source_manifest,
        )
    )
    manual_adjudications = (
        load_full_text_manual_adjudications(output_dir, contexts) if contexts else {}
    )
    input_digest = full_text_input_digest(
        second_packet,
        runtime.full_text_model,
        source_manifest,
        manual_adjudications,
    )
    existing = {} if force else load_json(output_path, {})
    if existing:
        existing_results = validate_full_text_packet_lineage(
            second_packet,
            existing,
            runtime.name,
            runtime.full_text_model,
            output_dir=output_dir,
            sources=sources,
        )
        if set(existing_results) == set(contexts):
            return existing
    checkpoint = {} if force else load_json(progress_path, {})
    if checkpoint:
        progress = validate_full_text_packet_lineage(
            second_packet,
            checkpoint,
            runtime.name,
            runtime.full_text_model,
            output_dir=output_dir,
            sources=sources,
            progress=True,
        )
        usage = copy.deepcopy(checkpoint.get("usage"))
    else:
        progress = {}
        usage = empty_usage(runtime.full_text_model)
    deferred_by_key = _active_deferred_problems(
        output_dir,
        checkpoint,
        progress,
        track=runtime.name,
        stage="full_text",
        model=runtime.full_text_model,
    )

    def persist_progress() -> None:
        _resolve_completed_deferred_problems(output_dir, deferred_by_key, progress)
        progress_packet = {
                "updated_at": utc_now(),
                "track": runtime.name,
                "protocol_version": SCREENING_PROTOCOL_VERSION,
                "model": runtime.full_text_model,
                "input_digest": input_digest,
                "source_second_model": second_packet.get("model"),
                "source_second_input_digest": second_packet.get("input_digest"),
                "source_manifest": source_manifest,
                "manual_adjudications_digest": digest_json(manual_adjudications),
                "usage": usage,
                "results_by_context": progress,
                "deferred_screening_problems": sorted(
                    deferred_by_key.values(), key=lambda item: item["unit_key"]
                ),
            }
        seal_stage_packet(
            progress_packet,
            stage="full_text",
            model=runtime.full_text_model,
            results=list(progress.values()),
            expected_context_ids=contexts,
            progress=True,
        )
        save_json(progress_path, progress_packet)
        _update_cost_report(output_dir, runtime)

    by_source_key: dict[str, list[dict[str, Any]]] = {}
    for cid, context in contexts.items():
        if cid in progress:
            continue
        source_key = full_text_source_key(context, sources)
        source = sources.get(source_key, {"status": "no_pmcid"})
        if source.get("status") != "full_text":
            if cid not in source_unresolved_context_ids:
                raise ScreeningValidationError(
                    f"Verified full PMC article text is unavailable for {source_key}"
                )
            continue
        by_source_key.setdefault(source_key, []).append(context)

    work_units = sorted(by_source_key.items())

    def context_ids_for(unit: tuple[str, list[dict[str, Any]]]) -> list[str]:
        _pmcid, article_contexts = unit
        return [item["context_id"] for item in article_contexts]

    def label_for(unit: tuple[str, list[dict[str, Any]]]) -> str:
        source_key, _article_contexts = unit
        source = sources[source_key]
        if source.get("source_type") == "manual_local":
            return f"authorized local source for PMID {source.get('pmid')}"
        return f"PMCID {source_key}"

    def process_unit(unit: tuple[str, list[dict[str, Any]]]) -> None:
        source_key, article_contexts = unit
        source = sources[source_key]
        expected = {
            item["context_id"]: item
            for item in article_contexts
            if item["context_id"] not in progress
        }
        if not expected:
            return
        compact = [
            {
                "context_id": item["context_id"],
                "pmid": item["pmid"],
                "pmcid": item["pmcid"],
                "full_text_source_type": source.get("source_type") or "pmc",
                "full_text_source_url": source.get("provenance_url")
                or f"https://pmc.ncbi.nlm.nih.gov/articles/{source_key}/",
                "authorized_access_basis": source.get("authorized_access_basis") or None,
                "title": item["title"],
                "exposure": item["exposure"],
                "cancer": item["cancer"],
                "missing_key_fields": item.get("missing_key_fields") or [],
                "abstract_jbi_grade": (item.get("jbi") or {}).get("grade"),
                "r2_estimate_identity_digest": estimate_identity_digest(
                    item.get("extraction") or {}
                ),
                "reclassification_roles": item.get(
                    "reclassification_roles"
                ) or [],
                "approved_target_for_sources": item.get(
                    "approved_target_for_sources"
                ) or [],
                "classification_instruction": item.get(
                    "classification_instruction"
                ) or "",
            }
            for item in expected.values()
        ]
        prompt = (
            FULL_TEXT_INSTRUCTIONS
            + RECLASSIFICATION_ROLE_INSTRUCTIONS
            + "\n\nCONTEXTS:\n"
            + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
            + "\n\nFULL ARTICLE TEXT:\n"
            + source["text"]
        )
        provenance_url = one_line(source.get("provenance_url"))
        source_identifier = (
            None
            if source.get("source_type") == "manual_local"
            else source_key
        )
        results = _validated_call(
            runtime,
            "full_text",
            FULL_TEXT_SYSTEM,
            prompt,
            usage,
            lambda payload, values=expected, text=source["text"], identifier=source_identifier, url=provenance_url: validate_full_text(
                payload,
                values,
                source_text=text,
                source_identifier=identifier,
                source_url=url or None,
            ),
            exposure_weights=_exposure_weights(expected.values()),
            on_usage=persist_progress,
            fallback_validator=lambda payload, values=expected, text=source["text"], identifier=source_identifier, url=provenance_url: validate_full_text(
                payload,
                values,
                source_text=text,
                source_identifier=identifier,
                source_url=url or None,
                allow_nonpoolable_fallback=True,
            ),
        )
        for item in results:
            item.update(full_text_result_source_metadata(item, sources))
            item["full_text_characters_reviewed"] = len(source["text"])
            progress[item["context_id"]] = item
        persist_progress()
        print(
            f"{runtime.name} full-text screen: {source_key}; "
            f"{len(progress)}/{len(contexts)} contexts",
            flush=True,
        )

    _run_units_with_problem_deferral(
        output_dir,
        runtime,
        "full_text",
        work_units,
        process_unit,
        context_ids_for,
        label_for,
        deferred_by_key,
        persist_progress,
    )

    if source_unresolved_context_ids:
        # Persist a sealed partial checkpoint containing only contexts that
        # actually received Luna review.  Source-unresolved contexts remain in
        # their separate retry ledger with no decision and no model cost.
        persist_progress()
        raise UnresolvedScreeningProblems(
            f"{runtime.name} full_text completed {len(progress)}/{len(contexts)} "
            "contexts; verified full PMC content remains unavailable for "
            f"{len(source_unresolved_context_ids)} context(s) across "
            f"{len(retrieval_failures)} source(s). Rerun the same stage after an "
            "audited official-source fallback is available."
        )

    progress = apply_full_text_manual_adjudications(
        progress, manual_adjudications
    )
    results = sorted(progress.values(), key=lambda item: item["context_id"])
    if len(results) != len(contexts):
        raise ScreeningValidationError(f"{runtime.name} full-text screen is incomplete")
    packet = {
        "schema_version": SCREENING_PACKET_SCHEMA_VERSION,
        "created_at": utc_now(),
        "track": runtime.name,
        "model": runtime.full_text_model,
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "input_digest": input_digest,
        "source_second_model": second_packet.get("model"),
        "source_second_input_digest": second_packet.get("input_digest"),
        "source_manifest": source_manifest,
        "manual_adjudications_digest": digest_json(manual_adjudications),
        "contexts": len(results),
        "status_counts": dict(Counter(item["full_text_status"] for item in results)),
        "manual_full_text_adjudications": len(manual_adjudications),
        "usage": usage,
        "results": results,
    }
    seal_stage_packet(
        packet,
        stage="full_text",
        model=runtime.full_text_model,
        results=results,
        expected_context_ids=contexts,
    )
    save_json(output_path, packet)
    progress_path.unlink(missing_ok=True)
    _update_cost_report(output_dir, runtime)
    return packet


def _whole_food_subtype_review_reasons(item: dict[str, Any]) -> list[str]:
    """Return deterministic reasons that related-component evidence needs review."""
    exposure_key = str(item.get("exposure") or "").casefold()
    exposure_config = {
        "tomato": {
            "label": "Tomato",
            "component": "lycopene",
            "component_pattern": r"\blycopene\b|\blyc-o-mato\b",
            "food_pattern": r"\btomato(?:es)?\b",
        },
        "pepper (capsicum)": {
            "label": "Pepper (Capsicum)",
            "component": "capsaicin",
            "component_pattern": r"\bcapsaicin\b|\bcapsaicinoids?\b",
            "food_pattern": (
                r"\bcapsicum\b|\b(?:bell|sweet|chile|chili|chilli|hot|red|green|"
                r"cayenne|jalape(?:n|\u00f1)o) peppers?\b|\bpaprika\b|\bpimientos?\b|\bpimentos?\b"
            ),
        },
    }.get(exposure_key)
    if not exposure_config:
        return []

    extraction = item.get("extraction") or {}
    subtype = str(extraction.get("exposure_subtype") or "mixed_or_unclear")
    if subtype != "whole_food":
        return [f"model_classified_{subtype}"]

    evidence = extraction.get("evidence") or {}

    def excerpt(field: str) -> str:
        return one_line((evidence.get(field) or {}).get("excerpt"))

    comparison_text = " ".join(
        filter(None, [one_line(extraction.get("comparison_type")), excerpt("comparison")])
    ).casefold()
    measurement_text = excerpt("exposure_measurement").casefold()
    target_text = f"{comparison_text} {measurement_text}".strip()
    component_pattern = exposure_config["component_pattern"]
    food_pattern = exposure_config["food_pattern"]
    component_name = exposure_config["component"]
    whole_food_cue = bool(re.search(food_pattern, comparison_text))
    biomarker_pattern = (
        rf"\b(?:serum|plasma|blood|circulating|biospecimen)\b.{{0,80}}(?:{component_pattern})|"
        rf"(?:{component_pattern}).{{0,80}}\b(?:serum|plasma|blood|circulating|biospecimen)\b"
    )
    supplement_pattern = (
        rf"(?:{component_pattern}|{food_pattern}).{{0,50}}\b(?:supplement|capsule|tablet|dose|extract)\b|"
        rf"\b(?:supplement|capsule|tablet)\b.{{0,50}}(?:{component_pattern}|{food_pattern})"
    )
    dietary_component_pattern = (
        rf"\b(?:dietary|total)\b.{{0,30}}(?:{component_pattern})|"
        rf"(?:{component_pattern}).{{0,30}}\bintake\b"
    )

    reasons = []
    if extraction.get("exposure_measurement_type_original", extraction.get("exposure_measurement_type")) == "human_biospecimen":
        reasons.append("whole_food_conflicts_with_human_biospecimen_measurement")
    elif re.search(biomarker_pattern, comparison_text) or (
        re.search(biomarker_pattern, measurement_text) and not whole_food_cue
    ):
        reasons.append(f"whole_food_conflicts_with_{component_name}_biomarker_evidence")
    if re.search(supplement_pattern, target_text):
        reasons.append("whole_food_conflicts_with_supplement_evidence")
    if re.search(dietary_component_pattern, comparison_text) and not whole_food_cue:
        reasons.append(f"whole_food_conflicts_with_dietary_{component_name}_evidence")
    elif re.search(component_pattern, comparison_text) and not whole_food_cue:
        reasons.append(f"whole_food_conflicts_with_{component_name}_component_evidence")
    return reasons


def apply_whole_food_subtype_disposition(item: dict[str, Any]) -> dict[str, Any]:
    """Quarantine related components before whole-food pooling and reporting."""
    if item.get("final_status") != "INCLUDE_META":
        return item
    reasons = _whole_food_subtype_review_reasons(item)
    if not reasons:
        return item

    guarded = dict(item)
    guarded["screening_reason_before_subtype_guard"] = item.get("reason")
    guarded["subtype_review_reasons"] = reasons
    guarded["final_status"] = "ELIGIBLE_SUBTYPE_REVIEW"
    guarded["full_text_status"] = "ELIGIBLE_SUBTYPE_REVIEW"
    exposure_label = str(item.get("exposure") or "whole-food")
    subtype = str((item.get("extraction") or {}).get("exposure_subtype") or "mixed_or_unclear")
    if reasons == [f"model_classified_{subtype}"]:
        label = subtype.replace("_", "-")
        guarded["reason"] = one_sentence(
            f"The study is relevant {exposure_label} evidence, but its {label} exposure subtype is retained for separate review rather than pooled with the whole food"
        )
    else:
        guarded["reason"] = (
            f"The study is relevant {exposure_label} evidence, but its supporting text conflicts with the "
            "whole-food subtype and requires separate review before pooling."
        )
    return guarded


def _validate_packet_header(
    packet: dict[str, Any],
    *,
    stage: str,
    track: str,
    expected_model: str,
) -> None:
    """Reject stale, cross-provider, or model-substituted screening packets."""
    if not isinstance(packet, dict):
        raise ScreeningValidationError(f"{track} {stage} packet must be an object")
    if packet.get("schema_version") != SCREENING_PACKET_SCHEMA_VERSION:
        raise ScreeningValidationError(
            f"{track} {stage} packet has unsupported schema_version "
            f"{packet.get('schema_version')!r}"
        )
    if packet.get("track") != track:
        raise ScreeningValidationError(
            f"{track} {stage} packet has track {packet.get('track')!r}"
        )
    if packet.get("model") != expected_model:
        raise ScreeningValidationError(
            f"{track} {stage} packet uses model {packet.get('model')!r}; "
            f"expected {expected_model!r}"
        )
    if packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION:
        raise ScreeningValidationError(
            f"{track} {stage} packet uses protocol_version "
            f"{packet.get('protocol_version')!r}; expected {SCREENING_PROTOCOL_VERSION}"
        )
    digest = packet.get("input_digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ScreeningValidationError(f"{track} {stage} packet has an invalid input_digest")


def _packet_context_ids(
    packet: dict[str, Any],
    *,
    track: str,
    stage: str,
) -> list[str]:
    results = packet.get("results")
    if not isinstance(results, list):
        raise ScreeningValidationError(f"{track} {stage} results must be an array")
    identifiers: list[str] = []
    for result in results:
        if not isinstance(result, dict):
            raise ScreeningValidationError(
                f"{track} {stage} contains a non-object result"
            )
        cid = str(result.get("context_id") or "")
        if not cid:
            raise ScreeningValidationError(
                f"{track} {stage} contains a result without context_id"
            )
        identifiers.append(cid)
    if len(identifiers) != len(set(identifiers)):
        raise ScreeningValidationError(f"{track} {stage} contains duplicate context_id values")
    return identifiers


def _require_exact_context_ids(
    packet: dict[str, Any],
    expected: Iterable[str],
    *,
    track: str,
    stage: str,
) -> None:
    actual_ids = _packet_context_ids(packet, track=track, stage=stage)
    expected_ids = set(expected)
    actual_set = set(actual_ids)
    if actual_set != expected_ids:
        missing = sorted(expected_ids - actual_set)
        unexpected = sorted(actual_set - expected_ids)
        raise ScreeningValidationError(
            f"{track} {stage} context lineage mismatch; "
            f"missing={missing}, unexpected={unexpected}"
        )


def validate_full_text_packet_lineage(
    second_packet: dict[str, Any],
    full_text_packet: dict[str, Any],
    track: str,
    expected_model: str,
    *,
    output_dir: Path | None = None,
    sources: dict[str, dict[str, Any]] | None = None,
    progress: bool = False,
) -> dict[str, dict[str, Any]]:
    """Reopen source receipts and deterministically replay every reusable R3 row."""
    validate_packet_disease_scope(
        second_packet,
        stage=f"{track} second-screen",
    )
    expected_contexts = {
        str(item.get("context_id") or ""): item
        for item in second_packet.get("results", [])
        if full_text_gate(item)
    }
    if "" in expected_contexts:
        raise ScreeningValidationError(
            f"{track} second packet has a full-text candidate without context_id"
        )
    if full_text_packet.get("track") != track:
        raise ScreeningValidationError(f"{track} full-text packet has invalid track")
    if full_text_packet.get("protocol_version") != SCREENING_PROTOCOL_VERSION:
        raise ScreeningValidationError(f"{track} full-text protocol is stale")
    if full_text_packet.get("source_second_model") != second_packet.get("model"):
        raise ScreeningValidationError(
            f"{track} full-text packet is not linked to the current second-screen model"
        )
    if full_text_packet.get("source_second_input_digest") != second_packet.get(
        "input_digest"
    ):
        raise ScreeningValidationError(
            f"{track} full-text packet has stale second-input lineage"
        )

    active_sources: dict[str, dict[str, Any]] = dict(sources or {})
    if not active_sources:
        if expected_contexts and output_dir is None:
            raise ScreeningValidationError(
                "Full-text receipts must be reopened to validate an R3 packet"
            )
        active_sources[""] = {
            "status": "no_pmcid",
            "text": "",
            "source_type": "unavailable",
        }
        if output_dir is not None:
            for context in expected_contexts.values():
                pmcid = one_line(context.get("pmcid")).upper()
                pmid = one_line(context.get("pmid"))
                if pmcid in active_sources:
                    if active_sources[pmcid].get("pmid") != pmid:
                        raise ScreeningValidationError(
                            f"PMCID {pmcid} has inconsistent PMID lineage"
                        )
                    continue
                text_value, receipt = load_verified_pmc_source(
                    output_dir / "full_text", pmcid=pmcid, pmid=pmid
                )
                active_sources[pmcid] = {
                    "status": "full_text",
                    "text": text_value,
                    "error": "",
                    "source_type": "pmc",
                    "source_identifier": pmcid,
                    "pmid": pmid,
                    "context_id": "",
                    "provenance_url": (
                        f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                    ),
                    "authorized_access_basis": "",
                    "text_file": f"full_text/{pmcid}.txt",
                    "raw_xml_file": f"full_text/{pmcid}.xml",
                    "receipt_file": f"full_text/{pmcid}.receipt.json",
                    "receipt": receipt,
                }

    source_keys = {
        full_text_source_key(item, active_sources)
        for item in expected_contexts.values()
    }
    current_manifest = full_text_source_manifest(active_sources, source_keys)
    saved_manifest = full_text_packet.get("source_manifest")
    if not isinstance(saved_manifest, dict):
        raise ScreeningValidationError(
            f"{track} full-text packet lacks a source manifest"
        )
    if not progress and saved_manifest != current_manifest:
        raise ScreeningValidationError(
            f"{track} full-text source manifest is not the exact current receipt set"
        )
    if progress:
        # A source-unresolved checkpoint may be resumed after one of its failed
        # PMCs acquires a usable official source.  Completed-source receipts are
        # immutable and must still match exactly; only an unresolved manifest
        # row may evolve between retries.
        if set(saved_manifest) != set(current_manifest):
            raise ScreeningValidationError(
                f"{track} full-text progress source keys changed"
            )
        for source_key, saved_entry in saved_manifest.items():
            if (
                _complete_pmc_manifest_entry(saved_entry)
                and saved_entry != current_manifest[source_key]
            ):
                raise ScreeningValidationError(
                    f"{track} full-text completed source {source_key!r} changed"
                )
    for source_key, entry in saved_manifest.items():
        if _complete_pmc_manifest_entry(entry):
            continue
        if progress:
            continue
        raise ScreeningValidationError(
            f"{track} full-text source {source_key!r} is not a complete PMC receipt"
        )
    adjudications: dict[str, dict[str, Any]] = {}
    if output_dir is not None and expected_contexts:
        adjudications = load_full_text_manual_adjudications(
            output_dir, expected_contexts
        )
    expected_input = full_text_input_digest(
        second_packet, expected_model, saved_manifest, adjudications
    )
    if full_text_packet.get("input_digest") != expected_input:
        raise ScreeningValidationError(
            f"{track} full-text source lineage/input digest is stale"
        )
    if full_text_packet.get("manual_adjudications_digest") != digest_json(
        adjudications
    ):
        raise ScreeningValidationError(
            f"{track} manual adjudication digest is invalid"
        )
    results = validate_stage_packet_seal(
        full_text_packet,
        stage="full_text",
        model=expected_model,
        expected_context_ids=expected_contexts,
        progress=progress,
    )
    validate_packet_disease_scope(
        {"results": results}, stage=f"{track} full-text"
    )

    if progress:
        reviewed_source_keys = {
            full_text_source_key(
                expected_contexts[one_line(item.get("context_id"))], active_sources
            )
            for item in results
        }
        incomplete_reviewed = sorted(
            source_key
            for source_key in reviewed_source_keys
            if not _complete_pmc_manifest_entry(saved_manifest.get(source_key) or {})
        )
        if incomplete_reviewed:
            raise ScreeningValidationError(
                f"{track} full-text progress contains model results for unresolved "
                f"source(s): {incomplete_reviewed}"
            )

    reconstructed: dict[str, dict[str, Any]] = {}
    for saved in results:
        cid = one_line(saved.get("context_id"))
        context = expected_contexts[cid]
        source_key = full_text_source_key(context, active_sources)
        source = active_sources.get(source_key) or {}
        raw = saved.get("r3_model_result")
        if not isinstance(raw, dict):
            raise ScreeningValidationError(
                f"{track} full-text result {cid} lacks its raw R3 result"
            )
        _validate_raw_model_response_shape({"results": [raw]}, "full_text")
        rebuilt = validate_full_text(
            {"results": [raw]},
            {cid: context},
            source_text=str(source.get("text") or ""),
            source_identifier=source_key,
            source_url=one_line(source.get("provenance_url")) or None,
            allow_nonpoolable_fallback=bool(
                saved.get("full_text_validation_fallback")
            ),
        )[0]
        rebuilt.update(full_text_result_source_metadata(rebuilt, active_sources))
        rebuilt["full_text_characters_reviewed"] = len(
            str(source.get("text") or "")
        )
        if rebuilt.get("full_text_status") != "EXCLUDE":
            validate_smoking_status_lineage(
                rebuilt.get("extraction"), context.get("extraction")
            )
        reconstructed[cid] = rebuilt

    if progress:
        if any(item.get("manual_full_text_adjudication") for item in results):
            raise ScreeningValidationError(
                "Manual adjudication cannot appear in an R3 progress packet"
            )
    else:
        reconstructed = apply_full_text_manual_adjudications(
            reconstructed, adjudications
        )
    normalization_migrations: list[dict[str, Any]] = []
    for saved in results:
        cid = one_line(saved.get("context_id"))
        if saved != reconstructed[cid]:
            if progress and _raw_r3_has_inequality_bounded_p_value(saved):
                normalization_migrations.append(
                    {
                        "context_id": cid,
                        "raw_r3_model_result_digest": digest_json(
                            saved.get("r3_model_result")
                        ),
                        "prior_normalized_result_digest": digest_json(saved),
                        "reconstructed_result_digest": digest_json(
                            reconstructed[cid]
                        ),
                        "raw_r3_model_result_preserved": True,
                        "additional_model_call_required": False,
                    }
                )
                continue
            raise ScreeningValidationError(
                f"{track} full-text result {cid} is not deterministic R3 reconstruction"
            )
    if normalization_migrations and output_dir is not None:
        _record_full_text_normalization_migrations(
            output_dir,
            track,
            expected_model,
            normalization_migrations,
        )

    if not progress:
        if full_text_packet.get("contexts") != len(expected_contexts):
            raise ScreeningValidationError(
                f"{track} full-text context count is invalid"
            )
        expected_counts = dict(
            Counter(item.get("full_text_status") for item in results)
        )
        if full_text_packet.get("status_counts") != expected_counts:
            raise ScreeningValidationError(
                f"{track} full-text status counts are invalid"
            )
        if full_text_packet.get("manual_full_text_adjudications") != len(
            adjudications
        ):
            raise ScreeningValidationError(
                f"{track} full-text manual adjudication count is invalid"
            )
    return reconstructed
def validate_track_lineage(
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    second_packet: dict[str, Any],
    full_text_packet: dict[str, Any],
    track: str,
    expected_models: dict[str, str],
    *,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate candidate -> R1 -> R2 -> receipt-bound R3 exact lineage."""
    if set(expected_models) != {"first", "second", "full_text"} or not all(
        isinstance(value, str) and value for value in expected_models.values()
    ):
        raise ScreeningValidationError(
            f"{track} expected model configuration is incomplete"
        )
    runtime = TrackRuntime(
        track,
        None,
        expected_models["first"],
        expected_models["second"],
        expected_models["full_text"],
        "responses",
    )
    validate_first_stage_packet(candidates, first_packet, runtime)
    validate_second_stage_packet(candidates, first_packet, second_packet, runtime)
    validate_full_text_packet_lineage(
        second_packet,
        full_text_packet,
        track,
        expected_models["full_text"],
        output_dir=output_dir,
    )
    return {
        "protocol_version": SCREENING_PROTOCOL_VERSION,
        "semantic_contract_version": SEMANTIC_CONTRACT_VERSION,
        "screening_models": {
            "first": first_packet["model"],
            "second": second_packet["model"],
            "full_text": full_text_packet["model"],
        },
        "screening_input_digests": {
            "first": first_packet["input_digest"],
            "second": second_packet["input_digest"],
            "full_text": full_text_packet["input_digest"],
        },
        "screening_packet_digests": {
            "first": first_packet["packet_digest"],
            "second": second_packet["packet_digest"],
            "full_text": full_text_packet["packet_digest"],
        },
    }
def finalize_track(
    candidates: dict[str, Any],
    first_packet: dict[str, Any],
    second_packet: dict[str, Any],
    full_text_packet: dict[str, Any],
    track: str,
) -> dict[str, Any]:
    expected = expected_contexts(candidates)
    validate_packet_disease_scope(first_packet, stage=f"{track} first-screen")
    validate_packet_disease_scope(second_packet, stage=f"{track} second-screen")
    validate_packet_disease_scope(full_text_packet, stage=f"{track} full-text")
    first = {item["context_id"]: item for item in first_packet.get("results", [])}
    second = {item["context_id"]: item for item in second_packet.get("results", [])}
    full_text = {item["context_id"]: item for item in full_text_packet.get("results", [])}
    articles = _article_lookup(candidates)
    results = []
    for cid, base in expected.items():
        first_item = first.get(cid)
        if not first_item:
            raise ScreeningValidationError(f"{track} finalization lacks first-screen context {cid}")
        if first_item["decision"] == "FAIL":
            final = {
                **{
                    key: value
                    for key, value in base.items()
                    if key != "protocol_exclusion" and not key.startswith("_")
                },
                "final_status": "EXCLUDE",
                "full_text_status": "EXCLUDE",
                "screen_layer": "first",
                "exclusion_code": "S1-NOT-DIRECT",
                "reason": one_sentence(first_item["reason"]),
                "extraction": None,
                "jbi": None,
            }
        else:
            second_item = second.get(cid)
            if not second_item:
                raise ScreeningValidationError(f"{track} finalization lacks second-screen context {cid}")
            if second_item["eligibility"] == "EXCLUDE":
                final = {
                    **second_item,
                    "final_status": "EXCLUDE",
                    "full_text_status": "EXCLUDE",
                    "screen_layer": "second",
                }
            elif cid in full_text:
                final = {**full_text[cid], "screen_layer": "full_text"}
                if isinstance(final.get("extraction"), dict):
                    final["extraction"] = copy.deepcopy(final["extraction"])
                    if not all(
                        validate_wald_derivation_binding(record)
                        for record in extraction_records(final["extraction"])
                    ):
                        raise ScreeningValidationError(
                            f"{track} finalization found stale R3 Wald lineage for {cid}"
                        )
                    final["missing_key_fields"] = missing_key_fields(
                        final["extraction"]
                    )
                    if final.get("final_status") != "EXCLUDE":
                        pooling_blocked = bool(final.get("full_text_pooling_block"))
                        poolable = not pooling_blocked and is_poolable(
                            final["extraction"], final.get("jbi")
                        )
                        final_status = (
                            "INCLUDE_META" if poolable else "ELIGIBLE_NOT_POOLABLE"
                        )
                        if final_status != final.get("final_status"):
                            final["reason"] = (
                                "The effect and uncertainty support pooling, "
                                "and the JBI grade is Moderate or Good."
                                if poolable
                                else final.get("reason")
                            )
                        final["final_status"] = final_status
                        final["full_text_status"] = final_status
            else:
                final_extraction = (
                    copy.deepcopy(second_item["extraction"])
                    if isinstance(second_item.get("extraction"), dict)
                    else second_item.get("extraction")
                )
                if isinstance(final_extraction, dict) and not all(
                    validate_wald_derivation_binding(record)
                    for record in extraction_records(final_extraction)
                ):
                    raise ScreeningValidationError(
                        f"{track} finalization found stale R2 Wald lineage for {cid}"
                    )
                poolable = is_poolable(final_extraction, second_item.get("jbi"))
                final_status = "INCLUDE_META" if poolable else "ELIGIBLE_NOT_POOLABLE"
                reason = (
                    "The title, abstract, and MeSH extraction contains complete Moderate-or-Good evidence for pooling."
                    if poolable
                    else "The study is relevant, but required evidence remains incomplete or its JBI grade is Fair."
                )
                final = {
                    **second_item,
                    "final_status": final_status,
                    "full_text_status": final_status,
                    "screen_layer": "second",
                    "reason": reason,
                    "missing_key_fields": missing_key_fields(final_extraction),
                    "extraction": final_extraction,
                }
        protocol_block = protocol_exclusion(articles.get(str(base.get("pmid") or ""), base))
        if protocol_block:
            code, reason = protocol_block
            final.update(
                {
                    "final_status": "EXCLUDE",
                    "full_text_status": "EXCLUDE",
                    "screen_layer": "deterministic_protocol",
                    "exclusion_code": code,
                    "reason": reason,
                    "extraction": None,
                    "jbi": None,
                }
            )
        if final.get("final_status") != "EXCLUDE":
            validate_smoking_status_lineage(
                final.get("extraction"),
                (second.get(cid) or {}).get("extraction"),
            )
        final = apply_whole_food_subtype_disposition(final)
        final = dietary_policy.apply_record(final)
        final["track"] = track
        results.append(final)
    results.sort(key=lambda item: item["context_id"])
    moderate_good_missing = [
        item
        for item in results
        if item.get("final_status") == "ELIGIBLE_NOT_POOLABLE"
        and (item.get("jbi") or {}).get("grade") in {"Moderate", "Good"}
        and missing_key_fields(item.get("extraction"))
    ]
    missing_field_contexts = Counter(
        field
        for item in moderate_good_missing
        for field in missing_key_fields(item.get("extraction"))
    )
    missing_field_pmids = {
        field: sorted(
            {
                str(item.get("pmid"))
                for item in moderate_good_missing
                if field in missing_key_fields(item.get("extraction"))
            }
        )
        for field in KEY_EVIDENCE_FIELDS
    }
    return {
        "schema_version": 2,
        "created_at": utc_now(),
        "track": track,
        "publication_date_start": candidates.get("publication_date_start"),
        "publication_date_end": candidates.get("publication_date_end"),
        "counts": dict(Counter(item["final_status"] for item in results)),
        "wald_confidence_intervals_computed": sum(
            (item.get("extraction") or {}).get("ci_method")
            == WALD_CONFIDENCE_INTERVAL_METHOD
            for item in results
            if item.get("final_status") != "EXCLUDE"
        ),
        "wald_confidence_interval_method": WALD_CONFIDENCE_INTERVAL_METHOD,
        "wald_p_values_computed": sum(
            (item.get("extraction") or {}).get("p_value_method")
            == WALD_P_VALUE_METHOD
            for item in results
            if item.get("final_status") != "EXCLUDE"
        ),
        "wald_p_value_method": WALD_P_VALUE_METHOD,
        "moderate_good_missing_key_evidence": {
            "contexts": len(moderate_good_missing),
            "unique_pmids": len(
                {str(item.get("pmid")) for item in moderate_good_missing}
            ),
            "by_field_contexts": {
                field: missing_field_contexts.get(field, 0)
                for field in KEY_EVIDENCE_FIELDS
            },
            "by_field_unique_pmids": {
                field: len(missing_field_pmids[field])
                for field in KEY_EVIDENCE_FIELDS
            },
        },
        "results": results,
    }


def _pmc_artifact_paths(
    full_text_dir: Path, pmcid: str
) -> tuple[Path, Path, Path]:
    normalized = one_line(pmcid).upper()
    return (
        full_text_dir / f"{normalized}.xml",
        full_text_dir / f"{normalized}.txt",
        full_text_dir / f"{normalized}.receipt.json",
    )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def persist_verified_pmc_source(
    full_text_dir: Path,
    *,
    pmcid: str,
    pmid: str,
    xml_bytes: bytes,
) -> tuple[str, dict[str, Any]]:
    """Atomically persist and reopen one verified raw-JATS source trio."""
    text, receipt = validate_and_extract_jats(
        xml_bytes,
        expected_pmcid=pmcid,
        expected_pmid=pmid,
        minimum_characters=PMC_MINIMUM_BODY_CHARACTERS,
    )
    xml_path, text_path, receipt_path = _pmc_artifact_paths(full_text_dir, pmcid)
    paths = (xml_path, text_path, receipt_path)
    snapshots = {
        path: path.read_bytes() if path.exists() else None for path in paths
    }
    parents = {path.parent: path.parent.exists() for path in paths}
    receipt_bytes = (
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    try:
        _atomic_write_bytes(xml_path, xml_bytes)
        _atomic_write_bytes(text_path, (text + "\n").encode("utf-8"))
        # The receipt is the commit marker and is therefore published last.
        _atomic_write_bytes(receipt_path, receipt_bytes)
        reopened_text, reopened_receipt = load_verified_pmc_source(
            full_text_dir,
            pmcid=pmcid,
            pmid=pmid,
        )
        if reopened_text != text or reopened_receipt != receipt:
            raise ScreeningValidationError(
                f"Verified PMC source {pmcid} changed during atomic publication"
            )
    except BaseException:
        for path, original in snapshots.items():
            if original is None:
                path.unlink(missing_ok=True)
            else:
                _atomic_write_bytes(path, original)
        for parent, existed in sorted(
            parents.items(), key=lambda item: len(item[0].parts), reverse=True
        ):
            if not existed:
                try:
                    parent.rmdir()
                except OSError:
                    pass
        raise
    return reopened_text, reopened_receipt


def load_verified_pmc_source(
    full_text_dir: Path,
    *,
    pmcid: str,
    pmid: str,
) -> tuple[str, dict[str, Any]]:
    """Reopen and exactly revalidate all three durable PMC source artifacts."""
    xml_path, text_path, receipt_path = _pmc_artifact_paths(full_text_dir, pmcid)
    present = [path.exists() for path in (xml_path, text_path, receipt_path)]
    if not all(present):
        if any(present):
            raise ScreeningValidationError(
                f"Torn PMC source artifacts for {pmcid}; force a verified refetch"
            )
        raise FileNotFoundError(pmcid)
    try:
        xml_bytes = xml_path.read_bytes()
        text_bytes = text_path.read_bytes()
        receipt = load_json(receipt_path, None)
        text, validated = validate_pmc_receipt(
            xml_bytes,
            text_bytes,
            receipt,
            expected_pmcid=pmcid,
            expected_pmid=pmid,
            minimum_characters=PMC_MINIMUM_BODY_CHARACTERS,
        )
    except (OSError, ValueError) as exc:
        raise ScreeningValidationError(
            f"Invalid PMC source artifacts for {pmcid}: {exc}"
        ) from exc
    return text, validated



def prepare_full_text_sources(
    output_dir: Path,
    second_packets: Iterable[dict[str, Any]],
    fetcher: Callable[[str], bytes],
    parser: Callable[[bytes], str],
    force: bool = False,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Prepare only identity-bound, complete JATS main-article sources."""
    del parser  # Text-only parsers cannot establish a complete-article receipt.
    context_rows = [
        item
        for packet in second_packets
        for item in packet.get("results", [])
        if item.get("eligibility") == "INCLUDE"
        and item.get("needs_full_text")
    ]
    contexts: dict[str, dict[str, Any]] = {}
    requirements: dict[str, str] = {}
    for item in context_rows:
        cid = one_line(item.get("context_id"))
        if not cid:
            raise ScreeningValidationError(
                "A full-text candidate is missing its context_id"
            )
        previous = contexts.get(cid)
        if previous and (
            one_line(previous.get("pmid")) != one_line(item.get("pmid"))
            or one_line(previous.get("pmcid")) != one_line(item.get("pmcid"))
        ):
            raise ScreeningValidationError(
                f"Full-text context {cid} has inconsistent article identifiers"
            )
        contexts[cid] = item
        pmcid = one_line(item.get("pmcid")).upper()
        pmid = one_line(item.get("pmid"))
        if pmcid:
            prior_pmid = requirements.get(pmcid)
            if prior_pmid is not None and prior_pmid != pmid:
                raise ScreeningValidationError(
                    f"PMCID {pmcid} is ambiguously bound to PMIDs "
                    f"{prior_pmid} and {pmid}"
                )
            requirements[pmcid] = pmid

    sources: dict[str, dict[str, Any]] = {
        "": {
            "status": "no_pmcid",
            "text": "",
            "error": "",
            "source_type": "unavailable",
            "source_identifier": "",
            "pmid": "",
            "context_id": "",
            "provenance_url": "",
            "authorized_access_basis": "",
            "text_file": "",
            "raw_xml_file": "",
            "receipt_file": "",
            "receipt": {},
        }
    }
    manual_sources = load_full_text_manual_sources(output_dir, contexts)
    sources.update(manual_sources)
    full_text_dir = output_dir / "full_text"
    full_text_dir.mkdir(parents=True, exist_ok=True)
    requests = 0

    for pmcid, pmid in sorted(requirements.items()):
        try:
            if not force:
                try:
                    text_value, receipt = load_verified_pmc_source(
                        full_text_dir, pmcid=pmcid, pmid=pmid
                    )
                except FileNotFoundError:
                    text_value = ""
                    receipt = {}
                except ScreeningValidationError as exc:
                    sources[pmcid] = {
                        "status": "receipt_invalid",
                        "text": "",
                        "error": one_line(exc)[:500],
                        "source_type": "pmc",
                        "source_identifier": pmcid,
                        "pmid": pmid,
                        "context_id": "",
                        "provenance_url": (
                            f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                        ),
                        "authorized_access_basis": "",
                        "text_file": f"full_text/{pmcid}.txt",
                        "raw_xml_file": f"full_text/{pmcid}.xml",
                        "receipt_file": f"full_text/{pmcid}.receipt.json",
                        "receipt": {},
                    }
                    continue
            else:
                text_value = ""
                receipt = {}
            if not receipt:
                requests += 1
                raw_xml = fetcher(pmcid)
                if not isinstance(raw_xml, (bytes, bytearray)):
                    raise ScreeningValidationError(
                        "PMC EFetch must return raw XML bytes"
                    )
                text_value, receipt = persist_verified_pmc_source(
                    full_text_dir,
                    pmcid=pmcid,
                    pmid=pmid,
                    xml_bytes=bytes(raw_xml),
                )
            sources[pmcid] = {
                "status": "full_text",
                "text": text_value,
                "error": "",
                "source_type": "pmc",
                "source_identifier": pmcid,
                "pmid": pmid,
                "context_id": "",
                "provenance_url": (
                    f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                ),
                "authorized_access_basis": "",
                "text_file": f"full_text/{pmcid}.txt",
                "raw_xml_file": f"full_text/{pmcid}.xml",
                "receipt_file": f"full_text/{pmcid}.receipt.json",
                "receipt": receipt,
            }
        except Exception as exc:
            sources[pmcid] = {
                "status": "fetch_failed",
                "text": "",
                "error": f"{type(exc).__name__}: {one_line(exc)}"[:500],
                "source_type": "pmc",
                "source_identifier": pmcid,
                "pmid": pmid,
                "context_id": "",
                "provenance_url": (
                    f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
                ),
                "authorized_access_basis": "",
                "text_file": f"full_text/{pmcid}.txt",
                "raw_xml_file": f"full_text/{pmcid}.xml",
                "receipt_file": f"full_text/{pmcid}.receipt.json",
                "receipt": {},
            }
        print(
            f"PMC source {pmcid}: {sources[pmcid]['status']} "
            f"({len(sources[pmcid]['text']):,} characters)",
            flush=True,
        )

    save_json(
        output_dir / "pmc_source_status.json",
        {
            "schema_version": 2,
            "created_at": utc_now(),
            "ncbi_requests": requests,
            "authorized_local_sources": len(manual_sources),
            "sources": {
                key: {
                    field: value
                    for field, value in source.items()
                    if field != "text"
                }
                for key, source in sources.items()
                if key
            },
        },
    )
    return sources, requests
def _comparison_view(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    extraction = item.get("extraction") or {}
    jbi = item.get("jbi") or {}
    view = {
        "final_status": item.get("final_status"),
        "full_text_status": item.get("full_text_status"),
        "screen_layer": item.get("screen_layer"),
        "pmc_source_status": item.get("pmc_source_status"),
        "missing_key_fields": item.get("missing_key_fields") or [],
        "subtype_review_reasons": item.get("subtype_review_reasons") or [],
        "exclusion_code": item.get("exclusion_code"),
        "reason": item.get("reason"),
        "jbi_grade": jbi.get("grade"),
        "jbi_score_percent": jbi.get("score_percent"),
        "jbi_checklist_type": jbi.get("checklist_type"),
        "jbi_answers": jbi.get("answers") or {},
        "extraction_evidence": extraction.get("evidence") or {},
        "ethnicity": extraction.get("ethnicity"),
        "ethnicity_basis": extraction.get("ethnicity_basis"),
    }
    view.update({field: extraction.get(field) for field in EXTRACTION_FIELDS})
    return view


def compare_tracks(
    chatgpt_packet: dict[str, Any],
    deepseek_packet: dict[str, Any],
) -> dict[str, Any]:
    chatgpt = {item["context_id"]: item for item in chatgpt_packet.get("results", [])}
    deepseek = {item["context_id"]: item for item in deepseek_packet.get("results", [])}
    records = []
    for cid in sorted(set(chatgpt) | set(deepseek)):
        gpt_view = _comparison_view(chatgpt.get(cid))
        deepseek_view = _comparison_view(deepseek.get(cid))
        fields = sorted(
            key
            for key in set(gpt_view or {}) | set(deepseek_view or {})
            if (gpt_view or {}).get(key) != (deepseek_view or {}).get(key)
        )
        if not fields:
            continue
        source = chatgpt.get(cid) or deepseek.get(cid) or {}
        records.append(
            {
                "context_id": cid,
                "pmid": source.get("pmid") or cid.split("|", 1)[0],
                "exposure": source.get("exposure"),
                "cancer": source.get("cancer"),
                "different_fields": fields,
                "chatgpt": gpt_view,
                "deepseek": deepseek_view,
                "canonical_resolution": "chatgpt",
            }
        )
    return {
        "schema_version": 1,
        "created_at": utc_now(),
        "canonical_track": "chatgpt",
        "compared_contexts": len(set(chatgpt) | set(deepseek)),
        "track_final_status_counts": {
            "chatgpt": dict(
                Counter(item.get("final_status") or "MISSING" for item in chatgpt.values())
            ),
            "deepseek": dict(
                Counter(item.get("final_status") or "MISSING" for item in deepseek.values())
            ),
        },
        "discrepancy_count": len(records),
        "records": records,
    }


def pending_validation_comparison(chatgpt_packet: dict[str, Any]) -> dict[str, Any]:
    """Record that comparison is deferred, rather than calling absence agreement."""
    chatgpt = {
        item["context_id"]: item for item in chatgpt_packet.get("results", [])
    }
    return {
        "schema_version": 1,
        "created_at": utc_now(),
        "canonical_track": "chatgpt",
        "validation_track": "deepseek",
        "validation_status": DEEPSEEK_VALIDATION_STATUS,
        "validation_reason": DEEPSEEK_VALIDATION_REASON,
        "compared_contexts": 0,
        "pending_contexts": len(chatgpt),
        "track_final_status_counts": {
            "chatgpt": dict(
                Counter(
                    item.get("final_status") or "MISSING"
                    for item in chatgpt.values()
                )
            ),
            "deepseek": {},
        },
        "discrepancy_count": 0,
        "records": [],
    }


def write_discrepancies(
    output_dir: Path,
    report_dir: Path,
    chatgpt_packet: dict[str, Any],
    deepseek_packet: dict[str, Any] | None,
) -> dict[str, Any]:
    packet = (
        compare_tracks(chatgpt_packet, deepseek_packet)
        if deepseek_packet is not None
        else pending_validation_comparison(chatgpt_packet)
    )
    save_json(output_dir / "discrepancies.json", packet)
    report_dir.mkdir(parents=True, exist_ok=True)
    if deepseek_packet is None:
        lines = [
            "MetaBreath DeepSeek validation status",
            "===================================",
            "Canonical web/cache result: ChatGPT",
            f"Validation status: {packet['validation_status']}",
            f"Pending ChatGPT contexts: {packet['pending_contexts']}",
            f"Reason: {packet['validation_reason']}",
            "No ChatGPT–DeepSeek comparison was performed and no agreement is implied.",
        ]
        (report_dir / "modelDiscrepancies.txt").write_text(
            "\n".join(lines).rstrip() + "\n", encoding="utf-8"
        )
        return packet

    lines = [
        "MetaBreath ChatGPT–DeepSeek screening discrepancies",
        "=================================================",
        f"Compared contexts: {packet['compared_contexts']}",
        f"Contexts with discrepancies: {packet['discrepancy_count']}",
        "ChatGPT final-status counts: "
        + json.dumps(packet["track_final_status_counts"]["chatgpt"], sort_keys=True),
        "DeepSeek final-status counts: "
        + json.dumps(packet["track_final_status_counts"]["deepseek"], sort_keys=True),
        "Canonical web/cache result: ChatGPT",
        "",
    ]
    if not packet["records"]:
        lines.append("No discrepancies were detected.")
    for record in packet["records"]:
        lines.extend(
            [
                f"PMID {record['pmid']} | {record['exposure']} | {record['cancer']}",
                f"Different fields: {', '.join(record['different_fields'])}",
                "ChatGPT: " + json.dumps(record["chatgpt"], ensure_ascii=False, sort_keys=True),
                "DeepSeek: " + json.dumps(record["deepseek"], ensure_ascii=False, sort_keys=True),
                "Resolution: ChatGPT is canonical for the web platform and saved caches.",
                "",
            ]
        )
    (report_dir / "modelDiscrepancies.txt").write_text(
        "\n".join(lines).rstrip() + "\n", encoding="utf-8"
    )
    return packet


def write_canonical_exclusions(output_dir: Path, final_packet: dict[str, Any]) -> dict[str, Any]:
    records = [
        {
            "context_id": item["context_id"],
            "pmid": str(item.get("pmid") or item["context_id"].split("|", 1)[0]),
            "pmcid": item.get("pmcid") or "",
            "exposure": item.get("exposure"),
            "cancer": item.get("cancer"),
            "published_date": item.get("published_date") or "Unknown",
            "screen_layer": item.get("screen_layer"),
            "exclusion_code": item.get("exclusion_code"),
            "reason": one_sentence(item.get("reason")),
        }
        for item in final_packet.get("results", [])
        if item.get("final_status") == "EXCLUDE"
    ]
    packet = {
        "schema_version": 2,
        "created_at": utc_now(),
        "canonical_track": "chatgpt",
        "count": len(records),
        "records": records,
    }
    save_json(output_dir / "exclusions.json", packet)
    return packet


SECOND_INSTRUCTIONS += relaxed_policy.POLICY_INSTRUCTIONS
FULL_TEXT_INSTRUCTIONS += relaxed_policy.POLICY_INSTRUCTIONS


# Deterministic saved-result classification also applies to future model workflows.
SECOND_INSTRUCTIONS += "\n" + dietary_policy.PROMPT
FULL_TEXT_INSTRUCTIONS += "\n" + dietary_policy.PROMPT
