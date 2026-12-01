"""定义应用级全局工具能力开关与默认工作区配置模型。"""

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    ValidationInfo,
)


def _normalize_optional_dir(value: object) -> object:
    """将空字符串或纯空白字符串归一化为 None，其余值保留原样以维持严格类型校验。"""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        return stripped
    return value


def _should_check_dir_exists(info: ValidationInfo) -> bool:
    """根据校验上下文决定是否校验目录存在性；从数据库恢复历史配置时允许跳过。"""
    if isinstance(info.context, Mapping):
        return bool(info.context.get("check_dir_exists", True))
    return True


def _validate_existing_abs_dir(value: str | None, info: ValidationInfo) -> str | None:
    """校验非空默认工作区路径为绝对路径，并在写入校验时要求目录已存在且可访问。"""
    if value is None:
        return None
    if "\0" in value:
        raise ValueError("默认工作区目录路径不能包含空字符。")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("默认工作区目录必须是绝对路径。")
    if _should_check_dir_exists(info):
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("默认工作区目录不存在或不可访问。") from exc
        if not resolved.is_dir():
            raise ValueError("默认工作区路径必须是目录。")
    return str(path)


type OptionalWorkspaceDir = Annotated[
    str | None,
    BeforeValidator(_normalize_optional_dir),
    AfterValidator(_validate_existing_abs_dir),
]


class GlobalCapabilitySettings(BaseModel):
    """应用级工具能力总开关与全局默认工作区配置。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    default_workspace_dir: OptionalWorkspaceDir = None
    workspace_read_enabled: bool = True
    workspace_write_enabled: bool = True
    web_enabled: bool = True
    host_command_enabled: bool = False
