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
PROMPT_PATH = Path(__file__).resolve().parent / "prompt_report_v1.2.md"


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
    patient_name: Optional[str] = None
    exam_date: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    meds: list[str] = Field(default_factory=list)
    metrics: list[ReportMetric] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)  # 影像/文字结论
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
        elif any(token in kind for token in ("report", "检验", "化验", "lab", "影像", "ct", "mri", "超声", "彩超")):
            result.doc_kind = "lab_report"
        elif any(token in kind for token in ("physical", "体格", "体检")):
            result.doc_kind = "physical_exam"
        else:
            result.doc_kind = "other"
        # 容错：非法分组归类 other；指标数硬上限 40
        valid_cats = {"general", "blood_rt", "urine", "biochem", "immune", "other"}
        for m in result.metrics:
            if m.category not in valid_cats:
                m.category = "other"
        result.metrics = result.metrics[:40]
        return result


# ---------- S17 多报告草稿合并 / 异步评估指纹 ----------

def metrics_fingerprint(metrics) -> str:
    """Stable short fingerprint of metric name/value/unit for stale-writeback detection."""
    import hashlib
    rows = []
    for m in metrics or []:
        if isinstance(m, dict):
            name = str(m.get("name") or "")
            typ = str(m.get("type") or "")
            try:
                val = float(m.get("value"))
            except (TypeError, ValueError):
                val = 0.0
            unit = str(m.get("unit") or "")
        else:
            name = str(getattr(m, "name", "") or "")
            typ = str(getattr(m, "type", "") or "")
            try:
                val = float(getattr(m, "value", 0) or 0)
            except (TypeError, ValueError):
                val = 0.0
            unit = str(getattr(m, "unit", "") or "")
        rows.append((name.strip(), typ.strip(), round(val, 6), unit.strip()))
    rows.sort()
    return hashlib.sha1(repr(rows).encode("utf-8")).hexdigest()[:16]


def merge_report_metrics(old_metrics, new_metrics, limit: int = 40) -> list[dict]:
    """Merge two metric lists; same (name, type) keeps the newer value. Cap at limit."""
    by_key: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for src in (old_metrics or [], new_metrics or []):
        for m in src:
            d = m if isinstance(m, dict) else (
                m.model_dump() if hasattr(m, "model_dump") else dict(m))
            key = (str(d.get("name") or "").strip(), str(d.get("type") or "").strip())
            if not key[0] and not key[1]:
                continue
            if key not in by_key:
                order.append(key)
            by_key[key] = d
    return [by_key[k] for k in order][:limit]


def merge_report_payload(old_payload: dict | None, new_payload: dict) -> dict:
    """Merge a new lab_report extraction into an existing draft payload.

    - metrics: union by (name, type), newer wins
    - age/gender: keep new if present else old
    - tags/meds: union preserving order
    - summary: join distinct summaries (short)
    - comments: always cleared (must regenerate against merged metrics)
    """
    old = dict(old_payload or {})
    merged = dict(new_payload or {})
    merged["metrics"] = merge_report_metrics(
        old.get("metrics") or [], merged.get("metrics") or [])
    if not merged.get("age") and old.get("age"):
        merged["age"] = old.get("age")
    if not merged.get("gender") and old.get("gender"):
        merged["gender"] = old.get("gender")
    tags = []
    for t in list(old.get("tags") or []) + list(merged.get("tags") or []):
        if t and t not in tags:
            tags.append(t)
    merged["tags"] = tags
    meds = []
    for m in list(old.get("meds") or []) + list(merged.get("meds") or []):
        if m and m not in meds:
            meds.append(m)
    merged["meds"] = meds
    summaries = []
    for s in (old.get("summary"), merged.get("summary")):
        s = (s or "").strip()
        if s and s not in summaries:
            summaries.append(s)
    merged["summary"] = "；".join(summaries)[:160]
    findings = []
    for f in list(old.get("findings") or []) + list(merged.get("findings") or []):
        f = (f or "").strip()
        if f and f not in findings:
            findings.append(f)
    merged["findings"] = findings[:40]
    if not merged.get("exam_date") and old.get("exam_date"):
        merged["exam_date"] = old.get("exam_date")
    if not merged.get("patient_name") and old.get("patient_name"):
        merged["patient_name"] = old.get("patient_name")
    # 同一份检查的续页：归人结果和已追加的历次报告 id 跟着走
    for key in (
        "archive_target", "archive_owner", "subject_type",
        "subject_relative_id", "history_report_id",
    ):
        if old.get(key) not in (None, "") and merged.get(key) in (None, ""):
            merged[key] = old.get(key)
    new_fp = metrics_fingerprint(merged["metrics"])
    old_fp = old.get("metrics_fp") or metrics_fingerprint(old.get("metrics") or [])
    merged["metrics_fp"] = new_fp
    if new_fp != old_fp:
        # 指标变了：旧评估作废，须重跑
        merged["comments"] = ""
        merged["comments_assessed"] = False
    else:
        # 指纹未变（重复页/无新指标）：保留已有评估，避免连发反复打模型
        if not (merged.get("comments") or "").strip():
            merged["comments"] = old.get("comments") or ""
        if old.get("comments_assessed") and not merged.get("comments_assessed"):
            merged["comments_assessed"] = True
    return merged
