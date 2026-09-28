"""从企微拉取微信昵称写入档案（失败不影响主流程）"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("wecom_nickname")


def sync_nicknames(kf, session, external_userids: Optional[list[str]] = None,
                   *, only_missing: bool = True) -> int:
    """批量同步昵称。only_missing=True 时只拉还没有 nickname 的客户。"""
    from persistence.models import ClientProfile
    from persistence.repositories import ClientRepository
    from sqlalchemy import select

    repo = ClientRepository(session)
    if external_userids is not None:
        uids = [u for u in external_userids if u]
        if only_missing and uids:
            have = {
                c.external_userid
                for c in session.scalars(
                    select(ClientProfile).where(
                        ClientProfile.external_userid.in_(uids),
                        ClientProfile.nickname.isnot(None),
                        ClientProfile.nickname != "",
                    )).all()
            }
            uids = [u for u in uids if u not in have]
    else:
        q = select(ClientProfile.external_userid)
        if only_missing:
            q = q.where(
                (ClientProfile.nickname.is_(None)) | (ClientProfile.nickname == ""))
        uids = list(session.scalars(q.limit(100)).all())

    if not uids or kf is None:
        return 0
    try:
        infos = kf.batchget_customers(uids)
    except Exception as e:  # noqa: BLE001
        logger.warning("拉取微信昵称失败: %s", e)
        return 0
    n = repo.apply_wecom_nicknames(infos)
    if n:
        logger.info("已同步微信昵称 %d 人", n)
    return n


def ensure_nickname(kf, session, external_userid: str, open_kfid: str = "") -> None:
    """单客户：无昵称时拉一次。"""
    from persistence.repositories import ClientRepository
    if not external_userid or kf is None:
        return
    client = ClientRepository(session).get_or_create(external_userid, open_kfid or "")
    if (client.nickname or "").strip():
        return
    sync_nicknames(kf, session, [external_userid], only_missing=True)
