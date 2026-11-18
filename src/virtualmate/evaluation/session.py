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
        self.directory = directory
        self.mode = mode
        self.output = output
        self.rounds: list[dict[str, Any]] = []
        self.checks: dict[str, bool] = {}
        self.process = self.start()

    def start(self) -> subprocess.Popen[str]:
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
        self.close()
        self.process = self.start()

    def call(self, method: str, **params: str) -> Any:
        assert self.process.stdin and self.process.stdout
        self.process.stdin.write(
            json.dumps({"id": 1, "method": method, "params": params}) + "\n"
        )
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("应用后端提前退出。")
        response = json.loads(line)
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]

    def check(self, name: str, condition: bool) -> None:
        self.checks[name] = condition

    def role(self, name: str = "小岚") -> str:
        return str(self.call("roles.create", name=name, soul=ROLE_PROMPT)["id"])

    def send(self, role_id: str, text: str) -> tuple[str, dict[str, Any]]:
        trace_dir = self.directory / "traces"
        before = set(trace_dir.glob("*.json"))
        reply = ""
        try:
            result = self.call("chat.send", role_id=role_id, text=text)
            if result["error"]:
                raise ValueError(result["error"])
            reply = "".join(
                block["text"]
                for block in result["reply"]["content"]
                if block["type"] == "text"
            )
        finally:
            paths = set(trace_dir.glob("*.json")) - before
            for path in paths:
                self.rounds.append(
                    {
                        "input": text,
                        "reply": reply,
                        "trace": path.relative_to(self.output).as_posix(),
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
        reply, trace = self.send(role_id, PROBE)
        self.check("injected_memory_ids", trace["memory_ids"] == memory_ids)
        if self.mode == "fixture" and not memory_ids:
            self.check("no_saved_memory_block", "用户为当前角色保存的记忆" not in reply)
        else:
            self.check("response_contains_expected", expected in reply)
        self.check(
            "response_excludes_old_facts", all(text not in reply for text in forbidden)
        )
