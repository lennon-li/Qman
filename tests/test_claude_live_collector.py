"""Claude OAuth usage collector and live-consult wiring; all HTTP is stubbed."""
from datetime import datetime, timezone
from email.message import Message
import json
import time
from urllib.error import HTTPError

import pytest

from qman import claude_collector
from qman.claude_collector import ClaudeCollectionError
from qman.external_usage import MAX_BYTES
from qman.live_consult import consult_live


TOKEN = "fake-claude-access-token-never-output"
RESET = "2030-01-02T03:04:05+02:00"


def credentials(path, *, expiry=2_000_000_000_000):
    path.write_text(json.dumps({"claudeAiOauth": {"accessToken": TOKEN,
                                                   "expiresAt": expiry,
                                                   "refreshToken": "DO-NOT-READ"}}))
    return path


def response(body, status=200):
    class Response:
        def __init__(self):
            self.status = status
            self.closed = False
        def read(self, size=-1):
            return body[:size]
        def close(self):
            self.closed = True
    return Response()


def payload(five=None, seven=None):
    return json.dumps({"five_hour": five, "seven_day": seven,
                       "ignored_extra": {"secret": "discard"}}).encode()


def meter(used):
    return {"utilization": used, "resets_at": RESET, "extra": "ignored"}


def test_success_both_windows_allowlisted_and_headers(tmp_path):
    path = credentials(tmp_path / "creds.json")
    seen = {}
    def opener(req, *, timeout):
        seen.update(url=req.full_url, method=req.method, timeout=timeout,
                    auth=req.get_header("Authorization"),
                    beta=req.get_header("Anthropic-beta"), accept=req.get_header("Accept"))
        return response(payload(meter(4), meter(19)))
    got = claude_collector.collect(timeout=1.75, credentials_path=path,
                                   opener=opener, now=1_900_000_000)
    assert [w["bucket_id"] for w in got.windows] == ["five_hour", "seven_day"]
    assert got.windows[0]["used_percent"] == 4
    assert got.windows[1]["remaining_percent"] == 81
    assert got.windows[0]["resets_at"] == datetime.fromisoformat(RESET).timestamp()
    assert seen == {"url": claude_collector.USAGE_URL, "method": "GET", "timeout": 1.75,
                    "auth": "Bearer " + TOKEN, "beta": "oauth-2025-04-20",
                    "accept": "application/json"}


def test_one_null_window_is_allowed(tmp_path):
    got = claude_collector.collect(timeout=1, credentials_path=credentials(tmp_path / "c"),
        opener=lambda *_a, **_k: response(payload(None, meter(33))), now=1_900_000_000)
    assert [w["bucket_id"] for w in got.windows] == ["seven_day"]


def test_expired_token_makes_no_request(tmp_path):
    def forbidden(*_a, **_k):
        pytest.fail("expired credentials must not make a request")
    with pytest.raises(ClaudeCollectionError) as exc:
        claude_collector.collect(timeout=1,
            credentials_path=credentials(tmp_path / "c", expiry=1_900_000_000_000),
            opener=forbidden, now=1_900_000_000)
    assert str(exc.value) == "oauth_token_expired"


@pytest.mark.parametrize("status", [401, 403])
def test_auth_http_errors_are_fixed_and_redacted(tmp_path, status):
    path = credentials(tmp_path / "c")
    def opener(*_a, **_k):
        headers = Message()
        raise HTTPError(claude_collector.USAGE_URL, status,
                        "provider echoed " + TOKEN, headers, None)
    with pytest.raises(ClaudeCollectionError) as exc:
        claude_collector.collect(timeout=1, credentials_path=path, opener=opener, now=1)
    assert str(exc.value) == "claude_http_error"
    assert TOKEN not in repr(exc.value)


def test_timeout_malformed_duplicate_oversize_and_invalid_windows(tmp_path):
    path = credentials(tmp_path / "c")
    cases = [
        (lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError(TOKEN)), "claude_timeout"),
        (lambda *_a, **_k: response(b"not json"), "claude_malformed_response"),
        (lambda *_a, **_k: response(b'{"five_hour":{},"five_hour":{}}'),
         "claude_malformed_response"),
        (lambda *_a, **_k: response(b" " * (MAX_BYTES + 1)), "claude_response_too_large"),
        (lambda *_a, **_k: response(payload(meter(101), None)), "claude_usage_invalid"),
        (lambda *_a, **_k: response(payload({"utilization": 1, "resets_at": None})),
         "claude_usage_invalid"),
        (lambda *_a, **_k: response(payload(None, None)), "claude_usage_unavailable"),
    ]
    for opener, reason in cases:
        with pytest.raises(ClaudeCollectionError) as exc:
            claude_collector.collect(timeout=1, credentials_path=path, opener=opener, now=1)
        assert str(exc.value) == reason
        assert TOKEN not in repr(exc.value)


def test_missing_credentials_is_fixed_failure(tmp_path):
    with pytest.raises(ClaudeCollectionError) as exc:
        claude_collector.collect(timeout=1, credentials_path=tmp_path / "missing",
                                opener=lambda *_a, **_k: pytest.fail("must not request"))
    assert str(exc.value) == "claude_credentials_unavailable"


def test_live_strict_alias_all_and_statusline_fallback(tmp_path, monkeypatch):
    reset = time.time() + 3600
    monkeypatch.setattr("qman.live_consult.collect_claude", lambda **_kw:
        claude_collector.ClaudeRead(1_900_000_000, tuple(
            {"bucket_id": name, "window": name, "used_percent": used,
             "remaining_percent": 100-used, "resets_at": reset}
            for name, used in (("five_hour", 10), ("seven_day", 20)))))
    strict = consult_live(provider="claude", profile="claude", db_path=None)
    row = next(x for x in strict["agents"] if x["provider"] == "claude")
    assert row["profile"] == "writer" and row["live"] is True
    assert row["source"] == "claude_oauth_usage"
    assert row["evidence_status"] == "undocumented_oauth_endpoint_unverified_account_binding"
    assert strict["database"]["state"] == "not_selected"
    all_rows = consult_live(provider="all", profile="all")
    assert any(x["provider"] == "claude" and x["live"] for x in all_rows["agents"])

    db = tmp_path / "fallback.db"
    from qman.store import Store
    from qman.external_usage import parse_statusline, store_external
    store = Store(db); store.migrate()
    raw = json.dumps({"rate_limits": {"five_hour": {"used_percentage": 25,
        "resets_at": reset}, "seven_day": {"used_percentage": 35, "resets_at": reset}}})
    store_external(store, provider="claude", profile="writer", source="claude_statusline",
                   windows=parse_statusline("claude", raw), billing=None, now=time.time())
    store.close()
    monkeypatch.setattr("qman.live_consult.collect_claude", lambda **_kw:
                       (_ for _ in ()).throw(ClaudeCollectionError("claude_timeout")))
    fallback = consult_live(provider="claude", profile="writer", db_path=db)
    row = next(x for x in fallback["agents"] if x["provider"] == "claude")
    assert row["live"] is False and row["status"] == "statusline_captured"
    assert row["evidence_source"] == "local_statusline_ledger"


def test_cli_strict_live_reads_stubbed_oauth_endpoint(tmp_path, monkeypatch, capsys):
    from qman.cli import main
    home = tmp_path / "home"
    cred = home / ".claude" / ".credentials.json"
    cred.parent.mkdir(parents=True)
    credentials(cred)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(claude_collector, "urlopen", lambda *_a, **_k:
        response(payload({"utilization": 0, "resets_at": None}, meter(12))))
    assert main(["consult", "--live", "--strict-live", "--provider", "claude",
                 "--profile", "claude", "--format", "json"]) == 0
    output = capsys.readouterr().out
    assert TOKEN not in output
    parsed = json.loads(output)
    row = next(x for x in parsed["agents"] if x["provider"] == "claude")
    assert row["live"] is True and row["profile"] == "writer"
    assert row["windows"][0]["remaining_percent"] == 100
    assert row["windows"][0]["reset_at_utc_epoch"] is None
    assert parsed["database"]["state"] == "not_selected"


def test_secret_never_reaches_output_exception_or_database(tmp_path):
    path = credentials(tmp_path / "c")
    with pytest.raises(ClaudeCollectionError) as exc:
        claude_collector.collect(timeout=1, credentials_path=path,
            opener=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("leak " + TOKEN)), now=1)
    assert TOKEN not in str(exc.value) + repr(exc.value)
    db = tmp_path / "empty.db"
    from qman.store import Store
    store = Store(db); store.migrate(); store.close()
    assert TOKEN.encode() not in db.read_bytes()
