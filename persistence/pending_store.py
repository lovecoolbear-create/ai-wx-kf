"""挂起态持久化：dict 兼容接口，背后是 pending_state 表（带 TTL）。

pipeline 里原来的 ``self._pending_xxx: dict[(open_kfid, uid), dict]`` 直接换成
``PendingStore("xxx")``，读写语义不变（get / [] / in / pop / 赋值）。

注意：取出的是副本，原地改完必须重新赋值（pipeline 现有写法都会回写）。
值里的 pydantic 模型 / dataclass（如 save_kwargs.extracted、normalized_metrics）会带类型标签序列化，读回时还原。
"""
from __future__ import annotations

import dataclasses
import importlib
from collections.abc import MutableMapping
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from pydantic import BaseModel
from sqlalchemy import delete, select

from . import db
from .models import PendingState

DEFAULT_TTL_SECONDS = 24 * 3600
_MODEL_TAG = "__pydantic__"
_DC_TAG = "__dataclass__"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _encode(value: Any) -> Any:
    if isinstance(value, BaseModel):
        cls = type(value)
        return {_MODEL_TAG: f"{cls.__module__}:{cls.__qualname__}",
                "data": value.model_dump(mode="json")}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        cls = type(value)
        return {_DC_TAG: f"{cls.__module__}:{cls.__qualname__}",
                "data": {f.name: _encode(getattr(value, f.name))
                         for f in dataclasses.fields(value)}}
    if isinstance(value, dict):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


# 反序列化只允许本仓库已知模块，防止 payload 里塞任意 import 路径。
_ALLOWED_CLS_PREFIXES = (
    "shared.schemas.",
    "ai_platform.safety_gate.",
    "persistence.",
)


def _load_cls(tag: str) -> Any:
    mod, _, name = tag.partition(":")
    if not any(mod == p.rstrip(".") or mod.startswith(p) for p in _ALLOWED_CLS_PREFIXES):
        raise ValueError(f"pending_store: 拒绝加载未白名单类型 {tag}")
    cls: Any = importlib.import_module(mod)
    for part in name.split("."):
        cls = getattr(cls, part)
    return cls


def _decode(value: Any) -> Any:
    if isinstance(value, dict):
        tag = value.get(_MODEL_TAG)
        if isinstance(tag, str) and set(value) == {_MODEL_TAG, "data"}:
            return _load_cls(tag).model_validate(value["data"])
        tag = value.get(_DC_TAG)
        if isinstance(tag, str) and set(value) == {_DC_TAG, "data"}:
            return _load_cls(tag)(**_decode(value["data"]))
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


class PendingStore(MutableMapping):
    """key = (open_kfid, external_userid)；value = 可 JSON 化的 dict。"""

    def __init__(self, namespace: str, ttl_seconds: int = DEFAULT_TTL_SECONDS):
        self.namespace = namespace
        self.ttl = timedelta(seconds=ttl_seconds)

    @staticmethod
    def _split(key: tuple[str, str]) -> tuple[str, str]:
        open_kfid, uid = key
        return str(open_kfid or ""), str(uid or "")

    def _row(self, session, key):
        kf, uid = self._split(key)
        return session.get(PendingState, (self.namespace, kf, uid))

    def __getitem__(self, key):
        session = db.get_session()
        try:
            row = self._row(session, key)
            if row is None:
                raise KeyError(key)
            if row.expires_at <= _now():
                session.delete(row)
                session.commit()
                raise KeyError(key)
            return _decode(row.payload)
        finally:
            session.close()

    def __setitem__(self, key, value) -> None:
        kf, uid = self._split(key)
        session = db.get_session()
        try:
            row = self._row(session, key)
            now = _now()
            if row is None:
                row = PendingState(namespace=self.namespace, open_kfid=kf,
                                   external_userid=uid)
                session.add(row)
            row.payload = _encode(dict(value))
            row.expires_at = now + self.ttl
            row.updated_at = now
            session.commit()
        finally:
            session.close()

    def __delitem__(self, key) -> None:
        if self.pop(key, None) is None:
            raise KeyError(key)

    def pop(self, key, default=None):  # type: ignore[override]
        """取出并删除。只有真正删到行的那个 worker 拿到值，避免多 worker 重复处理。"""
        kf, uid = self._split(key)
        session = db.get_session()
        try:
            row = self._row(session, key)
            if row is None:
                return default
            expired = row.expires_at <= _now()
            payload = row.payload
            res = session.execute(delete(PendingState).where(
                PendingState.namespace == self.namespace,
                PendingState.open_kfid == kf,
                PendingState.external_userid == uid,
                PendingState.updated_at == row.updated_at))
            session.commit()
            if expired or res.rowcount == 0:
                return default
            return _decode(payload)
        finally:
            session.close()

    def __iter__(self) -> Iterator[tuple[str, str]]:
        session = db.get_session()
        try:
            rows = session.scalars(select(PendingState).where(
                PendingState.namespace == self.namespace,
                PendingState.expires_at > _now())).all()
            return iter([(r.open_kfid, r.external_userid) for r in rows])
        finally:
            session.close()

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def purge_expired(self) -> int:
        session = db.get_session()
        try:
            res = session.execute(delete(PendingState).where(
                PendingState.namespace == self.namespace,
                PendingState.expires_at <= _now()))
            session.commit()
            return res.rowcount or 0
        finally:
            session.close()
