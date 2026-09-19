from bson import ObjectId
from datetime import datetime, timezone

from app.database.mongodb import get_database


# ============================================================
# ROLE NORMALIZATION
# ============================================================

def normalize_role_name(role_name: str | None) -> str:
    """
    Normalize an institutional role name for database lookup.

    Examples:

    "Medical Laboratory Technologist"
    " medical laboratory technologist "
    "MEDICAL LABORATORY TECHNOLOGIST"

    all become:

    "medical laboratory technologist"
    """

    if not role_name:
        return ""

    return " ".join(
        role_name.strip().lower().split()
    )


# ============================================================
# OBJECT ID HELPER
# ============================================================

def to_object_id(value):
    """
    Safely convert a value to MongoDB ObjectId.

    Returns None if the value is invalid.
    """

    if isinstance(value, ObjectId):
        return value

    if not value:
        return None

    if not ObjectId.is_valid(str(value)):
        return None

    return ObjectId(str(value))


# ============================================================
# GET CURRENT INSTITUTIONAL MEMBER
# ============================================================

async def get_current_institutional_member(
    organization_id,
    email: str | None,
):
    """
    Find the user's CURRENT institutional record.

    organization_members is the source of truth for:

    - professional_role
    - department_id
    - institutional status

    Only active institutional members are returned.
    """

    db = get_database()

    organization_object_id = to_object_id(
        organization_id
    )

    if not organization_object_id:
        return None

    if not email:
        return None

    normalized_email = email.strip().lower()

    member = await db.organization_members.find_one({
        "organization_id": organization_object_id,
        "email": normalized_email,
        "status": "active",
    })

    return member


# ============================================================
# SYNC USER WITH INSTITUTIONAL MEMBER
# ============================================================

async def sync_user_institutional_identity(
    user,
):
    """
    Synchronize a user's institutional identity with the
    current organization_members record.

    organization_members is treated as the source of truth.

    The user cannot directly control:

    - department_id
    - professional_role
    - role_verified

    If the institutional member is active, the user's current
    department and professional role are synchronized.

    If no active institutional record exists, role_verified
    becomes False.

    Returns the updated user document.
    """

    db = get_database()

    if not user:
        return None

    user_id = user.get("_id")
    organization_id = user.get("organization_id")
    email = user.get("email")

    if not user_id:
        return user

    # --------------------------------------------------------
    # Find CURRENT active institutional member
    # --------------------------------------------------------

    member = await get_current_institutional_member(
        organization_id=organization_id,
        email=email,
    )

    # --------------------------------------------------------
    # Member missing/inactive
    # --------------------------------------------------------
    #
    # If there is no active institutional record anymore,
    # remove verified-role privileges.
    # --------------------------------------------------------

    if not member:
        if user.get("role_verified") is not False:
            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

        user["role_verified"] = False

        return user

    # --------------------------------------------------------
    # Read CURRENT institutional information
    # --------------------------------------------------------

    current_role = member.get(
        "professional_role"
    )

    current_department_id = member.get(
        "department_id"
    )

    # --------------------------------------------------------
    # Validate institutional information
    # --------------------------------------------------------

    if not current_role:
        if user.get("role_verified") is not False:
            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

        user["role_verified"] = False

        return user

    department_object_id = to_object_id(
        current_department_id
    )

    if not department_object_id:
        if user.get("role_verified") is not False:
            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

        user["role_verified"] = False

        return user

    # --------------------------------------------------------
    # Verify department still exists and belongs to org
    # --------------------------------------------------------

    organization_object_id = to_object_id(
        organization_id
    )

    if not organization_object_id:
        user["role_verified"] = False
        return user

    department = await db.departments.find_one({
        "_id": department_object_id,
        "organization_id": organization_object_id,
        "is_active": True,
    })

    if not department:
        # Some existing department schemas may not store
        # organization_id directly. Fall back to validating
        # against the organization's departments array.

        organization = await db.organizations.find_one({
            "_id": organization_object_id,
            "is_active": True,
        })

        if not organization:
            user["role_verified"] = False

            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

            return user

        organization_departments = organization.get(
            "departments",
            []
        )

        department_belongs_to_org = any(
            str(item) == str(department_object_id)
            for item in organization_departments
        )

        if not department_belongs_to_org:
            user["role_verified"] = False

            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

            return user

        # Department belongs to organization.
        # Now make sure department itself exists.
        department = await db.departments.find_one({
            "_id": department_object_id
        })

        if not department:
            user["role_verified"] = False

            await db.users.update_one(
                {
                    "_id": user_id
                },
                {
                    "$set": {
                        "role_verified": False,
                        "institutional_updated_at":
                            datetime.now(timezone.utc),
                    }
                }
            )

            return user

    # --------------------------------------------------------
    # Build synchronization update
    # --------------------------------------------------------

    update_data = {}

    if user.get("professional_role") != current_role:
        update_data["professional_role"] = current_role

    if (
        str(user.get("department_id"))
        != str(department_object_id)
    ):
        update_data["department_id"] = (
            department_object_id
        )

    if user.get("role_verified") is not True:
        update_data["role_verified"] = True

    # --------------------------------------------------------
    # Update user only when something changed
    # --------------------------------------------------------

    if update_data:
        update_data["institutional_updated_at"] = (
            datetime.now(timezone.utc)
        )

        await db.users.update_one(
            {
                "_id": user_id
            },
            {
                "$set": update_data
            }
        )

        # Keep the in-memory user document synchronized too.
        user.update(update_data)

    return user


# ============================================================
# GET ROLE PERMISSION RECORD
# ============================================================

async def get_role_permission(
    organization_id,
    professional_role: str | None,
):
    """
    Get the permission configuration for a professional role
    inside a specific organization.

    Permissions are organization-specific.

    If the role has not been configured in role_permissions,
    this function returns None.
    """

    db = get_database()

    if not professional_role:
        return None

    organization_object_id = to_object_id(
        organization_id
    )

    if not organization_object_id:
        return None

    # --------------------------------------------------------
    # Normalize role name
    # --------------------------------------------------------

    normalized_role = normalize_role_name(
        professional_role
    )

    if not normalized_role:
        return None

    # --------------------------------------------------------
    # Find role permission configuration
    # --------------------------------------------------------

    return await db.role_permissions.find_one({
        "organization_id": organization_object_id,
        "normalized_role": normalized_role,
    })


# ============================================================
# CHECK SPECIFIC PERMISSION
# ============================================================

async def has_permission(
    organization_id,
    professional_role: str | None,
    role_verified: bool,
    permission: str,
) -> bool:
    """
    Check whether a verified institutional role has a
    specific HemaHub permission.

    Security behavior:

    1. Role not institution-verified
       -> DENY

    2. Role missing
       -> DENY

    3. Role not configured in role_permissions
       -> DENY

    4. Permission missing from role configuration
       -> DENY

    5. Permission explicitly True
       -> ALLOW

    This is a fail-closed permission system.
    """

    # --------------------------------------------------------
    # 1. Institutional role must be verified
    # --------------------------------------------------------

    if not role_verified:
        return False

    # --------------------------------------------------------
    # 2. Professional role must exist
    # --------------------------------------------------------

    if not professional_role:
        return False

    # --------------------------------------------------------
    # 3. Find permission configuration
    # --------------------------------------------------------

    role_record = await get_role_permission(
        organization_id=organization_id,
        professional_role=professional_role,
    )

    if not role_record:
        return False

    # --------------------------------------------------------
    # 4. Read permissions
    # --------------------------------------------------------

    permissions = role_record.get(
        "permissions",
        {}
    )

    # --------------------------------------------------------
    # 5. Check requested permission
    # --------------------------------------------------------

    return permissions.get(
        permission,
        False
    ) is True


# ============================================================
# CHECK USER PERMISSION USING CURRENT INSTITUTIONAL DATA
# ============================================================

async def user_has_permission(
    user,
    permission: str,
) -> bool:
    """
    Recommended permission checker for protected endpoints.

    This function:

    1. Reads CURRENT organization_members data.
    2. Synchronizes users.professional_role.
    3. Synchronizes users.department_id.
    4. Synchronizes role_verified.
    5. Checks role_permissions.
    6. Returns True/False.

    Protected endpoints should prefer this function instead
    of trusting the role stored in users directly.
    """

    if not user:
        return False

    synced_user = await sync_user_institutional_identity(
        user
    )

    if not synced_user:
        return False

    return await has_permission(
        organization_id=synced_user.get(
            "organization_id"
        ),
        professional_role=synced_user.get(
            "professional_role"
        ),
        role_verified=synced_user.get(
            "role_verified",
            False
        ),
        permission=permission,
    )