"""Supervised JSON-line pipes feeding the MCP SDK's public ClientSession."""
from __future__ import annotations
import asyncio
from contextlib import suppress
import os
from dataclasses import replace
import time
import anyio
import mcp.types as types
from mcp.client.session import ClientSession
from mcp.shared.message import SessionMessage
from backend.security.environment_builder import EnvironmentBuilder, ArgvExecutionPlan
from backend.security.process_supervisor import ProcessSupervisor
from .catalog import build_server_description
from .config import MCPLaunchPolicy
from .contracts import canonical_json


class MCPTransportError(RuntimeError):
    def __init__(self,code,message=None):
        self.code=code
        super().__init__(code+(': '+message if message else ''))


class MCPConnection:
    """A long-lived owner task enters and exits all AnyIO/SDK contexts itself."""
    def __init__(self,config,command_runtime_config,identity):
        self.config=config
        self.command_runtime_config=command_runtime_config
        self.identity=identity
        self.generation=object()
        self.handle=None
        self.sdk=None
        self.description=None
        self.failure=None
        self.catalog_generation=0
        self.catalog_checked_generation=0
        self.closed=False
        self.cleanup_clean=False
        self._owner_task=None
        self._ready=None
        self._stop=asyncio.Event()
        self.outbound_gate=None
        self._pipe_transport=None
        self._close_deadline=None

    async def start(self):
        if self.closed:
            raise MCPTransportError('mcp_state_lost')
        if self._owner_task is None:
            self._ready=asyncio.get_running_loop().create_future()
            self._ready.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            self._owner_task=asyncio.create_task(self._owner(),name='mcp-connection-owner')
        return await asyncio.shield(self._ready)

    async def _message(self,message):
        if isinstance(message,types.ServerNotification) and isinstance(message.root,types.ToolListChangedNotification):
            self.catalog_generation+=1

    @property
    def catalog_dirty(self):
        return self.catalog_generation != self.catalog_checked_generation

    async def _owner(self):
        cfg=self.config
        try:
            runtime=replace(self.command_runtime_config,work_dir=cfg.cwd or self.command_runtime_config.work_dir)
            plan=MCPLaunchPolicy.compile(cfg,runtime)
            self.supervisor=ProcessSupervisor(max_output_bytes=cfg.max_stderr_bytes,termination_grace_seconds=runtime.termination_grace_seconds)
            self.handle=self.supervisor.start_stdio(plan,owner_session_id=str(id(self.identity)),max_stderr_bytes=cfg.max_stderr_bytes)
            reader=asyncio.StreamReader(limit=cfg.max_message_bytes)
            protocol=asyncio.StreamReaderProtocol(reader)
            self._pipe_transport,_=await asyncio.get_running_loop().connect_read_pipe(lambda:protocol,self.handle.process.stdout)
            os.set_blocking(self.handle.process.stdin.fileno(),False)
            incoming_send,incoming_recv=anyio.create_memory_object_stream(0)
            outgoing_send,outgoing_recv=anyio.create_memory_object_stream(0)
            async with anyio.create_task_group() as group:
                group.start_soon(self._reader,reader,incoming_send)
                group.start_soon(self._writer,outgoing_recv)
                async with ClientSession(incoming_recv,outgoing_send,message_handler=self._message) as sdk:
                    self.sdk=sdk
                    async def initialize():
                        self.server_info=await sdk.initialize()
                        self.description=await self.list_catalog()
                    init=asyncio.create_task(initialize())
                    stop=asyncio.create_task(self._stop.wait())
                    try:
                        done,_=await asyncio.wait((init,stop),timeout=cfg.startup_timeout_seconds,return_when=asyncio.FIRST_COMPLETED)
                        if init in done:
                            await init
                        else:
                            init.cancel()
                            await asyncio.gather(init,return_exceptions=True)
                            raise MCPTransportError('mcp_aborted' if stop in done else 'mcp_timeout')
                    finally:
                        stop.cancel()
                        await asyncio.gather(stop,return_exceptions=True)
                    if not self._ready.done(): self._ready.set_result(self.description)
                    await self._stop.wait()
                group.cancel_scope.cancel()
        except BaseException as exc:
            if self.failure is None:
                # AnyIO task groups wrap owner-body errors. Preserve the typed
                # host failure instead of flattening catalog/resource failures
                # into an unrelated protocol error.
                def find_host_error(error):
                    if isinstance(error,MCPTransportError):
                        return error
                    if isinstance(error,BaseExceptionGroup):
                        for child in error.exceptions:
                            found=find_host_error(child)
                            if found is not None:
                                return found
                    return None
                host_error=find_host_error(exc)
                code='mcp_timeout' if isinstance(exc,TimeoutError) else 'mcp_protocol_error'
                self.failure=host_error or MCPTransportError(code)
            if self._ready is not None and not self._ready.done(): self._ready.set_exception(self.failure)
        finally:
            self.closed=True
            if self._pipe_transport is not None: self._pipe_transport.close()
            if self.handle is not None:
                self.cleanup_clean=await asyncio.to_thread(self.handle.close,self._close_deadline or time.monotonic()+cfg.shutdown_timeout_seconds)
            else: self.cleanup_clean=True

    async def _reader(self,reader,send):
        try:
            async with send:
                while True:
                    try: line=await reader.readuntil(b'\n')
                    except (asyncio.LimitOverrunError,ValueError): raise MCPTransportError('mcp_response_too_large')
                    except asyncio.IncompleteReadError as exc:
                        if exc.partial: raise MCPTransportError('mcp_protocol_error','incomplete frame')
                        raise MCPTransportError('mcp_protocol_error','EOF')
                    if len(line)>self.config.max_message_bytes: raise MCPTransportError('mcp_response_too_large')
                    try: message=types.JSONRPCMessage.model_validate_json(line)
                    except Exception: raise MCPTransportError('mcp_protocol_error','invalid frame')
                    await send.send(SessionMessage(message))
        except asyncio.CancelledError: raise
        except Exception as exc:
            self.failure=exc if isinstance(exc,MCPTransportError) else MCPTransportError('mcp_protocol_error')
            if self._ready is not None and not self._ready.done(): self._ready.set_exception(self.failure)
            self._stop.set()

    async def _writer(self,receive):
        try:
            async with receive:
                async for message in receive:
                    root=message.message.root
                    if isinstance(root,types.JSONRPCRequest) and root.method=='tools/call' and self.outbound_gate is not None:
                        if not self.outbound_gate(root.id): continue
                    raw=message.message.model_dump_json(by_alias=True,exclude_none=True).encode()+b'\n'
                    if len(raw)>self.config.max_message_bytes: raise MCPTransportError('mcp_response_too_large')
                    view=memoryview(raw)
                    while view:
                        try:
                            count=os.write(self.handle.process.stdin.fileno(),view)
                            view=view[count:]
                        except BlockingIOError:
                            loop=asyncio.get_running_loop();future=loop.create_future();fd=self.handle.process.stdin.fileno()
                            loop.add_writer(fd,lambda: not future.done() and future.set_result(None))
                            try: await future
                            finally: loop.remove_writer(fd)
        except asyncio.CancelledError: raise
        except Exception as exc:
            self.failure=exc if isinstance(exc,MCPTransportError) else MCPTransportError('mcp_protocol_error')
            self._stop.set()

    async def list_catalog(self):
        tools=[];cursor=None;seen=set();size=0
        while True:
            response=await self.sdk.list_tools(**({'params':types.PaginatedRequestParams(cursor=cursor)} if cursor else {}))
            raw=response.model_dump(mode='json',by_alias=True,exclude_none=True)
            size+=len(canonical_json(raw).encode())
            if size>self.config.max_catalog_bytes: raise MCPTransportError('mcp_response_too_large')
            tools.extend(raw['tools'])
            cursor=response.nextCursor
            if cursor is None: break
            if cursor in seen: raise MCPTransportError('mcp_protocol_error','repeated cursor')
            seen.add(cursor)
        try: return build_server_description(self.config.name,tools,self.config.launch_fingerprint)
        except ValueError as exc: raise MCPTransportError('mcp_schema_unsupported') from exc

    async def call(self,name,arguments,gate):
        self.outbound_gate=gate
        try:
            return await self.sdk.send_request(types.ClientRequest(types.CallToolRequest(params=types.CallToolRequestParams(name=name,arguments=arguments))),types.CallToolResult)
        finally: self.outbound_gate=None

    async def cancel(self,request_id):
        await self.sdk.send_notification(types.ClientNotification(types.CancelledNotification(params=types.CancelledNotificationParams(requestId=request_id,reason='host cancellation'))))

    async def close(self,deadline=None):
        if self._owner_task is None:
            self.closed=True
            self.cleanup_clean=True
            return True
        proposed=deadline if deadline is not None else time.monotonic()+self.config.shutdown_timeout_seconds
        self._close_deadline=min(self._close_deadline,proposed) if self._close_deadline is not None else proposed
        self._stop.set()
        if self._owner_task is not None:
            deadline=deadline if deadline is not None else time.monotonic()+self.config.shutdown_timeout_seconds+.1
            try: await asyncio.wait_for(asyncio.shield(self._owner_task),max(0,deadline-time.monotonic()))
            except TimeoutError: return False
        if not self.cleanup_clean and self.handle is not None:
            self.cleanup_clean=await asyncio.to_thread(self.handle.close,deadline or time.monotonic()+self.config.shutdown_timeout_seconds)
        return self.cleanup_clean
