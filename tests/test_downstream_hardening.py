import copy
import json
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import dual_screening as screening
from scripts import monthly_evidence_update as monthly
from scripts import screening_contract as contract
from tests.test_dual_screening import (
    FakeResponses,
    candidate,
    complete_pmc_jats,
    evidence_entry,
    extraction,
    full_text_extraction,
    jbi_answers,
    sealed_first_packet,
    verified_pmc_sources,
)


def chatgpt_runtime(payloads):
    api = FakeResponses(payloads)
    runtime = screening.TrackRuntime(
        "chatgpt",
        SimpleNamespace(responses=api),
        screening.CHATGPT_FIRST_MODEL,
        screening.CHATGPT_SECOND_MODEL,
        screening.CHATGPT_FULL_TEXT_MODEL,
        "responses",
    )
    return runtime, api


def run_pipeline(
    output: Path,
    report: Path,
    *,
    exposure: str = "Tomato",
    first_decision: str = "PASS",
    gated: bool = False,
    r2_smoking: str = "NA",
    manual_exclusion: bool = False,
    candidate_updates: dict | None = None,
):
    candidates = candidate()
    if candidate_updates:
        candidates.update(copy.deepcopy(candidate_updates))
    context = candidates["articles"][0]["candidate_contexts"][0]
    context["exposure"] = exposure
    candidates["articles"][0]["title"] = f"{exposure} and respiratory cancer"
    if gated:
        candidates["articles"][0]["pmcid"] = "PMC123"
    monthly.save_json(output / "candidates.json", candidates)
    context_id = f"123|{exposure}|Lung and bronchus cancer"

    first = {
        "results": [
            {
                "context_id": context_id,
                "decision": first_decision,
                "reason": (
                    "The article may directly evaluate the requested context."
                    if first_decision == "PASS"
                    else "The article does not directly evaluate the requested context."
                ),
            }
        ]
    }
    payloads = [first]
    if first_decision == "PASS":
        r2 = extraction()
        r2["smoking_status"] = r2_smoking
        payloads.append(
            {
                "results": [
                    {
                        "context_id": context_id,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The cohort directly estimates incident respiratory cancer.",
                        "extraction": r2,
                        "jbi": jbi_answers(yes=5 if gated else 6),
                    }
                ]
            }
        )
    runtime, api = chatgpt_runtime(payloads)
    runtimes = {"chatgpt": runtime}
    monthly.first_screen(output, runtimes=runtimes)
    monthly.second_screen(output, runtimes=runtimes)

    if gated:
        verified_pmc_sources(output)
        second = monthly.load_json(output / "chatgpt_second_screen.json", {})
        r2_saved = second["results"][0]["extraction"]
        r3 = full_text_extraction()
        r3["smoking_status"] = "current smoker"
        api.payloads.append(
            {
                "results": [
                    {
                        "context_id": context_id,
                        "status": "INCLUDE",
                        "reaffirms_r2_estimate": True,
                        "r2_estimate_identity_digest": contract.estimate_identity_digest(
                            r2_saved
                        ),
                        "exclusion_code": None,
                        "reason": "The complete article confirms the target estimate.",
                        "extraction": r3,
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            }
        )
        if manual_exclusion:
            monthly.save_json(
                output / screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME,
                {
                    "schema_version": 1,
                    "recorded_at": "2026-08-30T12:00:00+08:00",
                    "adjudications": [
                        {
                            "context_id": context_id,
                            "full_text_status": "EXCLUDE",
                            "exclusion_code": "S2-NO-TARGET-ESTIMATE",
                            "reason": "The complete article has no separable target estimate.",
                        }
                    ],
                },
            )
    monthly.full_text_review(
        output,
        runtimes=runtimes,
        fetcher=lambda _pmcid: (_ for _ in ()).throw(
            AssertionError("verified PMC receipt must be reused")
        ),
        parser=lambda raw: raw.decode(),
    )
    final = monthly.finalize_evidence(output, report)
    return candidates, final, api


class StageSealContractTests(unittest.TestCase):
    def test_raw_model_response_shape_rejects_extra_or_omitted_nested_fields(self):
        first = {
            "results": [
                {
                    "context_id": "123|Tomato|Lung and bronchus cancer",
                    "decision": "PASS",
                    "reason": "Potentially relevant.",
                    "unexpected": "not part of the model contract",
                }
            ]
        }
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "unexpected fields"
        ):
            screening._validate_raw_model_response_shape(first, "first")
        raw_extraction = extraction()
        raw_extraction["evidence"].pop("smoking_status")
        second = {
            "results": [
                {
                    "context_id": "123|Tomato|Lung and bronchus cancer",
                    "eligibility": "INCLUDE",
                    "exclusion_code": None,
                    "reason": "Eligible.",
                    "extraction": {**raw_extraction, "additional_records": []},
                    "jbi": jbi_answers(),
                }
            ]
        }
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "evidence.*unexpected fields"
        ):
            screening._validate_raw_model_response_shape(second, "second")

    def test_r1_recomputed_seals_cannot_hide_invalid_semantics_or_usage(self):
        candidates = candidate()
        runtime, _api = chatgpt_runtime([])
        valid = sealed_first_packet(candidates)
        screening.validate_first_stage_packet(candidates, valid, runtime)
        context_id = valid["results"][0]["context_id"]

        semantically_invalid = copy.deepcopy(valid)
        semantically_invalid["results"][0]["decision"] = "MAYBE"
        screening.seal_stage_packet(
            semantically_invalid,
            stage="first",
            model=runtime.first_model,
            results=semantically_invalid["results"],
            expected_context_ids=[context_id],
        )
        with self.assertRaisesRegex(screening.ScreeningValidationError, "decision"):
            screening.validate_first_stage_packet(
                candidates, semantically_invalid, runtime
            )

        torn_usage = copy.deepcopy(valid)
        torn_usage["usage"]["calls"] = 1
        torn_usage["usage_digest"] = contract.digest_json(torn_usage["usage"])
        torn_usage["packet_digest"] = contract.digest_json(
            {
                key: value
                for key, value in torn_usage.items()
                if key != "packet_digest"
            }
        )
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "call count"
        ):
            screening.validate_first_stage_packet(candidates, torn_usage, runtime)

    def test_model_responses_and_progress_require_exact_context_sets(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            contract.exact_model_results(
                {"results": [{"context_id": "a"}, {"context_id": "a"}]},
                {"a"},
            )
        with self.assertRaisesRegex(ValueError, "unexpected"):
            contract.exact_model_results(
                {"results": [{"context_id": "a"}, {"context_id": "b"}]},
                {"a"},
            )
        with self.assertRaisesRegex(ValueError, "omitted"):
            contract.exact_model_results({"results": []}, {"a"})

        candidates = candidate()
        runtime, _api = chatgpt_runtime([])
        completed = sealed_first_packet(candidates)
        result = completed["results"][0]
        progress = {
            key: copy.deepcopy(value)
            for key, value in completed.items()
            if key
            not in {
                "results",
                "packet_digest",
                "result_units",
                "results_digest",
                "completed_context_ids_digest",
                "expected_context_ids_digest",
                "usage_digest",
                "semantic_contract_version",
                "prompt_contract_digest",
                "schema_version",
            }
        }
        progress["results_by_context"] = {result["context_id"]: result}
        screening.seal_stage_packet(
            progress,
            stage="first",
            model=runtime.first_model,
            results=[result],
            expected_context_ids=[result["context_id"]],
            progress=True,
        )
        screening.validate_first_stage_packet(
            candidates, progress, runtime, progress=True
        )
        progress["results_by_context"] = {"forged": result}
        progress["packet_digest"] = contract.digest_json(
            {
                key: value
                for key, value in progress.items()
                if key != "packet_digest"
            }
        )
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "key/context binding"
        ):
            screening.validate_first_stage_packet(
                candidates, progress, runtime, progress=True
            )

    def test_resealed_p_relation_cannot_change_post_sol_wald_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            reports = Path(temporary) / "reports"
            candidates, _final, _api = run_pipeline(output, reports)
            first = monthly.load_json(output / "chatgpt_first_screen.json", {})
            second = monthly.load_json(output / "chatgpt_second_screen.json", {})
            result = second["results"][0]
            result["extraction"]["p_value_relation"] = "<"
            result["extraction"]["estimate_bundle_digest"] = (
                contract.estimate_bundle_digest(result["extraction"])
            )
            screening.seal_stage_packet(
                second,
                stage="second",
                model=screening.CHATGPT_SECOND_MODEL,
                results=second["results"],
                expected_context_ids=[result["context_id"]],
            )
            runtime, _ = chatgpt_runtime([])
            with self.assertRaisesRegex(
                screening.ScreeningValidationError,
                "p_value_relation.*source evidence",
            ):
                screening.validate_second_stage_packet(
                    candidates, first, second, runtime
                )


class CompletePmcContractTests(unittest.TestCase):
    def test_receipt_binds_raw_xml_identity_main_body_text_and_nested_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            xml = complete_pmc_jats()
            text, receipt = screening.persist_verified_pmc_source(
                root, pmcid="PMC123", pmid="123", xml_bytes=xml
            )
            self.assertIn("Main article methods", text)
            self.assertNotIn("NESTED RESPONSE", text)
            loaded_text, loaded_receipt = screening.load_verified_pmc_source(
                root, pmcid="PMC123", pmid="123"
            )
            self.assertEqual(loaded_text, text)
            self.assertEqual(loaded_receipt, receipt)
            (root / "PMC123.txt").write_text(text + "\nforged\n", encoding="utf-8")
            with self.assertRaisesRegex(
                screening.ScreeningValidationError, "Invalid PMC source artifacts"
            ):
                screening.load_verified_pmc_source(
                    root, pmcid="PMC123", pmid="123"
                )

    def test_wrong_identity_and_nested_only_body_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "found 0"):
            contract.validate_and_extract_jats(
                complete_pmc_jats(pmid="999"),
                expected_pmcid="PMC123",
                expected_pmid="123",
            )
        nested = "NESTED ONLY. " * 600
        xml = (
            '<pmc-articleset><article><front><article-meta>'
            '<article-id pub-id-type="pmcid">PMC123</article-id>'
            '<article-id pub-id-type="pmid">123</article-id>'
            '</article-meta></front><body><sec><p>Tiny body.'
            f'<sub-article><body><p>{nested}</p></body></sub-article>'
            '</p></sec></body></article></pmc-articleset>'
        ).encode()
        with self.assertRaisesRegex(ValueError, "direct main-article body"):
            contract.validate_and_extract_jats(
                xml, expected_pmcid="PMC123", expected_pmid="123"
            )

    def test_source_trio_publication_rolls_back_as_one_atomic_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original_xml = complete_pmc_jats()
            screening.persist_verified_pmc_source(
                root, pmcid="PMC123", pmid="123", xml_bytes=original_xml
            )
            paths = screening._pmc_artifact_paths(root, "PMC123")
            originals = {path: path.read_bytes() for path in paths}
            replacement = original_xml.replace(b"Main article", b"Main revised")
            real_write = screening._atomic_write_bytes
            calls = {"count": 0}

            def fail_mid_commit(path, data):
                calls["count"] += 1
                if calls["count"] == 2:
                    raise OSError("injected PMC text write failure")
                return real_write(path, data)

            with patch.object(
                screening, "_atomic_write_bytes", side_effect=fail_mid_commit
            ), self.assertRaisesRegex(OSError, "injected PMC"):
                screening.persist_verified_pmc_source(
                    root,
                    pmcid="PMC123",
                    pmid="123",
                    xml_bytes=replacement,
                )
            self.assertEqual(
                {path: path.read_bytes() for path in paths}, originals
            )

    def test_full_text_orchestrator_validates_r2_before_any_fetch(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            candidates = candidate()
            candidates["articles"][0]["pmcid"] = "PMC123"
            monthly.save_json(output / "candidates.json", candidates)
            first = sealed_first_packet(candidates)
            monthly.save_json(output / "chatgpt_first_screen.json", first)
            runtime, _api = chatgpt_runtime([])
            invalid_second = {
                "schema_version": screening.SCREENING_PACKET_SCHEMA_VERSION,
                "track": "chatgpt",
                "model": screening.CHATGPT_SECOND_MODEL,
                "protocol_version": screening.SCREENING_PROTOCOL_VERSION,
                "input_digest": screening.second_input_digest(
                    candidates, first, screening.CHATGPT_SECOND_MODEL
                ),
                "source_first_model": first["model"],
                "source_first_input_digest": first["input_digest"],
                "source_first_screen_pass": 1,
                "include": 0,
                "exclude": 1,
                "needs_full_text": 0,
                "pmcid_full_text_candidates": 0,
                "usage": screening.empty_usage(screening.CHATGPT_SECOND_MODEL),
                "results": [
                    {
                        **screening.expected_contexts(candidates)[
                            "123|Tomato|Lung and bronchus cancer"
                        ],
                        "eligibility": "FORGED",
                        "exclusion_code": None,
                        "reason": "Forged result.",
                    }
                ],
            }
            screening.seal_stage_packet(
                invalid_second,
                stage="second",
                model=screening.CHATGPT_SECOND_MODEL,
                results=invalid_second["results"],
                expected_context_ids=["123|Tomato|Lung and bronchus cancer"],
            )
            monthly.save_json(
                output / "chatgpt_second_screen.json", invalid_second
            )
            monthly.save_json(
                output / "validation_status.json",
                {
                    "active_tracks": ["chatgpt"],
                    "validation": {},
                },
            )
            fetch_calls = []
            with self.assertRaises(screening.ScreeningValidationError):
                monthly.full_text_review(
                    output,
                    runtimes={"chatgpt": runtime},
                    fetcher=lambda pmcid: fetch_calls.append(pmcid),
                )
            self.assertEqual(fetch_calls, [])


class QuantitativeContractTests(unittest.TestCase):
    def test_inversion_is_strict_reciprocal_provenanced_and_idempotent(self):
        raw = extraction()
        raw.update(
            {
                "effect_size": 2.0,
                "ci_lower": 1.25,
                "ci_upper": 4.0,
                "p_value": 0.04,
                "comparison_direction": "lower_vs_higher",
                "comparison_group": "lowest intake",
                "reference_group": "highest intake",
                "needs_inversion": True,
            }
        )
        transformed = contract.normalize_and_apply_inversion(raw)
        self.assertEqual(transformed["effect_size"], 0.5)
        self.assertEqual(
            (transformed["ci_lower"], transformed["ci_upper"]), (0.25, 0.8)
        )
        self.assertEqual(transformed["p_value"], 0.04)
        self.assertEqual(transformed["comparison_group"], "highest intake")
        self.assertEqual(transformed["reference_group"], "lowest intake")
        self.assertEqual(
            contract.normalize_and_apply_inversion(transformed), transformed
        )

        forged = copy.deepcopy(transformed)
        forged["ci_lower"] = 0.2
        forged["inversion_provenance"]["transformed"]["ci_lower"] = 0.2
        forged["estimate_bundle_digest"] = contract.estimate_bundle_digest(forged)
        with self.assertRaisesRegex(ValueError, "does not exactly replay"):
            contract.normalize_and_apply_inversion(forged)

    def test_inversion_rejects_truthy_aliases_missing_direction_and_unsupported_md(self):
        for value in ("false", "true", 0, 1, None):
            raw = extraction()
            raw["needs_inversion"] = value
            with self.subTest(value=value), self.assertRaisesRegex(
                ValueError, "JSON boolean"
            ):
                contract.normalize_and_apply_inversion(raw)
        missing = extraction()
        missing["comparison_direction"] = None
        with self.assertRaisesRegex(ValueError, "comparison_direction"):
            contract.normalize_and_apply_inversion(missing)
        unsupported = extraction()
        unsupported.update(
            {
                "effect_type": "MD",
                "comparison_direction": "lower_vs_higher",
                "needs_inversion": True,
            }
        )
        with self.assertRaisesRegex(ValueError, "supported ratio"):
            contract.normalize_and_apply_inversion(unsupported)

    def test_r3_atomic_bundle_never_inherits_stale_uncertainty_or_roles(self):
        r2 = screening._normalise_extraction(extraction())
        r2["ci_method"] = screening.WALD_CONFIDENCE_INTERVAL_METHOD
        r2["ci_source_p_value"] = r2["p_value"]
        r2["ci_source_p_value_role"] = "exact_two_sided_target_effect"
        r2["ci_wald_source_estimate_identity_digest"] = (
            contract.estimate_identity_digest(r2)
        )
        r2["estimate_bundle_digest"] = contract.estimate_bundle_digest(r2)

        r3 = copy.deepcopy(r2)
        r3.update(
            {
                "effect_size": 1.30,
                "ci_lower": None,
                "ci_upper": None,
                "standard_error": None,
                "p_value": None,
                "p_value_relation": None,
                "comparison_type": "per 10-unit increase",
                "comparison_direction": "per_unit_increase",
                "comparison_group": "10-unit higher exposure",
                "reference_group": "lower-exposure reference",
                "unit": "10 units",
                "adjusted_model": "different adjusted model",
                "ci_method": None,
                "ci_source_p_value": None,
                "ci_source_p_value_role": None,
                "ci_wald_source_estimate_identity_digest": None,
                "p_value_method": None,
                "p_source_ci_role": None,
                "p_value_wald_source_estimate_identity_digest": None,
            }
        )
        merged, source = contract.merge_r3_estimate_bundle(
            r2,
            r3,
            reaffirms_r2_estimate=False,
            claimed_r2_identity_digest=None,
        )
        self.assertEqual(source, "r3_new_estimate")
        for field in (
            "ci_lower",
            "ci_upper",
            "p_value",
            "ci_method",
            "ci_source_p_value_role",
            "p_value_method",
            "p_source_ci_role",
        ):
            self.assertIsNone(merged[field])

        reaffirm = copy.deepcopy(r2)
        reaffirm.update(
            {
                "ci_lower": 0.68,
                "ci_upper": 0.94,
                "standard_error": None,
                "p_value": None,
                "ci_method": None,
                "ci_source_p_value": None,
                "ci_source_p_value_role": None,
                "ci_wald_source_estimate_identity_digest": None,
                "p_value_method": None,
                "p_source_ci_role": None,
                "p_value_wald_source_estimate_identity_digest": None,
            }
        )
        reaffirmed, reaffirm_source = contract.merge_r3_estimate_bundle(
            r2,
            reaffirm,
            reaffirms_r2_estimate=True,
            claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
        )
        self.assertEqual(reaffirm_source, "r3_exact_reaffirmation")
        self.assertEqual(
            (reaffirmed["ci_lower"], reaffirmed["ci_upper"]), (0.68, 0.94)
        )
        self.assertIsNone(reaffirmed["p_value"])

        fallback, fallback_source = contract.merge_r3_estimate_bundle(
            r2,
            {"effect_size": None, "ci_lower": 0.1, "ci_upper": 9.9},
            reaffirms_r2_estimate=False,
            claimed_r2_identity_digest=None,
        )
        self.assertEqual(fallback_source, "r2_no_r3_estimate")
        self.assertEqual(
            fallback["estimate_bundle_digest"], r2["estimate_bundle_digest"]
        )
        with self.assertRaisesRegex(ValueError, "without returning its identity"):
            contract.merge_r3_estimate_bundle(
                r2,
                {"effect_size": None},
                reaffirms_r2_estimate=True,
                claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
            )
        with self.assertRaisesRegex(ValueError, "without an explicit reaffirmation"):
            contract.merge_r3_estimate_bundle(
                r2,
                copy.deepcopy(r2),
                reaffirms_r2_estimate=False,
                claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
            )

    def test_fresh_wald_is_bound_to_exact_current_estimate(self):
        raw = extraction()
        raw["ci_lower"] = None
        raw["ci_upper"] = None
        raw["p_value"] = 0.02
        raw["evidence"]["confidence_interval"] = None
        raw["evidence"]["p_value"] = evidence_entry(
            "The exact two-sided p value was 0.02."
        )
        normalized = screening._normalise_extraction(raw)
        self.assertEqual(
            normalized["ci_method"], screening.WALD_CONFIDENCE_INTERVAL_METHOD
        )
        self.assertTrue(screening.validate_wald_derivation_binding(normalized))
        forged = copy.deepcopy(normalized)
        forged["standard_error"] *= 2
        forged["estimate_bundle_digest"] = contract.estimate_bundle_digest(forged)
        self.assertFalse(screening.validate_wald_derivation_binding(forged))


class MetadataFinalApplyContractTests(unittest.TestCase):
    def test_metadata_refresh_refuses_atomically_after_screening_and_works_before(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "blocked"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.save_json(
                output / "chatgpt_first_screen_progress.json", {"sentinel": True}
            )
            before = {
                path.name: path.read_bytes()
                for path in (
                    output / "candidates.json",
                    output / "chatgpt_first_screen_progress.json",
                )
            }
            with patch.object(monthly, "configure_entrez") as configure, patch.object(
                monthly, "entrez_fetch"
            ) as fetch, self.assertRaisesRegex(
                RuntimeError, "new discovery generation"
            ):
                monthly.refresh_candidate_metadata(output)
            configure.assert_not_called()
            fetch.assert_not_called()
            self.assertEqual(
                before,
                {name: (output / name).read_bytes() for name in before},
            )

            status_only = Path(temporary) / "status-only"
            monthly.save_json(status_only / "candidates.json", candidate())
            monthly.save_json(
                status_only / "validation_status.json", {"sentinel": True}
            )
            with patch.object(monthly, "configure_entrez") as configure, patch.object(
                monthly, "entrez_fetch"
            ) as fetch, self.assertRaisesRegex(
                RuntimeError, "new discovery generation"
            ):
                monthly.refresh_candidate_metadata(status_only)
            configure.assert_not_called()
            fetch.assert_not_called()

            clean = Path(temporary) / "clean"
            packet = candidate()
            monthly.save_json(clean / "candidates.json", packet)
            refreshed = copy.deepcopy(packet["articles"][0])
            refreshed["title"] = "Refreshed exact title"
            refreshed["published_date_candidates"] = ["2026-07-15"]
            with patch.object(
                monthly, "configure_entrez", return_value="working"
            ), patch.object(
                monthly, "entrez_fetch", return_value=({"123": refreshed}, 1)
            ):
                result = monthly.refresh_candidate_metadata(clean)
            self.assertEqual(result["articles"][0]["title"], "Refreshed exact title")

    def test_final_reconstruction_rejects_resealed_metadata_and_first_fail_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "include"
            reports = root / "reports"
            run_pipeline(output, reports)
            final = monthly.load_json(output / "final_screening.json", {})
            final["results"][0]["exposure"] = "Forged exposure"
            monthly.seal_final_packet(final)
            monthly.save_json(output / "final_screening.json", final)
            with self.assertRaisesRegex(RuntimeError, "deterministic reconstruction"):
                monthly.validate_final_screening(output)

            failed = root / "failed"
            run_pipeline(
                failed,
                root / "failed-reports",
                first_decision="FAIL",
            )
            first_fail = monthly.load_json(failed / "final_screening.json", {})
            first_fail["results"][0]["extraction"] = screening._normalise_extraction(
                extraction()
            )
            monthly.seal_final_packet(first_fail)
            monthly.save_json(failed / "final_screening.json", first_fail)
            with self.assertRaisesRegex(RuntimeError, "First-screen FAIL"):
                monthly.validate_final_screening(failed)

    def test_hierarchy_projection_is_visible_but_never_parent_pooled(self):
        calls = []

        def fake_meta(frame, cancer, exposure, **kwargs):
            calls.append((exposure, list(frame["PMID"])))
            return {
                "success": True,
                "studies": frame.to_dict("records"),
                "summary_html": "direct summary",
                "headline": {"n_studies": len(frame)},
                "screening_stats": kwargs.get("screening_stats"),
                "plot_url": None,
                "funnel_plot_url": None,
                "baujat_plot_url": None,
            }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            cache = root / "cache"
            run_pipeline(output, root / "reports", exposure="Vitamin K1")
            with patch.object(monthly, "CACHE_DIR", cache), patch.object(
                monthly, "REPO_ROOT", root
            ), patch.object(
                monthly.meta_analysis,
                "perform_meta_analysis",
                side_effect=fake_meta,
            ):
                monthly.apply_to_saved_results(output)
            self.assertEqual(calls, [("Vitamin K1", ["123"])])
            parent = json.loads(
                (
                    cache
                    / "vitamin_k"
                    / "lung_and_bronchus_cancer_incidence_true_all.json"
                ).read_text()
            )
            self.assertIsNone(parent["headline"])
            self.assertIn("not pooled", parent["summary_html"])
            self.assertTrue(parent["studies"][0]["hierarchy_projection_unpooled"])
            self.assertFalse(
                parent["studies"][0]["included_in_parent_meta_analysis"]
            )

    def test_transaction_audit_failure_rolls_back_every_cache_and_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            cache = root / "cache"
            run_pipeline(output, root / "reports", exposure="Vitamin K1")
            direct = (
                cache
                / "vitamin_k1"
                / "lung_and_bronchus_cancer_incidence_true_all.json"
            )
            parent = (
                cache
                / "vitamin_k"
                / "lung_and_bronchus_cancer_incidence_true_all.json"
            )
            direct_plot = (
                root
                / "static"
                / "vitamin_k1"
                / "forest_lung_and_bronchus_cancer_incidence_primary.png"
            )
            parent_plot = (
                root
                / "static"
                / "vitamin_k"
                / "forest_lung_and_bronchus_cancer_incidence_primary.png"
            )
            monthly.save_json(direct, {"sentinel": "original"})
            direct_plot.parent.mkdir(parents=True)
            direct_plot.write_bytes(b"original-plot")
            original = direct.read_bytes()
            original_plot = direct_plot.read_bytes()
            real_save = monthly.save_json

            def mutate_then_return(_output):
                real_save(direct, {"sentinel": "changed"})
                real_save(parent, {"sentinel": "new"})
                real_save(output / "applied_changes.json", {"sentinel": "new"})
                direct_plot.write_bytes(b"changed-plot")
                parent_plot.parent.mkdir(parents=True)
                parent_plot.write_bytes(b"new-plot")
                return {"changes": []}

            def fail_transaction_audit(path, data, *args, **kwargs):
                if Path(path).name == "application_transaction.json":
                    raise OSError("simulated transaction-audit failure")
                return real_save(path, data, *args, **kwargs)

            with patch.object(monthly, "CACHE_DIR", cache), patch.object(
                monthly, "REPO_ROOT", root
            ), patch.object(
                monthly,
                "_apply_to_saved_results_nontransactional",
                side_effect=mutate_then_return,
            ), patch.object(
                monthly, "save_json", side_effect=fail_transaction_audit
            ), self.assertRaisesRegex(OSError, "transaction-audit"):
                monthly.apply_to_saved_results(output)
            self.assertEqual(direct.read_bytes(), original)
            self.assertEqual(direct_plot.read_bytes(), original_plot)
            self.assertFalse(parent.exists())
            self.assertFalse(parent_plot.exists())
            self.assertFalse((output / "applied_changes.json").exists())
            self.assertFalse((output / "application_transaction.json").exists())

    def test_specialized_apply_modes_rollback_their_complete_outer_transaction(self):
        cancer = "Lung and bronchus cancer"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "revision"
            run_pipeline(
                output,
                root / "reports",
                candidate_updates={
                    "revision_aware": True,
                    "selected_exposures": ["Tomato"],
                    "cancer_types": [cancer],
                    "redundant_parent_context_omissions": [],
                },
            )
            cache_root = root / "cache"
            cache = (
                cache_root
                / "tomato"
                / "lung_and_bronchus_cancer_incidence_true_all.json"
            )
            monthly.save_json(cache, {"studies": [], "sentinel": "original"})
            original = cache.read_bytes()
            real_save = monthly.save_json

            def fail_revision_audit(path, data, *args, **kwargs):
                if Path(path).name == "revision_authoritative_rebuild.json":
                    raise OSError("injected revision audit failure")
                return real_save(path, data, *args, **kwargs)

            with (
                patch.object(monthly, "CACHE_DIR", cache_root),
                patch.object(monthly, "exposure_hierarchy", return_value={}),
                patch.object(monthly, "save_json", side_effect=fail_revision_audit),
                self.assertRaisesRegex(OSError, "revision audit"),
            ):
                monthly.apply_revision_authoritative_results(output)
            self.assertEqual(cache.read_bytes(), original)
            self.assertFalse(
                (output / "revision_authoritative_rebuild.json").exists()
            )
            self.assertFalse((output / "application_transaction.json").exists())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "reclassification"
            source_record = {
                "source_record_id": "source-123",
                "source_exposure": "Fish oil",
                "cancer": cancer,
                "pmid": "123",
                "source_study": {"PMID": "123", "Direct Exposure": "Fish oil"},
            }
            run_pipeline(
                output,
                root / "reports",
                exposure="Fish oil",
                first_decision="FAIL",
                candidate_updates={
                    "run_mode": "included_reclassification",
                    "revision_aware": True,
                    "reclassification_source_records": [source_record],
                    "reclassification_targets": {"Fish oil": []},
                },
            )
            cache_root = root / "cache"
            real_save = monthly.save_json

            def fail_reclassification_audit(path, data, *args, **kwargs):
                if Path(path).name == "reclassification_applied_changes.json":
                    raise OSError("injected reclassification audit failure")
                return real_save(path, data, *args, **kwargs)

            with (
                patch.object(monthly, "CACHE_DIR", cache_root),
                patch.object(
                    monthly, "save_json", side_effect=fail_reclassification_audit
                ),
                self.assertRaisesRegex(OSError, "reclassification audit"),
            ):
                monthly.apply_reclassification_results(output)
            self.assertFalse(
                (output / "reclassification_applied_changes.json").exists()
            )
            self.assertFalse((output / "exposure_subtype_review.json").exists())
            self.assertFalse((output / "applied_changes.json").exists())
            self.assertFalse((output / "application_transaction.json").exists())

    def test_manual_exclusion_timestamp_is_reachable_and_ledger_is_exact(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "output"
            run_pipeline(
                output,
                root / "reports",
                gated=True,
                manual_exclusion=True,
            )
            exclusions = monthly.load_json(output / "exclusions.json", {})
            record = exclusions["records"][0]
            self.assertTrue(record["manual_adjudication"])
            self.assertEqual(
                record["manual_adjudication_source"],
                screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME,
            )
            self.assertEqual(
                record["manual_adjudication_recorded_at"],
                "2026-08-30T12:00:00+08:00",
            )
            exclusions["records"][0]["reason"] = "Forged exclusion reason."
            exclusions["records_digest"] = contract.digest_json(
                exclusions["records"]
            )
            exclusions["packet_digest"] = contract.digest_json(
                {
                    key: value
                    for key, value in exclusions.items()
                    if key != "packet_digest"
                }
            )
            monthly.save_json(output / "exclusions.json", exclusions)
            with self.assertRaisesRegex(RuntimeError, "not reconstructed exactly"):
                monthly.validate_final_screening(output)

    def test_manual_adjudication_requires_exact_fields_and_zoned_timestamp(self):
        contexts = screening.expected_contexts(candidate())
        context_id = next(iter(contexts))
        base = {
            "schema_version": 1,
            "recorded_at": "2026-08-30T12:00:00",
            "adjudications": [
                {
                    "context_id": context_id,
                    "full_text_status": "EXCLUDE",
                    "exclusion_code": "S2-NO-TARGET-ESTIMATE",
                    "reason": "The complete article has no target estimate.",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME
            monthly.save_json(path, base)
            with self.assertRaisesRegex(
                screening.ScreeningValidationError, "must include a timezone"
            ):
                screening.load_full_text_manual_adjudications(root, contexts)
            base["recorded_at"] = "2026-08-30T12:00:00+08:00"
            base["adjudications"][0]["unexpected"] = "ignored before hardening"
            monthly.save_json(path, base)
            with self.assertRaisesRegex(
                screening.ScreeningValidationError, "Invalid manual adjudication record"
            ):
                screening.load_full_text_manual_adjudications(root, contexts)


class SmokingBindingContractTests(unittest.TestCase):
    def test_only_exact_sol_bound_strata_retain_smoking_status(self):
        r2_raw = extraction()
        r2_raw.update(
            {
                "gender": "Female",
                "smoking_status": "current smoker",
                "exposure_quantification": "highest versus lowest quintile",
            }
        )
        r2 = screening._normalise_extraction(r2_raw)

        r3_primary = full_text_extraction()
        r3_primary.update(
            {
                "gender": "Female",
                "smoking_status": "never smoker",
                "exposure_quantification": "highest versus lowest quintile",
            }
        )
        unmatched = full_text_extraction(cases=150)
        unmatched.update(
            {
                "effect_size": 1.20,
                "ci_lower": 1.02,
                "ci_upper": 1.42,
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
            }
        )
        r3_primary["additional_records"] = [unmatched]
        r3 = screening._normalise_extraction(
            r3_primary, required_source="full_text"
        )
        merged = screening._merge_extractions(
            r2,
            r3,
            reaffirms_r2_estimate=True,
            claimed_r2_identity_digest=contract.estimate_identity_digest(r2),
        )
        records = screening.extraction_records(merged)
        self.assertEqual(records[0]["smoking_status"], "current smoker")
        self.assertEqual(records[0]["smoking_status_source_stage"], "second")
        self.assertEqual(records[1]["smoking_status"], "NA")
        self.assertEqual(
            records[1]["smoking_status_source_stage"],
            "NA_no_exact_sol_identity",
        )
        screening.validate_smoking_status_lineage(merged, r2)

        forged = copy.deepcopy(merged)
        forged["additional_records"][0]["smoking_status"] = "never smoker"
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "not bound to the exact R2 Sol stratum"
        ):
            screening.validate_smoking_status_lineage(forged, r2)


if __name__ == "__main__":
    unittest.main()
