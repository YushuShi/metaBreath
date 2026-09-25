"""Summary controls preserve the combined population scope across navigation."""
import json
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app import app
from scripts import smoking_status_policy as smoking_policy
from scripts import study_ethnicity_policy as ethnicity_policy
from scripts import study_gender_policy as gender_policy

ROOT = Path(__file__).resolve().parents[1]
POPULATION_NOTE = (
    'Summary estimates include studies matching all three selections. '
    'All includes mixed or unknown values. Ethnicity uses reported values or a '
    'labeled country proxy; gender and smoking status use recorded groups.'
)
EMPTY_NOTE = (
    'No eligible summary estimates are available for this selection. Choose '
    'another disease or combination of filters to explore saved evidence.'
)


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.selects = {}
        self.current_select = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append((tag, attrs))
        if tag == 'select' and 'name' in attrs:
            self.current_select = attrs['name']
            self.selects[self.current_select] = {'attrs': attrs, 'options': []}
        elif tag == 'option' and self.current_select:
            self.selects[self.current_select]['options'].append(attrs)

    def handle_endtag(self, tag):
        if tag == 'select':
            self.current_select = None


def render_summary(*, available=True, **selections):
    workbook = {'available': True, 'exposure_count': 2}
    names = ['forest-protective', 'forest-harmful', 'forest-protective-dietary',
             'forest-harmful-dietary', 'effect-heterogeneity', 'egger-heterogeneity']
    context = {
        'include_subexposures': 'no',
        'summary_scope_options': [{'key': 'lung', 'parent_key': '',
                                   'hierarchy_depth': 0, 'disease': 'Lung and bronchus cancer',
                                   'label': 'Lung and bronchus cancer'}],
        'selected_scope_key': 'lung', 'selected_scope_label': 'Lung and bronchus cancer',
        'summary_scope': {'workbooks': {'combined': workbook, 'dietary': workbook},
                          'plots': {name: {'available': True} for name in names}} if available else None,
        'plot_version': 'test', 'eligibility_note': 'Eligible studies',
        'smoking_status_options': [{'key': key, 'label': smoking_policy.SELECTION_LABELS[key]}
                                   for key in smoking_policy.SUMMARY_SELECTIONS],
        'ethnicity_options': [{'key': key, 'label': ethnicity_policy.SELECTION_LABELS[key]}
                              for key in ethnicity_policy.SELECTIONS],
        'gender_options': [{'key': key, 'label': gender_policy.SELECTION_LABELS[key]}
                           for key in gender_policy.SELECTIONS],
    }
    context.update(selections)
    for name, policy in [('smoking_status', smoking_policy), ('ethnicity', ethnicity_policy),
                         ('gender', gender_policy)]:
        if name in selections:
            context[f'{name}_label'] = policy.SELECTION_LABELS[selections[name]]
    with app.test_request_context('/summary'):
        return app.jinja_env.get_template('summary.html').render(**context)


def test_population_selectors_offer_canonical_choices_and_default_to_all():
    html = render_summary()
    page = Page(html)
    assert set(page.selects) == {'scope', 'smoking_status', 'ethnicity', 'gender'}
    for name, expected in [('smoking_status', smoking_policy.SUMMARY_SELECTIONS),
                           ('ethnicity', ethnicity_policy.SELECTIONS),
                           ('gender', gender_policy.SELECTIONS)]:
        select = page.selects[name]
        assert [row['value'] for row in select['options']] == list(expected)
        assert [row['value'] for row in select['options'] if 'selected' in row] == ['all']
        assert select['attrs']['onchange'] == 'this.form.submit()'
    assert 'Unknown' in [row['value'] for row in page.selects['ethnicity']['options']]
    assert POPULATION_NOTE in html
    assert 'population-summary-20260925' in html


@pytest.mark.parametrize('smoking,ethnicity,gender,language', [
    ('never', 'Asian', 'female', 'ko'),
    ('past_current', 'Middle Eastern/North African', 'male', 'zh-TW'),
    ('current', 'Hispanic/Latino', 'female', 'nl'),
    ('all', 'Unknown', 'all', None),
])
def test_every_summary_link_retains_combined_scope(smoking, ethnicity, gender, language):
    html = render_summary(smoking_status=smoking, ethnicity=ethnicity, gender=gender,
                          summary_language=language)
    page = Page(html)
    expected = {'smoking_status': [smoking], 'ethnicity': [ethnicity],
                'gender': [gender], 'include_subexposures': ['no']}
    if language:
        expected['lang'] = [language]
    artifacts = []
    navigation = []
    for tag, attrs in page.tags:
        target = attrs.get('data') if tag == 'object' else attrs.get('href', '')
        if not target:
            continue
        url = urlsplit(target)
        if url.path.startswith(('/summary/plots/', '/summary/workbooks/')):
            artifacts.append(target)
        elif url.path in {'/', '/summary'}:
            navigation.append(target)
        else:
            continue
        query = parse_qs(url.query)
        for key, value in expected.items():
            assert query[key] == value, target
        if not language:
            assert 'lang' not in query
        if url.path in {'/', '/summary'}:
            assert query['scope'] == ['lung']
    assert len(artifacts) == 20
    assert len(navigation) == 2
    for name, value in [('smoking_status', smoking), ('ethnicity', ethnicity), ('gender', gender)]:
        assert [row['value'] for row in page.selects[name]['options'] if 'selected' in row] == [value]
    hidden = {attrs['name']: attrs['value'] for tag, attrs in page.tags
              if tag == 'input' and attrs.get('type') == 'hidden'}
    assert hidden['include_subexposures'] == 'no'
    if language:
        assert hidden['lang'] == language
    else:
        assert 'lang' not in hidden
    assert '<span>Ethnicity:</span>' in html
    assert '<span>Gender:</span>' in html


def test_empty_summary_describes_all_filter_combinations():
    html = render_summary(available=False, smoking_status='never', ethnicity='Asian', gender='female')
    assert EMPTY_NOTE in html
    assert 'summary-ethnicity' in html and 'summary-gender' in html


def test_new_population_copy_and_options_have_all_supported_translations():
    catalog = json.loads((ROOT / 'static/i18n-translations.json').read_text())
    sources = {POPULATION_NOTE, EMPTY_NOTE, 'Ethnicity', 'Ethnicity:', 'Gender', 'Gender:'}
    sources.update(ethnicity_policy.SELECTION_LABELS.values())
    sources.update(gender_policy.SELECTION_LABELS.values())
    for source in sources:
        assert set(catalog[source]) == {'zh-CN', 'zh-TW', 'nl', 'ko'}
        assert all(text.strip() for text in catalog[source].values())
    assert list(catalog) == sorted(catalog)
