"""理解层：单次 LLM 调用 → UnderstandingOutput（契约 docs/api/understand_contract.md）

纪律：
- 模型只输出契约 JSON，数值计算/阈值判定/单位换算一律不做（代码职责）
- LLM 失败或 JSON/Schema 校验失败 → parse_error=True，调用方走安全闸门
  Schema 损坏兜底（强制澄清，严禁默认放行）
- 主力 qwen-max，失败降级 qwen-plus（B2 定稿），均走 DashScope OpenAI 兼容端点
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from shared.schemas.understanding import UnderstandingOutput

logger = logging.getLogger("understand")

_PROMPT_PATH = Path(__file__).resolve().parent / "prompt_v1.1.md"
DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PRIMARY_MODEL = "qwen-max"
FALLBACK_MODEL = "qwen-plus"


@dataclass
class UnderstandResult:
    output: Optional[UnderstandingOutput]
    parse_error: bool = False   # True = Schema 损坏/调用失败，闸门强制澄清
    model: str = ""
    raw: str = ""               # 审计用原文（截断保存）


class Understander:
    def __init__(self, api_key: Optional[str] = None, timeout: float = 30.0,
                 prompt_path: Path = _PROMPT_PATH):
        self.api_key = api_key or os.environ.get("DASHSCOPE_API_KEY", "")
        self.system_prompt = prompt_path.read_text(encoding="utf-8")
        self.client = httpx.Client(timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def understand(self, message_batch: list[str], client_context: dict,
                   session_summary: str = "") -> UnderstandResult:
        """单次 LLM 调用理解消息批次。任何失败都不抛异常，以 parse_error 上报。"""
        if not self.available:
            logger.error("DASHSCOPE_API_KEY 未配置")
            return UnderstandResult(output=None, parse_error=True)

        user_payload = json.dumps({
            "client_context": client_context,
            "session_summary": session_summary,
            "message_batch": message_batch,
        }, ensure_ascii=False)

        for model in (PRIMARY_MODEL, FALLBACK_MODEL):
            try:
                raw = self._call(model, user_payload)
            except Exception as e:
                logger.warning("LLM 调用失败 model=%s: %s", model, e)
                continue
            result = self._parse(raw, model)
            if not result.parse_error:
                return result
            logger.warning("模型输出解析失败 model=%s raw=%s", model, raw[:200])
        return UnderstandResult(output=None, parse_error=True)

    # ---------- 图片理解（qwen-vl-max）----------

    VL_MODEL = "qwen-vl-max"
    VL_PROMPT = ("请用 50 字以内描述这张图片，重点提取与健康相关的信息："
                 "食物种类与分量、体检/指标数值、运动场景等。只输出描述文本。")

    def describe_image(self, image_bytes: bytes) -> Optional[str]:
        """图片 → 文字描述（作为消息批次中的「图片描述」进理解层）。失败返回 None。"""
        if not self.available:
            return None
        import base64
        b64 = base64.b64encode(image_bytes).decode()
        try:
            resp = self.client.post(
                DASHSCOPE_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.VL_MODEL,
                    "messages": [{"role": "user", "content": [
                        {"type": "image_url",
                         "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": self.VL_PROMPT},
                    ]}],
                    "temperature": 0.2,
                },
            )
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            logger.warning("图片描述失败: %s", e)
            return None

    # ---------- 内部 ----------

    def _call(self, model: str, user_payload: str) -> str:
        resp = self.client.post(
            DASHSCOPE_URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": user_payload},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.2,
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]

    @staticmethod
    def _parse(raw: str, model: str) -> UnderstandResult:
        text = raw.strip()
        # 容错：剥掉可能的 markdown 代码块包裹（提示词禁止，但留兜底）
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return UnderstandResult(output=None, parse_error=True, model=model, raw=raw[:500])
        try:
            output = UnderstandingOutput.model_validate(Understander._normalize(data))
        except ValueError:
            return UnderstandResult(output=None, parse_error=True, model=model, raw=raw[:500])
        return UnderstandResult(output=output, parse_error=False, model=model, raw=raw[:500])

    @staticmethod
    def _normalize(data: dict) -> dict:
        """模型常见格式瑕疵的归一化（不改变语义，只修格式）：

        - 字符串 "null" → JSON null
        - intent≠qa 时 qa_subtype 强制置空（escalate 的红线由 risk_flags 表达）
        - risk_flags 丢弃注册表外自造词（红线由代码闸门独立复核，宁漏勿冤）
        - metrics/diet 中被序列化成字符串的对象尝试还原；截断坏串丢弃
        - diet.meal / metric.context 等字段的字符串 "null" → null
        """
        if not isinstance(data, dict):
            return data
        if data.get("qa_subtype") in ("null", "None", ""):
            data["qa_subtype"] = None
        if data.get("intent") != "qa":
            data["qa_subtype"] = None
        if data.get("clarification_question") in ("null", "None"):
            data["clarification_question"] = None
        flags = data.get("risk_flags")
        if isinstance(flags, list):
            known = {"NONE", "CRITICAL_HYPOGLYCEMIA", "CRITICAL_HYPERGLYCEMIA",
                     "CRITICAL_HYPERTENSION", "REDLINE_DIAGNOSIS",
                     "REDLINE_DRUG_ADVICE", "REDLINE_EMERGENCY", "REDLINE_PROMISE",
                     "DRUG_CONFLICT_TRANSFER", "PROFILE_INCOMPLETE",
                     "WORDING_CAUSAL_VIOLATION", "LOW_CONFIDENCE_SCHEMA"}
            data["risk_flags"] = [f for f in flags if f in known] or ["NONE"]
        extracted = data.get("extracted_data")
        if isinstance(extracted, dict):
            if extracted.get("adherence") in ("null", "None", ""):
                extracted["adherence"] = None
            for key in ("metrics", "diet"):
                items = extracted.get(key)
                if not isinstance(items, list):
                    continue
                fixed = []
                for i in items:
                    if isinstance(i, str):
                        s = i.strip()
                        if not s.startswith("{"):
                            continue
                        try:
                            i = json.loads(s)
                        except json.JSONDecodeError:
                            continue
                    if not isinstance(i, dict):
                        continue
                    for fk in ("meal", "context", "measured_at", "amount_text",
                               "name", "unit"):
                        if i.get(fk) in ("null", "None", ""):
                            i[fk] = None
                    if key == "diet" and not (i.get("item") or "").strip():
                        continue
                    if key == "metrics" and i.get("value") is None:
                        continue
                    fixed.append(i)
                extracted[key] = fixed
            symptoms = extracted.get("symptoms")
            if isinstance(symptoms, list):
                extracted["symptoms"] = [
                    s for s in symptoms
                    if isinstance(s, str) and s not in ("null", "None", "")]
        return data
