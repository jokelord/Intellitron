"""Backend receipt times and model-only text for external user submissions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.config import AgentPromptsConfig


def capture_receipt() -> datetime:
    """Capture the server's UTC offset at ingress, even across a DST transition."""
    return datetime.now(timezone.utc).astimezone()


class ReceiptClock:
    """Per-session occurrence counts for identical wall clock readings."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._counts: dict[str, int] = {}

    def register(self, received_at: datetime) -> str:
        if received_at.utcoffset() is None:
            raise ValueError("Receipt time must include the server's UTC offset")
        stamp = received_at.isoformat(timespec="microseconds")
        with self._lock:
            occurrence = self._counts.get(stamp, 0) + 1
            self._counts[stamp] = occurrence
        return stamp if occurrence == 1 else f"{stamp} (receipt {occurrence} at this instant)"


@dataclass(frozen=True)
class TurnContextTemplates:
    receipt: str = "The server received this user message at {timestamp}."
    reminder: str = "When ready to report to the user, call final_answer alone with the complete reply in answer."

    @classmethod
    def load(cls, data: object) -> TurnContextTemplates:
        if not isinstance(data, dict) or data.keys() - {"receipt", "reminder"}:
            raise ValueError("turn_context expects a mapping with receipt and reminder")
        templates = cls(**data)
        for name, text in (("receipt", templates.receipt), ("reminder", templates.reminder)):
            if not isinstance(text, str) or not text.strip() or len(text.splitlines()) != 1:
                raise ValueError(f"turn_context.{name} must be one nonempty line")
            rest = text.replace("{timestamp}", "", 1) if name == "receipt" else text
            if "{" in rest or "}" in rest or (name == "receipt" and rest == text):
                raise ValueError("turn_context requires a single {timestamp} in receipt only")
            if len(re.findall(r"\bfinal_answer\b", text)) != (1 if name == "reminder" else 0):
                raise ValueError("turn_context requires final_answer exactly once in reminder only")
        return templates


def render_turn_context(prompts: AgentPromptsConfig, stamp: str, *, remind: bool) -> str:
    templates = prompts.turn_context
    lines = ["[Turn context]", templates.receipt.replace("{timestamp}", stamp)]
    if remind:
        lines.append(templates.reminder)
    lines.append("[/Turn context]")
    return "\n".join(lines)
