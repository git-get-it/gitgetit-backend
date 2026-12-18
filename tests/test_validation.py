import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.database.models import Account, Base, Comment, Issue, IssueLabel, Label, Repository
from app.database.session import open_database, transaction
from app.main import app


class CacheTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "local" / "cache.sqlite3"
        self.engine = open_database(self.path)
        self.addCleanup(lambda: self.engine.dispose())
        self.scope = dict(account_id=1, repository_id=42)
        self.now = datetime.fromisoformat("2026-12-17T11:52:12Z")
        with transaction(self.engine) as db:
            for user in (1, 2):
                db.add(Account(id=user, login=f"user{user}"))
                db.flush()
                db.add(Repository(account_id=user, id=42, full_name="demo/test",
                                  html_url="https://github.com/demo/test", private=True,
                                  archived=False, has_issues=True))
            db.flush()
            db.add(Issue(**self.scope, id=7076931411, number=1, title="fix a problem",
                         html_url="https://github.com/demo/test/issues/1", state="open",
                         comment_count=0, created_at=self.now, updated_at=self.now))

    def test_reopen(self):
        self.engine.dispose()
        self.engine = open_database(self.path)
        self.assertEqual(set(inspect(self.engine).get_table_names()), set(Base.metadata.tables))
        with transaction(self.engine) as db:
            issue = db.scalars(select(Issue)).one()
            self.assertEqual(issue.id, 7076931411)
            self.assertEqual(issue.created_at, self.now)
            self.assertIsNone(issue.body)
            self.assertIsNone(issue.closed_at)
            self.assertEqual(db.connection().exec_driver_sql("PRAGMA user_version").scalar(), 10)

    def test_account_boundary_and_rollback(self):
        with self.assertRaises(IntegrityError), transaction(self.engine) as db:
            db.add(Label(**self.scope, id=3, name="bug", color="ffffff"))
            db.flush()
            db.add(IssueLabel(account_id=2, repository_id=42, issue_id=7076931411, label_id=3))
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(Label)))

    def test_delete_issue_preserves_repository_label(self):
        with transaction(self.engine) as db:
            db.add(Label(**self.scope, id=3, name="bug", color="ffffff"))
            db.flush()
            db.add(IssueLabel(**self.scope, issue_id=7076931411, label_id=3))
            db.add(Comment(**self.scope, issue_id=7076931411, id=5, html_url="https://example.org",
                           created_at=self.now, updated_at=self.now))
            db.flush()
            db.delete(db.scalars(select(Issue)).one())
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(Comment)))
            self.assertIsNone(db.scalar(select(IssueLabel)))
            self.assertIsNotNone(db.scalar(select(Label)))

    def test_newer_schema_rejected(self):
        with self.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA user_version = 999")
        with self.assertRaises(RuntimeError):
            open_database(self.path)


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_lifespan(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "cache.sqlite3"
            with patch("app.database.session.default_path", return_value=path):
                async with app.router.lifespan_context(app):
                    self.assertTrue(inspect(app.state.db_engine).has_table("issues"))


class RepositorySyncTests(unittest.IsolatedAsyncioTestCase):
    url = "/github/repos/demo/test/sync"

    async def asyncSetUp(self):
        import httpx
        from app.github.client import GitHubProfile
        from app.github.repositories import Repository as GitHubRepository

        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.engine = open_database(Path(temp) / "cache.sqlite3")
        self.addCleanup(self.engine.dispose)
        self.enterContext(patch.object(app.state, "db_engine", self.engine, create=True))
        self.enterContext(patch("app.github.issues.current_session", return_value=("connected", "mock")))
        self.profile = self.enterContext(patch("app.github.sync.verified_profile"))
        self.profile.return_value = GitHubProfile(id=1, login="demo", avatar_url="", html_url="")
        self.repos = self.enterContext(patch("app.github.sync.accessible_repositories"))
        self.repos.return_value = [GitHubRepository(id=42, name="test", full_name="demo/test",
                                                   private=True, archived=False, has_issues=True,
                                                   html_url="https://github.com/demo/test")]
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        label = dict(id=5, name="bug", color="ffffff")
        common = dict(html_url="https://github.com/demo/test/issues/1", body=None, user=None,
                      created_at="2026-12-17T11:52:12Z", updated_at="2026-12-17T11:53:02Z")
        issue = dict(**common, id=7076931411, number=1, title="fix a problem",
                     state="open", labels=[label], comments=1)
        comment = dict(**common, id=9, issue_url="https://api.github.com/repos/demo/test/issues/1")
        self.pages = {"labels": [label], "issues": [issue, {"pull_request": {}}],
                      "issues/comments": [comment, dict(comment, id=10, issue_url="issues/2")]}

        async def get(token, path, **params):
            if path.endswith("/issues"):
                self.assertEqual(params["state"], "all")
            return httpx.Response(200, json=self.pages[path.removeprefix("repos/demo/test/")])
        self.get = self.enterContext(patch("app.github.client.github_get", side_effect=get))

    async def sync(self):
        result = await self.client.post(self.url)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def test_repeat_sync_and_removals(self):
        await self.sync()
        result = await self.sync()
        for field in ("issues", "labels", "comments"):
            self.assertEqual(result[field], 1)
        with transaction(self.engine) as db:
            self.assertEqual(db.scalars(select(IssueLabel)).one().label_id, 5)
            self.assertEqual(db.scalars(select(Comment)).one().issue_id, 7076931411)
        self.pages["issues"][0].update(comments=0, labels=[], state="closed", title="fixed")
        self.pages["labels"] = []
        await self.sync()
        with transaction(self.engine) as db:
            self.assertEqual(db.scalars(select(Issue)).one().title, "fixed")
            for model in (IssueLabel, Label, Comment):
                self.assertIsNone(db.scalar(select(model)))

    async def test_account_isolation(self):
        await self.sync()
        self.profile.return_value.id = 2
        await self.sync()
        self.pages["issues"] = []
        await self.sync()
        with transaction(self.engine) as db:
            self.assertEqual(db.scalars(select(Issue)).one().account_id, 1)
            self.assertEqual(db.scalars(select(Comment)).one().account_id, 1)

    async def test_failures_keep_prior_snapshot(self):
        await self.sync()
        with transaction(self.engine) as db:
            previous = db.scalar(select(Repository.last_synced_at))
        self.pages["issues"][0].update(title="uncommitted")
        self.pages["issues/comments"] = []
        self.assertEqual((await self.client.post(self.url)).status_code, 409)
        self.pages["issues"][0].update(comments=0, state="invalid")
        self.assertEqual((await self.client.post(self.url)).status_code, 500)
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Repository.last_synced_at)), previous)
            self.assertEqual(db.scalar(select(Issue.title)), "fix a problem")
            self.assertIsNotNone(db.scalar(select(IssueLabel)))

    async def test_unavailable_repository(self):
        self.repos.return_value = []
        self.assertEqual((await self.client.post(self.url)).status_code, 404)
        self.get.assert_not_awaited()

    async def test_interrupted_download_keeps_saved_comments(self):
        from fastapi import HTTPException

        await self.sync()
        original = self.get.side_effect

        async def interrupted(token, path, **params):
            if path.endswith("/issues/comments"):
                raise HTTPException(504, "GitHub timeout")
            return await original(token, path, **params)

        self.get.side_effect = interrupted
        self.pages["issues"][0]["title"] = "not committed"
        self.assertEqual((await self.client.post(self.url)).status_code, 504)
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.title)), "fix a problem")
            self.assertEqual(db.scalar(select(Comment.id)), 9)
        self.get.side_effect = original
        await self.sync()

    async def test_repeated_issue_aborts_sync(self):
        await self.sync()
        self.pages["issues"].append(self.pages["issues"][0])
        response = await self.client.post(self.url)
        self.assertEqual(response.status_code, 409)
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.title)), "fix a problem")

    async def test_offline_cache(self):
        await self.sync()
        self.get.reset_mock()
        root = "/cache/repositories"
        with patch("app.auth.credentials.load", return_value={"access_token": "secret", "account_id": 1}):
            result = await self.client.get(root)
            self.assertEqual(result.json()["repositories"][0]["id"], 42)
            self.assertEqual(result.headers["cache-control"], "no-store")
            self.assertNotIn("secret", result.text)
            result = await self.client.get(root + "/42/issues")
            issue = result.json()["issues"][0]
            self.assertEqual(issue["labels"][0]["name"], "bug")
            self.assertIsNone(issue["body"])
            self.assertEqual((await self.client.get(root + "/42/issues?state=closed")).json()["total_count"], 0)
            self.assertEqual((await self.client.get(root + "/42/labels")).json()["total_count"], 1)
            result = await self.client.get(root + "/42/issues/1/comments")
            self.assertEqual(result.json()["comments"][0]["id"], 9)
            self.assertEqual((await self.client.get(root + "/42/issues/2/comments")).status_code, 404)
        self.get.assert_not_awaited()

    async def test_cache_access_control(self):
        await self.sync()
        for record, code in [(None, 401), ({"expires_at": 0, "account_id": 1}, 401),
                             ({"access_token": "mock"}, 409), ({"account_id": 2}, 404)]:
            with patch("app.auth.credentials.load", return_value=record):
                result = await self.client.get("/cache/repositories/42/issues")
                self.assertEqual(result.status_code, code)
                self.assertNotIn("fix a problem", result.text)


class OpenAIAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, status, body):
        import httpx
        from pydantic import BaseModel, SecretStr
        from app.ai.openai_provider import classify

        class Example(BaseModel, extra="forbid"):
            category: str

        def handle(request):
            import json
            data = json.loads(request.content)
            self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
            self.assertFalse(data["store"])
            self.assertTrue(data["text"]["format"]["strict"])
            self.assertNotIn("untrusted issue title", data["instructions"])
            self.assertEqual(request.headers["authorization"], "Bearer fake-key")
            return httpx.Response(status, json=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("app.ai.openai_provider.httpx.AsyncClient", return_value=client):
            return await classify(key=SecretStr("fake-key"), model="test-model",
                                  instructions="Classify", issue={"title": "untrusted issue title"},
                                  schema=Example)

    async def test_structured_result(self):
        content = [{"type": "output_text", "text": '{"category":"example"}'}]
        result = await self.request(200, {"status": "completed", "output": [
            {"type": "reasoning"}, {"type": "message", "content": content}]})
        self.assertEqual(result.category, "example")

    async def test_reject_invalid_outputs(self):
        from app.ai.openai_provider import ProviderError
        for part in ({"type": "refusal"}, {"type": "output_text", "text": '{"category":42}'}):
            with self.assertRaises(ProviderError):
                await self.request(200, {"status": "completed", "output": [
                    {"type": "message", "content": [part]}]})
        with self.assertRaises(ProviderError) as error:
            await self.request(401, {"error": "fake-key"})
        self.assertNotIn("fake-key", str(error.exception))

    async def test_openai_limits(self):
        from app.ai.openai_provider import ProviderLimitError
        for field, code, expected in [
            ("code", "insufficient_quota", "quota"),
            ("code", "credit_balance_exhausted", "credits"),
            ("type", "rate_limit_error", "Wait"),
            ("code", "rate_limit_exceeded", "Wait"),
            ("code", None, "without a recognized"),
        ]:
            with self.assertRaises(ProviderLimitError) as error:
                await self.request(429, {"error": {field: code, "message": "fake-key"}})
            self.assertIn(expected, str(error.exception))
            self.assertNotIn("fake-key", str(error.exception))

    def test_account_specific_keys(self):
        from app.ai.openai_provider import load_key, save_key, ProviderError
        from pydantic import SecretStr
        store = {}
        vault = self.enterContext(patch("app.ai.openai_provider.backend")).return_value
        vault.get_password.side_effect = lambda s, u: store.get((s, u))
        vault.set_password.side_effect = lambda s, u, v: store.update({(s, u): v})
        save_key(1, SecretStr("fake-key"))
        self.assertEqual(load_key(1).get_secret_value(), "fake-key")
        with self.assertRaises(ProviderError):
            load_key(2)

class ClassificationContractTests(unittest.TestCase):
    def test_all_reference_cases(self):
        import json
        from app.ai.classification import Classification
        folder = Path(__file__).resolve().parents[1] / "research"
        samples = json.loads((folder / "sample_issues.json").read_text(encoding="utf-8"))
        cases = json.loads((folder / "classification_cases.json").read_text(encoding="utf-8"))
        ids = [s["issue_number"] for s in samples]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertCountEqual(ids, [c["issue_number"] for c in cases])
        for case in cases:
            with self.subTest(number=case["issue_number"]):
                bounds = case["expected_confidence"]
                self.assertTrue(0 <= bounds["min"] <= bounds["max"] <= 1)
                fields = {k: case["expected_" + k] for k in Classification.model_fields}
                fields["confidence"] = bounds["min"]
                Classification.model_validate(fields, strict=True)

    def test_classification_validation(self):
        from app.ai.classification import Classification
        from pydantic import ValidationError
        result = dict(category="unknown", priority="unknown", severity="unknown",
                      labels=[], confidence=0.2, reason="Missing context")
        for change in ({"category": "other"}, {"confidence": 1.1}, {"reason": " "},
                       {"labels": [" "]}, {"action": "close"}):
            with self.assertRaises(ValidationError):
                Classification.model_validate(result | change, strict=True)


class ClassificationEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmed_issue_only(self):
        import httpx
        from pydantic import SecretStr
        from app.ai import openai_provider
        from app.ai.classification import Classification

        temp = self.enterContext(tempfile.TemporaryDirectory())
        engine = open_database(Path(temp) / "test.sqlite3")
        self.addCleanup(engine.dispose)
        self.enterContext(patch.object(app.state, "db_engine", engine, create=True))
        self.enterContext(patch("app.auth.credentials.load", return_value={"account_id": 1}))
        with transaction(engine) as db:
            db.add(Account(id=1, login="private"))
            db.flush()
            db.add(Repository(account_id=1, id=42, full_name="demo/test", html_url="",
                              private=True, archived=False, has_issues=True))
            db.flush()
            now = datetime.fromisoformat("2026-12-17T11:52:12Z")
            db.add(Issue(account_id=1, repository_id=42, id=3, number=1, title="fix a problem",
                         html_url="", state="open", comment_count=1, created_at=now, updated_at=now))
            db.flush()
            db.add(Comment(account_id=1, repository_id=42, id=4, issue_id=3, html_url="",
                           body="more details", created_at=now, updated_at=now))
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        url = "/ai/repositories/42/issues/1/classify"
        call = self.enterContext(patch.object(openai_provider, "classify"))
        key = self.enterContext(patch.object(openai_provider, "load_key"))
        body = {"model": "example", "confirm_send_to_openai": False}
        self.assertEqual((await client.post(url, json=body)).status_code, 422)
        for value in (1, 1.0, "true", None):
            rejected = await client.post(url, json=body | {"confirm_send_to_openai": value})
            self.assertEqual(rejected.status_code, 422)
        key.assert_not_called()
        body["confirm_send_to_openai"] = True
        key.side_effect = openai_provider.ProviderError("missing")
        self.assertEqual((await client.post(url, json=body)).status_code, 409)
        call.assert_not_awaited()
        key.side_effect = None
        key.return_value = SecretStr("not-real")
        call.return_value = Classification(category="unknown", priority="unknown", severity="unknown",
                                           labels=[], confidence=0.1, reason="Insufficient detail")
        result = await client.post(url, json=body)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(call.await_args.kwargs["issue"], {
            "title": "fix a problem", "body": None, "comments": ["more details"]})
        self.assertNotIn("not-real", result.text)
        call.side_effect = openai_provider.ProviderLimitError("Limit reached")
        limited = await client.post(url + "?force=true", json=body)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["detail"], "Limit reached")

        from app.ai import gemini_provider
        gemini = self.enterContext(patch.object(gemini_provider, "classify"))
        gemini.return_value = call.return_value
        load = self.enterContext(patch.object(gemini_provider, "load_key"))
        request = {"provider": "gemini", "model": "gemini-test"}
        for invalid in (request, request | {"confirm_send_to_openai": True},
                        request | {"confirm_send_to_gemini": False},
                        request | {"confirm_send_to_gemini": True, "model": "gemini-../test"}):
            self.assertEqual((await client.post(url, json=invalid)).status_code, 422)
        load.assert_not_called()
        request["confirm_send_to_gemini"] = True
        load.side_effect = gemini_provider.ProviderError("missing")
        self.assertEqual((await client.post(url, json=request)).status_code, 409)
        load.side_effect = None
        result = await client.post(url, json=request)
        self.assertEqual(result.status_code, 200, result.text)
        load.assert_called_with(1)
        self.assertEqual(gemini.await_args.kwargs["issue"], call.await_args.kwargs["issue"])
        self.assertEqual(call.await_count, 2)

class SettingsTests(unittest.TestCase):
    def test_settings_sources(self):
        import os
        from pydantic import ValidationError
        from app.config import Settings

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            env_file = Path(folder) / ".env"

            class TestSettings(Settings):
                model_config = Settings.model_config.copy()

            TestSettings.model_config["env_file"] = env_file
            with self.assertRaises(ValidationError) as error:
                TestSettings.model_validate({})
            self.assertEqual(error.exception.errors()[0]["loc"], ("github_client_id",))
            env_file.write_text("GITHUB_CLIENT_ID=file-id", encoding="utf-8")
            self.assertEqual(TestSettings.model_validate({}).github_client_id, "file-id")
            os.environ["GITHUB_CLIENT_ID"] = "env-id"
            self.assertEqual(TestSettings.model_validate({}).github_client_id, "env-id")
