"""SignalRoom FastAPI application factory: wiring, middleware, and lifespan."""

from __future__ import annotations

import inspect
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import GuardrailSettings, Settings
from app.db import GitHubIssuesClient
from app.logging_config import configure_logging
from app.routes import api as api_routes
from app.routes import health as health_routes
from app.routes import twilio as twilio_routes
from app.routes import ws as ws_routes
from app.simulator import mock_prompt_for
from app.state import AppState
from app.tools import ToolRuntime
from app.twilio_client import TwilioGateway, make_gateway
from app.voice_agent import OpenAILLMClient, VoiceAgent

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "signalroom.db"

__all__ = ["PROJECT_ROOT", "ToolRuntime", "app", "create_app", "mock_prompt_for"]


def _default_db_path() -> Path:
    override = os.environ.get("SIGNALROOM_DB_PATH", "").strip()
    return Path(override) if override else DEFAULT_DB_PATH


async def _close_client(name: str, client: Any) -> None:
    aclose = getattr(client, "aclose", None)
    if not callable(aclose):
        return
    try:
        result = aclose()
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.exception("Failed to close %s client", name)


def create_app(
    settings: Settings | None = None,
    *,
    db_path: Path | str | None = None,
    llm: Any | None = None,
    twilio: TwilioGateway | None = None,
    guardrails: GuardrailSettings | None = None,
    github: Any | None = None,
) -> FastAPI:
    configure_logging()
    settings = settings or Settings()
    guardrails = guardrails or settings.build_guardrails()
    if github is None and settings.github_configured:
        github_client: Any = GitHubIssuesClient(
            token=settings.github_token.get_secret_value(),
            repo=settings.github_repo,
        )
    else:
        github_client = github
    state = AppState(
        db_path or _default_db_path(),
        guardrails,
        github=github_client,
        escalation_phone_number=settings.escalation_phone_number or None,
    )
    gateway = twilio if twilio is not None else make_gateway(settings, guardrails)
    llm_client = llm if llm is not None else OpenAILLMClient(settings, guardrails)
    agent = VoiceAgent(
        state=state,
        gateway=gateway,
        llm=llm_client,
        guardrails=guardrails,
        fallback_model=settings.llm_fallback_model or None,
        caller_hash_salt=settings.caller_hash_salt,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await state.shutdown()
            await _close_client("LLM", llm_client)
            await _close_client("GitHub", github_client)

    app = FastAPI(title="SignalRoom", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.guardrails = guardrails
    app.state.app_state = state
    app.state.store = state
    app.state.gateway = gateway
    app.state.llm = llm_client
    app.state.agent = agent
    app.state.github = github_client

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health_routes.create_router(settings))
    app.include_router(
        api_routes.create_router(
            state=state,
            settings=settings,
            gateway=gateway,
            agent=agent,
            guardrails=guardrails,
        )
    )
    app.include_router(twilio_routes.create_router(state=state, settings=settings))
    app.include_router(
        ws_routes.create_router(
            state=state,
            settings=settings,
            guardrails=guardrails,
            gateway=gateway,
            agent=agent,
        )
    )
    return app


app = create_app()
