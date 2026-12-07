"""Synthetic Codex ledger persistence and reconciliation regressions.

No live provider access, credentials, external fixtures, or model switching.
"""
from dataclasses import replace
import json
from hashlib import sha256
import sqlite3

import pytest

from qman.codex import normalize_codex_rate_limits
from qman.models import Account
from qman.store import MIGRATIONS, Store


T0 = 1_800_000_000.0


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "qman.sqlite"
    store = Store(path)
    store.migrate()
    store.add_provider("codex", "offline", ())
    store.put_account(Account("local-a", "codex", "opaque-a", ("gpt-6",), ("host",), ("codex",)))
    store.put_account(Account("local-b", "codex", "opaque-b", ("gpt-6",), ("host",), ("codex",)))
    yield store, path
    store.close()


def sample(t=T0, *, used=30, secondary=None, permission=True,
           full=True, account="upstream-a", bucket="codex",
           duration=300, reset=2000000000, ttl=300):
    def window(p):
        return {"usedPercent": p, "windowDurationMins": duration, "resetsAt": reset}
    limits = {"limitId": bucket, "primary": window(used)}
    if secondary is not None:
        limits["secondary"] = window(secondary)
    if full:
        payload = {"id": 1, "result": {
            "accountId": account, "ordinaryUsageAllowed": permission,
            "rateLimits": limits,
        }}
    else:
        payload = {"method": "account/rateLimits/updated",
                   "params": {"rateLimits": limits}}
    return normalize_codex_rate_limits(payload, observed_at=t, stale_after=ttl)


def ingest(store, snapshot, *, account="local-a", binding="upstream-a", now=None):
    return store.codex_ingest(account, binding, snapshot,
                              now=snapshot.observed_at if now is None else now)


def status(store, *, account="local-a", binding="upstream-a", now=T0):
    return store.codex_status(account, binding, now=now)


def test_initial_full_read_and_reopen(ledger):
    store, path = ledger
    assert ingest(store, sample(secondary=25)) == "applied"
    before = status(store)
    assert before["candidate_ready"]
    assert before["permission"] is True
    assert len(before["windows"]) == 2
    store.close()
    reopened = Store(path, readonly=True)
    try:
        assert status(reopened) == before
    finally:
        reopened.close()
    # Fixture teardown can still close the original handle a second time.


def test_sparse_unbound_does_not_create_state(ledger):
    store, _ = ledger
    assert ingest(store, sample(full=False)) == "ignored_unbound"
    assert not status(store)["candidate_ready"]
    assert status(store)["windows"] == []


def test_sparse_merge_preserves_untouched_window(ledger):
    store, _ = ledger
    assert ingest(store, sample(secondary=10)) == "applied"
    assert ingest(store, sample(T0 + 1, used=50, full=False)) == "applied"
    windows = {w["window"]: w for w in status(store, now=T0 + 1)["windows"]}
    assert windows["primary"]["percent_used"] == 50
    assert windows["secondary"]["percent_used"] == 10
    assert windows["secondary"]["observed_at"] == T0


def test_sparse_exhaustion_latched_across_reset_and_restart(ledger):
    store, path = ledger
    assert ingest(store, sample(secondary=25)) == "applied"
    assert ingest(store, sample(T0 + 1, used=100, full=False)) == "applied"
    assert status(store, now=T0 + 2)["state"] == "exhausted"
    assert not status(store, now=T0 + 2)["candidate_ready"]
    assert status(store, now=T0 + 301)["state"] == "exhausted"
    assert ingest(store, sample(T0 + 2, used=0, full=False)) == "applied"
    assert status(store, now=T0 + 3)["state"] == "exhausted"
    other = Store(path, readonly=True)
    try:
        assert status(other, now=T0 + 3)["state"] == "exhausted"
    finally:
        other.close()


def test_positive_full_read_clears_exhaustion_only_with_permission(ledger):
    store, _ = ledger
    ingest(store, sample(used=100, secondary=40))
    for i, allowed in enumerate((None, False), 1):
        ingest(store, sample(T0 + i, used=1, secondary=40, permission=allowed))
        assert status(store, now=T0 + i)["state"] == "exhausted"
    ingest(store, sample(T0 + 3, used=1, secondary=40, permission=True))
    s = status(store, now=T0 + 3)
    assert s["state"] == "candidate_ready"
    assert s["candidate_ready"] is True
    assert all(not w["latched_exhausted"] for w in s["windows"])


def test_unknown_and_expired_full_cannot_clear_exhaustion(ledger):
    store, _ = ledger
    ingest(store, sample(used=100))
    ingest(store, sample(T0 + 1, used=None, permission=True))
    assert status(store, now=T0 + 1)["state"] == "exhausted"
    ingest(store, sample(T0 + 2, used=0, permission=True, ttl=1), now=T0 + 3)
    assert status(store, now=T0 + 3)["state"] == "exhausted"


def test_reset_clock_and_staleness_do_not_restore_availability(ledger):
    store, _ = ledger
    ingest(store, sample(used=100, reset=T0 + 1))
    assert status(store, now=T0 + 2)["state"] == "exhausted"
    assert status(store, now=T0 + 10000)["state"] == "exhausted"


def test_out_of_order_duplicate_and_same_time_conflict(ledger):
    store, _ = ledger
    initial = sample(secondary=25)
    assert ingest(store, initial) == "applied"
    assert ingest(store, initial) == "duplicate"
    assert ingest(store, sample(used=100)) == "ignored_conflict"
    assert ingest(store, sample(T0 - 1, used=100)) == "ignored_out_of_order"
    assert status(store)["candidate_ready"]


def test_account_scope_and_provider_binding_isolation(ledger):
    store, _ = ledger
    assert ingest(store, sample()) == "applied"
    with pytest.raises(ValueError, match="binding"):
        ingest(store, sample(account="upstream-b"))
    with pytest.raises(ValueError, match="persisted Codex state"):
        status(store, binding="upstream-b")
    assert status(store, account="local-b")["state"] == "unknown"
    assert ingest(store, sample(account="upstream-b"),
                  account="local-b", binding="upstream-b") == "applied"
    assert status(store, account="local-b", binding="upstream-b")["candidate_ready"]


def test_ambiguous_unwrapped_evidence_rejected(ledger):
    store, _ = ledger
    raw = normalize_codex_rate_limits({"rateLimits": {
        "limitId": "codex", "primary": {"usedPercent": 0}}},
        observed_at=T0, stale_after=300)
    assert raw.sparse_update is None
    with pytest.raises(ValueError, match="unscoped"):
        ingest(store, raw)


def test_unknown_percent_and_missing_scope_rejected(ledger):
    store, _ = ledger
    bad = replace(sample(), windows=tuple())
    with pytest.raises(ValueError):
        ingest(store, bad)
    bad = replace(sample(), windows=(replace(sample().windows[0], bucket_id=None),))
    with pytest.raises(ValueError):
        ingest(store, bad)


def test_missing_window_on_new_full_read_must_not_retain_positive_old_capacity(ledger):
    store, _ = ledger
    ingest(store, sample(used=10, secondary=20))
    ingest(store, sample(T0 + 1, used=10, secondary=None))
    s = status(store, now=T0 + 1)
    assert not s["candidate_ready"]
    assert {w["window"] for w in s["windows"]} == {"primary", "secondary"}
    assert next(w for w in s["windows"] if w["window"] == "secondary")["quota"] == "unknown"


def test_tamper_and_unknown_future_schema_fail_closed(ledger):
    store, _ = ledger
    ingest(store, sample())
    store.db.execute("UPDATE codex_account_state SET state='{}'")
    with pytest.raises(ValueError, match="invalid persisted Codex state"):
        status(store)
    with pytest.raises(ValueError, match="invalid persisted Codex state"):
        ingest(store, sample(T0 + 1))
    # SQLite rejects unknown future schema versions even before decoding.
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("UPDATE codex_account_state SET schema_version=3")


def test_bad_digest_even_with_recomputed_checksum_is_rejected(ledger):
    store, _ = ledger
    ingest(store, sample())
    row = store.db.execute("SELECT state FROM codex_account_state").fetchone()
    state = json.loads(row["state"])
    state["account_id"] = "local-b"
    from hashlib import sha256
    value = json.dumps(state, sort_keys=True, separators=(",", ":"))
    store.db.execute("UPDATE codex_account_state SET state=?,checksum=?",
                     (value, sha256(value.encode()).hexdigest()))
    with pytest.raises(ValueError, match="invalid persisted Codex state"):
        status(store)


def test_database_rollback_on_invalid_state(ledger):
    store, _ = ledger
    ingest(store, sample())
    original = store.db.execute("SELECT state FROM codex_account_state").fetchone()[0]
    with pytest.raises(ValueError):
        ingest(store, sample(T0 + 1, used=10), binding="wrong-binding")
    assert store.db.execute("SELECT state FROM codex_account_state").fetchone()[0] == original


def test_unknown_permission_does_not_allow_candidate_ready(ledger):
    store, _ = ledger
    ingest(store, sample(permission=None))
    assert status(store)["state"] == "unknown"
    ingest(store, sample(T0 + 1, permission=False))
    assert not status(store, now=T0 + 1)["candidate_ready"]


def test_full_read_with_100_percent_blocks_independent_window(ledger):
    store, _ = ledger
    ingest(store, sample(used=5, secondary=100))
    assert status(store)["state"] == "exhausted"
    assert not status(store)["candidate_ready"]


def test_readonly_status_does_not_modify_db(ledger):
    store, path = ledger
    ingest(store, sample())
    before = path.read_bytes()
    reader = Store(path, readonly=True)
    try:
        assert status(reader)["candidate_ready"]
    finally:
        reader.close()
    assert path.read_bytes() == before



def test_sparse_update_cannot_extend_expired_full_permission(ledger):
    store, path = ledger
    assert ingest(store, sample(ttl=1)) == "applied"
    assert status(store)["candidate_ready"]
    # Window evidence is fresh again, but the original full-read permission
    # expired at T0+1 and must never inherit the sparse update's 300s TTL.
    assert ingest(store, sample(T0 + 2, used=20, full=False, ttl=300)) == "applied"
    result = status(store, now=T0 + 2)
    assert result["windows"][0]["quota"] == "available"
    assert result["permission"] is None
    assert not result["candidate_ready"]
    row = store.db.execute("SELECT state FROM codex_account_state").fetchone()
    assert json.loads(row["state"])["permission_stale_after"] == 1
    reader = Store(path, readonly=True)
    try:
        assert not status(reader, now=T0 + 2)["candidate_ready"]
    finally:
        reader.close()
    assert ingest(store, sample(T0 + 3, used=20, ttl=30)) == "applied"
    assert status(store, now=T0 + 3)["candidate_ready"]


@pytest.mark.parametrize("reset", [T0, T0 + 1])
def test_expired_reset_hint_cannot_clear_exhaustion_latch(ledger, reset):
    store, _ = ledger
    ingest(store, sample(used=100))
    assert ingest(store, sample(T0 + 1, used=1, reset=int(reset))) == "applied"
    assert status(store, now=T0 + 1)["state"] == "exhausted"
    # Later sparse positive evidence must not revive a falsely cleared latch.
    assert ingest(store, sample(T0 + 2, used=1, full=False, reset=T0 + 1000)) == "applied"
    assert status(store, now=T0 + 2)["state"] == "exhausted"
    assert not status(store, now=T0 + 2)["candidate_ready"]
    assert ingest(store, sample(T0 + 3, used=1, reset=T0 + 1000)) == "applied"
    assert status(store, now=T0 + 3)["candidate_ready"]


def test_tampered_100_percent_without_latch_rejected_even_with_checksum(ledger):
    store, _ = ledger
    ingest(store, sample(used=100))
    state = json.loads(store.db.execute(
        "SELECT state FROM codex_account_state").fetchone()["state"])
    state["windows"][0]["latched_exhausted"] = False
    state["windows"][0]["latched_at"] = None
    value = json.dumps(state, sort_keys=True, separators=(",", ":"))
    store.db.execute("UPDATE codex_account_state SET state=?,checksum=?",
                     (value, sha256(value.encode()).hexdigest()))
    with pytest.raises(ValueError, match="invalid persisted Codex state"):
        status(store)
    with pytest.raises(ValueError, match="invalid persisted Codex state"):
        ingest(store, sample(T0 + 1, used=5))


def test_future_exhaustion_is_not_visible_to_historical_query(ledger):
    store, _ = ledger
    ingest(store, sample(used=100))
    before = status(store, now=T0 - 1)
    assert before["state"] == "unknown"
    assert before["windows"][0]["quota"] == "unknown"
    assert not before["candidate_ready"]
    assert status(store, now=T0)["state"] == "exhausted"
    assert status(store, now=T0 + 10000)["state"] == "exhausted"


def test_v1_migration_keeps_data_but_expires_unrecoverable_permission(ledger):
    store, path = ledger
    ingest(store, sample(ttl=1))
    original = json.loads(store.db.execute(
        "SELECT state FROM codex_account_state").fetchone()["state"])
    # Simulate a v1 row in the actual v1 SQL schema, before applying the new
    # append-only migration. No v1 row stores a trustworthy permission TTL.
    original.pop("permission_stale_after")
    original["schema"] = 1
    value = json.dumps(original, sort_keys=True, separators=(",", ":"))
    store.db.execute("DROP TABLE codex_account_state")
    # These historical migrations stay pinned as new monitor migrations append.
    store.db.execute(MIGRATIONS[4][0])
    store.db.execute(
        "INSERT INTO codex_account_state VALUES (?,?,?,?,?,?)",
        ("local-a", original["provider_account_digest"], T0, value,
         sha256(value.encode()).hexdigest(), 1))
    store.db.execute("DELETE FROM schema_migration WHERE version=?",
                     (6,))
    store.migrate()
    reader = Store(path, readonly=True)
    try:
        old = status(reader)
        assert old["state"] == "unknown"
        assert old["permission"] is None
        assert not old["candidate_ready"]
    finally:
        reader.close()
    # Sparse evidence still cannot infer the old full permission's TTL.
    assert ingest(store, sample(T0 + 1, full=False, ttl=300)) == "applied"
    assert not status(store, now=T0 + 1)["candidate_ready"]
    assert ingest(store, sample(T0 + 2, ttl=300)) == "applied"
    assert status(store, now=T0 + 2)["candidate_ready"]
    new_state = json.loads(store.db.execute(
        "SELECT state FROM codex_account_state").fetchone()["state"])
    assert new_state["schema"] == 2
    assert new_state["permission_stale_after"] == 300
