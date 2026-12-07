"""Versioned consultation contract: constants, freshness semantics, schema validation.

Stdlib-only so installed consumers can validate output without extra packages.
"""
import json
from importlib import resources
from math import isfinite

SCHEMA_VERSION = 1
SCHEMA_REVISION = 3

UNITS = {
    "percent": "percentage_points_0_to_100",
    "timestamps": "utc_epoch_seconds",
    "durations": "minutes",
    "seconds_until_reset_hint": "seconds; provider hint, not proof of replenishment",
    "provider_units": "provider_native_units_not_credits_unless_plan_allowance_says_so",
}


def resource_freshness(windows, now):
    """Oldest observation governs. Future-dated or missing timestamps are never fresh."""
    stamps = [w["observed_at_utc_epoch"] for w in windows
              if type(w.get("observed_at_utc_epoch")) in (int, float)
              and isfinite(w["observed_at_utc_epoch"])]
    untils = [w["fresh_until_utc_epoch"] for w in windows
              if type(w.get("fresh_until_utc_epoch")) in (int, float)
              and isfinite(w["fresh_until_utc_epoch"])]
    if not stamps:
        state = "unknown"
    elif any(s > now for s in stamps):
        state = "future_dated"
    elif len(stamps) == len(windows) and all(w.get("observation_fresh") is True for w in windows):
        state = "fresh"
    else:
        state = "stale"
    return {"state": state,
            "observed_at_utc_epoch": min(stamps) if stamps else None,
            "fresh_until_utc_epoch": min(untils) if untils else None}


def load_schema():
    text = resources.files("qman").joinpath("data/consult-schema.json").read_text(encoding="utf-8")
    return json.loads(text)


_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: type(v) is int,
    "number": lambda v: type(v) in (int, float) and isfinite(v),
}


def validate(instance, schema=None, *, _root=None, _path="$"):
    """Return a list of violations (empty when valid). Supports the schema subset used here."""
    if schema is None:
        schema = load_schema()
    root = schema if _root is None else _root
    errors = []
    if "$ref" in schema:
        node = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        return validate(instance, node, _root=root, _path=_path)
    if "const" in schema and (instance != schema["const"]
                              or type(instance) is not type(schema["const"])):
        errors.append(f"{_path}: expected {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{_path}: not in enum")
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[name](instance) for name in names):
            return errors + [f"{_path}: expected type {'|'.join(names)}"]
    if type(instance) in (int, float) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{_path}: below minimum")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{_path}: above maximum")
    if isinstance(instance, dict):
        for key in schema.get("required", ()):
            if key not in instance:
                errors.append(f"{_path}: missing {key}")
        for key, sub in schema.get("properties", {}).items():
            if key in instance:
                errors += validate(instance[key], sub, _root=root, _path=f"{_path}.{key}")
    if isinstance(instance, list) and "items" in schema:
        for index, item in enumerate(instance):
            errors += validate(item, schema["items"], _root=root, _path=f"{_path}[{index}]")
    return errors
