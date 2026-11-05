"""S17 体检报告结构化提取：视觉模型（vl_models）→ ReportExtraction

职责边界：AI 只做「读和预填」。提取结果存 profile_draft 草稿，
客户必须在 H5 逐项确认后才落档案——本模块不碰档案。
解析失败 / 非体检报告 → 返回 doc_kind=other 或 None，调用方回退 S6 图片描述链路。

过大的图先缩长边和字节再送 VL。读超时后用更小一档重试当前模型一次。
默认超时 60 秒，可用 REPORT_OCR_TIMEOUT 覆盖。提示词仍是 v1.3。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from ai_platform.understand.vl_models import vl_model_chain, with_vl_http_params

logger = logging.getLogger("report_ocr")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PROMPT_PATH = Path(__file__).resolve().parent / "prompt_report_v1.3.md"

# 单次 VL 的 httpx 超时。双模型串行，默认不要抬到 120。
DEFAULT_REPORT_OCR_TIMEOUT_S = 60.0
REPORT_OCR_TIMEOUT_ENV = "REPORT_OCR_TIMEOUT"

# 送 VL 前的第一档。密集拼图原图会在读超时里走不完。
LAB_VL_MAX_EDGE = 2048
LAB_VL_MAX_BYTES = 1_500_000
LAB_VL_JPEG_QUALITY = 85

# 超时后只再缩一档。每个模型最多用这一档重试一次。
LAB_VL_HARD_MAX_EDGE = 1280
LAB_VL_HARD_MAX_BYTES = 600_000
LAB_VL_HARD_JPEG_QUALITY = 70


class ReportMetric(BaseModel):
    type: str = "other"
    name: str = ""
    value: float
    unit: str = ""
    category: str = "other"       # general/blood_rt/urine/biochem/immune/other
    ref_range: str = ""           # 报告印出的参考区间原文
    flag: str = ""                # H=偏高 L=偏低 N=正常 ""=报告未标注


class ReportPeriod(BaseModel):
    """同图里的一个体检日。只在提取结果里暂存，入库前摊成多行，不嵌进单行 JSON。"""
    exam_date: Optional[str] = None
    metrics: list[ReportMetric] = Field(default_factory=list)
    findings: list[str] = Field(default_factory=list)
    summary: str = ""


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
    periods: list[ReportPeriod] = Field(default_factory=list)  # 同图多日；空=只有一期
    comments: str = ""              # AI 初步健康评估（参考性，H5 只读展示）


@dataclass(frozen=True)
class _VlLimits:
    max_edge: int
    max_bytes: int
    quality: int


_VL_PROFILES = {
    "primary": _VlLimits(LAB_VL_MAX_EDGE, LAB_VL_MAX_BYTES, LAB_VL_JPEG_QUALITY),
    "harder": _VlLimits(
        LAB_VL_HARD_MAX_EDGE, LAB_VL_HARD_MAX_BYTES, LAB_VL_HARD_JPEG_QUALITY),
}


@dataclass(frozen=True)
class LabVlImage:
    """送给 VL 的一档图。data 可能是原字节（未超限）或重新编码的 JPEG。"""
    data: bytes
    edge: int
    resized: bool
    profile: str


def report_ocr_timeout_s() -> float:
    """REPORT_OCR_TIMEOUT 为正数时采用；缺省或无法解析时用 60 秒。"""
    raw = os.environ.get(REPORT_OCR_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_REPORT_OCR_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "REPORT_OCR_TIMEOUT=%r 无法解析，改用默认 %.0fs",
            raw, DEFAULT_REPORT_OCR_TIMEOUT_S)
        return DEFAULT_REPORT_OCR_TIMEOUT_S
    if not value > 0:
        logger.warning(
            "REPORT_OCR_TIMEOUT=%s 需要正数，改用默认 %.0fs",
            raw, DEFAULT_REPORT_OCR_TIMEOUT_S)
        return DEFAULT_REPORT_OCR_TIMEOUT_S
    return value


def _to_rgb(im: Image.Image) -> Image.Image:
    if im.mode == "RGB":
        return im
    if im.mode in ("RGBA", "LA"):
        rgba = im.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    if im.mode == "P" and "transparency" in im.info:
        return _to_rgb(im.convert("RGBA"))
    return im.convert("RGB")


def _jpeg_bytes(im: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _fit_rgb(im: Image.Image, limits: _VlLimits) -> tuple[bytes, int]:
    work = im
    if max(work.size) > limits.max_edge:
        work = work.copy()
        work.thumbnail((limits.max_edge, limits.max_edge), Image.Resampling.LANCZOS)
    quality = limits.quality
    blob = _jpeg_bytes(work, quality)
    for _ in range(8):
        if len(blob) <= limits.max_bytes:
            break
        if quality > 55:
            quality = max(55, quality - 10)
            blob = _jpeg_bytes(work, quality)
            continue
        if max(work.size) <= 640:
            break
        work = work.resize(
            (max(1, int(work.width * 0.85)), max(1, int(work.height * 0.85))),
            Image.Resampling.LANCZOS,
        )
        blob = _jpeg_bytes(work, quality)
    edge = max(work.size) if work.size else 0
    return blob, edge


def prepare_lab_vl_image(image_bytes: bytes, *, profile: str = "primary") -> LabVlImage:
    """把图压到该档的长边和字节上限。未超限则原样返回，避免无谓重压缩。

    解不开的字节原样送回，edge=0。调用方用返回值送 VL，缓存仍用客户原图。
    """
    limits = _VL_PROFILES[profile]
    if not image_bytes:
        return LabVlImage(image_bytes, 0, False, profile)
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            oriented = ImageOps.exif_transpose(im) or im
            oriented.load()
            edge = max(oriented.size) if oriented.size else 0
            if edge <= limits.max_edge and len(image_bytes) <= limits.max_bytes:
                return LabVlImage(image_bytes, edge, False, profile)
            data, fitted_edge = _fit_rgb(_to_rgb(oriented), limits)
    except Exception as e:
        logger.warning(
            "体检图缩边失败，原样送 VL bytes=%d profile=%s: %s",
            len(image_bytes), profile, e)
        return LabVlImage(image_bytes, 0, False, profile)
    return LabVlImage(data, fitted_edge, True, profile)


def _is_smaller_payload(src: LabVlImage, harder: LabVlImage) -> bool:
    """更小一档必须真的更短，否则同一份字节再等一轮没有意义。"""
    return len(harder.data) < len(src.data)


def _exam_dates_for_log(result: ReportExtraction) -> str:
    """有 periods 就列各期日期；没有也要列出顶层日期。空日期留空，不编一个。"""
    if result.periods:
        dates = [period.exam_date for period in result.periods]
    else:
        dates = [result.exam_date]
    return ",".join("" if date is None else str(date) for date in dates)


class ReportExtractor:
    """体检报告照片 → 结构化草稿。VL 不可用/解析失败返回 None。

    默认超时 60 秒，构造时读 REPORT_OCR_TIMEOUT。显式 timeout 优先于环境变量。
    """

    def __init__(self, api_key: Optional[str] = None, timeout: float | None = None):
        self.api_key = api_key if api_key is not None else os.environ.get("DASHSCOPE_API_KEY", "")
        self.timeout = float(timeout) if timeout is not None else report_ocr_timeout_s()
        self.client = httpx.Client(timeout=self.timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def extract(self, image_bytes: bytes) -> Optional[ReportExtraction]:
        """返回提取结果；非体检报告返回 doc_kind=other 的结果；失败返回 None。

        先按 primary 缩边。某个模型读超时后，用 harder 再打这一模型一次。
        成功立刻返回，不继续打备用模型，避免同一次提取写两遍。
        """
        if not self.available:
            return None
        primary = prepare_lab_vl_image(image_bytes, profile="primary")
        harder: LabVlImage | None = None
        last_err: Exception | None = None
        for model in vl_model_chain():
            payload = primary
            resize_retried = False
            while True:
                try:
                    parsed = self._call_model(model, payload)
                except httpx.TimeoutException as e:
                    last_err = e
                    logger.warning(
                        "体检报告提取超时 model=%s profile=%s image_bytes=%d "
                        "vl_bytes=%d edge=%d: %s",
                        model, payload.profile, len(image_bytes),
                        len(payload.data), int(payload.edge or 0), e)
                    if resize_retried:
                        break
                    resize_retried = True
                    if harder is None:
                        harder = prepare_lab_vl_image(image_bytes, profile="harder")
                    if not _is_smaller_payload(payload, harder):
                        logger.info(
                            "体检报告超时后无法再缩小，换下一个模型 model=%s "
                            "edge=%d vl_bytes=%d",
                            model, int(payload.edge or 0), len(payload.data))
                        break
                    logger.info(
                        "体检报告提取超时，缩小后重试 model=%s edge=%d->%d "
                        "vl_bytes=%d->%d",
                        model, int(payload.edge or 0), int(harder.edge or 0),
                        len(payload.data), len(harder.data))
                    payload = harder
                    continue
                except Exception as e:
                    last_err = e
                    logger.warning("体检报告提取调用失败 model=%s: %s", model, e)
                    break
                if parsed is None:
                    return None
                self._log_extract_ok(parsed, image_bytes, payload, model)
                return parsed
        logger.warning("体检报告提取全部失败: %s", last_err)
        return None

    def _call_model(self, model: str, image: LabVlImage) -> Optional[ReportExtraction]:
        b64 = base64.b64encode(image.data).decode()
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

    @staticmethod
    def _log_extract_ok(result: ReportExtraction, image_bytes: bytes,
                        payload: LabVlImage, model: str) -> None:
        # 单期、空 periods 也打。不打指标正文。
        logger.info(
            "体检报告提取成功 doc_kind=%s periods=%d exam_dates=%s "
            "image_bytes=%d vl_bytes=%d edge=%d profile=%s model=%s",
            result.doc_kind or "",
            len(result.periods), _exam_dates_for_log(result),
            len(image_bytes), len(payload.data), int(payload.edge or 0),
            payload.profile, model)

    @staticmethod
    def _parse(raw: str) -> Optional[ReportExtraction]:
        text = raw.strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data["periods"] = _sanitize_periods(data.get("periods"))
            result = ReportExtraction.model_validate(data)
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
        # 容错：非法分组归类 other；指标数硬上限 40。日期写成 YYYY-MM-DD。
        valid_cats = {"general", "blood_rt", "urine", "biochem", "immune", "other"}
        for m in result.metrics:
            if m.category not in valid_cats:
                m.category = "other"
        result.metrics = result.metrics[:40]
        result.exam_date = normalize_exam_date(result.exam_date)
        for period in result.periods:
            period.exam_date = normalize_exam_date(period.exam_date)
            for m in period.metrics:
                if m.category not in valid_cats:
                    m.category = "other"
            period.metrics = period.metrics[:40]
        result.periods = result.periods[:8]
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
    merged.pop("periods", None)
    return merged


_COMPACT_EXAM_DATE = re.compile(r"^(20\d{2})(\d{2})(\d{2})$")
_TEXT_EXAM_DATE = re.compile(
    r"(20\d{2})\s*[年./\-]\s*(\d{1,2})\s*[月./\-]\s*(\d{1,2})"
)


def normalize_exam_date(value) -> Optional[str]:
    """把水印/标签上的日期收成 YYYY-MM-DD。认不出的原文留下，不编一个日期。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"null", "none", "无", "未知", "未识别"}:
        return None
    compact = re.sub(r"\s+", "", text)
    matched = _COMPACT_EXAM_DATE.fullmatch(compact)
    if matched is None:
        matched = _TEXT_EXAM_DATE.search(text)
    if matched is None:
        return text
    year, month, day = (int(matched.group(i)) for i in (1, 2, 3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return text
    return f"{year:04d}-{month:02d}-{day:02d}"


_ISO_EXAM_DATE = re.compile(r"^20\d{2}-\d{2}-\d{2}$")


def is_normal_exam_date(value) -> bool:
    """能收成 YYYY-MM-DD 才算体检日。认不出的原文不算第二期。"""
    text = normalize_exam_date(value)
    return bool(text and _ISO_EXAM_DATE.fullmatch(text))


def _metric_dicts(metrics) -> list[dict]:
    """只要能变成数值的项目。没有数值的不编成指标。"""
    rows: list[dict] = []
    for metric in metrics or []:
        if isinstance(metric, dict):
            item = dict(metric)
        elif hasattr(metric, "model_dump"):
            item = metric.model_dump()
        else:
            continue
        try:
            if item.get("value") is None or item.get("value") == "":
                continue
            item["value"] = float(item["value"])
        except (TypeError, ValueError):
            continue
        name = str(item.get("name") or "").strip()
        kind = str(item.get("type") or "").strip()
        if not name and not kind:
            continue
        item["name"] = name
        rows.append(item)
    return rows


def _finding_lines(findings) -> list[str]:
    lines: list[str] = []
    for finding in findings or []:
        text = str(finding or "").strip()
        if text and text not in lines:
            lines.append(text)
    return lines[:40]


def _sanitize_periods(raw) -> list[dict]:
    """解析前丢掉坏掉的期次指标，避免一整张图因为某一期失败。"""
    if not isinstance(raw, list):
        return []
    cleaned: list[dict] = []
    for period in raw[:8]:
        if not isinstance(period, dict):
            continue
        item = dict(period)
        item["metrics"] = _metric_dicts(item.get("metrics"))
        findings = item.get("findings")
        item["findings"] = findings if isinstance(findings, list) else []
        item["summary"] = str(item.get("summary") or "")
        cleaned.append(item)
    return cleaned


def _sort_period_payloads(periods: list[dict]) -> list[dict]:
    dated = [p for p in periods if str(p.get("exam_date") or "").strip()]
    undated = [p for p in periods if not str(p.get("exam_date") or "").strip()]
    dated.sort(key=lambda p: str(p.get("exam_date") or ""))
    return dated + undated


def _empty_period_bucket(exam_date: Optional[str]) -> dict:
    return {
        "exam_date": exam_date,
        "metrics": [],
        "findings": [],
        "summary": [],
    }


def _absorb_period_text(bucket: dict, findings, summary: str) -> None:
    for line in findings or []:
        if line not in bucket["findings"]:
            bucket["findings"].append(line)
    text = (summary or "").strip()
    if text and text not in bucket["summary"]:
        bucket["summary"].append(text)


def _slices_from_buckets(
        parent: ReportExtraction, buckets: dict, order: list[str],
) -> list[ReportExtraction]:
    slices: list[ReportExtraction] = []
    base = parent.model_dump()
    for key in sorted(order, key=lambda item: item or ""):
        bucket = buckets[key]
        data = dict(base)
        data["exam_date"] = bucket["exam_date"]
        data["metrics"] = list(bucket["metrics"])
        data["findings"] = list(bucket["findings"])[:40]
        data["summary"] = "；".join(bucket["summary"])[:160]
        data["periods"] = []
        data["comments"] = ""
        slices.append(ReportExtraction.model_validate(data))
    return slices


def _parent_slice(parent: ReportExtraction) -> list[ReportExtraction]:
    one = parent.model_dump()
    one["periods"] = []
    one["exam_date"] = normalize_exam_date(one.get("exam_date"))
    return [ReportExtraction.model_validate(one)]


def flatten_report_periods(extraction: ReportExtraction) -> list[ReportExtraction]:
    """同图多个体检日拆成多份提取；同一天并成一份。

    没有 periods，或拆完只剩一天，就还是一份（和原来一图一行一样）。
    有指标的期次按日期并集。同一天没有指标、只有文字结论的，并进当天。
    至少两个能收成日期、但没有指标的期次，按日期各留一份空切片（metrics=[]），
    不编数值，也不再塌成父级单切片。没有日期的无指标期次不另开一期。
    返回值的 periods 恒为空，调用方按 exam_date 各写一行。
    """
    parent = extraction
    raw_periods = list(parent.periods or [])
    if not raw_periods:
        return _parent_slice(parent)

    metric_buckets: dict[str, dict] = {}
    order: list[str] = []
    extras: list[dict] = []
    for period in raw_periods:
        exam_date = normalize_exam_date(period.exam_date)
        metrics = _metric_dicts(period.metrics)
        findings = _finding_lines(period.findings)
        summary = (period.summary or "").strip()
        if not metrics:
            extras.append({
                "exam_date": exam_date,
                "findings": findings,
                "summary": summary,
            })
            continue
        key = exam_date or ""
        if key not in metric_buckets:
            metric_buckets[key] = _empty_period_bucket(exam_date)
            order.append(key)
        bucket = metric_buckets[key]
        bucket["metrics"] = merge_report_metrics(bucket["metrics"], metrics)
        _absorb_period_text(bucket, findings, summary)

    if not metric_buckets:
        dated: dict[str, dict] = {}
        dated_order: list[str] = []
        for extra in extras:
            key = extra.get("exam_date") or ""
            if not is_normal_exam_date(key):
                continue
            if key not in dated:
                dated[key] = _empty_period_bucket(key)
                dated_order.append(key)
            _absorb_period_text(
                dated[key], extra.get("findings") or [], extra.get("summary") or "")
        if len(dated_order) >= 2:
            return _slices_from_buckets(parent, dated, dated_order)
        return _parent_slice(parent)

    dated_keys = [key for key in order if key]
    # 已经有明确体检日时，没写日期的指标不另开一期，避免编出一个「日期未识别」。
    if "" in metric_buckets and dated_keys:
        blank = metric_buckets.pop("")
        order.remove("")
        if len(dated_keys) == 1:
            target = metric_buckets[dated_keys[0]]
            target["metrics"] = merge_report_metrics(target["metrics"], blank["metrics"])
            _absorb_period_text(target, blank["findings"], "")
            for summary in blank["summary"]:
                if summary not in target["summary"]:
                    target["summary"].append(summary)
    for extra in extras:
        key = extra.get("exam_date") or ""
        if key and key in metric_buckets:
            target = metric_buckets[key]
        elif key and is_normal_exam_date(key):
            metric_buckets[key] = _empty_period_bucket(key)
            order.append(key)
            target = metric_buckets[key]
        elif not key and len(dated_keys) == 1:
            target = metric_buckets[dated_keys[0]]
        elif not key and len(order) == 1:
            target = metric_buckets[order[0]]
        else:
            continue
        _absorb_period_text(
            target, extra.get("findings") or [], extra.get("summary") or "")

    return _slices_from_buckets(parent, metric_buckets, order) or _parent_slice(parent)


def merge_period_payloads(existing: list[dict] | None,
                          incoming: list[dict] | None) -> list[dict]:
    """按体检日合并多份草稿。同日、或其中一份还没日期，并进同一期；日期不同就追加。

    每份结果都不带 periods，避免不同体检日揉进一行。
    """
    periods: list[dict] = []
    for src in list(existing or []) + list(incoming or []):
        if not isinstance(src, dict):
            continue
        item = dict(src)
        item.pop("periods", None)
        item["exam_date"] = normalize_exam_date(item.get("exam_date"))
        exam_date = str(item.get("exam_date") or "").strip()
        if not periods:
            periods.append(item)
            continue
        if not exam_date:
            periods[-1] = merge_report_payload(periods[-1], item)
            continue
        exact = next((
            i for i, period in enumerate(periods)
            if str(period.get("exam_date") or "").strip() == exam_date
        ), None)
        if exact is not None:
            periods[exact] = merge_report_payload(periods[exact], item)
            continue
        if len(periods) == 1 and not str(periods[0].get("exam_date") or "").strip():
            periods[0] = merge_report_payload(periods[0], item)
            continue
        periods.append(item)
    for period in periods:
        period.pop("periods", None)
    return _sort_period_payloads(periods)
