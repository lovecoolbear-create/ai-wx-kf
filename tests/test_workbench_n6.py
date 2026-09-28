"""N6 知识库管理测试

验收标准：知识条目 CRUD → 保存时自动 embedding 入库。
"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import ClientRepository, KnowledgeRepository
from workbench.routes import create_workbench_router

TOKEN = "n6-token"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n6_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def test_kb_page_renders(env):
    resp = env.get(f"/workbench/kb?t={TOKEN}")
    assert resp.status_code == 200
    assert "知识库管理" in resp.text
    assert "新增知识条目" in resp.text


def test_kb_add_stores_embedding(env):
    resp = env.post(
        f"/workbench/kb/add?t={TOKEN}",
        data={"title": "糖尿病饮食原则", "content": "控制碳水，少食多餐"},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    items = KnowledgeRepository(s).list_all()
    s.close()
    assert len(items) == 1
    it = items[0]
    assert it.title == "糖尿病饮食原则"
    assert it.category == "general"  # 默认通识
    assert it.embedding is not None
    assert len(it.embedding) == 64  # 本地向量维度固定


def test_kb_category_stored_and_shown(env):
    resp = env.post(
        f"/workbench/kb/add?t={TOKEN}",
        data={"title": "退费政策", "content": "购买7天内可申请退费",
              "category": "faq", "tags": "退费,服务"},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    it = KnowledgeRepository(s).list_all()[0]
    s.close()
    assert it.category == "faq"
    assert it.tags == "退费,服务"
    page = env.get(f"/workbench/kb?t={TOKEN}")
    assert "高频FAQ/服务流程" in page.text  # 分类标签渲染


def test_kb_add_requires_fields(env):
    resp = env.post(
        f"/workbench/kb/add?t={TOKEN}",
        data={"title": "", "content": ""}, follow_redirects=False)
    assert resp.status_code == 200          # 回表单带错误
    assert "必填" in resp.text
    s = db.get_session()
    assert KnowledgeRepository(s).list_all() == []
    s.close()


def test_kb_edit_and_delete(env):
    s = db.get_session()
    it = KnowledgeRepository(s).add("标题A", "内容A")
    kid = it.id
    s.close()
    env.post(
        f"/workbench/kb/edit?t={TOKEN}",
        data={"kid": str(kid), "title": "标题B", "content": "内容B"})
    s = db.get_session()
    upd = KnowledgeRepository(s).get(kid)
    assert upd.title == "标题B"
    assert len(upd.embedding) == 64
    s.close()
    env.post(f"/workbench/kb/delete?t={TOKEN}", data={"kid": str(kid)})
    s = db.get_session()
    assert KnowledgeRepository(s).get(kid) is None
    s.close()
