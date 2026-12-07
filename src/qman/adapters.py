"""Only a synthetic adapter is implemented. No live provider integrations."""

from dataclasses import dataclass
from typing import Protocol

from .models import Auth, Error


@dataclass(frozen=True)
class Result:
    status: str
    auth: Auth = Auth.UNKNOWN


class Adapter(Protocol):
    capabilities: frozenset[str]

    def auth_check(self) -> Result: ...
    def auth_refresh(self) -> Result: ...
    def quota_read(self) -> Result: ...
    def reset_read(self) -> Result: ...
    def usage_read(self) -> Result: ...
    def error_classify(self, status: int | None, *, transport: bool = False) -> Error: ...
    def login_instructions(self) -> str: ...


@dataclass
class MockAdapter:
    """401 semantics here describe a fixture, never an inferred provider contract."""

    verified: bool = False
    capabilities = frozenset({"auth_check", "error_classify", "login_instructions"})

    def auth_check(self) -> Result:
        return Result("verified" if self.verified else "unknown",
                      Auth.READY if self.verified else Auth.UNKNOWN)

    def auth_refresh(self) -> Result:
        return Result("unsupported")

    def quota_read(self) -> Result:
        return Result("unsupported")

    def reset_read(self) -> Result:
        return Result("unsupported")

    def usage_read(self) -> Result:
        return Result("unsupported")

    def error_classify(self, status: int | None, *, transport: bool = False) -> Error:
        if transport:
            return Error.TRANSPORT
        if status is not None and type(status) is not int:
            return Error.UNKNOWN
        if status == 401:
            return Error.AUTH
        if status == 403:
            return Error.PERMISSION
        if status == 429:
            return Error.RATE_LIMIT
        if status is not None and 500 <= status < 600:
            return Error.OUTAGE
        return Error.UNKNOWN

    def login_instructions(self) -> str:
        return "Synthetic only: set MockAdapter(verified=True), then verify this location."
