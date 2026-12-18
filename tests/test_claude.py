import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.ai import claude_provider as claude
from app.ai.classification import Classification, INSTRUCTIONS
from app.ai.provider import ProviderError, ProviderLimitError
from tests.cache_fixture import cached_issue
from app.main import app


class ClaudeTests(unittest.IsolatedAsyncioTestCase):
    issue = {"title": "private title", "body": None, "comments": ["private comment"]}
    result = dict(category="unknown", priority="unknown", severity="unknown",
                  confidence=0.2, labels=[], reason="Details missing")
    model = "claude-haiku-5-5"

    async def send(self, response):
        def handler(request):
            self.assertEqual(str(request.url), "https://api.anthropic.com/v1/messages")
            self.assertEqual(request.headers["x-api-key"], "fake-key")
            self.assertEqual(request.headers["anthropic-version"], "2026-10-21")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], self.model)
            self.assertEqual(json.loads(payload["messages"][0]["content"]), self.issue)
            self.assertNotIn("private title", payload["system"])
            schema = payload["output_config"]["format"]["schema"]
            self.assertFalse(schema["additionalProperties"])
            self.assertNotIn("minimum", schema["properties"]["confidence"])
            self.assertNotIn("maximum", schema["properties"]["confidence"])
            if isinstance(response, Exception):
                raise response
            return response

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(claude.httpx, "AsyncClient", return_value=client):
            return await claude.classify(key=SecretStr("fake-key"), model=self.model,
                                         instructions=INSTRUCTIONS, issue=self.issue,
                                         schema=Classification)

    def message(self, result, stop="end_turn"):
        return httpx.Response(200, json={"stop_reason": stop, "content": [
            {"type": "text", "text": json.dumps(result)}]})

    async def test_structured_response(self):
        self.assertEqual((await self.send(self.message(self.result))).model_dump(), self.result)

    async def test_invalid_responses(self):
        for response in (self.message(self.result | {"confidence": 2}),
                         self.message(self.result, "max_tokens"), self.message(self.result, "refusal"),
                         httpx.Response(200, text="fake-key"), httpx.Response(200, json={}),
                         httpx.ReadTimeout("fake-key")):
            with self.assertRaises(ProviderError) as caught:
                await self.send(response)
            self.assertNotIn("fake-key", str(caught.exception))

    async def test_error_redaction(self):
        for status in (400, 401, 403, 404, 413, 429, 500, 529):
            with self.assertRaises(ProviderLimitError if status == 429 else ProviderError) as caught:
                await self.send(httpx.Response(status, text="fake-key"))
            self.assertNotIn("fake-key", str(caught.exception))

    def test_vault(self):
        store = {}
        vault = self.enterContext(patch.object(claude, "backend")).return_value
        vault.get_password.side_effect = lambda s, u: store.get((s, u))
        vault.set_password.side_effect = lambda s, u, v: store.update({(s, u): v})
        claude.save_key(1, SecretStr("fake-key"))
        self.assertEqual(claude.load_key(1).get_secret_value(), "fake-key")
        with self.assertRaises(ProviderError):
            claude.load_key(2)
        with self.assertRaises(ValueError):
            claude.save_key(1, SecretStr("  "))

    async def test_endpoint(self):
        url = "/ai/repositories/42/issues/1/classify"
        cached_issue(self, self.issue)
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        load = self.enterContext(patch.object(claude, "load_key"))
        call = self.enterContext(patch.object(claude, "classify"))
        body = dict(provider="claude", model=self.model, confirm_send_to_claude=True)
        for invalid in (dict(provider="claude", model=self.model),
                        body | {"confirm_send_to_claude": False}, body | {"model": "wrong"},
                        body | {"confirm_send_to_openai": True}):
            self.assertEqual((await client.post(url, json=invalid)).status_code, 422)
        load.assert_not_called()
        load.side_effect = ProviderError("missing")
        self.assertEqual((await client.post(url, json=body)).status_code, 409)
        call.assert_not_awaited()
        load.side_effect = None
        load.return_value = SecretStr("fake-key")
        call.return_value = Classification(**self.result)
        self.assertEqual((await client.post(url, json=body)).json(), self.result)
        load.assert_called_with(1)
        self.assertEqual(call.await_args.kwargs["issue"], self.issue)
        url += "?force=true"
        call.side_effect = ProviderLimitError("limited")
        self.assertEqual((await client.post(url, json=body)).status_code, 429)
