import { useEffect, useState, type FormEvent } from "react";
import type {
  DesktopSettingsState,
  GlobalCapabilitySettings,
  ModelCreateInput,
  ModelsState,
  ModelTestInput,
  ModelTestResult,
  ModelUpdateInput,
} from "../api";
import { ModelSettingsTab } from "./ModelSettingsTab";

const MAX_ALLOWED_DIRECTORIES = 32;

export type SettingsTab = "models" | "capabilities";

export function SettingsPanel({
  state,
  modelsState,
  initialTab = "models",
  busy,
  onSave,
  onCancel,
  onCreateModel,
  onUpdateModel,
  onDeleteModel,
  onTestModel,
}: {
  state: DesktopSettingsState;
  modelsState: ModelsState | null;
  initialTab?: SettingsTab;
  busy: boolean;
  onSave: (settings: GlobalCapabilitySettings) => Promise<void>;
  onCancel: () => void;
  onCreateModel: (input: ModelCreateInput) => Promise<void>;
  onUpdateModel: (input: ModelUpdateInput) => Promise<void>;
  onDeleteModel: (id: string) => Promise<void>;
  onTestModel: (input: ModelTestInput) => Promise<ModelTestResult>;
}) {
  const [activeTab, setActiveTab] = useState<SettingsTab>(initialTab);
  const [allowedDirectories, setAllowedDirectories] = useState<string[]>(
    state.settings.allowed_directories,
  );
  const [newDirectory, setNewDirectory] = useState("");
  const [dirError, setDirError] = useState("");
  const [workspaceReadEnabled, setWorkspaceReadEnabled] = useState(
    state.settings.workspace_read_enabled,
  );
  const [workspaceWriteEnabled, setWorkspaceWriteEnabled] = useState(
    state.settings.workspace_write_enabled,
  );
  const [webEnabled, setWebEnabled] = useState(state.settings.web_enabled);
  const [hostCommandEnabled, setHostCommandEnabled] = useState(
    state.settings.host_command_enabled,
  );
  const [maxModelRequestsInput, setMaxModelRequestsInput] = useState(
    state.settings.max_model_requests != null
      ? String(state.settings.max_model_requests)
      : "",
  );
  const [maxModelRequestsError, setMaxModelRequestsError] = useState("");

  useEffect(() => {
    setActiveTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    setMaxModelRequestsInput(
      state.settings.max_model_requests != null
        ? String(state.settings.max_model_requests)
        : "",
    );
    setMaxModelRequestsError("");
  }, [state.settings.max_model_requests]);

  function addDirectory(raw: string) {
    const trimmed = raw.trim();
    if (!trimmed) return;
    if (allowedDirectories.includes(trimmed)) {
      setNewDirectory("");
      setDirError("");
      return;
    }
    if (allowedDirectories.length >= MAX_ALLOWED_DIRECTORIES) {
      setDirError(`目录白名单最多支持 ${MAX_ALLOWED_DIRECTORIES} 个目录。`);
      return;
    }
    setAllowedDirectories((current) => [...current, trimmed]);
    setNewDirectory("");
    setDirError("");
  }

  function removeDirectory(index: number) {
    setAllowedDirectories((current) => current.filter((_, i) => i !== index));
    setDirError("");
  }

  async function handlePickDirectory() {
    if (!window.virtualmate.pickDirectory) return;
    const picked = await window.virtualmate.pickDirectory();
    if (picked) addDirectory(picked);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    const trimmedMax = maxModelRequestsInput.trim();
    let maxModelRequests: number | null = null;
    if (trimmedMax !== "") {
      if (!/^\d+$/.test(trimmedMax)) {
        setMaxModelRequestsError(
          "请输入 1 到 1000 之间的整数，或留空表示不限。",
        );
        return;
      }
      const parsed = Number(trimmedMax);
      if (!Number.isInteger(parsed) || parsed < 1 || parsed > 1000) {
        setMaxModelRequestsError(
          "请输入 1 到 1000 之间的整数，或留空表示不限。",
        );
        return;
      }
      maxModelRequests = parsed;
    }
    setMaxModelRequestsError("");
    await onSave({
      allowed_directories: allowedDirectories,
      workspace_read_enabled: workspaceReadEnabled,
      workspace_write_enabled: workspaceWriteEnabled,
      web_enabled: webEnabled,
      host_command_enabled: hostCommandEnabled,
      max_model_requests: maxModelRequests,
    });
  }

  return (
    <section className="settings-shell" aria-label="全局设置">
      <aside className="settings-sidebar" aria-label="设置分类">
        <div className="settings-sidebar-header">
          <h2>全局设置</h2>
        </div>

        <nav className="settings-nav" aria-label="设置菜单">
          <button
            type="button"
            data-testid="settings-tab-models"
            className={`settings-nav-item ${activeTab === "models" ? "active" : ""}`}
            aria-current={activeTab === "models" ? "page" : undefined}
            disabled={busy}
            onClick={() => setActiveTab("models")}
          >
            模型
          </button>
          <button
            type="button"
            data-testid="settings-tab-capabilities"
            className={`settings-nav-item ${activeTab === "capabilities" ? "active" : ""}`}
            aria-current={activeTab === "capabilities" ? "page" : undefined}
            disabled={busy}
            onClick={() => setActiveTab("capabilities")}
          >
            能力与目录
          </button>
        </nav>

        <div className="settings-sidebar-footer">
          <button
            type="button"
            className="quiet settings-back-button"
            disabled={busy}
            onClick={onCancel}
          >
            返回
          </button>
        </div>
      </aside>

      <div className="settings-content">
        {activeTab === "models" ? (
          <ModelSettingsTab
            modelsState={modelsState}
            busy={busy}
            onCreateModel={onCreateModel}
            onUpdateModel={onUpdateModel}
            onDeleteModel={onDeleteModel}
            onTestModel={onTestModel}
          />
        ) : (
          <div className="settings-panel">
            <div className="settings-header">
              <div>
                <h1>全局能力与目录白名单设置</h1>
                <p>
                  全局能力开关与信任目录白名单统一作用于全部角色（高风险操作仍需逐次人工审批）；所有变更将在下一轮对话开始时生效，进行中的运行保持原冻结配置。
                </p>
              </div>
            </div>

            {state.project_root_override && (
              <div className="override-banner" role="status">
                <strong>环境变量覆盖生效中：</strong>
                检测到 <code>VIRTUALMATE_PROJECT_ROOT</code>
                ，所有角色将优先使用 <code>
                  {state.project_root_override}
                </code>{" "}
                作为有效工作区（优先级高于角色工作区配置）。
              </div>
            )}

            <form onSubmit={submit} className="settings-cards">
              <div className="settings-card">
                <div className="field-group field-group-last">
                  <label htmlFor="allowed-dir-input">
                    全局信任目录白名单（最多 {MAX_ALLOWED_DIRECTORIES} 个）
                  </label>
                  <div className="path-picker-row">
                    <input
                      id="allowed-dir-input"
                      data-testid="allowed-dir-input"
                      type="text"
                      value={newDirectory}
                      onChange={(e) => {
                        setNewDirectory(e.target.value);
                        if (dirError) setDirError("");
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") {
                          e.preventDefault();
                          addDirectory(newDirectory);
                        }
                      }}
                      placeholder="输入已存在的绝对目录路径后点击添加"
                      disabled={busy}
                    />
                    <button
                      type="button"
                      className="quiet"
                      data-testid="add-allowed-dir"
                      disabled={busy || !newDirectory.trim()}
                      onClick={() => addDirectory(newDirectory)}
                    >
                      添加目录
                    </button>
                    {window.virtualmate.pickDirectory && (
                      <button
                        type="button"
                        className="quiet"
                        disabled={busy}
                        onClick={() => void handlePickDirectory()}
                      >
                        选择目录
                      </button>
                    )}
                  </div>
                  {dirError && (
                    <p className="field-error" role="alert">
                      {dirError}
                    </p>
                  )}
                  {allowedDirectories.length > 0 ? (
                    <ul
                      className="allowed-dir-list"
                      data-testid="allowed-dir-list"
                      aria-label="全局信任目录白名单"
                    >
                      {allowedDirectories.map((dir, index) => (
                        <li key={dir} className="allowed-dir-item">
                          <code>{dir}</code>
                          <button
                            type="button"
                            className="quiet"
                            disabled={busy}
                            aria-label={`移除目录 ${dir}`}
                            onClick={() => removeDirectory(index)}
                          >
                            移除
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="field-hint" data-testid="allowed-dir-empty">
                      尚未添加全局信任目录；写入或编辑角色工作区之外的文件时，将触发审批卡片确认。
                    </p>
                  )}
                  <p className="field-hint">
                    位于「当前角色有效工作区」或「全局信任目录白名单」内的{" "}
                    <code>write_file</code> / <code>edit_file</code>{" "}
                    自动放行；落在此范围之外的写入将触发人工确认。
                    <code>delete_file</code> 始终严格限制在角色工作区内。
                  </p>
                </div>
              </div>

              <fieldset className="capability-fieldset" disabled={busy}>
                <legend>全局能力域总开关</legend>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={workspaceReadEnabled}
                    onChange={(e) => setWorkspaceReadEnabled(e.target.checked)}
                  />
                  <span>
                    允许文件读取（list_dir / glob / grep / read_file）
                  </span>
                </label>
                <p className="field-hint checkbox-hint">
                  可在全机读取非敏感目录与文件（自动跳过凭据与恢复区，读取后触发本轮污点升级）。
                </p>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={workspaceWriteEnabled}
                    onChange={(e) => setWorkspaceWriteEnabled(e.target.checked)}
                  />
                  <span>
                    允许文件写入（write_file / edit_file / delete_file）
                  </span>
                </label>
                <p className="field-hint checkbox-hint">
                  工作区或全局信任白名单内 <code>write_file</code> /{" "}
                  <code>edit_file</code> 免审；区外路径触发人工审批；
                  <code>delete_file</code>{" "}
                  仅限角色工作区内软删除并始终需人工确认。
                </p>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={webEnabled}
                    onChange={(e) => setWebEnabled(e.target.checked)}
                  />
                  <span>允许联网抓取公开网页（web_fetch）</span>
                </label>

                <label className="checkbox-row">
                  <input
                    type="checkbox"
                    checked={hostCommandEnabled}
                    onChange={(e) => setHostCommandEnabled(e.target.checked)}
                  />
                  <span>允许执行本机宿主命令（bash 总开关）</span>
                </label>
                <p className="field-hint safety-note">
                  安全说明：默认保守关闭。开启后将对全部角色开放，且每次执行仍须经人工批准；命令将以当前本机系统账号权限运行。
                </p>
              </fieldset>

              <fieldset className="capability-fieldset" disabled={busy}>
                <legend>运行轮次限制</legend>
                <div className="field-group field-group-last">
                  <label htmlFor="max-model-requests-input">
                    单次运行模型请求轮次上限（可选，1–1000）
                  </label>
                  <input
                    id="max-model-requests-input"
                    data-testid="max-model-requests-input"
                    type="text"
                    inputMode="numeric"
                    value={maxModelRequestsInput}
                    onChange={(e) => {
                      setMaxModelRequestsInput(e.target.value);
                      if (maxModelRequestsError) {
                        setMaxModelRequestsError("");
                      }
                    }}
                    placeholder="不限（推荐，留空默认不限）"
                  />
                  {maxModelRequestsError && (
                    <p
                      className="field-error"
                      role="alert"
                      data-testid="max-model-requests-error"
                    >
                      {maxModelRequestsError}
                    </p>
                  )}
                  <p className="field-hint">
                    主对话默认不设轮次上限（依靠循环熔断与主动停止控制）；后台事件自动唤醒（
                    <code>wakeup</code>）始终受最多 <code>24</code>{" "}
                    轮安全网保护（取配置值与 <code>24</code>{" "}
                    的较小值）；通用子代理（
                    <code>spawn</code>）同步默认 <code>12</code> 轮、后台默认{" "}
                    <code>24</code>{" "}
                    轮（均受此配置上限约束，取配置值与默认上限的较小值）。
                  </p>
                </div>
              </fieldset>

              <div className="form-actions">
                <button type="submit" disabled={busy}>
                  保存设置
                </button>
              </div>
            </form>
          </div>
        )}
      </div>
    </section>
  );
}
