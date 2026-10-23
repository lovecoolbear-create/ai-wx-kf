"""A-PR1：Finance SDK 骨架。只用 fixture，不调用 GetChatData，不写生产表。"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from gateway.archive.finance_config import ArchiveFinanceConfig, pull_enabled_from_env
from gateway.archive.finance_sdk import (
    ArchivePullDisabled,
    FinanceSdk,
    FinanceSdkError,
    FinanceSdkNotConfigured,
    LivePullBlocked,
)
from gateway.archive.fixture_crypto import FixtureRejected, seal_fixture
from gateway.archive.pull import attempt_pull, describe_gate
from gateway.archive.shadow_sink import SinkRejected, ingest_fixture_blob, sink_dir

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_KEY = b"fixture-only-not-a-pem"
ARCHIVE_MODULES = (
    "finance_config.py",
    "finance_sdk.py",
    "fixture_crypto.py",
    "shadow_sink.py",
    "pull.py",
)
FORBIDDEN_IMPORT_PREFIXES = (
    "persistence",
    "gateway.pipeline",
    "gateway.webhook",
    "ai_platform",
)


def _sample(fixture_id: str = "fx001", text: str = "fixture plaintext only") -> dict:
    return {
        "fixture": True,
        "source": "fixture",
        "fixture_id": fixture_id,
        "text": text,
    }


def _clear_archive_env(monkeypatch) -> None:
    for name in (
        "WEWORK_ARCHIVE_SECRET",
        "WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH",
        "WEWORK_ARCHIVE_SEQ_PATH",
        "WEWORK_FINANCE_SDK_PATH",
        "ARCHIVE_PULL_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


class _RecordingLib:
    def __init__(self) -> None:
        self.accessed: list[str] = []
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        self.accessed.append(name)

        def _fn(*_args, **_kwargs):
            self.calls.append(name)
            raise AssertionError(f"native SDK function was called: {name}")

        return _fn


class _ExplodingLib:
    def __getattr__(self, name: str):
        raise AssertionError(f"native SDK touched: {name}")


def test_env_example_placeholders_are_empty_and_flag_off():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "WEWORK_ARCHIVE_SECRET=" in text
    assert "WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH=" in text
    assert "WEWORK_ARCHIVE_SEQ_PATH=" in text
    assert "WEWORK_FINANCE_SDK_PATH=" in text
    assert "ARCHIVE_PULL_ENABLED=false" in text
    assert "BEGIN PRIVATE KEY" not in text
    assert "BEGIN RSA" not in text


def test_default_pull_flag_is_off(monkeypatch):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv("ARCHIVE_PULL_ENABLED", "false")
    assert pull_enabled_from_env() is False
    config = ArchiveFinanceConfig.from_env()
    assert config.pull_enabled is False
    assert config.secret == ""
    assert config.rsa_private_key_path == ""
    assert config.seq_path == ""
    assert config.sdk_path == ""


@pytest.mark.parametrize("raw", ["", "false", "False", "0", "no", "off", "nope"])
def test_only_explicit_true_enables_pull(monkeypatch, raw):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv("ARCHIVE_PULL_ENABLED", raw)
    assert pull_enabled_from_env() is False


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
def test_explicit_true_values(monkeypatch, raw):
    monkeypatch.setenv("ARCHIVE_PULL_ENABLED", raw)
    assert pull_enabled_from_env() is True


def test_reads_empty_placeholders_without_opening_key_file(monkeypatch, tmp_path):
    _clear_archive_env(monkeypatch)
    pem = tmp_path / "private.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\nnot-used\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    seq = tmp_path / "archive.seq"
    monkeypatch.setenv("WEWORK_ARCHIVE_SECRET", "")
    monkeypatch.setenv("WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH", str(pem))
    monkeypatch.setenv("WEWORK_ARCHIVE_SEQ_PATH", str(seq))
    monkeypatch.setenv("WEWORK_FINANCE_SDK_PATH", "")
    monkeypatch.setenv("ARCHIVE_PULL_ENABLED", "false")
    config = ArchiveFinanceConfig.from_env()
    assert config.rsa_private_key_path == str(pem)
    assert "not-used" not in repr(config)
    assert "BEGIN PRIVATE KEY" not in repr(config)
    assert not seq.exists()
    attempt = attempt_pull(config, sdk=_ExplodingLib())
    assert attempt.status == "skipped"
    assert attempt.get_chat_data_called is False
    assert not seq.exists()


def test_inline_pem_is_dropped_and_not_represented(monkeypatch):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv(
        "WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH",
        "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----",
    )
    monkeypatch.setenv("WEWORK_ARCHIVE_SECRET", "archive-secret-value")
    config = ArchiveFinanceConfig.from_env()
    assert config.rsa_private_key_path == ""
    assert config.rsa_rejected_reason == "inline_pem"
    assert "SECRET" not in repr(config)
    assert "archive-secret-value" not in repr(config)
    assert config.secret == "archive-secret-value"


def test_secret_pem_blob_is_not_kept(monkeypatch):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv(
        "WEWORK_ARCHIVE_SECRET",
        "-----BEGIN PRIVATE KEY-----\nSECRET\n-----END PRIVATE KEY-----",
    )
    config = ArchiveFinanceConfig.from_env()
    assert config.secret == ""
    assert config.rsa_rejected_reason == "inline_pem"
    assert "SECRET" not in repr(config)


def test_seq_path_cannot_be_kf_cursor(monkeypatch):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv("WEWORK_ARCHIVE_SEQ_PATH", "/opt/ai-wx-kf/.kf_cursor.json")
    config = ArchiveFinanceConfig.from_env()
    assert config.seq_path == ""
    assert config.seq_rejected_reason == "kf_cursor"


def test_sdk_path_that_is_a_key_file_is_dropped(monkeypatch):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv("WEWORK_FINANCE_SDK_PATH", "/opt/ai-wx-kf/secrets/private.pem")
    config = ArchiveFinanceConfig.from_env()
    assert config.sdk_path == ""


def test_flag_off_does_not_touch_native_get_chat_data():
    config = ArchiveFinanceConfig(pull_enabled=False, sdk_path="/opt/sdk/libWeWorkFinanceSdk_C.so")
    sdk = FinanceSdk(config)
    sdk._lib = _ExplodingLib()
    with pytest.raises(ArchivePullDisabled):
        sdk.get_chat_data(seq=0, limit=10, proxy="", passwd="nope", timeout=5)
    attempt = attempt_pull(config, sdk=_ExplodingLib())
    assert attempt.status == "skipped"
    assert attempt.get_chat_data_called is False
    message = describe_gate(config)
    assert "GetChatData not called" in message
    assert "A-PR2 blocked" in message


def test_flag_on_still_does_not_call_native_get_chat_data():
    config = ArchiveFinanceConfig(
        pull_enabled=True,
        secret="not-logged",
        sdk_path="/opt/sdk/libWeWorkFinanceSdk_C.so",
    )
    sdk = FinanceSdk(config)
    sdk._lib = _ExplodingLib()
    with pytest.raises(LivePullBlocked):
        sdk.get_chat_data(1, 50)
    with pytest.raises(LivePullBlocked):
        sdk.init("ww-test", "secret-value")
    with pytest.raises(LivePullBlocked):
        sdk.decrypt_data("encrypt-key", "encrypt-msg")
    attempt = attempt_pull(config, sdk=_ExplodingLib())
    assert attempt.status == "blocked"
    assert attempt.get_chat_data_called is False
    assert "not-logged" not in describe_gate(config)


def test_load_resolves_symbols_without_calling_get_chat_data():
    seen = {}

    def loader(path: str):
        seen["path"] = path
        return _RecordingLib()

    config = ArchiveFinanceConfig(
        pull_enabled=False,
        sdk_path="/opt/ai-wx-kf/lib/libWeWorkFinanceSdk_C.so",
    )
    sdk = FinanceSdk(config, loader=loader)
    sdk.load()
    lib = sdk._lib
    assert seen["path"].endswith("libWeWorkFinanceSdk_C.so")
    assert "GetChatData" not in lib.accessed
    assert lib.calls == []
    assert "NewSdk" in lib.accessed
    assert "DecryptData" in lib.accessed


def test_load_refuses_missing_path_and_key_material():
    with pytest.raises(FinanceSdkNotConfigured):
        FinanceSdk(ArchiveFinanceConfig()).load()
    with pytest.raises(FinanceSdkError):
        FinanceSdk(ArchiveFinanceConfig(sdk_path="/tmp/corp.key")).load()


def test_importing_sdk_does_not_load_ctypes(monkeypatch):
    def boom(path: str):
        raise AssertionError(f"ctypes loaded {path}")

    monkeypatch.setattr("ctypes.CDLL", boom)
    from importlib import reload

    import gateway.archive.finance_sdk as finance_sdk

    reload(finance_sdk)
    FinanceSdk(ArchiveFinanceConfig(pull_enabled=False))


def test_fixture_decrypt_writes_only_shadow_pending_archive(tmp_path):
    blob = seal_fixture(_sample(), key=FIXTURE_KEY)
    written = ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path)
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert files == [written]
    assert written.relative_to(tmp_path).parts[:3] == ("shadow", "pending", "archive")
    body = json.loads(written.read_text(encoding="utf-8"))
    assert body["fixture"] is True
    assert body["source"] == "fixture"
    assert body["kf_reply"] is False
    assert body["archive_message"] is False
    assert body["text"] == "fixture plaintext only"
    assert written.parent == sink_dir(tmp_path)


def test_fixture_rejects_production_shaped_payload(tmp_path):
    blob = json.dumps({
        "magic": "ai-wx-kf-archive-fixture-v1",
        "alg": "fixture-xor-v1",
        "encrypt_chat_msg": "real-looking",
        "encrypt_random_key": "abc",
        "publickey_ver": 3,
        "body": "aaaa",
    }).encode()
    with pytest.raises(FixtureRejected):
        ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path)
    assert list(tmp_path.rglob("*")) == []


def test_real_chatdata_shape_is_not_a_fixture(tmp_path):
    blob = json.dumps({
        "seq": 1,
        "msgid": "msg-real",
        "publickey_ver": 1,
        "encrypt_random_key": "k",
        "encrypt_chat_msg": "m",
    }).encode()
    with pytest.raises(FixtureRejected):
        ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path)
    assert not sink_dir(tmp_path).exists()


def test_sink_rejects_path_escape_and_non_fixture(tmp_path):
    escaped = _sample(fixture_id="../outside")
    blob = seal_fixture({**escaped, "fixture_id": "ok"}, key=FIXTURE_KEY)
    # seal 允许的 id 先通过，再在写入时用恶意 id 直接打 sink。
    from gateway.archive.shadow_sink import write_fixture_record

    with pytest.raises(SinkRejected):
        write_fixture_record(escaped, root=tmp_path)
    with pytest.raises(SinkRejected):
        write_fixture_record({"fixture": False, "source": "wecom", "fixture_id": "a", "text": "x"}, root=tmp_path)
    assert list(tmp_path.rglob("*")) == []
    written = ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path)
    assert written.name == "ok.json"


def test_fixture_ingest_does_not_write_kf_or_archive_tables(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/kf.db")
    from persistence import db
    from persistence.models import (
        ArchiveMessage,
        ClientProfile,
        HealthRecord,
        MessageLog,
        ProfilePending,
    )

    db.reset_for_tests()
    db.init_db()
    session = db.get_session()
    try:
        before = {
            "archive": session.query(ArchiveMessage).count(),
            "log": session.query(MessageLog).count(),
            "health": session.query(HealthRecord).count(),
            "pending": session.query(ProfilePending).count(),
            "client": session.query(ClientProfile).count(),
        }
        blob = seal_fixture(_sample("fxdb"), key=FIXTURE_KEY)
        ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path / "sink")
        session.expire_all()
        assert session.query(ArchiveMessage).count() == before["archive"]
        assert session.query(MessageLog).count() == before["log"]
        assert session.query(HealthRecord).count() == before["health"]
        assert session.query(ProfilePending).count() == before["pending"]
        assert session.query(ClientProfile).count() == before["client"]
    finally:
        session.close()
        db.reset_for_tests()


def test_fixture_ingest_does_not_call_shadow_repository(tmp_path, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("ShadowRepository.ingest_message was called")

    monkeypatch.setattr(
        "persistence.repositories.ShadowRepository.ingest_message",
        boom,
    )
    blob = seal_fixture(_sample("fxrepo"), key=FIXTURE_KEY)
    written = ingest_fixture_blob(blob, key=FIXTURE_KEY, root=tmp_path)
    assert written.is_file()


def test_archive_modules_do_not_import_kf_or_persistence():
    archive_dir = ROOT / "gateway" / "archive"
    for name in ARCHIVE_MODULES:
        tree = ast.parse((archive_dir / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for module in modules:
                assert not module.startswith(FORBIDDEN_IMPORT_PREFIXES), (
                    f"{name} imports {module}"
                )


def test_no_native_get_chat_data_call_in_gateway():
    for path in (ROOT / "gateway").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert ".GetChatData(" not in text
        assert "GetChatData(" not in text
    sdk_text = (ROOT / "gateway" / "archive" / "finance_sdk.py").read_text(encoding="utf-8")
    assert "def get_chat_data(" in sdk_text
    routes = (ROOT / "gateway" / "archive" / "routes.py").read_text(encoding="utf-8")
    main = (ROOT / "gateway" / "webhook" / "main.py").read_text(encoding="utf-8")
    assert "attempt_pull(" not in main
    assert ".get_chat_data(" not in main
    assert "get_chat_data" not in routes
    assert "attempt_pull" not in routes


def test_build_app_does_not_call_get_chat_data(monkeypatch, caplog):
    _clear_archive_env(monkeypatch)
    monkeypatch.setenv("ARCHIVE_PULL_ENABLED", "false")
    monkeypatch.setenv("WEWORK_ARCHIVE_SECRET", "archive-secret-should-not-log")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000002")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    import os
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43],
    )
    monkeypatch.setenv("WORKBENCH_TOKEN", "wb-test")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")

    def explode(*_args, **_kwargs):
        raise AssertionError("GetChatData entrypoint was called")

    monkeypatch.setattr("gateway.archive.finance_sdk.FinanceSdk.get_chat_data", explode)
    monkeypatch.setattr("gateway.archive.finance_sdk.FinanceSdk.load", explode)
    monkeypatch.setattr("gateway.archive.finance_sdk.FinanceSdk.init", explode)
    monkeypatch.setattr("gateway.archive.pull.attempt_pull", explode)

    import logging
    caplog.set_level(logging.INFO, logger="gateway")

    from gateway.webhook.main import build_app

    app = build_app()
    paths = _collect_paths(app)
    assert "/wecom/archive/callback" in paths
    assert "/wecom/archive/dev/ingest" in paths
    assert not any("chatdata" in path.lower() or path.rstrip("/").endswith("/pull") for path in paths)
    assert "GetChatData not called" in caplog.text
    assert "A-PR2 blocked" in caplog.text
    assert "archive-secret-should-not-log" not in caplog.text


def _collect_paths(app) -> list[str]:
    """FastAPI 把 include_router 记成 _IncludedRouter，路径在 original_router 上。"""
    paths: list[str] = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.append(path)
        original = getattr(route, "original_router", None)
        if original is None:
            continue
        for child in original.routes:
            child_path = getattr(child, "path", None)
            if isinstance(child_path, str):
                paths.append(child_path)
    return paths


def test_working_tree_has_no_pem_or_so():
    banned = []
    skip = {".git", ".venv", "venv", "__pycache__", ".pytest_cache"}
    for path in ROOT.rglob("*"):
        if any(part in skip for part in path.parts):
            continue
        if path.suffix in {".pem", ".so", ".key"}:
            banned.append(str(path.relative_to(ROOT)))
    assert banned == []
