"""Public configuration and migration behavior through normal entry points."""
from contextlib import closing, contextmanager
import json
from unittest.mock import patch

import pytest

from qman.cli import main
from qman.codex_collector import CollectionError, collect_profile
from qman.codex_monitor import apply_read
from qman.contract import validate
from qman.live_consult import consult_live
from qman.profiles import Configuration, configuration, load_configuration, use_configuration
from qman.store import Store
from qman.user_reports import record
from test_codex_monitor import T, sample


def write_config(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_configuration_precedence_and_relative_paths(tmp_path, monkeypatch):
    default = tmp_path / "xdg/qman/config.toml"
    write_config(default, '[[profiles]]\nid="default-account"\nprovider="codex"\n')
    environment = write_config(tmp_path / "env.toml",
                               '[[profiles]]\nid="env-account"\nprovider="claude"\n')
    explicit = write_config(tmp_path / "folder/account.toml", '''
[[profiles]]
id = "explicit-account"
provider = "agy"
executable = "bin/agy"
home = "~/native-home"
aliases = ["quota-alias"]
''')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert load_configuration().get("default-account").provider == "codex"
    monkeypatch.setenv("QMAN_CONFIG", str(environment))
    assert load_configuration().get("env-account").provider == "claude"
    selected = load_configuration(explicit).get("quota-alias")
    assert selected.id == "explicit-account"
    assert selected.executable == str(explicit.parent / "bin/agy")
    assert selected.home == "~/native-home"


@pytest.mark.parametrize("content", [
    'version = true',
    'token = "ambiguous"',
    '[[profiles]]\nid = "all"\nprovider = "codex"',
    '[[profiles]]\nid = "missing-check"\nprovider = "copilot"\nexecutable = "copilot"',
    '[[profiles]]\nid = "a"\nprovider = "codex"\naliases = ["a"]',
    '[[profiles]]\nid = "a"\nprovider = "codex"\n[[profiles]]\nid = "a"\nprovider = "claude"',
    '[[profiles]]\nid = "local"\nprovider = "agy"\nexecutable = "~other/bin/agy"',
])
def test_invalid_config_prevents_provider_and_database_access(tmp_path, capsys, content):
    config = write_config(tmp_path / "invalid.toml", content)
    db = tmp_path / "uncreated.sqlite"
    with patch("qman.live_consult.collect_profile") as collector:
        assert main(["--config", str(config), "--db", str(db), "consult", "--live"]) == 2
    collector.assert_not_called()
    assert not db.exists()
    assert json.loads(capsys.readouterr().out)["error"] == "invalid_configuration"


def test_unconfigured_live_reports_unknown_without_invoking_providers(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("collector started without a configured profile")
    for collector in ("collect_profile", "collect_agy", "collect_claude", "native_quota"):
        monkeypatch.setattr(f"qman.live_consult.{collector}", unexpected)
    with use_configuration(Configuration()):
        result = consult_live(allow_managed_refresh=True)
    assert validate(result) == []
    assert result["acquisition"]["attempted"] == 0
    assert result["acquisition"]["partial"] is True
    assert result["database_used"] is False
    assert {r["reason"] for r in result["agents"]} == {"profile_not_configured"}


def test_multiple_profiles_aliases_and_cli_context_isolation(tmp_path, capsys):
    config = write_config(tmp_path / "local.toml", '''
[[profiles]]
id = "editor"
provider = "codex"
aliases = ["primary"]
[[profiles]]
id = "reviewer"
provider = "codex"
''')
    original = configuration()
    with patch("qman.live_consult.collect_profile") as collector:
        assert main(["--config", str(config), "consult", "--strict-live", "--live"]) == 0
        all_rows = json.loads(capsys.readouterr().out)
        assert {r["profile"] for r in all_rows["resources"]} == {"editor", "reviewer"}
        assert main(["--config", str(config), "consult", "--strict-live", "--live",
                     "--profile", "primary"]) == 0
        selected = json.loads(capsys.readouterr().out)
        assert [r["profile"] for r in selected["resources"]] == ["editor"]
        collector.assert_not_called()
    assert configuration() is original


def test_existing_ledger_and_user_report_survive_missing_live_config(tmp_path):
    from qman.consult_view import consult_resources
    path = tmp_path / "existing.sqlite"
    with closing(Store(path)) as store:
        store.migrate()
        apply_read(store, sample("personal", used=15), bind=True, now=T + 1)
        record(store, "codex", "personal", "operator report", now=T + 2)
    before = path.read_bytes()
    with use_configuration(Configuration()), closing(Store(path, readonly=True)) as store:
        result = consult_resources(store, provider="codex", profile="personal", now=T + 3)
    assert path.read_bytes() == before and validate(result) == []
    row, = result["resources"]
    assert row["profile"] == "personal"
    assert row["windows"][0]["remaining_percent_current"] == 85
    assert row["user_reported"]["record"]["profile"] == "personal"


def test_codex_expected_login_stops_before_quota_read(tmp_path):
    config = write_config(tmp_path / "local.toml", '''
[[profiles]]
id = "known"
provider = "codex"
expected_login = "configured@example.test"
''')
    class Session:
        def call(self, method, params):
            assert method == "account/read"
            return {"account": {"type": "chatgpt", "email": "wrong@example.test"}}

    @contextmanager
    def connection(profile, timeout):
        assert profile == "known"
        yield Session()

    with use_configuration(load_configuration(config)), patch("qman.codex_collector._connection", connection):
        with pytest.raises(CollectionError, match="account_mismatch"):
            collect_profile("known", allow_managed_refresh=True)
