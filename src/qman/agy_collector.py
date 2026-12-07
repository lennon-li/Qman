"""Read the installed Antigravity CLI's native quota report."""
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import time

from .external_usage import NAME, _date, _quantity, decode_json, read_statusline_stream
from .process_cleanup import stop_process_group
from .profiles import configuration, profile_path

SOURCE = "agy_cli_usage"
WINDOWS = {"5h": 300, "weekly": 10_080}


@dataclass(frozen=True)
class AgyRead:
    observed_at: float
    windows: tuple


def _windows(raw):
    try:
        payload = decode_json(raw)
        if payload["status"] != "SUCCESS" or payload["command"]["name"] != "usage":
            raise ValueError()
        groups = payload["command"]["data"]["groups"]
        if type(groups) is not list or not 1 <= len(groups) <= 32:
            raise ValueError()
        windows = {}
        for group in groups:
            buckets = group["buckets"]
            if type(buckets) is not list or len(buckets) > 32:
                raise ValueError()
            for bucket in buckets:
                bucket_id = bucket["id"]
                window = bucket["window"]
                if (type(bucket_id) is not str or not NAME.fullmatch(bucket_id)
                        or bucket_id in windows or window not in WINDOWS):
                    raise ValueError()
                remaining = _quantity(bucket["remaining_fraction"], upper=1) * 100
                reset = bucket.get("reset_time")
                reset = _date(reset) if reset is not None else None
                windows[bucket_id] = {
                    "bucket_id": bucket_id, "window": window,
                    "duration_minutes": WINDOWS[window], "remaining_percent": remaining,
                    "used_percent": 100 - remaining, "resets_at": reset or None,
                }
        if not windows or len(windows) > 32:
            raise ValueError()
        return tuple(windows.values())
    except (KeyError, TypeError, ValueError, UnicodeError, RecursionError):
        raise ValueError("malformed_response") from None


def collect(*, timeout, profile):
    selected = configuration().get(profile, "agy")
    if selected is None or not selected.executable:
        raise ValueError("profile_not_configured")
    launcher = profile_path(selected.executable)
    if not launcher.is_file():
        raise ValueError("native_collector_unavailable")
    env = {key: os.environ[key] for key in (
        "HOME", "PATH", "USER", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR") if key in os.environ}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    env["HOME"] = str(profile_path(selected.home) if selected.home else Path.home())
    observed_at = time.time()
    # The shared stream reader caps native JSON and supports at most ten seconds.
    deadline = time.monotonic() + min(timeout, 10)
    try:
        proc = subprocess.Popen(
            [str(launcher), "usage", "--json"], cwd="/tmp", env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError:
        raise ValueError("native_collector_unavailable") from None
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("timeout")
        try:
            raw = read_statusline_stream(proc.stdout, timeout=remaining)
        except ValueError as exc:
            reason = "timeout" if str(exc) == "incomplete statusline" else "response_too_large"
            raise ValueError(reason) from None
        if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
            raise ValueError("provider_error")
        return AgyRead(observed_at, _windows(raw))
    except subprocess.TimeoutExpired:
        raise ValueError("timeout") from None
    except OSError:
        raise ValueError("transport_failed") from None
    finally:
        try:
            stop_process_group(proc)
        finally:
            proc.stdout.close()
