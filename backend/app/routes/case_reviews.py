"""Private, two-party Case Archive review conversations."""
from datetime import datetime, timezone
import logging

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.core.permissions import PERMISSION_CASE_ARCHIVE_REVIEW
from app.core.security import get_current_user_id
from app.database.mongodb import get_database
from app.services.permission_service import (
    sync_user_institutional_identity,
    user_has_permission,
)


router = APIRouter(tags=["Private Case Reviews"])
logger = logging.getLogger(__name__)


class StartReviewRequest(BaseModel):
    initial_message: str = Field(..., min_length=1, max_length=5000)

    @field_validator("initial_message")
    @classmethod
    def require_non_whitespace(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Review message cannot be blank")
        return value


class SendReviewMessageRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=5000)

    @field_validator("message")
    @classmethod
    def require_non_whitespace(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Message cannot be blank")
        return value


def require_object_id(value: str, label: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label} ID")
    return ObjectId(value)


async def get_current_user(db, user_id: str):
    user_object_id = require_object_id(user_id, "user")
    user = await db.users.find_one({"_id": user_object_id})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def professional_summary(db, user_id: ObjectId):
    user = await db.users.find_one({"_id": user_id})
    if not user:
        return {"user_id": str(user_id), "name": None, "professional_role": None}
    try:
        user = await sync_user_institutional_identity(user)
    except Exception:
        logger.exception("Could not refresh professional identity for review participant %s", user_id)
        user["role_verified"] = False
    return {
        "user_id": str(user_id),
        "name": user.get("name"),
        "professional_role": user.get("professional_role") if user.get("role_verified") else None,
    }


async def get_review_for_participant(db, review_id: str, user_id: str):
    review_object_id = require_object_id(review_id, "review")
    user_object_id = require_object_id(user_id, "user")
    review = await db.case_reviews.find_one({"_id": review_object_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review conversation not found")
    if user_object_id not in (review.get("author_id"), review.get("reviewer_id")):
        raise HTTPException(status_code=404, detail="Review conversation not found")
    case = await db.case_archive.find_one({"_id": review["case_id"]})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return review, case, user_object_id


async def conversation_response(db, review, case, current_user_id: ObjectId):
    author = await professional_summary(db, review["author_id"])
    reviewer = await professional_summary(db, review["reviewer_id"])
    current_role = "author" if current_user_id == review["author_id"] else "reviewer"
    other = reviewer if current_role == "author" else author
    return {
        "id": str(review["_id"]),
        "case_id": str(review["case_id"]),
        "case_title": case.get("title") or "Case Archive case",
        "author": author,
        "reviewer": reviewer,
        "other_participant": other,
        "current_user_role": current_role,
        "created_at": review.get("created_at"),
        "updated_at": review.get("updated_at"),
        "last_message_at": review.get("last_message_at"),
    }


async def reviewer_can_start(db, user, case) -> bool:
    if case.get("status") != "published" or case.get("author_id") == user["_id"]:
        return False
    return await user_has_permission(user, PERMISSION_CASE_ARCHIVE_REVIEW)


@router.get("/cases/{case_id}/review-access")
async def get_case_review_access(
    case_id: str,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    case_object_id = require_object_id(case_id, "case")
    user_object_id = require_object_id(user_id, "user")
    case = await db.case_archive.find_one({"_id": case_object_id})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if case.get("author_id") == user_object_id:
        return {"is_author": True, "can_start": False, "existing_review_id": None}

    existing = await db.case_reviews.find_one({
        "case_id": case_object_id,
        "reviewer_id": user_object_id,
    })
    if existing:
        return {
            "is_author": False,
            "can_start": False,
            "existing_review_id": str(existing["_id"]),
        }

    user = await get_current_user(db, user_id)
    return {
        "is_author": False,
        "can_start": await reviewer_can_start(db, user, case),
        "existing_review_id": None,
    }


@router.post("/cases/{case_id}/reviews")
async def start_case_review(
    case_id: str,
    data: StartReviewRequest,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    case_object_id = require_object_id(case_id, "case")
    reviewer_id = require_object_id(user_id, "user")
    case = await db.case_archive.find_one({"_id": case_object_id})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if case.get("author_id") == reviewer_id:
        raise HTTPException(status_code=403, detail="You cannot review your own case")

    # Existing reviewers continue the conversation based on participation, even
    # if their current organization permission later changes.
    review = await db.case_reviews.find_one({
        "case_id": case_object_id,
        "reviewer_id": reviewer_id,
    })
    continuing_existing = review is not None
    created = False
    if not review:
        if case.get("status") != "published":
            raise HTTPException(status_code=404, detail="Published case not found")
        user = await get_current_user(db, user_id)
        if not await reviewer_can_start(db, user, case):
            raise HTTPException(status_code=403, detail="Your current institutional role cannot review cases")

        now = datetime.now(timezone.utc)
        review_id = ObjectId()
        review_doc = {
            "_id": review_id,
            "case_id": case_object_id,
            "reviewer_id": reviewer_id,
            "author_id": case["author_id"],
            "created_at": now,
            "updated_at": now,
        }
        try:
            result = await db.case_reviews.update_one(
                {"case_id": case_object_id, "reviewer_id": reviewer_id},
                {"$setOnInsert": review_doc},
                upsert=True,
            )
            created = result.upserted_id is not None
        except DuplicateKeyError:
            # A concurrent request inserted the same (case, reviewer) pair.
            pass
        review = await db.case_reviews.find_one({
            "case_id": case_object_id,
            "reviewer_id": reviewer_id,
        })
        if not review:
            raise HTTPException(status_code=409, detail="Could not start the review; please retry")

    current_case = await db.case_archive.find_one({"_id": case_object_id})
    if not current_case or (not continuing_existing and current_case.get("status") != "published"):
        await db.case_review_messages.delete_many({"review_id": review["_id"]})
        await db.case_reviews.delete_one({"_id": review["_id"]})
        raise HTTPException(status_code=404, detail="Published case not found")
    case = current_case

    # The review ID doubles as a deterministic initial-message ID in the
    # separate messages collection. Concurrent starts and retries cannot add
    # a second initial message or store its text on the conversation record.
    initial_message_id = review["_id"]
    now = datetime.now(timezone.utc)
    try:
        await db.case_review_messages.update_one(
            {"_id": initial_message_id},
            {"$setOnInsert": {
                "_id": initial_message_id,
                "review_id": review["_id"],
                "sender_id": reviewer_id,
                "message": data.initial_message,
                "created_at": now,
            }},
            upsert=True,
        )
    except DuplicateKeyError:
        # Another concurrent start inserted the deterministic first message.
        pass
    initial = await db.case_review_messages.find_one({"_id": initial_message_id})
    if not initial:
        raise HTTPException(status_code=409, detail="Could not save the initial review message; please retry")
    await db.case_reviews.update_one(
        {"_id": review["_id"]},
        {"$max": {"last_message_at": initial["created_at"], "updated_at": initial["created_at"]}},
    )
    review = await db.case_reviews.find_one({"_id": review["_id"]})
    return {
        "review": await conversation_response(db, review, case, reviewer_id),
        "created": created,
    }


@router.get("/cases/{case_id}/reviews")
async def list_case_reviews(
    case_id: str,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    case_object_id = require_object_id(case_id, "case")
    user_object_id = require_object_id(user_id, "user")
    case = await db.case_archive.find_one({"_id": case_object_id})
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    if case.get("author_id") != user_object_id:
        raise HTTPException(status_code=404, detail="Case reviews not found")
    reviews = await db.case_reviews.find({"case_id": case_object_id}).sort(
        [("updated_at", -1), ("_id", -1)]
    ).to_list(length=None)
    return {
        "reviews": [
            await conversation_response(db, review, case, user_object_id)
            for review in reviews
        ]
    }


@router.get("/case-reviews/my")
async def list_my_case_reviews(user_id: str = Depends(get_current_user_id)):
    db = get_database()
    user_object_id = require_object_id(user_id, "user")
    reviews = await db.case_reviews.find({"reviewer_id": user_object_id}).sort(
        [("updated_at", -1), ("_id", -1)]
    ).to_list(length=None)
    rows = []
    for review in reviews:
        case = await db.case_archive.find_one({"_id": review["case_id"]})
        if case:
            rows.append(await conversation_response(db, review, case, user_object_id))
    return {"reviews": rows}


@router.get("/case-reviews/{review_id}/messages")
async def list_case_review_messages(
    review_id: str,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    review, _case, _user = await get_review_for_participant(db, review_id, user_id)
    messages = await db.case_review_messages.find({"review_id": review["_id"]}).sort(
        [("created_at", 1), ("_id", 1)]
    ).to_list(length=None)
    return {"messages": [
        {
            "id": str(message["_id"]),
            "review_id": str(message["review_id"]),
            "sender_id": str(message["sender_id"]),
            "message": message["message"],
            "created_at": message["created_at"],
        }
        for message in messages
    ]}


@router.post("/case-reviews/{review_id}/messages")
async def send_case_review_message(
    review_id: str,
    data: SendReviewMessageRequest,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    review, _case, sender_id = await get_review_for_participant(db, review_id, user_id)
    now = datetime.now(timezone.utc)
    message = {
        "_id": ObjectId(),
        "review_id": review["_id"],
        "sender_id": sender_id,
        "message": data.message,
        "created_at": now,
    }
    await db.case_review_messages.insert_one(message)
    await db.case_reviews.update_one(
        {"_id": review["_id"]},
        {"$max": {"last_message_at": now, "updated_at": now}},
    )
    if not await db.case_reviews.find_one({"_id": review["_id"]}):
        await db.case_review_messages.delete_one({"_id": message["_id"]})
        raise HTTPException(status_code=404, detail="Review conversation not found")
    return {
        "message": {
            "id": str(message["_id"]),
            "review_id": str(message["review_id"]),
            "sender_id": str(message["sender_id"]),
            "message": message["message"],
            "created_at": message["created_at"],
        }
    }


@router.get("/case-reviews/{review_id}")
async def get_case_review(
    review_id: str,
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    review, case, user_object_id = await get_review_for_participant(db, review_id, user_id)
    return {"review": await conversation_response(db, review, case, user_object_id)}
