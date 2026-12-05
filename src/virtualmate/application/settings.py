"""编排应用级全局能力开关、目录白名单与全局模型配置的读写生命周期。"""

from collections.abc import Set as AbstractSet
from typing import Literal

from virtualmate.settings import (
    MAX_MODEL_PROFILES,
    AppSettings,
    GlobalCapabilitySettings,
    ModelProfile,
    ReasoningEffort,
    SecretVault,
)

_UNSET = object()
type ApiKeyChangeKind = Literal["keep", "replace", "clear"]


class SettingsLifecycle:
    """协调全局能力开关、目录白名单与模型配置池的查询、校验更新和内存凭据同步。"""

    def __init__(
        self,
        settings: AppSettings,
        *,
        secret_vault: SecretVault | None = None,
    ) -> None:
        """绑定应用级全局设置仓储及可选纯内存模型凭据库。"""
        self.settings = settings
        self.secret_vault = secret_vault

    def get(self) -> GlobalCapabilitySettings:
        """读取当前全局能力设置，未配置时返回安全默认值。"""
        return self.settings.get()

    def update(self, settings: GlobalCapabilitySettings) -> GlobalCapabilitySettings:
        """校验并持久化新的全局能力设置；变更自下一轮对话起生效。"""
        validated = GlobalCapabilitySettings.model_validate(settings.model_dump())
        return self.settings.update(validated)

    def create_model(
        self,
        profile: ModelProfile,
        *,
        api_key: str | None = None,
    ) -> GlobalCapabilitySettings:
        """新增一条全局模型配置；首个有效配置自动设为激活聊天模型，并同步内存密钥。"""
        current = self.settings.get()
        existing_ids = {item.id for item in current.models}
        if profile.id in existing_ids:
            raise ValueError("模型配置 ID 已存在。")
        if len(current.models) >= MAX_MODEL_PROFILES:
            raise ValueError(f"模型配置最多支持 {MAX_MODEL_PROFILES} 个。")

        next_models = (*current.models, profile)
        next_active = (
            profile.id
            if current.active_chat_model_id is None
            or current.active_chat_model_id not in existing_ids
            else current.active_chat_model_id
        )
        updated = self.update(
            current.model_copy(
                update={
                    "models": next_models,
                    "active_chat_model_id": next_active,
                }
            )
        )
        if self.secret_vault is not None:
            self.secret_vault.set(profile.id, api_key)
        return updated

    def update_model(
        self,
        profile: ModelProfile,
        *,
        api_key_change: ApiKeyChangeKind = "keep",
        api_key: str | None = None,
    ) -> GlobalCapabilitySettings:
        """更新既有模型配置与密钥策略；若关闭所选识图模型的视觉能力则自动重置识图模型。"""
        if api_key_change not in ("keep", "replace", "clear"):
            raise ValueError("不支持的 API 密钥更新方式。")
        if api_key_change == "replace" and (api_key is None or not api_key.strip()):
            raise ValueError("请输入新的 API 密钥。")

        current = self.settings.get()
        index = next(
            (i for i, item in enumerate(current.models) if item.id == profile.id),
            None,
        )
        if index is None:
            raise ValueError("模型配置不存在。")

        next_models = (
            *current.models[:index],
            profile,
            *current.models[index + 1 :],
        )
        next_vision = (
            None
            if current.vision_model_id == profile.id and not profile.supports_vision
            else current.vision_model_id
        )
        updated = self.update(
            current.model_copy(
                update={
                    "models": next_models,
                    "vision_model_id": next_vision,
                }
            )
        )
        if self.secret_vault is not None:
            if api_key_change == "replace":
                self.secret_vault.set(profile.id, api_key)
            elif api_key_change == "clear":
                self.secret_vault.delete(profile.id)
        return updated

    def delete_model(self, model_id: str) -> GlobalCapabilitySettings:
        """删除指定模型配置并清理对应内存密钥；若正在被选用则安全重置激活与识图选择。"""
        target_id = model_id.strip()
        if not target_id:
            raise ValueError("模型配置 ID 不能为空。")

        current = self.settings.get()
        remaining = tuple(item for item in current.models if item.id != target_id)
        if len(remaining) == len(current.models):
            raise ValueError("模型配置不存在。")

        next_active = (
            (remaining[0].id if remaining else None)
            if current.active_chat_model_id == target_id
            else current.active_chat_model_id
        )
        next_vision = (
            None if current.vision_model_id == target_id else current.vision_model_id
        )
        updated = self.update(
            current.model_copy(
                update={
                    "models": remaining,
                    "active_chat_model_id": next_active,
                    "vision_model_id": next_vision,
                }
            )
        )
        if self.secret_vault is not None:
            self.secret_vault.delete(target_id)
        return updated

    def select_models(
        self,
        *,
        active_chat_model_id: str | None | object = _UNSET,
        reasoning_effort: ReasoningEffort | object = _UNSET,
        vision_model_id: str | None | object = _UNSET,
        fields: AbstractSet[str] | None = None,
    ) -> GlobalCapabilitySettings:
        """原子校验并更新当前激活聊天模型、思考强度与独立识图模型选择。"""
        current = self.settings.get()
        by_id = {item.id: item for item in current.models}

        apply_active = (
            ("active_chat_model_id" in fields)
            if fields is not None
            else (active_chat_model_id is not _UNSET)
        )
        apply_effort = (
            ("reasoning_effort" in fields)
            if fields is not None
            else (reasoning_effort is not _UNSET)
        )
        apply_vision = (
            ("vision_model_id" in fields)
            if fields is not None
            else (vision_model_id is not _UNSET)
        )

        next_active: str | None
        if not apply_active:
            next_active = current.active_chat_model_id
        elif active_chat_model_id is None:
            next_active = None
        else:
            candidate_chat = str(active_chat_model_id).strip()
            if candidate_chat not in by_id:
                raise ValueError("所选聊天模型不存在。")
            next_active = candidate_chat

        next_effort: ReasoningEffort
        if not apply_effort:
            next_effort = current.reasoning_effort
        else:
            if reasoning_effort not in ("off", "low", "medium", "high"):
                raise ValueError("思考强度仅支持 off、low、medium 或 high。")
            next_effort = reasoning_effort

        next_vision: str | None
        if not apply_vision:
            next_vision = current.vision_model_id
        elif vision_model_id is None:
            next_vision = None
        else:
            candidate_vision = str(vision_model_id).strip()
            vision_profile = by_id.get(candidate_vision)
            if vision_profile is None:
                raise ValueError("所选识图模型不存在。")
            if not vision_profile.supports_vision:
                raise ValueError("所选模型未开启视觉能力，不能作为独立识图模型。")
            next_vision = vision_profile.id

        return self.update(
            current.model_copy(
                update={
                    "active_chat_model_id": next_active,
                    "reasoning_effort": next_effort,
                    "vision_model_id": next_vision,
                }
            )
        )
