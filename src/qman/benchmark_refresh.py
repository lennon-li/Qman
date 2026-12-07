"""Extract and apply version-consistent Artificial Analysis benchmark evidence.

The public listing is a partial selection, not proof that other models lack a
score. Scores from different index versions must never be compared.
"""
import copy
from datetime import date
import json
import math
import re
from urllib.parse import urlsplit
from .model_cards import RUNTIME_MODEL_ALIASES, normalize_vendor
from .card_store import update_file

SOURCE = "https://artificialanalysis.ai/models"
MAX_BYTES = 2 * 1024 * 1024
_SCRIPTS = re.compile(r"<script>self\.__next_f\.push\((.*?)\)</script>", re.DOTALL)
_VERSION = re.compile(r"Artificial Analysis Intelligence Index v(\d+\.\d+(?:\.\d+)?)")
_CREATORS = {"claude": "anthropic", "gemini": "google", "openai": "openai",
             "deepseek": "deepseek", "glm": "zai", "kimi": "kimi",
             "moonshot": "kimi", "alibaba": "alibaba", "qwen": "alibaba",
             "xai": "xai", "tencent": "tencent", "xiaomi": "xiaomi",
             "minimax": "minimax", "meta": "meta"}


def candidate_slugs(cards, row):
    """Explicit runtime and Go identifiers, not guesses from display names."""
    aliases = dict(RUNTIME_MODEL_ALIASES)
    aliases.update({alias: (target["provider"], target["model"])
                    for alias, target in cards.get("runtime_selector_aliases", {}).items()})
    candidates = {re.sub(r"[._]", "-", alias.casefold()) for alias, target in aliases.items()
                  if normalize_vendor(target[0]) == normalize_vendor(row["provider"])
                  and target[1] == row["model"]}
    if row.get("route") == "OpenCode Go" and isinstance(row.get("go_id"), str):
        candidates.add(re.sub(r"[._]", "-", row["go_id"].casefold()))
    return {slug for slug in candidates if re.fullmatch(r"[a-z0-9-]{1,200}", slug)}


def parse_listing(content):
    if type(content) is not bytes or not 0 < len(content) <= MAX_BYTES:
        raise ValueError("invalid benchmark listing size")
    text = content.decode("utf-8", errors="strict")
    versions = set(_VERSION.findall(text))
    if len(versions) != 1:
        raise ValueError("benchmark version missing or ambiguous")
    groups = []
    for match in _SCRIPTS.finditer(text):
        try:
            envelope = json.loads(match.group(1))
        except (ValueError, TypeError):
            raise ValueError("invalid benchmark data envelope") from None
        if not isinstance(envelope, list) or len(envelope) < 2 or not isinstance(envelope[1], str):
            continue
        embedded = envelope[1]
        marker = '"initialModels":'
        start = embedded.find(marker)
        if start < 0:
            continue
        try:
            records, _ = json.JSONDecoder().raw_decode(embedded[start + len(marker):])
        except ValueError:
            raise ValueError("invalid benchmark model records") from None
        groups.append(records)
    if len(groups) != 1 or not isinstance(groups[0], list) or not 0 < len(groups[0]) <= 2000:
        raise ValueError("missing or ambiguous benchmark model records")
    records = {}
    ids = set()
    for item in groups[0]:
        if not isinstance(item, dict):
            raise ValueError("invalid benchmark model")
        slug, identity = item.get("slug"), item.get("id")
        if (not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9-]{1,200}", slug)
                or not isinstance(identity, str) or not identity or len(identity) > 200
                or slug in records or identity in ids):
            raise ValueError("invalid or duplicate benchmark identity")
        score = item.get("intelligenceIndex")
        if score is not None and (type(score) not in (int, float)
                                  or not math.isfinite(score) or not 0 < score <= 100):
            raise ValueError("invalid benchmark score")
        creator, effort = item.get("creator"), item.get("effort")
        if not isinstance(creator, dict) or not isinstance(creator.get("slug"), str):
            raise ValueError("invalid benchmark creator")
        if effort is not None and (not isinstance(effort, dict) or not isinstance(effort.get("slug"), str)):
            raise ValueError("invalid benchmark effort")
        performance = None
        headline = item.get("headline")
        provenance = item.get("performanceDataSource")
        if headline is not None:
            if not isinstance(headline, dict) or not isinstance(provenance, dict):
                raise ValueError("invalid performance evidence")
            scope = provenance.get("type")
            provider = provenance.get("providerName")
            if scope not in ("firstParty", "median") or (provider is not None and
                    (not isinstance(provider, str) or not 0 < len(provider) <= 200)) or (
                    scope == "firstParty" and provider is None) or (scope == "median" and provider is not None):
                raise ValueError("invalid performance source")
            metrics = {"output_tokens_per_second": headline.get("outputSpeed"),
                       "time_to_first_token_seconds": headline.get("timeToFirstToken"),
                       "time_to_first_answer_token_seconds": headline.get("timeToFirstAnswerToken")}
            if any(value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                          or not 0 <= value <= 1000000000) for value in metrics.values()):
                raise ValueError("invalid performance metric")
            if any(value is not None for value in metrics.values()):
                performance = {**metrics, "source_scope": scope, "provider": provider,
                               "methodology": "Artificial Analysis headline performance"}
        records[slug] = {"id": identity, "creator": creator["slug"],
                         "effort": effort.get("slug") if effort else None, "score": score,
                         "performance": performance, "performance_present": "headline" in item}
        ids.add(identity)
    return {"version": versions.pop(), "records": records, "source": SOURCE}


def apply_listing(cards, listing, *, checked_on):
    date.fromisoformat(checked_on)
    if listing.get("source") != SOURCE or not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", listing["version"]):
        raise ValueError("invalid benchmark source")
    updated = copy.deepcopy(cards)
    label = "Artificial Analysis Intelligence Index v" + listing["version"]
    changed_version = updated.get("benchmark") != label
    baseline_updated = False
    legacy_baseline = updated.get("baseline_effort") is None
    baseline_rows = [row for row in updated["models"] if row.get("model") == updated.get("baseline") and row.get("route") == "API"]
    if legacy_baseline and len(baseline_rows) != 1:
        raise ValueError("benchmark refresh requires an unambiguous baseline")
    for row in updated["models"]:
        source = row.get("benchmark_source")
        slug = None
        if isinstance(source, str):
            url = urlsplit(source)
            parts = url.path.strip("/").split("/")
            if (url.scheme == "https" and url.netloc == "artificialanalysis.ai"
                    and not url.query and not url.fragment and len(parts) == 2 and parts[0] == "models"):
                slug = parts[1]
        if slug is None:
            candidates = candidate_slugs(updated, row)
            candidates &= listing["records"].keys()
            if len(candidates) == 1:
                slug = candidates.pop()
        record = listing["records"].get(slug)
        effort = row.get("effort")
        effort_match = re.fullmatch(r"(max|xhigh|high|medium)(?: reasoning| \([^()]*\))?", effort or "")
        effort_matches = (record is not None and (
            (effort_match is not None and record["effort"] == effort_match.group(1))
            or (record["effort"] is None and effort in ("reasoning; effort not stated", "not established", "not stated"))))
        same_variant = sum(normalize_vendor(other["provider"]) == normalize_vendor(row["provider"])
                           and other["model"] == row["model"] and other["route"] == row["route"]
                           for other in updated["models"]) == 1
        actual_effort = record["effort"] if record is not None else None
        can_refresh_effort = (not effort_matches and same_variant and actual_effort in ("low", "medium", "high", "xhigh", "max")
                              and (row["model"] != updated.get("baseline") or legacy_baseline))
        matched = (record is not None and record["score"] is not None
                   and record["creator"] == _CREATORS.get(row["provider"].casefold())
                   and (effort_matches or can_refresh_effort))
        source_identified = (record is not None and record["creator"] == _CREATORS.get(row["provider"].casefold()))
        performance_matched = (source_identified and (effort_matches or can_refresh_effort)
                               and record.get("performance") is not None)
        if source_identified:
            row["benchmark_checked_date"] = checked_on
        if (matched or performance_matched) and can_refresh_effort:
            row["previous_effort"] = row.get("effort") or "not stated"
            row["effort"] = actual_effort
            if "fallback" in row["previous_effort"].casefold() and isinstance(row.get("notes"), str):
                row["notes"] = re.sub(r"(?i)benchmark includes (?:default )?fallback",
                                      "Historical benchmark included fallback; current benchmark fallback behavior unverified",
                                      row["notes"])
        if performance_matched:
            row["performance"] = {**record["performance"], "source": SOURCE + "/" + record.get("canonical_slug", slug)}
            row["performance_checked_date"] = checked_on
            row["performance_status"] = "verified"
        elif row.get("performance") is not None:
            row["previous_performance"] = row["performance"]
            row["performance"] = None
            row["performance_status"] = "unavailable"
        if (changed_version or not matched) and row.get("intelligence_index") is not None:
            row["previous_intelligence_index"] = row["intelligence_index"]
            row["previous_benchmark"] = updated.get("benchmark", "unknown")
            row["intelligence_index"] = None
            row.pop("benchmark_date", None)
            row.pop("benchmark_model_id", None)
        if matched:
            row["intelligence_index"] = record["score"]
            row["benchmark_date"] = checked_on
            row["benchmark_model_id"] = record["id"]
            row["benchmark"] = label
            row["benchmark_source"] = SOURCE + "/" + record.get("canonical_slug", slug)
            row["benchmark_status"] = "verified"
            if legacy_baseline and row is baseline_rows[0]:
                updated["baseline_effort"] = row.get("effort")
            if (row["model"] == updated.get("baseline") and row["route"] == "API"
                    and row.get("effort") == updated.get("baseline_effort")):
                baseline_updated = True
        else:
            if record is None:
                checks = listing.get("checks", {})
                possible = {slug} if slug else candidate_slugs(updated, row)
                results = [checks.get(candidate) for candidate in possible]
                if results and all(result == "not_found" for result in results):
                    row["benchmark_status"] = "source_not_listed"
                    row["benchmark_checked_date"] = checked_on
                elif "fetch_failed" in results:
                    row["benchmark_status"] = "source_unavailable"
                    row["benchmark_checked_date"] = checked_on
                else:
                    row["benchmark_status"] = "not_in_partial_listing"
            else:
                row["benchmark_status"] = ("identity_mismatch" if not source_identified else
                                           "score_unavailable" if record["score"] is None else "effort_mismatch")
            if changed_version:
                row.pop("benchmark", None)
    if not baseline_updated:
        raise ValueError("benchmark refresh requires matching baseline")
    updated["benchmark"] = label
    updated["as_of"] = checked_on
    return updated



def refresh_file(path, content, *, checked_on):
    """Validate and atomically apply benchmark evidence to a card file."""
    source = parse_listing(content)
    def update(old):
        updated = apply_listing(old, source, checked_on=checked_on)
        return updated, {"benchmark": updated["benchmark"], "checked_on": checked_on,
                         "updated_rows": sum(row.get("benchmark_date") == checked_on
                                             and row.get("benchmark") == updated["benchmark"]
                                             for row in updated["models"])}
    return update_file(path, update)
