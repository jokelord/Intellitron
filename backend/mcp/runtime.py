"""Application-owned MCP actors, isolated by exact context identity.

Only worker threads call invoke(). Public async lifecycle methods bridge to one
persistent runtime loop; SDK owner tasks never migrate across asyncio loops.
"""
from __future__ import annotations
import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
import logging
import re
import threading
import time
from backend.security.environment_builder import (
    _SECRET_ENVIRONMENT_NAME,
    _SENSITIVE_ENVIRONMENT_PREFIXES,
)
from .catalog import validate_instance
from .contracts import (MCPServerCatalog,MCPServerDescription,MCPInvocationBinding,
    MCPToolInvocationResult,CancellationReceipt,CleanupReceipt)
from .transport import MCPConnection,MCPTransportError

logger = logging.getLogger(__name__)
_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')
_CONTROL_CHAR_RE = re.compile(r'[\x00-\x1f\x7f]+')
_MAX_DISCOVERY_STDERR_CHARS = 512


def _format_stderr_snippet(
    connection: MCPConnection,
    cfg=None,
    limit: int = _MAX_DISCOVERY_STDERR_CHARS,
) -> str:
    handle = getattr(connection, 'handle', None)
    raw = getattr(handle, 'stderr', None)
    if not raw:
        return ''
    if isinstance(raw, (bytes, bytearray, memoryview)):
        text = bytes(raw).decode('utf-8', errors='replace')
    else:
        text = str(raw)
    text = _ANSI_ESCAPE_RE.sub('', text)
    text = _CONTROL_CHAR_RE.sub(' ', text)
    sanitized = ' '.join(text.split())
    env_map = getattr(cfg, 'env', None)
    if env_map:
        for key, value in env_map.items():
            if (
                isinstance(key, str)
                and isinstance(value, str)
                and value
                and (
                    _SECRET_ENVIRONMENT_NAME.search(key)
                    or key.upper().startswith(_SENSITIVE_ENVIRONMENT_PREFIXES)
                )
            ):
                sanitized = sanitized.replace(value, '[REDACTED]')
    if len(sanitized) > limit:
        return sanitized[:limit - 3] + '...'
    return sanitized


@dataclass
class _Slot:
    identity: object
    server_name: str
    connection: MCPConnection
    state: str = 'starting'
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class _Invocation:
    binding: MCPInvocationBinding
    abort: threading.Event = field(default_factory=threading.Event)
    wake: asyncio.Event | None = None
    request_id: object = None
    sent: bool = False
    task: asyncio.Task | None = None
    future: Future | None = None


def _failure(code,status='failed',content=(),structured=None,error=None):
    return MCPToolInvocationResult(status,content,structured,True,code,error or code)


class MCPRuntime:
    def __init__(self,config,command_runtime_config,*,project_root=None):
        self.config=config
        self.command_runtime_config=command_runtime_config
        self.project_root=project_root
        self.catalog=MCPServerCatalog()
        self.connections={}
        self._discovery_owners=[]
        self._lock=threading.RLock()
        self._pending={}
        self._context_closures=set()
        # Tombstones live on the exact context, so retired contexts can be
        # collected without allowing late calls or id reuse to regain access.
        self._identity_key=object()
        self._sealed=False
        self._loop=None
        self.thread=None
        self._started=False
        self._start_lock=None
        self._shutdown_receipt=None
        self._shutdown_future=None

    def _ensure_loop(self):
        with self._lock:
            if self._loop is not None: return
            if self._sealed: raise RuntimeError('MCP runtime is shut down')
            ready=threading.Event()
            def run():
                self._loop=asyncio.new_event_loop()
                asyncio.set_event_loop(self._loop)
                ready.set()
                self._loop.run_forever()
                self._loop.close()
            self.thread=threading.Thread(target=run,name='mcp-runtime',daemon=True)
            self.thread.start()
            ready.wait()

    async def start(self):
        if not self.config.servers:
            self._started=True
            return self.catalog
        self._ensure_loop()
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._start(),self._loop))

    async def _start(self):
        if self._start_lock is None: self._start_lock=asyncio.Lock()
        async with self._start_lock:
            if self._started: return self.catalog
            servers=[]
            for cfg in self.config.servers:
                connection=MCPConnection(cfg,self.command_runtime_config,object())
                self._discovery_owners.append(connection)
                try:
                    desc=await connection.start()
                    if not await connection.close(): raise MCPTransportError('mcp_server_unavailable')
                    self._discovery_owners.remove(connection)
                except Exception as exc:
                    clean=await connection.close()
                    if clean: self._discovery_owners.remove(connection)
                    code=getattr(exc,'code','mcp_server_unavailable')
                    stderr_snippet=_format_stderr_snippet(connection, cfg)
                    if stderr_snippet:
                        logger.warning(
                            "MCP startup discovery failed for server %r (code=%s, error=%s: %s); stderr=%r",
                            cfg.name, code, type(exc).__name__, str(exc), stderr_snippet,
                        )
                    else:
                        logger.warning(
                            "MCP startup discovery failed for server %r (code=%s, error=%s: %s)",
                            cfg.name, code, type(exc).__name__, str(exc),
                        )
                    desc=MCPServerDescription(cfg.name,False,'',(),code,'MCP discovery failed',cfg.launch_fingerprint)
                servers.append(desc)
            associations={cfg.name:cfg.skills for cfg in self.config.servers}
            self.catalog=MCPServerCatalog(tuple(replace(server,skills=associations[server.name]) for server in servers))
            self._started=True
            return self.catalog

    def _validate_binding(self,binding,name,arguments):
        from backend.security.capabilities import require_capability
        if not isinstance(binding,MCPInvocationBinding): raise ValueError('binding missing')
        cap=require_capability(binding.capability,'session',binding.session_id)
        identity=binding.session_identity
        if identity is None or getattr(identity,'session_id',None)!=binding.session_id or getattr(identity,'capability',None) is not cap:
            raise ValueError('owner mismatch')
        if binding.profile_name not in ('basic_agent','manager_agent') or getattr(identity,'current_agent_name',None)!=binding.profile_name:
            raise ValueError('profile mismatch')
        if not binding.run_scope_id or not binding.call_id or binding.registration_token is None: raise ValueError('binding missing')
        desc=self.catalog.get_server(binding.server_name)
        if desc is None or not desc.available or desc.revision!=binding.catalog_revision: raise ValueError('catalog mismatch')
        expected=next(g for g in self.catalog.grants_for_servers((desc.name,)))
        if expected not in cap.mcp_server_grants: raise ValueError('grant missing')
        snapshot=getattr(identity,'tool_configuration_snapshot',None)
        if snapshot is None or expected not in snapshot.mcp_grants_for_profile(binding.profile_name): raise ValueError('profile grant missing')
        tool=next((t for t in desc.tools if t.name==name),None)
        if tool is None: raise ValueError('tool unknown')
        if not isinstance(arguments,dict): raise ValueError('arguments must be an object')
        return tool

    def invoke(self,binding,original_name,arguments):
        try: tool=self._validate_binding(binding,original_name,arguments)
        except Exception: return _failure('mcp_capability_denied')
        try: validate_instance(tool.input_schema,arguments)
        except ValueError as exc: return _failure('mcp_protocol_error',error=str(exc))
        with self._lock:
            state=self._identity_state(binding.session_identity)
            if not self._started or self._sealed or state['closing']:
                return _failure('mcp_state_lost')
            if binding.run_scope_id in state['aborted']:
                return _failure('mcp_aborted','aborted')
            token=id(binding.registration_token)
            if token in self._pending: return _failure('mcp_protocol_error',error='duplicate invocation token')
            invocation=_Invocation(binding)
            self._pending[token]=invocation
            if threading.current_thread() is self.thread:
                self._pending.pop(token)
                return _failure('mcp_protocol_error',error='invoke requires an Agent worker thread')
            coroutine=self._invoke(invocation,tool,arguments)
            try:
                invocation.future=asyncio.run_coroutine_threadsafe(coroutine,self._loop)
            except Exception:
                coroutine.close()
                self._pending.pop(token)
                return _failure('mcp_protocol_error')
        try:
            return invocation.future.result()
        except Exception:
            return _failure('mcp_protocol_error')
        finally:
            with self._lock:
                if self._pending.get(token) is invocation: self._pending.pop(token)

    def cancel_scopes(self,session_identity,run_scope_ids):
        scopes=set(run_scope_ids)
        with self._lock:
            self._identity_state(session_identity)['aborted'].update(scopes)
            pending=[]
            for invocation in self._pending.values():
                b=invocation.binding
                if b.session_identity is session_identity and b.run_scope_id in scopes:
                    invocation.abort.set();pending.append(b.call_id)
                    if invocation.wake is not None and self._loop is not None:
                        self._loop.call_soon_threadsafe(invocation.wake.set)
        return CancellationReceipt(pending=tuple(pending))

    def _identity_state(self,identity):
        states=getattr(identity,'_mcp_runtime_states',None)
        if states is None:
            states={}
            setattr(identity,'_mcp_runtime_states',states)
        return states.setdefault(self._identity_key,{'closing':False,'aborted':set()})

    async def _wait(self,task,invocation,deadline):
        """Race a *shielded, owner-held* SDK operation against host controls."""
        abort=asyncio.create_task(invocation.wake.wait())
        try:
            done,_=await asyncio.wait((task,abort),timeout=max(0,deadline-time.monotonic()),return_when=asyncio.FIRST_COMPLETED)
            if invocation.abort.is_set(): return 'aborted'
            if task in done: return 'completed'
            return 'timeout'
        finally:
            abort.cancel()
            await asyncio.gather(abort,return_exceptions=True)

    async def _invoke(self,invocation,tool,arguments):
        invocation.task=asyncio.current_task()
        b=invocation.binding
        cfg=next(c for c in self.config.servers if c.name==b.server_name)
        deadline=time.monotonic()+cfg.tool_timeout_seconds
        invocation.wake=asyncio.Event()
        if invocation.abort.is_set(): invocation.wake.set()
        key=(id(b.session_identity),b.server_name)
        slot=self.connections.get(key)
        if slot is None:
            connection=MCPConnection(cfg,self.command_runtime_config,b.session_identity)
            slot=_Slot(b.session_identity,b.server_name,connection)
            self.connections[key]=slot
        if slot.identity is not b.session_identity: return _failure('mcp_capability_denied')
        if slot.state in ('lost','closed'): return _failure('mcp_state_lost')
        if slot.state=='catalog_changed': return _failure('mcp_catalog_changed')
        # One connection has one wire business call. Harness rejects same-server
        # batches before execution; this lock also protects independent callers.
        acquire=asyncio.create_task(slot.lock.acquire())
        outcome=await self._wait(acquire,invocation,deadline)
        if outcome!='completed':
            acquire.cancel();await asyncio.gather(acquire,return_exceptions=True)
            if not acquire.cancelled() and acquire.exception() is None and acquire.result():
                slot.lock.release()
            return _failure('mcp_aborted' if outcome=='aborted' else 'mcp_timeout',outcome)
        try:
            return await self._invoke_locked(slot,invocation,tool,arguments,deadline)
        finally: slot.lock.release()

    async def _invoke_locked(self,slot,invocation,tool,arguments,deadline):
        connection=slot.connection;b=invocation.binding;cfg=connection.config
        if slot.state in ('lost','closed'): return _failure('mcp_state_lost')
        if slot.state=='catalog_changed': return _failure('mcp_catalog_changed')
        if invocation.abort.is_set(): return _failure('mcp_aborted','aborted')
        try:
            startup=asyncio.create_task(connection.start())
            outcome=await self._wait(startup,invocation,deadline)
            if outcome!='completed':
                startup.cancel();await asyncio.gather(startup,return_exceptions=True)
                slot.state='lost'
                await connection.close(time.monotonic()+cfg.shutdown_timeout_seconds)
                return _failure('mcp_aborted' if outcome=='aborted' else 'mcp_timeout',outcome)
            desc=await startup
            if desc.revision!=b.catalog_revision:
                slot.state='catalog_changed'
                await connection.close()
                return _failure('mcp_catalog_changed')
            slot.state='ready'
            if connection.closed: slot.state='lost';return _failure('mcp_state_lost')
            while connection.catalog_dirty:
                generation=connection.catalog_generation
                check=asyncio.create_task(connection.list_catalog())
                outcome=await self._wait(check,invocation,deadline)
                if outcome!='completed':
                    check.cancel();await asyncio.gather(check,return_exceptions=True)
                    slot.state='lost';await connection.close()
                    return _failure('mcp_aborted' if outcome=='aborted' else 'mcp_timeout',outcome)
                if (await check).revision!=b.catalog_revision:
                    slot.state='catalog_changed';await connection.close();return _failure('mcp_catalog_changed')
                connection.catalog_checked_generation=generation
            def gate(request_id):
                invocation.request_id=request_id
                if invocation.abort.is_set(): return False
                invocation.sent=True
                return True
            request=asyncio.create_task(connection.call(tool.name,arguments,gate),name='mcp-sdk-request-owner')
            outcome=await self._wait(request,invocation,deadline)
            if outcome!='completed':
                terminal=None
                cancel_deadline=time.monotonic()+cfg.cancel_grace_seconds
                if invocation.sent:
                    try:
                        await asyncio.wait_for(connection.cancel(invocation.request_id),max(0,cancel_deadline-time.monotonic()))
                        done,_=await asyncio.wait((request,),timeout=max(0,cancel_deadline-time.monotonic()))
                        if request not in done: raise TimeoutError()
                        terminal=request.result() # A real terminal response proves wire completion.
                    except Exception:
                        slot.state='lost'
                        await connection.close(time.monotonic()+cfg.shutdown_timeout_seconds)
                else:
                    request.cancel()
                if not request.done(): request.cancel()
                await asyncio.gather(request,return_exceptions=True)
                raw=terminal.model_dump(mode='json',by_alias=True,exclude_none=True) if terminal is not None else {}
                return _failure('mcp_aborted' if outcome=='aborted' else 'mcp_timeout',outcome,content=tuple(raw.get('content',())),structured=raw.get('structuredContent'),error=('mcp_state_lost' if slot.state=='lost' else None))
            result=await request
            raw=result.model_dump(mode='json',by_alias=True,exclude_none=True)
            content=tuple(raw.get('content',()))
            structured=raw.get('structuredContent')
            if result.isError: return _failure('mcp_tool_failed',content=content,structured=structured)
            unsupported=any(block.get('type') not in ('text','resource_link') and not (block.get('type')=='resource' and 'text' in block.get('resource',{})) for block in content)
            if unsupported: return _failure('mcp_unsupported_content',content=content,structured=structured)
            if tool.output_schema is not None:
                if structured is None: return _failure('mcp_protocol_error',content=content,error='Missing structuredContent required by outputSchema')
                try: validate_instance(tool.output_schema,structured)
                except ValueError as exc: return _failure('mcp_protocol_error',content=content,structured=structured,error=str(exc))
            return MCPToolInvocationResult('completed',content,structured)
        except Exception as exc:
            slot.state='lost'
            await connection.close(time.monotonic()+cfg.shutdown_timeout_seconds)
            return _failure(getattr(connection.failure or exc,'code','mcp_protocol_error'))

    async def close_context(self,session_identity,deadline=None):
        with self._lock:
            self._identity_state(session_identity)['closing']=True
            scopes={i.binding.run_scope_id for i in self._pending.values() if i.binding.session_identity is session_identity}
            self.cancel_scopes(session_identity,scopes)
            if self._loop is None: return CleanupReceipt()
            if self._sealed:
                return CleanupReceipt() if self._shutdown_receipt is not None and self._shutdown_receipt.ok else CleanupReceipt(failed=('runtime_shutdown',))
            future=asyncio.run_coroutine_threadsafe(self._close_context(session_identity,deadline),self._loop)
            self._context_closures.add(future)
            future.add_done_callback(self._retire_context_closure)
        return await asyncio.shield(asyncio.wrap_future(future))

    def _retire_context_closure(self,future):
        with self._lock:
            self._context_closures.discard(future)

    async def _close_context(self,identity,deadline):
        # Invocation owners drain their cancellation grace before idle close.
        with self._lock:
            tasks=[i.task for i in self._pending.values() if i.binding.session_identity is identity and i.task is not None and not i.task.done()]
        if tasks:
            budget=max((c.cancel_grace_seconds+c.shutdown_timeout_seconds for c in self.config.servers),default=1)
            remaining=max(0,deadline-time.monotonic()) if deadline is not None else budget
            await asyncio.wait(tasks,timeout=remaining)
        entries=[(key,s) for key,s in self.connections.items() if s.identity is identity]
        results=await asyncio.gather(*(s.connection.close(deadline) for _,s in entries))
        completed=[];failed=[]
        for (key,slot),clean in zip(entries,results):
            if clean:
                slot.state='closed';self.connections.pop(key,None);completed.append(slot.server_name)
            else: failed.append(slot.server_name)
        return CleanupReceipt(tuple(completed),failed=tuple(failed))

    async def shutdown(self,deadline=None):
        with self._lock:
            if self._shutdown_receipt is not None and self._shutdown_receipt.ok:
                return self._shutdown_receipt
            self._sealed=True
            owners={id(i.binding.session_identity):i.binding.session_identity for i in self._pending.values()}
            for identity in owners.values():
                scopes={i.binding.run_scope_id for i in self._pending.values() if i.binding.session_identity is identity}
                self.cancel_scopes(identity,scopes)
            if self._loop is None:
                self._shutdown_receipt=CleanupReceipt()
                return self._shutdown_receipt
            if self._shutdown_future is None:
                self._shutdown_future=asyncio.run_coroutine_threadsafe(self._shutdown(deadline),self._loop)
                self._shutdown_future.add_done_callback(self._finish_shutdown)
            future=self._shutdown_future
        receipt=await asyncio.shield(asyncio.wrap_future(future))
        if receipt.ok:
            await asyncio.to_thread(self.thread.join,1)
        return receipt

    def _finish_shutdown(self,future):
        try:
            receipt=future.result()
        except BaseException:
            receipt=None
        with self._lock:
            if receipt is not None:
                self._shutdown_receipt=receipt
            if receipt is None or not receipt.ok:
                if self._shutdown_future is future: self._shutdown_future=None
                return
            self._loop.call_soon_threadsafe(self._loop.stop)

    async def _shutdown(self,deadline):
        with self._lock:
            futures=[i.future for i in self._pending.values() if i.future is not None and not i.future.done()]
            futures.extend(f for f in self._context_closures if not f.done())
        if futures:
            budget=max((c.cancel_grace_seconds+c.shutdown_timeout_seconds for c in self.config.servers),default=1)
            remaining=max(0,deadline-time.monotonic()) if deadline is not None else budget
            _,pending=await asyncio.wait([asyncio.wrap_future(f) for f in futures],timeout=remaining)
            if pending:
                return CleanupReceipt(failed=('active_invocations',))
        identities={id(s.identity):s.identity for s in self.connections.values()}
        receipts=await asyncio.gather(*(self._close_context(i,deadline) for i in identities.values()))
        failed=[]
        for connection in list(self._discovery_owners):
            if await connection.close(deadline): self._discovery_owners.remove(connection)
            else: failed.append(connection.config.name)
        return CleanupReceipt(tuple(n for r in receipts for n in r.completed),failed=tuple(failed)+tuple(n for r in receipts for n in r.failed))
