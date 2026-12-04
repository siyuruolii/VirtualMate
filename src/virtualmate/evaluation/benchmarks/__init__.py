"""提供外部长记忆与能力基准适配器协议、默认数据集缓存路径及基准注册表。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from ..models import EvalMode, PreparedSnapshot
from ..spec_models import TaskSpec

DEFAULT_DATASET_CACHE_DIR = Path(".scratch") / "eval-datasets"


def default_dataset_cache_dir(
    adapter_name: str,
    *,
    dataset_dir: Path | None = None,
) -> Path:
    """解析外部基准本地数据集缓存目录，显式传入 dataset_dir 时绝不回退或创建默认缓存目录。"""
    if dataset_dir is not None:
        return dataset_dir
    return DEFAULT_DATASET_CACHE_DIR / adapter_name


@runtime_checkable
class BenchmarkAdapter(Protocol):
    """外部基准适配器协议，统一数据集确保、TaskSpec 合成与 Stage-1 快照预构建。"""

    @property
    def name(self) -> str:
        """返回外部基准套件唯一名称（例如 'longmemeval'）。"""
        ...

    @property
    def default_ingest_strategy(self) -> str:
        """返回未指定模式时的默认历史或记忆摄取策略名称。"""
        ...

    def resolve_ingest_strategy(
        self,
        ingest_strategy: str | None = None,
        *,
        mode: EvalMode | None = None,
    ) -> str:
        """解析实际生效的摄取策略，按评估模式与显式参数完成校验与分派。"""
        ...

    def ensure_dataset(
        self,
        *,
        dataset_dir: Path | None = None,
        allow_download: bool = True,
    ) -> Path:
        """确保基准数据集已在本地就绪并返回文件路径，缺失且不可下载时给出可操作指引。"""
        ...

    def load_tasks(
        self,
        *,
        subset: str | None = None,
        case_ids: Sequence[str] | None = None,
        dataset_dir: Path | None = None,
        allow_download: bool = True,
    ) -> tuple[TaskSpec, ...]:
        """按子集与可选 case_ids 加载外部基准条目并合成为严格校验的 TaskSpec 元组。"""
        ...

    def prepare_snapshot(
        self,
        task: TaskSpec,
        repeat_index: int,
        *,
        output: Path,
        ingest_strategy: str | None = None,
        dataset_dir: Path | None = None,
        mode: EvalMode | None = None,
    ) -> PreparedSnapshot:
        """为单条基准任务预构建零 WAL 伴生文件的隔离 SQLite 初始快照。"""
        ...


_ADAPTER_REGISTRY: dict[str, BenchmarkAdapter] = {}
BENCHMARK_ADAPTERS: Mapping[str, BenchmarkAdapter] = MappingProxyType(_ADAPTER_REGISTRY)


def register_benchmark_adapter(adapter: BenchmarkAdapter) -> BenchmarkAdapter:
    """按唯一套件名将外部基准适配器注册到全局只读视图注册表。"""
    key = adapter.name.strip().lower()
    if not key:
        raise ValueError("Benchmark adapter name must not be empty.")
    _ADAPTER_REGISTRY[key] = adapter
    return adapter


def _normalize_adapter_key(name: str) -> str:
    """规范化基准适配器名称，支持去除 benchmark: 前缀别名。"""
    key = name.strip().lower()
    if key.startswith("benchmark:"):
        return key.split(":", 1)[1].strip()
    return key


def has_benchmark_adapter(name: str) -> bool:
    """判断给定套件名称是否已注册为外部基准适配器。"""
    return _normalize_adapter_key(name) in _ADAPTER_REGISTRY


def get_benchmark_adapter(name: str) -> BenchmarkAdapter:
    """按套件名称查找已注册的外部基准适配器，未注册时抛出 KeyError。"""
    key = _normalize_adapter_key(name)
    if key not in _ADAPTER_REGISTRY:
        available = ", ".join(sorted(_ADAPTER_REGISTRY)) or "(none)"
        raise KeyError(f"Unknown benchmark adapter {name!r}; registered: {available}.")
    return _ADAPTER_REGISTRY[key]


def list_benchmark_adapters() -> tuple[str, ...]:
    """按字典序返回全部已注册外部基准适配器的套件名称。"""
    return tuple(sorted(_ADAPTER_REGISTRY))


from .longmemeval import (  # noqa: E402
    LONGMEMEVAL_CATEGORIES as LONGMEMEVAL_CATEGORIES,
)
from .longmemeval import (  # noqa: E402
    LONGMEMEVAL_CLEANED_URL as LONGMEMEVAL_CLEANED_URL,
)
from .longmemeval import (  # noqa: E402
    LONGMEMEVAL_DATASET_FILENAME as LONGMEMEVAL_DATASET_FILENAME,
)
from .longmemeval import (  # noqa: E402
    LongMemEvalAdapter as LongMemEvalAdapter,
)
from .longmemeval import (  # noqa: E402
    LongMemEvalDevManifest as LongMemEvalDevManifest,
)
from .longmemeval import (  # noqa: E402
    LongMemEvalIngestStrategy as LongMemEvalIngestStrategy,
)
from .longmemeval import (  # noqa: E402
    LongMemEvalRecord as LongMemEvalRecord,
)
from .longmemeval import (  # noqa: E402
    load_longmemeval_dev_manifest as load_longmemeval_dev_manifest,
)
from .longmemeval import (  # noqa: E402
    select_longmemeval_dev_records as select_longmemeval_dev_records,
)

register_benchmark_adapter(LongMemEvalAdapter())
