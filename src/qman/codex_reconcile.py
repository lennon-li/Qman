"""Offline, fail-closed Codex quota reconciliation backed by Qman's SQLite Store.

Not a provider adapter, account authentication check, or routing admission gate.
The caller is a trusted *offline* fixture/adapter boundary and must supply an
already configured account identity. No raw RPC messages or credentials persist.
"""

from hashlib import sha256
from contextlib import nullcontext
import json
from math import isfinite
import re

from .codex import CodexSnapshot
from .models import Quota

_STATE_VERSION = 2
_LEGACY_VERSION = 1
_MAX_TIME = 32_503_680_000
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_WINDOWS = 128
_KEYS = frozenset({
    "schema", "account_id", "provider_account_digest", "max_observed_at",
    "last_full_at", "permission", "permission_at", "permission_stale_after",
    "last_fingerprint", "windows",
})
_LEGACY_KEYS = _KEYS - {"permission_stale_after"}
_WINDOW_KEYS = frozenset({
    "bucket_id", "window", "percent_used", "resets_at", "duration_mins",
    "observed_at", "stale_after", "source", "latched_exhausted", "latched_at",
    "last_positive_full_at",
})


def _time(value):
    return type(value) in (int, float) and isfinite(value) and 0 <= value < _MAX_TIME


def _age(value):
    return _time(value) and 0 < value <= 604800


def _label(value):
    return type(value) is str and _LABEL.fullmatch(value) is not None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _invalid_constant(value):
    raise ValueError("invalid persisted Codex state")


def _validate_state(state, account_id, digest, *, version=_STATE_VERSION):
    """Check every persisted field, including identity and temporal invariants."""
    expected = _LEGACY_KEYS if version == _LEGACY_VERSION else _KEYS
    if version not in (_LEGACY_VERSION, _STATE_VERSION) or type(state) is not dict or state.keys() != expected:
        raise ValueError("invalid persisted Codex state")
    if (type(state["schema"]) is not int or state["schema"] != version
            or state["account_id"] != account_id
            or state["provider_account_digest"] != digest
            or type(state["provider_account_digest"]) is not str
            or not _DIGEST.fullmatch(state["provider_account_digest"])
            or not _time(state["max_observed_at"])
            or type(state["last_fingerprint"]) is not str
            or not _DIGEST.fullmatch(state["last_fingerprint"])):
        raise ValueError("invalid persisted Codex state")
    last_full = state["last_full_at"]
    permission_at = state["permission_at"]
    permission = state["permission"]
    if (last_full is not None and
            (not _time(last_full) or last_full > state["max_observed_at"])):
        raise ValueError("invalid persisted Codex state")
    if (permission_at is not None and
            (not _time(permission_at) or permission_at != last_full)):
        raise ValueError("invalid persisted Codex state")
    if (permission_at is None) != (last_full is None):
        raise ValueError("invalid persisted Codex state")
    if permission is not None and type(permission) is not bool:
        raise ValueError("invalid persisted Codex state")
    if version == _STATE_VERSION:
        permission_ttl = state["permission_stale_after"]
        if (permission_ttl is not None and not _age(permission_ttl)) or (
                last_full is None and permission_ttl is not None):
            raise ValueError("invalid persisted Codex state")
    windows = state["windows"]
    if type(windows) is not list or not windows or len(windows) > _MAX_WINDOWS:
        raise ValueError("invalid persisted Codex state")
    seen = set()
    for w in windows:
        if type(w) is not dict or w.keys() != _WINDOW_KEYS:
            raise ValueError("invalid persisted Codex state")
        if (not _label(w["bucket_id"]) or w["window"] not in ("primary", "secondary")
                or type(w["window"]) is not str or not _time(w["observed_at"])
                or w["observed_at"] > state["max_observed_at"]
                or not _age(w["stale_after"]) or not _label(w["source"])):
            raise ValueError("invalid persisted Codex state")
        key = (w["bucket_id"], w["window"])
        if key in seen:
            raise ValueError("invalid persisted Codex state")
        seen.add(key)
        percent = w["percent_used"]
        if percent is not None and (type(percent) is not int or not 0 <= percent <= 100):
            raise ValueError("invalid persisted Codex state")
        reset = w["resets_at"]
        if reset is not None and not _time(reset):
            raise ValueError("invalid persisted Codex state")
        duration = w["duration_mins"]
        if duration is not None and (type(duration) is not int or not 0 < duration <= 10_000_000):
            raise ValueError("invalid persisted Codex state")
        if (type(w["latched_exhausted"]) is not bool
                or percent == 100 and not w["latched_exhausted"]):
            raise ValueError("invalid persisted Codex state")
        latch_at = w["latched_at"]
        if (w["latched_exhausted"] != (latch_at is not None)
                or latch_at is not None and
                (not _time(latch_at) or latch_at > w["observed_at"])):
            raise ValueError("invalid persisted Codex state")
        positive_at = w["last_positive_full_at"]
        if (positive_at is not None and
                (not _time(positive_at) or positive_at > w["observed_at"])):
            raise ValueError("invalid persisted Codex state")


def _window_state(w, now):
    # Never use evidence from the future, even an exhaustion latch.
    if now < w["observed_at"]:
        return Quota.UNKNOWN
    # Exhaustion latches survive freshness expiry and reset hints.
    # The percent check also fails closed for an unvalidated in-memory record.
    if w["latched_exhausted"] or w["percent_used"] == 100:
        return Quota.EXHAUSTED
    if (now - w["observed_at"] >= w["stale_after"]
            or w["percent_used"] is None
            or w["resets_at"] is not None and w["resets_at"] <= now):
        return Quota.UNKNOWN
    return Quota.LOW if w["percent_used"] >= 90 else Quota.AVAILABLE


def _validate_input(snapshot, now):
    if type(snapshot) is not CodexSnapshot or not _time(now):
        raise ValueError("invalid Codex observation or clock")
    if (not _time(snapshot.observed_at) or snapshot.observed_at > now
            or not _age(snapshot.stale_after)
            or not _label(snapshot.source)
            or type(snapshot.sparse_update) is not bool
            or not snapshot.windows or len(snapshot.windows) > _MAX_WINDOWS):
        raise ValueError("invalid or unscoped Codex observation")
    if snapshot.ordinary_usage_allowed is not None and type(snapshot.ordinary_usage_allowed) is not bool:
        raise ValueError("invalid permission")
    if snapshot.sparse_update and (snapshot.account_id is not None or
                                    snapshot.ordinary_usage_allowed is not None):
        raise ValueError("sparse updates cannot assert identity or permission")
    seen = set()
    for w in snapshot.windows:
        if (not _label(w.bucket_id) or w.window not in ("primary", "secondary")
                or type(w.window) is not str or w.observed_at != snapshot.observed_at
                or w.stale_after != snapshot.stale_after or w.source != snapshot.source):
            raise ValueError("inconsistent or unscoped Codex window")
        key = (w.bucket_id, w.window)
        if key in seen:
            raise ValueError("duplicate Codex window")
        seen.add(key)
        if (w.percent_used is not None and
                (type(w.percent_used) is not float or not w.percent_used.is_integer()
                 or not 0 <= w.percent_used <= 100)):
            raise ValueError("invalid percentage")
        if w.resets_at is not None and not _time(w.resets_at):
            raise ValueError("invalid reset timestamp")
        if w.window_duration_mins is not None and (
                type(w.window_duration_mins) is not float
                or not w.window_duration_mins.is_integer()
                or not 0 < w.window_duration_mins <= 10_000_000):
            raise ValueError("invalid window duration")
        if w.duration_seconds != (
                None if w.window_duration_mins is None else w.window_duration_mins * 60):
            raise ValueError("inconsistent window duration")


def _window_record(w):
    return {
        "bucket_id": w.bucket_id, "window": w.window,
        "percent_used": None if w.percent_used is None else int(w.percent_used),
        "resets_at": w.resets_at,
        "duration_mins": None if w.window_duration_mins is None else int(w.window_duration_mins),
        "observed_at": w.observed_at, "stale_after": w.stale_after,
        "source": w.source, "latched_exhausted": False,
        "latched_at": None, "last_positive_full_at": None,
    }


class CodexLedger:
    """One atomic, versioned record per registered Codex account.

    The ledger is deliberately separate from Qman's live account selector.
    A status of `candidate_ready` is offline evidence only, not permission to
    dispatch, switch model, access credentials, or incur cost.
    """

    def __init__(self, store):
        self.store = store

    def _bound_account(self, account_id):
        if not _label(account_id):
            raise ValueError("invalid account scope")
        row = self.store.db.execute(
            "SELECT provider,data FROM account WHERE id=?", (account_id,)
        ).fetchone()
        if row is None or row["provider"] != "codex":
            raise ValueError("Codex account is not registered")
        try:
            data = json.loads(row["data"], parse_constant=_invalid_constant)
            if type(data) is not dict or data.get("id") != account_id or data.get("provider") != "codex":
                raise ValueError()
        except (TypeError, ValueError, KeyError):
            raise ValueError("invalid persisted account identity") from None

    def _load(self, account_id, digest):
        row = self.store.db.execute(
            "SELECT provider_account_digest,observed_at,state,checksum,schema_version "
            "FROM codex_account_state WHERE account_id=?", (account_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            if (row["provider_account_digest"] != digest
                    or type(row["schema_version"]) is not int
                    or row["schema_version"] not in (_LEGACY_VERSION, _STATE_VERSION)
                    or not _time(row["observed_at"])
                    or not isinstance(row["state"], str)
                    or not isinstance(row["checksum"], str)
                    or _digest(row["state"]) != row["checksum"]):
                raise ValueError()
            state = json.loads(row["state"], parse_constant=_invalid_constant)
            version = row["schema_version"]
            _validate_state(state, account_id, digest, version=version)
            if (row["observed_at"] != state["max_observed_at"]
                    or _json(state) != row["state"]):
                raise ValueError()
            if version == _LEGACY_VERSION:
                # Legacy v1 did not record the full-read permission TTL.
                # Sparse updates may have overwritten every window TTL, so
                # reconstructing it is unsafe. Keep permission expired until
                # a new account-bound full read arrives. Read-only loads do
                # not rewrite or silently grant authorization.
                state["schema"] = _STATE_VERSION
                state["permission_stale_after"] = None
            return state
        except (ValueError, TypeError, OverflowError):
            raise ValueError("invalid persisted Codex state") from None

    def ingest(self, account_id, provider_account_id, snapshot, *, now):
        """Atomically merge a trusted synthetic normalized snapshot.

        Returns applied, duplicate, ignored_out_of_order, ignored_conflict,
        or ignored_unbound. Invalid/mismatched scope raises ValueError.
        """
        if not _label(provider_account_id):
            raise ValueError("invalid provider account binding")
        _validate_input(snapshot, now)
        if snapshot.sparse_update is False and snapshot.account_id != provider_account_id:
            raise ValueError("full read does not match provider account binding")
        digest = _digest(provider_account_id)
        self._bound_account(account_id)

        # Canonical fingerprint is order-independent across window lists.
        new_windows = sorted((_window_record(w) for w in snapshot.windows),
                             key=lambda w: (w["bucket_id"], w["window"]))
        fingerprint = _digest(_json({
            "windows": new_windows, "observed_at": snapshot.observed_at,
            "sparse_update": snapshot.sparse_update,
            "permission": snapshot.ordinary_usage_allowed,
            "account_id": snapshot.account_id,
        }))
        # The live monitor owns an outer transaction covering binding and ledger.
        with (nullcontext() if self.store.db.in_transaction else self.store.transaction()):
            prior = self._load(account_id, digest)
            if prior is None:
                if snapshot.sparse_update:
                    return "ignored_unbound"
                prior = {
                    "schema": _STATE_VERSION, "account_id": account_id,
                    "provider_account_digest": digest, "max_observed_at": snapshot.observed_at,
                    "last_full_at": None, "permission": None, "permission_at": None,
                    "permission_stale_after": None,
                    "last_fingerprint": fingerprint, "windows": [],
                }
            else:
                if snapshot.observed_at < prior["max_observed_at"]:
                    return "ignored_out_of_order"
                if snapshot.observed_at == prior["max_observed_at"]:
                    return ("duplicate" if fingerprint == prior["last_fingerprint"]
                            else "ignored_conflict")

            existing = {(w["bucket_id"], w["window"]): w for w in prior["windows"]}
            full = snapshot.sparse_update is False
            if full:
                # Do not silently keep old positive capacity when a complete
                # read omits a previously known window. Retain any exhaustion
                # latch and the identity, but invalidate its availability.
                incoming = {(w["bucket_id"], w["window"]) for w in new_windows}
                for key, old in existing.items():
                    if key not in incoming:
                        old["percent_used"] = None
                        old["last_positive_full_at"] = None
            # A full read can refresh permission but only a fresh, positive,
            # account-bound full read may clear an exhaustion latch.
            if full:
                prior["last_full_at"] = snapshot.observed_at
                prior["permission_at"] = snapshot.observed_at
                prior["permission"] = snapshot.ordinary_usage_allowed
                prior["permission_stale_after"] = snapshot.stale_after
            for w in new_windows:
                key = (w["bucket_id"], w["window"])
                old = existing.get(key)
                if old is not None:
                    w["latched_exhausted"] = old["latched_exhausted"]
                    w["latched_at"] = old["latched_at"]
                    w["last_positive_full_at"] = old["last_positive_full_at"]
                if w["percent_used"] == 100:
                    w["latched_exhausted"] = True
                    w["latched_at"] = snapshot.observed_at
                elif (full and snapshot.ordinary_usage_allowed is True
                      and now >= snapshot.observed_at
                      and now - snapshot.observed_at < snapshot.stale_after
                      and w["percent_used"] is not None
                      and w["percent_used"] < 100
                      and (w["resets_at"] is None or w["resets_at"] > now)
                      and (w["latched_at"] is None
                           or snapshot.observed_at > w["latched_at"])):
                    w["latched_exhausted"] = False
                    w["latched_at"] = None
                    w["last_positive_full_at"] = snapshot.observed_at
                existing[key] = w
            prior["windows"] = [existing[k] for k in sorted(existing)]
            prior["max_observed_at"] = snapshot.observed_at
            prior["last_fingerprint"] = fingerprint
            _validate_state(prior, account_id, digest)
            state_text = _json(prior)
            self.store.db.execute(
                "INSERT INTO codex_account_state "
                "(account_id,provider_account_digest,observed_at,state,checksum,schema_version) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(account_id) DO UPDATE SET "
                "provider_account_digest=excluded.provider_account_digest,"
                "observed_at=excluded.observed_at,state=excluded.state,"
                "checksum=excluded.checksum,schema_version=excluded.schema_version",
                (account_id, digest, snapshot.observed_at, state_text,
                 _digest(state_text), _STATE_VERSION),
            )
        return "applied"

    def status(self, account_id, provider_account_id, *, now):
        """Read-only view. Never authorizes actual execution or model changes."""
        if not _time(now) or not _label(provider_account_id):
            raise ValueError("invalid clock or provider account binding")
        return self.status_by_digest(account_id, _digest(provider_account_id), now=now)

    def status_by_digest(self, account_id, provider_digest, *, now):
        """Monitor view using a verified persisted binding, without raw identity."""
        if (not _time(now) or type(provider_digest) is not str
                or not _DIGEST.fullmatch(provider_digest)):
            raise ValueError("invalid clock or provider account binding")
        self._bound_account(account_id)
        state = self._load(account_id, provider_digest)
        if state is None:
            return {"account_id": account_id, "state": "unknown",
                    "candidate_ready": False, "permission": None, "windows": []}
        windows = []
        for w in state["windows"]:
            quota = _window_state(w, now)
            windows.append({
                "bucket_id": w["bucket_id"], "window": w["window"],
                "quota": quota.value, "percent_used": w["percent_used"],
                "observed_at": w["observed_at"], "resets_at": w["resets_at"],
                "stale_after": w["stale_after"], "source": w["source"],
                "duration_mins": w["duration_mins"],
                "latched_exhausted": w["latched_exhausted"],
                "latched_at": w["latched_at"],
            })
        fresh_permission = (type(state["permission"]) is bool
                            and state["permission_at"] is not None
                            and state["permission_stale_after"] is not None
                            and now >= state["permission_at"]
                            and now - state["permission_at"] < state["permission_stale_after"])
        candidate_ready = bool(
            fresh_permission and state["permission"] is True and windows and
            all(w["quota"] in (Quota.AVAILABLE.value, Quota.LOW.value)
                and state["last_full_at"] is not None
                and next(item for item in state["windows"]
                         if item["bucket_id"] == w["bucket_id"]
                         and item["window"] == w["window"])["last_positive_full_at"]
                    == state["last_full_at"]
                for w in windows)
        )
        return {
            "account_id": account_id, "state": (
                "exhausted" if any(w["quota"] == Quota.EXHAUSTED.value for w in windows)
                else "candidate_ready" if candidate_ready else "unknown"
            ), "candidate_ready": candidate_ready,
            "permission": state["permission"] if fresh_permission else None,
            "last_full_at": state["last_full_at"],
            "last_observed_at": state["max_observed_at"], "windows": windows,
        }
