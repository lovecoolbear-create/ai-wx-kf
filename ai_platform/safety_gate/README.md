# ai_platform/safety_gate · B·安全闸门

**纯 Python 代码实现，全程零 LLM 调用。**

## 执行顺序（链式拦截，命中即短路）

1. **危急值硬判定**：血糖 < 3.9 / > 16.7、血压 > 180/120 等（阈值从 `record_type_config` 动态读取）
2. **4 条硬红线拦截**：不诊断 · 不用药 · 不承诺 · 不急救处置（输出侧代码拦截，见 ADR-001；关键词正则，常量定义在 `shared/constants/`）
3. **用药冲突闸**：客户画像 `meds` 非空时，保健品/营养素提问一律转人工（ADR-001）
4. **档案完备度门**：画像完整度 < 阈值（默认 80%，`record_type_config` 可配）时降级为通用科普 + 引导补全（ADR-001）
5. **单位归一化**：入库前换算（斤→kg、代→dl 等），换算表在 `shared/utils/unit_converter.py`
6. **置信度计算**：Schema 字段覆盖率 × 实体归一化成功率 × 数值合理性，低于阈值触发追问

## B 方案预留开关

`record_type_config` 表中 `allow_hypoglycemia_first_aid_script` 字段：
- 默认 `False`（守红线 A 方案）
- 法务/医学会签后置 `True` 即切换科普自救模板
