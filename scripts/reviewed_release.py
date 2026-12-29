"""Resolve the dated, reviewed evidence only for the corresponding base releases."""
from functools import lru_cache
from pathlib import Path
import json
import hashlib

VERSION = 'reviewed_2026_12_28'
ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / 'combined' / VERSION
MANIFEST = RELEASE / 'manifest.json'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(maxsize=4)
def _checked(path, stamp, size):
    data = json.loads(path.read_text())
    if data.get('release') != VERSION:
        raise ValueError('Incorrect reviewed evidence generation.')
    return data


@lru_cache(maxsize=8)
def _base_digest(path, stamp, size):
    return sha(path)


def cache_root(base, mode):
    """Preserve fixture roots and historical campaigns, including their coverage metadata."""
    base = Path(base).resolve()
    original = base / 'subexposure_views' / mode / 'Cached_results'
    if base.parent != RELEASE.parent or not MANIFEST.is_file():
        return original
    stat = MANIFEST.stat()
    entry = _checked(MANIFEST, stat.st_mtime_ns, stat.st_size)['bases'].get(base.name)
    if not entry:
        return original
    # A later monthly screening generation must not be hidden by this view.
    source = base / ('manifest.json' if entry['scope']=='cancer' else 'interim_manifest.json')
    info = source.stat()
    if _base_digest(source, info.st_mtime_ns, info.st_size) != entry['sha256']:
        return original
    candidate = RELEASE / entry['scope'] / 'subexposure_views' / mode / 'Cached_results'
    if not candidate.is_dir():
        raise RuntimeError('Missing reviewed evidence directory.')
    return candidate


def coverage_source(cache):
    cache = Path(cache)
    if cache.is_relative_to(RELEASE):
        data = json.loads(MANIFEST.read_text())
        for name, record in data['bases'].items():
            if record['scope'] == 'respiratory':
                return RELEASE.parent / name / 'subexposure_views' / cache.parent.name
    return cache.parent
