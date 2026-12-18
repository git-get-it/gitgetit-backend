"""Account-scoped GitHub cache. All GitHub identifiers are preserved."""
from datetime import UTC, datetime

from sqlalchemy import (CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint,
                        Index, UniqueConstraint)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            raise ValueError("Expected a timezone-aware timestamp")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    type_annotation_map = {datetime: UTCDateTime()}


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    login: Mapped[str]


class Repository(Base):
    __tablename__ = "repositories"
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True)
    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str]
    html_url: Mapped[str]
    private: Mapped[bool]
    archived: Mapped[bool]
    has_issues: Mapped[bool]
    last_synced_at: Mapped[datetime | None]


class RepoScoped:
    account_id: Mapped[int] = mapped_column(primary_key=True)
    repository_id: Mapped[int] = mapped_column(primary_key=True)


def repo_fk():
    return ForeignKeyConstraint(
        ["account_id", "repository_id"], ["repositories.account_id", "repositories.id"],
        ondelete="CASCADE",
    )


class Issue(RepoScoped, Base):
    __tablename__ = "issues"
    __table_args__ = (
        repo_fk(),
        UniqueConstraint("account_id", "repository_id", "number"),
        CheckConstraint("state IN ('open', 'closed')"),
        Index("ix_issues_state", "account_id", "repository_id", "state", "updated_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int]
    title: Mapped[str]
    body: Mapped[str | None]
    author_login: Mapped[str | None]
    html_url: Mapped[str]
    state: Mapped[str]
    comment_count: Mapped[int]
    metadata_json: Mapped[str] = mapped_column(server_default='{}')
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    closed_at: Mapped[datetime | None]


def issue_fk():
    return ForeignKeyConstraint(
        ["account_id", "repository_id", "issue_id"],
        ["issues.account_id", "issues.repository_id", "issues.id"], ondelete="CASCADE",
    )


class Comment(RepoScoped, Base):
    __tablename__ = "comments"
    __table_args__ = (issue_fk(), Index("ix_comments_issue", "account_id", "repository_id", "issue_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    issue_id: Mapped[int]
    author_login: Mapped[str | None]
    body: Mapped[str | None]
    html_url: Mapped[str]
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class Label(RepoScoped, Base):
    __tablename__ = "labels"
    __table_args__ = (repo_fk(),)
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    color: Mapped[str]
    description: Mapped[str | None]


class IssueLabel(RepoScoped, Base):
    __tablename__ = "issue_labels"
    __table_args__ = (
        issue_fk(),
        ForeignKeyConstraint(
            ["account_id", "repository_id", "label_id"],
            ["labels.account_id", "labels.repository_id", "labels.id"], ondelete="CASCADE",
        ),
    )
    issue_id: Mapped[int] = mapped_column(primary_key=True)
    label_id: Mapped[int] = mapped_column(primary_key=True)


class SavedClassification(RepoScoped, Base):
    __tablename__ = "classifications"
    __table_args__ = (
        issue_fk(),
        Index("ix_classifications_scope", "account_id", "repository_id", "issue_id"),
    )
    issue_id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    model: Mapped[str] = mapped_column(primary_key=True)
    input_hash: Mapped[str]
    classified_at: Mapped[datetime]
    result_json: Mapped[str]


class TriageJob(Base):
    __tablename__ = "triage_jobs"
    __table_args__ = (
        repo_fk(),
        Index("ix_triage_repo", "account_id", "repository_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(primary_key=True)
    account_id: Mapped[int]
    repository_id: Mapped[int]
    provider: Mapped[str] = mapped_column(server_default="ollama")
    model: Mapped[str]
    issue_state: Mapped[str]
    force: Mapped[bool]
    status: Mapped[str]
    created_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    retry_of: Mapped[str | None]
    error: Mapped[str | None]


class TriageItem(Base):
    report_json: Mapped[str | None]
    __tablename__ = "triage_items"
    job_id: Mapped[str] = mapped_column(ForeignKey("triage_jobs.id", ondelete="CASCADE"),
                                        primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True)
    issue_id: Mapped[int]
    status: Mapped[str]
    error: Mapped[str | None]


class IssueEmbedding(RepoScoped, Base):
    __tablename__ = "issue_embeddings"
    __table_args__ = (
        issue_fk(),
        Index("ix_embeddings_scope", "account_id", "repository_id", "provider", "model"),
    )
    issue_id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(primary_key=True)
    model: Mapped[str] = mapped_column(primary_key=True)
    revision: Mapped[str]
    input_hash: Mapped[str]
    vector: Mapped[bytes]
    embedded_at: Mapped[datetime]


class EmbeddingPreference(Base):
    __tablename__ = "embedding_preferences"
    # A verified GitHub session can exist before synchronization creates an Account.
    account_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    provider: Mapped[str]
    model: Mapped[str]


class IssueAction(Base):
    __tablename__ = "issue_actions"
    __table_args__ = (repo_fk(), Index("ix_actions_scope", "account_id", "repository_id", "confirmed_at"))
    id: Mapped[str] = mapped_column(primary_key=True)
    account_id: Mapped[int]
    repository_id: Mapped[int]
    created_at: Mapped[datetime]
    confirmed_at: Mapped[datetime | None]
    plan: Mapped[str]
    outcomes: Mapped[str]


class RepositoryPreference(RepoScoped, Base):
    __tablename__ = "repository_preferences"
    __table_args__ = (repo_fk(),)
    name: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]
