"""周报短草稿：有打卡才生成；无打卡返回 None"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from persistence import models
from persistence.repositories import ClientRepository, WeeklyReportRepository
from shared.utils.weekly_report import build_weekly_summary, week_monday


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def test_week_monday_is_monday():
    # 2026-09-27 是周日 → 周一应为 2026-09-21
    mon = week_monday(datetime(2026, 9, 27, 12, 0, tzinfo=timezone(timedelta(hours=8))))
    assert mon.weekday() == 0
    assert mon.strftime("%Y-%m-%d") == "2026-09-21"


def test_no_checkin_no_draft(session):
    c = ClientRepository(session).get_or_create("u_weekly_1", "kf1")
    period = "2026-09-21"
    assert build_weekly_summary(session, c, period) is None
    assert WeeklyReportRepository(session).generate(c.id, period) is None


def test_with_checkin_builds_summary(session):
    c = ClientRepository(session).get_or_create("u_weekly_2", "kf1")
    # 落在 2026-09-21 周内（UTC naive，与 period_bounds 对齐）
    ts = datetime(2026, 9, 22, 4, 0, 0)
    session.add(models.HealthRecord(
        client_id=c.id, raw_text="空腹血糖6.2",
        metrics=[{"type": "blood_glucose", "value": 6.2, "unit": "mmol/L"}],
        diet=[], symptoms=[], adherence="yes",
        created_at=ts))
    session.commit()
    period = "2026-09-21"
    data = build_weekly_summary(session, c, period)
    assert data is not None
    assert data["checkins"] == 1
    assert "血糖" in data["summary"]
    draft = WeeklyReportRepository(session).generate(c.id, period, reviewer="t")
    assert draft is not None
    assert draft.status == "draft"
    assert WeeklyReportRepository(session).exists_for(c.id, period)
