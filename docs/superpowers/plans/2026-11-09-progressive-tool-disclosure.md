# Progressive Tool Disclosure Implementation Plan

> **For agentic workers:** Use superpowers:subagent-driven-development with the user's explicit overrides: coding agents implement production changes only; the primary agent writes/runs tests and owns integration. Do not dispatch code/config auditors. Do not run git commands, create worktrees, or write detailed step summaries under .superpowers.

**Goal:** Replace eager MCP schema exposure with full on-demand Skill reads, optional browsing, exact-name definition reads, and a fixed execution gateway.

**Architecture:** Keep the complete immutable MCP catalog and existing context-owned runtime. Expose three repository-owned gateways to manager/basic profiles; external definitions enter canonical observations only. Associate Skills with authorized servers through deployment metadata, without changing the original Skill body.

**Tech Stack:** Python/FastAPI/smolagents/MCP SDK; Next.js/React/TypeScript; existing pytest and Node test harnesses.

**Spec:** `docs/superpowers/specs/2026-11-09-progressive-tool-disclosure-spec.md`

## Global Constraints

- All plans and primary/subagent messages are English. The primary alone owns PRD/SPEC edits.
- Reuse three coding agents across related follow-ups; never exceed six coding agents. Agents must not write/run tests, verification commands, linters, builds, benchmarks, or audit reviews.
- The user authorized uninterrupted implementation. Do not insert a plan-approval stop or invoke a review gate.
- No git commands, commits, branches, worktrees, dependency-source edits, package upgrades, or auditor agents.
- Preserve the pinned REA 6.8.0 Skill verbatim, including references. Ignore migrated upstream materials, not framework code/tests/configuration.
- MCP runtime migration is conditional. Keep the working external installation unless relative-resource/deployment needs require relocation; keep Node and optional engines in their existing installations.
- Only built-in schemas/generic instructions enter system/native tools. Preserve disclosed observations and cache-first compact sources, provider equivalence, canonical dialect, Stop ownership, and frozen context authority.
- Existing Text/Vision server selection and v2 request fields remain. Generic gateways are infrastructure, not new checkboxes.
- Defaults: browse_page_size=32, read_tool_max_batch_size=16, max_observation_bytes=262144. Budgets are configurable, positive integers; never truncate selected definitions/Skill bodies.

## Implementation Boundaries and Ownership

| Owner | Exclusive files/responsibility |
|---|---|
| Coding agent A: MCP gateways/config | `backend/mcp/{config,contracts,catalog,runtime,disclosure}.py`, `backend/agent/mcp_tools.py`; optional exports in `backend/mcp/__init__.py` |
| Coding agent B: Agent integration | `backend/agent/{tool_configuration,agent_runner,local_llm_model}.py`, `backend/tools/skill_ops.py`, `config/config-agent-prompts.yaml`; `backend/config.py` only if necessary for configuration integration |
| Coding agent C: deployment/frontend | `config/config-agent-operation.yaml`, `.gitignore`, migrated `backend/skills/reverse-engineer-anything/`, `docs/how-to-use-mcp.md`, frontend production files for metadata/display; later `scripts/verify_mcp_rea.py` if needed |
| Primary | This plan, all test/fixture changes, all command-based validation, test execution, integration decisions and SPEC clarifications |

Do not cross an ownership boundary without an explicit message to the primary. Share interfaces below; changes become visible in the existing shared checkout.

## Shared Interfaces

- `MCPDisclosureConfig` in `backend/mcp/config.py`: immutable defaults above. `MCPConfig.disclosure` uses it; `MCPServerConfig.skills` is a tuple of exact Skill frontmatter names. Missing fields retain backward compatible defaults. Parse/validate explicit Skill associations against the project's Skill directory.
- `MCPServerCatalog.public_metadata()` advertises `exposure_mode='progressive'`. Bind Skill associations in immutable metadata so configuration fingerprints reflect them, without treating an association as authority.
- `MCPGatewayTool` in `backend/agent/mcp_tools.py`: common bound-session base with `_runtime`, `_session`, `_profile_name`, existing injected capability/scope fields, and `.mcp_gateway_schema` returning a static gateway JSON schema.
- `MCPCallTool(MCPGatewayTool)`: `.name='call_mcp_tool'`; `.preflight(arguments: dict) -> str` strictly validates the outer request, authority and original target schema and returns its actual server ID. It has no execution side effects.
- `build_mcp_gateway_tools(*, runtime, session, profile_name) -> list[MCPGatewayTool]` returns `browse_tools`, `read_tool`, `call_mcp_tool`, in that order. Bound snapshots supply permitted definitions; no I/O during construction.
- Gateway `forward` signatures: `browse_tools(server=None, cursor=None, limit=None)`, `read_tool(tools: list[dict])`, `call_mcp_tool(server: str, name: str, arguments: dict)`. Original target names remain raw, case-sensitive names in arguments; no native target aliases.
- Browse/read results use `MCPToolInvocationResult` to retain typed failures through the orchestrator. Success payloads go in structured content and canonical observation; execution results retain the actual server/name in observation metadata without altering target data or canonical tool-call IDs.
- Gateway instances are recognized by actual class identity, not arbitrary attributes. Keep any legacy proxy implementation isolated from live profile construction; old aliases must not remain live tools.
- Snapshot marker: `mcp_disclosure_protocol='progressive_v1'`; include it and static gateway schema definitions in fingerprint/catalog compatibility. Reject old markerless contexts before new inference, including candidate=None paths; do not rewrite their history.
- `list_skills` keeps existing name/description/path/full-read behavior and optionally adds `mcp_servers` filtered to current profile grants, using configured associations from frozen context data.
- Frontend metadata accepts progressive exposure; preserve legacy metadata parsing where needed to display existing records, never enabling eager exposure in new Agent requests.

## Coverage Focus

1. An upstream description embeds parameter tutorials: browsing must not copy that tutorial; read_tool must return it intact.
2. Generic call mixed with a built-in side effect has invalid target arguments or duplicate same-server calls: reject the entire stage before execution.
3. A markerless old snapshot is sent without a new candidate: fail with a new-context explanation rather than switching its system prefix.
4. Same names across servers or against built-ins: use exact server/name and preserve correct target attribution.
5. A model reads definitions and then compact/retry/handoff occurs: retained observations remain canonical; the native tool set stays fixed per profile.

## Task 1: Primary Baseline and Red Tests

**Files:** `tests/test_mcp_disclosure.py` (new), existing MCP/Agent tests, frontend `agent-tool-configuration.test.mts` as needed.

- [x] Record the existing focused test baseline with `.sglang/bin/python -m pytest tests/test_mcp_config.py tests/test_mcp_catalog.py tests/test_agent_mcp_harness.py -q`.
- [x] Add initial failing tests proving progressive metadata and strict disclosure budget configuration, including rejection of bool/unknown fields and independent defaults.
- [x] Run the new tests and confirm failures reflect missing progressive behavior.

## Task 2: Coding Agent A — Catalog Configuration and Bound Gateways

**Files:** Agent A's ownership above. **Consumes/produces:** Shared Interfaces.

- [x] Implement strict disclosure configuration and exact Skill associations; do not change existing transport/lifecycle semantics.
- [x] Add bounded authorized browse/read logic, deterministic pagination tied to profile/revision, purpose-only browse projection with conservative title/empty fallback, and lossless inputSchema reads.
- [x] Implement the three static gateway schemas and bound wrappers. Reuse the exact-session/capability/run/call-ID/registration-token binding for execution.
- [x] Strictly preflight original argument schemas before execution; preserve target errors and same-server identity. Keep metadata-only reads local.
- [x] Return target-attributed typed results; no schema expansion, code execution, network discovery, retries, or new sandbox.

**Primary verification:** Gateway tests cover empty grants, unselected servers, nested schemas/local refs, same names, cursor misuse, limits, partial read errors, non-object arguments and typed result attribution.

## Task 3: Coding Agent B — Live Profiles, Protocols and Skill Discovery

**Files:** Agent B's ownership above. **Consumes:** Agent A's shared interfaces.

- [x] Replace live MCP proxies with the three gateways for manager/basic, keeping coordinators' existing restrictions.
- [x] Render generic gateway instructions only. Remove eager legacy schema concatenation; native model schemas use static gateways and never concrete MCP definitions.
- [x] Route gateway operations through existing typed-result orchestration; preflight call_mcp_tool targets and duplicate servers before any tool executes. Keep existing dispatch/computer-use rules.
- [x] Pin progressive snapshot markers/schema fingerprints and reject old snapshots even with candidate=None; preserve old record read/Stop/cleanup access.
- [x] Add observation-only Skill/server associations without changing original Skill contents or granting executable authority.
- [x] Preserve memory serialization, current dialect and cache-first compact sources; budget prediction uses the actual fixed gateway schemas.

**Primary verification:** Parser → process_tool_calls → gateway → runtime integration for legacy/native, manager/basic, mixed-stage rejection, child isolation, observation history, compact source preservation and markerless snapshot rejection. Reuse real runtime fixtures; update obsolete full-exposure assertions.

## Task 4: Coding Agent C — Skill Deployment, YAML and Shared Frontend

**Files:** Agent C's ownership above. **Consumes:** progressive metadata and Skill association fields.

- [x] Add precise ignore rules before copying all bundled REA Skills/resources into direct discoverable `backend/skills/` directories, preserving bytes/modes and rejecting collisions rather than overwriting local changes.
- [x] Determine runtime relocation necessity from actual relative references. Preserve the working external runtime unless required; if moved, preserve the entire necessary package layout and update argv/cwd safely.
- [x] Add `mcp.disclosure` defaults and REA `skills` association in the selected operation YAML; preserve Node, provider schema profiles, deadlines and permissions.
- [x] Adapt shared frontend progressive metadata parsing and gateway target display using existing event fields; keep route capabilities and server selection unchanged.
- [x] Update MCP usage documentation for observation disclosure, Skill restore/deployment, optional runtime relocation, and the existing runtime lifecycle.

**Primary verification:** Exact source/destination Skill file hashes/modes, ignore-rule matching without git, real configuration loading, shared frontend tests/type-check, Text/Vision route tests and actual REA startup through configured paths.

## Task 5: Primary Integration and Real Acceptance

- [x] Write and run the full targeted behavioral tests, sending concrete production-code failures to the same owning coding agents. Agents fix code only; the primary reruns validation.
- [x] Run existing MCP config/catalog/transport/runtime/process ownership, Agent integration and relevant Skill/canonical history/compact tests.
- [x] Run frontend configuration/stream/route suites and `npm run type-check`; run a build only if uncovered concerns justify it.
- [x] Use the existing real REA runtime acceptance script for lifecycle checks and add a primary-owned opt-in parser-to-gateway test for the progressive Skill/JavaScript/Evidence path, exact context isolation and compact-source retention. Do not repeat token-baseline measurements or launch a new inference service.
- [x] Recheck actual model-request messages/tool arrays through captured requests: built-in/gateway definitions only in system/native tools; full disclosed content remains in canonical observations and compact sources.
- [x] Update task checkboxes and report changes, test evidence and any concrete limitations. Do not dispatch auditors, run git, or claim unexecuted real acceptance.

## Preflight Conflict Decisions

| Boundary | Decision |
|---|---|
| A/B gateway classes and schema projection | Exact Shared Interfaces above; B may code against these while A implements them. |
| A/B snapshot/Skill association data | A owns config/catalog fields; B owns frozen snapshot projection and observation exposure. |
| B/C configuration | B owns prompt YAML; C owns operation YAML. No shared-file editing. |
| B/C target display | Backend retains target server/name in existing arguments/results; frontend reads these fields without a new protocol. |
| All tasks/tests | Tests and test changes are exclusively primary-owned; no agent validation commands. |
| All tasks/git/workspace/review | User's explicit restrictions override skill defaults: current checkout, no git, no reviewers, no detailed .superpowers ledger. |

Self-check: Tasks 2–4 cover SPEC Sections 2–8; Tasks 1/5 exercise Section 9, including the five Coverage Focus cases. This plan does not add an approval stop or delegate SPEC authorship/review.

## Primary Validation — 2026-11-09

- Backend focused regression: **220 passed**, one installed-REA opt-in case skipped in the ordinary run. These synthetic fixtures isolate configured live MCP deployments in the test process; the active YAML is unchanged by that isolation.
- Installed-REA opt-in case: **1 passed**, covering intact Skill discovery/read, parser-to-gateway JavaScript analysis, Evidence lookup, context isolation, fixed schemas and retained compact sources.
- Existing real REA lifecycle acceptance: **passed**; both contexts closed, runtime thread stopped, recorded process leaders exited. Optional Ghidra lane skipped because its provider fixture/JDK/Ghidra were not supplied. Report: `/tmp/progressive-rea-runtime-report.json`.
- Frontend combined tests: **107 passed**, including shared Text/Vision Chat/Agent routes, progressive selection metadata and actual target cards. TypeScript type-check passed.
- Deployment: all **8** REA Skill files match source bytes and modes; precise ignore rule present. Runtime relocation was unnecessary because relative Skill resources are self-contained; the verified external runtime and launch fields were retained.
- Three coding agents implemented production files only. The primary owned all test code and test execution. No git commands, worktrees, code/config auditors, dependency upgrades or new inference services were used.

Backend suite log: `/tmp/progressive-disclosure-final-backend.log`. Frontend suite log: `/tmp/progressive-disclosure-final-frontend.log`. Restart the backend to load deployment changes and create a new Agent context; old eager-disclosure contexts are intentionally not migrated in place.

## Audit Follow-up Plan — 2026-11-09

The user's subsequent instruction explicitly authorizes one independent code/config auditor, superseding the implementation-phase restriction above. That auditor received the approved SPEC and implementation files, but no external audit report, findings, or hints. The primary compared the delivered independent report with the external report and reproduced defects before assigning fixes.

The previous 220-pass result is a **focused result with process-local MCP configuration isolation**, not a full regression result. It cannot establish default-suite health. The follow-up must use production configuration copy support, remove the integration fixture workaround, and report complete active-suite results separately.

### Assessment and Fixes

| Finding | Independent assessment / decision |
|---|---|
| Configuration deepcopy failure | Both audits identified it; the primary reproduced it. Fix immutable production configuration copy/pickle support, rather than replacing production MCP configuration in tests. |
| Missing ignored Skill blocks startup | External report only; reproduced by the primary with an empty project root. Missing/invalid/ambiguous optional document associations produce a path-specific warning and are skipped. Malformed configuration syntax remains an error. Pure MCP access and browse fallback remain available. |
| Browse includes inline argument help | Independent auditor only; reproduced with a mixed purpose/tutorial paragraph. Retain only clearly separable purpose text and apply the same conservative checks to title fallback. Never alter full read_tool content. |
| Browse/read limits checked after side effects | Independent auditor only; reproduced through parser -> process_tool_calls with a mixed side-effecting tool. Preflight complete request structure, configured limits, and duplicate identities before stage execution; preserve permitted per-item read errors. |
| Cursor uses recyclable object address | Independent auditor only. Bind to a fresh per-context incarnation nonce plus existing profile/revision/grants; keep process-local signing and fail closed on restart. |
| Stale full-exposure tests and dead proxy/alias envelopes | Update assertions to fixed gateways and exact server/name. Remove the unused direct proxy/envelope representation and its obsolete alias collision rejection; preserve raw upstream schemas and validation. Update the runtime diagnostic script's schema representation. |
| Divergent gateway defaults / duplicate fingerprint schema payload | Share one Python fallback constant and make checked-in YAML match it. Keep an explicit administrator override. Use catalog revision hashes instead of reserializing derived native schema envelopes. Preserve Skill associations in internal compatibility hashing. |
| Server-list revision / unused public Skill associations | Use the actual frozen combined catalog revision. Keep Skill bindings internal and expose them through list_skills observations, not unused frontend fields. Exclude Skill associations from process launch identity. |
| Multiworker cursor concern | No new restriction: backend startup already calls effective_backend_workers(), enforcing exactly one worker even when OCR is disabled. Document this existing process-local contract. A stable signing key alone would not make in-memory sessions portable. |
| Frontend full metadata reader | Retain deliberate read compatibility for existing records. It grants no backend authority and cannot re-enable eager disclosure. Add an explanatory comment rather than remove supported legacy reading. |
| Generic instruction blacklist | Do not blacklist every arbitrary MCP tool/server name: common names collide with ordinary prose and built-ins. Fixed gateway schemas and captured-request regression tests enforce the implementation boundary; administrators must keep overrides generic. |
| Skill migration / exec allowlist | Migration and ignore rules were explicitly required by the user and stay. Do not change unrelated executable authorization. Clarify that the current policy already permits Node/npm-family commands and that MCP selection does not grant/revoke CLI authority. |

### Ownership and Execution

- Reuse coding agent A for MCP configuration, raw catalog cleanup, gateways, purpose projection, cursor scope, and request validation helpers.
- Reuse coding agent B for Agent-side universal gateway preflight, per-context nonce, shared fallback wiring and compatibility hashing.
- Reuse coding agent C for documentation clarifications, frontend legacy-reader comment, and the existing runtime diagnostic script.
- The primary owns SPEC clarifications, all tests/fixtures, integration, and verification. Coding agents run no tests, builds, linters, validation commands, or git commands.
- Reproduce targeted failures, run the entire active backend suite (excluding archived tests/test.old to avoid duplicate test module names), enumerate all frontend test files, type-check, and repeat the real installed-REA path after production changes. Report unrelated/environment failures explicitly; do not relabel focused evidence as full verification.

### Follow-up Verification

All follow-up commands use the normal production configuration object. The integration fixture now calls `deepcopy(get_config())` directly; no process-local MCP replacement or dependency changes are used.

- Full active backend run: **4,619 passed, 140 failed, 8 skipped**, in 520.93 seconds. Command: `.sglang/bin/python -m pytest tests --ignore=tests/test.old -q --tb=short --show-capture=no`. This is a completed broad run, not a focused result. Root-level discovery without the archive exclusion first failed collection because an archived module and an active module share a basename. Log: `/tmp/progressive-audit-active-final.log`.
- The broad run collected the cursor assertion before its update. Subsequent inspection also found an incomplete `__new__` Agent test fixture, a Computer Use test excluding mandatory fixed gateways, and two stale routing assertions. The primary corrected those fixtures/assertions without weakening production authorization. A request-scoped usage test also passed on isolated replay without a code change. Replaying **all 140 failing node IDs** after the final changes produced **6 passed, 134 failed**. This is a failure replay, **not another full-suite run**. Log: `/tmp/progressive-audit-failure-replay-final.log`.
- The remaining 134 failures are recorded rather than silently bypassed. They include admission/API mock or contract mismatches, unavailable Session Hub fixtures, required image-capability arguments missing from tests, Computer Use parser/render/calibration expectations, and launcher/documentation assertions. For example, `test_write_memory_images.py` omits the required `capability` argument; Computer Use tests request `reobserve` although the active stage decoder accepts `observe`; several Stop/API tests lack a live Session Hub. Their respective subsystem contracts still need assessment: this audit does not classify every residual as a stale test or establish every failure's historical origin. The frozen Answer-now implementation/tests were not changed. These residuals prevent a claim that the entire repository is green.
- No `mappingproxy`/pickle failure remains in the completed full run. `test_tool_feedback_omission.py`, `test_get_tools_no_load_images.py`, `test_native_raw_tool_disclosure.py`, and `test_native_tool_lifecycle.py` had no failures in that run. The original deep-copy issue was fixed in production rather than hidden by a fixture.
- Frontend: all **100 discovered test files / 1,241 tests passed** using Node's test runner; `npm run type-check` passed. Discovery included every `.test.mts`, `.test.mjs`, and `.test.cjs` outside dependencies/build output. Logs: `/tmp/progressive-audit-full-frontend-final.log`, `/tmp/progressive-audit-typecheck.log`.
- Installed REA parser-to-gateway acceptance: **1 passed**. Command: `RUN_REA_DISCLOSURE_ACCEPTANCE=1 .sglang/bin/python -m pytest tests/test_agent_progressive_disclosure.py::test_installed_rea_skill_parser_gateways_evidence_and_context_isolation -q`. Log: `/tmp/progressive-audit-installed-rea.log`.
- Updated runtime diagnostic script: **passed**, with `catalog_schema_format=raw_mcp_definitions_v1`; both context cleanups and shutdown succeeded, the runtime thread stopped, and both recorded process leaders exited. Command: `.sglang/bin/python scripts/verify_mcp_rea.py --node "$HOME/.nvm/versions/node/v26.13.0/bin/node" --entry /opt/llm-mcp/rea/node_modules/rea-agents/scripts/rea.mjs --report /tmp/progressive-audit-rea-runtime.json --timeout-seconds 180`. Optional Ghidra prerequisites were not supplied; no token baseline was remeasured.
- All **8 migrated Skill files** still match upstream bytes and modes; the exact ignore rule remains. No git commands, worktrees, package upgrades, backend restarts, or inference-service launches were performed.

Final combined focused backend regression: **326 passed, 5 skipped**, using the normal configuration and the twelve files below. Log: `/tmp/progressive-audit-combined-final.log`. The separately enabled installed-REA test above also passed.

```bash
.sglang/bin/python -m pytest \
  tests/test_mcp_disclosure.py tests/test_agent_progressive_disclosure.py \
  tests/test_agent_mcp_harness.py tests/test_agent_mcp_integration.py \
  tests/test_mcp_config.py tests/test_mcp_catalog.py tests/test_mcp_runtime.py \
  tests/test_agent_tool_runtime_integrity.py tests/test_agent_local_memory_integration.py \
  tests/computer_use/test_agent_executable_attachment.py \
  tests/computer_use/test_operator_agent_test_cli.py tests/test_multi_agent_runner.py -q
```

Browse descriptions intentionally fail closed to a safe title or empty text when the lexical purpose projection cannot separate usage instructions, including unknown-language text; complete Skill and definition reads remain verbatim. Deploying the file changes still requires a backend restart and a new Agent context; this audit did not interrupt running user sessions.
