"""Cache population-filtered summary statistics and render saved-data plots."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import inspect
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from scripts import build_summary_plots as plots
from cohort_summary_support import bind_cohort_manifest, cohort_summary_audit
from scripts import smoking_status_policy as smoking
from scripts import study_ethnicity_policy as ethnicity_policy
from scripts import study_gender_policy as gender_policy

VERSION = 5
DEFAULTS_DIR = plots.REPO_ROOT / 'data/summary_defaults'
LOCK = threading.RLock()
NOTE = ('Only explicitly recorded matching smoking strata are included. '
        'Mixed or unreported smoking status is included only in All. '
        'One estimate per study is pooled unless independent populations are documented.')
BASELINE_NOTE = ('Use the 10-year SEER risk starting at age 60 where available. '
                 'Missing cases for smoking, ethnicity and sex subgroups are not estimated.')
POPULATION_NOTE = ('For Male or Female, prioritize the requested sex, then a combined estimate, '
                   'then an unspecified estimate. Both includes single-sex studies. '
                   'Use a labeled country proxy when ethnicity is unavailable. Retain the latest eligible report per identified cohort.')
FORESTS = {
    'forest-protective': ('combined', 'protective', False),
    'forest-harmful': ('combined', 'harmful', False),
    'forest-protective-dietary': ('dietary', 'protective', True),
    'forest-harmful-dietary': ('dietary', 'harmful', True),
}
DIAGNOSTICS = {'effect-heterogeneity': 'effect', 'egger-heterogeneity': 'egger'}


def _write_json(path, value, *, compact=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        options = {'separators': (',', ':')} if compact else {'indent': 2}
        json.dump(value, handle, ensure_ascii=False, allow_nan=False, **options)
        handle.write('\n')
        temporary = Path(handle.name)
    os.replace(temporary, path)


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(maxsize=4)
def _indexed_inventory(root, stamps):
    """Reuse the disease index across requests for tables, plots and workbooks."""
    return plots.inventory(root)


def _inventory(root):
    stamps = []
    for path in sorted(root.glob('*/*_incidence_true_all.json')):
        stat = path.stat()
        stamps.append((path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    # File stamps only index the in-process lookup. Every selected file is
    # hashed by content again when validating the portable release.
    return _indexed_inventory(root, tuple(stamps))


def _translated(value, locale):
    if locale == 'en':
        return value
    catalog = json.loads((plots.REPO_ROOT / 'static/i18n-translations.json').read_text())
    return catalog.get(value, {}).get(locale, value)


_STATISTICS_FUNCTIONS = (plots._numeric, plots.analysis_cases, plots.eligible_effect_type,
                         plots.summarize_cache, plots.exposure_category, plots.inventory)


def _statistics_renderer_digest():
    """Hash the source text, independent of Python's version-specific AST format."""
    sources = [inspect.getsource(function) for function in (*_STATISTICS_FUNCTIONS, ensure_view)]
    return hashlib.sha256(json.dumps(sources).encode()).hexdigest()


# Compatibility with the verified pre-presentation recipe. This fallback is
# allowed only while the numerical source signature below remains identical.
LEGACY_PRESENTATION_RECIPE = {'scripts/build_summary_plots.py': '27fdf5370da2e4cb8ff7d2d5082d482082b9ac14ab59cc6e7a3600d1083c9483',
 'scripts/smoking_status_summary.py': 'd5f46d67e2c9828e557502a051e6df505e0e541829b2293977aa3c20696d707b',
 'scripts/plot_localization.py': '15d564ee454cb815ab03478e66198d00858640e9102afbe951cead1fd2fa0d97',
 'statistics_signature': '337db31f1cdbd067dfea0fe15352523a0cf4def93ab718fcdad88fe780d2e700',
 'numerical_dependencies': {'scripts/trend_ci_policy.py': '9d227c26d785d2613a226a7f086c6ee0eadc7904319fca96292cbbeb36c3a56c',
                            'scripts/p_value_guard.py': '9073fdf0cf4bbadc3d07c696f99e4b485621d6452cb5e536a40851621c5a5e61',
                            'scripts/trend_ci_projection.py': '166a5f0ee6fd3da5ae8ff43fa5f7fc93ab3b8bd52435e81a271437052fc3c73e',
                            'scripts/dietary_only_policy.py': '15654458f0a00b11cc8b32e3e3afe09862b90d61b0209d353e6b06836e6727a4'}}


def _numerical_dependency_hashes():
    return {name: _hash(plots.REPO_ROOT / name) for name in (
        'scripts/trend_ci_policy.py', 'scripts/p_value_guard.py',
        'scripts/trend_ci_projection.py', 'scripts/dietary_only_policy.py',
        'scripts/analysis_evidence.py', 'scripts/estimate_priority.py',
        'scripts/relaxed_poolability.py', 'scripts/sex_standardization.py',
        'scripts/exposure_taxonomy.py', 'data/exposure_hierarchy.json',
        'analysis_settings_backend.py', 'nonmalignant_disease_config.py', 'data/verifications.json',
        'respiratory_cancers_lifetime_incidence_aliases.csv', 'data/synonyms_cache.json',
        'data/dietary_only_exposures.json',
        'cohort_identity.py', 'cohort_summary_support.py', 'static/seer-baseline.json',
        'data/cohort_record_metadata.json', 'data/cohort_fulltext.json',
        'incidenceRate/published_seer/sources/DOWNLOADS_MANIFEST.json',
        'incidenceRate/published_seer/sources/risk_comparison_site_46.json',
        'incidenceRate/published_seer/sources/risk_comparison_site_47.json')
        if (plots.REPO_ROOT / name).is_file()}


def _legacy_source_digest(cache_root, caches, disease, selection, mode, ethnicity, gender):
    if (VERSION != 2
            or _statistics_renderer_digest() != LEGACY_PRESENTATION_RECIPE['statistics_signature']
            or _numerical_dependency_hashes() != LEGACY_PRESENTATION_RECIPE['numerical_dependencies']):
        return None
    paths = [Path(plots.__file__), Path(smoking.__file__), Path(__file__),
             Path(ethnicity_policy.__file__), Path(gender_policy.__file__),
             plots.REPO_ROOT / 'meta_analysis.py', plots.REPO_ROOT / 'effect_measure.py',
             plots.REPO_ROOT / 'scripts/subexposure_policy.py',
             plots.REPO_ROOT / 'scripts/plot_localization.py',
             plots.REPO_ROOT / 'scripts/diagnostic_style.py',
             plots.REPO_ROOT / 'static/i18n-translations.json']
    source_hashes = [LEGACY_PRESENTATION_RECIPE.get(str(path.relative_to(plots.REPO_ROOT)), _hash(path))
                     for path in paths]
    return hashlib.sha256(json.dumps([
        VERSION, selection, ethnicity, gender, mode, disease, str(cache_root.resolve()),
        source_hashes, [(str(path.relative_to(cache_root)), _hash(path)) for path, _ in caches],
    ], sort_keys=True).encode()).hexdigest()[:24]


def _presentation_digest():
    paths = [Path(plots.__file__), plots.REPO_ROOT / 'scripts/plot_localization.py',
             plots.REPO_ROOT / 'scripts/diagnostic_style.py',
             plots.REPO_ROOT / 'scripts/exposure_taxonomy.py',
             plots.REPO_ROOT / 'static/i18n-translations.json']
    return hashlib.sha256(json.dumps([_hash(path) for path in paths]).encode()).hexdigest()


def _default_path(disease, mode):
    return DEFAULTS_DIR / mode / f'{plots.safe_component(disease)}.json'


def _checksum(payload):
    content = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(content.encode()).hexdigest()


def _load_default(disease, mode, digest, coverage_required):
    """Discard missing, stale or corrupt release rows and pool locally instead."""
    path = _default_path(disease, mode)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(payload, dict) or payload.pop('sha256', None) != _checksum(payload):
            return None
        if (payload.get('source_digest') != digest or payload.get('disease') != disease
                or payload.get('include_subexposures') != mode):
            return None
        datasets = payload['datasets']
        if not all(isinstance(datasets[key], list) for key in ('combined', 'dietary')):
            return None
        if coverage_required and not isinstance(payload.get('evidence_coverage'), dict):
            return None
        return payload
    except (OSError, ValueError, KeyError, TypeError):
        return None


def ensure_view(cache_root, output_root, disease, selection, mode, ethnicity='all', gender='all',
                keep_latest_cohort=True, *, defaults='auto'):
    """Derive all scopes, including Both, from the current pooling policy."""
    if defaults not in {'auto', 'ignore', 'require'}:
        raise ValueError('Invalid default summary policy')
    keep_latest_cohort = True
    selection = smoking.normalize_selection(selection)
    ethnicity = ethnicity_policy.normalize_selection(ethnicity)
    gender = gender_policy.normalize_selection(gender)
    cache_root, output_root = Path(cache_root), Path(output_root)
    caches = _inventory(cache_root).get(disease, [])
    # Only the original unfiltered nonmalignant releases declare a coverage
    # chart. Recompute the counts from the current eligible reports in scope.
    from nonmalignant_disease_config import is_new_disease
    coverage_digest = None
    from scripts.reviewed_release import coverage_source
    declared = coverage_source(cache_root) / 'Plot' / 'summary_manifest.json'
    if (is_new_disease(disease) and selection == ethnicity == gender == 'all'
            and declared.is_file()):
        saved = json.loads(declared.read_text()).get('scopes', {}).get(plots.safe_component(disease), {})
        if saved.get('evidence_coverage') and saved.get('plots', {}).get('evidence-coverage', {}).get('available'):
            coverage_digest = _hash(plots.REPO_ROOT / 'scripts/nonmalignant_summary.py')
    registry = plots.REPO_ROOT / 'data/cohort_registry.json'
    cohort_source = _hash(registry) if keep_latest_cohort and registry.is_file() else None
    digest = hashlib.sha256(json.dumps([
        bool(keep_latest_cohort), cohort_source, coverage_digest, VERSION, selection, ethnicity, gender, mode, disease,
        _statistics_renderer_digest(), _numerical_dependency_hashes(),
        [_hash(path) for path in [Path(smoking.__file__),
         Path(ethnicity_policy.__file__), Path(gender_policy.__file__),
         plots.REPO_ROOT / 'meta_analysis.py', plots.REPO_ROOT / 'effect_measure.py',
         plots.REPO_ROOT / 'scripts/subexposure_policy.py']],
        [(path.relative_to(cache_root).as_posix(), exposure, _hash(path)) for path, exposure in caches],
    ], sort_keys=True).encode()).hexdigest()[:24]
    folder = output_root / mode / selection / plots.safe_component(disease) / digest
    manifest_path = folder / 'summary_manifest.json'
    with LOCK:
        if defaults == 'auto' and manifest_path.is_file() and (folder / 'summary_rows.json').is_file():
            return folder, json.loads(manifest_path.read_text())
        legacy_digest = None if keep_latest_cohort else _legacy_source_digest(cache_root, caches, disease, selection, mode, ethnicity, gender)
        legacy_folder = folder.parent / legacy_digest if legacy_digest else None
        if legacy_folder is not None and (legacy_folder / 'summary_manifest.json').is_file():
            legacy_manifest = json.loads((legacy_folder / 'summary_manifest.json').read_text())
            if (legacy_manifest.get('source_digest') == legacy_digest
                    and (legacy_folder / 'summary_rows.json').is_file()):
                return legacy_folder, legacy_manifest
        default = None
        if defaults != 'ignore' and selection == ethnicity == gender == 'all' and mode in {'yes', 'no'}:
            default = _load_default(disease, mode, digest, bool(coverage_digest))
        if defaults == 'require' and default is None:
            raise ValueError(f'Missing, stale or corrupt default summary: {mode}/{disease}')
        datasets = default['datasets'] if default else {}
        workbooks = {}
        for dataset, dietary in [('combined', False), ('dietary', True)]:
            if default is None:
                rows = [plots.summarize_cache(path, disease, exposure, dietary, selection, ethnicity, gender, keep_latest_cohort=keep_latest_cohort)
                        for path, exposure in caches]
                datasets[dataset] = sorted((row for row in rows if row), key=lambda row: row['Pooled RR'])
            rows = datasets[dataset]
            workbooks[dataset] = {
                'filename': f'exposures_meta_analysis_{plots.safe_component(disease)}_{dataset}.xlsx',
                'available': bool(rows), 'exposure_count': len(rows),
            }
        entries = {}
        languages = plots.supported_languages(plots.REPO_ROOT)
        for name, (dataset, direction, dietary) in FORESTS.items():
            count = len(plots._ordered_plot_rows(datasets[dataset], direction))
            suffix = '_dietary' if dietary else ''
            filename = f'forest_{direction}_{plots.safe_component(disease)}{suffix}.pdf'
            entries[name] = _plot_entry(filename, count, languages)
        for name, kind in DIAGNOSTICS.items():
            count = len(plots.heterogeneity_rows(datasets['combined'], kind))
            prefix = 'es' if kind == 'effect' else 'eggers'
            filename = f'plot_{prefix}_vs_heterogeneity_{plots.safe_component(disease)}.pdf'
            entries[name] = _plot_entry(filename, count, languages)
        scope = {'label': disease, 'cache_count': len(caches), 'workbooks': workbooks, 'plots': entries}
        if coverage_digest:
            if default is None:
                from scripts.nonmalignant_summary import coverage
                data = coverage(caches, disease, estimates=datasets['combined'])
            else:
                data = default['evidence_coverage']
            scope['evidence_coverage'] = data
            filename = f'evidence_coverage_{plots.safe_component(disease)}.pdf'
            entries['evidence-coverage'] = dict(_plot_entry(filename, data['exposure_count'], languages), preview=True)
        manifest = {
            'keep_latest_cohort': bool(keep_latest_cohort), 'schema_version': 2, 'canonical_track': 'combined',
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'smoking_status': selection, 'smoking_status_label': smoking.SELECTION_LABELS[selection],
            'ethnicity': ethnicity, 'ethnicity_label': ethnicity_policy.SELECTION_LABELS[ethnicity],
            'gender': gender, 'gender_label': gender_policy.SELECTION_LABELS[gender],
            'smoking_status_note': NOTE, 'baseline_note': BASELINE_NOTE,
            'population_filter_note': POPULATION_NOTE,
            'include_subexposures': mode, 'source_digest': digest,
            'statistics_source_digest': digest,
            'eligibility_note': ('Good or Moderate JBI with an eligible ratio and usable precision. Unknown N is allowed. Blank totals indicate incomplete counts. '
                                 + NOTE + ' ' + POPULATION_NOTE + ' ' + BASELINE_NOTE),
            'languages': list(languages), 'scopes': {plots.safe_component(disease): scope},
        }
        _write_json(folder / 'summary_rows.json', datasets)
        bind_cohort_manifest(manifest, plots.REPO_ROOT, keep_latest_cohort)
        for scope in manifest.get('scopes', {}).values():
            scope['cohort_selection'] = cohort_summary_audit(datasets)
        _write_json(manifest_path, manifest)
        return folder, manifest


def _plot_entry(filename, count, languages):
    return {'filename': filename, 'available': count > 0, 'exposure_count': count,
            'locales': {language: filename if language == 'en' else f'locales/{language}/{filename}'
                        for language in languages} if count else {}}


def ensure_plot(folder, manifest, scope_key, plot_name, locale='en'):
    scope = manifest['scopes'].get(scope_key, {})
    entry = scope.get('plots', {}).get(plot_name, {})
    if not entry.get('available'):
        return None
    locale = locale if locale in manifest['languages'] and locale in entry['locales'] else 'en'
    filename = entry['locales'][locale]
    target = Path(folder) / filename
    with LOCK:
        plots.KEEP_LATEST_COHORT = bool(manifest.get('keep_latest_cohort'))
        presentation_path = Path(folder) / 'plot_presentation.json'
        presentation = json.loads(presentation_path.read_text()) if presentation_path.is_file() else {}
        signature = _presentation_digest()
        preview_ready = not entry.get('preview') or target.with_suffix('.png').is_file()
        if target.is_file() and preview_ready and (plot_name not in FORESTS or presentation.get(filename) == signature):
            return target
        data = json.loads((Path(folder) / 'summary_rows.json').read_text())
        target.parent.mkdir(parents=True, exist_ok=True)
        label = '\n'.join(
            _translated(title, locale) + ': ' + _translated(manifest[field], locale)
            for title, field in [('Smoking status', 'smoking_status_label'),
                                 ('Ethnicity', 'ethnicity_label'), ('Gender', 'gender_label')]
            if field in manifest
        )
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.pdf', delete=False) as handle:
            temporary = Path(handle.name)
        try:
            if plot_name == 'evidence-coverage':
                from scripts.nonmalignant_summary import coverage_plot
                coverage_plot(temporary, scope['evidence_coverage'], scope['label'], manifest['include_subexposures'], locale)
                count = len(scope['evidence_coverage']['exposures'])
                if not temporary.with_suffix('.png').is_file():
                    raise RuntimeError('Evidence coverage renderer did not create the preview.')
            elif plot_name in FORESTS:
                dataset, direction, dietary = FORESTS[plot_name]
                count = plots.forest_plot(temporary, data[dataset], scope['label'], direction, dietary, locale,
                                         smoking_status_label=label, subexposure_mode=manifest['include_subexposures'])
            else:
                count = plots.heterogeneity_plot(temporary, data['combined'], scope['label'], DIAGNOSTICS[plot_name], locale,
                                                smoking_status_label=label, subexposure_mode=manifest['include_subexposures'])
            if count != entry['exposure_count'] or not temporary.is_file():
                raise RuntimeError('Population-filtered plot did not match its saved summary statistics.')
            os.replace(temporary, target)
            presentation[filename] = signature
            _write_json(presentation_path, presentation)
            if (entry.get('preview') or plot_name in DIAGNOSTICS) and temporary.with_suffix('.png').exists():
                os.replace(temporary.with_suffix('.png'), target.with_suffix('.png'))
        finally:
            temporary.unlink(missing_ok=True)
            temporary.with_suffix('.png').unlink(missing_ok=True)
    return target


def ensure_workbook(folder, manifest, scope_key, dataset):
    entry = manifest['scopes'].get(scope_key, {}).get('workbooks', {}).get(dataset, {})
    if not entry.get('available'):
        return None
    target = Path(folder) / entry['filename']
    with LOCK:
        plots.KEEP_LATEST_COHORT = bool(manifest.get('keep_latest_cohort'))
        if not target.is_file():
            data = json.loads((Path(folder) / 'summary_rows.json').read_text())
            from openpyxl import load_workbook
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix='.xlsx', delete=False) as handle:
                temporary = Path(handle.name)
            try:
                plots.workbook(temporary, data[dataset], subexposure_mode=manifest['include_subexposures'])
                book = load_workbook(temporary)
                info = book.create_sheet('Smoking status')
                scope_rows = [('Smoking status', manifest['smoking_status_label'])]
                scope_rows += [(title, manifest[field]) for title, field in [
                    ('Ethnicity', 'ethnicity_label'), ('Gender', 'gender_label')] if field in manifest]
                for row in [*scope_rows,
                            ('Eligibility', manifest.get('eligibility_note', NOTE)),
                            ('Reference risk', manifest.get('baseline_note', BASELINE_NOTE)),
                            ('Source digest', manifest['source_digest'])]:
                    info.append(row)
                info.column_dimensions['A'].width = 22
                info.column_dimensions['B'].width = 100
                book.save(temporary)
                book.close()
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
    return target
