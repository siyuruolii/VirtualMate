import type {
  ApprovalDetails,
  BackgroundTaskView,
  ChatHistoryResponse,
  ChatUpdate,
  Content,
  MessageEntry,
  PendingInputsState,
  ProviderErrorKind,
  Recovery,
  TaskStatus,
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
  backgroundTasks?: BackgroundTaskView[];
  dismissedTaskIds?: string[];
  pendingInputs?: PendingInputsState;
}

export const emptyChat: ChatState = { entries: [] };

export function isTaskActive(status: TaskStatus): boolean {
  return status === "pending" || status === "running";
}

export function sortBackgroundTasks(
  tasks: readonly BackgroundTaskView[],
): BackgroundTaskView[] {
  return [...tasks].sort((a, b) => {
    const activeDiff =
      Number(isTaskActive(b.status)) - Number(isTaskActive(a.status));
    if (activeDiff !== 0) return activeDiff;
    const updatedDiff = b.updated_at.localeCompare(a.updated_at);
    if (updatedDiff !== 0) return updatedDiff;
    return b.created_at.localeCompare(a.created_at);
  });
}

export function upsertBackgroundTask(
  chat: ChatState,
  task: BackgroundTaskView,
  options?: { fromPoll?: boolean },
): ChatState {
  const existingTasks = chat.backgroundTasks ?? [];
  const existing = existingTasks.find((item) => item.id === task.id);
  if (
    options?.fromPoll &&
    existing &&
    !isTaskActive(existing.status) &&
    isTaskActive(task.status)
  ) {
    return chat;
  }
  const replaced = existing
    ? existingTasks.map((item) => (item.id === task.id ? task : item))
    : [task, ...existingTasks];
  const backgroundTasks = sortBackgroundTasks(replaced);
  const dismissedTaskIds =
    isTaskActive(task.status) && chat.dismissedTaskIds?.includes(task.id)
      ? chat.dismissedTaskIds.filter((id) => id !== task.id)
      : chat.dismissedTaskIds;
  return {
    ...chat,
    backgroundTasks,
    dismissedTaskIds: dismissedTaskIds?.length ? dismissedTaskIds : undefined,
  };
}

export function dismissBackgroundTask(
  chat: ChatState,
  taskId: string,
): ChatState {
  const existing = chat.backgroundTasks?.find((item) => item.id === taskId);
  if (existing && isTaskActive(existing.status)) return chat;
  if (chat.dismissedTaskIds?.includes(taskId)) return chat;
  return {
    ...chat,
    dismissedTaskIds: [...(chat.dismissedTaskIds ?? []), taskId],
  };
}

export function clearDismissedTasks(chat: ChatState): ChatState {
  if (!chat.dismissedTaskIds?.length) return chat;
  return {
    ...chat,
    dismissedTaskIds: undefined,
  };
}

export function getVisibleBackgroundTasks(
  chat: ChatState,
): BackgroundTaskView[] {
  const tasks = chat.backgroundTasks ?? [];
  if (!tasks.length) return [];
  const dismissed = new Set(chat.dismissedTaskIds ?? []);
  return tasks.filter(
    (task) => isTaskActive(task.status) || !dismissed.has(task.id),
  );
}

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
  const hasHistoryTasks = history.background_tasks !== undefined;
  const backgroundTasks = hasHistoryTasks
    ? sortBackgroundTasks(history.background_tasks ?? [])
    : chat.backgroundTasks;
  const dismissedTaskIds = hasHistoryTasks
    ? chat.dismissedTaskIds?.filter((id) => {
        const matched = backgroundTasks?.find((task) => task.id === id);
        return matched !== undefined && !isTaskActive(matched.status);
      })
    : chat.dismissedTaskIds;
  const normalizedDismissed = dismissedTaskIds?.length
    ? dismissedTaskIds
    : undefined;
  const pendingInputs = history.pending_inputs ?? chat.pendingInputs;
  if (
    !history.active_run_id ||
    (!chat.run && chat.lastRunId === history.active_run_id)
  ) {
    return {
      ...chat,
      entries,
      recovery,
      backgroundTasks,
      dismissedTaskIds: normalizedDismissed,
      pendingInputs,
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
    backgroundTasks,
    dismissedTaskIds: normalizedDismissed,
    pendingInputs,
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
  { event, entry, outcome, sequence, task, pending_inputs }: ChatUpdate,
): ChatState {
  if (sequence <= (chat.lastSequence ?? 0)) return chat;
  const hasSideUpdate = Boolean(task) || pending_inputs != null;
  if (outcome) {
    const run = chat.run;
    if (!run || run.id !== outcome.run_id) {
      if (!entry && !hasSideUpdate) return chat;
      let next = chat;
      if (entry) {
        next = { ...next, entries: mergeEntries(next.entries, [entry]) };
      }
      if (task) next = upsertBackgroundTask(next, task);
      if (pending_inputs != null) {
        next = { ...next, pendingInputs: pending_inputs };
      }
      return { ...next, lastSequence: sequence };
    }
    const next: ChatState = {
      entries: entry ? mergeEntries(chat.entries, [entry]) : chat.entries,
      lastRunId: run.id,
      lastSequence: sequence,
      notice: [outcome.error, outcome.warning].filter(Boolean).join(" "),
      recovery: outcome.recovery,
      toolIntents: chat.toolIntents,
      backgroundTasks: chat.backgroundTasks,
      dismissedTaskIds: chat.dismissedTaskIds,
      pendingInputs: pending_inputs ?? chat.pendingInputs,
    };
    return task ? upsertBackgroundTask(next, task) : next;
  }
  if (!event) {
    if (!entry && !hasSideUpdate) return chat;
    let next = chat;
    if (entry) {
      next = { ...next, entries: mergeEntries(next.entries, [entry]) };
    }
    if (task) {
      next = upsertBackgroundTask(next, task);
    }
    if (pending_inputs != null) {
      next = { ...next, pendingInputs: pending_inputs };
    }
    return {
      ...next,
      lastSequence: sequence,
    };
  }
  let base = chat;
  if (task) base = upsertBackgroundTask(base, task);
  if (pending_inputs != null) {
    base = { ...base, pendingInputs: pending_inputs };
  }
  const state = { ...base, lastSequence: sequence };
  if (event.type === "agent_start") {
    const started = acceptRun(state, event.run_id);
    if (started.run?.id !== event.run_id) return hasSideUpdate ? state : chat;
    return {
      ...started,
      entries: entry ? mergeEntries(started.entries, [entry]) : started.entries,
    };
  }
  const run = state.run;
  if (!run || run.id !== event.run_id) return hasSideUpdate ? state : chat;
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
      if (event.message_id !== run.messageId) {
        return hasSideUpdate ? state : chat;
      }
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
        entries: entry ? mergeEntries(state.entries, [entry]) : state.entries,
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
        ? { ...state.toolIntents, [event.tool_call_id]: normalizedIntent }
        : state.toolIntents;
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
      if (event.tool_call_id !== run.toolCallId) {
        return hasSideUpdate ? state : chat;
      }
      return {
        ...state,
        run: { ...run, toolProgress: event.partial_result.content },
      };
    case "tool_execution_end":
      if (event.tool_call_id !== run.toolCallId) {
        return hasSideUpdate ? state : chat;
      }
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
        entries: entry ? mergeEntries(state.entries, [entry]) : state.entries,
        lastRunId: run.id,
        lastSequence: sequence,
        notice: event.error ?? "",
        recovery: null,
        toolIntents: state.toolIntents,
        backgroundTasks: state.backgroundTasks,
        dismissedTaskIds: state.dismissedTaskIds,
        pendingInputs: state.pendingInputs,
      };
  }
}
