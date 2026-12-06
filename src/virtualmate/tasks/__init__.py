"""公开后台任务模型、状态常量与任务注册表仓储，供应用协调层与桌面入口使用。"""

from .repository import TaskRegistry as TaskRegistry
from .task import ACTIVE_TASK_STATUSES as ACTIVE_TASK_STATUSES
from .task import TERMINAL_TASK_STATUSES as TERMINAL_TASK_STATUSES
from .task import BackgroundTask as BackgroundTask
from .task import BackgroundTaskView as BackgroundTaskView
from .task import RecoveryPolicy as RecoveryPolicy
from .task import StartupTaskReconciliation as StartupTaskReconciliation
from .task import TaskKind as TaskKind
from .task import TaskStatus as TaskStatus
