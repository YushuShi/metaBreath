import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import dual_screening
from scripts import monthly_evidence_update as monthly


SOURCE = {
    "PMID": "123",
    "Direct Exposure": "Fish oil",
    "Effect Type": "RR",
    "Effect Size": 0.8,
    "Lower CI": 0.7,
    "Upper CI": 0.91,
    "comparison_type": "highest versus lowest erythrocyte EPA quartile",
}
TARGET = {
    **SOURCE,
    "Direct Exposure": "Eicosapentaenoic acid",
}


class IncludedReclassificationTests(unittest.TestCase):
    def test_saved_reclassification_packet_normalizes_scalar_values(self):
        class Scalar:
            def item(self):
                return True

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            monthly.save_json(
                output / "candidates.json",
                {
                    "run_mode": "included_reclassification",
                    "revision_aware": True,
                    "reclassification_source_records": [],
                    "reclassification_targets": {},
                },
            )
            monthly.save_json(output / "final_screening.json", {"results": []})
            with (
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={"results": [], "packet_digest": "d" * 64},
                ),
                patch.object(monthly, "_validate_reclassification_final_lineage"),
                patch.object(
                    monthly,
                    "apply_to_saved_results",
                    return_value={"numpy_bool": Scalar()},
                ),
            ):
                monthly.apply_reclassification_results(output)
            saved = monthly.load_json(
                output / "reclassification_applied_changes.json", {}
            )
        self.assertIs(saved["target_apply"]["numpy_bool"], True)

    def test_authoritative_apply_rejects_included_reclassification_packet(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            monthly.save_json(
                output / "candidates.json",
                {
                    "run_mode": "included_reclassification",
                    "revision_aware": True,
                },
            )
            apply = patch.object(monthly, "apply_to_saved_results").start()
            self.addCleanup(patch.stopall)
            with self.assertRaisesRegex(RuntimeError, "included-only"):
                monthly.apply_revision_authoritative_results(output)
            apply.assert_not_called()

    def test_discovery_efetches_included_pmids_without_esearch_validation(self):
        included = {
            "source_record_id": "record-1",
            "source_exposure": "Fish oil",
            "cancer": "Prostate cancer",
            "outcome": "Incidence",
            "pmid": "123",
            "source_study": SOURCE,
        }
        fetched = {
            "123": {
                "pmid": "123",
                "pmcid": "PMC123",
                "title": "EPA study",
                "abstract": "An original human incidence study.",
                "journal_publication_date": "2011",
            }
        }
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    monthly,
                    "included_reclassification_records",
                    return_value=[included],
                ),
                patch.object(
                    monthly,
                    "reclassification_targets",
                    return_value={
                        "Fish oil": [
                            "Eicosapentaenoic acid",
                            "Omega-3 fatty acids",
                        ]
                    },
                ),
                patch.object(
                    monthly, "configure_entrez", return_value="working"
                ) as configure,
                patch.object(
                    monthly, "entrez_fetch", return_value=(fetched, 1)
                ) as fetch,
            ):
                packet = monthly.discover_reclassification(Path(directory))

        configure.assert_called_once_with(validate_api_key=False)
        fetch.assert_called_once_with(["123"])
        self.assertEqual(
            packet["ncbi_requests"],
            {"esearch": 0, "efetch": 1, "total": 1},
        )
        self.assertEqual(packet["run_mode"], "included_reclassification")
        self.assertEqual(
            {
                context["exposure"]
                for context in packet["articles"][0]["candidate_contexts"]
            },
            {"Fish oil", "Eicosapentaenoic acid", "Omega-3 fatty acids"},
        )

    def test_effect_match_is_strict(self):
        self.assertTrue(monthly._same_reported_effect(SOURCE, TARGET))
        wrong = {**TARGET, "Upper CI": 1.2}
        self.assertFalse(monthly._same_reported_effect(SOURCE, wrong))
        wrong = {**TARGET, "comparison_type": "second versus first DHA tertile"}
        self.assertFalse(monthly._same_reported_effect(SOURCE, wrong))

    def _packets(self, cache_root):
        source_id = monthly._source_record_id(
            "Fish oil", "Prostate cancer", SOURCE
        )
        candidates = {
            "run_mode": "included_reclassification",
            "reclassification_targets": {
                "Fish oil": ["Eicosapentaenoic acid"]
            },
            "reclassification_source_records": [
                {
                    "source_record_id": source_id,
                    "source_exposure": "Fish oil",
                    "cancer": "Prostate cancer",
                    "pmid": "123",
                    "source_study": SOURCE,
                }
            ],
        }
        final = {
            "canonical_track": "chatgpt",
            "protocol_version": dual_screening.SCREENING_PROTOCOL_VERSION,
            "screening_models": {
                "first": dual_screening.CHATGPT_FIRST_MODEL,
                "second": dual_screening.CHATGPT_SECOND_MODEL,
                "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
            },
            "screening_input_digests": {
                "first": "a" * 64,
                "second": "b" * 64,
                "full_text": "c" * 64,
            },
            "results": [
                {
                    "context_id": monthly.context_id(
                        "123", "Fish oil", "Prostate cancer"
                    ),
                    "final_status": "EXCLUDE",
                    "full_text_status": "EXCLUDE",
                    "reason": "EPA only.",
                },
                {
                    "context_id": monthly.context_id(
                        "123", "Eicosapentaenoic acid", "Prostate cancer"
                    ),
                    "pmid": "123",
                    "exposure": "Eicosapentaenoic acid",
                    "cancer": "Prostate cancer",
                    "final_status": "INCLUDE_META",
                    "full_text_status": "INCLUDE_META",
                },
            ],
        }
        cache = (
            cache_root
            / "fish_oil"
            / "prostate_cancer_incidence_true_all.json"
        )
        cache.parent.mkdir(parents=True)
        cache.write_text(json.dumps({"studies": [SOURCE]}), encoding="utf-8")
        return candidates, final

    def test_source_retained_until_target_cache_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            candidates, final = self._packets(root / "cache")
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={**final, "packet_digest": "d" * 64},
                ),
                patch.object(
                    monthly, "apply_to_saved_results", return_value={"changes": []}
                ),
                patch.object(monthly, "study_row", return_value=TARGET),
                patch.object(
                    monthly, "_target_effect_is_persisted", return_value=False
                ),
                patch.object(
                    monthly, "_rebuild_reclassified_source_cache"
                ) as rebuild,
            ):
                packet = monthly.apply_reclassification_results(output)

        rebuild.assert_not_called()
        self.assertEqual(packet["moved_source_effects"], 0)
        self.assertEqual(
            packet["records"][0]["action"], "retained_for_adjudication"
        )

    def test_target_is_applied_before_source_removal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            candidates, final = self._packets(root / "cache")
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            target_written = {"value": False}

            def apply_target(_output):
                target_written["value"] = True
                return {"changes": []}

            def verify(*_args):
                self.assertTrue(target_written["value"])
                return True

            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={**final, "packet_digest": "d" * 64},
                ),
                patch.object(
                    monthly, "apply_to_saved_results", side_effect=apply_target
                ),
                patch.object(monthly, "study_row", return_value=TARGET),
                patch.object(
                    monthly, "_target_effect_is_persisted", side_effect=verify
                ),
                patch.object(
                    monthly, "_rebuild_reclassified_source_cache"
                ) as rebuild,
            ):
                packet = monthly.apply_reclassification_results(output)

        rebuild.assert_called_once()
        self.assertEqual(packet["moved_source_effects"], 1)
        self.assertEqual(
            packet["transaction_rule"],
            "target_persisted_before_source_removal",
        )


class RevisionCliTests(unittest.TestCase):
    def test_revision_aware_requires_all_history(self):
        argv = [
            "monthly_evidence_update.py",
            "--revision-aware",
            "--start-date",
            "2026-01-01",
            "--end-date",
            "2026-08-29",
        ]
        with patch("sys.argv", argv), self.assertRaises(SystemExit):
            monthly.parse_args()

    def test_reclassification_has_dedicated_output(self):
        argv = [
            "monthly_evidence_update.py",
            "--revision-reclassification",
            "--stage",
            "discover",
        ]
        with patch("sys.argv", argv):
            args = monthly.parse_args()
        self.assertTrue(args.revision_reclassification)
        self.assertIsNone(args.start_date)
        self.assertEqual(
            args.output_dir.name,
            "included_reclassification_2026-08-29",
        )


class AuthoritativeRevisionApplyTests(unittest.TestCase):
    def _packets(self):
        cancer = next(iter(monthly.CANCER_QUERIES))
        cid = monthly.context_id("123", "Fish oil", cancer)
        candidates = {
            "revision_aware": True,
            "selected_exposures": ["Fish oil"],
            "cancer_types": [cancer],
            "redundant_parent_context_omissions": [],
            "articles": [
                {
                    "pmid": "123",
                    "title": "Prior included record",
                    "abstract": "Abstract",
                    "candidate_contexts": [
                        {
                            "exposure": "Fish oil",
                            "cancer": cancer,
                            "outcome": "Incidence",
                        }
                    ],
                }
            ],
        }
        final = {
            "canonical_track": "chatgpt",
            "protocol_version":
                dual_screening.SCREENING_PROTOCOL_VERSION,
            "screening_models": {
                "first": dual_screening.CHATGPT_FIRST_MODEL,
                "second": dual_screening.CHATGPT_SECOND_MODEL,
                "full_text": dual_screening.CHATGPT_FULL_TEXT_MODEL,
            },
            "screening_input_digests": {
                "first": "a" * 64,
                "second": "b" * 64,
                "full_text": "c" * 64,
            },
            "results": [
                {
                    "context_id": cid,
                    "pmid": "123",
                    "exposure": "Fish oil",
                    "cancer": cancer,
                    "outcome": "Incidence",
                    "final_status": "EXCLUDE",
                    "full_text_status": "EXCLUDE",
                    "reason": "No explicit fish-oil wording.",
                }
            ],
        }
        return cancer, candidates, final

    def test_zero_inclusion_scope_is_cleared_with_removal_reason(self):
        cancer, candidates, final = self._packets()
        prior = {
            "PMID": "123",
            "direct_exposure": "Fish oil",
            "Effect Type": "RR",
            "Effect Size": 1.1,
            "Lower CI": 0.9,
            "Upper CI": 1.3,
            "comparison_type": "highest versus lowest",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            safe_cancer = monthly.re.sub(
                r"[^a-zA-Z0-9]+", "_", cancer.lower()
            ).strip("_")
            cache = (
                root
                / "cache"
                / "fish_oil"
                / f"{safe_cancer}_incidence_true_all.json"
            )
            monthly.save_json(
                cache,
                {
                    "exposure": "Fish oil",
                    "cancer": cancer,
                    "studies": [prior],
                },
            )
            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={**final, "packet_digest": "d" * 64},
                ),
                patch.object(
                    monthly,
                    "apply_to_saved_results",
                    return_value={"changes": []},
                ),
            ):
                packet = monthly.apply_revision_authoritative_results(
                    output
                )
            cleared = monthly.load_json(cache, {})

        self.assertEqual(cleared["studies"], [])
        self.assertEqual(
            packet["run_mode"], "authoritative_revision_rebuild"
        )
        self.assertEqual(
            packet["prior_row_dispositions"][0]["reason"],
            "No explicit fish-oil wording.",
        )

    def test_missing_old_row_disposition_fails_before_mutation(self):
        cancer, candidates, final = self._packets()
        final["results"] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={**final, "packet_digest": "d" * 64},
                ),
                self.assertRaisesRegex(
                    RuntimeError, "one final disposition"
                ),
            ):
                monthly.apply_revision_authoritative_results(output)

    def test_unsearched_parent_preserves_direct_rows_while_child_rollup_is_replaced(self):
        cancer, candidates, final = self._packets()
        candidates["selected_exposures"] = ["Vitamin K1"]
        candidates["articles"][0]["candidate_contexts"][0]["exposure"] = "Vitamin K1"
        cid = monthly.context_id("123", "Vitamin K1", cancer)
        final["results"] = [
            {
                "context_id": cid,
                "pmid": "123",
                "exposure": "Vitamin K1",
                "cancer": cancer,
                "outcome": "Incidence",
                "final_status": "EXCLUDE",
                "full_text_status": "EXCLUDE",
                "reason": "Fresh screening excluded the child context.",
            }
        ]
        direct_parent = {"PMID": "999", "direct_exposure": "Vitamin K"}
        inherited_child = {"PMID": "123", "direct_exposure": "Vitamin K1"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "run"
            output.mkdir()
            monthly.save_json(output / "candidates.json", candidates)
            monthly.save_json(output / "final_screening.json", final)
            safe_cancer = monthly.re.sub(
                r"[^a-zA-Z0-9]+", "_", cancer.lower()
            ).strip("_")
            parent_cache = (
                root / "cache" / "vitamin_k"
                / f"{safe_cancer}_incidence_true_all.json"
            )
            monthly.save_json(
                parent_cache,
                {
                    "exposure": "Vitamin K",
                    "cancer": cancer,
                    "studies": [direct_parent, inherited_child],
                },
            )

            def preserve(path, exposure, scoped_cancer, retained, removed, _final):
                monthly.save_json(
                    path,
                    {
                        "exposure": exposure,
                        "cancer": scoped_cancer,
                        "studies": retained,
                        "removed": removed,
                    },
                )

            with (
                patch.object(monthly, "CACHE_DIR", root / "cache"),
                patch.object(
                    monthly,
                    "validate_final_screening",
                    return_value={**final, "packet_digest": "d" * 64},
                ),
                patch.object(
                    monthly, "apply_to_saved_results", return_value={"changes": []}
                ),
                patch.object(
                    monthly,
                    "exposure_hierarchy",
                    return_value={"Vitamin K1": ["Vitamin K"]},
                ),
                patch.object(
                    monthly,
                    "_replace_unsearched_parent_rows",
                    side_effect=preserve,
                ),
            ):
                packet = monthly.apply_revision_authoritative_results(output)
            rebuilt = monthly.load_json(parent_cache, {})
        self.assertEqual(rebuilt["studies"], [direct_parent])
        self.assertEqual(
            packet["unsearched_parent_inherited_row_replacements"][0][
                "direct_exposure"
            ],
            "Vitamin K1",
        )


if __name__ == "__main__":
    unittest.main()
