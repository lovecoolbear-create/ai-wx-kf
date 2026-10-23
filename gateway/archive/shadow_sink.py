"""fixture 明文的唯一落点：<root>/shadow/pending/archive。

这条路径不进 ArchiveMessage、message_log、health_record、ClientProfile，
也不调用客服 send_msg。客服自动回复读不到这里。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from gateway.archive.fixture_crypto import FixtureRejected, decrypt_fixture

SINK_PARTS = ("shadow", "pending", "archive")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SinkRejected(ValueError):
    """拒绝写入：不是 fixture，或路径会离开 shadow/pending/archive。"""


def sink_dir(root: Path) -> Path:
    return Path(root).joinpath(*SINK_PARTS)


def _safe_id(fixture_id: str) -> str:
    if not isinstance(fixture_id, str) or not _ID_RE.fullmatch(fixture_id):
        raise SinkRejected("fixture_id must be a single safe filename")
    return fixture_id


def _assert_inside(path: Path, directory: Path) -> None:
    resolved = path.resolve()
    root = directory.resolve()
    if resolved != root and root not in resolved.parents:
        raise SinkRejected("refusing to write outside shadow/pending/archive")


def write_fixture_record(record: dict, *, root: Path) -> Path:
    """把已解密的 fixture 写成一个 JSON 文件。不建数据库行。"""
    if not isinstance(record, dict):
        raise SinkRejected("record must be an object")
    if record.get("fixture") is not True or record.get("source") != "fixture":
        raise SinkRejected("only fixture records can be written")
    fixture_id = _safe_id(str(record.get("fixture_id") or ""))
    text = record.get("text")
    if not isinstance(text, str) or not text.strip():
        raise SinkRejected("fixture text is empty")
    directory = sink_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{fixture_id}.json"
    _assert_inside(path, directory)
    payload = {
        "fixture": True,
        "source": "fixture",
        "fixture_id": fixture_id,
        "text": text,
        "kf_reply": False,
        "archive_message": False,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _assert_inside(path, directory)
    return path


def ingest_fixture_blob(blob: bytes, *, key: bytes, root: Path) -> Path:
    """解密 fixture 并只写入 shadow/pending/archive。"""
    try:
        record = decrypt_fixture(blob, key=key)
    except FixtureRejected:
        raise
    return write_fixture_record(record, root=root)
