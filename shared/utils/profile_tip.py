"""补档引导节流（2026-10-13）。

原来：lifestyle 咨询 + 档案不完备 → 每条回复都拼一段固定「补全健康档案」话术。
现在：只有回答确实依赖个人慢病/用药/目标的提问才引导；同一客户 7 天最多一次；
最后一次展示时间存 ClientProfile.shadow_data["profile_tip_last_shown"]（ISO UTC）。
链接必须是代码签名的真实 H5 链接，所以仍由发送层拼一句短链接句（模型生成不了签名链接）。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

TIP_KEY = "profile_tip_last_shown"
TIP_INTERVAL = timedelta(days=7)

# 回答真依赖个人档案的问法：个性化配餐/计划、"我能不能吃/适合我吗"、吃多少、与药同用
_PERSONAL_RE = re.compile(
    r"(适合我|对我|我(?:能|可以|该|应该|要)(?:不能)?(?:吃|喝|补|用|练|怎么)|能不能吃|可不可以吃|"
    r"(?:给|帮)我(?:配|安排|制定|定|规划|设计|搭配|推荐)|食谱|配餐|菜单|饮食计划|减脂计划|"
    r"运动计划|方案|吃多少|怎么吃|每天(?:吃|喝)多少|(?:和|跟).{0,8}药.{0,4}一起|吃药.{0,6}(?:能|可以))"
)


def needs_personal_context(text: str) -> bool:
    return bool(_PERSONAL_RE.search(text or ""))


def tip_due(shadow_data: dict | None, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    raw = (shadow_data or {}).get(TIP_KEY)
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(str(raw))
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now - last >= TIP_INTERVAL


def mark_tip_shown(profile, now: datetime | None = None) -> None:
    """写回 shadow_data（调用方负责 commit）。"""
    from sqlalchemy.orm.attributes import flag_modified
    now = now or datetime.now(timezone.utc)
    data = dict(getattr(profile, "shadow_data", None) or {})
    data[TIP_KEY] = now.isoformat()
    profile.shadow_data = data
    try:
        flag_modified(profile, "shadow_data")
    except Exception:  # 非 ORM 对象（测试桩）
        pass
