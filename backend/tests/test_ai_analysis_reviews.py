"""API authorization and review lifecycle tests using isolated in-memory Mongo fakes."""
import os
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
from types import SimpleNamespace

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "ai_review_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from app.routes import ai_analysis_reviews as routes
from app.routes import cbc as cbc_routes, morphology as morphology_routes
from app.services import ai_analysis_review_service as review_service


def _get(doc, path):
    for part in path.split("."):
        if not isinstance(doc, dict) or part not in doc: return None
        doc = doc[part]
    return doc


def _matches(doc, query):
    for key, expected in query.items():
        actual = _get(doc, key)
        if isinstance(expected, dict):
            if "$in" in expected and actual not in expected["$in"]: return False
            if "$exists" in expected and (key in doc) != expected["$exists"]: return False
            if "$ne" in expected and actual == expected["$ne"]: return False
        elif actual != expected:
            return False
    return True


class Cursor:
    def __init__(self, docs): self.docs = deepcopy(docs)
    def sort(self, fields):
        for key, direction in reversed(fields): self.docs.sort(key=lambda d: _get(d, key) or 0, reverse=direction < 0)
        return self
    def skip(self, count): self.docs = self.docs[count:]; return self
    def limit(self, count): self.docs = self.docs[:count]; return self
    async def to_list(self, length): return deepcopy(self.docs[:length])
    def __aiter__(self): return self._iterate()
    async def _iterate(self):
        for doc in self.docs: yield deepcopy(doc)


class Collection:
    def __init__(self, docs=None): self.docs = deepcopy(docs or [])
    async def find_one(self, query): return deepcopy(next((d for d in self.docs if _matches(d, query)), None))
    def find(self, query): return Cursor([d for d in self.docs if _matches(d, query)])
    async def insert_one(self, doc): self.docs.append(deepcopy(doc)); return SimpleNamespace(inserted_id=doc["_id"])
    async def update_one(self, query, update, upsert=False):
        doc = next((d for d in self.docs if _matches(d, query)), None)
        if doc is None:
            if not upsert: return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
            doc = deepcopy(update.get("$setOnInsert", {})); self.docs.append(doc)
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=doc.get("_id"))
        doc.update(deepcopy(update.get("$set", {})))
        return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
    async def update_many(self, query, update):
        count = 0
        for doc in self.docs:
            if _matches(doc, query): doc.update(deepcopy(update.get("$set", {}))); count += 1
        return SimpleNamespace(matched_count=count, modified_count=count)
    async def delete_one(self, query):
        before = len(self.docs); self.docs = [d for d in self.docs if not _matches(d, query)]
        return SimpleNamespace(deleted_count=before-len(self.docs))
    async def delete_many(self, query): return await self.delete_one(query)


@pytest.fixture
def harness(monkeypatch):
    org, other_org, dept = ObjectId(), ObjectId(), ObjectId()
    sender, rev1, rev2, inactive, outsider = [ObjectId() for _ in range(5)]
    users = [
        {"_id": sender, "email": "sender@org.test", "name": "Sender", "professional_role": "Consultant", "organization_id": org, "department_id": dept},
        {"_id": rev1, "email": "rev1@org.test", "name": "Reviewer One", "professional_role": "MLT", "organization_id": org, "department_id": dept},
        {"_id": rev2, "email": "rev2@org.test", "name": "Reviewer Two", "professional_role": "MLT", "organization_id": org, "department_id": dept},
        {"_id": inactive, "email": "inactive@org.test", "name": "Inactive", "professional_role": "MLT", "organization_id": org, "department_id": dept},
        {"_id": outsider, "email": "outside@other.test", "name": "Outside", "professional_role": "MLT", "organization_id": other_org, "department_id": dept},
    ]
    analyses = Collection([{
        "_id": ObjectId(), "sender_id": sender, "organization_id": org, "source_module": "morphology",
        "source_record_id": ObjectId(), "source_input": {"filename": "x.jpg", "mime_type": "image/jpeg", "size_bytes": 4,
            "availability": "available", "storage": {"type": "gridfs", "bucket": "morphology_assets", "file_id": ObjectId()}},
        "source_output": {"analysis": {"wbc_type": "Basophil", "attributes": {"cell_size": "large"}}},
        "analysis_status": "completed",
    }])
    active = {sender, rev1, rev2, inactive, outsider}
    db = SimpleNamespace(
        users=Collection(users), ai_analyses=analyses,
        organization_members=Collection([{"organization_id": org, "email": u["email"], "status": "active",
                                           "professional_role": u["professional_role"], "department_id": dept}
                                          for u in users if u["_id"] != outsider] + [
            {"organization_id": other_org, "email": "outside@other.test", "status": "active",
             "professional_role": "MLT", "department_id": dept}]),
        ai_analysis_review_rounds=Collection(), ai_analysis_reviews=Collection(),
    )
    monkeypatch.setattr(routes, "get_database", lambda: db)

    async def identity(_db, user):
        return user if user["_id"] in active else None
    monkeypatch.setattr(routes, "active_identity", identity)
    async def sync(user): return user
    monkeypatch.setattr(review_service, "sync_user_institutional_identity", sync)

    current = {"id": str(sender)}
    app = FastAPI(); app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: current["id"]
    with TestClient(app, raise_server_exceptions=False) as client:
        yield SimpleNamespace(client=client, db=db, current=current, sender=sender, rev1=rev1,
                              rev2=rev2, inactive=inactive, outsider=outsider, org=org, active=active,
                              analysis=analyses.docs[0]["_id"])


def create_round(h, reviewers=None, message="Please review", key="request-key-0001", analysis_id=None):
    return h.client.post(f"/ai-analysis-reviews/analyses/{analysis_id or h.analysis}/rounds", json={
        "reviewer_ids": [str(x) for x in (reviewers or [h.rev1])], "sender_message": message,
    }, headers={"Idempotency-Key": key})


def test_directory_assignment_authorization_and_round_idempotency(harness):
    h = harness
    directory = h.client.get("/ai-analysis-reviews/reviewers").json()["reviewers"]
    assert {item["user_id"] for item in directory} == {str(h.rev1), str(h.rev2), str(h.inactive)}
    assert all("email" not in item for item in directory)
    assert create_round(h, [h.rev1, h.rev2]).status_code == 201
    first_round = h.db.ai_analysis_review_rounds.docs[0]
    assert len(h.db.ai_analysis_reviews.docs) == 2
    first_response = create_round(h, [h.rev1, h.rev2]).json()
    review_ids = {item["reviewer_id"]: item["id"] for item in first_response["reviews"]}
    h.current["id"] = str(h.rev1)
    assert h.client.get(f"/ai-analysis-reviews/{review_ids[str(h.rev2)]}").status_code == 404
    h.current["id"] = str(h.sender)
    retry = create_round(h, [h.rev2, h.rev1])
    assert retry.status_code == 201 and retry.json()["round"]["id"] == str(first_round["_id"])
    assert len(h.db.ai_analysis_review_rounds.docs) == 1
    h.active.remove(h.sender)
    assert create_round(h, [h.rev1, h.rev2]).json()["round"]["id"] == str(first_round["_id"])
    assert create_round(h, [h.rev1], key="new-round-no-permission").status_code == 403
    h.active.add(h.sender)
    assert create_round(h, [h.rev1, h.rev1]).status_code == 400
    assert create_round(h, [h.sender]).status_code == 400
    assert create_round(h, [h.outsider], key="outside-request-01").status_code == 400
    h.active.remove(h.inactive)
    assert create_round(h, [h.inactive], key="inactive-request-01").status_code == 400


def test_analysis_reference_resolves_only_saved_eligible_owner_records(harness):
    h = harness
    source_id = h.db.ai_analyses.docs[0]["source_record_id"]
    response = h.client.get(f"/ai-analysis-reviews/analysis-reference/morphology/{source_id}")
    assert response.status_code == 200
    assert response.json() == {
        "analysis_id": str(h.analysis), "source_module": "morphology",
        "source_record_id": str(source_id),
    }
    h.current["id"] = str(h.rev1)
    assert h.client.get(f"/ai-analysis-reviews/analysis-reference/morphology/{source_id}").status_code == 404


def test_received_sent_detail_corrections_and_inactive_reviewer_access(harness):
    h = harness
    created = create_round(h).json()
    review_id = created["reviews"][0]["id"]
    assert h.client.get("/ai-analysis-reviews/sent").json()["reviews"][0]["reviewer"]["user_id"] == str(h.rev1)
    h.current["id"] = str(h.rev1)
    assert len(h.client.get("/ai-analysis-reviews/received").json()["reviews"]) == 1
    detail = h.client.get(f"/ai-analysis-reviews/{review_id}")
    assert detail.status_code == 200
    original = detail.json()["analysis"]["source_output"]
    h.active.remove(h.rev1)
    detail = h.client.get(f"/ai-analysis-reviews/{review_id}")
    assert detail.status_code == 200
    submitted = h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [{"field_id": "attributes.cell_size", "corrected_value": "medium", "explanation": "Reassessed"}],
        "review_description": "The cell size estimate needs correction.",
    })
    assert submitted.status_code == 200
    assert submitted.json()["review"]["status"] == "reviewed"
    stored = h.db.ai_analysis_reviews.docs[0]
    assert stored["review_corrections"][0]["original_value"] == "large"
    assert h.db.ai_analyses.docs[0]["source_output"] == original
    assert h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [], "review_description": "second submit",
    }).status_code == 409


def test_sender_detail_reports_latest_round_eligibility_including_hidden_feedback(harness):
    h = harness
    created = create_round(h, [h.rev1, h.rev2]).json()
    review_ids = {row["reviewer_id"]: row["id"] for row in created["reviews"]}
    pending_detail = h.client.get(f"/ai-analysis-reviews/{review_ids[str(h.rev2)]}").json()
    assert pending_detail["latest_round"] == {"round_number": 1, "can_start_another": False}

    h.current["id"] = str(h.rev1)
    assert h.client.post(f"/ai-analysis-reviews/{review_ids[str(h.rev1)]}/submit", json={
        "review_corrections": [], "review_description": "Reviewed by first colleague.",
    }).status_code == 200
    h.current["id"] = str(h.sender)
    assert h.client.delete(f"/ai-analysis-reviews/{review_ids[str(h.rev1)]}/remove").status_code == 200

    # The sender's list no longer exposes the reviewed row, but backend round
    # eligibility remains available from the still-visible pending request.
    assert len(h.client.get("/ai-analysis-reviews/sent").json()["reviews"]) == 1
    latest_detail = h.client.get(f"/ai-analysis-reviews/{review_ids[str(h.rev2)]}").json()
    assert latest_detail["latest_round"] == {"round_number": 1, "can_start_another": True}
    h.current["id"] = str(h.rev2)
    assert "latest_round" not in h.client.get(f"/ai-analysis-reviews/{review_ids[str(h.rev2)]}").json()


def test_blank_description_unknown_fields_and_sender_cannot_submit(harness):
    h = harness; review_id = create_round(h).json()["reviews"][0]["id"]
    h.current["id"] = str(h.rev1)
    assert h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [], "review_description": "  \n ",
    }).status_code == 422
    assert h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [{"field_id": "not.a.real.field", "corrected_value": 1}],
        "review_description": "Reviewed",
    }).status_code == 400
    h.current["id"] = str(h.sender)
    assert h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [], "review_description": "Reviewed",
    }).status_code == 404


def test_participant_hiding_and_history_survives_new_round(harness, monkeypatch):
    h = harness; first = create_round(h).json(); review_id = first["reviews"][0]["id"]
    h.current["id"] = str(h.rev1)
    assert h.client.delete(f"/ai-analysis-reviews/{review_id}/remove").status_code == 200
    assert h.client.get("/ai-analysis-reviews/received").json()["reviews"] == []
    h.current["id"] = str(h.sender)
    assert len(h.client.get("/ai-analysis-reviews/sent").json()["reviews"]) == 1
    assert h.client.get(f"/ai-analysis-reviews/{review_id}").status_code == 200
    assert len(h.db.ai_analyses.docs) == 1
    assert len(h.db.ai_analysis_reviews.docs) == 1
    assert len(h.db.ai_analysis_review_rounds.docs) == 1
    class Stream:
        async def read(self): return b"retained-after-reviewer-hide"
    class Bucket:
        def __init__(self, _db, bucket_name): pass
        async def open_download_stream(self, _file_id): return Stream()
    monkeypatch.setattr(routes, "AsyncIOMotorGridFSBucket", Bucket)
    direct_source = asyncio.run(routes.retrieve_source_for_review_user(h.db, str(h.analysis), str(h.sender)))
    assert direct_source.body == b"retained-after-reviewer-hide"
    source_response = h.client.get(f"/ai-analysis-reviews/analyses/{h.analysis}/source")
    assert source_response.status_code == 200, source_response.text
    assert source_response.content == b"retained-after-reviewer-hide"


def test_sender_hiding_does_not_hide_reviewers_received_history(harness, monkeypatch):
    h = harness
    review_id = create_round(h).json()["reviews"][0]["id"]
    assert h.client.delete(f"/ai-analysis-reviews/{review_id}/remove").status_code == 200
    assert h.client.get("/ai-analysis-reviews/sent").json()["reviews"] == []
    h.current["id"] = str(h.rev1)
    assert len(h.client.get("/ai-analysis-reviews/received").json()["reviews"]) == 1
    assert h.client.get(f"/ai-analysis-reviews/{review_id}").status_code == 200
    assert len(h.db.ai_analysis_reviews.docs) == 1
    assert len(h.db.ai_analysis_review_rounds.docs) == 1
    class Stream:
        async def read(self): return b"still-retained"
    class Bucket:
        def __init__(self, _db, bucket_name): pass
        async def open_download_stream(self, _file_id): return Stream()
    monkeypatch.setattr(routes, "AsyncIOMotorGridFSBucket", Bucket)
    assert h.client.get(f"/ai-analysis-reviews/analyses/{h.analysis}/source").content == b"still-retained"
    assert len(h.db.ai_analyses.docs) == 1


def test_new_round_after_submission_preserves_previous_review(harness):
    h = harness
    first = create_round(h).json()
    first_review = first["reviews"][0]["id"]
    h.current["id"] = str(h.rev1)
    assert h.client.post(f"/ai-analysis-reviews/{first_review}/submit", json={
        "review_corrections": [], "review_description": "I agree with the result.",
    }).status_code == 200
    h.current["id"] = str(h.sender)
    repeated = create_round(h).json()
    assert repeated["round"]["id"] == first["round"]["id"]
    second = create_round(h, key="request-key-0002").json()
    assert second["round"]["round_number"] == 2
    assert len(h.db.ai_analysis_review_rounds.docs) == 2
    assert len(h.db.ai_analysis_reviews.docs) == 2
    assert h.db.ai_analysis_reviews.docs[0]["status"] == "reviewed"
    assert h.db.ai_analysis_reviews.docs[1]["status"] == "pending"


def test_new_round_after_partial_feedback_keeps_other_prior_review_pending(harness):
    h = harness
    first = create_round(h, [h.rev1, h.rev2]).json()
    first_reviews = {row["reviewer_id"]: row["id"] for row in first["reviews"]}
    h.current["id"] = str(h.rev1)
    submitted = h.client.post(f"/ai-analysis-reviews/{first_reviews[str(h.rev1)]}/submit", json={
        "review_corrections": [], "review_description": "First reviewer feedback submitted.",
    })
    assert submitted.status_code == 200
    h.current["id"] = str(h.sender)
    second = create_round(h, [h.rev1], key="second-round-after-one-review").json()
    assert second["round"]["round_number"] == 2
    prior = {str(row["reviewer_id"]): row for row in h.db.ai_analysis_reviews.docs
             if row["round_id"] == ObjectId(first["round"]["id"])}
    assert prior[h.rev1.__str__()]["status"] == "reviewed"
    assert prior[h.rev2.__str__()]["status"] == "pending"
    assert len(h.db.ai_analysis_review_rounds.docs) == 2


def test_failed_multi_reviewer_creation_cleans_partial_round(harness):
    h = harness
    original = h.db.ai_analysis_reviews.update_one
    count = {"calls": 0}
    async def fail_second(*args, **kwargs):
        count["calls"] += 1
        if count["calls"] == 2:
            raise RuntimeError("simulated persistence failure")
        return await original(*args, **kwargs)
    h.db.ai_analysis_reviews.update_one = fail_second
    response = create_round(h, [h.rev1, h.rev2], key="failure-request-0001")
    assert response.status_code == 500
    assert h.db.ai_analysis_reviews.docs == []
    assert h.db.ai_analysis_review_rounds.docs == []


def test_incomplete_round_is_hidden_and_idempotent_retry_resumes_without_duplicates(harness):
    h = harness
    round_id = ObjectId()
    round_doc = {
        "_id": round_id, "analysis_id": h.analysis, "sender_id": h.sender,
        "organization_id": h.org, "round_number": 1,
        "reviewer_ids": sorted([h.rev1, h.rev2], key=str),
        "sender_message": "Please review", "idempotency_key": "request-key-0001",
        "creation_state": "creating", "created_at": datetime.now(timezone.utc),
    }
    h.db.ai_analysis_review_rounds.docs.append(round_doc)
    h.db.ai_analysis_reviews.docs.append({
        "_id": ObjectId(), "analysis_id": h.analysis, "round_id": round_id,
        "sender_id": h.sender, "reviewer_id": h.rev1, "organization_id": h.org,
        "status": "pending", "created_at": None,
        "removed_by_sender_at": None, "removed_by_reviewer_at": None,
    })
    assert h.client.get("/ai-analysis-reviews/sent").json()["reviews"] == []
    h.current["id"] = str(h.rev1)
    assert h.client.get("/ai-analysis-reviews/received").json()["reviews"] == []
    h.current["id"] = str(h.sender)
    resumed = create_round(h, [h.rev1, h.rev2]).json()
    assert resumed["round"]["id"] == str(round_id)
    assert len(h.db.ai_analysis_review_rounds.docs) == 1
    assert len(h.db.ai_analysis_reviews.docs) == 2
    assert round_doc["creation_state"] == "complete"


def test_unrelated_user_cannot_read_or_submit_guessed_review(harness):
    h = harness; review_id = create_round(h).json()["reviews"][0]["id"]
    h.current["id"] = str(h.outsider)
    assert h.client.get(f"/ai-analysis-reviews/{review_id}").status_code == 404
    assert h.client.post(f"/ai-analysis-reviews/{review_id}/submit", json={
        "review_corrections": [], "review_description": "Not mine",
    }).status_code == 404
    assert h.client.get("/ai-analysis-reviews/received").json()["reviews"] == []


def test_owner_and_assigned_reviewer_can_get_source_but_guessed_analysis_cannot(harness, monkeypatch):
    h = harness
    class Stream:
        async def read(self): return b"original-image"
    class Bucket:
        def __init__(self, _db, bucket_name): assert bucket_name in {"morphology_assets", "cbc_assets"}
        async def open_download_stream(self, _file_id): return Stream()
    monkeypatch.setattr(routes, "AsyncIOMotorGridFSBucket", Bucket)
    url = f"/ai-analysis-reviews/analyses/{h.analysis}/source"
    assert h.client.get(url).content == b"original-image"  # owner
    create_round(h)
    cbc_analysis = deepcopy(h.db.ai_analyses.docs[0])
    cbc_analysis.update({"_id": ObjectId(), "source_module": "cbc",
                         "source_input": {"filename": "cbc.png", "mime_type": "image/png", "size_bytes": 5,
                             "availability": "available", "storage": {"type": "gridfs", "bucket": "cbc_assets", "file_id": ObjectId()}},
                         "source_output": {"report": {"results": {"wbc": {"value": 7.4}}}}})
    h.db.ai_analyses.docs.append(cbc_analysis)
    assert create_round(h, [h.rev1], key="cbc-source-pending-review", analysis_id=cbc_analysis["_id"]).status_code == 201
    cbc_url = f"/ai-analysis-reviews/analyses/{cbc_analysis['_id']}/source"
    h.current["id"] = str(h.rev1)
    assert h.client.get(url).content == b"original-image"  # assigned reviewer
    h.active.remove(h.rev1)  # existing Pending requests retain access
    assert h.client.get(url).content == b"original-image"
    assert h.client.get(cbc_url).content == b"original-image"
    h.current["id"] = str(h.outsider)
    assert h.client.get(url).status_code == 404

    # Exercise the existing module-specific source routes too.
    monkeypatch.setattr(cbc_routes, "get_database", lambda: h.db)
    monkeypatch.setattr(cbc_routes, "read_source", lambda *_args: _async_bytes(b"cbc-file"))
    cbc_response = asyncio.run(cbc_routes.get_saved_cbc_source(str(cbc_analysis["_id"]), str(h.rev1)))
    assert cbc_response.body == b"cbc-file"

    class ModuleStream:
        async def read(self): return b"morphology-file"
    class ModuleBucket:
        def __init__(self, _db, bucket_name): assert bucket_name == "morphology_assets"
        async def open_download_stream(self, _file_id): return ModuleStream()
    monkeypatch.setattr(morphology_routes, "get_database", lambda: h.db)
    monkeypatch.setattr(morphology_routes, "AsyncIOMotorGridFSBucket", ModuleBucket)
    morphology_response = asyncio.run(morphology_routes.get_saved_morphology_source(str(h.analysis), str(h.rev1)))
    assert morphology_response.body == b"morphology-file"

    with pytest.raises(HTTPException) as denied:
        asyncio.run(cbc_routes.get_saved_cbc_source(str(cbc_analysis["_id"]), str(h.outsider)))
    assert getattr(denied.value, "status_code", None) == 404


async def _async_bytes(value): return value

