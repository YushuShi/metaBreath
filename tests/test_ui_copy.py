import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_requested_main_page_labels_cover_table_plot_and_export():
    html = (ROOT / "templates" / "index.html").read_text()
    script = (ROOT / "static" / "script.js").read_text()
    catalog = json.loads((ROOT / "static" / "i18n-translations.json").read_text())

    assert re.search(r">\s*VERIFY\s*</th>", html)
    assert re.search(r'id="download-baujat-png"[^>]*>Download</a>', html)
    assert "Download PNG" not in html
    assert "'Quality Score', 'VERIFY', 'Exclusion Flags'" in script
    assert "'Verified'" not in script
    assert set(catalog["VERIFY"]) == {"zh-CN", "zh-TW", "nl", "ko"}
    assert set(catalog["Download"]) == {"zh-CN", "zh-TW", "nl", "ko"}


def test_about_page_uses_metafemina_presentation():
    html = (ROOT / "templates" / "about.html").read_text()
    normalized = " ".join(html.split())

    for marker in (
        '<div class="background-globes">',
        '<div class="about-container">',
        '<div class="about-toolbar">',
        'class="back-link"',
        "_language_picker.html",
        "_subexposure_toggle.html",
        "background: rgba(255, 255, 255, 0.85);",
        "background-color: #ffabc0;",
        "border: 1px solid #f48fb1;",
        "color: #880e4f;",
    ):
        assert marker in html
    assert "_site_header.html" not in html
    assert "About MetaBreath: Respiratory System Cancers &amp; Nutrition" in html
    assert "<strong>respiratory system cancers</strong>" in html
    assert "Understanding Meta-Analysis in Respiratory System Cancers" in html
    assert "This tool uses automated algorithms to extract data from scientific abstracts." in normalized
    assert "When you enter a nutritional exposure" in normalized
    assert "<strong>Finds Key Studies</strong> on PubMed using natural language processing" in normalized

    for heading in (
        "Interpreting Heterogeneity (I²)",
        "Exposure Quantification",
        "JBI Quality Appraisal",
        "Bug Reporting & Feedback",
    ):
        assert heading in html
    for design in ("rct", "cross-sectional", "cohort", "case-control"):
        assert f'id="tab-{design}"' in html
        assert f'id="jbi-{design}"' in html
    assert html.count('class="jbi-tab') == 4
    assert html.count('class="jbi-panel') == 4
    assert "Scoring Criteria:" in html
    assert "Barker, T. H., Stone, J. C., Sears, K., et al. (2023)" in html
    assert "jbi.global/critical-appraisal-tools" in html

    lowered = html.casefold()
    for women_domain_term in ("women's cancer", "women’s cancer", "breast", "ovarian", "uterine"):
        assert women_domain_term not in lowered


def test_about_route_renders_the_domain_specific_page():
    import app as app_module

    app_module.app.config["TESTING"] = True
    response = app_module.app.test_client().get("/about")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "About MetaBreath: Respiratory System Cancers &amp; Nutrition" in body
    assert "Interpreting Heterogeneity (I²)" in body
    assert "Bug Reporting & Feedback" in body
