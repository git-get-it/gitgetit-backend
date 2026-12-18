"""Store a user-supplied Claude key in the current account's OS vault."""
from app.ai.claude_provider import save_key
from app.ai.configure_openai import configure


if __name__ == "__main__":
    configure("Claude", save_key)
