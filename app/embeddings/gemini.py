"""Gemini embeddings using the verified account's existing credential."""
import httpx
from pydantic import BaseModel, ValidationError

from app.ai import gemini_provider
from app.ai.provider import ProviderError, ProviderLimitError
from app.embeddings.openai import load_account_key
from app.embeddings.pooling import pooled
from app.embeddings.vectors import VectorError

MODELS = ("gemini-embedding-001",)


class Row(BaseModel):
    values: list[float]


class Batch(BaseModel):
    embeddings: list[Row]


async def embed(account_id: int, model: str, texts: list[str]) -> list[bytes]:
    if not texts:
        return []
    key = await load_account_key(gemini_provider.load_key, account_id)

    async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
        async def fetch(inputs: list[str]) -> object:
            payload = {
                "requests": [
                    {"model": f"models/{model}", "content": {"parts": [{"text": text}]}}
                    for text in inputs
                ]
            }
            try:
                response = await http.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents",
                    headers={"x-goog-api-key": key.get_secret_value()},
                    json=payload,
                )
            except httpx.TimeoutException:
                raise ProviderError("Gemini embedding request timed out.") from None
            except httpx.HTTPError:
                raise ProviderError("Could not reach Gemini.") from None
            if response.status_code == 429:
                raise ProviderLimitError("Gemini rate limit or quota exceeded.")
            if response.status_code != 200:
                raise ProviderError(f"Gemini embedding request failed (HTTP {response.status_code}).")
            try:
                batch = Batch.model_validate_json(response.content, strict=True)
            except ValidationError:
                raise VectorError("Malformed Gemini embedding response.") from None
            if len(batch.embeddings) != len(inputs):
                raise VectorError("Invalid Gemini embedding count.")
            return [row.values for row in batch.embeddings]

        return await pooled(texts, fetch)
