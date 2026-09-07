"""Published population strata reach saved-evidence projections without rewriting evidence."""
import hashlib
import json
from pathlib import Path

import pytest

import analysis_settings_backend as backend


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def catalog():
    return json.loads((ROOT / "static/seer-baseline.json").read_text())


def test_all_race_groups_keep_exact_published_values_and_source_keys(catalog):
    assert len(catalog["races"]) == 8
    assert catalog["sexes"] == [{"id": "both", "label": "Both Sexes", "seer_code": 1}]
    assert len(catalog["records"]) == 1184
    source_dir = ROOT / "incidenceRate/published_seer/sources"
    manifests = json.loads((source_dir / "DOWNLOADS_MANIFEST.json").read_text())
    sources = {}
    for source in manifests:
        path = source_dir / source["file"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == source["sha256"]
        payload = json.loads(path.read_text())
        if isinstance(payload, str):
            payload = json.loads(payload)
        sources[source["file"]] = payload["data"]
    for record in catalog["records"]:
        site = record["source_key"].rsplit("_", 1)[1]
        raw = sources[f"risk_comparison_site_{site}.json"][record["source_key"]]
        assert record["risk_percent"] == raw["data_series"][0][0]
        assert record["age"] + record["years"] <= 90
    for race in catalog["races"]:
        for disease in ("lung_and_bronchus_cancer", "laryngeal_cancer"):
            assert len([r for r in catalog["records"] if r["disease"] == disease
                        and r["race"] == race["id"]]) == 74


def test_distinct_ethnicity_lookup_and_no_unsupported_fallback(catalog):
    baseline = lambda disease, race: backend.resolve_baseline(
        catalog, disease, None, backend.normalize_settings({"race": race}, catalog))
    assert baseline("lung cancer", "all_races_ethnicities")["risk_percent"] == 1.4373
    assert baseline("lung cancer", "non_hispanic_black")["risk_percent"] == 1.6829
    for disease in catalog["diseases"]:
        if disease["status"] == "unsupported_disease":
            for race in catalog["races"]:
                result = baseline(disease["id"], race["id"])
                assert not result["available"] and result["p0"] is None
    assert not baseline("lung cancer", "unpublished_ethnicity")["available"]
    male = backend.normalize_settings({"sex": "male"}, catalog)
    assert not backend.resolve_baseline(catalog, "lung cancer", None, male)["available"]


@pytest.fixture(scope="module")
def client():
    import app
    app.app.config["TESTING"] = True
    return app.app.test_client()


@pytest.mark.parametrize("mode", ["yes", "no"])
def test_saved_combined_route_uses_requested_ethnicity(client, mode):
    request = {"disease": "Lung and bronchus cancer", "exposure": "Red meat",
               "outcome": "Incidence", "exclude_meta": True,
               "include_subexposures": mode, "quality_filter": "Moderate+"}
    with client.application.test_request_context(f"/?include_subexposures={mode}"):
        import app
        cache_path = Path(app.get_cache_path(request["disease"], request["exposure"],
                                            request["outcome"], True, False))
    before = hashlib.sha256(cache_path.read_bytes()).hexdigest()
    replies = []
    for race in ("all_races_ethnicities", "non_hispanic_black"):
        response = client.post(f"/analyze?include_subexposures={mode}", json={
            **request, "analysis_settings": {"race": race}})
        assert response.status_code == 200
        result = response.get_json()
        assert not result.get("error"), result.get("error")
        assert result["canonical_track"] == "combined"
        assert result["baseline_risk"]["race"] == race
        assert result["baseline_risk"]["available"]
        assert result["sample_size"]["available"]
        assert result["sample_size"]["baseline_risk"] == result["baseline_risk"]["p0"]
        assert result["forest_plots"]["log"].startswith("data:image/png;base64,")
        replies.append(result)
    all_races, specific = replies
    assert all_races["baseline_risk"]["p0"] == pytest.approx(0.014373)
    assert specific["baseline_risk"]["p0"] == pytest.approx(0.016829)
    assert all_races["sample_size"]["total"] != specific["sample_size"]["total"]
    source_fields = ("PMID", "Effect Size", "Lower CI", "Upper CI", "Sample Size", "Cases", "Ethnicity")
    assert [[s.get(k) for k in source_fields] for s in all_races["studies"]] == [
        [s.get(k) for k in source_fields] for s in specific["studies"]]
    for result in replies:
        for study in result["studies"]:
            assert study["Conversion Baseline Risk"] == result["baseline_risk"]["p0"]
            if backend._number(study.get("Cases")) is None:
                size = backend._number(str(study.get("Sample Size", "")).replace(",", ""))
                if size:
                    assert study["Estimated Cases"] == round(size * result["baseline_risk"]["p0"])
    assert hashlib.sha256(cache_path.read_bytes()).hexdigest() == before


def test_main_and_summary_serve_current_population_selector(client):
    for page in ("/", "/summary"):
        response = client.get(page)
        assert response.status_code == 200
        assert b'id="settings-race"' in response.data
        assert b'ethnicity-baseline-20260907' in response.data
    response = client.get("/static/seer-baseline.json")
    assert response.status_code == 200
    assert len(response.get_json()["races"]) == 8
