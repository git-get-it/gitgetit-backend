from datetime import datetime
from typing import Annotated, Literal, TypeVar, cast

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, Field, RootModel, field_validator

from app.auth.github import current_session
from app.github.client import github_pages

router = APIRouter(prefix="/repos/{owner}/{repo}")


class Author(BaseModel):
    login: str


class Label(BaseModel):
    id: int
    name: str
    color: str
    description: str | None = None


class Comment(BaseModel):
    id: int
    html_url: str
    user: Author | None
    body: str | None = None
    created_at: datetime
    updated_at: datetime


class Milestone(BaseModel):
    number: int
    title: str
    state: str
    description: str | None = None
    due_on: datetime | None = None
    updated_at: datetime | None = None


class IssueType(BaseModel):
    name: str


class Metadata(BaseModel):
    type: IssueType | None = None
    assignees: list[Author] = Field(default_factory=list)
    milestone: Milestone | None = None
    status: str | None = None
    state_reason: str | None = None
    locked: bool = False

    @field_validator("status", mode="before")
    @classmethod
    def status_name(cls, value: object) -> object:
        return cast(dict[str, object], value).get("name") if isinstance(value, dict) else value


class Issue(Comment, Metadata):
    number: int
    title: str
    state: str
    comments: int
    labels: list[Label | str]
    closed_at: datetime | None = None


class IssuePage(RootModel[list[Issue]]):
    @field_validator("root", mode="before")
    @classmethod
    def exclude_pull_requests(cls, items: object) -> list[object]:
        if not isinstance(items, list):
            raise ValueError("Expected an issue list")
        return [item for item in cast(list[object], items)
                if not isinstance(item, dict) or "pull_request" not in item]


class IssueList(BaseModel):
    total_count: int
    issues: list[Issue]


class CommentList(BaseModel):
    total_count: int
    comments: list[Comment]


class LabelList(BaseModel):
    total_count: int
    labels: list[Label]


async def repository_context(
    response: Response,
    owner: Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]+$")],
    repo: Annotated[str, Path(pattern=r"^[a-zA-Z0-9_.-]+$")],
) -> tuple[str, str]:
    if repo in (".", ".."):
        raise HTTPException(422, "Invalid repository name.")
    response.headers["Cache-Control"] = "no-store"
    _, token = await current_session()
    if not token:
        raise HTTPException(401, "Sign in to GitHub first.")
    return token, f"repos/{owner}/{repo}"


RepositoryContext = Annotated[tuple[str, str], Depends(repository_context)]


ItemT = TypeVar("ItemT")


async def collect(
    context: RepositoryContext, suffix: str, model: type[RootModel[list[ItemT]]], **filters: str
) -> list[ItemT]:
    token, base = context
    items: list[ItemT] = []
    async for batch in github_pages(token, f"{base}/{suffix}", model, **filters):
        items.extend(batch.root)
    return items


@router.get("/issues")
async def list_issues(context: RepositoryContext,
                      state: Literal["open", "closed", "all"] = "open") -> IssueList:
    """List issues with assigned labels and comment counts, excluding pull requests."""
    issues = await collect(context, "issues", IssuePage, state=state)
    return IssueList(total_count=len(issues), issues=issues)


@router.get("/issues/{issue_number}/comments")
async def list_comments(context: RepositoryContext,
                        issue_number: Annotated[int, Path(gt=0)]) -> CommentList:
    """Read the conversation for one issue by repository issue number."""
    comments = await collect(context, f"issues/{issue_number}/comments", RootModel[list[Comment]])
    return CommentList(total_count=len(comments), comments=comments)


@router.get("/labels")
async def list_labels(context: RepositoryContext) -> LabelList:
    """List repository labels, including those not assigned to an issue."""
    labels = await collect(context, "labels", RootModel[list[Label]])
    return LabelList(total_count=len(labels), labels=labels)
