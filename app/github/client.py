import asyncio
from collections.abc import AsyncIterator
from typing import TypeVar

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ValidationError


class GitHubProfile(BaseModel):
    id: int
    login: str
    name: str | None = None
    avatar_url: str
    html_url: str


async def github_get(token: str, path: str, **params: int | str) -> httpx.Response:
    return await github_request(token, path, "GET", params=params)


async def github_request(token: str, path: str, method: str, *,
                         params: dict[str, str | int] | None = None,
                         payload: dict[str, object] | None = None) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
            for attempt in range(3):
                try:
                    response = await client.request(
                        method, f"https://api.github.com/{path}",
                        params=params, json=payload,
                        headers={"Authorization": f"Bearer {token}",
                                 "Accept": "application/vnd.github+json"},
                    )
                except (httpx.TimeoutException, httpx.NetworkError):
                    if method != "GET" or attempt == 2:
                        raise
                    await asyncio.sleep(0.5 * 2**attempt)
                    continue
                if method != "GET" or attempt == 2:
                    break
                retry = response.headers.get("retry-after")
                if response.status_code not in (500, 502, 503, 504) and not (
                    response.status_code in (403, 429) and retry is not None
                ):
                    break
                # Longer throttles belong to the next sync, not an interactive request.
                if retry is not None and (not retry.isdecimal() or len(retry) > 2 or int(retry) > 5):
                    break
                await asyncio.sleep(int(retry) if retry is not None else 0.5 * 2**attempt)
    except httpx.TimeoutException:
        raise HTTPException(504, "GitHub API request timed out.") from None
    except httpx.HTTPError:
        raise HTTPException(502, "Cannot reach GitHub.") from None

    if response.status_code == 401:
        raise HTTPException(401, "GitHub rejected the session. Sign in again.")
    if response.status_code in (403, 429):
        if (response.status_code == 429 or response.headers.get("x-ratelimit-remaining") == "0"
                or "retry-after" in response.headers):
            delay = response.headers.get("retry-after", "")
            raise HTTPException(429, "GitHub rate limit reached. Try again later.",
                                headers={"Retry-After": delay} if delay.isdecimal() else None)
        raise HTTPException(403, "GitHub denied access.")
    if response.status_code == 404:
        raise HTTPException(404, "GitHub resource not found or no longer accessible.")
    if response.status_code in (409, 410, 422):
        raise HTTPException(response.status_code, "GitHub rejected the issue request.")
    if response.status_code not in ({200} if method == "GET" else {200, 201, 204}):
        raise HTTPException(502, "GitHub API request failed.")
    return response


async def fetch_profile(token: str) -> GitHubProfile:
    response = await github_get(token, "user")
    try:
        return GitHubProfile.model_validate_json(response.content)
    except ValidationError:
        raise HTTPException(502, "Invalid profile response from GitHub.") from None


PageT = TypeVar("PageT", bound=BaseModel)


async def github_pages(
    token: str, path: str, model: type[PageT], **filters: str
) -> AsyncIterator[PageT]:
    """Follow GitHub pagination without forwarding the token to a Link URL."""
    page = 1
    while True:
        result = await github_get(token, path, page=page, per_page=100, **filters)
        try:
            batch = model.model_validate_json(result.content)
        except ValidationError:
            raise HTTPException(502, "Invalid list response from GitHub.") from None
        yield batch
        if "next" not in result.links:
            return
        page += 1
