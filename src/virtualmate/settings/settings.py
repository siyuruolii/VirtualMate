"""定义应用级全局工具能力开关与全局目录白名单配置模型。"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    ValidationInfo,
    field_validator,
)

MAX_ALLOWED_DIRECTORIES = 32


def _strip_dir_str(value: object) -> object:
    """若为字符串则去除首尾空白，保留非字符串值交由严格校验拦截。"""
    if isinstance(value, str):
        return value.strip()
    return value


def _should_check_dir_exists(info: ValidationInfo) -> bool:
    """根据校验上下文决定是否校验目录存在性；从数据库恢复历史配置时允许跳过。"""
    if isinstance(info.context, Mapping):
        return bool(info.context.get("check_dir_exists", True))
    return True


def _validate_allowed_dir(value: str, info: ValidationInfo) -> str:
    """校验允许目录为绝对路径并规范化，写入时要求目录已存在且可访问。"""
    if not value:
        raise ValueError("目录白名单条目不能为空。")
    if "\0" in value:
        raise ValueError("目录白名单路径不能包含空字符。")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("目录白名单条目必须是绝对路径。")
    if _should_check_dir_exists(info):
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("目录白名单条目不存在或不可访问。") from exc
        if not resolved.is_dir():
            raise ValueError("目录白名单条目必须是目录。")
        return str(resolved)
    return os.path.normpath(str(path))


type AllowedDir = Annotated[
    str,
    BeforeValidator(_strip_dir_str),
    AfterValidator(_validate_allowed_dir),
]


class GlobalCapabilitySettings(BaseModel):
    """应用级工具能力总开关与全局信任目录白名单配置。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    allowed_directories: tuple[AllowedDir, ...] = ()
    workspace_read_enabled: bool = True
    workspace_write_enabled: bool = True
    web_enabled: bool = True
    host_command_enabled: bool = False

    @field_validator("allowed_directories")
    @classmethod
    def _deduplicate_and_bound_allowed_directories(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        """按出现顺序去重并限制目录白名单最多 32 条。"""
        deduped: list[str] = []
        seen: set[str] = set()
        for item in value:
            key = os.path.normcase(item)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        if len(deduped) > MAX_ALLOWED_DIRECTORIES:
            raise ValueError(f"目录白名单最多支持 {MAX_ALLOWED_DIRECTORIES} 个目录。")
        return tuple(deduped)
