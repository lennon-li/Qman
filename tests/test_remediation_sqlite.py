"""SQLite fault tolerance and concurrent legitimate use through the real CLI."""
import hashlib
import json
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from cli_harness import run_cli, run_json
from qman.consult_view import consult_resources
from qman.contract import validate
from qman.store import Store
from test_remediation_provenance import payload, seed


def capture(tmp_path, db, used):
    return run_cli(tmp_path, "--db", str(db), "capture", "--provider", "claude", "--profile", "writer",
                   stdin=payload(used), record=False)


def test_concurrent_captures_and_live_and_cached_readers_never_corrupt_or_fail(tmp_path):
    db = tmp_path / "shared.db"
    seed(db, 5)
    jobs = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        for i in range(6):
            jobs.append(("capture", pool.submit(capture, tmp_path, db, 10 + i)))
            jobs.append(("live", pool.submit(run_json, tmp_path, "--db", str(db), "consult", "--live",
                                              "--provider", "claude", record=False)))
            jobs.append(("cached", pool.submit(run_json, tmp_path, "--db", str(db), "consult",
                                                "--provider", "claude", record=False)))
        results = [(kind, job.result(timeout=120)) for kind, job in jobs]
    for kind, result in results:
        if kind == "capture":
            assert result.returncode == 0, result.stderr or result.stdout
        else:
            code, out, proc = result
            assert code == 0 and validate(out) == [], proc.stdout
            row = next(r for r in out["resources"] if r["provider"] == "claude")
            assert row["windows"], "reader never observes a half-written state"
    check = sqlite3.connect(db)
    assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    check.close()


def test_readers_see_only_complete_values_during_capture_storm(tmp_path):
    db = tmp_path / "storm.db"
    seed(db, 5)
    allowed = {100.0 - used for used in range(5, 10)}
    with ThreadPoolExecutor(max_workers=8) as pool:
        writers = [pool.submit(capture, tmp_path, db, 5 + i) for i in range(5)]
        readers = [pool.submit(run_json, tmp_path, "--db", str(db), "consult", "--live",
                               "--provider", "claude", record=False) for _ in range(5)]
        for writer in writers:
            assert writer.result(timeout=120).returncode == 0
        for reader in readers:
            code, out, _ = reader.result(timeout=120)
            assert code == 0
            row = next(a for a in out["agents"] if a["provider"] == "claude")
            values = {w["remaining_percent"] for w in row["windows"]}
            assert values <= allowed and len(values) == 1


@pytest.mark.skipif(hasattr(os, 'geteuid') and os.geteuid() == 0, reason='root ignores file modes')
def test_read_only_database_is_consulted_but_capture_fails_safely(tmp_path):
    folder = tmp_path / "ro"
    folder.mkdir()
    db = folder / "ro.db"
    seed(db, 10)
    digest = hashlib.sha256(db.read_bytes()).hexdigest()
    os.chmod(db, 0o444)
    os.chmod(folder, 0o555)
    try:
        code, out, _ = run_json(tmp_path, "--db", str(db), "consult", "--provider", "claude",
                                record=False)
        proc = capture(tmp_path, db, 50)
    finally:
        os.chmod(folder, 0o755)
        os.chmod(db, 0o644)
    assert code == 0 and out["database_used"] is True
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr
    assert hashlib.sha256(db.read_bytes()).hexdigest() == digest


def test_locked_database_cached_consult_fails_with_retryable_json(tmp_path):
    db = tmp_path / "lock.db"
    seed(db, 10)
    blocker = sqlite3.connect(db, isolation_level=None)
    blocker.execute("PRAGMA locking_mode=EXCLUSIVE")
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        start = time.monotonic()
        code, out, proc = run_json(tmp_path, "--db", str(db), "consult", "--provider", "claude",
                                   record=False, timeout=60)
    finally:
        blocker.rollback()
        blocker.close()
    assert code == 2 and out["error"] == "local_state_unavailable_or_invalid"
    assert out["reason"] == "database_locked" and out["retryable"] is True
    assert time.monotonic() - start < 40


def test_missing_database_is_not_created_by_consult(tmp_path):
    code, out, _ = run_json(tmp_path, "--db", str(tmp_path / "absent.db"), "consult", record=False)
    assert code == 2 and out["error"] == "local_state_unavailable_or_invalid"


def test_malicious_and_oversized_statusline_input_is_rejected_without_writes(tmp_path):
    db = tmp_path / "evil.db"
    seed(db, 10)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    bad_inputs = [
        "x" * 200_000,
        '{"rate_limits": {"five_hour": {"used_percentage": NaN, "resets_at": 1}}}',
        '{"rate_limits": {"five_hour": {"used_percentage": 1e999}}}',
        '{"rate_limits": {"five_hour": {"used_percentage": 10}, "five_hour": {"used_percentage": 20}}}',
        '{"rate_limits": {"five_hour": {"used_percentage": -5}}}',
        '{"rate_limits": {"five_hour": {"used_percentage": 500}}}',
        "[" * 50000,
        "'; DROP TABLE external_usage; --",
    ]
    for text in bad_inputs:
        proc = run_cli(
            tmp_path, "--db", str(db), "capture", "--provider", "claude", "--profile", "writer",
            stdin=text, record=False)
        assert proc.returncode != 0, text[:40]
        assert "Traceback" not in proc.stderr
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    store = Store(db)
    assert store.db.execute("select count(*) from external_usage").fetchone()[0] >= 1
    store.close()


def test_duplicate_profile_capture_keeps_latest_complete_reading(tmp_path):
    db = tmp_path / "dup.db"
    seed(db, 10)
    assert capture(tmp_path, db, 40).returncode == 0
    store = Store(db)
    out = consult_resources(store, provider="claude", profile="writer", now=time.time())
    store.close()
    assert {w["remaining_percent_at_observation"] for w in out["resources"][0]["windows"]} == {60.0}
