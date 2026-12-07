"""Agent-facing, provider-aware consultation aggregator and human audit text."""
from datetime import datetime, timezone
from math import isfinite

from .codex_monitor import cached_profile_ids
from .profiles import PROVIDERS, configuration
from .consult import consult_codex, _tokens
from .consult_providers import consult_other
from .model_cards import card_reference
from .account_plans import account_plan_text, observed_window_text, allowance_text
from .contract import SCHEMA_VERSION, SCHEMA_REVISION, UNITS, resource_freshness
from . import user_reports


class ScopeError(ValueError):
    """Caller-supplied selection problem, distinct from unreadable local state."""


def consult_resources(store, *, provider="all", profile="all", now, model=None,
                      model_provider=None, cost_catalog=None,
                      input_tokens=None, output_tokens=None, database_origin=None):
    if provider not in (*PROVIDERS, "all") or type(provider) is not str:
        raise ScopeError("invalid provider")
    if (type(profile) is not str or not profile or len(profile) > 128
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for c in profile)):
        raise ScopeError("invalid account profile")
    if model_provider is not None and (
            type(model_provider) is not str or not 0 < len(model_provider) <= 128):
        raise ScopeError("invalid model provider")
    # All validation (including clock and model) happens before source reads
    # even for a single generic profile under --provider all.
    if (type(now) not in (int, float) or not isfinite(now)
            or not 0 <= now < 32_503_680_000 or
            (model is not None and
             (type(model) is not str or not 0 < len(model) <= 128))):
        raise ScopeError("invalid consultation scope")
    _tokens(input_tokens)
    _tokens(output_tokens)
    if (input_tokens is None) != (output_tokens is None):
        raise ScopeError("token estimates must be paired")
    selected = configuration().get(profile)
    if selected is not None:
        if provider not in ("all", selected.provider):
            raise ScopeError("profile does not belong to this provider")
        profile = selected.id
    scope = selected.provider if selected is not None else provider
    resources = []
    if scope in ("all", "codex"):
        names = cached_profile_ids(store)
        codex_profiles = names if profile == "all" else ((profile,) if profile in names else ())
        if codex_profiles:
            snapshot = consult_codex(
                store, codex_profiles, now=now, model=model,
                cost_catalog=cost_catalog,
                input_tokens=input_tokens, output_tokens=output_tokens,
                model_provider=model_provider)
            for entry in snapshot["resources"]:
                entry["provider"] = "codex"
                # Alias/registration are local registry facts; neither implies
                # a provider-verified identity or permission to dispatch.
                entry["collection"] = {
                    "method": "codex_app_server_account_rateLimits_read",
                    "live_collector": True,
                    "machine_readable_contract_verified": True,
                }
                entry["expected_meter"] = "independent_provider_quota_windows"
                resources.append(entry)
    for name in ("agy", "claude", "copilot"):
        if scope not in ("all", name):
            continue
        account_id = None if profile == "all" else profile
        resources.extend(consult_other(
            store, name, now=now, model=model, cost_catalog=cost_catalog,
            model_provider=model_provider,
            input_tokens=input_tokens, output_tokens=output_tokens,
            account_id=account_id))
    if not resources:
        raise ScopeError("unknown provider/account selection")
    for resource in resources:
        resource["source_kind"] = "cached_ledger"
        resource["identity_assurance"] = (
            "bound_persistent" if resource.get("identity_bound") and resource["provider"] == "codex"
            else "unverified" if resource["windows"] else "none")
        resource["freshness"] = resource_freshness(resource["windows"], now)
        # Separate from native windows; never alters them.
        state, record, why = user_reports.read(store, resource["provider"], resource["profile"])
        resource["user_reported"] = user_reports.view(
            state, record, now, windows=resource["windows"], reason=why)
    return {
        "mode": "consultation", "provider": provider,
        "consultation_mode": "cached", "schema_revision": SCHEMA_REVISION,
        "database_used": True,
        "database": {"selected": True, "origin": database_origin, "state": "read",
                     "used_for_resources": True},
        "units": UNITS,
        "requested_model": model, "requested_model_provider": model_provider,
        "as_of_utc_epoch": now, "authorization_owner": "orchestrator",
        "execution_authorized": False, "dispatch_enabled": False,
        "schema_version": SCHEMA_VERSION, "resources": resources,
        "model_cards_and_api_cost_reference": card_reference(
            cost_catalog, model=model, vendor=model_provider),
    }


def _utc(value):
    if value is None:
        return "-"
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%m-%d %H:%MZ")
    except (OverflowError, OSError, ValueError):
        return "?"


def _pct(value):
    if value is None:
        return "?"
    return f"{value:g}%"


def consultation_table(result):
    """Human-oriented audit mirror of the agent JSON, with clear unknowns."""
    lines = [
        "Qman resources — cached consultation (not delegation approval)",
        f"As of {_utc(result['as_of_utc_epoch'])} | source: local DB | dispatch: disabled",
        "",
        f"{'Provider':<9} {'Account':<10} {'Quota state':<27} {'Window':<25} {'Used':>7} {'Seen left':>9} {'Now left':>9} {'Observed':<12} {'Reset UTC':<12} {'Obs fresh':<9}",
        "-" * 138,
    ]
    for resource in result["resources"]:
        plan_text = account_plan_text(resource)
        if plan_text:
            lines.append(f"    {resource['provider']}/{resource['profile']} — {plan_text}")
        allowance = allowance_text(resource)
        if allowance:
            lines.append("    " + allowance)
        windows = resource["windows"] or [None]
        for i, row in enumerate(windows):
            if row is None:
                window, used, seen, left, observed, reset, fresh = "-", "?", "?", "?", "-", "-", "no"
            else:
                duration = row.get("duration_minutes")
                window = (f"{duration}m" if duration is not None
                          else str(row.get("window") or "-"))
                used = _pct(row.get("used_percent_observed"))
                seen = _pct(row.get("remaining_percent_at_observation"))
                left = _pct(row.get("remaining_percent_current"))
                observed = _utc(row.get("observed_at_utc_epoch"))
                reset = _utc(row.get("resets_at_utc_epoch"))
                fresh = "yes" if row.get("observation_fresh") else "no"
            lines.append(
                f"{resource['provider'] if i == 0 else '':<9} "
                f"{resource['profile'] if i == 0 else '':<10} "
                f"{resource['quota_state'] if i == 0 else '':<27} "
                f"{window:<25} {used:>7} {seen:>9} {left:>9} {observed:<12} {reset:<12} {fresh:<9}")
            window_text = observed_window_text(row) if row is not None else None
            if window_text:
                lines.append("    " + window_text)
            if row is not None and row.get("source") == "copilot_sdk_account_quota":
                entitlement = ("unlimited" if row.get("unlimited_entitlement_reported")
                               else str(row.get("limit_units_reported")))
                lines.append(" " * 4 + f"Native quota {row['bucket_id']}: "
                             f"used {row.get('used_units_reported', '?')} / "
                             f"entitlement {entitlement}; native units, not billing totals")
                if (row.get("resets_at_utc_epoch") is not None and
                        row["resets_at_utc_epoch"] <= result["as_of_utc_epoch"]):
                    lines.append(" " * 4 + "Reported reset is past; next reset unknown")
        cost = resource["cost"]
        bills = cost.get("provider_reports", [])
        for bill in bills:
            kind = ("personal" if bill["scope"] == "personal_user" else "organization")
            lines.append(
                " " * 4 + f"GitHub {kind} billing: "
                f"{bill['principal']} / {bill['period']} / "
                f"observed {_utc(bill['observed_at_utc_epoch'])} / "
                f"{'fresh' if bill['fresh'] else 'stale'}; "
                f"{bill['net_credits_used']} AI credits, "
                f"${bill['net_usd_billed_org']} net billed; "
                "remaining allowance unknown"
            )
        api = cost["api_reference"]
        text = ("not available (" + api.get("reference_reason", "unknown") + ")"
                if api["reference_status"] == "unavailable" else
                "API rate reference (" + str(api["source_as_of"] or "undated") +
                "; " + api.get("pricing_status", "unverified") + "), "
                "equivalent $" + (api["api_equivalent_estimate_usd"] or "not calculated"))
        lines.append(" " * 4 + f"Cost: {text}; subscription/credit charge: unknown")
        lines.append(" " * 4 +
                     f"Evidence: {resource['quota_reason']}; model entitlement: unknown")
        lines.extend(user_reports.report_lines(resource))
        collection = resource["collection"]
        if collection.get("statusline_capture_supported"):
            if collection.get("statusline_report_received"):
                freshness = ("fresh" if collection.get("statusline_report_fresh")
                             else "stale")
                status = f"report received ({freshness})"
            else:
                status = "supported; no report received"
            lines.append(
                " " * 4 + f"Native statusline capture: {status}; "
                "client-reported, account identity unverified; "
                "provider-authenticated quota unavailable"
            )
        elif not collection["live_collector"]:
            lines.append(" " * 4 + "Native quota collection: not integrated; "
                         "provider meter: " + resource["expected_meter"])
    lines.append("")
    lines.append("Note: Seen left = last observation (may be unverified/stale); Now left = verified")
    lines.append("current provider quota only. ? = unknown; none authorizes execution.")
    lines.append("Obs fresh describes observation age, not verified account identity.")
    lines.append("Audit JSON: qman consult --format json (full windows, timestamps and sources)")
    if result.get("requested_model"):
        from .model_inventory import models_table
        lines.append(models_table(result))
    return "\n".join(lines)
