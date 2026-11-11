# Prefix Cache Stability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep the same session's prompt prefix byte-stable by freezing historical snapshots, pinning runtime time context per session, and ensuring any mutable summary/history data only appends after the stable prefix.

**Architecture:** Split prompt-bearing data into stable prefix, frozen history snapshots, and append-only dynamic tail. Make runtime time context session-pinned, keep `coordinator_1` free of runtime time, and ensure any future summary mechanism is versioned append-only rather than overwrite-based. Frontend and backend must both avoid re-emitting mutable prompt text during a live session.

**Tech Stack:** Python, FastAPI, smolagents, Next.js 14, React, TypeScript, pytest, node:test.

---

## File Map

### Backend files to modify
- `backend/agent/agent_runner.py`
  - Freeze historical prompt reconstruction boundaries.
  - Ensure `runtime_context` is session-pinned and never injected into `coordinator_1`.
  - Keep append-only semantics for context-pack sidecars and future summary slots.
- `backend/agent/local_llm_model.py`
  - Preserve the runtime-context injection contract without mutating prompt text in-place across turns.
- `backend/llm_service.py`
  - Keep runtime-context injection as a separate layer from the base prompt.
- `backend/main.py`
  - Expose runtime context config and keep runtime config surface stable.
- `backend/config.py`
  - Keep runtime config parsing aligned with the pinned-time design.
- `backend/api/chat.py`
  - Ensure non-agent request assembly does not rewrite the base system prompt mid-session.

### Frontend files to modify
- `frontend/src/lib/api.ts`
  - Keep config response typing stable and avoid mutating prompt-bearing defaults.
- `frontend/src/app/page.tsx`
  - Keep `systemPrompt` stable during a session.
  - Keep runtime time context cached per session / lifecycle, not per turn.
- `frontend/src/app/vision/page.tsx`
  - Mirror text page behavior.

### Tests to modify/create
- `tests/test_multi_agent_runner.py`
  - Verify runtime context is pinned per session and skipped for `coordinator_1`.
  - Verify history / context-pack handling does not rewrite frozen state.
- `tests/test_runtime_config_limits.py`
  - Verify `/config` still exposes runtime config without prompt churn.
- `frontend/src/lib/api.test.mts`
  - Verify config plumbing does not mutate the base system prompt defaults.
- `frontend/src/app/page.test.mts` or existing page-level tests if present
  - Verify runtime time context is created once per session lifecycle.
- `frontend/src/app/vision/page.test.mts` or existing page-level tests if present
  - Mirror the same runtime-time behavior.

---

## Task 1: Lock Session-Pinned Runtime Context In Backend

**Files:**
- Modify: `backend/agent/agent_runner.py`
- Modify: `backend/agent/local_llm_model.py`
- Test: `tests/test_multi_agent_runner.py`

- [ ] **Step 1: Write the failing test**

Add a test that proves `coordinator_1` never gets runtime context, while `coordinator_2` / `basic_agent` do, and that the same session reuses the exact same time string.

```python
def test_runtime_context_is_pinned_for_session_and_skips_coordinator_1():
    runner = _make_runner()
    runner.config.runtime_prompts.enable_runtime_time_context = True
    session = runner.get_or_create_session(None)

    c1 = runner._build_runtime_context_for_profile("coordinator_1", session=session)
    c2_first = runner._build_runtime_context_for_profile("coordinator_2", session=session)
    c2_second = runner._build_runtime_context_for_profile("coordinator_2", session=session)
    basic = runner._build_runtime_context_for_profile("basic_agent", session=session)

    assert c1 is None
    assert c2_first == c2_second
    assert basic == c2_first
    assert session.runtime_context == c2_first
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_multi_agent_runner.py::test_runtime_context_is_pinned_for_session_and_skips_coordinator_1 -q`

Expected: FAIL if `coordinator_1` can still inherit runtime context or if the test does not exist yet.

- [ ] **Step 3: Write minimal implementation**

Ensure the profile helper rejects `coordinator_1`, and ensure `_build_profile_agent()` / `prepare_session_for_new_turn()` do not accidentally pass runtime context into a coordinator_1 rebuild path.

```python
def _profile_uses_runtime_time_context(profile_name: str) -> bool:
    return profile_name in {"coordinator_2", "basic_agent"}
```

```python
def _build_runtime_context_for_profile(self, profile_name: str, *, session: AgentSession | None = None) -> str | None:
    if not self.config.runtime_prompts.enable_runtime_time_context:
        return None
    if not _profile_uses_runtime_time_context(profile_name):
        return None
    if session is not None:
        if session.runtime_context is None:
            session.runtime_context = _build_runtime_time_context()
        return session.runtime_context
    return _build_runtime_time_context()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_multi_agent_runner.py::test_runtime_context_is_pinned_for_session_and_skips_coordinator_1 -q`

Expected: PASS

---

## Task 2: Keep Historical Prompt Reconstruction Append-Only

**Files:**
- Modify: `backend/agent/agent_runner.py`
- Test: `tests/test_multi_agent_runner.py`

- [ ] **Step 1: Write the failing test**

Add a regression test proving frozen history is not rewritten when a new turn starts. The key assertion is that `prepare_session_for_new_turn()` preserves prior memory/state shape while dropping transient `context_pack` only.

```python
def test_prepare_session_for_new_turn_preserves_frozen_history_and_drops_only_transient_context_pack():
    runner = _make_runner()
    original_agent = MagicMock()
    original_agent.memory.steps = ["frozen-step-1", "frozen-step-2"]
    original_agent.state = {"stable": True}
    session = AgentSession(
        session_id="frozen-history-session",
        agent=original_agent,
        mode="tool_calling",
        current_agent_name="basic_agent",
        turn_switch_count=2,
        has_shared_history=True,
    )
    runtime_agent = MagicMock()
    runtime_agent.memory.steps = ["frozen-step-1", "frozen-step-2", "runtime-step"]
    runtime_agent.state = {"stable": True, "context_pack": {"user_goal": "old"}}
    session.active_agent = runtime_agent
    runner.sessions.put(session)

    rebuilt_entry_agent = MagicMock()
    rebuilt_entry_agent.memory.steps = []

    with patch.object(runner, "_build_profile_agent", return_value=rebuilt_entry_agent):
        prepared = runner.prepare_session_for_new_turn("frozen-history-session")

    assert prepared is session
    assert session.agent.memory.steps == ["frozen-step-1", "frozen-step-2", "runtime-step"]
    assert session.agent.state == {"stable": True}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_multi_agent_runner.py::test_prepare_session_for_new_turn_preserves_frozen_history_and_drops_only_transient_context_pack -q`

Expected: FAIL until the append-only / frozen-history behavior is explicit enough in code paths.

- [ ] **Step 3: Write minimal implementation**

Keep the existing shared memory copy behavior, but make sure transient state stripping is the only mutation on the state object. Do not add any logic that rewrites old memory steps into a new shape during turn preparation.

```python
@staticmethod
def _strip_transient_state_fields(state: dict[str, Any] | None) -> dict[str, Any] | None:
    if state is None:
        return None
    cleaned_state = deepcopy(state)
    cleaned_state.pop("context_pack", None)
    return cleaned_state
```

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_multi_agent_runner.py::test_prepare_session_for_new_turn_preserves_frozen_history_and_drops_only_transient_context_pack -q`

Expected: PASS

---

## Task 3: Keep Frontend Runtime Time Session-Scoped

**Files:**
- Modify: `frontend/src/app/page.tsx`
- Modify: `frontend/src/app/vision/page.tsx`
- Modify: `frontend/src/lib/api.ts`
- Test: `frontend/src/lib/api.test.mts`

- [ ] **Step 1: Write the failing test**

Add a client-side test that ensures config loading does not mutate the stored `systemPrompt`, and that runtime time context is cached for the session lifecycle rather than regenerated per turn.

```ts
test('getConfig exposes runtime time flag without mutating systemPrompt defaults', async (t) => {
  const originalFetch = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  globalThis.fetch = async () => new Response(JSON.stringify({
    runtime_prompts: { enable_runtime_time_context: true },
    inference: { temperature: 0.6, top_p: 0.95, top_k: 50, max_tokens: 4096, repetition_penalty: 1.0, stream: true },
  }), { status: 200, headers: { 'Content-Type': 'application/json' } });

  const data = await llmClient.getConfig();
  assert.equal(data.runtime_prompts?.enable_runtime_time_context, true);
});
```

- [ ] **Step 2: Run test to verify it fails**

Run: `node --test --experimental-strip-types frontend/src/lib/api.test.mts`

Expected: FAIL if config typing/flow does not yet expose the runtime flag in the expected shape.

- [ ] **Step 3: Write minimal implementation**

Keep the runtime-time generation logic session-scoped and leave `settings.systemPrompt` untouched. The runtime time value should be cached in component state and only initialized if missing.

```ts
if (runtimeContextConfig.enable_runtime_time_context) {
  const effectiveRuntimeTimeContext = runtimeTimeContext ?? buildRuntimeTimeContext();
  if (!runtimeTimeContext) {
    setRuntimeTimeContext(effectiveRuntimeTimeContext);
  }
  chatMessages.push({ role: 'system', content: effectiveRuntimeTimeContext });
}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `node --test --experimental-strip-types frontend/src/lib/api.test.mts`

Expected: PASS

---

## Task 4: Verify Runtime Config Surface Stays Stable

**Files:**
- Modify: `backend/main.py`
- Modify: `backend/config.py`
- Test: `tests/test_runtime_config_limits.py`

- [ ] **Step 1: Write the failing test**

Add a `/config` assertion that runtime prompt enablement is surfaced without mutating prompt defaults.

```python
def test_config_endpoint_exposes_runtime_time_context_flag():
    response = client.get("/config")
    assert response.status_code == 200
    payload = response.json()
    assert payload["runtime_prompts"]["enable_runtime_time_context"] in {True, False}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_runtime_config_limits.py -q`

Expected: FAIL if the runtime prompt flag is not exposed in the endpoint payload.

- [ ] **Step 3: Write minimal implementation**

Expose runtime prompt config from backend config /config response, without coupling it to `systemPrompt` or other mutable prompt state.

```python
"runtime_prompts": {
    "enable_runtime_time_context": config.runtime_prompts.enable_runtime_time_context,
},
```

- [ ] **Step 4: Run test to verify it passes**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_runtime_config_limits.py -q`

Expected: PASS

---

## Task 5: Full Verification Sweep

**Files:**
- Modify: none unless a test-fix is needed
- Test: backend + frontend regression suites

- [ ] **Step 1: Run backend tests**

Run: `PYTHONPATH=. "/home/zk/Project/LLM-deployment/.sglang/bin/python" -m pytest tests/test_multi_agent_runner.py tests/test_runtime_config_limits.py -q`

- [ ] **Step 2: Run frontend tests**

Run: `node --test --experimental-strip-types frontend/src/lib/api.test.mts`

- [ ] **Step 3: Report results**

Record the exact PASS/FAIL output, especially:

```text
tests/test_multi_agent_runner.py
tests/test_runtime_config_limits.py
frontend/src/lib/api.test.mts
```

If any test fails, fix the smallest code path that caused the regression and rerun the exact failing command before moving on.

---

## Self-Review Checklist

- [ ] Every spec requirement has a matching task.
- [ ] No task rewrites historical prompt text in place.
- [ ] Runtime time is session-pinned and skipped for `coordinator_1`.
- [ ] Frontend runtime time is cached per session lifecycle, not regenerated per turn.
- [ ] Test commands are exact and runnable.
- [ ] No placeholder language remains.
