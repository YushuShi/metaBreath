"""Build or check the unfiltered website summaries from the active local releases.

Run python scripts/build_default_summaries.py after updating the evidence or
pooling policy. Add --check to validate all defaults without fitting any models.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import smoking_status_summary as summaries


def build_scope(cache_root, scratch, disease, mode, *, check=False):
    if not Path(cache_root).is_dir():
        raise FileNotFoundError(cache_root)
    folder, manifest = summaries.ensure_view(
        cache_root, scratch, disease, 'all', mode, defaults='require' if check else 'ignore')
    scope = manifest['scopes'][summaries.plots.safe_component(disease)]
    target = summaries._default_path(disease, mode)
    if not check:
        payload = {
            'disease': disease,
            'include_subexposures': mode,
            'source_digest': manifest['source_digest'],
            'datasets': json.loads((folder / 'summary_rows.json').read_text(encoding='utf-8')),
        }
        if 'evidence_coverage' in scope:
            payload['evidence_coverage'] = scope['evidence_coverage']
        payload['sha256'] = summaries._checksum(payload)
        summaries._write_json(target, payload, compact=True)
    counts = [scope['workbooks'][key]['exposure_count'] for key in ('combined', 'dietary')]
    print(f'{mode}/{disease}  {counts[0]} combined, {counts[1]} dietary', flush=True)
    return target


def main():
    import app as web

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--mode', choices=['yes', 'no'], help='By default, build both modes.')
    args = parser.parse_args()
    with TemporaryDirectory(prefix='metabreath-summaries-') as scratch:
        for mode in ([args.mode] if args.mode else ['yes', 'no']):
            with web.app.test_request_context(f'/summary?include_subexposures={mode}'):
                cancer = Path(web.active_cache_dir())
                nonmalignant = Path(web.active_nonmalignant_cache_dir())
                for scope in web.get_scope_config().values():
                    disease = scope['disease']
                    source = nonmalignant if web.is_new_disease(disease) else cancer
                    build_scope(source, scratch, disease, mode, check=args.check)


if __name__ == '__main__':
    main()
