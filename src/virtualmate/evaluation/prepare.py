"""实现评估 Stage-1 环境预构建（prepare）、单文件 SQLite 快照克隆与 SHA-256 校验。"""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

from pydantic import JsonValue

from virtualmate.conversations import Conversations
from virtualmate.messages import AssistantMessage, Message, TextContent, UserMessage
from virtualmate.role_memory import MemoryCategory, RoleMemories, RoleMemory
from virtualmate.roles import Roles
from virtualmate.settings import AppSettings, GlobalCapabilitySettings
from virtualmate.storage import connect

from .benchmarks import (
    BenchmarkAdapter,
    get_benchmark_adapter,
    has_benchmark_adapter,
)
from .io_utils import (
    atomic_write_text,
    backup_sqlite_snapshot,
    collect_git_info,
    remove_tree,
    sha256_file,
)
from .models import (
    EvalTrack,
    MemoryRecordSnapshot,
    PreparedSnapshot,
    PrepareManifest,
    WorkspaceFileSnapshot,
)
from .redaction import redact_eval_text
from .session import EvalCase
from .spec_models import TaskSetupSpec, TaskSpec, load_task_specs_toml
from .suites import CAPABILITY_SUITE_NAMES, get_capability_tasks, get_cases

_WORKSPACE_DOMAINS: frozenset[str] = frozenset(
    {"workspace_read", "workspace_write", "host_command", "all"}
)
_VALID_MEMORY_CATEGORIES: frozenset[str] = frozenset(
    {"preference", "profile", "relationship", "project", "note"}
)


def make_snapshot_key(case_id: str, repeat_index: int = 1) -> str:
    """生成 PreparedSnapshot 唯一查找键（<case_id>__trial-<repeat_index>）。"""
    return f"{case_id}__trial-{repeat_index}"


def load_tasks_from_path(
    tasks_file: Path,
    *,
    case_ids: Sequence[str] | None = None,
) -> tuple[TaskSpec, ...]:
    """从单个 TOML/JSON 文件或目录加载并校验 TaskSpec 列表，支持按 case_ids 过滤。"""
    resolved = tasks_file.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Tasks path not found: {resolved}")

    loaded: list[TaskSpec] = []
    if resolved.is_dir():
        toml_files = sorted(resolved.glob("*.toml"))
        if not toml_files:
            raise ValueError(f"No .toml task files found in {resolved}")
        for path in toml_files:
            loaded.extend(load_task_specs_toml(path))
    elif resolved.suffix.lower() == ".json":
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError(f"Expected JSON array of TaskSpec in {resolved}")
        for item in raw:
            loaded.append(TaskSpec.model_validate_json(json.dumps(item)))
    else:
        loaded.extend(load_task_specs_toml(resolved))

    seen_ids: set[str] = set()
    for spec in loaded:
        if spec.id in seen_ids:
            raise ValueError(f"Duplicate TaskSpec id {spec.id!r} in {resolved}")
        seen_ids.add(spec.id)

    if case_ids is None:
        return tuple(loaded)

    by_id = {spec.id: spec for spec in loaded}
    unknown = [cid for cid in case_ids if cid not in by_id]
    if unknown:
        raise ValueError(f"Unknown task ID(s) in {resolved}: {', '.join(unknown)}")
    ordered: list[TaskSpec] = []
    picked: set[str] = set()
    for cid in case_ids:
        if cid not in picked:
            picked.add(cid)
            ordered.append(by_id[cid])
    return tuple(ordered)


def task_needs_workspace(setup: TaskSetupSpec) -> bool:
    """判断 TaskSetupSpec 是否需要为桌面子进程挂载隔离工作区目录。"""
    return (
        setup.needs_workspace
        or bool(setup.workspace_files)
        or any(domain in _WORKSPACE_DOMAINS for domain in setup.enabled_domains)
    )


def settings_from_domains(enabled_domains: Sequence[str]) -> GlobalCapabilitySettings:
    """将 TaskSetupSpec.enabled_domains 映射为严格校验的 GlobalCapabilitySettings。"""
    domains = {item.strip() for item in enabled_domains if item.strip()}
    enable_all = "all" in domains
    return GlobalCapabilitySettings(
        default_workspace_dir=None,
        workspace_read_enabled=enable_all or ("workspace_read" in domains),
        workspace_write_enabled=enable_all or ("workspace_write" in domains),
        web_enabled=enable_all or ("web" in domains),
        host_command_enabled=enable_all or ("host_command" in domains),
    )


def memories_to_snapshots(
    memories: Sequence[RoleMemory],
    *,
    capture_content: bool = True,
) -> tuple[MemoryRecordSnapshot, ...]:
    """将业务 RoleMemory 序列脱敏转换为不可变 MemoryRecordSnapshot 元组。"""
    items: list[MemoryRecordSnapshot] = []
    for mem in memories:
        items.append(
            MemoryRecordSnapshot(
                id=mem.id,
                role_id=mem.role_id,
                category=mem.category,
                text=redact_eval_text(mem.text) if capture_content else "",
                keywords=mem.keywords if capture_content else (),
                status=mem.status,
                pinned=mem.pinned,
                superseded_by=mem.superseded_by,
                source_entry_id=mem.source_entry_id,
                expires_at=mem.expires_at,
                created_at=mem.created_at,
                updated_at=mem.updated_at,
                last_recalled_at=mem.last_recalled_at,
            )
        )
    return tuple(items)


def capture_workspace_snapshot(
    workspace_dir: Path | None,
    *,
    capture_content: bool = True,
    max_preview_chars: int = 2000,
) -> tuple[WorkspaceFileSnapshot, ...]:
    """扫描工作区文件列表，计算 SHA-256 并按零正文策略生成脱敏预览快照。"""
    if workspace_dir is None or not workspace_dir.is_dir():
        return ()

    base_resolved = workspace_dir.resolve()
    snapshots: list[WorkspaceFileSnapshot] = []
    for path in sorted(base_resolved.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(base_resolved).as_posix()
        raw_bytes = path.read_bytes()
        digest = sha256_file(path)
        size_bytes = len(raw_bytes)
        is_binary = b"\x00" in raw_bytes
        decoded_text: str | None = None
        if not is_binary:
            try:
                decoded_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                is_binary = True

        preview: str | None = None
        truncated = False
        if capture_content and not is_binary and decoded_text is not None:
            scrubbed_full = redact_eval_text(decoded_text)
            if len(scrubbed_full) > max_preview_chars:
                truncated = True
                preview = redact_eval_text(decoded_text, max_chars=max_preview_chars)
            else:
                preview = scrubbed_full

        snapshots.append(
            WorkspaceFileSnapshot(
                relative_path=rel,
                size_bytes=size_bytes,
                sha256=digest,
                preview=preview,
                truncated=truncated,
                is_binary=is_binary,
            )
        )
    return tuple(snapshots)


def _safe_workspace_target(workspace_dir: Path, rel_path: str) -> Path:
    """校验相对路径未越界工作区根目录后返回目标文件绝对路径。"""
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm:
        raise ValueError("Workspace file relative path must not be empty.")
    base = workspace_dir.resolve()
    target = (base / norm).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ValueError(
            f"Workspace file path escapes workspace root: {rel_path!r}"
        ) from exc
    return target


def seed_workspace_files(workspace_dir: Path, files: dict[str, str]) -> None:
    """在隔离工作区目录下安全写入初始测试文件。"""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        target = _safe_workspace_target(workspace_dir, rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def _parse_seed_memory_category(raw: JsonValue) -> MemoryCategory:
    """校验并转换种子记忆分类字符串。"""
    if isinstance(raw, str) and raw in _VALID_MEMORY_CATEGORIES:
        return cast(MemoryCategory, raw)
    raise ValueError(f"Unsupported seed memory category: {raw!r}")


def _build_seed_messages(seed_history: Sequence[dict[str, JsonValue]]) -> list[Message]:
    """将 TaskSetupSpec.seed_history 字典列表转换为会话 Message 实例列表。"""
    messages: list[Message] = []
    for item in seed_history:
        role = item.get("role", "user")
        raw_text = item.get("content", item.get("text", ""))
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError(f"Seed history message missing non-empty text: {item!r}")
        raw_id = item.get("message_id")
        msg_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else uuid4().hex
        if role == "user":
            messages.append(
                UserMessage(message_id=msg_id, content=(TextContent(text=raw_text),))
            )
        elif role == "assistant":
            raw_finish = item.get("finish_reason", "stop")
            finish_reason: Literal[
                "stop", "length", "tool_calls", "content_filter", "error", "interrupted"
            ] = "stop"
            if raw_finish in (
                "stop",
                "length",
                "tool_calls",
                "content_filter",
                "error",
                "interrupted",
            ):
                finish_reason = cast(
                    Literal[
                        "stop",
                        "length",
                        "tool_calls",
                        "content_filter",
                        "error",
                        "interrupted",
                    ],
                    raw_finish,
                )
            messages.append(
                AssistantMessage(
                    message_id=msg_id,
                    content=(TextContent(text=raw_text),),
                    finish_reason=finish_reason,
                )
            )
        else:
            raise ValueError(f"Unsupported seed history role: {role!r}")
    return messages


def seed_task_environment(
    task: TaskSpec,
    work_dir: Path,
    *,
    capture_content: bool = True,
) -> tuple[str, tuple[MemoryRecordSnapshot, ...], tuple[WorkspaceFileSnapshot, ...]]:
    """按 TaskSpec 在 work_dir 预置零 WAL 伴生的业务库、角色、记忆、历史与工作区文件。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    setup = task.setup
    needs_ws = task_needs_workspace(setup)
    workspace_dir: Path | None = None
    if needs_ws:
        workspace_dir = work_dir / "project" / ".virtualmate" / "workspace"
        seed_workspace_files(workspace_dir, setup.workspace_files)

    staging_db = work_dir / f".staging-{uuid4().hex[:8]}.sqlite3"
    final_db = work_dir / "virtualmate-v7.sqlite3"
    role_id = ""
    initial_memories: tuple[MemoryRecordSnapshot, ...] = ()

    try:
        with closing(connect(staging_db)) as conn:
            roles = Roles(conn)
            soul = (
                setup.role_soul.strip()
                or "你是小岚，性格温和、务实。用简短自然的中文回答，不说教。"
            )
            role = roles.create(
                name=setup.role_name,
                soul=soul,
                summary=setup.role_summary or None,
                relationship=setup.role_relationship or None,
                example_dialogue=setup.example_dialogue or None,
            )
            role_id = role.id
            AppSettings(conn).update(settings_from_domains(setup.enabled_domains))

            memories_repo = RoleMemories(conn)
            for item in setup.seed_memories:
                raw_text = item.get("text", "")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise ValueError(f"Seed memory missing non-empty 'text': {item!r}")
                category = _parse_seed_memory_category(
                    item.get("category", "preference")
                )
                raw_kw = item.get("keywords", [])
                keywords = (
                    [str(k) for k in raw_kw if isinstance(k, str) and k.strip()]
                    if isinstance(raw_kw, list)
                    else []
                )
                pinned = bool(item.get("pinned", False))
                raw_expires = item.get("expires_at")
                expires_at = raw_expires if isinstance(raw_expires, str) else None
                raw_ttl = item.get("ttl_days")
                ttl_days = (
                    raw_ttl
                    if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool)
                    else None
                )
                created = memories_repo.add(
                    role_id,
                    raw_text,
                    category=category,
                    keywords=keywords,
                    pinned=pinned,
                    expires_at=expires_at,
                    ttl_days=ttl_days,
                )
                if item.get("status") == "archived":
                    memories_repo.archive(role_id, created.id)

            if setup.seed_history:
                conversations = Conversations(conn)
                conv = conversations.for_role(role_id)
                seed_messages = _build_seed_messages(setup.seed_history)
                conversations.append_batch(conv.id, tuple(seed_messages))

            stored_memories = memories_repo.list_for_role(role_id, status="all")
            initial_memories = memories_to_snapshots(
                stored_memories,
                capture_content=capture_content,
            )

        backup_sqlite_snapshot(staging_db, final_db)
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{staging_db}{suffix}").unlink(missing_ok=True)

    initial_workspace_files = capture_workspace_snapshot(
        workspace_dir, capture_content=capture_content
    )
    return role_id, initial_memories, initial_workspace_files


def _snapshot_checkpoint_path(output: Path, case_id: str, repeat_index: int) -> Path:
    """构造单条 PreparedSnapshot 的原子检查点文件路径。"""
    return output / "state" / "snapshots" / f"{case_id}__trial-{repeat_index}.json"


def _snapshot_work_dir(output: Path, case_id: str, repeat_index: int) -> Path:
    """构造单条 PreparedSnapshot 的隔离快照目录路径。"""
    return output / "snapshots" / case_id / f"trial-{repeat_index}"


def _prepare_single_task_snapshot(
    task: TaskSpec,
    repeat_index: int,
    *,
    output: Path,
) -> PreparedSnapshot:
    """为单个 TaskSpec 与 repeat_index 构造零 WAL 伴生文件的隔离快照。"""
    snap_dir = _snapshot_work_dir(output, task.id, repeat_index)
    remove_tree(snap_dir)
    _, initial_memories, initial_workspace_files = seed_task_environment(
        task, snap_dir, capture_content=task.setup.capture_content
    )
    db_path = snap_dir / "virtualmate-v7.sqlite3"
    ws_dir = snap_dir / "project" / ".virtualmate" / "workspace"
    return PreparedSnapshot(
        case_id=task.id,
        suite=task.suite,
        repeat_index=repeat_index,
        work_dir=str(snap_dir.resolve()),
        business_db_path=str(db_path.resolve()),
        business_db_sha256=sha256_file(db_path),
        trace_db_path=None,
        workspace_dir=str(ws_dir.resolve()) if ws_dir.is_dir() else None,
        initial_memories=initial_memories,
        initial_workspace_files=initial_workspace_files,
        prepared_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )


def _prepare_legacy_case_snapshot(
    case_id: str,
    suite: str,
    repeat_index: int,
    *,
    output: Path,
) -> PreparedSnapshot:
    """为传统 EvalCase 构造干净的空隔离目录快照记录。"""
    snap_dir = _snapshot_work_dir(output, case_id, repeat_index)
    remove_tree(snap_dir)
    snap_dir.mkdir(parents=True, exist_ok=True)
    return PreparedSnapshot(
        case_id=case_id,
        suite=suite,
        repeat_index=repeat_index,
        work_dir=str(snap_dir.resolve()),
        business_db_path=None,
        business_db_sha256=None,
        trace_db_path=None,
        workspace_dir=None,
        prepared_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )


def _is_valid_cached_snapshot(
    snapshot: PreparedSnapshot,
    *,
    expected_case_id: str,
    expected_repeat: int,
) -> bool:
    """校验断点续跑加载的快照记录与其 SQLite 文件 SHA-256 完整性。"""
    if snapshot.case_id != expected_case_id or snapshot.repeat_index != expected_repeat:
        return False
    if not Path(snapshot.work_dir).is_dir():
        return False
    if snapshot.business_db_path is not None:
        db_path = Path(snapshot.business_db_path)
        if not db_path.is_file():
            return False
        if snapshot.business_db_sha256 is not None:
            if sha256_file(db_path) != snapshot.business_db_sha256:
                return False
    return True


def _build_manifest(
    *,
    suite: str,
    track: EvalTrack,
    prepared_at: str,
    git_sha: str,
    git_dirty: bool,
    repeats: int,
    snapshots_by_key: dict[tuple[str, int], PreparedSnapshot],
    ordered_keys: Sequence[tuple[str, int]],
) -> PrepareManifest:
    """按任务顺序组装当前已完成快照的 PrepareManifest。"""
    ordered_snaps = tuple(
        snapshots_by_key[key] for key in ordered_keys if key in snapshots_by_key
    )
    return PrepareManifest(
        suite=suite,
        track=track,
        prepared_at=prepared_at,
        git_sha=git_sha,
        git_dirty=git_dirty,
        repeats=repeats,
        snapshots=ordered_snaps,
    )


def prepare_suite(
    *,
    suite: str = "all",
    output: Path,
    repeats: int = 1,
    resume: bool = False,
    workers: int = 1,
    case_ids: Sequence[str] | None = None,
    tasks_file: Path | None = None,
    subset: str | None = None,
    ingest_strategy: str | None = None,
    dataset_dir: Path | None = None,
) -> PrepareManifest:
    """执行 Stage-1 快照预构建：支持并发工作线程、生成零 WAL SQLite 快照并单写者提交检查点与 manifest.json。"""
    if repeats < 1:
        raise ValueError("--repeat must be >= 1.")
    if workers < 1:
        raise ValueError("--workers must be >= 1.")

    resolved_output = output.resolve()
    manifest_path = resolved_output / "manifest.json"
    tasks: tuple[TaskSpec, ...] = ()
    legacy_cases: tuple[EvalCase, ...] = ()
    benchmark_adapter: BenchmarkAdapter | None = None

    if tasks_file is not None:
        tasks = load_tasks_from_path(tasks_file, case_ids=case_ids)
        if not tasks:
            raise ValueError("No tasks selected for prepare.")
        resolved_suite = suite if suite != "all" else tasks[0].suite
        track: EvalTrack = tasks[0].track
        ordered_items: list[tuple[str, str, TaskSpec | None]] = [
            (task.id, task.suite, task) for task in tasks
        ]
    elif suite in CAPABILITY_SUITE_NAMES:
        tasks = get_capability_tasks(suite, case_ids=case_ids)
        if not tasks:
            raise ValueError("No capability tasks selected for prepare.")
        resolved_suite = suite
        track = "capability"
        ordered_items = [(task.id, task.suite, task) for task in tasks]
    elif has_benchmark_adapter(suite):
        benchmark_adapter = get_benchmark_adapter(suite)
        benchmark_adapter.ensure_dataset(dataset_dir=dataset_dir)
        tasks = benchmark_adapter.load_tasks(
            subset=subset,
            case_ids=case_ids,
            dataset_dir=dataset_dir,
        )
        if not tasks:
            raise ValueError("No benchmark tasks selected for prepare.")
        resolved_suite = benchmark_adapter.name
        track = "benchmark"
        ordered_items = [(task.id, task.suite, task) for task in tasks]
    else:
        legacy_cases = get_cases(suite, case_ids)
        if not legacy_cases:
            raise ValueError("No evaluation cases selected for prepare.")
        resolved_suite = suite
        track = "regression"
        ordered_items = [(case.id, case.suite, None) for case in legacy_cases]

    git_sha, git_dirty = collect_git_info()
    prepared_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    snapshots_by_key: dict[tuple[str, int], PreparedSnapshot] = {}
    ordered_keys = [
        (item_id, repeat_idx)
        for item_id, _, _ in ordered_items
        for repeat_idx in range(1, repeats + 1)
    ]

    if resume:
        if not manifest_path.is_file():
            raise ValueError(f"Cannot --resume prepare: missing {manifest_path}.")
        existing_manifest = PrepareManifest.model_validate_json(
            manifest_path.read_text(encoding="utf-8")
        )
        if existing_manifest.suite != resolved_suite:
            raise ValueError(
                f"Cannot --resume prepare with mismatched suite: "
                f"{existing_manifest.suite!r} != {resolved_suite!r}"
            )
        if repeats < existing_manifest.repeats:
            raise ValueError(
                f"Cannot --resume prepare: repeats cannot shrink from "
                f"{existing_manifest.repeats} to {repeats}"
            )
        git_sha = existing_manifest.git_sha
        git_dirty = existing_manifest.git_dirty
        for item_id, _, _ in ordered_items:
            for repeat_idx in range(1, repeats + 1):
                ckpt = _snapshot_checkpoint_path(resolved_output, item_id, repeat_idx)
                if not ckpt.is_file():
                    continue
                try:
                    candidate = PreparedSnapshot.model_validate_json(
                        ckpt.read_text(encoding="utf-8")
                    )
                except ValueError:
                    continue
                if _is_valid_cached_snapshot(
                    candidate, expected_case_id=item_id, expected_repeat=repeat_idx
                ):
                    snapshots_by_key[(item_id, repeat_idx)] = candidate
        for item_id, _, _ in ordered_items:
            for repeat_idx in range(1, repeats + 1):
                if (item_id, repeat_idx) not in snapshots_by_key:
                    remove_tree(
                        _snapshot_work_dir(resolved_output, item_id, repeat_idx)
                    )
    else:
        if resolved_output.exists() and any(resolved_output.iterdir()):
            raise ValueError(
                f"Prepare output directory must not exist or must be empty: {resolved_output}"
            )
        resolved_output.mkdir(parents=True, exist_ok=True)
        initial_manifest = _build_manifest(
            suite=resolved_suite,
            track=track,
            prepared_at=prepared_at,
            git_sha=git_sha,
            git_dirty=git_dirty,
            repeats=repeats,
            snapshots_by_key=snapshots_by_key,
            ordered_keys=ordered_keys,
        )
        atomic_write_text(
            manifest_path, initial_manifest.model_dump_json(indent=2) + "\n"
        )

    if tasks:
        atomic_write_text(
            resolved_output / "task_specs.json",
            json.dumps(
                [task.model_dump(mode="json") for task in tasks],
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
        )

    pending: list[tuple[str, str, TaskSpec | None, int]] = [
        (item_id, item_suite, maybe_task, repeat_idx)
        for item_id, item_suite, maybe_task in ordered_items
        for repeat_idx in range(1, repeats + 1)
        if (item_id, repeat_idx) not in snapshots_by_key
    ]

    def _prepare_one(
        item_id: str,
        item_suite: str,
        maybe_task: TaskSpec | None,
        repeat_idx: int,
    ) -> PreparedSnapshot:
        """在当前线程内构建单条 (case_id, repeat_index) 隔离环境快照。"""
        if benchmark_adapter is not None and maybe_task is not None:
            return benchmark_adapter.prepare_snapshot(
                maybe_task,
                repeat_idx,
                output=resolved_output,
                ingest_strategy=ingest_strategy,
                dataset_dir=dataset_dir,
            )
        if maybe_task is not None:
            return _prepare_single_task_snapshot(
                maybe_task, repeat_idx, output=resolved_output
            )
        return _prepare_legacy_case_snapshot(
            item_id, item_suite, repeat_idx, output=resolved_output
        )

    def _commit_snapshot(item_id: str, repeat_idx: int, snap: PreparedSnapshot) -> None:
        """在主协调线程单写者提交快照检查点、更新 manifest.json 并输出 ASCII 进度。"""
        snapshots_by_key[(item_id, repeat_idx)] = snap
        atomic_write_text(
            _snapshot_checkpoint_path(resolved_output, item_id, repeat_idx),
            snap.model_dump_json(indent=2) + "\n",
        )
        current_manifest = _build_manifest(
            suite=resolved_suite,
            track=track,
            prepared_at=prepared_at,
            git_sha=git_sha,
            git_dirty=git_dirty,
            repeats=repeats,
            snapshots_by_key=snapshots_by_key,
            ordered_keys=ordered_keys,
        )
        atomic_write_text(
            manifest_path, current_manifest.model_dump_json(indent=2) + "\n"
        )
        print(
            f"[prepare] {len(snapshots_by_key)}/{len(ordered_keys)} "
            f"{item_id} trial-{repeat_idx}: done",
            flush=True,
        )

    if pending:
        if workers == 1:
            for item_id, item_suite, maybe_task, repeat_idx in pending:
                snap = _prepare_one(item_id, item_suite, maybe_task, repeat_idx)
                _commit_snapshot(item_id, repeat_idx, snap)
        else:
            executor = ThreadPoolExecutor(max_workers=workers)
            futures: dict[Future[PreparedSnapshot], tuple[str, int]] = {}
            shutdown_done = False
            try:
                futures = {
                    executor.submit(
                        _prepare_one, item_id, item_suite, maybe_task, repeat_idx
                    ): (item_id, repeat_idx)
                    for item_id, item_suite, maybe_task, repeat_idx in pending
                }
                for future in as_completed(futures):
                    item_id, repeat_idx = futures[future]
                    snap = future.result()
                    _commit_snapshot(item_id, repeat_idx, snap)
            except KeyboardInterrupt:
                for fut in futures:
                    fut.cancel()
                executor.shutdown(wait=False, cancel_futures=True)
                shutdown_done = True
                raise
            except Exception:
                for fut in futures:
                    fut.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                shutdown_done = True
                raise
            finally:
                if not shutdown_done:
                    executor.shutdown(wait=True)

    final_manifest = _build_manifest(
        suite=resolved_suite,
        track=track,
        prepared_at=prepared_at,
        git_sha=git_sha,
        git_dirty=git_dirty,
        repeats=repeats,
        snapshots_by_key=snapshots_by_key,
        ordered_keys=ordered_keys,
    )
    atomic_write_text(manifest_path, final_manifest.model_dump_json(indent=2) + "\n")
    return final_manifest


def load_prepare_manifest(prepared_path: Path) -> PrepareManifest:
    """从目录（自动查找 manifest.json）或 manifest 文件路径加载并校验 PrepareManifest。"""
    resolved = prepared_path.resolve()
    manifest_file = resolved / "manifest.json" if resolved.is_dir() else resolved
    if not manifest_file.is_file():
        raise FileNotFoundError(f"Prepared manifest not found: {manifest_file}")
    return PrepareManifest.model_validate_json(
        manifest_file.read_text(encoding="utf-8")
    )


def find_prepared_snapshot(
    manifest: PrepareManifest,
    snapshot_key: str | tuple[str, int],
) -> PreparedSnapshot:
    """按 (case_id, repeat_index) 或字符串键查找匹配的 PreparedSnapshot。"""
    if isinstance(snapshot_key, tuple):
        case_id, repeat_index = snapshot_key
        for snap in manifest.snapshots:
            if snap.case_id == case_id and snap.repeat_index == repeat_index:
                return snap
        raise KeyError(
            f"Prepared snapshot not found for ({case_id!r}, {repeat_index})."
        )

    for snap in manifest.snapshots:
        if (
            make_snapshot_key(snap.case_id, snap.repeat_index) == snapshot_key
            or f"{snap.suite}/{make_snapshot_key(snap.case_id, snap.repeat_index)}"
            == snapshot_key
            or f"{snap.case_id}:{snap.repeat_index}" == snapshot_key
        ):
            return snap

    by_case = [snap for snap in manifest.snapshots if snap.case_id == snapshot_key]
    if by_case:
        for snap in by_case:
            if snap.repeat_index == 1:
                return snap
        return by_case[0]
    raise KeyError(f"Prepared snapshot not found for key {snapshot_key!r}.")


def clone_prepared_snapshot(
    manifest: PrepareManifest | Path,
    snapshot_key: str | tuple[str, int],
    dst_dir: Path,
) -> PreparedSnapshot:
    """校验源快照 SHA-256 后，使用 backup_sqlite_snapshot 克隆零 WAL 隔离工作目录。"""
    loaded_manifest = (
        load_prepare_manifest(manifest) if isinstance(manifest, Path) else manifest
    )
    snap = find_prepared_snapshot(loaded_manifest, snapshot_key)

    resolved_dst = dst_dir.resolve()
    remove_tree(resolved_dst)
    resolved_dst.mkdir(parents=True, exist_ok=True)

    cloned_db_path: str | None = None
    cloned_db_sha: str | None = None
    if snap.business_db_path is not None:
        src_db = Path(snap.business_db_path)
        if not src_db.is_file():
            raise FileNotFoundError(f"Prepared business DB missing: {src_db}")
        if snap.business_db_sha256 is not None:
            actual_sha = sha256_file(src_db)
            if actual_sha != snap.business_db_sha256:
                raise ValueError(
                    f"Prepared snapshot SHA-256 mismatch for {snap.case_id} "
                    f"trial {snap.repeat_index}: expected {snap.business_db_sha256}, "
                    f"got {actual_sha}."
                )
        dst_db = resolved_dst / "virtualmate-v7.sqlite3"
        backup_sqlite_snapshot(src_db, dst_db)
        cloned_db_path = str(dst_db)
        cloned_db_sha = sha256_file(dst_db)

    cloned_trace_path: str | None = None
    if snap.trace_db_path is not None:
        src_trace = Path(snap.trace_db_path)
        if src_trace.is_file():
            dst_trace = resolved_dst / "traces.sqlite3"
            backup_sqlite_snapshot(src_trace, dst_trace)
            cloned_trace_path = str(dst_trace)

    cloned_ws_dir: str | None = None
    if snap.workspace_dir is not None:
        src_ws = Path(snap.workspace_dir)
        if src_ws.is_dir():
            dst_ws = resolved_dst / "project" / ".virtualmate" / "workspace"
            dst_ws.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src_ws, dst_ws)
            cloned_ws_dir = str(dst_ws)

    return snap.model_copy(
        update={
            "work_dir": str(resolved_dst),
            "business_db_path": cloned_db_path,
            "business_db_sha256": cloned_db_sha,
            "trace_db_path": cloned_trace_path,
            "workspace_dir": cloned_ws_dir,
        }
    )
