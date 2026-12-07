"""Bounded read-only official API catalog surveys. No model calls or secret persistence."""
import json
import os
from pathlib import Path
import re
import time
from urllib.error import URLError, HTTPError
from urllib.request import Request, build_opener, HTTPHandler, HTTPSHandler, HTTPRedirectHandler

from .survey_store import write_verified_snapshot

ENDPOINTS = {
    "openai": ("https://api.openai.com/v1/models", "Authorization", "Bearer "),
    "anthropic": ("https://api.anthropic.com/v1/models?limit=1000", "x-api-key", ""),
    "google": ("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000", "x-goog-api-key", ""),
    "github": ("https://models.github.ai/catalog/models", "Authorization", "Bearer "),
}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}\Z")
MAX_BYTES = 1024 * 1024
MAX_RECORDS = 2000

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("redirect forbidden")


def normalize(provider, payload):
    """Normalize published model IDs, not account-level access or prices."""
    if provider not in ENDPOINTS or type(payload) is not dict:
        raise ValueError("invalid catalog provider or payload")
    data = payload.get("models" if provider == "google" else "data")
    if provider == "github" and data is None:
        data = payload.get("models")
    if type(data) is not list or not 0 < len(data) <= MAX_RECORDS:
        raise ValueError("empty, malformed or oversized catalog")
    result = []
    ids = set()
    for row in data:
        if type(row) is not dict:
            raise ValueError("invalid model record")
        name = row.get("name") if provider == "google" else row.get("id")
        if provider == "github":
            name = row.get("id") or row.get("name")
        if type(name) is not str or not NAME.fullmatch(name) or name in ids:
            raise ValueError("invalid or duplicate model ID")
        ids.add(name)
        card = {"model_id": name, "provider": provider,
                "listing_evidence": "official_provider_catalog",
                "account_access_verified": False,
                "pricing_verified": False}
        # Include only directly published, bounded card metadata. Missing fields
        # stay missing, never guessed from a model name or pricing reference.
        fields = {
            "openai": ("owned_by", "created"),
            "anthropic": ("display_name", "created_at"),
            "google": ("displayName", "description", "inputTokenLimit", "outputTokenLimit"),
            "github": ("friendly_name", "publisher", "task", "context_window"),
        }
        for field in fields[provider]:
            value = row.get(field)
            if type(value) is str and len(value) <= 1000:
                card[field] = value
            elif type(value) is int and 0 <= value <= 10_000_000_000:
                card[field] = value
        if provider == "google":
            methods = row.get("supportedGenerationMethods")
            if methods is not None:
                if type(methods) is not list or any(type(x) is not str or len(x) > 100 for x in methods):
                    raise ValueError("invalid model methods")
                card["supported_methods"] = methods
        result.append(card)
    return sorted(result, key=lambda x: x["model_id"])


def fetch_catalog(provider, *, api_key, timeout=10):
    if provider not in ENDPOINTS or type(api_key) is not str or not 8 <= len(api_key) <= 8192:
        raise ValueError("provider or explicit API key invalid")
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError("timeout out of bounds")
    url, header, prefix = ENDPOINTS[provider]
    headers = {header: prefix + api_key, "Accept": "application/json", "User-Agent": "Qman-model-survey/0.1"}
    if provider == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    opener = build_opener(HTTPHandler(), HTTPSHandler(), _NoRedirect())
    req = Request(url, headers=headers, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise ValueError("catalog HTTP status not successful")
            content = resp.read(MAX_BYTES + 1)
        if len(content) > MAX_BYTES:
            raise ValueError("catalog response too large")
        payload = json.loads(content, parse_constant=lambda x: (_ for _ in ()).throw(ValueError()))
        if type(payload) is not dict:
            raise ValueError("invalid catalog payload")
        # Avoid silently presenting partial pagination as complete.
        if provider == "anthropic" and payload.get("has_more") is True:
            raise ValueError("pagination unsupported")
        if provider == "google" and payload.get("nextPageToken"):
            raise ValueError("pagination unsupported")
        return normalize(provider, payload)
    except (HTTPError, URLError, OSError, UnicodeError, RecursionError) as exc:
        raise ValueError("official_catalog_unavailable") from None


def refresh(provider, *, api_key_env, dest_dir, now=None):
    if provider not in ENDPOINTS or type(api_key_env) is not str or not re.fullmatch(r"[A-Z][A-Z0-9_]{1,100}", api_key_env):
        raise ValueError("invalid provider or credential variable name")
    key = os.environ.get(api_key_env)
    if not key:
        raise ValueError("provider credential unavailable")
    # Fetch and validate entirely before replacing the previous verified snapshot.
    rows = fetch_catalog(provider, api_key=key)
    timestamp = time.time() if now is None else now
    path = Path(dest_dir) / (provider + ".json")
    write_verified_snapshot(path, records=rows, source=ENDPOINTS[provider][0], verified_at=timestamp)
    return {"provider": provider, "status": "refreshed", "models": len(rows),
            "verified_at_utc_epoch": timestamp, "next_due_utc_epoch": timestamp + 86400,
            "snapshot": str(path)}
