"""Authenticated read-only HTTP view of Qman's sole canonical model-card catalog.

Default binding is loopback. Any remote access must use an independently
authenticated TLS reverse proxy; this service never accepts writes.
"""
import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit

from .model_cards import load_model_cards, select_model_cards, normalize_vendor
from .card_refresh_status import read_status

MAX_RESPONSE = 512 * 1024
DEFAULT_STATE_DIR = Path.home() / ".local/state/qman/catalogs"


def status_metadata(cards, *, state_dir=None, now=None):
    now = time.time() if now is None else now
    date = cards.get("as_of")
    card_state_dir = Path(state_dir) if state_dir is not None else Path.home() / ".local/state/qman"
    state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
    scan_path = state_dir / "reconciliation.json"
    last_scan = None
    scan_status = "not_collected"
    provider_checks = {}
    try:
        if not scan_path.is_symlink() and scan_path.is_file() and scan_path.stat().st_size <= 262144:
            scan = json.loads(scan_path.read_text())
            if (type(scan) is dict and scan.get("schema_version") == 1
                    and isinstance(scan.get("last_scanned_utc_epoch"), (int, float))
                    and 0 <= scan["last_scanned_utc_epoch"] <= now + 300):
                last_scan = scan["last_scanned_utc_epoch"]
                scan_status = scan.get("status", "unknown")
                provider_checks = scan.get("provider_checks", {})
    except (OSError, ValueError, TypeError):
        scan_status = "invalid"
    age = None if last_scan is None else max(0, now - last_scan)
    updated_scores = any(row.get("benchmark_status") == "verified" for row in cards.get("models", []))
    return {
        "catalog_owner": "Qman",
        "last_card_update_date": date,
        "last_scan_utc_epoch": last_scan,
        "last_scan_utc": (datetime.fromtimestamp(last_scan, timezone.utc).isoformat()
                          if last_scan is not None else None),
        "scan_status": scan_status,
        "scan_age_seconds": age,
        "scan_stale": age is None or age > 36 * 3600 or scan_status != "complete",
        "provider_checks": provider_checks,
        "source_refresh_scope": cards.get("source_refresh_scope"),
        "card_refresh": read_status(card_state_dir, now=now),
        "benchmark": cards.get("benchmark"),
        "benchmark_version_warning": ("Scores use the recorded benchmark version; check each row's benchmark status and date"
                                      if updated_scores else
                                      "Recorded score is historical and is not refreshed by the catalog scan"),
    }


def baseline(cards):
    rows = [row for row in cards["models"]
            if row["model"] == cards["baseline"] and row["route"] == "API"
            and ("baseline_effort" not in cards or row.get("effort") == cards["baseline_effort"])]
    if len(rows) != 1:
        raise ValueError("model baseline must resolve to exactly one effort-specific API row")
    row = rows[0]
    total = row["input_usd_per_million"] + row["output_usd_per_million"]
    if not total > 0 or not row.get("intelligence_index", 0) > 0:
        raise ValueError("baseline missing valid cost or benchmark score")
    return row, total


def build_response(resource, *, filters=None, state_dir=None, cards=None, now=None):
    cards = load_model_cards() if cards is None else cards
    meta = status_metadata(cards, state_dir=state_dir, now=now)
    baseline_row, base_cost = baseline(cards)
    ref = {"model": baseline_row["model"], "effort": baseline_row["effort"],
           "cost_basis_usd_per_1m_input_plus_1m_output": base_cost,
           "benchmark_index": baseline_row["intelligence_index"]}
    result = {"schema_version": 1, **meta, "baseline": ref}
    if resource == "status":
        result["model_rows"] = len(cards["models"])
        return result
    filters = filters or {}
    for key in filters:
        if key not in ("model", "provider", "route", "effort"):
            raise ValueError("unsupported query field")
    models = select_model_cards(cards, model=filters.get("model"),
                               vendor=filters.get("provider"),
                               route=filters.get("route"), effort=filters.get("effort"))
    if resource == "models":
        result["selection_status"] = "matched" if models else "no_match"
        result["models"] = models
        result["model_rows"] = len(models)
    elif resource == "scorecard":
        values = []
        for m in models:
            inp, out, idx = (m.get("input_usd_per_million"),
                             m.get("output_usd_per_million"), m.get("intelligence_index"))
            normalized_cost = ((inp + out) / base_cost
                               if inp is not None and out is not None else None)
            normalized_performance = (10 * idx / baseline_row["intelligence_index"]
                                      if idx is not None else None)
            values.append({
                "model": m["model"], "provider": m["provider"],
                "route": m["route"], "effort": m.get("effort"),
                "input_usd_per_million": inp, "output_usd_per_million": out,
                "intelligence_index": idx,
                "normalized_cost": normalized_cost,
                "normalized_performance": normalized_performance,
                "performance_per_cost": (normalized_performance / normalized_cost
                                         if normalized_performance is not None
                                         and normalized_cost else None),
                "price_source": m.get("price_source"),
                "benchmark_source": m.get("benchmark_source"),
                "benchmark_date": m.get("benchmark_date"),
                "benchmark_status": m.get("benchmark_status", "not_checked"),
                "performance": m.get("performance"),
                "performance_status": m.get("performance_status", "not_checked"),
                "performance_checked_date": m.get("performance_checked_date"),
                "price_verified_date": m.get("price_verified_date"),
                "price_checked_date": m.get("price_checked_date"),
                "price_check_status": m.get("price_check_status", "not_checked"),
                "price_verification": m.get("price_verification"),
                "price_conditions": m.get("price_conditions"),
                "go_monthly_limit_usd": m.get("go_monthly_limit_usd"),
                "go_plus_monthly_limit_usd": m.get("go_plus_monthly_limit_usd"),
                "go_teams_monthly_limit_usd": m.get("go_teams_monthly_limit_usd"),
                "go_allowance_status": m.get("go_allowance_status"),
                "go_allowance_checked_date": m.get("go_allowance_checked_date"),
                "go_price_tiers": m.get("go_price_tiers", []),
                "promotions": m.get("promotions", []),
                "cost_scope": "api_reference" if m["route"] == "API" else "route_plan_reference",
                "account_access_verified": False,
            })
        result["models"] = values
        result["model_rows"] = len(values)
        result["selection_status"] = "matched" if values else "no_match"
        result["warning"] = ("API/plan catalog rates are not actual subscription spend; "
                             "benchmarks are versioned and effort-specific; check each row's status and date")
    else:
        raise ValueError("unknown resource")
    return result


class ModelAPIHandler(BaseHTTPRequestHandler):
    server_version = "QmanModelAPI"
    sys_version = ""

    def log_message(self, *_):
        return  # Never log authorization headers, query values or secrets.

    def _send(self, code, payload):
        blob = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(blob) > MAX_RESPONSE:
            code, blob = 503, b'{"error":"response_too_large"}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(blob)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(blob)

    def do_GET(self):
        token = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.access_token
        if not hmac.compare_digest(token, expected):
            return self._send(401, {"error": "unauthorized"})
        path = urlsplit(self.path)
        names = {"/v1/models": "models", "/v1/scorecard": "scorecard",
                 "/v1/status": "status"}
        if path.path not in names:
            return self._send(404, {"error": "not_found"})
        try:
            query = parse_qs(path.query, strict_parsing=True, keep_blank_values=True,
                             max_num_fields=4)
            if len(query) > 4 or any(len(v) != 1 or not v[0] or len(v[0]) > 200 for v in query.values()):
                raise ValueError("invalid query")
            if names[path.path] == "status" and query:
                raise ValueError("status endpoint accepts no filters")
            if any(k not in ("model", "provider", "route", "effort") for k in query):
                raise ValueError("unsupported query field")
        except (ValueError, TypeError):
            return self._send(400, {"error": "invalid_request"})
        try:
            result = build_response(names[path.path], filters={k: v[0] for k, v in query.items()},
                                    state_dir=self.server.state_dir)
        except (OSError, KeyError, ValueError, TypeError):
            return self._send(503, {"error": "catalog_unavailable"})
        self._send(200, result)

    def do_POST(self):
        self._send(405, {"error": "read_only"})

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST


def make_server(*, host="127.0.0.1", port=8766, token=None, state_dir=None):
    if host not in ("127.0.0.1", "::1"):
        raise ValueError("loopback binding required; use an authenticated TLS proxy for remote clients")
    secret = token if token is not None else os.environ.get("QMAN_MODEL_API_TOKEN")
    if type(secret) is not str or len(secret) < 32:
        raise ValueError("QMAN_MODEL_API_TOKEN must contain at least 32 characters")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("invalid API port")
    server = ThreadingHTTPServer((host, port), ModelAPIHandler)
    server.daemon_threads = True
    server.access_token = secret
    server.state_dir = state_dir
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--state-dir", default=os.environ.get("QMAN_CATALOG_DIR"))
    args = parser.parse_args(argv)
    with make_server(host=args.host, port=args.port, state_dir=args.state_dir) as server:
        server.serve_forever(poll_interval=0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
