from scripts import dietary_only_policy as dietary_policy
from scripts import smoking_status_policy as smoking_policy
from scripts import study_ethnicity_policy as ethnicity_policy
from scripts import study_gender_policy as gender_policy
from flask import has_request_context, Flask, render_template, request, jsonify, send_from_directory
from contextlib import contextmanager
import meta_analysis
from scripts.ui_exposure_catalog import (
    build_ui_exposure_catalog,
    build_ui_synonym_catalog,
)
from effect_measure import disease_incidence_catalog, disease_catalog
from nonmalignant_disease_config import CAMPAIGN_DIRECTORY, is_new_disease
import os
import pandas as pd
import numpy as np
import json
import hashlib
import re
import secrets
import smtplib
import tempfile
import threading
import time
from email.message import EmailMessage
from functools import partial
from datetime import datetime
from itsdangerous import BadSignature, URLSafeSerializer
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows development fallback
    fcntl = None

print = partial(print, flush=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(BASE_DIR, 'metabreath_runtime.log')

def log_event(message):
    """Write progress to stdout and the project refresh log."""
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}"

    # Hide verbose cache lookup prints from console unless DEBUG=true
    debug_enabled = os.environ.get('DEBUG', 'false').lower() == 'true'
    is_verbose = "Checking cache candidate:" in message or "Cache hit found:" in message
    if not is_verbose or debug_enabled:
        print(line)

    # Test clients should never mutate the tracked runtime audit log.
    flask_app = globals().get('app')
    if flask_app is not None and flask_app.testing:
        return

    try:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + "\n")
    except Exception:
        pass

# Define absolute paths for templates and static files based on current directory
try:
    TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')
    STATIC_DIR = os.path.join(BASE_DIR, 'static')
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    os.makedirs(STATIC_DIR, exist_ok=True)

    app = Flask(__name__, template_folder=TEMPLATE_DIR, static_folder=STATIC_DIR)
except Exception as e:
    # Fallback if abspath fails (rare)
    app = Flask(__name__)

from scripts import provisional_ui_runtime, reviewed_release
PROVISIONAL_UI_DIR = os.path.join(BASE_DIR, 'combined', 'provisional_ui')
CACHE_DIR = PROVISIONAL_UI_DIR
NONMALIGNANT_UI_DIR = os.path.join(BASE_DIR, 'combined', CAMPAIGN_DIRECTORY)
DATA_DIR = os.path.join(BASE_DIR, 'data')
CURRENT_EXPOSURES_FILE = os.path.join(STATIC_DIR, 'exposures.json')
SYNONYMS_FILE = os.path.join(DATA_DIR, 'synonyms_cache.json')
ADDITIONAL_EXPOSURES_FILE = os.path.join(DATA_DIR, 'additionalExposure.json')
ADDITIONAL_EXPOSURES_V2_FILE = os.path.join(DATA_DIR, 'additionalExposureV2.json')
EXPOSURE_HIERARCHY_FILE = os.path.join(DATA_DIR, 'exposure_hierarchy.json')
PLOT_DIR = os.path.join(PROVISIONAL_UI_DIR, 'subexposure_views', 'yes', 'Plot')
SUMMARY_MANIFEST_FILE = os.path.join(PLOT_DIR, 'summary_manifest.json')


def nonmalignant_interim_view():
    """Activate only an atomically published, checksum-bound interim view."""
    pointer_path = os.path.join(BASE_DIR, 'combined', 'nonmalignant_active_view.json')
    if not os.path.isfile(pointer_path):
        return None
    pointer = load_json(pointer_path, {})
    namespace = pointer.get('namespace', '')
    if not re.fullmatch(re.escape(CAMPAIGN_DIRECTORY) + r'_interim_[a-z0-9_\-]+', namespace):
        raise RuntimeError('Invalid interim evidence view namespace')
    root = os.path.join(BASE_DIR, 'combined', namespace)
    with open(os.path.join(root, 'interim_manifest.json'), 'rb') as handle:
        content = handle.read()
    if hashlib.sha256(content).hexdigest() != pointer.get('manifest_sha256'):
        raise RuntimeError('Interim evidence manifest checksum differs')
    manifest = json.loads(content)
    if manifest.get('screening_complete') is not False or manifest.get('native_subset_validated') is not True:
        raise RuntimeError('Interim evidence lacks explicit validated coverage')
    return {**manifest, 'root': root}


def active_nonmalignant_dir():
    interim = nonmalignant_interim_view()
    return interim['root'] if interim else NONMALIGNANT_UI_DIR


@app.context_processor
def interim_evidence_context():
    return {'nonmalignant_interim': nonmalignant_interim_view()}


@app.route('/nonmalignant-review/<filename>')
def nonmalignant_review_download(filename):
    view = nonmalignant_interim_view()
    if not view or filename not in view.get('review_files', []):
        return jsonify({'error': 'Review report not found.'}), 404
    return send_from_directory(os.path.join(view['root'], 'review'), filename, as_attachment=True)


@app.route('/nonmalignant-assets/<mode>/<path:filename>')
def nonmalignant_interactive_assets(mode, filename):
    view=nonmalignant_interim_view()
    if not view or mode not in {'yes','no'}:
        return jsonify({'error':'Plot not found.'}),404
    return send_from_directory(os.path.join(view['root'],'interactive','static',mode),filename)


def subexposure_mode():
    from scripts.subexposure_policy import include_mode
    if not has_request_context(): return 'yes'
    payload=request.get_json(silent=True) or {}
    return 'yes' if include_mode(payload.get('include_subexposures', request.args.get('include_subexposures'))) else 'no'


def active_cache_dir():
    mode_root = str(reviewed_release.cache_root(PROVISIONAL_UI_DIR, subexposure_mode()))
    return mode_root if os.path.abspath(CACHE_DIR) == os.path.abspath(PROVISIONAL_UI_DIR) else CACHE_DIR


def active_nonmalignant_cache_dir():
    return str(reviewed_release.cache_root(active_nonmalignant_dir(), subexposure_mode()))


def latest_cohort_mode():
    """Accept bookmarked options but always count an identified cohort once."""
    if not has_request_context():
        return True
    value = request.args.get('latest_cohort', request.args.get('keep_latest_cohort', 'yes'))
    normalized = str(value).strip().casefold()
    if normalized not in {'yes', 'true', '1', 'no', 'false', '0'}:
        raise ValueError('latest_cohort must be yes or no.')
    return True


def active_plot_dir():
    original = os.path.join(PROVISIONAL_UI_DIR, 'subexposure_views', 'yes', 'Plot')
    return os.path.join(PROVISIONAL_UI_DIR, 'subexposure_views', subexposure_mode(), 'Plot') if os.path.abspath(PLOT_DIR) == os.path.abspath(original) else PLOT_DIR


from scripts.fair_quality_selection import adapt_trusted_source_rows, annotate_rows, is_fair_opt_in, prepare_quality_opt_in_rows


@app.after_request
def annotate_quality_selection(response):
    """Expose trusted Fair-only permissions without changing saved analyses."""
    if request.path in {'/analyze', '/reanalyze'} and response.is_json and response.status_code == 200:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and isinstance(payload.get('studies'), list):
            data = request.get_json(silent=True) or {}
            trusted_rows = adapt_trusted_source_rows(payload['studies'], BASE_DIR, data.get('exposure'))
            payload['studies'] = annotate_rows(trusted_rows, data.get('exposure'))
            payload['quality_filter'] = data.get('quality_filter', 'Moderate+')
            payload['allow_fair_quality'] = is_fair_opt_in(data)
            response.set_data(app.json.dumps(payload))
    return response


def quality_request_rows(studies, data, exposure):
    """Apply the user's inclusion threshold only to trusted request copies."""
    quality = data.get('quality_filter', 'Moderate+')
    trusted_rows = adapt_trusted_source_rows(studies, BASE_DIR, exposure)
    rows = prepare_quality_opt_in_rows(
        trusted_rows, quality, allow_fair_quality=is_fair_opt_in(data), target_exposure=exposure)
    return [row for row in rows if
            (str(row.get('Quality Score') or '').strip().lower() == 'good')
            or (quality != 'Good' and str(row.get('Quality Score') or '').strip().lower() == 'moderate')
            or (is_fair_opt_in(data) and row.get('fair_quality_opted_in') is True)]


@app.before_request
def require_current_saved_view():
    if (os.path.abspath(CACHE_DIR) == os.path.abspath(PROVISIONAL_UI_DIR)
            and not request.path.startswith(('/static/', '/provisional-assets/'))
            and not provisional_ui_runtime.ready(BASE_DIR)):
        return jsonify({'error': 'Saved evidence is being updated. Please try again shortly.'}), 503


@app.route('/provisional-assets/<mode>/<path:filename>')
def provisional_assets(mode, filename):
    if mode not in {'yes', 'no'}:
        return jsonify({'error': 'Plot not found.'}), 404
    return send_from_directory(os.path.join(PROVISIONAL_UI_DIR, 'static', mode), filename)


def active_summary_manifest():
    return os.path.join(active_plot_dir(),'summary_manifest.json')


def smoking_selection(summary=True):
    payload = request.get_json(silent=True) or {}
    return smoking_policy.normalize_selection(
        payload.get('smoking_status', request.args.get('smoking_status')), summary=summary
    )


def ethnicity_selection():
    payload = request.get_json(silent=True) or {}
    return ethnicity_policy.normalize_selection(payload.get('ethnicity', request.args.get('ethnicity')))


def gender_selection():
    payload = request.get_json(silent=True) or {}
    return gender_policy.normalize_selection(payload.get('gender', request.args.get('gender')))


def measurement_rows(rows, data, exposure):
    """Apply the selected measured source before choosing among correlated estimates."""
    from scripts.analysis_evidence import prepare_row
    selected = data.get('exposure_measurement_type', 'all')
    if selected in ('Dietary intake or supplement only', 'Dietary intake only'):
        selected = 'dietary_intake'
    elif selected == 'Human biospecimen only':
        selected = 'human_biospecimen'
    candidates = [prepare_row(row) for row in rows]
    return [row for row in candidates if selected in ('all', 'Anything', None) or
            row.get('exposure_measurement_type') == selected]


def population_summary_filtered():
    return (smoking_selection() != 'all' or ethnicity_selection() != 'all'
            or gender_selection() != 'all')


@app.before_request
def validate_study_population_selection():
    if request.path in {'/', '/analyze', '/reanalyze', '/study-selection'} or request.path.startswith('/summary'):
        try:
            ethnicity_selection()
            gender_selection()
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400


def smoking_summary_bundle(disease):
    """Build a reproducible view without changing the saved release or source articles."""
    from scripts.smoking_status_summary import ensure_view
    cache_root = active_cache_dir()
    if is_new_disease(disease):
        cache_root = active_nonmalignant_cache_dir()
    return ensure_view(cache_root, os.path.join(BASE_DIR, 'tmp', 'analysis_summaries'),
                       disease, smoking_selection(), subexposure_mode(),
                       ethnicity=ethnicity_selection(), gender=gender_selection(),
                       keep_latest_cohort=True)


@app.before_request
def validate_smoking_selection():
    if request.path in {'/', '/analyze', '/reanalyze', '/study-selection'} or request.path.startswith('/summary'):
        try:
            smoking_selection(summary=request.path.startswith('/summary'))
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400


@app.before_request
def validate_subexposure_mode():
    try:
        subexposure_mode()
        latest_cohort_mode()
    except ValueError as exc: return jsonify({'error':str(exc)}),400


@app.context_processor
def subexposure_template_context():
    return {'include_subexposures':subexposure_mode(), 'latest_cohort': latest_cohort_mode()}
BUNDLED_VERIFICATIONS_FILE = os.path.join(DATA_DIR, 'verifications.json')
# Production deployments should point this at durable storage (for example a
# mounted Render disk). The bundled JSON remains the local-development default
# and the seed for an empty external store.
VERIFICATIONS_FILE = os.environ.get('VERIFICATIONS_FILE', BUNDLED_VERIFICATIONS_FILE)

REPORTER_COOKIE_NAME = "metabreath_reporter"
REPORTER_COOKIE_MAX_AGE = 60 * 60 * 24 * 365 * 2
REPORTER_ID_SECRET = os.environ.get("REPORTER_ID_SECRET") or secrets.token_hex(32)
REPORTER_ID_SECRET_IS_EPHEMERAL = not bool(os.environ.get("REPORTER_ID_SECRET"))
_REPORTER_SERIALIZER = URLSafeSerializer(
    REPORTER_ID_SECRET, salt="metabreath-anonymous-reviewer-v1"
)
NOTIFICATION_RETRY_SECONDS = max(
    1, int(os.environ.get("NOTIFICATION_RETRY_SECONDS", "300"))
)
_VERIFICATIONS_THREAD_LOCK = threading.RLock()

os.makedirs(active_cache_dir(), exist_ok=True)

DEFAULT_DISEASE = disease_incidence_catalog()[0]['canonical_name']

SUMMARY_PLOT_NAMES = {
    'evidence-coverage',
    'forest-protective',
    'forest-harmful',
    'forest-protective-dietary',
    'forest-harmful-dietary',
    'effect-heterogeneity',
    'egger-heterogeneity',
}
SUMMARY_PLOT_LANGUAGES = frozenset({'zh-CN', 'zh-TW', 'nl', 'ko'})


def _localized_summary_plot_path(filename, language):
    """Resolve a generated locale variant without accepting path input."""
    if language not in SUMMARY_PLOT_LANGUAGES:
        return filename
    return os.path.join('locales', language, os.path.basename(filename))

def _scope_match_key(value):
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').casefold()).strip()


def get_scope_config():
    """Return existing cancers followed by the additive nonmalignant scopes."""
    scopes = {}
    for record in disease_catalog():
        disease = record['canonical_name']
        key = safe_path_component(disease)
        scopes[key] = {
            'key': key,
            'site_id': key,
            'label': disease,
            'disease': disease,
            'aliases': list(record['aliases']),
            'lifetime_risk_percent': (round(record['lifetime_risk'] * 100, 10)
                                      if record['lifetime_risk'] is not None else None),
            'subcategories': [],
        }
    parents = {
        'non_small_cell_lung_cancer': 'lung_and_bronchus_cancer',
        'small_cell_lung_cancer': 'lung_and_bronchus_cancer',
        'lung_adenocarcinoma': 'non_small_cell_lung_cancer',
        'lung_squamous_cell_carcinoma': 'non_small_cell_lung_cancer',
        'large_cell_carcinoma_of_the_lung': 'non_small_cell_lung_cancer',
    }
    for key, scope in scopes.items():
        scope['parent_key'] = parents.get(key)
        depth = 0
        ancestor = scope['parent_key']
        while ancestor:
            depth += 1
            ancestor = parents.get(ancestor)
        scope['hierarchy_depth'] = depth
    return scopes


def get_major_scope_key(disease, scopes=None):
    scopes = scopes or get_scope_config()
    requested = _scope_match_key(disease)
    for key, scope in scopes.items():
        accepted = {
            _scope_match_key(key),
            _scope_match_key(scope['label']),
            _scope_match_key(scope['disease']),
            *(_scope_match_key(alias) for alias in scope.get('aliases', [])),
        }
        if requested in accepted:
            return key
    return None


def load_summary_manifest():
    """Load generated cross-exposure plot metadata without trusting paths from requests."""
    manifest = load_json(active_summary_manifest(), {})
    return manifest if isinstance(manifest.get('scopes'), dict) and bool(manifest.get('keep_latest_cohort', False)) == latest_cohort_mode() else {'scopes': {}}


def summary_scope_for_label(label, manifest=None):
    manifest = manifest or load_summary_manifest()
    key = safe_path_component(label)
    scope = manifest.get('scopes', {}).get(key)
    return key, scope if isinstance(scope, dict) else None


DEVELOPER_NOTIFICATION_EMAILS = (
    "yus4011@med.cornell.edu",
    "shiyushu2006@gmail.com",
    "margauxdelporte@gmail.com",
)

CONSENSUS_FIELDS = (
    "Effect Size",
    "Lower CI",
    "Upper CI",
    "Cases",
    "Sample Size",
    "exposure_measurement_type",
)

# Model calls are isolated to the audited monthly workflow. The public web app
# is intentionally cache-only, so it cannot bypass dual screening or expose a
# non-canonical provider result.
READ_ONLY_MODE = True

def _safe_email_value(value, fallback="Not available"):
    """Return a one-line value that is safe to place in an email body."""
    text = re.sub(r"[\r\n]+", " ", str(value or "")).strip()
    return text or fallback

def first_author_last_name(study_data):
    """Extract the first author's last name from a saved study record."""
    study_data = study_data or {}
    authors = _safe_email_value(study_data.get("Authors"), fallback="")
    if authors:
        first_author = authors.split(",", 1)[0].strip()
        last_name = re.sub(r"(?:\s+[A-Z][A-Z.'-]*)+$", "", first_author).strip()
        if last_name:
            return last_name

    study_label = _safe_email_value(study_data.get("Study"), fallback="")
    if study_label:
        author_part = re.split(r"\s+et\s+al\.?|\s+\(\d{4}\)", study_label, maxsplit=1, flags=re.IGNORECASE)[0]
        last_name = re.sub(r"(?:\s+[A-Z][A-Z.'-]*)+$", "", author_part).strip()
        if last_name:
            return last_name
    return "Not available"

def _normalise_consensus_value(value):
    if value is None:
        return "none"
    text = str(value).strip().lower()
    return "none" if text in {"", "null", "none", "nan"} else text

def matching_submission_signature(submissions):
    """Return a stable signature when two distinct reporters submit a match."""
    seen = {}
    for submission in submissions or []:
        values = tuple(
            _normalise_consensus_value((submission.get("data") or {}).get(field))
            for field in CONSENSUS_FIELDS
        )
        reporter_hash = submission.get("reporter_hash")
        if not reporter_hash:
            continue
        if values in seen and seen[values] != reporter_hash:
            payload = json.dumps(dict(zip(CONSENSUS_FIELDS, values)), sort_keys=True)
            return hashlib.sha256(payload.encode("utf-8")).hexdigest()
        seen[values] = reporter_hash
    return None


def build_context_key(disease, exposure, outcome):
    """Build the one canonical key used by reads and crowdsourced writes."""
    canonical_exp = (
        meta_analysis.get_canonical_name(exposure)
        if exposure else "unknown_exposure"
    )
    parts = [disease or DEFAULT_DISEASE, canonical_exp, outcome or "incidence"]
    return "_".join(str(part).strip() for part in parts).lower().replace(" ", "_")


def _decode_reporter_cookie():
    """Return the server-signed anonymous browser ID, or ``None``."""
    signed_value = str(request.cookies.get(REPORTER_COOKIE_NAME) or "").strip()
    if not signed_value:
        return None
    try:
        payload = _REPORTER_SERIALIZER.loads(signed_value)
    except BadSignature:
        return None
    raw_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", raw_id):
        return None
    return raw_id


def _new_reporter_cookie():
    raw_id = secrets.token_urlsafe(24)
    return raw_id, _REPORTER_SERIALIZER.dumps({"id": raw_id})


def _reporter_identity():
    """Return a stable signed-browser identity, rejecting missing cookies."""
    raw_id = _decode_reporter_cookie()
    if raw_id is None:
        return None
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()


def _set_reporter_cookie(response, signed_value):
    force_secure = os.environ.get("REPORTER_COOKIE_SECURE", "false").lower() == "true"
    response.set_cookie(
        REPORTER_COOKIE_NAME,
        signed_value,
        max_age=REPORTER_COOKIE_MAX_AGE,
        httponly=True,
        secure=force_secure or request.is_secure,
        samesite="Lax",
    )
    return response


def _json_response(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    return response


def _review_request_context(data):
    """Resolve untrusted review input to the same canonical scope as analyze."""
    scopes = get_scope_config()
    major_key = get_major_scope_key(data.get("disease", DEFAULT_DISEASE), scopes)
    if not major_key:
        raise ValueError("Unknown disease scope")
    disease = scopes[major_key]["disease"]

    if str(data.get("subcategory") or "").strip():
        raise ValueError("Cancer subcategories are not supported in MetaBreath")

    exposure = str(data.get("exposure") or "").strip()
    if not exposure or len(exposure) > 160:
        raise ValueError("Invalid exposure")
    outcome = str(data.get("outcome") or "incidence").strip().lower()
    if outcome != "incidence":
        raise ValueError("MetaBreath supports respiratory system cancer incidence only")
    return disease, exposure, "Incidence"


def _review_origin_allowed():
    """Reject browser review mutations initiated by another web origin."""
    fetch_site = str(request.headers.get("Sec-Fetch-Site") or "").lower()
    if fetch_site == "cross-site":
        return False
    origin = str(request.headers.get("Origin") or "").strip()
    if not origin:
        return True
    try:
        return urlsplit(origin).netloc.casefold() == request.host.casefold()
    except ValueError:
        return False

def find_saved_study(pmid, exposure=None):
    """Find local author metadata when the browser did not send a study record."""
    safe_exposure = safe_path_component(meta_analysis.get_canonical_name(exposure)) if exposure else None
    search_root = os.path.join(active_cache_dir(), safe_exposure) if safe_exposure else active_cache_dir()
    if not os.path.isdir(search_root):
        return {}
    for root, _, files in os.walk(search_root):
        for filename in files:
            if not filename.endswith(".json"):
                continue
            cached = load_json(os.path.join(root, filename), {})
            for study in cached.get("studies", []) if isinstance(cached, dict) else []:
                if str(study.get("PMID")) == str(pmid):
                    return study
    return {}


def find_review_study(pmid, disease, exposure, outcome):
    """Resolve a review target from the exact saved UI context."""
    candidates = (
        get_cache_path(disease, exposure, outcome, True, False),
        get_cache_path(disease, exposure, outcome, True, True),
    )
    for cache_path in candidates:
        payload = load_json(cache_path, {})
        for study in payload.get("studies", []) if isinstance(payload, dict) else []:
            if str(study.get("PMID")) == str(pmid):
                return study
    return {}

def send_developer_notification(event_type, exposure, disease, outcome, pmid, study_data=None):
    """Email developers about a crowdsourced review trigger without changing results."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_username = os.environ.get("SMTP_USERNAME")
    smtp_password = os.environ.get("SMTP_PASSWORD")
    smtp_from = os.environ.get("SMTP_FROM") or smtp_username
    use_ssl = os.environ.get("SMTP_USE_SSL", "false").lower() == "true"
    use_tls = os.environ.get("SMTP_USE_TLS", "true").lower() == "true"
    safe_pmid = _safe_email_value(pmid)

    if not smtp_host or not smtp_from:
        message = "SMTP_HOST and SMTP_FROM (or SMTP_USERNAME) must be configured"
        log_event(f"[MetaBreath] Developer notification not sent for PMID {safe_pmid}: {message}")
        return False, message
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        message = "SMTP_PORT must be an integer"
        log_event(f"[MetaBreath] Developer notification not sent for PMID {safe_pmid}: {message}")
        return False, message

    event_label = {
        "matching_submissions": "Two matching crowdsourced submissions",
        "exclusion_flags": "Two or more crowdsourced exclusion flags",
    }.get(event_type, "Crowdsourced review trigger")
    author_last_name = first_author_last_name(study_data)

    email = EmailMessage()
    email["Subject"] = f"MetaBreath review requested: PMID {safe_pmid}"
    email["From"] = smtp_from
    email["To"] = ", ".join(DEVELOPER_NOTIFICATION_EMAILS)
    email.set_content(
        "A crowdsourced report requires developer review. Results were not changed.\n\n"
        f"Trigger: {event_label}\n"
        f"Exposure: {_safe_email_value(exposure)}\n"
        f"Disease: {_safe_email_value(disease)}\n"
        f"Outcome: {_safe_email_value(outcome)}\n"
        f"PMID: {safe_pmid}\n"
        f"First author last name: {_safe_email_value(author_last_name)}\n"
        f"PubMed: https://pubmed.ncbi.nlm.nih.gov/{safe_pmid}/\n"
    )

    try:
        smtp_class = smtplib.SMTP_SSL if use_ssl else smtplib.SMTP
        with smtp_class(smtp_host, smtp_port, timeout=15) as server:
            if use_tls and not use_ssl:
                server.starttls()
            if smtp_username and smtp_password:
                server.login(smtp_username, smtp_password)
            refused = server.send_message(email)
            if refused:
                raise RuntimeError(f"SMTP rejected {len(refused)} review recipient(s)")
        log_event(f"[MetaBreath] Developer notification sent for PMID {safe_pmid}: {event_type}")
        return True, None
    except Exception as exc:
        log_event(f"[MetaBreath] Developer notification failed for PMID {safe_pmid}: {exc}")
        return False, str(exc)

def safe_path_component(value):
    """Return a stable filesystem-safe path component for cache names."""
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]", "_", str(value).lower())).strip("_")

def get_cache_path(disease, exposure, outcome, exclude_meta, use_downstream=False):
    """Construct a file path for the specific analysis cache and resolve synonyms."""
    # Resolve canonical name first to avoid DHEA vs dehydroepiandrosterone duplicate caches
    canonical_exposure = meta_analysis.get_canonical_name(exposure)
    safe_exposure = safe_path_component(canonical_exposure)

    downstream_tag = "all" if use_downstream else "core"
    safe_analysis = safe_path_component(
        f"{disease}_{outcome}_{exclude_meta}_{downstream_tag}"
    )

    cache_root = active_cache_dir()
    if is_new_disease(disease):
        # The additive campaign never shares or regenerates the old manifests.
        cache_root = active_nonmalignant_cache_dir()
        scoped = os.path.join(cache_root, safe_exposure, f"{safe_analysis}.json")
        fallback = os.path.join(active_nonmalignant_dir(), 'Cached_results',
                                 safe_exposure, f"{safe_analysis}.json")
        if (reviewed_release.VERSION not in cache_root and not os.path.isfile(scoped)
                and os.path.isfile(fallback)):
            return fallback
    exposure_dir = os.path.join(cache_root, safe_exposure)
    return os.path.join(exposure_dir, f"{safe_analysis}.json")

def load_json(filepath, default_val):
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Error loading {filepath}: {e}")
            return default_val
    return default_val

def save_json(filepath, data):
    try:
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(sanitize_data(data), f, indent=4)
    except Exception as e:
        print(f"Error saving {filepath}: {e}")


def _load_verifications_for_update():
    """Load the writable review store, seeding it from bundled history."""
    source = VERIFICATIONS_FILE
    if not os.path.isfile(source) and source != BUNDLED_VERIFICATIONS_FILE:
        source = BUNDLED_VERIFICATIONS_FILE
    if not os.path.isfile(source):
        return {}
    with open(source, 'r', encoding='utf-8') as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("The verification store must contain a JSON object")
    return payload


def load_verifications():
    try:
        return _load_verifications_for_update()
    except Exception as exc:
        log_event(f"[MetaBreath] Could not read verification store: {exc}")
        return {}


def _atomic_save_verifications(data):
    """Durably replace the review JSON or raise instead of claiming success."""
    directory = os.path.dirname(VERIFICATIONS_FILE) or BASE_DIR
    os.makedirs(directory, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', dir=directory,
            prefix='.verifications-', suffix='.tmp', delete=False,
        ) as handle:
            temporary_path = handle.name
            json.dump(sanitize_data(data), handle, indent=4)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, VERIFICATIONS_FILE)
        temporary_path = None
        if hasattr(os, 'O_DIRECTORY'):
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            try:
                os.unlink(temporary_path)
            except OSError:
                pass


@contextmanager
def locked_verifications():
    """Serialize cross-thread/process review updates and commit atomically."""
    directory = os.path.dirname(VERIFICATIONS_FILE) or BASE_DIR
    os.makedirs(directory, exist_ok=True)
    lock_path = f"{VERIFICATIONS_FILE}.lock"
    with _VERIFICATIONS_THREAD_LOCK:
        with open(lock_path, 'a+', encoding='utf-8') as lock_handle:
            if fcntl is not None:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                payload = _load_verifications_for_update()
                yield payload
                _atomic_save_verifications(payload)
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def _verification_entry(verifications, pmid):
    current = verifications.get(pmid)
    if not isinstance(current, dict):
        current = {
            "context_exclusions": {},
            "contexts": {},
        }
        verifications[pmid] = current
    current.setdefault("context_exclusions", {})
    current.setdefault("contexts", {})
    return current


def _verification_context(entry, context_key):
    context = entry["contexts"].setdefault(context_key, {
        "submissions": [],
        "consensus_data": None,
        "notifications": {},
    })
    context.setdefault("submissions", [])
    context.setdefault("notifications", {})
    context["consensus_data"] = None
    return context


def _claim_notification(state, event_id):
    """Persist a delivery claim before SMTP is contacted.

    A fresh pending claim prevents parallel requests from sending the same
    message.  An abandoned claim can be retried after the bounded lease.
    """
    now = time.time()
    if state.get("sent_at"):
        return False
    pending_at = state.get("pending_at_epoch")
    try:
        pending_is_fresh = pending_at is not None and (
            now - float(pending_at) < NOTIFICATION_RETRY_SECONDS
        )
    except (TypeError, ValueError):
        pending_is_fresh = False
    if state.get("pending_event_id") and pending_is_fresh:
        return False
    try:
        if now < float(state.get("next_retry_at_epoch") or 0):
            return False
    except (TypeError, ValueError):
        pass
    state["event_id"] = event_id
    state["pending_event_id"] = event_id
    state["pending_at_epoch"] = now
    state["attempts"] = int(state.get("attempts", 0)) + 1
    return True


def _finish_notification(state, event_id, sent, error=None):
    """Record an SMTP result without persisting sensitive transport errors."""
    if state.get("pending_event_id") != event_id:
        return
    state.pop("pending_event_id", None)
    state.pop("pending_at_epoch", None)
    state["last_attempt_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if sent:
        state["sent_at"] = state["last_attempt_at"]
        state["last_error_code"] = None
        state.pop("next_retry_at_epoch", None)
    else:
        state["last_error_code"] = "delivery_failed"
        state["next_retry_at_epoch"] = time.time() + NOTIFICATION_RETRY_SECONDS
        if error:
            log_event(f"[MetaBreath] Notification delivery detail: {error}")

def sanitize_data(data):
    """Recursively replace NaN/Inf values and convert numpy types for JSON compatibility."""
    if isinstance(data, dict):
        return {k: sanitize_data(v) for k, v in data.items()}

    elif isinstance(data, list):
        return [sanitize_data(x) for x in data]
    elif isinstance(data, (np.bool_,)):
        return bool(data)
    elif isinstance(data, (np.integer,)):
        return int(data)
    elif isinstance(data, (np.floating,)):
        val = float(data)
        if np.isnan(val) or np.isinf(val):
            return None
        return val
    elif isinstance(data, float):
        if np.isnan(data) or np.isinf(data):
            return None
    return data

@app.route('/')
def index():
    response = app.make_response(
        render_template('index.html', scope_config=get_scope_config(),
                        smoking_status=smoking_selection(summary=False),
                        ethnicity=ethnicity_selection(), gender=gender_selection())
    )
    if _decode_reporter_cookie() is None:
        _, signed_value = _new_reporter_cookie()
        _set_reporter_cookie(response, signed_value)
    return response


@app.route('/api/review-readiness')
def review_readiness():
    """Expose non-secret deployment checks for the review workflow."""
    smtp_from = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USERNAME")
    return jsonify({
        "durable_store_configured": os.path.abspath(VERIFICATIONS_FILE) != os.path.abspath(BUNDLED_VERIFICATIONS_FILE),
        "reporter_secret_configured": not REPORTER_ID_SECRET_IS_EPHEMERAL,
        "smtp_configured": bool(os.environ.get("SMTP_HOST") and smtp_from),
        "review_recipient_count": len(DEVELOPER_NOTIFICATION_EMAILS),
    })

@app.route('/study-selection')
def study_selection():
    from study_selection import build_selection_flow
    flow = build_selection_flow(request.args.get('disease'), request.args.get('exposure'),
                                request.args.get('outcome'), smoking_status=smoking_selection(),
                                ethnicity=ethnicity_selection(), gender=gender_selection())
    return render_template('study_selection.html', flow=flow, site_name='MetaBreath',
                           flow_scope_keys={disease: get_major_scope_key(disease, get_scope_config())
                                            for disease in flow.get('catalog', {})},
                           flow_scope_key=get_major_scope_key(flow.get('disease'), get_scope_config())
                           if flow.get('disease') else None)


@app.route('/about')
def about():
    return render_template('about.html')


@app.route('/summary')
def summary():
    """Show saved respiratory evidence and eligible cross-exposure summaries."""
    scopes = get_scope_config()
    requested_scope = request.args.get('scope', '').strip()
    if requested_scope:
        selected_scope_key = get_major_scope_key(requested_scope, scopes)
        if not selected_scope_key:
            return jsonify({"error": "Unknown respiratory disease scope."}), 400
    else:
        selected_scope_key = get_major_scope_key(DEFAULT_DISEASE, scopes)
    selected_scope_label = scopes[selected_scope_key]['disease']
    plot_root, manifest = smoking_summary_bundle(selected_scope_label)
    scope_key, summary_scope = summary_scope_for_label(
        selected_scope_label, manifest
    )
    plot_version = None
    manifest_path = os.path.join(plot_root, 'summary_manifest.json')
    if os.path.isfile(manifest_path):
        plot_version = int(os.path.getmtime(manifest_path))
    selection = smoking_selection()
    from scripts.smoking_status_summary import NOTE
    return render_template(
        'summary.html',
        selected_scope_key=scope_key,
        selected_scope_label=selected_scope_label,
        summary_scope_options=list(scopes.values()),
        summary_scope=summary_scope,
        eligibility_note=manifest.get('eligibility_note'),
        generated_at=manifest.get('generated_at'),
        plot_version=plot_version,
        smoking_status=selection,
        smoking_status_options=[{'key': key, 'label': smoking_policy.SELECTION_LABELS[key]}
                                for key in smoking_policy.SUMMARY_SELECTIONS],
        smoking_status_label=smoking_policy.SELECTION_LABELS[selection],
        smoking_status_note=NOTE,
        ethnicity=ethnicity_selection(),
        ethnicity_label='All' if ethnicity_selection() == 'all' else ethnicity_selection(),
        ethnicity_options=[{'key': 'all', 'label': 'All'}] + [
            {'key': key, 'label': key} for key in ethnicity_policy.CATEGORIES],
        gender=gender_selection(),
        gender_label=gender_policy.SELECTION_LABELS[gender_selection()],
        gender_options=[{'key': key, 'label': label} for key, label in gender_policy.SELECTION_LABELS.items()],
        summary_language=request.args.get('lang', '').strip(),
    )


@app.route('/summary/plots/<scope_key>/<plot_name>')
def summary_plot(scope_key, plot_name):
    """Serve declared PDFs and the coverage plot's generated PNG preview."""
    output_format = request.args.get('format', 'pdf')
    if output_format not in {'pdf', 'png'} or (output_format == 'png' and plot_name != 'evidence-coverage'):
        return jsonify({'error': 'Summary plot format not found.'}), 404
    if plot_name not in SUMMARY_PLOT_NAMES:
        return jsonify({"error": "Summary plot not found."}), 404
    scopes = get_scope_config()
    major_key = get_major_scope_key(scope_key, scopes)
    if not major_key:
        return jsonify({'error': 'Summary plot not found.'}), 404
    plot_root, manifest = smoking_summary_bundle(scopes[major_key]['disease'])
    scope = manifest.get('scopes', {}).get(scope_key, {})
    plot = (scope.get('plots') or {}).get(plot_name, {})
    english_filename = os.path.basename(str(plot.get('filename') or ''))
    if not plot.get('available') or not english_filename:
        return jsonify({"error": "Summary plot is not available yet."}), 404
    language = request.args.get('lang', '').strip()
    if manifest.get("source_digest"):
        from scripts.smoking_status_summary import ensure_plot
        ensure_plot(plot_root, manifest, scope_key, plot_name, language or 'en')
    localized_filename = _localized_summary_plot_path(english_filename, language)
    declared_locales = plot.get('locales') or {}
    localized_is_declared = (
        language in SUMMARY_PLOT_LANGUAGES
        and declared_locales.get(language) == localized_filename
    )
    filename = (
        localized_filename
        if localized_is_declared and os.path.isfile(os.path.join(plot_root, localized_filename))
        else english_filename
    )
    if output_format == 'png':
        if not plot.get('preview'):
            return jsonify({'error': 'Summary preview not found.'}), 404
        filename = os.path.splitext(filename)[0] + '.png'
    if not os.path.isfile(os.path.join(plot_root, filename)):
        return jsonify({"error": "Summary plot is not available yet."}), 404
    response = send_from_directory(plot_root, filename, mimetype='image/png' if output_format == 'png' else 'application/pdf')
    response.headers['Cache-Control'] = 'no-store, no-cache, max-age=0, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    return response


@app.route('/summary/workbooks/<scope_key>/<dataset>')
def summary_workbook(scope_key, dataset):
    """Download a generated combined or dietary cross-exposure workbook."""
    if dataset not in {'combined', 'dietary'}:
        return jsonify({"error": "Summary workbook not found."}), 404
    scopes = get_scope_config()
    major_key = get_major_scope_key(scope_key, scopes)
    if not major_key:
        return jsonify({'error': 'Summary workbook not found.'}), 404
    plot_root, manifest = smoking_summary_bundle(scopes[major_key]['disease'])
    scope = manifest.get('scopes', {}).get(scope_key, {})
    if manifest.get("source_digest"):
        from scripts.smoking_status_summary import ensure_workbook
        ensure_workbook(plot_root, manifest, scope_key, dataset)
    workbook = (scope.get('workbooks') or {}).get(dataset, {})
    filename = os.path.basename(str(workbook.get('filename') or ''))
    if not workbook.get('available') or not filename or not os.path.isfile(os.path.join(plot_root, filename)):
        return jsonify({"error": "Summary workbook is not available yet."}), 404
    return send_from_directory(
        plot_root,
        filename,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=("subexposures-" + subexposure_mode() + "_smoking-" + smoking_selection()
                       + "_ethnicity-" + safe_path_component(ethnicity_selection())
                       + "_gender-" + gender_selection() + "_" + filename),
    )

@app.route('/analyze', methods=['POST'])
def analyze():
    data = request.json or {}
    disease = data.get('disease', DEFAULT_DISEASE)
    exposure = data.get('exposure', 'Coffee')
    outcome = data.get('outcome', 'Incidence')
    exclude_meta = data.get('exclude_meta', False)
    # The UI toggle is removed, so we default to False for downstream terms
    use_downstream = data.get('use_downstream', False)
    force_refresh = data.get('force_refresh', False)
    scopes = get_scope_config()
    major_key = get_major_scope_key(disease, scopes)
    if not major_key:
        return jsonify({"error": "Unknown respiratory system cancer scope."}), 400
    if str(data.get('subcategory') or '').strip():
        return jsonify({"error": "Cancer subcategories are not supported in MetaBreath."}), 400
    if str(outcome).strip().casefold() != "incidence":
        return jsonify({"error": "MetaBreath supports respiratory system cancer incidence only."}), 400
    outcome = "Incidence"
    disease = scopes[major_key]['disease']

    started_at = time.time()
    log_event(
        f"[MetaBreath] Analyze request: disease={disease}, exposure={exposure}, "
        f"outcome={outcome}, exclude_meta={exclude_meta}, "
        f"force_refresh={force_refresh}, canonical_track=combined"
    )

    best_cache_path = None
    if not force_refresh:
        # Try requested downstream setting first, then fallback to opposite
        for ds_flag in [use_downstream, not use_downstream]:
            p_path = get_cache_path(disease, exposure, outcome, exclude_meta, ds_flag)
            log_event(f"[MetaBreath] Checking cache candidate: {p_path}")
            if os.path.exists(p_path):
                best_cache_path = p_path
                log_event(f"[MetaBreath] Cache hit found: {best_cache_path}")
            if best_cache_path:
                break
    else:
        log_event("[MetaBreath] Force refresh requested but refresh is workflow-only.")
        return jsonify({"error": "Refreshing evidence is available only through the audited monthly workflow."}), 400

    if not best_cache_path:
        log_event("[MetaBreath] No cached result found for request in read-only mode.")
        return jsonify({
            "error": (
                "No saved evidence is available for this exposure yet. "
                "MetaBreath displays only results from the audited monthly workflow."
            )
        }), 400

    if best_cache_path:
        log_event(f"[MetaBreath] Returning combined cached results from {best_cache_path}")
        result = load_json(best_cache_path, {})
        if result.get("canonical_track") != "combined":
            log_event(f"[MetaBreath] Rejected non-canonical cache: {best_cache_path}")
            return jsonify({"error": "The saved result is not a combined screening result."}), 409
        screening_stats = result.get("screening_stats")
        if not screening_stats and "studies" in result:
            screening_stats = {
                "total_fetched": "N/A",
                "after_prefilter": "N/A",
                "prefilter_skip": {},
                "llm_screened_in": len(result["studies"]),
                "llm_screened_out": 0,
                "consensus_bypassed": 0,
                "extracted": len(result["studies"])
            }
        if screening_stats:
            log_event("\n" + "="*60)
            log_event("[MetaBreath] SCREENING & PIPELINE STATISTICS SUMMARY (LOADED FROM CACHE):")
            log_event(f"  - Total Articles Fetched from PubMed: {screening_stats.get('total_fetched', 0)}")
            log_event(f"  - Articles Remaining After Pre-filter: {screening_stats.get('after_prefilter', 0)}")
            skips = screening_stats.get('prefilter_skip', {})
            if skips:
                skips_str = ", ".join([f"{k}={v}" for k, v in skips.items() if v > 0])
                if skips_str:
                    log_event(f"    (Pre-filter skips: {skips_str})")
            log_event(f"  - LLM Screening:")
            log_event(f"    * Screened IN / Accepted:   {screening_stats.get('llm_screened_in', 0)}")
            log_event(f"    * Screened OUT / Rejected:  {screening_stats.get('llm_screened_out', 0)}")
            log_event(f"    * Consensus Bypassed:       {screening_stats.get('consensus_bypassed', 0)}")
            log_event(f"  - Final Extracted Studies: {screening_stats.get('extracted', 0)}")
            log_event("="*60 + "\n")

    # Inject advisory crowdsourcing counts. Reports never alter study data or results.
    review_store_available = True
    try:
        verifications = _load_verifications_for_update()
    except Exception as exc:
        review_store_available = False
        verifications = {}
        log_event(f"[MetaBreath] Review status unavailable during analyze: {exc}")
    result['review_store_available'] = review_store_available
    context_key = build_context_key(disease, exposure, outcome)

    if "studies" in result:
        saved_quality_by_pmid = {}
        for study in result['studies']:
            if 'exposure_measurement_type' not in study or study['exposure_measurement_type'] in [None, '', '-']:
                study['exposure_measurement_type'] = 'unclear'
            if 'exposure_measurement_supporting_text' not in study or study['exposure_measurement_supporting_text'] is None:
                study['exposure_measurement_supporting_text'] = ''
            if 'extraction_supporting_text' not in study or not isinstance(study.get('extraction_supporting_text'), dict):
                study['extraction_supporting_text'] = {
                    "sample_size": "",
                    "effect_size": "",
                    "effect_direction": "",
                    "p_value": "",
                    "confidence_interval": "",
                    "outcome_definition": "",
                    "exposure_definition": ""
                }
            else:
                est = study['extraction_supporting_text']
                for k in ["sample_size", "effect_size", "effect_direction", "p_value", "confidence_interval", "outcome_definition", "exposure_definition"]:
                    if k not in est or est[k] is None:
                        est[k] = ""
            pmid = str(study.get('PMID'))
            if (
                not isinstance(study.get('JBI'), dict)
                or not study.get('JBI')
                or not study.get('Quality Score')
            ):
                if study.get('review_release'):
                    saved_quality_by_pmid[pmid] = {}
                if pmid not in saved_quality_by_pmid:
                    saved_quality_by_pmid[pmid] = ({} if is_new_disease(disease)
                                                  else find_saved_study(pmid, exposure))
                saved_study = saved_quality_by_pmid[pmid]
                for field in ('JBI', 'Quality Score', 'Quality %'):
                    if (not study.get(field)) and saved_study.get(field) not in (None, ''):
                        study[field] = saved_study[field]
            v_info = verifications.get(pmid, {})

            study['exclusions'] = 0
            study['exclusion_flags'] = 0

            if not isinstance(v_info, dict):
                v_info = {}
            context_excl = v_info.get('context_exclusions', {})
            study['exclusion_flags'] = context_excl.get(context_key, 0)

            contexts = v_info.get('contexts', {})
            current_context_data = contexts.get(context_key, {})

            if current_context_data:
                submissions = current_context_data.get('submissions', [])
            else:
                submissions = []

            study['verifications'] = len(submissions)
            if matching_submission_signature(submissions) or study['exclusion_flags'] >= 2:
                study['verification_status'] = 'review_requested'
            elif study['verifications'] > 0:
                study['verification_status'] = 'partial'
            else:
                study['verification_status'] = 'unverified'

        # Rebuild the narrative at read time so every legacy cache uses the
        # current guidance without modifying the saved analysis artifact.
        if result.get("headline"):
            result["headline"]["funnel_interpretation"] = (
                meta_analysis.get_funnel_interpretation(
                    disease,
                    exposure,
                    len(result["studies"]),
                    result["headline"].get("eggers_p"),
                    None,
                )
            )

    log_event(
        f"[MetaBreath] Analyze complete in {time.time() - started_at:.1f}s: "
        f"studies={len(result.get('studies', []))}, error={result.get('error')}"
    )
    result = dietary_policy.apply_record(result, exposure)
    if isinstance(result, dict) and isinstance(result.get("studies"), list):
        result["studies"] = [dietary_policy.apply_row(row, exposure) for row in result["studies"]]
    result = provisional_ui_runtime.identify_rows(result, BASE_DIR, subexposure_mode())
    result['studies'] = measurement_rows(result.get('studies', []), data, exposure)
    ethnicity = ethnicity_selection()
    result['studies'] = [row for row in ethnicity_policy.annotate_rows(result.get('studies', []))
                         if ethnicity_policy.matches(row, ethnicity)]
    result['ethnicity'] = ethnicity
    gender = gender_selection()
    result['studies'] = [row for row in gender_policy.annotate_rows(result['studies'])
                         if gender_policy.matches(row, gender)]
    result['gender'] = gender
    selection = smoking_selection(summary=False)
    result['studies'] = smoking_policy.project_rows(result.get('studies', []), selection, exposure)
    for study in result['studies']:
        study['smoking_status_group'] = smoking_policy.status_for_row(study)
    result['smoking_status'] = selection
    result['smoking_status_label'] = smoking_policy.SELECTION_LABELS[selection]
    if selection != 'all' or ethnicity != 'all' or gender != 'all' or data.get('exposure_measurement_type', 'all') != 'all':
        result.update(headline=None, plot_url=None, funnel_plot_url=None, baujat_plot_url=None,
                      summary_html='<p>No matching studies meet the selected pooling criteria.</p>')
    result = provisional_ui_runtime.ensure_plots(result, BASE_DIR, subexposure_mode(), data, meta_analysis)
    return jsonify(sanitize_data(result))

@app.route('/verify', methods=['POST'])
def verify():
    if not _review_origin_allowed():
        return _json_response({"error": "Cross-site review requests are not allowed"}, status=403)
    data = request.get_json(silent=True) or {}
    pmid = str(data.get('pmid') or '').strip()
    if not re.fullmatch(r"\d{1,12}", pmid):
        return _json_response({"error": "A valid PMID is required"}, status=400)
    reporter_hash = _reporter_identity()
    if reporter_hash is None:
        return _json_response({
            "error": "Your review session is missing or invalid. Refresh the page and try again."
        }, status=428)
    try:
        disease, exposure, outcome = _review_request_context(data)
    except ValueError as exc:
        return _json_response({"error": str(exc)}, status=400)
    context_key = build_context_key(disease, exposure, outcome)
    study_data = find_review_study(
        pmid, disease, exposure, outcome
    )
    if not study_data:
        return _json_response({"error": "The article is not in this saved evidence set"}, status=404)

    should_notify = False
    notification_event_id = None
    notification_already_sent = False
    notification_pending = False

    try:
        with locked_verifications() as verifications:
            entry = _verification_entry(verifications, pmid)
            context = _verification_context(entry, context_key)

            if study_data:
                metrics = {
                    "Effect Size": study_data.get("Effect Size"),
                    "Lower CI": study_data.get("Lower CI"),
                    "Upper CI": study_data.get("Upper CI"),
                    "Cases": study_data.get("Cases"),
                    "Sample Size": study_data.get("Sample Size"),
                    "Design": study_data.get("Design"),
                    "Timing": study_data.get("Timing"),
                    "Comparison Type": study_data.get("comparison_type"),
                    "exposure_measurement_type": study_data.get("exposure_measurement_type"),
                }
                submission = next((
                    item for item in context["submissions"]
                    if item.get("reporter_hash") == reporter_hash
                ), None)
                if submission is None:
                    context["submissions"].append({
                        "reporter_hash": reporter_hash,
                        "data": metrics,
                        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                else:
                    submission["data"] = metrics
                    submission["timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            matching_signature = matching_submission_signature(context["submissions"])
            notifications = context["notifications"]
            notified_signatures = notifications.setdefault(
                "matching_submission_signatures", []
            )
            matching_state = notifications.setdefault("matching_submissions", {})
            signature_events = matching_state.setdefault("events", {})
            notification_already_sent = bool(
                matching_signature and matching_signature in notified_signatures
            )
            if matching_signature and not notification_already_sent:
                event_state = signature_events.setdefault(matching_signature, {})
                notification_event_id = hashlib.sha256(
                    f"matching|{pmid}|{context_key}|{matching_signature}".encode("utf-8")
                ).hexdigest()
                should_notify = _claim_notification(
                    event_state, notification_event_id
                )
                notification_pending = not should_notify

            total_count = len(context["submissions"])
            review_requested = matching_signature is not None
    except Exception as exc:
        log_event(f"[MetaBreath] Verification write failed for PMID {pmid}: {exc}")
        return _json_response({
            "success": False,
            "error": "The verification could not be saved. Please try again.",
        }, status=500)

    notification_sent = False
    notification_error_code = None
    if should_notify and notification_event_id:
        notification_sent, transport_error = send_developer_notification(
            "matching_submissions", exposure, disease, outcome, pmid, study_data
        )
        notification_error_code = None if notification_sent else "email_unavailable"
        try:
            with locked_verifications() as verifications:
                entry = _verification_entry(verifications, pmid)
                context = _verification_context(entry, context_key)
                notifications = context["notifications"]
                notified_signatures = notifications.setdefault(
                    "matching_submission_signatures", []
                )
                matching_state = notifications.setdefault("matching_submissions", {})
                event_state = matching_state.setdefault("events", {}).setdefault(
                    matching_signature, {}
                )
                _finish_notification(
                    event_state, notification_event_id, notification_sent, transport_error
                )
                if notification_sent and matching_signature not in notified_signatures:
                    notified_signatures.append(matching_signature)
        except Exception as exc:
            # The report and pending delivery claim were already committed.
            # Keep the claim so an immediate retry cannot duplicate the email.
            log_event(
                f"[MetaBreath] Could not persist verification email result for PMID {pmid}: {exc}"
            )
            notification_pending = True

    status = "review_requested" if review_requested else "partial"
    return _json_response({
        "success": True,
        "count": total_count,
        "status": status,
        "consensus_reached": False,
        "review_requested": review_requested,
        "notification_sent": notification_sent,
        "notification_already_sent": notification_already_sent,
        "notification_pending": notification_pending,
        "notification_error_code": notification_error_code,
        "results_changed": False,
    })

@app.route('/exclude', methods=['POST'])
def exclude():
    if not _review_origin_allowed():
        return _json_response({"error": "Cross-site review requests are not allowed"}, status=403)
    data = request.get_json(silent=True) or {}
    pmid = str(data.get('pmid') or '').strip()
    if not re.fullmatch(r"\d{1,12}", pmid):
        return _json_response({"error": "A valid PMID is required"}, status=400)
    reporter_hash = _reporter_identity()
    if reporter_hash is None:
        return _json_response({
            "error": "Your review session is missing or invalid. Refresh the page and try again."
        }, status=428)
    try:
        disease, exposure, outcome = _review_request_context(data)
    except ValueError as exc:
        return _json_response({"error": str(exc)}, status=400)
    context_key = build_context_key(disease, exposure, outcome)
    study_data = find_review_study(
        pmid, disease, exposure, outcome
    )
    if not study_data:
        return _json_response({"error": "The article is not in this saved evidence set"}, status=404)

    should_notify = False
    notification_event_id = None
    notification_pending = False

    try:
        with locked_verifications() as verifications:
            entry = _verification_entry(verifications, pmid)
            context = _verification_context(entry, context_key)
            reports = context.setdefault("exclusion_reports", [])
            if not isinstance(reports, list):
                reports = []
                context["exclusion_reports"] = reports

            already_flagged = any(
                report.get("reporter_hash") == reporter_hash for report in reports
            )
            if not already_flagged:
                reports.append({
                    "reporter_hash": reporter_hash,
                    "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })

            exclusion_count = len(reports)
            entry["context_exclusions"][context_key] = exclusion_count

            notifications = context["notifications"]
            notification_state = notifications.setdefault("exclusion_flags", {})
            if not isinstance(notification_state, dict):
                notification_state = {}
                notifications["exclusion_flags"] = notification_state
            notification_already_sent = bool(notification_state.get("sent_at"))
            if len(reports) >= 2 and not notification_already_sent:
                notification_event_id = hashlib.sha256(
                    f"exclude|{pmid}|{context_key}".encode("utf-8")
                ).hexdigest()
                should_notify = _claim_notification(
                    notification_state, notification_event_id
                )
                notification_pending = not should_notify
    except Exception as exc:
        log_event(f"[MetaBreath] Exclusion flag write failed for PMID {pmid}: {exc}")
        return _json_response({
            "success": False,
            "error": "The flag could not be saved. Please try again.",
        }, status=500)

    notification_sent = False
    notification_error_code = None
    if should_notify and notification_event_id:
        notification_sent, transport_error = send_developer_notification(
            "exclusion_flags", exposure, disease, outcome, pmid, study_data
        )
        notification_error_code = None if notification_sent else "email_unavailable"
        try:
            with locked_verifications() as verifications:
                entry = _verification_entry(verifications, pmid)
                context = _verification_context(entry, context_key)
                notifications = context["notifications"]
                notification_state = notifications.setdefault("exclusion_flags", {})
                _finish_notification(
                    notification_state, notification_event_id,
                    notification_sent, transport_error,
                )
                if notification_sent:
                    # Retain the historical marker for readers during a rolling
                    # deployment while the nested state becomes canonical.
                    notifications["exclusion_flags_sent_at"] = notification_state["sent_at"]
        except Exception as exc:
            log_event(
                f"[MetaBreath] Could not persist exclusion email result for PMID {pmid}: {exc}"
            )
            notification_pending = True

    return _json_response({
        "success": True,
        "pmid": pmid,
        "context_key": context_key,
        "exclusions": exclusion_count,
        "already_flagged": already_flagged,
        "review_requested": exclusion_count >= 2,
        "notification_sent": notification_sent,
        "notification_already_sent": notification_already_sent,
        "notification_pending": notification_pending,
        "notification_error_code": notification_error_code,
        "results_changed": False,
    })

@app.route('/reanalyze', methods=['POST'])
def reanalyze():
    data = request.json or {}
    studies = data.get('studies', [])
    scopes = get_scope_config()
    major_key = get_major_scope_key(data.get('disease', DEFAULT_DISEASE), scopes)
    if not major_key:
        return jsonify({"error": "Unknown respiratory system cancer scope."}), 400
    if str(data.get('subcategory') or '').strip():
        return jsonify({"error": "Cancer subcategories are not supported in MetaBreath."}), 400
    if str(data.get('outcome', 'Incidence')).strip().casefold() != "incidence":
        return jsonify({"error": "MetaBreath supports respiratory system cancer incidence only."}), 400
    disease = scopes[major_key]['disease']
    exposure = data.get('exposure', 'Custom Exposure')
    saved = load_json(get_cache_path(disease, exposure, 'Incidence', True, False), {})
    saved['studies'] = adapt_trusted_source_rows(saved.get('studies', []), BASE_DIR, exposure)
    try:
        studies = provisional_ui_runtime.bind_submitted_rows(
            studies, saved, BASE_DIR, subexposure_mode(), smoking_status=smoking_selection(summary=False),
            ethnicity=ethnicity_selection(), gender=gender_selection())
        studies = gender_policy.annotate_rows(ethnicity_policy.annotate_rows(studies))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 409

    quality_filter = data.get('quality_filter', 'Moderate+')

    if quality_filter == 'Moderate+':
        studies = [
            study for study in studies
            if str(study.get('Quality Score') or '').strip().lower() in {'good', 'moderate'}
        ]

    studies = [
        study for study in studies
        if meta_analysis.is_eligible_effect_type(study.get('Effect Type'))
    ]

    if not studies:
        return jsonify({"error": "No studies meet the selected analysis criteria."}), 400

    # Convert list of dicts to DataFrame
    studies = measurement_rows(studies, data, exposure)
    studies = quality_request_rows(studies, data, exposure)
    if not studies:
        return jsonify({"error": "No studies meet the selected analysis criteria."}), 400
    df = pd.DataFrame(studies)

    # Ensure numeric columns are floats
    numeric_cols = ['Effect Size', 'Lower CI', 'Upper CI', 'SE']
    for col in numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors='coerce')

    import hashlib
    projection_id = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]
    plot_namespace = 'subexposures/' + subexposure_mode() + '/interactive/' + projection_id
    result = meta_analysis.perform_meta_analysis(
        df, disease, exposure, outcome="Incidence",
        exclude_meta=data.get('exclude_meta', False),
        plot_root=os.path.join(BASE_DIR, 'static', plot_namespace),
    )
    if isinstance(result, dict):
        for field in ['plot_url','funnel_plot_url','baujat_plot_url']:
            if result.get(field):result[field]=str(result[field]).replace('static/', 'static/' + plot_namespace + '/', 1)
    result = dietary_policy.apply_record(result, exposure)
    if isinstance(result, dict) and isinstance(result.get("studies"), list):
        result["studies"] = [dietary_policy.apply_row(row, exposure) for row in result["studies"]]
        for study in result['studies']:
            study['smoking_status_group'] = smoking_policy.status_for_row(study)
    result['smoking_status'] = smoking_selection(summary=False)
    result['smoking_status_label'] = smoking_policy.SELECTION_LABELS[result['smoking_status']]
    result['ethnicity'] = ethnicity_selection()
    result['gender'] = gender_selection()
    return jsonify(sanitize_data(result))

def get_last_updated_time():
    """Find the latest modification time of any file in CACHE_DIR as a Unix timestamp."""
    latest_time = 0.0
    if os.path.exists(active_cache_dir()):
        for root, dirs, files in os.walk(active_cache_dir()):
            for file in files:
                if file.endswith('.json'):
                    fp = os.path.join(root, file)
                    try:
                        mtime = os.path.getmtime(fp)
                        if mtime > latest_time:
                            latest_time = mtime
                    except Exception:
                        pass
    return latest_time if latest_time > 0 else None


def saved_results_inventory():
    """Return saved, usable combined results grouped by respiratory scope.

    The UI must advertise the same cache that ``/analyze`` will open.  Inspect
    the core variant first (using the all-terms variant when core is absent),
    validate its lineage and context metadata, and expose canonical display
    labels rather than relying on fuzzy directory-name matching in the browser.
    """
    scopes = get_scope_config()
    by_scope = {scope_key: set() for scope_key in scopes}
    exposure_slugs = set()
    latest_time = 0.0

    exposure_entries = []
    for cache_root, new_scope in (
        (active_cache_dir(), False),
        (active_nonmalignant_cache_dir(), True),
        *([] if reviewed_release.VERSION in active_nonmalignant_cache_dir() else
          [(os.path.join(active_nonmalignant_dir(), 'Cached_results'), True)]),
    ):
        try:
            exposure_entries.extend((entry, new_scope) for entry in
                                    sorted(os.scandir(cache_root), key=lambda entry: entry.name))
        except OSError:
            continue

    for exposure_entry, new_scope in exposure_entries:
        if not exposure_entry.is_dir():
            continue
        exposure_slug = exposure_entry.name
        for scope_key in scopes:
            if is_new_disease(scopes[scope_key]['disease']) != new_scope:
                continue
            filenames = (
                f"{scope_key}_incidence_true_core.json",
                f"{scope_key}_incidence_true_all.json",
            )
            cache_path = next(
                (
                    os.path.join(exposure_entry.path, filename)
                    for filename in filenames
                    if os.path.isfile(os.path.join(exposure_entry.path, filename))
                ),
                None,
            )
            if not cache_path:
                continue

            payload = load_json(cache_path, {})
            if not isinstance(payload, dict) or payload.get("canonical_track") != "combined":
                continue
            if get_major_scope_key(payload.get("cancer") or payload.get("disease"), scopes) != scope_key:
                continue
            if str(payload.get("outcome") or "").strip().casefold() != "incidence":
                continue
            studies = payload.get("studies")
            if not isinstance(studies, list) or not studies:
                continue

            exposure = str(payload.get("exposure") or "").strip()
            if not exposure or safe_path_component(exposure) != exposure_slug:
                continue

            by_scope[scope_key].add(exposure)
            exposure_slugs.add(exposure_slug)
            try:
                latest_time = max(latest_time, os.path.getmtime(cache_path))
            except OSError:
                pass

    return (
        sorted(exposure_slugs),
        {
            scope_key: sorted(exposures, key=str.casefold)
            for scope_key, exposures in by_scope.items()
        },
        latest_time if latest_time > 0 else None,
    )

@app.route('/api/config')
def get_config():
    """Return the exact saved-result availability used by the read-only UI."""
    exposures, exposures_by_scope, last_updated = saved_results_inventory()
    return jsonify({
        "read_only": READ_ONLY_MODE,
        # Retain the flat slug list for older clients while new clients use the
        # disease-scoped canonical labels below.
        "cached_exposures": exposures,
        "cached_exposures_by_scope": exposures_by_scope,
        "last_updated": last_updated,
    })

@app.route('/api/exposures')
def get_ui_exposures():
    """Return the collision-deduped current/additional UI catalog."""
    return jsonify(
        build_ui_exposure_catalog(
            CURRENT_EXPOSURES_FILE,
            (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE),
            EXPOSURE_HIERARCHY_FILE,
        )
    )


@app.route('/api/synonyms')
def get_synonyms():
    """Return bounded UI aliases without merging colliding vocabularies."""
    synonyms = build_ui_synonym_catalog(
        SYNONYMS_FILE,
        CURRENT_EXPOSURES_FILE,
        (ADDITIONAL_EXPOSURES_FILE, ADDITIONAL_EXPOSURES_V2_FILE),
        EXPOSURE_HIERARCHY_FILE,
    )
    return jsonify(synonyms)

@app.route('/static/<path:filename>')
def serve_static(filename):
    return send_from_directory(STATIC_DIR, filename)



# Latest-cohort summaries are additive views over the saved release.
@app.before_request
def validate_latest_cohort_summary_mode():
    try:
        latest_cohort_mode()
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

@app.context_processor
def latest_cohort_template_context():
    return {'latest_cohort': latest_cohort_mode()}

@app.url_defaults
def latest_cohort_summary_urls(endpoint, values):
    if has_request_context() and 'summary' in endpoint:
        values['latest_cohort'] = 'yes'

def _cohort_summary_root(root):
    return os.path.join(root, 'cohort_latest') if latest_cohort_mode() and os.path.basename(root) != 'cohort_latest' else root

_all_records_active_plot_dir = active_plot_dir
def active_plot_dir(*args, **kwargs):
    return _cohort_summary_root(_all_records_active_plot_dir(*args, **kwargs))


# Every summary/download validates the registry used to generate its values.
from cohort_summary_support import validate_cohort_summary_file
_all_records_load_json = load_json
def load_json(filepath, default_val):
    payload = _all_records_load_json(filepath, default_val)
    return validate_cohort_summary_file(filepath, payload, default_val, BASE_DIR, latest_cohort_mode())

# Recompute saved evidence under request-local baseline/display settings.
from analysis_settings_backend import install_app as install_analysis_settings
install_analysis_settings(app, meta_analysis, __file__)

from sample_size_summary import install_app as install_sample_size_summary
install_sample_size_summary(app, globals())

if __name__ == '__main__':
    # Keep local apps on separate ports; preserve PORT for hosted deployments.
    port = int(os.environ.get('PORT', 5000))
    host = '0.0.0.0' if 'PORT' in os.environ else '127.0.0.1'
    print(f'Starting MetaBreath. Open http://127.0.0.1:{port}', flush=True)
    # Disable the reloader so that mid-analysis .pyc file generation in stdlib (like xml.sax) doesn't restart the server
    app.run(host=host, port=port, debug=False, use_reloader=False)
