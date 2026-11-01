# LAN 审核必要修复实施计划

**SPEC:** `docs/superpowers/specs/2026-11-01-access-review-fixes-design.md`。
主 agent 负责判定、文档和合并验证，三个 implementer 按文件职责执行。先失败回归再最小修改；不派 auditor/reviewer，不执行 git、不改真实私有材料和服务，不写逐步骤日志。

## 1. 认证核心 worker

**范围：** `backend/security/{sessions,middleware,tls}.py`；对应 sessions/http/local/websocket/tls 等 Python 测试及其 helpers。`config.py` 的预算字段和 gateway 测试由任务 3 负责。

- [x] 回归并修复免登录原因、未知/已知/token 同成本与同并发容量、OpenSSL 超时受控降级。
- [x] 制造 ASGI 应用发送与失权重检并发，修复发送互斥及单次终结，保持真实 Hub producer 存活。
- [x] 跑认证、线程取消、SSE/WS 及本机边界回归，与任务 2 确认状态字段，任务 3 通知登录默认预算更新后同步 HTTP 超额用例。

## 2. 共享帐号 UI 与相机 worker

**范围：** `frontend/src/lib/access-security.ts`、`ConversationAccountPanel.tsx`、`CameraCapture.tsx`、必要的媒体 registry/hook 与对应前端测试。不得编辑预算 policy、web-ui-config 或后端。

- [x] 状态支持 allowlist_reason，准确展示免登录方式；旧响应用通用文案，失权清空。localhost HTTP 403 给 HTTPS 入口提示且不放宽权限。
- [x] 复现已挂载相机失权后旧 stream 残留，清空状态和拒绝旧异步结果；重登录后显式开始可重新申请流，旧 lease 不能释放新 entry。
- [x] 前端两路由 × 两模式和媒体挂载验证，执行全量前端测试、类型检查及 build:verify。

## 3. 图片与预算 worker

**范围：** `backend/main.py` 资产小范围、`backend/security/config.py` 登录预算字段、`config/config-security.yaml` 登录预算数值/说明；`frontend/src/lib/backend-proxy-policy.ts` 及其测试；资产、config、gateway、local proxy 等相关测试。不得编辑认证核心或任务 2 的组件/client。

- [x] 缺失/不合法资产文件引用不回传路径，保留公开静态和允许 URL，验证匿名/任意路径仍拒绝、配置不被修改。
- [x] 登录三层预算统一到默认 64 KiB（logout 不变），支持现有 4096 字符密码并保留超额拒绝，通知任务 1 更新 HTTP 超额测试。
- [x] 补 Next/Nginx 大预算路径一致性回归，保留与真实 FastAPI 路由的验证；跑真实 Nginx 及资产/预算相关测试。

## 4. 主 agent

- [x] 更新编号教程：免登录原因、HTTPS 入口诊断、登录预算及 SAN 精确配置含义；不把端口元数据当访问控制。
- [x] 检查三组结果、合并接口与相关完整验证，按 11 项反馈说明处理与不改理由，区分代码通过和实际部署。

## 5. 验证结果

已完成上述范围。Python 相关组合回归 498 项通过；最后补充的静态资源兼容与双向预算路由检查 33 项通过。前端全量 1212 项通过，类型检查与 `build:verify` 通过；真实临时 Nginx 网关测试最终 14 项通过。未重启实际服务，未进行用户设备或实际 LAN/WAN 验收。
