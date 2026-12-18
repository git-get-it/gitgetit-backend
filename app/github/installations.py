from datetime import datetime

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.auth.github import current_session
from app.config import settings
from app.github.client import github_pages

router = APIRouter()


class Account(BaseModel):
    login: str
    type: str


class Installation(BaseModel):
    permissions: dict[str, str] | None = None
    id: int
    account: Account
    repository_selection: str
    suspended_at: datetime | None = None


class InstallationPage(BaseModel):
    installations: list[Installation]


class InstallationList(InstallationPage):
    install_url: str


@router.get("/installations")
async def list_installations(response: Response) -> InstallationList:
    """List installations visible to the current user, including suspended ones."""
    response.headers["Cache-Control"] = "no-store"
    _, token = await current_session()
    if not token:
        raise HTTPException(401, "Sign in to GitHub first.")

    return InstallationList(
        installations=await fetch_installations(token),
        install_url=f"https://github.com/apps/{settings.github_app_slug}/installations/new",
    )


async def fetch_installations(token: str) -> list[Installation]:
    items: list[Installation] = []
    async for batch in github_pages(token, "user/installations", InstallationPage):
        items.extend(batch.installations)
    return items
