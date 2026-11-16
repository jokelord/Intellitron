# 通用 MCP 与 REA 接入 — MVP Specification

日期：2026-11-01  
状态：用户已于 2026-11-02 授权实施；验收仍以实际测试结果为准。  
适用范围：本仓库 FastAPI / smolagents Agent harness，以及共享 Text / Vision 设置与请求链路。

## 1. 目标与已确认的产品决策

让本仓库成为可用的通用 **stdio MCP tools host**：管理员通过现有 YAML 登记服务器，用户在设置中选择服务器，Agent 能正确发现、调用并保留工具结果。以 REA 为真实验收对象，而不是为 REA 单独编写一条特殊执行路径。

用户已确认：

1. 继续使用 `config/config-agent-operation.yaml` 的 **`mcp.servers`**，不增加单数 `mcp.server` 别名。
2. 设置中按 **MCP 服务器** 选择，manager/basic 分开配置；选中 REA 即选择它公布的全部工具。
3. MVP 使用 **完整披露已选服务器工具**；本轮不实现工具搜索。未选择服务器的工具不进入该 profile 的提示词、模型 tools 或可执行集合。
4. 新上下文在后端接纳时冻结配置；普通发送、Stop、恢复、profile 切换不改变冻结选择。
5. 移除某个配置条目只需注释该条目的全部 YAML 行并重启后端；不要求删除浏览器缓存或修改另一份安装清单。

这里的“完整”指完整使用该服务器此次 `tools/list` **实际公布**的 name、description、inputSchema，而不是恢复服务器自己通过配置省略的定义。

### 1.1 MVP 完成标准

- 任意满足第 3 节边界的 stdio MCP server 可通过同一配置和适配链路接入。
- 已选 REA 可完成 `binary_session → open_binary → 查询 → 后续查询`，同一上下文的目标与 Evidence 状态延续。
- 两个普通上下文、manager 与 child、两个 child 的 MCP 分析状态互不共享。
- 错误不会伪装为成功；Stop、超时、删除和 shutdown 均有明确的资源归属和有界清理。
- 选中与未选中、Text/Vision、Chat/Agent、native/legacy、SGLang/vLLM 均有对应验证。

## 2. 现状及本设计取代的行为

| 现状 | MVP 要求 |
|---|---|
| `_get_tools()` 在 profile 构建中直接创建 `MCPClient` | profile 构建只投影冻结目录，不做连接 I/O |
| 当前环境缺少 `mcpadapt`，stdio 生产入口报错 | 直接使用已声明的 Python MCP SDK；本功能不依赖 `mcpadapt` |
| `url` 被解析但未使用；空 args 条目被跳过 | 不支持的 transport 明确报配置错误；合法空 args 必须支持 |
| basic 自动保留所有动态非业务工具 | 仅暴露对应 profile 明确选择的 MCP 服务器 |
| manager 无法选择 MCP | 增加独立 MCP 服务器选择，保留 mandatory dispatch |
| 客户端缺少 session owner 和显式释放 | 每个 Agent context / server 一条独立受管理连接 |
| 上游适配可能丢失 required、isError 和多块内容 | 使用仓库适配器，保留原始 schema 和类型化结果 |
| 检索预算遇到未来 MCP schema 时保守跳过 | 使用冻结 schema 计算真实预算，不启动 MCP 进程 |

实现入口依据当前符号定位，不以本次调研行号为长期锚点：

- 配置：`backend/config.py` 的 MCP dataclasses 与 `_parse_mcp_config()`。
- 选择/准入：`backend/agent/tool_configuration.py`，`AgentRunner.stage_agent_request_admission()` 和 session capability。
- 工具/模型：`_build_profile_agent()`、`process_tool_calls()`、`local_llm_model._tool_json_schema()`。
- 生命周期：`abort_session()`、`_release_session_resources()`、应用 `lifespan()`、`ProcessSupervisor`。
- 前端：共享 `AgentAdvancedSettingsPanel`、`ConversationSettingsDialog` 和 `agent-tool-configuration.ts`。

原有业务工具仍使用固定业务 catalog / prompt modules；MCP 不加入 `BUSINESS_TOOL_NAMES`，也不需要为每个外部工具手写 YAML prompt module。

## 3. 范围边界

### 3.1 纳入 MVP

- stdio、initialize、分页 tools/list、普通 tools/call、协议错误、取消通知和连接清理。
- JSON object 输入、自包含 JSON Schema、文本与 structuredContent 输出；文本型 embedded resource 和 resource link 元数据。
- 同一服务器全部工具的选择与完整披露；服务器级可用性、工具数量和错误原因。
- 可复用的进程监督、受控环境、上下文绑定、请求登记与 schema 冻结。

### 3.2 本轮不做

- Streamable HTTP、旧 SSE、OAuth、远程服务器管理和 Web 安装/卸载市场。
- 模型侧 tool search、embedding、动态逐轮增删 tools、code mode 和代码执行沙箱。
- 单个 MCP 工具的勾选、跨上下文共享连接、连接池、自动重连或进程重启后的 REA 状态恢复。
- MCP prompts/resources 的主动查询、sampling、elicitation、roots 授权、任务型异步执行。
- MCP 图片/音频直接接入模型媒体链路、通用 screenshot omission、自动读取 resource link。
- Windows/macOS host 的进程监督；本 MVP 的受支持 host 为本项目现有 Linux ARM64/x86-64 环境。
- 自动安装 Ghidra/JDK、为其他客户端运行 `rea setup`、改动依赖包源码。
- Answer-now 的重命名、重构或新功能；现有冻结接口保持原有行为。

因此，MVP 的“通用 MCP”不是声称支持 MCP 的每种 transport、内容和可选能力。必须在文档和配置错误中明示这一边界。

## 4. 渐进式披露的调研与选型

业内已有可采用的方案，不是“没有办法”：

| 方案 | 如何减少上下文 | 本仓库的取舍 |
|---|---|---|
| Tool search / deferred loading | 初始只有搜索入口，命中后再提供定义 | 需实现检索、授权、调用映射，并处理 tools 变化与本地模板缓存；后续版本考虑 |
| 固定 search / inspect / call 代理 | tools 数组固定，具体定义作为新增 observation 披露 | 与本仓库 append-only 历史较匹配，但还需设计搜索质量、调用契约和 schema 验证；MVP 不做 |
| Code mode / 文件化工具接口 | 按需读定义，在执行环境组合调用 | 引入执行环境与权限面，超过本次 MVP |
| 按服务器选择后完整披露 | 不发送未选服务器的目录，已选服务器完整发送 | 本次采用，行为直观，便于验证 schema 保真和缓存稳定性 |

参考：[MCP client best practices](https://modelcontextprotocol.io/docs/develop/clients/client-best-practices)、[Anthropic advanced tool use](https://www.anthropic.com/research/advanced-tool-use)、[code execution with MCP](https://www.anthropic.com/engineering/code-execution-with-mcp)。上述文档中的产品能力不等于 SGLang/vLLM 已提供同等功能。

本次完整披露的约束：

- 不静默截短 description、参数定义或选中工具数量，不按模型临时任务猜测子集。
- 工具数量可显示于设置；模型上下文不够时通过现有预算/超限错误报告，不自动减掉工具或历史。
- 不把“设置面板只显示一行 REA”误称为模型侧渐进披露。
- REA 可以在服务器启动环境中选择它原生支持的 schema profile；host 完整使用该 profile 实际公布的定义，不自行改写成另一个语义。

## 5. YAML 配置契约

### 5.1 示例

```yaml
mcp:
  servers:
    - name: rea
      command: /opt/llm-mcp/node/bin/node
      args:
        - /opt/llm-mcp/rea/node_modules/rea-agents/scripts/rea.mjs
        - mcp
      # 缺省使用 agent.work_dir；相对路径以项目根解析，不随后端 CWD 漂移。
      # cwd: ./.agent_workdir
      env:
        REA_MCP_INPUT_SCHEMA_PROFILE: compact
        REA_MCP_OUTPUT_SCHEMA_PROFILE: full
        # 仅在需要 Ghidra 时提供实际存在的安装：
        # GHIDRA_INSTALL_DIR: /opt/ghidra
        # JAVA_HOME: /opt/jdk
      startup_timeout_seconds: 30
      tool_timeout_seconds: 450
      cancel_grace_seconds: 5
      shutdown_timeout_seconds: 10
      max_message_bytes: 16777216
      max_catalog_bytes: 33554432
      max_stderr_bytes: 1048576
```

示例路径是部署占位值，不能原样作为已安装证明。正常登记也允许 `command: uvx` 等程序和 `args: []`。

无服务器时使用 `servers: []`。为方便只注释条目，MVP 同时将缺失 `mcp`、`mcp: null`、缺失 `servers` 和 `servers: null` 规范化为空列表；其他错误类型拒绝。没有额外 `enabled` 字段。

### 5.2 验证与默认值

- `name` 必填，匹配 `^[a-z][a-z0-9_-]{0,31}$`，同一列表中唯一且区分大小写，不静默清洗或重命名。
- `command` 必填非空字符串；`args` 为字符串列表，缺省为空；拒绝 NUL。不以 args 非空作为是否启用的条件。
- `env` 缺省 `{}`，键和值均为字符串；禁止 shell 展开、`${...}` 求值和命令替换。
- `cwd` 省略时来自冻结的 `agent.work_dir`；显式值支持配置加载时的 `~` 和项目根相对解析，必须存在且为目录。
- 时间参数必须为有限正数，默认分别为 30、450、5、10 秒；字节限制为正整数，默认取示例值。
- `url` 非空或显式非 `stdio` transport 返回带配置字段路径的错误，禁止继续静默忽略。
- 单数 `server`、未知字段、重复 name、非法类型属于配置错误；在启动任何 MCP 进程之前拒绝。
- `shutdown_timeout_seconds` 不得小于进程 termination grace；清理总流程受现有 session disposal deadline 约束，多个连接并行关闭，不能按服务器数累加无界等待。

MCP 的启动/调用超时独立于 `exec_command` 的普通命令时限。长驻 MCP 进程不因存活超过 `tool_timeout_seconds` 而被杀；该值只约束一次调用的总等待，包含首次连接和验证。

### 5.3 注释与重启

MVP 不做配置热加载。注释配置条目后重启后端，该服务器不再被发现或显示为可选择；旧浏览器选择作为未知 ID 被提示并从未来候选中剔除。不存在必须同步维护的 YAML MCP 默认选择列表；MCP 新安装默认都不选中。

## 6. 架构与责任划分

```mermaid
flowchart TD
  YAML[agent-operation YAML] --> Config[验证后的 MCP 配置]
  Config --> Discovery[启动期临时发现连接]
  Discovery --> Catalog[进程内不可变目录]
  Catalog --> Settings[设置中的服务器列表]
  Settings --> Admission[普通 Agent 准入与配置冻结]
  Admission --> Capability[会话绑定 MCP 权限快照]
  Catalog --> Profile[profile 工具投影]
  Capability --> Profile
  Profile --> LLM[完整的已选工具定义]
  LLM --> Calls[统一工具执行与调用登记]
  Calls --> Runtime[上下文独占 MCP 连接]
  Runtime --> Supervisor[受控环境与进程监督]
  Runtime --> Results[类型化结果和 canonical memory]
```

建议按责任形成 `backend/mcp/` 包，包含配置/目录、stdio transport、连接运行时、工具投影四个模块；可根据最终代码量合并相邻职责，不按每个 dataclass 拆文件。

- `MCPServerCatalog`：只读 server/tool 定义与 revision，不携带活连接或权限。
- `MCPRuntime`：应用持有的单一运行时；管理发现任务、session/server 连接与调用 registry。
- `MCPConnection`：严格归属一个具体 session 对象及一个 server；包含 generation、owner task、SDK session、监督进程与关闭状态。
- `MCPToolProxy`：profile 私有的新 wrapper，只引用不可变工具定义和已绑定权限；不得跨 session 共享可变注入字段。
- `AgentToolCatalog`：组合既有 `BusinessToolCatalog` 与 MCP catalog，负责 v2 候选和快照；业务工具的 prompt 生成器仍只理解业务工具。

实现时固定以下跨模块接口，内部 helper 可自行组织：

```text
MCPRuntime.start() -> MCPServerCatalog
MCPRuntime.invoke(binding: MCPInvocationBinding, original_name: str,
                  arguments: dict) -> MCPToolInvocationResult
MCPRuntime.cancel_scopes(session_identity, run_scope_ids) -> CancellationReceipt
MCPRuntime.close_context(session_identity, deadline) -> CleanupReceipt
MCPRuntime.shutdown(deadline) -> CleanupReceipt
```

`MCPInvocationBinding` 至少含 exact session identity、profile、run scope、Agent call ID、冻结 grant/revision 和 registration token。receipt 明确列出已终结与未清理 owner，不用 bool 将部分失败隐藏成成功。连接 generation 由 runtime 创建并与 binding 精确关联，不由模型传入。

使用 Python `mcp==1.26.0` 作为本 MVP 的已验证基线，在实现提交中固定该直接依赖并通过 uv 管理环境。保留 `smolagents==1.22.0`；本功能移除对其 `MCPClient` 的生产依赖，不添加 `mcpadapt`。不修改 site-packages。

## 7. 目录发现与稳定性

### 7.1 启动期发现

1. 先验证全部配置，再通过受监督的临时连接对配置中的服务器执行 initialize 和完整分页 tools/list。
2. 发现期只有部署级的启动/发现授权，不创建伪 AgentSession，也不调用任何业务工具；服务器启动代码本身仍是管理员显式信任的代码。
3. 每个服务器的 startup deadline 覆盖启动、initialize、全部分页与 schema 检查；重复 cursor、非法响应、超出目录预算均失败。
4. 保存定义后关闭临时连接并确认进程资源释放；只保留不可变目录。成功关闭前不标记发现完成。
5. 单个运行时发现失败不关闭整个后端，展示该服务器 unavailable 与稳定 reason code；配置格式错误则启动失败。
6. `/config` 只读已有发现结果，不启动进程、不重新发现。MVP 不提供重试发现按钮；修复安装/配置后重启后端。

`agent.enabled=false` 时不执行发现、不启动任何 MCP 进程，配置条目只作为 disabled 元数据显示。清理失败的发现连接保留在应用 owner 中并报告 unavailable，不可从索引删除后假称成功关闭；后台重试清理受同一有界机制约束。

服务器 `available` 仅表示连接与目录有效。REA 某个 provider 不可用不等于整个 REA 不可选择，不根据缺少 Java 或单项 tool readiness 丢弃其目录。

### 7.2 目录快照

- 保存原始 tool name、完整 description、inputSchema、outputSchema、annotations 和 title；没有工具描述时按协议允许保留空描述。
- 执行定义按原始 tool name 的 Unicode code point 升序排列；服务器按 YAML 顺序。不要用返回页顺序决定提示词顺序。
- schema digest 使用确定性 JSON 序列化；包括实际公开定义、稳定别名及适配协议版本，不包含 request ID、时间或 provider 当前健康状态。
- 原始目录不被 schema 包装或 UI 投影原地修改。公开 revision 不暴露 env、启动 argv 或 host 隐私路径。
- 对象输入 schema 必须自包含。允许本地 `$defs`、JSON Pointer / anchor 引用；拒绝需联网或读取文件解析的引用。不能通过放宽或删除约束把不支持的 schema 伪装成支持。
- 同名工具、别名冲突、无法编译的 schema 导致该服务器 unavailable；不能静默漏掉单个工具后仍显示“全部可用”。

### 7.3 实际连接的目录核对

第一次真正调用时才创建 context 独占连接，并在任何 tools/call 前重新 initialize、分页列出目录，与该 session 的冻结 server revision 核对。不同则本次调用失败 `mcp_catalog_changed`，不替换已有 schema，也不重发工具调用。

收到 `notifications/tools/list_changed` 后，连接在下一次业务调用前核对目录；相同则继续，不同则进入不可继续调用的 `catalog_changed` 状态。未声明通知的服务器在其连接生命周期内由其协议承诺维持目录；业务调用返回未知工具时按真实错误反馈，不自动更新。

## 8. 选择接口与不可变快照

### 8.1 `/config` 增量

保留现有业务工具字段与兼容 aliases，在 `agent.tool_configuration` 中新增：

```json
{
  "schema_version": 2,
  "catalog_revision": "combined_revision",
  "mcp_servers": [
    {
      "name": "rea",
      "transport": "stdio",
      "available": true,
      "tool_count": 229,
      "catalog_revision": "server_revision",
      "exposure_mode": "full"
    }
  ],
  "default_profile_mcp_servers": {
    "manager_agent": [],
    "basic_agent": []
  }
}
```

229 只是调研版本的示例，必须显示实际发现数量。unavailable 项增加 `reason_code` 和简短安全说明，`tool_count` 为 null，不能伪装成一个正常的零工具目录。零工具成功响应则允许真实显示 0。

这个投影不向浏览器发送数百份完整 schema，也不发送 env、命令和 SDK 内部对象。combined revision 覆盖业务目录、MCP 服务器列表/状态和公开目录身份；运行中的 catalog 固定到后端生命周期。

现有根级 `agent.tool_configuration_schema_version` / `agent.tool_catalog_revision` 以及 nested aliases 必须全部返回 **2 / 同一个 combined revision**，不能留下优先级更高的 v1/business-only 值。`business_tool_catalog` 列表本身仍只包含内置业务工具。前端升级后同时读取新 MCP 字段，不通过旧 business-name union 强制转换服务器 ID。

### 8.2 首次请求候选

```json
{
  "schema_version": 2,
  "catalog_revision": "combined_revision",
  "manager_agent_tools": ["read_file"],
  "basic_agent_tools": ["read_file", "exec_command"],
  "manager_agent_mcp_servers": [],
  "basic_agent_mcp_servers": ["rea"]
}
```

- 数组项只能是可用且已配置的 server name；拒绝重复、未知项、外部 tool alias 和客户端伪造的 revision。
- 规范化服务器顺序遵循 YAML；显式空数组始终表示不选择。
- 字段省略的非 Web 调用使用服务器默认：业务工具原规则、MCP 空集合。不得继承旧实现“basic 自动拥有全部动态工具”的行为。
- v1 请求的 MCP 选择固定为空；其业务选择仍受 revision 检查。旧 revision 返回现有 `tool_catalog_changed`，要求刷新配置，不悄悄升级权限。
- v2 候选的两个 MCP 数组必须显式提供；请求模型按 schema_version 分支验证，不接受混合 v1/v2 载荷。

对**尚不存在的 context**，v1 请求也必须使用当前 `/config` 的 combined revision；通过后规范化为 MCP 空集合的 v2 新快照，接纳响应返回 v2。旧 business-only revision 不能通过。前后端应一体升级；旧浏览器构建若发送缺少 MCP 数组的 v2 载荷，应提示刷新应用，不能通过放宽验证静默丢失选择。

### 8.3 接纳快照

扩展现有 `AgentToolConfigurationSnapshot`，包括上面两项 MCP 选择与 union 对应的 `mcp_catalog_revisions`。fingerprint 同时覆盖业务选择、两份 MCP 选择、相关工具定义和适配版本。

冻结沿用现有 admission stage：校验、预留、后端接纳、回滚。stage 不创建实际 MCP 连接，不调用工具，不改写历史；失败后不锁定 UI，也不遗留临时 session 权限。配置快照在 `request_accepted` 和 session recovery 中通过现有 `tool_configuration` 载荷传递，不发明新的 SSE event type。

已有 session 后续请求可以省略候选；若显式提交不同候选则返回 `tool_configuration_locked`。已有 v1 快照保持原 fingerprint 和空 MCP 权限，不在恢复或发送时原地升级。

对**已锁定的 v1 context**，只允许省略候选，或按该快照原始版本/revision 精确重提交同一 v1 选择；比较不经过当前全局 v2 catalog 重新生成 fingerprint。显式 v2 候选即使 MCP 为空也返回 `tool_configuration_locked`，不做隐式跨版本等价。恢复后的新版前端继续省略候选，只有新建 context 才生成 v2 候选。

请求生命周期 fingerprint 必须包含候选全部字段及其版本：复用同一 request_id 而改变 MCP 选择，返回现有 request ID conflict；不能在 fingerprint 计算前将不同载荷都归一化成同一空选择。

## 9. Profile、manager 与 child

| 执行 profile | 暴露集合 |
|---|---|
| coordinator_1 | 原有路由控制；无普通 MCP 工具 |
| coordinator_2 | 原有 basic handoff；无普通 MCP 工具 |
| manager_agent | 其业务选择 + manager MCP 选择 + mandatory dispatch |
| basic_agent | 其业务选择 + basic MCP 选择 |
| manager 创建的 basic child | 父上下文冻结快照中的 basic 选择，child 独立连接 |

父上下文 admission capability 可授权这两份选择的 union，执行时仍按当前 profile 检查。child 由父 capability 派生其 basic 子集，因此 child 的 MCP 权限可以与 manager 当前暴露集合不同，但不得超过父 admission 已授权的 union。task 文本不能授予 MCP 权限。

profile 构建/切换/新轮 coordinator reset 只重新生成私有 proxy，连接 owner 始终是同一个 AgentSession；切换离开 basic 不关闭其 REA 连接，返回后仍使用同一状态。不同 child_id 继续遵守现有 manager 并行契约，不用 MCP 全局锁串行化。

移除原来无条件保留 `non_business_tools` 的兜底。测试中的任意 `mcp_probe` 必须通过新 catalog / 选择注册，不再由“不是业务工具”自动获得执行权。

## 10. 名称与工具 schema 适配

### 10.1 稳定名称

模型调用名称使用稳定别名，原始名称只通过精确映射转发，不从别名反向猜测：

```text
mcp__{server_slug_16}__{tool_slug_24}_{digest_12}
digest = sha256(UTF8(server_name + NUL + original_tool_name))[:12]
slug：非 ASCII 字母/数字/下划线替换为下划线，再按长度截取。
```

最长 60 个 ASCII 字符，始终满足本地 native/legacy 标识符语法，不与 built-ins、managed agents 或控制工具冲突。digest 碰撞必须被显式检测并拒绝，不能覆盖字典中的旧工具。日志和 UI 使用 server + original name，canonical tool call 使用模型实际发出的 alias。

### 10.2 每个 MCP 工具使用一个确定的参数信封

为避免 smolagents 重建 required、以及本仓库 native XML 参数编码对任意外部顶层字段的限制，MCP 工具统一暴露：

```json
{
  "type": "function",
  "function": {
    "name": "stable_alias",
    "description": "服务器原始完整 description",
    "parameters": {
      "type": "object",
      "properties": {
        "arguments": "此处是保持语义的完整 MCP inputSchema 对象"
      },
      "required": ["arguments"],
      "additionalProperties": false
    }
  }
}
```

上例 `arguments` 的字符串只是文档占位，实际值必须是 JSON Schema 对象。模型传 `{"arguments": {}}` 等价于上游 `tools/call.arguments={}`。信封只增加一层固定外壳，不删除或填充上游参数，不把 optional 变成 required，不把 null 和缺失混同。

- 原 inputSchema 的对象根、required、additionalProperties、嵌套约束、union、默认值和说明全部保留。
- 嵌入后本地 `$ref` 仍须引用原 schema 根。已有绝对 `$id` 保留；无 `$id` 时在派生副本中赋予基于 digest 的稳定 URN，建立独立解析作用域。原始目录不被修改。无法证明作用域正确的引用应在发现时拒绝。
- 不注入默认值、不为应缺省字段发送 null、不推断错误参数别名。
- `_tool_json_schema()` 为 MCP 使用已编译的完整信封，不能调用会重建 required 的通用转换器；提示词、token 预算、native parser 和执行验证必须使用同一 schema。
- 完整参数是 `arguments` 对象内部的 JSON，因此包含字符串/数字 union 或带标点的上游 key 不再依赖 native `<parameter>` 的字段名/字符串推断。
- 只修改 MCP 投影；内置工具的参数形态不变。非法 MCP 输入在任何外部业务调用之前返回精确 validation feedback，沿用 AgentParsingError 纠错流程，不增加智能修复。

### 10.3 提示词投影

native 通过实际 model tools 数组完整提供定义；legacy 使用稳定的 MCP section 展示同一信封定义和调用方式，不同时再复制一份相同长 schema。只有至少一个 MCP 被选中时才出现该 section。

既有“未选业务工具不能泄漏”的验证必须继续验证 built-in prompt projection，但应在拼接外部描述之前执行。外部工具描述中出现 `read_file` 等文字，不代表注册了该 built-in，也不能导致删改外部完整描述或错误地扩大权限。最终执行集合始终由冻结 catalog / capability 决定。

## 11. 连接运行时与进程监督

### 11.1 归属与状态

连接 key 使用 `(exact AgentSession identity, server name)`，额外带不可复用的 connection generation；不能只以字符串 session ID 当作 cleanup owner。

```text
absent → starting → ready → closing → closed
                 ↘ failed
ready → lost / catalog_changed
```

相同 session/server 的并发首次启动必须 single-flight；实际连接只在首次工具调用时创建，并在正常调用之间保留。`lost` / `catalog_changed` 不自动回到 ready；MVP 要求清空并创建新上下文，不能假装 REA 的目标、Evidence ID 或分析数据库已恢复。

MCPRuntime 使用一个应用持有的后台 asyncio loop。每条连接由长驻 owner task 创建和退出 SDK async context / AnyIO task group；不能用短暂 `asyncio.run()` 建连后跨 loop 复用。同步 Agent 工具通过线程安全桥接提交工作，FastAPI 主 loop 不等待阻塞式 future.result()。

### 11.2 受监督的双向 stdio

扩展现有 `ProcessSupervisor` 的通用进程生命周期能力，增加持久双向 stdio handle。当前 `start_managed()` 的 stdin=DEVNULL 和日志 reader 不可直接用于 MCP。

- 监督器唯一负责 Popen、fresh process group/session、wait/reap、TERM/KILL 与有明确 ownership 的 descendants 清理。
- MCP transport 独占读取 stdout、独占写入 stdin；stderr 由一个有界 reader 负责。禁止 supervisor 与 SDK 同时读取 stdout。
- 只使用 SDK 的 JSON-RPC 类型、ClientSession、解析与协议验证；仓库 transport 只适配受监督 pipes、帧大小、owner 和调用登记，不另造一套 MCP 协议客户端。
- 使用标准 stdio JSON 行帧；超过 max_message_bytes 的未完成行也必须有界失败，不能先无界缓冲到换行。
- EOF、格式错误、pipe failure 和进程退出使连接失效，登记中的调用得到明确失败，且要清理原进程组。
- 复用已有 supervisor 清理算法，不通过 SDK 的 `stdio_client()` 再启动第二个不受监督的进程。

### 11.3 Linux 独立进程组的 ownership 清理

现有 ProcessSupervisor 主要监督一个 POSIX process group，不能覆盖调用 setsid 的后代。REA 的 provider launcher 会创建独立进程组，因此只调用根 Node 的 killpg 不足以兑现本设计的清理要求。[REA ProviderProcess](https://github.com/morluto/rea/blob/main/src/process/ProviderProcess.ts)

MVP 把仓库 `fetch_process_pool.py` 已有的 private-token + Linux pidfd 思路提取为安全模块中的复用能力，接入 MCP supervisor；不直接依赖 fetch worker 私有函数，也不趁机改变 fetch 行为：

- 每个实际/发现连接生成独立高熵 `LLM_MCP_OWNER_TOKEN`，由 supervisor 最后注入；配置与模型都不能覆盖，token 不进入模型、公共 API 或日志。
- 支持的后代必须留在 owned group，或在创建新组后继续继承该 token。REA 验收必须证明锁定发布包的实际 Node/JVM/worker 路径满足此契约，不能从启动代码静态推断已经通过。
- 有界清理先给服务器自己的 EOF/TERM 清理机会，然后清理 owned group，并按相同 UID + 精确 token 查找独立后代；打开 pidfd 后核对身份再发信号，防止 PID 复用。不得按进程名称或仅凭 PPID 猜测 owner。
- TERM/KILL 后通过 pidfd exit readiness 和重复 token sweep 验证退出；清理 deadline 到期或已追踪 owner 无法验证时返回 cleanup_failed，保留 owner，不只写 warning 后返回成功。
- 启动期检查 Linux pidfd 与必要 `/proc` 读取能力；缺失时 MCP unavailable，不回退到不安全的 PID kill。env 检查只比较私有键，不输出其他环境内容。
- 本机制是受信服务器的资源所有权契约，不是 OS 沙箱。清除 token 又脱离进程组的服务器/能力超出 MVP 清理保证，不得宣称支持；若真实 REA lane 出现这种后代，验收失败，必须先增加明确 containment，再声称该 lane 可用。

### 11.4 启动策略与环境

`mcp.servers` 是管理员登记的明确、固定启动授权，不允许模型选择 command、args、env 或 cwd。使用专门的 `MCPLaunchPolicy` 将这份配置编译成精确 argv plan，并在 session capability 中钉住配置身份；它是与现有固定 helper 类似的受信启动入口，不修改普通 exec_command allowlist，也不允许模型复用它运行任意命令。

EnvironmentBuilder 负责构造最小父环境、受控 PATH 和配置 cwd。`env` 只在配置加载时按服务器快照附加，允许显式 JAVA_HOME / GHIDRA_* / REA_* 等部署项；禁止覆盖现有受保护的 PATH、HOME、解释器注入和动态加载变量。需要不同 Node 时使用绝对 command，不通过改写 PATH 或 NODE_OPTIONS 实现。

外部服务器是受信代码，可能在初始化和 tools/call 内启动子进程或访问文件。本 MVP 的 capability 表达“允许调用该固定服务器”，**不声称**能将任意 MCP 内部操作自动限制在本仓库内置文件工具 roots 中；若需要真正文件系统/网络隔离，必须另做 OS 沙箱，不以通用参数猜测路径来伪造隔离。

## 12. 执行、并发与类型化结果

### 12.1 统一执行入口

MCP 调用必须检查：真实 session capability、exact session identity、当前 profile 选择、catalog revision、proxy 归属和信封参数。缺少绑定或直接库调用均 fail closed。模型 arguments 内不能覆盖 session、run scope、call ID、capability 或 transport 信息。

含 MCP 的工具 turn，包括单 MCP 调用，进入统一受控执行路径；不能让单工具经父类丢失状态，而并行工具经另一条保真路径。其他普通单工具保留现有父类行为。

MVP 对同一 turn 中指向同一 MCP server 的多个调用进行**整批 preflight 拒绝**，任何工具启动前返回明确反馈，要求模型分开 turn。理由是普通 MCP schema 不声明共享 session 状态依赖，REA 又有共享目标；不在后台偷偷串行化。这是公开的 MVP 调用限制，不是按工具类别推断串行 stage。

不同服务器的调用和独立 built-ins 仍在同一个 stage 同时提交；顺序依赖必须等待 observation 后放到 future turn。不得引入 manager-wide 或跨 context MCP execution lock。

### 12.2 返回值

内部定义 `MCPToolInvocationResult`，至少含：call identity、server/original tool、`status`（completed/failed/aborted/timeout）、完整 `content`、`structured_content`、`is_error` 和稳定 error code。SDK transport error 与服务器 `isError` 分开记录。

- `isError=true` 必须映射失败；诊断文本、错误 JSON、partial observation 和 cleanup receipt 不因失败被丢弃。
- 空 content 但有效 structuredContent 是合法输出；无 outputSchema 要求时，空 content 与空 structuredContent 的成功空结果也不能被适配器擅自改成错误。
- 全部 TextContent 按原顺序保留；structuredContent 完整保留。MVP 不做 REA Evidence 的文本/结构化去重，接受初次结果较大这一取舍。
- resource link 仅保留 metadata；文本 embedded resource 保留已有文本。禁止自动 fetch URI、读取本地路径或给外部请求增加权限。
- image/audio/blob 等未支持的媒体返回 `mcp_unsupported_content`；保留受消息上限约束的原始结果和类型元数据用于诊断，给模型明确失败说明，不能只取第一项文字后伪装成功，不能自动重试已执行的操作。
- 超限/无效响应返回明确资源或协议错误，不截短成一份看似完整的成功结果。

适配器在结果首次接收时生成确定性的 JSON 文本 observation，包含完整受支持 content 与 structuredContent 及状态。存入 memory 后不在后续发送中重新格式化。含不支持媒体时，模型 observation 不含 base64 媒体，只含明确类型/失败说明。

调用使用 SDK 的公开 `ClientSession.send_request(ClientRequest(CallToolRequest(...)), CallToolResult)`，不直接使用会隐式刷新目录/验证输出的 `ClientSession.call_tool()`。先接收并保留 SDK 类型化结果，再由 host 对照冻结 outputSchema 验证成功 structuredContent；验证失败返回 `mcp_protocol_error` 并保留诊断，不吞掉原始返回。isError 结果不套成功 outputSchema。输入和输出验证均使用离线 schema registry，禁止隐式网络/文件引用解析；无法支持的 schema 方言在发现时拒绝。

服务器发起本轮未支持的 sampling / elicitation / roots 等请求时，使用 SDK 标准 unsupported/error 响应，不声明该能力，不读取本地资源，也不把请求转交模型授权。

### 12.3 Memory、UI 与错误保留

编排器识别类型化 MCP 结果，正确填充 `ToolResult.status/error/output`、native `CanonicalToolResult.status` 和 legacy unsuccessful-result 标记。工具 calls、模型实际 alias、参数信封、call ID 与 observations 配对保留。

原始结果用于 UI/timeline，模型仅使用 canonical memory。启用 `agent.tool_feedback_omission` 后仍按现有成功状态规则处理，MCP 错误不能因为变成普通字符串而被视为成功候选。不得引入新的历史裁剪例外。

工具执行与错误继续使用现有 tool/orchestration/timeline 事件、SessionProducerPublisher 的 accept/publish/finish 和 request_id 归属。MVP 不把 MCP progress 通知转换成新的 SSE；可在受限诊断中记录，不能注入模型历史或解释成百分比。

## 13. Stop、超时和清理

### 13.1 调用 registry

在提交 SDK 工作之前登记 pending invocation，绑定 exact session、run scope、Agent call ID、connection generation 和唯一 registration token。transport 在写出实际 `tools/call` 帧前捕获 SDK 生成的 JSON-RPC request ID；不读写 SDK 私有 request counter，也不自行合成一个取消 ID。

由于每连接只允许一个业务调用在执行，transport 可把该 outbound request 与当前 invocation 精确关联；initialize/list 等请求不能误登记成业务调用。登记前的 Stop 必须保留 pending abort：后到的登记不允许把请求写出去。Stop 命中 starting/目录核对阶段时取消该 owner 的启动工作并有界清理，不允许迟到 ready callback 重新放行。

旧 callback、response 和 cleanup 只能处理自己的 token / generation，不能移除新 run 的登记。等待连接 ready、等待 schema 核对和真正调用的时间都属于 invocation，均可被 Stop 中止。

### 13.2 取消与超时

1. Stop 在现有 lifecycle capture 中同时捕获所有相关 MCP invocation；manager Stop 继续按现有逻辑覆盖其活动 children。
2. 已发送的调用先发标准 `notifications/cancelled`，使用真实 request ID；不取消全站、不终止其他 context。
3. caller waiter 与 SDK request owner 分离。SDK `send_request` task 在 cancel grace 内保持存活，不对它使用提前到期的 read timeout、不立即 future.cancel()；由 runtime 外部 deadline 发起协议取消并继续观察 terminal。SDK 本地 wait 若先被取消，会删除 response stream，不能再据此声称正常收到了取消终结。
4. 观察到该请求终结且 transport 健康，保留连接及 REA 状态。若服务器返回 cleanup_incomplete，则照实记录，不能宣称外部状态已恢复。
5. 没有可确认的终结、连接失效或 cleanup 无法有界完成，关闭并终止该 session/server 的监督进程组，标记 `lost`。发出 `mcp_state_lost` 诊断，明确 REA 内存分析状态丢失，不自动重建或重放工具。
6. 超时同样执行取消/清理，保留 timeout 与 aborted 的区别。调用执行 deadline 为 tool_timeout_seconds，清理最多再使用 cancel_grace_seconds + shutdown_timeout_seconds；删除/应用关闭时还要取外层剩余 deadline 的更小值。不能只退出等待而让外部调用继续占用连接。

REA 可能在客户端取消后不再返回工具错误回复。因此，不收到回复时不能无限等待；本 MVP 接受必要时损失该上下文的 REA 状态，以换取确定的停止边界。已有 canonical 历史始终不改写。

### 13.3 生命周期矩阵

| 动作 | MCP 行为 |
|---|---|
| 普通工具调用完成 | 保留连接及分析状态 |
| 普通新用户 turn、profile 切换 | 复用同 context/server 连接 |
| Stop 正常终结 | 中止精确 invocation，健康连接保留 |
| Stop/timeout 无法确认终结 | 终止该连接、报告状态丢失，禁止自动重试 |
| 页面刷新、切 mode、断开 subscriber、pagehide | 不自动销毁仍归后端 context 的连接 |
| 明确删除/Clear 对应 context | 先取消 pinned invocation，再等待原 disposal barrier，最后关闭空闲连接和 owned children |
| TTL 过期 | 只回收现有规则允许的 inactive context；关闭其空闲 MCP 连接，不借 TTL 中止活跃 producer |
| 取消尚未提交的 admission | 无实际连接可清理，不影响其他 context |
| 后端 shutdown | 停止新调用、取消在途、关闭全部连接和运行时线程，确认进程清理 |

清理失败保持资源 owner 与错误记录可重试，不能先释放索引再遗忘进程。正常退出先关闭 stdin/SDK session，再在有界 grace 后终止 owned process group；不得 killall 或按进程名扫描无关程序。

`_dispose_session_pinned()` 必须在等待 `wait_for_disposal_barrier` / child terminal 之前，向此前捕获的所有 exact context/run scope 提交 MCP 取消；否则 450 秒工具等待会阻塞现有 30 秒 disposal。barrier 后再执行最终 idle connection close。应用 shutdown 同样先 seal admission、取消 MCP 与推理，再等待 worker 终结和释放资源，不能只保留 `cleanup_expired_sessions(0)` 作为 MCP shutdown。

## 14. Prefix cache、compact 与预算

- Session 钉住原始目录、派生别名、信封 schema、排序、profile 选择和 serializer 版本；所有模型请求从这些不可变定义产生。
- SGLang 与 vLLM 的工具 schema 和消息保持逻辑等价。retry、空流 fallback、Stop 后续 turn 使用同一份定义，不重新发现。
- profile 发生真实工具集合变化时沿用既有 profile/tool-schema prefix boundary；MCP 普通调用和健康状态变化不创造额外边界。
- 不把 MCP request/session IDs、连接状态、provider readiness、UI 选择状态塞入 system prefix 或历史中间。
- compact 继续使用真实成功模型调用快照及 canonical memory，不另拼一份“精简 MCP 历史”。compact 的无工具要求不改变正常 Agent 冻结工具集合。
- 检索/上下文预算通过冻结 catalog 构建未来可达 profile 的真实工具形状，覆盖 manager/basic 的不同 MCP 选择；纯计算，不建连接，不执行 discovery。
- schema/tokenizer 不可计量时保留现有保守降级，只跳过该轮记忆注入并给诊断，不冒称已预留全部 schema；实际请求仍执行现有上下文上限检查。
- 不因完整 REA 工具占用较多 token 而改写旧 history、裁剪工具反馈、增加 compact latency 参数或静默改用搜索模式。

## 15. 前端设置与恢复

- 在现有“高级设置/动态工具”区域，为 manager/basic 各增加 MCP 服务器 checklist。每行显示 name、实际工具数和“选中后提供全部工具”；unavailable 显示原因并禁用。
- 业务工具列表保持原样；MCP 不伪装成一个普通业务工具 ID，也不把数百个 alias 填入 built-in 数组。
- 新 localStorage 键为 `managerAgentMcpServers`、`basicAgentMcpServers`，存于现有 `llm-chat-settings`。键存在优先；显式 `[]` 保持为空，缺失/非法类型回退到服务器空默认。
- 未知、已注释或 unavailable 的缓存项在未来候选中剔除并给一次非阻塞 notice；旧锁定快照的显示不因此重写。
- pending 与 locked 时同时锁定业务和 MCP 选择；accepted snapshot 是唯一权威。失败回滚后恢复可编辑，stale request/context 回调无效。
- “重置为服务器默认值”清空新 context 的 MCP 选择，不改变已有 context。关闭 Agent、切换页面与恢复沿用现有 session 配对规则。
- recovery 回放快照及显示锁定集合，不从浏览器默认值重推权限，不重建 REA 连接。后端仍存活时继续其原 owner；后端重启不承诺恢复分析状态。
- Text/Vision 复用同一受控 UI 和共享 controller。普通 Chat 不发送 MCP 选择、不暴露工具；Vision route 在 text backend 下也必须遵守相同规则。
- Cycle 的新 Agent context 沿现有工具候选冻结链路传递选择；旧 Cycle 没有 MCP 字段时固定为空，不读取运行中浏览器设置补权，不把新状态塞入 bookmark。

## 16. REA 部署与验收

### 16.1 固定基线

调研时 npm 发布版为 `rea-agents@6.8.0`；实现验收固定此版本，不用 `@latest` 作为可复现实验输入。其 Node 范围是 `^22.23.4 || ^24.22.1 || >=26.12.1`。当前检查到的 Node 24.13.0 不满足要求，应为 REA 提供满足要求的独立 runtime / 绝对启动路径，不擅自切换前端或系统 Node。

参见 [package.json](https://github.com/morluto/rea/blob/main/package.json)、[安装说明](https://github.com/morluto/rea/blob/main/docs/installation.md)。main 与发布包可能不同；实施时核对锁定包的 engines 和入口，记录实际版本，不能只根据 main 文档声称通过。

部署文档给出在独立、受信安装目录中执行的版本固定 npm 安装命令及入口定位方法。运行时直接调用已安装 Node + JS entry，不在每个 Agent 调用中执行 npx，不运行远程 shell 安装器，不修改外层 Codex/Claude 的注册。文档样例与前置检查不自动安装软件。

### 16.2 三层验收

| 层级 | 必须证明的事实 |
|---|---|
| MCP 接入 | initialize、完整 tools/list、`binary_session` 空参数调用，身份/version 和 tool_availability 可读 |
| 无 Ghidra 的实际功能 | 对自建小型 JavaScript fixture 执行公开的静态分析工具，取得真实结果/Evidence，并在同一连接后续调用中使用 |
| Ghidra 可选 lane | 满足 JDK/host-native decompiler 前置条件后，open_binary + 首个 provider 查询 + 后续查询成功；不把握手或 open_binary 单独当作引擎就绪 |

REA 6.8.0 发布包示例使用 compact input / full output advertisement，不设置 TOOL_FAMILIES，默认验收其实际公布的完整目录。2026-11-02 检查固定 npm 包确认：该发布包的 output profile 仅支持 full/off，尚不支持当前 main 文档里的 compact。若选择 off，须在部署配置中明确声明，host 仍验证任何实际提供的 outputSchema；工具数量和完整输入定义不因此减少。host 不按 provider 临时健康状态过滤 tools/list。[REA MCP contracts](https://github.com/morluto/rea/blob/main/docs/mcp-contracts.md)

Ghidra 并非所有 REA 工具的必需依赖。Linux ARM64 的 Ghidra lane 需要匹配安装声明的完整 JDK、`linux_arm_64` 原生反编译组件及 procps-compatible ps；在缺少前置条件时标记 blocked/skipped 并给原因，不能记为成功。

REA 首个 Ghidra 查询可能包含较长冷启动，默认客户端调用 450 秒用于覆盖其文档化的默认启动预算与余量；配置仍可调，不据此无限增加 compact 或其他工具超时。

### 16.3 必做状态实验

- A 打开目标并生成 Evidence，A 的后续 turn 继续使用；profile 离开并返回后仍可使用。
- B / child 在独立进程中查询，不看到 A 的目标或保留 Evidence。
- 未选 REA 时，模型 tools、legacy prompt 与执行集合均没有 REA 工具。
- 触发可控错误验证 isError、JSON 诊断和失败卡片；不依赖错误字符串匹配。
- Stop 的健康终结与强制清理分别记录；状态丢失后不自动重开目标。
- 删除及 shutdown 后确认本 lane 创建的 Node/JVM/worker 不遗留，包括独立进程组；使用精确 ownership token / pidfd 证据，不按进程名猜测或操作无关进程。

## 17. 错误与诊断契约

| 代码 | 语义与处理 |
|---|---|
| `mcp_config_invalid` | 配置格式/禁止字段，启动前失败，给字段路径 |
| `mcp_server_unavailable` | 发现/启动失败，设置禁用；未实际调用业务工具 |
| `mcp_schema_unsupported` | schema 无法保真编译，不缩减目录后继续 |
| `mcp_catalog_changed` | 实际目录不同于快照；调用失败，不更新旧 context |
| `mcp_capability_denied` | 缺少绑定、profile 未选或 owner 不匹配；不发 tools/call |
| `mcp_tool_failed` | 服务器 isError，保留完整诊断与失败状态 |
| `mcp_protocol_error` | 协议错误、非法帧或非法结果，不能解析成模型纯文本 |
| `mcp_response_too_large` | 消息/目录超限，明确资源失败，不截断成功 |
| `mcp_unsupported_content` | 此 MVP 不支持的媒体块，操作可能已执行，不重试 |
| `mcp_timeout` / `mcp_aborted` | 真实调用终态，经过取消/清理流程 |
| `mcp_state_lost` | 对应连接已退出，原内存状态不能继续使用 |

selection 的 409/422 沿用现有 `tool_catalog_changed` / `tool_configuration_locked` / `invalid_tool_configuration`。上表 MCP 运行时错误放在现有工具结果/诊断载荷，不新增一组 HTTP 聊天协议。

诊断只记录 server、original tool、alias、owner/run/call 关联、耗时、结果状态和必要的错误码。配置 env 值、完整 argv、原始目标文件内容和工具大结果不写普通日志。stderr 有界且按已知敏感配置值脱敏；可见报错不直接倾倒原始 stderr。

## 18. 验证矩阵与验收门槛

### 18.1 配置和目录

- 空/缺省/全注释列表、空 args、重复 name、单数字段、url、错误 env、NaN/inf、非法 cwd、受保护 env。
- 真实 stdio fixture：多页目录、重复 cursor、零工具、无描述、大目录、损坏帧、启动超时、发现关闭失败。
- schema：可选字段、空参数、nullable、嵌套 object/array、union、additionalProperties、局部 `$defs`/anchor、拒绝外部引用、别名碰撞。
- 比较原 schema 与信封内 schema 对同一测试向量的接受集合；至少覆盖 REA `binary_session` 全部可选参数。

### 18.2 权限、执行与生命周期

- missing capability、session mismatch、profile mismatch、direct proxy/library 调用、伪造内部字段和 child 越权：均无外部 tools/call。
- 相同 server 名的两个 context，以及 manager / sibling child：真实进程和状态互相隔离。
- 单 MCP 与混合并行路径：成功、多文本、structured-only、空成功、isError、协议错误、不支持媒体、超限；canonical 状态一致。
- 同 server 同 turn 两 call：整批零副作用；不同 server + built-ins：真实同时开始，保持原模型顺序收集结果。
- Stop before register、register before write、write 后取消、迟到回复、旧 token cleanup、新 run 替换、等待启动、timeout、crash、删除、TTL、shutdown。
- 使用 fixture 子孙进程证明有界清理；取消响应缺失的 fixture 证明状态 lost，不是仅对 disconnect 方法做 mock。
- fixture 必须含继承 token 的 setsid 后代、PID 身份变化、清理失败及不带本 token 的相似名称进程；证明独立后代退出且无关进程仍存活。
- 删除期间正在等待 450 秒工具、SDK cancellation grace 内正常终结、输出 schema 无效、工具列表最后一页之外的输出 schema：均使用真实 transport 验证，不让隐式 list_tools 或提前取消 owner 掩盖问题。

### 18.3 提示词、历史与前端

- native / legacy × SGLang / vLLM：选中集合相同，MCP 参数信封相同，未选无定义；普通请求不携带 runtime IDs。
- 两轮调用后比较保留历史与 schema 前缀；正常 Stop、profile 切换、fallback、compact、记忆反馈省略均不改写 retained tool traces。
- 启用历史反馈省略时，长 MCP 错误保留，长成功结果只按既有 opt-in 边界处理。
- 未来 profile 检索预算包含真实冻结 MCP schema，且不触发任何 server spawn。
- localStorage 键存在性、`[]`、删除的 server、unavailable、v1/v2、catalog stale、pending accept、rollback、locked recovery、stale callback。
- `/config` 根/nested aliases 版本一致；新 v1 请求与锁定 v1 精确重提的不同处理；锁定 v1 拒绝 v2 候选；同 request_id 更改 MCP 选择必定冲突。
- mounted Text/Vision × Chat/Agent：实际客户端 + fake I/O，验证发送、恢复、Stop/Clear/mode/pagehide/unmount；SSE fixtures 以真实 publisher/producer 的 accept/publish/finish 为准。
- Cycle 的新候选、旧候选和冻结 bookmark 行为；普通 Chat 无 MCP 字段与工具。

### 18.4 分层完成条件

1. fixture 和现有受影响回归全部通过；schema 与权限失败必须证明零外部调用。
2. 前端 type-check 和共享 route 测试通过，无复制第二份 route 生命周期。
3. 锁定 REA 发布包的真实 stdio/静态分析 lane 通过，并保存版本、目录 digest、状态隔离及清理证据。
4. 有 Ghidra 前置条件时运行可选 lane；没有时明确报告未验证部分。
5. 只通过 mock、只打印工具名、只执行 CLI doctor、只收到 open_binary 成功都不构成完整 REA 接入验收。

## 19. 实施分组与评审边界

以下是可独立评审的交付组，不是逐编码步骤日志：

1. **配置、目录、受监督 transport**：直接 SDK、临时发现、分页/大小/引用检查、启动和失败清理 fixture。
2. **session 权限与调用运行时**：独占连接、schema 信封、类型化结果、pending abort、lost 状态和真实子进程清理。
3. **工具选择与 harness 接通**：v2 快照、manager/basic/child、原动态兜底移除、prompt/模型/预算/compact 保真。
4. **共享前端与 REA 验收**：服务器 checklist、缓存/恢复/路由/Cycle 回归、版本固定部署指引和真实 lane。

代码实施按项目 AGENTS.md 由主 agent 规划并委派执行，复用相近任务的 sub-agent context，总数不超过 6；SPEC 与后续总体方案由主 agent 维护。未获明确许可前不执行任何 Git 命令，不自动建 worktree 或修改依赖源码。

## 20. 后续渐进披露的扩展位置

保留冻结 catalog、server 选择、capability 和调用 registry；这些不因披露方式变化而重做。下一版本优先评估固定的 `search_mcp_tools / inspect_mcp_tool / call_mcp_tool` 元工具，使 schema 定义以新的工具 observation 出现在尾部，而不是逐轮重排 model tools。

后续版本需要独立决定并验证：搜索召回/排序、inspect-before-call 是否必需、元工具参数校验、调用审计映射、并发限制、schema 版本和缓存边界，以及是否允许已披露工具跨 turn 保留。未在本 MVP 中暗中加入这套协议，也不保证无需新的适配版本即可启用。

对完全披露版本应先测量真实 tokenizer 下的 REA schema token 数、工具选择成功率和首轮延迟；这些测量决定下一版是否值得引入搜索，不能把某厂商的测试收益直接当作本项目收益。

## 附录：REA 环境依赖备忘（2026-11-11）

> **本节是 SPEC 完成后的运维备忘，并非编写原 SPEC / PRD 时提出的用户需求。** 以下是一次本机诊断的结果，不新增实施范围、部署要求或验收门槛。

检查环境为 Jetson Thor（Ubuntu 24.04、Linux ARM64）和 `rea-agents@6.8.0`。使用仓库配置的 Node 26.13.0 和实际 MCP 启动环境，确认 npm、procps `ps` 可用，`tools/list` 返回 229 个工具，`binary_session({})` 能返回身份和可用性诊断。仓库内的主 `SKILL.md` 与安装包一致。以下状态来自本机路径检查、REA `doctor`、MCP 诊断和模块加载检查，未逐项执行对应分析任务。

| 用途 | 本机缺项或待配置事项 |
|---|---|
| 静态 APK 类与方法反编译 | 未在 MCP 的 `PATH` 和常见 JDK 目录找到 `java`、`javac`，也未配置 `REA_JADX_MCP_JAR`。该路径需要含 `jdk.compiler` 的完整 ARM64 JDK 17+，以及调用方提供的 `jadx-headless-mcp` **0.7.1** JAR。独立的 JADX CLI、Android SDK 和模拟器无需为此路径另装。[Android 分析说明](https://github.com/morluto/rea/blob/rea-agents-6.8.0/docs/android-analysis.md#supply-tools) |
| 原生二进制反编译，包括 APK 内的 JNI `.so` | `doctor` 未发现 Ghidra，`GHIDRA_INSTALL_DIR` 未配置。REA 6.8.0 接受 **Ghidra 12.1.x**，需符合该安装版本要求的完整 ARM64 JDK，以及 `linux_arm_64` 原生反编译组件。完整 ARM64 JDK 21 可同时用于该版本线与 JADX。GNU `objdump` 和 GDB 已在 MCP 的 `PATH` 中，Rizin 未找到。Hopper、IDA 和 Kuna 也未在本次诊断中就绪，均为按需选择的其他 provider。[Ghidra 安装说明](https://github.com/morluto/rea/blob/rea-agents-6.8.0/docs/installation.md#ghidra) |
| Android 资源、真机及 JEB | 未找到 **Apktool**（资源表、字符串和本地化资源）或 **`adb`**（设备日志、截图、APK 拉取等）。JEB 仅用于相应工作流，本次未发现可用的 JEB MCP 服务。 |
| 动态插桩、终端进程录制 | REA 安装包环境无法解析 **`frida`** Node 模块。`@lydell/node-pty` 的 JS 包存在，但加载时报缺少 **`@lydell/node-pty-linux-arm64`** 原生二进制。两项分别影响 Frida 插桩和终端录制。[进程录制说明](https://github.com/morluto/rea/blob/rea-agents-6.8.0/docs/process-capture.md) |
| PCAP、固件、WASM、逻辑信号与 mitmproxy 录制 | 未找到 **TShark 4.x** 或 **`capinfos`**、**Binwalk 3.1.x / Unblob 26.6.x**、**WABT 1.0.42**、**`sigrok-cli` 0.7.2**、**`mitmdump`**。各工具按任务选用。固件提取还取决于具体格式所需的解包程序。系统 `prlimit` 已有，普通 HAR 可直接读取。[REA 6.8.0 功能与依赖清单](https://github.com/morluto/rea/blob/rea-agents-6.8.0/README.md#what-you-can-analyze) |

Chromium 和 Playwright Core 已存在。网页原生 JS 模块解析仍需在 REA 启动环境中指定 `REA_BROWSER_EXECUTABLE`，此次未实跑浏览器。REA 6.8.0 的本机诊断将 pwntools 的 ELF 布局与 core dump 工作流、Wakaru 源码恢复和离线 EVM 分析标记为 `unsupported_host`。这些属于当前版本的架构限制。

后续按实际任务补齐对应工具，再用同一 MCP 启动环境检查 `binary_session({})` 的 `tool_availability`，并用小型样本执行目标操作。当前 MCP 启动环境由本仓库的 `mcp.servers[].env` 和受控 `PATH` 决定，交互终端能找到工具仅说明该终端可用。本次诊断未安装软件或更改运行配置。
