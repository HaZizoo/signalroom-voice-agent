"""FastAPI routers, wired together by `app.main`."""

from __future__ import annotations

from app.models import ErrorDetail


def error_detail(code: str, message: str) -> dict[str, str]:
    return ErrorDetail(code=code, message=message).model_dump(mode="json")
