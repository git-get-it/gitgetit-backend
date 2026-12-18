from datetime import datetime, UTC
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import update, delete, select

from app.database.models import Issue, SavedClassification
from app.database.session import transaction
from app.main import app
from tests.cache_fixture import cached_issue, seed


class OrganizeTests(unittest.IsolatedAsyncioTestCase):
    work = "/workspace/repositories/42"
    jobs = "/ai/repositories/42/triage/jobs"

    async def asyncSetUp(self):
        self.engine = cached_issue(self, {"title":"Login crash on Windows", "body":None, "comments":[]})
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        now = datetime.now(UTC)
        with transaction(self.engine) as db:
            for number,title in enumerate(["Login crash on startup","Sign-in page freezes","Cache invalidation"],2):
                db.add(Issue(account_id=1,repository_id=42,id=number+3,number=number,title=title,
                             state="open",html_url="",comment_count=0,created_at=now,updated_at=now))

    async def test_cached_topics_across_restart_and_sync(self):
        url = self.work+"/topics"
        self.assertEqual((await self.client.get(url)).json()["status"], "new")
        saved = (await self.client.post(url)).json()
        self.assertEqual(saved["groups"][0], {"name":"Login","numbers":[3,2,1]})
        self.engine.dispose()
        with patch("app.ai.topics.group",side_effect=AssertionError("must not regroup on startup")):
            restored = (await self.client.get(url)).json()
            self.assertEqual(restored["groups"],saved["groups"])
            self.assertEqual(restored["status"],"cached")
        with transaction(self.engine) as db:
            db.execute(update(Issue).where(Issue.number==1).values(title="Clear cache on restart"))
            db.execute(delete(Issue).where(Issue.number==3))
        self.assertEqual((await self.client.get(url)).json()["status"],"stale")
        self.assertEqual((await self.client.post(url)).json()["groups"][0],{"name":"Caching","numbers":[4,1]})

    async def test_account_and_repo_isolation(self):
        url = self.work+"/topics"
        await self.client.post(url)
        row = {"title":"Other data","body":None,"comments":[]}
        seed(self.engine,row,account_id=2)
        seed(self.engine,row,repository_id=44)
        self.assertEqual((await self.client.get(url.replace("42","44"))).json()["status"],"new")
        with patch("app.auth.credentials.load",return_value={"account_id":2}):
            self.assertEqual((await self.client.get(url)).json()["status"],"new")

    async def test_single_local_and_duplicate(self):
        with patch("app.ai.ollama_provider.client",side_effect=AssertionError("offline only")):
            r=await self.client.post(self.work+"/issues/1/quick-triage")
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()["classification"]["category"],"bug")
            self.assertEqual(r.json()["candidates"][0]["issue_number"],2)
            r=await self.client.post("/ai/repositories/42/issues/4/duplicates",json={"provider":"local","model":"tfidf-v1"})
            self.assertEqual(r.json()["candidates"],[])

    async def test_local_batch_reuses_and_invalidates(self):
        async def run():
            reply=await self.client.post(self.work+"/quick-triage")
            self.assertEqual(reply.status_code,202,reply.text)
            url=self.jobs+"/"+reply.json()["job_id"]
            status=(await self.client.get(url)).json()
            self.assertEqual(status["status"],"completed",status)
            self.assertEqual(len((await self.client.get(url+"/results")).json()),4)
            return status["cached"]
        self.assertEqual(await run(),0)
        self.assertEqual(await run(),4)
        with transaction(self.engine) as db:
            db.execute(update(Issue).where(Issue.number==1).values(title="Feature request for login"))
        self.assertEqual(await run(),3)
        with transaction(self.engine) as db:
            self.assertEqual(len(list(db.scalars(select(SavedClassification)))),4)
