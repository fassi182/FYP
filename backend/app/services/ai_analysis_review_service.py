"""Authorization and persistence helpers for saved-analysis peer reviews."""
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.core.permissions import PERMISSION_AI_ANALYSIS_REVIEW
from app.services.permission_service import (
    sync_user_institutional_identity,
    to_object_id,
    user_has_permission,
)


def _oid(value, label):
    result = to_object_id(value)
    if not result:
        raise HTTPException(400, f"Invalid {label} ID")
    return result


async def get_user(db, user_id):
    user = await db.users.find_one({"_id": _oid(user_id, "user")})
    if not user:
        raise HTTPException(404, "User not found")
    return user


async def active_identity(db, user):
    """Return current synchronized org identity; fail closed if inactive."""
    synced = await sync_user_institutional_identity(user)
    org_id = to_object_id((synced or {}).get("organization_id"))
    if not synced or synced.get("role_verified") is not True or not org_id:
        return None
    if not await user_has_permission(synced, PERMISSION_AI_ANALYSIS_REVIEW):
        return None
    return synced


async def participant_summary(db, user_id, *, captured_name=None, captured_role=None):
    user = await db.users.find_one({"_id": user_id})
    return {
        "user_id": str(user_id),
        "name": (user or {}).get("name") or captured_name,
        "professional_role": captured_role,
    }


def serialize(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {key: serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize(item) for item in value]
    return value


async def latest_round(db, analysis_id):
    rows = await db.ai_analysis_review_rounds.find({"analysis_id": analysis_id}).sort(
        [("round_number", -1), ("_id", -1)]
    ).limit(1).to_list(length=1)
    return rows[0] if rows else None


async def create_or_resume_round(db, *, analysis, sender, reviewer_ids, sender_message, idempotency_key):
    analysis_id = analysis["_id"]
    wanted = sorted(reviewer_ids, key=str)
    existing_request = await db.ai_analysis_review_rounds.find_one({
        "analysis_id": analysis_id, "sender_id": sender["_id"], "idempotency_key": idempotency_key,
    })
    if existing_request:
        if (sorted(existing_request.get("reviewer_ids", []), key=str) != wanted or
                existing_request.get("sender_message") != sender_message):
            raise HTTPException(409, "Idempotency key was already used for a different request")
        if existing_request.get("creation_state") == "complete":
            reviews = await db.ai_analysis_reviews.find({"round_id": existing_request["_id"]}).to_list(length=100)
            return existing_request, reviews, False
        latest = existing_request
        round_doc = existing_request
    else:
        latest = await latest_round(db, analysis_id)
        round_doc = None
    if latest and not existing_request:
        prior_ids = sorted(latest.get("reviewer_ids", []), key=str)
        same_request = prior_ids == wanted and latest.get("sender_message") == sender_message
        if latest.get("creation_state") == "creating":
            if not same_request or latest.get("idempotency_key") != idempotency_key:
                raise HTTPException(409, "A review round is being created; retry that request first")
            round_doc = latest
        else:
            prior_reviews = await db.ai_analysis_reviews.find({"round_id": latest["_id"]}).to_list(length=100)
            has_feedback = any(row.get("status") == "reviewed" for row in prior_reviews)
            if prior_reviews and not has_feedback:
                raise HTTPException(409, "At least one reviewer must submit feedback before starting another round")
            round_doc = None

    if round_doc is None:
        now = datetime.now(timezone.utc)
        round_number = (latest or {}).get("round_number", 0) + 1
        round_doc = {
            "_id": ObjectId(), "analysis_id": analysis_id, "sender_id": sender["_id"],
            "organization_id": analysis["organization_id"], "round_number": round_number,
            "reviewer_ids": wanted, "sender_message": sender_message,
            "idempotency_key": idempotency_key,
            "creation_state": "creating", "created_at": now, "updated_at": now,
        }
        try:
            await db.ai_analysis_review_rounds.insert_one(round_doc)
        except DuplicateKeyError as exc:
            raise HTTPException(409, "A review round was created concurrently; retry the request") from exc

    now = datetime.now(timezone.utc)
    inserted = []
    try:
        for reviewer_id in wanted:
            reviewer = await db.users.find_one({"_id": reviewer_id})
            if not reviewer:
                raise HTTPException(409, "A selected reviewer is no longer available")
            identity = await sync_user_institutional_identity(reviewer)
            review_doc = {
                "_id": ObjectId(), "analysis_id": analysis_id, "round_id": round_doc["_id"],
                "sender_id": sender["_id"], "reviewer_id": reviewer_id,
                "organization_id": analysis["organization_id"], "status": "pending",
                "sender_message": sender_message, "review_corrections": None,
                "review_description": None, "created_at": now, "submitted_at": None,
                "sender_name": sender.get("name"), "sender_role": sender.get("professional_role"),
                "reviewer_name": reviewer.get("name"),
                "reviewer_role": (identity or {}).get("professional_role"),
                "removed_by_sender_at": None, "removed_by_reviewer_at": None,
            }
            try:
                await db.ai_analysis_reviews.update_one(
                    {"round_id": round_doc["_id"], "reviewer_id": reviewer_id},
                    {"$setOnInsert": review_doc}, upsert=True,
                )
            except DuplicateKeyError:
                pass
            assigned = await db.ai_analysis_reviews.find_one({
                "round_id": round_doc["_id"], "reviewer_id": reviewer_id,
            })
            if not assigned:
                raise HTTPException(500, "Could not persist every review assignment")
            inserted.append(assigned)
        await db.ai_analysis_review_rounds.update_one(
            {"_id": round_doc["_id"], "creation_state": "creating"},
            {"$set": {"creation_state": "complete", "updated_at": datetime.now(timezone.utc)}},
        )
        round_doc["creation_state"] = "complete"
        return round_doc, inserted, True
    except Exception:
        # If cleanup fails, leave the round marked creating; the same request
        # can safely resume it and lists ignore incomplete rounds.
        try:
            await db.ai_analysis_reviews.delete_many({"round_id": round_doc["_id"]})
            await db.ai_analysis_review_rounds.delete_one({"_id": round_doc["_id"], "creation_state": "creating"})
        except Exception:
            pass
        raise


async def review_detail(db, review, *, current_user_id):
    round_doc = await db.ai_analysis_review_rounds.find_one({
        "_id": review["round_id"], "creation_state": "complete",
    })
    analysis = await db.ai_analyses.find_one({"_id": review["analysis_id"]})
    if not round_doc or not analysis:
        raise HTTPException(404, "Review request not found")
    from app.services.ai_analysis_service import serialize_saved_analysis
    saved = serialize_saved_analysis(analysis)
    source_input = dict(saved["source_input"])
    source_input["storage"] = {"available": source_input.get("availability") == "available"}
    if source_input.get("availability") == "available":
        source_input["url"] = f"/ai-analysis-reviews/analyses/{saved['id']}/source"
    sender = await participant_summary(db, review["sender_id"],
                                      captured_name=review.get("sender_name"), captured_role=review.get("sender_role"))
    reviewer = await participant_summary(db, review["reviewer_id"],
                                         captured_name=review.get("reviewer_name"), captured_role=review.get("reviewer_role"))
    review_data = {
        "id": str(review["_id"]), "analysis_id": str(review["analysis_id"]),
        "round_id": str(review["round_id"]), "round_number": round_doc["round_number"],
        "sender_id": str(review["sender_id"]), "reviewer_id": str(review["reviewer_id"]),
        "organization_id": str(review["organization_id"]), "status": review["status"],
        "sender_message": review.get("sender_message"),
        "review_corrections": review.get("review_corrections"),
        "review_description": review.get("review_description"),
        "created_at": review.get("created_at"), "submitted_at": review.get("submitted_at"),
    }
    detail = {
        "review": review_data, "round": {"id": str(round_doc["_id"]), "round_number": round_doc["round_number"]},
        "analysis": {key: saved.get(key) for key in (
            "id", "source_module", "source_record_id", "analysis_status", "created_at", "analyzed_at",
        )} | {"source_input": source_input, "source_output": saved["source_output"]},
        "sender": sender, "reviewer": reviewer,
    }
    # Sender-side round actions must account for reviewer requests hidden from
    # the sender's Sent list. Expose only whether the latest round has feedback,
    # without revealing other reviewers' identities or assignments.
    if current_user_id == review["sender_id"]:
        latest = await latest_round(db, analysis["_id"])
        latest_reviews = (
            await db.ai_analysis_reviews.find({"round_id": latest["_id"]}).to_list(length=100)
            if latest and latest.get("creation_state") == "complete"
            else []
        )
        detail["latest_round"] = {
            "round_number": latest["round_number"] if latest else 0,
            "can_start_another": any(row.get("status") == "reviewed" for row in latest_reviews),
        }
    return serialize(detail)
