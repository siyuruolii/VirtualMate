"""运行评估套件，将逐例结果和运行配置写入证据目录。"""

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cases import CASES
from .role_cases import ROLE_CASES
from .session import PROBE, ROLE_PROMPT, Session


def _build_report(
    suite: str, mode: str, results: list[dict[str, Any]]
) -> dict[str, Any]:
    """按评估套件生成对应版本的报告字典，保持记忆套件既有 schema 不变。"""
    requested_model = (
        "fixture"
        if mode == "fixture"
        else os.environ.get("OPENAI_MODEL", "deepseek-flash")
    )
    base_url = (
        None
        if mode == "fixture"
        else os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com")
    )
    recorded_at = datetime.now(UTC).isoformat()
    human_review = "pending" if mode == "real" else "not_applicable"
    if suite == "role":
        return {
            "suite_version": "role-interaction/v1",
            "prompt_version": "role-instructions/v1.1",
            "mode": mode,
            "requested_model": requested_model,
            "base_url": base_url,
            "recorded_at": recorded_at,
            "human_review": human_review,
            "cases": results,
        }
    return {
        "suite_version": "manual-memory/v3",
        "role_prompt_version": "warm-role/v1",
        "memory_prompt_version": "manual-memory/v1",
        "probe_version": "memory-probe/v1",
        "role_prompt": ROLE_PROMPT,
        "probe": PROBE,
        "mode": mode,
        "requested_model": requested_model,
        "base_url": base_url,
        "recorded_at": recorded_at,
        "human_review": human_review,
        "cases": results,
    }


def main() -> int:
    """按所选套件使用独立目录运行每个案例，逐例保存报告并以退出码汇总结果。"""
    parser = argparse.ArgumentParser(
        description="Run synthetic memory or role-interaction evaluation cases."
    )
    parser.add_argument("--suite", choices=("memory", "role"), default="memory")
    parser.add_argument("--mode", choices=("fixture", "real"), required=True)
    parser.add_argument(
        "--output", type=Path, required=True, help="New or empty evidence directory."
    )
    args = parser.parse_args()
    output: Path = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        parser.error("输出目录必须为空，避免混入旧数据。")
    if args.mode == "real" and not os.environ.get("OPENAI_API_KEY"):
        parser.error("真实模型评估需要 OPENAI_API_KEY。")
    output.mkdir(parents=True, exist_ok=True)
    cases = ROLE_CASES if args.suite == "role" else CASES
    results: list[dict[str, Any]] = []
    for case_id, run in cases:
        session = Session(output / case_id, args.mode, output)
        error = None
        try:
            run(session)
        except (ValueError, RuntimeError, OSError) as failure:
            error = (
                str(failure)
                if isinstance(failure, (ValueError, RuntimeError))
                else type(failure).__name__
            )
        finally:
            session.close()
        passed = error is None and bool(session.checks) and all(session.checks.values())
        result = {
            "id": case_id,
            "status": "passed" if passed else "failed",
            "checks": session.checks,
            "rounds": session.rounds,
            "error": error,
        }
        results.append(result)
        print(f"{case_id}: {result['status']}", flush=True)
        report = _build_report(args.suite, args.mode, results)
        (output / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0 if all(result["status"] == "passed" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
