from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    github_client_id: str
    github_webhook_secret: SecretStr | None = None
    github_app_slug: str = "issue-auto-triage"

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().with_name(".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )


# BaseSettings resolves required fields from the environment and app/.env.
settings = Settings.model_validate({})

