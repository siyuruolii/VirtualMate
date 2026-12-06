import { useEffect, useRef, useState } from "react";
import {
  api,
  type ApprovalDetails,
  type ContextStats,
  type ConversationPreview,
  type DesktopSettingsState,
  type MemoryConsolidationOutcome,
  type MemoryMaintenanceState,
  type MessageEntry,
  type ModelCreateInput,
  type ModelSelectInput,
  type ModelsState,
  type ModelUpdateInput,
  type PendingInputsState,
  type Role,
  type RoleMemory,
} from "./api";
import { ChatPanel } from "./chat/ChatPanel";
import { ChatSidebar } from "./chat/ChatSidebar";
import type { PendingImage } from "./chat/imageHelpers";
import {
  acceptRun,
  applyUpdate,
  dismissBackgroundTask,
  emptyChat,
  setApprovalResolving,
  syncHistory,
  upsertBackgroundTask,
  type ChatState,
} from "./chat/state";
import { extractEntryPreview } from "./chat/timeFormat";
import { NavRail, type AppSection } from "./layout/NavRail";
import { TitleBar } from "./layout/TitleBar";
import type { MemoryFilters } from "./role-memory/MemoryPanel";
import { RoleAvatar } from "./roles/RoleAvatar";
import { RoleHubPanel } from "./roles/RoleHubPanel";
import { RoleSidebar, type RoleHubMode } from "./roles/RoleSidebar";
import { SettingsPanel, type SettingsTab } from "./settings/SettingsPanel";

const defaultMemoryFilters: MemoryFilters = {
  status: "active",
  category: "all",
  query: "",
};

function formatError(failure: unknown): string {
  return failure instanceof Error
    ? failure.message.replace(
        /^Error invoking remote method '[^']+': Error: /,
        "",
      )
    : "操作失败，请重试。";
}

function findLatestPreviewFromEntries(
  roleId: string,
  entries: MessageEntry[],
): ConversationPreview | null {
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const extracted = extractEntryPreview(entries[i]);
    if (extracted) {
      return {
        role_id: roleId,
        preview_text: extracted.preview_text,
        last_message_at: extracted.last_message_at,
      };
    }
  }
  return null;
}

function pickInitialRole(
  roles: Role[],
  previews: Record<string, ConversationPreview>,
): Role | undefined {
  if (!roles.length) return undefined;
  return [...roles].sort((a, b) => {
    const timeA = previews[a.id]?.last_message_at ?? a.created_at;
    const timeB = previews[b.id]?.last_message_at ?? b.created_at;
    if (timeA !== timeB) return timeB.localeCompare(timeA);
    return b.created_at.localeCompare(a.created_at);
  })[0];
}

export function App() {
  const [roles, setRoles] = useState<Role[]>([]);
  const [role, setRole] = useState<Role>();
  const [chats, setChats] = useState<Record<string, ChatState>>({});
  const [previews, setPreviews] = useState<Record<string, ConversationPreview>>(
    {},
  );
  const [contextStatsByRole, setContextStatsByRole] = useState<
    Record<string, ContextStats | null>
  >({});
  const [section, setSection] = useState<AppSection>("chat");
  const [previousSection, setPreviousSection] = useState<"chat" | "roles">(
    "chat",
  );
  const [roleHubMode, setRoleHubMode] = useState<RoleHubMode>({
    kind: "detail",
    tab: "profile",
  });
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
  const [modelsState, setModelsState] = useState<ModelsState | null>(null);
  const [settingsTab, setSettingsTab] = useState<SettingsTab>("models");
  const [modelUpdating, setModelUpdating] = useState(false);
  const [pendingImagesByRole, setPendingImagesByRole] = useState<
    Record<string, PendingImage[]>
  >({});
  const [enqueuingByRole, setEnqueuingByRole] = useState<
    Record<string, boolean>
  >({});
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  const roleRef = useRef<Role | undefined>(role);
  const sectionRef = useRef<AppSection>(section);
  const roleHubModeRef = useRef<RoleHubMode>(roleHubMode);
  const filtersRef = useRef<MemoryFilters>(memoryFilters);
  const completedConsolidationsRef = useRef<Set<string>>(new Set());

  roleRef.current = role;
  sectionRef.current = section;
  roleHubModeRef.current = roleHubMode;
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

  async function selectRole(
    selected: Role,
    options?: {
      nextSection?: "chat" | "roles";
      nextTab?: "profile" | "memory";
    },
  ) {
    const history = await api.history(selected.id);
    setRole(selected);
    setChats((current) => ({
      ...current,
      [selected.id]: syncHistory(current[selected.id] ?? emptyChat, history),
    }));
    setContextStatsByRole((current) => ({
      ...current,
      [selected.id]: history.context_stats ?? null,
    }));
    const latestPreview = findLatestPreviewFromEntries(
      selected.id,
      history.entries,
    );
    if (latestPreview) {
      setPreviews((current) => ({
        ...current,
        [selected.id]: latestPreview,
      }));
    }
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
    setMemories([]);
    setMemoryMaintenance(null);
    setMemoryFilters(defaultMemoryFilters);

    const targetSection = options?.nextSection;
    if (targetSection) {
      setSection(targetSection);
      setPreviousSection(targetSection);
    }
    const effectiveSection = targetSection ?? sectionRef.current;
    const effectiveTab =
      options?.nextTab ??
      (roleHubModeRef.current.kind === "detail"
        ? roleHubModeRef.current.tab
        : "profile");
    if (effectiveSection === "roles") {
      setRoleHubMode({ kind: "detail", tab: effectiveTab });
      if (effectiveTab === "memory") {
        await refreshMemories(selected.id, defaultMemoryFilters);
      }
    }
  }

  async function perform(action: () => Promise<void>): Promise<boolean> {
    setBusy(true);
    setError("");
    try {
      await action();
      return true;
    } catch (failure) {
      setError(formatError(failure));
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
      if (update.entry) {
        const nextPreview = extractEntryPreview(update.entry);
        if (nextPreview) {
          setPreviews((current) => ({
            ...current,
            [update.role_id]: {
              role_id: update.role_id,
              ...nextPreview,
            },
          }));
        }
      }
      if (update.event?.type === "compaction_end") {
        void api
          .history(update.role_id)
          .then((history) => {
            setChats((current) => ({
              ...current,
              [update.role_id]: syncHistory(
                current[update.role_id] ?? emptyChat,
                history,
              ),
            }));
            setContextStatsByRole((current) => ({
              ...current,
              [update.role_id]: history.context_stats ?? null,
            }));
          })
          .catch(() => {});
      }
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
        sectionRef.current === "roles" &&
        roleHubModeRef.current.kind === "detail" &&
        roleHubModeRef.current.tab === "memory"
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
        setEnqueuingByRole({});
        setChats((current) =>
          Object.fromEntries(
            Object.entries(current).map(([id, chat]) => [
              id,
              {
                entries: chat.entries,
                lastRunId: chat.lastRunId,
                lastSequence: chat.lastSequence,
                toolIntents: chat.toolIntents,
                backgroundTasks: chat.backgroundTasks,
                dismissedTaskIds: chat.dismissedTaskIds,
              },
            ]),
          ),
        );
      },
    );
    void perform(async () => {
      const [
        items,
        initialPreviews,
        initialPending,
        initialSettings,
        initialModels,
      ] = await Promise.all([
        api.roles(),
        api.chatPreviews(),
        api.pendingApprovals(),
        api.getSettings(),
        api.modelsState(),
      ]);
      setRoles(items);
      setPreviews(initialPreviews);
      setPendingApprovals(initialPending);
      setSettingsState(initialSettings);
      setModelsState(initialModels);
      const initialRole = pickInitialRole(items, initialPreviews);
      if (initialRole) {
        await selectRole(initialRole, { nextSection: "chat" });
      }
    });
    return () => {
      unsubscribe();
      unsubscribeFailure();
    };
  }, []);

  const chat = (role && chats[role.id]) || emptyChat;
  const notice = error || (section === "chat" ? chat.notice : "");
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
  const hasAnyPendingApproval = Object.keys(pendingApprovals).length > 0;

  function recordAcceptedRun(roleId: string, runId: string) {
    setChats((current) => ({
      ...current,
      [roleId]: acceptRun(current[roleId] ?? emptyChat, runId),
    }));
  }

  function setRoleEnqueuing(roleId: string, active: boolean) {
    setEnqueuingByRole((current) => {
      if (active) return { ...current, [roleId]: true };
      if (!(roleId in current)) return current;
      const next = { ...current };
      delete next[roleId];
      return next;
    });
  }

  function applyPendingInputsState(
    roleId: string,
    pendingInputs: PendingInputsState,
    startedRunId?: string | null,
  ) {
    setChats((current) => {
      const existing = current[roleId] ?? emptyChat;
      const withRun = startedRunId
        ? acceptRun(existing, startedRunId)
        : existing;
      return {
        ...current,
        [roleId]: {
          ...withRun,
          pendingInputs,
        },
      };
    });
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

  async function refreshActiveContextStats() {
    const currentRole = roleRef.current;
    if (!currentRole) return;
    const history = await api.history(currentRole.id);
    setContextStatsByRole((current) => ({
      ...current,
      [currentRole.id]: history.context_stats ?? null,
    }));
  }

  async function handleCreateModel(input: ModelCreateInput) {
    const next = await api.createModel(input);
    setModelsState(next);
    await refreshActiveContextStats().catch(() => {});
  }

  async function handleUpdateModel(input: ModelUpdateInput) {
    const next = await api.updateModel(input);
    setModelsState(next);
    await refreshActiveContextStats().catch(() => {});
  }

  async function handleDeleteModel(id: string) {
    const next = await api.deleteModel(id);
    setModelsState(next);
    await refreshActiveContextStats().catch(() => {});
  }

  async function handleSelectModels(input: ModelSelectInput) {
    setError("");
    setModelUpdating(true);
    try {
      const next = await api.selectModel(input);
      setModelsState(next);
      await refreshActiveContextStats().catch(() => {});
    } catch (failure) {
      setError(formatError(failure));
    } finally {
      setModelUpdating(false);
    }
  }

  function openSettings(initialTab: SettingsTab = "models") {
    setError("");
    setSettingsTab(initialTab);
    if (section !== "settings") {
      setPreviousSection(section);
    }
    void perform(async () => {
      const [nextSettings, nextModels] = await Promise.all([
        api.getSettings(),
        api.modelsState(),
      ]);
      setSettingsState(nextSettings);
      setModelsState(nextModels);
      setSection("settings");
    });
  }

  function openCreateRole(fromSection: "chat" | "roles") {
    setError("");
    setPreviousSection(fromSection);
    setSection("roles");
    setRoleHubMode({ kind: "create" });
  }

  function handleNavSelect(target: AppSection) {
    setError("");
    if (target === "settings") {
      openSettings("models");
      return;
    }
    if (target === "chat") {
      setPreviousSection("chat");
      setSection("chat");
      return;
    }
    setPreviousSection("roles");
    setSection("roles");
    if (roleHubMode.kind === "create") {
      setRoleHubMode({ kind: "detail", tab: "profile" });
    } else if (roleHubMode.tab === "memory" && role) {
      void perform(() => refreshMemories(role.id, memoryFilters));
    }
  }

  return (
    <div className="app-frame">
      <TitleBar />
      <div
        className={`app-shell ${section === "settings" ? "app-shell-no-sidebar" : ""}`}
      >
        <NavRail
          section={section}
          busy={busy}
          hasPendingApproval={hasAnyPendingApproval}
          onSelectSection={handleNavSelect}
        />

        {section === "chat" && (
          <ChatSidebar
            roles={roles}
            selectedRoleId={role?.id}
            previews={previews}
            pendingApprovals={pendingApprovals}
            busy={busy}
            onSelectRole={(item) =>
              void perform(() => selectRole(item, { nextSection: "chat" }))
            }
            onCreateRole={() => openCreateRole("chat")}
          />
        )}

        {section === "roles" && (
          <RoleSidebar
            roles={roles}
            selectedRoleId={role?.id}
            roleHubMode={roleHubMode}
            pendingApprovals={pendingApprovals}
            busy={busy}
            onSelectRole={(item) =>
              void perform(() =>
                selectRole(item, {
                  nextSection: "roles",
                  nextTab:
                    roleHubMode.kind === "detail" ? roleHubMode.tab : "profile",
                }),
              )
            }
            onCreateRole={() => openCreateRole("roles")}
          />
        )}

        <main>
          {section === "chat" && (
            <header>
              {role ? (
                <>
                  <div className="header-role">
                    <RoleAvatar role={role} size="md" />
                    <div>
                      <strong>{role.name}</strong>
                      {role.summary && <p>{role.summary}</p>}
                    </div>
                  </div>
                  <div className="form-actions">
                    <button
                      type="button"
                      className="quiet"
                      disabled={busy}
                      onClick={() => {
                        setError("");
                        setPreviousSection("chat");
                        setSection("roles");
                        setRoleHubMode({ kind: "detail", tab: "profile" });
                      }}
                    >
                      角色卡
                    </button>
                    <button
                      type="button"
                      className="quiet"
                      disabled={busy}
                      onClick={() =>
                        void perform(async () => {
                          await refreshMemories(role.id, memoryFilters);
                          setPreviousSection("chat");
                          setSection("roles");
                          setRoleHubMode({ kind: "detail", tab: "memory" });
                        })
                      }
                    >
                      角色记忆
                    </button>
                  </div>
                </>
              ) : (
                <div>
                  <strong>欢迎来到 VirtualMate</strong>
                  <p>为日常留一个可以说话的地方</p>
                </div>
              )}
            </header>
          )}

          {notice && (
            <div className="error" role="alert">
              {notice}
            </div>
          )}

          {section === "settings" && settingsState ? (
            <SettingsPanel
              state={settingsState}
              modelsState={modelsState}
              initialTab={settingsTab}
              busy={busy}
              onCancel={() => {
                setError("");
                setSection(previousSection);
              }}
              onSave={async (nextSettings) => {
                await perform(async () => {
                  setSettingsState(await api.updateSettings(nextSettings));
                  setSection(previousSection);
                });
              }}
              onCreateModel={handleCreateModel}
              onUpdateModel={handleUpdateModel}
              onDeleteModel={handleDeleteModel}
              onTestModel={(input) => api.testModel(input)}
            />
          ) : section === "roles" ? (
            <RoleHubPanel
              mode={roleHubMode}
              role={role}
              running={roleRunning}
              hasPendingApproval={roleHasPendingApproval}
              busy={busy}
              memories={memories}
              memoryMaintenance={memoryMaintenance}
              memoryFilters={memoryFilters}
              consolidatingRunId={activeConsolidationRunId}
              consolidationOutcome={
                role ? (consolidationOutcomes[role.id] ?? null) : null
              }
              onSelectTab={(nextTab) => {
                setError("");
                if (nextTab === "memory" && role) {
                  void perform(async () => {
                    await refreshMemories(role.id, memoryFilters);
                    setRoleHubMode({ kind: "detail", tab: "memory" });
                  });
                } else {
                  setRoleHubMode({ kind: "detail", tab: nextTab });
                }
              }}
              onGoToChat={() => {
                setError("");
                setPreviousSection("chat");
                setSection("chat");
              }}
              onCreateRole={async (input) => {
                await perform(async () => {
                  const created = await api.createRole(input);
                  const [items, nextPreviews] = await Promise.all([
                    api.roles(),
                    api.chatPreviews(),
                  ]);
                  setRoles(items);
                  setPreviews(nextPreviews);
                  setRoleHubMode({ kind: "detail", tab: "profile" });
                  await selectRole(created, { nextSection: "chat" });
                });
              }}
              onCancelCreate={() => {
                setError("");
                if (previousSection === "chat") {
                  setSection("chat");
                  setRoleHubMode({ kind: "detail", tab: "profile" });
                } else {
                  setRoleHubMode({ kind: "detail", tab: "profile" });
                }
              }}
              onUpdateRole={async (input) => {
                return perform(async () => {
                  const updated = await api.updateRole(input);
                  setRoles(await api.roles());
                  setRole(updated);
                });
              }}
              onDeleteRole={async () => {
                if (!role) return;
                const deletingId = role.id;
                await perform(async () => {
                  await api.deleteRole(deletingId);
                  setChats((current) => {
                    const next = { ...current };
                    delete next[deletingId];
                    return next;
                  });
                  setPreviews((current) => {
                    if (!(deletingId in current)) return current;
                    const next = { ...current };
                    delete next[deletingId];
                    return next;
                  });
                  setContextStatsByRole((current) => {
                    if (!(deletingId in current)) return current;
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
                  setPendingImagesByRole((current) => {
                    if (!(deletingId in current)) return current;
                    const next = { ...current };
                    delete next[deletingId];
                    return next;
                  });
                  setRoleEnqueuing(deletingId, false);
                  setMemories([]);
                  setMemoryMaintenance(null);
                  const [items, nextPreviews] = await Promise.all([
                    api.roles(),
                    api.chatPreviews(),
                  ]);
                  setRoles(items);
                  setPreviews(nextPreviews);
                  if (items[0]) {
                    await selectRole(items[0], {
                      nextSection: "roles",
                      nextTab: "profile",
                    });
                  } else {
                    setRole(undefined);
                    setSection("chat");
                    setPreviousSection("chat");
                    setRoleHubMode({ kind: "detail", tab: "profile" });
                  }
                });
              }}
              onStartCreateRole={() => openCreateRole("roles")}
              onMemoryFiltersChange={(next) => {
                if (!role) return;
                setMemoryFilters(next);
                void refreshMemories(role.id, next).catch((failure) => {
                  setError(formatError(failure));
                });
              }}
              onMemoryAdd={(input) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.addMemory(role.id, input);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onMemoryUpdate={(id, input) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.updateMemory(role.id, id, input);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onMemoryTogglePinned={(id, nextPinned) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.setMemoryPinned(role.id, id, nextPinned);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onMemoryArchive={(id) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.archiveMemory(role.id, id);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onMemoryRestore={(id) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.restoreMemory(role.id, id);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onMemoryDelete={(id) => {
                if (!role) return Promise.resolve(false);
                return perform(async () => {
                  await api.deleteMemory(role.id, id);
                  await refreshMemories(role.id, memoryFilters);
                });
              }}
              onStartConsolidation={async () => {
                if (!role) return;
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
                if (!role) return;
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
              contextStats={contextStatsByRole[role.id] ?? null}
              modelsState={modelsState}
              modelUpdating={modelUpdating}
              pendingImages={pendingImagesByRole[role.id] ?? []}
              busy={busy}
              consolidating={Boolean(activeConsolidationRunId)}
              enqueuing={Boolean(enqueuingByRole[role.id])}
              onPendingImagesChange={(updater) =>
                setPendingImagesByRole((current) => ({
                  ...current,
                  [role.id]: updater(current[role.id] ?? []),
                }))
              }
              onSend={(text, images) =>
                perform(async () => {
                  recordAcceptedRun(
                    role.id,
                    await api.send(role.id, text, images),
                  );
                })
              }
              onEnqueue={async (text, mode) => {
                const roleId = role.id;
                setError("");
                setRoleEnqueuing(roleId, true);
                try {
                  const result = await api.enqueueInput(roleId, text, mode);
                  applyPendingInputsState(
                    roleId,
                    result.pending_inputs,
                    result.kind === "started" ? result.run_id : null,
                  );
                  return true;
                } catch (failure) {
                  setError(formatError(failure));
                  return false;
                } finally {
                  setRoleEnqueuing(roleId, false);
                }
              }}
              onUpdatePendingInput={async (inputId, patch) => {
                const roleId = role.id;
                setError("");
                setRoleEnqueuing(roleId, true);
                try {
                  const nextState = await api.updatePendingInput(
                    roleId,
                    inputId,
                    patch,
                  );
                  applyPendingInputsState(roleId, nextState);
                  return true;
                } catch (failure) {
                  setError(formatError(failure));
                  return false;
                } finally {
                  setRoleEnqueuing(roleId, false);
                }
              }}
              onRemovePendingInput={async (inputId) => {
                const roleId = role.id;
                setError("");
                setRoleEnqueuing(roleId, true);
                try {
                  const nextState = await api.removePendingInput(
                    roleId,
                    inputId,
                  );
                  applyPendingInputsState(roleId, nextState);
                  return true;
                } catch (failure) {
                  setError(formatError(failure));
                  return false;
                } finally {
                  setRoleEnqueuing(roleId, false);
                }
              }}
              onResumePendingInputs={async () => {
                const roleId = role.id;
                setError("");
                setRoleEnqueuing(roleId, true);
                try {
                  const result = await api.resumePendingInputs(roleId);
                  applyPendingInputsState(
                    roleId,
                    result.pending_inputs,
                    result.kind === "started" ? result.run_id : null,
                  );
                  return true;
                } catch (failure) {
                  setError(formatError(failure));
                  return false;
                } finally {
                  setRoleEnqueuing(roleId, false);
                }
              }}
              onClearPendingInputs={async () => {
                const roleId = role.id;
                const itemIds = (chats[roleId]?.pendingInputs?.items ?? []).map(
                  (item) => item.id,
                );
                if (!itemIds.length) return true;
                setError("");
                setRoleEnqueuing(roleId, true);
                try {
                  let nextState: PendingInputsState | null = null;
                  for (const itemId of itemIds) {
                    nextState = await api.removePendingInput(roleId, itemId);
                  }
                  if (nextState) {
                    applyPendingInputsState(roleId, nextState);
                  }
                  return true;
                } catch (failure) {
                  setError(formatError(failure));
                  return false;
                } finally {
                  setRoleEnqueuing(roleId, false);
                }
              }}
              onRecover={(action) =>
                void perform(async () => {
                  recordAcceptedRun(
                    role.id,
                    await api.recover(role.id, action),
                  );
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
              onResolveApproval={async (
                runId,
                approvalId,
                decision,
                reason,
              ) => {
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
              onSelectModels={handleSelectModels}
              onManageModels={() => openSettings("models")}
              onGetTask={async (taskId) => {
                const roleId = role.id;
                const fetched = await api.getTask(roleId, taskId);
                if (fetched) {
                  setChats((current) => ({
                    ...current,
                    [roleId]: upsertBackgroundTask(
                      current[roleId] ?? emptyChat,
                      fetched,
                      { fromPoll: true },
                    ),
                  }));
                }
                return fetched;
              }}
              onStopTask={async (taskId) => {
                const roleId = role.id;
                try {
                  const stopped = await api.stopTask(roleId, taskId);
                  if (stopped) {
                    setChats((current) => ({
                      ...current,
                      [roleId]: upsertBackgroundTask(
                        current[roleId] ?? emptyChat,
                        stopped,
                      ),
                    }));
                  }
                } catch (failure) {
                  setError(formatError(failure));
                }
              }}
              onDismissTask={(taskId) => {
                const roleId = role.id;
                setChats((current) => ({
                  ...current,
                  [roleId]: dismissBackgroundTask(
                    current[roleId] ?? emptyChat,
                    taskId,
                  ),
                }));
              }}
            />
          ) : (
            <section className="welcome">
              <div className="editor-symbol">✦</div>
              <h1>让陪伴，有自己的性格。</h1>
              <p>创建一个角色，从今天想说的话开始。</p>
              <button
                type="button"
                disabled={busy}
                onClick={() => openCreateRole("chat")}
              >
                创建第一个角色
              </button>
            </section>
          )}
        </main>
      </div>
    </div>
  );
}
