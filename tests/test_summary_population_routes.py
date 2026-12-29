"""Summary routes bind plots and exports to one joint population selection."""
import hashlib
import io
import json
import re
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook
import pytest

import app as web
from nonmalignant_disease_config import NEW_DISEASES
from scripts import build_summary_plots as plots
from scripts import smoking_status_summary as summaries


def _row(pmid, exposure, effect, smoking, country, gender):
    return {
        'Record ID': pmid, 'PMID': pmid, 'Study': f'Example {pmid} (2020)',
        'Direct Exposure': exposure, 'Effect Type': 'RR', 'Effect Size': effect,
        'Lower CI': effect * .8, 'Upper CI': effect * 1.2,
        'Sample Size': 1000, 'Cases': 40, 'Quality Score': 'Good',
        'JBI': {'grade': 'Good'}, 'Primary Estimate': True,
        'manual_poolable': True, 'policy_poolable': True,
        'final_status': 'INCLUDE_META', 'subexposure_pooling_selected': True,
        'exposure_measurement_type': 'dietary_intake',
        'Smoking Status': smoking, 'Country': country, 'Gender': gender,
    }


def _write_sources(root, disease):
    for exposure_index, exposure in enumerate(('Tea', 'Coffee')):
        rows = []
        for group_index, (effect, smoking, country, gender) in enumerate([
            (.6, 'never smoker', 'South Korea', 'Male'),
            (1.6, 'never smoker', 'South Korea', 'Female'),
            (1.3, 'current smoker', 'South Korea', 'Male'),
            (1.8, 'never smoker', 'Denmark', 'Male'),
            (1.1, 'NA', '', 'Mixed'),
        ]):
            for replicate in range(2):
                pmid = str(10000 + exposure_index * 100 + group_index * 10 + replicate)
                rows.append(_row(pmid, exposure, effect + exposure_index * .1,
                                 smoking, country, gender))
        path = root / exposure / f'{plots.safe_component(disease)}_incidence_true_all.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'cancer': disease, 'studies': rows}))


def _write_published_assets(root, disease):
    root.mkdir(parents=True, exist_ok=True)
    plot_name = 'published-forest.pdf'
    workbook_name = 'published-combined.xlsx'
    (root / plot_name).write_bytes(b'%PDF-1.7\npublished all populations')
    (root / workbook_name).write_bytes(b'published all populations workbook')
    entries = {
        name: {'available': name == 'forest-protective', 'exposure_count': 2,
               'filename': plot_name, 'locales': {'en': plot_name}}
        for name in (*summaries.FORESTS, *summaries.DIAGNOSTICS)
    }
    manifest = {'languages': ['en'], 'scopes': {plots.safe_component(disease): {
        'label': disease, 'plots': entries,
        'workbooks': {
            dataset: {'available': True, 'exposure_count': 2, 'filename': workbook_name}
            for dataset in ('combined', 'dietary')
        },
    }}}
    (root / 'summary_manifest.json').write_text(json.dumps(manifest))
    return manifest


@pytest.fixture
def population_routes(tmp_path, monkeypatch):
    cache = tmp_path / 'cancer' / 'Cached_results'
    saved_plots = tmp_path / 'cancer' / 'Plot'
    nonmalignant = tmp_path / 'nonmalignant'
    _write_sources(cache, web.DEFAULT_DISEASE)
    _write_published_assets(saved_plots, web.DEFAULT_DISEASE)
    for mode in ('yes', 'no'):
        for disease in NEW_DISEASES:
            _write_sources(nonmalignant / 'subexposure_views' / mode / 'Cached_results', disease)
        # The route tests below use the first nonmalignant disease.
        _write_published_assets(nonmalignant / 'subexposure_views' / mode / 'Plot', NEW_DISEASES[0])

    original_files = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in tmp_path.rglob('*') if path.is_file()}
    monkeypatch.setattr(web, 'CACHE_DIR', str(cache))
    monkeypatch.setattr(web, 'active_cache_dir', lambda: str(cache))
    monkeypatch.setattr(web, 'active_plot_dir', lambda: str(saved_plots))
    monkeypatch.setattr(web, 'active_nonmalignant_dir', lambda: str(nonmalignant))
    monkeypatch.setattr(web, 'nonmalignant_interim_view', lambda: None)
    monkeypatch.setitem(web.app.config, 'TESTING', True)
    generated = []
    real_ensure_view = summaries.ensure_view

    def isolated_view(cache_root, output_root, disease, selection, mode, **population):
        folder, manifest = real_ensure_view(
            cache_root, tmp_path / 'derived', disease, selection, mode, **population)
        generated.append({
            'source': Path(cache_root), 'folder': Path(folder), 'manifest': manifest,
            'disease': disease, 'smoking_status': selection, 'mode': mode, **population,
        })
        return folder, manifest

    def fixture_plot(folder, manifest, scope_key, plot_name, locale='en'):
        entry = manifest['scopes'][scope_key]['plots'][plot_name]
        assert entry['available']
        filename = entry['locales'].get(locale, entry['locales']['en'])
        target = Path(folder) / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        # Bind a served PDF to the actual derived rows without rendering images.
        target.write_bytes(b'%PDF-1.7\n' + (Path(folder) / 'summary_rows.json').read_bytes())
        return target

    monkeypatch.setattr(summaries, 'ensure_view', isolated_view)
    monkeypatch.setattr(summaries, 'ensure_plot', fixture_plot)
    yield {
        'client': web.app.test_client(), 'generated': generated, 'cache': cache,
        'saved_plots': saved_plots, 'nonmalignant': nonmalignant,
        'scope': plots.safe_component(web.DEFAULT_DISEASE),
    }
    assert {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in original_files} == original_files


def _derived_rows(call, dataset='combined'):
    return json.loads((call['folder'] / 'summary_rows.json').read_text())[dataset]


def _assert_exposure_effects(rows, expected):
    assert {row['Exposure'] for row in rows} == {'Tea', 'Coffee'}
    assert {row['number studies'] for row in rows} == {2}
    effects = {row['Exposure']: row['Pooled RR'] for row in rows}
    assert effects['Tea'] == pytest.approx(expected)
    assert effects['Coffee'] == pytest.approx(expected + .1)


def test_combination_changes_summary_plot_and_workbook_data(population_routes):
    env = population_routes
    client, scope = env['client'], env['scope']
    folders = set()
    for smoking, ethnicity, gender, expected in [
        ('never', 'Asian', 'male', .6),
        ('never', 'Asian', 'female', 1.6),
        ('current', 'Asian', 'male', 1.3),
        ('never', 'White', 'male', 1.8),
    ]:
        query = {'smoking_status': smoking, 'ethnicity': ethnicity, 'gender': gender,
                 'include_subexposures': 'no', 'scope': scope}
        response = client.get('/summary', query_string=query)
        assert response.status_code == 200, response.get_data(as_text=True)
        call = env['generated'][-1]
        folders.add(call['folder'])
        _assert_exposure_effects(_derived_rows(call), expected)
        for key in ('smoking_status', 'ethnicity', 'gender'):
            assert call['manifest'][key] == query[key]
        html = response.get_data(as_text=True)
        for selector, selected in [('summary-smoking-status', smoking),
                                   ('summary-ethnicity', ethnicity), ('summary-gender', gender)]:
            select = re.search(rf'<select id="{selector}".*?</select>', html, re.S)
            assert select is not None
            assert f'value="{selected}" selected' in select.group()
        links = [unescape(link) for link in re.findall(r'(?:href|data)="([^"]+)"', html)]
        artifacts = [link for link in links if link.startswith(('/summary/plots/', '/summary/workbooks/'))]
        assert artifacts
        for link in artifacts:
            preserved = parse_qs(urlsplit(link).query)
            for key in ('smoking_status', 'ethnicity', 'gender', 'include_subexposures'):
                assert preserved[key] == [query[key]], link
        direction = 'protective' if expected < 1 else 'harmful'
        plot = client.get(f'/summary/plots/{scope}/forest-{direction}', query_string=query)
        assert plot.status_code == 200 and plot.mimetype == 'application/pdf'
        _assert_exposure_effects(json.loads(plot.data.split(b'\n', 1)[1])['combined'], expected)
        assert plot.headers['Cache-Control'].startswith('no-store')
        for dataset in ('combined', 'dietary'):
            response = client.get(f'/summary/workbooks/{scope}/{dataset}', query_string=query)
            assert response.status_code == 200
            book = load_workbook(io.BytesIO(response.data), data_only=True)
            values = list(book.active.values)
            _assert_exposure_effects([dict(zip(values[0], row)) for row in values[1:]], expected)
            book.close()
    assert len(folders) == 4


@pytest.mark.parametrize(('population', 'expected_studies'), [
    ({'ethnicity': 'Asian'}, 6),
    ({'gender': 'male'}, 8),
    ({'ethnicity': 'Unknown'}, 2),
])
def test_demographic_filter_works_with_all_smoking_statuses(population_routes, population, expected_studies):
    env = population_routes
    response = env['client'].get('/summary', query_string={'smoking_status': 'all', **population})
    assert response.status_code == 200
    call = env['generated'][-1]
    assert call['manifest']['smoking_status'] == 'all'
    rows = _derived_rows(call)
    assert len(rows) == 2
    assert {row['number studies'] for row in rows} == {expected_studies}
    response = env['client'].get(f"/summary/workbooks/{env['scope']}/combined",
                                 query_string={'smoking_status': 'all', **population})
    assert response.status_code == 200


def test_empty_intersection_cannot_serve_all_population_artifacts(population_routes):
    env = population_routes
    query = {'smoking_status': 'current', 'ethnicity': 'White', 'gender': 'female'}
    response = env['client'].get('/summary', query_string=query)
    assert response.status_code == 200
    assert _derived_rows(env['generated'][-1]) == []
    html = response.get_data(as_text=True)
    assert '/summary/plots/' not in html
    assert '/summary/workbooks/' not in html
    for path in (f"/summary/plots/{env['scope']}/forest-protective",
                 f"/summary/workbooks/{env['scope']}/combined"):
        assert env['client'].get(path, query_string=query).status_code == 404


@pytest.mark.parametrize('explicit_all', [False, True])
def test_all_defaults_derive_from_current_rules(population_routes, explicit_all):
    env = population_routes
    query = {'smoking_status': 'all', 'ethnicity': 'all', 'gender': 'all'} if explicit_all else {}
    assert env['client'].get('/summary', query_string=query).status_code == 200
    plot = env['client'].get(f"/summary/plots/{env['scope']}/forest-harmful", query_string=query)
    workbook = env['client'].get(f"/summary/workbooks/{env['scope']}/combined", query_string=query)
    assert plot.status_code == workbook.status_code == 200
    derived = _derived_rows(env['generated'][-1])
    assert json.loads(plot.data.split(b'\n', 1)[1])['combined'] == derived
    sheet = load_workbook(io.BytesIO(workbook.data), data_only=True).active
    assert sheet.max_row == len(derived) + 1
    assert len({call['folder'] for call in env['generated']}) == 1


@pytest.mark.parametrize('mode', ['yes', 'no'])
def test_nonmalignant_uses_selected_mode_for_joint_filters_and_default_assets(population_routes, mode):
    env = population_routes
    disease = NEW_DISEASES[0]
    scope = plots.safe_component(disease)
    query = {'scope': scope, 'include_subexposures': mode, 'smoking_status': 'never',
             'ethnicity': 'Asian', 'gender': 'male'}
    response = env['client'].get('/summary', query_string=query)
    assert response.status_code == 200
    call = env['generated'][-1]
    assert call['source'] == env['nonmalignant'] / 'subexposure_views' / mode / 'Cached_results'
    assert call['mode'] == mode and call['disease'] == disease
    _assert_exposure_effects(_derived_rows(call), .6)
    for path in (f'/summary/plots/{scope}/forest-protective', f'/summary/workbooks/{scope}/combined'):
        assert env['client'].get(path, query_string=query).status_code == 200
    generated_count = len(env['generated'])
    query = {**query, 'smoking_status': 'all', 'ethnicity': 'all', 'gender': 'all'}
    assert env['client'].get('/summary', query_string=query).status_code == 200
    response = env['client'].get(f'/summary/plots/{scope}/forest-harmful', query_string=query)
    assert response.status_code == 200
    assert json.loads(response.data.split(b'\n', 1)[1])['combined'] == _derived_rows(env['generated'][-1])
    assert len(env['generated']) > generated_count


def test_main_query_preselects_population_controls_and_preserves_summary_links(population_routes):
    env = population_routes
    query = {'smoking_status': 'never', 'ethnicity': 'Asian', 'gender': 'female'}
    response = env['client'].get('/', query_string=query)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    for selector, selected in [('filter-smoking-status', 'never'),
                               ('filter-ethnicity', 'Asian'), ('filter-gender', 'female')]:
        select = re.search(rf'<select id="{selector}".*?</select>', html, re.S)
        assert select is not None
        assert f'value="{selected}" selected' in select.group()
    anchors = re.findall(r'<a\b[^>]*href="/summary\?[^\"]*"[^>]*>', html)
    assert len(anchors) == 1
    assert 'id="scope-summary-link"' not in html
    assert any('class="header-action"' in anchor for anchor in anchors)
    for anchor in anchors:
        link = unescape(re.search(r'href="([^\"]+)"', anchor).group(1))
        preserved = parse_qs(urlsplit(link).query)
        for parameter, selected in query.items():
            assert preserved[parameter] == [selected], link
    assert env['generated'] == []


@pytest.mark.parametrize('route', ['/', '/summary',
                                 '/summary/plots/lung_and_bronchus_cancer/forest-protective',
                                 '/summary/workbooks/lung_and_bronchus_cancer/combined'])
@pytest.mark.parametrize(('parameter', 'value'), [
    ('ethnicity', 'not-a-population'), ('gender', 'unknown'), ('smoking_status', 'sometimes'),
])
def test_invalid_population_query_is_rejected_before_any_asset_lookup(population_routes, route, parameter, value):
    env = population_routes
    response = env['client'].get(route, query_string={parameter: value})
    assert response.status_code == 400
    assert response.is_json and response.get_json()['error']
    assert env['generated'] == []
