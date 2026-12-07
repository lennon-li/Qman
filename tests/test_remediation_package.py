"""Package portability: wheel contents and installed CLI outside the checkout."""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(importlib.util.find_spec("setuptools") is None,
                    reason="setuptools required for an offline wheel build")
def test_wheel_installs_offline_and_runs_outside_the_checkout():
    proc = subprocess.run([sys.executable, str(ROOT / "scripts/check-installed-package.py")],
                          capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-3000:]
    assert '"model_rows": 36' in proc.stdout and '"aliases": 14' in proc.stdout


def test_declared_package_data_covers_every_shipped_data_file():
    text = (ROOT / "pyproject.toml").read_text()
    for name in (p.name for p in (ROOT / "src/qman/data").iterdir() if p.is_file()):
        assert f"data/{name}" in text, f"{name} missing from package-data"


def test_ci_workflow_declares_supported_pythons_and_offline_guards():
    workflow = (ROOT / ".github/workflows/qman.yml").read_text()
    requires = next(line for line in (ROOT / "pyproject.toml").read_text().splitlines()
                    if line.startswith("requires-python"))
    assert ">=3.11" in requires
    for version in ("3.11", "3.12", "3.13"):
        assert f'"{version}"' in workflow
    assert "contents: read" in workflow
    assert "check-installed-package.py" in workflow and "pytest" in workflow
    assert "secrets." not in workflow
