import { useEffect, useState } from "react";
import {
  api,
  type Conversation,
  type Message,
  type Role,
  type RoleMemory,
} from "./api";
import { ChatPanel } from "./chat/ChatPanel";
import { MemoryPanel } from "./role-memory/MemoryPanel";
import { RoleForm } from "./roles/RoleForm";

export function App() {
  const [roles, setRoles] = useState<Role[]>([]);
  const [role, setRole] = useState<Role>();
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [conversation, setConversation] = useState<Conversation>();
  const [messages, setMessages] = useState<Message[]>([]);
  const [creating, setCreating] = useState(false);
  const [showMemories, setShowMemories] = useState(false);
  const [memories, setMemories] = useState<RoleMemory[]>([]);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  async function selectRole(selected: Role) {
    const items = await api.conversations(selected.id);
    const history = items[0] ? await api.messages(items[0].id) : [];
    setRole(selected);
    setConversations(items);
    setConversation(items[0]);
    setMessages(history);
    setCreating(false);
    setShowMemories(false);
    setMemories([]);
  }
  async function perform(action: () => Promise<void>): Promise<boolean> {
    setBusy(true);
    setError("");
    try {
      await action();
      return true;
    } catch (failure) {
      setError(
        failure instanceof Error
          ? failure.message.replace(
              /^Error invoking remote method '[^']+': Error: /,
              "",
            )
          : "操作失败，请重试。",
      );
      return false;
    } finally {
      setBusy(false);
    }
  }
  useEffect(() => {
    void perform(async () => {
      const items = await api.roles();
      setRoles(items);
      if (items[0]) await selectRole(items[0]);
    });
  }, []);

  async function send(text: string) {
    return perform(async () => {
      if (!role) return;
      const current = conversation || (await api.createConversation(role.id));
      const result = await api.send(current.id, text);
      setConversation(current);
      setMessages(await api.messages(current.id));
      setConversations(await api.conversations(role.id));
      if (result.warning) setError(result.warning);
    });
  }
  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark">✦</span>VirtualMate
        </div>
        <div className="sidebar-heading">
          <h2>我的角色</h2>
          <button
            className="icon-button"
            aria-label="创建角色"
            disabled={busy}
            onClick={() => {
              setCreating(true);
              setShowMemories(false);
              setError("");
            }}
          >
            +
          </button>
        </div>
        <nav aria-label="角色">
          {roles.map((item) => (
            <button
              className={`role-button ${role?.id === item.id ? "selected" : ""}`}
              key={item.id}
              disabled={busy}
              onClick={() => void perform(() => selectRole(item))}
            >
              <span className="avatar">{item.name.slice(0, 1)}</span>
              <span>{item.name}</span>
            </button>
          ))}
        </nav>
        {!roles.length && <p className="sidebar-empty">创建你的第一位伙伴</p>}
        {role && (
          <>
            <div className="sidebar-heading">
              <h2>对话</h2>
              <button
                className="icon-button"
                aria-label="新对话"
                disabled={busy}
                onClick={() => {
                  setConversation(undefined);
                  setMessages([]);
                  setCreating(false);
                  setShowMemories(false);
                  setError("");
                }}
              >
                +
              </button>
            </div>
            <nav aria-label="对话">
              {conversations.map((item) => (
                <button
                  className={`conversation-button ${conversation?.id === item.id ? "selected" : ""}`}
                  key={item.id}
                  disabled={busy}
                  onClick={() =>
                    void perform(async () => {
                      const items = await api.messages(item.id);
                      setConversation(item);
                      setMessages(items);
                      setCreating(false);
                      setShowMemories(false);
                    })
                  }
                >
                  {item.title}
                </button>
              ))}
            </nav>
          </>
        )}
        <div className="local-note">角色、聊天记录与记忆保存在本机</div>
      </aside>
      <main>
        <header>
          <div>
            <strong>
              {creating ? "创建角色" : role?.name || "欢迎来到 VirtualMate"}
            </strong>
            <p>
              {creating
                ? "写下角色的性格设定"
                : role?.instructions || "为日常留一个可以说话的地方"}
            </p>
          </div>
          {role && !creating && (
            <div className="form-actions">
              <button
                className="quiet"
                disabled={busy}
                onClick={() =>
                  void perform(async () => {
                    if (showMemories) setShowMemories(false);
                    else {
                      setMemories(await api.memories(role.id));
                      setShowMemories(true);
                    }
                  })
                }
              >
                {showMemories ? "返回聊天" : "角色记忆"}
              </button>
              <button
                className="quiet"
                disabled={busy}
                onClick={() => {
                  setConversation(undefined);
                  setMessages([]);
                  setShowMemories(false);
                }}
              >
                新对话
              </button>
            </div>
          )}
        </header>
        {error && (
          <div className="error" role="alert">
            {error}
          </div>
        )}
        {creating ? (
          <RoleForm
            busy={busy}
            onCancel={() => setCreating(false)}
            onSave={async (name, instructions) => {
              await perform(async () => {
                const created = await api.createRole(name, instructions);
                setRoles(await api.roles());
                await selectRole(created);
              });
            }}
          />
        ) : role && showMemories ? (
          <MemoryPanel
            key={role.id}
            role={role}
            memories={memories}
            busy={busy}
            onUpdate={(id, text) =>
              perform(async () => {
                await api.updateMemory(role.id, id, text);
                setMemories(await api.memories(role.id));
              })
            }
            onDelete={(id) =>
              perform(async () => {
                await api.deleteMemory(role.id, id);
                setMemories(await api.memories(role.id));
              })
            }
            onAdd={(text) =>
              perform(async () => {
                await api.addMemory(role.id, text);
                setMemories(await api.memories(role.id));
              })
            }
          />
        ) : role ? (
          <ChatPanel
            key={conversation?.id || `new-${role.id}`}
            role={role}
            messages={messages}
            busy={busy}
            onSend={send}
          />
        ) : (
          <section className="welcome">
            <div className="editor-symbol">✦</div>
            <h1>让陪伴，有自己的性格。</h1>
            <p>创建一个角色，从今天想说的话开始。</p>
            <button disabled={busy} onClick={() => setCreating(true)}>
              创建第一个角色
            </button>
          </section>
        )}
      </main>
    </div>
  );
}
