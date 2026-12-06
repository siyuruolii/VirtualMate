"""投影全局运行权限策略、解析角色工作区根目录与信任目录白名单并按固定规范序装配单次运行工具。"""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from virtualmate.agent import (
    TOOL_SEARCH_TOOL,
    BackgroundTaskPort,
    CapabilityDomain,
    HistoryReader,
    ImageDescriber,
    MemoryStore,
    Model,
    RunPermissionPolicy,
    SubagentRecorded,
    Tool,
    TraceCaptureConfig,
    bash_tool,
    check_url_ssrf_precheck,
    create_spawn_tool,
    extract_user_urls,
    filter_permitted_tools,
    is_spawn_permitted,
    local_time_tool,
    memory_tools,
    should_expose_spawn,
    should_expose_tool_search,
    task_output_tool,
    task_stop_tool,
    tool_search_tool,
    web_tools,
    workspace_read_tools,
    workspace_write_tools,
)
from virtualmate.messages import (
    ContextMessage,
    SystemEventMessage,
    ToolResultMessage,
    UserMessage,
)
from virtualmate.roles import WorkspaceStore
from virtualmate.settings import GlobalCapabilitySettings

from ._memory_adapters import _latest_user_text, _merge_turn_tools


@dataclass(frozen=True)
class _AssembledTurnPolicy:
    """封装单次运行冻结的规范序工具列表、权限策略与初始污点/搜索白名单状态。"""

    tools: tuple[Tool, ...]
    policy: RunPermissionPolicy
    initial_tainted: bool
    initial_local_tainted: bool = False
    initial_search_result_urls: frozenset[str] = frozenset()


def _resolve_existing_directory(path: Path) -> Path | None:
    """校验路径是否为当前可访问的绝对目录，失败时返回 None。"""
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_dir():
        return None
    return resolved


def _resolve_project_workspace(project_root: Path) -> Path | None:
    """按 VIRTUALMATE_PROJECT_ROOT 规则解析 <root>/.virtualmate/workspace；目录无效时返回 None。"""
    resolved_project = _resolve_existing_directory(project_root)
    if resolved_project is None:
        return None
    dot_dir = resolved_project / ".virtualmate"
    candidate = dot_dir / "workspace"
    try:
        if dot_dir.is_symlink() or (dot_dir.exists() and not dot_dir.is_dir()):
            return None
        if candidate.is_symlink() or (candidate.exists() and not candidate.is_dir()):
            return None
    except OSError:
        return None
    return candidate


def resolve_workspace_root(
    *,
    project_root: Path | None = None,
    role_id: str | None = None,
    role_workspace_dir: str | None = None,
    workspaces: WorkspaceStore | None = None,
) -> Path | None:
    """按「project_root/.virtualmate/workspace > 角色自定义工作区 > 角色默认工作区 > None」解析工作区根路径。"""
    if project_root is not None:
        return _resolve_project_workspace(project_root)
    if role_workspace_dir is not None:
        return _resolve_existing_directory(Path(role_workspace_dir))
    if workspaces is not None and role_id is not None:
        try:
            default_dir = workspaces.ensure_default(role_id)
        except (ValueError, OSError):
            return None
        return _resolve_existing_directory(default_dir)
    return None


def resolve_allowed_directories(
    global_settings: GlobalCapabilitySettings,
) -> tuple[Path, ...]:
    """解析全局信任目录白名单中当前存在且可访问的目录并保持去重顺序。"""
    resolved_dirs: list[Path] = []
    seen: set[str] = set()
    for raw_dir in global_settings.allowed_directories:
        resolved = _resolve_existing_directory(Path(raw_dir))
        if resolved is None:
            continue
        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)
        resolved_dirs.append(resolved)
    return tuple(resolved_dirs)


def compute_effective_domains(
    global_settings: GlobalCapabilitySettings,
    workspace_root: Path | None,
) -> frozenset[CapabilityDomain]:
    """计算全局总开关与工作区可用性的有效能力域集合；仅 host_command 强依赖工作区。"""
    effective: set[CapabilityDomain] = {"core", "memory"}
    if global_settings.workspace_read_enabled:
        effective.add("workspace_read")
    if global_settings.workspace_write_enabled:
        effective.add("workspace_write")
    if global_settings.web_enabled:
        effective.add("web")
    if global_settings.host_command_enabled and workspace_root is not None:
        effective.add("host_command")
    return frozenset(effective)


def analyze_history_security_since_last_user(
    history: Sequence[ContextMessage],
) -> tuple[bool, bool, frozenset[str]]:
    """分析最新用户消息之后的系统事件与已落盘工具结果，返回 (tainted, local_tainted, search_result_urls)。"""
    initial_tainted = False
    initial_local_tainted = False
    search_urls: set[str] = set()
    for message in reversed(history):
        if isinstance(message, UserMessage):
            break
        if isinstance(message, SystemEventMessage):
            if message.trust == "workspace" or message.local_tainted:
                initial_tainted = True
                initial_local_tainted = True
            elif message.trust == "external":
                initial_tainted = True
            for event_url in message.result_urls:
                normalized_url, ssrf_error = check_url_ssrf_precheck(event_url)
                if ssrf_error is None and normalized_url is not None:
                    search_urls.add(normalized_url)
            continue
        if not isinstance(message, ToolResultMessage):
            continue
        trust = message.metadata.get("content_trust")
        untrusted_flag = message.metadata.get("untrusted") is True
        explicit_local = message.metadata.get("local_tainted") is True
        if untrusted_flag or explicit_local or trust in ("workspace", "external"):
            initial_tainted = True
            if explicit_local or trust == "workspace" or trust is None:
                initial_local_tainted = True
        if not message.is_error and message.name in ("web_search", "spawn", "explore"):
            raw_urls = message.metadata.get("result_urls")
            if isinstance(raw_urls, list):
                for raw_url in raw_urls:
                    if isinstance(raw_url, str):
                        normalized_url, ssrf_error = check_url_ssrf_precheck(raw_url)
                        if ssrf_error is None and normalized_url is not None:
                            search_urls.add(normalized_url)
    return initial_tainted, initial_local_tainted, frozenset(search_urls)


def has_untrusted_history_since_last_user(history: Sequence[ContextMessage]) -> bool:
    """检查最新用户消息之后是否已有不可信系统事件或工具结果，用于续跑继承污点。"""
    tainted, _, _ = analyze_history_security_since_last_user(history)
    return tainted


def extract_latest_user_urls(
    history: Sequence[ContextMessage],
    *,
    latest_user_text: str | None = None,
) -> frozenset[str]:
    """仅从本轮最新一条 UserMessage 提取并规范化 URL 集合。"""
    prompt = (
        latest_user_text if latest_user_text is not None else _latest_user_text(history)
    )
    if not prompt:
        return frozenset()
    return extract_user_urls(prompt)


def assemble_turn_tools(
    *,
    global_settings: GlobalCapabilitySettings,
    project_root: Path | None,
    memory_store: MemoryStore,
    history_reader: HistoryReader,
    history: Sequence[ContextMessage],
    role_id: str | None = None,
    role_workspace_dir: str | None = None,
    workspaces: WorkspaceStore | None = None,
    latest_user_text: str | None = None,
    extra_tools: tuple[Tool, ...] = (),
    subagent_model: Model | None = None,
    on_subagent: Callable[[SubagentRecorded], None] | None = None,
    trace_capture: TraceCaptureConfig | None = None,
    wall_clock: Callable[[], datetime] | None = None,
    vision_enabled: bool = False,
    image_describer: ImageDescriber | None = None,
    background_port: BackgroundTaskPort | None = None,
    allow_background_spawn: bool = True,
    conversation_id: str | None = None,
    origin_run_id: str | None = None,
) -> _AssembledTurnPolicy:
    """投影全局权限策略，并按固定规范顺序装配本次运行允许的全部内置工具（含条件自动暴露 spawn）。"""
    workspace_root = resolve_workspace_root(
        project_root=project_root,
        role_id=role_id,
        role_workspace_dir=role_workspace_dir,
        workspaces=workspaces,
    )
    allowed_directories = resolve_allowed_directories(global_settings)
    enabled_domains = compute_effective_domains(global_settings, workspace_root)
    user_urls = extract_latest_user_urls(history, latest_user_text=latest_user_text)
    policy = RunPermissionPolicy(
        enabled_domains=enabled_domains,
        workspace_root=workspace_root,
        allowed_directories=allowed_directories,
        user_provided_urls=user_urls,
        allow_external_tools=False,
    )

    assembled: list[Tool] = []
    if "core" in enabled_domains:
        assembled.append(local_time_tool(now=wall_clock))
    if "memory" in enabled_domains:
        assembled.extend(memory_tools(memory_store, history_reader))
    if "workspace_read" in enabled_domains:
        assembled.extend(
            workspace_read_tools(
                workspace_root,
                vision_enabled=vision_enabled,
                image_describer=image_describer,
            )
        )
    if "workspace_write" in enabled_domains:
        assembled.extend(workspace_write_tools(workspace_root))
    if "web" in enabled_domains:
        assembled.extend(web_tools())
    if "host_command" in enabled_domains and workspace_root is not None:
        assembled.append(bash_tool(workspace_root, background_port=background_port))
    has_spawn = subagent_model is not None and is_spawn_permitted(policy)
    if background_port is not None and (
        "host_command" in enabled_domains
        or has_spawn
        or bool(background_port.list_tasks(limit=1))
    ):
        assembled.extend(
            (task_output_tool(background_port), task_stop_tool(background_port))
        )

    merged = _merge_turn_tools(tuple(assembled), extra_tools)
    if subagent_model is not None and should_expose_spawn(policy):
        merged = _merge_turn_tools(
            merged,
            (
                create_spawn_tool(
                    model=subagent_model,
                    parent_tools=merged,
                    parent_policy=policy,
                    configured_max_model_requests=global_settings.max_model_requests,
                    on_subagent=on_subagent,
                    capture=trace_capture,
                    background_port=background_port,
                    allow_background=allow_background_spawn,
                    role_id=role_id,
                    conversation_id=conversation_id,
                    origin_run_id=origin_run_id,
                ),
            ),
        )
    permitted_tools = filter_permitted_tools(merged, policy)
    if should_expose_tool_search(permitted_tools):
        if (
            not any(
                tool.definition.name == TOOL_SEARCH_TOOL for tool in permitted_tools
            )
            and "core" in policy.enabled_domains
        ):
            merged = _merge_turn_tools(merged, (tool_search_tool(),))
            permitted_tools = filter_permitted_tools(merged, policy)
    elif any(tool.definition.name == TOOL_SEARCH_TOOL for tool in permitted_tools):
        permitted_tools = tuple(
            tool for tool in permitted_tools if tool.definition.name != TOOL_SEARCH_TOOL
        )
    initial_tainted, initial_local_tainted, initial_search_urls = (
        analyze_history_security_since_last_user(history)
    )
    return _AssembledTurnPolicy(
        tools=permitted_tools,
        policy=policy,
        initial_tainted=initial_tainted,
        initial_local_tainted=initial_local_tainted,
        initial_search_result_urls=initial_search_urls,
    )
