"""Demo catalogue validation and benchmark alignment."""

import sys
from pathlib import Path

from app.demo_catalogue import API_TEMPLATES
from app.demo_catalogue_details import DETAILS, build_template_details


def test_all_demo_templates_meet_builder_requirements():
    assert {t["api_name"] for t in API_TEMPLATES} == set(DETAILS)

    for tpl in API_TEMPLATES:
        d = build_template_details(tpl)
        assert len(d["description"].split()) >= 500
        assert len(d["sample_requests"]) >= 3
        assert len(d["sample_responses"]) >= 3
        assert len(d["parameters"]) >= 1
        assert len(d["domain_tags"]) >= 1
        assert {s["scenario"] for s in d["sample_requests"]} >= {
            "valid",
            "edge_case",
            "error_case",
        }
        assert {p["name"] for p in d["parameters"]} == set(
            tpl["json_schema"]["properties"]
        )
        for p in d["parameters"]:
            assert p["example"] is not None and len(p["description"]) >= 10
        assert set(tpl["json_schema"].get("required", [])) <= set(
            d["sample_requests"][0]["request"]
        )
        assert d["response_schema"]["type"] == "object"


def test_seed_demo_and_benchmark_share_one_catalogue():
    repo_root = Path(__file__).resolve().parents[3]
    evals_dir = repo_root / "evals"
    if not evals_dir.exists():
        return
    sys.path.insert(0, str(evals_dir))
    import api_surface

    assert api_surface.API_TEMPLATES is API_TEMPLATES
