"""验证 scripts/verify.py 中的 AST、docstring、持久化分离与文档链接静态守卫。"""

import importlib.util
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, cast


class _VerifyModule(Protocol):
    verify_python_docstrings: Callable[[Path], None]
    verify_doc_links: Callable[[Path], None]
    verify_repository_classes: Callable[[Path], None]
    verify_schema_version_sync: Callable[[Path], None]


def _load_verify_module() -> _VerifyModule:
    verify_path = Path(__file__).resolve().parent.parent / "scripts" / "verify.py"
    spec = importlib.util.spec_from_file_location(
        "virtualmate_verify_script", verify_path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load {verify_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return cast(_VerifyModule, module)


verify_script = _load_verify_module()


class VerifyGuardrailsTest(unittest.TestCase):
    """Verify static repository guardrails fail on real violations and pass when clean."""

    def test_verify_python_docstrings_accepts_module_and_nested_docstrings(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "sample.py"
            target.write_text(
                '"""Module doc."""\n\n'
                "def outer() -> None:\n"
                '    """Outer doc."""\n\n'
                "    def inner() -> None:\n"
                '        """Inner doc."""\n'
                "        return None\n",
                encoding="utf-8",
            )
            verify_script.verify_python_docstrings(root)

    def test_verify_python_docstrings_rejects_missing_module_and_nested_docstrings(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "missing_mod.py"
            target.write_text(
                'def outer() -> None:\n    """Outer doc."""\n    return None\n',
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                verify_script.verify_python_docstrings(root)
            self.assertIn("missing module docstring", str(ctx.exception))

            target.write_text(
                '"""Module doc."""\n\n'
                "def outer() -> None:\n"
                '    """Outer doc."""\n\n'
                "    def inner() -> None:\n"
                "        return None\n",
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx2:
                verify_script.verify_python_docstrings(root)
            self.assertIn("missing docstring for inner", str(ctx2.exception))

    def test_verify_doc_links_ignores_fences_and_rejects_broken_relative_link(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            (root / "GLOSSARY.md").write_text("# Glossary\n", encoding="utf-8")
            (docs / "guide.md").write_text(
                "[Glossary](../GLOSSARY.md)\n"
                "[Web](https://example.com)\n"
                "[Anchor](#section)\n"
                "```markdown\n"
                "[Ignored](does-not-exist.md)\n"
                "```\n",
                encoding="utf-8",
            )
            archived = docs / "evaluations" / "results"
            archived.mkdir(parents=True)
            (archived / "summary.md").write_text(
                "[Historical](missing-historical.md)\n",
                encoding="utf-8",
            )
            verify_script.verify_doc_links(root)

            (docs / "guide.md").write_text(
                "[Broken](missing-target.md)\n",
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                verify_script.verify_doc_links(root)
            self.assertIn(
                "broken relative link 'missing-target.md'", str(ctx.exception)
            )

    def test_verify_repository_classes_rejects_models_in_persistence_helpers(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conv_dir = root / "conversations"
            conv_dir.mkdir()
            helper = conv_dir / "_helper.py"
            helper.write_text(
                "def pure_helper(value: int) -> int:\n"
                '    """Return incremented value."""\n'
                "    return value + 1\n",
                encoding="utf-8",
            )
            verify_script.verify_repository_classes(root)

            helper.write_text(
                "from typing import TypedDict\n\nclass RowDict(TypedDict):\n    id: str\n",
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx:
                verify_script.verify_repository_classes(root)
            self.assertIn("RowDict", str(ctx.exception))

    def test_verify_schema_version_sync_accepts_synced_and_rejects_drifts(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage_dir = root / "src" / "virtualmate" / "storage"
            storage_dir.mkdir(parents=True)
            (storage_dir / "__init__.py").write_text(
                '"""Storage."""\n\nSCHEMA_VERSION = 9\nDB_FILENAME = f"virtualmate-v{SCHEMA_VERSION}.sqlite3"\n',
                encoding="utf-8",
            )
            app_dir = root / "src" / "virtualmate" / "desktop"
            app_dir.mkdir(parents=True)
            (app_dir / "__main__.py").write_text(
                '"""Desktop."""\n\nfrom virtualmate.storage import DB_FILENAME\n',
                encoding="utf-8",
            )
            docs_dir = root / "docs"
            docs_dir.mkdir()
            (root / "AGENTS.md").write_text("SQLite `v9`\n", encoding="utf-8")
            (root / "README.md").write_text(
                "`virtualmate-v9.sqlite3`\n", encoding="utf-8"
            )
            (docs_dir / "desktop.md").write_text(
                "使用 `virtualmate-v9.sqlite3`（`SCHEMA_VERSION = 9`），原 `virtualmate.sqlite3` 至 `virtualmate-v8.sqlite3` 保留。\n",
                encoding="utf-8",
            )
            (docs_dir / "architecture.md").write_text(
                "`TRACE_SCHEMA_VERSION = 1` 与 `virtualmate-v9.sqlite3`\n",
                encoding="utf-8",
            )
            (docs_dir / "evaluation.md").write_text(
                "`TRACE_SCHEMA_VERSION = 1` 与 `virtualmate-v9.sqlite3`\n",
                encoding="utf-8",
            )
            verify_script.verify_schema_version_sync(root)

            # Reject stale DB filename and SQLite version in active hub docs
            (root / "AGENTS.md").write_text("SQLite `v8`\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx_doc:
                verify_script.verify_schema_version_sync(root)
            self.assertIn("stale SQLite version 8", str(ctx_doc.exception))
            (root / "AGENTS.md").write_text("基于SQLite v8 构建\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx_cjk:
                verify_script.verify_schema_version_sync(root)
            self.assertIn("stale SQLite version 8", str(ctx_cjk.exception))
            (root / "AGENTS.md").write_text("SQLite `v9`\n", encoding="utf-8")

            # Reject hardcoded DB filename literal outside storage/__init__.py
            (app_dir / "__main__.py").write_text(
                '"""Desktop."""\n\nPATH = "virtualmate-v9.sqlite3"\n',
                encoding="utf-8",
            )
            with self.assertRaises(SystemExit) as ctx_code:
                verify_script.verify_schema_version_sync(root)
            self.assertIn("virtualmate.storage.DB_FILENAME", str(ctx_code.exception))
