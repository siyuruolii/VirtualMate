"""纯同步 shell 命令安全分析器：拦截灾难性破坏命令与非交互挂死命令（含子 shell 递归解包）。"""

import re
from base64 import b64decode
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

_MAX_SUBSHELL_DEPTH = 8
_FORK_BOMB_RE = re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;?\s*:")
_DRIVE_ROOT_RE = re.compile(r"^[a-zA-Z]:[/\\]*$")
_BLOCK_DEVICE_RE = re.compile(
    r"^(?:/dev/(?:sd[a-z0-9]*|hd[a-z0-9]*|vd[a-z0-9]*|nvme[0-9a-z]*|disk[0-9a-z]*|mmcblk[0-9a-z]*)|\\\\\.\\physicaldrive\d*)$",
    re.IGNORECASE,
)
_POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ash", "ksh"})
_POWERSHELL_BINS = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_CMD_BINS = frozenset({"cmd", "cmd.exe"})
_WRAPPER_PREFIXES = frozenset({"env", "command", "time", "nohup", "nice"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_ENV_ARG_FLAGS = frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"})
_NICE_ARG_FLAGS = frozenset({"-n", "--adjustment"})
_ATTACHED_REDIRECT_RE = re.compile(r"^(?:[0-9]*|&)>>?(.+)$")
_CMD_SWITCH_ARGS = frozenset({"/s", "/q", "/f", "/p", "/s/q", "/f/s/q"})
_SYSTEM_CRITICAL_ROOTS = frozenset(
    {
        "/",
        "/*",
        "/.",
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/boot",
        "/lib",
        "/lib64",
        "/var",
        "/system",
        "c:\\windows",
        "c:/windows",
        "c:\\program files",
        "c:/program files",
        "c:\\program files (x86)",
        "c:/program files (x86)",
    }
)
_HOME_ALIASES = frozenset(
    {
        "~",
        "~/",
        "~/*",
        "$home",
        "${home}",
        "$env:userprofile",
        "%userprofile%",
        "%homedrive%%homepath%",
        ".",
        "./",
        ".\\",
        "./*",
        "..",
        "../",
        "..\\",
        "*",
    }
)
_FORMAT_DESTRUCTIVE_VERBS = frozenset(
    {"mkfs", "mke2fs", "fdisk", "parted", "gdisk", "sfdisk", "wipefs", "diskpart"}
)


@dataclass(frozen=True)
class ShellGuardViolation:
    """描述命令护栏命中结果：包含拒绝分类码与可自愈提示文案。"""

    code: str
    reason: str


def _split_segments(command: str) -> list[str]:
    """在引号与括号外按命令分隔符切分多段 shell 命令。"""
    segments: list[str] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        ch = command[index]
        if quote is not None:
            current.append(ch)
            if ch == "\\" and quote == '"' and index + 1 < length:
                index += 1
                current.append(command[index])
            elif ch == quote:
                quote = None
            index += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
            index += 1
            continue

        if ch == "\\" and index + 1 < length:
            current.append(ch)
            current.append(command[index + 1])
            index += 2
            continue

        if ch in (";", "\n", "|"):
            if ch == "|" and index + 1 < length and command[index + 1] == "|":
                index += 2
            else:
                index += 1
            seg = "".join(current).strip()
            if seg:
                segments.append(seg)
            current.clear()
            continue

        if ch == "&":
            prev_char = command[index - 1] if index > 0 else ""
            if prev_char == ">":
                current.append(ch)
                index += 1
                continue
            if index + 1 < length and command[index + 1] == "&":
                index += 2
            else:
                index += 1
            seg = "".join(current).strip()
            if seg:
                segments.append(seg)
            current.clear()
            continue

        current.append(ch)
        index += 1

    tail = "".join(current).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_command_substitutions(command: str) -> list[str]:
    """提取非单引号区（含双引号与未加引号区）中的 $(...) 与反引号子命令片段以便递归校验。"""
    nested: list[str] = []
    index = 0
    length = len(command)
    in_single = False
    in_double = False
    while index < length:
        ch = command[index]
        if in_single:
            if ch == "'":
                in_single = False
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            index += 2
            continue
        if in_double:
            if ch == '"':
                in_double = False
                index += 1
                continue
        else:
            if ch == "'":
                in_single = True
                index += 1
                continue
            if ch == '"':
                in_double = True
                index += 1
                continue
        if ch == "$" and index + 1 < length and command[index + 1] == "(":
            depth = 1
            start = index + 2
            cursor = start
            sub_quote: str | None = None
            while cursor < length and depth > 0:
                c = command[cursor]
                if sub_quote is not None:
                    if c == "\\" and sub_quote == '"' and cursor + 1 < length:
                        cursor += 2
                        continue
                    if c == sub_quote:
                        sub_quote = None
                elif c == "\\" and cursor + 1 < length:
                    cursor += 2
                    continue
                elif c in ("'", '"'):
                    sub_quote = c
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                cursor += 1
            if depth == 0:
                inner = command[start : cursor - 1].strip()
                if inner:
                    nested.append(inner)
                index = cursor
                continue
        if ch == "`":
            end = index + 1
            while end < length:
                if command[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                if command[end] == "`":
                    break
                end += 1
            if end < length:
                inner = command[index + 1 : end].strip()
                if inner:
                    nested.append(inner)
                index = end + 1
                continue
        index += 1
    return nested


def _tokenize_segment(segment: str) -> list[str]:
    """将单段命令拆分为词元，保留简单引号剥离而不丢失 Windows 反斜杠。"""
    tokens: list[str] = []
    current: list[str] = []
    quote: str | None = None
    has_token = False
    index = 0
    length = len(segment)
    while index < length:
        ch = segment[index]
        if quote is not None:
            if (
                ch == "\\"
                and quote == '"'
                and index + 1 < length
                and segment[index + 1] in ('"', "\\")
            ):
                index += 1
                current.append(segment[index])
            elif ch == quote:
                quote = None
            else:
                current.append(ch)
            index += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            has_token = True
            index += 1
            continue

        if ch.isspace():
            if has_token or current:
                tokens.append("".join(current))
                current.clear()
                has_token = False
            index += 1
            continue

        prefix = "".join(current)
        if ch == ">" and (not prefix or prefix == "&" or prefix.isdigit()):
            current.append(ch)
            if index + 1 < length and segment[index + 1] == ">":
                current.append(">")
                index += 2
            else:
                index += 1
            tokens.append("".join(current))
            current.clear()
            has_token = False
            continue

        current.append(ch)
        has_token = True
        index += 1

    if has_token or current:
        tokens.append("".join(current))
    return tokens


def _base_command_name(token: str) -> str:
    """提取命令词元的基础可执行名称（忽略路径前缀并统一小写）。"""
    cleaned = token.strip()
    if "\\" in cleaned:
        return PureWindowsPath(cleaned).name.lower()
    return PurePosixPath(cleaned).name.lower()


def _is_catastrophic_target(raw_target: str, workspace_root: Path | None) -> bool:
    """判断路径参数是否指向系统根、盘符根、用户主目录或工作区根目录（含冗余斜杠与 /* 通配）。"""
    stripped = raw_target.strip()
    if not stripped:
        return False
    slash_norm = re.sub(r"/+", "/", stripped.replace("\\", "/"))
    if _DRIVE_ROOT_RE.match(stripped) or _DRIVE_ROOT_RE.match(slash_norm):
        return True
    base = slash_norm.rstrip("/")
    while base.endswith(("/*", "/.")):
        base = base[:-2].rstrip("/")
    if not base and slash_norm.startswith("/"):
        return True
    lowered_raw = stripped.lower()
    lowered_base = base.lower()
    if (
        lowered_raw in _SYSTEM_CRITICAL_ROOTS
        or lowered_raw in _HOME_ALIASES
        or lowered_base in _SYSTEM_CRITICAL_ROOTS
        or lowered_base in _HOME_ALIASES
    ):
        return True
    if workspace_root is not None:
        normalized_ws = (
            re.sub(r"/+", "/", str(workspace_root).replace("\\", "/"))
            .rstrip("/")
            .lower()
        )
        if lowered_base == normalized_ws:
            return True
    return False


def _has_recursive_flag_posix(tokens: list[str]) -> bool:
    """判断 POSIX rm 参数列表是否包含递归删除标志。"""
    for token in tokens:
        if token == "--":
            break
        if token == "--recursive":
            return True
        if (
            token.startswith("-")
            and not token.startswith("--")
            and ("r" in token[1:] or "R" in token[1:])
        ):
            return True
    return False


def _extract_subshell_payloads(tokens: list[str]) -> list[str]:
    """从 sh/bash/zsh/cmd/powershell 包装调用中提取内层命令文本用于递归分析。"""
    if not tokens:
        return []
    verb = _base_command_name(tokens[0])
    payloads: list[str] = []
    if verb in _POSIX_SHELLS:
        for index, token in enumerate(tokens[1:], start=1):
            if token == "--":
                break
            if token == "-c" or (
                token.startswith("-")
                and not token.startswith("--")
                and "c" in token[1:]
            ):
                if index + 1 < len(tokens):
                    payloads.append(tokens[index + 1])
                break
        return payloads

    if verb in _CMD_BINS:
        for index, token in enumerate(tokens[1:], start=1):
            if token.lower() in ("/c", "/k"):
                if index + 1 < len(tokens):
                    payloads.append(" ".join(tokens[index + 1 :]))
                break
        return payloads

    if verb in _POWERSHELL_BINS:
        for index, token in enumerate(tokens[1:], start=1):
            lowered = token.lower()
            if lowered in ("-command", "-c"):
                if index + 1 < len(tokens):
                    payloads.append(" ".join(tokens[index + 1 :]))
                break
            if lowered in ("-encodedcommand", "-enc", "-ec"):
                if index + 1 < len(tokens):
                    try:
                        decoded = b64decode(tokens[index + 1], validate=True).decode(
                            "utf-16-le", errors="strict"
                        )
                        payloads.append(decoded)
                    except (ValueError, UnicodeDecodeError):
                        pass
                break
        return payloads
    return payloads


def _check_segment_catastrophic(
    tokens: list[str], workspace_root: Path | None
) -> str | None:
    """检查单段词元是否构成磁盘格式化、裸设备写入或根目录/工作区递归删除。"""
    if not tokens:
        return None

    for index, token in enumerate(tokens):
        if token in (
            ">",
            ">>",
            "1>",
            "1>>",
            "2>",
            "2>>",
            "&>",
            "&>>",
        ) and index + 1 < len(tokens):
            if _BLOCK_DEVICE_RE.match(tokens[index + 1]):
                return f"禁止向原始块设备写入数据：{tokens[index + 1]}"
        elif (match := _ATTACHED_REDIRECT_RE.match(token)) is not None:
            target = match.group(1)
            if _BLOCK_DEVICE_RE.match(target):
                return f"禁止向原始块设备写入数据：{target}"

    verb = _base_command_name(tokens[0])
    args = tokens[1:]

    if verb in _FORMAT_DESTRUCTIVE_VERBS or verb.startswith("mkfs."):
        return f"禁止执行高危磁盘/分区格式化命令：{verb}"

    if verb == "format" and any(
        _DRIVE_ROOT_RE.match(arg)
        or _BLOCK_DEVICE_RE.match(arg)
        or arg.lower().startswith("/fs:")
        for arg in args
    ):
        return "禁止执行磁盘格式化命令 format。"

    if verb == "cipher" and any(arg.lower().startswith("/w:") for arg in args):
        return "禁止执行擦除磁盘空闲空间的 cipher /w 命令。"

    if verb == "dd" and any(
        arg.lower().startswith("of=") and _BLOCK_DEVICE_RE.match(arg[3:])
        for arg in args
    ):
        return "禁止使用 dd 向原始块设备写入数据。"

    if verb == "rm" and (
        _has_recursive_flag_posix(args)
        or any(arg.lower() == "-recurse" for arg in args)
    ):
        for arg in args:
            if not arg.startswith("-") and _is_catastrophic_target(arg, workspace_root):
                return f"禁止递归删除关键系统目录、用户主目录或工作区根目录：{arg}"

    if verb in ("remove-item", "ri", "del", "rd", "rmdir"):
        lower_args = [arg.lower() for arg in args]
        recursive = any(
            flag in ("-recurse", "-r", "/s", "/s/q")
            or (flag.startswith("-rec") and "-recurse".startswith(flag))
            for flag in lower_args
        )
        if recursive:
            for arg in args:
                if arg.startswith("-"):
                    continue
                if verb in ("del", "rd", "rmdir") and arg.lower() in _CMD_SWITCH_ARGS:
                    continue
                if _is_catastrophic_target(arg, workspace_root):
                    return f"禁止递归删除关键目录或工作区根目录：{arg}"

    if verb == "find" and "-delete" in args:
        roots = [arg for arg in args if not arg.startswith("-") and arg != "-delete"]
        if any(_is_catastrophic_target(root, workspace_root) for root in roots):
            return "禁止使用 find -delete 删除关键根目录或工作区根目录。"

    return None


def _check_segment_interactive(tokens: list[str], raw_segment: str) -> str | None:
    """检查单段词元是否会在无终端非交互环境下永久挂死，并返回可自愈提示。"""
    if not tokens:
        return None
    verb = _base_command_name(tokens[0])
    args = tokens[1:]

    if verb in ("vim", "vi", "nvim", "nano", "emacs", "pico", "ed"):
        return f"命令 {verb} 属于交互式编辑器，在非交互环境中会永久挂死；请改用 read/write/edit 工具查看或修改文件。"

    if verb in ("less", "more", "most"):
        return f"命令 {verb} 属于交互式分页器，在非交互环境中会阻塞；请改用 read 工具或 head/tail/cat 查看内容。"

    if verb in ("top", "htop", "btop", "iotop", "watch"):
        return f"命令 {verb} 属于持续交互监控程序，在非交互环境中不会退出；请改用一次性状态查询命令（如 ps、df）。"

    if verb == "crontab" and any(arg == "-e" for arg in args):
        return "crontab -e 会启动交互式编辑器并卡死；如需查看任务请改用 crontab -l。"

    if verb == "sudo" and not any(arg in ("-n", "--non-interactive") for arg in args):
        return "sudo 未指定 -n（--non-interactive），在无终端环境下会阻塞等待密码；请补充 -n 或改用无需提权的命令。"

    if verb in ("apt", "apt-get") and any(
        arg
        in (
            "install",
            "upgrade",
            "dist-upgrade",
            "full-upgrade",
            "remove",
            "purge",
            "autoremove",
        )
        for arg in args
    ):
        if not any(arg in ("-y", "--yes", "--assume-yes") for arg in args):
            return (
                f"{verb} 缺少 -y/--yes 非交互确认参数，可能卡死在确认提示；请添加 -y。"
            )

    if verb in ("dnf", "yum") and any(
        arg in ("install", "update", "upgrade", "remove", "erase", "autoremove")
        for arg in args
    ):
        if not any(arg in ("-y", "--assumeyes") for arg in args):
            return f"{verb} 缺少 -y/--assumeyes 非交互确认参数；请添加 -y。"

    if verb == "zypper" and any(
        arg in ("install", "in", "update", "up", "remove", "rm") for arg in args
    ):
        if not any(arg in ("-y", "--non-interactive") for arg in args):
            return "zypper 缺少 -y/--non-interactive 参数；请补充非交互标志。"

    if verb == "pacman" and any(arg.startswith(("-S", "-R", "-U")) for arg in args):
        if "--noconfirm" not in args:
            return "pacman 缺少 --noconfirm 非交互参数；请补充 --noconfirm。"

    if (
        verb in ("pip", "pip3")
        and "uninstall" in args
        and not any(arg in ("-y", "--yes") for arg in args)
    ):
        return f"{verb} uninstall 缺少 -y/--yes 非交互参数；请添加 -y。"

    if verb == "choco" and any(
        arg in ("install", "upgrade", "uninstall") for arg in args
    ):
        if not any(arg in ("-y", "--yes") for arg in args):
            return "choco 缺少 -y/--yes 非交互参数；请添加 -y。"

    if (
        verb == "npm"
        and "init" in args
        and not any(arg in ("-y", "--yes") for arg in args)
    ):
        return "npm init 缺少 -y/--yes 参数，会阻塞等待交互输入；请添加 -y。"

    if verb == "git":
        if "rebase" in args and any(arg in ("-i", "--interactive") for arg in args):
            return "git rebase -i 需要交互式编辑器；请使用非交互变基参数。"
        if "add" in args and any(
            arg in ("-p", "--patch", "-i", "--interactive") for arg in args
        ):
            return (
                "git add -p/-i 需要交互式输入；请指定具体文件路径执行 git add <path>。"
            )

    if verb in ("python", "python3", "py", "python.exe", "python3.exe"):
        if any(arg == "-i" for arg in args):
            return f"{verb} -i 会进入交互式 REPL 并挂死；请传入脚本路径或 -c 参数。"
        has_exec_or_info = any(
            arg in ("-c", "-m", "-", "-V", "--version", "-h", "--help")
            or arg.startswith(("-c", "-m"))
            for arg in args
        )
        has_script = any(not arg.startswith("-") for arg in args)
        if not has_exec_or_info and not has_script and "<" not in raw_segment:
            return f"无参数的 {verb} 会启动交互式 REPL 并挂死；请提供脚本路径或 -c 代码片段。"

    if verb in ("node", "node.exe"):
        if any(arg in ("-i", "--interactive") for arg in args):
            return "node -i 会进入交互式 REPL 并挂死；请提供脚本文件或 -e 代码。"
        has_exec_or_info = any(
            arg in ("-e", "--eval", "-p", "--print", "-v", "--version", "-h", "--help")
            or arg.startswith(("-e=", "--eval=", "-p=", "--print="))
            for arg in args
        )
        has_script = any(not arg.startswith("-") for arg in args)
        if not has_exec_or_info and not has_script and "<" not in raw_segment:
            return "无参数的 node 会启动交互式 REPL 并挂死；请提供脚本文件或 -e 参数。"

    if verb in ("irb", "pry", "ghci"):
        has_exec_or_info = any(
            arg in ("-e", "-v", "--version", "-h", "--help") for arg in args
        )
        has_script = any(not arg.startswith("-") for arg in args)
        if not has_exec_or_info and not has_script and "<" not in raw_segment:
            return f"无参数的 {verb} 会进入交互式 REPL 并挂死；请传入脚本或表达式参数。"

    if verb == "sqlite3":
        has_info = any(arg in ("-version", "-help") for arg in args)
        positional = [arg for arg in args if not arg.startswith("-")]
        if not has_info and len(positional) < 2 and "<" not in raw_segment:
            return '未提供 SQL 参数的 sqlite3 会进入交互式提示符并挂死；请传入 SQL 语句参数（例如 sqlite3 db.sqlite "SELECT 1;"）。'

    return None


def _unwrap_wrappers(tokens: list[str], *, include_sudo: bool = True) -> list[str]:
    """剥离环境变量赋值、分组括号及 env/command/time/nohup/nice/(可选 sudo) 包装。"""
    work = list(tokens)
    index = 0
    while index < len(work):
        stripped_prefix = work[index].lstrip("({")
        if not stripped_prefix:
            index += 1
            continue
        if stripped_prefix != work[index]:
            work[index] = stripped_prefix
        if _ENV_ASSIGN_RE.match(work[index]):
            index += 1
            continue
        verb = _base_command_name(work[index])
        if verb == "sudo":
            if not include_sudo:
                break
            index += 1
            while index < len(work) and work[index].startswith("-"):
                if work[index] in (
                    "-u",
                    "-g",
                    "-h",
                    "-p",
                    "-C",
                    "-T",
                ) and index + 1 < len(work):
                    index += 2
                else:
                    index += 1
            continue
        if verb in _WRAPPER_PREFIXES:
            index += 1
            if verb == "env":
                while index < len(work) and (
                    work[index].startswith("-") or _ENV_ASSIGN_RE.match(work[index])
                ):
                    if work[index] in _ENV_ARG_FLAGS and index + 1 < len(work):
                        index += 2
                    else:
                        index += 1
            elif verb == "nice":
                while index < len(work) and work[index].startswith("-"):
                    if work[index] in _NICE_ARG_FLAGS and index + 1 < len(work):
                        index += 2
                    else:
                        index += 1
            else:
                while index < len(work) and work[index].startswith("-"):
                    index += 1
            continue
        break

    end = len(work)
    while end > index and work[end - 1] in ("}", ")"):
        end -= 1
    result = work[index:end]
    if result:
        tail = result[-1]
        while (tail.endswith(")") and "(" not in tail) or (
            tail.endswith("}") and "{" not in tail
        ):
            tail = tail[:-1]
        if tail:
            result[-1] = tail
        else:
            result.pop()
    return result


def _inspect_command(
    command: str,
    workspace_root: Path | None,
    *,
    depth: int,
) -> ShellGuardViolation | None:
    """递归解析命令段与子 shell，优先返回灾难命令拦截，其次返回交互挂死拦截。"""
    if depth > _MAX_SUBSHELL_DEPTH:
        return ShellGuardViolation(
            code="catastrophic_command",
            reason="命令嵌套层数过深，已按安全策略拒绝执行。",
        )
    if _FORK_BOMB_RE.search(command):
        return ShellGuardViolation(
            code="catastrophic_command",
            reason="检测到高危 fork 炸弹模式，已拦截。",
        )

    interactive_hit: ShellGuardViolation | None = None
    for raw_segment in _split_segments(command):
        tokens = _tokenize_segment(raw_segment)
        if not tokens:
            continue
        # 先剥离前导环境变量赋值、括号与 env 等外层包装，再检测 sudo 是否缺少 -n
        pre_sudo_tokens = _unwrap_wrappers(tokens, include_sudo=False)
        if pre_sudo_tokens and _base_command_name(pre_sudo_tokens[0]) == "sudo":
            sudo_issue = _check_segment_interactive(pre_sudo_tokens, raw_segment)
            if sudo_issue is not None and interactive_hit is None:
                interactive_hit = ShellGuardViolation(
                    code="interactive_command", reason=sudo_issue
                )

        effective_tokens = _unwrap_wrappers(tokens, include_sudo=True)
        catastrophic_issue = _check_segment_catastrophic(
            effective_tokens, workspace_root
        )
        if catastrophic_issue is not None:
            return ShellGuardViolation(
                code="catastrophic_command", reason=catastrophic_issue
            )

        for payload in _extract_subshell_payloads(effective_tokens):
            nested_violation = _inspect_command(
                payload, workspace_root, depth=depth + 1
            )
            if nested_violation is not None:
                if nested_violation.code == "catastrophic_command":
                    return nested_violation
                if interactive_hit is None:
                    interactive_hit = nested_violation

        if interactive_hit is None:
            interactive_issue = _check_segment_interactive(
                effective_tokens, raw_segment
            )
            if interactive_issue is not None:
                interactive_hit = ShellGuardViolation(
                    code="interactive_command", reason=interactive_issue
                )

    for substitution in _extract_command_substitutions(command):
        nested_violation = _inspect_command(
            substitution, workspace_root, depth=depth + 1
        )
        if nested_violation is not None:
            if nested_violation.code == "catastrophic_command":
                return nested_violation
            if interactive_hit is None:
                interactive_hit = nested_violation

    return interactive_hit


def check_shell_command(
    command: str, workspace_root: Path | None = None
) -> ShellGuardViolation | None:
    """对 bash 工具命令文本执行不可绕过的灾难命令与非交互挂死拦截。"""
    return _inspect_command(command, workspace_root, depth=0)
