"""Allowlisted external quota snapshots; no credentials, transcripts, or RPC logs.

Captures Agy/Claude statusline payloads (locally reported, NOT authenticated),
or explicitly scoped GitHub billing reports via native gh CLI. Snapshots are
time-bounded and checksum-protected, but a checksum is not source attestation.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from math import isfinite
import re
import os
import selectors
import stat
from time import monotonic

SCHEMA = 1
MAX_BYTES = 131072
NAME = re.compile(r"[A-Za-z0-9_.:-]{1,100}\Z")
BILLING_PRINCIPAL = re.compile(r"[a-z0-9][a-z0-9_.-]{0,38}\Z")
REQUIRED = frozenset({"schema", "provider", "profile", "source", "observed_at",
                       "stale_after", "windows", "billing"})
PROVIDERS = {"agy", "claude", "copilot"}
SOURCES = {"agy": "agy_statusline", "claude": "claude_statusline",
           "copilot": "github_org_ai_credit_usage"}
COPILOT_SOURCES = ("github_org_ai_credit_usage", "github_user_ai_credit_usage",
                   "copilot_sdk_account_quota")


def decode_json(raw):
    """Reject ambiguous duplicate object members at every JSON nesting level."""
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON member")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=object_pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


def _date(value):
    if (type(value) in (int, float) and 0 <= value < 32_503_680_000
            and (type(value) is int or isfinite(value))):
        return float(value)
    if type(value) is str and 1 <= len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                seconds = parsed.timestamp()
                if isfinite(seconds) and 0 <= seconds < 32_503_680_000:
                    return seconds
        except (ValueError, OverflowError, OSError):
            pass
    raise ValueError("unsupported reset time")


def _quantity(number, *, upper=1_000_000_000):
    if type(number) not in (int, float) or number < 0 or number > upper:
        raise ValueError("invalid quota amount")
    if type(number) is float and not isfinite(number):
        raise ValueError("invalid quota amount")
    return float(number)


def _percent(value):
    return _quantity(value, upper=100)


def _money(value):
    if type(value) not in (int, float, str) or type(value) is bool:
        raise ValueError("invalid reported money")
    if len(str(value)) > 64:
        raise ValueError("invalid reported money")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid reported money") from None
    if not number.is_finite() or not 0 <= number <= 1_000_000_000:
        raise ValueError("invalid reported money")
    return str(number)


def _window(bucket, *, remaining=None, used=None, reset=None, units=None, limit=None,
            used_units=None, unlimited=None):
    if type(bucket) is not str or not NAME.fullmatch(bucket):
        raise ValueError("invalid window bucket")
    if remaining is not None: remaining = _percent(remaining)
    if used is not None: used = _percent(used)
    if remaining is not None and used is not None and abs(100-used-remaining) > 0.11:
        raise ValueError("inconsistent quota percentages")
    if remaining is None and used is not None: remaining = 100 - used
    if used is None and remaining is not None: used = 100 - remaining
    if units is not None: units = _quantity(units)
    if limit is not None: limit = _quantity(limit)
    if units is not None and limit is not None and (limit <= 0 or units > limit):
        raise ValueError("invalid remaining / limit")
    result = {"bucket_id": bucket, "used_percent": used, "remaining_percent": remaining,
            "remaining_units": units, "limit_units": limit,
            "resets_at": None if reset is None else _date(reset)}
    if used_units is not None:
        result["used_units"] = _quantity(used_units)
    if unlimited is not None:
        if type(unlimited) is not bool:
            raise ValueError("invalid unlimited entitlement")
        result["unlimited"] = unlimited
        if unlimited and any(value is not None for value in (remaining, used, units, limit)):
            raise ValueError("unlimited entitlement has numeric capacity")
    if used_units is not None and units is not None and limit is not None:
        if abs(result["used_units"] + units - limit) > 1e-6:
            raise ValueError("inconsistent reported quota units")
    return result


def read_statusline_stream(stream, *, max_bytes=MAX_BYTES, timeout=2):
    """Read one native JSON stdin payload without hanging on an open pipe.

    The real CLI stream has a file descriptor and is polled with a monotonic
    wall-clock deadline. In-memory BytesIO test streams can be read directly.
    """
    if type(timeout) not in (int, float) or not 0 < timeout <= 10:
        raise ValueError("invalid statusline timeout")
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise ValueError("statusline too large")
        return raw
    # epoll cannot register regular files on Linux (EPERM). They do not
    # require an EOF wait: one bounded os.read is sufficient and safe.
    if stat.S_ISREG(os.fstat(fd).st_mode):
        data = os.read(fd, max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("statusline too large")
        return data
    deadline = monotonic() + timeout
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ValueError("incomplete statusline")
            part = os.read(fd, min(65536, max_bytes + 1 - len(output)))
            if not part:
                return bytes(output)
            output.extend(part)
            if len(output) > max_bytes:
                raise ValueError("statusline too large")


def parse_statusline(provider, raw):
    """Parse exactly documented native fields. Never persist entire input."""
    if provider not in ("agy", "claude") or type(raw) not in (bytes, str):
        raise ValueError("unsupported statusline source")
    if len(raw) > MAX_BYTES:
        raise ValueError("statusline too large")
    try:
        payload = decode_json(raw)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("malformed statusline") from None
    if type(payload) is not dict:
        raise ValueError("invalid statusline payload")
    windows = []
    if provider == "agy":
        if payload.get("product") != "antigravity":
            raise ValueError("not Antigravity statusline")
        quota = payload.get("quota")
        if type(quota) is not dict or not quota or len(quota) > 32:
            raise ValueError("no Antigravity quota windows")
        for bucket, row in sorted(quota.items()):
            if type(row) is not dict or row.get("disabled") is True:
                continue
            fraction = row.get("remaining_fraction")
            amount = row.get("remaining_amount")
            if fraction is not None:
                val = _quantity(fraction, upper=1) * 100
                window = _window(bucket, remaining=val,
                                 reset=row.get("reset_time"))
            elif amount is not None:
                window = _window(bucket, units=amount,
                                 reset=row.get("reset_time"))
            else:
                continue
            windows.append(window)
    else:
        # Official statusline 'rate_limits' may be absent before first response.
        limits = payload.get("rate_limits")
        if type(limits) is not dict:
            raise ValueError("no Claude subscription quota in statusline")
        for key, label in (("five_hour", "five_hour"), ("seven_day", "seven_day")):
            row = limits.get(key)
            if type(row) is not dict or row.get("used_percentage") is None:
                continue
            windows.append(_window(label, used=row["used_percentage"],
                                   reset=row.get("resets_at")))
    if not windows:
        raise ValueError("no usable quota data")
    return windows


def parse_copilot_sdk_quota(raw):
    """Allowlist Copilot SDK account.getQuota() quotaSnapshots.

    The caller supplies a client-reported SDK RPC result; this parser does not
    authenticate or establish that the payload belongs to the named account. It cannot
    establish paid overage permission, model entitlement or worker readiness.
    """
    if type(raw) not in (bytes, str) or len(raw) > MAX_BYTES:
        raise ValueError("invalid Copilot SDK quota payload")
    try:
        payload = decode_json(raw)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError("malformed Copilot SDK quota") from None
    if type(payload) is not dict:
        raise ValueError("invalid Copilot SDK quota")
    quota = payload.get("quotaSnapshots")
    if type(quota) is not dict or not 0 < len(quota) <= 32:
        raise ValueError("missing Copilot SDK quota snapshots")
    windows = []
    for bucket, row in sorted(quota.items()):
        if type(bucket) is not str or not NAME.fullmatch(bucket) or type(row) is not dict:
            raise ValueError("invalid Copilot SDK quota bucket")
        entitlement = row.get("entitlementRequests")
        used = row.get("usedRequests")
        percent = row.get("remainingPercentage")
        reset = row.get("resetDate")
        unlimited = row.get("isUnlimitedEntitlement")
        if unlimited is not None and type(unlimited) is not bool:
            raise ValueError("invalid unlimited entitlement")
        if type(entitlement) is not int or entitlement < -1 or entitlement > 1_000_000_000:
            raise ValueError("invalid Copilot quota entitlement")
        if type(used) is not int or not 0 <= used <= 1_000_000_000:
            raise ValueError("invalid Copilot quota consumption")
        if entitlement == -1 or unlimited is True:
            if unlimited is False or entitlement not in (-1, 0):
                raise ValueError("inconsistent unlimited entitlement")
            # CLI 1.0.103 also returns 0 + isUnlimitedEntitlement=true.
            # Do not invent a percentage or
            # numeric capacity for an unlimited, possibly policy-limited plan.
            window = _window(bucket, reset=reset, used_units=used, unlimited=True)
        else:
            if entitlement == 0 or used > entitlement or percent is None:
                raise ValueError("invalid Copilot quota balance")
            pct = _percent(percent)
            expected = 100 * (entitlement-used) / entitlement
            if abs(pct-expected) > 1.5:
                raise ValueError("inconsistent Copilot quota percent")
            window = _window(bucket, remaining=pct, units=entitlement-used,
                             limit=entitlement, reset=reset, used_units=used,
                             unlimited=False)
        windows.append(window)
    return windows


def _parse_copilot_billing(payload, principal, year, month, *, scope):
    """Parse an explicitly requested personal or organization AI credit report.

    A successful report is billed usage for THAT billing principal, never a
    subscription quota or verified entitlement to any execution account.
    """
    if type(payload) is not dict or type(payload.get("usageItems")) is not list:
        raise ValueError("invalid GitHub billing report")
    key = "organization" if scope == "organization" else "user"
    name = payload.get(key)
    if type(name) is not str or name.casefold() != principal.casefold():
        raise ValueError("billing principal missing or mismatched")
    # Published monetary examples are USD. An explicit contradictory
    # currency must never be silently presented as USD.
    if payload.get("currency", "USD") != "USD":
        raise ValueError("unsupported billing currency")
    period = payload.get("timePeriod")
    # GitHub's published sample responses may include a year only, even
    # though this API accepts a month filter. Do not attribute an unspecified
    # response period to a particular month without explicit evidence.
    if (type(period) is not dict or type(period.get("year")) is not int
            or type(period.get("month")) is not int
            or period["year"] != year or period["month"] != month):
        raise ValueError("billing period not month-verified")
    items = payload["usageItems"]
    if len(items) > 5000:
        raise ValueError("oversized GitHub report")
    used = net = gross = Decimal("0")
    count = 0
    for item in items:
        if type(item) is not dict:
            raise ValueError("invalid billing row")
        # Exact product/SKU/unit combinations from GitHub's documented
        # AI-credit usage response. A "Copilot monthly seat" charge is not
        # an AI credit. Unrecognized rows contribute nothing.
        product, sku, unit = (item.get(field) for field in
                              ("product", "sku", "unitType"))
        if (type(product) is not str or type(sku) is not str
                or type(unit) is not str):
            continue
        standardized = (product.casefold().strip(),
                        sku.casefold().strip(), unit.casefold().strip())
        if standardized not in (
            ("copilot", "copilot ai credits", "credits"),
            ("copilot ai credits", "ai credit", "ai-credits"),
        ):
            continue
        model = item.get("model")
        if model is not None and (type(model) is not str or len(model) > 128):
            raise ValueError("invalid billing model")
        if item.get("currency", "USD") != "USD":
            raise ValueError("unsupported billing currency")
        if any(k not in item or item[k] is None for k in
               ("netQuantity", "netAmount", "grossAmount")):
            raise ValueError("incomplete AI-credit billing quantity")
        used += Decimal(_money(item["netQuantity"]))
        net += Decimal(_money(item["netAmount"]))
        gross += Decimal(_money(item["grossAmount"]))
        count += 1
    if items and count == 0:
        raise ValueError("AI-credit usage product not recognized")
    return {"scope": scope, "principal": name.casefold(),
            "year": year, "month": month,
            "usage_item_count": count, "net_credit_quantity_reported": str(used),
            "net_billed_amount_usd_reported": str(net),
            "gross_billed_amount_usd_reported": str(gross),
            "included_credit_allowance": None, "credit_balance": None,
            "user_attribution": ("personal_billing_principal_only" if scope == "personal_user"
                                 else "not_verified_organization_aggregate")}


def parse_copilot_org(payload, org, year, month):
    return _parse_copilot_billing(payload, org, year, month, scope="organization")


def parse_copilot_user(payload, username, year, month):
    return _parse_copilot_billing(payload, username, year, month, scope="personal_user")


def _validated_external(*, provider, profile, source, windows, billing, now, stale_after=300):
    """Shared semantic allowlist for ingestion AND read-only persisted loading."""
    if (provider not in PROVIDERS or
            (source not in COPILOT_SOURCES if provider == "copilot"
             else source != SOURCES.get(provider))
            or type(profile) is not str or not NAME.fullmatch(profile)
            or type(now) not in (int, float) or now < 0 or now >= 32_503_680_000
            or type(now) is float and not isfinite(now)
            or type(stale_after) not in (int, float) or stale_after <= 0
            or stale_after > 3600 or type(stale_after) is float and not isfinite(stale_after)
            or not 0 < stale_after <= 3600
            or type(windows) is not list or len(windows) > 32
            or type(billing) not in (dict, type(None))):
        raise ValueError("invalid external usage")
    seen = set()
    for w in windows:
        required_window = {
                "bucket_id", "used_percent", "remaining_percent",
                "remaining_units", "limit_units", "resets_at"}
        extra = {"used_units", "unlimited"} if source == "copilot_sdk_account_quota" else set()
        if (type(w) is not dict or not required_window <= set(w)
                or set(w) - required_window - extra):
            raise ValueError("invalid external usage window")
        if w["bucket_id"] in seen:
            raise ValueError("duplicate external usage window")
        seen.add(w["bucket_id"])
        # enforce sanitized values from parser
        if _window(w["bucket_id"], used=w["used_percent"],
                   remaining=w["remaining_percent"], units=w["remaining_units"],
                   limit=w["limit_units"], reset=w["resets_at"],
                   used_units=w.get("used_units"), unlimited=w.get("unlimited")) != w:
            raise ValueError("invalid external usage window")
    allowed_billing = {"scope", "principal", "year", "month", "usage_item_count",
                       "net_credit_quantity_reported", "net_billed_amount_usd_reported",
                       "gross_billed_amount_usd_reported", "included_credit_allowance",
                       "credit_balance", "user_attribution"}
    if billing is not None and (provider != "copilot" or set(billing) != allowed_billing
            or billing.get("scope") != ("personal_user" if source == "github_user_ai_credit_usage"
                                         else "organization")
            or type(billing.get("principal")) is not str
            or not BILLING_PRINCIPAL.fullmatch(billing["principal"])
            or type(billing.get("year")) is not int
            or not 2020 <= billing["year"] <= 2100
            or type(billing.get("month")) is not int
            or not 1 <= billing["month"] <= 12):
        raise ValueError("invalid billing summary")
    if billing is not None:
        if (type(billing.get("usage_item_count")) is not int
                or not 0 <= billing["usage_item_count"] <= 5000
                or billing.get("included_credit_allowance") is not None
                or billing.get("credit_balance") is not None
                or billing.get("user_attribution") != (
                    "personal_billing_principal_only" if billing["scope"] == "personal_user"
                    else "not_verified_organization_aggregate")):
            raise ValueError("invalid billing summary")
        for amount in ("net_credit_quantity_reported",
                       "net_billed_amount_usd_reported", "gross_billed_amount_usd_reported"):
            if _money(billing[amount]) != str(Decimal(str(billing[amount]))):
                raise ValueError("invalid billing amount")
    quota_source = provider == "copilot" and source == "copilot_sdk_account_quota"
    if (quota_source and (billing is not None or not windows)
            or provider == "copilot" and not quota_source and (billing is None or windows)
            or provider != "copilot" and billing is not None):
        raise ValueError("unsupported cross-provider payload")
    return {"schema": SCHEMA, "provider": provider, "profile": profile,
            "source": source, "observed_at": float(now),
            "stale_after": float(stale_after), "windows": windows, "billing": billing}


def store_external(store, *, provider, profile, source, windows, billing, now, stale_after=300):
    data = _validated_external(provider=provider, profile=profile, source=source,
                               windows=windows, billing=billing, now=now,
                               stale_after=stale_after)
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded) > MAX_BYTES:
        raise ValueError("external usage summary too large")
    checksum = sha256(encoded.encode()).hexdigest()
    scope = billing["scope"] if billing is not None else ""
    principal = billing["principal"] if billing is not None else ""
    period = (f"{billing['year']:04d}-{billing['month']:02d}"
              if billing is not None else "")
    # Coexist with billing: quota is a distinct source, not a payer report.
    if provider == "copilot" and source == "copilot_sdk_account_quota":
        scope, principal, period = "sdk_account_quota", "", ""
    with store.transaction():
        # One row per *billing principal and period*, never just worker
        # profile. Concurrent/org and personal payer reports remain distinct.
        prior = store.db.execute(
            "SELECT observed_at,checksum FROM external_usage WHERE "
            "provider=? AND profile=? AND scope=? AND principal=? AND period=?",
            (provider, profile, scope, principal, period)).fetchone()
        if prior is not None and now <= prior["observed_at"]:
            return "duplicate" if prior["checksum"] == checksum else "ignored_old"
        store.db.execute(
            "INSERT INTO external_usage "
            "(provider,profile,scope,principal,period,observed_at,stale_after,source,payload,checksum) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(provider,profile,scope,principal,period) "
            "DO UPDATE SET observed_at=excluded.observed_at,"
            "stale_after=excluded.stale_after,source=excluded.source,"
            "payload=excluded.payload,checksum=excluded.checksum",
            (provider, profile, scope, principal, period,
             float(now), float(stale_after), source, encoded, checksum))
    return "applied"


def load_external_reports(store, provider, profile, now):
    """All distinct payers/months for one profile, or one local statusline."""
    rows = store.db.execute(
        "SELECT * FROM external_usage WHERE provider=? AND profile=? "
        "ORDER BY observed_at DESC,scope,principal,period",
        (provider, profile)).fetchall()
    results = []
    for row in rows:
        raw = row["payload"]
        if (type(raw) is not str or len(raw) > MAX_BYTES
                or sha256(raw.encode()).hexdigest() != row["checksum"]):
            raise ValueError("corrupt external usage")
        try:
            data = decode_json(raw)
            if type(data) is not dict or set(data) != REQUIRED or type(data["schema"]) is not int:
                raise ValueError("invalid external usage shape")
            validated = _validated_external(
                provider=data["provider"], profile=data["profile"], source=data["source"],
                windows=data["windows"], billing=data["billing"], now=data["observed_at"],
                stale_after=data["stale_after"])
            if data != validated:
                raise ValueError("invalid external usage fields")
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ValueError("invalid persisted external usage") from None
        if (type(data) is not dict or set(data) != REQUIRED
                or data["schema"] != SCHEMA or data["provider"] != provider
                or data["profile"] != profile or data["source"] != row["source"]
                or data["observed_at"] != row["observed_at"]
                or data["stale_after"] != row["stale_after"]):
            raise ValueError("inconsistent external usage record")
        billing = data["billing"]
        scope = billing["scope"] if billing is not None else ""
        principal = billing["principal"] if billing is not None else ""
        period = (f"{billing['year']:04d}-{billing['month']:02d}"
                  if billing is not None else "")
        if data["source"] == "copilot_sdk_account_quota":
            scope = "sdk_account_quota"
        if (row["scope"], row["principal"], row["period"]) != (scope, principal, period):
            raise ValueError("mismatched stored billing identity")
        fresh = bool(0 <= now - data["observed_at"] < data["stale_after"])
        results.append((data, fresh))
    return results


def load_external(store, provider, profile, now):
    """Legacy single-row helper; reject ambiguous billing instead of guessing."""
    results = load_external_reports(store, provider, profile, now)
    if len(results) > 1:
        raise ValueError("multiple billing principals; enumerate reports")
    return results[0] if results else None
