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

declare global {
  interface Window {
    virtualmate: {
      call: (
        method: string,
        params?: Record<string, string>,
      ) => Promise<unknown>;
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
  messages: (role_id: string) =>
    window.virtualmate.call("messages.list", { role_id }) as Promise<
      MessageEntry[]
    >,
  send: (role_id: string, text: string) =>
    window.virtualmate.call("chat.send", { role_id, text }) as Promise<{
      reply: Extract<Message, { role: "assistant" }> | null;
      error: string | null;
      warning: string | null;
    }>,
};
