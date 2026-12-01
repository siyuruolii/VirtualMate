"""编排角色生命周期操作，并在编辑或删除前校验角色是否正在回复。"""

from collections.abc import Callable
from typing import Literal, Protocol, assert_never

from virtualmate.conversations import Conversations, PersonaChangedField
from virtualmate.roles import AvatarStore, Role, RoleCapabilities, Roles


def _diff_persona_fields(
    existing: Role, updated: Role
) -> tuple[PersonaChangedField, ...]:
    """按固定字段顺序比对角色编辑前后发生变化的提示词可见人设字段。"""
    changed: list[PersonaChangedField] = []
    if existing.name != updated.name:
        changed.append("name")
    if existing.soul != updated.soul:
        changed.append("soul")
    if existing.relationship != updated.relationship:
        changed.append("relationship")
    if existing.example_dialogue != updated.example_dialogue:
        changed.append("example_dialogue")
    return tuple(changed)


class RoleRunGuard(Protocol):
    """为角色生命周期编排提供运行状态查询与清理的窄协议。"""

    def has_active_run(self, role_id: str) -> bool:
        """判断指定角色当前是否存在未结束的活动运行。"""
        ...

    def clear_role_state(self, role_id: str) -> None:
        """在角色删除后清理该角色在内存中的运行派生状态。"""
        ...


class RoleLifecycle:
    """协调角色查询、创建、编辑、托管头像写入与级联删除，保护活动运行中的角色。"""

    def __init__(
        self,
        roles: Roles,
        runs: RoleRunGuard,
        avatars: AvatarStore | None = None,
        conversations: Conversations | None = None,
        on_persona_updated: Callable[[str], None] | None = None,
    ) -> None:
        """接收角色仓储、运行状态守卫、可选头像存储、会话仓储以及人设变更失效回调。"""
        self.roles = roles
        self.runs = runs
        self.avatars = avatars
        self.conversations = conversations
        self._on_persona_updated = on_persona_updated

    def _record_persona_update_if_needed(
        self, role_id: str, existing: Role, updated: Role
    ) -> None:
        """若本次编辑改变了提示词可见人设字段，则按需写入人设过渡记录并失效内存记忆快照。"""
        changed = _diff_persona_fields(existing, updated)
        if not changed:
            return
        if self.conversations is not None:
            self.conversations.append_persona_updated_if_has_history(
                role_id,
                changed_fields=changed,
                name=updated.name,
                relationship=updated.relationship,
            )
        if self._on_persona_updated is not None:
            self._on_persona_updated(role_id)

    def list(self) -> list[Role]:
        """按存储顺序返回全部角色。"""
        return self.roles.list()

    def get(self, role_id: str) -> Role:
        """按稳定标识查询单个角色，允许在角色回复期间读取。"""
        return self.roles.get(role_id)

    def create(
        self,
        name: str,
        soul: str,
        *,
        summary: str | None = None,
        relationship: str | None = None,
        example_dialogue: str | None = None,
        avatar_base64: str | None = None,
        capabilities: RoleCapabilities | None = None,
    ) -> Role:
        """创建并持久化新角色；带头像时先安全落盘，写库失败则回滚新头像文件。"""
        if avatar_base64 is None:
            return self.roles.create(
                name,
                soul,
                summary=summary,
                relationship=relationship,
                example_dialogue=example_dialogue,
                capabilities=capabilities,
            )
        if self.avatars is None:
            raise ValueError("未配置头像存储。")
        new_avatar = self.avatars.save_base64(avatar_base64)
        try:
            return self.roles.create(
                name,
                soul,
                summary=summary,
                relationship=relationship,
                example_dialogue=example_dialogue,
                avatar=new_avatar,
                capabilities=capabilities,
            )
        except Exception:
            self.avatars.delete_best_effort(new_avatar)
            raise

    def update(
        self,
        role_id: str,
        *,
        name: str,
        soul: str,
        summary: str | None = None,
        relationship: str | None = None,
        example_dialogue: str | None = None,
        avatar_action: Literal["keep", "remove", "replace"] = "keep",
        avatar_base64: str | None = None,
        capabilities: RoleCapabilities | None = None,
    ) -> Role:
        """在角色无活动运行时更新其资料、能力配置与头像，遵循写新、提交库、尽力删旧顺序。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法编辑角色。")
        existing = self.roles.get(role_id)

        match avatar_action:
            case "keep":
                updated = self.roles.update(
                    role_id,
                    name=name,
                    soul=soul,
                    summary=summary,
                    relationship=relationship,
                    example_dialogue=example_dialogue,
                    capabilities=capabilities,
                )
                self._record_persona_update_if_needed(role_id, existing, updated)
                return updated
            case "remove":
                updated = self.roles.update(
                    role_id,
                    name=name,
                    soul=soul,
                    summary=summary,
                    relationship=relationship,
                    example_dialogue=example_dialogue,
                    avatar=None,
                    capabilities=capabilities,
                )
                if existing.avatar and self.avatars is not None:
                    self.avatars.delete_best_effort(existing.avatar)
                self._record_persona_update_if_needed(role_id, existing, updated)
                return updated
            case "replace":
                if self.avatars is None:
                    raise ValueError("未配置头像存储。")
                if avatar_base64 is None:
                    raise ValueError("头像图片数据无效。")
                new_avatar = self.avatars.save_base64(avatar_base64)
                try:
                    updated = self.roles.update(
                        role_id,
                        name=name,
                        soul=soul,
                        summary=summary,
                        relationship=relationship,
                        example_dialogue=example_dialogue,
                        avatar=new_avatar,
                        capabilities=capabilities,
                    )
                except Exception:
                    self.avatars.delete_best_effort(new_avatar)
                    raise
                if existing.avatar:
                    self.avatars.delete_best_effort(existing.avatar)
                self._record_persona_update_if_needed(role_id, existing, updated)
                return updated
            case _:
                assert_never(avatar_action)

    def delete(self, role_id: str) -> str | None:
        """在角色无活动运行时级联删除角色，清理恢复状态与托管头像并返回旧文件名。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法删除角色。")
        old_avatar = self.roles.delete(role_id)
        self.runs.clear_role_state(role_id)
        if old_avatar and self.avatars is not None:
            self.avatars.delete_best_effort(old_avatar)
        return old_avatar
