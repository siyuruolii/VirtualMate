import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import type {
  ApprovalDecision,
  ApprovalDetails,
  Content,
  ContextStats,
  ModelSelectInput,
  ModelsState,
  Role,
} from "../api";
import { RoleAvatar } from "../roles/RoleAvatar";
import { ContextUsageBar } from "./ContextUsageBar";
import { ModelPicker } from "./ModelPicker";
import type { ActiveRun, ChatState, RetryStatus } from "./state";
import { formatMessageDividerTime, shouldShowTimeDivider } from "./timeFormat";
import { computeChatUsageMetrics } from "./usage";

const DISPLAY_FIELD_LABELS: Record<string, string> = {
  command: "原始命令",
  cwd: "工作目录",
  timeout: "超时（秒）",
  path: "目标路径",
  url: "目标 URL",
};

function formatRetryStatus({
  attempt,
  maxAttempts,
  errorKind,
}: RetryStatus): string {
  let prefix: string;
  switch (errorKind) {
    case "rate_limit":
      prefix = "模型请求受限，正在重试";
      break;
    case "timeout":
      prefix = "模型响应超时，正在重试";
      break;
    case "network_error":
      prefix = "网络连接异常，正在重试";
      break;
    default:
      prefix = "模型服务暂时异常，正在重试";
      break;
  }
  return `${prefix}（第 ${attempt}/${maxAttempts} 次）…`;
}

function formatRunStatus(
  run: ActiveRun,
  pendingApproval?: ApprovalDetails,
): string {
  if (run.stopping) return "正在停止…";
  if (pendingApproval) return "等待人工审批…";
  if (run.retryStatus) return formatRetryStatus(run.retryStatus);
  if (run.compacting) return "正在整理早期对话…";
  if (run.toolCallId) {
    return (
      run.toolProgress?.map((block) => block.text).join("") ||
      (run.toolIntent ? `正在执行：${run.toolIntent}…` : "正在调用工具…")
    );
  }
  return "正在回复…";
}

function ContentBlocks({
  blocks,
  toolIntents,
}: {
  blocks: Content[];
  toolIntents?: Record<string, string>;
}) {
  return blocks.map((block, index) => {
    if (block.type === "text") {
      return <p key={index}>{block.text}</p>;
    }
    const intent = toolIntents?.[block.tool_call_id];
    return (
      <details key={index}>
        <summary>{intent ?? `调用工具 ${block.name}`}</summary>
        {intent && <small className="tool-name-note">工具：{block.name}</small>}
        <p>{JSON.stringify(block.arguments)}</p>
      </details>
    );
  });
}

function ApprovalCard({
  approval,
  disabled,
  onResolve,
}: {
  approval: ApprovalDetails;
  disabled: boolean;
  onResolve: (decision: ApprovalDecision, reason: string | null) => void;
}) {
  const [reason, setReason] = useState("");
  const displayEntries = Object.entries(approval.display);

  return (
    <section
      className="approval-card"
      aria-label="工具执行审批"
      data-approval-id={approval.approval_id}
    >
      <div className="approval-header">
        <strong>需要人工确认：{approval.tool_name}</strong>
        <span className="approval-meta">
          {approval.domain} · {approval.risk_level}
        </span>
      </div>

      {approval.summary && (
        <p className="approval-summary">{approval.summary}</p>
      )}

      {approval.tainted && (
        <div className="approval-taint-warning" role="status">
          <strong>污点安全警示：</strong>
          {approval.taint_warning ||
            "本轮已读取外部或工作区不可信内容，请仔细核对下方原始参数后再授权。"}
        </div>
      )}

      <div className="approval-raw-params">
        <div className="approval-section-label">
          原始高风险参数（唯一授权依据）
        </div>
        <dl className="approval-params-list">
          {displayEntries.map(([key, value]) => {
            const label = DISPLAY_FIELD_LABELS[key] ?? key;
            const formatted =
              typeof value === "string" ? value : JSON.stringify(value);
            return (
              <div key={key} className="approval-param-row">
                <dt>{label}</dt>
                <dd>
                  {key === "command" ? (
                    <pre className="approval-code">{formatted}</pre>
                  ) : (
                    <code className="approval-code-inline">{formatted}</code>
                  )}
                </dd>
              </div>
            );
          })}
        </dl>
      </div>

      {approval.claimed_intent && (
        <p className="approval-claimed-intent">
          <span>模型声明的意图（仅供参考）：</span>
          <span>{approval.claimed_intent}</span>
        </p>
      )}

      {approval.domain === "host_command" && (
        <p className="field-hint">
          批准后将以当前本机系统账号权限执行该命令；若不确定请拒绝或停止。
        </p>
      )}

      <div className="approval-reason">
        <label htmlFor={`approval-reason-${approval.approval_id}`}>
          拒绝理由（可选）
        </label>
        <input
          id={`approval-reason-${approval.approval_id}`}
          type="text"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="可选：说明拒绝原因，模型将据此调整方案"
          disabled={disabled}
        />
      </div>

      <div className="approval-actions">
        <button
          type="button"
          className="danger"
          disabled={disabled}
          onClick={() => onResolve("rejected", reason.trim() || null)}
        >
          拒绝
        </button>
        <button
          type="button"
          disabled={disabled}
          onClick={() => onResolve("approved", null)}
        >
          批准本次
        </button>
      </div>
    </section>
  );
}

export function ChatPanel({
  role,
  chat,
  contextStats,
  modelsState,
  modelUpdating = false,
  busy,
  onSend,
  onStop,
  onRecover,
  onResolveApproval,
  onSelectModels,
  onManageModels,
}: {
  role: Role;
  chat: ChatState;
  contextStats?: ContextStats | null;
  modelsState: ModelsState | null;
  modelUpdating?: boolean;
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
  onStop: (id: string) => void;
  onRecover: (action: "continue" | "retry") => void;
  onResolveApproval: (
    runId: string,
    approvalId: string,
    decision: ApprovalDecision,
    reason?: string | null,
  ) => Promise<void>;
  onSelectModels: (input: ModelSelectInput) => Promise<void>;
  onManageModels: () => void;
}) {
  const [draft, setDraft] = useState("");
  const end = useRef<HTMLDivElement>(null);
  const { entries, run, toolIntents } = chat;
  const recovery = chat.recovery;
  const blocked = busy || !!run;
  const pendingApproval = run?.pendingApproval;

  const usageMetrics = useMemo(
    () => computeChatUsageMetrics(entries, contextStats),
    [entries, contextStats],
  );

  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [entries, run, pendingApproval]);

  async function submitDraft() {
    if (!draft.trim() || blocked) return;
    if (await onSend(draft)) setDraft("");
  }

  async function send(event: FormEvent) {
    event.preventDefault();
    await submitDraft();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (
      event.key === "Enter" &&
      !event.shiftKey &&
      !event.nativeEvent.isComposing &&
      event.keyCode !== 229
    ) {
      event.preventDefault();
      void submitDraft();
    }
  }

  let prevVisibleIso: string | null = null;

  return (
    <>
      <div className="messages" aria-live="polite" aria-busy={blocked}>
        {!entries.length && !run && (
          <div className="chat-empty">
            <RoleAvatar role={role} size="lg" />
            <h1>和{role.name}聊聊</h1>
            <p>从一句问候开始。</p>
          </div>
        )}
        {entries.map(({ entry_id, created_at, message }) => {
          const toolIntent =
            message.role === "tool"
              ? toolIntents?.[message.tool_call_id]
              : undefined;
          const showDivider =
            message.role !== "tool" &&
            shouldShowTimeDivider(prevVisibleIso, created_at);
          if (message.role !== "tool") {
            prevVisibleIso = created_at;
          }

          return (
            <div key={entry_id} className="message-group">
              {showDivider && (
                <div className="time-divider">
                  {formatMessageDividerTime(created_at)}
                </div>
              )}
              <article className={`message ${message.role}`}>
                {message.role === "tool" ? (
                  <details>
                    <summary>
                      {toolIntent ?? message.name} ·{" "}
                      {message.is_error ? "工具调用未完成" : "工具结果"}
                    </summary>
                    {toolIntent && (
                      <small className="tool-name-note">
                        工具：{message.name}
                      </small>
                    )}
                    <ContentBlocks
                      blocks={message.content}
                      toolIntents={toolIntents}
                    />
                  </details>
                ) : message.role === "user" ? (
                  <>
                    <div className="message-bubble">
                      <ContentBlocks
                        blocks={message.content}
                        toolIntents={toolIntents}
                      />
                    </div>
                    <span className="user-avatar" aria-hidden="true">
                      我
                    </span>
                  </>
                ) : (
                  <>
                    <RoleAvatar role={role} size="sm" />
                    <div className="message-content">
                      <div className="message-bubble">
                        <ContentBlocks
                          blocks={message.content}
                          toolIntents={toolIntents}
                        />
                        {message.finish_reason === "interrupted" && (
                          <small className="thinking interrupted-badge">
                            已中断
                          </small>
                        )}
                      </div>
                    </div>
                  </>
                )}
              </article>
            </div>
          );
        })}
        {!!run?.content.length && (
          <article className="message assistant" data-streaming="true">
            <RoleAvatar role={role} size="sm" />
            <div className="message-content">
              <div className="message-bubble">
                <ContentBlocks blocks={run.content} toolIntents={toolIntents} />
              </div>
            </div>
          </article>
        )}
        {run && pendingApproval && (
          <ApprovalCard
            key={pendingApproval.approval_id}
            approval={pendingApproval}
            disabled={busy || run.stopping || Boolean(run.resolvingApproval)}
            onResolve={(decision, reason) =>
              void onResolveApproval(
                run.id,
                pendingApproval.approval_id,
                decision,
                reason,
              )
            }
          />
        )}
        {run && (
          <p className="thinking" role="status">
            {formatRunStatus(run, pendingApproval)}
          </p>
        )}
        <div ref={end} />
      </div>
      <form className="composer" onSubmit={send}>
        <label className="sr-only" htmlFor="message">
          消息
        </label>
        <textarea
          id="message"
          aria-label="消息"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKeyDown}
          rows={3}
          placeholder={`和${role.name}说点什么…（Enter 发送，Shift+Enter 换行）`}
          disabled={blocked}
        />
        <div className="composer-toolbar">
          <div className="composer-tools">
            <ModelPicker
              modelsState={modelsState}
              disabled={blocked}
              updating={modelUpdating}
              onSelectModels={onSelectModels}
              onManageModels={onManageModels}
            />
            <ContextUsageBar metrics={usageMetrics} />
          </div>
          <div className="composer-actions">
            {run ? (
              <button
                type="button"
                disabled={run.stopping}
                onClick={() => onStop(run.id)}
              >
                停止
              </button>
            ) : (
              <>
                {recovery && (
                  <button
                    type="button"
                    className="quiet"
                    disabled={busy}
                    onClick={() => onRecover(recovery)}
                  >
                    {recovery === "continue" ? "继续" : "重试"}
                  </button>
                )}
                <button disabled={blocked || !draft.trim()} type="submit">
                  发送
                </button>
              </>
            )}
          </div>
        </div>
      </form>
    </>
  );
}
