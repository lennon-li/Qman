"""Adversarial cases from independent security audit (Work)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from qman.external_usage import (
    parse_copilot_org, parse_statusline, store_external,
)
from qman.store import Store
from qman.consult_view import consult_resources


@pytest.fixture
def db(tmp_path):
    store = Store(tmp_path / "security.db")
    store.migrate()
    yield store, tmp_path / "security.db"
    store.close()


def test_bigint_and_nonfinite_quota_return_bounded_value_error(db):
    for raw in (
        json.dumps({"product": "antigravity", "quota": {
            "x": {"remaining_fraction": 10**400}}}),
        json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": 10**400}}}),
        json.dumps({"rate_limits": {"five_hour": {
            "used_percentage": 2, "resets_at": 10**400}}}),
    ):
        with pytest.raises(ValueError):
            parse_statusline("agy" if '"product"' in raw else "claude", raw)


def test_copilot_rejects_wrong_currency_and_non_credit_unit():
    from test_audit_remediation import report
    for payload in (
        {**report(), "currency": "EUR"},
        report(unit="requests"),
        report(unit="minutes"),
        report(sku="Copilot Premium Request", unit="requests"),
    ):
        with pytest.raises(ValueError):
            parse_copilot_org(payload, "org-one", 2026, 10)
    payload = report()
    payload["usageItems"][0]["currency"] = "EUR"
    with pytest.raises(ValueError):
        parse_copilot_org(payload, "org-one", 2026, 10)


def test_billing_none_and_non_numeric_summary_cannot_be_stored(db):
    store, path = db
    before = path.read_bytes()
    with pytest.raises(ValueError):
        store_external(store, provider="copilot", profile="assistant",
                       source="github_org_ai_credit_usage", windows=[],
                       billing=None, now=1800000000)
    from test_audit_remediation import report
    good = parse_copilot_org(report(), "org-one", 2026, 10)
    bad = {**good, "net_credit_quantity_reported": "unsupported"}
    with pytest.raises(ValueError):
        store_external(store, provider="copilot", profile="assistant",
                       source="github_org_ai_credit_usage", windows=[],
                       billing=bad, now=1800000000)
    assert path.read_bytes() == before
    assert not list(store.db.execute("SELECT * FROM external_usage"))


def test_wrapper_ignores_malicious_shadow_package_from_calling_directory(db, tmp_path):
    store, path = db
    wrapper = Path(__file__).resolve().parents[1] / "scripts" / "qman-statusline"
    poison = tmp_path / "untrusted-workspace"
    (poison / "qman").mkdir(parents=True)
    marker = poison / "compromised"
    (poison / "qman" / "__init__.py").write_text(
        "from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('BAD')\n")
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 10},
            "seven_day": {"used_percentage": 20},
        }
    }
    result = subprocess.run(
        [str(wrapper), "claude", "writer"], cwd=poison,
        input=json.dumps(payload).encode(), capture_output=True, timeout=10,
        env={**os.environ, "QMAN_DB": str(path)},
    )
    assert result.returncode == 0
    assert b"five_hour:90% left" in result.stdout
    assert not marker.exists()
    assert b"BAD" not in result.stdout + result.stderr


def test_capture_stdin_open_pipe_times_out_without_hanging(db):
    store, path = db
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "qman.cli",
         "--db", str(path), "capture", "--provider", "claude",
         "--profile", "writer", "--statusline"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(
            Path(__file__).resolve().parents[1] / "src")},
    )
    try:
        # Valid JSON but no EOF: a defective producer must not hang forever.
        proc.stdin.write(json.dumps({"rate_limits": {
            "five_hour": {"used_percentage": 25}}}).encode())
        proc.stdin.flush()
        proc.wait(timeout=6)
        out, err = proc.stdout.read(), proc.stderr.read()
        assert proc.returncode == 3
        assert b"quota unavailable" in out
        assert b"Traceback" not in err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)


def test_capture_accepts_regular_file_stdin_without_epoll_eperm(db, tmp_path):
    store, dbpath = db
    incoming = tmp_path / "client-quota.json"
    incoming.write_text(json.dumps({
        "rate_limits": {
            "five_hour": {"used_percentage": 20},
            "seven_day": {"used_percentage": 40},
        }, "session_id": "DO-NOT-PERSIST",
    }))
    with incoming.open("rb") as stream:
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "qman.cli",
             "--db", str(dbpath), "capture", "--provider", "claude",
             "--profile", "writer", "--statusline"],
            stdin=stream, capture_output=True, timeout=6,
            env={**os.environ, "PYTHONPATH": str(
                Path(__file__).resolve().parents[1] / "src")},
        )
    assert proc.returncode == 0
    assert b"five_hour:80% left" in proc.stdout
    assert b"seven_day:60% left" in proc.stdout
    assert b"DO-NOT-PERSIST" not in dbpath.read_bytes()


def test_regular_file_stdin_has_same_input_size_limit(db, tmp_path):
    store, dbpath = db
    incoming = tmp_path / "oversized.json"
    incoming.write_bytes(b"x" * (131072 + 1))
    with incoming.open("rb") as stream:
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "qman.cli",
             "--db", str(dbpath), "capture", "--provider", "agy",
             "--profile", "agy", "--statusline"],
            stdin=stream, capture_output=True, timeout=6,
            env={**os.environ, "PYTHONPATH": str(
                Path(__file__).resolve().parents[1] / "src")},
        )
    assert proc.returncode == 3
    assert b"quota unavailable" in proc.stdout
    assert b"Traceback" not in proc.stderr
