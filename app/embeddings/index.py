"""Read and commit a repository index without holding a database lock during inference."""
import hashlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.api.cache import RepositoryScope
from app.database.models import Comment, Issue, IssueEmbedding
from app.database.session import transaction
from app.database.sync import upsert
from app.embeddings.vectors import normalize


class SnapshotChanged(Exception):
    pass


@dataclass(frozen=True)
class Document:
    id: int
    number: int
    title: str
    state: str
    html_url: str
    text: str
    digest: str


@dataclass(frozen=True)
class Snapshot:
    documents: list[Document]
    vectors: dict[int, bytes]


def documents(db: Session, scope: RepositoryScope) -> list[Document]:
    comments: defaultdict[int, list[str]] = defaultdict(list)
    query = select(Comment.issue_id, Comment.body).filter_by(**scope).order_by(
        Comment.issue_id, Comment.created_at, Comment.id)
    for issue_id, body in db.execute(query):
        if body:
            comments[issue_id].append(body)
    result: list[Document] = []
    for issue in db.scalars(select(Issue).filter_by(**scope).order_by(Issue.number)):
        fields = [issue.title, issue.body or "", *comments[issue.id]]
        text = "\n\n".join(part for value in fields if (part := normalize(value)))
        digest = hashlib.sha256(text.encode()).hexdigest()
        result.append(Document(issue.id, issue.number, issue.title, issue.state, issue.html_url,
                               text, digest))
    return result


def snapshot(engine: Engine, scope: RepositoryScope, provider: str, model: str,
             revision: str, force: bool) -> Snapshot:
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN")
        docs = documents(db, scope)
        valid: dict[int, bytes] = {}
        if not force:
            hashes = {doc.id: doc.digest for doc in docs}
            rows = db.scalars(select(IssueEmbedding).filter_by(
                **scope, provider=provider, model=model, revision=revision))
            for row in rows:
                if hashes.get(row.issue_id) == row.input_hash:
                    valid[row.issue_id] = row.vector
        return Snapshot(docs, valid)


def commit(engine: Engine, scope: RepositoryScope, provider: str, model: str,
           revision: str, docs: list[Document], generated: dict[int, bytes]) -> None:
    now = datetime.now(UTC)
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if documents(db, scope) != docs:
            raise SnapshotChanged
        rows: list[dict[str, object]] = [
            {**scope, "issue_id": doc.id, "provider": provider, "model": model,
             "revision": revision, "input_hash": doc.digest, "vector": generated[doc.id],
             "embedded_at": now}
            for doc in docs if doc.id in generated
        ]
        upsert(db, IssueEmbedding, rows)
