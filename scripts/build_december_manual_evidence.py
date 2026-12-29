"""Build the public, contrast-level decisions from the December adjudication.

The compact transcription below contains the reviewed measurements, not the
queue, model responses, article text or the replaced cache rows. It can be
rebuilt with just the two tracked PubMed bibliographies. Review IDs refer to
the 142 new items in the 28 December audit. The other nine are in r3.json.
A threshold-only JBI pass is represented conservatively as Moderate.
"""
import argparse
import json
import math
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'data/december_review/manual.json'
BIBLIOGRAPHIES = (
    'data/claude_gemini_screening/all_history_through_2026-08-29/r1_pass_candidates.json',
    'data/monthly_updates/nonmalignant_extension_2026-09-10/candidates.json',
)
AUDIT_SHA256 = '4561a4b794ad1baddfae1e307f634747a53bb3ffb86b90d0cec0517f09f93b19'

# The website also consults its record/PMID registry. Supply named populations
# absent from that registry and split multi-cohort papers by the actual model.
COHORTS = {
    '1419605': 'Leisure World Cohort Study',
    '23704839': 'Kaiser Permanente Northern California',
    '29532164': 'Swedish Mammography Cohort',
    '35886627': 'PROTOS',
    '40573139': 'UK Biobank',
    '41094466': 'FINRISK 2002',
    '42025963': 'UK Biobank',
    '42459800': 'TriNetX Global Collaborative Network',
}

# review IDs, PMID, exposure, outcome, JBI, design, continent, evidence location
CONTEXTS = """
0088 0089|1419605|Beta-carotene|Lung and bronchus cancer|Moderate|prospective cohort|North America|Table II
0092 0093|1419605|Vitamin C|Lung and bronchus cancer|Moderate|prospective cohort|North America|Table II
0467|2817164|Alcohol|Laryngeal cancer|Moderate|case-control|North America|Tables 1–2
0562|3144376|Vitamin C|Lung and bronchus cancer|Good|case-control|Europe|Table III
0571|3191498|Beta-carotene|Lung and bronchus cancer|Moderate|population-based case-control study||Abstract
0601 0602|3366489|Iron|Lung and bronchus cancer|Moderate|prospective cohort||Abstract
0603|3390380|Beta-carotene|Lung and bronchus cancer|Good|Prospective nested case-control study|Europe|Table V
0830|7150489|Alcohol|Laryngeal cancer|Moderate|case-control|Europe|Tables I, IV–VI
0880|9247006|Antioxidants|Lung and bronchus cancer|Moderate|prospective cohort study|Europe|Abstract
0881|9247007|Vitamin A|Lung and bronchus cancer|Moderate|prospective cohort study||Abstract
0007|10512125|Fermented foods|Lung and bronchus cancer|Moderate|case-control|Asia|Table 3
0017|11237398|Tomato|Lung and bronchus cancer|Moderate|case-control|Europe|Table 2
0018|11237398|Vitamin A|Lung and bronchus cancer|Moderate|case-control|Europe|Table 3
0030 0031|11336471|Dairy|Lung adenocarcinoma|Good|case-control|Asia|Tables 1A–B, 2A–B
0032 0033|11336471|Dairy|Lung and bronchus cancer|Moderate|case-control|Asia|Tables 1A–B, 2A–B
0035 0036|11336471|Eggs|Lung adenocarcinoma|Good|case-control|Asia|Tables 1A–B, 2A–B
0037 0038|11336471|Eggs|Lung and bronchus cancer|Moderate|case-control|Asia|Tables 1A–B, 2A–B
0039 0040|11336471|Soy|Lung adenocarcinoma|Moderate|case-control|Asia|Tables 1A–B, 2A–B
0041 0042|11336471|Soy|Lung and bronchus cancer|Moderate|case-control|Asia|Tables 1A–B, 2A–B
0045 0046|11679799|Tea|Lung and bronchus cancer|Moderate|Population-based case-control study|Asia|Abstract
0057|12189548|Alcohol|Laryngeal cancer|Good|case-control|Europe|Results, Table 2
0063 0064 0065 0066 0067 0068|12488481|Alcohol|Lung and bronchus cancer|Moderate|cohort study||Abstract
0069|12588088|Selenium|Lung and bronchus cancer|Moderate|Nested case-control study||Abstract
0105 0106 0107 0108 0109|15516476|Alcohol|Lung and bronchus cancer|Moderate|case-control|Europe|Tables 2–3
0159|17989343|Folic acid|Lung and bronchus cancer|Moderate|prospective cohort|North America|Table 2
0161|17989343|Vitamin C|Lung and bronchus cancer|Moderate|prospective cohort|North America|Table 2
0172|18327817|Tea|Lung and bronchus cancer|Moderate|case-control|North America|Table 4
0175|18343880|Boron|Lung and bronchus cancer|Moderate|case-control|North America|Abstract
0210|19208726|Beta-carotene|Lung and bronchus cancer|Good|cohort|North America|Tables 2–3
0212|19208726|Lutein|Small cell lung cancer|Good|cohort|North America|Table 2
0213|19208726|Lycopene|Lung and bronchus cancer|Good|cohort|North America|Tables 2–3
0214|19208726|Lycopene|Small cell lung cancer|Good|cohort|North America|Table 2
0215|19208726|Vitamin A|Lung and bronchus cancer|Good|cohort|North America|Tables 2–3
0216|19208726|Vitamin A|Small cell lung cancer|Good|cohort|North America|Table 2
0218 0219 0220|19240237|Soy|Lung and bronchus cancer|Good|prospective cohort study|Asia|Table 3
0244 0245|20071645|Soy|Lung and bronchus cancer|Moderate|population-based prospective cohort study|Asia|Abstract
0247|20494999|Alcohol|Laryngeal cancer|Moderate|case-control|Global/Multi-continental|Table 1
0255|20696660|Calcium|Lung and bronchus cancer|Good|prospective cohort|North America|Table 2
0268|21706174|Chondroitin|Lung and bronchus cancer|Good|prospective cohort|North America|Tables 2–3
0271 0272|21706174|Glucosamine|Lung and bronchus cancer|Good|cohort|North America|Tables 2–4
0329|23093548|Calcium|Lung and bronchus cancer|Good|prospective cohort|Asia|Tables 3–4
0339|23383301|Choline|Lung and bronchus cancer|Good|case-control|North America|Table 4
0342|23503722|Vitamin D|Lung and bronchus cancer|Good|prospective population-based cohort||Abstract
0346|23654095|Tea|Lung and bronchus cancer|Moderate|case-control|Asia|Publication language
0347 0348 0349 0350 0351|23704839|Alcohol|Lung adenocarcinoma|Moderate|cohort|North America|Tables 3–4
0356|23966428|Vitamin D|Lung and bronchus cancer|Good|prospective cohort|North America|Table 2
0362 0363|24622914|Vitamin D|Lung and bronchus cancer|Moderate|Case-cohort study||Tables 2, 4
0369 0370 0371 0372 0373 0374|24629046|Alcohol|Laryngeal cancer|Good|Prospective cohort; case-cohort analysis|Europe|Table 2
0375|24762559|Selenium|Lung and bronchus cancer|Moderate|Prospective nested case-control study|North America|Table 2
0376|24916784|Vitamin E|Lung and bronchus cancer|Good|prospective cohort|Asia|Tables 1–3
0380|24949795|Vitamin D|Lung and bronchus cancer|Good|prospective cohort|Oceania|Tables 1–2
0388|25416035|Dairy|Lung and bronchus cancer|Good|case-control|Asia|Table 3
0416 0417|25989276|Vitamin E|Laryngeal cancer|Moderate|case-control (pooled individual-level data)|Mixed: Europe, North America, and Asia|Tables 3, 5
0448 0449 0450 0451|27275735|Alcohol|Lung and bronchus cancer|Good|case-control|Asia|Table 4
0479 0480|28382514|Processed meat intake|Laryngeal cancer|Good|prospective cohort (case-cohort analysis)|Europe|Table 2
0481 0482|28382514|Red meat|Laryngeal cancer|Good|prospective cohort (case-cohort analysis)|Europe|Table 2
NM-1|29532164|Processed meat intake|Chronic obstructive pulmonary disease (COPD)|Moderate|prospective cohort|Europe|Table 2
NM-2|29532164|Red meat|Chronic obstructive pulmonary disease (COPD)|Moderate|prospective cohort|Europe|Table 2
0530 0534 0535|30445228|Alcohol|Lung and bronchus cancer|Good|pooled analysis of 21 case-control studies and one cohort study|North America, Europe, and Asia|Table 2
0539 0540 0541 0542 0543 0544 0545 0546|30838435|Folic acid|Lung and bronchus cancer|Good|prospective cohort|North America|Tables 4–5
0550 0551 0552 0553|31152367|Tea|Lung and bronchus cancer|Good|prospective cohort|Asia|Table 2
0570|31822987|Tea|Lung and bronchus cancer|Good|prospective cohort|Asia|Abstract
0627|35682333|Alcohol|Lung and bronchus cancer|Moderate|case-control|Africa|Tables 2–4
0632|35830197|Vitamin C|Lung and bronchus cancer|Moderate|prospective cohort|Europe|Results, Figure 4 and Table S2
0643 0644|35886627|Alcohol|Lung and bronchus cancer|Moderate|case-control|Europe|Table 4
0664 0665|36335543|Prebiotics|Laryngeal cancer|Moderate|case-control|Europe|Table 2
0670|36424907|Sugar-sweetened beverage intake|Lung and bronchus cancer|Good|prospective cohort|North America|Results, Figure 3
0722 0723|37739689|Dairy|Lung and bronchus cancer|Moderate|prospective cohort|North America|Tables 2–3
0756|39061868|Red meat|Lung and bronchus cancer|Good|cohort|North America|Figure 1 and Table 2
additional-human-39696563-alcohol-tracheal-cancer-1|39696563|Alcohol|Tracheal cancer|NA|Ecological study||Methods and Results
0763 0764 0765|39711146|Tea|Laryngeal cancer|Good|pooled case-control analysis|Europe, North America, Latin America|Table 3
NM-4|40125262|Alcohol|Chronic obstructive pulmonary disease (COPD)|Moderate|||Tables 1–2
Supplement-40573139|40573139|Plant-based diet|Chronic obstructive pulmonary disease (COPD)|Good|prospective cohort study|Europe|Table 2
Supplement-41094466|41094466|Phosphatidylcholine|Chronic obstructive pulmonary disease (COPD)|Good|prospective population-based cohort|Europe|Table 2B
0781 0782 0783 0784 0785 0786 0787 0788|41098845|Alcohol|Lung and bronchus cancer|Good|Prospective cohort study|Europe|Results, Figure 3
0792|41761190|Plant protein intake|Lung and bronchus cancer|Good|prospective cohort|Europe|Tables 1–2
Supplement-42025963|42025963|Vitamin K2|Chronic obstructive pulmonary disease (COPD)|Good|prospective cohort|Europe|Figure 3 and Table 2
0813 0814|42459800|Vitamin D|Laryngeal cancer|Good|Retrospective cohort study||Tables 2, 4
"""

M, F, BOTH = 'Male', 'Female', 'Mixed'
BIO, SUP, TOTAL = 'human_biomarker', 'supplement', 'total_intake'
ALT = 'Alternative exposure or model in the same participants.'
MID = 'Intermediate dose. Use the extreme categories for pooling.'
SUB = 'Restricted subgroup. Keep separate from the population estimate.'
CONT = 'Continuous contrast. A categorical comparison is available.'
Z95 = NormalDist().inv_cdf(.975)


def estimate(comparison, effect, low=None, high=None, sex=BOTH, *,
             n=None, cases=None, method=None, stratum='Overall', smoking='NA',
             race='NA', secondary=None, invert=False, ci90=False, population=None,
             model='Adjusted', human=False, kind=None):
    """Store a reported comparison, preserving original limits if reoriented."""
    eligible = not secondary
    if eligible:
        assert kind not in ('SHR', 'Beta') and 0 < low <= effect <= high
    row = {
        'Gender': sex, 'stratum': stratum, 'Smoking Status': smoking,
        'Ethnicity': race, 'Sample Size': n, 'Cases': cases,
        'comparison_type': comparison, 'adjusted_model': model,
        'Original Effect Size': effect, 'Original Lower CI': low, 'Original Upper CI': high,
        'effect_inverted': invert, 'P Value': None,
        'decision_origin': 'Human review' if human else 'Astra adjudication',
        'policy_poolable': eligible, 'manual_poolable': eligible,
        'pool_in_parent_meta_analysis': eligible, 'Primary Estimate': eligible,
        'display_only': not eligible,
        'final_status': 'INCLUDE_META' if eligible else 'ELIGIBLE_NOT_POOLABLE',
    }
    if kind:
        row['Effect Type'] = kind
    if method:
        row['exposure_subtype'] = method
    if sex in (M, F):
        if n:
            row['sample_size_scope'] = 'sex'
        if cases:
            row['cases_scope'] = 'sex'
    if population:
        row['independent_population_id'] = population
        row['sample_size_scope'] = 'independent_population'
    if secondary:
        row['display_only_reason'] = secondary
    if ci90:
        se = math.log(high / low) / (2 * NormalDist().inv_cdf(.95))
        low, high = effect * math.exp(-Z95 * se), effect * math.exp(Z95 * se)
        row.update(original_ci_level=90, ci_method='Approximate 95% CI from log width of reported 90% CI')
    if invert:
        effect, low, high = 1 / effect, 1 / high, 1 / low
    if ' vs ' in comparison:
        group, reference = comparison.split(' vs ', 1)
        row.update(comparison_group=group, reference_group=reference)
    if eligible:
        continuous = comparison.startswith('Per ')
        row['comparison_direction'] = 'per_unit_increase' if continuous else 'higher_vs_lower'
        row['reported_direction'] = (('per_unit_decrease' if continuous else 'lower_vs_higher')
                                     if invert else row['comparison_direction'])
        row['ci_basis'] = row.get('ci_method', 'Reported 95% CI')
    row.update({'Effect Size': effect, 'Lower CI': low, 'Upper CI': high,
                'SE': math.log(high / low) / (2 * Z95) if low and kind != 'Beta' else None})
    return row


def sexes(contrast, overall, men, women, *, n=None, cases=None, **kwargs):
    rows = [estimate(contrast, *overall, n=n, cases=cases, **kwargs)] if overall else []
    return rows + [estimate(contrast, *values, sex, **kwargs) for sex, values in ((M, men), (F, women))]


def build():
    records = {}
    for entry in CONTEXTS.strip().splitlines():
        ids, pmid, exposure, disease, grade, design, continent, source = entry.split('|')
        records[ids.split()[0]] = (ids, pmid, exposure, disease, grade, design, continent, source)
    pmids = {r[1] for r in records.values()}
    references = {}
    for path in BIBLIOGRAPHIES:
        for article in json.loads((ROOT / path).read_text())['articles']:
            if article['pmid'] in pmids:
                references[article['pmid']] = article

    contexts = {}
    reviewed = set()

    def put(key, effect_type, *rows, reason='', outcome=None, exposure_name=None):
        ids, pmid, exposure, disease, grade, design, continent, source = records[key]
        disease, exposure = outcome or disease, exposure_name or exposure
        context = '|'.join((pmid, exposure, disease))
        assert context not in contexts
        review_ids = [('metaBreath-' + i if not i.startswith(('Supplement-', 'NM-')) else i)
                      for i in ids.split()]
        reviewed.update(review_ids)
        ref = references[pmid]
        year = int(ref['published_date'][:4])
        author = ref['authors'][0] + (' et al.' if len(ref['authors']) > 1 else '')
        for j, row in enumerate(rows, 1):
            rid = f'december:{pmid}:{key}:{j}:{exposure}:{disease}'
            subtype = row.setdefault('exposure_subtype', 'beverage' if exposure in ('Tea', 'Alcohol', 'Green tea') else 'dietary_intake')
            measurement = 'human_biospecimen' if subtype == BIO else 'dietary_intake'
            kind = row.setdefault('Effect Type', effect_type)
            cohort = COHORTS.get(pmid)
            if pmid in ('12488481', '35830197'):
                cohort = row['independent_population_id']
            if cohort:
                row['cohort_names'] = [cohort]
            label = f'{author} ({year}) [PMID: {pmid}]'
            if row.get('independent_population_id'):
                label += ' — ' + (row['stratum'] if row['stratum'] != 'Overall' else cohort)
            row.update({
                'Record ID': rid, 'Effect ID': rid, 'context_id': context, 'PMID': pmid,
                'Reference': ref['title'], 'DOI': ref.get('doi') or None, 'outcome': disease,
                'Title': ref['title'], 'Authors': ', '.join(ref['authors']),
                'Journal': ref['journal'], 'Year': year, 'PMCID': ref['pmcid'] or '',
                'Study': label,
                'publication_date': ref['published_date'],
                'Link': f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/',
                'Direct Exposure': exposure, 'direct_exposure': exposure,
                'Displayed Exposure': exposure, 'exposure_measurement_type': measurement,
                'Original Effect Type': kind, 'Quality Score': grade, 'Design': design,
                'Continent': continent or None, 'evidence_location': source,
                'measurement_method': measurement, 'requires_key_review': False,
                'canonical_track': 'combined', 'combined_source': 'december_manual',
                'r3_source': source, 'r3_use': row.get('display_only_reason', 'Reviewed estimate'),
            })
        status = 'include' if any(r['policy_poolable'] for r in rows) else 'display_only' if rows else 'exclude'
        if status != 'include':
            assert reason, context
        contexts[context] = dict(pmid=pmid, exposure=exposure, disease=disease,
                                 source='December 2026 human review' if key == '0601' else 'December 2026 Astra adjudication',
                                 status=status, reason=reason or 'Reviewed estimate and eligible strata.',
                                 review_ids=review_ids, evidence_location=source, rows=list(rows))

    def exclude(key, reason):
        put(key, None, reason=reason)

    e = estimate
    adjusted = 'Age and smoking'
    put('0088', 'RR',
        e('T3 ≥9,800 vs T1 <4,800 µg/day', .59, .32, 1.07, F, model=adjusted),
        e('T3 ≥9,200 vs T1 <4,000 µg/day', 1.07, .66, 1.74, M, model=adjusted),
        reason='Dietary beta-carotene tertiles use sex-specific cutoffs.')
    put('0092', 'RR',
        e('T3 ≥225 vs T1 <155 mg/day', .56, .31, 1.02, F, model=adjusted),
        e('T3 ≥210 vs T1 <145 mg/day', 1.11, .68, 1.81, M, model=adjusted),
        reason='Dietary vitamin C tertiles use sex-specific cutoffs.')
    exclude('0467', 'The dark liquor estimate is restricted to supraglottic cases.')
    put('0562', 'OR', e('>50 vs ≤50 mg/day', .23, .10, .60, n=147, cases=49, model='Birdkeeping and smoking'))
    exclude('0571', 'Adenocarcinoma only. No verified overall interval or matched Wald test.')
    put('0601', 'RR',
        e('Recent iron supplement use vs no use', .60, .37, .97, F, method=SUP, model=adjusted, human=True),
        e('Plasma total iron-binding capacity Q4 vs Q1', .41, .23, .73, F, method=BIO,
          secondary='Indirect biomarker. Exclude from iron intake and direct iron concentration analyses.'),
        reason='The reviewer classified recent iron use in women as supplementation. TIBC is a separate biomarker.')
    put('0603', 'RR',
        e('Serum beta-carotene Q5 vs all categories', .82, sex=M, n=149, method=BIO,
          model='Matched', secondary='No CI or matched two-sided Wald p-value.'),
        reason='Nonstandard reference and missing uncertainty.')
    put('0830', 'RR', e('Heavy vs non/light lifetime drinking', 5.6, 3, 10.5, M, n=211, cases=59, model='Unadjusted'))
    exclude('0880', 'Only flavonoid intake was measured. No aggregate antioxidant contrast.')
    exclude('0881', 'The estimate is for carotenoids in current smokers, not total vitamin A.')
    exclude('0007', 'Pickling does not establish fermentation. The verified miso soup comparison is recorded under Miso.')
    put('0017', 'OR', e('≥45 vs <16 g/day of tomatoes', .74, .57, .96, n=2468, cases=982,
                       model='Age, sex and smoking'))
    put('0018', 'OR', e('≥1,536 vs <430 µg/day of preformed retinol', 2.89, 1.38, 6.03, n=2468, cases=982,
                       model='Age, sex, smoking, social class and other dietary factors'))

    # Shared controls across histologies. Never use the composite as all lung cancer.
    restricted = 'Restricted to squamous and small cell carcinoma. No overall lung cancer estimate.'
    for a, b, food, ad_m, ad_f, other_m, other_f in [
        ('0030', '0032', 'Milk', (.82, .52, 1.30), (.67, .40, 1.11), (.66, .41, 1.05), (.87, .31, 2.46)),
        ('0035', '0037', 'Egg', (1.10, .73, 1.64), (1.05, .62, 1.78), (1.62, 1.04, 2.54), (1.06, .40, 2.76)),
        ('0039', '0041', 'Tofu', (1.24, .83, 1.85), (.52, .30, .91), (1.23, .84, 1.81), (3, .72, 12.6)),
    ]:
        comparison = f'{food} frequency Q4 vs Q1'
        put(a, 'OR', e(comparison, *ad_m, M, n=3331, cases=367), e(comparison, *ad_f, F, n=1429, cases=240))
        group = 'Squamous and small cell carcinoma'
        put(b, 'OR', e(comparison, *other_m, M, n=3345, cases=381, stratum=group, secondary=restricted),
            e(comparison, *other_f, F, n=1246, cases=57, stratum=group, secondary=restricted), reason=restricted)

    exclude('0045', 'The records describe the same smoking strata already listed under Green tea.')
    put('0045', 'OR',
        e('Green tea consumption vs nonconsumption', .65, .45, .93, F,
          stratum='Nonsmoking women', smoking='Nonsmokers', population='11679799 nonsmokers'),
        e('Green tea consumption vs nonconsumption', .94, .40, 2.22, F,
          stratum='Women who smoked', smoking='Smokers', population='11679799 smokers'),
        exposure_name='Green tea', reason='Disjoint smoking strata in women. Lifetime smoking status is unspecified.')
    put('0057', 'OR', e('≥8 vs <8 drinks/day', 2.46, .98, 6.2, stratum='Nonsmokers', smoking='Nonsmokers',
                       model='Education and matching factors'))
    framingham = []
    for name, high, low, middle in [
        ('Framingham Heart Study', (1.1, .50, 2.30), (1, .50, 2.10), (1, .50, 2.30)),
        ('Framingham Offspring Heart Study', (2, .70, 5.70), (1.4, .50, 3.60), (1.1, .30, 3.60)),
    ]:
        framingham.extend([
            e('>24 vs 0 g/day', *high, stratum=name, population=name),
            e('0.1–12 vs 0 g/day', *low, stratum=name, population=name, secondary=MID),
            e('12.1–24 vs 0 g/day', *middle, stratum=name, population=name, secondary=MID),
        ])
    put('0063', 'RR', *framingham, reason='Use the highest dose once in each independent Framingham cohort.')
    put('0069', 'OR', e('Toenail selenium 75th percentile vs lowest', .20, .09, .44, M, method=BIO,
                       stratum='Earliest randomization date', smoking='Current', n=500, cases=250),
        reason='Date-specific prediction from a selenium by randomization date interaction among male smokers.')
    put('0105', 'OR',
        e('Red wine vs wine nondrinkers', .43, .19, .96),
        e('Per additional daily glass of red wine', .87, .77, .99, n=276, secondary=CONT),
        e('White wine vs wine nondrinkers', 1.47, .49, 4.38, secondary=ALT),
        e('Per additional daily glass of white wine', 1.20, 1.01, 1.42, secondary=CONT),
        e('Beer use vs nonuse', 1.1, .59, 2.08, secondary=ALT),
        e('Spirits use vs nonuse', 1.64, .79, 3.40, secondary=ALT),
        reason='Beverage-specific case-control comparisons share participants. Use one binary contrast.')
    put('0159', 'HR', e('≥400 µg/day supplemental folate over 10 years vs none', .99, .79, 1.23, method=SUP))
    put('0161', 'HR', e('>322 mg/day supplemental vitamin C over 10 years vs none', .97, .76, 1.23, method=SUP))
    put('0172', 'OR', e('>1 vs 0 cups/day', .42, .24, .73),
        e('Per additional cup/day', .83, .69, 1, secondary=CONT))
    put('0175', 'OR', e('Dietary boron Q4 vs Q1', 1.95, 1.42, 2.68, F, invert=True, n=1601, cases=763),
        reason='Invert the reported Q1 vs Q4 comparison in all women. Exclude the joint hormone therapy contrast.')
    put('0210', 'HR', *sexes('≥4 years of individual beta-carotene supplement use vs none',
                           (1.18, .78, 1.78), (1.06, .60, 1.87), (1.34, .74, 2.42), method=SUP))
    put('0212', 'HR', e('Individual lutein supplement use over 10 years vs none', 1.51, .36, 6.24, method=SUP))
    put('0213', 'HR', *sexes('Individual lycopene supplement use vs none',
                           (.98, .25, 3.96), (.71, .10, 5.04), (1.74, .24, 12.41), method=SUP))
    put('0214', 'HR', e('Lycopene-containing multivitamin only vs none', .97, .55, 1.71, method=SUP))
    vitamin_a = '>1,500 µg RAE/day of supplemental vitamin A vs none'
    put('0215', 'HR', *sexes(vitamin_a, (1.10, .83, 1.47), (1.02, .69, 1.51), (1.23, .80, 1.91), method=SUP))
    put('0216', 'HR', e(vitamin_a, .77, .31, 1.87, method=SUP))
    soy = 'Tofu products and soybean drink Q4 vs Q1'
    put('0218', 'HR',
        e(soy, .75, .53, 1.05, F, n=34028),
        e(soy, .71, .47, 1.07, F, stratum='Never smokers', smoking='Never'),
        e('Isoflavonoids Q4 vs Q1', .74, .53, 1.04, F, secondary='Component exposure only.'),
        e('Isoflavonoids Q4 vs Q1', .59, .38, .91, F, stratum='Never smokers', smoking='Never',
          secondary='Component exposure only.'))
    exclude('0244', 'The isoflavone estimates for never smokers are under Genistein. No direct soy food contrast.')
    put('0247', 'OR', e('≥200 vs zero drink-years', 1.80, 1.1, 3.1, stratum='Never drinkers and ≤10 drinks/day'))
    ca = '>952 vs ≤535 mg/day of dietary calcium'
    total_ca = '>1,362 vs ≤608 mg/day of total calcium'
    put('0255', 'RR',
        e(ca, .92, .84, 1.01, n=482875, cases=7052),
        e(ca, .82, .69, .97, F, n=194618, cases=3621),
        e(total_ca, .97, .88, 1.07, method=TOTAL, secondary=ALT),
        e(total_ca, .86, .74, 1, stratum='Current smokers', smoking='Current', method=TOTAL))
    high = '≥4 days/week for ≥3 of 10 years vs none'
    any_use = 'Any use vs none'
    put('0268', 'HR', e(high, .96, .67, 1.37, method=SUP),
        *sexes(any_use, None, (.91, .64, 1.30), (.68, .49, .96), method=SUP))
    put('0271', 'HR', e(high, .77, .56, 1.07, method=SUP),
        *sexes(any_use, None, (.99, .74, 1.32), (.64, .47, .87), method=SUP))
    put('0271', 'HR', e(high, .49, .27, .90, method=SUP), outcome='Lung adenocarcinoma',
        reason='The high-use HR of 0.49 applies exclusively to adenocarcinoma.')
    put('0329', 'HR', e('>578 vs <321 mg/day of dietary calcium', .66, .48, .91, F,
                       n=71267, cases=428, smoking='Nonsmokers'),
        e('Calcium-containing supplement use vs nonuse', .89, .72, 1.10, F,
          smoking='Nonsmokers', method=SUP, secondary=ALT))
    choline = 'Dietary choline Q4 vs Q1'
    put('0339', 'OR', e(choline, .92, .78, 1.07, n=5744, cases=2821, model='Complete model'),
        e(choline, .86, .67, 1.11, stratum='Current smokers', smoking='Current', model='Complete model'),
        e(choline, 1.13, .88, 1.44, stratum='Former smokers', smoking='Past', model='Complete model'),
        e(choline, .68, .47, .98, stratum='Never smokers', smoking='Never', model='Complete model'))
    put('0342', 'HR', e('Per doubling of plasma 25(OH)D', 1.19, 1.09, 1.31, invert=True, n=9791, method=BIO),
        reason='Reciprocal of the HR per halving of plasma 25(OH)D.')
    exclude('0346', 'Non-English full text.')
    put('0347', 'HR', *sexes('≥3 drinks/day vs nondrinkers', (1.5, 1.2, 1.9), (1, .70, 1.5), (2.1, 1.4, 3.1)),
        e('1–2 drinks/day vs nondrinkers', 1, .8, 1.3, secondary=MID),
        e('<1 drink/day vs nondrinkers', 1, .8, 1.2, secondary=MID))
    put('0356', 'HR', e('≥800 vs <100 IU/day of total vitamin D', .37, .18, .77, F, method=TOTAL,
                       smoking='Never', stratum='Postmenopausal never smokers', cases=278))
    cut = '≥400 vs <400 IU/day of total vitamin D'
    put('0362', 'HR', e('≥800 vs <200 IU/day of total vitamin D', .67, .32, 1.39, method=TOTAL),
        e(cut, .56, .32, .99, method=TOTAL, stratum='CARET intervention period', secondary=SUB),
        e(cut, .46, .23, .91, method=TOTAL, stratum='Vitamin A ≥1,500 µg RAE/day', secondary=SUB))
    slope = 'Per 10 g/day of ethanol'
    put('0369', 'RR', e('≥30 g/day of ethanol vs abstainers', 1.54, .91, 2.60),
        *sexes(slope, None, (1.10, 1.03, 1.19), (.85, .46, 1.59)),
        e(slope, 1.10, 1.02, 1.18, secondary=CONT),
        e('>0 to <5 g/day vs abstainers', 1.03, .60, 1.77, secondary=MID),
        e('5 to <15 g/day vs abstainers', .94, .56, 1.58, secondary=MID),
        e('15 to <30 g/day vs abstainers', 1.10, .66, 1.83, secondary=MID))
    sepp = 'Plasma SEPP1 T3 vs T1'
    put('0375', 'OR',
        e(sepp, 2.42, 1.48, 2.95, invert=True, method=BIO, race='Black', stratum='Black participants',
          model='Smoking-adjusted', population='24762559 Black'),
        e(sepp, 1.13, .60, 2.12, invert=True, method=BIO, race='White', stratum='White participants',
          model='Smoking-adjusted', population='24762559 White'),
        reason='Separate race-specific biomarker estimates. No all-participant contrast was reported.')
    put('0376', 'HR',
        e('Dietary total tocopherol T3 vs T1', .78, .58, 1.07, F, n=65066, cases=481, smoking='Never'),
        e('≥14.87 vs <11.01 mg/day dietary total tocopherol', .53, .29, .97, F,
          n=19822, smoking='Never', stratum='Passive smoking from husband and workplace', secondary=SUB),
        e('Vitamin E supplement use vs nonuse', 1.33, 1.01, 1.73, F,
          n=65066, cases=481, smoking='Never', method=SUP, secondary=ALT))
    competing = 'Competing-risk subhazard ratio. Exclude from ordinary hazard ratio pooling.'
    put('0380', 'SHR', e('Plasma 25(OH)D <50 vs 50–75 nmol/L', 1.38, .81, 2.34, M,
                        method=BIO, n=3813, secondary=competing), reason=competing)
    put('0388', 'OR',
        e('Milk T3 vs T1', 2.64, 1.54, 4.51),
        e('Butter T3 vs T1', 2.94, 1.79, 4.82, secondary=ALT),
        e('White cheese T3 vs T1', 6.52, 3.49, 12.18, secondary=ALT),
        e('Yogurt T3 vs T1', 2.98, 1.77, 5.0, secondary=ALT),
        reason='Use table order among equally adjusted dairy products. Retain white cheese separately.')
    put('0416', 'OR', *sexes('Dietary vitamin E Q5 vs Q1', (.67, .54, .83), (.71, .50, .99), (.54, .27, 1.10)))
    put('0448', 'OR', e('≥50 vs 0 g/day of ethanol in the 1990s', 1.07, .93, 1.23),
        e('1–49 vs 0 g/day of ethanol in the 1990s', .90, .77, 1.03, secondary=MID),
        e('Often vs never drinking', .98, .86, 1.11, secondary=ALT),
        e('Occasional vs never drinking', 1.04, .90, 1.20, secondary=MID))
    put('0479', 'HR', e('Processed meat Q4 vs Q1', 1.39, .92, 2.11),
        e('Per 5 g/1,000 kcal of processed meat', 1.07, .96, 1.19, secondary=CONT))
    put('0481', 'HR', e('Red meat Q4 vs Q1', 1.16, .75, 1.79),
        e('Per 20 g/1,000 kcal of red meat', .99, .87, 1.14, secondary=CONT))
    put('NM-1', 'HR', e('≥50 vs <25 g/day of long-term processed red meat', 1.36, 1.03, 1.79, F,
                       n=34053, cases=1488))
    put('NM-2', 'HR', e('≥50 vs <25 g/day of long-term unprocessed red meat', .87, .74, 1.02, F,
                       n=34053, cases=1488))
    put('0530', 'OR', e('≥45 g/day of total ethanol vs nondrinkers', .94, .77, 1.15),
        e('20–29.9 g/day of total ethanol vs nondrinkers', .98, .85, 1.12, secondary=MID),
        e('30–44.9 g/day of total ethanol vs nondrinkers', .92, .82, 1.04, secondary=MID))
    food = 'Food folic acid Q4 vs Q1'
    put('0539', 'HR',
        *sexes(food, (1.09, .91, 1.30), (1.01, .79, 1.29), (1.17, .91, 1.51), n=68236, cases=1064),
        e(food, 1.19, .80, 1.79, smoking='Past', stratum='Former smokers'),
        e(food, 1.02, .83, 1.25, smoking='Current', stratum='Current smokers'),
        *sexes(food, None, (.65, .4, 1.06), (1.05, .69, 1.60), race='White', stratum='White participants', secondary=SUB),
        *sexes(food, None, (1.14, .85, 1.52), (1.30, .94, 1.81), race='Black', stratum='Black participants', secondary=SUB),
        e('Folic acid supplement use vs nonuse', 1.06, .93, 1.21, method=SUP, secondary=ALT))
    put('0550', 'HR',
        e('>4 g/day of tea leaves vs less than weekly', 1.31, 1.17, 1.46, n=455981, cases=4046,
          model='Fully adjusted including smoking and alcohol'),
        e('2.1–4 g/day of tea leaves vs less than weekly', 1.10, .99, 1.22, secondary=MID),
        e('≤2 g/day of tea leaves vs less than weekly', 1.03, .92, 1.14, secondary=MID),
        e('>4 g/day of tea leaves vs less than weekly', 1.08, .84, 1.40,
          stratum='Nonsmokers without excessive alcohol use', secondary=SUB),
        e('Weekly tea vs less than weekly', .95, .83, 1.08, secondary=MID))
    black_tea = '≥2 cups/day of black tea vs less than weekly'
    put('0570', 'HR', e(black_tea, .73, .53, .99), e(black_tea, .67, .47, .95, M))
    put('0627', 'OR', e('Ever vs never drinking', 2.85, 1.23, 6.60, model='Tobacco and occupation'),
        e('Ever vs never drinking', 2.79, 1.21, 6.41, model='Tobacco', secondary=ALT),
        reason='First of four equally adjusted occupational models.')
    per_sd = 'Per SD higher daily dietary vitamin C'
    put('0632', 'HR', e(per_sd, .91, .86, .96, n=327790, cases=2420, population='EPIC'),
        reason='Keep EPIC and NLCS distinct. Only EPIC has a verified all-lung contrast.')
    put('0632', 'HR', e(per_sd, .88, .80, .98, population='NLCS'), outcome='Lung squamous cell carcinoma',
        reason='NLCS replication estimate restricted to squamous cell carcinoma.')
    put('0643', 'OR', *sexes('>2 glasses/day vs normal alcohol use', None,
                            (1.22, .93, 1.62), (2.44, 1.01, 5.94), ci90=True),
        reason='Approximate 95% intervals derived from the log width of the reported 90% intervals.')
    put('0664', 'OR', e('Dietary kestose Q4 vs Q1', .70, .50, .99, n=2294, cases=689),
        e('Dietary kestose Q2 vs Q1', .74, .54, 1, secondary=MID))
    exclude('0670', 'The estimates for diet drinks alone or jointly with regular drinks do not isolate sugar-sweetened drinks.')
    dairy = 'Fermented dairy Q4 vs Q1'
    put('0722', 'HR',
        e('Total dairy Q4 vs Q1', 1.03, .89, 1.18, n=101709, cases=1583),
        e(dairy, .85, .72, .99, n=101709, cases=1583, secondary=ALT),
        *sexes(dairy, None, (.88, .70, 1.10), (.82, .65, 1.02), stratum='Fermented dairy only'),
        e(dairy, .89, .54, 1.48, smoking='Never', stratum='Never smokers'),
        e(dairy, .82, .63, 1.07, smoking='Current', stratum='Current smokers'),
        e(dairy, .82, .67, 1.01, smoking='Past', stratum='Former smokers'),
        e(dairy, .81, .68, .96, stratum='Former or current smokers with ≥20 pack-years', cases=1323, secondary=SUB),
        e(dairy, 1.16, .70, 1.94, stratum='Former or current smokers with <20 pack-years', secondary=SUB),
        e('Whole milk vs <0.5% fat milk preference', 1.24, 1.03, 1.49, secondary=ALT))
    put('0756', 'HR', e('Red meat Q4 vs Q1', 1.43, 1.20, 1.71, n=95647, cases=1599),
        e('Red meat Q4 vs Q1', 1.24, .90, 1.72, stratum='Highest food antioxidant index', secondary=SUB))
    ecological = 'Country-level linear coefficient. No individual risk ratio.'
    put('additional-human-39696563-alcohol-tracheal-cancer-1', 'Beta',
        e('Country-level alcohol prevalence', .212, .140, .283, model='Univariate', kind='Beta',
          secondary=ecological), reason=ecological)
    put('0763', 'OR', e('>1 cup/day vs no tea', 1.38, 1.09, 1.74),
        e('Any tea vs none', .98, .87, 1.11, secondary=ALT),
        e('>0 to ≤1 cup/day vs no tea', .89, .78, 1.02, secondary=MID))
    exclude('NM-4', 'Prevalent COPD status by age at drinking onset. No incident COPD estimate.')
    put('Supplement-40573139', 'HR',
        e('Overall plant-based diet index Q5 vs Q1', .86, .75, .98, n=206463, cases=2450, model='Model 3'),
        e('Healthful plant-based diet index Q5 vs Q1', .82, .72, .94, secondary=ALT),
        e('Unhealthful plant-based diet index Q5 vs Q1', 1.34, 1.16, 1.54, secondary=ALT))
    pc = 'Per SD higher log circulating PC (14:0/22:6)'
    put('Supplement-41094466', 'HR', *sexes(pc, (.85, .73, .98), (.83, .70, .98), (.89, .67, 1.17),
                                            method=BIO, model='Model 2'),
        reason='Use plasma phosphatidylcholine species estimates. Species-specific analytic N is unavailable.')
    light = '3.5–10 vs <3.5 g/day'
    moderate = '>10–20 vs <3.5 g/day'
    put('0781', 'HR', e('>20 vs <3.5 g/day', 1.19, .74, 1.90, F, stratum='Drinkers'),
        e(light, .94, .80, 1.08, F, stratum='Drinkers', secondary=MID),
        e(moderate, .98, .80, 1.20, F, stratum='Drinkers', secondary=MID),
        e(light, .70, .53, .91, F, stratum='Wine drinkers', secondary=SUB),
        e(light, 1.08, .92, 1.28, F, stratum='Other drinkers', secondary=SUB),
        e(moderate, .79, .39, 1.18, F, stratum='Wine drinkers', secondary=SUB),
        reason='Use the highest intake in women drinkers. Full-text subgroup estimates supersede the abstract.')
    protein = 'Plant protein Q4 vs Q1'
    put('0792', 'HR', e(protein, .86, .73, 1, n=192428, cases=1479),
        e(protein, .81, .65, 1.01, M, n=87841), e(protein, .92, .74, 1.15, F, n=104587),
        e('Plant protein Q3 vs Q1', .79, .64, .97, M, secondary=MID))
    put('Supplement-42025963', 'HR', *sexes('Dietary vitamin K2 Q5 vs Q1',
        (1.08, .98, 1.20), (1.14, 1, 1.30), (1.02, .88, 1.18), n=179062, cases=3135, model='Fully adjusted'))
    serum = 'Serum 25(OH)D ≥30 vs <20 ng/mL'
    put('0813', 'HR', e(serum, 1.72, 1.43, 2.06, n=216020, method=BIO, invert=True),
        e(serum, 2.17, 1.58, 2.97, F, n=165488, method=BIO, invert=True),
        e(serum, 1.45, 1.17, 1.80, M, n=50326, method=BIO, invert=True),
        reason='Invert each reported low vs high comparison once. Use the reported overall estimate for Both.')

    assert len(reviewed) == 142 and len(pmids) == 62
    assert all('|'.join(r[1:4]) in contexts for r in records.values())
    values = [r for ctx in contexts.values() for r in ctx['rows']]
    assert len(values) == len({r['Effect ID'] for r in values})
    return {'version': 1, 'audit_sha256': AUDIT_SHA256, 'contexts': contexts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='Verify without writing.')
    args = parser.parse_args()
    data = build()
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n'
    if args.check:
        if OUTPUT.read_text() != payload:
            raise SystemExit('The December manual evidence release is out of date.')
    else:
        OUTPUT.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT.write_text(payload)
    print(f"{len(data['contexts'])} contexts, {sum(len(c['rows']) for c in data['contexts'].values())} rows")


if __name__ == '__main__':
    main()
