"""Exercise the desktop worker with temporary SQLite and no live provider."""
import asyncio
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update

from app.ai.classification import Classification
from app.ai.ollama_provider import LocalServerError
from app.ai.provider import ProviderError, ProviderLimitError
from app.database import v001, v002, v003
from app.database.models import Issue, SavedClassification, TriageJob
from app.database.session import open_database, transaction
from app.main import app
from tests.cache_fixture import seed


class TriageMigrationTests(unittest.TestCase):
    def test_existing_jobs_keep_ollama_provider(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(temp) / "v3.sqlite3"
        with patch("app.database.session.MIGRATIONS", (v001.STATEMENTS, v002.STATEMENTS, v003.STATEMENTS)):
            engine = open_database(path)
            try:
                seed(engine, {"title": "Existing", "body": None, "comments": []})
                with engine.begin() as db:
                    db.exec_driver_sql("""INSERT INTO triage_jobs
                        (id, account_id, repository_id, model, issue_state, force, status, created_at)
                        VALUES ('old', 1, 42, 'demo', 'open', 0, 'completed', CURRENT_TIMESTAMP)""")
            finally:
                engine.dispose()
        upgraded = open_database(path)
        self.addCleanup(upgraded.dispose)
        with transaction(upgraded) as db:
            self.assertEqual(db.scalar(select(TriageJob.provider)), "ollama")
            self.assertEqual(db.scalar(select(TriageJob.model)), "demo")

    def test_upgrade_preserves_predictions(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(temp) / "v2.sqlite3"
        with patch("app.database.session.MIGRATIONS", (v001.STATEMENTS, v002.STATEMENTS)):
            engine = open_database(path)
            try:
                seed(engine, {"title": "Original", "body": None, "comments": []})
                with transaction(engine) as db:
                    db.add(SavedClassification(account_id=1, repository_id=42, issue_id=3,
                           provider="ollama", model="demo", input_hash="original",
                           classified_at=datetime.now(UTC), result_json="{}"))
            finally:
                engine.dispose()
        upgraded = open_database(path)
        self.addCleanup(upgraded.dispose)
        with transaction(upgraded) as db:
            self.assertEqual(db.scalar(select(SavedClassification.input_hash)), "original")
            self.assertIsNone(db.scalar(select(TriageJob)))
            self.assertEqual(db.connection().exec_driver_sql("PRAGMA foreign_key_check").all(), [])


class TriageTests(unittest.IsolatedAsyncioTestCase):
    base = "/ai/repositories/42/triage/jobs"
    body = {"provider": "ollama", "model": "demo:latest"}
    sample = {"title": "First", "body": None, "comments": ["details"]}

    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("app.database.session.default_path",
                                return_value=Path(directory) / "test.sqlite3"))
        self.session = self.enterContext(patch("app.auth.credentials.load",
                                               return_value={"account_id": 1}))
        self.call = self.enterContext(patch("app.ai.ollama_provider.classify"))
        self.answer = Classification(category="bug", severity="major", priority="high",
                                     labels=["bug"], reason="Crash", confidence=0.87)
        self.call.return_value = self.answer
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        self.life = app.router.lifespan_context(app)
        await self.life.__aenter__()
        self.addAsyncCleanup(self.stop)
        engine = app.state.db_engine
        seed(engine, self.sample)
        now = datetime.now(UTC)
        with transaction(engine) as db:
            for number, state in [(2, "open"), (3, "closed")]:
                db.add(Issue(account_id=1, repository_id=42, id=number+3, number=number,
                             title=str(number), html_url="", state=state, comment_count=0,
                             created_at=now, updated_at=now))

    async def stop(self):
        if self.life is not None:
            await asyncio.wait_for(self.life.__aexit__(None, None, None), 5)
            self.life = None

    async def start(self, options=""):
        response = await self.api.post(self.base + options, json=self.body)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["status"], "queued")
        return self.base + "/" + response.json()["job_id"]

    async def finish(self, url):
        await asyncio.wait_for(app.state.triage.waiting.join(), 10)
        result = await self.api.get(url)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    async def block(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(*args):
            started.set()
            await release.wait()
            return self.answer

        self.call.side_effect = slow
        url = await self.start()
        await asyncio.wait_for(started.wait(), 5)
        return url, release

    async def test_schedule_recovery_and_manual_sync_cache(self):
        from datetime import timedelta
        from types import SimpleNamespace
        from app.api.automation import manual_triage, tick

        url = "/workspace/repositories/42/automation"
        saved = await self.api.put(url, json={"enabled": True, "classify": self.body, "state": "closed"})
        self.assertEqual(saved.status_code, 200, saved.text)
        repo = SimpleNamespace(id=42, full_name="demo/test", has_issues=True)
        with (patch("app.api.automation.current_session", return_value=("connected", "fake")),
              patch("app.api.automation.verified_profile", return_value=SimpleNamespace(id=1)),
              patch("app.api.automation.accessible_repositories", return_value=[repo]),
              patch("app.api.automation.full_sync", side_effect=[TimeoutError(), None]) as sync):
            await tick(app)
            failed = (await self.api.get(url)).json()
            self.assertIsNotNone(failed["error"])
            self.assertIsNone(failed["job_id"])
            self.call.assert_not_called()
            await tick(app)
            sync.assert_awaited_once()
            with patch("app.api.automation.datetime") as clock:
                clock.now.return_value = datetime.now(UTC) + timedelta(minutes=16)
                await tick(app)
            self.assertEqual(sync.await_count, 2)

        recovered = (await self.api.get(url)).json()
        self.assertIsNone(recovered["error"])
        result = await self.finish(self.base + "/" + recovered["job_id"])
        self.assertEqual(result["classified"], 1)
        self.assertEqual(self.call.await_args.args[1]["title"], "3")
        reports = await self.api.get(self.base + "/" + recovered["job_id"] + "/results")
        self.assertEqual(reports.json()[0]["duplicate_status"], "checked")
        self.assertEqual(reports.json()[0]["issue_number"], 3)
        await manual_triage(app, 1, 42)
        repeat = (await self.api.get(url)).json()
        self.assertNotEqual(repeat["job_id"], recovered["job_id"])
        cached = await self.finish(self.base + "/" + repeat["job_id"])
        self.assertEqual(cached["cached"], 1)
        self.call.assert_awaited_once()
        await self.api.put(url, json={})
        await manual_triage(app, 1, 42)
        self.assertIsNone((await self.api.get(url)).json()["job_id"])
        self.assertTrue(app.state.triage.waiting.empty())

    async def test_combined_triage(self):
        url = "/ai/repositories/42/issues/2"
        first = await self.api.post(url + "/triage", json=self.body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["is_potential_duplicate"])
        title = "Crash uploading PDF attachments"
        with transaction(app.state.db_engine) as db:
            db.execute(update(Issue).where(Issue.number.in_([2, 3])).values(title=title))
        legacy = await self.api.post(url + "/classify", json=self.body)
        self.assertEqual(legacy.json(), self.answer.model_dump())
        self.assertEqual(legacy.headers["X-Duplicate-Count"], "1")
        report = await self.api.post(url + "/triage", json=self.body)
        self.assertEqual(report.headers["X-Classification-Cache"], "HIT")
        self.assertTrue(report.json()["is_potential_duplicate"])
        self.assertEqual(report.json()["candidates"][0]["issue_number"], 3)
        job = await self.start()
        await self.finish(job)
        response = await self.api.get(job + "/results")
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()
        self.assertEqual([i["issue_number"] for i in items], [1, 2])
        self.assertEqual(items[1], report.json())
        with transaction(app.state.db_engine) as db:
            db.execute(update(Issue).where(Issue.number == 3).values(title="Timezone settings"))
        fresh = await self.api.post(url + "/triage", json=self.body)
        self.assertEqual(fresh.headers["X-Classification-Cache"], "HIT")
        self.assertEqual(fresh.json()["candidates"], [])
        with patch("app.api.search.build", side_effect=HTTPException(503)):
            failed = await self.api.post(url + "/triage", json=self.body)
        self.assertEqual(failed.json()["duplicate_status"], "unavailable")
        self.assertIsNone(failed.json()["is_potential_duplicate"])

    async def test_batch_cache_and_state(self):
        first = await self.finish(await self.start())
        self.assertEqual(first["status"], "completed", first)
        self.assertEqual(first["classified"], 2)
        self.assertEqual(self.call.await_args_list[0].args[1]["comments"], ["details"])
        second = await self.finish(await self.start("?state=all"))
        self.assertEqual((second["cached"], second["classified"]), (2, 1))
        self.assertEqual(self.call.await_count, 3)
        with transaction(app.state.db_engine) as db:
            db.execute(update(Issue).where(Issue.number == 1).values(title="Edited"))
        third = await self.finish(await self.start())
        self.assertEqual((third["cached"], third["classified"]), (1, 1))
        fresh = await self.finish(await self.start("?state=closed&force=true"))
        self.assertEqual(fresh["classified"], 1)
        self.assertEqual(self.call.await_count, 5)
        self.assertEqual(len((await self.api.get(self.base)).json()), 4)
        with transaction(app.state.db_engine) as db:
            self.assertEqual(len(db.scalars(select(SavedClassification)).all()), 3)

    async def test_failure_and_retry(self):
        self.call.side_effect = [ProviderError("sensitive text"), self.answer, self.answer]
        url = await self.start()
        job = await self.finish(url)
        self.assertEqual(job["status"], "completed_with_errors", job)
        self.assertEqual((job["failed"], job["classified"]), (1, 1))
        self.assertEqual(job["failures"][0]["issue_number"], 1)
        self.assertNotIn("sensitive text", str(job))
        retry = await self.api.post(url + "/retry")
        self.assertEqual(retry.status_code, 202, retry.text)
        self.assertEqual(retry.json()["retry_of"], job["job_id"])
        child = self.base + "/" + retry.json()["job_id"]
        result = await self.finish(child)
        self.assertEqual((result["total"], result["classified"]), (1, 1))
        self.assertEqual(self.call.await_args.args[1]["title"], "First")
        self.assertEqual((await self.api.post(child + "/retry")).status_code, 409)

    async def test_cancel_and_duplicate_start(self):
        url, release = await self.block()
        self.assertEqual((await self.api.get(url)).json()["status"], "running")
        self.assertEqual((await self.api.post(self.base, json=self.body)).status_code, 409)
        self.assertEqual((await self.api.post(url + "/cancel")).json()["status"], "cancelling")
        release.set()
        job = await self.finish(url)
        self.assertEqual((job["status"], job["classified"], job["pending"]), ("cancelled", 1, 1))
        self.assertEqual((await self.api.post(url + "/cancel")).status_code, 409)
        self.call.assert_awaited_once()

    async def test_account_boundary_and_session_change(self):
        seed(app.state.db_engine, self.sample, account_id=2)
        url, release = await self.block()
        self.session.return_value = {"account_id": 2}
        self.assertEqual((await self.api.get(self.base)).json(), [])
        self.assertEqual((await self.api.get(url)).status_code, 404)
        for action in ("/retry", "/cancel"):
            self.assertEqual((await self.api.post(url + action)).status_code, 404)
        release.set()
        await asyncio.wait_for(app.state.triage.waiting.join(), 5)
        self.session.return_value = {"account_id": 1}
        self.assertEqual((await self.api.get(url)).json()["status"], "failed")
        self.call.assert_awaited_once()

    async def test_shutdown_and_retry(self):
        url, _ = await self.block()
        await self.stop()
        self.life = app.router.lifespan_context(app)
        await self.life.__aenter__()
        self.assertEqual((await self.api.get(url)).json()["status"], "interrupted")
        self.call.side_effect = None
        response = await self.api.post(url + "/retry")
        job = await self.finish(self.base + "/" + response.json()["job_id"])
        self.assertEqual(job["classified"], 2)

    async def test_offline_and_invalid_requests(self):
        self.assertEqual((await self.api.post(self.base, json={})).status_code, 422)
        self.assertEqual((await self.api.post(self.base.replace("42", "99"), json=self.body)).status_code, 404)
        self.call.side_effect = LocalServerError("private")
        job = await self.finish(await self.start())
        self.assertEqual((job["status"], job["pending"]), ("failed", 2))
        self.assertNotIn("private", str(job))
        self.call.assert_awaited_once()

    async def test_queued_cancel(self):
        seed(app.state.db_engine, self.sample, repository_id=43)
        _, release = await self.block()
        other = self.base.replace("42", "43")
        job = (await self.api.post(other, json=self.body)).json()
        url = other + "/" + job["job_id"]
        self.assertEqual((await self.api.post(url + "/cancel")).json()["status"], "cancelled")
        release.set()
        self.assertEqual((await self.finish(url))["pending"], 1)
        self.assertEqual(self.call.await_count, 2)


    async def test_mid_job_edit_is_not_saved(self):
        url, release = await self.block()
        with transaction(app.state.db_engine) as db:
            db.execute(update(Issue).where(Issue.number == 1).values(body="New description"))
        release.set()
        job = await self.finish(url)
        self.assertEqual((job["failed"], job["classified"]), (1, 1))
        self.assertEqual(job["failures"][0]["issue_number"], 1)
        with transaction(app.state.db_engine) as db:
            self.assertEqual(db.scalars(select(SavedClassification.issue_id)).all(), [5])

    async def test_batch_reuses_single_issue_result(self):
        url = "/ai/repositories/42/issues/1/classify"
        response = await self.api.post(url, json=self.body)
        self.assertEqual(response.headers["X-Classification-Cache"], "MISS")
        job = await self.finish(await self.start())
        self.assertEqual((job["cached"], job["classified"]), (1, 1))
        response = await self.api.post(url.replace("/1/", "/2/"), json=self.body)
        self.assertEqual(response.headers["X-Classification-Cache"], "HIT")
        self.assertEqual(self.call.await_count, 2)

    async def test_explicit_batch_consent(self):
        with patch("app.ai.openai_provider.load_key") as load:
            for body in (
                {"model": "demo", "confirm_send_to_openai": True},
                {"provider": "other", "model": "demo"},
                {"provider": "openai", "model": "demo"},
                self.body | {"confirm_send_to_openai": True},
                *({"provider": "openai", "model": "demo", "confirm_send_to_openai": value}
                  for value in (False, 1, "true", None)),
            ):
                response = await self.api.post(self.base, json=body)
                self.assertEqual(response.status_code, 422, response.text)
            self.assertEqual((await self.api.get(self.base)).json(), [])
            load.assert_not_called()
            self.call.assert_not_awaited()

    async def test_provider_selection_and_cache_separation(self):
        local = self.body | {"model": "demo"}
        cloud = {"provider": "openai", "model": "demo", "confirm_send_to_openai": True}
        with patch("app.ai.openai_provider.load_key") as load, patch(
                "app.ai.openai_provider.classify", return_value=self.answer) as classify:
            for body, expected in [(local, 0), (cloud, 0), (cloud, 2), (local, 2),
                                   (cloud | {"model": "other"}, 0)]:
                response = await self.api.post(self.base, json=body)
                self.assertEqual(response.status_code, 202, response.text)
                job = await self.finish(self.base + "/" + response.json()["job_id"])
                self.assertEqual(job["provider"], body["provider"])
                self.assertEqual(job["model"], body["model"])
                self.assertEqual(job["cached"], expected)
                self.assertEqual(job["classified"], 2 - expected)
            self.assertEqual(classify.await_count, 4)
            self.assertEqual(self.call.await_count, 2)
            self.assertEqual(load.call_count, 4)
            load.assert_called_with(1)
            self.assertEqual(classify.await_args_list[0].kwargs["issue"], self.sample)
            history = (await self.api.get(self.base)).json()
            self.assertEqual({job["provider"] for job in history}, {"openai", "ollama"})
            saved = (await self.api.get("/ai/repositories/42/issues/1/classifications")).json()
            self.assertEqual({(row["provider"], row["model"]) for row in saved},
                             {("openai", "demo"), ("ollama", "demo"), ("openai", "other")})

    async def test_cloud_limit_and_retry_consent(self):
        body = {"provider": "openai", "model": "demo", "confirm_send_to_openai": True}
        with patch("app.ai.openai_provider.load_key"), patch(
                "app.ai.openai_provider.classify",
                side_effect=[self.answer, ProviderLimitError("private text"), self.answer]) as classify:
            response = await self.api.post(self.base, json=body)
            url = self.base + "/" + response.json()["job_id"]
            first = await self.finish(url)
            self.assertEqual((first["status"], first["classified"], first["pending"]), ("failed", 1, 1))
            self.assertNotIn("private text", str(first))
            for invalid in (None, self.body, body | {"model": "different"}):
                response = await self.api.post(url + "/retry", json=invalid)
                self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(classify.await_count, 2)
            retry = await self.api.post(url + "/retry", json=body)
            self.assertEqual(retry.status_code, 202, retry.text)
            child = await self.finish(self.base + "/" + retry.json()["job_id"])
            self.assertEqual((child["provider"], child["classified"], child["total"]), ("openai", 1, 1))
            self.assertEqual(classify.await_count, 3)
            self.call.assert_not_awaited()

    async def test_other_cloud_providers_batch(self):
        providers = [
            ("gemini", "gemini-3.5-flash-lite", "confirm_send_to_gemini", "app.ai.gemini_provider", "Gemini"),
            ("claude", "claude-haiku-5-5", "confirm_send_to_claude", "app.ai.claude_provider", "Claude"),
            ("openrouter", "openrouter/free", "confirm_send_to_openrouter", "app.ai.openrouter_provider", "OpenRouter"),
        ]
        for provider, model, consent, module, label in providers:
            with self.subTest(provider=provider):
                body = {"provider": provider, "model": model, consent: True}
                with patch(f"{module}.load_key") as load, patch(
                    f"{module}.classify",
                    side_effect=[self.answer, ProviderLimitError("private text"), self.answer],
                ) as classify:
                    for bad in (
                        {"provider": provider, "model": model},
                        {"provider": provider, "model": model, consent: False},
                        {"provider": provider, "model": model, consent: 1},
                        {"provider": provider, "model": model, "confirm_send_to_openai": True},
                    ):
                        self.assertEqual((await self.api.post(self.base, json=bad)).status_code, 422)
                    load.assert_not_called()
                    classify.assert_not_awaited()

                    load.side_effect = ProviderError("missing")
                    missing = await self.finish(await self.start_with(body))
                    self.assertEqual((missing["status"], missing["pending"]), ("failed", 2))
                    self.assertIn(f"{label} credentials unavailable", missing["error"])
                    classify.assert_not_awaited()

                    load.side_effect = None
                    first_url = await self.start_with(body)
                    first = await self.finish(first_url)
                    self.assertEqual((first["status"], first["classified"], first["pending"]), ("failed", 1, 1))
                    self.assertIn(f"{label} usage limit reached", first["error"])
                    self.assertNotIn("private text", str(first))

                    for invalid in (None, self.body, body | {"model": model + "-other"}):
                        self.assertEqual((await self.api.post(first_url + "/retry", json=invalid)).status_code, 409)
                    retry = await self.api.post(first_url + "/retry", json=body)
                    self.assertEqual(retry.status_code, 202, retry.text)
                    child = await self.finish(self.base + "/" + retry.json()["job_id"])
                    self.assertEqual((child["provider"], child["classified"], child["total"]), (provider, 1, 1))

                    cached = await self.finish(await self.start_with(body))
                    self.assertEqual((cached["cached"], cached["classified"]), (2, 0))
                    self.assertEqual(classify.await_count, 3)

    async def start_with(self, body):
        response = await self.api.post(self.base, json=body)
        self.assertEqual(response.status_code, 202, response.text)
        return self.base + "/" + response.json()["job_id"]
