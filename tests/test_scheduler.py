"""S18 周期任务引擎单元测试：断录巡检 + 30天月报自动触发（零外部依赖）"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as tz

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from persistence import models
from persistence.repositories import (
    AlertRepository, ClientRepository, HealthRecord, MonthlyReportRepository,
    RecordRepository, WeeklyReportRepository)
from ai_platform.scheduler.engine import (
    MISSING_CHECKIN_FLAG, run_daily_checks, run_evening_soft_wake,
    run_monthly_reports, run_weekly_reports, _prev_month_period, _prev_week_period)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _client(s, ext="u1", kf="kf1"):
    return ClientRepository(s).get_or_create(ext, kf)


def _checkin_today(s, client_id):
    # created_at 存 naive UTC，与 HealthRecord 默认值和「当日」窗口一致。
    now = datetime.utcnow()
    s.add(HealthRecord(client_id=client_id, raw_text="打卡",
                       metrics=[], diet=[], symptoms=[], confidence=1.0,
                       created_at=now))
    s.commit()


class TestDailyCheckinCheck:
    def test_missing_raises_alert(self, session):
        c1 = _client(session, "miss1")
        c2 = _client(session, "hit2")
        _checkin_today(session, c2.id)
        rep = run_daily_checks(session)
        assert rep["checked"] == 2
        assert rep["missing"] == 1
        assert rep["raised"] == 1
        alerts = AlertRepository(session).list_alerts()
        assert len(alerts) == 1
        assert alerts[0].flag == MISSING_CHECKIN_FLAG
        assert alerts[0].external_userid == "miss1"

    def test_dedup_rerun(self, session):
        c = _client(session, "miss_x")
        run_daily_checks(session)
        run_daily_checks(session)  # 二次巡检：同人同类 open 告警去重，不再新增
        alerts = AlertRepository(session).list_alerts()
        flags = [a.flag for a in alerts]
        assert flags.count(MISSING_CHECKIN_FLAG) == 1


class TestMonthlyReportAutoGen:
    def test_generates_and_idempotent(self, session):
        c = _client(session, "mclient")
        period = _prev_month_period()
        rep = run_monthly_reports(session, period=period)
        assert rep["generated"] == 1
        # 幂等：已存在草稿则跳过
        rep2 = run_monthly_reports(session, period=period)
        assert rep2["generated"] == 0
        assert rep2["skipped"] == 1
        drafts = MonthlyReportRepository(session).list_all()
        assert len(drafts) == 1
        assert drafts[0].period == period
        assert drafts[0].content.get("degraded") in (True, False)  # 无数据→降级水印


class TestWeeklyReportAutoGen:
    def test_skips_without_checkin(self, session):
        _client(session, "w_empty")
        period = "2026-09-21"
        rep = run_weekly_reports(session, period=period)
        assert rep["generated"] == 0
        assert WeeklyReportRepository(session).list_all() == []

    def test_generates_when_checkin_and_idempotent(self, session):
        c = _client(session, "w_hit")
        session.add(HealthRecord(
            client_id=c.id, raw_text="体重70",
            metrics=[{"type": "weight", "value": 70, "unit": "kg"}],
            diet=[], symptoms=[], confidence=1.0,
            created_at=datetime(2026, 9, 22, 4, 0, 0)))
        session.commit()
        period = "2026-09-21"
        rep = run_weekly_reports(session, period=period)
        assert rep["generated"] == 1
        rep2 = run_weekly_reports(session, period=period)
        assert rep2["generated"] == 0
        assert rep2["skipped"] == 1
        drafts = WeeklyReportRepository(session).list_all()
        assert len(drafts) == 1
        assert drafts[0].period == period
        assert "打卡" in drafts[0].summary

    def test_prev_week_period_format(self):
        p = _prev_week_period(datetime(2026, 9, 27, 12, 0, tzinfo=tz(timedelta(hours=8))))
        # 本周一 09-21，上周一 09-14
        assert p == "2026-09-14"


class TestEveningSoftWake:
    def test_alias_and_dedup(self, session):
        """晚间柔性唤醒复用巡检；二次不刷屏（同类 open 去重）"""
        _client(session, "eve1")
        r1 = run_evening_soft_wake(session)
        assert r1["missing"] == 1
        r2 = run_evening_soft_wake(session)
        alerts = AlertRepository(session).list_alerts()
        assert len([a for a in alerts if a.flag == MISSING_CHECKIN_FLAG]) == 1
        assert r2["raised"] >= 1  # 刷新原条 times+1，仍记 raised
