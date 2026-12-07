"""Read one configured Copilot profile through the matching local SDK.

No sessions, prompts, auth requests, token handling, billing calls or routing.
The installed, version-matched SDK owns its existing native authentication.
"""
import json
import os
import re
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import time

from .external_usage import MAX_BYTES, parse_copilot_sdk_quota
from .process_cleanup import stop_process_group
from .profiles import configuration, load_configuration, profile_path, use_configuration

VERSION = "1.0.103"
NATIVE_FLAGS = {
    '1.0.96': ['--no-custom-instructions','--disable-builtin-mcps','--no-remote-export','--no-auto-update'],
    '1.0.103': ['--no-custom-instructions','--disable-builtin-mcps','--disable-client-telemetry','--sync-session=off'],
    '1.0.105': ['--no-custom-instructions','--disable-builtin-mcps','--disable-client-telemetry','--sync-session=off'],
    '1.0.112': ['--no-custom-instructions','--disable-builtin-mcps','--disable-client-telemetry','--sync-session=off'],
    '1.0.114': ['--no-custom-instructions','--disable-builtin-mcps','--disable-client-telemetry','--sync-session=off'],
    '1.0.121': ['--no-custom-instructions','--disable-builtin-mcps','--disable-client-telemetry','--sync-session=off'],
}
TIMEOUT = 25
FAILURES = frozenset({
    "native_copilot_unavailable", "native_copilot_timeout",
    "native_copilot_response_too_large", "native_copilot_identity_auth_or_protocol_failure",
    "native_copilot_invalid_timestamp",
    *("native_copilot_" + stage + "_failed" for stage in
      ("startup", "version", "identity", "quota", "schema", "cleanup")),
})

# Use the installed SDK, never npm/npx or an SDK downloaded at collection time.
# auth.getStatus is credential-free. account.getCurrentAuth/getAllUsers can
# include credentials and are deliberately NOT called.
_PROGRAM = r'''
import { pathToFileURL } from 'node:url';
const sdk = await import(pathToFileURL(process.argv[1]).href);
const child = {path: process.argv[2], args: JSON.parse(process.argv[4])};
const baseDirectory = process.env.COPILOT_HOME;
const client = new sdk.CopilotClient(
  typeof sdk.RuntimeConnection.forSpawnedStdio === 'function' ? {
    mode: 'coding-agent',
    runtime: sdk.RuntimeConnection.forSpawnedStdio({
      ...child, baseDirectory, workingDirectory: '/tmp',
    }),
    observability: {logLevel: 'none'},
    github: {useLoggedInUser: true},
  } : {
    connection: sdk.RuntimeConnection.forStdio(child),
    baseDirectory, workingDirectory: '/tmp', logLevel: 'none', useLoggedInUser: true,
  }
);
const matches = a => a?.isAuthenticated === true && a.authType === 'user'
  && a.login?.toLowerCase() === process.env.QMAN_COPILOT_EXPECTED_LOGIN
  && ['github.com', 'https://github.com'].includes(a.host);
let result;
let stage = 'startup';
try {
  await client.start();
  stage = 'version';
  const version = await client.getStatus();
  if (!version?.version || version.version.match(/^\d+\.\d+\.\d+/)?.[0] !== process.argv[3])
    throw new Error('version');
  stage = 'identity';
  if (!matches(await client.getAuthStatus())) throw new Error('identity');
  const observedAt = Date.now() / 1000;
  stage = 'quota';
  const raw = await client.rpc.account.getQuota({});
  stage = 'identity';
  if (!matches(await client.getAuthStatus())) throw new Error('identity');
  stage = 'schema';
  if (!raw || typeof raw.quotaSnapshots !== 'object' || raw.quotaSnapshots === null
      || Array.isArray(raw.quotaSnapshots)) throw new Error('schema');
  const entries = Object.entries(raw.quotaSnapshots);
  if (!entries.length || entries.length > 32) throw new Error('schema');
  const quotaSnapshots = Object.create(null);
  for (const [category, row] of entries) {
    if (!/^[A-Za-z0-9_.:-]{1,100}$/.test(category) || !row || typeof row !== 'object')
      throw new Error('schema');
    const clean = {};
    for (const field of ['entitlementRequests', 'usedRequests', 'remainingPercentage',
                         'resetDate', 'isUnlimitedEntitlement']) {
      if (Object.hasOwn(row, field)) clean[field] = row[field];
    }
    quotaSnapshots[category] = clean;
  }
  result = {quotaSnapshots, observedAt};
} catch {
  result = {error: stage};
} finally {
  const errors = await client.stop();
  if (errors.length && !result?.error) result = {error: 'cleanup'};
}
// No raw errors, auth metadata, provider banners, or SDK messages reach stdout.
process.stdout.write(JSON.stringify(result) + '\n');
'''


def _environment(selected):
    env = {key: os.environ[key] for key in (
        "HOME", "PATH", "USER", "LANG", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR") if key in os.environ}
    # Exclude API tokens, profile overrides, and Node injection variables.
    env["HOME"] = str(Path.home())
    env["COPILOT_HOME"] = str(profile_path(selected.home or "~/.copilot"))
    env["QMAN_COPILOT_EXPECTED_LOGIN"] = selected.expected_login.casefold()
    env["COPILOT_AUTO_UPDATE"] = "false"
    return env


def _find_sdk(version=VERSION):
    # Exact configured CLI version, never lexical order or SDK fallback.
    if version not in NATIVE_FLAGS:raise ValueError('native_copilot_version_failed')
    return Path.home()/f'.cache/copilot/pkg/linux-x64/{version}/copilot-sdk/index.js'


def _capture(argv, environment, timeout, limit=MAX_BYTES):
    try:
        proc = subprocess.Popen(
            argv, env=environment, cwd="/tmp", stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        raise ValueError("native_copilot_startup_failed") from None
    try:
        deadline = time.monotonic() + timeout
        data = bytearray()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError("native_copilot_timeout")
                chunk = os.read(proc.stdout.fileno(), min(65536, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError("native_copilot_response_too_large")
        try:
            code = proc.wait(timeout=max(.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise ValueError("native_copilot_timeout") from None
        if code != 0:
            raise ValueError("native_copilot_identity_auth_or_protocol_failure")
        return bytes(data)
    finally:
        try:
            stop_process_group(proc)
        finally:
            proc.stdout.close()


def native_quota(timeout=None, *, profile=None):
    """One identity-guarded native runtime; exact SDK/CLI binding, no fallback."""
    timeout=TIMEOUT if timeout is None else timeout
    if (type(timeout) not in (int,float) or isinstance(timeout,bool)
            or not 0<timeout<=120 or timeout!=timeout):raise ValueError('native_copilot_unavailable')
    config = configuration()
    profiles = config.select("copilot")
    selected = profiles[0] if profile is None and len(profiles) == 1 else config.get(profile, "copilot")
    if selected is None or not selected.expected_login or not selected.executable:
        raise ValueError("profile_not_configured")
    deadline = time.monotonic() + timeout
    node = shutil.which("node")
    environment = _environment(selected)
    wrapper = profile_path(selected.executable)
    if node is None or not wrapper.is_file():raise ValueError('native_copilot_unavailable')
    version_output=_capture([str(wrapper),'--version'],environment,min(3,timeout),limit=4096)
    match=re.fullmatch(rb'GitHub Copilot CLI (\d+\.\d+\.\d+)\.?',version_output.splitlines()[0] if version_output else b'')
    if match is None:raise ValueError('native_copilot_version_failed')
    version = match[1].decode()
    default_sdk = _find_sdk(version)
    sdk = profile_path(selected.sdk) if selected.sdk else default_sdk
    if not sdk.is_file():raise ValueError('native_copilot_unavailable')
    remaining=deadline-time.monotonic()
    if remaining<=0:raise ValueError('native_copilot_timeout')
    data=_capture([node,'--max-old-space-size=128','--input-type=module','--eval',
        _PROGRAM,str(sdk),str(wrapper),version,json.dumps(NATIVE_FLAGS[version])],environment,remaining)
    try:body=json.loads(data)
    except (ValueError,UnicodeError,RecursionError):body=None
    if type(body) is dict and body.get('error') in ('startup','version','identity','quota','schema','cleanup'):
        raise ValueError('native_copilot_'+body['error']+'_failed')
    if type(body) is not dict:raise ValueError('native_copilot_schema_failed')
    try:parse_copilot_sdk_quota(data)
    except ValueError:raise ValueError('native_copilot_schema_failed') from None
    if (set(body)!={'quotaSnapshots','observedAt'} or type(body['observedAt']) not in (int,float)
            or not 0<=time.time()-body['observedAt']<300):raise ValueError('native_copilot_invalid_timestamp')
    return data


def main():
    try:
        with use_configuration(load_configuration()):
            data = native_quota()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Fixed message only; native errors may contain credential material.
        reason = str(error) if type(error) is ValueError and str(error) in FAILURES else "native_copilot_invalid_or_unavailable"
        print("Copilot quota unavailable: " + reason, file=sys.stderr)
        return 3
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
