"""Interim views disclose original coverage and activate only verified assets."""
import hashlib
import json
import pytest
from scripts import export_interim_campaign as exporter


def bundle(tmp_path):
    namespace=exporter.campaign.RUN_NAME+'_interim_test'
    root=tmp_path/'combined'/namespace
    root.mkdir(parents=True)
    asset=root/'review'/'operational_errors.csv';asset.parent.mkdir()
    asset.write_text('context_id,reason\n')
    (asset.parent/'human_review.csv').write_text('context_id,reason\n')
    manifest={'schema_version':1,'campaign':exporter.campaign.RUN_NAME,'namespace':namespace,
        'screening_complete':False,'native_subset_validated':True,'original_contexts':100,
        'covered_contexts':98,'held_contexts':2,'review_files':['operational_errors.csv','human_review.csv'],
        'files_sha256':{str(asset.relative_to(tmp_path)):hashlib.sha256(asset.read_bytes()).hexdigest()}}
    path=root/'interim_manifest.json';path.write_text(json.dumps(manifest))
    return path,manifest


@pytest.mark.parametrize('problem',['counts','path','tamper','campaign'])
def test_activation_rejects_invalid_counts_paths_or_bytes(tmp_path,monkeypatch,problem):
    monkeypatch.setattr(exporter.campaign,'ROOT',tmp_path)
    path,manifest=bundle(tmp_path)
    if problem=='counts':manifest['covered_contexts']=100
    elif problem=='path':manifest['files_sha256']={'../outside':'0'*64}
    elif problem=='campaign':manifest['campaign']='another_campaign'
    else:manifest['files_sha256']={key:'0'*64 for key in manifest['files_sha256']}
    path.write_text(json.dumps(manifest))
    with pytest.raises((RuntimeError,ValueError)):exporter.activate(path)
    assert not (tmp_path/'combined/nonmalignant_active_view.json').exists()


def test_main_and_summary_hide_screening_notice_and_keep_review_downloads(tmp_path,monkeypatch):
    import app as web
    monkeypatch.setattr(exporter.campaign,'ROOT',tmp_path)
    path,_=bundle(tmp_path);exporter.activate(path)
    monkeypatch.setattr(web,'BASE_DIR',str(tmp_path))
    monkeypatch.setattr(web,'CACHE_DIR',str(tmp_path/'unused'))
    monkeypatch.setattr(web.app,'testing',True)
    monkeypatch.setattr(web,'_decode_reporter_cookie',lambda:'test-reporter')
    with web.app.test_client() as client:
        for url in ('/','/summary?scope=Chronic%20obstructive%20pulmonary%20disease%20%28COPD%29'):
            response=client.get(url)
            assert response.status_code==200
            text=response.get_data(as_text=True)
            assert 'Screening incomplete' not in text
            assert '98 / 100' not in text
            assert 'Unresolved records remain outside pooled estimates.' not in text
            assert 'COPD and IPF results are an interim analysis' not in text
        assert client.get('/nonmalignant-review/operational_errors.csv').status_code==200
        assert client.get('/nonmalignant-review/unknown.csv').status_code==404
