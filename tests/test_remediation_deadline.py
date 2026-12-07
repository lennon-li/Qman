"""Bounded consultation: caller deadlines, per-provider caps, partial results, cleanup."""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cli_harness import calls, make_env, run_json, ENTRY
from qman import copilot_collector as c
from qman.codex_collector import CollectionError
from qman.profiles import profile_ids
from qman.contract import validate
from qman.live_consult import consult_live

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="Node required for fake SDK")


def alive(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def wait_dead(*pids, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end and any(alive(p) for p in pids):
        time.sleep(0.05)
    return not any(alive(p) for p in pids)


def install_hanging_sdk(home, marker_dir):
    sdk = Path(home) / f".cache/copilot/pkg/linux-x64/{c.VERSION}/copilot-sdk/index.js"
    sdk.parent.mkdir(parents=True, exist_ok=True)
    wrapper = Path(home) / ".local/bin/assistant"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text('#!/bin/sh\nprintf "GitHub Copilot CLI '+c.VERSION+'.\\n"\n');wrapper.chmod(0o700)
    Path(marker_dir).mkdir(parents=True, exist_ok=True)
    sdk.write_text(f'''import {{writeFileSync}} from 'node:fs';
import {{spawn}} from 'node:child_process';
export const RuntimeConnection = {{forStdio: o => o}};
export class CopilotClient {{
  constructor(o) {{
    this.rpc = {{account: {{getQuota: async () => {{
      const child = spawn('sleep', ['120'], {{stdio: 'ignore'}});
      writeFileSync({json.dumps(str(Path(marker_dir) / "node.pid"))}, String(process.pid));
      writeFileSync({json.dumps(str(Path(marker_dir) / "child.pid"))}, String(child.pid));
      await new Promise(() => {{}});
    }}}}}};
  }}
  async start() {{}}
  async stop() {{ return []; }}
  async getStatus() {{ return {{version: {json.dumps(c.VERSION)}}}; }}
  async getAuthStatus() {{
    return {{isAuthenticated: true, authType: 'user', host: 'github.com', login: 'example-user'}};
  }}
}}
''')


def pids(marker_dir):
    return [int((Path(marker_dir) / name).read_text()) for name in ("node.pid", "child.pid")]


def fake_collectors(monkeypatch, *, codex_sleep=None, copilot_sleep=None):
    log = []
    def codex(name, *, allow_managed_refresh, timeout):
        log.append(("codex", name, timeout))
        time.sleep(codex_sleep if codex_sleep is not None else timeout)
        raise CollectionError("timeout")
    def copilot(timeout=None, **kwargs):
        log.append(("copilot", None, timeout))
        time.sleep(copilot_sleep if copilot_sleep is not None else timeout)
        raise ValueError("native_copilot_timeout")
    monkeypatch.setattr("qman.live_consult.collect_profile", codex)
    monkeypatch.setattr("qman.live_consult.native_quota", copilot)
    return log


def test_serial_default_timeouts_cannot_exceed_the_overall_deadline(monkeypatch):
    log = fake_collectors(monkeypatch)               # each collector uses its whole slice
    expected_calls = len(profile_ids("codex")) + 1
    begin = time.monotonic()
    out = consult_live(allow_managed_refresh=True, deadline_seconds=4, provider_timeout_seconds=30)
    elapsed = time.monotonic() - begin
    assert elapsed < 4.8, elapsed
    assert len(log) == expected_calls and sum(t for *_, t in log) <= 4.01
    assert all(t <= 30 for *_, t in log)
    assert out["deadline"]["requested_seconds"] == 4.0 and out["deadline"]["exceeded"] is False
    assert out["acquisition"]["attempted"] == expected_calls + 2
    assert out["acquisition"]["partial"] is True
    assert validate(out) == []


def test_default_budget_is_bounded_without_arguments(monkeypatch):
    log = fake_collectors(monkeypatch, codex_sleep=0, copilot_sleep=0)
    consult_live(allow_managed_refresh=True)
    assert all(t <= 20 for *_, t in log)


def test_a_slow_first_provider_leaves_later_ones_unattempted_with_explicit_outcome(monkeypatch):
    log = fake_collectors(monkeypatch, codex_sleep=1.3, copilot_sleep=0)
    begin = time.monotonic()
    out = consult_live(allow_managed_refresh=True, deadline_seconds=1.0, provider_timeout_seconds=30)
    assert time.monotonic() - begin < 3.5
    unattempted = [a for a in out["agents"] if a.get("reason") == "deadline_exhausted"]
    assert unattempted and all(a["attempted"] is False and a["status"] == "unavailable"
                               for a in unattempted)
    assert all(a["failure"]["category"] == "deadline" and a["failure"]["retryable"] is True
               for a in unattempted)
    assert out["deadline"]["exceeded"] is True
    assert out["acquisition"]["partial"] is True
    assert out["acquisition"]["not_attempted"] == len(unattempted)
    assert len(log) < len(profile_ids("codex")) + 1
    # Both external usage rows are still reported when they miss the deadline.
    assert {a["provider"] for a in out["agents"]} >= {"claude", "agy"}
    assert validate(out) == []


def test_per_provider_cap_applies_even_with_a_large_deadline(monkeypatch):
    log = fake_collectors(monkeypatch, codex_sleep=0, copilot_sleep=0)
    consult_live(provider="codex", allow_managed_refresh=True, deadline_seconds=300,
                 provider_timeout_seconds=2.5)
    assert [t for *_, t in log] == [2.5] * len(profile_ids("codex"))


def test_without_consent_codex_consumes_no_budget(monkeypatch):
    log = fake_collectors(monkeypatch, copilot_sleep=0)
    consult_live(deadline_seconds=1)
    assert [entry[0] for entry in log] == ["copilot"]
    assert log[0][2] <= 1.0


def test_cli_deadline_bounds_wall_time_with_slow_collectors(tmp_path):
    begin = time.monotonic()
    code, out, proc = run_json(tmp_path, "consult", "--live", "--allow-managed-refresh",
                               "--deadline", "2", "--provider-timeout", "30",
                               extra_env={"QMAN_TEST_SLOW": "1"})
    assert code == 0, proc.stderr
    assert time.monotonic() - begin < 10
    assert out["deadline"]["requested_seconds"] == 2.0
    assert out["acquisition"]["partial"] is True


@needs_node
def test_copilot_timeout_reaps_node_and_its_descendants(tmp_path, monkeypatch):
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path / "h")
    install_hanging_sdk(tmp_path / "h", tmp_path / "m")
    begin = time.monotonic()
    out = consult_live(provider="copilot", provider_timeout_seconds=1.5, deadline_seconds=10)
    assert time.monotonic() - begin < 8
    row = next(a for a in out["agents"] if a["provider"] == "copilot")
    assert row["reason"] == "native_copilot_timeout"
    node_pid, child_pid = pids(tmp_path / "m")
    assert wait_dead(node_pid, child_pid), "owned descendants must be gone after timeout"


@needs_node
def test_cli_sigterm_returns_interrupted_and_reaps_descendants(tmp_path):
    home = tmp_path / "cli-home"
    install_hanging_sdk(home, tmp_path / "m")
    proc = subprocess.Popen([sys.executable, "-c", ENTRY, "consult", "--live", "--provider", "copilot",
                             "--deadline", "60", "--provider-timeout", "30"],
                            env=make_env(tmp_path), cwd=tmp_path, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        end = time.monotonic() + 20
        while time.monotonic() < end and not (tmp_path / "m" / "child.pid").exists():
            time.sleep(0.05)
        assert (tmp_path / "m" / "child.pid").exists(), "fake SDK never reached the quota call"
        time.sleep(0.2)
        node_pid, child_pid = pids(tmp_path / "m")
        proc.send_signal(signal.SIGTERM)
        stdout, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 130
    assert json.loads(stdout) == {"error": "interrupted", "reason": "interrupted", "retryable": True}
    assert wait_dead(node_pid, child_pid)


@needs_node
def test_cli_sigint_returns_interrupted_and_reaps_descendants(tmp_path):
    home = tmp_path / "cli-home"
    install_hanging_sdk(home, tmp_path / "m")
    proc = subprocess.Popen([sys.executable, "-c", ENTRY, "consult", "--live", "--provider", "copilot"],
                            env=make_env(tmp_path), cwd=tmp_path, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    try:
        end = time.monotonic() + 20
        while time.monotonic() < end and not (tmp_path / "m" / "child.pid").exists():
            time.sleep(0.05)
        time.sleep(0.2)
        node_pid, child_pid = pids(tmp_path / "m")
        proc.send_signal(signal.SIGINT)
        stdout, _ = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 130 and json.loads(stdout)["error"] == "interrupted"
    assert wait_dead(node_pid, child_pid)
