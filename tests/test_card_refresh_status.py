import json
from pathlib import Path

from qman.model_inventory import inventory, models_table
from qman.model_api import status_metadata
from qman.model_cards import load_model_cards
from qman.card_refresh_status import read_status


def test_qman_exposes_daily_refresh_status_and_staleness(tmp_path, monkeypatch):
    cards = load_model_cards()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    state = tmp_path / ".local/state/qman"
    state.mkdir(parents=True)
    report = {"schema_version": 1, "status": "partial", "finished_at_utc_epoch": 1000,
              "sources": {"openai": "updated"},
              "promotion_candidates": [{"source": "openai", "tier": "Fast promotion", "model_ids": ["gpt-6.2-sol"]}],
              "coverage": {"total_rows": 33, "benchmark_verified_rows": 23, "performance_verified_rows": 29, "price_checked_rows": 32,
                           "go_allowance_total_rows": 17, "go_allowance_listed_rows": 16}}
    (state / "card-refresh-report.json").write_text(json.dumps(report))
    result = inventory(now=1001)
    assert result["card_refresh"]["status"] == "partial"
    assert result["card_refresh"]["stale"] is False
    assert result["card_refresh"]["promotion_candidates"][0]["tier"] == "Fast promotion"
    assert "23/33" in models_table(result)
    assert "performance 29/33" in models_table(result)
    assert "Go allowances 16/17" in models_table(result)
    assert "Fast promotion" in models_table(result)
    api = status_metadata(cards, state_dir=state, now=1001)
    assert api["card_refresh"]["coverage"]["price_checked_rows"] == 32
    assert inventory(now=1000 + 40 * 3600)["card_refresh"]["stale"] is True


def test_invalid_or_future_report_is_not_treated_as_fresh(tmp_path):
    path = tmp_path / "card-refresh-report.json"
    path.write_text(json.dumps({"schema_version": 1, "status": "complete", "finished_at_utc_epoch": 2000,
                                "sources": {}, "coverage": {}}))
    assert read_status(tmp_path, now=1000)["status"] == "invalid"
    path.unlink()
    path.symlink_to(tmp_path / "missing")
    assert read_status(tmp_path, now=1000)["status"] == "invalid"


def test_table_names_sources_that_failed_to_refresh():
    result = {"card_refresh": {"status": "partial", "stale": False,
                               "coverage": {"total_rows": 1, "benchmark_verified_rows": 1, "price_checked_rows": 0},
                               "sources": {"openai": "fetch_failed", "benchmark": "updated"}},
              "model_cards_and_api_cost_reference": {"models": []}}
    table = models_table(result)
    assert "openai: fetch_failed" in table
    assert "benchmark: updated" not in table


def test_report_with_control_characters_is_rejected(tmp_path):
    path = tmp_path / "card-refresh-report.json"
    path.write_text(json.dumps({"schema_version": 1, "status": "partial", "finished_at_utc_epoch": 1000,
                                "sources": {}, "coverage": {},
                                "promotion_candidates": [{"source": "openai", "tier": "promo\u001b[31m", "model_ids": []}]}))
    assert read_status(tmp_path, now=1001)["status"] == "invalid"
