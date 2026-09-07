#!/usr/bin/env python3
"""Materialize user adjudications without modifying any machine screening packet.

The source CSV is retained verbatim in the workspace report. Human corrections
are a separate effective layer; neither API completion nor a new JBI assessment
is implied. Run with the repository's ordinary Python environment.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import dual_screening as ds, monthly_evidence_update as monthly
from scripts.screening_contract import normalize_and_apply_inversion
import meta_analysis
import pandas as pd

AUDIT = ROOT / 'data/manual_review_2026-09-05'
INPUT = ROOT.parent / 'screening_status_reports/manual_review_2026-09-05/user_review_input.csv'
SHA = 'f04975e07995d84acf5afb7b0b666fbdb043535772296b159380ebfe2dd4e7bf'
STAMP = datetime.now(timezone.utc).isoformat()
MAIN = 'all_history_through_2026-08-29'
SUPP = 'vitamin_b6_plp_diet_v2_all_history_through_2026-08-29'
CG = ROOT / 'data/claude_gemini_screening' / MAIN

def read(p):
    return json.loads(p.read_text())

def write(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(monthly.json_compatible(data), indent=2, ensure_ascii=False, allow_nan=False) + '\n')

backups = []
def backup(p):
    target = AUDIT / 'before' / p.relative_to(ROOT)
    if p.exists():
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(p.read_bytes())
        backups.append({'path': str(p.relative_to(ROOT)), 'before_sha256': hashlib.sha256(target.read_bytes()).hexdigest()})
    return target

def source_evidence(note, url, location='User manual review results column'):
    return {'excerpt': note, 'source': 'human_manual_review', 'url': url, 'location': location}

def revise_extraction(base, values, note, pmid, comparison=None):
    e = copy.deepcopy(base or {})
    for k in list(e):
        if k.startswith(('estimate_', 'ci_wald_', 'p_value_wald_', 'inversion_', 'source_r2_')):
            e.pop(k, None)
    e.update(values)
    e.update(additional_records=[], needs_inversion=False, inversion_applied=False)
    e['p_value'] = values.get('p_value')
    e['p_value_relation'] = values.get('p_value_relation')
    e['p_value_method'] = e['p_source_ci_role'] = None
    e['ci_method'] = e['ci_source_p_value'] = e['ci_source_p_value_role'] = None
    if comparison:
        e.update(comparison)
    e.setdefault('comparison_direction', 'higher_vs_lower')
    ev = source_evidence(note, f'https://pubmed.ncbi.nlm.nih.gov/{pmid}/')
    evidence = copy.deepcopy(e.get('evidence') or {})
    for field in ('sample_size', 'cases', 'effect_size', 'confidence_interval', 'design', 'comparison'):
        evidence[field] = ev
    evidence['p_value'] = ev if values.get('p_value') is not None else None
    e['evidence'] = evidence
    if e.get('effect_size') is not None:
        # CI-derived uncertainty is labelled, not represented as a reported P.
        if e.get('p_value') is None:
            e['p_value'] = ds.wald_p_value_from_ratio_ci(e['effect_size'],e['ci_lower'],e['ci_upper'],e['effect_type'])
            e['p_value_method'] = ds.WALD_P_VALUE_METHOD
            e['p_source_ci_role'] = 'approximately_log_symmetric_95_percent_target_effect'
        e['standard_error'] = (math.log(e['ci_upper'])-math.log(e['ci_lower']))/(2*ds.WALD_95_Z)
    else:
        e['standard_error'] = None
    e = normalize_and_apply_inversion(e)
    assert ds.validate_wald_derivation_binding(e)
    return e

def effective_base(second_path, full_path=None):
    second = read(second_path)
    rows = {r['context_id']: copy.deepcopy(r) for r in second['results']}
    if full_path and full_path.exists():
        full = read(full_path)
        full_rows = full.get('results_by_context') or {r['context_id']: r for r in full.get('results', [])}
        rows.update(copy.deepcopy(full_rows))
    return rows

def main():
    assert hashlib.sha256(INPUT.read_bytes()).hexdigest() == SHA
    manual = [r for r in csv.DictReader(INPUT.open(encoding='utf-8-sig')) if r['repository'] == 'metaBreath']
    originals = {}
    rows_by_track = {}
    for batch in (MAIN, SUPP):
        run = ROOT/'data/monthly_updates'/batch
        rows_by_track[batch] = effective_base(run/'second_screen.json', run/'chatgpt_full_text_review_partial_with_unresolved.json')
        originals.update(rows_by_track[batch])
    rows_by_track['claude_gemini'] = effective_base(CG/'claude_r2_results.json', CG/'gemini_r3_results.json')
    historical_path=ROOT/'data/monthly_updates/all_history_through_2026-07-31/chatgpt_final_screening.json'
    historical={r['context_id']:r for r in read(historical_path)['results']}
    changes = []
    edits = []
    for r in manual:
        cid, pmid = r['context_id'], r['pmid']
        e = json.loads(r['r2_extraction_json'])
        v, comp, status, caveat = {}, None, 'applied', ''
        if pmid == '19141639':
            v = dict(effect_type='OR',effect_size=1.7,ci_lower=1.4,ci_upper=2.1,cases=2101,total_n=4221,design='population-based case-control study',analysis_cases=1903,analysis_total_n=3976,sample_size_scope='enrolled study population; dietary analytic subset separately retained')
        elif pmid == '19158208':
            v = dict(total_n=38408,design='prospective cohort study',effect_type=None,effect_size=None,ci_lower=None,ci_upper=None)
            status='excluded_by_human'
            caveat='Submitted RR is total invasive cancer (PMC2667658 Table 2), not lung cancer. User explicitly clarified: Exclude both lung-cancer entries. Submitted values remain in provenance.'
        elif pmid == '19369370':
            v = dict(effect_type='HR',effect_size=1.23,ci_lower=1.10,ci_upper=1.37,total_n=278380,cases=4089,gender='Male',design='prospective cohort study',unit='g/1000 kcal',scale='sex-specific quintiles',adjusted_model='Table 2 multivariable Cox regression')
            comp=dict(comparison_type='quintile 5 versus quintile 1',comparison_direction='higher_vs_lower',comparison_group='>18.2 g/1000 kcal',reference_group='<=4.0 g/1000 kcal')
        elif pmid == '25416035':
            v=dict(effect_type='OR',effect_size=.71,ci_lower=.48,ci_upper=1.06,p_value=.09,cases=242,total_n=726,exposure_quantification='mixed vegetable oil',design='case-control study')
            comp=dict(comparison_type='upper versus lower intake third',comparison_direction='higher_vs_lower',comparison_group='upper third',reference_group='lower third')
        elif pmid == '28710831':
            v=dict(effect_type='OR',effect_size=.66,ci_lower=.54,ci_upper=.82,total_n=18207,cases=5959,design='pooled analysis of case-control studies',sample_size_scope='all head-and-neck study cases and controls; effect is laryngeal-cancer specific')
            caveat='The user-supplied 5,959 cases and 18,207 participants are whole-study head-and-neck totals, not laryngeal-only counts.'
        elif pmid == '28742456':
            status='excluded_by_human'
        elif pmid == '28829668':
            v=dict(effect_type='HR',effect_size=1.82,ci_lower=1.25,ci_upper=2.65,total_n=77118,cases=808,gender='Male',design='prospective cohort study',sample_size_scope='entire VITAL cohort; estimate is male-only',exposure_quantification='10-year average supplemental vitamin B6 >20 mg/day',unit='mg/day')
            comp=dict(comparison_type='highest dose category versus nonusers',comparison_direction='higher_vs_lower',comparison_group='>20 mg/day supplemental vitamin B6',reference_group='nonusers')
            caveat='Interpreted HR 182 as 1.82; confirmed in PMC5648175 abstract. Retained whole-cohort N as requested, explicitly scoped.'
        elif pmid == '33982106':
            v=dict(effect_type='HR',effect_size=.87,ci_lower=.77,ci_upper=.98,total_n=86090,cases=1491,design='prospective cohort study',reported_outcome='squamous cell lung cancer',sample_size_scope='whole cohort and all lung cancers; effect is squamous-cell subtype')
            caveat='Selected HR is squamous-cell lung cancer, retained as a labelled subtype in the broad lung context; not an all-lung estimate.'
        elif pmid == '38567154':
            v=dict(effect_type='OR',effect_size=2.055,ci_lower=1.656,ci_upper=2.551,total_n=948,cases=670,design='diagnostic case-control study',reported_outcome='existing lung adenocarcinoma versus benign pulmonary nodules',adjusted_model='adjusted logistic regression selected by human reviewer')
            comp=dict(comparison_type='higher versus lower plasma glycine',comparison_direction='higher_vs_lower',comparison_group='higher plasma glycine',reference_group='lower plasma glycine')
            caveat='Diagnostic case-control association, not incident risk; saved human numeric correction remains excluded from incidence pooling.'
        elif pmid == '39376792':
            value=(.89,.84,.95) if r['exposure']=='Docosahexaenoic acid' else (.88,.83,.93)
            v=dict(effect_type='HR',effect_size=value[0],ci_lower=value[1],ci_upper=value[2],total_n=249132,cases=1460,design='prospective cohort study',unit='SD',scale='continuous',gender='Mixed',exposure_subtype='human_biomarker',exposure_measurement_type='human_biospecimen',reported_outcome='Non-small cell lung cancer',adjusted_model='Table 2 Model 3: age/sex/race plus BMI, MET, TDI, smoking/drinking, diet score, fasting time, cancer family history, lipid-lowering drugs, insulin, DM and CVD')
            comp=dict(comparison_type='per 1 SD increment',comparison_direction='higher_vs_lower',comparison_group='plasma concentration 1 SD higher',reference_group='plasma concentration 1 SD lower')
            caveat='DNA interpreted as DHA, verified against PMC11457710 Table 2 Model 3. Broad lung and NSCLC contexts share one underlying estimate, never summed.'
        edits.append(dict(csv_row=r,source_csv_context_id=cid,values=v,comparison=comp,status=status,caveat=caveat))

    # Add requested fatty-acid contexts using existing article metadata/appraisal.
    template = next(ed for ed in edits if ed['csv_row']['context_id']=='39376792|Linoleic acid|Non-small cell lung cancer')
    for exposure,value in [('Monounsaturated fat (MUFA)',(1.02,.97,1.07)),('Omega-3 fatty acids',(.91,.86,.96)),('Omega-6 fatty acids',(.90,.85,.95)),('Polyunsaturated fat (PUFA)',(.89,.84,.94)),('Saturated fat (SFA)',(1.00,.95,1.06))]:
        for outcome in ['Lung and bronchus cancer','Non-small cell lung cancer']:
            ed=copy.deepcopy(template)
            ed['csv_row'].update(exposure=exposure,outcome=outcome,context_id=f'39376792|{exposure}|{outcome}')
            ed['values'].update(effect_size=value[0],ci_lower=value[1],ci_upper=value[2])
            ed['status']='added_exposure'
            edits.append(ed)

    for ed in edits:
        r=ed['csv_row'];cid=r['context_id'];pmid=r['pmid'];batch=r['screening_batch']
        provenance=dict(recorded_at=STAMP,reviewer='user',source_file=str(INPUT),source_sha256=SHA,source_column='manul review results',verbatim_note=r['manul review results'],interpretation=ed['caveat'],decision_origin='human',source_context_id=ed['source_csv_context_id'])
        for track in [batch,'claude_gemini']:
            rows=rows_by_track[track]
            old=copy.deepcopy(rows.get(cid) or (historical.get(cid) if track!='claude_gemini' else None))
            base=old or originals.get(cid) or originals['39376792|Linoleic acid|Non-small cell lung cancer']
            item=copy.deepcopy(base)
            item.update(context_id=cid,pmid=pmid,exposure=r['exposure'],cancer=r['outcome'],manual_review=provenance,decision_origin='human',human_review_status=ed['status'])
            item['original_machine_disposition']={k:(old or {}).get(k) for k in ['eligibility','final_status','reason']}
            # Preserve the existing same-article JBI exactly, and state its source.
            item['jbi_provenance']={'status':'unchanged_existing_machine_appraisal','source_context_id':base['context_id'],'source_track':track if old else batch}
            if old and cid not in rows and track!='claude_gemini':
                item['jbi_provenance']['source_file']=str(historical_path.relative_to(ROOT))
            if ed['status']=='excluded_by_human':
                code='S2-WRONG-OUTCOME' if pmid=='19158208' else 'S2-REVIEW'
                reason=ed['caveat'] if pmid=='19158208' else 'Human review: exclude pooled meta-analysis rather than count it as a primary study.'
                item.update(eligibility='EXCLUDE',final_status='EXCLUDE',full_text_status='EXCLUDE',exclusion_code=code,reason=reason,extraction=None,manual_poolable=False)
            else:
                values=copy.deepcopy(ed['values'])
                if pmid=='39376792':
                    values['exposure_quantification']='plasma '+r['exposure']+' concentration per 1 SD increment'
                e=revise_extraction(json.loads(r['r2_extraction_json']),values,r['manul review results'],pmid,ed['comparison'])
                if pmid=='19369370':
                    female=revise_extraction(e,dict(effect_type='HR',effect_size=1.,ci_lower=.87,ci_upper=1.15,total_n=189596,cases=2272,gender='Female'), 'PMC2683000 Table 2, multivariable processed meat HR: women 1.00 (0.87, 1.15), cases 2272; Table 1 N189596.',pmid,dict(comparison_type='quintile 5 versus quintile 1',comparison_direction='higher_vs_lower',comparison_group='>12.5 g/1000 kcal',reference_group='<=2.3 g/1000 kcal'))
                    e['additional_records']=[female]
                item['extraction']=e
                item.update(eligibility='INCLUDE',exclusion_code=None,reason='Human-reviewed saved result. '+ed['caveat'])
                eligible_quality=(item.get('jbi') or {}).get('grade') in {'Good','Moderate'}
                complete=all(e.get(k) is not None for k in ds.KEY_EVIDENCE_FIELDS)
                poolable=complete and eligible_quality and pmid!='38567154' and ed['status']!='pending_outcome_clarification'
                item.update(final_status='INCLUDE_META' if poolable else 'ELIGIBLE_NOT_POOLABLE',full_text_status='INCLUDE_META' if poolable else 'ELIGIBLE_NOT_POOLABLE',manual_poolable=poolable)
                if pmid=='39376792':
                    item['shared_outcome_estimate_id']=f'{pmid}|{r["exposure"]}|NSCLC|model3|perSD'
                    item['broader_outcome_projection']=r['outcome']=='Lung and bronchus cancer'
                if not poolable:
                    item['poolability_reason']=ed['caveat'] if pmid in {'19158208','38567154'} else 'Existing JBI grade or required fields do not meet current pooling contract; appraisal not changed by manual numeric review.'
            rows[cid]=item
            changes.append(dict(track=track,context_id=cid,status=ed['status'],before=old,after=copy.deepcopy(item)))

    # Article-level review exclusion must also apply to other saved contexts.
    for track,rows in rows_by_track.items():
        for cid,item in list(rows.items()):
            if item['pmid']=='28742456' and not item.get('manual_review'):
                sample=next(c['after'] for c in changes if c['track']==track and c['after']['pmid']=='28742456')
                old=copy.deepcopy(item)
                item.update(eligibility='EXCLUDE',final_status='EXCLUDE',full_text_status='EXCLUDE',exclusion_code='S2-REVIEW',reason=sample['reason'],extraction=None,manual_poolable=False,manual_review=sample['manual_review'],decision_origin='human',human_review_status='article_level_exclusion')
                changes.append(dict(track=track,context_id=cid,status='article_level_exclusion',before=old,after=copy.deepcopy(item)))

    for track,rows in rows_by_track.items():
        target = CG if track=='claude_gemini' else ROOT/'data/monthly_updates'/track
        write(target/'human_effective_results.json',dict(schema_version=1,recorded_at=STAMP,decision_layer='original machine results plus explicit user adjudications',machine_packets_unchanged=True,results=list(rows.values())))
        affected=[c for c in changes if c['track']==track]
        write(target/'human_adjudication_status.json',dict(schema_version=1,recorded_at=STAMP,machine_screening_completion_unchanged=True,human_reviewed_contexts=len(affected),pending_human_context_ids=[c['context_id'] for c in affected if c['status']=='pending_outcome_clarification'],resolved_by_human_context_ids=[c['context_id'] for c in affected if c['status']!='pending_outcome_clarification'],poolability_counts=dict(Counter(c['after']['final_status'] for c in affected))))

    # Update only directly affected app caches. Keep nonpoolable saved estimates
    # visible, but never feed them into the pooled calculation.
    grouped={}
    for change in changes:
        if change['track']=='claude_gemini':continue
        item=change['after'];key=(item['exposure'],item['cancer'])
        grouped.setdefault(key,[]).append(item)
    cache_changes=[]
    for (exposure,cancer),items in grouped.items():
        for path in monthly._canonical_cache_paths(exposure,cancer):
            before=backup(path)
            cache=read(path) if path.exists() else dict(canonical_track='chatgpt',exposure=exposure,cancer=cancer,outcome='Incidence',studies=[])
            pmids={item['pmid'] for item in items}
            retained=[row for row in cache.get('studies',[]) if str(row.get('PMID')) not in pmids]
            added=[]
            for item in items:
                if item['final_status']=='EXCLUDE' or not item.get('extraction') or item['extraction'].get('effect_size') is None:continue
                for index,e in enumerate(ds.extraction_records(item['extraction'])):
                    row=monthly.study_row({**item,'extraction':e,'is_primary_estimate':True if item['pmid']=='19369370' else index==0})
                    row.update(manual_review=item['manual_review'],manual_poolable=item['manual_poolable'],manual_poolability_reason=item.get('poolability_reason'),decision_origin='human',reported_outcome=e.get('reported_outcome',item['cancer']),sample_size_scope=e.get('sample_size_scope'),shared_outcome_estimate_id=item.get('shared_outcome_estimate_id'),broader_outcome_projection=item.get('broader_outcome_projection',False))
                    # The two sex strata are disjoint and each may pool.
                    row['extraction_supporting_text']['outcome_definition']=row['reported_outcome']
                    if item['pmid']=='33982106':
                        row['Study']+=' — squamous-cell lung cancer'
                    elif item['pmid']=='39376792' and row['broader_outcome_projection']:
                        row['Study']+=' — NSCLC outcome'
                    added.append(row)
            studies=retained+added
            frame=pd.DataFrame(studies)
            clean=frame[frame.get('manual_poolable',pd.Series(True,index=frame.index)).fillna(True).astype(bool)].copy() if not frame.empty else frame
            if not clean.empty:
                result=meta_analysis.perform_meta_analysis(clean,cancer,exposure,exclude_meta=True,df_all=frame,generate_plots=False)
                if not result.get('success'):raise RuntimeError(result)
                for k in ['summary_html','headline','screening_stats','plot_url','funnel_plot_url','baujat_plot_url']:cache[k]=result.get(k)
            else:
                cache.update(summary_html='<p>No poolable estimates remain in this saved context. Human-reviewed values are retained for review.</p>',headline=None,plot_url=None,funnel_plot_url=None,baujat_plot_url=None)
            cache.update(studies=studies,manual_review_revision=dict(recorded_at=STAMP,source_sha256=SHA,effective_results='human_effective_results.json',machine_packets_unchanged=True),canonical_track='chatgpt')
            write(path,cache)
            cache_changes.append(dict(path=str(path.relative_to(ROOT)),retained_rows=len(retained),human_rows=len(added)))
    # SFA was absent from the catalog; the user's requested exposure is additive.
    catalog_path=ROOT/'data/additionalExposure.json'
    backup(catalog_path)
    catalog=read(catalog_path)
    catalog.setdefault('Saturated fat (SFA)',dict(core=['Saturated fat (SFA)','saturated fatty acids','saturated fat','SFA'],guarded=[],kind='atomic'))
    write(catalog_path,catalog)
    write(AUDIT/'adjudications.json',dict(schema_version=1,recorded_at=STAMP,source_file=str(INPUT),source_sha256=SHA,changes=changes))
    write(AUDIT/'application_report.json',dict(recorded_at=STAMP,source_rows=len(manual),unique_articles=len({r['pmid'] for r in manual}),changes_by_track=dict(Counter(c['track'] for c in changes)),cache_changes=cache_changes,backups=backups,pending_contexts=[c['context_id'] for c in changes if c['track']!='claude_gemini' and c['status']=='pending_outcome_clarification']))
    source_paths=list((AUDIT/'sources').glob('*.html'))+[CG/'full_text_cache/PMC11457710.xml']
    write(AUDIT/'source_verification_manifest.json',dict(recorded_at=STAMP,sources=[dict(path=str(p.relative_to(ROOT)),sha256=hashlib.sha256(p.read_bytes()).hexdigest(),url='https://pmc.ncbi.nlm.nih.gov/articles/'+p.stem+'/') for p in source_paths],verified=dict(PMC2683000='Table 2 processed-meat multivariable sex-specific HRs and cases; Table 1 cohort Ns',PMC5648175='Abstract: male supplemental B6 HR 1.82, CI 1.25 to 2.65',PMC2667658='Results and Table 2: 0.99 apigenin / 1.07 luteolin are total invasive cancer; user later instructed excluding lung contexts',PMC11457710='Table 2 Model 3: DHA, LA, MUFA, omega-3, omega-6, PUFA, SFA absolute concentration estimates')))
    print(json.dumps(dict(changes=len(changes),caches=len(cache_changes),pending=[c['context_id'] for c in changes if c['track']!='claude_gemini' and c['status']=='pending_outcome_clarification'])))

if __name__=='__main__':
    main()
