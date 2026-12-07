"""Refresh OpenCode Go subscription plan reference prices."""
import copy
from datetime import date
import re

from .anthropic_price_refresh import _Tables

SOURCE = "https://opencode.ai/docs/console/go/"
MAX_BYTES = 2 * 1024 * 1024


def parse_plans(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid Go plan page size")
    page = _Tables()
    page.feed(content.decode("utf-8", errors="strict"))
    tables = [t for t in page.tables if t and t[0] == ["Plan", "Price", "Included usage"]]
    if len(tables) != 1:
        raise ValueError("Go plan table missing or ambiguous")
    plans = {}
    for row in tables[0][1:]:
        if len(row) != 3 or not re.fullmatch(r"Go(?: [A-Za-z]+)?", row[0]) or row[0] in plans:
            raise ValueError("invalid Go plan")
        match = re.fullmatch(r"\$(\d+(?:\.\d+)?)/(month|member/month)(?:\s*,\s*(\d+)-member minimum)?", row[1])
        if not match:
            raise ValueError("unrecognized Go plan price")
        amount, unit, minimum = float(match.group(1)), match.group(2), match.group(3)
        if amount > 1000000 or (unit == "member/month") != (minimum is not None):
            raise ValueError("invalid Go plan terms")
        item = {"usd_per_month": amount, "billing_unit": "per_member" if minimum else "per_plan"}
        if minimum:
            item["minimum_members"] = int(minimum)
            item["minimum_monthly_usd"] = amount * int(minimum)
        if row[0] == "Go Teams":
            bonus = re.search(r"\$(\d+(?:\.\d+)?)/month higher than Go on every model", row[2])
            if bonus:
                item["additional_model_allowance_usd"] = float(bonus.group(1))
        plans[row[0]] = item
    if not {"Go", "Go Plus"} <= plans.keys():
        raise ValueError("Go plan table incomplete")
    return {"source": SOURCE, "plans": plans}


def apply_plans(cards, plans, *, checked_on):
    date.fromisoformat(checked_on)
    if plans.get("source") != SOURCE:
        raise ValueError("invalid Go plan source")
    result = copy.deepcopy(cards)
    existing = result.get("go_plans", {})
    if not isinstance(existing, dict):
        raise ValueError("invalid existing Go plans")
    for name, terms in plans["plans"].items():
        if name == "Go Teams" and name in existing and "additional_model_allowance_usd" not in terms:
            existing[name].pop("additional_model_allowance_usd", None)
        existing[name] = {**existing.get(name, {}), **terms}
    result["go_plans"] = existing
    result["go_plans_source"] = SOURCE
    result["go_plans_verified_date"] = checked_on
    note = result.get("go_pricing_note")
    if isinstance(note, str) and "Go" in plans["plans"] and "Go Plus" in plans["plans"]:
        a = plans["plans"]["Go"]["usd_per_month"]
        b = plans["plans"]["Go Plus"]["usd_per_month"]
        result["go_pricing_note"] = re.sub(r"Go \$[\d.]+/mo, Go Plus \$[\d.]+/mo",
                                            f"Go ${a:g}/mo, Go Plus ${b:g}/mo", note)
    result["as_of"] = checked_on
    return result
