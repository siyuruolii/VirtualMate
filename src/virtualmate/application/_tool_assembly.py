"""投影三层运行权限策略、解析工作区根目录并按固定规范序装配单次运行工具。"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from virtualmate.agent import (
    CapabilityDomain,
    HistoryReader,
    MemoryStore,
    RunPermissionPolicy,
    Tool,
    bash_tool,
    extract_user_urls,
    filter_permitted_tools,
    local_time_tool,
    memory_tools,
    web_tools,
    workspace_read_tools,
    workspace_write_tools,
)
from virtualmate.messages import Message, ToolResultMessage, UserMessage
from virtualmate.roles import RoleCapabilities
from virtualmate.settings import GlobalCapabilitySettings

from ._memory_adapters import _latest_user_text, _merge_turn_tools

_WORKSPACE_DOMAINS: frozenset[CapabilityDomain] = frozenset(
    {"workspace_read", "workspace_write", "host_command"}
)


@dataclass(frozen=True)
class _AssembledTurnPolicy:
    """封装单次运行冻结的规范序工具列表、权限策略与初始污点标记。"""

    tools: tuple[Tool, ...]
    policy: RunPermissionPolicy
    initial_tainted: bool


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
    role_capabilities: RoleCapabilities,
    global_settings: GlobalCapabilitySettings,
    project_root: Path | None,
) -> Path | None:
    """按「角色自定义 > project_root/.virtualmate/workspace > 全局默认 > None」解析工作区根路径。"""
    if role_capabilities.workspace_dir is not None:
        return _resolve_existing_directory(Path(role_capabilities.workspace_dir))
    if project_root is not None:
        return _resolve_project_workspace(project_root)
    if global_settings.default_workspace_dir is not None:
        return _resolve_existing_directory(Path(global_settings.default_workspace_dir))
    return None


def compute_effective_domains(
    role_capabilities: RoleCapabilities,
    global_settings: GlobalCapabilitySettings,
    workspace_root: Path | None,
) -> frozenset[CapabilityDomain]:
    """计算全局总开关、角色能力域与工作区可用性的严格交集。"""
    globally_allowed: set[CapabilityDomain] = {"core", "memory"}
    if global_settings.workspace_read_enabled:
        globally_allowed.add("workspace_read")
    if global_settings.workspace_write_enabled:
        globally_allowed.add("workspace_write")
    if global_settings.web_enabled:
        globally_allowed.add("web")
    if global_settings.host_command_enabled:
        globally_allowed.add("host_command")

    effective = set(role_capabilities.enabled_domains) & globally_allowed
    if workspace_root is None:
        effective -= _WORKSPACE_DOMAINS
    return frozenset(effective)


def has_untrusted_history_since_last_user(history: Sequence[Message]) -> bool:
    """检查最新用户消息之后是否已有带 untrusted=True 的已落盘工具结果，用于续跑继承污点。"""
    for message in reversed(history):
        if isinstance(message, UserMessage):
            return False
        if (
            isinstance(message, ToolResultMessage)
            and message.metadata.get("untrusted") is True
        ):
            return True
    return False


def extract_latest_user_urls(
    history: Sequence[Message],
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
    role_capabilities: RoleCapabilities,
    project_root: Path | None,
    memory_store: MemoryStore,
    history_reader: HistoryReader,
    history: Sequence[Message],
    latest_user_text: str | None = None,
    extra_tools: tuple[Tool, ...] = (),
) -> _AssembledTurnPolicy:
    """投影三层权限策略，并按固定规范顺序装配本次运行允许的全部内置工具。"""
    workspace_root = resolve_workspace_root(
        role_capabilities, global_settings, project_root
    )
    enabled_domains = compute_effective_domains(
        role_capabilities, global_settings, workspace_root
    )
    user_urls = extract_latest_user_urls(history, latest_user_text=latest_user_text)
    policy = RunPermissionPolicy(
        enabled_domains=enabled_domains,
        workspace_root=workspace_root,
        user_provided_urls=user_urls,
        allow_external_tools=False,
    )

    assembled: list[Tool] = []
    if "core" in enabled_domains:
        assembled.append(local_time_tool())
    if "memory" in enabled_domains:
        assembled.extend(memory_tools(memory_store, history_reader))
    if "workspace_read" in enabled_domains and workspace_root is not None:
        assembled.extend(workspace_read_tools(workspace_root))
    if "workspace_write" in enabled_domains and workspace_root is not None:
        assembled.extend(workspace_write_tools(workspace_root))
    if "web" in enabled_domains:
        assembled.extend(web_tools())
    if "host_command" in enabled_domains and workspace_root is not None:
        assembled.append(bash_tool(workspace_root))

    merged = _merge_turn_tools(tuple(assembled), extra_tools)
    permitted_tools = filter_permitted_tools(merged, policy)
    return _AssembledTurnPolicy(
        tools=permitted_tools,
        policy=policy,
        initial_tainted=has_untrusted_history_since_last_user(history),
    )
