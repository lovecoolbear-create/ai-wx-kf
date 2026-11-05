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


# 反序列化类白名单（安全边界，别图省事删掉）。
#
# 为什么有：pending_state.payload 里的 pydantic 模型 / dataclass 带着
# "模块:类名" 标签存库，读回时按标签 import 并实例化。若不设白名单，
# 谁能写这张表谁就能让进程 import 任意模块。所以只放行本仓库已知的包前缀。
#
# 报错 "pending_store: 拒绝加载未白名单类型 xxx.yyy:Zzz" 是什么意思：
#   某处往 PendingStore 里存了一个新类型（pydantic BaseModel 或 dataclass），
#   它所在模块不在下面任一前缀下，写入成功了，但读回时被拒。
#   表现为该用户的挂起态读不出来（覆盖/确认/身份分流流程中断）。
#
# 新增存储类型时怎么办（二选一）：
#   1. 首选：把值转成纯 dict / list / str / 数字再存（不用改白名单）；
#   2. 确需存模型实例：确认该类在本仓库内、构造无副作用，再把它所在包的前缀
#      （以 "." 结尾，如 "shared.schemas."）加到下面，并在 tests/test_pending_store.py
#      补一条存取往返用例。不要加第三方包或过宽的前缀（如 "shared."、""）。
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

    def pop_expired(self, key, default=None):
        """仅当这一行已经过期时删除并返回 payload。

        还没到期、或本来就没有：原样留着，返回 default。
        和 pop 一样用 updated_at 抢删，避免两个 worker 各发一次过期提示。
        """
        kf, uid = self._split(key)
        session = db.get_session()
        try:
            row = self._row(session, key)
            if row is None or row.expires_at > _now():
                return default
            payload = row.payload
            res = session.execute(delete(PendingState).where(
                PendingState.namespace == self.namespace,
                PendingState.open_kfid == kf,
                PendingState.external_userid == uid,
                PendingState.updated_at == row.updated_at))
            session.commit()
            if res.rowcount == 0:
                return default
            return _decode(payload)
        finally:
            session.close()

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
        """删本 namespace 下已过期的行。"""
        return purge_all_expired(namespace=self.namespace)


def purge_all_expired(namespace: str | None = None) -> int:
    """删已过期挂起行（默认跨所有 namespace），返回删除条数。

    读路径本来就懒过期（读到过期行即删），这里清的是"从此再没被读到"的行，
    防止 pending_state 无限堆积。单条 DELETE ... WHERE expires_at <= now，
    幂等：多 worker 同时跑最多是第二个删到 0 行；对未过期行（含刚续期的）无影响。
    """
    session = db.get_session()
    try:
        stmt = delete(PendingState).where(PendingState.expires_at <= _now())
        if namespace is not None:
            stmt = stmt.where(PendingState.namespace == namespace)
        res = session.execute(stmt)
        session.commit()
        return res.rowcount or 0
    finally:
        session.close()


PURGE_INTERVAL_SECONDS = 24 * 3600
_PURGE_FIRST_DELAY_SECONDS = 300


async def run_daily_purge(interval: float = PURGE_INTERVAL_SECONDS,
                          first_delay: float = _PURGE_FIRST_DELAY_SECONDS) -> None:
    """后台循环：启动后 first_delay 秒清一次，此后每 interval 秒清一次。

    DB 调用放线程池，不阻塞事件循环；单次失败只记日志不退出循环。
    多 worker 各自跑一份也安全（见 purge_all_expired 的幂等说明）。
    """
    import asyncio
    import logging

    log = logging.getLogger("pending_store")
    await asyncio.sleep(first_delay)
    while True:
        try:
            n = await asyncio.to_thread(purge_all_expired)
            log.info("pending_state 定时清理：删除过期行 %d 条", n)
        except Exception:  # noqa: BLE001 — 清理失败不能拖垮服务
            log.exception("pending_state 定时清理失败")
        await asyncio.sleep(interval)


def install_daily_purge(app) -> None:
    """包住 FastAPI app 的 lifespan：服务启动时起每日清理任务，关闭时取消。

    当前 Starlette 已移除 on_event/add_event_handler，所以这里在原 lifespan
    外面套一层，原有 lifespan（如有）照常执行。
    """
    import asyncio
    import contextlib

    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        task = asyncio.create_task(run_daily_purge())
        try:
            async with inner(a) as state:
                yield state
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app.router.lifespan_context = lifespan
