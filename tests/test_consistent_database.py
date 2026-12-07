"""consult/audit read one ledger regardless of cwd; explicit selections stay exact."""
import json
import sqlite3

import pytest

from cli_harness import run_cli, run_json
from qman.contract import validate
from qman.store import Store


def make_db(path, report=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path)
    store.migrate()
    store.close()
    if report:
        code, out, proc = run_json(path.parent, "--db", str(path), "user-report", "exhausted",
                                   "--provider", "codex", "--profile", "work", "--note", "limit",
                                   record=False)
        assert code == 0, proc.stderr
    return path


@pytest.fixture
def world(tmp_path):
    home_db = make_db(tmp_path / "cli-home" / ".qman" / "qman.db", report=True)
    (tmp_path / "checkout").mkdir()
    (tmp_path / "elsewhere").mkdir()
    make_db(tmp_path / "checkout" / "qman.db")  # same-name local ledger, no report
    return tmp_path, home_db


def work(out):
    return next(r for r in out["resources"] if r["profile"] == "work")


def cached(tmp_path, cwd, *args, env=None, command="consult"):
    code, out, proc = run_json(tmp_path, *args, command, "--provider", "codex",
                               "--format", "json", record=False, cwd=tmp_path / cwd, extra_env=env)
    assert code == 0, proc.stdout + proc.stderr
    return out


def live(tmp_path, cwd, *args, env=None):
    code, out, proc = run_json(tmp_path, *args, "consult", "--live", "--provider", "codex",
                               "--profile", "work", record=True, cwd=tmp_path / cwd, extra_env=env)
    assert code == 0, proc.stderr
    return out


@pytest.mark.parametrize("cwd", ["checkout", "elsewhere"])
@pytest.mark.parametrize("command", ["consult", "audit"])
def test_cached_report_is_visible_from_every_cwd(world, cwd, command):
    tmp_path, _ = world
    out = cached(tmp_path, cwd, command=command)
    assert out["database"]["origin"] == "home_default"
    assert work(out)["user_reported"]["state"] == "active"
    assert work(out)["user_reported"]["record"]["provider_verified"] is False
    assert validate(out) == []
    assert ("cwd_qman_db_ignored" in out["database"]) == (cwd == "checkout")


@pytest.mark.parametrize("cwd", ["checkout", "elsewhere"])
def test_live_report_is_visible_from_every_cwd(world, cwd):
    tmp_path, _ = world
    out = live(tmp_path, cwd)
    row = next(r for r in out["agents"] if r["profile"] == "work")
    assert out["database"]["origin"] == "home_default"
    assert row["user_reported"]["state"] == "active"
    assert validate(out) == []


def test_table_warning_survives_native_failure(world):
    tmp_path, _ = world
    proc = run_cli(tmp_path, "consult", "--live", "--provider", "codex", "--profile", "work",
                   "--format", "table", record=True, cwd=tmp_path / "checkout")
    assert "USER-REPORTED EXHAUSTED" in proc.stdout and "not provider-verified" in proc.stdout
    assert "reset" in proc.stdout and "verified capacity" not in proc.stdout


def test_explicit_db_and_env_db_are_exact_and_isolated(world):
    tmp_path, _ = world
    local = tmp_path / "checkout" / "qman.db"
    out = cached(tmp_path, "elsewhere", "--db", str(local))
    assert out["database"]["origin"] == "cli_option"
    assert work(out)["user_reported"]["state"] == "none_recorded"
    assert "cwd_qman_db_ignored" not in out["database"]
    out = cached(tmp_path, "checkout", env={"QMAN_DB": str(local)})
    assert out["database"]["origin"] == "QMAN_DB"
    assert work(out)["user_reported"]["state"] == "none_recorded"
    # --db wins over QMAN_DB
    home = tmp_path / "cli-home" / ".qman" / "qman.db"
    out = cached(tmp_path, "checkout", "--db", str(home), env={"QMAN_DB": str(local)})
    assert out["database"]["origin"] == "cli_option"
    assert work(out)["user_reported"]["state"] == "active"


def test_explicit_home_db_matches_default(world):
    tmp_path, home = world
    default = cached(tmp_path, "checkout")
    explicit = cached(tmp_path, "checkout", "--db", str(home))
    def stable(out):
        record = dict(work(out)["user_reported"]["record"])
        record.pop("age_seconds")
        return record
    assert stable(default) == stable(explicit)


def test_strict_live_opens_no_database(world):
    tmp_path, _ = world
    code, out, _ = run_json(tmp_path, "consult", "--live", "--strict-live", "--provider", "codex",
                            record=True, cwd=tmp_path / "checkout")
    assert code == 0
    assert out["database"]["selected"] is False and out["database_used"] is False
    assert "cwd_qman_db_ignored" not in out["database"]
    row = next(r for r in out["agents"] if r["profile"] == "work")
    assert row["user_reported"]["state"] == "not_consulted"


def test_missing_home_db_is_not_created_and_cwd_is_not_used(tmp_path):
    (tmp_path / "checkout").mkdir()
    make_db(tmp_path / "checkout" / "qman.db", report=True)
    code, out, _ = run_json(tmp_path, "consult", "--provider", "codex", record=False,
                            cwd=tmp_path / "checkout")
    assert code == 2 and out["reason"] != "" and out["error"] == "local_state_unavailable_or_invalid"
    assert not (tmp_path / "cli-home" / ".qman").exists()
    out = live(tmp_path, "checkout")
    assert out["database"]["state"] == "missing"
    assert next(r for r in out["agents"] if r["profile"] == "work")["user_reported"]["state"] == "unavailable"
    assert not (tmp_path / "cli-home" / ".qman").exists()


def test_corrupt_home_db_is_reported_not_merged_or_replaced(tmp_path):
    home = tmp_path / "cli-home" / ".qman"
    home.mkdir(parents=True)
    (home / "qman.db").write_bytes(b"not a database" * 100)
    (tmp_path / "checkout").mkdir()
    make_db(tmp_path / "checkout" / "qman.db", report=True)
    code, out, _ = run_json(tmp_path, "consult", "--provider", "codex", record=False,
                            cwd=tmp_path / "checkout")
    assert code == 2 and out["error"] == "local_state_unavailable_or_invalid"
    out = live(tmp_path, "checkout")
    assert out["database"]["state"] != "read"
    assert next(r for r in out["agents"] if r["profile"] == "work")["user_reported"]["state"] == "unavailable"
    assert (home / "qman.db").read_bytes().startswith(b"not a database")


def test_user_report_list_uses_home_default_and_writes_stay_explicit(world):
    tmp_path, home = world
    code, out, _ = run_json(tmp_path, "user-report", "list", record=False, cwd=tmp_path / "checkout")
    assert code == 0 and out["database"]["origin"] == "home_default"
    assert [r["profile"] for r in out["reports"]] == ["work"]
    code, out, _ = run_json(tmp_path, "user-report", "clear", "--provider", "codex",
                            "--profile", "work", record=False, cwd=tmp_path / "checkout")
    assert code == 2 and out["error"] == "explicit_database_required"
    code, out, _ = run_json(tmp_path, "--db", str(home), "user-report", "list", record=False,
                            cwd=tmp_path / "checkout")
    assert out["database"]["origin"] == "cli_option" and len(out["reports"]) == 1


def test_non_consult_commands_keep_cwd_database(world):
    tmp_path, _ = world
    code, out, _ = run_json(tmp_path, "status", "--format", "json", record=False,
                            cwd=tmp_path / "checkout")
    assert code == 0  # reads ./qman.db as before (home DB not consulted)
    con = sqlite3.connect(tmp_path / "checkout" / "qman.db")
    assert con.execute("SELECT count(*) FROM sqlite_master WHERE name='user_reported_status'").fetchone()[0] == 0


def test_report_survives_rerecord_and_needs_explicit_clear(world):
    tmp_path, home = world
    for _ in range(2):
        run_json(tmp_path, "--db", str(home), "user-report", "exhausted", "--provider", "codex",
                 "--profile", "work", record=False)
        assert work(cached(tmp_path, "elsewhere"))["user_reported"]["state"] == "active"
    run_json(tmp_path, "--db", str(home), "user-report", "clear", "--provider", "codex",
             "--profile", "work", record=False)
    assert work(cached(tmp_path, "elsewhere"))["user_reported"]["state"] == "none_recorded"
