"""Refresh published OpenCode Go per-model allowance references."""
import copy
from datetime import date
from html.parser import HTMLParser
import re

from .anthropic_price_refresh import _Tables

SOURCE = "https://opencode.ai/console/go"
MAX_BYTES = 2 * 1024 * 1024


class _ModelRows(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.identity = None
        self.text = []
        self.cells = []
        self.cell = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if tag == "tr" and data.get("data-layer") == "model-row":
            if self.identity is not None:
                raise ValueError("nested Go model row")
            self.identity = data.get("data-model")
            if not isinstance(self.identity, str) or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,199}", self.identity):
                raise ValueError("invalid Go model ID")
            self.text = []
            self.cells = []
        elif tag == "td" and self.identity is not None:
            self.cell = []

    def handle_data(self, data):
        if self.identity is not None and data.strip():
            self.text.append(" ".join(data.split()))
            if self.cell is not None:
                self.cell.append(" ".join(data.split()))

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.cells.append(" ".join(self.cell))
            self.cell = None
        elif tag == "tr" and self.identity is not None:
            if not self.cells:
                raise ValueError("missing Go allowance cells")
            self.rows.append((self.identity, " ".join(self.text), self.cells[-1]))
            self.identity = None


def parse_allowances(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid Go allowance page size")
    text = content.decode("utf-8", errors="strict")
    tables = _Tables()
    tables.feed(text)
    header = ["Model", "Relative request allowances", "Est. requests / 5 hr", "Monthly limit"]
    matched_tables = [table for table in tables.tables if table and table[0] == header]
    if len(matched_tables) != 1:
        raise ValueError("Go allowance table missing or ambiguous")
    rows = _ModelRows()
    rows.feed(text)
    visible_rows = [row for row in matched_tables[0][1:] if len(row) == 4 and row[0]]
    if len(rows.rows) != len(visible_rows):
        raise ValueError("Go allowance rows incomplete")
    result = {}
    pattern = re.compile(r"Go:\s*(\$\d+(?:\.\d+)?|∞);\s*Go Plus:\s*(\$\d+(?:\.\d+)?|∞)")
    for identity, line, monthly in rows.rows:
        matches = pattern.findall(monthly)
        if identity in result or len(matches) != 1:
            raise ValueError("invalid or duplicate Go allowance")
        go, plus = matches[0]
        if (go == "∞") != (plus == "∞"):
            raise ValueError("inconsistent free Go allowance")
        if go == "∞":
            result[identity] = {"free": True, "limited_time": "limited time" in line.casefold(),
                                "limited_regions": "limited regions" in line.casefold()}
        else:
            a, b = float(go[1:]), float(plus[1:])
            if not 0 <= a <= 1000000 or not 0 <= b <= 1000000:
                raise ValueError("Go allowance out of bounds")
            result[identity] = {"free": False, "go": a, "go_plus": b}
    if not result:
        raise ValueError("empty Go allowance table")
    return {"source": SOURCE, "models": result}


def apply_allowances(cards, allowances, *, checked_on):
    date.fromisoformat(checked_on)
    if allowances.get("source") != SOURCE:
        raise ValueError("invalid Go allowance source")
    result = copy.deepcopy(cards)
    touched = False
    for row in result["models"]:
        if row.get("route") != "OpenCode Go":
            continue
        item = allowances["models"].get(row.get("go_id"))
        row["go_allowance_checked_date"] = checked_on
        row["go_allowance_source"] = SOURCE
        if item is None:
            row["go_allowance_status"] = "not_in_current_catalog"
            existing = row.get("promotions", [])
            if not isinstance(existing, list):
                raise ValueError("invalid existing promotions")
            withdrawn = [p for p in existing if isinstance(p, dict) and p.get("source") == SOURCE
                         and p.get("mode") == "OpenCode Go limited-time free"]
            if withdrawn:
                row["previous_go_promotions"] = withdrawn
                row["promotions"] = [p for p in existing if p not in withdrawn]
            if row.get("go_free_promo_card") is True:
                for key in ("input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million"):
                    if row.get(key) is not None:
                        row["previous_" + key] = row[key]
                        row[key] = None
                row["price_check_status"] = "allowance_not_listed"
                row["price_checked_date"] = checked_on
            for key in ("go_monthly_limit_usd", "go_plus_monthly_limit_usd", "go_teams_monthly_limit_usd"):
                if row.get(key) is not None:
                    row["previous_" + key] = row[key]
                    row[key] = None
            touched = True
            continue
        row["go_allowance_status"] = "listed"
        if item["free"]:
            row["go_monthly_limit_usd"] = None
            row["go_plus_monthly_limit_usd"] = None
            row["go_teams_monthly_limit_usd"] = None
        else:
            row["go_monthly_limit_usd"] = item["go"]
            row["go_plus_monthly_limit_usd"] = item["go_plus"]
            if (row.get("go_free_promo_card") is True and row.get("input_usd_per_million") == 0
                    and row.get("output_usd_per_million") == 0):
                for key in ("input_usd_per_million", "output_usd_per_million", "cached_input_usd_per_million"):
                    if row.get(key) is not None:
                        row["previous_" + key] = row[key]
                        row[key] = None
                row["price_check_status"] = "conflicting_free_rate"
                row["price_checked_date"] = checked_on
            plan = result.get("go_plans", {}).get("Go Teams", {})
            bonus = plan.get("additional_model_allowance_usd") if isinstance(plan, dict) else None
            if result.get("go_plans_verified_date") == checked_on and type(bonus) in (int, float) and 0 <= bonus <= 1000000:
                row["go_teams_monthly_limit_usd"] = item["go"] + bonus
            elif row.get("go_teams_monthly_limit_usd") is not None:
                row["previous_go_teams_monthly_limit_usd"] = row["go_teams_monthly_limit_usd"]
                row["go_teams_monthly_limit_usd"] = None
        existing = row.get("promotions", [])
        if not isinstance(existing, list):
            raise ValueError("invalid existing promotions")
        kept = [p for p in existing if not (isinstance(p, dict) and p.get("source") == SOURCE
                and p.get("mode") == "OpenCode Go limited-time free")]
        if item["free"] and item["limited_time"]:
            kept.append({"mode": "OpenCode Go limited-time free", "source": SOURCE,
                         "eligibility": "Limited time; regions restricted" if item["limited_regions"] else "Limited time",
                         "input_usd_per_million": 0, "output_usd_per_million": 0})
        if kept or "promotions" in row:
            row["promotions"] = kept
        touched = True
    if touched:
        result["as_of"] = checked_on
    return result
