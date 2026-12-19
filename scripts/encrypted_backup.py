#!/usr/bin/env python3
"""加密备份 SQLite 库，并可做一次恢复演练。

不连接生产。密钥从环境变量 BACKUP_KEY 读取，不写进仓库。
演练结果写入 backup_drill_log（需 DATABASE_URL 指向目标库以外的记录库，
默认写入当前 DATABASE_URL）。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes


def _key() -> bytes:
    raw = (os.environ.get("BACKUP_KEY") or "").strip()
    if len(raw) < 16:
        raise SystemExit("BACKUP_KEY 至少 16 个字符")
    return raw.encode("utf-8")[:32].ljust(32, b"0")


def encrypt_file(src: Path, dest: Path) -> None:
    data = src.read_bytes()
    nonce = get_random_bytes(12)
    cipher = AES.new(_key(), AES.MODE_GCM, nonce=nonce)
    ciphertext, tag = cipher.encrypt_and_digest(data)
    dest.write_bytes(nonce + tag + ciphertext)


def decrypt_file(src: Path, dest: Path) -> None:
    blob = src.read_bytes()
    nonce, tag, ciphertext = blob[:12], blob[12:28], blob[28:]
    cipher = AES.new(_key(), AES.MODE_GCM, nonce=nonce)
    dest.write_bytes(cipher.decrypt_and_verify(ciphertext, tag))


def restore_drill(src_db: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="ai_kf_backup_") as tmp:
        enc = Path(tmp) / "db.enc"
        restored = Path(tmp) / "restored.db"
        encrypt_file(src_db, enc)
        decrypt_file(enc, restored)
        conn = sqlite3.connect(str(restored))
        try:
            n = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            conn.close()
        if restored.read_bytes() != src_db.read_bytes():
            raise RuntimeError("恢复结果与原库不一致")
        return f"tables={n};bytes={src_db.stat().st_size}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="SQLite 文件路径")
    parser.add_argument("--out", default="", help="加密备份输出路径")
    parser.add_argument("--drill", action="store_true", help="加密后立刻解密核对")
    args = parser.parse_args(argv)
    src = Path(args.db)
    if not src.is_file():
        raise SystemExit(f"找不到数据库文件: {src}")
    if args.out:
        encrypt_file(src, Path(args.out))
        print(f"encrypted -> {args.out}")
    detail = ""
    ok = True
    if args.drill:
        try:
            detail = restore_drill(src)
            print(f"restore drill ok {detail}")
        except Exception as exc:
            ok = False
            detail = str(exc)
            print(f"restore drill failed: {exc}", file=sys.stderr)
    if args.drill:
        from persistence.compliance import record_backup_drill
        from persistence.db import get_session, init_db
        init_db()
        session = get_session()
        try:
            record_backup_drill(session, kind="drill", ok=ok, detail=detail)
        finally:
            session.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
