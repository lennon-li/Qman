"""Local JSON CLI. init and approval write; status/accounts/doctor are read-only."""

import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import time
import sys
from datetime import datetime, timezone

from .adapters import MockAdapter
from .models import Account, Auth, Location, Observation, Pool, Quality, quota_state
from .store import Store
from .approval_cli import configure, execute
from .codex_cli import configure as configure_codex, execute as execute_codex
from .consult_view import consult_resources, consultation_table, PROVIDERS, ScopeError
from .failures import state_failure
from .profiles import configuration, load_configuration, use_configuration
from .external_usage import MAX_BYTES, parse_statusline, parse_copilot_sdk_quota, read_statusline_stream, store_external, SOURCES
from .github_billing import collect_copilot_org, collect_copilot_user
from .model_inventory import inventory, models_table
from .source_health import inspect_sources, source_table
from .model_inventory import PROVIDERS as MODEL_PROVIDERS
from . import user_reports
from .live_consult import TimeBoundError

def status_table(output):
    accounts = output.get("accounts", [])
    if not accounts:
        return "Qman: No accounts registered or matching criteria."
    lines = [
        "Qman Account Status & Leases",
        f"{'Account':<12} {'Provider':<10} {'Enabled':<9} {'Auth':<9} {'Leases':<8} Machines/Clients",
        "-" * 80,
    ]
    for acc in accounts:
        locs = ", ".join(f"{l['machine']}:{l['client']}({l['auth']})" for l in acc.get("locations", [])) or "-"
        lines.append(f"{acc['id']:<12} {acc['provider']:<10} {'yes' if acc['enabled'] else 'no':<9} {'yes' if acc['authorized'] else 'no':<9} {acc['active_leases']:<8} {locs}")
    return "\n".join(lines)


def doctor_text(output):
    acc = output.get("account", {})
    lines = [
        f"Qman Doctor: Account {acc.get('id', 'unknown')} on {output.get('affected_machine', '-')}",
        "-" * 60,
        f"Provider:     {acc.get('provider', '-')}",
        f"Enabled:      {'yes' if acc.get('enabled') else 'no'}",
        f"Authorized:   {'yes' if acc.get('authorized') else 'no'}",
        f"Leases:       {acc.get('active_leases', 0)} active",
        f"Instructions: {output.get('login_instructions', '-')}",
        f"Verification: {output.get('verification', '-')}",
    ]
    return "\n".join(lines)


def demo(store: Store, now: float):
    store.add_provider("mock", "synthetic", tuple(sorted(MockAdapter.capabilities)))
    store.put_account(Account("demo", "mock", "demo", ("mock-model",), ("demo-host",),
                              ("mock-client",), authorized=True))
    store.put_location(Location("demo", "demo-host", "mock-client", Auth.READY, now))
    store.put_pool(Pool("demo-hour", "demo", ("mock-model",), "five_hour"))
    store.observe(Observation("demo-hour", 50, 100, now + 18000, "synthetic_fixture",
                              Quality.AUTHORITATIVE, now, 300))


def report(store: Store, now: float, machine: str | None, provider: str | None):
    accounts, locations, pools, observations = store.snapshot(now=now)
    result = []
    for account in accounts:
        if provider and account.provider != provider:
            continue
        if machine and machine not in account.machines:
            continue
        credentials = []
        for location in locations:
            if location.account_id != account.id or (machine and location.machine != machine):
                continue
            fresh = 0 <= now - location.checked_at < 300
            effective = location.auth
            if location.expires_at is not None and location.expires_at <= now:
                effective = Auth.EXPIRED
            elif location.auth in (Auth.READY, Auth.EXPIRING) and not fresh:
                effective = Auth.UNKNOWN
            credentials.append({"machine": location.machine, "client": location.client,
                                "auth": effective, "recorded_auth": location.auth,
                                "checked_at": location.checked_at, "fresh": fresh,
                                "expires_at": location.expires_at})
        windows = []
        for pool in pools:
            if pool.account_id != account.id:
                continue
            observation = observations.get(pool.id)
            windows.append({"pool": pool.id, "models": pool.models, "window": pool.window,
                            "scope": pool.scope, "state": quota_state(observation, now),
                            "remaining": observation.remaining if observation else None,
                            "limit": observation.limit if observation else None,
                            "quality": observation.quality if observation else Quality.UNKNOWN,
                            "source": observation.source if observation else None,
                            "observed_at": observation.observed_at if observation else None,
                            "fresh": bool(observation and 0 <= now - observation.observed_at < observation.stale_after),
                            "reset_at": observation.reset_at if observation else None,
                            "reset_confidence": observation.quality if observation and observation.reset_at is not None else Quality.UNKNOWN})
        active = store.db.execute("SELECT count(*) FROM lease WHERE account_id=? AND state='active' AND expires_at>?",
                                  (account.id, now)).fetchone()[0]
        result.append({"id": account.id, "alias": account.alias, "provider": account.provider,
                       "models": account.models, "enabled": account.enabled,
                       "authorized": account.authorized, "max_concurrency": account.max_concurrency,
                       "active_leases": active, "locations": credentials, "quota": windows})
    return result


def resolve_db(explicit=None, cwd_fallback=True):
    """Return (path, origin).

    Precedence: --db, QMAN_DB, ./qman.db (only when cwd_fallback), ~/.qman/qman.db.
    consult, audit and user-report list pass cwd_fallback=False so one account
    reads the same ledger from every directory.
    """
    import os
    if explicit is not None:
        return explicit, "cli_option"
    if os.environ.get("QMAN_DB"):
        return os.environ["QMAN_DB"], "QMAN_DB"
    if cwd_fallback and Path("qman.db").is_file():
        return "qman.db", "cwd_qman_db"
    return str(Path.home() / ".qman/qman.db"), "home_default"


def _shadowed_cwd_db(path, origin):
    """True when an unselected ./qman.db exists beside the home-default selection."""
    try:
        local = Path("qman.db")
        return (origin == "home_default" and local.is_file()
                and not (Path(path).exists() and local.samefile(path)))
    except OSError:
        return False


def default_db_path():
    return resolve_db()[0]


def _emit_error(error, reason, retryable, code, action=None):
    body = {"error": error, "reason": reason, "retryable": retryable}
    if action:
        body["action"] = action
    print(json.dumps(body))
    return code


def _live_signal_guard():
    """Turn SIGTERM into KeyboardInterrupt so collector cleanup (finally) runs."""
    import signal
    def handler(signum, frame):
        raise KeyboardInterrupt()
    try:
        return signal.signal(signal.SIGTERM, handler)
    except ValueError:
        return None  # not the main thread


def _user_report(args, db_explicit, db_origin, cwd_db_ignored=False):
    """Record/clear/list owner-reported exhaustion. Writes need an explicit existing DB."""
    writing = args.action in ("exhausted", "clear")
    if writing:
        if not db_explicit:
            return _emit_error("explicit_database_required", "user_report_needs_explicit_db", False, 2,
                               "Pass --db <existing Qman database>; QMAN_DB and defaults are not used for writes.")
        if not Path(args.db).is_file():
            return _emit_error("database_not_found", "initialize_database_first", False, 2)
        try:
            user_reports.validate_target(args.provider, args.profile)
            if args.action == "exhausted":
                user_reports.validate_note(args.note)
        except ValueError:
            return _emit_error("invalid_user_report", "user_report_invalid", False, 2)
    store = None
    try:
        store = Store(args.db, readonly=not writing)
        if writing:
            store.check_schema()
        now = time.time()
        guard = {"provider_verified": False, "native_data_modified": False,
                 "routing_or_authorization_changed": False,
                 "database": {"origin": db_origin}}
        if cwd_db_ignored:
            guard["database"]["cwd_qman_db_ignored"] = True
        if args.action == "exhausted":
            row = user_reports.record(store, args.provider, args.profile, args.note, now=now)
            body = {"action": "recorded", "report": user_reports.public(row, now), **guard}
        elif args.action == "clear":
            row = user_reports.clear(store, args.provider, args.profile, now=now)
            body = {"action": "cleared" if row else "nothing_to_clear",
                    "provider": args.provider, "profile": args.profile, **guard}
        else:
            rows = user_reports.list_records(store, include_cleared=args.include_cleared)
            body = {"action": "list", "reports": [
                {**user_reports.public(r, now), "cleared_at_utc_epoch": r["cleared_at"]}
                for r in rows], **guard}
        print(json.dumps(body, sort_keys=True))
        return 0
    except (ValueError, sqlite3.Error):
        return _emit_error("user_report_failed", "database_or_record_invalid", False, 3)
    finally:
        if store is not None:
            store.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local account availability and on-demand Codex quota monitoring.")
    parser.add_argument("--config", help="local profile TOML; defaults to QMAN_CONFIG or ~/.config/qman/config.toml")
    parser.add_argument("--db", default=None,
                        help="local SQLite path (never shared over NFS); default: QMAN_DB, then ./qman.db, then ~/.qman/qman.db "
                             "for every command EXCEPT consult, audit and user-report list, which skip ./qman.db "
                             "and use QMAN_DB or ~/.qman/qman.db so results do not depend on the current directory")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="explicitly initialize local state")
    init.add_argument("--demo", action="store_true", help="seed synthetic mock data")
    for name in ("status", "accounts"):
        p = sub.add_parser(name)
        p.add_argument("--machine")
        p.add_argument("--provider")
        p.add_argument("--format", choices=("json", "table"), default="json")
    for surface in ("consult", "audit"):
        consultant = sub.add_parser(
            surface, help="read-only cached resource consultation (audit defaults to human table)")
        consultant.add_argument("--live", action="store_true", help="live provider reads; unsupported sources report unknown (see --strict-live)")
        consent = consultant.add_mutually_exclusive_group()
        consent.add_argument("--allow-managed-refresh", action="store_const", const=True,
                             dest="managed_refresh_choice",
                             help="--live only: consent to Codex-managed credential renewal (default: denied)")
        consent.add_argument("--no-managed-refresh", action="store_const", const=False,
                             dest="managed_refresh_choice",
                             help="deny Codex-managed credential renewal (this is the default)")
        consultant.add_argument("--strict-live", action="store_true",
                                help="--live only: skip the database, statusline fallback, cached history, and user reports; incompatible with --db")
        consultant.add_argument("--deadline", type=float, default=None, metavar="SECONDS",
                                help="--live only: overall acquisition deadline (default 60, min 0.5, max 300)")
        consultant.add_argument("--provider-timeout", type=float, default=None, metavar="SECONDS",
                                help="--live only: per-collector timeout cap (default 20, min 0.5, max 30)")
        consultant.add_argument("--provider", choices=("all", *PROVIDERS), default="all",
                                help="resource provider (not necessarily underlying model company)")
        consultant.add_argument("--profile", default="all",
                                help="configured account ID or alias, or all")
        consultant.add_argument("--format", choices=("json", "table"), default="table" if surface == "audit" else "json",
                                help="agent JSON or human audit table")
        consultant.add_argument("--model-provider", help="company supplying model; used only for API price reference")
        consultant.add_argument("--model", help="optional model selected by the orchestrator")
        consultant.add_argument("--cost-catalog", default=None,
            help="external/unverified override of packaged API references, not subscription charges")
        consultant.add_argument("--input-tokens", type=int, help="optional estimated input tokens")
        consultant.add_argument("--output-tokens", type=int, help="optional estimated output tokens")
    models_cmd = sub.add_parser("models", help="model inventory; configured models are not verified provider access")
    models_cmd.add_argument("--provider", choices=("all", *MODEL_PROVIDERS), default="all")
    models_cmd.add_argument("--no-db", action="store_true", help="read catalogs without SQLite")
    models_cmd.add_argument("--catalog-dir", default=None, help="directory of verified provider snapshots")
    models_cmd.add_argument("--scorecard", default=None, help="external/unverified override of Qman's packaged cards")
    models_cmd.add_argument("--model", help="exact model name, explicit runtime alias or go_id/agy_id")
    models_cmd.add_argument("--route", help="exact route name or go_id/agy_id")
    models_cmd.add_argument("--effort", help="exact reference effort variant")
    models_cmd.add_argument("--export-cards", action="store_true", help="export the complete raw catalog as JSON without database/provider IO")
    models_cmd.add_argument("--format", choices=("json", "table"), default="table")
    survey = sub.add_parser("survey", help="explicit official model catalog refresh; no inference or billing")
    survey.add_argument("--provider", choices=("openai", "anthropic", "google", "github"), required=True)
    survey.add_argument("--api-key-env", required=True, help="existing environment variable containing provider API key")
    survey.add_argument("--catalog-dir", required=True, help="private directory for verified catalog snapshots")
    price_watch = sub.add_parser("price-watch", help="detect official pricing page changes, not extract prices")
    price_watch.add_argument("--provider", choices=("openai", "anthropic", "google", "github"), required=True)
    price_watch.add_argument("--url", required=True)
    price_watch.add_argument("--catalog-dir", required=True)
    capture = sub.add_parser(
        "capture", help="ingest allowlisted local statusline JSON from stdin; no credential access")
    capture.add_argument("--provider", choices=("agy", "claude"), required=True)
    capture.add_argument("--profile", required=True,
                         help="local ID used to identify this profile in the quota database")
    format_choices = capture.add_mutually_exclusive_group()
    format_choices.add_argument("--quiet", action="store_true",
                         help="emit no output; statusline integration without display")
    format_choices.add_argument("--statusline", action="store_true",
                         help="print sanitized one-line quota summary for client statusline")
    quota = sub.add_parser(
        "copilot-quota", help="ingest sanitized Copilot SDK account.getQuota JSON from stdin")
    quota.add_argument("--profile", help="local Copilot profile ID")
    quota.add_argument("--live", action="store_true",
                       help="read once through the configured native SDK; no model prompt")
    billing = sub.add_parser(
        "copilot", help="explicit scoped GitHub Copilot organization AI-credit billing read")
    billing_sub = billing.add_subparsers(dest="action", required=True)
    bill = billing_sub.add_parser("collect", help="one gh api GET; no payment or dispatch")
    billing_target = bill.add_mutually_exclusive_group(required=True)
    billing_target.add_argument(
        "--org", help="organization billing; requires organization Administration (read)")
    billing_target.add_argument(
        "--user", help="personal-account billing; requires user Plan (read)")
    bill.add_argument("--profile", help="local ID for the billing record")
    bill.add_argument("--year", type=int, default=datetime.now(timezone.utc).year)
    bill.add_argument("--month", type=int, default=datetime.now(timezone.utc).month)
    sources = sub.add_parser(
        "sources", help="inspect local collector readiness without commands or credential reads")
    sources.add_argument("--format", choices=("json", "table"), default="table")
    schema_cmd = sub.add_parser(
        "schema", help="print the machine-readable consultation contract; no database or provider IO")
    schema_cmd.add_argument("--validate", action="store_true",
                            help="validate consultation JSON from stdin against the contract")
    doctor = sub.add_parser("doctor")
    doctor.add_argument("account_alias")
    doctor.add_argument("--machine", required=True)
    user_report = sub.add_parser(
        "user-report",
        help="locally recorded, user-reported exhausted status; not provider-verified")
    report_actions = user_report.add_subparsers(dest="action", required=True)
    for action, text in (("exhausted", "record that the owner reports this account exhausted"),
                         ("clear", "explicitly clear the recorded report")):
        reporter = report_actions.add_parser(action, help=text + " (requires an explicit --db)")
        reporter.add_argument("--provider", choices=PROVIDERS, required=True)
        reporter.add_argument("--profile", required=True,
                              help="exact configured profile ID")
        if action == "exhausted":
            reporter.add_argument("--note", default=None,
                                  help="optional note, up to 200 printable characters; untrusted text")
    report_list = report_actions.add_parser("list", help="read-only list of recorded reports")
    report_list.add_argument("--include-cleared", action="store_true")
    configure(sub)
    configure_codex(sub)
    args = parser.parse_args(argv)
    try:
        config = load_configuration(args.config)
    except (OSError, ValueError, UnicodeError, RecursionError):
        return _emit_error("invalid_configuration", "profile_configuration_unreadable_or_invalid", False, 2)
    with use_configuration(config):
        return _execute(args)


def _execute(args):
    db_explicit = args.db is not None
    home_only = args.command in ("consult", "audit") or (
        args.command == "user-report" and args.action == "list")
    args.db, db_origin = resolve_db(args.db, cwd_fallback=not home_only)
    cwd_db_ignored = home_only and _shadowed_cwd_db(args.db, db_origin)
    if args.command == "schema":
        from .contract import load_schema, validate
        if not args.validate:
            print(json.dumps(load_schema(), sort_keys=True))
            return 0
        try:
            raw = sys.stdin.buffer.read(4_194_305)
            if len(raw) > 4_194_304:
                raise ValueError("input too large")
            problems = validate(json.loads(raw))
        except (ValueError, UnicodeError, RecursionError):
            return _emit_error("invalid_json_input", "input_not_json_or_too_large", False, 2)
        print(json.dumps({"valid": not problems, "violations": problems[:50]}))
        return 0 if not problems else 3
    if args.command in ("consult", "audit"):
        live_only = (args.managed_refresh_choice is True or args.strict_live
                     or args.deadline is not None or args.provider_timeout is not None)
        if not args.live and live_only:
            return _emit_error("invalid_consult_options", "live_only_option_without_live", False, 2,
                               "Add --live or remove --allow-managed-refresh/--strict-live/--deadline/--provider-timeout.")
        if args.strict_live and db_explicit:
            return _emit_error("invalid_consult_options", "strict_live_conflicts_with_db", False, 2,
                               "--strict-live consults no database; remove --db or --strict-live.")
    if args.command == "models" and args.export_cards:
        from .model_cards import load_model_cards, catalog_export
        try:
            if args.model is not None or args.route is not None or args.effort is not None or args.provider != "all" or args.catalog_dir is not None:
                raise ValueError("partial export")
            payload = load_model_cards(args.scorecard)
            payload = catalog_export(payload, args.scorecard)
            print(json.dumps(payload, sort_keys=True))
            return 0
        except ValueError:
            print(json.dumps({"error": "invalid_model_cards_options"}))
            return 2
    if args.command == "models" and args.no_db:
        try:
            res = inventory(provider=args.provider, catalog_dir=args.catalog_dir,
                            scorecard_path=args.scorecard, model=args.model,
                            route=args.route, effort=args.effort)
        except ValueError:
            print(json.dumps({"error": "invalid_model_cards_options"}))
            return 2
        if getattr(args, "format", "table") == "table":
            print(models_table(res))
        else:
            print(json.dumps(res, sort_keys=True))
        return 0
    if args.command == "price-watch":
        from .price_watch import watch_price_page
        try:
            result = watch_price_page(provider=args.provider, url=args.url,
                                      dest_dir=args.catalog_dir)
            print(json.dumps(result, sort_keys=True))
            return 0
        except (OSError, ValueError):
            print(json.dumps({"provider": args.provider, "status": "check_failed",
                              "previous_snapshot_preserved": True}))
            return 3
    if args.command == "survey":
        from .catalog_refresh import refresh
        try:
            result = refresh(args.provider, api_key_env=args.api_key_env,
                             dest_dir=args.catalog_dir)
            print(json.dumps(result, sort_keys=True))
            return 0
        except (OSError, ValueError):
            print(json.dumps({"provider": args.provider, "status": "refresh_failed",
                              "previous_snapshot_preserved": True}))
            return 3
    if args.command in ("consult", "audit") and args.live:
        from .live_consult import (consult_live, live_consultation_table, DEFAULT_DEADLINE,
                                   DEFAULT_PROVIDER_TIMEOUT)
        # Consent is opt-in only; an unspecified choice denies renewal.
        consent = args.managed_refresh_choice is True
        previous = _live_signal_guard()
        try:
            result = consult_live(
                args.provider, args.profile, allow_managed_refresh=consent,
                db_path=None if args.strict_live else args.db,
                db_origin="strict_live_disabled" if args.strict_live else db_origin,
                deadline_seconds=DEFAULT_DEADLINE if args.deadline is None else args.deadline,
                provider_timeout_seconds=(DEFAULT_PROVIDER_TIMEOUT if args.provider_timeout is None
                                          else args.provider_timeout),
                model=args.model, model_provider=args.model_provider,
                cost_catalog=args.cost_catalog, input_tokens=args.input_tokens,
                output_tokens=args.output_tokens)
        except TimeBoundError as exc:
            print(json.dumps({"error": "invalid_live_scope", "reason": exc.reason,
                              "retryable": False}))
            return 2
        except ValueError:
            print(json.dumps({"error": "invalid_live_scope", "reason": "invalid_option_value",
                              "retryable": False}))
            return 2
        except KeyboardInterrupt:
            # Collector cleanup already ran in its finally blocks.
            return _emit_error("interrupted", "interrupted", True, 130)
        finally:
            if previous is not None:
                import signal
                signal.signal(signal.SIGTERM, previous)
        if cwd_db_ignored and not args.strict_live:
            result["database"]["cwd_qman_db_ignored"] = True
        if getattr(args, "format", "json") == "table":
            print(live_consultation_table(result))
        else:
            print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "user-report":
        return _user_report(args, db_explicit, db_origin, cwd_db_ignored)
    store = None
    try:
        collecting = args.command == "codex" and args.action == "collect"
        if args.command in ("copilot", "copilot-quota"):
            profiles = configuration().select("copilot")
            if args.profile is None:
                if len(profiles) > 1:
                    raise ValueError("select a Copilot profile")
                args.profile = profiles[0].id if profiles else "copilot"
            if args.command == "copilot-quota" and args.live:
                selected = configuration().get(args.profile, "copilot")
                if selected is None:
                    return _emit_error("invalid_live_scope", "profile_not_configured", False, 2)
                args.profile = selected.id
        writing = collecting or args.command in ("capture", "copilot", "copilot-quota")
        if collecting and not args.allow_managed_refresh:
            print(json.dumps({"error": "managed_refresh_consent_required",
                              "live_integrations": False}))
            return 3
        if collecting and not Path(args.db).is_file():
            raise ValueError("explicitly initialize the database first")
        store = Store(args.db, readonly=not writing and args.command not in ("init", "approval"))
        if writing:
            store.check_schema()
        now = time.time()
        if args.command == "codex":
            output = execute_codex(store, args, now)
        elif args.command == "models":
            output = inventory(store, provider=args.provider, now=now,
                               catalog_dir=args.catalog_dir, scorecard_path=args.scorecard,
                               model=args.model, route=args.route, effort=args.effort)
        elif args.command in ("consult", "audit"):
            output = consult_resources(
                store, provider=args.provider, profile=args.profile,
                now=now, model=args.model, model_provider=args.model_provider,
                cost_catalog=args.cost_catalog, input_tokens=args.input_tokens,
                output_tokens=args.output_tokens, database_origin=db_origin,
            )
            if cwd_db_ignored:
                output["database"]["cwd_qman_db_ignored"] = True
        elif args.command == "capture":
            raw = read_statusline_stream(sys.stdin.buffer)
            windows = parse_statusline(args.provider, raw)
            result = store_external(
                store, provider=args.provider, profile=args.profile,
                source=SOURCES[args.provider], windows=windows,
                billing=None, now=now)
            output = {"mode": "local_native_statusline", "source": SOURCES[args.provider],
                      "outcome": "ok", "ingestion": result,
                      "windows": len(windows), "account_identity_verified": False}
        elif args.command == "copilot-quota":
            if args.live:
                from .copilot_collector import native_quota
                try:
                    raw = native_quota(profile=args.profile)
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    from .failures import classify
                    from .copilot_collector import FAILURES
                    reason = str(error) if type(error) is ValueError and str(error) in FAILURES \
                        else "native_copilot_startup_failed"
                    print(json.dumps({"outcome": "unavailable", "reason": reason,
                                      "failure": classify(reason),
                                      "account_identity_verified": False}))
                    return 3
                now = time.time()
            else:
                raw = read_statusline_stream(sys.stdin.buffer)
            windows = parse_copilot_sdk_quota(raw)
            # Native producer timestamps request start. Delayed input must not
            # gain a new freshness period at ingestion. Stdin is still untrusted.
            observed_at = json.loads(raw).get("observedAt", now)
            if (type(observed_at) not in (int, float)
                    or not 0 <= now - observed_at < 300):
                raise ValueError("invalid or stale Copilot observation")
            outcome = store_external(
                store, provider="copilot", profile=args.profile,
                source="copilot_sdk_account_quota",
                windows=windows, billing=None, now=observed_at)
            output = {"outcome": "ok", "ingestion": outcome,
                      "windows": len(windows),
                      "evidence_status": "client_reported_unverified",
                      "account_identity_verified": False}
        elif args.command == "copilot":
            if args.org is not None:
                output = collect_copilot_org(
                    store, org=args.org, profile=args.profile,
                    year=args.year, month=args.month, now=now)
            else:
                output = collect_copilot_user(
                    store, username=args.user, profile=args.profile,
                    year=args.year, month=args.month, now=now)
        elif args.command == "sources":
            output = inspect_sources(store, now=now)
        elif args.command == "approval":
            store.check_schema()
            output = execute(store, args, now)
        elif args.command == "init":
            store.migrate()
            if args.demo:
                with store.transaction():
                    demo(store, now)
            output = {"initialized": True, "synthetic_demo": args.demo}
        elif args.command in ("status", "accounts"):
            output = {"accounts": report(store, now, args.machine, args.provider),
                      "mode": "offline", "live_integrations": False}
        else:
            rows = report(store, now, args.machine, None)
            account = next((row for row in rows if row["alias"] == args.account_alias), None)
            if account is None:
                print(json.dumps({"error": "account_or_machine_not_found"}))
                return 1
            instructions = MockAdapter().login_instructions() if account["provider"] == "mock" else "Unsupported: no verified provider login instructions in this skeleton."
            output = {"account": account, "affected_machine": args.machine,
                      "login_instructions": instructions,
                      "verification": "A trusted adapter must verify this exact account/machine/client before ready.",
                      "live_probe": "unsupported"}
        if args.command == "capture" and (args.quiet or args.statusline):
            if args.statusline:
                # Show only successfully parsed, allowlisted quota fields.
                shown = []
                for window in windows[:4]:
                    remaining = window["remaining_percent"]
                    if remaining is not None:
                        shown.append(f"{window['bucket_id']}:{remaining:.0f}% left")
                    elif window["remaining_units"] is not None:
                        shown.append(f"{window['bucket_id']}:reported units")
                print("Qman " + args.provider + ": " +
                      (", ".join(shown) if shown else "quota unverified"))
        elif args.command in ("consult", "audit") and getattr(args, "format", "table") == "table":
            print(consultation_table(output))
        elif args.command == "models" and getattr(args, "format", "table") == "table":
            print(models_table(output))
        elif args.command in ("status", "accounts") and getattr(args, "format", "table") == "table":
            print(status_table(output))
        elif args.command == "doctor" and getattr(args, "format", "json") == "text":
            print(doctor_text(output))
        elif args.command == "sources" and getattr(args, "format", "table") == "table":
            print(source_table(output))
        else:
            print(json.dumps(output, sort_keys=True))
        if collecting:
            return 0 if output["all_succeeded"] else 3
        if args.command == "copilot":
            return 0 if output["outcome"] == "ok" else 3
        if args.command == 'approval' and args.action in ('resume', 'recover'):
            return 0 if output['approval']['authorized'] else 3
        return 0
    except (sqlite3.Error, ValueError, OSError) as error:
        # The native statusline can run before any quota has been returned.
        # Never print raw error JSON or exception content into the user's UI.
        if getattr(args, "command", None) == "capture" and (getattr(args, "quiet", False) or getattr(args, "statusline", False)):
            if getattr(args, "statusline", False):
                print("Qman: quota unavailable")
            return 3
        # Do not echo exception text, SQL, paths, or arbitrary database content.
        reason, retryable = ("invalid_scope", False) if isinstance(error, ScopeError) \
            else state_failure(error)
        print(json.dumps({"error": "local_state_unavailable_or_invalid",
                          "reason": reason, "retryable": retryable,
                          "action": "Check the local database path/schema; explicitly run init for a new database."}))
        return 2
    finally:
        if store:
            store.close()


if __name__ == "__main__":
    raise SystemExit(main())
