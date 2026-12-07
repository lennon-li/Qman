"""Single-host SQLite state. Every lease admission holds a write transaction."""

from contextlib import contextmanager
from dataclasses import asdict, replace
import json
import os
from hashlib import sha256
from math import isfinite
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .models import Account, Auth, Decision, Error, Location, Observation, Pool, Quality, Request
from .selection import select


MIGRATIONS = (
    (
        "CREATE TABLE provider (id TEXT PRIMARY KEY, client_type TEXT NOT NULL, capabilities TEXT NOT NULL)",
        "CREATE TABLE account (id TEXT PRIMARY KEY, provider TEXT NOT NULL REFERENCES provider(id), alias TEXT NOT NULL UNIQUE, data TEXT NOT NULL)",
        "CREATE TABLE location (account_id TEXT REFERENCES account(id), machine TEXT, client TEXT, data TEXT NOT NULL, PRIMARY KEY(account_id,machine,client))",
        "CREATE TABLE pool (id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES account(id), data TEXT NOT NULL)",
        "CREATE TABLE observation (id INTEGER PRIMARY KEY, pool_id TEXT NOT NULL REFERENCES pool(id), observed_at REAL NOT NULL, data TEXT NOT NULL)",
        "CREATE TABLE lease (id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES account(id), machine TEXT NOT NULL, client TEXT NOT NULL, session TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL, pool_ids TEXT NOT NULL, expires_at REAL NOT NULL, heartbeat_at REAL NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','expired','released')), decision TEXT NOT NULL)",
        "CREATE TABLE event (id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, account_id TEXT, machine TEXT, client TEXT, prior_state TEXT, new_state TEXT, category TEXT, reason TEXT, request_id TEXT)",
        "CREATE TABLE notification (id INTEGER PRIMARY KEY, account_id TEXT NOT NULL REFERENCES account(id), machine TEXT NOT NULL, client TEXT NOT NULL, trigger TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('pending','acknowledged','resolved')), UNIQUE(account_id,machine,client,trigger))",
    ),
    (
        "CREATE INDEX lease_active ON lease(account_id,state,expires_at)",
        "CREATE INDEX observation_latest ON observation(pool_id,observed_at DESC,id DESC)",
    ),
    (
        "ALTER TABLE event ADD COLUMN provider TEXT",
        "ALTER TABLE event ADD COLUMN model TEXT",
        "ALTER TABLE event ADD COLUMN lease_id TEXT",
        "ALTER TABLE event ADD COLUMN quality TEXT",
        "ALTER TABLE event ADD COLUMN provenance TEXT",
    ),
)


from .workflow import MIGRATIONS as APPROVAL_MIGRATIONS

MIGRATIONS += (APPROVAL_MIGRATIONS,)

# Offline Codex quota ledger. No selection/lease wiring or live provider adapter.
MIGRATIONS += ((
    "CREATE TABLE codex_account_state ("
    "account_id TEXT PRIMARY KEY NOT NULL REFERENCES account(id),"
    "provider_account_digest TEXT NOT NULL,"
    "observed_at REAL NOT NULL,"
    "state TEXT NOT NULL,"
    "checksum TEXT NOT NULL,"
    "schema_version INTEGER NOT NULL CHECK(schema_version=1))",
),)


# v2 adds independently expiring full-read permission evidence. Existing v1
# rows remain readable but their unknown permission TTL fails closed until a
# fresh full read. Keep the original migration unchanged for older databases.
MIGRATIONS += ((
    "CREATE TABLE codex_account_state_v2 ("
    "account_id TEXT PRIMARY KEY NOT NULL REFERENCES account(id),"
    "provider_account_digest TEXT NOT NULL,"
    "observed_at REAL NOT NULL,"
    "state TEXT NOT NULL,"
    "checksum TEXT NOT NULL,"
    "schema_version INTEGER NOT NULL CHECK(schema_version IN (1,2)))",
    "INSERT INTO codex_account_state_v2 "
    "(account_id,provider_account_digest,observed_at,state,checksum,schema_version) "
    "SELECT account_id,provider_account_digest,observed_at,state,checksum,schema_version "
    "FROM codex_account_state",
    "DROP TABLE codex_account_state",
    "ALTER TABLE codex_account_state_v2 RENAME TO codex_account_state",
),)

# Verified on-demand Codex monitoring, deliberately separate from routing.
MIGRATIONS += ((
    "CREATE TABLE codex_profile_binding ("
    "account_id TEXT PRIMARY KEY NOT NULL REFERENCES account(id),"
    "profile TEXT NOT NULL UNIQUE,provider_digest TEXT NOT NULL,"
    "user_digest TEXT NOT NULL,verified_at REAL NOT NULL,checksum TEXT NOT NULL,"
    "UNIQUE(provider_digest,user_digest))",
    "CREATE TABLE codex_collection_attempt ("
    "account_id TEXT PRIMARY KEY NOT NULL REFERENCES account(id),"
    "attempted_at REAL NOT NULL,outcome TEXT NOT NULL,category TEXT NOT NULL)",
),)

# Read-only external provider reports: native statusline snapshots (client-reported)
# and scoped GitHub Copilot AI-credit billing reports. Not account entitlement.
MIGRATIONS += ((
    "CREATE TABLE external_usage ("
    "provider TEXT NOT NULL,profile TEXT NOT NULL,"
    "observed_at REAL NOT NULL,stale_after REAL NOT NULL,"
    "source TEXT NOT NULL,payload TEXT NOT NULL,checksum TEXT NOT NULL,"
    "PRIMARY KEY(provider,profile))",
),)


# The prior Copilot cache was keyed only by (provider,profile) and omitted
# payer/period. Its billing values cannot be safely attributed; preserve them
# in an explicitly inactive legacy-audit table while copying Agy/Claude
# snapshots to the principal-aware live cache.
MIGRATIONS += ((
    "CREATE TABLE external_usage_legacy_unattributed ("
    "provider TEXT NOT NULL,profile TEXT NOT NULL,"
    "observed_at REAL NOT NULL,stale_after REAL NOT NULL,"
    "source TEXT NOT NULL,payload TEXT NOT NULL,checksum TEXT NOT NULL,"
    "PRIMARY KEY(provider,profile))",
    "INSERT INTO external_usage_legacy_unattributed "
    "(provider,profile,observed_at,stale_after,source,payload,checksum) "
    "SELECT provider,profile,observed_at,stale_after,source,payload,checksum "
    "FROM external_usage WHERE provider='copilot'",
    "CREATE TABLE external_usage_rekeyed ("
    "provider TEXT NOT NULL,profile TEXT NOT NULL,"
    "scope TEXT NOT NULL,principal TEXT NOT NULL,period TEXT NOT NULL,"
    "observed_at REAL NOT NULL,stale_after REAL NOT NULL,"
    "source TEXT NOT NULL,payload TEXT NOT NULL,checksum TEXT NOT NULL,"
    "PRIMARY KEY(provider,profile,scope,principal,period))",
    "INSERT INTO external_usage_rekeyed "
    "(provider,profile,scope,principal,period,observed_at,stale_after,source,payload,checksum) "
    "SELECT provider,profile,'','','',observed_at,stale_after,source,payload,checksum "
    "FROM external_usage WHERE provider IN ('agy','claude')",
    "DROP TABLE external_usage",
    "ALTER TABLE external_usage_rekeyed RENAME TO external_usage",
),)


def persisted_string_tuple(data, field):
    value = data[field]
    if type(value) is not list or any(type(item) is not str or not item for item in value):
        raise ValueError("invalid persisted collection")
    return tuple(value)


def encode(value):
    return json.dumps(asdict(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def validate_time(now: float):
    if not isfinite(now) or now < 0:
        raise ValueError("time must be finite and nonnegative")


class Store:
    def __init__(self, path: str | Path, *, readonly: bool = False, busy_timeout: float = 10):
        # Create new disk databases privately before SQLite opens them. Do not
        # change the process umask or silently chmod an operator's existing file.
        if not readonly and str(path) != ":memory:":
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        target = Path(path).resolve().as_uri() + "?mode=ro" if readonly else str(path)
        self.db = sqlite3.connect(target, timeout=busy_timeout, isolation_level=None, uri=readonly)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            if readonly:
                self.check_schema()
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def migrate(self):
        with self.transaction():
            self.db.execute("CREATE TABLE IF NOT EXISTS schema_migration (version INTEGER PRIMARY KEY)")
            applied = {r[0] for r in self.db.execute("SELECT version FROM schema_migration")}
            if applied - set(range(1, len(MIGRATIONS) + 1)):
                raise ValueError("database schema is newer than this Qman")
            for version, statements in enumerate(MIGRATIONS, 1):
                if version not in applied:
                    for statement in statements:
                        self.db.execute(statement)
                    self.db.execute("INSERT INTO schema_migration VALUES (?)", (version,))

    def check_schema(self):
        """Validate existing schema without mutating a read-only database."""
        versions = [row[0] for row in self.db.execute("SELECT version FROM schema_migration ORDER BY version")]
        if versions != list(range(1, len(MIGRATIONS) + 1)):
            raise ValueError("unsupported or incomplete database schema")
        required = {"provider", "account", "location", "pool", "observation", "lease", "event", "notification", "approval_request", "approval_event", "codex_account_state", "codex_profile_binding", "codex_collection_attempt", "external_usage",
                    "external_usage_legacy_unattributed"}
        present = {row[0] for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required.issubset(present):
            raise ValueError("incomplete database schema")

    def codex_ingest(self, account_id, provider_account_id, snapshot, *, now):
        """Trusted normalized ingestion; deliberately separate from selection."""
        from .codex_reconcile import CodexLedger
        return CodexLedger(self).ingest(account_id, provider_account_id, snapshot, now=now)

    def codex_status(self, account_id, provider_account_id, *, now):
        """Read-only Codex evidence; candidate_ready is not execution approval."""
        from .codex_reconcile import CodexLedger
        return CodexLedger(self).status(account_id, provider_account_id, now=now)

    def add_provider(self, provider: str, client_type: str, capabilities: tuple[str, ...] = ()):
        self.db.execute("INSERT INTO provider VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET client_type=excluded.client_type,capabilities=excluded.capabilities",
                        (provider, client_type, json.dumps(capabilities)))

    def put_account(self, account: Account):
        self.db.execute("INSERT INTO account VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET provider=excluded.provider,alias=excluded.alias,data=excluded.data",
                        (account.id, account.provider, account.alias, encode(account)))

    def put_location(self, location: Location):
        """Trusted fixture/import operation, not evidence of successful login."""
        self.db.execute("INSERT INTO location VALUES (?,?,?,?) ON CONFLICT(account_id,machine,client) DO UPDATE SET data=excluded.data",
                        (location.account_id, location.machine, location.client, encode(location)))

    def put_pool(self, pool: Pool):
        self.db.execute("INSERT INTO pool VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET account_id=excluded.account_id,data=excluded.data",
                        (pool.id, pool.account_id, encode(pool)))

    def observe(self, observation: Observation):
        self.db.execute("INSERT INTO observation(pool_id,observed_at,data) VALUES (?,?,?)",
                        (observation.pool_id, observation.observed_at, encode(observation)))

    def snapshot(self, *, now: float | None = None):
        try:
            return self._snapshot_unchecked(now=now)
        except (AttributeError, TypeError, KeyError, ValueError, json.JSONDecodeError):
            raise ValueError("invalid persisted state") from None

    def _snapshot_unchecked(self, *, now: float | None = None):
        accounts = []
        for row in self.db.execute("SELECT id,provider,alias,data FROM account ORDER BY id"):
            data = json.loads(row["data"])
            if any(data.get(k) != row[k] for k in ("id", "provider", "alias")):
                raise ValueError("account relational identity mismatch")
            for name in ("models", "machines", "clients"):
                data[name] = persisted_string_tuple(data, name)
            accounts.append(Account(**data))
        locations = []
        for row in self.db.execute("SELECT account_id,machine,client,data FROM location ORDER BY account_id,machine,client"):
            data = json.loads(row["data"])
            if any(data.get(k) != row[k] for k in ("account_id", "machine", "client")):
                raise ValueError("location relational identity mismatch")
            locations.append(Location(**data))
        pools = []
        for row in self.db.execute("SELECT id,account_id,data FROM pool ORDER BY id"):
            data = json.loads(row["data"])
            if any(data.get(k) != row[k] for k in ("id", "account_id")):
                raise ValueError("pool relational identity mismatch")
            data["models"] = persisted_string_tuple(data, "models")
            pools.append(Pool(**data))
        observations = {}
        exhausted = {}
        for row in self.db.execute("SELECT pool_id,observed_at,data FROM observation ORDER BY observed_at,id"):
            data = json.loads(row["data"])
            if data.get("pool_id") != row["pool_id"] or data.get("observed_at") != row["observed_at"]:
                raise ValueError("observation relational identity mismatch")
            observation = Observation(**data)
            pool_id = observation.pool_id
            # Future evidence cannot authorize a decision made in the past.
            if now is not None and observation.observed_at > now:
                continue
            # Unknown evidence cannot erase previously confirmed exhaustion.
            if observation.remaining is not None and observation.remaining <= 0 and observation.quality == Quality.AUTHORITATIVE:
                if pool_id not in exhausted or observation.observed_at >= exhausted[pool_id].observed_at:
                    exhausted[pool_id] = observation
            elif observation.remaining is not None and observation.remaining > 0 and observation.quality == Quality.AUTHORITATIVE:
                prior = exhausted.get(pool_id)
                if (prior is not None and observation.observed_at > prior.observed_at
                        and observation.stale_after > 0
                        and (observation.reset_at is None or observation.reset_at > observation.observed_at)):
                    # Recovery is a historical transition; freshness is checked separately
                    # by quota_state, never by resurrecting an older exhausted sample.
                    exhausted.pop(pool_id, None)
            observations[pool_id] = observation
        observations.update(exhausted)
        return accounts, locations, pools, observations

    def _event(self, *, at, kind, account_id=None, machine=None, client=None,
               prior_state=None, new_state=None, category=None, reason=None,
               request_id=None, provider=None, model=None, lease_id=None,
               quality=None, provenance=None):
        # Event values must be controlled identifiers/enums, never arbitrary request data.
        self.db.execute("""INSERT INTO event
            (at,kind,account_id,machine,client,prior_state,new_state,category,reason,
             request_id,provider,model,lease_id,quality,provenance)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (at,kind,account_id,machine,client,prior_state,new_state,category,reason,
             request_id,provider,model,lease_id,quality,provenance))

    def acquire(self, request: Request, *, key: str, now: float, ttl: float = 60) -> Decision:
        validate_time(now)
        if not key or not 0 < ttl <= 300:
            raise ValueError("idempotency key required; TTL must be in (0,300]")
        fingerprint = encode(request)
        with self.transaction():
            expired = list(self.db.execute("SELECT id,account_id,machine,client FROM lease WHERE state='active' AND expires_at<=?", (now,)))
            self.db.execute("UPDATE lease SET state='expired' WHERE state='active' AND expires_at<=?", (now,))
            for row in expired:
                self._event(at=now, kind="lease_expired", account_id=row["account_id"],
                            machine=row["machine"], client=row["client"], lease_id=row["id"],
                            prior_state="active", new_state="expired", reason="ttl_elapsed")
            prior = self.db.execute("SELECT * FROM lease WHERE request_key=?", (key,)).fetchone()
            if prior:
                if prior["fingerprint"] != fingerprint:
                    raise ValueError("idempotency key reused for a different request")
                if prior["state"] != "active":
                    return Decision(request.provider, request.model, None, "idempotency_key_finished", Quality.UNKNOWN)
                data = json.loads(prior["decision"])
                data["alternatives"] = tuple(data["alternatives"])
                data["rejected"] = tuple(tuple(r) for r in data["rejected"])
                return Decision(**data)
            accounts, locations, pools, observations = self.snapshot(now=now)
            counts = {r[0]: r[1] for r in self.db.execute("SELECT account_id,count(*) FROM lease WHERE state='active' GROUP BY account_id")}
            decision = select(request, accounts, locations, pools, observations, counts, now=now)
            if decision.account_id:
                decision = replace(decision, lease_id=uuid4().hex)
                pool_ids = [p.id for p in pools if p.account_id == decision.account_id and request.model in p.models]
                self.db.execute("INSERT INTO lease VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                (decision.lease_id, decision.account_id, request.machine, request.client,
                                 request.session, key, fingerprint, json.dumps(pool_ids), now + ttl, now,
                                 "active", encode(decision)))
            evidence = ",".join(sorted({observations[p.id].quality.value for p in pools
                if p.account_id == decision.account_id and request.model in p.models
                and p.id in observations})) if decision.account_id else None
            # Only bounded, predefined rejection codes enter the audit record.
            denial_codes = {"provider_or_model_mismatch", "disabled_or_unauthorized",
                            "machine_or_client_forbidden", "login_required_or_unverified",
                            "auth_stale_or_expired", "concurrency_limit",
                            "quota_exhausted_wait_for_verified_reset", "quota_unknown_or_stale"}
            if not decision.account_id and decision.rejected:
                evidence = ",".join(sorted({reason for _, reason in decision.rejected
                                            if reason in denial_codes}))
            # Correlate denied requests without logging the raw idempotency key.
            request_id = sha256(key.encode("utf-8")).hexdigest()
            self._event(at=now, kind="selection", account_id=decision.account_id,
                        request_id=request_id, machine=request.machine, client=request.client, reason=decision.reason,
                        provider=request.provider, model=request.model, lease_id=decision.lease_id,
                        quality=decision.quality.value, provenance=evidence,
                        new_state="leased" if decision.lease_id else "denied")
            return decision

    def heartbeat(self, lease_id: str, request: Request, *, now: float, ttl: float = 60) -> bool:
        validate_time(now)
        if not 0 < ttl <= 300:
            raise ValueError("TTL must be in (0,300]")
        with self.transaction():
            lease = self.db.execute("SELECT * FROM lease WHERE id=? AND fingerprint=? AND state='active' AND expires_at>?",
                                    (lease_id, encode(request), now)).fetchone()
            if lease is None or now < lease["heartbeat_at"]:
                return False
            accounts, locations, pools, observations = self.snapshot(now=now)
            counts = {r[0]: r[1] for r in self.db.execute(
                "SELECT account_id,count(*) FROM lease WHERE state='active' AND expires_at>? GROUP BY account_id", (now,))}
            counts[lease["account_id"]] = max(0, counts.get(lease["account_id"], 0) - 1)
            decision = select(replace(request, preferred_account=lease["account_id"]),
                              accounts, locations, pools, observations, counts, now=now)
            if decision.account_id != lease["account_id"]:
                return False
            updated = bool(self.db.execute(
                "UPDATE lease SET expires_at=?,heartbeat_at=? WHERE id=? AND state='active'",
                (now + ttl, now, lease_id)).rowcount)
            if updated:
                self._event(at=now, kind="lease_heartbeat", account_id=lease["account_id"],
                            machine=lease["machine"], client=lease["client"],
                            lease_id=lease_id, prior_state="active", new_state="active",
                            reason="eligibility_rechecked", provider=request.provider,
                            model=request.model, quality=decision.quality.value)
            return updated

    def release(self, lease_id: str, request: Request, *, now: float | None = None) -> bool:
        if now is None:
            now = time.time()
        validate_time(now)
        with self.transaction():
            lease = self.db.execute("SELECT * FROM lease WHERE id=? AND fingerprint=? AND state='active'",
                                    (lease_id, encode(request))).fetchone()
            if lease is None:
                return False
            updated = bool(self.db.execute("UPDATE lease SET state='released' WHERE id=? AND state='active'",
                                           (lease_id,)).rowcount)
            if updated:
                self._event(at=now, kind="lease_release",
                            account_id=lease["account_id"], machine=lease["machine"],
                            client=lease["client"], lease_id=lease_id,
                            prior_state="active", new_state="released",
                            provider=request.provider, model=request.model)
            return updated

    def auth_result(self, account_id: str, machine: str, client: str, *, now: float,
                    category: Error | None = None, verified: bool = False):
        """Only a trusted adapter's verified probe can restore an expired location."""
        validate_time(now)
        if verified and category is not None:
            raise ValueError("verification and failure cannot both be supplied")
        with self.transaction():
            row = self.db.execute("SELECT data FROM location WHERE account_id=? AND machine=? AND client=?",
                                  (account_id, machine, client)).fetchone()
            if row is None:
                raise ValueError("unknown credential location")
            location = Location(**json.loads(row[0]))
            prior = location.auth
            # Ignore delayed probes; never reverse a newer failure.
            if now < location.checked_at or (now == location.checked_at and verified and location.auth == Auth.EXPIRED):
                return
            if category == Error.AUTH:
                self.put_location(replace(location, auth=Auth.EXPIRED, checked_at=now))
                self.db.execute("INSERT INTO notification(account_id,machine,client,trigger,state) VALUES (?,?,?,'expired_login','pending') ON CONFLICT(account_id,machine,client,trigger) DO UPDATE SET state=CASE WHEN state='resolved' THEN 'pending' ELSE state END",
                                (account_id, machine, client))
            elif verified:
                self.put_location(replace(location, auth=Auth.READY, checked_at=now, expires_at=None))
                self.db.execute("UPDATE notification SET state='resolved' WHERE account_id=? AND machine=? AND client=?",
                                (account_id, machine, client))
            self.db.execute("INSERT INTO event(at,kind,account_id,machine,client,prior_state,new_state,category) VALUES (?,?,?,?,?,?,?,?)",
                            (now, "auth", account_id, machine, client, prior,
                             Auth.READY if verified else Auth.EXPIRED if category == Error.AUTH else prior, category))
