"""Copilot SDK account.getQuota(): allowlisted, local, not credential-bound."""
import io
import json

import pytest

from qman.store import Store
from qman.external_usage import (
    parse_copilot_sdk_quota, store_external, load_external_reports, parse_copilot_org,
)
from qman.consult_view import consult_resources
from qman.cli import main

T=1792779000.0
SDK = {
    "quotaSnapshots": {
        "premium_interactions": {
            "entitlementRequests": 300,
            "usedRequests": 150,
            "remainingPercentage": 50,
            "resetDate": "2026-11-01T00:00:00Z",
        },
        "chat": {"entitlementRequests": -1, "usedRequests": 42,
                 "remainingPercentage": 100, "resetDate": None},
    },
    "identity": {"email": "DO_NOT_PERSIST@example.test"},
    "session": {"transcript": "DO_NOT_PERSIST"}
}

@pytest.fixture
def db(tmp_path):
    path=tmp_path/"q.sqlite"
    store=Store(path);store.migrate()
    yield store,path
    store.close()


def test_sdk_quota_ingest_is_bounded_and_not_authenticated(db):
    store,path=db
    windows=parse_copilot_sdk_quota(json.dumps(SDK))
    assert len(windows)==2
    assert windows[1]["bucket_id"]=="premium_interactions"
    assert windows[1]["remaining_percent"]==50
    assert windows[0]["remaining_percent"] is None
    assert store_external(store,provider="copilot",profile="assistant",
                         source="copilot_sdk_account_quota",billing=None,
                         windows=windows,now=T)=="applied"
    view=consult_resources(store,provider="copilot",profile="assistant",now=T+1)["resources"][0]
    assert view["quota_state"]=="client_reported_unverified"
    assert view["quota_read_current"] is False
    assert view["identity_bound"] is False
    assert view["windows"][1]["remaining_percent_at_observation"]==50
    assert view["windows"][1]["remaining_percent_current"] is None
    assert not view["cost"]["provider_reports"]
    for marker in (b"DO_NOT_PERSIST",b"@example.test"):
        assert marker not in path.read_bytes()


def test_copilot_sdk_cli_from_stdin(db,monkeypatch,capsys):
    store,path=db
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:T)
    class In:
        buffer=io.BytesIO(json.dumps(SDK).encode())
    monkeypatch.setattr(cli.sys,"stdin",In())
    assert main(["--db",str(path),"copilot-quota","--profile","assistant"])==0
    assert json.loads(capsys.readouterr().out)["account_identity_verified"] is False
    result=consult_resources(store,provider="copilot",now=T+2)["resources"][0]
    assert len(result["windows"])==2


def test_billing_and_sdk_quota_coexist(db):
    store,path=db
    quota=parse_copilot_sdk_quota(json.dumps(SDK))
    store_external(store,provider="copilot",profile="assistant",
                   source="copilot_sdk_account_quota",windows=quota,billing=None,now=T)
    bill=parse_copilot_org({"organization":"org-z","timePeriod":{"year":2026,"month":10},
         "usageItems":[{"product":"Copilot","sku":"Copilot AI Credits","unitType":"credits",
                        "netQuantity":10,"netAmount":1,"grossAmount":1}]},
         "org-z",2026,10)
    store_external(store,provider="copilot",profile="assistant",
                   source="github_org_ai_credit_usage",billing=bill,windows=[],now=T+1)
    assert len(load_external_reports(store,"copilot","assistant",T+2))==2
    view=consult_resources(store,provider="copilot",now=T+2)["resources"][0]
    assert len(view["windows"])==2
    assert len(view["cost"]["provider_reports"])==1
    assert view["cost"]["provider_reports"][0]["principal"]=="org-z"


@pytest.mark.parametrize("row", [
    {"entitlementRequests":300,"usedRequests":100,"remainingPercentage":20},
    {"entitlementRequests":0,"usedRequests":0,"remainingPercentage":100},
    {"entitlementRequests":300,"usedRequests":400,"remainingPercentage":0},
    {"entitlementRequests":True,"usedRequests":0,"remainingPercentage":100},
    {"entitlementRequests":300,"usedRequests":-1,"remainingPercentage":100},
    {"entitlementRequests":300,"usedRequests":200,"remainingPercentage":float("nan")},
])
def test_reject_bad_sdk_quota(row):
    with pytest.raises(ValueError):
        parse_copilot_sdk_quota(json.dumps({"quotaSnapshots":{"premium_interactions":row}}))
