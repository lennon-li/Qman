"""Native protocol simulations: no real login, provider requests, or credentials."""
from contextlib import contextmanager
from hashlib import sha256
import io
import json
import os
import time
from types import SimpleNamespace

import pytest

from qman import codex_collector as c


def quota(identity="backend-a", permission=True):
    return {"accountId": identity, "ordinaryUsageAllowed": permission,
            "rateLimits": {}, "rateLimitsByLimitId": {
                "codex": {"primary": {"usedPercent": 25, "windowDurationMins": 300,
                                       "resetsAt": 2_000_000_000},
                          "secondary": {"usedPercent": 85, "windowDurationMins": 10080,
                                         "resetsAt": 2_000_100_000}},
                "other": {"primary": {"usedPercent": 10}}},
            "rateLimitUpsell": {"token": "synthetic-secret"}}


@contextmanager
def rpc(messages):
    read_fd, write_fd = os.pipe()
    data = b"".join((json.dumps(m).encode() + b"\n") if type(m) is dict else m for m in messages)
    # Fixtures remain below pipe capacity except tests that patch limits.
    os.write(write_fd, data)
    os.close(write_fd)
    out = os.fdopen(read_fd, "rb")
    proc = SimpleNamespace(stdout=out, stdin=io.BytesIO())
    client = c._RPC(proc, time.monotonic() + 0.2)
    try:
        yield client, proc
    finally:
        client.selector.close()
        out.close()
        proc.stdin.close()


def install_fake(monkeypatch, *, first=None, last=None, body=None):
    identity = {"account": {"type": "chatgpt", "email": "user@example.test", "planType": "plus"}}
    results = [identity if first is None else first, quota() if body is None else body,
               identity if last is None else last]
    calls = []
    class Fake:
        def call(self, method, params):
            calls.append((method, params))
            return results.pop(0)
    @contextmanager
    def connection(profile, timeout):
        yield Fake()
    monkeypatch.setattr(c, "_connection", connection)
    return calls


def test_only_bounded_read_methods_and_allowlisted_fields_leave_collector(monkeypatch):
    calls = install_fake(monkeypatch)
    result = c.collect_profile("research", allow_managed_refresh=True)
    assert calls == [("account/read", {"refreshToken": False}),
                     ("account/rateLimits/read", {"excludeResetCreditDetails": True,
                                                 "supportsLunaReserve": False}),
                     ("account/read", {"refreshToken": False})]
    assert result.user_digest == sha256(b"user@example.test").hexdigest()
    assert len(result.snapshot.windows) == 3
    assert result.snapshot.windows[1].window_duration_mins == 10080
    assert result.snapshot.windows[2].resets_at is None
    assert "synthetic-secret" not in repr(result)
    assert "user@example.test" not in repr(result)


@pytest.mark.parametrize("permission", [None, False, True])
def test_permission_is_not_invented(monkeypatch, permission):
    install_fake(monkeypatch, body=quota(permission=permission))
    assert c.collect_profile("work", allow_managed_refresh=True).snapshot.ordinary_usage_allowed is permission


def test_consent_and_bounds_gate_precedes_client(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("client started before consent/bounds checks")
    monkeypatch.setattr(c, "_connection", forbidden)
    with pytest.raises(c.CollectionError, match="consent"):
        c.collect_profile("research")
    for timeout in (0, 31, float("nan"), float("inf"), True):
        with pytest.raises(c.CollectionError, match="invalid_bounds"):
            c.collect_profile("research", allow_managed_refresh=True, timeout=timeout)
    for ttl in (0, 604801, float("nan"), True):
        with pytest.raises(c.CollectionError, match="invalid_bounds"):
            c.collect_profile("research", allow_managed_refresh=True, stale_after=ttl)


@pytest.mark.parametrize("first,last,reason", [
    ({"account": None}, None, "authentication_required"),
    ({"account": {"type": "apiKey"}}, None, "unsupported_auth"),
    ({"account": {"type": "chatgpt", "email": None}}, None, "identity_unavailable"),
    (None, {"account": {"type": "chatgpt", "email": "other@example.test"}}, "identity_changed"),
])
def test_authentication_and_identity_fail_closed(monkeypatch, first, last, reason):
    install_fake(monkeypatch, first=first, last=last)
    with pytest.raises(c.CollectionError, match=reason):
        c.collect_profile("personal", allow_managed_refresh=True)


@pytest.mark.parametrize("change,reason", [
    ({"accountId": None}, "identity_unavailable"),
    ({"accountId": "bad id"}, "identity_unavailable"),
    ({"ordinaryUsageAllowed": "true"}, "malformed_response"),
    ({"rateLimits": None}, "malformed_response"),
    ({"rateLimitsByLimitId": []}, "malformed_response"),
    ({"rateLimitsByLimitId": {"a": {"limitId": "b"}}}, "malformed_response"),
    ({"rateLimitsByLimitId": {"a": {"primary": {"usedPercent": True}}}}, "malformed_response"),
    ({"rateLimitsByLimitId": {"a": {"primary": {"usedPercent": 30, "resetsAt": 2e9}}}}, "malformed_response"),
    ({"rateLimitsByLimitId": {}}, "quota_unavailable"),
])
def test_invalid_or_unavailable_quota_is_never_ingested(monkeypatch, change, reason):
    body = quota(); body.update(change)
    install_fake(monkeypatch, body=body)
    with pytest.raises(c.CollectionError, match=reason):
        c.collect_profile("research", allow_managed_refresh=True)


@pytest.mark.parametrize("info,category", [
    ("unauthorized", "auth"),
    ({"httpConnectionFailed": {"httpStatusCode": 401}}, "auth"),
    ({"httpConnectionFailed": {"httpStatusCode": 403}}, "permission"),
    ({"httpConnectionFailed": {"httpStatusCode": 429}}, "rate_limit"),
    ({"httpConnectionFailed": {}}, "transport"),
    (None, "unknown"),
])
def test_rpc_errors_never_expose_provider_messages(info, category):
    message = {"id": 1, "error": {"code": -32603, "message": "Bearer synthetic-secret 403",
                                  "data": {"codexErrorInfo": info}}}
    with rpc([message]) as (client, _):
        with pytest.raises(c.CollectionError) as error:
            client.call("account/rateLimits/read", {})
    assert error.value.category == category
    assert str(error.value) == "provider_error"
    assert "synthetic-secret" not in repr(error.value)


@pytest.mark.parametrize("message,reason", [
    ({"id": 2, "result": {}}, "malformed_response"),
    ({"id": True, "result": {}}, "malformed_response"),
    ({"id": 1, "result": {}, "error": {}}, "malformed_response"),
    ({"id": 1, "result": []}, "malformed_response"),
    ({"id": 1, "result": {}, "jsonrpc": "1.0"}, "malformed_response"),
    (b'{"id":1,"id":1,"result":{}}\n', "malformed_response"),
    (b'{"id":1,"result":{"x":NaN}}\n', "malformed_response"),
    ({"id": 10, "method": "account/chatgptAuthTokens/refresh"}, "unexpected_server_request"),
    ({"method": "account/updated", "params": {}}, "identity_changed"),
])
def test_malformed_envelopes_and_server_requests_are_rejected(message, reason):
    with rpc([message]) as (client, _):
        with pytest.raises(c.CollectionError, match=reason):
            client.call("account/read", {})


def test_notifications_do_not_supply_quota_or_trigger_requests():
    with rpc([{"method": "account/rateLimits/updated", "params": {"rateLimits": {}}},
              {"id": 1, "result": {"ok": True}}]) as (client, proc):
        assert client.call("account/read", {}) == {"ok": True}
        assert len(proc.stdin.getvalue().splitlines()) == 1
        with pytest.raises(c.CollectionError, match="method_not_allowed"):
            client.call("thread/start", {})


def test_eof_timeout_and_volume_are_bounded(monkeypatch):
    with rpc([]) as (client, _):
        with pytest.raises(c.CollectionError, match="transport_closed"):
            client.call("account/read", {})
    with rpc([]) as (client, _):
        client.deadline = time.monotonic() - 1
        with pytest.raises(c.CollectionError, match="timeout"):
            client.call("account/read", {})
    monkeypatch.setattr(c, "MAX_LINE", 10)
    with rpc([{"id": 1, "result": {}}]) as (client, _):
        with pytest.raises(c.CollectionError, match="response_too_large"):
            client.call("account/read", {})


def test_binary_mismatch_never_starts_client(tmp_path, monkeypatch):
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path)
    executable = tmp_path / ".codex/packages/standalone/releases/0.163.0-x86_64-unknown-linux-musl/bin/codex"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"not the reviewed binary")
    monkeypatch.setattr(c.subprocess, "Popen", lambda *a, **kw: pytest.fail("unverified binary executed"))
    with pytest.raises(c.CollectionError, match="unsupported_binary"):
        c.collect_profile("research", allow_managed_refresh=True)


def test_real_pipe_session_cleanup_and_secret_environment_isolation(tmp_path, monkeypatch):
    import subprocess
    import sys
    home = tmp_path / ".codex-research"
    home.mkdir()
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(c, "_binary", lambda *args: tmp_path / "reviewed-codex")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-parent-token")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "synthetic-parent-token")
    original = subprocess.Popen
    started = []
    script = '''import json,os,sys,time
for line in sys.stdin:
    req=json.loads(line)
    if req['method']=='initialized': continue
    if req['method']=='initialize': result={'codexHome':os.environ['CODEX_HOME']}
    else: result={'account':None}
    print(json.dumps({'id':req['id'],'result':result}),flush=True)
'''
    def launch(argv, **kwargs):
        assert argv[1:4] == ["app-server", "--listen", "stdio://"]
        assert kwargs["env"]["CODEX_HOME"] == str(home)
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert "CODEX_ACCESS_TOKEN" not in kwargs["env"]
        assert kwargs["stderr"] is subprocess.DEVNULL
        process = original([sys.executable, "-u", "-c", script], **kwargs)
        started.append(process)
        return process
    monkeypatch.setattr(c.subprocess, "Popen", launch)
    with pytest.raises(c.CollectionError, match="authentication_required"):
        c.collect_profile("research", allow_managed_refresh=True)
    assert len(started) == 1
    assert started[0].poll() is not None
    assert started[0].stdin.closed and started[0].stdout.closed


def test_message_and_total_byte_caps(monkeypatch):
    monkeypatch.setattr(c, "MAX_MESSAGES", 1)
    with rpc([{"method": "ignored"}, {"id": 1, "result": {}}]) as (client, _):
        with pytest.raises(c.CollectionError, match="response_too_large"):
            client.call("account/read", {})
    monkeypatch.setattr(c, "MAX_MESSAGES", 128)
    monkeypatch.setattr(c, "MAX_BYTES", 10)
    with rpc([{"id": 1, "result": {}}]) as (client, _):
        with pytest.raises(c.CollectionError, match="response_too_large"):
            client.call("account/read", {})


def test_native_chatgpt_startup_or_renewal_notification_is_not_identity_evidence():
    with rpc([{"method": "account/updated", "params": {"authMode": "chatgpt", "planType": "plus"}},
              {"id": 1, "result": {"ok": True}}]) as (client, _):
        assert client.call("account/read", {}) == {"ok": True}
    for mode in (None, "apikey", "chatgptAuthTokens"):
        with rpc([{"method": "account/updated", "params": {"authMode": mode}}]) as (client, _):
            with pytest.raises(c.CollectionError, match="identity_changed"):
                client.call("account/read", {})
