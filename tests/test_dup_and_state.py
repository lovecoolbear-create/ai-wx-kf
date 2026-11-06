"""状态感知测试：重复打卡拦截（覆盖/新增/取消）+ 画像已填好识别

用户需求（2026-09-25）：客服应该有状态——档案填好了再说「完善资料」要识别；
当天已记过的指标再发要提示覆盖，而不是傻记两条或装没听见。
无关的下一句不默认新增，挂起留到客户明确回复覆盖、新增或取消。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import ClientProfile, HealthRecord
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Metric, UnderstandingOutput

KF = "kf_dup"
USER = "u_dup"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


def _input_output(metrics):
    return UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=metrics, diet=[], symptoms=[]),
        draft_reply="已记录。")


def _chat_output():
    return UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="你好呀！")


class QueueUnderstander:
    """按队列依次返回预定输出"""

    def __init__(self, outputs):
        self.outputs = list(outputs)

    def understand(self, message_batch, client_context, session_summary=""):
        out = self.outputs.pop(0) if self.outputs else _chat_output()
        return UnderstandResult(output=out, parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    u = QueueUnderstander([
        _input_output([Metric(type="weight", value=70, unit="kg")]),
        _input_output([Metric(type="weight", value=71, unit="kg")]),
    ])
    pipe = KfPipeline(kf=kf, understander=u,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, kf, u


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _records():
    s = db.get_session()
    try:
        client = s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == USER))
        return list(s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == client.id)))
    finally:
        s.close()


def test_duplicate_asks_then_overwrite(env):
    pipe, kf, u = env
    _say(pipe, "今天体重70", "m1")
    assert len(_records()) == 1

    _say(pipe, "今天体重71", "m2")
    assert "覆盖" in kf.sent[-1] and "新增" in kf.sent[-1]
    assert len(_records()) == 1  # 未确认前不落第二条

    _say(pipe, "覆盖", "m3")
    recs = _records()
    assert len(recs) == 1
    assert recs[0].metrics[0]["value"] == 71.0  # 旧记录被更新


def test_duplicate_asks_then_append(env):
    pipe, kf, u = env
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    _say(pipe, "新增", "m3")
    recs = _records()
    assert len(recs) == 2
    assert {r.metrics[0]["value"] for r in recs} == {70.0, 71.0}


def test_unrelated_reply_does_not_append(env):
    """没回答覆盖/新增：不落第二条，当前消息照常回复，挂起还在。"""
    pipe, kf, u = env
    u.outputs.append(_chat_output())
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    _say(pipe, "不同时期的体检指标", "m3")
    assert len(_records()) == 1
    assert _records()[0].metrics[0]["value"] == 70.0
    assert "覆盖" not in kf.sent[-1] and "新增" not in kf.sent[-1]
    assert (KF, USER) in pipe._pending_overwrite
    _say(pipe, "覆盖", "m4")
    recs = _records()
    assert len(recs) == 1
    assert recs[0].metrics[0]["value"] == 71.0
    assert (KF, USER) not in pipe._pending_overwrite


def test_soft_confirm_and_compare_do_not_append(env):
    """身份软确认、对照句都不是新增。挂起留着，下一次明确新增才写。"""
    pipe, kf, u = env
    u.outputs.append(_chat_output())
    u.outputs.append(_chat_output())
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    _say(pipe, "是", "m3")
    assert len(_records()) == 1
    assert (KF, USER) in pipe._pending_overwrite
    _say(pipe, "这2份报告帮我做下对比", "m4")
    assert len(_records()) == 1
    assert "覆盖" not in kf.sent[-1]
    assert (KF, USER) in pipe._pending_overwrite
    _say(pipe, "新增", "m5")
    assert len(_records()) == 2
    assert (KF, USER) not in pipe._pending_overwrite


def test_cancel_drops_pending_without_write(env):
    pipe, kf, _u = env
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    _say(pipe, "算了", "m3")
    assert kf.sent[-1] == sm.OVERWRITE_CANCELLED
    assert len(_records()) == 1
    assert _records()[0].metrics[0]["value"] == 70.0
    assert (KF, USER) not in pipe._pending_overwrite


def test_profile_complete_state_aware(env):
    """档案已填好：再说「完善资料」不再机械发链接"""
    pipe, kf, u = env
    s = db.get_session()
    try:
        ClientRepository(s).update_profile(
            USER, KF, age=45, gender="男",
            tags=[], tags_confirmed=True, meds=[], meds_confirmed=True)
    finally:
        s.close()
    _say(pipe, "完善资料", "m9")
    reply = kf.sent[-1]
    assert "已经填好" in reply and "45 岁" in reply and "http" in reply


def test_plain_weight_checkin_not_body_comp_compare():
    """10-13 回归：「今天体重70」被体成分对比路径截走，体重没落库。"""
    from shared.utils.report_text import looks_like_body_comp_compare
    for text in ("今天体重70", "体重70.5", "今天体重 71kg"):
        assert not looks_like_body_comp_compare(text), text
    # 真正的体成分对比仍命中
    assert looks_like_body_comp_compare("体重70 体脂率25 帮我对比")
    assert looks_like_body_comp_compare("[图片]体重70\n[图片]体重68")
    assert looks_like_body_comp_compare("体重70 BMI 24")
