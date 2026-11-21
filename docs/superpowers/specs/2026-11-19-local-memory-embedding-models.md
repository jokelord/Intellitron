# 本地记忆可配置编码器

`embedding.local_model_path` 接受项目相对路径、绝对路径和 `~` 路径。运行时使用现有 `.sglang` 中的 Transformers 和 PyTorch 在 CPU 离线加载可由标准 `AutoModel` 与 `AutoTokenizer` 打开的本地文本编码器。路径配置可以指向已下载的模型目录。仓库部署配置选中现有 Harrier OSS v1 0.6B，使用末尾有效 token、L2 归一化、检索查询指令和原始文档文本。

配置支持 `dimension: 0` 自动使用模型输出维度，正值用于固定并核验维度。`pooling` 支持 `auto`、`mean`、`last_token` 和 `cls`。`query_prefix` 与 `document_prefix` 可显式指定，空字符串表示空前缀。自动模式从标准 Sentence Transformers pooling 和 prompt 元数据读取支持的设置，普通 Transformers 目录可用显式配置。`max_input_tokens` 限制实际编码输入，文档切分和查询预检使用所选 tokenizer、前缀和上下文边界。部署值保留当前检索预算。

模型身份包含实际 artifact 内容、有效维度和编码设置。直接使用本地权重时流式校验实际内容并计算身份，跳过 clone 的版本控制元数据和缓存。配置了固定上游版本的旧工作流继续校验 artifact manifest。旧 E5 的等价配置保留其 fingerprint。新身份创建独立 collection generation，旧库按自己的真实维度恢复，新库完整建成后再原子切换 manifest。模型损坏或配置不兼容时沿用降级状态。

验收使用合成语料和独立临时索引，验证 Harrier 实际加载、1024 维 L2 输出、与官方示例相同的池化、任意模型路径配置、旧 384 维代迁移、重启复用、错误降级和 Chat／Agent 既有路径。
