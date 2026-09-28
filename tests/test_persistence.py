"""持久层单元测试：建表 / 档案 / 打卡落库 / 去重 / 告警（SQLite 内存库）"""
from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from persistence import models
from persistence.repositories import (
    AlertRepository, ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.schemas.understanding import ExtractedData
from ai_platform.safety_gate.gate import NormalizedMetric


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


class TestClientRepository:
    def test_get_or_create_idempotent(self, session):
        repo = ClientRepository(session)
        c1 = repo.get_or_create("user_a", "kf_1")
        c2 = repo.get_or_create("user_a", "kf_1")
        assert c1.id == c2.id
        assert c1.profile_completeness == 0.0  # 新档案四项皆空

    def test_completeness_recompute(self, session):
        repo = ClientRepository(session)
        c = repo.get_or_create("user_b", "kf_1")
        c.age, c.gender = 45, "male"
        assert c.recompute_completeness() == 0.5
        c.tags = ["糖尿病"]
        c.tags_confirmed = True   # 完备度看「确认」而非「非空」（确认无慢病也算）
        c.meds_confirmed = True
        assert c.recompute_completeness() == 1.0


class TestRecordRepository:
    def test_save_and_dedup(self, session):
        client = ClientRepository(session).get_or_create("user_c", "kf_1")
        repo = RecordRepository(session)
        ex = ExtractedData()
        nm = [NormalizedMetric(type="blood_glucose", value=7.8, unit="mmol/L",
                               raw_value=7.8, raw_unit="mmol/L")]
        r1 = repo.save_input(client.id, "空腹血糖7.8", ex, nm, 0.95, msgid="m1")
        assert r1.id is not None
        assert r1.metrics[0]["value"] == 7.8
        assert repo.already_saved("m1") is True
        assert repo.already_saved("m2") is False
        assert repo.already_saved("") is False  # 空 msgid 不去重


class TestMessageLogAndAlert:
    def test_log_both_directions(self, session):
        repo = MessageLogRepository(session)
        repo.log("kf_1", "user_d", "in", "你好")
        repo.log("kf_1", "user_d", "out", "你好！", gate_action="allow",
                 confidence=1.0, model="qwen-max")
        logs = session.query(models.MessageLog).all()
        assert len(logs) == 2
        assert logs[1].gate_action == "allow"

    def test_raise_alerts(self, session):
        AlertRepository(session).raise_alerts(
            "kf_1", "user_e", ["CRITICAL_HYPOGLYCEMIA"],
            ["critical_value", "blood_glucose=3.2mmol/L"], "血糖3.2")
        rows = session.query(models.AlertLog).all()
        assert len(rows) == 1
        assert rows[0].flag == "CRITICAL_HYPOGLYCEMIA"
        assert rows[0].status == "open"
