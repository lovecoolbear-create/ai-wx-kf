#!/usr/bin/env python3
"""顾问离职：解绑其名下客户。档案留在平台，不跟人走。"""
from __future__ import annotations

import argparse

from persistence.compliance import write_audit
from persistence.db import get_session, init_db
from persistence.repositories import ClientRepository


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--advisor", required=True)
    args = parser.parse_args(argv)
    init_db()
    session = get_session()
    try:
        n = ClientRepository(session).release_advisor_clients(args.advisor)
        write_audit(
            session, actor="ops", action="advisor_release",
            target=args.advisor, detail=f"unbound={n}")
        print(f"released {n}")
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
