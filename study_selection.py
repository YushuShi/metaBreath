"""Read-only PRISMA-style publication counts from released screening and pools.

A PMID is a report, not a distinct underlying study. Missing retrieval counts
and incomplete interim eligibility ledgers are deliberately left unknown.
"""
from collections import Counter, defaultdict
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from scripts import smoking_status_policy as smoking_policy
from scripts import study_ethnicity_policy as ethnicity_policy
from scripts import study_gender_policy as gender_policy
from cohort_identity import select_latest_cohort_records

ROOT = Path(__file__).resolve().parent
SITE = 'metaBreath'
RETAINED = {'INCLUDE_META', 'ELIGIBLE_NOT_POOLABLE', 'ELIGIBLE_SUBTYPE_REVIEW'}
AUDIT = Path('data/claude_gemini_screening/all_history_through_2026-08-29/r1_selected_decisions.json')
R1_MANIFEST = AUDIT.with_name('r1_precedence_manifest.json')
CAMPAIGN = 'nonmalignant_extension_2026-09-10'
REVIEWED_RELEASE = Path('combined/reviewed_2026_12_28')
REVIEW_STATUS = {'include': 'INCLUDE_META', 'display_only': 'ELIGIBLE_NOT_POOLABLE',
                 'exclude': 'EXCLUDE', 'hold': 'UNRESOLVED_R3'}
REASONS = {
    'S2-REVIEW': 'Publication is a review or meta-analysis',
    'S2-NONPRIMARY': 'Not an eligible primary study',
    'S2-ANIMAL': 'Animal or laboratory study',
    'S2-EXPOSURE-MISMATCH': 'Exposure outside the review scope',
    'S2-COMPOUND': 'Exposure inseparable from a mixture',
    'S2-CANCER-MISMATCH': 'Disease outside the review scope',
    'S2-WRONG-OUTCOME': 'Outcome outside the review scope',
    'S2-POSTDIAGNOSIS': 'Exposure assessed only after diagnosis',
    'S2-BENIGN-ONLY': 'Nonmalignant disease only',
    'S2-MENDELIAN-RANDOMIZATION': 'Mendelian randomization or genetic instruments',
    'S2-GENOTYPE-INTERACTION': 'Genotype-specific effect or interaction',
    'S2-GENETIC-FOCUS': 'Genetic focus without a population-wide estimate',
    'S2-DIAGNOSTIC-MECHANISTIC': 'Diagnostic or mechanistic research',
    'S2-NO-TARGET-ESTIMATE': 'No separable target estimate',
    'S2-DUPLICATE': 'Duplicate or overlapping analysis',
    'DECEMBER-EXCLUDE': 'Excluded on individual review in December 2026',
}


def _stamp(path):
    stat = path.stat()
    return str(path), stat.st_mtime_ns, stat.st_size


def _pmid(row):
    value = row.get('pmid') or row.get('PMID') or str(row.get('context_id', '')).split('|')[0]
    value = str(value).strip()
    if not value.isdigit():
        raise ValueError('A screening record lacks a valid PubMed identifier.')
    return value


def _key(row):
    return (row.get('disease') or row.get('cancer'), row.get('exposure'),
            str(row.get('outcome') or row.get('endpoint') or 'Incidence').casefold())


def _group_audit_rows(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[_key(row)].append({
            'pmid': _pmid(row), 'context_id': row.get('context_id'),
            'decision': row.get('decision'), 'final_status': row.get('final_status'),
            'exclusion_code': row.get('exclusion_code'),
            **_pooling_evidence(row, assessment=True),
        })
    return dict(grouped)


@lru_cache(maxsize=12)
def _audit_packet(path, modified, size):
    raw = Path(path).read_bytes()
    return _group_audit_rows(json.loads(raw)['results']), {
        'path': str(Path(path).relative_to(ROOT)), 'sha256': hashlib.sha256(raw).hexdigest()}


@lru_cache(maxsize=4)
def _review_packet(path, modified, size):
    """One decision per PMID, exposure and disease, independent of contrast count."""
    raw = Path(path).read_bytes()
    packet = json.loads(raw)
    if (not isinstance(packet, dict) or packet.get('version') != 1
            or not isinstance(packet.get('contexts'), dict)):
        raise ValueError('Invalid December adjudication ledger.')
    grouped = defaultdict(dict)
    for context, item in packet['contexts'].items():
        if not isinstance(item, dict):
            raise ValueError('Invalid December adjudication context.')
        pmid = _pmid(item)
        key = _key(item)
        status = item.get('status')
        if (not key[0] or not key[1] or context != f'{pmid}|{key[1]}|{key[0]}'
                or status not in REVIEW_STATUS):
            raise ValueError('Invalid December adjudication context.')
        grouped[key][context] = {
            'context_id': context, 'pmid': pmid, 'final_status': REVIEW_STATUS[status],
            'exclusion_code': 'DECEMBER-EXCLUDE' if status == 'exclude' else None,
            'adjudicated_display_only': status == 'display_only',
        }
    return dict(grouped), {'path': str(Path(path).relative_to(ROOT)),
                           'sha256': hashlib.sha256(raw).hexdigest()}


def _review_decisions(selected):
    """Apply the supplementary ledgers only to their published cache generation."""
    overrides, sources = {}, []
    if not Path(selected['source']['path']).is_relative_to(REVIEWED_RELEASE):
        return overrides, sources
    for name in ('manual.json', 'r3.json'):
        path = ROOT / 'data/december_review' / name
        if not path.is_file():
            continue
        groups, source = _review_packet(*_stamp(path))
        decisions = groups.get(selected['key'], {})
        if decisions:
            if overrides.keys() & decisions.keys():
                raise ValueError('Duplicate December adjudication context.')
            overrides.update(decisions)
            sources.append(source)
    return overrides, sources


def _revised_decisions(final, overrides):
    """Supersede all earlier rows for a reviewed context and retain later additions."""
    return [row for row in final if row.get('context_id') not in overrides] + list(overrides.values())


@lru_cache(maxsize=2)
def _r1_manifest(path, modified, size):
    raw = Path(path).read_bytes()
    manifest = json.loads(raw)
    sources = manifest.get('sources')
    if manifest.get('schema_version') != 1 or not isinstance(sources, list) or not sources:
        raise ValueError('Invalid initial-screen precedence manifest.')
    if sorted(source.get('precedence', -1) for source in sources) != list(range(len(sources))):
        raise ValueError('Initial-screen source precedence is incomplete or duplicated.')
    sources = sorted(sources, key=lambda source: source['precedence'])
    for index, source in enumerate(sources):
        name, scope = source.get('source'), source.get('scope_exposures')
        if (not isinstance(name, str) or name in {'', '.', '..'} or Path(name).name != name
                or not isinstance(scope, list) or not all(isinstance(x, str) and x.strip() == x and x for x in scope)
                or len(scope) != len(set(scope)) or source.get('scope_exposure_count') != len(scope)
                or source.get('coverage') not in {'baseline', 'all_history_exposure_replacement', 'additive_contexts'}
                or (source['coverage'] == 'baseline') != (index == 0)):
            raise ValueError('Invalid initial-screen source scope or coverage rule.')
    return {**manifest, 'sources': sources}, {
        'path': str(Path(path).relative_to(ROOT)), 'sha256': hashlib.sha256(raw).hexdigest()}


@lru_cache(maxsize=2)
def _reconstructed_initial_audit(manifest_stamp, source_stamps):
    """Replay released R1 precedence without creating an ignored audit packet."""
    manifest, provenance = _r1_manifest(*manifest_stamp)
    allowed = {exposure for source in manifest['sources'] for exposure in source['scope_exposures']}
    if len(allowed) != manifest.get('catalog_exposure_count'):
        raise ValueError('Initial-screen exposure coverage differs from its manifest.')
    selected, sources = {}, [provenance]
    for source, stamp in zip(manifest['sources'], source_stamps, strict=True):
        path = Path(stamp[0])
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != source.get('first_screen_sha256'):
            raise ValueError('Initial-screen source checksum differs: ' + source['source'])
        packet = json.loads(raw)
        if not isinstance(packet.get('results'), list):
            raise ValueError('Initial-screen source results are missing.')
        rows = [row for row in packet['results'] if isinstance(row, dict) and row.get('exposure') in allowed]
        if len(rows) != source.get('current_catalog_results'):
            raise ValueError('Initial-screen source context count differs from its manifest.')
        if source['coverage'] == 'all_history_exposure_replacement':
            scope = set(source['scope_exposures'])
            selected = {cid: row for cid, row in selected.items() if row['exposure'] not in scope}
        seen = set()
        for row in rows:
            pmid, key, cid = _pmid(row), _key(row), row.get('context_id')
            if (not all(isinstance(value, str) and value and value.strip() == value for value in key)
                    or cid != f'{pmid}|{key[1]}|{key[0]}' or cid in seen
                    or row.get('decision') not in {'PASS', 'FAIL'}):
                raise ValueError('Invalid or duplicate initial-screen context.')
            seen.add(cid)
            if source['coverage'] != 'additive_contexts' or cid not in selected:
                selected[cid] = row
        sources.append({'path': str(path.relative_to(ROOT)), 'sha256': digest})
    counts = Counter(row['decision'] for row in selected.values())
    if (len(selected) != manifest.get('selected_contexts')
            or counts['PASS'] != manifest.get('selected_pass')
            or counts['FAIL'] != manifest.get('selected_fail')):
        raise ValueError('Reconstructed initial-screen totals differ from the released manifest.')
    return _group_audit_rows(selected[cid] for cid in sorted(selected)), sources


def _initial_audit(incomplete=False):
    path = ROOT / (Path('data/monthly_updates') / CAMPAIGN / 'first_screen.json' if incomplete else AUDIT)
    try:
        groups, source = _audit_packet(*_stamp(path))
        return groups, [source]
    except FileNotFoundError:
        if incomplete:
            raise
    manifest_stamp = _stamp(ROOT / R1_MANIFEST)
    manifest, _ = _r1_manifest(*manifest_stamp)
    source_stamps = tuple(_stamp(ROOT / 'data/monthly_updates' / source['source'] / 'chatgpt_first_screen.json')
                          for source in manifest['sources'])
    return _reconstructed_initial_audit(manifest_stamp, source_stamps)


def _interim_root():
    """Follow the same checksum-bound active release pointer as the app."""
    if SITE == 'metaBreath':
        pointer = ROOT / 'combined/nonmalignant_active_view.json'
        if not pointer.exists():
            return None
        data = json.loads(pointer.read_text())
        root = ROOT / 'combined' / data['namespace']
    else:
        base = ROOT / 'combined' / CAMPAIGN
        pointer = base / 'active_interim_view.json'
        if not pointer.exists():
            return None
        data = json.loads(pointer.read_text())
        root = base / data['view_path']
    root = root.resolve()
    if not root.is_relative_to((ROOT / 'combined').resolve()):
        raise ValueError('Invalid interim evidence path.')
    raw = (root / 'interim_manifest.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != data.get('manifest_sha256'):
        raise ValueError('Interim evidence manifest checksum differs.')
    return root


def _saved_pool_row(row):
    return (row.get('subexposure_pooling_selected') is True
            and row.get('disease_scope_pooling_selected') is not False
            and row.get('disease_hierarchy_pooling_selected') is not False)


@lru_cache(maxsize=4096)
def _pool_packet(path, modified, size):
    raw = Path(path).read_bytes()
    packet = json.loads(raw)
    if not packet.get('headline'):
        return None
    rows = packet.get('studies') or []
    pooled = {_pmid(row) for row in rows if _saved_pool_row(row)}
    if not pooled:
        return None
    return {
        'key': _key(packet), 'pool': sorted(pooled),
        'candidate_rows': [row for row in rows if _pmid(row) in pooled],
        'table_reports': sorted({_pmid(row) for row in rows}),
        'nonpooling_evidence': [dict(pmid=_pmid(row), saved_pool=True, **_pooling_evidence(row))
                                for row in rows if _pmid(row) not in pooled],
        'review_pending': any(row.get('requires_key_review') for row in rows),
        'source': {'path': str(Path(path).relative_to(ROOT)),
                   'sha256': hashlib.sha256(raw).hexdigest()},
    }


def _pools():
    from scripts.reviewed_release import cache_root

    roots = [(ROOT / 'combined/provisional_ui', False)]
    interim = _interim_root()
    if interim:
        roots.append((interim, True))
    pools = {}
    for root, incomplete in roots:
        for path in sorted(cache_root(root, 'no').glob('*/*_true_core.json')):
            packet = _pool_packet(*_stamp(path))
            if packet:
                pools[packet['key']] = {**packet, 'incomplete': incomplete,
                                       'release_root': root}
    return pools


def selection_catalog():
    """Disease/exposure/outcome options with a released direct-exposure pool."""
    catalog = {}
    for disease, exposure, outcome in sorted(_pools(), key=lambda key: tuple(str(x).casefold() for x in key)):
        catalog.setdefault(disease, {}).setdefault(exposure, []).append(outcome)
    return catalog


def _reason_counts(rows, excluded):
    by_report = defaultdict(set)
    for row in rows:
        if row['pmid'] in excluded:
            by_report[row['pmid']].add(row.get('exclusion_code') or 'UNSPECIFIED')
    counts = Counter()
    for pmid in excluded:
        codes = by_report[pmid]
        if len(codes) > 1:
            label = 'Multiple recorded eligibility reasons'
        else:
            code = next(iter(codes), 'UNSPECIFIED')
            label = REASONS.get(code, 'Reason not recorded' if code == 'UNSPECIFIED'
                                else 'Other recorded criterion (' + code + ')')
        counts[label] += 1
    return [{'label': label, 'count': count} for label, count in
            sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _pooling_evidence(row, *, assessment=False):
    """Retain recorded explanations, never infer a cause from cache absence."""
    fields = ('final_status', 'missing_key_fields', 'missing_quantitative_fields',
              'invalid_key_fields', 'requires_key_review', 'manual_review_pending',
              'exposure_classification_ambiguous', 'poolability_reason',
              'display_only_reason', 'subexposure_pooling_reason',
              'disease_scope_pooling_reason', 'disease_hierarchy_pooling_reason')
    evidence = {field: row.get(field) for field in fields}
    if assessment and row.get('final_status') != 'ELIGIBLE_NOT_POOLABLE':
        # Earlier validation flags can survive a later INCLUDE_META decision.
        for field in ('missing_key_fields', 'missing_quantitative_fields',
                      'invalid_key_fields', 'exposure_classification_ambiguous'):
            evidence[field] = None
    provisional = row.get('provisional_ui_selection') or {}
    evidence['provisional_reason'] = provisional.get('reason')
    evidence['provisional_pending'] = provisional.get('pending')
    return evidence


def _primary_nonpoolable_reason(evidence):
    """Classify only explicit recorded pooling restrictions."""
    texts = [str(row.get(field) or '') for row in evidence for field in
             ('display_only_reason', 'poolability_reason', 'provisional_reason',
              'subexposure_pooling_reason', 'disease_scope_pooling_reason',
              'disease_hierarchy_pooling_reason')]
    joined = ' '.join(texts).casefold()
    restrictions = sorted({str(row[field]) for row in evidence for field in
                           ('subexposure_pooling_reason', 'disease_scope_pooling_reason',
                            'disease_hierarchy_pooling_reason') if row.get(field)})
    if 'same population twice' in joined:
        label = 'Overlapping population; another estimate selected'
    elif 'no validated disease baseline' in joined:
        label = 'No validated disease baseline for risk conversion'
    elif 'diagnostic case-control association, not incident risk' in joined:
        label = 'Diagnostic association does not match the incidence pool'
    elif restrictions:
        label = '; '.join(restrictions)
    elif (any(row.get(field) for row in evidence for field in
              ('missing_key_fields', 'missing_quantitative_fields', 'invalid_key_fields'))
          or 'quantitative inputs remain incomplete' in joined
          or 'neither pipeline supplies a complete eligible estimate' in joined):
        label = 'Required quantitative inputs missing or invalid'
    elif ('no resolved estimate meets all existing' in joined
          or 'existing jbi grade or required fields do not meet' in joined):
        label = 'Recorded quantitative or appraisal criteria not met'
    elif (any(row.get('requires_key_review') or row.get('manual_review_pending')
              or row.get('provisional_pending') for row in evidence)
          or 'both candidates are retained for review' in joined):
        label = 'Estimate selection or human review pending'
    elif any(row.get('exposure_classification_ambiguous') for row in evidence):
        label = 'Exposure classification requires clarification'
    elif any(row.get('final_status') == 'ELIGIBLE_SUBTYPE_REVIEW' for row in evidence):
        label = 'Disease subtype review pending'
    elif any(row.get('adjudicated_display_only') for row in evidence):
        label = 'Retained for display only after individual review'
    else:
        label = None
    return label


def _nonpoolable_reason_counts(rows, nonpooled):
    """One primary reason per PMID; current saved restrictions take precedence."""
    by_report = defaultdict(list)
    for row in rows:
        if row['pmid'] in nonpooled:
            by_report[row['pmid']].append(row)
    counts = Counter()
    for pmid in nonpooled:
        evidence = by_report[pmid]
        current = [row for row in evidence if row.get('saved_pool')]
        prior = [row for row in evidence if not row.get('saved_pool')]
        label = (_primary_nonpoolable_reason(current)
                 or _primary_nonpoolable_reason(prior)
                 or 'Specific pooling reason not recorded')
        counts[label] += 1
    return [{'label': label, 'count': count} for label, count in
            sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _report_counts(first, final, pool, pool_rows=()):
    """Partition reports; missing/unknown detailed decisions remain pending."""
    first_by_context = {}
    for row in first:
        context = row.get('context_id')
        if not context or context in first_by_context or row.get('decision') not in {'PASS', 'FAIL'}:
            raise ValueError('Invalid or duplicate initial-screen context.')
        first_by_context[context] = row
    final_by_pmid = defaultdict(list)
    for row in final:
        prior = first_by_context.get(row.get('context_id'))
        if prior and (prior['pmid'] != row['pmid'] or prior['decision'] != 'PASS'):
            raise ValueError('Detailed decisions do not reconcile with initial screening.')
        final_by_pmid[row['pmid']].append(row)
    screened = {row['pmid'] for row in first}
    passed = {row['pmid'] for row in first if row['decision'] == 'PASS'}
    assessed = passed | set(final_by_pmid)
    retained = {pmid for pmid, rows in final_by_pmid.items()
                if any(row.get('final_status') in RETAINED for row in rows)}
    excluded = {pmid for pmid, rows in final_by_pmid.items()
                if all(row.get('final_status') == 'EXCLUDE' for row in rows)}
    # A report with any unreviewed context cannot be assigned to exclusions.
    reviewed_contexts = {row.get('context_id') for row in final}
    missing = {row['pmid'] for row in first
               if row['decision'] == 'PASS' and row['context_id'] not in reviewed_contexts}
    excluded -= missing
    pending = assessed - retained - excluded
    if not set(pool) <= retained:
        raise ValueError('Current pooled reports do not reconcile with eligibility decisions.')
    return {
        'screened': len(screened), 'screening_excluded': len(screened - assessed),
        'additional_reports': len(assessed - screened), 'assessed': len(assessed),
        'eligibility_excluded': len(excluded), 'pending_reports': len(pending),
        'included_reports': len(retained), 'poolable_reports': len(set(pool)),
        'nonpoolable_reports': len(retained - set(pool)),
        'reasons': _reason_counts(final, excluded),
        'nonpoolable_reasons': _nonpoolable_reason_counts(
            [row for row in final if row.get('final_status') in RETAINED] + list(pool_rows),
            retained - set(pool)),
    }


def _population_scope(smoking_status, ethnicity, gender):
    """Expose the same canonical population choices as the analysis pages."""
    smoking_status = smoking_policy.normalize_selection(smoking_status)
    ethnicity = ethnicity_policy.normalize_selection(ethnicity)
    gender = gender_policy.normalize_selection(gender)
    return {
        'smoking_status': smoking_status,
        'smoking_status_label': smoking_policy.SELECTION_LABELS[smoking_status],
        'smoking_options': [{'key': key, 'label': smoking_policy.SELECTION_LABELS[key]}
                            for key in smoking_policy.MAIN_SELECTIONS],
        'ethnicity': ethnicity,
        'ethnicity_label': 'All' if ethnicity == 'all' else ethnicity,
        'ethnicity_options': [{'key': 'all', 'label': 'All'}] + [
            {'key': key, 'label': key} for key in ethnicity_policy.CATEGORIES],
        'gender': gender,
        'gender_label': gender_policy.SELECTION_LABELS[gender],
        'gender_options': [{'key': key, 'label': gender_policy.SELECTION_LABELS[key]}
                           for key in gender_policy.SELECTIONS],
    }


def _population_pool(selected, scope):
    """Re-elect a valid estimate per report before cohort deduplication.

    Historical screening totals and the saved direct-exposure pool are fixed.
    Current filters all apply to a single estimate. If the newest report has no
    eligible estimate for this population, an earlier one can still qualify.
    """
    import pandas as pd
    import meta_analysis
    from scripts.analysis_evidence import prepare_row, select_estimates

    disease, exposure, outcome = selected['key']
    parent = set(selected['pool'])
    candidates = [prepare_row(row) for row in selected['candidate_rows']
                  if _pmid(row) in parent
                  and ethnicity_policy.matches(row, scope['ethnicity'])
                  and gender_policy.matches(row, scope['gender'])
                  and row.get('disease_scope_pooling_selected') is not False
                  and row.get('disease_hierarchy_pooling_selected') is not False]
    if not candidates:
        return []
    frame = meta_analysis.filter_curated_meta_analysis_exclusions(
        pd.DataFrame(candidates), disease, exposure, outcome)
    frame = meta_analysis.human_pooling_rows(frame)
    if meta_analysis.is_new_disease(disease):
        frame = meta_analysis.nonmalignant_evidence_rows(frame, for_pooling=True)
        if meta_analysis.baseline_risk_for_disease(disease) is None and 'Effect Type' in frame:
            frame = frame.loc[frame['Effect Type'].map(meta_analysis.normalize_effect_type).eq('RR')]
    columns = ('Effect Size', 'Lower CI', 'Upper CI')
    if frame.empty or not set(columns + ('Effect Type', 'Quality Score')).issubset(frame):
        return []
    for key in columns:
        frame[key] = pd.to_numeric(frame[key], errors='coerce')
    frame = frame.loc[
        frame['Quality Score'].astype(str).str.strip().str.casefold().isin({'good', 'moderate'})
        & frame['Effect Type'].map(meta_analysis.is_eligible_effect_type)
        & frame['Lower CI'].gt(0)
        & frame['Upper CI'].gt(frame['Lower CI'])
        & frame['Upper CI'].lt(float('inf'))
        & frame['Lower CI'].le(frame['Effect Size'])
        & frame['Effect Size'].le(frame['Upper CI'])]
    if scope['smoking_status'] != 'all':
        frame = pd.DataFrame(smoking_policy.project_rows(
            frame.to_dict('records'), scope['smoking_status'], exposure))
    if frame.empty:
        return []
    estimates = select_estimates(frame, exposure, scope['gender'], disease=disease)
    retained, _ = select_latest_cohort_records(
        estimates.to_dict('records'), repo_root=ROOT, group_fields=[])
    return retained


def _population_report_counts(selected, scope):
    parent = set(selected['pool'])
    matched = {_pmid(row) for row in _population_pool(selected, scope)}
    return {'population_pooled_reports': len(matched),
            'population_excluded_reports': len(parent - matched)}


def build_selection_flow(disease=None, exposure=None, outcome=None,
                         smoking_status='all', ethnicity='all', gender='all'):
    population_scope = _population_scope(smoking_status, ethnicity, gender)
    pools = _pools()
    catalog = selection_catalog()
    if not catalog:
        return {'available': False, 'error': 'No current saved pooled result is available.',
                'catalog': {}, **population_scope}
    preferred = 'Lung and bronchus cancer' if SITE == 'metaBreath' else 'Colorectal cancer'
    disease = disease if disease in catalog else (preferred if preferred in catalog else next(iter(catalog)))
    exposures = catalog[disease]
    exposure = exposure if exposure in exposures else next(iter(exposures))
    outcomes = exposures[exposure]
    outcome = outcome.casefold() if outcome and outcome.casefold() in outcomes else outcomes[0]
    selected = pools[(disease, exposure, outcome)]
    flow = {'available': True, 'disease': disease, 'exposure': exposure, 'outcome': outcome,
            'catalog': catalog, 'exposures': list(exposures), 'outcomes': outcomes,
            'partial': selected['incomplete'], 'notes': [], 'provenance': [selected['source']],
            **population_scope, **_population_report_counts(selected, population_scope)}
    key = (disease, exposure, outcome)
    try:
        first_groups, sources = _initial_audit(selected['incomplete'])
        first = first_groups.get(key, [])
        flow['provenance'][0:0] = sources
        overrides, review_sources = _review_decisions(selected)
        if selected['incomplete']:
            # Released interim caches do not contain the complete detailed-screen
            # cohort. Absence from a cache is never an exclusion decision.
            screened = {row['pmid'] for row in first}
            passed = {row['pmid'] for row in first if row['decision'] == 'PASS'}
            flow.update(screened=len(screened), screening_excluded=len(screened - passed),
                        additional_reports=0, assessed=len(passed), eligibility_excluded=None,
                        pending_reports=None, included_reports=len(selected['table_reports']),
                        poolable_reports=len(selected['pool']),
                        nonpoolable_reports=len(set(selected['table_reports']) - set(selected['pool'])),
                        reasons=[], nonpoolable_reasons=_nonpoolable_reason_counts(
                            selected['nonpooling_evidence'],
                            set(selected['table_reports']) - set(selected['pool'])))
            manifest = selected['release_root'] / 'interim_manifest.json'
            flow['provenance'].append({'path': str(manifest.relative_to(ROOT)),
                                      'sha256': hashlib.sha256(manifest.read_bytes()).hexdigest()})
            flow['notes'].append('Screening for this nonmalignant disease is incomplete. Initial screening counts are available, but the released interim evidence table is not a complete detailed-assessment ledger. Detailed exclusions and reports awaiting decisions are therefore not quantified; the evidence-table count is not a final inclusion total.')
        else:
            final_groups, source = _audit_packet(*_stamp(ROOT / 'combined/provisional_ui/effective_results.json'))
            flow['provenance'].append(source)
            final = _revised_decisions(final_groups.get(key, []), overrides)
            flow.update(_report_counts(first, final, selected['pool'],
                                       selected['nonpooling_evidence']))
            if flow['additional_reports']:
                flow['notes'].append('Additional reports entered detailed assessment through later review or manual additions; they were not present in the selected initial-screen cohort.')
            if flow['pending_reports']:
                flow['notes'].append('Reports without a terminal detailed-screen decision remain awaiting assessment and are not counted as exclusions.')
        if overrides:
            flow['provenance'].extend(review_sources)
            flow['notes'].append('The December 2026 review supersedes earlier decisions for matching reports in this disease and exposure.')
        for name in ('data/cohort_registry.json', 'data/cohort_fulltext.json', 'cohort_identity.py'):
            path = ROOT / name
            if path.is_file():
                flow['provenance'].append({'path': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        flow['notes'].append('The saved pool counts published reports. The final population count applies current eligibility and keeps only the latest eligible publication per identified cohort.')
        if selected['review_pending']:
            flow['notes'].append('The current saved evidence includes provisional estimates awaiting human review.')
    except (OSError, ValueError, KeyError) as exc:
        flow.update(available=False, error='The saved screening ledger cannot currently be reconciled with this pooled result. ' + str(exc))
    return deepcopy(flow)
