import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path

from scripts import parallel_review_security as security


class ParallelReviewSecurityTests(unittest.TestCase):
    def _valid_pair(self, output: Path):
        cache = output / "model_response_cache" / "claude_r2"
        cache.mkdir(parents=True)
        output_text = '{"results":[]}'
        common = {
            "receipt_id": "r1",
            "stage": "claude_r2",
            "model_requested": "claude-opus-5",
            "work_unit_key": "u1",
            "attempt": 1,
            "context_ids": ["1|Exposure|Disease"],
            "input_digest": "i1",
            "output_sha256": hashlib.sha256(output_text.encode()).hexdigest(),
            "response_cost_usd": "0.1",
            "validation_status": "valid",
            "scientific_result_accepted": True,
        }
        record = {
            **common,
            "output_text": output_text,
            "validated_results": [{"context_id": "1|Exposure|Disease"}],
        }
        security.atomic_write_json(cache / "u1_0001.json", record)
        security.atomic_write_json(
            output / "gateway_receipts.json", {"receipts": [common]}
        )
        return cache / "u1_0001.json", record, common

    def test_credentials_are_allowlisted_without_environment_export(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "mykey.env"
            path.write_text(
                "CORNELL_API_KEY=secret\n"
                "API_Base_URI=https://api.ai.it.cornell.edu/v1\n"
                "UNRELATED_SECRET=ignore\n",
                encoding="utf-8",
            )
            before = dict(os.environ)
            self.assertEqual(
                security.read_allowed_credentials(
                    path,
                    label="test",
                    names=("CORNELL_API_KEY", "API_Base_URI"),
                ),
                {
                    "CORNELL_API_KEY": "secret",
                    "API_Base_URI": "https://api.ai.it.cornell.edu/v1",
                },
            )
            self.assertEqual(dict(os.environ), before)
            link = Path(directory) / "linked.env"
            link.symlink_to(path)
            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                security.read_allowed_credentials(link, label="test")

    def test_url_redaction_and_atomic_write_are_fail_closed(self):
        self.assertEqual(
            security.validated_cornell_base_url(
                "https://api.ai.it.cornell.edu/v1/"
            ),
            "https://api.ai.it.cornell.edu/v1",
        )
        with self.assertRaises(RuntimeError):
            security.validated_cornell_base_url(
                "https://api.ai.it.cornell.edu.evil.example/v1"
            )
        redacted = security.redact_error(
            "Authorization: Bearer secret Cookie=session=abc api_key='other'"
        )
        self.assertNotIn("secret", redacted)
        self.assertNotIn("other", redacted)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "state.json"
            victim = root / "victim"
            victim.write_text("safe")
            target.with_suffix(".json.tmp").symlink_to(victim)
            security.atomic_write_json(target, {"ok": True})
            self.assertEqual(json.loads(target.read_text()), {"ok": True})
            self.assertEqual(victim.read_text(), "safe")

    def test_cache_receipt_status_and_acceptance_are_exact(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            cache_path, record, receipt = self._valid_pair(output)
            security.audit_cache_receipt_acceptance(output)
            receipt["validation_status"] = "received"
            security.atomic_write_json(
                output / "gateway_receipts.json", {"receipts": [receipt]}
            )
            with self.assertRaisesRegex(RuntimeError, "validation status differs"):
                security.audit_cache_receipt_acceptance(output)
            receipt["validation_status"] = "valid"
            record["scientific_result_accepted"] = False
            security.atomic_write_json(cache_path, record)
            security.atomic_write_json(
                output / "gateway_receipts.json", {"receipts": [receipt]}
            )
            with self.assertRaisesRegex(RuntimeError, "acceptance differs"):
                security.audit_cache_receipt_acceptance(output)

    def test_only_documented_interruption_receipt_may_be_unmatched(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            security.atomic_write_json(
                output / "gateway_receipts.json",
                {"receipts": [{"receipt_id": "orphan"}]},
            )
            with self.assertRaisesRegex(RuntimeError, "not an explicitly documented"):
                security.audit_cache_receipt_acceptance(output)
            security.atomic_write_json(
                output / "gateway_receipts.json",
                {
                    "receipts": [
                        {
                            "receipt_id": "orphan",
                            "billing_status": "unknown_after_process_interruption",
                        }
                    ]
                },
            )
            self.assertEqual(
                security.audit_cache_receipt_acceptance(output)[
                    "unmatched_receipts"
                ],
                1,
            )


if __name__ == "__main__":
    unittest.main()
