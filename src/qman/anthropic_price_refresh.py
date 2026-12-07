"""Refresh Anthropic API Standard base-token rates."""
import copy
from datetime import date
from html.parser import HTMLParser
import re

SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"
MAX_BYTES = 2 * 1024 * 1024


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.table = self.row = self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if self.table is not None:
                raise ValueError("nested tables unsupported")
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join(self.cell))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None

    def handle_data(self, data):
        if self.cell is not None and data.strip():
            self.cell.append(data.strip())


def _rate(value):
    match = re.fullmatch(r"\$(\d+(?:\.\d+)?) / MTok(?: (for prompts up to [\d,]+ tokens))?", value)
    if not match:
        raise ValueError("unrecognized Anthropic token rate")
    rate = float(match.group(1))
    if rate > 1000000:
        raise ValueError("rate exceeds bound")
    return rate, match.group(2)


def parse_pricing(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid Anthropic page size")
    parser = _Tables()
    parser.feed(content.decode("utf-8", errors="strict"))
    header = ["Name", "Input", "Output", "5m writes", "1h writes", "Hits and refreshes"]
    tables = [t for t in parser.tables if len(t) >= 2 and t[0] == ["Model", "Base tokens", "Prompt caching"]
              and t[1] == header]
    if len(tables) != 1:
        raise ValueError("base pricing table missing or ambiguous")
    prices = {}
    for values in tables[0][2:]:
        if not values or not values[0].startswith("Claude "):
            continue
        match = re.match(r"^(Claude [A-Za-z]+ \d+(?:\.\d+)?)(?:\s|$)", values[0])
        if not match or len(values) != 6:
            raise ValueError("unknown Anthropic model row")
        name = match.group(1)
        if name in prices:
            raise ValueError("duplicate Anthropic model")
        input_rate, conditions = _rate(values[1])
        output_rate, output_conditions = _rate(values[2])
        cache_rate, cache_conditions = _rate(values[5])
        if output_conditions or cache_conditions:
            raise ValueError("unsupported rate conditions")
        prices[name] = {"input": input_rate, "output": output_rate,
                        "cached": cache_rate, "conditions": conditions}
    if not prices:
        raise ValueError("empty Anthropic pricing")
    return {"source": SOURCE, "prices": prices}


def apply_pricing(cards, prices, *, checked_on):
    date.fromisoformat(checked_on)
    if prices.get("source") != SOURCE:
        raise ValueError("invalid Anthropic price source")
    result = copy.deepcopy(cards)
    matched = 0
    for row in result["models"]:
        if row["provider"].casefold() not in ("claude", "anthropic") or row["route"] != "API":
            continue
        price = prices["prices"].get(row["model"])
        if price is None:
            continue
        row["input_usd_per_million"] = price["input"]
        row["output_usd_per_million"] = price["output"]
        row["cached_input_usd_per_million"] = price["cached"]
        row["price_source"] = SOURCE
        row["price_verified_date"] = checked_on
        if price["conditions"]:
            row["price_conditions"] = price["conditions"]
        else:
            row.pop("price_conditions", None)
        matched += 1
    if matched:
        result["as_of"] = checked_on
    return result
