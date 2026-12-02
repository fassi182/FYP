"""Case Archive attachment validation and authorization boundary tests."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "case_attachment_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from app.routes import cases as routes
from app.services.case_attachment_storage import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_CASE,
    MAX_UPLOAD_BYTES,
    validate_case_attachment,
)


@pytest.mark.parametrize(
    ("filename", "mime", "data", "expected"),
    [
        ("smear.jpg", "image/jpeg", b"\xff\xd8\xffpayload", "image/jpeg"),
        ("smear.png", "image/png", b"\x89PNG\r\n\x1a\npayload", "image/png"),
        ("smear.webp", "image/webp", b"RIFF\x04\0\0\0WEBPpayload", "image/webp"),
        ("report.pdf", "application/pdf", b"%PDF-1.7\npayload", "application/pdf"),
    ],
)
def test_supported_attachment_signatures(filename, mime, data, expected):
    result = validate_case_attachment(filename, mime, data)
    assert result["content_type"] == expected
    assert result["filename"] == filename


@pytest.mark.parametrize(
    ("filename", "mime", "data"),
    [
        ("script.sh", "text/plain", b"#!/bin/sh"),
        ("smear.png", "image/png", b"not a PNG"),
        ("smear.jpg", "image/png", b"\xff\xd8\xffpayload"),
        ("report.pdf", "application/pdf", b"not a PDF"),
    ],
)
def test_rejects_unsupported_or_mismatched_attachment(filename, mime, data):
    with pytest.raises(HTTPException):
        validate_case_attachment(filename, mime, data)


def test_attachment_filename_is_sanitized_and_upload_limits_are_explicit():
    item = validate_case_attachment(r"..\..\patient\slide.jpg", "image/jpeg", b"\xff\xd8\xff")
    assert "/" not in item["filename"] and "\\" not in item["filename"]
    assert ".." not in item["filename"]
    assert MAX_ATTACHMENT_BYTES == 10 * 1024 * 1024
    assert MAX_UPLOAD_BYTES == 50 * 1024 * 1024
    assert MAX_ATTACHMENTS_PER_CASE == 10


class CaseCollection:
    def __init__(self, case):
        self.case = case

    async def find_one(self, _query):
        return self.case

    async def update_one(self, _query, update):
        self.case.setdefault("attachments", []).extend(
            update["$push"]["attachments"]["$each"]
        )
        return SimpleNamespace(modified_count=1)


class ReadCollection:
    def __init__(self, documents=None):
        self.documents = documents or []

    async def find_one(self, query):
        return next(
            (document for document in self.documents if all(document.get(k) == v for k, v in query.items())),
            None,
        )

    async def count_documents(self, query):
        return sum(
            all(document.get(key) == value for key, value in query.items())
            for document in self.documents
        )


def test_only_case_author_can_upload(monkeypatch):
    author_id = ObjectId()
    other_id = ObjectId()
    case_id = ObjectId()
    db = SimpleNamespace(case_archive=CaseCollection({"_id": case_id, "author_id": author_id}))
    monkeypatch.setattr(routes, "get_database", lambda: db)
    save = AsyncMock()
    monkeypatch.setattr(routes, "save_case_attachment", save)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: str(other_id)

    with TestClient(app) as client:
        response = client.post(
            f"/cases/{case_id}/attachments",
            files={"attachments": ("slide.jpg", b"\xff\xd8\xffdata", "image/jpeg")},
        )

    assert response.status_code == 403
    save.assert_not_awaited()


def test_author_can_upload_multiple_supported_attachments(monkeypatch):
    author_id = ObjectId()
    case_id = ObjectId()
    case = {
        "_id": case_id,
        "author_id": author_id,
        "title": "Film case",
        "description": "Findings",
        "explanation": "Learning points",
        "status": "published",
        "attachments": [],
    }
    db = SimpleNamespace(
        case_archive=CaseCollection(case),
        users=ReadCollection([{"_id": author_id, "name": "Author"}]),
        case_votes=ReadCollection(),
        saved_cases=ReadCollection(),
        case_comments=ReadCollection(),
    )
    monkeypatch.setattr(routes, "get_database", lambda: db)
    file_ids = [ObjectId(), ObjectId()]
    save = AsyncMock(side_effect=file_ids)
    set_state = AsyncMock()
    monkeypatch.setattr(routes, "save_case_attachment", save)
    monkeypatch.setattr(routes, "set_case_attachment_state", set_state)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: str(author_id)
    with TestClient(app) as client:
        response = client.post(
            f"/cases/{case_id}/attachments",
            files=[
                ("attachments", ("slide.jpg", b"\xff\xd8\xffimage", "image/jpeg")),
                ("attachments", ("report.pdf", b"%PDF-1.7\nreport", "application/pdf")),
            ],
        )

    assert response.status_code == 200
    records = response.json()["case"]["attachments"]
    assert [record["filename"] for record in records] == ["slide.jpg", "report.pdf"]
    assert [record["content_type"] for record in records] == ["image/jpeg", "application/pdf"]
    assert save.await_count == 2
    assert set_state.await_count == 2


def test_attachment_reads_still_require_authentication():
    app = FastAPI()
    app.include_router(routes.router)
    with TestClient(app) as client:
        response = client.get(f"/cases/{ObjectId()}/attachments/{ObjectId()}")
    assert response.status_code == 401
