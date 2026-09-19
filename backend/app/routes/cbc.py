from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File
)

from bson import ObjectId
from datetime import datetime, timezone

from app.database.mongodb import get_database
from app.core.security import get_current_user_id

from app.services.cbc_service import (
    validate_image_file,
    validate_blood_image,
    generate_dummy_cbc_report
)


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

    image_bytes = await image.read()

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded image is empty"
        )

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

    dummy_report = await generate_dummy_cbc_report(
        image.filename
    )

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
        "image_storage": None,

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

    result = await db.cbc_reports.insert_one(
        report_document
    )

    created_report = await db.cbc_reports.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": (
            "CBC report generated successfully "
            "using dummy processing"
        ),

        "report": report_to_response(
            created_report
        )
    }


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

    await db.cbc_reports.delete_one({
        "_id": ObjectId(report_id)
    })

    return {
        "message": "CBC report deleted successfully"
    }