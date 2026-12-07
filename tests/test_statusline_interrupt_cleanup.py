"""Original renderers retain output/exit while interruption reaps descendants."""
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import pytest
from qman.statusline_tee import run_tee


def test_interrupt_during_renderer_wait_cleans_owned_group(tmp_path):
    childfile=tmp_path/"renderer.pid"
    runner="""import io,sys
from qman.statusline_tee import run_tee
run_tee([sys.executable,'-c',"import os,sys,time;from pathlib import Path;Path(sys.argv[1]).write_text(str(os.getpid()));sys.stdin.buffer.read();time.sleep(30)",sys.argv[1]],io.BytesIO(b'{}'),sys.stdout.buffer,capture=lambda _:None)
"""
    proc=subprocess.Popen([sys.executable,"-c",runner,str(childfile)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    pid=None
    try:
        for _ in range(100):
            if childfile.exists(): break
            time.sleep(.01)
        assert childfile.exists()
        pid=int(childfile.read_text())
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=5)
        for _ in range(100):
            path=Path(f"/proc/{pid}/stat")
            if not path.exists() or path.read_text().split()[2]=="Z": break
            time.sleep(.01)
        else: pytest.fail("renderer survived wrapper interruption")
    finally:
        if proc.poll() is None: proc.kill();proc.wait()
        proc.stdout.close()
        if pid:
            try: os.kill(pid,9)
            except ProcessLookupError: pass


def test_original_renderer_output_and_exit_preserved(tmp_path):
    output=tmp_path/"out"
    captured=[]
    with output.open("wb") as handle:
        code=run_tee([sys.executable,"-c","import sys;sys.stdout.buffer.write(sys.stdin.buffer.read());sys.exit(7)"],io.BytesIO(b'exact payload'),handle,capture=captured.append)
    assert code == 7
    assert output.read_bytes() == b'exact payload'
    assert captured == []
