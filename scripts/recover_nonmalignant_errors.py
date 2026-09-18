#!/usr/bin/env python3
"""Retry unresolved nonmalignant R1 PMIDs once and start primary R2.

The native validators, models and per-call schema repair remain unchanged.
Persistent operational failures stay in the original campaign and error ledger.
Only a separately sealed, explicitly incomplete-coverage projection can proceed.
This command never finalizes, reconciles or publishes scientific results.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import run_nonmalignant_extension as campaign

RECOVERY = 'error_recovery_2026-09-11'


def now():
    return datetime.now().astimezone().isoformat()


def snapshot(source, destination):
    """Freeze the first source bytes; later live progress intentionally may differ."""
    if not source.exists():
        return None
    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(source.read_bytes())
    return campaign.file_hash(destination)


def prepare_partial_r1(run, destination, engine, runtime):
    """Project validated rows without inventing decisions or changing evidence."""
    candidates = campaign.read(run/'candidates.json')
    progress = campaign.read(run/'chatgpt_first_screen_progress.json')
    completed = engine.validate_first_stage_packet(candidates, progress, runtime, progress=True)
    expected = engine.expected_contexts(candidates)
    missing = sorted(set(expected) - set(completed))
    if not missing or not completed:
        raise RuntimeError('Partial continuation requires both completed and deferred R1 contexts')
    ledger = campaign.read(run/'screening_problem_ledger.json', {})
    pending = [row for row in ledger.get('pending', [])
               if row.get('track') == 'chatgpt' and row.get('stage') == 'first'
               and row.get('model') == runtime.first_model]
    logged = {cid for row in pending for cid in row.get('context_ids', [])}
    if not set(missing).issubset(logged):
        raise RuntimeError('Unresolved contexts lack a matching explicit operational error ledger')
    projected = copy.deepcopy(candidates)
    projected['articles'] = []
    for original in candidates['articles']:
        article = copy.deepcopy(original)
        article['candidate_contexts'] = [c for c in article['candidate_contexts']
            if f"{article['pmid']}|{c['exposure']}|{c['cancer']}" in completed]
        if article['candidate_contexts']:
            projected['articles'].append(article)
    projected.update(candidate_contexts=len(completed), candidate_pmids=len(projected['articles']))
    coverage = {
        'campaign': campaign.RUN_NAME, 'coverage_status': 'incomplete_operational_deferrals',
        'campaign_complete': False, 'publication_allowed': False,
        'original_contexts': len(expected), 'completed_r1_contexts': len(completed),
        'deferred_contexts': len(missing), 'deferred_context_ids': missing,
        'deferred_outcomes': 'No scientific PASS, FAIL, inclusion or exclusion decision',
        'source_sha256': {name: campaign.file_hash(run/name) for name in
            ('campaign_manifest.json', 'candidates.json', 'chatgpt_first_screen_progress.json',
             'screening_problem_ledger.json')},
        'r1_model': runtime.first_model,
        'source_result_units': {cid: progress['result_units'][cid] for cid in sorted(completed)},
    }
    projected['operational_coverage'] = coverage
    if set(engine.expected_contexts(projected)) != set(completed):
        raise RuntimeError('Candidate projection differs from exact validated R1 coverage')
    results = [copy.deepcopy(completed[cid]) for cid in sorted(completed)]
    packet = {
        'schema_version': engine.SCREENING_PACKET_SCHEMA_VERSION,
        'created_at': progress.get('updated_at'), 'track': runtime.name,
        'model': runtime.first_model, 'protocol_version': engine.SCREENING_PROTOCOL_VERSION,
        'input_digest': engine.first_input_digest(projected, runtime.first_model),
        'source_candidates': len(projected['articles']), 'source_contexts': len(completed),
        'pass': sum(row['decision'] == 'PASS' for row in results),
        'fail': sum(row['decision'] == 'FAIL' for row in results),
        # Historical R1 costs remain charged only to their original parent run.
        'usage': engine.empty_usage(runtime.first_model),
        'inherited_usage_sha256': engine.digest_json(progress['usage']),
        'operational_coverage': coverage, 'results': results,
    }
    engine.seal_stage_packet(packet, stage='first', model=runtime.first_model,
                             results=results, expected_context_ids=completed)
    engine.validate_first_stage_packet(projected, packet, runtime)
    for name in coverage['source_sha256']:
        saved = destination/'source_snapshot'/name
        snapshot(run/name, saved)
        if campaign.file_hash(saved) != coverage['source_sha256'][name]:
            raise RuntimeError('Partial continuation source snapshot changed')
    campaign.write(destination/'coverage_manifest.json', coverage, immutable=True)
    campaign.write(destination/'candidates.json', projected, immutable=True)
    campaign.write(destination/'first_screen.json', packet, immutable=True)
    campaign.write(destination/'chatgpt_first_screen.json', packet, immutable=True)
    return coverage


def verify_partial_r1(destination, engine, runtime):
    coverage = campaign.read(destination/'coverage_manifest.json', {})
    if coverage.get('coverage_status') != 'incomplete_operational_deferrals' or coverage.get('publication_allowed') is not False:
        raise RuntimeError('Missing explicit incomplete-coverage continuation manifest')
    for name, checksum in coverage['source_sha256'].items():
        if campaign.file_hash(destination/'source_snapshot'/name) != checksum:
            raise RuntimeError('Partial continuation source snapshot changed')
    source = campaign.read(destination/'source_snapshot/candidates.json')
    progress = campaign.read(destination/'source_snapshot/chatgpt_first_screen_progress.json')
    original = engine.validate_first_stage_packet(source, progress, runtime, progress=True)
    candidates = campaign.read(destination/'candidates.json')
    packet = campaign.read(destination/'first_screen.json')
    retained = engine.validate_first_stage_packet(candidates, packet, runtime)
    if original != retained or candidates.get('operational_coverage') != coverage or packet.get('operational_coverage') != coverage:
        raise RuntimeError('Partial continuation detached from original validated R1 rows')
    # Evidence text, identities and metadata must match the frozen parent input.
    wanted = copy.deepcopy(source)
    wanted['articles'] = []
    for original_article in source['articles']:
        article = copy.deepcopy(original_article)
        article['candidate_contexts'] = [c for c in article['candidate_contexts']
            if f"{article['pmid']}|{c['exposure']}|{c['cancer']}" in retained]
        if article['candidate_contexts']:
            wanted['articles'].append(article)
    wanted.update(candidate_contexts=len(retained), candidate_pmids=len(wanted['articles']), operational_coverage=coverage)
    if candidates != wanted or packet != campaign.read(destination/'chatgpt_first_screen.json'):
        raise RuntimeError('Partial continuation candidate evidence or canonical packet changed')
    return coverage


def recover_r1(run, audit, monthly, engine, runtime):
    receipt = campaign.read(audit/'r1_retry_receipt.json')
    if receipt:
        destination = run if receipt['destination'] == '.' else run/receipt['destination']
        if receipt['remaining_contexts']:
            verify_partial_r1(destination, engine, runtime)
        else:
            engine.validate_first_stage_packet(campaign.read(run/'candidates.json'), campaign.read(run/'first_screen.json'), runtime)
        return destination, receipt
    candidates = campaign.read(run/'candidates.json')
    expected = engine.expected_contexts(candidates)
    started = campaign.read(audit/'retry_started.json')
    if started:
        for name, checksum in started['source_sha256'].items():
            if campaign.file_hash(audit/'before_retry'/name) != checksum:
                raise RuntimeError('Recovery original checkpoint snapshot changed')
        frozen = campaign.read(audit/'before_retry/candidates.json')
        if candidates != frozen:
            raise RuntimeError('Recovery candidates changed since the original retry started')
        checkpoint = campaign.read(audit/'before_retry/chatgpt_first_screen_progress.json')
        packet = checkpoint or campaign.read(audit/'before_retry/first_screen.json')
        prior = engine.validate_first_stage_packet(candidates, packet, runtime, progress=bool(checkpoint))
        missing_before = sorted(set(expected) - set(prior))
        if started['context_ids'] != missing_before or started['completed_contexts_preserved'] != len(prior):
            raise RuntimeError('Recovery start receipt differs from its original checkpoint snapshot')
    else:
        checkpoint = campaign.read(run/'chatgpt_first_screen_progress.json')
        packet = checkpoint or campaign.read(run/'first_screen.json')
        prior = engine.validate_first_stage_packet(candidates, packet, runtime, progress=bool(checkpoint))
        missing_before = sorted(set(expected) - set(prior))
        for name in ('candidates.json', 'chatgpt_first_screen_progress.json', 'first_screen.json',
                     'screening_problem_ledger.json', 'run_status.json'):
            snapshot(run/name, audit/'before_retry'/name)
        started = {
            'started_at': now(), 'context_ids': missing_before,
            'completed_contexts_preserved': len(prior), 'batch_size_pmids': 1,
            'end_of_pass_revisit': False, 'native_schema_repair': True,
            'models_and_scientific_criteria_changed': False,
            'source_sha256': {path.name: campaign.file_hash(path)
                              for path in sorted((audit/'before_retry').glob('*.json'))},
        }
        campaign.write(audit/'retry_started.json', started, immutable=True)
    try:
        monthly.first_screen(run, batch_size=1, revisit_deferred=False)
    except engine.UnresolvedScreeningProblems:
        destination = audit/'completed_r1_continuation'
        coverage = prepare_partial_r1(run, destination, engine, runtime)
        after = engine.validate_first_stage_packet(candidates,
            campaign.read(run/'chatgpt_first_screen_progress.json'), runtime, progress=True)
        remaining = coverage['deferred_contexts']
    else:
        destination = run
        after = engine.validate_first_stage_packet(candidates, campaign.read(run/'first_screen.json'), runtime)
        remaining = 0
        campaign.seal_stage_receipt(run, 'r1')
    if any(after.get(cid) != row for cid, row in prior.items()):
        raise RuntimeError('Recovery changed a previously completed R1 scientific decision')
    receipt = {'finished_at': now(), 'original_contexts': len(expected),
        'retry_contexts': len(missing_before), 'resolved_contexts': len(after)-len(prior),
        'remaining_contexts': remaining, 'r1_pass': sum(row['decision']=='PASS' for row in after.values()),
        'destination': str(destination.relative_to(run)),
        'coverage_status': 'complete_r1' if not remaining else 'incomplete_operational_deferrals',
        'campaign_complete': False, 'publication_allowed': False}
    campaign.write(audit/'r1_retry_receipt.json', receipt, immutable=True)
    return destination, receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', choices=('retry-r1', 'retry-and-r2'), default='retry-and-r2')
    args = parser.parse_args(argv)
    run = ROOT/'data/monthly_updates'/campaign.RUN_NAME
    audit = run/RECOVERY
    with (run/'.extension.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monthly, comparison, engine, is_gut = campaign.configure_campaign(run, campaign.DEFAULT_END)
        if is_gut:
            raise RuntimeError('This recovery command is scoped to metaBreath only')
        baseline = ROOT/'outputs'/campaign.RUN_NAME/'preservation_baseline.json'
        campaign.preservation_check(baseline, run/'preservation_check.json')
        campaign.discover_once(run, monthly, engine, is_gut, campaign.DEFAULT_END)
        campaign.configure_credentials(comparison, is_gut)
        runtime = monthly._runtime_stub('chatgpt')
        destination, receipt = recover_r1(run, audit, monthly, engine, runtime)
        print(json.dumps({'stage': 'r1-retry', **receipt}), flush=True)
        state = campaign.read(run/'run_status.json', {'stages': {}})
        state['stages']['r1'] = {'status': 'complete' if not receipt['remaining_contexts'] else 'partial_operational_deferrals',
                                'completed_contexts': receipt['original_contexts']-receipt['remaining_contexts'],
                                'deferred_contexts': receipt['remaining_contexts']}
        state.update(status='continuing', current_stage='r2', updated_at=now(),
                     recovery_receipt=str((audit/'r1_retry_receipt.json').relative_to(run)),
                     active_screening_directory=str(destination), campaign_complete=False)
        state.pop('next_action', None)
        campaign.write(run/'run_status.json', state)
        if args.stage == 'retry-r1':
            return 0
        # Configure cost isolation to the explicit continuation directory if needed.
        if destination != run:
            campaign.configure_campaign(destination, campaign.DEFAULT_END)
            verify_partial_r1(destination, engine, runtime)
        state['stages']['r2'] = {'status': 'running', 'directory': str(destination)}
        campaign.write(run/'run_status.json', state)
        try:
            monthly.second_screen(destination, batch_size=1)
            campaign.validate_completed_stage(destination, 'r2', monthly, comparison, engine, is_gut)
            campaign.seal_stage_receipt(destination, 'r2')
        except Exception as exc:
            state['stages']['r2'] = {'status': 'blocked', 'error_type': type(exc).__name__,
                'reason': comparison.safe_error(exc), 'directory': str(destination)}
            state.update(status='blocked', updated_at=now())
            campaign.write(run/'run_status.json', state)
            campaign.write(audit/'next_stage_status.json', state['stages']['r2'])
            campaign.preservation_check(baseline, run/'preservation_check.json')
            raise
        state['stages']['r2'] = {'status': 'complete', 'directory': str(destination)}
        state.update(status='stage_complete', updated_at=now(), next_action='Proceed to independent validation R2.')
        campaign.write(run/'run_status.json', state)
        campaign.write(audit/'next_stage_status.json', state['stages']['r2'])
        campaign.preservation_check(baseline, run/'preservation_check.json')
        campaign.report(run)
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
