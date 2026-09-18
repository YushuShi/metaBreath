import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import dual_screening
from scripts import run_claude_gemini_parallel_review as review


class ClaudeGeminiParallelReviewTests(unittest.TestCase):
    def test_official_pubmed_metadata_retries_rejected_key_once_publicly(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return b"<PubmedArticleSet/>"

        rejected = RuntimeError("HTTP 400: rejected API key")
        rejected.code = 400

        @contextmanager
        def fake_configured_entrez(*_args, **_kwargs):
            previous = review.Entrez.api_key
            review.Entrez.api_key = "test-rejected-key"
            try:
                yield
            finally:
                review.Entrez.api_key = previous

        def latch_and_use_public(error, attempted_key):
            self.assertIs(error, rejected)
            self.assertEqual(attempted_key, "test-rejected-key")
            review.Entrez.api_key = None
            return True

        with (
            patch.object(
                review.review_security,
                "configured_entrez",
                side_effect=fake_configured_entrez,
            ),
            patch.object(
                review.Entrez,
                "efetch",
                side_effect=[rejected, FakeHandle()],
            ) as efetch,
            patch.object(review.Entrez, "read", return_value={
                "PubmedArticle": [], "PubmedBookArticle": [],
            }),
            patch.object(
                review.monthly_evidence_update,
                "reject_invalid_ncbi_api_key",
                side_effect=latch_and_use_public,
            ) as reject,
            patch.object(
                review.monthly_evidence_update, "wait_for_ncbi_request_slot"
            ) as wait,
        ):
            payload = review._official_pubmed_efetch(["123"])

        self.assertEqual(payload["records"], [])
        self.assertEqual(efetch.call_count, 2)
        reject.assert_called_once()
        self.assertEqual(wait.call_count, 2)

    def test_official_pubmed_metadata_does_not_retry_public_failure(self):
        class FakeHandle:
            def __enter__(self):
                raise RuntimeError("public endpoint failed")

            def __exit__(self, *_args):
                return False

        rejected = RuntimeError("HTTP 400: rejected API key")
        rejected.code = 400

        @contextmanager
        def fake_configured_entrez(*_args, **_kwargs):
            previous = review.Entrez.api_key
            review.Entrez.api_key = "test-rejected-key"
            try:
                yield
            finally:
                review.Entrez.api_key = previous

        def latch_and_use_public(_error, _attempted_key):
            review.Entrez.api_key = None
            return True

        with (
            patch.object(
                review.review_security,
                "configured_entrez",
                side_effect=fake_configured_entrez,
            ),
            patch.object(
                review.Entrez,
                "efetch",
                side_effect=[rejected, FakeHandle()],
            ) as efetch,
            patch.object(
                review.monthly_evidence_update,
                "reject_invalid_ncbi_api_key",
                side_effect=latch_and_use_public,
            ),
            patch.object(
                review.monthly_evidence_update, "wait_for_ncbi_request_slot"
            ) as wait,
        ):
            with self.assertRaisesRegex(RuntimeError, "public endpoint failed"):
                review._official_pubmed_efetch(["123"])

        self.assertEqual(efetch.call_count, 2)
        self.assertEqual(wait.call_count, 2)

    def test_dense_r2_and_r3_contexts_are_split_deterministically(self):
        expected = {
            f"1|Exposure {index:02d}|Lung and bronchus cancer": {
                "pmid": "1",
                "exposure": f"Exposure {index:02d}",
            }
            for index in range(25)
        }
        articles = {"1": {"pmid": "1"}}
        units = review._make_r2_units(
            expected, articles, set(), batch_size=1
        )
        self.assertEqual([len(unit["context_ids"]) for unit in units], [12, 12, 1])
        self.assertEqual(
            units,
            review._make_r2_units(expected, articles, set(), batch_size=1),
        )
        remaining = review._make_r2_units(
            expected, articles, set(units[0]["context_ids"]), batch_size=1
        )
        self.assertEqual(sum(len(unit["context_ids"]) for unit in remaining), 13)
        single_context_units = review._make_r2_units(
            expected,
            articles,
            set(units[0]["context_ids"]),
            batch_size=1,
            max_contexts_per_unit=1,
        )
        self.assertEqual(
            [len(unit["context_ids"]) for unit in single_context_units],
            [1] * 13,
        )
        self.assertEqual(
            review.parse_args(["--r2-max-contexts-per-unit", "1"])
            .r2_max_contexts_per_unit,
            1,
        )

        gated = {
            context_id: {
                "context_id": context_id,
                "pmid": "1",
                "pmcid": "pmc123",
            }
            for context_id in expected
        }
        r3_units = review._make_r3_units(gated, set())
        self.assertEqual([len(unit["context_ids"]) for unit in r3_units], [8, 8, 8, 1])
        self.assertTrue(all(unit["pmcid"] == "PMC123" for unit in r3_units))

    def test_split_pmcid_units_share_one_exact_canonical_source_proof(self):
        text = "Complete official article text. " * 220
        digest = review.hashlib.sha256(text.encode("utf-8")).hexdigest()
        base = {
            "schema_version": 2,
            "pmcid": "PMC123",
            "pmid": "123",
            "status": "verified_full_text",
            "source_route": "efetch",
            "source_format": "jats_xml",
            "identity_verified": True,
            "direct_article_body_verified": True,
            "minimum_characters_required": 5000,
            "characters": len(text),
            "raw_sha256": "a" * 64,
            "text_sha256": digest,
        }
        first_receipt = review._finalize_source_receipt(
            {**base, "retrieved_at": "first"}
        )
        equivalent_receipt = review._finalize_source_receipt(
            {**base, "retrieved_at": "second", "raw_sha256": "b" * 64}
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first = review._register_r3_source(
                output, "PMC123", "123", text, first_receipt
            )
            second = review._register_r3_source(
                output, "pmc123", "123", text, equivalent_receipt
            )
        self.assertEqual(second, first)
        row = {
            "context_id": "123|Vitamin B6|Lung and bronchus cancer",
            "pmcid": "PMC123",
            **review._r3_source_binding(first),
        }
        review._validate_r3_source_proofs(
            [row], {"PMC123": first}, exact_coverage=True
        )

        changed_text = text + "scientific change"
        changed_receipt = review._finalize_source_receipt(
            {
                **base,
                "retrieved_at": "third",
                "characters": len(changed_text),
                "text_sha256": review.hashlib.sha256(
                    changed_text.encode("utf-8")
                ).hexdigest(),
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review._register_r3_source(
                output, "PMC123", "123", text, first_receipt
            )
            with self.assertRaises(review.OperationalProblem):
                review._register_r3_source(
                    output, "PMC123", "123", changed_text, changed_receipt
                )

    def test_twice_failed_strict_source_can_be_frozen_decision_free(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            context_id = "1|Vitamin B6|Lung and bronchus cancer"
            gated = {
                context_id: {
                    "context_id": context_id,
                    "pmid": "1",
                    "pmcid": "PMC1",
                    "exposure": "Vitamin B6",
                    "cancer": "Lung and bronchus cancer",
                    "parallel_r3_gate_reasons": [
                        "JBI remains Fair after Claude R2"
                    ],
                }
            }
            for _ in range(2):
                review._record_problem(
                    output,
                    stage="gemini_r3",
                    model=review.GEMINI_R3_MODEL,
                    work_unit_key="source-unit",
                    context_ids=[context_id],
                    error=(
                        "No strict complete official PMC source for PMC1/1; "
                        "JATS=invalid; HTML=invalid; PDF=invalid"
                    ),
                )
            terminal = review.freeze_retried_r3_source_failures(output, gated)
            self.assertEqual(set(terminal), {context_id})
            self.assertFalse(terminal[context_id]["scientific_disposition_created"])
            self.assertEqual(review._make_r3_units(gated, set(terminal)), [])
            ledger = review.load_json(
                output / "screening_problem_ledger.json", {}
            )
            self.assertEqual(ledger["unresolved_count"], 0)
            self.assertEqual(
                ledger["events"][-1]["event"],
                "frozen_decision_free_source_deferral",
            )
            self.assertTrue(
                review.parse_args(["--freeze-source-failures"])
                .freeze_source_failures
            )
            self.assertTrue(
                review.parse_args(["--r3-allow-nonpoolable-fallback"])
                .r3_allow_nonpoolable_fallback
            )

    def test_source_freeze_refuses_accepted_result_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            context_id = "1|Vitamin B6|Lung and bronchus cancer"
            gated = {
                context_id: {
                    "context_id": context_id,
                    "pmid": "1",
                    "pmcid": "PMC1",
                    "exposure": "Vitamin B6",
                    "cancer": "Lung and bronchus cancer",
                }
            }
            for _ in range(2):
                review._record_problem(
                    output,
                    stage="gemini_r3",
                    model=review.GEMINI_R3_MODEL,
                    work_unit_key="source-unit",
                    context_ids=[context_id],
                    error="No strict complete official PMC source for PMC1/1",
                )
            review.save_json(
                output / "gemini_r3_progress.json",
                {
                    "results": [
                        {
                            "context_id": context_id,
                            "source_claude_r2_context_digest": review.stable_digest(
                                gated[context_id]
                            ),
                        }
                    ]
                },
            )
            with self.assertRaisesRegex(
                RuntimeError, "overlaps an accepted Gemini result"
            ):
                review.freeze_retried_r3_source_failures(output, gated)
            self.assertFalse(
                (output / "r3_terminal_source_deferrals.json").exists()
            )

    def test_invalid_model_response_receipt_and_cost_are_retained(self):
        class RawResponse:
            def __init__(self, content, cost, request_id):
                self.headers = {
                    "x-request-id": request_id,
                    "x-litellm-response-cost": cost,
                }
                self.content = content
                self.request_id = request_id

            def parse(self):
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=self.content)
                        )
                    ],
                    usage=SimpleNamespace(input_tokens=10, output_tokens=2),
                    model=review.CLAUDE_R2_MODEL,
                    _request_id=self.request_id,
                )

        class RawAPI:
            def __init__(self):
                self.calls = 0

            def create(self, **_kwargs):
                self.calls += 1
                if self.calls == 1:
                    return RawResponse("{}", "0.10", "invalid-response")
                return RawResponse('{"accepted":true}', "0.20", "valid-response")

        raw_api = RawAPI()
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=raw_api)
            )
        )

        def validator(payload):
            if payload != {"accepted": True}:
                raise ValueError("not accepted")
            return [{"context_id": "1|Vitamin B6|Lung and bronchus cancer"}]

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                results = review._call_gateway_json(
                    client,
                    output_dir=output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    system="system",
                    prompt="prompt",
                    context_ids=["1|Vitamin B6|Lung and bronchus cancer"],
                    exposure_weights={"Vitamin B6": 1},
                    validator=validator,
                )
                costs = json.loads(
                    (output / "cost_accounting.json").read_text(encoding="utf-8")
                )
            receipts = json.loads(
                (output / "gateway_receipts.json").read_text(encoding="utf-8")
            )["receipts"]
        self.assertEqual(results[0]["context_id"], "1|Vitamin B6|Lung and bronchus cancer")
        self.assertEqual(len(receipts), 2)
        self.assertEqual(
            [receipt["scientific_result_accepted"] for receipt in receipts],
            [False, True],
        )
        row = next(item for item in costs["rows"] if item["exposure"] == "Vitamin B6")
        self.assertEqual(row["claude_r2_calls"], 2)
        self.assertEqual(row["claude_r2_cost_usd"], "0.3000000000")
        self.assertEqual(
            costs["invalid_or_unaccepted_receipts_retained_for_cost"], 1
        )

    def test_operator_can_revalidate_invalid_cache_without_gateway_call(self):
        context_id = "1|Vitamin B6|Lung and bronchus cancer"
        source_sha256 = "a" * 64
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            cache_dir = output / "model_response_cache" / "gemini_r3"
            cache_dir.mkdir(parents=True)
            key = review._work_unit_key(
                "gemini_r3", [context_id], source_sha256
            )
            cache_path = cache_dir / f"{key}_0001.json"
            review.save_json(
                cache_path,
                {
                    "validation_status": "invalid",
                    "validation_error": "old policy rejected this payload",
                    "output_text": '{"accepted":true}',
                },
            )

            def validator(payload):
                self.assertEqual(payload, {"accepted": True})
                return [{"context_id": context_id}]

            results = review._call_gateway_json(
                SimpleNamespace(),
                output_dir=output,
                stage="gemini_r3",
                model=review.GEMINI_R3_MODEL,
                system="system",
                prompt="prompt",
                context_ids=[context_id],
                exposure_weights={"Vitamin B6": 1},
                validator=validator,
                source_sha256=source_sha256,
                revalidate_invalid_cache=True,
            )
            cached = review.load_json(cache_path, {})
        self.assertEqual(results, [{"context_id": context_id}])
        self.assertEqual(cached["validation_status"], "valid")
        self.assertTrue(cached["scientific_result_accepted"])

    def test_jats_preformat_ocr_is_preserved_as_complete_body_text(self):
        ocr = "Historical full article OCR sentence. " * 220
        xml = (
            '<article><front><article-meta>'
            '<article-id pub-id-type="pmc">PMC123</article-id>'
            '<article-id pub-id-type="pmid">123</article-id>'
            '<title-group><article-title>Historical article</article-title></title-group>'
            '</article-meta></front><body><preformat>'
            + ocr
            + "</preformat></body></article>"
        ).encode("utf-8")
        validation, text = review._strict_jats_article(
            xml, expected_pmcid="PMC123", expected_pmid="123"
        )
        self.assertTrue(validation["valid"], validation)
        self.assertEqual(validation["body_paragraphs"], 0)
        self.assertEqual(validation["body_preformats"], 1)
        self.assertIn("Historical full article OCR sentence", text)

    def test_invalid_jats_and_html_fall_back_to_strict_official_pdf(self):
        full_text = ("Complete official PDF evidence. " * 220).rstrip() + "\n"
        pdf_bytes = b"%PDF-1.4\nstrict-test\n%%EOF"
        html_bytes = b"<html>official canonical PMC page</html>"
        transport = {
            "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
            "status": 200,
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "r1_pass_candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "123",
                            "pmcid": "PMC123",
                            "title": "Official title",
                            "doi": "10.1000/example",
                        }
                    ]
                },
            )
            with patch.object(
                review.monthly_evidence_update, "configure_entrez"
            ), patch.object(
                review.monthly_evidence_update,
                "fetch_pmc_full_text",
                return_value=b"<article>invalid JATS</article>",
            ), patch.object(
                review,
                "_official_http_get",
                return_value=(html_bytes, transport),
            ), patch.object(
                review,
                "validate_and_extract_pmc_html",
                side_effect=ValueError("not a complete article body"),
            ), patch.object(
                review,
                "_strict_official_pdf_source",
                return_value=(
                    full_text,
                    {"strict_pdf_validation": True},
                    pdf_bytes,
                    {"two_downloads_byte_identical": True},
                ),
            ) as pdf_source:
                text, receipt = review._verified_pmc_text(
                    output, "PMC123", "123"
                )
            paths = review._source_cache_paths(output, "PMC123")
            self.assertEqual(text, full_text)
            self.assertEqual(receipt["source_format"], "pmc_pdf")
            self.assertEqual(receipt["source_route"], "canonical_pmc_html_declared_pdf")
            self.assertEqual(paths["pdf"].read_bytes(), pdf_bytes)
            self.assertEqual(paths["pdf_source_html"].read_bytes(), html_bytes)
            self.assertEqual(paths["text"].read_text(), full_text)
            self.assertEqual(pdf_source.call_count, 1)

    def test_cached_html_requires_the_exact_format_specific_receipt(self):
        url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
        body = "Complete methods, results, and discussion evidence. " * 350
        html = f"""<html><head>
        <link rel="canonical" href="{url}">
        <meta name="citation_pmid" content="123">
        <meta name="citation_title" content="Complete PMC article">
        <meta name="citation_fulltext_html_url" content="{url}">
        </head><body><div class="pmc-article-section"
        data-article-db="pmc" data-article-id="PMC123">
        <main id="main-content"><article><section class="body main-article-body">
        <section id="methods"><h2>Methods</h2><p>{body}</p>
        <p>{body}</p><p>{body}</p></section>
        </section></article></main></div></body></html>""".encode()
        extracted, strict_receipt = review.validate_and_extract_pmc_html(
            html, expected_pmcid="PMC123", expected_pmid="123"
        )
        text = extracted.rstrip() + "\n"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(
                output / "r1_pass_candidates.json",
                {
                    "articles": [
                        {
                            "pmid": "123",
                            "pmcid": "PMC123",
                            "title": "Complete PMC article",
                            "doi": "",
                        }
                    ]
                },
            )
            receipt = review._unified_source_receipt(
                pmcid="PMC123",
                expected_pmid="123",
                source="Canonical official PMC article HTML",
                source_route="pmc_canonical_article_html",
                source_format="pmc_html",
                text=text,
                raw_bytes=html,
                strict_validation=strict_receipt,
                minimum_characters=5000,
                short_authorization=None,
            )
            paths = review._source_cache_paths(output, "PMC123")
            review._atomic_write_bytes(paths["html"], html)
            review._atomic_write_bytes(paths["text"], text.encode("utf-8"))
            review.save_json(paths["receipt"], receipt)
            self.assertEqual(
                review._verified_pmc_text(output, "PMC123", "123"),
                (text, receipt),
            )

            tampered = dict(receipt)
            nested = dict(strict_receipt)
            nested["body_characters"] += 1
            nested.pop("receipt_digest")
            nested["receipt_digest"] = review.stable_digest(nested)
            tampered["strict_source_validation"] = nested
            tampered = review._finalize_source_receipt(tampered)
            review.save_json(paths["receipt"], tampered)
            with self.assertRaisesRegex(
                review.OperationalProblem, "proof failed revalidation"
            ):
                review._verified_pmc_text(output, "PMC123", "123")

    def test_catalog_union_and_cost_file_have_exactly_one_row_per_exposure(self):
        exposures = review.catalog_exposures()
        expected = {name.strip() for path in review.CATALOG_PATHS
                    for name in json.loads(path.read_text())}
        self.assertEqual(set(exposures), expected)
        self.assertEqual(len(exposures), len(expected))
        self.assertNotIn("Diet pills", exposures)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cost_path = root / "ClaudeGeminiCost.txt"
            with patch.object(review, "COST_PATH", cost_path):
                review._write_cost_files(root / "output")
            rows = cost_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), len(expected))
        self.assertEqual([row.split("\t", 1)[0] for row in rows], exposures)
        self.assertTrue(all("claude_r2_calls=0" in row for row in rows))
        self.assertTrue(all("gemini_r3_calls=0" in row for row in rows))

    def test_accounting_tracks_new_catalog_entries_without_a_fixed_count(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            catalog = root / "catalog.json"
            catalog.write_text(json.dumps({"Coffee": {}, "Tea": {}}))
            cost_path = root / "cost.txt"
            with patch.object(review, "CATALOG_PATHS", [catalog]), patch.object(review, "COST_PATH", cost_path):
                review._write_cost_files(root / "output")
                self.assertEqual(len(cost_path.read_text().splitlines()), 2)
                catalog.write_text(json.dumps({"Coffee": {}, "Tea": {}, "New exposure": {}}))
                review._write_cost_files(root / "output")
                self.assertEqual(len(cost_path.read_text().splitlines()), 3)
                self.assertIn("New exposure\t", cost_path.read_text())
                catalog.write_text("{}")
                with self.assertRaisesRegex(RuntimeError, "empty"):
                    review.catalog_exposures()

    def test_prepare_resolves_all_four_decision_conflicts_by_precedence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                manifest = review.prepare_r1_lineage(root / "parallel")
            for filename in (
                "gateway_receipts.json",
                "screening_problem_ledger.json",
                "interrupted_gateway_attempts.json",
                "pubmed_metadata_resolution.json",
                "pubmed_metadata_resolution_receipts.json",
                "pubmed_metadata_resolution_problems.json",
            ):
                self.assertTrue((root / "parallel" / filename).is_file())
            candidates = json.loads(
                (root / "parallel" / "r1_pass_candidates.json").read_text()
            )
            source_deferrals = json.loads(
                (root / "parallel" / "r2_source_deferrals.json").read_text()
            )
            resolution_plan = json.loads(
                (root / "parallel" / "pubmed_metadata_resolution_plan.json").read_text()
            )
            resolution_summary = json.loads(
                (root / "parallel" / "pubmed_metadata_resolution_summary.json").read_text()
            )
        self.assertEqual(manifest["catalog_exposure_count"], 449)
        self.assertTrue(manifest["source_scope_union_matches_current_catalogs"])
        self.assertEqual(manifest["source_scope_union_exposures"], 449)
        self.assertEqual(len(manifest["exposure_dispositions"]), 449)
        self.assertEqual(
            sum(manifest["exposure_disposition_summary"].values()), 449
        )
        self.assertEqual(manifest["decision_conflict_count"], 4)
        self.assertEqual(manifest["superseded_source_decision_contexts"], 32)
        self.assertEqual(manifest["selected_contexts"], 106853)
        self.assertEqual(manifest["selected_pass"], 4859)
        self.assertEqual(manifest["ready_for_claude_r2"], 4824)
        self.assertEqual(manifest["decision_free_source_deferred"], 35)
        self.assertEqual(candidates["r1_pass_total"], 4859)
        self.assertEqual(candidates["candidate_contexts"], 4824)
        self.assertEqual(source_deferrals["decision_free_source_deferrals"], 35)
        self.assertEqual(
            {item["pmid"] for item in source_deferrals["deferrals"]},
            {
                "24308073",
                "35129907",
                "35671358",
                "35767665",
                "40310958",
                "40591754",
            },
        )
        missing_by_pmid = {
            pmid: {
                tuple(item["missing_source_fields"])
                for item in source_deferrals["deferrals"]
                if item["pmid"] == pmid
            }
            for pmid in {
                item["pmid"] for item in source_deferrals["deferrals"]
            }
        }
        self.assertEqual(
            missing_by_pmid["40310958"], {("title", "abstract", "mesh")}
        )
        self.assertEqual(
            missing_by_pmid["40591754"], {("title", "abstract", "mesh")}
        )
        for pmid in ("24308073", "35129907", "35671358", "35767665"):
            self.assertEqual(missing_by_pmid[pmid], {("title", "mesh")})
        self.assertEqual(resolution_plan["title_missing_contexts"], 35)
        self.assertEqual(
            resolution_plan["title_abstract_mesh_all_absent_contexts"], 6
        )
        self.assertEqual(
            resolution_plan["missing_source_field_context_counts"],
            {"abstract": 6, "mesh": 35, "title": 35},
        )
        self.assertEqual(resolution_summary["status"], "pending_title_resolution")
        self.assertEqual(
            resolution_summary["claude_r2_preflight_blocking_contexts"], 35
        )
        self.assertEqual(resolution_summary["attempted_pmids_this_invocation"], 0)
        resolutions = {
            item["context_id"]: (item["selected_source"], item["selected_decision"])
            for item in manifest["decision_conflicts"]
        }
        self.assertEqual(
            resolutions["11804682|Flaxseed|Lung and bronchus cancer"],
            ("all_history_through_2026-08-29", "FAIL"),
        )
        self.assertEqual(
            resolutions["23106213|Flaxseed|Lung and bronchus cancer"],
            ("all_history_through_2026-08-29", "PASS"),
        )
        self.assertEqual(
            resolutions["9542515|Oleic acid|Lung and bronchus cancer"],
            ("all_history_through_2026-08-29", "FAIL"),
        )

    def test_r2_prompt_article_payload_has_only_allowed_metadata(self):
        articles = [
            {
                "pmid": "1",
                "title": "Title",
                "abstract": "Abstract",
                "mesh": ["Term"],
                "authors": ["Must Not Be Sent"],
                "journal": "Must Not Be Sent",
                "candidate_contexts": [],
            }
        ]
        expected = {
            "1|Vitamin B6|Lung and bronchus cancer": {
                "pmid": "1",
                "exposure": "Vitamin B6",
                "cancer": "Lung and bronchus cancer",
            }
        }
        prompt = review._r2_prompt(articles, expected)
        payload = json.loads(prompt.split("ARTICLES:\n", 1)[1])
        self.assertEqual(
            set(payload[0]), {"pmid", "title", "abstract", "mesh", "contexts"}
        )
        self.assertNotIn("Must Not Be Sent", prompt)
        for category in (
            "never smoker",
            "previous smoker",
            "current smoker",
            "NA",
        ):
            self.assertIn(category, prompt)

    def test_offline_prepare_preserves_prior_titles_and_blocks_four_book_pmids(self):
        prior_records = {
            pmid: {
                "pmid": pmid,
                "status": "verified_usable",
                "metadata": {
                    "pmid": pmid,
                    "title": f"Verified BookTitle {pmid}",
                    "abstract": "",
                    "mesh": [],
                },
                "latest_receipt_id": f"receipt-{pmid}",
                "parser_version": review.PUBMED_METADATA_PARSER_VERSION,
                "attempt_count": 3,
            }
            for pmid in ("40310958", "40591754")
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(output / "pubmed_metadata_resolution.json", {
                "schema_version": 1,
                "records": prior_records,
            })
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                manifest = review.prepare_r1_lineage(output)
            candidates = review.load_json(output / "r1_pass_candidates.json", {})
            deferrals = review.load_json(output / "r2_source_deferrals.json", {})
            preserved = review.load_json(
                output / "pubmed_metadata_resolution.json", {}
            )["records"]
            summary = review.load_json(
                output / "pubmed_metadata_resolution_summary.json", {}
            )

        self.assertEqual(manifest["ready_for_claude_r2"], 4830)
        self.assertEqual(candidates["candidate_contexts"], 4830)
        self.assertEqual(deferrals["decision_free_source_deferrals"], 29)
        self.assertEqual(
            {item["pmid"] for item in deferrals["deferrals"]},
            {"24308073", "35129907", "35671358", "35767665"},
        )
        self.assertEqual(preserved, prior_records)
        self.assertEqual(summary["verified_usable_pmids"], 2)
        self.assertEqual(summary["claude_r2_preflight_blocking_contexts"], 29)
        self.assertEqual(summary["attempted_pmids_this_invocation"], 0)

    def test_official_pubmed_metadata_resolution_accepts_title_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            initial_deferrals = [
                {"context_id": "1|Vitamin B6|Lung and bronchus cancer", "pmid": "1"},
                {"context_id": "2|Vitamin B6|Lung and bronchus cancer", "pmid": "2"},
            ]
            review.save_json(output / "r2_source_deferrals.json", {
                "decision_free_source_deferrals": 2,
                "deferrals": initial_deferrals,
            })

            def fake_fetch(pmids):
                self.assertEqual(pmids, ["1", "2"])
                return {
                    "records": [
                        {
                            "pmid": "1", "pmcid": "", "title": "Verified title",
                            "abstract": "", "mesh": [],
                        },
                        {
                            "pmid": "2", "pmcid": "", "title": "",
                            "abstract": "Abstract alone is not a title.",
                            "mesh": ["Lung Neoplasms"],
                        },
                    ],
                    "raw_sha256": "a" * 64,
                    "response_bytes": 123,
                    "parser": "offline fake",
                }

            def fake_rebuild(target):
                records = review._metadata_resolution_packet(target).get("records") or {}
                remaining = [
                    item for item in initial_deferrals
                    if records.get(item["pmid"], {}).get("status") != "verified_usable"
                ]
                review.save_json(target / "r2_source_deferrals.json", {
                    "decision_free_source_deferrals": len(remaining),
                    "deferrals": remaining,
                })
                review.save_json(target / "r1_pass_candidates.json", {
                    "candidate_contexts": 2 - len(remaining), "articles": [],
                })

            with patch.object(review, "prepare_r1_lineage", side_effect=fake_rebuild):
                result = review.resolve_pubmed_metadata(
                    output, batch_size=10, fetcher=fake_fetch
                )
            resolution = json.loads(
                (output / "pubmed_metadata_resolution.json").read_text()
            )["records"]
            receipt = json.loads(
                (output / "pubmed_metadata_resolution_receipts.json").read_text()
            )["receipts"][0]

        self.assertEqual(resolution["1"]["status"], "verified_usable")
        self.assertEqual(resolution["1"]["metadata"]["abstract"], "")
        self.assertEqual(resolution["1"]["metadata"]["mesh"], [])
        self.assertEqual(resolution["2"]["status"], "verified_no_usable_record")
        self.assertEqual(
            resolution["2"]["metadata"]["abstract"],
            "Abstract alone is not a title.",
        )
        self.assertEqual(receipt["returned_pmids"], ["1", "2"])
        self.assertEqual(receipt["usable_pmids"], ["1"])
        self.assertEqual(receipt["title_usable_pmids"], ["1"])
        self.assertEqual(receipt["missing_requested_pmids"], [])
        self.assertEqual(result["verified_usable_pmids"], 1)
        self.assertEqual(result["remaining_decision_free_context_deferrals"], 1)

    def test_verified_title_merge_preserves_nonblank_local_optional_fields(self):
        merged = review._merge_verified_pubmed_metadata(
            {
                "pmid": "1",
                "title": "",
                "abstract": "Preserved local abstract",
                "mesh": ["Preserved MeSH"],
                "journal": "Local journal",
            },
            {
                "pmid": "1",
                "title": "Official BookTitle",
                "abstract": "",
                "mesh": [],
                "journal": "Official book",
            },
        )
        self.assertEqual(merged["title"], "Official BookTitle")
        self.assertEqual(merged["abstract"], "Preserved local abstract")
        self.assertEqual(merged["mesh"], ["Preserved MeSH"])
        self.assertEqual(merged["journal"], "Official book")

    def test_pending_title_resolution_blocks_claude_client_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(output / "r1_pass_candidates.json", {
                "candidate_contexts": 0,
                "articles": [],
            })
            review.save_json(output / "r1_pass_packet.json", {
                "input_digest": "a" * 64,
                "pass": 0,
                "results": [],
            })
            review.save_json(output / "r2_source_deferrals.json", {
                "decision_free_source_deferrals": 1,
                "deferrals": [{
                    "context_id": "1|Vitamin B6|Lung and bronchus cancer",
                    "pmid": "1",
                    "missing_source_fields": ["title", "mesh"],
                    "metadata_resolution_status": "not_attempted",
                }],
            })
            review.save_json(output / "pubmed_metadata_resolution.json", {
                "records": {},
            })
            with patch.object(review, "_configure_client") as configure:
                with self.assertRaises(review.OperationalProblem):
                    review.run_r2(output)
            configure.assert_not_called()

    def test_pubmed_book_record_uses_official_book_title_when_chapter_title_is_blank(self):
        parsed = review.monthly_evidence_update.book_article_record(
            {
                "BookDocument": {
                    "PMID": "40310958",
                    "ArticleTitle": "",
                    "Book": {
                        "BookTitle": (
                            "Osimertinib for adjuvant treatment of EGFR "
                            "mutation-positive non-small-cell lung cancer"
                        )
                    },
                },
                "PubmedBookData": {},
            }
        )
        self.assertEqual(
            parsed["title"],
            "Osimertinib for adjuvant treatment of EGFR mutation-positive "
            "non-small-cell lung cancer",
        )
        self.assertEqual(parsed["journal"], parsed["title"])

    def test_pubmed_metadata_resolution_rejects_identity_mismatch(self):
        with self.assertRaises(review.OperationalProblem):
            review._validated_pubmed_fetch(
                ["1"], {"records": [{"pmid": "2", "title": "Wrong identity"}]}
            )
        with self.assertRaises(review.OperationalProblem):
            review._validated_pubmed_fetch(
                ["1"], {"records": [
                    {"pmid": "1", "title": "First"},
                    {"pmid": "1", "title": "Duplicate"},
                ]}
            )

    def test_pubmed_metadata_operational_failure_is_retryable_not_excluded(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            deferrals = [{"context_id": "1|Vitamin B6|Lung and bronchus cancer", "pmid": "1"}]
            review.save_json(output / "r2_source_deferrals.json", {
                "decision_free_source_deferrals": 1, "deferrals": deferrals,
            })

            def failing_fetch(_pmids):
                raise RuntimeError("temporary official source failure")

            def fake_rebuild(target):
                review.save_json(target / "r2_source_deferrals.json", {
                    "decision_free_source_deferrals": 1, "deferrals": deferrals,
                })
                review.save_json(target / "r1_pass_candidates.json", {
                    "candidate_contexts": 0, "articles": [],
                })

            with patch.object(review, "prepare_r1_lineage", side_effect=fake_rebuild):
                review.resolve_pubmed_metadata(output, fetcher=failing_fetch)
            problem = json.loads(
                (output / "pubmed_metadata_resolution_problems.json").read_text()
            )
            receipt = json.loads(
                (output / "pubmed_metadata_resolution_receipts.json").read_text()
            )["receipts"][0]

        self.assertEqual(problem["unresolved_count"], 1)
        self.assertEqual(
            problem["unresolved"][0]["disposition"],
            "decision_free_retry_required_not_excluded",
        )
        self.assertEqual(receipt["status"], "operational_error")

    def test_credentials_are_read_only_from_authorized_metavir_repository(self):
        self.assertEqual(
            review.AUTHORIZED_CREDENTIAL_FILE,
            review.REPO_ROOT.parent / "MetaVir" / "mykey.env",
        )
        self.assertNotEqual(
            review.REPO_ROOT / "mykey.env", review.AUTHORIZED_CREDENTIAL_FILE
        )

    def test_parallel_r3_gate_ignores_ambiguity_alone_and_requires_pmcid(self):
        complete = dual_screening.normalize_and_apply_inversion(
            {
                "effect_size": 1.1,
                "effect_type": "RR",
                "ci_lower": 0.9,
                "ci_upper": 1.3,
                "p_value": 0.5,
                "total_n": 100,
                "cases": 10,
                "comparison_type": "Highest versus lowest",
                "comparison_direction": "higher_vs_lower",
                "comparison_group": "highest exposure",
                "reference_group": "lowest exposure",
                "needs_inversion": False,
                "exposure_classification_ambiguous": True,
            }
        )
        ambiguous_only = {
            "eligibility": "INCLUDE",
            "pmcid": "PMC1",
            "needs_full_text": True,
            "extraction": complete,
            "jbi": {"grade": "Moderate"},
        }
        result = review.apply_parallel_r3_gate(ambiguous_only)
        self.assertEqual(result["parallel_r3_gate_reasons"], [])
        self.assertFalse(result["needs_full_text"])
        self.assertFalse(result["full_text_eligible"])

        fair = {**ambiguous_only, "jbi": {"grade": "Fair"}}
        result = review.apply_parallel_r3_gate(fair)
        self.assertTrue(result["needs_full_text"])
        self.assertTrue(result["full_text_eligible"])

        missing_without_pmc = {
            **ambiguous_only,
            "pmcid": "",
            "extraction": {**complete, "p_value": None},
            "jbi": {"grade": "Moderate"},
        }
        result = review.apply_parallel_r3_gate(missing_without_pmc)
        self.assertTrue(result["needs_full_text"])
        self.assertFalse(result["full_text_eligible"])

    def test_wald_completion_precedes_parallel_gate(self):
        extraction = {
            "effect_size": 2.0,
            "effect_type": "RR",
            "ci_lower": 1.2,
            "ci_upper": 3.3,
            "p_value": None,
            "total_n": 100,
            "cases": 20,
            "comparison_type": "Highest versus lowest",
            "comparison_direction": "higher_vs_lower",
            "comparison_group": "highest exposure",
            "reference_group": "lowest exposure",
            "needs_inversion": False,
            "wald_inputs_same_estimate": True,
            "p_value_is_exact": False,
            "ci_confidence_level": 95,
        }
        derived_ci, derived_p = dual_screening.add_wald_derivations(extraction)
        self.assertFalse(derived_ci)
        self.assertTrue(derived_p)
        extraction = dual_screening.normalize_and_apply_inversion(extraction)
        item = {
            "eligibility": "INCLUDE",
            "pmcid": "PMC1",
            "extraction": extraction,
            "jbi": {"grade": "Moderate"},
        }
        self.assertEqual(review.r3_gate_reasons(item), [])

    def test_strict_pmc_source_binds_exact_ids_and_direct_substantive_body(self):
        paragraph = "A substantive full-text paragraph about the cohort estimate. " * 12
        xml = (
            "<article><front><article-meta>"
            '<article-id pub-id-type="pmc">123</article-id>'
            '<article-id pub-id-type="pmid">456</article-id>'
            "</article-meta></front><body>"
            f"<sec><title>Methods</title><p>{paragraph}</p>"
            f"<p>{paragraph}</p><p>{paragraph}</p></sec>"
            "</body></article>"
        ).encode()
        audit, text = review._strict_jats_article(
            xml,
            expected_pmcid="PMC123",
            expected_pmid="456",
        )
        self.assertTrue(audit["valid"])
        self.assertGreater(audit["body_characters"], 1000)
        self.assertIn("Methods", text)

        wrong_identity, _ = review._strict_jats_article(
            xml,
            expected_pmcid="PMC123",
            expected_pmid="999",
        )
        self.assertFalse(wrong_identity["valid"])
        self.assertEqual(wrong_identity["reason"], "pmid_identity_mismatch")

        nested = xml.replace(b"<body>", b"<wrapper><body>").replace(
            b"</body>", b"</body></wrapper>"
        )
        nested_audit, _ = review._strict_jats_article(
            nested,
            expected_pmcid="PMC123",
            expected_pmid="456",
        )
        self.assertFalse(nested_audit["valid"])
        self.assertEqual(
            nested_audit["reason"], "front_or_body_not_one_direct_article_child"
        )

    def test_operational_problem_is_not_written_as_exclusion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                review._record_problem(
                    output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    work_unit_key="unit",
                    context_ids=["1|Vitamin B6|Lung and bronchus cancer"],
                    error="gateway timeout Authorization: secret",
                )
                review.write_outputs_and_state(output, stopped_reason="test")
            exclusions = json.loads(
                (output / "exclusions.json").read_text(encoding="utf-8")
            )
            errors = json.loads(
                (output / "claude_r2_errors.json").read_text(encoding="utf-8")
            )
        self.assertEqual(exclusions["exclusions"], [])
        self.assertEqual(errors["unresolved_count"], 1)
        self.assertNotIn("secret", json.dumps(errors))

    def test_bounded_r2_fake_gateway_writes_separate_result_receipt_and_cost(self):
        class RawResponse:
            headers = {
                "x-request-id": "request-1",
                "x-litellm-response-cost": "0.25",
                "authorization": "must-not-be-saved",
            }

            def parse(self):
                payload = {
                    "results": [
                        {
                            "context_id": "1|Vitamin B6|Lung and bronchus cancer",
                            "eligibility": "EXCLUDE",
                            "exclusion_code": "S2-WRONG-OUTCOME",
                            "reason": "The report does not evaluate incident lung cancer.",
                            "extraction": None,
                            "jbi": None,
                        }
                    ]
                }
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=json.dumps(payload))
                        )
                    ],
                    usage=SimpleNamespace(
                        input_tokens=100,
                        output_tokens=20,
                        input_tokens_details=SimpleNamespace(cached_tokens=10),
                        output_tokens_details=SimpleNamespace(reasoning_tokens=5),
                    ),
                    model=review.CLAUDE_R2_MODEL,
                    _request_id="request-1",
                )

        class RawAPI:
            calls = []

            def create(self, **kwargs):
                self.calls.append(kwargs)
                return RawResponse()

        raw_api = RawAPI()
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=raw_api)
            )
        )
        candidates = {
            "schema_version": 1,
            "publication_date_end": review.PUBLICATION_DATE_END,
            "articles": [
                {
                    "pmid": "1",
                    "pmcid": "",
                    "title": "A non-incidence report",
                    "abstract": "This report has no incidence outcome.",
                    "mesh": [],
                    "candidate_contexts": [
                        {
                            "exposure": "Vitamin B6",
                            "cancer": "Lung and bronchus cancer",
                            "outcome": "Incidence",
                        }
                    ],
                }
            ],
        }
        first = {
            "input_digest": "first-digest",
            "pass": 1,
            "results": [
                {
                    "context_id": "1|Vitamin B6|Lung and bronchus cancer",
                    "pmid": "1",
                    "exposure": "Vitamin B6",
                    "cancer": "Lung and bronchus cancer",
                    "decision": "PASS",
                    "reason": "The context passed R1.",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            review.save_json(output / "r1_pass_candidates.json", candidates)
            review.save_json(output / "r1_pass_packet.json", first)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                packet = review.run_r2(
                    output,
                    batch_size=1,
                    workers=1,
                    max_units=1,
                    client=fake_client,
                )
                cost_rows = (root / "ClaudeGeminiCost.txt").read_text(
                    encoding="utf-8"
                ).splitlines()
            receipt = json.loads(
                (output / "gateway_receipts.json").read_text(encoding="utf-8")
            )
            exclusions = json.loads(
                (output / "claude_r2_exclusions.json").read_text(encoding="utf-8")
            )
        self.assertEqual(packet["status"], "complete")
        self.assertEqual(receipt["receipt_count"], 1)
        self.assertEqual(receipt["receipts"][0]["api_style"], "chat_completions")
        self.assertNotIn("authorization", receipt["receipts"][0]["safe_gateway_headers"])
        self.assertEqual(exclusions["exclusions"][0]["reason"], "The report does not evaluate incident lung cancer.")
        vitamin_b6 = next(row for row in cost_rows if row.startswith("Vitamin B6\t"))
        self.assertIn("claude_r2_input_tokens=100", vitamin_b6)
        self.assertIn("claude_r2_cost_usd=0.2500000000", vitamin_b6)
        self.assertEqual(len(raw_api.calls), 1)
        self.assertIn("messages", raw_api.calls[0])
        self.assertNotIn("response_format", raw_api.calls[0])
        self.assertNotIn("text", raw_api.calls[0])

    def test_invalid_cost_headers_are_unavailable_not_numeric(self):
        for raw in ("NaN", "Infinity", "-0.01", "not-a-number"):
            value, status = review._validated_gateway_cost(
                {"x-litellm-response-cost": raw}
            )
            self.assertIsNone(value)
            self.assertTrue(status.startswith("unavailable_"))
        self.assertEqual(
            review._validated_gateway_cost({"x-litellm-response-cost": "0.125"}),
            ("0.125", "validated_finite_nonnegative_gateway_header"),
        )

    def test_dispatch_is_worker_bounded_and_does_not_swallow_keyboard_interrupt(self):
        active_counts = []
        completed = []

        def process(unit):
            return str(unit), [{"context_id": str(unit)}]

        review._run_units(
            list(range(7)),
            process,
            lambda key, _results: completed.append(key),
            lambda _unit, error: self.fail(f"unexpected error: {error}"),
            workers=2,
            on_active=lambda values: active_counts.append(len(values)),
        )
        self.assertEqual(sorted(completed), [str(value) for value in range(7)])
        self.assertLessEqual(max(active_counts), 2)

        interrupted_active = []
        with self.assertRaises(KeyboardInterrupt):
            review._run_units(
                [1],
                lambda _unit: (_ for _ in ()).throw(KeyboardInterrupt()),
                lambda _key, _results: None,
                lambda _unit, _error: self.fail("KeyboardInterrupt was swallowed"),
                workers=1,
                on_active=lambda values: interrupted_active.append(list(values)),
            )
        self.assertEqual(interrupted_active[-1], [1])

    def test_live_active_dispatch_is_not_recovered(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            active = {
                "schema_version": 2,
                "stage": "claude_r2",
                "model": review.CLAUDE_R2_MODEL,
                "process_id": review.os.getpid(),
                "active_units": [
                    {
                        "context_ids": [
                            "1|Vitamin B6|Lung and bronchus cancer"
                        ],
                        "work_unit_key": "live-unit",
                    }
                ],
            }
            review.save_json(output / "active_dispatch.json", active)
            self.assertEqual(review._recover_interrupted_active_dispatch(output), 0)
            self.assertEqual(
                review.load_json(output / "active_dispatch.json", {}), active
            )

    def test_stale_active_context_already_checkpointed_is_not_unknown_billing(self):
        context_id = "1|Vitamin B6|Lung and bronchus cancer"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            review.save_json(
                output / "active_dispatch.json",
                {
                    "schema_version": 2,
                    "updated_at": "2026-09-02T01:00:00+08:00",
                    "stage": "claude_r2",
                    "model": review.CLAUDE_R2_MODEL,
                    "process_id": 99999999,
                    "active_units": [
                        {
                            "context_ids": [context_id],
                            "work_unit_key": "already-completed-unit",
                        }
                    ],
                },
            )
            review.save_json(
                output / "claude_r2_progress.json",
                {"results": [{"context_id": context_id}]},
            )
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                self.assertEqual(review._recover_interrupted_active_dispatch(output), 0)
            attempts = review.load_json(
                output / "interrupted_gateway_attempts.json", {}
            )
            self.assertEqual(attempts["attempt_count"], 0)
            self.assertFalse((output / "screening_problem_ledger.json").exists())
            self.assertEqual(
                review.load_json(output / "active_dispatch.json", {})["active_count"],
                0,
            )

    def test_interrupted_active_call_is_decision_free_billing_unknown_and_resolvable(self):
        context_id = "1|Vitamin B6|Lung and bronchus cancer"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            cost_path = root / "ClaudeGeminiCost.txt"
            review.save_json(
                output / "active_dispatch.json",
                {
                    "schema_version": 1,
                    "updated_at": "2026-09-02T01:00:00+08:00",
                    "stage": "claude_r2",
                    "model": review.CLAUDE_R2_MODEL,
                    "active_count": 1,
                    "active_units": [
                        {
                            "pmids": ["1"],
                            "context_ids": [context_id],
                            "work_unit_key": "original-unit",
                        }
                    ],
                },
            )
            with patch.object(review, "COST_PATH", cost_path):
                self.assertEqual(review._recover_interrupted_active_dispatch(output), 1)
                # A second recovery is a no-op after the active window is sealed.
                self.assertEqual(review._recover_interrupted_active_dispatch(output), 0)

            active = json.loads((output / "active_dispatch.json").read_text())
            attempts = json.loads(
                (output / "interrupted_gateway_attempts.json").read_text()
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text()
            )
            vitamin_b6 = next(
                row
                for row in cost_path.read_text().splitlines()
                if row.startswith("Vitamin B6\t")
            )
            self.assertEqual(active["active_count"], 0)
            self.assertEqual(attempts["attempt_count"], 1)
            self.assertEqual(
                attempts["attempts"][0]["scientific_disposition"],
                "none_decision_free_retry_required",
            )
            self.assertEqual(ledger["unresolved_count"], 1)
            self.assertEqual(
                ledger["unresolved"][0]["billing_status"],
                "unknown_after_process_interruption",
            )
            self.assertIn("claude_r2_input_tokens=NA", vitamin_b6)
            self.assertIn("claude_r2_usage_unavailable_calls=1", vitamin_b6)
            self.assertIn("claude_r2_cost_usd=NA", vitamin_b6)

            review._resolve_problems_by_completed_contexts(
                output,
                stage="claude_r2",
                completed_context_ids=[context_id],
            )
            resolved = json.loads(
                (output / "screening_problem_ledger.json").read_text()
            )
            self.assertEqual(resolved["unresolved_count"], 0)
            self.assertEqual(
                [event["event"] for event in resolved["events"]],
                ["unresolved", "resolved"],
            )
            # Resolution never erases the unknown-billing attempt receipt.
            self.assertEqual(
                json.loads(
                    (output / "interrupted_gateway_attempts.json").read_text()
                )["attempt_count"],
                1,
            )

    def test_problem_resolution_uses_completed_context_coverage_not_batch_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            contexts = [
                "1|Vitamin B6|Lung and bronchus cancer",
                "2|Vitamin B6|Lung and bronchus cancer",
            ]
            review._record_problem(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                work_unit_key="old-two-context-batch",
                context_ids=contexts,
                error="timeout",
            )
            review._resolve_problems_by_completed_contexts(
                output,
                stage="claude_r2",
                completed_context_ids=contexts,
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )
        self.assertEqual(ledger["unresolved_count"], 0)
        self.assertEqual(ledger["events"][-1]["event"], "resolved")

    def test_science_gate_without_pmcid_is_decision_free_source_deferral(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "parallel"
            output.mkdir()
            r1 = {"input_digest": "r1", "pass": 1}
            r2 = {
                "source_first_input_digest": "r1",
                "results": [
                    {
                        "context_id": "1|Vitamin B6|Lung and bronchus cancer",
                        "pmid": "1",
                        "pmcid": "",
                        "exposure": "Vitamin B6",
                        "cancer": "Lung and bronchus cancer",
                        "eligibility": "INCLUDE",
                        "needs_full_text": True,
                        "full_text_eligible": False,
                        "parallel_r3_gate_reasons": ["JBI remains Fair after Claude R2"],
                    }
                ],
            }
            review.save_json(output / "r1_pass_packet.json", r1)
            review.save_json(output / "claude_r2_results.json", r2)
            with patch.object(review, "COST_PATH", root / "ClaudeGeminiCost.txt"):
                state = review.write_outputs_and_state(
                    output, stopped_reason="test"
                )
            deferrals = json.loads(
                (output / "r3_source_deferrals.json").read_text(encoding="utf-8")
            )
        self.assertEqual(state["status"], "complete_with_decision_free_source_deferrals")
        self.assertEqual(state["gemini_r3_decision_free_no_pmcid_deferrals"], 1)
        self.assertEqual(deferrals["deferrals"][0]["disposition"], "decision_free_deferred_no_pmcid")

    def test_hard_budget_rejection_stops_after_active_worker_window(self):
        started = []
        completed = []
        errors = []
        barrier = review.threading.Barrier(2)

        def process(unit):
            started.append(unit)
            barrier.wait(timeout=2)
            if unit == 0:
                raise review.GatewayBudgetExceeded("429 budget_exceeded")
            review.time.sleep(0.05)
            return str(unit), [{"context_id": str(unit)}]

        review._run_units(
            list(range(8)),
            process,
            lambda key, _results: completed.append(key),
            lambda unit, error: errors.append((unit, error)),
            workers=2,
        )
        self.assertEqual(sorted(started), [0, 1])
        self.assertEqual(completed, ["1"])
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0][1], review.GatewayBudgetExceeded)

    def test_gateway_429_budget_is_pre_response_and_creates_no_receipt(self):
        class BudgetError(RuntimeError):
            status_code = 429

        class RawAPI:
            calls = 0

            def create(self, **_kwargs):
                self.calls += 1
                raise BudgetError("type=budget_exceeded code=429")

        raw_api = RawAPI()
        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=raw_api)
            )
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaises(review.GatewayBudgetExceeded):
                review._call_gateway_json(
                    client,
                    output_dir=output,
                    stage="claude_r2",
                    model=review.CLAUDE_R2_MODEL,
                    system="system",
                    prompt="prompt",
                    context_ids=["1|Vitamin B6|Lung and bronchus cancer"],
                    exposure_weights={"Vitamin B6": 1},
                    validator=lambda _payload: [],
                )
            self.assertFalse((output / "gateway_receipts.json").exists())
            self.assertEqual(
                list((output / "model_response_cache").rglob("*.json")), []
            )
        self.assertEqual(raw_api.calls, 1)

    def test_budget_failure_migration_exposes_explicit_restart_guard(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review._record_problem(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                work_unit_key="budget-unit",
                context_ids=["1|Vitamin B6|Lung and bronchus cancer"],
                error="Error code: 429 - type=budget_exceeded",
            )
            changed = review._migrate_budget_problem_classification(output)
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(
                    encoding="utf-8"
                )
            )
        self.assertEqual(changed, 2)
        self.assertEqual(
            ledger["unresolved"][0]["failure_type"],
            "infrastructure_budget_exhausted",
        )
        self.assertEqual(
            ledger["unresolved"][0]["billing_status"],
            "pre_response_gateway_rejection_no_model_output",
        )
        self.assertFalse(
            ledger["unresolved"][0]["scientific_disposition_created"]
        )
        self.assertTrue(
            review.parse_args(["--resume-after-budget-reset"]).resume_after_budget_reset
        )

    def test_budget_restart_guard_dispatches_no_model_call(self):
        context_id = "1|Vitamin B6|Lung and bronchus cancer"
        candidates = {
            "articles": [
                {
                    "pmid": "1",
                    "title": "Indexed title",
                    "abstract": "Abstract",
                    "mesh": [],
                    "candidate_contexts": [
                        {
                            "exposure": "Vitamin B6",
                            "cancer": "Lung and bronchus cancer",
                            "outcome": "Incidence",
                        }
                    ],
                }
            ]
        }
        first = {"input_digest": "first", "pass": 1}
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            review.save_json(output / "r1_pass_candidates.json", candidates)
            review.save_json(output / "r1_pass_packet.json", first)
            review._record_problem(
                output,
                stage="claude_r2",
                model=review.CLAUDE_R2_MODEL,
                work_unit_key="budget-unit",
                context_ids=[context_id],
                error="Error code: 429 - type=budget_exceeded",
            )
            with patch.object(
                review, "_assert_r2_metadata_preflight_complete"
            ), patch.object(
                review,
                "_configure_client",
                side_effect=AssertionError("budget guard must prevent configuration"),
            ) as configure, patch.object(
                review, "write_outputs_and_state", return_value={}
            ):
                packet = review.run_r2(output, batch_size=1, workers=1)
            configure.assert_not_called()
        self.assertEqual(packet["completed_contexts"], 0)
        self.assertTrue(packet["budget_restart_required"])
        self.assertEqual(
            packet["stopped_reason"],
            "r2_infrastructure_budget_exhausted_restart_required",
        )


if __name__ == "__main__":
    unittest.main()
