"""2026-10-31 大熊：最近运动问句漏掉已有骑行，追问被当成重复打卡。

事实进上下文和终审卡片；存在性/否定问句留在问答，不走运动兜底。
"""
from __future__ import annotations

import logging
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from ai_platform.generate.composer import COMPOSER_SYSTEM, build_profile_card
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import HealthRecord
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExerciseItem, ExtractedData, UnderstandingOutput,
)
from shared.utils.exercise import infer_exercise, is_exercise_history_question
from shared.utils.health_context import (
    build_health_context, guard_false_empty_exercise,
)

KF = "kf_ex_hist"
USER = "u_ex_hist"
UTC = timezone.utc
CN = timezone(timedelta(hours=8))
ASK_RECENT = "我最近的运动情况怎么样"
ASK_LAST_MONTH = "上个月也没有骑行记录吗"
NOW = datetime(2026, 10, 31, 21, 9, tzinfo=CN)


def _at_utc(day: str, hour: int = 2) -> datetime:
    y, m, d = (int(x) for x in day.split("-"))
    return datetime(y, m, d, hour, tzinfo=UTC)


def _rec(**kwargs):
    base = dict(
        created_at=_at_utc("2026-10-31", 5),
        metrics=[], diet=[], adherence=None, exercise=[], raw_text="",
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_infer_skips_existence_question_but_keeps_statements():
    assert is_exercise_history_question(ASK_LAST_MONTH) is True
    assert infer_exercise(ASK_LAST_MONTH) is None
    assert infer_exercise("上个月骑行有记录吗") is None
    assert is_exercise_history_question("有没有骑行记录？") is True
    assert infer_exercise("有没有骑行记录？") is None
    # 「最近运动怎么样」是在问档案，模型若抽成运动也不能落成打卡。
    assert is_exercise_history_question(ASK_RECENT) is True
    assert infer_exercise(ASK_RECENT) is None
    for utterance in (
        "我最近的骑行情况怎么样",
        "上个月骑行怎么样",
        "上次骑行呢",
        "之前有骑行吗",
        "帮我看看最近的骑行",
        "骑行怎么样",
    ):
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    assert is_exercise_history_question("没有运动，感觉怎么样") is False
    items = infer_exercise("今天骑行20公里")
    assert items is not None and items[0].activity == "骑车"
    assert "20" in (items[0].distance_text or "")
    assert infer_exercise("今天慢跑了40分钟")[0].activity == "跑步"
    assert is_exercise_history_question("燃尽了") is False
    assert infer_exercise("燃尽了") is None
    # 带了量的回顾仍是在报这次，不是空问句。
    assert is_exercise_history_question("我昨天骑车骑了八十多公里") is False
    assert is_exercise_history_question("上个月骑车八十公里吗") is False
    reported = infer_exercise("上个月骑车八十公里吗")
    assert reported is not None and "公里" in (reported[0].distance_text or "")


# 没带呢/吗/怎么样/如何。整句就是回头看 + 话题，或很近的说法。
_BARE_LOOKBACK = (
    "上次骑行",
    "最近骑行",
    "上次运动",
    "最近运动",
    "上次骑车",
    "最近跑步",
    "上回骑行",
    "上一次运动",
    "最近一次骑行",
    "最近的骑行",
    "上次的运动",
    "我上次骑行",
    "我最近运动",
    "咱们上次骑行",
    "近来骑行",
    "近期运动",
    "之前的骑行",
    "以前跑步",
    "前一次骑行",
    "最近骑行情况",
    "上次运动记录",
    "上次骑行的情况",
    "嗯上次骑行",
    "问下最近运动",
    "说说上次骑行",
    "上次游泳",
    "最近健身",
    "「最近运动」",
)


# 日历窗 + 话题，没带呢/吗/怎么样。近义说法和轻前缀算同一类。
_BARE_CALENDAR_LOOKBACK = (
    "上个月骑行",
    "上周运动",
    "上月骑行",
    "这个月运动",
    "本月骑行",
    "上个月的骑行",
    "上月的运动",
    "这个月的运动",
    "本月的骑行",
    "上个月骑行情况",
    "上周运动记录",
    "这个月骑行的情况",
    "本月运动记录",
    "上个月那次骑行",
    "我上个月骑行",
    "我上周运动",
    "咱们这个月骑行",
    "问下上个月骑行",
    "问下上周运动",
    "说说这个月运动",
    "嗯本月骑行",
    "上个月跑步",
    "上周骑车",
    "这个月游泳",
    "本月健身",
    "上月走路",
    "上一个月骑行",
    "上个星期骑行",
    "上星期跑步",
    "上个周运动",
    "上礼拜骑行",
    "上上个月骑行",
    "上上周运动",
    "「上个月骑行」",
    "上个月骑行。",
)


# 本周/这周/下个月 + 话题。没带呢/吗/怎么样。近义说法和轻前缀算同一类。
_BARE_CURRENT_NEXT_CALENDAR = (
    "本周骑行",
    "这周运动",
    "这个星期骑行",
    "这个礼拜跑步",
    "本星期运动",
    "下个月骑行",
    "下一月运动",
    "下月骑行",
    "本周的骑行",
    "这周的运动",
    "下个月的骑行",
    "下月的运动",
    "本周骑行情况",
    "这周运动记录",
    "下个月骑行的情况",
    "下一月运动记录",
    "下个月那次骑行",
    "我本周骑行",
    "我这周运动",
    "咱们下个月骑行",
    "问下本周骑行",
    "问下这周运动",
    "说说下个月骑行",
    "嗯本星期骑行",
    "这个星期游泳",
    "这个礼拜健身",
    "本周走路",
    "下月跑步",
    "下一月骑车",
    "这个礼拜的骑行",
    "「本周骑行」",
    "下个月骑行。",
)


def test_bare_lookback_is_history_not_checkin():
    for utterance in _BARE_LOOKBACK:
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    for utterance in (
        "上次骑行呢",
        "最近骑行怎么样",
        "最近骑行如何",
        "上次运动吗",
        "我最近的运动情况怎么样",
        "帮我看看最近的骑行",
    ):
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    # 写了距离或时长：仍是打卡，哪怕带了「最近 / 上次 / 昨天」。
    assert is_exercise_history_question("昨天骑了20公里") is False
    assert is_exercise_history_question("上周骑行1小时") is False
    assert is_exercise_history_question("最近骑行20公里") is False
    assert is_exercise_history_question("上次骑行20公里") is False
    hour = infer_exercise("上周骑行1小时")
    assert hour is not None and hour[0].activity == "骑车"
    assert "小时" in (hour[0].duration_text or "")
    today = infer_exercise("今天骑行20公里")
    assert today is not None and "20" in (today[0].distance_text or "")
    recent = infer_exercise("最近骑行20公里")
    assert recent is not None and recent[0].activity == "骑车"
    assert "20" in (recent[0].distance_text or "")
    # 完成态、当天陈述、求建议，不收成查历史。
    assert is_exercise_history_question("最近骑行了") is False
    assert infer_exercise("最近骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("最近运动了") is False
    assert infer_exercise("最近运动了")[0].activity == "运动"
    assert is_exercise_history_question("昨天骑行") is False
    assert infer_exercise("昨天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("今天骑行") is False
    assert is_exercise_history_question("最近开始骑行") is False
    assert infer_exercise("最近开始骑行")[0].activity == "骑车"
    assert is_exercise_history_question("没有运动，感觉怎么样") is False
    assert infer_exercise("我今天运动了40分钟")[0].activity == "运动"
    assert infer_exercise("运动计划怎么定") is None


def test_bare_calendar_lookback_is_history_not_checkin():
    for utterance in _BARE_CALENDAR_LOOKBACK:
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    for utterance in (
        "上个月骑行怎么样",
        "上周骑行呢",
        "这个月运动吗",
        "本月骑行如何",
        "上月骑行怎么样",
        "帮我看看上周的骑行",
        "上周骑行了吗",
    ):
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    # 距离、时长压过日历窗。
    assert is_exercise_history_question("上个月骑行20公里") is False
    assert is_exercise_history_question("上周骑行1小时") is False
    assert is_exercise_history_question("这个月骑行20公里") is False
    assert is_exercise_history_question("本月运动了40分钟") is False
    month_km = infer_exercise("上个月骑行20公里")
    assert month_km is not None and month_km[0].activity == "骑车"
    assert "20" in (month_km[0].distance_text or "")
    week_hour = infer_exercise("上周骑行1小时")
    assert week_hour is not None and week_hour[0].activity == "骑车"
    assert "小时" in (week_hour[0].duration_text or "")
    # 完成态、开始、具体某一天，仍是打卡，不是空问句。
    assert is_exercise_history_question("上个月骑行了") is False
    assert infer_exercise("上个月骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("上周运动了") is False
    assert infer_exercise("上周运动了")[0].activity == "运动"
    assert is_exercise_history_question("上周开始骑行") is False
    assert infer_exercise("上周开始骑行")[0].activity == "骑车"
    assert is_exercise_history_question("上个月开始跑步") is False
    assert infer_exercise("上个月开始跑步")[0].activity == "跑步"
    assert is_exercise_history_question("昨天骑行") is False
    assert infer_exercise("昨天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("今天骑行") is False
    assert is_exercise_history_question("上周日骑行") is False
    assert infer_exercise("上周日骑行")[0].activity == "骑车"
    # #78 的裸上次/最近不被这次日历词改掉。
    assert is_exercise_history_question("上次骑行") is True
    assert infer_exercise("上次骑行") is None
    assert is_exercise_history_question("最近运动") is True
    assert infer_exercise("最近运动") is None
    assert is_exercise_history_question("最近骑行了") is False
    assert infer_exercise("最近骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("最近开始骑行") is False
    assert infer_exercise("最近骑行20公里")[0].activity == "骑车"


def test_health_context_lists_ride_distance_and_duration():
    records = [
        _rec(
            created_at=_at_utc("2026-10-31", 5),
            raw_text="距离79.44km，移动时间3:17:12",
            exercise=[{
                "activity": "骑车",
                "duration_text": "3:17:12",
                "distance_text": "79.44km",
            }],
        ),
        _rec(
            created_at=_at_utc("2026-10-17", 6),
            raw_text="晨间骑行34.07公里",
            exercise=[{
                "activity": "骑车",
                "distance_text": "34.07公里",
                "measured_at": "2026-10-17",
            }],
        ),
        _rec(
            created_at=_at_utc("2026-10-11", 2),
            raw_text=(
                "[图片] 骑行记录：距离90.72km，移动时间3:05:35，"
                "均速29.3km/h。"
            ),
            exercise=[{"activity": "运动"}],
        ),
        _rec(
            created_at=_at_utc("2026-10-10", 8),
            raw_text="户外骑行。距离89.15km，时间3:38:09。感觉不错",
            exercise=[{
                "activity": "骑车",
                "duration_text": "3:38:09",
                "distance_text": "89.15km",
                "feeling": "感觉不错",
            }],
        ),
        _rec(
            created_at=_at_utc("2026-09-30", 2),
            raw_text="我今天跑步了，3公里",
            exercise=[{"activity": "跑步", "distance_text": "3公里"}],
        ),
        _rec(
            created_at=_at_utc("2026-10-09", 1),
            raw_text="[已撤销] 跑步",
            exercise=[{"activity": "跑步", "distance_text": "5公里"}],
        ),
    ]
    h = build_health_context(SimpleNamespace(), records, now=NOW)
    blob = "\n".join(h["recent_exercise"])
    timeline = "\n".join(h["recent_timeline"])
    assert "79.44" in blob and "3:17:12" in blob
    assert "34.07" in blob
    assert "89.15" in blob and "3:38:09" in blob and "感觉不错" in blob
    assert "90.72" in blob and "3:05:35" in blob
    assert "29.3" not in blob
    assert "2026-10-10（本月）" in blob
    assert "2026-10-17（本月）" in blob
    assert "2026-10-31（本月）" in blob
    assert "2026-09-30（上个月）" in blob and "3公里" in blob
    assert "5公里" not in blob
    assert "79.44" in timeline
    assert h["exercise_window"] == "截至2026-10-31的近90天"
    assert "暂无其他运动记录" in h["note"]
    card = build_profile_card(None, h)
    card_blob = "\n".join(card["recent_exercise"])
    assert "79.44" in card_blob and "34.07" in card_blob and "89.15" in card_blob
    assert card["exercise_window"].startswith("截至2026-10-31")
    assert "recent_exercise" in COMPOSER_SYSTEM
    assert "暂无其他运动记录" in COMPOSER_SYSTEM
    empty = build_health_context(SimpleNamespace(), [], now=NOW)
    assert empty["recent_exercise"] == []


def test_guard_replaces_false_empty_claim_with_timeline():
    health = {
        "as_of": "2026-10-31",
        "exercise_window": "截至2026-10-31的近90天",
        "recent_exercise": [
            "2026-10-31（本月） 骑车 79.44km 3:17:12",
            "2026-10-17（本月） 骑车 34.07公里",
            "2026-10-10（本月） 骑车 89.15km 3:38:09",
        ],
    }
    reply = guard_false_empty_exercise(
        ASK_RECENT,
        "您最近有一次明确记录的骑行。目前档案中暂无其他运动记录。",
        health,
    )
    assert "暂无其他" not in reply
    assert "79.44" in reply and "34.07" in reply and "89.15" in reply
    assert "截至2026-10-31的近90天" in reply
    kept = guard_false_empty_exercise(
        ASK_RECENT,
        "本月有三次骑行，包括 10 月 10 日 89.15km。",
        health,
    )
    assert kept.startswith("本月有三次")
    only_today = guard_false_empty_exercise(
        ASK_RECENT,
        "目前档案中暂无其他运动记录。",
        {**health, "recent_exercise": [health["recent_exercise"][0]]},
    )
    assert "暂无其他运动记录" in only_today
    for false_claim in (
        "目前档案中没有其他记录。",
        "没有别的记录。",
        "只有这一次骑行，79.44km。",
        "只有刚记下的这一次。",
        "没看到其他运动记录。",
    ):
        blocked = guard_false_empty_exercise(ASK_RECENT, false_claim, health)
        assert "没有其他记录" not in blocked
        assert "没有别的记录" not in blocked
        assert "只有这一次" not in blocked
        assert "没看到其他" not in blocked
        assert "34.07" in blocked and "89.15" in blocked
    diet_aside = guard_false_empty_exercise(
        ASK_RECENT,
        "饮食没有其他记录。运动这边 10 月 10 日有 89.15km。",
        health,
    )
    assert diet_aside.startswith("饮食没有其他记录")
    true_month = guard_false_empty_exercise(
        ASK_LAST_MONTH,
        "上个月没有骑行记录。本月有 79.44km 和 34.07。",
        health,
    )
    assert true_month.startswith("上个月没有骑行记录")
    with_sept = {
        **health,
        "recent_exercise": health["recent_exercise"] + [
            "2026-09-20（上个月） 骑车 40km",
        ],
    }
    false_month = guard_false_empty_exercise(
        ASK_LAST_MONTH,
        "上个月没有骑行记录。",
        with_sept,
    )
    assert "没有骑行记录" not in false_month
    assert "40km" in false_month and "79.44" in false_month
    run_only = guard_false_empty_exercise(
        ASK_LAST_MONTH,
        "上个月没有骑行记录。",
        {**health, "recent_exercise": ["2026-09-30（上个月） 跑步 3公里"]},
    )
    assert run_only == "上个月没有骑行记录。"
    discomfort = guard_false_empty_exercise(
        ASK_RECENT,
        "上个月没有不舒服。本月骑了 79.44km 和 34.07。",
        with_sept,
    )
    assert discomfort.startswith("上个月没有不舒服")


class _FakeKf:
    def send_text(self, external_userid, open_kfid, content):
        pass

    def trans_service_state(self, *a, **k):
        pass


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0
        self.contexts = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        self.contexts.append(client_context)
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_ex_hist_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    stub = _Stub(output)
    pipe = KfPipeline(
        kf=_FakeKf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, stub


def _save(raw: str, exercise: list[ExerciseItem], when: datetime) -> None:
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            profile.id, raw, ExtractedData(exercise=exercise),
            [], 0.9, None,
        )
        row = s.get(HealthRecord, rec.id)
        row.created_at = when
        s.commit()
    finally:
        s.close()


def _seed_rides() -> None:
    _save(
        "距离89.15km，时间3:38:09",
        [ExerciseItem(activity="骑车", distance_text="89.15km",
                      duration_text="3:38:09", feeling="感觉不错")],
        _at_utc("2026-10-10", 8).replace(tzinfo=None),
    )
    _save(
        "晨间骑行34.07公里",
        [ExerciseItem(activity="骑车", distance_text="34.07公里",
                      measured_at="2026-10-17")],
        _at_utc("2026-10-17", 6).replace(tzinfo=None),
    )
    _save(
        "距离79.44km，移动时间3:17:12",
        [ExerciseItem(activity="骑车", distance_text="79.44km",
                      duration_text="3:17:12")],
        datetime.now(UTC).replace(tzinfo=None),
    )


def _exercise_count() -> int:
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        n = 0
        for rec in RecordRepository(s).list_for_client(profile.id):
            n += len(rec.exercise or [])
        return n
    finally:
        s.close()


def _qa(draft: str) -> UnderstandingOutput:
    return UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft, risk_flags=["NONE"],
        clarification_needed=False,
    )


def test_recent_exercise_qa_puts_rides_in_context_and_reply(monkeypatch):
    pipe, stub = _pipe(monkeypatch, _qa(
        "您最近有一次明确记录的骑行。目前档案中暂无其他运动记录。"))
    _seed_rides()
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen = []

    def _compose(payload):
        seen.append(payload)
        return "目前档案中暂无其他运动记录。"

    monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
    reply = pipe._reply([ASK_RECENT], KF, USER, "m-recent")
    assert stub.calls == 1
    blob = "\n".join(stub.contexts[0]["health"]["recent_exercise"])
    assert "89.15" in blob and "34.07" in blob and "79.44" in blob
    assert "3:38:09" in blob and "3:17:12" in blob
    card = "\n".join(seen[0]["profile_card"]["recent_exercise"])
    assert "89.15" in card and "34.07" in card and "79.44" in card
    assert seen[0]["profile_card"]["exercise_window"]
    assert "暂无其他" not in reply
    assert "89.15" in reply and "34.07" in reply and "79.44" in reply
    assert "近90天" in reply


def test_last_month_question_stays_qa_and_skips_checkin(monkeypatch, caplog):
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[
            ExerciseItem(activity="骑车"),
        ]),
        draft_reply="已记下骑车～",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, stub = _pipe(monkeypatch, output)
    _seed_rides()
    before = _exercise_count()
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen = []

    def _compose(payload):
        seen.append(payload)
        return "按健康本把上个月和本月分开说。"

    monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
    caplog.set_level(logging.INFO, logger="pipeline")
    reply = pipe._reply([ASK_LAST_MONTH], KF, USER, "m-last")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动规则兜底" not in logs
    assert "运动重复打卡拦截" not in logs
    assert stub.calls == 1
    assert seen, "应走终审合成，而不是打卡回执"
    assert reply == "按健康本把上个月和本月分开说。"
    assert _exercise_count() == before
    card = "\n".join(seen[0]["profile_card"]["recent_exercise"])
    assert "89.15" in card and "34.07" in card


def test_duplicate_checkin_still_blocks_feeling_only(monkeypatch, caplog):
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[
            ExerciseItem(activity="骑车"),
        ]),
        draft_reply=(
            "已记下今天的骑行记录：距离 79.44km。"
            "感觉燃尽了啊，辛苦了！休息一下好好恢复，明天再骑也来得及，今天先到这里，别硬撑。"
        ),
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, _stub = _pipe(monkeypatch, output)
    _seed_rides()
    before = _exercise_count()
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    caplog.set_level(logging.INFO, logger="pipeline")
    reply = pipe._reply(["燃尽了"], KF, USER, "m-burn")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动重复打卡拦截" in logs
    assert "运动规则兜底" not in logs
    assert "燃尽了" in reply
    assert "已记下" not in reply
    assert _exercise_count() == before


def test_empty_record_phrasing_is_replaced_with_archive(monkeypatch):
    pipe, _stub = _pipe(monkeypatch, _qa(
        "您最近有一次明确记录的骑行。没有其他记录。"))
    _seed_rides()
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _compose(_payload):
        return "只有这一次骑行。目前档案中没有其他记录。"

    monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
    reply = pipe._reply([ASK_RECENT], KF, USER, "m-empty-phrase")
    assert "没有其他记录" not in reply
    assert "只有这一次" not in reply
    assert "89.15" in reply and "34.07" in reply and "79.44" in reply


def test_status_questions_do_not_write_exercise(monkeypatch, caplog):
    utterances = (
        ASK_RECENT,
        "我最近的骑行情况怎么样",
        "上个月骑行怎么样",
        "上次骑行呢",
        "帮我看看最近的骑行",
    )
    for i, utterance in enumerate(utterances):
        output = UnderstandingOutput(
            intent="input",
            extracted_data=ExtractedData(exercise=[
                ExerciseItem(activity="骑车"),
            ]),
            draft_reply="已记下骑车～",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.setenv("COMPOSER_ENABLED", "true")

        def _compose(_payload, _utterance=utterance):
            return f"按健康本回答：{_utterance}"

        monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-status-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert "运动重复打卡拦截" not in logs, utterance
        assert "已记下" not in reply, utterance
        assert _exercise_count() == before, utterance


def test_bare_lookback_does_not_check_in(monkeypatch, caplog):
    """模型抽成运动，或规则兜底看见「上次骑行」，都不写档案。"""
    utterances = (
        "上次骑行",
        "最近骑行",
        "上次运动",
        "最近运动",
        "上次骑行呢",
        "我最近的运动情况怎么样",
    )
    for i, utterance in enumerate(utterances):
        output = UnderstandingOutput(
            intent="input",
            extracted_data=ExtractedData(exercise=[
                ExerciseItem(activity="骑车"),
            ]),
            draft_reply="已记下骑车～",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.setenv("COMPOSER_ENABLED", "true")

        def _compose(_payload, _utterance=utterance):
            return f"按健康本回答：{_utterance}"

        monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-bare-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert "运动重复打卡拦截" not in logs, utterance
        assert "已记下" not in reply, utterance
        assert _exercise_count() == before, utterance

    for i, utterance in enumerate(("上次骑行", "最近骑行", "上次运动", "最近运动")):
        output = UnderstandingOutput(
            intent="chat",
            extracted_data=ExtractedData(),
            draft_reply="想聊聊运动",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        pipe._reply([utterance], KF, USER, f"m-bare-fallback-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert _exercise_count() == before, utterance


def test_distance_statement_still_checks_in(monkeypatch, caplog):
    """带时长的骑行陈述仍走兜底打卡。带距离、模型判成打卡的也不被收成查历史。"""
    output = UnderstandingOutput(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, _stub = _pipe(monkeypatch, output)
    before = _exercise_count()
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    caplog.set_level(logging.INFO, logger="pipeline")
    reply = pipe._reply(["上周骑行1小时"], KF, USER, "m-hour")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动规则兜底" in logs
    assert "已记下" in reply and "小时" in reply
    assert _exercise_count() == before + 1

    stated = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[
            ExerciseItem(activity="骑车", distance_text="20公里"),
        ]),
        draft_reply="已记下骑车 20公里～",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, _stub = _pipe(monkeypatch, stated)
    before = _exercise_count()
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    caplog.clear()
    reply = pipe._reply(["昨天骑了20公里"], KF, USER, "m-km")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动规则兜底" not in logs
    assert "已记下" in reply and "20公里" in reply
    assert _exercise_count() == before + 1


def test_bare_recent_exercise_qa_sees_archive_rides(monkeypatch):
    """「最近运动」被模型当成打卡时，仍改走问答，回复能看见档案里的骑行。"""
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[
            ExerciseItem(activity="骑车"),
        ]),
        draft_reply="已记下骑车～",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, stub = _pipe(monkeypatch, output)
    _seed_rides()
    before = _exercise_count()
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen = []

    def _compose(payload):
        seen.append(payload)
        return "您最近有一次明确记录的骑行。目前档案中暂无其他运动记录。"

    monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
    reply = pipe._reply(["最近运动"], KF, USER, "m-bare-recent")
    assert stub.calls == 1
    blob = "\n".join(stub.contexts[0]["health"]["recent_exercise"])
    assert "89.15" in blob and "34.07" in blob and "79.44" in blob
    assert seen, "应走终审合成，而不是打卡回执"
    card = "\n".join(seen[0]["profile_card"]["recent_exercise"])
    assert "89.15" in card and "34.07" in card and "79.44" in card
    assert _exercise_count() == before
    assert "已记下" not in reply
    assert "暂无其他" not in reply
    assert "89.15" in reply and "34.07" in reply and "79.44" in reply


def test_bare_calendar_lookback_does_not_check_in(monkeypatch, caplog):
    """模型抽成运动，或规则兜底看见「上个月骑行」，都不写档案。"""
    utterances = (
        "上个月骑行",
        "上周运动",
        "上月骑行",
        "这个月运动",
        "本月骑行",
        "问下上个月骑行",
        "上个月骑行怎么样",
    )
    for i, utterance in enumerate(utterances):
        output = UnderstandingOutput(
            intent="input",
            extracted_data=ExtractedData(exercise=[
                ExerciseItem(activity="骑车"),
            ]),
            draft_reply="已记下骑车～",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.setenv("COMPOSER_ENABLED", "true")

        def _compose(_payload, _utterance=utterance):
            return f"按健康本回答：{_utterance}"

        monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-cal-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert "运动重复打卡拦截" not in logs, utterance
        assert "已记下" not in reply, utterance
        assert _exercise_count() == before, utterance

    for i, utterance in enumerate((
            "上个月骑行", "上周运动", "这个月运动", "本月骑行")):
        output = UnderstandingOutput(
            intent="chat",
            extracted_data=ExtractedData(),
            draft_reply="想聊聊运动",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        pipe._reply([utterance], KF, USER, f"m-cal-fallback-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert _exercise_count() == before, utterance


def test_bare_calendar_exercise_qa_sees_archive_rides(monkeypatch):
    """「上个月骑行」被模型当成打卡时，仍改走问答，回复能看见档案里的骑行。"""
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[
            ExerciseItem(activity="骑车"),
        ]),
        draft_reply="已记下骑车～",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, stub = _pipe(monkeypatch, output)
    _seed_rides()
    before = _exercise_count()
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen = []

    def _compose(payload):
        seen.append(payload)
        return "您最近有一次明确记录的骑行。目前档案中暂无其他运动记录。"

    monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
    reply = pipe._reply(["上个月骑行"], KF, USER, "m-cal-month")
    assert stub.calls == 1
    blob = "\n".join(stub.contexts[0]["health"]["recent_exercise"])
    assert "89.15" in blob and "34.07" in blob and "79.44" in blob
    assert seen, "应走终审合成，而不是打卡回执"
    card = "\n".join(seen[0]["profile_card"]["recent_exercise"])
    assert "89.15" in card and "34.07" in card and "79.44" in card
    assert _exercise_count() == before
    assert "已记下" not in reply
    assert "暂无其他" not in reply
    assert "89.15" in reply and "34.07" in reply and "79.44" in reply


def test_calendar_distance_and_completion_still_check_in(monkeypatch, caplog):
    """日历窗里带了距离、时长，或完成态/开始，仍是打卡。"""
    output = UnderstandingOutput(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, _stub = _pipe(monkeypatch, output)
    before = _exercise_count()
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    caplog.set_level(logging.INFO, logger="pipeline")
    reply = pipe._reply(["上个月骑行20公里"], KF, USER, "m-cal-km")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动规则兜底" in logs
    assert "已记下" in reply and "20公里" in reply
    assert _exercise_count() == before + 1

    for i, utterance in enumerate(("上个月骑行了", "上周开始骑行", "昨天骑行")):
        fresh = UnderstandingOutput(
            intent="qa",
            qa_subtype="lifestyle",
            extracted_data=ExtractedData(),
            draft_reply="",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, fresh)
        before = _exercise_count()
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-cal-done-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" in logs, utterance
        assert "已记下" in reply, utterance
        assert _exercise_count() == before + 1, utterance


def test_bare_current_next_calendar_is_history_not_checkin():
    for utterance in _BARE_CURRENT_NEXT_CALENDAR:
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    for utterance in (
        "本周骑行怎么样",
        "这周骑行呢",
        "下个月运动吗",
        "下月骑行如何",
        "这个星期骑行怎么样",
        "帮我看看本周的骑行",
        "下个月骑行了吗",
    ):
        assert is_exercise_history_question(utterance) is True, utterance
        assert infer_exercise(utterance) is None, utterance
    # 距离、时长压过本周/下个月。
    assert is_exercise_history_question("本周骑行20公里") is False
    assert is_exercise_history_question("这周骑行1小时") is False
    assert is_exercise_history_question("下个月骑行20公里") is False
    assert is_exercise_history_question("下月运动了40分钟") is False
    week_km = infer_exercise("本周骑行20公里")
    assert week_km is not None and week_km[0].activity == "骑车"
    assert "20" in (week_km[0].distance_text or "")
    hour = infer_exercise("这周骑行1小时")
    assert hour is not None and hour[0].activity == "骑车"
    assert "小时" in (hour[0].duration_text or "")
    # 完成态、开始、星期几，仍是打卡，不是空问句。
    assert is_exercise_history_question("下个月骑行了") is False
    assert infer_exercise("下个月骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("本周运动了") is False
    assert infer_exercise("本周运动了")[0].activity == "运动"
    assert is_exercise_history_question("本周开始骑行") is False
    assert infer_exercise("本周开始骑行")[0].activity == "骑车"
    assert is_exercise_history_question("下个月开始跑步") is False
    assert infer_exercise("下个月开始跑步")[0].activity == "跑步"
    assert is_exercise_history_question("本周日骑行") is False
    assert infer_exercise("本周日骑行")[0].activity == "骑车"
    assert is_exercise_history_question("本星期天骑行") is False
    assert infer_exercise("本星期天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("这个星期天骑行") is False
    assert infer_exercise("这个星期天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("这个礼拜天骑行") is False
    assert infer_exercise("这个礼拜天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("昨天骑行") is False
    assert infer_exercise("昨天骑行")[0].activity == "骑车"
    assert is_exercise_history_question("今天骑行") is False
    # #78/#79 不被这次窗口改掉。
    assert is_exercise_history_question("上次骑行") is True
    assert infer_exercise("上次骑行") is None
    assert is_exercise_history_question("最近运动") is True
    assert infer_exercise("最近运动") is None
    assert is_exercise_history_question("上个月骑行") is True
    assert infer_exercise("上个月骑行") is None
    assert is_exercise_history_question("上周运动") is True
    assert infer_exercise("上周运动") is None
    assert is_exercise_history_question("这个月运动") is True
    assert infer_exercise("这个月运动") is None
    assert is_exercise_history_question("上个月骑行了") is False
    assert infer_exercise("上个月骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("上周开始骑行") is False
    assert infer_exercise("上周开始骑行")[0].activity == "骑车"
    assert is_exercise_history_question("上周日骑行") is False
    assert infer_exercise("上周日骑行")[0].activity == "骑车"
    assert is_exercise_history_question("最近骑行了") is False
    assert infer_exercise("最近骑行了")[0].activity == "骑车"
    assert is_exercise_history_question("最近开始骑行") is False
    assert infer_exercise("最近骑行20公里")[0].activity == "骑车"


def test_bare_current_next_calendar_does_not_check_in(monkeypatch, caplog):
    """模型抽成运动，或规则兜底看见「本周骑行」「下个月骑行」，都不写档案。"""
    utterances = (
        "本周骑行",
        "这周运动",
        "这个星期骑行",
        "这个礼拜跑步",
        "本星期运动",
        "下个月骑行",
        "下月骑行",
        "问下本周骑行",
        "下个月骑行怎么样",
    )
    for i, utterance in enumerate(utterances):
        output = UnderstandingOutput(
            intent="input",
            extracted_data=ExtractedData(exercise=[
                ExerciseItem(activity="骑车"),
            ]),
            draft_reply="已记下骑车～",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.setenv("COMPOSER_ENABLED", "true")

        def _compose(_payload, _utterance=utterance):
            return f"按健康本回答：{_utterance}"

        monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-near-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert "运动重复打卡拦截" not in logs, utterance
        assert "已记下" not in reply, utterance
        assert _exercise_count() == before, utterance

    for i, utterance in enumerate((
            "本周骑行", "这周运动", "下个月骑行", "这个星期骑行")):
        output = UnderstandingOutput(
            intent="chat",
            extracted_data=ExtractedData(),
            draft_reply="想聊聊运动",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        pipe._reply([utterance], KF, USER, f"m-near-fallback-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" not in logs, utterance
        assert _exercise_count() == before, utterance


def test_bare_current_next_calendar_qa_sees_archive_rides(monkeypatch):
    """「本周骑行」「下个月骑行」被模型当成打卡时，仍改走问答，能看见档案骑行。"""
    for utterance, msg_id in (("本周骑行", "m-near-week"), ("下个月骑行", "m-near-next")):
        output = UnderstandingOutput(
            intent="input",
            extracted_data=ExtractedData(exercise=[
                ExerciseItem(activity="骑车"),
            ]),
            draft_reply="已记下骑车～",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, stub = _pipe(monkeypatch, output)
        _seed_rides()
        before = _exercise_count()
        monkeypatch.setenv("COMPOSER_ENABLED", "true")
        seen = []

        def _compose(payload):
            seen.append(payload)
            return "您最近有一次明确记录的骑行。目前档案中暂无其他运动记录。"

        monkeypatch.setattr("ai_platform.generate.composer.compose", _compose)
        reply = pipe._reply([utterance], KF, USER, msg_id)
        assert stub.calls == 1, utterance
        blob = "\n".join(stub.contexts[0]["health"]["recent_exercise"])
        assert "89.15" in blob and "34.07" in blob and "79.44" in blob, utterance
        assert seen, utterance
        card = "\n".join(seen[0]["profile_card"]["recent_exercise"])
        assert "89.15" in card and "34.07" in card and "79.44" in card, utterance
        assert _exercise_count() == before, utterance
        assert "已记下" not in reply, utterance
        assert "暂无其他" not in reply, utterance
        assert "89.15" in reply and "34.07" in reply and "79.44" in reply, utterance


def test_current_next_calendar_distance_and_completion_still_check_in(
        monkeypatch, caplog):
    """本周/下个月里带了距离，或完成态/开始，仍是打卡。"""
    output = UnderstandingOutput(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="",
        risk_flags=["NONE"],
        clarification_needed=False,
    )
    pipe, _stub = _pipe(monkeypatch, output)
    before = _exercise_count()
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    caplog.set_level(logging.INFO, logger="pipeline")
    reply = pipe._reply(["本周骑行20公里"], KF, USER, "m-near-km")
    logs = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pipeline")
    assert "运动规则兜底" in logs
    assert "已记下" in reply and "20公里" in reply
    assert _exercise_count() == before + 1

    for i, utterance in enumerate(("下个月骑行了", "本周开始骑行")):
        fresh = UnderstandingOutput(
            intent="qa",
            qa_subtype="lifestyle",
            extracted_data=ExtractedData(),
            draft_reply="",
            risk_flags=["NONE"],
            clarification_needed=False,
        )
        pipe, _stub = _pipe(monkeypatch, fresh)
        before = _exercise_count()
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
        caplog.clear()
        caplog.set_level(logging.INFO, logger="pipeline")
        reply = pipe._reply([utterance], KF, USER, f"m-near-done-{i}")
        logs = "\n".join(
            r.getMessage() for r in caplog.records if r.name == "pipeline")
        assert "运动规则兜底" in logs, utterance
        assert "已记下" in reply, utterance
        assert _exercise_count() == before + 1, utterance
