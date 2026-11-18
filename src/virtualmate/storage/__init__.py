"""Shared local database connection and schema."""

import sqlite3
from pathlib import Path


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS roles (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            instructions TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            role_id TEXT NOT NULL REFERENCES roles(id),
            created_at TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '新对话'
        );
        CREATE TABLE IF NOT EXISTS messages (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            conversation_id TEXT NOT NULL REFERENCES conversations(id),
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            text TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS conversation_messages
            ON messages(conversation_id, position);
        CREATE INDEX IF NOT EXISTS role_conversations
            ON conversations(role_id, created_at);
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
