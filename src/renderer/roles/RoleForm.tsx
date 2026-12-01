import { useRef, useState, type ChangeEvent, type FormEvent } from "react";
import {
  CAPABILITY_DOMAIN_ORDER,
  ROLE_CAPABILITY_PRESETS,
  type AvatarChange,
  type CapabilityDomain,
  type Role,
  type RoleCapabilityPreset,
  type RoleCreateInput,
  type RoleUpdateInput,
} from "../api";
import { RoleAvatar } from "./RoleAvatar";

const MAX_AVATAR_BYTES = 2 * 1024 * 1024;

const DOMAIN_OPTIONS: readonly {
  domain: CapabilityDomain;
  label: string;
  required?: boolean;
}[] = [
  { domain: "core", label: "基础工具（core，始终启用）", required: true },
  { domain: "memory", label: "角色记忆与历史检索（memory）" },
  {
    domain: "workspace_read",
    label: "工作区只读（find_files / read / search_files）",
  },
  {
    domain: "workspace_write",
    label: "工作区写入与软删除（write / edit / delete_file）",
  },
  { domain: "web", label: "联网只读（web_fetch）" },
  { domain: "host_command", label: "本机宿主命令（bash）" },
];

function normalizeOptional(value: string): string | null {
  return value.trim() ? value : null;
}

function normalizeDomains(
  domains: Iterable<CapabilityDomain>,
): CapabilityDomain[] {
  const domainSet = new Set<CapabilityDomain>(domains);
  domainSet.add("core");
  return CAPABILITY_DOMAIN_ORDER.filter((domain) => domainSet.has(domain));
}

function inferPreset(
  domains: readonly CapabilityDomain[],
): RoleCapabilityPreset {
  for (const [candidate, presetDomains] of Object.entries(
    ROLE_CAPABILITY_PRESETS,
  ) as [
    Exclude<RoleCapabilityPreset, "custom">,
    readonly CapabilityDomain[],
  ][]) {
    if (
      domains.length === presetDomains.length &&
      domains.every((domain, idx) => domain === presetDomains[idx])
    ) {
      return candidate;
    }
  }
  return "custom";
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
  const [avatarChange, setAvatarChange] = useState<AvatarChange>({
    kind: "keep",
  });
  const [previewDataUrl, setPreviewDataUrl] = useState<string | null>(null);
  const [avatarError, setAvatarError] = useState("");
  const fileInputRef = useRef<HTMLInputElement>(null);

  const initialCapabilities = isEdit && role ? role.capabilities : undefined;
  const [preset, setPreset] = useState<RoleCapabilityPreset>(
    initialCapabilities?.preset ?? "companion",
  );
  const [enabledDomains, setEnabledDomains] = useState<CapabilityDomain[]>(
    initialCapabilities
      ? normalizeDomains(initialCapabilities.enabled_domains)
      : [...ROLE_CAPABILITY_PRESETS.companion],
  );
  const [workspaceDir, setWorkspaceDir] = useState(
    initialCapabilities?.workspace_dir ?? "",
  );

  const hasExistingAvatar =
    isEdit && avatarChange.kind === "keep" && Boolean(role?.avatar);
  const hasAvatar = Boolean(previewDataUrl) || hasExistingAvatar;

  function handlePresetChange(nextPreset: RoleCapabilityPreset) {
    setPreset(nextPreset);
    if (nextPreset !== "custom") {
      setEnabledDomains([...ROLE_CAPABILITY_PRESETS[nextPreset]]);
    }
  }

  function handleToggleDomain(domain: CapabilityDomain, checked: boolean) {
    if (domain === "core") return;
    const next = new Set(enabledDomains);
    if (checked) next.add(domain);
    else next.delete(domain);
    const normalized = normalizeDomains(next);
    setEnabledDomains(normalized);
    setPreset(inferPreset(normalized));
  }

  async function handlePickWorkspaceDir() {
    if (!window.virtualmate.pickDirectory) return;
    const picked = await window.virtualmate.pickDirectory();
    if (picked) setWorkspaceDir(picked);
  }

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

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (controlsDisabled) return;
    const capabilities = {
      preset,
      enabled_domains: normalizeDomains(enabledDomains),
      workspace_dir: workspaceDir.trim() || null,
    };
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
        capabilities,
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
      capabilities,
    });
  }

  const titleId = isEdit ? "edit-title" : "create-title";

  return (
    <section className="role-editor" aria-labelledby={titleId}>
      {!isEdit && <div className="editor-symbol">✦</div>}
      <h1 id={titleId}>{isEdit ? "编辑角色卡" : "认识一位新伙伴"}</h1>
      <p>
        {isEdit
          ? "修改角色设定、能力权限与头像，保存后将在下一轮回复中生效。"
          : "给角色一个名字，写下角色的身份、性格、语气和价值倾向。"}
      </p>
      {isEdit && locked && (
        <p className="thinking" role="status">
          当前角色正在回复或等待工具审批，权限与工作区已锁定，请等待结束后再保存。
        </p>
      )}
      <form onSubmit={submit}>
        <div className="field-group">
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

        <div className="field-group">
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

        <div className="field-group">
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

        <div className="field-group">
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

        <fieldset className="capability-fieldset" disabled={controlsDisabled}>
          <legend>工具能力与工作区</legend>

          <div className="field-group">
            <label htmlFor="role-capability-preset">能力预设</label>
            <select
              id="role-capability-preset"
              value={preset}
              onChange={(e) =>
                handlePresetChange(e.target.value as RoleCapabilityPreset)
              }
              disabled={controlsDisabled}
            >
              <option value="companion">纯净陪伴（companion）</option>
              <option value="assistant">信息与文档助手（assistant）</option>
              <option value="developer">开发工作台（developer）</option>
              <option value="custom">自定义（custom）</option>
            </select>
          </div>

          <div className="field-group">
            <span className="field-label">启用能力域</span>
            {DOMAIN_OPTIONS.map((option) => (
              <label key={option.domain} className="checkbox-row">
                <input
                  type="checkbox"
                  checked={enabledDomains.includes(option.domain)}
                  disabled={controlsDisabled || option.required}
                  onChange={(e) =>
                    handleToggleDomain(option.domain, e.target.checked)
                  }
                />
                <span>{option.label}</span>
              </label>
            ))}
          </div>

          <div className="field-group">
            <label htmlFor="role-workspace-dir">
              角色独立工作区目录（可选）
            </label>
            <div className="path-picker-row">
              <input
                id="role-workspace-dir"
                type="text"
                value={workspaceDir}
                onChange={(e) => setWorkspaceDir(e.target.value)}
                placeholder="留空则继承环境变量或全局默认工作区"
                disabled={controlsDisabled}
              />
              {window.virtualmate.pickDirectory && (
                <button
                  type="button"
                  className="quiet"
                  disabled={controlsDisabled}
                  onClick={() => void handlePickWorkspaceDir()}
                >
                  选择目录
                </button>
              )}
              {workspaceDir && (
                <button
                  type="button"
                  className="quiet"
                  disabled={controlsDisabled}
                  onClick={() => setWorkspaceDir("")}
                >
                  清空
                </button>
              )}
            </div>
            <p className="field-hint">
              留空时使用 VIRTUALMATE_PROJECT_ROOT
              或全局默认工作区；修改将在下一轮对话生效。
            </p>
          </div>
        </fieldset>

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
