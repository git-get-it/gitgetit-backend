import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, BeforeValidator, Field, computed_field
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.ai import claude_provider, gemini_provider, openai_provider, openrouter_provider
from app.ai import ollama_provider
from app.ai.provider import IssueContent, ProviderError, ProviderLimitError
from app.ai.classification import Classification, INSTRUCTIONS
from app.api.cache import Account, Database, RepositoryScope, Scope
from app.duplicate_detection import detector
from app.embeddings import index, vectors
from app.api import search
from app.database.models import Comment, Issue, SavedClassification
from app.database.session import transaction

router = APIRouter()


def require_explicit_consent(value: object) -> Literal[True]:
    # Python treats 1 and True as equal. Require the JSON boolean explicitly.
    if value is not True:
        raise ValueError("Explicit confirmation is required.")
    return value


Consent = Annotated[Literal[True], BeforeValidator(require_explicit_consent)]


class ClassificationRequest(BaseModel, extra="forbid"):
    model: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9._:-]+$")
    provider: Literal["openai"] = "openai"
    confirm_send_to_openai: Consent


class GeminiRequest(BaseModel, extra="forbid"):
    provider: Literal["gemini"]
    model: str = Field(max_length=100, pattern=r"^gemini-[a-zA-Z0-9._-]+$")
    confirm_send_to_gemini: Consent


class ClaudeRequest(BaseModel, extra="forbid"):
    provider: Literal["claude"]
    model: str = Field(max_length=100, pattern=r"^claude-[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    confirm_send_to_claude: Consent


class OpenRouterRequest(BaseModel, extra="forbid"):
    provider: Literal["openrouter"]
    model: str = Field(max_length=200, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._:-]*$")
    confirm_send_to_openrouter: Consent


class OllamaRequest(BaseModel, extra="forbid"):
    provider: Literal["ollama"]
    model: str = Field(max_length=200, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$")


@router.get("/ollama/models")
async def ollama_models() -> list[str]:
    """Installed Ollama model candidates. Classification also checks text support."""
    try:
        return await ollama_provider.models()
    except ProviderError as error:
        raise HTTPException(503, str(error)) from None


ProviderRequest = ClassificationRequest | GeminiRequest | ClaudeRequest | OpenRouterRequest | OllamaRequest
CONTRACT = json.dumps([INSTRUCTIONS, Classification.model_json_schema()], sort_keys=True)


@router.post("/providers/check")
async def check_provider(body: ProviderRequest, account_id: Account) -> dict[str, str]:
    """Run a synthetic classification with the selected model. Cloud calls may incur charges."""
    await run_provider(body, account_id, {
        "title": "Example bug: Save button crashes",
        "body": "Clicking Save closes the example app unexpectedly.",
        "comments": [],
    })
    return {"provider": body.provider, "model": body.model, "status": "ready"}


def fingerprint(data: IssueContent) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((CONTRACT + encoded).encode()).hexdigest()


def read_content(session: Session, scope: RepositoryScope, issue: Issue) -> IssueContent:
    comments = session.scalars(select(Comment.body).filter_by(**scope, issue_id=issue.id)
                               .order_by(Comment.created_at, Comment.id))
    return {"title": issue.title, "body": issue.body, "comments": list(comments)}


@dataclass(frozen=True)
class IssueSource:
    number: int
    body: ProviderRequest
    scope: RepositoryScope
    issue_id: int
    data: IssueContent
    input_hash: str
    cached: Classification | None


def issue_input(issue_number: int, body: ProviderRequest, scope: Scope, session: Database,
                force: bool = False) -> IssueSource:
    source = load_source(issue_number, body, scope, session, force)
    session.close()
    return source


def load_source(issue_number: int, body: ProviderRequest, scope: RepositoryScope,
                session: Session, force: bool) -> IssueSource:
    issue = session.scalar(select(Issue).filter_by(**scope, number=issue_number))
    if issue is None:
        raise HTTPException(404, "Issue not cached. Sync the repository first.")
    data = read_content(session, scope, issue)
    digest = fingerprint(data)
    cached = None
    if not force:
        saved = session.scalar(select(SavedClassification.result_json).filter_by(
            **scope, issue_id=issue.id, provider=body.provider, model=body.model, input_hash=digest))
        if saved is not None:
            cached = Classification.model_validate_json(saved, strict=True)
    return IssueSource(issue_number, body, scope, issue.id, data, digest, cached)


def save_result(engine: Engine, source: IssueSource,
                result: Classification) -> None:
    with transaction(engine) as db:
        persist_result(db, source, result)


def persist_result(db: Session, source: IssueSource, result: Classification) -> None:
    # Serialize the freshness check and write against repository synchronization.
    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    issue = db.get(Issue, {**source.scope, "id": source.issue_id})
    if issue is None or fingerprint(read_content(db, source.scope, issue)) != source.input_hash:
        raise HTTPException(409, "Issue changed during classification. Retry with the latest data.")
    db.merge(SavedClassification(
        **source.scope, issue_id=source.issue_id, provider=source.body.provider, model=source.body.model,
        input_hash=source.input_hash, classified_at=datetime.now(UTC),
        result_json=result.model_dump_json(),
    ))


class SavedResult(BaseModel):
    issue_number: int
    provider: str
    model: str
    classified_at: datetime
    stale: bool
    result: Classification


@router.get("/repositories/{repository_id}/issues/{issue_number}/classifications")
def saved_results(issue_number: int, scope: Scope, session: Database) -> list[SavedResult]:
    """Read the latest local result for each provider and model, newest first."""
    issue = session.scalar(select(Issue).filter_by(**scope, number=issue_number))
    if issue is None:
        raise HTTPException(404, "Issue not cached. Sync the repository first.")
    digest = fingerprint(read_content(session, scope, issue))
    rows = session.scalars(select(SavedClassification).filter_by(**scope, issue_id=issue.id)
                           .order_by(SavedClassification.classified_at.desc()))
    return [SavedResult(issue_number=issue.number, provider=row.provider, model=row.model,
                        classified_at=row.classified_at, stale=row.input_hash != digest,
                        result=Classification.model_validate_json(row.result_json, strict=True))
            for row in rows]


class TriageReport(BaseModel):
    issue_number: int
    classification: Classification
    duplicate_status: Literal["checked", "unavailable"]
    candidates: list[detector.Candidate] | None
    duplicate_method: Literal["tfidf-v1"] = "tfidf-v1"
    threshold: float = 0.30

    @computed_field
    @property
    def is_potential_duplicate(self) -> bool | None:
        return None if self.candidates is None else bool(self.candidates)


async def duplicate_snapshot(engine: Engine, scope: RepositoryScope) -> index.Snapshot | None:
    # Classification consent covers only the selected issues. Always compare locally.
    try:
        run = await search.build(engine, scope, search.IndexRequest(), None)
        return run.snapshot
    except (SQLAlchemyError, index.SnapshotChanged, vectors.VectorError, HTTPException):
        return None


def combine(source: IssueSource, result: Classification, snapshot: index.Snapshot | None) -> TriageReport:
    report = TriageReport(issue_number=source.number, classification=result,
                          duplicate_status="unavailable", candidates=None)
    if snapshot is None:
        return report
    doc = next((d for d in snapshot.documents if d.id == source.issue_id and d.number == source.number), None)
    fields = [source.data["title"], source.data["body"], *source.data["comments"]]
    text = "\n\n".join(part for field in fields if field and (part := vectors.normalize(field)))
    if doc is None or doc.text != text:
        return report
    try:
        report.candidates = detector.detect(snapshot, doc, lexical=True, threshold=report.threshold,
                                            state="all", limit=5)
    except vectors.VectorError:
        return report
    report.duplicate_status = "checked"
    return report


Source = Annotated[IssueSource, Depends(issue_input)]


@router.post("/repositories/{repository_id}/issues/{issue_number}/triage")
async def triage_issue(request: Request, response: Response, source: Source) -> TriageReport:
    """Classify and check open and closed issues for possible duplicates without changing GitHub."""
    engine = request.app.state.db_engine
    result = source.cached
    if result is None:
        result = await run_provider(source.body, source.scope["account_id"], source.data)
        try:
            await asyncio.to_thread(save_result, engine, source, result)
        except SQLAlchemyError:
            raise HTTPException(500, "Could not save classification locally.") from None
    response.headers["X-Classification-Cache"] = "HIT" if source.cached is not None else "MISS"
    snapshot = await duplicate_snapshot(engine, source.scope)
    report = await asyncio.to_thread(combine, source, result, snapshot)
    response.headers["X-Duplicate-Status"] = report.duplicate_status
    if report.candidates is not None:
        response.headers["X-Duplicate-Count"] = str(len(report.candidates))
    return report


@router.post("/repositories/{repository_id}/issues/{issue_number}/classify",
             responses={429: {"description": "Provider rate limit or quota exceeded"}})
async def classify_issue(request: Request, response: Response, source: Source) -> Classification:
    """Keep the classification response. Use /triage for the full duplicate candidates."""
    return (await triage_issue(request, response, source)).classification


class LocalUnavailable(HTTPException):
    """The batch worker should stop until the local server is available."""


async def run_provider[T: BaseModel](
    body: ProviderRequest,
    account_id: int,
    issue: IssueContent,
    *,
    instructions: str = INSTRUCTIONS,
    schema: type[T] = Classification,  # type: ignore[assignment]
) -> T:
    if body.provider == "ollama":
        try:
            if schema is Classification and instructions == INSTRUCTIONS:
                return await ollama_provider.classify(body.model, issue)  # type: ignore[return-value]
            return await ollama_provider.generate(body.model, issue, instructions, schema)
        except ollama_provider.LocalServerError as error:
            raise LocalUnavailable(503, str(error)) from None
        except ollama_provider.LocalModelError as error:
            raise HTTPException(409, str(error)) from None
        except ProviderError as error:
            raise HTTPException(503, str(error)) from None
    if body.provider == "claude":
        provider, name = claude_provider, "Claude"
    elif body.provider == "gemini":
        provider, name = gemini_provider, "Gemini"
    elif body.provider == "openrouter":
        provider, name = openrouter_provider, "OpenRouter"
    else:
        provider, name = openai_provider, "OpenAI"
    try:
        key = await asyncio.to_thread(provider.load_key, account_id)
    except ProviderError:
        raise HTTPException(409, f"Configure a {name} API key for this account first.") from None
    except Exception:
        raise HTTPException(503, "Cannot access the OS credential vault.") from None
    try:
        return await provider.classify(key=key, model=body.model, instructions=instructions,
                                       issue=issue, schema=schema)
    except ProviderLimitError as error:
        raise HTTPException(429, str(error)) from None
    except ProviderError as error:
        raise HTTPException(502, str(error)) from None
