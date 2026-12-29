"""One population RR from comparable, disjoint male and female strata."""
import math
import re
from statistics import NormalDist

from effect_measure import normalize_effect_type, published_risk
from scripts.estimate_priority import field, text, _category
from scripts.study_gender_policy import status_for_row

Z95 = NormalDist().inv_cdf(.975)


def _risk(x):
    try:
        v = float(x)
        return v if math.isfinite(v) and 0 <= v < 1 else None
    except (TypeError, ValueError):
        return None


def pair_risks(male, female, disease, settings):
    """Prefer a matched study pair of absolute risks. Never mix sources or horizons."""
    for name in ('baseline_risk', 'Baseline Risk', 'reference_risk', 'baseline_incidence'):
        pair = [_risk(row.get(name)) for row in (male, female)]
        if None not in pair:
            return pair, 'study'
    for name in ('baseline_risk_percent', 'Baseline Risk Percent', 'baseline_incidence_percent'):
        try:
            pair = [_risk(float(row.get(name))/100) for row in (male, female)]
        except (ValueError, TypeError):
            continue
        if None not in pair:
            return pair, 'study'
    if disease and settings.get('baseline_source', 'seer') == 'seer':
        lookup = {k: settings[k] for k in ('age', 'years', 'race') if k in settings}
        pair = [published_risk(disease, sex=k, **lookup) for k in ('male','female')]
        if None not in pair:
            return pair, 'SEER'
    return [None, None], 'unavailable'


def _stratum(row):
    value = field(row, 'stratum', 'subgroup')
    value = re.sub(r'\b(male|female|men|women|males|females|overall|only|all subjects|combined|both sexes)\b', '', value)
    return ' '.join(value.strip(' -,()').split())


def population_id(row):
    """Sex suffixes on an explicitly named study do not create a second cohort."""
    raw = field(row, 'independent_population_id', 'Independent Population ID')
    return re.sub(r'(?:^|[ :/_-])(?:males?|females?|men|women)$', '', raw).strip()


def comparable(male, female, exposure):
    """Do not synthesize across distinct exposures, outcomes, endpoints or contrasts."""
    if status_for_row(male) != 'male' or status_for_row(female) != 'female':
        return False
    if _stratum(male) != _stratum(female) or population_id(male) != population_id(female):
        return False
    for names in (('Direct Exposure','direct_exposure','subexposure_source'),
                  ('exposure_measurement_type',), ('exposure_subtype',), ('Smoking Status', 'smoking_status'),
                  ('comparison_direction',), ('outcome','endpoint')):
        a, b = [field(r, *names) for r in (male, female)]
        if a and b and a != b:
            return False
    # Category-specific thresholds may differ by sex. Positions must agree.
    for name in ('comparison_group', 'reference_group'):
        a, b = [_category(text(r.get(name))) for r in (male, female)]
        if a and b and a != b:
            return False
    kinds = [field(r,'comparison_type','Comparison') for r in (male, female)]
    linear = [bool(re.search(r'\b(per|continuous|increment|doubling)\b', k)) for k in kinds]
    if any(linear) and (not all(linear) or kinds[0] != kinds[1]):
        return False
    if all(linear) and (field(male, 'unit') != field(female, 'unit') or field(male,'scale') != field(female,'scale')):
        return False
    return True


def population_estimate(male, female, disease, settings=None):
    """On the RR scale, combine standardized risks and propagate independent log-SEs."""
    from analysis_settings_backend import ratio_to_rr
    settings = settings or {}
    risks, source = pair_risks(male, female, disease, settings)
    weighted = None not in risks and sum(risks) > 0
    weights = [v/sum(risks) for v in risks] if weighted else [.5,.5]
    estimates, errors = [], []
    for r, p in zip((male,female), risks):
        kind = normalize_effect_type(r.get('Effect Type'))
        point, low, high = [ratio_to_rr(r[k], kind, p) for k in ('Effect Size','Lower CI','Upper CI')]
        estimates.append(point)
        errors.append((math.log(high)-math.log(low))/(2*Z95))
    result = sum(w*x for w,x in zip(weights,estimates))
    se = math.hypot(*(w*x*s for w,x,s in zip(weights,estimates,errors)))/result
    low = result*math.exp(-Z95*se)
    high = result*math.exp(Z95*se)
    combined = dict(male)
    # A study total may have been repeated on each row. Only add explicitly
    # stratum-specific counts, never infer independence from the numbers.
    for count in ('Sample Size', 'Cases'):
        values = []
        for r in (male, female):
            scope = field(r, 'sample_size_scope' if count == 'Sample Size' else 'cases_scope')
            raw = text(r.get(count)).replace(',', '')
            if scope in ('sex','stratum','sex_specific','sex_stratum') and re.fullmatch(r'\d+(?:[.]0+)?', raw):
                value = float(raw)
                if math.isfinite(value) and value.is_integer():
                    values.append(int(value))
        combined[count] = sum(values) if len(values)==2 else None
    description = {
        'method': 'equal_population_risk_weighted' if weighted else 'arithmetic_mean',
        'population_shares': [.5, .5], 'risk_source': source,
        'sex_order': ['male','female'], 'baseline_risks': risks,
        'ratio_weights': weights, 'input_rr': estimates,
        'ci_method': 'Log delta method for disjoint sex strata, treating baseline risks as fixed',
        'rr': result, 'lower': low, 'upper': high,
        'input_rows': [field(r,'Cache Row ID','Effect ID','Record ID') for r in (male,female)],
    }
    combined.update({'Gender':'Both', 'gender_group':'mixed','stratum':'Overall',
                     'subgroup':None, 'Effect Type':'RR','Effect Size':result,
                     'Lower CI':low, 'Upper CI':high, 'SE':se, 'P Value':None,
                     'Estimated Cases':None, 'Participants':combined['Sample Size'],
                     'Study': str(male.get('Study') or male.get('PMID'))+' (both sexes)',
                     'sex_standardization':description,
                     'source_cohort_keys':[r.get('cohort_selection_record_id') for r in (male,female)]})
    for key in ('Cache Row ID', 'cohort_selection_record_id', 'Record ID','Effect ID','Original Effect Size',
                'Original Lower CI','Original Upper CI','Original Effect Type', 'Original P Value',
                'gender','Sex','sex','pooling_stratum','estimate_sex'):
        combined.pop(key,None)
    return combined
