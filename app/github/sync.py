"""Manual full synchronization of one accessible repository."""
import asyncio
from collections import Counter
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, FastAPI
from pydantic import BaseModel, RootModel
from sqlalchemy.exc import SQLAlchemyError

from app.database.sync import CommentRow, ContentRow, IssueRow, LabelRow, save_snapshot
from app.auth.github import verified_profile
from app.github.issues import Comment, IssuePage, Label, Metadata, RepositoryContext, collect
from app.github.repositories import accessible_repositories

router = APIRouter(prefix="/repos/{owner}/{repo}")
active_syncs: set[tuple[int, int]] = set()


class RepositoryComment(Comment):
    issue_url: str


class SyncResult(BaseModel):
    repository: str
    issues: int
    labels: int
    comments: int
    last_synced_at: datetime


def content(item: Comment) -> ContentRow:
    return ContentRow(
        id=item.id, html_url=item.html_url, body=item.body,
        author_login=item.user.login if item.user else None,
        created_at=item.created_at, updated_at=item.updated_at,
    )


async def snapshot(context: RepositoryContext) -> tuple[
    dict[int, IssueRow], dict[int, LabelRow], dict[int, CommentRow], set[tuple[int, int]]
]:
    issues: dict[int, IssueRow] = {}
    labels: dict[int, LabelRow] = {}
    comments: dict[int, CommentRow] = {}
    links: set[tuple[int, int]] = set()
    for label in await collect(context, "labels", RootModel[list[Label]]):
        labels[label.id] = LabelRow(
            id=label.id, name=label.name, color=label.color, description=label.description,
        )
    names = {label["name"].casefold(): key for key, label in labels.items()}
    by_number: dict[int, int] = {}
    for issue in await collect(context, "issues", IssuePage, state="all"):
        if issue.id in issues or issue.number in by_number:
            raise HTTPException(409, "Issue list changed during pagination. Retry sync.")
        by_number[issue.number] = issue.id
        issues[issue.id] = IssueRow(
            **content(issue), number=issue.number, title=issue.title,
            state=issue.state, closed_at=issue.closed_at, comment_count=issue.comments,
            metadata_json=issue.model_dump_json(include=set(Metadata.model_fields)),
        )
        for label in issue.labels:
            key = names.get(label.casefold()) if isinstance(label, str) else label.id
            if key is None or key not in labels:
                raise HTTPException(409, "Issue labels changed during sync. Retry.")
            links.add((issue.id, key))

    if any(row["comment_count"] for row in issues.values()):
        # Repository-wide pagination avoids one request per conversation.
        for comment in await collect(context, "issues/comments", RootModel[list[RepositoryComment]]):
            number = comment.issue_url.rsplit("/", 1)[-1]
            if not number.isdecimal():
                raise HTTPException(502, "Invalid GitHub comment issue URL.")
            issue_id = by_number.get(int(number))
            if issue_id is not None:  # Ignore conversations on pull requests.
                comments[comment.id] = CommentRow(**content(comment), issue_id=issue_id)
        counts = Counter(row["issue_id"] for row in comments.values())
        if any(counts[key] != row["comment_count"] for key, row in issues.items()):
            raise HTTPException(409, "Incomplete issue conversations. Retry synchronization.")
    return issues, labels, comments, links


@router.post("/sync")
async def sync_repository(request: Request, context: RepositoryContext) -> SyncResult:
    """Refresh the local cache for one repository. No writes to GitHub."""
    return await full_sync(request.app, context, manual=True)


async def full_sync(app: FastAPI, context: RepositoryContext, *, manual: bool = False,
                    expected: tuple[int, int] | None = None) -> SyncResult:
    token, path = context
    profile = await verified_profile(token)
    name = path.removeprefix("repos/").casefold()
    repos = await accessible_repositories(token)
    repo = next((r for r in repos if r.full_name.casefold() == name), None)
    if repo is None:
        raise HTTPException(404, "Repository unavailable through this GitHub App.")
    if getattr(repo, "app_issues_permission", None) == "none":
        raise HTTPException(403, "Grant the GitHub App Issues read access before syncing.")
    if not repo.has_issues:
        raise HTTPException(409, "Issues are disabled for this repository.")
    key = (profile.id, repo.id)
    if expected and key != expected:
        raise HTTPException(409, "Repository or account changed.")
    if key in active_syncs:
        raise HTTPException(409, "Repository sync already running.")
    active_syncs.add(key)
    try:
        issues, labels, comments, links = await snapshot(context)
        synced = await asyncio.to_thread(save_snapshot, app.state.db_engine,
                                         profile, repo, issues, labels, comments, links)
    except SQLAlchemyError:
        raise HTTPException(500, "Could not save repository. Sync rolled back.") from None
    finally:
        active_syncs.discard(key)
    if manual:
        from app.api.automation import manual_triage
        await manual_triage(app, profile.id, repo.id)
    return SyncResult(repository=repo.full_name, issues=len(issues), labels=len(labels),
                      comments=len(comments), last_synced_at=synced)
