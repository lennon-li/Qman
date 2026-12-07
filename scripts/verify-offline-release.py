#!/usr/bin/env python3
"""Offline acceptance walkthrough against the package installed beside this Python."""
import hashlib,json,subprocess,tempfile,time,sys
from pathlib import Path
exe=Path(sys.executable).with_name("qman")
with tempfile.TemporaryDirectory(prefix='qman-release-smoke-') as tmp:
 db=Path(tmp)/'qman.db'
 config=Path(tmp)/'profiles.toml'
 config.write_text('[[profiles]]\nid = "example-codex"\nprovider = "codex"\n')
 def run(*args,stdin=None,code=0):
  proc=subprocess.run([str(exe),'--config',str(config),'--db',str(db),*args],input=stdin,text=True,capture_output=True,timeout=15,cwd=tmp)
  assert proc.returncode==code,(args,proc.returncode,proc.stdout,proc.stderr)
  assert not proc.stderr,(args,proc.stderr)
  return proc.stdout
 assert json.loads(run('init'))['initialized']
 assert db.stat().st_mode & 0o777 == 0o600
 now=time.time()
 native=json.dumps({'session_id':'private-smoke-marker', 'rate_limits':{
  'five_hour':{'used_percentage':36,'resets_at':now+7200},
  'seven_day':{'used_percentage':75,'resets_at':now+604800}}})
 run('capture','--provider','claude','--profile','writer',stdin=native)
 assert b'private-smoke-marker' not in db.read_bytes()
 before=hashlib.sha256(db.read_bytes()).hexdigest()
 report=json.loads(run('consult','--provider','claude','--profile','writer'))
 assert report['execution_authorized'] is False and report['dispatch_enabled'] is False
 windows=report['resources'][0]['windows']
 assert [w['remaining_percent_at_observation'] for w in windows]==[64,25]
 assert all(w['remaining_percent_current'] is None for w in windows)
 assert 'Qman' in run('audit')
 run('sources')
 assert hashlib.sha256(db.read_bytes()).hexdigest()==before
 result=json.loads(run('consult','--live','--provider','codex','--profile','example-codex'))
 assert result['agents'][0]['reason']=='managed_refresh_consent_required'
 assert result['execution_authorized'] is False
 assert json.loads(run('consult','--live','--profile','../../invalid',code=2))['error']=='invalid_live_scope'
 run('models','--no-db','--provider','openai')
print('PASS: isolated wheel install, 0600 state, native-format ingestion, redaction, consultation JSON/table, readonly DB integrity, source diagnostics, consent gate, invalid-scope JSON and catalog provider CLI')
