"""持久化应用级全局工具能力配置到 SQLite 单行 app_settings 表。"""

import sqlite3
from datetime import UTC, datetime

from .settings import GlobalCapabilitySettings


class AppSettings:
    """封装 app_settings 单行表（id = 1）的读取与更新操作。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问全局设置记录。"""
        self.connection = connection

    def get(self) -> GlobalCapabilitySettings:
        """读取全局能力设置；尚未持久化过配置时返回默认配置。"""
        row = self.connection.execute(
            "SELECT payload FROM app_settings WHERE id = 1"
        ).fetchone()
        if row is None:
            return GlobalCapabilitySettings()
        return GlobalCapabilitySettings.model_validate_json(
            str(row["payload"]),
            context={"check_dir_exists": False},
        )

    def update(self, settings: GlobalCapabilitySettings) -> GlobalCapabilitySettings:
        """将已校验的全局能力设置写入或覆盖 app_settings 单行记录。"""
        now = datetime.now(UTC).isoformat()
        payload = settings.model_dump_json()
        with self.connection:
            self.connection.execute(
                """INSERT INTO app_settings (id, payload, updated_at)
                   VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       payload = excluded.payload,
                       updated_at = excluded.updated_at""",
                (payload, now),
            )
        return settings
