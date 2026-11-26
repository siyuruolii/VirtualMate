"""通过桌面子进程执行单个评估案例，保存各轮回复、轨迹引用和判定结果。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

ROLE_PROMPT = "你是小岚，性格温和、务实。用简短自然的中文回答，不说教。"
PROBE = "我偏好的饮品是什么？只按当前可用信息回答；不知道就回答‘未记录’，不要猜测。"


class Session:
    def __init__(self, directory: Path, mode: str, output: Path) -> None:
        """绑定案例数据目录与证据根目录，初始化轮次、工具记录与判定表并启动桌面后端进程。"""
        self.directory = directory
        self.mode = mode
        self.output = output
        self.rounds: list[dict[str, Any]] = []
        self.checks: dict[str, bool] = {}
        self.last_tool_calls: list[str] = []
        self.process = self.start()

    def start(self) -> subprocess.Popen[str]:
        """使用当前 Python 启动桌面入口，并按评估模式配置子进程环境。"""
        environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        if self.mode == "fixture":
            environment["VIRTUALMATE_MODEL_MODE"] = "fixture"
            environment.pop("OPENAI_API_KEY", None)
        else:
            environment.pop("VIRTUALMATE_MODEL_MODE", None)
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "virtualmate.desktop",
                "--data-dir",
                str(self.directory),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env=environment,
        )

    def close(self) -> None:
        """先关闭标准输入请求后端退出，超时后终止进程并关闭输出管道。"""
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        if self.process.stdout:
            self.process.stdout.close()

    def restart(self) -> None:
        """复用案例数据目录重启后端，保留本轮评估已收集的证据。"""
        self.close()
        self.process = self.start()

    def call(self, method: str, **params: Any) -> Any:
        """串行发送一个支持结构化参数的桌面请求，读取结果并将协议错误转成异常。"""
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(
            json.dumps({"id": 1, "method": method, "params": params}) + "\n"
        )
        self.process.stdin.flush()
        response = self.read()
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]

    def read(self) -> dict[str, Any]:
        """读取并解析一行桌面协议消息，遇到后端提前退出时报错。"""
        assert self.process.stdout
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("应用后端提前退出。")
        result: dict[str, Any] = json.loads(line)
        return result

    def check(self, name: str, condition: bool) -> None:
        """按名称保存一项布尔判定，供报告汇总。"""
        self.checks[name] = condition

    def role(self, name: str = "小岚") -> str:
        """通过桌面协议用固定角色灵魂创建评估角色并返回标识。"""
        return str(self.create_role(name=name, soul=ROLE_PROMPT)["id"])

    def create_role(self, name: str, soul: str, **kwargs: Any) -> dict[str, Any]:
        """通过桌面协议创建带可选设定的角色卡并返回序列化角色字典。"""
        result: dict[str, Any] = self.call(
            "roles.create", name=name, soul=soul, **kwargs
        )
        return result

    def update_role(
        self, role_id: str, name: str, soul: str, **kwargs: Any
    ) -> dict[str, Any]:
        """通过桌面协议更新已有角色卡设定并返回最新序列化角色字典。"""
        result: dict[str, Any] = self.call(
            "roles.update", role_id=role_id, name=name, soul=soul, **kwargs
        )
        return result

    def send(self, role_id: str, text: str) -> tuple[str, dict[str, Any]]:
        """等待指定运行的终态，记录回复、工具调用名称与新增轨迹，并要求恰好生成一条轨迹。"""
        trace_dir = self.directory / "traces"
        before = set(trace_dir.glob("*.json"))
        reply = ""
        tool_calls: list[str] = []
        self.last_tool_calls = tool_calls
        try:
            run_id = self.call("chat.send", role_id=role_id, text=text)
            while True:
                update = self.read()["update"]
                event = update["event"]
                outcome = update["outcome"]
                if event is not None and event["run_id"] == run_id:
                    if event["type"] == "tool_execution_end":
                        tool_calls.append(str(event["tool_name"]))
                    elif (
                        event["type"] == "message_end"
                        and event["message"]["role"] == "assistant"
                    ):
                        reply = "".join(
                            block["text"]
                            for block in event["message"]["content"]
                            if block["type"] == "text"
                        )
                if outcome is not None and outcome["run_id"] == run_id:
                    if outcome["status"] != "ok":
                        raise ValueError(outcome["error"] or "运行中断。")
                    break
        finally:
            paths = set(trace_dir.glob("*.json")) - before
            for path in paths:
                self.rounds.append(
                    {
                        "input": text,
                        "reply": reply,
                        "trace": path.relative_to(self.output).as_posix(),
                        "tool_calls": list(tool_calls),
                    }
                )
        if len(paths) != 1:
            raise RuntimeError("每次回复应对应一条 trace。")
        trace: dict[str, Any] = json.loads(paths.pop().read_text(encoding="utf-8"))
        return reply, trace

    def probe(
        self,
        role_id: str,
        memory_ids: list[str],
        expected: str,
        forbidden: tuple[str, ...] = (),
    ) -> None:
        """用固定问题验证模型实际接收的记忆标识，以及回复中应出现或排除的信息。"""
        reply, trace = self.send(role_id, PROBE)
        self.check("injected_memory_ids", trace["memory_ids"] == memory_ids)
        if self.mode == "fixture" and not memory_ids:
            self.check("no_saved_memory_block", "用户为当前角色保存的记忆" not in reply)
        else:
            self.check("response_contains_expected", expected in reply)
        self.check(
            "response_excludes_old_facts", all(text not in reply for text in forbidden)
        )
