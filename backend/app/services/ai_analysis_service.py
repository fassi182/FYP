"""Persistence helpers for immutable snapshots of completed AI analyses."""
from copy import deepcopy
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.database.mongodb import get_database
from app.services.permission_service import sync_user_institutional_identity, to_object_id


SOURCE_MODULES = {"morphology", "cbc"}
SCHEMA_VERSION = 1


def _required_object_id(value, label):
    object_id = to_object_id(value)
    if not object_id:
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return object_id


def _contains_binary(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True
    if isinstance(value, dict):
        return any(_contains_binary(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_binary(item) for item in value)
    return False


def _normalize_source_input(source_input):
    """Keep input metadata only; raw image/file bytes are never accepted."""
    if not isinstance(source_input, dict):
        raise HTTPException(400, "Source input metadata must be an object")
    if _contains_binary(source_input):
        raise HTTPException(400, "Source file bytes cannot be saved in ai_analyses")

    availability = source_input.get("availability")
    if availability not in {"available", "unavailable"}:
        raise HTTPException(400, "Source availability must be available or unavailable")

    size_bytes = source_input.get("size_bytes")
    if size_bytes is not None and (not isinstance(size_bytes, int) or size_bytes < 0):
        raise HTTPException(400, "Source file size must be a non-negative integer")

    storage = source_input.get("storage") or {}
    if not isinstance(storage, dict):
        raise HTTPException(400, "Source storage metadata must be an object")
    storage_type = storage.get("type")
    bucket = storage.get("bucket")
    file_id = storage.get("file_id")
    if availability == "available":
        if not storage_type or not bucket or not file_id:
            raise HTTPException(400, "Available source files require a storage reference")
        file_id = _required_object_id(file_id, "source file ID")
    else:
        # An unavailable file must not imply a reference that does not exist.
        storage_type = bucket = file_id = None

    return {
        "filename": source_input.get("filename"),
        "mime_type": source_input.get("mime_type"),
        "size_bytes": size_bytes,
        "storage": {
            "type": storage_type,
            "bucket": bucket,
            "file_id": file_id,
        },
        "availability": availability,
    }


def _normalize_output(source_module, source_output):
    key = "analysis" if source_module == "morphology" else "report"
    if not isinstance(source_output, dict) or not isinstance(source_output.get(key), dict):
        raise HTTPException(400, f"{source_module} output must contain an object named '{key}'")
    if _contains_binary(source_output):
        raise HTTPException(400, "Source output cannot contain binary file data")
    # Preserve the module's native shape without flattening or mutating it.
    return deepcopy({key: source_output[key]})


async def _verified_organization_id(db, sender_id):
    user = await db.users.find_one({"_id": sender_id})
    if not user:
        raise HTTPException(status_code=404, detail="Analysis sender not found")
    # This existing sync checks active organization membership and department
    # identity. Only its verified organization is captured in the snapshot.
    user = await sync_user_institutional_identity(user)
    if not user or user.get("role_verified") is not True:
        return None
    return to_object_id(user.get("organization_id"))


def _serialize(value):
    """Convert Mongo values to the JSON-safe types used by API responses."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serialize(item) for item in value]
    return value


def serialize_saved_analysis(document):
    """Return only the public saved-analysis fields, never raw DB metadata."""
    if not document:
        return None
    allowed = (
        "sender_id", "organization_id", "source_module", "source_record_id",
        "source_input", "source_output", "analysis_status", "created_at",
        "analyzed_at", "schema_version",
    )
    result = {key: document.get(key) for key in allowed}
    result["id"] = document.get("_id")
    return _serialize(result)


async def create_saved_analysis(
    *,
    sender_id,
    source_module,
    source_input,
    source_output,
    analysis_status=None,
    source_record_id=None,
    analyzed_at=None,
    db=None,
):
    """Insert a completed module result as an immutable saved snapshot.

    ``sender_id`` must come from the authenticated server-side caller. There
    is deliberately no organization argument; that value is looked up and
    captured only when the existing institutional identity is verified.
    """
    if not isinstance(source_module, str) or source_module not in SOURCE_MODULES:
        raise HTTPException(400, "Invalid source module")
    if analysis_status != "completed":
        raise HTTPException(400, "Only completed analyses can be saved")
    sender_object_id = _required_object_id(sender_id, "sender ID")
    source_object_id = (
        _required_object_id(source_record_id, "source record ID")
        if source_record_id is not None else None
    )
    normalized_input = _normalize_source_input(source_input)
    normalized_output = _normalize_output(source_module, source_output)
    if analyzed_at is not None and not isinstance(analyzed_at, datetime):
        raise HTTPException(400, "Analysis completion time must be a timestamp")

    if db is None:
        db = get_database()
    document = {
        "_id": ObjectId(),
        "sender_id": sender_object_id,
        "organization_id": await _verified_organization_id(db, sender_object_id),
        "source_module": source_module,
        "source_record_id": source_object_id,
        "source_key": f"{source_module}:{source_object_id}" if source_object_id is not None else None,
        "source_input": normalized_input,
        "source_output": normalized_output,
        "analysis_status": "completed",
        "created_at": datetime.now(timezone.utc),
        "analyzed_at": analyzed_at,
        "schema_version": SCHEMA_VERSION,
    }
    # The source pair is the idempotency key. A deterministic internal key lets
    # the unique index coexist with the Stage 1 non-unique compound index.
    if source_object_id is not None:
        existing = await db.ai_analyses.find_one({
            "source_module": source_module, "source_record_id": source_object_id,
        })
        if existing:
            return serialize_saved_analysis(existing)
    try:
        await db.ai_analyses.insert_one(document)
    except DuplicateKeyError:
        existing = await db.ai_analyses.find_one({
            "source_module": source_module, "source_record_id": source_object_id,
        })
        if existing:
            return serialize_saved_analysis(existing)
        raise
    return serialize_saved_analysis(document)


async def get_saved_analysis_source(analysis_id, *, sender_id, db=None, allow_assigned_reviewer=False):
    """Return a source reference to its owner or an explicitly assigned reviewer."""
    analysis_object_id = _required_object_id(analysis_id, "analysis ID")
    sender_object_id = _required_object_id(sender_id, "sender ID")
    if db is None:
        db = get_database()
    document = await db.ai_analyses.find_one({"_id": analysis_object_id})
    if not document or (document.get("sender_id") != sender_object_id and not allow_assigned_reviewer):
        raise HTTPException(404, "Saved analysis not found")
    if document.get("sender_id") != sender_object_id:
        review = await db.ai_analysis_reviews.find_one({
            "analysis_id": analysis_object_id, "reviewer_id": sender_object_id,
        })
        if not review:
            raise HTTPException(404, "Saved analysis not found")
        round_doc = await db.ai_analysis_review_rounds.find_one({
            "_id": review.get("round_id"), "creation_state": "complete",
        })
        if not round_doc:
            raise HTTPException(404, "Saved analysis not found")
    source_input = document.get("source_input", {})
    if source_input.get("availability") != "available":
        raise HTTPException(404, "Source file is unavailable")
    return document


async def get_saved_analysis(analysis_id, *, sender_id, db=None):
    """Retrieve one record scoped to its sender; malformed IDs return 400."""
    analysis_object_id = _required_object_id(analysis_id, "analysis ID")
    sender_object_id = _required_object_id(sender_id, "sender ID")
    if db is None:
        db = get_database()
    document = await db.ai_analyses.find_one({
        "_id": analysis_object_id,
        "sender_id": sender_object_id,
    })
    if not document:
        raise HTTPException(status_code=404, detail="Saved analysis not found")
    return serialize_saved_analysis(document)


async def list_saved_analyses(*, sender_id, skip=0, limit=20, db=None):
    """List a sender's records with bounded pagination and safe serialization."""
    sender_object_id = _required_object_id(sender_id, "sender ID")
    if not isinstance(skip, int) or skip < 0 or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise HTTPException(400, "Invalid pagination")
    if db is None:
        db = get_database()
    query = {"sender_id": sender_object_id}
    documents = await db.ai_analyses.find(query).sort([
        ("created_at", -1), ("_id", -1),
    ]).skip(skip).limit(limit).to_list(length=limit)
    return {
        "analyses": [serialize_saved_analysis(document) for document in documents],
        "total": await db.ai_analyses.count_documents(query),
        "skip": skip,
        "limit": limit,
    }
