"""企业微信自建应用消息：推给营养师（内部 userid），不是客服会话。

MVP：文本卡 / 纯文本今日任务摘要 + 工作台链接。
确认催/略过仍在网页完成；后续可接模板卡片按钮回调。
"""
from __future__ import annotations

from typing import Any, Optional

import httpx

from gateway.webhook.kf_client import AccessTokenManager, WeComKfApiError


class WeComAppClient:
    """应用消息 /cgi-bin/message/send（需自建应用 agentid + 对应 secret）"""

    def __init__(self, token_manager: AccessTokenManager, agentid: str,
                 client: Optional[httpx.Client] = None):
        self.tm = token_manager
        self.agentid = int(agentid) if str(agentid).isdigit() else agentid
        self.client = client or httpx.Client(timeout=10)

    def send_text(self, touser: str, content: str) -> dict[str, Any]:
        """touser 为企业成员 userid，多人用 | 分隔，最多 1000。"""
        return self._send({
            "touser": touser,
            "msgtype": "text",
            "agentid": self.agentid,
            "text": {"content": content},
            "safe": 0,
        })

    def send_textcard(self, touser: str, *, title: str, description: str,
                      url: str, btntxt: str = "去处理") -> dict[str, Any]:
        return self._send({
            "touser": touser,
            "msgtype": "textcard",
            "agentid": self.agentid,
            "textcard": {
                "title": title[:128],
                "description": description[:512],
                "url": url,
                "btntxt": btntxt[:16],
            },
        })

    def _send(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self.client.post(
            "https://qyapi.weixin.qq.com/cgi-bin/message/send",
            params={"access_token": self.tm.get()},
            json=payload,
        ).json()
        if resp.get("errcode", 0) != 0:
            raise WeComKfApiError(resp.get("errcode", -1),
                                  resp.get("errmsg", "message/send failed"))
        return resp
