import asyncio
import hmac
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.config import settings
from app.main import app
from tests.cache_fixture import seed


class Webhooks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("app.database.session.default_path", return_value=Path(folder) / "db"))
        self.enterContext(patch("app.auth.credentials.load", return_value={"account_id": 1}))
        self.enterContext(patch.object(settings, "github_webhook_secret", SecretStr("test")))
        await self.enterAsyncContext(app.router.lifespan_context(app))
        seed(app.state.db_engine, {"title":"Sample", "body":None, "comments":[]})
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))

    async def send(self, raw=b'{"repository":{"id":42}}', event="issues", key=b"test", delivery="one"):
        signature = hmac.digest(key, raw, "sha256").hex()
        response = await self.api.post("/webhooks/github", content=raw, headers={
            "X-GitHub-Delivery":delivery, "X-GitHub-Event":event,
            "X-Hub-Signature-256":"sha256=" + signature})
        return response.status_code

    async def test_auth(self):
        self.assertEqual(await self.send(key=b"invalid"), 401)
        self.assertEqual(await self.send(event="ping"), 204)
        self.assertEqual(await self.send(raw=b"{}"), 400)
        with patch.object(settings, "github_webhook_secret", None):
            self.assertEqual(await self.send(), 503)
        with patch("app.api.webhooks.MAX_BYTES", 5):
            self.assertEqual(await self.send(), 413)
        self.assertFalse(app.state.webhooks.ready.is_set())

    async def test_delivery(self):
        from app.api.automation import tick
        url = "/workspace/repositories/42/automation"
        repo = SimpleNamespace(id=42, full_name="demo/test", has_issues=True)
        with (patch("app.api.automation.current_session", return_value=("connected","fake")),
              patch("app.api.automation.verified_profile", return_value=SimpleNamespace(id=1)),
              patch("app.api.automation.accessible_repositories", return_value=[repo]),
              patch("app.api.automation.full_sync") as sync):
            await tick(app, frozenset({42}))
            sync.assert_not_called()
            for realtime in (False, True):
                response = await self.api.put(url, json={"enabled":True, "realtime":realtime})
                self.assertEqual(response.status_code, 200)
                await tick(app)
                sync.reset_mock()
                await tick(app, frozenset({99 if realtime else 42}))
                sync.assert_not_called()
            self.assertEqual(await self.send(), 202)
            self.assertEqual(await self.send(event="issue_comment", delivery="two",
                             raw=b'{"repository":{"id":42},"action":"created"}'), 202)
            for _ in range(100):
                if sync.await_count:
                    break
                await asyncio.sleep(0.05)
            sync.assert_awaited_once_with(app, ("fake","repos/demo/test"), expected=(1,42))
            self.assertEqual(await self.send(), 202)
            self.assertFalse(app.state.webhooks.ready.is_set())

    async def test_isolated_relay(self):
        from app.webhook_relay import app as relay
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay),
                                     base_url="https://public.example") as public:
            for path in ("/docs", "/openapi.json", "/auth/github/me", "/"):
                self.assertEqual((await public.get(path)).status_code, 404)
            self.assertEqual((await public.post("/webhooks/github")).status_code, 401)
            local = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
            self.api = public
            with patch("app.webhook_relay.httpx.AsyncClient", return_value=local):
                self.assertEqual(await self.send(), 202)
            self.assertEqual(app.state.webhooks.drain(), {42})
