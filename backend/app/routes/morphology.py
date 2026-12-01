"""Upload -> WBC validation -> morphology/XAI, with private user history."""
import asyncio
from datetime import datetime, timezone
import logging

from bson import ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.core.security import get_current_user_id
from app.database.mongodb import get_database
from app.services.morphology_service import (
    MAX_IMAGE_BYTES, analyze_wbc_morphology, validate_image_file, validate_wbc_image,
)
from app.services.morphology_storage import delete_assets, read_asset, save_assets
from app.services.ai_analysis_service import create_saved_analysis, get_saved_analysis_source

router = APIRouter(prefix="/morphology", tags=["Morphology AI"])
logger = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc)


def validate_object_id(value: str, name: str = "ID"):
    if not ObjectId.is_valid(value):
        raise HTTPException(400, f"Invalid {name}")


def session_to_response(session):
    session_id = str(session["_id"])
    assets = session.get("assets", {})
    base = f"/morphology/sessions/{session_id}/assets"
    image = dict(session["image"]) if session.get("image") else None
    if image:
        image["url"] = f"{base}/original" if "original" in assets else None
    analysis = dict(session["analysis"]) if session.get("analysis") else None
    if analysis:
        analysis["xai_images"] = [
            {
                "attribute": item["attribute"], "predicted_class": item["predicted_class"],
                **{f"{variant}_url": f"{base}/{item[f'{variant}_asset']}"
                   for variant in ("attention", "gradient", "gradcam")},
            }
            for item in analysis.get("xai_images", [])
        ]
    status = session.get("status", "awaiting_image")
    if status == "ready_for_chat":
        status = "legacy"
    return {
        "id": session_id, "user_id": str(session["user_id"]), "status": status,
        "image": image, "validation": session.get("validation"), "analysis": analysis,
        "processing_mode": session.get("processing_mode", "legacy"),
        "error": session.get("error"),
        "created_at": session.get("created_at"), "updated_at": session.get("updated_at"),
    }


async def get_owned_session(db, session_id: str, user_id: str):
    validate_object_id(session_id, "session ID")
    validate_object_id(user_id, "user ID")
    session = await db.morphology_sessions.find_one({
        "_id": ObjectId(session_id), "user_id": ObjectId(user_id),
    })
    if not session:
        raise HTTPException(404, "Morphology session not found")
    return session


@router.post("/sessions", status_code=201)
async def create_morphology_session(user_id: str = Depends(get_current_user_id)):
    validate_object_id(user_id, "user ID")
    session = {
        "_id": ObjectId(), "user_id": ObjectId(user_id), "status": "awaiting_image",
        "image": None, "validation": None, "analysis": None, "assets": {},
        "processing_mode": "pending", "error": None,
        "created_at": now(), "updated_at": now(),
    }
    await get_database().morphology_sessions.insert_one(session)
    return {"session": session_to_response(session)}


@router.post("/sessions/{session_id}/image")
async def upload_morphology_image(
    session_id: str, image: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    session = await get_owned_session(db, session_id, user_id)
    try:
        file_validation = validate_image_file(image.filename, image.content_type)
        if not file_validation["valid"]:
            raise HTTPException(400, file_validation["message"])
        image_bytes = await image.read(MAX_IMAGE_BYTES + 1)
    finally:
        await image.close()
    if not image_bytes:
        raise HTTPException(400, "Uploaded image is empty")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "Image must be no larger than 10 MiB")
    owner = {"_id": session["_id"], "user_id": session["user_id"]}
    image_data = {"filename": image.filename, "content_type": image.content_type,
                  "uploaded_at": now()}
    claimed = await db.morphology_sessions.update_one(
        {**owner, "status": {"$in": ["awaiting_image", "failed"]}},
        {"$set": {"status": "processing", "image": image_data, "analysis": None,
                  "validation": None, "error": None, "processing_mode": "pending",
                  "updated_at": now()}},
    )
    if not claimed.modified_count:
        raise HTTPException(409, "This session is already processing or finished; create a new session")
    try:
        validation = await validate_wbc_image(image_bytes, image.filename)
        await db.morphology_sessions.update_one(owner, {"$set": {"validation": validation}})
        if not validation["is_wbc"]:
            await db.morphology_sessions.update_one(owner, {"$set": {
                "status": "rejected", "processing_mode": "huggingface", "updated_at": now(),
            }})
            updated = await get_owned_session(db, session_id, user_id)
            return {"accepted": False, "message": validation["reason"],
                    "session": session_to_response(updated)}
        result = await analyze_wbc_morphology(image_bytes, image.filename)
        assets = await save_assets(db, session["_id"], session["user_id"], result["assets"], image.filename)
        analysis = result["analysis"]
        analysis["analyzed_at"] = now()
        image_data["content_type"] = assets["original"]["content_type"]
        await db.morphology_sessions.update_one(owner, {"$set": {
            "status": "completed", "image": image_data, "analysis": analysis,
            "assets": assets, "processing_mode": "mal_vit", "updated_at": now(),
        }})
        # Completed source state is durable before snapshotting. Snapshot errors
        # leave it intact and the owner's retry endpoint can finish the save.
        await _save_morphology_snapshot(db, await get_owned_session(db, session_id, user_id))
    except (Exception, asyncio.CancelledError) as exc:
        detail = exc.detail if isinstance(exc, HTTPException) else "Analysis failed; please try again"
        current = await db.morphology_sessions.find_one(owner)
        if not current or current.get("status") != "completed":
            try:
                await delete_assets(db, session["_id"], session["user_id"])
                await db.morphology_sessions.update_one(owner, {"$set": {
                    "status": "failed", "error": detail, "analysis": None,
                    "assets": {}, "updated_at": now(),
                }})
            except Exception:
                logger.exception("Could not clean up failed morphology session %s", session_id)
        if isinstance(exc, (HTTPException, asyncio.CancelledError)):
            raise
        logger.exception("Morphology upload failed")
        raise HTTPException(500, "Analysis failed; please try again") from exc
    updated = await get_owned_session(db, session_id, user_id)
    return {"accepted": True, "message": "WBC morphology analysis completed",
            "session": session_to_response(updated)}


@router.get("/sessions")
async def get_morphology_sessions(
    user_id: str = Depends(get_current_user_id),
    skip: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
):
    validate_object_id(user_id, "user ID")
    collection = get_database().morphology_sessions
    query = {"user_id": ObjectId(user_id)}
    sessions = await collection.find(query).sort([
        ("updated_at", -1), ("_id", -1),
    ]).skip(skip).limit(limit).to_list(length=limit)
    return {"sessions": [session_to_response(s) for s in sessions],
            "total": await collection.count_documents(query), "skip": skip, "limit": limit}


@router.get("/sessions/{session_id}")
async def get_morphology_session(session_id: str, user_id: str = Depends(get_current_user_id)):
    session = await get_owned_session(get_database(), session_id, user_id)
    return {"session": session_to_response(session)}


@router.get("/sessions/{session_id}/assets/{asset_key}")
async def get_morphology_asset(
    session_id: str, asset_key: str, user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    session = await get_owned_session(db, session_id, user_id)
    asset = session.get("assets", {}).get(asset_key)
    if not asset:
        raise HTTPException(404, "Analysis image not found")
    try:
        data = await read_asset(db, asset)
    except NoFile as exc:
        raise HTTPException(404, "Analysis image not found") from exc
    return Response(data, media_type=asset["content_type"], headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


async def _save_morphology_snapshot(db, session):
    source = session.get("assets", {}).get("original")
    if source:
        try:
            file_doc = await db["morphology_assets.files"].find_one({"_id": source["file_id"]})
        except (AttributeError, TypeError):
            file_doc = None
        metadata = (file_doc or {}).get("metadata", {})
    else:
        file_doc = None
        metadata = {}
    if source and file_doc:
        source_input = {
            "filename": metadata.get("filename") or session.get("image", {}).get("filename"),
            "mime_type": metadata.get("content_type") or source.get("content_type"),
            "size_bytes": metadata.get("size_bytes"),
            "storage": {"type": "gridfs", "bucket": "morphology_assets", "file_id": source["file_id"]},
            "availability": "available",
        }
    else:
        source_input = {"availability": "unavailable", "storage": {}}
    return await create_saved_analysis(
        sender_id=session["user_id"], source_module="morphology",
        source_record_id=session["_id"], source_input=source_input,
        source_output={"analysis": session["analysis"]}, analysis_status="completed",
        analyzed_at=session["analysis"].get("analyzed_at"), db=db,
    )


@router.post("/sessions/{session_id}/save-analysis")
async def retry_morphology_snapshot(session_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    session = await get_owned_session(db, session_id, user_id)
    if session.get("status") != "completed" or not session.get("analysis"):
        raise HTTPException(409, "Only completed analyses can be saved")
    return {"analysis": await _save_morphology_snapshot(db, session)}


@router.get("/saved-analyses/{analysis_id}/source")
async def get_saved_morphology_source(analysis_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    snapshot = await get_saved_analysis_source(analysis_id, sender_id=user_id, db=db, allow_assigned_reviewer=True)
    source = snapshot["source_input"]["storage"]
    if source["bucket"] != "morphology_assets":
        raise HTTPException(404, "Source file not found")
    try:
        stream = await AsyncIOMotorGridFSBucket(db, bucket_name=source["bucket"]).open_download_stream(source["file_id"])
        data = await stream.read()
    except NoFile as exc:
        raise HTTPException(404, "Source file not found") from exc
    return Response(data, media_type=snapshot["source_input"].get("mime_type"), headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.delete("/sessions/{session_id}")
async def delete_morphology_session(session_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    session = await get_owned_session(db, session_id, user_id)
    owner = {"_id": session["_id"], "user_id": session["user_id"]}
    claimed = await db.morphology_sessions.update_one(
        {**owner, "status": {"$ne": "processing"}},
        {"$set": {"status": "deleting", "updated_at": now()}},
    )
    if not claimed.matched_count:
        raise HTTPException(409, "Wait for this analysis to finish before deleting it")
    await db.morphology_messages.delete_many({"session_id": session["_id"]})
    await db.morphology_sessions.delete_one(owner)
    await delete_assets(db, session["_id"], session["user_id"])
    return {"message": "Morphology analysis deleted"}
