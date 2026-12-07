"""Ten synthetic acceptance scenarios. No real providers, secrets, or network."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Barrier

import pytest

from qman.adapters import MockAdapter
from qman.cli import main
from qman.models import Account, Auth, Error, Location, Observation, Pool, Quality, Quota, Request, quota_state
from qman.selection import select
from qman.store import MIGRATIONS, Store


NOW = 2000000000.0
REQUEST = Request("mock", "approved-model", "host-a", "mock-client", "session",
                  (("mock", "approved-model"),))


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "state.db"
    store = Store(path)
    store.migrate()
    store.add_provider("mock", "synthetic", tuple(MockAdapter.capabilities))
    store.put_account(Account("a", "mock", "alias-a", ("approved-model",),
                              ("host-a", "host-b"), ("mock-client",), authorized=True,
                              credential_reference="SECRET_REFERENCE_DO_NOT_EMIT"))
    for machine in ("host-a", "host-b"):
        store.put_location(Location("a", machine, "mock-client", Auth.READY, NOW))
    for window in ("five_hour", "weekly"):
        store.put_pool(Pool(window, "a", ("approved-model",), window))
        store.observe(Observation(window, 50, 100, NOW + 1000, "fixture", Quality.AUTHORITATIVE, NOW, 300))
    yield store, path
    store.close()


def choose(store, request=REQUEST, now=NOW):
    return select(request, *store.snapshot(now=now), {}, now=now)


def test_01_atomic_last_slot_across_machines(state):
    store, path = state
    barrier = Barrier(2)

    def race(machine):
        worker = Store(path)
        try:
            barrier.wait(timeout=5)
            return worker.acquire(replace(REQUEST, machine=machine), key=machine, now=NOW)
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(race, ("host-a", "host-b")))
    assert sum(r.account_id is not None for r in results) == 1
    assert store.db.execute("SELECT count(*) FROM lease WHERE state='active'").fetchone()[0] == 1


def test_02_crash_ttl_retry_heartbeat_and_release(state):
    store, _ = state
    first = store.acquire(REQUEST, key="first", now=NOW, ttl=5)
    assert store.acquire(REQUEST, key="first", now=NOW + 1) == first
    with pytest.raises(ValueError, match="different request"):
        store.acquire(replace(REQUEST, session="other"), key="first", now=NOW)
    assert not store.heartbeat(first.lease_id, replace(REQUEST, machine="host-b"), now=NOW + 1)
    assert store.heartbeat(first.lease_id, REQUEST, now=NOW + 1, ttl=5)
    assert store.acquire(REQUEST, key="blocked", now=NOW + 5).account_id is None
    second = store.acquire(REQUEST, key="second", now=NOW + 6)
    assert second.account_id == "a"
    assert store.acquire(REQUEST, key="first", now=NOW + 6).reason == "idempotency_key_finished"
    assert not store.heartbeat(first.lease_id, REQUEST, now=NOW + 6)
    assert not store.release(second.lease_id, replace(REQUEST, session="wrong"))
    assert store.release(second.lease_id, REQUEST)
    assert not store.release(second.lease_id, REQUEST)
    assert store.acquire(REQUEST, key="third", now=NOW + 6).account_id == "a"


def test_03_independent_windows_and_no_invented_reset(state):
    store, _ = state
    assert choose(store).account_id == "a"
    store.observe(Observation("weekly", 0, 100, NOW + 10, "fixture", Quality.AUTHORITATIVE, NOW + 1, 5))
    assert choose(store, now=NOW + 1).account_id is None
    assert choose(store, now=NOW + 11).account_id is None
    store.observe(Observation("weekly", 60, 100, NOW + 1000, "fixture", Quality.ESTIMATED, NOW + 12, 300))
    assert choose(store, now=NOW + 12).account_id is None  # Estimated recovery cannot clear confirmed exhaustion.
    store.observe(Observation("five_hour", 0, 100, None, "fixture", Quality.AUTHORITATIVE, NOW + 13, 300))
    assert choose(store, now=NOW + 13).account_id is None


def test_04_unknown_stale_and_bounded_explicit_fallback(state):
    store, _ = state
    for obs in [Observation("weekly", None, None, None, "fixture", Quality.UNKNOWN, NOW, 300),
                Observation("weekly", 50, 100, None, "fixture", Quality.AUTHORITATIVE, NOW, 1),
                Observation("weekly", 50, 100, NOW, "fixture", Quality.AUTHORITATIVE, NOW, 300)]:
        store.observe(obs)
        assert choose(store, now=NOW + 2).account_id is None
        fallback = choose(store, replace(REQUEST, allow_unknown=True), NOW + 2)
        assert fallback.account_id == "a" and fallback.quality == Quality.UNKNOWN
        assert "unknown" in fallback.reason
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 301).account_id is None
    assert choose(store, replace(REQUEST, auth_max_age=float("nan"))).account_id is None
    with pytest.raises(ValueError):
        store.acquire(REQUEST, key="infinite-clock", now=float("inf"))
    with pytest.raises(ValueError):
        store.acquire(REQUEST, key="bad", now=NOW, ttl=301)
    assert quota_state(None, NOW) == Quota.UNKNOWN


def test_05_auth_is_location_specific(state):
    store, _ = state
    store.auth_result("a", "host-b", "mock-client", now=NOW, category=Error.AUTH)
    assert choose(store).account_id == "a"
    assert choose(store, replace(REQUEST, machine="host-b")).account_id is None
    assert choose(store, replace(REQUEST, client="other")).account_id is None
    assert choose(store, replace(REQUEST, machine="unauthorized")).account_id is None


def test_06_deduplicated_actionable_incident_and_doctor(state, capsys):
    store, path = state
    for _ in range(3):
        store.auth_result("a", "host-b", "mock-client", now=NOW, category=Error.AUTH)
    notifications = list(store.db.execute("SELECT * FROM notification"))
    assert len(notifications) == 1 and notifications[0]["machine"] == "host-b"
    assert notifications[0]["state"] == "pending"
    assert main(["--db", str(path), "doctor", "alias-a", "--machine", "host-b"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["affected_machine"] == "host-b"
    assert "Synthetic only" in output["login_instructions"]
    assert "SECRET_REFERENCE" not in json.dumps(output)


def test_07_error_classification_does_not_expire_login(state):
    store, _ = state
    adapter = MockAdapter()
    for code, expected in [(403, Error.PERMISSION), (429, Error.RATE_LIMIT),
                           (500, Error.OUTAGE), (503, Error.OUTAGE), (None, Error.UNKNOWN)]:
        assert adapter.error_classify(code) == expected
        store.auth_result("a", "host-a", "mock-client", now=NOW, category=expected)
        assert choose(store).account_id == "a"
    assert adapter.error_classify(None, transport=True) == Error.TRANSPORT
    store.auth_result("a", "host-a", "mock-client", now=NOW, category=Error.TRANSPORT)
    assert choose(store).account_id == "a"
    store.auth_result("a", "host-a", "mock-client", now=NOW, category=Error.MALFORMED)
    assert choose(store).account_id == "a"
    assert adapter.error_classify(401) == Error.AUTH
    assert adapter.auth_refresh().status == "unsupported"
    assert adapter.quota_read().status == "unsupported"
    assert adapter.reset_read().status == "unsupported"
    assert adapter.usage_read().status == "unsupported"


def test_08_login_requires_verification_and_resolves_incident(state):
    store, _ = state
    store.auth_result("a", "host-a", "mock-client", now=NOW, category=Error.AUTH)
    store.auth_result("a", "host-a", "mock-client", now=NOW, verified=False)
    assert choose(store).account_id is None
    probe = MockAdapter(verified=True).auth_check()
    store.auth_result("a", "host-a", "mock-client", now=NOW + 1, verified=probe.status == "verified")
    assert choose(store, now=NOW + 1).account_id == "a"
    assert store.db.execute("SELECT state FROM notification").fetchone()[0] == "resolved"
    store.auth_result("a", "host-a", "mock-client", now=NOW + 2, category=Error.AUTH)
    assert store.db.execute("SELECT state FROM notification").fetchone()[0] == "pending"


def test_09_deterministic_policy_preserving_failover(state):
    store, _ = state
    accounts, locations, pools, observations = store.snapshot()
    b = replace(accounts[0], id="b", alias="alias-b")
    accounts.append(b)
    locations.append(replace(locations[0], account_id="b", machine="host-a"))
    pools.append(Pool("b-pool", "b", ("approved-model",), "weekly"))
    observations["b-pool"] = replace(observations["weekly"], pool_id="b-pool")
    for ordering in (accounts, list(reversed(accounts))):
        decision = select(REQUEST, ordering, locations, pools, observations, {}, now=NOW)
        assert decision.account_id == "a" and decision.alternatives == ("b",)
    assert select(replace(REQUEST, preferred_account="b"), accounts, locations, pools, observations, {}, now=NOW).account_id == "b"
    failover = select(REQUEST, accounts, locations, pools, observations, {"a": 1}, now=NOW)
    assert failover.account_id == "b" and failover.model == REQUEST.model and failover.provider == REQUEST.provider
    assert select(replace(REQUEST, approved=()), accounts, locations, pools, observations, {}, now=NOW).account_id is None
    assert choose(store, replace(REQUEST, model="unapproved")).account_id is None
    store.put_account(replace(accounts[0], authorized=False))
    assert choose(store).account_id is None


def test_10_redaction_migrations_readonly_cli_and_outage(state, tmp_path, capsys):
    store, path = state
    store.migrate()
    assert store.db.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == len(MIGRATIONS)
    assert len(store.snapshot()[0]) == 1
    for command in ("status", "accounts"):
        assert main(["--db", str(path), command, "--machine", "host-a", "--provider", "mock"]) == 0
        output = capsys.readouterr().out
        assert "SECRET_REFERENCE" not in output and "credential_reference" not in output
        assert json.loads(output)["live_integrations"] is False
    store.acquire(REQUEST, key="redaction", now=NOW)
    events = [dict(row) for row in store.db.execute("SELECT * FROM event")]
    assert "SECRET_REFERENCE" not in json.dumps(events)
    assert "prompt" not in json.dumps(events)
    missing = tmp_path / "missing.db"
    assert main(["--db", str(missing), "status"]) == 2
    assert not missing.exists()
    assert "local_state_unavailable" in capsys.readouterr().out
    assert main(["--db", str(path), "doctor", "absent", "--machine", "host-a"]) == 1
    capsys.readouterr()
    with pytest.raises(ValueError):
        Observation("x", float("nan"), None, None, "fixture", Quality.UNKNOWN, NOW, 1)
    readonly_before = path.read_bytes()
    assert main(["--db", str(path), "status"]) == 0
    capsys.readouterr()
    assert path.read_bytes() == readonly_before
    # Upgrade a real v1 database, preserving existing provider metadata.
    upgrade = Store(tmp_path / "upgrade.db")
    try:
        with upgrade.transaction():
            upgrade.db.execute("CREATE TABLE schema_migration (version INTEGER PRIMARY KEY)")
            for sql in MIGRATIONS[0]:
                upgrade.db.execute(sql)
            upgrade.db.execute("INSERT INTO schema_migration VALUES (1)")
            upgrade.add_provider("retained", "synthetic")
        upgrade.migrate()
        assert upgrade.db.execute("SELECT id FROM provider").fetchone()[0] == "retained"
        assert upgrade.db.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == len(MIGRATIONS)
        upgrade.db.execute("INSERT INTO schema_migration VALUES (999)")
        with pytest.raises(ValueError, match="newer"):
            upgrade.migrate()
        assert not upgrade.db.in_transaction
    finally:
        upgrade.close()


def test_exhaustion_latch_requires_authoritative_positive(state):
    store, _ = state
    store.observe(Observation("weekly", 0, 100, NOW + 2, "verified", Quality.AUTHORITATIVE, NOW + 1, 10))
    store.observe(Observation("weekly", None, None, NOW + 2, "unknown", Quality.UNKNOWN, NOW + 2, 300))
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 3).account_id is None
    store.observe(Observation("weekly", 80, 100, NOW + 1000, "estimate", Quality.ESTIMATED, NOW + 4, 300))
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 5).account_id is None
    store.observe(Observation("weekly", 80, 100, NOW + 1000, "verified", Quality.AUTHORITATIVE, NOW + 6, 300))
    assert choose(store, now=NOW + 6).account_id == "a"


def test_out_of_order_auth_probe_cannot_restore_failure(state):
    store, _ = state
    store.auth_result("a", "host-a", "mock-client", now=NOW + 10, category=Error.AUTH)
    store.auth_result("a", "host-a", "mock-client", now=NOW + 1, verified=True)
    assert choose(store, now=NOW + 11).account_id is None
    assert store.db.execute("SELECT state FROM notification").fetchone()[0] == "pending"
    store.auth_result("a", "host-a", "mock-client", now=NOW + 11, verified=True)
    assert choose(store, now=NOW + 11).account_id == "a"
    assert store.db.execute("SELECT state FROM notification").fetchone()[0] == "resolved"


def test_heartbeat_fails_closed_on_revoked_eligibility(state):
    store, _ = state
    first = store.acquire(REQUEST, key="heartbeat-auth", now=NOW, ttl=30)
    assert first.account_id == "a"
    store.auth_result("a", "host-a", "mock-client", now=NOW + 1, category=Error.AUTH)
    assert not store.heartbeat(first.lease_id, REQUEST, now=NOW + 2)
    assert store.db.execute("SELECT expires_at FROM lease WHERE id=?", (first.lease_id,)).fetchone()[0] == NOW + 30
    store.auth_result("a", "host-a", "mock-client", now=NOW + 3, verified=True)
    assert store.heartbeat(first.lease_id, REQUEST, now=NOW + 4)
    assert not store.heartbeat(first.lease_id, REQUEST, now=NOW + 400)


def test_heartbeat_rejects_disabled_account(state):
    store, _ = state
    first = store.acquire(REQUEST, key="heartbeat-disabled", now=NOW)
    account = store.snapshot()[0][0]
    store.put_account(replace(account, enabled=False))
    assert not store.heartbeat(first.lease_id, REQUEST, now=NOW + 1)


def test_readonly_cli_rejects_future_schema_without_writing(state, capsys):
    store, path = state
    store.db.execute("INSERT INTO schema_migration VALUES (999)")
    before = path.read_bytes()
    for args in (("status",), ("accounts",), ("doctor", "alias-a", "--machine", "host-a")):
        assert main(["--db", str(path), *args]) == 2
        assert "local_state_unavailable_or_invalid" in capsys.readouterr().out
    assert path.read_bytes() == before


def test_malformed_persisted_shape_is_sanitized(state, capsys):
    store, path = state
    store.db.execute("UPDATE account SET data='[]' WHERE id='a'")
    assert main(["--db", str(path), "status"]) == 2
    output = capsys.readouterr().out
    assert "local_state_unavailable_or_invalid" in output
    assert "Traceback" not in output


def test_auditor_future_stale_and_equal_time_recovery(state):
    store, _ = state
    store.observe(Observation("weekly", 0, 100, None, "verified", Quality.AUTHORITATIVE, NOW + 1, 300))
    store.observe(Observation("weekly", 80, 100, None, "verified", Quality.AUTHORITATIVE, NOW + 20, 300))
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 3).account_id is None
    assert choose(store, now=NOW + 20).account_id == "a"
    store.observe(Observation("weekly", 0, 100, None, "verified", Quality.AUTHORITATIVE, NOW + 21, 300))
    store.observe(Observation("weekly", 90, 100, None, "verified", Quality.AUTHORITATIVE, NOW + 22, 0))
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 23).account_id is None
    store.observe(Observation("weekly", 90, 100, None, "verified", Quality.AUTHORITATIVE, NOW + 1, 300))
    assert choose(store, replace(REQUEST, allow_unknown=True), NOW + 3).account_id is None


def test_auditor_equal_time_auth_failure_wins(state):
    store, _ = state
    store.auth_result("a", "host-a", "mock-client", now=NOW + 10, category=Error.AUTH)
    store.auth_result("a", "host-a", "mock-client", now=NOW + 10, verified=True)
    assert choose(store, now=NOW + 11).account_id is None
    assert store.db.execute("SELECT state FROM notification").fetchone()[0] == "pending"


def test_lease_lifecycle_events_redacted_and_migration(state):
    store, _ = state
    assert store.db.execute("SELECT count(*) FROM schema_migration").fetchone()[0] == len(MIGRATIONS)
    lease = store.acquire(REQUEST, key="audit", now=NOW, ttl=5)
    assert store.heartbeat(lease.lease_id, REQUEST, now=NOW + 1)
    assert store.release(lease.lease_id, REQUEST)
    expired = store.acquire(REQUEST, key="expire", now=NOW + 2, ttl=2)
    assert expired.lease_id
    store.acquire(REQUEST, key="after-expiry", now=NOW + 5)
    events = [dict(r) for r in store.db.execute("SELECT * FROM event ORDER BY id")]
    kinds = [e["kind"] for e in events]
    assert {"selection", "lease_heartbeat", "lease_release", "lease_expired"} <= set(kinds)
    selected = next(e for e in events if e["kind"] == "selection")
    assert selected["provider"] == "mock" and selected["model"] == "approved-model"
    assert selected["machine"] == "host-a" and selected["lease_id"] == lease.lease_id
    assert "SECRET_REFERENCE" not in json.dumps(events)
    assert "prompt" not in json.dumps(events)

@pytest.mark.parametrize('table,field', [('location','checked_at'), ('observation','observed_at'), ('observation','stale_after')])
def test_corrupt_numeric_data_cli_fails_closed(state, capsys, table, field):
    store, path = state
    row = store.db.execute(f'SELECT rowid AS rid,data FROM {table} LIMIT 1').fetchone()
    data = json.loads(row['data'])
    data[field] = None
    store.db.execute(f'UPDATE {table} SET data=? WHERE rowid=?', (json.dumps(data), row['rid']))
    for command in ('status', 'accounts'):
        assert main(['--db', str(path), command]) == 2
        assert 'local_state_unavailable_or_invalid' in capsys.readouterr().out
    assert main(['--db', str(path), 'doctor', 'alias-a', '--machine', 'host-a']) == 2
    assert 'local_state_unavailable_or_invalid' in capsys.readouterr().out


def test_verified_recovery_becomes_unknown_not_exhausted(state):
    store, _ = state
    store.observe(Observation('weekly', 0, 100, None, 'verified', Quality.AUTHORITATIVE, NOW + 1, 300))
    store.observe(Observation('weekly', 80, 100, None, 'verified', Quality.AUTHORITATIVE, NOW + 2, 1))
    assert choose(store, now=NOW + 2).account_id == 'a'
    decision = choose(store, replace(REQUEST, allow_unknown=True), now=NOW + 3)
    assert decision.account_id == 'a' and decision.quality == Quality.UNKNOWN
    assert choose(store, now=NOW + 3).account_id is None


def test_report_ignores_future_quota_evidence(state):
    from qman.cli import report
    store, _ = state
    store.observe(Observation('weekly', 0, 100, None, 'verified', Quality.AUTHORITATIVE, NOW + 100, 300))
    assert choose(store, now=NOW + 1).account_id == 'a'
    report_row = report(store, NOW + 1, 'host-a', 'mock')[0]
    assert next(p for p in report_row['quota'] if p['pool'] == 'weekly')['state'] != Quota.EXHAUSTED


def test_release_event_uses_release_time(state):
    store, _ = state
    lease = store.acquire(REQUEST, key='release-timeline', now=NOW)
    assert store.heartbeat(lease.lease_id, REQUEST, now=NOW + 10)
    store.auth_result('a', 'host-a', 'mock-client', now=NOW + 20, verified=True)
    assert store.release(lease.lease_id, REQUEST, now=NOW + 21)
    row = store.db.execute("SELECT at FROM event WHERE kind='lease_release' ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == NOW + 21


def test_audit_provenance_scoped_and_denials_explained(state):
    store, _ = state
    store.put_pool(Pool('unrelated', 'a', ('other-model',), 'weekly'))
    store.observe(Observation('unrelated', None, None, None, 'fixture', Quality.UNKNOWN, NOW, 300))
    store.acquire(REQUEST, key='scoped-audit', now=NOW)
    row = store.db.execute("SELECT provenance FROM event WHERE kind='selection' ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0] == 'authoritative'
    store.auth_result('a', 'host-a', 'mock-client', now=NOW + 1, category=Error.AUTH)
    store.acquire(REQUEST, key='denied-audit', now=NOW + 2)
    row = store.db.execute("SELECT reason,provenance FROM event WHERE kind='selection' ORDER BY id DESC LIMIT 1").fetchone()
    assert row['reason'] == 'no_eligible_account'
    assert row['provenance'] == 'login_required_or_unverified'

@pytest.mark.parametrize('table,field', [('location','checked_at'), ('location','expires_at'),
                                         ('observation','observed_at'), ('observation','stale_after'),
                                         ('observation','remaining'), ('observation','limit'),
                                         ('observation','reset_at')])
def test_huge_numeric_data_sanitized(state, capsys, table, field):
    store, path = state
    row = store.db.execute(f'SELECT rowid AS rid,data FROM {table} LIMIT 1').fetchone()
    data = json.loads(row['data'])
    data[field] = 10 ** 400
    store.db.execute(f'UPDATE {table} SET data=? WHERE rowid=?', (json.dumps(data), row['rid']))
    for args in (('status',), ('accounts',), ('doctor', 'alias-a', '--machine', 'host-a')):
        assert main(['--db', str(path), *args]) == 2
        assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


def test_selected_quota_provenance_survives_other_account_rejection(state):
    store, _ = state
    store.put_account(Account('b', 'mock', 'alias-b', ('approved-model',),
                              ('host-a',), ('mock-client',), authorized=True))
    store.put_location(Location('b', 'host-a', 'mock-client', Auth.EXPIRED, NOW))
    decision = store.acquire(REQUEST, key='mixed-eligibility', now=NOW)
    assert decision.account_id == 'a'
    assert ('b', 'login_required_or_unverified') in decision.rejected
    row = store.db.execute("SELECT quality,provenance FROM event WHERE kind='selection' ORDER BY id DESC LIMIT 1").fetchone()
    assert row['quality'] == 'authoritative'
    assert row['provenance'] == 'authoritative'


def test_denial_events_have_redacted_distinct_request_correlations(state):
    from hashlib import sha256
    store, _ = state
    store.auth_result('a', 'host-a', 'mock-client', now=NOW + 1, category=Error.AUTH)
    keys = ('secret-request-one', 'secret-request-two')
    for i, key in enumerate(keys):
        decision = store.acquire(replace(REQUEST, session=f'secret-session-{i}'),
                                 key=key, now=NOW + 2 + i)
        assert decision.account_id is None
    rows = list(store.db.execute("SELECT request_id,lease_id FROM event WHERE kind='selection' ORDER BY id"))
    assert [row['request_id'] for row in rows] == [sha256(key.encode()).hexdigest() for key in keys]
    assert all(row['lease_id'] is None for row in rows)
    events = json.dumps([dict(row) for row in store.db.execute('SELECT * FROM event')])
    assert 'secret-request' not in events and 'secret-session' not in events


@pytest.mark.parametrize('table,field', [('pool','id'), ('pool','account_id'),
                                         ('observation','pool_id'), ('account','id')])
def test_unhashable_persisted_identifiers_fail_closed(state, capsys, table, field):
    store, path = state
    row = store.db.execute(f'SELECT rowid AS rid,data FROM {table} LIMIT 1').fetchone()
    data = json.loads(row['data'])
    data[field] = []
    store.db.execute(f'UPDATE {table} SET data=? WHERE rowid=?', (json.dumps(data), row['rid']))
    for args in (('status',), ('accounts',), ('doctor', 'alias-a', '--machine', 'host-a')):
        assert main(['--db', str(path), *args]) == 2
        assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


@pytest.mark.parametrize('field', ['authorized', 'enabled'])
def test_malformed_permission_flag_cannot_admit(state, capsys, field):
    store, path = state
    row = store.db.execute("SELECT data FROM account WHERE id='a'").fetchone()
    data = json.loads(row[0]); data[field] = 'false'
    store.db.execute("UPDATE account SET data=? WHERE id='a'", (json.dumps(data),))
    with pytest.raises(ValueError, match='invalid persisted state'):
        store.acquire(REQUEST, key='invalid-permission', now=NOW)
    assert store.db.execute("SELECT count(*) FROM lease").fetchone()[0] == 0
    assert main(['--db', str(path), 'status']) == 2
    assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


def test_mismatched_observation_cannot_hide_exhaustion(state, capsys):
    store, path = state
    store.observe(Observation('weekly', 0, 100, None, 'fixture', Quality.AUTHORITATIVE, NOW + 1, 300))
    row = store.db.execute('SELECT id,data FROM observation WHERE pool_id=? ORDER BY id DESC LIMIT 1', ('weekly',)).fetchone()
    data = json.loads(row['data']); data['pool_id'] = 'missing-pool'
    store.db.execute('UPDATE observation SET data=? WHERE id=?', (json.dumps(data), row['id']))
    with pytest.raises(ValueError, match='invalid persisted state'):
        store.acquire(REQUEST, key='corrupt-exhaustion', now=NOW + 2)
    assert store.db.execute('SELECT count(*) FROM lease').fetchone()[0] == 0
    assert main(['--db', str(path), 'status']) == 2
    assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


@pytest.mark.parametrize('field,value', [('account_id', []), ('machine', {}), ('client', None),
                                         ('machine', 'other-machine')])
def test_corrupt_location_identity_rejected(state, capsys, field, value):
    store, path = state
    row = store.db.execute('SELECT rowid AS rid,data FROM location LIMIT 1').fetchone()
    data = json.loads(row['data']); data[field] = value
    store.db.execute('UPDATE location SET data=? WHERE rowid=?', (json.dumps(data), row['rid']))
    for args in (('status',), ('accounts',), ('doctor', 'alias-a', '--machine', 'host-a')):
        assert main(['--db', str(path), *args]) == 2
        assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


@pytest.mark.parametrize('table,field,value', [
    ('pool','models','approved-model'), ('pool','models',{}), ('pool','models',[7]),
    ('account','models','approved-model'), ('account','machines','host-a'),
    ('account','clients',{'mock-client': True}), ('account','models',[None]),
])
def test_malformed_scope_collections_fail_closed(state, capsys, table, field, value):
    store, path = state
    row = store.db.execute(f'SELECT rowid AS rid,data FROM {table} LIMIT 1').fetchone()
    data = json.loads(row['data']); data[field] = value
    store.db.execute(f'UPDATE {table} SET data=? WHERE rowid=?', (json.dumps(data), row['rid']))
    with pytest.raises(ValueError, match='invalid persisted state'):
        store.acquire(REQUEST, key='malformed-collection', now=NOW)
    assert store.db.execute('SELECT count(*) FROM lease').fetchone()[0] == 0
    assert main(['--db', str(path), 'status']) == 2
    assert json.loads(capsys.readouterr().out)['error'] == 'local_state_unavailable_or_invalid'


def test_corrupt_exhausted_pool_scope_cannot_admit_or_extend(state):
    store, _ = state
    lease = store.acquire(REQUEST, key='prior-healthy', now=NOW, ttl=30)
    assert lease.lease_id
    store.observe(Observation('weekly', 0, 100, None, 'fixture', Quality.AUTHORITATIVE, NOW + 1, 300))
    row = store.db.execute("SELECT data FROM pool WHERE id='weekly'").fetchone()
    data = json.loads(row[0]); data['models'] = 'approved-model'
    store.db.execute("UPDATE pool SET data=? WHERE id='weekly'", (json.dumps(data),))
    with pytest.raises(ValueError, match='invalid persisted state'):
        store.acquire(REQUEST, key='bypass-exhaustion', now=NOW + 2)
    with pytest.raises(ValueError, match='invalid persisted state'):
        store.heartbeat(lease.lease_id, REQUEST, now=NOW + 2)
    assert store.db.execute("SELECT expires_at FROM lease WHERE id=?", (lease.lease_id,)).fetchone()[0] == NOW + 30
    assert store.db.execute("SELECT count(*) FROM lease").fetchone()[0] == 1
