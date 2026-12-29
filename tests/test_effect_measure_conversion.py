import unittest

import pandas as pd

from effect_measure import (
    baseline_risk_for_disease,
    baseline_risk_from_percent,
    convert_ratio_to_rr,
    normalize_effect_type,
)
from meta_analysis import add_estimated_cases_to_row, perform_meta_analysis


class EffectMeasureConversionTests(unittest.TestCase):
    def test_respiratory_cancer_default_risk_is_disease_specific(self):
        self.assertEqual(baseline_risk_for_disease("Lung and bronchus cancer"), 0.014373)
        self.assertEqual(baseline_risk_for_disease("Pulmonary carcinoma"), 0.014373)
        self.assertEqual(baseline_risk_for_disease("NSCLC"), 0.042)
        with self.assertRaises(ValueError):
            baseline_risk_for_disease("Prostate cancer")

    def test_lifetime_risk_percent_is_converted_to_probability(self):
        self.assertEqual(baseline_risk_from_percent(0.66), 0.0066)
        self.assertEqual(baseline_risk_from_percent(9.1), 0.091)

    def test_or_hr_and_irr_are_converted_to_rr(self):
        p0 = 0.052
        self.assertAlmostEqual(
            convert_ratio_to_rr(1.9, "OR", p0),
            1.9 / (1 - p0 + p0 * 1.9),
        )
        expected_rate_rr = (1 - (1 - p0) ** 1.9) / p0
        self.assertAlmostEqual(convert_ratio_to_rr(1.9, "HR", p0), expected_rate_rr)
        self.assertAlmostEqual(convert_ratio_to_rr(1.9, "IRR", p0), expected_rate_rr)
        self.assertEqual(convert_ratio_to_rr(1.9, "RR", p0), 1.9)
        self.assertEqual(normalize_effect_type("incidence rate ratio"), "IRR")
        self.assertEqual(normalize_effect_type("rate ratio"), "IRR")
        self.assertEqual(normalize_effect_type("SHR"), "HR")
        self.assertEqual(
            normalize_effect_type("subdistribution hazard ratio"), "HR"
        )
        self.assertIsNone(normalize_effect_type("hazard rate ratio"))

    def test_adjustment_qualifiers_normalize_to_base_ratio_measure(self):
        for label in ("adjusted odds ratio", "unadjusted OR", "multivariable OR"):
            self.assertEqual(normalize_effect_type(label), "OR")
        for label in ("adjusted risk ratio", "unadjusted relative risk", "adjusted RR"):
            self.assertEqual(normalize_effect_type(label), "RR")
        for label in ("age-adjusted hazard ratio", "unadjusted HR", "multivariable HR"):
            self.assertEqual(normalize_effect_type(label), "HR")
        for label in (
            "percent higher risk",
            "percent lower risk",
            "percent increase in risk",
            "32% higher risk",
        ):
            self.assertEqual(normalize_effect_type(label), "RR")
        self.assertEqual(normalize_effect_type("percent increase in odds"), "OR")
        self.assertIsNone(normalize_effect_type("linear regression coefficient (β)"))
        self.assertEqual(normalize_effect_type("relative risk ratio (RRR)"), "RR")
        self.assertEqual(normalize_effect_type("RRR"), "RR")

    def test_missing_cases_are_estimated_from_respiratory_interval_risk(self):
        row = add_estimated_cases_to_row(
            {"Cases": None, "Sample Size": 1000},
            "Lung cancer",
        )
        self.assertEqual(row["Estimated Cases"], 14)

    def test_meta_analysis_uses_the_selected_disease_interval_risk(self):
        frame = pd.DataFrame([
            {"Study": "Study 1", "Effect Type": "RR", "Effect Size": 1.31, "Lower CI": 1.07, "Upper CI": 1.61},
            {"Study": "Study 2", "Effect Type": "OR", "Effect Size": 1.90, "Lower CI": 1.40, "Upper CI": 2.70},
            {"Study": "Study 3", "Effect Type": "OR", "Effect Size": 1.70, "Lower CI": 0.90, "Upper CI": 3.30},
            {"Study": "Study 4", "Effect Type": "OR", "Effect Size": 1.66, "Lower CI": 1.02, "Upper CI": 2.69},
        ])
        frame["SE"] = (frame["Upper CI"] - frame["Lower CI"]) / 3.92
        frame["Cases"] = 100
        frame["Sample Size"] = 1000

        result = perform_meta_analysis(
            frame,
            "Lung cancer",
            "Iron",
            df_all=frame,
            generate_plots=False,
        )

        self.assertNotIn("error", result)
        self.assertEqual(result["headline"]["baseline_risk"], 0.014373)
        self.assertEqual(result["headline"]["baseline_risk_percent"], 1.4373)
        self.assertGreater(result["headline"]["pooled_es"], 1)


if __name__ == "__main__":
    unittest.main()
