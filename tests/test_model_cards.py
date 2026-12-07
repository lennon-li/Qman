"""Owned cards are dated reference evidence, never account permission."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import ANY, patch

import pytest

from qman.cli import main
from qman.model_inventory import inventory, models_table
from qman.live_consult import consult_live, live_consultation_table

FIXTURE = Path(__file__).parent / "fixtures/legacy-model-cards-20261026.json"
def test_refresh_preserves_catalog_identity_and_sets_sonnet_reference():
    from qman.model_cards import load_model_cards, default_model_cards_path
    original = json.loads(FIXTURE.read_text())
    owned = load_model_cards()
    assert owned["as_of"] == "2026-11-24"
    assert owned["benchmark"] == "Artificial Analysis Intelligence Index v5.0.1"
    assert owned["baseline"] == "Claude Sonnet 5.5"
    baseline, = [row for row in owned["models"] if row["model"] == owned["baseline"]]
    assert (baseline["input_usd_per_million"], baseline["output_usd_per_million"]) == (2, 10)
    assert baseline["intelligence_index"] == 55
    assert all(row["benchmark_verified_date"] == owned["as_of"] and row["benchmark_source"]
               for row in owned["models"] if row["intelligence_index"] is not None)
    assert owned["ownership"]["owner"] == "Qman"
    assert owned["import_provenance"]["source_as_of"] == original["as_of"]
    assert owned["go_plans"] == original["go_plans"]
    assert default_model_cards_path().is_file()
    count = len(owned["models"])
    owned["models"].clear()
    assert count and len(load_model_cards()["models"]) == count


def test_default_inventory_keeps_complete_cards_and_uncertainty():
    from qman.model_cards import load_model_cards
    card = inventory(provider="copilot")["model_cards_and_api_cost_reference"]
    assert card["status"] == "qman_owned_reference"
    assert card["ownership"]["owner"] == "Qman"
    for actual, expected in zip(card["models"], load_model_cards()["models"], strict=True):
        assert all(actual[k] == v for k, v in expected.items())
        assert actual["account_access_verified"] is False
    assert "Effort" in models_table(inventory())


@pytest.mark.parametrize("selector,rates,launch,index,promo", [
    ("gemini-4-hydrogen", (1.5, 0.075, 7.5), "2026-11-12", 54, None),
    ("gemini-4-neon", (3, 0.15, 15), "2026-11-18", 62, None),
    ("gemini-4-argon", (4, 0.2, 20), "2026-10-13", 51, ("2026-11-30", 2, 10)),
    ("gemini-4-carbon", (4, 0.2, 20), "2026-11-10", 60, ("2026-11-30", 2, 10)),
    ("gemini-3.8-flash", (1.5, 0.15, 7.5), "2026-09-02", 31, ("2026-12-31", 0.75, 3.75)),
])
def test_gemini_vertex_price_and_benchmark_evidence(selector, rates, launch, index, promo):
    cards = inventory(provider="google", model=selector, route="API")["model_cards_and_api_cost_reference"]
    row, = cards["models"]
    assert row["provider"] == "Gemini"
    assert (row["input_usd_per_million"], row["cached_input_usd_per_million"],
            row["output_usd_per_million"]) == rates
    assert row["price_source"] == "https://cloud.google.com/model-garden/pricing"
    assert row["price_verified_date"] == "2026-11-24"
    assert row["launch_date"] == launch
    assert row["intelligence_index"] == index
    assert row["benchmark_source"].startswith("https://artificialanalysis.ai/models/")
    if promo is None:
        assert row["promo_end"] is None
    else:
        assert (row["promo_end"], row["promo_input_usd_per_million"],
                row["promo_output_usd_per_million"]) == promo


@pytest.mark.parametrize("provider,model,route,effort,count", [
    ("copilot", "claude-opus-5.5", None, None, 1),
    ("anthropic", "claude-haiku-5.5", "API", None, 3),
    ("anthropic", "claude-haiku-5.5", "API", "high", 1),
    ("google", "gemini-4-argon", "API", None, 1),
    ("openai", "gpt-6.1-terra", "API", None, 1),
    ("openai", "gpt-6.2-astra", "API", None, 1),
    ("openai", "gpt-6.2-sol", "API", None, 1),
    ("all", "deepseek-v4-pro", "OpenCode Go", None, 1),
    ("openai", "claude-opus-5.5", None, None, 0),
    ("all", "gpt61sol", None, None, 0),
    ("all", "gpt-6.1-sol", "copilot", None, 0),
    ("all", "claude-haiku-5.5", None, "unknown", 0),
])
def test_exact_selection(provider, model, route, effort, count):
    card = inventory(provider=provider, model=model, route=route, effort=effort)["model_cards_and_api_cost_reference"]
    assert len(card["models"]) == count
    assert card["selection_status"] == ("matched" if count else "no_match")


@pytest.mark.parametrize("field,value", [
    ("input_usd_per_million", True), ("output_usd_per_million", -1),
    ("cached_read_usd_per_million", float("inf")),
    ("peak_input_usd_per_million", "1"), ("intelligence_index", -1),
    ("go_monthly_limit_usd", False), ("promo_end", "2026-02-30"),
    ("promo_end", "2026-10-26\n"), ("model", []), ("notes", {}),
])
def test_invalid_rows_rejected_without_fallback(tmp_path, field, value):
    from qman.model_cards import load_model_cards
    body = json.loads(FIXTURE.read_text())
    body["models"][0][field] = value
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        load_model_cards(path)
    assert inventory(scorecard_path=path)["model_cards_and_api_cost_reference"]["status"] == "invalid_or_unavailable"


@pytest.mark.parametrize("field,value", [
    ("as_of", "2026-13-01"), ("as_of", True), ("go_pricing_verified", "tomorrow"),
    ("benchmark", []), ("go_plans", {"Go": {"usd_per_month": -2}}),
    ("ownership", "Qman"), ("import_provenance", []),
    ("runtime_selector_aliases", {"alias": {"model": "missing"}}),
])
def test_invalid_metadata_rejected(tmp_path, field, value):
    from qman.model_cards import load_model_cards
    body = json.loads(FIXTURE.read_text())
    body[field] = value
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_bounded_reader_and_null_plan_rates(tmp_path):
    from qman.model_cards import load_model_cards
    path = tmp_path / "cards.json"
    body = {"models": [{"model": "M", "provider": "V", "route": "plan",
                       "input_usd_per_million": None, "output_usd_per_million": None}]}
    path.write_text(json.dumps(body))
    assert load_model_cards(path) == body
    link = tmp_path / "link.json"
    link.symlink_to(path)
    for invalid in (link, tmp_path / "missing"):
        with pytest.raises(ValueError):
            load_model_cards(invalid)
    path.write_text(" " * (512 * 1024 + 1))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_default_cli_and_export_from_unrelated_process(tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    def run(*args):
        return subprocess.run([sys.executable, "-m", "qman.cli", "--db", str(tmp_path / "absent.db"), *args],
                              cwd=tmp_path, env=env, capture_output=True, text=True, check=True)
    response = json.loads(run("models", "--no-db", "--format", "json").stdout)
    assert len(response["model_cards_and_api_cost_reference"]["models"]) == 36
    exported = json.loads(run("models", "--export-cards").stdout)
    from qman.model_cards import load_model_cards
    assert exported == load_model_cards()
    assert not (tmp_path / "absent.db").exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("args", [["--model", "gpt-6.1-sol"], ["--route", "API"],
                                  ["--effort", "max"], ["--provider", "copilot"]])
def test_export_rejects_partial_filters(args, capsys):
    assert main(["models", "--export-cards", *args]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_model_cards_options"


def test_external_export_and_invalid_export(tmp_path, capsys):
    from qman.model_cards import load_model_cards
    path = tmp_path / "external.json"
    body = json.loads(FIXTURE.read_text())
    path.write_text(json.dumps(body))
    assert main(["models", "--scorecard", str(path), "--export-cards"]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["models"] == body["models"]
    assert exported["catalog_verification"] == "external_unverified"
    roundtrip = tmp_path / "exported.json"
    roundtrip.write_text(json.dumps(exported))
    assert load_model_cards(roundtrip)["models"] == body["models"]
    card = inventory(scorecard_path=path)["model_cards_and_api_cost_reference"]
    assert card["status"] == "external_unverified"
    path.write_text("{")
    assert main(["models", "--scorecard", str(path), "--export-cards"]) == 2
    assert "error" in json.loads(capsys.readouterr().out)


def test_live_selected_cards_and_account_scope_without_extra_collectors():
    with patch("qman.live_consult.native_quota", side_effect=ValueError("mocked")) as native, \
         patch("qman.live_consult.collect_profile") as codex:
        result = consult_live("copilot", "assistant", model="claude-opus-5.5")
    native.assert_called_once_with(timeout=ANY, profile="assistant")
    codex.assert_not_called()
    assert result["requested_model"] == "claude-opus-5.5"
    cards = result["model_cards_and_api_cost_reference"]
    assert len(cards["models"]) == 1
    assert cards["models"][0]["route"] == "API"
    agent = result["agents"][0]
    assert agent["quota_scope"] == "shared_account"
    assert agent["model_entitlement"] == "unknown"
    assert agent["cost"]["subscription_incremental_cost_usd"] is None
    table = live_consultation_table(result)
    assert "Claude Opus 5.5" in table and "API" in table
    assert "shared_account" in table and "unknown" in table


@pytest.mark.parametrize("options", [
    {"input_tokens": 1}, {"output_tokens": -1, "input_tokens": 1},
    {"model": True}, {"model_provider": ""}, {"cost_catalog": "/missing/catalog.json"},
])
def test_live_invalid_options_before_io(options):
    with patch("qman.live_consult.native_quota") as native, patch("qman.live_consult.collect_profile") as codex:
        with pytest.raises(ValueError):
            consult_live("copilot", "assistant", **options)
        native.assert_not_called()
        codex.assert_not_called()


def test_live_cli_honors_model_provider_and_tokens(capsys):
    with patch("qman.live_consult.native_quota", side_effect=ValueError("mocked")):
        assert main(["consult", "--live", "--provider", "copilot", "--profile", "assistant",
                     "--model", "claude-opus-5.5", "--model-provider", "Anthropic",
                     "--input-tokens", "1000000", "--output-tokens", "0"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["agents"][0]["cost"]["api_reference"]["api_equivalent_estimate_usd"] == "4"
    with patch("qman.live_consult.native_quota") as native:
        assert main(["consult", "--live", "--provider", "copilot", "--input-tokens", "1"]) == 2
        native.assert_not_called()


@pytest.mark.parametrize("selector", [
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-luna", "gpt-6.1-terra",
    "claude-fable-5.2", "claude-opus-5.5", "claude-sonnet-5.5", "claude-haiku-5.5",
    "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-argon", "gemini-4-carbon",
    "gemini-3.8-flash", "gemini-3.1-pro-preview",
])
def test_all_required_runtime_selectors(selector):
    cards = inventory(model=selector)["model_cards_and_api_cost_reference"]
    assert cards["selection_status"] == "matched"
    assert all(row["route"] == "API" for row in cards["models"])


def test_ambiguous_api_estimates_and_route_identity(tmp_path):
    from qman.consult import _catalog_quote
    from qman.model_cards import load_model_cards, select_model_cards
    assert _catalog_quote(None, "claude-haiku-5.5", 10, 10, "Anthropic")["reference_status"] == "unavailable"
    assert len(inventory(model="claude-haiku-5.5")["model_cards_and_api_cost_reference"]["models"]) == 3
    payload = load_model_cards()
    assert len(select_model_cards(payload, route="deepseek-v4-pro")) == 1
    payload.pop("runtime_selector_aliases")
    payload["models"] = [
        {"model": "Same", "provider": "V1", "route": "API", "effort": "high"},
        {"model": "Same", "provider": "V2", "route": "API", "effort": "high"},
        {"model": "Same", "provider": "V1", "route": "plan", "agy_id": "same-agy", "effort": "high",
         "input_usd_per_million": None, "output_usd_per_million": None},
    ]
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(payload))
    card = inventory(scorecard_path=path, model="Same")["model_cards_and_api_cost_reference"]
    assert len(card["models"]) == 3
    card = inventory(scorecard_path=path, model="same-agy")["model_cards_and_api_cost_reference"]
    assert len(card["models"]) == 1 and card["models"][0]["route"] == "plan"
    assert len(select_model_cards(payload, model="Same", vendor="V2", route="plan")) == 0


def test_bad_catalog_cannot_spoof_ownership_or_fall_back(tmp_path):
    from qman.consult import _catalog_quote
    from qman.model_cards import load_model_cards
    path = tmp_path / "cards.json"
    path.write_bytes(Path("src/qman/data/model-cards.json").read_bytes())
    card = inventory(scorecard_path=path)["model_cards_and_api_cost_reference"]
    assert card["ownership"]["owner"] == "external_unverified"
    assert card["catalog_verification"] == "external_unverified"
    for body in ('{"models":[],"models":[]}', '{"models":[null]}', '[]', '{"models":{}}'):
        path.write_text(body)
        with pytest.raises(ValueError):
            load_model_cards(path)
        assert _catalog_quote(path, "gpt-6.1-sol", 1, 1)["reference_status"] == "unavailable"
    path.write_text('{"models":[]}')
    assert inventory(scorecard_path=path)["model_cards_and_api_cost_reference"]["selection_status"] == "no_match"


def test_missing_or_invalid_packaged_data_is_explicit(tmp_path):
    with patch("qman.model_cards.default_model_cards_path", return_value=tmp_path / "missing"):
        card = inventory()["model_cards_and_api_cost_reference"]
        assert card["status"] == "invalid_or_unavailable" and card["models"] == []


@pytest.mark.parametrize("change", [
    {"benchmark_date": "2026-02-30"}, {"benchmark_source": False},
    {"input_usd_per_million": 1000001},
])
def test_invalid_evidence_or_excessive_price(tmp_path, change):
    from qman.model_cards import load_model_cards
    body = json.loads(FIXTURE.read_text())
    body["models"][0].update(change)
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_packaged_aliases_match_explicit_legacy_compatibility_aliases():
    from qman.model_cards import load_model_cards, RUNTIME_MODEL_ALIASES
    packaged = load_model_cards()["runtime_selector_aliases"]
    legacy_selectors = {"gpt-6-astra", "gpt-6.1-sol", "claude-fable-5.1"}
    assert packaged == {
        key: {"provider": value[0], "model": value[1]}
        for key, value in RUNTIME_MODEL_ALIASES.items() if key not in legacy_selectors
    }
    assert legacy_selectors.isdisjoint(packaged)


def test_live_unknown_and_conflicting_vendor_never_substitute():
    for model, vendor in (("gpt61sol", None), ("claude-opus-5.5", "OpenAI")):
        with patch("qman.live_consult.native_quota", side_effect=ValueError("mocked")):
            result = consult_live("copilot", "assistant", model=model, model_provider=vendor)
        assert result["model_cards_and_api_cost_reference"]["selection_status"] == "no_match"
        assert result["agents"][0]["cost"]["api_reference"]["reference_status"] == "unavailable"


def test_live_codex_model_only_one_selected_collection_and_consent():
    from qman.codex_collector import CollectionError
    with patch("qman.live_consult.collect_profile", side_effect=CollectionError("mocked")) as collect, \
         patch("qman.live_consult.native_quota") as native:
        result = consult_live("codex", "personal", model="gpt-6.2-sol", allow_managed_refresh=True)
    collect.assert_called_once_with("personal", allow_managed_refresh=True, timeout=ANY)
    native.assert_not_called()
    assert result["requested_model"] == "gpt-6.2-sol"
    assert len(result["model_cards_and_api_cost_reference"]["models"]) == 1


@pytest.mark.parametrize("field,value", [
    ("ownership", {"owner": "Qman", "reference_only": "yes"}),
    ("import_provenance", {"source": True, "source_as_of": "2026-10-26"}),
    ("go_plans", {"Go": {"usd_per_month": True}}),
])
def test_malformed_metadata_members(tmp_path, field, value):
    from qman.model_cards import load_model_cards
    body = json.loads(FIXTURE.read_text())
    body[field] = value
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_export_override_retains_declared_metadata_but_labels_trust(tmp_path, capsys):
    from qman.model_cards import load_model_cards
    body = load_model_cards()
    path = tmp_path / "external.json"
    path.write_text(json.dumps(body))
    assert main(["models", "--export-cards", "--scorecard", str(path)]) == 0
    exported = json.loads(capsys.readouterr().out)
    for key, value in body.items():
        if key in ("ownership", "import_provenance"):
            assert exported["declared_" + key] == value
        else:
            assert exported[key] == value
    assert exported["ownership"] == {"owner": "external_unverified"}
    assert "import_provenance" not in exported
    assert exported["catalog_verification"] == "external_unverified"
    path.write_text(json.dumps(exported))
    assert load_model_cards(path) == exported
    assert main(["models", "--export-cards", "--scorecard", str(path)]) == 0
    assert json.loads(capsys.readouterr().out) == exported
