import { useRef, useState, type ChangeEvent } from "react";
import type {
  AvatarChange,
  MemoryAddInput,
  MemoryConsolidationOutcome,
  MemoryMaintenanceState,
  MemoryUpdateInput,
  Role,
  RoleCreateInput,
  RoleMemory,
  RoleUpdateInput,
} from "../api";
import { MemoryPanel, type MemoryFilters } from "../role-memory/MemoryPanel";
import { RoleAvatar } from "./RoleAvatar";
import { RoleForm } from "./RoleForm";
import { RoleProfileEditor } from "./RoleProfileEditor";
import type { RoleHubMode } from "./RoleSidebar";

const MAX_AVATAR_BYTES = 2 * 1024 * 1024;

function normalizeOptional(value: string): string | null {
  return value.trim() ? value : null;
}

function RoleHubDetail({
  role,
  tab,
  running,
  hasPendingApproval,
  busy,
  memories,
  memoryMaintenance,
  memoryFilters,
  consolidatingRunId,
  consolidationOutcome,
  onSelectTab,
  onGoToChat,
  onUpdateRole,
  onDeleteRole,
  onCreateFirstRole: _onCreateFirstRole,
  onMemoryFiltersChange,
  onMemoryAdd,
  onMemoryUpdate,
  onMemoryTogglePinned,
  onMemoryArchive,
  onMemoryRestore,
  onMemoryDelete,
  onStartConsolidation,
  onCancelConsolidation,
  onDismissConsolidationOutcome,
}: {
  role: Role;
  tab: "profile" | "memory";
  running: boolean;
  hasPendingApproval: boolean;
  busy: boolean;
  memories: RoleMemory[];
  memoryMaintenance: MemoryMaintenanceState | null;
  memoryFilters: MemoryFilters;
  consolidatingRunId: string | null;
  consolidationOutcome: MemoryConsolidationOutcome | null;
  onSelectTab: (tab: "profile" | "memory") => void;
  onGoToChat: () => void;
  onUpdateRole: (input: RoleUpdateInput) => Promise<boolean>;
  onDeleteRole: () => Promise<void>;
  onCreateFirstRole: () => void;
  onMemoryFiltersChange: (next: MemoryFilters) => void;
  onMemoryAdd: (input: MemoryAddInput) => Promise<boolean>;
  onMemoryUpdate: (id: string, input: MemoryUpdateInput) => Promise<boolean>;
  onMemoryTogglePinned: (id: string, pinned: boolean) => Promise<boolean>;
  onMemoryArchive: (id: string) => Promise<boolean>;
  onMemoryRestore: (id: string) => Promise<boolean>;
  onMemoryDelete: (id: string) => Promise<boolean>;
  onStartConsolidation: () => Promise<void>;
  onCancelConsolidation: (runId: string) => Promise<void>;
  onDismissConsolidationOutcome: () => void;
}) {
  void _onCreateFirstRole;
  const [name, setName] = useState(role.name);
  const [summary, setSummary] = useState(role.summary ?? "");
  const [soul, setSoul] = useState(role.soul);
  const [relationship, setRelationship] = useState(role.relationship ?? "");
  const [exampleDialogue, setExampleDialogue] = useState(
    role.example_dialogue ?? "",
  );
  const [workspaceDir, setWorkspaceDir] = useState(role.workspace_dir ?? "");
  const [avatarChange, setAvatarChange] = useState<AvatarChange>({
    kind: "keep",
  });
  const [previewDataUrl, setPreviewDataUrl] = useState<string | null>(null);
  const [avatarError, setAvatarError] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  const controlsDisabled = busy || running;
  const hasExistingAvatar =
    avatarChange.kind === "keep" && Boolean(role.avatar);
  const hasAvatar = Boolean(previewDataUrl) || hasExistingAvatar;

  const isDirty =
    name !== role.name ||
    soul !== role.soul ||
    normalizeOptional(summary) !== (role.summary ?? null) ||
    normalizeOptional(relationship) !== (role.relationship ?? null) ||
    normalizeOptional(exampleDialogue) !== (role.example_dialogue ?? null) ||
    (workspaceDir.trim() || null) !== (role.workspace_dir ?? null) ||
    avatarChange.kind !== "keep";

  function handleAvatarChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.size > MAX_AVATAR_BYTES) {
      setAvatarError("头像图片不能超过 2 MB。");
      event.target.value = "";
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result !== "string") return;
      const commaIndex = reader.result.indexOf(",");
      if (commaIndex === -1) return;
      const base64 = reader.result.slice(commaIndex + 1);
      setPreviewDataUrl(reader.result);
      setAvatarChange({ kind: "replace", base64 });
      setAvatarError("");
      if (tab !== "profile") {
        onSelectTab("profile");
      }
    };
    reader.onerror = () => {
      setAvatarError("读取头像文件失败，请重试。");
    };
    reader.readAsDataURL(file);
  }

  function handleRemoveAvatar() {
    setPreviewDataUrl(null);
    setAvatarChange({ kind: "remove" });
    setAvatarError("");
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
    if (tab !== "profile") {
      onSelectTab("profile");
    }
  }

  function handleReset() {
    setName(role.name);
    setSummary(role.summary ?? "");
    setSoul(role.soul);
    setRelationship(role.relationship ?? "");
    setExampleDialogue(role.example_dialogue ?? "");
    setWorkspaceDir(role.workspace_dir ?? "");
    setAvatarChange({ kind: "keep" });
    setPreviewDataUrl(null);
    setAvatarError("");
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  }

  async function handleSave() {
    if (controlsDisabled || !name.trim() || !soul.trim()) return;
    const nextWorkspaceDir = workspaceDir.trim() || null;
    const ok = await onUpdateRole({
      role_id: role.id,
      name,
      soul,
      summary: normalizeOptional(summary),
      relationship: normalizeOptional(relationship),
      example_dialogue: normalizeOptional(exampleDialogue),
      avatar: avatarChange,
      workspace_dir: nextWorkspaceDir,
    });
    if (ok) {
      setWorkspaceDir(nextWorkspaceDir ?? "");
      setAvatarChange({ kind: "keep" });
      setPreviewDataUrl(null);
      setAvatarError("");
      if (fileInputRef.current) {
        fileInputRef.current.value = "";
      }
    }
  }

  return (
    <div className="role-hub-detail">
      <div className="role-hero-card">
        <div className="role-hero-identity">
          {previewDataUrl ? (
            <img
              className="role-avatar avatar-lg"
              src={previewDataUrl}
              alt="头像预览"
            />
          ) : (
            <RoleAvatar
              role={{
                id: role.id,
                name: name.trim() || role.name,
                avatar: hasExistingAvatar ? role.avatar : null,
              }}
              size="lg"
            />
          )}
          <div className="role-hero-meta">
            <h1>{role.name}</h1>
            <p>{role.summary || "未填写角色简介"}</p>
            {avatarError && (
              <p className="field-error" aria-live="polite">
                {avatarError}
              </p>
            )}
          </div>
        </div>

        <div className="role-hero-avatar-actions">
          <label htmlFor="role-avatar" className="sr-only">
            角色头像
          </label>
          <input
            ref={fileInputRef}
            id="role-avatar"
            type="file"
            aria-label="角色头像"
            accept="image/png,image/jpeg,image/webp"
            className="sr-only"
            disabled={controlsDisabled}
            onChange={handleAvatarChange}
          />
          <button
            type="button"
            className="quiet"
            disabled={controlsDisabled}
            onClick={() => fileInputRef.current?.click()}
          >
            更换头像
          </button>
          {hasAvatar && (
            <button
              type="button"
              className="quiet"
              disabled={controlsDisabled}
              onClick={handleRemoveAvatar}
            >
              移除头像
            </button>
          )}
        </div>
      </div>

      <div className="role-hub-subnav">
        <div
          className="role-hub-tabs"
          role="tablist"
          aria-label="角色中心标签页"
        >
          <button
            type="button"
            role="tab"
            className={`role-tab ${tab === "profile" ? "active" : ""}`}
            aria-selected={tab === "profile"}
            disabled={busy}
            onClick={() => onSelectTab("profile")}
          >
            资料
          </button>
          <button
            type="button"
            role="tab"
            className={`role-tab ${tab === "memory" ? "active" : ""}`}
            aria-selected={tab === "memory"}
            disabled={busy}
            onClick={() => onSelectTab("memory")}
          >
            记忆
          </button>
        </div>

        <div className="role-hub-actions">
          <button
            type="button"
            className="quiet"
            disabled={busy}
            onClick={onGoToChat}
          >
            去聊天
          </button>
          {tab === "profile" && (
            <>
              <button
                type="button"
                className="quiet"
                disabled={controlsDisabled || !isDirty}
                onClick={handleReset}
              >
                重置
              </button>
              <button
                type="button"
                disabled={controlsDisabled || !name.trim() || !soul.trim()}
                onClick={() => void handleSave()}
              >
                保存
              </button>
            </>
          )}
        </div>
      </div>

      {running && (
        <p className="role-lock-banner" role="status">
          {hasPendingApproval
            ? "当前角色有待确认的工具审批，暂不可编辑或删除角色。"
            : "当前角色正在回复，暂不可编辑或删除。"}
        </p>
      )}

      {tab === "profile" ? (
        <RoleProfileEditor
          role={role}
          name={name}
          summary={summary}
          soul={soul}
          relationship={relationship}
          exampleDialogue={exampleDialogue}
          workspaceDir={workspaceDir}
          busy={busy}
          running={running}
          onNameChange={setName}
          onSummaryChange={setSummary}
          onSoulChange={setSoul}
          onRelationshipChange={setRelationship}
          onExampleDialogueChange={setExampleDialogue}
          onWorkspaceDirChange={setWorkspaceDir}
          onDelete={onDeleteRole}
        />
      ) : (
        <MemoryPanel
          key={role.id}
          role={role}
          memories={memories}
          maintenance={memoryMaintenance}
          filters={memoryFilters}
          busy={busy}
          running={running}
          consolidatingRunId={consolidatingRunId}
          consolidationOutcome={consolidationOutcome}
          onFiltersChange={onMemoryFiltersChange}
          onAdd={onMemoryAdd}
          onUpdate={onMemoryUpdate}
          onTogglePinned={onMemoryTogglePinned}
          onArchive={onMemoryArchive}
          onRestore={onMemoryRestore}
          onDelete={onMemoryDelete}
          onStartConsolidation={onStartConsolidation}
          onCancelConsolidation={onCancelConsolidation}
          onDismissConsolidationOutcome={onDismissConsolidationOutcome}
        />
      )}
    </div>
  );
}

export function RoleHubPanel({
  mode,
  role,
  running,
  hasPendingApproval,
  busy,
  memories,
  memoryMaintenance,
  memoryFilters,
  consolidatingRunId,
  consolidationOutcome,
  onSelectTab,
  onGoToChat,
  onCreateRole,
  onCancelCreate,
  onUpdateRole,
  onDeleteRole,
  onStartCreateRole,
  onMemoryFiltersChange,
  onMemoryAdd,
  onMemoryUpdate,
  onMemoryTogglePinned,
  onMemoryArchive,
  onMemoryRestore,
  onMemoryDelete,
  onStartConsolidation,
  onCancelConsolidation,
  onDismissConsolidationOutcome,
}: {
  mode: RoleHubMode;
  role?: Role;
  running: boolean;
  hasPendingApproval: boolean;
  busy: boolean;
  memories: RoleMemory[];
  memoryMaintenance: MemoryMaintenanceState | null;
  memoryFilters: MemoryFilters;
  consolidatingRunId: string | null;
  consolidationOutcome: MemoryConsolidationOutcome | null;
  onSelectTab: (tab: "profile" | "memory") => void;
  onGoToChat: () => void;
  onCreateRole: (input: RoleCreateInput) => Promise<void>;
  onCancelCreate: () => void;
  onUpdateRole: (input: RoleUpdateInput) => Promise<boolean>;
  onDeleteRole: () => Promise<void>;
  onStartCreateRole: () => void;
  onMemoryFiltersChange: (next: MemoryFilters) => void;
  onMemoryAdd: (input: MemoryAddInput) => Promise<boolean>;
  onMemoryUpdate: (id: string, input: MemoryUpdateInput) => Promise<boolean>;
  onMemoryTogglePinned: (id: string, pinned: boolean) => Promise<boolean>;
  onMemoryArchive: (id: string) => Promise<boolean>;
  onMemoryRestore: (id: string) => Promise<boolean>;
  onMemoryDelete: (id: string) => Promise<boolean>;
  onStartConsolidation: () => Promise<void>;
  onCancelConsolidation: (runId: string) => Promise<void>;
  onDismissConsolidationOutcome: () => void;
}) {
  if (mode.kind === "create") {
    return (
      <RoleForm
        key="create"
        mode="create"
        busy={busy}
        onCancel={onCancelCreate}
        onCreate={onCreateRole}
      />
    );
  }

  if (!role) {
    return (
      <section className="welcome">
        <div className="editor-symbol">✦</div>
        <h1>还没有创建角色</h1>
        <p>创建一个角色，写下灵魂设定并开启对话。</p>
        <button type="button" disabled={busy} onClick={onStartCreateRole}>
          创建第一个角色
        </button>
      </section>
    );
  }

  return (
    <RoleHubDetail
      key={role.id}
      role={role}
      tab={mode.tab}
      running={running}
      hasPendingApproval={hasPendingApproval}
      busy={busy}
      memories={memories}
      memoryMaintenance={memoryMaintenance}
      memoryFilters={memoryFilters}
      consolidatingRunId={consolidatingRunId}
      consolidationOutcome={consolidationOutcome}
      onSelectTab={onSelectTab}
      onGoToChat={onGoToChat}
      onUpdateRole={onUpdateRole}
      onDeleteRole={onDeleteRole}
      onCreateFirstRole={onStartCreateRole}
      onMemoryFiltersChange={onMemoryFiltersChange}
      onMemoryAdd={onMemoryAdd}
      onMemoryUpdate={onMemoryUpdate}
      onMemoryTogglePinned={onMemoryTogglePinned}
      onMemoryArchive={onMemoryArchive}
      onMemoryRestore={onMemoryRestore}
      onMemoryDelete={onMemoryDelete}
      onStartConsolidation={onStartConsolidation}
      onCancelConsolidation={onCancelConsolidation}
      onDismissConsolidationOutcome={onDismissConsolidationOutcome}
    />
  );
}
