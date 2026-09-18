#!/usr/bin/env python3
"""Retry only two text-source holds after global phase authorization; no model API."""
from __future__ import annotations
import argparse
import json
import os
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts import recover_historical_pending as primary
from scripts import recover_historical_comparison_pending as comparison
from scripts import astra_fulltext_common as contract

OUTPUT=primary.BASE/'astra_text_source_followup'


def validate_plan(plan):
    unsigned={k:v for k,v in plan.items() if k!='plan_sha256'}
    if contract.digest(unsigned)!=plan.get('plan_sha256'):
        raise primary.RecoveryHold('Historical text-source plan changed')
    if plan.get('ready_model_units')!=0 or plan.get('model')!=contract.MODEL or plan.get('source_scope')!=contract.SOURCE_SCOPE:
        raise primary.RecoveryHold('Historical text-only scope changed')
    for name,wanted in plan['protected_files_sha256'].items():
        if primary.sha(name)!=wanted:raise primary.RecoveryHold('Protected historical source changed: '+name)
    independent=primary.read(comparison.OUTPUT/'plan.json')
    shared=next(x for x in plan['source_units'] if x['shared_with_independent_r3'])['unit']
    if shared!=next(x for x in independent['units'] if x['pmid']=='8567392'):
        raise primary.RecoveryHold('Overlapping article must use the original fixed R3 unit')
    if {x['unit']['pmid'] for x in plan['source_units']}!={'18343880','8567392'}:
        raise primary.RecoveryHold('Only the two narrative-text availability holds can be retried')
    return independent


def source_folder(entry):
    # This exact folder reuses the persistent source cap with the R3 runner.
    root=comparison.OUTPUT if entry['shared_with_independent_r3'] else OUTPUT
    return root/'units'/entry['unit']['unit_id']


def run(*,execute=False):
    plan=primary.read(OUTPUT/'plan.json');independent=validate_plan(plan)
    if not execute:
        return {'status':'prepared_offline','ready_astra_units':0,'conditional_review_pairs':9,
            'source_units':2,'shared_r3_source_units':1,'network_calls':0,'model_calls':0}
    if os.getenv('METABREATH_OLDER_PHASE_AUTHORIZED')!='1':
        raise primary.RecoveryHold('Global active-first phase has not been authorized')
    engine,review=comparison.load_modules(independent)
    outcomes=[];ready=[]
    for entry in plan['source_units']:
        unit=entry['unit'];folder=source_folder(entry)
        try:
            source=comparison.recover_source(engine,review,independent,unit,folder,allow_live=True)
        except primary.RecoveryHold as exc:
            outcome={'pmid':unit['pmid'],'pmcid':unit['pmcid'],'status':'source_hold','reason':str(exc)}
        else:
            canonical=source['canonical_source']
            if canonical['source_format'] not in {'jats_xml','pmc_jats','pmc_html'}:
                raise primary.RecoveryHold('Historical Astra source scope excludes PDF/page images')
            text_path=review._source_cache_paths(folder,unit['pmcid'])['text']
            if primary.sha(text_path)!=canonical['sha256']:
                raise primary.RecoveryHold('New narrative text changed after source verification')
            outcome={'pmid':unit['pmid'],'pmcid':unit['pmcid'],'status':'verified_text_ready_for_pair_check',
                'source':{'pmid':unit['pmid'],'pmcid':unit['pmcid'],'text_path':str(text_path),
                    'text_sha256':canonical['sha256'],'raw_sha256':canonical['raw_sha256'],
                    'source_format':canonical['source_format'],'url':f"https://pmc.ncbi.nlm.nih.gov/articles/{unit['pmcid']}/"}}
            for row in plan['records']:
                if row['pmid']==unit['pmid']:
                    ready.append({'id':row['review_id'],'source_row':row['source_row'],
                        'source_fingerprint':row['source_fingerprint'],'source':outcome['source'],
                        'model_dispatched':False,'next_action':'Recheck latest derived pair identity before a new bound Astra review'})
        outcome.update(source_journal=str(folder/'source_requests'),
            shared_with_independent_r3=entry['shared_with_independent_r3'],
            new_attempts=len(list((folder/'source_requests').glob('attempt-*.json'))))
        outcomes.append(outcome)
        primary.atomic(OUTPUT/'source_outcomes.json',{'model_calls':0,'publication_allowed':False,'outcomes':outcomes})
        primary.atomic(OUTPUT/'ready_review_inputs.json',{'model':contract.MODEL,'source_scope':contract.SOURCE_SCOPE,
            'complete':False,'model_calls':0,'publication_allowed':False,'pending_pair_checks':ready})
    validate_plan(plan)
    return {'model_calls':0,'verified_articles':sum(x['status']=='verified_text_ready_for_pair_check' for x in outcomes),
        'verified_source_review_pairs':len(ready),'outcomes':outcomes}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute-after-global-active-phase',action='store_true');args=parser.parse_args()
    print(json.dumps(run(execute=args.execute_after_global_active_phase),indent=2))
