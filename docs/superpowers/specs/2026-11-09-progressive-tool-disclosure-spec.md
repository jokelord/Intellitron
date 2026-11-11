# 工具框架渐进式披露 SPEC

日期：2026-11-09  
Status: Implemented on 2026-11-09. A subsequent explicit user request authorized an independent code/config audit and corrective work; decisions and primary-owned verification are recorded in the implementation plan. Scoped checks pass; the remaining full-repository failures are recorded there.  
范围：Agent 工具披露与调用、REA Skill/运行包迁入、相关 YAML 与忽略规则。

## 1. 目标与依据

用户已实测：现有完整披露 REA 工具的系统提示词约 90,000 tokens。这是既定基线，本轮不重新估算或预测理论值。

目标是让 Agent 先通过 Skill/SOP 了解业务流程，再按准确名字读取所需工具的完整定义，最后执行。无 Skill 或指引不足时，才浏览工具目录。**不依赖搜索关键词或向量匹配**：发现路径来自 SOP 的明确指引与可分页浏览的真实目录，不实现关键词召回、embedding、向量库或相似度排序。

可类比为：Skill 是操作手册，browse_tools 是目录，read_tool 是所选仪器的说明书，call_mcp_tool 是使用仪器的固定柜台。

本文件取代 `docs/superpowers/specs/2026-11-01-generic-mcp-rea-mvp-design.md` 中“选中服务器后向模型完整披露全部工具”的规定，以及依赖该规定的提示词装配和预算行为；该文件中的其他授权、schema 保真、连接隔离和生命周期契约继续生效。实现文档引用以英文文件路径为准，不用重新命名的中文标题指代源文件。

本规格中的三类对象需要分清：**基础内建工具**是仓库提供的稳定能力，包括本次增加的三个通用入口；**扩展能力**是具体 MCP 工具及 Skill 披露的程序/脚本；**Skill**是指导如何使用能力的文档，既不等同于 MCP server，也不等同于可执行文件。一个 Skill 可以关联多个 server，也可以只指导本地脚本；一个 server 可以没有 Skill。

### Normative boundaries (English)

The following terms define the placement and timing requirements. They do not describe privacy, data exfiltration, or a requirement to remove previously disclosed context.

1. **Fixed prompt area:** the Agent system/runtime instructions and the model's native tool-definition array. Only repository-owned built-in tools and fixed generic gateways belong here. Do not preload concrete external tool catalogs, schemas, CLI instructions, examples, or Skill contents into this area, including through routing instructions or dynamically generated enums.
2. **On-demand disclosure:** during a user-requested Agent task, `list_skills`, `read_skill`, `browse_tools`, `read_tool`, and ordinary file reads return observations through the existing canonical tool-result path. Full external tool information is allowed in these observations and in subsequent canonical history.
3. **Complete Skill reads:** once a relevant Skill is selected, return its complete original `SKILL.md`, even if it mentions many tools or includes argument examples. Do not replace it with a per-server short entry. Read linked references when needed. Progressive disclosure selects documents and definitions; it does not truncate selected Skill bodies.
4. **Fallback browsing:** `browse_tools` is optional recovery/discovery support when the SOP does not identify the needed tool. Tool entries contain only `name` and a purpose-level `description`, without expanded argument documentation. An upstream description containing a parameter tutorial must not silently defeat this rule; preserve that complete text for `read_tool`. Browsing does not use keyword retrieval, embeddings, or similarity ranking.
5. **Definition and execution:** `read_tool` reads complete definitions by exact `(server, name)` and supports batching. `call_mcp_tool` executes one explicitly named target with its original argument object. Reading a definition neither adds a native function nor grants authority. MCP servers without Skills remain supported.
6. **History preservation:** after disclosure, observations remain in canonical history and in cache-first compact input according to the existing covenant. Do not strip them to satisfy the fixed-prompt rule. A successful compact may replace memory under the existing compact contract; reread a definition when it is no longer visible to the model.
7. **Conditional runtime migration:** migrate all REA Skill materials into the repository. Migrate MCP executables/scripts and their necessary dependencies only when the dependency/path check establishes a need. Do not treat a full npm-runtime move as an unconditional user requirement. Ignore all migrated upstream materials in `.gitignore`; keep framework code, configuration, and tests versioned.
8. **Decision provenance:** the user approved the behavioral requirements. Specific field names, defaults, bindings, and compatibility mechanisms below are implementation design choices in this SPEC, not additional verbatim user instructions.

## 2. 用户已确认的硬约束

1. 只有本仓库基础内建工具及固定通用入口的定义、用法和规则可以进入 Agent system prompt / 原生 tools 数组。既有内部路由、dispatch 等必需控制工具保持原权限边界。
2. 所有具体 MCP 工具，以及 Skill 披露的二进制程序、脚本的目录、定义和使用方法，只能在用户请求中的后续工具探索阶段作为 observation 进入模型上下文。
3. 禁止向 system/runtime 前缀或原生 tools 数组预填外部工具的名字列表、description、schema、CLI 帮助、示例或 Skill 正文。固定入口的参数也不能用动态 enum 偷带这些目录。
4. 相关 Skill 一经选择，完整读取原始 SKILL.md；不摘要、裁剪、自动拆分主文件，也不针对每个 MCP 新建简短入口替代原文件。其 references 按原指南继续按需读取。
5. browse_tools 仅为兜底，不是每次请求的必经步骤；目录条目仅含 name + description，不展开 arguments 的详细使用方法。
6. read_tool 支持并建议批量读取，按准确的 server/name 寻址；不做模糊匹配、同义词猜测或智能纠名。
7. 通过固定 call_mcp_tool 执行具体 MCP 工具，与 read_file 等基础工具的直接调用明确区分。
8. REA 全部 Skill 与相关引用文件迁入仓库；必要的 REA 运行包一并迁入，修改实际生效 YAML，所有迁入的上游材料均纳入 .gitignore。

“内建”按代码归属与职责划分：browse_tools、read_tool、call_mcp_tool 是仓库实现的固定基础入口，不是把某个外部工具换名后塞入基础层。

以上为用户确认的原则。下文的接口字段、默认预算、配置关联字段、迁移目标和旧 context 兼容办法，是为使方案可实施而提出的具体规格，不应反过来表述成用户逐项指定。Implementation is authorized by the subsequent user request and tracked in `docs/superpowers/plans/2026-11-09-progressive-tool-disclosure.md`.

## 3. 选型与范围

已选择：**完整 Skill/SOP 指引 + 浏览兜底 + 按名批量读取 + 固定调用入口**。

其他路径的取舍：关键词/向量搜索不采用；每次读取后动态扩充模型 tools 会改变工具前缀，不采用；一次性披露全部定义由本规格替代；不引入 code mode 或新的代码执行沙箱。

本期复用现有 stdio MCP 支持范围，三个入口必须对任意受支持 server 通用，REA 只是 demo 和真实验收对象。基础文件工具的自定义 schema、普通 Chat、媒体规则、Answer-now、compact 参数和其他未关联业务不扩展。Skill 内的程序/脚本继续通过现有 exec_command 执行，不伪装成 MCP 工具，也不要求人为补一份 JSON Schema。

“不依赖搜索”针对本次扩展能力的发现/选择机制，不是禁用基础 grep、已有 web_search 或 REA 自带名字含 search 的业务工具。模型仍需理解 Skill 与目录用途；本方案不声称消除所有语义判断或保证一次选对。

## 4. 披露与执行流程

有相关 Skill：

1. Agent 按需调用 list_skills，获取技能元数据 observation；已从本 context 的 observation 获知准确 Skill 时可直接读取。
2. read_skill 返回该 SKILL.md 的完整正文，进入当前用户请求的工具 observation。
3. Agent 按 SOP 找到准确 MCP 工具名字；用 read_tool 批量读取当前需要的定义。
4. Agent 依据返回定义构造 arguments，通过 call_mcp_tool 执行。
5. 根据真实结果决定下一步；新需要的定义继续读取，已在有效上下文中的定义无需反复获取。

无 Skill、Skill 未覆盖问题或名字不明确：Agent 使用 browse_tools 浏览已授权服务器的真实目录，再按名读取和调用。没有 SKILL.md 不影响 MCP schema 的可读性或可调用性。

对于 Skill 程序/脚本：read_skill / read_file 披露 CLI 契约，exec_command 依照既有 allowlist、路径与进程规则执行。读到某个程序的说明不产生执行授权。

完整 Skill 内即使已经提到多个工具名、参数和示例，也按完整文档披露，不能再以“渐进式”为由删改正文。渐进式的边界是**按需选择文档和工具定义**，不是强迫每篇 Skill 只出现一个工具。相同 context 中仍可见的正文无需每个用户 turn 重读；需要新 references 时继续按需读取。

read_tool 返回 observation 后，Agent 才能依据它构造依赖该定义的执行调用，不能在同一并发 turn 中一边首次读取、一边假设读到的内容执行。已有完整有效定义时可直接调用；后端不新增“必须读过一次”的授权标志，实际授权和 schema 校验始终独立执行。

### 4.1 Skill 如何知道对应的 server

上游 Skill 常只写 `open_binary` 一类原始名字，不能据此猜 server ID 或调用哈希别名。为此，允许在 `mcp.servers[]` 增加可选 `skills` 字段，填写已迁入 Skill 的准确 frontmatter name；REA 配置为 `skills: [reverse-engineer-anything]`。这是通用的文档关联元数据，不是额外编写简短入口或复制 SOP。

list_skills 在原 name/description/path 之外，可返回 `mcp_servers`，列出该 Skill 关联且当前 profile 已授权的 server ID；该信息仍只在 observation 中披露。一个 Skill 可关联多个 server；每次 read_tool/call_mcp_tool 都显式指定目标 server。没有关联或关联不明确时，使用 browse_tools 的服务器列表确认，不依靠文件夹名推导。

缺省 `skills: []`，纯 MCP 可正常接入；此字段不会自动安装 Skill、修改 Skill 原文或授予 server 权限。显式关联的 Skill 缺失/名称冲突时返回可定位的配置诊断，不能把普通 Skill 读取自动升级为 MCP 连接或分析任务。

**Optional asset handling:** a syntactically valid Skill association whose local document is missing, invalid, or ambiguous emits a warning identifying the server configuration path and exact Skill name; skip that association without preventing backend startup or MCP authorization. Other valid associations remain usable. Malformed configuration values remain errors. Restore ignored upstream assets explicitly; never auto-install them or switch to eager disclosure. Skill bindings participate in context compatibility, separately from the MCP process launch fingerprint.

## 5. 固定基础入口契约

### 5.1 browse_tools：浏览兜底

- 输入：server 可省略；cursor、limit 可省略。没有 query、关键词或相似度参数；limit 为正整数且不得超过配置的 browse_page_size。
- 省略 server 时，分页返回当前 profile 已授权服务器的标识及可用性元数据，供后续选定；不得一次附送所有工具目录。服务器列表保留冻结配置顺序。
- 指定 server 后，按冻结目录中的原始 name 稳定排序、分页返回。每个工具条目只有 name 和 description；外层携带 server、catalog_revision 与 next_cursor。
- The browse-only description is a purpose projection of the advertised metadata. Do not append inputSchema/outputSchema, property help, required/default values, parameter examples, or expanded argument instructions. Keep the projection deterministic for a catalog revision and independent of the user's query. The complete call contract belongs in read_tool; do not maintain a separate per-MCP guide for browsing.
- 返回的是目录投影，不更改后端原始定义；末页明确没有下一页。无描述的工具保留空 description，不猜造用途。
- 仅读取后端已持有的目录，不启动分析、执行工具或为了浏览重建连接。
- cursor 绑定服务器列表/目标 server、冻结目录 revision 和可见范围；不能跨 server、过期 revision 或其他 profile 复用。非法 cursor 明确失败，不改用第一页伪装成功。没有选中 server 时正常返回空目录，不披露未授权条目。

**Cursor ownership:** bind the cursor to a fresh per-context incarnation nonce as well as the session identifier, profile, frozen configuration, grants and directory target. A recycled Python object address is insufficient. Server-list responses use the frozen combined catalog revision; a cursor scope hash is not a catalog revision. Sessions and signing keys remain process-local under the backend's existing single-worker requirement; restart invalidates cursors explicitly.

这里的 name + description 是目录字段边界：禁止将 inputSchema 中各参数的 description 拼到工具级 description 下。若上游工具级 description 自带大段参数教程，也不能把它当成“无 arguments 详解”原样透传；该项只返回可明确分离的用途说明，必要时采用上游独立 title 作为用途描述，仍无法分离则保留 name 并返回空 description。不得靠模型生成摘要、模糊检索或各 MCP 手写目录维持此投影；原始 description 全文只在 read_tool 中保真返回。该规则只作用于浏览投影，不限制完整 SKILL.md。

### 5.2 read_tool：按名批量读取完整定义

输入示例：

```json
{
  "tools": [
    {"server": "rea", "name": "analyze_javascript_application"},
    {"server": "rea", "name": "get_evidence_bundle"}
  ]
}
```

- tools 为非空有界数组；每项严格含 server、name，按请求顺序返回；拒绝重复项与未知字段。
- 每项成功结果包含 server、name、catalog_revision、完整原始 description 和 inputSchema。保留 required、enum、嵌套约束与自包含引用；不删减参数用法来节省 tokens。
- outputSchema 继续由后端保留并用于验证，不作为默认输入说明重复披露。需要理解输出时，依照工具定义及真实结果处理。
- 定义来自当前 context/profile 的冻结目录，不从 Skill 文本推测 schema，也不触发上游 tools/call。
- 未知名字、未授权 server 等按条目返回明确错误，不用其他工具代替，不执行任何业务操作。
- name 区分大小写，server/name 联合作为准确身份；两个 server 同名工具不合并。只做内建入口封装，不把 canonical MCP 名字改成哈希别名要求模型记忆。
- 批量读取可跨多个已授权 server；它是本地目录读取，不受“同一 server 一轮只能执行一个 MCP 调用”的业务执行限制。
- 整批超出配置预算时明确失败并提示拆批；单项本身超限则指出需调整该披露预算。不得静默截断定义或假称读取完整。

正常批量结果通过现有 observation 携带 `tools` 数组，各项回显 server/name，并含成功定义或类型化错误；部分名字失败不隐藏其他项的成功定义，但整批标明包含失败。模型只能依据成功项继续；批量 JSON 结构非法或整批超预算时拒绝整批。错误不得伪装成空 schema 或普通成功文本。

本期 read_tool 专门读取 MCP 的机器可读定义；程序/脚本的说明由现有 Skill/文件读取链路负责，避免为不同 CLI 发明不真实的 schema。

### 5.3 call_mcp_tool：固定执行入口

输入严格为 server、name、arguments，例如：

```json
{
  "server": "rea",
  "name": "analyze_javascript_application",
  "arguments": {"input_path": "/absolute/path/to/app", "detail": "summary"}
}
```

- server/name 使用原始准确标识，arguments 必须是对象；三个字段全部必填，拒绝额外顶层字段。无参数工具也显式传 `arguments: {}`；顶层禁止模型提供启动命令、环境、连接对象、授权、revision 或 owner token。原始 MCP schema 合法要求的同名业务字段仍可位于 arguments 内，不能被宿主误删。
- 调用前 Agent 应读取相应定义；“读过”不构成权限。后端每次仍核验 exact session identity、当前 profile、server grant、冻结 revision、run scope、call ID 和 registration token。
- 使用原始 inputSchema 校验 arguments。参数错误精确返回字段位置与原因，由模型下一轮纠正；不自动补参数、改名字、宽松解析或重放可能有副作用的调用。
- 一个模型 turn 的全部工具调用必须在任何执行前完成 preflight；同一 MCP server 的两次执行在 preflight 拒绝整轮，保留当前规则。检查实际 server，不因它们共用一个基础入口而漏检。
- preflight 覆盖通用入口的结构、目标授权、原始 schema 和同 server 冲突；这不承诺执行后的跨工具事务回滚。通过 preflight 的独立跨 server 调用仍可按现有单 stage 并发执行。

**Disclosure request preflight:** validate the complete browse/read envelope, configured page/batch limits and duplicate exact read identities before executing any tool in a mixed turn. Invalid requests reject the stage. The explicitly permitted per-item unknown-name/unauthorized-server read failures remain typed partial results; this rule does not turn them into stage-wide errors or promise rollback for runtime failures.
- 执行复用 MCPRuntime、受管理连接、现有超时与取消机制。不能通过隐藏旧别名或 exec_command 绕过 MCP 授权和状态隔离。
- 结果复用现有类型化成功/失败及 MCP 内容处理，保留真实 server/name 归属；canonical assistant call 与 observation 以基础入口名 call_mcp_tool 和匹配的 tool_call_id 配对。
- 现有 timeline/SSE 展示实际 MCP 目标及结果，不能让观察卡片只剩无法辨识目标的通用入口名；不引入新前端流协议。
- 即使 MCP server 自身有名为 read_file、call_mcp_tool 等工具，也只能作为 server/name 目标执行，不能覆盖基础工具或改变解析优先级。未披露的旧 MCP 直接别名不再是可执行入口。

固定入口的 schema 只描述上述通用结构；真正 MCP 参数的精确约束由 read_tool observation 与执行前原始 schema 校验共同保证。

## 6. 提示词、权限与缓存边界

### 6.1 初始前缀

- manager/basic 都只装配其基础工具与固定入口；三个新入口作为固定基础设施始终提供，不增加三个需要用户逐项勾选的 MCP 工具，也不因读取某个工具而增删。没有 MCP grant 时，browse_tools 返回空列表，read_tool/call_mcp_tool 拒绝未授权目标。有 Skill 的路径还需可使用现有技能/文件读取工具；缺少这些可选工具时明确无法走 Skill 路径，仍可走纯 MCP 浏览路径，不擅自扩大用户勾选的基础能力。
- 固定入口的说明只写通用规则，不嵌入 REA 或其他服务器的具体工具示例/目录。技能元数据同样经 list_skills observation 获取，不自动注入前缀。
- Remove complete MCP schema injection from legacy system prompts and concrete MCPToolProxy schemas from native tools. For each frozen profile, ordinary requests, tool loops, retries, fallbacks, and budget calculations must use that profile's same built-in/gateway schema set. Preserve the existing differences between coordinator, manager, and basic profiles; handoff must not grant the source profile the destination's external catalog.
- 选中 server 表示该 profile 获得调用授权，不表示向模型披露它的目录。后端仍完整发现并校验已配置 server 的目录；后端内存占用与模型上下文披露是两件事。
- coordinator 的既有路由能力不因此获得 MCP 调用权。不得把 basic/manager 的 server/tool 目录塞进路由说明、handoff 示例、运行时附录或错误中的“可用工具全集”。允许在工具 observation 中准确说明当前失败及后续发现方式。

### 6.2 持续稳定与既有 context

- Skill、目录、定义和工具结果都通过正常 canonical observation 追加；不升级历史角色、不删除或移动历史 calls/results。
- legacy_text 与 qwen35-native 分别遵守其已固定的 observation 方言；不得为本功能改写历史为另一套角色。
- “user's turn 中的 observation”指用户请求触发的正常工具结果，不是新建一条冒充用户输入的 schema 消息。native 继续使用带 name/tool_call_id 的 tool-role result；模板渲染的 user envelope 与 canonical API role 不混为一谈。
- 读取新工具不会扩充 native tools，也不会修改系统前缀。SGLang/vLLM 对相同逻辑请求保持相同消息与 schema 结构。
- 冻结快照增加内部披露协议标记 progressive_v1，并纳入配置 fingerprint；新 context 锁定该契约与目录 revision。公开 server 元数据 exposure_mode 改为 progressive，前端解析同步适配；现有 v2 工具选择请求字段保持不变。
- 原完整披露 context 不能静默切换前缀，也不能继续作为新协议的完整披露后门。识别到旧协议时阻止继续推理，明确提示新建 context；原记录仍可读取，Stop/清理仍可执行，不删除或重写历史。
- compact 继续遵守现有 cache-first、可靠 fallback 开关和成功替换边界。若 compact 后当前 memory 已不含完整定义，Agent 再次 read_tool；不把定义搬入系统前缀维持可见性。
- 本功能不增加历史裁剪例外。已启用的 tool_feedback_omission 仍按既有独立契约工作；某条定义 observation 已不可见时同样需要重新读取。

**已合法披露的 Skill/schema observation 必须保留在普通历史和 cache-first compact 源中。**“初始提示中不预填扩展工具资料”只约束 system/runtime/tool-definition 区的装配，不能据此从后续历史、compact 源、重试或 fallback 中删掉这些正文。成功 compact 的正常 memory 替换继续按原契约生效；后台缓存仍有定义不代表模型当前仍看得见。

这里讨论的是**资料放在模型输入的哪个位置、何时进入**，与隐私外传或数据泄露无关。首次请求：system/runtime 和 tools 只有内建规则及固定入口，历史里尚无自动载入的扩展资料；执行 read_skill/read_tool 后的请求：system/runtime 和 tools 不变，历史尾部新增完整 observation。该 observation 在后续请求里成为可复用历史的一部分，是预期行为；不能要求整个后续请求都“不含扩展工具资料”。

### 6.3 权限与隔离

- MCP 目录浏览、schema 读取和执行均按当前 profile 的冻结选择过滤，不能枚举未授权 server 或其他 context 的状态。普通 Skill/文件读取仍遵守其原有权限，不把全体 Skill 强行绑定到 MCP server。
- manager/child、不同 child、普通 context 继续拥有各自的 MCP 连接与业务状态；子级权限不得超过已有父级授权。
- Upstream setup/restart advice does not override this repository's lifecycle rules. Migration does not run `rea setup`, modify other clients, or automatically grant executable access. Any necessary CLI allowlist change must name the required executable explicitly, as specified in Section 7.
- 同一份 Skill 可能同时介绍 MCP 和 CLI。host 的通用内建说明须解释：MCP 操作经 read_tool/call_mcp_tool，本地 CLI 仅在现有权限内经 exec_command；不能因原文说“工具未出现”而自动安装或切换其他客户端。没有逐项原生 MCP tools 正是正常披露状态，不等于 MCP 连接丢失。
- Stop、超时、断连、目录变化、删除和 shutdown 继续使用既有真实终结与 mcp_state_lost / mcp_catalog_changed 语义；不自动重连、重开目标或重放调用。

## 7. REA 文件迁入与配置

**Skill 必须迁入，MCP 运行包仅在必要时迁入。**上一版把后者写成默认整体迁移，超出了用户的条件要求，本版予以纠正。当前已确认的问题是外部 REA Skill 不在本仓库的发现目录；现有 MCP 运行包已有可用连接证据，不能仅为“路径看起来统一”强制复制整套依赖。

以下为目标位置与条件，迁移时验证实际内容，不通过重新下载 latest 改变版本：

| 内容 | 仓库内目标 | 要求 |
|---|---|---|
| 安装包内全部 REA Skill | backend/skills/<原 Skill 目录名>/ | 当前为 reverse-engineer-anything；完整保留 SKILL.md、references 和附属资源，不建立缩略入口 |
| REA npm 安装目录与必要依赖（如需） | .local/mcp/rea/ | 仅在必要性检查确认需要时迁入；保留 node_modules、package manifest/lock、scripts、dist、bridge 等相对布局 |
| Node 运行时及可选分析引擎 | 保持已有受支持安装 | 不复制 Node、Ghidra、JDK 或其他大引擎，不顺带安装/升级 |

实施前核对：迁入后的 Skill 是否引用必须保留相对布局的程序/脚本或本地资源；这些材料是否已被本仓库的现有读取/执行链路正确访问；保持外部 MCP 运行包是否妨碍用户要求的仓库内使用。确有缺项时迁入所需文件及其依赖；若启动包依赖整套 npm 布局，则整体迁入，不能只搬一个 rea.mjs 导致 dist/bridge/依赖丢失。证据不要求迁入时，保留可用外部 runtime，并在实施结果中明确说明。本规格不新增“所有 MCP 必须 vendor 到仓库”的通用政策。

迁移要求：

1. 保持当前已验证 rea-agents@6.8.0。Skill 与实际使用的运行包必须来自同一发布版本；不能把 Skill frontmatter 的内部版本号误当 npm 版本。文件、目录、引用和可执行位逐项核对；禁止修改上游源码或用指向旧外部目录的 symlink 代替要求迁入的文件。
2. 保留上游主 Skill 原文；现有 read_skill 的既有占位符替换继续适用，不因该 Skill 大而删节。相对 references 在仓库内可读取。
3. 若目标路径已有文件，先核对内容，不能覆盖不一致的本地修改。迁入、配置切换与验证完成前保留旧外部安装作为回退来源；清理旧目录不是本期必需动作。
4. 更新 config/config-overall.yaml 实际选择的 agent-operation YAML；当前为 config/config-agent-operation.yaml。添加 skills 关联与 disclosure 预算，保留已验证 Node command。只迁 Skill 时，继续使用原有 MCP args/cwd；不能无故改变已验证的进程工作目录。
5. 如果运行包迁入 .local/mcp/rea/，REA args 改为 `[.local/mcp/rea/node_modules/rea-agents/scripts/rea.mjs, mcp]`，cwd 显式设为项目根 `.`。相对 argv 由固定 cwd 解释，不依赖后端启动目录，也不增加 shell 展开。无论是否迁入 runtime，都保留现有 compact 输入 / full 输出 schema profile、超时与大小限制；REA compact schema profile 与 LLM memory compact 是两回事。
6. 先给 .gitignore 增加根锚定规则 `/backend/skills/reverse-engineer-anything/`；如 runtime 确需迁入，再加入 `/.local/mcp/rea/`。如实际安装包存在其他 Skill，逐个加入对应原目录规则。不得忽略整个 backend/skills 或 config/docs，也不把本仓库新增的框架实现和测试一起忽略。
7. 配置和规格可版本管理，迁入的上游 Skill、依赖、脚本与生成缓存不可随之提交；不写入用户 home 路径、凭据或私有安装信息。仓库自身使用文档记录固定版本和恢复方法，忽略规则不等于新 checkout 会自动拥有这些材料。

若运行包迁入，其自带 Skill 副本只作为上游包内容保留；技能发现仅注册 backend/skills 中的副本，避免同名双重发现。这里的“挪入”以实际工作副本和配置指向仓库内材料为准；验证前保留外部旧副本不等于仍在使用它，也不授权删除与本项目无关的安装。

Skill 的本地相对 references/资源应随目录完整迁入；指向上游网站的链接不被伪装成已经迁入的本地文件。Skill 里披露的 CLI 如需执行，只针对确有需要的命令核对现有 allowed_executables；确需新增时用准确路径或现有 `{skill, path}` 引用，禁止放开通用解释器、shell、npx 下载或整个目录作为替代。仅使用 MCP 不需要把 Node 另行授权给普通 exec_command。

.gitignore 只影响未跟踪文件，不会把已跟踪文件自动移出索引；如存在此情况，实施时明确报告，任何追踪状态检查/调整仍须依 AGENTS.md 另获 git 命令许可。迁入的上游材料不可用是新 checkout 的可诊断部署状态，不能因此静默退回完整披露或联网安装。

披露相关的重要预算放在同一 agent-operation YAML 的 mcp.disclosure 中：browse_page_size 默认 32、read_tool_max_batch_size 默认 16、max_observation_bytes 默认 262144。要求为正整数；大小按 browse_tools/read_tool 返回 JSON 的 UTF-8 字节计，拒绝超限而非截断，不改变实际 MCP 执行结果的既有大小契约。该配置不允许开启外部工具预填或 full 披露回退。Skill 正文完整读取沿用技能工具契约，不受这三个 MCP 目录/定义预算裁剪。

配置解析器需显式接受并验证新字段：缺失 disclosure 使用上述默认值；未知键、非正整数或 bool 作为预算均拒绝。servers[].skills 必须是去重的非空字符串数组或空数组，按准确 Skill 名验证。配置在后端启动时加载，不做热修改；文档关联、目录、披露协议和基础入口集合参与冻结配置兼容性判断，不由模型参数决定。

## 8. 实现边界与可自行决定的细节

按现有符号定位：backend/tools/skill_ops.py；backend/agent/{tool_configuration,mcp_tools,local_llm_model}.py；agent_runner.py 的 profile 装配、process_tool_calls、预算/compact 相关调用；backend/mcp/{config,catalog,contracts,runtime,transport}.py；相关 YAML 和 .gitignore。

复用既有目录、schema validator、capability 和 runtime；不要另建 REA 特例执行器。前端保留 manager/basic 按 server 选择的交互，只做 progressive 元数据、固定入口兼容和现有结果展示所需适配；不增加三个通用入口勾选项、单工具选择器、安装市场或搜索 UI。

同步更新 `docs/how-to-use-mcp.md` 与当前 YAML 注释，使其解释“选中是授权、读取才披露”；旧规格仅在本文件已列范围内被取代，旧的历史验收数据不改写成新方案已经通过的证据。自动化测试使用可版本管理的无 Skill/MCP fixtures；真实 REA 验收依赖本机迁入材料，缺失时明确说明未执行，不能只凭 fixture 声称真实验证通过。

实现者可决定通用入口放在哪个现有模块、helper 的拆分、内部缓存结构和测试夹具组织；必须保持上述接口字段与行为。不得借此新增业务分类维护系统、自动生成 SOP、改动依赖包源码或调整 compact 延迟参数。

## 9. 验收标准

1. **初始提示中不预填扩展工具资料**：给 Skill、外部 description、参数帮助与 CLI 文档放入独特标记；首次真实模型请求的 system/runtime 和原生 tools 不含这些标记或具体 MCP schemas。执行读取后，再检查这些区域仍不含标记，而 canonical observation 及后续普通/compact 请求的历史部分确实包含完整读取结果。覆盖 legacy/native、manager/basic、路由/handoff 和 fallback；不能只搜整段请求字符串或用源码正则判断。
2. **完整 Skill**：选择 REA Skill 后，observation 完整包含主文件首尾与正文；references 可继续读取。首个请求不得自动加载主文件，也没有每 MCP 简短入口替代品。
3. **SOP 主路径**：list_skills/read_skill → 批量 read_tool → call_mcp_tool → 使用真实结果继续；可从 observation 获取明确 server 关联，不强制先 browse_tools，不额外发送未请求的工具定义。完整 Skill 自带的其他工具说明仍按原文保留。
4. **无 Skill 兜底**：使用没有 SKILL.md 的 MCP fixture，仅经目录分页 → read_tool → call_mcp_tool 完成操作。目录条目只有 name/description，无 arguments schema/展开帮助；专门覆盖工具级 description 混入参数教程的情况；验证空目录、无描述、分页末尾及非法/过期 cursor；无关键词或向量匹配路径。
5. **参数保真与整轮 preflight**：覆盖嵌套 schema、本地引用、required/enum、错误字段、未知名字、未授权 server、读定义超限、同 server 双调用及与其他基础工具混合调用；失败时不发生任何本应被整轮拒绝的业务执行。
6. **固定集合与历史稳定**：发现/读取新定义前后，模型基础工具 schema 集合不变，旧消息不变，仅追加真实 calls/observations。compact 后可重新读取；旧完整披露 context 明确要求新建，原历史不被删除。
7. **生命周期回归**：真实 runtime 验证同 context 状态延续、不同 context/child 隔离、目录漂移、Stop/超时/删除/shutdown、有界清理和 state_lost；不得因通用入口绕过现有绑定。
8. **两路由与 provider**：Text/Vision × Agent 的共享设置与调用链可用；普通 Chat 不获得 Agent 扩展工具。SGLang/vLLM、legacy/native 使用等价披露与参数结构，不改变媒体能力判定。
9. **真实 REA**：仓库内 Skill 可被读取，实际选用的 MCP 运行包经 YAML 正常发现；选中的 229 工具全部仍在后端目录中可访问，但不预填模型。完成有界的 JavaScript 分析及 Evidence 后续查询，并确认实际工具归属、错误和清理结果。测试须经过模型协议解析 → process_tool_calls → 通用入口 → 真实 runtime，不能只直接调用私有 helper。
10. **文件与配置**：明确记录运行包是否需要迁入及依据；从不同后端启动目录验证实际使用的入口可解析。Skill 与 runtime 同一发布版本、所需资源齐全；已迁入材料的活动引用切到仓库内，未要求迁入的有效外部安装不被误删。忽略模式精确覆盖迁入材料。任何 git 命令须另依 AGENTS.md 取得许可，不以本规格代替许可。
11. **同名与广义工具**：两个 server 的同名工具互不混淆；与内建函数同名的 MCP 工具不能覆盖内建入口；Skill 仅有脚本而无 MCP 时仍可按原有读取/执行链路工作，脚本帮助不自动进入系统提示，读取文档不新增执行授权。

本期成功标准是实际请求遵守渐进披露、功能与生命周期回归通过；不要求重新证明约 90,000 tokens 的既定基线，也不承诺固定的节省百分比。

## 10. Implementation planning and collaboration language

All subsequent implementing plans, implementation plans, coding plans, and primary-agent/subagent communications must be written entirely in English. Preserve existing Chinese text that is already correct; use precise English for critical contract clarifications when needed.

The primary agent authors and audits this SPEC against the conversation. A separately prompted subagent review is not a substitute for that review. This revision was reviewed by the primary agent without delegating the SPEC audit.
