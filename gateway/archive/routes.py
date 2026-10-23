"""会话存档回调骨架（与 /wecom/kf/callback 分离）

GET/POST /wecom/archive/callback  — 企微 URL 验证 + 事件解密落库
POST     /wecom/archive/dev/ingest — 本地演示摄入（无存档 SDK 也能测抽档+侧边栏）

正式拉聊天记录需企业微信会话存档 SDK / GetChatData。
A-PR1 只封装 SDK，ARCHIVE_PULL_ENABLED 默认关闭，本路由不调用 GetChatData。
A-PR2（真拉取写入生产库）仍阻塞。
"""
from __future__ import annotations

import re
import uuid
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field

from gateway.webhook.crypto import WXBizMsgCrypt, WXBizMsgCryptError
from persistence.db import get_session, init_db
from persistence.repositories import ShadowRepository

EventHandler = Callable[[str], Awaitable[None]]


class DevIngestBody(BaseModel):
    external_userid: str = Field(min_length=1)
    content: str = Field(min_length=1)
    staff_userid: str = ""
    msg_id: Optional[str] = None
    msg_type: str = "text"


def create_archive_router(
    crypt: WXBizMsgCrypt,
    on_event: Optional[EventHandler] = None,
) -> APIRouter:
    router = APIRouter(tags=["archive"])

    @router.get("/wecom/archive/callback")
    async def verify_url(
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
        echostr: str = Query(...),
    ) -> Response:
        try:
            plain = crypt.verify_url(msg_signature, timestamp, nonce, echostr)
        except WXBizMsgCryptError as e:
            return Response(f"verify failed: {e}", status_code=403)
        return Response(plain, media_type="text/plain")

    @router.post("/wecom/archive/callback")
    async def on_callback(
        request: Request,
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
    ):
        body = (await request.body()).decode("utf-8")
        m = re.search(r"<Encrypt><!\[CDATA\[(.*?)\]\]></Encrypt>", body) or re.search(
            r"<Encrypt>(.*?)</Encrypt>", body)
        if not m:
            return Response("bad request", status_code=400)
        encrypt_msg = m.group(1)
        try:
            crypt.verify_signature(msg_signature, timestamp, nonce, encrypt_msg)
            plain = crypt.decrypt(encrypt_msg)
        except WXBizMsgCryptError as e:
            return Response(f"decrypt failed: {e}", status_code=403)

        init_db()
        session = get_session()
        try:
            ShadowRepository(session).log_archive_event(
                plain, note="callback_notify")
        finally:
            session.close()

        if on_event is not None:
            await on_event(plain)
        # 企微存档回调惯例：成功返回 success
        return Response("success", media_type="text/plain")

    @router.post("/wecom/archive/dev/ingest")
    async def dev_ingest(request: Request, body: DevIngestBody):
        """开发联调：模拟一条客户消息进影子提取（不发回客户）。

        默认需 WORKBENCH_TOKEN（query `t=` 或头 `X-Workbench-Token`）；
        本地可设 ALLOW_DEV_INGEST=1 免鉴权。
        """
        import os
        allow_open = os.environ.get("ALLOW_DEV_INGEST", "").strip() in (
            "1", "true", "True", "yes",
        )
        expected = (os.environ.get("WORKBENCH_TOKEN") or "").strip()
        if not allow_open:
            if not expected:
                return Response("dev ingest disabled", status_code=403)
            got = (
                request.query_params.get("t")
                or request.headers.get("X-Workbench-Token")
                or ""
            ).strip()
            if got != expected:
                return Response("unauthorized", status_code=403)

        init_db()
        session = get_session()
        try:
            result = ShadowRepository(session).ingest_message(
                msg_id=body.msg_id or f"dev-{uuid.uuid4().hex[:16]}",
                external_userid=body.external_userid,
                content=body.content,
                staff_userid=body.staff_userid,
                msg_type=body.msg_type,
            )
        finally:
            session.close()
        return {"ok": True, **result}

    return router
