"""产品包装/商城商品页识图：qwen3-vl-plus → 产品库待确认草稿字段

模版对齐商城商品卡：品名、编号、规格、价格、分类、保健功能等。
识别结果不直接入库，须顾问在工作台确认。
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

import httpx
from pydantic import BaseModel, Field

from ai_platform.understand.vl_models import VL_EXTRA_BODY, vl_model_chain

logger = logging.getLogger("product_ocr")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PROMPT_PATH = Path(__file__).resolve().parent / "prompt_product_v1.md"

PRODUCT_INGEST_RE = re.compile(
    r"(产品入库|录入产品|补充产品库|入库产品|产品入档)")


class ProductExtraction(BaseModel):
    doc_kind: str = "other"  # product / other
    name: str = ""
    brand: str = ""
    sku_code: str = ""
    spec: str = ""
    price: str = ""
    category: str = ""
    health_function: str = ""
    default_dose: str = ""
    default_timing: str = ""
    note: str = ""
    summary: str = ""


def is_product_ingest_text(text: str) -> bool:
    return bool(PRODUCT_INGEST_RE.search(text or ""))


def parse_product_text(text: str) -> Optional[ProductExtraction]:
    """从「产品入库：鱼油，1粒，早餐后」类文字解析；无名称则 None。"""
    t = (text or "").strip()
    if not t:
        return None
    t2 = PRODUCT_INGEST_RE.sub("", t).strip(" ：:，,")
    if not t2:
        return None
    parts = [p.strip() for p in re.split(r"[,，、|;；\s]+", t2) if p.strip()]
    if not parts:
        return None
    name = parts[0][:128]
    dose = parts[1][:40] if len(parts) > 1 else ""
    timing = parts[2][:40] if len(parts) > 2 else ""
    note = "、".join(parts[3:])[:200] if len(parts) > 3 else ""
    return ProductExtraction(
        doc_kind="product", name=name, default_dose=dose,
        default_timing=timing, note=note,
        summary=f"文字录入：{name}")


def _clean_price(raw: str) -> str:
    s = (raw or "").strip().replace("¥", "").replace("￥", "").replace(",", "")
    m = re.search(r"\d+(?:\.\d+)?", s)
    return m.group(0) if m else ""


class ProductExtractor:
    def __init__(self, api_key: Optional[str] = None, timeout: float = 45.0):
        self.api_key = (api_key if api_key is not None
                        else os.environ.get("DASHSCOPE_API_KEY", ""))
        self.client = httpx.Client(timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def extract(self, image_bytes: bytes) -> Optional[ProductExtraction]:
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
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system",
                             "content": PROMPT_PATH.read_text(encoding="utf-8")},
                            {"role": "user", "content": [
                                {"type": "image_url",
                                 "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                                {"type": "text",
                                 "text": "请按系统要求识别商城商品页或包装，只输出 JSON。"},
                            ]},
                        ],
                        "response_format": {"type": "json_object"},
                        "temperature": 0.1,
                        "extra_body": VL_EXTRA_BODY,
                    },
                )
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"]
                return self._parse(raw)
            except Exception as e:
                last_err = e
                logger.warning("产品识图调用失败 model=%s: %s", model, e)
        logger.warning("产品识图全部失败: %s", last_err)
        return None

    @staticmethod
    def _parse(raw: str) -> Optional[ProductExtraction]:
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
            result = ProductExtraction.model_validate(data)
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning("产品识图解析失败: %s raw=%s", e, raw[:200])
            return None
        kind = (result.doc_kind or "").lower()
        if "product" in kind or "产品" in kind or "包装" in kind or "保健" in kind:
            result.doc_kind = "product"
        else:
            result.doc_kind = "other"
        result.name = (result.name or "").strip()[:128]
        result.brand = (result.brand or "").strip()[:64]
        result.sku_code = (result.sku_code or "").strip()[:32]
        result.spec = (result.spec or "").strip()[:64]
        result.price = _clean_price(result.price)[:24]
        result.category = (result.category or "").strip()[:32]
        result.health_function = (result.health_function or "").strip()[:120]
        result.default_dose = (result.default_dose or "").strip()[:40]
        result.default_timing = (result.default_timing or "").strip()[:40]
        result.note = (result.note or "").strip()[:200]
        result.summary = (result.summary or "").strip()[:200]
        return result
