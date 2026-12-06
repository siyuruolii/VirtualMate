import { useEffect, useState, type KeyboardEvent } from "react";
import type { PendingInputMode, PendingInputsState } from "../api";

export function PendingInputsBar({
  roleId,
  pendingInputs,
  isRunning,
  consolidating,
  busy,
  onUpdateItem,
  onRemoveItem,
  onResume,
  onClearAll,
}: {
  roleId: string;
  pendingInputs?: PendingInputsState;
  isRunning: boolean;
  consolidating: boolean;
  busy: boolean;
  onUpdateItem: (
    inputId: string,
    patch: { text?: string; mode?: PendingInputMode },
  ) => Promise<boolean>;
  onRemoveItem: (inputId: string) => Promise<boolean>;
  onResume: () => Promise<boolean>;
  onClearAll?: () => Promise<boolean>;
}) {
  const items = pendingInputs?.items ?? [];
  const paused = Boolean(pendingInputs?.paused);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState("");
  const [editError, setEditError] = useState("");

  useEffect(() => {
    setEditingId(null);
    setEditDraft("");
    setEditError("");
  }, [roleId]);

  useEffect(() => {
    if (editingId && !items.some((item) => item.id === editingId)) {
      setEditingId(null);
      setEditDraft("");
      setEditError("");
    }
  }, [editingId, items]);

  if (!items.length) return null;

  function startEdit(id: string, currentText: string) {
    setEditingId(id);
    setEditDraft(currentText);
    setEditError("");
  }

  function cancelEdit() {
    setEditingId(null);
    setEditDraft("");
    setEditError("");
  }

  async function saveEdit(id: string) {
    if (!editDraft.trim()) {
      setEditError("请输入消息内容。");
      return;
    }
    const ok = await onUpdateItem(id, { text: editDraft });
    if (ok) {
      setEditingId(null);
      setEditDraft("");
      setEditError("");
    }
  }

  function handleEditKeyDown(
    event: KeyboardEvent<HTMLTextAreaElement>,
    id: string,
  ) {
    if (event.key === "Escape") {
      event.preventDefault();
      cancelEdit();
      return;
    }
    if (
      event.key === "Enter" &&
      !event.shiftKey &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !event.nativeEvent.isComposing &&
      event.keyCode !== 229
    ) {
      event.preventDefault();
      void saveEdit(id);
    }
  }

  const showPausedControls = paused && !isRunning;

  return (
    <section
      className="pending-inputs-bar"
      data-testid="pending-inputs-bar"
      aria-label="待发消息队列"
    >
      <div className="pending-inputs-header">
        <div className="pending-inputs-title-group">
          <span
            className="pending-inputs-count"
            data-testid="pending-inputs-count"
          >
            待发消息 ({items.length})
          </span>
          {showPausedControls && (
            <span
              className="pending-inputs-paused-notice"
              data-testid="pending-inputs-paused"
              role="status"
            >
              因停止或失败已暂停自动发送
            </span>
          )}
        </div>
        <div className="pending-inputs-header-actions">
          {showPausedControls && (
            <button
              type="button"
              className="pending-input-resume-btn"
              data-testid="pending-input-resume"
              disabled={busy || consolidating}
              onClick={() => void onResume()}
            >
              立即发送
            </button>
          )}
          {onClearAll && (
            <button
              type="button"
              className="quiet pending-input-action-btn"
              data-testid="pending-input-clear"
              disabled={busy}
              onClick={() => void onClearAll()}
            >
              清空
            </button>
          )}
        </div>
      </div>

      <ul className="pending-inputs-list">
        {items.map((item) => {
          const isEditing = editingId === item.id;
          const nextMode: PendingInputMode =
            item.mode === "steer" ? "queue" : "steer";
          const disableSwitchToSteer =
            item.mode === "queue" && consolidating && !isRunning;
          return (
            <li
              key={item.id}
              className="pending-input-item"
              data-testid={`pending-input-item-${item.id}`}
              data-pending-input-mode={item.mode}
            >
              <span
                className={`pending-input-badge mode-${item.mode}`}
                data-testid={`pending-input-mode-${item.id}`}
              >
                {item.mode === "steer" ? "转向" : "排队"}
              </span>

              {isEditing ? (
                <div className="pending-input-editor">
                  <textarea
                    className="pending-input-edit-textarea"
                    data-testid={`pending-input-edit-input-${item.id}`}
                    aria-label="编辑待发消息"
                    rows={2}
                    value={editDraft}
                    disabled={busy}
                    onChange={(e) => {
                      setEditDraft(e.target.value);
                      if (editError) setEditError("");
                    }}
                    onKeyDown={(e) => handleEditKeyDown(e, item.id)}
                  />
                  {editError && (
                    <span className="pending-input-edit-error" role="alert">
                      {editError}
                    </span>
                  )}
                  <div className="pending-input-edit-actions">
                    <button
                      type="button"
                      className="pending-input-action-btn"
                      data-testid={`pending-input-edit-save-${item.id}`}
                      disabled={busy || !editDraft.trim()}
                      onClick={() => void saveEdit(item.id)}
                    >
                      保存
                    </button>
                    <button
                      type="button"
                      className="quiet pending-input-action-btn"
                      data-testid={`pending-input-edit-cancel-${item.id}`}
                      disabled={busy}
                      onClick={cancelEdit}
                    >
                      取消
                    </button>
                  </div>
                </div>
              ) : (
                <>
                  <span className="pending-input-text" title={item.text}>
                    {item.text}
                  </span>
                  <div className="pending-input-actions">
                    <button
                      type="button"
                      className="quiet pending-input-action-btn"
                      data-testid={`pending-input-edit-${item.id}`}
                      disabled={busy}
                      onClick={() => startEdit(item.id, item.text)}
                    >
                      编辑
                    </button>
                    <button
                      type="button"
                      className="quiet pending-input-action-btn"
                      data-testid={`pending-input-toggle-${item.id}`}
                      disabled={busy || disableSwitchToSteer}
                      title={
                        disableSwitchToSteer
                          ? "记忆整理期间不支持切换为转向"
                          : item.mode === "steer"
                            ? "切换为排队续接"
                            : "切换为轮间转向"
                      }
                      onClick={() =>
                        void onUpdateItem(item.id, { mode: nextMode })
                      }
                    >
                      {item.mode === "steer" ? "切换为排队" : "切换为转向"}
                    </button>
                    <button
                      type="button"
                      className="quiet pending-input-action-btn"
                      data-testid={`pending-input-remove-${item.id}`}
                      disabled={busy}
                      onClick={() => void onRemoveItem(item.id)}
                    >
                      撤销
                    </button>
                  </div>
                </>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
