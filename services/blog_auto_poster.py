import asyncio
import json
import logging
import os
import random
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape as html_escape, unescape as html_unescape

import aiohttp
import feedparser
from aiogram import Bot
from aiogram.types import FSInputFile
from bs4 import BeautifulSoup

from services.blog_state import BlogState, MYANMAR_TZ

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
MAX_TG_SIZE = int(os.getenv("MAX_TG_SIZE_MB", "50")) * 1024 * 1024
BLOGGER_PAGE = 500
AUDIO_EXTS = (".mp3", ".m4a", ".flac", ".ogg", ".wav")
DAILY_LIMIT = int(os.getenv("BLOG_DAILY_LIMIT", "10"))
# A post that keeps failing (dead link, blocked host, oversized file, ...)
# must not block the newest posts forever.  After this many consecutive
# failures the post is marked as seen and skipped.
MAX_ATTEMPTS = int(os.getenv("BLOG_MAX_ATTEMPTS", "5"))


def _norm_text(value) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def _song_key(album, song) -> str:
    """Stable key so a song from an album is never posted twice."""
    return _norm_text(album) + "|" + _norm_text(song)


def _song_key_from_caption(caption) -> str | None:
    lines = (caption or "").splitlines()
    if not lines:
        return None
    song = None
    for ln in lines:
        if ln.startswith("\U0001f3b5 "):
            song = ln[2:].strip()
            break
    if not song:
        return None
    return _song_key(lines[0], song)

# ⬇️⬇️⬇️ NEW: Proxy configuration
PROXY_LIST_URL = "https://cdn.jsdelivr.net/gh/proxyscrape/free-proxy-list@main/proxies/all/data.json"
# သင့်ကိုယ်ပိုင် proxy ရှိရင် ဒီမှာ ထည့်ပါ (ဥပမာ - "http://user:pass@host:port")
CUSTOM_PROXY = os.getenv("BLOG_PROXY_URL", "").strip()
PROXY_TIMEOUT = 10
# ⬆️⬆️⬆️ NEW


def _safe_decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")


# ⬇️⬇️⬇️ NEW: Proxy helpers
async def fetch_proxy_list(session: aiohttp.ClientSession) -> list[dict]:
    """Download a fresh list of free proxies."""
    try:
        async with session.get(
            PROXY_LIST_URL,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            data = await r.json(content_type=None)
        proxies = data.get("proxies", data) if isinstance(data, dict) else data
        if isinstance(proxies, list):
            log.info("Loaded %d free proxies", len(proxies))
            return proxies
    except Exception as e:
        log.warning("Failed to fetch proxy list: %s", e)
    return []


async def test_proxy(proxy: dict, target_url: str = "https://www.mediafire.com") -> bool:
    """Quickly test if a proxy works by hitting MediaFire."""
    proxy_url = proxy.get("proxy") or f"{proxy['protocol']}://{proxy['ip']}:{proxy['port']}"
    try:
        connector = aiohttp.TCPConnector(ssl=False)
        async with aiohttp.ClientSession(connector=connector) as session:
            async with session.get(
                target_url,
                proxy=proxy_url,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=PROXY_TIMEOUT),
                allow_redirects=True,
            ) as r:
                return r.status == 200
    except Exception:
        return False


async def find_working_proxy() -> str | None:
    """Try free proxies until one works. Returns proxy URL or None."""
    if CUSTOM_PROXY:
        log.info("Using custom proxy from env: %s", CUSTOM_PROXY.split("@")[-1])
        return CUSTOM_PROXY

    async with aiohttp.ClientSession() as session:
        proxies = await fetch_proxy_list(session)

    if not proxies:
        log.warning("No free proxies available")
        return None

    random.shuffle(proxies)
    # Try max 20 proxies
    for i, proxy in enumerate(proxies[:20], 1):
        proxy_url = proxy.get("proxy") or f"{proxy['protocol']}://{proxy['ip']}:{proxy['port']}"
        log.info("Testing proxy %d/20: %s", i, proxy_url.split("@")[-1])
        if await test_proxy(proxy):
            log.info("  ✓ working proxy found: %s", proxy_url.split("@")[-1])
            return proxy_url
        await asyncio.sleep(1)

    log.warning("No working proxy found after trying 20")
    return None
# ⬆️⬆️⬆️ NEW


class BlogAutoPoster:
    def __init__(self, bot: Bot, channel_id, rss_url: str, admin_ids=None):
        self.bot = bot
        self.channel_id = channel_id
        self.rss_url = rss_url.split("&start-index")[0].split("&max-results")[0]
        self.state = BlogState()
        self._seen: set[str] = set()
        self._lock = asyncio.Lock()
        self._running = False
        self._proxy_url: str | None = None
        # Reason why the current entry can never succeed (set by _handle_entry
        # / _send_single when the failure is permanent rather than transient).
        self._permanent_skip: str | None = None
        self.admin_ids = [int(x) for x in (admin_ids or [])]
        if not self.admin_ids:
            self.admin_ids = [int(x.strip()) for x in
                              os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

    async def _notify(self, text: str) -> None:
        """Plain-text DM to every admin (no formatting/link preview markup)."""
        if not self.admin_ids:
            return
        for admin_id in self.admin_ids:
            try:
                await self.bot.send_message(chat_id=admin_id, text=text[:3900])
            except Exception as e:
                log.warning("  DM to admin failed: %s %s",
                            admin_id, type(e).__name__)

    def _channel_link(self, message_id) -> str:
        if not message_id:
            return ""
        cid = str(self.channel_id)
        short = cid[4:] if cid.startswith("-100") else cid
        return f"https://t.me/c/{short}/{message_id}"

    @property
    def is_running(self) -> bool:
        return self._running

    async def load_seen(self):
        self._seen = await self.state.load_all()
        log.info("Loaded %d seen posts", len(self._seen))

    async def reload_seen(self):
        self._seen = await self.state.load_all()
        log.info("Reloaded %d seen posts", len(self._seen))

    async def get_status(self) -> dict:
        return {
            "today_count": await self.state.get_daily_count(),
            "seen_count": await self.state.seen_count(),
            "daily_limit": DAILY_LIMIT,
            "running": self._running,
            "proxy": self._proxy_url.split("@")[-1] if self._proxy_url else None,
        }

    # ---------- batch processing ----------
    async def process_batch(self, count: int = 10) -> dict:
        async with self._lock:
            if self._running:
                return {"ok": False, "reason": "already_running"}
            self._running = True
            try:
                return await self._process_batch_inner(count)
            finally:
                self._running = False

    async def _process_batch_inner(self, count: int) -> dict:
        used = await self.state.get_daily_count()
        if used >= DAILY_LIMIT:
            return {
                "ok": False,
                "reason": "daily_limit",
                "used": used,
                "limit": DAILY_LIMIT,
            }

        # Direct connections to MediaFire work from Render.  Scanning free
        # proxy lists used to cost minutes per track (dead proxies, 60s
        # timeouts) and made a single album take hours.  Proxy is now opt-in
        # (BLOG_USE_PROXY=1 or BLOG_PROXY_URL set).
        use_proxy = os.getenv("BLOG_USE_PROXY", "0").strip().lower() not in (
            "", "0", "false", "no", "off",
        )
        if use_proxy or CUSTOM_PROXY:
            log.info("Searching for a working proxy...")
            self._proxy_url = await find_working_proxy()
            if not self._proxy_url:
                log.warning("No proxy available — using direct connections")
            else:
                log.info("Batch will use proxy: %s",
                         self._proxy_url.split("@")[-1])
        else:
            self._proxy_url = None
            log.info("Direct mode (no proxy scan)")

        remaining = DAILY_LIMIT - used
        batch_size = min(count, remaining)

        entries = await self._fetch_all_entries()
        # Newest first: fresh posts reach the channel right away instead of
        # waiting behind a multi-month backlog of old entries.
        unprocessed = [
            e for e in entries
            if e.get("link") and e["link"] not in self._seen
        ][:batch_size]

        if not unprocessed:
            return {
                "ok": True,
                "processed": 0,
                "failed": 0,
                "reason": "nothing_new",
                "used": used,
            }

        log.info(
            "Processing batch: %d/%d posts (daily: %d/%d)",
            len(unprocessed), batch_size, used, DAILY_LIMIT,
        )

        processed = failed = 0
        # ⬇️⬇️⬇️ NEW: pass proxy to session
        connector = aiohttp.TCPConnector(ssl=False) if self._proxy_url else None
        async with aiohttp.ClientSession(connector=connector) as session:
            for i, entry in enumerate(unprocessed, 1):
                title = entry.get("title", "?")
                log.info("[%d/%d] %s", i, len(unprocessed), title)

                try:
                    self._permanent_skip = None
                    ok = await self._handle_entry(session, entry)
                    if ok:
                        self._seen.add(entry["link"])
                        await self.state.mark(entry["link"])
                        await self.state.clear_failure(entry["link"])
                        await self.state.increment_daily()
                        processed += 1
                        log.info("  ✓ entry posted successfully")
                    else:
                        failed += 1
                        reason = self._permanent_skip or "transient error"
                        if self._permanent_skip:
                            attempts = MAX_ATTEMPTS
                        else:
                            attempts = await self.state.add_failure(
                                entry["link"], reason,
                            )
                        if attempts >= MAX_ATTEMPTS:
                            # Never let one broken post block the queue.
                            self._seen.add(entry["link"])
                            await self.state.mark(entry["link"])
                            await self.state.clear_failure(entry["link"])
                            log.warning(
                                "  ✗ entry skipped after %d attempt(s): %s",
                                attempts, reason,
                            )
                        else:
                            log.warning(
                                "  ✗ entry failed (%d/%d, will retry): %s",
                                attempts, MAX_ATTEMPTS, reason,
                            )
                except Exception as e:
                    log.exception("entry exception: %s", entry.get("link"))
                    failed += 1
                    attempts = await self.state.add_failure(
                        entry["link"], type(e).__name__,
                    )
                    if attempts >= MAX_ATTEMPTS:
                        self._seen.add(entry["link"])
                        await self.state.mark(entry["link"])
                        await self.state.clear_failure(entry["link"])
                        log.warning(
                            "  ✗ entry skipped after %d attempt(s): %s",
                            attempts, type(e).__name__,
                        )

                await asyncio.sleep(5)
        # ⬆️⬆️⬆️ NEW

        return {
            "ok": True,
            "processed": processed,
            "failed": failed,
            "used": await self.state.get_daily_count(),
            "limit": DAILY_LIMIT,
        }

    # ---------- fetch entries ----------
    async def _fetch_all_entries(self) -> list:
        all_entries = []
        start = 1
        while True:
            url = f"{self.rss_url}&max-results={BLOGGER_PAGE}&start-index={start}"
            feed = await asyncio.to_thread(feedparser.parse, url)
            if not feed.entries:
                break
            all_entries.extend(feed.entries)
            if len(feed.entries) < BLOGGER_PAGE:
                break
            start += BLOGGER_PAGE
            await asyncio.sleep(2)
        return all_entries

    # ---------- dispatch ----------
    async def _handle_entry(self, session, entry) -> bool:
        title = entry.get("title", "Untitled")
        source_link = entry.get("link", "")

        summary = entry.get("summary", "") or ""
        if not summary and entry.get("content"):
            summary = entry["content"][0].get("value", "")

        click_url = self._extract_download_link(summary)

        if not click_url and source_link:
            log.info("  no link in summary, fetching post page...")
            try:
                async with session.get(
                    source_link,
                    headers={"User-Agent": USER_AGENT},
                    timeout=30,
                ) as r:
                    if r.status == 200:
                        raw = await r.read()
                        html = _safe_decode(raw)
                        soup = BeautifulSoup(html, "html.parser")
                        body = soup.find("div", class_="post-body") or soup
                        click_url = self._extract_download_link(str(body))
            except Exception as e:
                log.warning("  post fetch failed: %s", e)

        if not click_url:
            log.info("  -> no download link found")
            self._permanent_skip = "no download link"
            return False

        cover_url = self._extract_cover(entry, summary)

        if "mediafire.com/folder/" in click_url:
            return await self._handle_mediafire_folder(
                session, title, click_url, cover_url, source_link
            )
        elif "mediafire.com/file/" in click_url:
            m = re.search(r'/file/([a-zA-Z0-9]+)', click_url)
            if m:
                key = _song_key(title, title)
                if await self.state.has_song(key):
                    log.info("  -> already posted, skip: %s", title)
                    return True
                direct = await self._resolve_mediafire_file(session, m.group(1))
                if direct:
                    ok = await self._send_single(
                        session, title, direct, cover_url, None, source_link
                    )
                    date_str = datetime.now(MYANMAR_TZ).strftime("%Y-%m-%d %H:%M")
                    if ok:
                        await self.state.mark_song(key)
                        lines = [f"✅ Song posted {date_str}", f"Song: {title}"]
                        if source_link:
                            lines.append(f"Source: {source_link}")
                        await self._notify("\n".join(lines))
                    else:
                        lines = [f"❌ Failed song {date_str}", f"Song: {title}"]
                        if source_link:
                            lines.append(f"Source: {source_link}")
                        await self._notify("\n".join(lines))
                    return ok
        else:
            log.info("  -> unsupported host: %s", click_url)
            self._permanent_skip = "unsupported host"
        return False

    # ---------- HTML helpers ----------
    @staticmethod
    def _extract_download_link(html: str) -> str | None:
        for host in ("mediafire.com", "pcloud.link", "u.pcloud.link"):
            m = re.search(
                rf'href="([^"]*{re.escape(host)}[^"]*)"',
                html, re.IGNORECASE,
            )
            if m:
                return m.group(1).replace("&amp;", "&")
        m = re.search(
            r'<a[^>]+href="([^"]+)"[^>]*>\s*(?:<[^>]+>)*\s*Click\s*Here',
            html, re.IGNORECASE,
        )
        if m:
            return m.group(1).replace("&amp;", "&")
        return None

    @staticmethod
    def _upgrade_blogger_cover(url):
        # Blogger's media:thumbnail is just a 72x72 square.  The <img> in the
        # post is sized (e.g. /w400-h370/), so request a sharp 1200px version.
        if "blogger.googleusercontent.com" not in url:
            return url
        url = re.sub(r"/s\d+-w\d+-h\d+-c(?=/|$)", "/w1200", url)
        url = re.sub(r"/w\d+-h\d+(?=/|$)", "/w1200", url)
        url = re.sub(r"/w\d+(?=/|$)", "/w1200", url)
        return url

    @staticmethod
    def _extract_cover(entry, html):
        # Prefer the real cover image embedded in the blog post itself.
        # The feed's auto-generated thumbnail is tiny and looks terrible.
        for tag in re.finditer(r"<img\b([^>]*)>", html or "", re.I):
            attrs = tag.group(1)
            src = re.search(r'\bsrc=["\']([^"\']+)["\']', attrs, re.I)
            if not src:
                continue
            width = re.search(r'data-original-width=["\'](\d+)["\']',
                              attrs, re.I)
            if width and int(width.group(1)) < 250:
                continue  # skip tiny icons / decorative images
            url = html_unescape(src.group(1)).replace("&amp;", "&")
            return BlogAutoPoster._upgrade_blogger_cover(url)

        for k in ("media_content", "media_thumbnail"):
            for it in (entry.get(k) or []):
                if it.get("url"):
                    return BlogAutoPoster._upgrade_blogger_cover(it["url"])
        return None

    # ---------- MediaFire folder ----------
    async def _handle_mediafire_folder(
        self, session, title, folder_url, cover_url, source_link,
        cover_msg_id=None,
    ) -> bool:
        m = re.search(r'/folder/([a-zA-Z0-9]+)', folder_url)
        if not m:
            return False
        fk = m.group(1)

        files, chunk = [], 1
        while True:
            api = (
                f"https://www.mediafire.com/api/1.4/folder/get_content.php"
                f"?folder_key={fk}&content_type=files&chunk={chunk}"
                f"&response_format=json&version=1.5"
            )
            data = {}
            for use_proxy in (False, True):
                proxy = self._proxy_url if use_proxy else None
                if use_proxy and not self._proxy_url:
                    continue
                try:
                    async with session.get(
                        api,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Accept-Encoding": "identity",
                        },
                        proxy=proxy,
                        timeout=aiohttp.ClientTimeout(total=45),
                    ) as r:
                        raw = await r.read()
                    data = json.loads(_safe_decode(raw)) if raw else {}
                    break
                except Exception as e:
                    log.warning("  folder API %s failed: %s %s",
                                "proxy" if use_proxy else "direct",
                                type(e).__name__, e)
            if not data:
                break
            batch = (
                data.get("response", {})
                .get("folder_content", {})
                .get("files", [])
            )
            if not batch:
                break
            files.extend(batch)
            if len(batch) < 100:
                break
            chunk += 1
            await asyncio.sleep(2)

        if not files:
            log.info("  -> folder has 0 files")
            return False

        log.info("  folder: %d file(s)", len(files))

        tmpdir = tempfile.mkdtemp(prefix="mf_")
        cover_path = None
        if cover_url:
            try:
                cover_path = os.path.join(tmpdir, "cover.jpg")
                async with session.get(
                    cover_url,
                    headers={"User-Agent": USER_AGENT},
                    timeout=30,
                ) as cr:
                    if cr.status == 200:
                        with open(cover_path, "wb") as f:
                            f.write(await cr.read())
                    else:
                        cover_path = None
            except Exception:
                cover_path = None

        # Post the album cover first, then the tracks underneath it.  Reuse a
        # cover from an earlier partial run so retries never duplicate it.
        if cover_msg_id is None and source_link:
            try:
                cover_msg_id = await self.state.get_cover(source_link)
            except Exception as e:
                log.debug("  cover lookup failed: %s %s", type(e).__name__, e)
        cover_created_here = False
        if cover_msg_id is None and cover_path and os.path.exists(cover_path):
            try:
                # Match the sample post: plain album name, nothing else.
                caption = html_escape(title, quote=False)
                cover_msg = await self.bot.send_photo(
                    chat_id=self.channel_id,
                    photo=FSInputFile(cover_path),
                    caption=caption[:1024],
                    parse_mode="HTML",
                )
                cover_msg_id = getattr(cover_msg, "message_id", None)
                cover_created_here = bool(cover_msg_id)
                log.info("  cover photo posted")
                if cover_msg_id and source_link:
                    try:
                        await self.state.set_cover(source_link, cover_msg_id)
                    except Exception as e:
                        log.debug("  cover save failed: %s %s", type(e).__name__, e)
            except Exception as e:
                log.warning("  cover photo failed: %s %s", type(e).__name__, e)

        posted = 0
        skipped = 0
        # Transient failures only.  A permanently oversized file is skipped
        # outright and must not keep the whole album in "pending" forever.
        failed = []
        try:
            for f in files:
                name = f.get("filename", "")
                qk = f.get("quickkey")
                size = int(f.get("size", 0) or 0)

                if not qk or not name.lower().endswith(AUDIO_EXTS):
                    continue
                if size > MAX_TG_SIZE:
                    # Telegram cannot *upload* files over 50 MB.  This is a
                    # permanent skip, not a download failure.
                    log.info("    skip (over %d MB upload limit): %s (%.1f MB)",
                             MAX_TG_SIZE // (1024 * 1024), name,
                             size / 1024 / 1024)
                    continue

                song_title = os.path.splitext(name)[0]
                key = _song_key(title, song_title)
                try:
                    if await self.state.has_song(key):
                        skipped += 1
                        log.info("    SKIP already posted: %s", name)
                        continue

                    direct = None
                    for attempt in range(3):
                        direct = await self._resolve_mediafire_file(session, qk)
                        if direct:
                            break
                        log.warning("    resolve %d/3 failed: %s",
                                    attempt + 1, name)
                        await asyncio.sleep(2 * (attempt + 1))

                    if not direct:
                        log.warning("    FAIL: %s (no direct link)", name)
                        failed.append((name, "no direct link"))
                        continue

                    ok = False
                    for attempt in range(3):
                        ok = await self._send_single(
                            session, song_title, direct,
                            cover_path, title, source_link,
                        )
                        if ok:
                            break
                        log.warning("    download/send %d/3 failed: %s",
                                    attempt + 1, name)
                        await asyncio.sleep(3 * (attempt + 1))

                    if ok:
                        posted += 1
                        await self.state.mark_song(key)
                        log.info("    POSTED: %s", name)
                    else:
                        failed.append((name, "download/send failed"))
                except Exception as e:
                    # One broken track must never abort the rest of the album.
                    log.warning("    track error %s: %s %s",
                                name, type(e).__name__, e)
                    failed.append((name, "error: " + type(e).__name__))
                await asyncio.sleep(3)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        # No track made it -- remove a cover created in THIS run so a retry
        # won't duplicate it.  A reused cover from an earlier run is kept.
        if posted == 0 and cover_msg_id and cover_created_here:
            try:
                await self.bot.delete_message(
                    chat_id=self.channel_id, message_id=cover_msg_id,
                )
                log.info("  cover photo removed (no tracks posted)")
            except Exception as e:
                log.debug("  cover cleanup failed: %s", e)

        date_str = datetime.now(MYANMAR_TZ).strftime("%Y-%m-%d %H:%M")
        if posted:
            lines = [
                f"✅ Album posted {date_str}",
                f"Album: {title}",
                f"New tracks: {posted}",
            ]
            if skipped:
                lines.append(f"Already posted (skipped): {skipped}")
            link = self._channel_link(cover_msg_id)
            if link:
                lines.append(f"Channel: {link}")
            if source_link:
                lines.append(f"Source: {source_link}")
            await self._notify("\n".join(lines))

        if failed:
            lines = [
                f"❌ Failed tracks {date_str}",
                f"Album: {title}",
            ]
            for name, reason in failed[:30]:
                lines.append(f"- {name} ({reason})")
            if len(failed) > 30:
                lines.append(f"... and {len(failed) - 30} more")
            if source_link:
                lines.append(f"Source: {source_link}")
            await self._notify("\n".join(lines))

        log.info("  folder done: %d posted, %d skipped, %d failed",
                 posted, skipped, len(failed))
        # Only finish the entry when every track is posted or already posted.
        # Previously one lucky track marked the whole album "seen" and the
        # remaining failures were never retried.
        return not failed

    # ---------- MediaFire direct link (proxy-aware) ----------
    async def _resolve_mediafire_file(self, session, quickkey) -> str | None:
        # Strategy 1: API
        try:
            api = (
                f"https://www.mediafire.com/api/1.5/file/get_links.php"
                f"?quick_key={quickkey}&link_type=direct_download"
                f"&response_format=json"
            )
            async with session.get(
                api,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "identity",
                },
                # Direct first: a dead proxy used to burn 60s per track.
                proxy=None,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as r:
                raw = await r.read()
            text = _safe_decode(raw) if raw else ""
            data = json.loads(text) if text.strip() else {}
            resp = data.get("response", {})
            for link in resp.get("links", []):
                dl = link.get("direct_download")
                if dl:
                    log.debug("  [API OK] %s", quickkey)
                    return dl
            log.debug(
                "  [API] result=%s msg=%s",
                resp.get("result"), str(resp.get("message", ""))[:80],
            )
        except Exception as e:
            log.debug("  [API] failed: %s %s", type(e).__name__, e)

        # Strategy 2: the file page redirects straight to the CDN download URL.
        # Following that redirect makes aiohttp hand us MP3 bytes, not HTML, so
        # the old downloadButton regex could never match.  Read Location first.
        # If the proxy stalls, retry once without it -- a dead proxy used to
        # burn the whole 30s budget and lose the file.
        url = f"https://www.mediafire.com/file/{quickkey}"
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",
            "Referer": "https://www.mediafire.com/",
        }
        attempts = [(False, None)]
        if self._proxy_url:
            attempts.append((True, self._proxy_url))
        for use_proxy, proxy in attempts:
            try:
                async with session.get(
                    url,
                    headers=headers,
                    proxy=proxy,
                    timeout=aiohttp.ClientTimeout(total=60),
                    allow_redirects=False,
                ) as r:
                    status = r.status
                    location = (r.headers.get("Location") or "").strip()
                    content_type = r.headers.get("Content-Type", "?")
                    if status in (301, 302, 303, 307, 308) and location:
                        if location.startswith("//"):
                            location = "https:" + location
                        if location.startswith(("http://", "https://")):
                            log.debug("  [REDIRECT OK] %s via %s", quickkey,
                                      "proxy" if use_proxy else "direct")
                            return location.replace("&amp;", "&")
                    raw = await r.read()

                page = _safe_decode(raw)
                log.debug(
                    "  [HTML] status=%s ct=%s bytes=%d",
                    status, content_type, len(raw),
                )

                m = re.search(r'id="downloadButton"[^>]*href="([^"]+)"', page)
                if not m:
                    m = re.search(r'href="([^"]+)"[^>]*id="downloadButton"', page)
                if m:
                    log.debug("  [HTML OK] button found")
                    return m.group(1).replace("&amp;", "&")

                m = re.search(r'(https://download\d+\.mediafire\.com/[^"\'\s]+)', page)
                if m:
                    log.debug("  [HTML OK] direct link found")
                    return m.group(1).replace("&amp;", "&")

                low = page.lower()
                if status != 200:
                    log.warning("  [HTML] HTTP %s (%s)", status, quickkey)
                elif "captcha" in low or "are you a robot" in low:
                    log.warning("  [HTML] CAPTCHA page (%s)", quickkey)
                elif (
                    "file removed" in low
                    or "file deleted" in low
                    or "invalid or deleted" in low
                ):
                    log.warning("  [HTML] file removed/deleted (%s)", quickkey)
                elif len(raw) < 500:
                    log.warning(
                        "  [HTML] tiny response (%d bytes, %s): %r",
                        len(raw), content_type, raw[:120],
                    )
                else:
                    log.warning(
                        "  [HTML] no download button (len=%d, ct=%s, %s)",
                        len(raw), content_type, quickkey,
                    )
                # Got a real page but no link -- no point retrying.
                return None
            except Exception as e:
                log.warning("  [HTML] %s failed: %s %s",
                            "proxy" if use_proxy else "direct",
                            type(e).__name__, e)

        return None

    # ---------- download + send (proxy-aware download) ----------
    async def _send_single(
        self, session, title, direct_url, cover_path,
        album=None, source_link=None,
    ) -> bool:
        tmpdir = tempfile.mkdtemp(prefix="one_")
        audio_path = os.path.join(tmpdir, "a.mp3")
        try:
            downloaded = False
            # MediaFire CDN links intermittently drop mid-download.  Retry a
            # few times, alternating proxy and direct, before giving up.
            for round_no in range(3):
                for use_proxy in (False, True):
                    proxy = self._proxy_url if use_proxy else None
                    if use_proxy and not self._proxy_url:
                        continue
                    try:
                        async with session.get(
                            direct_url,
                            headers={"User-Agent": USER_AGENT},
                            proxy=proxy,
                            timeout=aiohttp.ClientTimeout(total=600),
                        ) as r:
                            r.raise_for_status()
                            total = 0
                            with open(audio_path, "wb") as f:
                                async for ch in r.content.iter_chunked(64 * 1024):
                                    total += len(ch)
                                    if total > MAX_TG_SIZE:
                                        log.info("    download > %dMB, skip",
                                                 MAX_TG_SIZE // (1024 * 1024))
                                        # A single oversized file post can
                                        # never be uploaded to Telegram, so
                                        # skip the whole entry permanently.
                                        # (Folder tracks pass album != None.)
                                        if album is None:
                                            self._permanent_skip = (
                                                "file over "
                                                f"{MAX_TG_SIZE // (1024 * 1024)}MB"
                                            )
                                        return False
                                    f.write(ch)
                        downloaded = True
                        break
                    except Exception as e:
                        log.warning("    download round %d %s failed: %s %s",
                                    round_no + 1,
                                    "proxy" if use_proxy else "direct",
                                    type(e).__name__, e)
                if downloaded:
                    break
                if round_no < 2:
                    await asyncio.sleep(2 * (round_no + 1))
            if not downloaded:
                return False

            # Folder flow passes a local temp file; direct-file flow passes a
            # URL.  FSInputFile needs a real path, so download URL covers first.
            cover_file = cover_path
            if cover_path and str(cover_path).startswith(("http://", "https://")):
                cover_file = None
                try:
                    async with session.get(
                        str(cover_path),
                        headers={"User-Agent": USER_AGENT},
                        proxy=self._proxy_url,
                        timeout=30,
                    ) as cr:
                        if cr.status == 200:
                            cover_file = os.path.join(tmpdir, "cover.jpg")
                            with open(cover_file, "wb") as f:
                                f.write(await cr.read())
                except Exception as e:
                    log.debug("    cover download failed: %s", e)
                    cover_file = None

            safe_album = html_escape(album or title, quote=False)
            safe_title = html_escape(title, quote=False)
            caption = f"<b>{safe_album}</b>\n🎵 {safe_title}"

            try:
                await self.bot.send_audio(
                    chat_id=self.channel_id,
                    audio=FSInputFile(audio_path, filename=f"{title[:50]}.mp3"),
                    title=title[:64],
                    performer=(album or "")[:64] or None,
                    thumbnail=FSInputFile(cover_file) if cover_file else None,
                    caption=caption[:1024],
                )
                return True
            except Exception as e:
                log.warning("    send_audio failed: %s", e)
                return False
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
