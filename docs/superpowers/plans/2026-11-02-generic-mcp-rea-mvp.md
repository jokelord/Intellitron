# Generic MCP / REA MVP Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development. The user explicitly authorizes implementation now and defers independent audit/review agents; implementers must perform focused tests and self-checks. Root owns planning/coordination/documentation, sub-agents own code. Reuse implementers for follow-up fixes.

**Goal:** Deliver the approved stdio MCP MVP, server-level profile selection, managed context-isolated execution, and a reproducible REA acceptance lane.

**Architecture:** Discover configured stdio servers once into an immutable catalog. Freeze selected server schemas with the existing Agent admission snapshot; construct side-effect-free profile proxies and lazily start context-owned connections for actual calls. A supervised transport and owner-held SDK request tasks implement targeted cancellation and bounded cleanup.

**Tech Stack:** Python 3.12, smolagents 1.22.0, MCP Python SDK 1.26.0, existing FastAPI/supervisor/capabilities, Next.js 14/React/TypeScript.

**Spec:** `docs/superpowers/specs/2026-11-01-generic-mcp-rea-mvp-design.md` (all sections are binding).

## Global Constraints

- Preserve `mcp.servers`; server-level manager/basic selection; full disclosure only for selected servers; no tool search in MVP.
- No Git commands, commits, worktree creation, branch creation, dependency-source edits, or changes to unrelated user work. Existing AGENTS.md explicitly overrides skill defaults here.
- No independent auditor/reviewer agents in this execution, per the user. Tests, implementer self-checks and root integration verification remain required.
- Do not write per-step summaries under `.superpowers`. Keep only this plan's coarse task status and material rulings here; use short tool/message reports.
- At most 6 agents in the feature lifetime; reuse existing implementers. No worker may spawn helpers or reviewers.
- Preserve Prefix-Cache Covenant, retained roles/calls/results, frozen dialects, genuine capabilities, exact session identity, request acceptance, and existing Hub lifecycle. Do not modify Answer-now frozen handlers/API/tests.
- Both public routes share controller/UI changes. Plain Chat must not send MCP selections or expose tools.
- All MCP subprocesses launch through ProcessSupervisor, controlled environment and fixed deployment launch authority. No shell, automatic package runner, unrestricted fallback, broad process-name kill, or unbounded pipe reads.
- Defaults: startup 30 s, tool 450 s, cancel grace 5 s, shutdown 10 s; frame 16 MiB, catalog 32 MiB, stderr 1 MiB. Empty/commented configuration means no MCP servers.
- Do not claim real REA acceptance from fixtures. Real Node/package/provider prerequisites and skipped lanes must be reported explicitly.

## Review Focus / Required Failure Scenarios

- Stop before a JSON-RPC request ID exists; late registration/response/cleanup cannot affect a newer generation.
- Disposing an Agent blocked on an MCP tool: cancellation must precede the Agent disposal barrier.
- Optional/root-reference schemas, `isError`, structured-only and multiple content blocks must survive conversion accurately.
- Root/nested config aliases must agree on v2/combined revision; locked v1 snapshots keep their original identity and permissions.
- Detached token-inheriting descendants must be cleaned using verified pidfds, with unrelated same-name processes untouched.

## Shared Interfaces and File Ownership

### Runtime/catalog contract (Task 1 publishes, Tasks 2–4 consume)

`backend/mcp/contracts.py` defines frozen values; export them from `backend/mcp/__init__.py`:

```text
MCPServerGrant(server_name: str, catalog_revision: str, launch_fingerprint: str)
MCPToolDefinition(server_name, name [original], alias, description,
                  input_schema, output_schema, tool_schema [OpenAI function envelope])
MCPServerDescription(name, available, revision, tools: tuple, reason_code=None, reason=None)
MCPServerCatalog(servers: tuple)
  get_server(name) -> MCPServerDescription | None
  tools_for_servers(names) -> tuple[MCPToolDefinition, ...]
  public_metadata() -> list[dict]
  grants_for_servers(names) -> tuple[MCPServerGrant, ...]
MCPInvocationBinding(session_identity, session_id, profile_name, run_scope_id,
                     call_id, server_name, catalog_revision, capability,
                     registration_token)
MCPToolInvocationResult(status, content, structured_content, is_error,
                        error_code=None, error=None)
  observation: str  # deterministic canonical model text
CancellationReceipt / CleanupReceipt: completed owners + pending/failed owners
```

Input dictionaries must be deep-frozen/copied rather than shared mutable catalogs. `tool_schema` preserves the original JSON schema inside the `arguments` envelope with local reference scope intact. Raw server launch/env stays private.

`backend/mcp/runtime.py` exports `MCPRuntime(config, command_runtime_config, *, project_root=None)`:

```text
async start() -> MCPServerCatalog
invoke(binding, original_name: str, arguments: dict) -> MCPToolInvocationResult  # Agent worker only
cancel_scopes(session_identity, run_scope_ids) -> CancellationReceipt  # immediate latch/schedule, nonblocking
async close_context(session_identity, deadline=None) -> CleanupReceipt
async shutdown(deadline=None) -> CleanupReceipt
```

`cancel_scopes` immediately latches scopes and schedules owner cancellation; the receipt may identify pending cleanup. Disposal then waits on worker barriers (the invoke owner completes cancellation) and finally awaits close_context. No FastAPI event-loop blocking future waits. Runtime validates genuine OperationCapability, exact session/capability binding and matching grant before any business call; type imports can be lazy to avoid circular imports.

`backend/mcp/config.py` exports MCPServerConfig/MCPConfig plus `parse_mcp_config(raw, *, project_root, default_cwd, termination_grace_seconds)`. `backend/config.py` re-exports the names for compatibility and delegates parsing. Old empty configs remain cheap and require no executable/runtime checks.

### Ownership

| Implementer | Owns | Must not edit |
|---|---|---|
| Runtime implementer | `backend/mcp/**`, `backend/security/process_supervisor.py`, reusable process ownership helper in `backend/security/`, `backend/config.py`, MCP YAML section, MCP dependency pin, runtime/config tests + fixtures | agent_runner, tool_configuration, capabilities, main/API, frontend |
| Harness implementer | `backend/agent/**`, `backend/security/capabilities.py`, `backend/main.py`, Agent/Cycle API wiring, harness integration tests | runtime/config/supervisor files, frontend |
| Frontend implementer | shared frontend types/settings/controllers/tests, later the REA smoke script and deployment README assigned by root | backend production code, SPEC/plan |

No implementation agent writes SPEC/PRD. Root edits only plan/spec/docs. Any needed ownership change is coordinated before editing shared files.

## Task 1: Config, Immutable Catalog and Managed stdio Foundation

**Owner:** Runtime implementer. **Spec:** §§5–7, 10, 11, 17–18.

**Files:** Create focused `backend/mcp/{contracts,config,catalog,transport,runtime}.py` as needed; extend supervisor and add reusable ownership support; update only the relevant backend config parser/dataclasses, MCP YAML comments and requirements pin. Add `tests/test_mcp_config.py`, `tests/test_mcp_catalog.py`, `tests/test_mcp_transport.py` and a real local stdio fixture under `tests/fixtures/`.

- [ ] Write failing config/catalog tests: null/absent/commented servers, args=[], malformed/duplicate entries, url rejection, protected env, finite timeouts, unknown keys, defaults and project-relative cwd.
- [ ] Implement strict configuration, private launch fingerprint and deterministic catalog/aliases/envelope. Alias format and 60-character bound follow SPEC §10.1 exactly. Validate offline local references and schema dialects; raw catalog must remain unchanged.
- [ ] Add real fixture tests for pagination/cursor loops, optional/union/$defs parameters, zero-tool catalogs, complete descriptions, frame/catalog limits and unavailable projection.
- [ ] Extend ProcessSupervisor with owned bidirectional pipes; MCP stdout has one reader, stderr is separately bounded, stdin is serialized. Use SDK JSON-RPC types and SDK ClientSession; avoid SDK stdio_client spawning.
- [ ] Add private token + pidfd ownership cleanup shared security helper. Verify a setsid child exits, unrelated processes survive, identity changes/cleanup failure retain ownership. Preserve existing fetch behavior.
- [ ] Verify focused tests red then green and existing config/supervisor tests; publish concrete contract names to the harness implementer immediately before implementing the actor runtime.

**Deliverable:** Imports/config/catalog and real supervised initialize/list/close work without the Agent harness.

## Task 2: Context-owned Runtime, Calls and Cancellation

**Owner:** Same runtime implementer, reusing context. **Depends:** Task 1; may proceed while Task 3 consumes its contracts. **Spec:** §§11–13, 17–18.

- [ ] Write failing real-transport tests for isolated context state, lazy single-flight startup, startup failure, paginated revision mismatch, list_changed and process loss.
- [ ] Implement one background asyncio loop with per-connection owner tasks. Discovery connects temporarily and closes; actual connections are lazy and keyed by exact session identity/server with generation. Profile builds and `/config` do no I/O.
- [ ] Implement typed tools/call via public send_request, frozen host output validation and deterministic result observations. Cover success, empty/structured-only/multitext, isError, invalid output, unsupported media and resource-link metadata. Never auto-fetch resources or retry effects.
- [ ] Implement genuine capability/grant validation, pending invocation registration, actual outbound JSON-RPC ID capture and sticky abort scopes. Preserve owner SDK waiter through cancel grace; use an external deadline rather than premature SDK wait cancellation.
- [ ] Test Stop before register/write, cancellation terminal, no terminal/forced loss, startup cancellation, stale cleanup, timeout, crash and shutdown using real fixture processes and detached children.
- [ ] Verify invocation elapsed execution deadline plus bounded cleanup; preserve lost/catalog_changed until new context. Do not reconnect or replay calls.

**Deliverable:** Runtime/transport suite passes, no owned subprocess/thread leaks; interface is usable by Task 3.

## Task 3: Harness Catalog, v2 Selection, Capabilities and Tool Execution

**Owner:** Harness implementer. **Depends:** Task 1 public contracts, with fake runtime until Task 2 ready. **Spec:** §§8–10, 12, 14–15.

**Files:** Extend tool_configuration and capabilities; add focused `backend/agent/mcp_tools.py`; integrate selected entrypoints in agent_runner/local_llm_model/orchestrator; relevant existing/new tests.

- [ ] Write failing v2 candidate/snapshot tests. Compose BusinessToolCatalog with MCPServerCatalog without adding external tools to BUSINESS_TOOL_NAMES or hand-authored tool modules. Both MCP defaults are empty.
- [ ] Advertise v2 + one combined revision consistently through root/nested aliases. Validate server-level selections, strict v1/v2 shapes and revision rules; preserve locked v1 fingerprint/empty grants exactly. Include MCP fields in request payload fingerprint.
- [ ] Add immutable `mcp_server_grants: tuple[MCPServerGrant, ...] = ()` to OperationCapability; build only selected union grants during admission, narrow children to parent's basic subset. Pin launch fingerprint and catalog revision. No authority from task/model/browser defaults after acceptance.
- [ ] Build fresh session/profile MCPToolProxy wrappers with one `arguments: object` envelope and precise binding. A genuine binding must be required for direct invocation. Update `_tool_json_schema` and legacy prompt projection to use the exact stored schema; preserve native/legacy built-in shapes.
- [ ] Remove production MCPClient discovery from `_get_tools` and profile construction, including implicit dynamic non-business fallback. Keep import-time ALL_TOOLS built-in-only. Nonempty legacy helper MCP arguments must fail explicitly rather than start an unmanaged client.
- [ ] Route any MCP-containing tool turn through the typed result execution path, including single calls. Preflight-reject an entire turn containing two calls to the same server before any side effect. Other independent calls still run in the existing one-stage orchestration.
- [ ] Propagate failure status/content through ToolResult, CanonicalToolResult and legacy unsuccessful flags; retain calls/IDs/envelopes. Confirm opt-in omission preserves MCP failures.
- [ ] Use frozen schemas for reachable-profile local-memory budgets and retained compact payloads; do not spawn or rediscover while counting. Preserve provider equivalence and prefix history across normal/Stop/fallback/compact turns.
- [ ] Run focused tool catalog/native/legacy/manager/child/prefix/omission tests; update old mcp_probe expectations to explicit selected registration, not silent availability.

**Deliverable:** Selection and actual registered schemas/execution permissions agree for every profile; no hidden dynamic grants.

## Task 4: Lifespan, Stop/Disposal and Producer/Cycle Integration

**Owner:** Same harness implementer. **Depends:** Tasks 2–3. **Spec:** §§7–9, 13–15, 18.

- [ ] Wire runtime startup/discovery before constructing the active composite catalog, and publish unavailable/disabled metadata without spawning when agent.enabled=false. Inject the same runtime into AgentRunner; `/config` reads it.
- [ ] Bind exact AgentSession identity to invocation proxies after admission. Rollback removes provisional authority without leaked connections; profile/reset/child reuse retain expected frozen catalog and context-owned connections.
- [ ] Add targeted MCP cancellation to Stop and disposal captures. Cancel all pinned MCP scopes before Agent/child barriers, then close idle connections after barriers. Capture late children under existing admission/disposal rules.
- [ ] Make inactive TTL cleanup schedule/await context closure without discarding failed cleanup ownership. Shutdown seals admissions, cancels calls, waits barriers, closes runtime/processes and joins its loop thread.
- [ ] Preserve existing producer request_accepted/done behavior and recoverability. Carry v2 snapshot through existing metadata only; no new SSE protocol, no prompt runtime-ID fields.
- [ ] Pass Cycle-start candidate through its existing admission path for shared and independent contexts; old/no-config Cycle MCP selection stays empty. Do not change submitted Cycle lifecycle/bookmarks or Answer-now.
- [ ] Add actual runner + real stdio fixture tests for successful state reuse, profile switch, manager/child isolation, pre-accept failure, delete while tool blocked, targeted Stop and state-loss observation.
- [ ] Run existing lifespan, recovery, Stop, security, Cycle, local-memory and compact affected regressions.

**Deliverable:** End-to-end backend works with the real fixture through public Agent APIs and existing producers.

## Task 5: Shared Frontend Server Selection and Recovery

**Owner:** Frontend implementer. **Depends:** fixed v2 wire contract; implementation can start in parallel. **Spec:** §§8, 15, 18.

**Files:** `frontend/src/lib/agent-tool-configuration.ts`, API types/parsers/cache bootstrap, shared advanced-settings UI/controller, mounted route/Cycle/recovery tests. Do not duplicate route logic.

- [ ] Add failing tests for v2 server catalog/candidate/snapshot parsing and two cache keys `managerAgentMcpServers`/`basicAgentMcpServers`. Missing/invalid keys use empty defaults; [] wins. Preserve existing v1 fixture behavior where the backend advertises v1.
- [ ] Render separate manager/basic MCP checklists, one item per server with actual count, unavailable reason and full-exposure explanation. Do not put aliases into business-tool arrays.
- [ ] Translate cache fields explicitly into snake_case first-request candidate fields. Keep pending/locked rendering authoritative from accepted/recovered snapshots; stale response/recovery cannot change another context.
- [ ] Refresh stale catalogs, drop removed/unavailable future defaults with one notice, and show old locked selections without rewriting. Consistently handle root/nested version aliases and invalid v2 payloads.
- [ ] Apply the new fields to server defaults/reset/Cycle candidate capture. Plain Chat sends no MCP candidate. Preserve mode/pagehide/detach versus Stop/delete semantics.
- [ ] Verify mounted Text/Vision × Chat/Agent paths with existing real client/fake I/O helpers; cover pending accept/reject, recovery/Retry, Stop/Clear and locked settings.
- [ ] Run relevant node test files with `node --test --experimental-strip-types`, `npm run type-check`, and one frontend production build if the changed surface and environment support it.

**Deliverable:** UI selection, submitted candidate and displayed accepted snapshot agree without authority inferred from browser state.

## Task 6: Reproducible REA Smoke Lane, Integration Verification and Handoff

**Owner:** Reuse frontend implementer after Task 5 for the smoke CLI; the integration implementer completes remaining CLI/backend work if the original worker becomes unavailable. Root writes the deployment guide and final documentation. No auditor assigned.

**Files:** Add a bounded explicit smoke CLI under `scripts/` and a deployment/acceptance guide under `docs/`; extend integration fixture tests where the owning implementer needs coverage.

- [ ] Add an explicitly invoked REA acceptance script using the actual public MCP runtime path and canonical temporary context/capability. It must never run setup, install packages or alter active YAML. Arguments select absolute Node/entry paths and optional provider fixture.
- [ ] Record actual version/identity/schema digest, empty binary_session call, static-JavaScript Evidence round trip on one connection, isolated second context, error handling and cleanup receipts. Optional Ghidra lane is gated on real prerequisites.
- [ ] Provide fixed `rea-agents@6.8.0` acquisition instructions and Node engine check. Do not automatically upgrade system/frontend Node, install Java/Ghidra, or use mutable latest for acceptance.
- [ ] If the current Node 24.13.0 remains unsupported, use an isolated ephemeral test runtime/package only if safely available, without changing project runtime configuration; otherwise explicitly report the live lane prerequisite, while completing all fixture/code work.
- [ ] Run the assembled backend focused suite plus relevant existing regressions, frontend type-check/routes/Cycle tests and syntax checks. If a failure is caused by this change, send it back to the original implementer and verify the fix. Do not weaken safety or rewrite tests merely to hide failures.
- [ ] Report exact validation results, real-lane status, limitations and modified subsystems. Leave the work uncommitted; independent audit is deliberately deferred by the user.

## Preflight Conflict Scan and Material Rulings

| Pair / task | Interface or conflict checked | Resolution |
|---|---|---|
| 1/2 | Catalog and actor share MCP modules | Same implementer serializes foundation then runtime |
| 1/3 | Config/runtime contracts vs capabilities/proxies | contracts.py types fixed above; only foundation edits config.py; lazy capability import |
| 2/4 | Cancellation must precede barriers | cancel_scopes is a nonblocking latch/schedule operation; invoke owner drains before barrier completes |
| 3/5 | v2 aliases and snapshot fields | Same names/revision rules from SPEC §8; old locked v1 never silently upgraded |
| 4/5 | Producer/recovery/Cycle semantics | Existing wire owner only; shared frontend changes; no new SSE/bookmark state |
| 5/6 | Frontend and acceptance script ownership | Reuse same implementer after UI verification |
| All tasks | Tests agree with constraints | Real process/route tests, no Git/worktrees/auditor; self-check required |

Ruling: work in the supplied workspace without branch/worktree inspection or creation — AGENTS.md permits the normal workspace and disallows unauthorized Git — isolated file ownership avoids concurrent write conflicts.

Ruling: use three implementation agents concurrently for disjoint files rather than the skill's serial fresh-agent/reviewer loop — user explicitly requests delegated coding, defers audit, and AGENTS.md requires context reuse — cross-module contracts above are the coordination boundary.

Ruling: keep one coarse status table below instead of SDD scratch ledgers or per-step report documents — AGENTS.md prohibits detailed per-step summaries — errors/rulings are reported compactly through messages.

Ruling (2026-11-02): pinned REA 6.8.0 package inspection supports compact/full input but only full/off output, unlike current main documentation — use compact input/full output in examples and test the complete actual catalog — output off requires an explicit documented server choice, never implicit tool or input-schema removal.

Ruling (2026-11-02): the original harness/frontend workers and then their integration replacement reached model usage limits after preserving their changes. The existing runtime implementer takes over the remaining integration/CLI work once runtime changes are stable. This reuses four agents across the feature lifetime, with no independent auditor assigned.

## Execution Status

| Group | State |
|---|---|
| Runtime/config/catalog/transport (Tasks 1–2) | Implemented — final runtime/config/supervisor/harness/CLI combination passes 143 tests |
| Harness/API/lifecycle (Tasks 3–4) | Implemented — real transport/public producer integration verified; broader regression limitations recorded below |
| Shared frontend (Task 5) | Implemented — 1,179 tests, type-check and build:verify passed; root checked the captured outputs |
| REA lane and assembled verification (Task 6) | Implemented — real pinned REA lane passed; guide written; independent audit remains deferred |

## Final Verification and Remaining Limits

This section records the initial implementation handoff, when independent audit was deferred. The subsequent user-authorized audit, report comparison, fixes and newer verification are tracked in [MCP audit remediation](2026-11-02-mcp-audit-remediation.md); its audit status and later results supersede this historical handoff.

- Real REA 6.8.0 with isolated Node 24.22.1: **passed**, all 229 tools discovered with compact input/full output. Model tool-schema JSON is 326,921 bytes (SHA-256 `03e1246615527e6992b6c7eb02ae849637b24b93f8f5576064555f3eaef54e98`). Empty `binary_session`, JavaScript analysis, actual Evidence records, profile reuse, independent-context records, typed errors, pre-registration Stop and post-write Stop were exercised. Post-write Stop required bounded forced closure and correctly left `mcp_state_lost`; cleanup receipts, runtime thread and recorded process pidfds confirmed termination. Optional Ghidra lane was **skipped**, as prerequisites were not supplied.
- Frontend: **1,179 passed**, type-check and `build:verify` passed. Python syntax compilation of 19 relevant production/CLI modules passed.
- The real REA lane exercises the application MCP runtime directly. Agent/public-producer integration uses controlled inference responses; no live local inference-server-driven REA conversation was claimed.
- Final assembled affected backend command: **621 passed, 26 failed, 4 skipped**, with two upstream deprecation warnings. This is **not** a fully green repository regression run. Failures remain in Stop/Answer-now (18), recovery (4), multi-agent fixtures/config expectations (2), compact profile fixture (1), and retained deterministic child-ID collision expectations (1).
- The four retained recovery assertions conflict with the current producer compensation/retry lifecycle. The child-ID test expects an alternate allocation while the current allocator rejects the retained deterministic identity. Frozen Answer-now paths/tests, active user YAML defaults, and fail-closed lifecycle behavior were preserved. No Git baseline comparison was authorized, so the entire remaining failure set is not claimed to have been proven pre-existing.
- No Git commands, commits, worktree creation, client registration or independent audit were performed. Active `mcp.servers` remains empty; the deployment guide explains installation, uncommenting a complete entry, backend restart and selection in a new context.
