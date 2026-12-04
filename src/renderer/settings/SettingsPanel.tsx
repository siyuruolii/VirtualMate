import { useState, type FormEvent } from "react";
import type { DesktopSettingsState, GlobalCapabilitySettings } from "../api";

export function SettingsPanel({
  state,
  busy,
  onSave,
  onCancel,
}: {
  state: DesktopSettingsState;
  busy: boolean;
  onSave: (settings: GlobalCapabilitySettings) => Promise<void>;
  onCancel: () => void;
}) {
  const [defaultWorkspaceDir, setDefaultWorkspaceDir] = useState(
    state.settings.default_workspace_dir ?? "",
  );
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

  async function handlePickDirectory() {
    if (!window.virtualmate.pickDirectory) return;
    const picked = await window.virtualmate.pickDirectory();
    if (picked) setDefaultWorkspaceDir(picked);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    await onSave({
      default_workspace_dir: defaultWorkspaceDir.trim() || null,
      workspace_read_enabled: workspaceReadEnabled,
      workspace_write_enabled: workspaceWriteEnabled,
      web_enabled: webEnabled,
      host_command_enabled: hostCommandEnabled,
    });
  }

  return (
    <section className="settings-panel" aria-label="全局设置">
      <div className="settings-header">
        <div>
          <h1>全局能力与工作区设置</h1>
          <p>
            全局能力开关与默认工作区统一作用于全部角色（高风险操作仍需逐次人工审批）；所有变更将在下一轮对话开始时生效，进行中的运行保持原冻结配置。
          </p>
        </div>
      </div>

      {state.project_root_override && (
        <div className="override-banner" role="status">
          <strong>环境变量覆盖生效中：</strong>
          检测到 <code>VIRTUALMATE_PROJECT_ROOT</code>
          ，所有角色将优先使用 <code>{state.project_root_override}</code>
          （优先级高于下方全局默认目录）。
        </div>
      )}

      <form onSubmit={submit} className="settings-cards">
        <div className="settings-card">
          <div className="field-group field-group-last">
            <label htmlFor="global-workspace-dir">全局默认工作区目录</label>
            <div className="path-picker-row">
              <input
                id="global-workspace-dir"
                type="text"
                value={defaultWorkspaceDir}
                onChange={(e) => setDefaultWorkspaceDir(e.target.value)}
                placeholder="未配置（可填写已存在的绝对目录路径）"
                disabled={busy}
              />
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
              {defaultWorkspaceDir && (
                <button
                  type="button"
                  className="quiet"
                  disabled={busy}
                  onClick={() => setDefaultWorkspaceDir("")}
                >
                  清空
                </button>
              )}
            </div>
            <p className="field-hint">
              未配置任何工作区时，系统不会向模型开放工作区文件工具或本机命令。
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
            <span>允许工作区只读（find_files / read / search_files）</span>
          </label>

          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={workspaceWriteEnabled}
              onChange={(e) => setWorkspaceWriteEnabled(e.target.checked)}
            />
            <span>允许工作区写入与软删除（write / edit / delete_file）</span>
          </label>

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

        <div className="form-actions">
          <button
            type="button"
            className="quiet"
            disabled={busy}
            onClick={onCancel}
          >
            返回
          </button>
          <button type="submit" disabled={busy}>
            保存设置
          </button>
        </div>
      </form>
    </section>
  );
}
