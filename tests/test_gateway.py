"""防抖合并器与 48h 窗口管理测试"""
import asyncio
import time

import pytest

from gateway.debounce.debouncer import BufferedMessage, Debouncer, InMemoryBackend
from gateway.window.window import (
    DORMANT_SECONDS,
    WINDOW_SECONDS,
    InMemoryWindowStore,
    WindowManager,
    WindowState,
)


@pytest.mark.asyncio
async def test_debounce_merges_rapid_messages():
    """5s 内连发 3 条 → 合并为 1 个批次只触发 1 次"""
    flushed = []

    async def on_flush(batch):
        flushed.append(batch)

    deb = Debouncer(InMemoryBackend(), on_flush, window_seconds=1)  # 测试用 1s 窗口
    for text in ["今天早餐", "吃了两个包子", "还有一杯豆浆"]:
        await deb.push("kf1", "user1", BufferedMessage("text", text, time.time()))
        await asyncio.sleep(0.2)
    assert len(flushed) == 0  # 窗口未静默结束
    await asyncio.sleep(1.2)
    assert len(flushed) == 1
    assert len(flushed[0].messages) == 3
    assert "豆浆" in flushed[0].merged_text


@pytest.mark.asyncio
async def test_debounce_separate_users_isolated():
    flushed = []

    async def on_flush(batch):
        flushed.append(batch)

    deb = Debouncer(InMemoryBackend(), on_flush, window_seconds=1)
    await deb.push("kf1", "user1", BufferedMessage("text", "A", time.time()))
    await deb.push("kf1", "user2", BufferedMessage("text", "B", time.time()))
    await asyncio.sleep(1.2)
    assert len(flushed) == 2
    users = {b.external_userid for b in flushed}
    assert users == {"user1", "user2"}


@pytest.mark.asyncio
async def test_debounce_flush_clears_buffer():
    flushed = []

    async def on_flush(batch):
        flushed.append(batch)

    deb = Debouncer(InMemoryBackend(), on_flush, window_seconds=1)
    await deb.push("kf1", "user1", BufferedMessage("text", "第一批", time.time()))
    await asyncio.sleep(1.2)
    await deb.push("kf1", "user1", BufferedMessage("text", "第二批", time.time()))
    await asyncio.sleep(1.2)
    assert len(flushed) == 2
    assert flushed[1].messages[0].content == "第二批"


# ---- 48h 窗口 ----

def test_window_inside_allows_push():
    wm = WindowManager(InMemoryWindowStore())
    now = time.time()
    wm.on_client_message("kf1", "u1", ts=now - 3600)  # 1 小时前
    check = wm.check("kf1", "u1", now=now)
    assert check.state == WindowState.INSIDE and check.can_push


def test_window_outside_blocks_push():
    wm = WindowManager(InMemoryWindowStore())
    now = time.time()
    wm.on_client_message("kf1", "u1", ts=now - WINDOW_SECONDS - 100)
    check = wm.check("kf1", "u1", now=now)
    assert check.state == WindowState.OUTSIDE and not check.can_push


def test_window_dormant_marks_tag():
    wm = WindowManager(InMemoryWindowStore())
    now = time.time()
    wm.on_client_message("kf1", "u1", ts=now - DORMANT_SECONDS - 100)
    check = wm.check("kf1", "u1", now=now)
    assert check.state == WindowState.DORMANT
    assert not check.can_push and check.mark_dormant


def test_window_no_history_is_outside():
    wm = WindowManager(InMemoryWindowStore())
    check = wm.check("kf1", "never_seen")
    assert check.state == WindowState.OUTSIDE and not check.can_push


def test_window_refresh_on_new_message():
    wm = WindowManager(InMemoryWindowStore())
    now = time.time()
    wm.on_client_message("kf1", "u1", ts=now - WINDOW_SECONDS - 100)  # 窗外
    assert not wm.check("kf1", "u1", now=now).can_push
    wm.on_client_message("kf1", "u1", ts=now)  # 客户回来了
    assert wm.check("kf1", "u1", now=now).can_push
