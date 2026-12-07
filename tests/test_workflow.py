from dataclasses import replace
import json
import sqlite3

import pytest

from qman.cli import demo, main
from qman.store import Store
from qman.workflow import Binding, Workflow


def binding(**changes):
    base = Binding('task', 'session', 'mock', 'original', 'demo', 'mock',
                   'mock-model', 'demo', 'demo-host', 'mock-client', True,
                   '1.25', 'quota exhausted')
    return replace(base, **changes)


@pytest.fixture
def ledger(tmp_path):
    store = Store(str(tmp_path / 'qman.db'))
    store.migrate()
    yield store, Workflow(store)
    store.close()


def propose(workflow, b=None):
    return workflow.propose('request', b or binding(), expires_at=200, now=100)


def approve(workflow, b=None, now=110):
    return workflow.decide('request', b or binding(), operator='local-owner', approve=True, now=now)


def test_restart_and_one_use(tmp_path):
    path = str(tmp_path / 'restart.db')
    store = Store(path)
    store.migrate()
    w = Workflow(store)
    assert propose(w)['state'] == 'suspended'
    approve(w)
    store.close()
    store = Store(path)
    w = Workflow(store)
    assert w.status('request', now=111)['decision'] == 'approved'
    assert w.resume('request', binding(), now=112)['authorized']
    store.close()
    store = Store(path)
    w = Workflow(store)
    result = w.resume('request', binding(), now=113)
    assert result['state'] == 'resumed' and not result['authorized']
    assert sum(e['reason'] == 'approved_resume' for e in result['events']) == 1
    store.close()


def test_absent_denied_and_final_decision(ledger):
    _, w = ledger
    propose(w)
    assert not w.resume('request', binding(), now=101)['authorized']
    denied = w.decide('request', binding(), operator='owner', approve=False, now=110)
    assert denied['state'] == 'suspended' and denied['decision'] == 'rejected'
    again = w.decide('request', binding(), operator='owner', approve=False, now=111)
    assert len(again['events']) == len(denied['events'])
    with pytest.raises(ValueError):
        approve(w, now=112)
    assert not w.resume('request', binding(), now=113)['authorized']


@pytest.mark.parametrize('changes', [
    {'task_id': 'other'}, {'session_id': 'other'}, {'current_provider': 'other'},
    {'current_model': 'other'}, {'current_account': 'other'},
    {'target_provider': 'other'}, {'target_model': 'other'},
    {'target_account': 'other'}, {'max_cost_usd': '2.50'},
    {'machine': 'other'}, {'client': 'other'}, {'paid': False, 'max_cost_usd': '0'},
])
def test_wrong_binding_never_authorizes(ledger, changes):
    _, w = ledger
    propose(w)
    wrong = binding(**changes)
    assert not w.decide('request', wrong, operator='owner', approve=True, now=105)['authorized']
    assert w.status('request', now=106)['decision'] is None
    approve(w)
    result = w.resume('request', wrong, now=111)
    assert result['state'] == 'suspended' and not result['authorized']
    assert not w.resume('request', binding(), now=112)['authorized']


def test_expiry_and_rollback_clock(ledger):
    _, w = ledger
    propose(w)
    approve(w)
    assert w.status('request', now=200)['state'] == 'suspended'
    result = w.resume('request', binding(), now=200)
    assert result['reason'] == 'approval_expired' and not result['authorized']
    with pytest.raises(ValueError):
        w.resume('request', binding(), now=150)
    assert not w.decide('request', binding(), operator='owner', approve=True, now=201)['authorized']


def test_late_approval_is_not_recorded(ledger):
    _, w = ledger
    propose(w)
    result = approve(w, now=200)
    assert result['decision'] is None and result['state'] == 'suspended'


def test_immutable_proposal_audit_and_migration(ledger):
    store, w = ledger
    first = propose(w)
    assert len(propose(w)['events']) == len(first['events'])
    with pytest.raises(ValueError):
        propose(w, binding(target_model='other'))
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute("UPDATE approval_request SET expires_at=999 WHERE id='request'")
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute('DELETE FROM approval_event')
    store.migrate()
    store.check_schema()


def test_upgrade_preserves_existing_data(tmp_path):
    from qman.store import MIGRATIONS
    store = Store(str(tmp_path / 'old.db'))
    store.db.execute('CREATE TABLE schema_migration(version INTEGER PRIMARY KEY)')
    for version, statements in enumerate(MIGRATIONS[:-1], 1):
        for statement in statements:
            store.db.execute(statement)
        store.db.execute('INSERT INTO schema_migration VALUES (?)', (version,))
    demo(store, 100)
    store.migrate()
    assert store.db.execute('SELECT id FROM account').fetchone()[0] == 'demo'
    propose(Workflow(store))
    store.close()


def test_same_model_verified_recovery_is_distinct(ledger):
    store, w = ledger
    b = binding(current_model='mock-model', paid=False, max_cost_usd='0')
    propose(w, b)
    assert not w.resume('request', b, now=101, recovery=True)['authorized']
    demo(store, 102)
    result = w.resume('request', b, now=103, recovery=True)
    assert result['authorized'] and result['reason'] == 'same_model_verified_recovery'


def test_recovery_rechecks_evidence_and_denial(ledger):
    store, w = ledger
    demo(store, 100)
    # A reset timestamp or stale auth is not verified recovery.
    b = binding(current_model='mock-model', paid=False, max_cost_usd='0')
    w.propose('request', b, expires_at=20000, now=100)
    assert not w.resume('request', b, now=19000, recovery=True)['authorized']
    demo(store, 19001)
    w.decide('request', b, operator='owner', approve=False, now=19002)
    assert not w.resume('request', b, now=19003, recovery=True)['authorized']


def test_paid_or_different_model_cannot_use_recovery(ledger):
    store, w = ledger
    demo(store, 100)
    propose(w)
    assert not w.resume('request', binding(), now=101, recovery=True)['authorized']


def test_concurrent_consumers_get_only_one_permit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path = str(tmp_path / 'concurrent.db')
    store = Store(path)
    store.migrate()
    propose(Workflow(store))
    approve(Workflow(store))
    store.close()
    barrier = Barrier(2)

    def consume():
        connection = Store(path)
        try:
            barrier.wait(timeout=5)
            return Workflow(connection).resume('request', binding(), now=112)['authorized']
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: consume(), range(2)))
    assert sorted(results) == [False, True]


@pytest.mark.parametrize('quality_name,remaining,reset_at', [
    ('AUTHORITATIVE', 0, 101), ('UNKNOWN', 50, 1000), ('ESTIMATED', 50, 1000),
])
def test_quota_recovery_needs_verified_positive_evidence(ledger, quality_name, remaining, reset_at):
    from qman.models import Quality
    store, w = ledger
    demo(store, 100)
    observation = next(iter(store.snapshot(now=100)[3].values()))
    store.observe(replace(observation, remaining=remaining, reset_at=reset_at,
                          quality=Quality[quality_name], observed_at=101))
    b = binding(current_model='mock-model', paid=False, max_cost_usd='0')
    propose(w, b)
    result = w.resume('request', b, now=102, recovery=True)
    assert result['state'] == 'suspended' and not result['authorized']


def test_cli_offline_roundtrip(tmp_path, capsys):
    db = str(tmp_path / 'cli.db')
    document = tmp_path / 'binding.json'
    document.write_text(binding().encode())
    assert main(['--db', db, 'init']) == 0
    capsys.readouterr()
    import time
    expiry = str(time.time() + 1000)
    prefix = ['--db', db, 'approval']
    assert main(prefix + ['propose', 'request', '--binding', str(document), '--expires-at', expiry]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['approval']['state'] == 'suspended'
    assert main(prefix + ['decide', 'request', '--binding', str(document), '--operator', 'owner', '--decision', 'approve']) == 0
    capsys.readouterr()
    assert main(prefix + ['resume', 'request', '--binding', str(document)]) == 0
    assert json.loads(capsys.readouterr().out)['approval']['authorized']
    assert main(prefix + ['resume', 'request', '--binding', str(document)]) == 3
    assert not json.loads(capsys.readouterr().out)['approval']['authorized']


@pytest.mark.parametrize('approved', [False, True])
@pytest.mark.parametrize('recovery', [False, True])
def test_binding_invalidation_survives_retries_and_restart(tmp_path, approved, recovery):
    path = str(tmp_path / 'invalidated.db')
    b = binding(current_model='mock-model', paid=False, max_cost_usd='0')
    store = Store(path)
    store.migrate()
    demo(store, 100)
    w = Workflow(store)
    propose(w, b)
    if approved:
        approve(w, b)
    result = w.resume('request', replace(b, session_id='wrong'), now=111, recovery=recovery)
    assert result['reason'] == 'binding_mismatch' and not result['authorized']
    store.close()

    store = Store(path)
    try:
        w = Workflow(store)
        for now, recover in enumerate((False, False, True, True), 112):
            result = w.resume('request', b, now=now, recovery=recover)
            assert result['reason'] == 'binding_mismatch'
            assert result['state'] == 'suspended' and not result['authorized']
        assert approve(w, b, now=116)['state'] == 'suspended'
        assert not w.resume('request', b, now=117)['authorized']
        assert not w.resume('request', b, now=118, recovery=True)['authorized']
        assert w.status('request', now=200)['reason'] == 'binding_mismatch'
        assert not w.resume('request', b, now=201, recovery=True)['authorized']
        # Only a separately reviewed request can grant a new permit.
        w.propose('new-request', b, expires_at=300, now=202)
        w.decide('new-request', b, operator='local-owner', approve=True, now=203)
        assert w.resume('new-request', b, now=204)['authorized']
    finally:
        store.close()


@pytest.mark.parametrize('document', [
    b'[' * 2000 + b'0' + b']' * 2000,
    b'{"task_id":' + b'[' * 500 + b'0' + b']' * 500 + b'}',
    b'{"reason":"' + b'x' * 65536 + b'"}',
])
@pytest.mark.parametrize('action', ['propose', 'decide', 'resume', 'recover'])
def test_cli_rejects_nested_and_oversized_bindings(tmp_path, capsys, document, action):
    db = str(tmp_path / 'input.db')
    assert main(['--db', db, 'init']) == 0
    capsys.readouterr()
    path = tmp_path / 'binding.json'
    path.write_bytes(document)
    args = ['--db', db, 'approval', action, 'request', '--binding', str(path)]
    if action == 'propose':
        args += ['--expires-at', '2000000000']
    elif action == 'decide':
        args += ['--operator', 'owner', '--decision', 'approve']
    assert main(args) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)['error'] == 'local_state_unavailable_or_invalid'
    assert captured.err == ''


@pytest.mark.parametrize('corruption', ['text', 'blob', 'infinite', 'negative',
                                      'before_creation', 'backwards', 'future',
                                      'missing_timestamp', 'missing_history'])
@pytest.mark.parametrize('action', ['status', 'propose', 'decide', 'resume', 'recover'])
def test_cli_rejects_corrupt_approval_audit(tmp_path, capsys, monkeypatch, corruption, action):
    db = str(tmp_path / 'corrupt.db')
    store = Store(db)
    store.migrate()
    w = Workflow(store)
    propose(w)
    approve(w)
    before = tuple(store.db.execute('SELECT * FROM approval_request').fetchone())
    store.db.execute('DROP TRIGGER approval_event_no_update')
    if corruption == 'missing_history':
        store.db.execute('DROP TRIGGER approval_event_no_delete')
        store.db.execute('DELETE FROM approval_event')
    elif corruption == 'missing_timestamp':
        store.db.execute('ALTER TABLE approval_event RENAME COLUMN at TO old_at')
        store.db.execute('ALTER TABLE approval_event ADD COLUMN at REAL')
    else:
        values = {'text': 'secret-audit-content', 'blob': b'secret-audit-content',
                  'infinite': float('inf'), 'negative': -1, 'before_creation': 99,
                  'backwards': 105, 'future': 121}
        # Corrupt an older event: a valid max(at) must not hide invalid history.
        store.db.execute('UPDATE approval_event SET at=? WHERE id=2', (values[corruption],))
    store.close()
    monkeypatch.setattr('qman.cli.time.time', lambda: 120)
    path = tmp_path / 'binding.json'
    path.write_text(binding().encode())
    args = ['--db', db, 'approval', action, 'request']
    if action != 'status':
        args += ['--binding', str(path)]
    if action == 'propose':
        args += ['--expires-at', '200']
    elif action == 'decide':
        args += ['--operator', 'local-owner', '--decision', 'approve']
    assert main(args) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)['error'] == 'local_state_unavailable_or_invalid'
    assert 'secret' not in captured.out and captured.err == ''
    store = Store(db)
    try:
        assert tuple(store.db.execute('SELECT * FROM approval_request').fetchone()) == before
    finally:
        store.close()
