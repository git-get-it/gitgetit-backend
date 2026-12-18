import unittest
from unittest.mock import patch
import httpx
from app.main import app
from app.api.workspace import Advice
from app.api.automation import due
from tests.cache_fixture import cached_issue


class WorkspaceTests(unittest.IsolatedAsyncioTestCase):
    base = "/workspace/repositories/42"

    async def asyncSetUp(self):
        self.engine = cached_issue(self,{"title":"=Login","body":"Crash","comments":["details"]})
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),base_url="http://localhost"))

    async def post(self,path,body):
        r = await self.client.post(self.base+path,json=body)
        self.assertEqual(r.status_code,200,r.text)
        return r.json()

    async def test_reports(self):
        self.assertEqual((await self.post("/filter",{"text":"Crash"}))["total"],1)
        self.assertEqual((await self.post("/analytics",{}))["states"],{"open":1})
        self.assertEqual(len(await self.post("/export/json",{})),1)
        csv = await self.client.post(self.base+"/export/csv",json={})
        self.assertIn("'=Login",csv.text)
        self.assertEqual((await self.post("/bulk-preview",{"filters":{},"action":"close"}))["selection"]["issue_numbers"],[1])
        self.assertEqual(await self.post("/duplicate-groups",{}),[])
        self.assertEqual(await self.post("/issues/1/resolved",{}),[])

    async def test_views(self):
        url = self.base+"/views"
        self.assertEqual((await self.client.put(url+"/mine",json={"author":"me"})).status_code,200)
        self.assertEqual((await self.client.get(url)).json()["mine"]["author"],"me")
        self.assertEqual((await self.client.delete(url+"/mine")).status_code,200)
        self.assertEqual((await self.client.get(url)).json(),{})

    async def test_schedule(self):
        self.assertFalse(due(self.engine,1))
        url = self.base+"/automation"
        self.assertEqual((await self.client.put(url,json={"enabled":True})).status_code,200)
        self.assertEqual(len(due(self.engine,1)),1)
        self.assertFalse(due(self.engine,2))
        self.assertEqual((await self.client.put(url,json={})).status_code,200)
        self.assertFalse(due(self.engine,1))

    async def test_advice(self):
        advice = Advice(summary="Summary",draft_reply="Details?",missing_information=["steps"],
                        suggested_assignee="invented",rationale="none")
        with patch("app.ai.ollama_provider.generate",return_value=advice):
            data = await self.post("/issues/1/advice",{"provider":"ollama","model":"local"})
            self.assertIsNone(data["suggested_assignee"])

    async def test_command(self):
        r = await self.client.post("/ai/repositories/42/commands/action-preview",json={"command":"assign #1 to demo"})
        self.assertEqual(r.json()["selection"]["assignees"],["demo"])

    async def test_incremental_refresh(self):
        from datetime import UTC, datetime, timedelta
        from app.api.automation import incremental
        from app.github.issues import Issue, Label
        from app.database.models import Comment, IssueLabel
        from app.database.session import transaction
        from sqlalchemy import select

        now = datetime.now(UTC)
        issue = Issue(id=3, number=1, title="Fixed", state="closed", comments=0,
                      labels=["BUG"], html_url="", user=None, created_at=now,
                      updated_at=now, closed_at=now)
        label = Label(id=20, name="bug", color="ff0000")
        with patch("app.api.automation.collect", side_effect=[[issue], [label]]) as fetch:
            await incremental(self.engine, 1, 42, ("fake", "repos/demo/test"), now)
            self.assertEqual(fetch.call_args_list[0].kwargs["since"],
                             (now - timedelta(minutes=2)).isoformat())
        self.assertEqual((await self.post("/analytics", {}))["states"], {"closed": 1})
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(Comment)))
            self.assertEqual(db.scalar(select(IssueLabel.label_id)), 20)

    async def test_saved_classification_filters(self):
        from app.api.classification import fingerprint
        from app.database.models import SavedClassification
        from app.database.session import transaction
        from datetime import UTC, datetime
        import json

        data = {"title":"=Login","body":"Crash","comments":["details"]}
        result = dict(category="bug", priority="high", severity="major", labels=[],
                      confidence=0.9, reason="Crash")
        with transaction(self.engine) as db:
            db.add(SavedClassification(account_id=1, repository_id=42, issue_id=3,
                    provider="ollama", model="local", classified_at=datetime.now(UTC),
                    input_hash=fingerprint(data), result_json=json.dumps(result)))
        rule = {"name":"bug-reply","filters":{"classification_provider":"ollama",
                "classification_model":"local","min_confidence":0.9, "category":"bug"},
                "action":"comment","body":"Thanks for the report"}
        self.assertEqual(len(await self.post("/automation/preview", {"rules":[rule]})), 1)
        for key, value in [("classification_model","other"), ("min_confidence",0.95),
                           ("classification_provider","other")]:
            body = {**rule,"filters":{**rule["filters"],key:value}}
            self.assertEqual(await self.post("/automation/preview", {"rules":[body]}), [])

    async def test_advice_cloud_providers(self):
        from pydantic import SecretStr
        from app.api.workspace import Advice

        reply = Advice(summary="Bug", draft_reply="Share logs", missing_information=["logs"],
                       suggested_assignee="unknown", rationale="Need logs")
        providers = [
            ("openai", "gpt-4o-mini", "confirm_send_to_openai", "app.ai.openai_provider"),
            ("gemini", "gemini-3.5-flash-lite", "confirm_send_to_gemini", "app.ai.gemini_provider"),
            ("claude", "claude-haiku-5-5", "confirm_send_to_claude", "app.ai.claude_provider"),
            ("openrouter", "openrouter/free", "confirm_send_to_openrouter", "app.ai.openrouter_provider"),
        ]
        for provider, model, consent, module in providers:
            with self.subTest(provider=provider):
                res = await self.client.post(self.base + "/issues/1/advice", json={"provider": provider, "model": model})
                self.assertEqual(res.status_code, 422)
                with patch(f"{module}.load_key", return_value=SecretStr("fake")), patch(
                    f"{module}.classify", return_value=reply
                ) as call:
                    data = await self.post("/issues/1/advice", {"provider": provider, "model": model, consent: True})
                self.assertEqual(data["summary"], "Bug")
                self.assertIsNone(data["suggested_assignee"])
                self.assertEqual(call.await_args.kwargs["schema"], Advice)
