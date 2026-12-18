"""Verified loopback-only Ollama embeddings with bounded batches and long-text pooling."""
import httpx

from app.ai import ollama_provider as ollama
from app.ai.provider import ProviderError
from app.embeddings.pooling import pooled


async def candidates(http: httpx.AsyncClient) -> dict[str, str]:
    models = (await ollama.request(http, "tags")).get("models")
    if not ollama.is_array(models):
        raise ProviderError("Invalid Ollama model list.")
    tags: dict[str, str] = {}
    for item in models:
        if not ollama.is_object(item):
            continue
        name, digest = item.get("name"), item.get("digest")
        if ollama.local_candidate(name, item) and isinstance(digest, str) and digest:
            tags[name] = digest
    return tags


async def supports_embedding(http: httpx.AsyncClient, model: str, *, require_chat: bool = False) -> bool:
    info = await ollama.request(http, "show", {"model": model})
    caps = info.get("capabilities")
    metadata = info.get("model_info")
    return (ollama.local_candidate(model, info) and ollama.is_array(caps) and "embedding" in caps
            and (not require_chat or "completion" in caps)
            and ollama.is_object(metadata) and bool(metadata.get("general.architecture")))


async def revision(http: httpx.AsyncClient, model: str, *, require_chat: bool = False) -> str:
    digest = (await candidates(http)).get(model)
    if digest and await supports_embedding(http, model, require_chat=require_chat):
        return "ollama-v1:" + digest
    if require_chat:
        raise ollama.LocalModelError("Main model must support both completion and embedding. Choose a separate embedding model.")
    raise ollama.LocalModelError("Select an installed local Ollama embedding model using its exact tag.")


async def embed(http: httpx.AsyncClient, model: str, texts: list[str]) -> list[bytes]:
    async def fetch(inputs: list[str]) -> object:
        data = await ollama.request(http, "embed", {
            "model": model, "input": inputs, "truncate": False,
        })
        return data.get("embeddings")

    return await pooled(texts, fetch)
