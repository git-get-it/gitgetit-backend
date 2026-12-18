"""Gemini Developer API adapter for structured issue classification."""
import json

import httpx
from pydantic import BaseModel, SecretStr

from app.ai.provider import IssueContent, ProviderError, ProviderLimitError
from app.auth.credentials import backend

SERVICE = "issue-auto-triage.gemini"


def save_key(account_id: int, key: SecretStr) -> None:
    value = key.get_secret_value().strip()
    if not value or not value.isascii() or not value.isprintable():
        raise ValueError("Invalid API key.")
    backend().set_password(SERVICE, str(account_id), value)


def load_key(account_id: int) -> SecretStr:
    value = backend().get_password(SERVICE, str(account_id))
    if not value:
        raise ProviderError("No Gemini key configured for this account.")
    return SecretStr(value)


async def classify[T: BaseModel](*, key: SecretStr, model: str, instructions: str,
                                 issue: IssueContent, schema: type[T]) -> T:
    payload: dict[str, object] = {
        "systemInstruction": {"parts": [{"text": instructions}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(issue, ensure_ascii=False)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseJsonSchema": schema.model_json_schema(),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key.get_secret_value()}, json=payload,
            )
    except httpx.HTTPError:
        raise ProviderError("Could not reach Gemini.") from None

    if response.status_code == 429:
        raise ProviderLimitError("Gemini rate limit or quota exceeded.")
    if response.status_code != 200:
        raise ProviderError(f"Gemini request failed (HTTP {response.status_code}).")
    try:
        candidate = response.json()["candidates"][0]
        if candidate["finishReason"] != "STOP":
            raise ProviderError("Gemini did not complete the classification.")
        parts = candidate["content"]["parts"]
        text = "".join(part["text"] for part in parts if not part.get("thought"))
        return schema.model_validate_json(text, strict=True)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise ProviderError("Invalid Gemini classification response.") from None
