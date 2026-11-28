"""SQLite 连接、建表与事务辅助。"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS garden (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    width       INTEGER NOT NULL CHECK (width BETWEEN 1 AND 200),
    height      INTEGER NOT NULL CHECK (height BETWEEN 1 AND 200),
    version     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id      TEXT PRIMARY KEY CHECK (id IN ('A', 'B')),
    name    TEXT NOT NULL,
    gate_x  INTEGER NOT NULL,
    gate_y  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS cells (
    x       INTEGER NOT NULL,
    y       INTEGER NOT NULL,
    owner   TEXT REFERENCES groups(id),
    PRIMARY KEY (x, y)
);

CREATE TABLE IF NOT EXISTS plants (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    x           INTEGER NOT NULL,
    y           INTEGER NOT NULL,
    species     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (x, y),
    FOREIGN KEY (x, y) REFERENCES cells(x, y)
);

CREATE TABLE IF NOT EXISTS orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    status         TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    cells_from_a   TEXT NOT NULL,
    cells_from_b   TEXT NOT NULL,
    transferred    TEXT NOT NULL DEFAULT '[]',
    reasons        TEXT NOT NULL DEFAULT '[]',
    note           TEXT,
    state_version  INTEGER NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transplant_batches (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id             TEXT NOT NULL CHECK (group_id IN ('A', 'B')),
    status               TEXT NOT NULL CHECK (status IN ('accepted', 'partial', 'rejected')),
    applied_count        INTEGER NOT NULL,
    held_count           INTEGER NOT NULL,
    applied              TEXT NOT NULL DEFAULT '[]',
    held                 TEXT NOT NULL DEFAULT '[]',
    note                 TEXT,
    state_version_before INTEGER NOT NULL,
    state_version_after  INTEGER NOT NULL,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transplant_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         INTEGER NOT NULL REFERENCES transplant_batches(id),
    plant_id         INTEGER NOT NULL,
    from_x           INTEGER NOT NULL,
    from_y           INTEGER NOT NULL,
    to_x             INTEGER NOT NULL,
    to_y             INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('applied', 'held')),
    component        INTEGER NOT NULL,
    species          TEXT,
    plant_created_at TEXT,
    reasons          TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_cells_owner ON cells(owner);
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(id DESC);
CREATE INDEX IF NOT EXISTS idx_plants_position ON plants(x, y);
CREATE INDEX IF NOT EXISTS idx_transplant_batches_created
    ON transplant_batches(id DESC);
CREATE INDEX IF NOT EXISTS idx_transplant_batches_group
    ON transplant_batches(group_id);
CREATE INDEX IF NOT EXISTS idx_transplant_items_batch
    ON transplant_items(batch_id);
"""


def database_path() -> str:
    """数据库文件路径；Docker 中由 DATABASE_PATH 指向持久卷。"""
    return os.environ.get("DATABASE_PATH", str(Path.cwd() / "garden.db"))


def connect() -> sqlite3.Connection:
    path = Path(database_path()).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None 让事务边界完全显式，便于 BEGIN IMMEDIATE。
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """写事务：立即取得写锁，保证“校验 + 落库”看到同一份最新地界。

    并发提交的植株登记、其他换地单会在 busy_timeout 内排队，而不会读到
    半成品的中间状态。校验就在写事务内完成，因此判定依据严格是落库瞬间
    已提交的地界和植株登记。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        conn.close()
