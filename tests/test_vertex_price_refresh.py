import pytest

from qman import vertex_price_refresh as refresh


def html_table(promo=True):
    rows = [
        ["Model", "Type", "Region", "Price (/1M tokens)", "Price (/1M tokens) * Cache read", "Price (/1M tokens) Cache write"],
        ["Gemini 4 Neon", "Input (text, image, video, audio)", "Global", "$3.00", "$0.15", "$3.75"],
        ["", "Text output (response and reasoning)", "Global", "$15.00", "$15.00", "$15.00"],
    ]
    if promo:
        rows += [["Gemini 4 Argon* through November 30, 2026", "Input (text, image, video, audio)", "Global", "$2.00", "$0.10", "N/A"],
                 ["", "Text output (response and reasoning)", "Global", "$10.00", "$10.00", "N/A"]]
    rows += [["Gemini 4 Argon (Starting December 1, 2026), Gemini 4 Argon Cyber Permissive", "Input (text, image, video, audio)", "Global", "$4.00", "$0.20", "N/A"],
             ["", "Text output (response and reasoning)", "Global", "$20.00", "$20.00", "N/A"]]
    table = ''.join('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>' for r in rows)
    return ('<button role="tab" id="standard-tab" track-metadata-eventdetail="Standard Model"></button>'
            '<div role="tabpanel" aria-labelledby="standard-tab"><table>' + table + '</table></div>'
            '<p>Promotional pricing provided through 50% credits back on net spend on select models within a given period.</p>').encode()


def cards():
    return {"models": [{"provider": "Gemini", "model": "Gemini 4 Argon", "route": "API",
                        "price_source": "https://cloud.google.com/vertex-ai/generative-ai/pricing"}]}


def test_vertex_promo_is_credit_back_not_list_rate():
    result = refresh.apply_pricing(cards(), refresh.parse_pricing(html_table()), checked_on="2026-11-27")
    row = result["models"][0]
    assert (row["input_usd_per_million"], row["output_usd_per_million"]) == (4, 20)
    offer, = row["promotions"]
    assert offer["credit_back_percent"] == 50 and offer["end_date"] == "2026-11-30"
    assert offer["effective_input_usd_per_million"] == 2


def test_vertex_expired_credit_is_removed():
    data = refresh.parse_pricing(html_table())
    active = refresh.apply_pricing(cards(), data, checked_on="2026-11-27")
    expired = refresh.apply_pricing(active, data, checked_on="2026-12-01")
    assert expired["models"][0]["promotions"] == []


def test_table_without_credit_terms_cannot_assert_promotion():
    with pytest.raises(ValueError):
        refresh.parse_pricing(html_table().replace(b"50% credits back", b"discount"))


def test_verified_promotion_replaces_outdated_no_promotion_note():
    data = cards()
    data["models"][0]["notes"] = (
        "Rates apply globally. The Vertex catalogue shows no promotion. "
        "Google's public Cloud pricing page advertises introductory pricing, and any billing-time promotional discount on Vertex is unverified. More context.")
    row = refresh.apply_pricing(data, refresh.parse_pricing(html_table()), checked_on="2026-11-27")["models"][0]
    assert "shows no promotion" not in row["notes"]
    assert "More context." in row["notes"]


def test_current_regular_vertex_rate_removes_withdrawn_promotion():
    active = refresh.apply_pricing(cards(), refresh.parse_pricing(html_table()), checked_on="2026-11-27")
    current = html_table(False).replace(
        b"Gemini 4 Argon (Starting December 1, 2026), Gemini 4 Argon Cyber Permissive", b"Gemini 4 Argon")
    updated = refresh.apply_pricing(active, refresh.parse_pricing(current), checked_on="2026-11-28")
    assert updated["models"][0]["promotions"] == []


def test_future_regular_rate_is_not_applied_before_it_starts_without_promo_evidence():
    old = cards()
    old["models"][0].update(input_usd_per_million=3, output_usd_per_million=15)
    updated = refresh.apply_pricing(old, refresh.parse_pricing(html_table(False)), checked_on="2026-11-28")
    assert updated["models"][0]["input_usd_per_million"] == 3


def test_provisioned_throughput_credit_is_added_as_separate_scoped_offer():
    text = (b"<h2>50% Promotional Credits on Gemini 4 Argon, Gemini 3.8 Flash, Gemini 3.7 Flash, "
            b"and Gemini 3.6 Flash Provisioned Throughput Usage</h2>"
            b"<p>Effective October 13, 2026 through November 30, 2026 for Gemini 4 Argon "
            b"(excluding Gemini 4 Argon Cyber Permissive), and effective August 13, 2026 through "
            b"December 31, 2026 for Gemini 3.8 Flash, Gemini 3.7 Flash, and Gemini 3.6 Flash, "
            b"Google Cloud is injecting a monthly billing credit equal to 50% of net eligible "
            b"Provisioned Throughput spending on these models.</p>")
    result = refresh.apply_pricing(cards(), refresh.parse_pricing(html_table() + text), checked_on="2026-11-27")
    offers = result["models"][0]["promotions"]
    provisioned = next(p for p in offers if p["mode"] == "Vertex Provisioned Throughput credit back")
    assert provisioned["credit_back_percent"] == 50
    assert provisioned["start_date"] == "2026-10-13" and provisioned["end_date"] == "2026-11-30"
    assert "net eligible Provisioned Throughput" in provisioned["eligibility"]


def test_provisioned_credit_parser_accepts_new_amount_and_date():
    text = (b"<h2>25% Promotional Credits on Gemini 4 Argon Provisioned Throughput Usage</h2>"
            b"<p>Effective December 1, 2026 through January 31, 2027 for Gemini 4 Argon, "
            b"Google Cloud is injecting a monthly billing credit equal to 25% of net eligible "
            b"Provisioned Throughput spending on these models.</p>")
    result = refresh.apply_pricing(cards(), refresh.parse_pricing(html_table(False) + text), checked_on="2026-12-03")
    offer = next(p for p in result["models"][0]["promotions"] if p["mode"] == "Vertex Provisioned Throughput credit back")
    assert offer["credit_back_percent"] == 25
    assert offer["end_date"] == "2027-01-31"


def test_provisioned_offer_does_not_require_regular_model_price_row():
    content = html_table(False)
    content = content.replace(
        b'<tr><td>Gemini 4 Argon (Starting December 1, 2026), Gemini 4 Argon Cyber Permissive</td>'
        b'<td>Input (text, image, video, audio)</td><td>Global</td><td>$4.00</td><td>$0.20</td><td>N/A</td></tr>'
        b'<tr><td></td><td>Text output (response and reasoning)</td><td>Global</td><td>$20.00</td><td>$20.00</td><td>N/A</td></tr>', b'')
    content += (b"<h2>25% Promotional Credits on Gemini 4 Argon Provisioned Throughput Usage</h2>"
                b"<p>Effective December 1, 2026 through January 31, 2027 for Gemini 4 Argon, "
                b"Google Cloud is injecting a monthly billing credit equal to 25% of net eligible "
                b"Provisioned Throughput spending on these models.</p>")
    row = refresh.apply_pricing(cards(), refresh.parse_pricing(content), checked_on="2026-12-03")["models"][0]
    assert row["promotions"][0]["credit_back_percent"] == 25
    assert "input_usd_per_million" not in row


def test_model_garden_source_is_refreshed_as_vertex_pricing():
    data = cards()
    data["models"][0]["price_source"] = refresh.FETCH_URL
    row = refresh.apply_pricing(data, refresh.parse_pricing(html_table()), checked_on="2026-11-27")["models"][0]
    assert row["price_verified_date"] == "2026-11-27"
    assert row["price_source"] == refresh.SOURCE
    assert row["promotions"][0]["credit_back_percent"] == 50
