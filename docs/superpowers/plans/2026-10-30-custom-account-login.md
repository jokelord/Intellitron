# 自定义帐号名实施计划

**SPEC:** `docs/superpowers/specs/2026-10-30-custom-account-login-design.md`

**范围：** 明确帐号 ID 可自定义且唯一，沿用共享帐号校验、密码簿和认证体系；不改配置值、私有文件或实际服务，不运行 git，不派 auditor/reviewer。

## 1. 复用已有 worker 实施关联修改

**文件：** `backend/security/{accounts,password_book,config,sessions}.py`、`backend/api/auth.py`、`scripts/security_admin.py`、`config/config-security.yaml` 注释；共享前端 `AccessGate`、`ConversationAccountPanel`、`access-security.ts` 和对应后端/前端测试。

- [x] 先增加中文、标点、emoji、空格、已有各种字符串精确 ID 和不同来源登录的失败回归，重复精确 ID 的不同/相同密码均拒绝；保留网络/生命周期原断言。
- [x] 共享校验改为自定义字符串契约，去除固定格式标准化、迁移要求及提示；前端同步接受和显示自定义帐号，失败保留 ID/清空密码，兼容命令仍只做既有操作。
- [x] 更新已被覆盖的 已撤销的固定格式专属断言；运行相关完整后端套件、真实 Nginx、前端全量、类型检查及 build:verify；不改依赖源码。

## 2. 主 agent 文档与验收

- [x] 更新编号教程和旧 SPEC 覆盖关系，普通帐号示例与编辑簿后重启步骤。
- [x] 核对代码接口及实际测试结果，区分代码通过与真实浏览器验收。

最终结果：后端安全/资产/lifespan 套件 436 passed（含真实 Nginx 10 项），前端 99 文件共 1,179 passed，类型检查、生产构建及 Python 编译通过。主 agent 独立执行帐号、setup/preflight 和真实网关登录 49 项通过。用户实际私有簿、配置值和服务均未修改，设备实际登录须加载更新后的服务再验收。
