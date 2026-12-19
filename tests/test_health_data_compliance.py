"""健康数据合规：授权留痕、保留期、删除导出、审计、第三方字段。"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.compliance import (
    cascade_delete_client, execute_delete, export_client_data,
    request_delete, run_retention_job, withdraw_consent,
)
from persistence.models import (
    AlertLog, AuditLog, ClientProfile, ConsentRecord, HealthRecord,
    MessageLog, RetentionJobLog,
)
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.utils.llm_privacy import dumps_for_llm, payload_has_identity, sanitize_for_llm
from shared.utils.privacy_intent import (
    is_delete_confirm, is_delete_request, is_export_request, is_withdraw_request,
)

KF = "kf_priv"
USER = "u_priv"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/priv.db")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    db.reset_for_tests()
    from ai_platform.understand.understander import Understander
    kf = FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""
    pipe = KfPipeline(kf=kf, understander=understander,
                      cursor_store=CursorStore(tmp_path / "c.json"))
    return pipe, kf


def say(pipe, text, user=USER):
    msg = {"msgtype": "text", "origin": 3, "external_userid": user,
           "msgid": f"m_{abs(hash(text)) % 10**8}", "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))


def _profile(uid=USER):
    s = db.get_session()
    try:
        return s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == uid))
    finally:
        s.close()


def test_first_message_shows_notice_with_required_disclosures(env):
    pipe, kf = env
    say(pipe, "你好")
    notice = kf.sent[-1]
    assert notice == sm.CONSENT_NOTICE
    assert "收集内容" in notice
    assert "绑定的顾问" in notice
    assert "保留 2 年" in notice
    assert "停止服务" in notice
    assert _profile().consented_at is None
    s = db.get_session()
    try:
        assert s.scalars(select(HealthRecord)).all() == []
        assert s.scalars(select(MessageLog)).all() == []
    finally:
        s.close()


def test_consent_records_time_version_channel(env):
    pipe, kf = env
    say(pipe, "同意")
    p = _profile()
    assert p.consented_at is not None
    assert p.consent_version == sm.CONSENT_VERSION
    assert p.consent_channel in ("kf_walk_in", "kf")
    s = db.get_session()
    try:
        rows = s.scalars(select(ConsentRecord).where(
            ConsentRecord.external_userid == USER)).all()
        assert len(rows) == 1
        assert rows[0].action == "grant"
        assert rows[0].version == sm.CONSENT_VERSION
        assert rows[0].channel == p.consent_channel
        audits = s.scalars(select(AuditLog).where(
            AuditLog.action == "consent_grant")).all()
        assert audits
    finally:
        s.close()
    assert any("顾问" in t or "档案" in t for t in kf.sent)


def test_customer_withdraw_stops_collection(env):
    pipe, kf = env
    say(pipe, "同意")
    say(pipe, "停止服务")
    assert kf.sent[-1] == sm.WITHDRAW_DONE
    p = _profile()
    assert p.consented_at is None
    assert p.consent_withdrawn_at is not None
    say(pipe, "空腹血糖 6.2")
    assert kf.sent[-1] in (sm.CONSENT_NOTICE, sm.CONSENT_REQUIRED)
    s = db.get_session()
    try:
        assert s.scalars(select(HealthRecord)).all() == []
        actions = [r.action for r in s.scalars(select(ConsentRecord)).all()]
        assert "withdraw" in actions
    finally:
        s.close()


def test_advisor_disable_withdraws_consent(env):
    pipe, kf = env
    say(pipe, "同意")
    s = db.get_session()
    try:
        withdraw_consent(
            s, USER, KF, channel="advisor_workbench",
            reason="advisor_disable", actor="DaXiong")
    finally:
        s.close()
    p = _profile()
    assert p.consented_at is None
    assert p.service_disabled_at is not None
    say(pipe, "今天吃了沙拉")
    assert "同意" in kf.sent[-1] or kf.sent[-1] == sm.CONSENT_NOTICE


def test_export_and_delete_cascade(env):
    pipe, kf = env
    say(pipe, "同意")
    s = db.get_session()
    try:
        client = ClientRepository(s).get_by_external_userid(USER)
        s.add(HealthRecord(
            client_id=client.id, raw_text="血糖 6.1",
            metrics=[{"type": "blood_glucose", "value": 6.1, "unit": "mmol/L"}]))
        s.commit()
        s.add(AlertLog(
            external_userid=USER, open_kfid=KF, flag="CRITICAL_TEST",
            detail="x", raw_text="x"))
        s.add(MessageLog(
            open_kfid=KF, external_userid=USER, direction="in", content="hi"))
        s.commit()
        payload = export_client_data(s, USER)
        assert payload["profile"]["external_userid"] == USER
        assert payload["records"]
        assert payload["alerts"]
    finally:
        s.close()

    say(pipe, "导出我的数据")
    assert "/h5/export?u=" in kf.sent[-1]

    say(pipe, "删除我的数据")
    assert kf.sent[-1] == sm.DELETE_CONFIRM_PROMPT
    say(pipe, "确认删除我的数据")
    assert "删除已完成" in kf.sent[-1]
    s = db.get_session()
    try:
        assert ClientRepository(s).get_by_external_userid(USER) is None
        assert s.scalars(select(HealthRecord)).all() == []
        assert s.scalars(select(AlertLog)).all() == []
        leftover_msgs = [
            m for m in s.scalars(select(MessageLog)).all()
            if m.external_userid == USER]
        assert leftover_msgs == []
        done = [a for a in s.scalars(select(AuditLog)).all()
                if a.action == "delete_done"]
        assert done
    finally:
        s.close()


def test_unbind_keeps_data_on_platform(env):
    pipe, kf = env
    say(pipe, "同意")
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        repo.bind_advisor(USER, KF, "DaXiong")
        client = repo.get_by_external_userid(USER)
        s.add(HealthRecord(
            client_id=client.id, raw_text="体重 60",
            metrics=[{"type": "weight", "value": 60, "unit": "kg"}]))
        s.commit()
        repo.unbind_advisor(USER, KF)
        again = repo.get_by_external_userid(USER)
        assert again is not None
        assert not (again.bound_advisor_userid or "").strip()
        recs = list(s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == again.id)))
        assert recs
        n = repo.release_advisor_clients("DaXiong")
        assert n == 0
        repo.bind_advisor(USER, KF, "jin")
        n = repo.release_advisor_clients("jin")
        assert n == 1
        left = repo.get_by_external_userid(USER)
        assert left is not None
        assert not (left.bound_advisor_userid or "").strip()
        assert list(s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == left.id)))
    finally:
        s.close()


def test_retention_anonymizes_old_rows_and_logs_job(env):
    pipe, kf = env
    say(pipe, "同意")
    s = db.get_session()
    try:
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=800)
        client = ClientRepository(s).get_by_external_userid(USER)
        client.nickname = "张三"
        client.updated_at = old
        client.created_at = old
        client.consented_at = old
        for msg in s.scalars(select(MessageLog).where(
                MessageLog.external_userid == USER)):
            msg.created_at = old
        s.add(MessageLog(
            open_kfid=KF, external_userid=USER, direction="in",
            content="旧对话", created_at=old))
        rec = HealthRecord(
            client_id=client.id, raw_text="旧血糖 6.0",
            metrics=[{"type": "blood_glucose", "value": 6.0}],
            created_at=old)
        s.add(rec)
        s.commit()
        result = run_retention_job(s)
        assert result["anonymized_clients"] >= 1
        logs = s.scalars(select(RetentionJobLog)).all()
        assert logs
        refreshed = s.scalar(select(ClientProfile).where(
            ClientProfile.id == client.id))
        assert refreshed.nickname is None
        assert (refreshed.external_userid or "").startswith("anon_")
        msg = s.scalars(select(MessageLog)).all()[-1]
        assert (msg.external_userid or "").startswith("anon_")
        old_rec = s.get(HealthRecord, rec.id)
        assert old_rec.raw_text == "[已匿名化]"
    finally:
        s.close()


def test_llm_payload_drops_identity_fields():
    raw = {
        "client_id": "wm_external_123",
        "nickname": "张三",
        "patient_name": "李四",
        "age": 40,
        "note": "身份证 110101199001011234 电话 13800138000",
        "health": {"metrics": {"blood_glucose": 6.1}},
    }
    clean = sanitize_for_llm(raw)
    assert "client_id" not in clean
    assert "nickname" not in clean
    assert "patient_name" not in clean
    assert clean["age"] == 40
    blob = dumps_for_llm(raw)
    assert "张三" not in blob
    assert "李四" not in blob
    assert "wm_external_123" not in blob
    assert "110101199001011234" not in blob
    assert "13800138000" not in blob
    assert "6.1" in blob
    assert payload_has_identity(raw) is True
    assert payload_has_identity(clean) is False


def test_privacy_intent_strict_match():
    assert is_withdraw_request("停止服务")
    assert is_export_request("导出我的数据")
    assert is_delete_request("删除我的数据")
    assert is_delete_confirm("确认删除我的数据")
    assert not is_delete_request("删除这条血糖")
    assert not is_withdraw_request("不要停止服务吗")


def test_backup_drill_records_result(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_KEY", "0123456789abcdef")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/drill.db")
    db.reset_for_tests()
    from persistence.db import init_db
    init_db()
    src = tmp_path / "src.db"
    import sqlite3
    conn = sqlite3.connect(str(src))
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.commit()
    conn.close()
    from scripts.encrypted_backup import restore_drill
    detail = restore_drill(src)
    assert "tables=" in detail
    from persistence.compliance import record_backup_drill
    from persistence.models import BackupDrillLog
    s = db.get_session()
    try:
        record_backup_drill(s, kind="drill", ok=True, detail=detail)
        rows = s.scalars(select(BackupDrillLog)).all()
        assert rows and rows[0].ok is True
    finally:
        s.close()
        db.reset_for_tests()


def test_h5_export_requires_signature(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/h5.db")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    db.reset_for_tests()
    from fastapi.testclient import TestClient
    from gateway.webhook.main import build_app
    from h5.sign import sign_uid
    client = TestClient(build_app())
    bad = client.get("/h5/export?u=u_priv&sig=deadbeef")
    assert bad.status_code == 403
    s = db.get_session()
    try:
        ClientRepository(s).get_or_create("u_priv", KF)
        ClientRepository(s).set_consent("u_priv", KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    ok = client.get(f"/h5/export?u=u_priv&sig={sign_uid('u_priv')}")
    assert ok.status_code == 200
    body = ok.json()
    assert body["profile"]["external_userid"] == "u_priv"
    db.reset_for_tests()
