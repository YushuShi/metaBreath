"""Smoking selectors and artifact links keep the selected evidence scope visible."""
import json
import re
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from app import app

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = [
    {'key':'all','label':'All'},
    {'key':'never','label':'Never smoker'},
    {'key':'never_past','label':'Never smoker or past smoker'},
    {'key':'past','label':'Past smoker'},
    {'key':'past_current','label':'Past smoker or current smoker'},
    {'key':'current','label':'Current smoker'},
]
MAIN_OPTIONS = [
    ('all', 'All'), ('never', 'Never'), ('never_past', 'Never or past'),
    ('past', 'Past smoker'), ('past_current', 'Past or current smoker'),
    ('current', 'Current smoker'),
]


def summary_html(status='past_current', mode='no'):
    workbook = {'available': True, 'exposure_count': 2}
    plots = {name: {'available': True} for name in [
        'forest-protective','forest-harmful','forest-protective-dietary',
        'forest-harmful-dietary','effect-heterogeneity','egger-heterogeneity']}
    with app.test_request_context('/summary'):
        return app.jinja_env.get_template('summary.html').render(
            include_subexposures=mode, smoking_status=status,
            smoking_status_options=OPTIONS,
            smoking_status_label=next(row['label'] for row in OPTIONS if row['key']==status),
            smoking_status_note='Only explicitly recorded matching smoking strata are included.',
            summary_scope_options=[{'key':'lung','parent_key':'','hierarchy_depth':0,'label':'Lung and bronchus cancer'}],
            selected_scope_key='lung', selected_scope_label='Lung and bronchus cancer',
            summary_scope={'workbooks':{'combined':workbook,'dietary':workbook},'plots':plots},
            plot_version='test', eligibility_note='Eligible studies',
        )


def test_summary_has_six_status_options_and_preserves_all_artifact_links():
    for status in [row['key'] for row in OPTIONS]:
        html = summary_html(status)
        select = re.search(r'<select id="summary-smoking-status".*?</select>', html, re.S).group()
        assert re.findall(r'<option value="([^"]+)"', select) == [row['key'] for row in OPTIONS]
        assert f'value="{status}" selected' in select
        assert 'id="summary-smoking-status-note"' in html
        links = re.findall(r'(?:href|data)="([^"]+)"', html)
        artifacts = [unescape(link) for link in links if '/summary/plots/' in link or '/summary/workbooks/' in link]
        assert len(artifacts) == 20
        for link in artifacts:
            query = parse_qs(urlsplit(link).query)
            assert query['smoking_status'] == [status]
            assert query['include_subexposures'] == ['no']
        back = next(unescape(link) for link in links if link.startswith('/?'))
        assert parse_qs(urlsplit(back).query)['smoking_status'] == [status]


def test_main_has_six_status_options_in_requested_order_and_defaults_to_all():
    with app.test_request_context('/'):
        template = app.jinja_env.get_template('index.html')
        for status, _ in MAIN_OPTIONS:
            html = template.render(scope_config={}, include_subexposures='yes', smoking_status=status)
            select = re.search(r'<select id="filter-smoking-status".*?</select>', html, re.S).group()
            assert re.findall(r'<option value="([^"]+)"[^>]*>([^<]+)</option>', select) == MAIN_OPTIONS
            assert f'value="{status}" selected' in select
            assert 'aria-describedby="smoking-status-filter-note"' in select
            assert html.index('smoking_status.js') < html.index('/static/script.js')
        default_html = template.render(scope_config={}, include_subexposures='yes')
        assert '<option value="all" selected>' in default_html


def test_smoking_controls_and_scope_notes_have_all_four_translations():
    catalog = json.loads((ROOT/'static/i18n-translations.json').read_text())
    sources = {'Smoking status','Smoking status:','Smoking status: {status}',
               'Smoking status scope','Past','Current','Never'} | {row['label'] for row in OPTIONS}
    sources |= {label for _, label in MAIN_OPTIONS}
    sources |= {key for key in catalog if key.startswith(('Only explicitly recorded matching smoking', 'Specific smoking groups include'))}
    for source in sources:
        assert set(catalog[source]) == {'zh-CN','zh-TW','ko','nl'}
        assert all(value.strip() for value in catalog[source].values())
