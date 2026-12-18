import json
import unittest
from unittest.mock import patch

import httpx

from app.ai import ollama_provider as ollama
from tests.cache_fixture import cached_issue
from app.main import app


class OllamaTests(unittest.IsolatedAsyncioTestCase):
    url = "/ai/repositories/42/issues/1/classify"
    body = {"provider": "ollama", "model": "demo:latest"}
    result = dict(category="unknown", priority="unknown", severity="unknown",
                  labels=[], confidence=0.1, reason="Insufficient information")

    async def asyncSetUp(self):
        cached_issue(self, {"title": "private title", "body": None, "comments": []})
        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        self.info = {"model_info": {"general.architecture": "demo"}, "capabilities": ["completion"]}
        self.answer = {"done": True, "done_reason": "stop", "message": {"content": json.dumps(self.result)}}
        self.paths = []

        def handle(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertNotIn("authorization", request.headers)
            self.paths.append(request.url.path)
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [
                    {"name": "demo:latest"}, {"name": "demo:cloud"},
                    {"name": "remote", "remote_host": "external"}]})
            if request.url.path == "/api/show":
                self.assertEqual(json.loads(request.content), {"model": "demo:latest"})
                return httpx.Response(200, json=self.info)
            self.assertEqual(request.url.path, "/api/chat")
            data = json.loads(request.content)
            self.assertFalse(data["stream"])
            self.assertIn("category", data["format"]["properties"])
            self.assertIn("private title", data["messages"][1]["content"])
            return httpx.Response(200, json=self.answer)

        self.enterContext(patch.object(ollama, "client", side_effect=lambda: httpx.AsyncClient(
            base_url=ollama.BASE, transport=httpx.MockTransport(handle))))

    async def test_local_request(self):
        self.assertEqual((await self.api.get("/ai/ollama/models")).json(), ["demo:latest"])
        response = await self.api.post(self.url, json=self.body)
        self.assertEqual(response.json(), self.result)

    async def test_cloud_and_missing_model(self):
        for model in ("demo:cloud", "remote", "missing"):
            result = await self.api.post(self.url, json=self.body | {"model": model})
            self.assertEqual(result.status_code, 409)
        self.info["remote_model"] = "hidden"
        self.assertEqual((await self.api.post(self.url, json=self.body)).status_code, 409)
        self.assertNotIn("/api/chat", self.paths)

    async def test_no_embeddings_or_unverified_models(self):
        for info in ({}, {"model_info": {"general.architecture": "demo"}, "capabilities": ["embedding"]}):
            self.info = info
            self.assertEqual((await self.api.post(self.url, json=self.body)).status_code, 409)
        self.assertNotIn("/api/chat", self.paths)

    async def test_invalid_result(self):
        self.answer["message"]["content"] = "private title"
        response = await self.api.post(self.url, json=self.body)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private title", response.text)

    async def test_unavailable_server(self):
        with patch.object(ollama, "models", side_effect=ollama.ProviderError("Unavailable")):
            self.assertEqual((await self.api.get("/ai/ollama/models")).status_code, 503)
