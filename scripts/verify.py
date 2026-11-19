import ast
import subprocess
import sys
from pathlib import Path
from shutil import which


def verify_repository_classes() -> None:
    violations = []
    model_definitions = {
        "BaseModel",
        "create_model",
        "dataclass",
        "make_dataclass",
        "NamedTuple",
        "TypedDict",
    }
    for path in sorted(Path("src/virtualmate").rglob("repository.py")):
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


def main() -> None:
    verify_repository_classes()
    verify_tool_modules(Path("src/virtualmate/agent/tools"))
    python_paths = ("src/virtualmate", "tests", "scripts")
    for command in (
        ("ruff", "format", "--check", *python_paths),
        ("ruff", "check", *python_paths),
        ("mypy", *python_paths),
        ("lint-imports",),
        (sys.executable, "-m", "unittest", "discover", "-s", "tests"),
        (which("npm") or "npm", "run", "check"),
    ):
        subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
