"""Case Archive publishing, ownership, feed, likes, and saves regression tests."""
import os
from copy import deepcopy
from pathlib import Path
import sys
from types import SimpleNamespace

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "case_archive_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymongo.errors import DuplicateKeyError
import pytest

from app.routes import cases as routes


def matches(document, query):
    for key, expected in query.items():
        actual = document.get(key)
        if isinstance(expected, dict):
            if "$in" in expected and actual not in expected["$in"]:
                return False
            if "$gt" in expected and not (actual is not None and actual > expected["$gt"]):
                return False
        elif actual != expected:
            return False
    return True


class Cursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, key, direction=None):
        fields = key if isinstance(key, list) else [(key, direction or 1)]
        for name, order in reversed(fields):
            self.documents.sort(key=lambda row: row.get(name), reverse=order < 0)
        return self

    async def to_list(self, length):
        return deepcopy(self.documents if length is None else self.documents[:length])


class Collection:
    def __init__(self, documents=None, unique_fields=()):
        self.documents = deepcopy(documents or [])
        self.unique_fields = unique_fields

    async def find_one(self, query):
        return deepcopy(next((row for row in self.documents if matches(row, query)), None))

    def find(self, query, projection=None):
        return Cursor([deepcopy(row) for row in self.documents if matches(row, query)])

    async def insert_one(self, document):
        if self.unique_fields:
            if any(
                all(row.get(field) == document.get(field) for field in self.unique_fields)
                for row in self.documents
            ):
                raise DuplicateKeyError("duplicate indexed values")
        row = deepcopy(document)
        row.setdefault("_id", ObjectId())
        self.documents.append(row)
        return SimpleNamespace(inserted_id=row["_id"])

    async def update_one(self, query, update, upsert=False):
        row = next((row for row in self.documents if matches(row, query)), None)
        if not row:
            return SimpleNamespace(matched_count=0, modified_count=0, upserted_id=None)
        for key, value in update.get("$set", {}).items():
            row[key] = deepcopy(value)
        for key, value in update.get("$inc", {}).items():
            row[key] = row.get(key, 0) + value
        return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)

    async def delete_one(self, query):
        for index, row in enumerate(self.documents):
            if matches(row, query):
                self.documents.pop(index)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query):
        before = len(self.documents)
        self.documents = [row for row in self.documents if not matches(row, query)]
        return SimpleNamespace(deleted_count=before - len(self.documents))

    async def count_documents(self, query):
        return sum(matches(row, query) for row in self.documents)


class Database(SimpleNamespace):
    def __getitem__(self, name):
        return getattr(self, name.replace(".", "_"))


@pytest.fixture
def case_harness(monkeypatch):
    author_id, other_id = ObjectId(), ObjectId()
    db = Database(
        users=Collection([
            {"_id": author_id, "name": "Case author"},
            {"_id": other_id, "name": "Other member"},
        ]),
        case_archive=Collection(),
        case_votes=Collection(unique_fields=("case_id", "user_id")),
        saved_cases=Collection(unique_fields=("case_id", "user_id")),
        case_comments=Collection(),
        case_comment_likes=Collection(unique_fields=("comment_id", "user_id")),
        case_reviews=Collection(),
        case_review_messages=Collection(),
        case_attachments_files=Collection(),
    )
    monkeypatch.setattr(routes, "get_database", lambda: db)

    async def permission(user, permission):
        return permission == "case_archive_publish" and user.get("_id") == author_id

    monkeypatch.setattr(routes, "user_has_permission", permission)
    active = {"id": str(author_id)}
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: active["id"]
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            active=active,
            db=db,
            author_id=author_id,
            other_id=other_id,
        )


def case_body(**updates):
    return {
        "title": "Peripheral film case",
        "description": "Background and observed laboratory findings.",
        "explanation": "Correlate the findings with the clinical picture.",
        "category": "Peripheral Blood Film",
        **updates,
    }


def test_publish_immediately_and_explore_excludes_nonpublished(case_harness):
    h = case_harness
    created = h.client.post("/cases", json=case_body(diagnosis="Iron deficiency anemia"))
    assert created.status_code == 200
    item = created.json()["case"]
    assert item["status"] == "published"

    legacy_id = ObjectId()
    h.db.case_archive.documents.append({
        "_id": legacy_id,
        "author_id": h.author_id,
        "title": "Legacy case",
        "description": "Older case record",
        "explanation": "Legacy conclusion",
        "images": ["https://example.test/legacy.jpg"],
        "status": "published",
        "created_at": h.db.case_archive.documents[0]["created_at"],
    })
    h.db.case_archive.documents.append({
        "_id": ObjectId(),
        "author_id": h.author_id,
        "title": "Unpublished case",
        "status": "draft",
    })
    response = h.client.get("/cases")
    assert response.status_code == 200
    assert {case["title"] for case in response.json()["cases"]} == {
        "Peripheral film case",
        "Legacy case",
    }
    legacy = h.client.get(f"/cases/{legacy_id}").json()["case"]
    assert legacy["images"] == ["https://example.test/legacy.jpg"]
    assert legacy["category"] is None


def test_publish_edit_and_delete_are_authorized(case_harness):
    h = case_harness
    case_id = h.client.post("/cases", json=case_body()).json()["case"]["id"]
    h.active["id"] = str(h.other_id)
    assert h.client.post("/cases", json=case_body()).status_code == 403
    assert h.client.put(f"/cases/{case_id}", json={"title": "Changed"}).status_code == 403
    assert h.client.delete(f"/cases/{case_id}").status_code == 403
    assert len(h.db.case_archive.documents) == 1

    h.active["id"] = str(h.author_id)
    updated = h.client.put(f"/cases/{case_id}", json={"title": "Updated case"})
    assert updated.status_code == 200
    assert updated.json()["case"]["title"] == "Updated case"
    case_object_id = ObjectId(case_id)
    h.db.case_comments.documents.append({
        "_id": ObjectId(),
        "case_id": case_object_id,
        "user_id": h.author_id,
        "content": "A useful observation",
        "parent_comment_id": None,
    })
    h.db.case_comment_likes.documents.append({
        "_id": ObjectId(),
        "case_id": case_object_id,
        "comment_id": h.db.case_comments.documents[0]["_id"],
        "user_id": h.other_id,
    })
    assert h.client.delete(f"/cases/{case_id}").status_code == 200
    assert h.client.get(f"/cases/{case_id}").status_code == 404
    assert h.db.case_comments.documents == []
    assert h.db.case_comment_likes.documents == []


def test_partial_edit_preserves_but_explicit_null_clears_legacy_diagnosis(case_harness):
    h = case_harness
    created = h.client.post(
        "/cases", json=case_body(diagnosis="Iron deficiency anemia")
    ).json()["case"]
    case_id = created["id"]

    partial = h.client.put(f"/cases/{case_id}", json={"title": "Edited title"})
    assert partial.status_code == 200
    assert partial.json()["case"]["diagnosis"] == "Iron deficiency anemia"

    cleared = h.client.put(f"/cases/{case_id}", json={"diagnosis": None})
    assert cleared.status_code == 200
    assert cleared.json()["case"]["diagnosis"] is None


def test_like_count_status_save_and_my_filter(case_harness):
    h = case_harness
    case_id = h.client.post("/cases", json=case_body()).json()["case"]["id"]
    liked = h.client.post(f"/cases/{case_id}/like").json()
    assert liked["liked"] is True and liked["likes_count"] == 1
    assert liked["status"] == "published"
    unliked = h.client.post(f"/cases/{case_id}/like").json()
    assert unliked["liked"] is False and unliked["likes_count"] == 0
    assert unliked["status"] == "published"
    saved = h.client.post(f"/cases/{case_id}/save").json()
    assert saved["saved"] is True and saved["saves_count"] == 1
    assert h.client.get(f"/cases/{case_id}").json()["case"]["saves_count"] == 1
    assert len(h.client.get("/cases/saved").json()["cases"]) == 1
    unsaved = h.client.post(f"/cases/{case_id}/save").json()
    assert unsaved["saved"] is False and unsaved["saves_count"] == 0
    assert len(h.client.get("/cases/saved").json()["cases"]) == 0
    assert len(h.client.get("/cases/my").json()["cases"]) == 1


def test_case_comments_replies_likes_and_counts(case_harness):
    h = case_harness
    case_id = h.client.post("/cases", json=case_body()).json()["case"]["id"]

    created = h.client.post(
        f"/cases/{case_id}/comments",
        json={"content": "  A useful observation  "},
    )
    assert created.status_code == 200
    first = created.json()["comment"]
    assert first["content"] == "A useful observation"
    assert first["parent_comment_id"] is None
    assert first["likes_count"] == 0
    assert first["liked_by_me"] is False

    h.active["id"] = str(h.other_id)
    reply_response = h.client.post(
        f"/cases/{case_id}/comments/{first['id']}/reply",
        json={"content": "I agree with this finding."},
    )
    assert reply_response.status_code == 200
    reply = reply_response.json()["comment"]
    assert reply["parent_comment_id"] == first["id"]

    liked = h.client.post(f"/cases/{case_id}/comments/{first['id']}/like")
    assert liked.status_code == 200
    assert liked.json() == {"liked": True, "likes_count": 1}
    comments = h.client.get(f"/cases/{case_id}/comments").json()["comments"]
    first_after_like = next(comment for comment in comments if comment["id"] == first["id"])
    assert first_after_like["liked_by_me"] is True
    assert first_after_like["likes_count"] == 1
    assert h.client.get(f"/cases/{case_id}").json()["case"]["comments_count"] == 2

    unliked = h.client.post(f"/cases/{case_id}/comments/{first['id']}/like")
    assert unliked.status_code == 200
    assert unliked.json() == {"liked": False, "likes_count": 0}
    assert h.client.post(
        f"/cases/{case_id}/comments",
        json={"content": "   "},
    ).status_code == 422


def test_unpublished_case_comments_are_only_visible_to_the_author(case_harness):
    h = case_harness
    case_id = h.client.post("/cases", json=case_body()).json()["case"]["id"]
    h.db.case_archive.documents[0]["status"] = "draft"

    h.active["id"] = str(h.other_id)
    assert h.client.get(f"/cases/{case_id}/comments").status_code == 404
    assert h.client.post(
        f"/cases/{case_id}/comments",
        json={"content": "Private comment"},
    ).status_code == 404

    h.active["id"] = str(h.author_id)
    assert h.client.get(f"/cases/{case_id}/comments").status_code == 200
