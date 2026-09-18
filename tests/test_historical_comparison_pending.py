import copy
from pathlib import Path
from types import SimpleNamespace
import pytest
from scripts import recover_historical_comparison_pending as r
from scripts import recover_historical_pending as p


@pytest.fixture(scope='module')
def prepared():
    plan=p.read(r.OUTPUT/'plan.json');engine,review=r.audit_plan(plan)
    return plan,engine,review


def test_exact_pending_source_bound_set(prepared):
    plan,engine,review=prepared
    assert sum(len(x['context_ids']) for x in plan['units'])==7
    assert len(plan['units'])==6
    altered=copy.deepcopy(plan);altered['units'].pop()
    with pytest.raises(p.RecoveryHold,match='exact historical pending'):
        r.audit_plan(altered)


def test_jats_source_replay_preserves_receipt_and_uses_one_request(prepared,tmp_path,monkeypatch):
    from scripts import monthly_evidence_update as monthly
    plan,engine,review=prepared;run=Path(plan['source_snapshot'])
    receipt=next(p.read(path) for path in (run/'full_text_cache').glob('*.source.json')
        if p.read(path).get('source_format')=='jats_xml')
    raw=(run/'full_text_cache'/f"{receipt['pmcid']}.xml").read_bytes()
    unit={'unit_id':'offline-jats','pmcid':receipt['pmcid'],'pmid':receipt['pmid']}
    calls=[];options=[]
    monkeypatch.setattr(monthly,'configure_entrez',lambda **kw:options.append(kw))
    monkeypatch.setattr(monthly,'fetch_pmc_full_text',lambda pmcid,**kw:calls.append((pmcid,kw)) or raw)
    monkeypatch.setattr(review,'_official_http_get',lambda *a,**kw:pytest.fail('unnecessary second source request'))
    first=r.recover_source(engine,review,plan,unit,tmp_path,allow_live=True)
    second=r.recover_source(engine,review,plan,unit,tmp_path,allow_live=True)
    assert first==second and len(calls)==1
    assert calls[0][1]=={'max_attempts':1} and options==[{'validate_api_key':False}]


def test_failed_source_moves_efetch_to_html_once_across_restarts(prepared,tmp_path,monkeypatch):
    from scripts import monthly_evidence_update as monthly
    plan,engine,review=prepared;unit=plan['units'][0];calls=[]
    monkeypatch.setattr(monthly,'configure_entrez',lambda **kw:None)
    monkeypatch.setattr(monthly,'fetch_pmc_full_text',lambda *a,**kw:calls.append('efetch') or b'<pmc-articleset/>')
    monkeypatch.setattr(review,'_official_http_get',lambda *a,**kw:(calls.append('html') or b'<html><body>No article</body></html>',{}))
    for _ in range(2):
        with pytest.raises(p.RecoveryHold,match='exhausted'):
            r.recover_source(engine,review,plan,unit,tmp_path,allow_live=True)
    assert calls==['efetch','html']
    assert not list((tmp_path/'model_requests').glob('attempt-*.json'))


def test_gemini_native_prompt_model_and_two_attempt_contract(prepared,tmp_path):
    plan,engine,review=prepared;unit=plan['units'][0]
    source={'text':'offline source','canonical_source':{'sha256':'offline'}}
    calls=[];options=[]
    class Client:
        def with_options(self,**kwargs):options.append(kwargs);return self
        @property
        def chat(self):return self
        @property
        def completions(self):return self
        def create(self,**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(model=plan['model'],id='offline-response',usage={'prompt_tokens':5,'completion_tokens':1},
                choices=[SimpleNamespace(message=SimpleNamespace(content='{}'))])
    with pytest.raises(p.RecoveryHold,match='exhausted'):
        r.recover_model(engine,review,plan,unit,source,tmp_path,allow_live=True,client=Client())
    assert len(calls)==2 and options==[{'max_retries':0},{'max_retries':0}]
    assert calls[0]['model']=='gemini-3.7-flash' and calls[0]['max_tokens']==65536
    assert set(calls[0])=={'model','messages','max_tokens'}
    expected=review._r3_prompt({x['context_id']:x for x in unit['r2_rows']},source['text'])
    assert calls[0]['messages'][1]['content'].startswith(expected+'\n\nOUTPUT CONTRACT:')


def test_real_historical_gemini_response_reproduces_identical_source_bound_rows(prepared,tmp_path):
    plan,engine,review=prepared;run=Path(plan['source_snapshot'])
    cached=next(p.read(path) for path in sorted((run/'model_response_cache/gemini_r3').glob('*.json'))
        if p.read(path).get('validation_status')=='valid')
    rows={x['context_id']:x for x in p.read(run/'claude_r2_results.json')['results']}
    ids=cached['context_ids'];sample=rows[ids[0]]
    unit={'unit_id':'offline-exact-replay','pmcid':sample['pmcid'],'pmid':sample['pmid'],
        'context_ids':ids,'r2_rows':[rows[cid] for cid in ids]}
    minimum,_=review._genuine_short_minimum(run,pmcid=unit['pmcid'],pmid=unit['pmid'])
    text,receipt=review._load_cached_verified_pmc_text(run,unit['pmcid'],unit['pmid'],minimum)
    source={'text':text,'receipt':receipt,'canonical_source':review._canonical_source_manifest_entry(
        unit['pmcid'],unit['pmid'],text,receipt)}
    calls=[]
    class Client:
        def with_options(self,**kwargs):return self
        @property
        def chat(self):return self
        @property
        def completions(self):return self
        def create(self,**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(model=plan['model'],id='offline-paid-replay-fixture',
                usage={'prompt_tokens':5,'completion_tokens':1},
                choices=[SimpleNamespace(message=SimpleNamespace(content=cached['output_text']))])
    result=r.recover_model(engine,review,plan,unit,source,tmp_path,allow_live=True,client=Client())
    assert result==cached['validated_results']
    assert r.recover_model(engine,review,plan,unit,source,tmp_path,allow_live=False)==result
    assert len(calls)==1
