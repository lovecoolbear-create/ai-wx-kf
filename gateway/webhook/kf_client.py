"""微信客服 API 客户端：access_token 管理 + sync_msg 消息拉取 + 消息发送

微信客服（kf 体系）消息机制：回调只通知"有消息"，内容需调 sync_msg 拉取；
发送走 /cgi-bin/kf/send_msg，受 48h 窗口约束（发送前 WindowManager.check 把关）。
"""
from __future__ import annotations

import time
from typing import Any, Optional

import httpx

from shared.config.settings import WeComKfConfig


class WeComKfApiError(Exception):
    def __init__(self, errcode: int, errmsg: str):
        super().__init__(f"wecom kf api error {errcode}: {errmsg}")
        self.errcode = errcode
        self.errmsg = errmsg


class AccessTokenManager:
    """access_token 缓存：有效期 7200s，提前 300s 刷新（生产应换 Redis 共享锁实现）"""

    def __init__(self, config: WeComKfConfig, client: Optional[httpx.Client] = None):
        self.config = config
        self.client = client or httpx.Client(timeout=10)
        self._token: Optional[str] = None
        self._expires_at: float = 0.0

    def get(self) -> str:
        if self._token and time.time() < self._expires_at:
            return self._token
        resp = self.client.get(
            "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
            params={"corpid": self.config.corpid, "corpsecret": self.config.corpsecret},
        ).json()
        if resp.get("errcode", 0) != 0:
            raise WeComKfApiError(resp.get("errcode", -1), resp.get("errmsg", "gettoken failed"))
        self._token = resp["access_token"]
        self._expires_at = time.time() + int(resp.get("expires_in", 7200)) - 300
        return self._token


class KfClient:
    """微信客服消息接口封装（同步 httpx，异步场景请换 httpx.AsyncClient）"""

    BASE = "https://qyapi.weixin.qq.com/cgi-bin/kf"

    def __init__(self, token_manager: AccessTokenManager, client: Optional[httpx.Client] = None):
        self.tm = token_manager
        self.client = client or httpx.Client(timeout=10)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self.client.post(
            f"{self.BASE}{path}",
            params={"access_token": self.tm.get()},
            json=payload,
        ).json()
        if resp.get("errcode", 0) != 0:
            raise WeComKfApiError(resp.get("errcode", -1), resp.get("errmsg", ""))
        return resp

    def sync_msg(self, cursor: str = "", limit: int = 1000, open_kfid: str = "") -> dict[str, Any]:
        """拉取消息：返回 {next_cursor, has_more, msg_list}。游标需持久化防重复消费。"""
        payload: dict[str, Any] = {"cursor": cursor, "limit": limit}
        if open_kfid:
            payload["open_kfid"] = open_kfid
        return self._post("/sync_msg", payload)

    def send_text(self, touser: str, open_kfid: str, content: str) -> dict[str, Any]:
        """发送文本（调用方必须先过 WindowManager.check，窗口外禁止调用）"""
        return self._post("/send_msg", {
            "touser": touser,
            "open_kfid": open_kfid,
            "msgtype": "text",
            "text": {"content": content},
        })

    def send_msgmenu(self, touser: str, open_kfid: str, *,
                     head_content: str,
                     clicks: list[tuple[str, str]],
                     tail_content: str = "") -> dict[str, Any]:
        """发送微信客服菜单消息（msgtype=msgmenu，不是应用 template_card）。

        clicks 为 (menu_id, 按钮文案)。客户点选后，同步下来的文本消息带 text.menu_id。
        调用方仍须先过 48h 窗口。
        """
        menu: dict[str, Any] = {
            "head_content": head_content,
            "list": [
                {"type": "click", "click": {"id": menu_id, "content": label}}
                for menu_id, label in clicks
            ],
        }
        if tail_content:
            menu["tail_content"] = tail_content
        return self._post("/send_msg", {
            "touser": touser,
            "open_kfid": open_kfid,
            "msgtype": "msgmenu",
            "msgmenu": menu,
        })

    def trans_service_state(self, open_kfid: str, external_userid: str,
                            service_state: int = 1, servicer_userid: str = "") -> dict[str, Any]:
        """变更会话状态：1=智能助手(API)接待 3=人工接待。API 发消息前须接管为 1。"""
        payload: dict[str, Any] = {
            "open_kfid": open_kfid,
            "external_userid": external_userid,
            "service_state": service_state,
        }
        if servicer_userid:
            payload["servicer_userid"] = servicer_userid
        return self._post("/service_state/trans", payload)

    def get_media(self, media_id: str) -> bytes:
        """下载语音/图片原文件（通用临时素材接口 /cgi-bin/media/get，非 kf 路径）"""
        resp = self.client.get(
            "https://qyapi.weixin.qq.com/cgi-bin/media/get",
            params={"access_token": self.tm.get(), "media_id": media_id},
        )
        resp.raise_for_status()
        return resp.content

    def list_kf_accounts(self) -> list[dict]:
        """客服账号列表。失败由调用方处理，这里只抛 WeComKfApiError。"""
        resp = self._post("/account/list", {})
        return list(resp.get("account_list") or [])

    def add_contact_way(self, open_kfid: str, scene: str) -> str:
        """客服「联系我」链接。scene 须是顾问专属场景值。返回可做成二维码的 url。"""
        resp = self._post("/add_contact_way", {
            "open_kfid": open_kfid,
            "scene": scene,
        })
        return str(resp.get("url") or "")

    def send_msg_on_event(self, code: str, content: str) -> dict[str, Any]:
        """用欢迎语 code 回进线事件。code 约 20 秒内有效，且只能用一次。"""
        return self._post("/send_msg_on_event", {
            "code": code,
            "msgtype": "text",
            "text": {"content": content},
        })

    def batchget_customers(self, external_userid_list: list[str]) -> list[dict]:
        """获取客户微信昵称等基础信息（/kf/customer/batchget，每批最多 100）。

        仅对近 48h 内进过会话/发过消息的客户有效；其余会进 invalid_external_userid。
        """
        ids = [u for u in (external_userid_list or []) if u]
        if not ids:
            return []
        out: list[dict] = []
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            resp = self._post("/customer/batchget", {
                "external_userid_list": chunk,
                "need_enter_session_context": 0,
            })
            out.extend(resp.get("customer_list") or [])
        return out
