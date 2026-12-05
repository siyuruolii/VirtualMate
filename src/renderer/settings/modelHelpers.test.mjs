import assert from "node:assert/strict";
import { test } from "node:test";
import {
  getReasoningDisabledReason,
  REASONING_EFFORT_OPTIONS,
  resolveModelPickerSummary,
} from "../chat/modelPickerHelpers.ts";
import {
  applyProviderPreset,
  buildCreateModelInput,
  buildTestModelInput,
  buildUpdateModelInput,
  createEmptyModelDraft,
  createEditModelDraft,
  extractHost,
  getDefaultBaseUrl,
  getModelBadgeText,
  getProviderLabel,
  markDraftApiKeyCleared,
  PROVIDER_PRESETS,
  undoDraftApiKeyClear,
  updateDraftApiKey,
  validateModelDraft,
} from "./modelHelpers.ts";

test("provider presets map labels and default base URLs cleanly", () => {
  assert.deepEqual(
    PROVIDER_PRESETS.map((p) => p.id),
    ["deepseek", "openai", "gemini", "claude", "qwen", "custom"],
  );
  assert.equal(getProviderLabel("qwen"), "通义千问");
  assert.equal(getDefaultBaseUrl("deepseek"), "https://api.deepseek.com");
  assert.equal(getDefaultBaseUrl("openai"), "https://api.openai.com/v1");
  assert.equal(
    getDefaultBaseUrl("gemini"),
    "https://generativelanguage.googleapis.com/v1beta/openai",
  );
  assert.equal(getDefaultBaseUrl("claude"), "https://api.anthropic.com/v1");
  assert.equal(
    getDefaultBaseUrl("qwen"),
    "https://dashscope.aliyuncs.com/compatible-mode/v1",
  );
  assert.equal(getDefaultBaseUrl("custom"), "");
});

test("applyProviderPreset updates provider, auto-fills baseUrl, and defaults vision for DeepSeek in create mode", () => {
  let draft = createEmptyModelDraft("deepseek");
  assert.equal(draft.baseUrl, "https://api.deepseek.com");
  assert.equal(draft.supportsVision, true);

  draft = applyProviderPreset(draft, "openai");
  assert.equal(draft.provider, "openai");
  assert.equal(draft.baseUrl, "https://api.openai.com/v1");
  assert.equal(draft.supportsVision, false);

  draft = applyProviderPreset(draft, "deepseek");
  assert.equal(draft.provider, "deepseek");
  assert.equal(draft.baseUrl, "https://api.deepseek.com");
  assert.equal(draft.supportsVision, true);

  draft = applyProviderPreset(draft, "custom");
  assert.equal(draft.provider, "custom");
  assert.equal(draft.baseUrl, "");
  assert.equal(draft.supportsVision, false);

  const editDraft = createEditModelDraft({
    id: "m-edit",
    name: "Custom",
    provider: "custom",
    base_url: "https://example.com/v1",
    model_id: "m",
    context_window: null,
    supports_vision: false,
    supports_reasoning: false,
    has_api_key: false,
    api_key_hint: null,
  });
  const switchedEdit = applyProviderPreset(editDraft, "deepseek");
  assert.equal(switchedEdit.supportsVision, false);
});

test("extractHost and getModelBadgeText handle edge cases", () => {
  assert.equal(extractHost("https://api.deepseek.com/v1"), "api.deepseek.com");
  assert.equal(extractHost("http://127.0.0.1:8080/v1"), "127.0.0.1:8080");
  assert.equal(extractHost("not-a-url"), "not-a-url");

  assert.equal(getModelBadgeText("DeepSeek Chat"), "DE");
  assert.equal(getModelBadgeText("通义千问 Plus"), "通义");
  assert.equal(getModelBadgeText("", "gpt-4o"), "GP");
  assert.equal(getModelBadgeText("", ""), "AI");
});

test("edit draft preserves existing key until replaced or explicitly cleared", () => {
  const profile = {
    id: "m1",
    name: "DeepSeek",
    provider: "deepseek",
    base_url: "https://api.deepseek.com",
    model_id: "deepseek-chat",
    context_window: 64000,
    supports_vision: false,
    supports_reasoning: true,
    has_api_key: true,
    api_key_hint: "sk-***1234",
  };

  let draft = createEditModelDraft(profile);
  assert.equal(draft.mode, "edit");
  assert.equal(draft.apiKeyChange, "keep");
  assert.equal(draft.existingKeyHint, "sk-***1234");
  assert.equal(buildUpdateModelInput(draft, 64000).api_key_change, "keep");
  assert.equal(buildUpdateModelInput(draft, 64000).api_key, null);

  // Typing a replacement key switches to replace; clearing text reverts to keep
  draft = updateDraftApiKey(draft, "  sk-new-secret  ");
  assert.equal(draft.apiKeyChange, "replace");
  assert.deepEqual(buildUpdateModelInput(draft, 64000), {
    id: "m1",
    name: "DeepSeek",
    provider: "deepseek",
    base_url: "https://api.deepseek.com",
    model_id: "deepseek-chat",
    context_window: 64000,
    supports_vision: false,
    supports_reasoning: true,
    api_key_change: "replace",
    api_key: "sk-new-secret",
  });

  draft = updateDraftApiKey(draft, "   ");
  assert.equal(draft.apiKeyChange, "keep");

  // Explicit clear sets apiKeyChange to clear and undo reverts to keep
  draft = markDraftApiKeyCleared(draft);
  assert.equal(draft.apiKeyChange, "clear");
  assert.equal(buildUpdateModelInput(draft, null).api_key_change, "clear");
  assert.equal(buildTestModelInput(draft).api_key_change, "clear");

  draft = undoDraftApiKeyClear(draft);
  assert.equal(draft.apiKeyChange, "keep");
});

test("validateModelDraft validates required fields, URL, and optional context window", () => {
  const base = createEmptyModelDraft("openai");
  assert.equal(validateModelDraft(base).ok, false);

  const invalidUrl = {
    ...base,
    name: "Test",
    modelId: "gpt-4o",
    baseUrl: "ftp://api.openai.com/v1",
  };
  assert.equal(validateModelDraft(invalidUrl).ok, false);

  const invalidWindow = {
    ...base,
    name: "Test",
    modelId: "gpt-4o",
    contextWindowText: "abc",
  };
  assert.equal(validateModelDraft(invalidWindow).ok, false);

  const valid = {
    ...base,
    name: "Test",
    modelId: "gpt-4o",
    contextWindowText: "128000",
    apiKey: "sk-test",
    supportsVision: true,
  };
  const checked = validateModelDraft(valid);
  assert.deepEqual(checked, { ok: true, contextWindow: 128000 });
  assert.deepEqual(buildCreateModelInput(valid, 128000), {
    name: "Test",
    provider: "openai",
    base_url: "https://api.openai.com/v1",
    model_id: "gpt-4o",
    context_window: 128000,
    supports_vision: true,
    supports_reasoning: false,
    api_key: "sk-test",
  });
});

test("resolveModelPickerSummary handles profile, env fallback, vision list, and reasoning support", () => {
  assert.deepEqual(
    REASONING_EFFORT_OPTIONS.map((o) => o.value),
    ["off", "low", "medium", "high"],
  );

  const emptySummary = resolveModelPickerSummary(null);
  assert.equal(emptySummary.displayName, "未配置模型");
  assert.equal(emptySummary.source, "none");
  assert.ok(getReasoningDisabledReason(emptySummary));

  const envFallbackState = {
    models: [],
    active_chat_model_id: null,
    reasoning_effort: "off",
    vision_model_id: null,
    env_fallback: {
      active: true,
      has_api_key: true,
      model_id: "deepseek-flash",
      base_url: "https://api.deepseek.com",
      vision_enabled: false,
    },
    encryption_available: true,
  };
  const envSummary = resolveModelPickerSummary(envFallbackState);
  assert.equal(envSummary.displayName, "deepseek-flash");
  assert.equal(envSummary.source, "env");
  assert.equal(envSummary.supportsReasoning, false);
  assert.ok(getReasoningDisabledReason(envSummary));

  const profileState = {
    models: [
      {
        id: "chat-1",
        name: "DeepSeek Reasoner",
        provider: "deepseek",
        base_url: "https://api.deepseek.com",
        model_id: "deepseek-reasoner",
        context_window: 64000,
        supports_vision: false,
        supports_reasoning: true,
        has_api_key: true,
        api_key_hint: "sk-***1111",
      },
      {
        id: "vis-1",
        name: "GPT-4o Vision",
        provider: "openai",
        base_url: "https://api.openai.com/v1",
        model_id: "gpt-4o",
        context_window: 128000,
        supports_vision: true,
        supports_reasoning: false,
        has_api_key: true,
        api_key_hint: "sk-***2222",
      },
    ],
    active_chat_model_id: "chat-1",
    reasoning_effort: "medium",
    vision_model_id: "vis-1",
    env_fallback: {
      active: false,
      has_api_key: false,
      model_id: "deepseek-flash",
      base_url: "https://api.deepseek.com",
      vision_enabled: false,
    },
    encryption_available: true,
  };
  const activeSummary = resolveModelPickerSummary(profileState);
  assert.equal(activeSummary.displayName, "DeepSeek Reasoner");
  assert.equal(activeSummary.source, "profile");
  assert.equal(activeSummary.supportsReasoning, true);
  assert.equal(getReasoningDisabledReason(activeSummary), null);
  assert.deepEqual(
    activeSummary.visionProfiles.map((p) => p.id),
    ["vis-1"],
  );
});
