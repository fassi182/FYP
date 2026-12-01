import asyncio
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

os.environ.setdefault("MONGODB_URI", "mongodb://localhost:27017")
os.environ.setdefault("DATABASE_NAME", "morphology_storage_test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bson import ObjectId

from app.services import morphology_storage as storage


class AsyncCursor:
    def __init__(self, items): self.items = items
    def __aiter__(self): return self._iterate()
    async def _iterate(self):
        for item in self.items: yield item


def test_delete_assets_retains_saved_and_other_session_references(monkeypatch):
    saved, shared, orphan = ObjectId(), ObjectId(), ObjectId()
    files = [{"_id": item} for item in (saved, shared, orphan)]
    class Files:
        def find(self, _query): return AsyncCursor(files)
    class Analyses:
        async def find_one(self, query): return {"_id": ObjectId()} if query["source_input.storage.file_id"] == saved else None
    class Sessions:
        def find(self, _query): return AsyncCursor([{"assets": {"xai": {"file_id": shared}}}])
    class DB:
        ai_analyses = Analyses()
        morphology_sessions = Sessions()
        def __getitem__(self, key): return Files()
    db = DB()
    delete = AsyncMock()
    monkeypatch.setattr(storage, "bucket", lambda _db: SimpleNamespace(delete=delete))
    asyncio.run(storage.delete_assets(db, "current", "owner"))
    delete.assert_awaited_once_with(orphan)
