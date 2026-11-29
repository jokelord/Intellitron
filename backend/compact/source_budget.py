from __future__ import annotations

from typing import Iterable, Protocol

from ..config import CompactionPromptsConfig
from ..llm_service import Message
from .tokenizer import TokenCounter


class MessageCounter(Protocol):
    def count_messages(self, messages, image_count: int = 0) -> int: ...


def _is_prior_compact_summary(message: Message, prompts: CompactionPromptsConfig) -> bool:
    if message.role != "user" or not isinstance(message.content, str):
        return False
    preface = (prompts.summary_envelope_preface or "").strip()
    return bool(preface and message.content.strip().startswith(preface))


def _count(counter: MessageCounter, messages: list[Message]) -> int:
    return int(counter.count_messages(messages))


_OBSERVATION_OMITTED_TEXT = "Observation omitted due compact source budget."
_TRUNCATION_SUFFIX = "\n...[truncated due compact source budget]"


def _is_native_tool_call_message(message: Message) -> bool:
    return message.role == "assistant" and bool(getattr(message, "tool_calls", None))


def _is_native_tool_result_message(message: Message) -> bool:
    return message.role == "tool"


def _is_legacy_tool_call_message(message: Message) -> bool:
    if message.role != "assistant" or not isinstance(message.content, str):
        return False
    content = message.content.lstrip()
    if content.startswith(("<<TOOL_CALL>>", "<<<TOOL_CALL>>>")):
        return True
    # Immutable historical traces may still contain retired triple-angle or
    # Calling-tools openers. This read-only predicate only preserves
    # action/observation pairing; it never parses, repairs, routes, or executes.
    return content.startswith("Calling tools:")


def _is_legacy_observation_message(message: Message) -> bool:
    return message.role == "user" and isinstance(message.content, str) and message.content.lstrip().startswith("Observation")


def _is_tool_call_message(message: Message) -> bool:
    return _is_native_tool_call_message(message) or _is_legacy_tool_call_message(message)


def _is_observation_message(message: Message) -> bool:
    return _is_native_tool_result_message(message) or _is_legacy_observation_message(message)


def _native_omitted_tool_messages(
    owner: Message,
    child_indices: list[int],
    original: list[Message],
    selected_ids: set[int],
) -> list[Message]:
    """Build ordered native role='tool' responses matching an assistant tool_calls turn."""
    if child_indices:
        restored: list[Message] = []
        for idx in child_indices:
            child = original[idx]
            if id(child) in selected_ids:
                restored.append(child)
            else:
                restored.append(
                    Message(
                        role="tool",
                        content=_OBSERVATION_OMITTED_TEXT,
                        tool_call_id=getattr(child, "tool_call_id", None),
                        name=getattr(child, "name", None),
                    )
                )
        return restored

    # Defensive fallback if original history had a native assistant tool_calls
    # turn without any following role='tool' messages.
    synthetic: list[Message] = []
    for call in getattr(owner, "tool_calls", None) or ():
        call_id = call.get("id") if isinstance(call, dict) else None
        func = call.get("function") if isinstance(call, dict) else None
        name = func.get("name") if isinstance(func, dict) else None
        synthetic.append(
            Message(
                role="tool",
                content=_OBSERVATION_OMITTED_TEXT,
                tool_call_id=call_id,
                name=name,
            )
        )
    return synthetic


def _truncate_newest_message_to_fit(
    prefix: list[Message],
    message: Message,
    *,
    max_tokens: int,
    counter: MessageCounter,
) -> Message | None:
    """Truncate a single oversized text tail message to fit max_tokens."""
    if _is_tool_call_message(message) or _is_observation_message(message):
        return None
    if not isinstance(message.content, str) or not message.content:
        return None
    min_candidate = Message(
        role=message.role,
        content=message.content[:1] + _TRUNCATION_SUFFIX,
        name=getattr(message, "name", None),
    )
    if _count(counter, [*prefix, min_candidate]) > max_tokens:
        return None
    lo, hi = 1, len(message.content) - 1
    best = min_candidate
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = Message(
            role=message.role,
            content=message.content[:mid] + _TRUNCATION_SUFFIX,
            name=getattr(message, "name", None),
        )
        if _count(counter, [*prefix, candidate]) <= max_tokens:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _restore_tool_observation_markers(
    original: list[Message],
    trimmed: list[Message],
    *,
    max_tokens: int,
    counter: MessageCounter,
) -> list[Message]:
    positions = {id(message): index for index, message in enumerate(original)}
    selected_ids = {id(message) for message in trimmed}

    # Map native role="tool" messages to their owning assistant(tool_calls) turn.
    native_owner: dict[int, int | None] = {}
    native_children: dict[int, list[int]] = {}
    current_owner: int | None = None
    for idx, msg in enumerate(original):
        if _is_native_tool_call_message(msg):
            current_owner = idx
            native_children[idx] = []
        elif _is_native_tool_result_message(msg):
            native_owner[idx] = current_owner
            if current_owner is not None:
                native_children[current_owner].append(idx)
        else:
            current_owner = None

    without_orphans: list[Message] = []
    for message in trimmed:
        position = positions.get(id(message))
        if (
            position is not None
            and position > 0
            and _is_legacy_observation_message(message)
            and _is_legacy_tool_call_message(original[position - 1])
            and id(original[position - 1]) not in selected_ids
        ):
            continue
        if _is_native_tool_result_message(message):
            owner_idx = native_owner.get(position) if position is not None else None
            if owner_idx is None or id(original[owner_idx]) not in selected_ids:
                continue
        without_orphans.append(message)

    result: list[Message] = []
    legacy_marker = Message(role="user", content=_OBSERVATION_OMITTED_TEXT)

    index = 0
    while index < len(without_orphans):
        message = without_orphans[index]
        if result:
            previous = result[-1]
            previous_pos = positions.get(id(previous))
            current_pos = positions.get(id(message))
            search_end = current_pos if current_pos is not None else len(original)
            if (
                previous_pos is not None
                and search_end > previous_pos + 1
                and _is_legacy_tool_call_message(previous)
                and any(
                    _is_legacy_observation_message(skipped) and id(skipped) not in selected_ids
                    for skipped in original[previous_pos + 1 : search_end]
                )
            ):
                candidate = [*result, legacy_marker, message, *without_orphans[index + 1 :]]
                if _count(counter, candidate) <= max_tokens:
                    result.append(legacy_marker)
                else:
                    result.pop()

        if _is_native_tool_call_message(message):
            owner_pos = positions.get(id(message))
            child_indices = native_children.get(owner_pos, []) if owner_pos is not None else []
            child_id_set = {id(original[child_idx]) for child_idx in child_indices}
            block_end = index + 1
            while block_end < len(without_orphans) and id(without_orphans[block_end]) in child_id_set:
                block_end += 1
            restored_children = _native_omitted_tool_messages(
                message, child_indices, original, selected_ids
            )
            candidate = [*result, message, *restored_children, *without_orphans[block_end:]]
            if _count(counter, candidate) <= max_tokens:
                result.append(message)
                result.extend(restored_children)
            index = block_end
            continue

        result.append(message)
        index += 1

    if result:
        previous = result[-1]
        previous_pos = positions.get(id(previous))
        if previous_pos is not None and _is_legacy_tool_call_message(previous) and any(
            _is_legacy_observation_message(skipped) and id(skipped) not in selected_ids
            for skipped in original[previous_pos + 1 :]
        ):
            candidate = [*result, legacy_marker]
            if _count(counter, candidate) <= max_tokens:
                result.append(legacy_marker)
            else:
                result.pop()

    return result


def trim_messages_to_token_budget(
    messages: Iterable[Message],
    *,
    max_tokens: int | None,
    prompts: CompactionPromptsConfig,
    counter: MessageCounter | None = None,
) -> list[Message]:
    """Bound compact source size while preserving the durable context core.

    Auto compact must not send an unbounded 40k+ prompt when prefix cache misses.
    Keep the system prompt, prior compact summaries, and the newest tail turns.
    """

    items = list(messages)
    if not items or not max_tokens or max_tokens <= 0:
        return items

    counter = counter or TokenCounter.get()
    if _count(counter, items) <= max_tokens:
        return items

    system: list[Message] = []
    body = items
    if items and items[0].role == "system":
        system = [items[0]]
        body = items[1:]

    summaries = [message for message in body if _is_prior_compact_summary(message, prompts)]
    while summaries and _count(counter, [*system, *summaries]) > max_tokens:
        summaries.pop(0)
    if system and _count(counter, system) > max_tokens:
        system = []
    summary_ids = {id(message) for message in summaries}
    tail_candidates = [message for message in body if id(message) not in summary_ids]

    selected_tail: list[Message] = []
    for message in reversed(tail_candidates):
        candidate = [*system, *summaries, message, *selected_tail]
        if _count(counter, candidate) > max_tokens:
            if not _is_observation_message(message):
                break
            continue
        selected_tail.insert(0, message)

    if not selected_tail and tail_candidates:
        truncated = _truncate_newest_message_to_fit(
            [*system, *summaries],
            tail_candidates[-1],
            max_tokens=max_tokens,
            counter=counter,
        )
        if truncated is not None:
            selected_tail.append(truncated)

    trimmed = [*system, *summaries, *selected_tail]
    return _restore_tool_observation_markers(items, trimmed, max_tokens=max_tokens, counter=counter)
