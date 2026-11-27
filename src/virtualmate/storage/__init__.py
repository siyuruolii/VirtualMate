"""初始化本机 SQLite 连接和共享表结构，具体读写由业务仓储负责。"""

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 4


def connect(path: Path) -> sqlite3.Connection:
    """创建或打开 v4 数据库，校验结构版本、启用外键级联并返回由调用方关闭的连接。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")

    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    if (tables and version != SCHEMA_VERSION) or (version not in (0, SCHEMA_VERSION)):
        connection.close()
        raise ValueError(
            f"不支持的数据库结构版本（user_version={version}，期望 {SCHEMA_VERSION}）。"
        )

    connection.executescript(f"""
        CREATE TABLE IF NOT EXISTS roles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK (length(trim(name)) > 0),
            soul TEXT NOT NULL CHECK (length(trim(soul)) > 0),
            summary TEXT CHECK (summary IS NULL OR length(trim(summary)) > 0),
            relationship TEXT CHECK (relationship IS NULL OR length(trim(relationship)) > 0),
            example_dialogue TEXT CHECK (example_dialogue IS NULL OR length(trim(example_dialogue)) > 0),
            avatar TEXT CHECK (avatar IS NULL OR length(avatar) > 0),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            role_id TEXT UNIQUE NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversation_entries (
            entry_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position > 0),
            kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
            created_at TEXT NOT NULL,
            message_id TEXT UNIQUE,
            payload TEXT NOT NULL,
            UNIQUE (conversation_id, position),
            CHECK (
                (kind = 'message' AND message_id IS NOT NULL)
                OR (kind != 'message' AND message_id IS NULL)
            )
        );

        CREATE INDEX IF NOT EXISTS idx_conversation_entries_kind
            ON conversation_entries(conversation_id, kind, position);

        CREATE TABLE IF NOT EXISTS role_memories (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            text TEXT NOT NULL CHECK (length(trim(text)) > 0)
        );

        CREATE INDEX IF NOT EXISTS role_saved_memories
            ON role_memories(role_id, position);

        PRAGMA user_version = {SCHEMA_VERSION};
    """)
    return connection
