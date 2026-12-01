import { useEffect, useRef, useState } from "react";
import {
  api,
  type ApprovalDetails,
  type DesktopSettingsState,
  type MemoryConsolidationOutcome,
  type MemoryMaintenanceState,
  type Role,
  type RoleMemory,
} from "./api";
import { ChatPanel } from "./chat/ChatPanel";
import {
  acceptRun,
  applyUpdate,
  emptyChat,
  setApprovalResolving,
  syncHistory,
  type ChatState,
} from "./chat/state";
import { MemoryPanel, type MemoryFilters } from "./role-memory/MemoryPanel";
import { RoleAvatar } from "./roles/RoleAvatar";
import { RoleDetail } from "./roles/RoleDetail";
import { RoleForm } from "./roles/RoleForm";
import { SettingsPanel } from "./settings/SettingsPanel";

type ViewMode =
  | { kind: "chat" }
  | { kind: "create" }
  | { kind: "role-view" }
  | { kind: "role-edit" }
  | { kind: "memories" }
  | { kind: "settings" };

const defaultMemoryFilters: MemoryFilters = {
  status: "active",
  category: "all",
  query: "",
};

export function App() {
  const [roles, setRoles] = useState<Role[]>([]);
  const [role, setRole] = useState<Role>();
  const [chats, setChats] = useState<Record<string, ChatState>>({});
  const [view, setView] = useState<ViewMode>({ kind: "chat" });
  const [memories, setMemories] = useState<RoleMemory[]>([]);
  const [memoryMaintenance, setMemoryMaintenance] =
    useState<MemoryMaintenanceState | null>(null);
  const [memoryFilters, setMemoryFilters] =
    useState<MemoryFilters>(defaultMemoryFilters);
  const [consolidationRuns, setConsolidationRuns] = useState<
    Record<string, string>
  >({});
  const [consolidationOutcomes, setConsolidationOutcomes] = useState<
    Record<string, MemoryConsolidationOutcome>
  >({});
  const [pendingApprovals, setPendingApprovals] = useState<
    Record<string, ApprovalDetails>
  >({});
  const [settingsState, setSettingsState] =
    useState<DesktopSettingsState | null>(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  const roleRef = useRef<Role | undefined>(role);
  const viewRef = useRef<ViewMode>(view);
  const filtersRef = useRef<MemoryFilters>(memoryFilters);
  const completedConsolidationsRef = useRef<Set<string>>(new Set());
  roleRef.current = role;
  viewRef.current = view;
  filtersRef.current = memoryFilters;

  async function refreshMemories(roleId: string, filters: MemoryFilters) {
    const [items, maintenance] = await Promise.all([
      api.memories(roleId, {
        status: filters.status,
        category: filters.category === "all" ? null : filters.category,
        query: filters.query.trim() || null,
      }),
      api.memoryMaintenance(roleId),
    ]);
    if (roleRef.current?.id !== roleId) return;
    setMemories(items);
    setMemoryMaintenance(maintenance);
  }

  async function selectRole(selected: Role) {
    const history = await api.history(selected.id);
    setRole(selected);
    setChats((current) => ({
      ...current,
      [selected.id]: syncHistory(current[selected.id] ?? emptyChat, history),
    }));
    setPendingApprovals((current) => {
      const pending = history.pending_approval;
      if (pending) {
        return { ...current, [selected.id]: pending };
      }
      if (!(selected.id in current)) return current;
      const next = { ...current };
      delete next[selected.id];
      return next;
    });
    setView({ kind: "chat" });
    setMemories([]);
    setMemoryMaintenance(null);
    setMemoryFilters(defaultMemoryFilters);
  }

  async function perform(action: () => Promise<void>): Promise<boolean> {
    setBusy(true);
    setError("");
    try {
      await action();
      return true;
    } catch (failure) {
      setError(
        failure instanceof Error
          ? failure.message.replace(
              /^Error invoking remote method '[^']+': Error: /,
              "",
            )
          : "操作失败，请重试。",
      );
      return false;
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    const unsubscribe = window.virtualmate.onChatUpdate((update) => {
      setChats((current) => ({
        ...current,
        [update.role_id]: applyUpdate(
          current[update.role_id] ?? emptyChat,
          update,
        ),
      }));
      if (update.event?.type === "tool_approval_requested") {
        const requested = update.event;
        setPendingApprovals((current) => ({
          ...current,
          [update.role_id]: {
            approval_id: requested.approval_id,
            tool_call_id: requested.tool_call_id,
            tool_name: requested.tool_name,
            domain: requested.domain,
            risk_level: requested.risk_level,
            source: requested.source,
            summary: requested.summary,
            display: requested.display,
            tainted: requested.tainted,
            taint_warning: requested.taint_warning,
            claimed_intent: requested.claimed_intent,
          },
        }));
      } else if (
        update.event?.type === "tool_approval_resolved" ||
        update.event?.type === "agent_end" ||
        update.outcome
      ) {
        setPendingApprovals((current) => {
          if (!(update.role_id in current)) return current;
          const next = { ...current };
          delete next[update.role_id];
          return next;
        });
      }
      if (update.consolidation) {
        const consolidation = update.consolidation;
        completedConsolidationsRef.current.add(consolidation.run_id);
        setConsolidationRuns((current) => {
          if (!(update.role_id in current)) return current;
          const next = { ...current };
          delete next[update.role_id];
          return next;
        });
        setConsolidationOutcomes((current) => ({
          ...current,
          [update.role_id]: consolidation,
        }));
      }
      if (
        (update.memories_changed || update.consolidation) &&
        roleRef.current?.id === update.role_id &&
        viewRef.current.kind === "memories"
      ) {
        void refreshMemories(update.role_id, filtersRef.current).catch(
          () => {},
        );
      }
    });
    const unsubscribeFailure = window.virtualmate.onBackendFailure(
      (message) => {
        setError(message);
        setConsolidationRuns({});
        setPendingApprovals({});
        setChats((current) =>
          Object.fromEntries(
            Object.entries(current).map(([id, chat]) => [
              id,
              {
                entries: chat.entries,
                lastRunId: chat.lastRunId,
                lastSequence: chat.lastSequence,
                toolIntents: chat.toolIntents,
              },
            ]),
          ),
        );
      },
    );
    void perform(async () => {
      const [items, initialPending, initialSettings] = await Promise.all([
        api.roles(),
        api.pendingApprovals(),
        api.getSettings(),
      ]);
      setRoles(items);
      setPendingApprovals(initialPending);
      setSettingsState(initialSettings);
      if (items[0]) await selectRole(items[0]);
    });
    return () => {
      unsubscribe();
      unsubscribeFailure();
    };
  }, []);

  const chat = (role && chats[role.id]) || emptyChat;
  const notice = error || (view.kind === "chat" ? chat.notice : "");
  const activeConsolidationRunId = role
    ? (consolidationRuns[role.id] ?? null)
    : null;
  const roleHasPendingApproval = role
    ? Boolean(pendingApprovals[role.id])
    : false;
  const roleRunning =
    Boolean(chat.run) ||
    roleHasPendingApproval ||
    Boolean(activeConsolidationRunId);

  function recordAcceptedRun(roleId: string, runId: string) {
    setChats((current) => ({
      ...current,
      [roleId]: acceptRun(current[roleId] ?? emptyChat, runId),
    }));
  }

  function setStopping(roleId: string, runId: string, stopping: boolean) {
    setChats((current) => {
      const selected = current[roleId];
      if (selected?.run?.id !== runId) return current;
      return {
        ...current,
        [roleId]: { ...selected, run: { ...selected.run, stopping } },
      };
    });
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">✦</span>VirtualMate
        </div>
        <div className="sidebar-heading">
          <h2>我的角色</h2>
          <button
            className="icon-button"
            aria-label="创建角色"
            disabled={busy}
            onClick={() => {
              setView({ kind: "create" });
              setError("");
            }}
          >
            +
          </button>
        </div>
        <nav aria-label="角色">
          {roles.map((item) => {
            const hasPending = Boolean(pendingApprovals[item.id]);
            return (
              <button
                className={`role-button ${role?.id === item.id ? "selected" : ""}`}
                key={item.id}
                disabled={busy}
                onClick={() => void perform(() => selectRole(item))}
              >
                <RoleAvatar role={item} size="sm" />
                <span className="role-button-name">{item.name}</span>
                {hasPending && <span className="pending-badge">待确认</span>}
              </button>
            );
          })}
        </nav>
        {!roles.length && <p className="sidebar-empty">创建你的第一位伙伴</p>}
        <div className="sidebar-footer">
          <button
            type="button"
            className="quiet sidebar-settings-button"
            disabled={busy}
            onClick={() =>
              void perform(async () => {
                setSettingsState(await api.getSettings());
                setView({ kind: "settings" });
              })
            }
          >
            全局设置
          </button>
          <div className="local-note">角色、聊天记录与记忆保存在本机</div>
        </div>
      </aside>
      <main>
        <header>
          {view.kind === "settings" ? (
            <div>
              <strong>全局设置</strong>
              <p>管理工作区默认目录与能力总开关</p>
            </div>
          ) : view.kind === "create" ? (
            <div>
              <strong>创建角色</strong>
              <p>写下角色的灵魂设定</p>
            </div>
          ) : view.kind === "role-edit" && role ? (
            <div>
              <strong>编辑角色</strong>
              <p>{role.name}</p>
            </div>
          ) : role ? (
            <div className="header-role">
              <RoleAvatar role={role} size="md" />
              <div>
                <strong>{role.name}</strong>
                {role.summary && <p>{role.summary}</p>}
              </div>
            </div>
          ) : (
            <div>
              <strong>欢迎来到 VirtualMate</strong>
              <p>为日常留一个可以说话的地方</p>
            </div>
          )}
          {role &&
            view.kind !== "create" &&
            view.kind !== "role-edit" &&
            view.kind !== "settings" && (
              <div className="form-actions">
                <button
                  className="quiet"
                  disabled={busy}
                  onClick={() => {
                    setError("");
                    setView((current) =>
                      current.kind === "role-view"
                        ? { kind: "chat" }
                        : { kind: "role-view" },
                    );
                  }}
                >
                  {view.kind === "role-view" ? "返回聊天" : "角色卡"}
                </button>
                <button
                  className="quiet"
                  disabled={busy}
                  onClick={() =>
                    void perform(async () => {
                      if (view.kind === "memories") {
                        setView({ kind: "chat" });
                      } else {
                        await refreshMemories(role.id, memoryFilters);
                        setView({ kind: "memories" });
                      }
                    })
                  }
                >
                  {view.kind === "memories" ? "返回聊天" : "角色记忆"}
                </button>
              </div>
            )}
        </header>
        {notice && (
          <div className="error" role="alert">
            {notice}
          </div>
        )}
        {view.kind === "settings" && settingsState ? (
          <SettingsPanel
            state={settingsState}
            busy={busy}
            onCancel={() => {
              setError("");
              setView({ kind: "chat" });
            }}
            onSave={async (nextSettings) => {
              await perform(async () => {
                setSettingsState(await api.updateSettings(nextSettings));
                setView({ kind: "chat" });
              });
            }}
          />
        ) : view.kind === "create" ? (
          <RoleForm
            key="create"
            mode="create"
            busy={busy}
            onCancel={() => {
              setError("");
              setView({ kind: "chat" });
            }}
            onCreate={async (input) => {
              await perform(async () => {
                const created = await api.createRole(input);
                setRoles(await api.roles());
                await selectRole(created);
              });
            }}
          />
        ) : role && view.kind === "role-view" ? (
          <RoleDetail
            key={role.id}
            role={role}
            running={roleRunning}
            hasPendingApproval={roleHasPendingApproval}
            busy={busy}
            onEdit={() => {
              setError("");
              setView({ kind: "role-edit" });
            }}
            onDelete={async () => {
              const deletingId = role.id;
              await perform(async () => {
                await api.deleteRole(deletingId);
                setChats((current) => {
                  const next = { ...current };
                  delete next[deletingId];
                  return next;
                });
                setPendingApprovals((current) => {
                  if (!(deletingId in current)) return current;
                  const next = { ...current };
                  delete next[deletingId];
                  return next;
                });
                setMemories([]);
                setMemoryMaintenance(null);
                const items = await api.roles();
                setRoles(items);
                if (items[0]) {
                  await selectRole(items[0]);
                } else {
                  setRole(undefined);
                  setView({ kind: "chat" });
                }
              });
            }}
          />
        ) : role && view.kind === "role-edit" ? (
          <RoleForm
            key={`edit-${role.id}`}
            mode="edit"
            role={role}
            busy={busy}
            locked={roleRunning}
            onCancel={() => {
              setError("");
              setView({ kind: "role-view" });
            }}
            onUpdate={async (input) => {
              await perform(async () => {
                const updated = await api.updateRole(input);
                setRoles(await api.roles());
                setRole(updated);
                setView({ kind: "role-view" });
              });
            }}
          />
        ) : role && view.kind === "memories" ? (
          <MemoryPanel
            key={role.id}
            role={role}
            memories={memories}
            maintenance={memoryMaintenance}
            filters={memoryFilters}
            busy={busy}
            running={Boolean(chat.run)}
            consolidatingRunId={activeConsolidationRunId}
            consolidationOutcome={consolidationOutcomes[role.id] ?? null}
            onFiltersChange={(next) => {
              setMemoryFilters(next);
              void refreshMemories(role.id, next).catch((failure) => {
                setError(
                  failure instanceof Error
                    ? failure.message.replace(
                        /^Error invoking remote method '[^']+': Error: /,
                        "",
                      )
                    : "操作失败，请重试。",
                );
              });
            }}
            onUpdate={(id, input) =>
              perform(async () => {
                await api.updateMemory(role.id, id, input);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onTogglePinned={(id, nextPinned) =>
              perform(async () => {
                await api.setMemoryPinned(role.id, id, nextPinned);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onArchive={(id) =>
              perform(async () => {
                await api.archiveMemory(role.id, id);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onRestore={(id) =>
              perform(async () => {
                await api.restoreMemory(role.id, id);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onDelete={(id) =>
              perform(async () => {
                await api.deleteMemory(role.id, id);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onAdd={(input) =>
              perform(async () => {
                await api.addMemory(role.id, input);
                await refreshMemories(role.id, memoryFilters);
              })
            }
            onStartConsolidation={async () => {
              await perform(async () => {
                setConsolidationOutcomes((current) => {
                  const next = { ...current };
                  delete next[role.id];
                  return next;
                });
                const runId = await api.consolidateMemories(role.id);
                if (!completedConsolidationsRef.current.has(runId)) {
                  setConsolidationRuns((current) => ({
                    ...current,
                    [role.id]: runId,
                  }));
                }
              });
            }}
            onCancelConsolidation={async (runId) => {
              await perform(async () => {
                await api.cancelConsolidation(runId);
              });
            }}
            onDismissConsolidationOutcome={() => {
              setConsolidationOutcomes((current) => {
                const next = { ...current };
                delete next[role.id];
                return next;
              });
            }}
          />
        ) : role ? (
          <ChatPanel
            key={role.id}
            role={role}
            chat={chat}
            busy={busy || Boolean(activeConsolidationRunId)}
            onSend={(text) =>
              perform(async () => {
                recordAcceptedRun(role.id, await api.send(role.id, text));
              })
            }
            onRecover={(action) =>
              void perform(async () => {
                recordAcceptedRun(role.id, await api.recover(role.id, action));
              })
            }
            onStop={(id) => {
              setStopping(role.id, id, true);
              void perform(async () => {
                await api.stop(id);
              }).then((success) => {
                if (!success) setStopping(role.id, id, false);
              });
            }}
            onResolveApproval={async (runId, approvalId, decision, reason) => {
              const roleId = role.id;
              setChats((current) => ({
                ...current,
                [roleId]: setApprovalResolving(
                  current[roleId] ?? emptyChat,
                  runId,
                  approvalId,
                  true,
                ),
              }));
              const ok = await perform(async () => {
                await api.resolveApproval({
                  role_id: roleId,
                  run_id: runId,
                  approval_id: approvalId,
                  decision,
                  reason: reason ?? null,
                });
              });
              if (!ok) {
                setChats((current) => ({
                  ...current,
                  [roleId]: setApprovalResolving(
                    current[roleId] ?? emptyChat,
                    runId,
                    approvalId,
                    false,
                  ),
                }));
              }
            }}
          />
        ) : (
          <section className="welcome">
            <div className="editor-symbol">✦</div>
            <h1>让陪伴，有自己的性格。</h1>
            <p>创建一个角色，从今天想说的话开始。</p>
            <button
              disabled={busy}
              onClick={() => {
                setError("");
                setView({ kind: "create" });
              }}
            >
              创建第一个角色
            </button>
          </section>
        )}
      </main>
    </div>
  );
}
