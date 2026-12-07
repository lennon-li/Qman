import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from qman.external_usage import MAX_BYTES
from qman.statusline_tee import capture_payload, run_tee
from qman.store import Store


def output_file():
    return tempfile.TemporaryFile()


def output_bytes(output):
    output.seek(0)
    return output.read()


def test_tee_preserves_existing_output_and_captures_exact_bounded_input():
    payload = b'{"rate_limits":{"five_hour":{"used_percentage":20}}}'
    output = output_file()
    captured = []
    command = [sys.executable, "-c",
               "import sys; value=sys.stdin.buffer.read(); "
               "sys.stdout.buffer.write(b'original:' + value[::-1])"]

    status = run_tee(command, io.BytesIO(payload), output,
                     capture=captured.append)

    assert status == 0
    assert output_bytes(output) == b"original:" + payload[::-1]
    assert captured == [payload]


def test_tee_forwards_oversized_input_without_retaining_or_capturing_it():
    payload = b"x" * (MAX_BYTES + 1)
    output = output_file()
    captured = []
    command = [sys.executable, "-c",
               "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]

    status = run_tee(command, io.BytesIO(payload), output,
                     capture=captured.append)

    assert status == 0
    assert output_bytes(output) == payload
    assert captured == []


def test_tee_preserves_failed_command_output_and_does_not_capture():
    payload = b"status payload"
    output = output_file()
    captured = []
    command = [sys.executable, "-c",
               "import sys; sys.stdin.buffer.read(); "
               "sys.stdout.buffer.write(b'existing output'); sys.exit(7)"]

    status = run_tee(command, io.BytesIO(payload), output,
                     capture=captured.append)

    assert status == 7
    assert output_bytes(output) == b"existing output"
    assert captured == []


def test_tee_capture_failure_does_not_change_original_stdout():
    output = output_file()
    command = [sys.executable, "-c",
               "import sys; sys.stdin.buffer.read(); "
               "sys.stdout.buffer.write(b'existing output')"]

    status = run_tee(command, io.BytesIO(b"{}"), output,
                     capture=lambda _raw: (_ for _ in ()).throw(ValueError()))

    assert status == 0
    assert output_bytes(output) == b"existing output"


def test_capture_payload_stores_only_allowlisted_quota(tmp_path):
    db = tmp_path / "qman.sqlite"
    store = Store(db)
    store.migrate()
    store.close()
    payload = json.dumps({
        "session_id": "private-session",
        "rate_limits": {"five_hour": {"used_percentage": 20}},
        "workspace": "/private/path",
    }).encode()

    capture_payload(payload, provider="claude", profile="writer", db=str(db))

    contents = db.read_bytes()
    assert b"private-session" not in contents
    assert b"/private/path" not in contents
    check = Store(db, readonly=True)
    try:
        row = check.db.execute("SELECT payload FROM external_usage").fetchone()
        assert row is not None
        saved = json.loads(row["payload"])
        assert saved["windows"][0]["used_percent"] == 20
    finally:
        check.close()


def test_capture_payload_does_not_create_database(tmp_path):
    db = tmp_path / "missing.sqlite"

    capture_payload(b"{}", provider="claude", profile="writer", db=str(db))

    assert not db.exists()


def test_statusline_tee_entrypoint_runs_existing_command_and_captures(tmp_path):
    db = tmp_path / "qman.sqlite"
    store = Store(db)
    store.migrate()
    store.close()
    script = Path(__file__).resolve().parents[1] / "scripts/qman-statusline-tee"
    payload = json.dumps({
        "session_id": "private-session",
        "rate_limits": {"five_hour": {"used_percentage": 20}},
        "workspace": "/private/path",
    }).encode()
    original_command = [sys.executable, "-c",
                        "import sys; sys.stdin.buffer.read(); "
                        "sys.stdout.buffer.write(b'existing status line')"]

    result = subprocess.run(
        [str(script), "--provider", "claude", "--profile", "writer",
         "--db", str(db), "--", *original_command],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        check=False, timeout=10)

    assert result.returncode == 0
    assert result.stdout == b"existing status line"
    assert b"private-session" not in db.read_bytes()
    assert b"/private/path" not in db.read_bytes()


def test_launcher_main_reexecs_or_fails_open_below_minimum(tmp_path, monkeypatch):
    import importlib.machinery, importlib.util
    script = Path(__file__).resolve().parents[1] / "scripts/qman-statusline-tee"
    loader = importlib.machinery.SourceFileLoader("qman_tee_launcher", str(script))
    spec = importlib.util.spec_from_loader("qman_tee_launcher", loader)
    launcher = importlib.util.module_from_spec(spec)
    loader.exec_module(launcher)
    calls = []
    monkeypatch.setattr(launcher.sys, "version_info", (3, 10, 12))
    monkeypatch.setattr(launcher, "_candidate_interpreters", lambda: iter(()))
    monkeypatch.setattr(launcher.os, "execvp", lambda f, a: calls.append(("execvp", a)) or 0)
    monkeypatch.delenv("QMAN_STATUSLINE_TEE_REEXEC", raising=False)

    launcher.main(["--provider", "claude", "--profile", "writer", "--", "ccstatusline", "-x"])
    assert calls == [("execvp", ["ccstatusline", "-x"])]
    assert launcher.main(["--provider", "claude", "--profile", "writer"]) == 2

    seen = []
    interp = tmp_path / "python3.11"
    interp.symlink_to(sys.executable)
    monkeypatch.setattr(launcher, "_candidate_interpreters", lambda: iter([interp]))
    monkeypatch.setattr(launcher.os, "execve", lambda p, a, e: seen.append((p, a[2:], e)))
    calls.clear()
    launcher.main(["--provider", "claude", "--profile", "writer", "--", "cat"])
    assert seen and seen[0][0] == str(interp)
    assert seen[0][1] == ["--provider", "claude", "--profile", "writer", "--", "cat"]
    assert seen[0][2]["QMAN_STATUSLINE_TEE_REEXEC"] == "1"
    # execve was stubbed (returned), so the launcher fell open to the command.
    assert calls == [("execvp", ["cat"])]


def test_launcher_import_failure_fails_open(tmp_path, monkeypatch):
    import builtins, importlib.machinery, importlib.util
    script = Path(__file__).resolve().parents[1] / "scripts/qman-statusline-tee"
    loader = importlib.machinery.SourceFileLoader("qman_tee_launcher2", str(script))
    spec = importlib.util.spec_from_loader("qman_tee_launcher2", loader)
    launcher = importlib.util.module_from_spec(spec)
    loader.exec_module(launcher)
    real_import = builtins.__import__

    def broken(name, *a, **k):
        if name == "qman.statusline_tee":
            raise ImportError("simulated")
        return real_import(name, *a, **k)

    calls = []
    monkeypatch.setattr(builtins, "__import__", broken)
    monkeypatch.setattr(launcher.os, "execvp", lambda f, a: calls.append(a) or 0)
    launcher.main(["--provider", "claude", "--profile", "writer", "--", "ccstatusline"])
    assert calls == [["ccstatusline"]]


def test_default_db_matches_consult_resolution(monkeypatch, tmp_path):
    from qman import statusline_tee
    seen = {}
    monkeypatch.setattr(statusline_tee, "run_tee",
                        lambda command, src, out, capture: seen.update(cmd=command) or 0)
    monkeypatch.setattr(statusline_tee, "capture_payload",
                        lambda raw, **kw: seen.update(kw))
    monkeypatch.delenv("QMAN_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Capture through the lambda the tee builds.
    def fake_run(command, src, out, capture):
        capture(b"{}")
        return 0
    monkeypatch.setattr(statusline_tee, "run_tee", fake_run)
    assert statusline_tee.main(["--provider", "claude", "--profile", "writer", "--", "cat"]) == 0
    assert seen["db"] == str(tmp_path / ".qman/qman.db")
    monkeypatch.setenv("QMAN_DB", str(tmp_path / "x.db"))
    statusline_tee.main(["--provider", "claude", "--profile", "writer", "--", "cat"])
    assert seen["db"] == str(tmp_path / "x.db")
