import { useEffect, useRef, useState } from "react";
import { formatCompactTokens, type ChatUsageMetrics } from "./usage";

function getBarLevel(percent: number | null): "normal" | "warn" | "high" {
  if (percent === null) return "normal";
  if (percent >= 85) return "high";
  if (percent >= 60) return "warn";
  return "normal";
}

function formatNumber(n: number | null): string {
  if (n === null) return "—";
  return n.toLocaleString("en-US");
}

function formatPercent(p: number | null): string {
  if (p === null) return "—";
  return `${Math.round(p)}%`;
}

export function ContextUsageBar({ metrics }: { metrics: ChatUsageMetrics }) {
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    function handlePointerDown(event: MouseEvent) {
      if (
        containerRef.current &&
        !containerRef.current.contains(event.target as Node)
      ) {
        setOpen(false);
      }
    }
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        setOpen(false);
      }
    }
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [open]);

  const hasWindow = metrics.contextWindowTokens > 0;
  const usedStr = hasWindow
    ? formatCompactTokens(metrics.contextUsedTokens)
    : "—";
  const windowStr = hasWindow
    ? formatCompactTokens(metrics.contextWindowTokens)
    : "—";
  const pctStr = formatPercent(metrics.contextUsagePercent);
  const cacheStr = formatPercent(metrics.latestCacheHitRate);
  const inStr =
    metrics.latestInputTokens !== null
      ? formatCompactTokens(metrics.latestInputTokens)
      : "—";
  const outStr =
    metrics.latestOutputTokens !== null
      ? formatCompactTokens(metrics.latestOutputTokens)
      : "—";

  const level = getBarLevel(metrics.contextUsagePercent);
  const barWidth =
    metrics.contextUsagePercent !== null
      ? Math.min(100, Math.max(0, metrics.contextUsagePercent))
      : 0;
  const triggerPercent =
    hasWindow && metrics.compactionTriggerTokens > 0
      ? Math.min(
          100,
          Math.max(
            0,
            (metrics.compactionTriggerTokens / metrics.contextWindowTokens) *
              100,
          ),
        )
      : null;

  return (
    <div className="context-usage-wrap" ref={containerRef}>
      <button
        type="button"
        className={`context-usage-pill ${open ? "open" : ""}`}
        aria-label="上下文与 Token 用量"
        aria-expanded={open}
        aria-haspopup="dialog"
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className={`context-mini-bar level-${level}`} aria-hidden="true">
          <span
            className="context-mini-fill"
            style={{ width: `${barWidth}%` }}
          />
        </span>
        <span className="context-usage-text">
          上下文 {usedStr}/{windowStr} ({pctStr}) · 缓存 {cacheStr} · 本次 ↑
          {inStr} ↓{outStr}
        </span>
      </button>

      {open && (
        <div
          className="context-usage-popover"
          role="dialog"
          aria-label="上下文与 Token 详情"
        >
          <div className="usage-popover-section">
            <div className="usage-popover-heading">
              <span>上下文窗口占用</span>
              <span className="usage-source-badge">
                {metrics.contextSource === "measured" ? "实测" : "估算"}
              </span>
            </div>
            <div className={`usage-full-bar level-${level}`}>
              <div
                className="usage-full-fill"
                style={{ width: `${barWidth}%` }}
              />
              {triggerPercent !== null && (
                <div
                  className="usage-trigger-marker"
                  style={{ left: `${triggerPercent}%` }}
                  title={`压缩触发阈值：${formatNumber(metrics.compactionTriggerTokens)}`}
                />
              )}
            </div>
            <div className="usage-kv-grid">
              <div className="usage-kv">
                <span>当前占用</span>
                <strong>
                  {hasWindow
                    ? `${formatNumber(metrics.contextUsedTokens)} / ${formatNumber(metrics.contextWindowTokens)} (${pctStr})`
                    : `${formatNumber(metrics.contextUsedTokens)} / —`}
                </strong>
              </div>
              <div className="usage-kv">
                <span>压缩阈值</span>
                <strong>
                  {metrics.compactionTriggerTokens > 0
                    ? formatNumber(metrics.compactionTriggerTokens)
                    : "—"}
                </strong>
              </div>
              <div className="usage-kv">
                <span>已压缩次数</span>
                <strong>{metrics.compactionCount} 次</strong>
              </div>
            </div>
          </div>

          <div className="usage-popover-section">
            <div className="usage-popover-heading">
              <span>最近一次请求</span>
            </div>
            <div className="usage-kv-grid">
              <div className="usage-kv">
                <span>输入 Token</span>
                <strong>{formatNumber(metrics.latestInputTokens)}</strong>
              </div>
              <div className="usage-kv">
                <span>输出 Token</span>
                <strong>{formatNumber(metrics.latestOutputTokens)}</strong>
              </div>
              <div className="usage-kv">
                <span>缓存命中</span>
                <strong>
                  {metrics.latestCachedTokens !== null
                    ? `${formatNumber(metrics.latestCachedTokens)} (${formatPercent(metrics.latestCacheHitRate)})`
                    : "未上报"}
                </strong>
              </div>
            </div>
            {metrics.latestInputTokens !== null &&
              metrics.latestCachedTokens === null && (
                <p className="usage-note">当前模型未上报缓存命中详情</p>
              )}
          </div>

          <div className="usage-popover-section">
            <div className="usage-popover-heading">
              <span>本会话累计</span>
            </div>
            <div className="usage-kv-grid">
              <div className="usage-kv">
                <span>累计输入</span>
                <strong>
                  {metrics.hasUsage
                    ? formatNumber(metrics.totalInputTokens)
                    : "—"}
                </strong>
              </div>
              <div className="usage-kv">
                <span>累计输出</span>
                <strong>
                  {metrics.hasUsage
                    ? formatNumber(metrics.totalOutputTokens)
                    : "—"}
                </strong>
              </div>
              <div className="usage-kv">
                <span>累计缓存</span>
                <strong>
                  {metrics.totalCachedTokens !== null
                    ? `${formatNumber(metrics.totalCachedTokens)} (${formatPercent(metrics.totalCacheHitRate)})`
                    : "—"}
                </strong>
              </div>
            </div>
          </div>

          <div className="usage-popover-footer">
            <span>当前模型</span>
            <code>{metrics.modelName ?? "—"}</code>
          </div>
        </div>
      )}
    </div>
  );
}
