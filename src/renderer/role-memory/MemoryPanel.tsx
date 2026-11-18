import { useState, type FormEvent } from "react";
import type { Role, RoleMemory } from "../api";
import "./memory.css";
import { MemoryItem } from "./MemoryItem";

export function MemoryPanel({
  role,
  memories,
  busy,
  onAdd,
  onUpdate,
  onDelete,
}: {
  role: Role;
  memories: RoleMemory[];
  busy: boolean;
  onAdd: (text: string) => Promise<boolean>;
  onUpdate: (id: string, text: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState("");
  async function add(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || busy) return;
    if (await onAdd(draft)) setDraft("");
  }
  return (
    <section
      className="memory-panel"
      aria-label="角色记忆管理"
      aria-busy={busy}
    >
      <h1>{role.name}的记忆</h1>
      <p className="memory-intro">
        写下希望这位伙伴记住的信息。这些记忆仅供当前角色使用，也会用于新对话。
        聊天中的内容不会自动保存为记忆。
      </p>
      {memories.length ? (
        <ul className="memory-list" aria-label="已保存的记忆">
          {memories.map((memory) => (
            <MemoryItem
              key={memory.id}
              memory={memory}
              busy={busy}
              onUpdate={onUpdate}
              onDelete={onDelete}
            />
          ))}
        </ul>
      ) : (
        <p className="memory-empty">还没有保存记忆。</p>
      )}
      <form onSubmit={add}>
        <label htmlFor="memory-text">记忆内容</label>
        <textarea
          id="memory-text"
          rows={3}
          placeholder="例如：我喜欢无糖咖啡"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          disabled={busy}
        />
        <div className="form-actions">
          <button type="submit" disabled={busy || !draft.trim()}>
            添加记忆
          </button>
        </div>
      </form>
    </section>
  );
}
