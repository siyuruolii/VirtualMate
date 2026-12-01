"""定义应用级全局工具能力开关与默认工作区配置模型。"""

from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict


def _normalize_optional_dir(value: object) -> object:
    """将空字符串或纯空白字符串归一化为 None，其余值保留原样以维持严格类型校验。"""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        return stripped
    return value


def _validate_existing_abs_dir(value: str | None) -> str | None:
    """校验非空默认工作区路径为已存在的绝对目录并规范化路径字符串。"""
    if value is None:
        return None
    if "\0" in value:
        raise ValueError("默认工作区目录路径不能包含空字符。")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("默认工作区目录必须是绝对路径。")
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
