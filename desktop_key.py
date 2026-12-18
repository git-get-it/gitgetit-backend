"""Display a native prompt for one account. Secrets never cross the renderer bridge."""
import argparse
import time
from tkinter import Tk, messagebox, simpledialog

from pydantic import SecretStr

from app.ai import claude_provider, gemini_provider, openai_provider, openrouter_provider
from app.auth import credentials

PROVIDERS = {"openai": openai_provider, "gemini": gemini_provider,
             "claude": claude_provider, "openrouter": openrouter_provider}


def verify(account_id: int) -> None:
    session = credentials.load()
    if (not session or session.get("account_id") != account_id
            or time.time() >= session.get("expires_at", float("inf"))):
        raise RuntimeError("Account changed or expired.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("provider", choices=PROVIDERS)
    parser.add_argument("account", type=int)
    args = parser.parse_args()
    verify(args.account)
    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    value = simpledialog.askstring("GitGetIt · Credential vault",
        f"Save or replace the {args.provider} API key for GitHub account {args.account}",
        show="*", parent=root)
    if value is None:
        raise SystemExit(2)
    try:
        verify(args.account)
        PROVIDERS[args.provider].save_key(args.account, SecretStr(value))
    except Exception:
        messagebox.showerror("GitGetIt", "Check your session, API key and OS credential vault.", parent=root)
        raise SystemExit(1)
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
