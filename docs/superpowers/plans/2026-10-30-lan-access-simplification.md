# LAN 安全易用性与缺陷修复 Implementation Plan

> For agentic workers: use superpowers:subagent-driven-development and test-driven-development. 不运行 git，不建 worktree，不写逐步小结。

**Goal:** 一次 setup、一份可编辑用户簿、重启生效；修复已确认访问与媒体预算缺陷。

**Architecture:** 复用现有 ASGI、TLS、PBKDF2、Nginx，简化管理员流程；password_book 为推荐唯一用户来源，canonical 显式兼容。

**Tech Stack:** 现有 Python/FastAPI/Pydantic、React/TypeScript、Nginx/OpenSSL，无新依赖。

**Spec:** `docs/superpowers/specs/2026-10-30-lan-access-simplification-design.md`。

## 1. 全局约束

主 agent 写 SPEC、计划及编号教程并负责整合；三个 coding worker 各自先复现后修复。不得修改真实私有账簿、运行真实初始化、重置 CA、部署实际服务或改网络。每组报告执行命令与真实结果。已有安全、prompt、后台 producer 与媒体生命周期契约有效。

## 2. 所有权与任务

### 2.1 A：管理员流程与凭据源

文件：`scripts/security_admin.py`、`backend/security/{config,policy,password_book}.py`、`config/config-security.yaml`；相关 config/admin/password/policy 测试。

- [x] 先测 setup 可发现路径、首次/重复安全、password_book 源缺失/无效拒绝、新 runtime 反映编辑/删除、旧 canonical 兼容。
- [x] 将簿 schema/校验抽到内聚共享模块，避免 config 与 CLI 循环依赖。
- [x] `load_credentials(config)` 按显式源加载并返回现有哈希字典；config 缺省 canonical，推荐 YAML password_book；运行时不写磁盘、不保留明文。
- [x] 实现 setup 一次准备与准确下一步输出；旧管理命令在簿模式明确指路，不默默修改不生效的存储。
- [x] 修复 443 public authority / origin 规范化，与 B 协调 renderer 消费规范值；测试 Host/Origin 强校验。

### 2.2 B：网关、请求体与实际进程参数

文件：`deploy/nginx/llm-access.conf.template`、`backend/security/deployment.py`、`backend/main.py`、`backend/vision/body_limit.py`；gateway/deployment/body-limit 测试。

- [x] 先复现真实 `/v1` 图片路径与 compact >1 MiB 失败、直接 UVICORN_WORKERS 漏检、图片处理应用层预算缺失。
- [x] 为明确六条业务路径设置有界代理预算；后端覆盖图片/compact，保留无关路径小预算。
- [x] stub 只接受真实路由，未知路径 404；将特殊预算与真实 API 路由表关联，避免同错。
- [x] 修复有效 worker 环境/参数检查，保持脚本和直接启动一致；消费 A 的规范化 authority。
- [x] 用现有临时官方 Nginx 执行真实 TLS/SSE/WS/媒体/compact 回归，不安装系统软件。

### 2.3 C：登录提示与迟到媒体回调

文件：`frontend/src/lib/access-security.ts`、`frontend/src/components/{CameraCapture,ImageUploader}.tsx` 及相关前端测试。

- [x] 先测 401/429/503/网络错误具有不同可操作文案，且无自动重试/凭据回显。
- [x] 复现 pending 手动拍照/上传跨失权→重登录；若成立，用局部代次/取消拒绝旧完成，保留既有媒体与 context 契约。
- [x] 跑共享准入与挂载路由回归、必要媒体测试、类型检查和构建验证。

### 2.4 追加：本机默认免登录

范围依据 SPEC §2.4；复用 A/B 两个 worker，不增加角色、监听入口或直接 backend 豁免，不重启真实服务。

- [x] A：`config.py` 加默认 true 的 `access.local_admin_bypass` 与中文注释；policy/session/middleware 在网关验证之后识别回环客户端或精确 ingress IPv4，保留所有远端门禁；先写 HTTP/WS、默认/关闭、伪造头拒绝回归再实现。
- [x] B：deployment/template 按开关允许回环来源，保留其他来源规则；gateway 测试把匿名旧 fixture 显式关闭本机免登录，新增默认本机无白名单准入及关闭后密码登录的真实 Nginx 回归。
- [x] 主 agent：教程说明统一 HTTPS 入口及本机规则；对照现场只读 status、验证合并测试；不声称已复现浏览器具体原因。

### 2.5 追加：无网关本机完整访问

SPEC §2.5 覆盖前一任务的网关前提；三个原 worker 继续串行/并行执行，不派新 agent，不重启真实服务。

- [x] A：runtime 新工厂参数 `from_config(config, *, local_frontend_port=None, local_backend_port=None, allow_local_only=False)`；本机路径严格 peer/Host/Origin/头验证；缺 Web 材料时可创建关闭网关授权的 local-only runtime；typed 配置错误仍拒绝；tests 先复现再实现。
- [x] B：backend 预检模式与实际 startup 传入有效端口并允许 local-only；gateway 保持完整 preflight；配置对外暴露的 backend 端口使用实际值；不增加监听范围，测试缺 Web 材料、本机开启/关闭和实际 CLI override。
- [x] C：Next proxy 传递本机 Host/Origin、不携带 gate key/身份头；本机 ASR 使用真实回环 backend WS 地址，LAN 仍同源 WSS；六条大请求路径限制一致；实际 proxy→ASGI 和 mounted route/voice 回归，无重试/状态重写。
- [x] 主 agent：更新编号教程，区分本机两脚本与可选 LAN 网关流程；验证合并套件与现场只读探针，明确需重启相关服务才能加载代码。

### 2.6 追加：安卓访问与帐号信息

依据 SPEC §2.6，复用三个原 worker，不操作实际服务/私有材料，不执行 git。

- [x] B：网关 HTTP-on-TLS-port 升级至固定 HTTPS authority，保留路径查询，真实 Nginx 验证 400→跳转、HTTPS/认证仍正常、Host 注入无开放跳转；仅 deployment/template/gateway tests。
- [x] B 追加：调查并复现非 root Nginx 在慢客户端下向不可写默认 proxy 目录落盘的问题；将响应临时目录显式绑定私有 runtime，验证大响应长度/hash 完整，不提高请求预算或修改系统目录。
- [x] A：调查现有图片 URL 链路；复用受保护配置白名单资产 API，为本地配置图片提供同源地址；负责 backend/main 资产小范围、web-ui-config.ts 及各自资产测试，不编辑设置组件或网关文件。
- [x] C：共享设置增加“帐号信息”，移走 AccessGate 浮动状态条，复用 store/logout；负责设置组件、AccessGate、设置 tab state 与挂载测试，覆盖两路由/模式及窄屏布局结构，类型检查和构建。
- [x] 主 agent：核对发现、合并后端/真实 Nginx/前端验证，更新编号教程和交付说明；区分代码修复与手机实测。

## 3. 主 agent 整合与教程

- [x] 将旧 SPEC 标记为被易用性修订覆盖，区分代码验证与部署验收。
- [x] 重写 `docs/lan-access-security.md` 为编号教程，实际用户簿路径放在显眼位置，不再推荐 import 流程。
- [x] 检查全部 worker 修改，执行合并 backend / 真实网关 / frontend 测试并核对结果。
- [x] 汇报可直接执行的最短流程与剩余目标设备验收；不将测试通过等同部署可用。

## 4. 验证结果

最终合并 backend/security/lifespan 套件 264 passed（含实际临时 Nginx 用例）；前端全量 95 个测试文件 1,144 passed，主 agent 复核 56 个准入/路由/媒体用例通过。类型检查与生产构建通过。真实客户端浏览器、CA 安装及 LAN/WAN 验收尚未执行；未修改真实私有账簿、证书、服务或网络。

本机独立入口追加验证：后端合并 367 passed；前端全量 1,153 passed、类型检查和构建通过；包含无 Nginx/无 Web 材料的生产 Next proxy→真实临时 ASGI。未重启真实服务，目标设备与外网验收未执行。

安卓访问追加验证：后端最终合并 415 passed（2 个上游弃用 warning，无 skip）；前端全量 1,166 passed，主 agent 复核 74 项通过，类型检查和生产构建通过。真实临时 Nginx 覆盖慢响应完整性，系统 Nginx 补充 2 项通过；现场只读确认 HTTP 已跳转 308。未由 agent 重启实际服务，手机最终显示与 LAN/WAN 外部可达性仍待实测。
