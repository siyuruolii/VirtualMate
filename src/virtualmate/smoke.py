import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from openai import APIStatusError, OpenAI, OpenAIError

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import RunTrace, run_turn
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    UserMessage,
    message_text,
)

CASE_VERSION = "role-chat/v2"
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the fixed VirtualMate Harness case."
    )
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url")
    parser.add_argument("--trace-dir", type=Path, default=Path(".virtualmate/traces"))
    args = parser.parse_args()
    trace_dir: Path = args.trace_dir

    def save_trace(trace: RunTrace) -> None:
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

    try:
        with OpenAI(base_url=args.base_url, timeout=30, max_retries=0) as client:
            reply = run_turn(
                SOUL,
                MESSAGES,
                model=OpenAIChatModel(client, args.model),
                record_trace=save_trace,
            )
    except APIStatusError as error:
        print(f"Model request failed (HTTP {error.status_code}).", file=sys.stderr)
        return 1
    except (OpenAIError, ValueError, OSError) as error:
        print(f"Harness smoke failed ({type(error).__name__}).", file=sys.stderr)
        return 1

    print(message_text(reply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
