import copy
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from scripts import provisional_ui_runtime as runtime
from scripts import reconcile_screening_tracks as reconcile


def test_interactive_selection_uses_saved_quality_and_gates():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        result = {'canonical_track':'combined','disease':'Example','exposure':'Dairy','endpoint':'Incidence',
                  'studies':[{'Record ID':'x','Quality Score':'Fair','policy_poolable':False,'Effect Size':1.2}]}
        submitted = runtime.identify_rows(result, root, 'yes')['studies']
        submitted[0].update({'Quality Score':'Good','policy_poolable':True,'Effect Size':1.4})
        bound = runtime.bind_submitted_rows(submitted, result, root, 'yes')
        assert bound[0]['Quality Score'] == 'Fair'
        assert bound[0]['policy_poolable'] is False
        assert bound[0]['Effect Size'] == 1.4
        assert result['studies'][0]['Effect Size'] == 1.2


def test_saved_generation_and_mode_reject_stale_row_selection():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        result = {'canonical_track':'combined','studies':[{'Record ID':'x'}]}
        submitted = runtime.identify_rows(result, root, 'yes')['studies']
        import pytest
        with pytest.raises(ValueError, match='stale'):
            runtime.bind_submitted_rows(submitted, result, root, 'no')
        path = runtime.view_root(root) / 'manifest.json';path.parent.mkdir(parents=True);path.write_text('{}')
        with pytest.raises(ValueError, match='stale'):
            runtime.bind_submitted_rows(submitted, result, root, 'yes')


def test_external_staging_retains_before_copy_without_changing_canonical():
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        stage = directory / 'staged'; audit = directory / 'audit'
        path = stage / 'dairy/example.json';path.parent.mkdir(parents=True);path.write_text('{"old":true}')
        with patch.object(reconcile, 'COMBINED', stage), patch.object(reconcile, 'AUDIT', audit):
            reconcile.write(path, {'new':True})
        assert json.loads(path.read_text()) == {'new':True}
        assert json.loads((audit / 'before/external_saved_view/dairy/example.json').read_text()) == {'old':True}


def test_source_change_invalidates_saved_view():
    import hashlib
    from scripts import provisional_review_policy as policy
    with tempfile.TemporaryDirectory() as directory:
        root=Path(directory); source=root/'source.json';source.write_text('{"n":100}')
        manifest=runtime.view_root(root)/'manifest.json';manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({'complete':True,'version':policy.VERSION,'protected_source_hashes':{'source.json':hashlib.sha256(source.read_bytes()).hexdigest()}}))
        assert runtime.ready(root)
        source.write_text('{"n":101}')
        assert not runtime.ready(root)


def test_active_analysis_settings_render_once_from_saved_rows():
    from unittest.mock import Mock
    backend=Mock(); result={'canonical_track':'combined','studies':[{'Record ID':'one'}]}
    with patch('analysis_settings_backend.settings_active', return_value=True):
        assert runtime.ensure_plots(result, Path('/not-used'), 'yes', {}, backend) is result
    backend.perform_meta_analysis.assert_not_called()


def test_interim_selection_is_bound_to_its_own_manifest(tmp_path):
    import hashlib
    import pytest
    from nonmalignant_disease_config import CAMPAIGN_DIRECTORY
    namespace=CAMPAIGN_DIRECTORY+'_interim_test'
    selected=tmp_path/'combined'/namespace
    selected.mkdir(parents=True)
    manifest=selected/'interim_manifest.json'
    manifest.write_text(json.dumps({'reconciliation_packet_digest':'source-one'}))
    pointer=tmp_path/'combined/nonmalignant_active_view.json'
    pointer.write_text(json.dumps({'namespace':namespace,'manifest_sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}))
    result={'canonical_track':'combined','screening_coverage':{'status':'screening_incomplete'},
            'combined_reconciliation':{'source_digest':'source-one'},'studies':[{'Record ID':'one'}]}
    submitted=runtime.identify_rows(result,tmp_path,'yes')['studies']
    assert runtime.result_view_root(result,tmp_path)==selected
    # Another generation, even with the same evidence rows, invalidates old row IDs.
    manifest.write_text(json.dumps({'reconciliation_packet_digest':'source-one','revision':2}))
    pointer.write_text(json.dumps({'namespace':namespace,'manifest_sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}))
    with pytest.raises(ValueError,match='stale'):
        runtime.bind_submitted_rows(submitted,result,tmp_path,'yes')
    result['combined_reconciliation']['source_digest']='source-two'
    with pytest.raises(ValueError,match='another saved generation'):
        runtime.identify_rows(result,tmp_path,'yes')


def test_interim_interactive_plots_are_confined_to_selected_namespace(tmp_path):
    from types import SimpleNamespace
    from scripts import subexposure_policy
    selected=tmp_path/'combined'/'interim-fixture'
    result={'canonical_track':'combined','disease':'COPD','exposure':'Example','studies':[{'Record ID':'one'}]}
    def perform(frame,disease,exposure,*,plot_output_root,plot_url_prefix,**options):
        assert Path(plot_output_root).is_relative_to(selected/'interactive/static')
        assert plot_url_prefix.startswith('nonmalignant-assets/yes/')
        return {'plot_url':'data:image/png;base64,aGVsbG8='}
    with patch.object(runtime,'result_view_root',return_value=selected), \
         patch.object(subexposure_policy,'pooling_rows',side_effect=lambda rows: rows), \
         patch('analysis_settings_backend.settings_active',return_value=False):
        answer=runtime.ensure_plots(result,tmp_path,'yes',{},SimpleNamespace(perform_meta_analysis=perform))
    assert (selected/'interactive/static'/answer['plot_url'].split('nonmalignant-assets/',1)[1]).read_bytes()==b'hello'
    assert not runtime.view_root(tmp_path).exists()
