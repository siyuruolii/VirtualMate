import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Message, Role } from "../api";

export function ChatPanel({
  role,
  messages,
  busy,
  onSend,
}: {
  role: Role;
  messages: Message[];
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState("");
  const end = useRef<HTMLDivElement>(null);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [messages, busy]);
  async function send(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || busy) return;
    if (await onSend(draft)) setDraft("");
  }
  return (
    <>
      <div className="messages" aria-live="polite" aria-busy={busy}>
        {!messages.length && (
          <div className="chat-empty">
            <div className="large-avatar">{role.name.slice(0, 1)}</div>
            <h1>和{role.name}聊聊</h1>
            <p>从一句问候开始。</p>
          </div>
        )}
        {messages.map((message) => (
          <article key={message.id} className={`message ${message.role}`}>
            <div className="message-author">
              {message.role === "user" ? "你" : role.name}
            </div>
            <p>{message.text}</p>
          </article>
        ))}
        {busy && (
          <p className="thinking" role="status">
            正在回复…
          </p>
        )}
        <div ref={end} />
      </div>
      <form className="composer" onSubmit={send}>
        <label className="sr-only" htmlFor="message">
          消息
        </label>
        <textarea
          id="message"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          rows={2}
          placeholder={`和${role.name}说点什么…`}
          disabled={busy}
        />
        <button disabled={busy || !draft.trim()} type="submit">
          发送
        </button>
      </form>
    </>
  );
}
