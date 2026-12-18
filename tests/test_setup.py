import unittest
from unittest.mock import patch

import httpx

from app.github.client import github_request
from app.main import app
from fastapi import HTTPException


class SetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_check(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            with (patch("app.auth.credentials.load", return_value={"account_id": 7}),
                  patch("app.api.classification.run_provider") as run):
                body = {"provider":"openai","model":"demo"}
                self.assertEqual((await client.post("/ai/providers/check",json=body)).status_code,422)
                run.assert_not_called()
                body["confirm_send_to_openai"] = True
                result = await client.post("/ai/providers/check",json=body)
                self.assertEqual(result.json()["status"], "ready")
                self.assertEqual(run.await_args.args[1],7)
                self.assertEqual(run.await_args.args[2]["comments"],[])
                run.side_effect = HTTPException(429,"Quota exceeded")
                self.assertEqual((await client.post("/ai/providers/check",json=body)).status_code,429)

    async def test_read_recovery(self):
        with (patch.object(httpx.AsyncClient,"request",side_effect=[
                httpx.ReadTimeout("timeout"), httpx.Response(429,headers={"Retry-After":"3"}),
                httpx.Response(200)]) as send, patch("app.github.client.asyncio.sleep") as sleep):
            self.assertEqual((await github_request("fake","user","GET")).status_code,200)
            self.assertEqual(send.await_count,3)
            self.assertEqual([c.args[0] for c in sleep.await_args_list],[0.5,3])

    async def test_no_write_replay_or_long_wait(self):
        for method, code, expected in [("POST",503,502),("GET",429,429)]:
            response = httpx.Response(code,headers={"Retry-After":"60"})
            with patch.object(httpx.AsyncClient,"request",return_value=response) as send:
                with self.assertRaises(HTTPException) as error:
                    await github_request("fake","test",method)
                self.assertEqual(error.exception.status_code,expected)
                send.assert_awaited_once()
