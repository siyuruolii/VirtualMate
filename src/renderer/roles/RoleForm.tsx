import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import {
  type AvatarChange,
  type Role,
  type RoleCreateInput,
  type RoleUpdateInput,
} from "../api";
import { RoleAvatar } from "./RoleAvatar";

const MAX_AVATAR_BYTES = 2 * 1024 * 1024;

function normalizeOptional(value: string): string | null {
  return value.trim() ? value : null;
}

export function RoleForm({
  mode,
  role,
  busy,
  locked = false,
  onCreate,
  onUpdate,
  onCancel,
}: {
  mode: "create" | "edit";
  role?: Role;
  busy: boolean;
  locked?: boolean;
  onCreate?: (input: RoleCreateInput) => Promise<void>;
  onUpdate?: (input: RoleUpdateInput) => Promise<void>;
  onCancel: () => void;
}) {
  const isEdit = mode === "edit";
  const controlsDisabled = busy || (isEdit && locked);
  const [name, setName] = useState(isEdit ? (role?.name ?? "") : "");
  const [soul, setSoul] = useState(isEdit ? (role?.soul ?? "") : "");
  const [summary, setSummary] = useState(isEdit ? (role?.summary ?? "") : "");
  const [relationship, setRelationship] = useState(
    isEdit ? (role?.relationship ?? "") : "",
  );
  const [exampleDialogue, setExampleDialogue] = useState(
    isEdit ? (role?.example_dialogue ?? "") : "",
  );
  const [workspaceDir, setWorkspaceDir] = useState(
    isEdit ? (role?.workspace_dir ?? "") : "",
  );
  const [avatarChange, setAvatarChange] = useState<AvatarChange>({
    kind: "keep",
  });
  const [previewDataUrl, setPreviewDataUrl] = useState<string | null>(null);
  const [avatarError, setAvatarError] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  const hasExistingAvatar =
    isEdit && avatarChange.kind === "keep" && Boolean(role?.avatar);
  const hasAvatar = Boolean(previewDataUrl) || hasExistingAvatar;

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
  }

  async function handlePickWorkspace() {
    if (!window.virtualmate.pickDirectory) return;
    const picked = await window.virtualmate.pickDirectory();
    if (picked) setWorkspaceDir(picked);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (controlsDisabled) return;
    const normalizedWorkspace = workspaceDir.trim() || null;
    if (isEdit) {
      if (!role || !onUpdate) return;
      await onUpdate({
        role_id: role.id,
        name,
        soul,
        summary: normalizeOptional(summary),
        relationship: normalizeOptional(relationship),
        example_dialogue: normalizeOptional(exampleDialogue),
        avatar: avatarChange,
        workspace_dir: normalizedWorkspace,
      });
      return;
    }
    if (!onCreate) return;
    await onCreate({
      name,
      soul,
      summary: normalizeOptional(summary),
      relationship: normalizeOptional(relationship),
      example_dialogue: normalizeOptional(exampleDialogue),
      avatar_base64:
        avatarChange.kind === "replace" ? avatarChange.base64 : null,
      workspace_dir: normalizedWorkspace,
    });
  }

  const titleId = isEdit ? "edit-title" : "create-title";

  return (
    <section className="role-editor" aria-labelledby={titleId}>
      <div className="role-editor-header">
        {!isEdit && <div className="editor-symbol">✦</div>}
        <h1 id={titleId}>{isEdit ? "编辑角色卡" : "认识一位新伙伴"}</h1>
        <p>
          {isEdit
            ? "修改角色设定与头像，保存后将在下一轮回复中生效。"
            : "给角色一个名字，写下角色的身份、性格、语气和价值倾向。"}
        </p>
      </div>
      {isEdit && locked && (
        <p className="role-lock-banner" role="status">
          当前角色正在回复或等待工具审批，暂不可保存修改，请等待结束后再试。
        </p>
      )}
      <form onSubmit={submit} className="role-form-cards">
        <div className="role-profile-card">
          <div className="field-group field-group-last">
            <label htmlFor="role-avatar">角色头像</label>
            <div className="avatar-picker">
              {previewDataUrl ? (
                <img
                  className="role-avatar avatar-lg"
                  src={previewDataUrl}
                  alt="头像预览"
                />
              ) : (
                <RoleAvatar
                  role={{
                    id: role?.id ?? "new-role-preview",
                    name: name || role?.name || "?",
                    avatar: hasExistingAvatar ? (role?.avatar ?? null) : null,
                  }}
                  size="lg"
                />
              )}
              <div className="avatar-picker-controls">
                <div className="avatar-picker-actions">
                  <input
                    ref={fileInputRef}
                    id="role-avatar"
                    type="file"
                    accept="image/png,image/jpeg,image/webp"
                    disabled={busy}
                    onChange={handleAvatarChange}
                  />
                  {hasAvatar && (
                    <button
                      type="button"
                      className="quiet"
                      disabled={busy}
                      onClick={handleRemoveAvatar}
                    >
                      移除头像
                    </button>
                  )}
                </div>
                <p className="field-hint">
                  支持 PNG、JPG、WebP 格式，文件大小不超过 2 MB。
                </p>
                {avatarError && (
                  <p className="field-error" aria-live="polite">
                    {avatarError}
                  </p>
                )}
              </div>
            </div>
          </div>
        </div>

        <div className="role-profile-card">
          <div className="field-group">
            <label htmlFor="role-name">角色名称</label>
            <input
              id="role-name"
              autoFocus
              required
              maxLength={80}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="例如，小岚"
            />
          </div>

          <div className="field-group field-group-last">
            <label htmlFor="role-summary">一句话简介</label>
            <input
              id="role-summary"
              maxLength={120}
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
              placeholder="例如，喜欢手冲咖啡的温柔学姐"
            />
            <p className="field-hint">
              仅用于聊天顶部与角色概览展示，不会发给模型
            </p>
          </div>
        </div>

        <div className="role-profile-card">
          <div className="field-group field-group-last">
            <label htmlFor="role-soul">灵魂设定</label>
            <textarea
              id="role-soul"
              required
              rows={5}
              maxLength={8000}
              value={soul}
              onChange={(e) => setSoul(e.target.value)}
              placeholder="温和、务实，愿意倾听。用简短自然的中文交流。"
            />
          </div>
        </div>

        <div className="role-profile-card">
          <div className="field-group">
            <label htmlFor="role-relationship">与你的关系与称呼</label>
            <textarea
              id="role-relationship"
              rows={3}
              maxLength={400}
              value={relationship}
              onChange={(e) => setRelationship(e.target.value)}
              placeholder="例如，认识多年的老朋友，平常喊我小名或直接叫名字。"
            />
          </div>

          <div className="field-group field-group-last">
            <label htmlFor="role-example-dialogue">说话示例</label>
            <textarea
              id="role-example-dialogue"
              rows={4}
              maxLength={2000}
              value={exampleDialogue}
              onChange={(e) => setExampleDialogue(e.target.value)}
              placeholder="写下 1–3 句符合角色口吻的示范对话，用来定调语气与节奏。"
            />
          </div>
        </div>

        <div className="role-profile-card">
          <div className="field-group field-group-last">
            <label htmlFor="role-workspace-dir">角色工作区目录（可选）</label>
            {isEdit && role && (
              <p
                className="effective-workspace-row"
                data-testid="role-effective-workspace"
              >
                <span>当前生效工作区：</span>
                <code>{role.effective_workspace_dir}</code>
              </p>
            )}
            <div className="path-picker-row">
              <input
                id="role-workspace-dir"
                data-testid="role-workspace-input"
                type="text"
                value={workspaceDir}
                disabled={controlsDisabled}
                onChange={(e) => setWorkspaceDir(e.target.value)}
                placeholder="留空则使用角色专属托管工作区"
              />
              {window.virtualmate.pickDirectory && (
                <button
                  type="button"
                  className="quiet"
                  disabled={controlsDisabled}
                  onClick={() => void handlePickWorkspace()}
                >
                  选择目录
                </button>
              )}
              {workspaceDir.trim() && (
                <button
                  type="button"
                  className="quiet"
                  disabled={controlsDisabled}
                  onClick={() => setWorkspaceDir("")}
                >
                  恢复默认
                </button>
              )}
            </div>
            <p className="field-hint">
              留空时将自动创建并使用该角色专属的托管默认工作区；若配置自定义外部目录，删除角色时绝不会触碰该目录。
            </p>
          </div>
        </div>

        <div className="form-actions">
          <button
            type="button"
            className="quiet"
            onClick={onCancel}
            disabled={busy}
          >
            取消
          </button>
          <button disabled={controlsDisabled || !name.trim() || !soul.trim()}>
            {isEdit ? "保存修改" : "创建角色"}
          </button>
        </div>
      </form>
    </section>
  );
}
