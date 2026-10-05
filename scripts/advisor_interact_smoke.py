"""营养师 × 客户互动隔离验收（可在 ECS 跑）

准备测试客户 → 造告警/任务 → 校验 Bot 摘要与工作台 HTML 隔离。
不向真实企微客户发消息。
"""
from __future__ import annotations

import os
import sys

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from shared.config.settings import load_dotenv  # noqa: E402

load_dotenv()

CASES = [
    ("test_client_dx", "测试客户-熊", "kf_test", "DaXiong"),
    ("test_client_jin", "测试客户-金", "kf_test", "jin"),
    ("test_client_free", "测试普通用户", "kf_test", None),
]


def setup_db():
    from persistence.db import get_session, init_db
    from persistence.models import AlertLog
    from persistence.repositories import (
        AdvisorTaskRepository, ClientRepository, MessageLogRepository,
    )
    from ai_platform.shadow.daily_tasks import beijing_today, run_daily_advisor_tasks
    from ai_platform.shadow.advisor_bot import build_digest

    init_db()
    s = get_session()
    crepo = ClientRepository(s)

    for uid, nick, kf, adv in CASES:
        crepo.get_or_create(uid, kf)
        crepo.set_nickname(uid, nick)
        if adv:
            crepo.bind_advisor(uid, kf, adv)
        else:
            crepo.unbind_advisor(uid, kf)
        print("ready", nick, "bound=", adv or "-")

    for uid, _, _, _ in CASES:
        for a in s.query(AlertLog).filter(AlertLog.external_userid == uid).all():
            s.delete(a)
    s.commit()

    specs = [
        ("test_client_dx", "PLAN_MISS", "熊客户未按方案吃"),
        ("test_client_dx", "CRITICAL_HYPOGLYCEMIA", "熊客户血糖 3.1"),
        ("test_client_jin", "MISSING_CHECKIN", "金客户今日未打卡"),
        ("test_client_jin", "REDLINE_DRUG_ADVICE", "金客户问能不能停药"),
        ("test_client_free", "PLAN_MISS", "普通用户未吃"),
    ]
    for uid, flag, detail in specs:
        s.add(AlertLog(
            open_kfid="kf_test", external_userid=uid,
            flag=flag, detail=detail, status="open"))
    s.commit()

    msglog = MessageLogRepository(s)
    for uid, nick, kf, _ in CASES:
        msglog.log(kf, uid, "in", f"你好，我是{nick}来互动测试",
                   gate_action="test_in")

    stats = run_daily_advisor_tasks(s)
    print("daily_tasks", stats)
    tasks = AdvisorTaskRepository(s).list_open(beijing_today())
    print("open_tasks", len(tasks))
    for t in tasks:
        c = next((x for x in crepo.list_all()
                  if x.external_userid == t.external_userid), None)
        label = (c.nickname if c else t.external_userid) or ""
        print(" ", t.id, t.kind, label, "|", t.title[:40])

    for adv in ("DaXiong", "jin"):
        dig = build_digest(s, refresh=False, advisor_userid=adv)
        text = dig["text"]
        print(f"\n=== digest {adv} open={dig['open']} ===")
        print(text[:600])
        if adv == "DaXiong":
            assert "测试客户-熊" in text, text
            assert "测试普通用户" in text, text
            assert "测试客户-金" not in text, text
        else:
            assert "测试客户-金" in text, text
            assert "测试普通用户" in text, text
            assert "测试客户-熊" not in text, text

    # 取一条熊的可确认任务 id
    dx_task = next(
        (t for t in tasks if t.external_userid == "test_client_dx"), None)
    free_task = next(
        (t for t in tasks if t.external_userid == "test_client_free"), None)
    s.close()
    return {
        "dx_task_id": dx_task.id if dx_task else None,
        "free_task_id": free_task.id if free_task else None,
    }


def check_workbench(ids: dict):
    token = os.environ.get("WORKBENCH_TOKEN") or ""
    base = (os.environ.get("PUBLIC_BASE_URL") or "https://landmill.com").rstrip("/")
    if not token:
        raise RuntimeError("缺少 WORKBENCH_TOKEN")

    client = httpx.Client(base_url=base, follow_redirects=False, timeout=20)

    def get(path: str, advisor: str, **extra):
        q = {"t": token, "advisor": advisor, **extra}
        r = client.get(path, params=q)
        # 跟随一次 303（若有）
        if r.status_code in (301, 302, 303) and r.headers.get("location"):
            r = client.get(r.headers["location"])
        return r

    print("\n=== workbench clients DaXiong ===")
    r = get("/workbench/clients", "DaXiong")
    assert r.status_code == 200, r.status_code
    assert "测试客户-熊" in r.text
    assert "测试普通用户" in r.text
    assert "测试客户-金" not in r.text
    print("OK clients DaXiong")

    print("=== workbench clients jin ===")
    r = get("/workbench/clients", "jin")
    assert r.status_code == 200
    assert "测试客户-金" in r.text
    assert "测试普通用户" in r.text
    assert "测试客户-熊" not in r.text
    print("OK clients jin")

    print("=== workbench dashboard DaXiong ===")
    r = get("/workbench/dashboard", "DaXiong")
    assert r.status_code == 200
    assert "测试客户-熊" in r.text
    assert "测试客户-金" not in r.text
    assert "测试普通用户" in r.text
    print("OK dashboard DaXiong")

    print("=== workbench dashboard jin ===")
    r = get("/workbench/dashboard", "jin")
    assert r.status_code == 200
    assert "测试客户-金" in r.text
    assert "测试客户-熊" not in r.text
    print("OK dashboard jin")

    print("=== forbidden 360 cross-advisor ===")
    r = get("/workbench/client", "DaXiong", u="test_client_jin")
    assert r.status_code == 403, r.status_code
    print("OK 403")

    print("=== own 360 ===")
    r = get("/workbench/client", "DaXiong", u="test_client_dx")
    assert r.status_code == 200
    assert "测试客户-熊" in r.text
    print("OK 360")

    # jin 不能确认熊的任务
    if ids.get("dx_task_id"):
        print("=== jin cannot confirm DaXiong task ===")
        r = client.post(
            "/workbench/dashboard/task-later",
            params={"t": token, "advisor": "jin"},
            data={"rid": str(ids["dx_task_id"])},
        )
        # 303 到 dashboard，带 err
        loc = r.headers.get("location") or ""
        assert r.status_code == 303
        assert "其他营养师" in urllib_unquote(loc) or "err=" in loc
        # 再验任务仍在
        from persistence.db import get_session
        from persistence.repositories import AdvisorTaskRepository
        s = get_session()
        t = AdvisorTaskRepository(s).get(ids["dx_task_id"])
        assert t is not None and t.status in ("pending", "later")
        s.close()
        print("OK cross-task blocked, status=", t.status)

    # DaXiong 确认自己的危急/任务（略过一条，避免真发）
    if ids.get("dx_task_id"):
        print("=== DaXiong skip own task ===")
        r = client.post(
            "/workbench/dashboard/task-skip",
            params={"t": token, "advisor": "DaXiong"},
            data={"rid": str(ids["dx_task_id"])},
            follow_redirects=False,
        )
        assert r.status_code == 303
        from persistence.db import get_session
        from persistence.repositories import AdvisorTaskRepository
        s = get_session()
        t = AdvisorTaskRepository(s).get(ids["dx_task_id"])
        assert t is not None and t.status == "skipped"
        s.close()
        print("OK skipped task", ids["dx_task_id"])

    client.close()
    print("\nALL WORKBENCH CHECKS PASSED")


def urllib_unquote(s: str) -> str:
    from urllib.parse import unquote
    return unquote(s)


def main():
    ids = setup_db()
    # 工作台请求打公网；DB 断言在本机/ECS 同库
    check_workbench(ids)
    print("\n互动验收完成：DaXiong / jin 隔离与任务操作正常")


if __name__ == "__main__":
    main()
