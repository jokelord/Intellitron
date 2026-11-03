import os
import select
import signal
import subprocess
import sys
import time
from uuid import uuid4
import pytest
from backend.security.process_ownership import ProcessOwnership,OWNER_ENV


def test_token_cleanup_leaves_unrelated_process_alive():
    owner=ProcessOwnership()
    owned=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],env={**os.environ,OWNER_ENV:owner.token},start_new_session=True)
    other=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],start_new_session=True)
    try:
        assert owner.cleanup(time.monotonic()+1)
        owned.wait(timeout=1)
        assert other.poll() is None
    finally:
        owned.kill() if owned.poll() is None else None
        other.kill();other.wait()


def test_cleanup_failure_retains_tracked_descriptor(monkeypatch):
    owner=ProcessOwnership()
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],env={**os.environ,OWNER_ENV:owner.token},start_new_session=True)
    try:
        owner._sweep()
        assert child.pid in owner._tracked
        monkeypatch.setattr(signal,'pidfd_send_signal',lambda *args: (_ for _ in ()).throw(PermissionError()))
        assert not owner.cleanup(time.monotonic()+.05)
        assert child.pid in owner._tracked and child.poll() is None
    finally:
        child.kill();child.wait()
        for fd in owner._tracked.values(): os.close(fd)


def test_pid_identity_mismatch_never_signals_an_unrelated_process(monkeypatch):
    owner=ProcessOwnership()
    child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'],env={**os.environ,OWNER_ENV:owner.token},start_new_session=True)
    original=os.pidfd_open
    monkeypatch.setattr(os,'pidfd_open',lambda pid: original(os.getpid()))
    try:
        assert not owner.cleanup(time.monotonic()+.03)
        assert child.poll() is None
    finally: child.kill();child.wait()


def _stdio_handle(tmp_path, program):
    from backend.security.environment_builder import ArgvExecutionPlan
    from backend.security.process_supervisor import ProcessSupervisor
    supervisor = ProcessSupervisor(max_output_bytes=10000, termination_grace_seconds=.05)
    plan = ArgvExecutionPlan((sys.executable, '-c', program), dict(os.environ), str(tmp_path))
    return supervisor, supervisor.start_stdio(plan, owner_session_id='test', max_stderr_bytes=10000)


def test_reaped_stdio_root_never_signals_numeric_group(tmp_path, monkeypatch):
    supervisor, handle = _stdio_handle(tmp_path, 'pass')
    handle.process.wait(timeout=2)
    signals=[]
    original=os.killpg
    monkeypatch.setattr(os, 'killpg', lambda pid, sig: signals.append((pid, sig)))
    try:
        assert not handle.close(time.monotonic()+1)
        assert not signals
        assert not handle.close(time.monotonic()+1)
        assert not signals
    finally:
        monkeypatch.setattr(os, 'killpg', original)


def test_exited_unreaped_stdio_leader_pins_group_for_untokened_child(tmp_path):
    program = '''import os,sys,time\npid=os.fork()\nif pid == 0:\n env=dict(os.environ); env.pop("LLM_MCP_OWNER_TOKEN",None); os.execve(sys.executable,[sys.executable,"-c","import time; time.sleep(30)"],env)\nprint(pid,flush=True)\n'''
    supervisor, handle = _stdio_handle(tmp_path, program)
    pid=int(handle.process.stdout.readline())
    fd=os.pidfd_open(pid)
    try:
        until=time.monotonic()+2
        while time.monotonic()<until:
            if os.waitid(os.P_PID,handle.process.pid,os.WEXITED|os.WNOHANG|os.WNOWAIT) is not None: break
            time.sleep(.01)
        assert handle.close(time.monotonic()+2)
        assert select.select([fd],[],[],1)[0]
        assert handle.close(time.monotonic()+1)
    finally:
        if not select.select([fd],[],[],0)[0]: signal.pidfd_send_signal(fd,signal.SIGKILL)
        os.close(fd)


def test_failed_stdio_cleanup_keeps_leader_pinned_for_retry(tmp_path, monkeypatch):
    supervisor, handle = _stdio_handle(tmp_path, 'import time; time.sleep(30)')
    original=handle.ownership.cleanup
    attempts=[]
    def fail_once(deadline):
        attempts.append(1)
        return False if len(attempts)==1 else original(deadline)
    monkeypatch.setattr(handle.ownership,'cleanup',fail_once)
    try:
        assert not handle.close(time.monotonic()+1)
        assert handle.process.returncode is None
        assert os.waitid(os.P_PID,handle.process.pid,os.WEXITED|os.WNOHANG|os.WNOWAIT) is not None
        assert handle.close(time.monotonic()+2)
        assert len(attempts)==2
        assert handle.close(time.monotonic()+1)
    finally:
        if handle.process.returncode is None:
            handle.process.kill()
            handle.process.wait(timeout=2)
