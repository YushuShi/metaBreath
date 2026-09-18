"""Opt-in local screening policy: one shared transport/schema retry per unit."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
import json


def install(engine, comparison):
    """Install in a local runner before dispatch; scientific validators stay intact."""
    native_units = engine._run_units_with_problem_deferral
    native_validated = engine._validated_call
    native_comparison = comparison._call_gateway_json
    monthly = comparison.monthly_evidence_update
    native_pmc_fetch = monthly.fetch_pmc_full_text
    from scripts import nonmalignant_reconciliation as reconciliation
    native_cached_operation = reconciliation._cached_operation

    def bounded_cached_operation(folder, request, operation, validator, retry_failed):
        """Astra/source receipts enforce two attempts across process resumes."""
        receipt_dir = folder / reconciliation.digest(request)
        while True:
            attempts = sorted(receipt_dir.glob('attempt-*.json'))
            if attempts:
                prior = json.loads(attempts[-1].read_text())
                if prior.get('status') != 'complete' and len(attempts) >= 2:
                    raise reconciliation.OperationalError(
                        'Initial request and one retry exhausted; retain this operational hold: '
                        + str(attempts[-1]))
            try:
                return native_cached_operation(folder, request, operation, validator, bool(attempts))
            except reconciliation.OperationalError:
                updated = sorted(receipt_dir.glob('attempt-*.json'))
                # Only a newly journaled operation failure may trigger the retry.
                # Corrupt/rebound cached receipts must stop without a new call.
                if len(updated) <= len(attempts) or len(updated) >= 2:
                    raise

    def bounded_units(*args, **kwargs):
        # The unit itself has already exhausted its initial request and retry.
        kwargs['revisit_deferred'] = False
        return native_units(*args, **kwargs)

    def bounded_validated(runtime, stage, system, prompt, usage, validator, *,
                          exposure_weights=None, on_usage=None, fallback_validator=None):
        if hasattr(runtime.client, 'with_options'):
            runtime = replace(runtime, client=runtime.client.with_options(max_retries=0))
        errors, retry_prompt, last_payload, last_error = [], prompt, None, None
        for _attempt in range(2):
            try:
                payload = engine.call_json(
                    runtime, stage, system, retry_prompt, usage,
                    exposure_weights=exposure_weights, on_usage=on_usage, max_attempts=1,
                )
                last_payload = payload
                engine._validate_raw_model_response_shape(payload, stage)
                return validator(payload)
            except engine.RECOVERABLE_SCREENING_PROBLEMS as exc:
                last_error = exc
                errors.append(str(exc))
                retry_prompt = (prompt + '\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n'
                                + str(exc) + '\nCorrect every listed contract violation and return the complete result set again.')
        if fallback_validator is not None and last_payload is not None:
            try:
                engine._validate_raw_model_response_shape(last_payload, stage)
                return fallback_validator(last_payload)
            except engine.ScreeningValidationError as exc:
                errors.append(str(exc))
        if last_error is not None and not isinstance(last_error, engine.ScreeningValidationError):
            raise last_error
        raise engine.ScreeningValidationError(
            f'{runtime.name} {stage} failed after one retry: ' + '; '.join(errors)
        )

    engine._run_units_with_problem_deferral = bounded_units
    engine._validated_call = bounded_validated
    comparison._call_gateway_json = partial(native_comparison, one_retry=True)
    monthly.fetch_pmc_full_text = partial(native_pmc_fetch, max_attempts=2)
    reconciliation._cached_operation = bounded_cached_operation

    def restore():
        engine._run_units_with_problem_deferral = native_units
        engine._validated_call = native_validated
        comparison._call_gateway_json = native_comparison
        monthly.fetch_pmc_full_text = native_pmc_fetch
        reconciliation._cached_operation = native_cached_operation

    return restore
