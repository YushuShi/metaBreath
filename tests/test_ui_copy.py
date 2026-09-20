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
