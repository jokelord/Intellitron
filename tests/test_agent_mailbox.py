"""Unit tests for AgentMailbox identity, capacity, queues, and lifecycle races (T2)."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from backend.agent.agent_mailbox import (
    AgentMailbox,
    Capacity,
    Endpoint,
    Envelope,
    Reservation,
    SendReceipt,
)
from backend.config import AgentMailboxConfig


def _make_mailbox(limit: int = 3, *, max_pending: int = 64, max_chars: int = 4096):
    owner = SimpleNamespace(name="manager")
    cfg = AgentMailboxConfig(
        max_pending_messages_per_recipient=max_pending,
        max_message_chars=max_chars,
    )
    return owner, AgentMailbox(owner=owner, run_id="run-1", limit=limit, config=cfg)


def test_reserve_in_order_across_steps():
    _owner, mailbox = _make_mailbox(limit=3)

    # Duplicate child_id in one step: every occurrence is rejected, zero slots consumed.
    dup_decisions = mailbox.reserve("d0", [("c1", "worker-a"), ("c2", "worker-a")])
    assert [d.status for d in dup_decisions] == ["rejected", "rejected"]
    assert all(d.assignment_id is None for d in dup_decisions)
    assert all(d.capacity is not None and d.capacity.active == 0 and d.capacity.available == 3 for d in dup_decisions)
    assert mailbox.snapshot().admission_rejected == 2

    # Reserve two children in step 1.
    first = mailbox.reserve("d1", [("c1", "reader-a"), ("c2", "reader-b")])
    assert [d.status for d in first] == ["reserved", "reserved"]
    assert first[0].assignment_id != first[1].assignment_id
    # Decision-time capacity snapshot is frozen onto each Reservation.
    assert first[0].capacity is not None
    assert (first[0].capacity.active, first[0].capacity.available, first[0].capacity.limit) == (2, 1, 3)

    child_a = SimpleNamespace(name="child-a")
    child_b = SimpleNamespace(name="child-b")
    ep_a = mailbox.activate(first[0].assignment_id, child_a)
    ep_b = mailbox.activate(first[1].assignment_id, child_b)
    mailbox.mark_running(first[0].assignment_id, child_a)
    mailbox.mark_running(first[1].assignment_id, child_b)

    # Step 2: busy name rejected as child_busy with active_assignment_id;
    # remaining quota is 1, so only the first eligible candidate gets reserved and the second is skipped.
    step2 = mailbox.reserve(
        "d2",
        [("c3", "reader-a"), ("c4", "reader-c"), ("c5", "reader-d")],
    )
    assert [d.status for d in step2] == ["child_busy", "reserved", "skipped"]
    assert step2[0].active_assignment_id == first[0].assignment_id
    decisions = step2[1:]
    assert [d.status for d in decisions] == ["reserved", "skipped"]

    # Frozen decision snapshot reflects active=3, available=0 even if reader-a settles right after!
    frozen_step2_cap = step2[1].capacity
    assert frozen_step2_cap is not None
    assert frozen_step2_cap.active + frozen_step2_cap.available == frozen_step2_cap.limit == 3
    assert (frozen_step2_cap.active, frozen_step2_cap.available) == (3, 0)

    # Settle reader-a; skipped reader-d is NOT backfilled, and frozen snapshot remains unchanged.
    assert mailbox.settle(first[0].assignment_id, "completed", "A done", "", child_run=child_a)
    assert (frozen_step2_cap.active, frozen_step2_cap.available) == (3, 0)
    snapshot = mailbox.snapshot()
    assert snapshot.active + snapshot.available == snapshot.limit == 3
    assert (snapshot.active, snapshot.available, snapshot.completed) == (2, 1, 1)

    # Rollback reader-c frees its slot without counting as terminal.
    assert mailbox.rollback(step2[1].assignment_id) is True
    assert mailbox.rollback(step2[1].assignment_id) is False
    snap_after_rb = mailbox.snapshot()
    assert (snap_after_rb.active, snap_after_rb.available, snap_after_rb.completed, snap_after_rb.failed) == (1, 2, 1, 0)
    assert ep_a.assignment_id == first[0].assignment_id
    assert ep_b.assignment_id == first[1].assignment_id


def test_assignment_address_survives_name_reuse_safely():
    _owner1, mailbox1 = _make_mailbox(limit=3)
    _owner2, mailbox2 = _make_mailbox(limit=3)

    # Same child name and same call ID across two independent managers.
    [r1] = mailbox1.reserve("d1", [("c1", "reader-a")])
    [r2] = mailbox2.reserve("d1", [("c1", "reader-a")])
    c1 = SimpleNamespace(name="m1-child-a")
    c2 = SimpleNamespace(name="m2-child-a")
    ep1 = mailbox1.activate(r1.assignment_id, c1)
    ep2 = mailbox2.activate(r2.assignment_id, c2)

    # Cross-manager targeting fails with invalid_target.
    foreign = mailbox1.send(
        mailbox1.manager,
        r2.assignment_id,
        "instruction",
        "cross-manager attempt",
        send_key=("run-1", 1, "s-foreign"),
    )
    assert foreign.status == "invalid_target"

    # Spoofed endpoint from another mailbox fails with invalid_target.
    spoofed = mailbox1.send(
        ep2,
        r1.assignment_id,
        "progress",
        "spoofed child",
        send_key=("run-1", 1, "s-spoof"),
    )
    assert spoofed.status == "invalid_target"

    # Stale child_run object rejected on settle.
    assert mailbox1.settle(r1.assignment_id, "completed", "wrong owner", "", child_run=c2) is False
    assert mailbox1.settle(r1.assignment_id, "completed", "first report", "", child_run=c1) is True

    # Reuse the exact same child_id AND same call_id "c1" in a later step.
    [previous] = [r1]
    [new_assignment] = mailbox1.reserve("d2", [("c1", "reader-a")])
    assert new_assignment.status == "reserved"
    assert new_assignment.assignment_id != previous.assignment_id
    c1_v2 = SimpleNamespace(name="m1-child-a-v2")
    ep1_v2 = mailbox1.activate(new_assignment.assignment_id, c1_v2)

    # Late send to old assignment gets assignment_closed and NEVER lands in new assignment's inbox.
    late = mailbox1.send(
        mailbox1.manager,
        previous.assignment_id,
        "instruction",
        "too late for v1",
        send_key=("run-1", 2, "s-late"),
    )
    assert late.status == "assignment_closed"
    assert not ep1_v2.inbox.has_pending()

    # Settle second assignment produces distinct result even with reused call_id "c1".
    assert mailbox1.settle(new_assignment.assignment_id, "completed", "second report", "", child_run=c1_v2) is True
    ready = mailbox1.manager.inbox.take_ready()
    envelopes = [item.payload for item in ready if isinstance(item.payload, Envelope)]
    assert [e.assignment_id for e in envelopes] == [previous.assignment_id, new_assignment.assignment_id]
    assert [e.body for e in envelopes] == ["first report", "second report"]
    assert ep1 is not ep1_v2


def test_send_before_close_or_close_before_send():
    # Ordering 1: manager instruction arrives before child tries to finalize -> finalize blocked.
    _owner, mailbox = _make_mailbox(limit=2)
    [res] = mailbox.reserve("d1", [("c1", "worker-b")])
    child = SimpleNamespace(name="b")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.mark_running(res.assignment_id, child)

    r_send = mailbox.send(
        mailbox.manager,
        res.assignment_id,
        "instruction",
        "check legacy too",
        send_key=("run-1", 1, "m-send-1"),
    )
    assert r_send.status == "queued"
    assert mailbox.try_finalize(child_ep) is False

    # Drain & ack the instruction -> now finalize succeeds and closes input.
    items = child_ep.inbox.take_ready()
    assert len(items) == 1
    assert mailbox.try_finalize(child_ep) is False  # claimed but unacked still blocks!
    child_ep.inbox.ack(items[0].seq)
    assert mailbox.try_finalize(child_ep) is True

    late = mailbox.send(
        mailbox.manager,
        res.assignment_id,
        "instruction",
        "after finalize",
        send_key=("run-1", 2, "m-send-2"),
    )
    assert late.status == "assignment_closed"

    # Concurrent race between send and try_finalize: strictly one wins.
    for _ in range(25):
        _, mb = _make_mailbox(limit=2)
        [r] = mb.reserve("d1", [("c1", "worker-race")])
        ch = SimpleNamespace(name="race")
        ch_ep = mb.activate(r.assignment_id, ch)
        mb.mark_running(r.assignment_id, ch)
        barrier = threading.Barrier(2)
        outcome: dict[str, bool] = {}

        def _do_send():
            barrier.wait()
            rec = mb.send(
                mb.manager,
                r.assignment_id,
                "instruction",
                "race msg",
                send_key=("run-1", 1, "race-send"),
            )
            outcome["instruction_admitted"] = rec.status == "queued"

        def _do_finalize():
            barrier.wait()
            outcome["final_accepted"] = mb.try_finalize(ch_ep)

        t1 = threading.Thread(target=_do_send)
        t2 = threading.Thread(target=_do_finalize)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        instruction_admitted = outcome["instruction_admitted"]
        final_accepted = outcome["final_accepted"]
        assert (instruction_admitted, final_accepted) in {(True, False), (False, True)}


def test_queue_limits_and_retry_identity():
    _owner, mailbox = _make_mailbox(limit=2, max_pending=2, max_chars=8)
    [res] = mailbox.reserve("d1", [("c1", "reader-b")])
    child = SimpleNamespace(name="b")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.mark_running(res.assignment_id, child)

    # Blank body rejected.
    blank = mailbox.send(
        child_ep, res.assignment_id, "progress", "   \n\t ", send_key=("run-1", 1, "k-blank")
    )
    assert blank.status == "invalid_message"

    # Unicode code point count including whitespace: 8 chars ok, 9 chars rejected.
    exact8 = mailbox.send(
        child_ep, res.assignment_id, "progress", "a b c d ", send_key=("run-1", 1, "k-8")
    )
    assert exact8.status == "queued"
    assert exact8.message_id is not None

    too_long = mailbox.send(
        child_ep, res.assignment_id, "progress", "123456789", send_key=("run-1", 1, "k-9")
    )
    assert too_long.status == "message_too_long"

    # Identical retry under same send_key returns exact original receipt without double-queuing.
    retry_exact = mailbox.send(
        child_ep, res.assignment_id, "progress", "a b c d ", send_key=("run-1", 1, "k-8")
    )
    assert retry_exact == exact8
    assert mailbox.manager.inbox.pending_count() == 1

    # Changed arguments under the same send_key are rejected.
    with pytest.raises(ValueError):
        mailbox.send(
            child_ep, res.assignment_id, "progress", "diff msg", send_key=("run-1", 1, "k-8")
        )

    # Identical text under a new send_key creates a second distinct message.
    second = mailbox.send(
        child_ep, res.assignment_id, "question", "a b c d ", send_key=("run-1", 1, "k-8-b")
    )
    assert second.status == "queued"
    assert second.message_id != exact8.message_id
    assert mailbox.manager.inbox.pending_count() == 2

    # Third ordinary message hits mailbox_full (even after take_ready before ack!).
    full = mailbox.send(
        child_ep, res.assignment_id, "progress", "third", send_key=("run-1", 2, "k-full")
    )
    assert full.status == "mailbox_full"

    claimed = mailbox.manager.inbox.take_ready()
    assert len(claimed) == 2
    still_full = mailbox.send(
        child_ep, res.assignment_id, "progress", "still", send_key=("run-1", 2, "k-full-2")
    )
    assert still_full.status == "mailbox_full"

    # Invalid reply_to (pointing to unknown ID or own message) rejected.
    bad_reply = mailbox.send(
        mailbox.manager,
        res.assignment_id,
        "reply",
        "ok",
        send_key=("run-1", 2, "m-bad-reply"),
        reply_to="nonexistent-msg",
    )
    assert bad_reply.status == "invalid_reply_to"

    # Valid reply_to pointing to child's question succeeds.
    good_reply = mailbox.send(
        mailbox.manager,
        res.assignment_id,
        "reply",
        "yes!",
        send_key=("run-1", 2, "m-good-reply"),
        reply_to=second.message_id,
    )
    assert good_reply.status == "queued"

    # Reserved terminal channel STILL fits even while manager ordinary inbox is full!
    # Also unacked downlink message good_reply triggers delivery_failed before result.
    assert mailbox.settle(res.assignment_id, "timeout", "", "Child timed out", child_run=child) is True
    all_ready = mailbox.manager.inbox.take_ready()
    envelopes = [item.payload for item in all_ready if isinstance(item.payload, Envelope)]
    assert [e.kind for e in envelopes] == ["progress", "question", "delivery_failed", "result"]
    assert envelopes[2].failed_message_ids == (good_reply.message_id,)
    assert envelopes[3].status == "timeout"

    # Ack frees ordinary capacity.
    for item in all_ready:
        mailbox.manager.inbox.ack(item.seq)
    assert not mailbox.manager.inbox.has_pending()


def test_question_does_not_block_final():
    _owner, mailbox = _make_mailbox(limit=2)
    [res] = mailbox.reserve("d1", [("c1", "reader-b")])
    child = SimpleNamespace(name="b")
    child_ep = mailbox.activate(res.assignment_id, child)
    mailbox.mark_running(res.assignment_id, child)

    q = mailbox.send(
        child_ep,
        res.assignment_id,
        "question",
        "Need legacy?",
        send_key=("run-1", 1, "q1"),
    )
    assert q.status == "queued"

    # Child can immediately finalize without waiting for manager's reply.
    assert mailbox.try_finalize(child_ep) is True
    assert mailbox.settle(res.assignment_id, "completed", "Done without reply", "", child_run=child) is True

    # Manager cannot finalize until it drains and acks BOTH the question AND the result.
    assert mailbox.try_finalize(mailbox.manager) is False
    batch = mailbox.manager.inbox.take_ready()
    envelopes = [item.payload for item in batch if isinstance(item.payload, Envelope)]
    assert [e.kind for e in envelopes] == ["question", "result"]
    assert mailbox.try_finalize(mailbox.manager) is False
    for item in batch:
        mailbox.manager.inbox.ack(item.seq)
    assert mailbox.try_finalize(mailbox.manager) is True


def test_mailbox_message_ids_are_unique_across_instances():
    """Audit CRITICAL-1: distinct AgentMailbox runs never generate colliding message IDs."""
    _, mb1 = _make_mailbox(limit=2)
    _, mb2 = _make_mailbox(limit=2)
    [r1] = mb1.reserve("d1", [("c1", "worker-a")])
    [r2] = mb2.reserve("d2", [("c2", "worker-a")])
    c1, c2 = SimpleNamespace(name="a1"), SimpleNamespace(name="a2")
    ep1 = mb1.activate(r1.assignment_id, c1)
    ep2 = mb2.activate(r2.assignment_id, c2)
    s1 = mb1.send(ep1, r1.assignment_id, "progress", "turn1", send_key=("run-turn-1", 1, "s1"))
    s2 = mb2.send(ep2, r2.assignment_id, "progress", "turn2", send_key=("run-turn-2", 1, "s1"))
    assert s1.status == "queued" and s2.status == "queued"
    assert s1.message_id != s2.message_id
    mb1.settle(r1.assignment_id, "completed", "rep1", "", child_run=c1)
    mb2.settle(r2.assignment_id, "completed", "rep2", "", child_run=c2)
    ids1 = {item.payload.message_id for item in mb1.manager.inbox.take_ready()}
    ids2 = {item.payload.message_id for item in mb2.manager.inbox.take_ready()}
    assert ids1.isdisjoint(ids2)


def test_record_admission_rejection_and_reserve_preflight_rejected():
    """Audit MEDIUM-7: preflight rejections are recorded in frozen decision capacity."""
    _, mb = _make_mailbox(limit=2)
    cap_only = mb.record_admission_rejection(2)
    assert cap_only.admission_rejected == 2
    assert cap_only.available == 2

    [r_ok] = mb.reserve("d1", [("c1", "worker-a")], preflight_rejected=1)
    assert r_ok.status == "reserved"
    assert r_ok.capacity is not None
    assert r_ok.capacity.admission_rejected == 3
    assert r_ok.capacity.active == 1 and r_ok.capacity.available == 1
