import json
import re
import unittest
from pathlib import Path

from app import app
from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parents[1]


class MultiLanguagePageTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def test_summary_navigation_is_between_language_and_about(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        nav = BeautifulSoup(html, 'html.parser').select_one('.site-header .header-actions')
        controls = nav.select(':scope > .language-picker, :scope > #open-analysis-settings, :scope > a')
        self.assertEqual([item.get_text(' ', strip=True) if not item.has_attr('data-language-picker') else 'Language'
                          for item in controls], ['Language', 'Settings', 'Study selection', 'Summary', 'About'])

    def test_picker_offers_requested_languages_and_english_reset(self):
        response = self.client.get('/')
        html = response.get_data(as_text=True)

        self.assertIn('data-language="zh-CN"', html)
        self.assertIn('data-language="zh-TW"', html)
        self.assertIn('data-language="nl"', html)
        self.assertIn('data-language="ko"', html)
        self.assertIn('data-language="en"', html)
        self.assertIn('aria-label="Choose language"', html)

    def test_homepage_uses_current_subtitle_without_demo_banner(self):
        response = self.client.get('/')
        html = response.get_data(as_text=True)

        self.assertNotIn('Explore associations between nutritional exposures', html)
        self.assertNotIn('Saved combined evidence', html)
        self.assertNotIn('id="saved-results-status"', html)
        self.assertNotIn('Advanced Meta-Analysis & Evidence Synthesis', html)
        self.assertNotIn('id="forest-scale-label"', html)
        self.assertNotIn('<summary>Pooling requirements</summary>', html)
        self.assertNotIn('Public Cached Demonstration Mode', html)
        self.assertNotIn('Live PubMed searches and LLM extraction are locked.', html)
        self.assertNotIn('id="read-only-banner"', html)

    def test_language_picker_and_engine_are_available_on_all_pages(self):
        for url in ('/', '/summary', '/about', '/study-selection'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b'data-language-picker', response.data)
            self.assertIn(b'i18n.js', response.data)

    def test_translation_catalog_is_complete_and_preserves_scientific_tokens(self):
        catalog = json.loads((ROOT / 'static' / 'i18n-translations.json').read_text())
        self.assertGreaterEqual(len(catalog), 200)
        self.assertEqual(list(catalog), sorted(catalog))

        for source, translations in catalog.items():
            self.assertEqual(set(translations), {'zh-CN', 'zh-TW', 'nl', 'ko'}, source)
            self.assertTrue(all(value.strip() for value in translations.values()), source)
            if 'MetaBreath' in source:
                self.assertTrue(all('MetaBreath' in value for value in translations.values()), source)
            for token in ('RR', 'OR', 'HR', 'ARR', 'CI', 'PI', 'I²', 'τ²', 'JBI', 'LLM', 'PubMed'):
                if re.search(rf'(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])', source):
                    self.assertTrue(
                        all(token in value for value in translations.values()),
                        f'{source}: {token}',
                    )

    def test_selector_options_and_requested_chinese_terms_are_translated(self):
        catalog = json.loads((ROOT / 'static' / 'i18n-translations.json').read_text())
        exposures = json.loads((ROOT / 'static' / 'exposures.json').read_text())

        self.assertEqual(len(exposures), 236)
        self.assertNotIn('Diet pills', exposures)
        self.assertNotIn('Diet pills', catalog)
        self.assertFalse([exposure for exposure in exposures if exposure not in catalog])
        self.assertEqual(catalog['Nutritional Exposure']['zh-CN'], '营养因子')
        self.assertEqual(catalog['Nutritional Exposure']['zh-TW'], '營養因子')
        self.assertEqual(catalog['Meta-Analysis']['zh-CN'], '荟萃分析')
        self.assertEqual(catalog['Meta-Analysis']['zh-TW'], '薈萃分析')
        self.assertEqual(catalog['Quality']['zh-CN'], '文章质量')
        self.assertEqual(catalog['Quality']['zh-TW'], '文章品質')

        translated_text = ' '.join(
            translation
            for translations in catalog.values()
            for locale, translation in translations.items()
            if locale in {'zh-CN', 'zh-TW'}
        )
        self.assertNotIn('营养暴露因素', translated_text)
        self.assertNotIn('營養暴露因素', translated_text)
        self.assertNotIn('營養暴露因子', translated_text)

        expected_disease_options = {
            'Lung and bronchus cancer',
            'Non-small cell lung cancer',
            'Lung adenocarcinoma',
            'Lung squamous cell carcinoma',
            'Large cell carcinoma of the lung',
            'Small cell lung cancer',
            'Laryngeal cancer',
            'Nasal cavity and paranasal sinus cancer',
            'Tracheal cancer',
            'Pleural mesothelioma',
        }
        self.assertFalse(expected_disease_options - catalog.keys())

    def test_additional_v2_exposures_have_native_translations(self):
        catalog = json.loads((ROOT / 'static' / 'i18n-translations.json').read_text())
        additional_v2 = json.loads(
            (ROOT / 'data' / 'additionalExposureV2.json').read_text()
        )

        self.assertEqual(len(additional_v2), 29)
        self.assertNotIn('Diet pills', additional_v2)
        self.assertFalse([name for name in additional_v2 if name not in catalog])
        for name in additional_v2:
            self.assertEqual(
                set(catalog[name]),
                {'zh-CN', 'zh-TW', 'nl', 'ko'},
                name,
            )
            self.assertTrue(all(value.strip() for value in catalog[name].values()), name)

    def test_localized_exposure_display_keeps_canonical_analysis_value(self):
        script = (ROOT / 'static' / 'script.js').read_text()

        self.assertIn('function selectedExposureValue()', script)
        self.assertIn('elements.exposure.dataset.canonicalExposure = canonical;', script)
        self.assertIn('elements.exposure.value = uiText(canonical);', script)
        self.assertIn('const exposure = selectedExposureValue();', script)
        self.assertNotIn('const exposure = elements.exposure.value;', script)

    def test_requested_exposure_aliases_are_exact_and_canonicalized(self):
        exposures = json.loads((ROOT / 'static' / 'exposures.json').read_text())
        synonyms = json.loads((ROOT / 'data' / 'synonyms_cache.json').read_text())
        expected_terms = {
            'Sesame': [
                'Sesame', 'sesame seed', 'sesame seeds', 'Sesamum indicum',
                'Sesamum indicum L.', 'Sesamum orientale', 'gingelly', 'beniseed',
            ],
            'Fo-ti': [
                'Fo-ti', 'Fo ti', 'He Shou Wu', 'He-Shou-Wu', 'Heshouwu',
                'Ho Shou Wu', 'Chinese fleeceflower', 'Chinese fleeceflower root',
                'fleeceflower root', 'fleece-flower root', 'tuber fleeceflower',
                'Polygoni Multiflori Radix', 'Polygonum multiflorum',
                'Polygonum multiflorum Thunb.', 'Fallopia multiflora',
                'Reynoutria multiflora', 'Pleuropterus multiflorus',
            ],
            'Oleic acid': [
                'Oleic acid', 'cis-oleic acid', 'cis-9-octadecenoic acid',
                '(9Z)-octadec-9-enoic acid', '(Z)-octadec-9-enoic acid',
                'oleinic acid', '18:1 n-9', 'C18:1 n-9',
            ],
            'Omega-9 fatty acids': [
                'Omega-9 fatty acids', 'Omega-9: fatty acids', 'Omega 9',
                'omega-9', 'omega 9 fatty acid', 'omega 9 fatty acids',
                'omega-9 fatty acid', 'omega-9 fatty acids',
                'omega-9 monounsaturated fatty acid(s)', 'omega-9 MUFA(s)',
                'n-9 fatty acid(s)', 'n-9 MUFA(s)', 'ω-9 fatty acid(s)',
            ],
            'Avocado': [
                'Avocado', 'avocados', 'avocado fruit', 'avocado pear',
                'alligator pear', 'Persea americana', 'Persea americana Mill.',
                'Persea gratissima', 'aguacate', 'palta',
            ],
        }

        for canonical, terms in expected_terms.items():
            self.assertIn(canonical, exposures)
            self.assertEqual(synonyms[canonical]['core'].split(', '), terms)
            self.assertEqual(synonyms[canonical]['downstream'], '')

    def test_pearl_gray_theme_has_no_hardcoded_blue_accents(self):
        files = (
            ROOT / 'static' / 'style.css',
            ROOT / 'static' / 'highlight.css',
            ROOT / 'static' / 'script.js',
            ROOT / 'templates' / 'index.html',
            ROOT / 'templates' / 'about.html',
            ROOT / 'templates' / 'summary.html',
        )
        content = '\n'.join(path.read_text().lower() for path in files)

        self.assertIn('--bg-color: #f3f2ee;', content)
        self.assertIn('--primary: #777f82;', content)
        for blue in (
            '#2563eb', '#1d4ed8', '#3b82f6', '#bfdbfe', '#58a6ff',
            '#1565c0', '#dbeafe', '#93c5fd', '#1e3a8a', '37,99,235',
            '37, 99, 235', '88, 166, 255',
        ):
            self.assertNotIn(blue, content)

    def test_cross_exposure_summary_uses_respiratory_branding(self):
        response = self.client.get('/summary')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Respiratory System Cancers Evidence Summary', response.data)
        self.assertTrue(
            b'Summary plots are not available yet' in response.data
            or b'Current scope' in response.data
        )
        self.assertEqual(
            self.client.get('/summary/plots/lung_and_bronchus_cancer/not-a-plot').status_code,
            404,
        )

    def test_cross_exposure_summary_can_select_every_respiratory_scope(self):
        response = self.client.get('/summary?scope=small_cell_lung_cancer')
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('value="small_cell_lung_cancer" selected', html)
        self.assertIn('Small cell lung cancer', html)
        self.assertEqual(
            self.client.get('/summary?scope=not_a_respiratory_cancer').status_code,
            400,
        )

    def test_dynamic_metadata_is_explicitly_excluded_from_translation(self):
        script = (ROOT / 'static' / 'script.js').read_text()

        self.assertIn('class="notranslate" translate="no"', script)
        self.assertRegex(script, r'class="notranslate" translate="no"[^>]*>\$\{study\.Journal')
        self.assertRegex(script, r'class="notranslate" translate="no"[^>]*>\$\{study\.Year')
        self.assertRegex(script, r'class="notranslate" translate="no"[^>]*>\$\{study\.Reference')
        self.assertIn('${study.exposure_measurement_supporting_text}', script)
        self.assertIn('class="notranslate" translate="no">"${study.exposure_measurement_supporting_text}"', script)

    def test_per_item_jbi_scores_remain_available_on_hover(self):
        script = (ROOT / 'static' / 'script.js').read_text()
        style = (ROOT / 'static' / 'style.css').read_text()

        self.assertIn('function itemizedJbiEntries(study)', script)
        self.assertIn("qualityBadge.addEventListener('mouseenter', showTooltip)", script)
        self.assertIn("qualityBadge.addEventListener('focus', showTooltip)", script)
        self.assertIn("uiText('Overall rating: {rating}'", script)
        self.assertNotIn('cursor: help', script)
        self.assertIn('.jbi-tooltip-list', style)

    def test_default_quality_filter_is_moderate_or_better(self):
        response = self.client.get('/')
        script = (ROOT / 'static' / 'script.js').read_text()
        self.assertIn(b'<option value="Moderate+" selected>Moderate and above</option>', response.data)
        self.assertNotIn(b'<option value="Fair+"', response.data)
        self.assertIn("return elements.filterQuality ? elements.filterQuality.value : 'Moderate+';", script)
        self.assertIn("return selectedQualityFilter() === 'All';", script)
        self.assertIn('const qualityIsEligible = matchesQualitySelection(study);', script)
        self.assertIn('fair_quality_opt_in_available !== true', script)
        self.assertIn('fair_quality_selection_overrides', script)
        self.assertIn('quality_filter: selectedQualityFilter()', script)
        self.assertIn('allow_fair_quality: fairQualityRequested()', script)

    def test_dynamic_statistical_interpretations_are_localized_and_rerendered(self):
        script = (ROOT / 'static' / 'script.js').read_text()

        self.assertIn('function renderHeadlineInterpretation(measure, es, low, upp)', script)
        self.assertIn('function renderResultsInterpretation(measure, es, low, upp)', script)
        self.assertIn('function renderFunnelInterpretation()', script)
        self.assertIn("uiText('Statistically significant ({direction})'", script)
        self.assertIn('I² = {i2}%', script)
        self.assertIn("Egger’s test does not indicate significant funnel plot asymmetry", script)
        self.assertIn("Egger’s test indicates significant funnel plot asymmetry", script)
        self.assertIn('if (lastHeadlineData) applyResultMeasureTransformation();', script)
        self.assertIn('lastAnalysisContext ? lastAnalysisContext.exposure', script)
        self.assertIn('lastAnalysisContext ? lastAnalysisContext.disease', script)
        self.assertIn('updateResultsUI(displayedAnalysis, analysisContext);', script)

        self.assertNotIn("elements.interpretation.classList.add('notranslate')", script)
        self.assertNotIn("elements.funnelInterpretation.classList.add('notranslate')", script)
        self.assertNotIn("elements.resultsInterpretation.classList.add('notranslate')", script)
        self.assertNotIn("elements.interpretation.setAttribute('translate', 'no')", script)
        self.assertNotIn("elements.funnelInterpretation.setAttribute('translate', 'no')", script)
        self.assertNotIn("elements.resultsInterpretation.setAttribute('translate', 'no')", script)

    def test_review_reporting_messages_are_translated(self):
        catalog = json.loads((ROOT / 'static' / 'i18n-translations.json').read_text())
        script = (ROOT / 'static' / 'script.js').read_text()
        messages = (
            'Article flag status is temporarily unavailable. The evidence results are still shown, but do not rely on the displayed flag counts.',
            'Flag this study for developer review? Two flags will email developers.',
            'Two matching submissions were saved and the review email is pending; results remain unchanged.',
            'The review request was saved and its email notification is pending. Results remain unchanged.',
            'Your flag was already recorded for this article.',
            'The verification was not saved: {message}',
            'The flag was not saved: {message}',
        )

        for message in messages:
            self.assertIn(message, catalog)
            self.assertEqual(set(catalog[message]), {'zh-CN', 'zh-TW', 'nl', 'ko'})
            self.assertIn(f"uiText('{message}'", script)

        self.assertNotIn(
            'Flag this study for developer review? Two flags will email developers but will not change the results.',
            script,
        )

    def test_brand_name_and_language_choice_persist(self):
        engine = (ROOT / 'static' / 'i18n.js').read_text()
        index = (ROOT / 'templates' / 'index.html').read_text()

        self.assertIn("{% include '_site_header.html' %}", index)
        self.assertIn('>MetaBreath</a>', (ROOT / 'templates' / '_site_header.html').read_text())
        self.assertIn("const STORAGE_KEY = 'metabreath.language';", engine)
        self.assertIn("window.localStorage.setItem(STORAGE_KEY, locale)", engine)
        self.assertIn("window.localStorage.getItem(STORAGE_KEY)", engine)

    def test_ui_catalog_has_no_prostate_branding(self):
        catalog = (ROOT / 'static' / 'i18n-translations.json').read_text()
        templates = ''.join(
            (ROOT / 'templates' / name).read_text()
            for name in ('index.html', 'about.html', 'summary.html')
        )

        self.assertNotIn('MetaVir', catalog + templates)
        self.assertNotIn('prostate', (catalog + templates).lower())


if __name__ == '__main__':
    unittest.main()
