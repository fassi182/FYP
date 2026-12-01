# ============================================================
# HEMAHUB PERMISSION CONSTANTS
# ============================================================
#
# Define restricted application permissions here.
#
# Always use these constants instead of writing permission
# strings manually throughout the application.
#
# This allows HemaHub to add more permissions later without
# redesigning the role system.
# ============================================================


# ------------------------------------------------------------
# CASE ARCHIVE PERMISSIONS
# ------------------------------------------------------------

PERMISSION_CASE_ARCHIVE_PUBLISH = "case_archive_publish"

# Private case review is configured independently from public publishing.
PERMISSION_CASE_ARCHIVE_REVIEW = "case_archive_review"

PERMISSION_CASE_ARCHIVE_VALIDATE = "case_archive_validate"

PERMISSION_CASE_ARCHIVE_MODERATE = "case_archive_moderate"


# ------------------------------------------------------------
# AI ANALYSIS REVIEW PERMISSIONS
# ------------------------------------------------------------

PERMISSION_AI_ANALYSIS_REVIEW = "ai_analysis_review"


# ------------------------------------------------------------
# CHALLENGE PERMISSIONS
# ------------------------------------------------------------

PERMISSION_CHALLENGE_MODERATE = "challenge_moderate"


# ------------------------------------------------------------
# ADMINISTRATIVE PERMISSIONS
# ------------------------------------------------------------

PERMISSION_ROLE_REVIEW = "role_review"
