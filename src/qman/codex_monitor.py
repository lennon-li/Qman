"""Verified profile bindings and monitor-only ingestion; never change routing."""
from hashlib import sha256
import json
from math import isfinite
import re
import time

from .codex_collector import CollectionError, VerifiedRead, collect_profile
from .profiles import profile_ids, valid_id
from .codex_reconcile import CodexLedger
from .models import Account

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_REASONS = frozenset({
    "ok", "provider_error", "transport_failed", "transport_closed", "timeout",
    "response_too_large", "malformed_response", "unexpected_server_request",
    "identity_changed", "unsupported_binary", "profile_unavailable",
    "profile_mismatch", "authentication_required", "unsupported_auth",
    "identity_unavailable", "quota_unavailable", "account_mismatch",
    "binding_required", "account_not_codex", "duplicate_identity", "stale_read",
    "managed_refresh_consent_required", "invalid_bounds", "unknown_profile",
})
_CATEGORIES = frozenset({"unknown", "auth", "permission", "rate_limit", "usage_exhausted",
                         "context_overflow", "outage", "transport", "malformed"})


def _digest(value):
    return sha256(value.encode()).hexdigest()


def _checksum(fields):
    return _digest(json.dumps(fields, sort_keys=True, separators=(",", ":"), allow_nan=False))


def _binding(store, profile):
    row = store.db.execute("SELECT * FROM codex_profile_binding WHERE profile=?", (profile,)).fetchone()
    if row is None:
        return None
    record = dict(row)
    checksum = record.pop("checksum")
    if (not valid_id(record["profile"]) or record["account_id"] != profile
            or type(record["provider_digest"]) is not str or not _DIGEST.fullmatch(record["provider_digest"])
            or type(record["user_digest"]) is not str or not _DIGEST.fullmatch(record["user_digest"])
            or type(record["verified_at"]) not in (int, float)
            or not isfinite(record["verified_at"]) or not 0 <= record["verified_at"] < 32_503_680_000
            or _checksum(record) != checksum):
        raise ValueError("invalid Codex profile binding")
    _account(store, profile)
    return record


def _account(store, profile):
    row = store.db.execute("SELECT provider,data FROM account WHERE id=?", (profile,)).fetchone()
    if row is None:
        return False
    try:
        account = json.loads(row["data"])
        if (row["provider"] != "codex" or account["id"] != profile
                or account["provider"] != "codex"):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise CollectionError("account_not_codex", "auth") from None
    return True


def _attempt(store, profile, at, outcome, category):
    if outcome not in _REASONS or category not in _CATEGORIES:
        raise ValueError("invalid collection outcome")
    store.db.execute(
        "INSERT INTO codex_collection_attempt VALUES (?,?,?,?) "
        "ON CONFLICT(account_id) DO UPDATE SET attempted_at=excluded.attempted_at,"
        "outcome=excluded.outcome,category=excluded.category",
        (profile, at, outcome, category))


def apply_read(store, observation, *, bind=False, now):
    """Atomically bind and ingest only a native full read for its named profile."""
    if (type(observation) is not VerifiedRead or observation.profile not in profile_ids("codex")
            or not _DIGEST.fullmatch(observation.user_digest)
            or observation.snapshot.source != "codex_app_server_0.163.0"
            or observation.snapshot.sparse_update is not False
            or observation.snapshot.account_id != observation.provider_account_id):
        raise ValueError("unverified Codex observation")
    snapshot = observation.snapshot
    if not 0 <= now - snapshot.observed_at < snapshot.stale_after:
        raise CollectionError("stale_read")
    profile = observation.profile
    provider_digest = _digest(observation.provider_account_id)
    with store.transaction():
        prior = _binding(store, profile)
        if prior is None and not bind:
            raise CollectionError("binding_required", "auth")
        if prior is not None and (prior["provider_digest"] != provider_digest
                                  or prior["user_digest"] != observation.user_digest):
            raise CollectionError("account_mismatch", "auth")
        duplicate = store.db.execute(
            "SELECT account_id FROM codex_profile_binding "
            "WHERE provider_digest=? AND user_digest=? AND profile<>?",
            (provider_digest, observation.user_digest, profile)).fetchone()
        if duplicate is not None:
            raise CollectionError("duplicate_identity", "auth")
        if not _account(store, profile):
            if not bind:
                raise CollectionError("binding_required", "auth")
            if store.db.execute("SELECT 1 FROM provider WHERE id='codex'").fetchone() is None:
                store.add_provider("codex", "codex-app-server", ("quota_read",))
            # Explicit initial binding creates monitor-only inventory. Do not
            # grant any routing authority, enabled state, models, or locations.
            store.put_account(Account(profile, "codex", profile, (), (), ("codex",),
                                      enabled=False, authorized=False))
        record = {"account_id": profile, "profile": profile,
                  "provider_digest": provider_digest, "user_digest": observation.user_digest,
                  "verified_at": float(snapshot.observed_at)}
        store.db.execute(
            "INSERT INTO codex_profile_binding VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET verified_at=excluded.verified_at,checksum=excluded.checksum",
            (profile, profile, provider_digest, observation.user_digest,
             record["verified_at"], _checksum(record)))
        result = store.codex_ingest(profile, observation.provider_account_id, snapshot, now=now)
        if result not in ("applied", "duplicate"):
            raise CollectionError("stale_read")
        _attempt(store, profile, now, "ok", "unknown")
    return result


def collect(store, profiles, *, allow_managed_refresh=False, bind=False, timeout=20,
            stale_after=300):
    if allow_managed_refresh is not True:
        raise CollectionError("managed_refresh_consent_required", "permission")
    results = []
    for profile in profiles:
        try:
            if profile not in profile_ids("codex"):
                raise CollectionError("unknown_profile")
            if _binding(store, profile) is None and not bind:
                raise CollectionError("binding_required", "auth")
            _account(store, profile)  # reject known wrong local provider before networking
            read = collect_profile(profile, allow_managed_refresh=True,
                                   timeout=timeout, stale_after=stale_after)
            action = apply_read(store, read, bind=bind, now=time.time())
            results.append({"profile": profile, "outcome": "ok", "ingestion": action})
        except CollectionError as error:
            reason = error.reason if error.reason in _REASONS else "provider_error"
            category = error.category if error.category in _CATEGORIES else "unknown"
            try:
                can_record = profile in profile_ids("codex") and _account(store, profile)
            except CollectionError:
                can_record = False
            if can_record:
                with store.transaction():
                    _attempt(store, profile, time.time(), reason, category)
            results.append({"profile": profile, "outcome": "failed", "reason": reason,
                            "category": category})
    return {"mode": "on_demand", "live_integrations": True,
            "all_succeeded": all(r["outcome"] == "ok" for r in results), "results": results}


def cached_profile_ids(store):
    """Include existing ledger IDs even when their live config is absent."""
    accounts = store.db.execute("SELECT id FROM account WHERE provider='codex' ORDER BY id")
    names = (*profile_ids("codex"), *(row["id"] for row in accounts if valid_id(row["id"])))
    return tuple(dict.fromkeys(names)) or ("codex",)


def status(store, profiles, *, now):
    records = []
    for profile in profiles:
        binding = _binding(store, profile)
        if binding is None:
            records.append({"profile": profile, "identity_verified": False,
                            "current_quota_verified": False, "state": "unbound", "windows": []})
            continue
        quota = CodexLedger(store).status_by_digest(profile, binding["provider_digest"], now=now)
        row = store.db.execute("SELECT * FROM codex_collection_attempt WHERE account_id=?", (profile,)).fetchone()
        attempt = None
        if row is not None:
            if row["outcome"] not in _REASONS or row["category"] not in _CATEGORIES:
                raise ValueError("invalid collection outcome")
            attempt = {"at": row["attempted_at"], "outcome": row["outcome"], "category": row["category"]}
        fresh = bool(quota["windows"] and all(
            0 <= now - w["observed_at"] < w["stale_after"] for w in quota["windows"]))
        current = bool(fresh and attempt and attempt["outcome"] == "ok"
                       and binding["verified_at"] == quota.get("last_full_at")
                       and binding["verified_at"] <= attempt["at"] <= now)
        if not current:
            quota["candidate_ready"] = False
            quota["permission"] = None
            for window in quota["windows"]:
                if window["quota"] != "exhausted":
                    window["quota"] = "unknown"
            quota["state"] = "exhausted" if any(w["quota"] == "exhausted" for w in quota["windows"]) else "unknown"
        records.append({"profile": profile, "identity_verified": True,
                        "current_quota_verified": current, "fresh": fresh,
                        "last_attempt": attempt, "routing_changes": False, **quota})
    return {"mode": "cached", "live_integrations": True, "accounts": records}
