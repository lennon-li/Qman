"""Release regressions for recovered CLI and persisted survey boundaries."""
import json
import subprocess
from unittest.mock import patch

import pytest

from qman.cli import main
from qman.catalog_refresh import fetch_catalog
from qman.live_consult import consult_live
from qman.model_inventory import inventory
from qman.survey_store import read_snapshot, write_verified_snapshot


@pytest.mark.parametrize('args', [
    ['consult', '--live', '--profile', '../../invalid', '--format', 'json'],
    ['consult', '--live', '--provider', 'copilot', '--profile', 'work', '--format', 'json'],
])
def test_invalid_live_options_are_json_errors_without_provider_reads(args, capsys):
    with patch('qman.live_consult.collect_profile') as codex, patch('qman.live_consult.native_quota') as copilot:
        assert main(args) == 2
    codex.assert_not_called()
    copilot.assert_not_called()
    assert 'error' in json.loads(capsys.readouterr().out)


def test_live_timeout_remains_bounded_unavailable_without_authority():
    with patch('qman.live_consult.native_quota', side_effect=subprocess.TimeoutExpired('fixture', 1)):
        result = consult_live('copilot', 'assistant')
    assert result['agents'][0]['status'] == 'unavailable'
    assert result['execution_authorized'] is False
    assert result['dispatch_enabled'] is False


@pytest.mark.parametrize('change', [
    {'verified_at_utc_epoch': float('nan')},
    {'verified_at_utc_epoch': float('inf')},
    {'verified_at_utc_epoch': True},
    {'verified_at_utc_epoch': 101},
    {'schema_version': 2},
    {'schema_version': True},
    {'source': 'file:///fixture'},
    {'records': 7},
    {'records': [None]},
])
def test_corrupt_snapshot_never_becomes_inventory_evidence(tmp_path, change):
    data = {'schema_version': 1, 'source': 'https://example.org/models',
            'verified_at_utc_epoch': 100, 'records': []}
    data.update(change)
    path = tmp_path / 'openai.json'
    path.write_text(json.dumps(data))
    assert read_snapshot(path, now=100)['data'] is None
    assert inventory(provider='openai', catalog_dir=tmp_path, now=100)['provider_catalog'][0]['models'] == []


def test_snapshot_expires_at_exact_freshness_boundary(tmp_path):
    path = tmp_path / 'openai.json'
    write_verified_snapshot(path, records=[], source='https://example.org', verified_at=100)
    assert read_snapshot(path, now=110, max_age_seconds=10)['status'] == 'stale'


def test_non_object_provider_reply_is_controlled_failure():
    with patch('qman.catalog_refresh.build_opener') as opener:
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'[]'
        with pytest.raises(ValueError):
            fetch_catalog('google', api_key='fixture-not-real')


def test_catalog_provider_can_be_selected_through_cli_without_database(tmp_path, capsys):
    assert main(['models', '--provider', 'openai', '--no-db', '--catalog-dir', str(tmp_path), '--format', 'json']) == 0
    result = json.loads(capsys.readouterr().out)
    assert [row['provider'] for row in result['provider_catalog']] == ['openai']


def test_nonfinite_scorecard_is_unavailable(tmp_path):
    path = tmp_path / 'scorecard.json'
    path.write_text('{"models":[{"provider":"OpenAI","model":"example","input_usd_per_million":NaN}]}')
    assert inventory(scorecard_path=path)['model_cards_and_api_cost_reference']['status'] == 'invalid_or_unavailable'


def test_init_creates_owner_only_database_with_permissive_umask(tmp_path, capsys):
    import os
    path = tmp_path / 'private.db'
    previous = os.umask(0)
    try:
        assert main(['--db', str(path), 'init']) == 0
    finally:
        os.umask(previous)
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o640)
    assert main(['--db', str(path), 'init']) == 0
    assert path.stat().st_mode & 0o777 == 0o640


def test_readonly_commands_do_not_create_missing_state(tmp_path, capsys):
    path = tmp_path / 'absent.db'
    assert main(['--db', str(path), 'consult']) == 2
    assert not path.exists()
    assert 'error' in json.loads(capsys.readouterr().out)
