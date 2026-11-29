"""Load PHANTOM settings from the repository environment file."""

from argparse import ArgumentParser
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .infrastructure.database import DEFAULT_DB_PATH


ModelProvider = Literal["openai", "google"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[1] / ".env",
        env_file_encoding="utf-8-sig",
        env_ignore_empty=True,
        extra="ignore",
    )

    llm_provider: ModelProvider = "openai"
    openai_model: str | None = Field(
        default=None, validation_alias=AliasChoices("OPENAI_MODEL", "PHANTOM_MODEL"),
    )
    openai_api_key: SecretStr | None = None
    google_model: str | None = None
    google_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("GOOGLE_API_KEY", "GEMINI_API_KEY"),
    )
    phantom_db_path: Path = DEFAULT_DB_PATH

    @property
    def model_name(self) -> str | None:
        return self.google_model if self.llm_provider == "google" else self.openai_model

    @property
    def api_key(self) -> SecretStr | None:
        return self.google_api_key if self.llm_provider == "google" else self.openai_api_key

    def require_api_key(self) -> SecretStr:
        key = self.api_key
        if not key:
            setting = "GOOGLE_API_KEY" if self.llm_provider == "google" else "OPENAI_API_KEY"
            raise ValueError(f"Set {setting} in the repository .env or in the environment.")
        return key


def resolve_cli_model(
    parser: ArgumentParser, settings: Settings, *, offline: bool, model: str | None,
) -> str | None:
    if offline:
        return None
    model_name = model or settings.model_name
    if not model_name:
        model_setting = "GOOGLE_MODEL" if settings.llm_provider == "google" else "OPENAI_MODEL"
        parser.error(f"Set {model_setting} in the repository .env, pass --model, or choose --offline.")
    try:
        settings.require_api_key()
    except ValueError as error:
        parser.error(str(error))
    return model_name
