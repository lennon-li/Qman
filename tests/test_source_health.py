"""Read-only source readiness probes do not inspect client secrets or settings."""
import json
from pathlib import Path
import pytest

from qman.cli import main
from qman.source_health import inspect_sources, source_table
from qman.store import Store
from qman.external_usage import parse_statusline, store_external

T=1800000000


@pytest.fixture
def setup(tmp_path):
    dbpath=tmp_path/"qman.sqlite"
    db=Store(dbpath); db.migrate()
    yield db,dbpath,tmp_path
    db.close()


def test_empty_reports_unconfigured_not_fabricated(setup):
    db,dbpath,home=setup
    x=inspect_sources(db, now=T, home=home, which=lambda _:None)
    assert not x["settings_contents_read"] and not x["commands_executed"]
    assert not x["credentials_accessed"] and not x["dispatch_enabled"]
    assert set(r["provider"] for r in x["sources"])=={"codex","agy","claude","copilot"}
    for row in x["sources"]:
        if row["provider"]!="codex":
            assert not row["client_on_path"]
            assert row["hook_enabled"] is None
            assert row["source_status"]=="not_configured_or_not_observed"
    assert "settings file does NOT mean status-line enabled" in source_table(x)


def test_settings_checked_for_presence_only_never_read(setup,monkeypatch):
    db,dbpath,home=setup
    (home/".claude").mkdir()
    (home/".gemini"/"antigravity-cli").mkdir(parents=True)
    (home/".claude"/"settings.json").write_text('{"auth":"SECRET","statusLine":{"command":"old"}}')
    (home/".gemini"/"antigravity-cli"/"settings.json").write_text(
        '{"auth":"SECRET","statusLine":{"command":"prior"}}')
    monkeypatch.setattr(Path,"read_text",
                        lambda *args,**kwargs: pytest.fail("settings file contents accessed"))
    x=inspect_sources(db,now=T,home=home,
                      which=lambda cmd:"/usr/bin/"+cmd if cmd!="gh" else None)
    by={r["provider"]:r for r in x["sources"] if r["provider"]!="codex"}
    assert by["claude"]["settings_present"] is True
    assert by["agy"]["settings_present"] is True
    assert by["copilot"]["client_on_path"] is False
    assert by["agy"]["hook_enabled"] is None
    assert "SECRET" not in json.dumps(x)


def test_snapshot_metadata_is_reported_but_not_verified(setup):
    db,dbpath,home=setup
    raw=json.dumps({"rate_limits":{"five_hour":{"used_percentage":25},
                              "seven_day":{"used_percentage":35}}})
    windows=parse_statusline("claude",raw)
    store_external(db,provider="claude",profile="writer",
                   source="claude_statusline",windows=windows,billing=None,now=T)
    x=inspect_sources(db,now=T+2,home=home,which=lambda _:None)
    claude=next(r for r in x["sources"] if r["provider"]=="claude")
    assert claude["profile"]=="writer"
    assert claude["fresh_observation"] is True
    assert claude["source_status"]=="local_client_report_unverified"
    assert claude["identity_bound"] is False
    later=inspect_sources(db,now=T+301,home=home,which=lambda _:None)
    c=next(r for r in later["sources"] if r["provider"]=="claude")
    assert c["source_status"]=="stale_unverified_report"


def test_cli_sources_json_and_table_do_not_touch_db(setup,monkeypatch,capsys):
    db,path,home=setup
    import qman.cli as cli
    monkeypatch.setattr(cli.time,"time",lambda:T+2)
    before=path.read_bytes()
    assert main(["--db",str(path),"sources","--format","json"])==0
    blob=json.loads(capsys.readouterr().out)
    assert blob["mode"]=="read_only_source_preflight"
    assert blob["commands_executed"] is False
    assert main(["--db",str(path),"sources"])==0
    shown=capsys.readouterr().out
    assert "Qman source readiness" in shown
    assert path.read_bytes()==before


def test_repo_statusline_wrapper_accepts_native_stdin_and_never_dispatches(
        setup, monkeypatch):
    import os
    import subprocess
    db,dbpath,home=setup
    wrapper=Path(__file__).resolve().parents[1]/"scripts"/"qman-statusline"
    env={**os.environ,"QMAN_DB":str(dbpath)}
    raw=json.dumps({"rate_limits":{"five_hour":{"used_percentage":15},
                                    "seven_day":{"used_percentage":65}},
                    "transcript_path":"/SECRET/TRANSCRIPT"})
    run=subprocess.run([str(wrapper),"claude","writer"],input=raw.encode(),
                       stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=env,timeout=10)
    assert run.returncode==0
    assert b"five_hour:85% left" in run.stdout
    assert b"seven_day:35% left" in run.stdout
    assert b"SECRET" not in run.stdout+run.stderr+dbpath.read_bytes()
    # Does not claim authenticated quota, even after local hook reports usage.
    info=inspect_sources(db,now=1800000000+1,home=home,which=lambda _:None)
    claude=next(x for x in info["sources"] if x["provider"]=="claude")
    assert not claude["identity_bound"]


def test_statusline_wrapper_bad_input_is_silent_on_stderr(setup):
    import os
    import subprocess
    db,dbpath,home=setup
    wrapper=Path(__file__).resolve().parents[1]/"scripts"/"qman-statusline"
    proc=subprocess.run([str(wrapper),"agy","agy"],input=b"bad JSON",
                        stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                        env={**os.environ,"QMAN_DB":str(dbpath)},timeout=10)
    assert proc.returncode==0
    assert b"quota unavailable" in proc.stdout
    assert proc.stderr==b""
