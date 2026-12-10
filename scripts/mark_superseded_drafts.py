#!/usr/bin/env python3
"""把存量重复的有效待审草稿标成已被替代（superseded）。

默认只打印将改的行，不写库。传入 --apply 才写入。
可重复执行：已经标记过的行不会再次出现。
不删除任何行，也不改被保留那一条的正文。

服务启动时的自动迁移只加可空列，不会调用本脚本。
生产库需要人工在目标库上显式执行；本仓库不连接生产服务器。
"""
from __future__ import annotations

import sys

from persistence.db import get_session
from shared.utils.workbench_foundation import apply_supersede_plan, supersede_plan


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    apply = "--apply" in args
    session = get_session()
    try:
        plan = supersede_plan(session)
        print(f"待标记 {len(plan)} 行（保留较新的一条，其余 status=superseded）")
        for item in plan:
            extra = item.get("period") or item.get("question_key") or ""
            print(
                f"{item['table']} id={item['id']} client_id={item['client_id']} "
                f"keep_id={item['keep_id']} before={item['status_before']} {extra}"
            )
        if not apply:
            print("未写入。确认后加 --apply 再执行。")
            return 0
        changed = apply_supersede_plan(session, plan)
        print(f"已标记 {changed} 行")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
