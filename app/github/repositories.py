from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from app.auth.github import current_session
from app.github.client import github_pages
from app.github.installations import fetch_installations

router = APIRouter()


class Repository(BaseModel):
    id: int
    name: str
    full_name: str
    html_url: str
    private: bool
    archived: bool
    has_issues: bool
    permissions: dict[str, bool] | None = Field(None, exclude=True)
    app_issues_permission: str | None = None
    user_can_triage: bool | None = None


class RepositoryPage(BaseModel):
    repositories: list[Repository]


class RepositoryList(RepositoryPage):
    total_count: int


@router.get("/repositories")
async def list_repositories(response: Response) -> RepositoryList:
    """List repositories visible to the user across active GitHub App installations."""
    response.headers["Cache-Control"] = "no-store"
    _, token = await current_session()
    if not token:
        raise HTTPException(401, "Sign in to GitHub first.")

    repos = await accessible_repositories(token)
    return RepositoryList(total_count=len(repos), repositories=repos)


async def accessible_repositories(token: str) -> list[Repository]:
    by_id: dict[int, Repository] = {}
    for installation in await fetch_installations(token):
        if installation.suspended_at is not None:
            continue
        path = f"user/installations/{installation.id}/repositories"
        async for batch in github_pages(token, path, RepositoryPage):
            for repo in batch.repositories:
                # The app grant and the signed-in user's role are independent.
                repo.app_issues_permission = (installation.permissions.get("issues", "none")
                                              if installation.permissions is not None else None)
                roles = repo.permissions or {}
                repo.user_can_triage = (True if any(roles.get(k) for k in ("admin", "maintain", "push", "triage"))
                                        else roles.get("triage"))
                by_id[repo.id] = repo
    return sorted(by_id.values(), key=lambda repo: repo.full_name.casefold())
