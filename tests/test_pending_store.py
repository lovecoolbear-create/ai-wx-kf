"""挂起态落库：重启 / 多 worker 不丢，TTL 过期即消失，pydantic 值可还原。"""
from __future__ import annotations

import tempfile
from datetime import timedelta

import pytest

from persistence import db, pending_store
from persistence.pending_store import PendingStore
from shared.schemas.understanding import ExtractedData, Metric

KEY = ("kf_p", "u_p")


@pytest.fixture()
def fresh_db(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_pending_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    yield


def test_dict_semantics(fresh_db):
    s = PendingStore("t")
    assert KEY not in s and s.get(KEY) is None
    s[KEY] = {"kind": "diet", "diet_item": "米饭"}
    assert KEY in s and s[KEY]["diet_item"] == "米饭"
    assert len(s) == 1 and list(s) == [KEY]
    assert s.pop(KEY)["kind"] == "diet"
    assert s.pop(KEY, None) is None and KEY not in s


def test_survives_new_instance_like_restart_or_other_worker(fresh_db):
    PendingStore("overwrite")[KEY] = {"record_id": 3, "new_value": 71.0}
    other = PendingStore("overwrite")      # 另一个进程/重启后的新实例
    assert other[KEY]["new_value"] == 71.0
    assert other.pop(KEY)["record_id"] == 3
    assert PendingStore("overwrite").pop(KEY) is None   # 只有一个 worker 拿到


def test_namespaces_isolated(fresh_db):
    PendingStore("a")[KEY] = {"x": 1}
    assert KEY not in PendingStore("b")


def test_ttl_expiry(fresh_db, monkeypatch):
    s = PendingStore("t", ttl_seconds=60)
    s[KEY] = {"x": 1}
    base = pending_store._now()
    monkeypatch.setattr(pending_store, "_now", lambda: base + timedelta(seconds=61))
    assert KEY not in s
    assert s.pop(KEY) is None
    s2 = PendingStore("t", ttl_seconds=60)
    monkeypatch.setattr(pending_store, "_now", lambda: base)
    s2[("k", "u2")] = {"y": 2}
    monkeypatch.setattr(pending_store, "_now", lambda: base + timedelta(seconds=120))
    assert s2.purge_expired() == 1


def test_pop_expired_keeps_live_row(fresh_db, monkeypatch):
    s = PendingStore("lab_compare", ttl_seconds=600)
    s[KEY] = {"raw_text": "对比"}
    assert s.pop_expired(KEY) is None
    assert s[KEY]["raw_text"] == "对比"
    base = pending_store._now()
    monkeypatch.setattr(pending_store, "_now", lambda: base + timedelta(seconds=601))
    got = s.pop_expired(KEY)
    assert got["raw_text"] == "对比"
    assert s.pop_expired(KEY) is None
    assert s.get(KEY) is None


def test_pydantic_roundtrip(fresh_db):
    ex = ExtractedData(metrics=[Metric(type="weight", value=70, unit="kg")],
                       diet=[], symptoms=[])
    PendingStore("overwrite")[KEY] = {"save_kwargs": {
        "extracted": ex, "normalized_metrics": [Metric(type="weight", value=70, unit="kg")],
        "msgid": "m1"}}
    got = PendingStore("overwrite")[KEY]["save_kwargs"]
    assert isinstance(got["extracted"], ExtractedData)
    assert got["extracted"].metrics[0].value == 70
    assert isinstance(got["normalized_metrics"][0], Metric)


def test_pipeline_uses_persistent_store():
    from gateway import pipeline
    src = open(pipeline.__file__, encoding="utf-8").read()
    for ns in ("overwrite", "confirm", "report_identity", "lab_compare"):
        assert f'PendingStore("{ns}"' in src or f"PendingStore(\n            \"{ns}\"" in src


def test_dataclass_roundtrip(fresh_db):
    from ai_platform.safety_gate.gate import NormalizedMetric
    nm = NormalizedMetric(type="weight", value=70.0, unit="kg",
                          raw_value=70.0, raw_unit="kg")
    PendingStore("overwrite")[KEY] = {"save_kwargs": {"normalized_metrics": [nm]}}
    got = PendingStore("overwrite")[KEY]["save_kwargs"]["normalized_metrics"][0]
    assert got == nm


def test_load_cls_whitelist():
    from persistence.pending_store import _load_cls
    # 白名单内：ExtractedData
    cls = _load_cls("shared.schemas.understanding:ExtractedData")
    assert cls.__name__ == "ExtractedData"
    import pytest
    with pytest.raises(ValueError, match="白名单"):
        _load_cls("os:system")


# ---- 每日清理过期行（purge_all_expired / run_daily_purge / install_daily_purge）----

def _age(namespace, key, seconds_ago):
    from persistence.models import PendingState
    s = db.get_session()
    try:
        row = s.get(PendingState, (namespace, key[0], key[1]))
        row.expires_at = pending_store._now() - timedelta(seconds=seconds_ago)
        s.commit()
    finally:
        s.close()


def _count_rows():
    from sqlalchemy import func, select
    from persistence.models import PendingState
    s = db.get_session()
    try:
        return s.scalar(select(func.count()).select_from(PendingState))
    finally:
        s.close()


def test_purge_all_expired_across_namespaces_keeps_live(fresh_db):
    a, b = PendingStore("overwrite"), PendingStore("confirm")
    a[KEY] = {"x": 1}
    b[KEY] = {"x": 2}
    a[("kf_p", "live")] = {"x": 3}
    _age("overwrite", KEY, 10)
    _age("confirm", KEY, 10)
    assert _count_rows() == 3
    assert pending_store.purge_all_expired() == 2
    assert _count_rows() == 1 and a[("kf_p", "live")]["x"] == 3
    assert pending_store.purge_all_expired() == 0   # 幂等：第二个 worker 删到 0 行


def test_purge_expired_method_scoped_to_namespace(fresh_db):
    a, b = PendingStore("overwrite"), PendingStore("confirm")
    a[KEY] = {"x": 1}
    b[KEY] = {"x": 2}
    _age("overwrite", KEY, 10)
    _age("confirm", KEY, 10)
    assert a.purge_expired() == 1
    assert _count_rows() == 1


def test_run_daily_purge_loops_and_survives_errors(fresh_db, monkeypatch):
    import asyncio

    calls = []

    def fake():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
        return 0

    monkeypatch.setattr(pending_store, "purge_all_expired", fake)

    async def go():
        t = asyncio.create_task(pending_store.run_daily_purge(interval=0.01, first_delay=0))
        while len(calls) < 3:
            await asyncio.sleep(0.005)
        t.cancel()

    asyncio.run(go())
    assert len(calls) >= 3   # 第一次异常后循环仍继续


def test_install_daily_purge_starts_and_stops_with_app(fresh_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    PendingStore("overwrite")[KEY] = {"x": 1}
    _age("overwrite", KEY, 10)
    import inspect
    # 用 0 延迟的版本验证接线（生产默认启动 5 分钟后首次清理）
    orig = pending_store.run_daily_purge
    monkeypatch.setattr(pending_store, "run_daily_purge",
                        lambda: orig(interval=3600, first_delay=0))
    assert inspect.iscoroutinefunction(orig)
    app = FastAPI()
    pending_store.install_daily_purge(app)
    import time
    with TestClient(app):
        for _ in range(100):
            if _count_rows() == 0:
                break
            time.sleep(0.02)
    assert _count_rows() == 0


def test_gateway_main_wires_daily_purge():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "gateway/webhook/main.py").read_text()
    assert "install_daily_purge(app)" in src
