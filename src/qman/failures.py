"""Fixed, allowlisted failure vocabulary for agent-facing consultation.

Only reason codes defined here ever reach output. Provider stderr, exception
text, SQL, paths and credentials are never copied. Unknown reasons collapse to
``unclassified_failure`` rather than being echoed.
"""
import sqlite3

# reason -> (category, retryable, next_action)
_RETRY = "retry_later"
_OWNER = "owner_action_required"
_REPORT = "report_to_qman_maintainer"

REASONS = {
    "profile_not_configured": ("configuration", False,
        "Configure a local profile for this provider before requesting live quota."),
    # Codex collector
    "managed_refresh_consent_required": ("consent", False,
        "Re-run with --allow-managed-refresh only if the owner consents to Codex-managed credential renewal."),
    "timeout": ("timeout", True, "Retry later or raise --provider-timeout/--deadline; do not retry in a loop."),
    "time_bound_below_minimum": ("scope", False, "Use a deadline and provider timeout of at least 0.5 seconds."),
    "time_bound_above_maximum": ("scope", False, "Use a deadline of at most 300 s and a provider timeout of at most 30 s."),
    "time_bound_invalid": ("scope", False, "Use finite numeric second values for --deadline/--provider-timeout."),
    "transport_failed": ("transport", True, "Retry later; check the local Codex runtime."),
    "transport_closed": ("transport", True, "Retry later; check the local Codex runtime."),
    "unsupported_binary": ("missing_runtime", False,
        "Install the reviewed Codex runtime version; Qman will not use an unreviewed binary."),
    "profile_unavailable": ("identity", False, "Owner must restore the Codex profile directory."),
    "profile_mismatch": ("identity", False, "Owner must check the Codex profile home; do not switch accounts."),
    "identity_changed": ("identity", False, "Account changed during the read; do not use this result."),
    "identity_unavailable": ("identity", False, "Owner must check the native Codex login."),
    "authentication_required": ("auth", False, "Owner must sign in with the native Codex client; Qman will not."),
    "unsupported_auth": ("auth", False, "Owner must use ChatGPT login for this profile."),
    "malformed_response": ("schema_protocol", False, _REPORT),
    "response_too_large": ("schema_protocol", False, _REPORT),
    "unexpected_server_request": ("schema_protocol", False, _REPORT),
    "method_not_allowed": ("schema_protocol", False, _REPORT),
    "quota_unavailable": ("schema_protocol", True, "Retry later; provider returned no quota windows."),
    "provider_error": ("provider", True, "Retry later; provider reported an error."),
    "unknown_profile": ("scope", False, "Choose a supported profile."),
    "invalid_bounds": ("scope", False, "Use bounded timeout values."),
    "native_collector_unavailable": ("missing_runtime", False, "Check the local native collector installation."),
    # Copilot native collector
    "native_copilot_unavailable": ("missing_runtime", False,
        "Install Node and the profile's version-matched Copilot SDK/wrapper; Qman will not download one."),
    "native_copilot_timeout": ("timeout", True, "Retry later or raise --provider-timeout/--deadline."),
    "native_copilot_response_too_large": ("schema_protocol", False, _REPORT),
    "native_copilot_identity_auth_or_protocol_failure": ("identity", False,
        "Owner must check the profile's native Copilot login; do not switch accounts."),
    "native_copilot_startup_failed": ("missing_runtime", True, "Retry later; check the Copilot runtime."),
    "native_copilot_version_failed": ("schema_protocol", False,
        "Installed Copilot runtime is not version-compatible; update Qman or the runtime."),
    "native_copilot_identity_failed": ("identity", False,
        "Owner must sign in as the configured Copilot account; do not switch accounts."),
    "native_copilot_quota_failed": ("provider", True, "Retry later; the quota read failed."),
    "native_copilot_schema_failed": ("schema_protocol", False, _REPORT),
    "native_copilot_cleanup_failed": ("transport", True, "Retry later; the client did not stop cleanly."),
    "native_copilot_invalid_timestamp": ("stale_or_invalid_observation", True,
        "Retry; the native observation was stale or invalid."),
    "native_copilot_invalid_or_unavailable": ("unknown", True, "Retry later."),
    # Claude OAuth usage endpoint (read-only, undocumented client credential).
    "claude_credentials_unavailable": ("auth", False,
        "Owner must sign in with Claude Code; Qman will not refresh credentials."),
    "oauth_token_expired": ("auth", False,
        "Owner must sign in with Claude Code; Qman will not refresh credentials."),
    "claude_timeout": ("timeout", True, "Retry later or raise --provider-timeout/--deadline."),
    "claude_http_error": ("provider", True, "Retry later; Claude usage could not be read."),
    "claude_response_too_large": ("schema_protocol", False, _REPORT),
    "claude_malformed_response": ("schema_protocol", False, _REPORT),
    "claude_usage_unavailable": ("provider", True, "Retry later; Claude returned no usage windows."),
    "claude_usage_invalid": ("schema_protocol", False, _REPORT),
    # Deadline and local ledger
    "deadline_exhausted": ("deadline", True, "Not attempted; retry with a larger --deadline."),
    "no_safe_noninteractive_native_quota_collector": ("unsupported", False,
        "No live collector exists for this provider; only a captured statusline can be consulted."),
    "local_ledger_not_selected": ("not_applicable", False, "Pass --db to consult a local statusline ledger."),
    "local_ledger_missing": ("missing_state", False, "Select an existing database with --db or QMAN_DB."),
    "local_ledger_locked": ("locked", True, "Retry; another process holds the database."),
    "local_ledger_unreadable": ("invalid_state", False, "Database is unreadable, corrupt or not Qman state."),
    "local_ledger_invalid": ("invalid_state", False, "Database schema or persisted content is invalid."),
    "statusline_stale": ("stale_or_invalid_observation", True,
        "Captured statusline is stale; it resumes when the client next emits one."),
    "user_report_invalid": ("invalid_state", False,
        "A locally stored user report failed validation; inspect or clear it with `qman user-report`."),
    "interrupted": ("interrupted", True, "Run was interrupted; owned child processes were stopped."),
    "unclassified_failure": ("unknown", False, _REPORT),
}


def classify(reason):
    """Return only fixed fields for an allowlisted reason."""
    if type(reason) is not str or reason not in REASONS:
        reason = "unclassified_failure"
    category, retryable, action = REASONS[reason]
    return {"reason": reason, "category": category, "retryable": retryable,
            "next_action": action}


def safe_reason(reason):
    return reason if type(reason) is str and reason in REASONS else "unclassified_failure"


def state_failure(error):
    """Classify a local-state error without exposing its message, SQL or path."""
    if isinstance(error, FileNotFoundError):
        return "database_missing", False
    if isinstance(error, PermissionError):
        return "database_unreadable", False
    if isinstance(error, sqlite3.Error):
        text = str(error).lower()
        if "locked" in text or "busy" in text:
            return "database_locked", True
        if "no such table" in text or "no such column" in text:
            return "database_schema_missing_or_outdated", False
        if "unable to open" in text:
            return "database_missing", False
        if "readonly" in text or "read-only" in text:
            return "database_read_only", False
        return "database_corrupt_or_not_sqlite", False
    if isinstance(error, OSError):
        return "database_unreadable", False
    return "database_schema_or_content_invalid", False


def ledger_reason(error):
    """Map a ledger read failure to a ``local_ledger_*`` reason."""
    code, _ = state_failure(error)
    return {"database_missing": "local_ledger_missing",
            "database_locked": "local_ledger_locked",
            "database_unreadable": "local_ledger_unreadable",
            "database_corrupt_or_not_sqlite": "local_ledger_unreadable",
            "database_schema_missing_or_outdated": "local_ledger_invalid",
            "database_read_only": "local_ledger_unreadable"}.get(code, "local_ledger_invalid")
