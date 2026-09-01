import json
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from scripts import monthly_evidence_update as monthly


class DiscoveryCheckpointTests(unittest.TestCase):
    end_date = "2026-08-29"
    exposure = "Tomato"
    cancer = "Test respiratory cancer"
    terms = {exposure: ["tomato"]}
    cancers = {cancer: '"test respiratory cancer"[Title/Abstract]'}

    def _audit(self, pmids=("123",)):
        count = len(pmids)
        return {
            "esearch_protocol_version": monthly.ESEARCH_PROTOCOL_VERSION,
            "requested_start_date": None,
            "effective_start_date": "0001-01-01",
            "requested_end_date": self.end_date,
            "reported_count": count,
            "retrieved_count": count,
            "unique_pmid_count": count,
            "esearch_requests": 1,
            "recursive_split_required": False,
            "recursive_windows": [
                {
                    "window_start": "0001-01-01",
                    "window_end": self.end_date,
                    "reported_count": count,
                    "retrieved_count": count,
                    "direct_esearch_requests": 1,
                    "split_required": False,
                }
            ],
        }

    def _scope(self, *, terms=None, cancers=None):
        stack = ExitStack()
        stack.enter_context(
            patch.object(monthly, "exposure_terms", return_value=terms or self.terms)
        )
        stack.enter_context(
            patch.object(
                monthly,
                "exposure_catalog_sources",
                return_value={self.exposure: "current"},
            )
        )
        stack.enter_context(
            patch.object(monthly, "CANCER_QUERIES", cancers or self.cancers)
        )
        stack.enter_context(
            patch.object(monthly, "configure_entrez", return_value="working")
        )
        stack.enter_context(patch.object(monthly, "saved_contexts", return_value=set()))
        return stack

    def _write_one_query_checkpoint(self, output):
        with self._scope(), patch.object(
            monthly,
            "entrez_search",
            return_value=(["123"], 1, self._audit()),
        ), patch.object(
            monthly,
            "entrez_fetch",
            side_effect=RuntimeError("simulated interruption before metadata"),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated interruption"):
                monthly.discover(None, self.end_date, output)
        progress = json.loads((output / "discovery_progress.json").read_text())
        self.assertEqual(len(progress["completed_queries"]), 1)
        return progress

    def test_completed_query_survives_efetch_failure_and_resumes_without_esearch(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            self._write_one_query_checkpoint(output)
            article = {
                "pmid": "123",
                "published_date": "2026-01-01",
                "journal_publication_date": "2026-01-01",
                "electronic_publication_date": "Unknown",
                "title": "Tomato and respiratory cancer",
                "abstract": "Eligible abstract.",
                "mesh": [],
            }
            with self._scope(), patch.object(
                monthly,
                "entrez_search",
                side_effect=AssertionError("completed ESearch must be reused"),
            ), patch.object(
                monthly,
                "entrez_fetch",
                return_value=({"123": article}, 1),
            ):
                packet = monthly.discover(None, self.end_date, output)

        self.assertEqual(packet["candidate_pmids"], 1)
        self.assertEqual(packet["ncbi_requests"]["esearch_jobs_resumed"], 1)
        self.assertEqual(
            packet["ncbi_requests"]["esearch_jobs_executed_this_run"], 0
        )
        self.assertEqual(packet["ncbi_requests"]["esearch_this_run"], 0)

    def test_tampered_pmid_digest_is_rejected_and_exact_query_reruns(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "run"
            progress = self._write_one_query_checkpoint(output)
            entry = next(iter(progress["completed_queries"].values()))
            entry["pmid_sha256"] = "0" * 64
            monthly.save_json(output / "discovery_progress.json", progress)
            article = {
                "pmid": "123",
                "published_date": "2026-01-01",
                "journal_publication_date": "2026-01-01",
                "electronic_publication_date": "Unknown",
            }
            with self._scope(), patch.object(
                monthly,
                "entrez_search",
                return_value=(["123"], 1, self._audit()),
            ) as search, patch.object(
                monthly,
                "entrez_fetch",
                return_value=({"123": article}, 1),
            ):
                packet = monthly.discover(None, self.end_date, output)

        self.assertEqual(search.call_count, 1)
        self.assertEqual(packet["ncbi_requests"]["esearch_jobs_resumed"], 0)
        self.assertEqual(
            packet["ncbi_requests"]["esearch_jobs_executed_this_run"], 1
        )

    def test_checkpoint_envelope_binds_cutoff_vocabulary_and_outcome_query(self):
        jobs = monthly.build_search_jobs(self.terms, self.cancers)
        fingerprint = monthly.discovery_query_fingerprint(jobs)
        base = {
            "schema_version": monthly.DISCOVERY_PROGRESS_SCHEMA_VERSION,
            "esearch_protocol_version": monthly.ESEARCH_PROTOCOL_VERSION,
            "publication_date_start": None,
            "publication_date_end": self.end_date,
            "selected_exposures": [self.exposure],
            "cancer_types": [self.cancer],
            "catalog_sources": {self.exposure: "current"},
            "outcome": "Incidence",
            "exposure_scope": "current",
            "revision_aware": False,
            "rollup_vitamin_k": False,
            "exposure_catalog_digest": monthly.exposure_catalog_digest(self.terms),
            "query_fingerprint": fingerprint,
            "completed_queries": {},
        }
        kwargs = {
            "start_date": None,
            "end_date": self.end_date,
            "selected_exposures": [self.exposure],
            "cancer_types": [self.cancer],
            "catalog_sources": {self.exposure: "current"},
            "exposure_scope": "current",
            "revision_aware": False,
            "rollup_vitamin_k": False,
            "exposure_catalog_digest": monthly.exposure_catalog_digest(self.terms),
            "query_fingerprint": fingerprint,
        }
        self.assertTrue(monthly.discovery_progress_is_reusable(base, **kwargs))
        for field, replacement in (
            ("publication_date_end", "2026-08-28"),
            ("exposure_catalog_digest", "0" * 64),
            ("query_fingerprint", "f" * 64),
            ("outcome", "Mortality"),
        ):
            tampered = dict(base)
            tampered[field] = replacement
            self.assertFalse(
                monthly.discovery_progress_is_reusable(tampered, **kwargs),
                field,
            )
        changed_vocabulary = monthly.build_search_jobs(
            {self.exposure: ["tomato extract"]}, self.cancers
        )
        changed_outcome_query = monthly.build_search_jobs(
            self.terms,
            {self.cancer: '"different respiratory outcome"[Title/Abstract]'},
        )
        self.assertNotEqual(
            fingerprint, monthly.discovery_query_fingerprint(changed_vocabulary)
        )
        self.assertNotEqual(
            fingerprint, monthly.discovery_query_fingerprint(changed_outcome_query)
        )

    def test_recursive_window_audit_tampering_is_not_reusable(self):
        query = monthly.build_search_jobs(self.terms, self.cancers)[0][2]
        entry = monthly.completed_discovery_entry(
            self.exposure,
            self.cancer,
            query,
            ["123"],
            1,
            self._audit(),
            start_date=None,
            end_date=self.end_date,
        )
        entry["search_audit"]["recursive_windows"][0]["retrieved_count"] = 2
        reusable = monthly.reusable_discovery_queries(
            {monthly.discovery_job_key(self.exposure, self.cancer): entry},
            [(self.exposure, self.cancer, query)],
            start_date=None,
            end_date=self.end_date,
        )
        self.assertEqual(reusable, {})

    def test_bounded_submission_cancels_queue_and_drains_running_success(self):
        started = []
        second_started = threading.Event()

        def worker(job):
            started.append(job)
            if job == 1:
                self.assertTrue(second_started.wait(timeout=1))
                raise RuntimeError("exhausted transient failure")
            second_started.set()
            time.sleep(0.02)
            return job * 10

        completed = []
        with self.assertRaisesRegex(RuntimeError, "exhausted transient failure"):
            for result in monthly.bounded_thread_results(
                [1, 2, 3, 4], worker, max_workers=2
            ):
                completed.append(result)

        self.assertEqual(set(started), {1, 2})
        self.assertEqual(completed, [(2, 20)])

    def test_runtime_wrapped_502_retries_but_http_400_stops(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        attempts = [
            RuntimeError(
                "Search Backend failed: Pubmed 2.0 search API: "
                "HTTP request returned 502 status."
            ),
            RuntimeError(
                "Search Backend failed: Pubmed 2.0 search API: "
                "HTTP request returned 502 status."
            ),
            FakeHandle(),
        ]
        with patch.object(
            monthly.Entrez, "esearch", side_effect=attempts
        ) as esearch, patch.object(
            monthly.Entrez,
            "read",
            return_value={"Count": "1", "IdList": ["123"]},
        ), patch.object(monthly.time, "sleep") as sleep:
            record, request_count = monthly._entrez_search_page(
                "example",
                monthly.date(2026, 1, 1),
                monthly.date(2026, 1, 1),
                retstart=0,
                retmax=monthly.ESEARCH_PAGE_SIZE,
            )

        self.assertEqual(record["IdList"], ["123"])
        self.assertEqual(request_count, 3)
        self.assertEqual(esearch.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

        with patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=RuntimeError("HTTP request returned 400 status."),
        ) as esearch, patch.object(monthly.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "after 1 request"):
                monthly._entrez_search_page(
                    "bad request",
                    monthly.date(2026, 1, 1),
                    monthly.date(2026, 1, 1),
                    retstart=0,
                    retmax=monthly.ESEARCH_PAGE_SIZE,
                )
        self.assertEqual(esearch.call_count, 1)
        sleep.assert_not_called()

    def test_completeness_failure_is_not_retried(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.object(
            monthly.Entrez, "esearch", return_value=FakeHandle()
        ) as esearch, patch.object(
            monthly.Entrez,
            "read",
            return_value={"Count": "2", "IdList": ["123", "123"]},
        ), patch.object(monthly.time, "sleep") as sleep:
            with self.assertRaisesRegex(
                RuntimeError, "1 unique PMIDs but Count reported 2"
            ):
                monthly._entrez_search_date_slice(
                    "example",
                    monthly.date(2026, 1, 1),
                    monthly.date(2026, 1, 1),
                    audit_windows=[],
                )
        self.assertEqual(esearch.call_count, 1)
        sleep.assert_not_called()

    def test_efetch_checkpoints_exact_batches_logs_failure_and_resumes(self):
        class FakeHandle:
            def __init__(self, record):
                self.record = record

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        pmids = ["1", "2", "3"]
        fetch_scope = monthly.discovery_fetch_scope(
            "a" * 64,
            "b" * 64,
            "c" * 64,
            pmids,
            batch_size=2,
        )
        calls = []

        def first_run_efetch(**kwargs):
            requested = str(kwargs["id"]).split(",")
            calls.append(requested)
            if requested == ["3"]:
                raise RuntimeError("HTTP request returned 400 status.")
            return FakeHandle(
                {
                    "PubmedArticle": [
                        {"pmid": pmid, "title": f"Article {pmid}"}
                        for pmid in requested
                    ],
                    "PubmedBookArticle": [],
                }
            )

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with patch.object(
                monthly.Entrez, "efetch", side_effect=first_run_efetch
            ), patch.object(
                monthly.Entrez, "read", side_effect=lambda handle: handle.record
            ), patch.object(
                monthly, "article_record", side_effect=lambda article: article
            ), patch.object(monthly, "wait_for_ncbi_request_slot"), patch.object(
                monthly.time, "sleep"
            ) as sleep:
                with self.assertRaisesRegex(
                    RuntimeError, "exact batch 1.*PMIDs=\\[3\\]"
                ):
                    monthly.entrez_fetch(
                        pmids,
                        checkpoint_output_dir=output,
                        checkpoint_scope=fetch_scope,
                    )

            self.assertEqual(calls, [["1", "2"], ["3"]])
            sleep.assert_not_called()
            checkpoint_dir, metadata_path, _ = monthly._discovery_fetch_paths(
                output, fetch_scope
            )
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            failure = json.loads(
                (checkpoint_dir / "failure_000000.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(metadata["status"], "failed")
            self.assertEqual(metadata["completed_batches"], 1)
            self.assertEqual(metadata["total_requests"], 2)
            self.assertEqual(failure["batch_index"], 1)
            self.assertEqual(failure["requested_pmids"], ["3"])
            self.assertFalse(failure["retryable"])

            calls.clear()

            def resumed_efetch(**kwargs):
                requested = str(kwargs["id"]).split(",")
                calls.append(requested)
                return FakeHandle(
                    {
                        "PubmedArticle": [
                            {"pmid": pmid, "title": f"Article {pmid}"}
                            for pmid in requested
                        ],
                        "PubmedBookArticle": [],
                    }
                )

            audit = {}
            with patch.object(
                monthly.Entrez, "efetch", side_effect=resumed_efetch
            ), patch.object(
                monthly.Entrez, "read", side_effect=lambda handle: handle.record
            ), patch.object(
                monthly, "article_record", side_effect=lambda article: article
            ), patch.object(monthly, "wait_for_ncbi_request_slot"):
                records, requests = monthly.entrez_fetch(
                    pmids,
                    checkpoint_output_dir=output,
                    checkpoint_scope=fetch_scope,
                    request_audit=audit,
                )

            self.assertEqual(calls, [["3"]])
            self.assertEqual(list(records), pmids)
            self.assertEqual(requests, 3)
            self.assertEqual(audit["requests_before_run"], 2)
            self.assertEqual(audit["requests_executed_this_run"], 1)
            self.assertEqual(audit["resumed_batches"], 1)
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["status"], "fetch_complete")
            self.assertEqual(metadata["completed_batches"], 2)
            self.assertEqual(metadata["failure_records"], 1)
            self.assertEqual(metadata["total_requests"], 3)

            first_batch = checkpoint_dir / "batch_000000.json"
            tampered = json.loads(first_batch.read_text(encoding="utf-8"))
            tampered["articles"][0]["title"] = "tampered"
            first_batch.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaisesRegex(
                RuntimeError, "invalid, stale, or tampered batch"
            ):
                monthly.load_discovery_fetch_checkpoint(
                    output, fetch_scope, pmids
                )

    def test_efetch_completeness_failure_writes_no_batch(self):
        class FakeHandle:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        pmids = ["123"]
        scope = monthly.discovery_fetch_scope(
            "1" * 64, "2" * 64, "3" * 64, pmids
        )
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            with patch.object(
                monthly.Entrez, "efetch", return_value=FakeHandle()
            ) as efetch, patch.object(
                monthly.Entrez,
                "read",
                return_value={"PubmedArticle": [], "PubmedBookArticle": []},
            ), patch.object(monthly, "wait_for_ncbi_request_slot"), patch.object(
                monthly.time, "sleep"
            ) as sleep:
                with self.assertRaisesRegex(RuntimeError, "exact batch 0"):
                    monthly.entrez_fetch(
                        pmids,
                        checkpoint_output_dir=output,
                        checkpoint_scope=scope,
                    )

            checkpoint_dir, _, _ = monthly._discovery_fetch_paths(output, scope)
            self.assertEqual(efetch.call_count, 1)
            sleep.assert_not_called()
            self.assertFalse((checkpoint_dir / "batch_000000.json").exists())
            failure = json.loads(
                (checkpoint_dir / "failure_000000.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(failure["requested_pmids"], pmids)
            self.assertFalse(failure["retryable"])

    def test_efetch_runtime_502_retries_and_counts_each_attempt(self):
        class FakeHandle:
            def __init__(self, record):
                self.record = record

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with patch.object(
            monthly.Entrez,
            "efetch",
            side_effect=[
                RuntimeError("HTTP request returned 502 status."),
                FakeHandle(
                    {
                        "PubmedArticle": [{"pmid": "123"}],
                        "PubmedBookArticle": [],
                    }
                ),
            ],
        ) as efetch, patch.object(
            monthly.Entrez, "read", side_effect=lambda handle: handle.record
        ), patch.object(
            monthly, "article_record", side_effect=lambda article: article
        ), patch.object(
            monthly, "wait_for_ncbi_request_slot"
        ) as wait, patch.object(monthly.time, "sleep") as sleep:
            records, requests = monthly.entrez_fetch(["123"])

        self.assertEqual(records, {"123": {"pmid": "123"}})
        self.assertEqual(requests, 2)
        self.assertEqual(efetch.call_count, 2)
        self.assertEqual(wait.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_rejected_api_key_is_cleared_before_public_efetch(self):
        with patch.object(monthly, "load_dotenv"), patch.dict(
            monthly.os.environ,
            {
                "NCBI_EMAIL": "test@example.org",
                "NCBI_API_KEY": "rejected-key",
                "MONTHLY_REQUIRE_VALID_NCBI_KEY": "false",
            },
            clear=True,
        ), patch.object(
            monthly.Entrez,
            "esearch",
            side_effect=RuntimeError("HTTP request returned 400 status."),
        ):
            status = monthly.configure_entrez()

        self.assertEqual(status, "rejected_http_400")
        self.assertIsNone(monthly.Entrez.api_key)

    def test_ncbi_socket_timeout_is_bounded_and_configurable(self):
        with patch.dict(
            monthly.os.environ, {"NCBI_REQUEST_TIMEOUT_SECONDS": "45"}
        ), patch.object(monthly.socket, "setdefaulttimeout") as set_timeout:
            configured = monthly.configure_ncbi_socket_timeout()

        self.assertEqual(configured, 45.0)
        set_timeout.assert_called_once_with(45.0)


if __name__ == "__main__":
    unittest.main()
