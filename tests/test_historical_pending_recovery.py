import copy
import json
from types import SimpleNamespace
from pathlib import Path

import pytest

from scripts import recover_historical_pending as r


def invalid(_):raise ValueError('scientific schema rejected')


def test_no_live_request_without_switch(tmp_path):
    calls=[]
    with pytest.raises(r.RecoveryHold,match='disabled'):
        r.journaled(tmp_path,{'source':'fixed'},lambda error:calls.append(error),lambda x:x)
    assert calls==[] and not list(tmp_path.glob('attempt-*.json'))


def test_shared_retry_cap_across_transport_schema_and_restart(tmp_path):
    calls=[]
    def dispatch(error):
        calls.append(error)
        if len(calls)==1:raise TimeoutError()
        return {'bad':'schema'}
    for _ in range(2):
        with pytest.raises(r.RecoveryHold,match='exhausted'):
            r.journaled(tmp_path,{'source':'fixed'},dispatch,invalid,allow_live=True)
    assert len(calls)==2
    assert len(list(tmp_path.glob('attempt-*.json')))==2


def test_received_uncommitted_response_replays_without_billing(tmp_path):
    binding={'source':'fixed'};response={'value':7}
    r.atomic(tmp_path/'request.json',binding)
    r.atomic(tmp_path/'attempt-01.json',{'attempt':1,'binding_sha256':r.digest(binding),
        'status':'response_received','response':response,'response_sha256':r.digest(response)})
    assert r.journaled(tmp_path,binding,lambda _:pytest.fail('duplicate request'),lambda x:x,allow_live=True)==response


def test_ambiguous_interrupted_dispatch_does_not_bill_again(tmp_path):
    binding={'source':'fixed'}
    r.atomic(tmp_path/'request.json',binding)
    r.atomic(tmp_path/'attempt-01.json',{'attempt':1,'binding_sha256':r.digest(binding),'status':'dispatch_pending'})
    with pytest.raises(r.RecoveryHold,match='unknown billing'):
        r.journaled(tmp_path,binding,lambda _:pytest.fail('duplicate request'),lambda x:x,allow_live=True)


def test_changed_source_binding_and_changed_raw_receipt_hold(tmp_path):
    binding={'source':'fixed'}
    r.journaled(tmp_path,binding,lambda _:{'value':1},lambda x:x,allow_live=True)
    with pytest.raises(r.RecoveryHold,match='binding changed'):
        r.journaled(tmp_path,{'source':'different'},lambda _:pytest.fail('request'),lambda x:x,allow_live=True)
    item=r.read(tmp_path/'attempt-01.json');item['response']['value']=2;r.atomic(tmp_path/'attempt-01.json',item)
    with pytest.raises(r.RecoveryHold,match='hash changed'):
        r.journaled(tmp_path,binding,lambda _:pytest.fail('request'),lambda x:x,allow_live=True)


def test_competing_valid_responses_are_a_hold(tmp_path):
    binding={'source':'fixed'};r.atomic(tmp_path/'request.json',binding)
    for n in (1,2):
        response={'value':n}
        r.atomic(tmp_path/f'attempt-{n:02d}.json',{'attempt':n,'binding_sha256':r.digest(binding),
            'status':'response_received','response':response,'response_sha256':r.digest(response)})
    with pytest.raises(r.RecoveryHold,match='Competing'):
        r.journaled(tmp_path,binding,lambda _:pytest.fail('request'),lambda x:x,allow_live=True)


def test_local_io_failure_never_triggers_model_retry(tmp_path):
    calls=[]
    def disk_failure(_):raise OSError('disk unavailable')
    with pytest.raises(OSError):
        r.journaled(tmp_path,{'source':'fixed'},lambda _:calls.append(1) or {'value':1},disk_failure,allow_live=True)
    assert len(calls)==1
    assert r.read(tmp_path/'attempt-01.json')['status']=='response_received'


def test_native_fallback_uses_last_paid_response_and_replays(tmp_path):
    calls=[]
    for _ in range(2):
        assert r.journaled(tmp_path,{'source':'fixed'},lambda _:calls.append(1) or {'value':len(calls)},
            invalid,allow_live=True,fallback_validate=lambda x:{'retained_nonpoolable':x['value']})=={'retained_nonpoolable':2}
    assert len(calls)==2
    assert r.read(tmp_path/'attempt-02.json')['validation_mode']=='native_nonpoolable_fallback'


@pytest.fixture(scope='module')
def prepared():
    engine=r.historical()
    path=r.DEFAULT_OUTPUT/'plan.json'
    if not path.exists():pytest.skip('Run offline preparation first')
    return engine,r.read(path)


def test_preparation_only_existing_pending_work(prepared):
    engine,plan=prepared
    assert len(plan['units'])==10
    assert sum(u['source_ready'] for u in plan['units'])==5
    assert sum(len(u['context_ids']) for u in plan['units'])==15
    for unit in plan['units']:
        run=Path(unit['source_snapshot'])
        done=r.read(run/'chatgpt_full_text_review_progress.json')['results_by_context']
        assert not set(done)&set(unit['context_ids'])
        assert all(engine.full_text_gate(row) for row in unit['r2_rows'])
        assert all(r.sha(run/name)==wanted for name,wanted in unit['source_packet_sha256'].items())


def test_all_ready_prompts_match_native_engine_exactly(prepared,tmp_path,monkeypatch):
    engine,plan=prepared
    class Captured(BaseException):pass
    captured=[]
    def capture(runtime,stage,system,prompt,*args,**kwargs):
        captured.append((stage,system,prompt));raise Captured()
    monkeypatch.setattr(engine,'_validated_call',capture)
    runtime=engine.TrackRuntime('chatgpt',None,engine.CHATGPT_FIRST_MODEL,engine.CHATGPT_SECOND_MODEL,engine.CHATGPT_FULL_TEXT_MODEL,'responses')
    for unit in (u for u in plan['units'] if u['source_ready']):
        source=r.source_from_manifest(engine,Path(unit['source_snapshot']),unit['pmcid'],unit['source_entry'])
        second=r.read(Path(unit['source_snapshot'])/'second_screen.json')
        second['results']=unit['r2_rows']
        with pytest.raises(Captured):
            engine.run_full_text_track(tmp_path/unit['unit_id'],second,{unit['pmcid']:source},runtime)
        assert captured[-1]==('full_text',engine.FULL_TEXT_SYSTEM,r.full_text_prompt(engine,unit['r2_rows'],source))


def test_model_dispatch_exact_parameters_disables_sdk_retries(prepared,tmp_path):
    engine,plan=prepared;unit=next(u for u in plan['units'] if u['source_ready'])
    source=r.source_from_manifest(engine,Path(unit['source_snapshot']),unit['pmcid'],unit['source_entry'])
    calls=[];options=[]
    class Client:
        def with_options(self,**kwargs):options.append(kwargs);return self
        @property
        def responses(self):return self
        def create(self,**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(output_text='{}',id='offline-test',usage={'input_tokens':3,'output_tokens':1})
    with pytest.raises(r.RecoveryHold,match='exhausted'):
        r.recover_model(engine,unit,source,tmp_path,allow_live=True,runtime=SimpleNamespace(client=Client()))
    assert len(calls)==2 and options==[{'max_retries':0},{'max_retries':0}]
    assert set(calls[0])=={'model','instructions','input','text','store'}
    assert calls[0]['model']==unit['model'] and calls[0]['store'] is False
    assert calls[0]['text']=={'format':engine.response_schema('full_text')}
    assert r.read(tmp_path/'model_requests/attempt-01.json')['response']['usage']['calls']==1


def test_source_dispatch_identity_retry_cap_and_exact_replay(prepared,tmp_path,monkeypatch):
    from scripts import monthly_evidence_update as monthly
    engine,plan=prepared;unit=copy.deepcopy(next(u for u in plan['units'] if u['source_ready']))
    xml=(Path(unit['source_snapshot'])/'full_text'/f"{unit['pmcid']}.xml").read_bytes()
    unit['source_ready']=False
    calls=[];configuration=[]
    monkeypatch.setattr(monthly,'configure_entrez',lambda **kw:configuration.append(kw))
    def fetch(pmcid,**kwargs):calls.append((pmcid,kwargs));return xml
    monkeypatch.setattr(monthly,'fetch_pmc_full_text',fetch)
    source=r.recover_source(engine,unit,tmp_path/'valid',allow_live=True)
    source_again=r.recover_source(engine,unit,tmp_path/'valid',allow_live=True)
    assert source_again==source and len(calls)==1
    assert calls[0]==(unit['pmcid'],{'max_attempts':1})
    assert configuration==[{'validate_api_key':False}]
    assert (tmp_path/'valid/full_text'/f"{unit['pmcid']}.xml").read_bytes()==xml
    wrong={**unit,'pmid':'1'}
    for _ in range(2):
        with pytest.raises(r.RecoveryHold,match='exhausted'):
            r.recover_source(engine,wrong,tmp_path/'wrong_identity',allow_live=True)
    assert len(calls)==3
    assert not list((tmp_path/'wrong_identity/full_text').glob('*'))
