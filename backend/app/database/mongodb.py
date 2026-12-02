import os

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient


load_dotenv()


# ============================================================
# DATABASE CONFIGURATION
# ============================================================

MONGODB_URI = os.getenv("MONGODB_URI")
DATABASE_NAME = os.getenv("DATABASE_NAME")


if not MONGODB_URI:
    raise RuntimeError(
        "MONGODB_URI is not configured in the environment"
    )

if not DATABASE_NAME:
    raise RuntimeError(
        "DATABASE_NAME is not configured in the environment"
    )


# ============================================================
# MONGODB CLIENT
# ============================================================

client = AsyncIOMotorClient(MONGODB_URI)

db = client[DATABASE_NAME]


# ============================================================
# DATABASE CONNECTION CHECK
# ============================================================

async def check_database_connection():
    await client.admin.command("ping")
    print("MongoDB connection successful")


# ============================================================
# GET DATABASE
# ============================================================

def get_database():
    return db


# ============================================================
# DATABASE INDEXES
# ============================================================

async def create_database_indexes():

    # ========================================================
    # ORGANIZATION MEMBERS
    # ========================================================

    # Same institutional email cannot appear twice
    # inside the same organization.
    await db.organization_members.create_index(
        [
            ("organization_id", 1),
            ("email", 1),
        ],
        unique=True,
        name="unique_organization_member_email",
    )

    await db.organization_members.create_index(
        "organization_id",
        name="organization_members_by_organization",
    )

    await db.organization_members.create_index(
        "email",
        name="organization_members_by_email",
    )


    # ========================================================
    # ROLE PERMISSIONS
    # ========================================================

    # One permission configuration per normalized role
    # inside each organization.
    await db.role_permissions.create_index(
        [
            ("organization_id", 1),
            ("normalized_role", 1),
        ],
        unique=True,
        name="unique_organization_role_permission",
    )


    # ========================================================
    # USERS
    # ========================================================

    # User email should uniquely identify an account.
    await db.users.create_index(
        "email",
        unique=True,
        name="unique_user_email",
    )

    await db.users.create_index(
        "organization_id",
        name="users_by_organization",
    )

    await db.users.create_index(
        "department_id",
        name="users_by_department",
    )


    # ========================================================
    # OTP VERIFICATIONS
    # ========================================================

    # Used frequently during OTP verification / registration.
    await db.otp_verifications.create_index(
        "email",
        name="otp_by_email",
    )


    # ========================================================
    # CASE ARCHIVE
    # ========================================================

    await db.case_archive.create_index(
        [
            ("created_at", -1),
        ],
        name="cases_by_created_at",
    )

    await db.case_archive.create_index(
        [
            ("author_id", 1),
            ("created_at", -1),
        ],
        name="cases_by_author",
    )

    # Important for Learning Chatbot retrieval.
    await db.case_archive.create_index(
        [
            ("status", 1),
            ("created_at", -1),
        ],
        name="cases_by_status",
    )

    # One private conversation per reviewer and published case.
    await db.case_reviews.create_index(
        [("case_id", 1), ("reviewer_id", 1)],
        unique=True,
        name="unique_case_review_case_reviewer",
    )
    await db.case_reviews.create_index(
        [("author_id", 1), ("updated_at", -1)],
        name="case_reviews_by_author",
    )
    await db.case_reviews.create_index(
        [("reviewer_id", 1), ("updated_at", -1)],
        name="case_reviews_by_reviewer",
    )
    await db.case_review_messages.create_index(
        [("review_id", 1), ("created_at", 1), ("_id", 1)],
        name="case_review_messages_chronological",
    )

    await db.case_comments.create_index(
        [("case_id", 1), ("created_at", 1)],
        name="case_comments_chronological",
    )
    await db.case_comments.create_index(
        "parent_comment_id",
        name="case_comment_replies",
    )
    await db.case_comment_likes.create_index(
        [("comment_id", 1), ("user_id", 1)],
        unique=True,
        name="unique_case_comment_like",
    )
    await db.case_comment_likes.create_index(
        "case_id",
        name="case_comment_likes_by_case",
    )

    # Supports bounded startup recovery of abandoned or failed attachment deletes.
    await db["case_attachments.files"].create_index(
        [
            ("metadata.storage_state", 1),
            ("uploadDate", 1),
        ],
        name="case_attachments_cleanup_state",
    )


    # ========================================================
    # CASE LIKES
    # ========================================================

    # A user can like a particular case only once.
    await db.case_votes.create_index(
        [
            ("case_id", 1),
            ("user_id", 1),
        ],
        unique=True,
        name="unique_case_like",
    )

    await db.case_votes.create_index(
        "case_id",
        name="case_likes_by_case",
    )

    await db.case_votes.create_index(
        "user_id",
        name="case_likes_by_user",
    )


    # ========================================================
    # SAVED CASES
    # ========================================================

    # A user can save a particular case only once.
    await db.saved_cases.create_index(
        [
            ("case_id", 1),
            ("user_id", 1),
        ],
        unique=True,
        name="unique_saved_case",
    )

    await db.saved_cases.create_index(
        [
            ("user_id", 1),
            ("saved_at", -1),
        ],
        name="saved_cases_by_user",
    )


    # ========================================================
    # CHALLENGES
    # ========================================================

    await db.challenges.create_index(
        [
            ("created_at", -1),
        ],
        name="challenges_by_created_at",
    )

    await db.challenges.create_index(
        [
            ("author_id", 1),
            ("created_at", -1),
        ],
        name="challenges_by_author",
    )


    # ========================================================
    # SAVED CHALLENGES
    # ========================================================

    # A user can save a challenge only once.
    await db.saved_challenges.create_index(
        [
            ("challenge_id", 1),
            ("user_id", 1),
        ],
        unique=True,
        name="unique_saved_challenge",
    )

    await db.saved_challenges.create_index(
        [
            ("user_id", 1),
            ("saved_at", -1),
        ],
        name="saved_challenges_by_user",
    )


    # ========================================================
    # CHALLENGE COMMENTS
    # ========================================================

    await db.challenge_comments.create_index(
        [
            ("challenge_id", 1),
            ("created_at", 1),
        ],
        name="challenge_comments_by_challenge",
    )

    await db.challenge_comments.create_index(
        "parent_comment_id",
        name="challenge_comment_replies",
    )


    # ========================================================
    # CBC REPORTS
    # ========================================================

    await db.cbc_reports.create_index(
        [
            ("user_id", 1),
            ("created_at", -1),
        ],
        name="cbc_reports_by_user",
    )


    # ========================================================
    # MORPHOLOGY SESSIONS
    # ========================================================

    await db.morphology_sessions.create_index(
        [
            ("user_id", 1),
            ("updated_at", -1),
        ],
        name="morphology_sessions_by_user",
    )


    # ========================================================
    # SAVED AI ANALYSES
    # ========================================================

    await db.ai_analyses.create_index(
        [
            ("sender_id", 1),
            ("created_at", -1),
        ],
        name="ai_analyses_by_sender",
    )

    await db.ai_analyses.create_index(
        [
            ("source_module", 1),
            ("source_record_id", 1),
        ],
        name="ai_analyses_by_source_record",
    )
    await db.ai_analyses.create_index(
        "source_key",
        unique=True,
        partialFilterExpression={"source_key": {"$type": "string"}},
        name="unique_ai_analysis_source_record",
    )

    await db.ai_analyses.create_index(
        [
            ("organization_id", 1),
            ("created_at", -1),
        ],
        name="ai_analyses_by_organization",
    )

    # ========================================================
    # AI ANALYSIS REVIEW ROUNDS AND ASSIGNMENTS
    # ========================================================

    await db.ai_analysis_review_rounds.create_index(
        [("analysis_id", 1), ("round_number", 1)],
        unique=True,
        name="unique_ai_analysis_round_number",
    )
    await db.ai_analysis_review_rounds.create_index(
        [("analysis_id", 1), ("sender_id", 1), ("idempotency_key", 1)],
        unique=True,
        name="unique_ai_analysis_round_request",
    )
    await db.ai_analysis_review_rounds.create_index(
        [("analysis_id", 1), ("creation_state", 1), ("round_number", -1)],
        name="ai_analysis_rounds_by_analysis",
    )
    await db.ai_analysis_reviews.create_index(
        [("round_id", 1), ("reviewer_id", 1)],
        unique=True,
        name="unique_ai_analysis_reviewer_per_round",
    )
    await db.ai_analysis_reviews.create_index(
        [("sender_id", 1), ("created_at", -1), ("_id", -1)],
        name="ai_analysis_reviews_by_sender",
    )
    await db.ai_analysis_reviews.create_index(
        [("reviewer_id", 1), ("status", 1), ("created_at", -1), ("_id", -1)],
        name="ai_analysis_reviews_by_reviewer",
    )
    await db.ai_analysis_reviews.create_index(
        [("analysis_id", 1), ("round_id", 1)],
        name="ai_analysis_reviews_by_analysis_round",
    )


    # ========================================================
    # LEARNING SESSIONS
    # ========================================================

    await db.learning_sessions.create_index(
        [
            ("user_id", 1),
            ("updated_at", -1),
        ],
        name="learning_sessions_by_user",
    )


    # ========================================================
    # LEARNING MESSAGES
    # ========================================================

    await db.learning_messages.create_index(
        [
            ("session_id", 1),
            ("created_at", 1),
        ],
        name="learning_messages_by_session",
    )


    print("Database indexes ready")
