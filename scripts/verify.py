import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path
from shutil import which

PERSISTENCE_HELPER_PACKAGES: tuple[str, ...] = (
    "roles",
    "settings",
    "conversations",
    "role_memory",
    "storage",
    "traces",
    "tasks",
    "inbox",
)

MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")

SLOW_SUBPROCESS_TEST_FILES: frozenset[str] = frozenset(
    {
        "test_capability_evaluation.py",
        "test_desktop.py",
        "test_context_evaluation.py",
        "test_memory_evaluation.py",
        "test_role_evaluation.py",
        "test_tool_loop_evaluation.py",
        "test_tools_evaluation.py",
    }
)


def discover_fast_python_tests(tests_dir: Path = Path("tests")) -> tuple[str, ...]:
    """Return unittest module names for all non-desktop-subprocess test suites."""
    return tuple(
        f"tests.{path.stem}"
        for path in sorted(tests_dir.glob("test_*.py"))
        if path.name not in SLOW_SUBPROCESS_TEST_FILES
    )


def verify_repository_classes(root: Path = Path("src/virtualmate")) -> None:
    """Reject domain model definitions or imports inside persistence modules."""
    violations = []
    model_definitions = {
        "BaseModel",
        "create_model",
        "dataclass",
        "make_dataclass",
        "NamedTuple",
        "TypedDict",
    }
    persistence_paths = sorted(
        {
            *root.rglob("repository.py"),
            *(
                path
                for pkg in PERSISTENCE_HELPER_PACKAGES
                if (root / pkg).is_dir()
                for path in (root / pkg).glob("_*.py")
                if not path.name.startswith("__")
            ),
        }
    )
    for path in persistence_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and (
                node.bases
                or node.decorator_list
                or any(isinstance(member, ast.AnnAssign) for member in node.body)
            ):
                violations.append(
                    f"{path}:{node.lineno}: define {node.name} in a model module"
                )
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for name in node.names:
                    if name.name in model_definitions:
                        violations.append(
                            f"{path}:{node.lineno}: model definition import {name.name}"
                        )
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in model_definitions
            ):
                violations.append(
                    f"{path}:{node.lineno}: model definition call {node.func.attr}"
                )
    if violations:
        raise SystemExit("\n".join(violations))


def verify_tool_modules(tools_dir: Path) -> None:
    """Reject multiple direct Tool constructors in a single built-in tool module."""
    violations = []
    for path in sorted(tools_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        lines = sorted(
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Tool"
        )
        if len(lines) > 1:
            violations.append(
                f"{path}:{lines[1]}: define one tool per file "
                f"(Tool constructors on lines {', '.join(map(str, lines))})"
            )
    if violations:
        raise SystemExit("\n".join(violations))


def verify_agent_event_producers() -> None:
    """Ensure AgentEvent subclasses are constructed only in agent/loop.py."""
    events_path = Path("src/virtualmate/agent/events.py")
    loop_path = Path("src/virtualmate/agent/loop.py")
    events_tree = ast.parse(
        events_path.read_text(encoding="utf-8"), filename=str(events_path)
    )
    event_classes = {
        node.name
        for node in events_tree.body
        if isinstance(node, ast.ClassDef)
        and any(
            isinstance(base, ast.Name) and base.id == "RunEvent" for base in node.bases
        )
    }
    if not event_classes:
        raise SystemExit(f"{events_path}: expected RunEvent subclasses")

    constructors = {
        "model_validate",
        "model_validate_json",
        "model_validate_strings",
        "model_construct",
    }
    violations = []
    for path in sorted(Path("src/virtualmate").rglob("*.py")):
        if path in (events_path, loop_path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        aliases = set(event_classes)
        imports_agent_events = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for item in node.names:
                    if item.name == "AgentEvent" or item.name in event_classes:
                        imports_agent_events = True
                    if item.name in event_classes and item.asname:
                        aliases.add(item.asname)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id in aliases:
                violations.append(
                    f"{path}:{node.lineno}: construct {func.id} only in {loop_path}"
                )
            elif isinstance(func, ast.Attribute):
                if func.attr in event_classes:
                    violations.append(
                        f"{path}:{node.lineno}: construct {func.attr} only in {loop_path}"
                    )
                elif (
                    func.attr in constructors
                    and isinstance(func.value, ast.Name)
                    and func.value.id in aliases
                ):
                    violations.append(
                        f"{path}:{node.lineno}: construct {func.value.id} only in {loop_path}"
                    )
                elif (
                    func.attr in constructors
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr in event_classes
                ):
                    violations.append(
                        f"{path}:{node.lineno}: construct {func.value.attr} only in {loop_path}"
                    )
                elif (
                    imports_agent_events
                    and func.attr == "model_copy"
                    and (
                        (
                            isinstance(func.value, ast.Name)
                            and (
                                "event" in func.value.id.lower()
                                or func.value.id == "ending"
                            )
                        )
                        or (
                            isinstance(func.value, ast.Attribute)
                            and "event" in func.value.attr.lower()
                        )
                    )
                ):
                    violations.append(
                        f"{path}:{node.lineno}: do not mutate AgentEvent via model_copy outside {loop_path}"
                    )
    if violations:
        raise SystemExit("\n".join(violations))


def verify_python_docstrings(root: Path = Path("src/virtualmate")) -> None:
    """Ensure every Python module and function under root defines a docstring."""
    violations = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if not ast.get_docstring(tree):
            violations.append(f"{path}:1: missing module docstring (see AGENTS.md)")
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and not ast.get_docstring(node):
                violations.append(
                    f"{path}:{node.lineno}: missing docstring for {node.name} (see AGENTS.md)"
                )
    if violations:
        raise SystemExit("\n".join(violations))


def verify_doc_links(root: Path = Path(".")) -> None:
    """Verify relative Markdown links in root docs and docs/ (excluding archived eval results)."""
    md_paths: list[Path] = [
        path
        for path in (root / "AGENTS.md", root / "README.md", root / "GLOSSARY.md")
        if path.is_file()
    ]
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        for path in sorted(docs_dir.rglob("*.md")):
            parts = path.parts
            if any(
                parts[i : i + 2] == ("evaluations", "results")
                for i in range(len(parts) - 1)
            ):
                continue
            md_paths.append(path)

    violations = []
    for md_path in md_paths:
        in_fence = False
        fence_char = ""
        text = md_path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("```", "~~~")):
                marker = stripped[0]
                if not in_fence:
                    in_fence = True
                    fence_char = marker
                elif marker == fence_char:
                    in_fence = False
                    fence_char = ""
                continue
            if in_fence:
                continue
            for raw_target in MARKDOWN_LINK_RE.findall(line):
                target = raw_target.strip()
                if not target or target.startswith(
                    ("http://", "https://", "mailto:", "#")
                ):
                    continue
                target_path = target.split("#", 1)[0].split("?", 1)[0].strip()
                if not target_path:
                    continue
                resolved = (md_path.parent / target_path).resolve()
                if not resolved.exists():
                    violations.append(
                        f"{md_path}:{lineno}: broken relative link '{target}'"
                    )
    if violations:
        raise SystemExit("\n".join(violations))


def main() -> None:
    """Run static architecture checks, linters, type checks, and test suites."""
    parser = argparse.ArgumentParser(
        description="Run static checks, tests, and optional full E2E verification."
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Run all static checks and in-memory unit tests, skipping slow subprocess and Electron E2E suites.",
    )
    args = parser.parse_args()

    verify_repository_classes()
    verify_tool_modules(Path("src/virtualmate/agent/tools"))
    verify_agent_event_producers()
    verify_python_docstrings()
    verify_doc_links()
    python_paths = ("src/virtualmate", "tests", "scripts")
    npm = which("npm") or "npm"

    commands: list[tuple[str, ...]] = [
        ("ruff", "format", "--check", *python_paths),
        ("ruff", "check", *python_paths),
        (
            "mypy",
            "--platform",
            "win32",
            "--cache-dir",
            ".mypy_cache/win32",
            *python_paths,
        ),
        (
            "mypy",
            "--platform",
            "linux",
            "--cache-dir",
            ".mypy_cache/linux",
            *python_paths,
        ),
        ("lint-imports",),
        (npm, "run", "check:fast"),
    ]
    if args.fast:
        commands.append(
            (sys.executable, "-m", "unittest", *discover_fast_python_tests())
        )
    else:
        commands.extend(
            (
                (sys.executable, "-m", "unittest", "discover", "-s", "tests"),
                (npm, "run", "test:desktop"),
            )
        )
    for command in commands:
        subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
