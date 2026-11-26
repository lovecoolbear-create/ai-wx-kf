"""企微 Bot 今日任务摘要（不调真实企微 API）"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ai_platform.shadow.advisor_bot import (
    advisor_userids_from_env, build_digest, push_daily_digest,
)
from persistence import models
from persistence.models import AlertLog
from persistence.repositories import ClientRepository


def test_legacy_dashboard_url_keeps_token(monkeypatch):
    monkeypatch.setenv("ADVISOR_AUTH", "legacy")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://landmill.com")
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    from ai_platform.shadow.advisor_bot import workbench_dashboard_url
    assert workbench_dashboard_url("DaXiong") == (
        "https://landmill.com/workbench/dashboard?t=tok&advisor=DaXiong")


def test_advisor_userids_parse(monkeypatch):
    monkeypatch.setenv("ADVISOR_USERIDS", "Alice, Bob|Carol")
    assert advisor_userids_from_env() == ["Alice", "Bob", "Carol"]


def test_build_digest_lists_tasks(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://landmill.com")
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    ClientRepository(s).get_or_create("u_bot", "kf")
    s.add(AlertLog(
        open_kfid="kf", external_userid="u_bot",
        flag="PLAN_MISS", detail="未吃", status="open"))
    s.commit()
    dig = build_digest(s, refresh=True)
    assert dig["open"] >= 1
    assert "今日任务" in dig["text"]
    assert "现在先做" in dig["text"]
    assert "landmill.com/workbench/dashboard" in dig["text"]
    assert dig["url"] == "https://landmill.com/workbench/dashboard"
    assert "t=" not in dig["url"]
    assert "tok" not in dig["text"]
    s.close()


def test_build_digest_filters_by_advisor(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://landmill.com")
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    mine = ClientRepository(s).get_or_create("u_mine", "kf")
    other = ClientRepository(s).get_or_create("u_other", "kf")
    unbound = ClientRepository(s).get_or_create("u_free", "kf")
    ClientRepository(s).bind_advisor("u_mine", "kf", "DaXiong")
    ClientRepository(s).bind_advisor("u_other", "kf", "jin")
    for uid in ("u_mine", "u_other", "u_free"):
        s.add(AlertLog(
            open_kfid="kf", external_userid=uid,
            flag="PLAN_MISS", detail="未吃", status="open"))
    s.commit()
    dig = build_digest(s, refresh=True, advisor_userid="DaXiong")
    assert "advisor=DaXiong" in dig["url"]
    # 自己的 + 未绑定；对方绑定客户不应出现
    assert dig["open"] == 2
    assert "u_mine" in dig["text"]
    assert "u_free" in dig["text"]
    assert "u_other" not in dig["text"]
    _ = mine, other, unbound
    s.close()


def test_push_skips_without_userids(monkeypatch):
    monkeypatch.delenv("ADVISOR_USERIDS", raising=False)
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()

    class Dummy:
        def send_text(self, *a, **k):
            raise AssertionError("should not send")

        def send_textcard(self, *a, **k):
            raise AssertionError("should not send")

    rep = push_daily_digest(s, Dummy(), userids=[])
    assert rep["skipped"] is True
    s.close()


def test_push_calls_app_client_per_advisor(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://landmill.com")
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    ClientRepository(s).get_or_create("u_bot2", "kf")
    s.commit()
    calls = []

    class Dummy:
        def send_textcard(self, touser, **kwargs):
            calls.append(("card", touser, kwargs))
            return {"errcode": 0}

        def send_text(self, touser, content):
            calls.append(("text", touser, content))
            return {"errcode": 0}

    rep = push_daily_digest(s, Dummy(), userids=["Blair", "jin"])
    assert rep["ok"] is True
    cards = [c for c in calls if c[0] == "card"]
    assert len(cards) == 2
    assert {c[1] for c in cards} == {"Blair", "jin"}
    assert "advisor=Blair" in cards[0][2]["url"] or "advisor=jin" in cards[0][2]["url"]
    s.close()
