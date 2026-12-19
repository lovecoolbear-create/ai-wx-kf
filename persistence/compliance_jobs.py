"""合规后台任务：删除请求扫尾 + 保留期匿名化。"""
from __future__ import annotations

import asyncio
import contextlib
import logging

log = logging.getLogger("compliance")

INTERVAL_SECONDS = 24 * 3600
FIRST_DELAY_SECONDS = 360


def run_once() -> dict:
    from persistence.compliance import run_compliance_jobs
    from persistence.db import get_session, init_db
    init_db()
    session = get_session()
    try:
        return run_compliance_jobs(session)
    finally:
        session.close()


async def run_daily_compliance(interval: float = INTERVAL_SECONDS,
                               first_delay: float = FIRST_DELAY_SECONDS) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            result = await asyncio.to_thread(run_once)
            log.info("合规清理任务完成 %s", result)
        except Exception:
            log.exception("合规清理任务失败")
        await asyncio.sleep(interval)


def install_compliance_jobs(app) -> None:
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        task = asyncio.create_task(run_daily_compliance())
        try:
            async with inner(a) as state:
                yield state
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app.router.lifespan_context = lifespan
