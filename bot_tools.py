"""Compatibility re-exports for Maxwell tools.

Implementations live in ``plugins/*/impl.py``. Shared helpers live in
``tooling.helpers``. Existing ``from bot_tools import X`` imports keep
working; new code should import from the owning plugin.
"""

from maxwell.discord.threads import CreateThreadTool, ThreadControlTool
from plugins.chess.impl import (
    ChessMoveTool, ChessResignTool, ChessStartTool, ChessStateTool,
)
from plugins.diagnostics.impl import DebugTool, ReportTool, UsageTool
from plugins.discord_guild.impl import (
    AuditLogTool, CloneChannelTool, CreateCategoryTool, CreateChannelTool,
    DeleteChannelTool, EditCategoryTool, EditChannelTool, EditServerTool,
    LeaveServerTool, ListAdminServersTool, ListChannelsTool, ListMembersTool,
    ListPermissionsTool, ListRolesTool, ListServersTool, LookupUserTool,
    ManageEmojiTool, ManageInvitesTool, MoveChannelTool, SyncChannelTool,
)
from plugins.discord_messages.impl import (
    BotInviteUrlTool, CreateInviteTool, CreatePollTool, DeleteMessageTool,
    EditMessageTool, ForwardMessageTool, ListExpressionsTool, NoResponseTool,
    PinMessageTool, PurgeMessagesTool, ReactTool, SearchMessagesTool, SendFileTool,
    SendGifTool, SendMessageTool, TypingTool,
)
from plugins.discord_moderation.impl import (
    BanMemberTool, KickMemberTool, ListBansTool, ListTimeoutsTool, LockChannelTool,
    LockdownTool, ManageRoleTool, SetChannelPermissionsTool, SetMemberNicknameTool,
    SoftbanMemberTool, TimeoutMemberTool, UnbanMemberTool, VoiceModTool,
)
from plugins.discord_presence.impl import (
    ChangeAvatarTool, ChangePresenceTool, SetActivityTool, SetNicknameTool,
)
from plugins.images.impl import HDImageGeneratorTool, ImageGeneratorTool
from plugins.inbox.impl import InboxActTool, InboxListTool
from plugins.media.impl import SeeImageTool, SeeVideoTool, SendMediaTool, SendMemeTool
from plugins.plugin_admin.impl import ManagePluginTool
from plugins.runtime_controls.impl import (
    ClearSleepTool, MoreToolsTool, SleepTool, WaitTool,
)
from plugins.shell.impl import ShellTool
from plugins.sites.impl import (
    CreateSiteTool, DeleteSiteTool, EditSiteTool, HostFileTool, ListSitesTool,
    SiteGuideTool, SiteServerTool,
)
from plugins.web.impl import FetchUrlTool, WebSearchTool
from tooling import helpers as _helpers
from tooling.helpers import *


def __getattr__(name: str):
    return getattr(_helpers, name)
