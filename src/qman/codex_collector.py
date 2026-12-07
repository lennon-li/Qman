"""Bounded on-demand Codex app-server quota reads. Tokens stay inside Codex.

Only initialize, initialized, account/read and account/rateLimits/read are sent.
Codex-managed renewal requires explicit consent. No login, threads, inference,
reset-credit consumption, routing, direct HTTP, or credential-file access.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import re
import selectors
import subprocess
import time

from .codex import CodexSnapshot, classify_codex_error, normalize_codex_rate_limits
from . import __version__
from .process_cleanup import stop_process_group
from .profiles import configuration, profile_path

VERSION = "0.163.0"
BINARY_SHA256 = "399ff69c431c066e40de318fba45c2b07f45a76b19939d247ee4828fc70c4215"
HASH_CHUNK = 1024 * 1024
# stop_process_group waits up to 2 s after SIGTERM before SIGKILL, so cleanup
# after the deadline is bounded by about 2 s when a child ignores SIGTERM
# (measured in tests; a cooperative child exits in milliseconds).
CLEANUP_GRACE_SECONDS = 2.0
MAX_BYTES = 1024 * 1024
MAX_LINE = 256 * 1024
MAX_MESSAGES = 128
LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_ALLOWED = {"initialize", "account/read", "account/rateLimits/read"}


class CollectionError(Exception):
    """Only fixed categories escape; never expose a provider message or stderr."""
    def __init__(self, reason, category="unknown"):
        super().__init__(reason)
        self.reason = reason
        self.category = category


@dataclass(frozen=True)
class VerifiedRead:
    profile: str
    provider_account_id: str
    user_digest: str
    snapshot: CodexSnapshot


def collection_support():
    return {"supported": True, "reviewed_cli_version": VERSION,
            "method": "account/rateLimits/read", "on_demand_only": True,
            "managed_refresh_requires_consent": True}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate field")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("invalid JSON constant")


def _rpc_error(error):
    # Generic RPC errors often hide HTTP status in free-form messages. Do not
    # parse those messages. Only documented structured CodexErrorInfo counts.
    info = error.get("data") if type(error) is dict else None
    category = classify_codex_error({"error": info}).value
    raise CollectionError("provider_error", category)


class _RPC:
    def __init__(self, proc, deadline):
        self.proc, self.deadline = proc, deadline
        self.buffer = b""
        self.total = self.messages = self.identifier = 0
        self.selector = selectors.DefaultSelector()
        self.selector.register(proc.stdout, selectors.EVENT_READ)

    def _send(self, value):
        try:
            self.proc.stdin.write(json.dumps(value, allow_nan=False).encode() + b"\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise CollectionError("transport_failed", "transport") from None

    def initialized(self):
        self._send({"method": "initialized"})

    def _read(self):
        while b"\n" not in self.buffer:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise CollectionError("timeout", "transport")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise CollectionError("transport_closed", "transport")
            self.total += len(chunk)
            self.buffer += chunk
            if self.total > MAX_BYTES or len(self.buffer.split(b"\n", 1)[0]) > MAX_LINE:
                raise CollectionError("response_too_large", "malformed")
        line, self.buffer = self.buffer.split(b"\n", 1)
        self.messages += 1
        if len(line) > MAX_LINE or self.messages > MAX_MESSAGES:
            raise CollectionError("response_too_large", "malformed")
        try:
            value = json.loads(line, object_pairs_hook=_unique, parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise CollectionError("malformed_response", "malformed") from None
        if type(value) is not dict or value.get("jsonrpc", "2.0") != "2.0":
            raise CollectionError("malformed_response", "malformed")
        return value

    def call(self, method, params):
        if method not in _ALLOWED:
            raise CollectionError("method_not_allowed", "permission")
        self.identifier += 1
        self._send({"id": self.identifier, "method": method, "params": params})
        while True:
            if time.monotonic() >= self.deadline:
                raise CollectionError("timeout", "transport")
            value = self._read()
            if "method" in value:
                if "id" in value:
                    # Never answer a server request for tokens, approvals, or tools.
                    raise CollectionError("unexpected_server_request", "permission")
                if "result" in value or "error" in value:
                    raise CollectionError("malformed_response", "malformed")
                if value["method"] == "account/updated":
                    # Native startup/managed renewal can publish the existing
                    # ChatGPT mode. This event carries no user identity; only
                    # the surrounding account reads and pinned binding prove it.
                    params = value.get("params")
                    if type(params) is not dict or params.get("authMode") != "chatgpt":
                        raise CollectionError("identity_changed", "auth")
                continue  # sparse notifications never enter the ledger
            if (type(value.get("id")) is not int or value["id"] != self.identifier
                    or ("result" in value) == ("error" in value)):
                raise CollectionError("malformed_response", "malformed")
            if "error" in value:
                _rpc_error(value["error"])
            result = value["result"]
            if type(result) is not dict:
                raise CollectionError("malformed_response", "malformed")
            return result


def _binary(deadline=None, executable=None):
    """Verify the pinned binary, honouring a shared monotonic deadline.

    The deadline is checked before every chunk, so a slow disk or hasher stops
    at the next chunk boundary. A single blocked ``read`` cannot be interrupted;
    that is the documented limit of the bound, not hidden.
    """
    executable = (profile_path(executable) if executable else
                  Path.home() / ".codex/packages/standalone/releases" /
                  (VERSION + "-x86_64-unknown-linux-musl/bin/codex"))
    try:
        digest = sha256()
        with executable.open("rb") as handle:
            if os.fstat(handle.fileno()).st_size > 512 * 1024 * 1024:
                raise CollectionError("unsupported_binary")
            remaining = 512 * 1024 * 1024 + 1
            while remaining:
                if deadline is not None and time.monotonic() >= deadline:
                    raise CollectionError("timeout", "transport")
                chunk = handle.read(min(HASH_CHUNK, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining == 0:
                raise CollectionError("unsupported_binary")
        if digest.hexdigest() != BINARY_SHA256:
            raise CollectionError("unsupported_binary")
    except OSError:
        raise CollectionError("unsupported_binary") from None
    return executable


@contextmanager
def _connection(profile, timeout):
    # One monotonic deadline covers hashing, startup and every RPC. Cleanup
    # happens after it; see CLEANUP_GRACE_SECONDS.
    deadline = time.monotonic() + timeout
    selected = configuration().get(profile, "codex")
    executable = _binary(deadline, selected.executable)
    if time.monotonic() >= deadline:
        raise CollectionError("timeout", "transport")
    home = profile_path(selected.home or "~/.codex")
    if not home.is_dir() or home.is_symlink():
        raise CollectionError("profile_unavailable", "auth")
    # Credentials and auth override environment variables are NOT inherited.
    # Each native client reads its own existing credential store itself.
    env = {key: os.environ[key] for key in (
        "PATH", "HOME", "USER", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR") if key in os.environ}
    env.update(CODEX_HOME=str(home), RUST_LOG="off")
    proc = None
    rpc = None
    try:
        proc = subprocess.Popen(
            [str(executable), "app-server", "--listen", "stdio://",
             "-c", "analytics.enabled=false"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd="/tmp", start_new_session=True,
        )
        rpc = _RPC(proc, deadline)
        init = rpc.call("initialize", {"clientInfo": {
            "name": "qman", "title": "Qman quota monitor", "version": __version__}})
        if init.get("codexHome") != str(home):
            raise CollectionError("profile_mismatch", "auth")
        rpc.initialized()
        yield rpc
    except (OSError, subprocess.SubprocessError):
        raise CollectionError("transport_failed", "transport") from None
    finally:
        if rpc is not None:
            rpc.selector.close()
        if proc is not None:
            try:
                stop_process_group(proc)
            finally:
                for stream in (proc.stdin, proc.stdout):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass  # a failed pipe must not mask the classified failure


def _identity(body, expected_login=None):
    account = body.get("account")
    if account is None:
        raise CollectionError("authentication_required", "auth")
    if type(account) is not dict or account.get("type") != "chatgpt":
        raise CollectionError("unsupported_auth", "auth")
    email = account.get("email")
    if (type(email) is not str or not 0 < len(email) <= 320
            or any(ord(c) < 33 or ord(c) > 126 for c in email)):
        raise CollectionError("identity_unavailable", "auth")
    if expected_login and email.casefold() != expected_login.casefold():
        raise CollectionError("account_mismatch", "auth")
    # Do not persist or display the account email.
    return sha256(email.casefold().encode()).hexdigest()


def _validate_quota(body):
    identity = body.get("accountId")
    if type(identity) is not str or not LABEL.fullmatch(identity):
        raise CollectionError("identity_unavailable", "auth")
    if type(body.get("rateLimits")) is not dict:
        raise CollectionError("malformed_response", "malformed")
    permission = body.get("ordinaryUsageAllowed")
    if permission is not None and type(permission) is not bool:
        raise CollectionError("malformed_response", "malformed")
    multi = body.get("rateLimitsByLimitId")
    if multi is not None:
        if type(multi) is not dict or len(multi) > 64:
            raise CollectionError("malformed_response", "malformed")
        buckets = multi.items()
    else:
        buckets = [(body["rateLimits"].get("limitId"), body["rateLimits"])]
    for name, bucket in buckets:
        if (type(name) is not str or not LABEL.fullmatch(name) or type(bucket) is not dict
                or bucket.get("limitId") not in (None, name)):
            raise CollectionError("malformed_response", "malformed")
        for field in ("primary", "secondary"):
            window = bucket.get(field)
            if window is None:
                continue
            if type(window) is not dict:
                raise CollectionError("malformed_response", "malformed")
            used = window.get("usedPercent")
            if type(used) is not int or not 0 <= used <= 100:
                raise CollectionError("malformed_response", "malformed")
            for key, maximum in (("windowDurationMins", 10_000_000), ("resetsAt", 32_503_680_000)):
                value = window.get(key)
                if value is not None and (type(value) is not int or not 0 <= value < maximum
                                          or key == "windowDurationMins" and value == 0):
                    raise CollectionError("malformed_response", "malformed")
    return identity


def collect_profile(profile, *, allow_managed_refresh=False, timeout=20, stale_after=300):
    if allow_managed_refresh is not True:
        raise CollectionError("managed_refresh_consent_required", "permission")
    selected = configuration().get(profile, "codex")
    if selected is None:
        raise CollectionError("unknown_profile")
    profile = selected.id
    if (type(timeout) not in (int, float) or not isfinite(timeout) or not 0 < timeout <= 30
            or type(stale_after) not in (int, float) or not isfinite(stale_after)
            or not 0 < stale_after <= 604800):
        raise CollectionError("invalid_bounds")
    with _connection(profile, timeout) as rpc:
        first = _identity(rpc.call("account/read", {"refreshToken": False}), selected.expected_login)
        # Request-start time conservatively ages the read, rather than making
        # a delayed response appear fresh at completion.
        observed_at = time.time()
        body = rpc.call("account/rateLimits/read", {
            "excludeResetCreditDetails": True, "supportsLunaReserve": False})
        identity = _validate_quota(body)
        last = _identity(rpc.call("account/read", {"refreshToken": False}), selected.expected_login)
        if first != last:
            raise CollectionError("identity_changed", "auth")
    snapshot = normalize_codex_rate_limits(
        body, input_kind="read", observed_at=observed_at, stale_after=stale_after,
        source="codex_app_server_0.163.0",
    )
    if not snapshot.windows:
        raise CollectionError("quota_unavailable")
    # Only the normalized allowlisted fields leave this boundary. Raw RPCs,
    # display banners, errors, email, credit details and stderr never persist.
    return VerifiedRead(profile, identity, first, snapshot)
