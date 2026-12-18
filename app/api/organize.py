"""Local topic groups and offline triage, scoped to a single account and repository."""
import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.ai import topics
from app.ai.classification import Classification
from app.ai.provider import IssueContent
from app.api import cache
from app.api.cache import Database, RepositoryScope, Scope, active_account_id
from app.api.classification import TriageReport, duplicate_snapshot, fingerprint, read_content
from app.database import triage as jobs
from app.database.models import Issue, RepositoryPreference, SavedClassification, TriageJob, TriageItem
from app.database.session import transaction
from app.duplicate_detection import detector
from app.embeddings import index, vectors

router = APIRouter(prefix="/repositories/{repository_id}")
RULES = "rules-v1"
TOPICS = "topic-groups-v1"


def topic_inputs(db: Session, scope: RepositoryScope) -> list[topics.TopicInput]:
    return [topics.TopicInput(i.number, i.title, (i.body or "")[:800],
                              tuple(sorted(l if isinstance(l, str) else l.name for l in i.labels)))
            for i in cache.issues(scope, db).issues]


@router.get("/topics")
def read_topics(scope: Scope, session: Database) -> dict:
    entry = session.get(RepositoryPreference, {**scope, "name": TOPICS})
    if not entry:
        return {"status": "new", "groups": []}
    saved = json.loads(entry.value)
    key = hashlib.sha256(json.dumps(topic_inputs(session, scope)).encode()).hexdigest()
    if saved["key"] != key:
        return {"status": "stale", "groups": []}
    return {"status": "cached", "groups": saved["groups"], "created_at": saved["created_at"]}


@router.post("/topics")
def categorize(request: Request, scope: Scope, session: Database) -> dict:
    rows = topic_inputs(session, scope)
    session.close()
    data = {"key": hashlib.sha256(json.dumps(rows).encode()).hexdigest(),
            "groups": topics.group(rows), "created_at": datetime.now(UTC).isoformat()}
    with transaction(request.app.state.db_engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if rows != topic_inputs(db, scope):
            raise HTTPException(409, "Issues changed while grouping. Reload the cache and try again.")
        db.merge(RepositoryPreference(**scope, name=TOPICS, value=json.dumps(data)))
    return {"status": "saved", "groups": data["groups"], "created_at": data["created_at"]}


def classify(data: IssueContent) -> Classification:
    # Prefer the reporter's title over bug template language in the description.
    kinds = (
        ("docs", r"docs?|documentation|readme|typos?"),
        ("feature", r"feature|enhancement|request|support for|add|implement"),
        ("bug", r"bug|crash(?:ed|es|ing)?|fails?|failed|failure|broken|error|incorrect|cannot|unable|hangs?|doesn.t work|not working|regression|data loss"),
        ("question", r"question|how (?:to|can|do)|why|where|what|help"),
    )
    title = data["title"].casefold()
    body = (data["body"] or "")[:3000].casefold()
    category, clue = "unknown", None
    for text in (title, body):
        for kind, pattern in kinds:
            match = re.search(r"\b(?:" + pattern + r")\b", text)
            if match:
                category, clue = kind, match.group()
                break
        if clue:
            break
    if not clue and title.endswith("?"):
        category, clue = "question", "?"
    priority = "unknown"
    urgency = None
    for level, pattern in (("critical", r"critical|outage|data loss|p0"),
                           ("high", r"urgent|blocker|high priority|p1"),
                           ("medium", r"medium priority|p2"), ("low", r"low priority|minor|p3")):
        urgency = re.search(r"\b(?:" + pattern + r")\b", title)
        if urgency:
            priority = level
            break
    severity = "not_applicable" if category in ("question", "feature", "docs") else "unknown"
    if category == "bug":
        if priority == "critical":
            severity = "critical"
        elif re.search(r"\b(crash\w*|blocker)\b", title):
            severity = "major"
        elif "minor" in title:
            severity = "minor"
    reason = f"Local rules matched “{clue}”." if clue else "Local rules found no clear issue type."
    if urgency:
        reason += f" Priority signal in title: {urgency.group()}."
    else:
        reason += " No explicit priority in the title."
    labels = {"bug": ["bug"], "docs": ["documentation"], "feature": ["enhancement"], "question": ["question"]}
    return Classification(category=category, priority=priority, severity=severity, labels=labels.get(category, []),
                          confidence=0.5 if clue else 0, reason=reason)


def analyze(engine: Engine, scope: RepositoryScope, number: int, force: bool,
            snapshot: index.Snapshot | None, job_id: str | None = None, expected_id: int | None = None):
    with Session(engine) as db:
        db.connection().exec_driver_sql("BEGIN")
        issue = db.scalar(select(Issue).filter_by(**scope, number=number))
        if not issue or (expected_id is not None and issue.id != expected_id):
            raise HTTPException(409, "Issue missing or renumbered. Sync before retrying.")
        if job_id:
            job = db.get_one(TriageJob, job_id)
            if job.status != "running":
                return None
            if job.issue_state not in ("all", issue.state):
                raise HTTPException(409, "Issue state changed.")
        content = read_content(db, scope, issue)
        digest = fingerprint(content)
        key = dict(**scope, issue_id=issue.id, model=RULES, provider="rules")
        saved = db.get(SavedClassification, key)
        hit = bool(not force and saved and saved.input_hash == digest)
        result = Classification.model_validate_json(saved.result_json) if hit else classify(content)

    report = TriageReport(issue_number=number, classification=result, duplicate_status="unavailable", candidates=None)
    if snapshot:
        source = next((d for d in snapshot.documents if d.id == issue.id and d.number == number), None)
        fields = [content["title"], content["body"], *content["comments"]]
        text = "\n\n".join(vectors.normalize(f) for f in fields if f and vectors.normalize(f))
        if source and source.text == text:
            try:
                report.candidates = detector.detect(snapshot, source, lexical=True,
                    threshold=report.threshold, state="all", limit=5)
                report.duplicate_status = "checked"
            except vectors.VectorError:
                pass
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        current = db.get(Issue, {**scope, "id": issue.id})
        if not current or current.number != number or fingerprint(read_content(db, scope, current)) != digest:
            raise HTTPException(409, "Issue changed during triage. Refresh and retry.")
        if not hit:
            db.merge(SavedClassification(**key, input_hash=digest, classified_at=datetime.now(UTC),
                                         result_json=result.model_dump_json()))
        if job_id:
            item = db.get_one(TriageItem, (job_id, number))
            item.status = "cached" if hit else "classified"
            item.report_json = report.model_dump_json()
    return report


@router.post("/issues/{number}/quick-triage")
async def quick(number: int, request: Request, scope: Scope, session: Database, force: bool = False) -> TriageReport:
    session.close()
    engine = request.app.state.db_engine
    snapshot = await duplicate_snapshot(engine, scope)
    return await asyncio.to_thread(analyze, engine, scope, number, force, snapshot)


async def process(engine: Engine, scope: RepositoryScope, job: jobs.JobSummary) -> None:
    error = None
    try:
        targets = await asyncio.to_thread(jobs.begin_job, engine, job.job_id)
        snapshot = await duplicate_snapshot(engine, scope) if targets else None
        for number, issue_id in targets:
            if await active_account_id() != scope["account_id"]:
                error = "Account changed. Sign in and retry."
                break
            try:
                report = await asyncio.to_thread(analyze, engine, scope, number, job.force, snapshot, job.job_id, issue_id)
                if report is None:
                    break
            except HTTPException as exc:
                with transaction(engine) as db:
                    item = db.get_one(TriageItem, (job.job_id, number))
                    item.status, item.error = "failed", str(exc.detail)
    except HTTPException as exc:
        error = str(exc.detail)
    except Exception:
        error = "Could not finish local triage. Refresh and retry the remaining issues."
    finally:
        await asyncio.to_thread(jobs.finish_job, engine, job.job_id, error)


@router.post("/quick-triage", status_code=202)
def batch(request: Request, background: BackgroundTasks, scope: Scope, session: Database,
          state: Literal["open", "closed", "all"] = "open", force: bool = False,
          retry: str | None = None) -> jobs.JobSummary:
    session.close()
    engine = request.app.state.db_engine
    options = jobs.Retry(retry, "rules", RULES) if retry else jobs.JobOptions("rules", RULES, state, force)
    try:
        job = jobs.create_job(engine, scope["account_id"], scope["repository_id"], options)
    except (jobs.JobNotFound, jobs.JobConflict) as exc:
        raise HTTPException(409, str(exc)) from None
    background.add_task(process, engine, scope, job)
    return job
