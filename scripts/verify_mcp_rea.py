#!/usr/bin/env python3
"""Explicit, bounded REA 6.8.0 acceptance through the application MCP runtime.

No installation, YAML mutation, client registration or inference server is needed.
Run with the project's Python environment; pass an installed Node and REA entry.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import select
import shutil
import sys
import tempfile
import time
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


class AcceptanceError(RuntimeError):
    pass


def absolute_file(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise argparse.ArgumentTypeError('requires an absolute existing file path')
    return path.resolve()


def installed_release(entry: Path) -> dict:
    for directory in entry.parents:
        manifest = directory / 'package.json'
        if not manifest.is_file():
            continue
        package = json.loads(manifest.read_text())
        if package.get('name') != 'rea-agents':
            continue
        if package.get('version') != '6.8.0':
            raise AcceptanceError('acceptance requires the pinned rea-agents@6.8.0 release')
        if entry != (directory / package.get('bin', {}).get('rea', '')).resolve():
            raise AcceptanceError('entry must be the installed package.json bin.rea dispatcher')
        return package
    raise AcceptanceError('cannot locate installed rea-agents@6.8.0 package.json for entry')


def supervised_check(argv: list[str], *, timeout: float):
    """Run a fixed prerequisite probe with bounded pipes and a private environment."""
    from backend.security.process_supervisor import ProcessSupervisor
    supervisor = ProcessSupervisor(max_output_bytes=16384, termination_grace_seconds=1)
    with tempfile.TemporaryDirectory(prefix='rea-prerequisite-') as directory:
        try:
            result = supervisor.run_argv(argv, cwd=directory,
                env={'HOME': directory, 'PATH': os.defpath, 'LANG': 'C.UTF-8'},
                timeout=timeout, check_abort=None)
            if result.timed_out or result.aborted or result.truncated or result.cleanup_failed:
                raise AcceptanceError('prerequisite probe exceeded bounded execution/output or cleanup failed')
            return result
        finally:
            supervisor.shutdown()


def node_version(node: Path) -> str:
    if not os.access(node, os.X_OK):
        raise AcceptanceError('Node path is not executable')
    result = supervised_check([str(node), '--version'], timeout=10)
    match = re.fullmatch(r'v(\d+)\.(\d+)\.(\d+)\s*', result.stdout)
    if result.returncode or not match:
        raise AcceptanceError('Node --version did not return a valid version')
    version = tuple(map(int, match.groups()))
    if not ((version[0] == 22 and version >= (22, 23, 4))
            or (version[0] == 24 and version >= (24, 22, 1)) or version >= (26, 12, 1)):
        raise AcceptanceError('unsupported Node version; REA 6.8.0 requires ^22.23.4 || ^24.22.1 || >=26.12.1')
    return result.stdout.strip()


def prerequisite_report(args) -> dict:
    package = installed_release(args.entry)
    version = node_version(args.node)
    report = dict(package_version=package['version'], node_version=version,
                  node_engine=package.get('engines', {}).get('node'),
                  input_schema_profile='compact', output_schema_profile=args.output_schema_profile,
                  optional_ghidra={'status':'skipped', 'reason':'No provider fixture/JDK/Ghidra supplied; provider readiness is not claimed.'})
    requested = [args.provider_fixture, args.ghidra_home, args.java_home]
    if any(requested):
        if not all(requested):
            raise AcceptanceError('optional Ghidra lane requires --provider-fixture, --ghidra-home and --java-home together')
        native = 'linux_arm_64' if platform.machine() == 'aarch64' else 'linux_x86_64'
        required = [args.ghidra_home / 'support' / 'analyzeHeadless',
                    args.ghidra_home / 'Ghidra' / 'Features' / 'Decompiler' / 'os' / native / 'decompile',
                    args.java_home / 'bin' / 'java', args.java_home / 'bin' / 'javac']
        if any(not path.is_file() for path in required):
            raise AcceptanceError('optional Ghidra lane is blocked: full JDK/headless launcher/host-native decompiler missing')
        ps = shutil.which('ps')
        if not ps or 'procps' not in supervised_check([ps, '--version'], timeout=5).stdout:
            raise AcceptanceError('optional Ghidra lane is blocked: procps-compatible ps missing')
        report['optional_ghidra'] = {'status':'pending'}
    return report


def receipt_data(receipt):
    return {**asdict(receipt), 'ok':receipt.ok}


def require(condition, message):
    if not condition:
        raise AcceptanceError(message)


def retained_evidence_ids(payload):
    """Read retained records; REA echoes filters even when none match."""
    require(isinstance(payload,dict),'Evidence query lacks structured result')
    summary=payload.get('result')
    require(isinstance(summary,dict) and summary.get('kind')=='evidence-bundle-summary',
            'Evidence query lacks the release summary result')
    records=summary.get('records')
    count=summary.get('matching_records')
    require(isinstance(records,list) and type(count) is int and count==len(records),
            'Evidence summary matching count and records disagree')
    require(all(isinstance(record,dict) and isinstance(record.get('evidence_id'),str) for record in records),
            'Evidence summary contains an invalid retained record')
    return {record['evidence_id'] for record in records}


async def cancel_dispatched_call(runtime, binding, name, arguments, *, timeout=30):
    """Cancel only after the actual request has crossed the stdio write barrier."""
    call = asyncio.create_task(asyncio.to_thread(runtime.invoke, binding, name, arguments))
    try:
        async with asyncio.timeout(timeout):
            while not call.done():
                with runtime._lock:
                    invocation = runtime._pending.get(id(binding.registration_token))
                    sent = invocation is not None and invocation.sent
                    request_id = invocation.request_id if sent else None
                if sent:
                    receipt = runtime.cancel_scopes(binding.session_identity, (binding.run_scope_id,))
                    return await asyncio.shield(call), receipt, request_id
                await asyncio.sleep(.001)
            result = await call
            raise AcceptanceError(f'Stop probe completed before wire cancellation: {result.status}')
    finally:
        if not call.done():
            runtime.cancel_scopes(binding.session_identity, (binding.run_scope_id,))


async def acceptance(args, report, work: Path):
    # Import after prerequisite validation so missing Node/package failures are cheap.
    from backend.agent.agent_runner import AgentSession
    from backend.agent.tool_configuration import AgentToolConfigurationRequest, build_business_tool_catalog
    from backend.config import get_config
    from backend.mcp import MCPInvocationBinding
    from backend.mcp.config import parse_mcp_config
    from backend.mcp.contracts import canonical_json, thaw
    from backend.mcp.runtime import MCPRuntime
    from backend.security.capabilities import OperationCapability
    from backend.security.environment_builder import CommandRuntimeConfig

    environment = {'REA_MCP_INPUT_SCHEMA_PROFILE':'compact', 'REA_MCP_OUTPUT_SCHEMA_PROFILE':args.output_schema_profile}
    if args.provider_fixture:
        environment.update(GHIDRA_INSTALL_DIR=str(args.ghidra_home), JAVA_HOME=str(args.java_home))
    runtime_config = CommandRuntimeConfig(command_mode='argv', allowed_executables=(str(args.node),),
        command_blacklist=None, exec_timeout=450, max_exec_timeout_seconds=450, max_output_bytes=1048576,
        termination_grace_seconds=1, allow_browser=False, work_dir=str(work), python_executable=sys.executable,
        nvm_dir=str(work), command_path_entries=(str(args.node.parent),), environment_allowlist=())
    mcp_config = parse_mcp_config({'servers':[dict(name='rea', command=str(args.node), args=[str(args.entry), 'mcp'],
        cwd=str(work), env=environment)]}, project_root=PROJECT_ROOT, default_cwd=work, termination_grace_seconds=1)
    runtime = MCPRuntime(mcp_config, runtime_config, project_root=PROJECT_ROOT)
    contexts = []
    pidfds = []
    report['calls'] = []
    report['cleanup'] = {}
    report['status'] = 'failed'
    application = work / 'application'
    application.mkdir()
    (application / 'package.json').write_text('{"name":"rea-acceptance-fixture","version":"1.0.0","type":"module","main":"index.mjs"}\n')
    (application / 'index.mjs').write_text('export function acceptanceProbe(value) { return value + 7; }\nexport const fixtureMarker = "rea-static-acceptance";\n')
    try:
        async with asyncio.timeout(args.timeout_seconds):
            print('Discovering complete REA catalog...', file=sys.stderr, flush=True)
            catalog = await runtime.start()
            server = catalog.get_server('rea')
            report['catalog'] = catalog.public_metadata()
            require(server is not None and server.available, f'full MCP discovery failed: {report["catalog"]}')
            names = {tool.name for tool in server.tools}
            require({'binary_session','analyze_javascript_application','get_evidence_bundle'} <= names, 'required REA tools missing from complete catalog')
            # Diagnose the raw MCP catalog, independently of native gateway schemas.
            catalog_schema_bytes = canonical_json([
                dict(name=tool.name, description=tool.description, inputSchema=tool.input_schema,
                     outputSchema=tool.output_schema, annotations=tool.annotations, title=tool.title)
                for tool in server.tools
            ]).encode()
            report['catalog_schema_format'] = 'raw_mcp_definitions_v1'
            report['catalog_schema_sha256'] = hashlib.sha256(catalog_schema_bytes).hexdigest()
            report['catalog_schema_bytes'] = len(catalog_schema_bytes)
            config = get_config()
            combined = build_business_tool_catalog(config, mcp_catalog=catalog)
            snapshot = combined.resolve_candidate(AgentToolConfigurationRequest(schema_version=2,
                catalog_revision=combined.catalog_revision, manager_agent_tools=[], basic_agent_tools=[],
                manager_agent_mcp_servers=['rea'], basic_agent_mcp_servers=['rea']))
            unselected = combined.resolve_candidate(AgentToolConfigurationRequest(schema_version=2,
                catalog_revision=combined.catalog_revision, manager_agent_tools=[], basic_agent_tools=[],
                manager_agent_mcp_servers=[], basic_agent_mcp_servers=[]))
            require(not unselected.mcp_tool_definitions and not unselected.mcp_server_grants, 'unselected context received MCP authority')
            report['unselected_has_no_mcp_definitions_or_grants'] = True

            def context():
                session_id = str(uuid4())
                cap = OperationCapability(session_id=session_id, read_roots=(str(work),), search_roots=(str(work),),
                    file_operation_roots=(str(work),), image_input_roots=(str(work),), session_temp_base_dir=str(work),
                    command_mode='argv', allowed_executables=(str(args.node),), max_exec_timeout_seconds=450,
                    max_output_bytes=1048576, max_file_bytes=1048576, allow_overwrite_existing=False,
                    allow_browser=False, exec_timeout=450, termination_grace_seconds=1, work_dir=str(work),
                    python_executable=sys.executable, nvm_dir=str(work), environment_allowlist=(),
                    command_path_entries=(str(args.node.parent),), mcp_server_grants=snapshot.mcp_server_grants)
                session = AgentSession(session_id=session_id, agent=None, mode='tool_calling', capability=cap,
                    tool_configuration_snapshot=snapshot, current_agent_name='basic_agent',
                    tool_protocol=getattr(config.inference, 'tool_protocol', 'legacy_text'))
                contexts.append(session)
                return session

            def capture_leaders():
                known = {pid for pid, _ in pidfds}
                for slot in runtime.connections.values():
                    handle = slot.connection.handle
                    if handle is not None and handle.process.pid not in known:
                        pid = handle.process.pid
                        pidfds.append((pid, os.pidfd_open(pid)))
                        known.add(pid)

            async def call(session, name, arguments, *, expected_error=False, scope=None):
                own_scope = scope is None
                scope = session.begin_run() if own_scope else scope
                try:
                    binding = MCPInvocationBinding(session, session.session_id, session.current_agent_name, scope,
                        str(uuid4()), 'rea', server.revision, session.capability, object())
                    started = time.monotonic()
                    print(f'Calling {name} in context {contexts.index(session)}...', file=sys.stderr, flush=True)
                    result = await asyncio.to_thread(runtime.invoke, binding, name, arguments)
                    capture_leaders()
                    report['calls'].append(dict(tool=name, profile=session.current_agent_name,
                        context=contexts.index(session), status=result.status, is_error=result.is_error,
                        error_code=result.error_code, seconds=round(time.monotonic()-started,3),
                        observation_sha256=hashlib.sha256(result.observation.encode()).hexdigest()))
                    if result.is_error:
                        report['calls'][-1]['diagnostic'] = json.loads(result.observation)
                    if expected_error:
                        require(result.status == 'failed' and result.is_error, f'{name} did not return a typed failure: {result.observation[:600]}')
                    else:
                        require(result.status == 'completed' and not result.is_error, f'{name} failed: {result.observation[:600]}')
                    return thaw(result.structured_content)
                finally:
                    if own_scope:
                        session.finish_run(scope)

            a, b = context(), context()
            initial = await call(a, 'binary_session', {})
            require(isinstance(initial, dict) and isinstance(initial.get('result'), dict), 'binary_session lacks structured result')
            status = initial['result']
            report['server_identity'] = status.get('server_identity')
            report['tool_availability'] = status.get('tool_availability')
            require(report['server_identity'] and report['tool_availability'], 'binary_session lacks server identity/tool availability')
            analysis = await call(a, 'analyze_javascript_application', {'input_path':str(application)})
            require(isinstance(analysis, dict) and re.fullmatch(r'ev_[a-f0-9]{64}', analysis.get('evidence_id','')), 'static JavaScript analysis did not produce Evidence')
            require(analysis.get('normalized_result') is not None, 'static analysis lacks normalized result')
            evidence_id = analysis['evidence_id']
            report['javascript'] = dict(evidence_id=evidence_id, operation=analysis.get('operation'),
                normalized_result_sha256=hashlib.sha256(canonical_json(analysis['normalized_result']).encode()).hexdigest())
            evidence = await call(a, 'get_evidence_bundle', {'filters':{'evidence_id':evidence_id}, 'detail':'summary'})
            require(evidence_id in retained_evidence_ids(evidence), 'same-context Evidence round trip did not retain Evidence')
            # Different profile, same exact context owner/connection.
            a.current_agent_name = 'manager_agent'
            reused = await call(a, 'get_evidence_bundle', {'filters':{'evidence_id':evidence_id}, 'detail':'summary'})
            require(evidence_id in retained_evidence_ids(reused), 'profile switch lost context-owned Evidence')
            a.current_agent_name = 'basic_agent'
            other = await call(b, 'get_evidence_bundle', {'filters':{'evidence_id':evidence_id}, 'detail':'summary'})
            require(not retained_evidence_ids(other), 'second context saw first context Evidence')
            report['isolated_contexts'] = True
            await call(a, 'analyze_javascript_application', {'input_path':str(work / 'missing-application')}, expected_error=True)
            # Targeted Stop before registration must not strand the next scope.
            scope = a.begin_run()
            try:
                receipt = runtime.cancel_scopes(a, (scope,))
                binding = MCPInvocationBinding(a,a.session_id,a.current_agent_name,scope,str(uuid4()),'rea',server.revision,a.capability,object())
                stopped = await asyncio.to_thread(runtime.invoke,binding,'binary_session',{})
                require(stopped.status == 'aborted', 'pre-registration Stop did not cancel exact scope')
                report['pre_registration_stop'] = {**asdict(receipt), 'status':stopped.status}
            finally:
                a.finish_run(scope)
            await call(a, 'get_evidence_bundle', {'filters':{'evidence_id':evidence_id}, 'detail':'summary'})
            # Exercise actual post-write cancellation on an independent context.
            # A larger static fixture keeps the request in flight without executing
            # foreign code or requiring a provider installation.
            stop_application = work / 'stop-application'
            stop_application.mkdir()
            (stop_application / 'package.json').write_text('{"name":"rea-stop-fixture","type":"module","main":"index.mjs"}\n')
            (stop_application / 'index.mjs').write_text('\n'.join(
                f'export function stopProbe{i}(value) {{ return value + {i}; }}' for i in range(3000)))
            scope = b.begin_run()
            try:
                binding = MCPInvocationBinding(b,b.session_id,b.current_agent_name,scope,str(uuid4()),'rea',server.revision,b.capability,object())
                stopped, receipt, request_id = await cancel_dispatched_call(runtime, binding,
                    'analyze_javascript_application', {'input_path':str(stop_application)})
                require(stopped.status == 'aborted', f'post-write Stop failed: {stopped.status}')
                report['post_write_stop'] = {**asdict(receipt), 'status':stopped.status,
                    'request_id':request_id, 'error_code':stopped.error_code,
                    'diagnostic':json.loads(stopped.observation)}
                capture_leaders()
            finally:
                b.finish_run(scope)
            probe_scope = b.begin_run()
            try:
                binding = MCPInvocationBinding(b,b.session_id,b.current_agent_name,probe_scope,str(uuid4()),'rea',server.revision,b.capability,object())
                after_stop = await asyncio.to_thread(runtime.invoke,binding,'get_evidence_bundle',{})
                require(after_stop.status == 'completed' or after_stop.error_code == 'mcp_state_lost',
                    f'unexpected post-Stop state: {after_stop.error_code}')
                report['post_write_stop']['subsequent_status'] = after_stop.status
                report['post_write_stop']['subsequent_error_code'] = after_stop.error_code
            finally:
                b.finish_run(probe_scope)
            if args.provider_fixture:
                await call(a, 'open_binary', {'path':str(args.provider_fixture),'provider_id':'ghidra'})
                await call(a, 'list_procedures', {})
                await call(a, 'list_procedures', {'detail':'summary'})
                report['optional_ghidra'] = {'status':'passed', 'queries':2}
            report['status'] = 'passed'
    finally:
        for index, session in enumerate(contexts):
            receipt = await runtime.close_context(session, time.monotonic()+15)
            report['cleanup'][f'context_{index}'] = receipt_data(receipt)
        receipt = await runtime.shutdown(time.monotonic()+15)
        report['cleanup']['shutdown'] = receipt_data(receipt)
        report['cleanup']['runtime_thread_stopped'] = runtime.thread is None or not runtime.thread.is_alive()
        report['cleanup']['leaders'] = []
        for pid, fd in pidfds:
            exited = bool(select.select([fd],[],[],0)[0])
            report['cleanup']['leaders'].append({'pid':pid,'pidfd_exited':exited})
            os.close(fd)
        require(all(item['ok'] for key,item in report['cleanup'].items() if isinstance(item,dict)), 'owned-process cleanup receipt failed')
        require(report['cleanup']['runtime_thread_stopped'] and all(item['pidfd_exited'] for item in report['cleanup']['leaders']), 'runtime thread or owned leader remained alive')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--node',type=absolute_file,required=True)
    parser.add_argument('--entry',type=absolute_file,required=True)
    parser.add_argument('--report',type=Path)
    parser.add_argument('--timeout-seconds',type=int,default=600)
    parser.add_argument('--output-schema-profile',choices=('full','off'),default='full',help='Explicit release-supported advertisement; never filters tools or input schemas')
    parser.add_argument('--provider-fixture',type=absolute_file)
    parser.add_argument('--ghidra-home',type=Path)
    parser.add_argument('--java-home',type=Path)
    args = parser.parse_args()
    if not 1 <= args.timeout_seconds <= 3600:
        parser.error('--timeout-seconds must be between 1 and 3600')
    if args.report and (not args.report.is_absolute() or not args.report.parent.is_dir()):
        parser.error('--report requires an absolute path with an existing parent directory')
    if any(path and not path.is_absolute() for path in (args.ghidra_home,args.java_home)):
        parser.error('Ghidra/JDK paths must be absolute')
    report = {'status':'failed','real_release_lane':True}
    code = 1
    try:
        report.update(prerequisite_report(args))
        with tempfile.TemporaryDirectory(prefix='rea-mcp-smoke-') as directory:
            asyncio.run(acceptance(args,report,Path(directory)))
        code = 0
    except (Exception, KeyboardInterrupt) as error:
        report['status'] = 'failed'
        report['error'] = f'{type(error).__name__}: {error}'
        print(report['error'],file=sys.stderr)
    payload = json.dumps(report,ensure_ascii=False,indent=2,default=str)+'\n'
    if args.report:
        args.report.write_text(payload)
    else:
        print(payload,end='')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
