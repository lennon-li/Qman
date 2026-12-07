"""Refresh Vertex global Standard prices and separately identified credits."""
import copy
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
import re

from .anthropic_price_refresh import _Tables

SOURCE = "https://cloud.google.com/vertex-ai/generative-ai/pricing"
FETCH_URL = "https://cloud.google.com/model-garden/pricing"
MAX_BYTES = 4 * 1024 * 1024
_MODELS = ("Gemini 4 Neon", "Gemini 4 Hydrogen", "Gemini 4 Carbon", "Gemini 4 Argon",
           "Gemini 3.8 Flash")
_HEADER4 = ["Model", "Type", "Region", "Price (/1M tokens)",
            "Price (/1M tokens) * Cache read", "Price (/1M tokens) Cache write"]
_HEADER3 = ["Model", "Type", "Region", "Price (/1M tokens) <= 200K input tokens",
            "Price (/1M tokens) > 200K input tokens", "Price (/1M tokens) <= 200K cached input tokens",
            "Price (/1M tokens) > 200K cached input tokens"]


class _Tabs(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.standard = set()
        self.panels = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "button" and attrs.get("role") == "tab" and attrs.get("track-metadata-eventdetail") == "Standard Model":
            self.standard.add(attrs.get("id"))
        if tag == "div" and attrs.get("role") == "tabpanel":
            self.panels.append((self.getpos(), attrs.get("aria-labelledby")))


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(" ".join(data.split()))


def _provisioned_credit(text):
    parser = _VisibleText()
    parser.feed(text)
    result = {}
    heading = re.compile(r"^(\d+)% Promotional Credits on .+ Provisioned Throughput Usage$")
    period = re.compile(r"(?i)effective ([A-Z][a-z]+ \d{1,2}, \d{4}) through ([A-Z][a-z]+ \d{1,2}, \d{4}) "
                        r"for (.*?)(?=,?\s+and effective [A-Z]|,\s+Google Cloud|$)")
    for index, item in enumerate(parser.parts):
        match = heading.fullmatch(item)
        if not match:
            continue
        percent = int(match.group(1))
        if not 0 < percent <= 100:
            raise ValueError("Vertex provisioned credit percentage invalid")
        following = " ".join(parser.parts[index + 1:index + 6])
        if f"credit equal to {percent}% of net eligible Provisioned Throughput spending" not in following:
            raise ValueError("Vertex provisioned credit terms ambiguous")
        periods = period.findall(following)
        if not periods:
            raise ValueError("Vertex provisioned credit dates unavailable")
        for start, end, models in periods:
            start, end = _date(start), _date(end)
            if end < start:
                raise ValueError("Vertex provisioned credit dates invalid")
            for model in _MODELS:
                if re.search(re.escape(model) + r"(?=\s*(?:,|and|\(|$))", models):
                    if model in result:
                        raise ValueError("duplicate Vertex provisioned credit")
                    result[model] = {"start_date": start.isoformat(), "end_date": end.isoformat(),
                                     "credit_back_percent": percent}
    return result


def _dollar(text):
    match = re.fullmatch(r"\$(\d+(?:\.\d+)?)(?: \*+)?", text)
    if not match or float(match.group(1)) > 1000000:
        raise ValueError("unrecognized Vertex price")
    return float(match.group(1))


def _date(value):
    return datetime.strptime(value, "%B %d, %Y").date()


def parse_pricing(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid Vertex page size")
    text = content.decode("utf-8", errors="strict")
    tabs = _Tabs()
    tabs.feed(text)
    # Map the tab panel's authoritative selected label to its first pricing table.
    panels = list(re.finditer(r'<div\s+role="tabpanel"\s+aria-labelledby="([^"]+)"[^>]*>', text))
    tables = []
    for index, panel in enumerate(panels):
        if panel.group(1) not in tabs.standard:
            continue
        end = panels[index + 1].start() if index + 1 < len(panels) else len(text)
        start_table = text.find("<table", panel.end(), end)
        end_table = text.find("</table>", start_table, end) if start_table >= 0 else -1
        if start_table < 0 or end_table < 0:
            continue
        parser = _Tables()
        parser.feed(text[start_table:end_table + len("</table>")])
        if len(parser.tables) == 1 and parser.tables[0] and parser.tables[0][0] in (_HEADER4, _HEADER3):
            tables.append(parser.tables[0])
    if not tables:
        raise ValueError("Vertex Standard pricing tables unavailable")
    prices = {}
    for table in tables:
        header = table[0]
        for idx, row in enumerate(table[1:], 1):
            if len(row) != len(header) or row[1] != "Input (text, image, video, audio)" or row[2] != "Global":
                continue
            model = next((name for name in _MODELS if row[0] == name or row[0].startswith(name + "*")
                          or row[0].startswith(name + " (Starting ") or row[0].startswith(name + " Starting ")), None)
            if model is None:
                continue
            output_rows = []
            for following in table[idx + 1:]:
                if following and following[0]:
                    break
                if len(following) == len(header) and following[1] == "Text output (response and reasoning)" and following[2] == "Global":
                    output_rows.append(following)
            if len(output_rows) != 1:
                raise ValueError("ambiguous Vertex output price")
            entry = {"input": _dollar(row[3]), "output": _dollar(output_rows[0][3]),
                     "cached": _dollar(row[4] if header == _HEADER4 else row[5])}
            through = re.search(r"\* through ([A-Z][a-z]+ \d{1,2}, \d{4})", row[0])
            starting = re.search(r"Starting ([A-Z][a-z]+ \d{1,2}, \d{4})", row[0])
            kind = "promotion" if through else "regular"
            entry["date"] = _date(through.group(1) if through else starting.group(1)).isoformat() if (through or starting) else None
            bucket = prices.setdefault(model, {})
            if kind in bucket:
                raise ValueError("duplicate Vertex price")
            bucket[kind] = entry
    if not prices:
        raise ValueError("no supported Vertex prices")
    for price in prices.values():
        if "promotion" not in price:
            continue
        if "Promotional pricing provided through 50% credits back on net spend" not in text:
            raise ValueError("Vertex promotion terms unavailable")
        promo, regular = price["promotion"], price.get("regular")
        if (regular is None or not regular["date"]
                or _date_from_iso(regular["date"]) != _date_from_iso(promo["date"]) + timedelta(days=1)
                or any(abs(promo[k] * 2 - regular[k]) > 1e-8 for k in ("input", "output", "cached"))):
            raise ValueError("Vertex promotion terms inconsistent")
    return {"source": SOURCE, "prices": prices, "provisioned_credits": _provisioned_credit(text)}


def _date_from_iso(value):
    return date.fromisoformat(value)


def apply_pricing(cards, prices, *, checked_on):
    today = _date_from_iso(checked_on)
    if prices.get("source") != SOURCE:
        raise ValueError("invalid Vertex price source")
    result = copy.deepcopy(cards)
    matched = 0
    for row in result["models"]:
        if (row["provider"].casefold() not in ("gemini", "google") or row["route"] != "API"
                or not (str(row.get("price_source", "")).startswith(SOURCE)
                        or row.get("price_source") == FETCH_URL)):
            continue
        entry = prices["prices"].get(row["model"], {})
        regular = entry.get("regular")
        promo = entry.get("promotion")
        provisioned = prices.get("provisioned_credits", {}).get(row["model"])
        usable = bool(regular and (not regular["date"] or _date_from_iso(regular["date"]) <= today or promo))
        if not usable and not provisioned:
            continue
        if usable:
            row["input_usd_per_million"] = regular["input"]
            row["output_usd_per_million"] = regular["output"]
            row["cached_input_usd_per_million"] = regular["cached"]
            row["price_source"] = SOURCE
            row["price_verified_date"] = checked_on
        existing = row.get("promotions", [])
        if not isinstance(existing, list):
            raise ValueError("invalid existing promotions")
        regular_current = bool(usable and (not regular["date"] or _date_from_iso(regular["date"]) <= today))
        kept = [p for p in existing if not (isinstance(p, dict) and p.get("source") == SOURCE
                and p.get("mode") == "Vertex Standard credit back" and
                ((p.get("end_date") and _date_from_iso(p["end_date"]) < today)
                 or promo is not None or regular_current))]
        if promo and _date_from_iso(promo["date"]) >= today:
            kept.append({"mode": "Vertex Standard credit back", "source": SOURCE,
                         "end_date": promo["date"], "expiry_timezone": "not specified",
                         "credit_back_percent": 50,
                         "effective_input_usd_per_million": promo["input"],
                         "effective_output_usd_per_million": promo["output"]})
            if isinstance(row.get("notes"), str):
                outdated = ("The Vertex catalogue shows no promotion. Google's public Cloud pricing page "
                            "advertises introductory pricing, and any billing-time promotional discount on Vertex is unverified.")
                row["notes"] = row["notes"].replace(outdated, "Vertex credit-back promotion terms are recorded separately.")
        if provisioned:
            kept = [p for p in kept if not (isinstance(p, dict) and p.get("source") == SOURCE
                    and p.get("mode") == "Vertex Provisioned Throughput credit back")]
            if _date_from_iso(provisioned["start_date"]) <= today <= _date_from_iso(provisioned["end_date"]):
                kept.append({"mode": "Vertex Provisioned Throughput credit back", "source": SOURCE,
                             "start_date": provisioned["start_date"], "end_date": provisioned["end_date"],
                             "expiry_timezone": "not specified", "credit_back_percent": provisioned["credit_back_percent"],
                             "eligibility": f"{provisioned['credit_back_percent']}% credit on net eligible Provisioned Throughput spending; exclusions apply"})
        if kept or "promotions" in row:
            row["promotions"] = kept
        matched += 1
    if matched:
        result["as_of"] = checked_on
    return result
