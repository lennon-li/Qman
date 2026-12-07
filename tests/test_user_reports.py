"""User-reported exhausted status: local, explicit, never provider-verified, never expiring."""
import json
import sqlite3
import time

import pytest

from cli_harness import calls, run_cli, run_json
from qman import user_reports
from qman.codex_monitor import apply_read
from qman.contract import validate
from qman.live_consult import TimeBoundError, consult_live, live_consultation_table
from qman.consult_view import consult_resources, consultation_table
from qman.store import Store
from test_remediation_contract import codex_read


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "reports.db"
    store = Store(path)
    store.migrate()
    store.close()
    return path


def cli(tmp_path, db, *args, **kw):
    return run_json(tmp_path, "--db", str(db), "user-report", *args, record=False, **kw)


def table_rows(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT provider,profile,source,provider_verified,cleared_at,note "
                           "FROM user_reported_status").fetchall()
    finally:
        con.close()


def resource(out, profile="work"):
    return next(r for r in out["resources"] if r["profile"] == profile)


def test_record_writes_only_to_explicit_db_with_safe_flags(tmp_path, db):
    code, out, proc = cli(tmp_path, db, "exhausted", "--provider", "codex", "--profile", "work",
                          "--note", "reported by owner")
    assert code == 0, proc.stderr
    assert out["provider_verified"] is False and out["native_data_modified"] is False
    assert out["routing_or_authorization_changed"] is False
    report = out["report"]
    assert report["source"] == "user_reported" and report["provider_verified"] is False
    assert report["reset_known"] is False and report["reset_at_utc_epoch"] is None
    assert report["expires"] is False and report["active_until"] == "explicitly_cleared"
    assert str(db) not in proc.stdout
    rows = table_rows(db)
    assert rows == [("codex", "work", "user_reported", 0, None, "reported by owner")]


def test_write_requires_explicit_existing_database(tmp_path):
    code, out, _ = run_json(tmp_path, "user-report", "exhausted", "--provider", "codex",
                            "--profile", "work", record=False,
                            extra_env={"QMAN_DB": str(tmp_path / "env.db")})
    assert code == 2 and out["error"] == "explicit_database_required"
    assert not (tmp_path / "env.db").exists()
    assert not (tmp_path / "cli-home/.qman/qman.db").exists()


def test_write_never_creates_a_missing_database(tmp_path):
    missing = tmp_path / "missing.db"
    code, out, _ = cli(tmp_path, missing, "exhausted", "--provider", "codex", "--profile", "work")
    assert code == 2 and out["error"] == "database_not_found" and not missing.exists()


@pytest.mark.parametrize("provider,profile", [
    ("codex", "assistant"), ("copilot", "work"), ("claude", "claude"), ("codex", "all"),
    ("codex", "Work"), ("agy", "writer")])
def test_exact_provider_profile_only(tmp_path, db, provider, profile):
    code, out, _ = cli(tmp_path, db, "exhausted", "--provider", provider, "--profile", profile)
    assert code == 2 and out["error"] == "invalid_user_report"
    assert not user_reports_table(db)


def user_reports_table(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT 1 FROM sqlite_master WHERE name='user_reported_status'").fetchone()
    finally:
        con.close()


@pytest.mark.parametrize("note", ["x" * 201, "line\nbreak", "ctl\x07"])
def test_note_is_bounded_and_printable(tmp_path, db, note):
    code, out, _ = cli(tmp_path, db, "exhausted", "--provider", "codex", "--profile", "work",
                       "--note", note)
    assert code == 2 and out["error"] == "invalid_user_report"


def test_clear_is_explicit_and_retains_audit_row(tmp_path, db):
    cli(tmp_path, db, "exhausted", "--provider", "codex", "--profile", "personal")
    code, out, _ = cli(tmp_path, db, "clear", "--provider", "codex", "--profile", "personal")
    assert code == 0 and out["action"] == "cleared"
    assert table_rows(db)[0][4] is not None
    code, out, _ = cli(tmp_path, db, "clear", "--provider", "codex", "--profile", "personal")
    assert out["action"] == "nothing_to_clear"
    _, active, _ = cli(tmp_path, db, "list")
    _, everything, _ = cli(tmp_path, db, "list", "--include-cleared")
    assert active["reports"] == [] and len(everything["reports"]) == 1


def test_list_is_read_only_and_tolerates_missing_table(tmp_path, db):
    before = db.read_bytes()
    code, out, _ = cli(tmp_path, db, "list")
    assert code == 0 and out["reports"] == [] and db.read_bytes() == before


def test_report_survives_time_and_is_never_silently_expired(tmp_path, db, monkeypatch):
    store = Store(db)
    user_reports.record(store, "codex", "work", None, now=time.time() - 30 * 86400)
    store.close()
    out = consult_live("codex", "work", db_path=str(db), db_origin="cli_option")
    block = resource(out)["user_reported"]
    assert block["state"] == "active" and block["record"]["warning"] is True
    assert block["record"]["age_seconds"] > 29 * 86400
    assert block["record"]["provider_verified"] is False
    assert block["unexhaustion_inferred"] is False and block["authorization_inferred"] is False
    assert block["native_fields_modified"] is False
    assert "user_reported_status" in out["database_consultation"]["used_for"]
    assert validate(out) == []
    assert "USER-REPORTED EXHAUSTED" in live_consultation_table(out)


def test_report_is_separate_from_native_and_never_invents_quota(tmp_path, db):
    store = Store(db)
    user_reports.record(store, "codex", "work", "n", now=time.time())
    store.close()
    out = consult_live("codex", "work", db_path=str(db), db_origin="cli_option")
    row = resource(out)
    assert row["quota_state"] != "exhausted_observed"
    assert row["windows"] == [] or all(w.get("source") != "user_reported" for w in row["windows"])
    assert row["user_reported"]["record"]["reset_at_utc_epoch"] is None
    assert row["user_reported"]["comparison"]["classification"] == "no_native_evidence"
    # Another profile and another provider are not affected.
    assert resource(out, "work")["user_reported"]["state"] == "active"
    other = consult_live("codex", "personal", db_path=str(db), db_origin="cli_option")
    assert resource(other, "personal")["user_reported"]["state"] == "none_recorded"


def test_cached_consultation_exposes_report_and_conflict(tmp_path, db):
    store = Store(db)
    user_reports.record(store, "codex", "work", None, now=time.time() - 3600)
    apply_read(store, codex_read("work", used=10), bind=True, now=time.time())
    result = consult_resources(store, provider="codex", profile="work", now=time.time())
    store.close()
    row = resource(result)
    assert validate(result) == []
    assert row["quota_state"] == "headroom_reported"  # raw native classification untouched
    block = row["user_reported"]
    assert block["comparison"]["classification"] == "conflict_newer_native_evidence_not_exhausted"
    assert block["record"]["warning"] is True and block["record"]["provider_verified"] is False
    assert block["comparison"]["report_overrides_native"] is False
    text = consultation_table(result)
    assert "USER-REPORTED EXHAUSTED" in text and "Conflict" in text


def test_report_newer_than_exhausted_native_is_classified(tmp_path, db):
    store = Store(db)
    apply_read(store, codex_read("work", used=100), bind=True, now=time.time())
    user_reports.record(store, "codex", "work", None, now=time.time() + 5)
    result = consult_resources(store, provider="codex", profile="work", now=time.time() + 10)
    store.close()
    kind = resource(result)["user_reported"]["comparison"]["classification"]
    assert kind in ("report_newer_than_native_evidence", "newer_native_evidence_also_exhausted")


def test_strict_live_skips_user_reports(tmp_path, db):
    store = Store(db)
    user_reports.record(store, "codex", "work", None, now=time.time())
    store.close()
    code, out, proc = run_json(
        tmp_path, "consult", "--live", "--strict-live", "--format", "json", "--provider", "codex",
        "--profile", "work", extra_env={"QMAN_DB": str(db)})
    assert code == 0, proc.stderr
    assert resource(out)["user_reported"]["state"] == "not_consulted"


def test_existing_database_without_table_still_passes_schema_check(db):
    store = Store(db)
    store.check_schema()
    state, row, _ = user_reports.read(store, "codex", "work")
    assert state == "read" and row is None
    store.close()


def test_tampered_record_is_unavailable_not_trusted(tmp_path, db):
    store = Store(db)
    user_reports.record(store, "codex", "work", None, now=time.time())
    store.close()
    con = sqlite3.connect(db)
    con.execute("UPDATE user_reported_status SET note='forged'")
    con.commit()
    con.close()
    out = consult_live("codex", "work", db_path=str(db), db_origin="cli_option")
    block = resource(out)["user_reported"]
    assert block["state"] == "unavailable" and block["record"] is None


def test_schema_documents_user_report(tmp_path):
    code, schema, _ = run_json(tmp_path, "schema", record=False)
    defs = schema["$defs"]
    assert defs["user_reported"]["properties"]["record"]["properties"]["provider_verified"] == {"const": False}
    assert "user_reported" in defs["resource"]["properties"]


@pytest.mark.parametrize("flag", ["--deadline", "--provider-timeout"])
@pytest.mark.parametrize("value,reason", [
    ("0.1", "time_bound_below_minimum"), ("0.49", "time_bound_below_minimum"),
    ("0", "time_bound_below_minimum"), ("nan", "time_bound_invalid"),
    ("1e9", "time_bound_above_maximum")])
def test_sub_minimum_and_invalid_bounds_are_rejected_before_io(tmp_path, flag, value, reason):
    code, out, _ = run_json(tmp_path, "consult", "--live", "--format", "json", flag, value)
    assert code == 2 and out["error"] == "invalid_live_scope" and out["reason"] == reason
    assert calls(tmp_path) == []


def test_minimum_bound_is_accepted():
    out = consult_live("agy", deadline_seconds=0.5, provider_timeout_seconds=0.5)
    assert out["deadline"]["requested_seconds"] == 0.5
    with pytest.raises(TimeBoundError):
        consult_live("agy", deadline_seconds=0.4999)


def test_deadline_reports_actual_overrun_and_no_strict_guarantee():
    out = consult_live("agy")
    deadline = out["deadline"]
    assert deadline["strict_upper_bound_guaranteed"] is False
    assert deadline["cleanup_grace_seconds"] > 0
    assert deadline["overrun_seconds"] >= 0 and deadline["exceeded"] is False
    assert validate(out) == []


def test_claude_alias_resolves_to_ming_and_user_report_uses_ming(tmp_path, db):
    code, out, _ = cli(tmp_path, db, "exhausted", "--provider", "claude", "--profile", "writer")
    assert code == 0
    live = consult_live("claude", "claude", db_path=str(db), db_origin="cli_option")
    row = next(r for r in live["resources"] if r["provider"] == "claude")
    assert row["profile"] == "writer" and row["user_reported"]["state"] == "active"
