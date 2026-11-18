import subprocess
import sys


def main() -> None:
    python_paths = ("virtualmate", "tests", "scripts")
    for command in (
        ("ruff", "format", "--check", *python_paths),
        ("ruff", "check", *python_paths),
        ("mypy", *python_paths),
        ("lint-imports",),
        (sys.executable, "-m", "unittest", "discover", "-s", "tests"),
    ):
        subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
