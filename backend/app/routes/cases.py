from fastapi import APIRouter, Depends, HTTPException
from fastapi import File, Query, Response, UploadFile
from pydantic import BaseModel, Field, field_validator, model_validator
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timezone
import logging
import re
from urllib.parse import quote

from app.database.mongodb import get_database
from app.core.security import get_current_user_id

from app.services.permission_service import user_has_permission
from app.core.permissions import PERMISSION_CASE_ARCHIVE_PUBLISH
from app.services.case_attachment_storage import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_CASE,
    MAX_FILES_PER_UPLOAD,
    MAX_UPLOAD_BYTES,
    delete_case_attachment_file,
    mark_cleanup_pending,
    read_case_attachment,
    rollback_case_attachment_uploads,
    save_case_attachment,
    set_case_attachment_state,
    validate_case_attachment,
)
from gridfs.errors import NoFile


router = APIRouter(
    prefix="/cases",
    tags=["Case Archive"]
)


CASE_CATEGORIES = {
    "CBC Interpretation",
    "Peripheral Blood Film",
    "Bone Marrow",
    "Coagulation",
    "Specialized Hematology",
    "Other",
}
logger = logging.getLogger(__name__)


# ============================================================
# REQUEST MODELS
# ============================================================

class CaseCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    # diagnosis remains optional for compatibility with the new free-text form.
    diagnosis: str | None = None
    # explanation is the existing API/storage field used for conclusion/learning points.
    explanation: str = Field(..., min_length=1)
    # Default preserves compatibility with clients that predate categories.
    category: str = "CBC Interpretation"
    custom_category: str | None = None
    images: list[str] = Field(default_factory=list)

    @field_validator("title", "description", "explanation")
    @classmethod
    def require_non_whitespace(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("This field cannot be blank")
        return value

    @field_validator("diagnosis", "custom_category")
    @classmethod
    def trim_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str) -> str:
        value = value.strip()
        if value not in CASE_CATEGORIES:
            raise ValueError("Choose a valid case category")
        return value

    @model_validator(mode="after")
    def require_custom_category_for_other(self):
        if self.category == "Other" and not self.custom_category:
            raise ValueError("A custom category is required when category is Other")
        if self.category != "Other":
            self.custom_category = None
        return self


class CaseUpdateRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    diagnosis: str | None = None
    explanation: str | None = None
    category: str | None = None
    custom_category: str | None = None
    images: list[str] | None = None

    @field_validator("title", "description", "explanation")
    @classmethod
    def require_non_whitespace(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("This field cannot be blank")
        return value

    @field_validator("diagnosis", "custom_category")
    @classmethod
    def trim_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value not in CASE_CATEGORIES:
            raise ValueError("Choose a valid case category")
        return value


class CaseCommentRequest(BaseModel):
    content: str = Field(..., min_length=1)

    @field_validator("content")
    @classmethod
    def require_non_whitespace(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Comment cannot be blank")
        return value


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


def ensure_case_comment_access(case, user_id: str):
    if case.get("status") != "published" and str(case["author_id"]) != user_id:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )


async def case_comment_to_response(comment, current_user_id: str):
    db = get_database()
    author_info = await get_author_info(comment["user_id"])
    likes_query = {"comment_id": comment["_id"]}
    likes_count = await db.case_comment_likes.count_documents(likes_query)
    liked_by_me = False

    if ObjectId.is_valid(current_user_id):
        liked_by_me = await db.case_comment_likes.find_one({
            **likes_query,
            "user_id": ObjectId(current_user_id)
        }) is not None

    return {
        "id": str(comment["_id"]),
        "case_id": str(comment["case_id"]),
        "user_id": str(comment["user_id"]),
        "author_name": author_info["author_name"],
        "author_department": author_info["author_department"],
        "content": comment["content"],
        "parent_comment_id": (
            str(comment["parent_comment_id"])
            if comment.get("parent_comment_id")
            else None
        ),
        "likes_count": likes_count,
        "liked_by_me": liked_by_me,
        "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at"),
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
    saves_count = await db.saved_cases.count_documents({
        "case_id": case["_id"]
    })
    comments_count = await db.case_comments.count_documents({
        "case_id": case["_id"]
    })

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
        "category": case.get("category"),
        "custom_category": case.get("custom_category"),

        "images": case.get("images", []),

        "attachments": [
            {
                "id": attachment["id"],
                "filename": attachment["filename"],
                "content_type": attachment["content_type"],
                "size": attachment["size"],
                "created_at": attachment.get("created_at"),
                "url": f"/cases/{case['_id']}/attachments/{attachment['id']}",
            }
            for attachment in case.get("attachments", [])
            if all(key in attachment for key in ("id", "filename", "content_type", "size"))
        ],

        "status": case.get(
            "status",
            "pending"
        ),

        "likes_count": case.get(
            "likes_count",
            0
        ),
        "saves_count": saves_count,
        "comments_count": comments_count,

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
# 1. GET GLOBAL CASE FEED
# ============================================================
# Explore only shows published cases.
# ============================================================

@router.get("")
async def get_cases(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    cases = await db.case_archive.find({"status": "published"}).sort(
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


async def get_case_and_attachment(db, case_id: str, attachment_id: str):
    if not ObjectId.is_valid(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    if not ObjectId.is_valid(attachment_id):
        raise HTTPException(status_code=400, detail="Invalid attachment ID")

    case = await db.case_archive.find_one({"_id": ObjectId(case_id)})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")

    attachment = next(
        (item for item in case.get("attachments", []) if item.get("id") == attachment_id),
        None,
    )
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")
    return case, attachment


@router.get("/{case_id}/attachments/{attachment_id}")
async def get_case_attachment(
    case_id: str,
    attachment_id: str,
    download: bool = Query(False),
    user_id: str = Depends(get_current_user_id),
):
    # Case detail is available to authenticated users; check the case reference
    # before reading GridFS so a file ID alone never grants access.
    del user_id
    db = get_database()
    _, attachment = await get_case_and_attachment(db, case_id, attachment_id)
    file_id = attachment.get("file_id")
    if not isinstance(file_id, ObjectId):
        raise HTTPException(status_code=404, detail="Attachment not found")

    try:
        data = await read_case_attachment(db, file_id)
    except NoFile as exc:
        raise HTTPException(status_code=404, detail="Attachment not found") from exc

    safe_name = re.sub(r"[\r\n\"\\]", "_", attachment["filename"])
    disposition = "attachment" if download else "inline"
    fallback_name = re.sub(r"[^A-Za-z0-9._ -]", "_", safe_name) or "attachment"
    content_disposition = (
        f"{disposition}; filename=\"{fallback_name}\"; "
        f"filename*=UTF-8''{quote(attachment['filename'])}"
    )
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Disposition": content_disposition,
        "X-Content-Type-Options": "nosniff",
    }
    if attachment["content_type"] == "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"
    return Response(data, media_type=attachment["content_type"], headers=headers)


@router.post("/{case_id}/attachments")
async def upload_case_attachments(
    case_id: str,
    attachments: list[UploadFile] = File(...),
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    if not ObjectId.is_valid(case_id):
        raise HTTPException(status_code=400, detail="Invalid case ID")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    if not attachments:
        raise HTTPException(status_code=400, detail="Select at least one attachment")
    if len(attachments) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(status_code=413, detail="Upload no more than 10 files at once")

    case_object_id = ObjectId(case_id)
    author_object_id = ObjectId(user_id)
    case = await db.case_archive.find_one({"_id": case_object_id})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if case.get("author_id") != author_object_id:
        raise HTTPException(status_code=403, detail="Only the case author can add attachments")

    current_count = len(case.get("attachments", []))
    if current_count + len(attachments) > MAX_ATTACHMENTS_PER_CASE:
        raise HTTPException(status_code=413, detail="A case can have no more than 10 attachments")

    total_bytes = 0
    uploaded_file_ids = []
    attachment_records = []
    try:
        for upload in attachments:
            data = await upload.read(MAX_ATTACHMENT_BYTES + 1)
            if not data:
                raise HTTPException(status_code=400, detail="An attachment is empty")
            if len(data) > MAX_ATTACHMENT_BYTES:
                raise HTTPException(status_code=413, detail="Each attachment must be no larger than 10 MiB")
            total_bytes += len(data)
            if total_bytes > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="The total upload must be no larger than 50 MiB")

            validated = validate_case_attachment(upload.filename, upload.content_type, data)
            attachment_id = str(ObjectId())
            file_id = await save_case_attachment(
                db,
                case_id=case_object_id,
                author_id=author_object_id,
                attachment_id=attachment_id,
                filename=validated["filename"],
                extension=validated["extension"],
                content_type=validated["content_type"],
                data=data,
            )
            uploaded_file_ids.append(file_id)
            attachment_records.append({
                "id": attachment_id,
                "file_id": file_id,
                "filename": validated["filename"],
                "content_type": validated["content_type"],
                "size": len(data),
                "created_at": datetime.now(timezone.utc),
            })

        result = await db.case_archive.update_one(
            {
                "_id": case_object_id,
                "author_id": author_object_id,
                "$expr": {
                    "$lte": [
                        {"$size": {"$ifNull": ["$attachments", []]}},
                        MAX_ATTACHMENTS_PER_CASE - len(attachment_records),
                    ]
                },
            },
            {
                "$push": {"attachments": {"$each": attachment_records}},
                "$set": {"updated_at": datetime.now(timezone.utc)},
            },
        )
        if not result.modified_count:
            current_case = await db.case_archive.find_one({"_id": case_object_id})
            if not current_case:
                raise HTTPException(status_code=404, detail="Case not found")
            if current_case.get("author_id") != author_object_id:
                raise HTTPException(status_code=403, detail="Only the case author can add attachments")
            raise HTTPException(status_code=409, detail="The case attachment limit was reached")
    except Exception:
        # A database timeout can happen after MongoDB committed the metadata
        # update. Never delete a GridFS file until we have checked whether the
        # case now references it. If that check is unavailable, leave staged
        # files for the bounded startup recovery job.
        try:
            current_case = await db.case_archive.find_one({"_id": case_object_id})
            referenced_file_ids = {
                item.get("file_id")
                for item in (current_case or {}).get("attachments", [])
            }
            unreferenced_ids = [
                file_id for file_id in uploaded_file_ids if file_id not in referenced_file_ids
            ]
            await rollback_case_attachment_uploads(db, unreferenced_ids)
        except Exception:
            logger.exception("Could not verify Case Archive upload rollback; staged files are retained")
        raise
    finally:
        for upload in attachments:
            await upload.close()

    for file_id in uploaded_file_ids:
        try:
            await set_case_attachment_state(db, file_id, "attached")
        except Exception:
            # The staged record remains recoverable by the startup cleanup pass.
            logger.exception("Could not finalize Case Archive attachment %s", file_id)

    updated_case = await db.case_archive.find_one({"_id": case_object_id})
    return {
        "message": "Case attachments uploaded successfully",
        "case": await case_to_response(updated_case, user_id),
    }


@router.delete("/{case_id}/attachments/{attachment_id}")
async def remove_case_attachment(
    case_id: str,
    attachment_id: str,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    case, attachment = await get_case_and_attachment(db, case_id, attachment_id)
    author_object_id = ObjectId(user_id)
    if case.get("author_id") != author_object_id:
        raise HTTPException(status_code=403, detail="Only the case author can remove attachments")

    file_id = attachment.get("file_id")
    if isinstance(file_id, ObjectId):
        await set_case_attachment_state(db, file_id, "cleanup_pending")

    result = await db.case_archive.update_one(
        {
            "_id": case["_id"],
            "author_id": author_object_id,
            "attachments.id": attachment_id,
        },
        {
            "$pull": {"attachments": {"id": attachment_id}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    if not result.modified_count:
        if isinstance(file_id, ObjectId):
            await set_case_attachment_state(db, file_id, "attached")
        raise HTTPException(status_code=409, detail="Attachment changed; refresh the case and try again")

    cleanup_pending = False
    if isinstance(file_id, ObjectId):
        try:
            await delete_case_attachment_file(db, file_id)
        except Exception:
            cleanup_pending = True
            logger.exception("Removed attachment %s from case; GridFS cleanup is pending", attachment_id)

    return {
        "message": "Case attachment removed",
        "cleanup_pending": cleanup_pending,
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
        "category": data.category,
        "custom_category": data.custom_category,

        "images": data.images,

        "status": "published",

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

    # An explicit null means the author cleared the optional diagnosis. A
    # missing field remains a partial update and preserves older records.
    if "diagnosis" in data.model_fields_set:
        update_data["diagnosis"] = data.diagnosis

    if data.explanation is not None:
        update_data["explanation"] = data.explanation

    if data.category is not None:
        update_data["category"] = data.category

    if data.custom_category is not None:
        update_data["custom_category"] = data.custom_category

    resulting_category = update_data.get("category", case.get("category"))
    resulting_custom_category = update_data.get(
        "custom_category", case.get("custom_category")
    )
    if resulting_category == "Other" and not resulting_custom_category:
        raise HTTPException(
            status_code=422,
            detail="A custom category is required when category is Other",
        )
    if resulting_category and resulting_category != "Other":
        update_data["custom_category"] = None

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

    attachment_file_ids = [
        attachment.get("file_id")
        for attachment in case.get("attachments", [])
        if isinstance(attachment.get("file_id"), ObjectId)
    ]
    # Mark files before removing their database references. If a later step
    # fails, startup recovery sees that the case still references the file and
    # restores it; after case deletion it retries cleanup.
    for file_id in attachment_file_ids:
        await set_case_attachment_state(db, file_id, "cleanup_pending")

    # Delete case
    await db.case_archive.delete_one({
        "_id": case_object_id
    })

    # Include files staged concurrently after the initial case read. A racing
    # upload either appears here or fails its conditional case update and is
    # handled by upload rollback/startup recovery.
    cleanup_scan_failed = False
    try:
        stored_files = await db["case_attachments.files"].find(
            {"metadata.case_id": case_object_id}
        ).to_list(length=100)
        known_ids = set(attachment_file_ids)
        attachment_file_ids.extend(
            stored_file["_id"]
            for stored_file in stored_files
            if stored_file.get("_id") not in known_ids
        )
    except Exception:
        cleanup_scan_failed = True
        logger.exception(
            "Could not scan staged Case Archive files while deleting case %s; startup recovery will retry",
            case_id,
        )
        # Unknown files remain staged, so stale-upload startup recovery can
        # find and remove them after confirming the case no longer exists.
    for file_id in attachment_file_ids:
        try:
            await set_case_attachment_state(db, file_id, "cleanup_pending")
        except Exception:
            cleanup_scan_failed = True
            logger.exception("Could not mark Case Archive attachment %s for cleanup", file_id)

    # Delete all likes
    await db.case_votes.delete_many({
        "case_id": case_object_id
    })

    # Delete saved references
    await db.saved_cases.delete_many({
        "case_id": case_object_id
    })

    # Delete comments and their likes with the case.
    await db.case_comments.delete_many({"case_id": case_object_id})
    await db.case_comment_likes.delete_many({"case_id": case_object_id})

    # Private review content is case-scoped and is removed when its case is
    # deleted; it is never retained as an orphaned conversation.
    review_records = await db.case_reviews.find(
        {"case_id": case_object_id}, {"_id": 1}
    ).to_list(length=1000)
    review_ids = [record["_id"] for record in review_records]
    if review_ids:
        await db.case_review_messages.delete_many({"review_id": {"$in": review_ids}})
    await db.case_reviews.delete_many({"case_id": case_object_id})
    if review_ids:
        # Drain messages inserted by a sender that passed participant checks
        # immediately before the conversations were removed.
        await db.case_review_messages.delete_many({"review_id": {"$in": review_ids}})

    cleanup_pending = int(cleanup_scan_failed)
    for file_id in attachment_file_ids:
        try:
            await delete_case_attachment_file(db, file_id)
        except Exception:
            cleanup_pending += 1
            await mark_cleanup_pending(db, file_id)
            logger.exception("Case %s was deleted; attachment cleanup remains pending", case_id)

    return {
        "message": "Case deleted successfully",
        "cleanup_pending": cleanup_pending > 0,
        "cleanup_pending_count": cleanup_pending,
    }


# ============================================================
# 8. LIKE / UNLIKE CASE
# ============================================================
# Any authenticated registered user can like.
#
# case_votes is currently reused as the case-like
# relationship collection.
#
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
        delete_result = await db.case_votes.delete_one({
            "_id": existing_like["_id"]
        })
        if delete_result.deleted_count:
            count_update = await db.case_archive.update_one(
                {"_id": case_object_id, "likes_count": {"$gt": 0}},
                {"$inc": {"likes_count": -1}},
            )
            if not count_update.modified_count:
                # Repair a stale legacy counter without allowing it to go negative.
                actual_count = await db.case_votes.count_documents({"case_id": case_object_id})
                await db.case_archive.update_one(
                    {"_id": case_object_id},
                    {"$set": {"likes_count": actual_count}},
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
            "status": updated_case.get("status")
        }

    # ========================================================
    # NOT LIKED -> LIKE
    # ========================================================

    try:
        await db.case_votes.insert_one({
            "case_id": case_object_id,
            "user_id": user_object_id,
            "created_at": datetime.now(timezone.utc),
        })
    except DuplicateKeyError:
        # A concurrent request already created this user's unique vote.
        updated_case = await db.case_archive.find_one({"_id": case_object_id})
        return {
            "message": "Case liked successfully",
            "liked": True,
            "likes_count": updated_case.get("likes_count", 0),
            "status": updated_case.get("status"),
        }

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
        "status": updated_case.get("status")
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
            "saved": False,
            "saves_count": await db.saved_cases.count_documents({
                "case_id": case_object_id
            })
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
        "saved": True,
        "saves_count": await db.saved_cases.count_documents({
            "case_id": case_object_id
        })
    }


async def get_case_for_comments(db, case_id: str, user_id: str):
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

    case = await db.case_archive.find_one({"_id": ObjectId(case_id)})
    if not case:
        raise HTTPException(
            status_code=404,
            detail="Case not found"
        )

    ensure_case_comment_access(case, user_id)
    return case


@router.get("/{case_id}/comments")
async def get_case_comments(
    case_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()
    case = await get_case_for_comments(db, case_id, user_id)
    comments = await db.case_comments.find({
        "case_id": case["_id"]
    }).sort(
        "created_at",
        1
    ).to_list(length=None)

    return {
        "comments": [
            await case_comment_to_response(comment, user_id)
            for comment in comments
        ]
    }


@router.post("/{case_id}/comments")
async def add_case_comment(
    case_id: str,
    data: CaseCommentRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()
    case = await get_case_for_comments(db, case_id, user_id)
    now = datetime.now(timezone.utc)
    comment = {
        "case_id": case["_id"],
        "user_id": ObjectId(user_id),
        "content": data.content,
        "parent_comment_id": None,
        "created_at": now,
        "updated_at": now,
    }
    result = await db.case_comments.insert_one(comment)
    created_comment = await db.case_comments.find_one({"_id": result.inserted_id})
    return {
        "comment": await case_comment_to_response(created_comment, user_id)
    }


@router.post("/{case_id}/comments/{comment_id}/reply")
async def reply_to_case_comment(
    case_id: str,
    comment_id: str,
    data: CaseCommentRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()
    case = await get_case_for_comments(db, case_id, user_id)
    if not ObjectId.is_valid(comment_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid comment ID"
        )

    parent = await db.case_comments.find_one({
        "_id": ObjectId(comment_id),
        "case_id": case["_id"],
    })
    if not parent:
        raise HTTPException(
            status_code=404,
            detail="Comment not found"
        )

    now = datetime.now(timezone.utc)
    reply = {
        "case_id": case["_id"],
        "user_id": ObjectId(user_id),
        "content": data.content,
        "parent_comment_id": parent["_id"],
        "created_at": now,
        "updated_at": now,
    }
    result = await db.case_comments.insert_one(reply)
    created_reply = await db.case_comments.find_one({"_id": result.inserted_id})
    return {
        "comment": await case_comment_to_response(created_reply, user_id)
    }


@router.post("/{case_id}/comments/{comment_id}/like")
async def toggle_case_comment_like(
    case_id: str,
    comment_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()
    case = await get_case_for_comments(db, case_id, user_id)
    if not ObjectId.is_valid(comment_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid comment ID"
        )

    comment_object_id = ObjectId(comment_id)
    comment = await db.case_comments.find_one({
        "_id": comment_object_id,
        "case_id": case["_id"],
    })
    if not comment:
        raise HTTPException(
            status_code=404,
            detail="Comment not found"
        )

    like_query = {
        "case_id": case["_id"],
        "comment_id": comment_object_id,
        "user_id": ObjectId(user_id),
    }
    existing_like = await db.case_comment_likes.find_one(like_query)
    if existing_like:
        await db.case_comment_likes.delete_one({"_id": existing_like["_id"]})
        liked = False
    else:
        try:
            await db.case_comment_likes.insert_one({
                **like_query,
                "created_at": datetime.now(timezone.utc),
            })
        except DuplicateKeyError:
            pass
        liked = True

    return {
        "liked": liked,
        "likes_count": await db.case_comment_likes.count_documents({
            "comment_id": comment_object_id
        }),
    }
