from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File
)

from bson import ObjectId
from datetime import datetime, timezone
import logging

from app.database.mongodb import get_database
from app.core.security import get_current_user_id

from app.services.cbc_service import (
    validate_image_file,
    validate_blood_image,
    generate_dummy_cbc_report
)
from app.services.cbc_storage import BUCKET_NAME, delete_source, read_source, save_source
from app.services.ai_analysis_service import create_saved_analysis, get_saved_analysis_source
from gridfs.errors import NoFile
from fastapi import Response

MAX_CBC_IMAGE_BYTES = 10 * 1024 * 1024
logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/cbc",
    tags=["CBC Report Generator"]
)


# ============================================================
# RESPONSE HELPER
# ============================================================

def report_to_response(report):
    return {
        "id": str(report["_id"]),

        "user_id": str(report["user_id"]),

        "image_name": report.get(
            "image_name"
        ),

        "image_content_type": report.get(
            "image_content_type"
        ),

        "status": report.get(
            "status"
        ),

        "validation": report.get(
            "validation"
        ),

        "report": report.get(
            "report"
        ),

        "created_at": report.get(
            "created_at"
        ),

        "updated_at": report.get(
            "updated_at"
        )
    }


# ============================================================
# 1. ANALYZE IMAGE + GENERATE CBC REPORT
# ============================================================

@router.post("/analyze")
async def analyze_cbc_image(
    image: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # VALIDATE USER
    # --------------------------------------------------------

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user_object_id = ObjectId(user_id)

    # --------------------------------------------------------
    # BASIC FILE VALIDATION
    # --------------------------------------------------------

    basic_validation = validate_image_file(
        filename=image.filename,
        content_type=image.content_type
    )

    if not basic_validation["valid"]:
        raise HTTPException(
            status_code=400,
            detail=basic_validation["message"]
        )

    # --------------------------------------------------------
    # READ IMAGE
    # --------------------------------------------------------

    try:
        image_bytes = await image.read(MAX_CBC_IMAGE_BYTES + 1)
    finally:
        await image.close()

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded image is empty"
        )
    if len(image_bytes) > MAX_CBC_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image must be no larger than 10 MiB")

    # --------------------------------------------------------
    # DUMMY BLOOD IMAGE VALIDATION
    # --------------------------------------------------------

    blood_validation = await validate_blood_image(
        image_bytes
    )

    if not blood_validation["valid"]:
        raise HTTPException(
            status_code=400,
            detail=blood_validation["message"]
        )

    # --------------------------------------------------------
    # DUMMY CBC MODEL
    # --------------------------------------------------------

    report_id = ObjectId()
    source_ref = await save_source(db, report_id, user_object_id, image.filename,
                                   image.content_type, image_bytes)
    try:
        dummy_report = await generate_dummy_cbc_report(image.filename)
    except Exception:
        await delete_source(db, source_ref["file_id"])
        raise

    now = datetime.now(timezone.utc)

    # --------------------------------------------------------
    # STORE RESULT
    # --------------------------------------------------------

    report_document = {
        "user_id": user_object_id,

        "image_name": image.filename,

        "image_content_type": image.content_type,

        # We are NOT storing the full image in MongoDB.
        # Actual image storage can be added later.
        "image_storage": source_ref,

        "status": "completed",

        "validation": {
            "valid": True,
            "message": blood_validation[
                "message"
            ],
            "mode": "dummy"
        },

        "report": dummy_report,

        "created_at": now,
        "updated_at": now
    }

    try:
        result = await db.cbc_reports.insert_one({"_id": report_id, **report_document})
    except Exception:
        await delete_source(db, source_ref["file_id"])
        raise

    created_report = await db.cbc_reports.find_one({
        "_id": result.inserted_id
    })

    # The source report and GridFS object remain durable if snapshotting fails;
    # an owner can retry the snapshot without uploading or rerunning analysis.
    try:
        await _save_cbc_snapshot(db, created_report)
    except Exception as exc:
        logger.exception("CBC report %s persisted but saved-analysis snapshot failed", report_id)
        raise HTTPException(status_code=500, detail={
            "message": "CBC report was saved but its analysis snapshot is pending; retry the snapshot.",
            "report_id": str(report_id),
        }) from exc

    return {
        "message": (
            "CBC report generated successfully "
            "using dummy processing"
        ),

        "report": report_to_response(
            created_report
        )
    }


async def _save_cbc_snapshot(db, report):
    storage = report.get("image_storage")
    source_input = ({
        "filename": storage.get("filename") or report.get("image_name"),
        "mime_type": storage.get("mime_type") or report.get("image_content_type"),
        "size_bytes": storage.get("size_bytes"),
        "storage": {"type": "gridfs", "bucket": BUCKET_NAME, "file_id": storage["file_id"]},
        "availability": "available",
    } if storage and storage.get("file_id") else {
        "filename": report.get("image_name"), "mime_type": report.get("image_content_type"),
        "size_bytes": None, "storage": {}, "availability": "unavailable",
    })
    return await create_saved_analysis(
        sender_id=report["user_id"], source_module="cbc", source_record_id=report["_id"],
        source_input=source_input, source_output={"report": report["report"]},
        analysis_status="completed", analyzed_at=report.get("created_at"), db=db,
    )


@router.post("/reports/{report_id}/save-analysis")
async def retry_cbc_snapshot(report_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    if not ObjectId.is_valid(report_id) or not ObjectId.is_valid(user_id):
        raise HTTPException(400, "Invalid report ID or user ID")
    report = await db.cbc_reports.find_one({"_id": ObjectId(report_id), "user_id": ObjectId(user_id)})
    if not report:
        raise HTTPException(404, "CBC report not found")
    return {"analysis": await _save_cbc_snapshot(db, report)}


@router.get("/saved-analyses/{analysis_id}/source")
async def get_saved_cbc_source(analysis_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    snapshot = await get_saved_analysis_source(analysis_id, sender_id=user_id, db=db, allow_assigned_reviewer=True)
    source = snapshot["source_input"]["storage"]
    if source["bucket"] != BUCKET_NAME:
        raise HTTPException(404, "Source file not found")
    try:
        data = await read_source(db, source["file_id"])
    except NoFile as exc:
        raise HTTPException(404, "Source file not found") from exc
    return Response(data, media_type=snapshot["source_input"].get("mime_type"), headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


# ============================================================
# 2. GET MY CBC REPORT HISTORY
# ============================================================

@router.get("/reports")
async def get_my_cbc_reports(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    reports = await db.cbc_reports.find({
        "user_id": ObjectId(user_id)
    }).sort(
        "created_at",
        -1
    ).to_list(length=100)

    return {
        "reports": [
            report_to_response(report)
            for report in reports
        ]
    }


# ============================================================
# 3. GET SINGLE CBC REPORT
# ============================================================

@router.get("/reports/{report_id}")
async def get_cbc_report(
    report_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(report_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid report ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    report = await db.cbc_reports.find_one({
        "_id": ObjectId(report_id)
    })

    if not report:
        raise HTTPException(
            status_code=404,
            detail="CBC report not found"
        )

    # --------------------------------------------------------
    # OWNERSHIP PROTECTION
    # --------------------------------------------------------

    if str(report["user_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail=(
                "You can only view your own "
                "CBC reports"
            )
        )

    return {
        "report": report_to_response(
            report
        )
    }


# ============================================================
# 4. DELETE OWN CBC REPORT
# ============================================================

@router.delete("/reports/{report_id}")
async def delete_cbc_report(
    report_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(report_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid report ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    report = await db.cbc_reports.find_one({
        "_id": ObjectId(report_id)
    })

    if not report:
        raise HTTPException(
            status_code=404,
            detail="CBC report not found"
        )

    if str(report["user_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail=(
                "You can only delete your own "
                "CBC reports"
            )
        )

    # Snapshot retention is independent of this ordinary report deletion.
    await db.cbc_reports.delete_one({
        "_id": ObjectId(report_id)
    })

    storage = report.get("image_storage") or {}
    if storage.get("file_id") and not await db.ai_analyses.find_one({
        "source_input.storage.bucket": BUCKET_NAME,
        "source_input.storage.file_id": storage["file_id"],
    }):
        await delete_source(db, storage["file_id"])

    return {
        "message": "CBC report deleted successfully"
    }
