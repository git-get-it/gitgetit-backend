"""SQLite bookkeeping for repository triage. All writes use short transactions."""
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import Engine, func, insert, select, update
from sqlalchemy.orm import Session

from app.database.models import Issue, Repository, TriageItem, TriageJob
from app.database.session import transaction


class JobConflict(Exception):
    pass


class JobNotFound(Exception):
    pass


@dataclass(frozen=True)
class JobOptions:
    provider: str
    model: str
    issue_state: str
    force: bool


@dataclass(frozen=True)
class Retry:
    job_id: str
    provider: str
    model: str | None


class JobSummary(BaseModel):
    job_id: str
    repository_id: int
    provider: str
    model: str
    issue_state: str
    force: bool
    status: str
    created_at: datetime
    finished_at: datetime | None
    retry_of: str | None
    total: int
    pending: int
    classified: int
    cached: int
    failed: int
    error: str | None


class Failure(BaseModel):
    issue_number: int
    error: str | None


class JobDetails(JobSummary):
    failures: list[Failure]


def find_job(db: Session, account_id: int, repository_id: int, job_id: str) -> TriageJob:
    job = db.scalar(select(TriageJob).filter_by(
        account_id=account_id, repository_id=repository_id, id=job_id))
    if job is None:
        raise JobNotFound("Triage job not found.")
    return job


def summary(db: Session, job: TriageJob) -> JobSummary:
    counts: dict[str, int] = {status: count for status, count in db.execute(
        select(TriageItem.status, func.count()).filter_by(job_id=job.id).group_by(TriageItem.status))}
    return JobSummary(
        job_id=job.id, repository_id=job.repository_id, provider=job.provider, model=job.model,
        issue_state=job.issue_state, force=job.force, status=job.status,
        created_at=job.created_at, finished_at=job.finished_at, retry_of=job.retry_of,
        total=sum(counts.values()), pending=counts.get("pending", 0),
        classified=counts.get("classified", 0), cached=counts.get("cached", 0),
        failed=counts.get("failed", 0), error=job.error,
    )


def create_job(engine: Engine, account_id: int, repository_id: int,
               options: JobOptions | Retry) -> JobSummary:
    scope = {"account_id": account_id, "repository_id": repository_id}
    with transaction(engine) as db:
        # Serialize the duplicate-job check with creation and snapshot the target IDs.
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if db.get(Repository, (account_id, repository_id)) is None:
            raise JobNotFound("Repository not cached. Sync it first.")
        if db.scalar(select(TriageJob.id).filter_by(**scope, finished_at=None)):
            raise JobConflict("A triage job is already active for this repository.")
        if isinstance(options, JobOptions):
            retry_of = None
            provider = options.provider
            model, issue_state, force = options.model, options.issue_state, options.force
            query = select(Issue.number, Issue.id).filter_by(**scope)
            if issue_state != "all":
                query = query.where(Issue.state == issue_state)
            targets = query.order_by(Issue.number)
        else:
            retry_of = options.job_id
            previous = find_job(db, account_id, repository_id, retry_of)
            if previous.provider != options.provider or (
                options.model is not None and options.model != previous.model
            ):
                raise JobConflict("Retry with the original provider, model and confirmation.")
            provider = previous.provider
            model, issue_state, force = previous.model, previous.issue_state, previous.force
            targets = select(TriageItem.number, TriageItem.issue_id).filter_by(
                job_id=previous.id).where(TriageItem.status.in_(("failed", "pending")))
        job = TriageJob(id=uuid4().hex, **scope, provider=provider, model=model,
                        issue_state=issue_state, force=force, status="queued",
                        created_at=datetime.now(UTC), retry_of=retry_of)
        items = [{"job_id": job.id, "number": n, "issue_id": i, "status": "pending"}
                 for n, i in db.execute(targets)]
        if not items:
            raise JobConflict("No failed or unfinished issues to retry." if retry_of else
                              "No cached issues match the selected state.")
        db.add(job)
        db.flush()
        db.execute(insert(TriageItem), items)
        return summary(db, job)


def cancel_job(engine: Engine, account_id: int, repository_id: int, job_id: str) -> JobSummary:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = find_job(db, account_id, repository_id, job_id)
        if job.finished_at is not None:
            raise JobConflict("Triage job has already finished.")
        if job.status == "queued":
            job.status = "cancelled"
            job.finished_at = datetime.now(UTC)
        else:
            job.status = "cancelling"
        return summary(db, job)


def interrupt_jobs(engine: Engine) -> None:
    """Recover unfinished jobs on startup or shutdown of the single desktop worker."""
    with transaction(engine) as db:
        db.execute(update(TriageJob).where(TriageJob.finished_at.is_(None)).values(
            status="interrupted", finished_at=datetime.now(UTC), error="Backend stopped. Retry to continue."))


def begin_job(engine: Engine, job_id: str) -> list[tuple[int, int]]:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = db.get(TriageJob, job_id)
        if job is None or job.status != "queued":
            return []
        job.status = "running"
        return [(n, i) for n, i in db.execute(select(TriageItem.number, TriageItem.issue_id)
                .filter_by(job_id=job_id, status="pending").order_by(TriageItem.number))]


def finish_job(engine: Engine, job_id: str, error: str | None) -> None:
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        job = db.get(TriageJob, job_id)
        if job is None or job.finished_at is not None:
            return
        if job.status == "cancelling":
            job.status = "cancelled"
        elif error:
            job.status, job.error = "failed", error
        elif db.scalar(select(TriageItem.number).filter_by(job_id=job_id, status="failed").limit(1)):
            job.status = "completed_with_errors"
        else:
            job.status = "completed"
        job.finished_at = datetime.now(UTC)
