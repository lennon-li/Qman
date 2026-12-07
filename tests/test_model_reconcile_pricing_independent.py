from qman.model_cards import load_model_cards
from qman.model_reconcile import scan
from qman.survey_store import write_verified_snapshot


def test_pricing_change_is_reported_without_provider_catalog(tmp_path):
    write_verified_snapshot(
        tmp_path / "openai-pricing-watch.json",
        records=[{"provider": "openai", "sha256": "a" * 64,
                  "changed_since_previous_check": True,
                  "numeric_pricing_verified": False}],
        source="https://openai.com/api/pricing/", verified_at=1000,
    )
    report = scan(load_model_cards(), tmp_path, now=1001)
    assert any(item["kind"] == "pricing_page_changed" and item["provider"] == "openai"
               for item in report["change_candidates"])
