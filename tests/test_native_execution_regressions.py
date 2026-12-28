"""Native transcript -> resolver -> production execution/memory regressions.

Only the external child worker is replaced. Schema resolution, dispatch
admission, orchestration, timeline, and canonical result serialization are real.
"""
from copy import deepcopy
from types import SimpleNamespace
import threading

import pytest
from smolagents.memory import ActionStep
from smolagents.models import ChatMessage
from smolagents.monitoring import Timing
from smolagents.tools import Tool

from backend.agent.agent_runner import AgentRunner, AgentSession
from backend.agent.text_tool_protocol import TextToolProtocolError
from backend.config import get_config
from backend.security.capabilities import build_session_capability
from backend.session_hub_runtime import SessionHubRuntime


class LiteralRead(Tool):
    name = 'literal_read'
    description = 'Return the original named file contents.'
    inputs = {'file_path': {'type': 'string', 'description': 'The exact file path.'}}
    output_type = 'string'

    def __init__(self, contents):
        super().__init__()
        self.contents = contents
        self.reads = []
        self.lock = threading.Lock()

    def forward(self, file_path: str) -> str:
        with self.lock:
            self.reads.append(file_path)
        return self.contents[file_path]


@pytest.fixture
def native_manager(tmp_path):
    config = deepcopy(get_config())
    config.model.model_type = 'text'
    config.agent.entry_agent_name = 'manager_agent'
    config.agent.enabled_agent_profiles = ['manager_agent', 'basic_agent']
    config.agent.manager_agent_max_parallel_children = 2
    config.agent.manager_agent_child_event_buffer_limit = 5000
    config.agent.session_temp_base_dir = str(tmp_path / 'sessions')
    config.inference.tool_protocol = 'qwen35-native'
    # No inference is performed: the input is an already captured transcript.
    runner = AgentRunner(SimpleNamespace(), config, session_hub_runtime=SessionHubRuntime())
    session = AgentSession(session_id='native-regression-manager', agent=None, mode='tool_calling',
        capability=build_session_capability(config, session_id='native-regression-manager', mode='tool_calling'),
        tool_configuration_snapshot=runner.default_tool_configuration_snapshot,
        current_agent_name='manager_agent', tool_protocol='qwen35-native')
    runner.sessions.put(session)
    agent = runner._build_profile_agent('manager_agent', session=session)
    session.agent = agent
    starts = []

    async def child_worker(child_run, child_session):
        starts.append(child_run.child_name)
        return 'report for ' + child_run.child_name

    runner._run_child_agent_to_final_report = child_worker
    from backend.agent.agent_mailbox import AgentMailbox
    mailbox = AgentMailbox(
        owner=session,
        run_id='native-regression-run',
        limit=config.agent.manager_agent_max_parallel_children,
        config=config.agent.mailbox,
    )
    agent._active_mailbox = mailbox
    agent._active_mailbox_endpoint = mailbox.manager
    agent._assignments_pending_receipt = set()
    agent._assignment_receipt_recorded = set()
    agent._assignment_progress = {}
    agent._dispatch_groups = {}
    agent._active_child_workers = {}
    session._active_mailbox = mailbox
    try:
        yield runner, session, agent, starts
    finally:
        runner._close_mailbox_run(mailbox, workers=agent._active_child_workers, cancel=True)
        session._active_mailbox = None
        agent._active_mailbox = None
        agent._active_mailbox_endpoint = None


def drain_child_results(agent, expected_count: int, timeout: float = 5.0):
    import time
    inbox = agent._active_mailbox_endpoint.inbox
    collected = []
    deadline = time.monotonic() + timeout
    while len([o for o in collected if getattr(o, 'envelope', None) is not None and o.envelope.kind == 'result']) < expected_count:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f'timed out waiting for {expected_count} child results, got {len(collected)}'
        ready = inbox.take_ready()
        if ready:
            collected.extend(agent._commit_ready_items(ready))
        else:
            inbox.wait(check_abort=lambda: time.monotonic() >= deadline)
    return collected


def block(name, arguments):
    # Hand-built fixture, independent of the production codec.
    return '<tool_call>\n<function=' + name + '>\n' + ''.join(
        '<parameter=' + key + '>\n' + value + '\n</parameter>\n'
        for key, value in arguments.items()) + '</function>\n</tool_call>'


def dispatch(child_id):
    return block('dispatching_parallel_agent', {'child_id': child_id,
        'task': 'Inspect independent source for ' + child_id + ' and report all findings.'})


def resolve_and_execute(agent, transcript):
    resolution = agent.model._resolve_assistant_control(transcript, None, agent.tools_and_managed_agents)
    assert resolution.source == 'native'
    message = ChatMessage(role='assistant', content=transcript, tool_calls=list(resolution.tool_calls))
    step = ActionStep(step_number=1, timing=Timing(start_time=0., end_time=.1),
        model_output=transcript, model_output_message=message)
    # This is the same production retention operation performed by _step_stream
    # immediately after resolving accepted calls, before process_tool_calls.
    agent._retain_native_output(step, transcript)
    events = list(agent.process_tool_calls(message, step))
    agent.memory.steps.append(step)
    return resolution, step, events


def tool_messages(agent):
    return [message for message in agent.write_memory_to_messages() if message.role == 'tool']


def one_stage(events):
    plans = [event for event in events if isinstance(event, dict) and event.get('type') == 'orchestration_plan']
    assert len(plans) == 1
    assert len(plans[0]['stages']) == 1
    return plans[0]['stages'][0]


def test_native_same_name_tool_results_keep_ids_original_whitespace_and_order(native_manager):
    runner, session, agent, starts = native_manager
    first = ' \n    def f():\n        return True\n\n '
    second = '\t  second file\r\n  '
    reader = LiteralRead({'/tmp/first': first, '/tmp/second': second})
    agent.tools[reader.name] = reader
    transcript = block(reader.name, {'file_path': '/tmp/first'}) + '\n' + block(reader.name, {'file_path': '/tmp/second'})
    resolution, step, events = resolve_and_execute(agent, transcript)
    ids = [call.id for call in resolution.tool_calls]
    assert len(set(ids)) == 2
    stage = one_stage(events)
    assert stage['parallel'] is True
    assert [item['call_id'] for item in stage['tools']] == ids
    assert sorted(reader.reads) == ['/tmp/first', '/tmp/second']
    messages = agent.write_memory_to_messages()
    assistant = next(message for message in messages if message.role == 'assistant')
    assert [call['id'] for call in assistant.tool_calls] == ids
    assert assistant.content == ''
    results = tool_messages(agent)
    assert [(m.tool_call_id, m.name, m.content) for m in results] == [
        (ids[0], 'literal_read', first), (ids[1], 'literal_read', second)]


@pytest.mark.parametrize('bad_tail', [
    '<tool_call><function=unknown></function></tool_call>',
    '<tool_call><function=literal_read><parameter=file_path>x',
    block('literal_read', {'file_path': '/tmp/second', 'extra': 'unsupported'}),
])
def test_native_invalid_later_batch_executes_no_earlier_tool_or_child(native_manager, bad_tail):
    runner, session, agent, starts = native_manager
    reader = LiteralRead({'/tmp/first': 'must never be read'})
    agent.tools[reader.name] = reader
    transcript = block(reader.name, {'file_path': '/tmp/first'}) + '\n' + dispatch('valid-child') + '\n' + bad_tail
    with pytest.raises(TextToolProtocolError):
        resolve_and_execute(agent, transcript)
    assert reader.reads == []
    assert starts == []
    assert runner.child_agent_runs == {}


def test_native_last_skipped_has_only_own_receipt(native_manager):
    runner, session, agent, starts = native_manager
    transcript = '\n'.join(dispatch(child) for child in ('child-one', 'child-two', 'child-three'))
    resolution, step, events = resolve_and_execute(agent, transcript)
    ids = [call.id for call in resolution.tool_calls]
    stage = one_stage(events)
    assert [item['call_id'] for item in stage['tools']] == ids
    results = tool_messages(agent)
    assert [message.tool_call_id for message in results] == ids
    assert [result.status for result in step.canonical_tool_results] == ['running', 'running', 'skipped']
    assert 'status=running' in results[0].content and 'assignment=' in results[0].content
    assert 'status=running' in results[1].content and 'assignment=' in results[1].content
    assert '[Dispatch skipped]' in results[2].content
    assert 'child=child-three' in results[2].content
    assert 'child-one' not in results[2].content.splitlines()[0]
    assert 'active=2' in results[2].content and 'available=0' in results[2].content
    assert 'report for child-one' not in results[2].content
    assert 'report for child-two' not in results[2].content

    drained = drain_child_results(agent, expected_count=2)
    assert set(starts) == {'child-one', 'child-two'}
    delivered_msgs = [o for o in drained if getattr(o, 'envelope', None) is not None]
    assert {m.envelope.sender for m in delivered_msgs} == {'child-one', 'child-two'}
    assert all(m.envelope.status == 'completed' for m in delivered_msgs)
    done_events = [e for e in [*events, *drained] if isinstance(e, dict) and e.get('type') == 'orchestration_done']
    assert len(done_events) == 1
    assert done_events[0]['completed'] == 2 and done_events[0]['skipped'] == 1
    running_ids = {event['call_id'] for event in session.timeline_events
        if event.get('kind') == 'manager_child_agent_update' and event.get('status') == 'running'}
    assert running_ids == set(ids[:2])


def test_native_duplicate_child_ids_start_zero_children_before_execution(native_manager):
    runner, session, agent, starts = native_manager
    resolution, step, events = resolve_and_execute(agent, dispatch('same-child') + '\n' + dispatch('same-child'))
    assert starts == []
    assert runner.child_agent_runs == {}
    assert [record.status for record in step.canonical_tool_results] == ['failed', 'failed']
    results = tool_messages(agent)
    assert len(results) == 2
    assert all('duplicate_child_id' in m.content for m in results)
    assert [call.id for call in step.tool_calls] == [call.id for call in resolution.tool_calls]


def test_failed_sibling_is_an_independent_result(native_manager):
    runner, session, agent, starts = native_manager

    async def child_worker(child_run, child_session):
        starts.append(child_run.child_name)
        if child_run.child_name == 'bad-child':
            raise RuntimeError('child worker exploded')
        return 'successful sibling report'

    runner._run_child_agent_to_final_report = child_worker
    resolution, step, events = resolve_and_execute(agent, dispatch('bad-child') + '\n' + dispatch('good-child'))
    ids = [call.id for call in resolution.tool_calls]
    assert [record.status for record in step.canonical_tool_results] == ['running', 'running']
    results = tool_messages(agent)
    assert [m.tool_call_id for m in results] == ids
    assert all('status=running' in m.content for m in results)

    drained = drain_child_results(agent, expected_count=2)
    assert set(starts) == {'bad-child', 'good-child'}
    by_sender = {
        o.envelope.sender: o
        for o in drained
        if getattr(o, 'envelope', None) is not None and o.envelope.kind == 'result'
    }
    assert set(by_sender) == {'bad-child', 'good-child'}
    assert by_sender['bad-child'].envelope.status == 'failed'
    assert 'child worker exploded' in by_sender['bad-child'].content
    assert by_sender['good-child'].envelope.status == 'completed'
    assert 'successful sibling report' in by_sender['good-child'].content
    done_events = [e for e in [*events, *drained] if isinstance(e, dict) and e.get('type') == 'orchestration_done']
    assert len(done_events) == 1
    assert done_events[0]['failed'] == 1 and done_events[0]['completed'] == 1
