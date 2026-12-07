"""Refresh OpenCode Go route prices from its published model catalog reference."""
import copy
from datetime import date
import json
import math

from .model_cards import _unique_object

SOURCE = "https://models.dev/api.json"
MAX_BYTES = 12 * 1024 * 1024


def parse_catalog(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid OpenCode catalog size")
    payload = json.loads(content, object_pairs_hook=_unique_object,
                         parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid number")))
    provider = payload.get("opencode-go") if isinstance(payload, dict) else None
    if not isinstance(provider, dict) or provider.get("id") != "opencode-go" or not isinstance(provider.get("models"), dict):
        raise ValueError("OpenCode Go catalog missing")
    models = {}
    for identity, model in provider["models"].items():
        if not isinstance(model, dict) or model.get("id") != identity:
            raise ValueError("invalid OpenCode Go identity")
        cost = model.get("cost")
        if cost is None:
            continue
        if not isinstance(cost, dict):
            raise ValueError("invalid OpenCode Go cost")
        if any(cost.get(k) is None for k in ("input", "output")):
            continue
        for key in ("input", "output", "cache_read"):
            value = cost.get(key)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1000000):
                raise ValueError("invalid OpenCode Go rate")
        raw_tiers = cost.get("tiers", [])
        if not isinstance(raw_tiers, list) or len(raw_tiers) > 100:
            raise ValueError("invalid Go pricing tiers")
        tiers = []
        for tier in raw_tiers:
            if not isinstance(tier, dict) or not isinstance(tier.get("tier"), dict):
                raise ValueError("invalid Go pricing tier")
            spec = tier["tier"]
            threshold = spec.get("size")
            if spec.get("type") != "context" or type(threshold) is not int or not 0 < threshold <= 1000000000:
                raise ValueError("unsupported Go pricing tier")
            for key in ("input", "output", "cache_read"):
                value = tier.get(key)
                if ((key in ("input", "output") and value is None) or
                        (value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                                or not 0 <= value <= 1000000))):
                    raise ValueError("invalid Go tier rate")
            tiers.append({"context_threshold_tokens": threshold, "input_usd_per_million": tier["input"],
                          "output_usd_per_million": tier["output"],
                          "cached_input_usd_per_million": tier.get("cache_read")})
        models[identity] = {"input": cost["input"], "output": cost["output"],
                            "cached": cost.get("cache_read"), "tiers": tiers}
    if not models:
        raise ValueError("OpenCode Go rates missing")
    return {"source": SOURCE, "prices": models}


def apply_pricing(cards, catalog, *, checked_on):
    date.fromisoformat(checked_on)
    if catalog.get("source") != SOURCE:
        raise ValueError("invalid OpenCode Go source")
    result = copy.deepcopy(cards)
    matched = 0
    for row in result["models"]:
        if row["route"] != "OpenCode Go":
            continue
        rate = catalog["prices"].get(row.get("go_id"))
        if rate is None:
            row["price_check_status"] = "not_in_catalog"
            row["price_checked_date"] = checked_on
            for key in ("input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million",
                        "peak_input_usd_per_million", "peak_output_usd_per_million", "peak_cached_read_usd_per_million"):
                if row.get(key) is not None:
                    row["previous_" + key] = row[key]
                    row[key] = None
            continue
        row["input_usd_per_million"] = rate["input"]
        row["output_usd_per_million"] = rate["output"]
        row["cached_input_usd_per_million"] = rate["cached"]
        row["go_price_tiers"] = rate["tiers"]
        if isinstance(row.get("notes"), str):
            row["notes"] = row["notes"].replace(
                "Go rates for <=200k prompt; >200k costs 4/12.",
                "Go context-dependent rates, if any, are shown in the current source.")
            row["notes"] = row["notes"].replace(
                "Go standard rate applies to <=256k prompt; >256k input/output $1.20/$4.80 per MTok",
                "Go context-dependent rates, if any, are shown in the current source")
        row["price_source"] = SOURCE
        row["price_checked_date"] = checked_on
        row["price_verification"] = "third_party_catalog"
        row["price_check_status"] = "listed"
        matched += 1
    if matched:
        result["as_of"] = checked_on
    return result
