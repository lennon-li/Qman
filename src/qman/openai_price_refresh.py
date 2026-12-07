"""Refresh OpenAI Standard API prices and separately scoped promotions."""
import copy
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import json
import math
import re

from .model_cards import RUNTIME_MODEL_ALIASES, normalize_vendor

SOURCE = "https://developers.openai.com/api/docs/pricing"
MAX_BYTES = 2 * 1024 * 1024


class _PricingPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.text = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag != "astro-island" or not attrs.get("opts") or not attrs.get("props"):
            return
        try:
            opts = json.loads(attrs["opts"])
            if opts.get("name") == "TextTokenPricingTables":
                self.tables.append(json.loads(attrs["props"]))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid pricing table metadata") from None

    def handle_data(self, data):
        self.text.append(data)


def _scalar(value):
    if not isinstance(value, list) or len(value) != 2 or value[0] != 0:
        raise ValueError("invalid pricing value")
    return value[1]


def _rows(table):
    raw = table.get("rows")
    if not isinstance(raw, list) or len(raw) != 2 or raw[0] != 1 or not isinstance(raw[1], list):
        raise ValueError("invalid pricing rows")
    result = {}
    for entry in raw[1]:
        if not isinstance(entry, list) or len(entry) != 2 or entry[0] != 1 or not isinstance(entry[1], list):
            raise ValueError("invalid pricing row")
        values = [_scalar(v) for v in entry[1]]
        if len(values) not in (4, 5):
            raise ValueError("unexpected pricing columns")
        name = values[0]
        if isinstance(name, dict):
            name = _scalar(name.get("label"))
        if (not isinstance(name, str) or not name or len(name) > 200 or name in result
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)):
            raise ValueError("invalid or duplicate pricing model")
        numeric = values[1:]
        for n in numeric:
            if n not in (None, "-") and (type(n) not in (int, float) or not math.isfinite(n) or not 0 <= n <= 1000000):
                raise ValueError("invalid numeric price")
        result[name] = {"input": numeric[0], "cached": numeric[1], "output": numeric[-1]}
    return result


def parse_pricing(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid pricing page size")
    parser = _PricingPage()
    parser.feed(content.decode("utf-8", errors="strict"))
    tiers = {}
    unhandled = []
    for table in parser.tables:
        tier = _scalar(table.get("tier"))
        if isinstance(tier, str) and (len(tier) > 100 or any(ord(ch) < 32 or ord(ch) == 127 for ch in tier)):
            raise ValueError("invalid pricing tier")
        if (tier == "standard" or (isinstance(tier, str)
                                   and re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{0,60} (?:promotion|list)", tier))):
            if tier in tiers:
                raise ValueError("ambiguous pricing tier")
            tiers[tier] = _rows(table)
        elif isinstance(tier, str) and "promot" in tier.casefold():
            if len(tier) > 100:
                raise ValueError("invalid promotion tier")
            unhandled.append({"tier": tier, "model_ids": sorted(_rows(table))})
    if not tiers.get("standard"):
        raise ValueError("standard pricing missing")
    promo = None
    if "Ultrafast promotion" in tiers:
        if "Ultrafast list" not in tiers:
            raise ValueError("promotion lacks list price")
        pattern = (r"For (.*?), Ultrafast costs .*? through "
                   r"([A-Z][a-z]+ \d{1,2}, \d{4}), and .*? starting "
                   r"([A-Z][a-z]+ \d{1,2}, \d{4}) \(Pacific time\)")
        matches = re.findall(pattern, " ".join(parser.text))
        if len(matches) != 1:
            raise ValueError("promotion dates ambiguous")
        models, until, start = matches[0]
        end_date = datetime.strptime(until, "%B %d, %Y").date()
        if datetime.strptime(start, "%B %d, %Y").date() != end_date + timedelta(days=1):
            raise ValueError("promotion date transition invalid")
        named = re.sub(r"[^a-z0-9]", "", models.casefold())
        promos = tiers["Ultrafast promotion"]
        if any(re.sub(r"[^a-z0-9]", "", model.casefold()) not in named
               or model not in tiers["Ultrafast list"] for model in promos):
            raise ValueError("promotion model scope ambiguous")
        promo = {"end_date": end_date.isoformat(), "models": promos}
    generic_offers = []
    generic_lists = {tier[:-5]: rows for tier, rows in tiers.items()
                     if tier.endswith(" list") and tier != "Ultrafast list"}
    for tier, rows in tiers.items():
        if not tier.endswith(" promotion") or tier == "Ultrafast promotion":
            continue
        mode = tier[:-10]
        pattern = (r"For (.{1,250}?), " + re.escape(mode) + r" costs .*? through "
                   r"([A-Z][a-z]+ \d{1,2}, \d{4}), and .*? starting "
                   r"([A-Z][a-z]+ \d{1,2}, \d{4}) \(Pacific time\)")
        matches = re.findall(pattern, " ".join(parser.text))
        try:
            if len(matches) != 1 or mode not in generic_lists:
                raise ValueError("promotion terms unavailable")
            names, until, start = matches[0]
            end_date = datetime.strptime(until, "%B %d, %Y").date()
            if datetime.strptime(start, "%B %d, %Y").date() != end_date + timedelta(days=1):
                raise ValueError("promotion transition invalid")
            named = re.sub(r"[^a-z0-9]", "", names.casefold())
            if any(re.sub(r"[^a-z0-9]", "", model.casefold()) not in named
                   or model not in generic_lists[mode] for model in rows):
                raise ValueError("promotion scope ambiguous")
            generic_offers.append({"mode": mode, "end_date": end_date.isoformat(), "models": rows})
        except ValueError:
            unhandled.append({"tier": tier, "model_ids": sorted(rows)})
    return {"source": SOURCE, "standard": tiers["standard"], "ultrafast_promotion": promo,
            "ultrafast_list": tiers.get("Ultrafast list", {}), "unhandled_promotions": unhandled,
            "generic_offers": generic_offers, "generic_lists": generic_lists}


def apply_pricing(cards, prices, *, checked_on):
    today = date.fromisoformat(checked_on)
    if prices.get("source") != SOURCE:
        raise ValueError("invalid pricing source")
    result = copy.deepcopy(cards)
    aliases = dict(RUNTIME_MODEL_ALIASES)
    aliases.update({alias: (target["provider"], target["model"])
                    for alias, target in result.get("runtime_selector_aliases", {}).items()})
    for row in result["models"]:
        if normalize_vendor(row["provider"]) != "openai" or row["route"] != "API":
            continue
        names = [alias for alias, target in aliases.items()
                 if normalize_vendor(target[0]) == "openai" and target[1] == row["model"]
                 and alias in prices["standard"]]
        if len(names) != 1:
            continue
        model = names[0]
        rate = prices["standard"][model]
        if any(type(rate[k]) not in (int, float) for k in ("input", "output")):
            continue
        row["input_usd_per_million"] = rate["input"]
        row["output_usd_per_million"] = rate["output"]
        row["cached_input_usd_per_million"] = rate["cached"] if type(rate["cached"]) in (int, float) else None
        row["price_source"] = SOURCE
        row["price_verified_date"] = checked_on
        existing = row.get("promotions", [])
        if not isinstance(existing, list):
            raise ValueError("invalid existing promotions")
        promo = prices.get("ultrafast_promotion")
        kept = [p for p in existing if not (isinstance(p, dict) and p.get("source") == SOURCE
                and p.get("mode") == "Ultrafast" and (
                    (p.get("end_date") and date.fromisoformat(p["end_date"]) < today)
                    or (model in prices.get("ultrafast_list", {}) and
                        (promo is not None or not prices.get("unhandled_promotions"))))) ]
        if promo and model in promo["models"] and date.fromisoformat(promo["end_date"]) >= today:
            offer = promo["models"][model]
            if any(type(offer[k]) not in (int, float) for k in ("input", "output")):
                raise ValueError("promotion prices unavailable")
            kept.append({"mode": "Ultrafast", "source": SOURCE, "end_date": promo["end_date"],
                         "expiry_timezone": "America/Los_Angeles", "input_usd_per_million": offer["input"],
                         "output_usd_per_million": offer["output"]})
        ambiguous = {item["tier"][:-10] for item in prices.get("unhandled_promotions", [])
                     if item["tier"].endswith(" promotion")}
        lists = prices.get("generic_lists", {})
        recognized = {item["mode"] for item in prices.get("generic_offers", []) if model in item["models"]}
        any_unhandled = bool(prices.get("unhandled_promotions"))
        kept = [p for p in kept if not (isinstance(p, dict) and p.get("source") == SOURCE
                and p.get("mode") in lists and p.get("mode") not in ambiguous
                and model in lists[p["mode"]] and (not any_unhandled or p.get("mode") in recognized))]
        for generic in prices.get("generic_offers", []):
            if model not in generic["models"] or date.fromisoformat(generic["end_date"]) < today:
                continue
            offer = generic["models"][model]
            if any(type(offer[k]) not in (int, float) for k in ("input", "output")):
                raise ValueError("promotion prices unavailable")
            kept.append({"mode": generic["mode"], "source": SOURCE, "end_date": generic["end_date"],
                         "expiry_timezone": "America/Los_Angeles", "input_usd_per_million": offer["input"],
                         "output_usd_per_million": offer["output"]})
        if kept or "promotions" in row:
            row["promotions"] = kept
    result["as_of"] = checked_on
    return result
