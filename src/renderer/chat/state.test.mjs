import assert from "node:assert/strict";
import { test } from "node:test";
import {
  acceptRun,
  applyUpdate,
  emptyChat,
  setApprovalResolving,
  syncHistory,
} from "./state.ts";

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
    tool_name: "find_files",
    intent: "查看工作区文件",
  });
  assert.equal(chat.run.toolName, "find_files");
  assert.equal(chat.run.toolIntent, "查看工作区文件");
  assert.deepEqual(chat.toolIntents, { "call-1": "查看工作区文件" });

  chat = update(chat, 3, "run-1", "tool_execution_end", {
    tool_call_id: "call-1",
    tool_name: "find_files",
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
    tool_name: "read",
  });
  assert.equal(chat.run.retryStatus, undefined);
  assert.equal(chat.run.toolCallId, "call-1");

  // Stopping state is preserved alongside retryStatus and both clear on outcome.
  chat = update(chat, 16, "run-1", "tool_execution_end", {
    tool_call_id: "call-1",
    tool_name: "read",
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
