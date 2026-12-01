import { useEffect, useState } from "react";
import type { CapabilityDomain, Role, RoleCapabilityPreset } from "../api";
import { RoleAvatar } from "./RoleAvatar";

const PRESET_LABELS: Record<RoleCapabilityPreset, string> = {
  companion: "纯净陪伴（companion）",
  assistant: "信息与文档助手（assistant）",
  developer: "开发工作台（developer）",
  custom: "自定义（custom）",
};

const DOMAIN_LABELS: Record<CapabilityDomain, string> = {
  core: "基础工具",
  memory: "记忆与历史",
  workspace_read: "工作区只读",
  workspace_write: "工作区写入",
  web: "联网只读",
  host_command: "本机命令",
};

function OptionalField({ value }: { value: string | null }) {
  if (!value) {
    return <p className="role-detail-empty">未填写</p>;
  }
  return <p>{value}</p>;
}

export function RoleDetail({
  role,
  running,
  hasPendingApproval = false,
  busy,
  onEdit,
  onDelete,
}: {
  role: Role;
  running: boolean;
  hasPendingApproval?: boolean;
  busy: boolean;
  onEdit: () => void;
  onDelete: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);

  useEffect(() => {
    if (running) setConfirming(false);
  }, [running]);

  const showConfirm = confirming && !running;

  return (
    <section className="role-detail" aria-label="角色卡" aria-busy={busy}>
      <div className="role-detail-header">
        <RoleAvatar role={role} size="lg" />
        <div className="role-detail-title">
          <h1>{role.name}</h1>
        </div>
      </div>

      {running && (
        <p className="thinking" role="status">
          {hasPendingApproval
            ? "当前角色有待确认的工具审批，暂不可编辑权限、工作区或删除角色。"
            : "当前角色正在回复，暂不可编辑或删除。"}
        </p>
      )}

      <div className="role-detail-section">
        <h2>一句话简介</h2>
        <OptionalField value={role.summary} />
      </div>

      <div className="role-detail-section">
        <h2>灵魂设定</h2>
        <p>{role.soul}</p>
      </div>

      <div className="role-detail-section">
        <h2>与你的关系与称呼</h2>
        <OptionalField value={role.relationship} />
      </div>

      <div className="role-detail-section">
        <h2>说话示例</h2>
        <OptionalField value={role.example_dialogue} />
      </div>

      <div className="role-detail-section">
        <h2>工具能力与工作区</h2>
        <p>预设：{PRESET_LABELS[role.capabilities.preset]}</p>
        <p>
          已启用能力域：
          {role.capabilities.enabled_domains
            .map((domain) => DOMAIN_LABELS[domain])
            .join("、")}
        </p>
        <p>
          独立工作区：
          {role.capabilities.workspace_dir ?? "继承环境变量或全局默认工作区"}
        </p>
      </div>

      {showConfirm ? (
        <div className="delete-confirm" role="group" aria-label="删除角色确认">
          <p>
            删除「{role.name}
            」后，将同时清空该角色的聊天记录、角色记忆与头像文件，且无法恢复。
          </p>
          <div className="form-actions">
            <button
              type="button"
              className="quiet"
              disabled={busy}
              onClick={() => setConfirming(false)}
            >
              取消删除
            </button>
            <button
              type="button"
              className="danger"
              disabled={busy || running}
              onClick={() => void onDelete()}
            >
              确认删除
            </button>
          </div>
        </div>
      ) : (
        <div className="role-detail-actions">
          <button type="button" disabled={busy || running} onClick={onEdit}>
            编辑角色
          </button>
          <button
            type="button"
            className="quiet"
            disabled={busy || running}
            onClick={() => setConfirming(true)}
          >
            删除角色
          </button>
        </div>
      )}
    </section>
  );
}
