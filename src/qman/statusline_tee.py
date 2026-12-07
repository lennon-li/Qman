"""Transparent stdin tee for an existing native status-line command.

The wrapped command receives the exact client payload and writes directly to
the client's stdout. Qman retains at most the allowlisted input bound, and
only after the wrapped command succeeds; raw status-line JSON is never saved.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

from .external_usage import MAX_BYTES, parse_statusline, store_external, SOURCES
from .store import Store
from .process_cleanup import stop_process_group


def capture_payload(raw: bytes, *, provider: str, profile: str, db: str) -> None:
    """Store only the parser's quota allowlist; failures never affect display."""
    if not Path(db).is_file():
        return
    store = None
    try:
        store = Store(db)
        store.db.execute("PRAGMA busy_timeout=100")
        store.check_schema()
        windows = parse_statusline(provider, raw)
        store_external(store, provider=provider, profile=profile,
                       source=SOURCES[provider], windows=windows,
                       billing=None, now=time.time())
    except Exception:
        # A status-line collector must not alter the existing command output.
        return
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass


def run_tee(command, source, output, *, capture, max_bytes=MAX_BYTES):
    """Stream all stdin to command and pass stdout through without buffering.

    Qman capture is skipped if the input exceeds max_bytes or the original
    command fails. The original command's stdout/stderr remain inherited.
    """
    if (not isinstance(command, (list, tuple)) or not command
            or any(type(arg) is not str or not arg for arg in command)
            or type(max_bytes) is not int or max_bytes <= 0):
        raise ValueError("invalid wrapped status-line command")
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output,
                             start_new_session=True)
    retained = bytearray()
    within_limit = True
    broken_pipe = False
    try:
        while True:
            chunk = source.read(8192)
            if not chunk:
                break
            if within_limit:
                if len(retained) + len(chunk) <= max_bytes:
                    retained.extend(chunk)
                else:
                    retained.clear()
                    within_limit = False
            if not broken_pipe:
                try:
                    child.stdin.write(chunk)
                except BrokenPipeError:
                    broken_pipe = True
        try:
            child.stdin.close()
        except BrokenPipeError:
            broken_pipe = True
        result = child.wait()
    finally:
        try:
            stop_process_group(child)
        finally:
            if not child.stdin.closed:
                try:
                    child.stdin.close()
                except BrokenPipeError:
                    pass
    if result == 0 and within_limit and not broken_pipe:
        try:
            capture(bytes(retained))
        except Exception:
            # Capture is secondary; preserve the wrapped command's behavior.
            pass
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="tee status-line JSON to an existing command and Qman")
    parser.add_argument("--provider", choices=("agy", "claude"), required=True)
    parser.add_argument("--profile", required=True)
    # Same ledger consult/audit read by default: QMAN_DB, then ~/.qman/qman.db.
    parser.add_argument("--db", default=os.environ.get(
        "QMAN_DB", str(Path.home() / ".qman/qman.db")))
    parser.add_argument("command", nargs=argparse.REMAINDER,
                        help="existing status-line command, following --")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        return 2
    return run_tee(
        command, sys.stdin.buffer, sys.stdout.buffer,
        capture=lambda raw: capture_payload(
            raw, provider=args.provider, profile=args.profile, db=args.db))


if __name__ == "__main__":
    raise SystemExit(main())
