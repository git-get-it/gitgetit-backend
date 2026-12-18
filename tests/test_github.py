import unittest
from unittest.mock import patch

import httpx

from app.auth import github
from app.main import app


class DeviceFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://localhost/auth/github/")
        self.addAsyncCleanup(self.client.aclose)
        self.addCleanup(github.flows.clear)
        self.vault = self.enterContext(patch.object(github.credentials, "backend")).return_value
        self.store = {}
        self.vault.get_password.side_effect = lambda s, u: self.store.get((s, u))
        self.vault.set_password.side_effect = lambda s, u, v: self.store.update({(s, u): v})
        self.vault.delete_password.side_effect = lambda s, u: self.store.pop((s, u))
        self.post = self.enterContext(patch.object(github, "github_post"))
        self.post.return_value = dict(device_code="private", user_code="ABCD",
                                      verification_uri="https://github.com/login/device")
        response = await self.client.post("login")
        self.assertNotIn("private", response.text)
        key = response.json()["flow_id"]
        self.path = "status/" + key
        self.flow = github.flows[key]

    async def poll(self, result):
        self.flow.next_poll = 0
        self.post.return_value = result
        return (await self.client.get(self.path)).json()

    async def test_login(self):
        await self.client.get(self.path)
        self.assertEqual(self.post.await_count, 1)
        self.assertEqual(await self.poll({"error": "authorization_pending"}), {"status": "pending"})
        await self.poll({"error": "slow_down"})
        self.assertEqual(self.flow.interval, 10)
        result = await self.poll({"access_token": "secret", "refresh_token": "refresh"})
        self.assertEqual(result, {"status": "connected"})
        self.assertEqual(github.credentials.load()["access_token"], "secret")

    async def test_denial(self):
        self.assertEqual(await self.poll({"error": "access_denied"}), {"status": "denied"})

    async def test_expiration(self):
        self.flow.expires = 0
        self.assertEqual(await self.poll({}), {"status": "expired"})
        self.assertEqual(self.post.await_count, 1)

    async def test_restore_and_logout(self):
        await self.poll({"access_token": "private", "refresh_token": "refresh", "expires_in": 100})
        github.flows.clear()
        self.assertEqual((await self.client.get("session")).json(), {"status": "connected"})
        self.assertEqual(github.credentials.load()["refresh_token"], "refresh")
        for _ in range(2):
            self.assertEqual((await self.client.post("logout")).json(), {"status": "disconnected"})
        self.assertFalse(self.store)
        self.assertEqual((await self.client.get("session")).json(), {"status": "disconnected"})

    async def test_expired_session(self):
        await self.poll({"access_token": "private", "expires_in": 0})
        self.assertEqual((await self.client.get("session")).json(), {"status": "expired"})

    async def test_locked_vault(self):
        self.vault.set_password.side_effect = RuntimeError("private")
        self.flow.next_poll = 0
        self.post.return_value = {"access_token": "private"}
        response = await self.client.get(self.path)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)
        self.assertEqual(self.flow.status, "failed")
        self.assertFalse(self.store)

    async def test_concurrent_refresh(self):
        import asyncio
        await self.poll({"access_token": "old", "refresh_token": "once", "expires_in": 0})
        self.post.reset_mock()
        self.post.return_value = {"access_token": "new", "refresh_token": "next", "expires_in": 3600}
        responses = await asyncio.gather(self.client.get("session"), self.client.get("session"))
        self.post.assert_awaited_once_with("oauth/access_token", grant_type="refresh_token", refresh_token="once")
        for response in responses:
            self.assertEqual(response.json(), {"status": "connected"})
        self.assertEqual(github.credentials.load()["refresh_token"], "next")
        self.assertEqual(github.credentials.load()["access_token"], "new")

    async def test_refresh_network_error(self):
        await self.poll({"access_token": "old", "refresh_token": "keep", "expires_in": 0})
        self.post.side_effect = github.HTTPException(504, "Timeout")
        self.assertEqual((await self.client.get("session")).status_code, 504)
        self.assertEqual(github.credentials.load()["refresh_token"], "keep")

    async def test_rejected_refresh(self):
        await self.poll({"access_token": "old", "refresh_token": "invalid", "expires_in": 0})
        self.post.return_value = {"error": "bad_refresh_token"}
        self.assertEqual((await self.client.get("session")).json(), {"status": "expired"})
        self.assertFalse(self.store)

    async def test_refresh_expired(self):
        await self.poll({"access_token": "old", "refresh_token": "old", "expires_in": 0,
                         "refresh_token_expires_in": 0})
        self.post.reset_mock()
        self.assertEqual((await self.client.get("session")).json(), {"status": "expired"})
        self.post.assert_not_awaited()

    async def test_profile_requires_login(self):
        self.assertEqual((await self.client.get("me")).status_code, 401)

    async def test_profile_after_refresh(self):
        await self.poll({"access_token": "old", "refresh_token": "once", "expires_in": 0})
        self.post.return_value = {"access_token": "new", "refresh_token": "next", "expires_in": 3600}
        profile = dict(id=12, login="demo", name=None, avatar_url="https://example.org/a",
                       html_url="https://github.com/demo")
        async def handle(request):
            self.assertEqual(str(request.url), "https://api.github.com/user")
            self.assertEqual(request.headers["authorization"], "Bearer new")
            return httpx.Response(200, json={**profile, "email": "private", "token": "secret"})
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch("app.github.client.httpx.AsyncClient", return_value=upstream):
            response = await self.client.get("me")
        self.assertEqual(response.json(), profile)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_profile_errors(self):
        await self.poll({"access_token": "private"})
        for code, expected in [(401, 401), (403, 403), (429, 429), (500, 502), (200, 502)]:
            transport = httpx.MockTransport(lambda req: httpx.Response(code, text="private"))
            upstream = httpx.AsyncClient(transport=transport)
            with patch("app.github.client.httpx.AsyncClient", return_value=upstream):
                response = await self.client.get("me")
            self.assertEqual(response.status_code, expected)
            self.assertNotIn("private", response.text)

    async def test_installations_requires_login(self):
        response = await self.client.get("http://localhost/github/installations")
        self.assertEqual(response.status_code, 401)

    async def test_no_installations(self):
        await self.poll({"access_token": "private"})
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"installations": []}))
        upstream = httpx.AsyncClient(transport=transport)
        with patch("app.github.client.httpx.AsyncClient", return_value=upstream):
            response = await self.client.get("http://localhost/github/installations")
        self.assertEqual(response.json()["installations"], [])
        self.assertTrue(response.json()["install_url"].endswith("/installations/new"))

    async def test_installation_pages(self):
        await self.poll({"access_token": "private"})
        def handle(request):
            self.assertEqual(request.url.host, "api.github.com")
            self.assertEqual(request.url.path, "/user/installations")
            self.assertEqual(request.headers["authorization"], "Bearer private")
            page = int(request.url.params["page"])
            headers = {"Link": '<https://api.github.com/user/installations?page=2>; rel="next"'} if page == 1 else {}
            item = dict(id=page, account=dict(login="demo", type="Organization"),
                        repository_selection="selected", extra="private",
                        suspended_at=None if page == 1 else "2026-01-01T00:00:00Z")
            return httpx.Response(200, json={"installations": [item]}, headers=headers)
        clients = [httpx.AsyncClient(transport=httpx.MockTransport(handle)) for _ in range(2)]
        with patch("app.github.client.httpx.AsyncClient", side_effect=clients):
            response = await self.client.get("http://localhost/github/installations")
        self.assertNotIn("private", response.text)
        items = response.json()["installations"]
        self.assertEqual([item["id"] for item in items], [1, 2])
        self.assertIsNotNone(items[1]["suspended_at"])

    async def test_repositories_requires_login(self):
        response = await self.client.get("http://localhost/github/repositories")
        self.assertEqual(response.status_code, 401)

    async def test_repositories_no_installations(self):
        await self.poll({"access_token": "private"})
        with patch("app.github.repositories.fetch_installations", return_value=[]):
            response = await self.client.get("http://localhost/github/repositories")
        self.assertEqual(response.json(), {"total_count": 0, "repositories": []})

    async def test_repositories_across_installations(self):
        await self.poll({"access_token": "secret"})
        account = dict(login="demo", type="User")
        installs = [dict(id=i, account=account, repository_selection="all") for i in (1, 2, 3)]
        installs[0]["permissions"] = {"issues":"read"}
        installs[1]["suspended_at"] = "2026-01-01T00:00:00Z"
        def handle(request):
            self.assertEqual(request.headers["authorization"], "Bearer secret")
            self.assertEqual(request.url.params["per_page"], "100")
            path = request.url.path
            if path == "/user/installations":
                return httpx.Response(200, json={"installations": installs})
            self.assertIn(path, ["/user/installations/1/repositories", "/user/installations/3/repositories"])
            page = int(request.url.params["page"])
            first = path.startswith("/user/installations/1/")
            headers = {"Link": '<https://api.github.com/next>; rel="next"'} if first and page == 1 else {}
            name = "z" if first and page == 1 else "a"
            repo = dict(id=ord(name), name=name, full_name="demo/"+name, private=True,
                        archived=False, has_issues=True, html_url="https://github.com/demo/"+name,
                        ignored="secret")
            return httpx.Response(200, json={"repositories": [repo]}, headers=headers)
        clients = [httpx.AsyncClient(transport=httpx.MockTransport(handle)) for _ in range(4)]
        with patch("app.github.client.httpx.AsyncClient", side_effect=clients) as factory:
            response = await self.client.get("http://localhost/github/repositories")
        self.assertEqual(factory.call_count, 4)
        self.assertEqual(response.json()["total_count"], 2)
        self.assertEqual(response.json()["repositories"][1]["app_issues_permission"], "read")
        self.assertEqual([r["name"] for r in response.json()["repositories"]], ["a", "z"])
        self.assertNotIn("secret", response.text)
        self.assertEqual(response.headers["cache-control"], "no-store")

    repo_url = "http://localhost/github/repos/demo/test"
    comment = dict(id=123, user=None, body=None, html_url="https://github.com/demo/test/issues/7",
                   created_at="2026-01-01T00:00:00Z", updated_at="2026-01-02T00:00:00Z")
    label = dict(id=12, name="bug", color="abcdef")

    async def test_issue_pages(self):
        await self.poll({"access_token": "secret"})
        issue = dict(self.comment, number=7, title="Example", state="closed", comments=1,
                     labels=[self.label], hidden="secret")
        def handle(request):
            self.assertEqual(request.url.path, "/repos/demo/test/issues")
            self.assertEqual(request.url.params["state"], "all")
            if request.url.params["page"] == "1":
                return httpx.Response(200, json=[{"pull_request": {}}],
                                      headers={"Link": '<https://api.github.com/next>; rel="next"'})
            return httpx.Response(200, json=[issue])
        clients = [httpx.AsyncClient(transport=httpx.MockTransport(handle)) for _ in range(2)]
        with patch("app.github.client.httpx.AsyncClient", side_effect=clients):
            result = await self.client.get(self.repo_url + "/issues?state=all")
        self.assertEqual(result.json()["total_count"], 1)
        self.assertEqual(result.json()["issues"][0]["labels"][0]["name"], "bug")
        self.assertNotIn("secret", result.text)
        self.assertEqual(result.headers["cache-control"], "no-store")

    async def test_read_comments_labels_and_empty_issues(self):
        await self.poll({"access_token": "secret"})
        for suffix, key, items in [("issues/7/comments", "comments", [self.comment]),
                                   ("labels", "labels", [self.label]), ("issues", "issues", [])]:
            with patch("app.github.client.github_get", return_value=httpx.Response(200, json=items)) as get:
                result = await self.client.get(self.repo_url + "/" + suffix)
            self.assertEqual(get.await_args.args[1], "repos/demo/test/" + suffix)
            if key == "issues":
                self.assertEqual(get.await_args.kwargs["state"], "open")
            self.assertEqual(len(result.json()[key]), len(items))

    async def test_issue_validation(self):
        self.assertEqual((await self.client.get(self.repo_url + "/issues")).status_code, 401)
        await self.poll({"access_token": "secret"})
        for suffix in ("/issues?state=invalid", "/issues/0/comments"):
            self.assertEqual((await self.client.get(self.repo_url + suffix)).status_code, 422)
        with patch("app.github.client.github_get", return_value=httpx.Response(200, json=[{}])):
            self.assertEqual((await self.client.get(self.repo_url + "/issues")).status_code, 502)

    async def test_verified_identity_survives_refresh_but_not_new_login(self):
        await self.poll({"access_token": "old", "refresh_token": "once", "expires_in": 300})
        profile = github.GitHubProfile(id=10, login="demo", avatar_url="", html_url="")
        with patch.object(github, "fetch_profile", return_value=profile):
            self.assertEqual((await self.client.get("me")).status_code, 200)
        record = github.credentials.load()
        self.assertEqual(record["account_id"], 10)
        github.credentials.store(dict(record, expires_at=0))
        self.post.return_value = {"access_token": "new", "refresh_token": "next", "expires_in": 3600}
        await github.current_session()
        self.assertEqual(github.credentials.load()["account_id"], 10)
        github.credentials.save({"access_token": "another"})
        self.assertNotIn("account_id", github.credentials.load())

    async def test_browser_origin_protection(self):
        for headers in ({"Origin": "https://unrelated.example"}, {"Origin": "null"},
                        {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://localhost:9000"}):
            response = await self.client.post("logout", headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertTrue(github.flows)
        self.assertEqual((await self.client.get("http://invalid.example/health")).status_code, 400)
        result = await self.client.post("logout", headers={"Origin": "http://localhost"})
        self.assertEqual(result.status_code, 200)

    async def test_invalid_device_response(self):
        original = self.post.return_value
        for override in ({"device_code": 123}, {"interval": -1}, {"expires_in": "invalid"},
                         {"verification_uri": "https://example.org/"}):
            self.post.return_value = original | override
            result = await self.client.post("login")
            self.assertEqual(result.status_code, 502)
        self.assertEqual(len(github.flows), 1)

    async def test_slow_down_without_interval(self):
        await self.poll({"error": "slow_down", "interval": None})
        self.assertEqual(self.flow.interval, 10)

    async def test_github_secondary_limit(self):
        from app.github.client import github_get
        transport = httpx.MockTransport(lambda req: httpx.Response(403, headers={"Retry-After": "60"}))
        upstream = httpx.AsyncClient(transport=transport)
        with patch("app.github.client.httpx.AsyncClient", return_value=upstream):
            with self.assertRaises(github.HTTPException) as error:
                await github_get("fake", "user")
        self.assertEqual(error.exception.status_code, 429)


class OAuthBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_contract(self):
        for status, payload, expected in [
            (200, {"access_token": "test", "expires_in": 60, "scope": ""}, {"access_token": "test", "expires_in": 60}),
            (400, {"error": "slow_down", "interval": 15}, {"error": "slow_down"}),
            (200, {"access_token": 123}, None),
            (200, {"expires_in": False}, None),
            (200, {"device_code": 123}, None),
        ]:
            def reply(request: httpx.Request) -> httpx.Response:
                return httpx.Response(status, json=payload)
            upstream = httpx.AsyncClient(transport=httpx.MockTransport(reply))
            with self.subTest(payload=payload), patch("app.auth.github.httpx.AsyncClient", return_value=upstream):
                if expected is None:
                    with self.assertRaises(github.HTTPException) as caught:
                        await github.github_post("device/code")
                    self.assertEqual(caught.exception.status_code, 502)
                else:
                    self.assertEqual(await github.github_post("device/code"), expected)

    async def test_corrupt_vault_record(self):
        with patch.object(github.credentials, "backend") as backend:
            backend.return_value.get_password.return_value = '{"access_token":"private","expires_at":"bad"}'
            with self.assertRaises(github.HTTPException) as caught:
                await github.current_session()
            self.assertEqual(caught.exception.status_code, 503)
            self.assertNotIn("private", caught.exception.detail)
