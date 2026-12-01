import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "ai_analysis_test")

from app.core import permissions
from app.database import mongodb
from app.services import ai_analysis_service as service
from app.services import permission_service


class MemoryCursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, _spec):
        return self

    def skip(self, count):
        self.documents = self.documents[count:]
        return self

    def limit(self, count):
        self.documents = self.documents[:count]
        return self

    async def to_list(self, length):
        return self.documents[:length]


class MemoryCollection:
    def __init__(self):
        self.documents = []

    async def insert_one(self, document):
        self.documents.append(document)
        return SimpleNamespace(inserted_id=document["_id"])

    async def find_one(self, query):
        return next((doc for doc in self.documents
                     if all(doc.get(key) == value for key, value in query.items())), None)

    def find(self, query):
        return MemoryCursor([doc for doc in self.documents
                             if all(doc.get(key) == value for key, value in query.items())])

    async def count_documents(self, query):
        return len([doc for doc in self.documents
                    if all(doc.get(key) == value for key, value in query.items())])


class MongoLikeMemoryDatabase:
    def __init__(self):
        self.ai_analyses = MemoryCollection()
        self.users = MemoryCollection()

    def __bool__(self):
        raise NotImplementedError("MongoDB Database objects have no truth value")


def make_db():
    return MongoLikeMemoryDatabase()


def setup_identity(monkeypatch, db, user_id, organization_id=None, verified=True):
    db.users.documents.append({"_id": user_id, "organization_id": organization_id})

    async def sync(user):
        return {**user, "role_verified": verified}

    monkeypatch.setattr(service, "sync_user_institutional_identity", sync)


def run(coro):
    return asyncio.run(coro)


def morphology_input(file_id):
    return {
        "filename": "sample.jpg", "mime_type": "image/jpeg", "size_bytes": 128,
        "storage": {"type": "gridfs", "bucket": "morphology_assets", "file_id": file_id},
        "availability": "available",
    }


def test_create_morphology_snapshot_preserves_analysis_and_serializes_ids(monkeypatch):
    db = make_db()
    sender_id, organization_id, session_id, file_id = (ObjectId() for _ in range(4))
    setup_identity(monkeypatch, db, sender_id, organization_id)
    analyzed_at = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    source_output = {"analysis": {"wbc_type": "Basophil", "attributes": {"size": "large"},
                                  "analyzed_at": analyzed_at}}

    saved = run(service.create_saved_analysis(
        sender_id=sender_id, source_module="morphology", source_input=morphology_input(file_id),
        source_output=source_output, source_record_id=session_id, analyzed_at=analyzed_at,
        analysis_status="completed", db=db,
    ))

    assert saved["source_module"] == "morphology"
    assert saved["source_output"] == {"analysis": {
        "wbc_type": "Basophil", "attributes": {"size": "large"},
        "analyzed_at": "2026-11-20T12:00:00Z",
    }}
    assert saved["sender_id"] == str(sender_id)
    assert saved["organization_id"] == str(organization_id)
    assert saved["source_record_id"] == str(session_id)
    assert saved["source_input"]["storage"]["file_id"] == str(file_id)
    assert saved["analyzed_at"] == "2026-11-20T12:00:00Z"
    assert saved["created_at"].endswith("Z")
    assert source_output["analysis"]["analyzed_at"] is analyzed_at
    assert "_id" not in saved


def test_repeated_source_snapshot_returns_existing_record(monkeypatch):
    db = make_db()
    sender_id, session_id, file_id = ObjectId(), ObjectId(), ObjectId()
    setup_identity(monkeypatch, db, sender_id)
    kwargs = dict(sender_id=sender_id, source_module="morphology", source_input=morphology_input(file_id),
                  source_output={"analysis": {"value": 1}}, source_record_id=session_id,
                  analysis_status="completed", db=db)
    first = run(service.create_saved_analysis(**kwargs))
    kwargs["source_output"] = {"analysis": {"value": 2}}  # immutable first completion wins
    second = run(service.create_saved_analysis(**kwargs))
    assert second == first
    assert len(db.ai_analyses.documents) == 1


def test_create_cbc_snapshot_keeps_report_and_unavailable_file_without_reference(monkeypatch):
    db = make_db()
    sender_id = ObjectId()
    setup_identity(monkeypatch, db, sender_id, verified=False)
    source_output = {"report": {"report_type": "CBC", "complete_blood_count": {"wbc": 7.1}}}
    saved = run(service.create_saved_analysis(
        sender_id=sender_id, source_module="cbc",
        source_input={"filename": "cbc.png", "mime_type": "image/png", "size_bytes": 42,
                      "availability": "unavailable"},
        source_output=source_output, analysis_status="completed", db=db,
    ))
    assert saved["source_output"] == source_output
    assert saved["source_input"]["availability"] == "unavailable"
    assert saved["source_input"]["storage"] == {"type": None, "bucket": None, "file_id": None}
    assert saved["organization_id"] is None


@pytest.mark.parametrize("module,output", [
    ("hematology", {"analysis": {}}),
    ("morphology", {"report": {}}),
    ("cbc", {"analysis": {}}),
])
def test_invalid_module_or_module_output_rejected(module, output):
    with pytest.raises(HTTPException) as error:
        run(service.create_saved_analysis(
            sender_id=ObjectId(), source_module=module,
            source_input={"availability": "unavailable"}, source_output=output,
            analysis_status="completed", db=make_db(),
        ))
    assert error.value.status_code == 400


@pytest.mark.parametrize("status", ["processing", "failed", "rejected", None])
def test_only_completed_analyses_can_be_saved(status):
    with pytest.raises(HTTPException, match="Only completed"):
        run(service.create_saved_analysis(
            sender_id=ObjectId(), source_module="cbc", source_input={"availability": "unavailable"},
            source_output={"report": {}}, analysis_status=status, db=make_db(),
        ))


def test_rejects_invalid_ids_missing_storage_and_binary_payload():
    args = dict(sender_id="invalid", source_module="morphology", analysis_status="completed",
                source_input={"availability": "unavailable"}, source_output={"analysis": {}}, db=make_db())
    with pytest.raises(HTTPException, match="Invalid sender ID"):
        run(service.create_saved_analysis(**args))
    args["sender_id"] = ObjectId()
    args["source_input"] = {"availability": "available", "storage": {}}
    with pytest.raises(HTTPException, match="storage reference"):
        run(service.create_saved_analysis(**args))
    args["source_input"] = {"availability": "unavailable"}
    args["source_output"] = {"analysis": {"blob": b"image bytes"}}
    with pytest.raises(HTTPException, match="binary"):
        run(service.create_saved_analysis(**args))


def test_retrieval_is_sender_scoped_and_missing_records_are_404(monkeypatch):
    db = make_db()
    sender_id = ObjectId()
    setup_identity(monkeypatch, db, sender_id)
    saved = run(service.create_saved_analysis(
        sender_id=sender_id, source_module="cbc", source_input={"availability": "unavailable"},
        source_output={"report": {"value": 1}}, analysis_status="completed", db=db,
    ))
    fetched = run(service.get_saved_analysis(saved["id"], sender_id=sender_id, db=db))
    assert fetched["id"] == saved["id"]
    with pytest.raises(HTTPException) as error:
        run(service.get_saved_analysis(saved["id"], sender_id=ObjectId(), db=db))
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        run(service.get_saved_analysis("bad-id", sender_id=sender_id, db=db))
    assert error.value.status_code == 400


def test_source_retrieval_is_owner_scoped(monkeypatch):
    db = make_db()
    owner = ObjectId(); setup_identity(monkeypatch, db, owner)
    saved = run(service.create_saved_analysis(
        sender_id=owner, source_module="morphology", source_input=morphology_input(ObjectId()),
        source_output={"analysis": {}}, source_record_id=ObjectId(), analysis_status="completed", db=db,
    ))
    doc = run(service.get_saved_analysis_source(saved["id"], sender_id=owner, db=db))
    assert doc["source_input"]["availability"] == "available"
    with pytest.raises(HTTPException) as error:
        run(service.get_saved_analysis_source(saved["id"], sender_id=ObjectId(), db=db))
    assert error.value.status_code == 404


def test_sender_listing_is_scoped_and_paginated(monkeypatch):
    db = make_db()
    sender_a, sender_b = ObjectId(), ObjectId()
    setup_identity(monkeypatch, db, sender_a)
    setup_identity(monkeypatch, db, sender_b)
    for sender in (sender_a, sender_a, sender_b):
        run(service.create_saved_analysis(
            sender_id=sender, source_module="cbc", source_input={"availability": "unavailable"},
            source_output={"report": {}}, analysis_status="completed", db=db,
        ))
    result = run(service.list_saved_analyses(sender_id=sender_a, skip=1, limit=1, db=db))
    assert result["total"] == 2
    assert len(result["analyses"]) == 1
    assert result["analyses"][0]["sender_id"] == str(sender_a)


def test_ai_review_permission_is_registered_and_missing_value_denies(monkeypatch):
    assert permissions.PERMISSION_AI_ANALYSIS_REVIEW == "ai_analysis_review"
    assert permissions.PERMISSION_AI_ANALYSIS_REVIEW not in {
        permissions.PERMISSION_CASE_ARCHIVE_PUBLISH, permissions.PERMISSION_CASE_ARCHIVE_REVIEW,
    }
    role = {"permissions": {
        permissions.PERMISSION_CASE_ARCHIVE_PUBLISH: True,
        permissions.PERMISSION_CASE_ARCHIVE_REVIEW: False,
    }}

    async def get_role_permission(**_kwargs):
        return role

    monkeypatch.setattr(permission_service, "get_role_permission", get_role_permission)
    check = lambda value: run(permission_service.has_permission(
        organization_id=ObjectId(), professional_role="Doctor", role_verified=True, permission=value,
    ))
    assert check(permissions.PERMISSION_AI_ANALYSIS_REVIEW) is False
    assert check(permissions.PERMISSION_CASE_ARCHIVE_PUBLISH) is True
    assert check(permissions.PERMISSION_CASE_ARCHIVE_REVIEW) is False


class IndexCollection:
    def __init__(self):
        self.definitions = {}

    async def create_index(self, keys, **kwargs):
        name = kwargs.get("name")
        definition = (keys, kwargs)
        if name in self.definitions and self.definitions[name] != definition:
            raise AssertionError(f"Index definition changed: {name}")
        self.definitions[name] = definition
        return name


class IndexDB:
    def __init__(self):
        self.collections = {}

    def __getattr__(self, name):
        return self.collections.setdefault(name, IndexCollection())

    def __getitem__(self, name):
        return self.collections.setdefault(name, IndexCollection())


def test_index_creation_is_repeatable_and_existing_definitions_unchanged(monkeypatch):
    fake_db = IndexDB()
    monkeypatch.setattr(mongodb, "db", fake_db)
    run(mongodb.create_database_indexes())
    first = {name: dict(collection.definitions) for name, collection in fake_db.collections.items()}
    assert "ai_analyses_by_sender" in first["ai_analyses"]
    assert "ai_analyses_by_source_record" in first["ai_analyses"]
    assert "unique_ai_analysis_source_record" in first["ai_analyses"]
    unique_keys, unique_options = first["ai_analyses"]["unique_ai_analysis_source_record"]
    assert unique_options["unique"] is True
    assert unique_keys == "source_key"
    assert unique_options["partialFilterExpression"] == {"source_key": {"$type": "string"}}
    assert "ai_analyses_by_organization" in first["ai_analyses"]
    assert first["ai_analysis_review_rounds"]["unique_ai_analysis_round_number"][1]["unique"] is True
    assert first["ai_analysis_review_rounds"]["unique_ai_analysis_round_request"][1]["unique"] is True
    assert first["ai_analysis_reviews"]["unique_ai_analysis_reviewer_per_round"][1]["unique"] is True
    run(mongodb.create_database_indexes())
    second = {name: dict(collection.definitions) for name, collection in fake_db.collections.items()}
    assert second == first
    assert second["case_archive"] == first["case_archive"]
