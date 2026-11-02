"""运动打卡：规则兜底 + schema 归一化"""
from __future__ import annotations

from ai_platform.understand.understander import Understander
from shared.schemas.understanding import UnderstandingOutput
from shared.utils.exercise import infer_exercise


def test_infer_bike_distance():
    items = infer_exercise("我昨天骑车骑了八十多公里，运动感觉很不错")
    assert items is not None
    assert items[0].activity == "骑车"
    assert items[0].distance_text and "公里" in items[0].distance_text
    assert items[0].feeling == "很不错"


def test_infer_run_duration():
    items = infer_exercise("今天慢跑了40分钟")
    assert items is not None
    assert items[0].activity == "跑步"
    assert items[0].duration_text and "40" in items[0].duration_text


def test_infer_walk_half_hour():
    items = infer_exercise("饭后走了半小时")
    assert items is not None
    assert items[0].activity == "走路"
    assert items[0].duration_text and "半小时" in items[0].duration_text


def test_infer_no_exercise():
    assert infer_exercise("空腹血糖 6.8") is None
    assert infer_exercise("中午吃了牛肉面") is None


def test_infer_skips_advice_questions():
    """「运动建议」是求问，不能当成打卡。"""
    assert infer_exercise("我现在想减重到70公斤，有什么饮食和运动建议") is None
    assert infer_exercise("每天该怎么锻炼") is None
    assert infer_exercise("运动计划怎么定") is None


def test_infer_skips_bare_lookback_keeps_distance_statement():
    """没带呢/吗/怎么样的「上次/最近 + 话题」是查历史，带公里或时长的陈述仍是打卡。"""
    from shared.utils.exercise import is_exercise_history_question

    for text in ("上次骑行", "最近骑行", "上次运动", "最近运动"):
        assert is_exercise_history_question(text) is True, text
        assert infer_exercise(text) is None, text
    assert is_exercise_history_question("上次骑行呢") is True
    assert is_exercise_history_question("最近骑行怎么样") is True
    assert is_exercise_history_question("昨天骑了20公里") is False
    assert is_exercise_history_question("上周骑行1小时") is False
    assert is_exercise_history_question("最近骑行20公里") is False
    hour = infer_exercise("上周骑行1小时")
    assert hour is not None and hour[0].activity == "骑车"
    assert hour[0].duration_text and "小时" in hour[0].duration_text
    ride = infer_exercise("今天骑行20公里")
    assert ride is not None and "20" in (ride[0].distance_text or "")
    recent = infer_exercise("最近骑行20公里")
    assert recent is not None and "20" in (recent[0].distance_text or "")


def test_infer_skips_bare_calendar_lookback_keeps_checkin():
    """没带语气词的「上个月/上周/这个月 + 话题」是查历史。

    带公里或时长、句尾完成态、中间「开始」、昨天这种当天陈述仍是打卡。
    """
    from shared.utils.exercise import is_exercise_history_question

    for text in (
        "上个月骑行",
        "上周运动",
        "上月骑行",
        "这个月运动",
        "本月骑行",
        "问下上个月骑行",
        "上个月的骑行",
        "这个月骑行情况",
        "本月运动记录",
        "上个星期骑行",
        "我上周跑步",
    ):
        assert is_exercise_history_question(text) is True, text
        assert infer_exercise(text) is None, text
    assert is_exercise_history_question("上个月骑行怎么样") is True
    assert is_exercise_history_question("上周骑行呢") is True
    assert is_exercise_history_question("上个月骑行20公里") is False
    assert is_exercise_history_question("上周骑行1小时") is False
    assert is_exercise_history_question("上个月骑行了") is False
    assert is_exercise_history_question("上周开始骑行") is False
    assert is_exercise_history_question("昨天骑行") is False
    km = infer_exercise("上个月骑行20公里")
    assert km is not None and km[0].activity == "骑车"
    assert "20" in (km[0].distance_text or "")
    hour = infer_exercise("上周骑行1小时")
    assert hour is not None and "小时" in (hour[0].duration_text or "")
    done = infer_exercise("上个月骑行了")
    assert done is not None and done[0].activity == "骑车"
    started = infer_exercise("上周开始骑行")
    assert started is not None and started[0].activity == "骑车"
    yesterday = infer_exercise("昨天骑行")
    assert yesterday is not None and yesterday[0].activity == "骑车"


def test_infer_skips_bare_current_and_next_calendar_keeps_checkin():
    """没带语气词的「本周/这周/下个月 + 话题」是查历史。

    带公里或时长、句尾完成态、中间「开始」、星期几仍是打卡。
    """
    from shared.utils.exercise import is_exercise_history_question

    for text in (
        "本周骑行",
        "这周运动",
        "这个星期骑行",
        "这个礼拜跑步",
        "本星期运动",
        "下个月骑行",
        "下一月运动",
        "下月骑行",
        "问下本周骑行",
        "本周的骑行",
        "下个月骑行情况",
        "我这周跑步",
    ):
        assert is_exercise_history_question(text) is True, text
        assert infer_exercise(text) is None, text
    assert is_exercise_history_question("本周骑行怎么样") is True
    assert is_exercise_history_question("下个月骑行呢") is True
    assert is_exercise_history_question("本周骑行20公里") is False
    assert is_exercise_history_question("这周骑行1小时") is False
    assert is_exercise_history_question("下个月骑行了") is False
    assert is_exercise_history_question("本周开始骑行") is False
    assert is_exercise_history_question("本周日骑行") is False
    km = infer_exercise("本周骑行20公里")
    assert km is not None and km[0].activity == "骑车"
    assert "20" in (km[0].distance_text or "")
    hour = infer_exercise("这周骑行1小时")
    assert hour is not None and "小时" in (hour[0].duration_text or "")
    done = infer_exercise("下个月骑行了")
    assert done is not None and done[0].activity == "骑车"
    started = infer_exercise("本周开始骑行")
    assert started is not None and started[0].activity == "骑车"
    weekday = infer_exercise("本周日骑行")
    assert weekday is not None and weekday[0].activity == "骑车"
    # #79 的上个月/上周/这个月不被这次窗口改掉。
    assert is_exercise_history_question("上个月骑行") is True
    assert infer_exercise("上个月骑行") is None
    assert is_exercise_history_question("上周运动") is True
    assert infer_exercise("上周运动") is None
    assert is_exercise_history_question("上个月骑行了") is False
    assert infer_exercise("上个月骑行了")[0].activity == "骑车"


def test_infer_generic_done_still_works():
    items = infer_exercise("我今天运动了40分钟")
    assert items is not None
    assert items[0].activity == "运动"
    assert items[0].duration_text and "40" in items[0].duration_text


def test_normalize_exercise_null_strings():
    raw = {
        "intent": "input",
        "qa_subtype": None,
        "extracted_data": {
            "metrics": [],
            "diet": [],
            "exercise": [
                {"activity": "骑车", "duration_text": "null",
                 "distance_text": "八十多公里", "feeling": "很不错"},
            ],
            "symptoms": [],
            "adherence": None,
        },
        "risk_flags": ["NONE"],
        "clarification_needed": False,
        "draft_reply": "已记下骑车",
    }
    data = Understander._normalize(raw)
    out = UnderstandingOutput.model_validate(data)
    assert len(out.extracted_data.exercise) == 1
    assert out.extracted_data.exercise[0].activity == "骑车"
    assert out.extracted_data.exercise[0].duration_text is None
    assert "八十" in (out.extracted_data.exercise[0].distance_text or "")


def test_save_exercise_record(tmp_path, monkeypatch):
    from persistence import db
    from persistence.repositories import ClientRepository, RecordRepository
    from shared.schemas.understanding import ExtractedData, ExerciseItem

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/ex.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create("wm_ex_1", "kf1")
        ex = ExtractedData(exercise=[
            ExerciseItem(activity="骑车", distance_text="八十多公里",
                         feeling="很不错"),
        ])
        rec = RecordRepository(s).save_input(
            c.id, "昨天骑车八十多公里", ex, [], 0.9, "m_ex_1")
        assert rec.exercise
        assert rec.exercise[0]["activity"] == "骑车"
    finally:
        s.close()
        db.reset_for_tests()
