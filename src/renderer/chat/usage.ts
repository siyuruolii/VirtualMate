import type { ContextStats, Message, MessageEntry } from "../api";

type AssistantMessage = Extract<Message, { role: "assistant" }>;

export interface ChatUsageMetrics {
  contextUsedTokens: number;
  contextSource: "measured" | "estimated";
  contextWindowTokens: number;
  contextUsagePercent: number | null;
  compactionTriggerTokens: number;
  compactionCount: number;
  latestInputTokens: number | null;
  latestOutputTokens: number | null;
  latestCachedTokens: number | null;
  latestCacheHitRate: number | null;
  totalInputTokens: number;
  totalOutputTokens: number;
  totalCachedTokens: number | null;
  totalCacheHitRate: number | null;
  hasUsage: boolean;
  modelName: string | null;
}

function isAssistantWithUsage(
  entry: MessageEntry,
): entry is MessageEntry & { message: AssistantMessage } {
  return entry.message.role === "assistant" && entry.message.usage != null;
}

function computeHitRatePercent(
  cachedTokens: number | null,
  inputTokens: number,
): number | null {
  if (cachedTokens === null || inputTokens <= 0) return null;
  return Math.min(100, Math.max(0, (cachedTokens / inputTokens) * 100));
}

export function computeChatUsageMetrics(
  entries: MessageEntry[],
  contextStats?: ContextStats | null,
): ChatUsageMetrics {
  const lastCompactionPos = contextStats?.last_compaction_position ?? 0;

  let latestWithUsage: (MessageEntry & { message: AssistantMessage }) | null =
    null;
  let latestPostCompactionWithUsage:
    (MessageEntry & { message: AssistantMessage }) | null = null;
  let latestAssistantModel: string | null = null;

  let totalInputTokens = 0;
  let totalOutputTokens = 0;
  let totalCachedTokensSum = 0;
  let totalCachedInputDenominator = 0;
  let hasAnyReportedCached = false;
  let hasUsage = false;

  for (const entry of entries) {
    if (entry.message.role === "assistant" && entry.message.model) {
      latestAssistantModel = entry.message.model;
    }
    if (!isAssistantWithUsage(entry)) continue;
    const usage = entry.message.usage!;
    hasUsage = true;

    if (!latestWithUsage || entry.position >= latestWithUsage.position) {
      latestWithUsage = entry;
    }
    if (
      entry.position > lastCompactionPos &&
      (!latestPostCompactionWithUsage ||
        entry.position >= latestPostCompactionWithUsage.position)
    ) {
      latestPostCompactionWithUsage = entry;
    }

    totalInputTokens += usage.input_tokens;
    totalOutputTokens += usage.output_tokens;
    if (usage.cached_tokens != null) {
      hasAnyReportedCached = true;
      totalCachedTokensSum += usage.cached_tokens;
      totalCachedInputDenominator += usage.input_tokens;
    }
  }

  const contextSource: "measured" | "estimated" =
    latestPostCompactionWithUsage !== null ? "measured" : "estimated";
  const contextUsedTokens =
    latestPostCompactionWithUsage !== null
      ? latestPostCompactionWithUsage.message.usage!.input_tokens
      : (contextStats?.active_estimated_tokens ?? 0);

  const contextWindowTokens = contextStats?.context_window_tokens ?? 0;
  const compactionTriggerTokens = contextStats?.compaction_trigger_tokens ?? 0;
  const compactionCount = contextStats?.compaction_count ?? 0;
  const contextUsagePercent =
    contextWindowTokens > 0
      ? Math.max(0, (contextUsedTokens / contextWindowTokens) * 100)
      : null;

  const latestUsage = latestWithUsage?.message.usage ?? null;
  const latestInputTokens = latestUsage ? latestUsage.input_tokens : null;
  const latestOutputTokens = latestUsage ? latestUsage.output_tokens : null;
  const latestCachedTokens = latestUsage
    ? (latestUsage.cached_tokens ?? null)
    : null;
  const latestCacheHitRate =
    latestInputTokens !== null
      ? computeHitRatePercent(latestCachedTokens, latestInputTokens)
      : null;

  const totalCachedTokens = hasAnyReportedCached ? totalCachedTokensSum : null;
  const totalCacheHitRate = computeHitRatePercent(
    totalCachedTokens,
    totalCachedInputDenominator,
  );

  return {
    contextUsedTokens,
    contextSource,
    contextWindowTokens,
    contextUsagePercent,
    compactionTriggerTokens,
    compactionCount,
    latestInputTokens,
    latestOutputTokens,
    latestCachedTokens,
    latestCacheHitRate,
    totalInputTokens,
    totalOutputTokens,
    totalCachedTokens,
    totalCacheHitRate,
    hasUsage,
    modelName: contextStats?.model_name ?? latestAssistantModel ?? null,
  };
}

export function formatCompactTokens(n: number): string {
  const value = Math.max(0, n);
  if (value < 1000) return String(Math.round(value));
  if (value < 100_000) {
    return `${(value / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  if (value < 1_000_000) {
    return `${Math.round(value / 1000)}k`;
  }
  return `${(value / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
}
