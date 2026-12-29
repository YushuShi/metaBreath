"""Population choices remain visible and partition the saved report pool."""
from copy import deepcopy
from pathlib import Path
import sys
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as web
import study_selection as selection


def _flow(**population):
    return {
        'available': True, 'disease': 'Lung and bronchus cancer',
        'exposure': 'Vitamin A', 'outcome': 'incidence',
        'catalog': {'Lung and bronchus cancer': {'Vitamin A': ['incidence']}},
        'exposures': ['Vitamin A'], 'outcomes': ['incidence'],
        'partial': False, 'notes': [], 'provenance': [],
        'screened': 20, 'screening_excluded': 4, 'additional_reports': 0,
        'assessed': 16, 'pending_reports': 0, 'eligibility_excluded': 10,
        'included_reports': 6, 'poolable_reports': 4, 'nonpoolable_reports': 2,
        'reasons': [], 'nonpoolable_reasons': [],
        **selection._population_scope(
            population.get('smoking_status', 'all'),
            population.get('ethnicity', 'all'), population.get('gender', 'all')),
        'population_excluded_reports': population.get('excluded', 0),
        'population_pooled_reports': population.get('pooled', 4),
    }


def _page(monkeypatch, flow, query=None):
    calls = []

    def build(disease=None, exposure=None, outcome=None, **population):
        calls.append({'disease': disease, 'exposure': exposure, 'outcome': outcome,
                      **population})
        return deepcopy(flow)

    monkeypatch.setattr(selection, 'build_selection_flow', build)
    response = web.app.test_client().get('/study-selection', query_string=query or {})
    assert response.status_code == 200
    return BeautifulSoup(response.get_data(as_text=True), 'html.parser'), calls


def _count(box):
    return box.select_one('.flow-count').get_text(strip=True)


def test_default_choices_include_unknown_and_show_a_zero_exclusion_branch(monkeypatch):
    page, calls = _page(monkeypatch, _flow())
    form = page.select_one('form.selection-filters')
    assert form['method'] == 'get' and form['action'] == '/study-selection'
    for name in ('smoking_status', 'ethnicity', 'gender'):
        field = form.select_one(f'select[name="{name}"]')
        assert field.select_one('option[selected]')['value'] == 'all'
        expected = 'Both' if name == 'gender' else 'All'
        assert field.select_one('option[value="all"]').text == expected
        assert form.select_one(f'label[for="{field["id"]}"]') is not None
    assert form.select_one('select[name="ethnicity"] option[value="Unknown"]')
    assert 'All includes mixed and unknown values.' not in form.get_text(' ', strip=True)
    assert calls[0]['smoking_status'] == calls[0]['ethnicity'] == calls[0]['gender'] == 'all'
    parent = page.select_one('.flow-stage--pooled')
    assert _count(parent.select_one('.flow-box--pool')) == '4'
    assert _count(parent.select_one('.flow-box--side')) == '0'
    assert _count(page.select_one('.flow-stage--population .flow-box--pool')) == '4'


def test_combined_choices_are_submitted_and_preserved_in_print_caption_and_links(monkeypatch):
    query = {'disease': 'Lung and bronchus cancer', 'exposure': 'Vitamin A',
             'smoking_status': 'never_past', 'ethnicity': 'Asian', 'gender': 'female'}
    page, calls = _page(monkeypatch, _flow(**query, pooled=1, excluded=3), query)
    for name in ('smoking_status', 'ethnicity', 'gender'):
        assert page.select_one(f'select[name="{name}"] option[selected]')['value'] == query[name]
        assert calls[0][name] == query[name]
    caption = page.select_one('figcaption .selection-population-caption').get_text(' ', strip=True)
    assert caption == 'Smoking status: Never smoker or past smoker · Ethnicity: Asian · Gender: Female'
    # The sample-size link receives its parameters from separate client-side code.
    sample_link = page.select_one('.site-header a[data-sample-size-link]')
    assert urlsplit(sample_link['href']).path == '/sample-size-summary'
    links = page.select('.site-header a[data-site-link]:not([data-sample-size-link])')
    assert len(links) == 4
    for link in links:
        values = parse_qs(urlsplit(link['href']).query)
        assert values['scope'] == [web.get_major_scope_key(query['disease'], web.get_scope_config())]
        if urlsplit(link['href']).path == '/':
            assert values['exposure'] == [query['exposure']]
        for name in ('smoking_status', 'ethnicity', 'gender'):
            assert values[name] == [query[name]]
    assert _count(page.select_one('.flow-stage--pooled .flow-box--side')) == '3'
    assert _count(page.select_one('.flow-stage--population .flow-box--pool')) == '1'


def test_population_branch_follows_the_saved_pool_without_changing_screening(monkeypatch):
    page, _ = _page(monkeypatch, _flow(gender='female', pooled=1, excluded=3))
    retained = page.select_one('[aria-labelledby="phase-included"]')
    parent = retained.find_next_sibling('section')
    assert 'flow-stage--pooled' in parent['class']
    boxes = parent.find_all('div', recursive=False)
    assert boxes[0].h3.text == 'Reports in the saved direct-exposure pool'
    assert boxes[1].h3.text == 'Reports omitted by current eligibility, population or cohort selection'
    assert boxes[0].find_next_sibling()['class'] == ['flow-branch']
    assert 'flow-next' in boxes[0]['class']
    population = parent.find_next_sibling('section')
    assert 'flow-stage--population' in population['class']
    assert population.h3.text == 'Reports pooled for the selected population'
    assert _count(page.select_one('[aria-labelledby="phase-screening"] .flow-box')) == '20'
    assert _count(page.select_one('[aria-labelledby="phase-eligibility"] .flow-box')) == '16'
    assert _count(retained.select_one('.flow-box--included')) == '6'
    assert int(_count(boxes[0])) == int(_count(boxes[1])) + int(_count(population))
    assert page.select_one('#print-diagram').has_attr('disabled') is False


def test_no_matching_population_keeps_the_available_flow_and_explicit_zero(monkeypatch):
    page, _ = _page(monkeypatch, _flow(ethnicity='Unknown', gender='male', pooled=0, excluded=4))
    assert page.select_one('.selection-empty') is None
    assert _count(page.select_one('.flow-stage--pooled .flow-box--pool')) == '4'
    assert _count(page.select_one('.flow-stage--pooled .flow-box--side')) == '4'
    assert _count(page.select_one('.flow-stage--population .flow-box--pool')) == '0'
    assert not page.select_one('#print-diagram').has_attr('disabled')


def test_population_labels_and_option_values_are_escaped(monkeypatch):
    flow = _flow()
    malicious = '<img src=x onerror="alert(1)">'
    flow['ethnicity_label'] = malicious
    flow['ethnicity_options'].append({'key': malicious, 'label': malicious})
    page, _ = _page(monkeypatch, flow)
    assert not page.select('img, [onerror]')
    assert malicious in page.select_one('.selection-population-caption').get_text()
    assert page.select_one('select[name="ethnicity"]').find_all('option')[-1]['value'] == malicious


@pytest.mark.parametrize('query', [{'smoking_status': 'invalid'}, {'ethnicity': 'invalid'},
                                 {'gender': 'invalid'}])
def test_invalid_population_choice_is_rejected_before_render(query):
    assert web.app.test_client().get('/study-selection', query_string=query).status_code == 400
