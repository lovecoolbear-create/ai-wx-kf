# ai_platform/understand · A·理解层

**单次 LLM 调用替代原来的 3~4 跳**。

输入：聚合批次消息 + 最近会话摘要（PostgreSQL 读取）+ 客户标签
输出：`UnderstandingOutput` Pydantic 模型（定义在 `shared/schemas/`）

```
UnderstandingOutput:
  intent: input | qa | escalate | chat
  extracted_data: dict | None
  risk_flags: list[str]
  draft_reply: str
```

Schema 校验规则（**代码判定，不信 LLM**）：
- 必填字段缺失 → LOW_CONFIDENCE_SCHEMA，触发澄清追问
- JSON 解析失败（ValidationError）→ 同上，严禁 fallback 放行
- 数值超合理区间（如血糖 > 50）→ LOW_CONFIDENCE_OUTLIER
