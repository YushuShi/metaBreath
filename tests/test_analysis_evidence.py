"""Rules shared by online analyses, recalculation and both types of summary."""
from math import exp, log, hypot
import json

import pandas as pd
import pytest

from scripts.analysis_evidence import prepare_row, select_estimates
from scripts.estimate_priority import estimate_rank
from scripts.sex_standardization import population_estimate
from scripts.build_summary_plots import summarize_cache
from effect_measure import published_risk
import meta_analysis

DISEASE = 'Lung and bronchus cancer'


def example(id, gender, es, **extras):
    return {'Study': 'Study '+id, 'PMID':id, 'Gender':gender,
            'Effect Type':'RR', 'Effect Size':es, 'Lower CI':es*.8, 'Upper CI':es*1.25,
            'Quality Score':'Good', 'comparison_group':'Q5', 'reference_group':'Q1',
            'exposure_measurement_type':'dietary_intake', **extras}


def test_no_n_guard_and_precision_required():
    row = example('1','Male',1.8)
    def analyze(r):
        return meta_analysis.perform_meta_analysis(pd.DataFrame([r]), DISEASE, 'Tea', generate_plots=False)
    assert analyze(row)['headline']['pooled_es']==1.8
    assert analyze(dict(row, **{'Lower CI':1.8, 'Upper CI':1.8})).get('error')
    del row['Upper CI'], row['Lower CI']
    r = {**row,'P Value':.025, 'p_value_method':'two-sided Wald', 'p_value_targets_selected_estimate':True}
    assert analyze(r)['headline']['pooled_es']==1.8
    for more in ({'p_value_method':'trend'}, {'P Value Relation':'<'}, {'p_value_same_model':False},
                 {'p_value_targets_selected_estimate':False}, {'P Value':'<0.05'}):
        assert analyze({**r, **more}).get('error')


@pytest.mark.parametrize('kind', ['food','beverage','dietary_intake','dietary supplement','supplement','total','total_intake'])
def test_source_groups(kind):
    assert prepare_row({'exposure_measurement_type':kind})['exposure_measurement_type']=='dietary_intake'
    assert prepare_row({'exposure_measurement_type':kind,'comparison_group':'serum iron Q4'})['exposure_measurement_type']=='human_biospecimen'
    assert prepare_row({'exposure_measurement_type':'circulating_biomarker'})['exposure_measurement_type']=='human_biospecimen'


def test_reported_specimen_takes_precedence_over_display_group():
    row = {'exposure_measurement_type': 'dietary_intake',
           'extraction_supporting_text': {'exposure_measurement':'Measured serum selenium'}}
    assert prepare_row(row)['exposure_measurement_type']=='human_biospecimen'


def test_thresholds_and_adjustment_outrank_magnitude():
    a=example('1','Male',4.5, comparison_group='Q2',adjusted_model='fully adjusted')
    b=example('1','Male',2.2,adjusted_model='age adjusted')
    c=example('1','Male',1.03,adjusted_model='fully adjusted', **{'Primary Estimate':False})
    for values in ([a,b,c], [c,a,b]):
        actual=select_estimates(pd.DataFrame(values),'Tea')
        assert list(actual['Effect Size'])==[1.03]
    assert estimate_rank(c)==estimate_rank({**c,'Effect Size':1000,'Lower CI':.01})


def test_gender_fallback_within_paper():
    rows=[example('1',sex,value) for sex,value in [('Female',.9),('Male',1.4),('Mixed',1.1),('NA',.7)]]
    for s,expected in (('male',1.4), ('female',.9), ('both',1.1)):
        assert select_estimates(pd.DataFrame(rows),'Tea',s)['Effect Size'].tolist()==[expected]
    assert select_estimates(pd.DataFrame(rows[1:]),'Tea','female')['Effect Size'].tolist()==[1.1]
    assert select_estimates(pd.DataFrame(rows[-1:]),'Tea','female')['Effect Size'].tolist()==[.7]
    assert select_estimates(pd.DataFrame(rows[1:2]),'Tea','female').empty
    assert select_estimates(pd.DataFrame(rows[1:2]),'Tea','all')['Effect Size'].tolist()==[1.4]


def test_combination_and_log_ci():
    a,b=example('1','Male',2.,baseline_risk=.02),example('1','Female',.8,baseline_risk=.01)
    pair=population_estimate(a,b,DISEASE)
    rr=1.6
    assert pair['Effect Size']==pytest.approx(rr)
    width=log(1.25)*hypot(2*2/3,.8/3)/rr
    assert pair['Lower CI']==pytest.approx(rr*exp(-width))
    assert pair['Upper CI']==pytest.approx(rr*exp(width))
    assert pair['Sample Size'] is None
    a['independent_population_id'] = 'NIH-AARP:Male'
    b['independent_population_id'] = 'NIH-AARP:Female'
    selected = select_estimates(pd.DataFrame([a,b]), 'Tea', 'all', DISEASE)
    assert selected['Effect Size'].tolist() == pytest.approx([rr])
    a.pop('baseline_risk')
    assert population_estimate(a,b,'NSCLC')['Effect Size']==pytest.approx(1.4)
    a['Smoking Status']='Never'
    b['Smoking Status']='Current'
    assert select_estimates(pd.DataFrame([a,b]),'Tea','all',DISEASE).empty


def test_verified_seer_and_missing_totals(tmp_path):
    assert published_risk(DISEASE,sex='male')==pytest.approx(.014946)
    assert published_risk(DISEASE,sex='female')==pytest.approx(.013838)
    assert published_risk('Laryngeal cancer',sex='male')==pytest.approx(.001501)
    assert published_risk('Laryngeal cancer',sex='female')==pytest.approx(.000367)
    assert published_risk('NSCLC',sex='female') is None
    path=tmp_path/'x.json'
    rows=[example('4','Male',2),example('4','Female',.8)]
    path.write_text(json.dumps({'studies':rows}))
    summary=summarize_cache(path,DISEASE,'Tea',True)
    assert summary['Pooled RR']==pytest.approx((2*.014946+.8*.013838)/(.014946+.013838),abs=.005)
    assert summary['number studies']==1 and summary['total N'] is None
    assert summarize_cache(path,DISEASE,'Tea',True,gender='female')['Pooled RR']==.8


def test_browser_and_reanalysis_use_one_combined_row(monkeypatch, tmp_path):
    import app
    import analysis_settings_backend as settings
    rows=[example('4','Male',2.),example('4','Female',.8)]
    for r in rows:
        r.update({'Record ID':r['Gender'], 'exposure_measurement_type':'supplement'})
    saved={'canonical_track':'combined','disease':DISEASE,'exposure':'Tea','studies':rows}
    p=tmp_path/'study.json'
    p.write_text(json.dumps(saved))
    monkeypatch.setattr(app,'CACHE_DIR',str(tmp_path))
    monkeypatch.setattr(app,'get_cache_path',lambda *args,**kwargs:str(p))
    monkeypatch.setattr(app,'_load_verifications_for_update',lambda:{})
    monkeypatch.setattr(app,'log_event',lambda *args:None)
    monkeypatch.setattr(settings,'_forest_plots',lambda *args:{})
    monkeypatch.setattr(settings,'_diagnostic_plots',lambda *args:{})
    client=app.app.test_client()
    request=dict(disease=DISEASE,exposure='Tea',exclude_meta=True,gender='all',exposure_measurement_type='dietary_intake')
    response=client.post('/analyze', json=request)
    assert response.status_code==200
    result=response.get_json()
    for data in (result, client.post('/reanalyze',json={**request,'studies':result['studies']}).get_json()):
        assert len(data['population_estimates'])==1
        assert len(data['forest_annotations'])==2
        assert data['canonical_rr']['pooled_es']==pytest.approx((2*.014946+.8*.013838)/(.014946+.013838))
        assert len(data['studies'])==2 and all(r['Settings Pooling Selected'] for r in data['studies'])
        assert all(r['cohort_selection_evaluated'] and r['cohort_latest_excluded'] is False
                   for r in data['studies'])
    empty=client.post('/analyze',json={**request,'exposure_measurement_type':'human_biospecimen'}).get_json()
    assert not empty['studies'] and not empty.get('headline')


def test_disjoint_populations_can_share_a_study_label():
    rows = [example('1', 'Mixed', effect, independent_population_id=group, **{'Cases': n})
            for group, effect, n in [('north', .65, 180), ('south', 1.23, 120)]]
    result = meta_analysis.perform_meta_analysis(pd.DataFrame(rows), DISEASE, 'Tea', generate_plots=False)
    assert result['headline'] and .65 < result['headline']['pooled_es'] < 1.23
    assert '180' in result['summary_html'] and '120' in result['summary_html']


def test_stratum_only_estimate_is_not_an_overall_estimate():
    row = example('1', 'Male', .8, exclude_from_both=True)
    assert select_estimates(pd.DataFrame([row]), 'Tea', 'all').empty
    assert len(select_estimates(pd.DataFrame([row]), 'Tea', 'male')) == 1
