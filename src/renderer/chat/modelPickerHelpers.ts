import type { ModelProfileView, ModelsState, ReasoningEffort } from "../api";

export interface ReasoningEffortOption {
  value: ReasoningEffort;
  label: string;
}

export const REASONING_EFFORT_OPTIONS: readonly ReasoningEffortOption[] = [
  { value: "off", label: "关闭" },
  { value: "low", label: "低" },
  { value: "medium", label: "中" },
  { value: "high", label: "高" },
] as const;

export interface ModelPickerSummary {
  displayName: string;
  source: "profile" | "env" | "none";
  activeProfile: ModelProfileView | null;
  visionProfiles: ModelProfileView[];
  supportsReasoning: boolean;
}

export function resolveModelPickerSummary(
  modelsState: ModelsState | null,
): ModelPickerSummary {
  if (!modelsState) {
    return {
      displayName: "未配置模型",
      source: "none",
      activeProfile: null,
      visionProfiles: [],
      supportsReasoning: false,
    };
  }

  const activeProfile =
    modelsState.models.find(
      (item) => item.id === modelsState.active_chat_model_id,
    ) ?? null;
  const visionProfiles = modelsState.models.filter(
    (item) => item.supports_vision,
  );

  if (activeProfile) {
    return {
      displayName: activeProfile.name,
      source: "profile",
      activeProfile,
      visionProfiles,
      supportsReasoning: activeProfile.supports_reasoning,
    };
  }

  if (modelsState.env_fallback.active) {
    return {
      displayName: modelsState.env_fallback.model_id,
      source: "env",
      activeProfile: null,
      visionProfiles,
      supportsReasoning: false,
    };
  }

  return {
    displayName: "未配置模型",
    source: "none",
    activeProfile: null,
    visionProfiles,
    supportsReasoning: false,
  };
}

export function getReasoningDisabledReason(
  summary: ModelPickerSummary,
): string | null {
  if (summary.supportsReasoning) return null;
  if (summary.source === "none") return "请先选择或配置聊天模型";
  return "当前模型未开启思考强度支持";
}
