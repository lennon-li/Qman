"""Native adapter regressions: fake installed SDK, no provider or credentials."""
import io
import json
from pathlib import Path
import shutil

import pytest

from qman.profiles import configuration

from qman import copilot_collector as c
from qman.cli import main
from qman.consult_view import consult_resources, consultation_table
from qman.external_usage import parse_copilot_sdk_quota, store_external
from qman.source_health import inspect_sources
from qman.store import Store

T = 1792779000.0
QUOTA = {"quotaSnapshots": {
    "chat": {"entitlementRequests": 0, "usedRequests": 42,
             "remainingPercentage": 100, "isUnlimitedEntitlement": True},
    "premium_interactions": {"entitlementRequests": 15000, "usedRequests": 10005,
                             "remainingPercentage": 33.3, "isUnlimitedEntitlement": False,
                             "resetDate": "2026-10-23T17:09:37Z"}},
    "observedAt": T}


@pytest.fixture
def store(tmp_path):
    path = tmp_path / 'qman.db'
    db = Store(path); db.migrate()
    yield db, path
    db.close()


def test_installed_unlimited_flag_retains_used_units_without_fabricated_limit(store):
    db, path = store
    windows = parse_copilot_sdk_quota(json.dumps(QUOTA))
    assert windows[0]['unlimited'] is True
    assert windows[0]['used_units'] == 42
    assert windows[0]['remaining_percent'] is None
    assert windows[0]['limit_units'] is None
    store_external(db, provider='copilot', profile='assistant',
                   source='copilot_sdk_account_quota', windows=windows, billing=None, now=T)
    view = consult_resources(db, provider='copilot', now=T+1)
    resource = view['resources'][0]
    premium = resource['windows'][1]
    assert premium['used_units_reported'] == 10005
    assert premium['remaining_units_reported'] == 4995
    assert premium['limit_units_reported'] == 15000
    assert premium['remaining_percent_at_observation'] == 33.3
    assert premium['remaining_percent_current'] is None
    assert resource['quota_state'] == 'client_reported_unverified'
    text = consultation_table(view)
    assert 'premium_interactions' in text and 'entitlement unlimited' in text
    assert 'Reported reset is past; next reset unknown' in text
    assert 'Obs fresh' in text
    readiness = inspect_sources(db, now=T+1, which=lambda _: None)
    row = next(r for r in readiness['sources'] if r['provider'] == 'copilot')
    assert row['source_status'] == 'local_client_report_unverified'
    stale = consult_resources(db, provider='copilot', now=T+300)['resources'][0]
    assert stale['quota_state'] == 'unknown'
    assert all(not w['observation_fresh'] for w in stale['windows'])


@pytest.mark.parametrize('flag,entitlement', [(False, -1), (True, 300), ('true', 0)])
def test_inconsistent_unlimited_flags_rejected(flag, entitlement):
    bad = {'quotaSnapshots': {'chat': {'entitlementRequests': entitlement,
           'usedRequests': 0, 'remainingPercentage': 100, 'isUnlimitedEntitlement': flag}}}
    with pytest.raises(ValueError):
        parse_copilot_sdk_quota(json.dumps(bad))


@pytest.mark.parametrize('at', [T-300, T+1, True, float('nan')])
def test_delayed_future_and_invalid_producer_timestamps_do_not_ingest(store, monkeypatch, capsys, at):
    db, path = store
    monkeypatch.setattr('qman.cli.time.time', lambda: T)
    monkeypatch.setattr('qman.cli.sys.stdin', type('In', (), {
        'buffer': io.BytesIO(json.dumps({**QUOTA, 'observedAt': at}).encode())})())
    assert main(['--db', str(path), 'copilot-quota']) == 2
    assert db.db.execute('SELECT count(*) FROM external_usage').fetchone()[0] == 0
    capsys.readouterr()


def test_live_cli_ages_from_request_start_and_restricts_profile(store, monkeypatch, capsys):
    db, path = store
    clock = iter((T-1, T+1))
    monkeypatch.setattr('qman.cli.time.time', lambda: next(clock))
    monkeypatch.setattr(c, 'native_quota', lambda **kwargs: json.dumps(QUOTA).encode())
    assert main(['--db', str(path), 'copilot-quota', '--profile', 'assistant', '--live']) == 0
    assert db.db.execute('SELECT observed_at FROM external_usage').fetchone()[0] == T
    monkeypatch.setattr(c, 'native_quota', lambda **kwargs: pytest.fail('wrong profile reached provider'))
    assert main(['--db', str(path), 'copilot-quota', '--profile', 'other-account', '--live']) == 2
    capsys.readouterr()


def test_native_failure_is_sanitized_without_ingestion(store, monkeypatch, capsys):
    db, path = store
    def fail(**kwargs):
        raise ValueError('Bearer SYNTHETIC_SECRET')
    monkeypatch.setattr(c, 'native_quota', fail)
    assert main(['--db', str(path), 'copilot-quota', '--live']) == 3
    output = capsys.readouterr()
    assert 'SYNTHETIC_SECRET' not in output.out + output.err
    assert db.db.execute('SELECT count(*) FROM external_usage').fetchone()[0] == 0


def install_sdk(tmp_path, monkeypatch, *, identity='example-user', last=None,
                auth_type='user', version=c.VERSION, failure=False):
    if not shutil.which('node'):
        pytest.skip('installed Node required for fake SDK transport check')
    monkeypatch.setattr(c.Path, 'home', lambda: tmp_path)
    sdk = tmp_path / f'.cache/copilot/pkg/linux-x64/{c.VERSION}/copilot-sdk/index.js'
    sdk.parent.mkdir(parents=True)
    wrapper = tmp_path / '.local/bin/assistant'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('#!/bin/sh\nprintf "GitHub Copilot CLI '+c.VERSION+'.\\n"\n');wrapper.chmod(0o700)
    marker = tmp_path / 'quota-called'
    sdk.write_text('''import {writeFileSync} from 'node:fs';
export const RuntimeConnection = {forStdio: o => o};
export class CopilotClient {
  constructor(o) {
    this.calls=0;
    if (o.baseDirectory !== process.env.HOME+'/.copilot-assistant') throw new Error('home');
    if (!o.connection.path.endsWith('/.local/bin/assistant')) throw new Error('wrapper');
    for (const k of ['GH_TOKEN','GITHUB_TOKEN','NODE_OPTIONS','PHIL_COPILOT_HOME'])
      if (process.env[k]) throw new Error('inherited credential override');
    this.rpc = {account: {getQuota: async p => {
      if(Object.keys(p).length) throw new Error('explicit credential');
      writeFileSync(MARKER, 'called');
      if(FAILURE) throw new Error('Bearer SYNTHETIC_SECRET');
      return {...QUOTA, secret: 'SYNTHETIC_SECRET'};
    }}};
  }
  async start() {}
  async stop() { return []; }
  async getStatus() { return {version: VERSION}; }
  async getAuthStatus() {
    return {isAuthenticated:true,authType:AUTH_TYPE,host:'github.com',
            login: this.calls++ === 0 ? IDENTITY : LAST,
            statusMessage:'SYNTHETIC_SECRET'};
  }
}
'''.replace('MARKER', json.dumps(str(marker))).replace('QUOTA', json.dumps(QUOTA))
    .replace('VERSION', json.dumps(version)).replace('AUTH_TYPE', json.dumps(auth_type))
    .replace('IDENTITY', json.dumps(identity)).replace('LAST', json.dumps(last or identity))
    .replace('FAILURE', json.dumps(failure)))
    monkeypatch.setenv('GH_TOKEN', 'SYNTHETIC_SECRET')
    monkeypatch.setenv('GITHUB_TOKEN', 'SYNTHETIC_SECRET')
    monkeypatch.setenv('NODE_OPTIONS', '--this-must-not-reach-node')
    monkeypatch.setenv('PHIL_COPILOT_HOME', '/wrong-profile')
    return marker


def test_native_sdk_only_quota_and_credential_free_identity_methods(tmp_path, monkeypatch):
    marker = install_sdk(tmp_path, monkeypatch)
    result = c.native_quota()
    body = json.loads(result)
    assert marker.is_file()
    assert set(body) == {'quotaSnapshots', 'observedAt'}
    assert b'SYNTHETIC_SECRET' not in result
    assert b'example-user' not in result
    assert body['quotaSnapshots']['premium_interactions']['usedRequests'] == 10005


@pytest.mark.parametrize('options,stage', [
    ({'identity': 'other-user'}, 'identity'),
    ({'auth_type': 'env'}, 'identity'),
    ({'version': 'other'}, 'version'),
    ({'last': 'other-user'}, 'identity'),
    ({'failure': True}, 'quota'),
])
def test_wrong_identity_version_and_native_errors_fail_closed(tmp_path, monkeypatch, options, stage):
    marker = install_sdk(tmp_path, monkeypatch, **options)
    with pytest.raises(ValueError, match=f'native_copilot_{stage}_failed'):
        c.native_quota()
    if options.get('last') or options.get('failure'):
        assert marker.exists()
    else:
        assert not marker.exists()


def test_codex_observation_freshness_matches_human_table(store):
    from qman import codex_monitor as monitor
    from test_codex_monitor import sample, T as CODEX_T
    db, _ = store
    monitor.apply_read(db, sample('work'), bind=True, now=CODEX_T+1)
    result = consult_resources(db, provider='codex', profile='work', now=CODEX_T+2)
    assert all(w['observation_fresh'] for w in result['resources'][0]['windows'])
    assert all(line.rstrip().endswith('yes') for line in consultation_table(result).splitlines()
               if '300m' in line or '10080m' in line)
    old = consult_resources(db, provider='codex', profile='work', now=CODEX_T+301)
    assert all(not w['observation_fresh'] for w in old['resources'][0]['windows'])


@pytest.mark.parametrize('behavior', ['timeout', 'oversize'])
def test_native_process_bounds_and_cleanup(tmp_path, monkeypatch, behavior):
    import os
    import subprocess
    import sys
    install_sdk(tmp_path, monkeypatch)
    real_popen = subprocess.Popen
    started = []
    script = ('import time; time.sleep(30)' if behavior == 'timeout' else
              "import sys; sys.stdout.write('x'*131073); sys.stdout.flush(); import time; time.sleep(30)")
    def launch(argv, **kwargs):
        assert kwargs['stderr'] is subprocess.DEVNULL
        assert kwargs['stdin'] is subprocess.DEVNULL
        assert kwargs['start_new_session'] is True
        proc = real_popen([sys.executable, '-c', script], **kwargs)
        started.append(proc)
        return proc
    monkeypatch.setattr(c.subprocess, 'Popen', launch)
    monkeypatch.setattr(c, 'TIMEOUT', .2 if behavior == 'timeout' else 2)
    reason = 'timeout' if behavior == 'timeout' else 'response_too_large'
    with pytest.raises(ValueError, match='native_copilot_' + reason):
        c.native_quota()
    assert len(started) == 1 and started[0].poll() is not None
    assert started[0].stdout.closed


def test_configured_identity_overrides_ambient_native_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(c.Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('PATH', '/usr/bin:/bin')
    monkeypatch.setenv('COPILOT_HOME', '/wrong-profile')
    monkeypatch.setenv('QMAN_COPILOT_EXPECTED_LOGIN', 'other-user')
    monkeypatch.setenv('GH_TOKEN', 'SYNTHETIC_SECRET')
    env = c._environment(configuration().get("assistant", "copilot"))
    assert env['PATH'] == '/usr/bin:/bin'
    assert env['COPILOT_HOME'] == str(tmp_path / '.copilot-assistant')
    assert env['HOME'] == str(tmp_path)
    assert env['COPILOT_AUTO_UPDATE'] == 'false'
    assert env['QMAN_COPILOT_EXPECTED_LOGIN'] == 'example-user'
    assert 'GH_TOKEN' not in env
