from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.organize import router as organize_router
from app.api.classification import router as classification_router
from app.api.actions import router as actions_router
from app.api.automation import router as automation_router, scheduler
from app.api.webhooks import router as webhook_router
from app.api.workspace import router as workspace_router
from app.api.commands import router as commands_router
from app.api.cache import router as cache_router
from app.api.search import router as search_router, settings_router
from app.api.triage import router as triage_router, worker
from app.database.session import lifespan as database_lifespan
from app.auth.github import router as github_auth_router
from app.github.installations import router as installations_router
from app.github.issues import router as issues_router
from app.github.repositories import router as repositories_router
from app.github.sync import router as sync_router


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    async with database_lifespan(app), worker(app), scheduler(app):
        yield


app = FastAPI(
    lifespan=lifespan,
    title="GitHub Auto-Triage",
    description="AI-powered GitHub issue management",
    version="0.1.0"
)


# A local development server still receives requests from unrelated browser tabs.
@app.middleware("http")
async def require_same_origin(request: Request, call_next: RequestResponseEndpoint) -> Response:
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if ((origin is not None and origin != expected)
            or request.headers.get("sec-fetch-site") == "cross-site"):
        return JSONResponse({"detail": "Cross-origin request denied."}, status_code=403)
    return await call_next(request)


app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


# Root endpoint
@app.get("/")
def root():
    return {
        "message": "GitHub Auto-Triage API",
        "status": "running"
    }


# Health check endpoint
@app.get("/health")
def health_check():
    return {
        "status": "healthy"
    }


# GitHub authentication routes
app.include_router(
    github_auth_router,
    prefix="/auth/github",
    tags=["GitHub Authentication"]
)

app.include_router(installations_router, prefix="/github", tags=["GitHub"])
app.include_router(repositories_router, prefix="/github", tags=["GitHub"])
app.include_router(issues_router, prefix="/github", tags=["GitHub Issues"])
app.include_router(sync_router, prefix="/github", tags=["Repository Sync"])
app.include_router(cache_router, prefix="/cache", tags=["Local Cache"])
app.include_router(classification_router, prefix="/ai", tags=["AI Classification"])
app.include_router(triage_router, prefix="/ai", tags=["Background Triage"])
app.include_router(settings_router, prefix="/ai", tags=["Issue Search"])
app.include_router(search_router, prefix="/ai", tags=["Issue Search"])
app.include_router(commands_router, prefix="/ai", tags=["Issue Commands"])
app.include_router(actions_router, prefix="/github", tags=["Issue Actions"])
app.include_router(organize_router, prefix="/workspace", tags=["Topics and offline triage"])
app.include_router(workspace_router, prefix="/workspace", tags=["Issue Workspace"])
app.include_router(automation_router, prefix="/workspace", tags=["Automation"])

app.include_router(webhook_router, tags=["GitHub Webhooks"])
