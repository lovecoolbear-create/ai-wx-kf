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
    for ns in ("overwrite", "confirm", "report_identity"):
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
