import { useEffect, useRef, useState } from "react";
import type { BackgroundTaskView, TaskStatus } from "../api";
import { isTaskActive } from "./state";

const KIND_LABELS: Record<string, string> = {
  bash: "后台命令",
  subagent: "后台子代理",
};

const STATUS_META: Record<
  TaskStatus,
  {
    label: string;
    tone: "running" | "succeeded" | "failed" | "warning" | "muted";
  }
> = {
  pending: { label: "运行中", tone: "running" },
  running: { label: "运行中", tone: "running" },
  succeeded: { label: "已完成", tone: "succeeded" },
  failed: { label: "失败", tone: "failed" },
  timed_out: { label: "已超时", tone: "warning" },
  cancelled: { label: "已停止", tone: "muted" },
  interrupted: { label: "已中断", tone: "warning" },
};

function computeElapsedMs(task: BackgroundTaskView, nowMs: number): number {
  const startMs = Date.parse(task.started_at ?? task.created_at);
  if (!Number.isFinite(startMs)) return 0;
  const endMs = isTaskActive(task.status)
    ? nowMs
    : Date.parse(task.ended_at ?? task.updated_at);
  if (!Number.isFinite(endMs)) return 0;
  return Math.max(0, endMs - startMs);
}

function formatElapsedDuration(ms: number): string {
  const totalSeconds = Math.floor(ms / 1000);
  if (totalSeconds < 60) return `${totalSeconds}s`;
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  if (minutes < 60) {
    return `${minutes}m ${String(seconds).padStart(2, "0")}s`;
  }
  const hours = Math.floor(minutes / 60);
  const remMinutes = minutes % 60;
  return `${hours}h ${String(remMinutes).padStart(2, "0")}m ${String(seconds).padStart(2, "0")}s`;
}

export function BackgroundTasksBar({
  roleId,
  tasks,
  onGetTask,
  onStopTask,
  onDismissTask,
}: {
  roleId: string;
  tasks: BackgroundTaskView[];
  onGetTask: (taskId: string) => Promise<BackgroundTaskView | null>;
  onStopTask: (taskId: string) => Promise<void>;
  onDismissTask: (taskId: string) => void;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [expandedTaskId, setExpandedTaskId] = useState<string | null>(null);
  const [loadingTaskId, setLoadingTaskId] = useState<string | null>(null);
  const [stoppingTaskIds, setStoppingTaskIds] = useState<
    Record<string, boolean>
  >({});
  const [drawerError, setDrawerError] = useState("");
  const onGetTaskRef = useRef(onGetTask);
  onGetTaskRef.current = onGetTask;

  const hasRunningTask = tasks.some((task) => isTaskActive(task.status));
  const expandedTask = expandedTaskId
    ? (tasks.find((task) => task.id === expandedTaskId) ?? null)
    : null;
  const expandedIsRunning = expandedTask
    ? isTaskActive(expandedTask.status)
    : false;

  useEffect(() => {
    if (!hasRunningTask) return;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => window.clearInterval(timer);
  }, [hasRunningTask]);

  useEffect(() => {
    if (expandedTaskId && !expandedTask) {
      setExpandedTaskId(null);
      setDrawerError("");
    }
  }, [expandedTaskId, expandedTask]);

  useEffect(() => {
    if (!expandedTaskId || !expandedIsRunning) return;
    let cancelled = false;
    let inFlight = false;
    const timer = window.setInterval(() => {
      if (cancelled || inFlight) return;
      inFlight = true;
      void onGetTaskRef
        .current(expandedTaskId)
        .catch(() => {})
        .finally(() => {
          inFlight = false;
        });
    }, 1000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [roleId, expandedTaskId, expandedIsRunning]);

  if (!tasks.length) return null;

  function handleToggleOutput(taskId: string) {
    if (expandedTaskId === taskId) {
      setExpandedTaskId(null);
      setDrawerError("");
      return;
    }
    setExpandedTaskId(taskId);
    setDrawerError("");
    setLoadingTaskId(taskId);
    void onGetTaskRef
      .current(taskId)
      .catch((failure: unknown) => {
        setDrawerError(
          failure instanceof Error ? failure.message : "读取任务输出失败。",
        );
      })
      .finally(() => {
        setLoadingTaskId((current) => (current === taskId ? null : current));
      });
  }

  async function handleStop(taskId: string) {
    setStoppingTaskIds((current) => ({ ...current, [taskId]: true }));
    try {
      await onStopTask(taskId);
    } finally {
      setStoppingTaskIds((current) => {
        if (!(taskId in current)) return current;
        const next = { ...current };
        delete next[taskId];
        return next;
      });
    }
  }

  return (
    <section
      className="background-tasks-bar"
      data-testid="background-tasks-bar"
      aria-label="后台任务"
    >
      <div className="bg-tasks-list">
        {tasks.map((task) => {
          const active = isTaskActive(task.status);
          const meta = STATUS_META[task.status];
          const kindLabel = KIND_LABELS[task.kind] ?? task.kind;
          const isExpanded = expandedTaskId === task.id;
          return (
            <div
              key={task.id}
              className="bg-task-item"
              data-testid="background-task-item"
              data-task-id={task.id}
              data-task-kind={task.kind}
              data-task-status={task.status}
            >
              <div className="bg-task-main">
                <span
                  className={`bg-task-badge tone-${meta.tone}`}
                  data-testid="background-task-status"
                >
                  {meta.label}
                </span>
                <span
                  className={`bg-task-kind kind-${task.kind}`}
                  data-testid="background-task-kind"
                >
                  {kindLabel}
                </span>
                <span className="bg-task-summary" title={task.summary}>
                  {task.summary}
                </span>
                <span
                  className="bg-task-elapsed"
                  data-testid="background-task-elapsed"
                >
                  {formatElapsedDuration(computeElapsedMs(task, nowMs))}
                </span>
              </div>
              <div className="bg-task-actions">
                <button
                  type="button"
                  className="quiet bg-task-action-btn"
                  data-testid="background-task-output-toggle"
                  aria-expanded={isExpanded}
                  onClick={() => handleToggleOutput(task.id)}
                >
                  {isExpanded ? "收起输出" : "查看输出"}
                </button>
                {active ? (
                  <button
                    type="button"
                    className="danger-outline bg-task-action-btn"
                    data-testid="background-task-stop"
                    disabled={Boolean(stoppingTaskIds[task.id])}
                    onClick={() => void handleStop(task.id)}
                  >
                    {stoppingTaskIds[task.id] ? "停止中…" : "停止"}
                  </button>
                ) : (
                  <button
                    type="button"
                    className="quiet bg-task-dismiss-btn"
                    data-testid="background-task-dismiss"
                    aria-label="关闭任务提示"
                    title="关闭"
                    onClick={() => {
                      if (expandedTaskId === task.id) {
                        setExpandedTaskId(null);
                        setDrawerError("");
                      }
                      onDismissTask(task.id);
                    }}
                  >
                    ×
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {expandedTask && (
        <div
          className="bg-task-drawer"
          data-testid="background-task-output-drawer"
          data-task-id={expandedTask.id}
        >
          <div className="bg-task-drawer-header">
            <span className="bg-task-drawer-title">
              输出详情 · {expandedTask.summary}
            </span>
            <span className="bg-task-drawer-meta">
              <span>{KIND_LABELS[expandedTask.kind] ?? expandedTask.kind}</span>
              {expandedTask.exit_code !== null && (
                <span>退出码：{expandedTask.exit_code}</span>
              )}
              {expandedTask.output_truncated && <span>仅显示尾部输出</span>}
            </span>
          </div>
          {drawerError && (
            <p className="bg-task-drawer-error" role="alert">
              {drawerError}
            </p>
          )}
          {expandedTask.error_message && (
            <p className="bg-task-drawer-error">{expandedTask.error_message}</p>
          )}
          <pre className="bg-task-output-pre">
            {expandedTask.output_tail ||
              (loadingTaskId === expandedTask.id
                ? "正在读取输出…"
                : "（暂无输出）")}
          </pre>
        </div>
      )}
    </section>
  );
}
