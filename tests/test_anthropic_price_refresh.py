import pytest

from qman import anthropic_price_refresh as refresh


PAGE = b'''<table><tr><th>Model</th><th>Base tokens</th><th>Prompt caching</th></tr>
<tr><th>Name</th><th>Input</th><th>Output</th><th>5m writes</th><th>1h writes</th><th>Hits and refreshes</th></tr>
<tr><td>Claude Haiku 5.5 For high-volume tasks</td><td>$0.10 / MTok for prompts up to 100,000 tokens</td><td>$0.50 / MTok</td><td>$0.125 / MTok</td><td>$0.20 / MTok</td><td>$0.01 / MTok</td></tr>
<tr><td>$0.50 / MTok for prompts over 100,000 tokens</td><td>$2.50 / MTok</td><td>$0.625 / MTok</td><td>$1 / MTok</td><td>$0.05 / MTok</td></tr></table>'''


def test_short_context_price_and_conditions_are_recorded_for_all_efforts():
    cards = {"models": [{"provider": "Claude", "model": "Claude Haiku 5.5", "route": "API", "effort": "max"},
                        {"provider": "Claude", "model": "Claude Haiku 5.5", "route": "API", "effort": "medium"}]}
    updated = refresh.apply_pricing(cards, refresh.parse_pricing(PAGE), checked_on="2026-11-27")
    for row in updated["models"]:
        assert (row["input_usd_per_million"], row["output_usd_per_million"]) == (.1, .5)
        assert row["cached_input_usd_per_million"] == .01
        assert "100,000" in row["price_conditions"]


def test_missing_or_ambiguous_base_table_is_rejected():
    with pytest.raises(ValueError):
        refresh.parse_pricing(PAGE + PAGE)
    with pytest.raises(ValueError):
        refresh.parse_pricing(b"<html>unavailable</html>")
