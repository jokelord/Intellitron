# Agent 异步信箱（Agent Mailbox）产品需求与技术设计

2026-12-13 · 评审稿（2026-12-18 按 `e3d2822` 复核修订）· 范围为 `manager_agent` 与其直属 `basic_agent`。本文定义目标行为，尚未实施。

## 1. 希望用户看到什么

主 Agent 派出 A、B 后就能继续分析和调用独立工具。A 先完成，主 Agent 立即有机会读到 A 的报告、调整 B 的任务或把空出的名额给 C。B 的耗时只影响依赖 B 的工作。主 Agent 没有独立工作时可以安静等待，收到消息后再推理。最终对用户的报告仍由主 Agent 综合后通过 `final_answer` 提交。

**首版通信范围已确认。** 首版支持主 Agent 在执行中补充指令或回答问题，子 Agent 主动汇报进度或提问，后端逐项投递终态。提问和进度都只发送消息，子 Agent 可以继续工作，也可以在答复到达前结束。提问不创建等待锁，不强制回答，不阻止子 Agent 提交报告。

建议将这套机制统一称为「Agent 异步信箱」（Agent Mailbox）。每个运行中的 Agent 有自己的收件队列，只有主 Agent 与其直接派出的子 Agent 可以互发。任务、进度、问题、答复与结果均点对点传送。A 看不到 B 的任务、对话、报告、剩余名额或主 Agent 与用户的历史。主 Agent 如需转达信息，必须主动选择内容和收件人。

首版不开放子 Agent 互发、广播、群聊、嵌套派发、跨会话投递、用户聊天入口、离线唤醒已结束的任务或进程重启后的任务续跑。以后可以扩展寻址和授权规则，本期接口不接受任意目标会话。保留普通 Chat、路由、顶层 `basic_agent` 和冻结的 Answer-now 行为。Cycle 中以 manager 身份运行的消息步骤与普通 Agent 入口适用同一信箱语义。

### 一个完整场景

假设并发上限为 3，下面的 A、B、C 是示意简称。时间顺序由实际事件决定。

| 时刻 | 主 Agent | 子 Agent 与信箱 | 占用 / 可再派 |
| --- | --- | --- | --- |
| 1 | 同一步派出 A 查接口、B 查测试，分别取得启动回执 | A、B 分别只收到自己的任务 | 2 / 1 |
| 2 | 主 Agent 自己查配置 | B 发来问题「是否含旧协议？」后继续查新协议，A 发来进度 | 2 / 1 |
| 3 | 查完配置，在下一次模型输入中按到达顺序读到两条独立消息，回复 B「也覆盖旧协议」 | B 当前推理不中断，下一步读取补充要求 | 2 / 1 |
| 4 | 没有独立工作，结束当前推理且不调用工具，后端挂起等待 | A 先完成，单独投递报告并唤醒主 Agent，B 仍在工作 | 1 / 2 |
| 5 | 根据 A 的结果派出 C 做交叉验证 | C 的任务由主 Agent 编写，A 的原文不会自动转发 | 2 / 1 |
| 6 | 依次收到 C、B 的报告，确认没有在途工作，再单独调用 `final_answer` | 三份报告各出现一次 | 0 / 3 |

若 B 在第 3 步前已结束，答复返回「该次任务已结束」。主 Agent 据已收到的报告决定是否用相同 `child_id` 追派。系统不会擅自重启 B 或把迟到的消息转给下一次 B。

## 2. 当前代码与需要改变的行为

依据 [配置入口](../../../config/config-overall.yaml)，仓库当前选择 [Qwen4 推理配置](../../../config/qwen4-radixArk-NVFP4-config-infer.yaml) 的 `qwen35-native` 协议。[Agent 配置](../../../config/config-agent-operation.yaml) 选择 `manager_agent`，并发上限为 3，单次子任务超时为 72000 秒。数值仅用于说明配置现状，运行时以加载的配置为准。下表核对于 `e3d2822`。

| 现有入口 | 已核实的行为 | 设计影响 |
| --- | --- | --- |
| [AgentRunner](../../../backend/agent/agent_runner.py) 的 `_build_dispatching_parallel_agent_tool`、`_dispatching_parallel_agent_for_session` 与 [PlanExecutor.execute](../../../backend/agent/orchestrator.py) | 工具通过 `_run_async_blocking` 等到子任务结束，编排器收齐同步结果才返回。子任务本身已可并行 | 分开接纳与执行。派发只等接纳，子任务执行移出同步等待集合 |
| `SmartToolCallingAgent.process_tool_calls` | 当前只按本次模型输出计数。旧格式化器合并全部报告，原生协议把正文集中在最后一个派发结果，其余结果引用它 | 跨步保留名额账目。每次派发独立回执，每次终态独立通知 |
| `_resolve_async_tool_timeout`、`_run_stream`、[AsyncToolManager](../../../backend/agent/async_tool_manager.py) | 长耗时工具已有启动回执、完成队列、无调用时等待以及提前结束拦截。派发被明确排除在超时判定外。Stop、Cycle 停止、销毁、Answer-now 与子任务取消只设置中止标记，等待靠 0.1 秒间隔复查才会退出 | 共用等待和结束判断，并保留有界复查。只删除排除项无法解决子会话生命周期和双向通信 |
| `_step_stream`、`_run_child_agent_to_final_report` | manager/basic 要求显式 `final_answer`。无工具的普通文本触发暂停标记，缺少最终报告的子任务按失败处理 | 保留显式提交，区分主动继续、等待、解析错误和真正结束。消息正文不能充当最终报告 |
| `ChildAgentRun`、`abort_child_agent_run` | 同名子 Agent 复用稳定的 `child_run_id` 与会话。取消可校验 `dispatch_id` 和 `call_id`。模型重置由 Abort 请求在终态后执行，请求中途结束只能靠再次 Abort 补做。接纳时子会话未结算、待重置或 producer 未释放会抛 `SessionBusyError`，编排器按普通失败返回并带出内部会话 ID | 稳定会话身份不能单独作为当次任务地址。重置改由任务结算方执行，接纳期忙碌返回 `child_busy` |
| [前端投影](../../../frontend/src/lib/timeline-projection.ts)、[消息模型](../../../frontend/src/lib/message-types.ts) | 已有逐个子任务的状态、详情链接和结果预览，主模型仍在等整组 | 保留卡片和回放链路。模型消费与页面订阅分离 |
| [AgentRunner](../../../backend/agent/agent_runner.py) 的 `_validate_configured_profile_prompts`、`initialize_system_prompt` | 启动时以 `StrictUndefined`、固定变量和业务工具桩渲染已启用的 manager/basic 模板，拒绝 native 模板中的 legacy 执行语法和未选业务工具名。会话创建与子上下文重置会再次渲染，失败即 `AgentToolConfigurationError` | 新提示词分支须在两处渲染中取得相同变量，启动校验覆盖主 Agent、直属子 Agent 与独立 basic |
| [compact 指令](../../../config/config-agent-prompts.yaml) 的 `compact_user_instruction`、`compact_control_user_instruction` | 只把 `<background_tool_result>` 通知排除在摘要的“All user messages”之外 | 信箱通知需固定封装并纳入同一排除规则 |
| [Cycle 执行器](../../../backend/cycle/executor.py) | 以 `run_stream` 驱动入口 Agent，停止时调用 `abort_session` 并等待运行 scope 退出 | Cycle 中的 manager 运行同样使用信箱，停止与清理须覆盖子任务结算 |

## 3. 架构选择

| 方案 | 优点 | 代价与取舍 |
| --- | --- | --- |
| 扩展长耗时工具管理器，把派发作为普通后台作业 | 可复用线程、回执和完成队列 | 现有作业以一次执行和一次字符串结果为中心。需同时承担子会话所有权、双向多条消息、独立取消与结构化终态，容易把工具超时策略带入派发 |
| **独立 Agent 信箱，共用运行循环的唤醒和结束判断（建议）** | 保留子会话和工具各自的执行语义，任一来源就绪即可唤醒。协议可独立扩展 | 需要统一接收方事件序号、并发预留、关闭和历史提交规则，重点测试竞态 |

在后端进程内，为一次主 Agent 运行创建通信域。由它保存派发记录、每个接收方的队列和唤醒条件。子执行仍由 AgentRunner 负责，后台工具仍由 AsyncToolManager 负责。两者向各自接收方的同一个等待机制发布就绪信号。Session Hub 负责界面事件和回放，浏览器是否连接不影响模型通信。无需外部消息服务。

异步派发作为 manager 的默认派发语义，沿用 `agent.manager_agent_max_parallel_children` 和 `agent.manager_agent_child_timeout_seconds`。不受 `agent.async_tool_execution.enabled` 和工具超时阈值控制。关闭长耗时工具功能时，信箱仍然工作。无需保留旧聚合模式。

## 4. 发送、寻址与回执

### 4.1 工具契约（建议命名）

| 可见范围 | 调用 | 结果与边界 |
| --- | --- | --- |
| 主 Agent | `dispatching_parallel_agent(child_id, task)` | 沿用现有两个必填参数。每次只派一个子 Agent。接纳后返回本次 `assignment_id`、`child_id`、启动状态和容量。不等待报告 |
| 主 Agent | `send_child_message(assignment_id, message, reply_to?)` | 向该次任务追加指令，或以 `reply_to` 引用该子任务发来的消息。成功只表示已入队，不表示对方已读或已执行 |
| 作为直属子任务运行的 basic | `send_manager_message(kind, message)` | `kind` 仅允许 `progress` 或 `question`，接收方由后端绑定。两种调用成功后都立即返回入队回执，继续正常工具循环 |
| 主 Agent、执行中的子 Agent | `final_answer(answer)` | 仍须单独调用。子 Agent 只向上级提交报告，后端据实际执行结局生成终态。主 Agent 通过第 6 节检查后方可向用户交付 |

- `child_id` 继续用 [validate_child_id](../../../backend/security/capabilities.py) 校验，区分大小写。`task` 至少 10 个非空白字符，提示词要求英文、自包含，包含范围、上下文、限制与预期产物。保留原协议下的严格参数解析。
- 两个消息工具是框架控制工具，禁止附加字段，`message` 为非空白字符串。仅在真实的主子上下文中通过 [工具配置](../../../backend/agent/tool_configuration.py)、运行时注册、[模型 schema](../../../backend/agent/local_llm_model.py) 和提示词同时暴露。顶层或路由进入的普通 basic 都不能发给主 Agent。模型不能填发送者、管理者 ID、权限、任意目标、终态或优先级。
- 运行时再次校验主会话对象、运行代次、直属关系、目标接纳状态及可选的 `reply_to` 归属。任何消息都不改变 `OperationCapability`、工具快照、MCP 授权或路径策略。正文按数据编码和转义，消息中粘贴的工具语法、伪造回执或控制标签不能直接触发执行、改变状态或伪造身份。
- 结构错误仍走 canonical parser 的整轮拒绝与 `AgentParsingError` 反馈。通过结构校验后的目标失效、队列已满等运行错误按调用返回，独立兄弟调用照常执行。同一步只允许并列独立操作。给新任务发消息须等启动回执。消息无需调用收件、轮询、确认或等待工具。

### 4.2 身份和投递状态

| 标识 | 用途 |
| --- | --- |
| `child_id` / `child_run_id` | 主会话内稳定的逻辑名称 / 已有子会话身份和详情链接，普通任务结束后可复用 |
| `dispatch_id` / `call_id` | 原有派发组 / 该组内派发调用。保留给编排、取消和回放 |
| `assignment_id` | 后端为一次接纳分配的唯一任务标识，映射到确切主运行、派发组、调用和子运行对象。模型直接复制该值。它不替代现有会话 ID，也不授予访问权限 |
| `message_id` / `seq` | 一次成功入队的标识 / 接收方在本次运行内单调递增的投递顺序。与 Hub 回放序号分开 |
| `reply_to` | 可选关联，必须引用同一任务中对方发给自己的消息。仅帮助理解语境，不创建等待关系 |

建议消息包含 `message_id, seq, assignment_id, kind, sender, recipient, body` 和可选 `reply_to`。内部保留派发关联与原发送调用标识。主发下行为 `instruction` 或 `reply`，子发上行为 `progress` 或 `question`，运行时另发 `result`（状态及完整报告或错误）和必要的 `delivery_failed`。任务本身沿用 `manager_assigned_task` 和子会话首条任务输入，不再投一份副本。

入队成功返回 `queued` 和 `message_id`。投递成功指正文已按序追加到接收方规范历史，不承诺模型理解或执行。未知或无权访问的地址统一返回 `invalid_target`，本次运行已结束的已知任务返回 `assignment_closed`，错误引用返回 `invalid_reply_to`。失败回执不入队。已排队却因子任务超时、失败或取消而无法提交的下行消息，向仍活跃的主 Agent 回报受影响的消息 ID 和原因，随后交付该任务终态。正常结束的竞态按第 6 节处理。

同一发送调用的内部重试复用原入队结果，按运行代次、步骤和发送调用去重。相同正文由两个不同调用发出是两条消息。重放 journal 不重新投递。消息只在所属运行存活期间排队，已写入历史的消息随正常上下文保留，旧队列永不迁移到新任务。

### 4.3 模型可见示例

以下为可读示例，省略部分内部标识。每段分别出现在对应时间点的历史尾部。首段是派发回执，其余是内部通知，统一使用固定系统前缀和 `<agent_mailbox_message>` 封装，以便 compact 像识别 `<background_tool_result>` 一样识别它们（见 8.1）。

```text
[Dispatch accepted] child=reader-b assignment=job-2 status=running
Agent capacity: active=2/3 available=1 completed=0 failed=0 timeout=0 aborted=0
Continue independent work or end this step without a tool call to wait.

[System Notification: Agent Mailbox delivery — not a new user request.]
<agent_mailbox_message id="m8" from="reader-b" assignment="job-2" kind="question">
Should I also verify legacy_text? I am continuing with native coverage.
</agent_mailbox_message>

[System Notification: Agent Mailbox delivery — not a new user request.]
<agent_mailbox_message from="reader-a" assignment="job-1" kind="result" status="completed">
Scope: Native dispatch protocol
Result: Verified one matching tool receipt per call.
</agent_mailbox_message>
Agent capacity: active=1/3 [reader-b:job-2] available=2 completed=1 failed=0 timeout=0 aborted=0
```

主 Agent 可调用 `send_child_message(assignment_id="job-2", reply_to="m8", message="Yes. Include legacy_text and report discrepancies.")`。若 B 已提交最终报告，主 Agent 收到 `assignment_closed`，B 的既有报告不变。

## 5. 派发接纳与主动状态提示

1. **预检**。所有派发，包括唯一一个调用，均在启动前检查完整模型输出、参数和同一步重复的 `child_id`。重复项全部失败，不占名额。已有活动任务的同名派发返回 `child_busy`，提示使用该任务地址补充指令。禁止替换正在运行或重置的子会话。接纳时若子会话仍在结算或重置、producer 尚未释放，或其上下文已隔离、身份暂不可用，同样返回 `child_busy` 并说明原因。不报普通失败，不暴露内部会话 ID，回滚预留且不计入终态。
2. **预留**。在同一主运行内，按模型调用顺序对本步合法候选一次性预留空位。超出本次可用数的调用各自返回 `skipped`、上限和可用数，不自动排队执行，不影响普通工具。排队对象是消息。即使前一项极快结束或启动失败，也不在本步重新挑选跳过项。
3. **接纳**。校验并绑定子会话、不可变快照与权限，认领 producer，记录任务锚点和 pending 更新，登记可取消的执行单元。能保证接收消息且后台执行已成功提交后才回成功回执。不得等首个 token 或最终报告。接纳前失败回滚映射、producer、预留和必要的可见锚点，返回一次失败回执。已接纳后失败则发一次独立终态。保留现有部分写入后重试与回滚保护。
4. **执行**。同一模型步骤仍是一个并行 stage。先启动已接纳的后台工作，普通同步工具可与其重叠。只有本步同步调用需要等结果。按模型调用顺序写入回执，极快完成的报告也必须排在对应回执之后。执行、等待清理和推理期间不得持有全局子会话锁。
5. **释放**。运行态依次经历预留、接纳、执行、结算、结束。结算包括子 worker 和 scope 退出、Hub 终态与 producer 释放、显式取消所需的模型重置，由该任务的结算方完成，不依赖发起 Abort 的请求存活。完成结算后，在同一受保护操作内登记唯一终态通知并归还名额。未读报告不占名额，但阻止主 Agent 提前提交。即便同名任务已复用，旧通知仍关联旧 `assignment_id`。

**名额和任务数分开统计。** `active` 包括预留、启动、执行和清理中的名额，提示中区分正在执行与正在清理。`available = limit − active`，始终满足 `0 ≤ active ≤ limit`。`completed / failed / timeout / aborted` 分别累计本次主运行已接纳任务的各类终态，按派发次数计数。不同任务复用同一名称也分别计数。未接纳的失败、超额跳过另列。普通后台工具不消耗子 Agent 名额。

**状态随事件主动更新。** 每次派发决策、收到子消息或结果、拦截提前提交时，随本次新反馈附上当时的状态快照，列出活跃子名称和任务地址、占用与可再派数、各终态计数。每份新报告独立说明谁完成了什么，成功交付完整 `final_report`，其他状态提供原因。多个事件同一边界就绪时可只在最后附一次最新计数，保留独立正文与标识。无需重复历史报告、额外摘要模型或定时注入状态。快照不预授名额，下一次预检以真实状态为准。

## 6. 何时收信、等待和结束

### 6.1 投递边界

接收方的运行线程是其模型历史的唯一写入者。发送方只负责校验、入队、通知。正在生成 token、解析工具或执行同步工具时到达的消息先留在队列中，不插入进行中的请求，不取消已开始的操作。补充指令最早影响下一次模型决策，需要立即停止时使用现有 Abort。

在当前 ActionStep 及全部对应回执提交后、构造下一次模型输入前，接收方取走截至此刻已就绪的消息。先提交到历史，再发界面事件。按同一接收方的入队序号逐条追加，进度、问题、答复、终态与后台工具完成均可唤醒。不同接收方之间无需全局排序。一次可取多条已经到达的消息，不等待迟到者，不合并报告，不为每条消息强制再做一次推理。记录只有在接收方历史提交成功后才可确认。取走但尚未成功提交的记录仍算待投递，异常重试按 ID 去重。

| 当前步骤结束时的情况 | 后端动作 |
| --- | --- |
| 已执行普通工具、派发或发信 | 提交本步回执及就绪消息，继续下一次推理。主 Agent 可边等待子任务边做独立工作 |
| 没有工具调用，已有新消息 | 交付消息并恢复推理。无需先睡眠或等待其余任务 |
| 主 Agent 没有工具调用，队列为空，仍有子任务或本地后台工具 | 挂起本次运行，任一来源就绪即唤醒。等待期间不发模型请求、不消耗新步骤、不需要显式 wait 工具 |
| 子 Agent 刚发进度或问题 | 发信本身是一次正常工具调用。继续推理，不登记待答复条件。若之后无调用且仅有自己的后台工具，沿用工具等待机制，主 Agent 来信也可唤醒 |
| 没有调用、没有来信、没有可等待工作 | 保留原显式提交模式的暂停退出，不把普通文本升级为答案，不无限空转。子 Agent 既无在途工作也无最终报告时，仍按缺报告失败。仅有一个已发问题不算在途工作 |
| 解析错误 | 保留精确错误反馈和现有重试预算，不当作主动等待 |
| Stop、超时、步骤耗尽或异常 | 进入第 7 节的清理路径，禁止因新消息重启推理 |

等待采用条件通知或等价机制。检查队列、在途工作、关闭状态与登记等待须防止漏唤醒。后台工具和信箱共用接收方的就绪通知，禁止先阻塞等待其中一种结束再检查另一种。允许虚假唤醒后重新检查条件，禁止让模型定时轮询。现有 Stop、Cycle 停止、会话销毁、进程关停、Answer-now 与子任务取消大多只设置中止标记、不通知等待者，因此等待须按有界间隔（沿用后台工具等待的现有间隔）复查中止状态，已知中止入口另行唤醒以缩短延迟。后端复查不产生模型请求。即使主 Agent 最后只剩一个子任务在运行，也必须保留其接收和取消能力。

**主 Agent 的提示词应说明如何选择下一步。** 收到启动回执后先判断有无独立工作。没有就结束本步且不调用工具。有就继续。不要猜测子任务结论，不重复派发同一工作，不靠反复调用 `final_answer` 探测状态。子 Agent 仅在有实质进展或确有疑问时发信。发问后按现有信息继续，缺必要信息时可用最终报告说明阻塞，不能假定对方一定答复。

### 6.2 最终报告与来信竞争

保留 `final_answer` 单独调用的整轮校验。通过校验后，执行前必须检查本次运行的状态。

- 主 Agent 仍有占用名额、正在结算的派发、未交付消息、正在执行或未交付的后台工具时，拦截提交。子 Agent 自己有未交付下行消息或本地后台工作时，同样拦截。已发出的进度或问题不锁住子 Agent。
- 拦截产生一条匹配本次调用的失败回执，说明原因、当前负载与下一步可选动作。保留错误历史，不执行最终提交，不向用户或上级发送候选答案。先送达待收消息，再由模型重新决定。不得缓存候选答案并在日后自动发送。
- 接收消息和接受最终报告必须有明确先后顺序。若补充指令先入队，子 Agent 不能绕过该指令结束，下一次输入必须包含它。若最终报告先获准提交，则原子关闭该次任务的收信入口，迟到发送立即失败。提交后执行异常按失败结算，不能滞留在关闭中。
- 上行消息在正常结束后仍要按序投递，例如先收到问题，再收到同一任务的终态。主 Agent 看到该任务已结束即可直接综合，无需补答。主 Agent 获准提交时也关闭本次运行的接纳入口。最终报告内容只能通过现有最终输出路径发布一次。

## 7. 运行生命周期与故障

| 场景 | 必须保持的语义 |
| --- | --- |
| 正常完成 | 子 Agent 的非空最终报告原样交付。保留原会话、已提交历史、工具快照和回放锚点。再次派发同名任务分配新任务地址 |
| 局部失败、无报告或超时 | 状态取自 `ManagerChildDispatchOutcome` 或同等结构化来源，保留 `completed / failed / timeout / aborted`。不解析报告文本猜状态。沿用单次子任务超时，收发消息不重置计时。兄弟任务和主 Agent 继续 |
| 单个子任务 Abort | 用原 `child_run_id` 加预期 `dispatch_id / call_id` 锁定对象。只取消目标请求、MCP 和后台工具。由任务结算方等待原 worker、scope 与终态结算，再按现有规则重置该子模型上下文，保留会话 ID、映射和 journal。Abort 请求只发起取消并等待结算结果，请求被取消或断开不影响重置与名额释放。重置失败时隔离该上下文，照常交付终态并释放名额，同名派发返回 `child_busy`，直至再次 Abort 重置成功。通知主 Agent 被取消的任务与原因 |
| 主 Agent Stop、Cycle 停止、Answer-now 中断、销毁或异常退出 | 先关闭新接纳并唤醒所有等待者，覆盖预留、已建映射尚未发布运行对象等窗口。精确取消本次拥有的请求和后台工作。等待子任务与工具退出，完成历史结算后才释放主 scope，因此 Cycle 的运行 scope 清理等待与销毁屏障也覆盖子任务。禁止退回全局取消 |
| 步数耗尽 | 保持 `max_steps`，已有调用计入预算，等待本身不计步。清理剩余工作，保留已提交的报告和明确终态，不再发起推理或伪造成功报告 |
| 浏览器 detach、重连、回放 | 后端 producer 继续。重放只重建 UI，不新增收信、派发、工具副作用或模型推理。过期回调不能关闭新运行 |

Stop 与正常完成相遇时，已确定的真实结果不改写成取消。保留已提交的回执与消息，已接纳工作在清理时记录真实结局，取消期间不再唤醒模型。未提交的消息不能流入下一次运行。先处理规范历史，再执行现有 Stop 回滚与 interrupted step 逻辑。子运行先设置现有终态事件，再由任务结算方完成显式 Abort 所需的模型重置，最后由信箱确认可复用。禁止等待自身线程、持锁等待 worker 或让显式 Abort 的重置与派发线程互等。清理超时沿用既有销毁失败处理，未退出的资源不能提前复用。

**建议限制普通消息容量。** 在 [Agent YAML](../../../config/config-agent-operation.yaml) 的 `agent.mailbox` 下配置 `max_pending_messages_per_recipient` 和 `max_message_chars`，建议初值为 64 条和 4096 个 Unicode 字符，配置加载时验证正整数。仅限制模型主动发送的普通消息，按接收方累计未提交数量。超过限制立即返回 `mailbox_full` 或 `message_too_long`，不静默丢弃、不阻塞发送者。启动回执、终态、投递失败与取消走保留通道，仍遵守因果顺序。报告不受短消息上限截断，沿用既有模型上下文与 compact 机制。

## 8. 模型历史、时间线和命名迁移

### 8.1 规范历史

- 在 `qwen35-native` 中，每次派发和发信均按原调用顺序写入唯一的 `role=tool` 回执，带原 `name` 与 `tool_call_id`。派发已启动的状态是 `running`，发信工具成功只确认入队。每条异步来信单独追加内部通知，沿用后台工具的 `role=user` 表达，以固定系统前缀和 `<agent_mailbox_message ...>` 封装标明来源和内部性质。不能为同一调用追加第二条工具结果。
- 在 `legacy_text` 中保留既有 observation 编码和同一步的调用顺序，每个调用独立说明回执。延迟消息遵循现有后台工具 observation 到 `user` 的映射。两种协议的报告均与启动回执分开。内部消息不创建新用户轮次、时间戳提醒、记忆检索、路由或权限变更。
- 手动与自动 compact 的两份压缩指令（`compact_user_instruction`、`compact_control_user_instruction`）须像对待 `<background_tool_result>` 一样，禁止把信箱通知列入“All user messages”，并把其中的报告、问题、进度、指令与投递失败作为事实保留在技术、问题处理或待办等节。
- 建议引入 `AgentMessageStep`，仅保存可重放的消息快照，不持有实时队列。与 `AsyncToolResultStep` 一样覆盖 `write_memory_to_messages`、流式展示、同步步骤提取、Stop 回滚、手动/自动 compact 与长度估算。验证原生 `_append_native_compact_committed_tail` 的配对和 legacy 快照尾部完整性。快照缺已提交消息时按规范历史补全或失效重建，禁止丢失或重复报告。
- 固定 system 与工具 schema 前缀，动态状态仅随新消息追加，不重写旧回执。SGLang、vLLM 与重试保持等价输入。旧历史按原样读取，不重排或改写。升级后的工具及提示词绑定于新上下文。
- [历史工具反馈省略](../../../backend/agent/tool_feedback_omission.py) 默认关闭。开启时仅允许在下一次普通顶层用户请求被接纳后，按现有严格大于阈值规则独立省略超长成功终态正文，保留消息身份和状态。失败、取消、超时、问题、进度、指令和回执受保护，legacy 混合块含受保护内容则整体保留。沿用快照失效和边界记录，UI 与 journal 原文保留。无需为新消息维护跨兄弟任务的失败标记。

### 8.2 界面与事件

- 保留 `manager_dispatch_started` 和每个 `manager_child_agent_update`。`manager_dispatch_completed` 在该组所有派发调用真正结算后仅发布一次，含各状态计数，全拒绝时立即结算。它只做统计，不控制模型收信。原 `orchestration_id` 下的 `orchestration_update` 逐项更新，所有调用（含普通后台工具）终态后仅发一次 `orchestration_done`。
- 在现有 `timeline_event` 下增加 `agent_message` 投影，把方向、消息 ID、任务地址、派发关联、类型、投递状态及正文映射至主会话对应子卡和该子会话详情。每个会话只投影与自己相关的消息：发送方入队成功后在自己的记录中写一条 `queued`（显示为“已发送”），接收方只在消息提交到自身规范历史后写一条 `delivered`。主会话子卡还把自己发出的下行消息更新为 `delivered` 或 `delivery_failed`。子会话终态后不再追加记录，因此子详情只显示它发出的消息和确实进入其历史的消息。投递状态只前进不回退，与事件到达顺序无关。普通收发可折叠展示，区分进度、问题、补充指令与答复。终态沿用子卡现有结果预览与详情，不重复渲染同一报告。状态提示可在原派发区域展示，不新建对话气泡或用户输入框。
- 关联更新时使用 `dispatch_id + call_id` 及确切任务身份，跨步骤编排沿用 [orchestration_id](../../../frontend/src/lib/orchestration-progress.ts)。避免同名重派或重复调用 ID 导致旧事件覆盖新卡。兼容无新字段的旧 journal。主界面和 [子会话回放](../../../frontend/src/lib/child-agent-transcript.ts) 都按消息 ID 去重，保持 live 与 replay 一致。无须新增 SSE 协议。
- Hub 终态、模型交付和 UI 展示分开处理。界面投影失败不能撤销已发生的工作、重跑子任务或重复交付报告。同步 API 必须能走完同一收发闭环，不依赖 SSE 订阅。

### 8.3 去除误导性名称

迁移时检索旧称「共享黑板」、`blackboard`、`Shared results: see tool response` 与只在末条派发回执中承载整组报告的同义说明。统一使用「Agent 异步信箱 / Agent Mailbox」「派发回执」「子任务报告」「消息」。保留语义仍准确的 `dispatching_parallel_agent`、稳定身份和现有事件名。

| 范围 | 验收要求 |
| --- | --- |
| 后端与配置 | 移除 `_format_manager_turn_blackboard`、`last_dispatch_id` 聚合分支、跨结果引用及专用省略逻辑。清查符号、字段、注释、错误文案、日志和配置注释。无旧命名兼容别名 |
| 提示词 | 同步修改 [主模板](../../../config/config-agent-prompts.yaml) 和 [legacy 兼容模板](../../../config/compatibility/legacy-agent-prompts.json)。删除整组等待、末条回执和按单步计算上限的规则。明确收件范围、非阻塞提问、无调用等待、任务结束与迟到行为。保持模板与模型实际工具列表一致。新分支须通过启动期渲染校验，覆盖主 Agent、直属子 Agent 与独立 basic 三种上下文。信箱说明不点名业务工具，保留现有网页检索委派规则及其测试 |
| 测试与当前说明 | 更新测试名、变量、断言、fixture、前端文案、中英文 README、AGENTS.md 相关段落及 [反馈省略规范](../../specs/tool-feedback-omission.md)。历史设计、旧计划与既有会话记录保留原貌，本规范取代旧设计中冲突的派发行为 |

## 9. 验收标准

使用可控模型响应、执行门闩和真实 parser → `process_tool_calls` → 运行循环验证先后关系。关键断言检查实际发给模型的下一次请求、原始事件和回放结果，不靠固定延时推断并发。

| 编号 | 测试场景 | 必须观察到 |
| --- | --- | --- |
| A1 | A、B 同一步派出，阻塞 B，只放行 A | 主 Agent 在 B 结束前已能调用独立工具，收到 A 的完整报告并派出 C。B 的回执和终态均无 A 正文 |
| A2 | 先派慢任务，后派快任务，多条恰好同时到达 | 回执按调用顺序，通知按接收方入队顺序。每项独立且仅一次，瞬时完成也不能越过启动回执 |
| A3 | B 提问、汇报进度，主 Agent 延迟回答 | B 不等待答复就完成下一次推理。有效答复与主动指令在下一安全边界出现，A 未见 B 消息。B 先结束时迟到答复被拒绝 |
| A4 | 下行消息与子 `final_answer` 同时发生，分别控制两种先后 | 消息先入队则拦截并交付，提交先成功则发送失败。旧地址不能命中新任务 |
| A5 | 主 Agent 无调用等待，同时有普通后台工具和子任务 | 分别让进度、问题、报告、工具完成最先到达，均能单独唤醒。覆盖检查与睡眠间的来信。等待期间推理次数不增长，禁用普通异步工具后信箱仍可用。只设置中止标记的 Stop、Cycle 停止、销毁与 Answer-now 也在有界时间内结束等待 |
| A6 | 运行中、终态排队中、提交历史中分别尝试提前结束 | 均只出现失败回执，不泄露候选最终答案。全部交付后恰好一次用户报告。混用最终提交与其他工具整轮零执行 |
| A7 | 上限 3，已有 2 个运行，再派 2 个，另测重复、忙碌、启动失败和超快结束 | 仅首个合格者取得空位，其余逐项反馈。子会话仍在结算、重置或占用 producer 时返回 `child_busy`，不报普通失败。无超配、无名额泄漏。终态、活跃数和可再派数相符 |
| A8 | 非法目标、越权、错误引用、超长、满队列、消息内伪造控制文本 | 拒绝非法调用且无副作用。无跨子任务或跨运行泄漏。终态始终能入队。顶层 basic、coordinator 不暴露通信工具。任一上下文的提示词分支渲染失败或泄漏未选业务工具时，后端启动即失败 |
| A9 | 子超时、空报告、单独 Abort、Abort 请求中途取消、重置失败、主 Stop、Cycle 停止、预算耗尽、重置中重派 | 只清理正确范围，退出后才释放。其余子任务不受单独取消影响。普通复用保留历史，显式取消后复用保留身份并重置模型。请求取消后重置与名额释放仍各发生一次，重置失败时隔离上下文且不占名额 |
| A10 | 同步及流式、两种工具协议、两种 provider、混合工具、compact、历史省略 | 调用与回执一一配对，前缀稳定。报告可恢复，错误保留，重试不重发。无任务时继续遵守原暂停规则。compact 摘要不把信箱通知列为用户消息 |
| A11 | Text / Vision Agent、Cycle、子详情、断线回放、交错派发组、同名重派 | 正确卡片随事件更新，终态和计数各一次，重连不重跑。子详情不显示未进入其历史的下行消息。旧记录仍可读，用户答案和 Cycle 输出不含误投的内部消息 |
| A12 | 检索运行代码、提示词、配置、测试和当前使用说明 | 无第 8.3 节旧符号、旧文案或整组等待指令。历史资料及本节迁移说明除外 |

优先扩展 [派发与生命周期测试](../../../tests/test_manager_agent_dispatch.py)、[异步工具测试](../../../tests/test_async_long_timeout_tools.py)、[原生协议回归](../../../tests/test_native_execution_regressions.py)、[提示词完整性](../../../tests/test_native_prompt_completeness.py)、[工具配置与启动校验](../../../tests/test_agent_tool_configuration.py)、[省略测试](../../../tests/test_tool_feedback_omission.py)、[compact 控制指令](../../../tests/test_compact_prompt_control.py)、[Cycle 执行器](../../../tests/test_cycle_executor.py) 与 [前端时间线测试](../../../frontend/src/lib/timeline-projection.test.mts)。补充独立的队列竞态测试及真实主子运行闭环。上述为实施后的验收条件。

## 10. 评审边界

本期确认的产品行为见第 1 节。独立信箱、工具和字段命名、容量初值、拒绝超额派发、终态提交保护与界面呈现是本稿建议。具体类拆分、线程或协程调度、条件通知实现及组件布局留给实施设计，必须满足第 9 节可观察的行为。配套[实施计划](../plans/2026-12-13-async-agent-mailbox.md)将建议细化为可验证的任务。本文和计划均不代表功能已实施。
