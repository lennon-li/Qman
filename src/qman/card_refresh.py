"""Scheduled model-card evidence refresh."""
import argparse
import copy
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler
from zoneinfo import ZoneInfo

from . import (anthropic_price_refresh, benchmark_refresh, gemini_developer_refresh,
               openai_price_refresh, vertex_price_refresh, opencode_go_refresh, opencode_plan_refresh,
               opencode_allowance_refresh)
from .card_store import update_file
from .catalog_refresh import _NoRedirect
from pathlib import Path
from .model_cards import load_model_cards


class BenchmarkRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not re.fullmatch(r"https://artificialanalysis\.ai/models/[a-z0-9-]{1,200}", newurl):
            raise ValueError("benchmark redirect forbidden")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def refresh_cards(path, contents, *, checked_on):
    """Apply each validated source; a failure never replaces last-good values."""
    date.fromisoformat(checked_on)
    adapters = {
        "benchmark": (benchmark_refresh.parse_listing, benchmark_refresh.apply_listing),
        "openai": (openai_price_refresh.parse_pricing, openai_price_refresh.apply_pricing),
        "anthropic": (anthropic_price_refresh.parse_pricing, anthropic_price_refresh.apply_pricing),
        "vertex": (vertex_price_refresh.parse_pricing, vertex_price_refresh.apply_pricing),
        "opencode_go": (opencode_go_refresh.parse_catalog, opencode_go_refresh.apply_pricing),
        "gemini_developer_api": (gemini_developer_refresh.parse_pricing, gemini_developer_refresh.apply_pricing),
        "opencode_plans": (opencode_plan_refresh.parse_plans, opencode_plan_refresh.apply_plans),
        "opencode_allowances": (opencode_allowance_refresh.parse_allowances, opencode_allowance_refresh.apply_allowances),
    }
    parsed = {}
    statuses = {}
    for name, (parse, _) in adapters.items():
        content = contents.get(name)
        if content is None:
            statuses[name] = "not_collected"
            continue
        try:
            parsed[name] = parse(content)
        except (ValueError, TypeError, UnicodeError, RecursionError):
            statuses[name] = "invalid_source"

    if "benchmark" in parsed:
        checks = contents.get("benchmark_page_checks", {})
        if isinstance(checks, dict):
            parsed["benchmark"]["checks"] = {slug: status for slug, status in checks.items()
                                                if isinstance(slug, str) and re.fullmatch(r"[a-z0-9-]{1,200}", slug)
                                                and status in ("not_found", "fetch_failed", "fetched")}
        for slug, content in contents.get("benchmark_pages", {}).items():
            if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9-]{1,200}", slug):
                continue
            try:
                final_url = None
                if isinstance(content, tuple) and len(content) == 2:
                    content, final_url = content
                page = benchmark_refresh.parse_listing(content)
                if page["version"] != parsed["benchmark"]["version"]:
                    continue
                if slug in page["records"]:
                    parsed["benchmark"]["records"].setdefault(slug, page["records"][slug])
                elif isinstance(final_url, str) and re.fullmatch(
                        re.escape(benchmark_refresh.SOURCE + "/" + slug) + r"-\d{4,8}", final_url):
                    canonical = final_url.rsplit("/", 1)[-1]
                    if canonical in page["records"]:
                        item = dict(page["records"][canonical], canonical_slug=canonical)
                        parsed["benchmark"]["records"].setdefault(slug, item)
            except (ValueError, TypeError, UnicodeError, RecursionError):
                continue

    def update(cards):
        cards = copy.deepcopy(cards)
        expired = 0
        today = date.fromisoformat(checked_on)
        for row in cards["models"]:
            promotions = row.get("promotions")
            if not isinstance(promotions, list):
                continue
            kept = []
            for promotion in promotions:
                if (isinstance(promotion, dict) and promotion.get("end_date")
                        and promotion.get("expiry_timezone") in ("America/Los_Angeles", "not specified")
                        and date.fromisoformat(promotion["end_date"]) < today):
                    expired += 1
                else:
                    kept.append(promotion)
            if len(kept) != len(promotions):
                row["promotions"] = kept
        if expired:
            cards["as_of"] = checked_on
        # An exact Go ID, a limited-time free allowance, and a zero price from
        # the separate Go catalog are sufficient to add a route-scoped card.
        # Do not infer the model creator or benchmark from its name.
        if "opencode_allowances" in parsed and "opencode_go" in parsed:
            represented = {r.get("go_id") for r in cards["models"] if r.get("route") == "OpenCode Go"}
            for identity, offer in parsed["opencode_allowances"]["models"].items():
                rate = parsed["opencode_go"]["prices"].get(identity)
                if (identity not in represented and offer["free"] and offer["limited_time"] and rate
                        and rate["input"] == 0 and rate["output"] == 0):
                    cards["models"].append({"provider": "OpenCode", "model": identity, "route": "OpenCode Go",
                                            "go_id": identity, "benchmark_status": "not_checked", "go_free_promo_card": True,
                                            "notes": "Route provider shown; underlying model creator and benchmark not verified."})
        for name, (_, apply) in adapters.items():
            if name not in parsed:
                continue
            try:
                cards = apply(cards, parsed[name], checked_on=checked_on)
                statuses[name] = "updated"
            except (ValueError, TypeError, KeyError):
                statuses[name] = "invalid_source"
        rows = cards["models"]
        candidates = [{"source": "openai", **candidate}
                      for candidate in parsed.get("openai", {}).get("unhandled_promotions", [])]
        if statuses.get("opencode_allowances") == "updated":
            represented = {r.get("go_id") for r in rows if r.get("route") == "OpenCode Go"}
            for restricted in (False, True):
                ids = sorted(identity for identity, offer in parsed["opencode_allowances"]["models"].items()
                             if identity not in represented and offer["free"] and offer["limited_time"]
                             and offer["limited_regions"] == restricted)
                if ids:
                    tier = "Limited-time free" + ("; limited regions" if restricted else "")
                    candidates.append({"source": "opencode_allowances", "tier": tier, "model_ids": ids})
        return cards, {"sources": dict(statuses), "checked_on": checked_on,
                       "promotion_candidates": candidates,
                       "expired_promotions_removed": expired,
                       "coverage": {"total_rows": len(rows),
                                    "performance_verified_rows": sum(r.get("performance_status") == "verified"
                                                                     and r.get("performance_checked_date") == checked_on for r in rows),
                                    "benchmark_verified_rows": sum(r.get("benchmark_status") == "verified"
                                                                   and r.get("benchmark_date") == checked_on for r in rows),
                                    "benchmark_unavailable_rows": sum(r.get("benchmark_status") == "score_unavailable"
                                                                      and r.get("benchmark_checked_date") == checked_on for r in rows),
                                    "benchmark_not_listed_rows": sum(r.get("benchmark_status") == "source_not_listed"
                                                                     and r.get("benchmark_checked_date") == checked_on for r in rows),
                                    "benchmark_source_unavailable_rows": sum(r.get("benchmark_status") == "source_unavailable"
                                                                             and r.get("benchmark_checked_date") == checked_on for r in rows),
                                    "price_checked_rows": sum((r.get("price_verified_date") == checked_on
                                                               or r.get("price_checked_date") == checked_on)
                                                              and r.get("price_check_status") not in ("not_in_catalog", "conflicting_free_rate", "allowance_not_listed") for r in rows),
                                    "price_unavailable_rows": sum(r.get("price_check_status") == "not_in_catalog"
                                                                  and r.get("price_checked_date") == checked_on for r in rows),
                                    "go_allowance_total_rows": sum(r.get("route") == "OpenCode Go" for r in rows),
                                    "go_allowance_listed_rows": sum(r.get("go_allowance_status") == "listed"
                                                                     and r.get("go_allowance_checked_date") == checked_on for r in rows),
                                    "go_allowance_unavailable_rows": sum(r.get("go_allowance_status") == "not_in_current_catalog"
                                                                          and r.get("go_allowance_checked_date") == checked_on for r in rows)}}

    return update_file(path, update)


def fetch_source(url):
    """Fetch only fixed public sources, without sending credentials."""
    limits = {benchmark_refresh.SOURCE: benchmark_refresh.MAX_BYTES,
              openai_price_refresh.SOURCE: openai_price_refresh.MAX_BYTES,
              anthropic_price_refresh.SOURCE: anthropic_price_refresh.MAX_BYTES,
              vertex_price_refresh.FETCH_URL: vertex_price_refresh.MAX_BYTES,
              opencode_go_refresh.SOURCE: opencode_go_refresh.MAX_BYTES,
              gemini_developer_refresh.FETCH_URL: gemini_developer_refresh.MAX_BYTES,
              opencode_plan_refresh.SOURCE: opencode_plan_refresh.MAX_BYTES,
              opencode_allowance_refresh.SOURCE: opencode_allowance_refresh.MAX_BYTES}
    is_model_page = re.fullmatch(r"https://artificialanalysis\.ai/models/[a-z0-9-]{1,200}", url)
    if is_model_page:
        limits[url] = benchmark_refresh.MAX_BYTES
    if url not in limits:
        raise ValueError("unsupported refresh URL")
    request = Request(url, headers={"User-Agent": "Qman-card-refresh/1.0", "Accept": "application/json,text/html"})
    redirects = BenchmarkRedirectHandler() if is_model_page else _NoRedirect()
    with build_opener(HTTPSHandler(), redirects).open(request, timeout=30) as response:
        if response.status != 200:
            raise ValueError("source unavailable")
        content = response.read(limits[url] + 1)
        final_url = response.geturl()
    if not 0 < len(content) <= limits[url]:
        raise ValueError("invalid source size")
    return (content, final_url) if is_model_page else content


def run_refresh(path, *, fetch=fetch_source, checked_on=None):
    # Promotion expiry is expressed in Pacific local calendar days.
    checked_on = checked_on or datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    contents = {}
    failures = set()
    for name, url in (("benchmark", benchmark_refresh.SOURCE), ("openai", openai_price_refresh.SOURCE),
                      ("anthropic", anthropic_price_refresh.SOURCE), ("vertex", vertex_price_refresh.FETCH_URL),
                      ("opencode_go", opencode_go_refresh.SOURCE),
                      ("gemini_developer_api", gemini_developer_refresh.FETCH_URL),
                      ("opencode_plans", opencode_plan_refresh.SOURCE),
                      ("opencode_allowances", opencode_allowance_refresh.SOURCE)):
        try:
            contents[name] = fetch(url)
        except (OSError, ValueError, HTTPError, URLError):
            failures.add(name)
    if "benchmark" in contents:
        try:
            listing = benchmark_refresh.parse_listing(contents["benchmark"])
            cards = load_model_cards(path)
            prefix = benchmark_refresh.SOURCE + "/"
            slugs = {row["benchmark_source"][len(prefix):] for row in cards["models"]
                     if isinstance(row.get("benchmark_source"), str)
                     and row["benchmark_source"].startswith(prefix)
                     and re.fullmatch(r"[a-z0-9-]{1,200}", row["benchmark_source"][len(prefix):])}
            for row in cards["models"]:
                slugs.update(benchmark_refresh.candidate_slugs(cards, row))
            slugs -= listing["records"].keys()
            def fetch_one(slug):
                try:
                    return slug, fetch(prefix + slug), "fetched"
                except HTTPError as exc:
                    return slug, None, "not_found" if exc.code == 404 else "fetch_failed"
                except (OSError, ValueError, URLError):
                    return slug, None, "fetch_failed"
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(fetch_one, sorted(slugs)))
                contents["benchmark_pages"] = {slug: data for slug, data, status in results if data is not None}
                contents["benchmark_page_checks"] = {slug: status for slug, data, status in results}
        except (ValueError, TypeError, UnicodeError, RecursionError):
            pass  # Main adapter reports invalid benchmark evidence.
    report = refresh_cards(path, contents, checked_on=checked_on)
    for name in failures:
        report["sources"][name] = "fetch_failed"
    coverage = report["coverage"]
    report["unimplemented_sources"] = []
    if coverage["benchmark_verified_rows"] != coverage["total_rows"]:
        report["unimplemented_sources"].append("benchmark_rows_not_refreshed")
    if coverage["price_checked_rows"] != coverage["total_rows"]:
        report["unimplemented_sources"].append("price_rows_not_refreshed")
    if coverage["go_allowance_listed_rows"] != coverage["go_allowance_total_rows"]:
        report["unimplemented_sources"].append("go_allowance_rows_not_refreshed")
    if report["promotion_candidates"]:
        report["unimplemented_sources"].append("promotion_candidates_need_review")
    report["status"] = ("complete" if not report["unimplemented_sources"]
                        and all(s == "updated" for s in report["sources"].values()) else "partial")
    report["schema_version"] = 1
    report["finished_at_utc_epoch"] = time.time()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", default=str(Path.home() / ".local/state/qman/model-cards.json"))
    parser.add_argument("--report")
    args = parser.parse_args(argv)
    result = run_refresh(args.cards)
    if args.report:
        from .model_reconcile import write_report
        write_report(args.report, result)
    print(json.dumps(result, sort_keys=True))
    return 1 if result["status"] != "complete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
