#!/usr/bin/env python3
"""Prepare/replay isolated historical primary R3; live mode is explicitly gated.

Original evidence, copied source packets, and current active views are read-only.
New requests are capped at two per source or fixed article-context unit across
restarts. Receipts retain raw responses before validation. This script does not
publish, reconcile, change manual decisions, or run the independent old track.
"""
from __future__ import annotations

import argparse
import base64
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'outputs/local_completion_2026-09-14/older_recovery'
MODULE = BASE / 'historical_protocol/metabreath_dual_screening_53145d7.py'
MODULE_SHA = 'a3216b7a496ec0478b5d2e487df8a01d521e5abd210ae147fcf17700d680a558'
DEFAULT_OUTPUT = BASE / 'pending_primary_recovery'
RUNS = ('1_all_history_through_2026-08-29', '2_vitamin_b6_plp_diet_v2_all_history_through_2026-08-29')


class RecoveryHold(ValueError):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def now():
    return datetime.now(timezone.utc).isoformat()


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name + '.tmp')
    with tmp.open('w') as f:
        json.dump(value, f, indent=2, ensure_ascii=False, allow_nan=False)
        f.write('\n'); f.flush(); os.fsync(f.fileno())
    tmp.replace(path)


def historical():
    if sha(MODULE) != MODULE_SHA:
        raise RecoveryHold('Historical scientific module changed')
    sys.path.insert(0, str(ROOT))
    name = 'metabreath_frozen_historical_53145d7'
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, MODULE)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def source_from_manifest(engine, run, key, entry):
    source = {k:entry.get(k) for k in ('status','error','source_type','source_identifier',
        'pmid','context_id','provenance_url','authorized_access_basis','text_file','raw_xml_file','receipt_file')}
    source['text'] = ''
    if entry['status'] == 'full_text':
        source['text'], source['receipt'] = engine.load_verified_pmc_source(
            run/'full_text', pmcid=key, pmid=entry['pmid'])
    return source


def inventory(engine):
    """Native replay of saved R1/R2/R3 plus byte verification of every copied file."""
    units, audits = [], []
    runtime = engine.TrackRuntime('chatgpt', None, engine.CHATGPT_FIRST_MODEL,
        engine.CHATGPT_SECOND_MODEL, engine.CHATGPT_FULL_TEXT_MODEL, 'responses')
    for name in RUNS:
        run = BASE/name
        copy_receipt = read(run/'local_recovery_copy_receipt.json')
        for relative, wanted in copy_receipt['source_file_sha256'].items():
            path = run/relative
            if path.is_symlink() or not path.resolve().is_relative_to(run.resolve()) or sha(path) != wanted:
                raise RecoveryHold(f'Copied historical source changed: {path}')
        candidates, first, second, progress = [read(run/n) for n in
            ('candidates.json','first_screen.json','second_screen.json','chatgpt_full_text_review_progress.json')]
        engine.validate_first_stage_packet(candidates, first, runtime)
        accepted = engine.validate_second_stage_packet(candidates, first, second, runtime)
        sources = {k:source_from_manifest(engine,run,k,v) for k,v in progress['source_manifest'].items()}
        completed = engine.validate_full_text_packet_lineage(second, progress, 'chatgpt',
            engine.CHATGPT_FULL_TEXT_MODEL, output_dir=run, sources=sources, progress=True)
        gated = {r['context_id']:r for r in second['results'] if engine.full_text_gate(r)}
        # Every missing unit must already be in a source/model hold; never start new work.
        model_held = {cid for p in progress.get('deferred_screening_problems',[]) for cid in p['context_ids']}
        by_source = defaultdict(list)
        for cid in sorted(set(gated)-set(completed)):
            row = gated[cid]; key = engine.full_text_source_key(row,sources)
            if key not in sources or (sources[key]['status']=='full_text' and cid not in model_held):
                raise RecoveryHold('Pending context lacks a historical source/model hold: '+cid)
            by_source[key].append(row)
        protected = {n:sha(run/n) for n in ('candidates.json','first_screen.json','second_screen.json',
            'chatgpt_full_text_review_progress.json','local_recovery_copy_receipt.json')}
        for key, rows in sorted(by_source.items()):
            source = sources[key]
            if source['source_type'] != 'pmc' or not key.startswith('PMC'):
                raise RecoveryHold('This adapter supports verified PMC sources only')
            pmids = {r['pmid'] for r in rows}
            if len(pmids)!=1 or source['pmid'] not in pmids:
                raise RecoveryHold('Pending source PMID binding changed')
            context_ids = [r['context_id'] for r in rows]
            unit = {'run':name,'source_snapshot':str(run),'pmcid':key,'pmid':source['pmid'],
                'context_ids':context_ids,'r2_rows':rows,'source_entry':progress['source_manifest'][key],
                'source_packet_sha256':protected,'second_input_digest':second['input_digest'],
                'historical_module_sha256':MODULE_SHA,'model':engine.CHATGPT_FULL_TEXT_MODEL,
                'stage':'full_text','source_ready':source['status']=='full_text',
                'attempt_scope':'new isolated historical recovery; inherited attempts preserved separately'}
            unit['unit_id'] = digest({'run':name,'stage':'full_text','context_ids':context_ids})
            units.append(unit)
        audits.append({'run':name,'saved_r2':len(accepted),'saved_r3':len(completed),
            'pending_contexts':len(gated)-len(completed),'pending_article_units':len(by_source),
            'copied_files_verified':len(copy_receipt['source_file_sha256']),'source_sha256':protected})
    plan={'schema_version':1,'historical_module_sha256':MODULE_SHA,'runs':audits,'units':units,
          'network_calls':0,'model_calls':0,'max_new_attempts_per_fixed_unit':2,
          'publishes':False,'independent_old_track_included':False}
    plan['plan_sha256']=digest(plan)
    return plan


def bind_plan(output, plan):
    path=output/'plan.json'
    if path.exists():
        if read(path)!=plan:
            raise RecoveryHold('Recovery plan/source input changed; preserve previous receipts')
    else: atomic(path,plan)


def journaled(folder, binding, dispatch, validate, *, allow_live=False, fallback_validate=None):
    """Two total attempts, exact replay first, and no request on ambiguous crash."""
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/'operation.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        path=folder/'request.json'
        if path.exists():
            if read(path)!=binding:raise RecoveryHold('Request/source binding changed')
        else:atomic(path,binding)
        attempts=[]; valid=[]; last_error=''
        paths=sorted(folder.glob('attempt-*.json'))
        if len(paths)>2:raise RecoveryHold('Attempt count exceeds initial plus one retry')
        for path in paths:
            item=read(path)
            if item.get('binding_sha256')!=digest(binding) or path.name!=f"attempt-{len(attempts)+1:02d}.json":
                raise RecoveryHold('Attempt lineage changed')
            attempts.append(item)
            if item['status']=='dispatch_pending':
                raise RecoveryHold('Interrupted dispatch has unknown billing state; manual transport review required')
            if 'response' in item:
                if digest(item['response'])!=item.get('response_sha256'):
                    raise RecoveryHold('Raw response hash changed')
                chosen_validator=fallback_validate if item.get('validation_mode')=='native_nonpoolable_fallback' else validate
                if chosen_validator is None:raise RecoveryHold('Saved fallback validator is unavailable')
                try: result=chosen_validator(item['response'])
                except ValueError as exc:
                    last_error=str(exc)
                    if item['status']=='complete':raise RecoveryHold('Previously accepted response no longer validates') from exc
                else:
                    if item.get('accepted_sha256') and item['accepted_sha256']!=digest(result):
                        raise RecoveryHold('Accepted result differs from raw response replay')
                    valid.append(result)
            elif item['status']!='transport_error':raise RecoveryHold('Incomplete receipt contract')
        if valid:
            if len({digest(x) for x in valid})!=1:raise RecoveryHold('Competing valid responses require human review')
            return valid[0]
        def fallback():
            if fallback_validate is None or len(attempts)!=2 or 'response' not in attempts[-1]:return None
            item=attempts[-1]
            try:result=fallback_validate(item['response'])
            except ValueError:return None
            item.update(status='complete',accepted_sha256=digest(result),validation_mode='native_nonpoolable_fallback')
            atomic(folder/f"attempt-{item['attempt']:02d}.json",item)
            return result
        recovered=fallback()
        if recovered is not None:return recovered
        if not allow_live:raise RecoveryHold('Live dispatch disabled; no replayable accepted response')
        while len(attempts)<2:
            path=folder/f'attempt-{len(attempts)+1:02d}.json'
            item={'schema_version':1,'attempt':len(attempts)+1,'binding_sha256':digest(binding),
                  'status':'dispatch_pending','dispatched_at':now()}
            atomic(path,item);attempts.append(item)
            try:response=dispatch(last_error)
            except Exception as exc:
                item.update(status='transport_error',error_type=type(exc).__name__,completed_at=now())
                atomic(path,item);last_error=type(exc).__name__;continue
            # A local write failure stops immediately; never repeat a billed call.
            item.update(status='response_received',response=response,response_sha256=digest(response),response_received_at=now())
            atomic(path,item)
            try:result=validate(response)
            except ValueError as exc:
                last_error=str(exc);item.update(status='invalid_response',error_type=type(exc).__name__,validation_error=last_error)
                atomic(path,item);continue
            item.update(status='complete',accepted_sha256=digest(result));atomic(path,item)
            return result
        recovered=fallback()
        if recovered is not None:return recovered
        raise RecoveryHold('Initial request and one retry exhausted: '+last_error)


def full_text_prompt(engine,rows,source):
    compact=[{'context_id':r['context_id'],'pmid':r['pmid'],'pmcid':r['pmcid'],
        'full_text_source_type':source.get('source_type') or 'pmc',
        'full_text_source_url':source.get('provenance_url') or f"https://pmc.ncbi.nlm.nih.gov/articles/{r['pmcid']}/",
        'authorized_access_basis':source.get('authorized_access_basis') or None,
        'title':r['title'],'exposure':r['exposure'],'cancer':r['cancer'],
        'missing_key_fields':r.get('missing_key_fields') or [],
        'abstract_jbi_grade':(r.get('jbi') or {}).get('grade'),
        'r2_estimate_identity_digest':engine.estimate_identity_digest(r.get('extraction') or {}),
        'reclassification_roles':r.get('reclassification_roles') or [],
        'approved_target_for_sources':r.get('approved_target_for_sources') or [],
        'classification_instruction':r.get('classification_instruction') or ''} for r in rows]
    return engine.FULL_TEXT_INSTRUCTIONS+engine.RECLASSIFICATION_ROLE_INSTRUCTIONS+'\n\nCONTEXTS:\n'+json.dumps(
        compact,ensure_ascii=False,separators=(',',':'))+'\n\nFULL ARTICLE TEXT:\n'+source['text']


def recover_source(engine,unit,folder,*,allow_live):
    if unit['source_ready']:
        return source_from_manifest(engine,Path(unit['source_snapshot']),unit['pmcid'],unit['source_entry'])
    from scripts import monthly_evidence_update as monthly
    def dispatch(_feedback):
        # Do not validate the NCBI key with an extra unjournaled request.
        monthly.configure_entrez(validate_api_key=False)
        data=monthly.fetch_pmc_full_text(unit['pmcid'],max_attempts=1)
        return {'xml_base64':base64.b64encode(data).decode('ascii'),'raw_xml_sha256':hashlib.sha256(data).hexdigest()}
    def validate(response):
        raw=base64.b64decode(response['xml_base64'],validate=True)
        if hashlib.sha256(raw).hexdigest()!=response['raw_xml_sha256']:
            raise RecoveryHold('Raw source bytes changed')
        text,receipt=engine.persist_verified_pmc_source(folder/'full_text',pmcid=unit['pmcid'],pmid=unit['pmid'],xml_bytes=raw)
        return {'status':'full_text','text':text,'receipt':receipt,'source_type':'pmc',
            'source_identifier':unit['pmcid'],'pmid':unit['pmid'],'context_id':'','error':'',
            'provenance_url':f"https://pmc.ncbi.nlm.nih.gov/articles/{unit['pmcid']}/",
            'authorized_access_basis':'','text_file':f"full_text/{unit['pmcid']}.txt",
            'raw_xml_file':f"full_text/{unit['pmcid']}.xml",'receipt_file':f"full_text/{unit['pmcid']}.receipt.json"}
    binding={k:unit[k] for k in ('unit_id','pmid','pmcid','historical_module_sha256')}
    binding['stage']='official_pmc_source'
    return journaled(folder/'source_requests',binding,dispatch,validate,allow_live=allow_live)


def recover_model(engine,unit,source,folder,*,allow_live,runtime=None):
    prompt=full_text_prompt(engine,unit['r2_rows'],source)
    schema=engine.response_schema('full_text')
    binding={'unit_id':unit['unit_id'],'model':unit['model'],'stage':'full_text',
        'system':engine.FULL_TEXT_SYSTEM,'prompt':prompt,'schema':schema,
        'context_ids':unit['context_ids'],'source_manifest':engine.full_text_source_manifest({unit['pmcid']:source},[unit['pmcid']]),
        'r2_rows_sha256':digest(unit['r2_rows']),'source_packet_sha256':unit['source_packet_sha256'],
        'historical_module_sha256':MODULE_SHA}
    expected={r['context_id']:r for r in unit['r2_rows']}
    weights=engine._exposure_weights(unit['r2_rows'])
    def dispatch(feedback):
        if runtime is None:raise RecoveryHold('No live runtime configured')
        retry_prompt=prompt
        if feedback:retry_prompt+='\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n'+feedback+'\nCorrect every listed contract violation and return the complete result set again.'
        contracted=retry_prompt+'\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. Include every required property, use null for unavailable values, and do not add prose.\n'+json.dumps(schema['schema'],ensure_ascii=False,separators=(',',':'))
        response=runtime.client.with_options(max_retries=0).responses.create(model=unit['model'],
            instructions=engine.FULL_TEXT_SYSTEM,input=contracted,text={'format':schema},store=False)
        usage=engine.empty_usage(unit['model']);engine._add_usage(usage,response,weights)
        return {'output_text':response.output_text,'usage':usage,'response_id':getattr(response,'id',None)}
    def validate(response,*,fallback=False):
        engine.validate_usage_semantics(response['usage'],unit['model'])
        payload=engine.json_from_text(response['output_text']);engine._validate_raw_model_response_shape(payload,'full_text')
        results=engine.validate_full_text(payload,expected,source_text=source['text'],source_identifier=unit['pmcid'],
            source_url=source['provenance_url'],allow_nonpoolable_fallback=fallback)
        for row in results:
            row.update(engine.full_text_result_source_metadata(row,{unit['pmcid']:source}))
            row['full_text_characters_reviewed']=len(source['text'])
        return results
    return journaled(folder/'model_requests',binding,dispatch,validate,allow_live=allow_live,
        fallback_validate=lambda response:validate(response,fallback=True))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir',type=Path,default=DEFAULT_OUTPUT)
    parser.add_argument('--execute-after-global-active-phase',action='store_true')
    args=parser.parse_args();output=args.output_dir.resolve()
    if not output.is_relative_to(BASE.resolve()) or output==BASE.resolve():
        raise RecoveryHold('Recovery output must be a dedicated child of older_recovery')
    if any(output.is_relative_to((BASE/name).resolve()) for name in (*RUNS,'3_all_history_through_2026-08-29','historical_protocol')):
        raise RecoveryHold('Cannot write inside saved snapshot directories')
    engine=historical();plan=inventory(engine);bind_plan(output,plan)
    summary={'status':'prepared_offline','plan_sha256':plan['plan_sha256'],
        'source_ready_units':sum(u['source_ready'] for u in plan['units']),
        'source_held_units':sum(not u['source_ready'] for u in plan['units']),
        'pending_contexts':sum(len(u['context_ids']) for u in plan['units']),
        'network_calls_this_run':0,'model_calls_this_run':0,'publication_allowed':False}
    if not args.execute_after_global_active_phase:
        atomic(output/'preparation_status.json',summary);print(json.dumps(summary,indent=2));return
    # Operator/root sets this only after announcing the global phase transition.
    if os.getenv('METABREATH_OLDER_PHASE_AUTHORIZED')!='1':
        raise RecoveryHold('Global active-first phase has not been authorized')
    runtime=engine.configure_runtime('chatgpt',ROOT)
    outcomes=[]
    for unit in plan['units']:
        folder=output/'units'/unit['unit_id']
        try:
            source=recover_source(engine,unit,folder,allow_live=True)
            results=recover_model(engine,unit,source,folder,allow_live=True,runtime=runtime)
            outcome={'unit_id':unit['unit_id'],'context_ids':unit['context_ids'],'status':'accepted_native_r3',
                'results':results,'results_sha256':digest(results),'source_manifest':engine.full_text_source_manifest({unit['pmcid']:source},[unit['pmcid']])}
        except RecoveryHold as exc:
            outcome={'unit_id':unit['unit_id'],'context_ids':unit['context_ids'],'status':'operational_hold',
                'error':str(exc),'scientific_decision':None}
        outcome.update(pmid=unit['pmid'],pmcid=unit['pmcid'],model=unit['model'],stage='full_text',
            source_snapshot=unit['source_snapshot'],new_source_attempts=len(list((folder/'source_requests').glob('attempt-*.json'))),
            new_model_attempts=len(list((folder/'model_requests').glob('attempt-*.json'))),
            attempt_scope=unit['attempt_scope'],recorded_at=now())
        atomic(folder/'outcome.json',outcome);outcomes.append(outcome)
        atomic(output/'recovery_outcomes.json',{'plan_sha256':plan['plan_sha256'],'publication_allowed':False,
            'inherited_evidence_unchanged':True,'outcomes':outcomes})
        print(unit['pmid'],outcome['status'],flush=True)
    if inventory(engine)!=plan:raise RecoveryHold('Source evidence changed during recovery')
    print('Pending-only recovery pass finished; original saved evidence and active view preserved.')


if __name__=='__main__':main()
