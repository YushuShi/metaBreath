"""Build the public December R3 decisions from the private, frozen screening audit.

Run from this checkout with the three 2026-12-28 audit directories available.
The application needs only the generated file. Do not distribute the source
reviews, excerpts, local article references or screening transcripts.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import NormalDist
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.relaxed_poolability import canonical_ratio

POLICY = ROOT / 'outputs/r3_policy_2026-12-28'
PAIRED = ROOT / 'outputs/r3_local_2026-12-28'
ASTRA = ROOT / 'outputs/r3_astra_2026-12-28'
DEST = ROOT / 'data/december_review/r3.json'
AUDIT = 'metaBreath_R3_adjudication.csv'
REVISED = 'metaBreath_R3_revised_estimates.csv'
Z95 = NormalDist().inv_cdf(.975)
NUMBERS = ('effect_size', 'ci_lower', 'ci_upper')
SPECIMEN = 'human_biospecimen'
TRIPLE = re.compile(r'(\d+(?:\.\d+)?)\s*\((\d+(?:\.\d+)?)–(\d+(?:\.\d+)?)\)')


def read(path, fingerprint):
    if hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint:
        raise ValueError(f'Unverified input {path.name}')
    with path.open(encoding='utf-8-sig', newline='') as handle:
        return list(csv.DictReader(handle))


def bibliography():
    records = {}
    for path in ('claude_gemini_screening/all_history_through_2026-08-29/r1_pass_candidates.json',
                 'monthly_updates/nonmalignant_extension_2026-09-10/candidates.json'):
        for item in json.loads((ROOT / 'data' / path).read_text())['articles']:
            records[item['pmid']] = (item['authors'], item['published_date'])
    return records


# Supplement the shared registry with identities explicit in the participants
# and methods sections. The two seven-cohort papers enumerate their contributors
# in Table 1. Their sex-specific results cover only the corresponding cohorts.
POOLED = {'16155281', '14744731'}
COHORT_MEMBERS = {
    'UK Biobank': '41411000 40850790 42397743 41793481 42105114 39740299 40651543 40273606 '
                  '39934487 38971468 39233532 37094679 34558660 42420989',
    'PLCO Cancer Screening Trial': '38447490 39029269',
    'Singapore Chinese Health Study': '42236382 14504200',
    'Dongfeng-Tongji Cohort': '35654255',
    'Canadian Partnership for Tomorrow’s Health': '35302182',
    'Balcova Heart Study': '32794165',
    'Alberta Tomorrow Project': '31535325',
    'Busselton Health Study': '30982554 16343942',
    'EPIC-Heidelberg': '29574909',
    'Nord-Trøndelag Health Study': '29080012',
    'Cohort of Swedish Men': '27789447',
    'Diet, Cancer and Health': '20004999',
    'Wittenoom vitamin A program': '16835500 9455794',
    'Netherlands Cohort Study': '27082137 26156734 10794479 16155281 14744731',
    'New York State Cohort': '9427425 16155281 14744731',
    'ATBC Cancer Prevention Study': '15229119 12876090 12226001 8901854 7495243 16155281 14744731',
    'Health Professionals Follow-Up Study': '11010942 16155281 14744731',
    'Nurses’ Health Study': '10530619 7707436 11010942 16155281 14744731',
    'Iowa Women’s Health Study': '16201844 8425185 16155281 14744731',
    'Canadian National Breast Screening Study': '16155281 14744731',
    'Finnish Mobile Clinic Health Examination Survey': '12198000 8512253 1897503 2239900 2332904 34398974',
    'Nutritional Prevention of Cancer Trial': '12433704',
    'Beta-Carotene and Retinol Efficacy Trial': '11588133',
    'Shanghai Cohort Study': '11440962',
    'Zutphen Study': '9054240',
    'Physicians’ Health Study': '8602179',
    'Leisure World Cohort Study': '1610967',
    'Honolulu Heart Program': '2226103 3986777',
    'Italian and Swiss laryngeal case-control study 1992–2000': '17093154 12946043 12796029 12115553 12588092',
    'Prague and Central Bohemia lung cancer case-control study': '18348651 15190423 15548939',
    'Central and Eastern Europe upper aerodigestive tract study': '18512121 17244634',
    'Maier laryngeal case-control study, Germany': '9197510 1521046',
    'Western Sweden lung cancer case-control study 1981–1985': '8666501 8785669',
}


def cohorts(pmid, gender):
    names = [k for k, publication_ids in COHORT_MEMBERS.items() if pmid in publication_ids.split()]
    if pmid in POOLED or pmid == '11010942':
        men = {'ATBC Cancer Prevention Study', 'Health Professionals Follow-Up Study'}
        women = {'Nurses’ Health Study', 'Iowa Women’s Health Study', 'Canadian National Breast Screening Study'}
        omit = {'Male': women, 'Female': men}.get(gender, set())
        names = [name for name in names if name not in omit]
    return names


def count(value):
    return int(value.replace(',', '')) if value else None


def triple(record):
    if all(record[k] for k in NUMBERS):
        return tuple(float(record[k]) for k in NUMBERS)
    return None


def selected(raw, order, reviewer='gpt-6-luna'):
    return next(x for x in raw if x['Reviewer'] == reviewer and int(x['Order']) == order)


# Secondary sex-specific estimates for reports with a published combined
# contrast. Only the reviewed exposure/model and endpoint are used. Keys refer
# to R3 index and the one-based reviewer order in the fingerprinted audit.
# Omit distinct scores, histologies, beverages and residual nutrient fractions.
SEX_ORDERS = {
    2: (2,), 3: (5, 6), 9: (5, 6), 42: (2, 3),
    **{i: (2, 3) for i in range(51, 57)},
    73: (2, 3), 74: (16, 18), 158: (2, 3), 159: (2, 3),
    168: (6, 9), 170: (6, 9), 171: (3,), 182: (14,),
    190: (3, 4), 191: (3, 4), 192: (5, 9),
    200: (3, 4), 201: (3, 4), 202: (3, 4),
    229: (3, 4), 230: (6, 7), 231: (6, 7), 286: (2, 3),
    304: (2, 3), 306: (8, 12), 340: (7,), 400: (2, 3),
    402: (2, 3), 403: (2, 3), 532: (6, 9),
}

# A source reread supplied CIs absent from both original extractions.
# The ratio and confidence limits come from the adjudicated finding, never
# from a nearby contrast. The analyst labels below are specific to that row.
TABLE_LABELS = {
    417: ('Dietary beta-carotene ≥12,592 IU', '≤4,886 IU'),
    420: ('Tomatoes ≥3 servings/week', '≤0.5 servings/week'),
    421: ('Dietary vitamin C ≥189 mg/day', '≤99 mg/day'),
    494: ('Lowest retinol index tertile', 'Highest retinol index tertile'),
    495: ('Lowest vitamin C index tertile', 'Highest vitamin C index tertile'),
}

# Divisions explicitly identified as independent in the review. Never give
# distinct IDs to alternative measurements or different models on one sample.
POPULATIONS = {33, 153, 154, 155, 179, 204, 205, 376, 413, 503}
CASES = {131: 255, 173: 118, 274: 157, 276: 153, 284: 467, 427: None, 540: 184}


def smoking(i, stratum):
    # Restrict only explicitly defined analysis populations. "Nonsmoker"
    # alone could include former smokers.
    if i == 376:
        return stratum
    if i in (25, 26, 40, 43, 44, 60, 131, 274, 275, 276, 339, 340,
             425, 426, 460, 461, 494, 495):
        return 'Never smoker'
    return 'NA'


def pick(a, raw, values, total):
    """Attach metadata only for a matching ratio and both interval limits."""
    i = int(a['R3 index'])
    choices = [x for x in raw if triple(x) == values]
    if not choices:
        raise ValueError(f'No numerical source for R3 {i} {values}')
    chosen = {'Luna': 'gpt-6-luna', 'Haiku': 'claude-haiku-5-5'}.get(a['Astra selection'])
    def rank(x):
        return (x['exposure_measurement_type'] == a['Measurement type'],
                count(x['total_n']) == total, x['Reviewer'] == chosen,
                bool(x['comparison_direction']), x['gender'] != 'NA', -int(x['Order']))
    return max(choices, key=rank)


def revised_inputs(a, raw, revised):
    i = int(a['R3 index'])
    for x in revised:
        values = tuple(float(x[k]) for k in ('Effect', 'Lower 95% CI', 'Upper 95% CI'))
        match = re.match(r'(\S+) #(\d+)', x['R3 matching estimates'])
        if match:
            z = selected(raw, int(match[2]), match[1])
            assert triple(z) == values and z['gender'] == x['Gender'], (i, values)
        else:
            assert i in (57, 512, 538, 539)
            z = {}
        route = x['Both analysis']
        scope = route.startswith('Synthesis candidate')
        continuous = bool(re.search(r'ln-unit|Increase of', x['Comparator']))
        yield dict(raw=z, values=values, measure=x['Measure'], gender=x['Gender'],
                   total=count(x['N']), cases=count(x['Cases']), exposure=x['Measurement type'],
                   comparison=x['Comparator'], reference=x['Reference'], model=x['Model'],
                   direction=x['Reported direction'], stratum=x['Stratum'], use=x['Use'],
                   continuous=continuous, source=x['Table reference'], ci_basis=x['CI basis'],
                   sex_specific_counts=scope, route=route,
                   block=x['Use'] == 'Overlapping alternative',
                   no_both=route.startswith(('Sex-specific only', 'Overall Q4', 'Male estimate only')))


def original_inputs(a, raw):
    """Bind unchanged, approved adjudications to the corresponding R3 source."""
    i = int(a['R3 index'])
    finding = a['Current finding']
    values = [tuple(map(float, x)) for x in TRIPLE.findall(finding)]
    totals = [count(x) for x in re.findall(r'\bN\s*=\s*([0-9][0-9,]*)', finding)]
    block = ('nonpoolable' in finding.lower() or i in (206, 207)
             or a['JBI assessment'] not in ('Good', 'Moderate', 'Both grades qualify'))
    if i == 448:
        # No interval for the male tertile contrast. Female median split is
        # usable only in the female analysis and cannot stand in for Both.
        yield dict(raw=selected(raw, 1), total=446, cases=177, block=True,
                   use='No matching interval')
        x = selected(raw, 3)
        assert triple(x) == (.7, .2, 2.1)
        yield dict(raw=x, values=triple(x), total=169, cases=24, no_both=True,
                   use='Sex-specific')
        return
    if i == 540:
        # Adjudicator converted the reported 90% limits to 95% on log scale.
        values = [(4.8, 2.01, 11.45)]
    if not values or i == 412:  # SIR expressed on a 100 baseline
        assert block, i
        sexes = {x['gender'] for x in raw if x['gender']}
        yield dict(raw={}, gender=next(iter(sexes)) if len(sexes) == 1 else 'NA',
                   total=totals[0] if len(totals) == 1 else None, block=True,
                   use='No eligible ratio with a matching interval')
        return
    assert len(totals) in (0, 1, len(values)), i
    for position, value in enumerate(values):
        total = totals[min(position, len(totals)-1)] if totals else None
        meta = dict(values=value, total=total, block=block, use='Preferred')
        if i in TABLE_LABELS:
            x = selected(raw, 1)
            meta.update(comparison=TABLE_LABELS[i][0], reference=TABLE_LABELS[i][1],
                        gender='Female', measure='OR', model='Adjusted')
        elif i == 298 and position == 2:
            x = {}
            meta.update(comparison='Upper third of butter consumption',
                        reference='Bottom third of butter consumption',
                        gender='Mixed', measure='OR', direction='higher_vs_lower',
                        model='Adjusted for age, sex and center')
        elif i == 540:
            x = selected(raw, 1)
            assert triple(x) == (4.8, 2.3, 9.9)
            meta['ci_basis'] = 'Reported 90% CI converted to 95% on the log scale'
        else:
            x = pick(a, raw, value, total)
        if i in CASES:
            meta['cases'] = CASES[i]
        if i in (33, 503):
            meta['stratum'] = {33: ('More developed regions', 'Less developed regions'),
                               503: ('Non-Hispanic whites', 'Hispanics')}[i][position]
        if i in (204, 205, 206, 207):
            meta.update(stratum='Group 1' if total == 1152 else 'Group 2',
                        cases=130 if total == 1152 else 289)
        if i == 376:
            meta['stratum'] = ('Current smokers', 'Former smokers', 'Never smokers')[position]
        if i in (263, 298) and position:
            meta.update(block=True, use='Overlapping alternative')
        if i == 23:
            meta['reference'] = 'Moderate or high 25-hydroxyvitamin D'
        if i == 97:
            meta['direction'] = 'higher_vs_lower'  # adequate versus inadequate
        if i == 125:
            meta['model'] = 'Crude'
        if i in (327, 328):
            meta['direction'] = 'lower_vs_higher' if i == 327 else 'higher_vs_lower'
        if i in (339, 340):
            meta['measure'] = 'OR'
        if i in (75, 82, 363):
            meta.update(continuous=True, comparison=f"Higher {a['Exposure']} (increment unspecified)",
                        reference='Lower intake', direction='per_unit_increase')
        if i == 506:
            meta.update(continuous=True, comparison='20 µg/dL lower serum retinol',
                        reference='Higher serum retinol')
        yield dict(meta, raw=x)
    for order in SEX_ORDERS.get(i, ()):
        x = selected(raw, order, 'claude-haiku-5-5' if i == 3 else 'gpt-6-luna')
        assert triple(x) and x['gender'] in ('Male', 'Female'), i
        total = count(x['total_n'])
        if i == 3 and order == 6:
            total = 111986
        if i == 403:  # Both reviewer rows repeat the combined sample.
            total = None
        yield dict(raw=x, values=triple(x), total=total, use='Sex-specific', no_both=True,
                   source=x['effect_size location'] or a['Source location'])
    if i in (125, 465):  # Also keep the adjusted model, without borrowing a CI.
        x = next(x for x in raw if x['effect_size'] and
                 float(x['effect_size']) == (3 if i == 125 else 1.7) and not x['ci_lower'])
        yield dict(raw=x, total=None if i == 125 else totals[0],
                   cases=None if i == 125 else count(x['cases']),
                   block=True, use='Adjusted result without interval')


def quality(a, assessments):
    # Conservative label within the same qualifying category. Never infer
    # responses to individual checklist items from the adjudicated grade.
    grade = a['JBI assessment']
    if grade == 'Both grades qualify':
        grade = 'Moderate'
    if grade not in ('Moderate', 'Good', 'Fair'):
        grade = None
    match = next((r for r in assessments if r['Grade'] == grade), None)
    data = {'Quality Score': grade, 'Quality %': None, 'JBI': {}}
    if match:
        data['Quality %'] = float(match['Score %'])
        data['JBI'] = {k: v for k, v in match.items() if re.fullmatch('q[0-9]+', k)}
        data['jbi_checklist'] = match['Checklist']
    return data


def study(a, publication, jbi, item, position):
    names, published = publication
    i = int(a['R3 index'])
    cid, pmid = a['Context ID'], a['PMID']
    rid = 'r3:' + hashlib.sha256(f'{cid}|{position}'.encode()).hexdigest()[:20]
    raw = item['raw']
    gender = item.get('gender', raw.get('gender')) or 'NA'
    comparison = item.get('comparison', raw.get('comparison_group'))
    reference = item.get('reference', raw.get('reference_group'))
    source_direction = item.get('direction', raw.get('comparison_direction'))
    continuous = item.get('continuous', source_direction == 'per_unit_increase')
    reverse = source_direction == 'lower_vs_higher'
    model = item.get('model', raw.get('adjusted_model'))
    exposure = item.get('exposure', a['Measurement type'])
    stratum = item.get('stratum', raw.get('stratum')) or None
    measure = canonical_ratio(item.get('measure', raw.get('effect_type')))
    reported = item.get('values')
    eligible = not item.get('block')
    if eligible:
        assert reported and measure and jbi['Quality Score'] in ('Good', 'Moderate'), i
    if reported:
        effect, low, high = reported
        assert 0 < low <= effect <= high and low < high, i
        if reverse:
            effect, low, high = 1/effect, 1/high, 1/low
            comparison, reference = reference, comparison
        se = math.log(high/low)/(2 * Z95)
    else:
        effect = low = high = se = None
    subtype = 'human_biomarker' if exposure == SPECIMEN else raw.get('exposure_subtype')
    if not subtype and reported:
        subtype = 'whole_food' if i in (298, 538) else 'dietary_component'
    total = item['total']
    cases = item.get('cases', count(raw.get('cases')))
    assert total is None or cases is None or 0 <= cases <= total, (i, cases, total)
    author = (names[0] + (' et al.' if len(names) > 1 else '')) if names else f'PMID {pmid}'
    label = f"{author} ({a['Year']}) [PMID: {pmid}]"
    scope = item.get('sex_specific_counts')
    row = {
        'Record ID': rid, 'Effect ID': rid, 'context_id': cid, 'PMID': pmid,
        'Study': label, 'Title': a['Title'], 'Reference': a['Title'],
        'Year': int(a['Year']), 'Authors': ', '.join(names), 'Journal': a['Journal'],
        'publication_date': published, 'decision_origin': 'Astra adjudication',
        'Link': a['PubMed URL'], 'DOI': a['DOI'] or None,
        'Direct Exposure': a['Exposure'], 'direct_exposure': a['Exposure'],
        'Displayed Exposure': a['Exposure'], 'outcome': a['Disease'],
        'Effect Type': measure, 'Effect Size': effect, 'Lower CI': low,
        'Upper CI': high, 'SE': se, 'P Value': None, 'effect_inverted': reverse,
        'Sample Size': total, 'Cases': cases, 'Gender': gender, **jbi,
        'Design': raw.get('design') or None, 'Timing': raw.get('timing') or None,
        'Continent': raw.get('continent') or None, 'Population': raw.get('population') or None,
        'Smoking Status': smoking(i, stratum),
        'comparison_type': ('Continuous' if continuous else 'Categorical') if reported else None,
        'comparison_group': comparison or None, 'reference_group': reference or None,
        'comparison_direction': ('per_unit_increase' if continuous else 'higher_vs_lower') if reported else None,
        'direction_imputed': bool(reported and not source_direction),
        'adjusted_model': model or None, 'stratum': stratum,
        'exposure_measurement_type': exposure, 'exposure_subtype': subtype or None,
        'measurement_method': exposure, 'policy_poolable': eligible, 'display_only': not eligible,
        'final_status': 'INCLUDE_META' if eligible else 'ELIGIBLE_NOT_POOLABLE',
        'Primary Estimate': position == 1, 'requires_key_review': False,
        'canonical_track': 'combined', 'combined_source': 'december_r3',
        'r3_index': i, 'r3_use': item['use'], 'r3_source': item.get('source', a['Source location']),
        'evidence_location': item.get('source', a['Source location']),
        'exclude_from_both': bool(item.get('no_both')),
    }
    if known := cohorts(pmid, gender):
        row['cohort_names'] = known
    if not eligible:
        row['display_only_reason'] = (item['use'] if item['use'] != 'Preferred'
                                      else a['Current explanation'])
    if reported:
        row.update({'Original Effect Type': measure, 'Original Effect Size': reported[0],
                    'Original Lower CI': reported[1], 'Original Upper CI': reported[2],
                    'reported_direction': source_direction,
                    'ci_basis': item.get('ci_basis', 'Reported 95% CI')})
        if i == 540:
            row.update({'Original Lower CI': 2.3, 'Original Upper CI': 9.9,
                        'original_ci_level': 90})
    if continuous and not item.get('route'):
        row.update(unit=raw.get('unit') or None, scale=raw.get('scale') or None)
    if not reported:
        row['r3_finding'] = a['Current finding']
        if raw.get('effect_size'):
            row['Original Effect Size'] = float(raw['effect_size'])
            row['Original Effect Type'] = measure
            row['r3_finding'] = f"{measure} {raw['effect_size']} without a matching interval"
    if item.get('route'):
        row['r3_both_analysis'] = item['route']
    if scope:
        row.update(sample_size_scope='sex_stratum', cases_scope='sex_stratum')
    if i in POPULATIONS:
        assert stratum
        row['independent_population_id'] = f'{pmid} {stratum}'
        row['Study'] = f'{label} — {stratum}'
    return row


def build():
    checks = json.loads((POLICY / 'validation.json').read_text())
    decisions = read(POLICY / AUDIT, checks['output_sha256'][AUDIT])
    corrected = read(POLICY / REVISED, checks['output_sha256'][REVISED])
    paired = read(PAIRED / 'R3_estimates.csv', checks['input_estimates_sha256'])
    original = read(ASTRA / AUDIT, checks['original_adjudication_sha256'])
    assessments = read(PAIRED / 'R3_JBI.csv',
                       '6839f1f7c40712eabfefb4a0a9f102332624fe877f391fefa7e9dd06d987720b')
    previous = {r['Context ID']: r for r in original}
    by_context = defaultdict(list)
    revisions = defaultdict(list)
    grades = defaultdict(list)
    for rows, index in ((paired, by_context), (corrected, revisions), (assessments, grades)):
        for r in rows:
            index[r['Context ID']].append(r)
    assert len(decisions) == len(previous) == 556 and len(revisions) == 76 and len(corrected) == 160
    publications = bibliography()
    contexts = {}
    for a in decisions:
        cid = a['Context ID']
        assert a['Astra decision'] == previous[cid]['Astra decision']
        assert cid == '|'.join(a[k] for k in ('PMID', 'Exposure', 'Disease')) and cid not in contexts
        status = 'hold'
        rows = []
        if a['Human review'] == 'No' and a['Current decision'] == 'Exclude':
            status = 'exclude'
        elif a['Human review'] == 'No' and a['Current decision'] == 'Eligible':
            raw = by_context[cid]
            items = (revised_inputs(a, raw, revisions[cid]) if cid in revisions
                     else original_inputs(a, raw))
            jbi = quality(a, grades[cid])
            rows = [study(a, publications[a['PMID']], jbi, x, j) for j, x in enumerate(items, 1)]
            assert rows, cid
            status = 'include' if any(r['policy_poolable'] for r in rows) else 'display_only'
        contexts[cid] = {
            'pmid': a['PMID'], 'exposure': a['Exposure'], 'disease': a['Disease'],
            'status': status, 'mode': 'replace', 'reason': a['Current explanation'],
            'source': 'December 2026 R3 Astra adjudication', 'r3_index': int(a['R3 index']),
            'finding': a['Current finding'], 'jbi': a['JBI assessment'],
            'source_location': a['Source location'], 'rows': rows,
        }
    assert len(contexts) == 556 and sum(c['status'] == 'exclude' for c in contexts.values()) == 122
    return {'version': 1, 'contexts': contexts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Check the release without writing.')
    args = parser.parse_args()
    result = build()
    text = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
    if re.search(r'file://|/Users/|/private/|/home/|OneDrive|api_key|supporting_text|excerpt', text, re.I):
        raise ValueError('Unexpected private source field or path')
    if args.check:
        if not DEST.is_file() or DEST.read_text(encoding='utf-8') != text:
            raise SystemExit('The December R3 release differs from the reviewed data.')
    else:
        DEST.parent.mkdir(exist_ok=True, parents=True)
        DEST.write_text(text, encoding='utf-8')
    contexts = result['contexts'].values()
    print(Counter(x['status'] for x in contexts))
    print(Counter(x['final_status'] for c in contexts for x in c['rows']))


if __name__ == '__main__':
    main()
