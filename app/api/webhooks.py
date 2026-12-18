"""Authenticated wake-up signals only. Never apply issue data from deliveries."""
import asyncio
import hashlib
import hmac
import re
from collections import deque

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, ValidationError

from app.config import settings

router = APIRouter()
MAX_BYTES = 25 * 1024 * 1024
EVENTS = {"issues", "issue_comment", "label", "milestone", "sub_issues", "issue_dependencies"}


class RepositoryRef(BaseModel):
    id: int = Field(strict=True, gt=0)


class Delivery(BaseModel):
    repository: RepositoryRef


class Inbox:
    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.pending: set[int] = set()
        self.recent: deque[tuple[str, str]] = deque(maxlen=2048)

    def notify(self, repo: int, delivery: str, signature: str) -> None:
        if any(delivery == old or signature == digest for old, digest in self.recent):
            return
        if len(self.pending) >= 512 and repo not in self.pending:
            raise HTTPException(503, "Webhook queue full.")
        self.recent.append((delivery, signature))
        self.pending.add(repo)
        self.ready.set()

    def drain(self) -> frozenset[int]:
        result = frozenset(self.pending)
        self.pending.clear()
        self.ready.clear()
        return result


@router.post("/webhooks/github", status_code=202)
async def receive(request: Request) -> Response:
    """Verify the raw delivery and wake the desktop scheduler."""
    secret = settings.github_webhook_secret
    if not secret or not secret.get_secret_value().strip():
        raise HTTPException(503, "Webhooks disabled.")
    signature = request.headers.get("x-hub-signature-256", "")
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature):
        raise HTTPException(401, "Invalid signature.")
    digest = hmac.new(secret.get_secret_value().encode(), digestmod=hashlib.sha256)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "Delivery too large.")
        digest.update(chunk)
        raw.extend(chunk)
    if not hmac.compare_digest(signature, "sha256=" + digest.hexdigest()):
        raise HTTPException(401, "Invalid signature.")
    event = request.headers.get("x-github-event")
    if event not in EVENTS:
        return Response(status_code=204)
    delivery = request.headers.get("x-github-delivery", "")
    if not delivery or len(delivery) > 128:
        raise HTTPException(400, "Missing or invalid delivery ID.")
    try:
        repo = Delivery.model_validate_json(raw).repository.id
    except ValidationError:
        raise HTTPException(400, "Invalid repository payload.") from None
    inbox: Inbox = request.app.state.webhooks
    inbox.notify(repo, delivery, signature)
    return Response(status_code=202)
