"""Bounded cleanup for a subprocess launched in its own process group."""
import os
import signal
import subprocess


def stop_process_group(proc):
    """Stop descendants even when the group leader has already exited.

    A leader's successful wait is not proof that its descendants stopped.
    Always finish by killing the owned group, then reap the leader.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=2)
