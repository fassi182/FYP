"""Private GridFS storage for original uploads and generated XAI images."""
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name="morphology_assets")


async def save_assets(db, session_id, user_id, assets):
    saved = {}
    try:
        for key, asset in assets.items():
            file_id = await bucket(db).upload_from_stream(
                key, asset["data"],
                metadata={"session_id": session_id, "user_id": user_id,
                          "content_type": asset["content_type"]},
            )
            saved[key] = {"file_id": file_id, "content_type": asset["content_type"]}
    except BaseException:
        await delete_assets(db, session_id, user_id)
        raise
    return saved


async def read_asset(db, asset):
    stream = await bucket(db).open_download_stream(asset["file_id"])
    return await stream.read()


async def delete_assets(db, session_id, user_id):
    files = db["morphology_assets.files"].find({
        "metadata.session_id": session_id, "metadata.user_id": user_id,
    })
    async for file in files:
        try:
            await bucket(db).delete(file["_id"])
        except NoFile:
            pass
