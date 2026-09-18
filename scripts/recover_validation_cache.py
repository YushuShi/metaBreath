"""Recover paid R2 responses before regrouping missing contexts on local resume."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict


def contracted_prompt(review, prompt, feedback="", *, schema_stage="second"):
    schema = review.dual_screening.response_schema(schema_stage)
    correction = ("\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n" + feedback
                  + "\nCorrect every violation and return the complete result set.") if feedback else ""
    return (prompt + correction
            + "\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. "
            "Include every required property, use null for unavailable values, and do not add prose.\n"
            + json.dumps(schema["schema"], ensure_ascii=False, separators=(",", ":")))


def recover(review, output_dir, expected, article_by_pmid, progress, *, proof=None, persist=True):
    """Return source-bound missing rows and holds; never edit raw caches or receipts.

    Request hashes bind the exact current abstract, context set, prompt, schema,
    and model. Raw JSON must still pass the native validator and reproduce the
    saved canonical rows. Competing responses are retained as explicit holds.
    """
    variants, sources, rejected = defaultdict(dict), defaultdict(list), []
    cache_dir = output_dir / "model_response_cache" / "claude_r2"
    records = [(path, review.load_json(path, {})) for path in sorted(cache_dir.glob("*.json"))]
    receipts = defaultdict(list)
    for receipt in review.load_json(output_dir/'gateway_receipts.json', {}).get('receipts', []):
        receipts[receipt.get('receipt_id')].append(receipt)
    schema = review.dual_screening.response_schema("second")
    for path, record in records:
        ids = record.get("context_ids") or []
        if (record.get("validation_status") != "valid" or not ids
                or not set(ids).issubset(expected)):
            continue
        key = review._work_unit_key("claude_r2", ids)
        unit_expected = {cid: expected[cid] for cid in sorted(ids)}
        pmids = list(dict.fromkeys(str(expected[cid]["pmid"]) for cid in sorted(ids)))
        prompt = review._r2_prompt([article_by_pmid[pmid] for pmid in pmids], unit_expected)
        feedbacks = {""} | {
            str(previous.get("validation_error")) for _, previous in records
            if previous.get("work_unit_key") == key and previous.get("validation_error")
            and int(previous.get("attempt") or 0) < int(record.get("attempt") or 0)
        }
        digests = {review.stable_digest({"stage": "claude_r2", "model": review.CLAUDE_R2_MODEL,
                    "api_style": "chat_completions", "system": review.dual_screening.SECOND_SYSTEM,
                    "input": contracted_prompt(review, prompt, feedback), "schema": schema})
                   for feedback in feedbacks}
        try:
            if record.get("work_unit_key") != key or record.get("input_digest") not in digests:
                raise ValueError("cached request is not bound to the current source/prompt/model")
            if record.get('model_reported') != review.CLAUDE_R2_MODEL:
                raise ValueError('cached response reports another provider model')
            matching = receipts.get(record.get('receipt_id'), [])
            if len(matching) != 1 or any(matching[0].get(field) != record.get(field) for field in (
                'input_digest','output_sha256','context_ids','model_requested','model_reported',
                'validation_status','scientific_result_accepted','work_unit_key','attempt')):
                raise ValueError('cached response lacks its exact agreeing gateway receipt')
            if record.get('scientific_result_accepted') is not True:
                raise ValueError('cached response is not accepted')
            text = record.get("output_text") or ""
            if hashlib.sha256(text.encode()).hexdigest() != record.get("output_sha256"):
                raise ValueError("cached output hash differs")
            rows = review._validate_r2_payload(review.dual_screening.json_from_text(text), unit_expected)
            if rows != record.get("validated_results"):
                raise ValueError("cached canonical rows differ from strict raw-response replay")
        except Exception as exc:
            rejected.append({"source_path": str(path), "context_ids": ids,
                             "reason": review.safe_error(exc)})
            continue
        for row in rows:
            cid = row["context_id"]
            variants[cid][review.stable_digest(row)] = row
            sources[cid].append(str(path))
    recovered, held = {}, {}
    for cid, choices in variants.items():
        if cid in progress:
            continue
        if len(choices) == 1:
            recovered[cid] = next(iter(choices.values()))
        else:
            held[cid] = {"reason": "competing source-bound validated responses",
                         "source_paths": sources[cid]}
    # A durable paid response that cannot be rebound is an audit hold, never an
    # excuse to silently buy another response for the same missing context.
    for item in rejected:
        for cid in item["context_ids"]:
            if cid not in progress and cid not in recovered:
                held.setdefault(cid, {"reason": item["reason"], "source_paths": []})["source_paths"].append(item["source_path"])
    audit = {"schema_version": 1, "updated_at": review.now(),
             "recovered_context_ids": sorted(recovered), "holds": held,
             "rejected_cache_records": rejected, "scientific_disposition_created_for_holds": False,
             "source_bound_result_digests": {cid: sorted(rows) for cid, rows in variants.items()},
             "scientific_variant_counts": {cid: len({review.stable_digest({k:v for k,v in row.items() if k != 'reason'})
                 for row in rows.values()}) for cid, rows in variants.items()}}
    if proof is not None:
        proof.update(audit)
    if persist:
        review.save_json(output_dir / "cache_recovery_audit.json", audit)
    return recovered, held
