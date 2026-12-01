"""编排应用级全局能力开关与默认工作区配置的读写生命周期。"""

from virtualmate.settings import AppSettings, GlobalCapabilitySettings


class SettingsLifecycle:
    """协调全局能力开关与默认工作区配置的查询和校验更新。"""

    def __init__(self, settings: AppSettings) -> None:
        """绑定应用级全局设置仓储。"""
        self.settings = settings

    def get(self) -> GlobalCapabilitySettings:
        """读取当前全局能力设置，未配置时返回安全默认值。"""
        return self.settings.get()

    def update(self, settings: GlobalCapabilitySettings) -> GlobalCapabilitySettings:
        """校验并持久化新的全局能力设置；变更自下一轮对话起生效。"""
        validated = GlobalCapabilitySettings.model_validate(settings.model_dump())
        return self.settings.update(validated)
