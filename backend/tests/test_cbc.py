"""CBC route boundary tests; GridFS and the dummy pipeline are mocked."""
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "cbc_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.routes import cbc as routes


class Collection:
    def __init__(self): self.docs = []
    async def insert_one(self, doc):
        self.docs.append(dict(doc)); return SimpleNamespace(inserted_id=doc["_id"])
    async def find_one(self, query): return next((d for d in self.docs if all(d.get(k) == v for k,v in query.items())), None)
    async def delete_one(self, query): self.docs = [d for d in self.docs if not all(d.get(k) == v for k,v in query.items())]
    def find(self, query):
        docs = [d for d in self.docs if all(d.get(k) == v for k,v in query.items())]
        return SimpleNamespace(sort=lambda *_: SimpleNamespace(to_list=lambda length: docs[:length]))


@pytest.fixture
def harness(monkeypatch):
    uid = str(ObjectId())
    db = SimpleNamespace(cbc_reports=Collection(), ai_analyses=Collection())
    monkeypatch.setattr(routes, "get_database", lambda: db)
    monkeypatch.setattr(routes, "validate_blood_image", AsyncMock(return_value={"valid": True, "message": "accepted"}))
    report = {"report_type": "CBC", "interpretation": "Dummy CBC report generated for development testing. This is not a real medical result."}
    monkeypatch.setattr(routes, "generate_dummy_cbc_report", AsyncMock(return_value=report))
    file_id = ObjectId()
    monkeypatch.setattr(routes, "save_source", AsyncMock(return_value={
        "type": "gridfs", "bucket": "cbc_assets", "file_id": file_id,
        "filename": "blood.png", "mime_type": "image/png", "size_bytes": 4,
    }))
    delete_source = AsyncMock()
    monkeypatch.setattr(routes, "delete_source", delete_source)
    saved = AsyncMock(return_value={"id": str(ObjectId())})
    monkeypatch.setattr(routes, "create_saved_analysis", saved)
    app = FastAPI(); app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: uid
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, db=db, uid=uid, saved=saved, delete_source=delete_source)


def test_success_persists_upload_snapshot_and_keeps_response_contract(harness):
    h = harness
    response = h.client.post("/cbc/analyze", files={"image": ("blood.png", b"data", "image/png")})
    assert response.status_code == 200
    body = response.json()["report"]
    assert set(body) == {"id", "user_id", "image_name", "image_content_type", "status", "validation", "report", "created_at", "updated_at"}
    assert body["report"]["interpretation"].startswith("Dummy CBC")
    stored = h.db.cbc_reports.docs[0]
    assert stored["image_storage"]["bucket"] == "cbc_assets"
    h.saved.assert_awaited_once()
    assert h.saved.await_args.kwargs["source_output"] == {"report": stored["report"]}
    assert h.saved.await_args.kwargs["source_record_id"] == stored["_id"]


def test_size_and_extension_limits(harness, monkeypatch):
    monkeypatch.setattr(routes, "MAX_CBC_IMAGE_BYTES", 3)
    assert harness.client.post("/cbc/analyze", files={"image": ("ok.png", b"1234", "image/png")}).status_code == 413
    assert harness.client.post("/cbc/analyze", files={"image": ("bad.gif", b"1", "image/gif")}).status_code == 400
    assert not harness.db.cbc_reports.docs
    assert not harness.saved.await_count


def test_invalid_content_type_rejected(harness):
    assert harness.client.post("/cbc/analyze", files={"image": ("x.png", b"x", "text/plain")}).status_code == 400
    assert not harness.db.cbc_reports.docs


def test_historical_report_response_has_no_storage_details():
    report = {"_id": ObjectId(), "user_id": ObjectId(), "image_storage": {"bucket": "cbc_assets", "file_id": ObjectId()}, "report": {}}
    assert "image_storage" not in routes.report_to_response(report)


def test_deleting_report_preserves_source_referenced_by_saved_analysis(harness, monkeypatch):
    response = harness.client.post("/cbc/analyze", files={"image": ("blood.png", b"data", "image/png")})
    report = response.json()["report"]
    monkeypatch.setattr(
        harness.db.ai_analyses,
        "find_one",
        AsyncMock(return_value={"_id": ObjectId()}),
    )

    deleted = harness.client.delete(f"/cbc/reports/{report['id']}")

    assert deleted.status_code == 200
    assert harness.db.cbc_reports.docs == []
    harness.delete_source.assert_not_awaited()
