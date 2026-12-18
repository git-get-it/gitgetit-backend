"""Offline persistence tests with a real SQLite database and a fake classifier."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update

from app.ai.classification import Classification
from app.ai.provider import ProviderError
from app.database import v001
from app.database.models import Comment, Issue, SavedClassification
from app.database.session import open_database, transaction
from app.main import app
from tests.cache_fixture import cached_issue, seed


class MigrationTests(unittest.TestCase):
    def test_upgrade_populated_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cache.sqlite3"
            with patch("app.database.session.MIGRATIONS", (v001.STATEMENTS,)):
                engine = open_database(path)
                seed(engine, {"title": "Original", "body": None, "comments": []})
                engine.dispose()
            engine = open_database(path)
            try:
                with transaction(engine) as db:
                    self.assertEqual(db.scalar(select(Issue.title)), "Original")
                    self.assertIsNone(db.scalar(select(SavedClassification)))
                    self.assertEqual(db.connection().exec_driver_sql("PRAGMA user_version").scalar(), 10)
            finally:
                engine.dispose()


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    base = "/ai/repositories/42/issues/1/"
    body = {"provider": "ollama", "model": "local"}
    issue = {"title": "Crash", "body": None, "comments": ["details"]}

    async def asyncSetUp(self):
        self.engine = cached_issue(self, self.issue)
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        self.call = self.enterContext(patch("app.ai.ollama_provider.classify"))
        self.call.return_value = Classification(category="bug", priority="high", severity="major",
            labels=["bug"], confidence=0.8, reason="Crash reported")

    async def saved(self):
        response = await self.api.get(self.base + "classifications")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_reuse_refresh_and_failure(self):
        url = self.base + "classify"
        self.assertEqual(await self.saved(), [])
        first = await self.api.post(url, json=self.body)
        self.assertEqual(first.headers["X-Classification-Cache"], "MISS")
        self.engine.dispose()
        again = await self.api.post(url, json=self.body)
        self.assertEqual(again.headers["X-Classification-Cache"], "HIT")
        self.assertEqual(again.json(), first.json())
        self.call.assert_awaited_once()
        self.call.return_value = self.call.return_value.model_copy(update={"confidence": 0.9})
        forced = await self.api.post(url + "?force=true", json=self.body)
        self.assertEqual(forced.json()["confidence"], 0.9)
        record, = await self.saved()
        self.assertFalse(record["stale"])
        self.assertEqual(record["result"], forced.json())
        self.assertTrue(record["classified_at"].endswith("Z"))
        self.call.side_effect = ProviderError("failed")
        self.assertEqual((await self.api.post(url + "?force=true", json=self.body)).status_code, 503)
        self.assertEqual(await self.saved(), [record])

    async def test_freshness_and_cascade(self):
        url = self.base + "classify"
        await self.api.post(url, json=self.body)
        for change in (update(Issue).values(title="Changed"), update(Issue).values(body="Text"),
                       update(Comment).values(body="Edited"), delete(Comment)):
            with transaction(self.engine) as db:
                db.execute(change)
            self.assertTrue((await self.saved())[0]["stale"])
            response = await self.api.post(url, json=self.body)
            self.assertEqual(response.headers["X-Classification-Cache"], "MISS")
        with transaction(self.engine) as db:
            db.execute(delete(Issue))
            self.assertIsNone(db.scalar(select(SavedClassification)))

    async def test_scope_and_model(self):
        for model in ("local", "second"):
            await self.api.post(self.base + "classify", json=self.body | {"model": model})
        self.assertEqual({r["model"] for r in await self.saved()}, {"local", "second"})
        seed(self.engine, self.issue, account_id=2)
        seed(self.engine, self.issue, repository_id=43)
        with patch("app.auth.credentials.load", return_value={"account_id": 2}):
            self.assertEqual(await self.saved(), [])
        other = await self.api.get(self.base.replace("/42/", "/43/") + "classifications")
        self.assertEqual(other.json(), [])

    async def test_sync_during_inference(self):
        def edit(*args):
            with transaction(self.engine) as db:
                db.execute(update(Issue).values(title="New title"))
            return self.call.return_value

        self.call.side_effect = edit
        response = await self.api.post(self.base + "classify", json=self.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(await self.saved(), [])
