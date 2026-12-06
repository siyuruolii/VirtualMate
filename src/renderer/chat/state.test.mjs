import assert from "node:assert/strict";
import { test } from "node:test";
import { attachmentUrl } from "../api.ts";
import {
  MAX_RAW_IMAGE_BYTES,
  normalizeImageLabel,
  planImageAdditions,
  resolveCandidateImageMime,
  resolveVisionCapability,
} from "./imageHelpers.ts";
import {
  acceptRun,
  applyUpdate,
  clearDismissedTasks,
  dismissBackgroundTask,
  emptyChat,
  getVisibleBackgroundTasks,
  setApprovalResolving,
  syncHistory,
  upsertBackgroundTask,
} from "./state.ts";
import {
  extractEntryPreview,
  formatMessageDividerTime,
  formatSessionTime,
  shouldShowTimeDivider,
} from "./timeFormat.ts";
import { computeChatUsageMetrics, formatCompactTokens } from "./usage.ts";

function update(
  chat,
  sequence,
  run_id,
  type,
  fields = {},
  entry = null,
  outcome = null,
) {
  return applyUpdate(chat, {
    role_id: "role",
    sequence,
    event: type ? { run_id, type, ...fields } : null,
    entry,
    outcome,
  });
}

test("a stale run start cannot replace an active or finished run", () => {
  let chat = update(emptyChat, 1, "earlier", "agent_start");
  chat = update(chat, 2, "earlier", "agent_end", { status: "ok" });
  chat = acceptRun(chat, "current");
  chat = update(chat, 3, "current", "agent_start");
  chat = update(chat, 4, "current", "message_start", {
    message_id: "reply",
    message: {},
  });
  chat = update(chat, 1, "earlier", "agent_start");
  assert.equal(chat.run.id, "current");

  chat = update(chat, 5, "current", "agent_end", { status: "ok" });
  chat = update(chat, 1, "earlier", "agent_start");
  assert.equal(chat.run, undefined);
  assert.equal(chat.lastRunId, "current");
  assert.equal(acceptRun(chat, "current").run, undefined);
});

test("duplicate deltas and late updates cannot change the completed message", () => {
  let chat = update(emptyChat, 1, "run", "agent_start");
  chat = update(chat, 2, "run", "message_start", {
    message_id: "reply",
    message: {},
  });
  chat = update(chat, 3, "run", "message_start", {
    message_id: "tool-result",
    message: { role: "tool" },
  });
  assert.equal(chat.run.messageId, "reply");
  const delta = {
    message_id: "reply",
    assistantMessageEvent: { type: "text_delta", delta: "received" },
  };
  chat = update(chat, 4, "run", "message_update", delta);
  chat = update(chat, 4, "run", "message_update", delta);
  assert.deepEqual(chat.run.content, [{ type: "text", text: "received" }]);

  const message = {
    message_id: "reply",
    role: "assistant",
    content: [{ type: "text", text: "received" }],
    model: "fixture",
    usage: null,
    finish_reason: "stop",
  };
  const entry = {
    entry_id: "entry",
    conversation_id: "conversation",
    position: 1,
    created_at: "2026-11-18T00:00:00Z",
    message,
  };
  chat = update(
    chat,
    5,
    "run",
    "message_end",
    { message_id: "reply", message },
    entry,
  );
  chat = update(chat, 6, "run", "agent_end", { status: "ok" });
  chat = update(chat, 7, "run", "message_update", {
    message_id: "reply",
    assistantMessageEvent: { type: "text_delta", delta: "late" },
  });
  assert.equal(chat.run, undefined);
  assert.deepEqual(chat.entries, [entry]);
});

test("a committed reply does not need a matching message start", () => {
  const message = {
    message_id: "saved",
    role: "assistant",
    content: [{ type: "text", text: "saved reply" }],
    model: "fixture",
    usage: null,
    finish_reason: "stop",
  };
  const entry = {
    entry_id: "entry",
    conversation_id: "conversation",
    position: 1,
    created_at: "2026-11-18T00:00:00Z",
    message,
  };
  const fields = { message_id: message.message_id, message };
  const started = update(emptyChat, 1, "run", "agent_start");

  const withoutPreview = update(
    started,
    2,
    "run",
    "message_end",
    fields,
    entry,
  );
  assert.deepEqual(withoutPreview.entries, [entry]);
  assert.equal(withoutPreview.run, started.run);

  let chat = update(started, 2, "run", "message_start", {
    message_id: "preview",
    message: { role: "assistant" },
  });
  chat = update(chat, 3, "run", "message_update", {
    message_id: "preview",
    assistantMessageEvent: { type: "text_delta", delta: "still streaming" },
  });
  assert.equal(update(chat, 4, "other", "message_end", fields, entry), chat);
  const saved = update(chat, 4, "run", "message_end", fields, entry);
  assert.deepEqual(saved.entries, [entry]);
  assert.equal(saved.run, chat.run);
});

test("tool progress replaces the preview for the active call and clears on end", () => {
  let chat = update(emptyChat, 1, "run", "agent_start");
  chat = update(chat, 2, "run", "turn_start", { round_number: 1 });
  chat = update(chat, 3, "run", "tool_execution_start", {
    tool_call_id: "active",
  });
  const snapshot = (tool_call_id, text) => ({
    tool_call_id,
    partial_result: { content: [{ type: "text", text }] },
  });
  chat = update(
    chat,
    4,
    "run",
    "tool_execution_update",
    snapshot("active", "partial"),
  );
  chat = update(
    chat,
    5,
    "run",
    "tool_execution_update",
    snapshot("active", "new"),
  );
  chat = update(
    chat,
    6,
    "run",
    "tool_execution_update",
    snapshot("other", "stale"),
  );
  assert.deepEqual(chat.run.toolProgress, [{ type: "text", text: "new" }]);
  chat = update(chat, 7, "run", "tool_execution_end", {
    tool_call_id: "active",
  });
  chat = update(
    chat,
    8,
    "run",
    "tool_execution_update",
    snapshot("active", "late"),
  );
  assert.equal(chat.run.toolProgress, undefined);
  assert.deepEqual(chat.entries, []);
});

test("chat outcome surfaces application error, warning, and recovery even without an agent event", () => {
  let chat = update(emptyChat, 1, "run-1", "agent_start");
  chat = update(
    chat,
    2,
    "run-1",
    "agent_end",
    { status: "ok", error: null },
    null,
    {
      run_id: "run-1",
      status: "error",
      error: "保存失败",
      warning: "轨迹写入失败",
      recovery: "retry",
    },
  );
  assert.equal(chat.run, undefined);
  assert.equal(chat.lastRunId, "run-1");
  assert.equal(chat.notice, "保存失败 轨迹写入失败");
  assert.equal(chat.recovery, "retry");

  chat = update(chat, 3, "run-2", "agent_start");
  chat = update(chat, 4, "run-2", null, {}, null, {
    run_id: "run-2",
    status: "error",
    error: "本次运行失败",
    warning: null,
    recovery: "retry",
  });
  assert.equal(chat.run, undefined);
  assert.equal(chat.lastRunId, "run-2");
  assert.equal(chat.notice, "本次运行失败");
  assert.equal(chat.recovery, "retry");
});

test("compaction events toggle compacting for the active run without altering entries", () => {
  const existingEntry = {
    entry_id: "entry-1",
    conversation_id: "conversation",
    position: 1,
    created_at: "2026-11-28T00:00:00Z",
    message: {
      message_id: "user-1",
      role: "user",
      content: [{ type: "text", text: "你好" }],
    },
  };
  const baseChat = { ...emptyChat, entries: [existingEntry] };

  let chat = update(baseChat, 1, "run-1", "agent_start");
  assert.equal(chat.run.compacting, undefined);

  chat = update(chat, 2, "run-1", "compaction_start", {
    trigger: "watermark",
    round_number: null,
  });
  assert.equal(chat.run.compacting, true);
  assert.deepEqual(chat.entries, [existingEntry]);

  // Stale sequence or mismatched run_id must be ignored.
  assert.equal(
    update(chat, 2, "run-1", "compaction_end", {
      trigger: "watermark",
      round_number: null,
      status: "ok",
    }),
    chat,
  );
  assert.equal(
    update(chat, 3, "other-run", "compaction_end", {
      trigger: "watermark",
      round_number: null,
      status: "ok",
    }),
    chat,
  );
  assert.equal(chat.run.compacting, true);

  chat = update(chat, 3, "run-1", "compaction_end", {
    trigger: "watermark",
    round_number: null,
    status: "ok",
    warning: null,
  });
  assert.equal(chat.run.compacting, false);
  assert.deepEqual(chat.entries, [existingEntry]);

  // agent_end clears run while keeping entries intact.
  chat = update(chat, 4, "run-1", "compaction_start", {
    trigger: "inter_round",
    round_number: 2,
  });
  assert.equal(chat.run.compacting, true);
  chat = update(chat, 5, "run-1", "agent_end", {
    status: "cancelled",
    error: null,
  });
  assert.equal(chat.run, undefined);
  assert.deepEqual(chat.entries, [existingEntry]);

  // outcome also clears run (including while compacting) without altering entries.
  chat = update(chat, 6, "run-2", "agent_start");
  chat = update(chat, 7, "run-2", "compaction_start", {
    trigger: "overflow",
    round_number: 1,
  });
  assert.equal(chat.run.compacting, true);
  assert.equal(
    update(chat, 8, "other-run", null, {}, null, {
      run_id: "other-run",
      status: "error",
      error: "不匹配",
      warning: null,
      recovery: null,
    }),
    chat,
  );
  chat = update(chat, 8, "run-2", null, {}, null, {
    run_id: "run-2",
    status: "ok",
    error: null,
    warning: "摘要压缩失败，已临时截断较早对话继续回复",
    recovery: null,
  });
  assert.equal(chat.run, undefined);
  assert.equal(chat.notice, "摘要压缩失败，已临时截断较早对话继续回复");
  assert.deepEqual(chat.entries, [existingEntry]);
});

test("memory governance updates without events or outcomes keep chat state intact", () => {
  const existingEntry = {
    entry_id: "entry-1",
    conversation_id: "conversation",
    position: 1,
    created_at: "2026-11-28T00:00:00Z",
    message: {
      message_id: "user-1",
      role: "user",
      content: [{ type: "text", text: "你好" }],
    },
  };
  const chat = {
    entries: [existingEntry],
    lastRunId: "run-1",
    lastSequence: 4,
    notice: "保留提示",
  };
  const afterMemoryChange = applyUpdate(chat, {
    role_id: "role",
    sequence: 5,
    event: null,
    entry: null,
    outcome: null,
    memories_changed: true,
    consolidation: {
      run_id: "cons-1",
      role_id: "role",
      status: "ok",
      merged_source_count: 2,
      created_count: 1,
      archived_count: 2,
      circuit_breaker_tripped: false,
      message: "已将 2 条记忆合并为 1 条，可在「已归档」随时恢复。",
    },
  });
  assert.equal(afterMemoryChange, chat);
});

test("tool_execution_start records intent and preserves toolIntents across outcome", () => {
  let chat = update(emptyChat, 1, "run-1", "agent_start");
  chat = update(chat, 2, "run-1", "tool_execution_start", {
    tool_call_id: "call-1",
    tool_name: "glob",
    intent: "查看工作区文件",
  });
  assert.equal(chat.run.toolName, "glob");
  assert.equal(chat.run.toolIntent, "查看工作区文件");
  assert.deepEqual(chat.toolIntents, { "call-1": "查看工作区文件" });

  chat = update(chat, 3, "run-1", "tool_execution_end", {
    tool_call_id: "call-1",
    tool_name: "glob",
    is_error: false,
  });
  assert.equal(chat.run.toolCallId, undefined);
  assert.equal(chat.run.toolIntent, undefined);
  assert.deepEqual(chat.toolIntents, { "call-1": "查看工作区文件" });

  chat = update(chat, 4, "run-1", null, {}, null, {
    run_id: "run-1",
    status: "ok",
    error: null,
    warning: null,
    recovery: null,
  });
  assert.equal(chat.run, undefined);
  assert.deepEqual(chat.toolIntents, { "call-1": "查看工作区文件" });
});

test("approval events update and clear pendingApproval and syncHistory restores on role switch", () => {
  const details = {
    approval_id: "app-1",
    tool_call_id: "call-1",
    tool_name: "bash",
    domain: "host_command",
    risk_level: "L3",
    source: "builtin",
    summary: "执行本机命令：ls",
    display: { command: "ls", cwd: "/tmp/ws", timeout: 5 },
    tainted: true,
    taint_warning: "本轮已读取不可信内容",
    claimed_intent: "列出目录",
  };

  let chat = update(emptyChat, 1, "run-1", "agent_start");
  chat = update(chat, 2, "run-1", "tool_approval_requested", details);
  assert.deepEqual(chat.run.pendingApproval, details);
  assert.equal(chat.run.resolvingApproval, false);

  chat = setApprovalResolving(chat, "run-1", "app-1", true);
  assert.equal(chat.run.resolvingApproval, true);

  // Mismatched approval_id is ignored.
  const ignored = update(chat, 3, "run-1", "tool_approval_resolved", {
    approval_id: "other",
    tool_call_id: "call-1",
    tool_name: "bash",
    decision: "approved",
    reason: null,
  });
  assert.deepEqual(ignored.run.pendingApproval, details);

  chat = update(chat, 3, "run-1", "tool_approval_resolved", {
    approval_id: "app-1",
    tool_call_id: "call-1",
    tool_name: "bash",
    decision: "rejected",
    reason: "不要执行",
  });
  assert.equal(chat.run.pendingApproval, undefined);
  assert.equal(chat.run.resolvingApproval, false);

  // Restoring from chat.history hydrates pendingApproval even on fresh state.
  const restored = syncHistory(emptyChat, {
    entries: [],
    recovery: null,
    active_run_id: "run-9",
    pending_approval: details,
  });
  assert.equal(restored.run.id, "run-9");
  assert.deepEqual(restored.run.pendingApproval, details);

  // A stale chat.history snapshot arriving after outcome finished the run must not resurrect it.
  const finished = update(restored, 10, "run-9", null, {}, null, {
    run_id: "run-9",
    status: "ok",
    error: null,
    warning: null,
    recovery: null,
  });
  assert.equal(finished.run, undefined);
  assert.equal(finished.lastRunId, "run-9");
  const afterStaleHistory = syncHistory(finished, {
    entries: [],
    recovery: null,
    active_run_id: "run-9",
    pending_approval: details,
  });
  assert.equal(afterStaleHistory.run, undefined);
});

test("model_retry updates retryStatus across attempts and clears on progress or terminal events", () => {
  let chat = update(emptyChat, 1, "run-1", "agent_start");
  assert.equal(chat.run.retryStatus, undefined);

  chat = update(chat, 2, "run-1", "model_retry", {
    round_number: 1,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "rate_limit",
    status_code: 429,
  });
  assert.deepEqual(chat.run.retryStatus, {
    attempt: 1,
    maxAttempts: 2,
    errorKind: "rate_limit",
    statusCode: 429,
  });

  // Stale sequence or mismatched run_id must be ignored.
  assert.equal(
    update(chat, 2, "run-1", "model_retry", {
      round_number: 1,
      attempt: 2,
      max_attempts: 2,
      delay_seconds: 2.0,
      error_kind: "timeout",
      status_code: null,
    }),
    chat,
  );
  assert.equal(
    update(chat, 3, "other-run", "model_retry", {
      round_number: 1,
      attempt: 2,
      max_attempts: 2,
      delay_seconds: 2.0,
      error_kind: "timeout",
      status_code: null,
    }),
    chat,
  );

  // Second retry attempt updates retryStatus.
  chat = update(chat, 3, "run-1", "model_retry", {
    round_number: 1,
    attempt: 2,
    max_attempts: 2,
    delay_seconds: 2.0,
    error_kind: "timeout",
    status_code: null,
  });
  assert.deepEqual(chat.run.retryStatus, {
    attempt: 2,
    maxAttempts: 2,
    errorKind: "timeout",
    statusCode: null,
  });

  // Clears on message_start (assistant).
  chat = update(chat, 4, "run-1", "message_start", {
    message_id: "msg-1",
    message: { role: "assistant" },
  });
  assert.equal(chat.run.retryStatus, undefined);
  assert.equal(chat.run.messageId, "msg-1");

  // Clears on message_update without delta (e.g., text_start after pre-first-byte retry) and with text_delta.
  chat = update(chat, 5, "run-1", "model_retry", {
    round_number: 1,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "network_error",
  });
  assert.equal(chat.run.retryStatus.errorKind, "network_error");
  assert.equal(chat.run.retryStatus.statusCode, null);
  chat = update(chat, 6, "run-1", "message_update", {
    message_id: "msg-1",
    assistantMessageEvent: { type: "text_start" },
  });
  assert.equal(chat.run.retryStatus, undefined);

  chat = update(chat, 7, "run-1", "model_retry", {
    round_number: 1,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "server_error",
    status_code: 503,
  });
  chat = update(chat, 8, "run-1", "message_update", {
    message_id: "msg-1",
    assistantMessageEvent: { type: "text_delta", delta: "你好" },
  });
  assert.equal(chat.run.retryStatus, undefined);
  assert.deepEqual(chat.run.content, [{ type: "text", text: "你好" }]);

  // Clears on turn_end, compaction_start, tool_execution_start.
  chat = update(chat, 9, "run-1", "model_retry", {
    round_number: 1,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "rate_limit",
    status_code: 429,
  });
  chat = update(chat, 10, "run-1", "turn_end", {
    round_number: 1,
    status: "error",
    error_kind: "rate_limit",
    status_code: 429,
  });
  assert.equal(chat.run.retryStatus, undefined);

  chat = update(chat, 11, "run-1", "model_retry", {
    round_number: 2,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "timeout",
    status_code: null,
  });
  chat = update(chat, 12, "run-1", "compaction_start", {
    trigger: "watermark",
    round_number: 2,
  });
  assert.equal(chat.run.retryStatus, undefined);
  assert.equal(chat.run.compacting, true);

  chat = update(chat, 13, "run-1", "compaction_end", {
    trigger: "watermark",
    round_number: 2,
    status: "ok",
  });
  chat = update(chat, 14, "run-1", "model_retry", {
    round_number: 2,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "network_error",
    status_code: null,
  });
  chat = update(chat, 15, "run-1", "tool_execution_start", {
    tool_call_id: "call-1",
    tool_name: "read_file",
  });
  assert.equal(chat.run.retryStatus, undefined);
  assert.equal(chat.run.toolCallId, "call-1");

  // Stopping state is preserved alongside retryStatus and both clear on outcome.
  chat = update(chat, 16, "run-1", "tool_execution_end", {
    tool_call_id: "call-1",
    tool_name: "read_file",
    is_error: false,
  });
  chat = { ...chat, run: { ...chat.run, stopping: true } };
  chat = update(chat, 17, "run-1", "model_retry", {
    round_number: 3,
    attempt: 1,
    max_attempts: 2,
    delay_seconds: 1.0,
    error_kind: "server_error",
    status_code: 502,
  });
  assert.equal(chat.run.stopping, true);
  assert.equal(chat.run.retryStatus.errorKind, "server_error");

  chat = update(chat, 18, "run-1", null, {}, null, {
    run_id: "run-1",
    status: "cancelled",
    error: null,
    warning: null,
    recovery: "continue",
  });
  assert.equal(chat.run, undefined);
  assert.equal(chat.recovery, "continue");
});

test("formatSessionTime and formatMessageDividerTime format relative local times", () => {
  const now = new Date(2026, 11, 4, 15, 30, 0); // 2026-12-04 15:30 local (Fri)
  const sameDay = new Date(2026, 11, 4, 9, 5, 0).toISOString();
  const yesterday = new Date(2026, 11, 3, 21, 15, 0).toISOString();
  const threeDaysAgo = new Date(2026, 11, 1, 10, 4, 0).toISOString(); // Tuesday
  const sameYearOlder = new Date(2026, 4, 9, 8, 20, 0).toISOString();
  const lastYear = new Date(2025, 10, 2, 18, 0, 0).toISOString();

  assert.equal(formatSessionTime(sameDay, now), "09:05");
  assert.equal(formatSessionTime(yesterday, now), "昨天 21:15");
  assert.equal(formatSessionTime(threeDaysAgo, now), "周二");
  assert.equal(formatSessionTime(sameYearOlder, now), "05/09");
  assert.equal(formatSessionTime(lastYear, now), "2025/11/02");
  assert.equal(formatSessionTime("not-a-date", now), "");

  assert.equal(formatMessageDividerTime(sameDay, now), "09:05");
  assert.equal(formatMessageDividerTime(yesterday, now), "昨天 21:15");
  assert.equal(formatMessageDividerTime(threeDaysAgo, now), "周二 10:04");
  assert.equal(formatMessageDividerTime(sameYearOlder, now), "05/09 08:20");
  assert.equal(formatMessageDividerTime(lastYear, now), "2025/11/02 18:00");
});

test("shouldShowTimeDivider triggers on first message or elapsed threshold", () => {
  assert.equal(shouldShowTimeDivider(null, "2026-12-04T10:00:00Z"), true);
  assert.equal(
    shouldShowTimeDivider("2026-12-04T10:00:00Z", "2026-12-04T10:04:59Z"),
    false,
  );
  assert.equal(
    shouldShowTimeDivider("2026-12-04T10:00:00Z", "2026-12-04T10:05:00Z"),
    true,
  );
  assert.equal(
    shouldShowTimeDivider(
      "2026-12-04T10:00:00Z",
      "2026-12-04T10:01:30Z",
      60_000,
    ),
    true,
  );
  assert.equal(shouldShowTimeDivider("2026-12-04T10:00:00Z", "bad"), false);
});

test("extractEntryPreview skips tool entries, collapses whitespace, truncates, and tags tool-call-only messages", () => {
  const toolEntry = {
    entry_id: "e-tool",
    conversation_id: "c1",
    position: 1,
    created_at: "2026-12-04T10:00:00Z",
    message: {
      message_id: "m-tool",
      role: "tool",
      content: [{ type: "text", text: "tool output" }],
      tool_call_id: "call-1",
      name: "read_file",
      is_error: false,
      metadata: {},
    },
  };
  assert.equal(extractEntryPreview(toolEntry), null);

  const userEntry = {
    entry_id: "e-user",
    conversation_id: "c1",
    position: 2,
    created_at: "2026-12-04T10:01:00Z",
    message: {
      message_id: "m-user",
      role: "user",
      content: [{ type: "text", text: "  第一行\n\n   第二行\t内容  " }],
    },
  };
  assert.deepEqual(extractEntryPreview(userEntry), {
    preview_text: "第一行 第二行 内容",
    last_message_at: "2026-12-04T10:01:00Z",
  });

  const longText = "字".repeat(90);
  const longEntry = {
    entry_id: "e-long",
    conversation_id: "c1",
    position: 3,
    created_at: "2026-12-04T10:02:00Z",
    message: {
      message_id: "m-long",
      role: "assistant",
      content: [{ type: "text", text: longText }],
      model: "test",
      usage: null,
      finish_reason: "stop",
    },
  };
  const longPreview = extractEntryPreview(longEntry);
  assert.equal(Array.from(longPreview.preview_text).length, 80);
  assert.ok(longPreview.preview_text.endsWith("…"));

  const toolCallOnlyEntry = {
    entry_id: "e-tc",
    conversation_id: "c1",
    position: 4,
    created_at: "2026-12-04T10:03:00Z",
    message: {
      message_id: "m-tc",
      role: "assistant",
      content: [
        {
          type: "tool_call",
          tool_call_id: "call-2",
          name: "get_local_time",
          arguments: {},
        },
      ],
      model: "test",
      usage: null,
      finish_reason: "tool_calls",
    },
  };
  assert.deepEqual(extractEntryPreview(toolCallOnlyEntry), {
    preview_text: "[工具调用]",
    last_message_at: "2026-12-04T10:03:00Z",
  });
});

test("computeChatUsageMetrics uses measured post-compaction usage or estimated fallback and aggregates totals", () => {
  const preCompaction = {
    entry_id: "e1",
    conversation_id: "c1",
    position: 2,
    created_at: "2026-12-04T10:00:00Z",
    message: {
      message_id: "a1",
      role: "assistant",
      content: [{ type: "text", text: "hi" }],
      model: "gpt-4.1",
      usage: { input_tokens: 1000, output_tokens: 200, cached_tokens: 500 },
      finish_reason: "stop",
    },
  };
  const postCompaction = {
    entry_id: "e2",
    conversation_id: "c1",
    position: 5,
    created_at: "2026-12-04T10:05:00Z",
    message: {
      message_id: "a2",
      role: "assistant",
      content: [{ type: "text", text: "hello" }],
      model: "gpt-4.1",
      usage: { input_tokens: 4000, output_tokens: 500, cached_tokens: 2000 },
      finish_reason: "stop",
    },
  };

  // Case 1: post-compaction measured usage available
  const measured = computeChatUsageMetrics([preCompaction, postCompaction], {
    model_name: "gpt-4.1",
    context_window_tokens: 128000,
    compaction_trigger_tokens: 96000,
    compaction_count: 1,
    last_compaction_position: 3,
    active_estimated_tokens: 3500,
  });
  assert.equal(measured.contextSource, "measured");
  assert.equal(measured.contextUsedTokens, 4000);
  assert.equal(measured.latestInputTokens, 4000);
  assert.equal(measured.latestOutputTokens, 500);
  assert.equal(measured.latestCachedTokens, 2000);
  assert.equal(measured.latestCacheHitRate, 50);
  assert.equal(measured.totalInputTokens, 5000);
  assert.equal(measured.totalOutputTokens, 700);
  assert.equal(measured.totalCachedTokens, 2500);
  assert.equal(measured.totalCacheHitRate, 50);
  assert.equal(measured.compactionTriggerTokens, 96000);
  assert.equal(measured.compactionCount, 1);
  assert.equal(measured.modelName, "gpt-4.1");

  // Case 2: compaction happened after all assistant usage entries -> falls back to active_estimated_tokens
  const estimated = computeChatUsageMetrics([preCompaction, postCompaction], {
    model_name: "gpt-4.1",
    context_window_tokens: 128000,
    compaction_trigger_tokens: 96000,
    compaction_count: 2,
    last_compaction_position: 5,
    active_estimated_tokens: 1800,
  });
  assert.equal(estimated.contextSource, "estimated");
  assert.equal(estimated.contextUsedTokens, 1800);

  // Case 3: cached_tokens omitted/null -> cache fields remain null
  const noCacheEntry = {
    entry_id: "e3",
    conversation_id: "c1",
    position: 1,
    created_at: "2026-12-04T10:00:00Z",
    message: {
      message_id: "a3",
      role: "assistant",
      content: [{ type: "text", text: "ok" }],
      model: "controlled",
      usage: { input_tokens: 12, output_tokens: 6, cached_tokens: null },
      finish_reason: "stop",
    },
  };
  const noCache = computeChatUsageMetrics([noCacheEntry], null);
  assert.equal(noCache.contextSource, "measured");
  assert.equal(noCache.contextUsedTokens, 12);
  assert.equal(noCache.latestCachedTokens, null);
  assert.equal(noCache.latestCacheHitRate, null);
  assert.equal(noCache.totalCachedTokens, null);
  assert.equal(noCache.totalCacheHitRate, null);
  assert.equal(noCache.contextUsagePercent, null);
  assert.equal(noCache.modelName, "controlled");
});

test("formatCompactTokens formats small, k, and large token counts", () => {
  assert.equal(formatCompactTokens(0), "0");
  assert.equal(formatCompactTokens(850), "850");
  assert.equal(formatCompactTokens(1000), "1k");
  assert.equal(formatCompactTokens(1200), "1.2k");
  assert.equal(formatCompactTokens(12400), "12.4k");
  assert.equal(formatCompactTokens(128000), "128k");
  assert.equal(formatCompactTokens(1500000), "1.5M");
});

test("attachmentUrl and extractEntryPreview handle UserMessage image blocks", () => {
  assert.equal(
    attachmentUrl("0123456789abcdef0123456789abcdef.png"),
    "virtualmate-attachment://file/0123456789abcdef0123456789abcdef.png",
  );

  const imageOnlyUser = {
    entry_id: "e-img",
    conversation_id: "c1",
    position: 5,
    created_at: "2026-12-05T10:00:00Z",
    message: {
      message_id: "m-img",
      role: "user",
      content: [
        {
          type: "image",
          filename: "0123456789abcdef0123456789abcdef.png",
          mime_type: "image/png",
          width: 100,
          height: 80,
          label: "clip.png",
        },
      ],
    },
  };
  assert.deepEqual(extractEntryPreview(imageOnlyUser), {
    preview_text: "[图片]",
    last_message_at: "2026-12-05T10:00:00Z",
  });

  const textAndImageUser = {
    entry_id: "e-img-txt",
    conversation_id: "c1",
    position: 6,
    created_at: "2026-12-05T10:01:00Z",
    message: {
      message_id: "m-img-txt",
      role: "user",
      content: [
        { type: "text", text: "  帮我看一下  " },
        {
          type: "image",
          filename: "0123456789abcdef0123456789abcdef.jpg",
          mime_type: "image/jpeg",
          width: 100,
          height: 80,
          label: "photo.jpg",
        },
      ],
    },
  };
  assert.deepEqual(extractEntryPreview(textAndImageUser), {
    preview_text: "帮我看一下",
    last_message_at: "2026-12-05T10:01:00Z",
  });
});

test("planImageAdditions validates MIME, 20 MiB limit, label length, and 4-image cap", () => {
  assert.equal(resolveCandidateImageMime("image/png", "a.png"), "image/png");
  assert.equal(resolveCandidateImageMime("image/jpg", "a.jpg"), "image/jpeg");
  assert.equal(resolveCandidateImageMime("", "photo.WEBP"), "image/webp");
  assert.equal(resolveCandidateImageMime("application/pdf", "doc.pdf"), null);
  assert.equal(resolveCandidateImageMime("", "note.txt"), null);

  assert.equal(normalizeImageLabel("  a\n  b  "), "a b");
  assert.equal(normalizeImageLabel("x".repeat(150)).length, 120);

  // Full cap rejects immediately
  const full = planImageAdditions(4, [
    { name: "a.png", type: "image/png", size: 128 },
  ]);
  assert.equal(full.accepted.length, 0);
  assert.match(full.error, /最多只能附带 4 张/);

  // Partial cap accepts remaining slots and filters invalid/oversized files
  const mixed = planImageAdditions(2, [
    { name: "bad.pdf", type: "application/pdf", size: 100 },
    { name: "empty.png", type: "image/png", size: 0 },
    { name: "huge.png", type: "image/png", size: MAX_RAW_IMAGE_BYTES + 1 },
    { name: "ok1.png", type: "image/png", size: 1024 },
    { name: "ok2.gif", type: "image/gif", size: 2048 },
    { name: "extra.webp", type: "image/webp", size: 512 },
  ]);
  assert.deepEqual(mixed.accepted, [
    { index: 3, mimeType: "image/png", label: "ok1.png" },
    { index: 4, mimeType: "image/gif", label: "ok2.gif" },
  ]);
  assert.ok(mixed.error);
});

test("resolveVisionCapability matches direct, bridge, env fallback, and unsupported states", () => {
  assert.equal(resolveVisionCapability(null).enabled, false);

  const textProfile = {
    id: "m-text",
    name: "DeepSeek",
    provider: "deepseek",
    base_url: "https://api.deepseek.com",
    model_id: "deepseek-chat",
    context_window: null,
    supports_vision: false,
    supports_reasoning: false,
    has_api_key: true,
    api_key_hint: "sk-...1",
  };
  const visionProfile = {
    id: "m-vision",
    name: "GPT-4o",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model_id: "gpt-4o",
    context_window: null,
    supports_vision: true,
    supports_reasoning: false,
    has_api_key: true,
    api_key_hint: "sk-...2",
  };
  const envOff = {
    active: false,
    has_api_key: false,
    model_id: "deepseek-flash",
    base_url: "https://api.deepseek.com",
    vision_enabled: false,
  };

  // Text-only active + no vision model -> disabled
  assert.deepEqual(
    resolveVisionCapability({
      models: [textProfile, visionProfile],
      active_chat_model_id: "m-text",
      reasoning_effort: "off",
      vision_model_id: null,
      env_fallback: { ...envOff, vision_enabled: true },
      encryption_available: true,
    }),
    { enabled: false, mode: "none", hasVisionProfiles: true },
  );

  // Text-only active + valid vision_model_id -> bridge enabled
  assert.deepEqual(
    resolveVisionCapability({
      models: [textProfile, visionProfile],
      active_chat_model_id: "m-text",
      reasoning_effort: "off",
      vision_model_id: "m-vision",
      env_fallback: envOff,
      encryption_available: true,
    }),
    { enabled: true, mode: "bridge", hasVisionProfiles: true },
  );

  // Vision-capable active + vision_model_id === null -> direct enabled
  assert.deepEqual(
    resolveVisionCapability({
      models: [textProfile, visionProfile],
      active_chat_model_id: "m-vision",
      reasoning_effort: "off",
      vision_model_id: null,
      env_fallback: envOff,
      encryption_available: true,
    }),
    { enabled: true, mode: "direct", hasVisionProfiles: true },
  );

  // No UI models + env_fallback.vision_enabled === true -> env enabled
  assert.deepEqual(
    resolveVisionCapability({
      models: [],
      active_chat_model_id: null,
      reasoning_effort: "off",
      vision_model_id: null,
      env_fallback: { ...envOff, active: true, vision_enabled: true },
      encryption_available: true,
    }),
    { enabled: true, mode: "env", hasVisionProfiles: false },
  );

  // No UI models + env_fallback.vision_enabled === false -> disabled
  assert.deepEqual(
    resolveVisionCapability({
      models: [],
      active_chat_model_id: null,
      reasoning_effort: "off",
      vision_model_id: null,
      env_fallback: { ...envOff, active: true, vision_enabled: false },
      encryption_available: true,
    }),
    { enabled: false, mode: "none", hasVisionProfiles: false },
  );
});

function makeTask(overrides = {}) {
  return {
    id: "task-1",
    role_id: "role",
    kind: "bash",
    recovery_policy: "ephemeral",
    status: "running",
    summary: "后台命令：pytest",
    output_tail: "",
    output_truncated: false,
    exit_code: null,
    error_message: null,
    created_at: "2026-12-06T00:00:00Z",
    started_at: "2026-12-06T00:00:00Z",
    ended_at: null,
    updated_at: "2026-12-06T00:00:01Z",
    ...overrides,
  };
}

test("syncHistory hydrates background_tasks and applyUpdate upserts ChatUpdate.task with null event/outcome", () => {
  const olderTerminal = makeTask({
    id: "task-old",
    status: "succeeded",
    exit_code: 0,
    ended_at: "2026-12-06T00:00:10Z",
    updated_at: "2026-12-06T00:00:10Z",
  });
  const activeTask = makeTask({
    id: "task-live",
    status: "running",
    updated_at: "2026-12-06T00:00:05Z",
  });

  // 1. Hydrate from chat.history (active sorted before terminal)
  let chat = syncHistory(emptyChat, {
    entries: [],
    recovery: null,
    active_run_id: null,
    pending_approval: null,
    background_tasks: [olderTerminal, activeTask],
  });
  assert.deepEqual(
    chat.backgroundTasks.map((t) => t.id),
    ["task-live", "task-old"],
  );

  // 2. Standalone ChatUpdate.task with null event, entry, outcome updates task without altering run/entries/notice
  chat = update(chat, 1, "run-1", "agent_start");
  chat = { ...chat, notice: "保留提示" };
  const updatedLive = makeTask({
    id: "task-live",
    status: "running",
    output_tail: "step 1 ok\n",
    updated_at: "2026-12-06T00:00:15Z",
  });
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 2,
    event: null,
    entry: null,
    outcome: null,
    task: updatedLive,
  });
  assert.equal(chat.lastSequence, 2);
  assert.equal(chat.run.id, "run-1");
  assert.equal(chat.notice, "保留提示");
  assert.equal(chat.backgroundTasks[0].output_tail, "step 1 ok\n");

  // 3. Stale sequence is ignored; brand new task arrives via standalone ChatUpdate.task
  const staleIgnored = applyUpdate(chat, {
    role_id: "role",
    sequence: 2,
    event: null,
    entry: null,
    outcome: null,
    task: makeTask({ id: "task-stale" }),
  });
  assert.equal(staleIgnored, chat);

  const newTask = makeTask({
    id: "task-new",
    status: "running",
    created_at: "2026-12-06T00:00:20Z",
    started_at: "2026-12-06T00:00:20Z",
    updated_at: "2026-12-06T00:00:20Z",
  });
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 3,
    event: null,
    entry: null,
    outcome: null,
    task: newTask,
  });
  assert.deepEqual(
    chat.backgroundTasks.map((t) => t.id),
    ["task-new", "task-live", "task-old"],
  );
});

test("dismissed terminal tasks stay hidden across history sync until cleared or re-activated", () => {
  const doneTask = makeTask({
    id: "task-done",
    status: "succeeded",
    exit_code: 0,
    ended_at: "2026-12-06T00:00:10Z",
    updated_at: "2026-12-06T00:00:10Z",
  });
  const runningTask = makeTask({
    id: "task-run",
    status: "running",
    updated_at: "2026-12-06T00:00:12Z",
  });

  let chat = syncHistory(emptyChat, {
    entries: [],
    recovery: null,
    active_run_id: null,
    pending_approval: null,
    background_tasks: [runningTask, doneTask],
  });

  // Active task cannot be dismissed
  assert.equal(dismissBackgroundTask(chat, "task-run"), chat);

  // Terminal task can be dismissed
  chat = dismissBackgroundTask(chat, "task-done");
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-run"],
  );

  // Role switch / chat.history re-sync keeps dismissed terminal task hidden
  chat = syncHistory(chat, {
    entries: [],
    recovery: null,
    active_run_id: null,
    pending_approval: null,
    background_tasks: [runningTask, doneTask],
  });
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-run"],
  );

  // New terminal or running task arriving is visible
  const newerTask = makeTask({
    id: "task-newer",
    status: "failed",
    exit_code: 1,
    ended_at: "2026-12-06T00:00:20Z",
    updated_at: "2026-12-06T00:00:20Z",
  });
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 1,
    event: null,
    entry: null,
    outcome: null,
    task: newerTask,
  });
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-run", "task-newer"],
  );

  // If a previously dismissed task transitions back to running, show it again
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 2,
    event: null,
    entry: null,
    outcome: null,
    task: makeTask({
      id: "task-done",
      status: "running",
      ended_at: null,
      updated_at: "2026-12-06T00:00:25Z",
    }),
  });
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-done", "task-run", "task-newer"],
  );

  // Poll response must not regress a terminal task back to active
  chat = upsertBackgroundTask(
    chat,
    makeTask({
      id: "task-newer",
      status: "running",
      ended_at: null,
      updated_at: "2026-12-06T00:00:18Z",
    }),
    { fromPoll: true },
  );
  assert.equal(
    chat.backgroundTasks.find((t) => t.id === "task-newer").status,
    "failed",
  );

  // clearDismissedTasks resets dismissed IDs cleanly
  chat = dismissBackgroundTask(chat, "task-newer");
  assert.equal(
    getVisibleBackgroundTasks(chat).some((t) => t.id === "task-newer"),
    false,
  );
  chat = clearDismissedTasks(chat);
  assert.equal(
    getVisibleBackgroundTasks(chat).some((t) => t.id === "task-newer"),
    true,
  );
});

test("chat.stop cancellation outcome and agent_end preserve backgroundTasks and dismissedTaskIds", () => {
  const runningTask = makeTask({ id: "task-bg", status: "running" });
  const dismissedDone = makeTask({
    id: "task-old",
    status: "succeeded",
    ended_at: "2026-12-06T00:00:02Z",
  });
  let chat = syncHistory(emptyChat, {
    entries: [],
    recovery: null,
    active_run_id: null,
    pending_approval: null,
    background_tasks: [runningTask, dismissedDone],
  });
  chat = dismissBackgroundTask(chat, "task-old");
  chat = update(chat, 1, "run-chat", "agent_start");
  chat = update(
    chat,
    2,
    "run-chat",
    "agent_end",
    { status: "cancelled", error: null },
    null,
    {
      run_id: "run-chat",
      status: "cancelled",
      error: null,
      warning: null,
      recovery: "continue",
    },
  );
  assert.equal(chat.run, undefined);
  assert.equal(chat.recovery, "continue");
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-bg"],
  );
  assert.deepEqual(chat.dismissedTaskIds, ["task-old"]);

  // Also test agent_end without outcome
  chat = update(chat, 3, "run-chat-2", "agent_start");
  chat = update(chat, 4, "run-chat-2", "agent_end", {
    status: "cancelled",
    error: null,
  });
  assert.equal(chat.run, undefined);
  assert.deepEqual(
    getVisibleBackgroundTasks(chat).map((t) => t.id),
    ["task-bg"],
  );
  assert.deepEqual(chat.dismissedTaskIds, ["task-old"]);
});

test("syncHistory hydrates pendingInputs and applyUpdate handles event=null entry and pending_inputs", () => {
  const pendingOne = {
    id: "pin-1",
    text: "先查一下日志",
    mode: "queue",
    created_at: "2026-12-06T00:00:01Z",
  };
  const pendingSteer = {
    id: "pin-2",
    text: "改成只看 error",
    mode: "steer",
    created_at: "2026-12-06T00:00:02Z",
  };

  // 1. syncHistory hydrates pending_inputs
  let chat = syncHistory(emptyChat, {
    entries: [],
    recovery: null,
    active_run_id: "run-1",
    pending_approval: null,
    pending_inputs: { items: [pendingOne], paused: false },
  });
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: false,
  });

  // syncHistory without pending_inputs preserves existing pendingInputs
  chat = syncHistory(chat, {
    entries: [],
    recovery: null,
    active_run_id: "run-1",
    pending_approval: null,
  });
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: false,
  });

  // 2. applyUpdate with event=null + pending_inputs only
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 2,
    event: null,
    entry: null,
    outcome: null,
    pending_inputs: { items: [pendingOne, pendingSteer], paused: false },
  });
  assert.equal(chat.lastSequence, 2);
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne, pendingSteer],
    paused: false,
  });

  // Stale sequence is ignored
  const stale = applyUpdate(chat, {
    role_id: "role",
    sequence: 2,
    event: null,
    entry: null,
    outcome: null,
    pending_inputs: { items: [], paused: false },
  });
  assert.equal(stale, chat);

  // 3. applyUpdate with event=null + entry (e.g. steered UserMessage or batch user_entries) merges without duplicating
  const steeredEntry = {
    entry_id: "e-steer-1",
    conversation_id: "c1",
    position: 3,
    created_at: "2026-12-06T00:00:03Z",
    message: {
      message_id: "m-steer-1",
      role: "user",
      content: [{ type: "text", text: "改成只看 error" }],
    },
  };
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 3,
    event: null,
    entry: steeredEntry,
    outcome: null,
  });
  assert.equal(chat.lastSequence, 3);
  assert.deepEqual(chat.entries, [steeredEntry]);

  // Duplicate entry with higher sequence updates sequence without duplicating entry
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 4,
    event: null,
    entry: steeredEntry,
    outcome: null,
    pending_inputs: { items: [pendingOne], paused: false },
  });
  assert.equal(chat.lastSequence, 4);
  assert.equal(chat.entries.length, 1);
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: false,
  });

  // 4. outcome preserves pendingInputs and subsequent paused update sets paused=true
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 5,
    event: {
      run_id: "run-1",
      type: "agent_end",
      status: "cancelled",
      error: null,
    },
    entry: null,
    outcome: {
      run_id: "run-1",
      status: "cancelled",
      error: null,
      warning: null,
      recovery: "continue",
    },
  });
  assert.equal(chat.run, undefined);
  assert.equal(chat.recovery, "continue");
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: false,
  });

  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 6,
    event: null,
    entry: null,
    outcome: null,
    pending_inputs: { items: [pendingOne], paused: true },
  });
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: true,
  });

  // 5. agent_end without outcome also preserves pendingInputs
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 7,
    event: { run_id: "run-2", type: "agent_start" },
    entry: null,
    outcome: null,
  });
  chat = applyUpdate(chat, {
    role_id: "role",
    sequence: 8,
    event: { run_id: "run-2", type: "agent_end", status: "ok", error: null },
    entry: null,
    outcome: null,
  });
  assert.equal(chat.run, undefined);
  assert.deepEqual(chat.pendingInputs, {
    items: [pendingOne],
    paused: true,
  });
});
