"""Assistant: 15,000 monthly credits, monthly reset only; a valid fresh percentage suffices."""
import json
from unittest.mock import patch

import pytest

from qman.profiles import configuration

from qman.consult_view import consult_resources, consultation_table
from qman.contract import validate
from qman.external_usage import parse_copilot_sdk_quota, store_external
from qman.live_consult import consult_live, live_consultation_table
from qman.model_cards import load_model_cards
from qman.store import Store

T = 1_800_000_000.0
RESET = "2027-02-01T00:00:00Z"            # after T + 10
RESET_EPOCH = 1801440000.0


def premium(limit=15000, used=3000, pct=80, **extra):
    return {"premium_interactions": {"entitlementRequests": limit, "usedRequests": used,
                                     "remainingPercentage": pct, "resetDate": RESET, **extra}}


def assistant(tmp_path, snapshots, *, now=T + 10, observed=T):
    raw = json.dumps({"observedAt": observed, "quotaSnapshots": snapshots})
    store = Store(tmp_path / "assistant.db")
    store.migrate()
    store_external(store, provider="copilot", profile="assistant", source="copilot_sdk_account_quota",
                   windows=parse_copilot_sdk_quota(raw), billing=None, now=observed)
    out = consult_resources(store, provider="copilot", profile="assistant", now=now)
    store.close()
    return out


def allowance(out):
    return out["resources"][0]["plan_allowance"]


def bucket(out, name="premium_interactions"):
    return next(w for w in out["resources"][0]["windows"] if w["bucket_id"] == name)


def test_owner_fact_is_recorded_with_exact_scope():
    fact = next(f for f in configuration().plan_facts if f["profile"] == "assistant")
    assert fact["provider"] == "copilot" and fact["plan_kind"] == "monthly_ai_credits"
    assert fact["five_hour_window"] is False and fact["provider_verified"] is False
    assert fact["source"] == "owner_reported"
    assert fact["reset_windows"] == [{"window": "monthly"}]
    assert fact["monthly_credit_allowance"] == {
        "credits": 15000, "native_bucket": "premium_interactions", "native_limit_units": 15000,
        "percentage_sufficient": True, "absolute_balance_known": False}


def test_valid_fresh_percentage_is_shown_clearly_without_a_balance(tmp_path):
    out = assistant(tmp_path, premium())
    assert validate(out) == []
    a = allowance(out)
    assert a == {"kind": "monthly_ai_credits", "credits_entitlement": 15000,
                 "native_bucket": "premium_interactions", "remaining_percent": 80.0,
                 "percent_status": "fresh", "source": "copilot_sdk_account_quota",
                 "observed_at_utc_epoch": T, "owner_reported": True, "provider_verified": False,
                 "absolute_balance_known": False}
    row = bucket(out)
    assert row["monthly_credit_remaining_percent"] == 80.0
    assert row["plan_window_status"] == "owner_confirmed_monthly_credit_allowance"
    assert row["plan_allowance_applicable"] is True
    text = consultation_table(out)
    assert "80% remaining" in text and "15,000" in text and "not provider-verified" in text
    assert "no absolute balance" in text and "separate counter" not in text


def test_raw_native_evidence_and_provenance_are_preserved(tmp_path):
    out = assistant(tmp_path, premium())
    row = bucket(out)
    assert row["source"] == "copilot_sdk_account_quota"
    assert row["evidence_status"] == "copilot_sdk_client_report_unverified"
    assert row["bucket_id"] == "premium_interactions"
    assert (row["limit_units_reported"], row["used_units_reported"],
            row["remaining_percent_at_observation"]) == (15000.0, 3000.0, 80.0)
    assert row["resets_at_utc_epoch"] == RESET_EPOCH
    assert out["resources"][0]["quota_state"] == "client_reported_unverified"
    assert out["resources"][0]["identity_assurance"] == "unverified"
    assert row["remaining_percent_current"] is None, "provider-verified current quota stays unknown"


@pytest.mark.parametrize("now,status", [
    (T + 10, "fresh"), (T + 299, "fresh"),
    (T + 300, "stale_historical"), (T + 5000, "stale_historical"),
    (RESET_EPOCH + 1, "reset_elapsed_historical")])
def test_clock_boundaries_withhold_non_fresh_percentages(tmp_path, now, status):
    out = assistant(tmp_path, premium(), now=now)
    a = allowance(out)
    assert a["percent_status"] == status
    assert (a["remaining_percent"] == 80.0) == (status == "fresh")
    if status != "fresh":
        assert bucket(out)["remaining_percent_at_observation"] == 80.0
        assert "percentage unknown" in consultation_table(out)


def test_future_dated_observation_is_not_a_fresh_percentage(tmp_path):
    out = assistant(tmp_path, premium(), now=T - 1000)
    assert allowance(out)["remaining_percent"] is None


@pytest.mark.parametrize("limit", [100, 14999, 15001, 300])
def test_entitlement_mismatch_is_unknown(tmp_path, limit):
    out = assistant(tmp_path, premium(limit=limit, used=0, pct=100))
    assert allowance(out)["remaining_percent"] is None
    assert allowance(out)["percent_status"] == "entitlement_mismatch_unknown"
    assert bucket(out)["plan_allowance_applicable"] is None


def test_unlimited_entitlement_is_not_a_15000_credit_percentage(tmp_path):
    unlimited = {"premium_interactions": {"entitlementRequests": -1, "usedRequests": 3000,
                                          "isUnlimitedEntitlement": True, "resetDate": RESET}}
    out = assistant(tmp_path, unlimited)
    assert allowance(out)["remaining_percent"] is None
    assert allowance(out)["percent_status"] == "entitlement_mismatch_unknown"


@pytest.mark.parametrize("pct", [-1, 101, float("nan"), "80", None, True])
def test_malformed_percentage_never_reaches_the_summary(tmp_path, pct):
    try:
        out = assistant(tmp_path, premium(pct=pct))
    except ValueError:
        return                                  # rejected at ingestion is equally safe
    assert allowance(out)["percent_status"] != "fresh" and allowance(out)["remaining_percent"] is None


def test_other_copilot_buckets_remain_separate_counters(tmp_path):
    out = assistant(tmp_path, {**premium(), "chat": {"entitlementRequests": 100, "usedRequests": 20,
                                                 "remainingPercentage": 80},
                          "completions": {"entitlementRequests": 15000, "usedRequests": 0,
                                          "remainingPercentage": 100}})
    for name in ("chat", "completions"):
        row = bucket(out, name)
        assert row["plan_window_status"] == "separate_counter_not_monthly_credits"
        assert row["plan_allowance_applicable"] is False
        assert "monthly_credit_remaining_percent" not in row
    assert allowance(out)["remaining_percent"] == 80.0


def test_no_premium_bucket_means_no_percentage(tmp_path):
    out = assistant(tmp_path, {"chat": {"entitlementRequests": 100, "usedRequests": 20,
                                    "remainingPercentage": 80}})
    assert allowance(out)["percent_status"] == "no_matching_native_bucket"
    assert allowance(out)["remaining_percent"] is None


def test_live_path_uses_the_same_rule():
    import time
    now = time.time()
    raw = json.dumps({"observedAt": now - 5, "quotaSnapshots": premium(pct=64, used=5400)})
    raw = raw.replace(RESET, "2099-01-01T00:00:00Z")
    with patch("qman.live_consult.native_quota", return_value=raw):
        out = consult_live(provider="copilot")
    assert validate(out) == []
    row = out["resources"][0]
    assert row["plan_allowance"]["remaining_percent"] == 64.0
    assert row["plan_allowance"]["percent_status"] == "fresh"
    legacy = out["agents"][0]
    assert legacy["plan_allowance"]["remaining_percent"] == 64.0
    assert legacy["windows"][0]["remaining_percent"] == 64.0           # raw legacy field untouched
    assert "64% remaining" in live_consultation_table(out)


def test_live_failure_gives_no_percentage():
    with patch("qman.live_consult.native_quota", side_effect=ValueError("native_copilot_timeout")):
        out = consult_live(provider="copilot")
    row = out["resources"][0]
    assert row["failure"]["reason"] == "native_copilot_timeout"
    assert row["plan_allowance"]["remaining_percent"] is None


def test_prof_remains_weekly_only_and_other_accounts_have_no_allowance(tmp_path):
    facts = {f["profile"]: f for f in configuration().plan_facts}
    research = facts["research"]
    assert research["plan_kind"] == "academic_research" and research["five_hour_window"] is False
    assert research["reset_windows"] == [{"window": "weekly", "duration_minutes": 10080}]
    assert "monthly_credit_allowance" not in research
    store = Store(tmp_path / "other.db")
    store.migrate()
    out = consult_resources(store, now=T)
    store.close()
    assert all("plan_allowance" not in r for r in out["resources"] if r["profile"] != "assistant")


def test_packaged_catalog_omits_private_plan_facts():
    current = load_model_cards()
    assert "account_plan_facts" not in current
    assert "policy_owner" not in current["ownership"]
    assert current["ownership"]["owner"] == "Qman"
