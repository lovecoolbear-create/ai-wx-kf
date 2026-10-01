"""情绪 / 生活场景轻量标签"""
from __future__ import annotations

import pytest

from shared.utils.life_context import infer_life_tags
from ai_platform.shadow.extractor import extract_shadow_rules
from persistence import db
from persistence.repositories import ShadowRepository


@pytest.fixture()
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/life.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    yield s
    s.close()
    db.reset_for_tests()


def test_infer_emotion_and_lifestyle():
    tags = infer_life_tags("这周压力好大，一直加班吃外卖")
    labels = {(t.kind, t.label) for t in tags}
    assert ("emotion", "压力大") in labels
    assert ("lifestyle", "加班") in labels
    assert ("lifestyle", "外卖多") in labels


def test_extract_shadow_includes_life_tags():
    ext = extract_shadow_rules("昨晚失眠了，明天要出差")
    assert any(e.label == "睡眠差" for e in ext.emotion)
    assert any(e.label == "出差" for e in ext.lifestyle)


def test_apply_life_tags_to_shadow(session):
    uid = "wm_life_1"
    ext = extract_shadow_rules("心情不错，自己做饭吃")
    repo = ShadowRepository(session)
    applied = repo.apply_extraction(uid, "s1", "m_life_1", ext.model_dump())
    assert applied.get("emotion_added", 0) >= 1
    assert applied.get("lifestyle_added", 0) >= 1
    shadow = repo.get_shadow(uid)
    assert any(e.get("label") == "心情不错" for e in shadow.get("emotion") or [])
    assert any(e.get("label") == "自厨" for e in shadow.get("lifestyle") or [])
    # 同标签去重
    applied2 = repo.apply_extraction(uid, "s1", "m_life_2", ext.model_dump())
    assert applied2.get("emotion_added", 0) == 0


def test_sidebar_shows_life_chips(tmp_path, monkeypatch):
    import base64
    import os
    import uuid

    from fastapi.testclient import TestClient

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/life_side.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "life-token")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    client = TestClient(build_app())
    uid = f"u_{uuid.uuid4().hex[:8]}"
    t = "life-token"
    r = client.post(f"/wecom/archive/dev/ingest?t={t}", json={
        "external_userid": uid,
        "content": "最近压力大，天天外卖",
    })
    assert r.status_code == 200
    page = client.get(f"/sidebar?t={t}&u={uid}")
    assert page.status_code == 200
    assert "情绪与状态" in page.text
    assert "压力大" in page.text
    assert "生活场景" in page.text
    assert "外卖多" in page.text
