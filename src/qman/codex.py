"""Pure offline Codex app-server quota normalizer; no network or credentials."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite

from .models import Error, Quota

_MAX_EPOCH_SECONDS = 32_503_680_000  # 3000-01-01; excludes milliseconds.


def _number(value):
    return type(value) in (int, float) and (
        (type(value) is int and value.bit_length() <= 64)
        or (type(value) is float and isfinite(value))
    )


def _timestamp(value):
    if not _number(value) or not (0 <= value < _MAX_EPOCH_SECONDS):
        return None
    return float(value)


def _percent(value):
    # Pinned v0.163.0 schema: usedPercent is JSON integer (int32).
    if type(value) is not int or not (0 <= value <= 100):
        return None
    return float(value)


def _duration_minutes(value):
    # Pinned v0.163.0 schema: windowDurationMins is nullable int64.
    if type(value) is not int or not (0 < value <= 10_000_000):
        return None
    return float(value)


@dataclass(frozen=True)
class CodexWindow:
    """A percentage, not inferred remaining messages or tokens."""
    bucket_id: str | None
    window: str
    percent_used: float | None
    resets_at: float | None
    window_duration_mins: float | None
    duration_seconds: float | None
    observed_at: float
    stale_after: float
    source: str

    @property
    def percent_remaining(self) -> float | None:
        return None if self.percent_used is None else 100 - self.percent_used

    def quota_state(self, now: float) -> Quota:
        """Passing a reset clock does not prove availability."""
        if _timestamp(now) is None or now < self.observed_at:
            return Quota.UNKNOWN
        # Future observations cannot prove exhaustion; stale exhaustion stays latched.
        if self.percent_used == 100:
            return Quota.EXHAUSTED
        if (self.percent_used is None
                or now - self.observed_at >= self.stale_after
                or self.resets_at is not None and self.resets_at <= now):
            return Quota.UNKNOWN
        return Quota.LOW if self.percent_remaining <= 10 else Quota.AVAILABLE


@dataclass(frozen=True)
class CodexSnapshot:
    windows: tuple[CodexWindow, ...]
    observed_at: float
    stale_after: float
    source: str
    ordinary_usage_allowed: bool | None = None
    account_id: str | None = None
    sparse_update: bool | None = None

    @property
    def has_known_percent(self) -> bool:
        return any(window.percent_used is not None for window in self.windows)


def normalize_codex_rate_limits(
    payload: object, *, observed_at: float, stale_after: float,
    source: str = "synthetic_codex_app_server", input_kind: str = "auto",
) -> CodexSnapshot:
    """Normalize a pinned v0.163.0 RPC quota read or sparse update.

    `input_kind` must be `"read"` or `"update"` for bare/unwrapped
    bodies if the caller knows their provenance. Default `"auto"` only
    infers completeness from an unambiguous recognized RPC envelope.
    Ambiguous bodies retain windows for observation but have UNKNOWN
    completeness and cannot supply a permission or account attribution.
    No credentials, live transport, or admission decisions.
    """
    at = _timestamp(observed_at)
    if at is None or not _number(stale_after) or not (0 < stale_after <= 604800):
        raise ValueError("observation clock or freshness invalid")
    if type(source) is not str or not source or len(source) > 128:
        raise ValueError("source must be a bounded nonempty label")
    if input_kind not in ("auto", "read", "update") or type(input_kind) is not str:
        raise ValueError("input_kind must be auto, read or update")

    body = payload
    kind = None
    if isinstance(body, Mapping):
        # The pinned protocol permits optional JSON-RPC "2.0", but never
        # arbitrary versions. Reject malformed/contradictory envelopes.
        if "jsonrpc" in body and body["jsonrpc"] != "2.0":
            body = None
        elif "method" in body:
            if (body.get("method") != "account/rateLimits/updated"
                    or "id" in body or "result" in body or "error" in body
                    or not isinstance(body.get("params"), Mapping)):
                body = None
            else:
                body = body["params"]
                kind = "update"
        elif "result" in body:
            identifier = body.get("id")
            if (("id" in body and
                 (type(identifier) not in (str, int)
                  or type(identifier) is str and not identifier))
                    or "error" in body or "params" in body
                    or not isinstance(body.get("result"), Mapping)):
                body = None
            else:
                body = body["result"]
                kind = "read"
        elif any(key in body for key in ("error", "params", "id", "jsonrpc")):
            body = None
        else:
            kind = input_kind if input_kind != "auto" else None

        if kind is not None and input_kind != "auto" and input_kind != kind:
            body = None
            kind = None

        # A complete read and a sparse update both require a
        # RateLimitSnapshot object. Empty/null/scalar bodies cannot carry
        # a trustworthy completeness claim or positive permission.
        if kind is not None and (
            not isinstance(body, Mapping)
            or not isinstance(body.get("rateLimits"), Mapping)
        ):
            body = None
            kind = None

    permission = None
    account_id = None
    if isinstance(body, Mapping) and kind == "read":
        allowed = body.get("ordinaryUsageAllowed")
        permission = allowed if type(allowed) is bool else None
        account = body.get("accountId")
        account_id = account if type(account) is str and 0 < len(account) <= 128 else None

    windows = []
    if isinstance(body, Mapping):
        multi = body.get("rateLimitsByLimitId")
        if multi is not None:
            buckets = (
                [(name, entry) for name, entry in multi.items()
                 if type(name) is str and bool(name)]
                if isinstance(multi, Mapping) else []
            )
        else:
            single = body.get("rateLimits")
            buckets = [(single.get("limitId"), single)] if isinstance(single, Mapping) else []
        for bucket_id, entry in buckets:
            if not isinstance(entry, Mapping):
                continue
            if (bucket_id is not None and type(bucket_id) is not str
                    or isinstance(entry.get("limitId"), str)
                    and bucket_id is not None and entry["limitId"] != bucket_id):
                continue
            for name in ("primary", "secondary"):
                window = entry.get(name)
                if not isinstance(window, Mapping):
                    continue
                duration_mins = _duration_minutes(window.get("windowDurationMins"))
                windows.append(CodexWindow(
                    bucket_id=bucket_id if type(bucket_id) is str and bucket_id else None,
                    window=name,
                    percent_used=_percent(window.get("usedPercent")),
                    resets_at=_timestamp(window["resetsAt"]) if type(window.get("resetsAt")) is int else None,
                    window_duration_mins=duration_mins,
                    duration_seconds=duration_mins * 60 if duration_mins is not None else None,
                    observed_at=at,
                    stale_after=float(stale_after),
                    source=source,
                ))
    # Explicitly three-valued provenance: True=sparse, False=full read,
    # None=unknown / malformed / unwrapped without declared kind.
    sparse = kind == "update" if kind is not None else None
    return CodexSnapshot(tuple(windows), at, float(stale_after), source,
                         permission, account_id, sparse)


def classify_codex_http(status: object, *, transport: bool = False) -> Error:
    """Do not conflate authentication, permission and rate limiting."""
    if transport:
        return Error.TRANSPORT
    if type(status) is not int:
        return Error.UNKNOWN
    return {
        401: Error.AUTH, 403: Error.PERMISSION, 429: Error.RATE_LIMIT,
    }.get(status, Error.OUTAGE if 500 <= status <= 599 else Error.UNKNOWN)



def classify_codex_error(event: object) -> Error:
    """Normalize allowlisted Codex app-server structured error events only.

    Accepts error.codexErrorInfo and turn.error.codexErrorInfo.
    No message-text matching, credentials, or inference that a particular
    quota pool was exhausted. See the v2 camelCase CodexErrorInfo union.
    """
    if not isinstance(event, Mapping):
        return Error.UNKNOWN
    if "method" in event:
        # JSON-RPC notifications wrap ErrorNotification in params.
        if event.get("method") != "error" or not isinstance(event.get("params"), Mapping):
            return Error.UNKNOWN
        event = event["params"]
    error = event.get("error")
    if error is None and isinstance(event.get("turn"), Mapping):
        error = event["turn"].get("error")
    if not isinstance(error, Mapping):
        return Error.UNKNOWN
    info = error.get("codexErrorInfo")
    if type(info) is str:
        return {
            "usageLimitExceeded": Error.USAGE_EXHAUSTED,
            "contextWindowExceeded": Error.CONTEXT_OVERFLOW,
            "rateLimitExceeded": Error.RATE_LIMIT,
            "unauthorized": Error.AUTH,
            "internalServerError": Error.OUTAGE,
            "serverOverloaded": Error.OUTAGE,
        }.get(info, Error.UNKNOWN)

    if not isinstance(info, Mapping) or len(info) != 1:
        return Error.UNKNOWN
    variant, details = next(iter(info.items()))
    status_variants = {
        "httpConnectionFailed",
        "responseStreamConnectionFailed",
        "responseStreamDisconnected",
        "responseTooManyFailedAttempts",
    }
    if variant not in status_variants or not isinstance(details, Mapping):
        return Error.UNKNOWN
    status = details.get("httpStatusCode")
    if status is not None:
        # A 429 is rate limiting, not proof of subscription exhaustion.
        return classify_codex_http(status)
    if variant in {
        "httpConnectionFailed",
        "responseStreamConnectionFailed",
        "responseStreamDisconnected",
    }:
        return Error.TRANSPORT
    return Error.UNKNOWN
