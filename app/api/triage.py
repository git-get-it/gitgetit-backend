"""Single-process desktop queue for repository-wide classification."""
import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Query, Request
from pydantic import Field
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.ai.classification import Classification
from app.ai.provider import ProviderError
from app.api.cache import Account, Database, Scope, RepositoryScope, active_account_id
from app.api.classification import (
    ClaudeRequest, ClassificationRequest, GeminiRequest, IssueSource,
    LocalUnavailable, OllamaRequest, OpenRouterRequest, load_source,
    persist_result, run_provider, combine, duplicate_snapshot, TriageReport,
)
from app.database import triage as jobs
from app.database.models import Issue, TriageItem, TriageJob
from app.database.session import transaction

router = APIRouter(prefix="/repositories/{repository_id}/triage/jobs")
logger = logging.getLogger(__name__)


class OpenAIBatchRequest(ClassificationRequest):
    """Confirm permission to send the selected issues to OpenAI. Usage may incur charges."""
    provider: Literal["openai"] = Field(...)


CLOUD_NAMES = {
    "openai": "OpenAI",
    "gemini": "Gemini",
    "claude": "Claude",
    "openrouter": "OpenRouter",
}

BatchRequest = Annotated[
    OllamaRequest | OpenAIBatchRequest | GeminiRequest | ClaudeRequest | OpenRouterRequest,
    Field(discriminator="provider"),
]


def prepare(engine: Engine, scope: RepositoryScope, job: jobs.JobSummary,
            body: BatchRequest, number: int, issue_id: int) -> IssueSource | None:
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN")
        if db.scalar(select(TriageJob.status).filter_by(id=job.job_id)) != "running":
            return None
        issue = db.get(Issue, {**scope, "id": issue_id})
        if (issue is None or issue.number != number or
                (job.issue_state != "all" and issue.state != job.issue_state)):
            raise HTTPException(409, "Issue removed, renumbered or outside the selected state.")
        return load_source(number, body, scope, db, job.force)


def record_item(engine: Engine, job_id: str, number: int, status: str,
                error: str | None = None, classified: tuple[IssueSource, Classification] | None = None,
                report: TriageReport | None = None) -> None:
    # A crash must never leave a committed prediction with a pending work item.
    with transaction(engine) as db:
        if classified is not None:
            persist_result(db, *classified)
        db.execute(update(TriageItem).filter_by(job_id=job_id, number=number)
                   .values(status=status, error=error, report_json=report.model_dump_json() if report else None))


class TriageQueue:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.waiting: asyncio.Queue[tuple[int, jobs.JobSummary, BatchRequest]] = asyncio.Queue()
        self.stopping = False
        self.busy = False
        self.inference: asyncio.Task[Classification] | None = None

    async def run(self) -> None:
        while not self.stopping:
            account_id, job, body = await self.waiting.get()
            self.busy = True
            try:
                try:
                    error = await self.process(account_id, job, body)
                except Exception as exc:
                    logger.error("Triage job %s stopped (%s)", job.job_id, type(exc).__name__)
                    error = "Background processing failed. Retry unfinished issues."
                if not self.stopping:
                    await asyncio.to_thread(jobs.finish_job, self.engine, job.job_id, error)
            except SQLAlchemyError:
                logger.error("Could not finalize triage job %s", job.job_id)
            finally:
                self.busy = False
                self.waiting.task_done()

    async def process(self, account_id: int, job: jobs.JobSummary, body: BatchRequest) -> str | None:
        scope: RepositoryScope = {"account_id": account_id, "repository_id": job.repository_id}
        targets = await asyncio.to_thread(jobs.begin_job, self.engine, job.job_id)
        snapshot = await duplicate_snapshot(self.engine, scope) if targets else None
        for number, issue_id in targets:
            if self.stopping:
                break
            try:
                if await active_account_id() != account_id:
                    return "GitHub account changed. Sign back in to retry."
            except HTTPException:
                return "GitHub session unavailable. Verify the account and retry."

            try:
                source = await asyncio.to_thread(prepare, self.engine, scope, job, body, number, issue_id)
                if source is None or self.stopping:
                    break
                if source.cached is not None:
                    result = source.cached
                else:
                    task = asyncio.create_task(run_provider(body, account_id, source.data))
                    self.inference = task
                    try:
                        result = await task
                    except HTTPException as exc:
                        # Do not fan a configuration problem or quota limit out across the batch.
                        if body.provider in CLOUD_NAMES:
                            name = CLOUD_NAMES[body.provider]
                            return {
                                409: f"{name} credentials unavailable for this account.",
                                429: f"{name} usage limit reached. Check quota before retrying.",
                                503: "Credential vault unavailable.",
                            }.get(exc.status_code, f"{name} request failed. Check the model and service.")
                        if exc.status_code == 409 or isinstance(exc, LocalUnavailable):
                            return "Local model or server unavailable. Check Ollama before retrying."
                        raise ProviderError("Local classification failed.") from None
                    finally:
                        self.inference = None
                report = await asyncio.to_thread(combine, source, result, snapshot)
                cached = source.cached is not None
                await asyncio.to_thread(record_item, self.engine, job.job_id, number,
                                        "cached" if cached else "classified",
                                        classified=None if cached else (source, result), report=report)
                continue
            except ProviderError:
                detail = "Local classification failed."
            except HTTPException as exc:
                detail = str(exc.detail)
            await asyncio.to_thread(record_item, self.engine, job.job_id, number, "failed", detail)
        return None


@asynccontextmanager
async def worker(app: FastAPI) -> AsyncGenerator[None, None]:
    queue = TriageQueue(app.state.db_engine)
    await asyncio.to_thread(jobs.interrupt_jobs, queue.engine)
    app.state.triage = queue
    task = asyncio.create_task(queue.run())
    try:
        yield
    finally:
        queue.stopping = True
        if queue.inference is not None:
            queue.inference.cancel()
        elif not queue.busy:
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(jobs.interrupt_jobs, queue.engine)


def get_queue(request: Request) -> TriageQueue:
    return request.app.state.triage


Queue = Annotated[TriageQueue, Depends(get_queue)]


async def enqueue(queue: TriageQueue, account_id: int, repository_id: int,
                  options: jobs.JobOptions | jobs.Retry, body: BatchRequest | None) -> jobs.JobSummary:
    try:
        job = await asyncio.to_thread(jobs.create_job, queue.engine, account_id, repository_id,
                                      options)
    except jobs.JobNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except jobs.JobConflict as exc:
        raise HTTPException(409, str(exc)) from None
    # Only local retries may omit a body. Never manufacture approval from a saved job.
    if body is None:
        body = OllamaRequest(provider="ollama", model=job.model)
    queue.waiting.put_nowait((account_id, job, body))
    return job


@router.post("", status_code=202)
async def start(
    repository_id: int, account_id: Account, queue: Queue,
    body: Annotated[BatchRequest, Body(openapi_examples={
        "ollama": {"summary": "Ollama (local)", "value": {"provider": "ollama", "model": "deepseek-r1:7b"}},
        "openai": {"summary": "OpenAI (external, may incur charges)", "value": {
            "provider": "openai", "model": "gpt-4o-mini", "confirm_send_to_openai": False,
        }},
        "gemini": {"summary": "Gemini (external, may incur charges)", "value": {
            "provider": "gemini", "model": "gemini-3.5-flash-lite", "confirm_send_to_gemini": False,
        }},
        "claude": {"summary": "Claude (external, may incur charges)", "value": {
            "provider": "claude", "model": "claude-haiku-5-5", "confirm_send_to_claude": False,
        }},
        "openrouter": {"summary": "OpenRouter (external, may incur charges)", "value": {
            "provider": "openrouter", "model": "openrouter/free", "confirm_send_to_openrouter": False,
        }},
    })],
    state: Literal["open", "closed", "all"] = "open", force: bool = False,
) -> jobs.JobSummary:
    """Select a provider and model for this batch. Sync separately to fetch new issues.

    External providers (OpenAI, Gemini, Claude, OpenRouter) require their explicit
    confirm_send_to_<provider>=true flag to send uncached titles, bodies and comments
    for the selected issues. Force bypasses the cache. Charges may apply.
    """
    options = jobs.JobOptions(body.provider, body.model, state, force)
    return await enqueue(queue, account_id, repository_id, options, body)


@router.get("")
def history(scope: Scope, session: Database,
            limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[jobs.JobSummary]:
    query = select(TriageJob).filter_by(**scope).order_by(TriageJob.created_at.desc()).limit(limit)
    return [jobs.summary(session, job) for job in session.scalars(query)]


@router.get("/{job_id}")
def progress(job_id: str, scope: Scope, session: Database) -> jobs.JobDetails:
    try:
        job = jobs.find_job(session, scope["account_id"], scope["repository_id"], job_id)
    except jobs.JobNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    failed = session.scalars(select(TriageItem).filter_by(job_id=job_id, status="failed")
                              .order_by(TriageItem.number))
    return jobs.JobDetails(**jobs.summary(session, job).model_dump(),
                           failures=[jobs.Failure(issue_number=i.number, error=i.error) for i in failed])


@router.get("/{job_id}/results")
def results(job_id: str, scope: Scope, session: Database,
            offset: Annotated[int, Query(ge=0)] = 0,
            limit: Annotated[int, Query(ge=1, le=100)] = 50) -> list[TriageReport]:
    """Historical reports for classified and cached items. See job details for failures."""
    try:
        jobs.find_job(session, scope["account_id"], scope["repository_id"], job_id)
    except jobs.JobNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    rows = session.scalars(select(TriageItem.report_json).filter_by(job_id=job_id)
                           .where(TriageItem.report_json.is_not(None))
                           .order_by(TriageItem.number).offset(offset).limit(limit))
    return [TriageReport.model_validate_json(row) for row in rows if row is not None]


@router.post("/{job_id}/cancel", status_code=202)
async def cancel(repository_id: int, job_id: str, account_id: Account, queue: Queue) -> jobs.JobSummary:
    """Stop after the current issue. Already saved classifications remain available."""
    try:
        return await asyncio.to_thread(jobs.cancel_job, queue.engine, account_id, repository_id, job_id)
    except jobs.JobNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except jobs.JobConflict as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{job_id}/retry", status_code=202)
async def retry(repository_id: int, job_id: str, account_id: Account, queue: Queue,
                body: BatchRequest | None = None) -> jobs.JobSummary:
    """Retry failed and pending issues. For external providers, repeat the original body to renew consent."""
    options = jobs.Retry(job_id, body.provider if body else "ollama", body.model if body else None)
    return await enqueue(queue, account_id, repository_id, options, body)
