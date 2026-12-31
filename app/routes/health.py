"""Health-check router."""

from __future__ import annotations

from fastapi import APIRouter

from app.config import Settings
from app.models import HealthResponse


def create_router(settings: Settings) -> APIRouter:
    router = APIRouter()

    @router.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            twilio_mock_mode=settings.twilio_mock_mode,
            browser_call_enabled=settings.browser_call_enabled,
            browser_call_reason=settings.browser_call_reason,
            service="signalroom",
        )

    return router
