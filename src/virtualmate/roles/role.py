"""定义角色身份、角色卡字段与可选工作区目录模型，集中维护角色各字段的校验约束。"""

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
    ValidationInfo,
)


def _normalize_optional_text(value: object) -> object:
    """将空字符串或纯空白字符串归一化为 None，其余值保持原样以保留严格类型校验。"""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _normalize_optional_dir(value: object) -> object:
    """将空字符串或纯空白目录路径归一化为 None，非空字符串去除首尾空白。"""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        return stripped
    return value


def _should_check_dir_exists(info: ValidationInfo) -> bool:
    """根据校验上下文决定是否校验目录存在性；从数据库恢复历史记录时允许跳过。"""
    if isinstance(info.context, Mapping):
        return bool(info.context.get("check_dir_exists", True))
    return True


def _validate_existing_abs_dir(value: str | None, info: ValidationInfo) -> str | None:
    """校验非空角色工作区路径为绝对路径，并在写入校验时要求目录已存在且可访问。"""
    if value is None:
        return None
    if "\0" in value:
        raise ValueError("角色工作区目录路径不能包含空字符。")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("角色工作区目录必须是绝对路径。")
    if _should_check_dir_exists(info):
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("角色工作区目录不存在或不可访问。") from exc
        if not resolved.is_dir():
            raise ValueError("角色工作区路径必须是目录。")
    return str(path)


type RoleName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
type Soul = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
]
type OptionalRoleSummary = Annotated[
    Annotated[
        str,
        StringConstraints(
            strip_whitespace=True,
            min_length=1,
            max_length=120,
            pattern=r"^[^\r\n]+$",
        ),
    ]
    | None,
    BeforeValidator(_normalize_optional_text),
]
type OptionalRoleRelationship = Annotated[
    Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)
    ]
    | None,
    BeforeValidator(_normalize_optional_text),
]
type OptionalExampleDialogue = Annotated[
    Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]
    | None,
    BeforeValidator(_normalize_optional_text),
]
type AvatarFilename = Annotated[
    str, StringConstraints(pattern=r"^[0-9a-f]{32}\.(png|jpg|webp)$")
]
type OptionalWorkspaceDir = Annotated[
    str | None,
    BeforeValidator(_normalize_optional_dir),
    AfterValidator(_validate_existing_abs_dir),
]


class Role(BaseModel):
    """表示单个角色的完整设定、托管头像文件名、可选自定义工作区与时间戳元数据。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar: AvatarFilename | None = None
    workspace_dir: OptionalWorkspaceDir = None
    created_at: str
    updated_at: str
