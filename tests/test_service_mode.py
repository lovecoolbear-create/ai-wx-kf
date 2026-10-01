"""ADR-005 服务模式绑定"""
from __future__ import annotations

from persistence import db
from persistence.repositories import ClientRepository
from shared.constants.service_mode import MODE_ADVISOR_BOUND, MODE_SELF


def test_bind_unbind_advisor(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/mode.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        c = repo.get_or_create("wm_user_1", "kf1")
        assert (c.service_mode or MODE_SELF) == MODE_SELF
        c2 = repo.bind_advisor("wm_user_1", "kf1", "advisor_zhang")
        assert c2.service_mode == MODE_ADVISOR_BOUND
        assert c2.bound_advisor_userid == "advisor_zhang"
        assert c2.advisor_bound_at is not None
        c3 = repo.unbind_advisor("wm_user_1", "kf1")
        assert c3.service_mode == MODE_SELF
        assert c3.bound_advisor_userid is None
    finally:
        s.close()
        db.reset_for_tests()
