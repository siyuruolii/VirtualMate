import type { ChatUpdate, Content, MessageEntry } from "../api";

export interface ActiveRun {
  id: string;
  messageId: string | null;
  content: Content[];
  stopping: boolean;
}

export interface ChatState {
  entries: MessageEntry[];
  run?: ActiveRun;
  lastRunId?: string;
  lastSequence?: number;
  notice?: string;
  recovery?: ChatUpdate["recovery"];
}

export const emptyChat: ChatState = { entries: [] };

export function acceptRun(chat: ChatState, id: string): ChatState {
  if (chat.run || chat.lastRunId === id) return chat;
  return {
    ...chat,
    notice: undefined,
    recovery: undefined,
    lastRunId: id,
    run: { id, messageId: null, content: [], stopping: false },
  };
}

export function mergeEntries(
  current: MessageEntry[],
  incoming: MessageEntry[],
) {
  const entries = new Map(current.map((entry) => [entry.entry_id, entry]));
  for (const entry of incoming) entries.set(entry.entry_id, entry);
  return [...entries.values()].sort((a, b) => a.position - b.position);
}

export function applyUpdate(
  chat: ChatState,
  { event, entry, recovery, sequence }: ChatUpdate,
): ChatState {
  if (sequence <= (chat.lastSequence ?? 0)) return chat;
  const state = { ...chat, lastSequence: sequence };
  if (event.type === "run_started") {
    const started = acceptRun(state, event.run_id);
    if (started.run?.id !== event.run_id) return chat;
    return {
      ...started,
      entries: entry ? mergeEntries(started.entries, [entry]) : started.entries,
    };
  }
  const run = chat.run;
  if (!run || run.id !== event.run_id) return chat;
  switch (event.type) {
    case "message_started":
      return { ...state, run: { ...run, messageId: event.message_id } };
    case "message_updated": {
      if (event.message_id !== run.messageId) return chat;
      const last = run.content.at(-1);
      const delta = event.delta;
      const content =
        last?.type === "text" && delta.type === "text"
          ? [
              ...run.content.slice(0, -1),
              { type: "text" as const, text: last.text + delta.text },
            ]
          : [...run.content, delta];
      return { ...state, run: { ...run, content } };
    }
    case "message_ended":
      if (event.message_id !== run.messageId) return chat;
      return {
        ...state,
        entries: entry ? mergeEntries(chat.entries, [entry]) : chat.entries,
        run: { ...run, messageId: null, content: [] },
      };
    case "run_ended":
      return {
        entries: chat.entries,
        lastRunId: run.id,
        lastSequence: sequence,
        notice: [event.error, event.warning].filter(Boolean).join(" "),
        recovery,
      };
  }
}
