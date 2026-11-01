# 1. 目的与方案

服务器更换无线网络后，入口 IP 被重复填写在 Host、Origin、SAN 中，容易遗漏。用户授权简化配置并要求健壮，沿用此前连续执行的要求；本轮不重复等待实现确认。

采用“显式入口 + 可省略的派生身份”：仅在字段缺失时推导，内部配置始终保持完整且经过验证。与“新增第二套 public_url 配置”相比，此方案兼容现有 ingress 字段且无需双来源；与“自动选择网卡并猜网段”相比，此方案不误选 Docker/VPN 网卡，不静默扩大准入范围。保留高级显式配置以支持 DNS、多个访问身份和已有证书。

# 2. 配置契约

## 2.1 Host 与 Origin

`network.ingress_ipv4`、`ingress_port` 与 `allowed_lan_cidrs` 的现有含义、默认端口及严格校验不变。

- 缺少 `network.allowed_hosts`：生成唯一入口 authority，443 省略端口，其余端口显式保留。
- 缺少 `network.allowed_origins`：根据最终 allowed_hosts 逐项生成精确 HTTPS origin。
- 显式列表保持旧语义：不能为空、重复、端口错误、缺入口或与 Origin 不一致；null 和错误类型不得触发默认。
- 显式 Host 可带 DNS 别名，自动 Origin 必须覆盖全部显式 Host；显式 Origin 不能反向新增 Host。
- 保持最大 32 项、规范化规则、拒绝不可信 Host/Origin/公网入口等边界，不接受通配符。

## 2.2 TLS

仅在 security.tls 缺少 `subject_alt_names` 时，从最终 allowed_hosts 的 hostname 按首次出现顺序去重推导。显式 SAN 保留原值并严格覆盖访问身份，证书实际 SAN 与最终配置仍须完全一致。TLS 子模型单独构造时没有 network 上下文，不凭空猜 SAN。

推导只生成配置，不读写证书、不联网、不探测网卡。现有 CA 与 server leaf 不自动覆盖。新入口未被已有证书支持时，启动的 SAN 不匹配错误须明确提示管理员执行 `scripts/security_admin.py renew-server` 并重启 gateway，保留 CA，不自动轮换信任。仓库当前显式 SAN 的两项保持不变，避免无意收窄已有证书身份。

## 2.3 安全与兼容

加载 YAML、直接 SecurityConfig/NetworkConfig 验证、model_dump 后重新验证须一致、幂等且不修改输入。派生值最终为原有 tuple 字段，下游 gateway、middleware、policy 和 TLS 不维护第二份默认逻辑。错误输入产生受控 ValidationError/ValueError。

本轮不猜 CIDR、不增加默认网段、不修改真实私有文件、CA、密码簿或服务，不自动改变当前 ingress、LAN 及 bypass 配置值，不执行 git。localhost 默认管理员及登录/帐号能力不变。

# 3. 用户流程与文档

推荐 YAML 移除重复 Host/Origin 行，用中文注释说明可选高级覆盖项、缺失与显式空值的区别。保留当前显式 SAN 和所有无关参数值。教程按编号说明：同一批准网段内改 IP 通常只改 ingress；切换新网段必须明确批准新 CIDR；现有绕过 IP 不得自动改号或跨网段迁移；新证书身份显式续签，不轮换 CA。旧显式 Host/Origin 配置仍有效，但需同步编辑或删除以启用推导。

# 4. 验证

回归省略组合、显式兼容、null/空/错误类型、443/非443、DNS 别名、大小界限、不合法来源、输入不变和重复验证。通过仅切换 ingress 且处于已允许网段的用例，证明 Host/Origin/SAN 随之推导，旧地址不再被授权。真实临时 OpenSSL/Nginx 验证派生配置的渲染、Host/Origin 拒绝与证书身份变化需续签，CA 保持不变。实际设备、服务重启及 LAN/WAN 仍单独验收。

## 4.1 本轮状态

代码已实现，推荐 YAML 的重复 Host/Origin 已移除，其他现有值保留。完整安全测试 491 项通过（含真实临时 Nginx）；最后的 TLS 诊断修改经 12 项 TLS/网络专项验证通过。存在一项既有 Starlette/anyio 弃用告警。测试组重叠，不合计为独立总数。实际服务和设备未重启或验收。
