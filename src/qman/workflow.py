"""Offline, trusted-local approval ledger. This module never executes work.

The operator label is audit metadata, not authentication. See docs/APPROVALS.md.
"""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
import json
from math import isfinite


MIGRATIONS = (
    "CREATE TABLE approval_request (id TEXT PRIMARY KEY, binding TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL CHECK(state IN ('suspended','approved','resumed')), decision TEXT CHECK(decision IN ('approved','rejected')), operator TEXT, decided_at REAL, reason TEXT NOT NULL)",
    "CREATE TABLE approval_event (id INTEGER PRIMARY KEY, request_id TEXT NOT NULL REFERENCES approval_request(id), at REAL NOT NULL, prior_state TEXT, new_state TEXT NOT NULL, reason TEXT NOT NULL, operator TEXT)",
    "CREATE TRIGGER approval_binding_immutable BEFORE UPDATE OF id,binding,created_at,expires_at ON approval_request BEGIN SELECT RAISE(ABORT, 'immutable approval binding'); END",
    "CREATE TRIGGER approval_decision_immutable BEFORE UPDATE OF decision,operator,decided_at ON approval_request WHEN OLD.decision IS NOT NULL BEGIN SELECT RAISE(ABORT, 'immutable operator decision'); END",
    "CREATE TRIGGER approval_request_no_delete BEFORE DELETE ON approval_request BEGIN SELECT RAISE(ABORT, 'immutable approval request'); END",
    "CREATE TRIGGER approval_event_no_update BEFORE UPDATE ON approval_event BEGIN SELECT RAISE(ABORT, 'append only approval audit'); END",
    "CREATE TRIGGER approval_event_no_delete BEFORE DELETE ON approval_event BEGIN SELECT RAISE(ABORT, 'append only approval audit'); END",
)


@dataclass(frozen=True)
class Binding:
    task_id: str
    session_id: str
    current_provider: str
    current_model: str
    current_account: str
    target_provider: str
    target_model: str
    target_account: str
    machine: str
    client: str
    paid: bool
    max_cost_usd: str
    reason: str

    def __post_init__(self):
        for key, value in asdict(self).items():
            if key not in ('paid', 'max_cost_usd') and (
                    not isinstance(value, str) or not value.strip()):
                raise ValueError('binding identity and reason are required')
        if type(self.paid) is not bool or not isinstance(self.max_cost_usd, str):
            raise ValueError('cost must be an exact decimal string and paid a boolean')
        try:
            cost = Decimal(self.max_cost_usd)
        except InvalidOperation as exc:
            raise ValueError('invalid cost ceiling') from exc
        if not cost.is_finite() or cost < 0 or (not self.paid and cost != 0):
            raise ValueError('invalid cost ceiling')

    @property
    def same_model(self):
        return (self.current_provider, self.current_model, self.current_account) == (
            self.target_provider, self.target_model, self.target_account)

    def encode(self):
        return json.dumps(asdict(self), sort_keys=True, separators=(',', ':'))


class Workflow:
    def __init__(self, store):
        self.store = store
        self.db = store.db

    @staticmethod
    def _time(now):
        if type(now) not in (int, float) or not isfinite(now) or now < 0:
            raise ValueError('invalid clock')

    def _row(self, request_id):
        row = self.db.execute('SELECT * FROM approval_request WHERE id=?',
                              (request_id,)).fetchone()
        if row is None:
            raise ValueError('unknown approval request')
        return row

    def _event(self, request_id, now, prior, new, reason, operator=None):
        self.db.execute('INSERT INTO approval_event(request_id,at,prior_state,new_state,reason,operator) VALUES (?,?,?,?,?,?)',
                        (request_id, now, prior, new, reason, operator))

    def _transition(self, row, state, reason, now, operator=None):
        if row['state'] == state and row['reason'] == reason:
            return
        self.db.execute('UPDATE approval_request SET state=?,reason=? WHERE id=?',
                        (state, reason, row['id']))
        self._event(row['id'], now, row['state'], state, reason, operator)

    def _clock(self, row, now):
        # SQLite's aggregate max can hide malformed older timestamps. Validate
        # the full persisted timeline before comparing or authorizing anything.
        self._time(row['created_at'])
        self._time(row['expires_at'])
        events = self.db.execute('SELECT at FROM approval_event WHERE request_id=? ORDER BY id',
                                 (row['id'],))
        last = row['created_at']
        found = False
        for event in events:
            at = event['at']
            self._time(at)
            if at < last:
                raise ValueError('invalid approval audit history')
            last = at
            found = True
        if not found:
            raise ValueError('missing approval audit history')
        if now < last:
            raise ValueError('clock moved backwards')

    def propose(self, request_id, binding: Binding, *, expires_at, now):
        self._time(now)
        self._time(expires_at)
        if not isinstance(request_id, str) or not request_id.strip() or expires_at <= now:
            raise ValueError('request identity and future expiry required')
        with self.store.transaction():
            row = self.db.execute('SELECT * FROM approval_request WHERE id=?',
                                  (request_id,)).fetchone()
            if row is not None:
                if row['binding'] != binding.encode() or row['expires_at'] != expires_at:
                    raise ValueError('request identity already bound')
                self._clock(row, now)
            else:
                self.db.execute("INSERT INTO approval_request VALUES (?,?,?,?,'suspended',NULL,NULL,NULL,'approval_absent')",
                                (request_id, binding.encode(), now, expires_at))
                # Persist the proposal lifecycle atomically; no running work is implied.
                prior = None
                for state in ('blocked', 'options_proposed', 'awaiting_approval', 'suspended'):
                    self._event(request_id, now, prior, state, 'approval_absent')
                    prior = state
        return self.status(request_id, now=now)

    def status(self, request_id, *, now):
        self._time(now)
        # Reconcile expiry durably, including when the only action after restart
        # is a status query. Approval status is consequently a write operation.
        with self.store.transaction():
            record = self._row(request_id)
            self._clock(record, now)
            if (record['state'] != 'resumed' and record['reason'] != 'binding_mismatch'
                    and now >= record['expires_at']):
                self._transition(record, 'suspended', 'approval_expired', now)
            row = dict(self._row(request_id))
        row['binding'] = json.loads(row['binding'])
        row['authorized'] = False  # Only a fresh consume operation can grant a local permit.
        row['events'] = [dict(r) for r in self.db.execute(
            'SELECT * FROM approval_event WHERE request_id=? ORDER BY id', (request_id,))]
        return row

    def decide(self, request_id, binding: Binding, *, operator, approve, now):
        self._time(now)
        if type(approve) is not bool or not isinstance(operator, str) or not operator.strip():
            raise ValueError('explicit decision and local operator label required')
        with self.store.transaction():
            row = self._row(request_id)
            self._clock(row, now)
            if row['binding'] != binding.encode():
                self._event(request_id, now, row['state'], row['state'], 'binding_mismatch', operator)
            elif row['state'] == 'resumed':
                pass
            elif row['reason'] == 'binding_mismatch':
                pass
            elif now >= row['expires_at']:
                self._transition(row, 'suspended', 'approval_expired', now, operator)
            elif row['reason'] == 'approval_expired':
                pass
            elif row['decision'] is not None:
                if row['decision'] != ('approved' if approve else 'rejected') or row['operator'] != operator:
                    raise ValueError('operator decision is final')
            else:
                decision = 'approved' if approve else 'rejected'
                self.db.execute('UPDATE approval_request SET decision=?,operator=?,decided_at=? WHERE id=?',
                                (decision, operator, now, request_id))
                self._event(request_id, now, row['state'], decision, 'operator_decision', operator)
                self._transition(row, 'approved' if approve else 'suspended',
                                 'operator_approved' if approve else 'operator_rejected', now, operator)
        return self.status(request_id, now=now)

    def resume(self, request_id, binding: Binding, *, now, recovery=False):
        """Consume once, atomically. Replay returns authorized=False; never executes work."""
        self._time(now)
        granted = False
        with self.store.transaction():
            row = self._row(request_id)
            self._clock(row, now)
            if row['state'] == 'resumed':
                pass
            elif row['reason'] == 'binding_mismatch':
                # A consumption mismatch permanently invalidates this request,
                # including recovery. Keep the durable marker across retries.
                pass
            elif row['binding'] != binding.encode():
                # A new reviewed request is required after any consume mismatch.
                self._transition(row, 'suspended', 'binding_mismatch', now)
            elif now >= row['expires_at'] or row['reason'] == 'approval_expired':
                self._transition(row, 'suspended', 'approval_expired', now)
            elif row['decision'] == 'rejected':
                self._transition(row, 'suspended', 'operator_rejected', now)
            elif recovery:
                if binding.paid or not binding.same_model:
                    self._transition(row, 'suspended', 'recovery_scope_mismatch', now)
                elif self._verified_recovery(binding, now):
                    self._transition(row, 'resumed', 'same_model_verified_recovery', now)
                    granted = True
                else:
                    self._transition(row, 'suspended', 'recovery_unverified', now)
            elif row['state'] == 'approved' and row['decision'] == 'approved':
                self._transition(row, 'resumed', 'approved_resume', now, row['operator'])
                granted = True
            else:
                self._transition(row, 'suspended', 'approval_absent', now)
        result = self.status(request_id, now=now)
        result['authorized'] = granted
        return result

    def _verified_recovery(self, binding, now):
        from .models import Quality, Request
        from .selection import select
        accounts, locations, pools, observations = self.store.snapshot(now=now)
        accounts = [a for a in accounts if a.id == binding.target_account]
        relevant = [p for p in pools if p.account_id == binding.target_account
                    and binding.target_model in p.models]
        if not relevant or any(p.id not in observations or observations[p.id].quality != Quality.AUTHORITATIVE
                               for p in relevant):
            return False
        counts = dict(self.db.execute("SELECT account_id,count(*) FROM lease WHERE state='active' AND expires_at>? GROUP BY account_id", (now,)))
        request = Request(binding.target_provider, binding.target_model, binding.machine,
                          binding.client, binding.session_id,
                          ((binding.target_provider, binding.target_model),))
        return select(request, accounts, locations, pools, observations, counts,
                      now=now).account_id == binding.target_account
