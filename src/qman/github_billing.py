"""Bounded one-shot GitHub Copilot billing lookup, never an allowance probe.

Native gh CLI supplies its own auth. Qman never reads tokens, prints raw GitHub
errors, or infers individual quota from billed consumption.
"""
import json
import os
import re
import selectors
import subprocess
from time import monotonic

from .process_cleanup import stop_process_group

from .external_usage import (
    parse_copilot_org, parse_copilot_user, store_external, decode_json,
)

_MAX_RESPONSE = 2 * 1024 * 1024
# GitHub's `/user` response is the source of the authenticated billing
# principal. Some GitHub-compatible hosts include underscores in logins, so
# permit that path-safe character while still rejecting separators/control
# characters and bounding the segment length.
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}\Z")


def _collect(store, *, scope, principal, profile, year, month, now, timeout=15):
    if (scope not in ("organization", "personal_user")
            or type(principal) is not str or not IDENTIFIER.fullmatch(principal)
            or type(year) is not int or not 2020 <= year <= 2100
            or type(month) is not int or not 1 <= month <= 12
            or type(timeout) not in (int, float) or not 1 <= timeout <= 30):
        raise ValueError("invalid GitHub billing scope")
    endpoint = (f"/organizations/{principal}/settings/billing/ai_credit/usage"
                if scope == "organization" else
                f"/users/{principal}/settings/billing/ai_credit/usage")
    endpoint += f"?year={year}&month={month}"
    args = ["gh", "api", "--method", "GET", "-H",
            "Accept: application/vnd.github+json", "-H",
            "X-GitHub-Api-Version: 2026-03-10", endpoint]
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                close_fds=True, start_new_session=True)
        try:
            deadline = monotonic() + timeout
            output = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("github billing read timed out")
                    if not selector.select(remaining):
                        raise TimeoutError("github billing read timed out")
                    part = os.read(proc.stdout.fileno(), min(65536, _MAX_RESPONSE+1-len(output)))
                    if not part:
                        break
                    output.extend(part)
                    if len(output) > _MAX_RESPONSE:
                        raise ValueError("oversized GitHub billing response")
            if proc.wait(timeout=max(.01, deadline-monotonic())) != 0:
                return {"outcome": "unavailable", "reason": "gh_auth_scope_network_or_api_failure"}
            stdout = bytes(output)
        finally:
            stop_process_group(proc)
            proc.stdout.close()
    except (FileNotFoundError, PermissionError):
        return {"outcome": "unavailable", "reason": "github_cli_not_available"}
    except (OSError, TimeoutError, subprocess.TimeoutExpired):
        return {"outcome": "unavailable", "reason": "github_cli_timeout_or_transport"}
    except ValueError:
        return {"outcome": "unavailable", "reason": "github_billing_response_oversized"}
    try:
        payload = decode_json(stdout)
        billing = (parse_copilot_org(payload, principal, year, month)
                   if scope == "organization" else
                   parse_copilot_user(payload, principal, year, month))
        source = ("github_org_ai_credit_usage" if scope == "organization"
                  else "github_user_ai_credit_usage")
        result = store_external(store, provider="copilot", profile=profile,
                                source=source, windows=[], billing=billing,
                                now=now, stale_after=3600)
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        return {"outcome": "unavailable", "reason": "github_billing_schema_unverified"}
    return {"outcome": "ok", "ingestion": result, "source": source,
            "scope": scope, "period": f"{year:04d}-{month:02d}",
            "account_attribution": ("personal_billing_principal_only" if
                                    scope == "personal_user" else
                                    "unverified_organization_aggregate")}


def collect_copilot_org(store, *, org, profile, year, month, now, timeout=15):
    return _collect(store, scope="organization", principal=org, profile=profile,
                    year=year, month=month, now=now, timeout=timeout)


def collect_copilot_user(store, *, username, profile, year, month, now, timeout=15):
    return _collect(store, scope="personal_user", principal=username,
                    profile=profile, year=year, month=month, now=now, timeout=timeout)
