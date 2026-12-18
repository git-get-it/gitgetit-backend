"""One GitHub session per OS user and GitHub App client ID."""
import json
import sys
import time

from typing import Annotated, NotRequired, Protocol, TypedDict, cast

from pydantic import Field, TypeAdapter

from app.config import settings

SERVICE = "issue-auto-triage.github"


Token = Annotated[str, Field(min_length=1)]
Lifetime = Annotated[int, Field(ge=0)]


class OAuthReply(TypedDict, total=False):
    error: str
    access_token: Token
    refresh_token: Token
    expires_in: Lifetime
    refresh_token_expires_in: Lifetime
    device_code: str
    user_code: str
    verification_uri: str
    interval: int


class StoredSession(TypedDict):
    access_token: Token
    refresh_token: NotRequired[Token]
    account_id: NotRequired[int]
    expires_at: NotRequired[float]
    refresh_token_expires_at: NotRequired[float]


_session_adapter = TypeAdapter(StoredSession)


class CredentialVault(Protocol):
    def get_password(self, service: str, username: str, /) -> str | None: ...
    def set_password(self, service: str, username: str, password: str, /) -> None: ...
    def delete_password(self, service: str, username: str, /) -> None: ...


def backend() -> CredentialVault:
    # Select native implementations explicitly to exclude plaintext fallbacks.
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Vault
    elif sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as Vault
    elif sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring as Vault
    else:
        raise RuntimeError("Unsupported credential vault")
    # Keyring wraps set_password and loses its signature during static analysis.
    return cast(CredentialVault, Vault())


def save(result: OAuthReply, account_id: int | None = None) -> None:
    token = result.get("access_token")
    if not token:
        raise ValueError("Missing access token")
    record: StoredSession = {"access_token": token}
    if account_id is not None:
        record["account_id"] = account_id
    refresh = result.get("refresh_token")
    if refresh:
        record["refresh_token"] = refresh
    now = time.time()
    if "expires_in" in result:
        record["expires_at"] = now + result["expires_in"]
    if "refresh_token_expires_in" in result:
        record["refresh_token_expires_at"] = now + result["refresh_token_expires_in"]
    store(record)


def store(record: StoredSession) -> None:
    backend().set_password(SERVICE, settings.github_client_id, json.dumps(record))


def load() -> StoredSession | None:
    raw = backend().get_password(SERVICE, settings.github_client_id)
    if raw is None:
        return None
    return _session_adapter.validate_json(raw, strict=True)


def clear() -> None:
    vault = backend()
    if vault.get_password(SERVICE, settings.github_client_id) is not None:
        vault.delete_password(SERVICE, settings.github_client_id)


def status() -> str:
    record = load()
    if not record:
        return "disconnected"
    if time.time() >= record.get("expires_at", float("inf")):
        return "expired"
    return "connected"
