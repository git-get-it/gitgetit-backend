"""Anthropic Messages API adapter for structured issue classification."""
import json

import httpx
from pydantic import SecretStr, ValidationError

from app.ai.classification import Classification
from app.ai.provider import IssueContent, ProviderError, ProviderLimitError
from app.auth.credentials import backend

SERVICE = "issue-auto-triage.claude"


def save_key(account_id: int, key: SecretStr) -> None:
    value = key.get_secret_value().strip()
    if not value or not value.isascii() or not value.isprintable() or " " in value:
        raise ValueError("Invalid Claude API key.")
    backend().set_password(SERVICE, str(account_id), value)


def load_key(account_id: int) -> SecretStr:
    value = backend().get_password(SERVICE, str(account_id))
    if not value:
        raise ProviderError("No Claude API key configured for this account.")
    return SecretStr(value)


def wire_schema(schema: type[Classification]) -> dict[str, object]:
    # Anthropic accepts a subset of JSON Schema. Keep the original Pydantic
    # constraints for validation after generation.
    result = schema.model_json_schema()
    confidence = result["properties"].get("confidence")
    if isinstance(confidence, dict):
        confidence.pop("minimum", None)
        confidence.pop("maximum", None)
        confidence["description"] = "Confidence from 0 to 1 inclusive."
    return result


async def classify(*, key: SecretStr, model: str, instructions: str,
                   issue: IssueContent, schema: type[Classification]) -> Classification:
    payload: dict[str, object] = {
        "model": model,
        "max_tokens": 1024,
        "system": instructions,
        "messages": [{"role": "user", "content": json.dumps(issue, ensure_ascii=False)}],
        "output_config": {"format": {"type": "json_schema", "schema": wire_schema(schema)}},
    }
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": key.get_secret_value(), "anthropic-version": "2026-10-21"},
                json=payload,
            )
    except httpx.TimeoutException:
        raise ProviderError("Claude request timed out.") from None
    except httpx.HTTPError:
        raise ProviderError("Could not reach Claude.") from None

    if response.status_code == 429:
        raise ProviderLimitError("Claude rate limit reached. Wait before retrying.")
    if response.status_code != 200:
        messages = {
            400: "Claude rejected the request. Check model support and account billing.",
            401: "Claude rejected the API key.",
            403: "Claude denied access to this resource.",
            404: "Claude model unavailable. Check the model ID and access.",
            413: "Issue content exceeds the Claude request size limit.",
            529: "Claude is temporarily overloaded.",
        }
        raise ProviderError(messages.get(response.status_code,
                                         f"Claude request failed (HTTP {response.status_code})."))
    try:
        data = response.json()
        if data["stop_reason"] == "refusal":
            raise ProviderError("Claude declined the classification.")
        if data["stop_reason"] != "end_turn":
            raise ProviderError("Claude did not complete the classification.")
        blocks = [block["text"] for block in data["content"] if block["type"] == "text"]
        if len(blocks) == 1 and isinstance(blocks[0], str):
            return schema.model_validate_json(blocks[0], strict=True)
    except (KeyError, TypeError, ValueError, ValidationError):
        pass
    raise ProviderError("Invalid Claude classification response.")
