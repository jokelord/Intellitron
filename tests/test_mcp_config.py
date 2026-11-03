from pathlib import Path
import pytest
from backend.mcp.config import parse_mcp_config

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
