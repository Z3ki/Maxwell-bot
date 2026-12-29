"""Tool implementations for the images plugin.

Moved out of the historical bot_tools.py monolith. Shared helpers live in
``tooling.helpers``.
"""
from __future__ import annotations

import os
import stat
import threading
from urllib.parse import urlparse

from tooling import helpers as _helpers
from tools import Tool
from tooling.generated_artifacts import generated_file, register_generated_file

# Mechanical split: the original classes used the bot_tools module globals.
# Bind every helper/name here so execute() bodies keep working unchanged.
for _name in dir(_helpers):
    if _name.startswith("__"):
        continue
    globals().setdefault(_name, getattr(_helpers, _name))
del _name

_OWNED_IMAGE_PATHS: dict[str, str] = {}
_OWNED_IMAGE_LOCK = threading.Lock()
_MAX_OWNED_IMAGES = 2048


def _image_url_bills_openrouter(url: str) -> bool:
    """True when an image call would hit OpenRouter, model set or not."""
    host = (urlparse(url).hostname or "").rstrip(".").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _image_requester_id(message) -> str:
    author = getattr(message, "author", None) or getattr(message, "user", None)
    return str(getattr(author, "id", "") or "").strip()


def _remember_owned_image(path: str | None, requester_id: str | None) -> None:
    """Bind a persisted image path to the requester who generated it."""
    owner = str(requester_id or "").strip()
    if not path or not owner:
        return
    try:
        key = str(Path(path).resolve())
    except OSError:
        return
    with _OWNED_IMAGE_LOCK:
        _OWNED_IMAGE_PATHS.pop(key, None)
        while len(_OWNED_IMAGE_PATHS) >= _MAX_OWNED_IMAGES:
            _OWNED_IMAGE_PATHS.pop(next(iter(_OWNED_IMAGE_PATHS)))
        _OWNED_IMAGE_PATHS[key] = owner


def _owned_image_requester(path: Path) -> str | None:
    with _OWNED_IMAGE_LOCK:
        return _OWNED_IMAGE_PATHS.get(str(path))


def _read_owned_image_bytes(path: Path, limit: int) -> bytes:
    """Read a regular file without following a symlink swapped in after the check."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise OSError("image file is not a bounded regular file")
        opened = os.readlink(f"/proc/self/fd/{fd}")
        if Path(opened).resolve() != path:
            raise OSError("image path changed while opening")
        handle = os.fdopen(fd, "rb")
        fd = -1
        with handle:
            data = handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > limit:
        raise OSError("image file is not a bounded regular file")
    return data



def _generated_image_result(
    bot,
    image_bytes: bytes,
    *,
    prefix: str,
    summary: str,
    requester_id: str | None = None,
) -> str:
    """Return model-visible media and reusable links without a Discord send."""
    mime = _sniff_image_mime(image_bytes)
    ext = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, ".png")
    local_path, perm_url = _persist_public_image(bot, image_bytes, ext=ext, prefix=prefix)
    _remember_owned_image(local_path, requester_id)
    attachment_path = register_generated_file(image_bytes, f"{prefix}{ext}")
    preview = image_bytes
    # The tool-media dispatcher accepts base64 payloads smaller than 5 MB.
    # Keep the full generated file; resize only an oversized model preview.
    if len(preview) >= 3_750_000:
        try:
            from PIL import Image

            with Image.open(BytesIO(preview)) as image:
                image = image.convert("RGB")
                image.thumbnail((1024, 1024))
                buffer = BytesIO()
                image.save(buffer, format="JPEG", quality=88)
                preview = buffer.getvalue()
                mime = "image/jpeg"
        except Exception as exc:
            return f"Error: could not prepare generated image for model inspection ({exc})"
    result = summary + "\nNot sent to chat. Inspect the attached image and decide what to do next."
    if perm_url:
        result += f"\nImage URL: {perm_url}\nUse send_media with this URL only if you decide to send the image."
    if attachment_path:
        result += (
            f"\nAttachment path: {attachment_path}\n"
            f'Use send_file(path="{attachment_path}") if you decide to send the image. '
            "This attachment is available only during this request."
        )
    if local_path:
        result += f"\nLocal path: {local_path}"
        if getattr(getattr(bot, "config", None), "ENABLE_CREATE_SITE", False):
            result += f' (pass to create_site as images=[{{"path": "{local_path}"}}] to bundle it into a site)'
    payload = base64.b64encode(preview).decode("ascii")
    return result + f"\n__IMAGE_B64__data:{mime};base64,{payload}__END_IMAGE_B64__"


class HDImageGeneratorTool(Tool):
    """HD image generation and editing via the Gemini image model.

    Talks to the OpenAI-compatible chat endpoint rather than
    /images/generations: only the chat route accepts an input image, so
    generate and edit are the same call with or without an `image` part.
    """
    tool_name = 'hd_image'
    returns_result = True
    ends_turn = False
    accepts_input_images = True
    file_prefix = "hd"
    file_label = "HD image"


    # Discord's own limit is 25MB; inputs get downscaled well below it.
    MAX_INPUT_BYTES = 20 * 1024 * 1024
    # An empty response is usually a silent safety refusal, which repeats
    # deterministically (6/6 in testing on a photo of a real person). Retry
    # once for a genuinely flaky gateway, then stop burning ~20s a try.
    MAX_ATTEMPTS = 2
    _DATA_URI_RE = re.compile(
        r"data:image/(?P<ext>[A-Za-z0-9.+-]+);base64,(?P<b64>[A-Za-z0-9+/=]+)"
    )
    _IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

    def get_description(self):
        return (
            "Generate OR edit an HD AI image with Gemini (~10-30s). Use for high quality/HD/HQ "
            "requests, and for ANY edit of an existing image ('make the car red', 'add a hat', "
            "'remove the background', 'combine these'). "
            "Params: prompt (required — for an edit, describe the change, not the whole scene); "
            "image (optional — an http(s) URL, a request-local generated attachment path, "
            "a local path of an image this requester generated, or a list of up to 4 of them, "
            "to edit or use as reference). "
            "If image is omitted and the user attached images to the message, "
            "those are used automatically. Returns the image for inspection and a request-local attachment path. "
            "Does not send it to chat. Use send_file with that path to deliver it, or send_media with its URL when hosting is configured."
        )

    def _endpoint(self) -> tuple[str, str, str]:
        """(chat_completions_url, api_key, model), inheriting the primary endpoint."""
        cfg = self.bot.config
        base = (
            getattr(cfg, "GEMINI_IMAGE_BASE_URL", "")
            or getattr(cfg, "AI_BASE_URL", "")
            or ""
        ).rstrip("/")
        key = getattr(cfg, "GEMINI_IMAGE_API_KEY", "") or getattr(
            cfg, "AI_API_KEY", ""
        )
        model = str(getattr(cfg, "GEMINI_IMAGE_MODEL", "") or "").strip()
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        return url, key, model

    def _shrink(self, raw: bytes) -> tuple[bytes, str]:
        """Downscale an input image so the upload does not dominate latency.

        Best effort: without Pillow the original bytes go up untouched, which
        still works, just slower.
        """
        max_edge = int(getattr(self.bot.config, "GEMINI_IMAGE_MAX_INPUT_EDGE", 1024))
        try:
            from PIL import Image as _PILImage

            im = _PILImage.open(BytesIO(raw))
            im = im.convert("RGB")
            if max(im.size) > max_edge:
                ratio = max_edge / float(max(im.size))
                im = im.resize(
                    (max(1, int(im.width * ratio)), max(1, int(im.height * ratio))),
                    _PILImage.LANCZOS,
                )
            buf = BytesIO()
            im.save(buf, format="JPEG", quality=88)
            return buf.getvalue(), "image/jpeg"
        except Exception as e:
            # No Pillow (or an image it cannot open): send the bytes through
            # untouched, but label them from their magic number rather than
            # guessing — a JPEG announced as image/png gets rejected upstream.
            logger.debug(f"hd_image input downscale skipped: {type(e).__name__}")
            return raw, _sniff_image_mime(raw)

    async def _load_one(self, ref: str, requester_id: str | None = None) -> tuple[bytes | None, str]:
        """Resolve a single image reference to bytes. Returns (bytes, error)."""
        ref = str(ref).strip()
        if not ref:
            return None, "empty image reference"

        if ref.startswith("generated:"):
            item = generated_file(ref)
            if item is None:
                return None, "generated attachment is unavailable in this request"
            raw, _filename = item
            if len(raw) > self.MAX_INPUT_BYTES:
                return None, "generated image exceeds the input size limit"
            return raw, ""

        # Inline inputs obey the same bound as local and downloaded images.
        m = self._DATA_URI_RE.search(ref)
        if m:
            encoded = m.group("b64")
            if len(encoded) > 4 * ((self.MAX_INPUT_BYTES + 2) // 3):
                return None, "inline image exceeds the input size limit"
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                return None, "malformed data: URI"
            if len(raw) > self.MAX_INPUT_BYTES:
                return None, "inline image exceeds the input size limit"
            return raw, ""

        if ref.startswith(("http://", "https://")):
            if not _is_safe_url(ref):
                return None, f"refusing to fetch private/internal URL {ref[:80]}"
            try:
                session = await _get_shared_session()
                # A redirect is not re-checked by _is_safe_url, so a public URL
                # could otherwise bounce us to link-local metadata. Refuse to
                # follow, same as SendMediaTool. Many image hosts (Wikimedia,
                # Reddit) also 403 a default aiohttp UA, hence the browser one.
                async with session.get(
                    ref,
                    timeout=aiohttp.ClientTimeout(total=60),
                    allow_redirects=False,
                    headers={
                        "User-Agent": _IMAGE_FETCH_UA,
                        "Accept": "image/*,*/*;q=0.8",
                    },
                ) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        return None, (
                            f"{ref[:80]} redirects; pass the direct image URL"
                        )
                    if resp.status != 200:
                        return None, f"HTTP {resp.status} fetching {ref[:80]}"
                    return (
                        await _read_response_limited(resp, self.MAX_INPUT_BYTES)
                    ), ""
            except asyncio.TimeoutError:
                return None, f"timed out fetching {ref[:80]}"
            except Exception as e:
                return None, f"could not fetch {ref[:80]}: {e}"

        # Local files are not a shared album. Only the requester who generated
        # the image may read it back, and only from the public image dir.
        # The global temp directory is a shared scratch space, not an ownership
        # boundary, so it is never an allowed root.
        requester = str(requester_id or "").strip()
        try:
            img_dir, _ = _public_image_target(self.bot)
            if not _is_path_allowed(ref, img_dir):
                return None, f"local path outside the allowed image dirs: {ref[:80]}"
            path = Path(ref).resolve()
            if not requester or _owned_image_requester(path) != requester:
                return None, "local image path is not owned by this requester"
            return await asyncio.to_thread(
                _read_owned_image_bytes, path, self.MAX_INPUT_BYTES
            ), ""
        except OSError as exc:
            if "bounded regular file" in str(exc):
                return None, f"file too large: {ref[:80]}"
            return None, f"could not read {ref[:80]}"
        except Exception:
            return None, f"could not read {ref[:80]}"

    def _attached_images(self, message: Message) -> list[str]:
        """Image URLs attached to the triggering message."""
        urls = []
        for att in getattr(message, "attachments", None) or []:
            ctype = (getattr(att, "content_type", "") or "").lower()
            name = (getattr(att, "filename", "") or "").lower()
            if ctype.startswith("image/") or name.endswith(self._IMAGE_EXTS):
                url = getattr(att, "url", None)
                if url:
                    urls.append(url)
        return urls

    async def execute(
        self,
        message: Message,
        prompt: str | None = None,
        image: str | list | None = None,
        **kwargs,
    ) -> str:
        if not prompt:
            return "Error: prompt parameter is required"

        api_url, api_key, model = self._endpoint()
        if _image_url_bills_openrouter(api_url):
            return "Error: image generation will not call OpenRouter"
        if not model:
            return "Error: image generation is not configured (no GEMINI_IMAGE_MODEL)"
        if not api_url or api_url == "/chat/completions":
            return "Error: image generation is not configured (no GEMINI_IMAGE_BASE_URL or AI_BASE_URL)"

        # Normalize the image param: a single ref, a list, or a
        # comma/newline-separated string all mean the same thing.
        refs: list[str] = []
        if isinstance(image, (list, tuple)):
            refs = [str(x) for x in image if str(x).strip()]
        elif isinstance(image, str) and image.strip():
            text = image.strip()
            if self._DATA_URI_RE.search(text):
                refs = [text]
            elif text.startswith("["):
                # The schema advertises a JSON list for multiple images.
                try:
                    parsed = json.loads(text)
                    refs = [str(x).strip() for x in parsed if str(x).strip()]
                except Exception:
                    refs = [text]
            else:
                # Split on newlines, and on a comma only where the next ref
                # plainly begins — a bare comma split would corrupt any single
                # URL that carries one in its query string.
                refs = [
                    part.strip()
                    for line in re.split(r"\n+", text)
                    for part in re.split(r",\s*(?=https?://|/)", line)
                    if part.strip()
                ]
        if not refs and self.accepts_input_images:
            refs = self._attached_images(message)
        refs = refs[:4]  # keep the payload (and the latency) sane

        parts: list[dict] = [{"type": "text", "text": prompt}]
        loaded = 0
        for ref in refs:
            raw, err = await self._load_one(ref, _image_requester_id(message))
            if raw is None:
                logger.warning("hd_image input rejected")
                return f"Error: {err}"
            shrunk, mime = self._shrink(raw)
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{mime};base64,{base64.b64encode(shrunk).decode()}"
                    },
                }
            )
            loaded += 1

        payload = {"model": model, "messages": [{"role": "user", "content": parts}]}
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        timeout_s = int(getattr(self.bot.config, "GEMINI_IMAGE_TIMEOUT", 300))
        session = await _get_shared_session()

        # This model can spend its whole turn reasoning and return
        # finish_reason=stop with empty content — no refusal text, no image.
        # Editing a photo of a real person reproduces it every time; that is
        # a safety refusal the gateway does not label. Retry once anyway, in
        # case the gateway itself hiccuped.
        found: list[tuple[str, str]] = []
        said = ""
        last_error = ""
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                async with session.post(
                    api_url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout_s),
                ) as response:
                    body = await response.text()
                    if response.status != 200:
                        # Status only: the response body can echo the private
                        # prompt (or image metadata) back into the logs.
                        logger.error("HD image API error: %s", response.status)
                        if "quota" in body.lower():
                            return (
                                f"Error: the image model ({model}) has no quota right now."
                            )
                        last_error = (
                            "Error generating HD image: API returned status "
                            f"{response.status}"
                        )
                        if 500 <= response.status < 600:
                            continue
                        return last_error
                    try:
                        data = json.loads(body)
                    except Exception:
                        logger.error("HD image non-JSON response: [body omitted]")
                        return "Error: HD image endpoint returned a non-JSON response"
            except asyncio.TimeoutError:
                logger.warning(
                    f"HD image timed out after {timeout_s}s "
                    f"(attempt {attempt + 1}/{self.MAX_ATTEMPTS})"
                )
                last_error = f"Error: HD image generation timed out after {timeout_s}s"
                continue
            except Exception as e:
                logger.error(f"HD image generation request error: {type(e).__name__}")
                return f"Error generating HD image: {e}"

            choices = data.get("choices") or []
            if not choices:
                logger.error(f"HD image response has no choices: {list(data.keys())}")
                last_error = "Error: No image data in HD response"
                continue
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                # Some gateways hand back structured parts, not a string.
                content = " ".join(
                    p.get("text", "") if isinstance(p, dict) else str(p)
                    for p in content
                )
            content = content or ""

            found = self._DATA_URI_RE.findall(content)
            if found:
                break

            said = re.sub(r"\s+", " ", str(content)).strip()
            logger.warning(
                "HD image attempt %s/%s returned no image (text_chars=%s)",
                attempt + 1, self.MAX_ATTEMPTS, len(str(content)),
            )
            if said:
                # Actual words back means a refusal or a misread instruction,
                # not the empty-response glitch — retrying just repeats it.
                return (
                    "Error: the HD image model returned text, not an image: "
                    f"{said[:300]}"
                )

        if not found:
            if last_error:
                return last_error
            if loaded:
                return (
                    "Error: the image model returned no image. It silently "
                    "refuses to edit photos of real people — say so if that is "
                    "what was asked. Otherwise reword the edit."
                )
            return "Error: the image model returned no image. Reword the prompt."

        ext, b64 = found[0]
        try:
            image_bytes = base64.b64decode(b64)
        except Exception as e:
            logger.error(f"HD image base64 decode failed: {type(e).__name__}")
            return "Error: HD image data was not decodable"

        verb = "Edited" if loaded else "Generated"
        summary = f"{self.file_label} {verb.lower()} successfully: {prompt[:100]}"
        if loaded:
            summary += f" (from {loaded} input image{'s' if loaded > 1 else ''})"
        return _generated_image_result(
            self.bot,
            image_bytes,
            prefix=self.file_prefix,
            summary=summary,
            requester_id=_image_requester_id(message),
        )


class ImageGeneratorTool(HDImageGeneratorTool):
    """Text-to-image generation on the configured Gemini image model.

    Edits stay on hd_image. This tool never sends an input image, including
    attachments on the triggering message.
    """

    tool_name = "image_generator"
    accepts_input_images = False
    file_prefix = "image"
    file_label = "Image"

    def get_description(self):
        return (
            "Generate an AI image — the DEFAULT image tool, text-to-image only. "
            "It CANNOT take an input image: to edit/modify/restyle an existing image, use hd_image. "
            "Params: prompt (required). Returns the image for inspection and a request-local attachment path. "
            "Does not send it to chat. Use send_file with that path to deliver it, or send_media with its URL when hosting is configured."
        )

    async def execute(
        self, message: Message, prompt: str | None = None, **kwargs
    ) -> str:
        if not prompt:
            return "Error: prompt parameter is required"
        return await super().execute(message, prompt=prompt, image=None)
