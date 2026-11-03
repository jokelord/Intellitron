"""Private-token ownership of trusted Linux subprocess trees, including setsid children.

This is lifecycle ownership, not an operating-system security sandbox. A server
which removes its token and escapes its process group is outside the contract.
"""
from __future__ import annotations
import os
import select
import signal
import time
import uuid

OWNER_ENV='LLM_MCP_OWNER_TOKEN'


class ProcessOwnership:
    def __init__(self):
        self.token=uuid.uuid4().hex+uuid.uuid4().hex
        self._tracked={}

    @staticmethod
    def check_support():
        if not hasattr(os,'pidfd_open') or not hasattr(signal,'pidfd_send_signal'):
            raise RuntimeError('mcp_server_unavailable: Linux pidfd is required')
        fd=os.pidfd_open(os.getpid())
        try:
            with open('/proc/self/environ','rb') as source: source.read(1)
            with open(f'/proc/self/fdinfo/{fd}') as source: source.read()
        finally: os.close(fd)

    def _sweep(self):
        expected=f'{OWNER_ENV}={self.token}'.encode()
        unresolved=False
        with os.scandir('/proc') as entries:
            for entry in entries:
                if not entry.name.isdigit(): continue
                fd=None
                try:
                    if entry.stat().st_uid!=os.getuid(): continue
                    pid=int(entry.name)
                    if pid in self._tracked: continue
                    fd=os.pidfd_open(pid)
                    with open(f'{entry.path}/environ','rb') as source:
                        if expected not in source.read(1048576).split(b'\0'): continue
                    with open(f'/proc/self/fdinfo/{fd}') as source:
                        lines=source.read().splitlines()
                    if not any(line.startswith('Pid:') and line.split()[1]==entry.name for line in lines):
                        unresolved=True
                        continue
                    self._tracked[pid]=fd;fd=None
                except (ProcessLookupError,FileNotFoundError): pass
                except PermissionError:
                    # Unrelated same-UID processes can be nondumpable; known
                    # owners are tracked by pidfd before losing /proc access.
                    continue
                finally:
                    if fd is not None: os.close(fd)
        return not unresolved

    def cleanup(self,deadline):
        """Return False while retaining descriptors if cleanup is unconfirmed."""
        try:
            stable=0
            while time.monotonic()<deadline:
                verified=self._sweep()
                for pid,fd in list(self._tracked.items()):
                    if select.select([fd],[],[],0)[0]:
                        os.close(fd);del self._tracked[pid]
                    else:
                        try: signal.pidfd_send_signal(fd,signal.SIGKILL)
                        except ProcessLookupError: pass
                if not self._tracked and verified:
                    stable+=1
                    if stable>=2: return True
                else: stable=0
                time.sleep(min(.01,max(0,deadline-time.monotonic())))
            return False
        except OSError:
            return False
