import json
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from qman import card_refresh
from qman.model_cards import load_model_cards
from qman.model_api import build_response
from qman.model_inventory import models_table
from test_benchmark_refresh import listing as source_listing, record


def listing(records):
    return source_listing([record("claude-sonnet-5-5", 55), *records])
from test_openai_price_refresh import island, page
from test_anthropic_price_refresh import PAGE as ANTHROPIC_PAGE
from test_vertex_price_refresh import html_table as vertex_page
from test_opencode_go_refresh import source as go_source
from test_gemini_developer_refresh import page as gemini_page
from test_opencode_plan_refresh import PAGE as GO_PLAN_PAGE
from test_opencode_allowance_refresh import page as allowance_page
from qman import vertex_price_refresh


def test_daily_refresh_applies_successful_sources_without_destroying_failed_evidence(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    results = card_refresh.refresh_cards(
        path, {"benchmark": listing([record("claude-haiku-5-5", 35)]), "openai": page(),
               "anthropic": ANTHROPIC_PAGE, "vertex": vertex_page()},
        checked_on="2026-11-27")
    updated = load_model_cards(path)
    sol = next(row for row in updated["models"] if row["model"] == "GPT-6.2 Sol")
    assert sol["promotions"][0]["end_date"] == "2027-02-28"
    assert updated["benchmark"] == "Artificial Analysis Intelligence Index v5.0.2"
    assert results["sources"] == {"benchmark": "updated", "openai": "updated", "anthropic": "updated", "vertex": "updated", "opencode_go": "not_collected", "gemini_developer_api": "not_collected", "opencode_plans": "not_collected", "opencode_allowances": "not_collected"}
    argon = next(row for row in updated["models"] if row["model"] == "Gemini 4 Argon")
    assert argon["promotions"][0]["credit_back_percent"] == 50

    results = card_refresh.refresh_cards(path, {"benchmark": b"bad", "openai": page(False)},
                                         checked_on="2026-11-28")
    current = load_model_cards(path)
    sol = next(row for row in current["models"] if row["model"] == "GPT-6.2 Sol")
    assert results["sources"]["benchmark"] == "invalid_source"
    assert sol["promotions"] == []
    assert current["benchmark"] == updated["benchmark"]


def test_promotions_and_benchmark_freshness_are_visible_in_views(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    card_refresh.refresh_cards(path, {"benchmark": listing([record("claude-haiku-5-5", 35)]),
                                      "openai": page()}, checked_on="2026-11-27")
    catalog = load_model_cards(path)
    response = build_response("scorecard", cards=catalog, state_dir=tmp_path)
    sol = next(row for row in response["models"] if row["model"] == "GPT-6.2 Sol")
    assert sol["promotions"][0]["end_date"] == "2027-02-28"
    assert sol["benchmark_status"] == "not_in_partial_listing"
    assert "not refreshed" not in response["benchmark_version_warning"]
    table = models_table({"model_cards_and_api_cost_reference": {
        "models": [{**next(row for row in catalog["models"] if row["model"] == "GPT-6.2 Sol"),
                    "model_id": "GPT-6.2 Sol"}]}})
    assert "Ultrafast" in table and "2027-02-28" in table


def test_price_context_conditions_are_visible_in_views(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    card_refresh.refresh_cards(path, {"anthropic": ANTHROPIC_PAGE}, checked_on="2026-11-27")
    catalog = load_model_cards(path)
    response = build_response("scorecard", cards=catalog, state_dir=tmp_path)
    haiku = next(r for r in response["models"] if r["model"] == "Claude Haiku 5.5")
    assert "100,000" in haiku["price_conditions"]
    raw = next(r for r in catalog["models"] if r["model"] == "Claude Haiku 5.5")
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**raw, "model_id": raw["model"]}]}})
    assert "Price conditions: for prompts up to 100,000 tokens" in table


def test_speed_and_source_scope_are_visible_without_claiming_route_specific_performance(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    item = record("claude-haiku-5-5", 35)
    item["headline"] = {"outputSpeed": 42.5, "timeToFirstToken": .8, "timeToFirstAnswerToken": 5.2}
    item["performanceDataSource"] = {"type": "firstParty", "providerName": "Anthropic"}
    report = card_refresh.refresh_cards(path, {"benchmark": listing([item])}, checked_on="2026-11-27")
    assert report["coverage"]["performance_verified_rows"] == 1
    cards = load_model_cards(path)
    row = next(r for r in cards["models"] if r["model"] == "Claude Haiku 5.5" and r["effort"] == "max")
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**row, "model_id": row["model"]}]}})
    assert "42.5 output tokens/s" in table
    assert "first-party Anthropic" in table
    api = build_response("scorecard", cards=cards, state_dir=tmp_path)
    model = next(r for r in api["models"] if r["model"] == row["model"] and r["effort"] == "max")
    assert model["performance"]["provider"] == "Anthropic"


def test_unavailable_source_is_reported_without_losing_work(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    def fetch(url):
        if "artificialanalysis" in url:
            raise OSError("offline")
        if "claude.com" in url:
            return ANTHROPIC_PAGE
        if "cloud.google.com" in url:
            return vertex_page()
        if "models.dev" in url:
            return go_source()
        return page()
    report = card_refresh.run_refresh(path, fetch=fetch, checked_on="2026-11-27")
    assert report["sources"]["benchmark"] == "fetch_failed"
    assert report["sources"]["openai"] == "updated"
    assert report["status"] == "partial"
    assert "price_rows_not_refreshed" in report["unimplemented_sources"]


def test_credit_back_promotion_is_described_as_credit_not_list_price(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    card_refresh.refresh_cards(path, {"vertex": vertex_page()}, checked_on="2026-11-27")
    catalog = load_model_cards(path)
    row = next(r for r in catalog["models"] if r["model"] == "Gemini 4 Argon")
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**row, "model_id": row["model"]}]}})
    assert "50% credit back" in table
    assert "effective input $2.0/1M" in table


def test_provisioned_credit_display_does_not_invent_token_rates():
    row = {"model_id": "M", "provider": "Gemini", "route": "API", "promotions": [{
        "mode": "Vertex Provisioned Throughput credit back", "credit_back_percent": 50,
        "end_date": "2026-11-30", "eligibility": "Eligible Provisioned Throughput spending",
        "source": "https://cloud.google.com/vertex-ai/generative-ai/pricing"}]}
    table = models_table({"model_cards_and_api_cost_reference": {"models": [row]}})
    assert "Eligible Provisioned Throughput spending" in table
    assert "effective input $?" not in table


def test_free_offer_displays_regional_eligibility():
    row = {"model_id": "M", "provider": "V", "route": "OpenCode Go", "promotions": [{
        "mode": "OpenCode Go limited-time free", "source": "https://opencode.ai/console/go",
        "input_usd_per_million": 0, "output_usd_per_million": 0,
        "eligibility": "Limited time; regions restricted"}]}
    table = models_table({"model_cards_and_api_cost_reference": {"models": [row]}})
    assert "regions restricted" in table


def test_vertex_refresh_uses_current_canonical_google_page(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    seen = []
    def fetch(url):
        seen.append(url)
        if url == vertex_price_refresh.FETCH_URL:
            return vertex_page()
        raise OSError("offline")
    result = card_refresh.run_refresh(path, fetch=fetch, checked_on="2026-11-27")
    assert vertex_price_refresh.FETCH_URL in seen
    assert result["sources"]["vertex"] == "updated"


def test_go_catalog_is_included_in_refresh(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    raw = json.loads(go_source())
    model = raw["opencode-go"]["models"].pop("model-a")
    model["id"] = "kimi-k2.7-code"
    raw["opencode-go"]["models"][model["id"]] = model
    report = card_refresh.refresh_cards(path, {"opencode_go": json.dumps(raw).encode()}, checked_on="2026-11-27")
    row = next(r for r in load_model_cards(path)["models"] if r["model"] == "Kimi K2.7 Code")
    assert report["sources"]["opencode_go"] == "updated"
    assert row["input_usd_per_million"] == .2
    response = build_response("scorecard", cards=load_model_cards(path), state_dir=tmp_path)
    missing = next(r for r in response["models"] if r["model"] == "GLM 5.3 Flash")
    assert missing["price_check_status"] == "not_in_catalog"


def test_go_context_price_tier_is_visible_in_views(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    raw = json.loads(go_source())
    model = raw["opencode-go"]["models"].pop("model-a")
    model["id"] = "kimi-k2.7-code"
    model["cost"]["tiers"] = [{"input": 2, "output": 8, "cache_read": .2, "tier": {"type": "context", "size": 200000}}]
    raw["opencode-go"]["models"][model["id"]] = model
    card_refresh.refresh_cards(path, {"opencode_go": json.dumps(raw).encode()}, checked_on="2026-11-27")
    cards = load_model_cards(path)
    row = next(r for r in cards["models"] if r["model"] == "Kimi K2.7 Code")
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**row, "model_id": row["model"]}]}})
    assert "context threshold 200000 tokens" in table
    assert "input $2/1M" in table
    assert "cached input $0.2/1M" in table
    api = build_response("scorecard", cards=cards, state_dir=tmp_path)
    model = next(r for r in api["models"] if r["model"] == "Kimi K2.7 Code")
    assert model["go_price_tiers"][0]["context_threshold_tokens"] == 200000


def test_malformed_optional_price_tier_does_not_crash_table():
    row = {"model_id": "M", "provider": "V", "route": "OpenCode Go", "go_price_tiers": [{}]}
    table = models_table({"model_cards_and_api_cost_reference": {"models": [row]}})
    assert "Go price tier:" not in table


def test_individual_benchmark_pages_extend_partial_leaderboard(tmp_path):
    path = tmp_path / "model-cards.json"
    cards = load_model_cards()
    next(r for r in cards["models"] if r["model"] == "Claude Haiku 5.5" and r["effort"] == "high")["benchmark_source"] = "https://artificialanalysis.ai/models/claude-haiku-5-5-high"
    path.write_text(json.dumps(cards))
    def fetch(url):
        if url == "https://artificialanalysis.ai/models":
            return listing([record("claude-haiku-5-5", 35)])
        if url == "https://artificialanalysis.ai/models/claude-haiku-5-5-high":
            return listing([record("claude-haiku-5-5-high", 30, effort="high")])
        raise OSError("unavailable")
    report = card_refresh.run_refresh(path, fetch=fetch, checked_on="2026-11-27")
    row = next(r for r in load_model_cards(path)["models"]
               if r["model"] == "Claude Haiku 5.5" and r["effort"] == "high")
    assert row["intelligence_index"] == 30
    assert report["sources"]["benchmark"] == "updated"


def test_benchmark_redirect_remains_on_official_model_pages():
    handler = card_refresh.BenchmarkRedirectHandler()
    req = Request("https://artificialanalysis.ai/models/claude-haiku-5-5-high")
    target = "https://artificialanalysis.ai/models/claude-haiku-5-5"
    assert handler.redirect_request(req, None, 308, "Redirect", {}, target).full_url == target
    with pytest.raises(ValueError):
        handler.redirect_request(req, None, 308, "Redirect", {}, "https://evil.example/models/x")


def test_developer_api_promotions_are_included_without_overwriting_vertex(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    report = card_refresh.refresh_cards(path, {"gemini_developer_api": gemini_page()}, checked_on="2026-11-27")
    row = next(r for r in load_model_cards(path)["models"] if r["model"] == "Gemini 4 Argon")
    assert report["sources"]["gemini_developer_api"] == "updated"
    assert row["input_usd_per_million"] == 4
    assert row["promotions"][0]["mode"] == "Gemini Developer API Standard"


def test_report_distinguishes_partial_card_coverage_from_source_success(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    report = card_refresh.refresh_cards(path, {"benchmark": listing([record("claude-haiku-5-5", 35)]),
                                              "openai": page()}, checked_on="2026-11-27")
    assert report["coverage"]["total_rows"] == 36
    assert report["coverage"]["benchmark_verified_rows"] == 2
    assert report["coverage"]["price_checked_rows"] < 36


def test_official_redirected_model_page_maps_requested_slug_to_canonical_record(tmp_path):
    path = tmp_path / "model-cards.json"
    cards = load_model_cards()
    next(r for r in cards["models"] if r["model"] == "DeepSeek V4.1 Flash 1017")["benchmark_source"] = "https://artificialanalysis.ai/models/deepseek-v4-1-flash"
    path.write_text(json.dumps(cards))
    def fetch(url):
        if url == "https://artificialanalysis.ai/models":
            return listing([record("claude-haiku-5-5", 35)])
        if url == "https://artificialanalysis.ai/models/deepseek-v4-1-flash":
            item = record("deepseek-v4-1-flash-1017", 31)
            item["creator"] = {"slug": "deepseek"}
            return (listing([item]), "https://artificialanalysis.ai/models/deepseek-v4-1-flash-1017")
        raise OSError("unavailable")
    card_refresh.run_refresh(path, fetch=fetch, checked_on="2026-11-27")
    row = next(r for r in load_model_cards(path)["models"] if r["model"] == "DeepSeek V4.1 Flash 1017")
    assert row["intelligence_index"] == 31
    assert row["benchmark_source"].endswith("/deepseek-v4-1-flash-1017")


def test_missing_benchmark_page_is_distinguished_from_network_failure(tmp_path):
    path = tmp_path / "model-cards.json"
    cards = load_model_cards()
    next(r for r in cards["models"] if r["model"] == "Claude Haiku 5.5" and r["effort"] == "high")["benchmark_source"] = "https://artificialanalysis.ai/models/claude-haiku-5-5-high"
    path.write_text(json.dumps(cards))
    def fetch(url):
        if url == "https://artificialanalysis.ai/models":
            return listing([record("claude-haiku-5-5", 35)])
        if url == "https://artificialanalysis.ai/models/glm-5-3-flash":
            raise HTTPError(url, 404, "Not Found", {}, None)
        raise OSError("offline")
    card_refresh.run_refresh(path, fetch=fetch, checked_on="2026-11-27")
    rows = load_model_cards(path)["models"]
    missing = next(r for r in rows if r["model"] == "GLM 5.3 Flash")
    assert missing["benchmark_status"] == "source_not_listed"
    assert missing["benchmark_checked_date"] == "2026-11-27"
    offline = next(r for r in rows if r["model"] == "Claude Haiku 5.5" and r["effort"] == "high")
    assert offline["benchmark_status"] == "source_unavailable"


def test_expired_promotions_are_removed_even_when_sources_are_offline(tmp_path):
    path = tmp_path / "model-cards.json"
    cards = load_model_cards()
    cards["models"][0]["promotions"] = [{"mode": "Ultrafast", "source": "https://developers.openai.com/api/docs/pricing",
                                        "end_date": "2026-11-26", "expiry_timezone": "America/Los_Angeles",
                                        "input_usd_per_million": 2, "output_usd_per_million": 10}]
    path.write_text(json.dumps(cards))
    result = card_refresh.refresh_cards(path, {}, checked_on="2026-11-27")
    assert load_model_cards(path)["models"][0]["promotions"] == []
    assert result["expired_promotions_removed"] == 1


def test_new_unrecognized_promotion_is_reported_for_review(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    extra = island("Fast promotion", [["gpt-6.2-sol", 3, .15, 3.75, 15]]).encode()
    result = card_refresh.refresh_cards(path, {"openai": page() + extra}, checked_on="2026-11-27")
    assert result["promotion_candidates"] == [{"source": "openai", "tier": "Fast promotion", "model_ids": ["gpt-6.2-sol"]}]


def test_unrepresented_go_free_promotion_is_visible_and_disappears_when_withdrawn(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    offer = allowance_page(model="new-free", go="∞", plus="∞", label="Limited time Limited regions")
    result = card_refresh.refresh_cards(path, {"opencode_allowances": offer}, checked_on="2026-11-27")
    assert result["promotion_candidates"] == [{"source": "opencode_allowances", "tier": "Limited-time free; limited regions", "model_ids": ["new-free"]}]
    withdrawn = allowance_page(model="new-free", go="$5", plus="$10")
    result = card_refresh.refresh_cards(path, {"opencode_allowances": withdrawn}, checked_on="2026-11-28")
    assert result["promotion_candidates"] == []


def test_official_go_subscription_plans_are_refreshed(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    report = card_refresh.refresh_cards(path, {"opencode_plans": GO_PLAN_PAGE}, checked_on="2026-11-27")
    assert report["sources"]["opencode_plans"] == "updated"
    assert load_model_cards(path)["go_plans"]["Go Teams"]["minimum_members"] == 2


def test_go_model_allowances_are_refreshed(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    report = card_refresh.refresh_cards(path, {"opencode_allowances": allowance_page()}, checked_on="2026-11-27")
    model = next(row for row in load_model_cards(path)["models"] if row["model"] == "GLM 5.3")
    assert report["sources"]["opencode_allowances"] == "updated"
    assert model["go_monthly_limit_usd"] == 200 and model["go_plus_monthly_limit_usd"] == 400
    assert report["coverage"]["go_allowance_listed_rows"] == 1
    assert report["coverage"]["go_allowance_unavailable_rows"] > 0
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**model, "model_id": model["model"]}]}})
    assert "Go monthly model allowance: $200" in table
    assert "Go Plus monthly model allowance: $400" in table
    api = build_response("scorecard", cards=load_model_cards(path), state_dir=tmp_path)
    projected = next(row for row in api["models"] if row["model"] == "GLM 5.3")
    assert projected["go_monthly_limit_usd"] == 200


def test_fresh_team_plan_and_allowance_show_per_member_limit(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    card_refresh.refresh_cards(path, {"opencode_plans": GO_PLAN_PAGE, "opencode_allowances": allowance_page()},
                               checked_on="2026-11-27")
    cards = load_model_cards(path)
    row = next(r for r in cards["models"] if r["model"] == "GLM 5.3")
    assert row["go_teams_monthly_limit_usd"] == 205
    table = models_table({"model_cards_and_api_cost_reference": {"models": [{**row, "model_id": row["model"]}]}})
    assert "Go Teams monthly model allowance: $205" in table
    api = build_response("scorecard", cards=cards, state_dir=tmp_path)
    assert next(r for r in api["models"] if r["model"] == "GLM 5.3")["go_teams_monthly_limit_usd"] == 205


def test_new_free_go_offer_creates_card_and_withdrawal_removes_promotion(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    catalog = json.loads(go_source())
    entry = catalog["opencode-go"]["models"].pop("model-a")
    entry["id"] = "new-free"
    entry["cost"] = {"input": 0, "output": 0}
    catalog["opencode-go"]["models"]["new-free"] = entry
    offer = allowance_page(model="new-free", go="∞", plus="∞", label="Limited time Limited regions")
    report = card_refresh.refresh_cards(path, {"opencode_allowances": offer, "opencode_go": json.dumps(catalog).encode()}, checked_on="2026-11-27")
    row, = [r for r in load_model_cards(path)["models"] if r.get("go_id") == "new-free"]
    assert row["model"] == "new-free" and row["route"] == "OpenCode Go"
    assert row["promotions"][0]["eligibility"] == "Limited time; regions restricted"
    assert report["promotion_candidates"] == []
    paid = allowance_page(model="new-free", go="$5", plus="$10")
    card_refresh.refresh_cards(path, {"opencode_allowances": paid}, checked_on="2026-11-28")
    row, = [r for r in load_model_cards(path)["models"] if r.get("go_id") == "new-free"]
    assert row["promotions"] == []
    assert row["input_usd_per_million"] is None and row["output_usd_per_million"] is None


def test_new_go_offer_requires_both_official_allowance_and_zero_catalog_price(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    catalog = json.loads(go_source())
    entry = catalog["opencode-go"]["models"].pop("model-a")
    entry["id"] = "new-free"
    catalog["opencode-go"]["models"]["new-free"] = entry
    offer = allowance_page(model="new-free", go="∞", plus="∞", label="Limited time")
    report = card_refresh.refresh_cards(path, {"opencode_allowances": offer, "opencode_go": json.dumps(catalog).encode()}, checked_on="2026-11-27")
    assert not any(r.get("go_id") == "new-free" for r in load_model_cards(path)["models"])
    assert report["promotion_candidates"][0]["model_ids"] == ["new-free"]
