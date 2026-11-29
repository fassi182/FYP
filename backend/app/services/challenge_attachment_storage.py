"""Private GridFS storage for Discussion supporting materials."""
from datetime import datetime, timedelta, timezone
import logging
from uuid import uuid4

from bson import ObjectId
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.services.case_attachment_storage import validate_case_attachment


BUCKET_NAME = "challenge_attachments"
RECOVERY_BATCH_SIZE = 100
STAGED_FILE_GRACE = timedelta(hours=1)
logger = logging.getLogger(__name__)


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name=BUCKET_NAME)


async def save_challenge_attachment(
    db,
    *,
    challenge_id: ObjectId,
    author_id: ObjectId,
    attachment_id: str,
    filename: str,
    extension: str,
    content_type: str,
    data: bytes,
):
    return await bucket(db).upload_from_stream(
        f"{uuid4().hex}{extension}",
        data,
        metadata={
            "challenge_id": challenge_id,
            "author_id": author_id,
            "attachment_id": attachment_id,
            "filename": filename,
            "content_type": content_type,
            "size": len(data),
            "storage_state": "staged",
        },
    )


async def read_challenge_attachment(db, file_id: ObjectId) -> bytes:
    stream = await bucket(db).open_download_stream(file_id)
    return await stream.read()


async def set_challenge_attachment_state(db, file_id: ObjectId, state: str):
    return await db[f"{BUCKET_NAME}.files"].update_one(
        {"_id": file_id}, {"$set": {"metadata.storage_state": state}}
    )


async def delete_challenge_attachment_file(db, file_id: ObjectId):
    try:
        await bucket(db).delete(file_id)
    except NoFile:
        pass


async def rollback_challenge_attachment_uploads(db, file_ids: list[ObjectId]):
    for file_id in file_ids:
        try:
            await delete_challenge_attachment_file(db, file_id)
        except Exception:
            try:
                await set_challenge_attachment_state(db, file_id, "cleanup_pending")
            except Exception:
                logger.exception("Could not mark Discussion attachment %s for cleanup", file_id)


async def recover_challenge_attachment_cleanup(db):
    """Remove interrupted uploads and retry deletes for unreferenced files."""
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
        metadata = stored_file.get("metadata", {})
        file_id = stored_file["_id"]
        challenge_id = metadata.get("challenge_id")
        attachment_id = metadata.get("attachment_id")
        if not isinstance(challenge_id, ObjectId) or not attachment_id:
            logger.error("Discussion GridFS file %s has incomplete recovery metadata", file_id)
            continue
        try:
            attached = await db.challenges.find_one(
                {"_id": challenge_id, "attachments.id": attachment_id}
            )
            if attached:
                await set_challenge_attachment_state(db, file_id, "attached")
            else:
                await set_challenge_attachment_state(db, file_id, "cleanup_pending")
                await delete_challenge_attachment_file(db, file_id)
        except Exception:
            logger.exception("Discussion attachment cleanup remains pending for %s", file_id)

