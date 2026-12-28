"""Per-vendor error envelopes, and the dispatch that picks one by request path.

FastAPI's default error body is ``{"detail": …}``, which no real client parses: an Atlassian client
reads ``message``, ``google-api-python-client`` builds its ``HttpError`` from ``error.message``, and
both branch on fields that body does not have. So the vendors whose clients we drive get their own
envelope, one module each (:mod:`backlot.errors.atlassian`, :mod:`backlot.errors.google`), and
``backlot.main``'s exception handlers ask here rather than carrying a branch per vendor.

A module in ``_ENVELOPES`` provides:

- ``owns(path)`` — whether this vendor shapes errors for that path.
- ``http_body(path, exc, query, method)`` — the body for an ``HTTPException``. The exception
  itself, because a vendor may carry its extra fields as attributes on it (Google does), the
  request's query parameters, because one vendor's envelope depends on one (Google's `$.xgafv`),
  and the request method, because a GitHub greedy `:path` route yields to an unserved write on its
  sub-resource path.
- ``validation_body(path, errors)`` — the status and body for a request-validation failure, or
  ``None`` to keep FastAPI's own 422. Google is the one that keeps it: its editor APIs answer a bad
  *parameter* through a router-raised ``GoogleError``, so the validator is not the path that
  reports one.
- ``method_not_allowed(path, method)``, optional — the vendor's own 405, as an exception carrying
  its body, media type and headers. The router raises a 405 before any vendor code runs, so a
  vendor whose 405 differs from the shape its other refusals take says so here. Atlassian and S3
  implement it. What Atlassian's two products answer is in
  :func:`backlot.errors.atlassian.method_not_allowed`, which its own catch-all route raises rather
  than the router, because that route matches every method on every path it owns. S3 answers a
  method it defines nothing for with a 400 rather than a 405
  (:func:`backlot.errors.s3.method_not_allowed`). A vendor without it keeps the shared envelope.
- ``head_content_length(request, status_code)``, optional — whether a `HEAD` declares the length
  of the body its `GET` would have carried. The whole REQUEST, because Google's answer turns on
  whether the GET was a download, Notion's on the `Accept` the root was asked with and GitHub's
  on whether its GET was gzipped, none of which the path says. A vendor without it declares the
  length; Atlassian, GitHub, Google and Notion implement it, and which of their answers declare
  one is :func:`backlot.errors.atlassian.head_content_length`,
  :func:`backlot.errors.github.head_content_length`,
  :func:`backlot.errors.google.head_content_length` and
  :func:`backlot.errors.notion.head_content_length`.
- ``head_method_not_allowed(request, response)``, optional — the answer to a `HEAD` the vendor's
  backend refuses rather than answering as the `GET`, given the `GET`'s ``response``, or ``None``
  where the `HEAD` is that answer with the body left off. GitHub implements it, for the agents
  backend's 405 (:func:`backlot.errors.github.head_method_not_allowed`).
- ``json_media_type(path, status_code)``, optional — the `content-type` the vendor puts on a JSON
  body answered at that path with that status, when it is measured to differ from FastAPI's bare
  `application/json`. GitHub, Atlassian and Notion implement it — Atlassian's names Jira's charset
  and keeps Confluence on the bare type, Notion's names its charset on every JSON answer; a vendor
  without it keeps the default, which is not a claim about what real sends.
- ``uppercase_control_hex``, optional — whether the vendor writes a control character's
  `\\u` escape in upper-case hex, where ``json.dumps`` writes it lower-case. The dispatch's
  :func:`refusal_response` reads it off the envelope that owns the path, so a handler here
  names no vendor: Atlassian and GitHub set it, every other vendor keeps ``JSONResponse``'s
  own spelling, Notion included.
- ``rendered(request, status_code, body, headers)``, optional — the whole ``Response``, for a
  vendor whose error bodies are measured to the byte or whose status the body does not decide.
  Google has one: its errors are indented, its `content-type` carries a charset, and a `callback`
  on a GET turns one into a 200 JSONP script. Atlassian has one for the refusals whose bytes the
  request's `Accept` decides and for those whose body is bytes already, `search`'s empty 405 among
  them (:func:`backlot.errors.atlassian.rendered`), and answers ``None`` for the rest. The whole
  REQUEST, because those renderings read the method, the query and the headers. A vendor without it
  gets FastAPI's ``JSONResponse`` around the dict, which is what GitHub keeps — its JSONP is a
  different envelope under a different media type, so it does not want Google's renderer; Atlassian
  ignores `callback` on every route asked.

A media type that varies by REFUSAL rather than by path and status cannot come from
``json_media_type``, which sees only those two. It rides on the exception instead, as a
``media_type`` attribute ``backlot.main``'s handler reads: Atlassian's
:class:`~backlot.errors.atlassian.AtlassianError` carries `application/problem+json` for Jira's
type-conversion 400, where Jira's other 400s on the same path are plain JSON. A vendor that sets no
such attribute is unaffected.

Adding a vendor is a module plus one entry below — not an edit to the handler.
"""

from __future__ import annotations

import json

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from backlot.errors import atlassian, github, google, msgraph, notion, s3

_ENVELOPES = (atlassian, github, google, msgraph, notion, s3)


def http_body(path: str, exc, query=None, method: str = "GET") -> dict | None:
    """The vendor-shaped body for an ``HTTPException`` on ``path``, or ``None`` for FastAPI's.
    ``query`` and ``method`` are the request's, read by the envelopes that need them."""
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            return envelope.http_body(path, exc, query, method)
    return None


def method_not_allowed(path: str, method: str):
    """The vendor's own 405 for ``method`` on ``path``, as an exception whose body, media type and
    headers ``backlot.main``'s handler reads, or ``None`` to keep the shared envelope.

    Its ``headers`` is three-valued: a mapping replaces what the router computed, ``{}`` sends none
    where the vendor sends none, and ``None`` keeps the router's `Allow`.
    """
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            answer = getattr(envelope, "method_not_allowed", None)
            return answer(path, method) if answer is not None else None
    return None


def head_content_length(request: Request, status_code: int) -> bool | None:
    """The answer of the hook the module docstring describes, for the vendor this request's path
    belongs to, or ``None`` for a vendor without it, which ``backlot.main`` answers as it does
    ``True``."""
    for envelope in _ENVELOPES:
        if envelope.owns(request.url.path):
            answer = getattr(envelope, "head_content_length", None)
            return answer(request, status_code) if answer is not None else None
    return None


def head_method_not_allowed(request: Request, response) -> Response | None:
    """The answer of the hook the module docstring describes, for the vendor this request's path
    belongs to, or ``None`` for a vendor without it."""
    for envelope in _ENVELOPES:
        if envelope.owns(request.url.path):
            answer = getattr(envelope, "head_method_not_allowed", None)
            return answer(request, response) if answer is not None else None
    return None


def json_media_type(path: str, status_code: int) -> str | None:
    """The vendor's measured `content-type` for a JSON body answered on ``path`` with
    ``status_code``, or ``None`` for FastAPI's."""
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            pick = getattr(envelope, "json_media_type", None)
            return pick(path, status_code) if pick is not None else None
    return None


def has_json_media_type(path: str) -> bool:
    """Whether the envelope that owns ``path`` has a ``json_media_type``, without which
    :func:`json_media_type` answers ``None`` on that path whatever the status."""
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            return hasattr(envelope, "json_media_type")
    return False


def rendered(request: Request, status_code: int, body: dict, headers=None) -> Response | None:
    """The vendor's own rendering of an error on this request's path — the whole response rather
    than the body alone — or ``None`` to let the handler answer with a ``JSONResponse`` around
    ``body``.

    The whole response, because a vendor can decide more about an error than its dict: Google
    indents every error body and ends it with a newline whatever `prettyPrint` says, names a charset
    on the type, and answers a GET carrying `callback` at 200 as a script with the error inside it.
    The whole request, because that last one is decided by the method and the query together, and
    Atlassian's by the `Accept` header, where the other entry points here need only a path.
    """
    for envelope in _ENVELOPES:
        if envelope.owns(request.url.path):
            render = getattr(envelope, "rendered", None)
            return render(request, status_code, body, headers) if render is not None else None
    return None


class _UppercaseControlJSONResponse(JSONResponse):
    """`JSONResponse` with each control character's `\\u` escape in upper-case hex, as the
    writers behind :func:`refusal_response`'s opt-in write one and `json.dumps` does not."""

    def render(self, content) -> bytes:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return atlassian.uppercase_control_escapes(text).encode()


def refusal_response(path: str, status_code: int, body, headers=None, media_type=None):
    """The handler's answer around `body`: the class the envelope owning `path` opts into
    with `uppercase_control_hex`, and `JSONResponse` where it does not — so `backlot.main`'s
    handlers ask here rather than naming the vendor whose spelling a refusal takes. A body
    that is not a dict keeps `JSONResponse`, which renders the rest as it always has."""
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            if isinstance(body, dict) and getattr(envelope, "uppercase_control_hex", False):
                return _UppercaseControlJSONResponse(
                    status_code=status_code, content=body, headers=headers, media_type=media_type
                )
            return JSONResponse(
                status_code=status_code, content=body, headers=headers, media_type=media_type
            )
    return JSONResponse(
        status_code=status_code, content=body, headers=headers, media_type=media_type
    )


def validation_body(path: str, errors) -> tuple[int, dict] | None:
    """The status and vendor-shaped body for a request-validation failure on ``path``, or ``None``
    to keep FastAPI's own 422.

    The STATUS as well as the body, because a vendor may answer this case with something other than
    422: a path parameter GitHub has no route for is its 404, not a validation failure.
    """
    for envelope in _ENVELOPES:
        if envelope.owns(path):
            return envelope.validation_body(path, errors)
    return None


__all__ = [
    "atlassian",
    "github",
    "google",
    "msgraph",
    "notion",
    "http_body",
    "json_media_type",
    "method_not_allowed",
    "refusal_response",
    "rendered",
    "validation_body",
]
