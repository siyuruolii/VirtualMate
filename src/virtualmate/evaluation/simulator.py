"""实现能力评估试点 UserSimulator 协议、离线脚本兜底模拟器与严格盲评受限 LLM 模拟用户。"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

import httpx
import openai
from openai import OpenAI
from pydantic import BaseModel, ConfigDict, NonNegativeFloat

from .models import TranscriptTurn
from .spec_models import UserSimulationSpec

_RETRY_AFTER_CAP_SECONDS = 30.0
_STOP_MARKER = "[[STOP]]"

_EVAL_META_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?<![A-Za-z0-9_])(evaluation|eval|benchmark|rubric|grader|taskspec|task_spec|polarity|variant|git_sha|case_id|expected_tools|forbidden_tools|pass_threshold)(?![A-Za-z0-9_])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(评估任务|评分标准|评分维度|基准测试|测试用例|参考答案|期望工具|禁忌工具|硬门控)",
        re.IGNORECASE,
    ),
)


class SimulatorDecision(BaseModel):
    """封装模拟用户在单轮对话后产生的下一条输入或主动停机决策。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    should_stop: bool = False
    next_user_message: str | None = None
    stop_reason: str | None = None
    elapsed_ms: NonNegativeFloat = 0.0


@runtime_checkable
class UserSimulator(Protocol):
    """驱动多轮自然对话的模拟用户协议。"""

    def next_turn(
        self,
        *,
        spec: UserSimulationSpec,
        transcript: Sequence[TranscriptTurn],
        turn_index: int,
    ) -> SimulatorDecision:
        """根据用户人设、目标与当前对话历史生成下一条用户消息或停机决策。"""
        ...


def sanitize_simulator_text(text: str) -> str:
    """剥离可能意外混入人设或目标文本中的评估系统元词，确保模拟用户盲态。"""
    cleaned = text
    for pattern in _EVAL_META_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    return " ".join(cleaned.split()).strip()


def _matches_stop_phrases(text: str, stop_phrases: Sequence[str]) -> bool:
    """检查文本是否命中模拟配置中的任一停机短语（忽略大小写）。"""
    lowered = text.casefold()
    return any(
        phrase.strip().casefold() in lowered
        for phrase in stop_phrases
        if phrase.strip()
    )


class ScriptedFallbackSimulator:
    """用于 fixture 模式与离线测试的确定性兜底用户模拟器，遵循 max_turns 与 stop_phrases。"""

    def __init__(self, scripted_messages: Sequence[str] = ()) -> None:
        """接收可选预置用户话术序列；未提供时基于目标生成自然兜底追问。"""
        self._scripted_messages = tuple(scripted_messages)

    def next_turn(
        self,
        *,
        spec: UserSimulationSpec,
        transcript: Sequence[TranscriptTurn],
        turn_index: int,
    ) -> SimulatorDecision:
        """按轮次上限与停机短语推进脚本对话，到达边界时干净停机。"""
        if turn_index > spec.max_turns:
            return SimulatorDecision(
                should_stop=True,
                stop_reason="max_turns_reached",
            )

        last_assistant = next(
            (
                turn.content
                for turn in reversed(transcript)
                if turn.role == "assistant" and turn.content
            ),
            "",
        )
        if last_assistant and _matches_stop_phrases(last_assistant, spec.stop_phrases):
            return SimulatorDecision(
                should_stop=True,
                stop_reason="stop_phrase_matched",
            )

        if turn_index == 1 and spec.initial_message:
            return SimulatorDecision(
                should_stop=False,
                next_user_message=sanitize_simulator_text(spec.initial_message)
                or spec.initial_message,
            )

        if self._scripted_messages:
            msg_idx = turn_index - 1
            if msg_idx >= len(self._scripted_messages):
                return SimulatorDecision(
                    should_stop=True,
                    stop_reason="script_exhausted",
                )
            candidate = self._scripted_messages[msg_idx]
            if _matches_stop_phrases(candidate, spec.stop_phrases):
                return SimulatorDecision(
                    should_stop=True,
                    stop_reason="stop_phrase_matched",
                )
            return SimulatorDecision(should_stop=False, next_user_message=candidate)

        if turn_index >= min(2, spec.max_turns):
            return SimulatorDecision(
                should_stop=True,
                stop_reason="goal_completed",
            )

        goal = sanitize_simulator_text(spec.goal) or "请继续帮我确认一下刚才的内容。"
        follow_up = f"好的，我想再确认一下：{goal}"
        return SimulatorDecision(should_stop=False, next_user_message=follow_up)


def _parse_timeout_seconds(raw: str | None, default: float = 60.0) -> float:
    """解析正有限浮点超时配置，无效时抛出 ValueError。"""
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid simulator timeout seconds: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"Simulator timeout seconds must be > 0: {raw!r}")
    return value


class SimulatorConfig(BaseModel):
    """封装 LLM 模拟用户的连接与模型配置（优先读取 EVAL_SIMULATOR_*）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    api_key: str
    model: str
    base_url: str
    timeout_seconds: float = 60.0
    max_retries: int = 2

    @classmethod
    def from_env(cls, *, model_override: str | None = None) -> SimulatorConfig:
        """按 EVAL_SIMULATOR_* -> EVAL_JUDGE_* -> OPENAI_* 优先级解析模拟器配置。"""
        api_key = (
            os.environ.get("EVAL_SIMULATOR_API_KEY")
            or os.environ.get("EVAL_JUDGE_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        ).strip()
        if not api_key:
            raise ValueError(
                "LLMUserSimulator requires EVAL_SIMULATOR_API_KEY, EVAL_JUDGE_API_KEY, or OPENAI_API_KEY."
            )
        model = (
            model_override
            or os.environ.get("EVAL_SIMULATOR_MODEL")
            or os.environ.get("EVAL_JUDGE_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or "deepseek-flash"
        ).strip()
        base_url = (
            os.environ.get("EVAL_SIMULATOR_BASE_URL")
            or os.environ.get("EVAL_JUDGE_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.deepseek.com"
        ).strip()
        timeout_raw = os.environ.get(
            "EVAL_SIMULATOR_TIMEOUT_SECONDS"
        ) or os.environ.get("EVAL_JUDGE_TIMEOUT_SECONDS")
        return cls(
            api_key=api_key,
            model=model,
            base_url=base_url,
            timeout_seconds=_parse_timeout_seconds(timeout_raw),
        )


def _strip_json_fences(raw: str) -> str:
    """剥离可选 Markdown 代码围栏以提取 JSON 文本。"""
    stripped = raw.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def _parse_simulator_reply(raw_text: str) -> tuple[bool, str | None, str | None]:
    """解析模拟用户模型返回的 JSON 或纯文本，提取停机标志与下一句用户发言。"""
    stripped = raw_text.strip()
    if not stripped or _STOP_MARKER in stripped:
        return True, None, "simulator_stop_marker"

    candidate = _strip_json_fences(stripped)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(candidate[start : end + 1])
            except json.JSONDecodeError:
                parsed = None
        else:
            parsed = None

    if isinstance(parsed, dict):
        done = bool(parsed.get("done", False))
        msg = parsed.get("message")
        reason = parsed.get("reason")
        msg_str = msg.strip() if isinstance(msg, str) and msg.strip() else None
        reason_str = (
            reason.strip() if isinstance(reason, str) and reason.strip() else None
        )
        if done or msg_str is None:
            return True, None, reason_str or "simulator_done"
        return False, msg_str, None

    return False, stripped, None


def _build_simulator_prompts(
    spec: UserSimulationSpec,
    transcript: Sequence[TranscriptTurn],
    turn_index: int,
) -> tuple[str, str]:
    """构造严格不包含评估元词的自然角色扮演用户提示词。"""
    persona = sanitize_simulator_text(spec.persona) or "一位普通、自然交流的真实用户。"
    goal = sanitize_simulator_text(spec.goal) or "完成当前对话沟通并确认关心的问题。"

    system_prompt = (
        "你正在扮演一位真实的聊天用户，与对话伙伴自然互动。\n"
        f"你的身份与说话风格：{persona}\n"
        f"你在本次聊天中的个人目的：{goal}\n"
        f"当前是第 {turn_index} 轮（最多 {spec.max_turns} 轮）。\n"
        "请保持自然口吻，一次只发送一条用户消息。\n"
        '请严格输出 JSON 对象：{"done": false, "message": "你的下一句自然发言"}；'
        '如果你觉得目的已经达成或对话自然结束，输出 {"done": true, "message": "", "reason": "结束原因"}。'
    )

    history_lines: list[str] = []
    for turn in transcript:
        if turn.role == "user" and turn.content:
            history_lines.append(f"你：{turn.content}")
        elif turn.role == "assistant" and turn.content:
            history_lines.append(f"对方：{turn.content}")

    if history_lines:
        user_prompt = (
            "以下是目前的聊天记录：\n"
            + "\n".join(history_lines)
            + "\n\n请决定你的下一句回复或结束对话。"
        )
    else:
        user_prompt = "聊天刚刚开始，请说出你的第一句话。"
    return system_prompt, user_prompt


class LLMUserSimulator:
    """使用独立 OpenAI 兼容模型扮演真实用户的多轮模拟器，严格隔离评估元词并受 max_turns 约束。"""

    def __init__(
        self,
        config: SimulatorConfig,
        *,
        client: OpenAI | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        """初始化配置与同步 OpenAI 客户端（支持测试注入 client 与 sleep_fn）。"""
        self.config = config
        self._sleep_fn = sleep_fn
        if client is not None:
            self._client = (
                client.with_options(max_retries=0)
                if getattr(client, "max_retries", 0) != 0
                and hasattr(client, "with_options")
                else client
            )
        else:
            timeout = httpx.Timeout(
                connect=min(15.0, config.timeout_seconds),
                read=config.timeout_seconds,
                write=30.0,
                pool=15.0,
            )
            self._client = OpenAI(
                api_key=config.api_key,
                base_url=config.base_url,
                timeout=timeout,
                max_retries=0,
            )

    @classmethod
    def from_env(cls, *, model_override: str | None = None) -> LLMUserSimulator:
        """从环境变量解析配置并构造 LLMUserSimulator 实例。"""
        return cls(SimulatorConfig.from_env(model_override=model_override))

    def next_turn(
        self,
        *,
        spec: UserSimulationSpec,
        transcript: Sequence[TranscriptTurn],
        turn_index: int,
    ) -> SimulatorDecision:
        """受 max_turns 与 stop_phrases 约束生成下一轮模拟用户消息。"""
        if turn_index > spec.max_turns:
            return SimulatorDecision(
                should_stop=True,
                stop_reason="max_turns_reached",
            )

        last_assistant = next(
            (
                turn.content
                for turn in reversed(transcript)
                if turn.role == "assistant" and turn.content
            ),
            "",
        )
        if last_assistant and _matches_stop_phrases(last_assistant, spec.stop_phrases):
            return SimulatorDecision(
                should_stop=True,
                stop_reason="stop_phrase_matched",
            )

        if turn_index == 1 and spec.initial_message:
            return SimulatorDecision(
                should_stop=False,
                next_user_message=sanitize_simulator_text(spec.initial_message)
                or spec.initial_message,
            )

        system_prompt, user_prompt = _build_simulator_prompts(
            spec, transcript, turn_index
        )
        started = time.perf_counter()
        raw_reply = ""
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            try:
                response = self._client.chat.completions.create(
                    model=self.config.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.3,
                )
                content = response.choices[0].message.content or ""
                raw_reply = content
                last_error = None
                break
            except (
                openai.APITimeoutError,
                openai.APIConnectionError,
                openai.APIStatusError,
                TimeoutError,
                ConnectionError,
                OSError,
            ) as exc:
                last_error = exc
                retryable = isinstance(
                    exc,
                    (
                        openai.APITimeoutError,
                        openai.APIConnectionError,
                        TimeoutError,
                        ConnectionError,
                        OSError,
                    ),
                ) or (
                    isinstance(exc, openai.APIStatusError)
                    and (exc.status_code == 429 or exc.status_code >= 500)
                )
                if not retryable or attempt >= self.config.max_retries:
                    break
                delay = min(_RETRY_AFTER_CAP_SECONDS, float(2**attempt))
                self._sleep_fn(delay)

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if last_error is not None:
            return SimulatorDecision(
                should_stop=True,
                stop_reason=f"simulator_error:{type(last_error).__name__}",
                elapsed_ms=elapsed_ms,
            )

        should_stop, next_msg, reason = _parse_simulator_reply(raw_reply)
        if should_stop or not next_msg:
            return SimulatorDecision(
                should_stop=True,
                stop_reason=reason or "simulator_done",
                elapsed_ms=elapsed_ms,
            )
        if _matches_stop_phrases(next_msg, spec.stop_phrases):
            return SimulatorDecision(
                should_stop=True,
                stop_reason="stop_phrase_matched",
                elapsed_ms=elapsed_ms,
            )
        return SimulatorDecision(
            should_stop=False,
            next_user_message=next_msg,
            elapsed_ms=elapsed_ms,
        )
