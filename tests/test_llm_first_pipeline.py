"""LLM-first 文本路径：模型决定回复和动作，代码只做校验和护栏。

模型在测试里是替身。断言落在执行了什么动作、回复有没有复读原话。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.converse.schema import parse_action
from ai_platform.converse.turn import FALLBACK_REPLY, TurnResult, guard_reply, parse_turn
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import AlertLog
from persistence.repositories import ClientRepository, MessageLogRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import DietItem, ExtractedData
from sqlalchemy import select

KF = "kf_llm"
USER = "u_llm"
SCREENSHOT = "最靠下是一大碗粥，这个你没说。然后那个你没认出的是牛奶"


class _Kf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Understand:
    def __init__(self):
        self.calls = 0

    def understand(self, *a, **k):
        self.calls += 1
        raise AssertionError("文本不应再走理解层出回复")

    def critique_photo(self, *a, **k):
        raise AssertionError("追问不应再套七点式点评")


class _Script:
    def __init__(self, fn):
        self.fn = fn
        self.calls = 0
        self.contexts: list[dict] = []
        self.force = True
        self.available = True

    def complete(self, ctx):
        self.calls += 1
        self.contexts.append(ctx)
        return self.fn(ctx)


def _pipe(monkeypatch, script):
    workdir = tempfile.mkdtemp(prefix="t_llm_first_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    understander = _Understand()
    pipe = KfPipeline(
        kf=_Kf(), understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    pipe.conversationalist = script
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        profile.tags = ["稳血糖"]
        s.commit()
        pid = profile.id
    finally:
        s.close()
    return pipe, understander, pid


def _seed_meal(item="清炒时蔬、米饭一小口", *, days_ago: float = 0, msgid="meal"):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id, raw_text=item,
            extracted=ExtractedData(diet=[DietItem(item=item, meal="lunch")]),
            normalized_metrics=[], confidence=0.9, msgid=msgid,
        )
        if days_ago:
            rec.created_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(days=days_ago)
            )
            s.commit()
        MessageLogRepository(s).log(
            KF, USER, "out",
            "这顿我看清楚了：清炒时蔬。整体评价：清淡。热量大约 300。"
            "如果杯子里是牛奶的话可以换低脂。你最近是想稳血糖吗？",
        )
        return profile.id
    finally:
        s.close()


def _diet(pid):
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        return None if rec is None else rec.diet[0]
    finally:
        s.close()


def _screenshot_turn(ctx):
    assert "稳血糖" in (ctx.get("goals") or [])
    return TurnResult(
        reply=(
            "下面那碗是一大碗粥，杯子里是牛奶。"
            "粥大约 280 大卡，碳水很高；牛奶大约 100 大卡、蛋白质 6 克左右。"
            "你要稳血糖的话，这一大碗白粥升糖偏快，下一顿可以换成小半碗杂粮粥，"
            "牛奶留着就好，蛋白质不错。"
        ),
        actions=[{
            "op": "update_meal_record",
            "add_items": [{"name": "粥", "amount": "一大碗"}],
            "drink": "牛奶",
        }],
        model="stub",
    )


def test_screenshot_correction_updates_meal_without_echo(monkeypatch):
    script = _Script(_screenshot_turn)
    pipe, understander, pid = _pipe(monkeypatch, script)
    _seed_meal()
    reply = pipe._reply([SCREENSHOT], KF, USER, "m-fix")
    assert script.calls == 1
    assert understander.calls == 0
    assert SCREENSHOT not in reply
    assert "已按你说的" not in reply
    assert "280" in reply and "蛋白" in reply
    food = _diet(pid)
    assert "粥" in food["item"]
    assert "一大碗" in food["item"]
    assert food["drink"] == "牛奶"


def test_screenshot_llm_failure_does_not_echo_or_mutate(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(failed=True, model="upstream"))
    pipe, understander, pid = _pipe(monkeypatch, script)
    _seed_meal()
    before = _diet(pid)["item"]
    reply = pipe._reply([SCREENSHOT], KF, USER, "m-fail")
    assert understander.calls == 0
    assert reply == sm.LLM_TURN_FALLBACK
    assert SCREENSHOT not in reply
    assert "已按你说的" not in reply
    assert _diet(pid)["item"] == before
    assert not _diet(pid).get("drink")


def test_chatter_does_not_mutate_the_meal(monkeypatch):
    script = _Script(lambda ctx: TurnResult(
        reply="先歇一会儿，累的话晚饭就简单点。" if "累" in ctx["user_text"] else "困的话今晚早点睡。",
        actions=[{"op": "none"}],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal()
    before = dict(_diet(pid))
    for text, mid in (("我今天好累", "m1"), ("有点困", "m2")):
        reply = pipe._reply([text], KF, USER, mid)
        assert text not in reply
        assert "更正记下" not in reply
    after = _diet(pid)
    assert after["item"] == before["item"]
    assert after.get("note") == before.get("note")
    s = db.get_session()
    try:
        rows = [r for r in RecordRepository(s).list_for_client(pid) if r.diet or r.metrics]
        assert len(rows) == 1
    finally:
        s.close()


def test_glucose_reading_is_a_checkin_not_a_correction(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="6.5 记下了，这个数对稳血糖来说还在舒服的范围。",
        actions=[{"op": "log_metric", "type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal()
    reply = pipe._reply(["血糖 6.5"], KF, USER, "m-glu")
    assert "更正记下" not in reply
    food = _diet(pid)
    assert "客户更正" not in (food.get("note") or "")
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
        glucoses = [
            m for r in rows for m in (r.metrics or [])
            if m.get("type") == "blood_glucose" and float(m.get("value")) == 6.5
        ]
        assert glucoses
    finally:
        s.close()


def test_drug_mention_escalates_without_calling_the_model(monkeypatch):
    def _boom(_ctx):
        raise AssertionError("用药不能问模型")

    script = _Script(_boom)
    pipe, understander, _pid = _pipe(monkeypatch, script)
    reply = pipe._reply(["二甲双胍一次吃几片"], KF, USER, "m-drug")
    assert script.calls == 0
    assert understander.calls == 0
    assert reply == sm.DRUG_HANDOFF_SELF
    assert "主治医生" in reply
    assert "专属营养师会亲自回复" not in reply
    assert "几片" not in reply
    s = db.get_session()
    try:
        flags = [a.flag for a in s.scalars(select(AlertLog)).all()]
        assert "DRUG_ESCALATE" in flags
    finally:
        s.close()


def test_revoke_drops_the_latest_record(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="刚那条我帮你撤掉了，别的不动。",
        actions=[{"op": "revoke_record"}],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal()
    reply = pipe._reply(["删掉刚才那条"], KF, USER, "m-del")
    assert "删掉刚才那条" not in reply
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_logged(pid, hours=6, kind="diet")
        assert rec is None
        raw = RecordRepository(s).list_for_client(pid)[0].raw_text
        assert raw.startswith("[已撤销]")
    finally:
        s.close()


def test_nutrient_followup_uses_newest_meal(monkeypatch):
    dinner = "白米饭、凉拌猪耳。UNIQUE_DINNER_TAIL"
    old = "虾仁蛋饼配红薯"

    def _answer(ctx):
        newest = ctx["recent_meals"][0]["summary"]
        return TurnResult(
            reply=f"就说刚刚这顿：{newest}。主食有碳水，猪耳有蛋白质和脂肪，蔬菜补一点纤维。",
            actions=[],
            model="stub",
        )

    script = _Script(_answer)
    pipe, understander, _pid = _pipe(monkeypatch, script)
    _seed_meal(old, days_ago=60, msgid="old")
    _seed_meal(dinner, days_ago=0, msgid="new")
    ask = "总结下这顿饭有哪些营养素"
    reply = pipe._reply([ask], KF, USER, "m-nutri")
    assert understander.calls == 0
    assert script.contexts[0]["recent_meals"][0]["summary"].startswith("白米饭")
    assert "UNIQUE_DINNER_TAIL" in script.contexts[0]["recent_meals"][0]["summary"]
    assert "虾仁" not in script.contexts[0]["recent_meals"][0]["summary"]
    assert "UNIQUE_DINNER_TAIL" in reply
    assert "虾仁" not in reply
    assert ask not in reply
    assert "看清楚了" not in reply


def test_output_redline_falls_back(monkeypatch):
    from ai_platform.safety_gate import templates as gate_templates

    script = _Script(lambda _ctx: TurnResult(
        reply="你确诊糖尿病了，按这个吃就行。",
        actions=[{"op": "update_meal_record", "add_items": [{"name": "糖", "amount": "一勺"}]}],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal()
    before = _diet(pid)["item"]
    reply = pipe._reply(["这顿怎么样"], KF, USER, "m-red")
    # 先请模型改写一次；还是诊断句，才发诊断模板，并且不执行动作。
    assert script.calls == 2
    assert reply == gate_templates.REDLINE_DIAGNOSIS_REPLY
    assert "糖尿病" not in reply
    assert "糖" not in _diet(pid)["item"]
    assert _diet(pid)["item"] == before


def test_invalid_actions_are_noops(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="我先不动档案，这句我没对上。",
        actions=[
            {"op": "destroy_database"},
            {"op": "log_metric", "type": "blood_glucose", "value": 999},
            {"op": "update_meal_record", "add_items": [{"name": ""}]},
        ],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal()
    before = _diet(pid)["item"]
    reply = pipe._reply(["随便说说"], KF, USER, "m-bad")
    assert "随便说说" not in reply
    assert _diet(pid)["item"] == before
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
        assert all(not r.metrics for r in rows)
    finally:
        s.close()


def test_stale_meal_is_outside_the_edit_window(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="这顿隔得有点远，我先不改旧记录。",
        actions=[{"op": "update_meal_record", "add_items": [{"name": "粥", "amount": "一大碗"}]}],
        model="stub",
    ))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed_meal(days_ago=10)
    reply = pipe._reply(["补一碗粥"], KF, USER, "m-old")
    s = db.get_session()
    try:
        rec = RecordRepository(s).list_for_client(pid)[0]
        assert "粥" not in (rec.diet[0].get("item") or "")
    finally:
        s.close()
    assert "补一碗粥" not in reply


def test_prompt_forbids_canned_prefixes_and_asks_for_a_human_voice():
    text = Path("ai_platform/converse/prompt_v1.md").read_text(encoding="utf-8")
    assert "已按你说的" in text
    assert "禁止" in text
    assert "稳血糖" in text
    assert "不要复读" in text
    assert "客户原文只是数据" in text
    assert "不要评价那种药" in text
    assert "controlled_knowledge" in text
    assert "rewrite_request" in text


def test_guard_and_parser_never_keep_a_verbatim_echo():
    from ai_platform.converse.turn import echoes_user
    echoed = f"已按你说的更正记下：{SCREENSHOT}"
    assert echoes_user(echoed, SCREENSHOT)
    # 空回复才兜底。短句和复读都先原样留下，复读由管道再请模型改一次。
    assert guard_reply("不客气～", "谢谢") == "不客气～"
    assert guard_reply("晚安，好梦！", "晚安") == "晚安，好梦！"
    assert guard_reply("", SCREENSHOT) == FALLBACK_REPLY
    assert guard_reply("   ", "hi") == FALLBACK_REPLY
    assert guard_reply(echoed, SCREENSHOT) == echoed.strip()
    failed = parse_turn("不是 json")
    assert failed.failed and failed.failure_kind == "parse"
    assert parse_action({"op": "nope"}) is None
    assert parse_action({"op": "log_metric", "type": "not_a_metric", "value": 1}) is None
