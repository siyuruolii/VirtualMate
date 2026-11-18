from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

type MemoryText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RoleMemory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    role_id: str
    text: MemoryText
