import type { MessageEntry } from "../api";

const WEEKDAYS = [
  "周日",
  "周一",
  "周二",
  "周三",
  "周四",
  "周五",
  "周六",
] as const;
const DAY_MS = 24 * 60 * 60 * 1000;
const PREVIEW_MAX_CHARS = 80;

function pad2(n: number): string {
  return String(n).padStart(2, "0");
}

function formatHm(date: Date): string {
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

function localDayStartMs(date: Date): number {
  return new Date(
    date.getFullYear(),
    date.getMonth(),
    date.getDate(),
  ).getTime();
}

function calendarDayDiff(date: Date, reference: Date): number {
  return Math.round(
    (localDayStartMs(reference) - localDayStartMs(date)) / DAY_MS,
  );
}

export function formatSessionTime(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";

  const diffDays = calendarDayDiff(date, now);
  if (diffDays === 0) return formatHm(date);
  if (diffDays === 1) return `昨天 ${formatHm(date)}`;
  if (diffDays >= 2 && diffDays < 7) return WEEKDAYS[date.getDay()];

  const monthDay = `${pad2(date.getMonth() + 1)}/${pad2(date.getDate())}`;
  if (date.getFullYear() === now.getFullYear()) return monthDay;
  return `${date.getFullYear()}/${monthDay}`;
}

export function formatMessageDividerTime(
  iso: string,
  now: Date = new Date(),
): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";

  const hm = formatHm(date);
  const diffDays = calendarDayDiff(date, now);
  if (diffDays === 0) return hm;
  if (diffDays === 1) return `昨天 ${hm}`;
  if (diffDays >= 2 && diffDays < 7) return `${WEEKDAYS[date.getDay()]} ${hm}`;

  const monthDay = `${pad2(date.getMonth() + 1)}/${pad2(date.getDate())}`;
  if (date.getFullYear() === now.getFullYear()) return `${monthDay} ${hm}`;
  return `${date.getFullYear()}/${monthDay} ${hm}`;
}

export function shouldShowTimeDivider(
  prevIso: string | null,
  currentIso: string,
  thresholdMs = 5 * 60 * 1000,
): boolean {
  const currentMs = Date.parse(currentIso);
  if (Number.isNaN(currentMs)) return false;
  if (prevIso === null) return true;
  const prevMs = Date.parse(prevIso);
  if (Number.isNaN(prevMs)) return true;
  return currentMs - prevMs >= thresholdMs;
}

export function extractEntryPreview(entry: MessageEntry): {
  preview_text: string | null;
  last_message_at: string;
} | null {
  if (entry.message.role === "tool") return null;

  const textParts: string[] = [];
  let hasToolCall = false;
  let hasImage = false;
  for (const block of entry.message.content) {
    if (block.type === "text") {
      textParts.push(block.text);
    } else if (block.type === "tool_call") {
      hasToolCall = true;
    } else if (block.type === "image") {
      hasImage = true;
    }
  }
  const text = textParts.join(" ").replace(/\s+/g, " ").trim();

  let previewText: string | null = null;
  if (text) {
    const chars = Array.from(text);
    previewText =
      chars.length > PREVIEW_MAX_CHARS
        ? `${chars.slice(0, PREVIEW_MAX_CHARS - 1).join("")}…`
        : text;
  } else if (entry.message.role === "user" && hasImage) {
    previewText = "[图片]";
  } else if (entry.message.role === "assistant" && hasToolCall) {
    previewText = "[工具调用]";
  }

  return {
    preview_text: previewText,
    last_message_at: entry.created_at,
  };
}
