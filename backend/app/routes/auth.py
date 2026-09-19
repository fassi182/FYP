from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr, Field
from bson import ObjectId
from datetime import datetime, timedelta, timezone
import random
import smtplib

from app.services.otp_service import send_otp_email
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
)
from app.database.mongodb import get_database

from app.services.permission_service import (
    sync_user_institutional_identity,
)


router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


# =========================================================
# REQUEST MODELS
# =========================================================

class SendOTPRequest(BaseModel):
    organization_id: str
    email: EmailStr


class VerifyOTPRequest(BaseModel):
    email: EmailStr
    otp: str


class RegisterRequest(BaseModel):
    organization_id: str
    email: EmailStr
    password: str = Field(
        min_length=8,
        max_length=72,
    )


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


# =========================================================
# SEND OTP
# =========================================================

@router.post("/send-otp")
async def send_otp(data: SendOTPRequest):

    db = get_database()

    # -----------------------------------------------------
    # 1. Validate organization ID
    # -----------------------------------------------------

    if not ObjectId.is_valid(data.organization_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid organization ID",
        )

    organization_id = ObjectId(
        data.organization_id
    )

    # -----------------------------------------------------
    # 2. Find active organization
    # -----------------------------------------------------

    organization = await db.organizations.find_one({
        "_id": organization_id,
        "is_active": True,
    })

    if not organization:
        raise HTTPException(
            status_code=404,
            detail="Organization not found",
        )

    # -----------------------------------------------------
    # 3. Normalize email
    # -----------------------------------------------------

    email = str(data.email).lower().strip()

    # -----------------------------------------------------
    # 4. Check organization email suffix
    # -----------------------------------------------------

    email_suffix = organization.get(
        "email_suffix"
    )

    if not email_suffix:
        raise HTTPException(
            status_code=400,
            detail=(
                "This organization does not have "
                "an email suffix configured"
            ),
        )

    email_suffix = email_suffix.lower().strip()

    if not email.endswith(email_suffix):
        raise HTTPException(
            status_code=400,
            detail=(
                "Email must use the organization "
                f"email suffix: {email_suffix}"
            ),
        )

    # -----------------------------------------------------
    # 5. Check institutional member registry
    # -----------------------------------------------------

    member = await db.organization_members.find_one({
        "organization_id": organization_id,
        "email": email,
        "status": "active",
    })

    if not member:
        raise HTTPException(
            status_code=400,
            detail=(
                "This institutional email is not "
                "registered with the selected organization"
            ),
        )

    # -----------------------------------------------------
    # 6. Read trusted department and professional role
    # -----------------------------------------------------

    department_id = member.get(
        "department_id"
    )

    professional_role = member.get(
        "professional_role"
    )

    if not department_id or not professional_role:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member record "
                "is incomplete"
            ),
        )

    # -----------------------------------------------------
    # 7. Validate department ID
    # -----------------------------------------------------
    #
    # Support both ObjectId and string department IDs
    # in existing/demo institutional data.
    # -----------------------------------------------------

    if isinstance(department_id, ObjectId):
        department_object_id = department_id

    else:
        if not ObjectId.is_valid(
            str(department_id)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Institutional member "
                    "department ID is invalid"
                ),
            )

        department_object_id = ObjectId(
            str(department_id)
        )

    # -----------------------------------------------------
    # 8. Check department exists and is active
    # -----------------------------------------------------

    department = await db.departments.find_one({
        "_id": department_object_id,
        "is_active": True,
    })

    if not department:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member department "
                "is invalid or inactive"
            ),
        )

    # -----------------------------------------------------
    # 9. Verify department belongs to organization
    # -----------------------------------------------------

    organization_departments = [
        str(dept_id)
        for dept_id in organization.get(
            "departments",
            []
        )
    ]

    if (
        str(department_object_id)
        not in organization_departments
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member department "
                "does not belong to the "
                "selected organization"
            ),
        )

    # -----------------------------------------------------
    # 10. Remove previous unused OTPs
    # -----------------------------------------------------

    await db.otp_verifications.delete_many({
        "email": email,
        "verified": False,
    })

    # -----------------------------------------------------
    # 11. Generate OTP
    # -----------------------------------------------------

    otp = str(
        random.randint(
            100000,
            999999,
        )
    )

    # -----------------------------------------------------
    # 12. Store OTP with trusted institutional identity
    # -----------------------------------------------------

    otp_result = await db.otp_verifications.insert_one({
        "email": email,
        "otp": otp,

        # Trusted institutional identity
        "organization_id": data.organization_id,
        "department_id": str(
            department_object_id
        ),
        "professional_role": professional_role,

        "verified": False,
        "consumed": False,

        "created_at": datetime.now(
            timezone.utc
        ),
    })

    # -----------------------------------------------------
    # 13. Send OTP email
    # -----------------------------------------------------

    try:
        await send_otp_email(
            email,
            otp,
        )

    except (
        OSError,
        RuntimeError,
        smtplib.SMTPException,
    ) as error:

        # Delete OTP if email sending failed.
        await db.otp_verifications.delete_one({
            "_id": otp_result.inserted_id,
        })

        raise HTTPException(
            status_code=503,
            detail=str(error),
        ) from error

    return {
        "message": "OTP sent successfully",
        "email": email,
    }


# =========================================================
# VERIFY OTP
# =========================================================

@router.post("/verify-otp")
async def verify_otp(
    data: VerifyOTPRequest
):

    db = get_database()

    email = str(
        data.email
    ).lower().strip()

    # -----------------------------------------------------
    # 1. Find OTP record
    # -----------------------------------------------------

    otp_record = await db.otp_verifications.find_one({
        "email": email,
        "otp": data.otp,
    })

    if not otp_record:
        raise HTTPException(
            status_code=400,
            detail="Invalid OTP",
        )

    # -----------------------------------------------------
    # 2. Check OTP creation time
    # -----------------------------------------------------

    created_at = otp_record.get(
        "created_at"
    )

    if created_at is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid OTP",
        )

    # MongoDB may return a naive datetime.
    if created_at.tzinfo is None:
        created_at = created_at.replace(
            tzinfo=timezone.utc
        )

    # -----------------------------------------------------
    # 3. Check OTP expiry
    # -----------------------------------------------------

    if (
        datetime.now(timezone.utc)
        - created_at
        > timedelta(minutes=10)
    ):
        await db.otp_verifications.delete_one({
            "_id": otp_record["_id"],
        })

        raise HTTPException(
            status_code=400,
            detail="OTP has expired",
        )

    # -----------------------------------------------------
    # 4. Check if already verified
    # -----------------------------------------------------

    if otp_record.get(
        "verified",
        False,
    ):
        return {
            "message": "OTP already verified",
            "verified": True,
        }

    # -----------------------------------------------------
    # 5. Mark OTP as verified
    # -----------------------------------------------------

    await db.otp_verifications.update_one(
        {
            "_id": otp_record["_id"],
        },
        {
            "$set": {
                "verified": True,
            },
        },
    )

    return {
        "message": "OTP verified successfully",
        "verified": True,
    }


# =========================================================
# REGISTER USER
# =========================================================

@router.post("/register")
async def register_user(
    data: RegisterRequest
):

    db = get_database()

    email = str(
        data.email
    ).lower().strip()

    # -----------------------------------------------------
    # 1. Validate organization ID
    # -----------------------------------------------------

    if not ObjectId.is_valid(
        data.organization_id
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid organization ID",
        )

    organization_id = ObjectId(
        data.organization_id
    )

    # -----------------------------------------------------
    # 2. Check organization exists and is active
    # -----------------------------------------------------

    organization = await db.organizations.find_one({
        "_id": organization_id,
        "is_active": True,
    })

    if not organization:
        raise HTTPException(
            status_code=404,
            detail="Organization not found",
        )

    # -----------------------------------------------------
    # 3. Find verified and unused OTP
    # -----------------------------------------------------

    otp_record = await db.otp_verifications.find_one({
        "email": email,
        "organization_id": data.organization_id,
        "verified": True,
        "consumed": {
            "$ne": True
        },
    })

    if not otp_record:
        raise HTTPException(
            status_code=400,
            detail=(
                "Email has not been verified "
                "for this organization"
            ),
        )

    # -----------------------------------------------------
    # 4. Read verified institutional identity from OTP
    # -----------------------------------------------------

    department_id = otp_record.get(
        "department_id"
    )

    professional_role = otp_record.get(
        "professional_role"
    )

    if (
        not department_id
        or not professional_role
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Verified institutional "
                "identity is incomplete"
            ),
        )

    # -----------------------------------------------------
    # 5. Validate department ID
    # -----------------------------------------------------

    if not ObjectId.is_valid(
        str(department_id)
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Verified department ID "
                "is invalid"
            ),
        )

    department_object_id = ObjectId(
        str(department_id)
    )

    # -----------------------------------------------------
    # 6. Check department exists and is active
    # -----------------------------------------------------

    department = await db.departments.find_one({
        "_id": department_object_id,
        "is_active": True,
    })

    if not department:
        raise HTTPException(
            status_code=400,
            detail=(
                "Verified department is "
                "invalid or inactive"
            ),
        )

    # -----------------------------------------------------
    # 7. Verify department belongs to organization
    # -----------------------------------------------------

    organization_departments = [
        str(dept_id)
        for dept_id in organization.get(
            "departments",
            []
        )
    ]

    if (
        str(department_object_id)
        not in organization_departments
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Verified department does not "
                "belong to this organization"
            ),
        )

    # -----------------------------------------------------
    # 8. Re-check institutional member
    # -----------------------------------------------------

    member = await db.organization_members.find_one({
        "organization_id": organization_id,
        "email": email,
        "status": "active",
    })

    if not member:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional membership "
                "is no longer active"
            ),
        )

    # -----------------------------------------------------
    # 9. Get CURRENT role from institutional registry
    # -----------------------------------------------------

    current_member_role = member.get(
        "professional_role"
    )

    if not current_member_role:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member role "
                "is missing"
            ),
        )

    # organization_members is the source of truth.
    professional_role = current_member_role

    # -----------------------------------------------------
    # 10. Re-check CURRENT department from registry
    # -----------------------------------------------------

    current_member_department_id = member.get(
        "department_id"
    )

    if not current_member_department_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member department "
                "is missing"
            ),
        )

    if isinstance(
        current_member_department_id,
        ObjectId,
    ):
        current_department_object_id = (
            current_member_department_id
        )

    else:
        if not ObjectId.is_valid(
            str(current_member_department_id)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Institutional member "
                    "department ID is invalid"
                ),
            )

        current_department_object_id = ObjectId(
            str(current_member_department_id)
        )

    # If institutional data changed after OTP was sent,
    # use the current registry department as the source
    # of truth, but validate it again first.

    current_department = await db.departments.find_one({
        "_id": current_department_object_id,
        "is_active": True,
    })

    if not current_department:
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member department "
                "is invalid or inactive"
            ),
        )

    if (
        str(current_department_object_id)
        not in organization_departments
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Institutional member department "
                "does not belong to this organization"
            ),
        )

    department_object_id = (
        current_department_object_id
    )

    # -----------------------------------------------------
    # 11. Check whether user already exists
    # -----------------------------------------------------

    existing_user = await db.users.find_one({
        "email": email,
    })

    if existing_user:
        raise HTTPException(
            status_code=400,
            detail="User already exists",
        )

    # -----------------------------------------------------
    # 12. Create institution-verified user
    # -----------------------------------------------------

    user = {
        "email": email,

        "organization_id": organization_id,
        "department_id": department_object_id,

        "professional_role": professional_role,

        # Institution has verified that this person
        # has this institutional role.
        #
        # HemaHub feature permissions are handled
        # separately through role_permissions.
        "role_verified": True,

        "password": hash_password(
            data.password
        ),

        "created_at": datetime.now(
            timezone.utc
        ),
    }

    result = await db.users.insert_one(
        user
    )

    # -----------------------------------------------------
    # 13. Consume OTP
    # -----------------------------------------------------

    await db.otp_verifications.update_one(
        {
            "_id": otp_record["_id"],
        },
        {
            "$set": {
                "consumed": True,
            },
        },
    )

    # -----------------------------------------------------
    # 14. Registration response
    # -----------------------------------------------------

    return {
        "message": "User registered successfully",
        "user_id": str(
            result.inserted_id
        ),
        "email": email,
        "professional_role": professional_role,
        "role_verified": True,
    }


# =========================================================
# LOGIN
# =========================================================

@router.post("/login")
async def login_user(
    data: LoginRequest
):

    db = get_database()

    email = str(
        data.email
    ).lower().strip()

    # -----------------------------------------------------
    # 1. Find user
    # -----------------------------------------------------

    user = await db.users.find_one({
        "email": email,
    })

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password",
        )

    # -----------------------------------------------------
    # 2. Verify password
    # -----------------------------------------------------

    password_valid = verify_password(
        data.password,
        user["password"],
    )

    if not password_valid:
        raise HTTPException(
            status_code=401,
            detail="Invalid email or password",
        )

    # -----------------------------------------------------
    # 3. Synchronize CURRENT institutional identity
    # -----------------------------------------------------
    #
    # organization_members is the source of truth.
    #
    # This synchronizes:
    #
    # - professional_role
    # - department_id
    # - role_verified
    #
    # If the organization changed the user's role or
    # department after registration, the users collection
    # will automatically be updated during login.
    #
    # If the institutional member is no longer active,
    # role_verified becomes False.
    # -----------------------------------------------------

    user = await sync_user_institutional_identity(
        user
    )

    if not user:
        raise HTTPException(
            status_code=401,
            detail=(
                "Unable to verify "
                "institutional identity"
            ),
        )

    # -----------------------------------------------------
    # 4. Generate JWT
    # -----------------------------------------------------

    access_token = create_access_token(
        str(user["_id"])
    )

    # -----------------------------------------------------
    # 5. Return token + current institutional identity
    # -----------------------------------------------------

    return {
        "message": "Login successful",

        "access_token": access_token,
        "token_type": "bearer",

        "user_id": str(
            user["_id"]
        ),

        "email": user["email"],

        "professional_role": user.get(
            "professional_role"
        ),

        "department_id": (
            str(user["department_id"])
            if user.get("department_id")
            else None
        ),

        "role_verified": user.get(
            "role_verified",
            False
        ),
    }