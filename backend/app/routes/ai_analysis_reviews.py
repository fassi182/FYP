"""Independent peer-review requests for immutable saved AI analyses."""
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from gridfs.errors import NoFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.core.security import get_current_user_id
from app.database.mongodb import get_database
from app.services.ai_analysis_review_service import (
    _oid, active_identity, create_or_resume_round, get_user, review_detail, serialize,
)
from app.services.permission_service import sync_user_institutional_identity, to_object_id

router = APIRouter(prefix="/ai-analysis-reviews", tags=["AI Analysis Reviews"])


class CreateRoundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewer_ids: list[str] = Field(min_length=1, max_length=50)
    sender_message: str | None = Field(default=None, max_length=5000)

    @field_validator("sender_message")
    @classmethod
    def clean_message(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("Sender message cannot be blank")
        return value


class CorrectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field_id: str = Field(min_length=1, max_length=300)
    corrected_value: str | int | float | bool | None
    explanation: str | None = Field(default=None, max_length=3000)

    @field_validator("field_id")
    @classmethod
    def clean_field(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Correction field cannot be blank")
        return value

    @field_validator("explanation")
    @classmethod
    def clean_explanation(cls, value):
        return value.strip() if value is not None else None


class SubmitReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    review_corrections: list[CorrectionInput] = Field(default_factory=list, max_length=100)
    review_description: str = Field(min_length=1, max_length=10000)

    @field_validator("review_description")
    @classmethod
    def require_description(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Review description cannot be blank")
        return value


def _field_values(value, prefix=""):
    values = {}
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            values.update(_field_values(item, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            child = f"{prefix}.{index}" if prefix else str(index)
            values.update(_field_values(item, child))
    else:
        values[prefix] = value
    return values


async def _sender_context(db, user_id):
    user = await get_user(db, user_id)
    identity = await active_identity(db, user)
    if not identity:
        raise HTTPException(403, "An active verified organization role with AI review permission is required")
    return identity, to_object_id(identity.get("organization_id"))


async def _eligible_reviewer(db, reviewer_id, organization_id):
    user = await db.users.find_one({"_id": reviewer_id})
    if not user:
        return None
    identity = await active_identity(db, user)
    if not identity or to_object_id(identity.get("organization_id")) != organization_id:
        return None
    return identity


async def _round_for_review(db, review):
    return await db.ai_analysis_review_rounds.find_one({
        "_id": review["round_id"], "creation_state": "complete",
    })


@router.get("/reviewers")
async def list_eligible_reviewers(user_id: str = Depends(get_current_user_id)):
    db = get_database()
    sender, organization_id = await _sender_context(db, user_id)
    members = db.organization_members.find({"organization_id": organization_id, "status": "active"})
    reviewers, seen = [], set()
    async for member in members:
        email = (member.get("email") or "").strip().lower()
        if not email:
            continue
        user = await db.users.find_one({"email": email})
        if not user or user["_id"] == sender["_id"] or user["_id"] in seen:
            continue
        identity = await _eligible_reviewer(db, user["_id"], organization_id)
        if not identity:
            continue
        seen.add(user["_id"])
        reviewers.append({
            "user_id": str(user["_id"]), "name": user.get("name"),
            "professional_role": identity.get("professional_role"),
            "department_id": str(identity["department_id"]) if identity.get("department_id") else None,
        })
    return {"reviewers": reviewers}


@router.get("/analysis-reference/{source_module}/{source_record_id}")
async def get_analysis_reference(
    source_module: str, source_record_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """Resolve a caller-owned source record to its saved-analysis ID for sharing."""
    if source_module not in {"morphology", "cbc"}:
        raise HTTPException(400, "Invalid source module")
    db = get_database()
    sender, organization_id = await _sender_context(db, user_id)
    source_id = _oid(source_record_id, "source record")
    analysis = await db.ai_analyses.find_one({
        "sender_id": sender["_id"], "source_module": source_module,
        "source_record_id": source_id,
    })
    if not analysis:
        raise HTTPException(404, "Saved analysis not found")
    if not organization_id or to_object_id(analysis.get("organization_id")) != organization_id:
        raise HTTPException(404, "Saved analysis not found")
    return {
        "analysis_id": str(analysis["_id"]),
        "source_module": source_module,
        "source_record_id": str(source_id),
    }


@router.post("/analyses/{analysis_id}/rounds", status_code=201)
async def create_review_round(
    analysis_id: str, data: CreateRoundRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=200),
    user_id: str = Depends(get_current_user_id),
):
    db = get_database()
    sender_oid = _oid(user_id, "user")
    analysis_oid = _oid(analysis_id, "analysis")
    existing_request = await db.ai_analysis_review_rounds.find_one({
        "analysis_id": analysis_oid, "sender_id": sender_oid, "idempotency_key": idempotency_key,
    })
    analysis = await db.ai_analyses.find_one({"_id": analysis_oid, "sender_id": sender_oid})
    if not analysis:
        raise HTTPException(404, "Saved analysis not found")
    analysis_org = to_object_id(analysis.get("organization_id"))
    if existing_request:
        sender = await db.users.find_one({"_id": sender_oid})
        organization_id = analysis_org
        if not sender or not organization_id or existing_request.get("organization_id") != organization_id:
            raise HTTPException(404, "Review request not found")
    else:
        sender, organization_id = await _sender_context(db, user_id)
        if not analysis_org or analysis_org != organization_id:
            raise HTTPException(403, "Saved analysis does not belong to your current organization")
    reviewer_ids = [_oid(item, "reviewer") for item in data.reviewer_ids]
    if len(set(reviewer_ids)) != len(reviewer_ids):
        raise HTTPException(400, "Reviewer IDs must be unique")
    if sender["_id"] in reviewer_ids:
        raise HTTPException(400, "You cannot assign yourself to review this analysis")
    if not existing_request:
        for reviewer_id in reviewer_ids:
            if not await _eligible_reviewer(db, reviewer_id, organization_id):
                raise HTTPException(400, "Every reviewer must be an active eligible member of your organization")
    round_doc, reviews, created = await create_or_resume_round(
        db, analysis=analysis, sender=sender, reviewer_ids=reviewer_ids,
        sender_message=data.sender_message, idempotency_key=idempotency_key,
    )
    return {
        "round": {"id": str(round_doc["_id"]), "analysis_id": str(round_doc["analysis_id"]),
                  "round_number": round_doc["round_number"], "created_at": serialize(round_doc["created_at"])},
        "reviews": [{"id": str(row["_id"]), "reviewer_id": str(row["reviewer_id"]), "status": row["status"]}
                    for row in reviews],
        "created": created,
    }


async def _list_for_participant(db, *, query, participant, skip, limit, sent):
    query["removed_by_sender_at" if sent else "removed_by_reviewer_at"] = None
    cursor = db.ai_analysis_reviews.find(query).sort([("created_at", -1), ("_id", -1)]).skip(skip).limit(limit)
    # Review lists are paginated, and incomplete round documents are excluded.
    rows = await cursor.to_list(length=limit)
    visible = []
    for row in rows:
        round_doc = await _round_for_review(db, row)
        if not round_doc:
            continue
        analysis = await db.ai_analyses.find_one({"_id": row["analysis_id"]})
        if not analysis:
            continue
        other_id = row["reviewer_id"] if sent else row["sender_id"]
        other = await participant_summary_for_list(db, other_id, row, sent)
        result = {
            "id": str(row["_id"]), "analysis_id": str(row["analysis_id"]),
            "round_number": round_doc["round_number"], "source_module": analysis["source_module"],
            "status": row["status"], "sender_message": row.get("sender_message"),
            "created_at": serialize(row.get("created_at")), "submitted_at": serialize(row.get("submitted_at")),
        }
        result["reviewer" if sent else "sender"] = other
        if sent and row.get("status") == "reviewed":
            result["review_description"] = row.get("review_description")
            result["correction_count"] = len(row.get("review_corrections") or [])
        visible.append(result)
    return {"reviews": visible, "skip": skip, "limit": limit}


async def participant_summary_for_list(db, other_id, review, sent):
    user = await db.users.find_one({"_id": other_id})
    if sent:
        return {"user_id": str(other_id), "name": (user or {}).get("name") or review.get("reviewer_name"),
                "professional_role": review.get("reviewer_role")}
    return {"user_id": str(other_id), "name": (user or {}).get("name") or review.get("sender_name"),
            "professional_role": review.get("sender_role")}


@router.get("/received")
async def list_received_reviews(user_id: str = Depends(get_current_user_id),
                                skip: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
    db = get_database()
    return await _list_for_participant(db, query={"reviewer_id": _oid(user_id, "user")},
                                       participant=user_id, skip=skip, limit=limit, sent=False)


@router.get("/sent")
async def list_sent_reviews(user_id: str = Depends(get_current_user_id),
                            skip: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
    db = get_database()
    return await _list_for_participant(db, query={"sender_id": _oid(user_id, "user")},
                                       participant=user_id, skip=skip, limit=limit, sent=True)


async def _get_participant_review(db, review_id, user_id):
    review_oid, current = _oid(review_id, "review"), _oid(user_id, "user")
    review = await db.ai_analysis_reviews.find_one({"_id": review_oid})
    if not review or current not in (review.get("sender_id"), review.get("reviewer_id")):
        raise HTTPException(404, "Review request not found")
    if not await _round_for_review(db, review):
        raise HTTPException(404, "Review request not found")
    return review, current


@router.get("/{review_id}")
async def get_review_detail(review_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    review, current = await _get_participant_review(db, review_id, user_id)
    return await review_detail(db, review, current_user_id=current)


@router.post("/{review_id}/submit")
async def submit_review(review_id: str, data: SubmitReviewRequest,
                        user_id: str = Depends(get_current_user_id)):
    db = get_database()
    review, current = await _get_participant_review(db, review_id, user_id)
    if current != review["reviewer_id"]:
        raise HTTPException(404, "Review request not found")
    analysis = await db.ai_analyses.find_one({"_id": review["analysis_id"]})
    if not analysis:
        raise HTTPException(404, "Saved analysis not found")
    output_key = "analysis" if analysis["source_module"] == "morphology" else "report"
    field_values = _field_values(analysis["source_output"][output_key])
    corrections, seen_fields = [], set()
    for correction in data.review_corrections:
        field_id = correction.field_id
        if field_id not in field_values:
            raise HTTPException(400, f"Unknown correction field: {field_id}")
        if field_id in seen_fields:
            raise HTTPException(400, "Correction fields must be unique")
        if not isinstance(correction.corrected_value, (str, int, float, bool, type(None))):
            raise HTTPException(400, "Corrected values must be individual scalar findings")
        seen_fields.add(field_id)
        corrections.append({
            "field_id": field_id, "original_value": field_values[field_id],
            "corrected_value": correction.corrected_value, "explanation": correction.explanation,
        })
    now = datetime.now(timezone.utc)
    result = await db.ai_analysis_reviews.update_one(
        {"_id": review["_id"], "reviewer_id": current, "status": "pending"},
        {"$set": {"status": "reviewed", "review_corrections": corrections,
                   "review_description": data.review_description, "submitted_at": now}},
    )
    if not result.matched_count:
        current_doc = await db.ai_analysis_reviews.find_one({"_id": review["_id"]})
        if current_doc and current_doc.get("status") == "reviewed":
            raise HTTPException(409, "This review has already been submitted")
        raise HTTPException(404, "Review request not found")
    updated = await db.ai_analysis_reviews.find_one({"_id": review["_id"]})
    return {"review": (await review_detail(db, updated, current_user_id=current))["review"]}


@router.delete("/{review_id}/remove")
async def hide_review(review_id: str, user_id: str = Depends(get_current_user_id)):
    db = get_database()
    review, current = await _get_participant_review(db, review_id, user_id)
    if current == review["sender_id"]:
        field = "removed_by_sender_at"
        participant_field = "sender_id"
    else:
        field = "removed_by_reviewer_at"
        participant_field = "reviewer_id"
    await db.ai_analysis_reviews.update_one(
        {"_id": review["_id"], participant_field: current},
        {"$set": {field: datetime.now(timezone.utc)}},
    )
    return {"removed": True}


async def retrieve_source_for_review_user(db, analysis_id, user_id):
    """Owner or assigned reviewer may retrieve; a bare analysis/GridFS ID cannot grant access."""
    analysis_oid, current = _oid(analysis_id, "analysis"), _oid(user_id, "user")
    analysis = await db.ai_analyses.find_one({"_id": analysis_oid})
    if not analysis:
        raise HTTPException(404, "Saved analysis not found")
    if analysis.get("sender_id") != current:
        assigned = await db.ai_analysis_reviews.find_one({
            "analysis_id": analysis_oid, "reviewer_id": current,
        })
        if not assigned or not await _round_for_review(db, assigned):
            raise HTTPException(404, "Saved analysis not found")
    source = analysis.get("source_input") or {}
    if source.get("availability") != "available":
        raise HTTPException(404, "Source file is unavailable")
    storage = source.get("storage") or {}
    bucket_name = storage.get("bucket")
    if bucket_name not in {"morphology_assets", "cbc_assets"}:
        raise HTTPException(404, "Source file not found")
    try:
        stream = await AsyncIOMotorGridFSBucket(db, bucket_name=bucket_name).open_download_stream(storage["file_id"])
        data = await stream.read()
    except NoFile as exc:
        raise HTTPException(404, "Source file not found") from exc
    from fastapi import Response
    return Response(data, media_type=source.get("mime_type"), headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/analyses/{analysis_id}/source")
async def get_review_source(analysis_id: str, user_id: str = Depends(get_current_user_id)):
    return await retrieve_source_for_review_user(get_database(), analysis_id, user_id)
