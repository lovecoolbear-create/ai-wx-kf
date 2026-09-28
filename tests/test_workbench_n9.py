"""N9 AI回复库（回流黄金集）测试

验收标准：把 AI 回复收入回复库 → 进人审队列 → 回流黄金集 JSONL。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.models import MessageLog
from persistence.repositories import (
    ClientRepository, QualityReviewRepository)
from sqlalchemy import select
from workbench.routes import create_workbench_router

TOKEN = "n9-token"
UID = "wmN9testuser00001"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n9_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    c = ClientRepository(s).get_or_create(UID, "kf1")
    c.recompute_completeness(); s.commit()
    # 一条 AI 出站回复（可被标记）
    s.add(MessageLog(open_kfid="kf1", external_userid=UID, direction="out",
                     content="建议你可以多吃点甜食补充能量", created_at=datetime.utcnow()))
    # 一条客户来消息（不可被标记）
    s.add(MessageLog(open_kfid="kf1", external_userid=UID, direction="in",
                     content="我该吃什么", created_at=datetime.utcnow() - timedelta(minutes=5)))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def _out_id(env) -> int:
    s = db.get_session()
    m = s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID,
        MessageLog.direction == "out")).first()
    s.close()
    return m.id


def test_quality_page_renders(env):
    resp = env.get(f"/workbench/quality?t={TOKEN}")
    assert resp.status_code == 200
    assert "AI回复库" in resp.text
    assert "收入库" in resp.text
    assert "不会立刻让 AI 变好" in resp.text


def test_flag_ai_reply_creates_review(env):
    mid = _out_id(env)
    resp = env.post(
        f"/workbench/quality/flag?t={TOKEN}",
        data={"mid": str(mid), "reason": "建议不严谨"}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    reviews = QualityReviewRepository(s).list_all()
    s.close()
    assert len(reviews) == 1
    assert reviews[0].status == "draft"
    assert reviews[0].reason == "建议不严谨"
    assert reviews[0].golden_exported is True
    assert reviews[0].message_log_id == mid


def test_flag_inbound_rejected(env):
    # 标记客户来消息应被拒（flag 返回 None）
    s = db.get_session()
    in_id = s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID,
        MessageLog.direction == "in")).first().id
    s.close()
    resp = env.post(
        f"/workbench/quality/flag?t={TOKEN}",
        data={"mid": str(in_id), "reason": "x"}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    assert QualityReviewRepository(s).list_all() == []
    s.close()


def test_resolve_review(env):
    mid = _out_id(env)
    env.post(f"/workbench/quality/flag?t={TOKEN}",
             data={"mid": str(mid), "reason": "不好"})
    s = db.get_session()
    q = QualityReviewRepository(s).list_all("draft")[0]
    qid = q.id
    s.close()
    env.post(f"/workbench/quality/resolve?t={TOKEN}", data={"qid": str(qid)})
    s = db.get_session()
    qr = QualityReviewRepository(s).get(qid)
    s.close()
    assert qr.status == "resolved"
    assert qr.resolved_at is not None
