"""N5 月报草稿审核（HITL）测试

验收标准：草稿队列 → 预览/编辑/确认/驳回，24h 倒计时。
"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.models import AlertLog, HealthRecord
from persistence.repositories import (
    ClientRepository, MonthlyReportRepository)
from workbench.routes import _this_month, _remaining_str, create_workbench_router

TOKEN = "n5-token"
UID = "wmN5testuser0001"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n5_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    client = ClientRepository(s).get_or_create(UID, "kf1")
    client.age = 58
    client.gender = "男"
    client.recompute_completeness()
    s.commit()
    cid = client.id
    # 当月打卡（血糖两条 + 体重一条）
    s.add(HealthRecord(
        client_id=cid, raw_text="空腹 7.5", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 7.5, "unit": "mmol/L",
                  "raw_value": 7.5, "raw_unit": "mmol/L", "context": "fasting",
                  "measured_at": None}], diet=[], symptoms=[]))
    s.add(HealthRecord(
        client_id=cid, raw_text="空腹 8.2", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 8.2, "unit": "mmol/L",
                  "raw_value": 8.2, "raw_unit": "mmol/L", "context": "fasting",
                  "measured_at": None}], diet=[], symptoms=[]))
    s.add(HealthRecord(
        client_id=cid, raw_text="体重 70", confidence=0.9,
        metrics=[{"type": "weight", "value": 70, "unit": "kg",
                  "raw_value": 70, "raw_unit": "kg", "context": None,
                  "measured_at": None}], diet=[], symptoms=[]))
    s.add(AlertLog(external_userid=UID, open_kfid="kf1",
                   flag="CRITICAL_HYPERGLYCEMIA", detail="血糖 13.2",
                   status="open"))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def _draft_id(env) -> int:
    s = db.get_session()
    drafts = MonthlyReportRepository(s).list_all()
    s.close()
    return drafts[0].id


def test_reports_page_renders(env):
    resp = env.get(f"/workbench/reports?t={TOKEN}")
    assert resp.status_code == 200
    assert "月报草稿审核" in resp.text
    assert "生成月报草稿" in resp.text
    assert "草稿队列" in resp.text
    # 月报已收进「更多」菜单：当前页在下拉里以 class="on" 高亮
    assert 'class="on" href="/workbench/reports' in resp.text


def test_reports_page_requires_token(env):
    assert env.get("/workbench/reports").status_code == 403


def test_generate_creates_draft(env):
    resp = env.post(
        f"/workbench/reports/generate?t={TOKEN}",
        data={"client_id": str(_client_id(env)), "period": _this_month()},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    drafts = MonthlyReportRepository(s).list_all()
    s.close()
    assert len(drafts) == 1
    d = drafts[0]
    assert d.status == "draft"
    assert d.period == _this_month()
    # 月报统计正确聚合：血糖两条均值 7.85
    bg = next((x for x in d.content["stats"] if x["type"] == "blood_glucose"), None)
    assert bg is not None
    assert bg["count"] == 2
    assert abs(bg["avg"] - 7.85) < 0.01
    assert d.content["alerts_count"] == 1
    assert d.content["checkin_days"] == 1   # 三条记录同刻提交，落同一天
    assert d.content["advisor_flags"] == ["monthly_average_high"]
    for word in ("偏高", "平稳", "复诊"):
        assert word not in d.content["summary_text"]


def test_generate_high_flag_ignores_postprandial(env):
    from shared.utils.monthly_report import generate_monthly_report
    s = db.get_session()
    client = ClientRepository(s).get_or_create("wmN5pp0000000002", "kf1")
    cid = client.id
    s.add(HealthRecord(
        client_id=cid, raw_text="空腹 6.2", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 6.2, "unit": "mmol/L",
                  "context": "fasting"}]))
    s.add(HealthRecord(
        client_id=cid, raw_text="餐后 11.4", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 11.4, "unit": "mmol/L",
                  "context": "postprandial"}]))
    s.commit()
    content = generate_monthly_report(s, client, _this_month())
    s.close()
    assert content["advisor_flags"] == []
    assert "偏高" not in content["summary_text"]
    assert "mmol/L" in content["summary_text"]


def test_report_preview_renders(env):
    _gen(env)
    rid = _draft_id(env)
    resp = env.get(f"/workbench/report?t={TOKEN}&rid={rid}")
    assert resp.status_code == 200
    assert "确认月报" in resp.text
    assert "驳回" in resp.text
    assert "指标统计" in resp.text
    assert "7.85" in resp.text              # 血糖均值展示
    assert "monthly_average_high" in resp.text
    assert "不会写进发给客户的摘要" in resp.text
    assert "24h" in resp.text or "剩" in resp.text  # 倒计时展示


def test_report_preview_requires_token(env):
    _gen(env)
    rid = _draft_id(env)
    assert env.get(f"/workbench/report?rid={rid}").status_code == 403


def test_approve_sets_approved_and_overrides_summary(env):
    _gen(env)
    rid = _draft_id(env)
    resp = env.post(
        f"/workbench/report/approve?t={TOKEN}",
        data={"rid": str(rid), "summary_text": "编辑后的月度小结"},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    d = MonthlyReportRepository(s).get(rid)
    s.close()
    assert d.status == "approved"
    assert d.reviewer == "wb"
    assert d.reviewed_at is not None
    assert d.content["summary_text"] == "编辑后的月度小结"


def test_reject_sets_rejected_with_reason(env):
    _gen(env)
    rid = _draft_id(env)
    resp = env.post(
        f"/workbench/report/reject?t={TOKEN}",
        data={"rid": str(rid), "reason": "数据不全，退回补充"},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    d = MonthlyReportRepository(s).get(rid)
    s.close()
    assert d.status == "rejected"
    assert d.reject_reason == "数据不全，退回补充"


def test_reject_without_reason_returns_to_form(env):
    _gen(env)
    rid = _draft_id(env)
    resp = env.post(
        f"/workbench/report/reject?t={TOKEN}",
        data={"rid": str(rid), "reason": "   "},
        follow_redirects=False)
    # 返回表单带错误提示（不重定向、不落库）
    assert resp.status_code == 200
    assert "驳回需填写原因" in resp.text
    s = db.get_session()
    d = MonthlyReportRepository(s).get(rid)
    s.close()
    assert d.status == "draft"


def test_countdown_shows_remaining(env):
    _gen(env)
    s = db.get_session()
    d = MonthlyReportRepository(s).list_all()[0]
    s.close()
    rem = _remaining_str(d)
    assert rem.startswith("剩")     # 刚生成，处于 24h 内


def _client_id(env) -> int:
    s = db.get_session()
    cid = ClientRepository(s).get_or_create(UID, "kf1").id
    s.close()
    return cid


def _gen(env) -> None:
    env.post(
        f"/workbench/reports/generate?t={TOKEN}",
        data={"client_id": str(_client_id(env)), "period": _this_month()})


def test_degraded_watermark_in_draft_content(env):
    # env 数据三条同刻提交落同一天 → 当月打卡 1 天 → 缺失率>50% 降级
    _gen(env)
    s = db.get_session()
    d = MonthlyReportRepository(s).list_all()[0]
    s.close()
    assert d.content["degraded"] is True
    assert d.content["days_in_month"] >= 28
    assert "50%" in d.content["watermark"]


def test_degraded_watermark_rendered_on_preview(env):
    _gen(env)
    rid = _draft_id(env)
    resp = env.get(f"/workbench/report?t={TOKEN}&rid={rid}")
    assert resp.status_code == 200
    assert "数据缺失提醒" in resp.text      # 降级水印文案
    assert "c0392b" in resp.text            # 红底横幅样式
    assert " / " in resp.text               # 打卡天数显示 X / Y 天
