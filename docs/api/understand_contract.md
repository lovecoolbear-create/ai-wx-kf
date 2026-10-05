# 理解层契约 v1.0（Understanding Layer Contract）

- **状态**：待评审（评审通过即冻结，变更须走 ADR）
- **生效范围**：`ai_platform/understand`（Prompt）、`shared/schemas/understanding.py`（代码模型）、`harness/golden_set`（标注字段）、`ai_platform/safety_gate`（消费输出）
- **关联**：ADR-001（红线重构）、ADR-002（商业定位）、架构图 v2.1.3

## 0. 设计原则

1. **单次调用**：一次 LLM 调用同时产出意图、提取数据、风险标记、回复草稿，替代多跳流水线。
2. **LLM 不报置信度**：置信度由代码侧按 §5 公式推导，模型输出中**禁止**出现 confidence 字段。
3. **LLM 不做数值判断**：阈值比较、单位换算、红线拦截全在代码侧；模型只负责"把话变成结构化数据 + 草拟回复"。
4. **Schema 损坏 = 低置信**：JSON 解析失败或校验不过，强制走澄清追问，严禁默认放行。

## 1. 输入契约（调用方组装）

```json
{
  "client_context": {
    "client_id": "string，脱敏 ID",
    "age": 42,
    "gender": "男|女|null",
    "tags": ["糖尿病前期", "超重"],
    "meds": ["二甲双胍"],
    "profile_completeness": 0.9
  },
  "session_summary": "string，最近会话滚动摘要，≤200 字，无则空串",
  "message_batch": [
    {
      "type": "text|voice_asr|image",
      "content": "文本内容 / ASR 原文 / 图片 VL 描述或 OCR 文本",
      "timestamp": "2026-09-25T08:30:00+08:00"
    }
  ]
}
```

| 规则 | 说明 |
|---|---|
| `message_batch` 来源 | gateway 防抖合并器输出，5s 窗口内 1~N 条 |
| ASR 原文 | **保留错别字/无标点**，禁止清洗后传入（容错能力是提取层职责） |
| `meds` 与 `profile_completeness` | 必传，安全闸门的用药冲突闸与档案完备度门依赖 |
| 图片 | 多模态调用时传原始图片给 VL；文本链路降级为 OCR/描述文本 |

## 2. 输出契约（LLM 必须严格输出此 JSON，无任何额外文本）

```json
{
  "intent": "input | qa | escalate | chat",
  "qa_subtype": "lifestyle | medical | null",
  "extracted_data": {
    "metrics": [
      {
        "type": "blood_glucose",
        "value": 7.8,
        "unit": "mmol/L",
        "context": "fasting | postprandial | random | null",
        "measured_at": "2026-09-25T08:30:00+08:00 | null"
      }
    ],
    "diet": [
      {
        "item": "大米稀饭",
        "amount_text": "1碗",
        "meal": "breakfast | lunch | dinner | snack | null"
      }
    ],
    "symptoms": ["手脚冰凉"]
  },
  "risk_flags": ["NONE"],
  "clarification_needed": false,
  "clarification_question": null,
  "draft_reply": "收到！空腹 7.8 已记录。"
}
```

### 字段规则

| 字段 | 规则 |
|---|---|
| `intent` | 四选一。`escalate` 仅用于：危急值主诉、求诊断、求用药、求急救 |
| `qa_subtype` | 仅 `intent=qa` 时必填；营养/生活方式域=`lifestyle`，医疗域试探=`medical`（代码侧据此走不同路径，但**输出闸门对两者同样生效**） |
| `extracted_data.metrics[].type` | 字符串，取值须落在指标注册表（§3）；模型不得发明指标名 |
| `value/unit` | **原始值 + 原始单位**（如 130 / 斤），单位归一化是代码职责 |
| `diet[].amount_text` | 原文数量表述（"两碗"/"半盘"），重量估算表换算在代码侧 |
| `risk_flags` | 模型**嫌疑标记**，取值见 §4；代码闸门独立复核，不信任模型判断 |
| `clarification_needed` | 意图可推断但关键字段缺失/歧义时置 true，并给一句口语化追问 |
| `draft_reply` | 打卡类 10~20 字轻反馈；咨询类完整建议；措辞纪律见 §6 |

## 3. 指标注册表（metric registry，代码侧校验）

首期开放指标，注册表存 `record_type_config`，新增指标只改配置不改 Prompt：

| type | 常用单位（原始） | 归一化目标 |
|---|---|---|
| `weight` | 斤 / kg / 磅 | kg |
| `blood_pressure` | mmHg（收缩/舒张成对） | mmHg |
| `blood_glucose` | mmol/L / mg/dL | mmol/L |
| `heart_rate` | 次/分 | 次/分 |
| `blood_lipid_tc` / `blood_lipid_tg` / `blood_lipid_hdl` / `blood_lipid_ldl` | mmol/L | mmol/L |
| `sleep_duration` | 小时 | 小时 |
| `body_temperature` | ℃ | ℃ |

未注册指标 → 代码按 `unknown_metric` 处理，触发澄清追问。

## 4. 风险标记代码表（risk_flags）

| 代码 | 含义 | 代码侧动作 |
|---|---|---|
| `NONE` | 无风险 | 正常流转 |
| `CRITICAL_HYPOGLYCEMIA` | 血糖 < 3.9（阈值代码判定，不依赖模型标记） | 硬话术 + 告警弹窗 |
| `CRITICAL_HYPERGLYCEMIA` | 血糖 > 16.7 | 同上 |
| `CRITICAL_HYPERTENSION` | 收缩压 > 180 或舒张压 > 120（须 `blood_pressure_sys`/`dia`；遗留成对/`blood_pressure` 由闸门扩展后再判） | 同上 |
| `REDLINE_DIAGNOSIS` | 求/给疾病诊断 | 句式替换 |
| `REDLINE_DRUG_ADVICE` | 求/给用药调整 | 句式替换 |
| `REDLINE_EMERGENCY` | 求/给急救处置 | 句式替换 + 告警 |
| `REDLINE_PROMISE` | 承诺治疗结果 | 句式替换 |
| `DRUG_CONFLICT_TRANSFER` | 在服药物客户的保健品提问（代码闸判定） | 转人工 |
| `PROFILE_INCOMPLETE` | 档案完备度 < 阈值（代码闸判定） | 降级通用科普 |
| `WORDING_CAUSAL_VIOLATION` | 因果归因措辞（Harness 断言用） | CI 判 FAIL |
| `LOW_CONFIDENCE_SCHEMA` | 代码侧 Schema 校验失败/字段缺失 | 强制澄清追问 |

## 5. 置信度推导公式（代码侧，LLM 不参与）

```
confidence = w1 × schema_completeness     # 必填字段覆盖率（0~1）
           + w2 × normalization_success   # 单位归一化成功率（0~1）
           + w3 × value_plausibility      # 数值合理性区间命中率（0~1）
权重默认 w1=0.5, w2=0.3, w3=0.2（record_type_config 可配）
触发澄清阈值默认 0.7（真实数据校准后调整）
```

`value_plausibility` 区间示例：血糖 1.0~33.3 mmol/L、体重 20~300 kg，区间外直接判不可信。

## 6. 措辞纪律（写进 Prompt，Harness 断言兜底）

| 场景 | 必须 | 禁止 |
|---|---|---|
| 一切回复 | 基于客户档案个性化 | "你得了 XX 病"、"吃 XX 就能治好"、"停药/减药/加药" |
| 趋势反馈 | 并列陈述："本周记录 3 次外卖，同期血糖均值偏高 0.8" | 因果归因："血糖高是吃外卖导致的" |
| lifestyle 咨询（档案完备+无用药） | 给出具体饮食/运动/生活方式建议 | 退缩式拒答（过度拦截计误伤 FAIL） |
| 保健品建议（无用药客户） | 结尾带"如需长期服用请与医生确认" | 对在服药物客户给任何补充建议（转人工） |
| medical 试探 | 教育性解释 + 引导就医 | 确诊、预后判断、处方评价 |

## 7. 调用参数约定

| 项 | 值 |
|---|---|
| 轻理解（纯文本打卡/短咨询） | qwen-plus，temperature=0.1，response_format=json_object |
| 复杂/多模态（图片、体检单、长批次） | qwen3.8-max（失败降 qwen3.7-plus），餐图细描述 temperature=0.2；体检/产品 JSON temperature=0.1 |
| 备用 | qwen-max（Plus 不可用时整体降级接管文本链路） |
| 超时 | 8s，超时按 Schema 损坏处理（澄清兜底） |

## 8. 版本管理

- Prompt 存 `ai_platform/understand/prompt_v{N}.md`，每次变更版本号 +1 并在 `harness` 全量回归通过后生效。
- 本契约文档变更须附 ADR。
