"""In-process Agent Mailbox domain owning assignments, capacity, and queues.

This module intentionally does not import `agent_runner.py`. All mutable state
stays private inside `AgentMailbox` and is synchronized by one domain `RLock`
shared across every `Endpoint` and `RunInbox` in that manager run.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from backend.agent.run_inbox import ReadyItem, RunInbox
from backend.config import AgentMailboxConfig


ACTIVE_ASSIGNMENT_PHASES = frozenset(
    {"reserved", "starting", "running", "settling", "resetting"}
)
CLEANING_ASSIGNMENT_PHASES = frozenset({"settling", "resetting"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "timeout", "aborted"})

_MANAGER_SEND_KINDS = frozenset({"instruction", "reply"})
_CHILD_SEND_KINDS = frozenset({"progress", "question"})
_PHASE_ORDER = {
    "reserved": 0,
    "starting": 1,
    "running": 2,
    "settling": 3,
    "resetting": 4,
}


@dataclass(frozen=True)
class ActiveAssignmentView:
    """Immutable view of one active child assignment slot."""

    child_id: str
    assignment_id: str
    phase: str


@dataclass(frozen=True)
class Capacity:
    """Immutable snapshot of concurrency slots and cumulative outcomes."""

    limit: int
    active: int
    available: int
    active_assignments: tuple[ActiveAssignmentView, ...]
    completed: int
    failed: int
    timeout: int
    aborted: int
    admission_rejected: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class Reservation:
    """Immutable decision produced by AgentMailbox.reserve() for one dispatch call."""

    dispatch_id: str
    call_id: str
    child_id: str
    assignment_id: str | None
    status: str
    reason: str = ""
    active_assignment_id: str | None = None
    capacity: Capacity | None = None


@dataclass(frozen=True)
class Envelope:
    """Immutable mailbox message stamped with the receiver's delivery sequence."""

    message_id: str
    seq: int
    assignment_id: str
    kind: str
    sender: str
    recipient: str
    body: str
    reply_to: str | None = None
    dispatch_id: str | None = None
    call_id: str | None = None
    status: str | None = None
    error: str | None = None
    failed_message_ids: tuple[str, ...] = ()
    failure_reason: str | None = None


@dataclass(frozen=True)
class SendReceipt:
    """Immutable receipt returned by AgentMailbox.send()."""

    status: str
    message_id: str | None = None
    assignment_id: str | None = None
    error: str = ""
    reply_to: str | None = None


@dataclass(frozen=True)
class AssignmentInfo:
    """Immutable read-only metadata view of an assignment record."""

    assignment_id: str
    dispatch_id: str
    call_id: str
    child_id: str
    phase: str
    child_run: object | None
    input_closed: bool
    final_accepted: bool
    terminal_status: str | None


@dataclass
class _AssignmentRecord:
    assignment_id: str
    dispatch_id: str
    call_id: str
    child_id: str
    phase: str = "reserved"
    child_run: object | None = None
    endpoint: Endpoint | None = None
    input_closed: bool = False
    final_accepted: bool = False
    terminal_status: str | None = None


@dataclass(frozen=True)
class _MessageMeta:
    message_id: str
    assignment_id: str
    sender_role: str
    kind: str


class Endpoint:
    """Unforgeable participant handle bound by identity to one AgentMailbox."""

    __slots__ = ("_mailbox", "_owner", "_role", "_name", "_assignment_id", "_inbox")

    def __init__(
        self,
        *,
        mailbox: AgentMailbox,
        owner: object,
        role: str,
        name: str,
        assignment_id: str | None,
        inbox: RunInbox,
    ) -> None:
        if role not in ("manager", "child"):
            raise ValueError(f"invalid endpoint role: {role!r}")
        object.__setattr__(self, "_mailbox", mailbox)
        object.__setattr__(self, "_owner", owner)
        object.__setattr__(self, "_role", role)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_assignment_id", assignment_id)
        object.__setattr__(self, "_inbox", inbox)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Endpoint attributes are immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Endpoint attributes are immutable")

    @property
    def owner(self) -> object:
        return self._owner

    @property
    def role(self) -> str:
        return self._role

    @property
    def name(self) -> str:
        return self._name

    @property
    def assignment_id(self) -> str | None:
        return self._assignment_id

    @property
    def inbox(self) -> RunInbox:
        return self._inbox


class AgentMailbox:
    """Per-manager-run communication domain, slot ledger, and finalization barrier."""

    def __init__(
        self,
        owner: object,
        run_id: str,
        limit: int,
        config: AgentMailboxConfig,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        if not isinstance(config, AgentMailboxConfig):
            raise TypeError("config must be an AgentMailboxConfig")

        self._owner = owner
        self._run_id = run_id
        self._run_tag = uuid.uuid4().hex[:8]
        self._limit = limit
        self._config = config
        self._lock = threading.RLock()

        self._assignment_counter = 0
        self._message_counter = 0
        self._records: dict[str, _AssignmentRecord] = {}
        self._active_by_id: dict[str, _AssignmentRecord] = {}
        self._active_by_child_name: dict[str, _AssignmentRecord] = {}
        self._message_meta: dict[str, _MessageMeta] = {}
        self._envelopes: dict[str, Envelope] = {}
        self._send_dedup: dict[
            tuple[Endpoint, tuple[str, int, str]],
            tuple[tuple[str, str, str, str | None], SendReceipt],
        ] = {}

        self._completed_count = 0
        self._failed_count = 0
        self._timeout_count = 0
        self._aborted_count = 0
        self._admission_rejected_count = 0
        self._skipped_count = 0

        self._closed_for_stop = False
        self._manager_finalized = False

        self._manager_inbox = RunInbox(
            lock=self._lock,
            has_active_work_fn=self._has_active_assignments_locked,
        )
        self._manager = Endpoint(
            mailbox=self,
            owner=owner,
            role="manager",
            name="manager",
            assignment_id=None,
            inbox=self._manager_inbox,
        )

    @property
    def manager(self) -> Endpoint:
        return self._manager

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def config(self) -> AgentMailboxConfig:
        return self._config

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def closed_for_stop(self) -> bool:
        with self._lock:
            return self._closed_for_stop

    def _has_active_assignments_locked(self) -> bool:
        return bool(self._active_by_id)

    def _snapshot_locked(self) -> Capacity:
        active_views = tuple(
            ActiveAssignmentView(
                child_id=rec.child_id,
                assignment_id=rec.assignment_id,
                phase=rec.phase,
            )
            for rec in self._active_by_id.values()
        )
        active = len(active_views)
        available = max(0, self._limit - active)
        return Capacity(
            limit=self._limit,
            active=active,
            available=available,
            active_assignments=active_views,
            completed=self._completed_count,
            failed=self._failed_count,
            timeout=self._timeout_count,
            aborted=self._aborted_count,
            admission_rejected=self._admission_rejected_count,
            skipped=self._skipped_count,
        )

    @staticmethod
    def _record_to_info(record: _AssignmentRecord) -> AssignmentInfo:
        return AssignmentInfo(
            assignment_id=record.assignment_id,
            dispatch_id=record.dispatch_id,
            call_id=record.call_id,
            child_id=record.child_id,
            phase=record.phase,
            child_run=record.child_run,
            input_closed=record.input_closed,
            final_accepted=record.final_accepted,
            terminal_status=record.terminal_status,
        )

    def record_admission_rejection(self, count: int = 1) -> Capacity:
        """Increment admission rejection counter and return updated capacity snapshot."""
        with self._lock:
            if count > 0:
                self._admission_rejected_count += int(count)
            return self._snapshot_locked()

    def reserve(
        self,
        dispatch_id: str,
        candidates: Sequence[tuple[str, str]],
        *,
        preflight_rejected: int = 0,
    ) -> list[Reservation]:
        """Atomically validate and reserve slots for one model step's dispatch calls."""
        with self._lock:
            if preflight_rejected > 0:
                self._admission_rejected_count += int(preflight_rejected)
            if not candidates:
                return []

            if self._closed_for_stop or self._manager_finalized:
                self._admission_rejected_count += len(candidates)
                decision_capacity = self._snapshot_locked()
                return [
                    Reservation(
                        dispatch_id=dispatch_id,
                        call_id=call_id,
                        child_id=child_id,
                        assignment_id=None,
                        status="rejected",
                        reason="run_closed",
                        active_assignment_id=None,
                        capacity=decision_capacity,
                    )
                    for call_id, child_id in candidates
                ]

            name_counts: dict[str, int] = {}
            for _, child_id in candidates:
                name_counts[child_id] = name_counts.get(child_id, 0) + 1
            duplicate_names = {
                name for name, count in name_counts.items() if count > 1
            }

            remaining = max(0, self._limit - len(self._active_by_id))
            provisional: list[dict[str, Any]] = []

            for call_id, child_id in candidates:
                if child_id in duplicate_names:
                    self._admission_rejected_count += 1
                    provisional.append(
                        {
                            "dispatch_id": dispatch_id,
                            "call_id": call_id,
                            "child_id": child_id,
                            "assignment_id": None,
                            "status": "rejected",
                            "reason": "duplicate_child_id",
                            "active_assignment_id": None,
                        }
                    )
                    continue

                existing = self._active_by_child_name.get(child_id)
                if existing is not None:
                    self._admission_rejected_count += 1
                    provisional.append(
                        {
                            "dispatch_id": dispatch_id,
                            "call_id": call_id,
                            "child_id": child_id,
                            "assignment_id": None,
                            "status": "child_busy",
                            "reason": "active_assignment",
                            "active_assignment_id": existing.assignment_id,
                        }
                    )
                    continue

                if remaining <= 0:
                    self._skipped_count += 1
                    provisional.append(
                        {
                            "dispatch_id": dispatch_id,
                            "call_id": call_id,
                            "child_id": child_id,
                            "assignment_id": None,
                            "status": "skipped",
                            "reason": "capacity_limit",
                            "active_assignment_id": None,
                        }
                    )
                    continue

                self._assignment_counter += 1
                assignment_id = (
                    f"asgn-{self._assignment_counter}-{uuid.uuid4().hex[:8]}"
                )
                record = _AssignmentRecord(
                    assignment_id=assignment_id,
                    dispatch_id=dispatch_id,
                    call_id=call_id,
                    child_id=child_id,
                    phase="reserved",
                )
                self._records[assignment_id] = record
                self._active_by_id[assignment_id] = record
                self._active_by_child_name[child_id] = record
                remaining -= 1
                provisional.append(
                    {
                        "dispatch_id": dispatch_id,
                        "call_id": call_id,
                        "child_id": child_id,
                        "assignment_id": assignment_id,
                        "status": "reserved",
                        "reason": "",
                        "active_assignment_id": None,
                    }
                )

            decision_capacity = self._snapshot_locked()
            return [
                Reservation(**entry, capacity=decision_capacity)
                for entry in provisional
            ]

    def activate(self, assignment_id: str, child_run: object) -> Endpoint:
        """Bind a reserved assignment to its exact child_run object and create its endpoint."""
        with self._lock:
            if self._closed_for_stop or self._manager_finalized:
                raise RuntimeError("AgentMailbox is closed for activation")
            record = self._active_by_id.get(assignment_id)
            if record is None:
                raise KeyError(f"Unknown or inactive assignment_id: {assignment_id!r}")
            if record.phase != "reserved":
                raise RuntimeError(
                    f"Assignment {assignment_id!r} cannot be activated from phase {record.phase!r}"
                )
            child_inbox = RunInbox(lock=self._lock)
            endpoint = Endpoint(
                mailbox=self,
                owner=child_run,
                role="child",
                name=record.child_id,
                assignment_id=assignment_id,
                inbox=child_inbox,
            )
            record.child_run = child_run
            record.endpoint = endpoint
            record.phase = "starting"
            return endpoint

    def mark_running(
        self,
        assignment_id: str,
        child_run: object | None = None,
    ) -> bool:
        """Transition an activated assignment from starting to running."""
        with self._lock:
            record = self._active_by_id.get(assignment_id)
            if record is None:
                return False
            if child_run is not None and record.child_run is not child_run:
                return False
            if record.phase != "starting":
                return False
            record.phase = "running"
            return True

    def mark_phase(
        self,
        assignment_id: str,
        phase: str,
        *,
        child_run: object | None = None,
    ) -> bool:
        """Advance an active assignment to running, settling, or resetting."""
        if phase not in {"running", "settling", "resetting"}:
            raise ValueError(f"invalid target phase: {phase!r}")
        with self._lock:
            record = self._active_by_id.get(assignment_id)
            if record is None:
                return False
            if child_run is not None and record.child_run is not child_run:
                return False
            if phase == "running" and record.phase == "reserved":
                return False
            if _PHASE_ORDER[phase] < _PHASE_ORDER.get(record.phase, -1):
                return False
            record.phase = phase
            return True

    def close_assignment_input(self, assignment_id: str, *, reason: str = "") -> bool:
        """Stop admitting new downlink messages for an active assignment and wake its inbox."""
        del reason
        with self._lock:
            record = self._active_by_id.get(assignment_id)
            if record is None:
                return False
            record.input_closed = True
            if record.endpoint is not None:
                record.endpoint.inbox.wake()
            return True

    def rollback(
        self,
        assignment_id: str,
        *,
        count_as_rejected: bool = False,
    ) -> bool:
        """Undo a reserved or starting assignment before execution begins."""
        with self._lock:
            record = self._active_by_id.get(assignment_id)
            if record is None or record.phase not in {"reserved", "starting"}:
                return False
            self._active_by_id.pop(assignment_id, None)
            if self._active_by_child_name.get(record.child_id) is record:
                self._active_by_child_name.pop(record.child_id, None)
            record.phase = "rolled_back"
            record.input_closed = True
            if record.endpoint is not None:
                record.endpoint.inbox.close()
            if count_as_rejected:
                self._admission_rejected_count += 1
            self._manager_inbox.wake()
            return True

    def snapshot(self) -> Capacity:
        """Return an immutable snapshot of active slots and cumulative counters."""
        with self._lock:
            return self._snapshot_locked()

    def send(
        self,
        sender: Endpoint,
        assignment_id: str,
        kind: str,
        body: str,
        *,
        send_key: tuple[str, int, str],
        reply_to: str | None = None,
    ) -> SendReceipt:
        """Validate ownership, limits, and idempotency, then enqueue an ordinary message."""
        with self._lock:
            safe_asgn = assignment_id if isinstance(assignment_id, str) else None
            safe_reply = reply_to if isinstance(reply_to, str) else None

            if not isinstance(sender, Endpoint) or sender._mailbox is not self:
                return SendReceipt(
                    status="invalid_target",
                    assignment_id=safe_asgn,
                    error="invalid sender endpoint",
                )

            dedup_key = (sender, send_key)
            signature = (assignment_id, kind, body, reply_to)
            existing_entry = self._send_dedup.get(dedup_key)
            if existing_entry is not None:
                orig_sig, orig_receipt = existing_entry
                if orig_sig == signature:
                    return orig_receipt
                raise ValueError("conflicting arguments for duplicate send_key")

            if not isinstance(body, str) or not body.strip():
                return SendReceipt(
                    status="invalid_message",
                    assignment_id=safe_asgn,
                    error="message body must be a non-empty string",
                    reply_to=safe_reply,
                )

            if len(body) > self._config.max_message_chars:
                return SendReceipt(
                    status="message_too_long",
                    assignment_id=safe_asgn,
                    error=(
                        f"message length {len(body)} exceeds maximum "
                        f"{self._config.max_message_chars} characters"
                    ),
                    reply_to=safe_reply,
                )

            if sender is self._manager:
                if kind not in _MANAGER_SEND_KINDS:
                    return SendReceipt(
                        status="invalid_message",
                        assignment_id=safe_asgn,
                        error=f"manager cannot send message kind {kind!r}",
                    )
                if not isinstance(assignment_id, str) or not assignment_id:
                    return SendReceipt(
                        status="invalid_target",
                        assignment_id=safe_asgn,
                        error="unknown assignment target",
                    )
                record = self._records.get(assignment_id)
                if record is None:
                    return SendReceipt(
                        status="invalid_target",
                        assignment_id=assignment_id,
                        error="unknown assignment target",
                    )
                if (
                    assignment_id not in self._active_by_id
                    or record.phase not in {"starting", "running"}
                    or record.input_closed
                    or record.endpoint is None
                    or self._closed_for_stop
                    or self._manager_finalized
                ):
                    return SendReceipt(
                        status="assignment_closed",
                        assignment_id=assignment_id,
                        error="target assignment is closed",
                    )
                recipient = record.endpoint
                sender_label = "manager"
                recipient_label = record.child_id
            else:
                if kind not in _CHILD_SEND_KINDS:
                    return SendReceipt(
                        status="invalid_message",
                        assignment_id=safe_asgn,
                        error=f"child cannot send message kind {kind!r}",
                    )
                if not isinstance(assignment_id, str) or sender.assignment_id != assignment_id:
                    return SendReceipt(
                        status="invalid_target",
                        assignment_id=safe_asgn,
                        error="assignment does not match child endpoint",
                    )
                record = self._records.get(assignment_id)
                if record is None or record.endpoint is not sender:
                    return SendReceipt(
                        status="invalid_target",
                        assignment_id=assignment_id,
                        error="invalid child endpoint binding",
                    )
                if (
                    assignment_id not in self._active_by_id
                    or record.phase not in {"starting", "running"}
                    or record.final_accepted
                    or self._closed_for_stop
                    or self._manager_finalized
                ):
                    return SendReceipt(
                        status="assignment_closed",
                        assignment_id=assignment_id,
                        error="assignment is closed",
                    )
                recipient = self._manager
                sender_label = record.child_id
                recipient_label = "manager"

            if reply_to is not None:
                if not isinstance(reply_to, str) or not reply_to.strip():
                    return SendReceipt(
                        status="invalid_reply_to",
                        assignment_id=assignment_id,
                        error="reply_to must reference a valid message ID",
                    )
                meta = self._message_meta.get(reply_to)
                if (
                    meta is None
                    or meta.assignment_id != assignment_id
                    or meta.sender_role == sender.role
                ):
                    return SendReceipt(
                        status="invalid_reply_to",
                        assignment_id=assignment_id,
                        error="reply_to does not reference a message from the other party in this assignment",
                    )

            if (
                recipient.inbox.pending_count(ordinary_only=True)
                >= self._config.max_pending_messages_per_recipient
            ):
                return SendReceipt(
                    status="mailbox_full",
                    assignment_id=assignment_id,
                    error="recipient pending message queue is full",
                )

            self._message_counter += 1
            message_id = f"m{self._message_counter}-{self._run_tag}"
            _, envelope = recipient.inbox.publish_with_seq(
                kind,
                lambda seq: Envelope(
                    message_id=message_id,
                    seq=seq,
                    assignment_id=assignment_id,
                    kind=kind,
                    sender=sender_label,
                    recipient=recipient_label,
                    body=body,
                    reply_to=reply_to,
                    dispatch_id=record.dispatch_id,
                    call_id=record.call_id,
                ),
                ordinary=True,
            )
            if isinstance(envelope, Envelope):
                self._envelopes[message_id] = envelope
            self._message_meta[message_id] = _MessageMeta(
                message_id=message_id,
                assignment_id=assignment_id,
                sender_role=sender.role,
                kind=kind,
            )
            receipt = SendReceipt(
                status="queued",
                message_id=message_id,
                assignment_id=assignment_id,
                reply_to=reply_to,
            )
            self._send_dedup[dedup_key] = (signature, receipt)
            return receipt

    def try_finalize(self, endpoint: Endpoint) -> bool:
        """Atomically verify no active work or pending mail remains and close admission."""
        with self._lock:
            if not isinstance(endpoint, Endpoint) or endpoint._mailbox is not self:
                return False
            if self._closed_for_stop:
                return False
            if endpoint is self._manager:
                if self._manager_finalized:
                    return False
                if (
                    self._active_by_id
                    or self._manager_inbox.has_pending()
                    or self._manager_inbox.has_active_work()
                ):
                    return False
                self._manager_finalized = True
                return True

            if endpoint.assignment_id is None:
                return False
            record = self._active_by_id.get(endpoint.assignment_id)
            if (
                record is None
                or record.endpoint is not endpoint
                or record.phase not in {"starting", "running"}
                or record.input_closed
            ):
                return False
            if endpoint.inbox.has_pending() or endpoint.inbox.has_active_work():
                return False
            record.input_closed = True
            record.final_accepted = True
            record.phase = "settling"
            return True

    def reopen_after_final_failure(self, endpoint: Endpoint) -> None:
        """Reopen manager admission if final_answer execution raised before delivering."""
        with self._lock:
            if endpoint is self._manager and not self._closed_for_stop:
                self._manager_finalized = False

    def settle(
        self,
        assignment_id: str,
        status: str,
        report: str,
        error: str,
        *,
        child_run: object | None = None,
    ) -> bool:
        """Atomically release a child slot, report undelivered downlink mail, and enqueue result."""
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"invalid terminal status: {status!r}")
        report_text = "" if report is None else str(report)
        error_text = "" if error is None else str(error)

        with self._lock:
            record = self._records.get(assignment_id)
            if record is None or record.phase in {"closed", "rolled_back"}:
                return False
            if (
                child_run is not None
                and record.child_run is not None
                and record.child_run is not child_run
            ):
                return False

            record.input_closed = True
            record.phase = "closed"
            record.terminal_status = status

            self._active_by_id.pop(assignment_id, None)
            if self._active_by_child_name.get(record.child_id) is record:
                self._active_by_child_name.pop(record.child_id, None)

            if status == "completed":
                self._completed_count += 1
            elif status == "failed":
                self._failed_count += 1
            elif status == "timeout":
                self._timeout_count += 1
            elif status == "aborted":
                self._aborted_count += 1

            undelivered: list[ReadyItem] = []
            if record.endpoint is not None:
                undelivered = record.endpoint.inbox.drain_unacked_ordinary()
                record.endpoint.inbox.close()

            failed_ids = tuple(
                item.payload.message_id
                for item in undelivered
                if isinstance(item.payload, Envelope)
            )
            if failed_ids:
                reason_text = error_text.strip() or status
                ids_display = ", ".join(failed_ids)
                self._message_counter += 1
                df_message_id = f"m{self._message_counter}-{self._run_tag}"
                _, df_envelope = self._manager_inbox.publish_with_seq(
                    "delivery_failed",
                    lambda seq, _mid=df_message_id, _fids=failed_ids, _reason=reason_text, _disp=ids_display: Envelope(
                        message_id=_mid,
                        seq=seq,
                        assignment_id=assignment_id,
                        kind="delivery_failed",
                        sender=record.child_id,
                        recipient="manager",
                        body=(
                            f"Undelivered manager message(s) [{_disp}] for child "
                            f"'{record.child_id}' (assignment {assignment_id}): {_reason}"
                        ),
                        dispatch_id=record.dispatch_id,
                        call_id=record.call_id,
                        status=status,
                        error=_reason,
                        failed_message_ids=_fids,
                        failure_reason=_reason,
                    ),
                    ordinary=False,
                )
                if isinstance(df_envelope, Envelope):
                    self._envelopes[df_message_id] = df_envelope

            if status == "completed":
                result_body = report_text
                result_error: str | None = None
            else:
                result_body = (
                    error_text
                    or report_text
                    or f"Child {record.child_id} ended with status={status}"
                )
                result_error = error_text or f"Child ended with status={status}"

            self._message_counter += 1
            result_message_id = f"m{self._message_counter}-{self._run_tag}"
            _, result_envelope = self._manager_inbox.publish_with_seq(
                "result",
                lambda seq, _mid=result_message_id, _body=result_body, _err=result_error: Envelope(
                    message_id=_mid,
                    seq=seq,
                    assignment_id=assignment_id,
                    kind="result",
                    sender=record.child_id,
                    recipient="manager",
                    body=_body,
                    dispatch_id=record.dispatch_id,
                    call_id=record.call_id,
                    status=status,
                    error=_err,
                ),
                ordinary=False,
            )
            if isinstance(result_envelope, Envelope):
                self._envelopes[result_message_id] = result_envelope
            self._manager_inbox.wake()
            return True

    def close_for_stop(self) -> None:
        """Close admission and every active endpoint inbox so blocked waiters exit immediately."""
        with self._lock:
            self._closed_for_stop = True
            for record in self._active_by_id.values():
                record.input_closed = True
                if record.endpoint is not None:
                    record.endpoint.inbox.close()
            self._manager_inbox.close()

    def active_assignments_snapshot(self) -> tuple[ActiveAssignmentView, ...]:
        """Return immutable views of all currently active assignments."""
        with self._lock:
            return self._snapshot_locked().active_assignments

    def get_assignment_info(self, assignment_id: str) -> AssignmentInfo | None:
        """Return immutable metadata for an assignment ID in this run, if known."""
        with self._lock:
            record = self._records.get(assignment_id)
            return None if record is None else self._record_to_info(record)

    def get_active_assignment_for_child(self, child_id: str) -> AssignmentInfo | None:
        """Return immutable metadata for the currently active assignment of child_id."""
        with self._lock:
            record = self._active_by_child_name.get(child_id)
            return None if record is None else self._record_to_info(record)

    def get_envelope(self, message_id: str) -> Envelope | None:
        """Return the immutable Envelope published under message_id, if known."""
        with self._lock:
            return self._envelopes.get(message_id)
