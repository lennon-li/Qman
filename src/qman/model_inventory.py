"""Evidence-separated catalog, owner model cards and local account inventory."""
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import time
from .survey_store import read_snapshot
from .model_cards import card_reference, validate_selector
from .card_refresh_status import read_status

ACCOUNT_PROVIDERS = ("codex", "agy", "claude", "copilot")
CATALOG_PROVIDERS = ("openai", "anthropic", "google", "github")
PROVIDERS = ACCOUNT_PROVIDERS + CATALOG_PROVIDERS


def _scorecard(path, **selectors):
    return card_reference(path, **selectors)


def inventory(store=None, *, provider="all", now=None, catalog_dir=None, scorecard_path=None,
              max_age_seconds=86400, model=None, route=None, effort=None):
    if provider != "all" and provider not in PROVIDERS:
        raise ValueError("invalid provider")
    for value in (model, route, effort):
        validate_selector(value)
    now = time.time() if now is None else now
    if type(now) not in (int, float) or not isfinite(now) or not 0 <= now < 32_503_680_000:
        raise ValueError("invalid clock")
    rows = []
    if store is not None:
        accounts, _, _, _ = store.snapshot(now=now)
        for account in accounts:
            if provider not in ("all", account.provider):
                continue
            rows.append({"provider": account.provider, "account": account.id,
                         "models": list(account.models), "source": "qman_local_registry",
                         "evidence_status": "configured_not_provider_verified",
                         "access_verified": False, "enabled": account.enabled,
                         "operational_status": "disabled_by_owner" if not account.enabled else "access_unverified",
                         "observed_at_utc_epoch": None})
    providers = CATALOG_PROVIDERS if provider == "all" or provider in ACCOUNT_PROVIDERS else (provider,)
    catalogs = []
    for p in providers:
        state = read_snapshot(Path(catalog_dir) / (p + ".json"), now=now,
                              max_age_seconds=max_age_seconds) if catalog_dir else {"status": "unavailable", "data": None}
        data = state.get("data")
        valid = bool(data and data.get("schema_version") == 1 and
                     type(data.get("records")) is list and
                     type(data.get("source")) is str and
                     data["source"].startswith("https://") and
                     all(type(x) is dict and x.get("provider") == p and
                         type(x.get("model_id")) is str for x in data["records"]))
        catalogs.append({"provider": p, "status": state["status"] if valid else "not_collected",
                         "models": data["records"] if valid else [],
                         "source": data["source"] if valid else None,
                         "last_verified_utc_epoch": data["verified_at_utc_epoch"] if valid else None,
                         "next_refresh_due_utc_epoch": data["verified_at_utc_epoch"] + max_age_seconds if valid else None,
                         "account_access_verified": False})
    price_watches = []
    for p in providers:
        state = read_snapshot(Path(catalog_dir) / (p + "-pricing-watch.json"),
                              now=now, max_age_seconds=max_age_seconds) if catalog_dir else {"status":"unavailable","data":None}
        data = state.get("data")
        records = data.get("records", []) if type(data) is dict else []
        row = records[0] if len(records) == 1 and type(records[0]) is dict else {}
        price_watches.append({"provider": p, "status": state["status"],
                              "last_checked_utc_epoch": data.get("verified_at_utc_epoch") if data else None,
                              "changed_since_previous_check": row.get("changed_since_previous_check"),
                              "numeric_pricing_verified": False})
    # An account service does not identify the model vendor or imply access.
    vendor = provider if provider in CATALOG_PROVIDERS else None
    card = _scorecard(scorecard_path, model=model, vendor=vendor, route=route, effort=effort)
    return {"mode": "model_inventory", "schema_version": 2, "as_of_utc_epoch": now,
            "provider_catalog": catalogs, "pricing_page_checks": price_watches,
            "card_refresh": read_status(Path.home() / ".local/state/qman", now=now) if scorecard_path is None else None,
            "model_cards_and_api_cost_reference": card,
            "account_models": rows, "execution_authorized": False,
            "model_eligibility_verified": False}


def _utc(value):
    if value is None:
        return "-"
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%m-%d %H:%MZ")


def models_table(result):
    as_of = _utc(result.get("as_of_utc_epoch"))
    lines = [
        "Qman Model Inventory & Cost Reference",
        f"As of {as_of}",
        "",
        "--- Account Models ---",
        f"{'Provider':<10} {'Account':<10} {'Status':<20} {'Enabled':<9} Models",
        "-" * 80,
    ]
    for row in result.get("account_models", []):
        models = ", ".join(row.get("models", [])) or "(none)"
        lines.append(f"{row.get('provider', ''):<10} {row.get('account', ''):<10} {row.get('operational_status', ''):<20} {'yes' if row.get('enabled') else 'no':<9} {models}")

    scorecard = result.get("model_cards_and_api_cost_reference", {})
    refresh = result.get("card_refresh") or {}
    if refresh.get("status") not in (None, "not_collected"):
        coverage = refresh.get("coverage", {})
        total = coverage.get("total_rows", "?")
        detail = (f"Daily card refresh: {refresh.get('status')}; stale: {refresh.get('stale')}; "
                  f"benchmark {coverage.get('benchmark_verified_rows', '?')}/{total}; "
                  f"prices {coverage.get('price_checked_rows', '?')}/{total}")
        if "performance_verified_rows" in coverage:
            detail += f"; performance {coverage['performance_verified_rows']}/{total}"
        if "go_allowance_total_rows" in coverage:
            detail += (f"; Go allowances {coverage.get('go_allowance_listed_rows', '?')}/"
                       f"{coverage['go_allowance_total_rows']}")
        lines.append(detail)
        for source, status in refresh.get("sources", {}).items():
            if status != "updated":
                lines.append(f"    Source check: {source}: {status}")
        for candidate in refresh.get("promotion_candidates", []):
            lines.append(f"Promotion needs review: {candidate['source']} {candidate['tier']}; "
                         f"models: {', '.join(candidate['model_ids'])}")
    card_models = scorecard.get("models", [])
    if card_models:
        lines.extend([
            "",
            f"--- Model Cards & API/Plan Cost References (As of {scorecard.get('as_of', 'unknown')}) ---",
            "Benchmark: " + str(scorecard.get("benchmark") or "unknown"),
            f"{'Model':<30} {'Provider':<12} {'Route':<16} {'Tested Effort':<24} {'Index':>5} {'In $/1M':>10} {'Out $/1M':>10} {'Price Source'}",
            "-" * 110,
        ])
        for m in card_models:
            in_p = f"${m.get('input_usd_per_million'):g}" if m.get('input_usd_per_million') is not None else "-"
            out_p = f"${m.get('output_usd_per_million'):g}" if m.get('output_usd_per_million') is not None else "-"
            index = m.get("intelligence_index")
            index_text = f"{index:g}" if index is not None else "?"
            lines.append(f"{m.get('model_id', ''):<30} {m.get('provider', ''):<12} {m.get('route', ''):<16} {m.get('effort') or 'unknown':<24} {index_text:>5} {in_p:>10} {out_p:>10} {m.get('price_source') or 'unknown'}")
            lines.append("    Pricing: " + m.get("pricing_status", "unavailable") +
                         "; scope: " + m.get("cost_scope", "unknown"))
            for key, label in (("go_monthly_limit_usd", "Go monthly model allowance"),
                               ("go_plus_monthly_limit_usd", "Go Plus monthly model allowance"),
                               ("go_teams_monthly_limit_usd", "Go Teams monthly model allowance")):
                if m.get(key) is not None:
                    qualifier = "per-member, single-model reference" if key == "go_teams_monthly_limit_usd" else "single-model reference"
                    lines.append(f"    {label}: ${m[key]:g} ({qualifier})")
            if m.get("go_allowance_status") == "not_in_current_catalog":
                lines.append("    Go allowance: not in current catalog; historical values are unverified")
            tiers = m.get("go_price_tiers")
            for tier in tiers if isinstance(tiers, list) else []:
                if (isinstance(tier, dict) and type(tier.get("context_threshold_tokens")) is int
                        and type(tier.get("input_usd_per_million")) in (int, float)
                        and type(tier.get("output_usd_per_million")) in (int, float)):
                    detail = (f"    Go price tier: context threshold {tier['context_threshold_tokens']} tokens; "
                              f"input ${tier['input_usd_per_million']:g}/1M; output ${tier['output_usd_per_million']:g}/1M")
                    if type(tier.get("cached_input_usd_per_million")) in (int, float):
                        detail += f"; cached input ${tier['cached_input_usd_per_million']:g}/1M"
                    lines.append(detail)
            for key, label in (("price_conditions", "Price conditions"), ("benchmark", "Benchmark"), ("benchmark_source", "Benchmark source"),
                               ("benchmark_date", "Benchmark date"), ("benchmark_status", "Benchmark status"),
                               ("promo_end", "Promo ends"),
                               ("notes", "Notes")):
                if m.get(key) is not None:
                    lines.append(f"    {label}: {m[key]}")
            performance = m.get("performance")
            if isinstance(performance, dict):
                metrics = []
                speed = performance.get("output_tokens_per_second")
                latency = performance.get("time_to_first_answer_token_seconds")
                if type(speed) in (int, float):
                    metrics.append(f"{speed:g} output tokens/s")
                if type(latency) in (int, float):
                    metrics.append(f"{latency:g}s to first answer token")
                if metrics:
                    scope = (f"first-party {performance.get('provider', 'unknown')}" if performance.get("source_scope") == "firstParty"
                             else "median across measured providers" if performance.get("source_scope") == "median" else "source scope unknown")
                    lines.append(f"    Performance: {'; '.join(metrics)}; {scope}; checked {m.get('performance_checked_date', 'unknown')}")
            for promo in m.get("promotions", []):
                if isinstance(promo, dict):
                    if promo.get("credit_back_percent") is not None:
                        detail = promo.get("eligibility")
                        if detail is None and promo.get("effective_input_usd_per_million") is not None:
                            detail = (f"effective input ${promo['effective_input_usd_per_million']}/1M; "
                                      f"effective output ${promo.get('effective_output_usd_per_million', '?')}/1M")
                        lines.append(f"    Promotion: {promo.get('credit_back_percent')}% credit back; ends "
                                     f"{promo.get('end_date', 'unknown')} ({promo.get('expiry_timezone', 'unknown')}); "
                                     f"{detail or 'eligibility not specified'}; source {promo.get('source', 'unknown')}")
                        continue
                    lines.append(f"    Promotion: {promo.get('mode', 'unknown')}; ends {promo.get('end_date', 'unknown')} "
                                 f"({promo.get('expiry_timezone', 'unknown')}); input ${promo.get('input_usd_per_million', '?')}/1M; "
                                 f"output ${promo.get('output_usd_per_million', '?')}/1M; "
                                 f"{promo.get('eligibility', 'terms at source')}; source {promo.get('source', 'unknown')}")

    plans = scorecard.get("go_plans", {})
    if isinstance(plans, dict) and plans:
        lines.append("OpenCode Go plan references:")
        for name, plan in plans.items():
            if not isinstance(plan, dict) or type(plan.get("usd_per_month")) not in (int, float):
                continue
            amount = f"${plan['usd_per_month']:g}"
            if plan.get("billing_unit") == "per_member":
                minimum = plan.get("minimum_members")
                detail = f"{amount}/member/month" + (f" ({minimum}-member minimum)" if minimum else "")
            else:
                detail = f"{amount}/month"
            lines.append(f"    {name}: {detail}")
    lines.append("Cards: " + str(scorecard.get("status", "unavailable")) +
                 "; selection: " + str(scorecard.get("selection_status", "unavailable")))
    lines.append("API/route-plan references (dated only where supplied); subscription/credit charge and model entitlement: unknown")
    catalogs = result.get("provider_catalog", [])
    if catalogs:
        lines.extend([
            "",
            "--- Provider Catalog Snapshots ---",
            f"{'Provider':<12} {'Catalog Status':<18} {'Last Verified UTC'}",
            "-" * 50,
        ])
        for c in catalogs:
            lines.append(f"{c.get('provider', ''):<12} {c.get('status', ''):<18} {_utc(c.get('last_verified_utc_epoch'))}")

    return "\n".join(lines)
