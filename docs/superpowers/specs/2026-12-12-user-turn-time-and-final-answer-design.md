# Per-turn receipt time and final report reminders

**Design for review · 2026-12-12 · Documentation only**

## 1. Intended behavior

Users sometimes see an execution agent finish its reasoning without delivering an answer. In the current explicit delivery path, plain prose from `manager_agent` or `basic_agent` can leave the run paused without a final report. Give each profile one concise delivery rule in its system prompt and put a short reminder next to each new user request it handles.

Replace the session clock with a time reference for each user message. The user selected **backend receipt time in the server's local time zone** for both Chat and Agent. The client sends no timestamp. A later turn must never make an earlier message appear to have just arrived.

The distinction is visible in the model input. The stable rule belongs to `role="system"`. The generated English time and optional reminder belong to the **content of the existing `role="user"` message**. Neither addition creates a message, changes the author's role, or appears in the user's bubble.

### Two turns with a top-level execution agent

The user sees only “Check the queue.” and “Check again.” The following excerpts show the corresponding model-facing user content, omitting ordinary task wrappers and intervening assistant and tool messages.

**First send**

```text
Check the queue.

[Turn context]
The server received this user message at 2026-12-12T09:41:03.182740-08:00.
When ready to report to the user, call final_answer alone with the complete reply in answer.
[/Turn context]
```

**Second send**

```text
Check again.

[Turn context]
The server received this user message at 2026-12-12T09:41:03.921506-08:00.
When ready to report to the user, call final_answer alone with the complete reply in answer.
[/Turn context]
```

On the second request, the first block stays byte-for-byte identical wherever the first turn remains in model history. The execution profile's system prompt stays identical too. Ordinary Chat receives the same timestamp line and delimiters with the reminder line omitted.

## 2. Scope

Apply the following matrix to **newly constructed content**. It covers Text and Vision, streaming and non-streaming, direct entry and routed execution. A user turn is one external submission, regardless of how many model calls it causes.

| Recipient or input | Receipt time | User reminder | System delivery rule |
| --- | --- | --- | --- |
| Ordinary Chat, including requests adapted from `/v1/responses` | Yes | No | None added |
| Top-level `manager_agent` or `basic_agent` | Yes | Yes | Once |
| `coordinator_2` handling the conversation | Yes | No | None |
| `coordinator_1` internal routing request | No | No | None |
| Manager-assigned child `basic_agent` task | No | No | Once, with the manager as recipient |
| Tool results, observations, background notifications, internal Compact controls and summary envelopes | No | No | No new rule |

The user chose to keep `coordinator_1` routing input unchanged. A generated date in its routing template could bias the classification of time-sensitive intent. If the router answers directly, that path receives neither addition. If it routes, the next profile receives the time captured at the original request boundary. Preserve accepted history when profiles switch, including earlier reminders. Both coordinators continue to hide the tool.

This design treats a manager's child assignment as internal work. The child retains its system delivery rule and receives no new user-turn block.

Count each actual submission from voice, a template, Cycle or Vision Automation once. Captures, timers, queue bookkeeping, reconnects and replay do not count. A Chat request whose last item is a tool or assistant continuation has no new user turn. Never scan backward to stamp a previous user.

## 3. Approaches

**Recommended design.** Capture one receipt at the backend boundary and render a copy of the current user content for the active recipient. Retain the exact rendered addition with its turn. This requires Chat history lookup and Agent task provenance, but serves API and browser clients equally and keeps the display source clean.

**Browser composition** could reuse message timestamps but would use a different clock, omit API-only clients and require the browser to predict routing. **Provider-time injection** could centralize formatting but would sample too late and mistake legacy user-role observations for real submissions. Neither meets the receipt and replay requirements.

## 4. One system rule per execution profile

Keep one unconditional delivery paragraph near the end of each execution profile, outside business-tool, MCP and asynchronous-tool conditionals. Proposed English copy for a top-level agent follows.

> For every final reply, including a direct answer, a synthesis or a failure report, call `final_answer` exactly once as the only tool in that step. Put the complete reply in `answer`. Plain prose does not deliver the report. Wait for all pending background results before submitting it.

For a child, identify the manager as the recipient within that paragraph. Preserve language preferences, retry limits, synthesis duties and the ability to pause while background work is pending. Remove the repeated delivery instructions from the opening, workflow rules, closing checklist, tool-specific examples and shared protocol prose. Keep generic syntax examples for the selected dialect.

Audit the fully rendered system content from [the profile YAML](../../../config/config-agent-prompts.yaml), [legacy templates](../../../config/compatibility/legacy-agent-prompts.json) and [the prompt renderer](../../../backend/agent/agent_runner.py), including `custom_instructions`, `native_tool_protocol_prompt`, `business_tool_protocol` and the legacy MCP suffix. In repository-owned system prose, require one delivery directive and one literal `final_answer` per execution profile. A separate API tool schema remains intact and outside this count. Do not filter user-authored text or provider-rendered schema definitions.

Keep the existing tool name, required string argument `answer`, parser, sole-call validation, background guard, no-tool pause and child settlement behavior. Do not add automatic calls, forced retries, or a plain-text fallback. Prompting improves guidance but cannot guarantee model compliance.

## 5. Receipt and rendering contract

1. At entry to [Chat](../../../backend/api/chat.py) or [Agent](../../../backend/api/agent.py), capture an aware local datetime before queuing, retrieval, auto-compact, routing or inference. Carry the same value through adapters and the run. Direct top-level runner calls without an HTTP receipt capture once at entry. Internal calls inherit their parent turn or remain ineligible.
2. Bind the candidate to the admitted logical request. Discard rejected candidates. Deduplicated requests, provider retries, fallback, tool loops and reattachment reuse the original receipt. A new submission of identical text receives a new one. Use the existing request and session identities internally. Never put IDs into the prompt.
3. Render ISO 8601 with six fractional digits and the UTC offset at receipt. The sample offset is illustrative. Preserve the actual clock across daylight-saving transitions and clock corrections. If different turns in a session have the same reading, append an English occurrence number to each subsequent timestamp, such as `(receipt 2 at this instant)`. Keep that discriminator stable. This makes the time references distinct without inventing elapsed time.
4. Store the English time template and reminder in the selected `config/config-agent-prompts.yaml` as shared, non-profile settings. Register them explicitly in the config loader so they cannot be treated as extra profiles. Validate the templates at load time. There is no switch for restoring the old clock. The delimiters aid reading only. Never parse, strip or deduplicate a user's own matching text.
5. Compose a copy in this order — original content, any retrieved local memory, then the turn block. Separate nonempty text from the block with two line feeds. For multipart Chat content append a final text part, preserving existing parts and media order. For Agent, extend the task text before normal serialization. Preserve existing image-only admission and Agent fallback text. Use raw input for validation, history matching, retrieval queries and Compact focus. Include the generated text in token budgets, including prospective handoff targets. Drop optional retrieval first if necessary.

## 6. History and lifecycle

### Chat

Keep `request.messages`, `turn_started.user_content`, display assets, optimistic UI, copy, resend and replay based on raw input. Compose the current block in the shared model preparation path even when local memory is off or unavailable. The [Chat memory path](../../../backend/api/chat_local_memory.py) already separates raw input from optional retrieved text.

For recoverable Chat, retain the frozen block separately from the clearable memory suffix in the [session record](../../../backend/api/chat_session_store.py). Use the canonical session-bound `chat_turn_ref` to restore only the historical turns present in the requested window, including [manual Compact](../../../backend/api/compact.py). Validate references against their session and original content, respecting approved image omission. Preserve existing rejection of invalid references. Time alone must never force full-history transmission or enable retrieval. Resolve the original reference before composing either suffix.

For stateless Chat, apply the block to the current submission only. Prior caller-supplied messages, imported history and pre-upgrade turns with no trusted receipt retain their existing content. The server cannot recover the original receipt time from raw text. Never infer it from a matching string or the current clock.

### Agent

Keep `request.message`, the current entry in `context_messages` and the Agent `turn_started` event free of generated text. Match bootstrap history against raw task text and skip the current duplicate before rendering. Carry the receipt independently of optional local memory through `run_stream`, `run_sync` and profile activation in [AgentRunner](../../../backend/agent/agent_runner.py).

Associate the addition with the specific top-level task. Preserve the routing template and any accepted native routing tail verbatim. On direct routing, timeout fallback or secondary handoff to `basic_agent`, render the execution task with the original receipt and one reminder, even when the handoff provides replacement task text. Preserve the coordinator's earlier task as accepted. A handoff reuses the same time and creates no new receipt.

Use task provenance when serializing `TaskStep` through `write_memory_to_messages()`. Preserve the frozen addition in both ordinary and local-memory-cleared forms. A subsequent model step reuses that task. Never append to the latest arbitrary `user` role, an `ActionStep` observation, a manager dispatch payload or a compacted summary. Preserve native tool IDs, results, legacy roles and all image blocks subject to existing omission policies.

### Acceptance, Stop and Compact

Keep the receipt with the accepted turn, and commit model projections at the existing acceptance boundaries. Failed admission creates no history. If Stop retains a user turn, retain its receipt with it. If rollback removes the turn, discard its pending addition. A late worker cannot update a later turn. Dispose of state with its owning session.

Use identical projections for SGLang and vLLM. Cache-first Compact reuses the exact accepted model history, including the applicable frozen blocks. Manual Compact has no current send. Auto-compact holds the incoming receipt aside until normal inference resumes. Compact controls receive no block or delivery reminder of their own. Keep summary instructions authoritative and exclude generated reminders from the summary and visible event payloads. On success retire summarized records with their history. On failure keep the prior history unchanged.

## 7. Retire the session clock

This replaces the [original time design](2026-05-27-runtime-context-time-design.md) and the pinned-clock clauses of the [prefix cache design](2026-06-02-prefix-cache-stability-v2-design.md). All other prefix stability rules remain in force.

- Remove `runtime_prompts.enable_runtime_time_context` from [miscellaneous configuration](../../../config/config-misc.yaml), [config loading](../../../backend/config.py), [the public config response](../../../backend/main.py) and frontend consumers. A stale key must have no effect.
- Remove both page-level clock builders, pinned React state and runtime merging from [Chat wire messages](../../../frontend/src/lib/message-types.ts), [conversation transport](../../../frontend/src/lib/conversation/conversation-transport.ts) and [Compact requests](../../../frontend/src/lib/compact-client.ts). Preserve the configured system text. If it is empty, omit the system message. The [current Compact planner](../../../backend/compact/prompt_plan.py) requires a leading system message for cache-first operation. Use the existing reliable source path in that case, without a synthetic clock or empty prefix.
- Remove Agent clock construction, session pinning, profile-switch propagation, Compact reconstruction and related budget reserves. Verify [LocalLLMModel](../../../backend/agent/local_llm_model.py) and [LLMService](../../../backend/llm_service.py) never inject the old clock in either generation path. Preserve unrelated tool runtime bindings, user-authored dates, event timestamps and the frozen Answer-now behavior.

## 8. Acceptance criteria

Inspect the actual outbound message lists and schemas with a controlled clock. Compare those captures to raw UI and journal content. These are implementation tests to add or update.

| Case | Required evidence |
| --- | --- |
| Prompt assembly | Both profiles × `legacy_text` and `qwen35-native`, with zero and selected business tools, MCP and async on/off. One system rule, unchanged callable schema. Replace obsolete checklist and dedicated example assertions in [explicit delivery tests](../../../tests/test_explicit_final_answer.py). Keep parser and delivery coverage. |
| Time and cache | Two identical sends within a second, a forced clock collision and a zone-offset change yield distinct English references. Delay routing and inference. Verify the receipt stays fixed, the prior bytes stay fixed and no generated time occurs in any system message. Replace pinned-time expectations in [cache tests](../../../tests/test_prefix_cache_stability_v2.py). |
| Routing and tools | Exercise direct entry, router direct answer, routing fallback, secondary handoff with and without a task, child dispatch, legacy observations, native results and background waits. Verify unchanged routing input and a single block per eligible task throughout retries. |
| Visibility | Run [real conversation routes](../../../frontend/src/lib/conversation/conversation-routes.test.mts) for Text/Vision × Chat/Agent. Check live and recovered bubbles, copy and resend, images, user-authored lookalike markers, Stop, Retry and Clear. No generated block reaches the display source. |
| History | Exercise local memory off, matched and cleared, truncated Chat windows, foreign references, interrupted runs, stateless requests and successful or failed manual and automatic Compact. Verify old blocks stay attached only to retained turns, and the next send gets exactly one new block. |
| Compatibility | Capture streaming and non-streaming inputs for both providers. Check blank and custom system prompts, stale config, and rejection before admission. Confirm no new client field or event type is required. |
| Delivery quality | Replay the same direct-answer, tool, synthesis and failure tasks before and after the change with the same model and settings. Record explicit successful reports, missed calls and premature calls separately. A passing prompt snapshot alone does not establish improved delivery. |
