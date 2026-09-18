#!/usr/bin/env python3
"""Isolated pending-only historical Gemini recovery; default is offline audit."""
from __future__ import annotations
import argparse
import base64
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from scripts import recover_historical_pending as primary

OUTPUT=primary.BASE/'pending_comparison_recovery'


def load_modules(plan):
    loaded={}
    for kind in ('dual_screening','comparison'):
        filename=f'metabreath_{kind}_477561d.py';path=primary.BASE/'historical_protocol'/filename
        if primary.sha(path)!=plan['frozen_module_sha256'][filename]:
            raise primary.RecoveryHold('Frozen historical comparison module changed')
        name='metabreath_old_comparison_'+kind
        if name not in sys.modules:
            spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec)
            sys.modules[name]=module;spec.loader.exec_module(module)
        loaded[kind]=sys.modules[name]
    engine,review=loaded['dual_screening'],loaded['comparison']
    review.dual_screening=engine;review.REPO_ROOT=ROOT
    review.AUTHORIZED_CREDENTIAL_FILE=ROOT.parent/'MetaVir/mykey.env'
    return engine,review


def audit_plan(plan):
    run=Path(plan['source_snapshot'])
    if run.resolve()!=primary.BASE/'3_all_history_through_2026-08-29':
        raise primary.RecoveryHold('Unexpected historical source directory')
    if primary.sha(run/'local_recovery_copy_receipt.json')!=plan['source_copy_receipt_sha256']:
        raise primary.RecoveryHold('Source copy receipt changed')
    receipt=primary.read(run/'local_recovery_copy_receipt.json')
    for name,wanted in receipt['source_file_sha256'].items():
        path=run/name
        if path.is_symlink() or not path.resolve().is_relative_to(run) or primary.sha(path)!=wanted:
            raise primary.RecoveryHold('Copied source file changed: '+str(path))
    if primary.sha(OUTPUT/'historical_r2_proof.json')!=plan['proof_report_sha256']:
        raise primary.RecoveryHold('Historical raw-response proof changed')
    proof=primary.read(OUTPUT/'historical_r2_proof.json')
    if proof['unproved'] or proof['competing'] or proof['proved_pending_contexts']!=7:
        raise primary.RecoveryHold('Pending historical R2 contexts lack unique source proof')
    engine,review=load_modules(plan)
    candidates=primary.read(run/'r1_pass_candidates.json');expected=engine.expected_contexts(candidates)
    saved={r['context_id']:r for r in primary.read(run/'claude_r2_results.json')['results']}
    complete={r['context_id'] for r in primary.read(run/'gemini_r3_results.json')['results']}
    pending={r['context_id'] for r in primary.read(run/'r3_source_deferrals.json')['deferrals'] if r.get('pmcid')}
    planned=[cid for unit in plan['units'] for cid in unit['context_ids']]
    if len(planned)!=len(set(planned)) or set(planned)!=pending:
        raise primary.RecoveryHold('Plan is not the exact historical pending context set')
    proved={}
    for unit in plan['units']:
        if set(unit['context_ids'])&complete:raise primary.RecoveryHold('A completed R3 context was scheduled')
        if unit['context_ids']!=[row['context_id'] for row in unit['r2_rows']]:
            raise primary.RecoveryHold('Planned context IDs differ from source rows')
        for row in unit['r2_rows']:
            cid=row['context_id']
            if row!=saved[cid] or not row['full_text_eligible'] or row['pmcid']!=unit['pmcid'] or row['pmid']!=unit['pmid']:
                raise primary.RecoveryHold('Pending R2 scientific record changed')
            for item in unit['proofs'][cid]:
                path=Path(item['cache_path'])
                if not path.resolve().is_relative_to(run) or primary.sha(path)!=item['cache_sha256']:
                    raise primary.RecoveryHold('Proved raw response changed')
                cache=primary.read(path)
                key=str(path)
                if key not in proved:
                    rows=review._validate_r2_payload(engine.json_from_text(cache['output_text']),
                        {x:expected[x] for x in cache['context_ids']})
                    if rows!=cache['validated_results']:raise primary.RecoveryHold('Native raw-response replay changed')
                    proved[key]={x['context_id']:x for x in rows}
                if proved[key][cid]!=row:raise primary.RecoveryHold('Pending record differs from paid response')
    return engine,review


def recover_source(engine,review,plan,unit,folder,*,allow_live):
    from scripts import monthly_evidence_update as monthly
    run=Path(plan['source_snapshot'])
    minimum,short=review._genuine_short_minimum(run,pmcid=unit['pmcid'],pmid=unit['pmid'])
    identity=review._expected_pmc_identity(run,unit['pmcid'],unit['pmid'])
    binding={'stage':'official_pmc_source','unit_id':unit['unit_id'],'pmcid':unit['pmcid'],'pmid':unit['pmid'],
        'minimum_characters':minimum,'short_authorization':short,'identity':identity,
        'frozen_module_sha256':plan['frozen_module_sha256'],'routes':['efetch','canonical_pmc_html']}
    requests=folder/'source_requests'
    def dispatch(_feedback):
        # The reserved receipt is already present; each route is one HTTP request.
        attempt=len(list(requests.glob('attempt-*.json')))
        if attempt==1:
            monthly.configure_entrez(validate_api_key=False)
            raw=monthly.fetch_pmc_full_text(unit['pmcid'],max_attempts=1)
            route='efetch';transport=None
        else:
            raw,transport=review._official_http_get(f"https://pmc.ncbi.nlm.nih.gov/articles/{unit['pmcid']}/",
                accept='text/html,application/xhtml+xml')
            route='canonical_pmc_html'
        return {'raw_base64':base64.b64encode(raw).decode('ascii'),'raw_sha256':hashlib.sha256(raw).hexdigest(),
            'route':route,'transport':transport,'retrieved_at':primary.now()}
    def validate(response):
        raw=base64.b64decode(response['raw_base64'],validate=True)
        if hashlib.sha256(raw).hexdigest()!=response['raw_sha256']:
            raise primary.RecoveryHold('Source response hash mismatch')
        if response['route']=='efetch':
            strict,text=review._strict_jats_article(raw,expected_pmcid=unit['pmcid'],expected_pmid=unit['pmid'])
            if not strict.get('valid'):raise primary.RecoveryHold('Strict JATS source invalid: '+str(strict.get('reason')))
            fmt='jats_xml';source='NCBI PMC EFetch JATS XML';route='efetch';extension='xml'
        elif response['route']=='canonical_pmc_html':
            text,strict=review.validate_and_extract_pmc_html(raw,expected_pmcid=unit['pmcid'],expected_pmid=unit['pmid'],minimum_characters=minimum)
            fmt='pmc_html';source='Canonical official PMC article HTML';route='pmc_canonical_article_html';extension='html'
        else:raise primary.RecoveryHold('Unexpected official source route')
        text=text.rstrip()+'\n'
        if len(text)<minimum:raise primary.RecoveryHold('Full text remains below the historical minimum')
        receipt=review._unified_source_receipt(pmcid=unit['pmcid'],expected_pmid=unit['pmid'],source=source,
            source_route=route,source_format=fmt,text=text,raw_bytes=raw,strict_validation=strict,
            minimum_characters=minimum,short_authorization=short,transport=response['transport'])
        receipt['retrieved_at']=response['retrieved_at'];receipt=review._finalize_source_receipt(receipt)
        canonical=review._canonical_source_manifest_entry(unit['pmcid'],unit['pmid'],text,receipt)
        paths=review._source_cache_paths(folder,unit['pmcid'])
        for path,data in ((paths[extension],raw),(paths['text'],text.encode())):
            if path.exists() and path.read_bytes()!=data:raise primary.RecoveryHold('Previously stored source bytes changed')
            if not path.exists():review._atomic_write_bytes(path,data)
        if paths['receipt'].exists() and primary.read(paths['receipt'])!=receipt:
            raise primary.RecoveryHold('Previously stored source receipt changed')
        if not paths['receipt'].exists():primary.atomic(paths['receipt'],receipt)
        return {'text':text,'receipt':receipt,'canonical_source':canonical}
    return primary.journaled(requests,binding,dispatch,validate,allow_live=allow_live)


def recover_model(engine,review,plan,unit,source,folder,*,allow_live,client=None):
    expected={r['context_id']:r for r in unit['r2_rows']}
    schema=engine.response_schema('full_text');prompt=review._r3_prompt(expected,source['text'])
    binding={'stage':'gemini_r3','unit_id':unit['unit_id'],'model':plan['model'],'system':engine.FULL_TEXT_SYSTEM,
        'prompt':prompt,'schema':schema,'source':source['canonical_source'],'r2_rows_sha256':primary.digest(unit['r2_rows']),
        'frozen_module_sha256':plan['frozen_module_sha256'],'native_nonpoolable_fallback_enabled':True}
    def dispatch(feedback):
        correction=('\n\nVALIDATION FEEDBACK FROM THE PREVIOUS RESPONSE:\n'+feedback+'\nCorrect every violation and return the complete result set.') if feedback else ''
        contracted=prompt+correction+'\n\nOUTPUT CONTRACT:\nReturn exactly one JSON object matching this JSON Schema. Include every required property, use null for unavailable values, and do not add prose.\n'+json.dumps(schema['schema'],ensure_ascii=False,separators=(',',':'))
        response=client.with_options(max_retries=0).chat.completions.create(model=plan['model'],
            messages=[{'role':'system','content':engine.FULL_TEXT_SYSTEM},{'role':'user','content':contracted}],max_tokens=65536)
        usage=engine.empty_usage(plan['model']);engine._add_usage(usage,response,engine._exposure_weights(unit['r2_rows']))
        return {'output_text':response.choices[0].message.content,'usage':usage,'response_id':getattr(response,'id',None),
            'model_requested':plan['model'],'model_reported':getattr(response,'model',None)}
    def validate(response):
        if response.get('model_requested')!=plan['model'] or response.get('model_reported')!=plan['model']:
            raise primary.RecoveryHold('Provider model does not match the historical contract')
        engine.validate_usage_semantics(response['usage'],plan['model'])
        rows=review._validate_r3_payload(engine.json_from_text(response['output_text']),expected,text=source['text'],
            pmcid=unit['pmcid'],allow_nonpoolable_fallback=True)
        for row in rows:
            row.update(review._r3_source_binding(source['canonical_source']))
            row.update(third_round_status='COMPLETED',third_round_model=plan['model'],
                source_claude_r2_context_digest=review.stable_digest(expected[row['context_id']]))
        review._validate_r3_source_proofs(rows,{unit['pmcid']:source['canonical_source']},exact_coverage=True)
        return rows
    return primary.journaled(folder/'model_requests',binding,dispatch,validate,allow_live=allow_live)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-after-global-active-phase',action='store_true');args=parser.parse_args()
    plan=primary.read(OUTPUT/'plan.json');engine,review=audit_plan(plan)
    if not args.execute_after_global_active_phase:
        print(json.dumps({'status':'prepared_offline','pending_contexts':7,'pending_article_units':6,
            'preserved_completed_r3':189,'preserved_no_pmcid_deferrals':513,'model_calls':0,'network_calls':0},indent=2));return
    if os.getenv('METABREATH_OLDER_PHASE_AUTHORIZED')!='1':raise primary.RecoveryHold('Global active phase is not authorized')
    client=review._configure_client();outcomes=[]
    for unit in plan['units']:
        folder=OUTPUT/'units'/unit['unit_id']
        try:
            source=recover_source(engine,review,plan,unit,folder,allow_live=True)
            rows=recover_model(engine,review,plan,unit,source,folder,allow_live=True,client=client)
            outcome={'status':'accepted_native_r3','results':rows,'results_sha256':primary.digest(rows)}
        except primary.RecoveryHold as exc:outcome={'status':'operational_hold','error':str(exc),'scientific_decision':None}
        outcome.update(unit_id=unit['unit_id'],context_ids=unit['context_ids'],pmid=unit['pmid'],pmcid=unit['pmcid'],
            model=plan['model'],stage='gemini_r3',recorded_at=primary.now(),source_snapshot=plan['source_snapshot'],
            new_source_attempts=len(list((folder/'source_requests').glob('attempt-*.json'))),
            new_model_attempts=len(list((folder/'model_requests').glob('attempt-*.json'))),
            attempt_scope='new isolated historical recovery; inherited costs remain in source snapshot')
        primary.atomic(folder/'outcome.json',outcome);outcomes.append(outcome)
        primary.atomic(OUTPUT/'recovery_outcomes.json',{'publication_allowed':False,'outcomes':outcomes})
        print(unit['pmid'],outcome['status'],flush=True)
    audit_plan(plan)


if __name__=='__main__':main()
