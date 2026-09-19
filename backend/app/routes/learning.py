from datetime import datetime, timezone

from bson import ObjectId
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from pydantic import BaseModel, Field

from app.core.security import get_current_user_id
from app.database.mongodb import get_database

from app.services.learning_service import (
    generate_learning_response,
    generate_session_title,
    retrieve_validated_cases,
)


router = APIRouter(
    prefix="/learning",
    tags=["Learning Chatbot"]
)


# ============================================================
# REQUEST MODELS
# ============================================================

class LearningMessageRequest(BaseModel):
    content: str = Field(
        ...,
        min_length=1,
        max_length=5000
    )


# ============================================================
# HELPERS
# ============================================================

def validate_object_id(
    value: str,
    name: str = "ID"
):
    if not ObjectId.is_valid(value):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid {name}"
        )


def session_to_response(session):
    return {
        "id": str(session["_id"]),
        "user_id": str(session["user_id"]),

        "title": session.get(
            "title",
            "New Learning Session"
        ),

        "processing_mode": session.get(
            "processing_mode",
            "dummy"
        ),

        "created_at": session.get(
            "created_at"
        ),

        "updated_at": session.get(
            "updated_at"
        )
    }


def message_to_response(message):
    return {
        "id": str(message["_id"]),

        "session_id": str(
            message["session_id"]
        ),

        "role": message["role"],

        "content": message["content"],

        "references": message.get(
            "references",
            []
        ),

        "processing_mode": message.get(
            "processing_mode"
        ),

        "created_at": message.get(
            "created_at"
        )
    }


async def get_owned_session(
    db,
    session_id: str,
    user_id: str
):
    validate_object_id(
        session_id,
        "session ID"
    )

    validate_object_id(
        user_id,
        "user ID"
    )

    session = await db.learning_sessions.find_one({
        "_id": ObjectId(session_id),
        "user_id": ObjectId(user_id)
    })

    if not session:
        raise HTTPException(
            status_code=404,
            detail="Learning session not found"
        )

    return session


async def save_message(
    db,
    *,
    session_id: ObjectId,
    role: str,
    content: str,
    references=None,
    processing_mode=None
):
    now = datetime.now(timezone.utc)

    message = {
        "session_id": session_id,
        "role": role,
        "content": content,
        "references": references or [],
        "processing_mode": processing_mode,
        "created_at": now
    }

    result = await db.learning_messages.insert_one(
        message
    )

    return await db.learning_messages.find_one({
        "_id": result.inserted_id
    })


async def get_session_messages(
    db,
    session_id: ObjectId
):
    return await db.learning_messages.find({
        "session_id": session_id
    }).sort(
        "created_at",
        1
    ).to_list(
        length=500
    )


# ============================================================
# 1. CREATE SESSION
# ============================================================

@router.post("/sessions")
async def create_learning_session(
    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    validate_object_id(
        user_id,
        "user ID"
    )

    now = datetime.now(timezone.utc)

    session = {
        "user_id": ObjectId(user_id),

        "title": "New Learning Session",

        "processing_mode": "dummy",

        "created_at": now,
        "updated_at": now
    }

    result = await db.learning_sessions.insert_one(
        session
    )

    created_session = (
        await db.learning_sessions.find_one({
            "_id": result.inserted_id
        })
    )

    return {
        "message": "Learning session created",

        "session": session_to_response(
            created_session
        )
    }


# ============================================================
# 2. SEND MESSAGE
# ============================================================

@router.post(
    "/sessions/{session_id}/messages"
)
async def send_learning_message(
    session_id: str,

    data: LearningMessageRequest,

    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    session = await get_owned_session(
        db,
        session_id,
        user_id
    )

    content = data.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty"
        )

    # --------------------------------------------------------
    # Save user's message
    # --------------------------------------------------------

    user_message = await save_message(
        db,
        session_id=session["_id"],
        role="user",
        content=content
    )

    # --------------------------------------------------------
    # Retrieve relevant VALIDATED cases
    # --------------------------------------------------------

    references = await retrieve_validated_cases(
        db=db,
        question=content,
        limit=3
    )

    # --------------------------------------------------------
    # Load previous conversation
    # --------------------------------------------------------

    previous_messages = (
        await get_session_messages(
            db,
            session["_id"]
        )
    )

    conversation_history = [
        {
            "role": message["role"],
            "content": message["content"]
        }
        for message in previous_messages
    ]

    # --------------------------------------------------------
    # Generate chatbot response
    # --------------------------------------------------------

    assistant_result = (
        await generate_learning_response(
            user_message=content,

            conversation_history=(
                conversation_history
            ),

            retrieved_cases=references
        )
    )

    # --------------------------------------------------------
    # Save assistant message
    # --------------------------------------------------------

    assistant_message = await save_message(
        db,
        session_id=session["_id"],

        role="assistant",

        content=assistant_result[
            "content"
        ],

        references=references,

        processing_mode=(
            assistant_result.get(
                "processing_mode"
            )
        )
    )

    # --------------------------------------------------------
    # Generate title from first user message
    # --------------------------------------------------------

    current_title = session.get(
        "title",
        "New Learning Session"
    )

    update_fields = {
        "updated_at": datetime.now(
            timezone.utc
        )
    }

    if current_title == "New Learning Session":
        update_fields["title"] = (
            generate_session_title(content)
        )

    await db.learning_sessions.update_one(
        {
            "_id": session["_id"]
        },
        {
            "$set": update_fields
        }
    )

    return {
        "user_message": message_to_response(
            user_message
        ),

        "assistant_message": message_to_response(
            assistant_message
        )
    }


# ============================================================
# 3. GET MY LEARNING SESSIONS
# ============================================================

@router.get("/sessions")
async def get_learning_sessions(
    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    validate_object_id(
        user_id,
        "user ID"
    )

    sessions = await db.learning_sessions.find({
        "user_id": ObjectId(user_id)
    }).sort(
        "updated_at",
        -1
    ).to_list(
        length=100
    )

    return {
        "sessions": [
            session_to_response(session)
            for session in sessions
        ]
    }


# ============================================================
# 4. GET SESSION + CONVERSATION
# ============================================================

@router.get(
    "/sessions/{session_id}"
)
async def get_learning_session(
    session_id: str,

    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    session = await get_owned_session(
        db,
        session_id,
        user_id
    )

    messages = await get_session_messages(
        db,
        session["_id"]
    )

    return {
        "session": session_to_response(
            session
        ),

        "messages": [
            message_to_response(message)
            for message in messages
        ]
    }


# ============================================================
# 5. DELETE SESSION
# ============================================================

@router.delete(
    "/sessions/{session_id}"
)
async def delete_learning_session(
    session_id: str,

    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    session = await get_owned_session(
        db,
        session_id,
        user_id
    )

    await db.learning_messages.delete_many({
        "session_id": session["_id"]
    })

    await db.learning_sessions.delete_one({
        "_id": session["_id"]
    })

    return {
        "message": (
            "Learning session deleted successfully"
        )
    }