"""Read the signed-in user's last local snapshot without any GitHub requests."""
import time
from collections import defaultdict
from datetime import datetime
from typing import Annotated, Literal, TypedDict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import credentials
from app.auth.github import session_lock, vault_call
from app.database import models as db
from app.github.issues import Author, Comment, CommentList, Issue, IssueList, Label, LabelList, Metadata

router = APIRouter()


async def account(response: Response) -> int:
    response.headers["Cache-Control"] = "no-store"
    return await active_account_id()


async def active_account_id() -> int:
    async with session_lock:
        record = await vault_call(credentials.load)
    if not record or time.time() >= record.get("expires_at", float("inf")):
        raise HTTPException(401, "Restore your GitHub session before reading cached data.")
    account_id = record.get("account_id")
    if not account_id:
        raise HTTPException(409, "Verify your account once with GET /auth/github/me or sync.")
    return account_id


def read_session(request: Request):
    with Session(request.app.state.db_engine) as session:
        # Keep multi-query reads on one SQLite snapshot during concurrent syncs.
        session.connection().exec_driver_sql("BEGIN")
        yield session


Database = Annotated[Session, Depends(read_session)]
Account = Annotated[int, Depends(account)]


class RepositoryScope(TypedDict):
    account_id: int
    repository_id: int


def repo_scope(repository_id: int, account_id: Account, session: Database) -> RepositoryScope:
    scope = RepositoryScope(account_id=account_id, repository_id=repository_id)
    if session.get(db.Repository, {"account_id": account_id, "id": repository_id}) is None:
        raise HTTPException(404, "Repository not cached. Sync it first.")
    return scope


Scope = Annotated[RepositoryScope, Depends(repo_scope)]


class CachedRepository(BaseModel):
    id: int
    full_name: str
    private: bool
    archived: bool
    html_url: str
    has_issues: bool
    last_synced_at: datetime | None


class CachedRepositories(BaseModel):
    total_count: int
    repositories: list[CachedRepository]


@router.get("/repositories")
def repositories(account_id: Account, session: Database) -> CachedRepositories:
    query = select(db.Repository).filter_by(account_id=account_id).order_by(db.Repository.full_name)
    rows = [CachedRepository.model_validate(r, from_attributes=True) for r in session.scalars(query)]
    return CachedRepositories(total_count=len(rows), repositories=rows)


class CachedContent(TypedDict):
    id: int
    html_url: str
    body: str | None
    user: Author | None
    created_at: datetime
    updated_at: datetime


def content(row: db.Issue | db.Comment) -> CachedContent:
    login = row.author_login
    return {
        "id": row.id,
        "html_url": row.html_url,
        "body": row.body,
        "user": Author.model_validate({"login": login}) if login else None,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


@router.get("/repositories/{repository_id}/issues")
def issues(scope: Scope, session: Database,
           state: Literal["all", "open", "closed"] = "all") -> IssueList:
    query = select(db.Issue).filter_by(**scope)
    if state != "all":
        query = query.where(db.Issue.state == state)
    labels: defaultdict[int, list[Label | str]] = defaultdict(list)
    links = (select(db.IssueLabel.issue_id, db.Label).select_from(db.IssueLabel)
             .join(db.Label)
             .where(db.IssueLabel.account_id == scope["account_id"],
                    db.IssueLabel.repository_id == scope["repository_id"])
             .order_by(db.Label.name))
    for issue_id, label in session.execute(links):
        labels[issue_id].append(Label.model_validate(label, from_attributes=True))
    items = [
        Issue(**Metadata.model_validate_json(row.metadata_json).model_dump(), **content(row), number=row.number, title=row.title, state=row.state,
              closed_at=row.closed_at, comments=row.comment_count, labels=labels[row.id])
        for row in session.scalars(query.order_by(db.Issue.number.desc()))
    ]
    return IssueList(total_count=len(items), issues=items)


@router.get("/repositories/{repository_id}/labels")
def labels(scope: Scope, session: Database) -> LabelList:
    query = select(db.Label).filter_by(**scope).order_by(db.Label.name)
    items = [Label.model_validate(row, from_attributes=True) for row in session.scalars(query)]
    return LabelList(total_count=len(items), labels=items)


@router.get("/repositories/{repository_id}/issues/{issue_number}/comments")
def comments(issue_number: int, scope: Scope, session: Database) -> CommentList:
    issue_id = session.scalar(select(db.Issue.id).filter_by(**scope, number=issue_number))
    if issue_id is None:
        raise HTTPException(404, "Issue not cached.")
    query = select(db.Comment).filter_by(**scope, issue_id=issue_id)
    items = [Comment(**content(row)) for row in session.scalars(
        query.order_by(db.Comment.created_at, db.Comment.id))]
    return CommentList(total_count=len(items), comments=items)
