"""Agent-facing contract: versioned schema, compatibility and installed-CLI consumption."""
import json
import time
from hashlib import sha256

import pytest

from cli_harness import run_cli, run_json
from qman.codex import normalize_codex_rate_limits
from qman.codex_collector import VerifiedRead
from qman.codex_monitor import apply_read
from qman.consult_view import consult_resources
from qman.contract import SCHEMA_REVISION, SCHEMA_VERSION, load_schema, resource_freshness, validate
from qman.live_consult import consult_live
from qman.store import Store

LEGACY_CACHED_TOP = {"mode", "provider", "requested_model", "requested_model_provider",
                     "as_of_utc_epoch", "authorization_owner", "execution_authorized",
                     "dispatch_enabled", "schema_version", "resources",
                     "model_cards_and_api_cost_reference"}
LEGACY_LIVE_TOP = {"mode", "agents", "database_used", "requested_model", "requested_model_provider",
                   "execution_authorized", "dispatch_enabled", "collected_at_utc_epoch",
                   "model_cards_and_api_cost_reference"}
LEGACY_RESOURCE = {"profile", "provider", "windows", "quota_state", "quota_reason",
                   "identity_bound", "ordinary_usage_allowed", "model_entitlement", "cost"}


def codex_read(profile, *, used=10, age=0.0, ttl=300, reset_in=3600):
    now = time.time()
    payload = {"accountId": "backend-" + profile, "ordinaryUsageAllowed": True, "rateLimits": {},
               "rateLimitsByLimitId": {"codex": {
                   "primary": {"usedPercent": used, "windowDurationMins": 300,
                               "resetsAt": int(now + reset_in)},
                   "secondary": {"usedPercent": 45, "windowDurationMins": 10080,
                                 "resetsAt": int(now + 86400)}}}}
    snap = normalize_codex_rate_limits(payload, input_kind="read", observed_at=now - age,
                                       stale_after=ttl, source="codex_app_server_0.163.0")
    return VerifiedRead(profile, "backend-" + profile,
                        sha256((profile + "@example.test").encode()).hexdigest(), snap)


@pytest.fixture
def seeded(tmp_path):
    path = tmp_path / "contract.db"
    store = Store(path)
    store.migrate()
    apply_read(store, codex_read("personal", used=10), bind=True, now=time.time())       # fresh
    apply_read(store, codex_read("research", used=100), bind=True, now=time.time())     # exhausted
    store.close()
    return path


def cached(tmp_path, db, *args):
    code, out, proc = run_json(tmp_path, "--db", str(db), "consult", *args, record=False)
    return code, out, proc


def resource(out, profile):
    return next(r for r in out["resources"] if r["profile"] == profile)


def window(row, name):
    return next(w for w in row["windows"] if w.get("window") == name)


def test_schema_command_prints_the_shipped_machine_readable_contract(tmp_path):
    code, out, proc = run_json(tmp_path, "schema", record=False)
    assert code == 0 and out == load_schema()
    assert out["$id"] if "$id" in out else out["title"]
    assert out["properties"]["schema_version"]["const"] == SCHEMA_VERSION


def test_fresh_exhausted_and_unknown_states_through_installed_cli(tmp_path, seeded):
    code, out, _ = cached(tmp_path, seeded, "--provider", "codex")
    assert code == 0 and validate(out) == []
    assert out["schema_version"] == 1 and out["schema_revision"] == SCHEMA_REVISION
    assert out["consultation_mode"] == "cached" and out["database_used"] is True
    personal, research, work = resource(out, "personal"), resource(out, "research"), resource(out, "work")
    assert personal["quota_state"] == "headroom_reported" and personal["freshness"]["state"] == "fresh"
    assert window(personal, "primary")["remaining_percent_current"] == 90
    assert window(personal, "primary")["remaining_percent_at_observation"] == 90
    assert research["quota_state"] == "exhausted_observed"
    assert window(research, "primary")["remaining_percent_current"] == 0
    assert window(research, "primary")["quota_status"] == "exhausted"
    assert work["quota_state"] == "unknown" and work["freshness"]["state"] == "unknown"
    assert work["windows"] == []


def test_stale_observation_keeps_raw_but_never_reports_current_headroom(tmp_path):
    path = tmp_path / "stale.db"
    store = Store(path)
    store.migrate()
    apply_read(store, codex_read("personal", used=10, age=1000, ttl=300), bind=True, now=time.time() - 1000)
    store.close()
    code, out, _ = cached(tmp_path, path, "--provider", "codex", "--profile", "personal")
    row = out["resources"][0]
    assert validate(out) == [] and row["freshness"]["state"] == "stale"
    primary = window(row, "primary")
    assert primary["remaining_percent_at_observation"] == 90      # raw evidence kept
    assert primary["remaining_percent_current"] is None           # effective value withheld
    assert primary["quota_status"] == "unknown" and primary["observation_fresh"] is False
    assert row["quota_state"] == "unknown"


def test_past_reset_hint_on_fresh_observation_is_not_current(tmp_path):
    path = tmp_path / "reset.db"
    store = Store(path)
    store.migrate()
    apply_read(store, codex_read("personal", used=10, age=100, ttl=100000, reset_in=-50),
               bind=True, now=time.time() - 100)
    store.close()
    code, out, _ = cached(tmp_path, path, "--provider", "codex", "--profile", "personal")
    primary = window(out["resources"][0], "primary")
    assert primary["observation_fresh"] is True
    assert primary["remaining_percent_at_observation"] == 90
    assert primary["remaining_percent_current"] is None and primary["quota_status"] == "unknown"
    assert primary["seconds_until_reset_hint"] is None
    assert window(out["resources"][0], "secondary")["remaining_percent_current"] == 55


@pytest.mark.parametrize("offset,state,current", [
    (-1, "future_dated", None), (0, "fresh", 90), (299.999, "fresh", 90),
    (300, "stale", None), (301, "stale", None)])
def test_consult_clock_boundaries_around_observation_and_ttl(tmp_path, offset, state, current):
    from test_codex_monitor import T, sample
    store = Store(tmp_path / "clock.db")
    store.migrate()
    apply_read(store, sample("personal", used=10, ttl=300), bind=True, now=T)
    out = consult_resources(store, provider="codex", profile="personal", now=T + offset)
    store.close()
    row = out["resources"][0]
    assert validate(out) == []
    assert row["freshness"]["state"] == state
    assert window(row, "secondary")["remaining_percent_current"] in (55, None)
    assert window(row, "primary")["remaining_percent_current"] == current


def test_resource_freshness_rule_uses_the_oldest_window_and_future_stamps():
    fresh = {"observed_at_utc_epoch": 10.0, "fresh_until_utc_epoch": 310.0, "observation_fresh": True}
    old = {"observed_at_utc_epoch": 1.0, "fresh_until_utc_epoch": 5.0, "observation_fresh": False}
    assert resource_freshness([fresh], 11.0)["state"] == "fresh"
    assert resource_freshness([fresh, old], 11.0) == {
        "state": "stale", "observed_at_utc_epoch": 1.0, "fresh_until_utc_epoch": 5.0}
    assert resource_freshness([fresh], 9.0)["state"] == "future_dated"


def test_freshness_with_no_windows_or_malformed_windows_is_unknown():
    assert resource_freshness([], 1.0)["state"] == "unknown"
    assert resource_freshness([{"observed_at_utc_epoch": "x"}, {}], 1.0)["state"] == "unknown"
    assert resource_freshness([{"observed_at_utc_epoch": float("nan"),
                                "fresh_until_utc_epoch": 5.0}], 1.0)["state"] == "unknown"


def test_wrong_profile_for_provider_is_a_json_error(tmp_path, seeded):
    code, out, _ = cached(tmp_path, seeded, "--provider", "codex", "--profile", "assistant")
    assert code == 2 and out["error"] == "local_state_unavailable_or_invalid"
    assert out["reason"] == "invalid_scope" and out["retryable"] is False
    code, out, _ = run_json(tmp_path, "consult", "--live", "--provider", "codex",
                            "--profile", "assistant", record=False)
    assert code == 2 and out["error"] == "invalid_live_scope"


def test_no_model_match_is_unknown_never_an_entitlement_claim(tmp_path, seeded):
    code, out, _ = cached(tmp_path, seeded, "--provider", "codex", "--model", "no-such-model-xyz")
    assert code == 0 and validate(out) == []
    assert out["requested_model"] == "no-such-model-xyz"
    assert all(r["model_entitlement"] == "unknown" for r in out["resources"])
    assert out["resources"][0]["cost"]["api_reference"]["reference_status"] == "unavailable"
    code, live, _ = run_json(tmp_path, "consult", "--live", "--provider", "claude", "--strict-live",
                             "--model", "no-such-model-xyz", record=False)
    assert code == 0 and validate(live) == []
    assert all(r["model_entitlement"] == "unknown" for r in live["resources"])


def test_unverified_client_reports_are_labeled_unverified(tmp_path):
    from test_remediation_provenance import seed
    seed(tmp_path / "u.db", 10)
    code, out, _ = run_json(tmp_path, "--db", str(tmp_path / "u.db"), "consult", "--provider", "claude",
                            record=False)
    row = resource(out, "writer")
    assert row["identity_assurance"] == "unverified" and row["identity_bound"] is False
    assert row["quota_read_current"] is False
    assert all(w["remaining_percent_current"] is None for w in row["windows"])
    assert all(w["remaining_percent_at_observation"] is not None for w in row["windows"])


def test_cached_and_live_outputs_validate_and_share_the_resource_vocabulary(tmp_path, seeded):
    _, cached_out, _ = cached(tmp_path, seeded)
    _, live_out, _ = run_json(tmp_path, "--db", str(seeded), "consult", "--live", record=True)
    assert validate(cached_out) == [] and validate(live_out) == []
    shared = {"profile", "provider", "windows", "quota_state", "freshness", "identity_assurance",
              "quota_read_current", "source_kind", "model_entitlement", "cost"}
    for out in (cached_out, live_out):
        assert out["schema_version"] == 1 and out["units"]["percent"]
        for row in out["resources"]:
            assert shared <= set(row)


def test_legacy_fields_remain_for_existing_callers(tmp_path, seeded):
    _, cached_out, _ = cached(tmp_path, seeded)
    assert LEGACY_CACHED_TOP <= set(cached_out)
    assert LEGACY_RESOURCE <= set(cached_out["resources"][0])
    _, live_out, _ = run_json(tmp_path, "--db", str(seeded), "consult", "--live", record=True)
    assert LEGACY_LIVE_TOP <= set(live_out)
    agent = live_out["agents"][0]
    assert {"provider", "profile", "status", "live", "windows", "reason"} <= set(agent)
    # Legacy live windows keep their original field names.
    live_windows = [w for a in live_out["agents"] for w in a["windows"]]
    assert all("remaining_percent" in w or "used_percent" in w for w in live_windows) or not live_windows


def test_library_and_cli_agree_on_the_cached_envelope(tmp_path, seeded):
    store = Store(seeded)
    lib = consult_resources(store, now=time.time(), provider="codex")
    store.close()
    _, out, _ = cached(tmp_path, seeded, "--provider", "codex")
    assert set(lib) == set(out)
    assert [r["profile"] for r in lib["resources"]] == [r["profile"] for r in out["resources"]]


def test_schema_validate_accepts_real_output_and_rejects_contract_violations(tmp_path, seeded):
    _, out, _ = cached(tmp_path, seeded)
    proc = run_cli(tmp_path, "schema", "--validate", stdin=json.dumps(out), record=False)
    assert proc.returncode == 0 and json.loads(proc.stdout)["valid"] is True
    broken = dict(out, schema_version=2)
    proc = run_cli(tmp_path, "schema", "--validate", stdin=json.dumps(broken), record=False)
    assert proc.returncode == 3 and json.loads(proc.stdout)["valid"] is False
    broken = json.loads(json.dumps(out))
    broken["resources"][0]["freshness"]["state"] = "very-fresh"
    assert validate(broken)
    for bad in ("not json", "[" * 100000, "x" * 5_000_000):
        proc = run_cli(tmp_path, "schema", "--validate", stdin=bad, record=False)
        assert proc.returncode == 2 and json.loads(proc.stdout)["error"] == "invalid_json_input"


def test_validator_rejects_wrong_types_and_missing_required_fields():
    schema = load_schema()
    assert validate({}, schema)
    assert validate([], schema)
    assert validate({"schema_version": True}, schema)


def test_live_resources_carry_failure_object_for_every_unavailable_row(monkeypatch):
    monkeypatch.setattr("qman.live_consult.native_quota",
                        lambda timeout=None, **kwargs: (_ for _ in ()).throw(ValueError("native_copilot_timeout")))
    out = consult_live()
    assert validate(out) == []
    for row in out["resources"]:
        if row["quota_state"] == "unavailable" or row.get("failure"):
            assert set(row["failure"]) >= {"reason", "category", "retryable", "next_action"}
