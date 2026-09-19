import inspect
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import app as web_app
from effect_measure import disease_incidence_catalog
from scripts import build_summary_plots
from scripts.plot_localization import (
    category_label,
    disease_label,
    exposure_label,
    supported_languages,
    text as plot_text,
    validate_localizations,
)


REPO_ROOT = Path(__file__).resolve().parents[1]


class SummaryPlotLocalizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        manifest_path = REPO_ROOT / "Plot" / "summary_manifest.json"
        cls.manifest = (
            json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest_path.is_file()
            else {
                "schema_version": 2,
                "languages": list(supported_languages(REPO_ROOT)),
                "scopes": {},
            }
        )
        cls.inventory = build_summary_plots.inventory(REPO_ROOT / "Cached_results")
        cls.exposures = {
            exposure for caches in cls.inventory.values() for _, exposure in caches
        }

    def test_every_visible_plot_value_has_a_translation(self):
        categories = {
            build_summary_plots.exposure_category(exposure)
            for exposure in self.exposures
        }
        validate_localizations(
            REPO_ROOT,
            exposures=self.exposures,
            diseases=self.inventory,
            categories=categories,
        )
        for locale in supported_languages(REPO_ROOT):
            self.assertTrue(plot_text("effect_size", locale))
            for record in disease_incidence_catalog():
                self.assertTrue(disease_label(record["canonical_name"], locale))
            self.assertTrue(category_label("Other", locale))
            self.assertTrue(exposure_label(REPO_ROOT, "vitamin_d", locale))
            self.assertTrue(exposure_label(REPO_ROOT, "vitamin_k1", locale))

    def test_vitamin_k_children_share_the_parent_vitamin_summary_group(self):
        for slug in ("vitamin_k", "vitamin_k1", "vitamin_k2", "vitamin_k3"):
            self.assertEqual(
                build_summary_plots.exposure_category(slug),
                "Vitamins A, C, D, E, K",
            )

    def test_heterogeneity_plot_uses_direct_colored_exposure_labels(self):
        source = inspect.getsource(build_summary_plots.heterogeneity_plot)
        self.assertIn("ax.annotate", source)
        self.assertIn("exposure_label", source)
        self.assertIn('color=label["color"]', source)
        self.assertIn('textcoords="offset points"', source)
        self.assertIn("_place_close_labels", source)
        self.assertNotIn("arrowprops", source)
        self.assertNotIn('textcoords="axes fraction"', source)
        self.assertNotIn('label=f"{number}.', source)

    def test_olive_oil_label_category_and_dot_color_are_presentation_only(self):
        self.assertEqual(
            build_summary_plots.exposure_category("olive_oil_intake"),
            "Fatty Acids & Lipids",
        )
        self.assertEqual(
            build_summary_plots.exposure_category("olive_oil"),
            "Fatty Acids & Lipids",
        )
        expected = {
            "en": "Olive oil",
            "zh-CN": "橄榄油",
            "zh-TW": "橄欖油",
            "nl": "Olijfolie",
            "ko": "올리브유",
        }
        for locale, label in expected.items():
            self.assertEqual(
                exposure_label(REPO_ROOT, "olive_oil_intake", locale), label
            )

        source = inspect.getsource(build_summary_plots.heterogeneity_plot)
        self.assertIn('CATEGORY_COLORS.get(category, CATEGORY_COLORS["Other"])', source)
        self.assertNotIn("exposure_color(", source)
        self.assertIn(
            "colors identify exposure categories",
            plot_text("effect_diagnostic_caption", "en"),
        )

    def test_close_label_placement_keeps_every_label_beside_its_marker(self):
        import math
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure

        marker_size = 81.0
        marker_radius = math.sqrt(marker_size) / 2.0
        candidates = build_summary_plots._close_label_candidates(
            (100.0, 100.0), 60.0, 12.0, marker_size, 100.0
        )
        self.assertTrue(candidates)
        for candidate in candidates:
            self.assertGreaterEqual(math.hypot(candidate[0], candidate[1]), marker_radius)
            self.assertLessEqual(math.hypot(candidate[0], candidate[1]), marker_radius + 3.0)

        figure = Figure(figsize=(4, 3), dpi=100)
        FigureCanvasAgg(figure)
        axis = figure.add_subplot()
        axis.set(xlim=(0, 1), ylim=(0, 1))
        labels = []
        for x, y, name in ((0.5, 0.5, "Vitamin A"), (0.5, 0.5, "Vitamin D"),
                           (0.5, 0.5, "Lycopene"), (0.985, 0.985, "Alpha-linolenic acid")):
            annotation = axis.annotate(name, (x, y), xytext=(0, 0), textcoords="offset points")
            labels.append({"x": x, "y": y, "marker_size": marker_size, "annotation": annotation})
        build_summary_plots._place_close_labels(figure, axis, labels)
        self.assertEqual(len(axis.texts), len(labels))
        for label in labels:
            annotation = label["annotation"]
            self.assertEqual(annotation.xy, (label["x"], label["y"]))
            self.assertTrue(annotation.get_visible())
            self.assertIsNone(annotation.arrow_patch)
            distance = math.hypot(*annotation.get_position())
            self.assertGreaterEqual(distance, marker_radius)
            self.assertLessEqual(distance, marker_radius + 3.0)
        figure.clear()

    def test_forest_marks_intervals_that_continue_beyond_the_axis(self):
        axis = Mock()
        truncated = build_summary_plots._draw_bounded_interval(
            axis,
            0.01,
            50.0,
            1.0,
            0.05,
            20.0,
            color="#123456",
            linewidth=1.5,
        )
        self.assertTrue(truncated)
        self.assertEqual(axis.plot.call_args.args[0], [0.05, 20.0])
        self.assertEqual(
            {call.kwargs["marker"] for call in axis.scatter.call_args_list},
            {"<", ">"},
        )

    def test_log_ticks_use_plain_numbers_for_cjk_font_compatibility(self):
        self.assertEqual(build_summary_plots._plain_log_tick(0.1, 0), "0.1")
        self.assertEqual(build_summary_plots._plain_log_tick(1.0, 0), "1")

    def test_manifest_declares_every_generated_language_variant(self):
        expected_languages = list(supported_languages(REPO_ROOT))
        self.assertEqual(self.manifest["schema_version"], 2)
        self.assertEqual(self.manifest["languages"], expected_languages)
        for scope in self.manifest["scopes"].values():
            for plot in scope["plots"].values():
                if not plot["available"]:
                    continue
                self.assertEqual(set(plot["locales"]), set(expected_languages))
                for relative_path in plot["locales"].values():
                    self.assertTrue((REPO_ROOT / "Plot" / relative_path).is_file())

    def test_summary_route_serves_localized_pdf_and_disables_cache(self):
        client = web_app.app.test_client()
        available_scopes = [
            scope_key
            for scope_key, scope in self.manifest["scopes"].items()
            if (scope.get("plots", {}).get("forest-protective") or {}).get(
                "available"
            )
        ]
        if not available_scopes:
            response = client.get(
                "/summary/plots/lung_and_bronchus_cancer/forest-protective"
            )
            self.assertEqual(response.status_code, 404)
            return
        scope_key = available_scopes[0]
        english = client.get(
            f"/summary/plots/{scope_key}/forest-protective"
        )
        chinese = client.get(
            f"/summary/plots/{scope_key}/forest-protective?lang=zh-CN"
        )
        self.addCleanup(english.close)
        self.addCleanup(chinese.close)
        self.assertEqual(english.status_code, 200)
        self.assertEqual(chinese.status_code, 200)
        self.assertNotEqual(english.data, chinese.data)
        self.assertIn("no-store", chinese.headers["Cache-Control"])

        manifest_without_chinese = json.loads(json.dumps(self.manifest))
        manifest_without_chinese["scopes"][scope_key]["plots"][
            "forest-protective"
        ]["locales"].pop("zh-CN")
        with patch.object(
            web_app,
            "load_summary_manifest",
            return_value=manifest_without_chinese,
        ):
            stale_locale = client.get(
                f"/summary/plots/{scope_key}/forest-protective?lang=zh-CN"
            )
        self.addCleanup(stale_locale.close)
        self.assertEqual(english.data, stale_locale.data)

    def test_summary_markup_and_javascript_switch_embedded_pdfs(self):
        page = (REPO_ROOT / "templates" / "summary.html").read_text(encoding="utf-8")
        javascript = (REPO_ROOT / "static" / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("data-localized-plot", page)
        self.assertIn("updateLocalizedPlotUrls", javascript)
        self.assertIn("plot_reload", javascript)

    def test_cross_exposure_summary_pools_only_the_primary_study_record(self):
        studies = []
        for primary, effect in ((True, 1.1), (False, 1.4)):
            studies.append({
                "Study": f"Example {effect}",
                "PMID": "123",
                "Effect Size": effect,
                "Lower CI": effect - 0.1,
                "Upper CI": effect + 0.1,
                "Effect Type": "RR",
                "Cases": 75,
                "Sample Size": 1000,
                "Quality Score": "Good",
                "Primary Estimate": primary,
                "exposure_measurement_type": "dietary_intake",
            })

        observed = {}

        def fake_meta(frame, *_args, **_kwargs):
            observed["rows"] = len(frame)
            return {
                "headline": {
                    "pooled_es": 1.1,
                    "ci_low": 1.0,
                    "ci_upp": 1.2,
                    "pi_low": None,
                    "pi_upp": None,
                    "i2": 0,
                    "eggers_p": None,
                }
            }

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cache.json"
            path.write_text(json.dumps({"studies": studies}), encoding="utf-8")
            with patch.object(
                build_summary_plots.meta_analysis,
                "perform_meta_analysis",
                side_effect=fake_meta,
            ):
                result = build_summary_plots.summarize_cache(
                    path, "Lung and bronchus cancer", "Sesame", dietary=False
                )

        self.assertIsNotNone(result)
        self.assertEqual(observed["rows"], 1)
        self.assertEqual(result["number studies"], 1)

    def test_historical_backfill_rebuilds_summary_after_validation(self):
        script = (REPO_ROOT / "scripts" / "run_historical_backfill.sh").read_text(
            encoding="utf-8"
        )
        validation = 'python scripts/validate_monthly_artifacts.py --all-history-through "$end_date"'
        plot_build = "python scripts/build_summary_plots.py"

        self.assertIn(validation, script)
        self.assertEqual(script.count(plot_build), 1)
        self.assertGreater(script.index(plot_build), script.index(validation))

    def test_summary_figure_ui_text_is_translated_in_every_locale(self):
        catalog = json.loads(
            (REPO_ROOT / "static" / "i18n-translations.json").read_text(
                encoding="utf-8"
            )
        )
        locales = set(supported_languages(REPO_ROOT)) - {"en"}
        for source in (
            "Effect size vs heterogeneity",
            "Egger's test vs heterogeneity",
            "Open full-size plot ↗",
            "PDF preview is unavailable.",
        ):
            self.assertEqual(set(catalog[source]), locales)
            self.assertTrue(all(catalog[source].values()))


if __name__ == "__main__":
    unittest.main()
