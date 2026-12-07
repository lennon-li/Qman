"""Offline synthetic Codex app-server quota and error normalization tests."""

import pytest

from qman.codex import classify_codex_error, classify_codex_http, normalize_codex_rate_limits
from qman.models import Error, Quota


def snapshot(raw, observed_at=1_730_947_000, stale_after=300):
    return normalize_codex_rate_limits(
        raw, observed_at=observed_at, stale_after=stale_after,
    )


def test_documented_single_bucket_response():
    doc = {"id": 6, "result": {"rateLimits": {
        "limitId": "codex", "limitName": None,
        "primary": {"usedPercent": 25, "windowDurationMins": 15, "resetsAt": 1730947200},
        "secondary": None,
    }}}
    s = snapshot(doc)
    assert len(s.windows) == 1
    w = s.windows[0]
    assert (w.bucket_id, w.window) == ("codex", "primary")
    assert w.percent_used == 25
    assert w.percent_remaining == 75
    assert w.window_duration_mins == 15
    assert w.duration_seconds == 900
    assert w.resets_at == 1730947200
    assert w.quota_state(1730947010) == Quota.AVAILABLE


def test_multiple_buckets_and_windows_no_deduplication_by_duration():
    doc = {"rateLimits": {"limitId": "obsolete", "primary": {"usedPercent": 0}},
           "rateLimitsByLimitId": {
               "codex": {"limitId": "codex",
                         "primary": {"usedPercent": 20, "windowDurationMins": 300, "resetsAt": 1730947200},
                         "secondary": {"usedPercent": 97, "windowDurationMins": 10080, "resetsAt": 1731000000}},
               "other": {"limitId": "other",
                         "primary": {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": 1730947200}},
           }}
    s = snapshot(doc)
    assert [(w.bucket_id, w.window) for w in s.windows] == [
        ("codex", "primary"), ("codex", "secondary"), ("other", "primary")]
    assert s.windows[0].quota_state(1730947010) == Quota.AVAILABLE
    assert s.windows[1].quota_state(1730947010) == Quota.LOW
    assert s.windows[2].quota_state(1730947010) == Quota.EXHAUSTED
    assert all(w.bucket_id != "obsolete" for w in s.windows)


def test_notification_params_supported():
    response = {"method": "account/rateLimits/updated", "params": {
        "rateLimits": {"limitId": "codex",
                       "primary": {"usedPercent": 31, "windowDurationMins": 15, "resetsAt": 1730948100}}}}
    assert snapshot(response).windows[0].percent_used == 31


@pytest.mark.parametrize("bad", [None, True, "25", -0.1, 101, float("nan"), float("inf"), 10**400])
def test_invalid_percentage_unknown_not_clamped(bad):
    w = snapshot({"rateLimits": {
        "limitId": "codex", "primary": {"usedPercent": bad, "resetsAt": 1730947200}}}).windows[0]
    assert w.percent_used is None and w.percent_remaining is None
    assert w.quota_state(1730947010) == Quota.UNKNOWN


@pytest.mark.parametrize("bad", [None, "1730947200", True, 1730947200000, -1, float("nan"), 10**400])
def test_invalid_reset_unknown_without_loss_of_percent(bad):
    w = snapshot({"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 10, "resetsAt": bad}}}).windows[0]
    assert w.resets_at is None and w.percent_used == 10


def test_reset_passage_stale_and_exhaustion_latch():
    data = {"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 25, "resetsAt": 1730947200}}}
    w = snapshot(data).windows[0]
    assert w.quota_state(1730947200) == Quota.UNKNOWN
    assert w.quota_state(1730947300) == Quota.UNKNOWN
    assert w.quota_state(1730947000) == Quota.AVAILABLE
    assert w.quota_state(1730946999) == Quota.UNKNOWN
    assert w.quota_state(float("inf")) == Quota.UNKNOWN
    exhausted = snapshot({"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 100, "resetsAt": 1730947200}}}).windows[0]
    assert exhausted.quota_state(1730950000) == Quota.EXHAUSTED
    assert snapshot({"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 5, "resetsAt": 1730960000}}}, observed_at=1730950000).windows[0].quota_state(
            1730950001) == Quota.AVAILABLE


def test_schema_unknowns_do_not_fabricate_windows_or_amounts():
    assert snapshot({}).windows == ()
    assert snapshot({"rateLimitsByLimitId": {}}).windows == ()
    assert snapshot({"rateLimitsByLimitId": "invalid"}).windows == ()
    assert snapshot({"rateLimits": {"primary": None, "secondary": None}}).windows == ()
    assert snapshot({"rateLimitsByLimitId": {"codex": {
        "limitId": "other", "primary": {"usedPercent": 1}}}}).windows == ()
    assert not snapshot({"result": {"rateLimits": None}}).has_known_percent


def test_malformed_fields_preserve_separate_known_values():
    w = snapshot({"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 55, "windowDurationMins": "five hours",
        "resetsAt": None, "remaining": 1000000}}}).windows[0]
    assert w.percent_remaining == 45
    assert w.resets_at is None
    assert w.window_duration_mins is None
    assert w.duration_seconds is None
    assert not hasattr(w, "remaining_tokens")


@pytest.mark.parametrize("ts,ttl", [
    (-1, 30), (float("nan"), 30), (10**400, 30),
    (1730947000, 0), (1730947000, float("inf")),
    (1730947000, 604801),
])
def test_invalid_provenance_fails_closed(ts, ttl):
    with pytest.raises(ValueError):
        normalize_codex_rate_limits({}, observed_at=ts, stale_after=ttl)


def test_http_taxonomy_never_infers_exhaustion():
    assert classify_codex_http(401) == Error.AUTH
    assert classify_codex_http(403) == Error.PERMISSION
    assert classify_codex_http(429) == Error.RATE_LIMIT
    assert classify_codex_http(503) == Error.OUTAGE
    assert classify_codex_http(418) == Error.UNKNOWN
    assert classify_codex_http(None, transport=True) == Error.TRANSPORT
    for invalid in ("401", 401.0, True, None, float("nan")):
        assert classify_codex_http(invalid) == Error.UNKNOWN



def test_future_exhaustion_is_unknown_but_past_exhaustion_stays_latched():
    response = {"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 100, "resetsAt": 1730960000}}}
    w = snapshot(response, observed_at=1730947100).windows[0]
    assert w.quota_state(1730947099) == Quota.UNKNOWN
    assert w.quota_state(1730947100) == Quota.EXHAUSTED
    assert w.quota_state(1732000000) == Quota.EXHAUSTED


def test_staleness_boundary_independent_of_reset_time():
    response = {"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 40, "resetsAt": None}}}
    w = snapshot(response, observed_at=100, stale_after=20).windows[0]
    assert w.quota_state(100) == Quota.AVAILABLE
    assert w.quota_state(119.999) == Quota.AVAILABLE
    assert w.quota_state(120) == Quota.UNKNOWN
    assert w.quota_state(121) == Quota.UNKNOWN


def test_duration_keeps_documented_minutes_without_guessing_reset():
    response = {"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 70, "windowDurationMins": 300, "resetsAt": None}}}
    w = snapshot(response).windows[0]
    assert w.window_duration_mins == 300
    assert w.duration_seconds == 18000
    assert w.resets_at is None


@pytest.mark.parametrize("kind,expected", [
    ("usageLimitExceeded", Error.USAGE_EXHAUSTED),
    ("contextWindowExceeded", Error.CONTEXT_OVERFLOW),
    ("rateLimitExceeded", Error.RATE_LIMIT),
    ("unauthorized", Error.AUTH),
    ("serverOverloaded", Error.OUTAGE),
    ("internalServerError", Error.OUTAGE),
    ("badRequest", Error.UNKNOWN),
    ("sessionBudgetExceeded", Error.UNKNOWN),
    ("unexpectedVariant", Error.UNKNOWN),
])
def test_documented_codex_error_variants(kind, expected):
    assert classify_codex_error({"error": {"codexErrorInfo": kind}}) == expected
    assert classify_codex_error({"turn": {"error": {"codexErrorInfo": kind}}}) == expected


@pytest.mark.parametrize("status,expected", [
    (401, Error.AUTH), (403, Error.PERMISSION), (429, Error.RATE_LIMIT),
    (500, Error.OUTAGE), (503, Error.OUTAGE),
    (400, Error.UNKNOWN), (None, Error.TRANSPORT),
])
def test_tagged_http_connection_error(status, expected):
    detail = {"httpStatusCode": status}
    assert classify_codex_error({"error": {
        "codexErrorInfo": {"httpConnectionFailed": detail}}}) == expected


def test_stream_and_retry_variants_and_errors_do_not_use_messages():
    assert classify_codex_error({"error": {"message": "usageLimitExceeded"}}) == Error.UNKNOWN
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "responseStreamDisconnected": {"httpStatusCode": None}}}}) == Error.TRANSPORT
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "responseTooManyFailedAttempts": {"httpStatusCode": None}}}}) == Error.UNKNOWN
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "responseTooManyFailedAttempts": {"httpStatusCode": 429}}}}) == Error.RATE_LIMIT
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "httpConnectionFailed": {"httpStatusCode": "401"}}}}) == Error.UNKNOWN
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "httpConnectionFailed": {"httpStatusCode": 429},
        "responseStreamDisconnected": {"httpStatusCode": None}}}}) == Error.UNKNOWN
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "unrecognized": {"httpStatusCode": 401}}}}) == Error.UNKNOWN
    assert classify_codex_error(None) == Error.UNKNOWN


def test_no_error_code_is_translated_to_account_exhaustion():
    assert classify_codex_error({"error": {"codexErrorInfo": "usageLimitExceeded"}}) != Error.AUTH
    assert classify_codex_error({"error": {"codexErrorInfo": {
        "httpConnectionFailed": {"httpStatusCode": 429}}}}) != Error.USAGE_EXHAUSTED



def test_pinned_rate_limit_integer_fields_fail_closed():
    for invalid in (1.5, "25", True, -1, 101, float("nan"), 10**400):
        w = snapshot({"rateLimits": {"limitId": "codex",
                      "primary": {"usedPercent": invalid}}}).windows[0]
        assert w.percent_used is None
        assert w.quota_state(1730947100) == Quota.UNKNOWN
    w = snapshot({"rateLimits": {"limitId": "codex",
                 "primary": {"usedPercent": 40, "windowDurationMins": 15.5,
                             "resetsAt": 1730947200.0}}}).windows[0]
    assert w.percent_used == 40
    assert w.window_duration_mins is None
    assert w.duration_seconds is None
    assert w.resets_at is None


def test_pinned_full_usage_read_preserves_permission_and_account_identity():
    body = {"result": {
        "ordinaryUsageAllowed": False,
        "accountId": "opaque-test-account",
        "rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1730960000}}}}
    s = snapshot(body)
    assert s.ordinary_usage_allowed is False
    assert s.account_id == "opaque-test-account"
    assert not s.sparse_update
    # Usage remaining is not permission to resume ordinary included usage.
    assert s.windows[0].quota_state(1730947010) == Quota.AVAILABLE
    assert s.ordinary_usage_allowed is False


def test_missing_or_invalid_usage_permission_does_not_become_true():
    for value in (None, "true", 1, 0, {}, []):
        s = snapshot({"result": {"ordinaryUsageAllowed": value,
                     "rateLimits": {"primary": {"usedPercent": 0}}}})
        assert s.ordinary_usage_allowed is None
    assert snapshot({}).ordinary_usage_allowed is None


def test_pinned_sparse_notification_does_not_infer_account_or_permission():
    s = snapshot({"method": "account/rateLimits/updated",
                  "params": {"rateLimits": {
                      "limitId": "codex", "primary": {"usedPercent": 2}},
                      "ordinaryUsageAllowed": True,
                      "accountId": "should-not-be-trusted"}})
    assert s.sparse_update
    assert s.account_id is None
    assert s.ordinary_usage_allowed is None
    assert s.windows[0].percent_used == 2


def test_other_notification_cannot_be_mistaken_for_usage_snapshot():
    s = snapshot({"method": "account/updated", "params": {
        "rateLimits": {"primary": {"usedPercent": 1}},
        "ordinaryUsageAllowed": True}})
    assert s.windows == ()
    assert s.ordinary_usage_allowed is None


@pytest.mark.parametrize("variant,expected", [
    ("usageLimitExceeded", Error.USAGE_EXHAUSTED),
    ("contextWindowExceeded", Error.CONTEXT_OVERFLOW),
    ("rateLimitExceeded", Error.RATE_LIMIT),
    ("unauthorized", Error.AUTH),
    ("other", Error.UNKNOWN),
])
def test_pinned_error_notification_envelopes(variant, expected):
    event = {"method": "error", "params": {
        "threadId": "synthetic-thread", "turnId": "synthetic-turn",
        "willRetry": False,
        "error": {"message": "synthetic", "codexErrorInfo": variant}}}
    assert classify_codex_error(event) == expected
    event["method"] = "unrelated"
    assert classify_codex_error(event) == Error.UNKNOWN


def test_full_envelope_structured_status_and_retry_flag():
    event = {"method": "error", "params": {
        "threadId": "synthetic-thread", "turnId": "synthetic-turn",
        "willRetry": True,
        "error": {"message": "synthetic", "codexErrorInfo": {
            "httpConnectionFailed": {"httpStatusCode": 403}}}}}
    assert classify_codex_error(event) == Error.PERMISSION
    # This classifies an error event, not a confirmed permanent auth state.
    assert event["params"]["willRetry"] is True



def test_raw_unwrapped_bodies_keep_unknown_completeness_without_provenance():
    payload = {"rateLimits": {"limitId": "codex", "primary": {
        "usedPercent": 5, "resetsAt": 1730960000}},
        "ordinaryUsageAllowed": True, "accountId": "synthetic-account"}
    s = snapshot(payload)
    assert s.sparse_update is None
    assert s.windows[0].percent_used == 5
    assert s.account_id is None
    assert s.ordinary_usage_allowed is None
    full = normalize_codex_rate_limits(payload, observed_at=1730947000,
                                        stale_after=300, input_kind="read")
    assert full.sparse_update is False
    assert full.ordinary_usage_allowed is True
    assert full.account_id == "synthetic-account"
    update = normalize_codex_rate_limits(payload, observed_at=1730947000,
                                          stale_after=300, input_kind="update")
    assert update.sparse_update is True
    assert update.ordinary_usage_allowed is None
    assert update.account_id is None


def test_unwrapped_notification_body_requires_explicit_update_kind():
    params = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 97}}}
    enveloped = snapshot({"method": "account/rateLimits/updated", "params": params})
    raw_unknown = snapshot(params)
    raw_update = normalize_codex_rate_limits(params, observed_at=1730947000,
                                               stale_after=300, input_kind="update")
    assert enveloped.sparse_update is True
    assert raw_update.sparse_update is True
    assert raw_unknown.sparse_update is None
    assert all(s.windows[0].percent_used == 97 for s in (
        enveloped, raw_unknown, raw_update))


def test_conflicting_result_and_error_never_prove_capacity_or_permission():
    valid_body = {"rateLimits": {"limitId": "codex",
                 "primary": {"usedPercent": 5}},
                 "ordinaryUsageAllowed": True, "accountId": "synthetic-account"}
    for event in (
        {"result": valid_body, "error": {"code": 400}},
        {"id": 1, "result": valid_body, "error": None},
        {"result": valid_body, "method": "account/rateLimits/updated", "params": valid_body},
        {"result": valid_body, "params": valid_body},
        {"error": {"code": 401}, "rateLimits": valid_body["rateLimits"]},
        {"params": valid_body},
        {"method": "unrelated", "params": valid_body},
    ):
        s = snapshot(event)
        assert s.windows == ()
        assert s.ordinary_usage_allowed is None
        assert s.account_id is None
        assert s.sparse_update is None
    valid = snapshot({"id": 7, "result": valid_body})
    assert valid.sparse_update is False
    assert valid.windows[0].percent_used == 5
    assert valid.ordinary_usage_allowed is True


def test_conflicting_explicit_input_kinds_fail_closed():
    body = {"rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1}}}
    response = {"id": 1, "result": body}
    event = {"method": "account/rateLimits/updated", "params": body}
    for obj,kind in ((response, "update"), (event, "read")):
        s = normalize_codex_rate_limits(obj, observed_at=1730947000,
                                         stale_after=300, input_kind=kind)
        assert s.windows == ()
        assert s.sparse_update is None
    for invalid in (None, True, "", "bogus", []):
        with pytest.raises(ValueError):
            normalize_codex_rate_limits({}, observed_at=1730947000,
                                         stale_after=300, input_kind=invalid)



@pytest.mark.parametrize("protocol", [
    None, True, False, 2, 2.0, {}, [], "1.0", "9.9", "",
])
def test_invalid_supplied_jsonrpc_version_never_yields_positive_evidence(protocol):
    payload = {"jsonrpc": protocol, "id": 1, "result": {
        "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 1}},
        "ordinaryUsageAllowed": True, "accountId": "fake-account"}}
    s = snapshot(payload)
    assert s.windows == ()
    assert s.ordinary_usage_allowed is None
    assert s.account_id is None
    assert s.sparse_update is None


def test_valid_explicit_jsonrpc_2_0_response_and_notification():
    full = snapshot({"jsonrpc": "2.0", "id": 1, "result": {
        "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 2}},
        "ordinaryUsageAllowed": True}})
    assert full.sparse_update is False
    assert full.windows[0].percent_used == 2
    assert full.ordinary_usage_allowed is True
    update = snapshot({"jsonrpc": "2.0", "method": "account/rateLimits/updated",
                       "params": {"rateLimits": {"limitId": "codex",
                                  "primary": {"usedPercent": 3}}}})
    assert update.sparse_update is True
    assert update.windows[0].percent_used == 3
    assert update.ordinary_usage_allowed is None


@pytest.mark.parametrize("payload", [
    {"id": 1, "result": None},
    {"id": 1, "result": 15},
    {"id": 1, "result": {}},
    {"id": 1, "result": {"rateLimits": None, "ordinaryUsageAllowed": True}},
    {"id": None, "result": {"rateLimits": {"primary": {"usedPercent": 3}}}},
    {"method": "account/rateLimits/updated", "params": None},
    {"method": "account/rateLimits/updated", "params": 5},
    {"method": "account/rateLimits/updated", "params": {}},
    {"method": "account/rateLimits/updated", "params": {"rateLimits": None}},
    {"id": 1, "method": "account/rateLimits/updated",
     "params": {"rateLimits": {"primary": {"usedPercent": 3}}}},
    {"jsonrpc": "2.0", "rateLimits": {"primary": {"usedPercent": 3}}},
])
def test_malformed_envelopes_do_not_claim_completeness(payload):
    s = snapshot(payload)
    assert s.windows == ()
    assert s.ordinary_usage_allowed is None
    assert s.account_id is None
    assert s.sparse_update is None
