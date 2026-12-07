import pytest

from qman import gemini_developer_refresh as refresh


def section(model, slug, input_price, output_price):
    return (f'## {model}  {{% id="{slug}" %}}\n{{% tab title="Standard" %}}\n'
            '  * Feature\n  * Free Tier\n  * Paid Tier, per 1M tokens in USD\n\n  ---\n'
            f'  * Input price\n  * Not available\n  * {input_price}\n\n  ---\n'
            f'  * Output price (including thinking tokens)\n  * Not available\n  * {output_price}\n\n  ---\n'
            '  * Context caching price\n  * Not available\n  * $0.20\n\n  ---\n{% /tab %}\n')


def page():
    return (section('Gemini 3.1 Pro Preview', 'gemini-3.1-pro-preview',
                    '$2.00, prompts <= 200k tokens', '$12.00, prompts <= 200k tokens') +
            section('Gemini 4 Argon', 'gemini-4-argon',
                    '$2.00 through November 30, 2026. $4.00 starting December 1, 2026.',
                    '$10.00 through November 30, 2026. $20.00 starting December 1, 2026.')).encode()


def cards():
    return {"models": [{"provider":"Gemini", "model":"Gemini 3.1 Pro Preview", "route":"API",
                         "price_source":"https://ai.google.dev/gemini-api/docs/pricing"},
                        {"provider":"Gemini", "model":"Gemini 4 Argon", "route":"API",
                         "price_source":"https://cloud.google.com/vertex-ai/generative-ai/pricing",
                         "input_usd_per_million":4, "output_usd_per_million":20}]}


def test_updates_developer_api_price_and_adds_scoped_promotion():
    result = refresh.apply_pricing(cards(), refresh.parse_pricing(page()), checked_on="2026-11-27")
    pro, argon = result["models"]
    assert (pro["input_usd_per_million"], pro["output_usd_per_million"]) == (2, 12)
    assert "200k" in pro["price_conditions"]
    assert (argon["input_usd_per_million"], argon["output_usd_per_million"]) == (4, 20)
    assert argon["promotions"][0]["mode"] == "Gemini Developer API Standard"
    assert argon["promotions"][0]["end_date"] == "2026-11-30"


def test_expiry_removes_scoped_offer():
    source = refresh.parse_pricing(page())
    active = refresh.apply_pricing(cards(), source, checked_on="2026-11-27")
    later = refresh.apply_pricing(active, source, checked_on="2026-12-01")
    assert later["models"][1]["promotions"] == []


def test_ambiguous_sections_fail_closed():
    with pytest.raises(ValueError):
        refresh.parse_pricing(page() + page())


def test_withdrawn_developer_promotion_is_removed_before_old_expiry():
    active = refresh.apply_pricing(cards(), refresh.parse_pricing(page()), checked_on="2026-11-27")
    current = section('Gemini 4 Argon', 'gemini-4-argon', '$4.00', '$20.00').encode()
    updated = refresh.apply_pricing(active, refresh.parse_pricing(current), checked_on="2026-11-28")
    assert updated["models"][1]["promotions"] == []


def test_developer_route_uses_current_promotional_rate_then_restores_list_rate():
    own = cards()
    own["models"][1]["price_source"] = "https://ai.google.dev/gemini-api/docs/pricing"
    source = refresh.parse_pricing(page())
    active = refresh.apply_pricing(own, source, checked_on="2026-11-27")
    assert active["models"][1]["input_usd_per_million"] == 2
    expired = refresh.apply_pricing(active, source, checked_on="2026-12-01")
    assert expired["models"][1]["input_usd_per_million"] == 4
