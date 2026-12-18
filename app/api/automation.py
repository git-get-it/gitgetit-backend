"""Desktop polling for explicitly enabled repository schedules."""
import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal, Self

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, RootModel, model_validator
from sqlalchemy import Engine, delete, select

from app.api.cache import Database, RepositoryScope, Scope, active_account_id
from app.api.classification import Consent
from app.api.webhooks import Inbox
from app.api.rules import Attempt, Match, Rule, apply_rules, matches
from app.api.triage import BatchRequest, enqueue
from app.auth.github import current_session, verified_profile
from app.database import triage
from app.database.models import Comment, Issue, IssueLabel, Label, Repository, RepositoryPreference
from app.database.session import transaction
from app.database.sync import upsert
from app.github.issues import Comment as Reply, IssuePage, Label as Tag, Metadata, collect
from app.github.repositories import accessible_repositories
from app.github.sync import active_syncs, content, full_sync

router = APIRouter(prefix="/repositories/{repository_id}/automation")


class Schedule(BaseModel,extra="forbid"):
    realtime: bool = Field(False, strict=True)
    enabled: bool = Field(False, strict=True)
    rules: list[Rule] = Field(default_factory=list, max_length=20)
    max_actions: int = Field(default=5, ge=1, le=25)
    confirm_automatic_writes: Consent | None = None

    @model_validator(mode="after")
    def check_rules(self) -> Self:
        if self.rules and self.enabled and not self.confirm_automatic_writes:
            raise ValueError("Scheduled GitHub writes require explicit confirmation.")
        if len({r.name for r in self.rules}) != len(self.rules):
            raise ValueError("Rule names must be unique.")
        return self

    interval_minutes: int = Field(default=15,ge=5,le=1440)
    classify: BatchRequest | None = None
    state: Literal["open","closed","all"] = "open"


class Progress(BaseModel):
    settings: Schedule
    last_run: datetime | None = None
    last_full: datetime | None = None
    error: str | None = None
    job_id: str | None = None


@router.get("")
def settings(scope: Scope, session: Database) -> Progress:
    row = session.get(RepositoryPreference,{**scope,"name":"automation"})
    return Progress.model_validate_json(row.value) if row else Progress(settings=Schedule())


@router.post("/preview")
def preview(scope: Scope, session: Database, body: Schedule) -> list[Match]:
    """Show eligible actions without saving settings or changing GitHub. Omit enabled."""
    return matches(session, scope, body.rules, body.max_actions)


@router.get("/review")
def review(scope: Scope, session: Database) -> list[Match]:
    """Preview state changes for manual approval through the issue actions API."""
    schedule = settings(scope, session).settings
    if not schedule.enabled:
        return []
    rules = [rule for rule in schedule.rules if rule.action in ("close", "reopen")]
    return matches(session, scope, rules, schedule.max_actions)


@router.get("/attempts")
def attempts(scope: Scope, session: Database) -> list[Attempt]:
    rows = session.scalars(select(RepositoryPreference.value).filter_by(**scope).where(
        RepositoryPreference.name.startswith("attempt:")))
    return sorted((Attempt.model_validate_json(value) for value in rows),
                  key=lambda item: item.started_at, reverse=True)


@router.put("")
def configure(scope: Scope, session: Database, request: Request, body: Schedule) -> Progress:
    session.close()
    progress = Progress(settings=body)
    with transaction(request.app.state.db_engine) as db:
        db.merge(RepositoryPreference(**scope,name="automation",value=progress.model_dump_json()))
    return progress


async def incremental(engine: Engine, account: int, repo: int, context: tuple[str,str], since: datetime) -> None:
    key = (account,repo)
    if key in active_syncs:
        raise HTTPException(409,"Repository busy.")
    active_syncs.add(key)
    try:
        changed = await collect(context,"issues",IssuePage,state="all",
                                since=(since-timedelta(minutes=2)).isoformat())
        if not changed:
            return
        labels = await collect(context,"labels",RootModel[list[Tag]])
        by_name = {label.name.casefold():label.id for label in labels}
        replies: dict[int,list[Reply]] = {}
        for issue in changed:
            replies[issue.id] = await collect(context,f"issues/{issue.number}/comments",RootModel[list[Reply]]) if issue.comments else []
            if len(replies[issue.id]) != issue.comments:
                raise HTTPException(409,"Comments changed during sync.")
        def save() -> None:
            scope = dict(account_id=account,repository_id=repo)
            with transaction(engine) as db:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                upsert(db,Label,[dict(**scope,**label.model_dump()) for label in labels])
                for issue in changed:
                    upsert(db,Issue,[dict(**scope,**content(issue),number=issue.number,title=issue.title,
                        state=issue.state,closed_at=issue.closed_at,comment_count=issue.comments,
                        metadata_json=issue.model_dump_json(include=set(Metadata.model_fields)))])
                    db.execute(delete(Comment).filter_by(**scope,issue_id=issue.id))
                    db.execute(delete(IssueLabel).filter_by(**scope,issue_id=issue.id))
                    upsert(db,Comment,[dict(**scope,issue_id=issue.id,**content(c)) for c in replies[issue.id]])
                    upsert(db,IssueLabel,[dict(**scope,issue_id=issue.id,
                        label_id=by_name[tag.casefold()] if isinstance(tag,str) else tag.id) for tag in issue.labels])
        await asyncio.to_thread(save)
    finally:
        active_syncs.discard(key)


async def after_sync(app: FastAPI, account: int, repo: int, progress: Progress) -> None:
    options = progress.settings
    if options.enabled and options.classify:
        model = options.classify
        job = await enqueue(
            app.state.triage,
            account,
            repo,
            triage.JobOptions(model.provider, model.model, options.state, False),
            model,
        )
        progress.job_id = job.job_id


async def manual_triage(app: FastAPI, account: int, repo: int) -> None:
    with transaction(app.state.db_engine) as db:
        row = db.get(RepositoryPreference, {"account_id": account, "repository_id": repo, "name": "automation"})
        if not row:
            return
        raw = row.value
    progress = Progress.model_validate_json(raw)
    if not progress.settings.enabled or not progress.settings.classify:
        return
    try:
        await after_sync(app,account,repo,progress)
        progress.error = None
    except HTTPException as exc:
        progress.error = str(exc.detail)
    with transaction(app.state.db_engine) as db:
        row = db.get(RepositoryPreference, {"account_id": account, "repository_id": repo, "name": "automation"})
        if row and row.value == raw:
            row.value = progress.model_dump_json()


def due(engine: Engine, account: int, events: frozenset[int] = frozenset()) -> list[tuple[int,str,str]]:
    now = datetime.now(UTC)
    result: list[tuple[int,str,str]] = []
    with transaction(engine) as db:
        for row in db.scalars(select(RepositoryPreference).filter_by(account_id=account,name="automation")):
            progress = Progress.model_validate_json(row.value)
            triggered = progress.settings.realtime and row.repository_id in events
            if not progress.settings.enabled or (not triggered and progress.last_run and
                progress.last_run+timedelta(minutes=progress.settings.interval_minutes)>now):
                continue
            repo = db.get_one(Repository,(account,row.repository_id))
            result.append((row.repository_id,repo.full_name,row.value))
    return result


async def tick(app: FastAPI, events: frozenset[int] = frozenset()) -> None:
    engine: Engine = app.state.db_engine
    account = await active_account_id()
    for repo,name,raw in await asyncio.to_thread(due,engine,account,events):
        progress = Progress.model_validate_json(raw)
        start = datetime.now(UTC)
        try:
            _,token = await current_session()
            if not token or (await verified_profile(token)).id != account:
                return
            repos = await accessible_repositories(token)
            if not any(r.id==repo and r.full_name==name and r.has_issues for r in repos):
                raise HTTPException(403,"Repository inaccessible.")
            context = (token,"repos/"+name)
            # Full snapshots reconcile deleted issues and label-only edits too.
            if ((repo in events and progress.settings.realtime) or not progress.last_run
                    or not progress.last_full or progress.error or start-progress.last_full >= timedelta(days=1)):
                await full_sync(app,context,expected=(account,repo))
                progress.last_full = start
            else:
                await incremental(engine,account,repo,context,progress.last_run)
            progress.error = None
            with transaction(engine) as db:
                if db.get_one(RepositoryPreference, {"account_id": account, "repository_id": repo, "name": "automation"}).value != raw:
                    continue
            scope = RepositoryScope(account_id=account, repository_id=repo)
            await apply_rules(engine, scope, name, raw, progress.settings.rules, progress.settings.max_actions)
            with transaction(engine) as db:
                if db.get_one(RepositoryPreference, {"account_id": account, "repository_id": repo, "name": "automation"}).value != raw:
                    continue
            await after_sync(app,account,repo,progress)
        except Exception as exc:
            progress.error = str(exc.detail) if isinstance(exc,HTTPException) else "Scheduled refresh failed."
        progress.last_run = start
        with transaction(engine) as db:
            row = db.get(RepositoryPreference, {"account_id": account, "repository_id": repo, "name": "automation"})
            if row and row.value == raw:
                row.value = progress.model_dump_json()


@asynccontextmanager
async def scheduler(app: FastAPI) -> AsyncGenerator[None,None]:
    inbox = Inbox()
    app.state.webhooks = inbox

    async def loop() -> None:
        while True:
            try:
                await asyncio.wait_for(inbox.ready.wait(), timeout=30)
            except TimeoutError:
                pass
            if inbox.ready.is_set():
                await asyncio.sleep(1)  # Combine bursts without delaying later arrivals indefinitely.
            events = inbox.drain()
            try:
                await tick(app, events)
            except Exception:
                continue
    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task,return_exceptions=True)
