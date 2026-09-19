from fastapi import APIRouter, Depends, HTTPException
from bson import ObjectId

from app.core.security import get_current_user_id
from app.database.mongodb import get_database


router = APIRouter(
    prefix="/users",
    tags=["Users"]
)
from pydantic import BaseModel
class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    education: str | None = None
    experience: str | None = None
@router.put("/me")
async def update_my_profile(
    data: ProfileUpdateRequest,
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    update_data = {}

    if data.name is not None:
        update_data["name"] = data.name

    if data.education is not None:
        update_data["education"] = data.education

    if data.experience is not None:
        update_data["experience"] = data.experience

    if not update_data:
        raise HTTPException(
            status_code=400,
            detail="No profile data provided"
        )

    result = await db.users.update_one(
        {
            "_id": ObjectId(user_id)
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

    user = await db.users.find_one({
        "_id": ObjectId(user_id)
    })

    return {
        "message": "Profile updated successfully",
        "user": {
            "user_id": str(user["_id"]),
            "email": user["email"],
            "organization_id": str(user["organization_id"]),
            "department_id": str(user["department_id"]),
            "name": user.get("name"),
            "education": user.get("education"),
            "experience": user.get("experience")
        }
    }

@router.get("/me")
async def get_my_profile(
    user_id: str = Depends(get_current_user_id)
):

    db = get_database()

    user = await db.users.find_one({
        "_id": ObjectId(user_id)
    })

    if not user:
        raise HTTPException(
        status_code=404,
        detail="User not found"
        )

    return {
        "user_id": str(user["_id"]),
        "email": user["email"],
        "organization_id": str(user["organization_id"]),
        "department_id": str(user["department_id"])
    }
from fastapi import Depends, HTTPException
from bson import ObjectId

from app.database.mongodb import get_database
from app.core.security import get_current_user_id


# ============================================================
# PROFILE SUMMARY
# ============================================================

@router.get("/me/summary")
async def get_profile_summary(
    user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # VALIDATE USER ID
    # --------------------------------------------------------

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user_object_id = ObjectId(user_id)

    # --------------------------------------------------------
    # GET USER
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
    # GET ORGANIZATION
    # --------------------------------------------------------

    organization_name = None

    organization_id = user.get("organization_id")

    if organization_id:
        organization = await db.organizations.find_one({
            "_id": organization_id
        })

        if organization:
            organization_name = organization.get("name")

    # --------------------------------------------------------
    # GET DEPARTMENT
    # --------------------------------------------------------

    department_name = None

    department_id = user.get("department_id")

    if department_id:
        department = await db.departments.find_one({
            "_id": department_id
        })

        if department:
            department_name = department.get("name")

    # --------------------------------------------------------
    # COUNT USER ACTIVITY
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

    # --------------------------------------------------------
    # OPTIONAL CONTRIBUTION COUNTS
    # --------------------------------------------------------

    challenge_comments = await db.challenge_comments.count_documents({
        "user_id": user_object_id
    })

    case_likes_given = await db.case_votes.count_documents({
        "user_id": user_object_id
    })

    # --------------------------------------------------------
    # RESPONSE
    # --------------------------------------------------------

    return {
        "user": {
            "user_id": str(user["_id"]),

            "name": user.get("name"),
            "email": user.get("email"),

            "education": user.get("education"),
            "experience": user.get("experience"),

            "organization_id": (
                str(organization_id)
                if organization_id
                else None
            ),

            "organization_name": organization_name,

            "department_id": (
                str(department_id)
                if department_id
                else None
            ),

            "department_name": department_name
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

@router.get("/{user_id}/profile")
async def get_public_profile(
    user_id: str,
    current_user_id: str = Depends(get_current_user_id)
):
    db = get_database()

    # --------------------------------------------------------
    # VALIDATE USER ID
    # --------------------------------------------------------

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid user ID"
        )

    user_object_id = ObjectId(user_id)

    # --------------------------------------------------------
    # GET USER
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
    # GET ORGANIZATION
    # --------------------------------------------------------

    organization_name = None

    organization_id = user.get("organization_id")

    if organization_id:
        organization = await db.organizations.find_one({
            "_id": organization_id
        })

        if organization:
            organization_name = organization.get("name")

    # --------------------------------------------------------
    # GET DEPARTMENT
    # --------------------------------------------------------

    department_name = None

    department_id = user.get("department_id")

    if department_id:
        department = await db.departments.find_one({
            "_id": department_id
        })

        if department:
            department_name = department.get("name")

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

    # --------------------------------------------------------
    # RESPONSE
    # --------------------------------------------------------

    return {
        "user": {
            "user_id": str(user["_id"]),
            "name": user.get("name"),
            "education": user.get("education"),
            "experience": user.get("experience"),

            "organization_name": organization_name,
            "department_name": department_name
        },

        "stats": {
            "cases_posted": cases_posted,
            "challenges_posted": challenges_posted,
            "challenge_comments": challenge_comments
        }
    }