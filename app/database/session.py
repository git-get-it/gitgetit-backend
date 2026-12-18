"""SQLite lifecycle and transactional sessions for the local desktop cache."""
import os
import sqlite3
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI
from sqlalchemy import URL, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import ConnectionPoolEntry

from app.database import v001, v002, v003, v004, v005, v006, v007, v008, v009, v010

MIGRATIONS = (
    v001.STATEMENTS, v002.STATEMENTS, v003.STATEMENTS,
    v004.STATEMENTS, v005.STATEMENTS, v006.STATEMENTS, v007.STATEMENTS, v008.STATEMENTS, v009.STATEMENTS, v010.STATEMENTS,
)


def default_path() -> Path:
    if sys.platform == "win32":
        root = Path(os.environ["LOCALAPPDATA"])
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return root / "IssueAutoTriage" / "cache.sqlite3"


def open_database(path: Path) -> Engine:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    engine = create_engine(URL.create("sqlite", database=str(path)), connect_args={"timeout": 10})

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: sqlite3.Connection, _: ConnectionPoolEntry) -> None:
        connection.execute("PRAGMA foreign_keys = ON")

    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            version = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
            if not 0 <= version <= len(MIGRATIONS):
                raise RuntimeError("Unsupported cache schema version")
            for number, statements in enumerate(MIGRATIONS[version:], start=version + 1):
                for statement in statements:
                    conn.exec_driver_sql(statement)
                conn.exec_driver_sql(f"PRAGMA user_version = {number}")
    except Exception:
        engine.dispose()
        raise
    return engine


@contextmanager
def transaction(engine: Engine):
    with Session(engine) as session, session.begin():
        yield session


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = open_database(default_path())
    app.state.db_engine = engine
    try:
        yield
    finally:
        engine.dispose()
