import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.ai import openai_provider, openrouter_provider as openrouter
from app.ai.classification import Classification, INSTRUCTIONS
from app.ai.provider import ProviderError, ProviderLimitError
from tests.cache_fixture import cached_issue
from app.main import app


class OpenRouterTests(unittest.IsolatedAsyncioTestCase):
    issue = {"title": "private title", "body": None, "comments": ["private comment"]}
    result = dict(category="unknown", priority="unknown", severity="unknown",
                  confidence=0.2, labels=[], reason="Details missing")
    model = "openai/gpt-4o-mini"

    async def send(self, response):
        def handler(request):
            self.assertEqual(str(request.url), "https://openrouter.ai/api/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer fake-key")
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], self.model)
            self.assertEqual(payload["max_tokens"], 1024)
            self.assertNotIn("private title", payload["messages"][0]["content"])
            self.assertEqual(json.loads(payload["messages"][1]["content"]), self.issue)
            fmt = payload["response_format"]
            self.assertEqual(fmt["type"], "json_schema")
            self.assertTrue(fmt["json_schema"]["strict"])
            self.assertEqual(fmt["json_schema"]["schema"], Classification.model_json_schema())
            if isinstance(response, Exception):
                raise response
            return response

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch.object(openrouter.httpx, "AsyncClient", return_value=client):
            return await openrouter.classify(key=SecretStr("fake-key"), model=self.model,
                                             instructions=INSTRUCTIONS, issue=self.issue,
                                             schema=Classification)

    def choice(self, result, finish="stop", refusal=None):
        message = {"role": "assistant", "content": json.dumps(result)}
        if refusal is not None:
            message["refusal"] = refusal
        return httpx.Response(200, json={"choices": [{"finish_reason": finish, "message": message}]})

    async def test_structured_response(self):
        self.assertEqual((await self.send(self.choice(self.result))).model_dump(), self.result)

    async def test_invalid_responses(self):
        for response in (self.choice(self.result | {"confidence": 2}),
                         self.choice(self.result, finish="length"),
                         self.choice(self.result, refusal="Refused"),
                         httpx.Response(200, text="fake-key"),
                         httpx.Response(200, json={}),
                         httpx.ReadTimeout("fake-key"),
                         httpx.ConnectError("fake-key")):
            with self.assertRaises(ProviderError) as caught:
                await self.send(response)
            self.assertNotIn("fake-key", str(caught.exception))

    async def test_error_redaction(self):
        for status in (400, 401, 402, 403, 404, 408, 429, 500):
            headers = {"Retry-After": "30"} if status == 429 else {}
            expected = ProviderLimitError if status in (402, 429) else ProviderError
            with self.assertRaises(expected) as caught:
                await self.send(httpx.Response(status, text="fake-key", headers=headers))
            self.assertNotIn("fake-key", str(caught.exception))

    def test_vault(self):
        store = {}
        vault = self.enterContext(patch.object(openrouter, "backend")).return_value
        vault.get_password.side_effect = lambda s, u: store.get((s, u))
        vault.set_password.side_effect = lambda s, u, v: store.update({(s, u): v})
        self.assertNotEqual(openrouter.SERVICE, openai_provider.SERVICE)
        openrouter.save_key(1, SecretStr("fake-key"))
        self.assertEqual(openrouter.load_key(1).get_secret_value(), "fake-key")
        with self.assertRaises(ProviderError):
            openrouter.load_key(2)
        for bad in ("  ", "has space"):
            with self.assertRaises(ValueError):
                openrouter.save_key(1, SecretStr(bad))

    async def test_endpoint(self):
        url = "/ai/repositories/42/issues/1/classify"
        cached_issue(self, self.issue)
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"))
        load = self.enterContext(patch.object(openrouter, "load_key"))
        call = self.enterContext(patch.object(openrouter, "classify"))
        body = dict(provider="openrouter", model=self.model, confirm_send_to_openrouter=True)
        for invalid in (dict(provider="openrouter", model=self.model),
                        body | {"confirm_send_to_openrouter": False},
                        body | {"confirm_send_to_openrouter": 1},
                        body | {"model": "wrong"},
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
        call.side_effect = ProviderError("upstream")
        self.assertEqual((await client.post(url, json=body)).status_code, 502)
