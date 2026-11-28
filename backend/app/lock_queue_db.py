"""过闸队号 SQLite 库：连接管理与表结构。

队号库独立于内存示例数据（app.store），是过闸排班已发队号的唯一持久化落点：
- lock_queue            已发队号（迁移保留 + 新申报续发），(航次, 船闸) 唯一约束保证重送幂等；
- lock_queue_quarantine 无法识别/冲突的旧行隔离，原始数据完整留存可回查，不占已发号；
- lock_queue_meta       迁移批次与元信息，保证迁移只生效一次、重复执行不重复入库。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.config import settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS lock_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_no      TEXT NOT NULL UNIQUE,
    receipt_no    TEXT NOT NULL UNIQUE,
    voyage_id     INTEGER NOT NULL,
    lock_name     TEXT NOT NULL,
    apply_time    TEXT,
    issued_at     TEXT NOT NULL,
    source        TEXT NOT NULL,
    remark        TEXT,
    migrated      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (voyage_id, lock_name)
);

CREATE TABLE IF NOT EXISTS lock_queue_quarantine (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT NOT NULL,
    reason          TEXT NOT NULL,
    raw_payload     TEXT NOT NULL,
    queue_no        TEXT,
    voyage_id       INTEGER,
    lock_name       TEXT,
    receipt_no      TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS lock_queue_meta (
    meta_key       TEXT PRIMARY KEY,
    meta_value     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lock_queue_voyage ON lock_queue(voyage_id);
CREATE INDEX IF NOT EXISTS idx_lock_queue_lock ON lock_queue(lock_name);
"""

MIGRATION_DONE_KEY = "legacy_migration_applied"


def get_db_path() -> Path:
    return settings.lock_queue_db_path


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    """打开一个带外键、Row 工厂的连接；调用方负责关闭或使用 get_conn 上下文。"""
    path = Path(db_path) if db_path is not None else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def get_conn(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_schema(db_path: Path | str | None = None) -> None:
    """建表（幂等）。"""
    with get_conn(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
