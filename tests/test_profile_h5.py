"""S9 客户自填画像 H5 测试：签名、表单提交、完备度更新、关键词入口"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.routes import router as h5_router
from h5.sign import sign_uid, verify_uid
from persistence import db
from persistence.models import ClientProfile
from persistence.repositories import ClientRepository

KF = "kf_test"
USER = "u_profile"


@pytest.fixture()
def env_db(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_h5_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://test.example.com")
    db.reset_for_tests()
    db.init_db()
    yield workdir


@pytest.fixture()
def client(env_db):
    app = FastAPI()
    app.include_router(h5_router)
    return TestClient(app)


def profile() -> ClientProfile:
    s = db.get_session()
    try:
        return s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == USER))
    finally:
        s.close()


# ---------- 签名 ----------

def test_sign_roundtrip():
    sig = sign_uid(USER)
    assert verify_uid(USER, sig)
    assert not verify_uid(USER, sig[:-1] + ("0" if sig[-1] != "0" else "1"))
    assert not verify_uid("other_user", sig)


# ---------- H5 页面 ----------

def test_form_requires_valid_sig(client):
    assert client.get("/h5/profile").status_code == 403
    assert client.get(f"/h5/profile?u={USER}&sig=bad").status_code == 403
    assert client.get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}").status_code == 200


def test_submit_full_profile(client):
    resp = client.post(
        f"/h5/profile?u={USER}&sig={sign_uid(USER)}",
        data={"age": "45", "gender": "男", "tags": ["糖尿病", "高血压"],
              "meds": "二甲双胍、缬沙坦"})
    assert resp.status_code == 200
    assert "100%" in resp.text
    p = profile()
    assert p.age == 45 and p.gender == "男"
    assert set(p.tags) == {"糖尿病", "高血压"}
    assert p.meds == ["二甲双胍", "缬沙坦"]
    assert p.profile_completeness == 1.0


def test_submit_none_confirmed_also_complete(client):
    """确认无慢病、无用药同样算完备（不是没填）"""
    resp = client.post(
        f"/h5/profile?u={USER}&sig={sign_uid(USER)}",
        data={"age": "30", "gender": "女", "tags_none": "1", "meds_none": "1"})
    assert "100%" in resp.text
    p = profile()
    assert p.tags == [] and p.tags_confirmed
    assert p.meds == [] and p.meds_confirmed
    assert p.profile_completeness == 1.0


def test_submit_partial_completeness(client):
    resp = client.post(
        f"/h5/profile?u={USER}&sig={sign_uid(USER)}",
        data={"age": "60"})
    assert "25%" in resp.text  # 只填了年龄


def test_bad_age_ignored(client):
    resp = client.post(
        f"/h5/profile?u={USER}&sig={sign_uid(USER)}",
        data={"age": "999", "gender": "男"})
    assert resp.status_code == 200
    assert profile().age is None


# ---------- 管道关键词入口 ----------

def test_keyword_sends_signed_link(env_db, monkeypatch):
    class FakeKf:
        def __init__(self):
            self.sent = []

        def trans_service_state(self, *a, **k):
            pass

        def send_text(self, u, k, c):
            self.sent.append(c)

        def get_media(self, m):
            raise NotImplementedError

    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput

    class _Qa:
        def understand(self, *args, **kwargs):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="qa", qa_subtype="lifestyle",
                    extracted_data=ExtractedData(),
                    draft_reply="理解层先看过。",
                    risk_flags=["NONE"],
                ),
                parse_error=False, model="stub", raw="")

    kf = FakeKf()
    pipe = KfPipeline(kf=kf, understander=_Qa(),
                      cursor_store=CursorStore(Path(env_db) / "c.json"))

    n = {"i": 0}

    def say(text: str) -> None:
        n["i"] += 1

        async def _go():
            await pipe._process_msg(KF, {
                "msgtype": "text", "origin": 3, "external_userid": USER,
                "msgid": f"m{n['i']}", "text": {"content": text}})
            await pipe.debouncer.flush_all()

        asyncio.run(_go())

    say("完善资料")  # 未授权：只提示授权，不给链接
    assert "/h5/profile" not in kf.sent[-1]
    say("同意")
    kf.sent.clear()
    say("完善资料")
    assert "/h5/profile?u=" in kf.sent[-1]
    assert "sig=" in kf.sent[-1]
