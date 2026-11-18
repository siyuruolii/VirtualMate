export interface Role {
  id: string;
  name: string;
  instructions: string;
}
export interface Conversation {
  id: string;
  role_id: string;
  created_at: string;
  title: string;
}
export interface Message {
  id: string;
  role: "user" | "assistant";
  text: string;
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
  createRole: (name: string, instructions: string) =>
    window.virtualmate.call("roles.create", {
      name,
      instructions,
    }) as Promise<Role>,
  conversations: (role_id: string) =>
    window.virtualmate.call("conversations.list", { role_id }) as Promise<
      Conversation[]
    >,
  createConversation: (role_id: string) =>
    window.virtualmate.call("conversations.create", {
      role_id,
    }) as Promise<Conversation>,
  messages: (conversation_id: string) =>
    window.virtualmate.call("messages.list", { conversation_id }) as Promise<
      Message[]
    >,
  send: (conversation_id: string, text: string) =>
    window.virtualmate.call("chat.send", { conversation_id, text }) as Promise<{
      reply: Message;
      warning: string | null;
    }>,
};
