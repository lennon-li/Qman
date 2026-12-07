"""Read-only resource consultation for an external orchestrator.

Quota is reported per independent rolling window. API list prices are
reference prices, NOT Codex subscription billing or quota weights.
No dispatch, account selection, entitlement, approval or provider call.
"""
from decimal import Decimal, InvalidOperation
import json
from math import isfinite

from .profiles import valid_id
from .codex_monitor import cached_profile_ids, status as monitor_status
from .models import Account
from .model_cards import (load_model_cards, select_model_cards, catalog_provenance,
                          resolve_model_vendor, pricing_status)
from .account_plans import annotate_account_plan


def _tokens(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 1_000_000_000):
        raise ValueError("invalid token estimate")
    return value


def _catalog_quote(path, model, input_tokens, output_tokens, provider="OpenAI", *, payload=None):
    """Parse a dated owner-maintained API rate *reference*. Never assert billing."""
    result = {
        "reference_status": "unavailable", "source_as_of": None,
        "input_usd_per_million": None, "output_usd_per_million": None,
        "api_equivalent_estimate_usd": None, "price_source": None,
        "model_provider": provider,
        "catalog_verification": "external_unverified" if path is not None else "qman_owned_reference",
        "source_scope": "external_override" if path is not None else "packaged_qman",
        "reference_reason": "model_not_requested" if not model else "model_provider_unknown",
    }
    if not model or not provider:
        return result
    try:
        payload = load_model_cards(path) if payload is None else payload
        result.update(catalog_provenance(payload, path))
        matches = select_model_cards(payload, model=model, vendor=provider, route="API")
        if len(matches) != 1:
            result["reference_reason"] = "ambiguous" if matches else "no_match"
            return result
        row = matches[0]
        raw_in, raw_out = row.get("input_usd_per_million"), row.get("output_usd_per_million")
        if raw_in is None or raw_out is None:
            result["reference_reason"] = "missing_rates"
            return result
        a, b = Decimal(str(raw_in)), Decimal(str(raw_out))
        result.update(reference_status="api_reference_only",
                      reference_reason="exact_match",
                      pricing_status=pricing_status(payload, row),
                      cost_scope="api_reference", route="API", effort=row.get("effort"),
                      source_as_of=payload.get("as_of") if type(payload.get("as_of")) is str else None,
                      price_source=row.get("price_source") if type(row.get("price_source")) is str else None,
                      input_usd_per_million=str(a), output_usd_per_million=str(b))
        if input_tokens is not None and output_tokens is not None:
            estimate = (a * input_tokens + b * output_tokens) / Decimal(1_000_000)
            result["api_equivalent_estimate_usd"] = str(estimate)
    except (OSError, ValueError, TypeError, InvalidOperation, OverflowError, RecursionError):
        result["reference_reason"] = "invalid_or_unavailable"
        return result
    return result


def consult_codex(store, profiles=None, *, now, model=None,
                  cost_catalog=None, input_tokens=None, output_tokens=None,
                  model_provider=None):
    """Make one cache-only factual consultation; return headroom, not eligibility."""
    if profiles is None:
        profiles = cached_profile_ids(store)
    if (type(profiles) is not tuple or not profiles
            or any(not valid_id(p) for p in profiles)
            or len(profiles) != len(set(profiles))
            or type(now) not in (int, float) or not isfinite(now)
            or not 0 <= now < 32_503_680_000
            or (model is not None and
                (type(model) is not str or not 0 < len(model) <= 128))):
        raise ValueError("invalid consultation scope")
    _tokens(input_tokens)
    _tokens(output_tokens)
    if (input_tokens is None) != (output_tokens is None):
        raise ValueError("input and output token estimates must both be supplied")
    reference = _catalog_quote(cost_catalog, model, input_tokens, output_tokens,
                               provider=resolve_model_vendor(model, model_provider))
    status = monitor_status(store, profiles, now=now)
    inventory = {}
    for row in store.db.execute("SELECT id,provider,alias,data FROM account"):
        # Local account IDs may collide across providers. Never interpret
        # a Claude/Agy/Copilot record with a matching local ID as Codex registration.
        if row["id"] not in profiles or row["provider"] != "codex":
            continue
        try:
            record = json.loads(row["data"])
            if (type(record) is not dict or record.get("id") != row["id"]
                    or record.get("provider") != row["provider"]
                    or record.get("alias") != row["alias"]
                    or any(type(record.get(k)) is not list for k in
                           ("models", "machines", "clients"))):
                raise ValueError()
            # Monitor-only authorization flags must NOT suppress quota data.
            account = Account(**{**record, "models": tuple(record["models"]),
                                 "machines": tuple(record["machines"]),
                                 "clients": tuple(record["clients"])})
        except (TypeError, KeyError, ValueError, OverflowError, RecursionError):
            raise ValueError("invalid account registry") from None
        inventory[account.id] = account
    resources = []
    for entry in status["accounts"]:
        profile = entry["profile"]
        bound = bool(entry["identity_verified"])
        fresh = bool(entry["current_quota_verified"])
        state = entry.get("state", "unknown")
        windows = []
        for window in entry["windows"]:
            measured = window.get("percent_used")
            observed_remaining = 100 - measured if type(measured) is int else None
            current = bool(fresh and
                           0 <= now - window["observed_at"] < window["stale_after"] and
                           (window["resets_at"] is None or window["resets_at"] > now))
            current_remaining = (
                observed_remaining if current and window["quota"] in ("available", "low", "exhausted")
                else None
            )
            windows.append({
                "bucket_id": window["bucket_id"], "window": window["window"],
                "duration_minutes": window["duration_mins"],
                "used_percent_observed": measured,
                "remaining_percent_at_observation": observed_remaining,
                "remaining_percent_current": current_remaining,
                "quota_status": window["quota"],
                "source": window.get("source"),
                "evidence_status": "native_codex_bound",
                "resets_at_utc_epoch": window["resets_at"],
                "observed_at_utc_epoch": window["observed_at"],
                "fresh_until_utc_epoch": window["observed_at"] + window["stale_after"],
                "observation_fresh": 0 <= now - window["observed_at"] < window["stale_after"],
                "seconds_until_reset_hint": (
                    window["resets_at"] - now
                    if window["resets_at"] is not None and window["resets_at"] > now
                    else None
                ),
            })
        account = inventory.get(profile)
        leases = store.db.execute(
            "SELECT count(*) FROM lease WHERE account_id=? AND state='active' "
            "AND expires_at>?", (profile, now)).fetchone()[0] if account else 0
        if state == "exhausted" or any(w["quota_status"] == "exhausted" for w in windows):
            availability, reason = "exhausted_observed", "fresh_recovery_required"
        elif fresh and entry.get("permission") is False:
            availability, reason = "permission_denied", "provider_ordinary_usage_denied"
        elif fresh and entry.get("candidate_ready") is True:
            availability, reason = "headroom_reported", "quota_only_not_execution_authorization"
        else:
            availability, reason = "unknown", "quota_unbound_stale_or_failed"
        resources.append({
            "profile": profile,
            "display_name": account.alias if account else profile.capitalize(),
            "account_registered": account is not None,
            "quota_state": availability,
            "quota_reason": reason,
            "identity_bound": bound,
            "quota_read_current": fresh,
            "ordinary_usage_allowed": entry.get("permission"),
            "windows": windows,
            "concurrency": {
                "qman_active_leases": leases,
                "qman_configured_limit": account.max_concurrency if account else None,
                "provider_active_sessions": None,
            },
            "model_entitlement": "unknown",
            "evidence": {
                "origin": "codex_app_server_verified_read",
                "last_collection": entry.get("last_attempt"),
                "quota_observed_at_utc_epoch": entry.get("last_observed_at"),
                "provider_read_current": fresh,
            },
            "cost": {
                "billing_mode": "codex_chatgpt_subscription",
                "subscription_incremental_cost_usd": None,
                "subscription_quota_units_per_call": None,
                "api_reference": dict(reference),
                "billing_notice": "API prices do not determine subscription charges or quota consumption",
            },
        })
    for resource in resources:
        annotate_account_plan(resource, provider="codex", now=now)
    return {
        "mode": "consultation", "provider": "codex", "requested_model": model,
        "as_of_utc_epoch": now, "authorization_owner": "orchestrator",
        "execution_authorized": False, "dispatch_enabled": False,
        "data_source": "cached_verified_codex_quota",
        "resources": resources,
    }
