"""初始化本机 SQLite 连接和共享表结构，具体读写由业务仓储负责。"""

import sqlite3
from pathlib import Path


def connect(path: Path) -> sqlite3.Connection:
    """创建或打开数据库，启用外键约束并返回由调用方关闭的连接。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS roles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            soul TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            role_id TEXT UNIQUE NOT NULL REFERENCES roles(id),
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS message_entries (
            entry_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES conversations(id),
            position INTEGER NOT NULL CHECK (position > 0),
            created_at TEXT NOT NULL,
            message_id TEXT UNIQUE NOT NULL,
            message TEXT NOT NULL,
            UNIQUE (conversation_id, position)
        );
        CREATE TABLE IF NOT EXISTS role_memories (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            role_id TEXT NOT NULL REFERENCES roles(id),
            text TEXT NOT NULL CHECK (length(trim(text)) > 0)
        );
        CREATE INDEX IF NOT EXISTS role_saved_memories
            ON role_memories(role_id, position);
    """)
    return connection
