import copy
import hashlib
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import app as webapp
from scripts import dual_screening as screening
from scripts import monthly_evidence_update as monthly


def jbi_answers(yes=6, total=11):
    answers = {}
    for index in range(1, 14):
        if index > total:
            answers[f"q{index}"] = "NA"
        else:
            answers[f"q{index}"] = "Yes" if index <= yes else "No"
    return {"checklist_type": "cohort", "answers": answers}


def evidence_entry(excerpt, source="abstract", url="https://pubmed.ncbi.nlm.nih.gov/123/"):
    return {
        "excerpt": excerpt,
        "source": source,
        "url": url,
        "location": "Abstract results",
    }


def extraction(*, country="Sweden", cases=132, subtype="whole_food"):
    evidence = {field: None for field in screening.EVIDENCE_FIELDS}
    evidence.update(
        {
            "sample_size": evidence_entry("The cohort included 1,000 participants."),
            "cases": evidence_entry("During follow-up, 132 lung and bronchus cancers occurred."),
            "effect_size": evidence_entry("The adjusted hazard ratio was 0.82."),
            "confidence_interval": evidence_entry("The 95% confidence interval was 0.70 to 0.96."),
            "p_value": evidence_entry("The trend p value was 0.03."),
            "comparison": evidence_entry("Highest versus lowest tomato intake."),
            "design": evidence_entry("We conducted a prospective cohort study."),
            "timing": evidence_entry("Exposure was assessed before diagnosis."),
            "continent": evidence_entry("The study was conducted in Europe."),
            "ethnicity": evidence_entry("Participants were recruited in Sweden."),
            "exposure_measurement": evidence_entry("Diet was measured using a food-frequency questionnaire."),
        }
    )
    if cases is None:
        evidence["cases"] = None
    return {
        "effect_size": 0.82,
        "effect_type": "HR",
        "ci_lower": 0.70,
        "ci_upper": 0.96,
        "p_value": 0.03,
        "total_n": 1000,
        "cases": cases,
        "comparison_type": "Highest versus lowest",
        "comparison_direction": "higher_vs_lower",
        "comparison_group": "highest tomato intake",
        "reference_group": "lowest tomato intake",
        "unit": None,
        "scale": None,
        "adjusted_model": "multivariable adjusted model",
        "subgroup": None,
        "stratum": None,
        "standard_error": None,
        "design": "Prospective cohort",
        "timing": "Prediagnostic",
        "continent": "Europe",
        "country": country,
        "population": "Swedish adults" if country == "Sweden" else None,
        "gender": "Mixed",
        "smoking_status": "NA",
        "exposure_quantification": "highest versus lowest intake",
        "exposure_subtype": subtype,
        "exposure_measurement_type": "dietary_intake",
        "needs_inversion": False,
        "evidence": evidence,
        "additional_records": [],
    }


def full_text_extraction(*, cases=132):
    raw = extraction(cases=cases)
    url = "https://pmc.ncbi.nlm.nih.gov/articles/PMC123/"
    for entry in raw["evidence"].values():
        if isinstance(entry, dict):
            entry["source"] = "full_text"
            entry["url"] = url
    return raw


def complete_pmc_jats(*, pmcid="PMC123", pmid="123", extra_text=""):
    body = (
        "Main article methods and results describe the eligible cohort estimate. "
        * 100
    ) + extra_text
    nested = "NESTED RESPONSE MUST NOT BE SCREENED. " * 200
    return (
        "<pmc-articleset><article><front><article-meta>"
        f'<article-id pub-id-type="pmc">{pmcid}</article-id>'
        f'<article-id pub-id-type="pmid">{pmid}</article-id>'
        "<title-group><article-title>Main article title</article-title></title-group>"
        "</article-meta></front><body><sec><p>"
        f"{body}<sub-article><body><p>{nested}</p></body></sub-article>"
        "</p></sec></body></article></pmc-articleset>"
    ).encode("utf-8")


def verified_pmc_sources(output, *, pmcid="PMC123", pmid="123", extra_text=""):
    text, receipt = screening.persist_verified_pmc_source(
        output / "full_text",
        pmcid=pmcid,
        pmid=pmid,
        xml_bytes=complete_pmc_jats(
            pmcid=pmcid, pmid=pmid, extra_text=extra_text
        ),
    )
    return {
        pmcid: {
            "status": "full_text",
            "text": text,
            "error": "",
            "source_type": "pmc",
            "source_identifier": pmcid,
            "pmid": pmid,
            "context_id": "",
            "provenance_url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/",
            "authorized_access_basis": "",
            "text_file": f"full_text/{pmcid}.txt",
            "raw_xml_file": f"full_text/{pmcid}.xml",
            "receipt_file": f"full_text/{pmcid}.receipt.json",
            "receipt": receipt,
        }
    }


def candidate(title="Tomato intake and lung and bronchus cancer risk"):
    return {
        "schema_version": 1,
        "esearch_protocol_version": monthly.ESEARCH_PROTOCOL_VERSION,
        "esearch_audit": [],
        "redundant_parent_contexts_omitted": 0,
        "redundant_parent_context_omissions": [],
        "publication_date_start": "2026-07-01",
        "publication_date_end": "2026-07-31",
        "articles": [
            {
                "pmid": "123",
                "pmcid": "",
                "published_date": "2026-07-15",
                "title": title,
                "abstract": (
                    "A prospective study of tomato intake and incident lung and bronchus cancer. "
                    "We conducted a prospective cohort study. The cohort included 1,000 participants. "
                    "Diet was measured using a food-frequency questionnaire. Participants were recruited in Sweden. "
                    "Exposure was assessed before diagnosis. The study was conducted in Europe. "
                    "Highest versus lowest tomato intake. During follow-up, 132 lung and bronchus cancers occurred. "
                    "The adjusted hazard ratio was 0.82. The 95% confidence interval was 0.70 to 0.96. "
                    "The trend p value was 0.03."
                ),
                "mesh": ["Lung Neoplasms", "Solanum lycopersicum"],
                "authors": ["Example A"],
                "journal": "Example Journal",
                "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
                "candidate_contexts": [
                    {
                        "exposure": "Tomato",
                        "cancer": "Lung and bronchus cancer",
                        "outcome": "Incidence",
                    }
                ],
            }
        ],
    }


def full_text_context():
    candidates = candidate()
    expected = screening.expected_contexts(candidates)
    context_id = next(iter(expected))
    base = {
        key: value
        for key, value in expected[context_id].items()
        if not key.startswith("_") and key != "protocol_exclusion"
    }
    base.update(
        {
            "eligibility": "INCLUDE",
            "exclusion_code": None,
            "reason": "The article requires full-text review.",
            "missing_key_fields": [],
            "needs_full_text": True,
            "full_text_eligible": True,
            "extraction": screening._normalise_extraction(extraction()),
            "jbi": screening._strict_jbi(jbi_answers(yes=5)),
        }
    )
    return candidates, expected, context_id, base


def candidate_with_pmids(*pmids):
    packet = candidate()
    template = packet["articles"][0]
    packet["articles"] = []
    for pmid in pmids:
        article = copy.deepcopy(template)
        article["pmid"] = str(pmid)
        article["title"] = f"Tomato intake and lung and bronchus cancer risk {pmid}"
        article["pubmed_url"] = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        packet["articles"].append(article)
    return packet


def first_payload(pmid, decision="PASS"):
    return {
        "results": [
            {
                "context_id": f"{pmid}|Tomato|Lung and bronchus cancer",
                "decision": decision,
                "reason": "The article is relevant." if decision == "PASS" else "The article is not relevant.",
            }
        ]
    }


def second_exclude_payload(pmid):
    return {
        "results": [
            {
                "context_id": f"{pmid}|Tomato|Lung and bronchus cancer",
                "eligibility": "EXCLUDE",
                "exclusion_code": "S2-EXPOSURE-MISMATCH",
                "reason": "The requested exposure is not evaluated.",
                "extraction": None,
                "jbi": None,
            }
        ]
    }


def sealed_first_packet(candidates, track="chatgpt"):
    expected = screening.expected_contexts(candidates)
    results = screening.validate_first(
        {
            "results": [
                {
                    "context_id": cid,
                    "decision": "PASS",
                    "reason": "The article is potentially relevant.",
                }
                for cid in expected
            ]
        },
        expected,
    )
    model = (
        screening.CHATGPT_FIRST_MODEL
        if track == "chatgpt"
        else screening.DEEPSEEK_FIRST_MODEL
    )
    packet = {
        "created_at": screening.utc_now(),
        "track": track,
        "model": model,
        "protocol_version": screening.SCREENING_PROTOCOL_VERSION,
        "input_digest": screening.first_input_digest(candidates, model),
        "source_candidates": len(candidates.get("articles", [])),
        "source_contexts": len(expected),
        "pass": len(results),
        "fail": 0,
        "usage": screening.empty_usage(model),
        "results": results,
    }
    return screening.seal_stage_packet(
        packet,
        stage="first",
        model=model,
        results=results,
        expected_context_ids=expected,
    )


class FakeResponses:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        payload = self.payloads.pop(0)
        if isinstance(payload, BaseException):
            raise payload
        return SimpleNamespace(
            output_text=json.dumps(payload),
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )


class FakeCompletions:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        payload = self.payloads.pop(0)
        message = SimpleNamespace(content=json.dumps(payload))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message)],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=6),
        )


def runtimes(gpt_payloads, deepseek_payloads):
    gpt_api = FakeResponses(gpt_payloads)
    deepseek_api = FakeCompletions(deepseek_payloads)
    return (
        {
            "chatgpt": screening.TrackRuntime(
                "chatgpt",
                SimpleNamespace(responses=gpt_api),
                screening.CHATGPT_FIRST_MODEL,
                screening.CHATGPT_SECOND_MODEL,
                screening.CHATGPT_FULL_TEXT_MODEL,
                "responses",
            ),
            "deepseek": screening.TrackRuntime(
                "deepseek",
                SimpleNamespace(chat=SimpleNamespace(completions=deepseek_api)),
                screening.DEEPSEEK_FIRST_MODEL,
                screening.DEEPSEEK_SECOND_MODEL,
                screening.DEEPSEEK_FULL_TEXT_MODEL,
                "chat_completions",
            ),
        },
        gpt_api,
        deepseek_api,
    )


class DualScreeningTests(unittest.TestCase):
    def test_one_sentence_accepts_st_john_wort_abbreviation(self):
        reasons = (
            "The article evaluates St. John wort rather than the requested exposure.",
            "The article evaluates St. John's wort rather than the requested exposure.",
            "The article evaluates St. John’s wort rather than the requested exposure.",
        )
        for reason in reasons:
            with self.subTest(reason=reason):
                self.assertEqual(screening.one_sentence(reason), reason)

    def test_one_sentence_still_rejects_true_second_sentence_after_st_john_wort(self):
        reason = (
            "The article evaluates St. John's wort rather than the requested "
            "exposure. It is excluded from this context."
        )
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "multiple sentences"
        ):
            screening.one_sentence(reason)

    def test_one_sentence_accepts_vs_abbreviation(self):
        reason = "The cohort reported a risk estimate for Q5 vs. Q1 in lung cancer."
        self.assertEqual(screening.one_sentence(reason), reason)

    def test_one_sentence_accepts_uspstf_institutional_abbreviation(self):
        reason = (
            "This is a systematic review for the U.S. Preventive Services Task "
            "Force rather than an original human study."
        )
        self.assertEqual(screening.one_sentence(reason), reason)

    def test_one_sentence_still_rejects_sentence_after_uspstf_name(self):
        reason = (
            "This is a review for the U.S. Preventive Services Task Force. "
            "It is not an original human study."
        )
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "multiple sentences"
        ):
            screening.one_sentence(reason)

    def test_discovery_uses_core_and_explicit_downstream_terms(self):
        exposures = ["Tomato", "Ketogenic diet"]
        synonyms = {
            "Tomato": {"core": "tomato, tomatoes", "downstream": "lycopene, cis-lycopene"},
            "Ketogenic diet": {
                "core": "keto diet, modified Atkins diet",
                "downstream": "ketone bodies",
            },
        }

        def fake_load(path, _default):
            return exposures if path == monthly.EXPOSURES_FILE else synonyms

        with patch.object(monthly, "load_json", side_effect=fake_load):
            terms = monthly.exposure_terms()
        self.assertIn("lycopene", terms["Tomato"])
        self.assertIn("cis-lycopene", terms["Tomato"])
        self.assertIn("modified Atkins diet", terms["Ketogenic diet"])
        self.assertIn("ketone bodies", terms["Ketogenic diet"])

    def test_matching_window_discovery_reuses_immutable_candidates(self):
        original = candidate()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monthly.save_json(output / "candidates.json", original)
            with patch.object(
                monthly,
                "configure_entrez",
                side_effect=AssertionError("network discovery should not rerun"),
            ):
                reused = monthly.discover(
                    "2026-07-01", "2026-07-31", output
                )
            persisted = json.loads((output / "candidates.json").read_text())

        self.assertEqual(reused, original)
        self.assertEqual(persisted, original)

    def test_all_history_discovery_reuses_explicit_null_lower_bound(self):
        original = candidate()
        original["publication_date_start"] = None
        original["publication_date_end"] = "2026-06-30"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monthly.save_json(output / "candidates.json", original)
            with patch.object(
                monthly,
                "configure_entrez",
                side_effect=AssertionError("network discovery should not rerun"),
            ):
                reused = monthly.discover(None, "2026-06-30", output)

        self.assertIsNone(reused["publication_date_start"])
        self.assertEqual(reused["publication_date_end"], "2026-06-30")

    def test_all_history_esearch_uses_year_one_sentinel_to_make_maxdate_effective(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(monthly.Entrez, "esearch", return_value=FakeHandle()) as search,
            patch.object(monthly.Entrez, "read", return_value={"Count": "1", "IdList": ["123"]}),
        ):
            found = monthly.entrez_search("example query", None, "2026-06-30")

        self.assertEqual(found, ["123"])
        self.assertEqual(search.call_args.kwargs["mindate"], "0001/01/01")
        self.assertEqual(search.call_args.kwargs["maxdate"], "2026/06/30")
        self.assertEqual(search.call_args.kwargs["datetype"], "pdat")
        self.assertEqual(search.call_args.kwargs["retstart"], 0)

    def test_bounded_esearch_keeps_the_requested_lower_bound(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(monthly.Entrez, "esearch", return_value=FakeHandle()) as search,
            patch.object(monthly.Entrez, "read", return_value={"Count": "0", "IdList": []}),
        ):
            monthly.entrez_search("example query", "2026-07-01", "2026-07-31")

        self.assertEqual(search.call_args.kwargs["mindate"], "2026/07/01")
        self.assertEqual(search.call_args.kwargs["maxdate"], "2026/07/31")

    def test_esearch_recursively_splits_over_10000_and_audits_every_request(self):
        class FakeHandle:
            def __init__(self, record):
                self.record = record

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        records = {
            ("2026/07/01", "2026/07/02", 0): {
                "Count": "10001",
                "IdList": [str(value) for value in range(1, 5001)],
            },
            ("2026/07/01", "2026/07/01", 0): {
                "Count": "5000",
                "IdList": [str(value) for value in range(1, 5001)],
            },
            ("2026/07/02", "2026/07/02", 0): {
                "Count": "5001",
                "IdList": [str(value) for value in range(5001, 10001)],
            },
            ("2026/07/02", "2026/07/02", 5000): {
                "Count": "5001",
                "IdList": ["10001"],
            },
        }
        calls = []

        def fake_search(**kwargs):
            key = (kwargs["mindate"], kwargs["maxdate"], kwargs["retstart"])
            calls.append(key)
            return FakeHandle(records[key])

        with (
            patch.object(monthly.Entrez, "esearch", side_effect=fake_search),
            patch.object(monthly.Entrez, "read", side_effect=lambda handle: handle.record),
        ):
            found, request_count, audit = monthly.entrez_search(
                "example query", "2026-07-01", "2026-07-02", return_audit=True
            )

        self.assertEqual(len(calls), 4)
        self.assertEqual(request_count, 4)
        self.assertEqual(len(found), 10001)
        self.assertEqual(found[-1], "10001")
        self.assertTrue(audit["recursive_split_required"])
        leaves = [
            window for window in audit["recursive_windows"]
            if not window["split_required"]
        ]
        self.assertTrue(leaves)
        self.assertTrue(all(window["reported_count"] <= 10000 for window in leaves))
        self.assertTrue(
            all(window["reported_count"] == window["retrieved_count"] for window in leaves)
        )

    def test_esearch_rejects_single_day_over_10000(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(monthly.Entrez, "esearch", return_value=FakeHandle()),
            patch.object(
                monthly.Entrez,
                "read",
                return_value={"Count": "10001", "IdList": ["1"]},
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "single-day limit"):
                monthly.entrez_search(
                    "example query", "2026-07-01", "2026-07-01"
                )

    def test_efetch_rejects_omitted_requested_pmid(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(monthly.Entrez, "efetch", return_value=FakeHandle()),
            patch.object(
                monthly.Entrez,
                "read",
                return_value={"PubmedArticle": [], "PubmedBookArticle": []},
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "omitted requested PMID"):
                monthly.entrez_fetch(["123"])

    def test_all_history_date_filter_has_only_an_inclusive_upper_bound(self):
        self.assertTrue(monthly.date_overlaps_window("1850", None, "2026-06-30"))
        self.assertTrue(monthly.date_overlaps_window("2026-06-30", None, "2026-06-30"))
        self.assertFalse(monthly.date_overlaps_window("2026-07-01", None, "2026-06-30"))
        self.assertEqual(
            monthly.select_in_window_publication_date(
                {
                    "journal_publication_date": "2026-07-01",
                    "electronic_publication_date": "2026-06-30",
                },
                None,
                "2026-06-30",
            ),
            "2026-06-30",
        )

    def test_all_history_window_text_never_renders_none(self):
        self.assertEqual(
            monthly.publication_window_text(None, "2026-06-30"),
            "no lower publication-date limit through 2026-06-30",
        )
        self.assertEqual(
            monthly.publication_window_text("2026-07-01", "2026-07-31"),
            "2026-07-01 through 2026-07-31",
        )

    def test_all_history_cli_uses_a_separate_default_subdirectory(self):
        report_root = Path("/tmp/metavir-test-reports")
        with patch(
            "sys.argv",
            [
                "monthly_evidence_update.py",
                "--all-history-through",
                "2026-06-30",
                "--monthly-report-subdir",
                "--report-dir",
                str(report_root),
            ],
        ):
            args = monthly.parse_args()

        self.assertIsNone(args.start_date)
        self.assertEqual(args.end_date, "2026-06-30")
        self.assertEqual(
            args.output_dir,
            monthly.DATA_DIR / "monthly_updates" / "all_history_through_2026-06-30",
        )
        self.assertEqual(
            args.report_dir,
            report_root / "all_history_through_2026-06-30",
        )

    def test_all_history_cli_disallows_force(self):
        with patch(
            "sys.argv",
            [
                "monthly_evidence_update.py",
                "--all-history-through",
                "2026-06-30",
                "--force",
            ],
        ):
            with self.assertRaises(SystemExit):
                monthly.parse_args()

    def test_default_models_and_provider_specific_api_shapes(self):
        configured, gpt_api, deepseek_api = runtimes(
            [{"results": [{"context_id": "x", "decision": "PASS", "reason": "Relevant."}]}],
            [{"results": [{"context_id": "x", "decision": "PASS", "reason": "Relevant."}]}],
        )
        screening.call_json(
            configured["chatgpt"], "first", "system", "prompt", screening.empty_usage("gpt")
        )
        screening.call_json(
            configured["deepseek"], "first", "system", "prompt", screening.empty_usage("deepseek")
        )

        self.assertEqual(gpt_api.calls[0]["model"], "gpt-5.6-luna")
        self.assertIn("text", gpt_api.calls[0])
        self.assertEqual(gpt_api.calls[0]["text"]["format"]["type"], "json_schema")
        self.assertNotIn("messages", gpt_api.calls[0])
        self.assertEqual(deepseek_api.calls[0]["model"], "deepseek-v4-flash")
        self.assertEqual(deepseek_api.calls[0]["response_format"], {"type": "json_object"})
        self.assertIn("OUTPUT CONTRACT", deepseek_api.calls[0]["messages"][1]["content"])
        self.assertEqual(deepseek_api.calls[0]["max_tokens"], 8192)

    def test_tracks_share_cornell_gateway_but_keep_separate_clients(self):
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            return object()

        environment = {
            "CORNELL_API_KEY": "cornell-secret",
            "CORNELL_API_BASE_URL": "https://gateway.example/v1",
            "CHATGPT_API_KEY": "ignored-direct-gpt-secret",
            "DEEPSEEK_API_KEY": "ignored-direct-deepseek-secret",
            "CHATGPT_FIRST_SCREEN_MODEL": "ignored-first-model",
            "CHATGPT_SECOND_SCREEN_MODEL": "ignored-second-model",
            "CHATGPT_FULL_TEXT_MODEL": "ignored-full-text-model",
        }
        with patch.dict("os.environ", environment, clear=True):
            gpt = screening.configure_runtime("chatgpt", Path("/missing"), factory)
            deepseek = screening.configure_runtime("deepseek", Path("/missing"), factory)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["api_key"], "cornell-secret")
        self.assertEqual(calls[1]["api_key"], "cornell-secret")
        self.assertEqual(calls[0]["base_url"], "https://gateway.example/v1")
        self.assertEqual(calls[1]["base_url"], "https://gateway.example/v1")
        self.assertEqual(gpt.api_style, "responses")
        self.assertEqual(deepseek.api_style, "chat_completions")
        self.assertEqual(gpt.first_model, screening.CHATGPT_FIRST_MODEL)
        self.assertEqual(gpt.second_model, screening.CHATGPT_SECOND_MODEL)
        self.assertEqual(gpt.full_text_model, screening.CHATGPT_FULL_TEXT_MODEL)

    def test_cornell_gateway_credentials_are_required_for_both_tracks(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "CORNELL_API_KEY"):
                screening.configure_runtime("chatgpt", Path("/missing"), lambda **_: object())

        with patch.dict("os.environ", {"CORNELL_API_KEY": "secret"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "CORNELL_API_BASE_URL"):
                screening.configure_runtime("deepseek", Path("/missing"), lambda **_: object())

    def test_existing_mykey_aliases_configure_both_cornell_tracks(self):
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            return object()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mykey.env").write_text(
                'Cornell_API_Key = "local-cornell-secret"\n'
                'API_Base_URI = "https://gateway.example/v1"\n',
                encoding="utf-8",
            )
            with patch.dict("os.environ", {}, clear=True):
                screening.configure_runtime("chatgpt", root, factory)
                screening.configure_runtime("deepseek", root, factory)

        self.assertEqual([call["api_key"] for call in calls], [
            "local-cornell-secret",
            "local-cornell-secret",
        ])
        self.assertEqual([call["base_url"] for call in calls], [
            "https://gateway.example/v1",
            "https://gateway.example/v1",
        ])

    def test_explicit_screening_credentials_file_is_read_in_place(self):
        calls = []

        def factory(**kwargs):
            calls.append(kwargs)
            return object()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_file = root / "mykey.env"
            shared_file = root / "shared-screening.env"
            local_file.write_text(
                'Cornell_API_Key = "wrong-local-key"\n'
                'API_Base_URI = "https://wrong-local.example/v1"\n',
                encoding="utf-8",
            )
            shared_file.write_text(
                'Cornell_API_Key = "shared-cornell-secret"\n'
                'API_Base_URI = "https://gateway.example/v1"\n',
                encoding="utf-8",
            )
            with patch.dict(
                "os.environ",
                {"SCREENING_CREDENTIALS_FILE": str(shared_file)},
                clear=True,
            ):
                runtime = screening.configure_runtime("chatgpt", root, factory)

        self.assertEqual(calls[0]["api_key"], "shared-cornell-secret")
        self.assertEqual(calls[0]["base_url"], "https://gateway.example/v1")
        self.assertEqual(runtime.first_model, "gpt-5.6-luna")
        self.assertEqual(runtime.second_model, "gpt-5.6-sol")
        self.assertEqual(runtime.full_text_model, "gpt-5.6-luna")

    def test_missing_screening_credentials_override_fails_closed(self):
        with patch.dict(
            "os.environ",
            {"SCREENING_CREDENTIALS_FILE": "/missing/shared-screening.env"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "SCREENING_CREDENTIALS_FILE"):
                screening.configure_runtime(
                    "chatgpt", Path("/missing"), lambda **_: object()
                )

    def test_full_text_trigger_is_exact_and_moderate_can_pool(self):
        complete = screening._normalise_extraction(extraction())
        moderate = screening._strict_jbi(jbi_answers(yes=6))
        fair = screening._strict_jbi(jbi_answers(yes=5))
        incomplete = screening._normalise_extraction(extraction(cases=None))

        self.assertFalse(screening.needs_full_text(complete, moderate))
        self.assertTrue(screening.is_poolable(complete, moderate))
        self.assertTrue(screening.needs_full_text(complete, fair))
        self.assertFalse(screening.is_poolable(complete, fair))
        self.assertFalse(screening.needs_full_text(incomplete, moderate))

        missing_comparison = screening._normalise_extraction(extraction())
        missing_comparison["comparison_type"] = None
        self.assertFalse(screening.needs_full_text(missing_comparison, moderate))
        self.assertTrue(screening.is_poolable(missing_comparison, moderate))

    def test_p_value_domain_is_zero_exclusive_and_one_inclusive(self):
        complete = screening._normalise_extraction(extraction())
        one_raw = extraction()
        one_raw["p_value"] = 1
        one = screening._normalise_extraction(one_raw)
        moderate = screening._strict_jbi(jbi_answers(yes=6))
        self.assertNotIn(
            "p_value", screening.invalid_key_fields({**complete, "p_value": 0})
        )
        self.assertNotIn(
            "p_value", screening.invalid_key_fields(one)
        )
        self.assertFalse(
            screening.needs_full_text({**complete, "p_value": None}, moderate)
        )
        self.assertFalse(screening.needs_full_text(one, moderate))
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "greater than zero"
        ):
            screening._number_or_none(0, "p_value")
        self.assertEqual(screening._wald_p_value_input(1), 1)

    def test_round_two_smoking_status_is_canonical_or_na(self):
        self.assertEqual(
            screening._normalise_extraction(extraction())["smoking_status"], "NA"
        )
        for raw_value, expected in (
            ("never smokers", "never smoker"),
            ("former smokers", "previous smoker"),
            ("active smokers", "current smoker"),
        ):
            raw = extraction()
            raw["smoking_status"] = raw_value
            self.assertEqual(
                screening._normalise_extraction(raw)["smoking_status"], expected
            )
        raw = extraction()
        raw["smoking_status"] = "occasionally exposed"
        with self.assertRaisesRegex(
            screening.ScreeningValidationError, "smoking_status"
        ):
            screening._normalise_extraction(raw)

    def test_wald_ci_from_p_completes_key_evidence(self):
        raw = extraction()
        raw["ci_lower"] = None
        raw["ci_upper"] = None
        raw["evidence"]["confidence_interval"] = None
        raw["evidence"]["p_value"] = evidence_entry(
            "The two-sided Wald p value for the target estimate was 0.03."
        )

        normalized = screening._normalise_extraction(raw)
        moderate = screening._strict_jbi(jbi_answers(yes=6))

        self.assertLess(normalized["ci_lower"], normalized["effect_size"])
        self.assertGreater(normalized["ci_upper"], normalized["effect_size"])
        self.assertEqual(
            normalized["ci_method"], screening.WALD_CONFIDENCE_INTERVAL_METHOD
        )
        self.assertTrue(screening.is_poolable(normalized, moderate))

    def test_wald_p_value_from_ci_is_retained_with_provenance(self):
        raw = extraction()
        raw["p_value"] = None
        raw["evidence"]["p_value"] = None

        normalized = screening._normalise_extraction(raw)

        self.assertGreater(normalized["p_value"], 0)
        self.assertLess(normalized["p_value"], 1)
        self.assertEqual(
            normalized["p_value_method"], screening.WALD_P_VALUE_METHOD
        )

    def test_trend_p_cannot_supply_a_wald_ci(self):
        raw = extraction()
        raw["ci_lower"] = None
        raw["ci_upper"] = None
        raw["evidence"]["confidence_interval"] = None

        normalized = screening._normalise_extraction(raw)

        self.assertIsNone(normalized["ci_lower"])
        self.assertIsNone(normalized["ci_upper"])
        self.assertIsNone(normalized["ci_method"])

    def test_non_95_percent_ci_can_supply_assumed_wald_p_value(self):
        raw = extraction()
        raw["p_value"] = None
        raw["evidence"]["p_value"] = None
        raw["evidence"]["confidence_interval"] = evidence_entry(
            "The 90% confidence interval was 0.70 to 0.96."
        )

        normalized = screening._normalise_extraction(raw)

        self.assertIsNotNone(normalized["p_value"])
        self.assertEqual(normalized["p_value_method"], screening.WALD_P_VALUE_METHOD)

    def test_inequality_bounded_p_value_is_safely_normalized_to_missing(self):
        raw = extraction()
        raw["p_value"] = 0.05
        raw["p_value_relation"] = None
        raw["evidence"]["p_value"] = evidence_entry(
            "The reported target result was P < 0.05."
        )

        normalized = screening._normalise_extraction(raw)

        self.assertNotEqual(normalized["p_value"], 0.05)
        self.assertIsNone(normalized["p_value_relation"])
        self.assertIsNone(normalized["evidence"]["p_value"])
        self.assertEqual(normalized["p_value_method"], screening.WALD_P_VALUE_METHOD)
        self.assertNotIn("p_value", screening.missing_key_fields(normalized))

        raw_field_bound = extraction()
        raw_field_bound["p_value"] = "<0.05"
        raw_field_bound["evidence"]["p_value"] = evidence_entry(
            "The exact table entry was P = 0.05."
        )
        normalized_field_bound = screening._normalise_extraction(raw_field_bound)
        self.assertNotEqual(normalized_field_bound["p_value"], 0.05)
        self.assertIsNone(normalized_field_bound["p_value_relation"])
        self.assertIsNone(normalized_field_bound["evidence"]["p_value"])
        self.assertEqual(
            normalized_field_bound["p_value_method"], screening.WALD_P_VALUE_METHOD
        )

    def test_full_text_gate_recomputes_exact_pmcid_condition(self):
        moderate = screening._strict_jbi(jbi_answers(yes=6))
        complete = screening._normalise_extraction(extraction())
        ambiguous = copy.deepcopy(complete)
        ambiguous["total_n"] = None
        item = {
            "eligibility": "INCLUDE",
            "pmcid": "PMC123",
            "needs_full_text": False,
            "extraction": ambiguous,
            "jbi": moderate,
        }

        self.assertTrue(screening.full_text_gate(item))
        self.assertFalse(screening.full_text_gate({**item, "pmcid": ""}))
        self.assertFalse(
            screening.full_text_gate(
                {**item, "extraction": complete, "needs_full_text": True}
            )
        )
        self.assertFalse(
            screening.full_text_gate({**item, "eligibility": "EXCLUDE"})
        )

    def test_gate_eligible_pmc_retrieval_failure_is_retryable_without_model_call(self):
        item = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "pmid": "123",
            "pmcid": "PMC123",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "extraction": {
                **screening._normalise_extraction(extraction()),
                "total_n": None,
            },
            "jbi": screening._strict_jbi(jbi_answers(yes=6)),
        }
        runtime = screening.TrackRuntime(
            "chatgpt", None, screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL, screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaisesRegex(
                screening.UnresolvedScreeningProblems, "completed 0/1 contexts"
            ):
                screening.run_full_text_track(
                    output,
                    {"model": screening.CHATGPT_SECOND_MODEL, "results": [item]},
                    {"PMC123": {"status": "fetch_failed", "text": "", "error": "404"}},
                    runtime,
                )
            audit = json.loads(
                (output / "chatgpt_full_text_retrieval_failures.json").read_text()
            )
            source_problems = json.loads(
                (output / "chatgpt_full_text_source_problems.json").read_text()
            )
            progress = json.loads(
                (output / "chatgpt_full_text_review_progress.json").read_text()
            )
        self.assertEqual(audit["failures"][0]["source_key"], "PMC123")
        self.assertEqual(source_problems["ready_context_count"], 0)
        self.assertEqual(source_problems["source_unresolved_context_count"], 1)
        self.assertEqual(source_problems["scientific_decisions_for_source_unresolved"], 0)
        self.assertEqual(source_problems["model_calls_for_source_unresolved"], 0)
        self.assertTrue(source_problems["problems"][0]["retryable"])
        self.assertIsNone(source_problems["problems"][0]["scientific_decision"])
        self.assertIsNone(source_problems["problems"][0]["exclusion_code"])
        self.assertEqual(progress["results_by_context"], {})

    def test_partial_r3_exactly_partitions_sources_and_preserves_r2_smoking(self):
        _candidates, _expected, ready_cid, ready = full_text_context()
        ready["pmcid"] = "PMC123"
        unresolved = copy.deepcopy(ready)
        unresolved_cid = "456|Tomato|Lung and bronchus cancer"
        unresolved.update(
            {
                "context_id": unresolved_cid,
                "pmid": "456",
                "pmcid": "PMC456",
                "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/456/",
                "title": "Second eligible context",
            }
        )
        second_packet = {
            "model": screening.CHATGPT_SECOND_MODEL,
            "input_digest": "a" * 64,
            "packet_digest": "b" * 64,
            "results_digest": "c" * 64,
            "results": [ready, unresolved],
        }
        before_r2_digest = screening.digest_json(second_packet)
        recovered = full_text_extraction()
        recovered["p_value"] = "<0.05"
        recovered["evidence"]["p_value"] = evidence_entry(
            "The target estimate was reported with P < 0.05.",
            source="full_text",
            url="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
        )
        excerpts = " ".join(
            value["excerpt"]
            for value in recovered["evidence"].values()
            if isinstance(value, dict)
        )
        payload = {
            "results": [
                {
                    "context_id": ready_cid,
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": True,
                    "r2_estimate_identity_digest": screening.estimate_identity_digest(
                        ready["extraction"]
                    ),
                    "exclusion_code": None,
                    "reason": "The full text confirms the eligible cohort estimate.",
                    "extraction": recovered,
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        fake_api = FakeResponses([payload])
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            xml_safe_excerpts = (
                excerpts.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            sources = verified_pmc_sources(
                output, extra_text=xml_safe_excerpts
            )
            sources["PMC456"] = {
                "status": "fetch_failed",
                "text": "",
                "error": "ValueError: matched JATS article must have exactly one direct body",
                "source_type": "pmc",
                "source_identifier": "PMC456",
                "pmid": "456",
                "context_id": "",
                "provenance_url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC456/",
                "authorized_access_basis": "",
                "text_file": "full_text/PMC456.txt",
                "raw_xml_file": "full_text/PMC456.xml",
                "receipt_file": "full_text/PMC456.receipt.json",
                "receipt": {},
            }
            with self.assertRaisesRegex(
                screening.UnresolvedScreeningProblems, "completed 1/2 contexts"
            ):
                screening.run_full_text_track(
                    output, second_packet, sources, runtime
                )
            progress = json.loads(
                (output / "chatgpt_full_text_review_progress.json").read_text()
            )
            source_problems = json.loads(
                (output / "chatgpt_full_text_source_problems.json").read_text()
            )
            validated = screening.validate_full_text_packet_lineage(
                second_packet,
                progress,
                "chatgpt",
                screening.CHATGPT_FULL_TEXT_MODEL,
                sources=sources,
                progress=True,
            )

        self.assertEqual(before_r2_digest, screening.digest_json(second_packet))
        self.assertEqual(len(fake_api.calls), 1)
        self.assertEqual(progress["usage"]["calls"], 1)
        self.assertEqual(set(validated), {ready_cid})
        self.assertEqual(source_problems["ready_context_ids"], [ready_cid])
        self.assertEqual(
            source_problems["source_unresolved_context_ids"], [unresolved_cid]
        )
        self.assertEqual(source_problems["ready_context_count"], 1)
        self.assertEqual(source_problems["source_unresolved_context_count"], 1)
        self.assertEqual(source_problems["problems"][0]["r3_model_calls"], 0)
        self.assertTrue(source_problems["problems"][0]["retryable"])
        merged = validated[ready_cid]["extraction"]
        self.assertNotEqual(merged["p_value"], 0.05)
        self.assertIsNone(merged["p_value_relation"])
        self.assertNotIn("<", merged["evidence"]["p_value"]["excerpt"])
        self.assertEqual(merged["evidence"]["p_value"]["source"], "abstract")
        self.assertEqual(
            validated[ready_cid]["r3_model_result"]["extraction"]["p_value"],
            "<0.05",
        )
        self.assertEqual(
            merged["smoking_status"], ready["extraction"]["smoking_status"]
        )
        self.assertEqual(
            merged["smoking_status_source_stage"],
            ready["extraction"]["smoking_status_source_stage"],
        )
        self.assertEqual(
            merged["smoking_status_source_identity_digest"],
            ready["extraction"]["smoking_status_source_identity_digest"],
        )

    def test_bounded_p_checkpoint_migration_audit_is_narrow_and_idempotent(self):
        bounded_raw = {
            "r3_model_result": {
                "extraction": {
                    "p_value": "<0.05",
                    "evidence": {"p_value": {"excerpt": "P < 0.05"}},
                }
            }
        }
        exact_raw = {
            "r3_model_result": {
                "extraction": {
                    "p_value": 0.03,
                    "evidence": {"p_value": {"excerpt": "P = 0.03"}},
                }
            }
        }
        self.assertTrue(
            screening._raw_r3_has_inequality_bounded_p_value(bounded_raw)
        )
        self.assertFalse(
            screening._raw_r3_has_inequality_bounded_p_value(exact_raw)
        )

        raw_response = copy.deepcopy(bounded_raw["r3_model_result"])
        usage = screening.empty_usage(screening.CHATGPT_FULL_TEXT_MODEL)
        raw_digest = screening.digest_json(raw_response)
        usage_digest = screening.digest_json(usage)
        migration = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "raw_r3_model_result_digest": raw_digest,
            "prior_normalized_result_digest": "a" * 64,
            "reconstructed_result_digest": "b" * 64,
            "raw_r3_model_result_preserved": True,
            "additional_model_call_required": False,
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            screening._record_full_text_normalization_migrations(
                output,
                "chatgpt",
                screening.CHATGPT_FULL_TEXT_MODEL,
                [migration],
            )
            path = output / "chatgpt_full_text_normalization_migrations.json"
            first_bytes = path.read_bytes()
            screening._record_full_text_normalization_migrations(
                output,
                "chatgpt",
                screening.CHATGPT_FULL_TEXT_MODEL,
                [migration],
            )
            second_bytes = path.read_bytes()
            audit = json.loads(second_bytes)

        self.assertEqual(first_bytes, second_bytes)
        self.assertEqual(audit["migrations"], [{
            **migration,
            "first_recorded_at": audit["migrations"][0]["first_recorded_at"],
            "last_verified_at": audit["migrations"][0]["last_verified_at"],
        }])
        self.assertEqual(screening.digest_json(raw_response), raw_digest)
        self.assertEqual(screening.digest_json(usage), usage_digest)

    def test_wald_ci_is_not_inverted_from_a_p_value_inequality(self):
        for reported_p in (
            ">0.05", "<0.05", "<=0.01", ">=0.20", "p ≤ 0.01", "p ≥ 0.20"
        ):
            with self.subTest(reported_p=reported_p):
                raw = extraction()
                raw["ci_lower"] = None
                raw["ci_upper"] = None
                raw["p_value"] = reported_p
                raw["evidence"]["confidence_interval"] = None
                raw["evidence"]["p_value"] = evidence_entry(
                    f"The reported value was {reported_p}."
                )

                normalized = screening._normalise_extraction(raw)

                self.assertIsNone(normalized["ci_lower"])
                self.assertIsNone(normalized["ci_upper"])
                self.assertIsNone(
                    screening.wald_ratio_ci_from_effect_p(0.82, reported_p, "RR")
                )
        raw = extraction()
        raw["ci_lower"] = None
        raw["ci_upper"] = None
        raw["p_value"] = "<0.05"
        raw["evidence"]["confidence_interval"] = None
        raw["evidence"]["p_value"] = None

        normalized = screening._normalise_extraction(raw)
        self.assertIsNone(normalized["p_value"])
        self.assertIsNone(normalized["p_value_relation"])
        self.assertIsNone(normalized["ci_lower"])
        self.assertIsNone(normalized["ci_upper"])

    def test_manual_full_text_adjudications_are_conservative_and_validated(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        packet = {
            "schema_version": 1,
            "recorded_at": "2026-08-21T01:20:00+08:00",
            "adjudications": [
                {
                    "context_id": context_id,
                    "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                    "exclusion_code": None,
                    "reason": "The full text reports no poolable ratio estimate.",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary)
            (output_dir / screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME).write_text(
                json.dumps(packet), encoding="utf-8"
            )
            adjudications = screening.load_full_text_manual_adjudications(
                output_dir, {context_id: {"context_id": context_id}}
            )

        self.assertEqual(
            adjudications[context_id]["full_text_status"],
            "ELIGIBLE_NOT_POOLABLE",
        )

    def test_non_pmc_manual_adjudication_does_not_enter_luna_gate(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        context = {
            "context_id": context_id,
            "pmid": "123",
            "pmcid": "",
            "title": "Example",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "needs_full_text": True,
            "extraction": None,
            "jbi": None,
        }
        second_packet = {"results": [context]}
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=FakeResponses([])),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manual_dir = output / screening.FULL_TEXT_MANUAL_DIRECTORY
            manual_dir.mkdir()
            (manual_dir / "pmid-123.txt").write_text("full text " * 300, encoding="utf-8")
            (output / screening.FULL_TEXT_MANUAL_SOURCES_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "sources": [
                            {
                                "context_id": context_id,
                                "pmid": "123",
                                "text_file": "full_text_manual/pmid-123.txt",
                                "provenance_url": "https://doi.org/10.1000/example",
                                "authorized_access_basis": "other_documented_permission",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (output / screening.FULL_TEXT_MANUAL_ADJUDICATIONS_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "recorded_at": "2026-08-21T01:20:00+08:00",
                        "adjudications": [
                            {
                                "context_id": context_id,
                                "full_text_status": "ELIGIBLE_NOT_POOLABLE",
                                "exclusion_code": None,
                                "reason": "The full text reports no poolable ratio estimate.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sources, _ = screening.prepare_full_text_sources(
                output, [second_packet], lambda _: b"", lambda raw: raw.decode()
            )
            result = screening.run_full_text_track(
                output, second_packet, sources, runtime
            )

        self.assertEqual(result["manual_full_text_adjudications"], 0)
        self.assertEqual(result["results"], [])

    def test_unclear_comparison_direction_is_imputed_without_full_text(self):
        unclear = extraction()
        unclear["comparison_type"] = "unclear"
        unclear["comparison_direction"] = None
        unclear["evidence"]["comparison"] = evidence_entry(
            "The comparison direction was unclear."
        )
        normalized = screening._normalise_extraction(unclear)
        moderate = screening._strict_jbi(jbi_answers(yes=6))

        self.assertEqual(normalized["comparison_type"], "High versus low")
        self.assertTrue(normalized["direction_imputed"])
        self.assertNotIn("comparison_type", screening.missing_key_fields(normalized))
        self.assertFalse(screening.needs_full_text(normalized, moderate))

    def test_jbi_na_answers_cannot_inflate_quality(self):
        answers = {f"q{index}": "NA" for index in range(1, 14)}
        answers["q1"] = "Yes"
        rated = screening._strict_jbi(
            {"checklist_type": "cohort", "answers": answers}
        )
        self.assertEqual(rated["score_percent"], 9.1)
        self.assertEqual(rated["grade"], "Fair")

    def test_quantitative_validation_keeps_values_and_blanks_bad_excerpts(self):
        bad_number = extraction()
        bad_number["effect_size"] = "not ascertainable"
        with self.assertRaises(screening.ScreeningValidationError):
            screening._normalise_extraction(bad_number)

        candidates = candidate()
        expected = screening.expected_contexts(candidates)
        cid = next(iter(expected))
        unsupported = extraction()
        unsupported["evidence"]["effect_size"] = evidence_entry(
            "This sentence is not present in the supplied abstract."
        )
        result = screening.validate_second(
            {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The study reports an eligible estimate.",
                        "extraction": unsupported,
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            },
            expected,
        )[0]
        self.assertEqual(result["extraction"]["effect_size"], 0.82)
        self.assertIn(
            "adjusted hazard ratio was 0.82",
            result["extraction"]["evidence"]["effect_size"]["excerpt"],
        )

        wrong_url = extraction()
        wrong_url["evidence"]["effect_size"] = evidence_entry(
            "The adjusted hazard ratio was 0.82.",
            url="https://pubmed.ncbi.nlm.nih.gov/51234/",
        )
        with self.assertRaises(screening.ScreeningValidationError):
            screening.validate_second(
                {
                    "results": [
                        {
                            "context_id": cid,
                            "eligibility": "INCLUDE",
                            "exclusion_code": None,
                            "reason": "The study reports an eligible estimate.",
                            "extraction": wrong_url,
                            "jbi": jbi_answers(yes=6),
                        }
                    ]
                },
                expected,
            )

    def test_percent_effect_uses_relevant_text_without_printed_ratio(self):
        raw = extraction()
        raw.update(
            {
                "effect_size": 1.19,
                "effect_type": "percent higher risk",
                "ci_lower": None,
                "ci_upper": None,
                "p_value": None,
            }
        )
        raw["evidence"]["effect_size"] = evidence_entry(
            "Observed biopsies suggested a 19% higher risk of high-grade lung and bronchus cancer."
        )
        raw["evidence"]["confidence_interval"] = None
        raw["evidence"]["p_value"] = None
        source = (
            "Observed biopsies suggested a 19% higher risk of high-grade lung and bronchus cancer."
        )

        normalized = screening._normalise_extraction(
            raw,
            required_source="abstract",
            source_text=source,
            source_identifier="123",
        )

        self.assertEqual(normalized["effect_type"], "RR")
        self.assertEqual(normalized["effect_size"], 1.19)
        self.assertIn("19% higher risk", normalized["evidence"]["effect_size"]["excerpt"])

    def test_raw_percentage_effect_is_converted_to_ratio(self):
        for raw_value, label, statement, expected in (
            (91, "percent increase in risk", "Risk increased by 91%.", 1.91),
            (63, "63% higher risk", "Participants had a 63% higher risk.", 1.63),
            (37, "percent lower risk", "Participants had a 37% lower risk.", 0.63),
            (1.91, "percent increase in risk", "Risk increased by 91%.", 1.91),
        ):
            raw = extraction()
            raw.update(
                {
                    "effect_size": raw_value,
                    "effect_type": label,
                    "ci_lower": None,
                    "ci_upper": None,
                    "p_value": None,
                }
            )
            raw["evidence"]["effect_size"] = evidence_entry(statement)
            raw["evidence"]["confidence_interval"] = None
            raw["evidence"]["p_value"] = None

            normalized = screening._normalise_extraction(raw, source_text=statement)

            self.assertAlmostEqual(normalized["effect_size"], expected)

    def test_missing_audit_excerpts_and_qualitative_p_value_are_handled(self):
        raw = extraction()
        raw["p_value"] = "not statistically significant"
        raw["total_n"] = 398
        raw["cases"] = 133
        raw["evidence"]["sample_size"] = None
        raw["evidence"]["cases"] = None
        raw["evidence"]["design"] = evidence_entry("This quotation is not in the source.")
        raw["evidence"]["exposure_measurement"] = None

        normalized = screening._normalise_extraction(raw, source_text="No numerical sample statement.")

        self.assertGreater(normalized["p_value"], 0)
        self.assertEqual(
            normalized["p_value_method"], screening.WALD_P_VALUE_METHOD
        )
        self.assertEqual(normalized["total_n"], 398)
        self.assertEqual(normalized["cases"], 133)
        self.assertIsNone(normalized["evidence"]["sample_size"])
        self.assertEqual(normalized["evidence"]["design"]["excerpt"], "")

    def test_absolute_mean_difference_is_excluded_from_ratio_meta_analysis(self):
        candidates = candidate()
        expected = screening.expected_contexts(candidates)
        cid = next(iter(expected))
        raw = extraction()
        raw["effect_size"] = 0
        raw["effect_type"] = "absolute mean difference in serum concentration"

        result = screening.validate_second(
            {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The study reports a mean difference.",
                        "extraction": raw,
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            },
            expected,
        )[0]

        self.assertEqual(result["eligibility"], "EXCLUDE")
        self.assertEqual(result["exclusion_code"], "S2-NO-TARGET-ESTIMATE")
        self.assertIsNone(result["extraction"])

    def test_country_ethnicity_and_field_specific_evidence_are_saved(self):
        normalized = screening._normalise_extraction(extraction())
        self.assertEqual(normalized["ethnicity"], "White")
        self.assertEqual(normalized["ethnicity_basis"], "Country imputation: Sweden -> White")

        no_ethnicity_evidence = extraction()
        no_ethnicity_evidence["evidence"]["ethnicity"] = None
        ethnicity_na = screening._normalise_extraction(no_ethnicity_evidence)
        self.assertEqual(ethnicity_na["ethnicity"], "NA")
        self.assertEqual(ethnicity_na["ethnicity_supporting_text"], "NA")
        self.assertIn("no field-specific ethnicity evidence", ethnicity_na["ethnicity_basis"])

        china = screening.infer_ethnicity(
            {
                "country": "China",
                "population": "Chinese adults",
                "evidence": {"ethnicity": {"excerpt": "Participants in China"}},
            }
        )
        self.assertEqual(china[:2], ("Asian", "Country imputation: China -> Asian"))
        for country, expected in (
            ("Japan", "Asian"),
            ("Finland", "White"),
            ("Nigeria", "Black"),
            ("United States", "Mixed"),
        ):
            inferred = screening.infer_ethnicity(
                {
                    "country": country,
                    "population": None,
                    "evidence": {"ethnicity": {"excerpt": f"Participants in {country}"}},
                }
            )
            self.assertEqual(inferred[0], expected)
        explicit_white = screening.infer_ethnicity(
            {
                "country": "United States",
                "population": "Caucasian participants",
                "evidence": {"ethnicity": {"excerpt": "Caucasian participants"}},
            }
        )
        self.assertEqual(explicit_white[0], "White")
        mixed = screening.infer_ethnicity(
            {
                "country": "Sweden and China",
                "population": "Swedish and Chinese men",
                "evidence": {"ethnicity": {"excerpt": "Swedish and Chinese men"}},
            }
        )
        self.assertEqual(mixed[0], "Mixed")

        item = {
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "cancer": "Lung and bronchus cancer",
            "extraction": normalized,
            "jbi": screening._strict_jbi(jbi_answers(yes=6)),
        }
        row = monthly.study_row(item)
        self.assertEqual(row["PMCID"], "PMC123")
        self.assertEqual(row["Ethnicity"], "White")
        self.assertIn("1,000 participants", row["extraction_supporting_text"]["sample_size"])
        self.assertIn("0.70 to 0.96", row["extraction_supporting_text"]["confidence_interval"])
        self.assertEqual(row["exposure_subtype"], "whole_food")

    def test_numeric_evidence_excerpt_is_repaired_from_supplied_abstract(self):
        raw = extraction()
        raw["ci_upper"] = 0.97
        raw["evidence"]["confidence_interval"] = evidence_entry(
            "The adjusted hazard ratio was 0.82."
        )
        source_text = candidate()["articles"][0]["abstract"].replace("0.96", "0.97")

        normalized = screening._normalise_extraction(
            raw,
            required_source="abstract",
            source_text=source_text,
            source_identifier="123",
        )

        repaired = normalized["evidence"]["confidence_interval"]["excerpt"]
        self.assertIn("0.70 to 0.97", repaired)

    def test_hyphenated_confidence_interval_does_not_make_upper_bound_negative(self):
        for interval in ("0.70-0.97", "0.70--0.97", "0.70 -0.97"):
            self.assertEqual(
                screening._numbers_in_text(f"OR 0.82; 95% CI: {interval}"),
                [0.82, 95.0, 0.70, 0.97],
            )
        excerpt, components = screening._source_excerpt_for_numeric_field(
            "ci_upper",
            0.97,
            "Tomato products were associated with risk (OR 0.82; 95% CI: 0.70-0.97).",
            {"effect_size": 0.82, "ci_lower": 0.70},
        )
        self.assertIn("0.70-0.97", excerpt)
        self.assertEqual(components, ())

    def test_unusual_decimal_typography_is_normalized_for_matching(self):
        self.assertEqual(screening._numbers_in_text("HR 0·53; CI 0·34, 0·85"), [0.53, 0.34, 0.85])
        self.assertEqual(screening._numbers_in_text("CI 0. 46-0.99"), [0.46, 0.99])

    def test_spaced_thousands_are_recognized_as_one_sample_size(self):
        for text in (
            "We examined 142 251 men in the cohort.",
            "Using data from 27\u2009859 men, we emulated a target trial.",
        ):
            excerpt, components = screening._source_excerpt_for_numeric_field(
                "total_n",
                screening._numbers_in_text(text)[0],
                text,
            )
            self.assertTrue(excerpt)
            self.assertEqual(components, ())

    def test_total_sample_can_be_derived_from_reported_cases_and_controls(self):
        source_text = (
            "Cases (n = 193) were men with lung and bronchus cancer diagnosed in three hospitals, "
            "and controls (n = 197) were matched by age and county."
        )
        excerpt, components = screening._source_excerpt_for_numeric_field(
            "total_n",
            390,
            source_text,
            {"cases": 193},
        )
        self.assertIn("193", excerpt)
        self.assertIn("197", excerpt)
        self.assertEqual(components, (193.0, 197.0))

        evidence = evidence_entry("Cases (n = 193) were enrolled.")
        screening._require_numeric_support(
            "total_n",
            390,
            evidence,
            source_text=source_text,
            extraction={"cases": 193},
        )
        self.assertIn("193", evidence["excerpt"])
        self.assertIn("193 + 197 = 390", evidence["location"])

        original_location = evidence["location"]
        screening._require_numeric_support(
            "total_n",
            390,
            evidence,
            source_text=source_text,
            extraction={"cases": 193},
        )
        self.assertEqual(evidence["location"], original_location)

    def test_written_and_semantically_derived_sample_sizes_are_supported(self):
        for total_n, source_text, expected_components in (
            (60, "Sixty volunteers with HG-PIN were enrolled.", ()),
            (312, "A prospective case-control study included 156 pairs of cases and controls.", (156.0, 156.0)),
            (
                394,
                "The study included 197 cases and an equal number of matched controls.",
                (197.0, 197.0),
            ),
            (
                81,
                "A 1:2 matched case-control study included Twenty-seven cases of lung and bronchus cancer.",
                (27.0, 54.0),
            ),
        ):
            excerpt, components = screening._source_excerpt_for_numeric_field(
                "total_n",
                total_n,
                source_text,
            )
            self.assertTrue(excerpt)
            self.assertEqual(components, expected_components)

    def test_written_percentage_effect_is_derived_and_excerpt_is_retained(self):
        raw = extraction()
        raw["effect_size"] = 60
        raw["effect_type"] = "percent increase in risk"
        raw["ci_lower"] = 1.2
        raw["ci_upper"] = 2.0
        raw["evidence"]["effect_size"] = evidence_entry(
            "The increase in lung-cancer risk was sixty percent."
        )
        source_text = "The increase in lung-cancer risk was sixty percent."

        normalized = screening._normalise_extraction(
            raw,
            required_source="abstract",
            source_text=source_text,
            source_identifier="123",
        )

        self.assertEqual(normalized["effect_type"], "RR")
        self.assertAlmostEqual(normalized["effect_size"], 1.6)
        self.assertEqual(
            normalized["evidence"]["effect_size"]["excerpt"], source_text
        )

    def test_gender_smoking_and_dietary_quantifications_create_separate_rows(self):
        primary = extraction(cases=100)
        primary.update(
            {
                "gender": "men",
                "smoking_status": "never smokers",
                "exposure_quantification": "highest versus lowest quintile",
            }
        )
        additional = copy.deepcopy(primary)
        additional.update(
            {
                "effect_size": 1.18,
                "ci_lower": 1.02,
                "ci_upper": 1.36,
                "gender": "women",
                "smoking_status": "former smokers",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
            }
        )
        primary["additional_records"] = [additional]

        normalized = screening._normalise_extraction(primary)
        records = screening.extraction_records(normalized)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["gender"], "Male")
        self.assertEqual(records[0]["smoking_status"], "never smoker")
        self.assertEqual(records[1]["gender"], "Female")
        self.assertEqual(records[1]["smoking_status"], "previous smoker")

        item = {
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "cancer": "Lung and bronchus cancer",
            "extraction": normalized,
            "jbi": screening._strict_jbi(jbi_answers(yes=6)),
        }
        saved_items = monthly.poolable_study_items(item)
        rows = [monthly.study_row(value) for value in saved_items]
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["Gender"] for row in rows}, {"Male", "Female"})
        self.assertEqual(
            {row["Smoking Status"] for row in rows},
            {"never smoker", "previous smoker"},
        )
        self.assertEqual(len({row["Record ID"] for row in rows}), 2)
        self.assertEqual(
            [row["Primary Estimate"] for row in rows],
            [True, False],
        )

    def test_non_dietary_quantification_alone_does_not_create_duplicate_records(self):
        primary = extraction()
        primary["exposure_measurement_type"] = "human_biospecimen"
        primary["exposure_quantification"] = "per SD"
        additional = copy.deepcopy(primary)
        additional["exposure_quantification"] = "per doubling"
        primary["additional_records"] = [additional]

        with self.assertRaisesRegex(
            screening.ScreeningValidationError,
            "Each additional record must represent a distinct",
        ):
            screening._normalise_extraction(primary)

    def test_unrepresentable_duplicate_strata_are_conservatively_excluded(self):
        candidates = candidate()
        expected = screening.expected_contexts(candidates)
        cid = next(iter(expected))
        primary = extraction()
        primary["exposure_measurement_type"] = "human_biospecimen"
        primary["exposure_quantification"] = "per SD"
        additional = copy.deepcopy(primary)
        additional["exposure_quantification"] = "per doubling"
        primary["additional_records"] = [additional]

        result = screening.validate_second(
            {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The abstract reports two estimates.",
                        "extraction": primary,
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            },
            expected,
        )[0]

        self.assertEqual(result["eligibility"], "EXCLUDE")
        self.assertEqual(result["exclusion_code"], "S2-NO-TARGET-ESTIMATE")
        self.assertIn("cannot be represented as distinct", result["reason"])
        self.assertIsNone(result["extraction"])
        self.assertIsNone(result["jbi"])

    def test_p_trend_strings_never_retain_an_inequality_as_an_exact_p(self):
        for raw_value, expected_value, expected_relation in (
            (
                "Ptrend < .001",
                0.013781937533280069,
                None,
            ),
            ("p-trend=0.05", 0.05, None),
            ("P trend = 0.02", 0.02, None),
            ("0.03 (trend)", 0.03, None),
        ):
            with self.subTest(raw_value=raw_value):
                raw = extraction()
                raw["p_value"] = raw_value
                raw["evidence"]["p_value"] = evidence_entry(
                    f"The reported result was {raw_value}."
                )
                normalized = screening._normalise_extraction(raw)
                self.assertEqual(normalized["p_value"], expected_value)
                self.assertEqual(
                    normalized["p_value_relation"], expected_relation
                )
                if "<" in raw_value:
                    self.assertIsNone(normalized["evidence"]["p_value"])
                    self.assertEqual(
                        normalized["p_value_method"],
                        screening.WALD_P_VALUE_METHOD,
                    )

    def test_unsupported_target_effect_is_conservatively_excluded(self):
        candidates = candidate()
        expected = screening.expected_contexts(candidates)
        cid = next(iter(expected))
        for unsupported_label in (
            "SIR",
            "PAF (%)",
            "greater than 2-fold association",
        ):
            with self.subTest(effect_type=unsupported_label):
                raw = extraction()
                raw["effect_type"] = unsupported_label
                result = screening.validate_second(
                    {
                        "results": [
                            {
                                "context_id": cid,
                                "eligibility": "INCLUDE",
                                "exclusion_code": None,
                                "reason": "The abstract reports an association.",
                                "extraction": raw,
                                "jbi": jbi_answers(yes=6),
                            }
                        ]
                    },
                    expected,
                )[0]
                self.assertEqual(result["eligibility"], "EXCLUDE")
                self.assertEqual(
                    result["exclusion_code"], "S2-NO-TARGET-ESTIMATE"
                )
                self.assertIn(
                    "not a supported OR, RR, IRR, or HR", result["reason"]
                )
                self.assertIsNone(result["extraction"])
                self.assertIsNone(result["jbi"])

    def test_full_text_unsupported_effect_is_eligible_but_never_poolable(self):
        candidates, expected, cid, base = full_text_context()
        base["jbi"] = screening._strict_jbi(jbi_answers(yes=6))
        self.assertTrue(screening.is_poolable(base["extraction"], base["jbi"]))
        raw = full_text_extraction()
        raw["effect_type"] = "PAF"
        payload = {
            "results": [
                {
                    "context_id": cid,
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text reports a population attributable fraction.",
                    "extraction": raw,
                    "jbi": jbi_answers(yes=11),
                }
            ]
        }

        result = screening.validate_full_text(payload, {cid: base})[0]

        self.assertEqual(result["full_text_status"], "ELIGIBLE_NOT_POOLABLE")
        self.assertEqual(result["full_text_pooling_block"], "unsupported_effect_measure")
        self.assertTrue(result["full_text_validation_fallback"])
        self.assertIsNone(result["exclusion_code"])
        self.assertEqual(result["extraction"], base["extraction"])
        self.assertIsNot(result["extraction"], base["extraction"])
        self.assertEqual(result["jbi"]["grade"], "Good")
        self.assertNotEqual(result["jbi"], base["jbi"])

        first = screening.validate_first(
            {
                "results": [
                    {
                        "context_id": cid,
                        "decision": "PASS",
                        "reason": "The article is potentially relevant.",
                    }
                ]
            },
            expected,
        )
        finalized = screening.finalize_track(
            candidates,
            {"results": first},
            {"results": [base]},
            {"results": [result]},
            "chatgpt",
        )["results"][0]
        self.assertEqual(finalized["final_status"], "ELIGIBLE_NOT_POOLABLE")
        self.assertEqual(
            finalized["full_text_pooling_block"], "unsupported_effect_measure"
        )

    def test_full_text_noncoercible_values_fail_closed_when_enabled(self):
        _candidates, _expected, cid, base = full_text_context()
        duplicate = full_text_extraction()
        duplicate["additional_records"] = [copy.deepcopy(duplicate)]
        impossible_counts = full_text_extraction(cases=1200)
        impossible_counts["total_n"] = 1000
        missing_comparison_identity = full_text_extraction()
        missing_comparison_identity["reference_group"] = None
        for raw, expected_block in (
            (duplicate, "unrepresentable_full_text_strata"),
            (impossible_counts, "inconsistent_full_text_sample_counts"),
        ):
            payload = {
                "results": [
                    {
                        "context_id": cid,
                        "status": "INCLUDE",
                        "reaffirms_r2_estimate": False,
                        "r2_estimate_identity_digest": None,
                        "exclusion_code": None,
                        "reason": "The full text reports quantitative results.",
                        "extraction": raw,
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            }
            with self.subTest(expected_block=expected_block):
                with self.assertRaises(screening.ScreeningValidationError):
                    screening.validate_full_text(payload, {cid: base})
                result = screening.validate_full_text(
                    payload,
                    {cid: base},
                    allow_nonpoolable_fallback=True,
                )[0]
                self.assertEqual(
                    result["full_text_status"], "ELIGIBLE_NOT_POOLABLE"
                )
                self.assertEqual(result["full_text_pooling_block"], expected_block)
                self.assertEqual(result["extraction"], base["extraction"])

    def test_full_text_fallback_does_not_swallow_jbi_or_provenance_errors(self):
        _candidates, _expected, cid, base = full_text_context()
        malformed_jbi = {
            "results": [
                {
                    "context_id": cid,
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text reports quantitative results.",
                    "extraction": full_text_extraction(),
                    "jbi": {"checklist_type": "cohort", "answers": {}},
                }
            ]
        }
        wrong_provenance = full_text_extraction()
        for entry in wrong_provenance["evidence"].values():
            if isinstance(entry, dict):
                entry["url"] = "https://pmc.ncbi.nlm.nih.gov/articles/PMC999/"
        wrong_provenance_payload = {
            "results": [
                {
                    "context_id": cid,
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text reports quantitative results.",
                    "extraction": wrong_provenance,
                    "jbi": jbi_answers(yes=11),
                }
            ]
        }

        with self.assertRaises(screening.ScreeningValidationError):
            screening.validate_full_text(
                malformed_jbi,
                {cid: base},
                allow_nonpoolable_fallback=True,
            )
        with self.assertRaises(screening.ScreeningValidationError):
            screening.validate_full_text(
                wrong_provenance_payload,
                {cid: base},
                source_identifier="PMC123",
                source_url="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
                allow_nonpoolable_fallback=True,
            )

    def test_persistently_invalid_full_text_exclusion_falls_back_after_retry(self):
        _candidates, _expected, cid, base = full_text_context()
        base["pmcid"] = "PMC123"
        bad_payload = {
            "results": [
                {
                    "context_id": cid,
                    "status": "EXCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": "S2.6",
                    "reason": "The model proposed an opaque exclusion code.",
                    "extraction": None,
                    "jbi": None,
                }
            ]
        }
        fake_api = FakeResponses([bad_payload, bad_payload])
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            sources = verified_pmc_sources(output)
            packet = screening.run_full_text_track(
                output, {"results": [base]}, sources, runtime
            )

        result = packet["results"][0]
        self.assertEqual(len(fake_api.calls), 2)
        self.assertEqual(result["full_text_status"], "ELIGIBLE_NOT_POOLABLE")
        self.assertEqual(
            result["full_text_pooling_block"],
            "unsupported_full_text_exclusion_code",
        )
        self.assertIsNone(result["exclusion_code"])
        self.assertTrue(result["full_text_validation_fallback"])

    def test_full_text_genetic_interaction_code_alias_is_canonicalized(self):
        _candidates, _expected, cid, base = full_text_context()
        result = screening.validate_full_text(
            {
                "results": [
                    {
                        "context_id": cid,
                        "status": "EXCLUDE",
                        "reaffirms_r2_estimate": False,
                        "r2_estimate_identity_digest": None,
                        "exclusion_code": "S2-genetic-interaction",
                        "reason": "The full text reports only a genetic interaction.",
                        "extraction": None,
                        "jbi": None,
                    }
                ]
            },
            {cid: base},
        )[0]
        self.assertEqual(result["final_status"], "EXCLUDE")
        self.assertEqual(result["exclusion_code"], "S2-GENOTYPE-INTERACTION")

    def test_cases_can_be_derived_from_arm_specific_counts(self):
        source_text = "No difference in lung and bronchus cancer cases was observed: 5 of 49 versus 9 of 48."
        excerpt, components = screening._source_excerpt_for_numeric_field(
            "cases",
            14,
            source_text,
        )
        self.assertTrue(excerpt)
        self.assertEqual(components, (5.0, 9.0))

    def test_mr_and_genotype_interactions_receive_explicit_exclusion_codes(self):
        for title, expected_code in (
            ("Mendelian randomization of tomato and lung and bronchus cancer", "S2-MENDELIAN-RANDOMIZATION"),
            ("Two-sample MR of tomato and lung and bronchus cancer", "S2-MENDELIAN-RANDOMIZATION"),
            ("MR analysis of lycopene and lung and bronchus cancer", "S2-MENDELIAN-RANDOMIZATION"),
            ("An MR study of tomato intake", "S2-MENDELIAN-RANDOMIZATION"),
            ("Genetically predicted lycopene and lung and bronchus cancer", "S2-MENDELIAN-RANDOMIZATION"),
            ("Genetic variants as instrumental variables for lycopene", "S2-MENDELIAN-RANDOMIZATION"),
            ("Instrumental-variable analysis using SNPs", "S2-MENDELIAN-RANDOMIZATION"),
            ("Genotype-diet interaction and lung and bronchus cancer", "S2-GENOTYPE-INTERACTION"),
            ("Interaction between tomato intake and rs123 genotype", "S2-GENOTYPE-INTERACTION"),
            ("Effect modification by genotype in a tomato cohort", "S2-GENOTYPE-INTERACTION"),
            ("G×E analysis of diet and lung and bronchus cancer", "S2-GENOTYPE-INTERACTION"),
            ("Gene–diet interaction and lung and bronchus cancer", "S2-GENOTYPE-INTERACTION"),
            ("Association stratified according to GSTM1 genotype", "S2-GENOTYPE-INTERACTION"),
            ("The association differed by rs123 status", "S2-GENOTYPE-INTERACTION"),
            ("SNP modifies the tomato association", "S2-GENOTYPE-INTERACTION"),
            ("Gene by diet interaction and lung and bronchus cancer", "S2-GENOTYPE-INTERACTION"),
            ("G*E analysis of diet and lung and bronchus cancer", "S2-GENOTYPE-INTERACTION"),
        ):
            candidates = candidate(title)
            expected = screening.expected_contexts(candidates)
            cid = next(iter(expected))
            first = screening.validate_first(
                {"results": [{"context_id": cid, "decision": "FAIL", "reason": "Not relevant."}]},
                expected,
            )
            self.assertEqual(first[0]["decision"], "PASS")
            second = screening.validate_second(
                {
                    "results": [
                        {
                            "context_id": cid,
                            "eligibility": "INCLUDE",
                            "exclusion_code": None,
                            "reason": "Appears relevant.",
                            "extraction": None,
                            "jbi": None,
                        }
                    ]
                },
                expected,
            )
            self.assertEqual(second[0]["eligibility"], "EXCLUDE")
            self.assertEqual(second[0]["exclusion_code"], expected_code)
        for negative in (
            "MRI analysis of prostate tissue",
            "Instrumental-variable analysis of food prices and cancer incidence",
        ):
            self.assertIsNone(screening.protocol_exclusion(candidate(negative)["articles"][0]))

    def test_apply_guard_cannot_save_model_misclassified_genetic_evidence(self):
        final_item = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "pmid": "123",
            "track": "chatgpt",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "full_text_status": "INCLUDE_META",
            "final_status": "INCLUDE_META",
            "reason": "The model marked this record eligible.",
            "extraction": {"exposure_subtype": "whole_food"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            cache = Path(temporary) / "cache"
            monthly.save_json(
                output / "final_screening.json",
                {"canonical_track": "chatgpt", "results": [final_item]},
            )
            monthly.save_json(
                output / "candidates.json",
                candidate("Two-sample MR of tomato and lung and bronchus cancer"),
            )
            with patch.object(monthly, "CACHE_DIR", cache):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Incomplete chatgpt screening packets",
                ):
                    monthly.apply_to_saved_results(output)
            unchanged = json.loads((output / "final_screening.json").read_text())

        self.assertEqual(unchanged["results"][0], final_item)
        self.assertFalse(cache.exists())
        self.assertFalse((output / "protocol_guard_exclusions.json").exists())

    def test_misclassified_mr_is_excluded_consistently_from_every_final_artifact(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        first_payload = {
            "results": [
                {
                    "context_id": cid,
                    "decision": "PASS",
                    "reason": "The report appears relevant to lung and bronchus cancer risk.",
                }
            ]
        }
        mistaken_include = {
            "results": [
                {
                    "context_id": cid,
                    "eligibility": "INCLUDE",
                    "exclusion_code": None,
                    "reason": "The model mistakenly considered the estimate eligible.",
                    "extraction": extraction(),
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        configured, _, _ = runtimes(
            [first_payload, mistaken_include],
            [first_payload, mistaken_include],
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(
                output / "candidates.json",
                candidate("Two-sample MR of tomato and lung and bronchus cancer"),
            )
            monthly.first_screen(output, runtimes=configured)
            monthly.second_screen(output, runtimes=configured)
            monthly.full_text_review(output, runtimes=configured)
            canonical = monthly.finalize_evidence(output, reports)

            for filename in (
                "chatgpt_final_screening.json",
                "deepseek_final_screening.json",
                "final_screening.json",
            ):
                packet = json.loads((output / filename).read_text())
                self.assertEqual(packet["results"][0]["final_status"], "EXCLUDE", filename)
                self.assertEqual(
                    packet["results"][0]["exclusion_code"],
                    "S2-MENDELIAN-RANDOMIZATION",
                    filename,
                )

            exclusions = json.loads((output / "exclusions.json").read_text())
            self.assertEqual(exclusions["records"][0]["pmid"], "123")
            self.assertEqual(
                exclusions["records"][0]["exclusion_code"],
                "S2-MENDELIAN-RANDOMIZATION",
            )
            discrepancy = json.loads((output / "discrepancies.json").read_text())
            self.assertEqual(
                discrepancy["track_final_status_counts"],
                {"chatgpt": {"EXCLUDE": 1}, "deepseek": {"EXCLUDE": 1}},
            )
            self.assertEqual(discrepancy["discrepancy_count"], 0)
            study_report = (reports / "newStudies.txt").read_text()
            exclusion_report = (reports / "newStudyExclusions.txt").read_text()
            discrepancy_report = (reports / "modelDiscrepancies.txt").read_text()

            self.assertEqual(canonical["results"][0]["screen_layer"], "deterministic_protocol")
            self.assertIn("Final status: EXCLUDE", study_report)
            self.assertIn("S2-MENDELIAN-RANDOMIZATION", exclusion_report)
            self.assertIn('ChatGPT final-status counts: {"EXCLUDE": 1}', discrepancy_report)
            self.assertIn('DeepSeek final-status counts: {"EXCLUDE": 1}', discrepancy_report)
            self.assertNotIn("Final status: INCLUDE_META", study_report)
            self.assertNotIn('"INCLUDE_META": 1', discrepancy_report)
            self.assertFalse((output / "applied_changes.json").exists())

    def test_mocked_dual_workflow_is_independent_and_chatgpt_is_canonical(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        gpt_payloads = [
            {"results": [{"context_id": cid, "decision": "PASS", "reason": "The study is relevant."}]},
            {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "INCLUDE",
                        "exclusion_code": None,
                        "reason": "The cohort evaluates incident lung and bronchus cancer.",
                        "extraction": extraction(),
                        "jbi": jbi_answers(yes=6),
                    }
                ]
            },
        ]
        deepseek_payloads = [
            {"results": [{"context_id": cid, "decision": "PASS", "reason": "The study is relevant."}]},
            {
                "results": [
                    {
                        "context_id": cid,
                        "eligibility": "EXCLUDE",
                        "exclusion_code": "S2-EXPOSURE-MISMATCH",
                        "reason": "The requested exposure is incidental.",
                        "extraction": None,
                        "jbi": None,
                    }
                ]
            },
        ]
        configured, gpt_api, deepseek_api = runtimes(gpt_payloads, deepseek_payloads)
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.first_screen(output, runtimes=configured)
            monthly.second_screen(output, runtimes=configured)
            monthly.full_text_review(output, runtimes=configured)
            canonical = monthly.finalize_evidence(output, reports)

            self.assertEqual(canonical["canonical_track"], "chatgpt")
            self.assertEqual(canonical["results"][0]["final_status"], "INCLUDE_META")
            deep_final = json.loads((output / "deepseek_final_screening.json").read_text())
            self.assertEqual(deep_final["results"][0]["final_status"], "EXCLUDE")
            discrepancy = json.loads((output / "discrepancies.json").read_text())
            self.assertEqual(discrepancy["discrepancy_count"], 1)
            self.assertTrue((reports / "modelDiscrepancies.txt").is_file())
            self.assertEqual(len(gpt_api.calls), 2)
            self.assertEqual(len(deepseek_api.calls), 2)

    def test_finalize_fails_closed_on_packet_lineage_or_header_tampering(self):
        candidates = {
            "schema_version": 1,
            "publication_date_start": "2026-07-01",
            "publication_date_end": "2026-07-31",
            "articles": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(output / "candidates.json", candidates)
            monthly.first_screen(output)
            monthly.second_screen(output)
            monthly.full_text_review(output)
            originals = {
                stage: json.loads((output / f"chatgpt_{stage}.json").read_text())
                for stage in ("first_screen", "second_screen", "full_text_review")
            }
            cases = (
                ("first_screen", lambda packet: packet.update(track="deepseek"), "track"),
                ("first_screen", lambda packet: packet.update(model="substituted-model"), "model"),
                ("first_screen", lambda packet: packet.update(protocol_version=0), "protocol_version"),
                ("first_screen", lambda packet: packet.update(input_digest="0" * 64), "candidates.json"),
                (
                    "second_screen",
                    lambda packet: packet.update(source_first_input_digest="0" * 64),
                    "current first-screen digest",
                ),
                (
                    "second_screen",
                    lambda packet: packet.update(
                        results=[
                            {
                                "context_id": "unexpected",
                                "eligibility": "EXCLUDE",
                            }
                        ]
                    ),
                    "context lineage mismatch",
                ),
                (
                    "full_text_review",
                    lambda packet: packet.update(source_second_model="substituted-model"),
                    "current second-screen model",
                ),
                (
                    "full_text_review",
                    lambda packet: packet.update(input_digest="0" * 64),
                    "source lineage",
                ),
            )
            for stage, mutate, error in cases:
                with self.subTest(stage=stage, error=error):
                    changed = copy.deepcopy(originals[stage])
                    mutate(changed)
                    monthly.save_json(output / f"chatgpt_{stage}.json", changed)
                    with self.assertRaisesRegex(screening.ScreeningValidationError, error):
                        monthly.finalize_evidence(output, reports)
                    monthly.save_json(
                        output / f"chatgpt_{stage}.json",
                        originals[stage],
                    )

            final = monthly.finalize_evidence(output, reports)

        self.assertEqual(final["results"], [])
        self.assertEqual(
            set(final["screening_input_digests"]),
            {"first", "second", "full_text"},
        )

    def test_substituted_packet_models_are_rejected_before_finalize_or_cache_write(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        first_payload = {
            "results": [
                {"context_id": cid, "decision": "PASS", "reason": "The study is relevant."}
            ]
        }
        second_payload = {
            "results": [
                {
                    "context_id": cid,
                    "eligibility": "INCLUDE",
                    "exclusion_code": None,
                    "reason": "The cohort evaluates incident lung and bronchus cancer.",
                    "extraction": extraction(),
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        model_names = {
            "CHATGPT_FIRST_SCREEN_MODEL": "chatgpt-first-deployment",
            "CHATGPT_SECOND_SCREEN_MODEL": "chatgpt-second-deployment",
            "CHATGPT_FULL_TEXT_MODEL": "chatgpt-full-deployment",
            "DEEPSEEK_FIRST_SCREEN_MODEL": "deepseek-first-deployment",
            "DEEPSEEK_SECOND_SCREEN_MODEL": "deepseek-second-deployment",
            "DEEPSEEK_FULL_TEXT_MODEL": "deepseek-full-deployment",
        }
        gpt_api = FakeResponses([first_payload, second_payload])
        deepseek_api = FakeCompletions([first_payload, second_payload])
        configured = {
            "chatgpt": screening.TrackRuntime(
                "chatgpt",
                SimpleNamespace(responses=gpt_api),
                model_names["CHATGPT_FIRST_SCREEN_MODEL"],
                model_names["CHATGPT_SECOND_SCREEN_MODEL"],
                model_names["CHATGPT_FULL_TEXT_MODEL"],
                "responses",
            ),
            "deepseek": screening.TrackRuntime(
                "deepseek",
                SimpleNamespace(chat=SimpleNamespace(completions=deepseek_api)),
                model_names["DEEPSEEK_FIRST_SCREEN_MODEL"],
                model_names["DEEPSEEK_SECOND_SCREEN_MODEL"],
                model_names["DEEPSEEK_FULL_TEXT_MODEL"],
                "chat_completions",
            ),
        }

        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            "os.environ", model_names, clear=False
        ):
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            cache_dir = Path(temporary) / "cache"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.first_screen(output, runtimes=configured)
            monthly.second_screen(output, runtimes=configured)
            monthly.full_text_review(output, runtimes=configured)
            with self.assertRaisesRegex(
                screening.ScreeningValidationError,
                "uses model 'chatgpt-first-deployment'",
            ):
                monthly.finalize_evidence(output, reports)
            expected_chatgpt_models = {
                "first": model_names["CHATGPT_FIRST_SCREEN_MODEL"],
                "second": model_names["CHATGPT_SECOND_SCREEN_MODEL"],
                "full_text": model_names["CHATGPT_FULL_TEXT_MODEL"],
            }
            packet_models = {
                "first": monthly.load_json(output / "chatgpt_first_screen.json", {})["model"],
                "second": monthly.load_json(output / "chatgpt_second_screen.json", {})["model"],
                "full_text": monthly.load_json(output / "chatgpt_full_text_review.json", {})["model"],
            }
            self.assertEqual(packet_models, expected_chatgpt_models)
            self.assertFalse((output / "final_screening.json").exists())
            self.assertFalse(cache_dir.exists())

    def test_discrepancy_audit_covers_direction_jbi_and_evidence(self):
        gpt_extraction = screening._normalise_extraction(extraction())
        deep_extraction = json.loads(json.dumps(gpt_extraction))
        deep_extraction["comparison_type"] = "Per serving"
        deep_extraction["needs_inversion"] = True
        deep_extraction["p_value"] = 0.01
        deep_extraction["design"] = "Nested case-control"
        deep_extraction["country"] = "China"
        deep_extraction["evidence"]["comparison"]["excerpt"] = "Per serving tomato intake."
        gpt_jbi = screening._strict_jbi(jbi_answers(yes=6))
        deep_jbi = json.loads(json.dumps(gpt_jbi))
        deep_jbi["answers"]["q1"] = "No"
        common = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "pmid": "123",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "final_status": "INCLUDE_META",
            "full_text_status": "INCLUDE_META",
            "reason": "Eligible evidence.",
        }
        compared = screening.compare_tracks(
            {"results": [{**common, "extraction": gpt_extraction, "jbi": gpt_jbi}]},
            {"results": [{**common, "extraction": deep_extraction, "jbi": deep_jbi}]},
        )

        self.assertEqual(compared["discrepancy_count"], 1)
        fields = set(compared["records"][0]["different_fields"])
        self.assertTrue(
            {
                "comparison_type",
                "needs_inversion",
                "p_value",
                "design",
                "country",
                "jbi_answers",
                "extraction_evidence",
            }.issubset(fields)
        )

    def test_changed_abstract_invalidates_resumable_first_screen(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        payloads = [
            {"results": [{"context_id": cid, "decision": "PASS", "reason": "Relevant."}]},
            {"results": [{"context_id": cid, "decision": "FAIL", "reason": "No longer relevant."}]},
        ]
        fake_api = FakeResponses(payloads)
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        first_candidates = candidate()
        changed_candidates = candidate()
        changed_candidates["articles"][0]["abstract"] += " Updated source metadata."
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            screening.run_first_track(output, first_candidates, runtime)
            before = (output / "chatgpt_first_screen.json").read_bytes()
            with self.assertRaisesRegex(
                screening.ScreeningValidationError, "candidates.json"
            ):
                screening.run_first_track(output, changed_candidates, runtime)
            after = (output / "chatgpt_first_screen.json").read_bytes()

        self.assertEqual(len(fake_api.calls), 1)
        self.assertEqual(before, after)

    def test_first_screen_defers_gateway_error_continues_then_revisits(self):
        candidates = candidate_with_pmids("123", "124", "125")
        actions = [
            OSError("Connection error"),
            first_payload("124"),
            first_payload("125"),
            first_payload("123"),
        ]
        fake_api = FakeResponses(actions)
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            screening.time, "sleep", return_value=None
        ):
            output = Path(temporary)
            packet = screening.run_first_track(
                output, candidates, runtime, batch_size=1
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )
            progress_exists = (output / "chatgpt_first_screen_progress.json").exists()

        call_contexts = [
            next(
                context_id
                for context_id in (
                    "123|Tomato|Lung and bronchus cancer",
                    "124|Tomato|Lung and bronchus cancer",
                    "125|Tomato|Lung and bronchus cancer",
                )
                if context_id in call["input"]
            )
            for call in fake_api.calls
        ]
        self.assertEqual(call_contexts, [
            "123|Tomato|Lung and bronchus cancer",
            "124|Tomato|Lung and bronchus cancer",
            "125|Tomato|Lung and bronchus cancer",
            "123|Tomato|Lung and bronchus cancer",
        ])
        self.assertEqual(len(packet["results"]), 3)
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual([item["event"] for item in ledger["events"]], [
            "deferred",
            "resolved",
        ])
        self.assertEqual(ledger["events"][0]["problem_type"], "gateway")
        self.assertEqual(ledger["events"][0]["pmids"], ["123"])
        self.assertEqual(ledger["events"][0]["exposures"], ["Tomato"])
        self.assertEqual(
            ledger["events"][0]["disease_scopes"], ["Lung and bronchus cancer"]
        )
        self.assertFalse(progress_exists)

    def test_strict_validation_problem_is_audited_and_revisited(self):
        candidates = candidate_with_pmids("123", "124", "125")
        fake_api = FakeResponses(
            [
                {"results": []},
                {"results": []},
                first_payload("124"),
                first_payload("125"),
                first_payload("123"),
            ]
        )
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            packet = screening.run_first_track(
                output, candidates, runtime, batch_size=1
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(len(packet["results"]), 3)
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual(
            [item["event"] for item in ledger["events"]],
            ["deferred", "resolved"],
        )
        deferred = ledger["events"][0]
        self.assertEqual(deferred["problem_type"], "strict_validation")
        self.assertEqual(deferred["pmids"], ["123"])
        self.assertEqual(deferred["exposures"], ["Tomato"])
        self.assertEqual(deferred["disease_scopes"], ["Lung and bronchus cancer"])
        self.assertEqual(
            deferred["contexts"],
            [
                {
                    "context_id": "123|Tomato|Lung and bronchus cancer",
                    "pmid": "123",
                    "exposure": "Tomato",
                    "disease_scope": "Lung and bronchus cancer",
                }
            ],
        )

    def test_unresolved_gateway_batches_are_marked_after_full_stage_sweep(self):
        candidates = candidate_with_pmids("123", "124")
        fake_api = FakeResponses([OSError("Connection error")] * 4)
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            screening.time, "sleep", return_value=None
        ):
            output = Path(temporary)
            with self.assertRaisesRegex(
                screening.UnresolvedScreeningProblems,
                "2 unresolved deferred screening work unit",
            ):
                screening.run_first_track(output, candidates, runtime, batch_size=1)
            checkpoint = json.loads(
                (output / "chatgpt_first_screen_progress.json").read_text(encoding="utf-8")
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )

        self.assertEqual(len(fake_api.calls), 4)
        self.assertEqual(checkpoint["results_by_context"], {})
        self.assertEqual(len(checkpoint["deferred_screening_problems"]), 2)
        self.assertEqual(ledger["pending_count"], 2)
        self.assertEqual(
            [item["event"] for item in ledger["events"]],
            ["deferred", "deferred", "deferred", "deferred"],
        )

    def test_second_screen_uses_the_same_defer_then_revisit_contract(self):
        candidates = candidate_with_pmids("123", "124", "125")
        first_packet = sealed_first_packet(candidates)
        fake_api = FakeResponses(
            [
                OSError("Connection error"),
                second_exclude_payload("124"),
                second_exclude_payload("125"),
                second_exclude_payload("123"),
            ]
        )
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            screening.time, "sleep", return_value=None
        ):
            output = Path(temporary)
            packet = screening.run_second_track(
                output, candidates, first_packet, runtime, batch_size=1
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )

        self.assertEqual(len(packet["results"]), 3)
        self.assertEqual(packet["exclude"], 3)
        self.assertEqual(len(fake_api.calls), 4)
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual(
            [item["event"] for item in ledger["events"]],
            ["deferred", "resolved"],
        )

    def test_smaller_resume_batches_resolve_older_grouped_problem_records(self):
        candidates = candidate_with_pmids("123", "124")
        first_packet = sealed_first_packet(candidates)
        failing_runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(
                responses=FakeResponses([{"results": []} for _ in range(4)])
            ),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaises(screening.UnresolvedScreeningProblems):
                screening.run_second_track(
                    output, candidates, first_packet, failing_runtime, batch_size=2
                )

            recovery_runtime = screening.TrackRuntime(
                "chatgpt",
                SimpleNamespace(
                    responses=FakeResponses(
                        [second_exclude_payload("123"), second_exclude_payload("124")]
                    )
                ),
                screening.CHATGPT_FIRST_MODEL,
                screening.CHATGPT_SECOND_MODEL,
                screening.CHATGPT_FULL_TEXT_MODEL,
                "responses",
            )
            packet = screening.run_second_track(
                output, candidates, first_packet, recovery_runtime, batch_size=1
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(len(packet["results"]), 2)
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual(
            [item["event"] for item in ledger["events"]],
            ["deferred", "deferred", "resolved"],
        )

    def test_digest_reset_rehydrates_and_resolves_durable_problem_ledger(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        unit_key = screening._problem_unit_key(
            "chatgpt", "full_text", [context_id]
        )
        record = {
            "unit_key": unit_key,
            "track": "chatgpt",
            "stage": "full_text",
            "model": screening.CHATGPT_FULL_TEXT_MODEL,
            "context_ids": [context_id],
            "location": "PMC123",
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "screening_problem_ledger.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pending_count": 1,
                        "pending": [record],
                        "events": [{"event": "deferred", **record}],
                    }
                ),
                encoding="utf-8",
            )

            active = screening._active_deferred_problems(
                output,
                {},
                {context_id: {"context_id": context_id}},
                track="chatgpt",
                stage="full_text",
                model=screening.CHATGPT_FULL_TEXT_MODEL,
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(active, {})
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual(ledger["events"][-1]["event"], "resolved")

    def test_first_and_second_prompts_include_the_complete_abstract(self):
        candidates = candidate()
        tail_marker = "TAIL_EVIDENCE_AFTER_THE_OLD_LIMIT"
        candidates["articles"][0]["abstract"] = "x" * 20000 + tail_marker
        expected = screening.expected_contexts(candidates)

        first_prompt = screening._first_prompt(candidates["articles"], expected)
        second_prompt = screening._second_prompt(candidates["articles"], expected)

        self.assertIn(tail_marker, first_prompt)
        self.assertIn(tail_marker, second_prompt)

    def test_zero_candidates_still_writes_complete_stage_packets(self):
        candidates = {
            "schema_version": 1,
            "publication_date_start": "2026-07-01",
            "publication_date_end": "2026-07-31",
            "articles": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(output / "candidates.json", candidates)
            monthly.first_screen(output)
            monthly.second_screen(output)
            monthly.full_text_review(output)
            final = monthly.finalize_evidence(output, reports)
            deepseek_final_exists = (output / "deepseek_final_screening.json").exists()
            expected_files = [
                f"{track}_{stage}.json"
                for track in screening.DEFAULT_ACTIVE_TRACK_NAMES
                for stage in ("first_screen", "second_screen", "full_text_review")
            ]
            for filename in expected_files:
                packet = json.loads((output / filename).read_text())
                self.assertEqual(packet["results"], [], filename)
                self.assertIn("input_digest", packet, filename)
            validation = json.loads((output / "validation_status.json").read_text())
            discrepancies = json.loads((output / "discrepancies.json").read_text())

        self.assertEqual(final["canonical_track"], "chatgpt")
        self.assertEqual(final["validation_status"], "pending_gateway_enablement")
        self.assertEqual(final["results"], [])
        self.assertEqual(validation["active_tracks"], ["chatgpt"])
        self.assertEqual(
            validation["validation"]["status"], "pending_gateway_enablement"
        )
        self.assertEqual(discrepancies["compared_contexts"], 0)
        self.assertEqual(discrepancies["pending_contexts"], 0)
        self.assertFalse(deepseek_final_exists)

    def test_default_run_constructs_and_calls_only_chatgpt(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        gpt_api = FakeResponses(
            [
                {
                    "results": [
                        {
                            "context_id": cid,
                            "decision": "PASS",
                            "reason": "The study may report relevant incidence evidence.",
                        }
                    ]
                },
                {
                    "results": [
                        {
                            "context_id": cid,
                            "eligibility": "INCLUDE",
                            "exclusion_code": None,
                            "reason": "The cohort evaluates incident lung and bronchus cancer.",
                            "extraction": extraction(),
                            "jbi": jbi_answers(yes=6),
                        }
                    ]
                },
            ]
        )
        configured_names = []

        def configure(name, _root):
            configured_names.append(name)
            if name == "deepseek":
                raise AssertionError("DeepSeek must not be configured")
            return screening.TrackRuntime(
                "chatgpt",
                SimpleNamespace(responses=gpt_api),
                screening.CHATGPT_FIRST_MODEL,
                screening.CHATGPT_SECOND_MODEL,
                screening.CHATGPT_FULL_TEXT_MODEL,
                "responses",
            )

        with tempfile.TemporaryDirectory() as temporary, patch.object(
            monthly.dual_screening, "configure_runtime", side_effect=configure
        ):
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.first_screen(output)
            monthly.second_screen(output)
            monthly.full_text_review(output)
            final = monthly.finalize_evidence(output, reports)
            deepseek_final_exists = (output / "deepseek_final_screening.json").exists()

        self.assertEqual(configured_names, ["chatgpt", "chatgpt"])
        self.assertEqual(len(gpt_api.calls), 2)
        self.assertEqual(
            [call["model"] for call in gpt_api.calls],
            ["gpt-5.6-luna", "gpt-5.6-sol"],
        )
        self.assertEqual(final["validation_status"], "pending_gateway_enablement")
        self.assertFalse(deepseek_final_exists)

    def test_all_first_screen_failures_still_finalize_complete_empty_later_stages(self):
        cid = "123|Tomato|Lung and bronchus cancer"
        first_failure = {
            "results": [
                {
                    "context_id": cid,
                    "decision": "FAIL",
                    "reason": "The exposure is only incidental.",
                }
            ]
        }
        configured, gpt_api, deepseek_api = runtimes(
            [first_failure], [first_failure]
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            reports = Path(temporary) / "reports"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.first_screen(output, runtimes=configured)
            monthly.second_screen(output)
            monthly.full_text_review(output)
            final = monthly.finalize_evidence(output, reports)

            for track in screening.TRACK_NAMES:
                second = json.loads((output / f"{track}_second_screen.json").read_text())
                full_text = json.loads(
                    (output / f"{track}_full_text_review.json").read_text()
                )
                self.assertEqual(second["results"], [], track)
                self.assertEqual(full_text["results"], [], track)

        self.assertEqual(final["counts"], {"EXCLUDE": 1})
        self.assertEqual(final["results"][0]["screen_layer"], "first")
        self.assertEqual(len(gpt_api.calls), 1)
        self.assertEqual(len(deepseek_api.calls), 1)

    def test_pmc_fetch_failure_is_recorded_without_model_call(self):
        packet = {
            "results": [
                {
                    "context_id": "123|Tomato|Lung and bronchus cancer",
                    "pmid": "123",
                    "pmcid": "PMC123",
                    "eligibility": "INCLUDE",
                    "needs_full_text": True,
                }
            ]
        }

        def failing_fetch(_):
            raise OSError("temporary NCBI failure")

        with tempfile.TemporaryDirectory() as temporary:
            sources, requests = screening.prepare_full_text_sources(
                Path(temporary), [packet], failing_fetch, lambda raw: raw.decode()
            )
        self.assertEqual(requests, 1)
        self.assertEqual(sources["PMC123"]["status"], "fetch_failed")
        self.assertIn("OSError", sources["PMC123"]["error"])

    def test_partial_pmc_record_is_never_persisted_as_complete_source(self):
        packet = {
            "results": [
                {
                    "context_id": "123|Tomato|Lung and bronchus cancer",
                    "pmid": "123",
                    "pmcid": "PMC123",
                    "eligibility": "INCLUDE",
                    "needs_full_text": True,
                }
            ]
        }
        partial = "Partial PMC record with no complete article body."
        fetch_calls = []

        def fetch(pmcid):
            fetch_calls.append(pmcid)
            return partial.encode()

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            first, first_requests = screening.prepare_full_text_sources(
                output, [packet], fetch, lambda raw: raw.decode()
            )
            second, second_requests = screening.prepare_full_text_sources(
                output,
                [packet],
                lambda _pmcid: partial.encode(),
                lambda raw: raw.decode(),
            )

        self.assertEqual(fetch_calls, ["PMC123"])
        self.assertEqual(first_requests, 1)
        self.assertEqual(second_requests, 1)
        self.assertEqual(first["PMC123"]["status"], "fetch_failed")
        self.assertEqual(second["PMC123"]["status"], "fetch_failed")
        self.assertEqual(second["PMC123"]["text"], "")
        self.assertFalse((output / "full_text" / "PMC123.receipt.json").exists())

    def test_authorized_local_full_text_is_confined_and_content_bound(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        packet = {
            "results": [
                {
                    "context_id": context_id,
                    "pmid": "123",
                    "pmcid": "",
                    "eligibility": "INCLUDE",
                    "needs_full_text": True,
                }
            ]
        }
        full_text = "Methods and results from the authorized article. " * 60
        provenance_url = "https://doi.org/10.1000/example"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manual_dir = output / screening.FULL_TEXT_MANUAL_DIRECTORY
            manual_dir.mkdir()
            text_file = manual_dir / "pmid-123.txt"
            text_file.write_text(full_text, encoding="utf-8")
            (output / screening.FULL_TEXT_MANUAL_SOURCES_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "sources": [
                            {
                                "context_id": context_id,
                                "pmid": "123",
                                "text_file": "full_text_manual/pmid-123.txt",
                                "provenance_url": provenance_url,
                                "authorized_access_basis": "author_or_publisher_provided",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            sources, requests = screening.prepare_full_text_sources(
                output,
                [packet],
                lambda _pmcid: self.fail("A local source must not trigger a fetch"),
                lambda raw: raw.decode(),
            )
            source_key = screening.manual_full_text_source_key(context_id)
            manifest = screening.full_text_source_manifest(sources, {source_key})

        self.assertEqual(requests, 0)
        self.assertEqual(sources[source_key]["source_type"], "manual_local")
        self.assertEqual(sources[source_key]["provenance_url"], provenance_url)
        self.assertEqual(
            manifest[source_key]["sha256"],
            hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            manifest[source_key]["authorized_access_basis"],
            "author_or_publisher_provided",
        )

    def test_manual_full_text_manifest_rejects_path_escape(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        packet = {
            "results": [
                {
                    "context_id": context_id,
                    "pmid": "123",
                    "pmcid": "",
                    "eligibility": "INCLUDE",
                    "needs_full_text": True,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "outside.txt").write_text("x" * 2500, encoding="utf-8")
            (output / screening.FULL_TEXT_MANUAL_SOURCES_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "sources": [
                            {
                                "context_id": context_id,
                                "pmid": "123",
                                "text_file": "../outside.txt",
                                "provenance_url": "https://doi.org/10.1000/example",
                                "authorized_access_basis": "open_access",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                screening.ScreeningValidationError, "unsafe text_file"
            ):
                screening.prepare_full_text_sources(
                    output, [packet], lambda _: b"", lambda raw: raw.decode()
                )

    def test_luna_does_not_review_authorized_local_non_pmc_full_text(self):
        context_id = "123|Tomato|Lung and bronchus cancer"
        base_extraction = screening._normalise_extraction(extraction(cases=None))
        context = {
            "context_id": context_id,
            "pmid": "123",
            "pmcid": "",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "exclusion_code": None,
            "reason": "The article is eligible but the case count is missing.",
            "missing_key_fields": ["cases"],
            "needs_full_text": True,
            "extraction": base_extraction,
            "jbi": screening._strict_jbi(jbi_answers(yes=5)),
        }
        second_packet = {
            "schema_version": 2,
            "created_at": "2026-08-01T00:00:00+00:00",
            "track": "chatgpt",
            "model": screening.CHATGPT_SECOND_MODEL,
            "protocol_version": screening.SCREENING_PROTOCOL_VERSION,
            "input_digest": "a" * 64,
            "results": [context],
        }
        recovered = {
            field: None
            for field in screening.EXTRACTION_FIELDS
            if field not in {
                "exposure_subtype",
                "exposure_measurement_type",
                "needs_inversion",
            }
        }
        recovered.update(
            {
                "cases": 140,
                "exposure_subtype": "mixed_or_unclear",
                "exposure_measurement_type": "unclear",
                "needs_inversion": False,
                "evidence": {field: None for field in screening.EVIDENCE_FIELDS},
            }
        )
        provenance_url = "https://doi.org/10.1000/example"
        excerpt = "A total of 140 incident lung and bronchus cancers were documented."
        recovered["evidence"]["cases"] = evidence_entry(
            excerpt,
            source="full_text",
            url=provenance_url,
        )
        payload = {
            "results": [
                {
                    "context_id": context_id,
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text supplies the missing case count and adequate methods.",
                    "extraction": recovered,
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        fake_api = FakeResponses([payload])
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        full_text = "Methods and results. " * 120 + excerpt
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            manual_dir = output / screening.FULL_TEXT_MANUAL_DIRECTORY
            manual_dir.mkdir()
            (manual_dir / "pmid-123.txt").write_text(full_text, encoding="utf-8")
            (output / screening.FULL_TEXT_MANUAL_SOURCES_FILENAME).write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "sources": [
                            {
                                "context_id": context_id,
                                "pmid": "123",
                                "text_file": "full_text_manual/pmid-123.txt",
                                "provenance_url": provenance_url,
                                "authorized_access_basis": "open_access",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sources, requests = screening.prepare_full_text_sources(
                output, [second_packet], lambda _: b"", lambda raw: raw.decode()
            )
            result = screening.run_full_text_track(
                output, second_packet, sources, runtime
            )
            screening.validate_full_text_packet_lineage(
                second_packet,
                result,
                "chatgpt",
                screening.CHATGPT_FULL_TEXT_MODEL,
            )

        source_key = screening.manual_full_text_source_key(context_id)
        self.assertEqual(requests, 0)
        self.assertEqual(len(fake_api.calls), 0)
        self.assertIn(source_key, sources)
        self.assertEqual(result["results"], [])

    def test_luna_full_text_can_recover_missing_cases_and_upgrade_fair_jbi(self):
        base_extraction = screening._normalise_extraction(extraction(cases=None))
        context = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "exclusion_code": None,
            "reason": "The article is eligible but the case count is missing.",
            "missing_key_fields": ["cases"],
            "needs_full_text": True,
            "extraction": base_extraction,
            "jbi": screening._strict_jbi(jbi_answers(yes=5)),
        }
        # Cases are estimate-specific, so R3 returns the complete replacement
        # estimate bundle instead of synthesizing one from a partial overlay.
        recovered = full_text_extraction(cases=140)
        recovered["evidence"]["cases"] = evidence_entry(
            "A total of 140 incident lung and bronchus cancers were documented.",
            source="full_text",
            url="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
        )
        payload = {
            "results": [
                {
                    "context_id": context["context_id"],
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text supplies the missing case count and adequate methods.",
                    "extraction": recovered,
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        fake_api = FakeResponses([OSError("Connection error"), payload])
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )
        second_packet = {"results": [context]}
        with tempfile.TemporaryDirectory() as temporary, patch.object(
            screening.time, "sleep", return_value=None
        ):
            output = Path(temporary)
            sources = verified_pmc_sources(
                output,
                extra_text=(
                    " A total of 140 incident lung and bronchus cancers were documented."
                ),
            )
            full_text = sources["PMC123"]["text"]
            result = screening.run_full_text_track(
                output, second_packet, sources, runtime
            )
            ledger = json.loads(
                (output / "screening_problem_ledger.json").read_text(encoding="utf-8")
            )

        self.assertEqual(len(fake_api.calls), 2)
        self.assertEqual(fake_api.calls[0]["model"], "gpt-5.6-luna")
        self.assertEqual(ledger["pending_count"], 0)
        self.assertEqual(
            [item["event"] for item in ledger["events"]],
            ["deferred", "resolved"],
        )
        self.assertEqual(result["results"][0]["full_text_status"], "INCLUDE_META")
        self.assertEqual(result["results"][0]["extraction"]["cases"], 140)
        self.assertEqual(result["results"][0]["jbi"]["grade"], "Moderate")
        self.assertEqual(result["results"][0]["extraction"]["exposure_subtype"], "whole_food")
        self.assertIn(
            "A total of 140 incident lung and bronchus cancers were documented.",
            fake_api.calls[0]["input"],
        )
        self.assertEqual(
            result["results"][0]["full_text_characters_reviewed"],
            len(full_text),
        )

    def test_nonforce_rerun_reuses_valid_full_text_packets_without_refetch(self):
        context = {
            "context_id": "123|Tomato|Lung and bronchus cancer",
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "exposure": "Tomato",
            "cancer": "Lung and bronchus cancer",
            "outcome": "Incidence",
            "eligibility": "INCLUDE",
            "exclusion_code": None,
            "reason": "The case count is missing from the abstract.",
            "missing_key_fields": ["cases"],
            "needs_full_text": True,
            "extraction": screening._normalise_extraction(extraction(cases=None)),
            "jbi": screening._strict_jbi(jbi_answers(yes=5)),
        }
        recovered = full_text_extraction(cases=140)
        recovered["evidence"]["cases"] = evidence_entry(
            "A total of 140 incident lung and bronchus cancers were documented.",
            source="full_text",
            url="https://pmc.ncbi.nlm.nih.gov/articles/PMC123/",
        )
        full_payload = {
            "results": [
                {
                    "context_id": context["context_id"],
                    "status": "INCLUDE",
                    "reaffirms_r2_estimate": False,
                    "r2_estimate_identity_digest": None,
                    "exclusion_code": None,
                    "reason": "The full text supplies the missing case count.",
                    "extraction": recovered,
                    "jbi": jbi_answers(yes=6),
                }
            ]
        }
        configured, gpt_api, deepseek_api = runtimes([full_payload], [full_payload])
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            sources = verified_pmc_sources(
                output,
                extra_text=(
                    "A total of 140 incident lung and bronchus cancers were documented."
                ),
            )
            second_packets = {}
            for name in screening.TRACK_NAMES:
                second_packet = {
                    "schema_version": 2,
                    "created_at": "2026-08-01T00:00:00+00:00",
                    "track": name,
                    "model": configured[name].second_model,
                    "protocol_version": screening.SCREENING_PROTOCOL_VERSION,
                    "input_digest": ("a" if name == "chatgpt" else "b") * 64,
                    "results": [context],
                }
                second_packets[name] = second_packet
                screening.run_full_text_track(
                    output,
                    second_packet,
                    sources,
                    configured[name],
                )
            before = {
                name: (output / f"{name}_full_text_review.json").read_text()
                for name in screening.TRACK_NAMES
            }
            resumed = screening.run_full_text_track(
                output,
                second_packets["chatgpt"],
                sources,
                configured["chatgpt"],
            )
            screening.run_full_text_track(
                output,
                second_packets["deepseek"],
                sources,
                configured["deepseek"],
            )
            after = {
                name: (output / f"{name}_full_text_review.json").read_text()
                for name in screening.TRACK_NAMES
            }

        self.assertEqual(before, after)
        self.assertEqual(resumed["results"][0]["extraction"]["cases"], 140)
        self.assertEqual(len(gpt_api.calls), 1)
        self.assertEqual(len(deepseek_api.calls), 1)

    def test_related_tomato_subtypes_are_retained_without_automatic_pooling(self):
        predisposed = screening.apply_whole_food_subtype_disposition(
            {
                "exposure": "Tomato",
                "final_status": "INCLUDE_META",
                "full_text_status": "INCLUDE_META",
                "reason": "The component evidence is otherwise poolable.",
                "extraction": {"exposure_subtype": "dietary_component"},
            }
        )
        self.assertEqual(predisposed["final_status"], "ELIGIBLE_SUBTYPE_REVIEW")

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            alias_candidates = candidate()
            alias_candidates["articles"][0]["candidate_contexts"][0]["cancer"] = (
                "pulmonary carcinoma"
            )
            monthly.save_json(output / "candidates.json", alias_candidates)
            monthly.save_json(
                output / "final_screening.json",
                {
                    "canonical_track": "chatgpt",
                    "results": [
                        {
                            "context_id": "123|Tomato|Lung and bronchus cancer",
                            "pmid": "123",
                            "track": "chatgpt",
                            "exposure": "Tomato",
                            "cancer": "pulmonary carcinoma",
                            "full_text_status": "ELIGIBLE_SUBTYPE_REVIEW",
                            "final_status": "ELIGIBLE_SUBTYPE_REVIEW",
                            "extraction": {"exposure_subtype": "human_biomarker"},
                        }
                    ],
                },
            )
            with self.assertRaisesRegex(RuntimeError, "Incomplete chatgpt"):
                monthly.apply_to_saved_results(output)
            self.assertFalse((output / "exposure_subtype_review.json").exists())

    def test_pepper_component_subtype_is_quarantined_before_final_artifacts(self):
        predisposed = screening.apply_whole_food_subtype_disposition(
            {
                "exposure": "Pepper (Capsicum)",
                "final_status": "INCLUDE_META",
                "full_text_status": "INCLUDE_META",
                "reason": "The component evidence is otherwise poolable.",
                "extraction": {
                    "exposure_subtype": "human_biomarker",
                    "exposure_measurement_type": "human_biospecimen",
                },
            }
        )

        self.assertEqual(predisposed["final_status"], "ELIGIBLE_SUBTYPE_REVIEW")
        self.assertEqual(predisposed["full_text_status"], "ELIGIBLE_SUBTYPE_REVIEW")
        self.assertIn("Pepper (Capsicum)", predisposed["reason"])

    def test_tomato_whole_food_label_conflicting_with_biomarker_is_quarantined_before_final(self):
        candidates = candidate()
        expected = screening.expected_contexts(candidates)
        cid, base = next(iter(expected.items()))
        raw_extraction = extraction()
        raw_extraction["comparison_type"] = "Highest versus lowest serum lycopene"
        raw_extraction["exposure_measurement_type"] = "human_biospecimen"
        raw_extraction["evidence"]["comparison"] = evidence_entry(
            "Highest versus lowest serum lycopene concentrations."
        )
        raw_extraction["evidence"]["exposure_measurement"] = evidence_entry(
            "Serum lycopene concentrations were measured in blood samples."
        )
        normalized = screening._normalise_extraction(raw_extraction)
        second_item = {
            **{
                key: value
                for key, value in base.items()
                if key != "protocol_exclusion" and not key.startswith("_")
            },
            "eligibility": "INCLUDE",
            "exclusion_code": None,
            "reason": "The study reports complete eligible evidence.",
            "missing_key_fields": [],
            "needs_full_text": False,
            "full_text_eligible": False,
            "extraction": normalized,
            "jbi": screening._strict_jbi(jbi_answers(yes=6)),
        }
        final = screening.finalize_track(
            candidates,
            {
                "results": [
                    {
                        "context_id": cid,
                        "decision": "PASS",
                        "reason": "The study is relevant.",
                    }
                ]
            },
            {"results": [second_item]},
            {"results": []},
            "chatgpt",
        )

        result = final["results"][0]
        self.assertEqual(result["final_status"], "ELIGIBLE_SUBTYPE_REVIEW")
        self.assertEqual(result["full_text_status"], "ELIGIBLE_SUBTYPE_REVIEW")
        self.assertIn(
            "whole_food_conflicts_with_human_biospecimen_measurement",
            result["subtype_review_reasons"],
        )
        self.assertNotEqual(result["reason"], result["screening_reason_before_subtype_guard"])

    def test_inversion_and_respiratory_case_estimate_are_applied_in_saved_rows(self):
        inverted = extraction(cases=132)
        inverted.update(
            {
                "effect_size": 2.0,
                "ci_lower": 1.5,
                "ci_upper": 2.5,
                "comparison_direction": "lower_vs_higher",
                "comparison_group": "lowest tomato intake",
                "reference_group": "highest tomato intake",
                "needs_inversion": True,
            }
        )
        inverted["evidence"]["effect_size"] = evidence_entry(
            "The adjusted hazard ratio was 2.0."
        )
        inverted["evidence"]["confidence_interval"] = evidence_entry(
            "The 95% confidence interval was 1.5 to 2.5."
        )
        normalized = screening._normalise_extraction(inverted)
        item = {
            "pmid": "123",
            "pmcid": "PMC123",
            "published_date": "2026-07-15",
            "title": "Example",
            "authors": ["Example A"],
            "journal": "Journal",
            "pubmed_url": "https://pubmed.ncbi.nlm.nih.gov/123/",
            "cancer": "Lung and bronchus cancer",
            "extraction": normalized,
            "jbi": screening._strict_jbi(jbi_answers(yes=6)),
        }
        row = monthly.study_row(item)
        self.assertAlmostEqual(row["Effect Size"], 0.5)
        self.assertAlmostEqual(row["Lower CI"], 0.4)
        self.assertAlmostEqual(row["Upper CI"], 2 / 3)
        self.assertTrue(row["effect_inverted"])
        merged = screening._merge_extractions(
            normalized,
            {
                "comparison_type": None,
                "needs_inversion": False,
                "evidence": {},
            },
        )
        self.assertFalse(merged["needs_inversion"])
        self.assertTrue(merged["inversion_applied"])

        no_cases = extraction(cases=None)
        no_cases_item = {**item, "extraction": screening._normalise_extraction(no_cases)}
        # Published 10-year SEER risk at age 60 is 1.4373% for this site.
        self.assertEqual(monthly.study_row(no_cases_item)["Estimated Cases"], 14)

    def test_full_text_merge_aligns_and_preserves_all_distinct_strata(self):
        abstract_primary = extraction(cases=132)
        abstract_primary.update(
            {
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "highest versus lowest quintile",
                "ci_lower": None,
                "ci_upper": None,
                "p_value": None,
            }
        )
        abstract_primary["evidence"]["confidence_interval"] = None
        abstract_primary["evidence"]["p_value"] = None

        female = extraction(cases=120)
        female.update(
            {
                "effect_size": 0.90,
                "ci_lower": 0.80,
                "ci_upper": 1.02,
                "gender": "Female",
                "smoking_status": "current smoker",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
            }
        )
        mixed = extraction(cases=140)
        mixed.update(
            {
                "effect_size": 1.10,
                "ci_lower": 0.95,
                "ci_upper": 1.28,
                "gender": "Mixed",
                "smoking_status": "past smoker",
                "exposure_quantification": "third versus first tertile",
                "comparison_type": "Third versus first tertile",
            }
        )
        abstract_primary["additional_records"] = [female, mixed]
        abstract_normalized = screening._normalise_extraction(abstract_primary)

        female_r3 = full_text_extraction(cases=120)
        female_r3.update(
            {
                "effect_size": 0.95,
                "ci_lower": 0.85,
                "ci_upper": 1.05,
                "gender": "Female",
                "smoking_status": "current smoker",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
            }
        )
        male_r3 = full_text_extraction(cases=132)
        male_r3.update(
            {
                "effect_size": 0.86,
                "ci_lower": 0.74,
                "ci_upper": 1.00,
                "p_value": 0.04,
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "highest versus lowest quintile",
            }
        )
        unmatched_r3 = full_text_extraction(cases=150)
        unmatched_r3.update(
            {
                "effect_size": 1.30,
                "ci_lower": 1.10,
                "ci_upper": 1.50,
                "p_value": None,
                "gender": "Male",
                "smoking_status": "current smoker",
                "exposure_quantification": "per serving/day",
                "comparison_type": "Per serving/day",
            }
        )
        female_r3["additional_records"] = [male_r3, unmatched_r3]
        full_text = screening._normalise_extraction(
            female_r3, required_source="full_text"
        )

        merged = screening._merge_extractions(abstract_normalized, full_text)
        records = screening.extraction_records(merged)

        self.assertEqual(len(records), 4)
        self.assertEqual(
            [(record["gender"], record["smoking_status"]) for record in records],
            [
                ("Male", "NA"),
                ("Female", "NA"),
                ("Mixed", "previous smoker"),
                ("Male", "NA"),
            ],
        )
        self.assertEqual(records[0]["p_value"], 0.04)
        self.assertEqual(records[0]["ci_lower"], 0.74)
        self.assertEqual(records[1]["effect_size"], 0.95)
        self.assertEqual(records[1]["exposure_subtype"], "whole_food")
        self.assertEqual(
            records[1]["evidence"]["effect_size"]["source"], "full_text"
        )
        self.assertEqual(records[1]["evidence"]["sample_size"]["source"], "full_text")
        self.assertEqual(records[2]["effect_size"], 1.10)
        self.assertIsNotNone(records[3]["p_value"])
        keys = [screening._record_stratum_key(record) for record in records]
        self.assertEqual(len(keys), len(set(keys)))

    def test_full_text_merge_rejects_conflicting_duplicate_strata(self):
        abstract = extraction()
        abstract.update(
            {
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "per serving/day",
                "comparison_type": "Per serving/day",
            }
        )
        abstract = screening._normalise_extraction(abstract)
        full_text = full_text_extraction()
        full_text.update(
            {
                "effect_size": 0.85,
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "per serving/day",
                "comparison_type": "Per serving/day",
            }
        )
        duplicate = copy.deepcopy(full_text)
        duplicate["effect_size"] = 0.88
        full_text["additional_records"] = [duplicate]

        with self.assertRaisesRegex(
            screening.ScreeningValidationError,
            "Each additional record must represent a distinct",
        ):
            screening._merge_extractions(
                abstract,
                screening._normalise_extraction(
                    full_text, required_source="full_text"
                ),
            )

    def test_full_text_unchanged_measurement_marker_still_aligns_dietary_strata(self):
        abstract = extraction()
        abstract.update(
            {
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "highest versus lowest quintile",
                "comparison_type": "Highest versus lowest",
            }
        )
        per_increment = extraction()
        per_increment.update(
            {
                "effect_size": 0.90,
                "ci_lower": 0.80,
                "ci_upper": 1.02,
                "gender": "Male",
                "smoking_status": "never smoker",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
            }
        )
        abstract["additional_records"] = [per_increment]
        abstract = screening._normalise_extraction(abstract)
        full_text = full_text_extraction()
        full_text.update(
            {
                "effect_size": 0.95,
                "ci_lower": 0.80,
                "ci_upper": 1.10,
                "gender": "NA",
                "smoking_status": "NA",
                "exposure_quantification": "per 10 g/day",
                "comparison_type": "Per 10 g/day",
                "exposure_subtype": "mixed_or_unclear",
                "exposure_measurement_type": "unclear",
            }
        )
        highest = full_text_extraction()
        highest.update(
            {
                "effect_size": 0.80,
                "ci_lower": 0.70,
                "ci_upper": 0.92,
                "gender": "NA",
                "smoking_status": "NA",
                "exposure_quantification": "highest versus lowest quintile",
                "comparison_type": "Highest versus lowest",
                "exposure_subtype": "mixed_or_unclear",
                "exposure_measurement_type": "unclear",
            }
        )
        full_text["additional_records"] = [highest]
        normalized_r3 = screening._normalise_extraction(
            full_text, required_source="full_text"
        )

        records = screening.extraction_records(
            screening._merge_extractions(abstract, normalized_r3)
        )

        self.assertEqual(len(records), 2)
        self.assertEqual(
            [record["exposure_quantification"] for record in records],
            ["highest versus lowest quintile", "per 10 g/day"],
        )
        self.assertEqual([record["effect_size"] for record in records], [0.80, 0.95])
        self.assertTrue(
            all(record["exposure_measurement_type"] == "dietary_intake" for record in records)
        )

        normalized_full_text = screening._normalise_extraction(
            {
                **full_text,
                "effect_type": "HR",
                "ci_lower": 0.80,
                "ci_upper": 1.10,
                "p_value": 0.30,
                "total_n": 1_000,
                "cases": 132,
                "design": "cohort",
                "timing": "Prospective",
                "continent": "Europe",
                "country": "Sweden",
                "population": "Adults",
                "needs_inversion": False,
                "additional_records": [
                    {
                        **full_text["additional_records"][0],
                        "effect_type": "HR",
                        "ci_lower": 0.70,
                        "ci_upper": 0.92,
                        "p_value": 0.01,
                        "total_n": 1_000,
                        "cases": 132,
                        "design": "cohort",
                        "timing": "Prospective",
                        "continent": "Europe",
                        "country": "Sweden",
                        "population": "Adults",
                        "needs_inversion": False,
                    }
                ],
            },
            required_source="full_text",
        )
        self.assertEqual(
            len(screening.extraction_records(normalized_full_text)),
            2,
        )

    def test_all_exposure_slugs_match_monthly_and_web_contract(self):
        exposures = json.loads(monthly.EXPOSURES_FILE.read_text(encoding="utf-8"))
        for exposure in exposures:
            self.assertEqual(
                monthly.safe_context_part(exposure),
                webapp.safe_path_component(exposure),
                exposure,
            )
        script = (monthly.REPO_ROOT / "static" / "script.js").read_text(encoding="utf-8")
        self.assertIn("replace(/[^a-z0-9]/g, '_')", script)

    def test_vitamin_k_child_searches_roll_up_without_replacing_children(self):
        selected = monthly.filter_exposure_terms(
            monthly.exposure_terms(),
            ["Vitamin K1", "Vitamin K2", "Vitamin K3"],
        )
        self.assertEqual(list(selected), ["Vitamin K1", "Vitamin K2", "Vitamin K3"])
        self.assertIn("MK-7", selected["Vitamin K2"])
        jobs = monthly.build_search_jobs(
            selected, {"Lung and bronchus cancer": '"lung cancer"[Title/Abstract]'}
        )
        self.assertEqual([job[0] for job in jobs], list(selected))

        contexts = defaultdict(set)
        for exposure in selected:
            monthly.add_candidate_context(
                contexts,
                set(),
                "123",
                exposure,
                "Lung and bronchus cancer",
                rollup_vitamin_k=True,
            )
        self.assertEqual(
            contexts["123"],
            {
                ("Vitamin K", "Lung and bronchus cancer"),
                ("Vitamin K1", "Lung and bronchus cancer"),
                ("Vitamin K2", "Lung and bronchus cancer"),
                ("Vitamin K3", "Lung and bronchus cancer"),
            },
        )

        known_parent = {("456", "vitamin_k", "lung_and_bronchus_cancer")}
        monthly.add_candidate_context(
            contexts,
            known_parent,
            "456",
            "Vitamin K1",
            "Lung and bronchus cancer",
            rollup_vitamin_k=True,
        )
        self.assertEqual(
            contexts["456"], {("Vitamin K1", "Lung and bronchus cancer")}
        )

    def test_production_exposure_vocabulary_is_curated(self):
        exposures = json.loads(monthly.EXPOSURES_FILE.read_text(encoding="utf-8"))
        synonyms = json.loads(monthly.SYNONYMS_FILE.read_text(encoding="utf-8"))
        self.assertIn("Tomato", exposures)
        self.assertIn("Pepper (Capsicum)", exposures)
        self.assertIn("Ketogenic diet", exposures)
        self.assertNotIn("Capsicum", exposures)
        self.assertEqual(synonyms["Tomato"]["downstream"], "")
        self.assertIn("Solanum lycopersicum", synonyms["Tomato"]["core"])
        self.assertIn("Capsicum annuum", synonyms["Pepper (Capsicum)"]["core"])
        self.assertNotIn("black pepper", synonyms["Pepper (Capsicum)"]["core"].casefold())
        self.assertIn("modified Atkins diet", synonyms["Ketogenic diet"]["core"])
        fish_core = {
            term.strip().casefold()
            for term in synonyms["Fish oil"]["core"].split(",")
        }
        self.assertEqual(
            fish_core,
            {
                "fish oil",
                "fish oil intake",
                "fish oil supplement",
                "fish oil supplementation",
                "fish-oil",
                "fish-oil intake",
                "fish-oil supplement",
                "fish-oil supplementation",
            },
        )
        for exposure in ("Vitamin K1", "Vitamin K2", "Vitamin K3"):
            self.assertIn(exposure, exposures)
            self.assertIn(exposure, synonyms)
        self.assertIn("phylloquinone", synonyms["Vitamin K1"]["core"])
        self.assertIn("menaquinone-14", synonyms["Vitamin K2"]["core"])
        self.assertIn("MK-14", synonyms["Vitamin K2"]["downstream"])
        self.assertIn("menadione sodium bisulfite", synonyms["Vitamin K3"]["core"])
        self.assertEqual(
            synonyms["Vitamin K3"]["search_terms"],
            ["2-methyl-1,4-naphthoquinone"],
        )
        vitamin_k3_terms = monthly.exposure_terms()["Vitamin K3"]
        self.assertIn("2-methyl-1,4-naphthoquinone", vitamin_k3_terms)
        self.assertNotIn("2-methyl-1", vitamin_k3_terms)
        self.assertNotIn("4-naphthoquinone", vitamin_k3_terms)

    def test_strict_validation_rejects_duplicate_contexts(self):
        expected = screening.expected_contexts(candidate())
        cid = next(iter(expected))
        with self.assertRaises(screening.ScreeningValidationError):
            screening.validate_first(
                {
                    "results": [
                        {"context_id": cid, "decision": "PASS", "reason": "Relevant."},
                        {"context_id": cid, "decision": "PASS", "reason": "Relevant."},
                    ]
                },
                expected,
            )

    def test_out_of_scope_candidate_is_rejected_before_any_model_call_or_packet_write(self):
        crafted = candidate()
        crafted["articles"][0]["candidate_contexts"][0]["cancer"] = "Prostate cancer"
        fake_api = FakeResponses([])
        runtime = screening.TrackRuntime(
            "chatgpt",
            SimpleNamespace(responses=fake_api),
            screening.CHATGPT_FIRST_MODEL,
            screening.CHATGPT_SECOND_MODEL,
            screening.CHATGPT_FULL_TEXT_MODEL,
            "responses",
        )

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            with self.assertRaisesRegex(
                screening.ScreeningValidationError,
                "outside the respiratory cancer allowlist",
            ):
                screening.run_first_track(output, crafted, runtime)
            self.assertFalse((output / "chatgpt_first_screen.json").exists())
            self.assertFalse((output / "chatgpt_first_screen_progress.json").exists())

        self.assertEqual(fake_api.calls, [])

    def test_out_of_scope_final_packet_is_rejected_before_cache_mutation(self):
        crafted_final = {
            "canonical_track": "chatgpt",
            "results": [
                {
                    "context_id": "123|Tomato|Prostate cancer",
                    "pmid": "123",
                    "track": "chatgpt",
                    "exposure": "Tomato",
                    "cancer": "Prostate cancer",
                    "outcome": "Incidence",
                    "full_text_status": "INCLUDE_META",
                    "final_status": "INCLUDE_META",
                    "extraction": extraction(),
                    "jbi": screening._strict_jbi(jbi_answers(yes=6)),
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "run"
            cache = Path(temporary) / "cache"
            monthly.save_json(output / "candidates.json", candidate())
            monthly.save_json(output / "final_screening.json", crafted_final)
            with patch.object(monthly, "CACHE_DIR", cache):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Incomplete chatgpt screening packets",
                ):
                    monthly.apply_to_saved_results(output)

            self.assertFalse(cache.exists())
            self.assertFalse((output / "applied_changes.json").exists())
            self.assertFalse((output / "exposure_subtype_review.json").exists())


    def test_additional_exposure_catalog_is_independently_scoped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            exposures = root / "exposures.json"
            synonyms = root / "synonyms_cache.json"
            additional = root / "additionalExposure.json"
            additional_v2 = root / "additionalExposureV2.json"
            exposures.write_text(json.dumps(["Coffee"]), encoding="utf-8")
            synonyms.write_text(
                json.dumps({"Coffee": {"core": ["coffee intake"]}}),
                encoding="utf-8",
            )
            additional.write_text(
                json.dumps(
                    {
                        "exposures": [
                            {
                                "name": "Methoxatin",
                                "aliases": ["PQQ", "pyrroloquinoline quinone"],
                            },
                            {
                                "name": "NAD+",
                                "aliases": ["NAD+ supplement"],
                                "guarded": ["NAD+"],
                                "include_canonical_in_search": False,
                                "include_guarded_in_search": False,
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            additional_v2.write_text(
                json.dumps(
                    {
                        "DASH diet": {
                            "core": ["DASH diet", "DASH eating plan"],
                            "guarded": [],
                            "kind": "atomic",
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(monthly, "EXPOSURES_FILE", exposures), patch.object(
                monthly, "SYNONYMS_FILE", synonyms
            ), patch.object(
                monthly, "ADDITIONAL_EXPOSURES_FILE", additional
            ), patch.object(
                monthly, "ADDITIONAL_EXPOSURES_V2_FILE", additional_v2
            ):
                current = monthly.exposure_terms("current")
                added = monthly.exposure_terms("additional")
                combined = monthly.exposure_terms("all")

        self.assertEqual(set(current), {"Coffee"})
        self.assertEqual(set(added), {"Methoxatin", "NAD+", "DASH diet"})
        self.assertIn("PQQ", added["Methoxatin"])
        self.assertNotIn("NAD+", added["NAD+"])
        self.assertIn("NAD+ supplement", added["NAD+"])
        self.assertEqual(
            set(combined), {"Coffee", "Methoxatin", "NAD+", "DASH diet"}
        )
        self.assertIn("DASH eating plan", added["DASH diet"])

        production = monthly.exposure_terms("additional")
        self.assertIn("DHA", production["Docosahexaenoic acid"])
        self.assertIn("EPA", production["Eicosapentaenoic acid"])
        self.assertIn("protein intake", production["Dietary protein intake"])
        self.assertNotIn("NAD+", production["NAD+"])
        self.assertNotIn("NAD", production["NAD+"])
        self.assertIn("DASH eating plan", production["DASH diet"])

    def test_additional_catalog_collision_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "additionalExposure.json"
            second = root / "additionalExposureV2.json"
            first.write_text(json.dumps({"DASH diet": {}}), encoding="utf-8")
            second.write_text(json.dumps({"dash DIET": {}}), encoding="utf-8")
            with patch.object(
                monthly, "ADDITIONAL_EXPOSURES_FILE", first
            ), patch.object(
                monthly, "ADDITIONAL_EXPOSURES_V2_FILE", second
            ):
                with self.assertRaisesRegex(ValueError, "duplicate canonical"):
                    monthly.additional_exposure_entries()

    def test_mead_acid_override_and_redundant_parent_context_audit(self):
        self.assertEqual(
            monthly.hierarchy_ancestors("Mead acid"),
            ["Omega-9 fatty acids", "Polyunsaturated fat (PUFA)"],
        )
        contexts = {
            "1": {
                ("Mead acid", "Kidney cancer"),
                ("Omega-9 fatty acids", "Kidney cancer"),
                ("Polyunsaturated fat (PUFA)", "Kidney cancer"),
                ("Monounsaturated fat (MUFA)", "Kidney cancer"),
            },
            "2": {("Polyunsaturated fat (PUFA)", "Kidney cancer")},
        }
        records = monthly.dedupe_parent_search_contexts(contexts)
        self.assertEqual(len(records), 2)
        self.assertEqual(
            contexts["1"],
            {
                ("Mead acid", "Kidney cancer"),
                ("Monounsaturated fat (MUFA)", "Kidney cancer"),
            },
        )
        self.assertEqual(
            contexts["2"],
            {("Polyunsaturated fat (PUFA)", "Kidney cancer")},
        )
        self.assertTrue(all(record["reason"] for record in records))
        self.assertTrue(all(record["child_contexts"] for record in records))

    def test_combined_catalog_collision_is_one_current_additional_context(self):
        combined = monthly.exposure_terms("all")
        sources = monthly.exposure_catalog_sources("all")
        for name in ("Oleic acid", "Omega-9 fatty acids"):
            self.assertEqual(
                sum(value.casefold() == name.casefold() for value in combined),
                1,
            )
            canonical = next(
                value for value in combined if value.casefold() == name.casefold()
            )
            self.assertEqual(sources[canonical], "current+additional")

    def test_r3_preserves_r2_smoking_status_na(self):
        abstract = screening._normalise_extraction(extraction())
        self.assertEqual(abstract["smoking_status"], "NA")
        full_text = dict(abstract)
        full_text["smoking_status"] = "current smoker"
        merged = screening._merge_extraction_record(abstract, full_text)
        self.assertEqual(merged["smoking_status"], "NA")


if __name__ == "__main__":
    unittest.main()
