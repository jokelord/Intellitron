# MCP / REA 审计对照与修复计划

> 执行方式：复用实现 sub-agent，独立 auditor 负责只读复核。主 agent 负责对照、裁定和本文；不使用 Git，不修改依赖源码，不创建 worktree，不记录逐步骤总结。

**目标：**对照用户提供的外部报告与未参与实现的独立审计，修复有证据的 MCP 缺陷，保留 MVP 的服务器级选择、完整披露、上下文冻结和 fail-closed 行为。

**依据：**`docs/superpowers/specs/2026-11-01-generic-mcp-rea-mvp-design.md`、现行 AGENTS.md、当前代码与可重复探针。独立 auditor 在提交结论前未读取外部报告。未获授权使用 Git，因此不声称能够追溯全部历史失败的引入提交。

## 对照结论

| 议题 | 外部报告 | 独立审计 / 主 agent 复核 | 裁定 |
|---|---|---|---|
| 未启动连接无法 clean close | B1：确认缺陷 | 主 agent 探针确认 `MCPConnection.close()` 返回 False；slot 会被保留为清理失败 | 修复；没有启动资源时应可成功关闭，关闭后不得再启动 |
| 同 server 同轮多个调用中止 Agent | B2：确认缺陷，并推断孤立调用历史 | 独立审计确认 ValueError 穿出只处理 AgentError 的循环；具体历史损坏尚未证实 | 修复模型反馈；测试实际 Agent 循环、零副作用、下一轮纠正以及 native/legacy memory，而不把未证实的历史推断当成事实 |
| 取消与锁获取同时完成 | 未提及 | 独立探针确认返回 aborted 后锁仍被占用，后续调用超时 | 新增确定性竞态回归并修复锁所有权 |
| 已关闭 context 被强引用 | B3：确认缺陷 | 独立 weakref 探针确认；主 agent 在空 MCP 配置下也复现 Stop 后 context 不可回收 | 修复身份登记生命周期；保留迟到调用拒绝及清理失败的 owner |
| 目录变更通知被覆盖 | 未提及 | 独立探针确认 await tools/list 期间的新通知被布尔清除覆盖 | 用通知 generation 记录已验证范围；不能在已知目录未稳定时执行业务工具 |
| 根进程组 PID 复用 | B4：低概率风险 | 当前 MCP cleanup 会先 wait/reap，后按数值 PID 发 group 信号；后代 pidfd 验证不能证明根 group 的身份 | 补 MCP 根 owner 身份 / 不提前 reap 的保护与失配回归；不扩大成通用进程系统重构 |
| 跨服务器 alias 碰撞 | B5：极低概率、SPEC 字面缺口 | 当前只有单 server 的 alias 集合校验 | 在合并目录显式拒绝重复 alias，禁止后注册覆盖前者 |
| invoke 登记与 shutdown 调度竞态 | B5：只提示 Future.result 缺少外层超时 | 独立 auditor 追加确定性探针：登记后、提交 coroutine 前 shutdown 可先成功停止 loop；随后 invoke 永久等待，pending 残留 | 新增第六项确定缺陷；登记/提交与 seal 原子协调，停止 loop 前排空已登记工作；超时返回不能替代 owner 清理 |
| `/config.defaults` 兼容别名 | 建议未消费则删除 | 前端 parser 仍明确兼容该字段 | 保留；不是已证实缺陷，不为审计而删除兼容逻辑 |
| close_context 等待任务超时后的回执 | 未提及 | 独立复核注意到等待剩余任务的结果未直接进入回执，但尚未复现真实 transport 下错误返回 OK | 作为未确认边界记录；不冒称已经证实或修复，实际清理失败仍须保留 owner |
| 空配置“完全安全” | 总结使用绝对措辞 | 空配置不启动 MCP 线程/进程，但 context 强引用缺陷仍可发生 | 限定为没有外部 MCP 启动副作用，不能等同生命周期无缺陷 |

## 修复前基线与真实模型证据

- MCP 专项基线：66 passed；扩大后的同一组后端测试：621 passed / 26 failed / 4 skipped。已在修改前捕获失败 test ID 集合，用于本轮前后对比；这不证明这些失败在最初 MCP 实现之前就存在。
- 当前 SGLang 可达，实际加载模型的上下文上限为 262,144。真实 tokenizer + 仓库 Qwen 模板：相同简短消息不带工具 25 tokens，带完整 229 REA 工具 95,217 tokens，增量 **95,192 tokens**，约占整个窗口的 **36.3%**。该数字只说明本次模板/版本的实测开销。
- 隔离的真实 AgentRunner → LocalLLMModel → LLMService → REA 模型驱动实验已执行一项任务：模型先调用 JavaScript 分析，再用返回的 Evidence ID 查询 bundle；两次工具均 completed，记录 ID 匹配。未筛选 229 个工具、未修改活动 YAML、未启动新的推理服务。
- 实验总耗时约 124.4 秒；首个模型流首次正文约 46.7 秒，第一轮 usage 为 96,047 input / 58 output tokens；后续两轮 input 为 139,811 和 140,646。单任务工具选择命中不能解释成行业基准成功率。
- 最终模型答案把 fixture 中 `value + 7` 错述为 `value + "static"`。因此本次证据支持工具选择、真实执行与 Evidence 连续性，不支持“最终答案完全准确”。不通过后端改写模型答案或放宽 parser 来隐藏此结果。Ghidra/open_binary 原生 provider lane 仍未验证。

## Task 1：连接、取消和 context 生命周期

**Owner:** 同一个 remediation implementer。**Files:** `backend/mcp/{runtime,transport}.py`；对应 runtime/transport/integration tests，必要时沿精确 disposal 调用链接入。

- [ ] 先写失败测试：never-started close 与重复 close；abort/锁获取同一调度周期；abort 后删除无启动 slot 的 context；清理后对象可回收；旧 scope/旧 context 迟到调用不能重新获权；失败清理保留 owner。
- [ ] 最小修复：关闭未启动连接并 seal；获取锁的完成结果与取消分支一致释放；取消/关闭登记不永久强引用已退休 context，保留正确身份与迟到拒绝语义。
- [ ] 修复 invoke 登记与 shutdown seal/loop-stop 间已复现竞态，并让并发 shutdown 调用共用一次关闭流程；失败后保留可重试 owner。不能只给 `.result()` 添加任意超时。
- [ ] 运行实际 stdio runtime、transport、disposal/Stop 集成及空配置回归，确认健康连接复用和无自动重连规则仍成立。

## Task 2：模型纠正与目录保真

**Files:** `backend/agent/agent_runner.py` 的 MCP preflight；`backend/mcp/{runtime,transport,contracts}.py`；harness、Agent loop、catalog tests。

- [ ] 失败测试：同服务器两个 calls + 一个普通工具整批零副作用；真实 Agent loop 收到 AgentParsingError 后下一轮纠正成功；native/legacy 历史没有无匹配 observation 的已接受 calls；之前的历史保持不变。
- [ ] 用既有 AgentParsingError feedback 路径报告 server、限制及整批未执行的事实；不增加模型错误自动修复 parser。
- [ ] 失败测试：重验 tools/list 的 await 内再次发来 list_changed；下一次变更不得被当成已验证。用 monotonic generation 保留通知；在原 invocation deadline 内重验或明确失败。
- [ ] 在合并 MCPServerCatalog 时显式检查全局 alias 唯一性，添加强制碰撞回归；发现期将所有涉及碰撞的服务器整体标为 unavailable，保留其他服务器，避免在启动异常中遗留 runtime 线程。直接构造目录时仍 fail closed；排序、冻结 schema 与 catalog revision 保持确定性。

## Task 3：MCP 根进程所有权

**Files:** `backend/security/{process_supervisor,process_ownership}.py` 的 MCP stdio owner 路径；ownership/supervisor tests。

- [ ] 先复现已退出/已 reap 根 owner 的身份失配分支，验证不会向假定的无关新进程组发送信号。
- [ ] 实现可证明的根 owner 保护；优先保留尚未 reap 的根身份直到 group cleanup 完成，并对重复 close/失配 fail closed。仅“先 poll 再 killpg”仍有检查与使用竞态，不能当成完整修复。
- [ ] 验证原组的存活后代、继承 token 的 setsid 后代均退出，无关进程保留，清理失败可重试，已有命令 supervisor 回归不被破坏。

## Task 4：验证与交付

- [ ] 重新运行新增 RED→GREEN 回归、全部 MCP/ownership/supervisor/harness/CLI tests、native/legacy/prefix 与相关生命周期测试；复跑同一扩大后端集合并比较失败 ID。
- [ ] 用真实 REA runtime lane 复核目录、Evidence、隔离、Stop 和清理。真实模型实验已保留失败事实；有必要时只运行有明确目标的有界追加任务。
- [ ] 如果有前端生产变更才重跑对应前端测试；否则保留本轮独立 auditor 的前端 parser 验证，不无故重建全前端。
- [ ] 独立 auditor 复核最终修复及新回归，主 agent 更新本文中的裁定与实测结果。保留真实模型准确性、Ghidra 和未绿历史回归的边界。

## 状态

已完成两份报告对照、修复和独立复核。生产改动限定为 `backend/mcp/{runtime,transport,contracts}.py`、`backend/agent/agent_runner.py` 的 MCP preflight、`backend/security/process_supervisor.py` 的 MCP stdio owner 路径，另有对应回归测试。未修改活动 YAML、依赖源码或冻结的 Answer-now。

实际生命周期实现使用 context 自己持有的取消/关闭 tombstone：迟到调用仍被拒绝，而 runtime 不再全局强引用退休 context。调用登记与提交在 seal 保护下协调；shutdown 和 context close 的清理 owner 不依赖等待者存活，完成回调负责回执、跟踪退休及 loop 收尾。并发 shutdown 共用一个关闭流程，失败保留 owner 并允许重试。

MCP 根进程通过非 reaping 的 `waitid(WNOWAIT)` 保留组身份直到 group 信号和 token/pidfd 清理结束；官方 supervisor shutdown 也委托该 stdio owner。若根已被其他调用者 reap，拒绝数值 group 信号并报告清理不确定，保留 owner。普通命令策略和环境授权未放宽。

## 最终验证与证据边界

| 验证 | 结果 |
|---|---|
| 主 agent 最终 MCP/config/supervisor/harness/CLI 组合 | **162 passed**；一个上游 deprecation warning |
| 与修复前完全相同的扩大后端集合 | **640 passed / 26 failed / 4 skipped**；失败 ID 与修复前 26 个逐一相同，新增失败 0、消失失败 0 |
| 独立 auditor 的最终 runtime/transport/catalog 复核 | **39 passed**，覆盖 shutdown 并发、等待者取消、失败重试、迟到 close、目录 generation 等 |
| 独立 auditor 的最终 Agent/ownership/supervisor 复核 | **37 passed**；两种 dialect 自纠、整批零副作用、真实父组/setsid 后代清理、无关进程保留及重复 close 通过；审查范围内无剩余已确认缺陷 |
| 修复后真实 REA 6.8.0 / Node 24.22.1 runtime lane | **passed**；229 tools，Evidence、隔离、Stop 和全部 cleanup 回执成功，线程停止、记录的 leader pidfds 确认退出 |
| Python 语法编译 | 8 个相关 production 模块通过 |

扩大集合仍未全绿，不能据此宣称全仓库测试通过。本轮对照只能证明这次审计修复没有增加该集合的失败，不能追溯最初 MCP 实现之前的历史。另行扩大覆盖发现的三个 `test_agent_session_context.py` 失败（`test_real_agent_runner_lifecycle_early_close_waits_for_inner_worker_scope[asyncio]`、`test_run_sync_decodes_and_passes_images`、`test_pending_abort_marker_applies_to_new_session`）已用修复前 production 快照的非 Git 临时副本复现；没有覆盖或回退真实工作区文件。

独立 auditor 实际检查了 native/legacy 的不同 canonical 表示：只有纠正后接受的调用进入工具轨迹，native call ID 与 tool observation 匹配，legacy 维持既有文本调用和 observation。外部报告所述“必然留下孤立历史”未作为已证实事实采纳。`close_context` 等待任务预算耗尽后是否可能错误报告成功，仍是未复现的审计边界，未冒称已证实或已修复。

真实模型驱动实验和 tokenizer 测量见上文：工具选择与 Evidence 连续性成功，但最终答案出现源码语义错误；没有用后端修改答案掩盖。可选 Ghidra/open_binary 原生 provider 验收仍未完成。前端 production 本轮未修改；独立初始审计的 15 项工具配置 parser 测试通过。

运行证据保存在本次环境的 `/tmp/mcp-audit-final-focused.log`、`/tmp/mcp-audit-pre-fix-affected.log`、`/tmp/mcp-audit-post-fix-affected.log`、`/tmp/mcp-rea-post-remediation.json`、`/tmp/mcp-model-probe/report.json`、`/tmp/mcp-audit-shadow-baseline.log`。这些是临时验证文件，长期保留的裁定和实测摘要以本文为准。全程未执行 Git 命令、提交或创建 worktree。
