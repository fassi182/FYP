"""Private GridFS storage for user profile photos."""
from datetime import datetime, timedelta, timezone
import logging
from uuid import uuid4

from bson import ObjectId
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket


BUCKET_NAME = "profile_avatars"
STAGED_FILE_GRACE = timedelta(hours=1)
RECOVERY_BATCH_SIZE = 100
logger = logging.getLogger(__name__)


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name=BUCKET_NAME)


async def save_profile_avatar(db, *, user_id: ObjectId, extension: str, data: bytes):
    return await bucket(db).upload_from_stream(
        f"{uuid4().hex}{extension}",
        data,
        metadata={"user_id": user_id, "storage_state": "staged"},
    )


async def read_profile_avatar(db, file_id: ObjectId) -> bytes:
    stream = await bucket(db).open_download_stream(file_id)
    return await stream.read()


async def set_profile_avatar_state(db, file_id: ObjectId, state: str):
    return await db[f"{BUCKET_NAME}.files"].update_one(
        {"_id": file_id}, {"$set": {"metadata.storage_state": state}}
    )


async def delete_profile_avatar_file(db, file_id: ObjectId):
    try:
        await bucket(db).delete(file_id)
    except NoFile:
        pass


async def recover_profile_avatar_cleanup(db):
    cutoff = datetime.now(timezone.utc) - STAGED_FILE_GRACE
    files = db[f"{BUCKET_NAME}.files"].find(
        {
            "$or": [
                {"metadata.storage_state": "cleanup_pending"},
                {"metadata.storage_state": "staged", "uploadDate": {"$lt": cutoff}},
            ]
        }
    ).sort("uploadDate", 1).limit(RECOVERY_BATCH_SIZE)

    async for stored_file in files:
        file_id = stored_file["_id"]
        user_id = stored_file.get("metadata", {}).get("user_id")
        if not isinstance(user_id, ObjectId):
            logger.error("Profile photo file %s has incomplete recovery metadata", file_id)
            continue
        try:
            user = await db.users.find_one({"_id": user_id, "avatar_file_id": file_id})
            if user:
                await set_profile_avatar_state(db, file_id, "attached")
            else:
                await set_profile_avatar_state(db, file_id, "cleanup_pending")
                await delete_profile_avatar_file(db, file_id)
        except Exception:
            logger.exception("Profile photo cleanup remains pending for %s", file_id)
