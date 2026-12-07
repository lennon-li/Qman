"""Read Claude Code's OAuth usage meter without refreshing credentials.

This endpoint is undocumented and its response is treated as an allowlisted,
best-effort client report. The access token is held only long enough to make a
single GET and is never returned, persisted, or included in an error.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import json
import socket
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from .external_usage import MAX_BYTES, decode_json
from .profiles import configuration, profile_path

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
SOURCE = "claude_oauth_usage"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def urlopen(request, *, timeout):
    # Keep the bearer credential on the usage endpoint's origin.
    return build_opener(HTTPSHandler(), _NoRedirect()).open(request, timeout=timeout)


class ClaudeCollectionError(ValueError):
    """Fixed, non-sensitive reason code."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ClaudeRead:
    observed_at: float
    windows: tuple


def _error(reason):
    raise ClaudeCollectionError(reason) from None


def _credentials(path):
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            _error("claude_credentials_unavailable")
        payload = decode_json(raw)
        oauth = payload.get("claudeAiOauth") if type(payload) is dict else None
        token = oauth.get("accessToken") if type(oauth) is dict else None
        expiry = oauth.get("expiresAt") if type(oauth) is dict else None
        if (type(token) is not str or not token or len(token) > 16384
                or type(expiry) not in (int, float) or expiry < 0
                or expiry > 32_503_680_000_000 or not isfinite(expiry)):
            _error("claude_credentials_unavailable")
        return token, float(expiry) / 1000
    except ClaudeCollectionError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        _error("claude_credentials_unavailable")


def _window(name, value):
    if value is None:
        return None
    if type(value) is not dict:
        _error("claude_usage_invalid")
    used = value.get("utilization")
    reset = value.get("resets_at")
    if (type(used) not in (int, float) or not 0 <= used <= 100
            or not isfinite(used)):
        _error("claude_usage_invalid")
    if reset is None and used == 0:
        epoch = None
    else:
        if type(reset) is not str or not 1 <= len(reset) <= 64:
            _error("claude_usage_invalid")
        try:
            parsed = datetime.fromisoformat(reset.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                _error("claude_usage_invalid")
            epoch = parsed.astimezone(timezone.utc).timestamp()
            if not isfinite(epoch) or epoch < 0:
                _error("claude_usage_invalid")
        except (ValueError, OverflowError, OSError):
            _error("claude_usage_invalid")
    return {"bucket_id": name, "window": name, "used_percent": float(used),
            "remaining_percent": 100.0 - float(used), "resets_at": epoch}


def _read_json(response):
    try:
        body = response.read(MAX_BYTES + 1)
    except (socket.timeout, TimeoutError):
        _error("claude_timeout")
    except Exception:
        _error("claude_malformed_response")
    if len(body) > MAX_BYTES:
        _error("claude_response_too_large")
    try:
        value = decode_json(body)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        _error("claude_malformed_response")
    if type(value) is not dict:
        _error("claude_malformed_response")
    return value


def collect(*, timeout, profile=None, credentials_path=None, opener=None, now=None):
    """Return only the two known usage windows; never refresh or write auth."""
    import time
    if credentials_path is None:
        selected = configuration().get(profile, "claude")
        if selected is None:
            _error("profile_not_configured")
        client_home = profile_path(selected.home or "~/.claude")
        credentials_path = client_home / ".credentials.json"
    if opener is None:
        opener = urlopen
    token, expires_at = _credentials(credentials_path)
    current = time.time() if now is None else now
    if expires_at <= current:
        _error("oauth_token_expired")
    request = Request(USAGE_URL, headers={
        "Authorization": "Bearer " + token,
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
    }, method="GET")
    try:
        response = opener(request, timeout=timeout)
    except HTTPError as exc:
        # HTTPError may carry provider content; it is intentionally discarded.
        try:
            exc.close()
        except Exception:
            pass
        _error("claude_http_error")
    except (socket.timeout, TimeoutError):
        _error("claude_timeout")
    except URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            _error("claude_timeout")
        _error("claude_http_error")
    except Exception:
        _error("claude_http_error")
    try:
        status = getattr(response, "status", getattr(response, "code", None))
        if status != 200:
            _error("claude_http_error")
        payload = _read_json(response)
    finally:
        try:
            response.close()
        except Exception:
            pass
    windows = tuple(w for name in ("five_hour", "seven_day")
                    if (w := _window(name, payload.get(name))) is not None)
    if not windows:
        _error("claude_usage_unavailable")
    return ClaudeRead(float(current), windows)
