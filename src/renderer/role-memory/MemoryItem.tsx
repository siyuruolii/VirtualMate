import { useState, type FormEvent } from "react";
import type { RoleMemory } from "../api";

export function MemoryItem({
  memory,
  busy,
  onUpdate,
  onDelete,
}: {
  memory: RoleMemory;
  busy: boolean;
  onUpdate: (id: string, text: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(memory.text);
  const [confirming, setConfirming] = useState(false);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || busy) return;
    if (await onUpdate(memory.id, draft)) setEditing(false);
  }
  return (
    <li>
      {editing ? (
        <form onSubmit={save}>
          <label htmlFor={`edit-${memory.id}`}>编辑记忆</label>
          <textarea
            id={`edit-${memory.id}`}
            value={draft}
            rows={3}
            disabled={busy}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="form-actions">
            <button
              type="button"
              className="quiet"
              disabled={busy}
              onClick={() => setEditing(false)}
            >
              取消编辑
            </button>
            <button type="submit" disabled={busy || !draft.trim()}>
              保存修改
            </button>
          </div>
        </form>
      ) : (
        <>
          <div className="memory-text">{memory.text}</div>
          {confirming ? (
            <div
              className="memory-delete"
              role="group"
              aria-label="删除记忆确认"
            >
              <p>删除后，新对话不再使用这条记忆。旧聊天记录仍会保留。</p>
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
                  disabled={busy}
                  onClick={() => void onDelete(memory.id)}
                >
                  确认删除
                </button>
              </div>
            </div>
          ) : (
            <div className="form-actions">
              <button
                type="button"
                className="quiet"
                disabled={busy}
                onClick={() => {
                  setDraft(memory.text);
                  setEditing(true);
                }}
              >
                编辑
              </button>
              <button
                type="button"
                className="quiet"
                disabled={busy}
                onClick={() => setConfirming(true)}
              >
                删除
              </button>
            </div>
          )}
        </>
      )}
    </li>
  );
}
