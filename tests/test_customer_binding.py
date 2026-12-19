"""客户身份绑定：专属码、散户、认领加锁、不改绑、顾问只看自己的客户和散户。"""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace
from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai_platform.safety_gate import templates
from persistence import db, models
from persistence.repositories import ClientRepository
from shared.constants.redlines import input_redline_kind
from shared.constants.service_mode import MODE_ADVISOR_BOUND, MODE_SELF
from shared.utils.customer_entry import (
    admit_entry, advisor_scene, entry_welcome, ownership_reply,
)
from shared.utils.portrait import build_portrait_facts
from workbench.routes import create_workbench_router

TOKEN = "bind-token"


def _repo_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/bind.db")
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    db.reset_for_tests()
    db.init_db()
    return db.get_session()


def test_advisor_qr_creates_and_binds(tmp_path, monkeypatch):
    """扫顾问专属码：没有档案就创建，并绑到该顾问。"""
    session = _repo_db(tmp_path, monkeypatch)
    try:
        result = admit_entry(ClientRepository(session), "u_new", "kf1", "DaXiong")
        client = result["client"]
        assert result["via"] == "advisor_qr"
        assert result["outcome"] == "bound"
        assert client.service_mode == MODE_ADVISOR_BOUND
        assert client.bound_advisor_userid == "DaXiong"
        assert client.advisor_bound_at is not None
    finally:
        session.close()
        db.reset_for_tests()


def test_walk_in_direct_entry_has_no_advisor(tmp_path, monkeypatch):
    """没有专属码直接进来：建档为散户，不挂顾问。已有归属不被清掉。"""
    session = _repo_db(tmp_path, monkeypatch)
    try:
        repo = ClientRepository(session)
        created = admit_entry(repo, "u_walk", "kf1", "")
        assert created["via"] == "walk_in"
        assert created["client"].service_mode == MODE_SELF
        assert not (created["client"].bound_advisor_userid or "").strip()

        admit_entry(repo, "u_keep", "kf1", "DaXiong")
        again = admit_entry(repo, "u_keep", "kf1", None)
        assert again["client"].bound_advisor_userid == "DaXiong"
        assert again["client"].service_mode == MODE_ADVISOR_BOUND
    finally:
        session.close()
        db.reset_for_tests()


def test_walk_in_scan_can_bind_and_bound_scan_does_not_rebind(tmp_path, monkeypatch):
    """散户扫顾问码可以绑定；已绑定客户扫别人的码不改绑。"""
    session = _repo_db(tmp_path, monkeypatch)
    try:
        repo = ClientRepository(session)
        admit_entry(repo, "u_free", "kf1", "")
        scanned = admit_entry(repo, "u_free", "kf1", "jin")
        assert scanned["outcome"] == "bound"
        assert scanned["client"].bound_advisor_userid == "jin"

        stolen = admit_entry(repo, "u_free", "kf1", "DaXiong")
        assert stolen["outcome"] == "kept_other"
        assert stolen["client"].bound_advisor_userid == "jin"
        assert stolen["client"].service_mode == MODE_ADVISOR_BOUND
        assert "不会改绑" in entry_welcome("advisor_qr", "kept_other")
    finally:
        session.close()
        db.reset_for_tests()


def test_unknown_scene_stays_walk_in(tmp_path, monkeypatch):
    """白名单外的场景值不当成专属码，客户仍是散户。"""
    session = _repo_db(tmp_path, monkeypatch)
    try:
        assert advisor_scene("attacker") is None
        result = admit_entry(
            ClientRepository(session), "u_bad", "kf1", "attacker")
        assert result["via"] == "walk_in"
        assert not (result["client"].bound_advisor_userid or "").strip()
    finally:
        session.close()
        db.reset_for_tests()


def test_claim_lock_duplicate(tmp_path, monkeypatch):
    """重复认领：先认领的留下，后来者不能抢走，本人再认领也不改时间归属。"""
    session = _repo_db(tmp_path, monkeypatch)
    try:
        repo = ClientRepository(session)
        repo.ensure_walk_in("u_free", "kf1")
        first, outcome = repo.claim_walk_in("u_free", "kf1", "DaXiong", create=False)
        assert outcome == "bound"
        stamped = first.advisor_bound_at
        second, again = repo.claim_walk_in("u_free", "kf1", "jin", create=False)
        assert again == "kept_other"
        assert second.bound_advisor_userid == "DaXiong"
        assert second.advisor_bound_at == stamped
        third, mine = repo.claim_walk_in("u_free", "kf1", "DaXiong", create=False)
        assert mine == "already_mine"
        assert third.bound_advisor_userid == "DaXiong"
        assert third.advisor_bound_at == stamped
    finally:
        session.close()
        db.reset_for_tests()


def test_claim_lock_concurrent(tmp_path):
    """两个顾问同时认领同一散户，只有一个写入成功。"""
    engine = create_engine(
        f"sqlite:///{tmp_path}/race.db",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    setup = Session()
    ClientRepository(setup).ensure_walk_in("u_free", "kf1")
    setup.close()

    barrier = threading.Barrier(2)
    found = []
    guard = threading.Lock()

    def worker(advisor: str) -> None:
        session = Session()
        try:
            barrier.wait(5)
            _client, outcome = ClientRepository(session).claim_walk_in(
                "u_free", "kf1", advisor, create=False)
            with guard:
                found.append((advisor, outcome))
        finally:
            session.close()

    threads = [
        threading.Thread(target=worker, args=("DaXiong",)),
        threading.Thread(target=worker, args=("jin",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(found) == 2
    outcomes = {advisor: outcome for advisor, outcome in found}
    assert sorted(outcomes) == ["DaXiong", "jin"]
    assert sorted(outcomes.values()) == ["bound", "kept_other"]
    winner = next(advisor for advisor, outcome in found if outcome == "bound")
    check = Session()
    try:
        row = ClientRepository(check).get_by_external_userid("u_free")
        assert row.bound_advisor_userid == winner
        assert row.service_mode == MODE_ADVISOR_BOUND
    finally:
        check.close()


def test_claim_missing_does_not_create(tmp_path, monkeypatch):
    session = _repo_db(tmp_path, monkeypatch)
    try:
        client, outcome = ClientRepository(session).claim_walk_in(
            "ghost", "kf1", "DaXiong", create=False)
        assert client is None and outcome == "missing"
        assert ClientRepository(session).get_by_external_userid("ghost") is None
    finally:
        session.close()
        db.reset_for_tests()


def test_portrait_states_ownership():
    bound = build_portrait_facts(
        SimpleNamespace(
            age=None, gender=None, tags=[], meds=[],
            profile_completeness=0, service_mode="advisor_bound",
            bound_advisor_userid="DaXiong", consented_at=None))
    assert bound["ownership"] == "advisor"
    assert "归属顾问 DaXiong" in bound["summary_line"]
    walk = build_portrait_facts(
        SimpleNamespace(
            age=None, gender=None, tags=[], meds=[],
            profile_completeness=0, service_mode="self",
            bound_advisor_userid=None, consented_at=None))
    assert walk["ownership"] == "walk_in"
    assert "归属 散户" in walk["summary_line"]
    assert ownership_reply(
        "我的顾问是谁",
        SimpleNamespace(bound_advisor_userid="DaXiong"),
    ) == "档案记在顾问 DaXiong 名下。日常记账仍可以在这里进行。"
    assert "散户" in ownership_reply(
        "我有顾问吗", SimpleNamespace(bound_advisor_userid=""))
    assert ownership_reply("帮我找顾问", SimpleNamespace(
        bound_advisor_userid="DaXiong")) is None


def test_entry_copy_does_not_relax_redlines():
    """进线话术不诊断、不开方。问药、问诊断的红线仍在。"""
    for text in (
        entry_welcome("advisor_qr", "bound"),
        entry_welcome("advisor_qr", "kept_other"),
        entry_welcome("walk_in", "walk_in"),
    ):
        assert "处方" not in text
        assert "诊断为" not in text
        assert "已转交" not in text
    assert "不能为您调整处方" in templates.REDLINE_DRUG_REPLY
    assert "我无法为您下结论" in templates.REDLINE_DIAGNOSIS_REPLY
    assert input_redline_kind("这个药怎么吃") == "drug"
    assert input_redline_kind("我这是不是糖尿病") == "diagnosis"


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []
        self.welcomes: list[tuple[str, str]] = []

    def trans_service_state(self, *args, **kwargs):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def send_msg_on_event(self, code, content):
        self.welcomes.append((code, content))


def _pipe(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/pipe.db")
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    db.reset_for_tests()
    from gateway.pipeline import CursorStore, KfPipeline
    from ai_platform.understand.understander import Understander
    kf = _FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""
    pipe = KfPipeline(kf=kf, understander=understander,
                      cursor_store=CursorStore(tmp_path / "c.json"))
    return pipe, kf


def _event(user: str, scene: str, msgid: str) -> dict:
    return {
        "msgtype": "event",
        "origin": 4,
        "external_userid": user,
        "msgid": msgid,
        "send_time": int(time.time()),
        "event": {
            "event_type": "enter_session",
            "scene": scene,
            "welcome_code": "WELCOME",
            "open_kfid": "kf1",
            "external_userid": user,
        },
    }


def _say(pipe, user: str, text: str, msgid: str) -> None:
    asyncio.run(pipe._process_msg("kf1", {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": text},
    }))


def _profile(user: str):
    session = db.get_session()
    try:
        return ClientRepository(session).get_by_external_userid(user)
    finally:
        session.close()


def test_qr_enter_session_binds_and_first_chat_guides_profile(tmp_path, monkeypatch):
    """进线事件按专属码绑定；首次同意后引导建档，并答得出归属。"""
    pipe, kf = _pipe(tmp_path, monkeypatch)
    try:
        asyncio.run(pipe._process_msg("kf1", _event("u_qr", "DaXiong", "e1")))
        row = _profile("u_qr")
        assert row.bound_advisor_userid == "DaXiong"
        assert row.service_mode == MODE_ADVISOR_BOUND
        assert kf.welcomes and "专属码" in kf.welcomes[0][1]
        assert "完善档案" in kf.welcomes[0][1]

        _say(pipe, "u_qr", "同意", "m1")
        assert any("顾问名下" in text and "/h5/profile?u=" in text
                   for text in kf.sent)
        _say(pipe, "u_qr", "我的顾问是谁", "m2")
        assert "DaXiong" in kf.sent[-1]
        assert "散户" not in kf.sent[-1]
    finally:
        db.reset_for_tests()


def test_direct_message_is_walk_in_and_guides_profile(tmp_path, monkeypatch):
    pipe, kf = _pipe(tmp_path, monkeypatch)
    try:
        _say(pipe, "u_in", "你好", "m1")
        row = _profile("u_in")
        assert row.service_mode == MODE_SELF
        assert not (row.bound_advisor_userid or "").strip()
        _say(pipe, "u_in", "同意", "m2")
        assert any("没有顾问归属" in text and "完善健康档案" in text
                   for text in kf.sent)
        _say(pipe, "u_in", "我有顾问吗", "m3")
        assert "散户" in kf.sent[-1]
    finally:
        db.reset_for_tests()


def test_pipeline_rescan_does_not_rebind(tmp_path, monkeypatch):
    pipe, _kf = _pipe(tmp_path, monkeypatch)
    try:
        asyncio.run(pipe._process_msg("kf1", _event("u_keep", "DaXiong", "e1")))
        asyncio.run(pipe._process_msg("kf1", _event("u_keep", "jin", "e2")))
        row = _profile("u_keep")
        assert row.bound_advisor_userid == "DaXiong"
    finally:
        db.reset_for_tests()


def test_pipeline_walk_in_then_advisor_qr_binds(tmp_path, monkeypatch):
    pipe, _kf = _pipe(tmp_path, monkeypatch)
    try:
        asyncio.run(pipe._process_msg("kf1", _event("u_later", "", "e1")))
        row = _profile("u_later")
        assert not (row.bound_advisor_userid or "").strip()
        asyncio.run(pipe._process_msg("kf1", _event("u_later", "jin", "e2")))
        row = _profile("u_later")
        assert row.bound_advisor_userid == "jin"
        assert row.service_mode == MODE_ADVISOR_BOUND
    finally:
        db.reset_for_tests()


def _workbench(monkeypatch, kf=None):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def fake_session():
        return Session()

    monkeypatch.setattr("workbench.routes.get_session", fake_session)
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.setenv("ADVISOR_AUTH", "legacy")
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN, kf=kf))
    return app, Session


def test_advisor_cannot_see_other_advisors_client(monkeypatch):
    """顾问只看自己的客户和散户，看不到别人的客户。"""
    app, Session = _workbench(monkeypatch)
    session = Session()
    ClientRepository(session).get_or_create("u_dx", "kf")
    ClientRepository(session).get_or_create("u_jin", "kf")
    ClientRepository(session).get_or_create("u_free", "kf")
    ClientRepository(session).bind_advisor("u_dx", "kf", "DaXiong")
    ClientRepository(session).bind_advisor("u_jin", "kf", "jin")
    ClientRepository(session).set_nickname("u_dx", "熊客户")
    ClientRepository(session).set_nickname("u_jin", "金客户")
    ClientRepository(session).set_nickname("u_free", "散户甲")
    session.close()
    client = TestClient(app)
    page = client.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert page.status_code == 200
    assert "熊客户" in page.text
    assert "散户甲" in page.text
    assert "散户" in page.text
    assert "金客户" not in page.text
    denied = client.get(f"/workbench/client?t={TOKEN}&advisor=DaXiong&u=u_jin")
    assert denied.status_code == 403


def test_workbench_claim_cannot_steal(monkeypatch):
    app, Session = _workbench(monkeypatch)
    session = Session()
    ClientRepository(session).get_or_create("u_free", "kf")
    session.close()
    client = TestClient(app)
    first = client.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=DaXiong",
        data={"u": "u_free"}, follow_redirects=False)
    second = client.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=jin",
        data={"u": "u_free"}, follow_redirects=False)
    assert first.status_code == 303
    assert second.status_code == 303
    assert "其他营养师" in unquote(second.headers.get("location") or "")
    session = Session()
    row = ClientRepository(session).get_by_external_userid("u_free")
    assert row.bound_advisor_userid == "DaXiong"
    session.close()


def test_advisor_qr_page_shows_own_scene(monkeypatch):
    class Kf:
        def list_kf_accounts(self):
            return [{"open_kfid": "wk1", "name": "客服"}]

        def add_contact_way(self, open_kfid, scene):
            assert open_kfid == "wk1"
            return f"https://work.weixin.qq.com/kfid/wk1?enc_scene={scene}"

    import workbench.routes as routes
    routes._CONTACT_WAY_URL.clear()
    app, _session = _workbench(monkeypatch, kf=Kf())
    client = TestClient(app)
    page = client.get(f"/workbench/my-qr?t={TOKEN}&advisor=DaXiong")
    assert page.status_code == 200
    assert "顾问专属二维码" in page.text
    assert "id='advisor-scene'>DaXiong" in page.text
    assert "enc_scene=DaXiong" in page.text
    assert "enc_scene=jin" not in page.text
    routes._CONTACT_WAY_URL.clear()


def test_multiple_kf_accounts_are_not_auto_picked(monkeypatch):
    class Kf:
        def list_kf_accounts(self):
            return [{"open_kfid": "wk1"}, {"open_kfid": "wk2"}]

        def add_contact_way(self, open_kfid, scene):
            raise AssertionError("不应代选客服账号")

    import workbench.routes as routes
    routes._CONTACT_WAY_URL.clear()
    app, _session = _workbench(monkeypatch, kf=Kf())
    page = TestClient(app).get(f"/workbench/my-qr?t={TOKEN}&advisor=DaXiong")
    assert "id='advisor-scene'>DaXiong" in page.text
    assert "不代选" in page.text
    assert "work.weixin.qq.com" not in page.text


def test_platform_login_has_no_registration(monkeypatch):
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.delenv("ADVISOR_AUTH", raising=False)
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    page = TestClient(app).get("/workbench/clients?t=" + TOKEN)
    assert page.status_code == 403
    assert "通过企业微信登录" in page.text
    assert "不做注册" in page.text
    assert "注册账号" not in page.text
    assert "password" not in page.text.lower()
