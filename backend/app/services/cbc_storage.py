"""Private GridFS storage for original CBC uploads."""
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

BUCKET_NAME = "cbc_assets"


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name=BUCKET_NAME)


async def save_source(db, report_id, user_id, filename, content_type, data):
    file_id = await bucket(db).upload_from_stream(
        filename, data,
        metadata={"report_id": report_id, "user_id": user_id,
                  "filename": filename, "content_type": content_type,
                  "size_bytes": len(data)},
    )
    return {"type": "gridfs", "bucket": BUCKET_NAME, "file_id": file_id,
            "filename": filename, "mime_type": content_type,
            "size_bytes": len(data)}


async def delete_source(db, file_id):
    try:
        await bucket(db).delete(file_id)
    except NoFile:
        pass


async def read_source(db, file_id):
    stream = await bucket(db).open_download_stream(file_id)
    return await stream.read()
