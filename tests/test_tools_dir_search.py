"""目录浏览与搜索工具（list_dir / glob / grep）单测：BFS 排序、噪声目录、符号链接循环、敏感拦截与区外路径。"""

import asyncio
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from virtualmate.agent.tool import INTERRUPTED, ToolError
from virtualmate.agent.tools import (
    glob_tool,
    grep_tool,
    list_dir_tool,
    workspace_read_tools,
)
from virtualmate.agent.tools._file_io import MAX_FILE_BYTES
from virtualmate.messages import ToolResult


def _result_text(result: ToolResult) -> str:
    """拼接 ToolResult 中的全部文本内容块。"""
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


class DirAndSearchToolsUnitTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 list_dir、glob 与 grep 的元数据、BFS、噪声忽略、符号链接循环与全机只读边界。"""

    def test_workspace_read_tools_order_and_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            tools = workspace_read_tools(ws)
            none_tools = workspace_read_tools(None)

        self.assertEqual(
            [t.definition.name for t in tools],
            ["list_dir", "glob", "read_file", "grep"],
        )
        self.assertEqual(
            [t.definition.name for t in none_tools],
            ["list_dir", "glob", "read_file", "grep"],
        )
        for tool in tools:
            if tool.definition.name in ("list_dir", "glob", "grep"):
                self.assertEqual(tool.metadata.domain, "workspace_read")
                self.assertEqual(tool.metadata.risk_level, "L0")
                self.assertEqual(tool.metadata.content_trust, "workspace")
                self.assertEqual(tool.metadata.idempotency, "read_only")
                self.assertFalse(tool.metadata.mutates_workspace)
                self.assertFalse(tool.metadata.requires_approval_always)
                self.assertLessEqual(len(tool.definition.description), 160)
                self.assertIsNotNone(tool.input_model)
                assert tool.input_model is not None
                self.assertEqual(tool.input_model.model_config.get("extra"), "forbid")
                self.assertIs(tool.input_model.model_config.get("strict"), True)

    async def test_list_dir_entries_empty_dirs_noise_dirs_sensitive_symlinks_and_outside(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ws = base / "ws"
            ws.mkdir()
            outside = base / "outside_dir"
            outside.mkdir()
            (outside / "doc.md").write_text("outside", encoding="utf-8")

            # 目录（含空目录、噪声目录）与文件
            (ws / "empty_dir").mkdir()
            (ws / "src").mkdir()
            (ws / "src" / "nested.py").write_text("x", encoding="utf-8")
            (ws / ".git").mkdir()
            (ws / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
            (ws / ".git" / "config").write_text("[core]", encoding="utf-8")
            (ws / "node_modules").mkdir()
            (ws / "node_modules" / "pkg.js").write_text("js", encoding="utf-8")
            (ws / "readme.md").write_text("hi", encoding="utf-8")
            (ws / "a.txt").write_text("a", encoding="utf-8")

            # 敏感条目与恢复区必须隐藏
            (ws / ".env").write_text("SECRET=1", encoding="utf-8")
            (ws / ".env.local").write_text("SECRET=2", encoding="utf-8")
            (ws / "key.pem").write_text("PEM", encoding="utf-8")
            (ws / ".ssh").mkdir()
            (ws / ".ssh" / "id_rsa").write_text("KEY", encoding="utf-8")
            (ws / ".virtualmate_trash").mkdir()
            (ws / ".virtualmate_trash" / "old.txt").write_text("old", encoding="utf-8")

            # 可选符号链接测试（正常链接标注 (symlink)，指向敏感文件/目录的链接隐藏）
            real_env = outside / ".env"
            real_env.write_text("OUTSIDE_SECRET=1", encoding="utf-8")
            has_symlinks = False
            try:
                (ws / "link_out.md").symlink_to(outside / "doc.md")
                (ws / "link_dir").symlink_to(outside, target_is_directory=True)
                (ws / "sneaky_env.txt").symlink_to(real_env)
                has_symlinks = True
            except OSError:
                has_symlinks = False

            tool = list_dir_tool(ws)
            res = await tool.execute({}, _noop_progress, None)
            self.assertFalse(res.is_error)
            lines = _result_text(res).splitlines()

            expected_dirs = [".git/", "empty_dir/"]
            if has_symlinks:
                expected_dirs.append("link_dir/ (symlink)")
            expected_dirs.extend(["node_modules/", "src/"])

            expected_files = ["a.txt"]
            if has_symlinks:
                expected_files.append("link_out.md (symlink)")
            expected_files.append("readme.md")

            self.assertEqual(lines, [*expected_dirs, *expected_files])
            self.assertEqual(res.metadata["path"], ".")
            self.assertEqual(res.metadata["count"], len(lines))
            self.assertFalse(res.metadata["truncated"])
            self.assertNotIn("nested.py", _result_text(res))
            self.assertNotIn(".env", _result_text(res))
            self.assertNotIn(".virtualmate_trash", _result_text(res))
            self.assertNotIn("sneaky_env.txt", _result_text(res))

            # 进入 .git 目录时，.git/config 仍被隐藏而 HEAD 可见
            git_res = await tool.execute({"path": ".git"}, _noop_progress, None)
            self.assertEqual(_result_text(git_res).splitlines(), ["HEAD"])

            # 空目录提示
            empty_res = await tool.execute({"path": "empty_dir"}, _noop_progress, None)
            self.assertEqual(_result_text(empty_res), "目录为空。")
            self.assertEqual(empty_res.metadata["count"], 0)

            # max_entries 截断
            capped = await tool.execute({"max_entries": 2}, _noop_progress, None)
            self.assertTrue(capped.metadata["truncated"])
            self.assertEqual(capped.metadata["count"], 2)
            self.assertIn("已截断", _result_text(capped))

            # 区外绝对路径 & ~ 路径 & root=None
            out_res = await tool.execute({"path": str(outside)}, _noop_progress, None)
            self.assertEqual(_result_text(out_res).splitlines(), ["doc.md"])

            no_ws_tool = list_dir_tool(None)
            no_ws_res = await no_ws_tool.execute(
                {"path": str(outside)}, _noop_progress, None
            )
            self.assertEqual(_result_text(no_ws_res).splitlines(), ["doc.md"])
            with self.assertRaises(ToolError):
                await no_ws_tool.execute({"path": "."}, _noop_progress, None)

            fake_home = base / "home"
            fake_home.mkdir()
            (fake_home / "desktop.txt").write_text("hi", encoding="utf-8")
            with patch.dict(
                os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}
            ):
                home_res = await no_ws_tool.execute({"path": "~"}, _noop_progress, None)
            self.assertEqual(_result_text(home_res).splitlines(), ["desktop.txt"])

            # 非目录文件、敏感路径、取消信号
            with self.assertRaises(ToolError):
                await tool.execute({"path": "readme.md"}, _noop_progress, None)
            for bad in (".env", ".ssh", ".virtualmate_trash", "missing_dir"):
                with self.subTest(bad=bad), self.assertRaises(ToolError):
                    await tool.execute({"path": bad}, _noop_progress, None)

            with self.assertRaises(ToolError) as stop_ctx:
                await tool.execute(
                    {}, _noop_progress, _FlagStopSignal(set_immediately=True)
                )
            self.assertEqual(str(stop_ctx.exception), INTERRUPTED)

    async def test_glob_bfs_ordering_noise_skip_include_ignored_and_symlinks(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ws = base / "ws"
            ws.mkdir()
            outside = base / "outside_glob"
            outside.mkdir()
            (outside / "ext.py").write_text("ext", encoding="utf-8")
            (outside / ".env").write_text("SECRET=1", encoding="utf-8")

            # a_huge 有大量深层文件，z_top.py / z_dir/sibling.py 按 BFS 应先于深层文件返回
            (ws / "a_huge" / "sub1" / "sub2").mkdir(parents=True)
            for i in range(5):
                (ws / "a_huge" / "sub1" / "sub2" / f"deep_{i}.py").write_text(
                    "d", encoding="utf-8"
                )
            (ws / "a_huge" / "mid.py").write_text("m", encoding="utf-8")
            (ws / "z_dir").mkdir()
            (ws / "z_dir" / "sibling.py").write_text("s", encoding="utf-8")
            (ws / "z_top.py").write_text("t", encoding="utf-8")

            # 默认忽略噪声目录
            (ws / ".git").mkdir()
            (ws / ".git" / "HEAD").write_text("ref: main", encoding="utf-8")
            (ws / ".git" / "config").write_text("[core]", encoding="utf-8")
            (ws / "node_modules" / "pkg").mkdir(parents=True)
            (ws / "node_modules" / "pkg" / "index.js").write_text(
                "js", encoding="utf-8"
            )
            (ws / "__pycache__").mkdir()
            (ws / "__pycache__" / "mod.pyc").write_text("pyc", encoding="utf-8")
            (ws / ".venv").mkdir()
            (ws / ".venv" / "pyvenv.cfg").write_text("cfg", encoding="utf-8")
            (ws / "dist").mkdir()
            (ws / "dist" / "bundle.js").write_text("b", encoding="utf-8")
            (ws / "build").mkdir()
            (ws / "build" / "out.o").write_text("o", encoding="utf-8")

            # 敏感文件与恢复区
            (ws / ".env").write_text("KEY=1", encoding="utf-8")
            (ws / ".virtualmate_trash").mkdir()
            (ws / ".virtualmate_trash" / "del.py").write_text("del", encoding="utf-8")

            # 硬链接在 v8 只读放开下允许作为常规文件
            hard_target = outside / "hard_src.py"
            hard_target.write_text("hard", encoding="utf-8")
            os.link(hard_target, ws / "hard.py")

            # 目录符号链接循环（不应死循环或跨入遍历）与指向敏感文件的符号链接
            try:
                (ws / "a_huge" / "loop_dir").symlink_to(
                    ws / "a_huge", target_is_directory=True
                )
                (ws / "safe_link.py").symlink_to(outside / "ext.py")
                (ws / "evil_link.py").symlink_to(outside / ".env")
                has_symlinks = True
            except OSError:
                has_symlinks = False

            tool = glob_tool(ws)
            bfs_res = await tool.execute({"pattern": "*.py"}, _noop_progress, None)
            bfs_lines = _result_text(bfs_res).splitlines()

            # Level 1 (*.py at root): hard.py, [safe_link.py], z_top.py
            # Level 2: a_huge/mid.py, z_dir/sibling.py
            # Level 4: a_huge/sub1/sub2/deep_0..4.py
            self.assertLess(
                bfs_lines.index("z_top.py"), bfs_lines.index("a_huge/mid.py")
            )
            self.assertLess(
                bfs_lines.index("z_dir/sibling.py"),
                bfs_lines.index("a_huge/sub1/sub2/deep_0.py"),
            )
            self.assertIn("hard.py", bfs_lines)
            if has_symlinks:
                self.assertIn("safe_link.py", bfs_lines)
                self.assertNotIn("evil_link.py", bfs_lines)
            self.assertFalse(any("loop_dir" in line for line in bfs_lines))

            # max_results 截断保证浅层不被深层饿死
            capped = await tool.execute(
                {"pattern": "*.py", "max_results": 3}, _noop_progress, None
            )
            self.assertTrue(capped.metadata["truncated"])
            capped_lines = _result_text(capped).splitlines()
            self.assertIn("z_top.py", capped_lines[:3])

            # 默认跳过噪声目录，include_ignored=True 后可见非敏感噪声文件但仍屏蔽 .git/config 与 .env
            default_all = await tool.execute({}, _noop_progress, None)
            default_text = _result_text(default_all)
            self.assertNotIn("node_modules/pkg/index.js", default_text)
            self.assertNotIn(".git/HEAD", default_text)
            self.assertNotIn("dist/bundle.js", default_text)

            with_ignored = await tool.execute(
                {"include_ignored": True}, _noop_progress, None
            )
            ignored_lines = _result_text(with_ignored).splitlines()
            self.assertIn(".git/HEAD", ignored_lines)
            self.assertIn("node_modules/pkg/index.js", ignored_lines)
            self.assertIn("dist/bundle.js", ignored_lines)
            self.assertNotIn(".git/config", ignored_lines)
            self.assertNotIn(".env", ignored_lines)
            self.assertNotIn(".virtualmate_trash/del.py", ignored_lines)

            # 显式把 path 指向噪声目录内部时，即使 include_ignored=False 也允许检索该目录内文件
            explicit_nm = await tool.execute(
                {"path": "node_modules", "pattern": "*.js"}, _noop_progress, None
            )
            self.assertEqual(
                _result_text(explicit_nm).splitlines(), ["node_modules/pkg/index.js"]
            )

            # 区外绝对路径与 root=None
            out_res = await glob_tool(None).execute(
                {"path": str(outside), "pattern": "*.py"}, _noop_progress, None
            )
            self.assertEqual(
                _result_text(out_res).splitlines(),
                [f"{outside.as_posix()}/ext.py", f"{outside.as_posix()}/hard_src.py"],
            )

            with self.assertRaises(ToolError):
                await tool.execute({"path": "z_top.py"}, _noop_progress, None)
            with self.assertRaises(ToolError) as stop_ctx:
                await tool.execute(
                    {}, _noop_progress, _FlagStopSignal(set_immediately=True)
                )
            self.assertEqual(str(stop_ctx.exception), INTERRUPTED)

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    async def test_glob_and_grep_skip_windows_directory_junction(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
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

            listed = await list_dir_tool(ws).execute({}, _noop_progress, None)
            self.assertEqual(
                _result_text(listed).splitlines(), ["junc/ (symlink)", "normal.txt"]
            )

            found = await glob_tool(ws).execute({}, _noop_progress, None)
            self.assertEqual(_result_text(found).splitlines(), ["normal.txt"])

            searched = await grep_tool(ws).execute(
                {"query": "needle"}, _noop_progress, None
            )
            self.assertEqual(
                _result_text(searched).splitlines(), ["normal.txt:1: needle-inside"]
            )

    async def test_grep_literal_regex_redos_noise_skip_caps_and_outside(self) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            ws = base / "ws"
            ws.mkdir()
            outside = base / "outside_grep"
            outside.mkdir()
            (outside / "notes.txt").write_text("OUTSIDE_MATCH line\n", encoding="utf-8")
            (outside / ".env").write_text("OUTSIDE_MATCH=secret", encoding="utf-8")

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
            (ws / ".git").mkdir()
            (ws / ".git" / "HEAD").write_text("TARGET_TOKEN_GIT", encoding="utf-8")
            (ws / ".git" / "config").write_text("TARGET_TOKEN_CFG", encoding="utf-8")
            (ws / "node_modules").mkdir()
            (ws / "node_modules" / "dep.js").write_text(
                "TARGET_TOKEN_NM", encoding="utf-8"
            )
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

            # 噪声目录默认跳过，include_ignored=True 后包含 HEAD/dep.js 但仍屏蔽 .git/config 与 .env
            no_noise = await tool.execute(
                {"query": "TARGET_TOKEN_"}, _noop_progress, None
            )
            self.assertEqual(_result_text(no_noise), "未找到匹配内容。")

            with_noise = await tool.execute(
                {"query": "TARGET_TOKEN_", "include_ignored": True},
                _noop_progress,
                None,
            )
            noise_text = _result_text(with_noise)
            self.assertIn(".git/HEAD:1: TARGET_TOKEN_GIT", noise_text)
            self.assertIn("node_modules/dep.js:1: TARGET_TOKEN_NM", noise_text)
            self.assertNotIn(".git/config", noise_text)

            # 单行 500 字符截断
            long_line = await tool.execute(
                {"query": "TARGET_END"}, _noop_progress, None
            )
            matched_line = _result_text(long_line)
            self.assertTrue(matched_line.startswith("notes.md:2: "))
            self.assertTrue(matched_line.endswith("..."))
            self.assertLessEqual(len(matched_line), len("notes.md:2: ") + 503)

            # 正则与 ReDoS 防护
            regex_res = await tool.execute(
                {"query": r"alpha\s*=\s*\d+", "is_regex": True}, _noop_progress, None
            )
            self.assertEqual(_result_text(regex_res), "code.py:1: alpha = 1")

            for bad_regex in (
                "(unclosed",
                "a" * 260,
                "(a+)+",
                "(a|b*)+",
                "a*b*c*d*e*f*g*h*i*",
            ):
                with self.subTest(bad_regex=bad_regex), self.assertRaises(ToolError):
                    await tool.execute(
                        {"query": bad_regex, "is_regex": True}, _noop_progress, None
                    )

            # 跳过 >= MAX_FILE_BYTES 大文件
            huge = ws / "huge.txt"
            with huge.open("wb") as handle:
                handle.write(b"TARGET_TOKEN\n")
                handle.seek(MAX_FILE_BYTES)
                handle.write(b"\n")
            huge_res = await tool.execute(
                {"query": "TARGET_TOKEN", "path": "huge.txt"}, _noop_progress, None
            )
            self.assertEqual(_result_text(huge_res), "未找到匹配内容。")

            # 50 KiB 输出上限截断
            big_lines = "\n".join(f"CAP_HIT_{i:04d}_" + ("y" * 400) for i in range(180))
            (ws / "many.txt").write_text(big_lines, encoding="utf-8")
            capped_bytes = await tool.execute(
                {"query": "CAP_HIT_", "max_matches": 200}, _noop_progress, None
            )
            self.assertTrue(capped_bytes.metadata["truncated"])
            match_count = capped_bytes.metadata["matches"]
            self.assertIsInstance(match_count, int)
            assert isinstance(match_count, int)
            self.assertLess(match_count, 200)
            self.assertIn("结果已截断", _result_text(capped_bytes))

            # 区外路径（目录与单文件）及 root=None
            out_res = await grep_tool(None).execute(
                {"query": "OUTSIDE_MATCH", "path": str(outside)},
                _noop_progress,
                None,
            )
            self.assertEqual(
                _result_text(out_res).splitlines(),
                [f"{(outside / 'notes.txt').as_posix()}:1: OUTSIDE_MATCH line"],
            )
            out_file_res = await tool.execute(
                {"query": "OUTSIDE_MATCH", "path": str(outside / "notes.txt")},
                _noop_progress,
                None,
            )
            self.assertEqual(
                _result_text(out_file_res),
                f"{(outside / 'notes.txt').as_posix()}:1: OUTSIDE_MATCH line",
            )

            with self.assertRaises(ToolError) as stop_ctx:
                await tool.execute(
                    {"query": "TARGET_TOKEN"},
                    _noop_progress,
                    _FlagStopSignal(set_immediately=True),
                )
            self.assertEqual(str(stop_ctx.exception), INTERRUPTED)


if __name__ == "__main__":
    unittest.main()
