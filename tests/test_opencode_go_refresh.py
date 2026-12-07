import json

import pytest

from qman import opencode_go_refresh as refresh
from qman.model_cards import pricing_status


def source(cost=None):
    return json.dumps({"opencode-go": {"id": "opencode-go", "models": {
        "model-a": {"id": "model-a", "cost": cost or {"input": .2, "output": .8, "cache_read": .02}}}}}).encode()


def test_updates_only_exact_go_route_and_keeps_unlisted_unknown():
    cards = {"models": [{"provider": "V", "model": "Model A", "route": "OpenCode Go", "go_id": "model-a"},
                        {"provider": "V", "model": "Model A", "route": "API", "go_id": "model-a"},
                        {"provider": "V", "model": "Missing", "route": "OpenCode Go", "go_id": "missing"}]}
    updated = refresh.apply_pricing(cards, refresh.parse_catalog(source()), checked_on="2026-11-27")
    a, api, missing = updated["models"]
    assert (a["input_usd_per_million"], a["output_usd_per_million"]) == (.2, .8)
    assert a["price_verification"] == "third_party_catalog"
    assert "input_usd_per_million" not in api
    assert missing["price_check_status"] == "not_in_catalog"
    assert missing["price_checked_date"] == "2026-11-27"


def test_missing_current_catalog_entry_does_not_present_old_price_as_current():
    row = {"route": "OpenCode Go", "input_usd_per_million": 1, "output_usd_per_million": 2,
           "price_check_status": "not_in_catalog"}
    assert pricing_status({"as_of": "2026-11-27"}, row) == "not_in_current_catalog"


def test_removed_model_price_is_moved_to_history_until_relisted():
    old = {"models": [{"provider": "V", "model": "Missing", "route": "OpenCode Go", "go_id": "missing",
                        "input_usd_per_million": .15, "output_usd_per_million": .6}]}
    result = refresh.apply_pricing(old, refresh.parse_catalog(source()), checked_on="2026-11-27")
    row = result["models"][0]
    assert row["input_usd_per_million"] is None and row["output_usd_per_million"] is None
    assert row["previous_input_usd_per_million"] == .15
    assert row["price_check_status"] == "not_in_catalog"


def test_rejects_invalid_or_duplicated_catalog():
    with pytest.raises(ValueError):
        refresh.parse_catalog(source({"input": -1, "output": 1}))
    with pytest.raises(ValueError):
        refresh.parse_catalog(b'{"opencode-go":{},"opencode-go":{}}')


def test_context_price_tier_is_refreshed_and_removed_when_source_drops_it():
    cost = {"input": .2, "output": .8, "cache_read": .02,
            "tiers": [{"input": .4, "output": 1.6, "cache_read": .04,
                       "tier": {"type": "context", "size": 200000}}]}
    cards = {"models": [{"provider": "V", "model": "Model A", "route": "OpenCode Go", "go_id": "model-a"}]}
    updated = refresh.apply_pricing(cards, refresh.parse_catalog(source(cost)), checked_on="2026-11-27")
    tier, = updated["models"][0]["go_price_tiers"]
    assert tier["context_threshold_tokens"] == 200000 and tier["input_usd_per_million"] == .4
    later = refresh.apply_pricing(updated, refresh.parse_catalog(source()), checked_on="2026-11-28")
    assert later["models"][0]["go_price_tiers"] == []


def test_invalid_context_tier_is_rejected():
    cost = {"input": .2, "output": .8, "tiers": [{"input": -1, "output": 1,
                                                      "tier": {"type": "context", "size": 200000}}]}
    with pytest.raises(ValueError):
        refresh.parse_catalog(source(cost))


def test_structured_tiers_replace_obsolete_embedded_numeric_note():
    cost = {"input": .2, "output": .8, "tiers": [{"input": .4, "output": 1.6,
               "tier": {"type": "context", "size": 200000}}]}
    cards = {"models": [{"provider": "V", "model": "M", "route": "OpenCode Go", "go_id": "model-a",
                         "notes": "Go rates for <=200k prompt; >200k costs 4/12. Benchmark remains relevant."}]}
    row = refresh.apply_pricing(cards, refresh.parse_catalog(source(cost)), checked_on="2026-11-27")["models"][0]
    assert "costs 4/12" not in row["notes"]
    assert "Benchmark remains relevant" in row["notes"]
