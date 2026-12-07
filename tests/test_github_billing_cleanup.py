"""Offline regression for owned billing subprocess descendants."""
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest
from qman import github_billing


@pytest.mark.parametrize("leader_exits", [False, True])
def test_billing_timeout_cleans_owned_descendants(tmp_path, monkeypatch, leader_exits):
    pidfile=tmp_path/"child.pid"
    original=subprocess.Popen
    children=[]
    script="""import signal,subprocess,sys,time
from pathlib import Path
p=subprocess.Popen([sys.executable,'-c','import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(30)'])
Path(sys.argv[1]).write_text(str(p.pid))
if sys.argv[2]=='wait': time.sleep(30)
"""
    def fake(argv, **kwargs):
        assert kwargs["start_new_session"] is True
        proc=original([sys.executable,"-c",script,str(pidfile),"exit" if leader_exits else "wait"],**kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(github_billing.subprocess,"Popen",fake)
    started=time.monotonic()
    try:
        result=github_billing.collect_copilot_org(None,org="fixture",profile="assistant",year=2026,month=10,now=1000,timeout=1)
        assert result["reason"] == "github_cli_timeout_or_transport"
        assert time.monotonic()-started < 5
        pid=int(pidfile.read_text())
        for _ in range(50):
            path=Path(f"/proc/{pid}/stat")
            if not path.exists() or path.read_text().split()[2] == "Z": break
            time.sleep(.01)
        else: pytest.fail("billing descendant survived collector cleanup")
        assert children[0].poll() is not None
        assert children[0].stdout.closed
    finally:
        if pidfile.exists():
            try: os.kill(int(pidfile.read_text()),9)
            except ProcessLookupError: pass
