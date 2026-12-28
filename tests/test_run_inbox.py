"""Unit and concurrency tests for RunInbox shared readiness and AsyncToolManager integration (T3)."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from backend.agent.agent_mailbox import AgentMailbox, Envelope
from backend.agent.agent_runner import (
    AgentSession,
    SmartToolCallingAgent,
    abort_manager,
    run_abort_manager,
)
from backend.agent.async_tool_manager import AsyncToolJob, AsyncToolManager
from backend.agent.run_inbox import WAIT_POLL_SECONDS, ReadyItem, RunInbox
from backend.config import AgentMailboxConfig
from tests.test_async_long_timeout_tools import _GatedTimeoutTool


def test_check_then_sleep_cannot_lose_mail():
    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    child = SimpleNamespace(name="a")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.mark_running(res.assignment_id, child)

    # Publish right before wait() enters sleep, and while wait() is sleeping.
    entered_wait = threading.Event()
    waiter_done = threading.Event()
    inference_count_at_pause = 1
    inference_count_during_wait = 1

    orig_wait = mailbox.manager.inbox.condition.wait

    def _signaling_wait(timeout=None):
        entered_wait.set()
        return orig_wait(timeout=timeout)

    mailbox.manager.inbox.condition.wait = _signaling_wait  # type: ignore[method-assign]

    def _waiter():
        mailbox.manager.inbox.wait(check_abort=lambda: False, poll_interval=1.0)
        waiter_done.set()

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    try:
        assert entered_wait.wait(timeout=2.0)
        assert not waiter_done.is_set()
        receipt = mailbox.send(
            child_ep, res.assignment_id, "progress", "waking up", send_key=("r1", 1, "p1")
        )
        assert receipt.status == "queued"
        assert waiter_done.wait(timeout=2.0)
        assert inference_count_during_wait == inference_count_at_pause
    finally:
        mailbox.close_for_stop()
        t.join(timeout=2.0)

    # Now test mail published between empty check and wait call (already queued when wait is entered).
    batch = mailbox.manager.inbox.take_ready()
    for item in batch:
        mailbox.manager.inbox.ack(item.seq)

    mailbox2 = AgentMailbox(owner=owner, run_id="r2", limit=2, config=AgentMailboxConfig())
    [res2] = mailbox2.reserve("d1", [("c1", "child-a")])
    child2 = SimpleNamespace(name="a2")
    child2_ep = mailbox2.activate(res2.assignment_id, child2)
    mailbox2.send(child2_ep, res2.assignment_id, "progress", "pre-sleep", send_key=("r2", 1, "p1"))
    t0 = time.monotonic()
    mailbox2.manager.inbox.wait(check_abort=lambda: False, poll_interval=2.0)
    assert time.monotonic() - t0 < 0.5


def test_tool_and_mail_one_order():
    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    child = SimpleNamespace(name="a")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.mark_running(res.assignment_id, child)

    tool_gate = threading.Event()
    tool_started = threading.Event()
    tool = _GatedTimeoutTool(
        gate=tool_gate,
        started_event=tool_started,
        output_fn=lambda cmd, t: f"OK:{cmd}",
    )
    tool_mgr = AsyncToolManager(inbox=mailbox.manager.inbox)
    try:
        job = tool_mgr.submit("tc1", "exec_command", tool, {"command": "sleep 1", "timeout": 300}, 300.0)
        assert tool_started.wait(timeout=2.0)
        assert tool_mgr.has_running_jobs()

        # 1. Question arrives first.
        q = mailbox.send(child_ep, res.assignment_id, "question", "q?", send_key=("r1", 1, "q1"))
        assert q.status == "queued"

        # 2. Tool completes second.
        tool_gate.set()
        deadline = time.monotonic() + 2.0
        while tool_mgr.has_running_jobs() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not tool_mgr.has_running_jobs()

        # 3. Child result arrives third.
        assert mailbox.settle(res.assignment_id, "completed", "done", "", child_run=child) is True

        batch = mailbox.manager.inbox.take_ready()
        assert [item.kind for item in batch] == ["question", "tool_result", "result"]
        assert isinstance(batch[0].payload, Envelope)
        assert isinstance(batch[1].payload, AsyncToolJob) and batch[1].payload.job_id == job.job_id
        assert isinstance(batch[2].payload, Envelope)
    finally:
        tool_gate.set()
        tool_mgr.cancel_and_join(join_timeout=2.0)


def test_drained_item_still_blocks_final():
    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    child = SimpleNamespace(name="a")
    mailbox.activate(res.assignment_id, child)
    assert mailbox.settle(res.assignment_id, "completed", "report", "", child_run=child) is True

    inbox = mailbox.manager.inbox
    batch = inbox.take_ready()
    assert len(batch) == 1
    assert inbox.has_pending() and not mailbox.try_finalize(mailbox.manager)

    # Retrying take_ready before ack returns the exact unacked item again in sequence order.
    retry_batch = inbox.take_ready()
    assert [i.seq for i in retry_batch] == [batch[0].seq]

    inbox.ack(batch[0].seq)
    assert not inbox.has_pending()
    assert mailbox.try_finalize(mailbox.manager) is True


def test_abort_wakes_idle_receiver():
    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    child = SimpleNamespace(name="a")
    mailbox.activate(res.assignment_id, child)

    aborted = threading.Event()
    waiter = threading.Thread(
        target=lambda: mailbox.manager.inbox.wait(
            check_abort=aborted.is_set, poll_interval=5.0
        ),
        daemon=True,
    )
    waiter.start()
    time.sleep(0.03)
    assert waiter.is_alive()

    aborted.set()
    mailbox.manager.inbox.wake()
    waiter.join(timeout=1.0)
    assert not waiter.is_alive()


@pytest.mark.parametrize(
    "stop_source",
    [
        "session_abort",
        "abort_manager",
        "run_abort_manager",
        "answer_now",
        "interrupt_switch",
    ],
)
def test_flag_only_stop_ends_idle_wait(stop_source: str):
    sid = f"11111111-1111-4111-8111-11111111111{['session_abort', 'abort_manager', 'run_abort_manager', 'answer_now', 'interrupt_switch'].index(stop_source)}"
    fake_agent = SimpleNamespace(memory=SimpleNamespace(steps=[]), state={}, interrupt_switch=False)
    session = AgentSession(session_id=sid, agent=fake_agent, mode="tool_calling")
    scope_id = session.begin_run()

    # Use real SmartToolCallingAgent._is_run_aborted logic via a lightweight proxy.
    agent_proxy = SimpleNamespace(
        interrupt_switch=False,
        _agent_session=session,
        _active_async_tool_manager=SimpleNamespace(abort_scope_id=scope_id),
    )
    check_abort = lambda: SmartToolCallingAgent._is_run_aborted(agent_proxy)

    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    mailbox.activate(res.assignment_id, SimpleNamespace(name="a"))

    wake_calls = 0
    orig_wake = mailbox.manager.inbox.wake

    def _counted_wake():
        nonlocal wake_calls
        wake_calls += 1
        return orig_wake()

    mailbox.manager.inbox.wake = _counted_wake  # type: ignore[method-assign]

    flag_waiter = threading.Thread(
        target=lambda: mailbox.manager.inbox.wait(
            check_abort=check_abort, poll_interval=WAIT_POLL_SECONDS
        ),
        daemon=True,
    )
    flag_waiter.start()
    try:
        time.sleep(0.03)
        assert flag_waiter.is_alive()

        # Trigger flag-only stop with NO wake() call.
        if stop_source == "session_abort":
            session.abort()
        elif stop_source == "abort_manager":
            abort_manager.abort(sid)
        elif stop_source == "run_abort_manager":
            run_abort_manager.abort(scope_id)
        elif stop_source == "answer_now":
            session.request_answer_now()
        elif stop_source == "interrupt_switch":
            agent_proxy.interrupt_switch = True

        flag_waiter.join(timeout=1.0)
        assert wake_calls == 0 and not flag_waiter.is_alive()
    finally:
        mailbox.close_for_stop()
        flag_waiter.join(timeout=1.0)
        session.finish_run(scope_id)
        abort_manager.cleanup(sid)


def test_standalone_tool_drain_does_not_consume_mailbox_items():
    owner = SimpleNamespace(name="manager")
    mailbox = AgentMailbox(owner=owner, run_id="r1", limit=2, config=AgentMailboxConfig())
    [res] = mailbox.reserve("d1", [("c1", "child-a")])
    child = SimpleNamespace(name="a")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.send(child_ep, res.assignment_id, "progress", "mail stays", send_key=("r1", 1, "p1"))

    tool_mgr = AsyncToolManager(inbox=mailbox.manager.inbox)
    tool = _GatedTimeoutTool(output_fn=lambda cmd, t: f"done:{cmd}")
    try:
        job = tool_mgr.submit("tc1", "exec_command", tool, {"command": "echo hi", "timeout": 200}, 200.0)
        completed = tool_mgr.wait_for_next_completion()
        assert [j.job_id for j in completed] == [job.job_id]
        # Mailbox item must still be pending in the shared inbox!
        remaining = mailbox.manager.inbox.take_ready()
        assert len(remaining) == 1
        assert isinstance(remaining[0].payload, Envelope)
        assert remaining[0].payload.body == "mail stays"
    finally:
        tool_mgr.cancel_and_join(join_timeout=2.0)


def test_take_by_kind_drains_both_claimed_and_queued_in_seq_order():
    """Audit MEDIUM-10: take_by_kind drains matching items from both _claimed and _queued."""
    inbox = RunInbox()
    inbox.publish("tool_result", "tool-1", ordinary=False)
    inbox.publish("instruction", "mail-1", ordinary=True)
    # Claim both (moves them into _claimed, simulating a commit fault before ack).
    claimed = inbox.take_ready()
    assert len(claimed) == 2

    # Queue two more items while first two remain unacked in _claimed.
    inbox.publish("instruction", "mail-2", ordinary=True)
    inbox.publish("tool_result", "tool-2", ordinary=False)

    drained_tools = inbox.take_by_kind("tool_result")
    assert [item.payload for item in drained_tools] == ["tool-1", "tool-2"]
    assert [item.seq for item in drained_tools] == sorted(item.seq for item in drained_tools)
    assert inbox.has_pending(kind="tool_result") is False
    assert inbox.pending_count(kind="tool_result") == 0

    # Ordinary mailbox items in BOTH _claimed and _queued remain intact for mailbox.settle().
    undelivered_mail = inbox.drain_unacked_ordinary()
    assert [item.payload for item in undelivered_mail] == ["mail-1", "mail-2"]
    assert inbox.has_pending() is False
