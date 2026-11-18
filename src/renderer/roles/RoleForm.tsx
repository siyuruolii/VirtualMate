import { useState, type FormEvent } from "react";

export function RoleForm({
  busy,
  onSave,
  onCancel,
}: {
  busy: boolean;
  onSave: (name: string, instructions: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [instructions, setInstructions] = useState("");
  async function submit(event: FormEvent) {
    event.preventDefault();
    await onSave(name, instructions);
  }
  return (
    <section className="role-editor" aria-labelledby="create-title">
      <div className="editor-symbol">✦</div>
      <h1 id="create-title">认识一位新伙伴</h1>
      <p>给角色一个名字，描述你希望与之相处的性格。</p>
      <form onSubmit={submit}>
        <label>
          角色名称
          <input
            autoFocus
            required
            maxLength={80}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="例如，小岚"
          />
        </label>
        <label>
          性格设定
          <textarea
            required
            rows={5}
            maxLength={8000}
            value={instructions}
            onChange={(e) => setInstructions(e.target.value)}
            placeholder="温和、务实，愿意倾听。用简短自然的中文交流。"
          />
        </label>
        <div className="form-actions">
          <button
            type="button"
            className="quiet"
            onClick={onCancel}
            disabled={busy}
          >
            取消
          </button>
          <button disabled={busy || !name.trim() || !instructions.trim()}>
            创建角色
          </button>
        </div>
      </form>
    </section>
  );
}
