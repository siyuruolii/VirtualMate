VirtualMate is a local single-user role-centric desktop agent: `src/virtualmate/` (Python 3.13 backend, SQLite `v9`, OpenAI-compatible adapters) and `src/desktop/` + `src/renderer/` (Electron + React UI).

## Navigation

| When changing | Read |
| --- | --- |
| Modules, cross-package imports, models, or persistence | [Architecture guide](docs/architecture.md) (and [model/persistence split](docs/architecture.md#数据模型与持久化分离)) |
| Architecture tradeoffs, field renames, or data resets | [Engineering workflow](docs/engineering-workflow.md) |
| Replies, conversation history, memory, or evaluations | [Evaluation guide](docs/evaluation.md) |
| Domain terminology or system-wide constraints | [Glossary](GLOSSARY.md) and relevant ADRs in `docs/adr/` |
| Desktop launch, env vars, workspace tools, or local data dir | [Desktop guide](docs/desktop.md) |

## Guardrails

| Rule | Enforced by |
| --- | --- |
| Every file & function/nested function under `src/virtualmate/` has an accurate docstring | `verify_python_docstrings` (`scripts/verify.py`) |
| Persistence modules (`repository.py`, `<pkg>/_*.py`) define zero model classes and import zero model-definition primitives | `verify_repository_classes` (`scripts/verify.py`) |
| Built-in tool modules under `agent/tools/` define at most one `Tool(...)` per file | `verify_tool_modules` (`scripts/verify.py`) |
| `AgentEvent` subclasses are constructed/copied only in `agent/loop.py` | `verify_agent_event_producers` (`scripts/verify.py`) |
| Package boundaries and model/persistence isolation | `lint-imports` (`pyproject.toml`) |
| Cross-platform strict typing (`win32` + `linux`) & Python lint/format | `mypy` + `ruff` (`scripts/verify.py`) |
| Relative links in active Markdown docs resolve on disk | `verify_doc_links` (`scripts/verify.py`) |
| No fixed `waitForTimeout` sleeps in Electron E2E tests | `eslint` (`eslint.config.mjs`) |
| Active docs & Python backend stay synced with `storage.SCHEMA_VERSION` / `DB_FILENAME` | `verify_schema_version_sync` (`scripts/verify.py`) |

- Navigate the Python backend via module/function docstrings, read real call paths before concluding behavior, and update docstrings whenever behavior changes.
- Synchronize async E2E assertions on state transitions (e.g., `waitForCount` in `src/desktop/tests/ui-helpers.mjs`) and cross-process cancels on the `hold_cancel` → `hold_cancel_ack` barrier (see [Engineering workflow](docs/engineering-workflow.md#测试同步与防竞态约定)).
- For local slices, run targeted unit tests + `uv run --locked python scripts/verify.py --fast` (avoid repeating slow `test_desktop` / `test_*_evaluation` suites locally, and avoid re-running `evaluation run --mode fixture` unless generating `.scratch/eval/` artifacts).

## Agent skills

- GitHub Issues & `gh` conventions: [issue-tracker.md](docs/agents/issue-tracker.md)
- Five canonical triage labels: [triage-labels.md](docs/agents/triage-labels.md)
- Single-context domain docs (`GLOSSARY.md` + `docs/adr/`): [domain.md](docs/agents/domain.md)
