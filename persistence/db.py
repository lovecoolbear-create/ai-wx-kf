"""数据库引擎与会话工厂

开发期默认 SQLite（零安装）；上线切 PostgreSQL 只改 .env 的 DATABASE_URL。
ORM 与仓储层对两种库完全一致（JSON 列两边都支持）。
"""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from shared.config.settings import load_dotenv

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_SQLITE = f"sqlite:///{_PROJECT_ROOT}/persistence/dev.db"

_engine = None
_SessionLocal: sessionmaker | None = None


def get_engine():
    global _engine
    if _engine is None:
        load_dotenv()
        url = os.environ.get("DATABASE_URL") or _DEFAULT_SQLITE
        if url.startswith("postgres") and "localhost" in url:
            # 开发机本地 PG 未启动时显式报错提示，不静默降级
            import sqlalchemy
            try:
                eng = create_engine(url, connect_args={"connect_timeout": 3})
                with eng.connect():
                    pass
                _engine = eng
            except sqlalchemy.exc.OperationalError as e:
                raise RuntimeError(
                    "DATABASE_URL 指向本地 PostgreSQL 但连接失败。"
                    "开发期请把 .env 的 DATABASE_URL 改为 sqlite 或注释掉（自动用 persistence/dev.db）。"
                ) from e
        else:
            _engine = create_engine(url)
    if _engine.url.get_backend_name() == "sqlite":
        _use_memory_journal(_engine)
    return _engine


def _use_memory_journal(engine) -> None:
    """SQLite journal 文件（dev.db-journal）的创建/删除会被沙箱拦截，
    开发库改用 MEMORY 日志模式规避（断电不保证持久，开发库可接受）。"""
    from sqlalchemy import event

    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=MEMORY")
        cur.close()


def get_session() -> Session:
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _SessionLocal()


def init_db() -> None:
    """建表（开发期 create_all；生产环境表结构变更必须走 Alembic 迁移——技术债 TODO）"""
    from . import models
    engine = get_engine()
    models.Base.metadata.create_all(engine)
    if engine.url.get_backend_name() == "sqlite":
        _sqlite_automigrate(engine)


def _sqlite_automigrate(engine) -> None:
    """开发期轻量迁移：create_all 不会给已存在的表补列，这里手动补（生产走 Alembic）"""
    from sqlalchemy import text
    additions = {
        "client_profile": [
            ("consented_at", "DATETIME"),
            ("consent_version", "VARCHAR(20)"),
            ("tags_confirmed", "BOOLEAN DEFAULT 0"),
            ("accept_outreach", "BOOLEAN DEFAULT 1"),
            ("is_advisor", "BOOLEAN DEFAULT 0"),
            ("shadow_data", "JSON DEFAULT '{}'"),
            ("profile_summary", "JSON DEFAULT '{}'"),
            ("service_mode", "VARCHAR(32) DEFAULT 'self'"),
            ("bound_advisor_userid", "VARCHAR(64)"),
            ("advisor_bound_at", "DATETIME"),
            # 只加可空列。不回填、不改写已有客户行。
            ("account_kind", "VARCHAR(16)"),
            ("consent_channel", "VARCHAR(32)"),
            ("consent_withdrawn_at", "DATETIME"),
            ("service_disabled_at", "DATETIME"),
            ("anonymized_at", "DATETIME"),
        ],
        "alert_log": [
            ("times", "INTEGER DEFAULT 1"),
            ("reply_text", "TEXT DEFAULT ''"),
        ],
        "health_record": [
            ("original_metrics", "JSON DEFAULT '[]'"),
            ("edited_at", "DATETIME"),
            ("ai_comment", "TEXT"),
            ("ai_comment_status", "VARCHAR(16)"),
            ("adherence", "VARCHAR(12)"),
            ("source", "VARCHAR(12) DEFAULT 'auto'"),
            ("exercise", "JSON DEFAULT '[]'"),
        ],
        "knowledge_item": [
            ("category", "VARCHAR(24) DEFAULT 'general'"),
            ("tags", "VARCHAR(128) DEFAULT ''"),
        ],
        "treatment_plan": [
            ("starts_on", "DATE"),
            ("ends_on", "DATE"),
        ],
        "advisor_task": [
            ("defer_until", "DATETIME"),
            ("defer_reason", "TEXT"),
            ("defer_hours", "INTEGER"),
        ],
        "product_catalog": [
            ("brand", "VARCHAR(64) DEFAULT ''"),
            ("sku_code", "VARCHAR(32) DEFAULT ''"),
            ("spec", "VARCHAR(64) DEFAULT ''"),
            ("price", "VARCHAR(24) DEFAULT ''"),
            ("category", "VARCHAR(32) DEFAULT ''"),
            ("health_function", "VARCHAR(120) DEFAULT ''"),
        ],
        "monthly_report_draft": [
            ("superseded_at", "DATETIME"),
            ("superseded_by_id", "INTEGER"),
        ],
        "weekly_report_draft": [
            ("superseded_at", "DATETIME"),
            ("superseded_by_id", "INTEGER"),
        ],
        "advice_draft": [
            ("superseded_at", "DATETIME"),
            ("superseded_by_id", "INTEGER"),
        ],
        "product_draft": [
            ("brand", "VARCHAR(64) DEFAULT ''"),
            ("sku_code", "VARCHAR(32) DEFAULT ''"),
            ("spec", "VARCHAR(64) DEFAULT ''"),
            ("price", "VARCHAR(24) DEFAULT ''"),
            ("category", "VARCHAR(32) DEFAULT ''"),
            ("health_function", "VARCHAR(120) DEFAULT ''"),
        ],
    }
    with engine.begin() as conn:
        for table, cols in additions.items():
            existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))}
            for name, ddl in cols:
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def reset_for_tests() -> None:
    """测试专用：清空引擎缓存"""
    global _engine, _SessionLocal
    _engine = None
    _SessionLocal = None
