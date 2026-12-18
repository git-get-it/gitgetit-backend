"""Local Ollama classification. Never pull models or accept caller-supplied hosts."""
import json
from typing import TypeGuard, TypeVar
from pydantic import BaseModel

import httpx

from app.ai.classification import Classification, INSTRUCTIONS
from app.ai.provider import IssueContent, ProviderError

BASE = "http://127.0.0.1:11434/api/"


class LocalServerError(ProviderError):
    """Ollama is offline. Stop batch requests until it is available."""


class LocalModelError(ProviderError):
    """Model is unavailable or cannot be confirmed as local."""


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BASE, timeout=180, trust_env=False,
                             follow_redirects=False)


def is_object(value: object) -> TypeGuard[dict[str, object]]:
    # JSON object keys are always strings.
    return isinstance(value, dict)


def is_array(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


async def request(http: httpx.AsyncClient, path: str,
                  payload: dict[str, object] | None = None) -> dict[str, object]:
    try:
        response = (await http.get(path) if payload is None
                    else await http.post(path, json=payload))
        response.raise_for_status()
        data: object = response.json()
    except httpx.ConnectError:
        raise LocalServerError("Cannot connect to local Ollama on port 11434.") from None
    except httpx.TimeoutException:
        raise ProviderError("Local Ollama request timed out.") from None
    except (httpx.HTTPError, ValueError):
        raise ProviderError("Local Ollama request failed. Check the model and server.") from None
    if not is_object(data) or data.get("error"):
        raise ProviderError("Invalid local Ollama response.")
    return data


def local_candidate(name: object, data: dict[str, object]) -> TypeGuard[str]:
    return (isinstance(name, str) and bool(name) and "cloud" not in name.lower()
            and not data.get("remote_host") and not data.get("remote_model"))


async def installed(http: httpx.AsyncClient) -> list[str]:
    models = (await request(http, "tags")).get("models")
    if not is_array(models):
        raise ProviderError("Invalid Ollama model list.")
    names: set[str] = set()
    for item in models:
        if is_object(item):
            name = item.get("name")
            if local_candidate(name, item):
                names.add(name)
    return sorted(names)


async def models() -> list[str]:
    async with client() as http:
        return await installed(http)


ResultModel = TypeVar("ResultModel", bound=BaseModel)


async def classify(model: str, issue: IssueContent) -> Classification:
    return await generate(model, issue, INSTRUCTIONS, Classification)


async def generate(model: str, issue: IssueContent, instructions: str, schema: type[ResultModel]) -> ResultModel:
    async with client() as http:
        if model not in await installed(http):
            raise LocalModelError("Select an installed local Ollama model.")
        info = await request(http, "show", {"model": model})
        metadata = info.get("model_info")
        capabilities = info.get("capabilities")
        if (not local_candidate(model, info) or not is_object(metadata)
                or not metadata.get("general.architecture")
                or not is_array(capabilities) or "completion" not in capabilities):
            raise LocalModelError("Cannot verify a local text generation model.")
        data = await request(http, "chat", {
            "model": model, "stream": False,
            "format": schema.model_json_schema(),
            "options": {"temperature": 0},
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(issue, ensure_ascii=False)},
            ],
        })
    if data.get("done") is not True or data.get("done_reason") != "stop":
        raise ProviderError("Ollama did not complete classification.")
    message = data.get("message")
    content = message.get("content") if is_object(message) else None
    if not isinstance(content, str):
        raise ProviderError("Missing Ollama classification content.")
    try:
        return schema.model_validate_json(content, strict=True)
    except ValueError:
        raise ProviderError("Invalid Ollama classification response.") from None
