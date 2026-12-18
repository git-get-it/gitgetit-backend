import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from app.database.models import Issue, Label, IssueLabel
from app.database.session import transaction
from app.main import app
from tests.cache_fixture import cached_issue


class ActionTests(unittest.IsolatedAsyncioTestCase):
    url = "/github/repositories/42/actions"

    async def asyncSetUp(self):
        self.engine = cached_issue(self, {"title": "Bug", "body": None, "comments": []})
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        with transaction(self.engine) as db:
            now = db.scalars(select(Issue)).one().updated_at.isoformat()
            db.add(Label(account_id=1, repository_id=42, id=8, name="bug", color="abcdef"))
        self.issue = dict(id=3, number=1, title="Bug", state="open", comments=0, user=None,
                          labels=[], updated_at=now, created_at=now, html_url="url")
        self.enterContext(patch("app.api.actions.current_session", return_value=("connected", "fake")))
        self.enterContext(patch("app.api.actions.verified_profile", return_value=SimpleNamespace(id=1)))
        repo = SimpleNamespace(id=42, full_name="demo/test", archived=False, has_issues=True)
        self.enterContext(patch("app.api.actions.accessible_repositories", return_value=[repo]))
        self.read = self.enterContext(patch("app.api.actions.github_get", return_value=httpx.Response(200,json=self.issue)))
        self.write = self.enterContext(patch("app.api.actions.github_request"))

    async def plan(self, action="close", labels=None):
        data = {"action": action, "issue_numbers": [1], "labels": labels or []}
        response = await self.client.post(self.url+"/preview", json=data)
        self.assertEqual(response.status_code, 200, response.text)
        self.write.assert_not_called()
        return dict(data, preview_id=response.json()["preview_id"], confirm=True)

    async def test_read_only_installation(self):
        body = await self.plan()
        repo = SimpleNamespace(id=42, full_name="demo/test", archived=False, has_issues=True,
                               app_issues_permission="read")
        with patch("app.api.actions.accessible_repositories", return_value=[repo]):
            response = await self.client.post(self.url+"/confirm", json=body)
        self.assertEqual(response.status_code, 403)
        self.write.assert_not_called()

    async def test_scheduled_close_requires_review(self):
        from datetime import timedelta
        from app.api.rules import Rule, apply_rules
        with transaction(self.engine) as db:
            db.scalars(select(Issue)).one().updated_at -= timedelta(days=5)
        rule = {"name":"stale","action":"close","filters":{"state":"open","stale_days":2}}
        schedule = {"enabled":True,"rules":[rule],"confirm_automatic_writes":True}
        result = await self.client.put(self.automation,json=schedule)
        self.assertEqual(result.status_code,200,result.text)
        scope = {"account_id":1,"repository_id":42}
        with patch("app.api.rules.actions.store_plan") as store:
            await apply_rules(self.engine,scope,"demo/test",result.text,[Rule(**rule)],5)
            store.assert_not_called()
        review = (await self.client.get(self.automation+"/review")).json()
        self.assertEqual(review[0]["selection"]["issue_numbers"],[1])
        self.write.assert_not_called()

    async def test_approval(self):
        body = await self.plan()
        self.write.return_value = httpx.Response(200, json={**self.issue, "state": "closed"})
        for change, code in [({"confirm": 1},422), ({"confirm": False},422), ({"issue_numbers":[2]},409)]:
            self.assertEqual((await self.client.post(self.url+"/confirm",json={**body, **change})).status_code, code)
        self.write.assert_not_called()
        response = await self.client.post(self.url+"/confirm", json=body)
        self.assertEqual(response.json()["results"][0]["status"], "succeeded")
        self.assertEqual((await self.client.post(self.url+"/confirm", json=body)).status_code,409)
        self.write.assert_awaited_once_with("fake","repos/demo/test/issues/1","PATCH",payload={"state":"closed"})
        self.assertEqual((await self.client.get(self.url+"/history")).json(),[response.json()])
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.state)), "closed")

    async def test_changed(self):
        body = await self.plan()
        self.read.return_value = httpx.Response(200,json={**self.issue,"title":"Different"})
        response = await self.client.post(self.url+"/confirm",json=body)
        self.assertEqual(response.json()["results"][0]["http_status"],409)
        self.write.assert_not_called()

    async def test_labels(self):
        body = await self.plan("add_labels",["bug"])
        self.write.return_value = httpx.Response(200,json=[dict(id=8,name="bug",color="abcdef")])
        response = await self.client.post(self.url+"/confirm",json=body)
        self.assertEqual(response.json()["results"][0]["status"],"succeeded")
        self.write.assert_awaited_once_with("fake","repos/demo/test/issues/1/labels","POST",payload={"labels":["bug"]})
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(IssueLabel.label_id)),8)

    async def test_timeout_blocks_replay(self):
        body = await self.plan()
        self.write.side_effect = HTTPException(504, "GitHub API request timed out.")
        response = await self.client.post(self.url + "/confirm", json=body)
        self.assertEqual(response.json()["results"][0]["status"], "unknown")
        self.assertEqual((await self.client.post(self.url + "/confirm", json=body)).status_code, 409)
        self.write.assert_awaited_once()
        self.assertEqual((await self.client.get(self.url + "/history")).json(), [response.json()])

    async def submit(self, action, response, code=200, **options):
        data = {"action": action, "issue_numbers": [1], **options}
        preview = await self.client.post(self.url + "/preview", json=data)
        self.assertEqual(preview.status_code, 200, preview.text)
        self.write.assert_not_called()
        self.write.return_value = httpx.Response(code, json=response)
        data.update(preview_id=preview.json()["preview_id"], confirm=True)
        result = await self.client.post(self.url + "/confirm", json=data)
        self.assertEqual(result.json()["results"][0]["status"], "succeeded", result.text)
        self.assertEqual(result.json()["results"][0]["http_status"], code)

    async def test_reopen(self):
        with transaction(self.engine) as db:
            db.scalars(select(Issue)).one().state = "closed"
        self.read.return_value = httpx.Response(200, json={**self.issue, "state": "closed"})
        await self.submit("reopen", self.issue)
        self.write.assert_awaited_once_with("fake", "repos/demo/test/issues/1", "PATCH", payload={"state":"open"})
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.state)), "open")

    async def test_remove(self):
        with transaction(self.engine) as db:
            db.add(IssueLabel(account_id=1, repository_id=42, issue_id=3, label_id=8))
        self.read.return_value = httpx.Response(200, json={**self.issue, "labels":["bug"]})
        await self.submit("remove_label", [], labels=["bug"])
        self.write.assert_awaited_once_with("fake", "repos/demo/test/issues/1/labels/bug", "DELETE")
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(IssueLabel)))

    async def test_edit(self):
        await self.submit("edit", {**self.issue, "title":"Fixed typo", "body":"Details"},
                          title="Fixed typo", body="Details")
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.title)), "Fixed typo")
            self.assertEqual(db.scalar(select(Issue.body)), "Details")

    async def test_assign(self):
        await self.submit("assign", {**self.issue, "assignees":[{"login":"demo"}]}, 201, assignees=["demo"])
        self.write.assert_awaited_once_with("fake", "repos/demo/test/issues/1/assignees", "POST",
                                            payload={"assignees":["demo"]})

    async def test_comment(self):
        await self.submit("comment", {**self.issue, "id":55, "body":"More details"}, 201, body="More details")
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.comment_count)), 1)

    async def test_invalid_options(self):
        for options in ({"action":"assign"}, {"action":"edit"}, {"action":"comment","body":" "},
                        {"action":"close","title":"oops"}, {"action":"remove_label","labels":["a","b"]}):
            resp = await self.client.post(self.url+"/preview",json={"issue_numbers":[1],**options})
            self.assertEqual(resp.status_code,422)
        self.write.assert_not_called()

    async def test_status(self):
        await self.submit("set_status", {**self.issue, "status":{"name":"In progress"}}, status="In progress")
        cached = (await self.client.get("/cache/repositories/42/issues")).json()["issues"][0]
        self.assertEqual(cached["status"], "In progress")

    async def test_unsupported_status(self):
        data = {"action":"set_status", "issue_numbers":[1], "status":"Done"}
        plan = (await self.client.post(self.url+"/preview", json=data)).json()
        self.assertEqual(plan["resulting_state"], "closed")
        self.write.return_value = httpx.Response(200, json=self.issue)
        result = await self.client.post(self.url+"/confirm", json=dict(data, confirm=True, preview_id=plan["preview_id"]))
        self.assertEqual(result.json()["results"][0]["status"], "unknown")

    async def test_create(self):
        await self.submit("create", {**self.issue, "number":2, "id":4}, 201, issue_numbers=[], title="Bug")
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Issue.title).filter_by(number=2)), "Bug")

    async def test_unassign(self):
        await self.submit("unassign", self.issue, assignees=["demo"])
        self.write.assert_awaited_once_with("fake", "repos/demo/test/issues/1/assignees", "DELETE",
                                            payload={"assignees":["demo"]})

    async def test_lock(self):
        await self.submit("lock", None, 204)
        cached = (await self.client.get("/cache/repositories/42/issues")).json()["issues"][0]
        self.assertTrue(cached["locked"])

    async def test_milestone(self):
        milestone = {"number":1, "title":"Beta", "state":"open"}
        self.read.side_effect = [httpx.Response(200,json=row) for row in (milestone, milestone, self.issue)]
        await self.submit("set_milestone", {**self.issue, "milestone":milestone}, milestone_number=1)

    async def test_pin(self):
        self.read.return_value = httpx.Response(200,json={**self.issue,"node_id":"node"})
        await self.submit("pin", {"data":{"pinIssue":{"issue":{"id":"node"}}}})

    async def test_link(self):
        with transaction(self.engine) as db:
            row = db.scalars(select(Issue)).one()
            db.add(Issue(account_id=1, repository_id=42, id=4, number=2, title="Bug", state="open",
                         created_at=row.created_at, updated_at=row.updated_at, html_url="", comment_count=0))
        self.read.side_effect = [httpx.Response(200,json=self.issue),
                                 httpx.Response(200,json={**self.issue,"number":2,"id":4})]
        await self.submit("add_blocker", self.issue, 201, related_number=2)
        self.assertEqual(self.write.call_args.kwargs["payload"], {"issue_id":4})

    async def test_delete_comment(self):
        from app.database.models import Comment
        with transaction(self.engine) as db:
            row = db.scalars(select(Issue)).one()
            db.add(Comment(account_id=1,repository_id=42,id=55,issue_id=3,html_url="url",
                           created_at=row.created_at,updated_at=row.updated_at,body="Old"))
        self.read.side_effect = [httpx.Response(200,json=self.issue),
                                 httpx.Response(200,json={**self.issue,"id":55,"body":"Old"})]
        await self.submit("delete_comment", None, 204, comment_id=55)
        with transaction(self.engine) as db:
            self.assertIsNone(db.scalar(select(Comment)))

    async def test_create_label(self):
        await self.submit("create_label",dict(id=10,name="review",color="ffffff"),201,
                          issue_numbers=[],label_name="review",color="ffffff")
        with transaction(self.engine) as db:
            self.assertEqual(db.scalar(select(Label.name).filter_by(id=10)),"review")

    async def test_undo(self):
        data = await self.plan()
        self.write.return_value = httpx.Response(200,json={**self.issue,"state":"closed"})
        await self.client.post(self.url+"/confirm",json=data)
        response = await self.client.post(self.url+"/history/"+data["preview_id"]+"/undo/1")
        self.assertEqual(response.json()["selection"]["action"],"reopen")
        self.write.assert_awaited_once()

    async def test_type(self):
        await self.submit("set_type",{**self.issue,"type":{"name":"Bug"}},issue_type="Bug")

    async def test_react(self):
        await self.submit("react",{"id":42},201,reaction="heart")
        self.write.assert_awaited_once_with("fake","repos/demo/test/issues/1/reactions","POST",payload={"content":"heart"})

    automation = "/workspace/repositories/42/automation"

    async def test_rule_consent(self):
        rule = {"name":"welcome","filters":{"text":"Bug"},"action":"comment","body":"Thanks!"}
        response = await self.client.post(self.automation+"/preview", json={"rules":[rule]})
        self.assertEqual(response.json()[0]["selection"]["issue_numbers"], [1])
        for consent in [None, 1, False]:
            response = await self.client.put(self.automation, json={
                "enabled":True, "rules":[rule], "confirm_automatic_writes":consent})
            self.assertEqual(response.status_code, 422)
        for invalid in [dict(rule, filters={}), dict(rule, action="delete_issue"),
                        dict(rule, action="close", body=None, filters={"state":"open","text":"Bug"})]:
            response = await self.client.post(self.automation+"/preview", json={"rules":[invalid]})
            self.assertEqual(response.status_code, 422)
        self.write.assert_not_called()

    async def run_scheduled_rule(self, changed=False):
        from app.api.automation import tick
        rule = {"name":"route","filters":{"text":"Bug"},"action":"assign","assignees":["demo"]}
        schedule = {"enabled":True, "rules":[rule], "confirm_automatic_writes":True}
        if changed:
            self.read.return_value = httpx.Response(200,json={**self.issue,"title":"Changed"})
        self.write.return_value = httpx.Response(200,json={**self.issue,"assignees":[{"login":"demo"}]})
        repo = SimpleNamespace(id=42, full_name="demo/test", has_issues=True)
        with (patch("app.api.automation.current_session",return_value=("connected","fake")),
              patch("app.api.automation.verified_profile",return_value=SimpleNamespace(id=1)),
              patch("app.api.automation.accessible_repositories",return_value=[repo]),
              patch("app.api.automation.full_sync") as sync):
            await tick(app)
            sync.assert_not_called()
            for _ in range(2):
                response = await self.client.put(self.automation,json=schedule)
                self.assertEqual(response.status_code,200,response.text)
                await tick(app)
                self.assertIsNotNone((await self.client.get(self.automation)).json()["last_run"])
            self.assertEqual(sync.await_count,2)
        attempts = (await self.client.get(self.automation+"/attempts")).json()
        self.assertEqual(len(attempts),1, (await self.client.get(self.automation)).text)
        return attempts[0]["status"]

    async def test_scheduled_rule_once(self):
        self.assertEqual(await self.run_scheduled_rule(), "succeeded")
        self.write.assert_awaited_once()

    async def test_scheduled_rule_rejects_changed_issue(self):
        self.assertEqual(await self.run_scheduled_rule(changed=True), "failed")
        self.write.assert_not_called()

    async def test_scheduled_classify_providers(self):
        from app.api.automation import tick
        repo = SimpleNamespace(id=42, full_name="demo/test", has_issues=True)
        providers = [
            {"provider": "ollama", "model": "demo:latest"},
            {"provider": "openai", "model": "gpt-4o-mini", "confirm_send_to_openai": True},
            {"provider": "gemini", "model": "gemini-3.5-flash-lite", "confirm_send_to_gemini": True},
            {"provider": "claude", "model": "claude-haiku-5-5", "confirm_send_to_claude": True},
            {"provider": "openrouter", "model": "openrouter/free", "confirm_send_to_openrouter": True},
        ]
        for body in providers:
            if body["provider"] != "ollama":
                unconfirmed = {"provider": body["provider"], "model": body["model"]}
                bad = await self.client.put(self.automation, json={"enabled": True, "classify": unconfirmed})
                self.assertEqual(bad.status_code, 422, bad.text)

        self.enterContext(patch.object(app.state, "triage", SimpleNamespace(), create=True))
        with (patch("app.api.automation.current_session", return_value=("connected", "fake")),
              patch("app.api.automation.verified_profile", return_value=SimpleNamespace(id=1)),
              patch("app.api.automation.accessible_repositories", return_value=[repo]),
              patch("app.api.automation.full_sync"),
              patch("app.api.automation.enqueue") as enqueue_mock):
            for idx, body in enumerate(providers, start=1):
                enqueue_mock.reset_mock()
                enqueue_mock.return_value = SimpleNamespace(job_id=f"job-{idx}")
                saved = await self.client.put(self.automation, json={"enabled": True, "classify": body})
                self.assertEqual(saved.status_code, 200, saved.text)
                await tick(app)
                enqueue_mock.assert_awaited_once()
                _, account_id, repo_id, options, payload = enqueue_mock.await_args.args
                self.assertEqual((account_id, repo_id), (1, 42))
                self.assertEqual((options.provider, options.model), (body["provider"], body["model"]))
                self.assertEqual(payload.provider, body["provider"])
                state = (await self.client.get(self.automation)).json()
                self.assertEqual(state["job_id"], f"job-{idx}")
