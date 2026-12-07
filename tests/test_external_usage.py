"""Tests for restricted native statusline snapshots and GitHub billing reports."""
import io
import json
import subprocess
import sys

import pytest

from qman.external_usage import (
    parse_statusline, parse_copilot_org, store_external, load_external,
)
from qman.github_billing import collect_copilot_org
from qman.consult_view import consult_resources
from qman.cli import main
from qman.store import Store

NOW = 1800000000.0

AGY = {
    "product": "antigravity", "email": "secret-user@example.test",
    "transcript_path": "/home/secret/session", "conversation_id": "secret-conversation",
    "quota": {
        "gemini-weekly": {"remaining_fraction": .9378,
                          "reset_time": "2027-01-01T00:00:00Z"},
        "claude-pool": {"remaining_amount": 123,
                        "reset_time": "2027-01-02T00:00:00Z"},
    }, "cost": {"total_usd": .9}
}
CLAUDE = {
    "session_id": "sensitive-session-id", "workspace": "/home/secret",
    "rate_limits": {
        "five_hour": {"used_percentage": 36, "resets_at": NOW+7200},
        "seven_day": {"used_percentage": 75, "resets_at": NOW+604800},
    }
}
GITHUB = {
    "organization": "example-org",
    "timePeriod": {"year": 2026, "month": 10},
    "usageItems": [
        {"product": "Copilot", "sku": "Copilot AI Credits", "unitType": "credits",
         "model": "Claude X", "netQuantity": 25, "netAmount": .25, "grossAmount": .50},
        {"product": "Actions", "sku": "Actions minutes", "model": "Other",
         "netQuantity": 999, "netAmount": 99, "grossAmount": 100},
    ]
}


@pytest.fixture
def db(tmp_path):
    store=Store(tmp_path/"qman.sqlite")
    store.migrate()
    yield store, tmp_path/"qman.sqlite"
    store.close()


def test_agy_capture_parses_documented_quota_without_secrets(db):
    store, path=db
    parsed=parse_statusline("agy", json.dumps(AGY).encode())
    assert len(parsed)==2
    assert next(w for w in parsed if w["bucket_id"]=="gemini-weekly")[
        "remaining_percent"] == pytest.approx(93.78)
    assert all(set(w)=={
        "bucket_id", "used_percent", "remaining_percent",
        "remaining_units", "limit_units", "resets_at"} for w in parsed)
    assert store_external(store, provider="agy", profile="agy",
                          source="agy_statusline", windows=parsed, billing=None, now=NOW)=="applied"
    full=consult_resources(store, provider="agy", now=NOW+1)["resources"][0]
    assert full["quota_state"] == "client_reported_unverified"
    assert full["windows"][1]["remaining_percent_at_observation"] == pytest.approx(93.78)
    assert all(w["remaining_percent_current"] is None for w in full["windows"])
    assert not full["identity_bound"] and not full["quota_read_current"]
    raw=path.read_bytes()
    for forbidden in (b"secret-user", b"secret-conversation", b"/home/secret", b"total_usd"):
        assert forbidden not in raw


def test_claude_5h_weekly_capture_expiry_and_failure(db):
    store,path=db
    parsed=parse_statusline("claude",json.dumps(CLAUDE))
    assert [w["bucket_id"] for w in parsed] == ["five_hour","seven_day"]
    assert [w["remaining_percent"] for w in parsed]==[64,25]
    store_external(store, provider="claude", profile="writer", source="claude_statusline",
                   windows=parsed, billing=None, now=NOW)
    now=consult_resources(store, provider="claude", profile="writer",now=NOW+1)[
        "resources"][0]
    assert now["quota_state"]=="client_reported_unverified"
    assert now["windows"][0]["remaining_percent_at_observation"]==64
    stale=consult_resources(store,provider="claude",profile="writer",now=NOW+301)["resources"][0]
    assert stale["quota_state"]=="unknown"
    assert stale["windows"][0]["remaining_percent_current"] is None
    raw=path.read_bytes()
    assert b"sensitive-session-id" not in raw


@pytest.mark.parametrize("payload",[
    {}, {"product":"antigravity","quota":{}},
    {"product":"other","quota":{"test":{"remaining_fraction":.5}}},
    {"product":"antigravity","quota":{"x":{"remaining_fraction":2}}},
    {"product":"antigravity","quota":{"x":{"remaining_fraction":float("nan")}}},
    {"product":"antigravity","quota":{"x":{"remaining_fraction":.8,"reset_time":"tomorrow"}}},
])
def test_reject_bad_agy_and_never_persist_payload(db,payload):
    store,path=db
    before=path.read_bytes()
    with pytest.raises(ValueError):
        parse_statusline("agy",json.dumps(payload).encode())
    assert path.read_bytes()==before


@pytest.mark.parametrize("payload",[
    {"rate_limits": {}},
    {"rate_limits":{"five_hour":{"used_percentage":125}}},
    {"rate_limits":{"seven_day":{"used_percentage":-1}}},
    {"rate_limits":{"five_hour":{"used_percentage":15,"resets_at":float("nan")}}},
])
def test_reject_bad_claude(db,payload):
    with pytest.raises(ValueError):
        parse_statusline("claude",json.dumps(payload).encode())


def test_github_org_report_is_aggregate_not_account_remaining(db):
    store,_=db
    bill=parse_copilot_org(GITHUB, "example-org",2026,10)
    assert bill["net_credit_quantity_reported"]=="25"
    assert bill["net_billed_amount_usd_reported"]=="0.25"
    assert bill["included_credit_allowance"] is None
    assert bill["user_attribution"]=="not_verified_organization_aggregate"
    assert store_external(store,provider="copilot",profile="assistant",
                          source="github_org_ai_credit_usage",
                          windows=[],billing=bill,now=NOW)=="applied"
    row=consult_resources(store,provider="copilot",profile="assistant",now=NOW+1)["resources"][0]
    assert row["quota_state"]=="org_billing_reported"
    report=row["cost"]["provider_report"]
    assert report["net_credits_used"]=="25"
    assert report["net_usd_billed_org"]=="0.25"
    assert report["remaining_credits"] is None and not row["quota_read_current"]
    assert row["model_entitlement"]=="unknown"


def test_github_response_org_period_or_schema_mismatch_rejected():
    for changed in (
        {**GITHUB,"organization":"other"},
        {**GITHUB,"timePeriod":{"year":2025}},
        {**GITHUB,"usageItems":[{"product":"Copilot","netAmount":"NaN"}]},
    ):
        with pytest.raises(ValueError):
            parse_copilot_org(changed,"example-org",2026,10)


def test_live_billing_command_uses_scoped_GET_and_native_gh_credentials(db,monkeypatch):
    store,path=db
    original=subprocess.Popen
    calls=[]
    def fake(args,**kwargs):
        calls.append(args)
        return original([sys.executable,"-c","import json;print("+repr(json.dumps(GITHUB))+")"],
                        **kwargs)
    monkeypatch.setattr("qman.github_billing.subprocess.Popen",fake)
    result=collect_copilot_org(store,org="example-org",profile="assistant",
                               year=2026,month=10,now=NOW)
    assert result["outcome"]=="ok"
    assert calls[0][:4]==["gh","api","--method","GET"]
    assert calls[0][-1].endswith("year=2026&month=10")
    assert all("token" not in x.lower() for x in calls[0])
    # Only the payer slug is stored, never raw GitHub response or tokens.
    assert b"example-org" in path.read_bytes()
    assert b"Copilot AI Credits" not in path.read_bytes()


def test_gh_failure_does_not_overwrite_previous_report(db,monkeypatch):
    store,path=db
    billing=parse_copilot_org(GITHUB,"example-org",2026,10)
    store_external(store,provider="copilot",profile="assistant",
                   source="github_org_ai_credit_usage",windows=[],billing=billing,now=NOW)
    original=subprocess.Popen
    def fake(*args,**kwargs):
        return original([sys.executable,"-c","import sys;sys.exit(1)"],**kwargs)
    monkeypatch.setattr("qman.github_billing.subprocess.Popen",fake)
    before=path.read_bytes()
    result=collect_copilot_org(store,org="example-org",profile="assistant",
                               year=2026,month=10,now=NOW+3)
    assert result["outcome"]=="unavailable"
    assert path.read_bytes()==before


def test_capture_cli_stdin_sanitized_and_readonly_audit(db, monkeypatch,capsys):
    store,path=db
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:NOW)
    raw=json.dumps(CLAUDE).encode()
    class RawStdin:
        buffer=io.BytesIO(raw)
    monkeypatch.setattr(cli.sys,"stdin",RawStdin())
    assert main(["--db",str(path),"capture","--provider","claude",
                 "--profile","writer"])==0
    response=json.loads(capsys.readouterr().out)
    assert response["outcome"]=="ok"
    assert "rate_limits" not in response
    before=path.read_bytes()
    assert main(["--db",str(path),"audit","--provider","claude"])==0
    text=capsys.readouterr().out
    assert "client_reported_unverified" in text
    assert path.read_bytes()==before


def test_stale_and_checksum_tamper_fail_closed(db):
    store,_=db
    windows=parse_statusline("claude",json.dumps(CLAUDE))
    store_external(store,provider="claude",profile="writer",source="claude_statusline",
                   windows=windows,billing=None,now=NOW)
    assert load_external(store,"claude","writer",NOW+301)[1] is False
    store.db.execute("UPDATE external_usage SET payload='{}' WHERE provider='claude'")
    with pytest.raises(ValueError):
        load_external(store,"claude","writer",NOW+3)

def test_personal_copilot_billing_report_is_not_provider_quota(db):
    from qman.external_usage import parse_copilot_user
    store,_=db
    # Authenticated `/user` logins from GitHub-compatible hosts can contain
    # underscores; the billing path must accept this safe segment.
    personal={**GITHUB,"user":"personal_user"}
    personal.pop("organization")
    personal["usageItems"][0] = {
        **personal["usageItems"][0], "product": "Copilot AI Credits",
        "sku": "AI Credit", "unitType": "ai-credits"}
    bill=parse_copilot_user(personal,"personal_user",2026,10)
    assert bill["scope"]=="personal_user"
    assert bill["user_attribution"]=="personal_billing_principal_only"
    assert bill["credit_balance"] is None
    assert store_external(store,provider="copilot",profile="assistant",
        source="github_user_ai_credit_usage", windows=[],billing=bill,now=NOW)=="applied"
    row=consult_resources(store,provider="copilot",profile="assistant",now=NOW+1)["resources"][0]
    assert row["quota_state"]=="user_billing_reported"
    assert row["cost"]["provider_report"]["scope"]=="personal_user"
    assert row["cost"]["provider_report"]["remaining_credits"] is None
    assert not row["quota_read_current"]


def test_personal_billing_read_uses_users_endpoint_and_redacts(db,monkeypatch):
    from qman.github_billing import collect_copilot_user
    store,path=db
    # Authenticated `/user` logins from GitHub-compatible hosts can contain
    # underscores; the billing path must accept this safe segment.
    personal={**GITHUB,"user":"personal_user"}
    personal.pop("organization")
    personal["usageItems"][0] = {
        **personal["usageItems"][0], "product": "Copilot AI Credits",
        "sku": "AI Credit", "unitType": "ai-credits"}
    original=subprocess.Popen
    calls=[]
    def fake(args,**kwargs):
        calls.append(args)
        return original([sys.executable,"-c","import json;print("+repr(json.dumps(personal))+")"],
                        **kwargs)
    monkeypatch.setattr("qman.github_billing.subprocess.Popen",fake)
    result=collect_copilot_user(store,username="personal_user",profile="assistant",
                                year=2026,month=10,now=NOW)
    assert result["outcome"]=="ok"
    assert result["scope"]=="personal_user"
    assert calls[0][-1].startswith("/users/personal_user/settings/billing/ai_credit/usage?")
    assert b"personal_user" in path.read_bytes()


def test_personal_billing_mismatched_user_is_rejected(db,monkeypatch):
    from qman.github_billing import collect_copilot_user
    store,path=db
    original=subprocess.Popen
    def fake(args,**kwargs):
        return original([sys.executable,"-c","import json;print("+repr(json.dumps(GITHUB))+")"],
                        **kwargs)
    monkeypatch.setattr("qman.github_billing.subprocess.Popen",fake)
    result=collect_copilot_user(store,username="personal-user",profile="assistant",
                                year=2026,month=10,now=NOW)
    assert result["outcome"]=="unavailable"
    assert result["reason"]=="github_billing_schema_unverified"
    assert not list(store.db.execute("SELECT * FROM external_usage"))


def test_capture_statusline_emits_redacted_usable_text(db,monkeypatch,capsys):
    store,path=db
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:NOW)
    class Raw:
        buffer=io.BytesIO(json.dumps(CLAUDE).encode())
    monkeypatch.setattr(cli.sys,"stdin",Raw())
    assert main(["--db",str(path),"capture","--provider","claude",
                 "--profile","writer","--statusline"])==0
    shown=capsys.readouterr().out
    assert "five_hour:64% left" in shown and "seven_day:25% left" in shown
    assert "sensitive-session-id" not in shown


def test_statusline_before_quota_available_is_safe(db,monkeypatch,capsys):
    store,path=db
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:NOW)
    class Raw:
        buffer=io.BytesIO(json.dumps({
            "session_id":"sensitive-session",
            "transcript_path":"/sensitive/transcript",
            "model":{"display_name":"Claude"},
        }).encode())
    monkeypatch.setattr(cli.sys,"stdin",Raw())
    before=path.read_bytes()
    assert main(["--db",str(path),"capture","--provider","claude",
                 "--profile","writer","--statusline"])==3
    assert capsys.readouterr().out.strip()=="Qman: quota unavailable"
    assert before==path.read_bytes()


def test_quiet_statusline_error_has_no_stdout(db,monkeypatch,capsys):
    store,path=db
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:NOW)
    class Raw:
        buffer=io.BytesIO(b"this is not JSON")
    monkeypatch.setattr(cli.sys,"stdin",Raw())
    assert main(["--db",str(path),"capture","--provider","agy",
                 "--profile","agy","--quiet"])==3
    assert capsys.readouterr().out==""
