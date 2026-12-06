"""组装本机后端，通过标准输入输出处理桌面请求和推送聊天与记忆整理事件。"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Literal, assert_never
from uuid import uuid4

from openai import AsyncOpenAI
from pydantic import BaseModel, ValidationError

from virtualmate.adapters.openai_chat import (
    OpenAIChatModel,
    build_model_timeout,
    parse_model_max_retries,
    parse_model_timeout_seconds,
)
from virtualmate.agent import (
    CompactionPolicy,
    ImageDescriber,
    Model,
    ModelImageDescriber,
    ToolResultPruningPolicy,
    TraceCaptureConfig,
    resolve_model_context_window,
)
from virtualmate.application import (
    BackgroundTaskCoordinator,
    Chat,
    MemoryConsolidationOutcome,
    ResolvedModelRuntime,
    RoleLifecycle,
    RoleMemoryLifecycle,
    SettingsLifecycle,
)
from virtualmate.conversations import AttachmentStore, Conversations
from virtualmate.inbox import EventInbox
from virtualmate.role_memory import RoleMemories, RoleMemory
from virtualmate.roles import AvatarStore, Role, Roles, WorkspaceStore
from virtualmate.settings import (
    AppSettings,
    GlobalCapabilitySettings,
    ModelProfile,
    ReasoningEffort,
    SecretVault,
)
from virtualmate.storage import DB_FILENAME, connect
from virtualmate.tasks import TaskRegistry
from virtualmate.traces import TraceStore, close_traces, open_traces_best_effort

from .fixture import FixtureModel
from .protocol import (
    AddMemory,
    CreateModel,
    CreateRole,
    DeleteMemory,
    DeleteModel,
    DesktopSettingsState,
    EnqueueInput,
    EnvModelFallbackView,
    Failure,
    ForRole,
    ForTask,
    HydrateModelSecrets,
    KeepAvatar,
    ListMemories,
    ModelProfileView,
    ModelsState,
    ModelTestResult,
    Notification,
    Params,
    RemoveAvatar,
    RemovePendingInput,
    ReplaceAvatar,
    Request,
    ResolveApproval,
    Result,
    RoleView,
    SelectModels,
    SendMessage,
    SetMemoryPinned,
    StopRun,
    Success,
    TestModelConnection,
    UpdateMemory,
    UpdateModel,
    UpdatePendingInput,
    UpdateRole,
    UpdateSettings,
)


class _CombinedRoleRunGuard:
    """将对话运行与记忆整理运行合并为统一的 RoleRunGuard，保护角色编辑与删除互斥。"""

    def __init__(self, chat: Chat, memory_lifecycle: RoleMemoryLifecycle) -> None:
        """持有聊天协调器与记忆生命周期协调器以联合查询活动运行状态。"""
        self._chat = chat
        self._memory_lifecycle = memory_lifecycle

    def has_active_run(self, role_id: str) -> bool:
        """判断指定角色是否正处于聊天回复或记忆整理之中。"""
        return self._chat.has_active_run(
            role_id
        ) or self._memory_lifecycle.has_active_consolidation(role_id)

    def clear_role_state(self, role_id: str) -> None:
        """在角色删除后委托聊天协调器清理内存中的恢复状态。"""
        self._chat.clear_role_state(role_id)


def _capture_content_enabled() -> bool:
    """从环境变量读取轨迹正文捕获开关，仅在显式设为 1 或 true 时开启。"""
    raw = os.environ.get("VIRTUALMATE_TRACE_CAPTURE_CONTENT", "")
    return raw.strip().lower() in ("1", "true")


def parse_model_vision() -> bool:
    """从环境变量 VIRTUALMATE_MODEL_VISION 解析模型视觉能力开关，默认关闭。"""
    raw = os.environ.get("VIRTUALMATE_MODEL_VISION")
    if raw is None or not raw.strip():
        return False
    normalized = raw.strip().lower()
    if normalized in ("1", "true"):
        return True
    if normalized in ("0", "false"):
        return False
    raise ValueError(
        f"VIRTUALMATE_MODEL_VISION 必须为布尔值（true/false/1/0），当前值无效：{raw!r}。"
    )


def _parse_model_context_window() -> int | None:
    """从环境变量解析可选正整数模型上下文窗口覆盖值，非法输入时抛出 ValueError。"""
    raw = os.environ.get("VIRTUALMATE_MODEL_CONTEXT_WINDOW")
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        value = int(stripped)
    except ValueError as exc:
        raise ValueError(
            f"VIRTUALMATE_MODEL_CONTEXT_WINDOW 必须为正整数，当前值无效：{raw!r}。"
        ) from exc
    if value <= 0:
        raise ValueError(
            f"VIRTUALMATE_MODEL_CONTEXT_WINDOW 必须大于 0，当前值无效：{raw!r}。"
        )
    return value


def _parse_wall_clock() -> Callable[[], datetime] | None:
    """从 VIRTUALMATE_NOW_ISO 解析可选参考时钟，并按单调偏移推进以保证同轮时间戳递增。"""
    raw = os.environ.get("VIRTUALMATE_NOW_ISO")
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    try:
        normalized = (
            f"{stripped[:-1]}+00:00" if stripped.endswith(("Z", "z")) else stripped
        )
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"VIRTUALMATE_NOW_ISO 必须为合法 ISO-8601 时间字符串，当前值无效：{raw!r}。"
        ) from exc
    anchor = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    anchor_mono = monotonic()

    def now() -> datetime:
        """返回相对参考起点单调递增的带时区参考时间。"""
        return anchor + timedelta(seconds=max(0.0, monotonic() - anchor_mono))

    return now


def _project_root_override(project_root: Path | None) -> str | None:
    """按 VIRTUALMATE_PROJECT_ROOT 解析覆盖工作区路径，未配置或不可用时返回 None。"""
    if project_root is None or not project_root.is_absolute():
        return None
    try:
        resolved = project_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_dir():
        return None
    dot_dir = resolved / ".virtualmate"
    candidate = dot_dir / "workspace"
    try:
        if dot_dir.is_symlink() or (dot_dir.exists() and not dot_dir.is_dir()):
            return None
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_dir()):
            return None
    except OSError:
        return None
    return str(candidate)


def write(message: BaseModel) -> None:
    """输出并立即刷新一行 ASCII 安全的 JSON，中文通过 JSON 转义保留。"""
    print(json.dumps(message.model_dump(mode="json"), ensure_ascii=True), flush=True)


def _role_view(
    role: Role,
    *,
    workspaces: WorkspaceStore,
    project_override: str | None,
) -> RoleView:
    """将领域角色模型转换为包含当前生效工作区路径的桌面端 RoleView。"""
    effective = (
        project_override or role.workspace_dir or str(workspaces.default_dir(role.id))
    )
    return RoleView(
        id=role.id,
        name=role.name,
        soul=role.soul,
        summary=role.summary,
        relationship=role.relationship,
        example_dialogue=role.example_dialogue,
        avatar=role.avatar,
        workspace_dir=role.workspace_dir,
        effective_workspace_dir=effective,
        created_at=role.created_at,
        updated_at=role.updated_at,
    )


def _validation_error_message(error: ValidationError) -> str:
    """从 Pydantic 校验异常提取安全的中文业务错误提示，避免回显原始输入。"""
    for item in error.errors():
        if item.get("type") == "value_error":
            ctx = item.get("ctx")
            if isinstance(ctx, dict) and isinstance(ctx.get("error"), ValueError):
                return str(ctx["error"])
    return "请求字段无效，请检查后重试。"


def _dispatch_update_memory(
    memory_lifecycle: RoleMemoryLifecycle, update: UpdateMemory
) -> RoleMemory:
    """依据请求中实际显式提供的字段调用记忆更新，区分未传与显式清空过期时间。"""
    has_expires = "expires_at" in update.model_fields_set
    has_ttl = "ttl_days" in update.model_fields_set
    if has_expires and has_ttl:
        return memory_lifecycle.update(
            update.role_id,
            update.memory_id,
            update.text,
            category=update.category,
            keywords=update.keywords,
            pinned=update.pinned,
            expires_at=update.expires_at,
            ttl_days=update.ttl_days,
        )
    if has_expires:
        return memory_lifecycle.update(
            update.role_id,
            update.memory_id,
            update.text,
            category=update.category,
            keywords=update.keywords,
            pinned=update.pinned,
            expires_at=update.expires_at,
        )
    if has_ttl:
        return memory_lifecycle.update(
            update.role_id,
            update.memory_id,
            update.text,
            category=update.category,
            keywords=update.keywords,
            pinned=update.pinned,
            ttl_days=update.ttl_days,
        )
    return memory_lifecycle.update(
        update.role_id,
        update.memory_id,
        update.text,
        category=update.category,
        keywords=update.keywords,
        pinned=update.pinned,
    )


def _default_openai_client_factory(
    base_url: str, api_key: str, read_timeout: float
) -> AsyncOpenAI:
    """按给定服务地址、密钥与读取超时构造关闭 SDK 重试的 AsyncOpenAI 客户端。"""
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        timeout=build_model_timeout(read_timeout),
        max_retries=0,
    )


type _ClientCacheKey = tuple[str, str, float]
type _ModelCacheKey = tuple[str, str | None, str, ReasoningEffort, float, int]


class DesktopModelRuntimeManager:
    """动态解析桌面模型运行时（UI 配置优先、无配置回退环境变量、Fixture 隔离）并缓存与回收客户端。"""

    def __init__(
        self,
        get_settings: Callable[[], GlobalCapabilitySettings],
        secret_vault: SecretVault,
        *,
        fixture_model: Model | None = None,
        fallback_model: Model | None = None,
        env_model_name: str | None = None,
        env_context_window: int | None = None,
        env_vision_enabled: bool = False,
        read_timeout: float | None = None,
        max_retries: int | None = None,
        client_factory: Callable[[str, str, float], AsyncOpenAI] | None = None,
    ) -> None:
        """绑定全局设置读取器、内存凭据库、可选测试替代模型与环境默认参数。"""
        self._get_settings = get_settings
        self._secret_vault = secret_vault
        self._fixture_model = fixture_model
        self._fallback_model = fallback_model
        self._env_model_name = env_model_name
        self._env_context_window = env_context_window
        self._env_vision_enabled = env_vision_enabled
        self._read_timeout = read_timeout
        self._max_retries = max_retries
        self._client_factory = (
            client_factory
            if client_factory is not None
            else _default_openai_client_factory
        )
        self._clients_by_slot: dict[str, tuple[_ClientCacheKey, AsyncOpenAI]] = {}
        self._retired_clients: list[AsyncOpenAI] = []
        self._models_by_slot: dict[str, tuple[_ModelCacheKey, OpenAIChatModel]] = {}

    def _get_or_create_client(
        self,
        slot_id: str,
        *,
        base_url: str,
        api_key: str | None,
        read_timeout: float,
    ) -> AsyncOpenAI | None:
        """按槽位缓存 AsyncOpenAI 客户端，凭据或地址变更时将旧客户端移入退役回收池。"""
        if api_key is None:
            existing = self._clients_by_slot.pop(slot_id, None)
            if existing is not None:
                self._retired_clients.append(existing[1])
            return None
        cache_key: _ClientCacheKey = (base_url, api_key, read_timeout)
        existing = self._clients_by_slot.get(slot_id)
        if existing is not None:
            if existing[0] == cache_key:
                return existing[1]
            self._retired_clients.append(existing[1])
        client = self._client_factory(base_url, api_key, read_timeout)
        self._clients_by_slot[slot_id] = (cache_key, client)
        return client

    def _get_or_create_openai_model(
        self,
        *,
        slot_id: str,
        base_url: str,
        api_key: str | None,
        model_id: str,
        reasoning_effort: ReasoningEffort,
        read_timeout: float,
        max_retries: int,
    ) -> OpenAIChatModel:
        """按槽位与完整参数缓存 OpenAIChatModel 实例，配置变更时刷新实例。"""
        model_key: _ModelCacheKey = (
            base_url,
            api_key,
            model_id,
            reasoning_effort,
            read_timeout,
            max_retries,
        )
        existing = self._models_by_slot.get(slot_id)
        if existing is not None and existing[0] == model_key:
            return existing[1]
        client = self._get_or_create_client(
            slot_id,
            base_url=base_url,
            api_key=api_key,
            read_timeout=read_timeout,
        )
        model = OpenAIChatModel(
            client,
            model_id,
            max_retries=max_retries,
            reasoning_effort=reasoning_effort,
        )
        self._models_by_slot[slot_id] = (model_key, model)
        return model

    def create_probe_client(
        self, base_url: str, api_key: str, read_timeout: float
    ) -> AsyncOpenAI:
        """为连接测试构造独立临时异步客户端，复用注入的客户端工厂以便测试替换传输层。"""
        return self._client_factory(base_url, api_key, read_timeout)

    def resolve(self) -> ResolvedModelRuntime:
        """解析当前生效的模型、上下文窗口、裁剪/压缩策略与视觉开关。"""
        if self._fixture_model is not None:
            fixture_name = self._env_model_name or "fixture"
            window = (
                self._env_context_window
                if self._env_context_window is not None
                else resolve_model_context_window(fixture_name)
            )
            return ResolvedModelRuntime(
                model=self._fixture_model,
                model_name=fixture_name,
                context_window_tokens=window,
                compaction_policy=CompactionPolicy.for_model(
                    fixture_name, context_window_tokens=window
                ),
                vision_enabled=self._env_vision_enabled,
                pruning_policy=ToolResultPruningPolicy.for_model(
                    fixture_name, context_window_tokens=window
                ),
            )

        settings = self._get_settings()
        if settings.models:
            profile = next(
                (
                    item
                    for item in settings.models
                    if item.id == settings.active_chat_model_id
                ),
                settings.models[0],
            )
            api_key = self._secret_vault.get(profile.id)
            effective_effort: ReasoningEffort = (
                settings.reasoning_effort if profile.supports_reasoning else "off"
            )
            read_timeout = (
                self._read_timeout
                if self._read_timeout is not None
                else parse_model_timeout_seconds()
            )
            max_retries = (
                self._max_retries
                if self._max_retries is not None
                else parse_model_max_retries()
            )
            model = self._get_or_create_openai_model(
                slot_id=f"chat:{profile.id}",
                base_url=profile.base_url,
                api_key=api_key,
                model_id=profile.model_id,
                reasoning_effort=effective_effort,
                read_timeout=read_timeout,
                max_retries=max_retries,
            )
            vision_profile = (
                next(
                    (
                        item
                        for item in settings.models
                        if item.id == settings.vision_model_id and item.supports_vision
                    ),
                    None,
                )
                if settings.vision_model_id is not None
                else None
            )
            effective_vision_enabled = profile.supports_vision
            image_describer: ImageDescriber | None = None
            if vision_profile is not None and vision_profile.id != profile.id:
                vision_model = self._get_or_create_openai_model(
                    slot_id=f"vision:{vision_profile.id}",
                    base_url=vision_profile.base_url,
                    api_key=self._secret_vault.get(vision_profile.id),
                    model_id=vision_profile.model_id,
                    reasoning_effort="off",
                    read_timeout=read_timeout,
                    max_retries=max_retries,
                )
                effective_vision_enabled = False
                image_describer = ModelImageDescriber(vision_model)
            window = (
                profile.context_window
                if profile.context_window is not None
                else resolve_model_context_window(profile.model_id)
            )
            return ResolvedModelRuntime(
                model=model,
                model_name=profile.model_id,
                context_window_tokens=window,
                compaction_policy=CompactionPolicy.for_model(
                    profile.model_id, context_window_tokens=window
                ),
                vision_enabled=effective_vision_enabled,
                pruning_policy=ToolResultPruningPolicy.for_model(
                    profile.model_id, context_window_tokens=window
                ),
                image_describer=image_describer,
            )

        if self._fallback_model is not None:
            fallback_name = self._env_model_name
            window = (
                self._env_context_window
                if self._env_context_window is not None
                else resolve_model_context_window(fallback_name)
            )
            return ResolvedModelRuntime(
                model=self._fallback_model,
                model_name=fallback_name,
                context_window_tokens=window,
                compaction_policy=CompactionPolicy.for_model(
                    fallback_name, context_window_tokens=window
                ),
                vision_enabled=self._env_vision_enabled,
                pruning_policy=ToolResultPruningPolicy.for_model(
                    fallback_name, context_window_tokens=window
                ),
            )

        env_model_name = (
            self._env_model_name
            if self._env_model_name is not None
            else os.environ.get("OPENAI_MODEL", "deepseek-flash")
        )
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com")
        raw_key = os.environ.get("OPENAI_API_KEY")
        api_key = raw_key.strip() if raw_key and raw_key.strip() else None
        read_timeout = (
            self._read_timeout
            if self._read_timeout is not None
            else parse_model_timeout_seconds()
        )
        max_retries = (
            self._max_retries
            if self._max_retries is not None
            else parse_model_max_retries()
        )
        model = self._get_or_create_openai_model(
            slot_id="__env__",
            base_url=base_url,
            api_key=api_key,
            model_id=env_model_name,
            reasoning_effort="off",
            read_timeout=read_timeout,
            max_retries=max_retries,
        )
        window = (
            self._env_context_window
            if self._env_context_window is not None
            else resolve_model_context_window(env_model_name)
        )
        return ResolvedModelRuntime(
            model=model,
            model_name=env_model_name,
            context_window_tokens=window,
            compaction_policy=CompactionPolicy.for_model(
                env_model_name, context_window_tokens=window
            ),
            vision_enabled=self._env_vision_enabled,
            pruning_policy=ToolResultPruningPolicy.for_model(
                env_model_name, context_window_tokens=window
            ),
        )

    async def close(self) -> None:
        """在后端关闭、所有活动运行已收敛后安全关闭全部活跃与退役的异步模型客户端。"""
        clients_to_close: list[AsyncOpenAI] = [
            *(client for _, client in self._clients_by_slot.values()),
            *self._retired_clients,
        ]
        self._clients_by_slot.clear()
        self._retired_clients.clear()
        self._models_by_slot.clear()
        for client in clients_to_close:
            with suppress(Exception):
                await client.close()


async def serve(
    data_dir: Path,
    model: Model | None = None,
    project_root: Path | None = None,
    *,
    model_name: str | None = None,
    context_window_tokens: int | None = None,
    wall_clock: Callable[[], datetime] | None = None,
    vision_enabled: bool = False,
    read_timeout: float | None = None,
    max_retries: int | None = None,
    secret_vault: SecretVault | None = None,
    fixture_mode: bool = False,
    client_factory: Callable[[str, str, float], AsyncOpenAI] | None = None,
) -> None:
    """按项目配置注册工具与模型自适应治理策略，管理业务库与轨迹库生命周期并处理桌面请求。"""
    is_fixture = fixture_mode or isinstance(model, FixtureModel)
    vault = secret_vault if secret_vault is not None else SecretVault()
    project_override = _project_root_override(project_root)
    with closing(connect(data_dir / DB_FILENAME)) as connection:
        trace_conn, trace_sink = open_traces_best_effort(data_dir / "traces.sqlite3")
        try:
            if isinstance(trace_sink, TraceStore):
                with suppress(sqlite3.Error, OSError):
                    trace_sink.prune_expired(retention_days=90)
            roles = Roles(connection)
            avatars = AvatarStore(data_dir / "avatars")
            avatars.prune_orphans(roles.list_avatar_filenames())
            workspaces = WorkspaceStore(data_dir / "workspaces")
            attachments = AttachmentStore(data_dir / "attachments")
            conversations = Conversations(connection)
            attachments.prune_orphans(conversations.list_all_attachment_filenames())
            memories = RoleMemories(connection)
            app_settings = AppSettings(connection)
            settings_lifecycle = SettingsLifecycle(app_settings, secret_vault=vault)
            runtime_manager = DesktopModelRuntimeManager(
                settings_lifecycle.get,
                vault,
                fixture_model=model if is_fixture else None,
                fallback_model=None if is_fixture else model,
                env_model_name=model_name,
                env_context_window=context_window_tokens,
                env_vision_enabled=vision_enabled,
                read_timeout=read_timeout,
                max_retries=max_retries,
                client_factory=client_factory,
            )
            initial_runtime = runtime_manager.resolve()
            initial_pruning = (
                initial_runtime.pruning_policy
                if initial_runtime.pruning_policy is not None
                else ToolResultPruningPolicy.for_context_window(
                    initial_runtime.context_window_tokens
                )
            )

            tasks = TaskRegistry(connection)
            inbox = EventInbox(connection)
            task_coordinator = BackgroundTaskCoordinator(
                connection,
                tasks=tasks,
                inbox=inbox,
            )
            task_coordinator.reconcile_startup()

            chat = Chat(
                roles,
                conversations,
                memories,
                initial_runtime.model,
                trace_sink,
                lambda update: write(Notification(update=update)),
                settings=app_settings,
                project_root=project_root,
                workspaces=workspaces,
                model_name=initial_runtime.model_name,
                context_window_tokens=initial_runtime.context_window_tokens,
                capture=TraceCaptureConfig(capture_content=_capture_content_enabled()),
                pruning_policy=initial_pruning,
                compaction_policy=initial_runtime.compaction_policy,
                wall_clock=wall_clock,
                vision_enabled=initial_runtime.vision_enabled,
                image_describer=initial_runtime.image_describer,
                runtime_resolver=runtime_manager.resolve,
                attachments=attachments,
                task_coordinator=task_coordinator,
                inbox=inbox,
            )

            def emit_consolidation(
                outcome: MemoryConsolidationOutcome, memories_changed: bool
            ) -> None:
                """复用 Chat 通知通道向桌面端推送记忆整理结果与刷新标记。"""
                chat.emit_memory_update(
                    outcome.role_id,
                    memories_changed=memories_changed,
                    consolidation=outcome,
                )

            memory_lifecycle = RoleMemoryLifecycle(
                roles,
                memories,
                chat,
                conversations=conversations,
                model=initial_runtime.model,
                model_resolver=lambda: runtime_manager.resolve().model,
                on_run_started=chat.register_external_run,
                on_run_finished=chat.unregister_external_run,
                on_consolidation=emit_consolidation,
                on_consolidation_trace=chat.record_consolidation_trace,
                on_invalidate_memory_snapshot=chat.invalidate_memory_snapshot,
                wall_clock=wall_clock,
            )
            chat.register_close_hook(memory_lifecycle.close)
            chat.register_close_hook(runtime_manager.close)
            role_lifecycle = RoleLifecycle(
                roles,
                _CombinedRoleRunGuard(chat, memory_lifecycle),
                avatars=avatars,
                conversations=conversations,
                on_persona_updated=chat.invalidate_memory_snapshot,
                workspaces=workspaces,
                attachments=attachments,
                tasks=task_coordinator,
            )

            encryption_available = True

            def _build_models_state() -> ModelsState:
                """构造不含明文密钥的桌面模型配置状态与环境变量兜底摘要。"""
                current = settings_lifecycle.get()
                raw_env_key = os.environ.get("OPENAI_API_KEY")
                has_env_key = bool(raw_env_key and raw_env_key.strip())
                env_model = (
                    model_name
                    if model_name is not None
                    else os.environ.get("OPENAI_MODEL", "deepseek-flash")
                )
                env_base_url = os.environ.get(
                    "OPENAI_BASE_URL", "https://api.deepseek.com"
                )
                return ModelsState(
                    models=[
                        ModelProfileView(
                            id=item.id,
                            name=item.name,
                            provider=item.provider,
                            base_url=item.base_url,
                            model_id=item.model_id,
                            context_window=item.context_window,
                            supports_vision=item.supports_vision,
                            supports_reasoning=item.supports_reasoning,
                            has_api_key=vault.has_key(item.id),
                            api_key_hint=vault.hint(item.id),
                        )
                        for item in current.models
                    ],
                    active_chat_model_id=current.active_chat_model_id,
                    reasoning_effort=current.reasoning_effort,
                    vision_model_id=current.vision_model_id,
                    env_fallback=EnvModelFallbackView(
                        active=(not is_fixture)
                        and (not current.models)
                        and (model is None),
                        has_api_key=has_env_key,
                        model_id=env_model,
                        base_url=env_base_url,
                        vision_enabled=vision_enabled,
                    ),
                    encryption_available=encryption_available,
                )

            async def _run_model_test(test_req: TestModelConnection) -> ModelTestResult:
                """解析目标参数与密钥（含已水合凭据回退）并执行短超时连接探针。"""
                current = settings_lifecycle.get()
                existing = (
                    next(
                        (item for item in current.models if item.id == test_req.id),
                        None,
                    )
                    if test_req.id is not None
                    else None
                )
                if (
                    test_req.id is not None
                    and existing is None
                    and (test_req.base_url is None or test_req.model_id is None)
                ):
                    raise ValueError("模型配置不存在。")
                resolved_base_url = (
                    test_req.base_url
                    if test_req.base_url is not None
                    else (existing.base_url if existing is not None else None)
                )
                resolved_model_id = (
                    test_req.model_id
                    if test_req.model_id is not None
                    else (existing.model_id if existing is not None else None)
                )
                if resolved_base_url is None:
                    raise ValueError("请填写 Base URL。")
                if resolved_model_id is None:
                    raise ValueError("请填写模型 ID。")

                resolved_api_key: str | None
                if test_req.api_key_change == "clear":
                    resolved_api_key = None
                elif test_req.api_key is not None and test_req.api_key.strip():
                    resolved_api_key = test_req.api_key.strip()
                elif test_req.api_key_change == "replace":
                    resolved_api_key = None
                elif test_req.id is not None:
                    resolved_api_key = vault.get(test_req.id)
                else:
                    resolved_api_key = None

                probe_client: AsyncOpenAI | None = None
                if resolved_api_key is not None:
                    probe_client = runtime_manager.create_probe_client(
                        resolved_base_url,
                        resolved_api_key,
                        test_req.timeout_seconds,
                    )
                try:
                    ok, latency_ms, message = await OpenAIChatModel(
                        probe_client, resolved_model_id
                    ).test_connection(timeout_seconds=test_req.timeout_seconds)
                finally:
                    if probe_client is not None:
                        with suppress(Exception):
                            await probe_client.close()
                return ModelTestResult(ok=ok, latency_ms=latency_ms, message=message)

            async def dispatch(request: Request) -> Result:
                """按操作校验参数并调用对应业务入口，将结果交给协议层封装。"""
                nonlocal encryption_available
                match request.method:
                    case "roles.list":
                        Params.model_validate(request.params)
                        return [
                            _role_view(
                                item,
                                workspaces=workspaces,
                                project_override=project_override,
                            )
                            for item in role_lifecycle.list()
                        ]
                    case "roles.get":
                        role_item = role_lifecycle.get(
                            ForRole.model_validate(request.params).role_id
                        )
                        return _role_view(
                            role_item,
                            workspaces=workspaces,
                            project_override=project_override,
                        )
                    case "roles.create":
                        role = CreateRole.model_validate(request.params)
                        created_role = role_lifecycle.create(
                            role.name,
                            role.soul,
                            summary=role.summary,
                            relationship=role.relationship,
                            example_dialogue=role.example_dialogue,
                            avatar_base64=role.avatar_base64,
                            workspace_dir=role.workspace_dir,
                        )
                        return _role_view(
                            created_role,
                            workspaces=workspaces,
                            project_override=project_override,
                        )
                    case "roles.update":
                        role_update = UpdateRole.model_validate(request.params)
                        avatar_action: Literal["keep", "remove", "replace"]
                        avatar_base64: str | None
                        match role_update.avatar:
                            case KeepAvatar():
                                avatar_action = "keep"
                                avatar_base64 = None
                            case RemoveAvatar():
                                avatar_action = "remove"
                                avatar_base64 = None
                            case ReplaceAvatar(base64=encoded):
                                avatar_action = "replace"
                                avatar_base64 = encoded
                            case _:
                                assert_never(role_update.avatar)
                        if "workspace_dir" in role_update.model_fields_set:
                            updated_role = role_lifecycle.update(
                                role_update.role_id,
                                name=role_update.name,
                                soul=role_update.soul,
                                summary=role_update.summary,
                                relationship=role_update.relationship,
                                example_dialogue=role_update.example_dialogue,
                                avatar_action=avatar_action,
                                avatar_base64=avatar_base64,
                                workspace_dir=role_update.workspace_dir,
                            )
                        else:
                            updated_role = role_lifecycle.update(
                                role_update.role_id,
                                name=role_update.name,
                                soul=role_update.soul,
                                summary=role_update.summary,
                                relationship=role_update.relationship,
                                example_dialogue=role_update.example_dialogue,
                                avatar_action=avatar_action,
                                avatar_base64=avatar_base64,
                            )
                        return _role_view(
                            updated_role,
                            workspaces=workspaces,
                            project_override=project_override,
                        )
                    case "roles.delete":
                        await role_lifecycle.delete_async(
                            ForRole.model_validate(request.params).role_id
                        )
                        return None
                    case "messages.list":
                        role_id = ForRole.model_validate(request.params).role_id
                        roles.get(role_id)
                        return conversations.entries_for_role(role_id)
                    case "chat.history":
                        return chat.history(
                            ForRole.model_validate(request.params).role_id
                        )
                    case "chat.previews":
                        Params.model_validate(request.params)
                        return conversations.latest_previews()
                    case "chat.send":
                        message = SendMessage.model_validate(request.params)
                        if memory_lifecycle.has_active_consolidation(message.role_id):
                            raise ValueError("当前角色正在整理记忆，请等待结束。")
                        return chat.send(
                            message.role_id,
                            message.text,
                            images=[(img.base64, img.label) for img in message.images],
                        )
                    case "chat.enqueue":
                        enqueue_req = EnqueueInput.model_validate(request.params)
                        return chat.enqueue_input(
                            enqueue_req.role_id,
                            enqueue_req.text,
                            mode=enqueue_req.mode,
                        )
                    case "chat.pending_update":
                        pending_update_req = UpdatePendingInput.model_validate(
                            request.params
                        )
                        return chat.update_pending_input(
                            pending_update_req.role_id,
                            pending_update_req.input_id,
                            text=pending_update_req.text,
                            mode=pending_update_req.mode,
                        )
                    case "chat.pending_remove":
                        pending_remove_req = RemovePendingInput.model_validate(
                            request.params
                        )
                        return chat.remove_pending_input(
                            pending_remove_req.role_id,
                            pending_remove_req.input_id,
                        )
                    case "chat.pending_resume":
                        resume_req = ForRole.model_validate(request.params)
                        return chat.resume_pending_inputs(resume_req.role_id)
                    case "chat.continue":
                        choice = ForRole.model_validate(request.params)
                        if memory_lifecycle.has_active_consolidation(choice.role_id):
                            raise ValueError("当前角色正在整理记忆，请等待结束。")
                        return chat.start(choice.role_id, recovery="continue")
                    case "chat.retry":
                        choice = ForRole.model_validate(request.params)
                        if memory_lifecycle.has_active_consolidation(choice.role_id):
                            raise ValueError("当前角色正在整理记忆，请等待结束。")
                        return chat.start(choice.role_id, recovery="retry")
                    case "chat.stop":
                        chat.stop(StopRun.model_validate(request.params).run_id)
                        return None
                    case "chat.resolve_approval":
                        approval = ResolveApproval.model_validate(request.params)
                        chat.resolve_approval(
                            approval.role_id,
                            approval.run_id,
                            approval.approval_id,
                            approval.decision,
                            approval.reason,
                        )
                        return None
                    case "chat.pending_approvals":
                        Params.model_validate(request.params)
                        return chat.pending_approvals()
                    case "tasks.list":
                        role_id = ForRole.model_validate(request.params).role_id
                        roles.get(role_id)
                        return list(task_coordinator.list_views_for_role(role_id))
                    case "tasks.get":
                        task_req = ForTask.model_validate(request.params)
                        roles.get(task_req.role_id)
                        return task_coordinator.get_task_view(
                            task_req.role_id, task_req.task_id
                        )
                    case "tasks.stop":
                        stop_task_req = ForTask.model_validate(request.params)
                        roles.get(stop_task_req.role_id)
                        await task_coordinator.stop_task(
                            stop_task_req.role_id, stop_task_req.task_id
                        )
                        return task_coordinator.get_task_view(
                            stop_task_req.role_id, stop_task_req.task_id
                        )
                    case "settings.get":
                        Params.model_validate(request.params)
                        return DesktopSettingsState(
                            settings=settings_lifecycle.get(),
                            project_root_override=project_override,
                        )
                    case "settings.update":
                        settings_req = UpdateSettings.model_validate(request.params)
                        current_settings = settings_lifecycle.get()
                        next_max_requests = (
                            settings_req.max_model_requests
                            if "max_model_requests" in settings_req.model_fields_set
                            else current_settings.max_model_requests
                        )
                        updated_settings = settings_lifecycle.update(
                            GlobalCapabilitySettings(
                                allowed_directories=tuple(
                                    settings_req.allowed_directories
                                ),
                                workspace_read_enabled=settings_req.workspace_read_enabled,
                                workspace_write_enabled=settings_req.workspace_write_enabled,
                                web_enabled=settings_req.web_enabled,
                                host_command_enabled=settings_req.host_command_enabled,
                                models=current_settings.models,
                                active_chat_model_id=current_settings.active_chat_model_id,
                                reasoning_effort=current_settings.reasoning_effort,
                                vision_model_id=current_settings.vision_model_id,
                                max_model_requests=next_max_requests,
                            )
                        )
                        return DesktopSettingsState(
                            settings=updated_settings,
                            project_root_override=project_override,
                        )
                    case "models.state":
                        Params.model_validate(request.params)
                        return _build_models_state()
                    case "models.create":
                        create_req = CreateModel.model_validate(request.params)
                        new_profile = ModelProfile(
                            id=create_req.id or uuid4().hex,
                            name=create_req.name,
                            provider=create_req.provider,
                            base_url=create_req.base_url,
                            model_id=create_req.model_id,
                            context_window=create_req.context_window,
                            supports_vision=create_req.supports_vision,
                            supports_reasoning=create_req.supports_reasoning,
                        )
                        settings_lifecycle.create_model(
                            new_profile,
                            api_key=create_req.api_key,
                        )
                        return _build_models_state()
                    case "models.update":
                        update_req = UpdateModel.model_validate(request.params)
                        updated_profile = ModelProfile(
                            id=update_req.id,
                            name=update_req.name,
                            provider=update_req.provider,
                            base_url=update_req.base_url,
                            model_id=update_req.model_id,
                            context_window=update_req.context_window,
                            supports_vision=update_req.supports_vision,
                            supports_reasoning=update_req.supports_reasoning,
                        )
                        settings_lifecycle.update_model(
                            updated_profile,
                            api_key_change=update_req.api_key_change,
                            api_key=update_req.api_key,
                        )
                        return _build_models_state()
                    case "models.delete":
                        delete_req = DeleteModel.model_validate(request.params)
                        settings_lifecycle.delete_model(delete_req.id)
                        return _build_models_state()
                    case "models.select":
                        select_req = SelectModels.model_validate(request.params)
                        settings_lifecycle.select_models(
                            active_chat_model_id=select_req.active_chat_model_id,
                            reasoning_effort=select_req.reasoning_effort,
                            vision_model_id=select_req.vision_model_id,
                            fields=select_req.model_fields_set,
                        )
                        return _build_models_state()
                    case "models.test":
                        test_req = TestModelConnection.model_validate(request.params)
                        return await _run_model_test(test_req)
                    case "models.hydrate_secrets":
                        hydrate_req = HydrateModelSecrets.model_validate(request.params)
                        vault.hydrate(
                            hydrate_req.secrets,
                            replace=hydrate_req.replace,
                        )
                        encryption_available = hydrate_req.encryption_available
                        return None
                    case "memories.list":
                        query_params = ListMemories.model_validate(request.params)
                        return memory_lifecycle.list(
                            query_params.role_id,
                            status=query_params.status,
                            category=query_params.category,
                            query=query_params.query,
                        )
                    case "memories.maintenance":
                        return memory_lifecycle.maintenance_state(
                            ForRole.model_validate(request.params).role_id
                        )
                    case "memories.add":
                        addition = AddMemory.model_validate(request.params)
                        return memory_lifecycle.add(
                            addition.role_id,
                            addition.text,
                            category=addition.category,
                            keywords=addition.keywords,
                            pinned=addition.pinned,
                            expires_at=addition.expires_at,
                            ttl_days=addition.ttl_days,
                        )
                    case "memories.update":
                        update = UpdateMemory.model_validate(request.params)
                        return _dispatch_update_memory(memory_lifecycle, update)
                    case "memories.set_pinned":
                        pin_req = SetMemoryPinned.model_validate(request.params)
                        return memory_lifecycle.set_pinned(
                            pin_req.role_id, pin_req.memory_id, pin_req.pinned
                        )
                    case "memories.archive":
                        archive_req = DeleteMemory.model_validate(request.params)
                        return memory_lifecycle.archive(
                            archive_req.role_id, archive_req.memory_id
                        )
                    case "memories.restore":
                        restore_req = DeleteMemory.model_validate(request.params)
                        return memory_lifecycle.restore(
                            restore_req.role_id, restore_req.memory_id
                        )
                    case "memories.delete":
                        deletion = DeleteMemory.model_validate(request.params)
                        memory_lifecycle.delete(deletion.role_id, deletion.memory_id)
                        return None
                    case "memories.consolidate":
                        consolidate_req = ForRole.model_validate(request.params)
                        return memory_lifecycle.start_consolidation(
                            consolidate_req.role_id
                        )
                    case "memories.consolidate_cancel":
                        cancel_req = StopRun.model_validate(request.params)
                        memory_lifecycle.cancel_consolidation(cancel_req.run_id)
                        return None
                assert_never(request.method)

            try:
                while line := await asyncio.to_thread(sys.stdin.readline):
                    request_id = None
                    try:
                        raw = json.loads(line)
                        if isinstance(raw, dict) and type(raw.get("id")) is int:
                            request_id = raw["id"]
                        request = Request.model_validate(raw)
                        response: Success | Failure = Success(
                            id=request.id, result=await dispatch(request)
                        )
                    except ValidationError as error:
                        response = Failure(
                            id=request_id, error=_validation_error_message(error)
                        )
                    except json.JSONDecodeError:
                        response = Failure(
                            id=request_id, error="请求字段无效，请检查后重试。"
                        )
                    except ValueError as error:
                        response = Failure(id=request_id, error=str(error))
                    except (sqlite3.Error, OSError):
                        response = Failure(
                            id=request_id,
                            error="本次操作失败，请检查本机数据目录后重试。",
                        )
                    write(response)
            finally:
                await chat.close()
        finally:
            if trace_conn is not None:
                close_traces(trace_conn)


async def run(data_dir: Path) -> None:
    """读取环境配置选择模型与上下文窗口，并管理动态模型运行时与客户端生命周期。"""
    mode = os.environ.get("VIRTUALMATE_MODEL_MODE")
    context_window_tokens = _parse_model_context_window()
    wall_clock = _parse_wall_clock()
    vision_enabled = parse_model_vision()
    project_root = os.environ.get("VIRTUALMATE_PROJECT_ROOT")
    resolved_project = Path(project_root) if project_root else None
    if mode in ("fixture", "fixture-error", "fixture-controlled"):
        port = (
            int(os.environ["VIRTUALMATE_MODEL_FIXTURE_PORT"])
            if mode == "fixture-controlled"
            else None
        )
        await serve(
            data_dir,
            FixtureModel(mode, port),
            resolved_project,
            model_name="fixture",
            context_window_tokens=context_window_tokens,
            wall_clock=wall_clock,
            vision_enabled=vision_enabled,
            fixture_mode=True,
        )
        return
    read_timeout = parse_model_timeout_seconds()
    max_retries = parse_model_max_retries()
    await serve(
        data_dir,
        None,
        resolved_project,
        context_window_tokens=context_window_tokens,
        wall_clock=wall_clock,
        vision_enabled=vision_enabled,
        read_timeout=read_timeout,
        max_retries=max_retries,
    )


def main() -> None:
    """解析桌面端传入的数据目录并启动异步服务。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.data_dir))


if __name__ == "__main__":
    main()
