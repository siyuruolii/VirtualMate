import { useEffect, useState } from "react";
import { api, type Role, type RoleMemory } from "./api";
import { ChatPanel } from "./chat/ChatPanel";
import {
  acceptRun,
  applyUpdate,
  emptyChat,
  mergeEntries,
  type ChatState,
} from "./chat/state";
import { MemoryPanel } from "./role-memory/MemoryPanel";
import { RoleForm } from "./roles/RoleForm";

export function App() {
  const [roles, setRoles] = useState<Role[]>([]);
  const [role, setRole] = useState<Role>();
  const [chats, setChats] = useState<Record<string, ChatState>>({});
  const [creating, setCreating] = useState(false);
  const [showMemories, setShowMemories] = useState(false);
  const [memories, setMemories] = useState<RoleMemory[]>([]);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  async function selectRole(selected: Role) {
    const history = await api.history(selected.id);
    setRole(selected);
    setChats((current) => {
      const chat = current[selected.id] ?? emptyChat;
      return {
        ...current,
        [selected.id]: {
          ...chat,
          entries: mergeEntries(chat.entries, history.entries),
          recovery: chat.lastRunId ? chat.recovery : history.recovery,
        },
      };
    });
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
    const unsubscribe = window.virtualmate.onChatUpdate((update) => {
      setChats((current) => ({
        ...current,
        [update.role_id]: applyUpdate(
          current[update.role_id] ?? emptyChat,
          update,
        ),
      }));
    });
    const unsubscribeFailure = window.virtualmate.onBackendFailure(
      (message) => {
        setError(message);
        setChats((current) =>
          Object.fromEntries(
            Object.entries(current).map(([id, chat]) => [
              id,
              {
                entries: chat.entries,
                lastRunId: chat.lastRunId,
                lastSequence: chat.lastSequence,
              },
            ]),
          ),
        );
      },
    );
    void perform(async () => {
      const items = await api.roles();
      setRoles(items);
      if (items[0]) await selectRole(items[0]);
    });
    return () => {
      unsubscribe();
      unsubscribeFailure();
    };
  }, []);

  const chat = (role && chats[role.id]) || emptyChat;
  const notice = error || (!creating && !showMemories ? chat.notice : "");

  function recordAcceptedRun(roleId: string, runId: string) {
    setChats((current) => ({
      ...current,
      [roleId]: acceptRun(current[roleId] ?? emptyChat, runId),
    }));
  }

  function setStopping(roleId: string, runId: string, stopping: boolean) {
    setChats((current) => {
      const selected = current[roleId];
      if (selected?.run?.id !== runId) return current;
      return {
        ...current,
        [roleId]: { ...selected, run: { ...selected.run, stopping } },
      };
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
                ? "写下角色的灵魂设定"
                : role?.soul || "为日常留一个可以说话的地方"}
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
            </div>
          )}
        </header>
        {notice && (
          <div className="error" role="alert">
            {notice}
          </div>
        )}
        {creating ? (
          <RoleForm
            busy={busy}
            onCancel={() => setCreating(false)}
            onSave={async (name, soul) => {
              await perform(async () => {
                const created = await api.createRole(name, soul);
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
            key={role.id}
            role={role}
            chat={chat}
            busy={busy}
            onSend={(text) =>
              perform(async () => {
                recordAcceptedRun(role.id, await api.send(role.id, text));
              })
            }
            onRecover={(action) =>
              void perform(async () => {
                recordAcceptedRun(role.id, await api.recover(role.id, action));
              })
            }
            onStop={(id) => {
              setStopping(role.id, id, true);
              void perform(async () => {
                await api.stop(id);
              }).then((success) => {
                if (!success) setStopping(role.id, id, false);
              });
            }}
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
