"""Run the installed Qman CLI against synthetic usage in a temporary database."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="qman-demo-") as directory:
        root = Path(directory)
        config = root / "profiles.toml"
        config.write_text("version = 1\n", encoding="utf-8")
        command = [sys.executable, "-m", "qman.cli", "--config", str(config),
                   "--db", str(root / "demo.db")]
        subprocess.run([*command, "init"], check=True, cwd=root, stdout=subprocess.DEVNULL)
        payload = json.dumps({"product": "antigravity", "quota": {
            "gemini-5h": {"remaining_fraction": 0.65},
            "gemini-weekly": {"remaining_fraction": 0.80},
        }})
        subprocess.run([*command, "capture", "--provider", "agy", "--profile", "demo-google"],
                       input=payload, text=True, check=True, cwd=root, stdout=subprocess.DEVNULL)
        subprocess.run([*command, "audit", "--provider", "agy", "--profile", "demo-google"],
                       check=True, cwd=root)
