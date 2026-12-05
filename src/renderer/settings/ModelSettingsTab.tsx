import { useState, type FormEvent } from "react";
import type {
  ModelCreateInput,
  ModelProfileView,
  ModelsState,
  ModelTestInput,
  ModelTestResult,
  ModelUpdateInput,
} from "../api";
import {
  applyProviderPreset,
  buildCreateModelInput,
  buildTestModelInput,
  buildUpdateModelInput,
  createEmptyModelDraft,
  createEditModelDraft,
  extractHost,
  getModelBadgeText,
  getProviderLabel,
  getProviderPreset,
  markDraftApiKeyCleared,
  PROVIDER_PRESETS,
  undoDraftApiKeyClear,
  updateDraftApiKey,
  validateBaseUrl,
  validateModelDraft,
  type ModelFormDraft,
} from "./modelHelpers";

function formatError(failure: unknown): string {
  return failure instanceof Error
    ? failure.message.replace(
        /^Error invoking remote method '[^']+': Error: /,
        "",
      )
    : "操作失败，请重试。";
}

export function ModelSettingsTab({
  modelsState,
  busy,
  onCreateModel,
  onUpdateModel,
  onDeleteModel,
  onTestModel,
}: {
  modelsState: ModelsState | null;
  busy: boolean;
  onCreateModel: (input: ModelCreateInput) => Promise<void>;
  onUpdateModel: (input: ModelUpdateInput) => Promise<void>;
  onDeleteModel: (id: string) => Promise<void>;
  onTestModel: (input: ModelTestInput) => Promise<ModelTestResult>;
}) {
  const [draft, setDraft] = useState<ModelFormDraft | null>(null);
  const [showApiKey, setShowApiKey] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [testing, setTesting] = useState(false);
  const [formError, setFormError] = useState("");
  const [testResult, setTestResult] = useState<ModelTestResult | null>(null);

  const profiles = modelsState?.models ?? [];
  const formLocked = busy || submitting || testing;

  function startCreate() {
    setDraft(createEmptyModelDraft("deepseek"));
    setShowApiKey(false);
    setConfirmDelete(false);
    setFormError("");
    setTestResult(null);
  }

  function startEdit(profile: ModelProfileView) {
    setDraft(createEditModelDraft(profile));
    setShowApiKey(false);
    setConfirmDelete(false);
    setFormError("");
    setTestResult(null);
  }

  function cancelForm() {
    setDraft(null);
    setShowApiKey(false);
    setConfirmDelete(false);
    setFormError("");
    setTestResult(null);
  }

  async function handleTestConnection() {
    if (!draft) return;
    setFormError("");
    setTestResult(null);
    const urlError = validateBaseUrl(draft.baseUrl);
    if (urlError) {
      setFormError(urlError);
      return;
    }
    if (!draft.modelId.trim()) {
      setFormError("请填写模型 ID。");
      return;
    }

    setTesting(true);
    try {
      const result = await onTestModel(buildTestModelInput(draft));
      setTestResult(result);
    } catch (failure) {
      setFormError(formatError(failure));
    } finally {
      setTesting(false);
    }
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (!draft) return;
    setFormError("");
    const validation = validateModelDraft(draft);
    if (!validation.ok) {
      setFormError(validation.error);
      return;
    }

    setSubmitting(true);
    try {
      if (draft.mode === "create") {
        await onCreateModel(
          buildCreateModelInput(draft, validation.contextWindow),
        );
      } else {
        await onUpdateModel(
          buildUpdateModelInput(draft, validation.contextWindow),
        );
      }
      cancelForm();
    } catch (failure) {
      setFormError(formatError(failure));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleConfirmDelete() {
    if (!draft || draft.mode !== "edit" || !draft.editingId) return;
    setFormError("");
    setSubmitting(true);
    try {
      await onDeleteModel(draft.editingId);
      cancelForm();
    } catch (failure) {
      setFormError(formatError(failure));
    } finally {
      setSubmitting(false);
    }
  }

  const presetMeta = draft ? getProviderPreset(draft.provider) : null;

  return (
    <div className="settings-panel">
      <div className="settings-header model-settings-header">
        <div>
          <h1>模型</h1>
          <p data-testid="models-count-subtitle">
            {modelsState ? `${profiles.length} 个模型` : "正在加载模型配置…"}
          </p>
        </div>
        <button
          type="button"
          data-testid="add-model-btn"
          disabled={formLocked || draft !== null}
          onClick={startCreate}
        >
          + 添加模型
        </button>
      </div>

      {modelsState && !modelsState.encryption_available && (
        <div
          className="model-encryption-notice"
          role="status"
          data-testid="encryption-unavailable-notice"
        >
          <strong>提示：</strong>
          当前系统未提供安全凭据加密服务，模型 API
          密钥将以本地编码方式保存在应用数据目录中，请注意本机账号与文件访问安全。
        </div>
      )}

      {draft ? (
        <form
          className="settings-card model-form"
          data-testid="model-form"
          onSubmit={(e) => void handleSubmit(e)}
        >
          <div className="model-form-title">
            <h2>{draft.mode === "create" ? "添加模型" : "编辑模型"}</h2>
          </div>

          <div className="field-group">
            <span className="field-label">供应商预设</span>
            <div
              className="provider-preset-pills"
              role="group"
              aria-label="供应商预设"
            >
              {PROVIDER_PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  data-testid={`provider-preset-${preset.id}`}
                  className={`preset-pill ${draft.provider === preset.id ? "active" : ""}`}
                  aria-pressed={draft.provider === preset.id}
                  disabled={formLocked}
                  onClick={() => {
                    setDraft((current) =>
                      current ? applyProviderPreset(current, preset.id) : null,
                    );
                    setTestResult(null);
                  }}
                >
                  {preset.label}
                </button>
              ))}
            </div>
          </div>

          <div className="model-form-grid">
            <div className="field-group">
              <label htmlFor="model-name-input">名称</label>
              <input
                id="model-name-input"
                data-testid="model-name-input"
                type="text"
                maxLength={80}
                value={draft.name}
                onChange={(e) =>
                  setDraft((current) =>
                    current ? { ...current, name: e.target.value } : null,
                  )
                }
                placeholder="例如：DeepSeek 对话"
                disabled={formLocked}
              />
            </div>

            <div className="field-group">
              <label htmlFor="model-id-input">模型 ID</label>
              <input
                id="model-id-input"
                data-testid="model-id-input"
                type="text"
                maxLength={200}
                value={draft.modelId}
                onChange={(e) => {
                  setDraft((current) =>
                    current ? { ...current, modelId: e.target.value } : null,
                  );
                  setTestResult(null);
                }}
                placeholder={presetMeta?.modelPlaceholder ?? "model-id"}
                disabled={formLocked}
              />
            </div>
          </div>

          <div className="field-group">
            <label htmlFor="model-base-url-input">Base URL</label>
            <input
              id="model-base-url-input"
              data-testid="model-base-url-input"
              type="text"
              value={draft.baseUrl}
              onChange={(e) => {
                setDraft((current) =>
                  current ? { ...current, baseUrl: e.target.value } : null,
                );
                setTestResult(null);
              }}
              placeholder="https://api.example.com/v1"
              disabled={formLocked}
            />
          </div>

          <div className="field-group">
            <div className="field-label-row">
              <label htmlFor="model-api-key-input">API 密钥</label>
              {draft.mode === "edit" && draft.hasExistingKey && (
                <div className="saved-key-controls">
                  {draft.apiKeyChange === "clear" ? (
                    <>
                      <span
                        className="saved-key-status cleared"
                        data-testid="cleared-api-key-notice"
                      >
                        保存后将清除已存密钥
                      </span>
                      <button
                        type="button"
                        className="text-link-btn"
                        data-testid="undo-clear-api-key-btn"
                        disabled={formLocked}
                        onClick={() =>
                          setDraft((current) =>
                            current ? undoDraftApiKeyClear(current) : null,
                          )
                        }
                      >
                        撤销清除
                      </button>
                    </>
                  ) : (
                    <>
                      <span
                        className="saved-key-status"
                        data-testid="saved-api-key-hint"
                      >
                        已保存 {draft.existingKeyHint ?? "***"}
                      </span>
                      <button
                        type="button"
                        className="text-link-btn danger-link"
                        data-testid="clear-api-key-btn"
                        disabled={formLocked}
                        onClick={() =>
                          setDraft((current) =>
                            current ? markDraftApiKeyCleared(current) : null,
                          )
                        }
                      >
                        清除密钥
                      </button>
                    </>
                  )}
                </div>
              )}
            </div>
            <div className="api-key-input-row">
              <input
                id="model-api-key-input"
                data-testid="model-api-key-input"
                type={showApiKey ? "text" : "password"}
                value={draft.apiKey}
                onChange={(e) => {
                  const next = e.target.value;
                  setDraft((current) =>
                    current ? updateDraftApiKey(current, next) : null,
                  );
                  setTestResult(null);
                }}
                placeholder={
                  draft.mode === "edit" && draft.hasExistingKey
                    ? "留空保留已保存密钥，输入新密钥将覆盖"
                    : "请输入 API 密钥（可选，本地加密存储）"
                }
                autoComplete="off"
                disabled={formLocked}
              />
              <button
                type="button"
                className="quiet"
                data-testid="toggle-api-key-visibility"
                aria-label={showApiKey ? "隐藏 API 密钥" : "显示 API 密钥"}
                disabled={formLocked}
                onClick={() => setShowApiKey((prev) => !prev)}
              >
                {showApiKey ? "隐藏" : "显示"}
              </button>
            </div>
          </div>

          <div className="field-group">
            <label htmlFor="model-context-window-input">
              上下文窗口（可选）
            </label>
            <input
              id="model-context-window-input"
              data-testid="model-context-window-input"
              type="text"
              inputMode="numeric"
              value={draft.contextWindowText}
              onChange={(e) =>
                setDraft((current) =>
                  current
                    ? { ...current, contextWindowText: e.target.value }
                    : null,
                )
              }
              placeholder="留空自动识别（例如 128000）"
              disabled={formLocked}
            />
          </div>

          <div className="model-capability-toggles">
            <label className="checkbox-row">
              <input
                type="checkbox"
                data-testid="model-supports-vision"
                checked={draft.supportsVision}
                onChange={(e) =>
                  setDraft((current) =>
                    current
                      ? { ...current, supportsVision: e.target.checked }
                      : null,
                  )
                }
                disabled={formLocked}
              />
              <span>支持视觉（识图）</span>
            </label>

            <label className="checkbox-row">
              <input
                type="checkbox"
                data-testid="model-supports-reasoning"
                checked={draft.supportsReasoning}
                onChange={(e) =>
                  setDraft((current) =>
                    current
                      ? { ...current, supportsReasoning: e.target.checked }
                      : null,
                  )
                }
                disabled={formLocked}
              />
              <span>支持思考强度</span>
            </label>
          </div>

          {testResult && (
            <div
              className={`model-test-status ${testResult.ok ? "ok" : "fail"}`}
              role="status"
              data-testid="model-test-result"
            >
              <strong>{testResult.ok ? "连接成功" : "连接失败"}</strong>
              <span> · {testResult.latency_ms} ms</span>
              {testResult.message && <span> · {testResult.message}</span>}
            </div>
          )}

          {formError && (
            <p
              className="field-error"
              role="alert"
              data-testid="model-form-error"
            >
              {formError}
            </p>
          )}

          <div className="model-form-actions">
            <div className="model-form-actions-left">
              <button
                type="button"
                className="quiet"
                data-testid="test-model-btn"
                disabled={formLocked}
                onClick={() => void handleTestConnection()}
              >
                {testing ? "测试中…" : "测试连接"}
              </button>

              {draft.mode === "edit" &&
                (!confirmDelete ? (
                  <button
                    type="button"
                    className="danger-outline"
                    data-testid="delete-model-btn"
                    disabled={formLocked}
                    onClick={() => setConfirmDelete(true)}
                  >
                    删除
                  </button>
                ) : (
                  <span className="inline-delete-confirm">
                    <button
                      type="button"
                      className="danger"
                      data-testid="confirm-delete-model-btn"
                      disabled={formLocked}
                      onClick={() => void handleConfirmDelete()}
                    >
                      确认删除
                    </button>
                    <button
                      type="button"
                      className="quiet"
                      data-testid="cancel-delete-model-btn"
                      disabled={formLocked}
                      onClick={() => setConfirmDelete(false)}
                    >
                      取消删除
                    </button>
                  </span>
                ))}
            </div>

            <div className="model-form-actions-right">
              <button
                type="button"
                className="quiet"
                data-testid="cancel-model-btn"
                disabled={formLocked}
                onClick={cancelForm}
              >
                取消
              </button>
              <button
                type="submit"
                data-testid="save-model-btn"
                disabled={formLocked}
              >
                {submitting ? "保存中…" : "保存"}
              </button>
            </div>
          </div>
        </form>
      ) : modelsState && profiles.length === 0 ? (
        <div
          className="settings-card model-empty-state"
          data-testid="models-empty-state"
        >
          <h2>尚未配置模型</h2>
          {modelsState.env_fallback.active ? (
            <div
              className="env-fallback-box"
              data-testid="env-fallback-info"
              role="status"
            >
              <strong>当前环境变量兜底生效中</strong>
              <p>
                模型 <code>{modelsState.env_fallback.model_id}</code> ·{" "}
                <code>{extractHost(modelsState.env_fallback.base_url)}</code>
              </p>
              <p className="field-hint">
                {modelsState.env_fallback.has_api_key
                  ? "已检测到环境变量 API 密钥"
                  : "未检测到环境变量 API 密钥"}
                {modelsState.env_fallback.vision_enabled
                  ? " · 已开启视觉"
                  : " · 未开启视觉"}
              </p>
            </div>
          ) : (
            <p className="field-hint">
              添加一个 OpenAI
              兼容模型配置后，即可在对话底部栏随时切换模型、思考强度与独立识图模型。
            </p>
          )}
          <div className="model-empty-cta">
            <button
              type="button"
              data-testid="empty-add-model-btn"
              disabled={busy}
              onClick={startCreate}
            >
              + 添加模型
            </button>
          </div>
        </div>
      ) : (
        <div className="model-list" data-testid="model-list">
          {profiles.map((profile) => {
            const isActive = profile.id === modelsState?.active_chat_model_id;
            const host = extractHost(profile.base_url);
            return (
              <button
                key={profile.id}
                type="button"
                className={`model-card ${isActive ? "active" : ""}`}
                data-testid={`model-card-${profile.id}`}
                disabled={busy}
                onClick={() => startEdit(profile)}
              >
                <span className="model-badge" aria-hidden="true">
                  {getModelBadgeText(profile.name, profile.model_id)}
                </span>
                <span className="model-card-body">
                  <span className="model-card-title-row">
                    <strong className="model-card-name">{profile.name}</strong>
                  </span>
                  <span className="model-card-meta">
                    {getProviderLabel(profile.provider)} · {host} ·{" "}
                    <code>{profile.model_id}</code>
                  </span>
                </span>
                <span className="model-card-pills">
                  {profile.supports_vision && (
                    <span className="model-pill">视觉</span>
                  )}
                  {profile.supports_reasoning && (
                    <span className="model-pill">思考</span>
                  )}
                  {isActive && (
                    <span className="model-pill active">当前使用</span>
                  )}
                </span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
