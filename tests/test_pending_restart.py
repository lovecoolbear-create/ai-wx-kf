"""重启/多 worker：挂起态在库里，新 pipeline 实例能接上。"""
from tests.test_dup_and_state import (  # noqa: F401
    FakeKf, KfPipeline, QueueUnderstander, _records, _say, env,
)


def test_overwrite_pending_survives_restart(env):
    """挂起态在库里：换一个 pipeline 实例（模拟重启/另一个 worker）仍能接上「覆盖」"""
    pipe, kf, u = env
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    assert "覆盖" in kf.sent[-1]
    kf2 = FakeKf()
    pipe2 = KfPipeline(kf=kf2, understander=QueueUnderstander([]),
                       cursor_store=pipe.cursors)
    _say(pipe2, "覆盖", "m3")
    recs = _records()
    assert len(recs) == 1 and recs[0].metrics[0]["value"] == 71.0


def test_overwrite_expired_asks_to_restate(env, monkeypatch):
    """挂起过期后回「覆盖」：提示重报，不静默丢数、不改旧记录。"""
    from datetime import timedelta
    from persistence import pending_store as ps
    pipe, kf, u = env
    _say(pipe, "今天体重70", "m1")
    _say(pipe, "今天体重71", "m2")
    assert "覆盖" in kf.sent[-1]
    # 快进超过 overwrite TTL（24h）
    base = ps._now()
    monkeypatch.setattr(ps, "_now", lambda: base + timedelta(hours=25))
    _say(pipe, "覆盖", "m3")
    assert "过期" in kf.sent[-1] or "再发一次" in kf.sent[-1]
    recs = _records()
    assert len(recs) == 1 and recs[0].metrics[0]["value"] == 70.0
