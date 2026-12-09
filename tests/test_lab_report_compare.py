"""朋友/亲属体检报告「对比」走化验整理，不编造无权，也不走体成分空对比。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from sqlalchemy import select

from persistence.models import MessageLog
from shared.utils.report_text import (
    format_lab_period_compare, is_lab_compare_cancel,
    is_lab_report_compare_ask, is_lab_report_overall_ask,
    is_sticky_lab_compare_ask, looks_like_body_comp_compare,
)

_BANNED = (
    "无权", "没有权限", "仅为您本人", "不支持第三方",
    "好转", "恶化", "确诊", "用药",
)


def test_friend_compare_utterance_is_lab_overall_not_body_comp():
    batch = "这是我一个朋友两份体检报告\n帮我做下对比"
    assert is_lab_report_compare_ask(batch)
    assert is_lab_report_overall_ask(batch)
    assert not looks_like_body_comp_compare(batch)
    assert is_lab_report_compare_ask("对比这两份体检报告")
    assert is_lab_report_overall_ask("对比这两份体检报告")
    assert is_lab_report_compare_ask("对照一下这两次化验报告")
    assert is_lab_report_compare_ask("这2份报告帮我做下对比")
    assert is_lab_report_compare_ask("这两份报告对比一下")
    assert is_lab_report_compare_ask("几份报告对照一下")
    assert is_lab_report_compare_ask("对比这两份检验及放射报告")
    assert not is_lab_report_compare_ask("对比这两份体重报告")
    assert not is_lab_report_compare_ask("帮我做下对比")
    assert is_lab_report_compare_ask("帮我做下对比", report_context=True)
    assert is_lab_report_overall_ask("帮我做下对比", report_context=True)
    assert is_lab_report_overall_ask("分析下这份体检报告")
    assert not is_lab_report_compare_ask("分析下这份体检报告")
    body = "\n".join([
        "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5 内脏脂肪 10",
        "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1 内脏脂肪 9",
        "这个从上到下是三天前和昨天的，帮我梳理一下对比",
    ])
    assert looks_like_body_comp_compare(body)
    assert not is_lab_report_overall_ask(body)
    assert not is_lab_report_compare_ask(body, report_context=True)
    assert not is_lab_report_compare_ask("对照一下体重", report_context=True)
    assert not is_lab_report_overall_ask("整体分析一下体重体脂对比")
    # 饮食/运动不能靠 report_context 收进化验对照，也不能挂起等体检图。
    for lifestyle in ("对比一下这周饮食", "帮我对比这周运动", "对照一下三餐", "比较一下体重"):
        assert not is_lab_report_compare_ask(lifestyle)
        assert not is_lab_report_compare_ask(lifestyle, report_context=True)
        assert not is_sticky_lab_compare_ask(lifestyle)
    assert is_sticky_lab_compare_ask("帮我做个对比")
    assert is_sticky_lab_compare_ask("对比一下")
    assert is_sticky_lab_compare_ask("帮我对比")
    assert is_sticky_lab_compare_ask("对比")
    assert is_sticky_lab_compare_ask("比较一下")
    assert is_sticky_lab_compare_ask("对照")
    assert is_sticky_lab_compare_ask("对比这两份体检报告")
    assert is_sticky_lab_compare_ask("化验对比")
    # 曲线/趋势没有体检、化验、报告：不挂起，也不因报告上下文改成化验对照。
    assert not is_sticky_lab_compare_ask("对比曲线")
    assert not is_sticky_lab_compare_ask("那就只做10.11月的对比曲线")
    assert not is_sticky_lab_compare_ask("对比下我的9月和10月体重变化曲线")
    assert not is_lab_report_compare_ask("对比曲线", report_context=True)
    assert not is_lab_report_overall_ask("对比曲线", report_context=True)
    assert is_sticky_lab_compare_ask("对比这两份体检报告的曲线")
    assert is_lab_report_compare_ask("对比这两份体检报告的曲线")
    assert is_lab_report_compare_ask("对比这两份体检报告")
    assert not is_sticky_lab_compare_ask("帮我做下对比" + "呀" * 80)
    assert not is_sticky_lab_compare_ask("比较好")
    for word in ("不用了", "取消", "算了", "不要了", "不用", "不要"):
        assert is_lab_compare_cancel(word)
    assert not is_lab_compare_cancel("今天不用跑步")
    assert not is_lab_compare_cancel("对比一下这周饮食")
    from shared.utils.report_text import lab_compare_intent_in_lines
    assert lab_compare_intent_in_lines(["帮我做个对比", "今天天气不错"])
    assert not lab_compare_intent_in_lines(["帮我做个对比", "不用了"])
    assert lab_compare_intent_in_lines(["不用了", "对比这两份体检报告"])


def test_degree_adverb_bijiao_is_not_lab_compare():
    """比较深/比较高是程度副词，不是体检对照。"""
    skin = "如果法令纹比较深有什么好的方法处理吗？不要医美"
    assert not is_sticky_lab_compare_ask(skin)
    assert not is_lab_report_compare_ask(skin)
    assert not is_lab_report_compare_ask(skin, report_context=True)
    assert not is_lab_report_overall_ask(skin)
    assert not is_lab_report_overall_ask(skin, report_context=True)

    glucose = "血糖比较高"
    assert not is_sticky_lab_compare_ask(glucose)
    assert not is_lab_report_compare_ask(glucose)
    assert not is_lab_report_compare_ask(glucose, report_context=True)
    assert not is_lab_report_overall_ask(glucose)
    assert not is_lab_report_overall_ask(glucose, report_context=True)

    for adverb in ("比较深", "比较高", "比较多", "比较明显", "比较好"):
        assert not is_sticky_lab_compare_ask(adverb)
        assert not is_lab_report_compare_ask(adverb)
        assert not is_lab_report_compare_ask(adverb, report_context=True)
        assert not is_lab_report_overall_ask(adverb, report_context=True)

    assert is_lab_report_compare_ask("比较一下这两份体检报告")
    assert is_lab_report_overall_ask("比较一下这两份体检报告")
    assert is_sticky_lab_compare_ask("比较一下这两份体检报告")
    assert is_lab_report_compare_ask("对比这两份体检报告")
    assert is_lab_report_overall_ask("对比这两份体检报告")
    assert is_lab_report_compare_ask("帮我比较这两份报告")
    assert is_sticky_lab_compare_ask("帮我比较这两份报告")
    assert is_sticky_lab_compare_ask("比较一下")
    assert is_sticky_lab_compare_ask("比较下")
    assert is_sticky_lab_compare_ask("比较这两份")
    assert is_sticky_lab_compare_ask("做个比较")
    assert is_lab_report_compare_ask("两份报告比较一下")
    assert not is_sticky_lab_compare_ask("比较好")
    assert not is_sticky_lab_compare_ask("对比曲线")
    assert not is_lab_report_compare_ask("对比曲线", report_context=True)
    assert not is_lab_report_overall_ask("对比曲线", report_context=True)


def test_one_period_states_the_date_and_does_not_invent_another():
    body = format_lab_period_compare([{
        "exam_date": "2026-10-12",
        "patient_name": "张斌",
        "metrics": [{
            "name": "葡萄糖", "value": 9.09, "unit": "mmol/L",
            "flag": "H", "ref_range": "3.9-6.1",
        }],
    }])
    assert "目前只识别到一份" in body
    assert "2026-10-12" in body
    assert "请再传另一时期" in body
    assert "葡萄糖" in body and "9.09" in body and "↑" in body
    assert "2026-09-01" not in body
    for word in _BANNED:
        assert word not in body, word


def test_two_periods_list_same_names_without_clinical_judgment():
    body = format_lab_period_compare([
        {
            "exam_date": "2026-10-12",
            "patient_name": "张斌",
            "metrics": [
                {"name": "空腹血糖", "value": 9.09, "unit": "mmol/L",
                 "flag": "H", "ref_range": "3.9-6.1"},
                {"name": "谷丙转氨酶", "value": 147, "unit": "U/L", "flag": "H"},
            ],
        },
        {
            "exam_date": "2026-09-01",
            "patient_name": "张斌",
            "metrics": [
                {"name": "空腹血糖", "value": 8.1, "unit": "mmol/L",
                 "flag": "H", "ref_range": "3.9-6.1"},
            ],
        },
    ])
    assert "目前只识别到一份" not in body
    assert "2026-09-01" in body and "2026-10-12" in body
    assert "8.1" in body and "9.09" in body
    assert "谷丙转氨酶" in body
    # 只在有读数的那一期出现，不把 10 月的值抄到 9 月
    september = body.split("2026-09-01：")[1].split("\n", 1)[0]
    assert "147" not in september
    for word in _BANNED:
        assert word not in body, word


def _setup(monkeypatch, prefix: str):
    from persistence import db

    workdir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


def _pipe(workdir):
    from ai_platform.understand.understander import UnderstandResult
    from gateway.pipeline import CursorStore, KfPipeline
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput

    class _Qa:
        def understand(self, *args, **kwargs):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="qa", qa_subtype="lifestyle",
                    extracted_data=ExtractedData(),
                    draft_reply="理解层先看过。法令纹可以从护肤习惯上看。",
                    risk_flags=["NONE"],
                ),
                parse_error=False, model="stub", raw="")

    class _Kf:
        def __init__(self):
            self.sent = []

        def send_text(self, *args, **kwargs):
            self.sent.append(args[-1] if args else "")
            return {"errcode": 0}

        def send_msg_on_event(self, *args, **kwargs):
            return {"errcode": 0}

    pipe = KfPipeline(
        kf=_Kf(), understander=_Qa(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    return pipe


def _consent(user, kf):
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    session = db.get_session()
    try:
        ClientRepository(session).set_consent(user, kf, sm.CONSENT_VERSION)
        ClientRepository(session).update_profile(user, kf, age=45, gender="男")
        return ClientRepository(session).get_or_create(user, kf)
    finally:
        session.close()


def _outs(user):
    from persistence import db

    session = db.get_session()
    try:
        return list(session.scalars(select(MessageLog).where(
            MessageLog.external_userid == user,
            MessageLog.direction == "out",
        ).order_by(MessageLog.id)))
    finally:
        session.close()


def _file_relative_report(user, kf, *, name, exam_date, metrics, age=70, gender="男"):
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository, DraftRepository

    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf)
        entry = ClientRepository(session).upsert_relative_archive(
            user, age=age, gender=gender, name=name,
            exam_date=exam_date, metrics=metrics, summary="检验报告",
        )
        repo = ReportRepository(session)
        relative = repo.sync_relative(profile.id, entry)
        filed = repo.add_report(
            profile.id, subject_type="relative", relative_id=relative.id,
            doc_kind="lab_report", exam_date=exam_date, summary="检验报告",
            metrics=metrics,
        )
        DraftRepository(session).save_draft(user, kf, {
            "doc_kind": "lab_report",
            "subject_type": "relative",
            "subject_relative_id": relative.id,
            "archive_target": "relative",
            "patient_name": name,
            "age": age,
            "gender": gender,
            "exam_date": exam_date,
            "summary": "检验报告",
            "metrics": metrics,
        })
        return relative.id, filed.id
    finally:
        session.close()


def test_friend_compare_with_one_stored_report_asks_for_the_other_period(monkeypatch):
    """OCR 已落亲属档，文字合批没有 [体检报告] 行，仍走整理而不是无权。"""
    workdir = _setup(monkeypatch, "t_friend_cmp_")
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _no_compose(*args, **kwargs):
        raise AssertionError("对照整理不得依赖终审合成")

    monkeypatch.setattr("ai_platform.generate.composer.compose", _no_compose)
    user, kf = "u_friend", "kf1"
    _consent(user, kf)
    glucose = {
        "name": "葡萄糖", "type": "blood_glucose", "value": 9.09,
        "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1",
    }
    _file_relative_report(
        user, kf, name="张斌", exam_date="2026-10-12", metrics=[glucose])
    pipe = _pipe(workdir)
    reply = pipe._reply(
        ["这是我一个朋友两份体检报告", "帮我做下对比"], kf, user, "cmp1")
    assert "目前只识别到一份" in reply
    assert "2026-10-12" in reply
    assert "请再传另一时期" in reply
    assert "9.09" in reply
    assert "葡萄糖" in reply
    assert "BMI" not in reply
    assert "没有体重" not in reply
    for word in _BANNED:
        assert word not in reply, word
    outs = _outs(user)
    assert outs and outs[-1].gate_action == "lab_report_overall"

    bare = pipe._reply(["帮我做下对比"], kf, user, "cmp-bare")
    assert "目前只识别到一份" in bare
    assert "9.09" in bare
    assert bare and _outs(user)[-1].gate_action == "lab_report_overall"


def test_two_exam_dates_same_relative_are_side_by_side(monkeypatch):
    workdir = _setup(monkeypatch, "t_friend_two_")
    user, kf = "u_two", "kf1"
    _consent(user, kf)
    _file_relative_report(
        user, kf, name="张斌", exam_date="2026-09-01",
        metrics=[{
            "name": "空腹血糖", "type": "blood_glucose", "value": 8.1,
            "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1",
        }])
    _file_relative_report(
        user, kf, name="张斌", exam_date="2026-10-12",
        metrics=[{
            "name": "空腹血糖", "type": "blood_glucose", "value": 9.09,
            "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1",
        }, {
            "name": "谷丙转氨酶", "type": "other", "value": 147,
            "unit": "U/L", "flag": "H",
        }])
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf)
        ReportRepository(session).add_report(
            profile.id, subject_type="self", doc_kind="lab_report",
            exam_date="2026-01-01", summary="本人",
            metrics=[{
                "name": "本人专属指标", "type": "other", "value": 111.11,
                "unit": "x", "flag": "H",
            }],
        )
    finally:
        session.close()

    pipe = _pipe(workdir)
    reply = pipe._reply(["对比这两份体检报告"], kf, user, "two1")
    assert "2026-09-01" in reply and "2026-10-12" in reply
    assert "8.1" in reply and "9.09" in reply
    assert "谷丙转氨酶" in reply
    assert "111.11" not in reply
    assert "本人专属" not in reply
    assert "目前只识别到一份" not in reply
    for word in _BANNED:
        assert word not in reply, word
    assert _outs(user)[-1].gate_action == "lab_report_overall"


def test_analyze_lab_report_stays_on_overall_brief(monkeypatch):
    workdir = _setup(monkeypatch, "t_analyze_still_")
    user, kf = "u_an", "kf1"
    _consent(user, kf)
    _file_relative_report(
        user, kf, name="张斌", exam_date="2026-10-12",
        metrics=[{
            "name": "空腹血糖", "type": "blood_glucose", "value": 9.09,
            "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1",
        }])
    from persistence import db
    from persistence.repositories import DraftRepository

    session = db.get_session()
    try:
        draft = DraftRepository(session).get_draft(user)
        payload = dict(draft.payload)
        payload["comments"] = "【初步评估】空腹血糖偏高。"
        payload["findings"] = ["肝内囊性灶"]
        DraftRepository(session).save_draft(user, kf, payload)
    finally:
        session.close()

    pipe = _pipe(workdir)
    reply = pipe._reply(["分析下这份体检报告"], kf, user, "an1")
    assert "目前只识别到一份" not in reply
    assert "9.09" in reply
    assert "顾问复核" in reply or "不做" in reply
    assert _outs(user)[-1].gate_action == "lab_report_overall"


def test_body_comp_compare_still_report_compare(monkeypatch):
    workdir = _setup(monkeypatch, "t_bc_still_")
    user, kf = "u_bc", "kf1"
    _consent(user, kf)
    pipe = _pipe(workdir)
    reply = pipe._reply([
        "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5",
        "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1",
        "帮我对比",
    ], kf, user, "bc1")
    assert "70.2" in reply and "69.8" in reply
    assert "目前只识别到一份" not in reply
    assert "无权" not in reply
    assert _outs(user)[-1].gate_action == "report_compare"


def test_full_slots_friend_choice_is_full_not_never_supported(monkeypatch):
    from shared.constants import service_messages as sm
    from persistence import db
    from persistence.repositories import ClientRepository

    workdir = _setup(monkeypatch, "t_friend_full_")
    user, kf = "u_full", "kf1"
    _consent(user, kf)
    session = db.get_session()
    try:
        repo = ClientRepository(session)
        assert repo.upsert_relative_archive(user, age=40, gender="男", name="父")
        assert repo.upsert_relative_archive(user, age=38, gender="女", name="母")
    finally:
        session.close()

    pipe = _pipe(workdir)
    pipe._pending_report_identity[(kf, user)] = {
        "payload": {
            "doc_kind": "lab_report",
            "patient_name": "张斌",
            "age": 70,
            "gender": "男",
            "exam_date": "2026-10-12",
            "metrics": [{
                "name": "葡萄糖", "type": "blood_glucose", "value": 9.09,
                "unit": "mmol/L", "flag": "H",
            }],
            "summary": "生化",
        },
        "mismatch": {
            "profile_age": 45,
            "profile_gender": "男",
            "report_age": 70,
            "report_gender": "男",
            "report_name": "张斌",
            "reasons": ["亲属档已满 2 位"],
        },
        "open_kfid": kf,
    }
    reply = pipe._reply(["朋友"], kf, user, "full-friend")
    assert reply == sm.REPORT_RELATIVE_FULL
    assert "只解读" in reply
    assert "无权" not in reply
    assert "仅为您本人" not in reply
    assert "不支持" not in reply
    assert (kf, user) in pipe._pending_report_identity

    compared = pipe._reply(["帮我做下对比"], kf, user, "full-compare")
    assert "这份报告上的信息" in compared
    assert "对不上" in compared
    assert "目前只识别到一份" not in compared
    assert "9.09" not in compared
    assert "按同名项目对照" not in compared
    for word in _BANNED:
        assert word not in compared, word
    assert (kf, user) in pipe._pending_report_identity
    assert _outs(user)[-1].gate_action == "report_identity_hold"


def test_skincare_degree_adverb_does_not_ask_which_relative(monkeypatch):
    """2026-12-07：法令纹比较深。名下已有两位亲属的体检，仍走问答，不问对照哪一位。"""
    from persistence import db
    from persistence.repositories import DraftRepository
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_skin_bijiao_")
    user, kf = "u_skin", "kf1"
    _consent(user, kf)
    glucose = {
        "name": "葡萄糖", "type": "blood_glucose", "value": 5.6,
        "unit": "mmol/L", "flag": "", "ref_range": "3.9-6.1",
    }
    _file_relative_report(
        user, kf, name="张斌", exam_date="2026-09-01", metrics=[glucose])
    _file_relative_report(
        user, kf, name="李华", exam_date="2026-10-12", metrics=[glucose])
    skin = "如果法令纹比较深有什么好的方法处理吗？不要医美"
    canned = "您名下有不止一位亲属"
    pipe = _pipe(workdir)

    # 草稿还在：有报告上下文。程度副词也不能进整体分析。
    with_draft = pipe._reply([skin], kf, user, "skin-ctx")
    assert canned not in with_draft
    assert "要对照哪一位" not in with_draft
    assert "法令纹" in with_draft
    assert _outs(user)[-1].gate_action == "allow"

    session = db.get_session()
    try:
        DraftRepository(session).clear_draft(user)
    finally:
        session.close()

    # 与线上一致：挂起为空、没有图、没有报告上下文。库里两位亲属也不拦这句话。
    bare = pipe._reply([skin], kf, user, "skin-bare")
    assert canned not in bare
    assert "要对照哪一位" not in bare
    assert "法令纹" in bare
    outs = _outs(user)
    assert [row.gate_action for row in outs] == ["allow", "allow"]
    assert "lab_report_overall" not in [row.gate_action for row in outs]
