"""Offline guard rails: no test may reach a real provider, credential or network."""
import os
import site
import socket
import subprocess
from pathlib import Path

import pytest

from profile_fixture import write_profile_fixture
from qman.profiles import load_configuration, use_configuration

PROVIDER_BINARIES = {"codex", "copilot", "assistant", "claude", "agy", "gh", "npx", "npm"}
CREDENTIAL_ENV = (
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "COPILOT_GITHUB_TOKEN",
    "GOOGLE_API_KEY", "GEMINI_API_KEY", "CODEX_HOME", "COPILOT_HOME", "QMAN_DB",
    "QMAN_CONFIG", "XDG_CONFIG_HOME",
)


USER_BASE = site.getuserbase()


class ProviderCallBlocked(AssertionError):
    pass


@pytest.fixture(autouse=True)
def offline_guard(tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    # Keep the interpreter's user site (editable installs) importable in child processes.
    monkeypatch.setenv("PYTHONUSERBASE", USER_BASE)
    for name in CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    safe_roots = (str(tmp_path_factory.getbasetemp()), str(home))
    real_popen = subprocess.Popen

    class GuardedPopen(real_popen):
        def __init__(self, args, *a, **kw):
            argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
            first = os.fsdecode(argv[0]) if argv else ""
            if Path(first).name in PROVIDER_BINARIES and not first.startswith(safe_roots):
                raise ProviderCallBlocked(f"test tried to start provider binary {Path(first).name}")
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)
    real_connect = socket.socket.connect

    def guarded_connect(self, address, *a, **kw):
        if self.family != socket.AF_UNIX:
            raise ProviderCallBlocked("test attempted a network connection")
        return real_connect(self, address, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    with use_configuration(load_configuration(write_profile_fixture(home))):
        yield
