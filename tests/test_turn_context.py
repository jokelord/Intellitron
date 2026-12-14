from datetime import datetime
from concurrent.futures import ThreadPoolExecutor

from backend.config import ConfigLoader


def test_receipt_clock_preserves_offset_and_distinguishes_coincident_submissions():
    from backend.turn_context import ReceiptClock, capture_receipt

    assert capture_receipt().utcoffset() is not None
    clock = ReceiptClock()
    instant = datetime.fromisoformat("2026-12-12T01:23:45.123456+05:30")
    assert clock.register(instant) == "2026-12-12T01:23:45.123456+05:30"
    with ThreadPoolExecutor(max_workers=4) as executor:
        stamps = list(executor.map(clock.register, [instant] * 6))
    assert set(stamps) == {
        f"2026-12-12T01:23:45.123456+05:30 (receipt {n} at this instant)"
        for n in range(2, 8)
    }
    assert ReceiptClock().register(instant) == "2026-12-12T01:23:45.123456+05:30"


def test_selected_templates_render_once_and_are_not_profiles():
    from backend.turn_context import render_turn_context

    loader = ConfigLoader.__new__(ConfigLoader)
    loader._agent_prompts_data = {"turn_context": {
        "receipt": "Received at {timestamp}.",
        "reminder": "Use final_answer for the report.",
    }}
    prompts = loader._parse_agent_prompts_config()
    assert "turn_context" not in prompts.extra_profiles
    assert render_turn_context(prompts, "T1", remind=False) == (
        "[Turn context]\nReceived at T1.\n[/Turn context]"
    )
    assert render_turn_context(prompts, "T2", remind=True) == (
        "[Turn context]\nReceived at T2.\nUse final_answer for the report.\n[/Turn context]"
    )


def test_compact_both_shapes_keep_history_but_exclude_generated_reminders_from_summary():
    from backend.compact.prompt_plan import (
        build_cache_first_tail_plan, build_reliable_position1_plan,
        build_reliable_source_with_compact_system,
    )
    from backend.llm_service import Message
    from backend.turn_context import render_turn_context

    prompts = ConfigLoader().load().agent_prompts
    task = "Review this.\n\n" + render_turn_context(prompts, "T1", remind=True)
    history = [Message(role="system", content="SYS"), Message(role="user", content=task)]
    compact = prompts.compaction
    tail = build_cache_first_tail_plan(history, compact)
    reliable = build_reliable_position1_plan(
        build_reliable_source_with_compact_system(history, compact), compact,
    )
    assert tail.messages[1].content == reliable.messages[2].content == task
    for control in (tail.messages[-1], reliable.messages[1]):
        assert control.role == "user"
        assert "generated turn context" in control.content.lower()
        assert "final_answer" not in control.content
        assert "T1" not in control.content
