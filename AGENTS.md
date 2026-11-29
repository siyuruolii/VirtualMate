## Architecture

Before adding a module or changing cross-module dependencies, read [the architecture guide](docs/architecture.md).

Before defining or changing data models or persistence code, read the model and persistence separation rules in [the architecture guide](docs/architecture.md#数据模型与持久化分离).

Before proposing a consequential design change or investigating a regression, read [the engineering workflow](docs/engineering-workflow.md).

Before renaming a field, follow the [field change workflow](docs/engineering-workflow.md#字段改名).

Before changing how replies use conversation history or role memory, read [the evaluation guide](docs/evaluation.md).

Before resetting development data or removing generated artifacts, read the data reset and evidence preservation rules in [the engineering workflow](docs/engineering-workflow.md).

## Python backend

Give every Python file under `src/virtualmate/` a module docstring and every function and method a docstring, including private helpers and nested functions. State the responsibility and relevant boundary conditions, side effects, or implementation details concisely. Update the docstrings when the behavior they describe changes.

When exploring the backend, use docstrings to navigate. Read the implementation and follow the relevant call paths before drawing conclusions about behavior.

## Testing

In async UI/IPC tests (e.g., Playwright / Electron E2E), await the post-action state transition (expected list count, updated item, or detachment of removed items) before asserting; never rely on `waitFor()` for an element already visible before the action or fixed sleeps.

In cross-process or controlled-fixture tests (e.g., `chat.stop` / cancel flows over stdin + loopback TCP), synchronize on an explicit protocol handshake (`{"hold_cancel": true, "ack": true}` -> `{"hold_cancel_ack": true}`, sent after any initial stream events) or observable subprocess output before sending control signals, rather than signaling readiness immediately after socket `flush()`.

For local iteration and intermediate multi-agent slices, run targeted unit tests plus `uv run --locked python scripts/verify.py --fast` (which covers static checks, frontend fast checks, and all non-desktop-subprocess unit tests); avoid repeating slow desktop-subprocess suites (`tests.test_desktop`, `tests.test_*_evaluation`) across intermediate handoffs, and rely on Ubuntu CI (`scripts/verify.py`) for full Python + Electron E2E regression on PR branches. Because `tests/test_*_evaluation.py` already runs every fixture suite in both default-capture and `--metadata-only` modes, run `python -m virtualmate.evaluation run --mode fixture` only when generating `.scratch/eval/` artifacts for `compare` or `promote` (scoped with `--suite <changed>` when possible).

## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the five default triage labels. See `docs/agents/triage-labels.md`.

### Domain docs

Use a single-context layout. See `docs/agents/domain.md`.
