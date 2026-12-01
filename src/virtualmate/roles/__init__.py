"""公开角色、角色卡字段、能力配置、头像存储与角色仓储，供桌面协议和应用层使用。"""

from .avatars import MAX_BASE64_CHARS as MAX_BASE64_CHARS
from .avatars import AvatarStore as AvatarStore
from .repository import Roles as Roles
from .role import CAPABILITY_DOMAIN_ORDER as CAPABILITY_DOMAIN_ORDER
from .role import ROLE_CAPABILITY_PRESETS as ROLE_CAPABILITY_PRESETS
from .role import AvatarFilename as AvatarFilename
from .role import CapabilityDomain as CapabilityDomain
from .role import OptionalExampleDialogue as OptionalExampleDialogue
from .role import OptionalRoleRelationship as OptionalRoleRelationship
from .role import OptionalRoleSummary as OptionalRoleSummary
from .role import OptionalRoleWorkspaceDir as OptionalRoleWorkspaceDir
from .role import Role as Role
from .role import RoleCapabilities as RoleCapabilities
from .role import RoleCapabilityPreset as RoleCapabilityPreset
from .role import RoleName as RoleName
from .role import Soul as Soul
