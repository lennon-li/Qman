import pytest

from qman import opencode_plan_refresh as refresh
from qman.model_inventory import models_table


PAGE = b'''<table><tr><th>Plan</th><th>Price</th><th>Included usage</th></tr>
<tr><td>Go</td><td>$10/month</td><td>Access</td></tr>
<tr><td>Go Plus</td><td>$40/month</td><td>More access</td></tr>
<tr><td>Go Teams</td><td>$20/member/month, 2-member minimum</td><td>Every member gets their own limits, $5/month higher than Go on every model</td></tr></table>'''


def test_updates_plan_prices_and_team_minimum_without_changing_token_rates():
    cards = {"go_plans": {"Go": {"usd_per_month": 9}}, "models": [{"input_usd_per_million": .2}]}
    result = refresh.apply_plans(cards, refresh.parse_plans(PAGE), checked_on="2026-11-27")
    assert result["go_plans"]["Go"]["usd_per_month"] == 10
    assert result["go_plans"]["Go Teams"]["usd_per_month"] == 20
    assert result["go_plans"]["Go Teams"]["billing_unit"] == "per_member"
    assert result["go_plans"]["Go Teams"]["minimum_members"] == 2
    assert result["go_plans"]["Go Teams"]["additional_model_allowance_usd"] == 5
    assert result["models"][0]["input_usd_per_million"] == .2
    assert result["go_plans_verified_date"] == "2026-11-27"


def test_missing_or_duplicate_plan_table_fails_closed():
    with pytest.raises(ValueError):
        refresh.parse_plans(PAGE + PAGE)
    with pytest.raises(ValueError):
        refresh.parse_plans(b"No pricing available")


def test_team_plan_displays_per_member_and_minimum():
    result = refresh.apply_plans({"go_plans": {}, "models": []}, refresh.parse_plans(PAGE), checked_on="2026-11-27")
    table = models_table({"model_cards_and_api_cost_reference": result})
    assert "Go Teams: $20/member/month (2-member minimum)" in table
