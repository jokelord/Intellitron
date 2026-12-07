# Agent 本地记忆使用说明

本地记忆默认在 zvec 中结合本地编码器生成的语义向量和 BM25 词项，也支持纯向量排名。源文件是用户维护的 `.md` 或 `.txt` 文本，扩展名不区分大小写，支持 UTF-8 及下述常见文本编码。Web text/vision 两页普通 Chat 与 Agent 模式共用默认关闭的“本地记忆”开关。开启后只影响之后发送的普通顶层消息，不重写已有历史。普通 Chat 支持已按 2026-10-16 扩展要求实现并通过专项验证。

## 首次准备

如果尚未创建 `.sglang`，先按 [README 的本地 SGLang 环境](../README.md#1-本地-sglang-环境)准备 Python 环境和依赖。

本功能复用 `.sglang` 中已有的 Transformers 和 PyTorch。向量与词项索引使用 `zvec==0.8.1`，文本编码推断使用现有的 `charset-normalizer==3.5.1`。两者均列在 `requirements/requirements_for_sglang.txt`。

### 1. 手动下载 Harrier

本仓库默认使用 Microsoft 的 Harrier 0.6B。它是面向检索的小型多语言文本编码器，支持中文，输出 1024 维向量。完整下载约 1.21 GB。[Microsoft 模型说明](https://huggingface.co/microsoft/harrier-oss-v1-0.6b)、[模型文件列表](https://huggingface.co/microsoft/harrier-oss-v1-0.6b/tree/main)

在项目根目录运行以下命令，把完整模型下载到仓库默认配置的位置。

```bash
.sglang/bin/hf download microsoft/harrier-oss-v1-0.6b --local-dir models/embeddings/harrier-oss-v1-0.6b
```

如果 `.sglang/bin/hf` 不存在，但已安装 `uv`，可将命令开头的 `.sglang/bin/hf` 换成 `uvx hf`。部署机器无法联网时，可在另一台机器下载后复制完整目录。[Hugging Face CLI 下载说明](https://huggingface.co/docs/huggingface_hub/en/guides/cli#download-to-a-local-folder)

下载完成后，目标目录应直接包含 `model.safetensors`、`config.json`、`tokenizer.json` 和 `tokenizer_config.json`。保留 `1_Pooling/config.json` 和 `config_sentence_transformers.json`，默认配置用它们识别末尾有效 token 池化和检索查询前缀。

### 2. 确认路径并离线验证

按上一步下载到默认位置时，现有 `config/config-local-memory.yaml` 已可使用。若你把模型放在其他位置，只修改该文件中已有的 `local_memory.embedding.local_model_path`，可填写项目相对路径、绝对路径或 `~` 路径。模型目录须能由标准 Transformers `AutoModel` 和 `AutoTokenizer` 离线加载。改用其他模型时，可在 YAML 中明确指定池化和前缀。仅有 CPU 的机器可把同一段的 `device` 设置为 `cpu`，保留 `dtype: auto`。

手动下载流程省略 `model_id` 和 `revision` 两项。回到项目根目录，在 YAML 选定的设备上离线试编码一次。

```bash
HF_HUB_OFFLINE=1 .sglang/bin/python scripts/prepare_local_memory_model.py
```

默认 Harrier 验证成功会输出 `Local encoder validated (1024 dimensions).` 后端启动和用户消息检索均只加载本地文件。缺少模型、文件校验不符或环境不兼容时，记忆状态会显示 `degraded`，普通 Agent 仍可使用。

### 3. 验证首次检索

1. 在默认源目录 `memory/agent-local/` 新建一个 UTF-8 的 `memory-smoke-test.md`，写入「蓝色航海日志放在松木抽屉里。」
2. 按[编辑与启动](#编辑与启动)启动后端，等终端显示「本地记忆加载完成」。
3. 在网页顶栏的思考模式按钮旁打开「本地记忆」，发送「蓝色航海日志放在哪里？」随后展开该条用户消息下方的「本地记忆」面板，确认能看到测试原文。

### 可选：联网准备固定版本

需要固定上游版本时，在 YAML 的 `local_memory.embedding` 中成对设置 `model_id` 和 `revision`，并在项目根目录运行准备命令。目标目录没有校验记录时，命令会联网下载指定版本，写入权重、模型配置和 tokenizer 的 SHA-256 校验记录 `artifact-manifest.json`。已有记录时，命令复核记录与实际文件。使用固定版本模式启动后端时，配置中的 `revision` 和实际文件都须和校验记录匹配。

```bash
.sglang/bin/python scripts/prepare_local_memory_model.py
```

如果设置了当前 HTTP 客户端不支持的 SOCKS `ALL_PROXY`，而 `HTTPS_PROXY` 已是可用的 HTTP 代理，可在这次联网准备命令中临时移除 `ALL_PROXY`。

```bash
env -u ALL_PROXY -u all_proxy .sglang/bin/python scripts/prepare_local_memory_model.py
```

## 编辑与启动

将 `.md` 或 `.txt` 文件放在 `memory/agent-local/`，可以使用子目录；`.MD`、`.TXT` 等大小写形式同样支持。建议每份文档聚焦一类真实偏好、约定或已确认事实，标题简洁清楚，也可放纯文本长文。源目录内所有受支持文本文件都属于检索语料，不要放本功能的说明文档。其他文件格式不自动转换。

支持 ASCII、UTF-8（含 BOM）、GBK、GB18030、Big5、ISO-8859-1、Shift_JIS、EUC-KR、UTF-16 LE/BE。默认 `decoding.encoding: auto` 优先识别 BOM，再尝试严格 UTF-8，之后仅在受支持编码中推断。编码器始终接收解码后的 Unicode 文本，源文件字节保持原样；CRLF、原有字符和正文中的字面 `�` 保留，不用忽略错误或替换字符的方式掩盖解码失败。

自动识别是尽力推断，不能保证区分所有编码，尤其是很短的旧编码文本或不带 BOM 的 UTF-16：同一串字节可能在多个编码下都合法。已知编码时可指定全局策略，或使用精确文件路径覆盖：

```yaml
decoding:
  encoding: auto
  overrides:
    notes/example.txt: gb18030
    notes/another.txt: utf-16-le
```

覆盖路径相对配置的源目录，必须与实际路径大小写完全一致；只允许受支持的 `.md`/`.txt` 相对路径，不支持通配符，也不扩大读取范围。单文件覆盖优先于全局策略；编码别名会规范化。全局显式 `utf-16` 要求 BOM；无 BOM 文件使用 `utf-16-le` 或 `utf-16-be`。兼容的 BOM 会移除，冲突或损坏的 BOM 不回退成另一种编码。检测到二进制控制字符或无法可靠解码时跳过该文件；短文本推断错误时应使用覆盖，不应降低相似度阈值补偿乱码。

```bash
scripts/4_start_backend.sh
```

后端先提供健康服务。脚本派发 SearXNG 启动尝试后开始后台同步，SearXNG 的就绪状态不影响记忆建库。编码器加载及首次建库期间，普通请求会使用原始用户消息。建库成功后，后端终端会显示「本地记忆加载完成」，并报告文件、片段及 manifest 变更数量。直接运行 uvicorn 也会在 lifespan 就绪后后台同步。

交互式终端的进度条统一按阶段展示本地记忆的编码器加载与文件索引（切分文本、向量编码、写入索引），并显示已处理数量、总量、速率和预计剩余时间。输出重定向时使用低频进度日志。

部署配置使用 `embedding.device: cuda`、`embedding.dtype: auto` 和 `embedding.batch_size: 128`。在 Thor 上用 Harrier BF16 编码一批 128 个各 320 token 的合成片段，PyTorch 峰值实际分配约 2.14 GiB，分配器峰值保留约 2.64 GiB，均包含模型权重。实际用量随批内最长序列、编码器和精度变化。若编码时 CUDA 内存不足，当前进程缩小批次后重试，沿用同一设备和精度。仅有 CPU 的机器可显式设置 `device: cpu`、`dtype: auto`，并按吞吐需要调整批量。

同步处理 `.md` 与 `.txt` 的新增、修改和删除，未变化文件不重新编码。内容 hash 可以检测保留/回退 mtime 的修改。将文件从 `.md` 改名为 `.txt` 视为旧路径删除、新路径新增，旧向量精确移除，已有对话中的引用仍保留。生成的 zvec 索引、manifest 和恢复 journal 位于 `data/agent-local-memory/`，不要手动改其中单个文件；源文本始终保留为用户可维护原文。

较大文本可产生超过 1024 个块，写入 zvec 时会按 SDK 单次写入上限拆批；一个文件全部批次成功并落盘后才发布该文件的新 manifest 记录。拆批不会把未完成文件提前变成可检索版本，失败后沿既有 journal 恢复流程处理。

每轮同步结束后，后台默认等待 15 秒再检查源目录。运行期间新增、编辑或删除文件会自动同步。新版本提交前，检索会跳过已经变动的旧内容。如果恢复成已提交的原始字节，重新核验通过后即可检索。设 `indexing.refresh_interval_seconds: 0` 可只在启动时同步。设 `sync_on_startup: false` 可关闭源目录同步并继续使用兼容的已建索引。

已经接受进对话历史的引用不会被撤销。2026-10-16 的纯正文引用修订只适用于新请求，旧尾部保持原字节，不静默迁移。测试完全不含旧来源元数据的上下文时，可新建 context；也可按原有方式手动 compact，但本功能不会为此自动修改历史。

## 热开关与发送

开关保存在现有 `llm-chat-settings` 浏览器缓存。关闭时跳过本轮检索。开启时由 backend 根据原始消息文本查询。匹配结果作为当前 user 内容的引用尾部，附带原文片段和必要的连续性标记；当 `retrieval.include_source_paths: true` 时，说明文字末尾还会附带去重后的匹配片段原始文件路径，方便 Agent 按需用 `grep` 检索原文（省略该项时代码默认 `false`，不附带路径）。来源行号和分数留在服务内部。用户原始问题和记忆正文里本来写有的路径保留。用户聊天气泡仍显示原文，其下方的“本地记忆”面板可展开查看本轮实际注入的正文片段，顺序和内容与通过预算筛选的冻结结果一致。

浏览器队列、语音、模板在实际发送时读取当前开关。由 backend 执行的 Cycle 在启动循环时固定该开关，之后每条计划消息分别检索；运行中的循环不随浏览器开关变化，新循环读取新设置。工具步骤、child dispatch、Answer Now 和 compact 不发起额外检索。

普通 Chat 在后端保存每轮实际接受的模型内容，后续发送及 compact 使用该 canonical 快照，不会从展示气泡重新构造已注入历史。首次开启保留实际发送过的历史窗口，不带回更早的 UI 消息；从 Agent 或旧对话转入新 Chat 时，仅初始化本次准确提交的前缀，刷新后通过服务端窗口引用恢复。用户气泡下方的记忆面板绑定精确 Chat 用户轮次，实时和 Hub 恢复采用同一正文快照。手动 compact 使用当前 Chat context，成功后替换旧前缀并保留当前用户气泡。原始初始化前缀独立保存，关闭记忆、无匹配、请求错误或 Stop 不会令它丢失；未被接受的记忆尾部不会写入历史。

Vision 使用本轮文本查询，没有文本的纯图片消息跳过检索。图片处理和历史图片省略遵守既有规则。查询长度由编码器和 `embedding.max_input_tokens` 约束，计算时包含前缀和特殊 token。超长时跳过检索，原始用户消息保持完整。

## 参数与诊断

编辑 `config/config-local-memory.yaml` 后重启 backend；运行中的服务不持续监听 YAML。下表列出当前仓库 YAML 值，省略配置时的代码默认值另行注明：

| 配置 | 当前 YAML 值 | 用途 |
|---|---:|---|
| `enabled` | true | 启用后台服务，与 Web 开关分开 |
| `sync_on_startup` | true | 启用启动和运行期的源文件同步 |
| `decoding.encoding` | auto | 全局解码策略：自动识别或显式受支持编码 |
| `decoding.overrides` | {} | 相对源目录的精确文件路径到显式编码映射 |
| `embedding.local_model_path` | `models/embeddings/harrier-oss-v1-0.6b` | 项目相对路径、绝对路径或 `~` 路径 |
| `embedding.device` | `cuda` | 使用当前 CUDA 设备，或配置 `cuda:0` 等显式设备及 `cpu` |
| `embedding.dtype` | `auto` | 原生支持 BF16 的 CUDA 设备使用 BF16，其余使用 FP32。CUDA 可显式指定 `bfloat16`、`float16` 或 `float32` |
| `embedding.batch_size` | 128 | 编码时单批的片段上限 |
| `embedding.dimension` | 0 | 自动使用模型维度，正整数用于核验预期维度 |
| `embedding.pooling` | auto | 读取模型元数据或显式设为 `mean`、`last_token`、`cls` |
| `embedding.query_prefix` / `embedding.document_prefix` | null | 自动读取标准 prompt 元数据，空字符串显式关闭相应前缀 |
| `embedding.max_input_tokens` | 512 | 实际编码输入上限，同时受模型限制并计入前缀和特殊 token |
| `chunking.max_chars` | 200 | 每块 Unicode 字符数上限，代码默认 1000 |
| `chunking.overlap_chars` | 2 | 相邻片段的重叠字符数上限。实际重叠最多为前一块长度的一半，并受 token 预算限制。代码默认 120 |
| `chunking.max_tokens` | 320 | 分块的 token 上限，包含前缀和特殊 token，同时受编码器上限约束 |
| `retrieval.ranking_mode` | `hybrid` | `hybrid` 或 `混合排名` 结合 BM25 和向量排名，`vector` 或 `纯向量排名` 使用余弦相似度排名。省略或填写无效值时采用 `hybrid` |
| `retrieval.min_similarity` | 0.38 | 当前 Harrier 部署的语义候选余弦下限，旧 E5 代码默认 0.80 |
| `retrieval.candidate_k` | 200 | 每个检索通道从 zvec 取回的候选数，上限为 100000 |
| `retrieval.lexical_weight` | 1.75 | 混合排名下的词面权重，语义权重固定为 1.0。代码默认 1.0，设为 0 时只查询语义通道 |
| `retrieval.min_lexical_coverage` | 0.25 | 仅靠词面进入候选所需的查询特征覆盖比例，按去重后的特征数计算 |
| `retrieval.fusion_rank_constant` | 1 | 倒数排名公式的常数，数值越大，前后名次的权重差异越小 |
| `retrieval.top_k` | 20 | 邻接扩展前的直接命中种子数上限 |
| `retrieval.adjacent_distance` | 2 | 同文件同版本中向种子两侧各扩展的块数；非负整数，0 仅保留种子 |
| `retrieval.include_source_paths` | true | 是否在引用尾部说明文字中附上匹配片段的去重原始绝对路径，便于 Agent `grep` 原文；代码默认 `false` |
| `retrieval.clear_historical_memories` | false | 是否在每轮检索本轮记忆的同时清除上下文中历史轮次已注入的记忆；默认 `false` 以保持 prefix cache 稳定 |
| `retrieval.max_injected_chars` | 12000 | 整个引用尾部字符上限。省略此项时，数据类默认值为 6000 |
| `retrieval.timeout_ms` | 4000 | 包含排队、编码、验证和组装的等待预算；代码默认 1500ms |
| `indexing.refresh_interval_seconds` | 15 | 两轮后台检查之间的等待秒数，0 只在启动时同步 |
| `indexing.max_files` | 256 | 扫描文件上限 |
| `indexing.max_file_bytes` | 2097152 | 单个源文件字节上限 |

`max_chars` 和 `max_tokens` 同时生效，中文与英文的实际 chunk 长度可能不同。编码器会校验完整片段的 token 数。相邻片段的重叠上限取 `overlap_chars` 与前一块实际字符数的一半（向下取整）中的较小值。如果达到这个上限会让下一块无法在 token 预算内包含新内容，切分会进一步缩短重叠。改变 `max_chars` 会影响切分边界、块数和向量值，每个向量的维度由所选模型决定。切分参数和算法版本、解码策略、模型文件实际内容、有效编码设置以及词项索引版本均纳入索引 fingerprint。下次启动检测到变化时，会重新切分并编码全部源文件，构建新 collection generation。编码别名变为等价名称不重建。只变更单个文件的原始字节编码而策略不变时，按内容 hash 局部更新该文件。全部成功后才原子发布完整新 manifest。构建失败会保留旧 manifest，新配置下检索暂不可用。仅改邻接范围、检索阈值、融合参数或其他检索参数不重新编码。相同配置再次启动会复用未变化文件。

邻接扩展只沿同一源文件当前 revision 的原文 ordinal（从 0 开始）进行，边界限制在 0 到该文件最后一块。各区间取去重并集，不跨文件。例如命中 `[1,8,9,18,19,33]`、距离为 2 时，若该文件至少有 36 块，扩展结果为 `[0,1,2,3,6,7,8,9,10,11,16,17,18,19,20,21,31,32,33,34,35]`。融合后选出种子，邻块作为上下文一起加入。同一块只注入一次，不改写块正文，也不裁掉切分时已有的字符重叠。不同来源按最强种子的相关性分组，同组按原文顺序排列。

预算会计入整个引用尾部、JSON 编码和模型上下文。超出 `retrieval.max_injected_chars` 或模型上下文上限时，先对全部种子统一把扩展距离逐级降到 0，每次尝试完整的扩展并集。仍超限时移除最弱种子，保持距离 0。较大的 `top_k` 可能因此留下分散的种子，在显示上相邻的两条引用也可能来自原文的不同位置。

模型引用使用简洁英文包裹说明（`[Local memory reference: ...]` 与 `[End of local memory reference]`），遇到跨文件、跨版本或原文片段序号跳跃时，会插入一行 `[Non-adjacent excerpt]`，标记也计入预算。网页面板仍只展示逐项对应的正文片段。原始问题、历史和单块正文保持完整，零块就发送原文。启用 `retrieval.clear_historical_memories: true` 后，每轮开启本地记忆的新请求通过 provider 接纳屏障时，会自动清除当前上下文里之前轮次已注入的记忆尾部（不影响前端已展示的本地记忆面板），同时使旧 compact 缓存快照失效。

纯向量排名按余弦相似度选择候选。切换 `retrieval.ranking_mode` 后重启 backend 即可沿用现有索引。默认的混合排名使用同一套 Unicode 归一化、分词和短词序特征处理原文和查询。两个通道分别排序，再按 `通道权重 / (名次 + fusion_rank_constant)` 累加同一片段的贡献。仅由词面召回的片段须达到词项覆盖阈值，已通过余弦阈值的片段也能从词面匹配获得排名贡献。词面通道暂不可用时继续使用语义结果。模型引用和界面展示继续使用源文本片段。

语义分数分布随编码器变化。当前 YAML 的语义阈值 `0.38` 和词面权重 `1.75` 基于默认 Harrier 模型的合成语料查询，作为部署起点。换模型后可在 YAML 中调整这两项，并用实际相关和无关的问题核对。两个通道都无合格候选、队列满、检索超时或上下文预算不足时直接发送原文。路由模式需要验证后续 profile 的真实提示词与工具 schema 预算。若未来 MCP schema 无法预先确认，则跳过本轮记忆注入，普通 Agent 照常执行。

`/config.local_memory` 显示实际服务 snapshot 的 `available/status/indexed_files/indexed_chunks/last_sync/error_code/applied`。状态包括 disabled、waiting_startup、indexing、ready、degraded；不返回记忆正文或绝对路径。具体错误类别和统计在 backend 日志，不注入模型。记忆面板使用独立显示快照，不解析模型提示词或重新读取文件，也不显示内部来源元数据；该显示快照只为新轮次生成，不从旧历史反推补齐。前端展示内容不会再次进入模型消息。

终端会在首次就绪时打印“本地记忆加载完成”，运行中提交变更时打印“本地记忆同步完成”。摘要包含文件数、片段数和 manifest 的新增、更新、删除计数。无变更的后台检查保持安静，manifest 内容也不重写。同步中途失败时，摘要会标明状态和失败类别，并统计该轮已经提交的变更。启用后台检查时，后续轮次会重试可恢复的失败。

源目录缺失/不可读、扫描不完整或超过资源上限不会被解释为所有文件删除。符号链接、越界路径、解码失败和读取中变化的文件会跳过。多 backend worker 不能共享可写 zvec collection；保持单 worker。

`manifest.json` 的读写上限为 64 MiB，每条恢复 journal 的读写上限为 16 MiB。超过上限的写入会保留上次已提交的记录，服务状态报告 `state_size_limit`。后端打开 zvec collection 前检查其目录和已有文件，拒绝符号链接和特殊文件。zvec SDK 按路径打开索引，运行期间请避免外部程序改动派生索引目录。

启用源目录同步时，升级后的首次启动会将按 v2 算法切分的索引重建为新一代。已有 manifest 和索引代会保留到新一代完整发布，后续启动复用已发布的新索引。`sync_on_startup: false` 时，匹配当前配置的旧索引仍可查询，已有 BM25 索引的旧库也支持混合检索。变更 encoder artifact、切分参数或解码策略也会建立新的 collection generation。普通文件增删改只局部更新。`embedding.batch_size` 只调整编码批量，修改它可复用同一版本的已有索引。损坏 manifest/collection 会降级并保留数据供诊断，不自动删除源文件。

自动化开发与验证只使用临时目录中的合成 Markdown/纯文本和独立测试索引，不读取、列出或遍历仓库实际 `memory/agent-local/` 及真实索引目录。需要用私人记忆校准相似度与切分参数时，由用户本人执行和观察结果。
