"""构造 bash 子进程的最小剥离环境，移除云/AI/Git/包管理器凭据与注入变量。"""

import os
import re
from collections.abc import Mapping

_EXACT_STRIPPED_VARS: frozenset[str] = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GITLAB_TOKEN",
        "NPM_TOKEN",
        "SSH_AUTH_SOCK",
        "BASH_ENV",
        "ENV",
        "LD_PRELOAD",
        "NODE_OPTIONS",
        "API_KEY",
        "SECRET",
        "TOKEN",
        "PASSWORD",
        "PASSWD",
    }
)
_PREFIX_STRIPPED_VARS: tuple[str, ...] = (
    "OPENAI_",
    "ANTHROPIC_",
    "AZURE_",
    "AWS_",
    "GOOGLE_",
    "PYPI_",
    "VIRTUALMATE_",
    "DYLD_",
)
_SUFFIX_STRIPPED_VARS: tuple[str, ...] = (
    "_API_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
)
_SECRET_SEGMENT_RE = re.compile(r"(?:^|_)SECRET(?:_|$)")


def _should_strip_env_var(name: str) -> bool:
    """判断环境变量名是否命中凭据或进程注入拒绝清单（大小写不敏感）。"""
    upper = name.upper()
    if upper in _EXACT_STRIPPED_VARS:
        return True
    if upper.startswith(_PREFIX_STRIPPED_VARS):
        return True
    if upper.endswith(_SUFFIX_STRIPPED_VARS):
        return True
    return bool(_SECRET_SEGMENT_RE.search(upper))


def build_minimal_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """保留平台运行必需的基础变量，剥离敏感凭据与注入变量并禁用 Git 交互提示。"""
    source = os.environ if base_env is None else base_env
    cleaned = {
        key: value for key, value in source.items() if not _should_strip_env_var(key)
    }
    cleaned["GIT_TERMINAL_PROMPT"] = "0"
    return cleaned
