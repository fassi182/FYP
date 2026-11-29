"""Private GridFS storage for Case Archive supporting materials."""
from datetime import datetime, timedelta, timezone
import logging
from pathlib import PurePath
import re
from unicodedata import normalize
from uuid import uuid4

from bson import ObjectId
from fastapi import HTTPException
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket


BUCKET_NAME = "case_attachments"
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_ATTACHMENTS_PER_CASE = 10
MAX_FILES_PER_UPLOAD = 10
RECOVERY_BATCH_SIZE = 100
STAGED_FILE_GRACE = timedelta(hours=1)
logger = logging.getLogger(__name__)

_FORMATS = {
    ".jpg": ("image/jpeg", "jpeg"),
    ".jpeg": ("image/jpeg", "jpeg"),
    ".png": ("image/png", "png"),
    ".webp": ("image/webp", "webp"),
    ".pdf": ("application/pdf", "pdf"),
}


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name=BUCKET_NAME)


def validate_case_attachment(filename: str | None, content_type: str | None, data: bytes):
    """Validate extension, declared MIME and the file's leading signature."""
    if not filename:
        raise HTTPException(400, "Each attachment needs a filename")

    # Treat both slash styles as separators before examining or storing a name.
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    extension = PurePath(basename).suffix.lower()
    expected = _FORMATS.get(extension)
    if not expected:
        raise HTTPException(400, "Only JPG, JPEG, PNG, WEBP, and PDF files are allowed")

    expected_type, kind = expected
    supplied_type = (content_type or "").split(";", 1)[0].strip().lower()
    accepted_types = {expected_type}
    if kind == "jpeg":
        accepted_types.add("image/jpg")
    if supplied_type not in accepted_types:
        raise HTTPException(400, "The file type does not match its extension")

    if kind == "jpeg" and data.startswith(b"\xff\xd8\xff"):
        pass
    elif kind == "png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        pass
    elif kind == "webp" and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        pass
    elif kind == "pdf" and b"%PDF-" in data[:1024]:
        pass
    else:
        raise HTTPException(400, "The file contents do not match a supported format")

    safe_name = normalize("NFKC", basename)
    safe_name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", safe_name).strip(" .")
    if not safe_name:
        safe_name = f"attachment{extension}"
    if len(safe_name) > 120:
        safe_name = safe_name[: 120 - len(extension)] + extension

    return {"filename": safe_name, "content_type": expected_type, "extension": extension}


async def save_case_attachment(
    db,
    *,
    case_id: ObjectId,
    author_id: ObjectId,
    attachment_id: str,
    filename: str,
    extension: str,
    content_type: str,
    data: bytes,
):
    """Save bytes under an unguessable server-generated GridFS filename."""
    return await bucket(db).upload_from_stream(
        f"{uuid4().hex}{extension}",
        data,
        metadata={
            "case_id": case_id,
            "author_id": author_id,
            "attachment_id": attachment_id,
            "filename": filename,
            "content_type": content_type,
            "size": len(data),
            "storage_state": "staged",
        },
    )


async def read_case_attachment(db, file_id: ObjectId) -> bytes:
    stream = await bucket(db).open_download_stream(file_id)
    return await stream.read()


async def set_case_attachment_state(db, file_id: ObjectId, state: str):
    return await db[f"{BUCKET_NAME}.files"].update_one(
        {"_id": file_id},
        {"$set": {"metadata.storage_state": state}},
    )


async def delete_case_attachment_file(db, file_id: ObjectId):
    try:
        await bucket(db).delete(file_id)
    except NoFile:
        # Make removal idempotent if the file was already deleted.
        pass


async def mark_cleanup_pending(db, file_id: ObjectId):
    try:
        await set_case_attachment_state(db, file_id, "cleanup_pending")
    except Exception:
        logger.exception("Could not mark Case Archive attachment %s for cleanup", file_id)


async def rollback_case_attachment_uploads(db, file_ids: list[ObjectId]):
    """Delete a failed batch, retaining a retry marker when deletion fails."""
    for file_id in file_ids:
        try:
            await delete_case_attachment_file(db, file_id)
        except Exception:
            await mark_cleanup_pending(db, file_id)
            logger.exception("Could not roll back Case Archive attachment %s", file_id)


async def recover_case_attachment_cleanup(db):
    """Retry marked deletes and recover stale uploads after interrupted requests.

    File metadata keeps the case and attachment IDs until GridFS deletes the file.
    A stale staged file still referenced by a case is restored; otherwise it is
    marked for deletion and retried. This runs during backend startup.
    """
    cutoff = datetime.now(timezone.utc) - STAGED_FILE_GRACE
    files = db[f"{BUCKET_NAME}.files"].find({
        "$or": [
            {"metadata.storage_state": "cleanup_pending"},
            {
                "metadata.storage_state": "staged",
                "uploadDate": {"$lt": cutoff},
            },
        ]
    }).sort("uploadDate", 1).limit(RECOVERY_BATCH_SIZE)

    async for stored_file in files:
        metadata = stored_file.get("metadata", {})
        file_id = stored_file["_id"]
        case_id = metadata.get("case_id")
        attachment_id = metadata.get("attachment_id")
        if not isinstance(case_id, ObjectId) or not attachment_id:
            logger.error("Case Archive GridFS file %s has incomplete recovery metadata", file_id)
            continue

        try:
            attached = await db.case_archive.find_one({
                "_id": case_id,
                "attachments.id": attachment_id,
            })
            if attached:
                await set_case_attachment_state(db, file_id, "attached")
            else:
                await set_case_attachment_state(db, file_id, "cleanup_pending")
                await delete_case_attachment_file(db, file_id)
        except Exception:
            logger.exception("Case Archive attachment cleanup remains pending for %s", file_id)
