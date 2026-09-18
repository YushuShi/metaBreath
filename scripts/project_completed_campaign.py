"""Project fully reviewed common contexts without modifying source evidence."""
from __future__ import annotations
import copy
import shutil
from collections import Counter
from pathlib import Path
from scripts import run_nonmalignant_extension as campaign


def _rows(packet):
    return packet.get('results') or list((packet.get('results_by_context') or {}).values())


def _primary_sources(run, engine, packet):
    sources = {}
    for pmcid, entry in packet['source_manifest'].items():
        source = copy.deepcopy(entry)
        source.update(text='', receipt={})
        if engine._complete_pmc_manifest_entry(entry):
            source['text'], source['receipt'] = engine.load_verified_pmc_source(
                run/'full_text', pmcid=pmcid, pmid=entry['pmid'])
        sources[pmcid] = source
    return sources


def project(run, destination, monthly, comparison, engine, additional_holds):
    """Create a native-validated complete subset with an incomplete coverage receipt."""
    run, destination = Path(run), Path(destination)
    if destination.exists():
        raise RuntimeError('Refusing to overwrite an existing scientific projection')
    runtime = monthly._runtime_stub('chatgpt')
    names = ['candidates.json', 'first_screen.json', 'second_screen.json',
             'validation/claude_r2_results.json']
    third_name = ('chatgpt_full_text_review.json' if (run/'chatgpt_full_text_review.json').exists()
                  else 'chatgpt_full_text_review_progress.json')
    vthird_name = ('validation/gemini_r3_results.json' if (run/'validation/gemini_r3_results.json').exists()
                   else 'validation/gemini_r3_progress.json')
    names += [third_name, vthird_name, 'validation/r3_source_manifest.json']
    names += ['validation/gateway_receipts.json', 'validation/r1_pass_candidates.json',
              'validation/r1_pass_packet.json']
    names += [str(path.relative_to(run)) for path in
              sorted((run/'validation/model_response_cache').rglob('*.json'))]
    source_hashes = {name: campaign.file_hash(run/name) for name in names}
    candidates, first, second = (campaign.read(run/name) for name in names[:3])
    first_rows = engine.validate_first_stage_packet(candidates, first, runtime)
    second_rows = engine.validate_second_stage_packet(candidates, first, second, runtime)
    third, vsecond, vthird = (campaign.read(run/name) for name in
        (third_name, 'validation/claude_r2_results.json', vthird_name))
    sources = _primary_sources(run, engine, third)
    third_rows = engine.validate_full_text_packet_lineage(second, third, 'chatgpt', runtime.full_text_model,
        sources=sources, output_dir=run, progress=third_name.endswith('_progress.json'))
    campaign.validate_validation_packets(run, monthly, comparison, engine, False, require_r3=False)
    vsecond_rows = {r['context_id']: r for r in vsecond['results']}
    from scripts.recover_validation_cache import recover
    prepared_candidates = campaign.read(run/'validation/r1_pass_candidates.json')
    proof = {}
    recover(comparison, run/'validation', engine.expected_contexts(prepared_candidates),
        {str(row['pmid']):row for row in prepared_candidates['articles']}, {}, proof=proof, persist=False)
    for cid, row in vsecond_rows.items():
        if comparison.stable_digest(row) not in proof['source_bound_result_digests'].get(cid, []):
            additional_holds.setdefault(cid, {'stage':'validation-r2','reason':'Saved row lacks exact source-bound raw response proof'})
        elif proof['scientific_variant_counts'][cid] > 1:
            additional_holds.setdefault(cid, {'stage':'validation-r2','reason':'Competing source-bound scientific responses require explicit review'})
    vthird_rows = {r['context_id']: r for r in _rows(vthird)}
    from scripts.prove_validation_r3 import prove
    r3_proof = prove(comparison, run/'validation', vsecond_rows)
    for cid, row in vthird_rows.items():
        if comparison.stable_digest(row) not in r3_proof['source_bound_result_digests'].get(cid, []):
            additional_holds.setdefault(cid, {'stage':'validation-r3','reason':'Saved full-text row lacks exact raw-response proof'})
        elif r3_proof['scientific_variant_counts'][cid] > 1:
            additional_holds.setdefault(cid, {'stage':'validation-r3','reason':'Competing full-text responses require explicit review'})
    vmanifest = campaign.read(run/'validation/r3_source_manifest.json', {})
    comparison._validate_r3_source_proofs(vthird_rows.values(), vmanifest, exact_coverage=False)
    holds = copy.deepcopy(additional_holds)
    for cid, row in first_rows.items():
        if row['decision'] == 'FAIL':
            continue
        if cid not in second_rows or cid not in vsecond_rows:
            holds.setdefault(cid, {'stage': 'r2', 'reason': 'One reviewer lacks an accepted R2 decision'})
        elif engine.full_text_gate(second_rows[cid]) and cid not in third_rows:
            holds.setdefault(cid, {'stage': 'r3', 'reason': 'Primary full-text review is unresolved'})
        elif vsecond_rows[cid].get('full_text_eligible') and cid not in vthird_rows:
            holds.setdefault(cid, {'stage': 'validation-r3', 'reason': 'Independent full-text review is unresolved'})
    if not set(holds).issubset(first_rows):
        raise RuntimeError('A held context is outside the source candidate set')
    kept = set(first_rows) - set(holds)
    if not kept or not holds:
        raise RuntimeError('Interim projection requires covered and held contexts')
    destination.mkdir(parents=True)
    for name in names:
        target = destination/'source_snapshot'/name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(run/name, target)
    for name in ('full_text', 'validation/full_text_cache'):
        if (run/name).exists():
            shutil.copytree(run/name, destination/name)
    for name in ('screening_config.json', 'campaign_manifest.json'):
        if (run/name).exists():
            shutil.copy2(run/name, destination/name)
    coverage = {'schema_version': 1, 'campaign': campaign.RUN_NAME,
        'coverage_status': 'incomplete_screening_with_review_holds', 'campaign_complete': False,
        'publication_allowed': False, 'original_contexts': len(first_rows),
        'original_r1_pass_contexts': first['pass'], 'covered_contexts': len(kept),
        'held_contexts': len(holds), 'holds': holds,
        'original_source_directory': str(run.resolve()), 'source_sha256': source_hashes,
        'new_screening_calls_in_projection': 0, 'held_scientific_dispositions_created': False}
    projected = copy.deepcopy(candidates)
    projected['articles'] = []
    for article in candidates['articles']:
        value = copy.deepcopy(article)
        value['candidate_contexts'] = [ctx for ctx in value['candidate_contexts']
            if engine.context_id(str(article['pmid']), ctx['exposure'], ctx['cancer']) in kept]
        if value['candidate_contexts']:
            projected['articles'].append(value)
    projected.update(candidate_contexts=len(kept), candidate_pmids=len(projected['articles']), operational_coverage=coverage)
    expected = engine.expected_contexts(projected)
    if set(expected) != kept:
        raise RuntimeError('Candidate projection changed exact context coverage')
    pfirst = copy.deepcopy(first)
    rows = [copy.deepcopy(first_rows[cid]) for cid in sorted(kept)]
    passed = {row['context_id'] for row in rows if row['decision'] == 'PASS'}
    pfirst.update(results=rows, input_digest=engine.first_input_digest(projected, runtime.first_model),
        source_candidates=len(projected['articles']), source_contexts=len(kept),
        **{'pass':len(passed),'fail':len(kept)-len(passed)})
    engine.seal_stage_packet(pfirst, stage='first', model=runtime.first_model, results=rows, expected_context_ids=kept)
    engine.validate_first_stage_packet(projected, pfirst, runtime)
    psecond = copy.deepcopy(second)
    rows = [copy.deepcopy(second_rows[cid]) for cid in sorted(passed)]
    psecond.update(results=rows, input_digest=engine.second_input_digest(projected, pfirst, runtime.second_model),
        source_first_input_digest=pfirst['input_digest'], source_first_screen_pass=len(passed),
        include=sum(row['eligibility']=='INCLUDE' for row in rows), exclude=sum(row['eligibility']=='EXCLUDE' for row in rows),
        needs_full_text=sum(bool(row['needs_full_text']) for row in rows),
        pmcid_full_text_candidates=sum(bool(row['full_text_eligible']) for row in rows))
    engine.seal_stage_packet(psecond, stage='second', model=runtime.second_model, results=rows, expected_context_ids=passed)
    engine.validate_second_stage_packet(projected, pfirst, psecond, runtime)
    gated = {cid for cid in passed if engine.full_text_gate(second_rows[cid])}
    rows = [copy.deepcopy(third_rows[cid]) for cid in sorted(gated)]
    manifest = {key:value for key,value in third['source_manifest'].items()
                if key in {second_rows[cid]['pmcid'] for cid in gated}}
    pthird = {'track':'chatgpt','model':runtime.full_text_model,'created_at':engine.utc_now(),
        'protocol_version':engine.SCREENING_PROTOCOL_VERSION,
        'input_digest':engine.full_text_input_digest(psecond,runtime.full_text_model,manifest,{}),
        'source_second_model':psecond['model'],'source_second_input_digest':psecond['input_digest'],
        'source_manifest':manifest,'manual_adjudications_digest':engine.digest_json({}),
        'contexts':len(rows),'status_counts':dict(Counter(row['full_text_status'] for row in rows)),
        'manual_full_text_adjudications':0,'usage':copy.deepcopy(third['usage']),'results':rows}
    engine.seal_stage_packet(pthird,stage='full_text',model=runtime.full_text_model,results=rows,expected_context_ids=gated)
    engine.validate_full_text_packet_lineage(psecond,pthird,'chatgpt',runtime.full_text_model,output_dir=destination)
    for name,value in [('coverage_manifest.json',coverage),('candidates.json',projected),
        ('first_screen.json',pfirst),('chatgpt_first_screen.json',pfirst),('second_screen.json',psecond),
        ('chatgpt_second_screen.json',psecond),('full_text_review.json',pthird),('chatgpt_full_text_review.json',pthird)]:
        campaign.write(destination/name,value,immutable=True)
    prepared = campaign.prepare_validation(destination,monthly,comparison,engine,False)
    pvsecond = copy.deepcopy(vsecond)
    pvsecond.update(results=[copy.deepcopy(vsecond_rows[cid]) for cid in sorted(passed)],
        source_first_input_digest=prepared['input_digest'],expected_contexts=len(passed),completed_contexts=len(passed),status='complete')
    vgated = {cid for cid in passed if vsecond_rows[cid].get('full_text_eligible')}
    pvthird = copy.deepcopy(vthird)
    vrows = [copy.deepcopy(vthird_rows[cid]) for cid in sorted(vgated)]
    manifest = {key:value for key,value in vmanifest.items() if key in {row['pmcid'] for row in vrows}}
    pvthird.update(results=vrows,status='complete',known_gated_contexts=len(vgated),completed_contexts=len(vrows),
        source_manifest_digest=comparison.stable_digest(manifest),terminal_source_deferral_contexts=0)
    for name,value in [('claude_r2_results.json',pvsecond),('gemini_r3_results.json',pvthird),('r3_source_manifest.json',manifest)]:
        campaign.write(destination/'validation'/name,value,immutable=True)
    for stage in ('r1','r2','validation-r2','validation-r3'):
        campaign.validate_completed_stage(destination,stage,monthly,comparison,engine,False)
        campaign.seal_stage_receipt(destination,stage)
    monthly.finalize_evidence(destination,destination/'reports')
    campaign.validate_completed_stage(destination,'r3',monthly,comparison,engine,False)
    campaign.seal_stage_receipt(destination,'r3')
    campaign.normalized_packets(destination,monthly,comparison,engine,False)
    if any(campaign.file_hash(run/name)!=digest for name,digest in source_hashes.items()):
        raise RuntimeError('Source evidence changed during projection')
    campaign.write(destination/'projection_receipt.json',{'native_validation_passed':True,
        'source_sha256':source_hashes,'coverage':coverage,
        'validation_r2_proof':proof,'validation_r3_proof':r3_proof},immutable=True)
    return coverage
