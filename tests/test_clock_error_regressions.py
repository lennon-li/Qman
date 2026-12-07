"""Fail-closed synthetic status and clock regressions; no provider calls."""

from qman.adapters import MockAdapter
from qman.models import Error, Observation, Quality, Quota, Request, quota_state
from qman.selection import select


def test_mock_error_requires_integer_http_status():
    adapter = MockAdapter()
    for invalid in (401.0, "401", True, None, [], {}):
        assert adapter.error_classify(invalid) == Error.UNKNOWN
    assert adapter.error_classify(401) == Error.AUTH
    assert adapter.error_classify(403) == Error.PERMISSION
    assert adapter.error_classify(429) == Error.RATE_LIMIT
    assert adapter.error_classify(503) == Error.OUTAGE


def test_quota_invalid_clocks_fail_closed():
    observation = Observation("pool", 5, 10, None, "synthetic", Quality.AUTHORITATIVE, 100, 300)
    for clock in (float("nan"), float("inf"), -1, "100", True, 10 ** 400):
        assert quota_state(observation, clock) == Quota.UNKNOWN
    exhausted = Observation("pool", 0, 10, 120, "synthetic", Quality.AUTHORITATIVE, 100, 300)
    assert quota_state(exhausted, 200) == Quota.EXHAUSTED


def test_selection_invalid_clocks_deny_without_exceptions():
    request = Request("mock", "model", "host", "client", "session", (("mock", "model"),))
    for clock in (float("nan"), float("inf"), -1, "100", True, 10 ** 400):
        assert select(request, [], [], [], {}, {}, now=clock).reason == "invalid_clock"



def test_future_exhaustion_cannot_reject_account_before_observation_time():
    future = Observation("pool", 0, 10, None, "synthetic",
                         Quality.AUTHORITATIVE, 200, 300)
    assert quota_state(future, 100) == Quota.UNKNOWN
    assert quota_state(future, 200) == Quota.EXHAUSTED
    assert quota_state(future, 999) == Quota.EXHAUSTED


def test_unknown_quality_exhaustion_is_not_authoritative():
    future = Observation("pool", 0, 10, None, "synthetic",
                         Quality.UNKNOWN, 100, 300)
    assert quota_state(future, 200) == Quota.UNKNOWN
