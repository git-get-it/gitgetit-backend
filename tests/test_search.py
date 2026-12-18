"""End-to-end vector indexing and search on temporary desktop caches."""
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import delete, select, update

from pydantic import SecretStr
from app.ai import gemini_provider, ollama_provider, openai_provider, openrouter_provider
from app.database import v001, v002, v003, v004
from app.database.models import Comment, Issue, IssueEmbedding
from app.database.session import open_database, transaction
from app.main import app
from tests.cache_fixture import cached_issue, seed


class SearchTests(unittest.IsolatedAsyncioTestCase):
    base = "/ai/repositories/42"
    neural = {"provider": "ollama", "model": "test-embed:latest"}

    async def asyncSetUp(self):
        self.engine = cached_issue(self, {"title": "Crash on login", "body": None,
                                          "comments": ["stacktrace", None]})
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        with transaction(self.engine) as db:
            now = datetime.now(UTC)
            for number, title in [(2, "Login crash again"), (3, "Dark theme")]:
                db.add(Issue(account_id=1, repository_id=42, id=number+3, number=number, title=title,
                             html_url="", body=None, state="open" if number == 3 else "closed",
                             comment_count=0, created_at=now, updated_at=now))

    async def post(self, body, route="/search", expected=200):
        response = await self.client.post(self.base + route, json=body)
        self.assertEqual(response.status_code, expected, response.text)
        if response.is_success:
            self.assertEqual(response.headers.get("cache-control"), "no-store")
        return response.json()

    async def test_index_persistence_and_incremental_refresh(self):
        with patch.object(ollama_provider, "client", side_effect=AssertionError("Unexpected HTTP")):
            first = await self.post({}, "/embeddings")
            self.assertEqual((first["generated"], first["reused"]), (3, 0))
            self.engine.dispose()
            result = await self.post({"query": " STACKTRACE "})
            self.assertEqual(result["index"]["reused"], 3)
            self.assertEqual([r["issue_number"] for r in result["results"]], [1])
            for change in (update(Comment).where(Comment.id == 1).values(body="new symptom"),
                           update(Issue).where(Issue.number == 2).values(title="Login fixed"),
                           update(Issue).where(Issue.number == 2).values(body="edited"),
                           delete(Comment)):
                with transaction(self.engine) as db:
                    db.execute(change)
                result = await self.post({"query": "stacktrace"})
                self.assertEqual(result["results"], [])
                self.assertEqual(result["index"]["generated"], 1)
            self.assertEqual((await self.post({"force": True}, "/embeddings"))["generated"], 3)

    async def test_similar_filter_and_limits(self):
        similar = await self.post({"issue_number": 1})
        self.assertEqual([r["issue_number"] for r in similar["results"]], [2])
        self.assertEqual((await self.post({"issue_number": 1, "state": "open"}))["results"], [])
        self.assertEqual((await self.post({"query": "login", "min_score": 1}))["results"], [])
        self.assertEqual(len((await self.post({"query": "login", "limit": 1}))["results"]), 1)
        await self.post({"issue_number": 88}, expected=404)

    async def test_bad_search(self):
        for body in ({}, {"query": "   "}, {"query": "test", "issue_number": 1},
                     {"query": "test", "limit": 101}, {"query": "test", "model": "bogus"},
                     {"query": "x", "provider": "ollama"}, {"query": "x", "host": "external"}):
            await self.post(body, expected=422)

    async def test_scoping_and_deletion(self):
        for account, repo in [(2, 42), (1, 78)]:
            seed(self.engine, {"title": "private", "body": None, "comments": []}, account, repo)
        self.assertEqual((await self.post({"query": "private"}))["results"], [])
        with patch("app.auth.credentials.load", return_value={"account_id": 2}):
            result = await self.post({"query": "private"})
            self.assertEqual(result["index"]["total"], 1)
            self.assertEqual(result["results"][0]["title"], "private")
        with patch("app.auth.credentials.load", return_value=None):
            await self.post({"query": "abc"}, expected=401)
        with transaction(self.engine) as db:
            db.execute(delete(Issue).where(Issue.account_id == 1, Issue.repository_id == 42))
            self.assertEqual(db.scalars(select(IssueEmbedding.account_id)).all(), [2])
        result = await self.post({"query": "crash"})
        self.assertEqual((result["index"]["total"], result["results"]), (0, []))

    def mock_server(self):
        self.digest = "digest-1"
        self.caps = ["embedding"]
        self.remote = False
        self.batches = []
        self.bad = None
        self.on_embed = None

        def handle(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertNotIn("authorization", request.headers)
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [
                    {"name": self.neural["model"], "digest": self.digest}]})
            if request.url.path == "/api/show":
                return httpx.Response(200, json={"capabilities": self.caps, "remote_model": self.remote,
                                                 "model_info": {"general.architecture": "bert"}})
            self.assertEqual(request.url.path, "/api/embed")
            payload = json.loads(request.content)
            self.assertFalse(payload["truncate"])
            self.batches.append(payload["input"])
            if self.on_embed:
                self.on_embed()
            result = [[1., 0.] if "login" in text.lower() or text == "authentication"
                       else [0., 1.] for text in payload["input"]]
            return httpx.Response(200, json={"embeddings": self.bad if self.bad is not None else result})

        self.enterContext(patch.object(ollama_provider, "client", side_effect=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handle), base_url=ollama_provider.BASE)))

    async def test_dense_query_and_model_revision(self):
        self.mock_server()
        result = await self.post(self.neural | {"query": "authentication"})
        self.assertEqual([r["issue_number"] for r in result["results"]], [1, 2])
        self.assertEqual(len(self.batches[0]), 4)
        self.assertIn("stacktrace", self.batches[0][0])
        result = await self.post(self.neural | {"issue_number": 2})
        self.assertEqual(result["results"][0]["issue_number"], 1)
        self.assertEqual(len(self.batches), 1)
        self.digest = "new"
        self.assertEqual((await self.post(self.neural, "/embeddings"))["generated"], 3)
        self.assertEqual((await self.post({}, "/embeddings"))["generated"], 3)

    async def test_reject_unverified_or_chat_models(self):
        self.mock_server()
        self.remote = True
        await self.post(self.neural, "/embeddings", 409)
        self.remote = False
        self.caps = ["completion"]
        await self.post(self.neural, "/embeddings", 409)
        self.assertFalse(self.batches)

    async def test_invalid_vectors_leave_index_intact(self):
        self.mock_server()
        await self.post(self.neural, "/embeddings")
        for bad in ([], [[0., 0.]] * 3, [[1.], [1., 2.], [1.]], [["secret"]] * 3):
            self.bad = bad
            error = await self.post(self.neural | {"force": True}, "/embeddings", 502)
            self.assertNotIn("secret", str(error))
        self.assertEqual((await self.post(self.neural, "/embeddings"))["reused"], 3)

    async def test_long_discussion(self):
        self.mock_server()
        with transaction(self.engine) as db:
            db.execute(update(Comment).where(Comment.id == 1).values(body="long " * 6000 + "tail"))
        await self.post(self.neural, "/embeddings")
        self.assertGreater(len(self.batches), 1)
        self.assertTrue(all(len(batch) <= 16 for batch in self.batches))
        self.assertIn("tail", "".join(text for batch in self.batches for text in batch))

    async def test_mid_index_sync(self):
        self.mock_server()
        def change():
            with transaction(self.engine) as db:
                db.execute(update(Comment).values(body="changed"))
        self.on_embed = change
        await self.post(self.neural, "/embeddings", 409)
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(IssueEmbedding)))


    async def test_saved_embedding_choice(self):
        self.mock_server()
        url = "/ai/embeddings/settings"
        local = {"provider": "local", "model": "tfidf-v1"}
        self.assertEqual((await self.client.get(url)).json(), local)
        self.assertEqual((await self.client.put(url, json=self.neural)).json(), self.neural)
        self.engine.dispose()
        self.assertEqual((await self.client.get(url)).json(), self.neural)
        self.assertEqual((await self.post({}, "/embeddings"))["model"], self.neural["model"])
        self.assertEqual((await self.post({"query": "authentication"}))["index"]["reused"], 3)
        self.assertEqual((await self.post(local, "/embeddings"))["provider"], "local")
        self.assertEqual((await self.post({"issue_number": 1}))["index"]["provider"], "ollama")
        with patch("app.auth.credentials.load", return_value={"account_id": 2}):
            self.assertEqual((await self.client.get(url)).json(), local)
        self.assertEqual((await self.client.put(url, json=local)).json(), local)
        self.assertEqual((await self.client.get(url)).json(), local)

    async def test_embedding_discovery_and_invalid_selection(self):
        self.mock_server()
        url = "/ai/embeddings/settings"
        models = "/ai/embeddings/models"
        self.assertIn(self.neural, (await self.client.get(models)).json()["models"])
        self.caps = ["completion"]
        self.assertNotIn(self.neural, (await self.client.get(models)).json()["models"])
        self.assertEqual((await self.client.put(url, json=self.neural)).status_code, 409)
        self.assertEqual((await self.client.put(url, json={**self.neural, "account_id": 2})).status_code, 422)
        self.assertEqual((await self.client.get(url)).json()["provider"], "local")
        with patch("app.auth.credentials.load", return_value=None):
            self.assertEqual((await self.client.get(models)).status_code, 401)
            self.assertEqual((await self.client.put(url, json=self.neural)).status_code, 401)

    async def test_saved_model_unavailable(self):
        self.mock_server()
        url = "/ai/embeddings/settings"
        self.assertEqual((await self.client.put(url, json=self.neural)).status_code, 200)
        with patch.object(ollama_provider, "request", side_effect=ollama_provider.LocalServerError("offline")):
            choices = (await self.client.get("/ai/embeddings/models")).json()
            self.assertEqual(choices["ollama_status"], "unavailable")
            self.assertEqual(choices["models"], [{"provider": "local", "model": "tfidf-v1"}])
            await self.post({"query": "login"}, expected=503)
            self.assertEqual((await self.client.get(url)).json(), self.neural)


    async def test_follow_main(self):
        self.mock_server()
        url = "/ai/embeddings/settings"
        follow = {"use_main_model": True}
        self.assertEqual((await self.client.put(url, json=follow)).json(), follow)
        self.assertEqual((await self.client.get(url)).json(), follow)
        await self.post({"query": "authentication"}, expected=409)
        body = {"main_model": self.neural, "query": "authentication"}
        await self.post(body, expected=409)
        self.caps = ["completion"]
        await self.post(body, expected=409)
        self.caps.append("embedding")
        self.assertEqual((await self.post(body))["index"]["model"], self.neural["model"])
        await self.post({**body, **self.neural}, expected=422)
        await self.post({"main_model": {"provider": "openai", "model": "chat"}}, "/embeddings", 409)
        self.assertEqual((await self.post({"provider": "local"}, "/embeddings"))["provider"], "local")

    async def test_separate_openai_embedding(self):
        choice = {"provider": "openai", "model": "text-embedding-3-small"}
        url = "/ai/embeddings/settings"
        self.assertEqual((await self.client.put(url, json=choice)).json(), choice)
        async def respond(request):
            self.assertEqual(str(request.url), "https://api.openai.com/v1/embeddings")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], choice["model"])
            rows = [{"index": i, "embedding": [1., 0.] if "login" in text.lower() else [0., 1.]}
                    for i, text in enumerate(payload["input"])]
            return httpx.Response(200, json={"data": rows[::-1]})

        client = httpx.AsyncClient
        with patch.object(openai_provider, "load_key", return_value=SecretStr("fake")) as key, patch(
                "app.embeddings.openai.httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(respond))):
            await self.post({"query": "login"}, expected=422)
            await self.post({"confirm_send_to_openai": 1}, "/embeddings", 422)
            key.assert_not_called()
            result = await self.post({"query": "login", "confirm_send_to_openai": True})
            self.assertEqual([r["issue_number"] for r in result["results"]], [1, 2])
            key.assert_called_once_with(1)
            report = await self.post({"confirm_send_to_openai": True}, "/embeddings")
            self.assertEqual(report["reused"], 3)
            key.assert_called_once_with(1)
            await self.post({"provider": "openai", "model": "chat"}, "/embeddings", 422)

    async def test_separate_gemini_embedding(self):
        choice = {"provider": "gemini", "model": "gemini-embedding-001"}
        url = "/ai/embeddings/settings"
        models = (await self.client.get("/ai/embeddings/models")).json()
        self.assertIn(choice, models["gemini_models"])
        self.assertEqual((await self.client.put(url, json=choice)).json(), choice)

        async def respond(request):
            self.assertEqual(
                str(request.url),
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-001:batchEmbedContents",
            )
            self.assertEqual(request.headers["x-goog-api-key"], "fake")
            payload = json.loads(request.content)
            rows = [
                {"values": [1., 0.] if "login" in item["content"]["parts"][0]["text"].lower() else [0., 1.]}
                for item in payload["requests"]
            ]
            return httpx.Response(200, json={"embeddings": rows})

        client = httpx.AsyncClient
        with patch.object(gemini_provider, "load_key", return_value=SecretStr("fake")) as key, patch(
                "app.embeddings.gemini.httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(respond))):
            await self.post({"query": "login"}, expected=422)
            await self.post({"confirm_send_to_gemini": 1}, "/embeddings", 422)
            key.assert_not_called()
            result = await self.post({"query": "login", "confirm_send_to_gemini": True})
            self.assertEqual([r["issue_number"] for r in result["results"]], [1, 2])
            key.assert_called_once_with(1)
            report = await self.post({"confirm_send_to_gemini": True}, "/embeddings")
            self.assertEqual(report["reused"], 3)
            key.assert_called_once_with(1)
            await self.post({"provider": "gemini", "model": "gemini-3.5-flash-lite"}, "/embeddings", 422)

    async def test_separate_openrouter_embedding(self):
        choice = {"provider": "openrouter", "model": "openai/text-embedding-3-small"}
        url = "/ai/embeddings/settings"
        models = (await self.client.get("/ai/embeddings/models")).json()
        self.assertIn(choice, models["openrouter_models"])
        self.assertEqual((await self.client.put(url, json=choice)).json(), choice)
        status = 200

        async def respond(request):
            self.assertEqual(str(request.url), "https://openrouter.ai/api/v1/embeddings")
            self.assertEqual(request.headers["authorization"], "Bearer fake")
            if status != 200:
                return httpx.Response(status, text="fake")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], choice["model"])
            rows = [{"index": i, "embedding": [1., 0.] if "login" in text.lower() else [0., 1.]}
                    for i, text in enumerate(payload["input"])]
            return httpx.Response(200, json={"data": rows[::-1]})

        client = httpx.AsyncClient
        with patch.object(openrouter_provider, "load_key", return_value=SecretStr("fake")) as key, patch(
                "app.embeddings.openrouter.httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(respond))):
            await self.post({"query": "login"}, expected=422)
            await self.post({"confirm_send_to_openrouter": 1}, "/embeddings", 422)
            key.assert_not_called()
            result = await self.post({"query": "login", "confirm_send_to_openrouter": True})
            self.assertEqual([r["issue_number"] for r in result["results"]], [1, 2])
            key.assert_called_once_with(1)
            report = await self.post({"confirm_send_to_openrouter": True}, "/embeddings")
            self.assertEqual(report["reused"], 3)
            key.assert_called_once_with(1)
            status = 402
            limit = await self.post({"force": True, "confirm_send_to_openrouter": True}, "/embeddings", 429)
            self.assertNotIn("fake", str(limit))
            await self.post({"provider": "openrouter", "model": "chat"}, "/embeddings", 422)


    async def test_duplicate_suggestions(self):
        route = "/issues/1/duplicates"
        report = await self.post({}, route)
        self.assertEqual(report["index"]["generated"], 3)
        self.assertEqual([c["issue_number"] for c in report["candidates"]], [2])
        self.assertIn("login", report["candidates"][0]["shared_terms"])
        self.assertEqual((await self.post({"state": "open"}, route))["candidates"], [])
        self.assertEqual((await self.post({"threshold": 1}, route))["candidates"], [])
        await self.post({"threshold": 1.1}, route, 422)
        await self.post({"limit": 0}, route, 422)
        await self.post({}, "/issues/99/duplicates", 404)
        with patch("app.auth.credentials.load", return_value={"account_id": 2}):
            await self.post({}, route, 404)
        with patch("app.auth.credentials.load", return_value=None):
            await self.post({}, route, 401)

    async def test_duplicate_saved_model_and_cache(self):
        self.mock_server()
        await self.client.put("/ai/embeddings/settings", json=self.neural)
        route = "/issues/1/duplicates"
        result = await self.post({}, route)
        self.assertEqual(result["index"]["model"], self.neural["model"])
        self.assertEqual(result["threshold"], 0.8)
        self.assertEqual([r["issue_number"] for r in result["candidates"]], [2])
        self.assertEqual(result["candidates"][0]["evidence"], "semantic_similarity")
        self.assertEqual((await self.post({}, route))["index"]["reused"], 3)
        self.assertEqual(len(self.batches), 1)
        await self.post({"provider": "openai", "model": "text-embedding-3-small"}, route, 422)


class MigrationTests(unittest.TestCase):
    def test_upgrade_v4(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(temp) / "existing.sqlite3"
        with patch("app.database.session.MIGRATIONS",
                   tuple(m.STATEMENTS for m in (v001, v002, v003, v004))):
            engine = open_database(path)
            try:
                seed(engine, {"title": "Existing", "body": None, "comments": []})
            finally:
                engine.dispose()
        upgraded = open_database(path)
        self.addCleanup(upgraded.dispose)
        with transaction(upgraded) as db:
            self.assertEqual(db.scalar(select(Issue.title)), "Existing")
            self.assertIsNone(db.scalar(select(IssueEmbedding)))
            self.assertEqual(db.connection().exec_driver_sql("PRAGMA foreign_key_check").all(), [])
