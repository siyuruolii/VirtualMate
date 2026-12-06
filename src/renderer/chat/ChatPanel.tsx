import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import {
  attachmentUrl,
  type ApprovalDecision,
  type ApprovalDetails,
  type BackgroundTaskView,
  type ChatImageUpload,
  type Content,
  type ContextStats,
  type ImageContent,
  type ImageMimeType,
  type ModelSelectInput,
  type ModelsState,
  type PendingInputMode,
  type Role,
} from "../api";
import { RoleAvatar } from "../roles/RoleAvatar";
import { BackgroundTasksBar } from "./BackgroundTasksBar";
import { ContextUsageBar } from "./ContextUsageBar";
import { PendingInputsBar } from "./PendingInputsBar";
import {
  ACCEPTED_IMAGE_MIME_TYPES,
  MAX_PENDING_IMAGES,
  planImageAdditions,
  resolveVisionCapability,
  type PendingImage,
} from "./imageHelpers";
import { ModelPicker } from "./ModelPicker";
import {
  getVisibleBackgroundTasks,
  type ActiveRun,
  type ChatState,
  type RetryStatus,
} from "./state";
import { formatMessageDividerTime, shouldShowTimeDivider } from "./timeFormat";
import { computeChatUsageMetrics } from "./usage";

const DISPLAY_FIELD_LABELS: Record<string, string> = {
  command: "原始命令",
  cwd: "工作目录",
  timeout: "超时（秒）",
  background: "后台运行",
  mode: "执行模式",
  path: "目标路径",
  url: "目标 URL",
  query: "搜索词",
  profile: "子代理配置",
  task: "子代理任务",
  workspace: "工作区目录",
  capabilities: "授予能力",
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

function readImageFile(
  file: File,
  mimeType: ImageMimeType,
  label: string,
): Promise<PendingImage> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result !== "string") {
        reject(new Error("读取图片文件失败，请重试。"));
        return;
      }
      const commaIndex = reader.result.indexOf(",");
      if (commaIndex === -1) {
        reject(new Error("图片数据无效，请重试。"));
        return;
      }
      const base64 = reader.result.slice(commaIndex + 1);
      const previewUrl = reader.result.startsWith("data:image/")
        ? reader.result
        : `data:${mimeType};base64,${base64}`;
      const id =
        typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
      resolve({
        id,
        label,
        mimeType,
        base64,
        previewUrl,
        sizeBytes: file.size,
      });
    };
    reader.onerror = () => {
      reject(new Error("读取图片文件失败，请重试。"));
    };
    reader.readAsDataURL(file);
  });
}

function ContentBlocks({
  blocks,
  toolIntents,
  onOpenImage,
}: {
  blocks: Content[];
  toolIntents?: Record<string, string>;
  onOpenImage?: (image: ImageContent) => void;
}) {
  const nodes: ReactNode[] = [];
  let imageBatch: ImageContent[] = [];

  function flushImages(keyPrefix: string) {
    if (!imageBatch.length) return;
    const batch = imageBatch;
    imageBatch = [];
    nodes.push(
      <div
        key={keyPrefix}
        className={`message-image-grid ${batch.length === 1 ? "single" : ""}`}
      >
        {batch.map((img, idx) => (
          <button
            key={`${img.filename}-${idx}`}
            type="button"
            className="message-image-thumb-btn"
            aria-label={`查看大图${img.label ? `：${img.label}` : ""}`}
            onClick={() => onOpenImage?.(img)}
          >
            <img
              data-testid="message-image-thumb"
              src={attachmentUrl(img.filename)}
              alt={img.label || "图片附件"}
              loading="lazy"
            />
          </button>
        ))}
      </div>,
    );
  }

  blocks.forEach((block, index) => {
    if (block.type === "image") {
      imageBatch.push(block);
      return;
    }
    flushImages(`img-batch-${index}`);
    if (block.type === "text") {
      nodes.push(<p key={index}>{block.text}</p>);
      return;
    }
    const intent = toolIntents?.[block.tool_call_id];
    nodes.push(
      <details key={index}>
        <summary>{intent ?? `调用工具 ${block.name}`}</summary>
        {intent && <small className="tool-name-note">工具：{block.name}</small>}
        <p>{JSON.stringify(block.arguments)}</p>
      </details>,
    );
  });
  flushImages("img-batch-end");

  return nodes;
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

      {(approval.tainted || approval.taint_warning) && (
        <div className="approval-taint-warning" role="status">
          <strong>
            {approval.tainted ? "污点安全警示：" : "安全风险提示："}
          </strong>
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
            const formatted = Array.isArray(value)
              ? value.map((item) => String(item)).join("\n")
              : value === null && key === "timeout"
                ? "默认（未设硬超时）"
                : typeof value === "string"
                  ? value
                  : JSON.stringify(value);
            return (
              <div key={key} className="approval-param-row">
                <dt>{label}</dt>
                <dd>
                  {key === "command" ||
                  key === "task" ||
                  key === "capabilities" ? (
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
          {approval.tool_name === "spawn"
            ? "批准后子代理将获预授权以当前本机系统账号权限同步执行命令（无需逐条确认）；若不确定请拒绝或停止。"
            : "批准后将以当前本机系统账号权限执行该命令；若不确定请拒绝或停止。"}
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
  pendingImages,
  busy,
  consolidating = false,
  enqueuing = false,
  onPendingImagesChange,
  onSend,
  onEnqueue,
  onUpdatePendingInput,
  onRemovePendingInput,
  onResumePendingInputs,
  onClearPendingInputs,
  onStop,
  onRecover,
  onResolveApproval,
  onSelectModels,
  onManageModels,
  onGetTask,
  onStopTask,
  onDismissTask,
}: {
  role: Role;
  chat: ChatState;
  contextStats?: ContextStats | null;
  modelsState: ModelsState | null;
  modelUpdating?: boolean;
  pendingImages: PendingImage[];
  busy: boolean;
  consolidating?: boolean;
  enqueuing?: boolean;
  onPendingImagesChange: (
    updater: (current: PendingImage[]) => PendingImage[],
  ) => void;
  onSend: (text: string, images: ChatImageUpload[]) => Promise<boolean>;
  onEnqueue: (text: string, mode: PendingInputMode) => Promise<boolean>;
  onUpdatePendingInput: (
    inputId: string,
    patch: { text?: string; mode?: PendingInputMode },
  ) => Promise<boolean>;
  onRemovePendingInput: (inputId: string) => Promise<boolean>;
  onResumePendingInputs: () => Promise<boolean>;
  onClearPendingInputs?: () => Promise<boolean>;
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
  onGetTask: (taskId: string) => Promise<BackgroundTaskView | null>;
  onStopTask: (taskId: string) => Promise<void>;
  onDismissTask: (taskId: string) => void;
}) {
  const [draft, setDraft] = useState("");
  const [imageError, setImageError] = useState("");
  const [dragActive, setDragActive] = useState(false);
  const [lightboxImage, setLightboxImage] = useState<ImageContent | null>(null);
  const end = useRef<HTMLDivElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const lightboxCloseRef = useRef<HTMLButtonElement>(null);
  const { entries, run, toolIntents, pendingInputs } = chat;
  const recovery = chat.recovery;
  const isRunning = Boolean(run);
  const isMidRunOrConsolidating = Boolean(run || consolidating);
  const attachmentsLocked = busy || isMidRunOrConsolidating;
  const pendingApproval = run?.pendingApproval;
  const visionStatus = useMemo(
    () => resolveVisionCapability(modelsState),
    [modelsState],
  );
  const hasPendingImages = pendingImages.length > 0;
  const visionMissing = hasPendingImages && !visionStatus.enabled;
  const canSubmit =
    !busy &&
    !isMidRunOrConsolidating &&
    (Boolean(draft.trim()) || hasPendingImages) &&
    !visionMissing;
  const canSubmitText = !busy && !enqueuing && Boolean(draft.trim());

  const usageMetrics = useMemo(
    () => computeChatUsageMetrics(entries, contextStats),
    [entries, contextStats],
  );
  const visibleBackgroundTasks = useMemo(
    () => getVisibleBackgroundTasks(chat),
    [chat],
  );

  useEffect(() => {
    end.current?.scrollIntoView({ block: "end" });
  }, [entries, run, pendingApproval]);

  useEffect(() => {
    if (!lightboxImage) return;
    lightboxCloseRef.current?.focus();
    function handleEscape(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape") {
        setLightboxImage(null);
      }
    }
    document.addEventListener("keydown", handleEscape);
    return () => {
      document.removeEventListener("keydown", handleEscape);
    };
  }, [lightboxImage]);

  async function addImageFiles(files: File[]) {
    if (!files.length || attachmentsLocked) return;
    const plan = planImageAdditions(
      pendingImages.length,
      files.map((file) => ({
        name: file.name,
        type: file.type,
        size: file.size,
      })),
    );
    setImageError(plan.error ?? "");
    if (!plan.accepted.length) return;
    try {
      const loaded = await Promise.all(
        plan.accepted.map((item) =>
          readImageFile(files[item.index], item.mimeType, item.label),
        ),
      );
      onPendingImagesChange((current) =>
        [...current, ...loaded].slice(0, MAX_PENDING_IMAGES),
      );
    } catch (failure) {
      setImageError(
        failure instanceof Error
          ? failure.message
          : "读取图片文件失败，请重试。",
      );
    }
  }

  function handleFileInputChange(event: ChangeEvent<HTMLInputElement>) {
    const selected = event.target.files ? Array.from(event.target.files) : [];
    event.target.value = "";
    if (selected.length > 0) {
      void addImageFiles(selected);
    }
  }

  function handlePaste(event: ClipboardEvent<HTMLTextAreaElement>) {
    const files: File[] = [];
    const items = event.clipboardData?.items;
    if (items) {
      for (const item of items) {
        if (item.kind === "file" && item.type.startsWith("image/")) {
          const file = item.getAsFile();
          if (file) files.push(file);
        }
      }
    } else if (event.clipboardData?.files?.length) {
      for (const file of event.clipboardData.files) {
        if (file.type.startsWith("image/")) files.push(file);
      }
    }
    if (files.length > 0) {
      event.preventDefault();
      if (attachmentsLocked) {
        if (isMidRunOrConsolidating) {
          setImageError("运行或记忆整理中暂不支持附带图片，请发送纯文本。");
        }
        return;
      }
      void addImageFiles(files);
    }
  }

  function hasDraggedFiles(dataTransfer: DataTransfer | null): boolean {
    if (!dataTransfer) return false;
    return Array.from(dataTransfer.types ?? []).includes("Files");
  }

  function handleDragOver(event: DragEvent<HTMLDivElement>) {
    if (busy || !hasDraggedFiles(event.dataTransfer)) return;
    event.preventDefault();
    if (isMidRunOrConsolidating) return;
    event.dataTransfer.dropEffect = "copy";
    if (!dragActive) {
      setDragActive(true);
    }
  }

  function handleDragLeave(event: DragEvent<HTMLDivElement>) {
    const related = event.relatedTarget as Node | null;
    if (!related || !event.currentTarget.contains(related)) {
      setDragActive(false);
    }
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    if (!hasDraggedFiles(event.dataTransfer)) return;
    event.preventDefault();
    setDragActive(false);
    if (attachmentsLocked) {
      if (isMidRunOrConsolidating) {
        setImageError("运行或记忆整理中暂不支持附带图片，请发送纯文本。");
      }
      return;
    }
    const dropped = Array.from(event.dataTransfer.files ?? []);
    if (dropped.length > 0) {
      void addImageFiles(dropped);
    }
  }

  function removePendingImage(id: string) {
    setImageError("");
    onPendingImagesChange((current) =>
      current.filter((item) => item.id !== id),
    );
  }

  async function submitDraft() {
    if (!canSubmit) return;
    const uploads: ChatImageUpload[] = pendingImages.map((item) => ({
      base64: item.base64,
      label: item.label,
    }));
    if (await onSend(draft, uploads)) {
      setDraft("");
      setImageError("");
      onPendingImagesChange(() => []);
    }
  }

  async function submitEnqueue(mode: PendingInputMode) {
    if (!canSubmitText) return;
    if (await onEnqueue(draft, mode)) {
      setDraft("");
      setImageError("");
    }
  }

  async function send(event: FormEvent) {
    event.preventDefault();
    if (isMidRunOrConsolidating) {
      await submitEnqueue("queue");
      return;
    }
    await submitDraft();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (
      event.key !== "Enter" ||
      event.nativeEvent.isComposing ||
      event.keyCode === 229
    ) {
      return;
    }
    if (event.shiftKey) {
      return;
    }
    if (isRunning) {
      if ((event.ctrlKey || event.metaKey) && !event.altKey) {
        event.preventDefault();
        void submitEnqueue("steer");
        return;
      }
      if (!event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        void submitEnqueue("queue");
      }
      return;
    }
    if (consolidating) {
      if (!event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        void submitEnqueue("queue");
      }
      return;
    }
    if (!event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      void submitDraft();
    }
  }

  const placeholder = isRunning
    ? "运行中：Enter 排队发送，Ctrl+Enter 转向纠偏（Shift+Enter 换行）"
    : consolidating
      ? "记忆整理中：可先输入并按 Enter 排队发送"
      : `和${role.name}说点什么…（Enter 发送，Shift+Enter 换行）`;

  let prevVisibleIso: string | null = null;

  return (
    <div
      className={`chat-pane ${dragActive && !attachmentsLocked ? "drag-active" : ""}`}
      onDragOver={handleDragOver}
      onDragLeave={handleDragLeave}
      onDrop={handleDrop}
    >
      <div
        className="messages"
        aria-live="polite"
        aria-busy={busy || isRunning}
      >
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
                        onOpenImage={setLightboxImage}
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
      {visibleBackgroundTasks.length > 0 && (
        <BackgroundTasksBar
          roleId={role.id}
          tasks={visibleBackgroundTasks}
          onGetTask={onGetTask}
          onStopTask={onStopTask}
          onDismissTask={onDismissTask}
        />
      )}
      {(pendingInputs?.items.length ?? 0) > 0 && (
        <PendingInputsBar
          roleId={role.id}
          pendingInputs={pendingInputs}
          isRunning={isRunning}
          consolidating={consolidating}
          busy={busy || enqueuing}
          onUpdateItem={onUpdatePendingInput}
          onRemoveItem={onRemovePendingInput}
          onResume={onResumePendingInputs}
          onClearAll={onClearPendingInputs}
        />
      )}
      <form className="composer" onSubmit={send}>
        <input
          ref={fileInputRef}
          type="file"
          accept={ACCEPTED_IMAGE_MIME_TYPES.join(",")}
          multiple
          className="sr-only"
          data-testid="attach-image-input"
          tabIndex={-1}
          aria-hidden="true"
          onChange={handleFileInputChange}
        />

        {hasPendingImages && (
          <div
            className="pending-images-strip"
            data-testid="pending-images-strip"
          >
            <div className="pending-images-list">
              {pendingImages.map((img) => (
                <div key={img.id} className="pending-image-item">
                  <img
                    src={img.previewUrl}
                    alt={img.label || "待发送图片"}
                    className="pending-image-thumb"
                  />
                  <button
                    type="button"
                    className="pending-image-remove"
                    aria-label={
                      img.label ? `移除图片 ${img.label}` : "移除图片"
                    }
                    data-testid={`remove-pending-image-${img.id}`}
                    disabled={attachmentsLocked}
                    onClick={() => removePendingImage(img.id)}
                  >
                    ×
                  </button>
                </div>
              ))}
            </div>
            <span
              className="pending-images-count"
              data-testid="pending-images-count"
            >
              {pendingImages.length}/{MAX_PENDING_IMAGES}
            </span>
          </div>
        )}

        {imageError && (
          <p
            className="composer-inline-error"
            role="alert"
            data-testid="image-upload-error"
          >
            {imageError}
          </p>
        )}

        {visionMissing && (
          <div
            className="composer-vision-warning"
            role="status"
            data-testid="vision-unsupported-banner"
          >
            <span>
              当前模型未开启视觉能力，且未选择识图模型；
              {visionStatus.hasVisionProfiles
                ? "请在左下角模型选择器中选择「识图模型」，或前往模型设置开启。"
                : "请前往「全局设置 → 模型」开启视觉支持，或移除图片后发送纯文本。"}
            </span>
            <button
              type="button"
              className="quiet"
              data-testid="vision-open-settings-btn"
              disabled={attachmentsLocked}
              onClick={onManageModels}
            >
              前往模型设置
            </button>
          </div>
        )}

        <label className="sr-only" htmlFor="message">
          消息
        </label>
        <textarea
          id="message"
          aria-label="消息"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          rows={3}
          placeholder={placeholder}
          disabled={busy}
        />
        <div className="composer-toolbar">
          <div className="composer-tools">
            <button
              type="button"
              className="attach-image-button"
              data-testid="attach-image-btn"
              aria-label="添加图片"
              title={
                isMidRunOrConsolidating
                  ? "运行或记忆整理中暂不支持附带图片"
                  : "添加图片（最多 4 张，支持 PNG/JPEG/WebP/GIF）"
              }
              disabled={
                attachmentsLocked || pendingImages.length >= MAX_PENDING_IMAGES
              }
              onClick={() => fileInputRef.current?.click()}
            >
              +
            </button>
            <ModelPicker
              modelsState={modelsState}
              disabled={attachmentsLocked}
              updating={modelUpdating}
              onSelectModels={onSelectModels}
              onManageModels={onManageModels}
            />
            <ContextUsageBar metrics={usageMetrics} />
          </div>
          <div className="composer-actions">
            {run ? (
              <>
                <button
                  type="button"
                  className="quiet"
                  data-testid="enqueue-steer-btn"
                  disabled={!canSubmitText}
                  title="当前工具完成后立即转向（Ctrl+Enter / Cmd+Enter）"
                  onClick={() => void submitEnqueue("steer")}
                >
                  转向
                </button>
                <button
                  type="button"
                  data-testid="enqueue-queue-btn"
                  disabled={!canSubmitText}
                  title="等待本轮结束后按顺序发送（Enter）"
                  onClick={() => void submitEnqueue("queue")}
                >
                  排队
                </button>
                <button
                  type="button"
                  disabled={run.stopping}
                  onClick={() => onStop(run.id)}
                >
                  停止
                </button>
              </>
            ) : consolidating ? (
              <button
                type="button"
                data-testid="enqueue-queue-btn"
                disabled={!canSubmitText}
                title="等待记忆整理结束后按顺序发送（Enter）"
                onClick={() => void submitEnqueue("queue")}
              >
                排队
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
                <button disabled={!canSubmit} type="submit">
                  发送
                </button>
              </>
            )}
          </div>
        </div>
      </form>

      {dragActive && !attachmentsLocked && (
        <div
          className="chat-drop-overlay"
          data-testid="chat-drop-overlay"
          aria-hidden="true"
        >
          <div className="chat-drop-overlay-card">
            松开即可添加图片（最多 {MAX_PENDING_IMAGES} 张）
          </div>
        </div>
      )}

      {lightboxImage && (
        <div
          className="image-lightbox-backdrop"
          data-testid="image-lightbox"
          role="dialog"
          aria-modal="true"
          aria-label={lightboxImage.label || "图片预览"}
          onClick={(e) => {
            if (e.target === e.currentTarget) {
              setLightboxImage(null);
            }
          }}
        >
          <div className="image-lightbox-panel">
            <button
              ref={lightboxCloseRef}
              type="button"
              className="image-lightbox-close"
              data-testid="image-lightbox-close"
              aria-label="关闭预览"
              onClick={() => setLightboxImage(null)}
            >
              ×
            </button>
            <img
              className="image-lightbox-img"
              src={attachmentUrl(lightboxImage.filename)}
              alt={lightboxImage.label || "图片预览"}
            />
            {lightboxImage.label && (
              <p className="image-lightbox-caption">{lightboxImage.label}</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
