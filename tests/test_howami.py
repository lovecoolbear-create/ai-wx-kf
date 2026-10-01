"""「我最近怎么样」用档草稿测试"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from ai_platform.shadow.howami import build_howami_draft, generate_howami, slice_recent
from persistence import db
from persistence.repositories import AdviceDraftRepository, ShadowRepository


def test_build_howami_empty():
    text = build_howami_draft({"vitals": [], "meals": [], "safety": []})
    assert "没有足够" in text


def test_build_howami_with_facts():
    text = build_howami_draft({
        "vitals": [
            {"type": "blood_pressure", "value": "138/86", "unit": "mmHg"},
            {"type": "blood_sugar", "value": "7.8", "unit": "mmol/L"},
        ],
        "meals": [{"text": "牛肉面", "features": ["高碳水"]}],
        "safety": [{"kind": "allergy", "text": "青霉素过敏"}],
    })
    assert "138/86" in text
    assert "7.8" in text
    assert "牛肉面" in text
    assert "青霉素" in text
    assert "不是诊断" in text


def test_slice_drops_old():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    recent = {"type": "blood_pressure", "value": "128/82",
              "recorded_at": (now - timedelta(days=2)).isoformat(timespec="seconds")}
    ancient = {"type": "blood_pressure", "value": "200/120",
               "recorded_at": (now - timedelta(days=40)).isoformat(timespec="seconds")}
    sliced = slice_recent({"vitals": [ancient, recent], "meals": [], "safety": []})
    vals = [v["value"] for v in sliced["vitals"]]
    assert "128/82" in vals
    assert "200/120" not in vals


def test_generate_howami_gated_passthrough():
    r = generate_howami({
        "vitals": [{"type": "blood_pressure", "value": "128/82", "unit": "mmHg"}],
        "meals": [], "safety": [],
    })
    assert "128/82" in r["draft"]
    assert r["slice"]["vitals_n"] == 1


def test_sidebar_howami_flow(tmp_path, monkeypatch):
    import base64
    import os

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/howami.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "howami-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    client = TestClient(app := build_app())
    uid = f"u_{uuid.uuid4().hex[:8]}"

    client.post("/wecom/archive/dev/ingest?t=howami-token", json={
        "external_userid": uid,
        "content": "今晚血压 132/84，中午吃了番茄炒蛋",
    })
    r = client.post("/sidebar/howami", data={"t": "howami-token", "u": uid},
                    follow_redirects=False)
    assert r.status_code == 303

    page = client.get(f"/sidebar?t=howami-token&u={uid}")
    assert page.status_code == 200
    assert "132/84" in page.text
    assert "番茄炒蛋" in page.text
    assert "复制草稿" in page.text
    assert "生成「我最近怎么样」" in page.text
    assert "details class='service-mode'" in page.text or 'details class="service-mode"' in page.text

    # 确认已落 AdviceDraft
    session = db.get_session()
    try:
        d = AdviceDraftRepository(session).latest_howami(uid)
        assert d is not None
        assert "不是诊断" in d.draft_text or "近 14 天" in d.draft_text
    finally:
        session.close()
