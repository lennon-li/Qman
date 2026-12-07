"""Local collector readiness diagnostics: metadata only, zero provider calls.

Never open credential stores, parse account identities, change statusline
settings or conflate source installation with usable authenticated quota.
"""
from pathlib import Path
import shutil
from .external_usage import load_external_reports
from .codex_monitor import cached_profile_ids, status as codex_status
from .profiles import profile_ids

_PROVIDERS = ("codex", "agy", "claude", "copilot")


def inspect_sources(store, *, now, home=None, which=None):
    """Read only filesystem existence metadata and Qman's existing SQLite cache."""
    import math
    if type(now) not in (float, int) or not math.isfinite(now) or not 0 <= now < 32_503_680_000:
        raise ValueError("invalid diagnostic time")
    root = Path.home() if home is None else Path(home)
    locate = shutil.which if which is None else which
    # The settings presence check deliberately does NOT parse, open or print
    # any user setting/credential file. Actual statusLine configuration unknown.
    client_metadata = {
        "agy": ("agy", root / ".gemini" / "antigravity-cli" / "settings.json"),
        "claude": ("claude", root / ".claude" / "settings.json"),
        "copilot": ("gh", None),
    }
    records = []
    codex = codex_status(store, cached_profile_ids(store), now=now)["accounts"]
    for row in codex:
        records.append({
            "provider": "codex", "profile": row["profile"],
            "client_on_path": None,  # Native collector has its own pinned binary.
            "settings_present": None, "hook_enabled": None,
            "latest_observation": row.get("last_observed_at"),
            "has_report": bool(row.get("windows")),
            "fresh_observation": bool(row.get("current_quota_verified")),
            "identity_bound": bool(row.get("identity_verified")),
            "source_status": ("verified_current_quota" if row.get("current_quota_verified")
                              else "missing_or_stale_verified_quota"),
            "next_step": ("consult" if row.get("current_quota_verified")
                          else "authorized_codex_collect"),
        })
    for provider, (command, config_path) in client_metadata.items():
        configured = None if config_path is None else config_path.is_file()
        installed = bool(locate(command))
        profiles = [
            r["profile"] for r in store.db.execute(
                "SELECT DISTINCT profile FROM external_usage WHERE provider=? ORDER BY profile", (provider,)
            )
        ]
        if not profiles:
            profiles = profile_ids(provider) or (provider,)
        for profile in profiles:
            reports = load_external_reports(store, provider, profile, now)
            quota_reports = [(snap, fresh) for snap, fresh in reports
                             if snap["source"] == "copilot_sdk_account_quota"]
            if quota_reports:
                reports = quota_reports
            snapshot, fresh = reports[0] if reports else (None, False)
            fresh = any(flag for _, flag in reports)
            quota_snapshot = next(((snap, state) for snap,state in reports
                                   if snap["source"] == "copilot_sdk_account_quota"), None)
            records.append({
                "provider": provider, "profile": profile,
                "client_on_path": installed,
                "settings_present": configured,
                "hook_enabled": None,
                "latest_observation": snapshot["observed_at"] if snapshot is not None else None,
                "has_report": snapshot is not None,
                "fresh_observation": fresh,
                "identity_bound": False,
                "source_status": ("local_client_report_unverified" if quota_snapshot and
                                  quota_snapshot[1] else
                                  "local_client_report_unverified" if snapshot and fresh
                                  and (provider != "copilot" or quota_reports) else
                                  "billing_report_not_quota" if snapshot and fresh else
                                  "stale_unverified_report" if snapshot else
                                  "not_configured_or_not_observed"),
                "next_step": ("review_existing_statusline_and_opt_in_capture"
                              if provider in ("agy", "claude") else
                              "verify_gh_auth_and_billing_scope"),
            })
    return {
        "mode": "read_only_source_preflight",
        "as_of_utc_epoch": now, "account_identity_auth_not_checked": True,
        "settings_contents_read": False,
        "commands_executed": False,
        "credentials_accessed": False,
        "dispatch_enabled": False,
        "sources": records,
    }


def source_table(report):
    items = [
        "Qman source readiness — metadata only (no auth probe)",
        f"{'Provider':<9} {'Profile':<10} {'Installed':<10} {'Settings':<10} {'Fresh':<7} {'Verified':<9} Source state",
        "-" * 102,
    ]
    def display(value):
        return "?" if value is None else "yes" if value else "no"
    for row in report["sources"]:
        items.append(
            f"{row['provider']:<9} {row['profile']:<10} "
            f"{display(row['client_on_path']):<10} "
            f"{display(row['settings_present']):<10} "
            f"{display(row['fresh_observation']):<7} "
            f"{display(row['identity_bound']):<9} {row['source_status']}"
        )
    items.append("")
    items.append("Installed client / settings file does NOT mean status-line enabled or authenticated.")
    items.append("Source setup: docs/QMAN_LOCAL_COLLECTORS_2026-10-22.md")
    items.append("Full evidence: qman sources --format json")
    return "\n".join(items)
