"""Temporary SQLite cache for classification endpoint tests."""
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from sqlalchemy import Engine, insert

from app.ai.provider import IssueContent
from app.database.models import Account, Comment, Issue, Repository
from app.database.session import open_database, transaction
from app.main import app


def seed(engine: Engine, issue: IssueContent, account_id: int = 1, repository_id: int = 42) -> None:
    now = datetime.now(UTC)
    scope = {"account_id": account_id, "repository_id": repository_id}
    with transaction(engine) as db:
        db.merge(Account(id=account_id, login="demo"))
        db.flush()
        db.add(Repository(account_id=account_id, id=repository_id, full_name="demo/test",
                          html_url="", private=True, archived=False, has_issues=True))
        db.flush()
        # Migration fixtures also target old schemas without new server defaults.
        db.execute(insert(Issue).values(**scope, id=3, number=1, title=issue["title"], body=issue["body"],
                     html_url="", state="open", comment_count=len(issue["comments"]),
                     created_at=now, updated_at=now))
        db.flush()
        for index, text in enumerate(issue["comments"], 1):
            db.add(Comment(**scope, id=index, issue_id=3, html_url="", body=text,
                           created_at=now, updated_at=now))


def cached_issue(test: TestCase, issue: IssueContent) -> Engine:
    temp = test.enterContext(tempfile.TemporaryDirectory())
    engine = open_database(Path(temp) / "test.sqlite3")
    test.addCleanup(engine.dispose)
    test.enterContext(patch.object(app.state, "db_engine", engine, create=True))
    test.enterContext(patch("app.auth.credentials.load", return_value={"account_id": 1}))
    seed(engine, issue)
    return engine
