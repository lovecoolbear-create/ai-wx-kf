"""S15 纠错撤销：意图识别 + 改/删最近一条 + 留痕审计（全链路）"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.converse.turn import TurnResult
from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import ClientProfile, HealthRecord
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Metric, UnderstandingOutput
from shared.utils.correction import detect_correction

KF = "kf_correct"
USER = "u_correct"


# ---------- 纯代码意图识别 ----------

def test_detect_modify_with_value_and_hint():
    c = detect_correction("刚才记错了，是7.8")
    assert c.action == "modify" and c.value == 7.8 and c.metric_hint is None

    c2 = detect_correction("血糖写错了，其实是6.2")
    assert c2.action == "modify" and c2.value == 6.2 and c2.metric_hint == "blood_glucose"


def test_detect_delete():
    assert detect_correction("撤销刚才那条").action == "delete"
    assert detect_correction("删掉") is not None


def test_detect_none_for_normal_text():
    assert detect_correction("今天血糖7.8") is None
    assert detect_correction("改天再说") is None
    assert detect_correction("其实我不太确定") is None  # 无数字、无错词，不劫持
    assert detect_correction("") is None


# ---------- 管道集成 ----------

class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class _CorrectionScript:
    """模型替身：把识别结果译成动作。执行器负责拒绝含糊或对不上的修改。"""

    force = True
    available = True

    def complete(self, ctx):
        spec = detect_correction(ctx.get("user_text") or "")
        if spec is None:
            return TurnResult(reply="嗯，我在。", actions=[], model="stub")
        if spec.action == "delete":
            return TurnResult(
                reply="那条我帮你撤掉了，别的记录不动。",
                actions=[{"op": "revoke_record"}], model="stub")
        action = {"op": "correct_metric"}
        if spec.metric_hint:
            action["type"] = spec.metric_hint
        if spec.value is not None:
            action["value"] = spec.value
        if spec.value_dia is not None:
            action["value_dia"] = spec.value_dia
        return TurnResult(
            reply="最近这条我按数字看过了。",
            actions=[action], model="stub")


class ChatUnderstander:
    def understand(self, message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=UnderstandingOutput(intent="chat", extracted_data=ExtractedData()),
            parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_corr_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    u = ChatUnderstander()
    pipe = KfPipeline(kf=kf, understander=u,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    pipe.conversationalist = _CorrectionScript()
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf, u


def _seed_record(metrics: list[dict]):
    """直接落一条带 metrics 的打卡（绕过 LLM 理解，专测纠错）"""
    s = db.get_session()
    p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
    ex = ExtractedData(metrics=[Metric(**m) for m in metrics])
    rec = RecordRepository(s).save_input(
        client_id=p.id, raw_text="[seed]", extracted=ex, normalized_metrics=None,
        confidence=1.0, msgid="seed")
    s.close()
    return rec.id


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _latest():
    s = db.get_session()
    p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
    rec = s.scalar(
        select(HealthRecord).where(HealthRecord.client_id == p.id)
        .order_by(HealthRecord.created_at.desc()).limit(1))
    s.close()
    return rec


def test_correct_modify_single_metric(env):
    pipe, kf, _ = env
    _seed_record([{"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}])
    _say(pipe, "刚才记错了，是7.8", "m1")
    assert kf.sent
    assert not any("刚才记错了，是7.8" in m for m in kf.sent)
    assert not any("已为你更正" in m for m in kf.sent)
    rec = _latest()
    assert rec.metrics[0]["value"] == 7.8
    assert rec.original_metrics and rec.original_metrics[0]["value"] == 6.5  # 留痕
    assert rec.edited_at is not None


def test_correct_delete(env):
    pipe, kf, _ = env
    _seed_record([{"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}])
    _say(pipe, "撤销刚才那条", "m1")
    assert kf.sent
    assert not any("撤销刚才那条" in m for m in kf.sent)
    rec = _latest()
    assert rec.metrics == []                       # 软删：清空当前指标
    assert rec.original_metrics and rec.original_metrics[0]["value"] == 6.5
    assert rec.raw_text.startswith("[已撤销]")       # 留痕可审计
    assert rec.edited_at is not None


def test_correct_ambiguous_multiple_metrics(env):
    pipe, kf, _ = env
    _seed_record([
        {"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"},
        {"type": "weight", "value": 70, "unit": "kg"},
    ])
    _say(pipe, "记错了，是7.8", "m1")
    assert kf.sent
    assert not any("记错了，是7.8" in m for m in kf.sent)
    rec = _latest()
    assert rec.metrics[0]["value"] == 6.5           # 未改，等客户指明


def test_correct_hint_mismatch(env):
    pipe, kf, _ = env
    _seed_record([{"type": "weight", "value": 70, "unit": "kg"}])
    _say(pipe, "血糖记错了，是7.8", "m1")
    assert kf.sent
    assert not any("血糖记错了，是7.8" in m for m in kf.sent)
    rec = _latest()
    assert rec.metrics[0]["value"] == 70           # 未改


def test_correct_no_record(env):
    pipe, kf, _ = env
    _say(pipe, "记错了 7.8", "m1")
    assert kf.sent
    assert not any("记错了 7.8" in m for m in kf.sent)
    assert _latest() is None


def test_correct_need_value(env):
    pipe, kf, _ = env
    _seed_record([{"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}])
    _say(pipe, "血糖记错了", "m1")
    assert kf.sent
    assert not any("血糖记错了" in m for m in kf.sent)
    rec = _latest()
    assert rec.metrics[0]["value"] == 6.5           # 没给数，未改
