"""The Codex binary hash is bounded by the shared monotonic deadline."""
import os
import signal
import subprocess
import sys
import time

import pytest

from qman import codex_collector as c
from qman.process_cleanup import stop_process_group

REL = ".codex/packages/standalone/releases/0.163.0-x86_64-unknown-linux-musl/bin/codex"


def fake_home(tmp_path, monkeypatch, content=b"x" * 5000):
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path)
    executable = tmp_path / REL
    executable.parent.mkdir(parents=True)
    executable.write_bytes(content)
    monkeypatch.setattr(c, "HASH_CHUNK", 1000)
    return executable


class SlowHash:
    def __init__(self, seconds):
        self.seconds = seconds
        self.updates = 0

    def update(self, data):
        self.updates += 1
        time.sleep(self.seconds)

    def hexdigest(self):
        return c.BINARY_SHA256


def test_slow_hash_stops_at_shared_deadline_and_never_starts_client(tmp_path, monkeypatch):
    fake_home(tmp_path, monkeypatch)
    (tmp_path / ".codex-work").mkdir()
    slow = SlowHash(0.2)
    monkeypatch.setattr(c, "sha256", lambda: slow)
    monkeypatch.setattr(c.subprocess, "Popen",
                        lambda *a, **kw: pytest.fail("client started after the deadline"))
    started = time.monotonic()
    with pytest.raises(c.CollectionError) as caught:
        c.collect_profile("work", allow_managed_refresh=True, timeout=0.5)
    elapsed = time.monotonic() - started
    assert caught.value.reason == "timeout" and caught.value.category == "transport"
    assert slow.updates < 5, "hashing continued past the deadline"
    assert elapsed < 0.5 + 0.2 + 0.3, "deadline overrun is at most one chunk"


def test_hash_deadline_is_shared_with_startup(tmp_path, monkeypatch):
    fake_home(tmp_path, monkeypatch)
    (tmp_path / ".codex-work").mkdir()
    slow = SlowHash(0.12)
    monkeypatch.setattr(c, "sha256", lambda: slow)
    monkeypatch.setattr(c.subprocess, "Popen",
                        lambda *a, **kw: pytest.fail("startup began with no deadline left"))
    # Hashing finishes (5 x 0.12 s) just after the 0.5 s deadline would leave nothing for startup.
    with pytest.raises(c.CollectionError, match="timeout"):
        c.collect_profile("work", allow_managed_refresh=True, timeout=0.4)


def test_normal_hash_returns_the_binary_within_the_deadline(tmp_path, monkeypatch):
    content = b"reviewed" * 1000
    executable = fake_home(tmp_path, monkeypatch, content)
    from hashlib import sha256
    monkeypatch.setattr(c, "BINARY_SHA256", sha256(content).hexdigest())
    assert c._binary(time.monotonic() + 30) == executable
    assert c._binary() == executable


def test_hash_mismatch_is_still_unsupported_before_deadline(tmp_path, monkeypatch):
    fake_home(tmp_path, monkeypatch)
    with pytest.raises(c.CollectionError, match="unsupported_binary"):
        c._binary(time.monotonic() + 30)


def test_cleanup_grace_is_bounded_when_sigterm_is_ignored():
    code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('r',flush=True);time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            start_new_session=True)
    assert proc.stdout.readline().strip() == b"r"
    started = time.monotonic()
    stop_process_group(proc)
    elapsed = time.monotonic() - started
    assert proc.poll() is not None
    assert c.CLEANUP_GRACE_SECONDS - 0.1 <= elapsed <= c.CLEANUP_GRACE_SECONDS + 1.0
    with pytest.raises(ProcessLookupError):
        os.killpg(proc.pid, signal.SIG_DFL)
