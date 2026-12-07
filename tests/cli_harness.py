"""Run the real Qman CLI entry point in a child interpreter with offline stubs."""
import json
import os
import subprocess
import sys
from pathlib import Path
from profile_fixture import write_profile_fixture

ENTRY = "import sys; from qman.cli import main; sys.exit(main())"

# Loaded as sitecustomize in the child: records every collector call and
# fails with a fixed reason, so no provider runtime is ever started.
SITECUSTOMIZE = '''
import json, os, time
log = os.environ.get("QMAN_TEST_CALL_LOG")
if log:
    import qman.live_consult as lc
    import qman.codex_collector as cc
    def _record(kind, detail):
        with open(log, "a") as handle:
            handle.write(json.dumps([kind, detail]) + "\\n")
    def collect_profile(name, **kw):
        _record("codex", [name, kw.get("allow_managed_refresh")])
        if os.environ.get("QMAN_TEST_SLOW"):
            time.sleep(kw["timeout"])
        raise cc.CollectionError(os.environ.get("QMAN_TEST_CODEX_REASON", "timeout"))
    def native_quota(timeout=None, *, profile=None):
        _record("copilot", None)
        if os.environ.get("QMAN_TEST_SLOW"):
            time.sleep(timeout)
        raise ValueError(os.environ.get("QMAN_TEST_COPILOT_REASON", "native_copilot_timeout"))
    lc.collect_profile = collect_profile
    lc.native_quota = native_quota
'''


def make_env(tmp_path, *, record=False, extra=None):
    home = Path(tmp_path) / "cli-home"
    home.mkdir(exist_ok=True)
    write_profile_fixture(home)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("QMAN_", "CODEX_", "COPILOT_")) and k != "XDG_CONFIG_HOME"}
    env.update(HOME=str(home), PYTHONDONTWRITEBYTECODE="1")
    if record:
        stub = Path(tmp_path) / "stub"
        stub.mkdir(exist_ok=True)
        (stub / "sitecustomize.py").write_text(SITECUSTOMIZE)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(stub)] + [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p])
        env["QMAN_TEST_CALL_LOG"] = str(Path(tmp_path) / "calls.log")
    env.update(extra or {})
    return env


def calls(tmp_path):
    log = Path(tmp_path) / "calls.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def run_cli(tmp_path, *args, record=True, stdin=None, extra_env=None, cwd=None, timeout=60):
    proc = subprocess.run(
        [sys.executable, "-c", ENTRY, *args], input=stdin, capture_output=True,
        env=make_env(tmp_path, record=record, extra=extra_env),
        cwd=cwd or tmp_path, timeout=timeout, text=True)
    return proc


def run_json(tmp_path, *args, **kwargs):
    proc = run_cli(tmp_path, *args, **kwargs)
    return proc.returncode, json.loads(proc.stdout) if proc.stdout.strip().startswith(("{", "[")) else None, proc
