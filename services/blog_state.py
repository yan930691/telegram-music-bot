import os
from datetime import datetime, timezone, timedelta
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import UpdateOne, ReturnDocument

MYANMAR_TZ = timezone(timedelta(hours=6, minutes=30))


class BlogState:
    def __init__(self):
        self._client = AsyncIOMotorClient(os.environ["MONGODB_URI"])
        self._db = self._client.get_database()
        self._col = self._db["blog_seen_posts"]
        self._daily = self._db["blog_daily"]
        self._songs = self._db["blog_posted_songs"]
        self._covers = self._db["blog_album_covers"]
        self._failures = self._db["blog_post_failures"]

    # ---------- seen posts ----------
    async def load_all(self) -> set[str]:
        return {doc["link"] async for doc in self._col.find({}, {"link": 1})}

    async def mark(self, link: str) -> None:
        await self._col.update_one({"link": link}, {"$set": {"link": link}}, upsert=True)

    async def has(self, link: str) -> bool:
        return await self._col.count_documents({"link": link}, limit=1) > 0

    async def seen_count(self) -> int:
        return await self._col.count_documents({})

    async def reset_seen(self) -> int:
        """Clear all seen posts so they can be reprocessed."""
        result = await self._col.delete_many({})
        return result.deleted_count

    # ---------- per-post failure counter ----------
    async def add_failure(self, link: str, reason: str = "") -> int:
        """Record a failed attempt and return the new consecutive count."""
        doc = await self._failures.find_one_and_update(
            {"_id": link},
            {
                "$inc": {"count": 1},
                "$set": {"reason": reason[:200]},
                "$setOnInsert": {"link": link},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int(doc.get("count", 1)) if doc else 1

    async def clear_failure(self, link: str) -> None:
        await self._failures.delete_one({"_id": link})

    # ---------- posted songs (dedupe) ----------
    async def has_song(self, key: str) -> bool:
        return await self._songs.count_documents({"_id": key}, limit=1) > 0

    async def mark_song(self, key: str) -> None:
        await self._songs.update_one({"_id": key}, {"$set": {"_id": key}}, upsert=True)

    # ---------- album cover cache ----------
    async def get_cover(self, link: str) -> int | None:
        doc = await self._covers.find_one({"_id": link}, {"msg_id": 1})
        return int(doc["msg_id"]) if doc and doc.get("msg_id") else None

    async def set_cover(self, link: str, msg_id: int) -> None:
        await self._covers.update_one(
            {"_id": link}, {"$set": {"msg_id": int(msg_id)}}, upsert=True,
        )

    # ---------- daily limit ----------
    @staticmethod
    def _today() -> str:
        return datetime.now(MYANMAR_TZ).strftime("%Y-%m-%d")

    async def get_daily_count(self) -> int:
        doc = await self._daily.find_one({"_id": self._today()})
        return doc.get("count", 0) if doc else 0

    async def increment_daily(self, amount: int = 1) -> int:
        doc = await self._daily.find_one_and_update(
            {"_id": self._today()},
            {"$inc": {"count": amount}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return doc.get("count", 0) if doc else amount

    async def reset_daily(self) -> None:
        """Reset today's counter to 0."""
        await self._daily.delete_one({"_id": self._today()})

    async def close(self):
        self._client.close()
