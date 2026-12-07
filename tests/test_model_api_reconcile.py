"""Read-only Qman model HTTP API and non-mutating reconciliation tests."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from qman.model_api import ModelAPIHandler, baseline, build_response, make_server
from qman.model_cards import load_model_cards
from qman.model_reconcile import family_version, scan, write_report
from qman.survey_store import write_verified_snapshot


def test_baseline_and_staleness(tmp_path):
    cards = load_model_cards()
    assert len(cards["models"]) == 36
    assert cards["baseline"] == "Claude Sonnet 5.5"
    assert "baseline_effort" not in cards
    row, cost = baseline(cards)
    assert (row["intelligence_index"], cost) == (55, 12)
    answer = build_response("scorecard", cards=cards, state_dir=tmp_path, now=100000)
    assert answer["last_card_update_date"] == "2026-11-24"
    assert answer["last_scan_utc"] is None
    assert answer["scan_stale"] is True
    luna, = [m for m in answer["models"] if m["model"] == "GPT-6 Luna"]
    assert luna["normalized_cost"] == pytest.approx(.6/12)
    assert luna["normalized_performance"] == pytest.approx(10*28/55)
    assert luna["account_access_verified"] is False
    selected = build_response("models", cards=cards,
                              filters={"model": "claude-haiku-5.5", "effort": "max"},
                              state_dir=tmp_path)
    assert selected["model_rows"] == 1
    assert selected["models"][0]["intelligence_index"] == 37


def test_api_read_only_and_auth_without_live_socket(tmp_path):
    def request(path="/v1/status", token="Bearer " + "x"*32, method="GET"):
        handler = object.__new__(ModelAPIHandler)
        handler.server = SimpleNamespace(access_token="x"*32, state_dir=tmp_path)
        handler.path = path
        handler.headers = {"Authorization": token}
        handler.wfile = io.BytesIO()
        response = {}
        handler.send_response = lambda code: response.update(code=code)
        handler.send_header = lambda key, value: response.update({key: value})
        handler.end_headers = lambda: None
        getattr(handler, "do_" + method)()
        return response["code"], json.loads(handler.wfile.getvalue())

    assert request(token="Bearer invalid")[0] == 401
    code, data = request()
    assert code == 200 and data["last_card_update_date"] == "2026-11-24"
    assert data["baseline"]["effort"] == "max with default fallback"
    assert request("/v1/models?model=claude-haiku-5.5&effort=max")[1]["model_rows"] == 1
    assert request("/v1/models?unexpected=1")[0] == 400
    assert request(method="POST")[0] == 405
    with pytest.raises(ValueError):
        make_server(host="0.0.0.0", token="x"*32)
    with pytest.raises(ValueError):
        make_server(token="weak")


def test_family_versions_do_not_merge_distinct_names():
    assert family_version("gpt-6.2-sol") == ("gpt-sol", (6, 2))
    assert family_version("gpt-6.1-sol") == ("gpt-sol", (6, 1))
    assert family_version("gpt-6.2-astra") == ("gpt-astra", (6, 2))
    assert family_version("models/gemini-4-neon") == ("gemini-neon", (4,))
    assert family_version("models/gemini-4-carbon") == ("gemini-carbon", (4,))


def test_scan_flags_new_versions_missing_and_promos_without_mutation(tmp_path):
    cards = load_model_cards()
    before = json.dumps(cards, sort_keys=True)
    # Catalog discovery is not entitlement or a verified price.
    write_verified_snapshot(tmp_path/"openai.json",
        records=[
            {"provider":"openai", "model_id":"gpt-6.3-sol"},
            {"provider":"openai", "model_id":"gpt-6.2-astra"},
            {"provider":"openai", "model_id":"gpt-6-luna"},
        ],
        source="https://api.openai.com/v1/models", verified_at=1000)
    write_verified_snapshot(tmp_path/"anthropic.json",
        records=[{"provider":"anthropic","model_id":"claude-haiku-5.5"}],
        source="https://api.anthropic.com/v1/models", verified_at=1000)
    result=scan(cards, tmp_path, now=1001)
    assert result["status"] == "partial"  # other provider evidence absent
    assert any(item["kind"] == "newer_version_candidate"
               and item["model_id"] == "gpt-6.3-sol" for item in result["change_candidates"])
    assert any(item["kind"] == "not_listed_retirement_unverified" for item in result["change_candidates"])
    assert result["policy"]["auto_change_model_cards"] is False
    assert json.dumps(cards, sort_keys=True) == before
    report=tmp_path/"reconciliation.json"
    write_report(report, result)
    assert json.loads(report.read_text())["last_card_update_date"] == "2026-11-24"
    assert report.stat().st_mode & 0o077 == 0


def test_promotion_expiry_does_not_change_card(tmp_path):
    cards=load_model_cards()
    cards["models"][0]["promo_end"]="2026-11-30"
    from datetime import datetime, timezone
    now=datetime(2026,11,20,tzinfo=timezone.utc).timestamp()
    result=scan(cards,tmp_path,now=now)
    assert any(e["kind"]=="promotion_expiring" and e["days_until_end"]==10
               for e in result["change_candidates"])
