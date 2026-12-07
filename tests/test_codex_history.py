"""Historical cached Codex exhausted latch when the live read is unavailable."""
import time

import pytest

from cli_harness import run_json
from qman.codex_collector import CollectionError
from qman.codex_monitor import apply_read
from qman.contract import validate
from qman.live_consult import consult_live, live_consultation_table
from qman.store import Store
from test_remediation_contract import codex_read


def failing_collector(monkeypatch, reason="timeout"):
    def collect(name, **kw):
        raise CollectionError(reason)
    monkeypatch.setattr("qman.live_consult.collect_profile", collect)


def db_with(tmp_path, profile="work", *, bind=True, used=100, age=0.0, reset_in=3600):
    path = tmp_path / "history.db"
    store = Store(path)
    store.migrate()
    apply_read(store, codex_read(profile, used=used, age=age, reset_in=reset_in),
               bind=bind, now=time.time())
    store.close()
    return path


def row(out, profile="work"):
    return next(r for r in out["resources"] if r["profile"] == profile)


def live(path, profile="work", **kw):
    return consult_live("codex", profile, db_path=str(path) if path else None,
                        db_origin="cli_option" if path else "strict_live_disabled", **kw)


def test_no_consent_surfaces_historical_latch_not_current(tmp_path):
    out = live(db_with(tmp_path))
    resource = row(out)
    history = resource["cached_exhausted_history"]
    assert validate(out) == []
    assert resource["quota_state"] == "exhausted_observed"
    assert resource["quota_reason"] == "historical_exhausted_latch_live_read_unavailable"
    assert resource["source_kind"] == "cached_ledger"
    assert history["state"] == "exhausted_historical"
    assert history["current"] is False and history["historical"] is True
    assert history["database_origin"] == "cli_option"
    assert history["comparison"]["classification"] == "live_read_unavailable_history_only"
    assert history["comparison"]["cache_overrides_native"] is False
    assert all(w.get("historical") is True for w in resource["windows"])
    assert all(w["remaining_percent_current"] is None for w in resource["windows"])
    assert "cached_exhausted_history" in out["database_consultation"]["used_for"]
    assert out["database_used"] is True
    assert "HISTORICAL" in live_consultation_table(out)


def test_native_failure_with_consent_still_labels_history(tmp_path, monkeypatch):
    failing_collector(monkeypatch)
    out = live(db_with(tmp_path), allow_managed_refresh=True)
    resource = row(out)
    assert resource["cached_exhausted_history"]["state"] == "exhausted_historical"
    assert resource["cached_exhausted_history"]["current"] is False


def test_absent_database_is_not_created_or_used(tmp_path):
    missing = tmp_path / "absent.db"
    out = consult_live("codex", "work", db_path=str(missing), db_origin="cli_option")
    resource = row(out)
    assert not missing.exists()
    assert resource["quota_state"] != "exhausted_observed"
    assert resource["cached_exhausted_history"]["state"] in ("unavailable", "not_consulted")
    assert out["database_used"] is False
    assert validate(out) == []


def test_wrong_profile_latch_is_never_attributed(tmp_path):
    out = live(db_with(tmp_path, "work"), profile="personal")
    resource = row(out, "personal")
    assert resource["quota_state"] != "exhausted_observed"
    assert resource["cached_exhausted_history"]["state"] in ("unbound", "none_recorded")
    assert not any(w.get("historical") for w in resource["windows"])


class Later:
    """time module proxy whose wall clock runs `offset` seconds ahead."""

    def __init__(self, offset):
        self.offset = offset

    def time(self):
        return time.time() + self.offset

    def __getattr__(self, name):
        return getattr(time, name)


def test_stale_and_reset_hint_elapsed_stays_historical(tmp_path, monkeypatch):
    path = db_with(tmp_path)
    monkeypatch.setattr("qman.live_consult.time", Later(7200))
    out = live(path)
    history = row(out)["cached_exhausted_history"]
    assert history["state"] == "exhausted_historical"
    assert history["fresh_at_consultation"] is False
    assert history["reset_hint_elapsed"] is True
    assert history["current"] is False


def test_strict_live_opens_no_database(tmp_path, monkeypatch):
    path = db_with(tmp_path)
    opened = []
    real = Store.__init__

    def spy(self, *a, **kw):
        opened.append(a)
        real(self, *a, **kw)

    monkeypatch.setattr(Store, "__init__", spy)
    out = consult_live("codex", "work", db_path=None, db_origin="strict_live_disabled")
    assert opened == [] and path.exists()
    resource = row(out)
    assert resource["quota_state"] != "exhausted_observed"
    assert resource["cached_exhausted_history"]["state"] == "not_consulted"
    assert out["database_consultation"]["consulted_for"] == []
    assert out["database_used"] is False


def test_strict_live_cli_ignores_qman_db_env(tmp_path):
    path = db_with(tmp_path)
    code, out, proc = run_json(
        tmp_path, "consult", "--live", "--strict-live", "--format", "json", "--provider", "codex",
        "--profile", "work", extra_env={"QMAN_DB": str(path)})
    assert code == 0, proc.stderr
    assert row(out)["quota_state"] != "exhausted_observed"
    assert out["database"]["selected"] is False and out["database_used"] is False


def test_newer_native_read_is_not_overridden_and_conflict_is_reported(tmp_path, monkeypatch):
    path = db_with(tmp_path)
    monkeypatch.setattr("qman.live_consult.time", Later(60))
    newer = codex_read("work", used=10, age=-60)
    monkeypatch.setattr("qman.live_consult.collect_profile", lambda name, **kw: newer)
    out = live(path, allow_managed_refresh=True)
    resource = row(out)
    assert resource["quota_state"] == "headroom_reported"
    history = resource["cached_exhausted_history"]
    assert history["comparison"]["classification"] == "conflict_newer_native_read_not_exhausted"
    assert history["comparison"]["cache_overrides_native"] is False
    assert not any(w.get("historical") for w in resource["windows"])
    assert history["current"] is False
    assert validate(out) == []
