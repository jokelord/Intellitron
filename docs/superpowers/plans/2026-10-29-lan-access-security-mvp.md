# LAN Access Security MVP Implementation Plan

> 当前工作已转入 [2026-10-30 易用性重设计与缺陷修复计划](2026-10-30-lan-access-simplification.md)。下文保留旧实施历史；其中手工导入流程已被替代，独立审计已执行。

> **For agentic workers:** REQUIRED SUB-SKILL: 使用 `superpowers:subagent-driven-development`，按任务测试、实施和审阅。步骤用 checkbox 跟踪；主 agent 统筹，复用三个实施 worker。

**Goal:** 落实已批准的局域网访问门禁，使精确 IP 白名单及按 IP token 登录者通过单一 HTTPS 入口使用现有共享能力。

**Architecture:** Nginx 提供唯一 LAN HTTPS / WSS 入口；Next、FastAPI 与推理依赖回环绑定。FastAPI 的全局 ASGI 门禁统一覆盖 HTTP / SSE / WS，使用固定安全策略快照、精确 IP 白名单及有界 Cookie 会话。TLS、部署校验与脚本共享 typed 配置，不创建认证微服务。

**Tech Stack:** 现有 Python / FastAPI / Pydantic、Next.js 14 / React / TypeScript、Nginx、OpenSSL；不改依赖源码，不引入 Redis / 数据库 / IdP。

**Spec:** `docs/superpowers/specs/2026-10-29-lan-access-security-mvp-design.md`。

## Global Constraints

执行状态：初版 A / B / C 实现及合并验证完成；2026-10-30 用户授权的 N1–N5 与密码簿修订已写入 SPEC，下方修订计划待执行。用户要求暂缓独立审核，未派出 reviewer。

- 用户已授权写完计划立即实施，无第二次计划批准门槛；在当前目录实施，不运行 git、不建 worktree / branch、不提交。
- 不改变已有用户工作；需要保存修改前证据时只向 `/tmp` 复制负责文件。不同 worker 不交叉写入同一所有权文件。
- 所有准入者可信，共享现有完整 Agent / 文件 / 命令 / 桌面能力；不增加角色、人员隔离或沙箱。
- 只绑定明确的私有 IPv4 网关；应用 / 推理依赖回环；IPv6 LAN 入口拒绝；不自动修改真实防火墙、路由器、系统服务或生成真实运维凭据。
- 白名单是精确 IP，批准 LAN CIDR 不是免登录范围；sample 白名单为空，不猜测授权用户。
- SAN 是服务器身份，登录和白名单变化不能更新证书；CA 初始化、叶证书签发 / 续签、CA 轮换分开。
- HTTP401 为 `{error:'authentication_required'}`；无效网关 / Origin 为 403；限流 429；容量满 503；WS accept 前拒绝、已建立撤销用 1008。
- Token Cookie 为 `__Host-llm_access`，Secure / HttpOnly / SameSite=Strict / Path=/ / 无 Domain；默认 12 小时、512 总会话、8/IP、15 秒连接复核。
- 认证断开仅 detach 订阅；不得 Stop / delete producer、abort-all、清 bookmark、自动重发变更请求或改写 canonical history。
- 不改冻结的 answer-now；只让其既有 HTTP 传输经过统一门禁。不改模型参数、缓存契约或工具 schema。
- 不在 `.superpowers` 写逐步小结；本计划 checkbox 即进度记录。实际证书信任、LAN / WAN 验证属于后续运维部署，不能用静态测试冒充。

## Review Focus

1. 同源反向代理仍可能携带伪造多值身份头：任务 1 / 2 必须证明规范化和真实 peer / gate key 校验先于业务处理。
2. 模块导入与纯配置测试处于未发证机器：任务 1 / 3 区分 metadata 读取和实际 startup fail-closed，不能以测试绕过开关掩盖。
3. 退出时后台长任务仍在执行：任务 2 / 5 证明 SSE detach 后 producer 可恢复，且变更操作不自动重放。
4. 现有启动环境变量可覆盖安全 YAML：任务 4 验证实际生效 override，而非只验证示例配置。
5. 代理绕开 Next 后，大图片与 ASR 长连接行为可能变化：任务 4 / 6 覆盖实际体积预算、WS Upgrade、SSE buffering / heartbeat。

## 文件与执行所有权

| Worker | 所有权 | 输出与依赖 |
| --- | --- | --- |
| A：后端准入 | 新 `backend/security/{__init__,config,policy,sessions,middleware}.py`、`backend/api/auth.py`；修改 `backend/{config,main}.py`；`tests/test_access_security*.py` 与确需迁移的后端客户端 fixture | 先锁 typed config / API，再交 B / C；负责业务前统一门禁 |
| B：部署 / TLS / ASR | 新 `backend/security/{deployment,tls}.py`、`scripts/security_admin.py`、`deploy/nginx/` 模板、`scripts/6_start_gateway.sh`；修改现有 launcher、`backend/asr/config.py`、四份 config、`.gitignore` 与运维文档；相关测试 | 消费 A loader，不编辑 A 所有权文件；ASR TLS 所有权整体迁移 |
| C：前端 | 新共享 auth 状态 / fetch / AccessGate / 测试；修改 root layout、`api.ts`、`compact-client.ts`、`voice-input.ts` 与最小相关测试 | 消费锁定 JSON 协议；前端先 gate 后首次挂载，认证丢失后保留已挂载页面 |
| 独立审阅（暂缓） | 用户要求本轮暂不派出 | 不运行独立任务审阅或最终 reviewer |
| 主 agent | 需求、接口协调、验证整合与最终报告 | 独立审核按用户要求暂缓；整个生命周期最多 6 名 subagents |

若需修改对方所有权文件，先发消息让原 owner 处理。相关任务串行复用相同 worker；不按每个小文件另开 agent。

## 任务 1：typed 配置、来源策略与稳定接口（A）

**Files:** 新建 `backend/security/config.py`、`policy.py`、`__init__.py`；修改 `backend/config.py`；测试 `tests/test_access_security_config.py`、`test_access_security_policy.py`。

**Interfaces:**

- `load_security_config(overall_path: Path, project_root: Path, *, validate_runtime_files: bool = False) -> SecurityConfig`。
- `SecurityConfig` 是 Pydantic 模型；字段 `.network/.access/.gateway/.sessions/.login/.tls` 与 SPEC 示例一致；文件路径以 project root 解析并规范化。
- metadata 模式校验结构 / 数值 / 地址 / 跨字段关系，不要求真实 credential、secret 或证书存在；runtime 模式严格检查私有文件、有效证书与入口匹配。
- `AppConfig.security: SecurityConfig | None` 允许旧纯配置 fixture 缺少 security，但实际 app lifespan 不允许缺失。
- `policy.py` 提供唯一规范化与判断入口，建议 `canonical_client_ipv4(value: str) -> str`、`is_allowed_lan(config: SecurityConfig, ip: str) -> bool`、`is_bypass_ip(config: SecurityConfig, ip: str) -> bool`；内部组织可由 A 调整。
- 身份头锁定为 `X-LLM-Client-IP` 与 `X-LLM-Gateway-Key`；公共 authority / Origin 从 config 校验，不能从回环 request URL 推导。

- [x] **写失败测试：配置。** `test_metadata_load_does_not_require_runtime_files` 成功读取未发证示例；`test_runtime_validation_requires_private_files` 拒绝；缺 policy、全网 CIDR、非私有入口、非回环 trusted peer、非法数值、越界 bypass、重复 IP / Origin 组合均明确失败。
- [x] **写失败测试：来源。** 精确 `.20` 免登录而同网段 `.21` 不免；IPv4-mapped 地址按约定规范化；多值、端口、畸形及非映射 IPv6 拒绝；Host 端口及 Origin 精确匹配。
- [x] **运行红灯。** `.sglang/bin/python -m pytest tests/test_access_security_config.py tests/test_access_security_policy.py -q`；确认因缺实现失败，而非导入环境错误。
- [x] **实现最小配置 / 策略。** 无请求热加载；配置 logger 不输出 secret 或完整 credential；弃用 `server.api_key` 非空时明确失败并提示迁移。
- [x] **运行同组绿灯并交接口。** A 向 B / C 发实际函数与字段摘要；若变更建议签名，在消费者开始前统一。
- [ ] **独立审阅。** 重点查 metadata / startup 分离、单一事实来源、地址归一化及非空旧 key。

## 任务 2：有界会话、ASGI 门禁与认证 API（A）

**Files:** 新 `backend/security/sessions.py`、`middleware.py`、`backend/api/auth.py`；测试 `tests/test_access_security_sessions.py`、`test_access_security_http.py`、`test_access_security_websocket.py`。

**Interfaces:**

- 生命周期唯一 runtime 放在 `app.state.access_security_runtime`；由 config 快照构造；测试可显式注入真实 runtime，不加生产 bypass flag。
- `/auth/status` GET 返回 `{authenticated:boolean, client_ip:string, method:'allowlist'|'token'|null, expires_at:number|null}`；时间为 UNIX seconds。
- `/auth/login` POST body `{id:string,token:string}`；ID 必须匹配观察 IP，成功返回同 status 并 Set-Cookie。
- `/auth/logout` POST 撤销当前会话、清 Cookie、返回同结构；白名单仍呈 authenticated / allowlist。
- credential 本地 YAML 由 B CLI 写入；锁定为 `credentials: [{ip: <canonical IPv4>, token_sha256: <hex digest>}]`，A / B 消费相同 schema，不从 URL / argv 接受 token 明文。
- 会话记录使用随机 opaque ID、来源 IP、到期时间；验证常量时间 digest；失败 map 与 session store 有界，先清理过期记录，满时 503。
- 全局 ASGI gate 同时包装 HTTP / WS；通过真实回环 peer + 正确 gate key 获取客户端 IP；拒绝重复专用头 / foreign forwarded 身份；无 loopback 用户豁免。

- [x] **写失败测试：登录。** `test_login_requires_registered_observed_ip`、`test_cookie_flags_and_ip_binding`、`test_absolute_expiry`、`test_logout_revokes_cookie_but_not_allowlist`；错 ID / 未登记 / 错 token 无可枚举差异。
- [x] **写失败测试：预算。** 第 6 次失败受冷却；60 秒窗口、300 秒冷却、4 KiB body 上限、512 总 / 8/IP 默认值及 attempt map 上限；满时不踢有效会话；恶意大 body 在解析前失败。
- [x] **写失败测试：门禁。** fake side-effect counter 在匿名请求为 0；假 forwarded / 多值专用头 / 假 gate key / 非回环 peer 为 403；正确网关的匿名业务为 401；白名单与有效 cookie 放行。
- [x] **写失败测试：Origin。** 白名单和 token 用户的所有变更请求、login / logout、WS 的 missing / null / cross Origin 均拒绝；合法同源通过；普通读操作不修改状态。
- [x] **写失败测试：连接。** WS accept 前拒绝，已 accept 撤销后 1008；SSE 登出 / 到期在复核间隔内 detach，producer 哨兵仍在且可重订阅；ASR 清理只限自身 socket。
- [x] **运行红灯。** `.sglang/bin/python -m pytest tests/test_access_security_sessions.py tests/test_access_security_http.py tests/test_access_security_websocket.py -q`。
- [x] **实现最小有界 store / gate / router。** 默认 fail-closed、三小入口精确豁免；不引入一般 Bearer 或 machine key 通道；已 admission 的变更按 snapshot 完成。
- [x] **运行绿灯。** 测试真实 ASGI messages / streaming cancellation，不用 regex 或只 mock session private method 证明覆盖。
- [ ] **独立审阅。** 按用户要求延期，未派 reviewer。

## 任务 3：FastAPI 生命周期、全路由覆盖与恢复兼容（A）

**Files:** 修改 `backend/main.py`、`backend/config.py`；测试 `tests/test_access_security_integration.py`；仅迁移确受全局 gate 影响的既有 client fixture。

**Interfaces:** 消费任务 1 loader、任务 2 runtime / middleware / auth router；安全快照初始化发生在对外就绪之前。`/config` 可刷新普通配置但不能变更 runtime policy。

- [x] **写失败测试：真实 app。** 缺少 security 或 runtime 文件则 lifespan 失败；模块 import 与旧纯 config fixture 不因机器尚未发证而失败；注入真实测试 snapshot 后可启动。
- [x] **写失败测试：全覆盖。** 匿名调用 `/config`、`/health`、docs/schema、资源、Chat、Agent、Hub replay / status / delete、Stop、compact、Cycle 均拒绝；存在的每条 HTTP / WS 路由默认受 gate 保护。
- [x] **写失败测试：无副作用。** pending acceptance 前拒绝不创建 producer / timer / ASR；退出仅断 subscriber；Stop 精确 request ID、恢复 bookmark、前缀 messages 保持原行为。
- [x] **运行红灯。** `.sglang/bin/python -m pytest tests/test_access_security_integration.py -q`。
- [x] **接入生命周期与健康。** 普通 `/health` 受保护；`/internal/healthz` 是网关不代理的最小本机探针，不泄露诊断；移除通配 CORS，无秘密或用户列表进入 `/config`。
- [x] **迁移直接 ASGI 测试。** 真实构建临时 security / credential / secret fixture 并注入 runtime；不把所有请求标成 allowlist 以掩盖认证测试。
- [x] **绿灯。** targeted 通过后复跑实际触及的 Chat / Agent / Hub / Cycle / ASR suites；不要无边界修改无关 fixture。
- [ ] **独立审阅。** 按用户要求延期，未派 reviewer。

## 任务 4：共享部署校验、TLS / ASR 所有权与启动链（B）

**Files:** 新 `backend/security/deployment.py`、`tls.py`、`scripts/security_admin.py`、`deploy/nginx/llm-access.conf.template`、`scripts/6_start_gateway.sh`、`tests/test_access_security_deployment.py`、`test_access_security_tls.py`、`test_access_security_admin.py`；修改 `backend/asr/config.py`、`config/config-{overall,security,server,asr}.yaml`、`.gitignore`、`scripts/generate_asr_tls_cert.sh` 与真实启动脚本；迁移 `tests/test_asr_config.py`、`test_asr_launcher.py` 等相关 fixture；新增运维文档。

**Interfaces:**

- 消费任务 1 的唯一 loader；`validate_effective_deployment(config: SecurityConfig, *, overall_path: Path, project_root: Path, environ: Mapping[str,str], argv: Sequence[str] | None = None) -> None` 检查实际 config / env / CLI 后的值，拒绝 unsafe override。
- `render_nginx_config(config: SecurityConfig, *, gateway_key: str, backend_port: int, frontend_port: int, runtime_directory: Path | None = None) -> str` 仅返回私有运行配置；CLI 不把 gate key 打印 stdout，不将运行配置提交仓库。模板参数严格来自 typed config，禁止字符串注入。
- `scripts/security_admin.py` 提供 `preflight`、`render-nginx`、`init-private-files`、`issue-token --ip ...`、`revoke-token --ip ...`、`init-ca`、`issue-server`、`renew-server`、`rotate-ca` 子命令。涉及文件写入只在显式命令执行时发生。
- CLI 在 issue-token 中生成安全随机 32-byte token，明文只输出一次；不接受 token argv；credential 格式见任务 2，原子更新并设 0600 / 父目录 0700。CA 操作互相独立，renew 不生成新 CA。
- ASR `browser_security` 只保留 `require_secure_context_for_voice`；TLS 配置唯一归 `SecurityConfig.tls`；旧竞争字段拒绝并给出迁移提示。

- [x] **写失败测试：TLS / 管理。** 在 tmp_path 初始化 CA、签发 / 续签 leaf，断言 CA 指纹不变、服务器 SAN 匹配；仅 rotate-ca 改 CA；issue / revoke 原子更新、无明文落盘；import 不创建文件。
- [x] **写失败测试：有效部署。** 非回环 backend / Next / infer / ASR / OCR、worker >1、TLS 关闭、public WS / API override、IPv6 / public listener 均失败；选中的 infer 及容器链受检。
- [x] **写失败测试：模板。** backend API / WS 同前缀 strip、SSE buffering off、WS Upgrade、业务限额有界、Vision 路径不小于 142606336 bytes 或有效后端值；gate key 仅到 backend，Next 与浏览器无此头；内部健康不代理。
- [x] **运行红灯。** `.sglang/bin/python -m pytest tests/test_access_security_deployment.py tests/test_access_security_tls.py tests/test_access_security_admin.py tests/test_asr_config.py tests/test_asr_launcher.py -q`。
- [x] **实现管理 / 模板 / sample。** sample 使用既有服务器 SAN 示例但说明管理员必须核验实际地址；`bypass_ips: []`；credential / secret / key 为未生成的本地私有文件引用，加入 ignore；无真实运维动作。
- [x] **接入薄启动脚本。** `1_A`、`1_B`、`1_C`、`3_optional`、`4`、`5` 及必要 OCR 脚本共享 preflight；明确回环和 Uvicorn `--no-proxy-headers`；保留 infer YAML 到推理进程参数链。
- [x] **迁移 ASR / TLS。** 删除旧 TLS source，兼容证书命令委托新 CLI；冲突不静默兜底。backend readiness 改本机 `/internal/healthz`，保持先于 SearxNG 启动的原时序。
- [x] **前端启动与文档。** LAN 运行 `npm run build` / `npm start`、显式 `127.0.0.1`；dev 为本机开发；提供 CA 带外安装、按 IP 发 token、撤销维护重启、网关启动、防火墙 / WAN 手工验收说明。
- [x] **绿灯。** targeted pytest、变更 shell 的 `bash -n`；测试全部在临时目录，未安装 Nginx 不伪造配置验证成功。
- [ ] **独立审阅。** 按用户要求延期，未派 reviewer。

已知基线：现有 `tests/test_asr_launcher.py` 的 22 项失败来自历史脚本文件名和 README 预期，任务 4 应迁移到实际 `1_A / 1_B / 1_C / 3_optional / 4 / 5` 启动链；不为陈旧断言新建废弃别名。相邻 ASR config、main lifespan、Web UI assets 基线通过。

## 任务 5：共享前端准入 gate 与统一传输（C）

**Files:** 建议新 `frontend/src/lib/access-security.ts`、`access-security.test.mts`、`frontend/src/components/AccessGate.tsx`、`frontend/src/lib/conversation/access-security-routes.test.mts`；修改 `frontend/src/app/layout.tsx`、`frontend/src/lib/api.ts`、`compact-client.ts`、`voice-input.ts`、相关 Voice 测试与最小 mounted harness fixture。

**Interfaces:**

- `AccessStatus` 与任务 2 JSON 一致；`fetchAccessStatus(): Promise<AccessStatus>`、`loginAccess(id: string, token: string): Promise<AccessStatus>`、`logoutAccess(): Promise<AccessStatus>`。
- `authenticatedFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response>` 是业务 HTTP 共同入口；Cookie same-origin、401 更新共享状态，不自动 retry；auth 自身请求避免递归 gate。
- 一个共享 AccessGate 在 root layout 首次准入成功前不挂载页面 children；之后认证丢失保持原 children 已挂载并显示阻断层，保留请求 / recovery 生命周期；前端不是授权事实来源。
- `buildAsrWebSocketUrl` 采用页面 `location.host` + `/api/backend` + 已配置 ASR path，HTTPS 对应 WSS；LAN 模式不拼 backend port，也不支持外部 public override。

- [x] **写失败测试：gate。** `/` / `/vision` 首次匿名状态下 config、恢复、相机 / 麦克风、自动采样调用均为 0；allowlist 或 login 成功后 bootstrap 一次；来源 IP 只读，token 不进入 storage。
- [x] **写失败测试：失效。** 业务 401 / logout 后不销毁已挂载 children、不 Clear / Stop、不删 bookmark、不自动重发；重新认证经既有恢复入口附着；login / logout 显示明确错误。
- [x] **写失败测试：传输。** LLMClient、compact 及其他业务 fetch 使用统一入口；Chat / Agent SSE 正常；ASR URL 对含非默认端口 host 正确，并覆盖 IPv6 host 字符串构造但不启用 IPv6 部署。
- [x] **运行红灯。** `node --experimental-strip-types --test frontend/src/lib/access-security.test.mts frontend/src/lib/conversation/access-security-routes.test.mts`；使用现有 Node 24，不为测试安装依赖。
- [x] **实现最小 gate / transport。** 复用现有 UI 风格，不复制两 route auth；保留 capability / Vision 生命周期；不移动或重写 answer-now / Stop feature，仅替换其统一传输接入。
- [x] **运行绿灯与既有 mounted 测试。** `node --experimental-strip-types --test frontend/src/lib/conversation/conversation-routes.test.mts frontend/src/lib/session-hub-recovery.test.mts`；新 mounted tests 使用既有 `installTask6TypeScriptHook`、`route-renderer.cjs` 实际加载 TSX。
- [x] **完整前端检查。** 从 frontend 运行 `npm run type-check` 与 `npm run build:verify`；记录实际结果，失败先定位，不通过关测试或放宽 gate 掩盖。
- [ ] **独立审阅。** 按用户要求延期，未派 reviewer。

## 任务 6：真实网关集成与安全总审阅（原 owner 共同执行，主 agent 整合）

**Files:** B 新 `tests/test_access_security_gateway.py` 及临时网关 harness；A / C 修复各自所有权缺陷；不新增产品框架。

**Interfaces:** harness 使用环境变量 `NGINX_BINARY` 指定可执行文件，否则发现 `nginx`；临时目录生成测试 CA / leaf / gate / credentials，使用隔离测试地址 / 端口，不改实际服务。找不到 binary 时显式 skip 并报告，不把模板断言算真实网关证明；可使用主 agent 在临时目录构建的原版 Nginx，不安装系统包。

- [x] **写并运行真实集成测试。** 启动临时 Nginx、测试 FastAPI、测试 UI upstream；以 TLS 客户端验证 Cookie 登录、HTTP401 / 403、伪造头、路径逃逸、WS Upgrade、SSE 逐块接收、无 Next gate key；使用真实代理验证行为。
- [x] **完成集成绿灯。** 白名单 / token / source-IP mismatch、缺 Origin / 跨 Origin、登出连接复核、producer 不停止、超限 body、正常大媒体预算、idle timeout / heartbeat 均按 SPEC；不能靠 client 自报来源头模拟真实可信来源。
- [x] **复核实际 provider fixture。** SSE / recovery 对照 `SessionProducerPublisher.accept/publish/finish` 与真实 Chat / Agent producer；验证鉴权不改变 messages、tool traces、compact source 或精确 Stop ID。
- [x] **整合回归。** 后端准入合并测试、ASR / launcher / recovery 相关测试及前端 auth / Voice / conversation / Hub / compact 测试通过，type-check / build:verify 通过。
- [ ] **独立最终安全审阅。** 用户要求暂缓，未派出 reviewer。
- [x] **报告可交付边界。** 分开列出代码已验证、真实网关已验证，以及部署后必须做的 CA 信任及 LAN / WAN / IPv6 / 防火墙实测；不声称机器已加固或互联网已经不可达。

## 执行与交付

用户已明确要求暂不派审核 / reviewer；所有独立审阅 checkbox 保持未勾选，这不表示已实现功能缺失。

先执行任务 1 并锁接口，再并行安排 A 的任务 2 / 3、B 的任务 4、C 的任务 5；代码未合流前不得把静态模板通过当作系统完成。任务 6 在消费者接口一致并通过各自测试后执行。本轮独立审阅按用户要求暂缓；主 agent 根据测试和自查证据决定修复顺序，不要求用户重复批准已授权的编码工作。

完成条件为 SPEC 所要求代码、测试、配置样例与运维文档齐备，相关验证通过，未解决限制明确。实际私有凭据、可信 CA 分发、真实网关启动及主机 / 路由器边界变更需由后续明确部署动作完成；本轮实施不自动触碰它们。

## 2026-10-30 修订实施计划：组件启动解耦与私有密码簿

本节覆盖旧任务中与本次修订冲突的要求；旧 checkbox 只记录初版已完成事实。本次先修订 SPEC，再由原 A / B / C 实施，不重置批准阶段、不增加批准门槛、不派审核。

### 修订职责与公共接口

| Owner | 负责范围 | 固定边界 |
| --- | --- | --- |
| A（沿用后端） | `backend/security/{config,passwords,sessions}.py`、`backend/api/auth.py`、必要 `backend/main.py`、核心认证测试 | 慢哈希 / credential schema / async 验证；不编辑 B 启动工具或 C UI |
| B（沿用部署） | `backend/security/deployment.py`、`scripts/security_admin.py`、共享 preflight / 各 launcher、config sample、运维文档与组件 / 导入测试 | 消费 A 共享哈希 / schema；不复制算法或 core loader |
| C（沿用前端） | 共享 auth fetch / AccessGate、必要媒体边界、相关 mounted / Voice / automation 测试 | 密码 UI / 请求兼容、初始与 accepted 401 区分、手动重启采集 |
| 主 agent | 维护 SPEC / PRD、实施计划，接口协调、合并测试、私有 E2E 文件显式准备 | 不派 reviewer、不部署 CA / gate / 服务或自动改网络 |

- `check_component_network(component: Literal['sglang','vllm','asr','ocr','frontend'], *, overall_path: Path, project_root: Path, environ: Mapping[str,str], argv: Sequence[str] | None = None) -> None` 不接收 SecurityConfig，也不读取 security / Web 私密文件。
- CLI 新增 `preflight --component <mode>`；无 component 的完整 Web `preflight` 保持兼容。组件只打开自身选中配置，frontend 只验证本机 upstream；backend / gateway 的 Web readiness 仍严格。
- `access.password_book_file: Path` 默认 `data/security/password-book.local.yaml`，metadata 规范化路径，不在 Web startup 要求文件存在。
- `login.password_hash_iterations` 默认 600000，范围 600000–2000000；`login.max_password_verifications` 默认 2、范围 1–8，约束线上并发并禁止无限排队。
- A 提供 `hash_password(password: str, *, iterations: int) -> str`、`verify_password(password: str, encoded: str) -> bool`；标准库 PBKDF2-HMAC-SHA256、16-byte 以上独立随机 salt、32-byte digest，不 trim 输入。
- 哈希编码固定算法 / 版本 / cost / salt / digest，例如 `pbkdf2_sha256$v1$600000$<base64url-salt>$<base64url-digest>`；无 padding 的严格 base64url 与解码长度由唯一共享模块检查。
- Canonical credential 恰为 `{ip, token_sha256}` 或 `{ip, password_hash}`；同 ID 一条。`load_credentials()` / runtime 构造器继续 `dict[str,str]`：值为旧 64-hex token digest 或版本化密码哈希。
- Login body 是 `{id,password}` 或 `{id,token}`，恰好一个秘密字段；status、cookie、IP / Origin / rate / 4 KiB body、白名单及 snapshot / restart 语义不变。
- 密码簿严格为 `users: [{id: <canonical observed IPv4>, password: <原文>}]`；`init-password-book` 仅创建空私有簿，`import-password-book [--file ...]` 全量校验后按 ID 原子合并到 canonical store。

### 修订任务 A：凭据与在线验证

- [x] 先写失败测试：同密码不同 salt；正常 / 错密码；非法版本 / cost / salt；600000 下界；恰好一种 canonical credential；旧 token 兼容；秘密不出错误 / 日志。
- [x] 先写 API 失败测试：password / token 二选一，双填 / 空缺拒绝；匹配来源 IP 成功、IP 错误拒绝；Cookie / rate / Origin 不退化。
- [x] 实现共享密码模块与 schema，在线验证进线程池；测试验证占用并发上限后有界拒绝，health / event loop 仍响应；不引入依赖或后台无限队列。
- [x] 区分缺 runtime 文件、权限错误、内容错误的可操作诊断，禁止输出 input_value；源密码簿缺失仍可由 canonical store 启动 Web。
- [x] 运行核心测试红→绿及相关旧 token / SSE / WS / lifespan 回归，再交稳定 helper 给 B / C。

### 修订任务 B：组件 preflight、导入工具和运维范围

- [x] 先写组件失败测试：没有 security 路由 / Web 私密文件 / frontend / 无关可选配置时，合法回环组件可到达实际原启动命令；自身缺配置或有效非回环 override 在 spawn 前拒绝。
- [x] 为 SGLang / 两种 vLLM / ASR / 两种 OCR / frontend 按 SPEC 矩阵接入组件检查；保留模型与硬件原校验，避免读取无关 provider / 服务，infer 参数仍沿既有链传递。
- [x] backend / gateway 完整 Web readiness 缺文件仍拒绝；不因本机引擎解耦增加匿名 backend、chmod 兜底或自动生成密钥。
- [x] 先写导入失败测试：私有权限、重复 / 非 LAN ID、未知字段、无秘密日志；任意行无效则 canonical store 不变。
- [x] 实现空簿初始化与加锁原子 merge-import；同 ID 替换旧 credential、不相关随机 token 保留；canonical store 缺失可显式创建，且不生成 gate / CA。
- [x] 文档说明删除簿条目不撤销、显式 revoke 和 backend 重启生效；跟踪模板用 `users: []`，实际明文簿仅在 ignore 目录。
- [x] 修复 N1 运维措辞：只管本项目相关入站端口，不影响 SSH / 无关服务 / 正常出站；无自动 firewall / router 操作。
- [x] 运行组件 / CLI / ASR / OCR 相关测试与变更 shell 的逐文件 `bash -n`；完整 Web / 网关验证保持通过。

### 修订任务 C：密码 UI 与 N3 / N4 行为

- [x] 补充 mounted 回归并核对既有行为（无需额外生命周期改动）：两路由 × Chat / Agent 初始 401 不创建 producer / bookmark；accepted 后失效保留真实标识，均不自动 resend / Stop / Clear。
- [x] 加入密码请求字段兼容，不持久化密码；只读 ID 始终来自服务器，旧 token helper 仍可调用。
- [x] 补充媒体回归并核对既有实现：失效暂停本地捕获并拒绝迟到回调，重登录不自动重启；已有 cleanup token 不新增 / 消费 / 移绑，context 清理沿原绑定生命周期。
- [x] 运行 auth / mounted / Voice / automation / Hub 回归及 type-check / build:verify，不改冻结 feature 或 canonical history。

### 合并验证与交付

- [x] 合并后验证独立组件启动不依赖 Web 私密材料、完整 Web 仍 fail-closed；保留正常出站搜索 / 抓取 / 下载，不进行真实防火墙变更。
- [x] 在临时目录验证编辑簿→合并哈希→真实 HTTP / TLS password 登录与旧 token 兼容；有可用 Nginx 时执行真实 gateway 测试，不以 mock 宣称网络部署完成。
- [x] 代码验证后，主 agent 按用户已授权样例仅显式准备被忽略的私有簿及 canonical 哈希记录：`192.168.1.66` / `<用户指定的测试密码>`。实际密码仅写入私有簿，不进入跟踪文档 / 模板；已有同 ID 或文件时先保留用户内容，不批量生成 CA / gate、不启动服务。
- [x] 记录实际测试证据与仍待运维的 CA 信任 / 服务启动 / 目标来源 IP 浏览器 E2E / LAN-WAN 验收；不声称样例 ID 可以从其他 IP 登录。
- [ ] 独立审阅：用户要求暂缓，未派出。

验证记录：主 agent 合并测试 337 项通过；后端相关回归 415 项通过、4 项跳过；前端 94 个测试文件共 1127 项通过，类型检查和构建通过。已准备私有测试簿及哈希凭据；实际 gate / CA / 服务与网络部署、客户端信任和目标设备验收仍未执行。独立审核按用户要求暂缓。
