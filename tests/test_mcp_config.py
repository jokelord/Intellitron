from pathlib import Path
import sys
import pytest
from backend.mcp.config import MCPLaunchPolicy, parse_mcp_config
from backend.security.environment_builder import CommandRuntimeConfig, EnvironmentBuilder

@pytest.mark.parametrize('raw', [None, {}, {'servers': None}, {'servers': []}])
def test_empty(raw, tmp_path):
    assert parse_mcp_config(raw, project_root=tmp_path, default_cwd=tmp_path, termination_grace_seconds=.1).servers == ()

def parse(raw, root):
    return parse_mcp_config(raw, project_root=root, default_cwd=root, termination_grace_seconds=.1)

def test_defaults_and_private_fingerprint(tmp_path):
    c = parse({'servers':[{'name':'rea','command':'python','args':[]}]},tmp_path).servers[0]
    assert c.args == () and c.cwd == str(tmp_path)
    assert c.tool_timeout_seconds == 450 and c.max_message_bytes == 16777216
    assert len(c.launch_fingerprint) == 64

@pytest.mark.parametrize('entry', [
 {'name':'rea','command':'x','url':'http://x'},
 {'name':'rea','command':'x','transport':'http'},
 {'name':'rea','command':'x','env':{'PATH':'/tmp'}},
 {'name':'rea','command':'x','args':[1]},
 {'name':'rea','command':'x','startup_timeout_seconds':float('nan')},
 {'name':'rea','command':'x','max_message_bytes':True},
 {'name':'rea','command':'x','unknown':1},
 {'name':'Rea','command':'x'},
])
def test_invalid(entry,tmp_path):
    with pytest.raises(ValueError, match='mcp'):
        parse({'servers':[entry]},tmp_path)

def test_duplicate_and_relative_cwd(tmp_path):
    (tmp_path/'work').mkdir()
    e={'name':'rea','command':'python','cwd':'work'}
    assert parse({'servers':[e]},tmp_path).servers[0].cwd == str(tmp_path/'work')
    with pytest.raises(ValueError): parse({'servers':[e,e]},tmp_path)


def test_launch_policy_expands_tilde_in_env_and_args_without_mutating_config(tmp_path, monkeypatch):
    fake_home = (tmp_path / 'fake-home').resolve()
    fake_home.mkdir()
    work_dir = (tmp_path / 'work').resolve()
    work_dir.mkdir()
    monkeypatch.setattr(EnvironmentBuilder, '_trusted_home', staticmethod(lambda: fake_home))

    raw_args = ['~', '~/scripts/rea.mjs', '~1.0', 'foo~bar', '~otheruser/bin', '/opt/mcp/tool', '--flag']
    raw_env = {
        'HOME_ONLY': '~',
        'GHIDRA_INSTALL_DIR': '~/.config/engines/ghidra',
        'JAVA_HOME': '~/.config/engines/jdk',
        'SEMVER': '~1.0',
        'INLINE_TILDE': 'foo~bar',
        'OTHER_USER': '~otheruser/path',
        'ABS_PATH': '/opt/engines/ghidra',
        'PLAIN': 'compact',
    }
    server = parse(
        {'servers': [{'name': 'rea', 'command': sys.executable, 'args': raw_args, 'env': raw_env}]},
        work_dir,
    ).servers[0]
    fingerprint_before = server.launch_fingerprint

    runtime_cfg = CommandRuntimeConfig(
        command_mode='argv',
        allowed_executables=(sys.executable,),
        command_blacklist=None,
        exec_timeout=10,
        max_exec_timeout_seconds=20,
        max_output_bytes=10000,
        allow_browser=False,
        work_dir=str(work_dir),
        python_executable=sys.executable,
        nvm_dir=str(work_dir),
        termination_grace_seconds=.05,
    )

    plan = MCPLaunchPolicy.compile(server, runtime_cfg)

    assert plan.argv == (
        sys.executable,
        str(fake_home),
        str(fake_home / 'scripts' / 'rea.mjs'),
        '~1.0',
        'foo~bar',
        '~otheruser/bin',
        '/opt/mcp/tool',
        '--flag',
    )
    assert plan.env['HOME_ONLY'] == str(fake_home)
    assert plan.env['GHIDRA_INSTALL_DIR'] == str(fake_home / '.config' / 'engines' / 'ghidra')
    assert plan.env['JAVA_HOME'] == str(fake_home / '.config' / 'engines' / 'jdk')
    assert plan.env['SEMVER'] == '~1.0'
    assert plan.env['INLINE_TILDE'] == 'foo~bar'
    assert plan.env['OTHER_USER'] == '~otheruser/path'
    assert plan.env['ABS_PATH'] == '/opt/engines/ghidra'
    assert plan.env['PLAIN'] == 'compact'

    # MCPServerConfig must retain the original unexpanded values and fingerprint.
    assert server.args == tuple(raw_args)
    assert dict(server.env) == raw_env
    assert server.launch_fingerprint == fingerprint_before
