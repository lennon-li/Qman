"""Live-first resource facts. No routing or credential access.

Contract (see docs/AGENT_CONSULTATION_MANUAL.md):
* Codex, Copilot, Claude, and Antigravity have native collectors. Codex runs
  only with explicit managed-refresh consent.
* Claude and Antigravity can fall back to a captured statusline from a local
  database the caller selected (``db_path``). Statusline data is always
  ``live: false`` and is never described as current account capacity.
* ``database_used`` is true only when a resource was actually populated from
  that database.
* One overall deadline bounds acquisition; each collector gets a fair slice.
"""
from math import isfinite
from pathlib import Path
import json
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from .codex_collector import CollectionError, collect_profile, CLEANUP_GRACE_SECONDS
from .profiles import PROVIDERS, configuration
from .codex_monitor import status as monitor_status
from . import user_reports
from .copilot_collector import native_quota
from .claude_collector import collect as collect_claude, ClaudeCollectionError
from .agy_collector import collect as collect_agy, SOURCE as AGY_SOURCE
from .external_usage import parse_copilot_sdk_quota
from .account_plans import (annotate_account_plan, account_plan_text, observed_window_text,
                            allowance_text)
from .consult import _tokens, _catalog_quote
from .contract import (SCHEMA_VERSION, SCHEMA_REVISION, UNITS, resource_freshness)
from .failures import classify, safe_reason, ledger_reason
from .model_cards import (load_model_cards, card_reference, validate_selector,
                          resolve_model_vendor)

DEFAULT_DEADLINE = 60.0
DEFAULT_PROVIDER_TIMEOUT = 20.0
MAX_DEADLINE = 300.0
MAX_PROVIDER_TIMEOUT = 30.0
MIN_SLICE = 0.5  # smallest accepted time bound; also the smallest collector slice
OVERRUN_GRACE = 0.25  # collector cleanup/bookkeeping tolerated before 'exceeded'
LEDGER_BUSY_TIMEOUT = 2.0
HISTORY_SOURCE = "local_codex_ledger_latch"


class TimeBoundError(ValueError):
    """Invalid --deadline/--provider-timeout with a fixed, allowlisted reason."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _bound(value, maximum):
    if (type(value) not in (int, float) or isinstance(value, bool) or not isfinite(value)):
        raise TimeBoundError("time_bound_invalid")
    # Below the smallest collector slice nothing could ever be attempted, so
    # reject it explicitly instead of silently producing an all-skipped result.
    if value < MIN_SLICE:
        raise TimeBoundError("time_bound_below_minimum")
    if value > maximum:
        raise TimeBoundError("time_bound_above_maximum")
    return float(value)


class _Ledger:
    """Lazy read-only access to the caller-selected local database."""

    def __init__(self, path, origin):
        self.path, self.origin = path, origin
        self.store, self.state, self.failure = None, ("not_selected" if path is None
                                                      else "not_consulted"), None

    def _open(self, busy):
        if self.path is None:
            return None
        from .store import Store
        if self.store is None and self.failure is None:
            try:
                if not Path(self.path).is_file():
                    raise FileNotFoundError()
                self.store = Store(self.path, readonly=True, busy_timeout=busy)
                self.state = "read"
            except (OSError, sqlite3.Error, ValueError) as exc:
                self.failure = ledger_reason(exc)
                self.state = self.failure.removeprefix("local_ledger_")
        return self.store

    def reports(self, provider, profile, now, busy):
        from .external_usage import load_external_reports
        if self._open(busy) is None:
            return []
        try:
            return load_external_reports(self.store, provider, profile, now)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.failure = ledger_reason(exc)
            self.state = self.failure.removeprefix("local_ledger_")
            return []

    def user_report(self, provider, profile, busy):
        if self.path is None:
            return "not_consulted", None, "local_ledger_not_selected"
        if self._open(busy) is None:
            return "unavailable", None, self.failure
        return user_reports.read(self.store, provider, profile)

    def codex_history(self, profile, now, busy):
        """Persisted bound-account status for ``profile``; never a live read."""
        if self.path is None:
            return "not_consulted", None, "local_ledger_not_selected"
        if self._open(busy) is None:
            return "unavailable", None, self.failure
        try:
            accounts = monitor_status(self.store, (profile,), now=now)["accounts"]
        except CollectionError:
            return "unavailable", None, "local_ledger_invalid"
        except (OSError, sqlite3.Error, ValueError) as exc:
            return "unavailable", None, ledger_reason(exc)
        return "read", accounts[0], None

    def close(self):
        if self.store is not None:
            self.store.close()
            self.store = None


def _failure(row, reason):
    reason = safe_reason(reason)
    row["reason"] = reason
    row["failure"] = classify(reason)


def consult_live(provider="all", profile="all", *, allow_managed_refresh=False,
                 db_path=None, db_origin=None,
                 deadline_seconds=DEFAULT_DEADLINE,
                 provider_timeout_seconds=DEFAULT_PROVIDER_TIMEOUT,
                 model=None, model_provider=None, cost_catalog=None,
                 input_tokens=None, output_tokens=None):
    if provider not in ("all", *PROVIDERS):
        raise ValueError("unsupported provider")
    config = configuration()
    if profile == "all":
        selected = config.select(provider)
    else:
        target = config.get(profile, provider)
        if target is None:
            raise ValueError("profile is not configured for this provider")
        selected = (target,)
    # Validate every option and catalog before any provider IO. Reading cards
    # never refreshes sources or sends an inference/model-list request.
    if type(allow_managed_refresh) is not bool:
        raise ValueError("managed refresh consent must be a boolean")
    if db_path is not None and not isinstance(db_path, (str, Path)):
        raise ValueError("invalid database path")
    deadline_seconds = _bound(deadline_seconds, MAX_DEADLINE)
    provider_timeout_seconds = _bound(provider_timeout_seconds, MAX_PROVIDER_TIMEOUT)
    validate_selector(model)
    validate_selector(model_provider)
    _tokens(input_tokens)
    _tokens(output_tokens)
    if (input_tokens is None) != (output_tokens is None):
        raise ValueError("token estimates must be paired")
    try:
        payload = load_model_cards(cost_catalog)
    except ValueError:
        if cost_catalog is not None:
            raise
        payload = None
    cards = card_reference(cost_catalog, model=model, vendor=model_provider, payload=payload)
    started = time.monotonic()
    hard_stop = started + deadline_seconds
    result = []
    codex_names = [p.id for p in selected if p.provider == "codex"]
    copilot_names = [p.id for p in selected if p.provider == "copilot"]
    external_names = [(p.provider, p.id) for p in selected if p.provider in ("agy", "claude")]
    pending = len(copilot_names) + len(external_names)
    if allow_managed_refresh:
        pending += len(codex_names)
    if not selected:
        for name in PROVIDERS if provider == "all" else (provider,):
            row = {"provider": name, "profile": name, "status": "unavailable",
                   "live": False, "windows": [], "source_kind": "none",
                   "evidence_source": "none"}
            _failure(row, "profile_not_configured")
            result.append(row)

    def next_slice():
        nonlocal pending
        remaining = hard_stop - time.monotonic()
        share = remaining / pending
        pending -= 1
        return None if remaining < MIN_SLICE else min(provider_timeout_seconds, share)

    for name in codex_names:
        row = {"provider": "codex", "profile": name, "status": "unavailable",
               "live": False, "windows": [], "source_kind": "none",
               "evidence_source": "none"}
        if not allow_managed_refresh:
            _failure(row, "managed_refresh_consent_required")
        elif (budget := next_slice()) is None:
            _failure(row, "deadline_exhausted")
            row["attempted"] = False
        else:
            row["attempted"] = True
            try:
                read = collect_profile(name, allow_managed_refresh=True, timeout=budget)
                now = time.time()
                row.update(status="ok", live=True, source=read.snapshot.source,
                           source_kind="live_provider", evidence_source="provider_live",
                           observed_at=read.snapshot.observed_at,
                           identity_checked_in_session=True,
                           # Persistent account binding still requires separate verification.
                           persistent_account_binding_verified=False,
                           windows=[{"bucket_id": w.bucket_id, "window": w.window,
                                     "duration_minutes": w.window_duration_mins,
                                     "used_percent": w.percent_used,
                                     "remaining_percent": w.percent_remaining,
                                     "reset_at_utc_epoch": w.resets_at,
                                     "seconds_until_reset_hint": (
                                         max(0, w.resets_at-now) if w.resets_at is not None
                                         and w.resets_at > now else None),
                                     "observed_at_utc_epoch": w.observed_at,
                                     "fresh_until_utc_epoch": w.observed_at + w.stale_after,
                                     "observation_fresh": bool(
                                         0 <= now - w.observed_at < w.stale_after),
                                     "quota_status": w.quota_state(now).value,
                                     "source": w.source} for w in read.snapshot.windows])
            except CollectionError as exc:
                _failure(row, exc.reason)
            except (OSError, ValueError, subprocess.SubprocessError):
                _failure(row, "native_collector_unavailable")
        result.append(row)
    for name in copilot_names:
        row = {"provider": "copilot", "profile": name, "status": "unavailable",
               "live": False, "windows": [], "source_kind": "none",
               "evidence_source": "none"}
        if (budget := next_slice()) is None:
            _failure(row, "deadline_exhausted")
            row["attempted"] = False
        else:
            row["attempted"] = True
            try:
                raw = native_quota(timeout=budget, profile=name)
                try:
                    windows = parse_copilot_sdk_quota(raw)
                    observed_at = json.loads(raw).get("observedAt")
                except ValueError:
                    raise ValueError("native_copilot_schema_failed") from None
                now = time.time()
                if type(observed_at) not in (int, float) or not 0 <= now-observed_at < 300:
                    raise ValueError("native_copilot_invalid_timestamp")
                row.update(status="ok", live=True, observed_at=observed_at,
                           source="copilot_sdk_account_quota",
                           source_kind="live_provider", evidence_source="provider_live",
                           evidence_status="native_client_report_unverified",
                           windows=[{"bucket_id": w["bucket_id"],
                                     "source": "copilot_sdk_account_quota",
                                     "used_percent": w["used_percent"],
                                     "remaining_percent": w["remaining_percent"],
                                     "unlimited": w.get("unlimited", False),
                                     "used_units": w.get("used_units"),
                                     "limit_units": w.get("limit_units"),
                                     "reset_at_utc_epoch": w["resets_at"],
                                     "observed_at_utc_epoch": observed_at,
                                     "fresh_until_utc_epoch": observed_at + 300,
                                     "observation_fresh": True,
                                     "seconds_until_reset_hint": (
                                         max(0, w["resets_at"]-now) if w["resets_at"] is not None
                                         and w["resets_at"] > now else None)} for w in windows])
            except ValueError as exc:
                _failure(row, str(exc))
            except (OSError, subprocess.SubprocessError):
                _failure(row, "native_copilot_startup_failed")
        result.append(row)
    ledger = _Ledger(None if db_path is None else str(db_path), db_origin)
    ledger_used = set()
    try:
        for p, name in external_names:
            entry = {"provider": p, "profile": name,
                     "status": "unavailable",
                     "live": False, "windows": [], "source_kind": "none",
                     "evidence_source": "none"}
            budget = next_slice()
            entry["attempted"] = budget is not None
            if budget is None:
                _failure(entry, "deadline_exhausted")
            else:
                source, evidence, evidence_status, collector = (
                    ("claude_oauth_usage", "client_credential_usage",
                     "undocumented_oauth_endpoint_unverified_account_binding", collect_claude)
                    if p == "claude" else
                    (AGY_SOURCE, "provider_live", "native_client_report_unverified", collect_agy))
                try:
                    read = collector(timeout=budget, profile=name)
                    now = time.time()
                    entry.update(status="ok", live=True, source=source,
                                 source_kind="live_provider",
                                 evidence_source=evidence, evidence_status=evidence_status,
                                 observed_at=read.observed_at,
                                 identity_checked_in_session=False,
                                 persistent_account_binding_verified=False,
                                 windows=[{"bucket_id": w["bucket_id"],
                                           "window": w["window"],
                                           "duration_minutes": w.get("duration_minutes"),
                                           "source": source,
                                           "used_percent": w["used_percent"],
                                           "remaining_percent": w["remaining_percent"],
                                           "reset_at_utc_epoch": w["resets_at"],
                                           "observed_at_utc_epoch": read.observed_at,
                                           "fresh_until_utc_epoch": read.observed_at + 300,
                                           "observation_fresh": True,
                                           "evidence_status": (
                                               "client_credential_unverified_account_binding"
                                               if p == "claude" else evidence_status),
                                           "seconds_until_reset_hint": (
                                               w["resets_at"] - now if w["resets_at"] is not None
                                               and w["resets_at"] > now else None)}
                                          for w in read.windows])
                except ClaudeCollectionError as exc:
                    _failure(entry, exc.reason)
                except ValueError as exc:
                    _failure(entry, str(exc))
            now = time.time()
            busy = max(0.05, min(LEDGER_BUSY_TIMEOUT, hard_stop - time.monotonic()))
            reports = ([] if entry["live"] else ledger.reports(p, name, now, busy))
            if reports:
                ledger_used.add("statusline")
                snap, fresh = reports[0]
                entry.update(
                    status="statusline_captured" if fresh else "statusline_stale",
                    source_kind="local_statusline_ledger",
                    evidence_source="local_statusline_ledger",
                    observed_at=snap.get("observed_at"),
                    source=snap.get("source", "statusline"),
                    windows=[{"bucket_id": w["bucket_id"],
                              "source": snap.get("source", "statusline"),
                              "used_percent": w.get("used_percent"),
                              "remaining_percent": w.get("remaining_percent"),
                              "reset_at_utc_epoch": w.get("resets_at"),
                              "observed_at_utc_epoch": snap.get("observed_at"),
                              "fresh_until_utc_epoch": snap.get("observed_at", 0)
                                                       + snap.get("stale_after", 0),
                              "observation_fresh": bool(fresh),
                              "seconds_until_reset_hint": (
                                  w["resets_at"] - now if w.get("resets_at") is not None
                                  and w["resets_at"] > now else None)}
                             for w in snap.get("windows", [])])
                if not fresh:
                    _failure(entry, "statusline_stale")
            elif ledger.failure is not None:
                _failure(entry, ledger.failure)
            entry["ledger_state"] = ledger.state
            result.append(entry)
        now = time.time()
        resources = []
        ref_vendor = resolve_model_vendor(model, model_provider)
        for agent in result:
            # Native windows describe account meters, not the requested model's
            # price, quota multiplier, or entitlement.
            agent.update(quota_scope=("provider_bucket_scope_unverified" if agent["provider"] == "agy"
                                      else "shared_account"), model_entitlement="unknown")
            agent["cost"] = {
                "subscription_incremental_cost_usd": None,
                "subscription_quota_units_per_call": None,
                "api_reference": _catalog_quote(cost_catalog, model, input_tokens, output_tokens,
                                                 provider=ref_vendor, payload=payload),
                "billing_notice": "Dated API/plan reference; subscription/credit charge and entitlement unknown",
            }
            busy = max(0.05, min(LEDGER_BUSY_TIMEOUT, hard_stop - time.monotonic()))
            if agent["provider"] == "codex" and _attach_history(agent, ledger, now, busy):
                ledger_used.add("cached_exhausted_history")
            resource = _resource(agent, now)
            agent.pop("history_windows", None)
            state, record, why = ledger.user_report(agent["provider"], agent["profile"], busy)
            resource["user_reported"] = user_reports.view(
                state, record, now, windows=resource["windows"], reason=why)
            agent["user_reported"] = json.loads(json.dumps(resource["user_reported"]))
            if record is not None:
                ledger_used.add("user_reported_status")
            resources.append(resource)
    finally:
        ledger.close()
    for agent in result:
        annotate_account_plan(agent, now=now)
    for resource in resources:
        annotate_account_plan(resource, now=now)
    attempted = sum(1 for a in result if a.get("attempted"))
    ok = sum(1 for a in result if a["status"] == "ok")
    elapsed = time.monotonic() - started
    # The flag uses the real wall time of the whole call, including cleanup and
    # local reads, not just the time collectors reported.
    overrun = max(0.0, elapsed - deadline_seconds)
    used = bool(ledger_used)
    return {"mode": "live_first", "consultation_mode": "live",
            "schema_version": SCHEMA_VERSION, "schema_revision": SCHEMA_REVISION,
            "database_used": used,
            "database": {"selected": db_path is not None, "origin": db_origin,
                         "state": ledger.state, "used_for_resources": used},
            "database_consultation": {
                "used_for": sorted(ledger_used),
                "consulted_for": ["statusline_fallback", "cached_exhausted_history",
                                  "user_reported_status"] if db_path is not None else []},
            "requested_model": model, "requested_model_provider": model_provider,
            "model_cards_and_api_cost_reference": cards,
            "execution_authorized": False, "dispatch_enabled": False,
            "units": UNITS,
            "deadline": {"requested_seconds": deadline_seconds,
                         "provider_timeout_seconds": provider_timeout_seconds,
                         "elapsed_seconds": round(elapsed, 3),
                         "overrun_seconds": round(overrun, 3),
                         "exceeded": overrun > OVERRUN_GRACE,
                         "cleanup_grace_seconds": CLEANUP_GRACE_SECONDS,
                         "strict_upper_bound_guaranteed": False},
            "acquisition": {"collectors_selected": len(result), "attempted": attempted,
                            "succeeded": ok, "failed": attempted - ok,
                            "not_attempted": len(result) - attempted,
                            "partial": ok < len(result),
                            "managed_refresh_consented": allow_managed_refresh},
            "as_of_utc_epoch": now, "collected_at_utc_epoch": now,
            # Legacy live shape; `resources` is the unified contract.
            "agents": result, "resources": resources}


def _history_window(w):
    return {"bucket_id": w["bucket_id"], "window": w["window"],
            "used_percent_observed": w["percent_used"],
            "observed_at_utc_epoch": w["observed_at"],
            "latched_at_utc_epoch": w.get("latched_at"),
            "resets_at_utc_epoch": w["resets_at"],
            "fresh_until_utc_epoch": w["observed_at"] + w["stale_after"],
            "historical_quota_status": w["quota"],
            "latched_exhausted": w["latched_exhausted"], "source": w["source"]}


def _attach_history(agent, ledger, now, busy):
    """Attach a prior cached bound-account exhausted latch as *historical* evidence.

    Never a live measurement: ``current`` is always false, a live Codex result
    is never overridden, and both are preserved when they disagree. Returns
    true only when historical exhausted evidence was actually used.
    """
    state, entry, reason = ledger.codex_history(agent["profile"], now, busy)
    block = {"consulted": state != "not_consulted", "state": state, "source": HISTORY_SOURCE,
             "database_origin": ledger.origin, "current": False, "historical": True,
             "persisted_identity_binding_checked": False, "live_identity_verified": False,
             "windows": [], "comparison": None, "native_fields_modified": False}
    agent["cached_exhausted_history"] = block
    if state != "read":
        if reason:
            block["reason"] = reason
        return False
    if not entry["identity_verified"]:
        block["state"] = "unbound"
        return False
    block["persisted_identity_binding_checked"] = True
    exhausted = [w for w in entry["windows"] if w["quota"] == "exhausted"]
    if not exhausted:
        block["state"] = "none_recorded"
        return False
    cached_at = max(w["observed_at"] for w in exhausted)
    block.update(
        state="exhausted_historical",
        windows=[_history_window(w) for w in entry["windows"]],
        latest_exhausted_observed_at_utc_epoch=cached_at,
        age_seconds=max(0.0, now - cached_at),
        fresh_at_consultation=all(0 <= now - w["observed_at"] < w["stale_after"]
                                  for w in exhausted),
        reset_hint_elapsed=any(w["resets_at"] is not None and w["resets_at"] <= now
                               for w in exhausted),
        note="Cached exhaustion persists until a newer account-bound full read clears it; "
             "it is history, not current capacity, and a reset hint is not proof of replenishment.")
    if agent["status"] == "ok":
        native_exhausted = any(w.get("quota_status") == "exhausted" for w in agent["windows"])
        if agent["observed_at"] <= cached_at:
            kind = "native_read_not_newer_than_cache"
        else:
            kind = ("confirmed_by_newer_native_read" if native_exhausted
                    else "conflict_newer_native_read_not_exhausted")
        block["comparison"] = {
            "classification": kind, "native_observed_at_utc_epoch": agent["observed_at"],
            "native_read_governs_current_quota": agent["observed_at"] > cached_at,
            "cache_overrides_native": False}
        return True
    block["comparison"] = {"classification": "live_read_unavailable_history_only",
                           "native_observed_at_utc_epoch": None,
                           "native_read_governs_current_quota": False,
                           "cache_overrides_native": False}
    agent.update(source_kind="cached_ledger", evidence_source="local_codex_ledger_latch",
                 history_windows=[{
                     "bucket_id": w["bucket_id"], "window": w["window"],
                     "used_percent": w["percent_used"],
                     "remaining_percent": (100 - w["percent_used"]
                                           if type(w["percent_used"]) is int else None),
                     "reset_at_utc_epoch": w["resets_at"],
                     "observed_at_utc_epoch": w["observed_at"],
                     "fresh_until_utc_epoch": w["observed_at"] + w["stale_after"],
                     "observation_fresh": 0 <= now - w["observed_at"] < w["stale_after"],
                     "quota_status": "exhausted", "source": w["source"],
                     "evidence_status": "cached_codex_ledger_historical", "historical": True,
                     "seconds_until_reset_hint": None} for w in exhausted])
    return True


def _state(agent, windows):
    status = agent["status"]
    if agent.get("history_windows"):
        return "exhausted_observed", "historical_exhausted_latch_live_read_unavailable"
    if status == "ok" and agent["provider"] == "codex":
        if any(w["quota_status"] == "exhausted" for w in windows):
            return "exhausted_observed", "fresh_recovery_required"
        if windows and all(w["remaining_percent_current"] is not None for w in windows):
            return "headroom_reported", "quota_only_not_execution_authorization"
        return "unknown", "quota_stale_or_reset_elapsed"
    if status == "ok":
        return "client_reported_unverified", "native_client_report_not_provider_verified"
    if status == "statusline_captured":
        return "client_reported_unverified", "local_native_client_statusline_not_account_bound"
    return "unknown", agent.get("reason", "unknown")


def _resource(agent, now):
    """Unified-contract view of one legacy live row (before plan annotation)."""
    codex_ok = agent["provider"] == "codex" and agent["status"] == "ok"
    windows = []
    for w in [*agent["windows"], *agent.get("history_windows", ())]:
        reset = w.get("reset_at_utc_epoch")
        fresh = bool(w.get("observation_fresh"))
        remaining = w.get("remaining_percent")
        current = (remaining if codex_ok and fresh and remaining is not None
                   and (reset is None or reset > now) and w.get("quota_status")
                   in ("available", "low", "exhausted") else None)
        window = {
            "bucket_id": w.get("bucket_id"), "window": w.get("window") or w.get("bucket_id"),
            "duration_minutes": w.get("duration_minutes"),
            "used_percent_observed": w.get("used_percent"),
            "remaining_percent_at_observation": remaining,
            "remaining_percent_current": current,
            "quota_status": w.get("quota_status", "unknown"),
            "source": w.get("source"),
            "evidence_status": (w.get("evidence_status") or
                                ("native_codex_session_checked" if codex_ok else
                                 "native_client_report_unverified")),
            "resets_at_utc_epoch": reset,
            "observed_at_utc_epoch": w.get("observed_at_utc_epoch"),
            "fresh_until_utc_epoch": w.get("fresh_until_utc_epoch"),
            "observation_fresh": fresh,
            "seconds_until_reset_hint": w.get("seconds_until_reset_hint"),
        }
        if agent["provider"] == "copilot":
            window.update(limit_units_reported=w.get("limit_units"),
                          used_units_reported=w.get("used_units"),
                          unlimited_entitlement_reported=w.get("unlimited"))
        if w.get("historical"):
            window["historical"] = True
        windows.append(window)
    state, reason = _state(agent, windows)
    session_checked = (agent["provider"] in ("codex", "copilot")
                       and agent["status"] == "ok")
    resource = {
        "provider": agent["provider"], "profile": agent["profile"],
        "display_name": agent["profile"].capitalize(),
        "status": agent["status"], "live": agent["live"],
        "quota_state": state, "quota_reason": reason,
        "source_kind": agent["source_kind"],
        "identity_bound": False,
        "identity_assurance": ("session_checked" if session_checked else
                               "unverified" if agent["status"].startswith("statusline") else "none"),
        "quota_read_current": agent["status"] == "ok",
        "ordinary_usage_allowed": None,
        "windows": windows,
        "collection": {"method": agent.get("source") or "none",
                       "live_collector": True,
                       "live_read_attempted": bool(agent.get("attempted")),
                       "database_used": (agent["evidence_source"] == "local_statusline_ledger"
                                         or bool(agent.get("history_windows")))},
        "concurrency": {"qman_active_leases": None, "qman_configured_limit": None,
                        "provider_active_sessions": None},
        "model_entitlement": "unknown",
        "evidence": {"origin": agent["evidence_source"],
                     "native_provider_read_verified": False,
                     "source_claim_verified_account_identity": False,
                     "last_native_snapshot": agent.get("observed_at")},
        "cost": agent["cost"],
        "quota_scope": agent["quota_scope"],
    }
    if "failure" in agent:
        resource["failure"] = dict(agent["failure"])
    if "cached_exhausted_history" in agent:
        resource["cached_exhausted_history"] = json.loads(
            json.dumps(agent["cached_exhausted_history"]))
    if "ledger_state" in agent:
        resource["collection"]["ledger_state"] = agent["ledger_state"]
    resource["freshness"] = resource_freshness(windows, now)
    return resource


def _utc(value):
    if value is None:
        return "-"
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%m-%d %H:%MZ")


def live_consultation_table(result):
    as_of = _utc(result.get("collected_at_utc_epoch"))
    database = ("provider reads + local statusline database" if result.get("database_used")
                else "provider reads only; no database used")
    lines = [
        f"Qman Live Consultation ({database})",
        f"Collected at {as_of} UTC | mode: live_first | dispatch: disabled",
        *(["Partial result: " + str(result["acquisition"]["not_attempted"]) + " collector(s) not attempted, "
           + str(result["acquisition"]["failed"]) + " failed; deadline "
           + f"{result['deadline']['requested_seconds']:g}s, elapsed "
           + f"{result['deadline']['elapsed_seconds']:g}s"]
          if result.get("acquisition", {}).get("partial") else []),
        "",
        f"{'Provider':<10} {'Profile':<10} {'Status':<20} {'Window':<25} {'Used':>7} {'Remaining':>10} {'Reset UTC':<14} Source / Reason",
        "-" * 125,
    ]
    for agent in result.get("agents", []):
        plan_text = account_plan_text(agent)
        if plan_text:
            lines.append(f"    {agent['provider']}/{agent['profile']} — {plan_text}")
        allowance = allowance_text(agent)
        if allowance:
            lines.append("    " + allowance)
        windows = agent.get("windows") or [None]
        for i, w in enumerate(windows):
            p_col = agent.get("provider", "") if i == 0 else ""
            prof_col = agent.get("profile", "") if i == 0 else ""
            stat_col = agent.get("status", "") if i == 0 else ""
            if w is None:
                win_col, used_col, rem_col, reset_col, note_col = "-", "?", "?", "-", agent.get("reason", "-")
            else:
                win_col = str(w.get("bucket_id") if agent["provider"] == "agy" else
                              w.get("window") or w.get("bucket_id") or "-")
                if w.get("unlimited"):
                    used_col = f"{w.get('used_units', 0)} req" if w.get('used_units') is not None else "-"
                    rem_col = "unlimited"
                else:
                    used = w.get("used_percent")
                    used_col = f"{used:g}%" if used is not None else "?"
                    rem = w.get("remaining_percent")
                    rem_col = f"{rem:g}%" if rem is not None else "?"
                reset_col = _utc(w.get("reset_at_utc_epoch"))
                note_col = str(w.get("source") or agent.get("source") or "")
            lines.append(
                f"{p_col:<10} {prof_col:<10} {stat_col:<20} {win_col:<25} {used_col:>7} {rem_col:>10} {reset_col:<14} {note_col}"
            )
            window_text = observed_window_text(w) if w is not None else None
            if window_text:
                lines.append("    " + window_text)
        failure = agent.get("failure")
        if failure and failure["category"] != "unsupported":
            lines.append(f"    Failure: {failure['reason']} ({failure['category']}; "
                         f"{'retryable' if failure['retryable'] else 'not retryable'}) — "
                         f"{failure['next_action']}")
        if agent.get("evidence_source") == "local_statusline_ledger":
            lines.append("    Statusline from the selected local database; not live, not "
                         "account-bound" + ("" if agent.get("status") == "statusline_captured"
                                            else "; stale, current capacity unknown"))
        lines.extend(user_reports.report_lines(agent))
        lines.append("    Quota scope: " + agent.get("quota_scope", "unknown") +
                     "; model entitlement and subscription/credit charge: unknown")
        api = agent.get("cost", {}).get("api_reference", {})
        if api.get("reference_status") == "api_reference_only":
            lines.append("    API reference (" + str(api.get("source_as_of") or "undated") +
                         "; " + api.get("pricing_status", "unverified") + ") equivalent USD: " +
                         str(api.get("api_equivalent_estimate_usd") or "not calculated"))
        else:
            lines.append("    API reference unavailable: " + api.get("reference_reason", "unknown"))
    if result.get("requested_model"):
        lines.append("Requested model: " + result["requested_model"])
    from .model_inventory import models_table
    lines.append(models_table(result))
    return "\n".join(lines)
