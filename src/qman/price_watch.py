"""Watch official price pages for changes; never infer numeric prices from HTML."""
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, build_opener, HTTPSHandler
from .catalog_refresh import _NoRedirect
from .survey_store import read_snapshot, write_verified_snapshot

ALLOWED_HOSTS = frozenset({"openai.com", "platform.openai.com", "docs.anthropic.com",
                           "www.anthropic.com", "ai.google.dev", "cloud.google.com",
                           "github.com", "docs.github.com"})
MAX_PAGE = 512 * 1024

def watch_price_page(*, provider, url, dest_dir, timeout=10, now=None, fetch=None):
    parsed = urlparse(url)
    if (provider not in ("openai", "anthropic", "google", "github") or
            parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS or
            parsed.username is not None or parsed.password is not None or
            parsed.port not in (None, 443) or parsed.fragment or len(url) > 500):
        raise ValueError("invalid official pricing page")
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise ValueError("invalid timeout")
    if fetch is None:
        def fetch(u):
            opener = build_opener(HTTPSHandler(), _NoRedirect())
            with opener.open(Request(u, headers={"User-Agent":"Qman-price-change-monitor/0.1",
                                                      "Accept":"text/html"}, method="GET"),timeout=timeout) as response:
                if response.status != 200:
                    raise ValueError("pricing page unavailable")
                return response.read(MAX_PAGE + 1)
    content = fetch(url)
    if type(content) is not bytes or not 0 < len(content) <= MAX_PAGE:
        raise ValueError("pricing page empty or oversized")
    digest = hashlib.sha256(content).hexdigest()
    path = Path(dest_dir) / (provider + "-pricing-watch.json")
    previous = read_snapshot(path, now=now, max_age_seconds=365*86400)
    prior_records = previous.get("data",{}).get("records",[]) if previous.get("data") else []
    prior_digest = prior_records[0].get("sha256") if len(prior_records) == 1 else None
    changed = prior_digest is not None and prior_digest != digest
    # A successful page check is NOT verification of any numeric price.
    write_verified_snapshot(path, records=[{"sha256":digest, "provider":provider,
                                          "numeric_pricing_verified":False,
                                          "changed_since_previous_check":changed}],
                            source=url, verified_at=now)
    return {"provider":provider, "status":"changed_needs_human_or_structured_review" if changed else "checked",
            "numeric_pricing_verified":False, "changed":changed}
