"""Application settings and guardrail defaults."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

E164_PATTERN = re.compile(r"^\+[1-9][0-9]{7,14}$")
DOMAIN_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GuardrailSettings(BaseModel):
    """Hard limits for calls, outbound dialing, and LLM work."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_call_seconds: float = Field(default=240.0, gt=0)
    outbound_rate_limit: int = Field(default=3, ge=1)
    outbound_rate_window_seconds: float = Field(default=600.0, gt=0)
    llm_timeout_seconds: float = Field(default=15.0, gt=0)
    max_tool_rounds: int = Field(default=5, ge=0, le=10)
    max_tool_calls_per_turn: int = Field(default=6, ge=0, le=50)
    max_spoken_sentences: int = Field(default=2, ge=1, le=10)
    silence_prompt_seconds: float = Field(default=12.0, gt=0)
    silence_hangup_seconds: float = Field(default=25.0, gt=0)


class Settings(BaseSettings):
    """Environment-backed settings loaded from `.env` and the process environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        str_strip_whitespace=True,
    )

    openai_api_key: SecretStr
    llm_base_url: str
    llm_model: str = Field(min_length=1)
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_phone_number: str = ""
    public_domain: str = Field(min_length=1)
    twilio_mock_mode: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    github_token: SecretStr = SecretStr("")
    github_repo: str = ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def github_configured(self) -> bool:
        return bool(self.github_token.get_secret_value().strip()) and bool(
            GITHUB_REPO_PATTERN.fullmatch(self.github_repo)
        )

    @field_validator("openai_api_key")
    @classmethod
    def _validate_openai_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("OPENAI_API_KEY must not be empty.")
        return value

    @field_validator("llm_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("LLM_BASE_URL must be a valid http:// or https:// URL.")
        return value

    @field_validator("github_repo")
    @classmethod
    def _validate_github_repo(cls, value: str) -> str:
        if value and not GITHUB_REPO_PATTERN.fullmatch(value):
            raise ValueError("GITHUB_REPO must use the owner/repo format.")
        return value

    @field_validator("public_domain")
    @classmethod
    def _validate_public_domain(cls, value: str) -> str:
        if not DOMAIN_PATTERN.fullmatch(value) or ".." in value:
            raise ValueError("PUBLIC_DOMAIN must be a hostname or hostname:port without a scheme or path.")
        if ":" in value:
            port = int(value.rsplit(":", 1)[1])
            if not 1 <= port <= 65535:
                raise ValueError("PUBLIC_DOMAIN port must be between 1 and 65535.")
        return value

    @model_validator(mode="after")
    def _validate_twilio_requirements(self) -> "Settings":
        if self.twilio_mock_mode:
            return self
        if not self.twilio_account_sid:
            raise ValueError("TWILIO_ACCOUNT_SID is required when TWILIO_MOCK_MODE=false.")
        if not self.twilio_auth_token.get_secret_value().strip():
            raise ValueError("TWILIO_AUTH_TOKEN is required when TWILIO_MOCK_MODE=false.")
        if not E164_PATTERN.fullmatch(self.twilio_phone_number):
            raise ValueError("TWILIO_PHONE_NUMBER must be E.164 when TWILIO_MOCK_MODE=false.")
        return self
