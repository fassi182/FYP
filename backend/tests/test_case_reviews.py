"""Private Case Archive review boundary and conversation tests."""
import os
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "case_review_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes import case_reviews as routes
from app.services import permission_service


def matches(document, query):
    return all(document.get(key) == value for key, value in query.items())


class Cursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, fields):
        for key, direction in reversed(fields):
            self.documents.sort(key=lambda row: row.get(key), reverse=direction < 0)
        return self

    async def to_list(self, length):
        return deepcopy(self.documents[:length])


class Collection:
    def __init__(self, documents=None):
        self.documents = documents or []

    async def find_one(self, query):
        return deepcopy(next((item for item in self.documents if matches(item, query)), None))

    def find(self, query):
        return Cursor([deepcopy(item) for item in self.documents if matches(item, query)])

    async def update_one(self, query, update, upsert=False):
        item = next((item for item in self.documents if matches(item, query)), None)
        if item:
            item.update(deepcopy(update.get("$set", {})))
            for key, value in update.get("$max", {}).items():
                if key not in item or item[key] < value:
                    item[key] = deepcopy(value)
            return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
        if upsert:
            inserted = deepcopy(update["$setOnInsert"])
            self.documents.append(inserted)
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=inserted["_id"])
        return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)

    async def insert_one(self, document):
        self.documents.append(deepcopy(document))
        return SimpleNamespace(inserted_id=document["_id"])


@pytest.fixture
def review_harness(monkeypatch):
    author_id, reviewer_id, other_reviewer_id, stranger_id, case_id = [ObjectId() for _ in range(5)]
    users = Collection([
        {"_id": author_id, "name": "Author", "professional_role": "Consultant", "role_verified": True},
        {"_id": reviewer_id, "name": "Reviewer", "professional_role": "MLT", "role_verified": True},
        {"_id": other_reviewer_id, "name": "Other reviewer", "professional_role": "MLT", "role_verified": True},
        {"_id": stranger_id, "name": "Stranger", "professional_role": "MLT", "role_verified": True},
    ])
    db = SimpleNamespace(
        users=users,
        case_archive=Collection([{"_id": case_id, "author_id": author_id, "title": "Case", "status": "published"}]),
        case_reviews=Collection(),
        case_review_messages=Collection(),
    )
    monkeypatch.setattr(routes, "get_database", lambda: db)
    monkeypatch.setattr(routes, "sync_user_institutional_identity", lambda user: _async_value(user))

    async def permitted(user, permission):
        return permission == "case_archive_review" and user["_id"] in {reviewer_id, other_reviewer_id}

    monkeypatch.setattr(routes, "user_has_permission", permitted)
    active = {"id": str(reviewer_id)}
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: active["id"]
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            active=active,
            db=db,
            author_id=author_id,
            reviewer_id=reviewer_id,
            other_reviewer_id=other_reviewer_id,
            stranger_id=stranger_id,
            case_id=case_id,
        )


async def _async_value(value):
    return value


def test_review_creation_reuse_messages_and_participant_privacy(review_harness):
    h = review_harness
    path = f"/cases/{h.case_id}/reviews"
    h.active["id"] = str(h.stranger_id)
    denied = h.client.post(path, json={"initial_message": "Not permitted."})
    assert denied.status_code == 403
    assert not h.db.case_reviews.documents

    h.active["id"] = str(h.reviewer_id)
    first = h.client.post(path, json={"initial_message": "Please consider the differential."})
    assert first.status_code == 200
    review_id = first.json()["review"]["id"]
    assert first.json()["created"] is True
    assert len(h.db.case_reviews.documents) == 1
    assert len(h.db.case_review_messages.documents) == 1
    assert h.db.case_review_messages.documents[0]["message"] == "Please consider the differential."
    assert "initial_message" not in h.db.case_reviews.documents[0]

    second = h.client.post(path, json={"initial_message": "This should not be duplicated."})
    assert second.status_code == 200
    assert second.json()["created"] is False
    assert len(h.db.case_reviews.documents) == 1
    assert len(h.db.case_review_messages.documents) == 1

    h.active["id"] = str(h.author_id)
    author_message = h.client.post(
        f"/case-reviews/{review_id}/messages", json={"message": "Thank you for reviewing."}
    )
    assert author_message.status_code == 200

    h.active["id"] = str(h.reviewer_id)
    reviewer_message = h.client.post(
        f"/case-reviews/{review_id}/messages", json={"message": "A follow-up note."}
    )
    assert reviewer_message.status_code == 200
    messages = h.client.get(f"/case-reviews/{review_id}/messages").json()["messages"]
    assert [item["message"] for item in messages] == [
        "Please consider the differential.",
        "Thank you for reviewing.",
        "A follow-up note.",
    ]
    last_message_at = h.db.case_reviews.documents[0]["last_message_at"]
    retry = h.client.post(path, json={"initial_message": "Retry should preserve activity."})
    assert retry.status_code == 200
    assert h.db.case_reviews.documents[0]["last_message_at"] == last_message_at
    assert len(h.db.case_review_messages.documents) == 3

    h.active["id"] = str(h.stranger_id)
    assert h.client.get(f"/case-reviews/{review_id}").status_code == 404
    assert h.client.get(f"/case-reviews/{review_id}/messages").status_code == 404
    assert h.client.post(
        f"/case-reviews/{review_id}/messages", json={"message": "Private"}
    ).status_code == 404


def test_independent_reviewers_and_self_review_are_isolated(review_harness):
    h = review_harness
    path = f"/cases/{h.case_id}/reviews"
    one = h.client.post(path, json={"initial_message": "Reviewer one."}).json()["review"]["id"]
    h.active["id"] = str(h.other_reviewer_id)
    two = h.client.post(path, json={"initial_message": "Reviewer two."}).json()["review"]["id"]
    assert one != two
    assert len(h.db.case_reviews.documents) == 2
    assert h.client.get(f"/case-reviews/{one}").status_code == 404
    h.active["id"] = str(h.author_id)
    assert len(h.client.get(f"/cases/{h.case_id}/reviews").json()["reviews"]) == 2
    assert h.client.post(path, json={"initial_message": "Self review."}).status_code == 403


def test_review_messages_reject_blank_text(review_harness):
    h = review_harness
    response = h.client.post(
        f"/cases/{h.case_id}/reviews", json={"initial_message": "  \n "}
    )
    assert response.status_code == 422


def test_review_access_is_scoped_to_current_role_and_case_author(review_harness):
    h = review_harness
    path = f"/cases/{h.case_id}/review-access"
    response = h.client.get(path)
    assert response.status_code == 200
    assert response.json()["can_start"] is True

    h.active["id"] = str(h.stranger_id)
    assert h.client.get(path).json()["can_start"] is False

    h.active["id"] = str(h.author_id)
    access = h.client.get(path).json()
    assert access["is_author"] is True
    assert access["can_start"] is False


def test_missing_review_permission_defaults_false_and_is_independent(monkeypatch):
    role = {"permissions": {"case_archive_publish": True}}
    monkeypatch.setattr(permission_service, "get_role_permission", lambda **_kwargs: _async_value(role))
    async def check(permission):
        return await permission_service.has_permission(
            organization_id=ObjectId(),
            professional_role="Medical Laboratory Technologist",
            role_verified=True,
            permission=permission,
        )
    assert asyncio_run(check("case_archive_review")) is False
    assert asyncio_run(check("case_archive_publish")) is True


def asyncio_run(coroutine):
    import asyncio
    return asyncio.run(coroutine)
