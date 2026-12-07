"""Provider-neutral cached consultation; no provider calls or authorization.

Agy/Claude/Copilot have provider-specific metering. Historical local Pool
observations are *not* promoted into verified live capacity without an
independently reviewed provider collector.
"""
from .consult import _catalog_quote
from .models import quota_state, Quota
from .external_usage import load_external_reports
from .model_cards import resolve_model_vendor
from .account_plans import annotate_account_plan
from .profiles import profile_ids
import re

_PROVIDER_INFO = {
    "agy": ("agy", "Antigravity", "model_quota_and_ai_credits", "native_statusline"),
    "claude": ("claude", "Claude", "five_hour_and_weekly_subscription", "interactive_usage_status"),
    "copilot": ("copilot", "GitHub Copilot", "monthly_ai_credits_and_billing", "organization_or_enterprise_billing"),
}
_PROVIDER_IDS = {
    "agy": ("agy", "antigravity"),
    "claude": ("claude", "anthropic"),
    "copilot": ("copilot", "github_copilot"),
}


def _report_window(pool, obs, *, now):
    if obs is None:
        condition = Quota.UNKNOWN
        recent = False
    else:
        condition = quota_state(obs, now)
        recent = 0 <= now - obs.observed_at < obs.stale_after
    ratio = (obs.remaining * 100 / obs.limit
             if obs is not None and obs.remaining is not None
             and obs.limit is not None and obs.limit > 0 else None)
    # Generic manually recorded observations have no audited native collector.
    # Do not call them provider-verified *current* headroom.
    return {
        "bucket_id": pool.id, "window": pool.window, "duration_minutes": None,
        "meter_scope": pool.scope, "reset_semantics": pool.reset_semantics,
        "quota_status": condition.value, "evidence_status": "local_record_unverified",
        "source": (obs.source if obs is not None and
                   re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", obs.source) else None),
        "quality_reported": obs.quality.value if obs is not None else "unknown",
        "remaining_units_reported": obs.remaining if obs is not None else None,
        "limit_units_reported": obs.limit if obs is not None else None,
        "remaining_percent_at_observation": ratio,
        "remaining_percent_current": None,
        "used_percent_observed": 100 - ratio if ratio is not None else None,
        "resets_at_utc_epoch": obs.reset_at if obs is not None else None,
        "observed_at_utc_epoch": obs.observed_at if obs is not None else None,
        "fresh_until_utc_epoch": (obs.observed_at + obs.stale_after if obs is not None else None),
        "observation_fresh": recent,
        "seconds_until_reset_hint": (obs.reset_at - now if obs is not None and
                                     obs.reset_at is not None and obs.reset_at > now else None),
    }


def consult_other(store, provider, *, now, model=None, cost_catalog=None,
                  model_provider=None, input_tokens=None, output_tokens=None,
                  account_id=None):
    """List actual registered accounts or one explicit unknown placeholder."""
    if provider not in _PROVIDER_INFO:
        raise ValueError("unsupported provider")
    placeholder, label, meter, guidance = _PROVIDER_INFO[provider]
    accounts, _, pools, observations = store.snapshot(now=now)
    matches = [a for a in accounts if a.provider in _PROVIDER_IDS[provider] and
               (account_id is None or a.id == account_id)]
    names = [a.id for a in matches]
    external_names = [r["profile"] for r in store.db.execute(
        "SELECT profile FROM external_usage WHERE provider=? ORDER BY profile",
        (provider,)) if account_id is None or r["profile"] == account_id]
    for profile_name in external_names:
        if profile_name not in names:
            matches.append(None)
            names.append(profile_name)
    configured = profile_ids(provider)
    if not matches:
        candidates = configured or (placeholder,)
        names = [p for p in candidates if account_id is None or account_id == p]
        matches = [None] * len(names)
    ref_provider = resolve_model_vendor(model, model_provider)
    reference = _catalog_quote(cost_catalog, model, input_tokens, output_tokens,
                                provider=ref_provider)
    result = []
    for account, profile in zip(matches, names):
        related = [p for p in pools if account is not None and p.account_id == account.id]
        windows = [_report_window(p, observations.get(p.id), now=now) for p in related]
        count = store.db.execute(
            "SELECT count(*) FROM lease WHERE account_id=? AND state='active' "
            "AND expires_at>?", (profile, now)).fetchone()[0] if account else 0
        reports = load_external_reports(store, provider, profile, now)
        # One statusline snapshot, or multiple independently keyed Copilot
        # payer/month snapshots. Never collapse to a randomly selected payer.
        quota_reports = [(snap, fresh) for snap, fresh in reports
                         if snap["source"] == "copilot_sdk_account_quota"]
        snapshot, external_fresh = (quota_reports[0] if quota_reports else
                                   reports[0] if reports else (None, False))
        if snapshot is not None and provider != "copilot":
            for w in snapshot["windows"]:
                windows.append({
                    "bucket_id": w["bucket_id"], "window": w["bucket_id"],
                    "duration_minutes": None, "quota_status": "unknown",
                    "evidence_status": "native_client_report_unverified",
                    "source": snapshot["source"], "quality_reported": "client_reported",
                    "remaining_units_reported": w["remaining_units"],
                    "limit_units_reported": w["limit_units"],
                    "used_units_reported": w.get("used_units"),
                    "unlimited_entitlement_reported": w.get("unlimited"),
                    "remaining_percent_at_observation": w["remaining_percent"],
                    "remaining_percent_current": None,
                    "used_percent_observed": w["used_percent"],
                    "resets_at_utc_epoch": w["resets_at"],
                    "observed_at_utc_epoch": snapshot["observed_at"],
                    "fresh_until_utc_epoch": snapshot["observed_at"]+snapshot["stale_after"],
                    "observation_fresh": external_fresh,
                    "seconds_until_reset_hint": (w["resets_at"] - now if
                        w["resets_at"] is not None and w["resets_at"] > now else None),
                })
        for snap, fresh in quota_reports:
            for w in snap["windows"]:
                windows.append({
                    "bucket_id": w["bucket_id"], "window": w["bucket_id"],
                    "duration_minutes": None, "quota_status": "unknown",
                    "evidence_status": "copilot_sdk_client_report_unverified",
                    "source": snap["source"], "quality_reported": "client_reported",
                    "remaining_units_reported": w["remaining_units"],
                    "limit_units_reported": w["limit_units"],
                    "used_units_reported": w.get("used_units"),
                    "unlimited_entitlement_reported": w.get("unlimited"),
                    "remaining_percent_at_observation": w["remaining_percent"],
                    "remaining_percent_current": None,
                    "used_percent_observed": w["used_percent"],
                    "resets_at_utc_epoch": w["resets_at"],
                    "observed_at_utc_epoch": snap["observed_at"],
                    "fresh_until_utc_epoch": snap["observed_at"] + snap["stale_after"],
                    "observation_fresh": fresh,
                    "seconds_until_reset_hint": (
                        w["resets_at"] - now if w["resets_at"] is not None
                        and w["resets_at"] > now else None),
                })
        billing_reports = []
        if provider == "copilot":
            for snap, is_fresh in reports:
                if snap["billing"] is None:
                    continue
                billing_reports.append({
                    "scope": snap["billing"]["scope"],
                    "principal": snap["billing"]["principal"],
                    "period": "%04d-%02d" % (
                        snap["billing"]["year"], snap["billing"]["month"]),
                    "observed_at_utc_epoch": snap["observed_at"],
                    "fresh_until_utc_epoch": snap["observed_at"] + snap["stale_after"],
                    "fresh": is_fresh,
                    "net_credits_used": snap["billing"]["net_credit_quantity_reported"],
                    "net_usd_billed_org": snap["billing"]["net_billed_amount_usd_reported"],
                    "included_allowance": None, "remaining_credits": None,
                    "user_attribution": snap["billing"]["user_attribution"],
                })
        fresh_bills = [r for r in billing_reports if r["fresh"]]
        fresh_quota = any(fresh for _, fresh in quota_reports)
        result.append({
            "profile": profile, "display_name": account.alias if account else label,
            "provider": provider, "account_registered": account is not None,
            "quota_state": ("client_reported_unverified" if fresh_quota else
                            "client_reported_unverified" if snapshot is not None
                            and external_fresh and provider != "copilot" else
                            "billing_reports_multiple" if len(fresh_bills) > 1 else
                            "user_billing_reported" if len(fresh_bills) == 1
                            and fresh_bills[0]["scope"] == "personal_user" else
                            "org_billing_reported" if len(fresh_bills) == 1 else
                            "local_observation_unverified" if any(
                                w["observation_fresh"] and w["quota_status"] != "unknown"
                                for w in windows) else "unknown"),
            "quota_reason": ("copilot_sdk_identity_not_bound" if fresh_quota else
                             "local_native_client_statusline_not_account_bound"
                             if snapshot is not None and provider != "copilot" else
                             "billing_report_not_remaining_quota"
                             if snapshot is not None else
                             "provider_collector_not_integrated" if not windows else
                             "local_observation_not_provider_verified"),
            "identity_bound": False, "quota_read_current": False,
            "ordinary_usage_allowed": None, "windows": windows,
            "expected_meter": meter, "collection": {
                "method": (snapshot["source"] if snapshot is not None else guidance),
                "live_collector": bool(snapshot is not None and provider == "copilot"),
                "machine_readable_contract_verified": False,
                # A received statusline proves the local capture path ran. It
                # does not prove current client configuration, account
                # identity, or a provider-authenticated quota read.
                "statusline_capture_supported": provider in ("agy", "claude"),
                "statusline_report_received": bool(
                    snapshot is not None and provider in ("agy", "claude")),
                "statusline_report_fresh": bool(
                    snapshot is not None and external_fresh
                    and provider in ("agy", "claude")),
            },
            "concurrency": {
                "qman_active_leases": count,
                "qman_configured_limit": account.max_concurrency if account else None,
                "provider_active_sessions": None,
            },
            "model_entitlement": "unknown",
            "evidence": {
                "origin": "local_generic_registry_only",
                "native_provider_read_verified": False,
                "local_record_sources": sorted(set(
                    w["source"] for w in windows if w["source"] is not None)),
                "last_native_snapshot": (snapshot["observed_at"] if snapshot is not None else None),
                "source_claim_verified_account_identity": False,
            },
            "cost": {
                "billing_mode": "unknown_provider_account_terms",
                "subscription_incremental_cost_usd": None,
                "subscription_quota_units_per_call": None,
                "api_reference": dict(reference),
                "billing_notice": "API list price is not subscription or Copilot/Antigravity credit cost",
                # Backward-compatible single report only when unambiguous.
                "provider_report": (billing_reports[0] if len(billing_reports) == 1
                                    else None),
                "provider_reports": billing_reports,
            },
        })
    for resource in result:
        annotate_account_plan(resource, now=now)
    return result
