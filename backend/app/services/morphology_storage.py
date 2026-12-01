"""Private GridFS storage for original uploads and generated XAI images."""
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket


def bucket(db):
    return AsyncIOMotorGridFSBucket(db, bucket_name="morphology_assets")


async def save_assets(db, session_id, user_id, assets, filename=None):
    saved = {}
    try:
        for key, asset in assets.items():
            file_id = await bucket(db).upload_from_stream(
                key, asset["data"],
                metadata={"session_id": session_id, "user_id": user_id,
                          "content_type": asset["content_type"],
                          "filename": filename if key == "original" else key,
                          "size_bytes": len(asset["data"])},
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
        file_id = file["_id"]
        # Retain files referenced by immutable snapshots or any other session.
        if hasattr(db, "ai_analyses") and await db.ai_analyses.find_one({
            "source_input.storage.bucket": "morphology_assets",
            "source_input.storage.file_id": file_id,
        }):
            continue
        other_sessions = db.morphology_sessions.find({"_id": {"$ne": session_id}})
        referenced_elsewhere = False
        async for other_session in other_sessions:
            for other_asset in (other_session.get("assets") or {}).values():
                if other_asset.get("file_id") == file_id:
                    referenced_elsewhere = True
                    break
            if referenced_elsewhere:
                break
        if referenced_elsewhere:
            continue
        try:
            await bucket(db).delete(file_id)
        except NoFile:
            pass
