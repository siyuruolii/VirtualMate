import { useEffect, useRef, useState, type FormEvent } from "react";
import type { Content, Role } from "../api";
import { RoleAvatar } from "../roles/RoleAvatar";
import type { ChatState } from "./state";

function ContentBlocks({ blocks }: { blocks: Content[] }) {
  return blocks.map((block, index) =>
    block.type === "text" ? (
      <p key={index}>{block.text}</p>
    ) : (
      <details key={index}>
        <summary>调用工具 {block.name}</summary>
        <p>{JSON.stringify(block.arguments)}</p>
      </details>
    ),
  );
}

export function ChatPanel({
  role,
  chat,
  busy,
  onSend,
  onStop,
  onRecover,
}: {
  role: Role;
  chat: ChatState;
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
  onStop: (id: string) => void;
  onRecover: (action: "continue" | "retry") => void;
}) {
  const [draft, setDraft] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const { entries, run } = chat;
  const recovery = chat.recovery;
  const blocked = busy || !!run;
  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [entries, run]);
  async function send(event: FormEvent) {
    event.preventDefault();
    if (!draft.trim() || blocked) return;
    if (await onSend(draft)) setDraft("");
  }
  return (
    <>
      <div className="messages" aria-live="polite" aria-busy={blocked}>
        {!entries.length && !run && (
          <div className="chat-empty">
            <RoleAvatar role={role} size="lg" />
            <h1>和{role.name}聊聊</h1>
            <p>从一句问候开始。</p>
          </div>
        )}
        {entries.map(({ message }) => (
          <article
            key={message.message_id}
            className={`message ${message.role}`}
          >
            {message.role === "tool" ? (
              <details>
                <summary>
                  {message.name} ·{" "}
                  {message.is_error ? "工具调用未完成" : "工具结果"}
                </summary>
                <ContentBlocks blocks={message.content} />
              </details>
            ) : (
              <>
                <div className="message-author">
                  {message.role === "user" ? "你" : role.name}
                </div>
                <ContentBlocks blocks={message.content} />
              </>
            )}
            {message.role === "assistant" &&
              message.finish_reason === "interrupted" && (
                <small className="thinking">已中断</small>
              )}
          </article>
        ))}
        {!!run?.content.length && (
          <article className="message assistant" data-streaming="true">
            <div className="message-author">{role.name}</div>
            <ContentBlocks blocks={run.content} />
          </article>
        )}
        {run && (
          <p className="thinking" role="status">
            {run.stopping
              ? "正在停止…"
              : run.compacting
                ? "正在整理早期对话…"
                : run.toolCallId
                  ? run.toolProgress?.map((block) => block.text).join("") ||
                    "正在调用工具…"
                  : "正在回复…"}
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
          disabled={blocked}
        />
        {run ? (
          <button
            type="button"
            disabled={run.stopping}
            onClick={() => onStop(run.id)}
          >
            停止
          </button>
        ) : (
          <>
            {recovery && (
              <button
                type="button"
                className="quiet"
                disabled={busy}
                onClick={() => onRecover(recovery)}
              >
                {recovery === "continue" ? "继续" : "重试"}
              </button>
            )}
            <button disabled={blocked || !draft.trim()} type="submit">
              发送
            </button>
          </>
        )}
      </form>
    </>
  );
}
