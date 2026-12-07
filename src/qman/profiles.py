"""Local deployment configuration, with no bundled account identities."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import os
from pathlib import Path
import re
import tomllib


PROVIDERS = ("codex", "agy", "claude", "copilot")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_MAX_CONFIG = 131_072


def valid_id(value):
    return isinstance(value, str) and value != "all" and _ID.fullmatch(value) is not None


@dataclass(frozen=True)
class Profile:
    id: str
    provider: str
    home: str | None = None
    executable: str | None = None
    sdk: str | None = None
    expected_login: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Configuration:
    profiles: tuple[Profile, ...] = ()
    plan_facts: tuple[dict, ...] = ()

    def select(self, provider="all"):
        return tuple(p for p in self.profiles if provider in ("all", p.provider))

    def get(self, profile, provider="all"):
        return next((p for p in self.select(provider)
                     if profile == p.id or profile in p.aliases), None)


_active = ContextVar("qman_configuration", default=Configuration())


def configuration():
    return _active.get()


@contextmanager
def use_configuration(config):
    """Scope a configuration to a CLI invocation or library operation."""
    token = _active.set(config)
    try:
        yield
    finally:
        _active.reset(token)


def profile_ids(provider):
    return tuple(p.id for p in configuration().select(provider))


def profile_path(value):
    return Path.home() / value[2:] if value.startswith("~/") else Path(value)


def _location(value, parent):
    if (not isinstance(value, str) or not 1 <= len(value) <= 4096
            or not value.isprintable() or (value.startswith("~") and not value.startswith("~/"))):
        raise ValueError("invalid configuration path")
    return value if value.startswith("~/") else str(parent / value)


def load_configuration(explicit=None):
    """Use the explicit path, then QMAN_CONFIG, then the user's config directory."""
    selected = explicit if explicit is not None else os.environ.get("QMAN_CONFIG")
    if selected is not None:
        path = Path(selected).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        directory = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".config"
        path = directory / "qman/config.toml"
    try:
        with path.open("rb") as stream:
            raw = stream.read(_MAX_CONFIG + 1)
    except FileNotFoundError:
        if selected is None:
            return configuration()
        raise
    if len(raw) > _MAX_CONFIG:
        raise ValueError("configuration too large")
    data = tomllib.loads(raw.decode("utf-8"))
    version = data.get("version", 1)
    if (set(data) - {"version", "profiles", "account_plan_facts"}
            or type(version) is not int or version != 1):
        raise ValueError("unsupported configuration schema")
    rows = data.get("profiles", [])
    if not isinstance(rows, list) or len(rows) > 32:
        raise ValueError("invalid profiles")
    profiles = []
    names = set()
    common = {"id", "provider", "aliases", "home"}
    fields = {
        "codex": {"executable", "expected_login"},
        "copilot": {"executable", "expected_login", "sdk"},
        "claude": set(),
        "agy": {"executable"},
    }
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid profile")
        provider, name = row.get("provider"), row.get("id")
        if not isinstance(provider, str) or provider not in fields or set(row) - common - fields[provider]:
            raise ValueError("invalid profile provider or field")
        aliases = row.get("aliases", [])
        if not isinstance(aliases, list) or len(aliases) > 16:
            raise ValueError("invalid profile aliases")
        profile_names = (name, *aliases)
        if (not all(valid_id(n) for n in profile_names)
                or len(set(profile_names)) != len(profile_names)
                or names.intersection(profile_names)):
            raise ValueError("invalid or duplicate profile name")
        names.update(profile_names)
        login = row.get("expected_login")
        if login is not None and (not isinstance(login, str) or not 1 <= len(login) <= 320
                                  or any(ord(c) < 33 or ord(c) > 126 for c in login)):
            raise ValueError("invalid expected login")
        if provider == "copilot" and (login is None or "executable" not in row):
            raise ValueError("Copilot requires an executable and expected login")
        if provider == "agy" and "executable" not in row:
            raise ValueError("Antigravity requires an executable")
        paths = {k: _location(row[k], path.absolute().parent)
                 for k in ("home", "executable", "sdk") if k in row}
        profiles.append(Profile(name, provider, expected_login=login, aliases=tuple(aliases), **paths))
    facts = data.get("account_plan_facts", [])
    # Reuse the plan validator. A local profile file is a separate trust source
    # from an API-price catalog supplied to a consultation.
    from .model_cards import _validate
    _validate({"models": [], "account_plan_facts": facts}, trusted_account_plans=True)
    identities = {(p.provider, p.id) for p in profiles}
    if any((fact["provider"], fact["profile"]) not in identities for fact in facts):
        raise ValueError("account plan requires a configured profile")
    return Configuration(tuple(profiles), tuple(facts))
