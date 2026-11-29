import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import pytest
from backend.mcp.config import parse_mcp_config
from backend.mcp.transport import MCPConnection
from backend.security.environment_builder import CommandRuntimeConfig

FIXTURE=Path(__file__).parent/'fixtures'/'mcp_stdio_server.py'

def server(tmp_path,mode='normal',**overrides):
    entry=dict(name='fixture',command=sys.executable,args=[str(FIXTURE),mode],shutdown_timeout_seconds=.5,**overrides)
    return parse_mcp_config({'servers':[entry]},project_root=tmp_path,default_cwd=tmp_path,termination_grace_seconds=.05).servers[0]

def command_config(tmp_path):
    return CommandRuntimeConfig(command_mode='argv',allowed_executables=(sys.executable,),command_blacklist=None,exec_timeout=10,max_exec_timeout_seconds=20,max_output_bytes=10000,allow_browser=False,work_dir=str(tmp_path),python_executable=sys.executable,nvm_dir=str(tmp_path),termination_grace_seconds=.05)

@pytest.mark.parametrize('mode,code',[('loop','mcp_protocol_error'),('oversize','mcp_response_too_large'),('malformed','mcp_protocol_error')])
def test_bad_discovery(mode,code,tmp_path):
    async def run():
        c=MCPConnection(server(tmp_path,mode,max_message_bytes=2048),command_config(tmp_path),object())
        try:
            with pytest.raises(Exception,match=code): await c.start()
        finally: assert await c.close()
    asyncio.run(run())

def test_real_pagination_and_detached_cleanup(tmp_path):
    async def run():
        c=MCPConnection(server(tmp_path),command_config(tmp_path),object())
        try:
            desc=await c.start()
            assert len(desc.tools)==10
            result=await c.call('spawn',{},None)
            pid=int(result.content[0].text)
        finally: assert await c.close()
        try: fd=os.pidfd_open(pid)
        except ProcessLookupError: return
        try:
            import select
            assert select.select([fd],[],[],.5)[0]
        finally: os.close(fd)
    asyncio.run(run())

def test_zero_tools_and_total_catalog_limit(tmp_path):
    async def run():
        c=MCPConnection(server(tmp_path,'empty'),command_config(tmp_path),object())
        try: assert (await c.start()).tools == ()
        finally: assert await c.close()
        c=MCPConnection(server(tmp_path,max_catalog_bytes=100),command_config(tmp_path),object())
        try:
            with pytest.raises(Exception,match='mcp_response_too_large'): await c.start()
        finally: assert await c.close()
    asyncio.run(run())

def test_admin_pinned_absolute_executable_is_not_exec_command_allowlist(tmp_path):
    async def run():
        executable=tmp_path/'dedicated-mcp-python'
        executable.symlink_to(sys.executable)
        cfg=server(tmp_path)
        from dataclasses import replace
        cfg=replace(cfg,command=str(executable))
        c=MCPConnection(cfg,command_config(tmp_path),object())
        try: assert len((await c.start()).tools)==10
        finally: assert await c.close()
    asyncio.run(run())


def test_never_started_connection_closes_idempotently_and_cannot_start(tmp_path):
    async def run():
        connection = MCPConnection(server(tmp_path), command_config(tmp_path), object())
        assert await connection.close()
        assert await connection.close()
        with pytest.raises(Exception, match='mcp_state_lost'):
            await connection.start()
        assert connection.handle is None
    asyncio.run(run())


def test_tilde_command_uses_os_account_home_for_real_discovery(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pwd
    from backend.mcp.config import MCPLaunchPolicy
    trusted_home = tmp_path / 'trusted home'
    trusted_home.mkdir()
    poison_home = tmp_path / 'poison home'
    poison_home.mkdir()
    executable = trusted_home / 'dedicated-python'
    executable.symlink_to(sys.executable)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(trusted_home)))
    monkeypatch.setenv('HOME', str(poison_home))
    raw={'name':'fixture','command':'~/dedicated-python','args':[str(FIXTURE),'normal'],
         'env':{'FIXTURE_LITERAL':'~/literal $HOME','FIXTURE_NON_TILDE':'literal $HOME'},
         'shutdown_timeout_seconds':.5}
    cfg=parse_mcp_config({'servers':[raw]},project_root=tmp_path,default_cwd=tmp_path,termination_grace_seconds=.05).servers[0]
    fingerprint=cfg.launch_fingerprint
    plan=MCPLaunchPolicy.compile(cfg,command_config(tmp_path))
    assert plan.argv == (str(executable),str(FIXTURE),'normal')
    assert plan.env['FIXTURE_LITERAL'] == str(trusted_home / 'literal $HOME')
    assert plan.env['FIXTURE_NON_TILDE'] == 'literal $HOME'
    assert cfg.env['FIXTURE_LITERAL'] == '~/literal $HOME'
    assert cfg.command == '~/dedicated-python' and cfg.launch_fingerprint == fingerprint
    async def run():
        connection=MCPConnection(cfg,command_config(tmp_path),object())
        try:
            assert len((await connection.start()).tools)==10
        finally:
            assert await connection.close()
    asyncio.run(run())


def test_missing_tilde_command_never_falls_back_to_literal_relative_path(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pwd
    from backend.mcp.config import MCPLaunchPolicy
    trusted_home=tmp_path/'trusted home'
    trusted_home.mkdir()
    (tmp_path/'~').mkdir()
    (tmp_path/'~'/'dedicated-python').symlink_to(sys.executable)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: SimpleNamespace(pw_dir=str(trusted_home)))
    cfg=parse_mcp_config({'servers':[{'name':'fixture','command':'~/dedicated-python'}]},project_root=tmp_path,default_cwd=tmp_path,termination_grace_seconds=.05).servers[0]
    with pytest.raises(ValueError, match='mcp_server_unavailable'):
        MCPLaunchPolicy.compile(cfg,command_config(tmp_path))


def test_named_user_tilde_command_is_rejected(tmp_path):
    from backend.mcp.config import MCPLaunchPolicy
    cfg=parse_mcp_config({'servers':[{'name':'fixture','command':'~other/dedicated-python'}]},project_root=tmp_path,default_cwd=tmp_path,termination_grace_seconds=.05).servers[0]
    with pytest.raises(ValueError, match='named-user'):
        MCPLaunchPolicy.compile(cfg,command_config(tmp_path))
