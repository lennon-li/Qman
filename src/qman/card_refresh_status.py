"""Read bounded daily-card refresh status without treating it as card truth."""
import json
import math
from pathlib import Path


def _safe_text(value, limit=200):
    return (type(value) is str and 0 < len(value) <= limit
            and all(ord(ch) >= 32 and ord(ch) != 127 for ch in value))


def read_status(state_dir, *, now):
    path = Path(state_dir) / "card-refresh-report.json"
    empty = {"status": "not_collected", "stale": True, "coverage": {}, "sources": {}}
    try:
        if path.is_symlink():
            raise ValueError("symlink report")
        if not path.exists():
            return empty
        if not path.is_file() or path.stat().st_size > 262144:
            raise ValueError("invalid report file")
        data = json.loads(path.read_bytes())
        timestamp = data.get("finished_at_utc_epoch")
        coverage, sources = data.get("coverage"), data.get("sources")
        candidates = data.get("promotion_candidates", [])
        if (data.get("schema_version") != 1 or data.get("status") not in ("complete", "partial")
                or type(timestamp) not in (int, float) or not math.isfinite(timestamp)
                or not 0 <= timestamp <= now + 300 or type(coverage) is not dict or type(sources) is not dict
                or any(type(k) is not str or type(v) is not int or not 0 <= v <= 1000 for k, v in coverage.items())
                or any(not _safe_text(k) or not _safe_text(v) for k, v in sources.items())
                or type(candidates) is not list or len(candidates) > 100
                or any(type(c) is not dict or not _safe_text(c.get("source")) or not _safe_text(c.get("tier"))
                       or type(c.get("model_ids")) is not list or len(c["model_ids"]) > 1000
                       or any(not _safe_text(m) for m in c["model_ids"]) for c in candidates)):
            raise ValueError("invalid report data")
        age = max(0, now - timestamp)
        return {"status": data["status"], "stale": age > 36 * 3600,
                "finished_at_utc_epoch": timestamp, "age_seconds": age,
                "coverage": coverage, "sources": sources, "promotion_candidates": candidates}
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        return {**empty, "status": "invalid"}
