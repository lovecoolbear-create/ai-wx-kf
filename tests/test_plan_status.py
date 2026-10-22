"""方案状态问答 + 无方案不记依从"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as tz
from types import SimpleNamespace

from shared.constants import service_messages as sm
from shared.utils.plan_status import is_plan_status_query, render_plan_status


def test_detect_plan_ask():
    assert is_plan_status_query("我目前的计划是什么")
    assert is_plan_status_query("有没有方案")
    assert is_plan_status_query("我的营养素方案")
    assert not is_plan_status_query("方案吃了吗")
    assert not is_plan_status_query("空腹血糖 6.2")


def test_render_no_plan():
    assert "专属健康计划" in render_plan_status(None)
    assert render_plan_status(None) == sm.NO_PLAN_GUIDE


def test_render_active_plan():
    plan = SimpleNamespace(
        status="active", title="降血脂",
        starts_on=datetime.now(tz(timedelta(hours=8))).date(),
        ends_on=None,
        items=[{"name": "鱼油", "dose": "2粒", "timing": "晚"}])
    text = render_plan_status(plan, today_adh="yes")
    assert "降血脂" in text
    assert "鱼油" in text
    assert "已确认按时吃" in text


def test_render_hides_internal_plan_title():
    plan = SimpleNamespace(
        status="active", title="E2E补剂测试",
        starts_on=datetime.now(tz(timedelta(hours=8))).date(),
        ends_on=None,
        items=[{"name": "鱼油", "dose": "1粒", "timing": "早"}])
    text = render_plan_status(plan)
    assert "鱼油" in text
    assert "E2E" not in text
    assert "补剂测试" not in text
