from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel, Field
from bson import ObjectId
from datetime import datetime, timezone
import logging
import re
from urllib.parse import quote
from gridfs.errors import NoFile

from app.database.mongodb import get_database
from app.core.security import get_current_user_id
from app.services.case_attachment_storage import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_CASE,
    MAX_FILES_PER_UPLOAD,
    MAX_UPLOAD_BYTES,
    validate_case_attachment,
)
from app.services.challenge_attachment_storage import (
    delete_challenge_attachment_file,
    read_challenge_attachment,
    rollback_challenge_attachment_uploads,
    save_challenge_attachment,
    set_challenge_attachment_state,
)


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/challenges",
    tags=["Challenges / Discussion"]
)


# ============================================================
# REQUEST MODELS
# ============================================================

class ChallengeCreateRequest(BaseModel):
    title: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    images: list[str] = []
    documents: list[str] = []


class ChallengeUpdateRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    images: list[str] | None = None
    documents: list[str] | None = None


class CommentCreateRequest(BaseModel):
    content: str = Field(..., min_length=1)


class ReplyCreateRequest(BaseModel):
    content: str = Field(..., min_length=1)


# ============================================================
# HELPERS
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


async def challenge_to_response(
    challenge,
    current_user_id: str
):
    db = get_database()

    author_info = await get_author_info(
        challenge["author_id"]
    )

    saved_by_me = False

    if ObjectId.is_valid(current_user_id):
        existing_save = await db.saved_challenges.find_one({
            "challenge_id": challenge["_id"],
            "user_id": ObjectId(current_user_id)
        })

        saved_by_me = existing_save is not None

    return {
        "id": str(challenge["_id"]),

        "author_id": str(challenge["author_id"]),
        "author_name": author_info["author_name"],
        "author_department": author_info[
            "author_department"
        ],

        "title": challenge["title"],
        "description": challenge["description"],

        "images": challenge.get("images", []),
        "documents": challenge.get(
            "documents",
            []
        ),
        "attachments": [
            {
                "id": attachment["id"],
                "filename": attachment["filename"],
                "content_type": attachment["content_type"],
                "size": attachment["size"],
                "created_at": attachment.get("created_at"),
                "url": f"/challenges/{challenge['_id']}/attachments/{attachment['id']}",
            }
            for attachment in challenge.get("attachments", [])
            if all(key in attachment for key in ("id", "filename", "content_type", "size"))
        ],

        "comments_count": challenge.get(
            "comments_count",
            0
        ),

        "saved_by_me": saved_by_me,

        "created_at": challenge.get("created_at"),
        "updated_at": challenge.get("updated_at")
    }


async def comment_to_response(comment):
    author_info = await get_author_info(
        comment["user_id"]
    )

    return {
        "id": str(comment["_id"]),

        "challenge_id": str(
            comment["challenge_id"]
        ),

        "user_id": str(comment["user_id"]),

        "author_name": author_info["author_name"],
        "author_department": author_info[
            "author_department"
        ],

        "content": comment["content"],

        "parent_comment_id": (
            str(comment["parent_comment_id"])
            if comment.get("parent_comment_id")
            else None
        ),

        "created_at": comment.get("created_at"),
        "updated_at": comment.get("updated_at")
    }


# ============================================================
# 1. GET GLOBAL CHALLENGE FEED
# ============================================================

@router.get("")
async def get_challenges(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    challenges = await db.challenges.find({}).sort(
        "created_at",
        -1
    ).to_list(length=100)

    response = []

    for challenge in challenges:
        response.append(
            await challenge_to_response(
                challenge,
                user_id
            )
        )

    return {
        "challenges": response
    }


# ============================================================
# 2. GET MY CHALLENGES
# IMPORTANT:
# Keep static routes before /{challenge_id}
# ============================================================

@router.get("/my")
async def get_my_challenges(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    challenges = await db.challenges.find({
        "author_id": ObjectId(user_id)
    }).sort(
        "created_at",
        -1
    ).to_list(length=100)

    response = []

    for challenge in challenges:
        response.append(
            await challenge_to_response(
                challenge,
                user_id
            )
        )

    return {
        "challenges": response
    }


# ============================================================
# 3. GET SAVED CHALLENGES
# ============================================================

@router.get("/saved")
async def get_saved_challenges(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    saved_records = await db.saved_challenges.find({
        "user_id": ObjectId(user_id)
    }).sort(
        "saved_at",
        -1
    ).to_list(length=100)

    if not saved_records:
        return {
            "challenges": []
        }

    challenge_ids = [
        record["challenge_id"]
        for record in saved_records
    ]

    challenges = await db.challenges.find({
        "_id": {
            "$in": challenge_ids
        }
    }).to_list(length=100)

    challenge_map = {
        str(challenge["_id"]): challenge
        for challenge in challenges
    }

    response = []

    for record in saved_records:
        challenge = challenge_map.get(
            str(record["challenge_id"])
        )

        if challenge:
            response.append(
                await challenge_to_response(
                    challenge,
                    user_id
                )
            )

    return {
        "challenges": response
    }


# ============================================================
# 4. GET SINGLE CHALLENGE
# ============================================================

@router.get("/{challenge_id}")
async def get_challenge(
    challenge_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    return {
        "challenge": await challenge_to_response(
            challenge,
            user_id
        )
    }


@router.get("/{challenge_id}/attachments/{attachment_id}")
async def get_challenge_attachment(
    challenge_id: str,
    attachment_id: str,
    download: bool = Query(False),
    user_id: str = Depends(get_current_user_id),
):
    del user_id
    if not ObjectId.is_valid(challenge_id) or not ObjectId.is_valid(attachment_id):
        raise HTTPException(status_code=400, detail="Invalid challenge attachment ID")
    db = get_database()
    challenge = await db.challenges.find_one({"_id": ObjectId(challenge_id)})
    if not challenge:
        raise HTTPException(status_code=404, detail="Discussion not found")
    attachment = next(
        (item for item in challenge.get("attachments", []) if item.get("id") == attachment_id),
        None,
    )
    if not attachment or not isinstance(attachment.get("file_id"), ObjectId):
        raise HTTPException(status_code=404, detail="Attachment not found")
    try:
        data = await read_challenge_attachment(db, attachment["file_id"])
    except NoFile as exc:
        raise HTTPException(status_code=404, detail="Attachment not found") from exc
    filename = re.sub(r'[\r\n"\\]', "_", attachment["filename"])
    fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", filename) or "attachment"
    disposition = "attachment" if download else "inline"
    headers = {
        "Cache-Control": "private, no-store",
        "Content-Disposition": (
            f"{disposition}; filename=\"{fallback}\"; "
            f"filename*=UTF-8''{quote(attachment['filename'])}"
        ),
        "X-Content-Type-Options": "nosniff",
    }
    if attachment["content_type"] == "application/pdf":
        headers["Content-Security-Policy"] = "sandbox"
    return Response(data, media_type=attachment["content_type"], headers=headers)


@router.post("/{challenge_id}/attachments")
async def upload_challenge_attachments(
    challenge_id: str,
    attachments: list[UploadFile] = File(...),
    user_id: str = Depends(get_current_user_id),
):
    if not ObjectId.is_valid(challenge_id) or not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid discussion or user ID")
    if not attachments:
        raise HTTPException(status_code=400, detail="Select at least one attachment")
    if len(attachments) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(status_code=413, detail="Upload no more than 10 files at once")

    db = get_database()
    challenge_object_id = ObjectId(challenge_id)
    author_object_id = ObjectId(user_id)
    challenge = await db.challenges.find_one({"_id": challenge_object_id})
    if not challenge:
        raise HTTPException(status_code=404, detail="Discussion not found")
    if challenge.get("author_id") != author_object_id:
        raise HTTPException(status_code=403, detail="Only the discussion author can add attachments")
    if len(challenge.get("attachments", [])) + len(attachments) > MAX_ATTACHMENTS_PER_CASE:
        raise HTTPException(status_code=413, detail="A discussion can have no more than 10 attachments")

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
            file_id = await save_challenge_attachment(
                db,
                challenge_id=challenge_object_id,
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

        update_result = await db.challenges.update_one(
            {
                "_id": challenge_object_id,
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
        if not update_result.modified_count:
            raise HTTPException(status_code=409, detail="Discussion attachment limit reached; refresh and try again")
    except Exception:
        try:
            current = await db.challenges.find_one({"_id": challenge_object_id})
            referenced = {
                item.get("file_id") for item in (current or {}).get("attachments", [])
            }
            await rollback_challenge_attachment_uploads(
                db, [file_id for file_id in uploaded_file_ids if file_id not in referenced]
            )
        except Exception:
            logger.exception("Could not verify Discussion upload rollback; staged files are retained")
        raise
    finally:
        for upload in attachments:
            await upload.close()

    for file_id in uploaded_file_ids:
        try:
            await set_challenge_attachment_state(db, file_id, "attached")
        except Exception:
            logger.exception("Could not finalize Discussion attachment %s", file_id)
    updated = await db.challenges.find_one({"_id": challenge_object_id})
    return {
        "message": "Discussion attachments uploaded successfully",
        "challenge": await challenge_to_response(updated, user_id),
    }


@router.delete("/{challenge_id}/attachments/{attachment_id}")
async def remove_challenge_attachment(
    challenge_id: str,
    attachment_id: str,
    user_id: str = Depends(get_current_user_id),
):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(status_code=400, detail="Invalid discussion ID")
    db = get_database()
    challenge = await db.challenges.find_one({"_id": ObjectId(challenge_id)})
    if not challenge:
        raise HTTPException(status_code=404, detail="Discussion not found")
    if challenge.get("author_id") != ObjectId(user_id):
        raise HTTPException(status_code=403, detail="Only the discussion author can remove attachments")
    attachment = next(
        (item for item in challenge.get("attachments", []) if item.get("id") == attachment_id),
        None,
    )
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")
    file_id = attachment.get("file_id")
    if isinstance(file_id, ObjectId):
        await set_challenge_attachment_state(db, file_id, "cleanup_pending")
    result = await db.challenges.update_one(
        {"_id": challenge["_id"], "author_id": ObjectId(user_id), "attachments.id": attachment_id},
        {
            "$pull": {"attachments": {"id": attachment_id}},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    if not result.modified_count:
        if isinstance(file_id, ObjectId):
            await set_challenge_attachment_state(db, file_id, "attached")
        raise HTTPException(status_code=409, detail="Attachment changed; refresh and try again")
    cleanup_pending = False
    if isinstance(file_id, ObjectId):
        try:
            await delete_challenge_attachment_file(db, file_id)
        except Exception:
            cleanup_pending = True
            logger.exception("Discussion attachment %s cleanup is pending", attachment_id)
    return {"message": "Discussion attachment removed", "cleanup_pending": cleanup_pending}


# ============================================================
# 5. CREATE CHALLENGE
# ============================================================

@router.post("")
async def create_challenge(
    data: ChallengeCreateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    now = datetime.now(timezone.utc)

    challenge = {
        "author_id": ObjectId(user_id),

        "title": data.title,
        "description": data.description,

        "images": data.images,
        "documents": data.documents,

        "comments_count": 0,

        "created_at": now,
        "updated_at": now
    }

    result = await db.challenges.insert_one(
        challenge
    )

    created_challenge = await db.challenges.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": "Challenge created successfully",
        "challenge": await challenge_to_response(
            created_challenge,
            user_id
        )
    }


# ============================================================
# 6. UPDATE OWN CHALLENGE
# ============================================================

@router.put("/{challenge_id}")
async def update_challenge(
    challenge_id: str,
    data: ChallengeUpdateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    if str(challenge["author_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only update your own challenges"
        )

    update_data = {}

    if data.title is not None:
        update_data["title"] = data.title

    if data.description is not None:
        update_data["description"] = data.description

    if data.images is not None:
        update_data["images"] = data.images

    if data.documents is not None:
        update_data["documents"] = data.documents

    if not update_data:
        raise HTTPException(
            status_code=400,
            detail="No challenge data provided"
        )

    update_data["updated_at"] = datetime.now(
        timezone.utc
    )

    await db.challenges.update_one(
        {
            "_id": ObjectId(challenge_id)
        },
        {
            "$set": update_data
        }
    )

    updated_challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    return {
        "message": "Challenge updated successfully",
        "challenge": await challenge_to_response(
            updated_challenge,
            user_id
        )
    }


# ============================================================
# 7. DELETE OWN CHALLENGE
# ============================================================

@router.delete("/{challenge_id}")
async def delete_challenge(
    challenge_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    if str(challenge["author_id"]) != user_id:
        raise HTTPException(
            status_code=403,
            detail="You can only delete your own challenges"
        )

    attachment_file_ids = [
        attachment.get("file_id")
        for attachment in challenge.get("attachments", [])
        if isinstance(attachment.get("file_id"), ObjectId)
    ]
    for file_id in attachment_file_ids:
        await set_challenge_attachment_state(db, file_id, "cleanup_pending")
    await db.challenges.delete_one({
        "_id": ObjectId(challenge_id)
    })
    for file_id in attachment_file_ids:
        try:
            await delete_challenge_attachment_file(db, file_id)
        except Exception:
            logger.exception("Discussion attachment %s cleanup is pending", file_id)

    # Delete all comments and replies
    await db.challenge_comments.delete_many({
        "challenge_id": ObjectId(challenge_id)
    })

    # Delete all saved references
    await db.saved_challenges.delete_many({
        "challenge_id": ObjectId(challenge_id)
    })

    return {
        "message": "Challenge deleted successfully"
    }


# ============================================================
# 8. SAVE / UNSAVE CHALLENGE
# ============================================================

@router.post("/{challenge_id}/save")
async def save_challenge(
    challenge_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    existing_save = await db.saved_challenges.find_one({
        "challenge_id": ObjectId(challenge_id),
        "user_id": ObjectId(user_id)
    })

    # Already saved -> unsave
    if existing_save:

        await db.saved_challenges.delete_one({
            "_id": existing_save["_id"]
        })

        return {
            "message": "Challenge removed from saved challenges",
            "saved": False
        }

    # Not saved -> save
    await db.saved_challenges.insert_one({
        "challenge_id": ObjectId(challenge_id),
        "user_id": ObjectId(user_id),
        "saved_at": datetime.now(timezone.utc)
    })

    return {
        "message": "Challenge saved successfully",
        "saved": True
    }


# ============================================================
# 9. GET COMMENTS FOR CHALLENGE
# ============================================================

@router.get("/{challenge_id}/comments")
async def get_challenge_comments(
    challenge_id: str,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    comments = await db.challenge_comments.find({
        "challenge_id": ObjectId(challenge_id)
    }).sort(
        "created_at",
        1
    ).to_list(length=500)

    response = []

    for comment in comments:
        response.append(
            await comment_to_response(comment)
        )

    return {
        "comments": response
    }


# ============================================================
# 10. ADD COMMENT
# ============================================================

@router.post("/{challenge_id}/comments")
async def add_comment(
    challenge_id: str,
    data: CommentCreateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    now = datetime.now(timezone.utc)

    comment = {
        "challenge_id": ObjectId(challenge_id),
        "user_id": ObjectId(user_id),

        "content": data.content,

        # Null means normal comment
        "parent_comment_id": None,

        "created_at": now,
        "updated_at": now
    }

    result = await db.challenge_comments.insert_one(
        comment
    )

    await db.challenges.update_one(
        {
            "_id": ObjectId(challenge_id)
        },
        {
            "$inc": {
                "comments_count": 1
            }
        }
    )

    created_comment = await db.challenge_comments.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": "Comment added successfully",
        "comment": await comment_to_response(
            created_comment
        )
    }


# ============================================================
# 11. REPLY TO COMMENT
# ============================================================

@router.post(
    "/{challenge_id}/comments/{comment_id}/reply"
)
async def reply_to_comment(
    challenge_id: str,
    comment_id: str,
    data: ReplyCreateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(challenge_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid challenge ID"
        )

    if not ObjectId.is_valid(comment_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid comment ID"
        )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    challenge = await db.challenges.find_one({
        "_id": ObjectId(challenge_id)
    })

    if not challenge:
        raise HTTPException(
            status_code=404,
            detail="Challenge not found"
        )

    parent_comment = await db.challenge_comments.find_one({
        "_id": ObjectId(comment_id),
        "challenge_id": ObjectId(challenge_id)
    })

    if not parent_comment:
        raise HTTPException(
            status_code=404,
            detail="Comment not found"
        )

    now = datetime.now(timezone.utc)

    reply = {
        "challenge_id": ObjectId(challenge_id),
        "user_id": ObjectId(user_id),

        "content": data.content,

        "parent_comment_id": ObjectId(comment_id),

        "created_at": now,
        "updated_at": now
    }

    result = await db.challenge_comments.insert_one(
        reply
    )

    await db.challenges.update_one(
        {
            "_id": ObjectId(challenge_id)
        },
        {
            "$inc": {
                "comments_count": 1
            }
        }
    )

    created_reply = await db.challenge_comments.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": "Reply added successfully",
        "reply": await comment_to_response(
            created_reply
        )
    }
