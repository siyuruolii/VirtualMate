"""定义角色身份与角色卡字段模型，集中维护角色各字段的校验约束。"""

from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    StringConstraints,
)


def _normalize_optional_text(value: object) -> object:
    """将空字符串或纯空白字符串归一化为 None，其余值保持原样以保留严格类型校验。"""
    if isinstance(value, str) and not value.strip():
        return None
    return value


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


class Role(BaseModel):
    """表示单个角色的完整设定、托管头像文件名与时间戳元数据。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar: AvatarFilename | None = None
    created_at: str
    updated_at: str
