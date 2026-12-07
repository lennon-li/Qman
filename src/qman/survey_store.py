"""Atomic, bounded, provenance-preserving snapshots for scheduled Qman surveys."""
import json
from math import isfinite
import os
from pathlib import Path
import tempfile
import time

MAX_BYTES = 1_048_576
def read_snapshot(path, *, now=None, max_age_seconds=86400):
    now = time.time() if now is None else now
    if (type(now) not in (int, float) or not isfinite(now)
            or not 0 <= now < 32_503_680_000
            or type(max_age_seconds) not in (int, float)
            or not isfinite(max_age_seconds) or max_age_seconds <= 0):
        raise ValueError("invalid snapshot clock or freshness interval")
    try:
        p = Path(path)
        if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_BYTES:
            return {"status": "unavailable", "data": None}
        with p.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {"status": "unavailable", "data": None}
        obj = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        if (type(obj) is not dict or obj.get("schema_version") != 1
                or type(obj.get("schema_version")) is not int
                or type(obj.get("source")) is not str
                or not obj["source"].startswith("https://")
                or type(obj.get("records")) is not list
                or any(type(record) is not dict for record in obj["records"])
                or type(obj.get("verified_at_utc_epoch")) not in (int, float)
                or not isfinite(obj["verified_at_utc_epoch"])
                or not 0 <= obj["verified_at_utc_epoch"] < 32_503_680_000):
            return {"status": "invalid", "data": None}
        age = now - obj["verified_at_utc_epoch"]
        if age < 0:
            return {"status": "invalid", "data": None}
        if age >= max_age_seconds:
            return {"status": "stale", "data": obj, "age_seconds": age}
        return {"status": "fresh", "data": obj, "age_seconds": age}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return {"status": "unavailable", "data": None}

def write_verified_snapshot(path, *, records, source, verified_at=None):
    if (type(records) is not list or any(type(record) is not dict for record in records)
            or type(source) is not str or not source.startswith("https://")):
        raise ValueError("verified source and record list required")
    verified_at = time.time() if verified_at is None else verified_at
    if type(verified_at) not in (int, float) or not 0 <= verified_at < 32_503_680_000:
        raise ValueError("invalid verification time")
    blob = json.dumps({"schema_version": 1, "source": source,
                       "verified_at_utc_epoch": verified_at, "records": records},
                      allow_nan=False, sort_keys=True).encode()
    if len(blob) > MAX_BYTES:
        raise ValueError("snapshot too large")
    dest = Path(path)
    if dest.is_symlink():
        raise ValueError("symlink destination forbidden")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".qman-survey-", dir=dest.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
