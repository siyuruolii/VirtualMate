export type CapabilityDomain =
  | "core"
  | "memory"
  | "workspace_read"
  | "workspace_write"
  | "web"
  | "host_command";

export interface GlobalCapabilitySettings {
  allowed_directories: string[];
  workspace_read_enabled: boolean;
  workspace_write_enabled: boolean;
  web_enabled: boolean;
  host_command_enabled: boolean;
  max_model_requests?: number | null;
}

export interface DesktopSettingsState {
  settings: GlobalCapabilitySettings;
  project_root_override: string | null;
}

export type ProviderPreset =
  "deepseek" | "openai" | "gemini" | "claude" | "qwen" | "custom";

export type ReasoningEffort = "off" | "low" | "medium" | "high";

export type ApiKeyChange = "keep" | "replace" | "clear";

export interface ModelProfileView {
  id: string;
  name: string;
  provider: ProviderPreset;
  base_url: string;
  model_id: string;
  context_window: number | null;
  supports_vision: boolean;
  supports_reasoning: boolean;
  has_api_key: boolean;
  api_key_hint: string | null;
}

export interface EnvModelFallbackView {
  active: boolean;
  has_api_key: boolean;
  model_id: string;
  base_url: string;
  vision_enabled: boolean;
}

export interface ModelsState {
  models: ModelProfileView[];
  active_chat_model_id: string | null;
  reasoning_effort: ReasoningEffort;
  vision_model_id: string | null;
  env_fallback: EnvModelFallbackView;
  encryption_available: boolean;
}

export type ModelCreateInput = {
  id?: string | null;
  name: string;
  provider: ProviderPreset;
  base_url: string;
  model_id: string;
  context_window?: number | null;
  supports_vision?: boolean;
  supports_reasoning?: boolean;
  api_key?: string | null;
};

export type ModelUpdateInput = {
  id: string;
  name: string;
  provider: ProviderPreset;
  base_url: string;
  model_id: string;
  context_window?: number | null;
  supports_vision?: boolean;
  supports_reasoning?: boolean;
  api_key_change?: ApiKeyChange;
  api_key?: string | null;
};

export type ModelSelectInput = {
  active_chat_model_id?: string | null;
  reasoning_effort?: ReasoningEffort;
  vision_model_id?: string | null;
};

export type ModelTestInput = {
  id?: string | null;
  base_url?: string | null;
  model_id?: string | null;
  api_key?: string | null;
  api_key_change?: ApiKeyChange;
  timeout_seconds?: number;
};

export interface ModelTestResult {
  ok: boolean;
  latency_ms: number;
  message: string;
}

export type RiskLevel = "L0" | "L1" | "L2" | "L3";
export type ToolSource = "builtin" | "external";
export type ApprovalDecision = "approved" | "rejected";
export type ApprovalOutcome = ApprovalDecision | "interrupted";

export interface ApprovalDetails {
  approval_id: string;
  tool_call_id: string;
  tool_name: string;
  domain: CapabilityDomain;
  risk_level: RiskLevel;
  source: ToolSource;
  summary: string;
  display: Record<string, unknown>;
  tainted: boolean;
  taint_warning: string | null;
  claimed_intent: string | null;
}

export interface Role {
  id: string;
  name: string;
  soul: string;
  summary: string | null;
  relationship: string | null;
  example_dialogue: string | null;
  avatar: string | null;
  workspace_dir: string | null;
  effective_workspace_dir: string;
  created_at: string;
  updated_at: string;
}

export type AvatarChange =
  { kind: "keep" } | { kind: "remove" } | { kind: "replace"; base64: string };

export type RoleCreateInput = {
  name: string;
  soul: string;
  summary?: string | null;
  relationship?: string | null;
  example_dialogue?: string | null;
  avatar_base64?: string | null;
  workspace_dir?: string | null;
};

export type RoleUpdateInput = {
  role_id: string;
  name: string;
  soul: string;
  summary?: string | null;
  relationship?: string | null;
  example_dialogue?: string | null;
  avatar?: AvatarChange;
  workspace_dir?: string | null;
};

export type TextContent = { type: "text"; text: string };
export type ImageMimeType =
  "image/png" | "image/jpeg" | "image/webp" | "image/gif";
export type ImageContent = {
  type: "image";
  filename: string;
  mime_type: ImageMimeType;
  width: number;
  height: number;
  label?: string;
};
export type UserContent = TextContent | ImageContent;
export interface ChatImageUpload {
  base64: string;
  label?: string;
}
type ToolCallContent = {
  type: "tool_call";
  tool_call_id: string;
  name: string;
  arguments: Record<string, unknown>;
};
export type Content = TextContent | ImageContent | ToolCallContent;
export type Message =
  | { message_id: string; role: "user"; content: UserContent[] }
  | {
      message_id: string;
      role: "assistant";
      content: (TextContent | ToolCallContent)[];
      model: string | null;
      usage: {
        input_tokens: number;
        output_tokens: number;
        cached_tokens?: number | null;
      } | null;
      finish_reason:
        | "stop"
        | "length"
        | "tool_calls"
        | "content_filter"
        | "error"
        | "interrupted";
    }
  | {
      message_id: string;
      role: "tool";
      content: TextContent[];
      tool_call_id: string;
      name: string;
      is_error: boolean;
      metadata: Record<string, unknown>;
    };

export interface MessageEntry {
  entry_id: string;
  conversation_id: string;
  position: number;
  created_at: string;
  message: Message;
}

export type MemoryCategory =
  "preference" | "profile" | "relationship" | "project" | "note";

export type MemoryStatus = "active" | "archived";

export interface RoleMemory {
  id: string;
  role_id: string;
  category: MemoryCategory;
  text: string;
  keywords: string[];
  status: MemoryStatus;
  pinned: boolean;
  superseded_by: string | null;
  source_entry_id: string | null;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
  last_recalled_at: string | null;
}

export interface MemoryMaintenanceState {
  last_consolidated_at: string | null;
  writes_since_consolidation: number;
  active_count: number;
  should_recommend_consolidation: boolean;
}

export interface MemoryConsolidationOutcome {
  run_id: string;
  role_id: string;
  status: "ok" | "cancelled" | "error";
  merged_source_count: number;
  created_count: number;
  archived_count: number;
  circuit_breaker_tripped: boolean;
  message: string | null;
}

export type MemoryListOptions = {
  status?: MemoryStatus | "all";
  category?: MemoryCategory | null;
  query?: string | null;
};

export type MemoryAddInput = {
  text: string;
  category?: MemoryCategory;
  keywords?: string[];
  pinned?: boolean;
  expires_at?: string | null;
  ttl_days?: number | null;
};

export type MemoryUpdateInput = {
  text: string;
  category?: MemoryCategory;
  keywords?: string[];
  pinned?: boolean;
  expires_at?: string | null;
  ttl_days?: number | null;
};

export type ProviderErrorKind =
  | "config_error"
  | "auth_error"
  | "content_safety"
  | "not_found"
  | "bad_request"
  | "context_overflow"
  | "rate_limit"
  | "server_error"
  | "timeout"
  | "network_error"
  | "empty_response"
  | "provider_error";

export type AgentEvent = { run_id: string } & (
  | { type: "agent_start" }
  | { type: "turn_start"; round_number: number }
  | {
      type: "turn_end";
      round_number: number;
      status: "ok" | "error" | "cancelled";
      error_kind?: ProviderErrorKind | null;
      status_code?: number | null;
    }
  | {
      type: "model_retry";
      round_number: number;
      attempt: number;
      max_attempts: number;
      delay_seconds: number;
      error_kind: ProviderErrorKind;
      status_code?: number | null;
    }
  | {
      type: "compaction_start";
      trigger?: string;
      round_number?: number | null;
    }
  | {
      type: "compaction_end";
      trigger?: string;
      round_number?: number | null;
      status?: string;
      warning?: string | null;
    }
  | {
      type: "message_start";
      message_id: string;
      message: { role?: "tool" };
    }
  | {
      type: "message_update";
      message_id: string;
      assistantMessageEvent:
        | { type: "text_delta"; delta: string }
        | { type: "toolcall_end"; tool_call: ToolCallContent }
        | {
            type:
              | "text_start"
              | "text_end"
              | "toolcall_start"
              | "toolcall_delta"
              | "thinking_start"
              | "thinking_delta"
              | "thinking_end";
          };
    }
  | {
      type: "message_end";
      message_id: string;
      message: Extract<Message, { role: "assistant" | "tool" }>;
    }
  | {
      type: "tool_approval_requested";
      approval_id: string;
      tool_call_id: string;
      tool_name: string;
      domain: CapabilityDomain;
      risk_level: RiskLevel;
      source: ToolSource;
      summary: string;
      display: Record<string, unknown>;
      tainted: boolean;
      taint_warning: string | null;
      claimed_intent: string | null;
    }
  | {
      type: "tool_approval_resolved";
      approval_id: string;
      tool_call_id: string;
      tool_name: string;
      decision: ApprovalOutcome;
      reason: string | null;
    }
  | {
      type: "tool_execution_start";
      tool_call_id: string;
      tool_name: string;
      args?: Record<string, unknown>;
      intent?: string | null;
    }
  | {
      type: "tool_execution_update";
      tool_call_id: string;
      tool_name: string;
      partial_result: { content: TextContent[] };
    }
  | {
      type: "tool_execution_end";
      tool_call_id: string;
      tool_name: string;
      is_error: boolean;
    }
  | {
      type: "agent_end";
      status: "ok" | "error" | "cancelled";
      error: string | null;
    }
);

export type ModelRetryEvent = Extract<AgentEvent, { type: "model_retry" }>;

export type Recovery = "continue" | "retry" | null;

export interface ChatOutcome {
  run_id: string;
  status: "ok" | "error" | "cancelled";
  error: string | null;
  warning: string | null;
  recovery: Recovery;
}

export type TaskKind = string;
export type RecoveryPolicy = "ephemeral" | "resumable";
export type TaskStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "timed_out"
  | "interrupted";

export interface BackgroundTaskView {
  id: string;
  role_id: string;
  kind: TaskKind;
  recovery_policy: RecoveryPolicy;
  status: TaskStatus;
  summary: string;
  output_tail: string;
  output_truncated: boolean;
  exit_code: number | null;
  error_message: string | null;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  updated_at: string;
}

export type PendingInputMode = "steer" | "queue";

export interface PendingInputView {
  id: string;
  text: string;
  mode: PendingInputMode;
  created_at: string;
}

export interface PendingInputsState {
  items: PendingInputView[];
  paused: boolean;
}

export interface EnqueueInputResult {
  kind: "started" | "enqueued";
  run_id: string | null;
  item?: PendingInputView | null;
  pending_inputs: PendingInputsState;
}

export interface ChatUpdate {
  role_id: string;
  sequence: number;
  event: AgentEvent | null;
  entry: MessageEntry | null;
  outcome: ChatOutcome | null;
  memories_changed?: boolean;
  consolidation?: MemoryConsolidationOutcome | null;
  task?: BackgroundTaskView | null;
  pending_inputs?: PendingInputsState | null;
}

export interface ConversationPreview {
  role_id: string;
  preview_text: string | null;
  last_message_at: string | null;
}

export interface ContextStats {
  model_name: string | null;
  context_window_tokens: number;
  compaction_trigger_tokens: number;
  compaction_count: number;
  last_compaction_position: number | null;
  active_estimated_tokens: number;
}

export interface ChatHistoryResponse {
  entries: MessageEntry[];
  recovery: Recovery;
  pending_approval: ApprovalDetails | null;
  active_run_id: string | null;
  context_stats?: ContextStats | null;
  background_tasks?: BackgroundTaskView[];
  pending_inputs?: PendingInputsState;
}

declare global {
  interface Window {
    virtualmate: {
      call: (
        method: string,
        params?: Record<string, unknown>,
      ) => Promise<unknown>;
      onChatUpdate: (listener: (update: ChatUpdate) => void) => () => void;
      onBackendFailure: (listener: (message: string) => void) => () => void;
      pickDirectory?: () => Promise<string | null>;
    };
  }
}

// Only this transport boundary converts responses to the protocol's documented shapes.
export function attachmentUrl(filename: string): string {
  return `virtualmate-attachment://file/${filename}`;
}

export const api = {
  deleteMemory: (role_id: string, memory_id: string) =>
    window.virtualmate.call("memories.delete", {
      role_id,
      memory_id,
    }) as Promise<null>,
  updateMemory: (
    role_id: string,
    memory_id: string,
    input: string | MemoryUpdateInput,
  ) => {
    const payload = typeof input === "string" ? { text: input } : input;
    return window.virtualmate.call("memories.update", {
      role_id,
      memory_id,
      ...payload,
    }) as Promise<RoleMemory>;
  },
  memories: (role_id: string, options: MemoryListOptions = {}) => {
    const params: Record<string, unknown> = { role_id };
    if (options.status !== undefined) params.status = options.status;
    if (options.category !== undefined) params.category = options.category;
    if (options.query !== undefined) params.query = options.query;
    return window.virtualmate.call("memories.list", params) as Promise<
      RoleMemory[]
    >;
  },
  memoryMaintenance: (role_id: string) =>
    window.virtualmate.call("memories.maintenance", {
      role_id,
    }) as Promise<MemoryMaintenanceState>,
  addMemory: (role_id: string, input: string | MemoryAddInput) => {
    const payload = typeof input === "string" ? { text: input } : input;
    return window.virtualmate.call("memories.add", {
      role_id,
      ...payload,
    }) as Promise<RoleMemory>;
  },
  setMemoryPinned: (role_id: string, memory_id: string, pinned: boolean) =>
    window.virtualmate.call("memories.set_pinned", {
      role_id,
      memory_id,
      pinned,
    }) as Promise<RoleMemory>,
  archiveMemory: (role_id: string, memory_id: string) =>
    window.virtualmate.call("memories.archive", {
      role_id,
      memory_id,
    }) as Promise<RoleMemory>,
  restoreMemory: (role_id: string, memory_id: string) =>
    window.virtualmate.call("memories.restore", {
      role_id,
      memory_id,
    }) as Promise<RoleMemory>,
  consolidateMemories: (role_id: string) =>
    window.virtualmate.call("memories.consolidate", {
      role_id,
    }) as Promise<string>,
  cancelConsolidation: (run_id: string) =>
    window.virtualmate.call("memories.consolidate_cancel", {
      run_id,
    }) as Promise<null>,
  roles: () => window.virtualmate.call("roles.list") as Promise<Role[]>,
  getRole: (role_id: string) =>
    window.virtualmate.call("roles.get", { role_id }) as Promise<Role>,
  createRole: (input: RoleCreateInput) =>
    window.virtualmate.call("roles.create", { ...input }) as Promise<Role>,
  updateRole: (input: RoleUpdateInput) =>
    window.virtualmate.call("roles.update", { ...input }) as Promise<Role>,
  deleteRole: (role_id: string) =>
    window.virtualmate.call("roles.delete", { role_id }) as Promise<null>,
  history: (role_id: string) =>
    window.virtualmate.call("chat.history", {
      role_id,
    }) as Promise<ChatHistoryResponse>,
  chatPreviews: () =>
    window.virtualmate.call("chat.previews") as Promise<
      Record<string, ConversationPreview>
    >,
  send: (role_id: string, text: string, images?: ChatImageUpload[]) =>
    window.virtualmate.call("chat.send", {
      role_id,
      text,
      ...(images && images.length > 0 ? { images } : {}),
    }) as Promise<string>,
  enqueueInput: (
    role_id: string,
    text: string,
    mode: PendingInputMode = "queue",
  ) =>
    window.virtualmate.call("chat.enqueue", {
      role_id,
      text,
      mode,
    }) as Promise<EnqueueInputResult>,
  updatePendingInput: (
    role_id: string,
    input_id: string,
    patch: { text?: string; mode?: PendingInputMode },
  ) =>
    window.virtualmate.call("chat.pending_update", {
      role_id,
      input_id,
      ...patch,
    }) as Promise<PendingInputsState>,
  removePendingInput: (role_id: string, input_id?: string | null) =>
    window.virtualmate.call("chat.pending_remove", {
      role_id,
      input_id: input_id ?? null,
    }) as Promise<PendingInputsState>,
  resumePendingInputs: (role_id: string) =>
    window.virtualmate.call("chat.pending_resume", {
      role_id,
    }) as Promise<EnqueueInputResult>,
  recover: (role_id: string, action: "continue" | "retry") =>
    window.virtualmate.call(`chat.${action}`, { role_id }) as Promise<string>,
  stop: (run_id: string) =>
    window.virtualmate.call("chat.stop", { run_id }) as Promise<null>,
  resolveApproval: (input: {
    role_id: string;
    run_id: string;
    approval_id: string;
    decision: ApprovalDecision;
    reason?: string | null;
  }) =>
    window.virtualmate.call("chat.resolve_approval", {
      ...input,
    }) as Promise<null>,
  pendingApprovals: () =>
    window.virtualmate.call("chat.pending_approvals") as Promise<
      Record<string, ApprovalDetails>
    >,
  listTasks: (role_id: string) =>
    window.virtualmate.call("tasks.list", { role_id }) as Promise<
      BackgroundTaskView[]
    >,
  getTask: (role_id: string, task_id: string) =>
    window.virtualmate.call("tasks.get", {
      role_id,
      task_id,
    }) as Promise<BackgroundTaskView | null>,
  stopTask: (role_id: string, task_id: string) =>
    window.virtualmate.call("tasks.stop", {
      role_id,
      task_id,
    }) as Promise<BackgroundTaskView | null>,
  getSettings: () =>
    window.virtualmate.call("settings.get") as Promise<DesktopSettingsState>,
  updateSettings: (settings: GlobalCapabilitySettings) =>
    window.virtualmate.call("settings.update", {
      ...settings,
    }) as Promise<DesktopSettingsState>,
  modelsState: () =>
    window.virtualmate.call("models.state") as Promise<ModelsState>,
  createModel: (input: ModelCreateInput) =>
    window.virtualmate.call("models.create", {
      ...input,
    }) as Promise<ModelsState>,
  updateModel: (input: ModelUpdateInput) =>
    window.virtualmate.call("models.update", {
      ...input,
    }) as Promise<ModelsState>,
  deleteModel: (id: string) =>
    window.virtualmate.call("models.delete", { id }) as Promise<ModelsState>,
  selectModel: (input: ModelSelectInput) =>
    window.virtualmate.call("models.select", {
      ...input,
    }) as Promise<ModelsState>,
  testModel: (input: ModelTestInput) =>
    window.virtualmate.call("models.test", {
      ...input,
    }) as Promise<ModelTestResult>,
};
