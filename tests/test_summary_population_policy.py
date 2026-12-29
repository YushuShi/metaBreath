"""Combined population scopes reuse saved evidence and remain export-consistent."""
import hashlib
import json
import math

import pytest
from openpyxl import load_workbook

from scripts import build_summary_plots as summaries
from scripts import smoking_status_summary as population_summary


DISEASE = 'Lung and bronchus cancer'


def study(record, effect, country='Korea', gender='Male', smoking='never smoker', **updates):
    result = {
        'Record ID': record, 'PMID': str(record), 'Study': f'Example {record} (2020)',
        'Country': country, 'Gender': gender, 'Smoking Status': smoking,
        'Direct Exposure': 'Tea', 'Effect Type': 'RR', 'Effect Size': effect,
        'Lower CI': effect * .8, 'Upper CI': effect * 1.2,
        'Sample Size': 1000, 'Cases': 10, 'Estimated Cases': 999,
        'Quality Score': 'Good', 'Primary Estimate': True,
        'manual_poolable': True, 'policy_poolable': True, 'final_status': 'INCLUDE_META',
        'subexposure_pooling_selected': True, 'exposure_measurement_type': 'dietary_intake',
    }
    result.update(updates)
    return result


@pytest.fixture
def cache_scope(tmp_path):
    cache_root = tmp_path / 'cache'
    path = cache_root / 'Tea' / 'lung_and_bronchus_cancer_incidence_true_all.json'
    path.parent.mkdir(parents=True)
    rows = [
        study('101', .6), study('102', .8),
        study('103', .9, gender='Female'), study('104', 1.1, gender='Female'),
        study('105', 1.2, country='Denmark'), study('106', 1.4, country='Denmark'),
        study('107', 1.6, smoking='current smoker'), study('108', 1.8, smoking='current smoker'),
        study('109', 2, country='', gender='Unknown', smoking='NA'),
        study('110', 2.2, country='United States', gender='Mixed', smoking='Mixed'),
    ]
    path.write_text(json.dumps({'cancer': DISEASE, 'studies': rows}))
    return cache_root, path, tmp_path / 'derived', rows


@pytest.mark.parametrize(('smoking', 'ethnicity', 'gender', 'effects'), [
    ('never', 'Asian', 'male', [.6, .8]),
    ('never', 'Asian', 'female', [.9, 1.1]),
    ('never', 'White', 'male', [1.2, 1.4]),
    ('current', 'Asian', 'male', [1.6, 1.8]),
    ('all', 'Asian', 'male', [.6, .8, 1.6, 1.8]),
    ('all', 'Asian', 'all', [.6, .8, .9, 1.1, 1.6, 1.8]),
    ('all', 'all', 'female', [.9, 1.1, 2, 2.2]),
    ('all', 'Unknown', 'all', [2, 2.2]),
    ('all', 'all', 'all', [.6, .8, .9, 1.1, 1.2, 1.4, 1.6, 1.8, 2, 2.2]),
])
def test_matching_combinations_have_their_own_numeric_results(cache_scope, smoking, ethnicity, gender, effects):
    _, path, _, _ = cache_scope
    original = path.read_bytes()
    result = summaries.summarize_cache(path, DISEASE, 'Tea', False, smoking, ethnicity, gender)
    assert result['number studies'] == len(effects)
    # Identical proportional CI widths give equal log-scale variances; the
    # established summary headline rounds its pooled RR to two decimal places.
    assert result['Pooled RR'] == pytest.approx(
        math.exp(sum(map(math.log, effects)) / len(effects)), abs=.006)
    assert result['total N'] == len(effects) * 1000
    assert result['total Cases'] == len(effects) * 10
    assert path.read_bytes() == original


def test_demographic_filtering_precedes_smoking_election(tmp_path):
    path = tmp_path / 'saved.json'
    rows = [study('201', 1.9, gender='Female'),
            study('202', .7, PMID='201', subexposure_pooling_selected=False)]
    path.write_text(json.dumps({'studies': rows}))
    result = summaries.summarize_cache(path, DISEASE, 'Tea', False, 'never', 'Asian', 'male')
    assert result['number studies'] == 1
    assert result['Pooled RR'] == pytest.approx(.7)
    assert json.loads(path.read_text())['studies'] == rows


@pytest.mark.parametrize(('smoking', 'ethnicity', 'gender'), [
    ('all', 'Asian', 'all'), ('all', 'all', 'male'), ('never', 'Asian', 'male'),
])
def test_filtered_missing_cases_are_not_imputed(tmp_path, smoking, ethnicity, gender):
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps({'studies': [study('201', .7, Cases=None)]}))
    result = summaries.summarize_cache(path, DISEASE, 'Tea', False, smoking, ethnicity, gender)
    assert result['total Cases'] is None
    assert result['Pooled RR'] == pytest.approx(.7)
    unfiltered = summaries.summarize_cache(path, DISEASE, 'Tea', False)
    assert unfiltered['total Cases'] == 14  # 1,000 × age-60 ten-year risk


def test_unsupported_gender_is_not_inferred_from_population_or_country(tmp_path):
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps({'studies': [study('201', .7, gender='Unknown', Population='Korean men')]}))
    for requested in ('male', 'female'):
        assert summaries.summarize_cache(path, DISEASE, 'Tea', False, 'all', 'Asian', requested)['number studies'] == 1
    assert summaries.summarize_cache(path, DISEASE, 'Tea', False, 'all', 'Asian', 'all')['number studies'] == 1


@pytest.mark.parametrize('restriction', [
    {'Quality Score': 'Poor'}, {'scientific_pooling_eligible': False},
    {'manual_poolable': False}, {'subexposure_pooling_selected': False},
    {'policy_poolable': False}, {'display_only': True}, {'manual_pooling_eligible': False},
    {'final_status': 'EXCLUDE'}, {'Lower CI': .8, 'Upper CI': .9},
])
def test_demographic_scope_preserves_saved_pooling_restrictions(tmp_path, restriction):
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps({'studies': [study('201', .7, **restriction)]}))
    assert summaries.summarize_cache(path, DISEASE, 'Tea', False, 'all', 'Asian', 'male') is None


@pytest.mark.parametrize('excluded', [
    {'display_only': True}, {'policy_poolable': False},
    {'Design': 'Mendelian randomization'}, {'Effect Size': 3},
])
def test_demographic_summary_totals_count_only_actually_pooled_rows(tmp_path, excluded):
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps({'studies': [
        study('201', .7), study('202', 1.9, **excluded),
    ]}))
    result = summaries.summarize_cache(path, DISEASE, 'Tea', False, 'all', 'Asian', 'male')
    assert result['number studies'] == 1
    assert result['Pooled RR'] == pytest.approx(.7)
    assert result['total N'] == 1000
    assert result['total Cases'] == 10


def test_demographic_summary_applies_curated_exclusions_to_counts(tmp_path, monkeypatch):
    path = tmp_path / 'saved.json'
    path.write_text(json.dumps({'studies': [study('201', .7), study('202', 1.9)]}))
    monkeypatch.setattr(summaries.meta_analysis, 'curated_meta_analysis_exclusions', lambda: {'202': {'*'}})
    result = summaries.summarize_cache(path, DISEASE, 'Tea', False, 'all', 'Asian', 'male')
    assert result['number studies'] == 1
    assert result['Pooled RR'] == pytest.approx(.7)
    assert result['total N'] == 1000
    assert result['total Cases'] == 10


def test_empty_combination_never_falls_back_to_broader_results(cache_scope):
    cache_root, _, output, _ = cache_scope
    folder, manifest = population_summary.ensure_view(cache_root, output, DISEASE, 'current', 'yes', 'White', 'female')
    assert json.loads((folder / 'summary_rows.json').read_text()) == {'combined': [], 'dietary': []}
    scope_key = summaries.safe_component(DISEASE)
    scope = manifest['scopes'][scope_key]
    assert all(not entry['available'] for entry in scope['plots'].values())
    assert all(not entry['available'] for entry in scope['workbooks'].values())
    assert population_summary.ensure_plot(folder, manifest, scope_key, 'forest-harmful') is None
    assert population_summary.ensure_workbook(folder, manifest, scope_key, 'combined') is None


def test_normalized_cache_identity_and_scope_metadata(cache_scope):
    cache_root, path, output, _ = cache_scope
    original = hashlib.sha256(path.read_bytes()).hexdigest()
    folder, manifest = population_summary.ensure_view(cache_root, output, DISEASE, 'never smoker', 'yes', 'asian', 'Men')
    repeated, repeated_manifest = population_summary.ensure_view(cache_root, output, DISEASE, 'never', 'yes', 'Asian', 'male')
    assert (folder, manifest) == (repeated, repeated_manifest)
    assert manifest['smoking_status'] == 'never'
    assert manifest['ethnicity'] == manifest['ethnicity_label'] == 'Asian'
    assert manifest['gender'] == 'male' and manifest['gender_label'] == 'Male'
    assert 'not estimated' in manifest['baseline_note']
    assert 'country' in manifest['population_filter_note']
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original
    folders = {folder}
    for smoking, ethnicity, gender, mode in [
        ('current', 'Asian', 'male', 'yes'), ('never', 'White', 'male', 'yes'),
        ('never', 'Asian', 'female', 'yes'), ('never', 'Asian', 'male', 'no'),
        ('all', 'Asian', 'male', 'yes'),
    ]:
        other, _ = population_summary.ensure_view(cache_root, output, DISEASE, smoking, mode, ethnicity, gender)
        folders.add(other)
    assert len(folders) == 6
    default, _ = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes')
    assert default not in folders and (default / 'summary_rows.json').exists()


@pytest.mark.parametrize('dependency', ['study_ethnicity_policy.py', 'study_gender_policy.py', 'effect_measure.py'])
def test_cache_identity_tracks_population_classifiers_and_conversion(cache_scope, monkeypatch, dependency):
    cache_root, _, output, _ = cache_scope
    original, _ = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes', 'Asian', 'male')
    real_hash = population_summary._hash
    monkeypatch.setattr(population_summary, '_hash', lambda path: (
        'changed-code' if path.name == dependency else real_hash(path)))
    changed, _ = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes', 'Asian', 'male')
    assert changed != original


def test_cache_identity_tracks_changed_saved_evidence(cache_scope):
    cache_root, path, output, rows = cache_scope
    original, _ = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes', 'Asian', 'male')
    rows[0]['Gender'] = 'Female'
    path.write_text(json.dumps({'cancer': DISEASE, 'studies': rows}))
    changed, _ = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes', 'Asian', 'male')
    assert changed != original


def test_workbook_and_pdf_scope_match_the_saved_numeric_results(cache_scope, monkeypatch):
    cache_root, _, output, _ = cache_scope
    folder, manifest = population_summary.ensure_view(cache_root, output, DISEASE, 'never', 'yes', 'Asian', 'male')
    scope_key = summaries.safe_component(DISEASE)
    target = population_summary.ensure_workbook(folder, manifest, scope_key, 'combined')
    book = load_workbook(target, data_only=True)
    values = list(book.active.values)
    data = dict(zip(values[0], values[1]))
    assert data['number studies'] == 2
    assert data['Pooled RR'] == pytest.approx(math.sqrt(.6 * .8), abs=.006)
    metadata = dict(book['Smoking status'].values)
    assert metadata['Smoking status'] == 'Never smoker'
    assert metadata['Ethnicity'] == 'Asian'
    assert metadata['Gender'] == 'Male'
    assert metadata['Source digest'] == manifest['source_digest']
    assert 'ethnicity' in metadata['Reference risk']
    book.close()

    def render(path, rows, *args, **kwargs):
        assert kwargs['smoking_status_label'] == 'Smoking status: Never smoker\nEthnicity: Asian\nGender: Male'
        assert kwargs['subexposure_mode'] == 'yes'
        assert rows[0]['number studies'] == 2
        assert rows[0]['Pooled RR'] == pytest.approx(data['Pooled RR'])
        path.write_bytes(b'%PDF-1.7\ncomplete fixture')
        return 1

    monkeypatch.setattr(summaries, 'forest_plot', render)
    plot_path = population_summary.ensure_plot(folder, manifest, scope_key, 'forest-protective')
    assert plot_path.read_bytes() == b'%PDF-1.7\ncomplete fixture'


def test_single_exposure_has_no_unrenderable_heterogeneity_plot(cache_scope):
    cache_root, _, output, _ = cache_scope
    folder, manifest = population_summary.ensure_view(cache_root, output, DISEASE, 'all', 'yes', 'Asian', 'male')
    scope_key = summaries.safe_component(DISEASE)
    entry = manifest['scopes'][scope_key]['plots']['effect-heterogeneity']
    assert entry['exposure_count'] == 0
    assert entry['available'] is False
    assert entry['locales'] == {}
    assert population_summary.ensure_plot(folder, manifest, scope_key, 'effect-heterogeneity') is None


def test_dietary_scope_excludes_biospecimen_rows_before_smoking_election(tmp_path):
    path = tmp_path / 'saved.json'
    rows = [study('201', 1.9, exposure_measurement_type='human_biospecimen'),
            study('202', .7, PMID='201', subexposure_pooling_selected=False)]
    path.write_text(json.dumps({'studies': rows}))
    result = summaries.summarize_cache(path, DISEASE, 'Tea', True, 'never', 'Asian', 'male')
    assert result['number studies'] == 1
    assert result['Pooled RR'] == pytest.approx(.7)
