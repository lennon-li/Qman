"""Live consultation honors the selected state and reports the evidence it used."""
import hashlib
import json
import os
import sqlite3
import time

import pytest

from cli_harness import run_cli, run_json
from qman.consult_view import consult_resources
from qman.external_usage import parse_statusline, store_external
from qman.live_consult import consult_live, live_consultation_table
from qman.store import Store

CLAUDE = ("claude", "writer", "claude_statusline")
AGY = ("agy", "agy", "agy_statusline")


def payload(used, provider="claude"):
    if provider == "agy":
        return json.dumps({"product": "antigravity", "quota": {"pro": {
            "remaining_fraction": (100 - used) / 100, "reset_time": time.time() + 3600}}})
    return json.dumps({"rate_limits": {
        "five_hour": {"used_percentage": used, "resets_at": time.time() + 3600},
        "seven_day": {"used_percentage": used, "resets_at": time.time() + 86400}}})


def seed(path, used, *, age=0.0, provider="claude", profile="writer"):
    store = Store(path)
    store.migrate()
    now = time.time() - age
    store_external(store, provider=provider, profile=profile, source=f"{provider}_statusline",
                   windows=parse_statusline(provider, payload(used, provider)), billing=None, now=now)
    store.close()


def claude_row(out):
    return next(r for r in out["agents"] if r["provider"] == "claude")


def live(tmp_path, *args, global_args=(), env=None):
    code, out, proc = run_json(tmp_path, *global_args, "consult", "--live", "--format", "json",
                               "--provider", "claude", *args, extra_env=env, record=False)
    assert code == 0, proc.stderr
    return out


def remaining(row):
    return {w["bucket_id"]: w["remaining_percent"] for w in row["windows"]}


def test_explicit_db_is_honored_and_reported(tmp_path):
    seed(tmp_path / "explicit.db", 10)
    out = live(tmp_path, global_args=("--db", str(tmp_path / "explicit.db")))
    row = claude_row(out)
    assert remaining(row) == {"five_hour": 90.0, "seven_day": 90.0}
    assert row["evidence_source"] == "local_statusline_ledger" and row["live"] is False
    assert out["database_used"] is True
    assert out["database"] == {"selected": True, "origin": "cli_option", "state": "read",
                               "used_for_resources": True}


def test_distinct_default_and_explicit_databases_are_not_mixed(tmp_path):
    seed(tmp_path / "env.db", 70)
    seed(tmp_path / "explicit.db", 10)
    env = {"QMAN_DB": str(tmp_path / "env.db")}
    by_env = live(tmp_path, env=env)
    assert remaining(claude_row(by_env))["five_hour"] == 30.0
    assert by_env["database"]["origin"] == "QMAN_DB"
    by_flag = live(tmp_path, global_args=("--db", str(tmp_path / "explicit.db")), env=env)
    assert remaining(claude_row(by_flag))["five_hour"] == 90.0
    assert by_flag["database"]["origin"] == "cli_option"


def test_live_consult_ignores_cwd_database_and_flags_it(tmp_path):
    home_db = tmp_path / "cli-home" / ".qman" / "qman.db"
    home_db.parent.mkdir(parents=True)
    seed(home_db, 50)
    out = live(tmp_path)
    assert out["database"]["origin"] == "home_default"
    assert "cwd_qman_db_ignored" not in out["database"]
    assert remaining(claude_row(out))["five_hour"] == 50.0
    seed(tmp_path / "qman.db", 20)
    out = live(tmp_path)
    assert out["database"]["origin"] == "home_default"
    assert out["database"]["cwd_qman_db_ignored"] is True
    assert remaining(claude_row(out))["five_hour"] == 50.0


def test_strict_live_ignores_every_database_and_says_so(tmp_path):
    seed(tmp_path / "qman.db", 10)
    out = live(tmp_path, "--strict-live")
    row = claude_row(out)
    assert out["database_used"] is False
    assert out["database"] == {"selected": False, "origin": "strict_live_disabled",
                               "state": "not_selected", "used_for_resources": False}
    assert row["status"] == "unavailable" and row["windows"] == []
    assert row["evidence_source"] == "none"
    assert row["reason"] == "claude_credentials_unavailable"


def test_strict_live_conflicts_with_explicit_db(tmp_path):
    seed(tmp_path / "a.db", 10)
    code, out, _ = run_json(tmp_path, "--db", str(tmp_path / "a.db"), "consult", "--live",
                            "--strict-live", record=False)
    assert code == 2 and out["reason"] == "strict_live_conflicts_with_db"


def test_missing_database_reports_state_not_a_quota(tmp_path):
    out = live(tmp_path, global_args=("--db", str(tmp_path / "absent.db")))
    row = claude_row(out)
    assert out["database_used"] is False and out["database"]["state"] == "missing"
    assert row["reason"] == "local_ledger_missing" and row["windows"] == []
    assert row["failure"]["category"] == "missing_state"
    assert not (tmp_path / "absent.db").exists(), "live consult must never create state"


@pytest.mark.parametrize("content,state", [(b"not a database" * 50, "unreadable"),
                                            (b"", "invalid")])
def test_corrupt_or_empty_database_is_classified_without_leaking(tmp_path, content, state):
    bad = tmp_path / "bad.db"
    bad.write_bytes(content)
    out = live(tmp_path, global_args=("--db", str(bad)))
    row = claude_row(out)
    assert row["reason"].startswith("local_ledger_") and row["windows"] == []
    assert out["database_used"] is False
    text = json.dumps(out)
    assert str(bad) not in text and "sqlite" not in text.lower() and "SELECT" not in text


def test_foreign_sqlite_schema_is_invalid_not_trusted(tmp_path):
    foreign = tmp_path / "foreign.db"
    con = sqlite3.connect(foreign)
    con.execute("create table accounts(x)")
    con.commit()
    con.close()
    out = live(tmp_path, global_args=("--db", str(foreign)))
    assert claude_row(out)["reason"] in {"local_ledger_invalid", "local_ledger_unreadable"}
    assert out["database_used"] is False


def test_locked_database_returns_within_budget_with_retryable_reason(tmp_path):
    path = tmp_path / "locked.db"
    seed(path, 10)
    blocker = sqlite3.connect(path, isolation_level=None)
    blocker.execute("PRAGMA locking_mode=EXCLUSIVE")
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        start = time.monotonic()
        out = live(tmp_path, "--deadline", "3", global_args=("--db", str(path)))
        assert time.monotonic() - start < 12
    finally:
        blocker.rollback()
        blocker.close()
    row = claude_row(out)
    assert row["reason"] == "local_ledger_locked" and row["failure"]["retryable"] is True
    assert out["database"]["state"] == "locked" and out["database_used"] is False


def test_stale_capture_is_labeled_stale_and_not_current(tmp_path):
    seed(tmp_path / "s.db", 10, age=3600)
    out = live(tmp_path, global_args=("--db", str(tmp_path / "s.db")))
    row = claude_row(out)
    assert row["status"] == "statusline_stale" and row["reason"] == "statusline_stale"
    assert all(w["observation_fresh"] is False for w in row["windows"])
    resource = next(r for r in out["resources"] if r["provider"] == "claude")
    assert resource["freshness"]["state"] == "stale"
    assert all(w["remaining_percent_current"] is None for w in resource["windows"])
    assert all(w["remaining_percent_at_observation"] == 90.0 for w in resource["windows"])


def test_statusline_rows_are_never_marked_live_and_never_provider_verified(tmp_path):
    seed(tmp_path / "f.db", 10)
    out = live(tmp_path, global_args=("--db", str(tmp_path / "f.db")))
    resource = next(r for r in out["resources"] if r["provider"] == "claude")
    assert resource["live"] is False and resource["quota_read_current"] is False
    assert resource["identity_assurance"] == "unverified"
    assert resource["quota_state"] == "client_reported_unverified"


def test_agy_and_claude_are_selected_independently_by_profile(tmp_path):
    seed(tmp_path / "m.db", 10, provider="claude", profile="writer")
    seed(tmp_path / "m.db", 60, provider="agy", profile="agy")
    code, out, _ = run_json(tmp_path, "--db", str(tmp_path / "m.db"), "consult", "--live",
                            "--format", "json", "--profile", "agy", record=False)
    assert code == 0 and [r["provider"] for r in out["agents"]] == ["agy"]
    assert remaining(out["agents"][0])["pro"] == 40.0


def test_cached_and_live_agree_for_the_same_database(tmp_path):
    path = tmp_path / "same.db"
    seed(path, 25)
    store = Store(path)
    cached = consult_resources(store, provider="claude", profile="writer", now=time.time())
    store.close()
    live_out = live(tmp_path, global_args=("--db", str(path)))
    c = {w["bucket_id"]: w["remaining_percent_at_observation"] for w in cached["resources"][0]["windows"]}
    assert c == remaining(claude_row(live_out))


def test_live_consult_never_writes_the_selected_database(tmp_path):
    path = tmp_path / "ro.db"
    seed(path, 10)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    os.chmod(path, 0o444)
    out = live(tmp_path, global_args=("--db", str(path)))
    assert out["database_used"] is True
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert not list(tmp_path.glob("ro.db-*")), "no journal/WAL side files"


def test_table_labels_match_json_state(tmp_path):
    seed(tmp_path / "t.db", 10)
    proc = run_cli(tmp_path, "--db", str(tmp_path / "t.db"), "consult", "--live", "--format", "table",
                   "--provider", "claude", record=False)
    assert "no database used" not in proc.stdout and "DB Bypassed" not in proc.stdout
    assert "statusline" in proc.stdout.lower()
    strict = run_cli(tmp_path, "consult", "--live", "--strict-live", "--format", "table",
                     "--provider", "claude", record=False)
    assert "no database used" in strict.stdout


def test_library_without_db_never_reads_any_default_database(tmp_path, monkeypatch):
    home = tmp_path / ".qman"
    home.mkdir()
    seed(home / "qman.db", 10)
    seed(tmp_path / "qman.db", 10)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("QMAN_DB", str(tmp_path / "qman.db"))
    result = consult_live(provider="claude")
    row = result["agents"][0]
    assert result["database_used"] is False and result["database"]["selected"] is False
    assert row["status"] == "unavailable" and row["windows"] == []
    assert "no database used" in live_consultation_table(result)


def test_library_with_db_path_reads_only_that_path(tmp_path):
    seed(tmp_path / "x.db", 30)
    result = consult_live(provider="claude", db_path=tmp_path / "x.db", db_origin="library")
    assert result["database"]["origin"] == "library"
    assert remaining(result["agents"][0])["five_hour"] == 70.0
    assert result["agents"][0]["live"] is False
