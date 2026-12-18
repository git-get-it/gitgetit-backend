"""Repository indexing, free-text retrieval and similar-issue search."""
import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal, Self

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.ai import ollama_provider
from app.ai.provider import ProviderError, ProviderLimitError
from app.api.cache import Account, Database, RepositoryScope, Scope
from app.database.models import EmbeddingPreference
from app.database.session import transaction
from app.duplicate_detection import detector
from app.embeddings import gemini, index, ollama, openai, openrouter, vectors

router = APIRouter(prefix="/repositories/{repository_id}")


settings_router = APIRouter(prefix="/embeddings")
ModelTag = Annotated[str, Field(max_length=200, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$")]
EmbeddingProvider = Literal["local", "ollama", "openai", "gemini", "openrouter"]
_GEMINI_MODEL = re.compile(r"^(gemini|text)-embedding-[a-zA-Z0-9._-]+$")
_OPENROUTER_MODEL = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*/[a-zA-Z0-9][a-zA-Z0-9._:-]*$")
EmbedFn = Callable[[int, str, list[str]], Awaitable[list[bytes]]]

CLOUD_PROVIDERS: dict[str, tuple[str, str, str, EmbedFn]] = {
    "openai": ("OpenAI", "openai-v1", "confirm_send_to_openai", openai.embed),
    "gemini": ("Gemini", "gemini-v1", "confirm_send_to_gemini", gemini.embed),
    "openrouter": ("OpenRouter", "openrouter-v1", "confirm_send_to_openrouter", openrouter.embed),
}


class EmbeddingChoice(BaseModel, extra="forbid", str_strip_whitespace=True):
    provider: EmbeddingProvider
    model: ModelTag

    @model_validator(mode="after")
    def check_model(self) -> Self:
        if self.provider == "openai" and self.model not in openai.MODELS:
            raise ValueError("Select an OpenAI embedding model from GET /ai/embeddings/models.")
        if self.provider == "gemini" and not _GEMINI_MODEL.fullmatch(self.model):
            raise ValueError("Select a Gemini embedding model such as gemini-embedding-001.")
        if self.provider == "openrouter" and not _OPENROUTER_MODEL.fullmatch(self.model):
            raise ValueError("Select an OpenRouter provider/model embedding ID.")
        if (self.provider == "local") != (self.model == "tfidf-v1"):
            raise ValueError("Use tfidf-v1 for local search or an installed embedding tag for Ollama.")
        return self


class FollowMain(BaseModel, extra="forbid"):
    use_main_model: Literal[True]


class MainModel(BaseModel, extra="forbid"):
    provider: Literal["ollama", "openai", "gemini", "claude", "openrouter"]
    model: ModelTag


Preference = EmbeddingChoice | FollowMain


class ModelList(BaseModel):
    models: list[EmbeddingChoice]
    openai_models: list[EmbeddingChoice]
    gemini_models: list[EmbeddingChoice]
    openrouter_models: list[EmbeddingChoice]
    ollama_status: Literal["available", "partial", "unavailable"]


def offline() -> EmbeddingChoice:
    return EmbeddingChoice(provider="local", model="tfidf-v1")


@settings_router.get("/models")
async def embedding_models(account_id: Account) -> ModelList:
    """List local choices and supported cloud embedding models without contacting external APIs."""
    result = ModelList(
        models=[offline()], ollama_status="available",
        openai_models=[EmbeddingChoice(provider="openai", model=name) for name in openai.MODELS],
        gemini_models=[EmbeddingChoice(provider="gemini", model=name) for name in gemini.MODELS],
        openrouter_models=[EmbeddingChoice(provider="openrouter", model=name) for name in openrouter.MODELS],
    )
    try:
        async with ollama_provider.client() as http:
            for tag in sorted(await ollama.candidates(http)):
                try:
                    choice = EmbeddingChoice(provider="ollama", model=tag)
                    if await ollama.supports_embedding(http, tag):
                        result.models.append(choice)
                except (ProviderError, ValidationError):
                    result.ollama_status = "partial"
    except ProviderError:
        result.ollama_status = "unavailable"
    return result


@settings_router.get("/settings")
def preference(account_id: Account, session: Database) -> Preference:
    row = session.get(EmbeddingPreference, account_id)
    if row and row.provider == "main":
        return FollowMain(use_main_model=True)
    return EmbeddingChoice.model_validate(row, from_attributes=True) if row else offline()


def save_preference(engine: Engine, account_id: int, choice: Preference) -> None:
    provider, model = ("main", "") if isinstance(choice, FollowMain) else (choice.provider, choice.model)
    with transaction(engine) as db:
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        db.merge(EmbeddingPreference(account_id=account_id, provider=provider, model=model))


@settings_router.put("/settings")
async def set_preference(request: Request, account_id: Account, body: Preference) -> Preference:
    """Save a fixed choice or use_main_model=true to follow the main_model supplied at search time."""
    try:
        if isinstance(body, EmbeddingChoice) and body.provider == "ollama":
            async with ollama_provider.client() as http:
                await ollama.revision(http, body.model)
        await asyncio.to_thread(save_preference, request.app.state.db_engine, account_id, body)
    except ollama_provider.LocalModelError as exc:
        raise HTTPException(409, str(exc)) from None
    except ProviderError:
        raise HTTPException(503, "Check the local Ollama server and embedding model.") from None
    except SQLAlchemyError:
        raise HTTPException(500, "Could not save the embedding preference.") from None
    return body


class IndexRequest(EmbeddingChoice):
    provider: EmbeddingProvider = "local"
    model: ModelTag = "tfidf-v1"
    main_model: MainModel | None = None
    confirm_send_to_openai: bool = Field(default=False, strict=True, description=(
        "Allow sending uncached issue titles, bodies, comments and the query to OpenAI for this request."
    ))
    confirm_send_to_gemini: bool = Field(default=False, strict=True, description=(
        "Allow sending uncached issue titles, bodies, comments and the query to Gemini for this request."
    ))
    confirm_send_to_openrouter: bool = Field(default=False, strict=True, description=(
        "Allow sending uncached issue titles, bodies, comments and the query to OpenRouter for this request."
    ))
    force: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def check_override(self) -> Self:
        if self.main_model and self.model_fields_set.intersection({"provider", "model"}):
            raise ValueError("Supply main_model or a separate provider and model, not both.")
        return self


class DuplicateRequest(IndexRequest):
    state: Literal["open", "closed", "all"] = "all"
    limit: int = Field(default=5, ge=1, le=100, strict=True)
    threshold: float | None = Field(default=None, ge=0, le=1, strict=True, allow_inf_nan=False)


class SearchRequest(IndexRequest):
    query: str | None = Field(default=None, min_length=1, max_length=4000)
    issue_number: int | None = Field(default=None, gt=0, strict=True)
    state: Literal["open", "closed", "all"] = "all"
    limit: int = Field(default=10, ge=1, le=100, strict=True)
    min_score: float = Field(default=0.01, ge=-1, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_target(self) -> Self:
        if (self.query is None) == (self.issue_number is None):
            raise ValueError("Provide either query or issue_number.")
        return self


class IndexReport(BaseModel):
    provider: str
    model: str
    total: int
    generated: int
    reused: int


class Match(BaseModel):
    issue_number: int
    title: str
    state: str
    html_url: str
    score: float


class SearchResult(BaseModel):
    index: IndexReport
    results: list[Match]


class DuplicateReport(BaseModel):
    issue_number: int
    index: IndexReport
    threshold: float
    candidates: list[detector.Candidate]


@dataclass(frozen=True)
class IndexRun:
    result: SearchResult
    snapshot: index.Snapshot


def target(request: Request, scope: Scope, session: Database) -> tuple[Engine, RepositoryScope, Preference]:
    # repo_scope checked access. Release the read transaction before indexing.
    choice = preference(scope["account_id"], session)
    session.close()
    return request.app.state.db_engine, scope, choice


Target = Annotated[tuple[Engine, RepositoryScope, Preference], Depends(target)]


def rank(snapshot: index.Snapshot, query: bytes, body: SearchRequest) -> list[Match]:
    blobs = [snapshot.vectors[doc.id] for doc in snapshot.documents]
    score_fn = vectors.sparse_scores if body.provider == "local" else vectors.dense_scores
    scores = score_fn(blobs, query)
    matches = [
        Match(issue_number=doc.number, title=doc.title, state=doc.state, html_url=doc.html_url,
              score=round(score, 7))
        for doc, score in zip(snapshot.documents, scores, strict=True)
        if doc.number != body.issue_number and score >= body.min_score
        and (body.state == "all" or body.state == doc.state)
    ]
    matches.sort(key=lambda match: (-match.score, match.issue_number))
    return matches[:body.limit]


async def build(engine: Engine, scope: RepositoryScope, body: IndexRequest,
                http: httpx.AsyncClient | None, source_number: int | None = None) -> IndexRun:
    if http is not None:
        revision = await ollama.revision(http, body.model, require_chat=body.main_model is not None)
    elif body.provider in CLOUD_PROVIDERS:
        revision = CLOUD_PROVIDERS[body.provider][1]
    else:
        revision = "tfidf-v1"
    snapshot = await asyncio.to_thread(index.snapshot, engine, scope, body.provider,
                                       body.model, revision, body.force)
    docs = snapshot.documents
    if source_number is not None and not any(d.number == source_number for d in docs):
        raise HTTPException(404, "Source issue not cached. Sync the repository first.")
    source_id: int | None = None
    query_text: str | None = None
    if isinstance(body, SearchRequest):
        if body.issue_number is not None:
            source_id = next((doc.id for doc in docs if doc.number == body.issue_number), None)
            if source_id is None:
                raise HTTPException(404, "Source issue not cached. Sync the repository first.")
        elif body.query and docs:
            query_text = vectors.normalize(body.query)

    missing = [doc for doc in docs if doc.id not in snapshot.vectors]
    texts = [doc.text for doc in missing]
    if query_text:
        texts.append(query_text)
    if body.provider in CLOUD_PROVIDERS:
        blobs = await CLOUD_PROVIDERS[body.provider][3](scope["account_id"], body.model, texts)
    elif http is not None:
        blobs = await ollama.embed(http, body.model, texts)
        if texts and await ollama.revision(http, body.model) != revision:
            raise HTTPException(409, "The embedding model changed during indexing. Retry.")
    else:
        blobs = await asyncio.to_thread(lambda: [vectors.terms(text) for text in texts])
    if body.provider != "local":
        if len({len(v) for v in blobs} | {len(v) for v in snapshot.vectors.values()}) > 1:
            raise vectors.VectorError("Incompatible dimensions. Force a rebuild.")

    query_blob = blobs.pop() if query_text else None
    generated = {doc.id: blob for doc, blob in zip(missing, blobs, strict=True)}
    snapshot.vectors.update(generated)
    report = IndexReport(provider=body.provider, model=body.model, total=len(docs),
                         generated=len(generated), reused=len(docs) - len(generated))
    if source_id is not None:
        query_blob = snapshot.vectors[source_id]
    results: list[Match] = []
    if isinstance(body, SearchRequest) and query_blob is not None:
        results = await asyncio.to_thread(rank, snapshot, query_blob, body)
    if generated:
        await asyncio.to_thread(index.commit, engine, scope, body.provider, body.model, revision,
                                docs, generated)
    return IndexRun(SearchResult(index=report, results=results), snapshot)


async def execute(target: Target, body: IndexRequest, source_number: int | None = None) -> IndexRun:
    engine, scope, choice = target
    if body.main_model:
        if body.main_model.provider != "ollama":
            raise HTTPException(409, "This main model cannot be reused here. Choose a separate embedding model.")
        body = body.model_copy(update=body.main_model.model_dump())
    elif body.model_fields_set.isdisjoint({"provider", "model"}):
        if isinstance(choice, FollowMain):
            raise HTTPException(409, "Supply main_model with the current classification provider and model.")
        body = body.model_copy(update=choice.model_dump())
    if body.provider in CLOUD_PROVIDERS:
        name, _, consent_field, _ = CLOUD_PROVIDERS[body.provider]
        if not getattr(body, consent_field):
            raise HTTPException(
                422, f"Set {consent_field} to true to send issue content and queries to {name}."
            )
    try:
        if body.provider == "ollama":
            async with ollama_provider.client() as http:
                return await build(engine, scope, body, http, source_number)
        return await build(engine, scope, body, None, source_number)
    except index.SnapshotChanged:
        raise HTTPException(409, "Issues changed during indexing. Retry the request.") from None
    except ollama_provider.LocalModelError as exc:
        raise HTTPException(409, str(exc)) from None
    except ProviderLimitError as exc:
        raise HTTPException(429, str(exc)) from None
    except ProviderError as exc:
        detail = str(exc) if body.provider in CLOUD_PROVIDERS else "Check the local Ollama server and embedding model."
        raise HTTPException(503, detail) from None
    except vectors.VectorError as exc:
        raise HTTPException(502, str(exc)) from None
    except SQLAlchemyError:
        raise HTTPException(500, "Could not read or save the repository index.") from None


@router.post("/embeddings")
async def refresh(
    target: Target,
    body: Annotated[IndexRequest, Body(openapi_examples={
        "saved": {"summary": "Use saved preference", "value": {}},
        "offline": {"summary": "Offline TF-IDF", "value": {"provider": "local", "model": "tfidf-v1"}},
        "main": {"summary": "Reuse a compatible main model", "value": {
            "main_model": {"provider": "ollama", "model": "your-model:latest"},
        }},
        "semantic": {"summary": "Local Ollama embeddings", "value": {
            "provider": "ollama", "model": "embeddinggemma:latest",
        }},
    })],
) -> IndexReport:
    """Index all cached issues. Use {} for the saved preference or specify a one-time override."""
    return (await execute(target, body)).result.index


@router.post("/search")
async def search(
    target: Target,
    body: Annotated[SearchRequest, Body(openapi_examples={
        "text": {"summary": "Search with saved preference", "value": {"query": "login crash", "limit": 5}},
        "similar": {"summary": "Similar issues", "value": {"issue_number": 1, "state": "all"}},
        "semantic": {"summary": "Semantic search with Ollama", "value": {
            "provider": "ollama", "model": "embeddinggemma:latest", "query": "cannot sign in",
        }},
    })],
) -> SearchResult:
    """Refresh the local index and rank by cosine similarity. Provide query or issue_number."""
    return (await execute(target, body)).result

@router.post("/issues/{issue_number}/duplicates")
async def duplicates(issue_number: Annotated[int, Path(gt=0)], target: Target,
                     body: DuplicateRequest) -> DuplicateReport:
    """Suggest possible duplicates for review. Use {} for saved settings. Never updates GitHub."""
    run = await execute(target, body, issue_number)
    report = run.result.index
    lexical = report.provider == "local"
    threshold = body.threshold if body.threshold is not None else (0.30 if lexical else 0.80)
    source = next(d for d in run.snapshot.documents if d.number == issue_number)
    try:
        candidates = await asyncio.to_thread(
            detector.detect, run.snapshot, source, lexical=lexical, threshold=threshold,
            state=body.state, limit=body.limit,
        )
    except vectors.VectorError as exc:
        raise HTTPException(502, str(exc)) from None
    return DuplicateReport(issue_number=issue_number, index=report, threshold=threshold, candidates=candidates)
