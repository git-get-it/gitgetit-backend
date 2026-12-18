"""Configure a key locally without passing secrets through URLs or Swagger."""
import sys
import time
from collections.abc import Callable
from getpass import getpass

from pydantic import SecretStr

from app.ai.openai_provider import save_key
from app.auth.credentials import load


def configure(provider: str, save: Callable[[int, SecretStr], None]) -> None:
    record = load()
    account_id = record.get("account_id") if record else None
    if not account_id or record is None or time.time() >= record.get("expires_at", float("inf")):
        sys.exit("Verify your GitHub account with GET /auth/github/me first.")
    if not sys.stdin.isatty():
        sys.exit("Run this command in an interactive terminal.")
    key = SecretStr(getpass(f"{provider} API key for GitHub account {account_id} (hidden): "))
    save(account_id, key)
    print(f"Saved in the OS credential vault. No {provider} request was made.")


def main() -> None:
    configure("OpenAI", save_key)


if __name__ == "__main__":
    main()
