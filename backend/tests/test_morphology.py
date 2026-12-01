"""API boundary tests: AI and persistence are isolated; no remote inference is billed."""
import asyncio
from copy import deepcopy
from io import BytesIO
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "morphology_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.routes import morphology as routes
from app.services import morphology_service as service
from app.services import morphology_storage as storage


def matches(doc, query):
    for key, value in query.items():
        actual = doc.get(key)
        if isinstance(value, dict):
            if "$in" in value and actual not in value["$in"]:
                return False
            if "$ne" in value and actual == value["$ne"]:
                return False
        elif actual != value:
            return False
    return True


class Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, fields):
        for key, direction in reversed(fields):
            self.docs.sort(key=lambda doc: doc[key], reverse=direction < 0)
        return self

    def skip(self, count):
        self.docs = self.docs[count:]
        return self

    def limit(self, count):
        self.docs = self.docs[:count]
        return self

    async def to_list(self, length):
        return deepcopy(self.docs[:length])


class Collection:
    def __init__(self):
        self.docs = []

    async def insert_one(self, doc):
        self.docs.append(deepcopy(doc))

    async def find_one(self, query):
        return deepcopy(next((doc for doc in self.docs if matches(doc, query)), None))

    async def update_one(self, query, update):
        for doc in self.docs:
            if matches(doc, query):
                doc.update(deepcopy(update["$set"]))
                return SimpleNamespace(modified_count=1, matched_count=1)
        return SimpleNamespace(modified_count=0, matched_count=0)

    def find(self, query):
        return Cursor([doc for doc in self.docs if matches(doc, query)])

    async def count_documents(self, query):
        return sum(matches(doc, query) for doc in self.docs)

    async def delete_one(self, query):
        self.docs = [doc for doc in self.docs if not matches(doc, query)]


@pytest.fixture
def harness(monkeypatch):
    user_id = str(ObjectId())
    db = SimpleNamespace(morphology_sessions=Collection(),
                         morphology_messages=SimpleNamespace(delete_many=AsyncMock()))
    monkeypatch.setattr(routes, "get_database", lambda: db)
    validation = AsyncMock(return_value={"is_wbc": True, "reason": "WBC visible",
                                        "processing_mode": "huggingface", "confidence": None})
    analysis = AsyncMock(return_value={
        "analysis": {"wbc_type": "Basophil", "confidence": .9,
                     "attributes": {"cell_size": "big"}, "xai_images": [{
                         "attribute": "cell_size", "predicted_class": "big",
                         **{f"{v}_asset": f"cell_size_{v}" for v in ("attention", "gradient", "gradcam")},
                     }]},
        "assets": {"original": {"data": b"source", "content_type": "image/jpeg"}},
    })
    saved = AsyncMock(return_value={
        key: {"file_id": ObjectId(), "content_type": "image/png"}
        for key in ("original", "cell_size_attention", "cell_size_gradient", "cell_size_gradcam")
    })
    deleted = AsyncMock()
    monkeypatch.setattr(routes, "validate_wbc_image", validation)
    monkeypatch.setattr(routes, "analyze_wbc_morphology", analysis)
    monkeypatch.setattr(routes, "save_assets", saved)
    monkeypatch.setattr(routes, "delete_assets", deleted)
    monkeypatch.setattr(routes, "read_asset", AsyncMock(return_value=b"png-data"))
    monkeypatch.setattr(routes, "create_saved_analysis", AsyncMock(return_value={"id": str(ObjectId())}))
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_id] = lambda: user_id
    with TestClient(app) as client:
        sid = client.post("/morphology/sessions").json()["session"]["id"]
        yield SimpleNamespace(client=client, app=app, sid=sid, db=db, validation=validation,
                              analysis=analysis, saved=saved, deleted=deleted, user_id=user_id)


def upload(h, data=b"test-image", filename="cell.jpg"):
    return h.client.post(f"/morphology/sessions/{h.sid}/image",
                         files={"image": (filename, data, "image/jpeg")})


def test_analysis_history_assets_and_delete(harness):
    h = harness
    response = upload(h)
    assert response.status_code == 200
    body = response.json()
    assert "assistant_message" not in body
    session = body["session"]
    assert session["status"] == "completed"
    assert session["analysis"]["wbc_type"] == "Basophil"
    # The immutable snapshot receives the exact route analysis payload.
    routes.create_saved_analysis.assert_awaited_once()
    assert "assets" not in session
    assert h.client.get(f"/morphology/sessions/{h.sid}").json()["session"] == session
    history = h.client.get("/morphology/sessions").json()
    assert history["total"] == 1
    assert history["sessions"][0] == session
    url = session["analysis"]["xai_images"][0]["gradcam_url"]
    asset = h.client.get(url)
    assert asset.content == b"png-data"
    assert asset.headers["cache-control"] == "private, no-store"
    assert h.client.get(session["image"]["url"]).status_code == 200
    assert upload(h).status_code == 409
    h.analysis.assert_awaited_once()
    assert h.client.delete(f"/morphology/sessions/{h.sid}").status_code == 200
    h.deleted.assert_awaited_once()
    assert h.client.get(f"/morphology/sessions/{h.sid}").status_code == 404


def test_negative_detector_never_calls_morphology(harness):
    h = harness
    h.validation.return_value = {"is_wbc": False, "reason": "Not microscopy"}
    response = upload(h).json()
    assert response["accepted"] is False
    assert response["session"]["status"] == "rejected"
    assert response["session"]["analysis"] is None
    h.analysis.assert_not_awaited()
    h.saved.assert_not_awaited()


@pytest.mark.parametrize("status", [400, 422, 502, 503])
def test_detector_errors_are_saved_and_retryable(harness, status):
    h = harness
    h.validation.side_effect = HTTPException(status, "Detector unavailable or uncertain")
    assert upload(h).status_code == status
    record = h.client.get(f"/morphology/sessions/{h.sid}").json()["session"]
    assert record["status"] == "failed"
    assert record["validation"] is None
    h.analysis.assert_not_awaited()
    h.validation.side_effect = None
    assert upload(h).json()["session"]["status"] == "completed"


def test_morphology_failure_cleans_assets(harness):
    h = harness
    h.saved.side_effect = RuntimeError("Storage unavailable")
    assert upload(h).status_code == 500
    record = h.client.get(f"/morphology/sessions/{h.sid}").json()["session"]
    assert record["status"] == "failed" and record["analysis"] is None
    h.deleted.assert_awaited_once()


def test_ownership_on_every_operation(harness):
    h = harness
    upload(h)
    h.app.dependency_overrides[routes.get_current_user_id] = lambda: str(ObjectId())
    base = f"/morphology/sessions/{h.sid}"
    assert h.client.get(base).status_code == 404
    assert h.client.get(base + "/assets/original").status_code == 404
    assert h.client.delete(base).status_code == 404
    assert upload(h).status_code == 404
    assert h.client.get("/morphology/sessions").json()["sessions"] == []


def test_processing_cannot_be_overwritten_or_deleted(harness):
    h = harness
    h.db.morphology_sessions.docs[0]["status"] = "processing"
    assert upload(h).status_code == 409
    assert h.client.delete(f"/morphology/sessions/{h.sid}").status_code == 409
    h.validation.assert_not_awaited()


def test_limits_pagination_invalid_ids_and_no_chat(harness, monkeypatch):
    h = harness
    monkeypatch.setattr(routes, "MAX_IMAGE_BYTES", 4)
    assert upload(h, b"12345").status_code == 413
    assert upload(h, b"").status_code == 400
    assert upload(h, b"123", "bad.txt").status_code == 400
    assert h.client.get("/morphology/sessions/nope").status_code == 400
    assert h.client.post(f"/morphology/sessions/{h.sid}/messages", json={"content": "Hi"}).status_code == 404
    h.client.post("/morphology/sessions")
    history = h.client.get("/morphology/sessions?skip=1&limit=1").json()
    assert history["total"] == 2 and len(history["sessions"]) == 1
    assert h.client.get("/morphology/sessions?limit=101").status_code == 422
    h.validation.assert_not_awaited()


def test_legacy_history_is_labeled(harness):
    doc = harness.db.morphology_sessions.docs[0]
    doc.update(status="ready_for_chat", processing_mode="dummy",
               analysis={"wbc_type": "Segmented Neutrophil", "attributes": {}})
    result = routes.session_to_response(doc)
    assert result["status"] == "legacy"
    assert result["analysis"]["xai_images"] == []


@pytest.mark.parametrize("name,status", [("InvalidImageError", 400), ("UncertainImageError", 422),
                                        ("ConfigurationError", 503), ("WBCDetectionError", 502)])
def test_detector_adapter_translates_real_error_types(monkeypatch, name, status):
    detector = service._detector()
    call = AsyncMock(side_effect=getattr(detector, name)("test failure"))
    monkeypatch.setattr(detector, "validate_wbc_image", call)
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    monkeypatch.delenv("WBC_DETECTOR_MODEL", raising=False)
    monkeypatch.setattr(service, "dotenv_values", lambda path: {"WBC_DETECTOR_MODEL": "test/model"})
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.validate_wbc_image(b"image", "cell.jpg"))
    assert error.value.status_code == status
    call.assert_awaited_once_with(b"image", "cell.jpg", api_key="test-only", model="test/model")


def test_detector_configuration_fallback_and_environment_priority(monkeypatch):
    detector = service._detector()
    call = AsyncMock(return_value={"is_wbc": False})
    monkeypatch.setattr(detector, "validate_wbc_image", call)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("WBC_DETECTOR_MODEL", raising=False)
    monkeypatch.setattr(service, "dotenv_values", lambda path: {
        "GEMINI_API_KEY": "file-key", "WBC_DETECTOR_MODEL": "file/model",
    })
    asyncio.run(service.validate_wbc_image(b"image", "cell.jpg"))
    call.assert_awaited_with(b"image", "cell.jpg", api_key="file-key", model="file/model")
    monkeypatch.setenv("GEMINI_API_KEY", "environment-key")
    monkeypatch.setenv("WBC_DETECTOR_MODEL", "environment/model")
    asyncio.run(service.validate_wbc_image(b"image", "cell.jpg"))
    call.assert_awaited_with(b"image", "cell.jpg", api_key="environment-key", model="environment/model")


@pytest.mark.parametrize("code,status", [("model_unavailable", 503), ("permission_denied", 503),
                                        ("billing_required", 503), ("timeout", 504), ("provider_unavailable", 502)])
def test_provider_error_codes_map_to_backend_status(monkeypatch, code, status):
    detector = service._detector()
    monkeypatch.setattr(detector, "validate_wbc_image", AsyncMock(
        side_effect=detector.WBCDetectionError("Safe error message", code=code),
    ))
    with pytest.raises(HTTPException) as caught:
        asyncio.run(service.validate_wbc_image(b"image"))
    assert caught.value.status_code == status
    assert caught.value.detail == "Safe error message"


def test_adapter_uses_existing_xai_and_encodes_all_overlays(monkeypatch):
    image = Image.new("RGB", (100, 80), "white")
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    model = object()
    def explain(source, *, model):
        assert source.size == (224, 224)
        return {"wbc": "Basophil", "wbc_confidence": .8, "wbc_probabilities": {"Basophil": .8},
                "attributes": {"cell_size": "big"}, "attribute_probabilities": {},
                "cams": {"cell_size": {"predicted_class": "big", "attention_overlay": source,
                                      "gradient_overlay": source, "combined_overlay": source}}}
    monkeypatch.setattr(service, "_morphology_pipeline", lambda: (SimpleNamespace(model=model), explain, 224))
    result = service._analyze(buffer.getvalue())
    assert result["analysis"]["wbc_type"] == "Basophil"
    assert len(result["assets"]) == 4
    assert result["assets"]["original"]["data"] == buffer.getvalue()
    for key, asset in result["assets"].items():
        if key != "original":
            assert Image.open(BytesIO(asset["data"])).format == "PNG"


def test_partial_gridfs_upload_is_cleaned(monkeypatch):
    fake = SimpleNamespace(upload_from_stream=AsyncMock(side_effect=[ObjectId(), RuntimeError("disk full")]))
    monkeypatch.setattr(storage, "bucket", lambda db: fake)
    cleanup = AsyncMock()
    monkeypatch.setattr(storage, "delete_assets", cleanup)
    with pytest.raises(RuntimeError):
        asyncio.run(storage.save_assets(None, "session", "user", {
            "a": {"data": b"a", "content_type": "image/png"},
            "b": {"data": b"b", "content_type": "image/png"},
        }))
    cleanup.assert_awaited_once_with(None, "session", "user")
