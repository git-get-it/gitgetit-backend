"""Apply a complete GitHub snapshot in one transaction after all network I/O."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypeGuard, TypedDict

from sqlalchemy import Engine, Table, delete, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session
from sqlalchemy.sql import FromClause

from app.database.models import Account, Base, Comment, Issue, IssueLabel, Label, Repository
from app.database.session import transaction


if TYPE_CHECKING:
    from app.github.client import GitHubProfile
    from app.github.repositories import Repository as GitHubRepository


class ContentRow(TypedDict):
    id: int
    html_url: str
    body: str | None
    author_login: str | None
    created_at: datetime
    updated_at: datetime


class IssueRow(ContentRow):
    number: int
    title: str
    state: str
    closed_at: datetime | None
    comment_count: int
    metadata_json: str


class CommentRow(ContentRow):
    issue_id: int


class LabelRow(TypedDict):
    id: int
    name: str
    color: str
    description: str | None


def is_mapped_table(table: FromClause) -> TypeGuard[Table]:
    # Preserve SQLAlchemy's default column collection type when narrowing FromClause.
    return isinstance(table, Table)


def upsert(db: Session, model: type[Base], rows: list[dict[str, object]]) -> None:
    if not rows:
        return
    table = model.__table__
    if not is_mapped_table(table):
        raise TypeError("Sync requires a mapped table.")
    stmt = insert(table)
    changes = {c.name: stmt.excluded[c.name] for c in table.columns if not c.primary_key}
    if changes:
        stmt = stmt.on_conflict_do_update(index_elements=list(table.primary_key), set_=changes)
    else:
        stmt = stmt.on_conflict_do_nothing()
    db.execute(stmt, rows)


def save_snapshot(
    engine: Engine,
    profile: GitHubProfile,
    repo: GitHubRepository,
    issues: dict[int, IssueRow],
    labels: dict[int, LabelRow],
    comments: dict[int, CommentRow],
    links: set[tuple[int, int]],
) -> datetime:
    scope = {"account_id": profile.id, "repository_id": repo.id}
    with transaction(engine) as db:
        upsert(db, Account, [{"id": profile.id, "login": profile.login}])
        synced_at = datetime.now(UTC)
        upsert(db, Repository, [dict(account_id=profile.id, last_synced_at=synced_at,
                                     **repo.model_dump(include={"id", "full_name", "html_url", "private", "archived", "has_issues"}))])

        # Only reconcile this account and repository. Removed issues cascade to comments.
        db.execute(delete(IssueLabel).filter_by(**scope))
        for model, rows in ((Issue, issues), (Label, labels), (Comment, comments)):
            existing = set(db.scalars(select(model.id).filter_by(**scope)))
            removed = list(existing - rows.keys())
            for start in range(0, len(removed), 500):
                db.execute(delete(model).filter_by(**scope).where(
                    model.id.in_(removed[start:start + 500])))
            upsert(db, model, [{**scope, **row} for row in rows.values()])
        upsert(db, IssueLabel, [dict(**scope, issue_id=i, label_id=l) for i, l in links])
    return synced_at
