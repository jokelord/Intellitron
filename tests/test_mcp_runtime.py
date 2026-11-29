import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4
from pathlib import Path
import time
import pytest
from backend.mcp.runtime import MCPRuntime
from backend.mcp.config import MCPConfig
from backend.mcp.contracts import MCPInvocationBinding
from backend.security.capabilities import OperationCapability
from test_mcp_transport import server,command_config


def context(runtime,tmp_path,granted=True):
    sid=str(uuid4())
    cfg=command_config(tmp_path)
    grants=runtime.catalog.grants_for_servers(['fixture']) if granted else ()
    cap=OperationCapability(session_id=sid,read_roots=(str(tmp_path),),search_roots=(str(tmp_path),),file_operation_roots=(str(tmp_path),),image_input_roots=(str(tmp_path),),session_temp_base_dir=str(tmp_path),command_mode=cfg.command_mode,allowed_executables=cfg.allowed_executables,max_exec_timeout_seconds=20,max_output_bytes=10000,max_file_bytes=10000,allow_overwrite_existing=True,allow_browser=False,exec_timeout=10,termination_grace_seconds=.05,work_dir=str(tmp_path),python_executable=cfg.python_executable,nvm_dir=str(tmp_path),mcp_server_grants=grants)
    snapshot=SimpleNamespace(mcp_grants_for_profile=lambda profile:grants if profile=='basic_agent' else ())
    return SimpleNamespace(session_id=sid,capability=cap,tool_configuration_snapshot=snapshot,current_agent_name='basic_agent')


def binding(runtime,ctx,scope='scope'):
    return MCPInvocationBinding(ctx,ctx.session_id,'basic_agent',scope,str(uuid4()),'fixture',runtime.catalog.get_server('fixture').revision,ctx.capability,object())


def test_state_isolation_and_typed_results(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path),)),command_config(tmp_path))
        await runtime.start()
        a=context(runtime,tmp_path);b=context(runtime,tmp_path)
        try:
            assert not runtime.connections
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,a),'state',{'value':73})
            assert r.status=='completed' and r.content[0]['text']=='73'
            assert (await asyncio.to_thread(runtime.invoke,binding(runtime,a),'state',{})).content[0]['text']=='73'
            assert (await asyncio.to_thread(runtime.invoke,binding(runtime,b),'state',{})).content[0]['text']=='0'
            for name,status in [('structured','completed'),('error','failed'),('bad_output','failed'),('media','failed'),('links','completed')]:
                r=await asyncio.to_thread(runtime.invoke,binding(runtime,a),name,{})
                assert r.status==status,(name,r.observation)
                if name=='bad_output': assert 'retain me' in r.observation
                if name=='media': assert 'AAAA' not in r.observation
            denied=context(runtime,tmp_path,False)
            assert (await asyncio.to_thread(runtime.invoke,binding(runtime,denied),'state',{})).error_code=='mcp_capability_denied'
        finally: assert (await runtime.shutdown()).ok
        assert not runtime.thread.is_alive()
    asyncio.run(run())

@pytest.mark.parametrize('name,forced',[('wait',False),('no_reply',True)])
def test_cancel_preserves_healthy_or_loses_unconfirmed_state(tmp_path,name,forced):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path,cancel_grace_seconds=.1),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        try:
            call=asyncio.create_task(asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'%s'%name,{'seconds':10}))
            await asyncio.sleep(.15)
            runtime.cancel_scopes(ctx,('scope',))
            r=await asyncio.wait_for(call,3)
            assert r.status=='aborted',r.observation
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx,'newscope'),'state',{})
            assert r.error_code=='mcp_state_lost' if forced else r.status=='completed'
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_abort_before_registration_and_revision_mismatch(tmp_path):
    async def run():
        change=tmp_path/'changed'
        runtime=MCPRuntime(MCPConfig((server(tmp_path,'changed',env={'MCP_CHANGE_FILE':str(change)}),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        try:
            runtime.cancel_scopes(ctx,('scope',))
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{})
            assert r.status=='aborted' and not runtime.connections
            change.touch()
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx,'other'),'state',{})
            assert r.error_code=='mcp_catalog_changed',r.observation
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())

def test_cancel_starting_and_shutdown_active_waiter(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path,cancel_grace_seconds=.05),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        call=asyncio.create_task(asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'wait',{'seconds':30}))
        await asyncio.sleep(.1)
        receipt=await runtime.shutdown(time.monotonic()+2)
        assert receipt.ok
        result=await asyncio.wait_for(call,1)
        assert result.status=='aborted'
        assert not runtime.thread.is_alive()
    asyncio.run(run())


def test_cancel_during_slow_context_initialize_is_bounded(tmp_path):
    async def run():
        marker=tmp_path/'hang'
        runtime=MCPRuntime(MCPConfig((server(tmp_path,cancel_grace_seconds=.05,env={'MCP_HANG_START_FILE':str(marker)}),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        marker.touch()
        try:
            call=asyncio.create_task(asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{}))
            await asyncio.sleep(.05)
            runtime.cancel_scopes(ctx,('scope',))
            r=await asyncio.wait_for(call,2)
            assert r.status=='aborted'
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_cancellation_keeps_terminal_diagnostics(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path,cancel_grace_seconds=.1),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        try:
            call=asyncio.create_task(asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'wait',{'seconds':5}))
            await asyncio.sleep(.1)
            runtime.cancel_scopes(ctx,('scope',))
            result=await call
            assert result.status=='aborted'
            assert 'cancelled and cleaned' in result.observation
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())

def test_timeout_forces_loss_with_bounded_total_wait(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path,tool_timeout_seconds=.15,cancel_grace_seconds=.05),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        started=time.monotonic()
        try:
            result=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'no_reply',{'seconds':10})
            assert result.status=='timeout' and result.error_code=='mcp_timeout'
            assert time.monotonic()-started < 1.5
            result=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx,'next'),'state',{})
            assert result.error_code=='mcp_state_lost'
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_close_deadline_retains_owner_for_retry(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{})
        first=await runtime.close_context(ctx,time.monotonic())
        assert first.failed and runtime.connections
        assert (await runtime.close_context(ctx,time.monotonic()+2)).ok
        assert (await runtime.shutdown()).ok
    asyncio.run(run())

def test_list_changed_does_not_replace_frozen_catalog(tmp_path):
    async def run():
        change=tmp_path/'changed'
        runtime=MCPRuntime(MCPConfig((server(tmp_path,'changed',env={'MCP_CHANGE_FILE':str(change)}),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        revision=runtime.catalog.get_server('fixture').revision
        try:
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{'value':'change'})
            assert r.status=='completed'
            r=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{})
            assert r.error_code=='mcp_catalog_changed'
            assert runtime.catalog.get_server('fixture').revision==revision
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_empty_runtime_does_not_start_thread(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig(),command_config(tmp_path))
        assert (await runtime.start()).servers==() and runtime.thread is None
        assert (await runtime.shutdown()).ok
    asyncio.run(run())

def test_repeated_shutdown_is_idempotent(tmp_path):
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path),)),command_config(tmp_path))
        await runtime.start()
        assert (await runtime.shutdown()).ok
        assert (await runtime.shutdown()).ok
    asyncio.run(run())

def test_stop_after_request_registration_before_write_has_no_effect(tmp_path,monkeypatch):
    from backend.mcp.transport import MCPConnection
    original=MCPConnection.call
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path),)),command_config(tmp_path))
        await runtime.start();ctx=context(runtime,tmp_path)
        async def stop_at_write(connection,name,arguments,gate):
            def gated(request_id):
                runtime.cancel_scopes(ctx,('scope',))
                return gate(request_id)
            return await original(connection,name,arguments,gated)
        monkeypatch.setattr(MCPConnection,'call',stop_at_write)
        try:
            result=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{'value':91})
            assert result.status=='aborted'
            monkeypatch.setattr(MCPConnection,'call',original)
            result=await asyncio.to_thread(runtime.invoke,binding(runtime,ctx,'next'),'state',{})
            assert result.status=='completed' and result.content[0]['text']=='0'
        finally: assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_cancel_simultaneous_with_lock_acquisition_releases_lock(tmp_path, monkeypatch):
    from backend.mcp.runtime import _Invocation
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        ctx = context(runtime, tmp_path)
        b = binding(runtime, ctx)
        inv = _Invocation(b)
        tool = runtime.catalog.get_server('fixture').tools[0]
        async def simultaneous(task, invocation, deadline):
            await task
            invocation.abort.set()
            return 'aborted'
        monkeypatch.setattr(runtime, '_wait', simultaneous)
        try:
            result = await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(runtime._invoke(inv, tool, {}), runtime._loop))
            assert result.status == 'aborted'
            assert not runtime.connections[(id(ctx), 'fixture')].lock.locked()
        finally:
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_retired_context_does_not_remain_owned_in_empty_runtime(tmp_path):
    import gc, weakref
    class Context:
        pass
    async def run():
        runtime = MCPRuntime(MCPConfig(), command_config(tmp_path))
        await runtime.start()
        ctx = Context()
        ref = weakref.ref(ctx)
        runtime.cancel_scopes(ctx, ('scope',))
        assert (await runtime.close_context(ctx)).ok
        del ctx
        gc.collect()
        assert ref() is None
        assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_closed_context_and_cancelled_scope_reject_late_calls(tmp_path):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        ctx = context(runtime, tmp_path)
        try:
            runtime.cancel_scopes(ctx, ('old',))
            assert (await asyncio.to_thread(runtime.invoke, binding(runtime, ctx, 'old'), 'state', {})).status == 'aborted'
            assert (await runtime.close_context(ctx)).ok
            assert (await asyncio.to_thread(runtime.invoke, binding(runtime, ctx, 'new'), 'state', {})).error_code == 'mcp_state_lost'
        finally:
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_shutdown_drains_registered_call_before_stopping_loop(tmp_path, monkeypatch):
    import threading
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        ctx = context(runtime, tmp_path)
        entered, release = threading.Event(), threading.Event()
        original = asyncio.run_coroutine_threadsafe
        def held_schedule(coro, loop):
            if getattr(coro, '__name__', '') == '_invoke':
                entered.set()
                release.wait(3)
            return original(coro, loop)
        monkeypatch.setattr(asyncio, 'run_coroutine_threadsafe', held_schedule)
        call = asyncio.create_task(asyncio.to_thread(runtime.invoke, binding(runtime, ctx), 'state', {}))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            shutdown = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(runtime.shutdown(time.monotonic()+3))))
            await asyncio.sleep(.1)
            assert not shutdown.done()
            release.set()
            assert (await asyncio.wait_for(call, 3)).status == 'aborted'
            assert (await asyncio.wait_for(shutdown, 3)).ok
            assert not runtime.thread.is_alive()
        finally:
            release.set()
    asyncio.run(run())


def test_catalog_change_during_revalidation_is_checked_before_tool_call(tmp_path, monkeypatch):
    import mcp.types as types
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        ctx = context(runtime, tmp_path)
        try:
            assert (await asyncio.to_thread(runtime.invoke, binding(runtime, ctx, 'first'), 'state', {})).status == 'completed'
            connection = runtime.connections[(id(ctx), 'fixture')].connection
            original = connection.list_catalog
            count = 0
            async def notification():
                await connection._message(types.ServerNotification(types.ToolListChangedNotification()))
            async def revalidation():
                nonlocal count
                count += 1
                result = await original()
                if count == 1:
                    await notification()
                return result
            async def install():
                await notification()
                monkeypatch.setattr(connection, 'list_catalog', revalidation)
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(install(), runtime._loop))
            assert (await asyncio.to_thread(runtime.invoke, binding(runtime, ctx, 'next'), 'state', {})).status == 'completed'
            assert count == 2
        finally:
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_close_context_after_shutdown_is_idempotent(tmp_path):
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        ctx = context(runtime, tmp_path)
        assert (await runtime.shutdown()).ok
        assert (await asyncio.wait_for(runtime.close_context(ctx), .2)).ok
    asyncio.run(run())


def test_concurrent_shutdown_shares_one_cleanup_owner(tmp_path, monkeypatch):
    import threading
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        original = runtime._shutdown
        entered, release = threading.Event(), threading.Event()
        calls = []
        async def held(deadline):
            calls.append(1)
            entered.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            return await original(deadline)
        monkeypatch.setattr(runtime, '_shutdown', held)
        first = asyncio.create_task(runtime.shutdown())
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(runtime.shutdown())
        await asyncio.sleep(.05)
        release.set()
        assert (await asyncio.wait_for(first, 2)).ok
        assert (await asyncio.wait_for(second, 2)).ok
        assert len(calls) == 1
    asyncio.run(run())


def test_discovery_keeps_same_raw_tool_names_available_on_distinct_servers(tmp_path):
    async def run():
        configs=tuple(replace(server(tmp_path), name=name) for name in ('first', 'second', 'third'))
        runtime=MCPRuntime(MCPConfig(configs), command_config(tmp_path))
        try:
            catalog=await runtime.start()
            assert all(catalog.get_server(name).available for name in ('first','second','third'))
            assert all(len(catalog.get_server(name).tools)==10 for name in ('first','second','third'))
            first_names={tool.name for tool in catalog.get_server('first').tools}
            assert first_names == {tool.name for tool in catalog.get_server('second').tools}
        finally:
            assert (await runtime.shutdown()).ok
        assert not runtime.thread.is_alive()
    asyncio.run(run())


@pytest.mark.parametrize('extra_waiter', [False, True])
def test_shutdown_completes_when_initiating_waiter_is_cancelled(tmp_path, monkeypatch, extra_waiter):
    import threading
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        original = runtime._shutdown
        entered, release = threading.Event(), threading.Event()
        async def held(deadline):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(.01)
            return await original(deadline)
        monkeypatch.setattr(runtime, '_shutdown', held)
        first = asyncio.create_task(runtime.shutdown())
        assert await asyncio.to_thread(entered.wait, 2)
        second = asyncio.create_task(runtime.shutdown()) if extra_waiter else None
        await asyncio.sleep(.03)
        first.cancel()
        with pytest.raises(asyncio.CancelledError): await first
        release.set()
        if second is not None:
            assert (await asyncio.wait_for(second, 2)).ok
        await asyncio.to_thread(runtime.thread.join, 2)
        assert not runtime.thread.is_alive()
        assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_failed_shutdown_keeps_loop_available_for_cleanup_retry(tmp_path, monkeypatch):
    from backend.mcp.contracts import CleanupReceipt
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path),)), command_config(tmp_path))
        await runtime.start()
        original=runtime._shutdown
        attempts=[]
        async def fail_once(deadline):
            attempts.append(1)
            if len(attempts)==1: return CleanupReceipt(failed=('retained',))
            return await original(deadline)
        monkeypatch.setattr(runtime,'_shutdown',fail_once)
        assert not (await runtime.shutdown()).ok
        assert runtime.thread.is_alive()
        assert (await runtime.shutdown()).ok
        assert len(attempts)==2
        assert not runtime.thread.is_alive()
    asyncio.run(run())


def test_cancelled_close_waiter_does_not_cancel_context_cleanup(tmp_path, monkeypatch):
    import threading
    async def run():
        runtime=MCPRuntime(MCPConfig((server(tmp_path),)),command_config(tmp_path))
        await runtime.start()
        ctx=context(runtime,tmp_path)
        assert (await asyncio.to_thread(runtime.invoke,binding(runtime,ctx),'state',{})).status=='completed'
        original=runtime._close_context
        entered,release,finished=threading.Event(),threading.Event(),threading.Event()
        async def held(identity, deadline):
            entered.set()
            while not release.is_set(): await asyncio.sleep(.01)
            result=await original(identity,deadline)
            finished.set()
            return result
        monkeypatch.setattr(runtime,'_close_context',held)
        task=asyncio.create_task(runtime.close_context(ctx))
        assert await asyncio.to_thread(entered.wait,2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        release.set()
        try:
            assert await asyncio.to_thread(finished.wait,2)
            assert not runtime.connections
            assert not runtime._context_closures
        finally:
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_startup_discovery_failure_logs_warning_with_bounded_stderr_and_keeps_contract(tmp_path, caplog):
    import logging
    import sys
    from backend.mcp.config import parse_mcp_config

    script = (
        "import os, sys; "
        "sys.stderr.write('\\x1b[31mREA configuration is invalid: ' + os.environ['DEMO_API_KEY'] + '\\n' + 'X' * 700 + '\\x1b[0m\\n'); "
        "sys.stderr.flush(); "
        "sys.exit(1)"
    )
    mcp_cfg = parse_mcp_config(
        {
            'servers': [
                {
                    'name': 'broken_rea',
                    'command': sys.executable,
                    'args': ['-c', script],
                    'env': {'DEMO_API_KEY': 'top-secret-token-value'},
                    'shutdown_timeout_seconds': 0.5,
                },
                {
                    'name': 'missing_bin',
                    'command': str(tmp_path / 'does-not-exist'),
                    'shutdown_timeout_seconds': 0.5,
                },
            ]
        },
        project_root=tmp_path,
        default_cwd=tmp_path,
        termination_grace_seconds=0.05,
    )

    async def run():
        runtime = MCPRuntime(mcp_cfg, command_config(tmp_path))
        try:
            with caplog.at_level(logging.WARNING, logger='backend.mcp.runtime'):
                catalog = await runtime.start()
        finally:
            assert (await runtime.shutdown()).ok
        return catalog

    catalog = asyncio.run(run())

    broken = catalog.get_server('broken_rea')
    assert broken is not None
    assert broken.available is False
    assert broken.reason == 'MCP discovery failed'
    assert broken.reason_code == 'mcp_protocol_error'
    assert broken.tools == ()

    missing = catalog.get_server('missing_bin')
    assert missing is not None
    assert missing.available is False
    assert missing.reason == 'MCP discovery failed'
    assert missing.reason_code == 'mcp_protocol_error'
    assert missing.tools == ()

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and r.name == 'backend.mcp.runtime']
    broken_msg = next(m for m in warnings if "'broken_rea'" in m)
    assert 'code=mcp_protocol_error' in broken_msg
    assert 'MCPTransportError' in broken_msg
    assert 'REA configuration is invalid: [REDACTED]' in broken_msg
    assert 'top-secret-token-value' not in broken_msg
    assert '\x1b' not in broken_msg
    assert '\n' not in broken_msg
    assert 'stderr=' in broken_msg
    assert '...' in broken_msg
    assert ('X' * 600) not in broken_msg

    missing_msg = next(m for m in warnings if "'missing_bin'" in m)
    assert 'code=mcp_protocol_error' in missing_msg
    assert 'stderr=' not in missing_msg
