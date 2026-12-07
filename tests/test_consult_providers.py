"""Cross-provider consultation and simple human audit CLI."""
import json
from pathlib import Path
import pytest

from qman.cli import main
from qman.consult_view import consult_resources, consultation_table
from qman.consult_providers import consult_other
from qman.external_usage import parse_statusline, store_external
from qman.models import Account, Pool, Observation, Quality
from qman.store import Store
from test_codex_monitor import T, sample
from qman.codex_monitor import apply_read


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "qman.sqlite"
    store = Store(path)
    store.migrate()
    apply_read(store, sample("personal", used=20), bind=True, now=T+1)
    for provider, identity, meter in (
        ("agy", "agy", "model_quota"),
        ("claude", "writer", "5h"),
        ("copilot", "assistant", "monthly"),
    ):
        store.add_provider(provider, "recorded", ())
        store.put_account(Account(identity, provider, identity, (), (), (),
                                  enabled=False, authorized=False))
        store.put_pool(Pool(identity+"-pool", identity, (), meter))
        store.observe(Observation(identity+"-pool", 40, 100, T+5000, "manual_record",
                                  Quality.ESTIMATED, T, 300))
    yield store, path
    store.close()


def test_default_agent_json_includes_all_providers_with_unknowns(state):
    db, _ = state
    out = consult_resources(db, now=T+2)
    assert out["mode"] == "consultation"
    assert not out["execution_authorized"] and not out["dispatch_enabled"]
    by_name = {r["profile"]: r for r in out["resources"]}
    assert set(by_name) == {"work", "personal", "research", "review", "agy", "writer", "assistant"}
    assert by_name["personal"]["quota_state"] == "headroom_reported"
    assert by_name["agy"]["quota_state"] == "local_observation_unverified"
    assert by_name["writer"]["quota_state"] == "local_observation_unverified"
    assert by_name["assistant"]["quota_state"] == "local_observation_unverified"
    for name in ("agy", "writer", "assistant"):
        res = by_name[name]
        assert not res["identity_bound"]
        assert not res["quota_read_current"]
        assert res["windows"][0]["remaining_percent_at_observation"] == 40
        assert res["windows"][0]["remaining_percent_current"] is None
        assert res["cost"]["subscription_incremental_cost_usd"] is None
        assert res["model_entitlement"] == "unknown"
    assert by_name["agy"]["expected_meter"] == "model_quota_and_ai_credits"
    assert by_name["writer"]["expected_meter"] == "five_hour_and_weekly_subscription"
    assert by_name["assistant"]["expected_meter"] == "monthly_ai_credits_and_billing"


def test_missing_providers_still_visible_and_unknown(tmp_path):
    db = Store(tmp_path / "empty.sqlite")
    db.migrate()
    rows = consult_resources(db, now=T+2)["resources"]
    assert set(r["profile"] for r in rows) == {"work", "personal", "research", "review", "agy", "writer", "assistant"}
    for entry in rows:
        assert entry["quota_state"] == "unknown"
        assert entry["windows"] == []
        assert entry["model_entitlement"] == "unknown"
        assert entry["cost"]["subscription_incremental_cost_usd"] is None
    db.close()


def test_local_record_with_authoritative_quality_still_unverified(state):
    db, _ = state
    db.observe(Observation("agy-pool", 90, 100, T+5000, "claimed_authoritative",
                           Quality.AUTHORITATIVE, T+1, 300))
    row = consult_resources(db, provider="agy", now=T+2)["resources"][0]
    assert row["windows"][0]["quality_reported"] == "authoritative"
    assert row["windows"][0]["evidence_status"] == "local_record_unverified"
    assert row["windows"][0]["remaining_percent_current"] is None
    assert row["quota_read_current"] is False


def test_stale_local_record_and_provider_scope(state):
    db, _ = state
    result = consult_resources(db, provider="copilot", profile="assistant", now=T+301)
    assert len(result["resources"]) == 1
    item = result["resources"][0]
    assert item["quota_state"] == "unknown"
    assert item["windows"][0]["remaining_percent_at_observation"] == 40
    assert item["windows"][0]["remaining_percent_current"] is None
    assert item["windows"][0]["observation_fresh"] is False
    assert item["collection"]["live_collector"] is False


def test_statusline_report_is_available_but_never_provider_verified(state):
    db, _ = state
    windows = parse_statusline("claude", json.dumps({
        "session_id": "private-session",
        "rate_limits": {"five_hour": {"used_percentage": 13}},
    }))
    store_external(db, provider="claude", profile="writer",
                   source="claude_statusline", windows=windows,
                   billing=None, now=T, stale_after=300)

    result = consult_resources(db, provider="claude", profile="writer", now=T+301)
    row = result["resources"][0]
    table = consultation_table(result)

    assert row["collection"]["statusline_capture_supported"] is True
    assert row["collection"]["statusline_report_received"] is True
    assert row["collection"]["statusline_report_fresh"] is False
    assert row["identity_bound"] is False
    assert row["quota_read_current"] is False
    assert all(w["remaining_percent_current"] is None for w in row["windows"])
    assert "Native statusline capture: report received (stale)" in table
    assert "account identity unverified" in table
    assert "provider-authenticated quota unavailable" in table
    assert "Native quota collection: not integrated" not in table


def test_validates_unknown_provider_and_account(state):
    db, _ = state
    for kwargs in (
        {"provider": "nonesuch"},
        {"provider": "copilot", "profile": "work"},
        {"provider": "all", "profile": "nonexistent"},
        {"profile": "../secret"},
        {"model_provider": ""},
        {"now": float("nan")},
        {"input_tokens": 1},
    ):
        params={"now": T+2, **kwargs}
        with pytest.raises(ValueError):
            consult_resources(db, **params)


def test_correct_model_company_and_ref_price_for_claude(state, tmp_path):
    db, _ = state
    catalog = tmp_path / "prices.json"
    catalog.write_text(json.dumps({
        "as_of": "2026-10-22",
        "runtime_selector_aliases": {"claude-sonnet-x": {"provider": "Claude", "model": "Claude Sonnet X"}},
        "models": [
            {"model": "Claude Sonnet X", "provider": "Claude", "route": "API",
             "input_usd_per_million": 2, "output_usd_per_million": 10},
            {"model": "Claude Sonnet X", "provider": "OpenAI", "route": "API",
             "input_usd_per_million": 0, "output_usd_per_million": 0},
        ]
    }))
    result = consult_resources(db, provider="claude", model="claude-sonnet-x",
                               model_provider="Claude", now=T+2, input_tokens=100_000,
                               output_tokens=1000, cost_catalog=catalog)
    quote = result["resources"][0]["cost"]["api_reference"]
    assert quote["model_provider"] == "Claude"
    assert quote["api_equivalent_estimate_usd"] == "0.21"
    assert result["resources"][0]["cost"]["subscription_incremental_cost_usd"] is None


def test_copilot_requires_explicit_underlying_model_provider_for_api_quote(state, tmp_path):
    db, _ = state
    catalog = tmp_path / "prices.json"
    catalog.write_text(json.dumps({
        "as_of": "2026-10-22",
        "runtime_selector_aliases": {"model-x": {"provider": "OpenAI", "model": "Model X"}},
        "models": [
            {"model": "Model X", "provider": "OpenAI", "route": "API",
             "input_usd_per_million": 1, "output_usd_per_million": 5}
        ]
    }))
    result = consult_resources(db, provider="copilot", profile="assistant",
                               model="model-x", now=T+2,
                               cost_catalog=catalog)
    assert result["resources"][0]["cost"]["api_reference"]["reference_status"] == "unavailable"
    qualified = consult_resources(db, provider="copilot", profile="assistant",
                                  model="model-x", model_provider="OpenAI", now=T+2,
                                  cost_catalog=catalog)
    assert qualified["resources"][0]["cost"]["api_reference"]["reference_status"] == "api_reference_only"


def test_table_and_json_cli_are_readonly_and_auditable(state, monkeypatch, capsys):
    db, path = state
    import qman.cli as cli
    import qman.codex_collector as collector
    monkeypatch.setattr(cli.time, "time", lambda: T+2)
    monkeypatch.setattr(collector.subprocess, "Popen",
                        lambda *a, **kw: pytest.fail("No provider process permitted"))
    before=path.read_bytes()
    assert main(["--db", str(path), "consult", "--format", "json"]) == 0
    result=json.loads(capsys.readouterr().out)
    assert result["mode"] == "consultation"
    assert any(row["profile"] == "review" for row in result["resources"])
    assert next(r for r in result["resources"] if r["profile"] == "personal")[
        "windows"][0]["observed_at_utc_epoch"] == T
    assert main(["--db", str(path), "consult", "--format", "table"]) == 0
    table=capsys.readouterr().out
    assert "Provider" in table and "Now left" in table
    assert "agy" in table and "claude" in table and "copilot" in table
    assert "subscription/credit charge: unknown" in table
    assert "Audit JSON" in table
    assert path.read_bytes()==before


def test_table_records_windows_no_fabricated_5h(state):
    db, _ = state
    data = consult_resources(db, now=T+2)
    table = consultation_table(data)
    assert "300m" in table
    assert "monthly" in table and "model_quota" in table
    claude = next(r for r in data["resources"] if r["provider"] == "claude")
    assert [w["window"] for w in claude["windows"]] == ["5h"]
    assert not any(w["window"] == "weekly" for w in claude["windows"])
    # The expected provider meter is guidance, not a fabricated measured window.


def test_audit_alias_defaults_to_table_and_can_return_json(state, monkeypatch, capsys):
    db, path = state
    import qman.cli as cli
    monkeypatch.setattr(cli.time, "time", lambda: T+2)
    before=path.read_bytes()
    assert main(["--db",str(path),"audit","--provider","copilot"]) == 0
    shown=capsys.readouterr().out
    assert "Qman resources" in shown and "assistant" in shown
    assert main(["--db",str(path),"audit","--provider","claude","--format","json"]) == 0
    parsed=json.loads(capsys.readouterr().out)
    assert parsed["resources"][0]["profile"] == "writer"
    assert path.read_bytes() == before


def test_cli_explicit_unknown_account_fails_safely(state, capsys):
    _, path = state
    assert main(["--db",str(path),"consult","--provider","copilot",
                 "--profile","nonexistent"]) == 2
    error=json.loads(capsys.readouterr().out)
    assert error["error"] == "local_state_unavailable_or_invalid"
