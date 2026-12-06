"""公开聊天协调器、动态模型运行时快照、角色与记忆生命周期编排，供桌面协议层使用。"""

from ._tasks import BackgroundTaskCoordinator as BackgroundTaskCoordinator
from .chat import (
    DEFAULT_WAKEUP_MAX_MODEL_REQUESTS as DEFAULT_WAKEUP_MAX_MODEL_REQUESTS,
)
from .chat import (
    MAX_PENDING_INPUTS_PER_ROLE as MAX_PENDING_INPUTS_PER_ROLE,
)
from .chat import Chat as Chat
from .chat import ChatHistory as ChatHistory
from .chat import ChatOutcome as ChatOutcome
from .chat import ChatUpdate as ChatUpdate
from .chat import ContextStats as ContextStats
from .chat import EnqueueInputResult as EnqueueInputResult
from .chat import PendingInputMode as PendingInputMode
from .chat import PendingInputsState as PendingInputsState
from .chat import PendingInputView as PendingInputView
from .chat import ResolvedModelRuntime as ResolvedModelRuntime
from .memories import MemoryConsolidationOutcome as MemoryConsolidationOutcome
from .memories import RoleMemoryLifecycle as RoleMemoryLifecycle
from .roles import RoleLifecycle as RoleLifecycle
from .roles import RoleRunGuard as RoleRunGuard
from .roles import RoleTaskGuard as RoleTaskGuard
from .settings import SettingsLifecycle as SettingsLifecycle
