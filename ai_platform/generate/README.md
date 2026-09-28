# ai_platform/generate · C·生成层

按意图分流，每条分支独立文件：

| 意图 | 文件 | 说明 |
|---|---|---|
| `input` | `light_ack.py` | 10~20 字轻反馈回执 |
| `qa` | `rag_answer.py` | BM25+Milvus 混合检索 + bge-reranker + 低于阈值强拒答 |
| `escalate` | `escalate_handler.py` | 硬话术 → 客户；触发告警 → 营养师工作台 |
| `chat` | `chat_fallback.py` | 轻聊兜底，不回答健康问题 |
| `clarify` | `clarify_question.py` | 低置信 / Schema 残缺 → 生成一句追问 |
| 月报 | `monthly_report.py` | 代码算数字 + LLM 只写叙述文字 |
