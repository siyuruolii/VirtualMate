"""初始化本机 SQLite 连接、v6 共享表结构与 FTS5 外部内容触发器，公开 CJK 分词工具。"""

import sqlite3
from pathlib import Path

from ._fts import build_fts_query as build_fts_query
from ._fts import tokenize_for_fts as tokenize_for_fts

SCHEMA_VERSION = 6


def connect(path: Path) -> sqlite3.Connection:
    """创建或打开 v6 数据库，校验结构版本、启用外键级联并返回由调用方关闭的连接。"""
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
        CREATE TABLE IF NOT EXISTS app_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS roles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL CHECK (length(trim(name)) > 0),
            soul TEXT NOT NULL CHECK (length(trim(soul)) > 0),
            summary TEXT CHECK (summary IS NULL OR length(trim(summary)) > 0),
            relationship TEXT CHECK (relationship IS NULL OR length(trim(relationship)) > 0),
            example_dialogue TEXT CHECK (example_dialogue IS NULL OR length(trim(example_dialogue)) > 0),
            avatar TEXT CHECK (avatar IS NULL OR length(avatar) > 0),
            capabilities TEXT NOT NULL DEFAULT '{{"preset":"companion","enabled_domains":["core","memory"],"workspace_dir":null}}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            role_id TEXT UNIQUE NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversation_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT UNIQUE NOT NULL,
            conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position > 0),
            kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
            created_at TEXT NOT NULL,
            message_id TEXT UNIQUE,
            payload TEXT NOT NULL,
            search_text TEXT NOT NULL DEFAULT '',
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
            id TEXT UNIQUE NOT NULL CHECK (length(trim(id)) > 0),
            role_id TEXT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            category TEXT NOT NULL CHECK (
                category IN ('preference', 'profile', 'relationship', 'project', 'note')
            ),
            text TEXT NOT NULL CHECK (length(trim(text)) > 0 AND length(text) <= 500),
            keywords TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
            pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
            superseded_by TEXT REFERENCES role_memories(id) ON DELETE SET NULL,
            source_entry_id TEXT REFERENCES conversation_entries(entry_id) ON DELETE SET NULL,
            expires_at TEXT CHECK (
                expires_at IS NULL OR (category = 'note' AND length(expires_at) = 10)
            ),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_recalled_at TEXT,
            search_text TEXT NOT NULL,
            CHECK (
                (status = 'active' AND superseded_by IS NULL)
                OR (status = 'archived' AND (superseded_by IS NULL OR superseded_by != id))
            )
        );

        CREATE INDEX IF NOT EXISTS idx_role_memories_active
            ON role_memories(role_id, status, pinned DESC, updated_at DESC, id);
        CREATE INDEX IF NOT EXISTS idx_role_memories_notes_expiry
            ON role_memories(role_id, status, category, pinned, expires_at, updated_at);

        CREATE TABLE IF NOT EXISTS role_memory_maintenance (
            role_id TEXT PRIMARY KEY REFERENCES roles(id) ON DELETE CASCADE,
            last_consolidated_at TEXT,
            writes_since_consolidation INTEGER NOT NULL DEFAULT 0 CHECK (writes_since_consolidation >= 0)
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS role_memories_fts USING fts5(
            search_text,
            content='role_memories',
            content_rowid='position',
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS role_memories_fts_ai AFTER INSERT ON role_memories BEGIN
            INSERT INTO role_memories_fts(rowid, search_text)
                VALUES (new.position, new.search_text);
        END;

        CREATE TRIGGER IF NOT EXISTS role_memories_fts_ad AFTER DELETE ON role_memories BEGIN
            INSERT INTO role_memories_fts(role_memories_fts, rowid, search_text)
                VALUES ('delete', old.position, old.search_text);
        END;

        CREATE TRIGGER IF NOT EXISTS role_memories_fts_au AFTER UPDATE OF search_text ON role_memories BEGIN
            INSERT INTO role_memories_fts(role_memories_fts, rowid, search_text)
                VALUES ('delete', old.position, old.search_text);
            INSERT INTO role_memories_fts(rowid, search_text)
                VALUES (new.position, new.search_text);
        END;

        CREATE VIRTUAL TABLE IF NOT EXISTS conversation_entries_fts USING fts5(
            search_text,
            content='conversation_entries',
            content_rowid='seq',
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS conversation_entries_fts_ai AFTER INSERT ON conversation_entries BEGIN
            INSERT INTO conversation_entries_fts(rowid, search_text)
                VALUES (new.seq, new.search_text);
        END;

        CREATE TRIGGER IF NOT EXISTS conversation_entries_fts_ad AFTER DELETE ON conversation_entries BEGIN
            INSERT INTO conversation_entries_fts(conversation_entries_fts, rowid, search_text)
                VALUES ('delete', old.seq, old.search_text);
        END;

        CREATE TRIGGER IF NOT EXISTS conversation_entries_fts_au AFTER UPDATE OF search_text ON conversation_entries BEGIN
            INSERT INTO conversation_entries_fts(conversation_entries_fts, rowid, search_text)
                VALUES ('delete', old.seq, old.search_text);
            INSERT INTO conversation_entries_fts(rowid, search_text)
                VALUES (new.seq, new.search_text);
        END;

        PRAGMA user_version = {SCHEMA_VERSION};
    """)
    return connection
