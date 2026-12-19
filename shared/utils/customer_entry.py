"""客户进线：顾问专属码、散户、归属问答。

专属码是微信客服「进入会话」事件里的 scene，等于顾问 userid。
客户扫这个码进来，系统建档并绑到该顾问。没有 scene 的直接进来是散户。
已绑定客户再扫别人的码，不改绑。
"""
from __future__ import annotations

import re

from gateway.auth.wecom_oauth import whitelist_allows

# 企微客服 scene：1–32 字节，只允许数字、字母、下划线、短横线。
_SCENE = re.compile(r"^[0-9A-Za-z_-]{1,32}$")
# 问归属。不认「找顾问 / 转人工 / 换顾问」，那些仍走原有要人规则。
_OWNERSHIP_ASK = re.compile(
    r"我的顾问是谁|顾问是谁|我归谁|归哪位|谁的客户|"
    r"有没有顾问|有顾问吗|是不是散户|我是散户|我有顾问吗"
)
_OWNERSHIP_SKIP = re.compile(r"转人工|找顾问|联系顾问|请顾问|换顾问|改绑|解绑")


def advisor_scene(advisor_userid: str | None) -> str | None:
    """顾问 userid 能否作为客服场景值。白名单已配置时，名单外返回 None。"""
    aid = (advisor_userid or "").strip()
    if not _SCENE.fullmatch(aid):
        return None
    if not whitelist_allows(aid):
        return None
    return aid


def advisor_from_scene(scene: str | None) -> str | None:
    """进线 scene → 顾问。空、非法或名单外都不当成专属码。"""
    return advisor_scene(scene)


def admit_entry(repo, external_userid: str, open_kfid: str,
                scene: str | None) -> dict:
    """按进线方式建档。

    有合法专属码：没有档案就创建，散户则绑定，已绑定不改。
    没有专属码：建散户，或保持原有归属。
    """
    advisor = advisor_from_scene(scene)
    if advisor:
        client, outcome = repo.claim_walk_in(
            external_userid, open_kfid, advisor, create=True)
        return {
            "via": "advisor_qr",
            "advisor": advisor,
            "outcome": outcome,
            "client": client,
        }
    client = repo.ensure_walk_in(external_userid, open_kfid)
    bound = (getattr(client, "bound_advisor_userid", None) or "").strip()
    return {
        "via": "walk_in",
        "advisor": bound,
        "outcome": "walk_in",
        "client": client,
    }


def ownership_reply(text: str, client) -> str | None:
    """客户问自己归谁。代码按档案答，不交给模型编。不是问归属则返回 None。"""
    blob = text or ""
    if _OWNERSHIP_SKIP.search(blob) or not _OWNERSHIP_ASK.search(blob):
        return None
    userid = (getattr(client, "bound_advisor_userid", None) or "").strip()
    if userid:
        return f"档案记在顾问 {userid} 名下。日常记账仍可以在这里进行。"
    return "你目前是散户，还没有顾问归属。扫顾问的专属码，或由顾问认领后，才会记到该顾问名下。"


def entry_welcome(via: str, outcome: str) -> str:
    """进线欢迎。不诊断、不开药、不说已经转交。"""
    if via == "advisor_qr" and outcome in ("bound", "already_mine"):
        return (
            "你好，我是 AI 健康助理。"
            "你已从顾问的专属码进入，档案记在该顾问名下。"
            "首次对话会发送服务告知，说明收集内容、可见范围和保留期限。"
            "回复「同意」开始使用，开通后我会发完善档案的链接。"
            "我的建议不构成医疗诊断。"
        )
    if via == "advisor_qr" and outcome == "kept_other":
        return (
            "你好，我是 AI 健康助理。"
            "你的档案仍归在原来的顾问名下，这次扫码不会改绑。"
            "首次对话会发送服务告知，说明收集内容、可见范围和保留期限。"
            "回复「同意」开始使用。"
            "我的建议不构成医疗诊断。"
        )
    return (
        "你好，我是 AI 健康助理。"
        "你目前还没有顾问归属。"
        "首次对话会发送服务告知，说明收集内容、可见范围和保留期限。"
        "回复「同意」开始使用，开通后我会发完善档案的链接。"
        "我的建议不构成医疗诊断。"
    )
