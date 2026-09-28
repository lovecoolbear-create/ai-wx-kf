# rag · 混合检索知识库

对应架构图：C·生成层 QA 分支依赖

## 技术选型（已定稿）

- **稠密向量**：Milvus（embedding 模型：bge-large-zh）
- **稀疏检索**：BM25（jieba 分词）
- **重排**：bge-reranker-v2-m3
- **强制拒答**：检索分低于 `record_type_config.rag_reject_threshold`（动态配置，不硬编码）

## 子模块

| 目录 | 职责 |
|---|---|
| `knowledge_base/` | 原始文档：营养专业 SKU、禁忌话术、历史案例 |
| `ingest/` | 文档解析（PDF/DOCX/MD）、分块、向量化、入库 |
| `retrieval/` | 混合检索 + 重排接口，供 `generate/rag_answer.py` 调用 |
