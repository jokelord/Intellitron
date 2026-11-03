"""The explicit acceptance CLI must fail early on unsupported or missing prerequisites."""
from pathlib import Path
import subprocess
import sys
import importlib.util

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'verify_mcp_rea.py'


def smoke_module():
    spec = importlib.util.spec_from_file_location('verify_mcp_rea', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_supervised_prerequisite_checks_are_bounded_and_use_clean_environment(monkeypatch):
    module = smoke_module()
    monkeypatch.setenv('REA_ACCEPTANCE_UNTRUSTED_PARENT', 'must not inherit')
    result = module.supervised_check([sys.executable, '-c',
        'import os; print(os.getenv("REA_ACCEPTANCE_UNTRUSTED_PARENT", "clean"))'], timeout=5)
    assert result.stdout.strip() == 'clean'
    with pytest.raises(module.AcceptanceError, match='bounded'):
        module.supervised_check([sys.executable, '-c', 'import time; time.sleep(10)'], timeout=0.05)
    with pytest.raises(module.AcceptanceError, match='bounded'):
        module.supervised_check([sys.executable, '-c', 'print("x" * 100000)'], timeout=5)


@pytest.mark.parametrize('tool_name,forced', [('wait', False), ('no_reply', True)])
def test_smoke_stop_waits_for_real_wire_dispatch_and_records_outcome(tmp_path, tool_name, forced):
    import asyncio
    from backend.mcp.runtime import MCPRuntime
    from backend.mcp.config import MCPConfig
    from test_mcp_runtime import context, binding
    from test_mcp_transport import server, command_config
    module = smoke_module()
    async def run():
        runtime = MCPRuntime(MCPConfig((server(tmp_path, cancel_grace_seconds=.1),)), command_config(tmp_path))
        await runtime.start()
        owner = context(runtime, tmp_path)
        try:
            result, receipt, request_id = await module.cancel_dispatched_call(
                runtime, binding(runtime, owner), tool_name, {'seconds': 20}, timeout=5)
            assert result.status == 'aborted'
            assert request_id is not None
            assert receipt.pending
            subsequent = await asyncio.to_thread(runtime.invoke, binding(runtime, owner, 'next'), 'state', {})
            assert subsequent.error_code == 'mcp_state_lost' if forced else subsequent.status == 'completed'
        finally:
            assert (await runtime.shutdown()).ok
    asyncio.run(run())


def test_cli_requires_absolute_existing_runtime_and_entry(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), '--node', 'node', '--entry', 'rea.mjs'],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert 'absolute' in result.stderr


def test_cli_refuses_unpinned_package_before_starting_mcp(tmp_path):
    package = tmp_path / 'package'
    (package / 'scripts').mkdir(parents=True)
    entry = package / 'scripts' / 'rea.mjs'
    entry.write_text('throw new Error("must never launch");')
    (package / 'package.json').write_text('{"name":"rea-agents","version":"6.7.0","bin":{"rea":"scripts/rea.mjs"}}')
    result = subprocess.run([sys.executable, str(SCRIPT), '--node', sys.executable, '--entry', str(entry)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert '6.8.0' in result.stderr

def test_evidence_isolation_inspects_records_not_echoed_filters():
    module=smoke_module()
    evidence_id='ev_'+'a'*64
    empty={'result':{'kind':'evidence-bundle-summary','filters':{'evidence_id':evidence_id},'matching_records':0,'records':[]}}
    assert module.retained_evidence_ids(empty)==set()
    retained={'result':{'kind':'evidence-bundle-summary','filters':{'evidence_id':evidence_id},'matching_records':1,'records':[{'evidence_id':evidence_id}]}}
    assert module.retained_evidence_ids(retained)=={evidence_id}
    with pytest.raises(module.AcceptanceError):
        module.retained_evidence_ids({'result':{'matching_records':1,'records':[]}})
