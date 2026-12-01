from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.database.mongodb import (
    check_database_connection,
    create_database_indexes,
    get_database,
)

from app.routes.organizations import router as organizations_router
from app.routes.auth import router as auth_router
from app.routes.users import router as users_router
from app.routes.cases import router as cases_router
from app.routes.case_reviews import router as case_reviews_router
from app.routes.ai_analysis_reviews import router as ai_analysis_reviews_router
from app.routes.challenges import router as challenges_router
from app.routes.cbc import router as cbc_router
from app.routes.morphology import router as morphology_router
from app.routes.learning import router as learning_router
from app.services.case_attachment_storage import recover_case_attachment_cleanup
from app.services.challenge_attachment_storage import recover_challenge_attachment_cleanup
from app.services.profile_avatar_storage import recover_profile_avatar_cleanup


# ============================================================
# FASTAPI APPLICATION
# ============================================================

app = FastAPI(
    title="HemaHub API",
    version="1.0.0",
)


# ============================================================
# CORS
# ============================================================
#
# Development configuration.
#
# This allows the Expo / React Native frontend and local
# development clients to communicate with the backend.
#
# Before a real production deployment, this should be
# restricted to the actual production frontend origin(s).
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# STARTUP
# ============================================================

@app.on_event("startup")
async def startup_event():
    """
    Verify MongoDB connectivity and ensure required
    database indexes exist when HemaHub starts.
    """

    await check_database_connection()
    await create_database_indexes()
    await recover_case_attachment_cleanup(get_database())
    await recover_challenge_attachment_cleanup(get_database())
    await recover_profile_avatar_cleanup(get_database())


# ============================================================
# ROOT
# ============================================================

@app.get("/")
async def root():
    return {
        "message": "HemaHub API is running",
        "version": "1.0.0",
    }


# ============================================================
# ROUTERS
# ============================================================

app.include_router(organizations_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(cases_router)
app.include_router(case_reviews_router)
app.include_router(ai_analysis_reviews_router)
app.include_router(challenges_router)
app.include_router(cbc_router)
app.include_router(morphology_router)
app.include_router(learning_router)
