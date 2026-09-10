import copy
import unittest

from scripts import smoking_status_policy as policy


class SmokingStatusPolicyTests(unittest.TestCase):
    def row(self, pmid='1', status='never smoker', **updates):
        row = {'PMID': pmid, 'Smoking Status': status, 'Direct Exposure': 'tea',
               'Effect Type': 'RR', 'Effect Size': 0.8, 'Lower CI': 0.6,
               'Upper CI': 1.1, 'Sample Size': 1000, 'Cases': 80,
               'Quality Score': 'Good', 'Primary Estimate': True,
               'policy_poolable': True, 'final_status': 'INCLUDE_META',
               'subexposure_pooling_selected': True}
        row.update(updates)
        return row

    def selected(self, rows):
        return [row for row in rows if row['smoking_pooling_selected']]

    def test_selection_defaults_aliases_and_rejected_scopes(self):
        for value in (None, '', 'All'):
            self.assertEqual(policy.normalize_selection(value), 'all')
        for value in ('past', 'previous smoker', 'former smokers'):
            self.assertEqual(policy.normalize_selection(value), 'past')
        for value in ('never_past', 'Never + past smokers', 'never and former'):
            self.assertEqual(policy.normalize_selection(value), 'never_past')
        for value in ('past_current', 'Past + current smokers'):
            self.assertEqual(policy.normalize_selection(value), 'past_current')
        for value in ('never+current', 'unknown', 'ever smokers', 'non-smokers'):
            with self.assertRaises(ValueError):
                policy.normalize_selection(value)
        selections = ('all', 'never', 'never_past', 'past', 'past_current', 'current')
        self.assertEqual(policy.MAIN_SELECTIONS, selections)
        self.assertEqual(policy.SUMMARY_SELECTIONS, selections)
        for summary in (False, True):
            for value, expected in zip(('All', 'Never', 'Never or past', 'Past smoker',
                                        'Past or current smoker', 'Current smoker'), selections):
                with self.subTest(summary=summary, value=value):
                    self.assertEqual(policy.normalize_selection(value, summary=summary), expected)
                    self.assertEqual(policy.normalize_selection(expected, summary=summary), expected)
            for value in ('never+current', 'unknown', 'ever smokers', 'non-smokers'):
                with self.subTest(summary=summary, value=value), self.assertRaises(ValueError):
                    policy.normalize_selection(value, summary=summary)

    def test_explicit_status_only_and_conflicting_fields_are_unknown(self):
        for value, expected in [('never smokers', 'never'), ('previous smoker', 'past'),
                                ('past smoker', 'past'), ('former', 'past'),
                                ('current smoker', 'current'), ('NA', 'unknown'),
                                ('ever smoker', 'unknown'), ('non-smoker', 'unknown'),
                                ('never or past smoker', 'unknown'),
                                ('past or current smoker', 'unknown'),
                                ('mixed', 'unknown'), (None, 'unknown')]:
            with self.subTest(value=value):
                self.assertEqual(policy.status_for_row({'Smoking Status': value}), expected)
        self.assertEqual(policy.status_for_row({'smoking_status': 'current'}), 'current')
        self.assertEqual(policy.status_for_row({'Smoking Status': 'NA', 'smoking_status': 'past'}), 'past')
        self.assertEqual(policy.status_for_row({'Smoking Status': 'never', 'smoking_status': 'current'}), 'unknown')
        self.assertEqual(policy.status_for_row({'Smoking Status': 'mixed', 'smoking_status': 'never'}), 'unknown')
        self.assertEqual(policy.status_for_row({'Population': 'never smokers',
                                               'Title': 'Current smokers',
                                               'extraction_evidence': {'smoking_status': 'former smokers'}}), 'unknown')

    def test_all_preserves_exact_rows_without_mutating_inputs(self):
        rows = [self.row(), self.row(status='NA', display_only=True),
                self.row(status='current', **{'Primary Estimate': False})]
        before = copy.deepcopy(rows)
        result = policy.project_rows(rows, 'all', 'tea')
        self.assertEqual(result, before)
        self.assertIsNot(result[0], rows[0])
        result[0]['Cases'] = 0
        self.assertEqual(rows, before)

    def test_filter_precedes_exposure_election_and_preserves_original_flag(self):
        parent = self.row(status='NA')
        child = self.row(**{'Direct Exposure': 'green_tea', 'subexposure_pooling_selected': False,
                            'subexposure_pooling_reason': 'Original duplicate reason'})
        original = copy.deepcopy(child)
        result = policy.project_rows([parent, child], 'never', 'tea')
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]['smoking_pooling_selected'])
        self.assertTrue(result[0]['subexposure_pooling_selected'])
        self.assertFalse(result[0]['Original Subexposure Pooling Selected'])
        self.assertEqual(result[0]['Original Subexposure Pooling Reason'], 'Original duplicate reason')
        self.assertNotIn('subexposure_pooling_reason', result[0])
        self.assertEqual(child, original)

    def test_direct_source_wins_only_when_it_is_eligible(self):
        child = self.row(**{'Direct Exposure': 'green_tea'})
        parent = self.row()
        result = policy.project_rows([child, parent], 'never', 'tea')
        self.assertEqual([r['Direct Exposure'] for r in self.selected(result)], ['tea'])
        parent['manual_poolable'] = False
        result = policy.project_rows([child, parent], 'never', 'tea')
        self.assertEqual([r['Direct Exposure'] for r in self.selected(result)], ['green_tea'])

    def test_scientific_holds_are_never_promoted(self):
        holds = [{'Primary Estimate': False}, {'display_only': True},
                 {'manual_poolable': False}, {'manual_pooling_eligible': False},
                 {'policy_poolable': False}, {'Quality Score': 'Fair'},
                 {'final_status': 'ELIGIBLE_NOT_POOLABLE'},
                 {'included_in_parent_meta_analysis': False},
                 {'pool_in_parent_meta_analysis': False},
                 {'full_text_pooling_block': True}, {'exposure_classification_ambiguous': True},
                 {'Sample Size': None}, {'Lower CI': 2.0}]
        for hold in holds:
            with self.subTest(hold=hold):
                row = self.row(**hold)
                row['subexposure_pooling_selected'] = False
                row['subexposure_pooling_reason'] = 'Another exposure estimate from this study is selected to avoid counting the same population twice.'
                result = policy.project_rows([row], 'never', 'tea')
                self.assertEqual(len(result), 1)
                self.assertFalse(result[0]['smoking_pooling_selected'])
                for field, value in hold.items():
                    self.assertEqual(result[0][field], value)

    def test_union_keeps_display_rows_but_counts_repeated_cohort_only_once(self):
        rows = [self.row(status=status, **{'Gender': gender})
                for status in ('past', 'current') for gender in ('Male', 'Female', 'Mixed')]
        rows.append(self.row(status='current', comparison_type='Intensity contrast'))
        rows.append(self.row(status='never'))
        result = policy.project_rows(rows, 'past_current', 'tea')
        self.assertEqual(len(result), 7)
        self.assertEqual(len(self.selected(result)), 1)
        self.assertEqual(sum(row['Sample Size'] for row in self.selected(result)), 1000)
        self.assertTrue(all(row['Cases'] == 80 for row in result))

    def test_documented_independent_populations_require_stratum_denominators(self):
        first = self.row(status='past', independent_population_id='former-stratum')
        second = self.row(status='current', independent_population_id='current-stratum')
        self.assertEqual(len(self.selected(policy.project_rows([first, second], 'past_current', 'tea'))), 1)
        first['sample_size_scope'] = 'smoking_stratum'
        first['Sample Size'] = 400
        second['sample_size_scope'] = 'smoking_stratum'
        second['Sample Size'] = 600
        duplicate = copy.deepcopy(second)
        duplicate['Gender'] = 'Mixed'
        result = policy.project_rows([first, second, duplicate], 'past_current', 'tea')
        self.assertEqual(len(self.selected(result)), 2)
        self.assertEqual(sum(row['Sample Size'] for row in self.selected(result)), 1000)
        # A row without documented independence makes the overlapping set unsafe.
        undocumented = self.row(status='current')
        self.assertEqual(len(self.selected(policy.project_rows([first, second, undocumented], 'past_current', 'tea'))), 1)

    def test_separate_pmids_and_unidentified_studies_are_not_conflated(self):
        rows = [self.row('1'), self.row('2'), self.row(None), self.row(None)]
        self.assertEqual(len(self.selected(policy.project_rows(rows, 'never', 'tea'))), 4)

    def test_projection_is_idempotent_and_does_not_rewrite_source_numbers(self):
        rows = [self.row(), self.row(status='past', subexposure_pooling_selected=False)]
        first = policy.project_rows(rows, 'never_past', 'tea')
        second = policy.project_rows(first, 'never_past', 'tea')
        self.assertEqual(first, second)
        for original, projected in zip(rows, first):
            for field in ('Effect Size', 'Lower CI', 'Upper CI', 'Sample Size', 'Cases', 'Primary Estimate'):
                self.assertEqual(original[field], projected[field])


if __name__ == '__main__':
    unittest.main()
