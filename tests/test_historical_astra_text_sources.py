import copy
import pytest
from scripts import recover_historical_astra_text_sources as r


def test_offline_and_phase_gate_never_dispatch(monkeypatch):
    monkeypatch.setattr(r.comparison,'recover_source',lambda *a,**kw:pytest.fail('source request'))
    monkeypatch.delenv('METABREATH_OLDER_PHASE_AUTHORIZED',raising=False)
    assert r.run()['ready_astra_units']==0
    with pytest.raises(r.primary.RecoveryHold,match='not been authorized'):r.run(execute=True)


def test_shared_source_folder_is_exact_independent_retry_journal():
    plan=r.primary.read(r.OUTPUT/'plan.json');r.validate_plan(plan)
    entry=next(x for x in plan['source_units'] if x['shared_with_independent_r3'])
    assert r.source_folder(entry)==r.comparison.OUTPUT/'units'/entry['unit']['unit_id']
    separate=next(x for x in plan['source_units'] if not x['shared_with_independent_r3'])
    assert r.source_folder(separate).is_relative_to(r.OUTPUT)


def test_changed_plan_or_scientific_source_cannot_dispatch(monkeypatch):
    plan=r.primary.read(r.OUTPUT/'plan.json');changed=copy.deepcopy(plan)
    changed['records'][0]['source_fingerprint']='wrong'
    with pytest.raises(r.primary.RecoveryHold,match='plan changed'):r.validate_plan(changed)
    original=r.primary.sha
    protected=next(iter(plan['protected_files_sha256']))
    monkeypatch.setattr(r.primary,'sha',lambda path:'changed' if str(path)==protected else original(path))
    with pytest.raises(r.primary.RecoveryHold,match='source changed'):r.validate_plan(plan)
