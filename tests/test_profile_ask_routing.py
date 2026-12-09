"""S9 画像入口：只有明确要打开/修改表单才短路。

用档案要建议（「你有我的健康档案吧，能给点建议吗」）必须进理解→闸门→合成，
不能因为完整度 1.0 或裸「健康档案」回改档链接。
方案依从短确认不含这些词，不进画像入口。
"""
from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import MessageLog
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Intent, QaSubtype, UnderstandingOutput

KF = "kf_profile_ask"
USER = "u_profile_ask"

# 线上大熊原句，以及审阅里的第二条回归钉
ADVICE_USING_PROFILE = (
    "你有我的健康档案吧，能给点建议吗",
    "根据我的档案看看适不适合吃氨糖",
)
# 像入口、但在要建议：动词命中也必须放行
ADVICE_SHAPED_LIKE_ENTRY = (
    "完善健康档案，能给点建议吗",
    "打开我的画像看看适不适合吃氨糖",
    "根据我的画像结合一下能不能给建议",
)
FORM_ASKS = ("完善健康档案", "打开我的画像")
SHORT_CONFIRMS = (
    "吃了", "没吃", "吃过了", "今天吃了", "鱼油吃了",
    "昨天的没吃，今天的吃了",
)


def _matches(patterns, text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def is_profile_entry(text: str) -> bool:
    """与管道 S9 同一条件：入口句式，且没有问答线索。"""
    return (_matches(sm.PROFILE_ASK_PATTERNS, text)
            and not _matches(sm.PROFILE_QA_CUE_PATTERNS, text))


class _Kf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class _Understand:
    def __init__(self):
        self.calls: list[dict] = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls.append({
            "batch": list(message_batch),
            "client": dict(client_context),
            "summary": session_summary,
        })
        summary = (client_context or {}).get("profile_summary") or ""
        draft = (
            f"按档案（{summary}）来看，氨糖适不适合还要结合关节感受，"
            "不能只靠一句通用说法决定。"
        )
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.QA,
                qa_subtype=QaSubtype.LIFESTYLE,
                extracted_data=ExtractedData(),
                draft_reply=draft,
            ),
            parse_error=False,
            model="stub",
            raw="",
        )


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_profile_ask_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    kf = _Kf()
    understander = _Understand()
    pipe = KfPipeline(
        kf=kf, understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, kf, understander


def _fill(complete: bool) -> None:
    if not complete:
        return
    s = db.get_session()
    try:
        ClientRepository(s).update_profile(
            USER, KF, age=45, gender="男",
            tags=[], tags_confirmed=True, meds=[], meds_confirmed=True)
    finally:
        s.close()


def _say(pipe, text, msgid):
    msg = {
        "msgtype": "text", "origin": 3, "external_userid": USER,
        "msgid": msgid, "text": {"content": text},
    }
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _out_logs():
    s = db.get_session()
    try:
        rows = list(s.scalars(select(MessageLog).where(
            MessageLog.direction == "out")))
        return rows
    finally:
        s.close()


def _edit_link_template(text: str) -> bool:
    """改档链接模板（已填好 / 请填写），不是问答正文。"""
    return (
        "已经填好" in text
        or "如需修改或更新" in text
        or "请先完善健康档案" in text
        or "/h5/profile" in text
    )


# ---------- 词表 ----------

@pytest.mark.parametrize("text", [
    "完善健康档案",
    "打开我的画像",
    "我的画像",
    "个人画像",
    "完善资料",
    "完善信息",
    "填写档案",
    "修改健康资料",
    "更新画像",
    "打开健康档案",
    "完善一下我的健康档案",
])
def test_form_open_phrases_match(text):
    assert is_profile_entry(text), text


@pytest.mark.parametrize("text", [
    *ADVICE_USING_PROFILE,
    *ADVICE_SHAPED_LIKE_ENTRY,
    "健康档案",
    "资料怎么样",
    "健康资料怎么样",
    "个人资料怎么样",
    "我的健康档案",
    "打开档案页",
    "打开档案本",
    *SHORT_CONFIRMS,
])
def test_non_edit_phrases_do_not_match(text):
    assert not is_profile_entry(text), text


def test_qa_cue_blocks_even_when_entry_pattern_matches():
    """动词 + 档案/画像 已经像入口，问答线索仍然否决短路。"""
    for text in ADVICE_SHAPED_LIKE_ENTRY:
        assert _matches(sm.PROFILE_ASK_PATTERNS, text), text
        assert _matches(sm.PROFILE_QA_CUE_PATTERNS, text), text
        assert not is_profile_entry(text), text


# ---------- 管道 ----------

@pytest.mark.parametrize("text", FORM_ASKS)
def test_explicit_form_ask_sends_profile_link(env, text):
    pipe, kf, understander = env
    _fill(True)
    _say(pipe, text, "m-form-" + text[:2])
    assert len(understander.calls) == 1
    reply = kf.sent[-1]
    assert "已经填好" in reply
    assert "45 岁" in reply
    assert "/h5/profile" in reply
    assert _out_logs()[-1].gate_action == "profile_link"


def test_incomplete_form_ask_uses_please_fill_copy(env):
    """完整度只选文案：没填完仍给链接，但是「请填写」而不是「已经填好」。"""
    pipe, kf, understander = env
    _say(pipe, "完善健康档案", "m-fill")
    assert len(understander.calls) == 1
    reply = kf.sent[-1]
    assert "请先完善健康档案" in reply
    assert "/h5/profile" in reply
    assert "已经填好" not in reply
    assert _out_logs()[-1].gate_action == "profile_link"


@pytest.mark.parametrize("text", ADVICE_USING_PROFILE + ADVICE_SHAPED_LIKE_ENTRY)
def test_advice_using_profile_goes_through_qa(env, text):
    """完整度 1.0 也不把「用档案要建议」截成改档链接。"""
    pipe, kf, understander = env
    _fill(True)
    _say(pipe, text, "m-qa")
    assert len(understander.calls) == 1
    ctx = understander.calls[0]["client"]
    assert ctx["profile_completeness"] == 1.0
    assert ctx["age"] == 45
    assert "45 岁" in (ctx.get("profile_summary") or "")
    assert understander.calls[0]["batch"] == [text]
    reply = kf.sent[-1]
    assert not _edit_link_template(reply), reply
    assert "45 岁" in reply  # 档案摘要进了理解层，并出现在问答草稿里
    outs = _out_logs()
    assert outs[-1].gate_action == "allow"
    assert all(row.gate_action != "profile_link" for row in outs)


@pytest.mark.parametrize("text", ADVICE_USING_PROFILE)
def test_incomplete_advice_does_not_take_profile_link(env, text):
    """完整度不是路由条件：没填完的「给建议」也不进 profile_link。"""
    pipe, kf, understander = env
    _say(pipe, text, "m-thin")
    assert len(understander.calls) == 1
    assert understander.calls[0]["batch"] == [text]
    assert all(row.gate_action != "profile_link" for row in _out_logs())
    reply = kf.sent[-1]
    assert "请先完善健康档案" not in reply
    assert "已经填好" not in reply
    assert "如需修改或更新" not in reply


def test_short_confirm_still_not_profile_link(env):
    """方案依从短确认不进画像入口（完整度 1.0 也不行）。"""
    pipe, kf, understander = env
    _fill(True)
    for i, text in enumerate(SHORT_CONFIRMS):
        assert pipe._pre_dispatch(KF, USER, text, f"m-adh-{i}") is False
    assert understander.calls == []
    assert kf.sent == []
    assert all(row.gate_action != "profile_link" for row in _out_logs())
