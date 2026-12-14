"""Daily post forwarder: source channels -> target bot DM (user session).

This runs inside the always-awake music bot service. It reads the source
channels with the account's own MTProto session (created once with /fwdqr) and
forwards the next posts into the target bot's DM, where that bot publishes
them. Nothing is posted to a channel from here.

State lives in MongoDB (same database as the music bot):

    fwd_state   _id="main"  target, per_day, daily_at, ordered source list
    fwd_session _id="main"  MTProto StringSession for the user account
    fwd_logs    one document per run with the per-source breakdown

Per-source cursors make every run continue exactly after the last forwarded
post, and every source can be switched off without losing its cursor.
"""

import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("fwd_job")

MMT = timezone(timedelta(hours=6, minutes=30))
TARGET_DEFAULT = (os.getenv("FWD_TARGET_BOT", "@GussesFootballprowzn_bot")
                  .strip() or "@GussesFootballprowzn_bot")
PER_DAY_DEFAULT = int(os.getenv("FWD_PER_DAY", "100") or "100")
DAILY_AT_DEFAULT = (os.getenv("FWD_DAILY_AT", "13:00").strip() or "13:00")
DELAY = float(os.getenv("FWD_DELAY", "1.2") or "1.2")
DM_SCAN = int(os.getenv("FWD_DM_SCAN", "2000") or "2000")
MAX_GROUPS_CHECK_FAILS = 5
RUN_LOCK = asyncio.Lock()
_pending_logins = {}


class FwdError(Exception):
    pass


def _today() -> str:
    return datetime.now(MMT).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# MongoDB state
# ---------------------------------------------------------------------------

class Store:
    def __init__(self):
        from motor.motor_asyncio import AsyncIOMotorClient

        self._client = AsyncIOMotorClient(os.environ["MONGODB_URI"])
        db = self._client.get_database()
        self._state = db["fwd_state"]
        self._session = db["fwd_session"]
        self._logs = db["fwd_logs"]

    async def get_state(self):
        doc = await self._state.find_one({"_id": "main"}) or {}
        doc.setdefault("target", TARGET_DEFAULT)
        doc.setdefault("per_day", PER_DAY_DEFAULT)
        doc.setdefault("daily_at", DAILY_AT_DEFAULT)
        doc.setdefault("enabled", True)
        doc.setdefault("sources", [])
        return doc

    async def patch(self, fields):
        await self._state.update_one({"_id": "main"}, {"$set": fields}, upsert=True)

    async def save_sources(self, sources):
        await self._state.update_one(
            {"_id": "main"}, {"$set": {"sources": sources}}, upsert=True)

    async def set_cursor(self, key, cursor):
        await self._state.update_one(
            {"_id": "main"},
            {"$set": {"sources.$[s].cursor": int(cursor),
                      "sources.$[s].last_sent": time.time()}},
            array_filters=[{"s.key": key}],
        )

    async def get_session(self):
        doc = await self._session.find_one({"_id": "main"}) or {}
        return str(doc.get("session") or "").strip()

    async def save_session(self, session):
        await self._session.update_one(
            {"_id": "main"}, {"$set": {"session": session}}, upsert=True)

    async def save_log(self, doc):
        try:
            await self._logs.insert_one(doc)
        except Exception:
            log.warning("could not write fwd log", exc_info=True)

    async def logs(self, limit=5):
        return [d async for d in self._logs.find({}).sort("ts", -1).limit(limit)]

    async def sent_today(self):
        start = datetime.now(MMT).replace(hour=0, minute=0, second=0,
                                           microsecond=0)
        total = 0
        async for doc in self._logs.find({"ts": {"$gte": start.timestamp()}}):
            total += int(doc.get("sent") or 0)
        return total

    async def claim_day(self, day):
        doc = await self.get_state()
        if str(doc.get("last_daily") or "") == day:
            return False
        attempts = int(doc.get("daily_attempts") or 0)
        if str(doc.get("daily_day") or "") == day and attempts >= 4:
            return False
        if str(doc.get("daily_day") or "") != day:
            attempts = 0
        await self.patch({"daily_day": day, "daily_attempts": attempts + 1})
        return True

    async def mark_day_done(self, day):
        await self.patch({"last_daily": day, "daily_attempts": 0})


_store = None


def store() -> Store:
    global _store
    if _store is None:
        _store = Store()
    return _store


# ---------------------------------------------------------------------------
# Telethon plumbing
# ---------------------------------------------------------------------------

def _credentials():
    from config import TG_API_ID, TG_API_HASH

    try:
        api_id = int(TG_API_ID or 0)
    except (TypeError, ValueError):
        api_id = 0
    api_hash = str(TG_API_HASH or "").strip()
    if not (api_id and api_hash):
        raise FwdError(
            "TG_API_ID / TG_API_HASH မရှိပါ — Render Environment မှာ ထည့်ပါ")
    return api_id, api_hash


def _new_client(session_string=""):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id, api_hash = _credentials()
    return TelegramClient(StringSession(session_string), api_id, api_hash)


async def open_user_client():
    """Connected, authorized client from the stored session."""
    session = await store().get_session()
    if not session:
        raise FwdError("User session မရှိသေးပါ — /fwdqr နဲ့ scan လုပ်ပါ")
    client = _new_client(session)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise FwdError(
                "Session သက်တမ်းမရှိတော့ပါ — /fwdqr နဲ့ အသစ် scan လုပ်ပါ")
    except FwdError:
        await client.disconnect()
        raise
    except Exception as exc:
        await client.disconnect()
        raise FwdError("Session စစ်မရပါ: " + type(exc).__name__)
    return client


def _marked_id(peer):
    from telethon import utils

    return str(utils.get_peer_id(peer))


def _forward_origin(msg):
    """(peer, message_id) of a forwarded post, else None."""
    from telethon.tl.types import PeerChannel

    origin = getattr(msg, "forward_origin", None)
    if origin is not None:
        chat = getattr(origin, "chat", None)
        mid = int(getattr(origin, "message_id", 0) or 0)
        if chat is not None and mid:
            return chat, mid
        return None
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    mid = int(getattr(fwd, "channel_post", 0) or 0)
    channel_id = int(getattr(fwd, "channel_id", 0) or 0)
    if channel_id and mid:
        return PeerChannel(channel_id), mid
    return None


async def _title_for(client, peer):
    try:
        entity = await client.get_entity(peer)
    except Exception:
        return "", ""
    title = getattr(entity, "title", "") or getattr(entity, "first_name", "") or ""
    username = getattr(entity, "username", "") or ""
    return title, username


def _short(title, limit=42):
    title = " ".join(str(title or "").split())
    return title if len(title) <= limit else title[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# AI-movie channel detection
# ---------------------------------------------------------------------------

AI_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(ai|a\.i\.)(?![A-Za-z0-9])", re.I)
AI_PHRASES = (
    "ai movie", "ai movies", "ai film", "aimovie", "ai clip", "aiclip",
    "ai generated", "ai video", "ai ဇာတ်ကား", "ai ရုပ်ရှင်", "ai ဖန်တီး",
    "ai ဗီဒီယို", "#aimovie", "ai ရုပ်",
)


def _ai_hit(text) -> bool:
    low = " ".join(str(text or "").split()).lower()
    if not low:
        return False
    if any(p in low for p in AI_PHRASES):
        return True
    return bool(AI_TOKEN_RE.search(low))


async def inspect_source(client, entity, sample=15):
    """Heuristic: does this channel look like an AI-movie channel?

    Title/username with a standalone "AI" already scores 3. Otherwise the
    last ``sample`` posts are counted and 3+ mentions are enough.
    """
    title = getattr(entity, "title", "") or ""
    username = getattr(entity, "username", "") or ""
    title_hit = _ai_hit(title) or _ai_hit(username.replace("_", " "))
    score = 3 if title_hit else 0
    hits = 0
    total = 0
    evidence = ""
    try:
        msgs = await client.get_messages(entity, limit=sample)
    except Exception:
        msgs = []
    for msg in msgs or []:
        text = getattr(msg, "message", "") or ""
        if not text and not getattr(msg, "media", None):
            continue
        total += 1
        if _ai_hit(text):
            hits += 1
            if not evidence:
                evidence = " ".join(text.split())[:70]
    score += hits
    return {
        "ai": score >= 3,
        "title_hit": title_hit,
        "hits": hits,
        "total": total,
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# source helpers
# ---------------------------------------------------------------------------

async def init_from_dm(scan=DM_SCAN):
    """Build the source list from the bot DM history (continues after the
    newest post that was already forwarded from each channel)."""
    state = await store().get_state()
    target = state.get("target") or TARGET_DEFAULT
    client = await open_user_client()
    try:
        bot = await client.get_entity(target)
        found = {}
        scanned = 0
        async for msg in client.iter_messages(bot, limit=scan):
            scanned += 1
            hit = _forward_origin(msg)
            if not hit:
                continue
            peer, mid = hit
            try:
                key = _marked_id(peer)
            except Exception:
                continue
            if key == _marked_id(bot):
                continue
            item = found.setdefault(key, {
                "key": key, "ref": key, "cursor": 0, "count": 0,
                "title": "", "username": "", "last": 0.0,
            })
            item["count"] += 1
            item["last"] = max(item["last"], msg.date.timestamp() if msg.date else 0)
            if mid > item["cursor"]:
                item["cursor"] = mid
        if not found:
            return {
                "ok": False, "scanned": scanned, "found": 0,
                "reason": "DM ထဲမှာ forward လုပ်ထားတဲ့ post မတွေ့ပါ — /fwdadd နဲ့ ချန်နယ် ထည့်ပါ",
            }
        for key, item in found.items():
            title, username = await _title_for(client, int(key))
            item["title"] = title or str(key)
            item["username"] = username
            try:
                entity = await client.get_entity(int(key))
                item["ai"] = await inspect_source(client, entity)
            except Exception:
                item["ai"] = {"ai": _ai_hit(item["title"]),
                              "title_hit": _ai_hit(item["title"]),
                              "hits": 0, "total": 0, "evidence": ""}
        existing = {(s.get("key") or ""): s for s in state.get("sources") or []}
        merged = []
        for key, item in found.items():
            old = existing.pop(key, None) or {}
            info = item.get("ai") or {}
            manual = bool(old.get("manual", False))
            enabled = bool(old.get("enabled", True))
            if info.get("ai") and not manual:
                enabled = False
            cursor = max(int(item["cursor"]), int(old.get("cursor") or 0))
            merged.append({
                "key": key,
                "ref": key,
                "title": item["title"] or old.get("title") or key,
                "username": item["username"] or old.get("username") or "",
                "enabled": enabled,
                "manual": manual,
                "cursor": cursor,
                "added": old.get("added") or time.time(),
                "last_sent": old.get("last_sent") or 0,
                "dm_posts": item["count"],
                "ai": bool(info.get("ai")),
                "ai_hits": int(info.get("hits") or 0),
                "ai_total": int(info.get("total") or 0),
                "ai_evidence": info.get("evidence") or "",
            })
        # keep channels the user added by hand but that never appear in the DM
        for key, old in existing.items():
            if old.get("key"):
                merged.append(old)
        merged.sort(key=lambda s: (-int(s.get("dm_posts") or 0),
                                   str(s.get("title") or "")))
        await store().save_sources(merged)
        return {"ok": True, "scanned": scanned, "found": len(found),
                "sources": merged}
    finally:
        await client.disconnect()


def post_link(username, key, mid):
    """Public t.me link when the channel has a username, else a /c/ link."""
    mid = int(mid or 0)
    if mid <= 0:
        return ""
    if username:
        return f"https://t.me/{username}/{mid}"
    cid = str(key or "")
    if cid.startswith("-100"):
        cid = cid[4:]
    else:
        cid = cid.lstrip("-")
    if not cid:
        return ""
    return f"https://t.me/c/{cid}/{mid}"


async def last_links(scan=DM_SCAN):
    """Newest forwarded post per source channel inside the target bot DM."""
    state = await store().get_state()
    target = state.get("target") or TARGET_DEFAULT
    stored = {s.get("key") or "": s for s in state.get("sources") or []}
    client = await open_user_client()
    found = {}
    scanned = 0
    try:
        bot = await client.get_entity(target)
        bot_key = _marked_id(bot)
        async for msg in client.iter_messages(bot, limit=int(scan or DM_SCAN)):
            scanned += 1
            hit = _forward_origin(msg)
            if not hit:
                continue
            peer, mid = hit
            try:
                key = _marked_id(peer)
            except Exception:
                continue
            if key == bot_key or key in found:
                continue
            found[key] = {
                "key": key, "mid": int(mid),
                "date": msg.date.timestamp() if msg.date else 0,
                "text": " ".join((msg.message or "").split())[:80],
            }
        if not found:
            return {"ok": True, "scanned": scanned, "rows": [], "target": target}
        for key, item in found.items():
            title, username = await _title_for(client, int(key))
            old = stored.get(key) or {}
            item["title"] = title or old.get("title") or key
            item["username"] = username or old.get("username") or ""
            item["link"] = post_link(item["username"], key, item["mid"])
    finally:
        await client.disconnect()
    rows = sorted(found.values(), key=lambda r: r.get("date") or 0,
                  reverse=True)
    return {"ok": True, "scanned": scanned, "rows": rows, "target": target}


def parse_post_ref(ref):
    """Return (channel_ref, cursor_msg_id) for a post link, else (ref, None)."""
    text = str(ref or "").strip()
    m = re.search(r"(?:https?://)?t\.me/c/(\d+)/(\d+)", text)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)/(\d+)", text)
    if m and m.group(1).lower() not in ("c", "joinchat", "s"):
        return m.group(1), int(m.group(2))
    return text, None


async def add_source(ref, include_backlog=False):
    ref = str(ref or "").strip()
    ref, post_cursor = parse_post_ref(ref)
    if isinstance(ref, str) and re.fullmatch(r"-?\d+", ref):
        ref = int(ref)
    client = await open_user_client()
    try:
        entity = await client.get_entity(ref)
        key = _marked_id(entity)
        title = getattr(entity, "title", "") or str(key)
        username = getattr(entity, "username", "") or ""
        info = await inspect_source(client, entity)
        if post_cursor is not None:
            cursor = int(post_cursor)
        elif include_backlog:
            cursor = 0
        else:
            msgs = await client.get_messages(entity, limit=1)
            cursor = msgs[0].id if msgs else 0
    finally:
        await client.disconnect()
    state = await store().get_state()
    sources = [s for s in state.get("sources") or [] if s.get("key") != key]
    sources.append({
        "key": key, "ref": key, "title": title, "username": username,
        "enabled": not info["ai"], "manual": False,
        "cursor": cursor, "added": time.time(), "last_sent": 0,
        "ai": bool(info["ai"]), "ai_hits": info["hits"],
        "ai_total": info["total"], "ai_evidence": info["evidence"],
    })
    await store().save_sources(sources)
    return {"key": key, "title": title, "username": username,
            "cursor": cursor, "ai": info, "from_post": post_cursor is not None}


async def audit_sources():
    """Re-check every source for AI-movie content; auto-disable flagged ones."""
    state = await store().get_state()
    sources = state.get("sources") or []
    if not sources:
        return {"ok": False, "reason": "Source မရှိသေးပါ", "sources": []}
    client = await open_user_client()
    changed = []
    try:
        for src in sources:
            try:
                entity = await client.get_entity(src.get("ref") or src["key"])
            except Exception as exc:
                src["audit_error"] = type(exc).__name__
                continue
            src["title"] = getattr(entity, "title", "") or src.get("title") or src["key"]
            src["username"] = (getattr(entity, "username", "") or
                               src.get("username") or "")
            info = await inspect_source(client, entity)
            was = bool(src.get("enabled", True))
            src["ai"] = bool(info["ai"])
            src["ai_hits"] = info["hits"]
            src["ai_total"] = info["total"]
            src["ai_evidence"] = info["evidence"]
            if info["ai"] and not src.get("manual"):
                src["enabled"] = False
            if was != bool(src.get("enabled", True)) or info["ai"]:
                changed.append((src, was, info))
    finally:
        await client.disconnect()
    await store().save_sources(sources)
    return {"ok": True, "sources": sources, "changed": changed}


async def probe_sources():
    """Latest message id per source (for the status screen)."""
    state = await store().get_state()
    sources = state.get("sources") or []
    if not sources:
        return sources
    client = await open_user_client()
    try:
        for src in sources:
            try:
                entity = await client.get_entity(src.get("ref") or src["key"])
                msgs = await client.get_messages(entity, limit=1)
                src["latest"] = msgs[0].id if msgs else 0
                src["title"] = getattr(entity, "title", "") or src.get("title") or src["key"]
                src["username"] = getattr(entity, "username", "") or src.get("username") or ""
            except Exception as exc:
                src["latest"] = None
                src["probe_error"] = type(exc).__name__
    finally:
        await client.disconnect()
    return sources


# ---------------------------------------------------------------------------
# forwarding
# ---------------------------------------------------------------------------

async def _post_groups(client, entity, after, max_messages=400):
    """Yield lists of message ids; one list per post (albums kept together)."""
    from telethon.tl.types import MessageService

    pending = []
    pending_gid = None
    used = 0
    async for msg in client.iter_messages(
            entity, min_id=int(after), reverse=True, limit=max_messages):
        used += 1
        if used > max_messages:
            break
        if isinstance(msg, MessageService) or getattr(msg, "action", None):
            continue
        if not (msg.media or (msg.message and msg.message.strip())):
            continue
        gid = getattr(msg, "grouped_id", None)
        if gid:
            if pending and pending_gid != gid:
                yield pending
                pending, pending_gid = [], None
            pending.append(msg.id)
            pending_gid = gid
        else:
            if pending:
                yield pending
                pending, pending_gid = [], None
            yield [msg.id]
    if pending:
        yield pending


async def _forward_group(client, target, entity, ids, attempts=2):
    from telethon.errors import FloodWaitError

    last_error = ""
    for attempt in range(attempts):
        try:
            await client.forward_messages(target, ids, from_peer=entity)
            return True, ""
        except FloodWaitError as exc:
            wait = min(int(getattr(exc, "seconds", 10)) + 3, 900)
            log.warning("FloodWait %ss while forwarding", wait)
            await asyncio.sleep(wait)
            last_error = "FloodWait"
        except Exception as exc:
            last_error = type(exc).__name__
            if attempt + 1 < attempts:
                await asyncio.sleep(2.5)
                continue
            break
    return False, last_error


async def _resolve_entity(client, ref):
    """Resolve a channel ref; warm dialog cache once for private channels."""
    raw = ref if ref is not None else ""
    if isinstance(raw, str) and re.fullmatch(r"-?\d+", raw.strip()):
        raw = int(raw.strip())
    try:
        return await client.get_entity(raw)
    except Exception as first:
        # Private channels need the account to have seen them (joined/dialog).
        if isinstance(raw, int):
            try:
                await client.get_dialogs(limit=200)
                return await client.get_entity(raw)
            except Exception:
                pass
        raise first


async def _run_source(client, target, src, cap, dry_run, pause=DELAY):
    """Forward up to cap posts of one source. Returns a result dict."""
    result = {
        "key": src["key"], "title": src.get("title") or src["key"],
        "sent": 0, "first_id": None, "last_id": None,
        "skipped": 0, "error": "", "no_new": False,
    }
    if cap <= 0:
        return result
    try:
        entity = await _resolve_entity(client, src.get("ref") or src["key"])
    except Exception as exc:
        detail = str(exc).strip()
        if isinstance(exc, ValueError):
            msg = ("channel ဖွင့်မရပါ — scan လုပ်ထားတဲ့ account က "
                   "ဒီချန်နယ်ကို join/membership မရှိသေးတာ ဖြစ်နိုင်ပါတယ်")
        else:
            msg = "channel ဖွင့်မရပါ: " + type(exc).__name__
        if detail and detail != type(exc).__name__:
            msg += f" ({detail[:120]})"
        result["error"] = msg
        return result
    title = getattr(entity, "title", "") or result["title"]
    result["title"] = title

    cursor = int(src.get("cursor") or 0)
    fails_in_row = 0
    async for ids in _post_groups(client, entity, cursor):
        if result["sent"] >= cap:
            break
        if dry_run:
            result["sent"] += 1
            result["first_id"] = result["first_id"] or ids[0]
            result["last_id"] = ids[-1]
            cursor = ids[-1]
            continue
        ok, err = await _forward_group(client, target, entity, ids)
        last = ids[-1]
        if ok:
            result["sent"] += 1
            result["first_id"] = result["first_id"] or ids[0]
            result["last_id"] = last
            fails_in_row = 0
            cursor = last
            await store().set_cursor(src["key"], cursor)
        else:
            result["skipped"] += 1
            fails_in_row += 1
            cursor = last
            await store().set_cursor(src["key"], cursor)
            log.warning("forward failed for %s ids %s..%s: %s",
                        src["key"], ids[0], last, err)
            if fails_in_row >= MAX_GROUPS_CHECK_FAILS:
                result["error"] = (
                    "post တွေ forward မရတော့ပါ (%s) — ချန်နယ် စစ်ပါ" % err)
                break
        await asyncio.sleep(pause)
    if result["sent"] == 0 and not result["skipped"]:
        result["no_new"] = True
    return result


async def run(per_day=None, dry_run=False, note=""):
    """One daily-style run. Returns a summary dict."""
    async with RUN_LOCK:
        state = await store().get_state()
        sources = [s for s in state.get("sources") or [] if s.get("enabled", True)]
        total = int(per_day or state.get("per_day") or PER_DAY_DEFAULT)
        summary = {
            "ok": False, "dry": bool(dry_run), "ts": time.time(),
            "target": state.get("target") or TARGET_DEFAULT,
            "total": total, "sent": 0, "skipped": 0,
            "sources": [], "error": "", "note": note,
            "disabled": len(state.get("sources") or []) - len(sources),
        }
        if not sources:
            summary["error"] = "Source မရှိသေးပါ — /fwdinit သို့ /fwdadd"
            return summary

        client = await open_user_client()
        try:
            target = await client.get_entity(summary["target"])
        except Exception as exc:
            await client.disconnect()
            summary["error"] = "Target bot ဖွင့်မရပါ: " + type(exc).__name__
            return summary

        base, rem = divmod(total, len(sources))
        remaining = total
        carry = 0
        try:
            for idx, src in enumerate(sources):
                cap = min(base + (1 if idx < rem else 0) + carry, remaining)
                try:
                    res = await _run_source(client, target, src, cap, dry_run)
                except Exception as exc:
                    log.exception("source failed")
                    res = {
                        "key": src.get("key"), "title": src.get("title") or "?",
                        "sent": 0, "skipped": 0, "no_new": False,
                        "error": type(exc).__name__,
                    }
                summary["sources"].append(res)
                summary["sent"] += res["sent"]
                summary["skipped"] += res["skipped"]
                remaining -= res["sent"]
                carry = max(0, cap - res["sent"])
                if remaining <= 0:
                    break
        finally:
            await client.disconnect()

        errored = [r for r in summary["sources"] if r.get("error")]
        quiet = bool(summary["sources"]) and all(
            r.get("no_new") for r in summary["sources"])
        summary["ok"] = bool(
            summary["sent"] or summary["skipped"] or (quiet and not errored))
        if not dry_run:
            await store().patch({"last_run": time.time(),
                                 "last_result": summary["sent"]})
            await store().save_log(summary)
        return summary


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------

def format_report(summary):
    when = datetime.now(MMT).strftime("%Y-%m-%d %H:%M")
    head = "🧪 Dry-run" if summary.get("dry") else "📤 Forward အစီရင်ခံစာ"
    lines = [
        f"<b>{head}</b>",
        f"🕒 {when}",
        f"🎯 Target: <code>{html.escape(summary.get('target') or '')}</code>",
        f"📦 ပို့ပြီး: <b>{summary.get('sent', 0)}</b> / {summary.get('total', 0)} post",
    ]
    if summary.get("skipped"):
        lines.append(f"⚠️ မပို့နိုင်ဘဲ ကျော်: {summary['skipped']}")
    if summary.get("disabled"):
        lines.append(f"⛔ ပိတ်ထားတဲ့ ချန်နယ်: {summary['disabled']}")
    if summary.get("error"):
        lines.append(f"❌ {html.escape(summary['error'])}")
    lines.append("")
    for i, res in enumerate(summary.get("sources") or [], 1):
        title = html.escape(_short(res.get("title"), 48))
        if res.get("error"):
            lines.append(f"{i}. ❌ {title} — {html.escape(res['error'])}")
        elif res.get("no_new"):
            lines.append(f"{i}. ⚪ {title} — post အသစ် မရှိ")
        elif res.get("sent"):
            span = ""
            if res.get("first_id") and res.get("last_id"):
                span = f" ({res['first_id']} → {res['last_id']})"
            extra = f" • ကျော် {res['skipped']}" if res.get("skipped") else ""
            lines.append(
                f"{i}. ✅ {title} — {res['sent']} post{span}{extra}")
        else:
            lines.append(f"{i}. ⚪ {title} — ဘာမှ မပို့ခဲ့ပါ")
    return "\n".join(lines)


async def notify(bot, text):
    from config import ADMIN_IDS

    for uid in ADMIN_IDS:
        try:
            await bot.send_message(uid, text)
        except Exception:
            log.warning("report to %s failed", uid, exc_info=True)


# ---------------------------------------------------------------------------
# daily scheduler
# ---------------------------------------------------------------------------

async def scheduler(bot):
    if not os.environ.get("MONGODB_URI"):
        return
    await asyncio.sleep(25)
    log.info("forward scheduler started (daily at %s MMT)", DAILY_AT_DEFAULT)
    while True:
        try:
            state = await store().get_state()
            at = str(state.get("daily_at") or DAILY_AT_DEFAULT)
            now = datetime.now(MMT)
            if (state.get("enabled", True) and state.get("sources")
                    and now.strftime("%H:%M") >= at):
                day = now.strftime("%Y-%m-%d")
                if await store().claim_day(day):
                    log.info("daily forward starting for %s", day)
                    try:
                        summary = await run(note="daily")
                    except FwdError as exc:
                        summary = {"ok": False, "sent": 0, "sources": [],
                                   "error": str(exc), "target": ""}
                        log.warning("daily forward skipped: %s", exc)
                    except Exception as exc:
                        summary = {"ok": False, "sent": 0, "sources": [],
                                   "error": type(exc).__name__, "target": ""}
                        log.exception("daily forward failed")
                    if summary.get("ok"):
                        await store().mark_day_done(day)
                    report = format_report(summary)
                    if not summary.get("ok"):
                        report += "\n\n🔁 နောက်တစ်ခါ ထပ်ကြိုးစားပါမယ်"
                    await notify(bot, report)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("forward scheduler error")
        await asyncio.sleep(60)
