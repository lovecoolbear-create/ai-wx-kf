"""产品库：录入补充剂 → 客户方案勾选"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import ClientRepository, PlanRepository, ProductRepository
from workbench.routes import create_workbench_router

TOKEN = "prod-token"
UID = "wmProdUser0001"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_prod_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    ClientRepository(s).get_or_create(UID, "kf1")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


def test_product_crud_and_select_into_plan(env):
    # 录入产品
    r = env.post(f"/workbench/products/add?t={TOKEN}", data={
        "name": "鱼油", "default_dose": "1粒", "default_timing": "早餐后",
        "note": "随餐"}, follow_redirects=False)
    assert r.status_code == 303
    r = env.post(f"/workbench/products/add?t={TOKEN}", data={
        "name": "维生素D", "default_dose": "1粒", "default_timing": "晚饭后",
        "note": ""}, follow_redirects=False)
    assert r.status_code == 303

    page = env.get(f"/workbench/products?t={TOKEN}")
    assert "鱼油" in page.text and "维生素D" in page.text

    s = db.get_session()
    products = ProductRepository(s).list_all()
    assert len(products) == 2
    pid_fish = next(p.id for p in products if p.name == "鱼油")
    pid_vd = next(p.id for p in products if p.name == "维生素D")
    s.close()

    # 客户 360 可见勾选
    page = env.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert "从产品库勾选" in page.text
    assert "鱼油" in page.text

    # 勾选两个产品并改剂量（multipart 多值）
    r = env.post(
        f"/workbench/client/plan?t={TOKEN}",
        data={
            "u": UID,
            "action": "save",
            "title": "控糖营",
            "product_ids": [str(pid_fish), str(pid_vd)],
            f"dose_{pid_fish}": "2粒",
            f"timing_{pid_fish}": "早餐后",
            f"note_{pid_fish}": "随餐",
            f"dose_{pid_vd}": "1粒",
            f"timing_{pid_vd}": "晚饭后",
            "reminder_script": "今天补剂吃了吗？",
            "notes": "",
            "items_text": "",
        },
        follow_redirects=False)
    assert r.status_code == 303, r.text[:300]

    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(UID, "kf1")
        plan = PlanRepository(s).get_active(c.id)
        assert plan is not None
        assert len(plan.items) == 2
        by_name = {i["name"]: i for i in plan.items}
        assert by_name["鱼油"]["dose"] == "2粒"
        assert by_name["鱼油"]["product_id"] == pid_fish
        assert by_name["维生素D"]["product_id"] == pid_vd
    finally:
        s.close()


def test_pause_still_works(env):
    s = db.get_session()
    ProductRepository(s).add("铬", "1片", "早餐前", "")
    pid = ProductRepository(s).list_all()[0].id
    s.close()
    env.post(f"/workbench/client/plan?t={TOKEN}", data={
        "u": UID, "action": "save", "title": "方案",
        "product_ids": str(pid),
        f"dose_{pid}": "1片", f"timing_{pid}": "早餐前",
        "reminder_script": "吃了吗",
    }, follow_redirects=False)
    r = env.post(f"/workbench/client/plan?t={TOKEN}", data={
        "u": UID, "action": "pause"}, follow_redirects=False)
    assert r.status_code == 303
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(UID, "kf1")
        assert PlanRepository(s).get_active(c.id) is None
    finally:
        s.close()
