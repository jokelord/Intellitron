"""Typed memory step, safe model-facing formatting, and timeline payloads for Agent Mailbox."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence

from smolagents.memory import MemoryStep
from smolagents.models import ChatMessage, MessageRole
from smolagents.monitoring import Timing

from backend.agent.agent_mailbox import (
    CLEANING_ASSIGNMENT_PHASES,
    Capacity,
    Envelope,
    Reservation,
    SendReceipt,
)


def _json_safe(value: Any) -> str:
    """Encode value as single-line JSON that cannot forge XML/tool tags or line breaks."""
    raw = json.dumps(value, ensure_ascii=False)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\x85", "\\u0085")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _attr_value(value: str) -> str:
    """Encode an attribute value safely for placement inside double quotes."""
    return _json_safe(str(value))[1:-1]


@dataclass
class AgentMessageStep(MemoryStep):
    """Canonical memory step carrying an immutable Agent Mailbox notification."""

    envelope: Envelope
    content: str
    timing: Timing | None = None
    capacity_snapshot: Capacity | None = None

    def to_messages(self, summary_mode: bool = False) -> list[ChatMessage]:
        del summary_mode
        return [
            ChatMessage(
                role=MessageRole.USER,
                content=[{"type": "text", "text": projected_agent_message(self)}],
            )
        ]


def projected_agent_message(step: AgentMessageStep) -> str:
    """Return the committed projection when omitted, otherwise the raw rendered text."""
    return getattr(step, "_tool_feedback_content", step.content)


def format_capacity_summary(capacity: Capacity) -> str:
    """Format one-line active slot and cumulative outcome counts."""
    active_entries: list[str] = []
    for item in capacity.active_assignments:
        suffix = "(cleaning)" if item.phase in CLEANING_ASSIGNMENT_PHASES else ""
        active_entries.append(
            f"{_attr_value(item.child_id)}:{_attr_value(item.assignment_id)}{suffix}"
        )
    active_detail = f" [{', '.join(active_entries)}]" if active_entries else ""
    summary = (
        f"Agent capacity: active={capacity.active}/{capacity.limit}{active_detail} "
        f"available={capacity.available} "
        f"completed={capacity.completed} "
        f"failed={capacity.failed} "
        f"timeout={capacity.timeout} "
        f"aborted={capacity.aborted}"
    )
    if capacity.admission_rejected:
        summary += f" rejected={capacity.admission_rejected}"
    if capacity.skipped:
        summary += f" skipped={capacity.skipped}"
    return summary


def format_receipt(
    reservation: Reservation,
    capacity: Capacity | None = None,
    *,
    include_capacity_summary: bool = True,
) -> str:
    """Format an immediate dispatch tool receipt from a Reservation and capacity snapshot."""
    decision_cap = (
        reservation.capacity if reservation.capacity is not None else capacity
    )
    summary_cap = capacity if capacity is not None else reservation.capacity
    child = _attr_value(reservation.child_id)
    reason = _attr_value(reservation.reason or "unknown")
    lines: list[str] = []

    if reservation.status in {"reserved", "running", "accepted"}:
        assignment = _attr_value(reservation.assignment_id or "")
        lines.append(
            f"[Dispatch accepted] child={child} assignment={assignment} status=running"
        )
        lines.append(
            "Continue independent work or end this step without a tool call to wait."
        )
    elif reservation.status == "child_busy":
        if reservation.active_assignment_id:
            active_asgn = _attr_value(reservation.active_assignment_id)
            lines.append(
                f"[Dispatch rejected: child_busy] child={child} reason={reason} "
                f"active_assignment={active_asgn}"
            )
            lines.append(
                "Use send_child_message with that assignment_id to send additional instructions, "
                "or wait for the active assignment to finish."
            )
        else:
            lines.append(
                f"[Dispatch rejected: child_busy] child={child} reason={reason}"
            )
            lines.append(
                "This child context is currently busy or unavailable; wait until cleanup "
                "completes or dispatch a different child_id."
            )
    elif reservation.status == "skipped":
        if decision_cap is not None:
            lines.append(
                f"[Dispatch skipped] child={child} reason={reason} "
                f"limit={decision_cap.limit} available={decision_cap.available}"
            )
        else:
            lines.append(f"[Dispatch skipped] child={child} reason={reason}")
        lines.append(
            "No concurrency slot was available in this step; wait for an active child "
            "to finish before re-dispatching."
        )
    else:
        status_label = _attr_value(reservation.status)
        lines.append(
            f"[Dispatch failed] child={child} status={status_label} reason={reason}"
        )

    if include_capacity_summary and summary_cap is not None:
        lines.append(format_capacity_summary(summary_cap))
    return "\n".join(lines)


def format_send_receipt(receipt: SendReceipt) -> str:
    """Format a concise, JSON-safe tool receipt for mailbox send calls."""
    payload: dict[str, Any] = {"status": receipt.status}
    if receipt.message_id:
        payload["message_id"] = receipt.message_id
    if receipt.assignment_id:
        payload["assignment_id"] = receipt.assignment_id
    if receipt.reply_to:
        payload["reply_to"] = receipt.reply_to
    if receipt.error:
        payload["error"] = receipt.error
    prefix = (
        "[Mailbox send queued]"
        if receipt.status == "queued"
        else "[Mailbox send failed]"
    )
    return f"{prefix} {_json_safe(payload)}"


def format_notification(
    envelope: Envelope,
    capacity: Capacity | None = None,
    *,
    body_override: str | None = None,
) -> str:
    """Format one mailbox Envelope as a safe internal system notification."""
    attrs = [
        f'id="{_attr_value(envelope.message_id)}"',
        f'seq="{envelope.seq}"',
        f'from="{_attr_value(envelope.sender)}"',
        f'assignment="{_attr_value(envelope.assignment_id)}"',
        f'kind="{_attr_value(envelope.kind)}"',
    ]
    if envelope.reply_to:
        attrs.append(f'reply_to="{_attr_value(envelope.reply_to)}"')
    if envelope.status:
        attrs.append(f'status="{_attr_value(envelope.status)}"')

    body_text = body_override if body_override is not None else envelope.body
    data: dict[str, Any] = {"body": body_text}
    if envelope.error:
        data["error"] = envelope.error
    if envelope.kind == "delivery_failed":
        data["failed_message_ids"] = list(envelope.failed_message_ids)
        if envelope.failure_reason:
            data["reason"] = envelope.failure_reason

    lines = [
        "[System Notification: Agent Mailbox delivery — not a new user request.]",
        f"<agent_mailbox_message {' '.join(attrs)}>",
        _json_safe(data),
        "</agent_mailbox_message>",
    ]
    if capacity is not None:
        lines.append(format_capacity_summary(capacity))
    return "\n".join(lines)


def format_final_answer_blocked_mailbox_message(
    capacity: Capacity | None,
    *,
    pending_mail_count: int = 0,
    running_tool_jobs: Sequence[Any] = (),
    pending_tool_count: int = 0,
    is_child: bool = False,
) -> str:
    """Format structured feedback when premature final_answer is intercepted."""
    if is_child:
        lines = [
            "[final_answer blocked] Your `final_answer` was NOT delivered because "
            "you have undelivered manager messages or active/undelivered background tool work."
        ]
    else:
        lines = [
            "[final_answer blocked] Your `final_answer` was NOT delivered because "
            "child assignments, mailbox deliveries, or background tool work are still active or pending."
        ]
        if capacity is not None:
            if capacity.active_assignments:
                lines.append("Active child assignment(s):")
                for item in capacity.active_assignments:
                    state = (
                        "cleaning"
                        if item.phase in CLEANING_ASSIGNMENT_PHASES
                        else item.phase
                    )
                    lines.append(
                        f"- child={_attr_value(item.child_id)} | "
                        f"assignment={_attr_value(item.assignment_id)} | state={_attr_value(state)}"
                    )
            lines.append(format_capacity_summary(capacity))

    if pending_mail_count > 0:
        lines.append(
            f"Pending undelivered mailbox message(s): {pending_mail_count}"
        )

    if running_tool_jobs:
        lines.append("Running background tool job(s):")
        for job in running_tool_jobs:
            job_id = _attr_value(str(getattr(job, "job_id", "")))
            tool_name = _attr_value(str(getattr(job, "tool_name", "")))
            call_id = _attr_value(str(getattr(job, "call_id", "")))
            elapsed = getattr(job, "elapsed_seconds", None)
            timeout = getattr(job, "timeout_seconds", None)
            timing_parts: list[str] = []
            if isinstance(elapsed, (int, float)):
                timing_parts.append(f"elapsed={float(elapsed):.1f}s")
            if isinstance(timeout, (int, float)):
                numeric_timeout = float(timeout)
                timeout_str = (
                    str(int(numeric_timeout))
                    if numeric_timeout.is_integer()
                    else f"{numeric_timeout:g}"
                )
                timing_parts.append(f"timeout={timeout_str}s")
            timing_suffix = f" | {' | '.join(timing_parts)}" if timing_parts else ""
            lines.append(
                f"- job_id={job_id} | tool={tool_name} | call_id={call_id}{timing_suffix}"
            )

    if pending_tool_count > 0:
        lines.append(
            f"Pending undelivered background tool result(s): {pending_tool_count}"
        )

    if is_child:
        lines.append(
            "Review any upcoming mailbox or background tool notifications, continue "
            "independent work, or pause without calling any tool to wait. Call `final_answer` "
            "only after all pending messages and background tool work have been handled."
        )
    else:
        lines.append(
            "Review any upcoming mailbox or background tool notifications, continue "
            "independent work, or pause without calling any tool to wait. Call `final_answer` "
            "only after all active child assignments and background tool jobs settle and "
            "every pending notification has been delivered."
        )
    return "\n".join(lines)


def message_timeline_event(
    envelope: Envelope,
    *,
    delivery_state: str,
    child_run_id: str,
    child_name: str,
    orchestration_id: str,
    failure_reason: str | None = None,
    failed_message_ids: Sequence[str] | None = None,
) -> dict[str, object]:
    """Construct the Tier-1 timeline_event dict for an Agent Mailbox message."""
    is_from_manager = envelope.sender == "manager"
    event: dict[str, object] = {
        "kind": "agent_message",
        "source": "manager_agent" if is_from_manager else "basic_agent",
        "message_id": envelope.message_id,
        "mailbox_seq": envelope.seq,
        "assignment_id": envelope.assignment_id,
        "dispatch_id": envelope.dispatch_id or "",
        "call_id": envelope.call_id or "",
        "orchestration_id": orchestration_id,
        "child_run_id": child_run_id,
        "child_name": child_name,
        "direction": "manager_to_child" if is_from_manager else "child_to_manager",
        "message_kind": envelope.kind,
        "delivery_state": delivery_state,
        "text": envelope.body,
    }
    if envelope.reply_to:
        event["reply_to"] = envelope.reply_to
    effective_failed_ids = (
        list(failed_message_ids)
        if failed_message_ids is not None
        else list(envelope.failed_message_ids)
    )
    if effective_failed_ids:
        event["failed_message_ids"] = effective_failed_ids
    effective_failure_reason = (
        failure_reason if failure_reason is not None else envelope.failure_reason
    )
    if effective_failure_reason:
        event["failure_reason"] = effective_failure_reason
    return {
        "type": "timeline_event",
        "event": event,
    }
