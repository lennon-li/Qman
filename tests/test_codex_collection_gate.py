"""Synthetic regressions; these do not claim a successful live collection."""

import json
import subprocess

import pytest

from qman.cli import main
from qman.codex import classify_codex_error, normalize_codex_rate_limits
from qman.models import Account, Error
from qman.store import Store


def test_collection_without_consent_refuses_before_database_or_client_access(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("unsupported collection accessed a database or launched a process")

    monkeypatch.setattr("qman.cli.Store", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    db = tmp_path / "must-not-exist.sqlite"
    assert main(["--db", str(db), "codex", "collect"]) == 3
    result = json.loads(capsys.readouterr().out)
    assert result["error"] == "managed_refresh_consent_required"
    assert result["live_integrations"] is False
    assert not db.exists()


@pytest.mark.parametrize("info,expected", [
    ("unauthorized", Error.AUTH),
    ({"httpConnectionFailed": {"httpStatusCode": 401}}, Error.AUTH),
    ({"httpConnectionFailed": {"httpStatusCode": 403}}, Error.PERMISSION),
    ({"httpConnectionFailed": {"httpStatusCode": 429}}, Error.RATE_LIMIT),
    ({"httpConnectionFailed": {}}, Error.TRANSPORT),
    ("newUnknownFailure", Error.UNKNOWN),
])
def test_failures_supply_no_quota_or_account_evidence(info, expected):
    # Raw text is deliberately hostile; it is neither logged nor classified.
    event = {"method": "error", "params": {"error": {
        "codexErrorInfo": info, "message": "Bearer synthetic-secret-marker"}}}
    assert classify_codex_error(event) == expected
    snapshot = normalize_codex_rate_limits(event, observed_at=1000, stale_after=300)
    assert snapshot.windows == ()
    assert snapshot.account_id is None
    assert snapshot.ordinary_usage_allowed is None


def test_status_preserves_stale_windows_and_does_not_trust_mismatched_account(tmp_path, capsys):
    db = tmp_path / "qman.sqlite"
    store = Store(db)
    store.migrate()
    store.add_provider("codex", "offline", ())
    store.put_account(Account("local-a", "codex", "opaque-a", (), (), ()))
    payload = {"accountId": "upstream-a", "ordinaryUsageAllowed": None,
               "rateLimits": {}, "rateLimitsByLimitId": {
                   "codex": {"primary": {"usedPercent": 25, "resetsAt": 5000,
                                          "windowDurationMins": 300},
                             "secondary": {"usedPercent": 60, "resetsAt": 9000,
                                            "windowDurationMins": 10080}},
                   "other": {"primary": {"usedPercent": 10}},
               }}
    snapshot = normalize_codex_rate_limits(payload, input_kind="read",
                                          observed_at=1000, stale_after=300)
    with pytest.raises(ValueError, match="binding"):
        store.codex_ingest("local-a", "wrong-account", snapshot, now=1000)
    assert store.db.execute("SELECT count(*) FROM codex_account_state").fetchone()[0] == 0
    store.codex_ingest("local-a", "upstream-a", snapshot, now=1000)
    old = store.db.execute("SELECT state FROM codex_account_state").fetchone()[0]
    store.close()
    assert main(["--db", str(db), "codex", "status", "--account", "local-a",
                 "--provider-account", "upstream-a"]) == 0
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["collection"]["supported"] is True
    assert result["codex"]["permission"] is None
    assert result["codex"]["candidate_ready"] is False
    assert len(result["codex"]["windows"]) == 3
    assert all(w["quota"] == "unknown" for w in result["codex"]["windows"])
    assert [w["resets_at"] for w in result["codex"]["windows"]] == [5000, 9000, None]
    assert "synthetic-secret-marker" not in output
    assert main(["--db", str(db), "codex", "collect"]) == 3
    capsys.readouterr()
    reader = Store(db, readonly=True)
    assert reader.db.execute("SELECT state FROM codex_account_state").fetchone()[0] == old
    reader.close()
