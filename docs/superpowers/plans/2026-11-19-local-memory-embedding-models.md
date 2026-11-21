# 本地记忆可配置编码器实施计划

详见[设计](../specs/2026-11-19-local-memory-embedding-models.md)。使用现有 `.sglang`、Transformers、PyTorch 和 zvec。

1. 通用编码器和配置。实现本地 artifact 校验与身份、池化和前缀配置、动态维度、模型长度约束以及 Harrier 部署配置。验证本地路径、旧 E5 身份、流式检查和编码行为。调整显式准备工具和使用文档。
2. 接通服务和索引。令查询预检和 Markdown 切分使用编码器实际前缀及限制。恢复按已有 collection schema，发布新代按实际向量维度。用临时库测试跨维度迁移和重启复用。
3. 使用磁盘上的真实 Harrier 权重进行 CPU 编码和 zvec 集成测试。验证模型文件、配置生效情况、查询耗时与测试套件。
4. 用 `uv` 升级 zvec 至 v0.8.1，核对 ARM64 wheel 校验和、已有 0.7.0 collection 的兼容性、依赖 pin 与上游许可文本。
