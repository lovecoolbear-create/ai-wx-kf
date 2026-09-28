"""48h 会话窗口状态机（微信客服 API 硬约束）

规则（ADR / 架构 v2.1.3）：
- 客户最后一条消息起 48h 内 = 窗口内：可自由推送（回执/周小结/月报）
- 超过 48h = 窗口外：禁止 API 主动触达，一切推送转人工（断录标签 → 营养师私信/外呼）
- 沉默 > 7 天：打 [断录] 标签进看板

存储协议两种实现：内存（测试/开发）/ Redis（生产）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol

WINDOW_SECONDS = 48 * 3600
DORMANT_SECONDS = 7 * 24 * 3600


class WindowState(str, Enum):
    INSIDE = "inside"    # 窗口内：可自动推送
    OUTSIDE = "outside"  # 窗口外：禁止自动触达，转人工
    DORMANT = "dormant"  # 沉默 >7 天：断录标签


@dataclass(frozen=True)
class WindowCheck:
    state: WindowState
    can_push: bool
    seconds_since_last_msg: float
    mark_dormant: bool  # 是否需要打断录标签


class WindowStore(Protocol):
    def get_last_msg_ts(self, open_kfid: str, external_userid: str) -> Optional[float]: ...
    def set_last_msg_ts(self, open_kfid: str, external_userid: str, ts: float) -> None: ...


class InMemoryWindowStore:
    def __init__(self):
        self._data: dict[str, float] = {}

    @staticmethod
    def _k(open_kfid: str, external_userid: str) -> str:
        return f"{open_kfid}:{external_userid}"

    def get_last_msg_ts(self, open_kfid: str, external_userid: str) -> Optional[float]:
        return self._data.get(self._k(open_kfid, external_userid))

    def set_last_msg_ts(self, open_kfid: str, external_userid: str, ts: float) -> None:
        self._data[self._k(open_kfid, external_userid)] = ts


class RedisWindowStore:
    def __init__(self, redis_client):
        self._r = redis_client

    @staticmethod
    def _k(open_kfid: str, external_userid: str) -> str:
        return f"gateway:window:{open_kfid}:{external_userid}"

    def get_last_msg_ts(self, open_kfid: str, external_userid: str) -> Optional[float]:
        v = self._r.get(self._k(open_kfid, external_userid))
        return float(v) if v is not None else None

    def set_last_msg_ts(self, open_kfid: str, external_userid: str, ts: float) -> None:
        # 无需 TTL：沉默客户也要保留时间戳用于断录判定
        self._r.set(self._k(open_kfid, external_userid), str(ts))


class WindowManager:
    def __init__(self, store: WindowStore):
        self.store = store

    def on_client_message(self, open_kfid: str, external_userid: str, ts: Optional[float] = None) -> None:
        """客户发消息：刷新窗口"""
        self.store.set_last_msg_ts(open_kfid, external_userid, ts or time.time())

    def check(self, open_kfid: str, external_userid: str, now: Optional[float] = None) -> WindowCheck:
        """推送前必查：窗口外一律禁止自动触达"""
        now = now or time.time()
        last = self.store.get_last_msg_ts(open_kfid, external_userid)
        if last is None:
            # 从未互动（仅授权未发消息）：视为窗口外，触达走 H5/人工
            return WindowCheck(WindowState.OUTSIDE, False, float("inf"), False)
        elapsed = now - last
        if elapsed <= WINDOW_SECONDS:
            return WindowCheck(WindowState.INSIDE, True, elapsed, False)
        if elapsed >= DORMANT_SECONDS:
            return WindowCheck(WindowState.DORMANT, False, elapsed, True)
        return WindowCheck(WindowState.OUTSIDE, False, elapsed, False)
