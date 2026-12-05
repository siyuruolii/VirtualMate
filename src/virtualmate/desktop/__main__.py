"""组装本机后端，通过标准输入输出处理桌面请求和推送聊天与记忆整理事件。"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from contextlib import AsyncExitStack, closing, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import Literal, assert_never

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
    Model,
    ToolResultPruningPolicy,
    TraceCaptureConfig,
)
from virtualmate.application import (
    Chat,
    MemoryConsolidationOutcome,
    RoleLifecycle,
    RoleMemoryLifecycle,
    SettingsLifecycle,
)
from virtualmate.conversations import Conversations
from virtualmate.role_memory import RoleMemories, RoleMemory
from virtualmate.roles import AvatarStore, Role, Roles, WorkspaceStore
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
from virtualmate.storage import connect
from virtualmate.traces import TraceStore, close_traces, open_traces_best_effort

from .fixture import FixtureModel
from .protocol import (
    AddMemory,
    CreateRole,
    DeleteMemory,
    DesktopSettingsState,
    Failure,
    ForRole,
    KeepAvatar,
    ListMemories,
    Notification,
    Params,
    RemoveAvatar,
    ReplaceAvatar,
    Request,
    ResolveApproval,
    Result,
    RoleView,
    SendMessage,
    SetMemoryPinned,
    StopRun,
    Success,
    UpdateMemory,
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


async def serve(
    data_dir: Path,
    model: Model,
    project_root: Path | None = None,
    *,
    model_name: str | None = None,
    context_window_tokens: int | None = None,
    wall_clock: Callable[[], datetime] | None = None,
    vision_enabled: bool = False,
) -> None:
    """按项目配置注册工具与模型自适应治理策略，管理业务库与轨迹库生命周期并处理桌面请求。"""
    pruning_policy = ToolResultPruningPolicy.for_model(
        model_name, context_window_tokens=context_window_tokens
    )
    compaction_policy = CompactionPolicy.for_model(
        model_name, context_window_tokens=context_window_tokens
    )
    project_override = _project_root_override(project_root)
    with closing(connect(data_dir / "virtualmate-v8.sqlite3")) as connection:
        trace_conn, trace_sink = open_traces_best_effort(data_dir / "traces.sqlite3")
        try:
            if isinstance(trace_sink, TraceStore):
                with suppress(sqlite3.Error, OSError):
                    trace_sink.prune_expired(retention_days=90)
            roles = Roles(connection)
            avatars = AvatarStore(data_dir / "avatars")
            avatars.prune_orphans(roles.list_avatar_filenames())
            workspaces = WorkspaceStore(data_dir / "workspaces")
            conversations = Conversations(connection)
            memories = RoleMemories(connection)
            app_settings = AppSettings(connection)
            settings_lifecycle = SettingsLifecycle(app_settings)

            chat = Chat(
                roles,
                conversations,
                memories,
                model,
                trace_sink,
                lambda update: write(Notification(update=update)),
                settings=app_settings,
                project_root=project_root,
                workspaces=workspaces,
                model_name=model_name,
                context_window_tokens=context_window_tokens,
                capture=TraceCaptureConfig(capture_content=_capture_content_enabled()),
                pruning_policy=pruning_policy,
                compaction_policy=compaction_policy,
                wall_clock=wall_clock,
                vision_enabled=vision_enabled,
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
                model=model,
                on_run_started=chat.register_external_run,
                on_run_finished=chat.unregister_external_run,
                on_consolidation=emit_consolidation,
                on_consolidation_trace=chat.record_consolidation_trace,
                on_invalidate_memory_snapshot=chat.invalidate_memory_snapshot,
                wall_clock=wall_clock,
            )
            chat.register_close_hook(memory_lifecycle.close)
            role_lifecycle = RoleLifecycle(
                roles,
                _CombinedRoleRunGuard(chat, memory_lifecycle),
                avatars=avatars,
                conversations=conversations,
                on_persona_updated=chat.invalidate_memory_snapshot,
                workspaces=workspaces,
            )

            def dispatch(request: Request) -> Result:
                """按操作校验参数并调用对应业务入口，将结果交给协议层封装。"""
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
                        role_lifecycle.delete(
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
                        return chat.start(message.role_id, text=message.text)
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
                    case "settings.get":
                        Params.model_validate(request.params)
                        return DesktopSettingsState(
                            settings=settings_lifecycle.get(),
                            project_root_override=project_override,
                        )
                    case "settings.update":
                        settings_req = UpdateSettings.model_validate(request.params)
                        updated_settings = settings_lifecycle.update(
                            GlobalCapabilitySettings(
                                allowed_directories=tuple(
                                    settings_req.allowed_directories
                                ),
                                workspace_read_enabled=settings_req.workspace_read_enabled,
                                workspace_write_enabled=settings_req.workspace_write_enabled,
                                web_enabled=settings_req.web_enabled,
                                host_command_enabled=settings_req.host_command_enabled,
                            )
                        )
                        return DesktopSettingsState(
                            settings=updated_settings,
                            project_root_override=project_override,
                        )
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
                            id=request.id, result=dispatch(request)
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
    """读取环境配置选择模型与上下文窗口，并管理真实模型客户端的生命周期。"""
    mode = os.environ.get("VIRTUALMATE_MODEL_MODE")
    context_window_tokens = _parse_model_context_window()
    wall_clock = _parse_wall_clock()
    vision_enabled = parse_model_vision()
    async with AsyncExitStack() as stack:
        model: Model
        model_name: str
        if mode in ("fixture", "fixture-error", "fixture-controlled"):
            port = (
                int(os.environ["VIRTUALMATE_MODEL_FIXTURE_PORT"])
                if mode == "fixture-controlled"
                else None
            )
            model = FixtureModel(mode, port)
            model_name = "fixture"
        else:
            model_name = os.environ.get("OPENAI_MODEL", "deepseek-flash")
            read_timeout = parse_model_timeout_seconds()
            max_retries = parse_model_max_retries()
            client = (
                await stack.enter_async_context(
                    AsyncOpenAI(
                        base_url=os.environ.get(
                            "OPENAI_BASE_URL", "https://api.deepseek.com"
                        ),
                        timeout=build_model_timeout(read_timeout),
                        max_retries=0,
                    )
                )
                if os.environ.get("OPENAI_API_KEY")
                else None
            )
            model = OpenAIChatModel(client, model_name, max_retries=max_retries)
        project_root = os.environ.get("VIRTUALMATE_PROJECT_ROOT")
        await serve(
            data_dir,
            model,
            Path(project_root) if project_root else None,
            model_name=model_name,
            context_window_tokens=context_window_tokens,
            wall_clock=wall_clock,
            vision_enabled=vision_enabled,
        )


def main() -> None:
    """解析桌面端传入的数据目录并启动异步服务。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(run(args.data_dir))


if __name__ == "__main__":
    main()
