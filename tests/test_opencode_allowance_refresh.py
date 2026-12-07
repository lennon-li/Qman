import pytest

from qman import opencode_allowance_refresh as refresh


def page(model="glm-5.3", go="$200", plus="$400", label=""):
    return (f'<table><tr><th>Model</th><th>Relative request allowances</th><th>Est. requests / 5 hr</th>'
            f'<th>Monthly limit</th></tr><tr data-model="{model}" data-layer="model-row">'
            f'<td>GLM 5.3 {label}</td><td></td><td>Go: 1; Go Plus: 2</td>'
            f'<td>{go} {plus}<span>Go: {go}; Go Plus: {plus}</span></td></tr></table>').encode()


def cards():
    return {"models": [{"provider": "GLM", "model": "GLM 5.3", "route": "OpenCode Go", "go_id": "glm-5.3",
                        "go_monthly_limit_usd": 15, "go_plus_monthly_limit_usd": 120}]}


def test_updates_exact_model_allowances_without_changing_token_rates():
    result = refresh.apply_allowances(cards(), refresh.parse_allowances(page()), checked_on="2026-11-27")
    row = result["models"][0]
    assert (row["go_monthly_limit_usd"], row["go_plus_monthly_limit_usd"]) == (200, 400)
    assert row["go_allowance_checked_date"] == "2026-11-27"


def test_limited_time_free_is_a_scoped_promotion_and_is_removed_when_withdrawn():
    data = refresh.parse_allowances(page(go="∞", plus="∞", label="Limited time"))
    active = refresh.apply_allowances(cards(), data, checked_on="2026-11-27")
    assert active["models"][0]["promotions"][0]["mode"] == "OpenCode Go limited-time free"
    regular = refresh.apply_allowances(active, refresh.parse_allowances(page()), checked_on="2026-11-28")
    assert regular["models"][0]["promotions"] == []


def test_incomplete_or_ambiguous_table_is_rejected():
    with pytest.raises(ValueError):
        refresh.parse_allowances(page() + page())
    with pytest.raises(ValueError):
        refresh.parse_allowances(b"<html>unavailable</html>")


def test_unlisted_allowance_moves_old_values_to_history():
    data = refresh.parse_allowances(page(model="other"))
    row = refresh.apply_allowances(cards(), data, checked_on="2026-11-27")["models"][0]
    assert row["go_monthly_limit_usd"] is None
    assert row["previous_go_monthly_limit_usd"] == 15
    assert row["go_allowance_status"] == "not_in_current_catalog"


def test_team_allowance_requires_fresh_explicit_team_bonus():
    data = cards()
    data["go_plans"] = {"Go Teams": {"usd_per_month": 20, "additional_model_allowance_usd": 5}}
    data["go_plans_verified_date"] = "2026-11-27"
    updated = refresh.apply_allowances(data, refresh.parse_allowances(page()), checked_on="2026-11-27")
    assert updated["models"][0]["go_teams_monthly_limit_usd"] == 205
    later = refresh.apply_allowances(updated, refresh.parse_allowances(page()), checked_on="2026-11-28")
    assert later["models"][0]["go_teams_monthly_limit_usd"] is None
    assert later["models"][0]["previous_go_teams_monthly_limit_usd"] == 205


def test_absent_offer_is_removed_without_presenting_its_old_free_price_as_current():
    active = refresh.apply_allowances(cards(), refresh.parse_allowances(page(go="∞", plus="∞", label="Limited time")), checked_on="2026-11-27")
    row = active["models"][0]
    row.update(go_free_promo_card=True, input_usd_per_million=0, output_usd_per_million=0)
    missing = refresh.apply_allowances(active, refresh.parse_allowances(page(model="other")), checked_on="2026-11-28")["models"][0]
    assert missing["promotions"] == []
    assert missing["previous_go_promotions"][0]["mode"] == "OpenCode Go limited-time free"
    assert missing["input_usd_per_million"] is None
