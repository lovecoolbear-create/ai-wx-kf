"""微信昵称落库与展示名"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from persistence import models
from persistence.repositories import ClientRepository
from workbench.routes import _display_name


def test_apply_wecom_nicknames_and_display():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    repo = ClientRepository(s)
    c = repo.get_or_create("wmTestUserNickname01", "kf1")
    assert _display_name(c).startswith("wmTest")
    n = repo.apply_wecom_nicknames([{
        "external_userid": "wmTestUserNickname01",
        "nickname": "小明健康",
    }])
    assert n == 1
    s.refresh(c)
    assert c.nickname == "小明健康"
    assert _display_name(c) == "小明健康"
    # 同名不再重复更新
    assert repo.apply_wecom_nicknames([{
        "external_userid": "wmTestUserNickname01",
        "nickname": "小明健康",
    }]) == 0
    s.close()
