"""回归：AI 框架审计 4 个新严重问题（2026-10-11）。

🔴-2 pending 确认把追问当确认记账；
🔴-3 _MEAL_CAPTION 把提问当打卡；
🔴-4 RAG 片段绕过输出红线；
🔴-5 语音先 ASR 后过授权门。
"""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# ---------- 🔴-2：pending 确认 ----------

from shared.utils.confirm_intent import (
    confirm_decision,
    explicit_confirm_combo,
    looks_like_question,
)
from shared.utils.meal_critique import wants_photo_auto


def _would_force_yes(text, kind="diet"):
    """复刻 gateway/pipeline.py pending 确认分支的强制条件。"""
    decision = confirm_decision(text)
    return bool(
        decision is None
        and kind in ("diet", "exercise")
        and not looks_like_question(text)
        and (explicit_confirm_combo(text) or wants_photo_auto(text))
    )


def test_question_not_forced_to_yes():
    # 「这个汤怎么样」：旧逻辑 wants_photo_analysis 命中「怎么样」→ 强制记账
    assert looks_like_question("这个汤怎么样") is True
    assert _would_force_yes("这个汤怎么样") is False
    assert _would_force_yes("这顿饭怎么吃比较好？") is False
    assert _would_force_yes("为什么汤里有油花吗") is False


def test_explicit_confirm_still_yes():
    assert confirm_decision("记下") == "yes"
    assert confirm_decision("下次直接分析记下") == "yes"
    assert confirm_decision("分析完记下吧") == "yes"  # confirm_decision 本身已覆盖
    # 明确组合走强制分支（confirm_decision 拿不准、但意图明确的措辞）
    assert explicit_confirm_combo("行，分析完记吧") is True
    assert _would_force_yes("行，分析完记吧") is True
    assert confirm_decision("直接帮我分析记下") == "yes"
    assert _would_force_yes("行，分析完记吧") is True


# ---------- 🔴-3：_MEAL_CAPTION ----------

from shared.utils.photo_intent import is_meal_log_caption, is_meal_question


def test_question_caption_not_forced_log():
    texts = ["[图片] 深褐色清汤", "晚饭吃什么好"]
    assert is_meal_log_caption(texts) is False
    assert is_meal_question(texts) is True


def test_explicit_caption_still_logs():
    assert is_meal_log_caption(["[图片] xxx", "我的晚餐"]) is True
    assert is_meal_log_caption(["[图片] xxx", "今天的午饭"]) is True
    assert is_meal_log_caption(["[图片] xxx", "这是我的早餐"]) is True
    assert is_meal_question(["[图片] xxx", "我的晚餐"]) is False


# ---------- 🔴-4：RAG 片段输出红线复检 ----------

from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction


def _qa_output():
    return SimpleNamespace(
        intent=SimpleNamespace(value="qa"),
        reply_lock=None,
        extracted_data=SimpleNamespace(metrics=[], exercise=[]),
    )


def _gen_with_hit(content, category="general"):
    item = SimpleNamespace(category=category, title="测试条目", content=content)
    gen = ReplyGenerator()
    gate_result = SimpleNamespace(action=GateAction.ALLOW, reply="好的，这是通识建议。")
    return gen.generate(
        user_text="血糖高怎么办",
        gate_result=gate_result,
        understanding_output=_qa_output(),
        knowledge_search=lambda q: [(item, 0.9)],
    )


def test_rag_drug_snippet_stripped():
    out = _gen_with_hit("建议服用二甲双胍，每日两次，随餐服用。")
    # 含用药建议的片段必须被去掉，只保留闸门放行过的原回复
    assert "二甲双胍" not in out
    assert "好的，这是通识建议。" in out


def test_rag_benign_snippet_kept():
    out = _gen_with_hit("蔬菜每天建议吃够一斤，深色蔬菜占一半。")
    assert "膳食指南" not in out  # title 是「测试条目」
    assert "测试条目" in out
    assert "蔬菜每天建议吃够一斤" in out


# ---------- 🔴-5：语音授权门前移 ----------

import gateway.pipeline as pl


def _make_pipeline(monkeypatch, consented):
    """只装配 _process_msg voice 分支需要的最小依赖。"""
    pipe = pl.KfPipeline.__new__(pl.KfPipeline)
    pipe.kf = MagicMock()
    pipe.kf.get_media.return_value = b"fake-audio-bytes"
    pipe.voice_asr = MagicMock()
    pipe.voice_asr.transcribe.return_value = "转写文本"
    sent = []
    pipe._send = lambda kf, uid, content: sent.append((kf, uid, content))
    monkeypatch.setattr(
        "shared.utils.wecom_nickname.ensure_nickname", lambda *a, **k: None
    )
    profile = SimpleNamespace(consented_at="2024-01-01" if consented else None)
    repo = MagicMock()
    repo.get_or_create.return_value = profile
    monkeypatch.setattr(pl, "ClientRepository", MagicMock(return_value=repo))
    monkeypatch.setattr(pl, "get_session", MagicMock())
    # _pre_dispatch 不应被测到：未授权时根本到不了它
    pipe._pre_dispatch = MagicMock(return_value=True)
    return pipe, sent


def _voice_msg():
    return {
        "msgtype": "voice",
        "origin": pl.ORIGIN_EXTERNAL,
        "external_userid": "u_voice_1",
        "msgid": "m_voice_1",
        "send_time": int(time.time()),
        "voice": {"media_id": "mid_1"},
    }


@pytest.mark.asyncio
async def test_voice_unconsented_no_asr(monkeypatch):
    pipe, sent = _make_pipeline(monkeypatch, consented=False)
    await pipe._process_msg("kf_1", _voice_msg())
    # 未授权：音频不得上传 ASR，直接回授权话术
    pipe.voice_asr.transcribe.assert_not_called()
    pipe._pre_dispatch.assert_not_called()
    assert sent and sent[0][2] == pl.sm.CONSENT_REQUIRED


@pytest.mark.asyncio
async def test_voice_consented_asr_called(monkeypatch):
    pipe, sent = _make_pipeline(monkeypatch, consented=True)
    await pipe._process_msg("kf_1", _voice_msg())
    # 已授权：正常转写，走后续链路
    pipe.voice_asr.transcribe.assert_called_once()
