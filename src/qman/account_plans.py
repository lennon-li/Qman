"""Configured owner plan facts, separate from prices and native observations.

This module annotates consultation output only. It does not change collection,
account binding, eligibility, routing or spend policy.
"""
from math import isfinite
from copy import deepcopy
import time

from .profiles import configuration

_TIMERS = {
    "5h": "five_hour", "five_hour": "five_hour", "five-hour": "five_hour",
    "300m": "five_hour", "weekly": "weekly", "7d": "weekly", "10080m": "weekly",
    "monthly": "monthly", "daily": "daily", "24h": "daily", "1440m": "daily",
}
COPILOT_SOURCE = "copilot_sdk_account_quota"


def _first(row, *names):
    for name in names:
        if name in row:
            return row[name]
    return None


def _map_owner_allowance(row, spec, now):
    """Map an owner-confirmed monthly credit entitlement onto one native bucket.

    Only the exact bucket whose native limit equals the owner-confirmed
    entitlement is mapped. A percentage is sufficient; no balance is derived.
    Raw fields are never modified.
    """
    unlimited = _first(row, "unlimited_entitlement_reported", "unlimited")
    limit = _first(row, "limit_units_reported", "limit_units")
    limit_ok = (type(limit) in (int, float) and not isinstance(limit, bool)
                and isfinite(limit) and limit == spec["native_limit_units"])
    if unlimited is True or not limit_ok:
        row.update(plan_window_status="owner_allowance_entitlement_mismatch",
                   plan_allowance_applicable=None,
                   monthly_credit_remaining_percent=None,
                   monthly_credit_percent_status="entitlement_mismatch_unknown")
        return
    percent = _first(row, "remaining_percent_at_observation", "remaining_percent")
    reset = _first(row, "resets_at_utc_epoch", "reset_at_utc_epoch")
    if type(percent) not in (int, float) or isinstance(percent, bool) \
            or not isfinite(percent) or not 0 <= percent <= 100:
        state, value = "percentage_invalid_unknown", None
    elif reset is not None and type(reset) in (int, float) and reset <= now:
        # An elapsed reset means this reading describes a previous period.
        state, value = "reset_elapsed_historical", None
    elif row.get("observation_fresh") is not True:
        state, value = "stale_historical", None
    else:
        state, value = "fresh", percent
    row.update(plan_window_status="owner_confirmed_monthly_credit_allowance",
               plan_allowance_applicable=True,
               monthly_credit_remaining_percent=value,
               monthly_credit_percent_status=state)


def _summarize_allowance(resource, windows, spec):
    mapped = [w for w in windows
              if w.get("plan_window_status") == "owner_confirmed_monthly_credit_allowance"]
    summary = {"kind": "monthly_ai_credits", "credits_entitlement": spec["credits"],
               "native_bucket": spec["native_bucket"], "remaining_percent": None,
               "percent_status": "no_matching_native_bucket",
               "source": None, "observed_at_utc_epoch": None,
               "owner_reported": True, "provider_verified": False,
               "absolute_balance_known": False}
    if any(w.get("plan_window_status") == "owner_allowance_entitlement_mismatch"
           for w in windows) and not mapped:
        summary["percent_status"] = "entitlement_mismatch_unknown"
    if len(mapped) > 1:
        summary["percent_status"] = "ambiguous_multiple_readings"
    elif mapped:
        row = mapped[0]
        summary.update(remaining_percent=row["monthly_credit_remaining_percent"],
                       percent_status=row["monthly_credit_percent_status"],
                       source=row.get("source"),
                       observed_at_utc_epoch=row.get("observed_at_utc_epoch"))
    resource["plan_allowance"] = summary


def annotate_account_plan(resource, *, provider=None, now=None):
    """Attach only exact provider/profile facts from the local profile configuration.

    No external catalog argument is accepted. Original windows/values remain
    intact, including conflicting observations and provider reset hints.
    """
    provider = provider or resource.get("provider")
    now = time.time() if now is None else now
    fact = next((f for f in configuration().plan_facts if (f["provider"], f["profile"]) ==
                 (provider, resource.get("profile"))), None)
    if fact is None:
        return
    resource["account_plan_fact"] = deepcopy(fact)
    resource["owner_plan_observed_window_conflict"] = False
    spec = fact.get("monthly_credit_allowance")
    for row in resource.get("windows", []):
        duration = row.get("duration_minutes")
        timers = {_TIMERS[name] for name in (row.get("window"), row.get("bucket_id"))
                  if name in _TIMERS}
        expected = fact["reset_windows"][0]
        if expected["window"] == "weekly":
            conflict = (duration is not None and duration != expected["duration_minutes"]
                        or bool(timers - {"weekly"}))
            consistent = duration == expected["duration_minutes"] or timers == {"weekly"}
        else:
            # Monthly has no fixed duration. Neither reset dates nor request
            # counters establish monthly credit capacity or calendar bounds.
            conflict = duration in (300, 1440, 10080) or bool(timers - {"monthly"})
            consistent = timers == {"monthly"}
        copilot_native = (provider == "copilot" and (
            row.get("source") == COPILOT_SOURCE
            or row.get("bucket_id") in ("chat", "completions", "premium_interactions")))
        if conflict:
            status, applicable = "owner_plan_observed_window_conflict", False
            resource["owner_plan_observed_window_conflict"] = True
        elif (copilot_native and spec is not None
                and row.get("bucket_id") == spec["native_bucket"]):
            _map_owner_allowance(row, spec, now)
            continue
        elif copilot_native:
            status, applicable = "separate_counter_not_monthly_credits", False
        elif consistent:
            status = "consistent_with_owner_plan"
            applicable = True if expected["window"] == "weekly" else None
        else:
            status, applicable = "observed_window_unclassified", None
        row.update(plan_window_status=status, plan_allowance_applicable=applicable)
    if spec is not None:
        _summarize_allowance(resource, resource.get("windows", []), spec)


def account_plan_text(resource):
    fact = resource.get("account_plan_fact")
    if fact is None:
        return None
    spec = fact.get("monthly_credit_allowance")
    description = (("monthly AI credits" + (f" ({spec['credits']:,} monthly credits)" if spec else "")
                    + "; monthly reset only") if fact["plan_kind"] == "monthly_ai_credits"
                   else "academic research; weekly only (10080 minutes)")
    return (f"Owner plan: {description}; no 5h window; "
            f"{fact['source']}, confirmed {fact['confirmed_on']}; not provider-verified. "
            "Plan facts do not establish remaining quota, reset dates or model entitlement.")


def allowance_text(resource):
    """Display the configured monthly credit allowance."""
    summary = resource.get("plan_allowance")
    if summary is None:
        return None
    state = summary["percent_status"]
    if state == "fresh":
        return (f"Monthly AI credits: {summary['remaining_percent']:g}% remaining "
                f"({summary['native_bucket']}, native client report mapped to the owner-confirmed "
                f"{summary['credits_entitlement']:,}-credit allowance; not provider-verified; "
                "no absolute balance)")
    return f"Monthly AI credits: remaining percentage unknown ({state})"


def observed_window_text(row):
    status = row.get("plan_window_status")
    if status == "owner_plan_observed_window_conflict":
        return "owner-plan/observed-window conflict: raw observation; not an applicable plan allowance"
    if status == "separate_counter_not_monthly_credits":
        return "separate counter; not monthly AI credits"
    if status == "owner_confirmed_monthly_credit_allowance":
        return ("owner-confirmed monthly AI credit allowance bucket; percentage "
                + str(row.get("monthly_credit_percent_status")))
    if status == "owner_allowance_entitlement_mismatch":
        return "raw observation; entitlement does not match the owner-confirmed allowance (unknown)"
    if status == "observed_window_unclassified":
        return "raw observation; applicability to owner plan unknown"
    if status == "consistent_with_owner_plan" and row.get("plan_allowance_applicable") is None:
        return "observed monthly timer; AI credit allowance unverified"
    return None
