import { useMemo, useState } from "react";
import type { ApprovalDetails, ConversationPreview, Role } from "../api";
import { RoleAvatar } from "../roles/RoleAvatar";
import { formatSessionTime } from "./timeFormat";

export function ChatSidebar({
  roles,
  selectedRoleId,
  previews,
  pendingApprovals,
  busy,
  onSelectRole,
  onCreateRole,
}: {
  roles: Role[];
  selectedRoleId?: string;
  previews: Record<string, ConversationPreview>;
  pendingApprovals: Record<string, ApprovalDetails>;
  busy: boolean;
  onSelectRole: (role: Role) => void;
  onCreateRole: () => void;
}) {
  const [query, setQuery] = useState("");

  const visibleRoles = useMemo(() => {
    const q = query.trim().toLowerCase();
    const sorted = [...roles].sort((a, b) => {
      const timeA = previews[a.id]?.last_message_at ?? a.created_at;
      const timeB = previews[b.id]?.last_message_at ?? b.created_at;
      if (timeA !== timeB) return timeB.localeCompare(timeA);
      return b.created_at.localeCompare(a.created_at);
    });
    if (!q) return sorted;
    return sorted.filter((item) => {
      const preview = previews[item.id]?.preview_text ?? "";
      return (
        item.name.toLowerCase().includes(q) ||
        (item.summary ?? "").toLowerCase().includes(q) ||
        preview.toLowerCase().includes(q)
      );
    });
  }, [roles, previews, query]);

  return (
    <aside className="sidebar chat-sidebar">
      <div className="sidebar-search-row">
        <div className="sidebar-search-box">
          <svg
            className="sidebar-search-icon"
            width="14"
            height="14"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
          >
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
          <input
            type="search"
            aria-label="搜索角色"
            placeholder="搜索角色"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
        <button
          type="button"
          className="icon-button sidebar-add-button"
          aria-label="创建角色"
          title="创建角色"
          disabled={busy}
          onClick={onCreateRole}
        >
          +
        </button>
      </div>

      <nav aria-label="角色" className="sidebar-nav">
        {visibleRoles.map((item) => {
          const preview = previews[item.id];
          const hasPending = Boolean(pendingApprovals[item.id]);
          const timeText = preview?.last_message_at
            ? formatSessionTime(preview.last_message_at)
            : "";
          const snippet =
            preview?.preview_text || item.summary || "开始一段对话";

          return (
            <button
              type="button"
              className={`role-button ${selectedRoleId === item.id ? "selected" : ""}`}
              key={item.id}
              disabled={busy}
              onClick={() => onSelectRole(item)}
            >
              <RoleAvatar role={item} size="sm" />
              <span className="role-button-body">
                <span className="role-button-top">
                  <span className="role-button-name">{item.name}</span>
                  {timeText && (
                    <span className="role-button-time">{timeText}</span>
                  )}
                </span>
                <span className="role-button-bottom">
                  <span className="role-button-preview">{snippet}</span>
                  {hasPending && <span className="pending-badge">待确认</span>}
                </span>
              </span>
            </button>
          );
        })}
      </nav>

      {!roles.length ? (
        <p className="sidebar-empty">创建你的第一位伙伴</p>
      ) : (
        !visibleRoles.length && <p className="sidebar-empty">没有匹配的角色</p>
      )}
    </aside>
  );
}
