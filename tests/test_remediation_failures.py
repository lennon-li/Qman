"""Specific, safe, actionable failures; no provider text, secrets or SQL in public output."""
import json
import sqlite3
import subprocess
import time

import pytest

from cli_harness import run_cli, run_json
from qman import copilot_collector as c
from qman.codex_collector import CollectionError
from qman.contract import validate
from qman.failures import REASONS, classify, ledger_reason, safe_reason, state_failure
from qman.live_consult import consult_live
from qman.store import Store
from test_copilot_native_collector import install_sdk

FORBIDDEN = ("SYNTHETIC_SECRET", "Traceback", "SELECT ", "sqlite3", "/home/", "other-user")


def copilot_row(out):
    return next(r for r in out["agents"] if r["provider"] == "copilot")


def test_every_reason_is_fully_specified_and_safe():
    categories = set()
    for reason, (category, retryable, action) in REASONS.items():
        assert reason == reason.lower() and category and isinstance(retryable, bool)
        assert action and not any(bad in action for bad in FORBIDDEN)
        categories.add(category)
    assert {"timeout", "identity", "schema_protocol", "missing_runtime", "auth", "consent",
            "deadline"} <= categories


def test_unknown_or_hostile_reasons_collapse_to_a_fixed_code():
    for hostile in ("token=SYNTHETIC_SECRET", "x" * 1000, None, 5, ["a"], "TIMEOUT"):
        info = classify(hostile)
        assert info["reason"] == "unclassified_failure" == safe_reason(hostile)
        assert "SYNTHETIC_SECRET" not in json.dumps(info)


@pytest.mark.parametrize("reason", sorted(r for r, (cat, *_ ) in REASONS.items()
                                           if cat in {"timeout", "identity", "auth", "transport",
                                                      "schema_protocol", "missing_runtime", "provider"}
                                           and not r.startswith("native_copilot")))
def test_codex_collector_reasons_survive_into_live_output(monkeypatch, reason):
    monkeypatch.setattr("qman.live_consult.collect_profile",
                        lambda *a, **k: (_ for _ in ()).throw(CollectionError(reason)))
    out = consult_live(provider="codex", profile="personal", allow_managed_refresh=True)
    row = out["agents"][0]
    assert row["reason"] == reason
    assert row["failure"] == classify(reason)
    assert out["resources"][0]["failure"]["reason"] == reason
    assert validate(out) == []
    assert out["acquisition"] == {**out["acquisition"], "attempted": 1, "failed": 1, "succeeded": 0}


def test_codex_provider_text_is_never_echoed(monkeypatch):
    monkeypatch.setattr("qman.live_consult.collect_profile", lambda *a, **k: (_ for _ in ()).throw(
        CollectionError("token=SYNTHETIC_SECRET /home/x/.codex/auth.json")))
    out = consult_live(provider="codex", profile="personal", allow_managed_refresh=True)
    assert out["agents"][0]["reason"] == "unclassified_failure"
    assert not any(bad in json.dumps(out) for bad in FORBIDDEN)


@pytest.mark.parametrize("options,reason", [
    ({"identity": "other-user"}, "native_copilot_identity_failed"),
    ({"auth_type": "env"}, "native_copilot_identity_failed"),
    ({"version": "other"}, "native_copilot_version_failed"),
    ({"last": "other-user"}, "native_copilot_identity_failed"),
    ({"failure": True}, "native_copilot_quota_failed"),
])
def test_copilot_stage_failures_keep_their_specific_reason(tmp_path, monkeypatch, options, reason):
    install_sdk(tmp_path, monkeypatch, **options)
    out = consult_live(provider="copilot")
    row = copilot_row(out)
    assert row["reason"] == reason and row["reason"] != "native_copilot_unavailable_or_invalid"
    assert row["failure"] == classify(reason)
    assert not any(bad in json.dumps(out) for bad in FORBIDDEN)


def test_copilot_missing_runtime_is_distinguished(tmp_path, monkeypatch):
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path)
    out = consult_live(provider="copilot")
    row = copilot_row(out)
    assert row["reason"] == "native_copilot_unavailable"
    assert row["failure"]["category"] == "missing_runtime"


def test_copilot_startup_oserror_is_classified_not_swallowed(tmp_path, monkeypatch):
    install_sdk(tmp_path, monkeypatch)
    def boom(*a, **k):
        raise PermissionError("secret path /home/x")
    monkeypatch.setattr(c.subprocess, "Popen", boom)
    out = consult_live(provider="copilot")
    assert copilot_row(out)["reason"] == "native_copilot_startup_failed"
    assert "/home/x" not in json.dumps(out)


def test_copilot_timeout_and_cleanup_use_the_caller_budget(tmp_path, monkeypatch):
    install_sdk(tmp_path, monkeypatch)
    real_popen = subprocess.Popen
    started = []
    def launch(argv, **kwargs):
        import sys
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        started.append(proc)
        return proc
    monkeypatch.setattr(c.subprocess, "Popen", launch)
    begin = time.monotonic()
    out = consult_live(provider="copilot", provider_timeout_seconds=0.6, deadline_seconds=5)
    assert time.monotonic() - begin < 6
    assert copilot_row(out)["reason"] == "native_copilot_timeout"
    assert copilot_row(out)["failure"]["retryable"] is True
    assert started and started[0].poll() is not None and started[0].stdout.closed


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), 121, True, "5"])
def test_native_quota_rejects_invalid_timeouts_before_starting_anything(monkeypatch, timeout):
    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(ValueError):
        c.native_quota(timeout=timeout)


@pytest.mark.parametrize("error,code,retryable", [
    (FileNotFoundError(), "database_missing", False),
    (PermissionError(), "database_unreadable", False),
    (sqlite3.OperationalError("database is locked"), "database_locked", True),
    (sqlite3.OperationalError("no such table: account"), "database_schema_missing_or_outdated", False),
    (sqlite3.DatabaseError("file is not a database"), "database_corrupt_or_not_sqlite", False),
    (ValueError("anything"), "database_schema_or_content_invalid", False)])
def test_state_failures_are_classified_without_message_leakage(error, code, retryable):
    assert state_failure(error) == (code, retryable)
    assert ledger_reason(error) in REASONS


def test_cached_cli_errors_are_json_with_reason_and_no_leaks(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"garbage" * 100)
    code, out, proc = run_json(tmp_path, "--db", str(bad), "consult", record=False)
    assert code == 2 and out["error"] == "local_state_unavailable_or_invalid"
    assert out["reason"] == "database_corrupt_or_not_sqlite" and out["retryable"] is False
    combined = proc.stdout + proc.stderr
    assert str(bad) not in combined and "sqlite3" not in combined and "SELECT" not in combined
    assert "file is not a database" not in combined
    code, out, _ = run_json(tmp_path, "--db", str(tmp_path / "nope.db"), "consult", "--format", "json",
                            record=False)
    assert code == 2 and out["reason"] in {"database_missing", "database_schema_missing_or_outdated"}


def test_store_closes_its_connection_when_open_checks_fail(tmp_path, monkeypatch):
    path = tmp_path / "plain.db"
    sqlite3.connect(path).close()
    opened = []
    real = sqlite3.connect
    def tracking(*args, **kwargs):
        connection = real(*args, **kwargs)
        opened.append(connection)
        return connection
    monkeypatch.setattr("qman.store.sqlite3.connect", tracking)
    with pytest.raises((sqlite3.Error, ValueError)):
        Store(path, readonly=True)
    assert opened
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("select 1")


def test_unexpected_programming_errors_are_not_silently_swallowed(monkeypatch):
    monkeypatch.setattr("qman.live_consult.collect_profile",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        consult_live(provider="codex", profile="personal", allow_managed_refresh=True)


def test_dead_unconsented_refresh_helper_is_gone():
    import qman.cli as cli
    assert not hasattr(cli, "refresh_live_sources")
