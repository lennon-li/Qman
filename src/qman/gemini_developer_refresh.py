"""Refresh Gemini Developer API standard prices and promotions."""
import copy
from datetime import date, datetime, timedelta
import re

SOURCE = "https://aistudio.google.com/docs/pricing"
FETCH_URL = "https://aistudio.google.com/docs/pricing.md"
MAX_BYTES = 2 * 1024 * 1024
_MODELS = {"gemini-3.1-pro-preview": "Gemini 3.1 Pro Preview", "gemini-4-argon": "Gemini 4 Argon",
           "gemini-4-carbon": "Gemini 4 Carbon", "gemini-3.8-flash": "Gemini 3.8 Flash"}


def _prices(table, label):
    pattern = (r"(?m)^\s*\* " + re.escape(label) + r"\s*\n\s*\* [^\n]*\n\s*\* "
               r"([\s\S]*?)(?=\n\s*---|\n\s*\{% /table %\})")
    matches = re.findall(pattern, table)
    if len(matches) != 1:
        raise ValueError("developer API price field missing or ambiguous")
    value = matches[0]
    numbers = re.findall(r"\$(\d+(?:\.\d+)?)", value)
    if not numbers or any(float(x) > 1000000 for x in numbers):
        raise ValueError("developer API price invalid")
    dated = re.search(r"\$(\d+(?:\.\d+)?) through ([A-Z][a-z]+ \d{1,2}, \d{4})\.\s*"
                      r"\$(\d+(?:\.\d+)?) starting ([A-Z][a-z]+ \d{1,2}, \d{4})", value)
    if dated:
        end = datetime.strptime(dated.group(2), "%B %d, %Y").date()
        start = datetime.strptime(dated.group(4), "%B %d, %Y").date()
        if start != end + timedelta(days=1):
            raise ValueError("developer API promotion dates inconsistent")
        return {"regular": float(dated.group(3)), "promotion": float(dated.group(1)), "end_date": end.isoformat()}
    if "through" in value or "starting" in value:
        raise ValueError("unrecognized dated developer API rate")
    threshold = re.search(r"prompts <= [\d,]+k? tokens", value)
    return {"regular": float(numbers[0]), "conditions": threshold.group(0) if threshold else None}


def parse_pricing(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid Gemini Developer API pricing size")
    text = content.decode("utf-8", errors="strict")
    sections = re.split(r"(?m)^## ", text)
    prices = {}
    for section in sections:
        heading = re.match(r'([^\n]+?)\s+\{% id="([^"]+)" %\}', section)
        if not heading or heading.group(2) not in _MODELS:
            continue
        slug = heading.group(2)
        if _MODELS[slug] in prices or heading.group(1).strip() != _MODELS[slug]:
            raise ValueError("duplicate or mismatched Gemini model")
        standard = re.findall(r'\{% tab title="Standard" %\}([\s\S]*?)\{% /tab %\}', section)
        if len(standard) != 1 or "Paid Tier, per 1M tokens in USD" not in standard[0]:
            raise ValueError("Gemini Standard pricing missing")
        inp = _prices(standard[0], "Input price")
        out = _prices(standard[0], "Output price (including thinking tokens)")
        if inp.get("end_date") != out.get("end_date"):
            raise ValueError("Gemini promotion end dates inconsistent")
        prices[_MODELS[slug]] = {"input": inp, "output": out}
    if not prices:
        raise ValueError("Gemini Developer API pricing unavailable")
    return {"source": SOURCE, "prices": prices}


def apply_pricing(cards, prices, *, checked_on):
    today = date.fromisoformat(checked_on)
    if prices.get("source") != SOURCE:
        raise ValueError("invalid Gemini Developer API source")
    result = copy.deepcopy(cards)
    changed = False
    for row in result["models"]:
        if row["provider"].casefold() not in ("google", "gemini") or row["route"] != "API":
            continue
        entry = prices["prices"].get(row["model"])
        if entry is None:
            continue
        inp, out = entry["input"], entry["output"]
        if str(row.get("price_source", "")).startswith(("https://ai.google.dev/", SOURCE)):
            active = inp.get("end_date") and date.fromisoformat(inp["end_date"]) >= today
            row["input_usd_per_million"] = inp["promotion"] if active else inp["regular"]
            row["output_usd_per_million"] = out["promotion"] if active else out["regular"]
            row["price_source"] = SOURCE
            row["price_verified_date"] = checked_on
            if inp.get("conditions"):
                row["price_conditions"] = inp["conditions"]
            else:
                row.pop("price_conditions", None)
            changed = True
        existing = row.get("promotions", [])
        if not isinstance(existing, list):
            raise ValueError("invalid existing promotions")
        end = inp.get("end_date")
        retained = [p for p in existing if not (isinstance(p, dict) and p.get("source") == SOURCE
                    and p.get("mode") == "Gemini Developer API Standard")]
        if end and date.fromisoformat(end) >= today:
            retained.append({"mode": "Gemini Developer API Standard", "source": SOURCE,
                             "end_date": end, "expiry_timezone": "not specified",
                             "input_usd_per_million": inp["promotion"], "output_usd_per_million": out["promotion"]})
        if retained != existing or "promotions" in row:
            row["promotions"] = retained
            changed = changed or retained != existing
    if changed:
        result["as_of"] = checked_on
    return result
