"""微信客服回调路由（FastAPI）

GET  /wecom/kf/callback  回调 URL 验证（echostr）
POST /wecom/kf/callback  回调事件：解密后抽取事件，通知 sync_msg 拉取并进入防抖管道

装配方式见 create_app()；依赖全部注入，便于测试替换。
"""
from __future__ import annotations

from typing import Awaitable, Callable

from fastapi import FastAPI, Query, Request, Response

from .crypto import WXBizMsgCrypt, WXBizMsgCryptError

# 回调解密后的处理函数签名：接收解密出的明文字符串（XML/JSON 事件）
EventHandler = Callable[[str], Awaitable[None]]


def create_app(crypt: WXBizMsgCrypt, on_event: EventHandler) -> FastAPI:
    app = FastAPI(title="AI 健康助理 · 微信客服接入层")

    @app.get("/wecom/kf/callback")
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

    @app.post("/wecom/kf/callback")
    async def on_callback(
        request: Request,
        msg_signature: str = Query(...),
        timestamp: str = Query(...),
        nonce: str = Query(...),
    ) -> dict:
        body = (await request.body()).decode("utf-8")
        # 回调体为 XML：<xml><Encrypt>...</Encrypt></xml>，kf 体系事件通知
        import re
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
        await on_event(plain)  # 通常：记录事件 → 调 sync_msg → 消息进防抖器
        return {"errcode": 0}

    return app
