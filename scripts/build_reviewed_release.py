"""Project the December decisions over the preserved cancer and interim evidence.

Run python -m scripts.build_reviewed_release, then build_default_summaries.py.
Only the compact, reviewed decisions are needed. No network or screening calls.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.reviewed_release import ROOT, RELEASE, MANIFEST, VERSION, sha
from scripts.subexposure_policy import key, project_rows


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)+'\n').encode()


def decisions():
    contexts, inputs = {}, {}
    for source in ('manual', 'r3'):
        f = ROOT / 'data/december_review' / (source + '.json')
        inputs[str(f.relative_to(ROOT))] = sha(f)
        for record in json.loads(f.read_text())['contexts'].values():
            label = (record['disease'], key(record['exposure']), str(record['pmid']))
            if label in contexts or record['status'] not in ('include','exclude','display_only'):
                raise ValueError(f'Conflicting or incomplete decision {label}')
            if (record['status']=='exclude') != (not record['rows']):
                raise ValueError(f'Unexpected row count {label}')
            contexts[label] = record
    return contexts, inputs


def public_row(row):
    # Keep the original source digests in the public view. Retrieval paths
    # belong to the archived screening environment alone.
    extraction = row.get('combined_source_extraction') or {}
    provenance = extraction.get('astra_fulltext_provenance') or {}
    (provenance.get('source') or {}).pop('text_path', None)
    (row.get('manual_review') or {}).pop('source_file', None)
    for receipt in (row.get('reconciliation') or {}).get('receipts') or []:
        receipt.pop('path', None)
    return row


def packets(base, scope, contexts, hierarchy):
    from scripts.analysis_evidence import prepare_row
    sources, templates = defaultdict(dict), {}
    original = base / 'subexposure_views/no/Cached_results'
    for f in sorted(original.glob('*/*_incidence_true_all.json')):
        payload = json.loads(f.read_text())
        target, disease = payload['exposure'], payload['disease']
        if payload.get('canonical_track') != 'combined' or key(target) != f.parent.name:
            raise ValueError(f'Unexpected base cache {f}')
        templates[disease] = payload
        rows = sources[disease][target] = []
        for row in payload['studies']:
            if key(row.get('Direct Exposure') or target) != key(target):
                raise ValueError(f'Non-direct record in {f}')
            if (disease, key(target), str(row['PMID'])) in contexts:
                continue
            # These presentation flags are regenerated below for both views.
            for name in ('subexposure_projection_id','subexposure_pooling_selected','subexposure_pooling_reason'):
                row.pop(name, None)
            rows.append(public_row(prepare_row(row)))
    for (disease, exposure, pmid), decision in contexts.items():
        if disease not in sources or decision['status']=='exclude':
            continue
        name = next((n for n in sources[disease] if key(n)==exposure), decision['exposure'])
        rows = sources[disease].setdefault(name, [])
        for row in decision['rows']:
            if (str(row['PMID']) != pmid or key(row.get('Direct Exposure') or name) != exposure
                    or row.get('requires_key_review')):
                raise ValueError(f'Invalid replacement {decision["exposure"]} {pmid}')
            rows.append(prepare_row({**row, 'review_release': VERSION}))
    for disease, inputs in sorted(sources.items()):
        for target in sorted(inputs):
            for mode in ('no','yes'):
                rows = project_rows(inputs, target, hierarchy, mode)
                if not rows:
                    continue
                if any(r.get('requires_key_review') for r in rows):
                    raise ValueError(f'Unresolved evidence for {target} {disease}')
                packet = dict(canonical_track='combined', disease=disease, cancer=disease,
                              exposure=target, outcome='Incidence', endpoint='Incidence',
                              include_subexposures=mode, review_release=VERSION,
                              review_digest=sha256(encode(rows)).hexdigest(), studies=rows,
                              requires_key_review=False, headline=None, summary_html=None,
                              plot_url=None, funnel_plot_url=None, baujat_plot_url=None,
                              subexposure_projection=dict(mode=mode, table_rows=len(rows),
                                  pooling_rows=sum(r['subexposure_pooling_selected'] for r in rows)))
                if scope=='respiratory':
                    for name in ('combined_reconciliation','screening_coverage'):
                        packet[name] = templates[disease][name]
                yield scope, mode, packet


def write_packet(item):
    from scripts.build_summary_plots import summarize_cache
    scope, mode, packet = item
    folder = RELEASE / scope / 'subexposure_views' / mode / 'Cached_results' / key(packet['exposure'])
    folder.mkdir(exist_ok=True, parents=True)
    disease = packet['disease']
    name = key(disease) + '_incidence_'
    with TemporaryDirectory() as tmp:
        p = Path(tmp) / 'candidate.json'
        p.write_bytes(encode(packet))
        stats = summarize_cache(p, disease, folder.name, False)
    if stats:
        packet['headline'] = {field: stats[source] for field, source in (
            ('pooled_es','Pooled RR'),('ci_low','lower CI RR'),('ci_upp','upper CI RR'),
            ('pi_low','lower PI RR'),('pi_upp','upper PI RR'),('i2','I^2 (%)'),
            ('eggers_p','eggers p-value'),('n_studies','number studies'))}
    projection = packet['subexposure_projection']
    projection['candidate_rows'] = projection.pop('pooling_rows')
    projection['pooling_rows'] = stats['number studies'] if stats else 0
    raw = encode(packet)
    if any(token in raw for token in (b'/Users/', b'OneDrive', b'file://', b'/private/tmp/')):
        raise ValueError(f'Local path in reviewed evidence for {disease} / {folder.name}')
    paths = {}
    for flag in (['true','false'] if scope=='respiratory' else ['true']):
        for tail in ('all','core'):
            path = folder / (name + flag + '_' + tail + '.json')
            path.write_bytes(raw)
            paths[str(path.relative_to(RELEASE))] = sha256(raw).hexdigest()
    return paths, scope+'/'+mode, len(packet['studies']), int(bool(stats))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--workers', type=int, default=3)
    args = parser.parse_args()
    contexts, inputs = decisions()
    for f in ['data/exposure_hierarchy.json','data/cohort_fulltext.json','data/cohort_registry.json']:
        inputs[f] = sha(ROOT/f)
    hierarchy = json.loads((ROOT/'data/exposure_hierarchy.json').read_text())
    pointer = json.loads((ROOT/'combined/nonmalignant_active_view.json').read_text())
    bases = {'provisional_ui': {'scope': 'cancer', 'sha256': sha(ROOT/'combined/provisional_ui/manifest.json')},
             pointer['namespace']: {'scope':'respiratory','sha256':pointer['manifest_sha256']}}
    if sha(ROOT/'combined'/pointer['namespace']/'interim_manifest.json') != pointer['manifest_sha256']:
        raise ValueError('Interim evidence manifest changed')
    base_manifest = dict(release=VERSION, date='2026-12-28', bases=bases, inputs=inputs,
                         articles=len({k[2] for k in contexts}), decisions=Counter(r['status'] for r in contexts.values()))
    if args.check:
        m = json.loads(MANIFEST.read_text())
        if not all(m[k] == v for k,v in base_manifest.items()):
            raise ValueError('Changed evidence inputs')
        files = {str(p.relative_to(RELEASE)):sha(p) for p in RELEASE.glob('*/subexposure_views/*/Cached_results/*/*.json')}
        if files != m['files']:
            raise ValueError('Reviewed cache inventory differs')
        print('Verified',len(files),'files',m['counts'])
        return
    jobs = (item for name, entry in bases.items()
            for item in packets(ROOT/'combined'/name,entry['scope'],contexts,hierarchy))
    counts, files = defaultdict(Counter), {}
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for paths, section, rows, pooled in pool.map(write_packet,jobs):
            if set(paths) & files.keys():
                raise ValueError('Duplicate reviewed packet')
            files.update(paths)
            counts[section].update(exposures=1, table_rows=rows, with_estimate=pooled)
    stale = [p for p in RELEASE.glob('*/subexposure_views/*/Cached_results/*/*.json')
             if str(p.relative_to(RELEASE)) not in files]
    if stale:
        raise ValueError(f'Superseded cache files, inspect before publishing: {stale}')
    MANIFEST.write_text(json.dumps(dict(**base_manifest,counts=counts,files=files),
                                   sort_keys=True, indent=2)+'\n')
    print(counts)


if __name__ == '__main__':
    main()
