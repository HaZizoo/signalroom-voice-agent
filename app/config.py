"""Application settings and guardrail defaults."""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.languages import DEFAULT_LANGUAGE_HINTS, parse_language_hints

E164_PATTERN = re.compile(r"^\+[1-9][0-9]{7,14}$")
DOMAIN_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::[0-9]{1,5})?$")
GITHUB_REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BROWSER_CALL_UNAVAILABLE_REASON = (
    "Browser calling activates once Twilio API Key & TwiML App SID are "
    "configured in live mode."
)

# ConversationRelay tuning defaults (Deepgram Flux + ElevenLabs v4 Turbo).
# ElevenLabs v4/v4_turbo voices reject numeric speed multipliers other than 1.0,
# so the voice value must never get a speed suffix appended.
DEFAULT_TRANSCRIPTION_PROVIDER = "Deepgram"
DEFAULT_SPEECH_MODEL = "flux"
DEFAULT_EOT_THRESHOLD = "0.8"
DEFAULT_SPEECH_TIMEOUT = "3000"
DEFAULT_TTS_PROVIDER = "ElevenLabs"
DEFAULT_TTS_VOICE = "UgBBYS2sOqTuMpoF3BR0-v4_turbo"
DEFAULT_INTERRUPT_SENSITIVITY = "medium"
DEFAULT_IGNORE_BACKCHANNEL = True
DEFAULT_ECHO_PROMPT_FILTERING = True
DEFAULT_CALL_SILENCE_PROMPT_SECONDS = 14.0
DEFAULT_SPEECH_HINTS = (
    "payments-worker,checkout-api,auth-gateway,SEV-1,SEV-2,SignalRoom,rollback,INC-001"
)


class GuardrailSettings(BaseModel):
    """Hard limits for calls, outbound dialing, and LLM work."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_call_seconds: float = Field(default=240.0, gt=0)
    outbound_rate_limit: int = Field(default=3, ge=1)
    outbound_rate_window_seconds: float = Field(default=600.0, gt=0)
    # Anti-fraud pacing shared by every outbound entry point (calls + Chaos Switch).
    outbound_global_rpm: int = Field(default=5, ge=1)
    outbound_daily_cap: int = Field(default=50, ge=1)
    llm_timeout_seconds: float = Field(default=15.0, gt=0)
    max_tool_rounds: int = Field(default=5, ge=0, le=10)
    max_tool_calls_per_turn: int = Field(default=6, ge=0, le=50)
    max_spoken_sentences: int = Field(default=2, ge=1, le=10)
    # <= 0 disables the app-level silence check-in timer entirely.
    silence_prompt_seconds: float = Field(
        default=DEFAULT_CALL_SILENCE_PROMPT_SECONDS, allow_inf_nan=False
    )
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
    llm_fallback_model: str = ""
    twilio_account_sid: str = ""
    twilio_auth_token: SecretStr = SecretStr("")
    twilio_phone_number: str = ""
    # Optional browser-calling credentials (Twilio API Key + TwiML App).
    twilio_api_key_sid: str = ""
    twilio_api_key_secret: SecretStr = SecretStr("")
    twilio_twiml_app_sid: str = ""
    voice_token_ttl_seconds: int = Field(default=900, gt=0, le=86400)
    public_domain: str = Field(min_length=1)
    public_base_url: str = ""
    twilio_mock_mode: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    github_token: SecretStr = SecretStr("")
    github_repo: str = ""
    # Optional HMAC salt for opaque caller handles sent to the LLM. Blank uses the dev fallback.
    caller_hash_salt: str = ""

    # ConversationRelay tuning (Deepgram Flux transcription, ElevenLabs v4 Turbo TTS)
    twilio_transcription_provider: str = DEFAULT_TRANSCRIPTION_PROVIDER
    twilio_speech_model: str = DEFAULT_SPEECH_MODEL
    twilio_eot_threshold: str = DEFAULT_EOT_THRESHOLD
    twilio_speech_timeout: str = DEFAULT_SPEECH_TIMEOUT
    twilio_tts_provider: str = DEFAULT_TTS_PROVIDER
    twilio_tts_voice: str = DEFAULT_TTS_VOICE
    twilio_interrupt_sensitivity: str = DEFAULT_INTERRUPT_SENSITIVITY
    twilio_ignore_backchannel: bool = DEFAULT_IGNORE_BACKCHANNEL
    twilio_speech_hints: str = DEFAULT_SPEECH_HINTS
    # Suppress speakerphone echo so it never triggers a false barge-in.
    conversation_relay_echo_filtering: bool = DEFAULT_ECHO_PROMPT_FILTERING
    conversation_relay_multilingual: bool = True
    conversation_relay_language_hints: str = DEFAULT_LANGUAGE_HINTS
    twilio_validate_signatures: bool = True
    escalation_phone_number: str = ""
    # Outbound anti-fraud controls. Empty token/prefix defaults keep the open demo behavior.
    allowed_phone_prefixes: str = ""
    demo_access_token: SecretStr = SecretStr("")
    outbound_global_rpm: int = Field(default=5, ge=1)
    outbound_daily_cap: int = Field(default=50, ge=1)
    # App-level silence check-in delay in seconds; <= 0 disables the timer.
    call_silence_prompt_seconds: float = Field(
        default=DEFAULT_CALL_SILENCE_PROMPT_SECONDS, allow_inf_nan=False
    )

    def build_guardrails(self) -> GuardrailSettings:
        """Process guardrails, including outbound caps and the silence timer."""

        return GuardrailSettings(
            outbound_global_rpm=self.outbound_global_rpm,
            outbound_daily_cap=self.outbound_daily_cap,
            silence_prompt_seconds=self.call_silence_prompt_seconds,
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def allowed_phone_prefix_list(self) -> list[str]:
        return [prefix.strip() for prefix in self.allowed_phone_prefixes.split(",") if prefix.strip()]

    @property
    def demo_token_enabled(self) -> bool:
        return bool(self.demo_access_token.get_secret_value().strip())

    @property
    def twilio_api_key_secret_value(self) -> str:
        return self.twilio_api_key_secret.get_secret_value().strip()

    @property
    def browser_calling_configured(self) -> bool:
        """True only when live mode has every credential needed to mint a Voice JWT."""

        return bool(
            not self.twilio_mock_mode
            and self.twilio_account_sid.strip()
            and self.twilio_api_key_sid.strip()
            and self.twilio_api_key_secret_value
            and self.twilio_twiml_app_sid.strip()
        )

    @property
    def voice_token_mode(self) -> Literal["live", "mock", "unconfigured"]:
        if self.twilio_mock_mode:
            return "mock"
        return "live" if self.browser_calling_configured else "unconfigured"

    @property
    def browser_call_enabled(self) -> bool:
        """Mirror POST /api/voice/token: only live mode with credentials can call."""

        return self.voice_token_mode == "live"

    @property
    def browser_call_reason(self) -> str | None:
        if self.browser_call_enabled:
            return None
        return BROWSER_CALL_UNAVAILABLE_REASON

    @property
    def github_configured(self) -> bool:
        return bool(self.github_token.get_secret_value().strip()) and bool(
            GITHUB_REPO_PATTERN.fullmatch(self.github_repo)
        )

    @property
    def public_http_base(self) -> str:
        """Public HTTPS base URL used to rebuild Twilio-signed request URLs."""

        if self.public_base_url:
            return self.public_base_url.rstrip("/")
        return f"https://{self.public_domain}"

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

    @field_validator("public_base_url")
    @classmethod
    def _validate_public_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("PUBLIC_BASE_URL must be a valid http:// or https:// URL.")
        return value.rstrip("/")

    @field_validator(
        "twilio_transcription_provider",
        "twilio_speech_model",
        "twilio_tts_provider",
        "twilio_tts_voice",
        "twilio_interrupt_sensitivity",
        "twilio_eot_threshold",
        "twilio_speech_timeout",
    )
    @classmethod
    def _validate_twilio_tuning_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Twilio ConversationRelay tuning values must not be empty.")
        return value.strip()

    @field_validator("conversation_relay_language_hints")
    @classmethod
    def _validate_language_hints(cls, value: str) -> str:
        return ",".join(parse_language_hints(value))

    @field_validator("twilio_eot_threshold")
    @classmethod
    def _validate_eot_threshold(cls, value: str) -> str:
        # Deepgram Flux end-of-turn threshold is tuned within 0.5-0.9.
        try:
            numeric = float(value)
        except ValueError as exc:
            raise ValueError("TWILIO_EOT_THRESHOLD must be between 0.5 and 0.9.") from exc
        if not 0.5 <= numeric <= 0.9:
            raise ValueError("TWILIO_EOT_THRESHOLD must be between 0.5 and 0.9.")
        return value

    @field_validator("twilio_speech_timeout")
    @classmethod
    def _validate_speech_timeout(cls, value: str) -> str:
        if value.lower() == "auto":
            return value
        if not value.isdigit() or int(value) <= 0:
            raise ValueError("TWILIO_SPEECH_TIMEOUT must be a positive millisecond value or auto.")
        return value

    @field_validator("escalation_phone_number")
    @classmethod
    def _validate_escalation_phone(cls, value: str) -> str:
        if value and not E164_PATTERN.fullmatch(value):
            raise ValueError("ESCALATION_PHONE_NUMBER must be E.164 when set.")
        return value

    @field_validator("allowed_phone_prefixes")
    @classmethod
    def _validate_allowed_phone_prefixes(cls, value: str) -> str:
        prefixes = [prefix.strip() for prefix in value.split(",") if prefix.strip()]
        for prefix in prefixes:
            if not re.fullmatch(r"\+[1-9][0-9]{0,3}", prefix):
                raise ValueError(
                    "ALLOWED_PHONE_PREFIXES must be comma-separated country prefixes like +1,+49."
                )
        return ",".join(prefixes)

    @model_validator(mode="after")
    def _validate_twilio_requirements(self) -> Settings:
        if "twilio_validate_signatures" not in self.model_fields_set:
            self.twilio_validate_signatures = not self.twilio_mock_mode
        if self.twilio_mock_mode:
            return self
        if not self.twilio_account_sid:
            raise ValueError("TWILIO_ACCOUNT_SID is required when TWILIO_MOCK_MODE=false.")
        if not self.twilio_auth_token.get_secret_value().strip():
            raise ValueError("TWILIO_AUTH_TOKEN is required when TWILIO_MOCK_MODE=false.")
        if not E164_PATTERN.fullmatch(self.twilio_phone_number):
            raise ValueError("TWILIO_PHONE_NUMBER must be E.164 when TWILIO_MOCK_MODE=false.")
        return self
