"""OpenAI embeddings using the verified account's existing credential."""
import asyncio
from collections.abc import Callable

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.ai import openai_provider
from app.ai.provider import ProviderError
from app.embeddings.pooling import pooled
from app.embeddings.vectors import VectorError

MODELS = ("text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002")


class Row(BaseModel):
    index: int
    embedding: list[float]


class Batch(BaseModel):
    data: list[Row]


async def load_account_key(loader: Callable[[int], SecretStr], account_id: int) -> SecretStr:
    try:
        return await asyncio.to_thread(loader, account_id)
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("Cannot access the OS credential vault.") from None


def parse_batch(content: bytes, expected_count: int, provider_name: str) -> list[list[float]]:
    try:
        batch = Batch.model_validate_json(content, strict=True)
    except ValidationError:
        raise VectorError(f"Malformed {provider_name} embedding response.") from None
    rows = sorted(batch.data, key=lambda row: row.index)
    if [row.index for row in rows] != list(range(expected_count)):
        raise VectorError(f"Invalid {provider_name} embedding indices.")
    return [row.embedding for row in rows]


async def embed(account_id: int, model: str, texts: list[str]) -> list[bytes]:
    if not texts:
        return []
    key = await load_account_key(openai_provider.load_key, account_id)

    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        async def fetch(inputs: list[str]) -> object:
            try:
                response = await http.post(
                    "https://api.openai.com/v1/embeddings",
                    headers={"Authorization": f"Bearer {key.get_secret_value()}"},
                    json={"model": model, "input": inputs, "encoding_format": "float"},
                )
            except httpx.HTTPError:
                raise ProviderError("Could not reach OpenAI.") from None
            if response.status_code == 429:
                raise openai_provider.limit_error(response)
            if response.status_code != 200:
                raise ProviderError(f"OpenAI embedding request failed (HTTP {response.status_code}).")
            return parse_batch(response.content, len(inputs), "OpenAI")

        return await pooled(texts, fetch)
