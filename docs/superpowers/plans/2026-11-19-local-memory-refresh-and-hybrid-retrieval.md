# 本地记忆增量刷新与混合检索实施计划

目标和兼容边界见[设计](../specs/2026-11-19-local-memory-refresh-and-hybrid-retrieval.md)。沿用 Python、离线 E5、原生 zvec、单 owner executor 和 manifest/journal 协议。

1. 通用词项与原生 BM25。新增共享词项分析，扩展 `ZvecStore` 及测试。以不同书写格式的数值标识、专有名词、一般词项及原生版本预过滤验证。这一步独立于语料和服务层。
2. 增量刷新和状态发布。修改 `corpus.py`、`local_memory.py`、`config.py` 及 YAML。覆盖后台新增、改写和删除，无变化不重写，运行期隔离恢复，持久化后遇到异常的日志，关闭与重试。延续启动扫描和 journal 恢复契约。
3. 接入混合排序。将词项版本纳入索引 fingerprint，在 `MemoryCorpus.search` 统一核验两个候选渠道，服务按可配置融合分选种子。验证旧索引迁移、仅由词面召回的记录、改写后的向量召回和引用顺序。
4. 更新使用说明。核对配置、终端状态和升级时的索引构建。运行后端定向套件与真实 E5 合成语料验证。
