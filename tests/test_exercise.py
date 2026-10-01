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
