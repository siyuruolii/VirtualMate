"""工作区工具（list_dir/glob/grep/delete_file）、TOCTOU 回退拦截与 bash 最小环境单测。"""

import asyncio
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from virtualmate.agent.tool import INTERRUPTED, ToolError
from virtualmate.agent.tools import (
    bash_tool,
    delete_file_tool,
    edit_file_tool,
    glob_tool,
    grep_tool,
    list_dir_tool,
    read_file_tool,
    web_tools,
    workspace_read_tools,
    workspace_write_tools,
    write_file_tool,
)
from virtualmate.agent.tools._env import build_minimal_env
from virtualmate.agent.tools._file_io import MAX_FILE_BYTES, delete_regular_file, target
from virtualmate.messages import ToolResult


def _result_text(result: ToolResult) -> str:
    return "".join(block.text for block in result.content)


def _noop_progress(_content: object) -> None:
    """忽略工具进度回调。"""


class _FlagStopSignal:
    """可编程的测试用 StopSignal。"""

    def __init__(self, *, set_immediately: bool = False) -> None:
        self._event = asyncio.Event()
        if set_immediately:
            self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> bool:
        await self._event.wait()
        return True

    def trigger(self) -> None:
        self._event.set()


class WorkspaceToolsUnitTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 list_dir、glob、grep、delete_file、TOCTOU 底线与 bash 环境变量剥离。"""

    def test_tool_group_factories_and_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            read_group = workspace_read_tools(ws)
            write_group = workspace_write_tools(ws)
            web_group = web_tools()

        self.assertEqual(
            [tool.definition.name for tool in read_group],
            ["list_dir", "glob", "read_file", "grep"],
        )
        self.assertEqual(
            [tool.definition.name for tool in write_group],
            ["write_file", "edit_file", "delete_file"],
        )
        self.assertEqual(
            [tool.definition.name for tool in web_group], ["web_search", "web_fetch"]
        )
        by_name = {
            tool.definition.name: tool
            for tool in (*read_group, *write_group, *web_group)
        }
        self.assertEqual(by_name["web_search"].metadata.domain, "web")
        self.assertEqual(by_name["web_search"].metadata.risk_level, "L2")
        self.assertEqual(by_name["web_search"].metadata.content_trust, "external")
        self.assertEqual(by_name["web_search"].metadata.idempotency, "read_only")
        self.assertEqual(
            by_name["web_search"].metadata.search_hint,
            ("search", "web", "搜索", "联网"),
        )
        self.assertEqual(by_name["list_dir"].metadata.domain, "workspace_read")
        self.assertEqual(by_name["list_dir"].metadata.risk_level, "L0")
        self.assertEqual(by_name["list_dir"].metadata.content_trust, "workspace")
        self.assertEqual(by_name["glob"].metadata.domain, "workspace_read")
        self.assertEqual(by_name["glob"].metadata.risk_level, "L0")
        self.assertEqual(by_name["glob"].metadata.content_trust, "workspace")
        self.assertEqual(by_name["grep"].metadata.domain, "workspace_read")
        self.assertEqual(by_name["grep"].metadata.risk_level, "L0")
        self.assertEqual(by_name["grep"].metadata.content_trust, "workspace")
        self.assertEqual(by_name["delete_file"].metadata.domain, "workspace_write")
        self.assertEqual(by_name["delete_file"].metadata.risk_level, "L2")
        self.assertTrue(by_name["delete_file"].metadata.requires_approval_always)
        self.assertTrue(by_name["delete_file"].metadata.mutates_workspace)
        self.assertEqual(by_name["delete_file"].metadata.content_trust, "trusted")

    async def test_glob_bfs_sorts_filters_skips_sensitive_trash_ignored_and_truncates(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            (ws / "b.py").write_text("b", encoding="utf-8")
            (ws / "a-file.txt").write_text("a", encoding="utf-8")
            (ws / "a").mkdir()
            (ws / "a" / "z.py").write_text("z", encoding="utf-8")
            (ws / "a" / "nested").mkdir()
            (ws / "a" / "nested" / "deep.py").write_text("deep", encoding="utf-8")

            # Sensitive paths & trash directory that must be silently skipped
            (ws / ".env").write_text("OPENAI_API_KEY=sk-123", encoding="utf-8")
            (ws / ".env.local").write_text("SECRET=1", encoding="utf-8")
            (ws / "cert.pem").write_text("PEM", encoding="utf-8")
            (ws / ".ssh").mkdir()
            (ws / ".ssh" / "id_rsa").write_text("KEY", encoding="utf-8")
            (ws / ".git").mkdir()
            (ws / ".git" / "config").write_text("[core]", encoding="utf-8")
            (ws / ".git" / "HEAD").write_text("ref: main", encoding="utf-8")
            (ws / ".virtualmate_trash").mkdir()
            (ws / ".virtualmate_trash" / "deleted.py").write_text(
                "old", encoding="utf-8"
            )

            # Hardlink inside workspace
            outside = root / "outside.py"
            outside.write_text("secret", encoding="utf-8")
            os.link(outside, ws / "hardlink.py")

            tool = glob_tool(ws)

            all_res = await tool.execute({}, _noop_progress, None)
            self.assertFalse(all_res.is_error)
            all_lines = _result_text(all_res).splitlines()
            self.assertEqual(
                all_lines,
                [
                    "a-file.txt",
                    "b.py",
                    "hardlink.py",
                    "a/z.py",
                    "a/nested/deep.py",
                ],
            )
            self.assertEqual(all_res.metadata["count"], 5)
            self.assertFalse(all_res.metadata["truncated"])

            ignored_res = await tool.execute(
                {"include_ignored": True}, _noop_progress, None
            )
            self.assertIn(".git/HEAD", _result_text(ignored_res).splitlines())
            self.assertNotIn(".git/config", _result_text(ignored_res).splitlines())

            py_res = await tool.execute({"pattern": "*.py"}, _noop_progress, None)
            self.assertEqual(
                _result_text(py_res).splitlines(),
                ["b.py", "hardlink.py", "a/z.py", "a/nested/deep.py"],
            )

            sub_res = await tool.execute(
                {"path": "a", "pattern": "nested/*.py"}, _noop_progress, None
            )
            self.assertEqual(_result_text(sub_res).splitlines(), ["a/nested/deep.py"])

            bounded = await tool.execute({"max_results": 2}, _noop_progress, None)
            self.assertTrue(bounded.metadata["truncated"])
            self.assertEqual(bounded.metadata["count"], 2)
            self.assertEqual(
                _result_text(bounded).splitlines()[:2],
                ["a-file.txt", "b.py"],
            )

            for bad_path in (".env", ".virtualmate_trash", "missing"):
                with self.subTest(bad_path=bad_path), self.assertRaises(ToolError):
                    await tool.execute({"path": bad_path}, _noop_progress, None)

            list_res = await list_dir_tool(ws).execute({}, _noop_progress, None)
            self.assertIn("a/", _result_text(list_res).splitlines())
            self.assertNotIn(".env", _result_text(list_res).splitlines())
            self.assertNotIn(".virtualmate_trash/", _result_text(list_res).splitlines())

            stop = _FlagStopSignal(set_immediately=True)
            with self.assertRaises(ToolError) as ctx:
                await tool.execute({}, _noop_progress, stop)
            self.assertEqual(str(ctx.exception), INTERRUPTED)

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    async def test_glob_and_grep_skip_windows_junction(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            (ws / "normal.txt").write_text("needle-inside", encoding="utf-8")
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("needle-outside", encoding="utf-8")
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", r"ws\junc", "outside"],
                cwd=root,
                check=True,
                capture_output=True,
            )

            found = await glob_tool(ws).execute({}, _noop_progress, None)
            self.assertEqual(_result_text(found).splitlines(), ["normal.txt"])

            searched = await grep_tool(ws).execute(
                {"query": "needle"}, _noop_progress, None
            )
            self.assertEqual(
                _result_text(searched).splitlines(), ["normal.txt:1: needle-inside"]
            )

    async def test_grep_text_regex_caps_and_skips_binary_large_sensitive(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "code.py").write_text(
                "alpha = 1\nTARGET_TOKEN = 'abc'\n", encoding="utf-8"
            )
            (ws / "notes.md").write_text(
                "TARGET_TOKEN in markdown\n" + ("x" * 600) + "TARGET_END\n",
                encoding="utf-8",
            )
            (ws / "binary.bin").write_bytes(b"\x00\xffTARGET_TOKEN\x00")
            (ws / "bad_utf8.txt").write_bytes(b"\xff\xfeTARGET_TOKEN")
            (ws / ".env").write_text("TARGET_TOKEN=secret", encoding="utf-8")
            (ws / ".virtualmate_trash").mkdir()
            (ws / ".virtualmate_trash" / "old.txt").write_text(
                "TARGET_TOKEN", encoding="utf-8"
            )

            tool = grep_tool(ws)

            literal = await tool.execute(
                {"query": "TARGET_TOKEN", "glob": "*.py"}, _noop_progress, None
            )
            self.assertEqual(_result_text(literal), "code.py:2: TARGET_TOKEN = 'abc'")
            self.assertEqual(literal.metadata["matches"], 1)

            long_line = await tool.execute(
                {"query": "TARGET_END"}, _noop_progress, None
            )
            matched_line = _result_text(long_line)
            self.assertTrue(matched_line.startswith("notes.md:2: "))
            self.assertTrue(matched_line.endswith("..."))
            self.assertLessEqual(len(matched_line), len("notes.md:2: ") + 503)

            regex_res = await tool.execute(
                {"query": r"alpha\s*=\s*\d+", "is_regex": True}, _noop_progress, None
            )
            self.assertEqual(_result_text(regex_res), "code.py:1: alpha = 1")

            # Regex syntax, length, and nested quantifier protections
            for bad_regex in ("(unclosed", "a" * 260, "(a+)+", "(a|b*)+"):
                with self.subTest(bad_regex=bad_regex), self.assertRaises(ToolError):
                    await tool.execute(
                        {"query": bad_regex, "is_regex": True}, _noop_progress, None
                    )

            # Skip files >= MAX_FILE_BYTES
            huge = ws / "huge.txt"
            with huge.open("wb") as handle:
                handle.write(b"TARGET_TOKEN\n")
                handle.seek(MAX_FILE_BYTES)
                handle.write(b" ")
            res_with_huge = await tool.execute(
                {"query": "TARGET_TOKEN"}, _noop_progress, None
            )
            self.assertNotIn("huge.txt", _result_text(res_with_huge))

            # Output capped at 50 KiB
            big_lines = ws / "many.txt"
            big_lines.write_text(
                "\n".join(f"HIT_{i:03d}_" + ("y" * 450) for i in range(180)),
                encoding="utf-8",
            )
            capped = await tool.execute(
                {"query": "HIT_", "path": "many.txt", "max_matches": 200},
                _noop_progress,
                None,
            )
            self.assertTrue(capped.metadata["truncated"])
            self.assertLessEqual(len(_result_text(capped).encode("utf-8")), 50 * 1024)

    async def test_delete_file_atomic_trash_and_toctou_backstops(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            (ws / "sub").mkdir()
            victim = ws / "sub" / "draft.txt"
            victim.write_text("hello trash", encoding="utf-8")
            (ws / ".env").write_text("SECRET=1", encoding="utf-8")

            outside = root / "outside.txt"
            outside.write_text("keep", encoding="utf-8")
            os.link(outside, ws / "hard.txt")

            tool = delete_file_tool(ws)
            result = await tool.execute({"path": "sub/draft.txt"}, _noop_progress, None)
            self.assertFalse(result.is_error)
            self.assertFalse(victim.exists())

            orig = result.metadata["original_path"]
            trash_rel = result.metadata["trash_path"]
            self.assertEqual(orig, "sub/draft.txt")
            assert isinstance(trash_rel, str)
            self.assertRegex(
                trash_rel,
                r"^\.virtualmate_trash/\d{8}-\d{6}_[0-9a-f]{8}_draft\.txt$",
            )
            trashed = ws / trash_rel
            self.assertTrue(trashed.is_file())
            self.assertEqual(trashed.read_text(encoding="utf-8"), "hello trash")

            # Reject deleting missing, directory, hardlink, sensitive, and inside trash
            for invalid in (
                "sub/draft.txt",
                "sub",
                "hard.txt",
                ".env",
                trash_rel,
                "../outside.txt",
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ToolError):
                    await tool.execute({"path": invalid}, _noop_progress, None)

            # Symlink rejection (when supported)
            sym = ws / "sym.txt"
            try:
                sym.symlink_to(outside)
            except OSError:
                pass
            else:
                with self.assertRaises(ToolError):
                    await tool.execute({"path": "sym.txt"}, _noop_progress, None)

            # TOCTOU backstop in _file_io.target / read / write / edit
            with self.assertRaises(ToolError):
                target(ws, ".env")
            with self.assertRaises(ToolError):
                target(ws, trash_rel)
            with self.assertRaises(ToolError):
                await read_file_tool(ws).execute({"path": ".env"}, _noop_progress, None)
            with self.assertRaises(ToolError):
                await write_file_tool(ws).execute(
                    {"path": ".virtualmate_trash/x.txt", "content": "no"},
                    _noop_progress,
                    None,
                )
            with self.assertRaises(ToolError):
                await edit_file_tool(ws).execute(
                    {
                        "path": ".env",
                        "edits": [{"oldText": "SECRET", "newText": "X"}],
                    },
                    _noop_progress,
                    None,
                )
            with self.assertRaises(ToolError):
                delete_regular_file(ws, ".env")

    def test_build_minimal_env_strips_secrets_and_injections(self) -> None:
        sample = {
            "PATH": "/usr/bin",
            "SystemRoot": r"C:\Windows",
            "PATHEXT": ".COM;.EXE",
            "TEMP": "/tmp",
            "TMP": "/tmp",
            "HOME": "/home/user",
            "USERPROFILE": r"C:\Users\user",
            "OPENAI_API_KEY": "sk-1",
            "ANTHROPIC_API_KEY": "sk-ant-1",
            "AZURE_OPENAI_ENDPOINT": "https://x",
            "AWS_SECRET_ACCESS_KEY": "aws-sec",
            "GOOGLE_API_KEY": "AIza123",
            "GH_TOKEN": "ghp_1",
            "GITHUB_TOKEN": "ghp_2",
            "GITLAB_TOKEN": "glpat-1",
            "NPM_TOKEN": "npm_1",
            "PYPI_TOKEN": "pypi-1",
            "SSH_AUTH_SOCK": "/tmp/ssh.sock",
            "CUSTOM_API_KEY": "k",
            "APP_SECRET": "s",
            "MY_SECRET_VALUE": "sv",
            "SERVICE_TOKEN": "t",
            "DB_PASSWORD": "pw",
            "VIRTUALMATE_PROJECT_ROOT": "/repo",
            "BASH_ENV": "/evil.sh",
            "ENV": "/evil.sh",
            "LD_PRELOAD": "/evil.so",
            "DYLD_INSERT_LIBRARIES": "/evil.dylib",
            "NODE_OPTIONS": "--require=/evil.js",
            "GIT_TERMINAL_PROMPT": "1",
        }
        cleaned = build_minimal_env(sample)
        self.assertEqual(cleaned["PATH"], "/usr/bin")
        self.assertEqual(cleaned["SystemRoot"], r"C:\Windows")
        self.assertEqual(cleaned["PATHEXT"], ".COM;.EXE")
        self.assertEqual(cleaned["TEMP"], "/tmp")
        self.assertEqual(cleaned["HOME"], "/home/user")
        self.assertEqual(cleaned["USERPROFILE"], r"C:\Users\user")
        self.assertEqual(cleaned["GIT_TERMINAL_PROMPT"], "0")
        for forbidden in (
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "AZURE_OPENAI_ENDPOINT",
            "AWS_SECRET_ACCESS_KEY",
            "GOOGLE_API_KEY",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GITLAB_TOKEN",
            "NPM_TOKEN",
            "PYPI_TOKEN",
            "SSH_AUTH_SOCK",
            "CUSTOM_API_KEY",
            "APP_SECRET",
            "MY_SECRET_VALUE",
            "SERVICE_TOKEN",
            "DB_PASSWORD",
            "VIRTUALMATE_PROJECT_ROOT",
            "BASH_ENV",
            "ENV",
            "LD_PRELOAD",
            "DYLD_INSERT_LIBRARIES",
            "NODE_OPTIONS",
        ):
            self.assertNotIn(forbidden, cleaned)

    async def test_bash_subprocess_receives_scrubbed_env(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            executable = sys.executable.replace("'", "''")
            py_expr = (
                "import os, json; "
                "print(json.dumps({"
                "'oai': os.environ.get('OPENAI_API_KEY'), "
                "'gh': os.environ.get('GITHUB_TOKEN'), "
                "'vm': os.environ.get('VIRTUALMATE_TEST_SECRET'), "
                "'git_prompt': os.environ.get('GIT_TERMINAL_PROMPT')"
                "}))"
            )
            command = (
                f"& '{executable}' -c \"{py_expr}\""
                if os.name == "nt"
                else f'{executable} -c "{py_expr}"'
            )
            with patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "sk-secret",
                    "GITHUB_TOKEN": "ghp_secret",
                    "VIRTUALMATE_TEST_SECRET": "vm-secret",
                    "GIT_TERMINAL_PROMPT": "1",
                },
            ):
                result = await bash_tool(ws).execute(
                    {"cwd": str(ws), "command": command, "timeout": 10},
                    _noop_progress,
                    None,
                )
        self.assertFalse(result.is_error, msg=_result_text(result))
        text = _result_text(result)
        self.assertNotIn("sk-secret", text)
        self.assertNotIn("ghp_secret", text)
        self.assertNotIn("vm-secret", text)
        self.assertRegex(text, r'"git_prompt":\s*"0"')
