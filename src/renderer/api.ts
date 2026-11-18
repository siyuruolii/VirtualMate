export interface Role {
  id: string;
  name: string;
  soul: string;
}
type TextContent = { type: "text"; text: string };
type ToolCallContent = {
  type: "tool_call";
  tool_call_id: string;
  name: string;
  arguments: Record<string, unknown>;
};
export type Content = TextContent | ToolCallContent;
export type Message =
  | { message_id: string; role: "user"; content: TextContent[] }
  | {
      message_id: string;
      role: "assistant";
      content: (TextContent | ToolCallContent)[];
      model: string | null;
      usage: { input_tokens: number; output_tokens: number } | null;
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
    };

export interface MessageEntry {
  entry_id: string;
  conversation_id: string;
  position: number;
  created_at: string;
  message: Message;
}
export interface RoleMemory {
  id: string;
  role_id: string;
  text: string;
}

type AgentEvent = { run_id: string } & (
  | { type: "run_started" }
  | { type: "message_started"; message_id: string }
  | { type: "message_updated"; message_id: string; delta: Content }
  | {
      type: "message_ended";
      message_id: string;
      message: Extract<Message, { role: "assistant" }>;
    }
  | {
      type: "run_ended";
      status: "ok" | "error" | "cancelled";
      error: string | null;
      warning: string | null;
    }
);

export interface ChatUpdate {
  role_id: string;
  sequence: number;
  event: AgentEvent;
  entry: MessageEntry | null;
  recovery: "continue" | "retry" | null;
}

declare global {
  interface Window {
    virtualmate: {
      call: (
        method: string,
        params?: Record<string, string>,
      ) => Promise<unknown>;
      onChatUpdate: (listener: (update: ChatUpdate) => void) => () => void;
      onBackendFailure: (listener: (message: string) => void) => () => void;
    };
  }
}

// Only this transport boundary converts responses to the protocol's documented shapes.
export const api = {
  deleteMemory: (role_id: string, memory_id: string) =>
    window.virtualmate.call("memories.delete", {
      role_id,
      memory_id,
    }) as Promise<null>,
  updateMemory: (role_id: string, memory_id: string, text: string) =>
    window.virtualmate.call("memories.update", {
      role_id,
      memory_id,
      text,
    }) as Promise<RoleMemory>,
  memories: (role_id: string) =>
    window.virtualmate.call("memories.list", { role_id }) as Promise<
      RoleMemory[]
    >,
  addMemory: (role_id: string, text: string) =>
    window.virtualmate.call("memories.add", {
      role_id,
      text,
    }) as Promise<RoleMemory>,
  roles: () => window.virtualmate.call("roles.list") as Promise<Role[]>,
  createRole: (name: string, soul: string) =>
    window.virtualmate.call("roles.create", { name, soul }) as Promise<Role>,
  history: (role_id: string) =>
    window.virtualmate.call("chat.history", { role_id }) as Promise<{
      entries: MessageEntry[];
      recovery: ChatUpdate["recovery"];
    }>,
  send: (role_id: string, text: string) =>
    window.virtualmate.call("chat.send", { role_id, text }) as Promise<string>,
  recover: (role_id: string, action: "continue" | "retry") =>
    window.virtualmate.call(`chat.${action}`, { role_id }) as Promise<string>,
  stop: (run_id: string) =>
    window.virtualmate.call("chat.stop", { run_id }) as Promise<null>,
};
