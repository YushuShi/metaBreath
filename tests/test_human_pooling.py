import unittest

import pandas as pd

from meta_analysis import human_pooling_rows


class HumanPoolingTests(unittest.TestCase):
    def test_diagnostic_manual_estimate_is_never_pooled(self):
        frame = pd.DataFrame([
            {'PMID': '38567154', 'manual_poolable': False},
            {'PMID': 'legacy'},
            {'PMID': 'manual', 'manual_poolable': True},
        ])
        self.assertEqual(human_pooling_rows(frame)['PMID'].tolist(), ['legacy', 'manual'])
        self.assertEqual(len(frame), 3)

    def test_nsclc_and_broad_lung_projection_are_one_estimate(self):
        frame = pd.DataFrame([
            {'row': 'nsclc', 'shared_outcome_estimate_id': '39376792|LA|NSCLC|M3'},
            {'row': 'broad', 'shared_outcome_estimate_id': '39376792|LA|NSCLC|M3'},
            {'row': 'men'},
            {'row': 'women'},
        ])
        self.assertEqual(human_pooling_rows(frame)['row'].tolist(), ['nsclc', 'men', 'women'])


if __name__ == '__main__':
    unittest.main()
