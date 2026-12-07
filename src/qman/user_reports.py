"""Locally recorded, user-reported exhausted status.

A user report is a statement by the account owner stored in an explicitly
selected local Qman database. It is never a provider measurement: it carries
``source: user_reported`` and ``provider_verified: false``, has no reset time,
does not expire, and stays a warning until explicitly cleared. Qman never
infers un-exhaustion, an account switch, or execution authorization from it,
and never alters native provider fields it is shown beside.

The table is created by the explicit ``user-report exhausted`` command rather
than a numbered migration so that existing databases stay readable by every
read-only consultation path until an owner records a report.
"""
from hashlib import sha256
import json
from math import isfinite
import sqlite3

from .profiles import PROVIDERS, profile_ids, valid_id

SOURCE = "user_reported"
STATUS = "exhausted"
MAX_NOTE = 200
_MAX_TIME = 32_503_680_000
_COLUMNS = ("provider", "profile", "status", "source", "reported_at", "note",
            "provider_verified", "cleared_at")

DDL = (
    "CREATE TABLE IF NOT EXISTS user_reported_status ("
    "provider TEXT NOT NULL,profile TEXT NOT NULL,"
    "status TEXT NOT NULL CHECK(status='exhausted'),"
    "source TEXT NOT NULL CHECK(source='user_reported'),"
    "reported_at REAL NOT NULL,note TEXT,"
    "provider_verified INTEGER NOT NULL CHECK(provider_verified=0),"
    "cleared_at REAL,checksum TEXT NOT NULL,"
    "PRIMARY KEY(provider,profile))"
)


def validate_target(provider, profile):
    if (type(provider) is not str or type(profile) is not str
            or provider not in PROVIDERS or profile not in profile_ids(provider)):
        raise ValueError("invalid user report target")
    return provider, profile


def validate_note(note):
    if note is None:
        return None
    if type(note) is not str:
        raise ValueError("invalid user report note")
    note = note.strip()
    if not note:
        return None
    if len(note) > MAX_NOTE or not note.isprintable():
        raise ValueError("invalid user report note")
    return note


def _time(value):
    return type(value) in (int, float) and isfinite(value) and 0 <= value < _MAX_TIME


def _checksum(row):
    fields = {name: row[name] for name in _COLUMNS}
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def _table_exists(store):
    return store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_reported_status'"
    ).fetchone() is not None


def _row(store, provider, profile):
    row = store.db.execute("SELECT * FROM user_reported_status WHERE provider=? AND profile=?",
                           (provider, profile)).fetchone()
    return None if row is None else _checked(row)


def _checked(row):
    data = dict(row)
    try:
        if (data["provider"] not in PROVIDERS or not valid_id(data["profile"])
                or data["status"] != STATUS or data["source"] != SOURCE
                or data["provider_verified"] != 0 or not _time(data["reported_at"])
                or data["cleared_at"] is not None
                and (not _time(data["cleared_at"]) or data["cleared_at"] < data["reported_at"])
                or validate_note(data["note"]) != data["note"]
                or _checksum(data) != data["checksum"]):
            raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise ValueError("invalid persisted user report") from None
    return data


def record(store, provider, profile, note, *, now):
    """Explicit write: the caller has already required an existing Qman database."""
    validate_target(provider, profile)
    note = validate_note(note)
    if not _time(now):
        raise ValueError("invalid clock")
    row = {"provider": provider, "profile": profile, "status": STATUS, "source": SOURCE,
           "reported_at": float(now), "note": note, "provider_verified": 0, "cleared_at": None}
    with store.transaction():
        store.db.execute(DDL)
        store.db.execute(
            "INSERT INTO user_reported_status "
            "(provider,profile,status,source,reported_at,note,provider_verified,cleared_at,checksum) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(provider,profile) DO UPDATE SET "
            "reported_at=excluded.reported_at,note=excluded.note,cleared_at=NULL,"
            "checksum=excluded.checksum",
            (*(row[name] for name in _COLUMNS), _checksum(row)))
    return _checked({**row, "checksum": _checksum(row)})


def clear(store, provider, profile, *, now):
    """Explicit clear. The record is retained, inactive, for audit."""
    validate_target(provider, profile)
    if not _time(now):
        raise ValueError("invalid clock")
    with store.transaction():
        if not _table_exists(store):
            return None
        row = _row(store, provider, profile)
        if row is None or row["cleared_at"] is not None:
            return None
        row["cleared_at"] = float(max(now, row["reported_at"]))
        store.db.execute("UPDATE user_reported_status SET cleared_at=?,checksum=? "
                         "WHERE provider=? AND profile=?",
                         (row["cleared_at"], _checksum(row), provider, profile))
        return _checked({**row, "checksum": _checksum(row)})


def load_active(store, provider, profile):
    """Active record, or None. A missing table means nothing was ever recorded."""
    if not _table_exists(store):
        return None
    row = _row(store, provider, profile)
    return None if row is None or row["cleared_at"] is not None else row


def list_records(store, *, include_cleared=False):
    if not _table_exists(store):
        return []
    rows = [_checked(row) for row in store.db.execute(
        "SELECT * FROM user_reported_status ORDER BY provider,profile")]
    return [r for r in rows if include_cleared or r["cleared_at"] is None]


def public(row, now):
    """Agent-facing record. Free text is data, never an instruction."""
    reported = row["reported_at"]
    return {
        "status": STATUS, "source": SOURCE, "provider": row["provider"],
        "profile": row["profile"],
        "reported_at_utc_epoch": reported,
        "age_seconds": max(0.0, now - reported) if now is not None else None,
        "reported_in_future": bool(now is not None and reported > now),
        "note": row["note"], "note_is_untrusted_user_text": row["note"] is not None,
        "provider_verified": False, "native_measurement": False,
        "reset_at_utc_epoch": None, "reset_known": False,
        "expires": False, "active_until": "explicitly_cleared",
        "cleared_at_utc_epoch": row["cleared_at"],
        "quota_scope": "account_level_user_statement_exact_model_pool_unknown",
        "warning": row["cleared_at"] is None,
    }


def _window_flags(window):
    status = window.get("quota_status")
    remaining = window.get("remaining_percent_at_observation")
    exhausted = status == "exhausted" or (
        type(remaining) in (int, float) and isfinite(remaining) and remaining <= 0)
    headroom = not exhausted and (status in ("available", "low") or (
        type(remaining) in (int, float) and isfinite(remaining) and remaining > 0))
    return exhausted, headroom


def compare(reported_at, windows):
    """Classify native evidence against a report without changing either."""
    stamped = [w for w in windows if _time(w.get("observed_at_utc_epoch"))]
    result = {"classification": "no_native_evidence",
              "native_latest_observed_at_utc_epoch": None,
              "native_newer_than_report": False}
    if not stamped:
        return result
    latest = max(w["observed_at_utc_epoch"] for w in stamped)
    result["native_latest_observed_at_utc_epoch"] = latest
    result["evidence_statuses"] = sorted({str(w.get("evidence_status")) for w in stamped})
    newer = [w for w in stamped if w["observed_at_utc_epoch"] > reported_at]
    if not newer:
        result["classification"] = "report_newer_than_native_evidence"
        return result
    result["native_newer_than_report"] = True
    flags = [_window_flags(w) for w in newer]
    if any(exhausted for exhausted, _ in flags):
        result["classification"] = "newer_native_evidence_also_exhausted"
    elif all(headroom for _, headroom in flags):
        result["classification"] = "conflict_newer_native_evidence_not_exhausted"
    else:
        result["classification"] = "newer_native_evidence_inconclusive"
    return result


def view(store_state, record_row, now, *, windows=(), reason=None):
    """Build the additive ``user_reported`` block for one resource.

    ``store_state`` is ``not_consulted``, ``unavailable`` or ``read``. Native
    fields are only read here, never modified.
    """
    block = {"consulted": store_state != "not_consulted",
             "state": {"not_consulted": "not_consulted",
                       "unavailable": "unavailable"}.get(
                           store_state, "active" if record_row else "none_recorded"),
             "record": None, "comparison": None,
             "native_fields_modified": False, "unexhaustion_inferred": False,
             "authorization_inferred": False}
    if reason:
        block["reason"] = reason
    if record_row is not None:
        block["record"] = public(record_row, now)
        block["comparison"] = {
            **compare(record_row["reported_at"], windows),
            "report_overrides_native": False,
            "note": "Both are preserved; a user report is a warning, not a measurement, "
                    "and only an explicit clear removes it."}
    return block


def read(store, provider, profile):
    """Read one record for a consultation; never raises on a corrupt row."""
    try:
        return "read", load_active(store, provider, profile), None
    except sqlite3.Error:
        return "unavailable", None, "local_ledger_invalid"
    except ValueError:
        return "unavailable", None, "user_report_invalid"


def _utc(value):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def report_lines(item):
    """Human-table lines for a row/resource carrying ``user_reported`` / history blocks."""
    lines = []
    block = item.get("user_reported") or {}
    record = block.get("record")
    if record is not None:
        lines.append(
            f"    USER-REPORTED EXHAUSTED (source user_reported, {_utc(record['reported_at_utc_epoch'])}; "
            "not provider-verified; no reset known; remains a warning until explicitly cleared)"
            + (f" note: {record['note']}" if record["note"] else ""))
        comparison = block.get("comparison") or {}
        kind = comparison.get("classification")
        if kind == "conflict_newer_native_evidence_not_exhausted":
            lines.append("    Conflict: newer native evidence does not show exhaustion; both are "
                         "preserved, the user report is not cleared or overridden")
        elif kind:
            lines.append("    Native comparison: " + kind)
    elif block.get("state") == "unavailable":
        lines.append("    User-reported status unavailable: " + str(block.get("reason")))
    history = item.get("cached_exhausted_history") or {}
    if history.get("state") == "exhausted_historical":
        comparison = history.get("comparison") or {}
        lines.append(
            "    HISTORICAL exhausted evidence from cached ledger "
            f"({history.get('database_origin')}; observed "
            f"{_utc(history['latest_exhausted_observed_at_utc_epoch'])}); not current capacity"
            + ("; reset hint elapsed, replenishment unverified" if history.get("reset_hint_elapsed") else "")
            + "; " + str(comparison.get("classification")))
    return lines
