"""ADR-004 滚动档案摘要"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ai_platform.shadow.howami import build_howami_from_summary, generate_howami
from ai_platform.shadow.summary import build_profile_summary, run_profile_summary_batch
from persistence import db
from persistence.repositories import ShadowRepository


def _recent(days_ago: int, hour: int) -> str:
    """落在 14 天窗口内。固定日历日过了窗口后，摘要会把它们丢掉。"""
    moment = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days_ago)
    return moment.replace(
        hour=hour, minute=0, second=0, microsecond=0,
    ).isoformat(timespec="seconds")


def test_build_summary_compresses_vitals():
    shadow = {
        "vitals": [
            {"type": "blood_pressure", "value": "128/82",
             "recorded_at": _recent(2, 10)},
            {"type": "blood_pressure", "value": "132/84",
             "recorded_at": _recent(1, 10)},
            {"type": "blood_sugar", "value": "6.8",
             "recorded_at": _recent(1, 8)},
        ],
        "meals": [{"text": "清蒸鱼", "recorded_at": _recent(1, 12)}],
        "exercise": [{"activity": "骑车", "distance_text": "四十公里",
                      "recorded_at": _recent(2, 18)}],
        "safety": [{"kind": "allergy", "text": "青霉素过敏"}],
    }
    s = build_profile_summary(shadow, meds=["二甲双胍"])
    assert s["version"] == 1
    assert "血压记录 2 次" in s["text"]
    assert "132/84" in s["text"]
    assert "清蒸鱼" in s["text"]
    assert "骑车" in s["text"]
    assert "青霉素" in s["text"]
    assert "二甲双胍" in s["text"]
    assert s["stats"]["vitals_n"] == 3


def test_howami_prefers_summary_over_full_dump():
    summary = build_profile_summary({
        "vitals": [{"type": "blood_pressure", "value": "128/82",
                    "recorded_at": _recent(1, 10)}],
        "meals": [], "exercise": [], "safety": [],
    })
    near = {
        "vitals": [{"type": "blood_pressure", "value": "130/80"}],
        "meals": [{"text": "沙拉"}],
        "exercise": [], "safety": [],
    }
    text = build_howami_from_summary(summary, near)
    assert "近 14 天档案摘要" in text or "血压记录" in text
    assert "近窗补充" in text
    assert "沙拉" in text
    assert "不是诊断" in text

    r = generate_howami(
        {"vitals": near["vitals"], "meals": near["meals"],
         "exercise": [], "safety": []},
        profile_summary=summary,
    )
    assert r["used_summary"] is True
    assert "近窗补充" in r["draft"]


def test_ingest_writes_profile_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/sum.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        repo = ShadowRepository(s)
        out = repo.ingest_message(
            "m1", "wm_sum_1", "血压 128/82，中午吃了牛肉面", staff_userid="s1")
        assert out["deduped"] is False
        c = repo.get_or_create_client("wm_sum_1")
        assert c.profile_summary
        assert "血压" in (c.profile_summary.get("text") or "")
        batch = run_profile_summary_batch(s)
        assert batch["refreshed"] >= 1
    finally:
        s.close()
        db.reset_for_tests()
