from datetime import datetime, timezone

from bson import ObjectId

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    UploadFile,
)

from pydantic import BaseModel, Field

from app.core.security import get_current_user_id
from app.database.mongodb import get_database

from app.services.morphology_service import (
    analyze_wbc_morphology,
    generate_morphology_chat_response,
    validate_image_file,
    validate_wbc_image,
)


router = APIRouter(
    prefix="/morphology",
    tags=["Morphology AI"]
)


# ============================================================
# REQUEST MODELS
# ============================================================

class MorphologyMessageRequest(BaseModel):
    content: str = Field(
        ...,
        min_length=1,
        max_length=4000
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


def serialize_analysis(analysis):
    if not analysis:
        return None

    result = dict(analysis)

    analyzed_at = result.get("analyzed_at")

    return result


def session_to_response(session):
    return {
        "id": str(session["_id"]),
        "user_id": str(session["user_id"]),

        "status": session.get(
            "status",
            "awaiting_image"
        ),

        "image": session.get("image"),

        "validation": session.get(
            "validation"
        ),

        "analysis": serialize_analysis(
            session.get("analysis")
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

        "message_type": message.get(
            "message_type",
            "text"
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

    session = await db.morphology_sessions.find_one({
        "_id": ObjectId(session_id),
        "user_id": ObjectId(user_id)
    })

    if not session:
        raise HTTPException(
            status_code=404,
            detail="Morphology session not found"
        )

    return session


async def save_message(
    db,
    *,
    session_id: ObjectId,
    role: str,
    content: str,
    message_type: str = "text",
    processing_mode: str | None = None
):
    now = datetime.now(timezone.utc)

    message = {
        "session_id": session_id,
        "role": role,
        "content": content,
        "message_type": message_type,
        "processing_mode": processing_mode,
        "created_at": now
    }

    result = await db.morphology_messages.insert_one(
        message
    )

    return await db.morphology_messages.find_one({
        "_id": result.inserted_id
    })


async def get_session_messages(
    db,
    session_id: ObjectId
):
    return await db.morphology_messages.find({
        "session_id": session_id
    }).sort(
        "created_at",
        1
    ).to_list(
        length=500
    )


# ============================================================
# 1. CREATE MORPHOLOGY SESSION
# ============================================================

@router.post("/sessions")
async def create_morphology_session(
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

        "status": "awaiting_image",

        "image": None,

        "validation": None,

        "analysis": None,

        "processing_mode": "dummy",

        "created_at": now,
        "updated_at": now
    }

    result = await db.morphology_sessions.insert_one(
        session
    )

    created_session = await db.morphology_sessions.find_one({
        "_id": result.inserted_id
    })

    return {
        "message": "Morphology session created",
        "session": session_to_response(
            created_session
        )
    }


# ============================================================
# 2. UPLOAD WBC IMAGE
# ============================================================

@router.post(
    "/sessions/{session_id}/image"
)
async def upload_morphology_image(
    session_id: str,

    image: UploadFile = File(...),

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

    # --------------------------------------------------------
    # Basic file validation
    # --------------------------------------------------------

    file_validation = validate_image_file(
        image.filename,
        image.content_type
    )

    if not file_validation["valid"]:
        raise HTTPException(
            status_code=400,
            detail=file_validation["message"]
        )

    image_bytes = await image.read()

    if not image_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded image is empty"
        )

    # --------------------------------------------------------
    # Record user's image upload in conversation
    # --------------------------------------------------------

    await save_message(
        db,
        session_id=session["_id"],
        role="user",
        content=f"Uploaded image: {image.filename}",
        message_type="image"
    )

    # --------------------------------------------------------
    # WBC validation
    # --------------------------------------------------------

    wbc_validation = await validate_wbc_image(
        image_bytes=image_bytes,
        filename=image.filename
    )

    now = datetime.now(timezone.utc)

    image_data = {
        "filename": image.filename,
        "content_type": image.content_type,

        # Real cloud/local storage can be added later.
        "storage": None,

        "uploaded_at": now
    }

    # ========================================================
    # IMAGE IS NOT A WBC
    # ========================================================

    if not wbc_validation["is_wbc"]:

        await db.morphology_sessions.update_one(
            {
                "_id": session["_id"]
            },
            {
                "$set": {
                    "status": "awaiting_image",
                    "image": image_data,
                    "validation": wbc_validation,
                    "analysis": None,
                    "updated_at": now
                }
            }
        )

        assistant_result = (
            await generate_morphology_chat_response(
                event_type="invalid_wbc_image",
                validation=wbc_validation,
                analysis=None,
                conversation_history=[]
            )
        )

        assistant_message = await save_message(
            db,
            session_id=session["_id"],
            role="assistant",
            content=assistant_result["content"],
            processing_mode=assistant_result.get(
                "processing_mode"
            )
        )

        updated_session = (
            await db.morphology_sessions.find_one({
                "_id": session["_id"]
            })
        )

        return {
            "accepted": False,

            "message": (
                "Image was not accepted for "
                "morphology analysis"
            ),

            "session": session_to_response(
                updated_session
            ),

            "assistant_message": message_to_response(
                assistant_message
            )
        }

    # ========================================================
    # IMAGE IS A VALID WBC
    # ========================================================

    morphology_analysis = (
        await analyze_wbc_morphology(
            image_bytes=image_bytes,
            filename=image.filename
        )
    )

    await db.morphology_sessions.update_one(
        {
            "_id": session["_id"]
        },
        {
            "$set": {
                "status": "ready_for_chat",

                "image": image_data,

                "validation": wbc_validation,

                "analysis": morphology_analysis,

                "processing_mode": (
                    morphology_analysis.get(
                        "processing_mode",
                        "dummy"
                    )
                ),

                "updated_at": now
            }
        }
    )

    # --------------------------------------------------------
    # AI conversational explanation
    # --------------------------------------------------------

    previous_messages = (
        await get_session_messages(
            db,
            session["_id"]
        )
    )

    conversation_history = [
        {
            "role": msg["role"],
            "content": msg["content"]
        }
        for msg in previous_messages
    ]

    assistant_result = (
        await generate_morphology_chat_response(
            event_type="analysis_completed",

            validation=wbc_validation,

            analysis=morphology_analysis,

            conversation_history=(
                conversation_history
            )
        )
    )

    assistant_message = await save_message(
        db,
        session_id=session["_id"],
        role="assistant",
        content=assistant_result["content"],
        processing_mode=assistant_result.get(
            "processing_mode"
        )
    )

    updated_session = (
        await db.morphology_sessions.find_one({
            "_id": session["_id"]
        })
    )

    return {
        "accepted": True,

        "message": (
            "WBC morphology analysis completed"
        ),

        "session": session_to_response(
            updated_session
        ),

        "assistant_message": message_to_response(
            assistant_message
        )
    }


# ============================================================
# 3. SEND FOLLOW-UP MESSAGE
# ============================================================

@router.post(
    "/sessions/{session_id}/messages"
)
async def send_morphology_message(
    session_id: str,

    data: MorphologyMessageRequest,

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

    # User must first upload a successfully analyzed WBC.
    if (
        session.get("status")
        != "ready_for_chat"
        or not session.get("analysis")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Upload a valid WBC image before "
                "starting morphology discussion"
            )
        )

    content = data.content.strip()

    if not content:
        raise HTTPException(
            status_code=400,
            detail="Message cannot be empty"
        )

    # --------------------------------------------------------
    # Save user message
    # --------------------------------------------------------

    user_message = await save_message(
        db,
        session_id=session["_id"],
        role="user",
        content=content
    )

    # --------------------------------------------------------
    # Get conversation context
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
    # Conversational model
    # --------------------------------------------------------

    assistant_result = (
        await generate_morphology_chat_response(
            event_type="follow_up",

            analysis=session["analysis"],

            validation=session.get(
                "validation"
            ),

            user_message=content,

            conversation_history=(
                conversation_history
            )
        )
    )

    assistant_message = await save_message(
        db,
        session_id=session["_id"],
        role="assistant",
        content=assistant_result["content"],
        processing_mode=assistant_result.get(
            "processing_mode"
        )
    )

    await db.morphology_sessions.update_one(
        {
            "_id": session["_id"]
        },
        {
            "$set": {
                "updated_at": datetime.now(
                    timezone.utc
                )
            }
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
# 4. GET MY MORPHOLOGY SESSIONS
# ============================================================

@router.get("/sessions")
async def get_morphology_sessions(
    user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    validate_object_id(
        user_id,
        "user ID"
    )

    sessions = await db.morphology_sessions.find({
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
# 5. GET SINGLE SESSION + CHAT HISTORY
# ============================================================

@router.get(
    "/sessions/{session_id}"
)
async def get_morphology_session(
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
# 6. DELETE SESSION
# ============================================================

@router.delete(
    "/sessions/{session_id}"
)
async def delete_morphology_session(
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

    await db.morphology_messages.delete_many({
        "session_id": session["_id"]
    })

    await db.morphology_sessions.delete_one({
        "_id": session["_id"]
    })

    return {
        "message": (
            "Morphology session deleted successfully"
        )
    }