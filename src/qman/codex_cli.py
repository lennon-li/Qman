"""Codex quota inspection, cached status, and explicit on-demand collection."""

import json
from pathlib import Path

from .codex import normalize_codex_rate_limits
from .codex_collector import collection_support
from .codex_monitor import cached_profile_ids, collect, status
from .profiles import configuration, profile_ids

_MAX_FIXTURE_BYTES = 256 * 1024


def configure(sub):
    parser = sub.add_parser("codex", help="Codex quota evidence and collection support")
    actions = parser.add_subparsers(dest="action", required=True)
    collector = actions.add_parser("collect", help="read quota once using native Codex authentication")
    collector.add_argument("--profile", default="all", help="configured Codex profile ID or alias")
    collector.add_argument("--allow-managed-refresh", action="store_true",
                           help="allow Codex to renew its own login; Qman never reads tokens")
    collector.add_argument("--bind", action="store_true",
                           help="bind previously unbound profiles and register missing monitor-only accounts")
    collector.add_argument("--timeout", type=float, default=20)
    collector.add_argument("--stale-after", type=float, default=300)
    for action in ("inspect", "status"):
        command = actions.add_parser(action)
        command.add_argument("--account", required=action == "inspect", help="registered local Codex account ID")
        command.add_argument("--provider-account", required=action == "inspect",
                             help="explicit trusted provider account binding (not a token)")
        if action == "status":
            command.add_argument("--profile", default="all", help="configured or recorded Codex profile ID")
        if action == "inspect":
            command.add_argument("--fixture", required=True, help="offline JSON-RPC fixture path")
            command.add_argument("--kind", choices=("read", "update"), required=True,
                                 help="declared transport provenance")
            command.add_argument("--observed-at", type=float, required=True)
            command.add_argument("--stale-after", type=float, default=300)
    return parser


def _read_fixture(path):
    # No live RPC, network, shell, auth directory, or raw payload persistence.
    with Path(path).open("rb") as handle:
        raw = handle.read(_MAX_FIXTURE_BYTES + 1)
    if len(raw) > _MAX_FIXTURE_BYTES:
        raise ValueError("Codex fixture too large")
    try:
        return json.loads(raw)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("invalid Codex fixture") from exc


def execute(store, args, now):
    selected = configuration().get(getattr(args, "profile", None), "codex")
    name = selected.id if selected else getattr(args, "profile", None)
    if args.action == "collect":
        profiles = profile_ids("codex") if name == "all" else ((name,) if selected else ())
        if not profiles:
            raise ValueError("no configured Codex profile selected")
        return collect(store, profiles, allow_managed_refresh=args.allow_managed_refresh,
                       bind=args.bind, timeout=args.timeout, stale_after=args.stale_after)
    if args.action == "status" and not args.account and not args.provider_account:
        names = cached_profile_ids(store)
        profiles = names if name == "all" else ((name,) if name in names else ())
        if not profiles:
            raise ValueError("unknown Codex profile")
        return {"collection": collection_support(), **status(store, profiles, now=now)}
    if args.action == "status":
        if not args.account or not args.provider_account:
            raise ValueError("both offline account claims are required")
        result = store.codex_status(args.account, args.provider_account, now=now)
        return {"mode": "offline", "live_integrations": False,
                "collection": collection_support(), "codex": result}
    if args.action != "inspect":
        raise ValueError("unsupported Codex action")
    fixture = _read_fixture(args.fixture)
    snapshot = normalize_codex_rate_limits(
        fixture, observed_at=args.observed_at,
        stale_after=args.stale_after, input_kind=args.kind,
        source="offline_json_fixture",
    )
    # The CLI is not an authenticated source. It may show an offline preview,
    # but cannot ingest a full read as trusted positive provider evidence.
    return {
            "mode": "offline", "live_integrations": False,
            "trusted_provider_evidence": False,
            "observation": {
                "completeness": ("sparse" if snapshot.sparse_update else
                                 "full" if snapshot.sparse_update is False else "unknown"),
                "account_matches_claim": snapshot.account_id == args.provider_account,
                "permission": snapshot.ordinary_usage_allowed,
                "windows": [
                    {"bucket_id": w.bucket_id, "window": w.window,
                     "percent_used": w.percent_used, "resets_at": w.resets_at,
                     "observed_at": w.observed_at, "stale_after": w.stale_after,
                     "source": w.source}
                    for w in snapshot.windows
                ],
            },
        }
