"""Configure Gemini for the verified GitHub account."""
from app.ai.configure_openai import configure
from app.ai.gemini_provider import save_key


if __name__ == "__main__":
    configure("Gemini", save_key)
