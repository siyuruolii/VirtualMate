import type { ApprovalDetails, Role } from "../api";
import { RoleAvatar } from "./RoleAvatar";

export type RoleHubMode =
  { kind: "detail"; tab: "profile" | "memory" } | { kind: "create" };

export function RoleSidebar({
  roles,
  selectedRoleId,
  roleHubMode,
  pendingApprovals,
  busy,
  onSelectRole,
  onCreateRole,
}: {
  roles: Role[];
  selectedRoleId?: string;
  roleHubMode: RoleHubMode;
  pendingApprovals: Record<string, ApprovalDetails>;
  busy: boolean;
  onSelectRole: (role: Role) => void;
  onCreateRole: () => void;
}) {
  return (
    <aside className="sidebar role-sidebar">
      <div className="role-sidebar-top">
        <button
          type="button"
          className="role-create-button"
          aria-label="创建角色"
          disabled={busy}
          onClick={onCreateRole}
        >
          + 新建
        </button>
      </div>

      <div className="sidebar-section-label">全部角色 {roles.length}</div>

      <nav aria-label="角色" className="sidebar-nav">
        {roles.map((item) => {
          const hasPending = Boolean(pendingApprovals[item.id]);
          const isSelected =
            roleHubMode.kind === "detail" && selectedRoleId === item.id;
          return (
            <button
              type="button"
              className={`role-button role-hub-item ${isSelected ? "selected" : ""}`}
              key={item.id}
              disabled={busy}
              onClick={() => onSelectRole(item)}
            >
              <RoleAvatar role={item} size="sm" />
              <span className="role-button-body">
                <span className="role-button-top">
                  <span className="role-button-name">{item.name}</span>
                </span>
                <span className="role-button-bottom">
                  <span className="role-button-preview">
                    {item.summary || "未填写角色简介"}
                  </span>
                  {hasPending && <span className="pending-badge">待确认</span>}
                </span>
              </span>
            </button>
          );
        })}
      </nav>

      {!roles.length && (
        <p className="sidebar-empty">点击上方「+ 新建」创建第一位角色</p>
      )}
    </aside>
  );
}
