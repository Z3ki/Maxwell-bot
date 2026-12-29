"""Attachment delivery, media formats and public file storage."""

import html
import logging
import os
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import discord

logger = logging.getLogger(__name__)


def _is_path_allowed(path: str, allowed_base: str) -> bool:
    """Return True if `path` resolves to a regular file under `allowed_base`.

    Blocks path traversal, absolute escapes, and symlinks that point outside
    the allowed directory. Used to stop LLM-driven file reads.
    """
    if not path or not isinstance(path, str):
        return False
    try:
        base = Path(allowed_base).resolve()
        target = Path(path).resolve()
        if not target.is_file():
            return False
        # is_relative_to rejects .. escapes and symlinks outside base
        return target.is_relative_to(base)
    except (OSError, ValueError):
        return False


def _safe_attachment_filename(name: str | None, default: str = "attachment") -> str:
    """Return a safe Discord attachment filename.

    Strips path components, control characters, and leading dots, then limits
    length. Keeps the original extension when possible.
    """
    raw = str(name or default).strip()
    # Take only the final path segment and strip any query/fragment junk
    raw = Path(raw).name
    # Remove control chars and anything that isn't a safe filename character
    raw = re.sub(r"[^A-Za-z0-9._-]", "_", raw)
    # Collapse repeated separators
    raw = re.sub(r"[._-]{2,}", "_", raw)
    # Avoid hidden files and names that are only dots/separators
    raw = raw.lstrip(".")
    if not raw or raw in {"", ".", ".."}:
        raw = default
    # Limit total length; reserve space for any suffix the caller may add
    max_len = 80
    if len(raw) > max_len:
        stem, ext = os.path.splitext(raw)
        raw = stem[: max_len - len(ext)] + ext
    return raw


# _atomic_json_write_sync imported from utils.py (fd-safe, single source of truth)


# ── Permanent public image persistence ──────────────────────────────
# Discord CDN attachment URLs carry an `ex=` signature that expires ~24h
# after upload. Any site that embeds one silently loses its image within a
# day. Generated images are therefore written under the public site
# dir (_images/) where the host serves them at a stable, never-expiring
# URL that curl/wget/<img>/websites can use directly.


def _public_image_target(bot) -> tuple[str, str]:
    """Return (local_dir, public_base_url) for permanently served images.

    Files land in <MAXWELL_SITE_DIR>/_images/ and are served at
    <MAXWELL_PUBLIC_BASE_URL>/bot/_images/<file> — the same origin that
    serves create_site pages, so nothing expires and no external CDN is
    involved.
    """
    cfg = getattr(bot, "config", None)
    site_dir = str(getattr(cfg, "MAXWELL_SITE_DIR", "public/bot") or "public/bot")
    pub = str(
        getattr(cfg, "MAXWELL_PUBLIC_BASE_URL", "") or ""
    ).strip().rstrip("/")
    return os.path.join(site_dir, "_images"), f"{pub}/bot/_images" if pub else ""


def _persist_public_image(
    bot, image_bytes: bytes, ext: str = ".png", prefix: str = "img"
) -> tuple[str | None, str | None]:
    """Best-effort write of image bytes to the public _images dir.

    Returns (local_path, public_url) or (None, None) on failure. Callers
    must keep working without a permanent link if the save fails.
    """
    try:
        img_dir, pub_base = _public_image_target(bot)
        os.makedirs(img_dir, exist_ok=True)
        name = f"{prefix}-{int(datetime.now(timezone.utc).timestamp())}-{random.randint(100000, 999999)}{ext}"
        path = os.path.join(img_dir, name)
        with open(path, "wb") as f:
            f.write(image_bytes)
        logger.info("Persisted public image (%s bytes)", len(image_bytes))
        return path, f"{pub_base}/{name}" if pub_base else None
    except Exception as e:
        logger.warning(f"Failed to persist public image: {e}")
        return None, None


def _public_files_target(bot) -> tuple[str, str]:
    """Return (local_dir, public_base_url) for hosted files.

    Files land in <MAXWELL_SITE_DIR>/_files/<slug>/ and are served at
    <MAXWELL_PUBLIC_BASE_URL>/bot/_files/<slug>/... — same origin as
    create_site pages, so Discord can embed/unfurl the URL.
    """
    cfg = getattr(bot, "config", None)
    site_dir = str(getattr(cfg, "MAXWELL_SITE_DIR", "public/bot") or "public/bot")
    pub = str(
        getattr(cfg, "MAXWELL_PUBLIC_BASE_URL", "") or ""
    ).strip().rstrip("/")
    return os.path.join(site_dir, "_files"), f"{pub}/bot/_files" if pub else ""


_HOST_MIME_EXT = {
    "text/html": ".html",
    "text/css": ".css",
    "text/javascript": ".js",
    "application/javascript": ".js",
    "application/json": ".json",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "font/woff2": ".woff2",
    "font/woff": ".woff",
}


def _blob_looks_like_html(blob: bytes, content_type: str = "", url: str = "") -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime.startswith("text/html") or mime == "application/xhtml+xml":
        return True
    path = unquote(urlparse(url or "").path or "").lower()
    if path.endswith((".html", ".htm", ".xhtml")):
        return True
    head = (blob or b"")[:256].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html"))


def _title_from_html(body: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", body or "", re.I | re.S)
    if not match:
        return ""
    return re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()[:80]


def _filename_from_url(url: str, content_type: str = "", default: str = "file") -> str:
    path = unquote(urlparse(url or "").path or "")
    name = Path(path).name if path else ""
    name = _safe_attachment_filename(name, default=default)
    if name and "." in name and name not in {default, "file"}:
        return name
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    ext = _HOST_MIME_EXT.get(mime, "")
    if ext and not name.endswith(ext):
        stem = name if name not in {"", ".", "..", default, "file"} else default
        if "." in stem:
            stem = Path(stem).stem
        return _safe_attachment_filename(stem + ext, default=default + ext)
    return name or default


_MEDIA_ATTACHMENT_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm", ".weba", ".mp3",
}


def _sniff_media_extension(blob: bytes) -> str:
    """Extension Discord will render, from the file bytes rather than the URL."""
    data = bytes(blob or b"")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm"
    if data.startswith(b"ID3") or data[:2] == b"\xff\xfb":
        return ".mp3"
    return ""


_MESSAGE_METHODS = (
    "reply",
    "add_reaction",
    "remove_reaction",
    "clear_reactions",
    "delete",
    "edit",
    "pin",
    "unpin",
    "publish",
)


def preserve_message_delivery(snapshot, *donors):
    """Keep Discord delivery methods on a raw MESSAGE_UPDATE snapshot.

    Link unfurls (a YouTube preview in a DM is the usual case) arrive as a
    partial payload. The fallback object is a SimpleNamespace of the new
    embeds and has no reply(). Tools and the final answer still have to post
    into that chat, so copy reply/react/send off the live message when the
    snapshot does not already have them.
    """
    if snapshot is None:
        return snapshot
    for donor in donors:
        if donor is None or donor is snapshot:
            continue
        for name in _MESSAGE_METHODS:
            if callable(getattr(snapshot, name, None)):
                continue
            method = getattr(donor, name, None)
            if callable(method):
                setattr(snapshot, name, method)
        snap_channel = getattr(snapshot, "channel", None)
        donor_channel = getattr(donor, "channel", None)
        if not callable(getattr(snap_channel, "send", None)) and callable(
            getattr(donor_channel, "send", None)
        ):
            snapshot.channel = donor_channel
        if getattr(snapshot, "guild", None) is None and getattr(donor, "guild", None) is not None:
            snapshot.guild = donor.guild
    return snapshot


def _attachment_reference_gone(exc: BaseException) -> bool:
    """True when a reply failed because its parent message is gone."""
    if isinstance(exc, discord.NotFound):
        return True
    code = getattr(exc, "code", None)
    if code == 10008:
        return True
    if code == 50035 and "message_reference" in str(exc).lower():
        return True
    return False


async def deliver_attachment(message, file, *, label: str = "file"):
    """Post a file into the chat this tool call came from.

    Reply when the message can. A raw-update snapshot, an autonomous task
    message, and a deleted parent all fall back to channel.send(). A
    permission error stays an error so a denied reply is not posted again.
    """
    channel = getattr(message, "channel", None)

    async def _send_plain(*, reset: bool = False):
        send = getattr(channel, "send", None)
        if not callable(send):
            return None, "Error: cannot send files in this chat"
        try:
            if reset:
                # HTTP upload construction consumes fp even when Discord rejects
                # the reply. Reset to File's recorded start, not necessarily 0.
                file.reset()
            return await send(file=file), None
        except discord.Forbidden:
            return None, "Error: no permission to send files here"
        except discord.HTTPException as exc:
            return None, f"Error sending {label}: {exc}"
        except AttributeError:
            return None, "Error: cannot send files in this chat"
        except Exception as exc:
            return None, f"Error sending {label}: {exc}"

    reply = getattr(message, "reply", None)
    if not callable(reply):
        return await _send_plain()
    try:
        return await reply(file=file), None
    except discord.Forbidden:
        return None, "Error: no permission to send files here"
    except (discord.NotFound, discord.HTTPException) as exc:
        if _attachment_reference_gone(exc):
            return await _send_plain(reset=True)
        return None, f"Error sending {label}: {exc}"
    except AttributeError:
        return await _send_plain(reset=True)
    except Exception as exc:
        return None, f"Error sending {label}: {exc}"


def media_attachment_filename(
    url: str,
    content_type: str = "",
    blob: bytes = b"",
    default: str = "media",
) -> str:
    """Filename for a Discord upload.

    The path is the only name source. Query strings often contain other URLs
    (``data=https://z3ki.dev``), and treating that as the filename turned PNG
    bytes into ``z3ki.bin``, which Discord will not render.
    """
    path = unquote(urlparse(url or "").path or "")
    raw_name = Path(path).name if path else ""
    name = (
        _safe_attachment_filename(raw_name, default=default) if raw_name else default
    )
    current = os.path.splitext(name)[1].lower()
    if current in _MEDIA_ATTACHMENT_EXTS:
        return name
    stem = os.path.splitext(name)[0] if current else name
    if stem in {"", ".", ".."}:
        stem = default
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    chosen = (
        _sniff_media_extension(blob)
        or _HOST_MIME_EXT.get(mime, "")
        or ""
    )
    if chosen not in _MEDIA_ATTACHMENT_EXTS:
        chosen = ".bin"
    return _safe_attachment_filename(stem + chosen, default=default + chosen)


def _host_file_slug(raw: Any, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9-]", "-", str(raw or "").lower().strip())[:30].strip("-")
    if not slug or len(slug) < 2:
        slug = fallback
    if slug in {"images", "files"} or slug.startswith("-"):
        slug = (f"f-{slug.lstrip('-')}" if slug else fallback)[:30]
    return slug or fallback


def _sniff_image_mime(raw: bytes) -> str:
    """Best-effort image MIME from magic bytes, defaulting to PNG."""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"GIF8"):
        return "image/gif"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


# Some image hosts reject a default aiohttp User-Agent with a 403.
_IMAGE_FETCH_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)
