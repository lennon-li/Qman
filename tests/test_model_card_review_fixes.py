"""Offline regressions for the independent model-card review."""
import json
from pathlib import Path
import time
from unittest.mock import ANY, patch

import pytest

from qman.consult import _catalog_quote
from qman.consult_view import consult_resources, consultation_table
from qman.live_consult import consult_live, live_consultation_table
from qman.model_cards import load_model_cards, card_reference, RUNTIME_MODEL_ALIASES
from qman.model_inventory import inventory, models_table
from qman.store import Store
from test_copilot_sdk_quota import SDK


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "review.sqlite")
    db.migrate()
    yield db
    db.close()


def test_packaged_catalog_accepts_real_symlink_parent(tmp_path):
    original = load_model_cards()
    package = tmp_path / "package"
    package.mkdir()
    catalog = package / "model-cards.json"
    catalog.write_text(json.dumps(original))
    alias = tmp_path / "alias"
    alias.symlink_to(package, target_is_directory=True)
    with patch("qman.model_cards.default_model_cards_path", return_value=alias / catalog.name):
        assert load_model_cards() == original
    with pytest.raises(ValueError):
        load_model_cards(alias / catalog.name)


@pytest.mark.parametrize("kind", ["symlink_leaf", "directory", "oversize"])
def test_packaged_catalog_retains_leaf_and_size_checks(tmp_path, kind):
    source = tmp_path / "cards.json"
    if kind == "symlink_leaf":
        real = tmp_path / "real.json"
        real.write_text('{"models": []}')
        source.symlink_to(real)
    elif kind == "directory":
        source.mkdir()
    else:
        source.write_text(" " * (512 * 1024 + 1))
    with patch("qman.model_cards.default_model_cards_path", return_value=source):
        with pytest.raises(ValueError):
            load_model_cards()


@pytest.mark.parametrize("corrupt", [False, True])
def test_live_packaged_failure_preserves_bounded_quota_read(tmp_path, corrupt):
    path = tmp_path / "cards.json"
    if corrupt:
        path.write_text("{")
    raw = json.dumps({**SDK, "observedAt": time.time()})
    with patch("qman.model_cards.default_model_cards_path", return_value=path), \
         patch("qman.live_consult.native_quota", return_value=raw) as native, \
         patch("qman.live_consult.collect_profile") as codex:
        result = consult_live("copilot", "assistant", model="claude-opus-5.5")
        # The same packaged failure must not change Codex refresh consent.
        research = consult_live("codex", "research", model="gpt-6.1-sol")
    native.assert_called_once_with(timeout=ANY, profile="assistant")
    codex.assert_not_called()
    assert result["agents"][0]["status"] == "ok"
    assert len(result["agents"][0]["windows"]) == 2
    assert result["model_cards_and_api_cost_reference"]["status"] == "invalid_or_unavailable"
    assert result["agents"][0]["cost"]["api_reference"]["reference_reason"] == "invalid_or_unavailable"
    assert research["agents"][0]["reason"] == "managed_refresh_consent_required"


def test_malformed_explicit_catalog_still_fails_before_collectors(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{")
    with patch("qman.live_consult.native_quota") as native, \
         patch("qman.live_consult.collect_profile") as codex:
        with pytest.raises(ValueError):
            consult_live(cost_catalog=path, allow_managed_refresh=True)
    native.assert_not_called()
    codex.assert_not_called()


@pytest.mark.parametrize("effort", [None, "missing"])
def test_external_nullable_effort_table(tmp_path, effort):
    row = {"model": "M", "provider": "V", "route": "API"}
    if effort is None:
        row["effort"] = None
    path = tmp_path / "external.json"
    path.write_text(json.dumps({"models": [row]}))
    table = models_table(inventory(scorecard_path=path))
    assert "unknown" in next(line for line in table.splitlines() if line.startswith("M "))


def test_human_cards_show_distinct_haiku_indexes_and_qualifiers():
    result = inventory(model="claude-haiku-5.5")
    table = models_table(result)
    assert "Index" in table
    assert "Artificial Analysis Intelligence Index v5.0.1" in table
    assert "2026-11-24" in table
    lines = [line for line in table.splitlines() if line.startswith("Claude Haiku 5.5")]
    assert len(lines) == 3
    for line, effort, index in zip(lines, ("medium", "high", "max"), (25, 30, 37), strict=True):
        assert effort in line and str(index) in line.split()
    for row in result["model_cards_and_api_cost_reference"]["models"]:
        assert row["notes"] in table
        assert row["benchmark_source"] in table
    argon = models_table(inventory(model="gemini-4-argon"))
    assert "Promo ends: 2026-11-30" in argon
    assert "Published promotional rate through 2026-11-30" in argon
    assert "subscription/credit charge" in table


@pytest.mark.parametrize("reason", ["ambiguous", "no_match", "missing_rates", "model_provider_unknown"])
def test_cached_and_live_tables_show_quote_failure_reason(store, tmp_path, reason):
    row = {"model": "M", "provider": "V", "route": "API",
           "input_usd_per_million": 1, "output_usd_per_million": 2}
    rows = [row, row] if reason == "ambiguous" else [row]
    if reason == "missing_rates":
        row["input_usd_per_million"] = None
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"models": rows}))
    options = {"model": "absent" if reason == "no_match" else "M", "cost_catalog": path,
               "model_provider": None if reason == "model_provider_unknown" else "V"}
    cached = consult_resources(store, provider="codex", profile="personal", now=time.time(), **options)
    live = consult_live("codex", "personal", **options)
    for row in (cached["resources"][0], live["agents"][0]):
        assert row["cost"]["api_reference"]["reference_reason"] == reason
    assert reason in consultation_table(cached)
    assert reason in live_consultation_table(live)


@pytest.mark.parametrize("provider,profile", [("codex", "personal"), ("claude", "claude"), ("copilot", "assistant")])
@pytest.mark.parametrize("model", list(RUNTIME_MODEL_ALIASES))
def test_reserved_alias_vendor_quote_parity(store, tmp_path, provider, profile, model):
    with patch.object(Path, "home", return_value=tmp_path), \
         patch("qman.live_consult.native_quota", side_effect=ValueError("offline")), \
         patch("qman.live_consult.collect_profile") as collector:
        live = consult_live(provider, profile, model=model)
    cached = consult_resources(store, provider=provider, profile=profile, now=time.time(), model=model)
    collector.assert_not_called()
    api = live["agents"][0]["cost"]["api_reference"]
    assert cached["resources"][0]["cost"]["api_reference"] == api
    assert api["model_provider"] == RUNTIME_MODEL_ALIASES[model][0]
    expected = "no_match" if model in ("gpt-6-astra", "gpt-6.1-sol", "claude-fable-5.1") else ("ambiguous" if model == "claude-haiku-5.5" else "exact_match")
    assert api["reference_reason"] == expected
    assert live["agents"][0]["provider"] == provider


@pytest.mark.parametrize("model,explicit,reason", [
    ("claude-opus-5.5", "OpenAI", "no_match"),
    ("gpt-6.1-sol", "Anthropic", "no_match"),
    ("synthetic-model", None, "model_provider_unknown"),
])
def test_conflicting_or_unknown_vendor_parity(store, tmp_path, model, explicit, reason):
    for provider, profile in (("codex", "personal"), ("claude", "claude"), ("copilot", "assistant")):
        with patch.object(Path, "home", return_value=tmp_path), \
             patch("qman.live_consult.native_quota", side_effect=ValueError("offline")):
            live = consult_live(provider, profile, model=model, model_provider=explicit)
        cached = consult_resources(store, provider=provider, profile=profile, now=time.time(),
                                   model=model, model_provider=explicit)
        api = live["agents"][0]["cost"]["api_reference"]
        assert cached["resources"][0]["cost"]["api_reference"] == api
        assert api["model_provider"] == explicit
        assert api["reference_reason"] == reason


def test_undated_external_price_is_unverified_and_loadable(tmp_path):
    body = {"models": [{"model": "M", "provider": "V", "route": "API",
                        "input_usd_per_million": 1, "output_usd_per_million": 2}]}
    path = tmp_path / "old.json"
    path.write_text(json.dumps(body))
    assert load_model_cards(path) == body
    card = card_reference(path)
    assert card["models"][0]["pricing_status"] == "undated_reference_unverified"
    api = _catalog_quote(path, "M", 1_000_000, 0, provider="V")
    assert api["pricing_status"] == "undated_reference_unverified"
    assert api["source_as_of"] is None
    assert api["api_equivalent_estimate_usd"] == "1"
    assert "undated_reference_unverified" in models_table({"model_cards_and_api_cost_reference": card})


def test_external_synthetic_alias_does_not_infer_account_vendor(store, tmp_path):
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps({
        "runtime_selector_aliases": {"synthetic-model": {"provider": "OpenAI", "model": "M"}},
        "models": [{"model": "M", "provider": "OpenAI", "route": "API",
                    "input_usd_per_million": 1, "output_usd_per_million": 2}]}))
    for provider, profile in (("codex", "personal"), ("claude", "claude"), ("copilot", "assistant")):
        with patch.object(Path, "home", return_value=tmp_path), \
             patch("qman.live_consult.native_quota", side_effect=ValueError("offline")):
            live = consult_live(provider, profile, model="synthetic-model", cost_catalog=path)
        cached = consult_resources(store, provider=provider, profile=profile, now=time.time(),
                                   model="synthetic-model", cost_catalog=path)
        api = live["agents"][0]["cost"]["api_reference"]
        assert cached["resources"][0]["cost"]["api_reference"] == api
        assert api["model_provider"] is None
        assert api["reference_reason"] == "model_provider_unknown"
