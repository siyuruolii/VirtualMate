import { useEffect, useRef, useState } from "react";
import type { ModelSelectInput, ModelsState } from "../api";
import { getProviderLabel } from "../settings/modelHelpers";
import {
  getReasoningDisabledReason,
  REASONING_EFFORT_OPTIONS,
  resolveModelPickerSummary,
} from "./modelPickerHelpers";

export function ModelPicker({
  modelsState,
  disabled,
  updating = false,
  onSelectModels,
  onManageModels,
}: {
  modelsState: ModelsState | null;
  disabled: boolean;
  updating?: boolean;
  onSelectModels: (input: ModelSelectInput) => Promise<void>;
  onManageModels: () => void;
}) {
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (disabled) {
      setOpen(false);
    }
  }, [disabled]);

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

  const summary = resolveModelPickerSummary(modelsState);
  const reasoningDisabledReason = getReasoningDisabledReason(summary);
  const currentEffort = modelsState?.reasoning_effort ?? "off";
  const currentVisionId = modelsState?.vision_model_id ?? null;
  const models = modelsState?.models ?? [];

  return (
    <div className="model-picker-wrap" ref={containerRef}>
      <button
        type="button"
        data-testid="model-picker-trigger"
        className={`model-picker-trigger ${open ? "open" : ""}`}
        aria-label={`选择模型：${summary.displayName}`}
        aria-expanded={open}
        aria-haspopup="dialog"
        disabled={disabled}
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="model-picker-trigger-name">{summary.displayName}</span>
        <svg
          className="model-picker-chevron"
          width="14"
          height="14"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <polyline points="18 15 12 9 6 15" />
        </svg>
      </button>

      {open && (
        <div
          className="model-picker-popover"
          data-testid="model-picker-popover"
          role="dialog"
          aria-label="模型与思考设置"
        >
          <div className="model-picker-section">
            <div className="model-picker-heading">
              <span>聊天模型</span>
              <button
                type="button"
                className="model-picker-manage-link"
                data-testid="manage-models-btn"
                disabled={updating}
                onClick={() => {
                  setOpen(false);
                  onManageModels();
                }}
              >
                管理模型
              </button>
            </div>

            {models.length > 0 ? (
              <div
                className="model-picker-list"
                role="listbox"
                aria-label="聊天模型列表"
              >
                {models.map((item) => {
                  const isActive =
                    item.id === modelsState?.active_chat_model_id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={isActive}
                      data-testid={`model-picker-chat-${item.id}`}
                      className={`model-picker-option ${isActive ? "selected" : ""}`}
                      disabled={updating}
                      onClick={() =>
                        void onSelectModels({ active_chat_model_id: item.id })
                      }
                    >
                      <span className="model-picker-option-main">
                        <span className="model-picker-option-name">
                          {item.name}
                        </span>
                        <span className="model-picker-option-sub">
                          {getProviderLabel(item.provider)} · {item.model_id}
                        </span>
                      </span>
                      <span className="model-picker-check" aria-hidden="true">
                        {isActive ? "✓" : ""}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <p className="model-picker-hint">
                {summary.source === "env"
                  ? `当前使用环境变量兜底：${summary.displayName}`
                  : "暂无已配置模型，请点击右上角「管理模型」添加。"}
              </p>
            )}
          </div>

          <div className="model-picker-section">
            <div className="model-picker-heading">
              <span>思考强度</span>
            </div>
            <div className="reasoning-pills" role="group" aria-label="思考强度">
              {REASONING_EFFORT_OPTIONS.map((option) => {
                const isSelected = currentEffort === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    data-testid={`reasoning-effort-${option.value}`}
                    className={`reasoning-pill ${isSelected ? "active" : ""}`}
                    aria-pressed={isSelected}
                    disabled={!summary.supportsReasoning || updating}
                    onClick={() =>
                      void onSelectModels({ reasoning_effort: option.value })
                    }
                  >
                    {option.label}
                  </button>
                );
              })}
            </div>
            {reasoningDisabledReason && (
              <p
                className="model-picker-hint"
                data-testid="reasoning-disabled-hint"
              >
                {reasoningDisabledReason}
              </p>
            )}
          </div>

          <div className="model-picker-section model-picker-section-last">
            <div className="model-picker-heading">
              <span>识图模型</span>
            </div>
            <div
              className="model-picker-list"
              role="listbox"
              aria-label="识图模型列表"
            >
              <button
                type="button"
                role="option"
                aria-selected={currentVisionId === null}
                data-testid="model-picker-vision-follow"
                className={`model-picker-option ${currentVisionId === null ? "selected" : ""}`}
                disabled={updating}
                onClick={() => void onSelectModels({ vision_model_id: null })}
              >
                <span className="model-picker-option-main">
                  <span className="model-picker-option-name">沿用聊天模型</span>
                </span>
                <span className="model-picker-check" aria-hidden="true">
                  {currentVisionId === null ? "✓" : ""}
                </span>
              </button>

              {summary.visionProfiles.map((item) => {
                const isSelected = currentVisionId === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    data-testid={`model-picker-vision-${item.id}`}
                    className={`model-picker-option ${isSelected ? "selected" : ""}`}
                    disabled={updating}
                    onClick={() =>
                      void onSelectModels({ vision_model_id: item.id })
                    }
                  >
                    <span className="model-picker-option-main">
                      <span className="model-picker-option-name">
                        {item.name}
                      </span>
                      <span className="model-picker-option-sub">
                        {getProviderLabel(item.provider)} · {item.model_id}
                      </span>
                    </span>
                    <span className="model-picker-check" aria-hidden="true">
                      {isSelected ? "✓" : ""}
                    </span>
                  </button>
                );
              })}
            </div>
            {summary.visionProfiles.length === 0 && (
              <p className="model-picker-hint">
                暂无支持视觉的独立模型，可在模型设置中开启「支持视觉」。
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
