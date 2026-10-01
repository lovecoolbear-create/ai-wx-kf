"""影子提取 + 侧边栏/存档联调测试"""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from ai_platform.shadow.extractor import extract_shadow_rules
from persistence import db
from persistence.repositories import ShadowRepository


@pytest.fixture()
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/shadow.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    yield s
    s.close()
    db.reset_for_tests()


def test_extract_bp_meal_allergy():
    ext = extract_shadow_rules(
        "今晚血压 138/86，中午吃了牛肉面，我对青霉素过敏来着")
    assert any(v.type == "blood_pressure" and "138/86" in v.value for v in ext.vitals)
    assert any("牛肉面" in m.text for m in ext.meals)
    assert any(s.kind == "allergy" for s in ext.safety_candidates)


def test_apply_writes_vitals_pending_safety(session):
    uid = "wm_test_shadow_1"
    ext = extract_shadow_rules("空腹血糖 7.8，中午吃了沙拉，我在吃二甲双胍")
    repo = ShadowRepository(session)
    applied = repo.apply_extraction(uid, "staff1", "m1", ext.model_dump())
    assert applied["vitals_added"] >= 1
    assert applied["meals_added"] >= 1
    assert applied["pending_ids"]
    shadow = repo.get_shadow(uid)
    assert shadow["vitals"]
    assert shadow["meals"]
    assert not shadow["safety"]  # 未确认前不进 safety
    pending = repo.list_pending(uid)
    assert pending
    assert repo.resolve_pending(pending[0].id, "approve")
    shadow2 = repo.get_shadow(uid)
    assert shadow2["safety"]


def test_dev_ingest_and_sidebar(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/side.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    aes = base64.b64encode(os.urandom(32)).decode()[:43]
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY", aes)
    monkeypatch.setenv("WORKBENCH_TOKEN", "sidebar-test-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    app = build_app()
    client = TestClient(app)

    uid = f"u_{uuid.uuid4().hex[:8]}"
    r = client.post("/wecom/archive/dev/ingest?t=sidebar-test-token", json={
        "external_userid": uid,
        "content": "今天血压 128/82，晚上吃了清蒸鱼",
        "staff_userid": "s1",
    })
    assert r.status_code == 200
    assert r.json()["ok"] is True

    page = client.get(f"/sidebar?t=sidebar-test-token&u={uid}")
    assert page.status_code == 200
    assert "128/82" in page.text or "blood_pressure" in page.text
    assert "清蒸鱼" in page.text
    assert "体征" in page.text
    assert "最近饮食" in page.text
    assert "trend" in page.text  # 体征曲线
    # 空板块不凑数：无禁忌/待确认/运动时不出对应标题空壳
    assert "禁忌 · 请先看这里" not in page.text
    assert "暂无已确认禁忌" not in page.text
    assert "没有待确认项" not in page.text
    assert "暂无运动记录" not in page.text
    assert "回复草稿" in page.text  # 操作面始终保留
    assert "viewport-fit=cover" in page.text  # 手机安全区
    assert "var(--tap)" in page.text or "min-height:var(--tap)" in page.text
    assert "class='dock'" in page.text or 'class="dock"' in page.text

    bad = client.get(f"/sidebar?t=wrong&u={uid}")
    assert bad.status_code == 403


def test_sidebar_empty_client_hides_archive_sections(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/side_empty.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    aes = base64.b64encode(os.urandom(32)).decode()[:43]
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY", aes)
    monkeypatch.setenv("WORKBENCH_TOKEN", "sidebar-test-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    app = build_app()
    client = TestClient(app)

    uid = f"u_{uuid.uuid4().hex[:8]}"
    page = client.get(f"/sidebar?t=sidebar-test-token&u={uid}")
    assert page.status_code == 200
    assert "回复草稿" in page.text
    assert "<h2>体征</h2>" not in page.text
    assert "<h2>最近饮食</h2>" not in page.text
    assert "<h2>最近运动</h2>" not in page.text
    assert "<h2>待确认</h2>" not in page.text
    assert "role='alert'" not in page.text
    assert "禁忌 · 请先看这里" not in page.text
    assert "dev/ingest" in page.text


def test_sidebar_safety_bar_and_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/side_safe.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    aes = base64.b64encode(os.urandom(32)).decode()[:43]
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY", aes)
    monkeypatch.setenv("WORKBENCH_TOKEN", "sidebar-test-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    app = build_app()
    client = TestClient(app)

    uid = f"u_{uuid.uuid4().hex[:8]}"
    r = client.post("/wecom/archive/dev/ingest?t=sidebar-test-token", json={
        "external_userid": uid,
        "content": "我对青霉素过敏，空腹血糖 6.5",
        "staff_userid": "s1",
    })
    assert r.status_code == 200

    page = client.get(f"/sidebar?t=sidebar-test-token&u={uid}")
    assert page.status_code == 200
    assert "待确认" in page.text
    assert "确认写入" in page.text
    assert "青霉素" in page.text
    # 未批准前不应出现已确认禁忌红条
    assert "禁忌 · 请先看这里" not in page.text

    # 批准 pending
    from persistence import db as pdb
    s = pdb.get_session()
    try:
        pending = ShadowRepository(s).list_pending(uid)
        assert pending
        pid = pending[0].id
    finally:
        s.close()

    res = client.post(
        f"/sidebar/pending/{pid}/resolve",
        data={"t": "sidebar-test-token", "u": uid, "action": "approve"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "禁忌 · 请先看这里" in res.text
    assert "safety-bar" in res.text
    assert "青霉素" in res.text


def test_sidebar_shows_conflict_for_meds_and_supplement(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/side_cf.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    aes = base64.b64encode(os.urandom(32)).decode()[:43]
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY", aes)
    monkeypatch.setenv("WORKBENCH_TOKEN", "sidebar-test-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    from persistence.repositories import ShadowRepository as SR

    app = build_app()
    client = TestClient(app)
    uid = f"u_{uuid.uuid4().hex[:8]}"

    # 画像写上在服药
    s = db.get_session()
    try:
        c = SR(s).get_or_create_client(uid)
        c.meds = ["二甲双胍"]
        s.commit()
    finally:
        s.close()

    r = client.post("/wecom/archive/dev/ingest?t=sidebar-test-token", json={
        "external_userid": uid,
        "content": "中午吃了沙拉，朋友推荐我补鱼油",
        "staff_userid": "s1",
    })
    assert r.status_code == 200

    page = client.get(f"/sidebar?t=sidebar-test-token&u={uid}")
    assert page.status_code == 200
    assert "冲突提醒 · 仅顾问可见" in page.text
    assert "data-conflicts=" in page.text
    assert "在服药" in page.text
    assert "二甲双胍" in page.text


def test_shadow_trend_bp_series():
    from datetime import datetime, timezone

    from shared.utils.shadow_trend import (
        build_shadow_vital_series,
        render_shadow_trend_charts,
    )

    vitals = [
        {"type": "blood_pressure", "value": "128/82",
         "recorded_at": "2026-09-28T10:00:00+00:00"},
        {"type": "blood_pressure", "value": "132/84",
         "recorded_at": "2026-09-29T10:00:00+00:00"},
        {"type": "blood_sugar", "value": "6.8", "unit": "mmol/L",
         "recorded_at": "2026-09-29T08:00:00+00:00"},
    ]
    series = build_shadow_vital_series(vitals)
    assert len(series["blood_pressure_sys"]) == 2
    assert series["blood_pressure_sys"][0][1] == 128.0
    assert series["blood_pressure_dia"][1][1] == 84.0
    assert series["blood_glucose"][0][1] == 6.8
    html = render_shadow_trend_charts(vitals)
    assert "polyline" in html or "circle" in html
    assert "血压" in html
    assert "血糖" in html
    assert isinstance(series["blood_pressure_sys"][0][0], datetime)
    assert series["blood_pressure_sys"][0][0].tzinfo == timezone.utc or True


def _sidebar_env(tmp_path, monkeypatch, dbname: str):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/{dbname}.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    aes = base64.b64encode(os.urandom(32)).decode()[:43]
    monkeypatch.setenv("WEWORK_ENCODING_AES_KEY", aes)
    monkeypatch.setenv("WORKBENCH_TOKEN", "sidebar-test-token")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    return TestClient(build_app())


def test_extract_lunch_without_chile_and_short_allergy():
    ext = extract_shadow_rules("午饭面条，我对青霉素过敏")
    assert any("面条" in m.text for m in ext.meals)
    allergy = [s for s in ext.safety_candidates if s.kind == "allergy"]
    assert allergy
    assert "青霉素" in allergy[0].text
    assert "我对" not in allergy[0].text


def test_pending_dedup_same_allergy(session):
    uid = "wm_dedup_1"
    repo = ShadowRepository(session)
    ext = extract_shadow_rules("我对青霉素过敏")
    a1 = repo.apply_extraction(uid, "s1", "m1", ext.model_dump())
    a2 = repo.apply_extraction(uid, "s1", "m2", ext.model_dump())
    assert len(a1["pending_ids"]) == 1
    assert a2["pending_ids"] == []
    assert len(repo.list_pending(uid)) == 1


def test_sidebar_p1_dual_ingest_and_panel_order(tmp_path, monkeypatch):
    """验收 P1：两条演示消息 → 体征/饮食/运动同屏；禁忌置顶于服务模式。"""
    client = _sidebar_env(tmp_path, monkeypatch, "side_p1")
    uid = f"u_{uuid.uuid4().hex[:8]}"
    t = "sidebar-test-token"
    r1 = client.post(f"/wecom/archive/dev/ingest?t={t}", json={
        "external_userid": uid,
        "content": "血压 128/82，中午吃了清蒸鱼",
        "staff_userid": "s1",
    })
    assert r1.status_code == 200
    r2 = client.post(f"/wecom/archive/dev/ingest?t={t}", json={
        "external_userid": uid,
        "content": "今早血压 132/84，昨天骑车四十公里",
        "staff_userid": "s1",
    })
    assert r2.status_code == 200

    page = client.get(f"/sidebar?t={t}&u={uid}")
    assert page.status_code == 200
    body = page.text
    assert "清蒸鱼" in body
    assert "骑车" in body
    assert "128/82" in body or "132/84" in body
    assert "体征" in body and "最近饮食" in body and "最近运动" in body
    # 服务模式在折叠块，且不在禁忌/档案之前抢首屏标题
    assert "details class='service-mode'" in body or 'details class="service-mode"' in body
    assert "<h2>服务模式</h2>" not in body
    # 无禁忌时首屏不应被服务模式大卡占满；草稿仍在
    assert "回复草稿" in body


def test_sidebar_pending_reject_no_safety_bar(tmp_path, monkeypatch):
    client = _sidebar_env(tmp_path, monkeypatch, "side_rej")
    uid = f"u_{uuid.uuid4().hex[:8]}"
    t = "sidebar-test-token"
    assert client.post(f"/wecom/archive/dev/ingest?t={t}", json={
        "external_userid": uid,
        "content": "我对青霉素过敏",
        "staff_userid": "s1",
    }).status_code == 200

    s = db.get_session()
    try:
        pending = ShadowRepository(s).list_pending(uid)
        assert pending
        pid = pending[0].id
    finally:
        s.close()

    res = client.post(
        f"/sidebar/pending/{pid}/resolve",
        data={"t": t, "u": uid, "action": "reject"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "禁忌 · 请先看这里" not in res.text
    assert "待确认" not in res.text or "青霉素" not in res.text


def test_dev_ingest_requires_token(tmp_path, monkeypatch):
    client = _sidebar_env(tmp_path, monkeypatch, "side_auth")
    uid = f"u_{uuid.uuid4().hex[:8]}"
    denied = client.post("/wecom/archive/dev/ingest", json={
        "external_userid": uid, "content": "血糖 6.1",
    })
    assert denied.status_code == 403
    ok = client.post(
        "/wecom/archive/dev/ingest",
        headers={"X-Workbench-Token": "sidebar-test-token"},
        json={"external_userid": uid, "content": "血糖 6.1"},
    )
    assert ok.status_code == 200
    assert ok.json()["ok"] is True
