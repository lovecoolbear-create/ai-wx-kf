# ai_platform · AI 中台

对应架构图：【AI 中台】理解(A) → 安全闸门(B) → 生成(C)

## 三段必须串行，顺序不可颠倒

```
gateway 输入 → A. understand → B. safety_gate → C. generate → gateway 输出
```

| 子模块 | 文件位置 | 模型 / 实现 |
|---|---|---|
| A·理解层 | `understand/` | Qwen-Max（轻文本）/ qwen3.8-max（多模态图片/体检单，失败降 qwen3.7-plus） |
| B·安全闸门 | `safety_gate/` | **纯代码，零 LLM 调用** |
| C·生成层 | `generate/` | Qwen-Max + RAG（咨询）/ 模板填充（月报）|
| 周期任务引擎 | `scheduler/` | 定时任务：周保活、30 天月报触发、7 天断录扫描 |

## ⚠ 最重要的两条铁律

1. **B·safety_gate 是纯代码层**：危急值判断、红线拦截、置信度计算全部在代码里完成；置信度由「Schema 必填字段覆盖率 + 实体归一化成功率 + 数值合理性区间」加权推导，**禁止信任 LLM 自报的 confidence 字段**
2. **Schema 损坏强制追问**：`understand/` 调用 LLM 后如果 JSON 解析失败或 Pydantic 校验不通过，必须路由至澄清追问分支，严禁默认放行
