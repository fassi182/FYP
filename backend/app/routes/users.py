from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile
from pydantic import BaseModel
from bson import ObjectId
from datetime import datetime, timezone
import logging
from gridfs.errors import NoFile

from app.core.security import get_current_user_id
from app.database.mongodb import get_database
from app.services.permission_service import (
    sync_user_institutional_identity,
)
from app.services.case_attachment_storage import MAX_ATTACHMENT_BYTES, validate_case_attachment
from app.services.profile_avatar_storage import (
    delete_profile_avatar_file,
    read_profile_avatar,
    save_profile_avatar,
    set_profile_avatar_state,
)


router = APIRouter(
    prefix="/users",
    tags=["Users"]
)
logger = logging.getLogger(__name__)


# ============================================================
# REQUEST MODELS
# ============================================================

class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    education: str | None = None
    experience: str | None = None


# ============================================================
# HELPERS
# ============================================================

async def get_user_identity_names(db, user):
    """
    Resolve organization and department names for a user.
    """

    organization_name = None
    department_name = None

    organization_id = user.get("organization_id")
    department_id = user.get("department_id")

    if organization_id:
        organization = await db.organizations.find_one({
            "_id": organization_id
        })

        if organization:
            organization_name = organization.get("name")

    if department_id:
        department = await db.departments.find_one({
            "_id": department_id
        })

        if department:
            department_name = department.get("name")

    return organization_name, department_name


async def get_and_sync_user(db, user_id: str):
    """
    Load a user and synchronize their current institutional
    identity from organization_members.

    organization_members is the source of truth for:
    - department_id
    - professional_role
    - institutional membership status / role_verified
    """

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user = await db.users.find_one({
        "_id": ObjectId(user_id)
    })

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    user = await sync_user_institutional_identity(
        user
    )

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    return user


def avatar_url(user):
    if not user.get("avatar_file_id"):
        return None
    version = user["avatar_file_id"]
    return f"/users/{user['_id']}/avatar?v={version}"


@router.post("/me/avatar")
async def upload_my_avatar(
    avatar: UploadFile = File(...),
    user_id: str = Depends(get_current_user_id),
):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    data = await avatar.read(MAX_ATTACHMENT_BYTES + 1)
    await avatar.close()
    if not data:
        raise HTTPException(status_code=400, detail="The profile photo is empty")
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="The profile photo must be no larger than 10 MiB")
    validated = validate_case_attachment(avatar.filename, avatar.content_type, data)
    if not validated["content_type"].startswith("image/"):
        raise HTTPException(status_code=400, detail="Choose a JPG, PNG, or WEBP profile photo")

    db = get_database()
    user_object_id = ObjectId(user_id)
    user = await db.users.find_one({"_id": user_object_id})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    previous_file_id = user.get("avatar_file_id")
    file_id = await save_profile_avatar(
        db,
        user_id=user_object_id,
        extension=validated["extension"],
        data=data,
    )
    now = datetime.now(timezone.utc)
    try:
        if isinstance(previous_file_id, ObjectId):
            await set_profile_avatar_state(db, previous_file_id, "cleanup_pending")
        result = await db.users.update_one(
            {"_id": user_object_id},
            {
                "$set": {
                    "avatar_file_id": file_id,
                    "avatar_filename": validated["filename"],
                    "avatar_content_type": validated["content_type"],
                    "avatar_updated_at": now,
                }
            },
        )
        if not result.modified_count:
            raise HTTPException(status_code=404, detail="User not found")
    except Exception:
        try:
            await delete_profile_avatar_file(db, file_id)
        except Exception:
            await set_profile_avatar_state(db, file_id, "cleanup_pending")
        raise

    await set_profile_avatar_state(db, file_id, "attached")
    if isinstance(previous_file_id, ObjectId):
        try:
            await delete_profile_avatar_file(db, previous_file_id)
        except Exception:
            logger.exception("Old profile photo cleanup is pending for user %s", user_id)
    user = await db.users.find_one({"_id": user_object_id})
    return {"message": "Profile photo updated", "avatar_url": avatar_url(user)}


@router.delete("/me/avatar")
async def delete_my_avatar(user_id: str = Depends(get_current_user_id)):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    db = get_database()
    user_object_id = ObjectId(user_id)
    user = await db.users.find_one({"_id": user_object_id})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    file_id = user.get("avatar_file_id")
    if isinstance(file_id, ObjectId):
        await set_profile_avatar_state(db, file_id, "cleanup_pending")
    await db.users.update_one(
        {"_id": user_object_id},
        {
            "$unset": {
                "avatar_file_id": "",
                "avatar_filename": "",
                "avatar_content_type": "",
            },
            "$set": {"avatar_updated_at": datetime.now(timezone.utc)},
        },
    )
    cleanup_pending = False
    if isinstance(file_id, ObjectId):
        try:
            await delete_profile_avatar_file(db, file_id)
        except Exception:
            cleanup_pending = True
            logger.exception("Profile photo cleanup is pending for user %s", user_id)
    return {"message": "Profile photo removed", "cleanup_pending": cleanup_pending}


@router.get("/{target_user_id}/avatar")
async def get_user_avatar(
    target_user_id: str,
    current_user_id: str = Depends(get_current_user_id),
):
    del current_user_id
    if not ObjectId.is_valid(target_user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    db = get_database()
    user = await db.users.find_one({"_id": ObjectId(target_user_id)})
    file_id = user.get("avatar_file_id") if user else None
    if not user or not isinstance(file_id, ObjectId):
        raise HTTPException(status_code=404, detail="Profile photo not found")
    try:
        data = await read_profile_avatar(db, file_id)
    except NoFile as exc:
        raise HTTPException(status_code=404, detail="Profile photo not found") from exc
    return Response(
        data,
        media_type=user.get("avatar_content_type", "image/jpeg"),
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


# ============================================================
# UPDATE MY PROFILE
# ============================================================

@router.put("/me")
async def update_my_profile(
    data: ProfileUpdateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    update_data = {}

    # --------------------------------------------------------
    # Only user-editable profile fields are allowed here.
    #
    # The user CANNOT directly change:
    # - organization_id
    # - department_id
    # - professional_role
    # - role_verified
    #
    # Those fields are controlled by institutional data.
    # --------------------------------------------------------

    if data.name is not None:
        update_data["name"] = data.name.strip()

    if data.education is not None:
        update_data["education"] = data.education.strip()

    if data.experience is not None:
        update_data["experience"] = data.experience.strip()

    if not update_data:
        raise HTTPException(
            status_code=400,
            detail="No profile data provided"
        )

    user_object_id = ObjectId(user_id)

    result = await db.users.update_one(
        {
            "_id": user_object_id
        },
        {
            "$set": update_data
        }
    )

    if result.matched_count == 0:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    # --------------------------------------------------------
    # Re-read and synchronize institutional identity
    # --------------------------------------------------------

    user = await get_and_sync_user(
        db,
        user_id
    )

    organization_name, department_name = (
        await get_user_identity_names(
            db,
            user
        )
    )

    return {
        "message": "Profile updated successfully",
        "user": {
            "user_id": str(user["_id"]),
            "email": user.get("email"),

            "name": user.get("name"),
            "avatar_url": avatar_url(user),
            "education": user.get("education"),
            "experience": user.get("experience"),

            "organization_id": (
                str(user["organization_id"])
                if user.get("organization_id")
                else None
            ),
            "organization_name": organization_name,

            "department_id": (
                str(user["department_id"])
                if user.get("department_id")
                else None
            ),
            "department_name": department_name,

            "professional_role": user.get(
                "professional_role"
            ),

            "role_verified": user.get(
                "role_verified",
                False
            )
        }
    }


# ============================================================
# GET MY PROFILE
# ============================================================

@router.get("/me")
async def get_my_profile(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # Load user and synchronize CURRENT institutional identity.
    #
    # This means the user does NOT need to log out/login again
    # after their institutional role or department changes.
    # --------------------------------------------------------

    user = await get_and_sync_user(
        db,
        user_id
    )

    organization_name, department_name = (
        await get_user_identity_names(
            db,
            user
        )
    )

    return {
        "user_id": str(user["_id"]),
        "email": user.get("email"),

        "name": user.get("name"),
        "avatar_url": avatar_url(user),
        "education": user.get("education"),
        "experience": user.get("experience"),

        "organization_id": (
            str(user["organization_id"])
            if user.get("organization_id")
            else None
        ),
        "organization_name": organization_name,

        "department_id": (
            str(user["department_id"])
            if user.get("department_id")
            else None
        ),
        "department_name": department_name,

        "professional_role": user.get(
            "professional_role"
        ),

        "role_verified": user.get(
            "role_verified",
            False
        )
    }


# ============================================================
# PROFILE SUMMARY
# ============================================================

@router.get("/me/summary")
async def get_profile_summary(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # Load and synchronize institutional identity first.
    # --------------------------------------------------------

    user = await get_and_sync_user(
        db,
        user_id
    )

    user_object_id = user["_id"]

    organization_name, department_name = (
        await get_user_identity_names(
            db,
            user
        )
    )

    # --------------------------------------------------------
    # ACTIVITY COUNTS
    # --------------------------------------------------------

    cases_posted = await db.case_archive.count_documents({
        "author_id": user_object_id
    })

    challenges_posted = await db.challenges.count_documents({
        "author_id": user_object_id
    })

    saved_cases = await db.saved_cases.count_documents({
        "user_id": user_object_id
    })

    saved_challenges = await db.saved_challenges.count_documents({
        "user_id": user_object_id
    })

    challenge_comments = await db.challenge_comments.count_documents({
        "user_id": user_object_id
    })

    case_likes_given = await db.case_votes.count_documents({
        "user_id": user_object_id
    })

    return {
        "user": {
            "user_id": str(user["_id"]),

            "name": user.get("name"),
            "email": user.get("email"),
            "avatar_url": avatar_url(user),

            "education": user.get("education"),
            "experience": user.get("experience"),

            "organization_id": (
                str(user["organization_id"])
                if user.get("organization_id")
                else None
            ),
            "organization_name": organization_name,

            "department_id": (
                str(user["department_id"])
                if user.get("department_id")
                else None
            ),
            "department_name": department_name,

            "professional_role": user.get(
                "professional_role"
            ),

            "role_verified": user.get(
                "role_verified",
                False
            )
        },

        "stats": {
            "cases_posted": cases_posted,
            "challenges_posted": challenges_posted,

            "saved_cases": saved_cases,
            "saved_challenges": saved_challenges,

            "challenge_comments": challenge_comments,
            "case_likes_given": case_likes_given
        }
    }


# ============================================================
# PUBLIC USER PROFILE
# ============================================================

@router.get("/{user_id}/profile")
async def get_public_profile(
    user_id: str,
    current_user_id: str = Depends(
        get_current_user_id
    )
):
    db = get_database()

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user_object_id = ObjectId(user_id)

    user = await db.users.find_one({
        "_id": user_object_id
    })

    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )

    organization_name, department_name = (
        await get_user_identity_names(
            db,
            user
        )
    )

    # --------------------------------------------------------
    # PUBLIC CONTRIBUTION STATS
    # --------------------------------------------------------

    cases_posted = await db.case_archive.count_documents({
        "author_id": user_object_id
    })

    challenges_posted = await db.challenges.count_documents({
        "author_id": user_object_id
    })

    challenge_comments = await db.challenge_comments.count_documents({
        "user_id": user_object_id
    })

    return {
        "user": {
            "user_id": str(user["_id"]),

            "name": user.get("name"),
            "avatar_url": avatar_url(user),
            "education": user.get("education"),
            "experience": user.get("experience"),

            "organization_name": organization_name,
            "department_name": department_name,

            "professional_role": user.get(
                "professional_role"
            ),

            "role_verified": user.get(
                "role_verified",
                False
            )
        },

        "stats": {
            "cases_posted": cases_posted,
            "challenges_posted": challenges_posted,
            "challenge_comments": challenge_comments
        }
    }
