"""Order candidate contrasts from one report without using their results."""
import re

_MISSING = {'', 'nan', 'none', 'null', '-', 'n/a', 'na', 'unknown', 'not reported'}


def text(value):
    value = ' '.join(str(value).casefold().strip().split())
    return '' if value in _MISSING else value


def field(row, *names):
    return next((text(row.get(name)) for name in names if text(row.get(name))), '')


def _category(label):
    match = re.search(r'\b(q|t|d|quintile|quartile|tertile|decile|category|group)s?\s*([1-9]|10)\b', label)
    if match:
        return int(match[2])
    match = re.search(r'\b([1-9]|10)(?:st|nd|rd|th)\s+(?:quintile|quartile|tertile|decile|category|group)\b', label)
    return int(match[1]) if match else 0


def contrast_rank(row):
    """Prefer explicitly extreme contrasts and the highest documented category."""
    group = field(row, 'comparison_group', 'Comparison Group', 'exposure_category')
    ref = field(row, 'reference_group', 'Reference Group', 'reference_category')
    comparison = field(row, 'comparison_type', 'Comparison', 'contrast', 'comparison')
    if not group or not ref:
        parts = re.split(r'\s*(?:\bversus\b|\bvs\b\.?|\bcompared (?:to|with)\b)\s*', comparison)
        if len(parts) == 2:
            group, ref = group or parts[0], ref or parts[1]
    top, bottom = _category(group), _category(ref)
    high = re.search(r'\b(?:highest|uppermost|top|max(?:imum)?)\b|^(?:≥|>=|>)\s*\d', group)
    low = re.search(r'\b(?:lowest|bottom|minimum|nonusers?|never|none|non[ -]?(?:drinkers?|users?|consumers?)|placebo|no use)\b|^(?:≤|<=|<|0\b)', ref)
    if ((high and (low or bottom == 1)) or
            (re.search(r'\bhighest\b.*\blowest\b', comparison) and not (top and bottom))):
        return (5, top)
    if top > bottom and bottom == 1:
        return (4, top)
    if (high or re.search(r'\bhigh(?:er)?\b.*\blow(?:er)?\b', comparison)
            or group in {'yes','use','ever','users'} and ref in {'no','never','nonusers','non-users'}):
        return (3, top)
    if re.search(r'\b(?:continuous|per [0-9]|per unit|per sd|per doubling)\b', comparison + ' ' + group):
        return (0, 0)
    if group and (low or bottom == 1):
        # Only use exposure category boundaries, never the estimated ratio.
        start = re.match(r'^([0-9]+(?:[.][0-9]+)?)\s*[-–—]', group)
        return (2, float(start[1]) if start else top)
    return (1, 0)


def adjustment_rank(row):
    model = field(row, 'adjusted_model', 'adjustment_model', 'adjustment_level', 'adjustment', 'model')
    if re.search(r'\b(?:crude|unadjusted|univariate|univariable)\b', model):
        return (0, 0)
    covariates = row.get('adjusted_for') or row.get('covariates')
    count = len(covariates) if isinstance(covariates, (tuple,list,set)) else 0
    if not count:
        count = max(text(covariates).count(','), model.count(','))
    if re.search(r'\b(?:fully|most|maximally)\s+adjusted\b|\b(?:full|final) model\b', model):
        return (4, count)
    if count or re.search(r'\b(?:multivaria\w+|mutually adjusted)\b', model):
        return (3, count)
    if (re.search(r'\badjusted\b', model) or any(text(row.get(k)) == 'true'
            for k in ('effect_is_adjusted','effect_adjusted','Effect Is Adjusted','adjusted'))):
        return (2, 0)
    return (1, 0)


def estimate_rank(row):
    return (contrast_rank(row), adjustment_rank(row),
            text(row.get('Primary Estimate')) == 'true',
            text(row.get('subexposure_pooling_selected')) == 'true')
