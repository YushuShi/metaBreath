"""Verify the public R3 release without requiring private article files."""
from collections import Counter, defaultdict
import json
import unittest

from scripts.build_december_r3_evidence import DEST, POLICY, PAIRED, ASTRA, build
from scripts.dietary_only_policy import classify
from scripts.sex_standardization import comparable
from scripts.study_gender_policy import status_for_row


class TestDecemberR3Evidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.packet = json.loads(DEST.read_text())
        cls.contexts = cls.packet['contexts']
        cls.records = {item['r3_index']: item['rows'] for item in cls.contexts.values()}

    def test_ledger_and_public_fields(self):
        self.assertEqual(self.packet['version'], 1)
        self.assertEqual(len(self.contexts), 556)
        self.assertEqual(len({item['pmid'] for item in self.contexts.values()}), 289)
        self.assertEqual(Counter(item['status'] for item in self.contexts.values()),
                         {'include': 343, 'display_only': 91, 'exclude': 122})
        self.assertNotRegex(DEST.read_text(), r'(?i)file://|/Users/|/home/|OneDrive|local full text|excerpt|api_key')
        ids = set()
        for context, item in self.contexts.items():
            self.assertEqual(context, '|'.join(item[k] for k in ('pmid', 'exposure', 'disease')))
            rows = item['rows']
            self.assertEqual(item['status'] == 'exclude', not rows)
            self.assertEqual(item['status'] == 'include', any(row['policy_poolable'] for row in rows))
            for row in rows:
                self.assertEqual(row['context_id'], context)
                self.assertNotIn(row['Effect ID'], ids)
                ids.add(row['Effect ID'])
                self.assertEqual(classify(row)[0], row['exposure_measurement_type'])
                self.assertEqual(status_for_row(row), {'NA': 'unknown'}.get(row['Gender'], row['Gender'].lower()))
                self.assertEqual(row['policy_poolable'], not row['display_only'])
                if row['policy_poolable']:
                    self.assertIn(row['Quality Score'], ('Good', 'Moderate'))
                    self.assertIn(row['Effect Type'], ('RR', 'OR', 'HR', 'IRR'))
                    self.assertTrue(0 < row['Lower CI'] <= row['Effect Size'] <= row['Upper CI'])
                    self.assertGreater(row['SE'], 0)

    def test_revised_inputs_are_independent_by_sex_and_stratum(self):
        pairs = defaultdict(dict)
        revised = [r for rows in self.records.values() for r in rows if r.get('r3_both_analysis')]
        self.assertEqual(len(revised), 160)
        self.assertEqual(sum(x['Sample Size'] is None for x in revised), 38)
        for row in revised:
            if row['r3_both_analysis'].startswith('Synthesis candidate'):
                group = pairs[row['context_id'], row['stratum']]
                self.assertNotIn(row['Gender'], group)
                group[row['Gender']] = row
        self.assertEqual(len(pairs), 36)
        for group in pairs.values():
            self.assertEqual(set(group), {'Male', 'Female'})
            self.assertTrue(comparable(group['Male'], group['Female'], group['Male']['Direct Exposure']))
        for index in (169, 448, 464):
            self.assertTrue(all(row['exclude_from_both'] for row in self.records[index] if row['policy_poolable']))
        self.assertEqual(len({row['independent_population_id'] for row in self.records[179]}), 2)

    def test_adjudicated_labels_and_limits(self):
        self.assertEqual(self.records[131][0]['Sample Size'], 961)
        self.assertEqual(self.records[131][0]['Cases'], 255)
        self.assertEqual(self.records[417][0]['Lower CI'], .48)
        self.assertEqual(self.records[540][0]['Original Lower CI'], 2.3)
        self.assertEqual(self.records[540][0]['Lower CI'], 2.01)
        self.assertAlmostEqual(self.records[327][0]['Effect Size'], 1 / .66)
        self.assertAlmostEqual(self.records[328][0]['Effect Size'], .66)
        self.assertEqual({r['exposure_measurement_type'] for r in self.records[268]},
                         {'dietary_intake', 'human_biospecimen'})
        self.assertEqual(len(self.records[192][0]['cohort_names']), 7)
        self.assertEqual(self.records[326][0]['Direct Exposure'], 'Miso')
        self.assertEqual({r['Sample Size'] for r in self.records[326]}, {732, 260})

    @unittest.skipUnless(all((folder / 'validation.json').is_file() for folder in (POLICY, PAIRED, ASTRA)),
                         'Private screening inputs unavailable')
    def test_private_rebuild(self):
        self.assertTrue(self.packet == build())
