"""Independent Work findings: descendant cleanup and persisted semantic checks."""
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from qman.cli import main
from qman.consult_view import consult_resources
from qman.external_usage import parse_copilot_sdk_quota, store_external
from qman.process_cleanup import stop_process_group
from qman.store import Store

T = 1792779000


@pytest.mark.skipif(not hasattr(os, 'fork'), reason='POSIX process groups required')
def test_cleanup_kills_sigterm_ignoring_descendant_after_leader_exits():
    script = '''import os,signal,sys,time
r,w=os.pipe()
pid=os.fork()
if pid == 0:
    os.close(r)
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    os.close(1);os.close(2)
    os.write(w,b'ready');os.close(w)
    time.sleep(60)
    os._exit(0)
os.close(w)
os.read(r,5);os.close(r)
print(pid,flush=True)
'''
    proc = subprocess.Popen([sys.executable, '-c', script], stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    try:
        child = int(proc.stdout.readline())
        proc.wait(timeout=3)  # leader exited; descendant still ignores SIGTERM
        os.kill(child, 0)
        stop_process_group(proc)
        # SIGKILL is asynchronous; an orphan zombie is dead, not executing.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = Path(f'/proc/{child}/stat')
            if not status.exists() or status.read_text().split()[2] == 'Z':
                break
            time.sleep(.01)
        else:
            pytest.fail('live descendant survived process-group cleanup')
    finally:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError: pass
        proc.stdout.close()
        proc.wait(timeout=2)


@pytest.mark.parametrize('patch', [
    {'remaining_percent': 900},
    {'remaining_units': -1},
    {'used_units': 999},
    {'unlimited': True},
    {'resets_at': 'not-a-date'},
    {'private_token': 'SYNTHETIC_SECRET'},
])
def test_rechecks_checksum_consistent_persisted_windows(tmp_path, capsys, patch):
    path = tmp_path / 'quota.db'
    db = Store(path); db.migrate()
    try:
        windows = parse_copilot_sdk_quota(json.dumps({'quotaSnapshots': {
            'premium_interactions': {'entitlementRequests': 300, 'usedRequests': 150,
                                     'remainingPercentage': 50}}}))
        store_external(db, provider='copilot', profile='assistant',
                       source='copilot_sdk_account_quota', windows=windows, billing=None, now=T)
        raw = json.loads(db.db.execute('SELECT payload FROM external_usage').fetchone()[0])
        raw['windows'][0].update(patch)
        encoded = json.dumps(raw, sort_keys=True, separators=(',', ':'))
        db.db.execute('UPDATE external_usage SET payload=?,checksum=?',
                      (encoded, sha256(encoded.encode()).hexdigest()))
        before = '\n'.join(db.db.iterdump())
        with pytest.raises(ValueError, match='invalid persisted'):
            consult_resources(db, provider='copilot', now=T+1)
        assert main(['--db', str(path), 'audit', '--provider', 'copilot']) == 2
        output = capsys.readouterr()
        assert 'SYNTHETIC_SECRET' not in output.out+output.err
        assert '\n'.join(db.db.iterdump()) == before
    finally:
        db.close()


@pytest.mark.parametrize('field,value', [
    ('stale_after', -1), ('stale_after', 3601), ('observed_at', 1e100),
    ('source', 'github_user_ai_credit_usage'), ('billing', {}), ('windows', None),
])
def test_persisted_envelope_source_timing_and_billing_are_validated(tmp_path, field, value):
    db = Store(tmp_path / 'quota.db'); db.migrate()
    try:
        windows = parse_copilot_sdk_quota(json.dumps({'quotaSnapshots': {
            'chat': {'entitlementRequests': -1, 'usedRequests': 5, 'remainingPercentage': 100}}}))
        store_external(db, provider='copilot', profile='assistant',
                       source='copilot_sdk_account_quota', windows=windows, billing=None, now=T)
        raw = json.loads(db.db.execute('SELECT payload FROM external_usage').fetchone()[0])
        raw[field] = value
        encoded = json.dumps(raw, sort_keys=True, separators=(',', ':'))
        # Keep row metadata consistent too: validate semantics, not only envelope equality.
        db.db.execute('UPDATE external_usage SET payload=?,checksum=?,source=?,observed_at=?,stale_after=?',
                      (encoded, sha256(encoded.encode()).hexdigest(), raw['source'],
                       raw['observed_at'], raw['stale_after']))
        with pytest.raises(ValueError, match='invalid persisted'):
            consult_resources(db, provider='copilot', now=T+1)
    finally:
        db.close()


def test_quota_free_native_callback_keeps_measurement_stale_and_renderer_unchanged(tmp_path):
    import io
    from qman.statusline_tee import capture_payload, run_tee
    from qman.external_usage import parse_statusline
    path = tmp_path / 'quota.db'
    db = Store(path); db.migrate()
    try:
        windows = parse_statusline('claude', json.dumps({'rate_limits': {
            'five_hour': {'used_percentage': 68}, 'seven_day': {'used_percentage': 21}}}))
        store_external(db, provider='claude', profile='writer', source='claude_statusline',
                       windows=windows, billing=None, now=T)
        before = '\n'.join(db.db.iterdump())
        # Mirrors the diagnosed live condition: callback succeeds, quota object absent.
        payload = b'{"session_id":"SYNTHETIC_PRIVATE_SESSION","model":{"id":"native"}}'
        import tempfile
        with tempfile.TemporaryFile() as output:
            code = run_tee([sys.executable, '-c',
                            "import sys; sys.stdin.buffer.read(); print('original display',end='')"],
                           io.BytesIO(payload), output,
                           capture=lambda raw: capture_payload(raw, provider='claude',
                                                               profile='writer', db=str(path)))
            output.seek(0)
            assert code == 0 and output.read() == b'original display'
        assert '\n'.join(db.db.iterdump()) == before
        view = consult_resources(db, provider='claude', profile='writer', now=T+301)['resources'][0]
        assert all(not w['observation_fresh'] and w['remaining_percent_current'] is None
                   for w in view['windows'])
        assert b'SYNTHETIC_PRIVATE_SESSION' not in path.read_bytes()
    finally:
        db.close()
