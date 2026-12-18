"""Store a user-supplied OpenRouter key in the current account's OS vault."""
from app.ai.configure_openai import configure
from app.ai.openrouter_provider import save_key


if __name__ == "__main__":
    configure("OpenRouter", save_key)
