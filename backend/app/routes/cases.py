from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from bson import ObjectId
from datetime import datetime, timezone

from app.database.mongodb import get_database
from app.core.security import get_current_user_id

from app.services.permission_service import user_has_permission
from app.core.permissions import PERMISSION_CASE_ARCHIVE_PUBLISH


router = APIRouter(
    prefix="/cases",
    tags=["Case Archive"]
)


# ============================================================
# VALIDATION SETTINGS
# ============================================================

# For now, a case becomes validated when it reaches 3 likes.
VALIDATION_THRESHOLD = 3


# ============================================================
# REQUEST MODELS
# ============================================================

class CaseCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    diagnosis: str = Field(..., min_length=1)
    explanation: str = Field(..., min_length=1)
    images: list[str] = []


class CaseUpdateRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    diagnosis: str | None = None
    explanation: str | None = None
    images: list[str] | None = None


# ============================================================
# AUTHOR HELPER
# ============================================================

async def get_author_info(author_id: ObjectId):
    db = get_database()

    author = await db.users.find_one({
        "_id": author_id
    })

    if not author:
        return {
            "author_name": None,
            "author_department": None
        }

    author_name = author.get("name")
    author_department = None

    department_id = author.get("department_id")

    if department_id:
        department = await db.departments.find_one({
            "_id": department_id
        })

        if department:
            author_department = department.get("name")

    return {
        "author_name": author_name,
        "author_department": author_department
    }


# ============================================================
# CASE RESPONSE HELPER
# ============================================================

async def case_to_response(
    case,
    current_user_id: str
):
    db = get_database()

    # --------------------------------------------------------
    # AUTHOR INFO
    # --------------------------------------------------------

    author_info = await get_author_info(
        case["author_id"]
    )

    # --------------------------------------------------------
    # CURRENT USER LIKE STATUS
    # --------------------------------------------------------

    liked_by_me = False

    if ObjectId.is_valid(current_user_id):
        existing_like = await db.case_votes.find_one({
            "case_id": case["_id"],
            "user_id": ObjectId(current_user_id)
        })

        liked_by_me = existing_like is not None

    # --------------------------------------------------------
    # CURRENT USER SAVE STATUS
    # --------------------------------------------------------

    saved_by_me = False

    if ObjectId.is_valid(current_user_id):
        existing_save = await db.saved_cases.find_one({
            "case_id": case["_id"],
            "user_id": ObjectId(current_user_id)
        })

        saved_by_me = existing_save is not None

    # --------------------------------------------------------
    # FINAL RESPONSE
    # --------------------------------------------------------

    return {
        "id": str(case["_id"]),

        "author_id": str(case["author_id"]),
        "author_name": author_info["author_name"],
        "author_department": author_info[
            "author_department"
        ],

        "title": case.get("title"),
        "description": case.get("description"),
        "diagnosis": case.get("diagnosis"),
        "explanation": case.get("explanation"),

        "images": case.get("images", []),

        "status": case.get(
            "status",
            "pending"
        ),

        "likes_count": case.get(
            "likes_count",
            0
        ),

        "share_count": case.get(
            "share_count",
            0
        ),

        "liked_by_me": liked_by_me,
        "saved_by_me": saved_by_me,

        "is_promoted_to_learning": case.get(
            "is_promoted_to_learning",
            False
        ),

        "created_at": case.get("created_at"),
        "updated_at": case.get("updated_at")
    }


# ============================================================
# VALIDATION HELPER
# ============================================================

async def update_case_validation_status(
    case_id: ObjectId
):
    """
    Update case status according to likes_count.

    likes_count >= VALIDATION_THRESHOLD
        -> validated

    likes_count < VALIDATION_THRESHOLD
        -> pending
    """

    db = get_database()

    case = await db.case_archive.find_one({
        "_id": case_id
    })

    if not case:
        return None

    likes_count = case.get(
        "likes_count",
        0
    )

    new_status = (
        "validated"
        if likes_count >= VALIDATION_THRESHOLD
        else "pending"
    )

    await db.case_archive.update_one(
        {
            "_id": case_id
        },
        {
            "$set": {
                "status": new_status,
                "updated_at": datetime.now(
                    timezone.utc
                )
            }
        }
    )

    return new_status


# ============================================================
# 1. GET GLOBAL CASE FEED
# ============================================================
# Every authenticated user sees every case.
# Pending and validated cases are both visible.
# ============================================================

@router.get("")
async def get_cases(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    cases = await db.case_archive.find({}).sort(
        "created_at",
        -1
    ).to_list(length=100)

    response_cases = []

    for case in cases:
        response_cases.append(
            await case_to_response(
                case,
                user_id
            )
        )

    return {
        "cases": response_cases
    }


# ============================================================
# 2. GET MY CASES
# ============================================================
# IMPORTANT:
# Keep static routes before /{case_id}
# ============================================================

@router.get("/my")
async def get_my_cases(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    cases = await db.case_archive.find({
        "author_id": ObjectId(user_id)
    }).sort(
        "created_at",
        -1
    ).to_list(length=100)

    response_cases = []

    for case in cases:
        response_cases.append(
            await case_to_response(
                case,
                user_id
            )
        )

    return {
        "cases": response_cases
    }


# ============================================================
# 3. GET SAVED CASES
# ============================================================

@router.get("/saved")
async def get_saved_cases(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    saved_records = await db.saved_cases.find({
        "user_id": ObjectId(user_id)
    }).sort(
        "saved_at",
        -1
    ).to_list(length=100)

    if not saved_records:
        return {
            "cases": []
        }

    case_ids = [
        record["case_id"]
        for record in saved_records
    ]

    cases = await db.case_archive.find({
        "_id": {
            "$in": case_ids
        }
    }).to_list(length=100)

    case_map = {
        str(case["_id"]): case
        for case in cases
    }

    response_cases = []

    for record in saved_records:
        case = case_map.get(
            str(record["case_id"])
        )

        if case:
            response_cases.append(
                await case_to_response(
                    case,
                    user_id
                )
            )

    return {
        "cases": response_cases
    }


# ============================================================
# 4. GET SINGLE CASE
# ============================================================

@router.get("/{case_id}")
async def get_case(
    case_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(case_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid case ID"
        )

    case = await db.case_archive.find_one({
        "_id": ObjectId(case_id)
    })

    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    return {
        "case": await case_to_response(
            case,
            user_id
        )
    }


# ============================================================
# 5. CREATE CASE / SOLVED CASE POST
# ============================================================
#
# organization_members is the source of truth for the user's
# current institutional role.
#
# Only users whose CURRENT institutional role has the
# case_archive_publish permission can create a case.
#
# user_has_permission() also synchronizes the users document
# with the current organization_members data.
# ============================================================

@router.post("")
async def create_case(
    data: CaseCreateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # 1. Validate authenticated user ID
    # --------------------------------------------------------

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user_object_id = ObjectId(user_id)

    # --------------------------------------------------------
    # 2. Load current user
    # --------------------------------------------------------

    user = await db.users.find_one({
        "_id": user_object_id
    })

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    # --------------------------------------------------------
    # 3. Check CURRENT institutional permission
    # --------------------------------------------------------
    #
    # user_has_permission():
    #
    # organization_members
    #        ↓
    # current role / department / status
    #        ↓
    # synchronize users
    #        ↓
    # role_permissions
    #        ↓
    # allow / deny
    # --------------------------------------------------------

    can_publish_case = await user_has_permission(
        user=user,
        permission=PERMISSION_CASE_ARCHIVE_PUBLISH,
    )

    if not can_publish_case:
        raise HTTPException(
            status_code=403,
            detail=(
                "Your current institutional role does not "
                "have permission to publish cases"
            )
        )

    # --------------------------------------------------------
    # 4. Create case
    # --------------------------------------------------------

    now = datetime.now(timezone.utc)

    case = {
        "author_id": user_object_id,

        "title": data.title,
        "description": data.description,
        "diagnosis": data.diagnosis,
        "explanation": data.explanation,

        "images": data.images,

        # New posts are immediately visible,
        # but start as unvalidated.
        "status": "pending",

        "likes_count": 0,
        "share_count": 0,

        "is_promoted_to_learning": False,

        "created_at": now,
        "updated_at": now
    }

    result = await db.case_archive.insert_one(
        case
    )

    created_case = await db.case_archive.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": "Case created successfully",
        "case": await case_to_response(
            created_case,
            user_id
        )
    }


# ============================================================
# 6. UPDATE OWN CASE
# ============================================================

@router.put("/{case_id}")
async def update_case(
    case_id: str,
    data: CaseUpdateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(case_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid case ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    case = await db.case_archive.find_one({
        "_id": ObjectId(case_id)
    })

    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    if str(case["author_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only update your own cases"
        )

    update_data = {}

    if data.title is not None:
        update_data["title"] = data.title

    if data.description is not None:
        update_data["description"] = data.description

    if data.diagnosis is not None:
        update_data["diagnosis"] = data.diagnosis

    if data.explanation is not None:
        update_data["explanation"] = data.explanation

    if data.images is not None:
        update_data["images"] = data.images

    if not update_data:
        raise HTTPException(
            status_code=400,
            detail="No case data provided"
        )

    update_data["updated_at"] = datetime.now(
        timezone.utc
    )

    await db.case_archive.update_one(
        {
            "_id": ObjectId(case_id)
        },
        {
            "$set": update_data
        }
    )

    updated_case = await db.case_archive.find_one({
        "_id": ObjectId(case_id)
    })

    return {
        "message": "Case updated successfully",
        "case": await case_to_response(
            updated_case,
            user_id
        )
    }


# ============================================================
# 7. DELETE OWN CASE
# ============================================================

@router.delete("/{case_id}")
async def delete_case(
    case_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(case_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid case ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    case = await db.case_archive.find_one({
        "_id": ObjectId(case_id)
    })

    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    if str(case["author_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only delete your own cases"
        )

    case_object_id = ObjectId(case_id)

    # Delete case
    await db.case_archive.delete_one({
        "_id": case_object_id
    })

    # Delete all likes
    await db.case_votes.delete_many({
        "case_id": case_object_id
    })

    # Delete saved references
    await db.saved_cases.delete_many({
        "case_id": case_object_id
    })

    return {
        "message": "Case deleted successfully"
    }


# ============================================================
# 8. LIKE / UNLIKE CASE
# ============================================================
# Any authenticated registered user can like.
#
# case_votes is currently reused as the case-like
# relationship collection.
#
# Validation:
# 3 or more likes -> validated
# below 3 likes -> pending
# ============================================================

@router.post("/{case_id}/like")
async def like_case(
    case_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(case_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid case ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    case_object_id = ObjectId(case_id)
    user_object_id = ObjectId(user_id)

    case = await db.case_archive.find_one({
        "_id": case_object_id
    })

    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    existing_like = await db.case_votes.find_one({
        "case_id": case_object_id,
        "user_id": user_object_id
    })

    # ========================================================
    # ALREADY LIKED -> UNLIKE
    # ========================================================

    if existing_like:

        await db.case_votes.delete_one({
            "_id": existing_like["_id"]
        })

        current_likes = case.get(
            "likes_count",
            0
        )

        # Prevent negative like counts
        if current_likes > 0:
            await db.case_archive.update_one(
                {
                    "_id": case_object_id
                },
                {
                    "$inc": {
                        "likes_count": -1
                    }
                }
            )

        # Update pending/validated status
        new_status = await update_case_validation_status(
            case_object_id
        )

        updated_case = await db.case_archive.find_one({
            "_id": case_object_id
        })

        return {
            "message": "Case unliked successfully",
            "liked": False,
            "likes_count": updated_case.get(
                "likes_count",
                0
            ),
            "status": new_status
        }

    # ========================================================
    # NOT LIKED -> LIKE
    # ========================================================

    await db.case_votes.insert_one({
        "case_id": case_object_id,
        "user_id": user_object_id,
        "created_at": datetime.now(
            timezone.utc
        )
    })

    await db.case_archive.update_one(
        {
            "_id": case_object_id
        },
        {
            "$inc": {
                "likes_count": 1
            }
        }
    )

    # Update pending/validated status
    new_status = await update_case_validation_status(
        case_object_id
    )

    updated_case = await db.case_archive.find_one({
        "_id": case_object_id
    })

    return {
        "message": "Case liked successfully",
        "liked": True,
        "likes_count": updated_case.get(
            "likes_count",
            0
        ),
        "status": new_status
    }


# ============================================================
# 9. SAVE / UNSAVE CASE
# ============================================================

@router.post("/{case_id}/save")
async def save_case(
    case_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(case_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid case ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    case_object_id = ObjectId(case_id)
    user_object_id = ObjectId(user_id)

    case = await db.case_archive.find_one({
        "_id": case_object_id
    })

    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    existing_save = await db.saved_cases.find_one({
        "case_id": case_object_id,
        "user_id": user_object_id
    })

    # ========================================================
    # ALREADY SAVED -> UNSAVE
    # ========================================================

    if existing_save:

        await db.saved_cases.delete_one({
            "_id": existing_save["_id"]
        })

        return {
            "message": "Case removed from saved cases",
            "saved": False
        }

    # ========================================================
    # NOT SAVED -> SAVE
    # ========================================================

    await db.saved_cases.insert_one({
        "case_id": case_object_id,
        "user_id": user_object_id,
        "saved_at": datetime.now(
            timezone.utc
        )
    })

    return {
        "message": "Case saved successfully",
        "saved": True
    }