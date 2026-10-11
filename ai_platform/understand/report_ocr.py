"""S17 体检报告结构化提取：视觉模型（vl_models）→ ReportExtraction

职责边界：AI 只做「读和预填」。提取结果存 profile_draft 草稿，
客户必须在 H5 逐项确认后才落档案——本模块不碰档案。
解析失败 / 非体检报告 → 返回 doc_kind=other 或 None，调用方回退 S6 图片描述链路。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Optional

import httpx
from pydantic import BaseModel, Field

from ai_platform.understand.vl_models import vl_model_chain, with_vl_http_params

logger = logging.getLogger("report_ocr")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PROMPT_PATH = Path(__file__).resolve().parent / "prompt_report_v1.1.md"


class ReportMetric(BaseModel):
    type: str = "other"
    name: str = ""
    value: float
    unit: str = ""
    category: str = "other"       # general/blood_rt/urine/biochem/immune/other
    ref_range: str = ""           # 报告印出的参考区间原文
    flag: str = ""                # H=偏高 L=偏低 N=正常 ""=报告未标注


class ReportExtraction(BaseModel):
    """体检报告结构化提取结果（草稿，未确认）"""
    doc_kind: str = "other"           # lab_report / body_comp / physical_exam / other
    age: Optional[int] = None
    gender: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    meds: list[str] = Field(default_factory=list)
    metrics: list[ReportMetric] = Field(default_factory=list)
    summary: str = ""
    comments: str = ""              # AI 初步健康评估（参考性，H5 只读展示）


class ReportExtractor:
    """体检报告照片 → 结构化草稿。VL 不可用/解析失败返回 None。"""

    def __init__(self, api_key: Optional[str] = None, timeout: float = 45.0):
        self.api_key = api_key if api_key is not None else os.environ.get("DASHSCOPE_API_KEY", "")
        self.client = httpx.Client(timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def extract(self, image_bytes: bytes) -> Optional[ReportExtraction]:
        """返回提取结果；非体检报告返回 doc_kind=other 的结果；失败返回 None。"""
        if not self.available:
            return None
        import base64
        b64 = base64.b64encode(image_bytes).decode()
        last_err: Exception | None = None
        for model in vl_model_chain():
            try:
                resp = self.client.post(
                    DASHSCOPE_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=with_vl_http_params({
                        "model": model,
                        "messages": [
                            {"role": "system",
                             "content": PROMPT_PATH.read_text(encoding="utf-8")},
                            {"role": "user", "content": [
                                {"type": "image_url",
                                 "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                                {"type": "text",
                                 "text": "请按系统要求提取这张图片的信息，只输出 JSON。"},
                            ]},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                    }),
                )
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"]
                return self._parse(raw)
            except Exception as e:
                last_err = e
                logger.warning("体检报告提取调用失败 model=%s: %s", model, e)
        logger.warning("体检报告提取全部失败: %s", last_err)
        return None

    @staticmethod
    def _parse(raw: str) -> Optional[ReportExtraction]:
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            result = ReportExtraction.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning("体检报告提取解析失败: %s raw=%s", e, raw[:200])
            return None
        # 容错：VL 偶尔输出口语化 kind。体成分 / 体检不要被收成 other 后再掉进餐图。
        kind = (result.doc_kind or "").lower()
        if any(token in kind for token in ("body", "体成分", "体测", "inbody")):
            result.doc_kind = "body_comp"
        elif any(token in kind for token in ("report", "检验", "化验", "lab")):
            result.doc_kind = "lab_report"
        elif any(token in kind for token in ("physical", "体格", "体检")):
            result.doc_kind = "physical_exam"
        else:
            result.doc_kind = "other"
        # 容错：非法分组归类 other；指标数硬上限 30
        valid_cats = {"general", "blood_rt", "urine", "biochem", "immune", "other"}
        for m in result.metrics:
            if m.category not in valid_cats:
                m.category = "other"
        result.metrics = result.metrics[:30]
        return result
