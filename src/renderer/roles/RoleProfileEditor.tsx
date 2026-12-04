import { useEffect, useState } from "react";
import type { Role } from "../api";

export function RoleProfileEditor({
  role,
  name,
  summary,
  soul,
  relationship,
  exampleDialogue,
  busy,
  running,
  onNameChange,
  onSummaryChange,
  onSoulChange,
  onRelationshipChange,
  onExampleDialogueChange,
  onDelete,
}: {
  role: Role;
  name: string;
  summary: string;
  soul: string;
  relationship: string;
  exampleDialogue: string;
  busy: boolean;
  running: boolean;
  onNameChange: (value: string) => void;
  onSummaryChange: (value: string) => void;
  onSoulChange: (value: string) => void;
  onRelationshipChange: (value: string) => void;
  onExampleDialogueChange: (value: string) => void;
  onDelete: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const controlsDisabled = busy || running;

  useEffect(() => {
    if (running) setConfirming(false);
  }, [running]);

  const showConfirm = confirming && !running;

  return (
    <section
      className="role-profile-editor"
      aria-label="角色卡"
      aria-busy={busy}
    >
      <div className="role-profile-card">
        <div className="role-profile-grid">
          <div className="field-group">
            <label htmlFor="role-name">角色名称</label>
            <input
              id="role-name"
              required
              maxLength={80}
              value={name}
              disabled={controlsDisabled}
              onChange={(e) => onNameChange(e.target.value)}
              placeholder="例如，小岚"
            />
          </div>

          <div className="field-group">
            <label htmlFor="role-summary">一句话简介</label>
            <input
              id="role-summary"
              maxLength={120}
              value={summary}
              disabled={controlsDisabled}
              onChange={(e) => onSummaryChange(e.target.value)}
              placeholder="例如，喜欢手冲咖啡的温柔学姐"
            />
            <p className="field-hint">
              仅用于聊天顶部与角色概览展示，不会发给模型
            </p>
          </div>
        </div>
      </div>

      <div className="role-profile-card">
        <div className="field-group">
          <label htmlFor="role-soul">灵魂设定</label>
          <textarea
            id="role-soul"
            required
            rows={5}
            maxLength={8000}
            value={soul}
            disabled={controlsDisabled}
            onChange={(e) => onSoulChange(e.target.value)}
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
            disabled={controlsDisabled}
            onChange={(e) => onRelationshipChange(e.target.value)}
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
            disabled={controlsDisabled}
            onChange={(e) => onExampleDialogueChange(e.target.value)}
            placeholder="写下 1–3 句符合角色口吻的示范对话，用来定调语气与节奏。"
          />
        </div>
      </div>

      <div className="role-danger-card">
        {showConfirm ? (
          <div
            className="delete-confirm"
            role="group"
            aria-label="删除角色确认"
          >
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
                disabled={controlsDisabled}
                onClick={() => void onDelete()}
              >
                确认删除
              </button>
            </div>
          </div>
        ) : (
          <div className="role-danger-row">
            <div>
              <strong>危险操作</strong>
              <p className="field-hint">
                删除角色后将清空全部聊天记录、记忆与头像文件。
              </p>
            </div>
            <button
              type="button"
              className="danger-outline"
              disabled={controlsDisabled}
              onClick={() => setConfirming(true)}
            >
              删除角色
            </button>
          </div>
        )}
      </div>
    </section>
  );
}
