"""Tool implementations for the media plugin."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from discord import File, Message

from maxwell.control_defaults import parse_bool
from maxwell.discord.media import (
    clean_media_url, discord_attachment_key, discord_message_link,
    resolve_discord_message,
)
from tooling.files import deliver_attachment, media_attachment_filename
from tooling.network import (
    _get_shared_session, _is_safe_url, _is_youtube_url, _read_response_limited,
)
from tools import Tool
from utils import is_direct_image_url, is_gif_page_url


def _authorize_nested_media(bot: Any, message: Any, tool_name: str, url: str):
    """Apply the normal dispatcher policy before an internal tool delegation."""
    tool = (getattr(bot, "tools", None) or {}).get(tool_name)
    if tool is None:
        return None, f"Error: {tool_name} is not enabled."
    authorize = getattr(bot, "_authorize_tool_execution", None)
    if not callable(authorize):
        return None, "refused: tool authorization is unavailable"
    try:
        denied = authorize(message, tool_name, tool, {"url": url})
    except Exception:
        return None, "refused: tool authorization could not be verified"
    if denied:
        return None, str(denied)
    return tool, None


class SeeImageTool(Tool):
    """Download an image/GIF URL and attach it as vision on the next turn."""
    tool_name = 'see_image'
    returns_result = True
    ends_turn = False
    side_effects = False


    def get_description(self):
        return (
            "Look at an image or GIF by URL and attach it to your next turn so "
            "you can actually see it. Use for Tenor/Giphy/imgur GIF pages, "
            "Discord CDN links, or any direct jpg/png/gif/webp that was not "
            "already attached to the message. Prefer this over fetch_url for "
            "pictures. Params: url (required)."
        )

    @classmethod
    def looks_visual(cls, url: str) -> bool:
        return bool(discord_message_link(url)) or is_gif_page_url(url) or is_direct_image_url(url)

    async def result_from_blob(
        self,
        blob: bytes,
        mime: str,
        url: str,
        message: Message | None = None,
        filename: str = "",
    ) -> str:
        if not blob:
            return "Error: empty image"
        control = getattr(self.bot, "_control", None) or {}
        if not parse_bool(control.get("process_images"), True):
            return "Error: image processing is disabled"
        ext = Path(urlparse(url).path).suffix.lower() or {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "video/mp4": ".mp4",
            "video/webm": ".webm",
        }.get(mime, ".bin")
        filename = filename or f"see-image{ext}"
        max_size = 10 * 1024 * 1024
        if self.bot is not None and hasattr(self.bot, "_max_media_bytes"):
            with contextlib.suppress(Exception):
                max_size = self.bot._max_media_bytes()
        if len(blob) > max_size:
            return "Error: image exceeds the configured media size limit"
        if (
            self.bot is not None
            and hasattr(self.bot, "_normalize_gif")
            and (
                mime in {"image/gif", "video/mp4", "video/webm"}
                or ext in {".gif", ".mp4", ".webm"}
            )
        ):
            normalized = await self.bot._normalize_gif(blob, filename, max_size)
            if normalized:
                blob, mime, filename = normalized
        if not mime.startswith("image/"):
            return (
                f"Error: URL was {mime or 'unknown type'}, not an image I can look at"
            )
        encoded = base64.b64encode(blob).decode("ascii")
        if (
            self.bot is not None
            and message is not None
            and hasattr(self.bot, "_cache_media_context")
            and hasattr(self.bot, "_media_item")
        ):
            with contextlib.suppress(Exception):
                channel_id = str(
                    getattr(getattr(message, "channel", None), "id", "") or ""
                )
                item = self.bot._media_item(
                    b64=encoded,
                    mime_type=mime,
                    filename=filename,
                    is_image=True,
                    message_id=getattr(message, "id", None),
                    source="see_image",
                    url=url,
                )
                if channel_id:
                    self.bot._cache_media_context(channel_id, [item])
        return (
            f"Attached {filename} ({mime}) for visual inspection.\n"
            f"Source: {url}\n"
            f"__IMAGE_B64__data:{mime};base64,{encoded}__END_IMAGE_B64__"
        )

    async def execute(self, message: Message, url: str | None = None, **kwargs) -> str:
        if not url:
            return "Error: url is required"
        url = clean_media_url(url)
        if not _is_safe_url(url):
            return "Error: Cannot fetch from private/internal URLs"
        control = getattr(self.bot, "_control", None) or {}
        if not parse_bool(control.get("process_images"), True):
            return "Error: image processing is disabled"
        if self.bot is None or not hasattr(self.bot, "_download_embed_media"):
            return "Error: see_image is unavailable"
        max_size = 10 * 1024 * 1024
        if hasattr(self.bot, "_max_media_bytes"):
            with contextlib.suppress(Exception):
                max_size = self.bot._max_media_bytes()
        if discord_message_link(url):
            target = await resolve_discord_message(message, url)
            if target is None:
                return "Error: the linked message is not accessible in this request's source channel. Use Ask Maxwell on the message or attach the media."
            _images, items = await self.bot._extract_media(target)
            items.extend(await self.bot._extract_embeds(target))
            images = [item for item in items if item.get("is_image") and item.get("b64")]
            if not images:
                return "Error: the linked message did not provide a supported image."
            return "Attached images from the linked Discord message for inspection.\n" + "\n".join(
                f"__IMAGE_B64__data:{item['mime_type']};base64,{item['b64']}__END_IMAGE_B64__"
                for item in images[:5]
            )
        item = await self.bot._download_embed_media(
            url, "see-image", max_size, getattr(message, "id", None)
        )
        if not item or not item.get("b64"):
            if discord_attachment_key(url):
                return "Error: the Discord CDN URL could not be loaded or refreshed. This does not establish that the original image was deleted. Use Ask Maxwell on its message or attach the image."
            return f"Error: could not load an image from {url}"
        mime = str(item.get("mime_type") or "")
        if mime.startswith("video/"):
            media_tool, denied = _authorize_nested_media(
                self.bot, message, "see_video", url
            )
            if denied:
                return denied
            try:
                blob = base64.b64decode(item["b64"], validate=True)
            except (ValueError, TypeError):
                return "Error: downloaded video was invalid"
            return await media_tool.result_from_blob(
                blob,
                mime,
                url,
                message,
                filename=str(item.get("filename") or ""),
            )
        if not item.get("is_image") or not mime.startswith("image/"):
            return f"Error: URL was {mime or 'unknown type'}, not an image I can look at"
        channel_id = str(getattr(getattr(message, "channel", None), "id", "") or "")
        if channel_id and hasattr(self.bot, "_cache_media_context"):
            with contextlib.suppress(Exception):
                self.bot._cache_media_context(channel_id, [item])
        return (
            f"Attached {item.get('filename', 'image')} ({item.get('mime_type')}) "
            f"for visual inspection.\n"
            f"Source: {item.get('url') or url}\n"
            f"__IMAGE_B64__data:{mime};base64,{item['b64']}__END_IMAGE_B64__"
        )

class SeeVideoTool(Tool):
    """Download a video URL and attach ffmpeg-derived frames for vision."""
    tool_name = 'see_video'
    returns_result = True
    ends_turn = False
    side_effects = False


    VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".mkv", ".avi"})
    AUDIO_EXTS = frozenset({".mp3", ".wav", ".ogg", ".m4a", ".flac", ".aac"})

    def get_description(self):
        return (
            "Look at a direct video URL by extracting representative frames "
            "with ffmpeg, and include its audio when audio input is enabled. "
            "Use for mp4/webm/mov links or video embeds. YouTube links are not "
            "downloaded. Params: url (required)."
        )

    @classmethod
    def looks_video(cls, url: str) -> bool:
        try:
            parsed = urlparse(str(url or ""))
            if parsed.scheme not in {"http", "https"}:
                return False
            # Keep the dedicated YouTube tool authoritative even if a pasted
            # URL has an unusual path suffix.
            host = (parsed.hostname or "").lower()
            if host in {
                "youtu.be",
                "youtube.com",
                "youtube-nocookie.com",
            } or host.endswith((".youtube.com", ".youtube-nocookie.com")):
                return False
            return Path(parsed.path).suffix.lower() in cls.VIDEO_EXTS
        except Exception:
            return False

    def _audio_enabled(self) -> bool:
        from maxwell.control_defaults import audio_input_enabled

        return audio_input_enabled(self.bot)

    def _max_size(self) -> int:
        max_size = 10 * 1024 * 1024
        if self.bot is not None and hasattr(self.bot, "_max_media_bytes"):
            with contextlib.suppress(Exception):
                max_size = self.bot._max_media_bytes()
        return max_size

    async def result_from_blob(
        self,
        blob: bytes,
        mime: str,
        url: str,
        message: Message | None = None,
        filename: str = "",
    ) -> str:
        if not blob:
            return "Error: empty video"
        if self.bot is None or not hasattr(self.bot, "_extract_video_derivatives"):
            return "Error: see_video is unavailable"
        control = getattr(self.bot, "_control", None) or {}
        if not parse_bool(
            getattr(getattr(self.bot, "config", None), "ENABLE_VIDEO_INPUT", True),
            True,
        ):
            return "Error: video input is disabled"
        process_images = parse_bool(control.get("process_images"), True)
        if not process_images and not self._audio_enabled():
            return "Error: image and audio processing are disabled"
        max_size = self._max_size()
        if len(blob) > max_size:
            return "Error: video exceeds the configured media size limit"
        name = filename or f"see-video{Path(urlparse(url).path).suffix or '.mp4'}"
        derived = await self.bot._extract_video_derivatives(
            blob,
            name,
            getattr(message, "id", None),
            max_size,
            source_url=url,
            include_frames=process_images,
            source_prefix="see_video",
        )
        if not derived:
            return f"Error: could not extract frames/audio from {url}"
        if self.bot is not None and message is not None:
            channel_id = str(getattr(getattr(message, "channel", None), "id", "") or "")
            if channel_id and hasattr(self.bot, "_cache_media_context"):
                with contextlib.suppress(Exception):
                    self.bot._cache_media_context(
                        channel_id,
                        [item for item in derived if item.get("is_image")],
                    )
        lines = [
            f"Extracted {sum(1 for item in derived if item.get('is_image'))} "
            f"video frame(s) from {url}."
        ]
        if any(
            str(item.get("mime_type") or "").startswith("audio/") for item in derived
        ):
            lines.append("An audio track was extracted for audio-capable input.")
        for item in derived:
            if item.get("is_image") and item.get("b64"):
                lines.append(f"__IMAGE_B64__data:{item['mime_type']};base64,{item['b64']}__END_IMAGE_B64__")
            elif str(item.get("mime_type") or "").startswith("audio/") and item.get(
                "b64"
            ):
                # Tool follow-up parsing turns this into an input_audio media
                # part; keep the marker out of the user-facing transcript.
                lines.append(f"__AUDIO_B64__{item['b64']}__END_AUDIO_B64__")
        return "\n".join(lines)

    async def execute(self, message: Message, url: str | None = None, **kwargs) -> str:
        if not url:
            return "Error: url is required"
        if not _is_safe_url(url):
            return "Error: Cannot fetch from private/internal URLs"
        if _is_youtube_url(url):
            return "Error: YouTube URLs are not downloaded"
        control = getattr(self.bot, "_control", None) or {}
        if (
            not parse_bool(control.get("process_images"), True)
            and not self._audio_enabled()
        ):
            return "Error: image and audio processing are disabled"
        if self.bot is None or not hasattr(self.bot, "_download_embed_media"):
            return "Error: see_video is unavailable"
        max_size = self._max_size()
        item = await self.bot._download_embed_media(
            url,
            "see-video" + (Path(urlparse(url).path).suffix or ".mp4"),
            max_size,
            getattr(message, "id", None),
        )
        if not item or not item.get("b64"):
            return f"Error: could not load a video from {url}"
        mime = str(item.get("mime_type") or "")
        if not mime.startswith("video/"):
            return f"Error: URL was {mime or 'unknown type'}, not a video"
        try:
            blob = base64.b64decode(item["b64"], validate=True)
        except (ValueError, TypeError):
            return "Error: downloaded video was invalid"
        return await self.result_from_blob(
            blob,
            mime,
            url,
            message,
            filename=str(item.get("filename") or ""),
        )

class SendMemeTool(Tool):
    """Send a random meme from Reddit"""
    tool_name = 'send_meme'
    returns_result = True
    ends_turn = False
    produces_visible_output = True


    MEME_API = "https://meme-api.com/gimme"
    MAX_SIZE = 25 * 1024 * 1024

    def get_description(self):
        return (
            "Send a random meme from Reddit. Params: subreddit (optional, e.g. 'me_irl', 'dankmemes'). "
            "No params = random from r/memes."
        )

    async def execute(
        self, message: Message, subreddit: str | None = None, **kwargs
    ) -> str:
        url = self.MEME_API
        if subreddit:
            sub = subreddit.strip().removeprefix("r/")
            if not re.fullmatch(r"[A-Za-z0-9_]{2,21}", sub):
                return "Error: invalid subreddit name"
            url = f"{self.MEME_API}/{sub}"

        try:
            session = await _get_shared_session()
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    return f"Error: meme API returned {resp.status}"
                data = await resp.json()
        except Exception as e:
            return f"Error fetching meme: {e}"

        meme_url = data.get("url")
        title = data.get("title", "meme")
        sub = data.get("subreddit", "memes")
        ups = data.get("ups", 0)
        nsfw = data.get("nsfw", False)

        if nsfw:
            return "Error: got an NSFW meme, skipping"

        if not meme_url:
            return "Error: no meme URL in response"

        if not _is_safe_url(meme_url):
            return "Error: meme API returned an unsafe media URL"

        try:
            async with session.get(
                meme_url, timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False
            ) as img_resp:
                if img_resp.status != 200:
                    return f"Error: could not download meme image ({img_resp.status})"
                img_bytes = await _read_response_limited(img_resp, self.MAX_SIZE)
        except Exception as e:
            return f"Error downloading meme: {e}"

        filename = meme_url.rsplit("/", 1)[-1].split("?")[0] or "meme.png"
        ext = os.path.splitext(filename)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm"):
            filename += ".png"

        file = File(BytesIO(img_bytes), filename=filename)
        sent, error = await deliver_attachment(message, file, label="meme")
        if error:
            return error
        record_delivery = getattr(self.bot, "_record_delivery", None)
        if callable(record_delivery) and sent is not None:
            await record_delivery(message, sent)

        return f'__MEME_SENT__ Sent meme: "{title}" from r/{sub} ({ups} upvotes)'

class SendMediaTool(Tool):
    """Send an image/video from a URL as a Discord attachment"""
    tool_name = 'send_media'
    returns_result = True
    ends_turn = False
    produces_visible_output = True


    MAX_SIZE = 25 * 1024 * 1024

    def get_description(self):
        return (
            "Send an image/video URL as a Discord attachment. "
            "Params: url (required, direct link to media file)."
        )

    async def execute(self, message: Message, url: str | None = None, **kwargs) -> str:
        if not url:
            return "Error: url is required"

        if not _is_safe_url(url):
            return "Error: Cannot fetch from private/internal URLs"

        content_type = ""
        try:
            session = await _get_shared_session()
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=30), allow_redirects=False
            ) as resp:
                if resp.status != 200:
                    return f"Error: HTTP {resp.status}"
                content_type = ""
                headers = getattr(resp, "headers", None)
                if headers is not None:
                    with contextlib.suppress(Exception):
                        content_type = headers.get("Content-Type", "") or ""
                media_bytes = await _read_response_limited(resp, self.MAX_SIZE)
        except asyncio.TimeoutError:
            return f"Error: timed out downloading {url}"
        except Exception as e:
            return f"Error downloading: {e}"

        filename = media_attachment_filename(url, content_type, media_bytes)

        file = File(BytesIO(media_bytes), filename=filename)
        sent, error = await deliver_attachment(message, file, label="media")
        if error:
            return error
        record_delivery = getattr(self.bot, "_record_delivery", None)
        if callable(record_delivery) and sent is not None:
            await record_delivery(message, sent)

        # Attach the URL of what was actually sent (source URL + the new
        # Discord CDN URL) so the model can curl/pull/reuse either one.
        cdn_url = ""
        if sent is not None and getattr(sent, "attachments", None):
            cdn_url = sent.attachments[0].url
        result = f"__MEDIA_SENT__ Sent media: {filename}"
        result += f"\nSource URL: {url}"
        if cdn_url:
            result += f"\nFile URL: {cdn_url}"
        return result
