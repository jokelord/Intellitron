# 1. LAN 安全易用性重设计与缺陷修复

## 1.1 依据与范围

用户于 2026-10-30 要求重做难以维护的管理员流程，教程采用编号层级标题，并修复已核实缺陷。本文覆盖旧设计中密码簿、凭据准备及验收状态的对应条款；旧设计的单一 HTTPS 入口、全局准入、共享可信环境、N1/N2、SAN 与用户授权分离、prompt 和 producer 生命周期契约继续有效。此次直接执行用户授权，不重复审批，不运行 git。

后续[帐号登录与动态 IP 修订](2026-10-30-account-login-design.md)覆盖本文及旧设计中 ID 必须为来源 IP、凭据必须属于 LAN、Cookie 绑定 IP 的条款。日常用户簿维护和免登录白名单不变。

最新[自定义帐号修订](2026-10-30-custom-account-login-design.md)明确帐号为精确自定义字符串，不要求固定编码；同一 ID 仅一条凭据，日常只维护现有用户簿。

## 1.2 管理员体验

LAN 访问准备只保留一个命令（本机独立访问无需执行）：`.sglang/bin/python scripts/security_admin.py setup`。它创建缺失的私有用户簿、网关键、本地 CA 与服务器证书，保留既有用户、密钥和 CA；重复执行不轮换、不覆盖有效材料。无效或部分材料明确报错并给出对应实际路径与处理动作，不能通过覆盖来隐藏错误。它不启动服务、不安装软件、不改网络、不自动修改权限。

命令必须打印实际解析后的用户簿、CA 公钥证书位置和浏览器 URL，以及下一步操作。初始化已有簿也打印路径，缺文件错误说明实际路径。教程不得让用户执行占位路径，不要求 import、手动维护 canonical 哈希或顺序执行四个准备子命令。

## 1.3 唯一用户簿

推荐配置使用 `security.access.credential_source: password_book`，用户只编辑 `data/security/password-book.local.yaml`，格式为 `users: [{id: '<IPv4>', password: '<用户填写>'}]`；长随机 token 也可作为 password 字段值。精确 IP 免登录仍由安全 YAML 的 bypass_ips 单独控制。

启用 LAN 授权快照时，backend 启动读取私有簿，复用严格 schema / IP / LAN / 私有文件校验，将每个密码转换为内存 PBKDF2 哈希后作为固定快照使用；不保存另一份派生用户列表，不保留明文在 runtime。密码簿缺失或无效时 LAN 授权失败关闭，本机独立访问按 §2.5 执行。修改、添加、删除行后受控重启 backend 生效；删除行即撤销该密码身份（若该 IP 同时在 bypass_ips，仍须删除其免登录资格）。现有登录、限流、有界 KDF、Cookie 与连接复核继续复用。

旧 `canonical` 凭据源仅为已有集成兼容，配置缺省保持该语义；仓库推荐 YAML 显式选择 password_book。两种源绝不隐式合并或 fallback。旧 import / issue / revoke 命令在 password_book 模式不得显示虚假的生效提示，应引导编辑实际用户簿。私有簿权限 0600、目录 0700，排除版本管理；日志、API、模型与跟踪文档不得包含实际密码。既有 canonical 文件保留，不擅自删除；它在推荐模式不参与授权。

# 2. 确认缺陷与修复边界

## 2.1 网关预算与测试

大请求预算仅赋予真实的 `/v1/chat/completions`、`/v1/agent/chat`、`/v1/responses`、`/v1/process-image`、`/v1/process-image-binary` 和 `/v1/compact/run`。保留登录 4 KiB 和无关 API 的较小额度。compact 与两种图片处理接口同时具有 backend 应用层有界请求体校验，multipart 在解析前限制，不能仅在 UploadFile.read 后判断。

网关测试使用真实 URL、真实 Nginx；stub 对未知路径返回 404。增加路由表关联检查，防止测试与模板共同使用不存在的 URL。超过 1 MiB 且在预算内的正常业务请求通过，越界拒绝，不存在的旧图片路径不再获得特殊额度。

## 2.2 配置边界

规范化 HTTPS 默认端口：443 的 Host/Origin 与正常浏览器一致，不强制 :443；非默认端口仍精确验证。配置、网关与应用共用该语义，不降低 Origin 校验。

直接 Uvicorn 启动必须校验实际 workers，包括 UVICORN_WORKERS、WEB_CONCURRENCY 与显式参数的有效优先级；backend 实际只允许一个 worker，不增加多进程状态存储。

## 2.3 前端

登录按 HTTP 401、429、503 与网络错误给出可操作提示，不暴露账户存在性、不自动重试。手动拍照/上传跨失权与重登录的迟到回调已由挂载测试确认，使用局部失效代次拒绝旧完成，不改变 Stop、Clear、Abort、cleanup token 或 canonical history。

## 2.4 本机默认免登录（用户追加要求）

用户明确要求 localhost 默认视为管理员，即直接使用现有完整能力，不新增 admin 角色或权限层级。`access.local_admin_bypass` 默认 true：经合法网关验证的客户端来源若是回环 IPv4 或当前配置的服务器 `network.ingress_ipv4`，直接按免登录准入；其他 LAN 客户端继续使用精确白名单/密码。可显式设 false 关闭此默认行为。只识别上述明确地址，不枚举所有宿主接口、不把其他 LAN 地址当本机。

该规则只能在真实 peer、内部 gate key、单值客户端 IP、Host/Origin 检查之后生效。所有代理到 backend 的 TCP peer 均为回环，因此绝不能凭 backend peer 是回环就授予业务访问权限。直接 backend、旧 Next proxy、缺失/伪造网关键及外部自报转发头继续拒绝。Nginx 仅在启用该规则时允许回环客户端来源，不增加网关监听地址或 localhost SAN。本节描述经网关的服务器自身来源，独立 localhost:3000 入口按 §2.5 执行。

本次只读实测：从 Jetson 到现有 HTTPS 网关的 `/auth/status` 返回 client_ip=192.168.1.88、authenticated=true、method=allowlist，现有显式白名单已生效；随后用户确认访问 localhost:3000；现场只读请求复现其 /api/backend/auth/status 返回 403 gateway_rejected，说明旧 Next 通道被拒绝，见 §2.5 的独立本机修订。运行中快照需重启加载；不得自动重启现有任务。

## 2.5 无 Nginx 的本机独立入口（覆盖 §2.4 的网关前提）

用户随后确认实际使用 `http://localhost:3000/vision`，并明确要求没有安装 Nginx、没有启动 gateway 时本机仍完整可用。因此不做跳转。支持两种同时存在的访问通道：本机 HTTP Next 页面 + 回环 backend；其他 LAN 浏览器经 Nginx HTTPS 门禁。

启用默认 local_admin_bypass 时，backend 允许经过严格验证的本机直接访问：真实 ASGI peer 必须为 IPv4 回环，Host 必须是明确的 localhost/127.0.0.1/[::1] 与实际 frontend/backend 端口组合，不得接受域名别名或任意端口；携带网关身份/forwarded 头的请求不能进入此分支。任何带 Origin 的本机请求须匹配实际本机前端 HTTP Origin，写操作和 WS 必须携带匹配 Origin。来自 LAN peer、恶意 Host/Origin、重复头或伪造转发头不能获得本机身份。普通网关路径继续执行原完整验证。

Next 的本机 HTTP/SSE proxy 只保留浏览器 Host/Origin 与业务所需头，不读取 gate key，不伪造客户端 IP，不变成第二个 LAN 入口。Next 与 backend 继续回环监听。直接 backend 回环调用按同样 Host/Origin 规则作为本机管理员能力；这属于用户明确追加的本机信任边界，不增加权限角色。

本机 ASR 从已准入 `/config` 的实际 backend 端口构造 `ws://127.0.0.1:<port>/v1/asr/stream`，WebSocket 校验真实回环 peer 与本机页面 Origin；不依赖 Next 的 HTTP proxy 提供 WS Upgrade。LAN 页面仍使用同源 `wss://<gateway>/api/backend/...`，外部 WS override 仍拒绝。仅严格本机页面可选本机 WS 路径。

本机 startup 不以用户簿、gate secret 或 TLS 材料为前提：安全配置和回环/单 worker 约束仍必须合法；Web 材料未就绪时创建明确的 local-only runtime，只有本机分支可用，所有 gateway 请求拒绝，不自动生成私密文件。完整 Web 材料校验成功后才启用固定的 LAN 网关认证快照；gateway 启动仍要求完整 preflight。关闭 local_admin_bypass 后不得使用本机例外，也不得因缺材料而匿名降级。

验证必须覆盖无 Nginx/无 Web 材料的实际本机 proxy→ASGI status/config/业务/SSE、本机 WS、Text/Vision × Chat/Agent 装配，以及仍拒绝 LAN peer/Origin 冒用、代理头冒用；不改 producer、prompt、Stop/Clear 或媒体生命周期契约。

## 2.6 安卓访问、图片与帐号信息（用户追加要求）

用户报告 Android Chrome 在地址栏省略协议访问 8443 出现 400、头像/欢迎图不显示、窄窗口登录状态条覆盖按钮。只读现场测得 HTTP→8443 确实为 400，HTTPS 页面正常；当前两个 public 图片地址返回 200，尚未复现手机具体图片失败原因，不能据此宣称已定位手机根因。

网关对误发到 TLS 端口的 HTTP 请求返回固定可信入口的 HTTPS 跳转，保留 path/query，不增加 HTTP 80 监听，不从未验证的 Host 构造跳转目标，不改变 HTTPS 认证、Origin、LAN 和请求体规则。测试须经真实 Nginx，不用字符串断言代替。

头像和 vision_welcome 配置继续支持既有图片位置；明确本地文件通过现有配置白名单资产 registry 和同源 `/api/backend/v1/webui/assets/<id>` 提供，前端不得把服务器文件系统路径直接作为移动端 URL，不把 backend 端口或 localhost 地址暴露为 LAN 图片地址。可复用既有 helper，保持静态 public URL、外部 URL、data/blob 的既有语义。配置未列出的任意文件不因修复而变成可下载资源，现有准入与 Cookie 校验继续覆盖资产 API。验证 filesystem/public/已有 API URL、Text/Vision 共用头像与欢迎图，以及本机和网关路径；无证据时明确手机实测待确认。

用户进一步说明手机直接访问 PNG 只显示约 1/6。服务器快速下载完整匹配磁盘（PNG 1,481,051 bytes，JPEG 201,038 bytes）；当前非 root Nginx 的发行版默认 proxy 临时目录 `/var/lib/nginx/proxy` 不可写，但尚无手机连接的对应错误日志。请求体预算不限制下载响应。须补慢响应/缓冲落盘回归；生成配置明确使用受控 runtime 内可写的代理响应临时目录，避免依赖发行版系统目录权限，不扩大上传限额、不修改系统目录或运行用户。

移除 AccessGate 页眉固定状态条；在两路由共用设置对话框增加名称严格为“帐号信息”的标签页，显示观察 IP、准入状态/方式、已有必要到期信息及密码登录者的退出操作。白名单/本机免登录者说明其准入方式，不提供误导性的退出按钮。仍由现有共享 store 与 AccessGate 管理 status 轮询、登录锁与保留挂载，不复制认证逻辑。帐号页操作不保存/重置模型参数、不清理历史、不 Stop producer、不自动重发；窄屏三标签可访问且不覆盖页眉按钮。不显示密码、token、Cookie、白名单列表或私密路径。

# 3. 教程与验收

教程采用 `1 / 1.1 / 2 / 2.1` 层级标题，按配置地址、一次 setup、编辑已打印的簿、安装客户端 CA 信任、启动服务、日常维护排列。给出仓库相对实际文件路径，不复制不可执行的 /protected 示例。明确管理员免登录白名单与密码 ID 区别。

验证至少包含 setup 首次/重复执行与材料不变、严格簿校验、运行时只读与无 canonical 依赖、编辑/删除后新 runtime 授权变化、旧源兼容、真实网关正确媒体/compact URL、后端预算、443、workers、前端错误提示。代码测试完成、真实浏览器验收、实际 LAN/WAN 可达性是三个不同状态；未做者不得宣称完成。

## 3.1 分项验收状态（2026-10-30）

| 项目 | 结果与范围 |
| --- | --- |
| 一次 setup、路径输出、重复保留材料、无效材料拒绝 | 临时目录测试通过；没有执行真实材料初始化 |
| 单用户簿、编辑/删除重启语义、内存哈希与旧源兼容 | 自动化测试通过；推荐源不创建 canonical 文件 |
| 正确图片/compact URL、未知路径、预算、TLS/SSE/WS | 真实临时 Nginx 测试通过；特殊预算路径关联真实 FastAPI 路由 |
| 443 规范化、有效 workers、应用层 JSON/multipart 限制 | 合并测试通过 |
| 登录提示与失权后迟到手动媒体回调 | 挂载组件回归通过；前端全量 1,144 项、类型检查、构建通过 |
| 合并后端验证 | 264 passed；2 个上游弃用 warning；无 skip |
| 实际浏览器、客户端 CA 信任、目标 IP 登录 | 尚未执行 |
| 实际 LAN/WAN/IPv6、路由器与防火墙状态 | 尚未执行，不能宣布部署可用 |

## 3.2 本机独立访问追加验收（2026-10-30）

| 项目 | 已执行结果 |
| --- | --- |
| 现场原因 | localhost:3000 的旧运行版本 auth/status 返回 403；同机 HTTPS 网关返回 allowlist；已确认旧本机 proxy 被网关门禁拒绝 |
| 无 Web 材料的本机 HTTP/SSE/WS、严格 Host/Origin/peer、LAN 仍拒绝 | 后端回归通过；不生成材料、不新增公开监听 |
| Backend 实际启动与端口 | 临时启动 fixture 与真实 runtime factory 验证通过，单 worker 和回环约束保留 |
| 生产 Next proxy→真实临时 Uvicorn | 无 Nginx、无 Web 文件的 status/config/业务/SSE、媒体预算回归通过 |
| Text/Vision × Chat/Agent 与语音 | 挂载回归通过；本机 WS 使用已准入实际 backend 端口 |
| 最终后端合并验证 | 367 passed，2 个上游弃用 warning，无 skip |
| 最终前端验证 | 全量 96 文件、1,153 passed；类型检查及生产构建通过 |
| 用户当前进程与设备验收 | 未重启或部署用户服务；需重启 backend/frontend 后由真实浏览器验收；LAN/WAN 外部可达性仍未实测 |

## 3.3 安卓访问与帐号信息追加验收（2026-10-30）

| 项目 | 已执行结果 |
| --- | --- |
| HTTP 误发 TLS 端口 | 真实临时 Nginx 验证固定 HTTPS 308、路径/查询保留及 Host 注入；用户更新网关后，现场只读请求也确认 308 |
| 配置图片同源交付 | 配置白名单、返回完整文件、当前配置撤销、未知/任意路径拒绝、匿名拒绝及本机独立访问回归通过；不修改源配置图片字段 |
| 大图片慢响应 | 真实 Nginx 复现默认临时目录不可写导致截断；修复后 1,572,872 bytes 长度及 SHA-256 完整，日志证明确实落盘至 0700 私有目录；系统 Nginx 补充 2 项通过 |
| 帐号信息与生命周期 | 两公开路由、Chat/Agent 挂载回归通过；移除浮动条、标签切换保留未保存参数、退出防重复且不清理历史/停止任务 |
| 最终合并验证 | 后端 415 passed，2 个上游弃用 warning，无 skip；前端全量 1,166 passed，主 agent 复核 74 项通过，类型检查及生产构建通过 |
| 手机与部署验收 | 手机特定截断根因尚未由对应连接日志确认；需加载更新后的 backend/frontend/gateway 后实测显示。agent 未重启实际服务，未修改真实私有材料；LAN/WAN 外部可达性仍未实测 |
