import type {
  ApprovalDetails,
  ChatHistoryResponse,
  ChatUpdate,
  Content,
  MessageEntry,
  ProviderErrorKind,
  Recovery,
  TextContent,
} from "../api";

export interface RetryStatus {
  attempt: number;
  maxAttempts: number;
  errorKind: ProviderErrorKind;
  statusCode?: number | null;
}

export interface ActiveRun {
  id: string;
  messageId: string | null;
  content: Content[];
  stopping: boolean;
  compacting?: boolean;
  retryStatus?: RetryStatus;
  toolCallId?: string;
  toolName?: string;
  toolIntent?: string | null;
  toolProgress?: TextContent[];
  pendingApproval?: ApprovalDetails;
  resolvingApproval?: boolean;
}

export interface ChatState {
  entries: MessageEntry[];
  run?: ActiveRun;
  lastRunId?: string;
  lastSequence?: number;
  notice?: string;
  recovery?: Recovery;
  toolIntents?: Record<string, string>;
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

export function syncHistory(
  chat: ChatState,
  history: ChatHistoryResponse,
): ChatState {
  const entries = mergeEntries(chat.entries, history.entries);
  const recovery = chat.lastRunId ? chat.recovery : history.recovery;
  if (
    !history.active_run_id ||
    (!chat.run && chat.lastRunId === history.active_run_id)
  ) {
    return {
      ...chat,
      entries,
      recovery,
    };
  }
  const existingRun =
    chat.run?.id === history.active_run_id
      ? chat.run
      : {
          id: history.active_run_id,
          messageId: null,
          content: [],
          stopping: false,
        };
  return {
    ...chat,
    entries,
    recovery,
    lastRunId: history.active_run_id,
    run: {
      ...existingRun,
      pendingApproval: history.pending_approval ?? undefined,
    },
  };
}

export function setApprovalResolving(
  chat: ChatState,
  runId: string,
  approvalId: string,
  resolving: boolean,
): ChatState {
  if (
    chat.run?.id !== runId ||
    chat.run.pendingApproval?.approval_id !== approvalId
  ) {
    return chat;
  }
  return {
    ...chat,
    run: {
      ...chat.run,
      resolvingApproval: resolving,
    },
  };
}

export function applyUpdate(
  chat: ChatState,
  { event, entry, outcome, sequence }: ChatUpdate,
): ChatState {
  if (sequence <= (chat.lastSequence ?? 0)) return chat;
  if (outcome) {
    const run = chat.run;
    if (!run || run.id !== outcome.run_id) return chat;
    return {
      entries: chat.entries,
      lastRunId: run.id,
      lastSequence: sequence,
      notice: [outcome.error, outcome.warning].filter(Boolean).join(" "),
      recovery: outcome.recovery,
      toolIntents: chat.toolIntents,
    };
  }
  if (!event) return chat;
  const state = { ...chat, lastSequence: sequence };
  if (event.type === "agent_start") {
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
    case "turn_start":
      return state;
    case "turn_end":
      return run.retryStatus
        ? { ...state, run: { ...run, retryStatus: undefined } }
        : state;
    case "model_retry":
      return {
        ...state,
        run: {
          ...run,
          retryStatus: {
            attempt: event.attempt,
            maxAttempts: event.max_attempts,
            errorKind: event.error_kind,
            statusCode: event.status_code ?? null,
          },
        },
      };
    case "compaction_start":
      return {
        ...state,
        run: { ...run, compacting: true, retryStatus: undefined },
      };
    case "compaction_end":
      return { ...state, run: { ...run, compacting: false } };
    case "message_start":
      if (event.message.role === "tool") return state;
      return {
        ...state,
        run: { ...run, messageId: event.message_id, retryStatus: undefined },
      };
    case "message_update": {
      if (event.message_id !== run.messageId) return chat;
      const last = run.content.at(-1);
      const update = event.assistantMessageEvent;
      const delta =
        update.type === "text_delta"
          ? { type: "text" as const, text: update.delta }
          : update.type === "toolcall_end"
            ? update.tool_call
            : undefined;
      if (!delta) {
        return run.retryStatus
          ? { ...state, run: { ...run, retryStatus: undefined } }
          : state;
      }
      const content =
        last?.type === "text" && delta.type === "text"
          ? [
              ...run.content.slice(0, -1),
              { type: "text" as const, text: last.text + delta.text },
            ]
          : [...run.content, delta];
      return {
        ...state,
        run: { ...run, content, retryStatus: undefined },
      };
    }
    case "message_end":
      return {
        ...state,
        entries: entry ? mergeEntries(chat.entries, [entry]) : chat.entries,
        run:
          event.message.role !== "tool" && event.message_id === run.messageId
            ? { ...run, messageId: null, content: [] }
            : run,
      };
    case "tool_approval_requested":
      return {
        ...state,
        run: {
          ...run,
          pendingApproval: {
            approval_id: event.approval_id,
            tool_call_id: event.tool_call_id,
            tool_name: event.tool_name,
            domain: event.domain,
            risk_level: event.risk_level,
            source: event.source,
            summary: event.summary,
            display: event.display,
            tainted: event.tainted,
            taint_warning: event.taint_warning,
            claimed_intent: event.claimed_intent,
          },
          resolvingApproval: false,
        },
      };
    case "tool_approval_resolved":
      if (run.pendingApproval?.approval_id !== event.approval_id) return state;
      return {
        ...state,
        run: {
          ...run,
          pendingApproval: undefined,
          resolvingApproval: false,
        },
      };
    case "tool_execution_start": {
      const normalizedIntent =
        typeof event.intent === "string" ? event.intent.trim() : "";
      const toolIntents = normalizedIntent
        ? { ...chat.toolIntents, [event.tool_call_id]: normalizedIntent }
        : chat.toolIntents;
      return {
        ...state,
        toolIntents,
        run: {
          ...run,
          toolCallId: event.tool_call_id,
          toolName: event.tool_name,
          toolIntent: normalizedIntent || null,
          toolProgress: undefined,
          retryStatus: undefined,
        },
      };
    }
    case "tool_execution_update":
      if (event.tool_call_id !== run.toolCallId) return chat;
      return {
        ...state,
        run: { ...run, toolProgress: event.partial_result.content },
      };
    case "tool_execution_end":
      if (event.tool_call_id !== run.toolCallId) return chat;
      return {
        ...state,
        run: {
          ...run,
          toolCallId: undefined,
          toolName: undefined,
          toolIntent: undefined,
          toolProgress: undefined,
        },
      };
    case "agent_end":
      return {
        entries: chat.entries,
        lastRunId: run.id,
        lastSequence: sequence,
        notice: event.error ?? "",
        recovery: null,
        toolIntents: chat.toolIntents,
      };
  }
}
