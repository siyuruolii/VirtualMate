import { useState, type FormEvent } from "react";
import type { MemoryCategory, MemoryUpdateInput, RoleMemory } from "../api";

export const MEMORY_CATEGORY_LABELS: Record<MemoryCategory, string> = {
  profile: "个人事实",
  preference: "偏好",
  relationship: "互动约定",
  project: "长期事项",
  note: "近期便签",
};

export const MEMORY_CATEGORY_ORDER: MemoryCategory[] = [
  "profile",
  "preference",
  "relationship",
  "project",
  "note",
];

export function parseKeywordsInput(raw: string): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const part of raw.split(/[,，、\n]+/)) {
    const cleaned = part.trim();
    if (!cleaned) continue;
    const key = cleaned.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    result.push(cleaned);
    if (result.length >= 8) break;
  }
  return result;
}

type ExpiryMode = "none" | "date" | "ttl";

export function MemoryItem({
  memory,
  busy,
  writeLocked,
  onUpdate,
  onTogglePinned,
  onArchive,
  onRestore,
  onDelete,
}: {
  memory: RoleMemory;
  busy: boolean;
  writeLocked: boolean;
  onUpdate: (id: string, input: MemoryUpdateInput) => Promise<boolean>;
  onTogglePinned: (id: string, pinned: boolean) => Promise<boolean>;
  onArchive: (id: string) => Promise<boolean>;
  onRestore: (id: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<boolean>;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(memory.text);
  const [editCategory, setEditCategory] = useState<MemoryCategory>(
    memory.category,
  );
  const [editKeywords, setEditKeywords] = useState(memory.keywords.join(", "));
  const [editPinned, setEditPinned] = useState(memory.pinned);
  const [expiryMode, setExpiryMode] = useState<ExpiryMode>(
    memory.expires_at ? "date" : "none",
  );
  const [editExpiresAt, setEditExpiresAt] = useState(memory.expires_at ?? "");
  const [editTtlDays, setEditTtlDays] = useState("7");
  const [confirming, setConfirming] = useState(false);

  function startEdit() {
    setDraft(memory.text);
    setEditCategory(memory.category);
    setEditKeywords(memory.keywords.join(", "));
    setEditPinned(memory.pinned);
    setExpiryMode(memory.expires_at ? "date" : "none");
    setEditExpiresAt(memory.expires_at ?? "");
    setEditTtlDays("7");
    setConfirming(false);
    setEditing(true);
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || writeLocked) return;
    const input: MemoryUpdateInput = {
      text: draft,
      category: editCategory,
      keywords: parseKeywordsInput(editKeywords),
      pinned: editPinned,
    };
    if (editCategory === "note") {
      if (expiryMode === "none") {
        input.expires_at = null;
      } else if (expiryMode === "date") {
        input.expires_at = editExpiresAt.trim() || null;
      } else {
        const days = Number.parseInt(editTtlDays, 10);
        if (!Number.isFinite(days) || days < 1 || days > 365) return;
        input.ttl_days = days;
      }
    }
    if (await onUpdate(memory.id, input)) setEditing(false);
  }

  const invalidEditTtl =
    editCategory === "note" &&
    expiryMode === "ttl" &&
    (!/^\d+$/.test(editTtlDays.trim()) ||
      Number(editTtlDays) < 1 ||
      Number(editTtlDays) > 365);

  return (
    <li>
      {editing ? (
        <form onSubmit={save} className="memory-edit-form">
          <div className="memory-form-row">
            <div className="memory-field">
              <label htmlFor={`edit-cat-${memory.id}`}>编辑分类</label>
              <select
                id={`edit-cat-${memory.id}`}
                value={editCategory}
                disabled={writeLocked}
                onChange={(event) => {
                  const next = event.target.value as MemoryCategory;
                  setEditCategory(next);
                  if (next !== "note") setExpiryMode("none");
                }}
              >
                {MEMORY_CATEGORY_ORDER.map((cat) => (
                  <option key={cat} value={cat}>
                    {MEMORY_CATEGORY_LABELS[cat]}
                  </option>
                ))}
              </select>
            </div>
            <label className="memory-checkbox">
              <input
                type="checkbox"
                checked={editPinned}
                disabled={writeLocked}
                onChange={(event) => setEditPinned(event.target.checked)}
              />
              <span>置顶此记忆</span>
            </label>
          </div>
          <label htmlFor={`edit-${memory.id}`}>编辑记忆</label>
          <textarea
            id={`edit-${memory.id}`}
            value={draft}
            rows={3}
            disabled={writeLocked}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="memory-field">
            <label htmlFor={`edit-kw-${memory.id}`}>编辑检索关键词</label>
            <input
              id={`edit-kw-${memory.id}`}
              type="text"
              placeholder="逗号分隔，最多 8 个"
              value={editKeywords}
              disabled={writeLocked}
              onChange={(event) => setEditKeywords(event.target.value)}
            />
          </div>
          {editCategory === "note" && (
            <div className="memory-expiry-row">
              <div className="memory-field">
                <label htmlFor={`edit-exp-mode-${memory.id}`}>时效设置</label>
                <select
                  id={`edit-exp-mode-${memory.id}`}
                  value={expiryMode}
                  disabled={writeLocked}
                  onChange={(event) =>
                    setExpiryMode(event.target.value as ExpiryMode)
                  }
                >
                  <option value="none">无固定截止（默认 14 天）</option>
                  <option value="date">指定截止日期</option>
                  <option value="ttl">指定有效天数</option>
                </select>
              </div>
              {expiryMode === "date" && (
                <div className="memory-field">
                  <label htmlFor={`edit-exp-date-${memory.id}`}>截止日期</label>
                  <input
                    id={`edit-exp-date-${memory.id}`}
                    type="date"
                    value={editExpiresAt}
                    disabled={writeLocked}
                    onChange={(event) => setEditExpiresAt(event.target.value)}
                  />
                </div>
              )}
              {expiryMode === "ttl" && (
                <div className="memory-field">
                  <label htmlFor={`edit-exp-ttl-${memory.id}`}>
                    有效天数（1-365）
                  </label>
                  <input
                    id={`edit-exp-ttl-${memory.id}`}
                    type="number"
                    min={1}
                    max={365}
                    value={editTtlDays}
                    disabled={writeLocked}
                    onChange={(event) => setEditTtlDays(event.target.value)}
                  />
                </div>
              )}
            </div>
          )}
          <div className="form-actions">
            <button
              type="button"
              className="quiet"
              disabled={busy}
              onClick={() => setEditing(false)}
            >
              取消编辑
            </button>
            <button
              type="submit"
              disabled={writeLocked || !draft.trim() || invalidEditTtl}
            >
              保存修改
            </button>
          </div>
        </form>
      ) : (
        <>
          <div className="memory-meta">
            <span className={`memory-badge category-${memory.category}`}>
              {MEMORY_CATEGORY_LABELS[memory.category]}
            </span>
            {memory.pinned && (
              <span className="memory-badge memory-pinned">[置顶]</span>
            )}
            {memory.expires_at && (
              <span className="memory-badge memory-expiry">
                截止：{memory.expires_at}
              </span>
            )}
            {memory.source_entry_id && (
              <span className="memory-meta-note">
                来源记录：{memory.source_entry_id}
              </span>
            )}
            <span className="memory-meta-note">
              记录于 {memory.created_at.slice(0, 10)}
            </span>
          </div>
          <div className="memory-text">{memory.text}</div>
          {memory.keywords.length > 0 && (
            <div className="memory-keywords" aria-label="记忆关键词列表">
              {memory.keywords.map((keyword) => (
                <span key={keyword} className="memory-keyword-chip">
                  {keyword}
                </span>
              ))}
            </div>
          )}
          {memory.status === "archived" && memory.superseded_by && (
            <div className="memory-superseded">
              已被 {memory.superseded_by} 合并或替代
            </div>
          )}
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
                  disabled={writeLocked}
                  onClick={() => void onDelete(memory.id)}
                >
                  确认删除
                </button>
              </div>
            </div>
          ) : (
            <div className="form-actions">
              {memory.status === "active" ? (
                <>
                  <button
                    type="button"
                    className="quiet"
                    disabled={writeLocked}
                    onClick={() =>
                      void onTogglePinned(memory.id, !memory.pinned)
                    }
                  >
                    {memory.pinned ? "取消置顶" : "置顶"}
                  </button>
                  <button
                    type="button"
                    className="quiet"
                    disabled={writeLocked}
                    onClick={startEdit}
                  >
                    编辑
                  </button>
                  <button
                    type="button"
                    className="quiet"
                    disabled={writeLocked}
                    onClick={() => void onArchive(memory.id)}
                  >
                    归档
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="quiet"
                  disabled={writeLocked}
                  onClick={() => void onRestore(memory.id)}
                >
                  恢复
                </button>
              )}
              <button
                type="button"
                className="quiet"
                disabled={writeLocked}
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
