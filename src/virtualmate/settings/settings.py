"""定义应用级全局工具能力开关、信任目录白名单、模型配置与纯内存凭据库。"""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationInfo,
    field_validator,
)

MAX_ALLOWED_DIRECTORIES = 32
MAX_MODEL_PROFILES = 32

type ProviderPreset = Literal[
    "deepseek", "openai", "gemini", "claude", "qwen", "custom"
]
type ReasoningEffort = Literal["off", "low", "medium", "high"]


def _strip_dir_str(value: object) -> object:
    """若为字符串则去除首尾空白，保留非字符串值交由严格校验拦截。"""
    if isinstance(value, str):
        return value.strip()
    return value


def _should_check_dir_exists(info: ValidationInfo) -> bool:
    """根据校验上下文决定是否校验目录存在性；从数据库恢复历史配置时允许跳过。"""
    if isinstance(info.context, Mapping):
        return bool(info.context.get("check_dir_exists", True))
    return True


def _validate_allowed_dir(value: str, info: ValidationInfo) -> str:
    """校验允许目录为绝对路径并规范化，写入时要求目录已存在且可访问。"""
    if not value:
        raise ValueError("目录白名单条目不能为空。")
    if "\0" in value:
        raise ValueError("目录白名单路径不能包含空字符。")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("目录白名单条目必须是绝对路径。")
    if _should_check_dir_exists(info):
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError("目录白名单条目不存在或不可访问。") from exc
        if not resolved.is_dir():
            raise ValueError("目录白名单条目必须是目录。")
        return str(resolved)
    return os.path.normpath(str(path))


type AllowedDir = Annotated[
    str,
    BeforeValidator(_strip_dir_str),
    AfterValidator(_validate_allowed_dir),
]


def _normalize_optional_str(value: object) -> object:
    """将空字符串或纯空白字符串归一化为 None，其余值交由严格校验处理。"""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _validate_no_control_chars(value: str) -> str:
    """拒绝包含空字符或换行符的标识符或名称。"""
    if "\0" in value or "\r" in value or "\n" in value:
        raise ValueError("字段值不能包含空字符或换行符。")
    return value


def _strip_url_str(value: object) -> object:
    """若为字符串则去除首尾空白，保留非字符串值交由严格校验拦截。"""
    if isinstance(value, str):
        return value.strip()
    return value


def _validate_http_base_url(value: str) -> str:
    """校验 Base URL 为合法 http/https 地址且不包含内嵌用户名或密码凭据。"""
    if not value:
        raise ValueError("Base URL 不能为空。")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError("Base URL 不能包含空白或控制字符。")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("Base URL 仅支持 http:// 或 https:// 协议。")
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
    ):
        raise ValueError("Base URL 不能包含内嵌凭据。")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("Base URL 必须包含有效主机名。")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Base URL 端口格式无效。") from exc
    if parsed.fragment:
        raise ValueError("Base URL 不能包含片段标识符。")
    return value


type ModelProfileId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128),
    AfterValidator(_validate_no_control_chars),
]
type ModelDisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=80),
    AfterValidator(_validate_no_control_chars),
]
type ModelIdentifier = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    AfterValidator(_validate_no_control_chars),
]
type HttpBaseUrl = Annotated[
    str,
    BeforeValidator(_strip_url_str),
    AfterValidator(_validate_http_base_url),
]
type OptionalModelProfileId = Annotated[
    ModelProfileId | None,
    BeforeValidator(_normalize_optional_str),
]


class ModelProfile(BaseModel):
    """描述单个非敏感模型连接配置元数据，严禁存储或接收 API 密钥。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: ModelProfileId
    name: ModelDisplayName
    provider: ProviderPreset
    base_url: HttpBaseUrl
    model_id: ModelIdentifier
    context_window: Annotated[int, Field(gt=0)] | None = None
    supports_vision: bool = False
    supports_reasoning: bool = False


class GlobalCapabilitySettings(BaseModel):
    """应用级工具能力总开关、信任目录白名单与全局模型选择配置（含可选单轮模型请求上限）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    allowed_directories: tuple[AllowedDir, ...] = ()
    workspace_read_enabled: bool = True
    workspace_write_enabled: bool = True
    web_enabled: bool = True
    host_command_enabled: bool = False
    models: tuple[ModelProfile, ...] = ()
    active_chat_model_id: OptionalModelProfileId = None
    reasoning_effort: ReasoningEffort = "off"
    vision_model_id: OptionalModelProfileId = None
    max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None

    @field_validator("allowed_directories")
    @classmethod
    def _deduplicate_and_bound_allowed_directories(
        cls, value: tuple[str, ...]
    ) -> tuple[str, ...]:
        """按出现顺序去重并限制目录白名单最多 32 条。"""
        deduped: list[str] = []
        seen: set[str] = set()
        for item in value:
            key = os.path.normcase(item)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        if len(deduped) > MAX_ALLOWED_DIRECTORIES:
            raise ValueError(f"目录白名单最多支持 {MAX_ALLOWED_DIRECTORIES} 个目录。")
        return tuple(deduped)

    @field_validator("models")
    @classmethod
    def _validate_unique_and_bounded_models(
        cls, value: tuple[ModelProfile, ...]
    ) -> tuple[ModelProfile, ...]:
        """校验模型配置总数上限与 ID 全局唯一性。"""
        if len(value) > MAX_MODEL_PROFILES:
            raise ValueError(f"模型配置最多支持 {MAX_MODEL_PROFILES} 个。")
        seen: set[str] = set()
        for profile in value:
            if profile.id in seen:
                raise ValueError("模型配置 ID 不能重复。")
            seen.add(profile.id)
        return value


def mask_api_key(key: str | None) -> str | None:
    """将明文 API Key 脱敏为展示提示，对短密钥避免暴露可还原片段。"""
    if key is None:
        return None
    trimmed = key.strip()
    if not trimmed:
        return None
    if len(trimmed) <= 6:
        return "***"
    if len(trimmed) <= 10:
        return f"***{trimmed[-4:]}"
    return f"{trimmed[:3]}***{trimmed[-4:]}"


class SecretVault:
    """纯内存模型 API Key 凭据库，零持久化依赖且不在调试输出中暴露明文。"""

    def __init__(self, initial: Mapping[str, str] | None = None) -> None:
        """初始化空内存凭据映射，可选加载初始密钥字典。"""
        self._secrets: dict[str, str] = {}
        if initial is not None:
            self.hydrate(initial)

    @staticmethod
    def _normalize_id(model_id: str) -> str:
        """校验并去除模型配置 ID 首尾空白。"""
        if not isinstance(model_id, str):
            raise ValueError("模型配置 ID 必须为字符串。")
        normalized = model_id.strip()
        if not normalized:
            raise ValueError("模型配置 ID 不能为空。")
        return normalized

    def set(self, model_id: str, api_key: str | None) -> None:
        """设置或清除指定模型的内存密钥，传入空白或 None 时等同删除。"""
        key_id = self._normalize_id(model_id)
        if api_key is None:
            self._secrets.pop(key_id, None)
            return
        if not isinstance(api_key, str):
            raise ValueError("API 密钥必须为字符串。")
        trimmed = api_key.strip()
        if not trimmed:
            self._secrets.pop(key_id, None)
            return
        self._secrets[key_id] = trimmed

    def get(self, model_id: str) -> str | None:
        """按模型配置 ID 读取内存明文密钥，未配置时返回 None。"""
        if not isinstance(model_id, str):
            return None
        normalized = model_id.strip()
        if not normalized:
            return None
        return self._secrets.get(normalized)

    def delete(self, model_id: str) -> bool:
        """从内存删除指定模型配置密钥，返回此前是否存在密钥。"""
        if not isinstance(model_id, str):
            return False
        normalized = model_id.strip()
        if not normalized:
            return False
        return self._secrets.pop(normalized, None) is not None

    def hydrate(self, secrets: Mapping[str, str], *, replace: bool = True) -> None:
        """从主进程传入的解密映射批量水合内存凭据库。"""
        normalized_entries: dict[str, str] = {}
        for raw_id, raw_key in secrets.items():
            key_id = self._normalize_id(raw_id)
            if not isinstance(raw_key, str):
                raise ValueError("API 密钥必须为字符串。")
            trimmed = raw_key.strip()
            if trimmed:
                normalized_entries[key_id] = trimmed
        if replace:
            self._secrets.clear()
        self._secrets.update(normalized_entries)

    def has_key(self, model_id: str) -> bool:
        """判断指定模型配置当前是否已在内存中配置非空密钥。"""
        return self.get(model_id) is not None

    def hint(self, model_id: str) -> str | None:
        """返回指定模型密钥的安全脱敏展示提示，未配置时返回 None。"""
        return mask_api_key(self.get(model_id))

    def __repr__(self) -> str:
        """返回不含任何密钥内容的摘要表示。"""
        return f"SecretVault(count={len(self._secrets)})"
