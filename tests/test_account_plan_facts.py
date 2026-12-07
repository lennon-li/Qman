"""Owner plan facts annotate observations; never collect or authorize usage."""
from copy import deepcopy
import json
from unittest.mock import ANY, patch

import pytest

from qman.profiles import configuration

from qman.consult import consult_codex
from qman.consult_providers import consult_other
from qman.consult_view import consult_resources, consultation_table
from qman.live_consult import consult_live, live_consultation_table
from qman.model_cards import load_model_cards
from qman.codex_monitor import apply_read
from qman.external_usage import parse_copilot_sdk_quota, store_external
from qman.store import Store
from test_codex_monitor import T, sample


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "plans.sqlite")
    db.migrate()
    yield db
    db.close()



def catalog_with_synthetic_plans():
    cards = load_model_cards()
    cards["account_plan_facts"] = sorted(deepcopy(configuration().plan_facts),
                                         key=lambda fact: fact["provider"], reverse=True)
    return cards


def assert_plan(row, provider, profile, kind, window):
    fact = row["account_plan_fact"]
    assert (fact["provider"], fact["profile"]) == (provider, profile)
    assert fact["plan_kind"] == kind
    assert fact["reset_windows"] == [window]
    assert fact["five_hour_window"] is False
    assert fact["source"] == "owner_reported"
    assert fact["confirmed_on"] == "2026-11-01"
    assert fact["provider_verified"] is False
    assert "resets_at" not in fact and "remaining" not in fact


def test_owned_source_contains_only_the_two_owner_confirmed_profiles():
    facts = catalog_with_synthetic_plans()["account_plan_facts"]
    assert len(facts) == 2
    for fact, provider, profile, kind, window in (
        (facts[0], "copilot", "assistant", "monthly_ai_credits", {"window": "monthly"}),
        (facts[1], "codex", "research", "academic_research",
         {"window": "weekly", "duration_minutes": 10080}),
    ):
        assert_plan({"account_plan_fact": fact}, provider, profile, kind, window)


def test_unavailable_live_prof_has_weekly_plan_without_synthetic_windows():
    with patch("qman.live_consult.collect_profile") as collector, \
         patch("qman.live_consult.native_quota") as copilot:
        result = consult_live(provider="codex", profile="research")
    collector.assert_not_called()
    copilot.assert_not_called()
    row = result["agents"][0]
    assert row["windows"] == [] and row["status"] == "unavailable"
    assert_plan(row, "codex", "research", "academic_research",
                {"window": "weekly", "duration_minutes": 10080})
    text = live_consultation_table(result)
    assert "weekly only" in text and "no 5h window" in text
    assert "owner_reported" in text and "2026-11-01" in text
    assert "not provider-verified" in text


def test_unavailable_live_phil_labels_monthly_credits():
    with patch("qman.live_consult.native_quota", side_effect=ValueError("offline")):
        result = consult_live(provider="copilot", profile="assistant")
    row = result["agents"][0]
    assert row["windows"] == []
    assert_plan(row, "copilot", "assistant", "monthly_ai_credits", {"window": "monthly"})
    text = live_consultation_table(result)
    assert "monthly AI credits" in text and "monthly reset only" in text
    assert "no 5h window" in text


@pytest.mark.parametrize("profile", ["research", "assistant"])
def test_cached_unavailable_plans_and_human_output(store, profile):
    with patch("qman.live_consult.collect_profile") as codex, \
         patch("qman.live_consult.native_quota") as copilot:
        result = consult_resources(store, profile=profile, now=T+2)
    codex.assert_not_called()
    copilot.assert_not_called()
    row = result["resources"][0]
    assert row["windows"] == [] and row["quota_state"] == "unknown"
    assert row["account_plan_fact"]["profile"] == profile
    text = consultation_table(result)
    assert ("weekly only" if profile == "research" else "monthly AI credits") in text
    assert "no 5h window" in text


def test_cached_prof_retains_conflicting_raw_window_and_labels_it(store):
    apply_read(store, sample("research", used=10), bind=True, now=T+1)
    direct = consult_codex(store, ("research",), now=T+2)["resources"][0]
    assert direct["account_plan_fact"]["reset_windows"] == [
        {"window": "weekly", "duration_minutes": 10080}]
    assert direct["owner_plan_observed_window_conflict"] is True
    primary, weekly = direct["windows"]
    assert primary["duration_minutes"] == 300
    assert primary["used_percent_observed"] == 10
    assert primary["remaining_percent_at_observation"] == 90
    assert primary["resets_at_utc_epoch"] == T+5000
    assert primary["plan_window_status"] == "owner_plan_observed_window_conflict"
    assert primary["plan_allowance_applicable"] is False
    assert weekly["plan_window_status"] == "consistent_with_owner_plan"
    result = consult_resources(store, provider="codex", profile="research", now=T+2)
    text = consultation_table(result)
    assert "300m" in text and "10080m" in text
    assert "owner-plan/observed-window conflict" in text
    assert "raw observation; not an applicable plan allowance" in text


def test_live_prof_retains_conflicting_raw_window_and_labels_it():
    with patch("qman.live_consult.collect_profile", return_value=sample()) as collector:
        result = consult_live(provider="codex", profile="research", allow_managed_refresh=True)
    collector.assert_called_once_with("research", allow_managed_refresh=True, timeout=ANY)
    row = result["agents"][0]
    primary, weekly = row["windows"]
    assert primary["duration_minutes"] == 300
    assert primary["used_percent"] == 25
    assert primary["reset_at_utc_epoch"] == T+5000
    assert primary["plan_allowance_applicable"] is False
    assert row["owner_plan_observed_window_conflict"] is True
    assert weekly["plan_window_status"] == "consistent_with_owner_plan"
    text = live_consultation_table(result)
    assert "owner-plan/observed-window conflict" in text
    assert "raw observation; not an applicable plan allowance" in text


@pytest.mark.parametrize("profile", ["work", "personal"])
def test_other_codex_profiles_keep_observed_independent_windows(store, profile):
    apply_read(store, sample(profile), bind=True, now=T+1)
    cached = consult_codex(store, (profile,), now=T+2)["resources"][0]
    with patch("qman.live_consult.collect_profile", return_value=sample(profile)):
        live = consult_live(provider="codex", profile=profile, allow_managed_refresh=True)["agents"][0]
    for row in (cached, live):
        assert "account_plan_fact" not in row
        assert "owner_plan_observed_window_conflict" not in row
        assert [w["duration_minutes"] for w in row["windows"]] == [300, 10080]
        assert all("plan_allowance_applicable" not in w for w in row["windows"])


def test_external_cost_override_cannot_redefine_trusted_plans(store, tmp_path):
    payload = catalog_with_synthetic_plans()
    payload["account_plan_facts"][1]["reset_windows"] = [{"window": "5h", "duration_minutes": 300}]
    payload["account_plan_facts"][1]["five_hour_window"] = True
    payload["account_plan_facts"][0]["plan_kind"] = "chat_completions"
    path = tmp_path / "untrusted-costs.json"
    path.write_text(json.dumps(payload))
    with patch("qman.live_consult.native_quota", side_effect=ValueError("offline")):
        live = consult_live(cost_catalog=path, provider="codex", profile="research", model="unknown")
    cached = consult_resources(store, now=T+2, cost_catalog=path, model="unknown")
    research = next(r for r in cached["resources"] if r["profile"] == "research")
    for row in (research, live["agents"][0]):
        assert_plan(row, "codex", "research", "academic_research",
                    {"window": "weekly", "duration_minutes": 10080})
        assert row["model_entitlement"] == "unknown"
    assistant = next(r for r in cached["resources"] if r["profile"] == "assistant")
    assert assistant["account_plan_fact"]["plan_kind"] == "monthly_ai_credits"


def test_phil_native_counters_are_never_monthly_credit_allowances(store):
    raw = json.dumps({"observedAt": T, "quotaSnapshots": {
        "chat": {"entitlementRequests": 100, "usedRequests": 20, "remainingPercentage": 80},
        "completions": {"entitlementRequests": 100, "usedRequests": 30, "remainingPercentage": 70},
    }})
    store_external(store, provider="copilot", profile="assistant", source="copilot_sdk_account_quota",
                   windows=parse_copilot_sdk_quota(raw), billing=None, now=T)
    cached = consult_other(store, "copilot", now=T+2)[0]
    with patch("qman.live_consult.native_quota", return_value=raw), \
         patch("qman.live_consult.time.time", return_value=T+2):
        result = consult_live(provider="copilot", profile="assistant")
    live = result["agents"][0]
    for row in (cached, live):
        assert len(row["windows"]) == 2
        assert all(w["plan_allowance_applicable"] is False for w in row["windows"])
        assert all(w["plan_window_status"] == "separate_counter_not_monthly_credits"
                   for w in row["windows"])
        assert row["owner_plan_observed_window_conflict"] is False
    assert "separate counter; not monthly AI credits" in live_consultation_table(result)
    assert "separate counter; not monthly AI credits" in consultation_table(
        consult_resources(store, provider="copilot", now=T+2))


@pytest.mark.parametrize("provider,profile", [("codex", "assistant"), ("copilot", "research"),
                                             ("copilot", "other")])
def test_plan_annotation_is_provider_and_profile_scoped(provider, profile):
    from qman.account_plans import annotate_account_plan
    row = {"provider": provider, "profile": profile, "windows": []}
    original = deepcopy(row)
    annotate_account_plan(row)
    assert row == original


@pytest.mark.parametrize("duration,window", [(300, "primary"), (None, "five_hour"),
                                             (10080, "weekly"), (1440, "daily")])
def test_phil_conflicting_timers_preserve_raw_rows(duration, window):
    from qman.account_plans import annotate_account_plan
    raw = {"window": window, "duration_minutes": duration, "remaining_percent": 80}
    row = {"provider": "copilot", "profile": "assistant", "windows": [deepcopy(raw)]}
    annotate_account_plan(row)
    assert row["owner_plan_observed_window_conflict"] is True
    assert all(row["windows"][0][key] == value for key, value in raw.items())
    assert row["windows"][0]["plan_allowance_applicable"] is False


@pytest.mark.parametrize("change", [
    "missing_weekly_duration", "wrong_weekly_duration", "unknown_plan_kind",
    "monthly_fixed_duration", "five_hour_contradiction",
])
def test_packaged_plan_semantics_reject_invalid_annotations(tmp_path, change):
    # Persist the review reproduction against the trusted package-data boundary.
    body = catalog_with_synthetic_plans()
    research = next(f for f in body["account_plan_facts"] if f["profile"] == "research")
    assistant = next(f for f in body["account_plan_facts"] if f["profile"] == "assistant")
    if change == "missing_weekly_duration":
        research["reset_windows"][0].pop("duration_minutes")
    elif change == "wrong_weekly_duration":
        research["reset_windows"][0]["duration_minutes"] = 300
    elif change == "unknown_plan_kind":
        research["plan_kind"] = "unknown_future_plan"
    elif change == "monthly_fixed_duration":
        assistant["reset_windows"][0]["duration_minutes"] = 43200
    else:
        research["five_hour_window"] = True
    path = tmp_path / "package-cards.json"
    path.write_text(json.dumps(body))
    with patch("qman.model_cards.default_model_cards_path", return_value=path):
        with pytest.raises(ValueError):
            load_model_cards()


@pytest.mark.parametrize("change", [
    {"confirmed_on": "2026-02-30"}, {"provider_verified": "false"},
    {"five_hour_window": 0}, {"reset_windows": "monthly"},
    {"reset_windows": [{"window": "weekly", "duration_minutes": True}]},
    {"reset_windows": [{"window": "weekly", "duration_minutes": 0}]},
    {"profile": None},
])
def test_account_plan_metadata_is_validated(tmp_path, change):
    payload = catalog_with_synthetic_plans()
    payload["account_plan_facts"][0].update(change)
    path = tmp_path / "malformed.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_duplicate_account_plan_identity_is_invalid(tmp_path):
    payload = catalog_with_synthetic_plans()
    payload["account_plan_facts"].append(deepcopy(payload["account_plan_facts"][0]))
    path = tmp_path / "duplicate-profile.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_model_cards(path)


def test_monthly_observation_is_not_assumed_to_be_a_request_counter_or_fixed_duration():
    from qman.account_plans import annotate_account_plan
    row = {"provider": "copilot", "profile": "assistant", "windows": [
        {"window": "monthly", "duration_minutes": None, "source": "manual_record"}]}
    annotate_account_plan(row)
    assert row["owner_plan_observed_window_conflict"] is False
    assert row["windows"][0]["plan_window_status"] == "consistent_with_owner_plan"
    # A matching timer alone doesn't establish AI credit units or allowance.
    assert row["windows"][0]["plan_allowance_applicable"] is None
    assert row["account_plan_fact"]["reset_windows"] == [{"window": "monthly"}]


def test_unclassified_counter_does_not_create_a_plan_window_or_reset():
    from qman.account_plans import annotate_account_plan
    raw = {"bucket_id": "primary", "duration_minutes": None, "reset_at_utc_epoch": None}
    row = {"provider": "codex", "profile": "research", "windows": [deepcopy(raw)]}
    annotate_account_plan(row)
    assert row["windows"][0]["plan_window_status"] == "observed_window_unclassified"
    assert row["windows"][0]["plan_allowance_applicable"] is None
    assert all(row["windows"][0][key] == value for key, value in raw.items())
