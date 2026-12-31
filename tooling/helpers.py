"""Compatibility exports for bot_tools and older plugins. New code imports the owning module."""

import asyncio
import base64
import contextlib
import html
import ipaddress
import json
import logging
import os
import random
import re
import shlex
import shutil
import socket
import tempfile
import time
import traceback
import uuid
import wave
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar, cast
from urllib.parse import quote, unquote, urljoin, urlparse

import aiofiles
import aiohttp
import discord
from discord import Activity, File, Message, Status

from maxwell.control_defaults import parse_bool
from maxwell.identity import identity_values, process_name
from maxwell.process_utils import communicate_process
from maxwell.sites import (
    backend as site_backend, browser as site_test, routes as site_routes,
    server as site_server,
)
from tooling.chess import (
    _CHESS_MAX_MISSES, _CHESS_MENTION_RE, _CHESS_MISSES, _ChessManager,
    __CHESS_IMPORTED__, _chess, _chess_annotate_legal_moves, _chess_board_ascii,
    _chess_bot_name, _chess_choose_bot_move, _chess_clear_misses, _chess_color_name,
    _chess_game_result, _chess_get_manager, _chess_is_bot_resign, _chess_is_self,
    _chess_lookup_id, _chess_miss_count, _chess_note_miss, _chess_position_notes,
    _chess_post_board, _chess_record, _chess_render_board_png, _chess_render_safe,
    _chess_resolve_player, _chess_save_png, _chess_state_text, _chess_user_label,
    _chess_user_names,
)
from tooling.diagnostics import (
    OWNER_IDS, ReasoningLogTool, _OWNER_NOTIFY_FINGERPRINT_TTL, _OWNER_NOTIFY_HOUR_CAP,
    _OWNER_NOTIFY_MIN_INTERVAL, _redact_report_text, _report_context_lines,
    collect_debug_stats, notify_owner, refresh_owner_ids,
)
from tooling.files import (
    _HOST_MIME_EXT, _IMAGE_FETCH_UA, _MEDIA_ATTACHMENT_EXTS, _MESSAGE_METHODS,
    _attachment_reference_gone, _blob_looks_like_html, _filename_from_url,
    _host_file_slug, _is_path_allowed, _persist_public_image, _public_files_target,
    _public_image_target, _safe_attachment_filename, _sniff_image_mime,
    _sniff_media_extension, _title_from_html, deliver_attachment,
    media_attachment_filename, preserve_message_delivery,
)
from tooling.listings import (
    _channel_category_id, _channel_kind, _dt_day, _format_channel_line,
    _format_member_line, _format_member_roles_detail, _format_role_line,
    _guild_channels, _guild_room_context, _guild_server_line, _member_status_name,
    _query_hit, _render_channel_map, _render_member_list, _render_role_list,
    _role_color_hex, _shorten,
)
from tooling.network import (
    _FETCH_HEADERS, _FETCH_REDIRECT_STATUSES, _JINA_READER_PREFIX,
    _MAX_FETCH_REDIRECTS, _NAT64, _SESSION_LOCK, _SHARED_SESSION, _SafeResolver,
    _YOUTUBE_HOST_RE, _fetch_public_url, _fetch_via_jina_reader, _get_shared_session,
    _ip_is_public, _is_safe_ip, _is_safe_url, _is_too_large_error, _is_youtube_url,
    _jina_reader_url, _read_response_limited, _recreate_shared_session,
    close_shared_session,
)
from tooling.permissions import (
    DM_BLOCKED_TOOLS, _ACTION_PERM_NAMES, _ALL_MOD_TOOLS, _BASIC_PERM_NAMES,
    _CAP_TOOLS, _DURATION_RE, _GATED_MOD_TOOLS, _MOD_PERM_NAMES, _PERM_ALIASES,
    _SNOWFLAKE_RE, _actor_outranks, _actor_role_block, _admin_caps, _caller_is_admin,
    _canon_perm, _channel_label, _clean_channel_name, _clean_discord_name,
    _colour_from_text, _destination_is_current_chat, _find_category, _find_guild,
    _find_role, _get_guild_channel, _granted_perm_names, _guild_access_detail,
    _guild_access_line, _guild_me, _guild_owner_id, _has_cap, _has_guild_cap,
    _is_guild_owner, _is_private_chat, _lock_target, _member_caps,
    _member_channel_perms, _member_role_perm_bits, _member_top_position, _missing_cap,
    _mod_reason, _mod_tool_refusal, _mod_tools_allowed, _moderation_block,
    _named_roles, _needed_cap_label, _parse_duration_seconds, _parse_overwrite_pairs,
    _parse_snowflake, _permission_context_line, _permissions_from_names,
    _perms_to_caps, _refuse_permissions_above_actor, _resolve_guild,
    _resolve_listing_guild, _resolve_member, _resolve_requester_member,
    _role_all_perms, _role_elevated_perms, _role_label, _tools_for_caps,
    _turn_action_caps, _user_access_line, _visible_to, _voice_state_text,
)
from tooling.replies import (
    _CHANNEL_HISTORY_TIMEOUT, _FETCH_MESSAGE_TIMEOUT, _REPLY_BOOL_WORDS,
    _REPLY_HINT_NONE, _REPLY_HINT_PREV, _REPLY_HINT_THIS, _fetch_channel_message,
    _iter_recent_channel_messages, _memory_reply_candidate, _message_author_label,
    _tool_reply_typing, normalize_reply_hint, resolve_send_reply_target,
    score_reply_candidate,
)
from tooling.roles import (
    _move_role_hierarchy, _parse_role_placement, _plan_role_move, _role_blocked,
    _role_is_everyone, _role_ref, _same_role,
)
from tooling.search import (
    _WEB_REPLY_CTX_RE, _WEB_SEARCH_BACKENDS, _WEB_SNIPPET_CHARS, _format_web_hits,
    _normalize_web_hit, _sanitize_web_query, _web_search_backends, _web_search_collect,
)
from tooling.shell import (
    SANDBOX_DOCKERFILE_DIR, SANDBOX_IMAGE_NAME, _HEREDOC_OPENER_RE,
    _ensure_sandbox_image, _heredoc_closer_span, _heredoc_delimiter, _heredoc_token,
    _line_bounds, _run_docker_cmd, _scan_bash_heredocs, _strip_heredoc_blocks,
    _unterminated_heredoc_error,
)
from tooling.sites import (
    SITE_BLOCKED_SUFFIXES, SITE_CSP_META, SITE_FILE_READ_ACTIONS, SITE_IDLE_READ_LIMIT,
    SITE_MAX_FILES, SITE_MAX_TOTAL_BYTES, SITE_MUTATING_ACTIONS, SITE_READ_LOOP_MARKER,
    SITE_TEST_REPEAT_LIMIT, SiteTestTool, _BOT_API_SLUG_RE, _DEAD_LINK_LIMIT,
    _DEAD_LINK_RE, _ELIDED_SITE_PAYLOAD_RE, _FETCH_ABS_API_RE, _PLACEHOLDER_PATTERNS,
    _SITE_TURN_STATE, _SITE_TURN_STATE_MAX, _SiteOwnedTool, _WS_HARDCODED_RE,
    _decode_site_file, _elided_site_payload_error, _find_html_tag_end,
    _inject_site_csp, _locked_site_action, _normalize_site_body_text_escapes,
    _parse_site_files, _parse_site_patches, _safe_site_relpath,
    _site_api_path_warnings, _site_child_path, _site_graph_note,
    _site_placeholder_warnings, _site_start_line, _site_tree, _site_ttl_seconds,
    _site_turn_state, _write_site_file, format_site_file_read, site_expiry_label,
    site_read_loop_guard, site_test_repeat_guard,
)
from tools import Tool
from utils import (
    FileLock, _atomic_json_write_sync, actor_is_admin, docker_bind_path,
    is_direct_image_url, is_gif_page_url,
)

logger = logging.getLogger(__name__)
