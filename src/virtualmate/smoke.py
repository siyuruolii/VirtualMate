"""用固定合成对话直接运行 Agent，检查真实模型调用和 SQLite 轨迹落盘。"""

import argparse
import asyncio
import math
import os
import sys
from pathlib import Path
from typing import TextIO

import httpx
from openai import AsyncOpenAI

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    MessageEndEvent,
    RoleProfile,
    TraceCaptureConfig,
    run_observed_turn,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    UserMessage,
    message_text,
)
from virtualmate.traces import TraceStore, close_traces, connect_traces

CASE_VERSION = "role-chat/v3"
PROMPT_VERSION = "warm-role/v1"
SOUL = "你是小岚，性格温和、务实。用简短自然的中文回答，不说教。"
MESSAGES = (
    UserMessage(message_id="m1", content=(TextContent(text="我刚忙完，今天有点累。"),)),
    AssistantMessage(
        message_id="m2",
        content=(TextContent(text="辛苦了。我们可以慢慢来。"),),
        finish_reason="stop",
    ),
    UserMessage(
        message_id="m3",
        content=(TextContent(text="我只想花五分钟放松一下，你建议我做什么？"),),
    ),
)


def _safe_print(text: str, *, stream: TextIO | None = None) -> None:
    """安全输出控制台文本，遇到 cp1252 等非 UTF-8 编码限制时使用反斜杠转义回退。"""
    target = sys.stdout if stream is None else stream
    encoding = getattr(target, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        safe_text = text.encode(encoding, errors="backslashreplace").decode(encoding)
        print(safe_text, file=target)
    else:
        print(text, file=target)


def _parse_model_timeout_seconds() -> float:
    """从环境变量解析模型读取超时秒数（正浮点数，默认 90.0）。"""
    raw = os.environ.get("VIRTUALMATE_MODEL_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return 90.0
    stripped = raw.strip()
    try:
        value = float(stripped)
    except ValueError as exc:
        raise ValueError(
            f"VIRTUALMATE_MODEL_TIMEOUT_SECONDS 必须为正数，当前值无效：{raw!r}。"
        ) from exc
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(
            f"VIRTUALMATE_MODEL_TIMEOUT_SECONDS 必须大于 0，当前值无效：{raw!r}。"
        )
    return value


def _parse_model_max_retries() -> int:
    """从环境变量解析模型请求最大重试次数（0..5 整数，默认 2）。"""
    raw = os.environ.get("VIRTUALMATE_MODEL_MAX_RETRIES")
    if raw is None or not raw.strip():
        return 2
    stripped = raw.strip()
    try:
        value = int(stripped)
    except ValueError as exc:
        raise ValueError(
            f"VIRTUALMATE_MODEL_MAX_RETRIES 必须为 0 到 5 的整数，当前值无效：{raw!r}。"
        ) from exc
    if not (0 <= value <= 5):
        raise ValueError(
            f"VIRTUALMATE_MODEL_MAX_RETRIES 必须在 0 到 5 之间，当前值无效：{raw!r}。"
        )
    return value


async def main() -> int:
    """读取命令行模型配置，执行固定用例并写入轨迹数据库，按运行结果返回退出码。"""
    parser = argparse.ArgumentParser(
        description="Run the fixed VirtualMate Harness case."
    )
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url")
    parser.add_argument(
        "--trace-db", type=Path, default=Path(".virtualmate/traces.sqlite3")
    )
    parser.add_argument("--capture-content", action="store_true")
    args = parser.parse_args()
    trace_db: Path = args.trace_db

    if not os.environ.get("OPENAI_API_KEY"):
        _safe_print("OPENAI_API_KEY is missing.", stream=sys.stderr)
        return 1

    terminal_error: str | None = None

    def handle_event(event: AgentEvent) -> None:
        """打印最终助手消息文本并捕获运行结束时的错误消息。"""
        nonlocal terminal_error
        if isinstance(event, MessageEndEvent):
            _safe_print(message_text(event.message))
        elif isinstance(event, AgentEndEvent) and event.status != "ok":
            terminal_error = event.error or "Harness run was interrupted."

    read_timeout = _parse_model_timeout_seconds()
    max_retries = _parse_model_max_retries()
    timeout = httpx.Timeout(
        connect=min(15.0, read_timeout),
        read=read_timeout,
        write=30.0,
        pool=15.0,
    )
    async with AsyncOpenAI(
        base_url=args.base_url, timeout=timeout, max_retries=0
    ) as client:
        trace = await run_observed_turn(
            RoleProfile(name="小岚", soul=SOUL),
            MESSAGES,
            model=OpenAIChatModel(client, args.model, max_retries=max_retries),
            capture=TraceCaptureConfig(capture_content=args.capture_content),
            on_event=handle_event,
        )

    enriched = trace.model_copy(
        update={
            "attributes": {
                **trace.attributes,
                "case_version": CASE_VERSION,
                "prompt_version": PROMPT_VERSION,
                "requested_model": args.model,
            }
        }
    )
    connection = connect_traces(trace_db)
    try:
        TraceStore(connection).record(enriched)
    finally:
        close_traces(connection)
    _safe_print(
        f"Trace: {trace_db} (run_id={enriched.run_id})",
        stream=sys.stderr,
    )

    if enriched.status != "ok":
        _safe_print(
            terminal_error or "Harness run was interrupted.",
            stream=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
