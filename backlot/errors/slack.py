"""Slack's JSON media type.

Measured against slack.com/api on 2026-10-10 and 2026-12-10: served method answers,
``not_authed``, ``invalid_auth`` and ``unknown_method`` all carry
``Content-Type: application/json; charset=utf-8``. Router 404/405 answers keep FastAPI's body
and default media type.
"""

from __future__ import annotations

PREFIX = "/slack"

#: The `content-type` real Slack puts on its JSON answers.
JSON_MEDIA_TYPE = "application/json; charset=utf-8"


def owns(path: str) -> bool:
    return path == PREFIX or path.startswith(f"{PREFIX}/")


def http_body(path: str, exc, query=None) -> dict | None:
    """None: Slack answers its own refusals at 200, and router HTTPExceptions keep FastAPI's."""
    return None


def validation_body(path: str, errors) -> None:
    """None: request-validation failures keep FastAPI's own 422 body."""
    return None


def json_media_type(path: str, status_code: int) -> str | None:
    """:data:`JSON_MEDIA_TYPE` for Slack's 200 JSON answers; ``None`` leaves non-200 router
    answers untouched."""
    return JSON_MEDIA_TYPE if status_code == 200 else None
