"""产品入库：文字解析 + 待确认草稿确认入库"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_platform.understand.product_ocr import (
    ProductExtraction, is_product_ingest_text, parse_product_text)
from persistence import db
from persistence.repositories import (
    ClientRepository, ProductDraftRepository, ProductRepository)
from workbench.routes import create_workbench_router

TOKEN = "prod-draft-token"
UID = "wmProdDraftUser01"


def test_parse_product_text():
    assert is_product_ingest_text("产品入库")
    assert is_product_ingest_text("请帮我录入产品")
    p = parse_product_text("产品入库：鱼油，1粒，早餐后")
    assert p is not None
    assert p.name == "鱼油"
    assert p.default_dose == "1粒"
    assert p.default_timing == "早餐后"
    assert parse_product_text("产品入库") is None


def test_product_draft_confirm_flow(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_pd_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    ClientRepository(s).get_or_create(UID, "kf1")
    draft = ProductDraftRepository(s).add(
        name="辅酶Q10", default_dose="1粒", default_timing="晚饭后",
        note="软胶囊", summary="识图", external_userid=UID, open_kfid="kf1")
    assert draft.status == "pending"
    assert len(ProductDraftRepository(s).list_pending()) == 1
    s.close()

    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    client = TestClient(app)

    page = client.get(f"/workbench/products?t={TOKEN}")
    assert "辅酶Q10" in page.text
    assert "识别待确认" in page.text

    r = client.post(
        f"/workbench/products/draft/confirm?t={TOKEN}",
        data={"did": str(draft.id), "name": "辅酶Q10",
              "default_dose": "2粒", "default_timing": "晚饭后",
              "note": "软胶囊"},
        follow_redirects=False)
    assert r.status_code == 303

    s = db.get_session()
    products = ProductRepository(s).list_all()
    assert any(p.name == "辅酶Q10" and p.default_dose == "2粒" for p in products)
    assert ProductDraftRepository(s).list_pending() == []
    s.close()


def test_product_ocr_parse_kind():
    from ai_platform.understand.product_ocr import ProductExtractor
    raw = ('{"doc_kind":"product","name":"优莎纳®维生素C片（成人）28片",'
           '"brand":"优莎纳","sku_code":"130","spec":"28片/瓶","price":"¥58.00",'
           '"category":"保健食品","health_function":"补充维生素C",'
           '"default_dose":"","default_timing":"","note":"","summary":"VC商品页"}')
    p = ProductExtractor._parse(raw)
    assert p is not None
    assert p.doc_kind == "product"
    assert p.name.startswith("优莎纳")
    assert p.sku_code == "130"
    assert p.spec == "28片/瓶"
    assert p.price == "58.00"
    assert p.category == "保健食品"
    assert p.health_function == "补充维生素C"


def test_workbench_product_upload(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_pu_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-key")
    db.reset_for_tests()
    db.init_db()

    class _FakeExt:
        available = True

        def extract(self, image_bytes):
            assert image_bytes == b"fake-jpeg"
            return ProductExtraction(
                doc_kind="product",
                name="优莎纳®维生素C片（成人）28片",
                brand="优莎纳", sku_code="130", spec="28片/瓶",
                price="58.00", category="保健食品",
                health_function="补充维生素C",
                summary="工作台上传识图")

    monkeypatch.setattr(
        "ai_platform.understand.product_ocr.ProductExtractor",
        lambda: _FakeExt())

    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    client = TestClient(app)

    page = client.get(f"/workbench/products?t={TOKEN}")
    assert "上传图片入库" in page.text
    assert 'enctype="multipart/form-data"' in page.text

    r = client.post(
        f"/workbench/products/upload?t={TOKEN}",
        files={"image": ("vc.jpg", b"fake-jpeg", "image/jpeg")},
        follow_redirects=False)
    assert r.status_code == 303
    from urllib.parse import unquote
    assert "已识别" in unquote(r.headers.get("location", ""))

    s = db.get_session()
    drafts = ProductDraftRepository(s).list_pending()
    assert len(drafts) == 1
    assert drafts[0].name.startswith("优莎纳")
    assert drafts[0].sku_code == "130"
    assert drafts[0].external_userid == "workbench"
    s.close()

