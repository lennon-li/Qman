"""Immutable input models. Times are UTC epoch seconds; secrets are never inputs."""

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite


def valid_string_tuple(value):
    return type(value) is tuple and all(type(item) is str and bool(item) for item in value)


def valid_nonnegative_number(value):
    """Reject malformed/oversized numeric data without float conversion overflow."""
    return type(value) in (int, float) and value >= 0 and (type(value) is int and value.bit_length() <= 1023 or type(value) is float and isfinite(value))


class Auth(StrEnum):
    READY = "ready"
    EXPIRING = "expiring"
    EXPIRED = "expired"
    UNKNOWN = "unknown"
    DISABLED = "disabled"


class Quota(StrEnum):
    AVAILABLE = "available"
    LOW = "low"
    EXHAUSTED = "exhausted"
    UNKNOWN = "unknown"


class Quality(StrEnum):
    AUTHORITATIVE = "authoritative"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class Error(StrEnum):
    AUTH = "auth"
    PERMISSION = "permission"
    RATE_LIMIT = "rate_limit"
    USAGE_EXHAUSTED = "usage_exhausted"
    CONTEXT_OVERFLOW = "context_overflow"
    OUTAGE = "outage"
    TRANSPORT = "transport"
    MALFORMED = "malformed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Account:
    id: str
    provider: str
    alias: str
    models: tuple[str, ...]
    machines: tuple[str, ...]
    clients: tuple[str, ...]
    enabled: bool = True
    authorized: bool = False
    max_concurrency: int = 1
    credential_reference: str | None = None

    def __post_init__(self):
        if any(type(v) is not str or not v for v in (self.id, self.provider, self.alias)):
            raise ValueError("account identity is required")
        if any(not valid_string_tuple(v) for v in (self.models, self.machines, self.clients)):
            raise ValueError("account scope collections must contain strings")
        if type(self.enabled) is not bool or type(self.authorized) is not bool:
            raise ValueError("account permission flags must be boolean")
        if type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")


@dataclass(frozen=True)
class Location:
    account_id: str
    machine: str
    client: str
    auth: Auth = Auth.UNKNOWN
    checked_at: float = 0
    expires_at: float | None = None

    def __post_init__(self):
        if any(type(v) is not str or not v for v in (self.account_id, self.machine, self.client)):
            raise ValueError("location identity is required")
        object.__setattr__(self, "auth", Auth(self.auth))
        if (self.checked_at is None or any(v is not None and (not valid_nonnegative_number(v))
               for v in (self.checked_at, self.expires_at))):
            raise ValueError("location times must be finite and nonnegative")


@dataclass(frozen=True)
class Pool:
    id: str
    account_id: str
    models: tuple[str, ...]
    window: str
    scope: str = "subscription"
    reset_semantics: str = "unknown"

    def __post_init__(self):
        if any(type(v) is not str or not v for v in (self.id, self.account_id, self.window)):
            raise ValueError("pool identity is required")
        if not valid_string_tuple(self.models):
            raise ValueError("pool models must be a string collection")


@dataclass(frozen=True)
class Observation:
    pool_id: str
    remaining: float | None
    limit: float | None
    reset_at: float | None
    source: str
    quality: Quality
    observed_at: float
    stale_after: float

    def __post_init__(self):
        if type(self.pool_id) is not str or not self.pool_id:
            raise ValueError("observation pool identity is required")
        object.__setattr__(self, "quality", Quality(self.quality))
        values = (self.remaining, self.limit, self.reset_at, self.observed_at, self.stale_after)
        if (self.observed_at is None or self.stale_after is None or
                any(v is not None and (not valid_nonnegative_number(v)) for v in values)):
            raise ValueError("observation values must be finite and nonnegative")
        if self.limit is not None and self.remaining is not None and self.remaining > self.limit:
            raise ValueError("remaining cannot exceed limit")


@dataclass(frozen=True)
class Request:
    provider: str
    model: str
    machine: str
    client: str
    session: str
    approved: tuple[tuple[str, str], ...]
    preferred_account: str | None = None
    allow_unknown: bool = False
    auth_max_age: float = 300


@dataclass(frozen=True)
class Decision:
    provider: str
    model: str
    account_id: str | None
    reason: str
    quality: Quality
    alternatives: tuple[str, ...] = ()
    rejected: tuple[tuple[str, str], ...] = ()
    lease_id: str | None = None


def quota_state(observation: Observation | None, now: float) -> Quota:
    if not valid_nonnegative_number(now):
        return Quota.UNKNOWN
    if observation is None:
        return Quota.UNKNOWN
    # A future observation or unknown-quality measurement cannot confirm exhaustion.
    if observation.observed_at > now or observation.quality == Quality.UNKNOWN:
        return Quota.UNKNOWN
    # Exhaustion requires a fresh probe to clear, even after an estimated reset.
    if observation.remaining == 0:
        return Quota.EXHAUSTED
    if (observation.remaining is None
            or now - observation.observed_at >= observation.stale_after
            or (observation.reset_at is not None and observation.reset_at <= now)):
        return Quota.UNKNOWN
    if observation.limit and observation.remaining / observation.limit <= 0.1:
        return Quota.LOW
    return Quota.AVAILABLE
