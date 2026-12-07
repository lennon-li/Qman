"""Ambiguous native/client JSON never becomes quota evidence."""
from hashlib import sha256
import pytest
from qman.external_usage import decode_json, parse_statusline, parse_copilot_sdk_quota, store_external, load_external_reports
from qman.store import Store


@pytest.mark.parametrize("provider", ["claude", "agy"])
def test_statusline_duplicate_member_rejected(provider):
    raw=b'{"rate_limits":{"five_hour":{"used_percentage":100,"used_percentage":0}}}'
    with pytest.raises(ValueError): parse_statusline(provider,raw)


def test_sdk_duplicate_entitlement_rejected():
    raw=b'{"quotaSnapshots":{"premium_interactions":{"entitlementRequests":100,"entitlementRequests":1000,"usedRequests":100,"remainingPercentage":90}}}'
    with pytest.raises(ValueError): parse_copilot_sdk_quota(raw)


def test_duplicate_unknown_members_rejected():
    with pytest.raises(ValueError): decode_json('{"ignored":{"x":1,"x":1}}')


def test_checksum_consistent_persisted_duplicate_rejected(tmp_path):
    store=Store(tmp_path/"fixture.db")
    store.migrate()
    try:
        store_external(store,provider="claude",profile="writer",source="claude_statusline",windows=[{"bucket_id":"five_hour","remaining_percent":10.0,"used_percent":90.0,"resets_at":None,"remaining_units":None,"limit_units":None}],billing=None,now=1000,stale_after=300)
        raw=store.db.execute("SELECT payload FROM external_usage").fetchone()[0]
        raw=raw.replace('"observed_at":1000.0','"observed_at":900.0,"observed_at":1000.0')
        assert raw.count('"observed_at"') == 2
        store.db.execute("UPDATE external_usage SET payload=?,checksum=?",(raw,sha256(raw.encode()).hexdigest()))
        store.db.commit()
        with pytest.raises(ValueError): load_external_reports(store,"claude","writer",1001)
    finally: store.close()
