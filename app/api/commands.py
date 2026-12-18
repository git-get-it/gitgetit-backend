"""Read-only issue command previews from the signed-in user's repository cache."""
import asyncio
import re
from collections import defaultdict
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.ai.classification import Classification
from app.ai.commands import Intent, parse, topic_words
from app.api.cache import RepositoryScope
from app.api import cache
from app.api.classification import fingerprint
from app.api.search import IndexRequest, SearchRequest, Target, execute
from app.database.models import Comment, Issue, SavedClassification
from app.embeddings import index

router = APIRouter(prefix="/repositories/{repository_id}")


class Command(BaseModel, extra="forbid", str_strip_whitespace=True):
    command: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=25, strict=True, ge=1, le=100)
    search: IndexRequest | None = None
    min_similarity: float = Field(default=0.80, strict=True, ge=0, le=1, allow_inf_nan=False)


class PreviewIssue(BaseModel):
    issue_number: int
    title: str
    state: str
    html_url: str
    reasons: list[str]
    similarity: float | None = None


class Preview(Intent):
    requires_confirmation: bool
    total_count: int
    issues: list[PreviewIssue]
    skipped_unclassified: int


def current_results(session: Session, scope: RepositoryScope, rows: list[Issue],
                    comments: dict[int, list[str | None]], *, provider: str | None = None,
                    model: str | None = None) -> dict[int, Classification]:
    hashes = {r.id: fingerprint({"title": r.title, "body": r.body, "comments": comments.get(r.id, [])})
              for r in rows}
    saved = select(SavedClassification).filter_by(**scope).order_by(
        SavedClassification.classified_at.desc(), SavedClassification.provider, SavedClassification.model)
    if provider:
        saved = saved.where(SavedClassification.provider == provider)
    if model:
        saved = saved.where(SavedClassification.model == model)
    results: dict[int, Classification] = {}
    for row in session.scalars(saved):
        if row.issue_id not in results and hashes.get(row.issue_id) == row.input_hash:
            results[row.issue_id] = Classification.model_validate_json(row.result_json, strict=True)
    return results


def preview(engine: Engine, scope: RepositoryScope, intent: Intent, limit: int,
            scores: dict[int, float], snapshot: index.Snapshot | None) -> Preview:
    filters = intent.filters
    query = select(Issue).filter_by(**scope)
    if filters.status != "all":
        query = query.where(Issue.state == filters.status)
    if filters.issue_numbers:
        query = query.where(Issue.number.in_(filters.issue_numbers))
    required = {k: v for k, v in (("category", filters.category), ("priority", filters.priority),
                                   ("severity", filters.severity)) if v}
    matches: list[PreviewIssue] = []
    skipped = 0
    keywords = topic_words(" ".join(filters.keywords))
    with Session(engine) as session:
        session.connection().exec_driver_sql("BEGIN")
        if snapshot is not None and index.documents(session, scope) != snapshot.documents:
            raise HTTPException(409, "Issues changed during search. Request a fresh preview.")
        rows = list(session.scalars(query.order_by(Issue.number.desc())))
        comments: defaultdict[int, list[str | None]] = defaultdict(list)
        if keywords or required:
            stmt = select(Comment.issue_id, Comment.body).filter_by(**scope).order_by(
                Comment.created_at, Comment.id)
            for issue_id, body in session.execute(stmt):
                comments[issue_id].append(body)
        results = current_results(session, scope, rows, comments) if required else {}
        for issue in rows:
            reasons = [f"#{issue.number} is {issue.state}"]
            score = scores.get(issue.number)
            if keywords:
                text = " ".join(t for t in (issue.title, issue.body, *comments[issue.id]) if t)
                if keywords <= topic_words(text):
                    reasons.append("Matched words " + ", ".join(filters.keywords))
                elif score is not None:
                    reasons.append(f"Search similarity {score:.3f}")
                else:
                    continue
            if required:
                result = results.get(issue.id)
                if result is None:
                    skipped += 1
                    continue
                if any(getattr(result, k) != v for k, v in required.items()):
                    continue
                reasons.extend(f"Classified {k} as {v}" for k, v in required.items())
            matches.append(PreviewIssue(issue_number=issue.number, title=issue.title, state=issue.state,
                                        html_url=issue.html_url, reasons=reasons, similarity=score))
    matches.sort(key=lambda item: (-(item.similarity or 0), -item.issue_number))
    return Preview(intent=intent.intent, filters=filters, requires_confirmation=intent.intent == "preview_close",
                   issues=matches[:limit], total_count=len(matches), skipped_unclassified=skipped)


@router.post("/commands/preview")
async def command_preview(target: Target, body: Annotated[Command, Body(openapi_examples={
    "search": {"value": {"command": "Find all high-priority login-related bugs."}},
    "preview": {"value": {"command": "Resolve login crash issues"}},
    "number": {"value": {"command": "Show #1"}},
})]) -> Preview:
    """Preview matching cached issues. No GitHub changes. Include search to add similarity matches."""
    try:
        intent = parse(body.command)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    engine, scope, _ = target
    scores: dict[int, float] = {}
    snapshot = None
    if body.search is not None and intent.filters.keywords:
        request = SearchRequest.model_validate({
            **body.search.model_dump(exclude_unset=True), "query": " ".join(intent.filters.keywords),
            "limit": 100, "state": intent.filters.status, "min_score": body.min_similarity,
        })
        run = await execute(target, request)
        snapshot = run.snapshot
        scores = {item.issue_number: item.score for item in run.result.results if item.score > 0}
    return await asyncio.to_thread(preview, engine, scope, intent, body.limit, scores, snapshot)

@router.post("/commands/action-preview")
async def action_command(body: Command, scope: cache.Scope, session: cache.Database, request: Request) -> object:
    """Use explicit numbers, for example reopen #1 or assign #1 #2 to octocat."""
    from app.api.actions import Selection, preview as action_preview
    match = re.fullmatch(
        r"(close|resolve|reopen|lock|unlock|pin|unpin|assign|unassign|label|unlabel|status) +"
        r"(#[0-9]+(?:[ ,]+#[0-9]+)*)(?: +(?:to |with )?(.+))?",body.command,re.I)
    if not match:
        raise HTTPException(422,"Use an action followed by explicit #numbers.")
    verb = match[1].lower()
    action = {"resolve":"close","label":"add_labels","unlabel":"remove_label","status":"set_status"}.get(verb,verb)
    field = {"assign":"assignees","unassign":"assignees","label":"labels","unlabel":"labels","status":"status"}.get(verb)
    if bool(match[3])!=bool(field):
        raise HTTPException(422,"Check the action argument.")
    data: dict[str,object] = {"action":action,"issue_numbers":[int(n) for n in re.findall(r"[0-9]+",match[2])]}
    if field:
        data[field] = match[3] if field=="status" else [match[3]]
    try:
        selection = Selection.model_validate(data)
    except ValueError as exc:
        raise HTTPException(422,str(exc)) from None
    return await action_preview(selection,scope,session,request)
