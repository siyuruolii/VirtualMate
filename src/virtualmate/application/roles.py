"""编排角色生命周期操作，并在编辑或删除前校验角色是否正在回复。"""

from collections.abc import Callable
from contextlib import suppress
from typing import Literal, Protocol, assert_never, cast

from virtualmate.conversations import (
    AttachmentStore,
    Conversations,
    PersonaChangedField,
)
from virtualmate.roles import AvatarStore, Role, Roles, WorkspaceStore

_KEEP_WORKSPACE_DIR = object()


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


class RoleTaskGuard(Protocol):
    """为角色删除编排提供后台任务停止、进程树句柄释放与删除围栏的窄协议。"""

    def begin_role_delete(self, role_id: str) -> None:
        """声明角色进入删除流程，阻止继续启动新的后台任务。"""
        ...

    async def stop_role_tasks(self, role_id: str) -> None:
        """终止并等待该角色名下全部活动后台任务进程树退出。"""
        ...

    def finish_role_delete(self, role_id: str) -> None:
        """清理角色删除围栏状态。"""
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
        workspaces: WorkspaceStore | None = None,
        attachments: AttachmentStore | None = None,
        tasks: RoleTaskGuard | None = None,
    ) -> None:
        """接收角色仓储、运行状态守卫、可选头像/附件/工作区/任务守卫、会话仓储与人设变更回调。"""
        self.roles = roles
        self.runs = runs
        self.avatars = avatars
        self.conversations = conversations
        self._on_persona_updated = on_persona_updated
        self.workspaces = workspaces
        self.attachments = attachments
        self.tasks = tasks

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
        workspace_dir: str | None = None,
    ) -> Role:
        """创建并持久化新角色；未指定自定义工作区时准备托管默认目录，写库或建目录失败则尽力回滚。"""
        if avatar_base64 is not None and self.avatars is None:
            raise ValueError("未配置头像存储。")
        new_avatar = (
            self.avatars.save_base64(avatar_base64)
            if avatar_base64 is not None and self.avatars is not None
            else None
        )
        created_role: Role | None = None
        try:
            created_role = self.roles.create(
                name,
                soul,
                summary=summary,
                relationship=relationship,
                example_dialogue=example_dialogue,
                avatar=new_avatar,
                workspace_dir=workspace_dir,
            )
            if created_role.workspace_dir is None and self.workspaces is not None:
                self.workspaces.ensure_default(created_role.id)
            return created_role
        except Exception:
            if new_avatar is not None and self.avatars is not None:
                self.avatars.delete_best_effort(new_avatar)
            if created_role is not None:
                try:
                    self.roles.delete(created_role.id)
                except Exception:
                    pass
                if self.workspaces is not None:
                    self.workspaces.delete_managed_best_effort(created_role.id)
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
        workspace_dir: str | None | object = _KEEP_WORKSPACE_DIR,
    ) -> Role:
        """在角色无活动运行时更新其资料、头像与工作区目录，遵循写新、提交库、尽力删旧顺序。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法编辑角色。")
        existing = self.roles.get(role_id)

        def _commit_update(
            avatar_arg: str | None | object | None = None, *, keep_avatar: bool = False
        ) -> Role:
            """向角色仓储提交更新，按需透传头像与工作区目录覆盖参数。"""
            if keep_avatar:
                if workspace_dir is _KEEP_WORKSPACE_DIR:
                    return self.roles.update(
                        role_id,
                        name=name,
                        soul=soul,
                        summary=summary,
                        relationship=relationship,
                        example_dialogue=example_dialogue,
                    )
                return self.roles.update(
                    role_id,
                    name=name,
                    soul=soul,
                    summary=summary,
                    relationship=relationship,
                    example_dialogue=example_dialogue,
                    workspace_dir=cast("str | None", workspace_dir),
                )
            if workspace_dir is _KEEP_WORKSPACE_DIR:
                return self.roles.update(
                    role_id,
                    name=name,
                    soul=soul,
                    summary=summary,
                    relationship=relationship,
                    example_dialogue=example_dialogue,
                    avatar=avatar_arg,
                )
            return self.roles.update(
                role_id,
                name=name,
                soul=soul,
                summary=summary,
                relationship=relationship,
                example_dialogue=example_dialogue,
                avatar=avatar_arg,
                workspace_dir=cast("str | None", workspace_dir),
            )

        match avatar_action:
            case "keep":
                updated = _commit_update(keep_avatar=True)
            case "remove":
                updated = _commit_update(None)
                if existing.avatar and self.avatars is not None:
                    self.avatars.delete_best_effort(existing.avatar)
            case "replace":
                if self.avatars is None:
                    raise ValueError("未配置头像存储。")
                if avatar_base64 is None:
                    raise ValueError("头像图片数据无效。")
                new_avatar = self.avatars.save_base64(avatar_base64)
                try:
                    updated = _commit_update(new_avatar)
                except Exception:
                    self.avatars.delete_best_effort(new_avatar)
                    raise
                if existing.avatar:
                    self.avatars.delete_best_effort(existing.avatar)
            case _:
                assert_never(avatar_action)

        if updated.workspace_dir is None and self.workspaces is not None:
            self.workspaces.ensure_default(role_id)
        self._record_persona_update_if_needed(role_id, existing, updated)
        return updated

    def _delete_role_and_files(self, role_id: str) -> str | None:
        """执行角色级联删库与头像、附件、托管工作区清理并返回旧头像文件名。"""
        attachment_filenames: set[str] = (
            self.conversations.list_attachment_filenames(role_id)
            if self.conversations is not None and self.attachments is not None
            else set()
        )
        old_avatar = self.roles.delete(role_id)
        self.runs.clear_role_state(role_id)
        if old_avatar and self.avatars is not None:
            self.avatars.delete_best_effort(old_avatar)
        if self.attachments is not None:
            for filename in attachment_filenames:
                with suppress(ValueError):
                    self.attachments.delete_best_effort(filename)
        if self.workspaces is not None:
            self.workspaces.delete_managed_best_effort(role_id)
        return old_avatar

    def delete(self, role_id: str) -> str | None:
        """在角色无活动运行时级联删除角色，清理恢复状态、托管头像、聊天附件与托管默认工作区并返回旧头像文件名。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法删除角色。")
        return self._delete_role_and_files(role_id)

    async def delete_async(self, role_id: str) -> str | None:
        """先停止并等待该角色名下全部后台任务进程树释放句柄，再级联删除角色与托管文件。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法删除角色。")
        if self.tasks is not None:
            self.tasks.begin_role_delete(role_id)
            try:
                await self.tasks.stop_role_tasks(role_id)
                if self.runs.has_active_run(role_id):
                    raise ValueError("当前角色正在回复，暂时无法删除角色。")
                return self._delete_role_and_files(role_id)
            finally:
                self.tasks.finish_role_delete(role_id)
        return self._delete_role_and_files(role_id)
