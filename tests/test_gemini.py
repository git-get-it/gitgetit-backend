import json
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.ai import gemini_provider as gemini, openai_provider
from app.ai.classification import Classification, INSTRUCTIONS
from app.ai.provider import ProviderError, ProviderLimitError


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    def test_keys(self):
        store = {}
        with patch.object(gemini, "backend") as backend:
            vault = backend.return_value
            vault.set_password.side_effect = lambda s, u, v: store.update({(s, u): v})
            vault.get_password.side_effect = lambda s, u: store.get((s, u))
            self.assertNotEqual(gemini.SERVICE, openai_provider.SERVICE)
            gemini.save_key(1, SecretStr("fake-key"))
            self.assertEqual(gemini.load_key(1).get_secret_value(), "fake-key")
            with self.assertRaises(ProviderError):
                gemini.load_key(2)

    async def request(self, status, body):
        issue = {"title": "untrusted text", "comments": ["test"], "body": None}

        def handle(request):
            self.assertEqual(str(request.url),
                             "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent")
            self.assertEqual(request.headers["x-goog-api-key"], "fake-key")
            data = json.loads(request.content)
            self.assertEqual(data["systemInstruction"]["parts"][0]["text"], INSTRUCTIONS)
            self.assertEqual(json.loads(data["contents"][0]["parts"][0]["text"]), issue)
            self.assertEqual(data["generationConfig"]["responseJsonSchema"], Classification.model_json_schema())
            return httpx.Response(status, json=body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.object(gemini.httpx, "AsyncClient", return_value=client):
            return await gemini.classify(key=SecretStr("fake-key"), model="gemini-test",
                                         instructions=INSTRUCTIONS, issue=issue, schema=Classification)

    async def test_result(self):
        result = Classification(category="bug", severity="major", priority="high",
                                labels=["bug"], reason="Broken login", confidence=0.9)
        parts = [{"thought": True, "text": "skip"}, {"text": result.model_dump_json()}]
        response = {"candidates": [{"finishReason": "STOP", "content": {"parts": parts}}]}
        self.assertEqual(await self.request(200, response), result)

    async def test_errors(self):
        with self.assertRaises(ProviderLimitError):
            await self.request(429, {})
        for status, body in [(403, {"message": "fake-key"}), (200, {"candidates": []}),
                             (200, {"candidates": [{"finishReason": "SAFETY"}]}),
                             (200, {"candidates": [{"finishReason": "STOP",
                                      "content": {"parts": [{"text": "{}"}]}}]})]:
            with self.assertRaises(ProviderError) as error:
                await self.request(status, body)
            self.assertNotIn("fake-key", str(error.exception))
