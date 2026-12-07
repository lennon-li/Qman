"""Nightly evidence reconciliation. Never changes canonical model cards or pricing.

API listings do not prove retirement, entitlement, pricing, or model performance.
Only explicit model families with parseable numeric versions may be compared.
"""
import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import time

from .model_cards import load_model_cards, RUNTIME_MODEL_ALIASES, normalize_vendor
from .survey_store import read_snapshot

PROVIDERS = {"openai": "OpenAI", "anthropic": "Claude", "google": "Gemini"}
SCAN_PROVIDERS = ("openai", "anthropic", "google", "github")
VERSION = re.compile(r"^(.+?)[-_](\d+(?:\.\d+)*)(?:[-_](.*))?$")


def slug(value):
    return value.casefold().removeprefix("models/").replace(" ", "-").replace("_", "-")


def family_version(value):
    """Stable provider-scoped family, number tuple; never match by name alone."""
    name = slug(value)
    match = VERSION.match(name)
    if not match:
        return None
    prefix, version, suffix = match.groups()
    return (prefix + ("-" + suffix if suffix else ""), tuple(int(v) for v in version.split(".")))


def scan(catalog, state_dir, *, now=None):
    now = time.time() if now is None else now
    now_date = datetime.fromtimestamp(now, timezone.utc).date()
    root = Path(state_dir)
    alias_map = {}
    for alias, target in RUNTIME_MODEL_ALIASES.items():
        alias_map[(normalize_vendor(target[0]), slug(alias))] = target[1]
    for alias, target in catalog.get("runtime_selector_aliases", {}).items():
        alias_map[(normalize_vendor(target["provider"]), slug(alias))] = target["model"]

    known_families = {}
    known_exact = set()
    for row in catalog["models"]:
        if row.get("route") != "API":
            continue
        vendor = normalize_vendor(row["provider"])
        model = row["model"]
        known_exact.add((vendor, model))
        # aliases are the only authoritative model identities for reconciliation
        for (prov, alias), target in alias_map.items():
            if prov != vendor or target != model:
                continue
            parsed = family_version(alias)
            if parsed:
                known_families.setdefault((vendor, parsed[0]), []).append(
                    {"model": model, "id": alias, "version": parsed[1]})

    actions = []
    provider_checks = {}
    for provider in SCAN_PROVIDERS:
        state = read_snapshot(root / (provider + ".json"), now=now, max_age_seconds=36*3600)
        data = state.get("data")
        status = state["status"]
        provider_checks[provider] = {
            "status": status,
            "last_verified_utc_epoch": data.get("verified_at_utc_epoch") if data else None,
            "source": data.get("source") if data else None,
        }
        price = read_snapshot(root / (provider + "-pricing-watch.json"), now=now,
                              max_age_seconds=36*3600)
        checked = price.get("data")
        price_rows = checked.get("records", []) if isinstance(checked, dict) else []
        if (price["status"] == "fresh" and len(price_rows) == 1
                and isinstance(price_rows[0], dict)
                and price_rows[0].get("changed_since_previous_check") is True):
            actions.append({"provider": provider, "kind": "pricing_page_changed",
                            "review_required": True,
                            "numeric_price_verified": False})
        if status != "fresh" or provider not in PROVIDERS:
            continue
        records = data["records"]
        if not records or any(type(r) is not dict or r.get("provider") != provider
                              or not isinstance(r.get("model_id"), str) for r in records):
            provider_checks[provider]["status"] = "invalid"
            continue
        vendor = normalize_vendor(PROVIDERS[provider])
        seen = {slug(r["model_id"]) for r in records}
        for alias in sorted(seen):
            parsed = family_version(alias)
            if parsed is None:
                continue
            family, version = parsed
            current = known_families.get((vendor, family))
            if not current:
                continue  # no guess that an unrelated family is eligible
            if (vendor, alias_map.get((vendor, alias))) in known_exact:
                continue
            latest = max(x["version"] for x in current)
            if version > latest:
                actions.append({"provider": provider, "model_id": alias,
                                "kind": "newer_version_candidate",
                                "current_models": sorted({x["model"] for x in current}),
                                "candidate_version": list(version),
                                "review_required": True})
            elif version == latest:
                actions.append({"provider": provider, "model_id": alias,
                                "kind": "unmapped_same_version",
                                "review_required": True})
        # A missing model in one catalog is not a retirement; require corroboration.
        for (p, alias), model in sorted(alias_map.items()):
            if p != vendor or (p, model) not in known_exact:
                continue
            if alias not in seen:
                actions.append({"provider": provider, "model_id": alias,
                                "kind": "not_listed_retirement_unverified",
                                "review_required": True})

    for row in catalog["models"]:
        expiry = row.get("promo_end")
        if expiry:
            days = (date.fromisoformat(expiry) - now_date).days
            if days <= 14:
                actions.append({"provider": row["provider"], "model": row["model"],
                                "kind": "promotion_expired" if days < 0 else "promotion_expiring",
                                "promo_end": expiry, "days_until_end": days,
                                "review_required": True, "numeric_price_verified": False})
    statuses = [v["status"] for v in provider_checks.values()]
    return {
        "schema_version": 1, "status": "complete" if all(s == "fresh" for s in statuses) else "partial",
        "last_scanned_utc_epoch": now,
        "last_scanned_utc": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "last_card_update_date": catalog.get("as_of"),
        "baseline": catalog.get("baseline"),
        "baseline_effort": catalog.get("baseline_effort"),
        "provider_checks": provider_checks,
        "change_candidates": actions[:500],
        "truncated": len(actions) > 500,
        "policy": {
            "canonical_owner": "Qman", "latest_version_by": "vendor + family + numeric version",
            "missing_catalog_entry_is_retirement": False,
            "auto_change_model_cards": False,
            "auto_change_numeric_prices": False,
            "no_model_execution_or_billing": True,
        },
    }


def write_report(path, report):
    target = Path(path)
    if target.is_symlink():
        raise ValueError("symlink report destination forbidden")
    content = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    if len(content) > 262144:
        raise ValueError("oversize reconciliation report")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".qman-reconcile-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-dir", default=os.environ.get(
        "QMAN_CATALOG_DIR", str(Path.home() / ".local/state/qman/catalogs")))
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    catalog = load_model_cards()
    result = scan(catalog, args.catalog_dir)
    report = args.report or str(Path(args.catalog_dir) / "reconciliation.json")
    write_report(report, result)
    print(json.dumps({"status": result["status"],
                      "last_card_update_date": result["last_card_update_date"],
                      "last_scanned_utc": result["last_scanned_utc"],
                      "change_candidates": len(result["change_candidates"]),
                      "report": report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
