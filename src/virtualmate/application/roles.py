"""编排角色生命周期操作，并在编辑或删除前校验角色是否正在回复。"""

from typing import Protocol

from virtualmate.roles import Role, Roles


class RoleRunGuard(Protocol):
    """为角色生命周期编排提供运行状态查询与清理的窄协议。"""

    def has_active_run(self, role_id: str) -> bool:
        """判断指定角色当前是否存在未结束的活动运行。"""
        ...

    def clear_role_state(self, role_id: str) -> None:
        """在角色删除后清理该角色在内存中的运行派生状态。"""
        ...


class RoleLifecycle:
    """协调角色查询、创建、编辑与级联删除，保护活动运行中的角色。"""

    def __init__(self, roles: Roles, runs: RoleRunGuard) -> None:
        """接收角色仓储与运行状态守卫。"""
        self.roles = roles
        self.runs = runs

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
    ) -> Role:
        """创建并持久化新角色。"""
        return self.roles.create(
            name,
            soul,
            summary=summary,
            relationship=relationship,
            example_dialogue=example_dialogue,
        )

    def update(
        self,
        role_id: str,
        *,
        name: str,
        soul: str,
        summary: str | None = None,
        relationship: str | None = None,
        example_dialogue: str | None = None,
    ) -> Role:
        """在角色无活动运行时更新其资料字段。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法编辑角色。")
        return self.roles.update(
            role_id,
            name=name,
            soul=soul,
            summary=summary,
            relationship=relationship,
            example_dialogue=example_dialogue,
        )

    def delete(self, role_id: str) -> str | None:
        """在角色无活动运行时级联删除角色，清理恢复状态并返回旧头像文件名。"""
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在回复，暂时无法删除角色。")
        avatar = self.roles.delete(role_id)
        self.runs.clear_role_state(role_id)
        return avatar
