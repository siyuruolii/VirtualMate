import type {
  ApiKeyChange,
  ModelCreateInput,
  ModelProfileView,
  ModelTestInput,
  ModelUpdateInput,
  ProviderPreset,
} from "../api";

export interface ProviderPresetOption {
  id: ProviderPreset;
  label: string;
  defaultBaseUrl: string;
  modelPlaceholder: string;
  defaultSupportsVision: boolean;
}

export const PROVIDER_PRESETS: readonly ProviderPresetOption[] = [
  {
    id: "deepseek",
    label: "DeepSeek",
    defaultBaseUrl: "https://api.deepseek.com",
    modelPlaceholder: "deepseek-flash",
    defaultSupportsVision: true,
  },
  {
    id: "openai",
    label: "OpenAI",
    defaultBaseUrl: "https://api.openai.com/v1",
    modelPlaceholder: "gpt-4o",
    defaultSupportsVision: false,
  },
  {
    id: "gemini",
    label: "Gemini",
    defaultBaseUrl: "https://generativelanguage.googleapis.com/v1beta/openai",
    modelPlaceholder: "gemini-2.5-flash",
    defaultSupportsVision: false,
  },
  {
    id: "claude",
    label: "Claude",
    defaultBaseUrl: "https://api.anthropic.com/v1",
    modelPlaceholder: "claude-sonnet-4-20250514",
    defaultSupportsVision: false,
  },
  {
    id: "qwen",
    label: "通义千问",
    defaultBaseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    modelPlaceholder: "qwen-plus",
    defaultSupportsVision: false,
  },
  {
    id: "custom",
    label: "自定义",
    defaultBaseUrl: "",
    modelPlaceholder: "your-model-id",
    defaultSupportsVision: false,
  },
] as const;

export interface ModelFormDraft {
  mode: "create" | "edit";
  editingId: string | null;
  hasExistingKey: boolean;
  existingKeyHint: string | null;
  provider: ProviderPreset;
  name: string;
  baseUrl: string;
  apiKey: string;
  apiKeyChange: ApiKeyChange;
  modelId: string;
  contextWindowText: string;
  supportsVision: boolean;
  supportsReasoning: boolean;
}

export function getProviderPreset(
  provider: ProviderPreset,
): ProviderPresetOption {
  return (
    PROVIDER_PRESETS.find((item) => item.id === provider) ??
    PROVIDER_PRESETS[PROVIDER_PRESETS.length - 1]
  );
}

export function getProviderLabel(provider: ProviderPreset): string {
  return getProviderPreset(provider).label;
}

export function getDefaultBaseUrl(provider: ProviderPreset): string {
  return getProviderPreset(provider).defaultBaseUrl;
}

export function extractHost(baseUrl: string): string {
  const trimmed = baseUrl.trim();
  if (!trimmed) return "";
  try {
    return new URL(trimmed).host || trimmed;
  } catch {
    return trimmed;
  }
}

export function getModelBadgeText(name: string, modelId = ""): string {
  const source = name.trim() || modelId.trim();
  const chars = Array.from(source.replace(/\s+/g, ""));
  if (!chars.length) return "AI";
  return chars.slice(0, 2).join("").toUpperCase();
}

export function createEmptyModelDraft(
  provider: ProviderPreset = "deepseek",
): ModelFormDraft {
  const preset = getProviderPreset(provider);
  return {
    mode: "create",
    editingId: null,
    hasExistingKey: false,
    existingKeyHint: null,
    provider,
    name: "",
    baseUrl: preset.defaultBaseUrl,
    apiKey: "",
    apiKeyChange: "keep",
    modelId: "",
    contextWindowText: "",
    supportsVision: preset.defaultSupportsVision,
    supportsReasoning: false,
  };
}

export function createEditModelDraft(
  profile: ModelProfileView,
): ModelFormDraft {
  return {
    mode: "edit",
    editingId: profile.id,
    hasExistingKey: profile.has_api_key,
    existingKeyHint: profile.api_key_hint,
    provider: profile.provider,
    name: profile.name,
    baseUrl: profile.base_url,
    apiKey: "",
    apiKeyChange: "keep",
    modelId: profile.model_id,
    contextWindowText:
      profile.context_window !== null ? String(profile.context_window) : "",
    supportsVision: profile.supports_vision,
    supportsReasoning: profile.supports_reasoning,
  };
}

export function applyProviderPreset(
  draft: ModelFormDraft,
  provider: ProviderPreset,
): ModelFormDraft {
  const preset = getProviderPreset(provider);
  return {
    ...draft,
    provider,
    baseUrl: preset.defaultBaseUrl,
    supportsVision:
      draft.mode === "create"
        ? preset.defaultSupportsVision
        : draft.supportsVision,
  };
}

export function updateDraftApiKey(
  draft: ModelFormDraft,
  nextApiKey: string,
): ModelFormDraft {
  const trimmed = nextApiKey.trim();
  if (draft.mode === "create") {
    return {
      ...draft,
      apiKey: nextApiKey,
      apiKeyChange: trimmed ? "replace" : "keep",
    };
  }
  return {
    ...draft,
    apiKey: nextApiKey,
    apiKeyChange: trimmed ? "replace" : "keep",
  };
}

export function markDraftApiKeyCleared(draft: ModelFormDraft): ModelFormDraft {
  return {
    ...draft,
    apiKey: "",
    apiKeyChange: "clear",
  };
}

export function undoDraftApiKeyClear(draft: ModelFormDraft): ModelFormDraft {
  return {
    ...draft,
    apiKey: "",
    apiKeyChange: "keep",
  };
}

function hasControlChars(value: string): boolean {
  return value.includes("\0") || value.includes("\r") || value.includes("\n");
}

export function validateBaseUrl(rawUrl: string): string | null {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return "请填写 Base URL。";
  }
  if (
    Array.from(trimmed).some((ch) => {
      const code = ch.charCodeAt(0);
      return /\s/.test(ch) || code < 32 || code === 127;
    })
  ) {
    return "Base URL 不能包含空白或控制字符。";
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "请输入有效的 http:// 或 https:// Base URL。";
  }
  const protocol = parsed.protocol.toLowerCase();
  if (protocol !== "http:" && protocol !== "https:") {
    return "Base URL 仅支持 http:// 或 https:// 协议。";
  }
  if (parsed.username || parsed.password) {
    return "Base URL 不能包含内嵌凭据。";
  }
  if (!parsed.hostname) {
    return "Base URL 必须包含有效主机名。";
  }
  if (parsed.hash) {
    return "Base URL 不能包含片段标识符。";
  }
  return null;
}

export function parseOptionalContextWindow(
  rawText: string,
): { ok: true; value: number | null } | { ok: false; error: string } {
  const trimmed = rawText.trim();
  if (!trimmed) {
    return { ok: true, value: null };
  }
  if (!/^\d+$/.test(trimmed)) {
    return { ok: false, error: "上下文窗口必须是大于 0 的整数。" };
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    return { ok: false, error: "上下文窗口必须是大于 0 的整数。" };
  }
  return { ok: true, value: parsed };
}

export function validateModelDraft(
  draft: ModelFormDraft,
): { ok: true; contextWindow: number | null } | { ok: false; error: string } {
  const name = draft.name.trim();
  if (!name) {
    return { ok: false, error: "请填写模型名称。" };
  }
  if (name.length > 80 || hasControlChars(name)) {
    return { ok: false, error: "模型名称长度需在 80 字以内且不能包含换行。" };
  }

  const baseUrlError = validateBaseUrl(draft.baseUrl);
  if (baseUrlError) {
    return { ok: false, error: baseUrlError };
  }

  const modelId = draft.modelId.trim();
  if (!modelId) {
    return { ok: false, error: "请填写模型 ID。" };
  }
  if (modelId.length > 200 || hasControlChars(modelId)) {
    return { ok: false, error: "模型 ID 长度需在 200 字以内且不能包含换行。" };
  }

  const parsedWindow = parseOptionalContextWindow(draft.contextWindowText);
  if (!parsedWindow.ok) {
    return parsedWindow;
  }

  return { ok: true, contextWindow: parsedWindow.value };
}

export function buildCreateModelInput(
  draft: ModelFormDraft,
  contextWindow: number | null,
): ModelCreateInput {
  const trimmedKey = draft.apiKey.trim();
  return {
    name: draft.name.trim(),
    provider: draft.provider,
    base_url: draft.baseUrl.trim(),
    model_id: draft.modelId.trim(),
    context_window: contextWindow,
    supports_vision: draft.supportsVision,
    supports_reasoning: draft.supportsReasoning,
    api_key: trimmedKey || null,
  };
}

export function buildUpdateModelInput(
  draft: ModelFormDraft,
  contextWindow: number | null,
): ModelUpdateInput {
  if (!draft.editingId) {
    throw new Error("缺少要更新的模型 ID。");
  }
  const trimmedKey = draft.apiKey.trim();
  const apiKeyChange: ApiKeyChange =
    draft.apiKeyChange === "clear" ? "clear" : trimmedKey ? "replace" : "keep";
  return {
    id: draft.editingId,
    name: draft.name.trim(),
    provider: draft.provider,
    base_url: draft.baseUrl.trim(),
    model_id: draft.modelId.trim(),
    context_window: contextWindow,
    supports_vision: draft.supportsVision,
    supports_reasoning: draft.supportsReasoning,
    api_key_change: apiKeyChange,
    api_key: apiKeyChange === "replace" ? trimmedKey : null,
  };
}

export function buildTestModelInput(draft: ModelFormDraft): ModelTestInput {
  const trimmedKey = draft.apiKey.trim();
  const apiKeyChange: ApiKeyChange =
    draft.apiKeyChange === "clear" ? "clear" : trimmedKey ? "replace" : "keep";
  return {
    id: draft.mode === "edit" ? draft.editingId : null,
    base_url: draft.baseUrl.trim(),
    model_id: draft.modelId.trim(),
    api_key_change: apiKeyChange,
    api_key: apiKeyChange === "replace" ? trimmedKey : null,
  };
}
