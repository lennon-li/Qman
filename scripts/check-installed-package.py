#!/usr/bin/env python3
"""Build a wheel, install it outside the checkout and verify packaged data and the CLI.

Offline and credential-free: no provider runtime is started and no network
index is used (``--no-index``). The checkout is never on ``sys.path`` for the
installed checks, and a synthetic HOME proves no default state is created.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENTRY = "import sys; from qman.cli import main; sys.exit(main())"


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=300, **kwargs)


def main():
    with tempfile.TemporaryDirectory(prefix="qman-wheel-check-") as tmp:
        tmp = Path(tmp)
        wheels, target, home, cwd = tmp / "wheels", tmp / "site", tmp / "home", tmp / "cwd"
        for folder in (wheels, target, home, cwd):
            folder.mkdir()
        # Build from a copy so the checkout never gains build/ or egg-info artifacts.
        source = tmp / "source"
        shutil.copytree(ROOT / "src", source / "src", ignore=shutil.ignore_patterns(
            "__pycache__", "*.egg-info", "*.pyc"))
        shutil.copy2(ROOT / "pyproject.toml", source / "pyproject.toml")
        shutil.copy2(ROOT / "README.md", source / "README.md")
        shutil.copy2(ROOT / "LICENSE", source / "LICENSE")
        built = run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation",
                     "--no-index", "-w", str(wheels), str(source)])
        assert built.returncode == 0, built.stderr[-2000:]
        wheel = next(wheels.glob("qman-*.whl"))
        with zipfile.ZipFile(wheel) as archive:
            names = set(archive.namelist())
            metadata, = (name for name in names if name.endswith(".dist-info/METADATA"))
            license_file, = (name for name in names if name.endswith(".dist-info/licenses/LICENSE"))
            assert b"License-Expression: MIT\n" in archive.read(metadata)
            assert archive.read(license_file) == (ROOT / "LICENSE").read_bytes()
        for required in ("qman/data/model-cards.json", "qman/data/consult-schema.json"):
            assert required in names, f"{required} missing from wheel"
        installed = run([sys.executable, "-m", "pip", "install", "--no-index", "--no-deps",
                         "--target", str(target), str(wheel)])
        assert installed.returncode == 0, installed.stderr[-2000:]

        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("QMAN_", "CODEX_", "COPILOT_", "PYTHON"))
               and k not in ("GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
        env.update(HOME=str(home), PYTHONPATH=str(target), PYTHONNOUSERSITE="1",
                   PYTHONDONTWRITEBYTECODE="1", XDG_CONFIG_HOME=str(home / ".config"))

        def qman(*args, code=0, stdin=None):
            proc = subprocess.run([sys.executable, "-c", ENTRY, *args], input=stdin, env=env,
                                  cwd=cwd, capture_output=True, text=True, timeout=60)
            assert proc.returncode == code, (args, proc.returncode, proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        where = run([sys.executable, "-c", "import qman; print(qman.__file__)"], env=env, cwd=cwd)
        assert str(target) in where.stdout, "qman must import from the installed wheel"

        schema = qman("schema")
        assert schema == json.loads((ROOT / "src/qman/data/consult-schema.json").read_text())
        cards = qman("models", "--export-cards")
        assert cards["models"]
        assert cards == json.loads((ROOT / "src/qman/data/model-cards.json").read_text())
        aliases = list(cards.get("runtime_selector_aliases", {}))
        assert len(aliases) == 14
        for alias in aliases:
            body = qman("models", "--no-db", "--model", alias, "--format", "json")
            assert body["model_cards_and_api_cost_reference"]["selection_status"] == "matched", alias
        empty = qman("consult", "--live", "--strict-live", "--provider", "codex")
        assert empty["agents"][0]["reason"] == "profile_not_configured"
        config = tmp / "profiles.toml"
        config.write_text('[[profiles]]\nid = "sample-codex"\nprovider = "codex"\n',
                          encoding="utf-8")
        live = qman("--config", str(config), "consult", "--live", "--strict-live",
                    "--provider", "codex", "--profile", "sample-codex")
        assert live["agents"][0]["reason"] == "managed_refresh_consent_required"
        assert live["acquisition"]["managed_refresh_consented"] is False
        assert live["database_used"] is False
        validated = subprocess.run(
            [sys.executable, "-c", ENTRY, "schema", "--validate"], input=json.dumps(live), env=env,
            cwd=cwd, capture_output=True, text=True, timeout=60)
        assert validated.returncode == 0 and json.loads(validated.stdout)["valid"] is True
        assert qman("consult", "--allow-managed-refresh", code=2)["error"] == "invalid_consult_options"
        missing = tmp / "absent.db"
        assert qman("--db", str(missing), "consult", code=2)["error"]
        assert not missing.exists() and not (home / ".qman").exists()
        print(json.dumps({"wheel": wheel.name, "model_rows": len(cards["models"]), "aliases": len(aliases),
                          "schema_packaged": True, "outside_checkout": True}))


if __name__ == "__main__":
    main()
