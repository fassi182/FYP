from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from bson import ObjectId
from datetime import datetime, timezone

from app.database.mongodb import get_database
from app.core.security import get_current_user_id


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

    await db.challenges.delete_one({
        "_id": ObjectId(challenge_id)
    })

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