"""用固定合成对话直接运行 Agent，检查真实模型调用和轨迹输出。"""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from openai import AsyncOpenAI

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import (
    AgentEndEvent,
    MessageEndEvent,
    RoleProfile,
    RunTrace,
    run_turn,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    UserMessage,
    message_text,
)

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


async def main() -> int:
    """读取命令行模型配置，执行固定用例并按运行结果返回退出码。"""
    parser = argparse.ArgumentParser(
        description="Run the fixed VirtualMate Harness case."
    )
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url")
    parser.add_argument("--trace-dir", type=Path, default=Path(".virtualmate/traces"))
    args = parser.parse_args()
    trace_dir: Path = args.trace_dir

    def save_trace(trace: RunTrace) -> None:
        """保存运行轨迹，附上案例版本、提示词版本和请求模型名，并报告文件路径。"""
        trace_dir.mkdir(parents=True, exist_ok=True)
        path = trace_dir / f"{trace.run_id}.json"
        record = {
            "case_version": CASE_VERSION,
            "prompt_version": PROMPT_VERSION,
            "requested_model": args.model,
            **asdict(trace),
        }
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        print(f"Trace: {path}", file=sys.stderr)

    if not os.environ.get("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is missing.", file=sys.stderr)
        return 1

    async with AsyncOpenAI(base_url=args.base_url, timeout=30, max_retries=0) as client:
        async for event in run_turn(
            RoleProfile(name="小岚", soul=SOUL),
            MESSAGES,
            model=OpenAIChatModel(client, args.model),
            record_trace=save_trace,
        ):
            if isinstance(event, MessageEndEvent):
                print(message_text(event.message))
            if isinstance(event, AgentEndEvent) and event.status != "ok":
                print(event.error or "Harness run was interrupted.", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
