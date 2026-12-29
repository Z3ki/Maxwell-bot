"""One ephemeral conversation per opted-in room. No history reads or retry path."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
import logging
import os
import time

import discord

from bot_parts.luna import Decider, Luna
from maxwell_core.transport.output_safety import _sanitize_visible_reply
from context_hydration import requester_can_read_history
from message_quota import enforced_message_limit, enforced_window_seconds
from user_install import is_user_install_message

logger = logging.getLogger(__name__)
DEBOUNCE = 0.85


@dataclass
class Window:
    guild: int
    candidate: int = field(init=False, default=0)
    evaluated: tuple = field(init=False, default=())
    last_line: float = field(init=False, default=0)
    owner: int
    source: int
    started: float
    latest: int
    expires: float
    armed: bool = False
    answer_id: int = 0
    answer: str = ""
    burst: list = field(default_factory=list)
    job: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None
    attempts: int = 0
    next_call: float = 0
    committed: bool = False


@dataclass
class Delivery:
    window: Window
    target: object

    @property
    def id(self):
        # Never collide with a real request, including a later edited mention.
        return f"optional-{self.target.id}"


def configured(bot):
    if not hasattr(bot, "_followups"):
        bot._followups = None
        if (
            os.getenv("MAXWELL_FOLLOWUP_MODE") in ("live", "shadow")
            and os.getenv("MAXWELL_FOLLOWUP_KEY", "").strip()
        ):
            try:
                bot._followups = Followups(bot)
            except ValueError:
                logger.warning("Invalid follow-up settings, disabled")
    return bot._followups


def invalidate(bot, cid, ids):
    service = getattr(bot, "_followups", None)
    if service:
        w = service.rooms.get(str(cid))
        if w and {
            w.source,
            w.answer_id,
            w.latest,
            *w.evaluated,
            *(mid for mid, _ in w.burst),
        }.intersection(ids):
            service.close(str(cid), w)


class Followups:
    def __init__(self, bot):
        self.bot = bot
        self.live = os.environ["MAXWELL_FOLLOWUP_MODE"] == "live"
        self.scopes = set(os.getenv("MAXWELL_FOLLOWUP_SCOPES", "").split(","))
        self.threshold = float(os.getenv("MAXWELL_FOLLOWUP_THRESHOLD", "0.95"))
        self.limit = int(os.getenv("MAXWELL_FOLLOWUP_HOURLY", "30"))
        self.effort = os.getenv("MAXWELL_FOLLOWUP_EFFORT", "none")
        if self.effort == "off":
            self.effort = "none"
        if (
            not 0.8 <= self.threshold <= 1
            or not 1 <= self.limit <= 300
            or self.effort not in ("none", "low")
        ):
            raise ValueError
        self.calls = deque()
        self.rooms = {}
        self.luna = Luna()
        self.decider: Decider = self.luna

    def close(self, cid, w):
        if self.rooms.get(cid) is not w:
            return
        del self.rooms[cid]
        if w.timer:
            w.timer.cancel()
        w.answer = ""
        w.burst.clear()
        if w.job and w.job is not asyncio.current_task():
            w.job.cancel()

    def receive(self, msg, directed):
        """Fence older results synchronously, before asynchronous admission."""
        if (
            not msg.guild
            or is_user_install_message(msg)
            or msg.author.bot
            or msg.webhook_id
        ):
            return
        cid = str(msg.channel.id)
        w = self.rooms.get(cid)
        if w and msg.id <= w.latest:
            return
        uid = msg.author.id
        if directed:
            if w:
                self.close(cid, w)
            if (
                f"{msg.guild.id}:{cid}:{uid}" not in self.scopes
                or len(self.rooms) >= 128
            ):
                return
            created = msg.created_at.timestamp()
            if not -2 <= time.time() - created <= 15:
                return
            w = Window(
                msg.guild.id, uid, msg.id, created, msg.id, time.monotonic() + 120
            )
            self.rooms[cid] = w
            w.timer = asyncio.get_running_loop().call_later(120, self.close, cid, w)
            return
        if not w or not w.armed:
            return
        if (
            msg.guild.id != w.guild
            or uid != w.owner
            or msg.reference
            or msg.mentions
            or msg.role_mentions
            or msg.mention_everyone
            or msg.attachments
            or msg.stickers
            or msg.edited_at
            or getattr(msg, "message_snapshots", None)
            or getattr(msg, "poll", None)
            or not msg.content.strip()
            or len(msg.content) > 500
            or w.committed
            or msg.content.startswith(("/", self.bot.command_prefix))
            or not -2 <= time.time() - msg.created_at.timestamp() <= 10
        ):
            self.close(cid, w)
            return
        w.latest = w.candidate = msg.id
        if time.monotonic() - w.last_line > 2:
            w.burst.clear()
        w.last_line = time.monotonic()
        if w.job:
            w.job.cancel()

    def permitted(self, w):
        uid = str(w.owner)
        prefs = self.bot._user_preferences
        defaults = prefs.get(uid)["defaults"]
        if self.bot._control.get("message_quota_enabled"):
            quota = self.bot._message_quota.status(
                uid,
                enforced_message_limit(self.bot._control),
                enforced_window_seconds(self.bot._control),
            )
            if not quota["exempt"] and quota["used"] >= quota["limit"]:
                return False
        return (
            defaults["visibility"] == "public"
            and int(defaults["context"]) > 0
            and prefs.explicit_history_allowed(uid, w.started)
            and not self.bot._byok_vault.has_credential(uid)
        )

    async def allowed(self, msg, w):
        bot = self.bot
        cid = str(msg.channel.id)
        if self.rooms.get(cid) is not w or w.latest != msg.id:
            return False
        if not await asyncio.to_thread(self.permitted, w):
            self.close(cid, w)
            return False
        if bot._load_control() is False:
            return False
        return (
            self.rooms.get(cid) is w
            and w.latest == msg.id
            and msg.guild.id == w.guild
            and requester_can_read_history(msg)
            and msg.author.id == w.owner
            and time.monotonic() < w.expires
            and not getattr(bot, "_draining", False)
            and not bot._queued_request_policy_reason(msg)
            and bot._control.get("store_memory", True)
            and asyncio.get_running_loop().time() >= bot._stop_until.get(cid, 0)
        )

    async def delivered(self, msg, sent):
        cid = str(msg.channel.id)
        w = self.rooms.get(cid)
        if not w or w.source != msg.id or w.armed or not sent.content.strip():
            return
        if not await self.allowed(msg, w):
            return
        # A tool may post a progress update before the actual answer.
        # Stage only the newest confirmed text until the direct turn finishes.
        if w.answer_id >= sent.id:
            return
        w.answer_id = sent.id
        w.answer = sent.content[:800]
        w.expires = time.monotonic() + 60
        w.timer.cancel()
        w.timer = asyncio.get_running_loop().call_later(60, self.close, cid, w)

    def finish(self, cid, mid, outcome):
        w = self.rooms.get(cid)
        if not w or w.source != mid or w.armed:
            return
        if not w.answer_id or outcome != "delivered":
            self.close(cid, w)
            return
        w.latest = w.answer_id
        w.armed = True

    def admit(self, msg):
        cid = str(msg.channel.id)
        w = self.rooms.get(cid)
        if (
            not w
            or not w.armed
            or w.guild != msg.guild.id
            or w.candidate != msg.id
            or msg.author.id != w.owner
            or w.committed
        ):
            return
        w.candidate = 0
        if w.attempts >= 2 or time.monotonic() < w.next_call:
            w.burst.clear()
            return
        w.burst = (w.burst + [(msg.id, msg.content)])[-3:]
        w.job = self.bot._track_task(asyncio.create_task(self.evaluate(msg, w)))

    def reserve(self):
        now = time.monotonic()
        while self.calls and self.calls[0] <= now - 3600:
            self.calls.popleft()
        if len(self.calls) >= self.limit:
            logger.info("followup outcome=budget")
            return False
        self.calls.append(now)
        return True

    async def evaluate(self, msg, w):
        try:
            await asyncio.sleep(DEBOUNCE)
            if (
                w.attempts >= 2
                or time.monotonic() < w.next_call
                or not await self.allowed(msg, w)
            ):
                return
            evidence = {"maxwell": w.answer, "new": [text for _, text in w.burst]}
            w.evaluated = tuple(mid for mid, _ in w.burst)
            w.burst.clear()
            if not self.reserve():
                return
            w.attempts += 1
            w.next_call = time.monotonic() + 5
            p = await self.decider.probability(evidence)
            positive = type(p) in (float, int) and self.threshold <= p <= 1
            logger.info("followup positive=%s live=%s", positive, self.live)
            if not positive or not self.live or not await self.allowed(msg, w):
                return
            if not self.reserve():
                return
            w.committed = True
            bot = self.bot
            text = _sanitize_visible_reply(
                await self.luna.reply(evidence, self.effort)
            ).strip()
            if (
                not text
                or text.upper() == "SKIP"
                or len(text) > 1500
                or not await self.allowed(msg, w)
            ):
                return
            bot._reply_queue.submit(
                str(msg.channel.id), Delivery(w, msg), text, directed=False
            )
        except Exception as exc:
            logger.info("followup skipped error=%s", type(exc).__name__)

    async def send(self, delivery, text):
        msg, w = delivery.target, delivery.window
        cid = str(msg.channel.id)
        try:
            async with asyncio.timeout(3):
                async with asyncio.timeout(0.1):
                    await self.bot._respect_slowmode(msg.channel)
                if not await self.allowed(msg, w):
                    return
                self.close(cid, w)
                await msg.reply(
                    content=text,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                self.bot._mark_bot_sent(msg.channel)
                self.bot._last_bot_reply[cid] = time.time()
        except Exception as exc:
            logger.info("followup delivery skipped error=%s", type(exc).__name__)
