"""定义角色身份及角色卡中的名称与角色灵魂，集中维护这些字段的文本约束。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

type RoleName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
type Soul = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)
]


class Role(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    name: RoleName
    soul: Soul
