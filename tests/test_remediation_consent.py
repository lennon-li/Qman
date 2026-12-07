"""Managed Codex credential renewal is opt-in on every live entry point."""
import json

import pytest

from cli_harness import calls, run_cli, run_json
from qman.live_consult import consult_live

SURFACES = ("consult", "audit")
CODEX_PROFILES = ("work", "personal", "research", "review")


def codex_calls(tmp_path):
    return [c for c in calls(tmp_path) if c[0] == "codex"]


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("profile", CODEX_PROFILES)
def test_cli_live_default_never_calls_codex_collector(tmp_path, surface, profile):
    code, out, _ = run_json(tmp_path, surface, "--live", "--format", "json", "--provider", "codex", "--profile", profile)
    assert code == 0
    assert codex_calls(tmp_path) == []
    assert out["acquisition"]["managed_refresh_consented"] is False
    row = out["agents"][0]
    assert row["profile"] == profile and row["status"] == "unavailable"
    assert row["reason"] == "managed_refresh_consent_required"
    assert row["failure"]["category"] == "consent"
    assert row.get("attempted", False) is False


@pytest.mark.parametrize("surface", SURFACES)
def test_cli_live_all_scope_default_and_no_flag_never_call_codex(tmp_path, surface):
    for extra in ((), ("--no-managed-refresh",)):
        code, out, _ = run_json(tmp_path, surface, "--live", "--format", "json", *extra)
        assert code == 0
        assert codex_calls(tmp_path) == []
        assert {r["profile"] for r in out["agents"] if r["provider"] == "codex"} == set(CODEX_PROFILES)


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("profile", CODEX_PROFILES)
def test_cli_explicit_opt_in_calls_only_the_selected_profile(tmp_path, surface, profile):
    code, out, _ = run_json(tmp_path, surface, "--live", "--format", "json", "--allow-managed-refresh",
                            "--provider", "codex", "--profile", profile)
    assert code == 0
    assert codex_calls(tmp_path) == [["codex", [profile, True]]]
    assert out["acquisition"]["managed_refresh_consented"] is True
    # The synthetic collector fails with an allowlisted reason that is preserved.
    row = out["agents"][0]
    assert row["reason"] == "timeout" and row["failure"]["category"] == "timeout"
    assert row["failure"]["retryable"] is True


@pytest.mark.parametrize("surface", SURFACES)
def test_cli_conflicting_consent_flags_fail_before_any_collector_io(tmp_path, surface):
    proc = run_cli(tmp_path, surface, "--live", "--allow-managed-refresh", "--no-managed-refresh")
    assert proc.returncode == 2
    assert "not allowed with" in proc.stderr
    assert calls(tmp_path) == []


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("flags", [("--allow-managed-refresh",), ("--strict-live",),
                                   ("--deadline", "5"), ("--provider-timeout", "5")])
def test_cli_live_only_options_without_live_are_json_errors(tmp_path, surface, flags):
    code, out, proc = run_json(tmp_path, surface, *flags)
    assert code == 2
    assert out["error"] == "invalid_consult_options"
    assert out["reason"] == "live_only_option_without_live"
    assert out["retryable"] is False
    assert calls(tmp_path) == []


@pytest.mark.parametrize("flag", ["--deadline", "--provider-timeout"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "301", "1e9"])
def test_cli_invalid_time_bounds_fail_before_collector_io(tmp_path, flag, value):
    code, out, _ = run_json(tmp_path, "consult", "--live", "--allow-managed-refresh", flag, value)
    assert code == 2 and out["error"] == "invalid_live_scope"
    assert calls(tmp_path) == []


def test_cli_invalid_scope_and_selector_fail_before_collector_io(tmp_path):
    for args in (("--provider", "codex", "--profile", "assistant"), ("--profile", "../x"),
                 ("--model", "x" * 500)):
        code, out, _ = run_json(tmp_path, "consult", "--live", "--allow-managed-refresh", *args)
        assert code == 2 and out["error"] == "invalid_live_scope"
        assert calls(tmp_path) == []


def test_cli_consent_does_not_enable_other_providers_or_renewal_flags(tmp_path):
    code, out, _ = run_json(tmp_path, "consult", "--live", "--allow-managed-refresh",
                            "--provider", "copilot")
    assert code == 0
    assert calls(tmp_path) == [["copilot", None]]


def test_library_default_denies_codex_collection(monkeypatch):
    seen = []
    monkeypatch.setattr("qman.live_consult.collect_profile", lambda *a, **k: seen.append(a))
    monkeypatch.setattr("qman.live_consult.native_quota",
                        lambda timeout=None, **kwargs: (_ for _ in ()).throw(ValueError("native_copilot_timeout")))
    for profile in ("all", *CODEX_PROFILES):
        result = consult_live(provider="codex" if profile != "all" else "all", profile=profile)
        assert result["acquisition"]["managed_refresh_consented"] is False
    assert seen == []


@pytest.mark.parametrize("bad", ["yes", 1, 0, None, "false", []])
def test_library_consent_must_be_a_real_boolean_before_any_io(monkeypatch, bad):
    seen = []
    monkeypatch.setattr("qman.live_consult.collect_profile", lambda *a, **k: seen.append(a))
    monkeypatch.setattr("qman.live_consult.native_quota", lambda timeout=None, **kwargs: seen.append("c"))
    with pytest.raises(ValueError):
        consult_live(allow_managed_refresh=bad)
    assert seen == []


@pytest.mark.parametrize("kwargs", [{"deadline_seconds": 0}, {"deadline_seconds": float("nan")},
                                    {"deadline_seconds": 301}, {"provider_timeout_seconds": 31},
                                    {"provider_timeout_seconds": True}, {"db_path": 5}])
def test_library_invalid_bounds_fail_before_collector_io(monkeypatch, kwargs):
    seen = []
    monkeypatch.setattr("qman.live_consult.collect_profile", lambda *a, **k: seen.append(a))
    monkeypatch.setattr("qman.live_consult.native_quota", lambda timeout=None, **kwargs: seen.append("c"))
    with pytest.raises(ValueError):
        consult_live(allow_managed_refresh=True, **kwargs)
    assert seen == []


def test_help_documents_both_consent_flags(tmp_path):
    proc = run_cli(tmp_path, "consult", "--help", record=False)
    assert "--allow-managed-refresh" in proc.stdout and "--no-managed-refresh" in proc.stdout
    assert "default: denied" in proc.stdout.replace("\n", " ") or "(this is the default)" in proc.stdout.replace("\n", " ")
