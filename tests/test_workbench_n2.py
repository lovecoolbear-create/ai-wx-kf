"""N2 客户列表 + 360 档案 测试：列表页/档案页渲染 + 鉴权 + 404"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import (
    AlertRepository, ClientRepository, RecordRepository)
from workbench.routes import create_workbench_router

TOKEN = "n2-token"
UID = "wmN2testuser0001"


class _FakeExt:
    def __init__(self, metrics):
        self.metrics = metrics
        self.diet = []
        self.symptoms = []


class _NormMetric:
    """已归一化指标（绕过 pydantic 校验，落库为 type/value/unit dict，
    与真实 normalize 层对血压拆 sys/dia 的落库结构一致）"""

    def __init__(self, type_, value, unit=""):
        self.type = type_
        self.value = value
        self.unit = unit


def _mets(glu):
    return [_NormMetric("blood_glucose", glu, "mmol/L")]


def _bp(sys_, dia):
    return [_NormMetric("blood_pressure_sys", sys_, "mmHg"),
            _NormMetric("blood_pressure_dia", dia, "mmHg")]


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n2_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    client = ClientRepository(s).get_or_create(UID, "kf1")
    client.age = 58
    client.gender = "男"
    client.tags = ["糖尿病"]
    client.tags_confirmed = True
    client.meds = ["二甲双胍"]
    client.meds_confirmed = True
    client.recompute_completeness()
    s.commit()
    rr = RecordRepository(s)
    rr.save_input(client.id, "空腹血糖 6.5", _FakeExt([]), _mets(6.5), 0.9, "m1")
    rr.save_input(client.id, "血压 130/85", _FakeExt([]), _bp(130, 85), 0.9, "m2")
    AlertRepository(s).raise_alerts(
        "kf1", UID, ["CRITICAL_HYPOGLYCEMIA"],
        ["critical_value", "blood_glucose=3.2mmol/L"], "我血糖 3.2")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def test_clients_requires_token(env):
    assert env.get("/workbench/clients").status_code == 403
    assert env.get("/workbench/clients?t=wrong").status_code == 403


def test_clients_lists_client(env):
    resp = env.get(f"/workbench/clients?t={TOKEN}")
    assert resp.status_code == 200
    assert "wmN2te…0001" in resp.text
    assert "100%" in resp.text          # 4 项全确认 → 完备度 100%
    assert "糖尿病" not in resp.text     # 列表页不泄露慢病明文
    assert "1" in resp.text             # 未处理告警计数
    assert "自用" in resp.text           # ADR-005 类型列
    assert "类型" in resp.text


def test_clients_shows_bound_advisor(env):
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(UID, "kf1", "adv_wang")
    finally:
        s.close()
    resp = env.get(f"/workbench/clients?t={TOKEN}")
    assert resp.status_code == 200
    assert "已挂顾问" in resp.text
    assert "adv_wang" in resp.text


def test_clients_filter_by_mode(env):
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(UID, "kf1", "adv_filter")
        ClientRepository(s).get_or_create("wmN2self0002", "kf1")
    finally:
        s.close()
    all_page = env.get(f"/workbench/clients?t={TOKEN}")
    assert "仅自用" in all_page.text and "仅已挂顾问" in all_page.text
    bound = env.get(f"/workbench/clients?t={TOKEN}&mode=bound")
    assert bound.status_code == 200
    assert "adv_filter" in bound.text
    assert "仅已挂顾问" in bound.text
    self_page = env.get(f"/workbench/clients?t={TOKEN}&mode=self")
    assert self_page.status_code == 200
    assert "adv_filter" not in self_page.text


def test_client_360_requires_token(env):
    assert env.get(f"/workbench/client?u={UID}").status_code == 403


def test_client_360_renders(env):
    resp = env.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert resp.status_code == 200
    assert "健康画像" in resp.text
    assert "自用" in resp.text or "服务模式" in resp.text
    assert "糖尿病" in resp.text          # 档案页展示慢病
    assert "二甲双胍" in resp.text         # 档案页展示用药
    assert "血糖 6.5" in resp.text         # 打卡指标
    assert "血压 130/85" in resp.text      # 血压 sys/dia 合并展示
    assert "低血糖危急" in resp.text        # 告警历史
    assert "58" in resp.text              # 年龄


def test_client_360_not_found(env):
    resp = env.get(f"/workbench/client?t={TOKEN}&u=nope_user_0001")
    assert resp.status_code == 404


def test_client_360_renders_trend_charts(env):
    """成长曲线区域应展示 SVG 折线"""
    resp = env.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert resp.status_code == 200
    assert "健康成长曲线" in resp.text
    assert "trend-grid" in resp.text or "<svg" in resp.text
    assert "打开客户成长曲线页" in resp.text


def test_client_360_shows_ai_comment(env):
    """H5 保存的体检报告 comments：pending 时展示待复核徽标"""
    s = db.get_session()
    client = ClientRepository(s).get_or_create(UID, "kf1")
    RecordRepository(s).save_input(
        client.id,
        "[体检报告] 各项指标均在正常范围，无异常发现",
        _FakeExt([]), _mets(6.5), 0.6,
        ai_comment="初步评估：整体良好。\n饮食建议：少油少盐。\n运动建议：每周 3 次有氧。",
        ai_comment_status="pending")
    s.close()
    resp = env.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert resp.status_code == 200
    assert "体检报告 AI 解读" in resp.text
    assert "待顾问复核" in resp.text
    assert "整体良好" in resp.text
    assert "每周 3 次有氧" in resp.text
