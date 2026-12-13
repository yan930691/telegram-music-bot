"""Repost source-channel songs into the library channel.

Architecture (two services, one shared MongoDB database ``wzn_repost``):

  * The always-awake userbot service (``telegramuserbot``) reads the source
    channel/group with its Telethon session and forwards the next batch of
    posts into this bot's DM, oldest first.
  * This module runs inside the ``@wznmovbot`` aiogram service. It buffers the
    forwarded posts and reposts them into ``CHANNEL_ID`` with the caption
    rules: source links -> library link, keycap emoji numbers -> plain digits,
    identical captions get ``#1``/``#2`` so parts stay distinct.

State is stored in MongoDB so it survives Render restarts:
  - ``state`` doc ``_id="main"``: sources + per-source cursor + per_run.
  - ``job`` doc ``_id="current"``: the one active run (handshake with userbot).
"""

import asyncio
import logging
import os
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from aiogram import Bot, F, Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.enums import ChatType
from aiogram.types import (
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from config import ADMIN_IDS, CHANNEL_ID

log = logging.getLogger("repost")

MMT = timezone(timedelta(hours=6, minutes=30))
REPOST_DB = os.getenv("REPOST_DB", "wzn_repost").strip() or "wzn_repost"
PROMO = os.getenv("REPOST_PROMO", "https://t.me/wznmusiclibary").strip()
QUIET = float(os.getenv("REPOST_QUIET", "8") or "8")
STALE_SENDING = float(os.getenv("REPOST_STALE_SENDING", "600") or "600")

URL_RE = re.compile(r"(?:https?://|www\.|t\.me/|telegram\.me/)\S+", re.I)
LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/"
    r"(?:c/\d+(?:/\d+)?|\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|"
    r"[A-Za-z0-9_]+(?:/\d+)?)",
    re.I,
)
SOURCE_RE = re.compile(
    r"t\.me/(?:c/(?P<priv>\d+)(?:/(?P<pmsg>\d+))?|"
    r"(?P<inv>\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)|"
    r"(?P<user>[A-Za-z0-9_]+)(?:/(?P<msg>\d+))?)",
    re.I,
)
KEYCAP_RE = re.compile(r"([0-9#*])\ufe0f?\u20e3")

_ENV_SOURCES = [x.strip() for x in os.getenv("REPOST_SOURCES", "").split(",") if x.strip()]
DEFAULT_SOURCES = _ENV_SOURCES or [
    "https://t.me/lilih_homies",
    "https://t.me/BoTawpay1",
    "https://t.me/aung_myat_tar",
]

router = Router()

_bot = None
_dp = None
_db = None
_buffer = []
_last_ts = 0.0


# ---------------------------------------------------------------------------
# helpers: caption rules (same behaviour as music_bot.py)
# ---------------------------------------------------------------------------

def plain_numbers(text):
    text = KEYCAP_RE.sub(lambda m: m.group(1), text or "")
    return text.replace("\U0001f51f", "10")


def rewrite_caption(text):
    text = plain_numbers(text or "")
    had_link = bool(URL_RE.search(text))
    if had_link:
        text = URL_RE.sub(" ", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if had_link:
        text = (text + "\n\n" if text else "") + "🎵 " + PROMO
    if len(text) > 1024:
        text = text[:1020].rstrip() + "…"
    return text


def caption_with_duplicates(captions):
    counts = Counter(c for c in captions if c)
    seen = Counter()
    out = []
    for cap in captions:
        if cap and counts[cap] > 1:
            seen[cap] += 1
            out.append(("%s #%d" % (cap, seen[cap]))[:1024])
        else:
            out.append(cap[:1024] if cap else cap)
    return out


def source_caption(msg):
    text = msg.caption or msg.text or ""
    if text.strip():
        return text.strip()
    for obj in (msg.audio, msg.document, msg.video, msg.animation, msg.voice):
        if not obj:
            continue
        name = getattr(obj, "title", None) or getattr(obj, "file_name", None) or ""
        if name:
            return os.path.splitext(name)[0]
    return ""


def normalize_source(url):
    match = SOURCE_RE.search(url or "")
    if not match:
        return None
    if match.group("priv"):
        num = match.group("priv")
        return {"key": "id:" + num, "url": "https://t.me/c/" + num,
                "start": int(match.group("pmsg") or 0)}
    if match.group("inv"):
        raw = match.group("inv")
        if raw.lower().startswith("joinchat/"):
            raw = "+" + raw.split("/", 1)[1]
        return {"key": raw.lower(), "url": "https://t.me/" + raw, "start": 0}
    user = match.group("user")
    return {"key": user.lower(), "url": "https://t.me/" + user,
            "start": int(match.group("msg") or 0)}


def extract_link(text):
    match = LINK_RE.search(text or "")
    if not match:
        return ""
    link = match.group(0)
    if not link.lower().startswith("http"):
        link = "https://" + link
    return link


def _src_id(message):
    """Original source message id from a forwarded Bot API message."""
    origin = getattr(message, "forward_origin", None)
    return int(getattr(origin, "message_id", 0) or 0) if origin else 0


def _forwarded(message):
    return bool(getattr(message, "forward_origin", None))


# ---------------------------------------------------------------------------
# MongoDB state
# ---------------------------------------------------------------------------

def _mongo():
    global _db
    if _db is None:
        from motor.motor_asyncio import AsyncIOMotorClient

        from config import MONGODB_URI

        _db = AsyncIOMotorClient(MONGODB_URI)[REPOST_DB]
    return _db


async def get_state():
    db = _mongo()
    doc = await db["state"].find_one({"_id": "main"})
    if doc is None:
        doc = {"_id": "main", "sources": {}, "order": [],
               "per_run": int(os.getenv("REPOST_PER_RUN", "30") or "30")}
        await db["state"].update_one({"_id": "main"}, {"$setOnInsert": doc},
                                     upsert=True)
    doc.setdefault("sources", {})
    doc.setdefault("order", [])
    doc.setdefault("per_run", int(os.getenv("REPOST_PER_RUN", "30") or "30"))
    return doc


async def save_state(state):
    await _mongo()["state"].replace_one({"_id": "main"}, state, upsert=True)


async def seed_sources():
    state = await get_state()
    changed = False
    for url in DEFAULT_SOURCES:
        info = normalize_source(url)
        if not info:
            continue
        if info["key"] not in state["sources"]:
            state["sources"][info["key"]] = {
                "url": info["url"], "cursor": max(0, info["start"] - 1),
                "added": int(time.time()),
            }
            state["order"].append(info["key"])
            changed = True
    if changed:
        await save_state(state)
    return state


async def get_job():
    return await _mongo()["job"].find_one({"_id": "current"})


async def create_job(key, chat_id):
    """Atomically create the single active job. Returns (ok, reason)."""
    state = await get_state()
    src = state["sources"].get(key)
    if not src:
        return False, "unknown source"
    job = {
        "id": uuid.uuid4().hex[:12], "key": key, "url": src["url"],
        "after": int(src.get("cursor") or 0),
        "limit": int(state.get("per_run") or 30),
        "chat": chat_id, "stage": "requested", "bridge": None,
        "count": 0, "error": "", "stop": False, "ts": time.time(),
    }
    res = await _mongo()["job"].update_one(
        {"_id": "current"}, {"$setOnInsert": job}, upsert=True)
    if res.upserted_id is not None:
        _buffer.clear()
        log.info("job created key=%s after=%s limit=%s", key,
                 job["after"], job["limit"])
        return True, "created"
    return False, "busy"


async def delete_job():
    await _mongo()["job"].delete_one({"_id": "current"})


async def advance_cursor(key, src_id):
    if not key or not src_id:
        return
    await _mongo()["state"].update_one(
        {"_id": "main"}, {"$max": {"sources.%s.cursor" % key: int(src_id)}})


# ---------------------------------------------------------------------------
# command handlers (admin only)
# ---------------------------------------------------------------------------

def _is_admin(message):
    return bool(message.from_user) and message.from_user.id in ADMIN_IDS


HELP = (
    "🎵 <b>Song repost</b>\n\n"
    "• channel/group link ပို့ရင် source ထည့်မယ်\n"
    "• /sources — source + cursor\n"
    "• /run — source အားလုံး ဒီနေ့ ၃၀ ပုဒ်\n"
    "• /run &lt;name&gt; — တစ်ခုပဲ\n"
    "• /setcursor &lt;name&gt; &lt;id&gt;\n"
    "• /daily &lt;n&gt; — တစ်ရက် အပုဒ်ရေ\n"
    "• /stop — ရပ်\n"
    "• target: %s" % (CHANNEL_ID or "-")
)


@router.message(F.text == "/libhelp")
async def cmd_help(message: Message):
    if not _is_admin(message):
        return
    await message.answer(HELP, parse_mode="HTML")


@router.message(F.text == "/sources")
async def cmd_sources(message: Message):
    if not _is_admin(message):
        return
    state = await get_state()
    rows = []
    for key in state["order"]:
        src = state["sources"].get(key) or {}
        rows.append("%s  cursor=%s" % (key, src.get("cursor", 0)))
    await message.answer("📚 Sources (%d):\n%s" % (
        len(rows), "\n".join(rows) or "မရှိပါ"))


@router.message(F.text.startswith("/daily"))
async def cmd_daily(message: Message):
    if not _is_admin(message):
        return
    parts = (message.text or "").split()
    state = await get_state()
    if len(parts) >= 2 and parts[1].isdigit() and 1 <= int(parts[1]) <= 200:
        state["per_run"] = int(parts[1])
        await save_state(state)
        await message.answer("✅ တစ်ရက် %d ပုဒ် ယူမယ်။" % state["per_run"])
    else:
        await message.answer("အခု တစ်ရက် %d ပုဒ်။ /daily 30 လို့ ပို့ပါ (1–200)။"
                             % state.get("per_run", 30))


@router.message(F.text.startswith("/setcursor"))
async def cmd_setcursor(message: Message):
    if not _is_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) < 3 or not parts[2].isdigit():
        await message.answer("ပုံစံ: /setcursor <နာမည်> <message id>")
        return
    key = parts[1].lower()
    state = await get_state()
    if key not in state["sources"]:
        await message.answer("❌ အဲ့နာမည် မတွေ့ပါ။ /sources ကြည့်ပါ။")
        return
    await _mongo()["state"].update_one(
        {"_id": "main"},
        {"$set": {"sources.%s.cursor" % key: int(parts[2])}})
    await message.answer("✅ %s cursor = %s" % (key, parts[2]))


@router.message(F.text.startswith("/stop"))
async def cmd_stop(message: Message):
    if not _is_admin(message):
        return
    await _mongo()["job"].update_one({"_id": "current"}, {"$set": {"stop": True}})
    _buffer.clear()
    await message.answer("🛑 ရပ်လိုက်ပြီ — ကျန်တဲ့ သီချင်းတွေ မတင်တော့ဘူး။")


@router.message(F.text.startswith("/run"))
async def cmd_run(message: Message):
    if not _is_admin(message):
        return
    parts = (message.text or "").split()
    state = await get_state()
    if not state["order"]:
        await message.answer("ချန်နယ် မရှိသေးပါ။ link ပို့ပါ။")
        return
    if len(parts) >= 2:
        key = parts[1].lower()
        if key not in state["sources"]:
            await message.answer("❌ အဲ့နာမည် မတွေ့ပါ။ /sources ကြည့်ပါ။")
            return
        keys = [key]
    else:
        keys = list(state["order"])
    asyncio.create_task(_run_keys(message.chat.id, keys))
    await message.answer("🎵 run စတင်ပြီ (%d source)..." % len(keys))


async def _run_keys(chat_id, keys):
    for key in keys:
        # wait until no active job
        for _ in range(600):
            job = await get_job()
            if not job:
                break
            await asyncio.sleep(2)
        ok, reason = await create_job(key, chat_id)
        if not ok:
            if _bot:
                await _bot.send_message(chat_id, "⏳ %s — %s" % (key, reason))
            continue
        # wait for the run to finish
        for _ in range(3600):
            await asyncio.sleep(2)
            job = await get_job()
            if not job or job.get("stage") == "error":
                break
        await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# adding a source by sending its link
# ---------------------------------------------------------------------------

@router.message(F.chat.type == ChatType.PRIVATE,
                lambda m: not (m.text or "").lstrip().startswith("/"))
async def on_private_message(message: Message):
    if _forwarded(message):
        return  # handled by the buffer middleware
    if not _is_admin(message):
        return
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    link = extract_link(text)
    if not link:
        return
    info = normalize_source(link)
    if not info:
        await message.answer("❌ လင့်ပုံစံ မမှန်ပါ။ t.me channel/group link ပို့ပါ။")
        return
    state = await get_state()
    if info["key"] in state["sources"]:
        src = state["sources"][info["key"]]
        await message.answer("✅ ရှိပြီးသား %s (cursor=%s)" % (
            src.get("url"), src.get("cursor", 0)))
        return
    state["sources"][info["key"]] = {
        "url": info["url"], "cursor": max(0, info["start"] - 1),
        "added": int(time.time()),
    }
    state["order"].append(info["key"])
    await save_state(state)
    await message.answer("✅ %s ထည့်ပြီး (cursor=%s)\n/run ပို့ရင် စတင်တင်မယ်။"
                         % (info["url"], max(0, info["start"] - 1)))


# ---------------------------------------------------------------------------
# forwarding buffer + posting
# ---------------------------------------------------------------------------

class _ForwardBufferMiddleware(BaseMiddleware):
    """Capture forwards coming from the userbot while a job is active.

    We check MongoDB (not an in-memory flag) so forwards that arrive right
    after a restart, or before ``poster_loop`` has polled, are still captured.
    """

    async def __call__(self, handler, event, data):
        message = getattr(event, "message", None)
        if (message is not None
                and message.chat.type == ChatType.PRIVATE
                and _forwarded(message)):
            try:
                job = await get_job()
            except Exception:
                job = None
            if job and job.get("stage") in ("requested", "sending", "sent"):
                if job.get("stop"):
                    return  # stop requested: swallow without posting
                bridge = job.get("bridge")
                if (bridge and message.from_user
                        and message.from_user.id != int(bridge)):
                    return await handler(event, data)
                _feed(message)
                return  # consumed: do not pass to other handlers
        return await handler(event, data)


def _feed(message):
    global _last_ts
    _buffer.append(message)
    _last_ts = time.time()


def _take_buffer():
    take, _buffer[:] = list(_buffer), []
    return take


def _job_ids(job):
    """Ordered source message ids the userbot forwarded for this job."""
    raw = (job or {}).get("ids")
    if isinstance(raw, list):
        raw = ",".join(str(x) for x in raw)
    out = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def _group(messages):
    groups = []
    for msg in messages:
        gid = msg.media_group_id
        if gid and groups and groups[-1][0] == gid:
            groups[-1][1].append(msg)
        else:
            groups.append([gid, [msg]])
    return [g for _, g in groups]


def _media_input(msg, caption):
    if msg.photo:
        return InputMediaPhoto(media=msg.photo[-1].file_id, caption=caption or None)
    if msg.video:
        return InputMediaVideo(media=msg.video.file_id, caption=caption or None)
    if msg.audio:
        return InputMediaAudio(media=msg.audio.file_id, caption=caption or None)
    if msg.document:
        return InputMediaDocument(media=msg.document.file_id, caption=caption or None)
    return None


async def _post_group(bot, group, caption):
    first = group[0]
    text_only = bool(first.text) and not any((
        first.photo, first.video, first.audio, first.document,
        first.animation, first.voice,
    ))
    if text_only:
        await bot.send_message(CHANNEL_ID, caption or first.text,
                               parse_mode=None, disable_web_page_preview=True)
        return True
    # album (2+ grouped items) -> keep it grouped as one media group
    if len(group) > 1:
        media = []
        for i, msg in enumerate(group):
            item = _media_input(msg, caption if i == 0 else None)
            if item is None:
                media = None
                break
            media.append(item)
        if media and 2 <= len(media) <= 10:
            await bot.send_media_group(chat_id=CHANNEL_ID, media=media)
            return True
        # unsupported album: copy each individually
        for msg in group:
            await bot.copy_message(chat_id=CHANNEL_ID, from_chat_id=msg.chat.id,
                                   message_id=msg.message_id,
                                   caption=caption or None, parse_mode=None)
            caption = None
        return True
    await bot.copy_message(chat_id=CHANNEL_ID, from_chat_id=first.chat.id,
                           message_id=first.message_id,
                           caption=caption or None, parse_mode=None)
    return True


async def _post_buffer(bot, job):
    """Post the buffered forwards; returns number of source messages posted."""
    count = int(job.get("count") or 0)
    messages = sorted(_take_buffer(), key=lambda m: m.message_id)
    if count and len(messages) > count:
        messages = messages[:count]
    if not messages:
        return 0
    ids = _job_ids(job)
    # Pair each received message with its original source id. ``forward_origin``
    # is authoritative; the ordered id list is the fallback for re-uploads
    # (``send_file``/``send_message``) that lose the forward header.
    pairs = []
    for i, msg in enumerate(messages):
        src = _src_id(msg)
        if not src and i < len(ids):
            src = ids[i]
        pairs.append((msg, src))
    captions = caption_with_duplicates(
        [rewrite_caption(source_caption(m)) for m, _ in pairs])
    posted = 0
    grouped = []
    for gid_pair in pairs:
        msg = gid_pair[0]
        gid = msg.media_group_id
        if gid and grouped and grouped[-1][0] == gid:
            grouped[-1][1].append(gid_pair)
        else:
            grouped.append([gid, [gid_pair]])
    idx = 0
    for _, members in grouped:
        group = [m for m, _ in members]
        caption = captions[idx] if idx < len(captions) else ""
        idx += len(group)
        try:
            await _post_group(bot, group, caption)
        except Exception as exc:
            log.warning("post failed: %s: %s", type(exc).__name__, str(exc)[:160])
            await _mongo()["job"].update_one(
                {"_id": "current", "id": job.get("id")},
                {"$set": {"stage": "error",
                          "error": "post: " + type(exc).__name__}})
            return posted
        max_src = max([src for _, src in members] or [0])
        if max_src:
            await advance_cursor(job.get("key"), max_src)
        posted += len(group)
    return posted


async def poster_loop():
    global _last_ts
    await seed_sources()
    while True:
        try:
            job = await get_job()
            if job is None:
                if _buffer:
                    _buffer.clear()
                await asyncio.sleep(1.5)
                continue

            stage = job.get("stage")
            chat = job.get("chat")

            # /stop was pressed: drop the run without advancing the cursor so
            # the remaining songs resume on the next run.
            if job.get("stop"):
                _buffer.clear()
                await delete_job()
                if _bot and chat:
                    await _bot.send_message(
                        chat, "🛑 ရပ်လိုက်ပြီ — ကျန်တဲ့ သီချင်းတွေ မတင်တော့ဘူး။")
                await asyncio.sleep(1.0)
                continue

            if stage == "sending":
                claimed = float(job.get("claimed") or 0)
                if claimed and time.time() - claimed > STALE_SENDING:
                    # The userbot died mid-forward (e.g. Render restart). Drop
                    # whatever partial forwards arrived and let it retry.
                    _buffer.clear()
                    await _mongo()["job"].update_one(
                        {"_id": "current", "id": job.get("id")},
                        {"$set": {"stage": "requested", "bridge": None,
                                  "count": 0, "ids": "", "sent_ts": 0,
                                  "error": "", "stop": False}})
                    log.warning("reset stale sending job %s", job.get("id"))
                    await asyncio.sleep(2.0)
                    continue
                await asyncio.sleep(1.0)
                continue

            if stage == "requested":
                # userbot has not claimed it yet; just wait
                await asyncio.sleep(1.0)
                continue

            if stage == "error":
                if _bot and chat:
                    await _bot.send_message(
                        chat, "❌ ရပ်လိုက်တယ်: %s" % (job.get("error") or "?"))
                await delete_job()
                _buffer.clear()
                await asyncio.sleep(1.0)
                continue

            if stage == "sent":
                count = int(job.get("count") or 0)
                have = len(_buffer)
                sent_ts = float(job.get("sent_ts") or job.get("ts") or 0)
                quiet = time.time() - max(_last_ts, sent_ts)
                if count == 0:
                    if quiet >= QUIET:
                        await delete_job()
                        _buffer.clear()
                        if _bot and chat:
                            await _bot.send_message(
                                chat, "✅ %s — အသစ် မရှိတော့ပါ။"
                                % (job.get("url", ""),))
                elif have >= count:
                    posted = await _post_buffer(_bot, job)
                    job2 = await get_job() or {}
                    await delete_job()
                    _buffer.clear()
                    if _bot and chat:
                        if job2.get("stage") == "error":
                            await _bot.send_message(
                                chat, "❌ ရပ်လိုက်တယ်: %s (%d ပုဒ် တင်ပြီး)"
                                % (job2.get("error") or "?", posted))
                        else:
                            await _bot.send_message(
                                chat, "✅ %s — %d ပုဒ် တင်ပြီးပါပြီ။"
                                % (job.get("url", ""), posted))
                elif quiet >= QUIET:
                    # Fewer forwards arrived than the userbot promised.
                    # Abort without advancing so the batch retries next run.
                    await delete_job()
                    _buffer.clear()
                    if _bot and chat:
                        await _bot.send_message(
                            chat,
                            "⚠️ %s — ပို့လာတာ %d/%d ပဲ ရလို့ ဒီတစ်ခေါက် မတင်ပါ။"
                            % (job.get("url", ""), have, count))
            await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("poster loop error")
            await asyncio.sleep(3)


async def _wake_self_loop():
    """Keep this Render service awake so forwards are processed promptly."""
    url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    if not url:
        return
    import aiohttp

    async with aiohttp.ClientSession() as session:
        while True:
            await asyncio.sleep(240)
            try:
                async with session.get(url + "/health",
                                       timeout=aiohttp.ClientTimeout(total=25)) as r:
                    log.info("keepalive %s", r.status)
            except Exception:
                log.warning("keepalive failed")


def install(dp, bot):
    """Register router, middleware and background loops on the dispatcher."""
    global _bot, _dp
    _bot = bot
    _dp = dp
    dp.include_router(router)
    dp.update.outer_middleware(_ForwardBufferMiddleware())
    asyncio.create_task(poster_loop())
    asyncio.create_task(_wake_self_loop())
    log.info("repost module installed (target=%s db=%s)", CHANNEL_ID, REPOST_DB)
