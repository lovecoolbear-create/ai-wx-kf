"""5s 防抖合并器（已定稿方案：单 Key TTL + 延迟任务聚合）

行为：以 (open_kfid, external_userid) 为 Key 缓存批次；每条消息刷新 5s 倒计时；
倒计时内新消息追加并重置窗口；窗口静默结束 → 回调 on_flush(合并批次)。

Backend 协议两种实现：
- InMemoryBackend：单进程开发/测试用（asyncio 定时器）
- RedisBackend：生产用（SET key EX 5 + 键空间通知或轮询触发，本实现用键空间通知）
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional, Protocol


@dataclass
class BufferedMessage:
    type: str            # text | voice_asr | image
    content: str
    timestamp: float
    msg_id: str = ""


@dataclass
class MessageBatch:
    open_kfid: str
    external_userid: str
    messages: list[BufferedMessage] = field(default_factory=list)

    @property
    def merged_text(self) -> str:
        return "\n".join(m.content for m in self.messages)


class DebounceBackend(Protocol):
    async def append_and_refresh(self, key: str, msg: BufferedMessage, ttl: int) -> int:
        """追加消息并刷新 TTL，返回批次内消息数"""
        ...
    async def pop_all(self, key: str) -> list[BufferedMessage]:
        """取出并清空批次"""
        ...


class InMemoryBackend:
    """单进程实现：dict + 每条 Key 的到期时间戳"""

    def __init__(self):
        self._buffers: dict[str, list[BufferedMessage]] = {}
        self._expires: dict[str, float] = {}

    async def append_and_refresh(self, key: str, msg: BufferedMessage, ttl: int) -> int:
        buf = self._buffers.setdefault(key, [])
        buf.append(msg)
        self._expires[key] = time.monotonic() + ttl
        return len(buf)

    async def pop_all(self, key: str) -> list[BufferedMessage]:
        self._expires.pop(key, None)
        return self._buffers.pop(key, [])

    def expired_keys(self, now: float) -> list[str]:
        return [k for k, exp in self._expires.items() if exp <= now]


class RedisBackend:
    """生产实现：Redis List 存批次 + EX 刷新；到期检测由调用方轮询 expired 集合"""

    def __init__(self, redis_client, ttl: int = 5):
        import json
        self._r = redis_client
        self._ttl = ttl
        self._json = json

    def _k(self, key: str) -> str:
        return f"gateway:debounce:{key}"

    async def append_and_refresh(self, key: str, msg: BufferedMessage, ttl: int) -> int:
        k = self._k(key)
        payload = self._json.dumps(msg.__dict__, ensure_ascii=False)
        n = await self._r.rpush(k, payload)
        await self._r.expire(k, ttl)
        # 到期登记：score=到期时刻，轮询方按 score<=now 取出处理
        await self._r.zadd("gateway:debounce:expiring", {k: time.time() + ttl})
        return n

    async def pop_all(self, key: str) -> list[BufferedMessage]:
        k = self._k(key)
        items = await self._r.lrange(k, 0, -1)
        await self._r.delete(k)
        await self._r.zrem("gateway:debounce:expiring", k)
        return [BufferedMessage(**self._json.loads(i)) for i in items]


class Debouncer:
    """防抖合并器：消息进 → 5s 静默 → on_flush(MessageBatch)"""

    def __init__(
        self,
        backend: DebounceBackend,
        on_flush: Callable[[MessageBatch], Awaitable[None]],
        window_seconds: int = 5,
    ):
        self.backend = backend
        self.on_flush = on_flush
        self.window = window_seconds
        self._tasks: dict[str, asyncio.Task] = {}
        # 已经进入 on_flush 的 key。关停只取消还在睡觉的窗口，不砍正在跑的模型调用。
        self._flushing: set[str] = set()

    @staticmethod
    def make_key(open_kfid: str, external_userid: str) -> str:
        return f"{open_kfid}:{external_userid}"

    async def push(self, open_kfid: str, external_userid: str, msg: BufferedMessage) -> None:
        key = self.make_key(open_kfid, external_userid)
        await self.backend.append_and_refresh(key, msg, self.window)
        # 内存实现由内部定时器触发；Redis 实现由外部 sweeper 触发（见 sweep_once）
        if isinstance(self.backend, InMemoryBackend):
            old = self._tasks.get(key)
            if old and not old.done():
                old.cancel()
            self._tasks[key] = asyncio.create_task(self._flush_after(key, self.window))

    async def _flush_after(self, key: str, seconds: int) -> None:
        try:
            await asyncio.sleep(seconds)
            await self.flush(key)
        except asyncio.CancelledError:
            pass  # 窗口被新消息重置

    async def flush(self, key: str) -> Optional[MessageBatch]:
        self._flushing.add(key)
        try:
            msgs = await self.backend.pop_all(key)
            if not msgs:
                return None
            open_kfid, external_userid = key.split(":", 1)
            batch = MessageBatch(
                open_kfid=open_kfid, external_userid=external_userid, messages=msgs)
            await self.on_flush(batch)
            return batch
        finally:
            self._flushing.discard(key)

    async def flush_all(self, deadline: float | None = None) -> int:
        """立刻冲刷还在窗口里的批次。启动补拉和关停用，不等 5 秒静默。

        已经在 on_flush 里的批次等到模型调用结束，不取消。
        过了 deadline 就不再开新的批次，留给下次启动。
        """
        keys = set(self._tasks)
        buffers = getattr(self.backend, "_buffers", None)
        if isinstance(buffers, dict):
            keys.update(buffers)
        waiting: list[asyncio.Task] = []
        for key in list(self._tasks):
            task = self._tasks.pop(key, None)
            if task is None or task.done():
                continue
            if key not in self._flushing:
                task.cancel()
            waiting.append(task)
        if waiting:
            timeout = None
            if deadline is not None:
                timeout = max(0.0, deadline - time.monotonic())
            if timeout != 0:
                await asyncio.wait(waiting, timeout=timeout)
        n = 0
        for key in list(keys):
            if deadline is not None and time.monotonic() >= deadline:
                break
            if key in self._flushing:
                continue
            if await self.flush(key):
                n += 1
        return n

    async def sweep_once(self, redis_client=None) -> int:
        """Redis 模式下的到期清扫（由周期任务每秒调用）。返回冲刷批次数。"""
        if not isinstance(self.backend, RedisBackend) or redis_client is None:
            return 0
        now = time.time()
        keys = await redis_client.zrangebyscore("gateway:debounce:expiring", "-inf", now)
        count = 0
        for k in keys:
            key = k.replace("gateway:debounce:", "", 1)
            if await self.flush(key):
                count += 1
        return count
