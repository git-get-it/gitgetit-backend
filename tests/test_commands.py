import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
from sqlalchemy import select, update

from app.ai.commands import parse
from app.api.classification import fingerprint
from app.database.models import Issue, SavedClassification
from app.database.session import transaction
from app.main import app
from tests.cache_fixture import cached_issue


class Commands(unittest.IsolatedAsyncioTestCase):
    url = "/ai/repositories/42/commands/preview"

    async def asyncSetUp(self):
        self.data = {"title": "Login crashes", "body": None, "comments": ["Windows client"]}
        self.engine = cached_issue(self, self.data)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        with transaction(self.engine) as db:
            now = datetime.now(UTC)
            db.add(Issue(account_id=1, repository_id=42, id=4, number=2, title="Login timeout",
                         html_url="", body=None, state="closed", comment_count=0, created_at=now,
                         updated_at=now, closed_at=now))
            db.add(SavedClassification(account_id=1, repository_id=42, issue_id=3, provider="ollama",
                model="test", classified_at=now, input_hash=fingerprint(self.data),
                result_json='{"category":"bug","priority":"high","severity":"major","labels":[],'
                            '"confidence":0.9,"reason":"Reproducible"}'))

    async def preview(self, command, **options):
        response = await self.client.post(self.url, json={"command": command, **options})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        return response.json()

    async def test_filters_and_staleness(self):
        command = "Find all high-priority login-related bugs."
        result = await self.preview(command)
        self.assertEqual(result["filters"]["keywords"], ["login"])
        self.assertEqual(result["total_count"], 1)
        self.assertEqual((await self.preview("show major severity bugs"))["total_count"], 1)
        self.assertEqual((await self.preview("list low-priority bugs"))["total_count"], 0)
        with transaction(self.engine) as db:
            db.execute(update(Issue).where(Issue.id == 3).values(body="edited"))
        result = await self.preview(command)
        self.assertEqual((result["total_count"], result["skipped_unclassified"]), (0, 1))

    async def test_read_only(self):
        result = await self.preview("resolve login crash issues")
        self.assertEqual(result["intent"], "preview_close")
        self.assertTrue(result["requires_confirmation"])
        self.assertEqual([item["issue_number"] for item in result["issues"]], [1])
        self.assertTrue(result["issues"][0]["reasons"])
        self.assertEqual((await self.preview("close #2"))["issues"], [])
        self.assertEqual((await self.preview("show closed issues"))["issues"][0]["issue_number"], 2)
        self.assertEqual((await self.preview("show Windows issues"))["total_count"], 1)
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.state).where(Issue.id == 3)), "open")

    async def test_search(self):
        result = await self.preview("find login issues any status", search={}, limit=1, min_similarity=0.01)
        self.assertEqual(result["total_count"], 2)
        self.assertEqual(len(result["issues"]), 1)
        self.assertGreater(result["issues"][0]["similarity"], 0)
        self.assertFalse(result["requires_confirmation"])
        self.assertEqual((await self.preview("show #999"))["issues"], [])

    async def test_scope_and_validation(self):
        for command in ("close all issues", "resolve", "delete #1", "close #1 except #2",
                        "find open closed bugs", "show #0", "close #1-#4", "close closed issues"):
            with self.subTest(command=command):
                with self.assertRaises(ValueError):
                    parse(command)
        for payload in ({"command": "close #1", "confirm": True}, {"command": "  "},
                        {"command": "close all issues"}, {"command": "search login", "limit": 0}):
            self.assertEqual((await self.client.post(self.url, json=payload)).status_code, 422)
        for account, status in ((None, 401), ({"account_id": 2}, 404)):
            with patch("app.auth.credentials.load", return_value=account):
                response = await self.client.post(self.url, json={"command": "show #1"})
                self.assertEqual(response.status_code, status)
