"""纯同步零 I/O 权限策略求值器：依次执行 1A 前置校验与循环熔断、1B 不可绕过 D11 核心底线、1C 审批判定。"""

import json
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from pathlib import Path
from uuid import uuid4

from pydantic import JsonValue, ValidationError

from .._redaction import scrub_text
from ..tool import MAX_INTENT_CHARS as MAX_INTENT_CHARS
from ..tool import CapabilityDomain, RiskLevel, Tool, format_validation_error
from ..tools.spawn import SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS, SPAWN_TOOL
from .models import (
    Allow,
    ApprovalDetails,
    Deny,
    DenyCode,
    PolicyDecision,
    RequireApproval,
    RunPermissionPolicy,
    RunSecurityState,
)
from .path_guard import (
    RELATIVE_WITHOUT_WORKSPACE_ERROR,
    check_url_ssrf_precheck,
    check_workspace_path,
    is_in_trusted_write_zone,
    normalize_url,
    resolve_fs_path,
    resolve_workspace_cwd,
)
from .shell_guard import check_shell_command

WORKSPACE_PATH_TOOLS: frozenset[str] = frozenset(
    {
        "list_dir",
        "glob",
        "grep",
        "read_file",
        "write_file",
        "edit_file",
        "delete_file",
    }
)
_DOT_ALLOWED_TOOLS: frozenset[str] = frozenset({"list_dir", "glob", "grep"})
MAX_CONSECUTIVE_TOOL_FAILURES = 4
_DOMAIN_ORDER: dict[CapabilityDomain, int] = {
    "core": 0,
    "memory": 1,
    "workspace_read": 2,
    "workspace_write": 3,
    "web": 4,
    "host_command": 5,
}
_CANONICAL_TOOL_ORDER: dict[str, int] = {
    "get_local_time": 0,
    "task_output": 1,
    "task_stop": 2,
    "tool_search": 3,
    "search_memories": 0,
    "search_history": 1,
    "save_memory": 2,
    "archive_memory": 3,
    "list_dir": 0,
    "glob": 1,
    "read_file": 2,
    "grep": 3,
    "write_file": 0,
    "edit_file": 1,
    "delete_file": 2,
    "web_search": 0,
    "web_fetch": 1,
    "bash": 0,
}
_SPAWN_DOMAIN_RANK = 6
_NON_COMMAND_SPAWN_DOMAINS: frozenset[CapabilityDomain] = frozenset(
    {"workspace_read", "workspace_write", "web"}
)
SPAWN_EXPOSURE_DOMAINS: frozenset[CapabilityDomain] = (
    _NON_COMMAND_SPAWN_DOMAINS | frozenset({"host_command"})
)


def is_spawn_permitted(policy: RunPermissionPolicy) -> bool:
    """判定运行策略是否启用了有效子代理前置能力域（仅开 host_command 时须配工作区）。"""
    if policy.enabled_domains & _NON_COMMAND_SPAWN_DOMAINS:
        return True
    return (
        "host_command" in policy.enabled_domains and policy.workspace_root is not None
    )


def spawn_grants_host_command(profile: str, policy: RunPermissionPolicy) -> bool:
    """判定指定 spawn profile 在当前父策略下是否向子代理授予预授权本机命令执行能力。"""
    return (
        profile in ("scripting", "general")
        and "host_command" in policy.enabled_domains
        and policy.workspace_root is not None
    )


def should_expose_tool_search(permitted_tools: Sequence[Tool]) -> bool:
    """当且仅当已授权工具集合中存在至少 1 枚延迟加载工具时返回 True。"""
    return any(not tool.metadata.always_on for tool in permitted_tools)


def _tool_sort_rank(tool: Tool) -> tuple[int, int]:
    """返回工具在规范域序中的 (域序, 域内序)；spawn 固定位于全部内置域之后以稳固前缀缓存。"""
    name = tool.definition.name
    if name == SPAWN_TOOL:
        return (_SPAWN_DOMAIN_RANK, 0)
    return (
        _DOMAIN_ORDER.get(tool.metadata.domain, 99),
        _CANONICAL_TOOL_ORDER.get(name, 999),
    )


def extract_and_strip_intent(
    arguments: Mapping[str, JsonValue],
) -> tuple[dict[str, JsonValue], str | None, bool]:
    """提取、脱敏并剥离可选展示字段 intent（上限 60 字符），返回 (剩余参数, 意图, 是否合法)。"""
    stripped = dict(arguments)
    if "intent" not in stripped:
        return stripped, None, True
    raw_intent = stripped.pop("intent")
    if raw_intent is None:
        return stripped, None, True
    if not isinstance(raw_intent, str):
        return stripped, None, False
    cleaned = scrub_text(raw_intent.strip())
    return stripped, (cleaned[:MAX_INTENT_CHARS] if cleaned else None), True


def check_core_invariants(
    tool_name: str,
    normalized_args: Mapping[str, JsonValue],
    workspace_root: Path | None,
    *,
    intent: str | None = None,
    host_command_preapproved: bool = False,
) -> tuple[dict[str, JsonValue], Deny | None]:
    """执行 D11 不可绕过核心硬底线校验：敏感路径、恢复区屏蔽、cwd、灾难/挂死命令与 SSRF 预检。"""
    updated = dict(normalized_args)

    if tool_name in WORKSPACE_PATH_TOOLS:
        allow_dot = tool_name in _DOT_ALLOWED_TOOLS
        raw_path = updated.get("path", "." if allow_dot else "")
        if not isinstance(raw_path, str):
            return updated, Deny(
                reason="工具参数无效：path 必须是字符串。",
                error_type="invalid_args",
                code="invalid_args",
                intent=intent,
            )
        if tool_name == "delete_file":
            normalized_path, path_error = check_workspace_path(
                raw_path, allow_dot=False
            )
            if path_error is not None or normalized_path is None:
                return updated, Deny(
                    reason=path_error or "工作区路径未通过安全检查。",
                    error_type="denied",
                    code="sensitive_path",
                    intent=intent,
                )
            if "path" in updated:
                updated["path"] = normalized_path
            return updated, None

        resolved_path, path_error = resolve_fs_path(
            raw_path, workspace_root, allow_dot=allow_dot
        )
        if path_error is not None or resolved_path is None:
            deny_code: DenyCode = (
                "workspace_unconfigured"
                if path_error == RELATIVE_WITHOUT_WORKSPACE_ERROR
                else "sensitive_path"
            )
            return updated, Deny(
                reason=path_error or "目标路径未通过安全检查。",
                error_type="denied",
                code=deny_code,
                intent=intent,
            )
        return updated, None

    if tool_name == "bash":
        if host_command_preapproved and updated.get("background") is True:
            return updated, Deny(
                reason="子代理预授权模式下不允许启动后台异步命令。",
                error_type="invalid_args",
                code="invalid_args",
                intent=intent,
            )
        raw_command = updated.get("command")
        raw_cwd = updated.get("cwd")
        if (
            not isinstance(raw_command, str)
            or not raw_command.strip()
            or "\0" in raw_command
        ):
            return updated, Deny(
                reason="工具参数无效：command 不能为空且不能包含 NUL 字节。",
                error_type="invalid_args",
                code="invalid_args",
                intent=intent,
            )
        if workspace_root is None or not isinstance(raw_cwd, str):
            return updated, Deny(
                reason="命令工作目录必须是工作区内已存在的目录。",
                error_type="denied",
                code="invalid_cwd",
                intent=intent,
            )
        resolved_cwd = resolve_workspace_cwd(workspace_root, raw_cwd)
        if resolved_cwd is None:
            return updated, Deny(
                reason="命令工作目录必须是工作区内已存在的目录。",
                error_type="denied",
                code="invalid_cwd",
                intent=intent,
            )
        updated["cwd"] = str(resolved_cwd)
        violation = check_shell_command(raw_command, workspace_root)
        if violation is not None:
            code: DenyCode = (
                "catastrophic_command"
                if violation.code == "catastrophic_command"
                else "interactive_command"
            )
            return updated, Deny(
                reason=violation.reason,
                error_type="denied",
                code=code,
                intent=intent,
            )
        return updated, None

    if tool_name == "web_fetch":
        raw_url = updated.get("url")
        if not isinstance(raw_url, str):
            return updated, Deny(
                reason="工具参数无效：url 必须是字符串。",
                error_type="invalid_args",
                code="invalid_args",
                intent=intent,
            )
        normalized_url, ssrf_error = check_url_ssrf_precheck(raw_url)
        if ssrf_error is not None or normalized_url is None:
            return updated, Deny(
                reason=ssrf_error or "URL 被 SSRF 安全策略拦截。",
                error_type="denied",
                code="ssrf_blocked",
                intent=intent,
            )
        updated["url"] = normalized_url
        return updated, None

    return updated, None


def _spawn_granted_capabilities(
    profile: str, policy: RunPermissionPolicy | None
) -> tuple[str, ...]:
    """生成指定 spawn profile 实际授予子代理的能力清单摘要，供启动前审批卡片展示。"""
    if policy is None:
        return ("预授权同步本机命令（bash）",)
    domains = policy.enabled_domains
    capabilities: list[str] = []
    if "workspace_read" in domains:
        capabilities.append("工作区只读（list_dir/glob/read_file/grep）")
    if "workspace_write" in domains and profile in ("scripting", "general"):
        capabilities.append("工作区写入（write_file/edit_file，禁用 delete_file）")
    if (
        "host_command" in domains
        and policy.workspace_root is not None
        and profile in ("scripting", "general")
    ):
        capabilities.append("预授权同步本机命令（bash）")
    if "web" in domains and profile == "general":
        capabilities.append("公开网页检索与抓取（web_search/web_fetch）")
    if "memory" in domains:
        capabilities.append("记忆与历史只读（search_memories/search_history）")
    if "core" in domains:
        capabilities.append("基础核心（get_local_time）")
    return tuple(capabilities)


def _build_approval_display(
    tool_name: str,
    normalized_args: Mapping[str, JsonValue],
    workspace_root: Path | None = None,
    *,
    policy: RunPermissionPolicy | None = None,
) -> tuple[str, dict[str, JsonValue]]:
    """构造审批卡片的高亮原始高风险参数快照与简要摘要。"""
    if tool_name == SPAWN_TOOL:
        profile = str(normalized_args.get("profile") or "research")
        task = str(normalized_args.get("task", ""))
        preview = task if len(task) <= 48 else f"{task[:45]}..."
        is_background = normalized_args.get("background") is True
        timeout_value = normalized_args.get("timeout")
        if timeout_value is None and is_background:
            timeout_value = SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS
        capabilities: list[JsonValue] = list(
            _spawn_granted_capabilities(profile, policy)
        )
        mode = "后台异步（不阻塞对话）" if is_background else "同步执行"
        spawn_display: dict[str, JsonValue] = {
            "profile": profile,
            "mode": mode,
            "task": task,
            "workspace": str(workspace_root) if workspace_root is not None else "",
            "capabilities": capabilities,
            "timeout": timeout_value,
        }
        if is_background:
            spawn_display["background"] = True
            return (
                f"在后台启动子代理（{profile}，含本机命令权限）：{preview}",
                spawn_display,
            )
        return f"启动子代理（{profile}，含本机命令权限）：{preview}", spawn_display
    if tool_name == "bash":
        command = str(normalized_args.get("command", ""))
        preview = command if len(command) <= 48 else f"{command[:45]}..."
        is_background = normalized_args.get("background") is True
        timeout_value = normalized_args.get("timeout")
        if timeout_value is None and is_background:
            timeout_value = 1800.0
        elif timeout_value is None:
            timeout_value = 0
        display: dict[str, JsonValue] = {
            "command": normalized_args.get("command", ""),
            "cwd": normalized_args.get("cwd", ""),
            "timeout": timeout_value,
        }
        if is_background:
            display["background"] = True
            display["mode"] = "后台异步（不阻塞对话）"
            return f"在后台启动本机命令：{preview}", display
        return f"执行本机命令：{preview}", display
    if tool_name == "delete_file":
        path = str(normalized_args.get("path", ""))
        return f"软删除文件至恢复区：{path}", {"path": path}
    if tool_name in ("write_file", "edit_file"):
        raw_path = str(normalized_args.get("path", ""))
        resolved_target, _ = resolve_fs_path(raw_path, workspace_root, allow_dot=False)
        display_path = str(resolved_target) if resolved_target is not None else raw_path
        verb = "写入工作区外文件" if tool_name == "write_file" else "编辑工作区外文件"
        return f"{verb}：{display_path}", {"path": display_path}
    if tool_name == "web_search":
        query = str(normalized_args.get("query", ""))
        return f"联网搜索：{query}", {"query": query}
    if tool_name == "web_fetch":
        url = str(normalized_args.get("url", ""))
        return f"抓取外部网页：{url}", {"url": url}
    return f"执行工具：{tool_name}", dict(normalized_args)


def _canonicalize_args_for_loop_guard(
    tool_name: str,
    args_with_defaults: Mapping[str, JsonValue],
    workspace_root: Path | None,
) -> dict[str, JsonValue]:
    """补齐默认值并归一化路径、cwd 实际路径与 URL，生成稳定的循环检测参数快照。"""
    canonical = dict(args_with_defaults)
    if tool_name in WORKSPACE_PATH_TOOLS:
        raw_path = canonical.get("path")
        if isinstance(raw_path, str):
            if tool_name == "delete_file":
                normalized_path, _ = check_workspace_path(raw_path, allow_dot=False)
                canonical["path"] = (
                    normalized_path
                    if normalized_path is not None
                    else raw_path.replace("\\", "/")
                )
            else:
                allow_dot = tool_name in _DOT_ALLOWED_TOOLS
                resolved_path, _ = resolve_fs_path(
                    raw_path, workspace_root, allow_dot=allow_dot
                )
                canonical["path"] = (
                    str(resolved_path)
                    if resolved_path is not None
                    else raw_path.replace("\\", "/")
                )
    elif tool_name == "bash":
        raw_cwd = canonical.get("cwd")
        if isinstance(raw_cwd, str) and workspace_root is not None:
            resolved_cwd = resolve_workspace_cwd(workspace_root, raw_cwd)
            if resolved_cwd is not None:
                canonical["cwd"] = str(resolved_cwd)
    elif tool_name == "web_fetch":
        raw_url = canonical.get("url")
        if isinstance(raw_url, str):
            normalized = normalize_url(raw_url)
            if normalized is not None:
                canonical["url"] = normalized
    return canonical


def evaluate_decision(
    tool_name: str,
    tool_call_id: str,
    arguments: Mapping[str, JsonValue],
    tools: Mapping[str, Tool],
    policy: RunPermissionPolicy,
    security: RunSecurityState = RunSecurityState(),
    *,
    loaded_tool_names: AbstractSet[str] | None = None,
) -> tuple[PolicyDecision, RunSecurityState]:
    """按 1A（登记/意图剥离/Schema/循环熔断）-> 1B（不可绕过底线）-> 1C（审批判定）纯同步求值。"""
    tool = tools.get(tool_name)
    if tool is None:
        return (
            Deny(
                reason=f"未知工具：{tool_name}。",
                error_type="denied",
                code="unknown_tool",
            ),
            security,
        )

    if tool.metadata.source == "external" and not policy.allow_external_tools:
        return (
            Deny(
                reason=f"当前运行未授权调用外部工具：{tool_name}。",
                error_type="denied",
                code="external_disabled",
            ),
            security,
        )

    if tool.metadata.domain not in policy.enabled_domains:
        return (
            Deny(
                reason=f"当前未启用能力域 {tool.metadata.domain}，不允许调用 {tool_name}。",
                error_type="denied",
                code="domain_disabled",
            ),
            security,
        )

    if tool_name == SPAWN_TOOL and not is_spawn_permitted(policy):
        return (
            Deny(
                reason="当前未启用有效工作区读写、网页或本机命令能力域，不允许调用 spawn。",
                error_type="denied",
                code="domain_disabled",
            ),
            security,
        )

    if (
        not tool.metadata.always_on
        and loaded_tool_names is not None
        and tool_name not in loaded_tool_names
    ):
        return (
            Deny(
                reason=(
                    f"工具 {tool_name} 尚未加载，"
                    f"请先调用 tool_search(query='select:{tool_name}') 解锁后再使用。"
                ),
                error_type="denied",
                code="tool_not_loaded",
            ),
            security,
        )

    workspace_root = policy.workspace_root
    if (
        tool_name == "delete_file" or tool.metadata.domain == "host_command"
    ) and workspace_root is None:
        return (
            Deny(
                reason=f"未配置工作区目录，不允许调用工具 {tool_name}。",
                error_type="denied",
                code="workspace_unconfigured",
            ),
            security,
        )

    stripped_args, intent, intent_valid = extract_and_strip_intent(arguments)
    if not intent_valid:
        return (
            Deny(
                reason="工具参数无效：intent 必须是字符串。",
                error_type="invalid_args",
                code="invalid_args",
            ),
            security,
        )

    schema_cls = tool.input_model
    if schema_cls is not None:
        try:
            validated = schema_cls.model_validate(stripped_args)
        except ValidationError as exc:
            return (
                Deny(
                    reason=format_validation_error(exc, stripped_args),
                    error_type="invalid_args",
                    code="invalid_args",
                    intent=intent,
                ),
                security,
            )
        normalized_args: dict[str, JsonValue] = validated.model_dump(exclude_unset=True)
        args_for_signature: Mapping[str, JsonValue] = validated.model_dump()
    else:
        normalized_args = stripped_args
        args_for_signature = stripped_args

    canonical_args = _canonicalize_args_for_loop_guard(
        tool_name, args_for_signature, workspace_root
    )
    canonical_args_json = json.dumps(
        canonical_args,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    next_security = security.record_call_signature(tool_name, canonical_args_json)
    if next_security.consecutive_repeats >= 4:
        return (
            Deny(
                reason=(
                    f"工具 {tool_name} 已连续 {next_security.consecutive_repeats} 次以完全相同参数重复调用，"
                    "已熔断本次工具循环并转为收尾回复。"
                ),
                error_type="denied",
                code="loop_guard",
                intent=intent,
                finalize_turn=True,
            ),
            next_security,
        )
    if next_security.consecutive_repeats == 3:
        return (
            Deny(
                reason=(
                    f"检测到工具 {tool_name} 连续第 3 次以完全相同参数重复调用；"
                    "请更换策略、修改参数或直接向用户说明情况。"
                ),
                error_type="denied",
                code="loop_guard",
                intent=intent,
                finalize_turn=False,
            ),
            next_security,
        )

    final_args, invariant_deny = check_core_invariants(
        tool_name,
        normalized_args,
        workspace_root,
        intent=intent,
        host_command_preapproved=policy.host_command_preapproved,
    )
    if invariant_deny is not None:
        return invariant_deny, next_security

    spawn_profile = (
        str(args_for_signature.get("profile", "research"))
        if tool_name == SPAWN_TOOL
        else ""
    )
    is_spawn_cmd_approval = tool_name == SPAWN_TOOL and spawn_grants_host_command(
        spawn_profile, policy
    )
    skip_bash_approval = tool_name == "bash" and policy.host_command_preapproved
    needs_approval = tool.metadata.source == "external" or (
        tool.metadata.requires_approval_always and not skip_bash_approval
    )
    if not needs_approval and is_spawn_cmd_approval:
        needs_approval = True
    if not needs_approval and tool_name in ("write_file", "edit_file"):
        raw_path = str(final_args.get("path", ""))
        resolved_target, _ = resolve_fs_path(raw_path, workspace_root, allow_dot=False)
        if resolved_target is None or not is_in_trusted_write_zone(
            resolved_target, workspace_root, policy.allowed_directories
        ):
            needs_approval = True
    if not needs_approval and tool_name == "web_search" and next_security.local_tainted:
        needs_approval = True
    if not needs_approval and tool_name == "web_fetch":
        target_url = str(final_args.get("url", ""))
        allowed_by_user = target_url in policy.user_provided_urls
        allowed_by_search = (
            not next_security.local_tainted
            and target_url in next_security.search_result_urls
        )
        if next_security.tainted and not allowed_by_user and not allowed_by_search:
            needs_approval = True

    if not needs_approval:
        return Allow(normalized_args=final_args, intent=intent), next_security

    display_args = args_for_signature if tool_name == SPAWN_TOOL else final_args
    summary, display = _build_approval_display(
        tool_name, display_args, workspace_root=workspace_root, policy=policy
    )
    if next_security.local_tainted:
        sources_text = ", ".join(next_security.taint_sources) or "local_workspace"
        taint_warning: str | None = (
            f"本轮已接触本地工作区或命令输出（来源：{sources_text}），请核对原始参数后再授权以防数据外泄。"
        )
    elif next_security.tainted:
        taint_warning = f"本轮已读取外部或工作区不可信内容（来源：{', '.join(next_security.taint_sources)}），请核对原始参数后再授权。"
    else:
        taint_warning = None
    if (
        is_spawn_cmd_approval
        and spawn_profile == "general"
        and "web" in policy.enabled_domains
    ):
        combo_warning = (
            "高风险能力组合（general）：本次启动审批将同时授予子代理预授权本机命令（bash）与公开网页（web）能力，"
            "子代理内命令将免逐次审批直接执行；请确认任务目标与工作区范围后再授权。"
        )
        taint_warning = (
            f"{combo_warning}\n{taint_warning}"
            if taint_warning is not None
            else combo_warning
        )
    approval_domain: CapabilityDomain = (
        "host_command" if is_spawn_cmd_approval else tool.metadata.domain
    )
    approval_risk_level: RiskLevel = (
        "L3" if is_spawn_cmd_approval else tool.metadata.risk_level
    )
    details = ApprovalDetails(
        approval_id=uuid4().hex,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        domain=approval_domain,
        risk_level=approval_risk_level,
        source=tool.metadata.source,
        summary=summary,
        display=display,
        tainted=next_security.tainted,
        taint_warning=taint_warning,
        claimed_intent=intent,
    )
    return (
        RequireApproval(
            normalized_args=final_args,
            details=details,
            intent=intent,
        ),
        next_security,
    )


def should_trip_consecutive_failures(security: RunSecurityState) -> bool:
    """判断单次运行内的连续工具失败次数是否达到熔断阈值。"""
    return security.consecutive_failures >= MAX_CONSECUTIVE_TOOL_FAILURES


def default_permission_policy(
    tools: Sequence[Tool],
    *,
    user_provided_urls: frozenset[str] = frozenset(),
) -> RunPermissionPolicy:
    """为未显式传入策略的调用方从已注册内置工具推导安全的向后兼容运行策略。"""
    workspace_roots = [tool.workspace for tool in tools if tool.workspace is not None]
    workspace_root = workspace_roots[0] if workspace_roots else None
    domains: set[CapabilityDomain] = {"core", "memory"}
    for tool in tools:
        if tool.metadata.source != "builtin":
            continue
        if (
            tool.definition.name == "delete_file"
            or tool.metadata.domain == "host_command"
        ) and tool.workspace is None:
            continue
        domains.add(tool.metadata.domain)
    return RunPermissionPolicy(
        enabled_domains=frozenset(domains),
        workspace_root=workspace_root,
        user_provided_urls=user_provided_urls,
        allow_external_tools=False,
    )


def filter_permitted_tools(
    tools: Sequence[Tool],
    policy: RunPermissionPolicy,
) -> tuple[Tool, ...]:
    """按冻结策略过滤工具并按固定规范域序与常驻优先级排序，确保前缀缓存稳定。"""
    permitted: list[tuple[tuple[int, int, int, int], Tool]] = []
    seen_names: set[str] = set()
    for index, tool in enumerate(tools):
        name = tool.definition.name
        if name in seen_names:
            continue
        if tool.metadata.source == "external" and not policy.allow_external_tools:
            continue
        if tool.metadata.domain not in policy.enabled_domains:
            continue
        if name == SPAWN_TOOL and not is_spawn_permitted(policy):
            continue
        if (
            name == "delete_file" or tool.metadata.domain == "host_command"
        ) and policy.workspace_root is None:
            continue
        seen_names.add(name)
        domain_rank, tool_rank = _tool_sort_rank(tool)
        sort_key = (
            0 if tool.metadata.always_on else 1,
            domain_rank,
            tool_rank,
            index,
        )
        permitted.append((sort_key, tool))
    permitted.sort(key=lambda item: item[0])
    return tuple(tool for _, tool in permitted)
