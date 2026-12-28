# LLM-Deployment 仓库指南

## 1. 协作规则

### 1.1 git rules （本条原则的优先级 高过任何 skills）
1. 强烈不建议使用 `git stash`. 
2. 除 `git diff` 及 `git log` 之外，使用任何 git 命令前，要征得用户的许可；当用户显式要求 或许可使用 git 命令时，不需要向用户汇报具体 git 使用记录。
3. 若在未得到用户许可的前提下 使用了任何 git 命令，需要使用**加粗**文字向用户汇报，`git diff` 及 `git log`除外。

### 1.2 主 Agent 与子 Agent

1. 主 agent 负责信息收集、方案规划、任务分发，各 sub-agents 负责执行具体任务如 editing, coding. 
2. 若多个 sub-agents 同时工作时，注意它们之间不要有业务冲突，否则会相互干涉。对于类似任务，尽量**复用**同一个 prior context of sub-agent。对于一个 coding plan，须合理规划任务，并且让 同一个 sub-agent 串行做“不同 且相似/相近 的任务”，让 sub-agent 复用其 context；本条命令 不是“不允许 主 agent 只能调用1个 sub-agent”，而是 主 agent 需要根据 coding plan 来规划不同 sub-agents 的任务，记住 整个 life cycle 中 主 agent 调用的 sub-agent 总计不应超过2个。
3. 强制要求 主 agent 全程 主要使用英语跟各个 sub-agent 交流。
4. 不能让 sub-agents 写 PRD/ SPEC 文档，必须由 主 agent 来写。
5. 只有涉及到较大工程变更的（如新增复杂功能、框架变更），才会派 subgent；对一般的简单任务，无需派 subagent. 

### 1.3 Superpowers

1. 欢迎使用 skills of Superpowers；但，如果你准备应用它们, 那么记住以下这条命令（overwrite those commands in skills ）：不要在 `/.superpowers` 里面记录 implementing plan 中的每个 coding step 小结（Detailed summaries, such as those prepared for each chapter, should not be included in any documents），那样太费 token 额度了。 
2. 不是说“不让写文档了”；对于大的框架变更 以及 较为复杂的新功能增添，是要在 coding 之前写 spec/PRD and implementing plans 的，以上命令只是在说“不要对每个 plan step 都写阶段性小结”。
3. 小的代码改动，完全不需要写 PRD 或 coding plans. 

### 1.4 工作树与分支

1. 当 main 中没有 未提交的 代码文件（不包含各类文档）时，不要擅自创建 .worktree/ .worktrees/ .branch ，除非用户指定；
2. 当 main 中有**大量**代码文件没有 commit 时，可以询问用户是否需要新建 .worktree/ .worktrees/ .branch ；
3. 通常情况下，以 main 分支为主要工作分支。

### 1.5 日常协作与经验维护

1. When the user makes an obvious spelling mistake, ask them to confirm the intended spelling before implementing or adopting it, especially in CLI/API names.
2. 不要将隐私信息写入仓库，如 `/home/userABC`, 局域网 IP 地址除外。
3. 写代码块或者代码文件时，尽量遵守模块化设计（方便复用各个基础功能，但不要为了强行遵守而把基础功能打散成数量众多的“颗粒”）。
4. 如果用户要求“将 编程过程中获取的各类经验方法 汇总成简短的 AGENTS 注意事项”，记住一条规则：本 AGENTS.md 针对每一条经验 只写入150字以内的简短说明，说明的最后 附一句“详情请参考 `/docs/lesson-learnt/踩坑记录n.md` 第几行”（ 或以 “issue 本身”为名字的 md file）。把详细的 "issue description + root cause + verified solution" 详细三要素写入对应 md file. 
5. 本 `AGENTS.md` 可能有少量过时内容，若其描述 与仓库实际代码不符或冲突，则应结合仓库实际代码 综合地来看；如果实在有拿不准的地方：一定要先向 user 求证、咨询。
6. 如果项目文件夹内有任何机密文件，如某个存储了用户 token key 的 `.env` 文件，需要将它们放入 `.gitignore`，并且告知用户最好将机密文件转存至本机的其它路径（非本项目文件夹内）；如果本仓库任何代码调用了机密文件（如上述 `.env`中的密钥），则建议通过 yaml config 灵活配置机密文件的调用路径——让程序读取项目文件之外的机密文件。

### 1.6 Python 环境与配置

1. Python 环境：
Path: ./.sglang
Note: 使用 uv 管理环境；不要擅自修改依赖包源码，如有必要修改，须先征得用户同意。
2. 功能配置：对于仓库各个功能的重要参数或者需要灵活调试的参数：尽量不要硬编码，Do not hardcode.正确做法是：在 `/config/` 中的 yaml 配置文件中统一配置，并且做到参数的正确、有效传参。

## 2. 架构与源码入口

### 2.1 部署与配置

| 层级 | 实现 | 启动入口 |
| --- | --- | --- |
| 推理 | Jetson Thor 上的 SGLang 或 vLLM | SGLang 用 `scripts/1_A_start_sglang.sh`。vLLM 用 NVIDIA NGC 容器：HF snapshot 用 `scripts/1_B_start_vllm_container_with_snapshots.sh`，独立模型目录用 `scripts/1_C_start_vllm_container.sh` |
| 后端 | Python / FastAPI / smolagents，`backend/main.py` | `scripts/4_start_backend.sh` |
| 前端 | Next.js 14 / React / Tailwind，`frontend/` | `scripts/5_start_frontend.sh` |
| 局域网入口 | 同源 HTTPS / WSS 网关 | `scripts/6_start_gateway.sh`，见[局域网准入与 HTTPS 运维](docs/lan-access-security.md) |

- `config/config-overall.yaml` 选择实际生效的子配置。模型信息优先取选中 infer YAML 的 `model` 段，旧同名 model YAML 用于兼容回退。推理服务参数沿 infer YAML → 启动脚本 → 引擎生效，`backend/config.py` 负责后端配置建模。用 `/config` 的 `inference.active_backend` 确认实际 provider。
- `config/config-agent-operation.yaml` 配置 Agent 入口、工具及 MCP；`config/config-agent-prompts.yaml` 管理 profile 提示词；`config/config-misc.yaml` 管理 compact 和 Cycle。其余配置和可选 OCR / ASR 服务见 [README](README.md)。

### 2.2 按任务定位

先用 `rg` 定位符号，按调用链读取相关范围。

| 改动面 | 入口 |
| --- | --- |
| Chat、Agent API | `backend/api/chat.py`（`/v1/chat/completions`）、`backend/api/agent.py`（`/v1/agent/chat`） |
| Agent 会话、编排与推理 | `backend/agent/agent_runner.py`、`backend/agent/orchestrator.py`、`backend/agent/local_llm_model.py`、`backend/llm_service.py` |
| 前端对话 | `frontend/src/app/page.tsx` 和 `frontend/src/app/vision/page.tsx`；共享受控组件在 `frontend/src/components/conversation/`，状态、发送、恢复、语音及命令在 `frontend/src/lib/conversation/` |
| 前端传输、Cycle、媒体 | `frontend/src/lib/api.ts`、`frontend/src/lib/session-hub-client.ts`、`frontend/src/lib/use-conversation-cycle.ts`、`frontend/src/lib/vision-automation/` |
| Compact、Session Hub | `backend/api/compact.py`、`backend/compact/`、`backend/session_hub_runtime.py`；SSE fixture 核对实际 producer 的 `SessionProducerPublisher.accept/publish/finish` |
| 工具权限与 MCP | `backend/security/`、`backend/agent/tool_configuration.py`、`backend/agent/mcp_tools.py`、`backend/mcp/` |

### 2.3 Timeline 消息模型

- **Tier 1 · Raw Timeline** 保存原始事件，供回放、审计和流式展示。新 Agent 先接入统一 `timeline_event`，再由 `frontend/src/lib/timeline-projection.ts` 投影为聊天气泡、调度卡或步骤。不另建 SSE 协议。
- **Tier 2 · Behavior Records** 保存结构化路由与交接记录，例如 `route_receipt`、`handoff_ledger`。**Tier 3 · Context Pack** 当前只保留 `routing_receipt` 审计快照。
- LLM 输入使用会话固定前缀和 canonical 历史（§3.1）。前端投影、timeline 和审计快照留在各自层。新增历史压缩策略需先写 SPEC / RFC，主链路禁止逐轮 LLM 摘要。见[统一消息模型备忘录](docs/UNIFIED_MESSAGE_MODEL_MEMO.md)。

## 3. 推理历史与 Prefix Cache

### 3.1 请求形状

- Chat、Vision、Agent 工具循环、路由、Stop 后续轮和重试均用「会话固定的 system/runtime/tools 前缀 → Chat 历史或序列化 `memory.steps` → 追加本轮内容」。动态控制放在自包含的请求尾部；`coordinator_2` 的模型输出可按 `ActionStep.model_output` 追加。
- 同一逻辑请求跨 SGLang / vLLM 或重试时保持消息与工具 schema 等价，provider 适配限于传输及已记录的协议差异。允许变化的边界包括初始化、成功 compact、主动切换 profile 或工具 schema、必要的多模态表示转换、启用的 reliable fallback、不同 tokenizer / chat template 及 §3.3 的例外。之后恢复 append-only；其他无法避免的字节差异须向用户说明。
- 会话固定工具协议。`legacy_text` 保留 `user` 角色的历史 observation；`qwen35-native` 保留带 `name`、`tool_call_id` 的 `tool` 结果，由 Qwen 模板渲染为 `<tool_response>`。角色、顺序、结构化调用和匹配结果随历史保留（见 §6.1）；切换 profile、Stop、普通 compact 不迁移协议。Stop 若保留部分输出，在旧 worker 结束后追加 interrupted step。

### 3.2 Compact

- `cache_first_tail_with_fallback` 配合 `prompt_control_enabled: true`。有可用原始前缀即先尝试 cache-first；正常 prompt 保持原形，只在 compact 的最后一条 `user` 消息追加自包含的内部指令（含九段 `<summary>`、禁工具/路由及多次压缩的任务状态规则）。Agent 优先用最后一次成功的非 `coordinator_1` 普通推理快照，见 §6.2。
- `source_token_budget` 仅裁剪 `reliable_position1` 的输入，`reliable_fallback_enabled` 默认关闭。校验通过才发布摘要并替换上下文；usage 仅用于诊断。压缩关闭 thinking；提高 `performance_ratio`、`max_summary_tokens` 等延迟参数须经用户同意。
- 成功后清理 `last_compactable_llm_messages`，立即建立完整的新前缀；保留摘要 envelope 和 Agent `has_run=True`（见 §6.3）。测 SGLang 缓存时，核对 infer YAML 的 `schedule_policy: lpm` 和 `enable_cache_report: true` 已传给引擎。

### 3.3 三种历史省略边界

三种省略均先暂存投影、在各自的接受屏障后提交。原始 UI / journal 内容、历史角色与顺序、无关文本及媒体继续保留；失败、Stop 或 compact 不提交待处理投影。每次实际改写记录对应的 boundary reason。

| 机制 | 作用域与提交时机 | 实现入口 / boundary reason |
| --- | --- | --- |
| Vision Automation | 采样期间及 Abort 后一次成功清理发送。同页 generation、同 Chat/Agent 模式和同顶层 context；旧轮每个连续图片块替换为一个占位，保留本轮图。仅成功接纳并实际省略时消费清理资格 | `backend/vision/history_omission.py` / `vision_automation_historical_image_omission` |
| Computer Use | 仅顶层 Agent 的 `vision_desktop` ActionStep 图片，且 provenance 为 `computer_use_observation`。保留最新块；下一次同上下文的普通 Agent 推理越过传输接受屏障才提交旧块省略。空响应 fallback 不提交 | `backend/agent/computer_use_history.py` / `computer_use_historical_image_omission` |
| 历史工具文本 | `agent.tool_feedback_omission` 默认关闭。下一普通顶层 Agent 用户请求被接纳后，仅省略已完成且字符数严格超过 `threshold_chars` 的历史反馈及独立已完成的 child report 正文。legacy 按整个块，native 按 call；保留失败、控制回执（dispatch/send）及非 completed/非 result 的 Agent Mailbox 消息。同步 compact 来源并使旧快照失效 | `backend/agent/tool_feedback_omission.py` / `tool_feedback_historical_text_omission`，见[设计](docs/specs/tool-feedback-omission.md) |

## 4. 前端与会话生命周期

### 4.1 页面能力与传输

- `/` 和 `/vision` 共用 UI/controller，分别装配页面输入能力；Chat/Agent 独立选择 transport。Vision 媒体须经 `/config` 确认 `model_type: vision` 且 `vision.enabled: true`。实际媒体、acceptance、generation 和销毁由 Vision route 管理；保留 `disposeOnUnmount: false` 及路由延迟清理。
- Web 设置按键合并 `llm-chat-settings` 与服务器默认值，缓存中存在的 `false`、`0`、空串也优先。复用 `parseCachedChatSettings()` 与 `mergeServerDefaultsWithCache()`。发送时显式构建 wire 字段，例如 compact 由 `buildCompactMetadata()` 转换历史标记，`buildCompactRequestBody()` 按 `agentMode` 选模式。
- 无照片能力的 Cycle 在任何请求、媒体或计时副作用前校验整个程序，拒绝任意普通、嵌套或定时步骤里的非空 `photo`。`allowPhotos` 留在浏览器；Clear 只撤销未提交的 Cycle 启动，已接纳运行保留恢复与 Stop 入口。页面只接管归属明确的 Cycle。
- **Answer-now 冻结**。保留其 handlers、状态、API、测试与活跃的 Stop/渲染 helpers，具体范围见[前端统一 SPEC §2.1](docs/superpowers/specs/2026-10-20-unified-text-vision-frontend-spec.md)。后端 Agent 的 `final_answer` 照常处理。

### 4.2 接纳、恢复与停止

- Live/recovery 共用单一订阅所有者；请求待接纳或正在运行时暂停 Restore。丢弃过期回调，先完成失败、Retry 或 Dismiss 的结算再释放令牌。Session Hub 恢复 journal/projection 和订阅，detach 保留 bookmark 并释放恢复占用；后端 producer 独立继续。
- Hub heartbeat 只发 SSE comment，复用一个待处理的订阅读取；任意非空 chunk 刷新客户端 inactivity timer。业务事件才进入 payload handler、journal 和 sequence。当前 `request_accepted`／`done` 带 `request_id`，兼容旧领域事件缺 ID；拒绝明确的外来 ID，禁止补造 ID 或让旧终止事件关闭新请求。
- Stop 先捕获 run 和气泡跟踪 ID，再 detach。Chat 用 canonical `request_id`，Agent 用 session 和可用的 `expected_request_id`。vLLM 关闭登记的 upstream response，SGLang 另发 targeted `/abort_request`；保留 pending abort 和注册令牌，单次 Stop 禁止退回 abort-all。Worker 退出负责释放 run scope（见 §6.5）。
- Vision Automation 的浏览器 `sampling task` 从 Start 到 Abort，T=0 至发送为一次 `capture cycle`，`session` 指模型上下文。Hub 不持久化采集状态或清理令牌；React commit 后分配递增 `page_generation`，回调须匹配 generation、模式和顶层 context。语音恢复通过共享的响应式页面可见性重新评估，错误与 Retry 随所选 `inputMode` 展示。
- 改共享生命周期时用真实 route/client 与可控 I/O 验证 Text/Vision × Chat/Agent，覆盖 pending accept、replay、Retry、Stop、Clear 和销毁。入口为 `frontend/src/lib/conversation/conversation-routes.test.mts`，边界见[前端统一 SPEC](docs/superpowers/specs/2026-10-20-unified-text-vision-frontend-spec.md)和 [Session Hub 设计](docs/superpowers/specs/2026-08-25-unified-session-hub-chat-agent-lifecycle-design.md)。

## 5. Agent 与工具接入

### 5.1 Parser 与编排

Local LLM 能通过输出 工具 schema 来 call tools or hand-off agents ， 有时它会输出错误的格式，此时你不应该让后端无限制 为其错误兜底（不能过度引入智能解析），而应该 通过 AgentParsingError Observation 回灌准确错误位置，feedback 相对应的错误给 local LLM， 让 local LLM 下一轮自行纠正。

仅coordinator可调用switch_agent。

- `SmartToolCallingAgent` 把纯文本包装成 `final_answer`，兼容静默处理显式调用。隐藏工具时同时过滤系统提示与 API schema。
- 同一模型 turn 的 accepted calls 组成一个并行 stage。依赖前序结果或存在副作用冲突的调用等下一轮。`dispatching_parallel_agent` 每次只收 `child_id`、`task`，完整边界写入 `task`，权限仍由后端确定。重复 ID 在启动前拒绝，总活跃并发上限 `manager_agent_max_parallel_children` 跨步生效，非阻塞启动并在本步返回各自独立的 dispatch receipt 与决策时刻容量快照，超限调用各自返回 `skipped`。单个 dispatch 也走 preflight；测试从 canonical parser 走到 `process_tool_calls()`。
- Agent Mailbox 仅允许 manager 与直接 child 点对点通信（manager 仅暴露 `send_child_message`，直接 child 仅暴露 `send_manager_message`，子 Agent 间严格隔离）。`progress`/`question`/`instruction`/`reply` 与独立 child report 均按数据安全转义投递并保留失败状态；manager 须在活跃 child、未投递消息与后台工具全部清零后才可显式提交 `final_answer`，期间无工具输出时暂停等待而不空转推理。
- Child abort 只取消指定 child。由 settlement owner 按序 quiesce、写终态、重置模型上下文并归还名额（重置失败时 quarantine，后续重派返回 `child_busy`）；保留 child ID、Hub journal、映射及 replay 锚点。普通完成后复用 child context。

### 5.2 权限与副作用

- 准入时绑定不可变 `OperationCapability`，经现有 session-aware wrapper 注入。Child 只能继承或收窄。模型 schema、task、UI、Skill 均无权授予 capability。Agent session ID 用 canonical UUID；旧 `agent-<UUID>` 只严格迁移已有上下文。
- 文件经 `PathPolicy`。读、搜、写、图片各用自己的 roots；写入检查 containment、全路径 no-follow、普通文件、大小及覆盖权限。使用同一安全目录描述符下的临时文件、fsync、替换前复查与原子替换，保留原文件 mode；图片 IPC 及清理只使用验证后的 session ID。
- 命令经 `CommandPolicy`、`EnvironmentBuilder`、`ProcessSupervisor`，使用结构化 argv、最小环境及受控 cwd/预算。`restricted_shell` 拒绝嵌套 shell 和未授权语法；GUI 环境由 launcher 管理。超时、取消和关停清理整个被拥有的进程组。文件 roots 与命令 allowlist 提供应用层准入，需要 OS 级隔离时使用系统沙箱。
- MCP 服务器选择在 context 接纳时固定。按需经 `browse_tools`／`read_tool` 披露，`call_mcp_tool` 执行；同一 context 保留连接和状态。Stop 精确取消，连接丢失后报告 `mcp_state_lost`，禁止重放副作用。见 [MCP 配置与排障](docs/how-to-use-mcp.md)。
- 验收走真实 public wrapper，覆盖 capability 缺失/不匹配和权限拒绝。文件验证越界、链接、竞态与失败清理；命令验证 argv、环境、预算和子进程清理。按改动运行 `.sglang/bin/python -m pytest`、`py_compile` 或 `frontend/` 下的 `npm run type-check`。

## 6. 高风险踩坑记录

### 6.1 Agent 历史工具调用

`write_memory_to_messages()` 去重任务图片时须保留 `tool_calls`，否则多轮 Cycle 会留下孤立 observation，导致重复调用或跳过工具。详情请参考 `/docs/lesson-learnt/踩坑记录.md` 第 937 行。

### 6.2 Compact 缓存失配

Auto-compact 换回 `coordinator_1` 后重建 system 会丢失长前缀。用 `last_compactable_llm_messages`，并在尾部指令写全摘要格式。详情请参考 `/docs/lesson-learnt/踩坑记录4.md` 第 475 行。

### 6.3 Compact 后摘要消失

替换 Agent memory 后保留 `has_run=True`，否则下一轮 smolagents reset 会清空摘要。重路由应由 profile 状态控制。详情请参考 `/docs/lesson-learnt/踩坑记录3.md` 第 589 行。

### 6.4 手动 Compact 正常，自动 Compact 不触发

lifespan 中先创建 runner 再绑定 compact orchestrator。手动路径可独立成功，须用 lifespan 集成测试验证绑定。详情请参考 `/docs/lesson-learnt/踩坑记录3.md` 第 772 行。

### 6.5 Stop 后重跑崩溃

SSE 关闭时保留 run scope，等 worker 退出再释放。`search_and_fetch` 超时或取消后须等待已运行的 fetch workers，防止旧 libcurl 调用与新请求重叠。详情请参考 `/docs/lesson-learnt/踩坑记录4.md` 第 793 行。

### 6.6 第二次 Handoff 气泡错位

每次 `secondary_handoff` 由 dispatch step 新建 execution bubble；`agent_switched` 只确认，缺少前置事件时才兜底。详情请参考 `/docs/lesson-learnt/踩坑记录4.md` 第 703 行。

### 6.7 SSE 终端重复输出

后端 SSE 禁止创建 `rich.Live`，包括 `_step_stream` 的本地 fallback。CLI 刷新节流也不能影响 Web deltas。详情请参考 `/docs/lesson-learnt/踩坑记录4.md` 第 601 行。
