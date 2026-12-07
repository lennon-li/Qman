"""Qman-owned, dated model references. No entitlement, routing or source refresh.

The public loader returns unmodified catalog data or raises ValueError. Callers
may report unavailable evidence, but must never fall back from a bad override.
"""
from datetime import date
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat

MAX_MODEL_CARDS_BYTES = 512 * 1024

# Explicit compatibility selectors, also usable with legacy external catalogs.
# Do not derive model identity by stripping punctuation or guessing versions.
RUNTIME_MODEL_ALIASES = {
    "gpt-6.2-astra": ("OpenAI", "GPT-6.2 Astra"),
    # Legacy selectors are recognized only for external historical cost catalogs.
    # They do not reintroduce superseded models into Qman packaged cards.
    "gpt-6-astra": ("OpenAI", "GPT-6 Astra"),
    "gpt-6.1-sol": ("OpenAI", "GPT-6.1 Sol"),
    "gpt-6.2-sol": ("OpenAI", "GPT-6.2 Sol"),
    "gpt-6-luna": ("OpenAI", "GPT-6 Luna"),
    "gpt-6.1-terra": ("OpenAI", "GPT-6.1 Terra"),
    "claude-fable-5.1": ("Claude", "Claude Fable 5.1"),  # Historical external catalogs
    "claude-fable-5.2": ("Claude", "Claude Fable 5.2"),
    "claude-opus-5.5": ("Claude", "Claude Opus 5.5"),
    "claude-sonnet-5.5": ("Claude", "Claude Sonnet 5.5"),
    "claude-haiku-5.5": ("Claude", "Claude Haiku 5.5"),
    "gemini-4-hydrogen": ("Gemini", "Gemini 4 Hydrogen"),
    "gemini-4-neon": ("Gemini", "Gemini 4 Neon"),
    "gemini-4-argon": ("Gemini", "Gemini 4 Argon"),
    "gemini-4-carbon": ("Gemini", "Gemini 4 Carbon"),
    "gemini-3.8-flash": ("Gemini", "Gemini 3.8 Flash"),
    "gemini-3.1-pro-preview": ("Gemini", "Gemini 3.1 Pro Preview"),
}


def default_model_cards_path():
    """Prefer the Qman-managed catalog when it exists, otherwise use package data."""
    managed = Path.home() / ".local/state/qman/model-cards.json"
    return managed if os.path.lexists(managed) else Path(__file__).parent / "data" / "model-cards.json"


def normalize_vendor(value):
    """Normalize vendor labels, never account-service names such as Copilot."""
    return {"claude": "anthropic", "gemini": "google"}.get(value.casefold(), value.casefold())


def resolve_model_vendor(model, explicit=None):
    """Resolve only explicit vendors or exact reserved aliases, never accounts."""
    return explicit if explicit is not None else RUNTIME_MODEL_ALIASES.get(model, (None,))[0]


def pricing_status(payload, row):
    if row.get("price_check_status") == "not_in_catalog":
        return "not_in_current_catalog"
    if (row.get("input_usd_per_million") is None
            or row.get("output_usd_per_million") is None):
        return "unavailable"
    return "dated_reference_unverified" if payload.get("as_of") else "undated_reference_unverified"


def _text(value, limit=2000):
    if (type(value) is not str or not 0 < len(value) <= limit
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise ValueError("invalid model card text")


def validate_selector(value):
    if value is not None:
        _text(value, 200)


def _date(value, *, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value) is None:
        raise ValueError("invalid model card date")
    date.fromisoformat(value)


def _numeric_key(key):
    return ("usd" in key or key in ("intelligence_index", "price", "score")
            or key.endswith(("_tokens", "_limit", "_rate")))


def _validate_tree(value, depth=0, key=""):
    if depth > 12:
        raise ValueError("model card nesting too deep")
    if _numeric_key(key):
        if value is None:
            return
        if type(value) not in (int, float) or not isfinite(value) or value < 0:
            raise ValueError("invalid model card number")
        if key.endswith("usd_per_million") and value > 1_000_000:
            raise ValueError("model card rate exceeds safety bound")
    if type(value) is dict:
        for name, child in value.items():
            _text(name, 200)
            _validate_tree(child, depth + 1, name)
    elif type(value) is list:
        if len(value) > 1000:
            raise ValueError("too many model card entries")
        for child in value:
            _validate_tree(child, depth + 1)
    elif type(value) is str:
        _text(value, 16000)
    elif type(value) in (int, float):
        if not isfinite(value) or value < 0:
            raise ValueError("invalid model card number")
    elif value is not None and type(value) is not bool:
        raise ValueError("invalid model card type")
    if key in ("as_of", "promo_end", "go_pricing_verified", "source_as_of", "imported_on") or key.endswith("_date"):
        _date(value, nullable=key == "promo_end")


def _validate(payload, *, trusted_account_plans=False):
    if type(payload) is not dict or type(payload.get("models")) is not list:
        raise ValueError("invalid model catalog")
    _validate_tree(payload)
    if "account_plan_facts" in payload:
        facts = payload["account_plan_facts"]
        if type(facts) is not list:
            raise ValueError("invalid account plan facts")
        identities = set()
        for fact in facts:
            if type(fact) is not dict:
                raise ValueError("invalid account plan fact")
            for key in ("provider", "profile", "plan_kind", "source"):
                _text(fact.get(key), 200)
            identity = (fact["provider"], fact["profile"])
            if identity in identities:
                raise ValueError("duplicate account plan identity")
            identities.add(identity)
            _date(fact.get("confirmed_on"))
            for key in ("five_hour_window", "provider_verified"):
                if type(fact.get(key)) is not bool:
                    raise ValueError("invalid account plan flag")
            windows = fact.get("reset_windows")
            if type(windows) is not list or len(windows) != 1:
                raise ValueError("invalid account plan reset windows")
            window = windows[0]
            if type(window) is not dict:
                raise ValueError("invalid account plan window")
            _text(window.get("window"), 200)
            supported = {
                "monthly_ai_credits": ("monthly", None),
                "academic_research": ("weekly", 10080),
            }
            expected = supported.get(fact["plan_kind"])
            if trusted_account_plans and (expected is None or window["window"] != expected[0]
                    or fact["five_hour_window"] is not False
                    or fact["provider_verified"] is not False
                    or fact["source"] != "owner_reported"
                    or (expected[1] is None and "duration_minutes" in window)
                    or (expected[1] is not None and
                        window.get("duration_minutes") != expected[1])):
                raise ValueError("unsupported or contradictory owner plan")
            if "monthly_credit_allowance" in fact:
                allowance = fact["monthly_credit_allowance"]
                if ((trusted_account_plans and fact["plan_kind"] != "monthly_ai_credits")
                        or type(allowance) is not dict
                        or set(allowance) != {"credits", "native_bucket", "native_limit_units",
                                              "percentage_sufficient", "absolute_balance_known"}
                        or any(type(allowance[k]) is not int or isinstance(allowance[k], bool)
                               or not 0 < allowance[k] <= 1_000_000_000
                               for k in ("credits", "native_limit_units"))
                        or allowance["credits"] != allowance["native_limit_units"]
                        or type(allowance["native_bucket"]) is not str
                        or not 0 < len(allowance["native_bucket"]) <= 100
                        or allowance["percentage_sufficient"] is not True
                        or allowance["absolute_balance_known"] is not False):
                    raise ValueError("invalid monthly credit allowance")
            if "duration_minutes" in window and (
                    type(window["duration_minutes"]) is not int
                    or not 0 < window["duration_minutes"] <= 10_000_000):
                raise ValueError("invalid account plan duration")
    for key in ("baseline", "benchmark", "go_source", "go_catalog", "go_pricing_note"):
        if key in payload:
            _text(payload[key], 16000)
    for key in ("ownership", "import_provenance", "go_plans", "runtime_selector_aliases"):
        if key in payload and type(payload[key]) is not dict:
            raise ValueError("invalid model catalog metadata")
    if "ownership" in payload:
        ownership = payload["ownership"]
        _text(ownership.get("owner"), 200)
        for key in ("role", "policy_owner"):
            if key in ownership:
                _text(ownership[key], 200)
        if "reference_only" in ownership and type(ownership["reference_only"]) is not bool:
            raise ValueError("invalid model ownership metadata")
    if "import_provenance" in payload:
        for key in ("source", "source_as_of"):
            _text(payload["import_provenance"].get(key))
        _date(payload["import_provenance"]["source_as_of"])
    for plan in payload.get("go_plans", {}).values():
        if type(plan) is not dict or "usd_per_month" not in plan:
            raise ValueError("invalid plan reference")
    for row in payload["models"]:
        if type(row) is not dict:
            raise ValueError("invalid model card")
        for key in ("provider", "model", "route"):
            _text(row.get(key), 200)
        for key in ("effort", "notes", "go_id", "agy_id", "price_source", "benchmark_source", "benchmark"):
            if key in row and row[key] is not None:
                _text(row[key], 16000 if key == "notes" else 2000)
    for alias, target in payload.get("runtime_selector_aliases", {}).items():
        _text(alias, 200)
        if type(target) is not dict or set(target) != {"provider", "model"}:
            raise ValueError("invalid model selector alias")
        for value in target.values():
            _text(value, 200)
        identity = (normalize_vendor(target["provider"]), target["model"])
        if not any((normalize_vendor(row["provider"]), row["model"]) == identity for row in payload["models"]):
            raise ValueError("model alias has no target")
        reserved = RUNTIME_MODEL_ALIASES.get(alias)
        if reserved and identity != (normalize_vendor(reserved[0]), reserved[1]):
            raise ValueError("conflicting model alias")
    return payload


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate model catalog key")
        result[key] = value
    return result


def load_model_cards(path=None):
    """Read a bounded regular JSON file, rejecting symlink leaves/invalid data.

    None selects Qman's packaged cards. An explicit path is external/unverified,
    even when its contents claim Qman ownership. No fallback or provider IO.
    """
    try:
        source = Path(path) if path is not None else default_model_cards_path()
        managed = Path.home() / ".local/state/qman/model-cards.json"
        is_managed = path is None and source == managed
        if is_managed:
            for directory in (managed.parent, managed.parent.parent, managed.parent.parent.parent):
                info = directory.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                        or info.st_mode & 0o022 or (directory == managed.parent and info.st_mode & 0o077)):
                    raise ValueError("untrusted managed catalog directory")
        checked_paths = (source, *source.parents) if path is not None else (source,)
        if any(p.is_symlink() for p in checked_paths):
            raise ValueError("symlink model catalog")
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(source, flags), "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MODEL_CARDS_BYTES:
                raise ValueError("invalid model catalog file")
            if is_managed and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise ValueError("untrusted managed catalog file")
            data = handle.read(MAX_MODEL_CARDS_BYTES + 1)
        if len(data) > MAX_MODEL_CARDS_BYTES:
            raise ValueError("oversize model catalog")
        def invalid_constant(_):
            raise ValueError("nonfinite model catalog constant")
        return _validate(json.loads(data, parse_constant=invalid_constant,
                                    object_pairs_hook=_unique_object),
                         trusted_account_plans=path is None)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("model cards invalid or unavailable") from exc


def select_model_cards(payload, *, model=None, vendor=None, route=None, effort=None):
    """Return every exact match, preserving route and effort ambiguity."""
    for value in (model, vendor, route, effort):
        validate_selector(value)
    aliases = dict(RUNTIME_MODEL_ALIASES)
    aliases.update({alias: (target["provider"], target["model"])
                    for alias, target in payload.get("runtime_selector_aliases", {}).items()})
    target = aliases.get(model)
    def matches(row):
        if vendor is not None and normalize_vendor(row["provider"]) != normalize_vendor(vendor):
            return False
        if model is not None:
            if target:
                if (normalize_vendor(row["provider"]), row["model"]) != (normalize_vendor(target[0]), target[1]):
                    return False
            elif model not in (row["model"], row.get("go_id"), row.get("agy_id")):
                return False
        return (route is None or route in (row["route"], row.get("go_id"), row.get("agy_id"))) and (effort is None or effort == row.get("effort"))
    return [row for row in payload["models"] if matches(row)]


def catalog_export(payload, path=None):
    """Keep packaged data verbatim; move external claims under declared_* keys."""
    if path is None:
        return payload
    result = dict(payload)
    for key in ("ownership", "import_provenance"):
        if key in result:
            result.setdefault("declared_" + key, result.pop(key))
    result.update(ownership={"owner": "external_unverified"},
                  catalog_verification="external_unverified", source_scope="external_override")
    return result


def catalog_provenance(payload, path=None):
    """Trust derives from the selected source, never from override assertions."""
    if path is not None:
        external = catalog_export(payload, path)
        return {key: external[key] for key in (
            "catalog_verification", "ownership", "source_scope",
            "declared_ownership", "declared_import_provenance") if key in external}
    managed = Path.home() / ".local/state/qman/model-cards.json"
    return {"catalog_verification": "qman_owned_reference",
            "ownership": payload.get("ownership"),
            "import_provenance": payload.get("import_provenance"),
            "source_scope": "qman_managed" if default_model_cards_path() == managed else "packaged_qman"}


def card_reference(path=None, *, model=None, vendor=None, route=None, effort=None, payload=None):
    """Agent projection retaining original metadata and every original row field."""
    for value in (model, vendor, route, effort):
        validate_selector(value)
    try:
        payload = load_model_cards(path) if payload is None else payload
    except ValueError:
        return {"status": "invalid_or_unavailable", "selection_status": "unavailable",
                "source_scope": "external_override" if path is not None else "packaged_qman", "models": []}
    rows = select_model_cards(payload, model=model, vendor=vendor, route=route, effort=effort)
    provenance = catalog_provenance(payload, path)
    return {**catalog_export(payload, path), **provenance,
            "last_card_update_date": payload.get("as_of"),
            "status": provenance["catalog_verification"],
            "selection_status": "matched" if rows else "no_match",
            "requested_model": model, "requested_vendor": vendor,
            "requested_route": route, "requested_effort": effort,
            "models": [{**row, "model_id": row["model"],
                        "source": "qman_owned_model_cards" if path is None else "external_unverified",
                        "account_access_verified": False,
                        "pricing_status": pricing_status(payload, row),
                        "cost_scope": "api_reference" if row["route"] == "API" else "route_plan_reference"}
                       for row in rows]}
