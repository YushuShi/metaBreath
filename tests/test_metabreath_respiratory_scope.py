import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as app_module
import meta_analysis
from app import app, get_scope_config


ROOT = Path(__file__).resolve().parents[1]

EXPECTED_SCOPES = {
    'lung_and_bronchus_cancer': ('Lung and bronchus cancer', 5.2),
    'non_small_cell_lung_cancer': ('Non-small cell lung cancer', 4.2),
    'lung_adenocarcinoma': ('Lung adenocarcinoma', 2.4),
    'lung_squamous_cell_carcinoma': ('Lung squamous cell carcinoma', 1.2),
    'large_cell_carcinoma_of_the_lung': ('Large cell carcinoma of the lung', 0.07),
    'small_cell_lung_cancer': ('Small cell lung cancer', 0.71),
    'laryngeal_cancer': ('Laryngeal cancer', 0.3),
    'nasal_cavity_and_paranasal_sinus_cancer': (
        'Nasal cavity and paranasal sinus cancer',
        0.03,
    ),
    'tracheal_cancer': ('Tracheal cancer', 0.01),
    'pleural_mesothelioma': ('Pleural mesothelioma', 0.04),
}


class MetaBreathRespiratoryScopeTests(unittest.TestCase):
    def setUp(self):
        app.config['TESTING'] = True
        self.client = app.test_client()

    def test_scope_config_and_homepage_cover_respiratory_system_cancers(self):
        scopes = get_scope_config()
        self.assertEqual(list(scopes)[:len(EXPECTED_SCOPES)], list(EXPECTED_SCOPES))
        self.assertEqual(len(scopes), len(EXPECTED_SCOPES) + 2)
        for key, (disease, lifetime_risk_percent) in EXPECTED_SCOPES.items():
            self.assertEqual(scopes[key]['disease'], disease)
            self.assertAlmostEqual(
                scopes[key]['lifetime_risk_percent'],
                lifetime_risk_percent,
            )
            self.assertEqual(scopes[key]['subcategories'], [])

        html = self.client.get('/').get_data(as_text=True)
        self.assertIn('MetaBreath: Respiratory System Cancers &amp; Nutrition', html)
        for key, (disease, lifetime_risk_percent) in EXPECTED_SCOPES.items():
            self.assertIn(f'value="{disease}"', html)
            self.assertIn(f'data-scope-key="{key}"', html)
            self.assertIn(
                f'data-lifetime-risk-percent="{lifetime_risk_percent:.4g}"',
                html,
            )
        self.assertNotIn('data-subcategory=', html)
        self.assertNotIn('Prostate cancer', html)

    def test_backend_rejects_unsupported_diseases_and_subcategories(self):
        unsupported = self.client.post('/analyze', json={
            'disease': 'Breast cancer',
            'exposure': 'Coffee',
        })
        self.assertEqual(unsupported.status_code, 400)
        self.assertIn(
            'unknown respiratory system cancer scope',
            unsupported.get_json()['error'].lower(),
        )

        subcategory = self.client.post('/analyze', json={
            'disease': 'Lung and bronchus cancer',
            'subcategory': 'legacy-subtype',
            'exposure': 'Coffee',
        })
        self.assertEqual(subcategory.status_code, 400)
        self.assertIn('not supported', subcategory.get_json()['error'])

        survival = self.client.post('/analyze', json={
            'disease': 'Lung and bronchus cancer',
            'exposure': 'Coffee',
            'outcome': 'Survival',
        })
        self.assertEqual(survival.status_code, 400)
        self.assertIn('incidence only', survival.get_json()['error'])

    def test_web_rejects_a_non_chatgpt_cache(self):
        with tempfile.TemporaryDirectory() as tempdir, patch('app.CACHE_DIR', tempdir):
            path = Path(app_module.get_cache_path(
                'Lung and bronchus cancer', 'Tomato', 'Incidence', True, False
            ))
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"canonical_track": "deepseek", "studies": []}))
            response = self.client.post('/analyze', json={
                'disease': 'Lung and bronchus cancer',
                'exposure': 'Tomato',
                'outcome': 'Incidence',
                'exclude_meta': True,
            })
        self.assertEqual(response.status_code, 409)
        self.assertIn('not a ChatGPT-canonical', response.get_json()['error'])

    def test_config_returns_only_chatgpt_canonical_saved_results_by_scope(self):
        def write_cache(root, exposure_slug, filename, **overrides):
            payload = {
                'canonical_track': 'chatgpt',
                'exposure': exposure_slug.replace('_', ' ').title(),
                'cancer': 'Lung and bronchus cancer',
                'outcome': 'Incidence',
                'studies': [{'PMID': '1'}],
            }
            payload.update(overrides)
            path = Path(root, exposure_slug, filename)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding='utf-8')

        with tempfile.TemporaryDirectory() as tempdir:
            # The two saved variants are one UI option, not duplicate entries.
            write_cache(
                tempdir,
                'coffee',
                'lung_and_bronchus_cancer_incidence_true_core.json',
                exposure='Coffee',
            )
            write_cache(
                tempdir,
                'coffee',
                'lung_and_bronchus_cancer_incidence_true_all.json',
                exposure='Coffee',
            )
            write_cache(
                tempdir,
                'green_tea',
                'laryngeal_cancer_incidence_true_core.json',
                exposure='Green tea',
                cancer='Laryngeal cancer',
            )

            # These files must never be advertised by the saved-results UI.
            write_cache(
                tempdir,
                'tomato',
                'lung_and_bronchus_cancer_incidence_true_core.json',
                exposure='Tomato',
                canonical_track='deepseek',
            )
            write_cache(
                tempdir,
                'garlic',
                'lung_and_bronchus_cancer_incidence_false_core.json',
                exposure='Garlic',
            )
            write_cache(
                tempdir,
                'sesame',
                'breast_cancer_incidence_true_core.json',
                exposure='Sesame',
                cancer='Breast cancer',
            )
            write_cache(
                tempdir,
                'olive',
                'lung_and_bronchus_cancer_incidence_true_core.json',
                exposure='Olive',
                cancer='Laryngeal cancer',
            )

            with patch('app.CACHE_DIR', tempdir):
                response = self.client.get('/api/config')

        self.assertEqual(response.status_code, 200)
        config = response.get_json()
        self.assertEqual(config['cached_exposures'], ['coffee', 'green_tea'])
        by_scope = config['cached_exposures_by_scope']
        self.assertEqual(by_scope['lung_and_bronchus_cancer'], ['Coffee'])
        self.assertEqual(by_scope['laryngeal_cancer'], ['Green tea'])
        self.assertEqual(set(by_scope), set(EXPECTED_SCOPES))
        for unavailable_scope in set(EXPECTED_SCOPES) - {
            'lung_and_bronchus_cancer', 'laryngeal_cancer'
        }:
            self.assertEqual(by_scope[unavailable_scope], [])

    def test_reanalysis_defaults_to_primary_respiratory_scope(self):
        studies = [{
            'PMID': '1',
            'Quality Score': 'Good',
            'Effect Type': 'RR',
            'Effect Size': 1.1,
            'Lower CI': 1.0,
            'Upper CI': 1.2,
        }]
        with patch('app.meta_analysis.perform_meta_analysis', return_value={'headline': {}}) as perform:
            response = self.client.post('/reanalyze', json={'studies': studies})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(perform.call_args.args[1], 'Lung and bronchus cancer')

    def test_review_reporting_remains_available_for_respiratory_evidence(self):
        self.client.get('/')
        with tempfile.TemporaryDirectory() as tempdir:
            review_store = Path(tempdir) / 'verifications.json'
            review_store.write_text('{}', encoding='utf-8')
            with (
                patch('app.VERIFICATIONS_FILE', str(review_store)),
                patch('app.find_review_study', return_value={'PMID': '123'}),
            ):
                response = self.client.post('/exclude', json={
                    'pmid': '123',
                    'disease': 'Lung and bronchus cancer',
                    'exposure': 'Coffee',
                    'outcome': 'Incidence',
                })

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()['context_key'],
            'lung_and_bronchus_cancer_coffee_incidence',
        )
        self.assertFalse(response.get_json()['results_changed'])

    def test_frontend_uses_disease_risk_and_pearl_gray_palette(self):
        script = (ROOT / 'static' / 'script.js').read_text(encoding='utf-8')
        style = (ROOT / 'static' / 'style.css').read_text(encoding='utf-8')
        template = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')

        self.assertIn('option.dataset.lifetimeRiskPercent', script)
        self.assertIn('riskPercent / 100', script)
        self.assertIn('Math.round(totalN * selectedBaselineRisk())', script)
        self.assertIn('data-lifetime-risk-percent=', template)
        self.assertIn('id="pooled-incidence" value=""', template)
        self.assertIn('--bg-color: #f3f2ee;', style)
        self.assertIn('--primary: #777f82;', style)
        for legacy_color in (
            '#2563eb', '#1d4ed8', '#3b82f6', '#bfdbfe', '37, 99, 235', '#58a6ff'
        ):
            self.assertNotIn(legacy_color, (style + script + template).lower())

    def test_frontend_uses_exact_disease_scoped_saved_results(self):
        script = (ROOT / 'static' / 'script.js').read_text(encoding='utf-8')
        template = (ROOT / 'templates' / 'index.html').read_text(encoding='utf-8')

        self.assertIn('configData.cached_exposures_by_scope', script)
        self.assertIn('refreshAvailableExposures();', script)
        self.assertIn('elements.analyzeBtn.disabled = available.length === 0', script)
        self.assertNotIn('safeCached.includes(safeE)', script)
        self.assertNotIn('safeE.includes(safeCached)', script)
        self.assertIn('id="saved-results-status"', template)
        self.assertIn('id="scope-summary-link"', template)

        # The audited pooling rule is at least 50 cases, so exactly 50 must be
        # selected in the table and remain selected after an inline edit.
        self.assertIn('finalCasesVal >= minCases', script)
        self.assertIn('finalVal >= minC', script)
        self.assertIn("uiText('Excluded: Cases < {minimum}{estimated}'", script)

    def test_statistical_backstop_excludes_mr_but_not_nongenetic_iv_studies(self):
        for title in (
            'Two-sample MR analysis of lycopene and lung cancer',
            'Genetically predicted tomato intake and lung cancer risk',
            'Genetic variants as instrumental variables for lycopene exposure',
        ):
            self.assertTrue(meta_analysis.is_mendelian_randomization_study({'Title': title}))

        self.assertFalse(meta_analysis.is_mendelian_randomization_study({
            'Title': 'Instrumental-variable analysis of food prices and tomato intake',
        }))


if __name__ == '__main__':
    unittest.main()
