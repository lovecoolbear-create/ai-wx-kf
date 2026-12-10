#!/usr/bin/env python3
"""按识别规则把客户的 account_kind 写成自用 / 演示 / 测试。

默认只打印将改的行，不写库。传入 --apply 才写入。
只填空列。已经有标记的行不改，避免覆盖人工标记。
不删除账号，不改其他字段。

规则见 shared.utils.workbench_foundation.classify_account_kind。
服务启动不会调用本脚本。生产库未在本环境执行。
"""
from __future__ import annotations

import sys

from sqlalchemy import select

from persistence.db import get_session
from persistence.models import ClientProfile
from shared.utils.workbench_foundation import classify_account_kind


def plan_account_kind(session) -> list[dict]:
    planned = []
    for client in session.scalars(select(ClientProfile)):
        stored = (getattr(client, "account_kind", None) or "").strip()
        if stored:
            continue
        ruled = classify_account_kind(client)
        if not ruled:
            continue
        planned.append({
            "id": client.id,
            "external_userid": client.external_userid,
            "account_kind": ruled,
        })
    planned.sort(key=lambda item: item["id"])
    return planned


def apply_account_kind(session, planned: list[dict]) -> int:
    changed = 0
    for item in planned:
        client = session.get(ClientProfile, item["id"])
        if client is None:
            continue
        if (client.account_kind or "").strip():
            continue
        client.account_kind = item["account_kind"]
        changed += 1
    if changed:
        session.commit()
    return changed


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    apply = "--apply" in args
    session = get_session()
    try:
        planned = plan_account_kind(session)
        print(f"待标记 {len(planned)} 个客户（只填空的 account_kind）")
        for item in planned:
            print(
                f"client_profile id={item['id']} "
                f"external_userid={item['external_userid']} "
                f"account_kind={item['account_kind']}"
            )
        if not apply:
            print("未写入。确认后加 --apply 再执行。")
            return 0
        changed = apply_account_kind(session, planned)
        print(f"已标记 {changed} 个客户")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
