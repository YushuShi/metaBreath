"""Cohort selection runs after exposure, population and effect eligibility."""
import json

import pandas as pd

from analysis_settings_backend import latest_cohort_pooling, select_cohort_pooling_frame
from cohort_identity import load_registry, normalize_cohort_name, select_latest_cohort_records
from cohort_summary_support import bind_cohort_manifest, cohort_manifest_current


def _publication(pmid, name, date, **other):
    return {'PMID': str(pmid), 'Cohort Name': name, 'Year': date, **other}


def test_fixed_selector_offline_and_legacy_false_choose_latest_in_filtered_set():
    publications = [
        _publication(90000001, 'United Kingdom Biobank', 2018),
        _publication(90000002, 'UK Biobank (UKB)', 2020),
        _publication(90000003, 'UKB', 2024),
    ]
    frame = pd.DataFrame(publications)
    assert list(select_cohort_pooling_frame(frame).PMID) == ['90000003']
    with latest_cohort_pooling(False) as context:
        filtered = select_cohort_pooling_frame(frame.iloc[:2])
    assert list(filtered.PMID) == ['90000002']
    assert context['audit']['excluded'][0]['retained_pmid'] == '90000002'
    assert context['audit']['excluded'][0]['date_tie_break'] is False
    assert len(frame) == 3


def test_ties_missing_dates_and_unknown_identities_are_distinct(tmp_path):
    rows = [
        _publication(1, 'Nurses’ Health Study', '2020'),
        _publication(2, 'NHS', '2020-06'),
        _publication(3, 'NHS I', '2020-06'),
        _publication(4, 'NHS II', '1999'),
        _publication(5, 'NHS I', ''),
        _publication(6, 'N/A', '2001'),
        _publication(7, 'N/A', '2002'),
        _publication(8, 'Trial', None),
        _publication(9, 'Trial', None),
    ]
    for data in (rows, rows[::-1]):
        kept, audit = select_latest_cohort_records(data, repo_root=tmp_path)
        assert {x['PMID'] for x in kept} == {'3', '4', '6', '7', '9'}
        assert audit['excluded_rows'] == 4
        assert audit['unknown_cohort_rows'] == 2
        assert audit['unknown_date_rows'] == 3
        assert all(x['date_tie_break'] for x in audit['excluded'])


def test_whole_multicohort_coefficient_cannot_suppress_independent_older_study(tmp_path):
    rows = [
        _publication(1, 'PLCO Cancer Screening Trial', '2002'),
        _publication(2, 'PLCO; UK Biobank', '2010'),
        _publication(3, 'UKB', '2020'),
        _publication(4, 'UKB', '2017', Exposure='other'),
    ]
    kept, audit = select_latest_cohort_records(rows, repo_root=tmp_path)
    assert [x['PMID'] for x in kept] == ['1', '3', '4']
    assert audit['excluded'][0]['pmid'] == '2'
    kept, audit = select_latest_cohort_records(rows[:2], repo_root=tmp_path)
    assert kept == [rows[1]]
    assert audit['excluded'][0]['overlapping_cohort_ids'] == ['plco']


def test_supplemental_cohort_links_new_r3_reports_to_prior_eligible_reports():
    papers = [{'PMID': x} for x in ['10794479', '26156734', '29553030', '28382514']]
    kept, audit = select_latest_cohort_records(papers)
    assert kept == [{'PMID': '29553030'}]
    assert audit['unknown_cohort_rows'] == 0
    assert audit['excluded_rows'] == 3
    assert normalize_cohort_name('Netherlands Cohort Study on Diet and Cancer') == 'nlcs'
    assert normalize_cohort_name('ATBC Cancer Prevention Study') == 'atbc'
    assert normalize_cohort_name('NHS II') != normalize_cohort_name('NHS')


def test_exact_effect_identity_wins_and_fulltext_invalidates_summary(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    (data / 'cohort_registry.json').write_text(json.dumps({'records': {
        '1': {'status': 'identified', 'cohort_names': ['A'], 'row_cohort_names': {'other': ['B']}},
        '2': {'status': 'not_reported', 'publication_date': '2010-04'},
    }}))
    full = data / 'cohort_fulltext.json'
    full.write_text(json.dumps({'records': {
        i: {'status': 'identified', 'cohort_names': ['B']} for i in ['1', '2']
    }}))
    rows = [{'PMID': '1', 'Year': '2000', 'Effect ID': 'other'}, {'PMID': '2'}]
    assert load_registry(tmp_path)['1']['cohort_names'] == ['A']
    kept, audit = select_latest_cohort_records(rows, repo_root=tmp_path)
    assert kept == rows[1:]
    assert audit['excluded'][0]['retained_pmid'] == '2'
    manifest = bind_cohort_manifest({}, tmp_path)
    assert cohort_manifest_current(manifest, tmp_path)
    full.write_text('{"records":{}}')
    assert not cohort_manifest_current(manifest, tmp_path)
    assert select_latest_cohort_records(rows, repo_root=tmp_path)[0] == rows
