# 局域网访问准入安全 MVP — PRD / SPEC

- 初版日期：2026-10-29；修订日期：2026-10-30。
- 状态：原设计及初轮修订已实施；独立审计已完成并确认待修复问题。易用性重设计与修复的代码验证已完成，分项结果见当前修订；实际浏览器与 LAN/WAN 部署验收未完成。
- 当前修订：[2026-10-30 易用性重设计](2026-10-30-lan-access-simplification-design.md) 覆盖本稿密码簿、准备流程及对应验收条款。教程见 `docs/lan-access-security.md`。
- 帐号修订：[2026-10-30 帐号登录与动态 IP](2026-10-30-account-login-design.md) 覆盖下文 ID 等于来源 IP、凭据网络限制及 Cookie 绑定 IP 的旧条款；IP 白名单与网络边界保持。
- 最新帐号契约：[自定义帐号名修订](2026-10-30-custom-account-login-design.md)允许自行命名唯一用户帐号 ID，不要求固定格式；IP 白名单和本机免登录继续保留。
- 已确认：所有获准访问者均为可信使用者，共享现有完整功能和工作环境；本轮只做访问准入。
- LAN 单一 Nginx 入口继续生效，本机独立入口按当前修订 §2.5 执行；文中的 LAN 地址是需管理员核验的配置示例，不是自动授权名单。本次修订不重置既有批准状态，也不要求重复审批。
- 依据：初版静态调查、`docs/remote-safety-issue.md` 与修订排查；代码验证不代表实际服务已部署或互联网不可达。

## 1. 产品目标与边界

在现有 LLM 部署前增加一个统一、可复用的访问准入层：局域网中的精确 IP 白名单可直接使用 Web UI；其他获管理员配置凭据的局域网设备以 IP 为 ID，使用管理员在私有用户簿填写的密码或长随机 token 登录。SGLang、vLLM、FastAPI、ASR 推理和 OCR 服务均不直接面向局域网或互联网开放，仅单一 HTTPS 网关面向指定局域网。独立回环推理 / ASR / OCR 服务可以先启动，不以 Web 凭据、证书或其他可选服务为前提。

MVP 覆盖 `/` 与 `/vision`、Chat 与 Agent、HTTP/SSE、ASR WebSocket，以及配置、资源、Session Hub、恢复、Stop、compact、Cycle 等全部后端业务入口。不得出现“页面要求登录，直接 API 却可匿名调用”的旁路。

本轮不增加用户角色、按人分配会话、工作目录隔离、工具沙箱、独立 Agent 权限、SSO、OAuth、客户端证书、自动注册、远程互联网访问或多节点认证存储，也不自动修改主机防火墙。现有工具权限和共享环境保持原有语义。

准入成功意味着允许使用后端进程当前具有的文件、命令、桌面等完整能力。该方案适用于可信使用者之间的访问门禁，不能把恶意的已授权使用者隔离在宿主机之外。

### 1.1 用户故事

1. 管理员把固定设备的精确 IP 写入 YAML，设备打开统一 HTTPS 地址即可使用。
2. 非白名单设备位于批准的局域网，页面显示服务器实际观察到的 IP；管理员为该 IP 发放 token，或编辑私有 ID / PASSWORD 簿并重启 backend 后，设备登录使用。
3. 未配置凭据的设备可以看到登录页，但不能自行注册或通过任意密码获取权限。
4. 登录过期或退出后，新业务请求被拒绝；登录恢复后可以继续附着原有后台任务。
5. 管理员可轮换或撤销凭据，并明确知道 MVP 中维护重启可能影响正在执行的任务。

### 1.2 身份假设

IP 标识的是网关观察到的网络来源，不能可靠代表自然人。NAT、共享代理或共享出口会让多台设备看起来具有同一个 IP；DHCP 重新分配也可能转移白名单权限。建议为白名单设备配置 DHCP reservation，并避免可信与不可信设备共享白名单出口。MVP 不声称解决 IP 冒用或不可信局域网底层攻击。

## 2. 初版实施前基线与审计复核（2026-10-29）

以下表格记录的是 **2026-10-29 初版实施前**的静态调查，不描述当前代码状态，也不是运行环境扫描结论。初版已加入统一门禁、回环监听、共享 TLS 和同源代理；不得继续用下表声称当前代码仍没有认证。引用使用文件与符号，避免把历史行号作为事实锚点。

| 范围 | 当前证据 | 对设计的影响 |
| --- | --- | --- |
| FastAPI | `config/config-server.yaml` 的 `server.host=0.0.0.0`、`api_key=null`、`cors_origins="*"`；`scripts/4_start_backend.sh` 读取并传递配置 | 监听和准入需一起收紧；仅填 API key 不会自动形成认证 |
| HTTP / WS | `backend/main.py` 的 CORS 配置、路由注册；`backend/api/asr.py:create_asr_router()` 在服务层接收 WS | 未发现统一覆盖 HTTP 与 WS 的准入边界，需在路由前设置全局门禁 |
| 推理监听 | 当前 overall 选择的 `qwen3.8-radixArk-no-DSPARK-NVFP4-config-infer.yaml` 中 SGLang / vLLM host 均为 `127.0.0.1`；ASR 30003、OCR 8118 也配置回环 | 不能把“推理服务已全网暴露”当成既定事实；需保留并验证现有回环设置 |
| 前端启动 | `scripts/5_start_frontend.sh` 启动 Next dev，现有启动未显式约束监听 host | 不能依靠默认行为保证仅本机可达；部署模式需显式回环绑定 |
| HTTP 代理 | `frontend/src/app/api/backend/[...path]/route.ts` 的 `buildForwardHeaders()` 仅转发 Content-Type / Authorization，响应仅取 Content-Type / Cache-Control | 当前代理不支持所需 Cookie / Set-Cookie 透传，不宜作为新认证的隐式可信边界 |
| ASR 地址 | `frontend/src/lib/voice-input.ts:buildAsrWebSocketUrl()` 拼接页面 hostname 与 backend port | 需要改为网关同源 WSS；现有 Next HTTP route 也不提供 WS upgrade |
| TLS | `config/config-asr.yaml:browser_security` 保存 HTTPS / SAN / 证书路径；`scripts/generate_asr_tls_cert.sh` 为其生成 CA 与服务器证书 | TLS 实际承担 Web 访问能力，应归属共享安全配置，而非 ASR 子系统 |
| CA 生命周期 | `generate_asr_tls_cert.sh` 的 `--force` 会重新生成 CA 与服务器密钥 | 不能用该动作承担日常续签，否则已安装的客户端 CA 信任失效 |
| 配置读取 | `backend/main.py` 的 `/config` 处理调用 `reload_config()` | 安全策略必须独立固定于启动快照，不能因普通 `/config` 读取局部热变更 |

原审计关于后端监听、API key 未形成真实门禁、通配 CORS 和 Agent 高权限的核心判断仍适合作为本次输入。其风险是否可被远端利用，仍取决于实际网络可达性；CORS 本身也不能代替认证。

实际启动入口为 `scripts/1_A_start_sglang.sh`、`1_B_start_vllm_container_with_snapshots.sh`、`1_C_start_vllm_container.sh`、`3_optional_start_ASR_sglang.sh`、`4_start_backend.sh` 与 `5_start_frontend.sh`。后续工作应以实际文件和配置选择链为准。

2026-10-30 修订排查另复现了：独立 SGLang 启动脚本先调用完整 Web preflight，在 credential、gate secret、CA、leaf、server key 五个文件均缺失时提前退出，并给出不够清晰的权限诊断。N2 的修复是拆分组件网络校验与 Web 就绪校验；不能用批量 chmod 或临时生成 Web 私密材料掩盖错误依赖。

## 3. SAN 与访问白名单是两个概念

`subject_alt_names` 表达服务器证书可代表的 DNS 名称或服务器 IP。例如用户访问 `https://192.168.1.88:8443`，证书需包含服务器地址 `192.168.1.88`；客户端自身的 IP 不需要写入 SAN。服务器身份校验的依据见 [RFC 9525](https://www.rfc-editor.org/rfc/rfc9525.html)。

因此，白名单变化和登录成功均不应修改 SAN、不应签发客户端证书，也不应触发 TLS 重启。动态变化的是访问授权记录，不是服务器证书。只有服务器访问域名或服务器入口 IP 变化，才需要调整对应 SAN 并重新签发服务器叶证书。

MVP 采用本地 CA 签发服务器证书：管理员在首次 HTTPS 登录前，通过带外可信方式向客户端提供 CA 公钥证书，客户端按系统/浏览器方式安装信任。不能依赖尚未信任的登录页完成首次信任分发。CA 私钥只在管理员受控位置保管，不能下发到客户端、经 Web 暴露或进入仓库。安装 CA 信任是 HTTPS 使用准备，不是某个用户的准入授权。

首次创建 CA、签发/续签叶证书、主动轮换 CA 必须是三个不同的管理动作。普通续签保留原 CA；只有主动 CA 轮换才要求客户端重新分发信任。运行时网关只需服务器证书及服务器私钥，不需要 CA 私钥。

## 4. 方案比较与推荐架构

| 方案 | 特征 | 取舍 |
| --- | --- | --- |
| A：保留前端 / backend 多个局域网入口 | 分别处理 HTTPS、跨源 Cookie、CORS、SSE 和 ASR WS | 部署变化较小，但入口和信任链较多，容易遗留旁路 |
| B：单一 HTTPS 网关，推荐 | Nginx 负责 TLS 与代理；应用服务回环绑定；FastAPI 统一准入 | 新增一个成熟代理进程，以同源收敛 HTTP / SSE / WS，边界清楚 |
| C：VPN / mTLS / 外部 IdP | 用网络或企业身份体系控制准入 | 有价值但增加客户端与运维成本，超出当前 MVP |

推荐 B：网关承担传输边界，后端承担唯一授权判断。不要在 Nginx 和 FastAPI 分别维护一套用户白名单与会话逻辑。

```mermaid
flowchart LR
    U[批准局域网内的浏览器] -->|HTTPS / WSS| G[Nginx 唯一入口]
    G -->|UI / 登录壳| N[Next.js 127.0.0.1]
    G -->|/api/backend/*| A[FastAPI 全局 HTTP / WS 门禁]
    A --> P[IP 策略 / token 校验 / Cookie 会话]
    A --> B[现有 Chat / Agent / Hub / ASR API]
    B --> L[回环 SGLang / vLLM / ASR / OCR]
```

### 4.1 网络与路径边界

本节单一网关约束针对 LAN 用户；用户追加的无 Nginx 本机 HTTP/SSE/WS 入口与 local-only startup 以当前修订 §2.5 为准。

- 网关绑定一个明确配置的私有 IPv4 地址和端口，建议端口 8443；MVP 不启用 IPv6 LAN 入口，不监听 `0.0.0.0` 或 `::`。
- `allowed_lan_cidrs` 定义哪些局域网来源可以到达页面和登录入口；`bypass_ips` 是其中可免登录的精确 IP 集合。网段允许访问不意味着整个网段免登录。
- Next.js、FastAPI、主推理、ASR 推理、OCR 仅绑定回环；vLLM 继续使用支持的 NVIDIA NGC 容器路径及既有 YAML 参数链。
- `/api/backend/*` 由网关直接转给 FastAPI，去掉这一固定前缀；HTTP、SSE 与 WS 使用同一规则。ASR 默认路径为 `/api/backend/v1/asr/stream`。
- 页面其余路径转给 Next.js；不额外开放 `/v1/*`、推理原始 API 或内部健康检查的网关别名。现有 Next API proxy 不得成为另一条受信代理链。
- 未准入访问者可以加载页面 / 静态资源 / 登录壳；两条页面路由都必须在普通配置和业务 bootstrap 前完成准入检查。Vision 相机 / 麦克风 / 自动采样挂载、恢复附着和任务启动也不得早于此门禁。真正安全边界仍在后端。

绑定私有地址、检查来源 CIDR只能限制直接网络路径，不能独自证明“没有互联网访问”：路由器端口映射、隧道和 NAT/hairpin 可能改变可达性和观察到的来源。防火墙建议只针对**本项目相关服务的入站端口**：网关只接收批准 LAN，内部服务端口及相应 IPv6 入口不对外开放。不得据此关闭 SSH、无关服务或整台主机其他入站端口；不得限制正常出站网络搜索、网页抓取和下载。本项目不自动修改防火墙或路由器。管理员仅需核验本项目没有 WAN 转发 / 公网隧道，并从外网实测。

### 4.2 可信客户端 IP 传递

后端不能相信浏览器自报的 `X-Forwarded-For`、`Forwarded`、IP 字段或白名单标记。MVP 约定：

1. Nginx 以连接真实来源取得客户端 IP，清除外来的身份 / 转发字段，以单值专用头覆盖客户端 IP 和内部 gate key；gate key 只发送到 backend，不能发送到 Next 或浏览器。
2. 后端只在真实 ASGI peer 为指定回环代理、内部 gate key 正确且头结构合法时，接受该客户端地址。
3. Uvicorn 明确使用 `--no-proxy-headers`，避免可信 peer 被未经验证的转发字段提前改写；网关保留批准的公共 Host。后端对照配置中的公共 HTTPS authority / origin（含入口端口）校验 Host / Origin，不用回环 HTTP `request.url` 或浏览器自报的 forwarded proto 推导。
4. gate key 是代理到应用的本机传输凭证，与用户 token 分离；它本身不能授予用户访问权，后续仍执行 LAN / 白名单 / Cookie 判断。
5. 地址解析集中完成：拒绝重复、多值、畸形、含端口的身份头，明确规范化 IPv4 与 IPv4-mapped 地址；MVP 拒绝其他 IPv6 来源。
6. 禁止仅凭 backend 的 loopback peer 就授权，因为所有网关请求均经回环转发。用户最新要求允许本机独立访问，须同时校验真实回环 peer、精确本机 Host/Origin、无外来身份头，详见当前修订 §2.5；不能把该例外扩大到 LAN 请求。

信任假设为宿主机进程与 Nginx 配置可信。已获完整 Agent 命令权限的使用者不受本机 gate key 隔离；这是已确认的共享环境边界。

## 5. 准入与凭据契约

### 5.1 白名单与登录

白名单必须是 YAML 中显式列出的精确来源 IP，禁止通过 CIDR、hostname 或请求参数意外扩大免登录范围。每次请求都按启动时固定的策略快照判断。

登录页 ID 由服务器观察到的来源 IP 生成并只读展示；若客户端提交 ID，必须与规范化后的观察 IP 完全一致，不支持任意用户名。凭据可以是管理员分别签发的加密安全随机 32-byte token，也可以是下述私有密码簿按 IP 配置的密码。不能使用全体设备共用口令或接受未登记 IP 自动注册。

仓库安全 YAML 只引用私有文件。推荐 `access.credential_source: password_book`：`data/security/password-book.local.yaml` 是唯一用户清单，严格格式为 `users: [{id: '<规范 IPv4>', password: '<用户填写>'}]`。backend 启动校验私有簿，将密码转为内存 PBKDF2 哈希，不保存另一份派生清单、不保留明文 runtime。长随机 token 也可填在 password 字段。无此簿或内容无效则关闭 LAN 授权，不读取另一种源兜底；本机独立模式按当前修订 §2.5 执行。

### 5.1.1 简化管理流程

`.sglang/bin/python scripts/security_admin.py setup` 一次准备缺失用户簿、网关键、CA 和服务器证书，并打印实际用户簿路径、CA 公钥路径和浏览器 URL。重复执行不覆盖有效材料或轮换 CA。日常只编辑簿并受控重启 backend；添加、修改、删除行在新快照中生效，删除即可撤销密码身份。白名单资格仍须在 bypass_ips 单独撤销。

簿目录 0700、文件 0600，排除版本管理。未知字段、重复 ID、非规范 IP、LAN 外用户和不合格权限拒绝，错误不打印密码或私有记录。人工密码保留现有 PBKDF2-HMAC-SHA256、随机盐、有界在线验证与线程池契约；登录不强制额外复杂度策略，不 trim 密码，不引入角色。

旧 `canonical` 源仅为兼容已有集成：缺省配置保留旧语义，但推荐 YAML 显式选择 password_book；旧哈希文件不删除、不与新簿隐式合并。旧 import/issue/revoke 在簿模式引导管理员编辑实际文件，不能声称修改无效存储后已授权。旧源中的凭据需要管理员明确迁移到簿，不能从哈希恢复密码。

登录 API 支持 `{id,password}` 并兼容 `{id,token}`，恰有一个 secret 字段，ID 与观察 IP 相同。登录页区分 401、429、503 和网络错误，不暴露用户是否存在。用户先前授权的实际测试密码只位于被忽略的私有文件，不进入源码与跟踪文档。

登录成功创建临时授权会话，不把该 IP 自动添加到永久白名单，不改写安全 YAML，不修改证书。退出撤销该 Cookie 会话；白名单设备依然能按其 IP 免登录，不能用“退出”撤销白名单配置本身。

### 5.2 会话与资源约束

| 项目 | 建议 MVP 契约 / 默认值 |
| --- | --- |
| Cookie | `__Host-llm_access`；随机 opaque ID；Secure、HttpOnly、SameSite=Strict、Path=/、无 Domain |
| 存储 | 单 worker、进程内有界 store；不引入 Redis 或持久化登录会话 |
| 绑定 | 来源 IP + 当前 credential / 策略快照；IP 变化必须重新登录 |
| 到期 | 绝对有效期 12 小时；普通请求不无限续期；后端重启会失效 |
| 登录限制 | 每 IP 60 秒内 5 次失败，之后冷却 300 秒；有限 attempt map，按过期时间清理 |
| 会话容量 | 总计 512、每 IP 8；清理过期项后仍满则 503，不随机踢出有效会话 |
| 请求体 | 登录上限 4 KiB，在解析前限制；错误响应不区分“IP 未登记”和“密码 / token 错误” |
| 活跃连接复核 | Cookie 授权的 SSE / WS 最迟每 15 秒检查退出 / 过期，参数可配置 |
| 运维变更 | 策略、凭据撤销 / 轮换采用受控重启；本轮不实现局部热加载 |

所有数字均应配置化并有合理范围校验；store 和失败计数必须有全局容量上限，防止大量来源导致内存无限增长。重复登录生成新 ID，不接受客户端指定 session ID。

Cookie 属性及 `__Host-` 前缀约束参见 [MDN Set-Cookie](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Set-Cookie)。

### 5.3 HTTP / WS 决策表

所有后端路由先经过 ASGI HTTP + WebSocket 全局门禁，再进入依赖、请求处理或产生业务副作用。路由默认受保护，新增路由自动纳入。

| 请求 | 前提 | 结果 |
| --- | --- | --- |
| UI / 静态资源 / 登录壳 | 来自批准 LAN，Host 正确 | 可加载；不泄露配置、用户列表和运行数据 |
| `/api/backend/auth/status` | 合法网关 / LAN 请求 | 只返回观察 IP、是否准入、准入类型和必要到期信息 |
| `/api/backend/auth/login` | 合法网关 / LAN / 精确同源 / 限流及体积通过 | 匹配 IP 凭据才签发 Cookie；其他情况统一失败 |
| `/api/backend/auth/logout` | 合法网关 / LAN / 精确同源 | 撤销当前会话并清 Cookie，可幂等；不取消后台 producer |
| 一般 API，包括 `/config`、`/health`、docs/schema、资源 | 合法网关 / LAN，且白名单或有效 Cookie | 才进入业务处理；否则 HTTP 401 JSON |
| SSE 建连 / replay / status / Stop / compact / Cycle | 与一般 API 相同；变更操作额外校验 Origin | 未准入不创建订阅、不提交任务、不执行 Stop |
| ASR WS 握手 | 合法网关 / LAN / 精确 Origin / 有效准入 | 在 `accept()` 前验证；失败拒绝握手，不启动捕获或 ASR |
| backend 本机探针 `/internal/healthz` | 严格本机路径与最小响应，网关不转发 | 仅提供存活信息，不绕过其他业务的准入 |
| 直接 backend、Next 旧 proxy、错误 gate key | 缺少合法网关上下文 | 拒绝；即使自报白名单 IP 也不能通过 |
| 批准 LAN 外、错误 Host | 任意 | 网关及后端边界拒绝，不进入登录或业务 |

认证小入口只豁免用户 Cookie / 白名单判断，不豁免 LAN、可信网关、Host、输入限制；logout 也不豁免写操作 Origin 校验。不得扩大为整个 `/auth/*` 任意路径放行。

### 5.4 浏览器来源与失败协议

- 登录、退出和所有修改状态的浏览器请求均要求 Origin 精确匹配配置的 HTTPS 网关 origin；缺失、`null`、跨源均拒绝，白名单用户也执行此规则。
- WebSocket 同样校验 Origin；不要把 Cookie 或 IP 白名单误认为能自动防止跨站 WebSocket 劫持。
- 所有 GET / HEAD 不得承载修改业务状态的接口。既有例外需在接入时调整为明确的变更方法；安全策略快照不能被 GET `/config` 重载。
- 应用不需要跨源访问，去除 `*` CORS；若保留 CORS 中间件，仅允许显式的同一网关来源。不得新增通用 Bearer / CLI 旁路。
- 未准入 HTTP 请求使用稳定的 `authentication_required` JSON；没有准入的写请求不得先产生部分副作用。认证响应设置 `Cache-Control: no-store`。
- WS 握手前拒绝采用 ASGI close 的标准拒绝方式，通常得到 HTTP 403；不要依赖所有服务器均支持自定义 WS denial response。已建立连接撤销采用 close code 1008。参见 [Starlette WebSockets](https://www.starlette.io/websockets/)。

## 6. 长连接、任务与现有上下文不变量

认证是应用传输边界，不进入 Agent 或 LLM prompt，也不改变会话、request ID 或 canonical history。

1. 每次新建 SSE / WS 先验证准入；建立后，由认证会话拥有的订阅 / socket 定期复核，退出或过期后在配置时限内关闭。白名单连接按固定策略处理。
2. 关闭 SSE 订阅不等于 Stop，不删除 Session Hub producer、不清空 replay / bookmark，也不对推理执行 abort-all。已接收任务继续按现有后台生命周期运行。
3. 对已通过准入的普通变更请求，按本次 admission snapshot 完成；退出不触发回滚、重复提交或中途重放。管理员重启是维护操作，可能中断活动执行，不能承诺其无损。
4. ASR WS 关闭须按现有资源生命周期清理本连接捕获及识别资源，不触碰其他用户或 Agent 请求。
5. 前端收到 401 后停止发起新业务请求，展示统一登录状态。区分 N3 两种情况：请求尚未被 backend 接收时，不得伪造 producer、request accepted、bookmark 或可恢复任务；撤回该次未提交的临时状态，并保留此前确实存在的历史 / bookmark。若已有真实 accepted producer，则保留其 request / session 标识和恢复入口。两者均不自动重发原 send / Stop / compact / Cycle，不把登录失败变成 Clear。
6. 已打开的 SSE 因认证关闭后不引入新的 SSE auth event 协议；客户端通过准入状态查询辨认并进入重新登录。恢复后沿既有恢复路径重新附着，避免 busy / live / pending admission 下多重 owner。
7. 两条路由共用一个准入状态与受控 UI 接入；Vision 媒体能力、冻结的 answer-now、Stop 精确 ID、Clear、pagehide / unmount 语义保持原有契约。
8. 认证信息、客户端 IP、Cookie、token、gate key 不进入 canonical messages、`memory.steps`、compact source、工具 schema 或模型控制 tail；不触发 prefix boundary。
9. SGLang 与 vLLM 的 prompt / schema 等价性、Stop pending-abort 和 registration token、防止单 session abort-all 等要求继续有效。
10. N4：认证丢失立即暂停本地相机 / 麦克风 / 自动采样并拒绝迟到回调，保留已挂载页面与既有 LLM context。重新登录后必须由用户手动重新启动采集，不自动续录 / 续采样。该本地暂停不是 Stop、Clear 或 Vision Automation Abort，不凭空产生或消费 post-Abort cleanup token；已有 token 保留原 page generation / mode / top-level context 绑定，只能由同绑定首次成功 accepted 且确实提交 omission 的普通用户 turn 消费。切换 / 销毁原 context 按原生命周期清理绑定，不能迁移到新 context；原有 canonical omission 与历史不恢复、不改写。

## 7. 模块职责与配置契约

采用一个内聚的安全模块和一个部署边界，不拆成独立认证微服务，也不把相同策略复制到前端、shell 和每个 router。

| 建议位置 / 所有者 | 职责 | 不承担 |
| --- | --- | --- |
| `backend/security/config.py` | typed 配置、启动快照、跨配置约束与共享读取接口 | 用户请求热加载 |
| `backend/security/policy.py` | IP / LAN / Host / Origin 规范化和准入决策 | 网络代理或 LLM 逻辑 |
| `backend/security/sessions.py` | token digest 校验、有界会话 / 失败计数、失效与连接复核 | Session Hub producer 管理 |
| `backend/security/middleware.py` | ASGI HTTP / WS 全局门禁、可信代理上下文、失败响应 | 各业务内部权限分级 |
| `backend/api/auth.py` | 三个小型认证入口，委托共享模块 | 再实现一套策略 |
| 共享 deployment / TLS 管理 CLI | 复用 typed loader，生成网关配置、preflight、CA / 叶证书管理 | 在 shell 中复制 YAML 解析与安全判断 |
| `deploy/` 下网关模板与薄启动脚本 | TLS 终止、单路径 HTTP / SSE / WS 代理 | 用户白名单 / token 会话判断 |
| 共享 conversation 准入适配 | 两路由 bootstrap gate、401、登录 / 退出与恢复 | 信任客户端自报 IP |

具体文件名可在后续实施设计中微调；模块边界与唯一事实来源是本 SPEC 的约束。

### 7.1 建议配置形状

通过 `config/config-overall.yaml` 新增唯一 `security: config/config-security.yaml` 入口。以下只是示意，不包含真实凭据；私有文件路径应支持仓库外绝对路径或受保护数据目录。

```yaml
security:
  network:
    ingress_ipv4: 192.168.1.88
    ingress_port: 8443
    allowed_lan_cidrs: [192.168.1.0/24]
    allowed_hosts: ["192.168.1.88:8443"]
    allowed_origins: ["https://192.168.1.88:8443"]
  access:
    bypass_ips: []
    credential_source: password_book
    credentials_file: data/security/credentials.local.yaml  # 仅兼容旧 canonical 源
    password_book_file: data/security/password-book.local.yaml
  gateway:
    shared_secret_file: data/security/gateway-secret.local
    trusted_peer_ipv4: 127.0.0.1
  sessions:
    absolute_ttl_seconds: 43200
    connection_recheck_seconds: 15
    max_total: 512
    max_per_ip: 8
  login:
    max_body_bytes: 4096
    failed_attempts: 5
    window_seconds: 60
    cooldown_seconds: 300
    password_hash_iterations: 600000
    max_password_verifications: 2
  tls:
    enabled: true
    subject_alt_names: [192.168.1.88]
    ca_certificate_path: data/security/tls/local-ca.crt
    certificate_path: data/security/tls/server.crt
    private_key_path: data/security/tls/server.key
```

例如 `192.168.1.30` 的本地 credentials YAML 仅记录规范化 IP 与管理员工具生成的 digest。未列入该文件且不在白名单的地址不具有可登录凭据。示例不写入固定 token、私钥或个人目录。

配置模型还需包含失败计数容量、网关流式超时、各业务请求体上限等运行参数；实现时明确默认值和范围，避免每层各自硬编码。

### 7.2 配置校验与迁移原则

- LAN 网关准入要求安全策略、当前凭据源、gate secret、CA、leaf 和 server key 全部就绪；本机独立启动按当前修订 §2.5 可启用明确 local-only runtime，此时所有网关请求拒绝，不匿名开放 LAN，也不降低文件权限。推荐 password_book 模式要求用户簿，canonical 模式不要求簿。独立推理 / ASR / OCR 与回环 frontend 启动只检查自身配置和网络约束，具体见 §8.1。
- 白名单和 credential IP 必须位于批准 LAN；LAN 为明确私有 IPv4 范围。拒绝全网、非法地址、重复条目、错误 origin、无对应 SAN 的入口、多个 workers 和非回环内部服务监听。
- `server.api_key=null` 迁移为弃用字段；非空旧值必须报错并给出迁移指引，不可继续忽略，也不可隐式成为绕过 IP / Cookie 的机器凭据。
- 安全策略和 credential 固定为启动快照；`/config` 的普通配置刷新不能替换它。安全配置变更通过检查后受控重启整体生效，避免新白名单、旧 secret、旧连接策略混搭。
- `/config` 仅返回前端必需的准入能力信息，不返回白名单、credential digest、secret 路径、gate key、私钥或完整安全配置。
- TLS 所有权从 ASR `browser_security` 迁往 `security.tls`；ASR 保留 `require_secure_context_for_voice` 等能力约束。schema、脚本和读取方需原子迁移，遗留竞争值或冲突立即报错。
- 旧证书脚本可保留兼容命令入口，但必须委托共享 TLS 管理模块；不再保留独立 CA / SAN 来源，不把旧 `--force` 当续签命令。
- credential、secret 和私钥目录权限建议 0700，文件 0600，并排除版本管理；禁止在访问日志、异常或 debug 中记录 Cookie、token 或请求体。

## 8. 网关与部署要求

建议 LAN 部署使用现有 `npm run build` / `npm start` 的 Next 生产服务，显式绑定 `127.0.0.1` 并置于网关后；现有 `next dev` 保留给管理员本机开发。本轮不涉及 package、版本或依赖调整。

Nginx 必须显式支持 WS HTTP/1.1 Upgrade / Connection 转发；SSE 关闭响应 buffering 和缓存，持续输出 chunk 不等待完整响应。相关机制见 [Nginx WebSocket proxying](https://nginx.org/en/docs/http/websocket.html) 与 [proxy module](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。

网关 idle / read timeout 与现有 SSE heartbeat、ASR 空闲策略协调并从配置生成，避免正常长思考或录音被短超时断开。Cookie / Set-Cookie 由网关直接透传；身份头只由网关重写。失败响应不得缓存为共享资源。

请求体限额按明确业务路径有界配置：登录 4 KiB；Vision 上传链路不得被代理默认的小上限破坏。目前 Vision 请求体配置上限为 142606336 bytes，网关对应路径上限不得小于有效后端上限；其他路径不因此全部无限放大。绕过旧 Next proxy 后仍保留后端自己的体积与媒体校验。

前端 HTTP API 固定相对 `/api/backend`；ASR 从当前页面 `location.host`（包含网关端口，避免使用只含主机名的 hostname）拼接同源 WSS 和统一前缀，不拼 backend port。URL 构造须正确处理 host 表达，尽管本轮 LAN 部署只启用 IPv4。拒绝将 `public_websocket_url` 或 API base override 指向外部 / backend 直连地址。

Preflight 按组件职责检查真实生效值，不能把 Web 就绪当成所有进程的共同前置条件。既有 `config/*-infer.yaml -> 启动脚本 -> 推理进程` 链路继续负责模型参数，不能在安全 shell 中复制模型参数或为了启动本机推理生成 Web 凭据。

### 8.1 组件网络校验与 Web 就绪分离（N2）

| 检查模式 | 启动入口 | 必须检查 | 不得依赖 |
| --- | --- | --- | --- |
| `sglang` | `1_A_start_sglang.sh` | 被选 infer 的 SGLang 配置、实际回环 bind / port / transport、该组件 env / CLI override | security YAML、凭据、gate / TLS、frontend、vLLM、可选 ASR / OCR |
| `vllm` | `1_B` / `1_C` 容器脚本 | 被选 infer 的 vLLM / 容器网络和实际回环监听、该组件 override；保留 NGC 启动链 | Web 私密文件、frontend、SGLang、可选 ASR / OCR |
| `asr` | `3_optional_start_ASR_sglang.sh` | 被选 ASR 配置、实际回环 bind / transport / override 及现有模型校验 | Web 私密文件、主 infer、frontend、其他可选服务 |
| `ocr` | `2_optional_A` / `2_optional_B` | 被选 OCR 拓扑 / pipeline、该拓扑监听 / transport / override 及现有硬件 / 模型校验 | Web 私密文件、frontend、无关主推理 / ASR 服务 |
| `frontend` | `5_start_frontend.sh` 的 build / start / dev | 自身回环 host / port、同源 `/api/backend` 与实际 frontend override | security YAML、credential / gate / cert 文件、主推理及其他可选服务 |
| Web backend | `4_start_backend.sh` / 实际 app startup | typed 安全策略、backend 单 worker / 回环 / no-proxy-headers 与实际端口；本机模式可无 Web 材料，LAN 授权须完整就绪 | 另一种未选择的凭据源；不得匿名开放 LAN |
| Web gateway | `6_start_gateway.sh` | 完整 Web 就绪、同源入口、HTTPS、正确 upstream / Host / Origin 与网关监听 | 不自动创建私密材料 |

组件模式必须有真实独立代码路径，不能先执行完整 loader 再忽略错误。缺失 `security` 路由或全部 Web 私密文件时，合法回环 SGLang / vLLM / ASR / OCR 仍可启动；自身所选配置缺失或非回环有效监听仍失败。只校验当前组件，不因未启用或不相关可选服务配置有误阻断它。通用完整 `preflight` 保留给 Web 启动，组件使用显式模式。

缺文件诊断要区分“缺失”“权限不合格”“内容无效”，指出对应逻辑文件和准备动作，不输出私密内容，也不笼统建议 chmod。检查不得自动创建文件、调整权限或改变网络。

建议迁移顺序如下；这是发布顺序约束，不是本轮实施任务清单：

1. 在本机准备安全配置、管理员发放的按 IP 凭据、保留 CA 的 TLS 材料；完成离线配置检查。
2. 在维护窗口原子切换配置所有权、内部回环监听、全局门禁、同源前端与网关；关闭原有 LAN 直连端口。
3. 管理员仅核验 / 配置本项目相关入站端口与路由器映射，保留 SSH、无关服务和正常出站访问；向客户端通过可信渠道分发 CA 公钥证书。项目脚本不自动修改网络规则。
4. 完成真实网关验收和外网不可达实测后，才宣布可用；回滚时保持后端回环或停止 LAN 入口，不回滚成匿名全网监听。

现有 `scripts/4_start_backend.sh:wait_for_backend_ready` 仅需 HTTP 成功作为启动就绪信号，迁往本机最小 `/internal/healthz` 时保持原有探测时序；不得意外要求其后才启动的 SearxNG 等服务已经就绪。

## 9. 验收标准

测试分为纯策略测试、真实 ASGI HTTP / WS 测试和真实网关集成；仅测试字符串或 mock middleware 不足以证明网络边界。

| 类别 | 必须验证的行为 |
| --- | --- |
| 准入 | 白名单无需 Cookie 可用；登记的非白名单 IP 用正确 token 可用；未登记、错 token、过期、退出、IP 不匹配均不能新建业务请求 |
| IP 与代理 | 伪造 forwarded / client IP / gate key、重复头、畸形地址、IPv4-mapped、非 LAN、错误 Host 均按契约处理；白名单来源也不能用外部伪造头制造另一身份 |
| 旁路 | 从 LAN 不能直连 backend / Next / inference / ASR / OCR；直接 loopback 请求和旧 Next proxy 不能冒充已准入浏览器；路径编码 / 前缀逃逸不产生代理旁路 |
| 全路由保护 | 配置、健康、docs/schema、资源、chat、agent、Hub replay/status/delete、Stop、compact、Cycle、ASR 全覆盖；拒绝发生在 producer / timer / 工具等副作用之前 |
| Cookie / 来源 | 真实网关 Set-Cookie / Cookie 往返正确；Secure / HttpOnly / Strict / host-only 生效；写请求和 WS 的缺失 / null / 跨站 Origin 被拒绝，含白名单设备 |
| 限流 / 容量 | 登录体积、失败冷却、总 session / 每 IP / attempt map 上限有效；无凭据枚举、无有效会话随机驱逐、无 token 日志 |
| SSE / WS | SSE 不缓冲且 heartbeat 正常；ASR Upgrade 与持续录音正常；退出 / 到期在复核时限内关闭相关连接；WS 拒绝前不启动 ASR |
| 生命周期 | 认证关闭订阅不触发 Stop / delete / abort-all；已接收 producer 继续；重新登录可恢复；旧请求不自动重发；维护重启失效符合声明 |
| 两路由 | `/`、`/vision` × Chat、Agent 的 mounted 集成覆盖 bootstrap、pending accept、live/replay、恢复失败 / Retry、Stop、Clear、mode、pagehide / unmount |
| 媒体 / 限额 | Vision 正常请求在有效后端预算内可通过，超限被有界拒绝；无相机 Text / 无视觉能力 Vision 的既有能力约束仍有效 |
| prompt 不变量 | 相同逻辑请求经 SGLang / vLLM 的 canonical history / schema 不受准入影响；正常、Stop 后、compact 路径无身份字段或历史改写 |
| 配置 | 缺 Web 安全配置 / secret / TLS 时 Web 启动失败；独立组件不读取这些文件；各自非回环 override、backend 多 workers、TLS 冲突仍失败；普通 `/config` 不热变更安全快照 |
| TLS | 新增白名单和登录前后服务器 / CA 指纹不变；叶证书续签保留 CA，原客户端继续信任；CA 轮换只由明确管理动作触发 |
| 网络 | 在目标 LAN、其他来源及外网分别实测本项目端口；检查 IPv4 / IPv6、容器与实际 override；不改变 SSH、无关服务、正常出站搜索 / 抓取 / 下载 |
| 独立启动 | 隔离 fixture 中移除 security 路由、Web 私密文件、frontend 及无关可选配置，各组件合法回环监听仍通过并实际到达原启动命令；当前组件配置缺失 / 非回环则在 spawn 前拒绝 |
| 用户簿 | setup 首次准备并打印实际路径，重复保留用户/密钥/CA；推荐模式仅从簿构造内存哈希；编辑/删除重启生效；缺失/重复/非 LAN/宽松权限拒绝；旧 canonical 源显式兼容且不混合 |
| 密码登录 | 用户授权样例经启动时 PBKDF2 哈希后，从匹配来源 IP 可通过 `{id,password}` 登录；错误密码 / IP 拒绝，旧 token 兼容，双字段拒绝；event loop 保持响应且验证并发有界 |
| 前端边界 | 初始 401 不创造 producer / bookmark；真实 accepted 后 401 保留恢复；认证丢失暂停本地采集，重登录不自动重启，不产生 / 消耗 / 迁移 cleanup token |

涉及 SSE / recovery 的 fixtures 必须与 `backend/session_hub_runtime.py:SessionProducerPublisher.accept/publish/finish` 及真实 Chat / Agent producer 核对，不能把“认证断开连接”改成伪造历史终止事件。

## 10. 交付与修订状态

原实现的代码级验证覆盖独立组件预检、密码凭据、前端准入及临时 Nginx 等项目；独立审计随后确认媒体路径/预算、443、worker 等缺陷，原测试通过不代表这些问题已被覆盖。管理员流程已按易用性重设计改为单簿与一次 setup，并完成对应修复及代码验证；当前修订 §3.1 逐项记录结果。实际浏览器及 LAN/WAN 验收仍未完成，不能宣布目标部署可用。

用户指定的私有测试密码簿及 canonical 哈希记录已在修订代码验证后显式准备，实际密码仅位于被忽略的私有文件。真实 Web 服务、gate / CA / leaf 的准备与启动、客户端 CA 信任、匹配来源 IP 的浏览器 E2E 及 LAN / WAN 验收尚未执行，不能把临时网关集成测试视为实际部署完成。

若后续需要按自然人身份、多用户隔离、互联网访问、多 worker 或无需维护重启的凭据 / 策略更新，应单独扩展设计，不在本 MVP 中以额外隐式旁路实现。
