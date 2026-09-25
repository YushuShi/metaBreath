"""Auditable, read-only ethnicity annotations for saved study populations.

Country mappings are a study-level proxy requested for this review, not an
assertion about every resident or participant. Reported population ethnicity
wins. Diverse, unmapped, and multinational settings stay Unknown unless an
ethnicity is reported. Neither author affiliations nor continent labels are
used. Historical ``Mixed`` defaults are not evidence of a mixed population.
"""
from __future__ import annotations

import copy
import re
from typing import Any

VERSION = 1
CATEGORIES = (
    'Asian', 'White', 'Black', 'Hispanic/Latino',
    'Middle Eastern/North African', 'Indigenous', 'Pacific Islander',
    'Mixed', 'Unknown',
)
SELECTIONS = ('all',) + CATEGORIES
SELECTION_LABELS = {'all': 'All (including unknown)', **{value: value for value in CATEGORIES}}
_MISSING = {'', 'na', 'n/a', 'nr', 'n/r', 'none', 'null', 'nan', 'unknown',
            'not reported', 'not stated', 'not available', 'unspecified'}


def _text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return '; '.join(_text(item) for item in value)
    return re.sub(r'\s+', ' ', str(value)).strip()


def _key(value: Any) -> str:
    return re.sub(r'[_\-]+', ' ', _text(value).casefold()).strip()


_LABEL_ALIASES = {
    **{_key(label): label for label in CATEGORIES},
    'caucasian': 'White', 'caucasians': 'White', 'european ancestry': 'White',
    'african american': 'Black', 'african americans': 'Black',
    'hispanic': 'Hispanic/Latino', 'latino': 'Hispanic/Latino',
    'latina': 'Hispanic/Latino', 'latinx': 'Hispanic/Latino',
    'hispanic latino': 'Hispanic/Latino', 'mena': 'Middle Eastern/North African',
    'middle eastern north african': 'Middle Eastern/North African',
    'native american': 'Indigenous', 'american indian': 'Indigenous',
    'multiethnic': 'Mixed', 'multi ethnic': 'Mixed', 'multiracial': 'Mixed',
    'mixed ethnicity': 'Mixed', 'mixed ethnicities': 'Mixed',
}
_ETHNICITY_ALIASES = {
    **{label: 'Asian' for label in ('chinese', 'japanese', 'korean', 'south korean',
                                  'taiwanese', 'indian', 'pakistani', 'bangladeshi',
                                  'vietnamese', 'thai', 'filipino')},
    **{label: 'White' for label in ('european', 'danish', 'swedish', 'norwegian',
                                  'finnish', 'icelandic', 'german', 'dutch',
                                  'polish', 'french', 'italian')},
    **{label: 'Middle Eastern/North African' for label in ('iranian', 'turkish', 'arab')},
}


def normalize_selection(value: Any) -> str:
    """Return ``all`` or a canonical category; reject unsupported scopes."""
    text = _key(value)
    if text in {'', 'all', 'all ethnicities', 'all (including unknown)'}:
        return 'all'
    if text in _LABEL_ALIASES:
        return _LABEL_ALIASES[text]
    if text in _MISSING:
        return 'Unknown'
    raise ValueError('Choose a supported ethnicity.')


# These deliberately bounded review conventions preserve the old mapped
# regions, add the requested Korean/Danish fallback, and leave heterogeneous
# or unlisted settings unassigned. Multiple countries are not collapsed into
# one ethnicity, even if the individual country proxies happen to agree.
_COUNTRIES = (
    ('China', 'Asian', r'china|chinese'),
    ('Japan', 'Asian', r'japan|japanese'),
    ('Korea', 'Asian', r'(?:south |north |republic of )?korea(?:n)?'),
    ('Taiwan', 'Asian', r'taiwan|taiwanese'),
    ('India', 'Asian', r'india|indian'),
    ('Pakistan', 'Asian', r'pakistan|pakistani'),
    ('Bangladesh', 'Asian', r'bangladesh|bangladeshi'),
    ('Vietnam', 'Asian', r'viet\s?nam|vietnamese'),
    ('Thailand', 'Asian', r'thailand|thai'),
    ('Nepal', 'Asian', r'nepal|nepalese|nepali'),
    ('Sri Lanka', 'Asian', r'sri lanka|sri lankan'),
    ('Indonesia', 'Asian', r'indonesia|indonesian'),
    ('Philippines', 'Asian', r'philippines|filipino|filipina'),
    ('Denmark', 'White', r'denmark|danish'),
    ('Sweden', 'White', r'sweden|swedish'),
    ('Norway', 'White', r'norway|norwegian'),
    ('Finland', 'White', r'finland|finnish'),
    ('Iceland', 'White', r'iceland|icelandic'),
    ('Germany', 'White', r'germany|german'),
    ('Netherlands', 'White', r'netherlands|dutch'),
    ('Poland', 'White', r'poland|polish'),
    ('France', 'White', r'france|french'),
    ('Italy', 'White', r'italy|italian'),
    ('Spain', 'White', r'spain|spanish'),
    ('Portugal', 'White', r'portugal|portuguese'),
    ('Greece', 'White', r'greece|greek'),
    ('Austria', 'White', r'austria|austrian'),
    ('Belgium', 'White', r'belgium|belgian'),
    ('Switzerland', 'White', r'switzerland|swiss'),
    ('Czechia', 'White', r'czechia|czech republic|czech'),
    ('Hungary', 'White', r'hungary|hungarian'),
    ('Nigeria', 'Black', r'nigeria|nigerian'),
    ('Ghana', 'Black', r'ghana|ghanaian'),
    ('Kenya', 'Black', r'kenya|kenyan'),
    ('Ethiopia', 'Black', r'ethiopia|ethiopian'),
    ('Iran', 'Middle Eastern/North African', r'iran|iranian'),
    ('Saudi Arabia', 'Middle Eastern/North African', r'saudi arabia|saudi'),
    ('Turkey', 'Middle Eastern/North African', r'turkey|turkish|türkiye'),
    # Recognize these settings to block an otherwise misleading single-country
    # match; no country-only assignment is made for them.
    ('United States', None, r'united states(?: of america)?|(?-i:U\.?S\.?A?\.?)|american'),
    ('Canada', None, r'canada|canadian'),
    ('United Kingdom', None, r'united kingdom|u\.?k\.?|britain|british|england|english|scotland|scottish|wales|welsh|northern ireland'),
    ('Australia', None, r'australia|australian'),
    ('New Zealand', None, r'new zealand'),
    ('South Africa', None, r'south africa|south african'),
    ('Brazil', None, r'brazil|brazilian'),
    ('Mexico', None, r'mexico|mexican'),
    ('Uruguay', None, r'uruguay|uruguayan'),
    ('Argentina', None, r'argentina|argentinian|argentine'),
    ('Chile', None, r'chile|chilean'),
    ('Singapore', None, r'singapore|singaporean'),
    ('Malaysia', None, r'malaysia|malaysian'),
    ('Russia', None, r'russia|russian'),
    ('Israel', None, r'israel|israeli'),
)
_COUNTRY_RULES = tuple((name, category, re.compile(r'\b(?:' + pattern + r')\b', re.I))
                       for name, category, pattern in _COUNTRIES)
_COUNTRY_REGIONS = {
    name: {'White': 'Europe', 'Asian': 'Asia', 'Black': 'Africa',
           'Middle Eastern/North African': 'Asia'}.get(category)
    for name, category, _ in _COUNTRIES
}
_COUNTRY_REGIONS.update({
    'United States': 'North America', 'Canada': 'North America', 'Mexico': 'North America',
    'United Kingdom': 'Europe', 'Australia': 'Oceania', 'New Zealand': 'Oceania',
    'South Africa': 'Africa', 'Brazil': 'South America', 'Uruguay': 'South America',
    'Argentina': 'South America', 'Chile': 'South America', 'Singapore': 'Asia',
    'Malaysia': 'Asia', 'Israel': 'Asia',
})
_MULTICOUNTRY = re.compile(r'\b(?:multi[- ]?national|multi[- ]?countr(?:y|ies)|'
                           r'international|multiple countries|several countries|other countries|worldwide)\b', re.I)
_REGIONS = (
    ('Europe', 'White', r'europe'), ('Asia', 'Asian', r'asia'),
    ('Africa', 'Black', r'africa'), ('North America', None, r'north america'),
    ('South America', None, r'south america|latin america'),
    ('Oceania', None, r'oceania'),
)
_REGION_RULES = tuple((name, label, re.compile(r'\b(?:' + pattern + r')\b', re.I))
                      for name, label, pattern in _REGIONS)
_EXPLICIT_RULES = (
    ('White', r'\b(?:whites?|caucasians?|european[- ]americans?|european ancestry)\b'),
    ('Black', r'\b(?:blacks?|african[- ]americans?|african ancestry|afro[- ]caribbean)\b'),
    ('Asian', r'\b(?:asians?|east asian|south asian|southeast asian|han chinese|'
              r'(?:chinese|japanese|korean|filipino|vietnamese|indian)[- ]americans?|'
              r'(?:ethnic|ethnically) (?:chinese|japanese|korean)|singapore(?:an)? chinese)\b'),
    ('Hispanic/Latino', r'\b(?:hispanics?|latin[oa]s?|latinx|mexican[- ]americans?|puerto ricans?)\b'),
    ('Middle Eastern/North African', r'\b(?:middle eastern|north african|arab ethnicity)\b'),
    ('Indigenous', r'\b(?:indigenous|aboriginal|first nations|native americans?|american indians?|maori|māori)\b'),
    ('Pacific Islander', r'\b(?:pacific islanders?|native hawaiians?)\b'),
)
_EXPLICIT_RULES = tuple((label, re.compile(pattern, re.I)) for label, pattern in _EXPLICIT_RULES)


def _reported_label(text: str) -> str | None:
    """Read ethnicity terms, without treating country names as ethnicity."""
    if not text or _key(text) in _MISSING:
        return None
    if re.search(r'\b(?:adjusted for|adjustment for|included terms|covariates?|controlled for)\b', text, re.I):
        return None
    if re.search(r'\b(?:ethnicity|race)\s+(?:was\s+|is\s+)?(?:unknown|not reported|not stated)\b', text, re.I):
        return None
    if re.search(r'\b(?:multi[- ]?ethnic|multi[- ]?racial|mixed ethnic(?:ity|ities)|mixed racial)\b', text, re.I):
        return 'Mixed'
    # A non-Hispanic white population is not a Hispanic population. Likewise,
    # non-white alone cannot identify any one category.
    cleaned = re.sub(r'\bnon[- ](?:hispanic|white|black|asian)\b', '', text, flags=re.I)
    labels = {label for label, pattern in _EXPLICIT_RULES if pattern.search(cleaned)}
    if len(labels) > 1:
        return 'Mixed'
    if labels:
        label = next(iter(labels))
        if label == 'White' and re.search(r'\bnon[- ]white\b', text, re.I):
            return 'Mixed'
        return label
    return None


def _sources(row: dict[str, Any]) -> list[dict[str, Any]]:
    result = [row]
    for key in ('saved_extraction', 'extraction'):
        if isinstance(row.get(key), dict):
            result.append(row[key])
    return result


def _first(sources: list[dict[str, Any]], fields: tuple[str, ...]) -> str:
    for source in sources:
        for field in fields:
            text = _text(source.get(field))
            if _key(text) not in _MISSING:
                return text
    return ''


def _evidence(sources: list[dict[str, Any]], field: str) -> list[str]:
    excerpts = []
    for source in sources:
        for key in ('extraction_evidence', 'evidence'):
            container = source.get(key)
            if not isinstance(container, dict):
                continue
            item = container.get(field)
            if isinstance(item, dict):
                location = ' '.join(_text(item.get(k)) for k in ('source', 'location', 'section'))
                # A field-specific excerpt still must describe participants,
                # rather than an author's affiliation or a list of covariates.
                if re.search(r'affiliation|\bauthors?\b', location, re.I):
                    continue
                if field == 'ethnicity' and re.search(r'covariate|statistical|adjustment', location, re.I):
                    continue
                text = _text(item.get('excerpt'))
            elif isinstance(item, str):
                text = _text(item)
            else:
                continue
            if _key(text) not in _MISSING:
                excerpts.append(text)
    return excerpts


def _country_proxy(sources: list[dict[str, Any]], populations: list[str]) -> tuple[str | None, str, str]:
    country_fields = []
    for source in sources:
        for key in ('Country', 'country', 'Study Country', 'study_country', 'Countries', 'countries'):
            value = source.get(key)
            if isinstance(value, dict):
                value = value.get('excerpt')
            if _key(value) not in _MISSING:
                country_fields.append(_text(value))
    candidates = country_fields + _evidence(sources, 'country')
    candidates += populations + _evidence(sources, 'population') + _evidence(sources, 'continent')
    # Ethnicity excerpts sometimes contain only the study's setting; these may
    # support a geographic proxy but never make it a reported ethnicity.
    candidates += _evidence(sources, 'ethnicity')
    found: dict[str, tuple[str | None, str]] = {}
    regions: dict[str, str | None] = {}
    for text in candidates:
        # Institution locations in an otherwise useful excerpt are not study
        # locations. Keep a separate sentence that explicitly describes where
        # participants were enrolled or where the study was conducted.
        sentences = re.split(r'(?<=[.!?])\s+', text)
        text = ' '.join(sentence for sentence in sentences if not (
            re.search(r'\b(?:department|university|institute|ministry|funded|funding|grant|affiliation)\b', sentence, re.I)
            and not re.search(r'\b(?:participants?|patients?|residents?|recruited|enrolled|conducted|carried out|performed)\b', sentence, re.I)))
        if _MULTICOUNTRY.search(text):
            return None, 'Unknown: multinational study without a reported ethnicity.', text
        for region, category, pattern in _REGION_RULES:
            if pattern.search(text):
                regions[region] = category
        for name, label, pattern in _COUNTRY_RULES:
            if pattern.search(text):
                found.setdefault(name, (label, text))
    # Region mentions can disprove a single-country proxy, but never supply
    # one: a continent label alone does not identify the participants' ethnicity.
    if len(regions) > 1 or (found and regions and any(
            region != _COUNTRY_REGIONS[country] for region in regions for country in found)):
        return None, 'Unknown: multiple study regions without a reported ethnicity.', '; '.join(candidates)
    if len(found) > 1:
        support = '; '.join(dict.fromkeys(item[1] for item in found.values()))
        return None, 'Unknown: multiple study countries without a reported ethnicity.', support
    if found:
        country, (label, support) = next(iter(found.items()))
        if label:
            return label, f'Country imputation: {country} -> {label}', support
        return None, 'Unknown: study country has no unambiguous ethnicity proxy.', support
    return None, '', ''


def _classify(row: dict[str, Any]) -> tuple[str, str, str]:
    sources = _sources(row)
    raw = _first(sources, ('Ethnicity', 'ethnicity'))
    label = _LABEL_ALIASES.get(_key(raw))
    basis = _first(sources, ('Ethnicity Basis', 'ethnicity_basis'))
    support = _first(sources, ('Ethnicity Supporting Text', 'ethnicity_supporting_text'))
    populations = [_text(source.get(key)) for source in sources for key in ('Population', 'population')
                   if _key(source.get(key)) not in _MISSING]
    imputed = bool(re.search(r'imput|\bdefault\b|no field-specific|^unknown:', basis, re.I))
    if label is None and not imputed:
        # Ethnicity fields may contain a reported ethnonym or a phrase rather
        # than one of the UI's broad categories. This interpretation is confined
        # to ethnicity fields: "Korean" in Population remains a country proxy.
        label = _ETHNICITY_ALIASES.get(_key(raw)) or _reported_label(raw)
    # Specific saved labels are retained, with honest provenance where the old
    # extraction did not store whether the label was reported or inferred.
    if label not in {None, 'Unknown', 'Mixed'} and not imputed:
        return label, basis or 'Recorded ethnicity: saved extraction label; reporting basis not recorded.', support or raw
    if label == 'Mixed' and re.match(r'Reported ethnicity(?:[: ]|$)', basis, re.I):
        return label, basis, support or raw
    if label == 'Mixed' and _key(raw) not in {'mixed', 'mixed ethnicity', 'mixed ethnicities'} and not imputed:
        return label, 'Reported ethnicity: explicit groups in the extracted ethnicity field.', support or raw

    # Population text can identify the estimate's stratum more precisely than
    # an excerpt describing every group in the full article.
    for text in populations + _evidence(sources, 'population') + _evidence(sources, 'ethnicity'):
        reported = _reported_label(text)
        if reported:
            return reported, 'Reported ethnicity: explicit study population.', text
    # Existing support may be the only retained field-specific quotation.
    # A default/unknown basis specifically disclaims this as ethnicity evidence.
    if support and not re.search(r'\bdefault\b|^unknown:|no field-specific', basis, re.I):
        reported = _reported_label(support)
        if reported:
            return reported, 'Reported ethnicity: explicit study population.', support

    proxy, proxy_basis, proxy_support = _country_proxy(sources, populations)
    if proxy:
        if label == proxy and 'imput' in basis.casefold():
            return label, basis, support or proxy_support
        return proxy, proxy_basis, proxy_support
    # Preserve prior documented imputations when their source geography was
    # not retained in the row, while never silently converting them to reported.
    if label not in {None, 'Unknown', 'Mixed'} and 'imput' in basis.casefold() and not proxy_basis:
        return label, basis, support or raw
    return ('Unknown', proxy_basis or 'Unknown: no reported ethnicity or unambiguous mapped study country.',
            proxy_support or 'Not reported')


def annotate_row(row: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy with category and auditable basis; keep changed originals."""
    result = copy.deepcopy(row)
    category, basis, support = _classify(row)
    for field, value in (('Ethnicity', category), ('Ethnicity Basis', basis),
                         ('Ethnicity Supporting Text', support)):
        if field in result and result[field] != value:
            result.setdefault('Original ' + field, copy.deepcopy(result[field]))
        result[field] = value
    return result


def annotate_rows(rows: Any) -> list[dict[str, Any]]:
    return [annotate_row(row) for row in rows]


def matches(row: dict[str, Any], selection: Any = 'all') -> bool:
    selection = normalize_selection(selection)
    return selection == 'all' or _classify(row)[0] == selection
