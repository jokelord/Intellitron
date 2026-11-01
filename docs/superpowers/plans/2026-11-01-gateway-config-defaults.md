# 网关配置默认推导实施计划

**Goal:** 减少入口 IP 的重复填写，保持严格的网络、TLS 与高级显式配置边界。
**Architecture:** 在既有 Pydantic 配置层统一填充缺失的身份列表，下游只消费完整配置。
**Tech Stack:** Python/Pydantic、PyYAML、OpenSSL、Nginx。
**Spec:** `docs/superpowers/specs/2026-11-01-gateway-config-defaults-design.md`。

## 1. 全局约束

主 agent 写文档并独立核验，复用两个既有 implementer；不派 reviewer/auditor，不执行 git，不修改真实私有材料、服务、依赖或网络。保持现有 YAML 的入口、网段、bypass、SAN 数值；仅删除冗余 Host/Origin 并更新中文说明。

## 2. 配置实现 worker

**Files:** `backend/security/config.py`、配置回归测试；`backend/security/tls.py` 与 TLS 测试仅补充 SAN 变更后的显式续签诊断。
**Interface:** NetworkConfig/SecurityConfig 最终 allowed_hosts、allowed_origins、subject_alt_names 仍为验证后的 tuple，无下游 API 变化。

- [x] 先写失败测试：缺失推导组合、443、DNS、显式覆盖、null/空/坏类型、边界、不变输入/幂等。
- [x] 仅缺失时推导，沿用既有 authority 规范化和最终严格验证，不复制下游逻辑。
- [x] SAN 不匹配错误提示显式续签及重启，保持 CA、不自动处理；用回归验证诊断内容。
- [x] 运行配置与既有 auth/local/deployment 回归，报告改动和证据。

## 3. 网关集成 worker

**Files:** `config/config-security.yaml`、相关 deployment/TLS/gateway 测试或新 `tests/test_access_security_network_defaults.py`；不编辑配置模型和 worker 1 的测试文件。
**Consumes:** 任务 2 的可省略字段契约。实现前可先编写失败集成测试。

- [x] 推荐 YAML 删除 Host/Origin 重复字段，所有参数保留中文说明，原有配置值不变；SAN 保持原显式值。
- [x] 用简化配置覆盖实际 load→render、Host/Origin 准入与拒绝，证明批准网段内切换入口会同步派生三个列表且旧地址不再授权。
- [x] 用临时 OpenSSL/Nginx 证明派生 TLS 可用、身份变化拒旧证书、显式续签保留 CA；不触碰真实材料。

## 4. 主 agent

- [x] 更新编号教程的最小配置、兼容迁移、网络切换与续签步骤，说明为什么 CIDR 仍显式。
- [x] 核对实现和无关值未变，跑所有 access security 测试及必要静态检查，区分测试与实际部署。

## 5. 验证结果

安全相关完整回归 491 项通过，包含真实临时 Nginx；最后仅补充 SAN 诊断文案及测试后，TLS/网络推导专项 12 项通过。配置 Python 编译通过；使用实际仓库元数据验证原 IP/CIDR/bypass/SAN 值未变，新网段不会被自动批准。未重启实际服务，未进行实际设备与 LAN/WAN 验收。
