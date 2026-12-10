import logging
import html

from aiogram import Router, F
from aiogram.types import Message

from database import db, AUTO_CATEGORY
from config import CHANNEL_ID
from utils.formatters import split_caption
from utils.converter import normalize_myanmar
from utils.metadata import (
    read_audio_metadata,
    pick_song_title,
    extract_track_no,
    is_placeholder_name,
)
from utils.i18n import t, DEFAULT_LANG
from utils.translate import build_search_terms

router = Router()

DEFAULT_ALBUM = "ချန်နယ် စုစည်းမှု"

_bot_id = None


async def _get_bot_id(bot):
    """Cache the bot's own id (used to ignore its own announcements)."""
    global _bot_id
    if _bot_id is None:
        me = await bot.get_me()
        _bot_id = me.id
    return _bot_id


async def process_channel_audio(bot, message, notify=False, fast=False):
    """Extract and store one channel audio message into the database.

    Reusable by both the live ``channel_post`` handler and the historical
    import command. Returns one of: "added", "replaced", "skipped",
    "ignored", "error".

    ``fast=True`` skips ID3 downloads and translation calls so a bulk import
    of thousands of songs stays quick (search terms then use the raw names).
    """
    try:
        # Ignore messages posted by the bot itself (e.g. release announcements)
        if message.from_user and message.from_user.id == await _get_bot_id(bot):
            return "ignored"

        if message.audio:
            file_id = message.audio.file_id
            file_size = message.audio.file_size or 0
            duration = message.audio.duration or 0
            title = pick_song_title(message.audio.file_name or "", message.audio.title or "")
            performer = message.audio.performer or ""
        elif message.document:
            mime = (message.document.mime_type or "")
            if "audio" not in mime:
                return "ignored"
            file_id = message.document.file_id
            file_size = message.document.file_size or 0
            duration = 0
            title = message.document.file_name or ""
            performer = ""
        else:
            return "ignored"

        caption = message.caption or ""
        parts = split_caption(caption)
        for i in range(len(parts)):
            parts[i] = normalize_myanmar(parts[i])

        # Caption formats: "AlbumName | SongTitle" or "AlbumName | SongTitle | Artist"
        album_name = None
        custom_title = None
        artist_name = performer
        if len(parts) >= 3:
            album_name = parts[0]
            custom_title = parts[1]
            artist_name = parts[2] or performer
        elif len(parts) == 2:
            album_name = parts[0]
            custom_title = parts[1]
        elif len(parts) == 1:
            album_name = parts[0]

        if custom_title:
            title = custom_title

        # Fill gaps from the file's embedded metadata (album is never sent by
        # Telegram, so MP3 ID3 tags are the only reliable source for it).
        if not fast and (not title or not performer or not album_name):
            meta = await read_audio_metadata(bot, file_id, file_size)
            if not title and meta.get("title") and not is_placeholder_name(meta["title"]):
                title = meta["title"]
            if not performer and meta.get("artist") and not is_placeholder_name(meta["artist"]):
                performer = meta["artist"]
            if not album_name and meta.get("album") and not is_placeholder_name(meta["album"]):
                album_name = meta["album"]
            if artist_name in (None, "") and performer:
                artist_name = performer

        # Junk tags like "Unknown" / "အမည်မသိ" must not become the album or
        # artist shown in the song caption; fall back to neutral defaults.
        if not title or is_placeholder_name(title):
            title = "အမည်မသိ"
        if not album_name or is_placeholder_name(album_name):
            album_name = DEFAULT_ALBUM
        if is_placeholder_name(artist_name):
            artist_name = ""
        title = normalize_myanmar(title)
        artist_name = normalize_myanmar(artist_name)
        album_name = normalize_myanmar(album_name)

        artist = await db.get_or_create_artist(artist_name or "အမည်မသိ")
        auto_cat = await db.get_or_create_category(AUTO_CATEGORY)
        album = await db.get_or_create_album(
            album_name,
            artist=artist["name"],
            category_id=auto_cat["_id"] if auto_cat else None,
            artist_id=artist["_id"],
        )
        if fast:
            search_terms = sorted(
                {v.strip().lower() for v in (title, artist["name"], album_name)
                 if v and v.strip()}
            )
        else:
            search_terms = await build_search_terms(title, artist["name"], album_name)
        status, _song = await db.save_song_dedup(
            title,
            album["_id"],
            file_id,
            file_size,
            duration,
            artist_id=artist["_id"],
            track_no=extract_track_no(title),
            search_terms=search_terms,
        )

        if notify:
            if status == "skipped":
                await message.reply(t("ch_duplicate", DEFAULT_LANG), parse_mode="HTML")
            else:
                await message.reply(
                    t("ch_saved", DEFAULT_LANG, title=html.escape(title),
                      artist=html.escape(artist["name"]), album=html.escape(album_name)),
                    parse_mode="HTML",
                )
        return status
    except Exception as e:
        logging.warning(f"Channel save failed: {e}")
        return "error"


@router.channel_post(F.audio | F.document)
async def on_channel_audio(message: Message):
    await process_channel_audio(message.bot, message, notify=True)
