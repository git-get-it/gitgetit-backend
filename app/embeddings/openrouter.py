"""OpenRouter embeddings using the verified account's existing credential."""
import httpx

from app.ai import openrouter_provider
from app.ai.provider import ProviderError
from app.embeddings.openai import load_account_key, parse_batch
from app.embeddings.pooling import pooled

MODELS = (
    "openai/text-embedding-3-small",
    "openai/text-embedding-3-large",
    "google/gemini-embedding-001",
)


async def embed(account_id: int, model: str, texts: list[str]) -> list[bytes]:
    if not texts:
        return []
    key = await load_account_key(openrouter_provider.load_key, account_id)

    async with httpx.AsyncClient(timeout=60, trust_env=False, follow_redirects=False) as http:
        async def fetch(inputs: list[str]) -> object:
            try:
                response = await http.post(
                    "https://openrouter.ai/api/v1/embeddings",
                    headers={"Authorization": f"Bearer {key.get_secret_value()}"},
                    json={"model": model, "input": inputs, "encoding_format": "float"},
                )
            except httpx.TimeoutException:
                raise ProviderError("OpenRouter embedding request timed out.") from None
            except httpx.HTTPError:
                raise ProviderError("Could not reach OpenRouter.") from None
            if response.status_code in (402, 429):
                raise openrouter_provider.limit_error(response)
            if response.status_code != 200:
                raise ProviderError(f"OpenRouter embedding request failed (HTTP {response.status_code}).")
            return parse_batch(response.content, len(inputs), "OpenRouter")

        return await pooled(texts, fetch)
