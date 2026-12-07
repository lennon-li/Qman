"""Offline CLI preview does not trust local JSON fixtures as provider evidence."""

import json

from qman.cli import main
from qman.models import Account
from qman.store import Store


def _db(tmp_path):
    path = tmp_path / "qman.sqlite"
    store = Store(path)
    try:
        store.migrate()
        store.add_provider("codex", "offline", ())
        store.put_account(Account("local-a", "codex", "opaque-a",
                                  ("gpt-6",), ("host",), ("codex",)))
    finally:
        store.close()
    return path


def _fixture(tmp_path, *, account="upstream-a", used=25):
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps({"id": 1, "result": {
        "accountId": account, "ordinaryUsageAllowed": True,
        "rateLimits": {"limitId": "codex", "primary": {
            "usedPercent": used, "windowDurationMins": 300,
            "resetsAt": 2_000_000_000,
        }},
    }}))
    return path


def test_inspect_does_not_mutate_ledger(tmp_path, capsys):
    db = _db(tmp_path)
    fixture = _fixture(tmp_path)
    argv = ["--db", str(db), "codex", "inspect", "--account", "local-a",
            "--provider-account", "upstream-a", "--fixture", str(fixture),
            "--kind", "read", "--observed-at", "1800000000"]
    assert main(argv) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["trusted_provider_evidence"] is False
    assert preview["observation"]["account_matches_claim"] is True
    assert preview["observation"]["windows"][0]["percent_used"] == 25
    assert main(["--db", str(db), "codex", "status", "--account", "local-a",
                 "--provider-account", "upstream-a"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["codex"]["candidate_ready"] is False
    reader = Store(db, readonly=True)
    try:
        assert reader.db.execute("SELECT count(*) FROM codex_account_state").fetchone()[0] == 0
    finally:
        reader.close()


def test_inspect_rejects_invalid_and_large_fixtures(tmp_path, capsys):
    db = _db(tmp_path)
    fixture = tmp_path / "fixture.json"
    argv = ["--db", str(db), "codex", "inspect", "--account", "local-a",
            "--provider-account", "upstream-a", "--fixture", str(fixture),
            "--kind", "read", "--observed-at", "1800000000"]
    fixture.write_text("{broken")
    assert main(argv) == 2
    capsys.readouterr()
    fixture.write_bytes(b"x" * (256 * 1024 + 1))
    assert main(argv) == 2
    capsys.readouterr()
    assert main(argv[:-2] + ["--observed-at", "-1"]) == 2
