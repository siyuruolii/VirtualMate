"""公开角色、角色卡字段、头像与工作区存储及角色仓储，供桌面协议和应用层使用。"""

from .avatars import MAX_BASE64_CHARS as MAX_BASE64_CHARS
from .avatars import AvatarStore as AvatarStore
from .repository import Roles as Roles
from .role import AvatarFilename as AvatarFilename
from .role import OptionalExampleDialogue as OptionalExampleDialogue
from .role import OptionalRoleRelationship as OptionalRoleRelationship
from .role import OptionalRoleSummary as OptionalRoleSummary
from .role import OptionalWorkspaceDir as OptionalWorkspaceDir
from .role import Role as Role
from .role import RoleName as RoleName
from .role import Soul as Soul
from .workspaces import WorkspaceStore as WorkspaceStore
