"""体检 OCR：先缩边、超时默认 60s、超时后再缩小重试一次。

真机复测（部署后人工，本文件不调真 VL）：

H1 大熊同拼图，或先压缩再发：至少一次不再双模型都超时，journal 出现
   「体检报告提取成功」。
H2 成功日志含 periods= 与 exam_dates=。图上若有 2026-10-12 与 2026-10-29，
   这两个日期应出现在日志里。库内亲属张华斌要么不少于两行，要么日志诚实
   只有一期。没有指标的日期不得另开一行。
H3 两期各发一张清晰图：两行 health_report，并可对照。不要求拼图那张成功。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import tempfile
from pathlib import Path

import httpx
from PIL import Image

from ai_platform.understand.report_ocr import (
    DEFAULT_REPORT_OCR_TIMEOUT_S,
    LAB_VL_HARD_MAX_BYTES,
    LAB_VL_HARD_MAX_EDGE,
    LAB_VL_MAX_BYTES,
    LAB_VL_MAX_EDGE,
    PROMPT_PATH,
    ReportExtraction,
    ReportExtractor,
    prepare_lab_vl_image,
)


def _oversized_jpeg() -> bytes:
    cached = getattr(_oversized_jpeg, "_cache", None)
    if cached is None:
        width, height = 2400, 1800
        image = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=90)
        cached = buf.getvalue()
        _oversized_jpeg._cache = cached
    return cached


def _small_jpeg() -> bytes:
    image = Image.new("RGB", (640, 480), (250, 250, 250))
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _edge(data: bytes) -> int:
    with Image.open(io.BytesIO(data)) as image:
        return max(image.size)


class _Resp:
    def __init__(self, content: str):
        self._content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class _Scripted:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []

    def post(self, url, headers=None, json=None):
        self.calls.append(json)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _sent_jpeg(body: dict) -> bytes:
    url = body["messages"][1]["content"][0]["image_url"]["url"]
    return base64.b64decode(url.split(",", 1)[1])


def _chain(monkeypatch):
    monkeypatch.setattr(
        "ai_platform.understand.report_ocr.vl_model_chain",
        lambda: ["qwen3.8-max", "qwen3.7-plus"],
    )


def _extractor(client) -> ReportExtractor:
    extractor = ReportExtractor(api_key="k", timeout=60)
    extractor.client.close()
    extractor.client = client
    return extractor


def _lab_json(*, periods, exam_date="2026.10.12", metric_name="甘油三酯", metric_value=2.38):
    return json.dumps({
        "doc_kind": "lab_report",
        "patient_name": "张三",
        "age": 45,
        "gender": "男",
        "exam_date": exam_date,
        "summary": "提取",
        "metrics": [{
            "type": "other",
            "name": metric_name,
            "value": metric_value,
            "unit": "mmol/L",
            "category": "biochem",
            "flag": "H",
        }] if metric_name else [],
        "findings": [],
        "periods": periods,
    }, ensure_ascii=False)


def _two_period_json() -> str:
    return _lab_json(
        exam_date="2026-10-29",
        metric_name="",
        periods=[
            {
                "exam_date": "20261012",
                "metrics": [{
                    "type": "blood_glucose", "name": "空腹血糖",
                    "value": 6.1, "unit": "mmol/L", "category": "biochem", "flag": "N",
                }],
                "findings": [],
                "summary": "10月12日",
            },
            {
                "exam_date": "2026.10.29",
                "metrics": [{
                    "type": "blood_glucose", "name": "空腹血糖",
                    "value": 7.2, "unit": "mmol/L", "category": "biochem", "flag": "H",
                }],
                "findings": [],
                "summary": "10月29日",
            },
        ],
    )


def _success_lines(caplog) -> list[str]:
    return [
        rec.getMessage() for rec in caplog.records
        if rec.name == "report_ocr" and "体检报告提取成功" in rec.getMessage()
    ]


class _Kf:
    def __init__(self, image: bytes):
        self.image = image
        self.sent = []

    def trans_service_state(self, *args, **kwargs):
        return {"errcode": 0}

    def send_text(self, *args, **kwargs):
        self.sent.append(args[-1] if args else "")
        return {"errcode": 0}

    def get_media(self, media_id):
        return self.image


def _setup(monkeypatch, prefix):
    from persistence import db

    workdir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    monkeypatch.delenv("REPORT_OCR_TIMEOUT", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


def _pipeline(monkeypatch, workdir, image: bytes, extractor):
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline

    kf = _Kf(image)
    kwargs = dict(
        kf=kf,
        understander=Understander(api_key=""),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    if extractor is not None:
        kwargs["report_extractor"] = extractor
    pipe = KfPipeline(**kwargs)

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)
    return pipe, kf


def _consent(user, kf_id):
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(user, kf_id, sm.CONSENT_VERSION)
        repo.update_profile(user, kf_id, age=45, gender="男")
        repo.set_nickname(user, "张三")
    finally:
        session.close()


def _run(pipe, kf_id, messages, *, flush=True):
    async def _go():
        for msg in messages:
            await pipe._process_msg(kf_id, msg)
        if flush:
            await pipe.debouncer.flush_all()

    asyncio.run(_go())


def _image_msg(user, kf_id, msgid):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _text_msg(user, content, msgid):
    return {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": content},
    }


def _report_dates(user, kf_id) -> list[str]:
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf_id)
        rows = ReportRepository(session).list_reports(profile.id)
        return [row.exam_date for row in rows]
    finally:
        session.close()


def test_t_timeout_config_default_60_and_env_override(monkeypatch):
    monkeypatch.delenv("REPORT_OCR_TIMEOUT", raising=False)
    plain = ReportExtractor(api_key="k")
    try:
        assert DEFAULT_REPORT_OCR_TIMEOUT_S == 60.0
        assert plain.timeout == 60.0
        assert plain.timeout != 120
        assert plain.client.timeout.read == 60.0
        assert plain.client.timeout.connect == 60.0
        assert plain.client.timeout.write == 60.0
        assert plain.client.timeout.pool == 60.0
    finally:
        plain.client.close()

    monkeypatch.setenv("REPORT_OCR_TIMEOUT", "21.5")
    overridden = ReportExtractor(api_key="k")
    try:
        assert overridden.timeout == 21.5
        assert overridden.client.timeout.read == 21.5
    finally:
        overridden.client.close()

    forced = ReportExtractor(api_key="k", timeout=7)
    try:
        assert forced.timeout == 7.0
    finally:
        forced.client.close()

    monkeypatch.setenv("REPORT_OCR_TIMEOUT", "nope")
    bad = ReportExtractor(api_key="k")
    try:
        assert bad.timeout == 60.0
    finally:
        bad.client.close()

    monkeypatch.setenv("REPORT_OCR_TIMEOUT", "0")
    zero = ReportExtractor(api_key="k")
    try:
        assert zero.timeout == 60.0
    finally:
        zero.client.close()


def test_t_timeout_config_pipeline_reads_env(monkeypatch):
    """pipeline 不另传 timeout，构造器吃默认或 REPORT_OCR_TIMEOUT。"""
    workdir = _setup(monkeypatch, "t_to_")
    pipe, _kf = _pipeline(monkeypatch, workdir, b"", None)
    try:
        assert type(pipe.report_extractor) is ReportExtractor
        assert pipe.report_extractor.timeout == 60.0
        assert pipe.report_extractor.client.timeout.read == 60.0
    finally:
        pipe.report_extractor.client.close()

    monkeypatch.setenv("REPORT_OCR_TIMEOUT", "21.5")
    pipe2, _kf2 = _pipeline(monkeypatch, workdir, b"", None)
    try:
        assert pipe2.report_extractor.timeout == 21.5
        assert pipe2.report_extractor.client.timeout.read == 21.5
    finally:
        pipe2.report_extractor.client.close()


def test_t_resize_pre_limits_long_edge_and_bytes():
    original = _oversized_jpeg()
    with Image.open(io.BytesIO(original)) as image:
        assert max(image.size) > LAB_VL_MAX_EDGE
    assert len(original) > LAB_VL_MAX_BYTES

    primary = prepare_lab_vl_image(original, profile="primary")
    assert primary.resized is True
    assert primary.profile == "primary"
    assert primary.data != original
    assert len(primary.data) < len(original)
    assert len(primary.data) <= LAB_VL_MAX_BYTES
    assert primary.edge <= LAB_VL_MAX_EDGE
    assert _edge(primary.data) <= LAB_VL_MAX_EDGE

    harder = prepare_lab_vl_image(original, profile="harder")
    assert harder.resized is True
    assert len(harder.data) < len(primary.data)
    assert len(harder.data) <= LAB_VL_HARD_MAX_BYTES
    assert harder.edge <= LAB_VL_HARD_MAX_EDGE
    assert _edge(harder.data) <= LAB_VL_HARD_MAX_EDGE

    small = _small_jpeg()
    same = prepare_lab_vl_image(small, profile="primary")
    assert same.data == small
    assert same.resized is False
    assert same.edge == 640

    passthrough = prepare_lab_vl_image(b"not-an-image", profile="primary")
    assert passthrough.data == b"not-an-image"
    assert passthrough.resized is False
    assert passthrough.edge == 0


def test_t_resize_pre_cache_key_uses_original_not_resized(monkeypatch):
    """缓存 sha1 用客户原图。缩图字节查不到这条，除非 media_id 相同。"""
    workdir = _setup(monkeypatch, "t_cache_")
    pipe, _kf = _pipeline(monkeypatch, workdir, b"", ReportExtractor(api_key=""))
    original = _oversized_jpeg()
    fitted = prepare_lab_vl_image(original, profile="primary")
    assert fitted.data != original
    extraction = ReportExtraction(
        doc_kind="lab_report", patient_name="张三", exam_date="2026-10-12")
    pipe._lab_image_cache_put("user-a", "mid-1", original, extraction)

    original_sha = hashlib.sha1(original).hexdigest()
    fitted_sha = hashlib.sha1(fitted.data).hexdigest()
    stored = list(pipe._lab_image_cache)
    assert any(original_sha in key for key in stored)
    assert not any(fitted_sha in key for key in stored)

    keys_original = pipe._lab_image_cache_keys("user-a", "", original)
    keys_fitted = pipe._lab_image_cache_keys("user-a", "", fitted.data)
    assert keys_original != keys_fitted
    assert any(original_sha in key for key in keys_original)
    assert any(fitted_sha in key for key in keys_fitted)

    hit = pipe._lab_image_cache_get("user-a", "", original)
    assert hit is not None
    assert hit.exam_date == "2026-10-12"
    assert pipe._lab_image_cache_get("user-a", "mid-2", original) is not None
    assert pipe._lab_image_cache_get("user-a", "", fitted.data) is None
    # 同一个 media_id 仍是那次上传，不因调用方手里拿着缩图而失效。
    assert pipe._lab_image_cache_get("user-a", "mid-1", fitted.data) is not None


def test_t_resize_pre_extract_posts_fitted_bytes(monkeypatch):
    _chain(monkeypatch)
    original = _oversized_jpeg()
    client = _Scripted([_Resp(_lab_json(periods=[]))])
    result = _extractor(client).extract(original)
    assert result is not None
    assert len(client.calls) == 1
    assert client.calls[0]["model"] == "qwen3.8-max"
    sent = _sent_jpeg(client.calls[0])
    assert sent != original
    assert len(sent) <= LAB_VL_MAX_BYTES
    assert _edge(sent) <= LAB_VL_MAX_EDGE
    assert hashlib.sha1(sent).digest() != hashlib.sha1(original).digest()


def test_t_timeout_then_retry_resize_persists_once(monkeypatch, caplog):
    """首模型读超时后缩小再试一次。成功只入库一轮，不打备用模型。"""
    from persistence.report_repository import ReportRepository

    caplog.set_level(logging.INFO, logger="report_ocr")
    _chain(monkeypatch)
    original = _oversized_jpeg()
    client = _Scripted([
        httpx.ReadTimeout("The read operation timed out"),
        _Resp(_two_period_json()),
    ])
    workdir = _setup(monkeypatch, "t_retry_")
    user, kf_id = "u_retry", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipeline(monkeypatch, workdir, original, _extractor(client))
    calls = {"n": 0}
    original_append = ReportRepository.append_for_subject

    def _counted(self, *args, **kwargs):
        calls["n"] += 1
        return original_append(self, *args, **kwargs)

    monkeypatch.setattr(ReportRepository, "append_for_subject", _counted)
    _run(pipe, kf_id, [_image_msg(user, kf_id, "img1")], flush=False)

    assert calls["n"] == 2
    assert sorted(_report_dates(user, kf_id)) == ["2026-10-12", "2026-10-29"]
    assert len(client.calls) == 2
    assert [body["model"] for body in client.calls] == ["qwen3.8-max", "qwen3.8-max"]
    first = _sent_jpeg(client.calls[0])
    second = _sent_jpeg(client.calls[1])
    assert len(first) <= LAB_VL_MAX_BYTES
    assert _edge(first) <= LAB_VL_MAX_EDGE
    assert len(second) < len(first)
    assert len(second) <= LAB_VL_HARD_MAX_BYTES
    assert _edge(second) <= LAB_VL_HARD_MAX_EDGE
    assert "识别超时请再发图" not in "\n".join(kf.sent)

    lines = _success_lines(caplog)
    assert len(lines) == 1
    assert "doc_kind=lab_report" in lines[0]
    assert "periods=2" in lines[0]
    assert "exam_dates=2026-10-12,2026-10-29" in lines[0]
    assert "空腹血糖" not in lines[0]

    original_sha = hashlib.sha1(original).hexdigest()
    stored = list(pipe._lab_image_cache)
    assert any(original_sha in key for key in stored)
    assert not any(hashlib.sha1(first).hexdigest() in key for key in stored)
    assert not any(hashlib.sha1(second).hexdigest() in key for key in stored)


def test_timeout_on_each_model_retries_harder_once(monkeypatch):
    """每个模型最多一次缩小重试。第一模型两次超时后，备用模型从 primary 再开始。"""
    _chain(monkeypatch)
    original = _oversized_jpeg()
    client = _Scripted([
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ReadTimeout("The read operation timed out"),
        _Resp(_lab_json(periods=[])),
    ])
    result = _extractor(client).extract(original)
    assert result is not None
    assert result.exam_date == "2026-10-12"
    assert [body["model"] for body in client.calls] == [
        "qwen3.8-max", "qwen3.8-max", "qwen3.7-plus",
    ]
    sent = [_sent_jpeg(body) for body in client.calls]
    assert len(sent[1]) < len(sent[0])
    assert sent[2] == sent[0]


def test_timeout_without_smaller_image_goes_to_fallback(monkeypatch):
    _chain(monkeypatch)
    small = _small_jpeg()
    assert prepare_lab_vl_image(small, profile="harder").data == small
    client = _Scripted([
        httpx.ReadTimeout("The read operation timed out"),
        _Resp(_lab_json(periods=[])),
    ])
    result = _extractor(client).extract(small)
    assert result is not None
    assert [body["model"] for body in client.calls] == ["qwen3.8-max", "qwen3.7-plus"]
    assert _sent_jpeg(client.calls[0]) == small
    assert _sent_jpeg(client.calls[1]) == small


def test_http_error_does_not_resize_retry(monkeypatch):
    _chain(monkeypatch)
    original = _oversized_jpeg()
    request = httpx.Request("POST", "https://example.test/vl")
    response = httpx.Response(500, request=request)
    client = _Scripted([
        httpx.HTTPStatusError("bad", request=request, response=response),
        _Resp(_lab_json(periods=[])),
    ])
    result = _extractor(client).extract(original)
    assert result is not None
    assert [body["model"] for body in client.calls] == ["qwen3.8-max", "qwen3.7-plus"]
    assert _sent_jpeg(client.calls[0]) == _sent_jpeg(client.calls[1])


def test_t_log_periods_on_every_successful_extract(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="report_ocr")
    _chain(monkeypatch)
    small = _small_jpeg()

    caplog.clear()
    two = _extractor(_Scripted([_Resp(_two_period_json())])).extract(small)
    assert two is not None and len(two.periods) == 2
    lines = _success_lines(caplog)
    assert len(lines) == 1
    assert "doc_kind=lab_report" in lines[0]
    assert "periods=2" in lines[0]
    assert "exam_dates=2026-10-12,2026-10-29" in lines[0]
    assert "空腹血糖" not in lines[0]
    assert f"image_bytes={len(small)}" in lines[0]

    caplog.clear()
    one = _extractor(_Scripted([_Resp(_lab_json(periods=[]))])).extract(small)
    assert one is not None and one.periods == []
    assert one.exam_date == "2026-10-12"
    lines = _success_lines(caplog)
    assert len(lines) == 1
    assert "periods=0" in lines[0]
    assert "exam_dates=2026-10-12" in lines[0]
    assert "甘油三酯" not in lines[0]
    assert "2.38" not in lines[0]

    caplog.clear()
    empty = _extractor(_Scripted([
        _Resp(_lab_json(periods=[], exam_date=None, metric_name="白细胞", metric_value=6)),
    ])).extract(small)
    assert empty is not None and empty.periods == []
    assert empty.exam_date is None
    lines = _success_lines(caplog)
    assert len(lines) == 1
    assert "periods=0" in lines[0]
    assert "exam_dates= image_bytes=" in lines[0]
    assert "白细胞" not in lines[0]


def test_t_timeout_total_failure_keeps_ocr_retry_copy(monkeypatch):
    """两模型连同缩小重试都超时：仍是原来的「识别超时请再发图。」，不入库。"""
    from persistence.report_repository import ReportRepository

    _chain(monkeypatch)
    original = _oversized_jpeg()
    client = _Scripted([
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ReadTimeout("The read operation timed out"),
        httpx.ReadTimeout("The read operation timed out"),
    ])
    workdir = _setup(monkeypatch, "t_fail_")
    user, kf_id = "u_fail", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipeline(monkeypatch, workdir, original, _extractor(client))

    def _forbid_describe(*args, **kwargs):
        raise AssertionError("识别全失败且对比还挂着，不应走图片描述")

    def _forbid_understand(*args, **kwargs):
        from ai_platform.understand.understander import UnderstandResult
        from shared.schemas.understanding import ExtractedData, UnderstandingOutput
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")

    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    monkeypatch.setattr(pipe.understander, "understand", _forbid_understand)
    calls = {"n": 0}
    original_append = ReportRepository.append_for_subject

    def _counted(self, *args, **kwargs):
        calls["n"] += 1
        return original_append(self, *args, **kwargs)

    monkeypatch.setattr(ReportRepository, "append_for_subject", _counted)
    _run(pipe, kf_id, [_text_msg(user, "对比", "t1")])
    _run(pipe, kf_id, [_image_msg(user, kf_id, "img1")], flush=False)

    assert calls["n"] == 0
    assert _report_dates(user, kf_id) == []
    assert len(client.calls) == 4
    assert [body["model"] for body in client.calls] == [
        "qwen3.8-max", "qwen3.8-max", "qwen3.7-plus", "qwen3.7-plus",
    ]
    assert "识别超时请再发图" in "\n".join(kf.sent)
    assert (kf_id, user) in pipe._pending_lab_compare


def test_prompt_report_stays_v1_3():
    assert PROMPT_PATH.name == "prompt_report_v1.3.md"
    text = PROMPT_PATH.read_text(encoding="utf-8")
    assert text.startswith("# 体检报告结构化提取提示词 v1.3")
    assert "periods" in text
