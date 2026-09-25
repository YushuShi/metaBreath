"""Cache population-filtered summary statistics and render saved-data plots."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

from scripts import build_summary_plots as plots
from scripts import smoking_status_policy as smoking
from scripts import study_ethnicity_policy as ethnicity_policy
from scripts import study_gender_policy as gender_policy

VERSION = 2
LOCK = threading.RLock()
NOTE = ('Only explicitly recorded matching smoking strata are included. '
        'Mixed or unreported smoking status is included only in All. '
        'One estimate per study is pooled unless independent populations are documented.')
BASELINE_NOTE = ('Risk conversions retain the general-population reference risk. '
                 'Missing case counts for a selected smoking, ethnicity, or gender subgroup are not estimated.')
POPULATION_NOTE = ('Ethnicity uses reported ethnicity first, then the configured study-country proxy, '
                   'with Unknown as fallback. Gender uses explicitly recorded matching labels only. '
                   'All includes unknown and mixed populations. All selected filters apply together.')
FORESTS = {
    'forest-protective': ('combined', 'protective', False),
    'forest-harmful': ('combined', 'harmful', False),
    'forest-protective-dietary': ('dietary', 'protective', True),
    'forest-harmful-dietary': ('dietary', 'harmful', True),
}
DIAGNOSTICS = {'effect-heterogeneity': 'effect', 'egger-heterogeneity': 'egger'}


def _write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write('\n')
        temporary = Path(handle.name)
    os.replace(temporary, path)


def _hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _translated(value, locale):
    if locale == 'en':
        return value
    catalog = json.loads((plots.REPO_ROOT / 'static/i18n-translations.json').read_text())
    return catalog.get(value, {}).get(locale, value)


def ensure_view(cache_root, output_root, disease, selection, mode, ethnicity='all', gender='all'):
    """Read source caches only; default All continues using existing summaries."""
    selection = smoking.normalize_selection(selection)
    ethnicity = ethnicity_policy.normalize_selection(ethnicity)
    gender = gender_policy.normalize_selection(gender)
    if selection == ethnicity == gender == 'all':
        raise ValueError('All population filters use the existing summary.')
    cache_root, output_root = Path(cache_root), Path(output_root)
    caches = plots.inventory(cache_root).get(disease, [])
    digest = hashlib.sha256(json.dumps([
        VERSION, selection, ethnicity, gender, mode, disease, str(cache_root.resolve()),
        [_hash(path) for path in [Path(plots.__file__), Path(smoking.__file__), Path(__file__),
         Path(ethnicity_policy.__file__), Path(gender_policy.__file__),
         plots.REPO_ROOT / 'meta_analysis.py', plots.REPO_ROOT / 'effect_measure.py',
         plots.REPO_ROOT / 'scripts/subexposure_policy.py', plots.REPO_ROOT / 'scripts/plot_localization.py',
         plots.REPO_ROOT / 'scripts/diagnostic_style.py',
         plots.REPO_ROOT / 'static/i18n-translations.json']],
        [(str(path.relative_to(cache_root)), _hash(path)) for path, _ in caches],
    ], sort_keys=True).encode()).hexdigest()[:24]
    folder = output_root / mode / selection / plots.safe_component(disease) / digest
    manifest_path = folder / 'summary_manifest.json'
    with LOCK:
        if manifest_path.is_file():
            return folder, json.loads(manifest_path.read_text())
        datasets = {}
        workbooks = {}
        for dataset, dietary in [('combined', False), ('dietary', True)]:
            rows = [plots.summarize_cache(path, disease, exposure, dietary, selection, ethnicity, gender)
                    for path, exposure in caches]
            rows = sorted((row for row in rows if row), key=lambda row: row['Pooled RR'])
            datasets[dataset] = rows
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
        manifest = {
            'schema_version': 2, 'canonical_track': 'combined',
            'generated_at': datetime.now(timezone.utc).isoformat(),
            'smoking_status': selection, 'smoking_status_label': smoking.SELECTION_LABELS[selection],
            'ethnicity': ethnicity, 'ethnicity_label': ethnicity_policy.SELECTION_LABELS[ethnicity],
            'gender': gender, 'gender_label': gender_policy.SELECTION_LABELS[gender],
            'smoking_status_note': NOTE, 'baseline_note': BASELINE_NOTE,
            'population_filter_note': POPULATION_NOTE,
            'include_subexposures': mode, 'source_digest': digest,
            'eligibility_note': ('Good or Moderate JBI, eligible ratio effect, and reported total sample size. '
                                 + NOTE + ' ' + POPULATION_NOTE + ' ' + BASELINE_NOTE),
            'languages': list(languages), 'scopes': {plots.safe_component(disease): scope},
        }
        _write_json(folder / 'summary_rows.json', datasets)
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
    locale = locale if locale in manifest['languages'] else 'en'
    filename = entry['locales'][locale]
    target = Path(folder) / filename
    with LOCK:
        if target.is_file():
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
            if plot_name in FORESTS:
                dataset, direction, dietary = FORESTS[plot_name]
                count = plots.forest_plot(temporary, data[dataset], scope['label'], direction, dietary, locale,
                                         smoking_status_label=label, subexposure_mode=manifest['include_subexposures'])
            else:
                count = plots.heterogeneity_plot(temporary, data['combined'], scope['label'], DIAGNOSTICS[plot_name], locale,
                                                smoking_status_label=label, subexposure_mode=manifest['include_subexposures'])
            if count != entry['exposure_count'] or not temporary.is_file():
                raise RuntimeError('Population-filtered plot did not match its saved summary statistics.')
            os.replace(temporary, target)
            if plot_name in DIAGNOSTICS and temporary.with_suffix('.png').exists():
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
