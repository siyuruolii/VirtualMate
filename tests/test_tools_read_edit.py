"""Slice 3 read / edit / write / delete_file 升级契约与边界单测。"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from virtualmate.agent.tool import INTERRUPTED, ToolError
from virtualmate.agent.tools._file_io import MAX_FILE_BYTES
from virtualmate.agent.tools.delete_file import delete_file_tool
from virtualmate.agent.tools.edit_file import (
    MAX_DIFF_BYTES,
    MAX_DIFF_LINES,
    edit_file_tool,
)
from virtualmate.agent.tools.read_file import (
    MAX_LINE_CHARS_PER_PAGE,
    MAX_READ_BYTES,
    MAX_READ_LINES,
    read_file_tool,
)
from virtualmate.agent.tools.write_file import write_file_tool
from virtualmate.messages import ToolResult


def _result_text(result: ToolResult) -> str:
    """拼接 ToolResult 中的全部文本块。"""
    return "".join(block.text for block in result.content)


def _noop_progress(_content: object) -> None:
    """忽略工具进度回调。"""


class _FlagStopSignal:
    """用于测试中断响应的简单 StopSignal 替身。"""

    def __init__(self, *, set_immediately: bool = False) -> None:
        self._event = asyncio.Event()
        if set_immediately:
            self._event.set()

    def is_set(self) -> bool:
        """返回停止信号是否已触发。"""
        return self._event.is_set()

    async def wait(self) -> bool:
        """等待停止信号触发。"""
        await self._event.wait()
        return True


class ReadEditWriteToolsTest(unittest.IsolatedAsyncioTestCase):
    """覆盖 read 流式大文件/超长行分页、edit BOM/CRLF/replace_all/diff、write 与 delete_file 兼容。"""

    async def test_read_line_numbers_empty_file_and_400_line_paging(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            empty = ws / "empty.txt"
            empty.write_text("", encoding="utf-8")

            tool = read_file_tool(ws)
            empty_res = await tool.execute({"path": "empty.txt"}, _noop_progress, None)
            self.assertEqual(_result_text(empty_res), "文件为空。")
            self.assertEqual(
                empty_res.metadata,
                {
                    "path": "empty.txt",
                    "next_offset": None,
                    "total_lines": 0,
                    "total_bytes": 0,
                },
            )

            lines = [f"line-{i}" for i in range(1, 451)]
            multi = ws / "many.txt"
            multi.write_bytes(("\ufeff" + "\n".join(lines) + "\n").encode("utf-8"))

            page1 = await tool.execute({"path": "many.txt"}, _noop_progress, None)
            page1_text = _result_text(page1)
            page1_lines = page1_text.splitlines()
            self.assertEqual(page1_lines[0], f"{1:6}→line-1")
            self.assertEqual(page1_lines[MAX_READ_LINES - 1], f"{400:6}→line-400")
            self.assertIn("第 1–400 行 / 共 450 行", page1_lines[-1])
            self.assertIn("可从第 401 行继续", page1_lines[-1])
            self.assertEqual(page1.metadata["next_offset"], 401)
            self.assertEqual(page1.metadata["total_lines"], 450)

            page2 = await tool.execute(
                {"path": "many.txt", "offset": 401}, _noop_progress, None
            )
            page2_text = _result_text(page2)
            self.assertIn(f"{401:6}→line-401", page2_text)
            self.assertIn(f"{450:6}→line-450", page2_text)
            self.assertIn("已到文件末尾", page2_text)
            self.assertIsNone(page2.metadata["next_offset"])
            self.assertEqual(page2.metadata["total_lines"], 450)

            # Exact EOF boundary with explicit limit matching remaining lines
            exact_end = await tool.execute(
                {"path": "many.txt", "offset": 441, "limit": 10}, _noop_progress, None
            )
            self.assertIsNone(exact_end.metadata["next_offset"])
            self.assertIn("已到文件末尾", _result_text(exact_end))

            with self.assertRaises(ToolError) as oob:
                await tool.execute(
                    {"path": "many.txt", "offset": 451}, _noop_progress, None
                )
            self.assertIn("共 450 行", str(oob.exception))

            assert tool.input_model is not None
            with self.assertRaises(Exception):
                tool.input_model.model_validate({"path": "many.txt", "limit": 401})

    async def test_read_50kib_byte_budget_and_large_file_streaming_cursor(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # 1) 50 KiB budget caps lines before 400 lines
            budget_file = ws / "budget.txt"
            budget_lines = [f"row-{i:03d}-" + ("a" * 400) for i in range(1, 201)]
            budget_file.write_text("\n".join(budget_lines) + "\n", encoding="utf-8")

            tool = read_file_tool(ws)
            budget_res = await tool.execute(
                {"path": "budget.txt"}, _noop_progress, None
            )
            budget_text = _result_text(budget_res)
            next_offset = budget_res.metadata["next_offset"]
            self.assertIsInstance(next_offset, int)
            assert isinstance(next_offset, int)
            self.assertLess(next_offset, 200)
            body_only = "\n".join(budget_text.splitlines()[:-1])
            self.assertLessEqual(len(body_only.encode("utf-8")), MAX_READ_BYTES)

            # 2) > 8 MiB file streams with cursor and does NOT scan to EOF
            big = ws / "huge.log"
            chunk = ("log-entry-" + ("X" * 89) + "\n").encode("ascii")  # 100 bytes/line
            repeats = (MAX_FILE_BYTES // len(chunk)) + 5000
            with big.open("wb") as handle:
                handle.write(chunk * repeats)
            actual_bytes = big.stat().st_size
            self.assertGreater(actual_bytes, MAX_FILE_BYTES)

            big_res = await tool.execute(
                {"path": "huge.log", "offset": 100, "limit": 20}, _noop_progress, None
            )
            big_text = _result_text(big_res)
            self.assertIn(f"{100:6}→log-entry-", big_text)
            self.assertIn(f"{119:6}→log-entry-", big_text)
            self.assertIn("大文件按游标流式读取", big_text)
            self.assertIn("可从第 120 行继续", big_text)
            self.assertEqual(big_res.metadata["next_offset"], 120)
            self.assertEqual(big_res.metadata["total_bytes"], actual_bytes)
            self.assertNotIn("total_lines", big_res.metadata)

            # Reading the very end of > 8 MiB file detects EOF cleanly
            tail_res = await tool.execute(
                {"path": "huge.log", "offset": repeats - 4, "limit": 10},
                _noop_progress,
                None,
            )
            self.assertIsNone(tail_res.metadata["next_offset"])
            self.assertIn("已到文件末尾", _result_text(tail_res))
            self.assertEqual(tail_res.metadata["total_lines"], repeats)

    async def test_read_ultra_long_line_char_offset_and_multibyte_budget(self) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            # Single line > 50 KiB (55,000 ASCII chars) followed by line 2
            long_line = ("A" * 20_000) + ("B" * 20_000) + ("C" * 15_000)
            (ws / "minified.json").write_text(
                f"{long_line}\nsecond-line\n", encoding="utf-8"
            )

            tool = read_file_tool(ws)
            c0 = await tool.execute({"path": "minified.json"}, _noop_progress, None)
            c0_text = _result_text(c0)
            self.assertTrue(c0_text.startswith(f"{1:6}→{'A' * 10}"))
            self.assertIn(
                f"第 1 行字符 0–{MAX_LINE_CHARS_PER_PAGE} / 共 55000 字符", c0_text
            )
            self.assertIn(f"offset=1, char_offset={MAX_LINE_CHARS_PER_PAGE}", c0_text)
            self.assertEqual(c0.metadata["next_offset"], 1)
            self.assertEqual(c0.metadata["next_char_offset"], 20_000)

            c1 = await tool.execute(
                {"path": "minified.json", "offset": 1, "char_offset": 20_000},
                _noop_progress,
                None,
            )
            c1_text = _result_text(c1)
            self.assertTrue(c1_text.startswith("B" * 10))
            self.assertEqual(c1.metadata["next_offset"], 1)
            self.assertEqual(c1.metadata["next_char_offset"], 40_000)

            c2 = await tool.execute(
                {"path": "minified.json", "offset": 1, "char_offset": 40_000},
                _noop_progress,
                None,
            )
            c2_text = _result_text(c2)
            self.assertTrue(c2_text.startswith("C" * 10))
            self.assertIn("该行已结束", c2_text)
            self.assertIn("可从第 2 行继续", c2_text)
            self.assertEqual(c2.metadata["next_offset"], 2)
            self.assertIsNone(c2.metadata["next_char_offset"])

            with self.assertRaises(ToolError):
                await tool.execute(
                    {"path": "minified.json", "offset": 1, "char_offset": 55_000},
                    _noop_progress,
                    None,
                )

            # Multi-byte CJK ultra-long line stays under 50 KiB even when 20k chars > 50 KiB
            cjk_line = "中" * 25_000  # 75,000 bytes
            (ws / "cjk.txt").write_text(cjk_line, encoding="utf-8")
            cjk_res = await tool.execute({"path": "cjk.txt"}, _noop_progress, None)
            cjk_text = _result_text(cjk_res)
            self.assertLessEqual(len(cjk_text.encode("utf-8")), MAX_READ_BYTES)
            next_char = cjk_res.metadata["next_char_offset"]
            self.assertIsInstance(next_char, int)
            assert isinstance(next_char, int)
            self.assertLess(next_char, MAX_LINE_CHARS_PER_PAGE)

    async def test_read_non_utf8_fallback_binary_rejection_outside_and_stop(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            outside = root / "outside"
            outside.mkdir()

            bad_utf8 = outside / "latin.txt"
            bad_utf8.write_bytes(b"first\n\xff\xfehello\n")

            # Outside-workspace read works both with root=ws and root=None
            for read_root in (ws, None):
                res = await read_file_tool(read_root).execute(
                    {"path": str(bad_utf8)}, _noop_progress, None
                )
                text = _result_text(res)
                self.assertIn("first", text)
                self.assertIn("\ufffd", text)
                self.assertIn("非标准 UTF-8 字节", text)

            # ~ home path expansion works
            (outside / "home_note.txt").write_text("from-home\n", encoding="utf-8")
            with patch.dict(
                os.environ, {"HOME": str(outside), "USERPROFILE": str(outside)}
            ):
                home_res = await read_file_tool(None).execute(
                    {"path": "~/home_note.txt"}, _noop_progress, None
                )
            self.assertIn("from-home", _result_text(home_res))

            # Relative path with root=None is rejected cleanly
            with self.assertRaises(ToolError) as no_ws_ctx:
                await read_file_tool(None).execute(
                    {"path": "rel.txt"}, _noop_progress, None
                )
            self.assertIn("工作区", str(no_ws_ctx.exception))

            # Binary detection: NUL byte and >30% control bytes
            zero_bin = ws / "zero.bin"
            zero_bin.write_bytes(b"PK\x03\x04\x00\x01\x02")
            with self.assertRaises(ToolError) as nul_ctx:
                await read_file_tool(ws).execute(
                    {"path": "zero.bin"}, _noop_progress, None
                )
            self.assertIn("文本文件", str(nul_ctx.exception))

            ctrl_bin = ws / "ctrl.bin"
            ctrl_bin.write_bytes(b"\x01\x02\x03\x04\x05abc")
            with self.assertRaises(ToolError) as ctrl_ctx:
                await read_file_tool(ws).execute(
                    {"path": "ctrl.bin"}, _noop_progress, None
                )
            self.assertIn("文本文件", str(ctrl_ctx.exception))

            # Sensitive path rejection & immediate stop signal
            (ws / ".env").write_text("SECRET=1", encoding="utf-8")
            with self.assertRaises(ToolError):
                await read_file_tool(ws).execute({"path": ".env"}, _noop_progress, None)

            with self.assertRaises(ToolError) as stop_ctx:
                await read_file_tool(ws).execute(
                    {"path": str(bad_utf8)},
                    _noop_progress,
                    _FlagStopSignal(set_immediately=True),
                )
            self.assertEqual(str(stop_ctx.exception), INTERRUPTED)

    async def test_edit_bom_crlf_replace_all_overlap_errors_and_diff(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            outside_file = root / "ext.py"
            outside_file.write_bytes(
                "\ufeffalpha = 1\r\nbeta = 1\r\ngamma = 1\r\n".encode("utf-8")
            )

            # 1) Outside-workspace edit with root=None: preserves BOM, pure CRLF, and outputs diff
            res = await edit_file_tool(None).execute(
                {
                    "path": str(outside_file),
                    "edits": [
                        {
                            "oldText": "alpha = 1\nbeta = 1",
                            "newText": "alpha = 2\nbeta = 3",
                        },
                        {"oldText": "gamma = 1", "newText": "gamma = 4\ndelta = 5"},
                    ],
                },
                _noop_progress,
                None,
            )
            raw_after = outside_file.read_bytes()
            self.assertTrue(raw_after.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(
                raw_after.decode("utf-8"),
                "\ufeffalpha = 2\r\nbeta = 3\r\ngamma = 4\r\ndelta = 5\r\n",
            )
            res_text = _result_text(res)
            self.assertIn("2 处替换", res_text)
            self.assertIn("@@", res_text)
            self.assertIn("-alpha = 1", res_text)
            self.assertIn("+alpha = 2", res_text)
            self.assertEqual(res.metadata["replacements"], 2)

            # 2) replace_all=True replaces every non-overlapping match
            repeat_file = ws / "repeat.txt"
            repeat_file.write_text("foo x foo y foo\nkeep\n", encoding="utf-8")
            rep_res = await edit_file_tool(ws).execute(
                {
                    "path": "repeat.txt",
                    "edits": [
                        {"oldText": "foo", "newText": "bar", "replace_all": True},
                        {"oldText": "keep", "newText": "kept"},
                    ],
                },
                _noop_progress,
                None,
            )
            self.assertEqual(
                repeat_file.read_text(encoding="utf-8"), "bar x bar y bar\nkept\n"
            )
            self.assertEqual(rep_res.metadata["replacements"], 4)

            # 3) Distinct error messages: 0 matches vs multiple matches
            with self.assertRaises(ToolError) as zero_ctx:
                await edit_file_tool(ws).execute(
                    {
                        "path": "repeat.txt",
                        "edits": [{"oldText": "missing-text", "newText": "z"}],
                    },
                    _noop_progress,
                    None,
                )
            self.assertIn("未找到", str(zero_ctx.exception))
            self.assertIn("行号前缀", str(zero_ctx.exception))
            self.assertIn("文件未修改", str(zero_ctx.exception))

            with self.assertRaises(ToolError) as multi_ctx:
                await edit_file_tool(ws).execute(
                    {
                        "path": "repeat.txt",
                        "edits": [{"oldText": "bar", "newText": "baz"}],
                    },
                    _noop_progress,
                    None,
                )
            self.assertIn("匹配了 3 次", str(multi_ctx.exception))
            self.assertIn("replace_all=true", str(multi_ctx.exception))
            self.assertIn("文件未修改", str(multi_ctx.exception))

            # 4) Overlapping spans across edits (including replace_all) are rejected atomically
            before_overlap = repeat_file.read_text(encoding="utf-8")
            with self.assertRaises(ToolError) as overlap_ctx:
                await edit_file_tool(ws).execute(
                    {
                        "path": "repeat.txt",
                        "edits": [
                            {"oldText": "bar", "newText": "qux", "replace_all": True},
                            {"oldText": "bar x", "newText": "other"},
                        ],
                    },
                    _noop_progress,
                    None,
                )
            self.assertIn("重叠", str(overlap_ctx.exception))
            self.assertEqual(repeat_file.read_text(encoding="utf-8"), before_overlap)

            # 5) Large diff is bounded to 120 lines / 4 KiB with truncation notice
            big_edit = ws / "big_diff.txt"
            big_edit.write_text(
                "\n".join(f"old_line_{i:03d}_" + ("x" * 40) for i in range(150)) + "\n",
                encoding="utf-8",
            )
            old_block = "\n".join(f"old_line_{i:03d}_" + ("x" * 40) for i in range(150))
            new_block = "\n".join(f"new_line_{i:03d}_" + ("y" * 40) for i in range(150))
            big_res = await edit_file_tool(ws).execute(
                {
                    "path": "big_diff.txt",
                    "edits": [{"oldText": old_block, "newText": new_block}],
                },
                _noop_progress,
                None,
            )
            big_res_text = _result_text(big_res)
            self.assertIn("[diff 已截断]", big_res_text)
            diff_only_lines = big_res_text.splitlines()[1:-1]
            self.assertLessEqual(len(diff_only_lines), MAX_DIFF_LINES)
            self.assertLessEqual(
                len("\n".join(diff_only_lines).encode("utf-8")), MAX_DIFF_BYTES
            )

    async def test_write_outside_workspace_read_before_write_prompt_and_delete_compat(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            outside_target = root / "outside_dir" / "nested" / "note.txt"

            writer = write_file_tool(None)
            self.assertIn("read_file", writer.definition.description)
            self.assertIn("edit_file", writer.definition.description)
            self.assertIn("审批", writer.definition.description)

            w_res = await writer.execute(
                {"path": str(outside_target), "content": "hello\nworld\n"},
                _noop_progress,
                None,
            )
            self.assertEqual(
                outside_target.read_text(encoding="utf-8"), "hello\nworld\n"
            )
            self.assertEqual(
                w_res.metadata,
                {"path": str(outside_target), "characters": len("hello\nworld\n")},
            )
            self.assertEqual(
                list(outside_target.parent.iterdir()),
                [outside_target],
            )

            # delete_file remains workspace-only and cleanly compatible with _file_io
            ws_file = ws / "temp.txt"
            ws_file.write_text("bye", encoding="utf-8")
            del_tool = delete_file_tool(ws)
            del_res = await del_tool.execute({"path": "temp.txt"}, _noop_progress, None)
            self.assertFalse(ws_file.exists())
            trash_rel = del_res.metadata["trash_path"]
            assert isinstance(trash_rel, str)
            self.assertTrue((ws / trash_rel).is_file())

            with self.assertRaises(ToolError):
                await del_tool.execute(
                    {"path": str(outside_target)}, _noop_progress, None
                )
            self.assertTrue(outside_target.is_file())


if __name__ == "__main__":
    unittest.main()
