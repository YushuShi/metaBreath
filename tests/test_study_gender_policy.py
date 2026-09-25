import copy
import unittest

from scripts import study_gender_policy as policy


class StudyGenderPolicyTests(unittest.TestCase):
    def test_selection_defaults_to_all_and_rejects_unsupported_scopes(self):
        for value in (None, '', 'all', 'All (including unknown)', 'All genders'):
            with self.subTest(value=value):
                self.assertEqual(policy.normalize_selection(value), 'all')
        for value in ('Mixed', 'Both', 'NA', 'Unknown', 'not a category', {}, []):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'Choose a supported gender.'):
                    policy.normalize_selection(value)
        self.assertEqual(policy.SELECTIONS, ('all', 'male', 'female'))

    def test_selection_normalizes_recorded_aliases(self):
        for value in ('Male', ' males ', 'MAN', 'Men', 'male-only'):
            self.assertEqual(policy.normalize_selection(value), 'male')
        for value in ('Female', ' females ', 'WOMAN', 'Women', 'female_only'):
            self.assertEqual(policy.normalize_selection(value), 'female')

    def test_explicit_gender_and_sex_fields_are_supported(self):
        for field in ('Gender', 'gender', 'Sex', 'sex'):
            for value, expected in (('Male', 'male'), ('men', 'male'),
                                    ('Female', 'female'), ('women', 'female')):
                with self.subTest(field=field, value=value):
                    self.assertEqual(policy.status_for_row({field: value}), expected)

    def test_mixed_and_both_are_separate_from_single_gender_estimates(self):
        for value in ('Mixed', 'Both', 'Both sexes', 'both genders',
                      'Men and women', 'Women and men', 'Male/female', 'mixed-sex'):
            with self.subTest(value=value):
                row = {'Gender': value}
                self.assertEqual(policy.status_for_row(row), 'mixed')
                self.assertTrue(policy.matches(row, 'all'))
                self.assertFalse(policy.matches(row, 'male'))
                self.assertFalse(policy.matches(row, 'female'))

    def test_missing_unreported_and_ambiguous_fields_stay_unknown(self):
        for value in (None, '', 'NA', 'N/A', 'NR', 'Unknown', 'Not reported',
                      'not available', 'Not stated', 'male or female',
                      '50% female', 'gender adjusted', 'nonbinary',
                      'predominantly male', 0, [], {'excerpt': 'Male'}):
            with self.subTest(value=value):
                self.assertEqual(policy.status_for_row({'Gender': value}), 'unknown')
        self.assertEqual(policy.status_for_row({}), 'unknown')

    def test_conflicting_alias_fields_do_not_assign_a_gender(self):
        for row in ({'Gender': 'Male', 'gender': 'Female'},
                    {'Gender': 'Male', 'Sex': 'Mixed'},
                    {'Gender': 'Female', 'sex': 'predominantly female'},
                    {'Gender': 'Male', 'gender': {'excerpt': 'Male'}}):
            with self.subTest(row=row):
                self.assertEqual(policy.status_for_row(row), 'unknown')
        self.assertEqual(policy.status_for_row({'Gender': 'Male', 'sex': 'men'}), 'male')
        self.assertEqual(policy.status_for_row({'Gender': 'NA', 'gender': 'Female'}), 'female')

    def test_population_names_evidence_and_old_annotation_do_not_infer_gender(self):
        row = {'Population': 'men only', 'Title': 'Study among women',
               'Authors': 'Female A', 'Country': 'Denmark', 'gender_group': 'male',
               'extraction_evidence': {'gender': {'excerpt': 'female participants'}}}
        self.assertEqual(policy.status_for_row(row), 'unknown')
        self.assertEqual(policy.annotate_row(row)['gender_group'], 'unknown')

    def test_all_preserves_unknown_while_specific_selection_matches_only_label(self):
        rows = [{'Gender': 'Male'}, {'Gender': 'Female'}, {'Gender': 'Mixed'},
                {'Gender': 'NA'}, {}]
        self.assertTrue(all(policy.matches(row) for row in rows))
        self.assertTrue(all(policy.matches(row, None) for row in rows))
        self.assertEqual([policy.matches(row, 'male') for row in rows],
                         [True, False, False, False, False])
        self.assertEqual([policy.matches(row, 'female') for row in rows],
                         [False, True, False, False, False])

    def test_annotations_are_idempotent_deep_copies_and_preserve_recorded_fields(self):
        rows = [{'Gender': 'NA', 'sex': None, 'Effect Size': 0.8, 'Sample Size': 1000,
                 'extraction_evidence': {'gender': None}},
                {'Gender': 'Male'}, {'gender': 'Mixed'}, {}]
        before = copy.deepcopy(rows)
        result = policy.annotate_rows(rows)
        self.assertEqual(rows, before)
        self.assertEqual([row['gender_group'] for row in result],
                         ['unknown', 'male', 'mixed', 'unknown'])
        for original, annotated in zip(rows, result):
            self.assertEqual({k: v for k, v in annotated.items() if k != 'gender_group'}, original)
        self.assertEqual(policy.annotate_rows(result), result)
        result[0]['extraction_evidence']['gender'] = 'changed'
        self.assertEqual(rows, before)


if __name__ == '__main__':
    unittest.main()
