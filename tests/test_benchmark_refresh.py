import copy
import json

import pytest

from qman import benchmark_refresh
from qman.model_cards import load_model_cards


def listing(records, version="5.0.2"):
    data = 'x:' + json.dumps({"initialModels": records}, separators=(",", ":"))
    encoded = json.dumps([1, data], separators=(",", ":"))
    return (f'<p>Artificial Analysis Intelligence Index v{version}</p>'
            f'<script>self.__next_f.push({encoded})</script>').encode()


def row(model, slug, score, effort="max"):
    return {"provider": "Claude", "model": model, "route": "API", "effort": effort,
            "intelligence_index": score,
            "benchmark_source": f"https://artificialanalysis.ai/models/{slug}"}


def record(slug, score, effort="max"):
    return {"id": slug + "-stable-id", "slug": slug, "intelligenceIndex": score,
            "effort": {"slug": effort}, "creator": {"slug": "anthropic"}}


def test_refresh_updates_scores_and_clears_incompatible_old_scores():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [
                 row("Base", "base", 40), row("Other", "other", 50),
                 row("Not listed", "missing", 60)]}
    before = copy.deepcopy(cards)
    source = benchmark_refresh.parse_listing(listing([record("base", 35.5), record("other", 45)]))
    updated = benchmark_refresh.apply_listing(cards, source, checked_on="2026-11-27")
    assert cards == before
    assert updated["benchmark"] == "Artificial Analysis Intelligence Index v5.0.2"
    assert [r["intelligence_index"] for r in updated["models"]] == [35.5, 45, None]
    assert updated["models"][2]["previous_intelligence_index"] == 60
    assert updated["models"][2]["benchmark_status"] == "not_in_partial_listing"
    assert updated["models"][0]["benchmark_status"] == "verified"
    assert updated["models"][0]["benchmark_date"] == "2026-11-27"


def test_new_version_is_rejected_without_matching_baseline():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40)]}
    source = benchmark_refresh.parse_listing(listing([record("base", 35, effort="high")]))
    with pytest.raises(ValueError, match="baseline"):
        benchmark_refresh.apply_listing(cards, source, checked_on="2026-11-27")


def test_parser_rejects_conflicting_version_and_duplicate_ids():
    with pytest.raises(ValueError):
        benchmark_refresh.parse_listing(listing([record("base", 35), record("base", 36)]))
    with pytest.raises(ValueError):
        benchmark_refresh.parse_listing(listing([record("base", 35)]) +
                                        b' Artificial Analysis Intelligence Index v6.0.0')


def test_explicit_runtime_alias_matches_newly_benchmarked_model():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "GPT-6.2 Sol", "baseline_effort": "max (no old score)", "models": [{
                 "provider": "OpenAI", "model": "GPT-6.2 Sol", "route": "API",
                 "effort": "max (no old score)", "intelligence_index": None,
                 "benchmark_source": None}]}
    item = record("gpt-6-2-sol", 57)
    item["creator"] = {"slug": "openai"}
    updated = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(listing([item])),
                                              checked_on="2026-11-27")
    assert updated["models"][0]["intelligence_index"] == 57
    assert updated["models"][0]["benchmark_source"] == "https://artificialanalysis.ai/models/gpt-6-2-sol"


def test_refresh_writes_valid_cards_and_preserves_last_good_on_bad_source(tmp_path):
    path = tmp_path / "model-cards.json"
    path.write_text(json.dumps(load_model_cards()))
    source = listing([record("claude-sonnet-5-5", 55), record("claude-haiku-5-5", 35)])
    report = benchmark_refresh.refresh_file(path, source, checked_on="2026-11-27")
    updated = load_model_cards(path)
    assert report["updated_rows"] >= 1
    assert updated["benchmark"] == "Artificial Analysis Intelligence Index v5.0.2"
    saved = path.read_bytes()
    with pytest.raises(ValueError):
        benchmark_refresh.refresh_file(path, b"not a benchmark listing", checked_on="2026-11-27")
    assert path.read_bytes() == saved


def test_recorded_reasoning_effort_and_unstated_effort_are_matched_conservatively():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [
                 row("Base", "base", 40), row("Reasoning", "reasoning", 20, effort="max reasoning"),
                 row("Unknown", "unknown", 20, effort="reasoning; effort not stated")]}
    unnamed = record("unknown", 15)
    unnamed["effort"] = None
    source = benchmark_refresh.parse_listing(listing([record("base", 35), record("reasoning", 25), unnamed]))
    result = benchmark_refresh.apply_listing(cards, source, checked_on="2026-11-27")
    assert [r["intelligence_index"] for r in result["models"]] == [35, 25, 15]


def test_alias_can_identify_model_when_prior_source_is_an_article():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Gemini 4 Argon", "baseline_effort": "high", "models": [{
                 "provider": "Gemini", "model": "Gemini 4 Argon", "route": "API", "effort": "high",
                 "intelligence_index": 53,
                 "benchmark_source": "https://artificialanalysis.ai/articles/gemini-4-argon-google-top-three-labs"}]}
    item = record("gemini-4-argon", 50, effort="high")
    item["creator"] = {"slug": "google"}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(listing([item])),
                                              checked_on="2026-11-27")
    assert result["models"][0]["intelligence_index"] == 50


def test_single_variant_records_current_reported_effort_and_retains_previous_effort():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [
                 row("Base", "base", 40), row("Other", "other", 50, effort="max with fallback")]}
    cards["models"][1]["notes"] = "Benchmark includes fallback; measured system may incur additional cost"
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35), record("other", 45)])), checked_on="2026-11-27")
    other = result["models"][1]
    assert other["intelligence_index"] == 45
    assert other["effort"] == "max"
    assert other["previous_effort"] == "max with fallback"
    assert "current benchmark fallback behavior unverified" in other["notes"]


def test_mismatched_effort_does_not_merge_multiple_variants():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40),
                 row("Variant", "variant", 20, "medium"), row("Variant", "other", 30, "high")]}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35), record("variant", 25, "high")])), checked_on="2026-11-27")
    assert result["models"][1]["intelligence_index"] is None
    assert result["models"][1]["effort"] == "medium"


def test_source_reports_missing_score_without_promoting_historical_result():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40),
                 row("Other", "other", 50)]}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35), record("other", None)])), checked_on="2026-11-27")
    other = result["models"][1]
    assert other["intelligence_index"] is None
    assert other["benchmark_status"] == "score_unavailable"
    assert other["benchmark_checked_date"] == "2026-11-27"


def test_removed_same_version_score_is_marked_unavailable_not_current():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v5.0.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40),
                 row("Other", "other", 50)]}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35), record("other", None)])), checked_on="2026-11-27")
    assert result["models"][1]["intelligence_index"] is None
    assert result["models"][1]["previous_intelligence_index"] == 50


def test_kimi_creator_is_matched_to_source_creator_slug():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40), {
                 "provider": "Kimi", "model": "Kimi K3", "route": "OpenCode Go", "effort": "max",
                 "intelligence_index": 50, "benchmark_source": "https://artificialanalysis.ai/models/kimi-k3"}]}
    kimi = record("kimi-k3", None)
    kimi["creator"] = {"slug": "kimi"}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(listing([record("base", 35), kimi])),
                                              checked_on="2026-11-27")
    assert result["models"][1]["benchmark_status"] == "score_unavailable"


def test_unmatched_same_version_score_is_not_presented_as_current():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v5.0.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40),
                 row("Other", "other", 50)]}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35)])), checked_on="2026-11-27")
    assert result["models"][1]["intelligence_index"] is None
    assert result["models"][1]["previous_intelligence_index"] == 50
    assert result["models"][1]["benchmark_status"] == "not_in_partial_listing"


def test_published_speed_is_refreshed_even_when_intelligence_score_is_unavailable():
    cards = {"as_of": "2026-11-20", "benchmark": "Artificial Analysis Intelligence Index v4.3.2",
             "baseline": "Base", "baseline_effort": "max", "models": [row("Base", "base", 40),
                 row("Other", "other", 50)]}
    item = record("other", None)
    item["headline"] = {"outputSpeed": 42.5, "timeToFirstToken": .8, "timeToFirstAnswerToken": 5.2}
    item["performanceDataSource"] = {"type": "firstParty", "providerName": "Anthropic"}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(
        listing([record("base", 35), item])), checked_on="2026-11-27")
    other = result["models"][1]
    assert other["intelligence_index"] is None and other["benchmark_status"] == "score_unavailable"
    assert other["performance"]["output_tokens_per_second"] == 42.5
    assert other["performance"]["time_to_first_answer_token_seconds"] == 5.2
    assert other["performance"]["source_scope"] == "firstParty"
    assert other["performance"]["provider"] == "Anthropic"
    assert other["performance_checked_date"] == "2026-11-27"


def test_first_party_performance_requires_named_provider():
    item = record("other", None)
    item["headline"] = {"outputSpeed": 42.5}
    item["performanceDataSource"] = {"type": "firstParty"}
    with pytest.raises(ValueError):
        benchmark_refresh.parse_listing(listing([item]))


def test_unique_legacy_baseline_without_effort_metadata_can_refresh():
    cards = {"as_of": "2026-11-24", "benchmark": "Artificial Analysis Intelligence Index v5.0.1",
             "baseline": "Sonnet", "models": [row("Sonnet", "sonnet", 40, effort="max with default fallback")]}
    result = benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(listing([record("sonnet", 45)])), checked_on="2026-11-27")
    assert result["baseline_effort"] == "max"
    assert result["models"][0]["previous_effort"] == "max with default fallback"
    assert result["models"][0]["intelligence_index"] == 45


def test_ambiguous_legacy_baseline_without_effort_metadata_is_rejected():
    cards = {"baseline": "Base", "models": [row("Base", "base", 40), row("Base", "base2", 45, effort="high")]}
    with pytest.raises(ValueError, match="baseline"):
        benchmark_refresh.apply_listing(cards, benchmark_refresh.parse_listing(listing([record("base", 45)])), checked_on="2026-11-27")
