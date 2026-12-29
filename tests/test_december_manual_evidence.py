"""Regression tests for December's reviewed rows in the website's native selector."""
import json
import unittest

import pandas as pd

from scripts.analysis_evidence import prepare_row, select_estimates
from scripts.build_december_manual_evidence import OUTPUT, build
from scripts.smoking_status_policy import project_rows


def selected(context, sex='all', smoking='all'):
    rows = [prepare_row(r) for r in context['rows']]
    rows = project_rows(rows, smoking, context['exposure'])
    frame = select_estimates(pd.DataFrame(rows), context['exposure'], sex, context['disease'])
    return frame.to_dict(orient='records')


class TestDecemberManualEvidence(unittest.TestCase):
    contexts = json.loads(OUTPUT.read_text())['contexts']

    def test_review_coverage_and_reproducibility(self):
        contexts = self.contexts
        assert json.loads(OUTPUT.read_text()) == build()
        assert len({i for c in contexts.values() for i in c['review_ids']}) == 142
        assert len({c['pmid'] for c in contexts.values()}) == 62
        for key, context in contexts.items():
            assert key == '|'.join(context[k] for k in ('pmid', 'exposure', 'disease'))
            rows = selected(context)
            assert bool(rows) == (context['status'] == 'include'), key
            assert len({r['Study'] for r in rows}) == len(rows)
            for r in rows:
                assert r['policy_poolable'] and not r['display_only']
                assert r['Effect Type'] in ('OR', 'HR', 'RR')
                assert 0 < r['Lower CI'] <= r['Effect Size'] <= r['Upper CI']
            if len(rows) > 1:
                assert all(r['independent_population_id'] for r in rows)
                assert len({r['independent_population_id'] for r in rows}) == len(rows)

    def test_iron_review_only_applies_to_recent_use(self):
        contexts = self.contexts
        context = contexts['3366489|Iron|Lung and bronchus cancer']
        use, tibc = [prepare_row(r) for r in context['rows']]
        assert use['decision_origin'] == 'Human review'
        assert use['exposure_measurement_type'] == 'dietary_intake'
        assert use['exposure_subtype'] == 'supplement'
        assert use['Sample Size'] is None
        assert tibc['exposure_measurement_type'] == 'human_biospecimen'
        assert tibc['display_only']
        assert [r['Effect Size'] for r in selected(context)] == [.60]
        assert not selected(context, 'male')

    def test_same_report_different_outcomes_and_models(self):
        contexts = self.contexts
        glucosamine = contexts['21706174|Glucosamine|Lung and bronchus cancer']
        assert [selected(glucosamine, sex)[0]['Effect Size'] for sex in ('all', 'male', 'female')] == [.77, .99, .64]
        assert selected(contexts['21706174|Glucosamine|Lung adenocarcinoma'])[0]['Effect Size'] == .49
        assert selected(contexts['35830197|Vitamin C|Lung squamous cell carcinoma'])[0]['cohort_names'] == ['NLCS']
        assert selected(contexts['35830197|Vitamin C|Lung and bronchus cancer'])[0]['cohort_names'] == ['EPIC']
        assert not selected(contexts['11336471|Soy|Lung and bronchus cancer'])
        assert selected(contexts['11336471|Soy|Lung adenocarcinoma'])[0]['Sample Size'] == 4760
        assert not selected(contexts['36424907|Sugar-sweetened beverage intake|Lung and bronchus cancer'])
        assert not selected(contexts['39696563|Alcohol|Tracheal cancer'])

    def test_stratum_specific_and_extreme_contrasts(self):
        contexts = self.contexts
        choline = contexts['23383301|Choline|Lung and bronchus cancer']
        assert [selected(choline, smoking=s)[0]['Effect Size'] for s in ('all', 'never', 'past', 'current')] == [
            .92, .68, 1.13, .86]
        assert not selected(contexts['11679799|Green tea|Lung and bronchus cancer'], smoking='never')
        assert selected(contexts['41098845|Alcohol|Lung and bronchus cancer'])[0]['Effect Size'] == 1.19
        assert selected(contexts['36335543|Prebiotics|Laryngeal cancer'])[0]['Effect Size'] == .70
        self.assertAlmostEqual(selected(contexts['42459800|Vitamin D|Laryngeal cancer'])[0]['Effect Size'], 1 / 1.72)
