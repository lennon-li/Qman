import html
import json

import pytest

from qman import openai_price_refresh


def island(tier, rows):
    value = {"tier": [0, tier], "rows": [1, [[1, [[0, v] for v in row]] for row in rows]]}
    props = html.escape(json.dumps(value), quote=True)
    opts = html.escape(json.dumps({"name": "TextTokenPricingTables", "value": True}), quote=True)
    return f'<astro-island opts="{opts}" props="{props}"></astro-island>'


def page(include_promo=True):
    text = island("standard", [["gpt-6.2-sol", 2, .1, 2.5, 10]])
    text += island("batch", [["gpt-6.2-sol", 1, .05, 1.25, 5]])
    text += island("Ultrafast list", [["gpt-6.2-sol", 12, .6, 15, 60]])
    if include_promo:
        text += island("Ultrafast promotion", [["gpt-6.2-sol", 6, .3, 7.5, 30]])
        text += "For GPT-6.2 Astra and GPT-6.2 Sol, Ultrafast costs 3 times the Standard rate through February 28, 2027, and 6 times the Standard rate starting March 1, 2027 (Pacific time)."
    return text.encode()


def cards():
    return {"as_of": "2026-11-20", "models": [
        {"provider": "OpenAI", "model": "GPT-6.2 Sol", "route": "API",
         "input_usd_per_million": 3, "output_usd_per_million": 12, "promo_end": None}]}


def test_standard_prices_and_scoped_promotion_are_updated():
    parsed = openai_price_refresh.parse_pricing(page())
    updated = openai_price_refresh.apply_pricing(cards(), parsed, checked_on="2026-11-27")
    row = updated["models"][0]
    assert (row["input_usd_per_million"], row["output_usd_per_million"]) == (2, 10)
    assert row["cached_input_usd_per_million"] == .1
    assert row["promotions"][0]["mode"] == "Ultrafast"
    assert row["promotions"][0]["end_date"] == "2027-02-28"
    assert row["promotions"][0]["input_usd_per_million"] == 6


def test_expired_promotion_is_removed_after_its_pacific_end_date():
    data = openai_price_refresh.parse_pricing(page())
    active = openai_price_refresh.apply_pricing(cards(), data, checked_on="2027-02-28")
    assert active["models"][0]["promotions"]
    updated = openai_price_refresh.apply_pricing(active, data, checked_on="2027-03-01")
    assert updated["models"][0]["promotions"] == []


def test_promotion_removed_when_official_ultrafast_table_no_longer_lists_it():
    data = openai_price_refresh.parse_pricing(page())
    active = openai_price_refresh.apply_pricing(cards(), data, checked_on="2026-11-27")
    updated = openai_price_refresh.apply_pricing(active, openai_price_refresh.parse_pricing(page(False)),
                                                checked_on="2026-11-28")
    assert updated["models"][0]["promotions"] == []


def test_missing_ultrafast_table_does_not_erase_unexpired_offer():
    data = openai_price_refresh.parse_pricing(page())
    active = openai_price_refresh.apply_pricing(cards(), data, checked_on="2026-11-27")
    only_standard = island("standard", [["gpt-6.2-sol", 2, .1, 2.5, 10]]).encode()
    updated = openai_price_refresh.apply_pricing(active, openai_price_refresh.parse_pricing(only_standard),
                                                checked_on="2026-11-28")
    assert updated["models"][0]["promotions"] == active["models"][0]["promotions"]


def test_ambiguous_standard_table_is_rejected():
    with pytest.raises(ValueError):
        openai_price_refresh.parse_pricing(page() + island("standard", [["gpt-6.2-sol", 7, .1, 2.5, 10]]).encode())


def test_new_unrecognized_promotion_tier_is_surfaced_as_candidate():
    extra = island("Fast promotion", [["gpt-6.2-sol", 3, .15, 3.75, 15]]).encode()
    parsed = openai_price_refresh.parse_pricing(page() + extra)
    assert parsed["unhandled_promotions"] == [{"tier": "Fast promotion", "model_ids": ["gpt-6.2-sol"]}]


def test_unusual_promotion_label_is_still_reported():
    extra = island("Promotional Fast pricing", [["gpt-6.2-sol", 3, .15, 3.75, 15]]).encode()
    parsed = openai_price_refresh.parse_pricing(page() + extra)
    assert parsed["unhandled_promotions"][0]["tier"] == "Promotional Fast pricing"


def test_new_dated_fast_promotion_is_added_and_later_removed():
    extra = (island("Fast promotion", [["gpt-6.2-sol", 3, .15, 3.75, 15]]) +
             island("Fast list", [["gpt-6.2-sol", 6, .3, 7.5, 30]]) +
             "For GPT-6.2 Sol, Fast costs 1.5 times the Standard rate through February 28, 2027, "
             "and 3 times the Standard rate starting March 1, 2027 (Pacific time).")
    data = openai_price_refresh.parse_pricing(page() + extra.encode())
    updated = openai_price_refresh.apply_pricing(cards(), data, checked_on="2026-11-27")
    offer = next(p for p in updated["models"][0]["promotions"] if p["mode"] == "Fast")
    assert offer["input_usd_per_million"] == 3 and offer["end_date"] == "2027-02-28"
    without = page(False) + island("Fast list", [["gpt-6.2-sol", 6, .3, 7.5, 30]]).encode()
    later = openai_price_refresh.apply_pricing(updated, openai_price_refresh.parse_pricing(without),
                                               checked_on="2026-11-28")
    assert all(p["mode"] != "Fast" for p in later["models"][0]["promotions"])


def test_unrecognized_promotion_format_does_not_clear_existing_offer():
    old = cards()
    old["models"][0]["promotions"] = [{"mode": "Fast", "source": "https://developers.openai.com/api/docs/pricing",
                                       "end_date": "2027-02-28", "expiry_timezone": "America/Los_Angeles",
                                       "input_usd_per_million": 3, "output_usd_per_million": 15}]
    extra = (island("Fast list", [["gpt-6.2-sol", 6, .3, 7.5, 30]]) +
             island("Promotional Fast pricing", [["gpt-6.2-sol", 3, .15, 3.75, 15]])).encode()
    updated = openai_price_refresh.apply_pricing(old, openai_price_refresh.parse_pricing(page(False) + extra),
                                                 checked_on="2026-11-27")
    assert updated["models"][0]["promotions"][0]["mode"] == "Fast"


def test_unrecognized_ultrafast_format_does_not_clear_existing_offer():
    active = openai_price_refresh.apply_pricing(cards(), openai_price_refresh.parse_pricing(page()), checked_on="2026-11-27")
    extra = island("Promotional Ultrafast pricing", [["gpt-6.2-sol", 6, .3, 7.5, 30]]).encode()
    later = openai_price_refresh.apply_pricing(active, openai_price_refresh.parse_pricing(page(False) + extra),
                                               checked_on="2026-11-28")
    assert later["models"][0]["promotions"][0]["mode"] == "Ultrafast"


def test_control_characters_in_promotion_labels_are_rejected():
    extra = island("Promotional\x1b[31m Fast pricing", [["gpt-6.2-sol", 3, .15, 3.75, 15]]).encode()
    with pytest.raises(ValueError):
        openai_price_refresh.parse_pricing(page() + extra)
