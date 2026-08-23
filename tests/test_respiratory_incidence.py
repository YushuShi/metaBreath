import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import effect_measure
from effect_measure import (
    baseline_risk_for_disease,
    canonical_disease_name,
    disease_incidence_catalog,
)


class RespiratoryIncidenceTests(unittest.TestCase):
    def test_all_csv_canonical_diseases_have_their_own_lifetime_risk(self):
        expected = {
            "Lung and bronchus cancer": 0.052,
            "Non-small cell lung cancer": 0.042,
            "Lung adenocarcinoma": 0.024,
            "Lung squamous cell carcinoma": 0.012,
            "Large cell carcinoma of the lung": 0.0007,
            "Small cell lung cancer": 0.0071,
            "Laryngeal cancer": 0.003,
            "Nasal cavity and paranasal sinus cancer": 0.0003,
            "Tracheal cancer": 0.0001,
            "Pleural mesothelioma": 0.0004,
        }

        self.assertEqual(
            {record["canonical_name"] for record in disease_incidence_catalog()},
            set(expected),
        )
        for disease, lifetime_risk in expected.items():
            with self.subTest(disease=disease):
                self.assertEqual(baseline_risk_for_disease(disease), lifetime_risk)

    def test_semicolon_aliases_resolve_to_the_respective_disease_risks(self):
        aliases = {
            "pulmonary carcinoma": 0.052,
            "NSCLC": 0.042,
            "bronchoalveolar carcinoma": 0.024,
            "epidermoid carcinoma of the lung": 0.012,
            "large-cell lung carcinoma": 0.0007,
            "oat cell carcinoma": 0.0071,
            "voice box cancer": 0.003,
            "sinonasal carcinoma": 0.0003,
            "windpipe cancer": 0.0001,
            "mesothelioma of the pleura": 0.0004,
        }

        for alias, lifetime_risk in aliases.items():
            with self.subTest(alias=alias):
                self.assertEqual(baseline_risk_for_disease(alias), lifetime_risk)

    def test_matching_is_case_and_punctuation_insensitive(self):
        self.assertEqual(
            baseline_risk_for_disease("  NON—SMALL.cell_LUNG cancer!! "),
            0.042,
        )
        self.assertEqual(baseline_risk_for_disease("OAT--CELL CARCINOMA"), 0.0071)
        self.assertEqual(baseline_risk_for_disease("S.C.L.C."), 0.0071)
        self.assertEqual(baseline_risk_for_disease("NONSMALL CELL LUNG CANCER"), 0.042)

    def test_aliases_resolve_to_the_authoritative_canonical_name(self):
        self.assertEqual(
            canonical_disease_name("pulmonary carcinoma"),
            "Lung and bronchus cancer",
        )
        self.assertEqual(
            canonical_disease_name("S.C.L.C."),
            "Small cell lung cancer",
        )

    def test_catalog_preserves_csv_order_and_returns_aliases_and_probabilities(self):
        catalog = disease_incidence_catalog()

        self.assertEqual(catalog[0]["canonical_name"], "Lung and bronchus cancer")
        self.assertEqual(catalog[-1]["canonical_name"], "Pleural mesothelioma")
        self.assertIn("lung cancer", catalog[0]["aliases"])
        self.assertEqual(catalog[0]["lifetime_risk"], 0.052)
        for record in catalog:
            for alias in record["aliases"]:
                with self.subTest(alias=alias):
                    self.assertEqual(
                        baseline_risk_for_disease(alias), record["lifetime_risk"]
                    )

        catalog[0]["canonical_name"] = "mutated by caller"
        self.assertEqual(
            disease_incidence_catalog()[0]["canonical_name"],
            "Lung and bronchus cancer",
        )

    def test_unknown_and_missing_diseases_raise_clear_errors(self):
        with self.assertRaisesRegex(
            ValueError, r"Unknown respiratory cancer disease 'Prostate cancer'"
        ):
            baseline_risk_for_disease("Prostate cancer")
        with self.assertRaisesRegex(
            ValueError, "A respiratory cancer disease name is required"
        ):
            baseline_risk_for_disease("  ")

    def test_colliding_aliases_raise_an_ambiguity_error(self):
        csv_text = (
            "cancer names,alias,lifelong incidence\n"
            "First respiratory cancer,shared-name,1.00%\n"
            "Second respiratory cancer,shared name,2.00%\n"
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            csv_path = Path(temporary_directory) / "incidence.csv"
            csv_path.write_text(csv_text, encoding="utf-8")
            with patch.object(
                effect_measure, "RESPIRATORY_CANCER_INCIDENCE_PATH", csv_path
            ):
                effect_measure._respiratory_disease_index.cache_clear()
                try:
                    with self.assertRaisesRegex(
                        ValueError,
                        r"Ambiguous respiratory cancer disease.*First respiratory "
                        r"cancer, Second respiratory cancer",
                    ):
                        baseline_risk_for_disease("SHARED.name")
                finally:
                    effect_measure._respiratory_disease_index.cache_clear()


if __name__ == "__main__":
    unittest.main()
