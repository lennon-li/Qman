"""Consultation exposes quota headroom and dated cost, never routing approval."""
import json
from pathlib import Path

import pytest

from qman.cli import main
from qman.consult import consult_codex
from qman import codex_monitor as monitor
from qman.store import Store
from test_codex_monitor import T, sample


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "qman.sqlite"
    db = Store(path)
    db.migrate()
    for profile, used in (("work", 100), ("personal", 1), ("research", 10), ("review", 25)):
        monitor.apply_read(db, sample(profile, used=used), bind=True, now=T+1)
    yield db, path
    db.close()


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({
        "as_of": "2026-10-15",
        "models": [
            {"route": "API", "provider": "OpenAI", "model": "GPT-6.1 Sol",
             "input_usd_per_million": 2, "output_usd_per_million": 10},
            {"route": "API", "provider": "Another", "model": "GPT-6.1 Sol",
             "input_usd_per_million": 0, "output_usd_per_million": 0}
        ],
    }))
    return path


def test_profiles_report_separate_5h_and_weekly_headroom(state):
    db, _ = state
    data = consult_codex(db, now=T+2)
    rows = {r["profile"]: r for r in data["resources"]}
    assert set(rows) == {"work", "personal", "research", "review"}
    assert data["authorization_owner"] == "orchestrator"
    assert not data["execution_authorized"] and not data["dispatch_enabled"]
    assert rows["work"]["quota_state"] == "exhausted_observed"
    assert rows["personal"]["quota_state"] == "headroom_reported"
    assert rows["research"]["quota_state"] == "headroom_reported"
    assert rows["review"]["windows"][0]["remaining_percent_current"] == 75
    primary = rows["personal"]["windows"][0]
    secondary = rows["personal"]["windows"][1]
    assert (primary["duration_minutes"], primary["used_percent_observed"],
            primary["remaining_percent_current"]) == (300, 1, 99)
    assert (secondary["duration_minutes"], secondary["used_percent_observed"],
            secondary["remaining_percent_current"]) == (10080, 45, 55)
    assert rows["work"]["windows"][0]["remaining_percent_current"] == 0
    assert primary["resets_at_utc_epoch"] == T + 5000
    assert primary["fresh_until_utc_epoch"] == T + 300
    for row in rows.values():
        assert row["model_entitlement"] == "unknown"
        assert row["cost"]["subscription_incremental_cost_usd"] is None
        assert row["cost"]["subscription_quota_units_per_call"] is None
        assert row["concurrency"]["provider_active_sessions"] is None


def test_stale_and_failed_collection_never_show_current_headroom(state):
    db, _ = state
    data = consult_codex(db, ("personal",), now=T+301)["resources"][0]
    assert data["quota_state"] == "unknown"
    primary = data["windows"][0]
    assert primary["used_percent_observed"] == 1
    assert primary["remaining_percent_at_observation"] == 99
    assert primary["remaining_percent_current"] is None
    # Exhaustion latch remains a conservative exclusion, not an assertion
    # that the window is currently zero after an unverified reset.
    work = consult_codex(db, ("work",), now=T+8000)["resources"][0]
    assert work["quota_state"] == "exhausted_observed"
    assert work["windows"][0]["remaining_percent_current"] is None
    db.db.execute("UPDATE codex_collection_attempt SET outcome='timeout', category='transport'"
                  " WHERE account_id='personal'")
    failed = consult_codex(db, ("personal",), now=T+2)["resources"][0]
    assert failed["quota_state"] == "unknown"
    assert failed["windows"][0]["remaining_percent_current"] is None


def test_api_reference_dollars_are_not_subscription_charges(state, catalog):
    db, _ = state
    result = consult_codex(
        db, ("research",), now=T+2, model="gpt-6.1-sol",
        cost_catalog=catalog, input_tokens=200_000, output_tokens=10_000)
    cost = result["resources"][0]["cost"]
    api = cost["api_reference"]
    assert api["reference_status"] == "api_reference_only"
    assert api["source_as_of"] == "2026-10-15"
    assert api["input_usd_per_million"] == "2"
    assert api["output_usd_per_million"] == "10"
    assert api["api_equivalent_estimate_usd"] == "0.5"
    assert cost["subscription_incremental_cost_usd"] is None
    assert "do not determine" in cost["billing_notice"]


@pytest.mark.parametrize("model,estimate", [("gemini-4-hydrogen", "0.375"), ("gemini-4-argon", "1")])
def test_packaged_gemini_consultation_uses_vertex_list_rates(state, model, estimate):
    db, _ = state
    result = consult_codex(db, ("research",), now=T+2, model=model,
                           input_tokens=200_000, output_tokens=10_000)
    api = result["resources"][0]["cost"]["api_reference"]
    assert api["reference_reason"] == "exact_match"
    assert api["model_provider"] == "Gemini"
    assert api["api_equivalent_estimate_usd"] == estimate


def test_missing_or_ambiguous_api_price_stays_unknown(state, catalog):
    db, _ = state
    default = consult_codex(db, ("research",), now=T+2, model="gpt-6.1-sol")
    assert default["resources"][0]["cost"]["api_reference"]["reference_status"] == "unavailable"
    for path, model in ((None, "nonexistent"), (catalog, "nonexistent"),
                        (catalog, None), (catalog.parent / "missing.json", "gpt-6.1-sol")):
        quote = consult_codex(db, ("research",), now=T+2, model=model,
                              cost_catalog=path)["resources"][0]["cost"]["api_reference"]
        assert quote["reference_status"] == "unavailable"
    # Duplicate rate rows must not be arbitrarily selected.
    payload = json.loads(catalog.read_text())
    payload["models"].append(payload["models"][0])
    catalog.write_text(json.dumps(payload))
    quote = consult_codex(db, ("research",), now=T+2, model="gpt-6.1-sol",
                          cost_catalog=catalog)["resources"][0]["cost"]["api_reference"]
    assert quote["reference_status"] == "unavailable"


def test_readonly_cached_consult_starts_no_codex_and_does_not_modify_db(state, catalog, monkeypatch, capsys):
    db, path = state
    import qman.cli as cli
    import qman.codex_collector as collector
    monkeypatch.setattr(cli.time, "time", lambda: T+2)
    monkeypatch.setattr(collector.subprocess, "Popen", lambda *a, **kw: pytest.fail("Codex launched"))
    before = path.read_bytes()
    assert main(["--db", str(path), "consult", "--profile", "research",
                 "--model", "gpt-6.1-sol", "--cost-catalog", str(catalog)]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["mode"] == "consultation"
    assert response["resources"][0]["windows"][0]["remaining_percent_current"] == 90
    assert response["resources"][0]["cost"]["api_reference"]["reference_status"] == "api_reference_only"
    assert path.read_bytes() == before


def test_invalid_tokens_and_time_rejected(state):
    db, _ = state
    for value in (-1, True, 1_000_000_001):
        with pytest.raises(ValueError):
            consult_codex(db, now=T+2, input_tokens=value, output_tokens=0)
    with pytest.raises(ValueError):
        consult_codex(db, now=T+2, input_tokens=100)
    for timestamp in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            consult_codex(db, now=timestamp)


def test_no_bound_account_means_unknown(tmp_path):
    db = Store(tmp_path / "empty.sqlite")
    db.migrate()
    data = consult_codex(db, now=T+2)
    assert all(r["quota_state"] == "unknown" for r in data["resources"])
    assert all(r["windows"] == [] for r in data["resources"])
    assert all(r["concurrency"]["qman_configured_limit"] is None for r in data["resources"])
    db.close()


def test_qman_lease_count_is_not_provider_concurrency(state):
    db, _ = state
    db.db.execute(
        "INSERT INTO lease VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("lease-1", "research", "host-a", "codex", "session", "key", "fp",
         "[]", T+100, T, "active", "{}"))
    row = consult_codex(db, ("research",), now=T+2)["resources"][0]
    assert row["concurrency"]["qman_active_leases"] == 1
    assert row["concurrency"]["provider_active_sessions"] is None
    assert consult_codex(db, ("research",), now=T+101)["resources"][0][
        "concurrency"]["qman_active_leases"] == 0



def test_fresh_provider_permission_denial_is_distinct_from_remaining_quota(state):
    db, _ = state
    monitor.apply_read(db, sample("personal", used=1, permission=False, at=T+3), now=T+4)
    row = consult_codex(db, ("personal",), now=T+5)["resources"][0]
    assert row["quota_state"] == "permission_denied"
    assert row["ordinary_usage_allowed"] is False
    assert row["windows"][0]["remaining_percent_current"] == 99
    assert row["quota_reason"] == "provider_ordinary_usage_denied"
    assert row["model_entitlement"] == "unknown"


def test_reset_hint_never_claims_replenishment(state):
    db, _ = state
    row = consult_codex(db, ("personal",), now=T+2)["resources"][0]
    assert row["windows"][0]["seconds_until_reset_hint"] == 4998
    # Even if the clock has passed the reset hint, the stale measurement
    # cannot be revived or treated as refreshed.
    later = consult_codex(db, ("personal",), now=T+8000)["resources"][0]
    assert later["windows"][0]["seconds_until_reset_hint"] is None
    assert later["windows"][0]["remaining_percent_current"] is None
