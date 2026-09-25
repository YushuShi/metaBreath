import copy
import unittest

from scripts import study_ethnicity_policy as policy


class StudyEthnicityPolicyTests(unittest.TestCase):
    def classify(self, **row):
        return policy.annotate_row(row)

    def test_selection_defaults_labels_aliases_and_invalid_values(self):
        for selection in (None, '', 'all', 'All ethnicities', 'All (including unknown)'):
            self.assertEqual(policy.normalize_selection(selection), 'all')
        for label in policy.CATEGORIES:
            self.assertEqual(policy.normalize_selection(label.lower()), label)
        self.assertEqual(policy.normalize_selection('pacific_islander'), 'Pacific Islander')
        self.assertEqual(policy.normalize_selection('Hispanic Latino'), 'Hispanic/Latino')
        self.assertEqual(policy.normalize_selection('NA'), 'Unknown')
        for selection in ('Europe', 'Asian + White', 'not a category'):
            with self.assertRaises(ValueError):
                policy.normalize_selection(selection)

    def test_country_fallback_does_not_require_ethnicity_evidence(self):
        for country, expected in [('Korea', 'Asian'), ('South Korea', 'Asian'),
                                  ('Republic of Korea', 'Asian'), ('Denmark', 'White'),
                                  ('Sweden', 'White'), ('China', 'Asian')]:
            with self.subTest(country=country):
                result = self.classify(country=country, ethnicity='NA', evidence={'ethnicity': None})
                self.assertEqual(result['Ethnicity'], expected)
                self.assertTrue(result['Ethnicity Basis'].startswith('Country imputation:'))
                self.assertEqual(result['Ethnicity Supporting Text'], country)

    def test_population_nationality_and_nested_country_are_auditable_proxies(self):
        self.assertEqual(self.classify(Population='Korean adults')['Ethnicity'], 'Asian')
        self.assertEqual(self.classify(Population='Danish adults')['Ethnicity'], 'White')
        row = {'saved_extraction': {'country': 'Denmark', 'population': 'adult residents'}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'White')
        row = {'extraction_evidence': {'country': {'excerpt': 'Residents of South Korea',
                                                  'location': 'Methods, study population'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Asian')
        row = {'extraction_evidence': {'continent': {'excerpt': 'Participants from Denmark'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'White')
        row = {'Country': 'Iran', 'extraction_evidence': {'continent': {'excerpt': 'Asia'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Middle Eastern/North African')

    def test_reported_ethnicity_precedes_study_country(self):
        for row in ({'Ethnicity': 'White', 'Country': 'Korea'},
                    {'Population': 'Caucasian participants', 'Country': 'Korea'},
                    {'Ethnicity': 'NA', 'Country': 'Denmark',
                     'extraction_evidence': {'ethnicity': {'excerpt': 'Asian participants'}}}):
            result = policy.annotate_row(row)
            self.assertEqual(result['Ethnicity'], 'Asian' if 'extraction_evidence' in row else 'White')
            self.assertNotIn('Country imputation:', result['Ethnicity Basis'])
        row = {'Ethnicity': 'Asian', 'Ethnicity Basis': 'Country imputation: Korea -> Asian',
               'Population': 'White expatriates living in Korea', 'Country': 'Korea'}
        result = policy.annotate_row(row)
        self.assertEqual(result['Ethnicity'], 'White')
        self.assertEqual(result['Original Ethnicity'], 'Asian')
        self.assertEqual(result['Original Ethnicity Basis'], row['Ethnicity Basis'])

    def test_explicit_mixed_and_non_hispanic_labels_are_not_conflated(self):
        examples = [('White and Black participants', 'Mixed'),
                    ('African Americans and European Americans', 'Mixed'),
                    ('Multiethnic Cohort participants in Hawaii', 'Mixed'),
                    ('Non-Hispanic white participants', 'White'),
                    ('Non-white participants', 'Unknown'),
                    ('Native Hawaiian participants', 'Pacific Islander'),
                    ('American Indian participants', 'Indigenous'),
                    ('Singaporean Chinese participants', 'Asian'),
                    ('Singapore Chinese women', 'Asian')]
        for population, expected in examples:
            with self.subTest(population=population):
                self.assertEqual(self.classify(Population=population)['Ethnicity'], expected)

    def test_explicit_free_text_ethnicity_field_is_normalized(self):
        examples = [('Non-Hispanic White', 'White'), ('Han Chinese', 'Asian'),
                    ('Korean', 'Asian'), ('Asian American', 'Asian'),
                    ('Black African', 'Black'), ('White and Black', 'Mixed'),
                    ('multiethnic', 'Mixed')]
        for ethnicity, expected in examples:
            with self.subTest(ethnicity=ethnicity):
                result = self.classify(Ethnicity=ethnicity, Country='Denmark')
                self.assertEqual(result['Ethnicity'], expected)
                self.assertEqual(policy.annotate_row(result), result)
        row = {'Ethnicity': 'Mixed', 'Ethnicity Basis': 'Reported ethnicity', 'Country': 'Denmark'}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Mixed')

    def test_legacy_default_mixed_is_not_reported_mixed(self):
        for basis in (None, 'Default: no protocol-mapped specific country or population was established'):
            row = {'Ethnicity': 'Mixed', 'Population': 'Adults',
                   'Ethnicity Basis': basis, 'Country': 'United States'}
            result = policy.annotate_row(row)
            self.assertEqual(result['Ethnicity'], 'Unknown')
            self.assertEqual(result['Original Ethnicity'], 'Mixed')
            row['Country'] = 'Denmark'
            self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'White')
        row = {'Ethnicity': 'Mixed', 'Ethnicity Basis': 'Default: no protocol-mapped specific country or population was established',
               'Population': 'Multiethnic population of Hawaii'}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Mixed')

    def test_existing_imputation_basis_is_preserved(self):
        for row in ({'Ethnicity': 'Asian', 'Ethnicity Basis': 'Country imputation: China -> Asian',
                     'Ethnicity Supporting Text': 'Participants in China', 'Population': 'Chinese adults'},
                    {'Ethnicity': 'White', 'Ethnicity Basis': 'Population imputation: stated White/European population -> White'}):
            result = policy.annotate_row(row)
            self.assertEqual(result['Ethnicity'], row['Ethnicity'])
            self.assertEqual(result['Ethnicity Basis'], row['Ethnicity Basis'])
            self.assertNotIn('Original Ethnicity Basis', result)

    def test_diverse_unmapped_and_multicountry_settings_remain_unknown(self):
        for country in ('United States', 'Canada', 'Australia', 'Brazil', 'Singapore', 'Unknown',
                        'Atlantis', 'Denmark and Korea', 'Denmark and Sweden', 'China and USA'):
            with self.subTest(country=country):
                self.assertEqual(self.classify(Country=country)['Ethnicity'], 'Unknown')
        self.assertEqual(self.classify(Population='International study of Danish adults')['Ethnicity'], 'Unknown')
        row = {'Country': 'Denmark', 'extraction_evidence': {'country': {'excerpt': 'China'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Unknown')
        row = {'extraction_evidence': {'continent': {'excerpt':
               'We pooled individual-level data from 10 studies conducted in Europe, North America, and Japan.'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Unknown')

    def test_titles_authors_affiliations_continent_and_covariates_are_not_population_evidence(self):
        row = {'Title': 'Korean diet and lung cancer', 'Authors': 'Danish A', 'Affiliation': 'Denmark',
               'Continent': 'Asia', 'extraction_supporting_text': 'Study in China',
               'extraction_evidence': {'country': {'excerpt': 'Denmark', 'location': 'Author affiliations'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Unknown')
        row = {'Population': 'Male smokers from southwest Finland', 'extraction_evidence': {
            'continent': {'excerpt': 'The ATBC Study was a joint project between the National Public Health Institute of Finland and the US National Cancer Institute. It was conducted in southwest Finland.'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'White')
        row = {'extraction_evidence': {'ethnicity': {'excerpt':
               'All models included terms for age, gender, race/ethnicity (non-Hispanic white, black, Hispanic/Latino, other)'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Unknown')
        row = {'Ethnicity': 'Mixed', 'Ethnicity Basis': 'Default: no protocol-mapped specific country or population was established',
               'Ethnicity Supporting Text': 'race (white, non-white)',
               'extraction_evidence': {'ethnicity': {'excerpt': 'race (white, non-white)',
                                                   'location': 'Methods, Arranging covariates'}}}
        self.assertEqual(policy.annotate_row(row)['Ethnicity'], 'Unknown')

    def test_unknown_included_in_all_and_specific_filters_match(self):
        rows = [{'Country': 'Korea'}, {'Country': 'Denmark'}, {'Ethnicity': None}]
        self.assertTrue(all(policy.matches(row, 'all') for row in rows))
        self.assertEqual([policy.matches(row, 'Asian') for row in rows], [True, False, False])
        self.assertEqual([policy.matches(row, 'Unknown') for row in rows], [False, False, True])

    def test_annotation_is_idempotent_preserves_numbers_and_does_not_mutate(self):
        rows = [{'Ethnicity': 'Mixed', 'Ethnicity Basis': 'Default: no protocol-mapped specific country or population was established',
                 'Country': 'Denmark', 'Effect Size': 0.8, 'Sample Size': 1000,
                 'extraction_evidence': {'ethnicity': None}},
                {'Ethnicity': 'Mixed', 'Country': 'USA'},
                {'Population': 'Black participants'}, {'Ethnicity': 'White'},
                {'Country': 'Korea and Denmark'}, {'Ethnicity': None}]
        before = copy.deepcopy(rows)
        result = policy.annotate_rows(rows)
        self.assertEqual(rows, before)
        self.assertEqual(policy.annotate_rows(result), result)
        self.assertEqual(result[0]['Effect Size'], rows[0]['Effect Size'])
        self.assertEqual(result[0]['Sample Size'], rows[0]['Sample Size'])
        result[0]['extraction_evidence']['ethnicity'] = 'changed'
        self.assertEqual(rows, before)


if __name__ == '__main__':
    unittest.main()
