import { useState, type FormEvent } from "react";

export function RoleForm({
  busy,
  onSave,
  onCancel,
}: {
  busy: boolean;
  onSave: (name: string, soul: string) => Promise<void>;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const [soul, setSoul] = useState("");
  async function submit(event: FormEvent) {
    event.preventDefault();
    await onSave(name, soul);
  }
  return (
    <section className="role-editor" aria-labelledby="create-title">
      <div className="editor-symbol">✦</div>
      <h1 id="create-title">认识一位新伙伴</h1>
      <p>给角色一个名字，写下角色的身份、性格、语气和价值倾向。</p>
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
          灵魂设定
          <textarea
            required
            rows={5}
            maxLength={8000}
            value={soul}
            onChange={(e) => setSoul(e.target.value)}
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
          <button disabled={busy || !name.trim() || !soul.trim()}>
            创建角色
          </button>
        </div>
      </form>
    </section>
  );
}
