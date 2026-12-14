"""Admin commands for the daily forwarder (/fwd...).

The heavy lifting lives in services/fwd_job.py. Everything here is admin-only.
"""

import asyncio
import html
import io
import logging
from datetime import datetime

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
)

from config import ADMIN_IDS
from services import fwd_job

log = logging.getLogger("fwd")
router = Router()

_bot = None


def install(dp, bot):
    global _bot
    _bot = bot

    # Every private message is logged so a silent command is easy to trace.
    @dp.message.outer_middleware()
    async def _log_private(handler, event, data):
        try:
            if getattr(event, "chat", None) and event.chat.type == "private":
                log.info("private msg chat=%s user=%s text=%r",
                         event.chat.id,
                         getattr(event.from_user, "id", None),
                         (event.text or "")[:60])
        except Exception:
            pass
        return await handler(event, data)

    # Non-admins get an answer instead of silence, and it is logged.
    @router.message.middleware()
    async def _guard(handler, event, data):
        user = getattr(event, "from_user", None)
        if not _is_admin(user):
            try:
                await event.answer(
                    "❌ ဒီ command ကို admin ပဲ ရပါတယ်။\n"
                    f"သင့် Telegram id: <code>{getattr(user, 'id', 0)}</code>")
            except Exception:
                pass
            return
        return await handler(event, data)

    dp.include_router(router)
    asyncio.create_task(fwd_job.scheduler(bot))

    @dp.errors()
    async def _report_error(event) -> bool:
        exc = event.exception
        log.error("update failed: %s", exc, exc_info=exc)
        text = (f"⚠️ <b>Bot error</b>\n{html.escape(type(exc).__name__)}\n"
                f"<code>{html.escape(str(exc)[:400])}</code>")
        for uid in ADMIN_IDS:
            try:
                await bot.send_message(uid, text)
            except Exception:
                pass
        return True


def _is_admin(user) -> bool:
    ok = bool(user and user.id in ADMIN_IDS)
    if not ok and user:
        log.info("fwd: ignoring non-admin %s", user.id)
    return ok


def _esc(value) -> str:
    return html.escape(str(value or ""))


def _err_text(exc) -> str:
    if isinstance(exc, fwd_job.FwdError):
        return html.escape(str(exc))
    return type(exc).__name__


def _badge(src) -> str:
    if not src.get("enabled", True):
        return "🤖" if src.get("ai") else "⛔"
    return "✅"


def _src_title(src) -> str:
    title = fwd_job._short(src.get("title") or src.get("key"), 40)
    user = src.get("username")
    if user:
        return f"{title} (@{user})"
    return title


async def _render_sources(probe=True):
    state = await fwd_job.store().get_state()
    sources = list(state.get("sources") or [])
    if probe and sources:
        try:
            sources = await asyncio.wait_for(
                fwd_job.probe_sources(), timeout=45)
        except Exception as exc:
            log.info("probe failed: %s", type(exc).__name__)
            sources = list(state.get("sources") or [])
    if not sources:
        return ("📋 Source မရှိသေးပါ။\n"
                "• <code>/fwdinit</code> — bot DM ထဲက forward လုပ်ထားတာတွေကနေ "
                "အလိုလျောက် ရှာရန်\n"
                "• <code>/fwdadd t.me/xxx</code> — ကိုယ်တိုင် ထည့်ရန်", None)

    lines = [
        "📋 <b>Forward ရင်းမြစ် ချန်နယ်များ</b>",
        "✅ ပို့နေ • ⛔ ပိတ်ထား • 🤖 AI movie (ပိတ်ထား)",
        "",
    ]
    buttons = []
    for i, src in enumerate(sources[:30], 1):
        badge = _badge(src)
        title = _esc(_src_title(src))
        cursor = int(src.get("cursor") or 0)
        latest = src.get("latest")
        if latest is None:
            tail = f"next {cursor}" if cursor else "အစကနေ"
        else:
            left = max(0, int(latest) - cursor)
            tail = f"ကျန် ~{left} • next {cursor + 1}"
        tag = " <i>(AI movie)</i>" if src.get("ai") else ""
        lines.append(f"{badge} <b>{i}.</b> {title}{tag}\n     {tail}")
        buttons.append(InlineKeyboardButton(
            text=f"{badge} {i}", callback_data=f"fwdt:{src['key']}"))
    if len(sources) > 30:
        lines.append(f"… နောက်ထပ် {len(sources) - 30} ခု")
    rows = [buttons[i:i + 6] for i in range(0, len(buttons), 6)]
    rows.append([
        InlineKeyboardButton(text="🤖 AI ပြန်စစ်", callback_data="fwda:run"),
        InlineKeyboardButton(text="📊 Status", callback_data="fwda:status"),
    ])
    lines.append("")
    lines.append("ခလုတ်နှိပ်ရင် အဲ့ဒီချန်နယ် ဖွင့်/ပိတ် ပြောင်းမယ်။")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _status_text():
    st = fwd_job.store()
    state = await st.get_state()
    sources = state.get("sources") or []
    on = sum(1 for s in sources if s.get("enabled", True))
    ai = sum(1 for s in sources if s.get("ai"))
    try:
        today = await st.sent_today()
    except Exception:
        today = 0
    session = await st.get_session()
    session_ok = "✅ ရှိပြီး" if session else "❌ မရှိသေး (/fwdqr)"
    lines = [
        "📤 <b>Forward Bot Status</b>",
        f"• Auto: {'✅ ဖွင့်' if state.get('enabled', True) else '⛔ ပိတ်'}"
        f" • နေ့စဉ် {_esc(state.get('daily_at'))} MMT",
        f"• တစ်ရက်: {state.get('per_day')} post",
        f"• Target: <code>{_esc(state.get('target'))}</code>",
        f"• Source: {len(sources)} ခု (✅ {on} • ⛔ {len(sources) - on}"
        f"{f' • 🤖 {ai}' if ai else ''})",
        f"• ဒီနေ့ ပို့ပြီး: {today} post",
        f"• Session: {session_ok}",
    ]
    if state.get("last_daily"):
        lines.append(f"• နောက်ဆုံး run: {_esc(state.get('last_daily'))}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

HELP = (
    "📤 <b>Daily Forwarder</b> (@GussesFootballprowzn_bot)\n\n"
    "<b>ချန်နယ် စီမံ</b>\n"
    "• /fwdsrc — ချန်နယ်စာရင်း + ဖွင့်/ပိတ် ခလုတ်\n"
    "• /fwdinit — bot DM ထဲက ကိုယ်ပို့ခဲ့တဲ့ forward တွေကနေ ရှာပြီး ဆက်ပို့ရန် သတ်မှတ်\n"
    "• /fwdadd &lt;link|@username|post link&gt; [all] — ချန်နယ် ထည့် (post link ပေးရင် အဲ့ဒီ post နောက်ကနေ စမယ်)\n"
    "• /fwddel &lt;နံပါတ်&gt; — ဖျက်\n"
    "• /fwdon &lt;နံပါတ်&gt; • /fwdoff &lt;နံပါတ်&gt; — ဖွင့်/ပိတ်\n"
    "• /fwdaudit — AI movie ချန်နယ် ဟုတ်မဟုတ် ပြန်စစ် (တွေ့ရင် အလိုလို ပိတ်)\n"
    "• /fwdlast [n] — Gusses bot ဆီ နောက်ဆုံးပို့ခဲ့တဲ့ post link တွေ ပြန်ရှာ\n\n"
    "<b>ပို့ခြင်း</b>\n"
    "• /fwdnow [dry] [n] — ယခု ချက်ချင်း ပို့ (dry = မပို့ဘဲ စမ်း)\n"
    "• /fwdauto on|off — နေ့စဉ် auto ဖွင့်/ပိတ်\n"
    "• /fwdset &lt;n&gt; — တစ်ရက် post အရေအတွက်\n"
    "• /fwdsettime &lt;HH:MM&gt; — နေ့စဉ် အချိန်\n"
    "• /fwdtarget &lt;@bot&gt; — ပို့မယ့် bot\n"
    "• /fwdlog — နောက်ဆုံး run တွေ\n\n"
    "<b>Login</b>\n"
    "• /fwdqr — QR scan နဲ့ user session ထုတ်\n"
    "• /fwdlogin &lt;+95...&gt; → /fwdcode &lt;code&gt;\n"
    "• /fwdpass &lt;2FA&gt;\n"
)


@router.message(Command("fwd", "fwdhelp"))
async def cmd_fwd(message: Message):
    if not _is_admin(message.from_user):
        return
    await message.answer(HELP)
    await message.answer(await _status_text())


@router.message(Command("fwdlast", "fwdsent"))
async def cmd_last(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    scan = 2000
    if len(arg) > 1 and arg[1].strip().isdigit():
        scan = max(200, min(int(arg[1].strip()), 20000))
    await message.answer("🔎 နောက်ဆုံး ပို့ခဲ့တဲ့ post တွေ ရှာနေပါပြီ… (ခဏစောင့်ပါ)")
    asyncio.create_task(_run_last(message, scan))


async def _run_last(message, scan):
    try:
        res = await asyncio.wait_for(fwd_job.last_links(scan), timeout=900)
    except Exception as exc:
        await message.answer("❌ မရှာနိုင်ပါ: " + _err_text(exc))
        return
    rows = res.get("rows") or []
    target = _esc(res.get("target"))
    if not rows:
        await message.answer(
            f"📭 <code>{target}</code> ဆီမှာ forward လုပ်ထားတဲ့ post မတွေ့ပါ။\n"
            "ပိုဟိုးအထိ စစ်ချင်ရင် <code>/fwdlast 10000</code> စမ်းပါ။")
        return
    header = (f"🔗 <b>{target}</b> ဆီ နောက်ဆုံးပို့ခဲ့တဲ့ post များ\n"
              f"စစ်ခဲ့: {res.get('scanned')} post • ချန်နယ်: {len(rows)} ခု\n"
              "(အသစ်ဆုံးကနေ အဟောင်းဆီ အစဉ်လိုက်)")
    blocks = []
    for i, row in enumerate(rows, 1):
        title = _esc(fwd_job._short(row.get("title"), 45))
        user = f" (@{_esc(row['username'])})" if row.get("username") else ""
        lines = [f"<b>{i}. {title}</b>{user}"]
        when = ""
        if row.get("date"):
            when = datetime.fromtimestamp(
                row["date"], fwd_job.MMT).strftime("%Y-%m-%d %H:%M")
        meta = " • ".join(x for x in [when, f"msg {row.get('mid')}"] if x)
        if meta:
            lines.append(f"   🕒 {meta}")
        if row.get("link"):
            lines.append(f"   🔗 {row['link']}")
        if row.get("text"):
            lines.append(f"   <i>{_esc(row['text'])}</i>")
        blocks.append("\n".join(lines))

    chunks = []
    cur = header
    for block in blocks:
        if len(cur) + len(block) + 2 > 3400:
            chunks.append(cur)
            cur = block
        else:
            cur = cur + "\n\n" + block
    chunks.append(cur)
    for chunk in chunks:
        try:
            await message.answer(chunk, disable_web_page_preview=True)
        except Exception:
            log.warning("could not send link chunk", exc_info=True)


@router.message(Command("fwdstatus"))
async def cmd_status(message: Message):
    if not _is_admin(message.from_user):
        return
    await message.answer(await _status_text())


@router.message(Command("fwdsrc", "fwdsources"))
async def cmd_sources(message: Message):
    if not _is_admin(message.from_user):
        return
    text, kb = await _render_sources(probe=True)
    await message.answer(text, reply_markup=kb)


@router.message(Command("fwdinit"))
async def cmd_init(message: Message):
    if not _is_admin(message.from_user):
        return
    await message.answer("🔄 Bot DM ထဲက forward တွေ ရှာနေပါပြီ… (ခဏစောင့်ပါ)")
    asyncio.create_task(_run_init(message))


async def _run_init(message):
    try:
        res = await asyncio.wait_for(fwd_job.init_from_dm(), timeout=600)
    except Exception as exc:
        await message.answer("❌ မအောင်မြင်ပါ: " + _err_text(exc))
        return
    if not res.get("ok"):
        await message.answer("⚠️ " + res.get("reason", "မတွေ့ပါ"))
        return
    lines = [
        "✅ <b>ချန်နယ် ရှာပြီးပါပြီ</b>",
        f"စစ်ခဲ့တဲ့ DM post: {res.get('scanned')} • ချန်နယ်: {res.get('found')}",
        "",
    ]
    for i, src in enumerate(res.get("sources") or [], 1):
        badge = _badge(src)
        lines.append(
            f"{badge} {i}. {_esc(_src_title(src))} — next {int(src.get('cursor') or 0) + 1}")
        if src.get("ai"):
            ev = src.get("ai_evidence") or ""
            lines.append(
                f"     🤖 AI movie ချန်နယ်လို့ ထင်ပါတယ် "
                f"({src.get('ai_hits', 0)}/{src.get('ai_total', 0)} post)")
            if ev:
                lines.append(f"     <i>{_esc(ev)}</i>")
    lines.append("")
    lines.append("🤖 တွေ့တဲ့ ချန်နယ်ကို ပိတ်ထားပါတယ်။ /fwdsrc မှာ ခလုတ်နဲ့ ပြင်နိုင်ပါတယ်။")
    await message.answer("\n".join(lines))


@router.message(Command("fwdaudit"))
async def cmd_audit(message: Message):
    if not _is_admin(message.from_user):
        return
    await message.answer("🔎 ချန်နယ်တွေ AI movie ဟုတ်မဟုတ် စစ်နေပါပြီ…")
    asyncio.create_task(_run_audit(message))


async def _run_audit(message):
    try:
        res = await asyncio.wait_for(fwd_job.audit_sources(), timeout=600)
    except Exception as exc:
        await message.answer("❌ မစစ်နိုင်ပါ: " + _err_text(exc))
        return
    if not res.get("ok"):
        await message.answer("⚠️ " + res.get("reason", "Source မရှိပါ"))
        return
    lines = ["🔎 <b>AI movie စစ်ဆေးမှု</b>", ""]
    for i, src in enumerate(res.get("sources") or [], 1):
        badge = _badge(src)
        line = f"{badge} {i}. {_esc(_src_title(src))}"
        if src.get("ai"):
            line += (f"\n     🤖 AI ({src.get('ai_hits', 0)}/"
                     f"{src.get('ai_total', 0)} post)")
            if src.get("ai_evidence"):
                line += f"\n     <i>{_esc(src['ai_evidence'])}</i>"
            if not src.get("enabled", True):
                line += "\n     → ပိတ်ထားပါတယ်"
        elif src.get("audit_error"):
            line += f"\n     ⚠️ {_esc(src['audit_error'])}"
        else:
            line += "\n     ✅ AI မတွေ့ပါ"
        lines.append(line)
    await message.answer("\n".join(lines))


@router.message(Command("fwdadd"))
async def cmd_add(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    parts = arg[1].split() if len(arg) > 1 else []
    include_all = any(p.lower() in ("all", "backlog", "yes") for p in parts)
    ref = next((p for p in parts
                if p.lower() not in ("all", "backlog", "yes")), "")

    # Forward a channel post to @wznmovbot and reply with /fwdadd to set the
    # cursor to that post (so the forwarder continues after it).
    if not ref:
        origin = getattr(message, "forward_origin", None)
        if isinstance(origin, (MessageOriginChannel, MessageOriginChat)):
            chat = origin.chat
            username = getattr(chat, "username", None)
            ref = f"https://t.me/{username}/{origin.message_id}" if username else str(chat.id)
            include_all = False
            # make add_source treat it as a post ref by embedding the id
            if not username:
                # build a t.me/c/ link from numeric id
                cid = str(chat.id)
                cid = cid[4:] if cid.startswith("-100") else cid.lstrip("-")
                ref = f"https://t.me/c/{cid}/{origin.message_id}"

    if not ref:
        await message.answer(
            "📌 <code>/fwdadd &lt;channel link | @username | -100...&gt;</code>\n"
            "အသစ်ဆုံး post ကနေ စပို့မယ်။\n"
            "📌 <code>/fwdadd &lt;post link&gt;</code> — အဲ့ post နောက်ကနေ စပို့မယ်\n"
            "   ဥပမာ <code>/fwdadd https://t.me/c/123/456</code>\n"
            "📌 ချန်နယ်က post တစ်ခုကို ဒီဘော့ဆီကို <b>forward</b> လုပ်ပြီး "
            "အဲ့ message ကို reply ပြန်ပြီး <code>/fwdadd</code> လို့ ပို့ရင်လည်း "
            "အဲ့ post နောက်ကနေ စပို့မယ်။\n"
            "<code>/fwdadd &lt;link&gt; all</code> — အစကနေ အကုန် ပို့မယ်")
        return
    try:
        res = await asyncio.wait_for(
            fwd_job.add_source(ref, include_backlog=include_all), timeout=120)
    except Exception as exc:
        await message.answer("❌ ထည့်မရပါ: " + _err_text(exc))
        return
    info = res.get("ai") or {}
    extra = ""
    if info.get("ai"):
        extra = ("\n🤖 AI movie ချန်နယ်လို့ ထင်ပါတယ် — ပိတ်ထားပါတယ် "
                 "(/fwdon နဲ့ ဖွင့်နိုင်တယ်)")
    cursor = int(res.get("cursor") or 0)
    where = f"post {cursor} နောက်ကနေ စပို့မယ်" if res.get("from_post") else f"next: {cursor + 1}"
    await message.answer(
        "✅ ထည့်ပြီးပါပြီ\n"
        f"• {_esc(res.get('title'))}"
        + (f" (@{_esc(res.get('username'))})" if res.get("username") else "")
        + f"\n• {where}{extra}")


@router.message(Command("fwddel"))
async def cmd_del(message: Message):
    if not _is_admin(message.from_user):
        return
    nums = _parse_nums(message)
    if not nums:
        await message.answer("📌 <code>/fwddel &lt;နံပါတ်&gt;</code>")
        return
    state = await fwd_job.store().get_state()
    sources = list(state.get("sources") or [])
    removed = []
    for n in sorted(set(nums), reverse=True):
        if 1 <= n <= len(sources):
            removed.append(sources.pop(n - 1).get("title"))
    await fwd_job.store().save_sources(sources)
    await message.answer("🗑 ဖျက်ပြီး: " + (", ".join(_esc(r) for r in removed) or "—"))


@router.message(Command("fwdon", "fwdoff"))
async def cmd_toggle(message: Message):
    if not _is_admin(message.from_user):
        return
    want = (message.text or "").split()[0].lstrip("/").split("@")[0].lower()
    on = want == "fwdon"
    nums = _parse_nums(message)
    if not nums:
        await message.answer(
            f"📌 <code>/{want} &lt;နံပါတ်&gt;</code> (ဥပမာ <code>/{want} 1,3</code>)")
        return
    state = await fwd_job.store().get_state()
    sources = list(state.get("sources") or [])
    changed = 0
    for n in set(nums):
        if 1 <= n <= len(sources):
            sources[n - 1]["enabled"] = on
            sources[n - 1]["manual"] = True
            changed += 1
    await fwd_job.store().save_sources(sources)
    await message.answer(
        f"{'✅ ဖွင့်' if on else '⛔ ပိတ်'} ပြီး: {changed} ချန်နယ်")


def _parse_nums(message):
    text = (message.text or "").split(maxsplit=1)
    if len(text) < 2:
        return []
    nums = []
    for token in text[1].replace(",", " ").split():
        try:
            nums.append(int(token))
        except ValueError:
            continue
    return nums


@router.message(Command("fwdnow"))
async def cmd_now(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    tokens = arg[1].split() if len(arg) > 1 else []
    dry = any(t.lower() in ("dry", "test", "dryrun") for t in tokens)
    per_day = None
    for t in tokens:
        if t.isdigit():
            per_day = int(t)
    if fwd_job.RUN_LOCK.locked():
        await message.answer("⏳ အခုလည်း ပို့နေတုန်းပါ — ပြီးမှ ထပ်စမ်းပါ")
        return
    await message.answer(
        ("🧪 Dry-run" if dry else "🚀 စတင် ပို့နေပါပြီ")
        + f" — {per_day or 'default'} post (ပြီးရင် report ပို့မယ်)")
    asyncio.create_task(_run_now(per_day, dry))


async def _run_now(per_day, dry):
    try:
        summary = await fwd_job.run(per_day=per_day, dry_run=dry, note="manual")
    except Exception as exc:
        summary = {"ok": False, "dry": dry, "sent": 0, "sources": [],
                   "error": _err_text(exc), "target": ""}
        log.exception("manual forward failed")
    await fwd_job.notify(_bot, fwd_job.format_report(summary))


@router.message(Command("fwdauto"))
async def cmd_auto(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    value = arg[1].strip().lower() if len(arg) > 1 else ""
    if value not in ("on", "off"):
        await message.answer("📌 `/fwdauto on` သို့ `/fwdauto off`")
        return
    await fwd_job.store().patch({"enabled": value == "on"})
    await message.answer(f"✅ နေ့စဉ် auto: {value.upper()}")


@router.message(Command("fwdset"))
async def cmd_set(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    if len(arg) < 2 or not arg[1].strip().isdigit():
        await message.answer("📌 `/fwdset 100`")
        return
    n = max(1, min(int(arg[1].strip()), 500))
    await fwd_job.store().patch({"per_day": n})
    await message.answer(f"✅ တစ်ရက် {n} post")


@router.message(Command("fwdsettime"))
async def cmd_settime(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    value = arg[1].strip() if len(arg) > 1 else ""
    if not (len(value) == 5 and value[2] == ":" and
            value[:2].isdigit() and value[3:].isdigit()):
        await message.answer("📌 `/fwdsettime 13:00` (MMT)")
        return
    await fwd_job.store().patch({"daily_at": value})
    await message.answer(f"✅ နေ့စဉ် {value} MMT")


@router.message(Command("fwdtarget"))
async def cmd_target(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    value = arg[1].strip() if len(arg) > 1 else ""
    if not value:
        await message.answer("📌 `/fwdtarget @SomeBot`")
        return
    await fwd_job.store().patch({"target": value})
    await message.answer(f"✅ Target: {_esc(value)}")


@router.message(Command("fwdlog"))
async def cmd_log(message: Message):
    if not _is_admin(message.from_user):
        return
    docs = await fwd_job.store().logs(5)
    if not docs:
        await message.answer("📭 မှတ်တမ်း မရှိသေးပါ")
        return
    from datetime import datetime

    lines = ["🗂 <b>နောက်ဆုံး run များ</b>", ""]
    for doc in docs:
        ts = datetime.fromtimestamp(doc.get("ts") or 0, fwd_job.MMT)
        head = ("🧪 " if doc.get("dry") else "") + ts.strftime("%m-%d %H:%M")
        lines.append(f"<b>{head}</b> — {doc.get('sent', 0)} post"
                     f"{' (dry)' if doc.get('dry') else ''}")
        for res in (doc.get("sources") or [])[:6]:
            if res.get("sent"):
                lines.append(f"   • {_esc(fwd_job._short(res.get('title'), 30))}"
                             f" {res['sent']}")
    await message.answer("\n".join(lines))


# ---------------------------------------------------------------------------
# session login
# ---------------------------------------------------------------------------

@router.message(Command("fwdqr"))
async def cmd_qr(message: Message):
    if not _is_admin(message.from_user):
        return
    uid = message.from_user.id
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import qrcode

        api_id, api_hash = fwd_job._credentials()
        client = TelegramClient(StringSession(), api_id, api_hash)
        await client.connect()
        qr = await client.qr_login()
        buf = io.BytesIO()
        qrcode.make(qr.url).save(buf, format="PNG")
        data = buf.getvalue()
    except Exception as exc:
        await message.answer("❌ QR login စတင်မရပါ: " + type(exc).__name__)
        return

    old = fwd_job._pending_logins.pop(uid, None)
    if old:
        try:
            await old["client"].disconnect()
        except Exception:
            pass
    sent = await message.answer_photo(
        BufferedInputFile(data, filename="qr.png"),
        caption=_qr_caption(),
    )
    fwd_job._pending_logins[uid] = {
        "client": client, "qr": qr, "msg": sent, "tries": 0,
        "task": asyncio.create_task(_qr_wait(uid, message.chat.id)),
    }


def _qr_caption() -> str:
    return ("📱 Telegram → Settings → Devices → Link Desktop Device / Scan QR\n"
            "QR က ၂၀ စက္ကန့်တစ်ခါ အလိုလို အသစ်ဖြစ်နေပါမယ်၊ ဒီစာသားအောက်က "
            "ပုံကို scan ပါ။\nScan ပြီးရင် session အလိုလျောက် သိမ်းပေးမယ်။")


async def _push_qr(state, chat_id):
    import qrcode

    buf = io.BytesIO()
    qrcode.make(state["qr"].url).save(buf, format="PNG")
    data = BufferedInputFile(buf.getvalue(), filename="qr.png")
    if state.get("msg"):
        try:
            from aiogram.types import InputMediaPhoto

            await state["msg"].edit_media(
                InputMediaPhoto(media=data, caption=_qr_caption()))
            return
        except Exception:
            log.info("qr edit failed", exc_info=True)
    state["msg"] = await _bot.send_photo(chat_id, data, caption=_qr_caption())


async def _qr_wait(uid, chat_id):
    state = fwd_job._pending_logins.get(uid)
    if not state:
        return
    qr = state["qr"]
    while True:
        try:
            await qr.wait(timeout=20)
            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            name = type(exc).__name__
            if name == "SessionPasswordNeededError":
                await _bot.send_message(
                    chat_id, "🔐 2FA password လိုပါတယ် — <code>/fwdpass &lt;password&gt;</code> ပို့ပါ")
                return
            if name not in ("TimeoutError", "Timeout", "asyncio.TimeoutError"):
                await _bot.send_message(
                    chat_id, f"⚠️ QR login မပြီးပါ: {name} — `/fwdqr` ပြန်စမ်းပါ")
                await _cleanup(uid)
                return
            state["tries"] = int(state.get("tries") or 0) + 1
            if state["tries"] > 25:
                await _bot.send_message(
                    chat_id, "⌛ QR login အချိန်ကုန်ပါပြီ — `/fwdqr` ပြန်စမ်းပါ")
                await _cleanup(uid)
                return
            try:
                await qr.recreate()
                await _push_qr(state, chat_id)
            except Exception:
                log.info("qr refresh failed", exc_info=True)
                await asyncio.sleep(3)
            continue
    await _save_session(uid, chat_id)


async def _save_session(uid, chat_id):
    state = fwd_job._pending_logins.get(uid)
    if not state:
        return
    client = state["client"]
    try:
        me = await client.get_me()
        session = client.session.save()
        await fwd_job.store().save_session(session)
        name = " ".join(x for x in [getattr(me, "first_name", ""),
                                    getattr(me, "last_name", "")] if x)
        await _bot.send_message(
            chat_id,
            f"✅ Session သိမ်းပြီးပါပြီ — {_esc(name)} "
            f"(id {getattr(me, 'id', 0)})\nအခု `/fwdsrc` နဲ့ ချန်နယ်တွေ စစ်နိုင်ပါပြီ။")
    except Exception as exc:
        await _bot.send_message(chat_id, "⚠️ Session မသိမ်းနိုင်ပါ: "
                                + type(exc).__name__)
    finally:
        await _cleanup(uid)


async def _cleanup(uid):
    state = fwd_job._pending_logins.pop(uid, None)
    if not state:
        return
    try:
        await state["client"].disconnect()
    except Exception:
        pass


@router.message(Command("fwdlogin"))
async def cmd_login(message: Message):
    if not _is_admin(message.from_user):
        return
    arg = (message.text or "").split(maxsplit=1)
    phone = arg[1].strip() if len(arg) > 1 else ""
    if not phone:
        await message.answer("📌 `/fwdlogin +95xxxxxxxxx`")
        return
    uid = message.from_user.id
    try:
        api_id, api_hash = fwd_job._credentials()
        from telethon import TelegramClient
        from telethon.sessions import StringSession

        client = TelegramClient(StringSession(), api_id, api_hash)
        await client.connect()
        sent = await client.send_code_request(phone)
    except Exception as exc:
        await message.answer("❌ Login စတင်မရပါ: " + type(exc).__name__)
        return
    await _cleanup(uid)
    fwd_job._pending_logins[uid] = {
        "client": client, "phone": phone,
        "hash": sent.phone_code_hash, "task": None,
    }
    await message.answer("✅ Code ပို့ပြီးပါပြီ။ Telegram app / SMS ထဲက code ကို "
                         "<code>/fwdcode 12345</code> နဲ့ ပြန်ပို့ပါ။")


@router.message(Command("fwdcode"))
async def cmd_code(message: Message):
    if not _is_admin(message.from_user):
        return
    uid = message.from_user.id
    state = fwd_job._pending_logins.get(uid)
    if not state or "hash" not in state:
        await message.answer("⚠️ အရင် `/fwdlogin <phone>` လုပ်ပါ")
        return
    arg = (message.text or "").split(maxsplit=1)
    code = arg[1].strip() if len(arg) > 1 else ""
    if not code:
        await message.answer("📌 `/fwdcode 12345`")
        return
    try:
        await message.delete()
    except Exception:
        pass
    try:
        await state["client"].sign_in(
            state["phone"], code, phone_code_hash=state["hash"])
    except Exception as exc:
        if type(exc).__name__ == "SessionPasswordNeededError":
            await message.answer("🔐 2FA password လိုပါတယ် — <code>/fwdpass &lt;password&gt;</code>")
        else:
            await message.answer("⚠️ Code မအောင်မြင်ပါ: " + type(exc).__name__)
        return
    await _save_session(uid, message.chat.id)


@router.message(Command("fwdpass"))
async def cmd_pass(message: Message):
    if not _is_admin(message.from_user):
        return
    uid = message.from_user.id
    state = fwd_job._pending_logins.get(uid)
    if not state:
        await message.answer("⚠️ အရင် `/fwdqr` သို့ `/fwdlogin` လုပ်ပါ")
        return
    arg = (message.text or "").split(maxsplit=1)
    password = arg[1].strip() if len(arg) > 1 else ""
    if not password:
        await message.answer("📌 <code>/fwdpass &lt;password&gt;</code>")
        return
    try:
        await message.delete()
    except Exception:
        pass
    try:
        await state["client"].sign_in(password=password)
    except Exception as exc:
        await message.answer("⚠️ Password မအောင်မြင်ပါ: " + type(exc).__name__)
        return
    await _save_session(uid, message.chat.id)


# ---------------------------------------------------------------------------
# inline buttons
# ---------------------------------------------------------------------------

@router.callback_query(F.data.startswith("fwdt:"))
async def cb_toggle(cb: CallbackQuery):
    if not _is_admin(cb.from_user):
        await cb.answer("Admin ပဲ ရပါတယ်", show_alert=True)
        return
    key = cb.data.split(":", 1)[1]
    state = await fwd_job.store().get_state()
    sources = list(state.get("sources") or [])
    target = None
    for src in sources:
        if src.get("key") == key:
            src["enabled"] = not src.get("enabled", True)
            src["manual"] = True
            target = src
            break
    if not target:
        await cb.answer("မတွေ့ပါ", show_alert=True)
        return
    await fwd_job.store().save_sources(sources)
    text, kb = await _render_sources(probe=False)
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        pass
    await cb.answer("✅ ဖွင့်ပြီး" if target.get("enabled") else "⛔ ပိတ်ပြီး")


@router.callback_query(F.data == "fwda:status")
async def cb_status(cb: CallbackQuery):
    if not _is_admin(cb.from_user):
        await cb.answer("Admin ပဲ ရပါတယ်", show_alert=True)
        return
    await cb.answer()
    await cb.message.answer(await _status_text())


@router.callback_query(F.data == "fwda:run")
async def cb_audit(cb: CallbackQuery):
    if not _is_admin(cb.from_user):
        await cb.answer("Admin ပဲ ရပါတယ်", show_alert=True)
        return
    await cb.answer("စစ်နေပါပြီ…")
    asyncio.create_task(_run_audit(cb.message))
