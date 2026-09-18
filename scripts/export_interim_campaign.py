"""Export a validated covered subset while keeping full-publication guards intact."""
from __future__ import annotations
import csv
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from scripts import run_nonmalignant_extension as campaign


def export(run, namespace):
    run=Path(run)
    if not re.fullmatch(re.escape(campaign.RUN_NAME)+r'_interim_[a-z0-9_\-]+',namespace):
        raise ValueError('Interim assets require a distinct campaign namespace')
    coverage=campaign.read(run/'coverage_manifest.json',{})
    projection=campaign.read(run/'projection_receipt.json',{})
    if (coverage.get('publication_allowed') is not False or coverage.get('campaign_complete') is not False
            or projection.get('native_validation_passed') is not True or projection.get('coverage')!=coverage):
        raise RuntimeError('Interim export lacks a native-validated incomplete-coverage projection')
    monthly,comparison,engine,is_gut=campaign.configure_campaign(run,campaign.DEFAULT_END)
    if is_gut:raise RuntimeError('This exporter is scoped to metaBreath')
    for stage in ('r1','r2','r3','validation-r2','validation-r3','reconcile'):
        campaign.verify_stage_receipt(run,stage)
        campaign.validate_completed_stage(run,stage,monthly,comparison,engine,False)
    for name,digest in coverage['source_sha256'].items():
        if campaign.file_hash(run/'source_snapshot'/name)!=digest:
            raise RuntimeError('Projection source snapshot changed')
    target=campaign.ROOT/'combined'/namespace
    if target.exists():raise RuntimeError('Refusing to overwrite an existing interim asset bundle')
    report=campaign.export_reconciled_assets(run,engine,namespace)
    report.update(status='interim',screening_complete=False,coverage=coverage,namespace=namespace)
    campaign.write(run/'publication_report.json',report)
    campaign.write(run/'interim_asset_report.json',report,immutable=True)
    visible_coverage={'status':'screening_incomplete','count_scope':'original campaign article-exposure-disease records',
        'original_contexts':coverage['original_contexts'],'reviewed_contexts':coverage['covered_contexts'],
        'held_contexts':coverage['held_contexts'],'held_contexts_are_scientific_exclusions':False,
        'errors_url':'/nonmalignant-review/operational_errors.csv','human_review_url':'/nonmalignant-review/human_review.csv'}
    for path in target.rglob('*.json'):
        cache=campaign.read(path)
        cache['screening_coverage']=visible_coverage
        campaign.write(path,cache)
    for mode in ('yes','no'):
        base=target/'subexposure_views'/mode
        campaign.write(base/'Cached_results/_subexposure_manifest.json',{
            'canonical_track':'combined','include_subexposures':mode,'screening_coverage':visible_coverage})
        subprocess.run([sys.executable,str(campaign.ROOT/'scripts/build_summary_plots.py'),
            '--cache-root',str(base/'Cached_results'),'--plot-root',str(base/'Plot')],check=True)
        manifest_path=base/'Plot/summary_manifest.json'
        summary=campaign.read(manifest_path)
        summary['screening_coverage']=visible_coverage
        campaign.write(manifest_path,summary)
    review_dir=target/'review';review_dir.mkdir(parents=True)
    errors=[];human=[]
    duplicate_audit=campaign.read(campaign.ROOT/'outputs/local_completion_2026-09-14/metaBreath_duplicate_response_audit.json',{})
    duplicate_rows={row['context_id']:row for row in duplicate_audit.get('contexts',[])}
    error_details={}
    for filename in ('metaBreath_operational_errors.csv','metaBreath_source_holds.csv'):
        path=campaign.ROOT/'outputs/local_completion_2026-09-14'/filename
        if path.exists():
            with path.open(encoding='utf-8-sig',newline='') as handle:
                error_details.update({row['context_id']:row for row in csv.DictReader(handle)})
    for cid,hold in coverage['holds'].items():
        parts=cid.split('|',2)
        row={'context_id':cid,'pmid':parts[0],'exposure':parts[1],'disease':parts[2],
             'stage':hold.get('stage',''), 'reason':hold['reason'],'source_path':coverage['original_source_directory'],
             'human_decision':'','reviewer':'','comment':''}
        if cid in error_details:
            row.update(error_details[cid],coverage_hold_reason=hold['reason'])
        if 'competing' in hold['reason'].lower() and cid in duplicate_rows:
            audited=duplicate_rows[cid]
            versions=sorted(audited['sources'],key=lambda item:item['received_at'])
            for label,version in [('earlier',versions[0]),('later',versions[-1])]:
                result=version['row']
                row.update({label+'_source':version['path'],label+'_eligibility':result.get('eligibility'),
                    label+'_jbi_percent':(result.get('jbi') or {}).get('score_percent'),
                    label+'_extraction_json':json.dumps(result.get('extraction'),ensure_ascii=False,separators=(',',':'))})
            row['differences_json']=json.dumps(audited['differences'],ensure_ascii=False,separators=(',',':'))
        (human if 'competing' in hold['reason'].lower() else errors).append(row)
    native_human=run/'reconciliation/human_review.csv'
    if native_human.exists():
        with native_human.open(encoding='utf-8-sig',newline='') as handle:
            human.extend(csv.DictReader(handle))
    for filename,rows in [('operational_errors.csv',errors),('human_review.csv',human)]:
        fields=list(dict.fromkeys(['context_id','pmid','exposure','disease','stage','reason','source_path',
                                  'human_decision','reviewer','comment']+[key for row in rows for key in row]))
        with (review_dir/filename).open('w',encoding='utf-8-sig',newline='') as handle:
            writer=csv.DictWriter(handle,fieldnames=fields);writer.writeheader()
            for row in rows:
                writer.writerow({k:("'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v)
                                 for k,v in row.items()})
    manifest={'schema_version':1,'namespace':namespace,'campaign':campaign.RUN_NAME,
        'screening_complete':False,'native_subset_validated':True,
        'original_contexts':coverage['original_contexts'],'covered_contexts':coverage['covered_contexts'],
        'held_contexts':coverage['held_contexts'],'coverage':coverage,
        'projection_directory':str(run.resolve()),'projection_receipt_sha256':campaign.file_hash(run/'projection_receipt.json'),
        'reconciliation_packet_digest':campaign.read(run/'reconciliation/combined_final_screening.json')['packet_digest'],
        'primary_track':'chatgpt','validation_track':'claude_gemini','adjudicator':'gpt-6-astra',
        'authoritative_review_directory':str(run/'reconciliation'),
        'superseded_native_placeholders':['discrepancies.json','validation_status.json'],
        'review_files':['operational_errors.csv','human_review.csv'],'human_review_rows':len(human),
        'files_sha256':{str(path.relative_to(campaign.ROOT)):campaign.file_hash(path)
            for base in (target,campaign.ROOT/'static'/namespace) for path in base.rglob('*') if path.is_file()}}
    campaign.write(target/'interim_manifest.json',manifest,immutable=True)
    return target/'interim_manifest.json'


def activate(manifest_path):
    """Publish the active-view pointer only after every generated file verifies."""
    manifest_path=Path(manifest_path)
    manifest=campaign.read(manifest_path)
    if (manifest.get('schema_version') != 1 or manifest.get('campaign') != campaign.RUN_NAME
            or not re.fullmatch(re.escape(campaign.RUN_NAME)+r'_interim_[a-z0-9_\-]+',str(manifest.get('namespace','')))):
        raise ValueError('Interim manifest schema/campaign/namespace differs')
    counts=[manifest.get(key) for key in ('original_contexts','covered_contexts','held_contexts')]
    if (any(type(value) is not int or value < 1 for value in counts)
            or counts[1]+counts[2] != counts[0]):
        raise ValueError('Interim coverage counts do not preserve the original denominator')
    expected=campaign.ROOT/'combined'/manifest['namespace']/'interim_manifest.json'
    if manifest_path.resolve()!=expected.resolve():raise ValueError('Interim manifest location differs')
    if manifest.get('native_subset_validated') is not True or manifest.get('screening_complete') is not False:
        raise ValueError('Interim manifest lacks validated incomplete coverage')
    for name,digest in manifest['files_sha256'].items():
        relative=Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Interim asset path is not confined')
        path=(campaign.ROOT/relative).resolve()
        if not any(path.is_relative_to((campaign.ROOT/folder/manifest['namespace']).resolve())
                   for folder in ('combined','static')):
            raise ValueError('Interim asset lies outside its isolated namespace')
        if campaign.file_hash(path)!=digest:raise RuntimeError('Interim asset changed: '+name)
    pointer={'namespace':manifest['namespace'],'manifest_sha256':campaign.file_hash(manifest_path)}
    campaign.write(campaign.ROOT/'combined/nonmalignant_active_view.json',pointer)
    return pointer
