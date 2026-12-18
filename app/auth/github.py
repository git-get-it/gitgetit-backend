import asyncio
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, ParamSpec, TypeVar

from pydantic import TypeAdapter

import httpx
from fastapi import APIRouter, HTTPException, Response

from app.config import settings
from app.auth import credentials
from app.github.client import GitHubProfile, fetch_profile

router = APIRouter()


@dataclass
class Flow:
    device_code: str
    expires: float
    interval: int
    next_poll: float
    status: str = "pending"
    polling: bool = False


flows: dict[str, Flow] = {}
session_lock = asyncio.Lock()


P = ParamSpec("P")
T = TypeVar("T")
SessionStatus = Literal["disconnected", "expired", "connected"]
_oauth_reply = TypeAdapter(credentials.OAuthReply)


async def vault_call(operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    except Exception:
        # Native vault errors can contain sensitive details.
        raise HTTPException(503, "Cannot access OS credential vault. Check keyring installation and vault access.") from None


async def current_session() -> tuple[SessionStatus, str | None]:
    """Return (status, token) for internal use. Serialize single-use refreshes."""
    async with session_lock:
        record = await vault_call(credentials.load)
        if not record:
            return "disconnected", None
        now = time.time()
        if now < record.get("expires_at", float("inf")):
            return "connected", record["access_token"]
        refresh = record.get("refresh_token")
        if not refresh or now >= record.get("refresh_token_expires_at", float("inf")):
            return "expired", None

        result = await github_post(
            "oauth/access_token", grant_type="refresh_token", refresh_token=refresh
        )
        if result.get("error") in ("bad_refresh_token", "invalid_grant"):
            await vault_call(credentials.clear)
            flows.clear()
            return "expired", None
        token = result.get("access_token")
        if result.get("error") or not token or not result.get("refresh_token") or not result.get("expires_in"):
            raise HTTPException(502, "GitHub could not refresh the session.")
        await vault_call(credentials.save, result, record.get("account_id"))
        return "connected", token


@router.get("/session")
async def session(response: Response) -> dict[str, str]:
    """Restore the saved session and refresh an expired access token on demand."""
    response.headers["Cache-Control"] = "no-store"
    status, _ = await current_session()
    return {"status": status}


@router.get("/me")
async def github_me(response: Response) -> GitHubProfile:
    """Fetch the signed-in user's public profile fields from GitHub."""
    response.headers["Cache-Control"] = "no-store"
    _, token = await current_session()
    if not token:
        raise HTTPException(401, "Sign in to GitHub first.")
    return await verified_profile(token)


async def verified_profile(token: str) -> GitHubProfile:
    profile = await fetch_profile(token)
    async with session_lock:
        record = await vault_call(credentials.load)
        if not record or record["access_token"] != token:
            raise HTTPException(401, "Session changed. Retry the request.")
        if record.get("account_id") != profile.id:
            record["account_id"] = profile.id
            await vault_call(credentials.store, record)
    return profile


@router.post("/logout")
async def logout() -> dict[str, str]:
    """Remove local credentials and cancel pending flows. GitHub grants remain unchanged."""
    async with session_lock:
        flows.clear()
        await vault_call(credentials.clear)
    return {"status": "disconnected"}


async def github_post(path: str, **fields: str) -> credentials.OAuthReply:
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "https://github.com/login/" + path,
                data={"client_id": settings.github_client_id, **fields},
                headers={"Accept": "application/json"},
            )
            if response.status_code in (400, 401, 403, 404, 422):
                try:
                    error = _oauth_reply.validate_json(response.content, strict=True).get("error")
                except ValueError:
                    error = None
                if error:
                    return {"error": error}
            response.raise_for_status()
            return _oauth_reply.validate_json(response.content, strict=True)
    except httpx.TimeoutException:
        raise HTTPException(504, "GitHub authorization request timed out.") from None
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise HTTPException(502, f"GitHub returned HTTP {status}.") from None
    except httpx.ConnectError as exc:
        detail = "Cannot connect to github.com. Check network and proxy settings."
        if "10013" in str(exc):
            detail = "Windows blocked the connection to github.com (10013)."
        elif "CERTIFICATE_VERIFY_FAILED" in str(exc):
            detail = "TLS certificate verification failed for the GitHub connection."
        raise HTTPException(502, detail) from None
    except ValueError:
        raise HTTPException(502, "Expected JSON from GitHub but received an invalid response.") from None
    except httpx.HTTPError:
        raise HTTPException(502, "GitHub authorization service unavailable.") from None


def required_code(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(502, "GitHub could not start device authorization.")
    return value


@router.post("/login", responses={
    502: {"description": "GitHub connection or authorization error"},
    504: {"description": "GitHub request timed out"},
})
async def github_login(response: Response) -> dict[str, str | int]:
    """Start authorization. Display the user code and poll the status endpoint."""
    response.headers["Cache-Control"] = "no-store"
    await vault_call(credentials.status)
    data = await github_post("device/code")
    if data.get("error") in ("incorrect_client_credentials", "invalid_client"):
        raise HTTPException(502, "GitHub rejected the client ID. Check GITHUB_CLIENT_ID.")
    if data.get("error") == "device_flow_disabled":
        raise HTTPException(502, "Enable Device Flow in the GitHub App settings.")
    device = required_code(data.get("device_code"))
    user_code = required_code(data.get("user_code"))
    uri = required_code(data.get("verification_uri"))

    now = time.monotonic()
    for key, flow in list(flows.items()):
        if now >= flow.expires + 60:
            del flows[key]
    interval = data.get("interval", 5)
    lifetime = data.get("expires_in", 900)
    if any(type(value) is not int or value <= 0 for value in (interval, lifetime)):
        raise HTTPException(502, "Invalid GitHub authorization timing.")
    if uri != "https://github.com/login/device":
        raise HTTPException(502, "Unexpected GitHub verification URL.")
    flow_id = secrets.token_urlsafe(24)
    flows[flow_id] = Flow(device, now + lifetime, interval, now + interval)
    return {
        "flow_id": flow_id,
        "user_code": user_code,
        "verification_uri": uri,
        "expires_in": lifetime,
        "interval": interval,
    }


@router.get("/status/{flow_id}")
async def github_auth_status(flow_id: str, response: Response) -> dict[str, str]:
    """Each status check advances the flow when GitHub's polling interval allows."""
    response.headers["Cache-Control"] = "no-store"
    flow = flows.get(flow_id)
    if flow is None:
        raise HTTPException(404, "Unknown authorization flow.")
    now = time.monotonic()
    if flow.status != "pending" or flow.polling:
        return {"status": flow.status}
    if now >= flow.expires:
        flow.status = "expired"
        flow.device_code = ""
    elif now >= flow.next_poll:
        flow.polling = True
        try:
            result = await github_post(
                "oauth/access_token",
                device_code=flow.device_code,
                grant_type="urn:ietf:params:oauth:grant-type:device_code",
            )
            error = result.get("error")
            if error == "slow_down":
                delay = result.get("interval")
                flow.interval = max(flow.interval + 5, delay if type(delay) is int else 0)
            elif not error and result.get("access_token"):
                async with session_lock:
                    if flows.get(flow_id) is not flow:
                        raise HTTPException(404, "Authorization cancelled.")
                    flow.device_code = ""
                    try:
                        await vault_call(credentials.save, result)
                    except HTTPException:
                        flow.status = "failed"
                        raise
                    flows.clear()
                    flows[flow_id] = flow
                    flow.status = "connected"
            elif error != "authorization_pending":
                flow.status = {
                    "access_denied": "denied",
                    "expired_token": "expired",
                }.get(error or "", "failed")
            if flow.status != "pending":
                flow.device_code = ""
        finally:
            flow.next_poll = time.monotonic() + flow.interval
            flow.polling = False
    return {"status": flow.status}
