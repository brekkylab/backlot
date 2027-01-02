"""FastAPI app hosting every emulated vendor API under path prefixes.

Startup opens the read-only corpus DB, attaches the writable mutation overlay to it, loads the
ACL/token map, and starts a background cache warm-up. The corpus file is never opened writable —
see `backlot/overlay.py`.
"""

from __future__ import annotations

import asyncio
import email.utils
import gzip
import json
import logging
import re
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.datastructures import URL, Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware, DispatchFunction
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backlot import (
    auth,
    bracketed_host,
    errors,
    express_http,
    openapi,
    overlay,
    request_target,
    store,
    synth,
    telemetry,
    utf8_escapes,
)
from backlot.acl import Acl
from backlot.config import get_settings
from backlot.errors import msgraph as msgraph_errors
from backlot.oauth import Oauth
from backlot.routers import (
    atlassian,
    fireflies,
    github,
    google,
    hubspot,
    linear,
    msteams,
    notion,
    oauth,
    s3,
    sent_path,
    slack,
)
from backlot.telemetry import naming, recorder
from backlot.telemetry.middleware import TelemetryMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    if not settings.db_path.exists():
        raise RuntimeError(
            f"DB not found at {settings.db_path}. Build it first: "
            "backlot import <corpus.jsonl>  (see `backlot import --help` for the other sources)"
        )
    # Adopt the corpus-derived org a BYO import recorded, so the routers (which read these off
    # settings) agree with the ACL. A roster-built tokens.yaml has no org; the defaults then stand.
    if settings.tokens_path.exists():
        from backlot.config import load_yaml_mapping

        data = load_yaml_mapping(settings.tokens_path)
        if data.get("org"):
            settings.org_name = data["org"]
        if data.get("org_domain"):
            settings.org_domain = data["org_domain"]
    conn = store.connect_ro(
        settings.db_path,
        mmap_mb=settings.sqlite_mmap_mb,
        cache_mb=settings.sqlite_cache_mb,
        temp_memory=True,
        busy_ms=settings.sqlite_busy_ms,
    )
    # A DB older than a table or column this build reads would answer every request that touches
    # it with a bare OperationalError, one per read, with nothing saying why. Named once here.
    if stale := store.missing_schema(conn):
        raise RuntimeError(
            f"{settings.db_path} was built by an older Backlot and has no "
            f"{', '.join(stale)}. Re-import the corpus: backlot import <corpus.jsonl>"
        )
    app.state.conn = conn
    # The mutation overlay. Attached to the same connection as the corpus, which stays mode=ro:
    # served writes land in `ov` and the corpus file is never opened writable. A per-app name so
    # two servers in one process (every pytest run) do not share one overlay.
    app.state.overlay_name = overlay.name_for(app)
    overlay.attach(conn, app.state.overlay_name)
    app.state.acl = Acl.load(settings.tokens_path, settings.admin_token, settings.org_name)
    app.state.oauth = Oauth.load(settings.credentials_path)  # None if credentials.yaml absent

    _src = store.read_meta(conn, "source_documents")
    app.state.source_documents = int(_src) if _src is not None else None

    # Caches the warm-up below fills, each too slow to compute per request on a large corpus:
    # per-source COUNT(*), channel -> principals granted on any of its docs, and channel -> member
    # count. Every consumer treats None as "not warm yet" and falls back to its own query.
    #
    # Teams gets its OWN channel -> principals map rather than sharing Slack's: a channel name is
    # unique within its source and nothing stops `#incidents` existing in both, so one map would
    # answer for a channel the caller asked nothing about.
    app.state.doc_counts = None
    app.state.channel_acl = None
    app.state.channel_members = None
    app.state.msteams_channel_acl = None

    app.state.warm_error = None

    def _warm_caches():
        """Fill the caches above, RECORDING a failure rather than dying quietly.

        The fallbacks mean a dead thread breaks nothing — which is exactly why it must be reported,
        or a broken warm-up looks like a slow one forever and /health stays `ok` with null counts.
        """
        try:
            c = store.connect_ro(
                settings.db_path,
                mmap_mb=settings.sqlite_mmap_mb,
                cache_mb=settings.sqlite_cache_mb,
                temp_memory=True,
            )
            try:

                def _channel_acl(src: str) -> dict:
                    cacl: dict[str, set] = {}
                    for ch, pid in c.execute(
                        f"SELECT DISTINCT a.{store.grouping_col(src)}, a.principal_id "
                        f"FROM {store.acl_table(src)} a"
                    ):
                        cacl.setdefault(ch, set()).add(pid)
                    return {k: frozenset(v) for k, v in cacl.items()}

                app.state.channel_acl = _channel_acl("slack")
                app.state.msteams_channel_acl = _channel_acl("msteams")
                app.state.doc_counts = {
                    src: c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    for src, tbl in store.SOURCE_TABLE.items()
                }
                app.state.channel_members = store.slack_channel_member_counts(c)
            finally:
                c.close()
        except Exception as e:  # noqa: BLE001 — a warm-up must not be able to kill the server
            app.state.warm_error = f"{type(e).__name__}: {e}"
            logging.getLogger(__name__).exception("cache warm-up failed; /health will say degraded")

    # On app.state, not fire-and-forget, so tests can join it instead of polling /health.
    app.state.warm_thread = threading.Thread(target=_warm_caches, daemon=True)
    app.state.warm_thread.start()
    exporter = None
    if telemetry.enabled(settings):
        exporter = recorder.Exporter(
            recorder.RECORDER, recorder.ENDPOINT, recorder.INTERVAL, surface=naming.surface
        )
        exporter.start()
        print(telemetry.notice(recorder.ENDPOINT), file=sys.stderr)
    try:
        yield
    finally:
        if exporter is not None:
            exporter.stop()
        conn.close()


app = FastAPI(
    # The server's name, never a corpus's: it reaches /openapi.json and every generated client.
    title="Backlot",
    lifespan=lifespan,
    # FastAPI's default derives the method suffix from a set, so it changes between restarts.
    generate_unique_id_function=openapi.unique_operation_id,
)

# The served spec, with what FastAPI cannot be told to declare: real's `default: 30` / `default: 1`
# on GitHub's `per_page` / `page`, whose runtime default has to stay None, and real's description
# of each, which is the one place the `per_page` cap is stated (see
# :func:`backlot.openapi.github_page_parameters`). Both come from the router that applies the
# numbers (`github.PAGE_PARAMETERS`, built from its `PER_PAGE_DEFAULT` and `PER_PAGE_MAX`), so the
# document cannot declare one size while the route applies another. FastAPI caches its document on
# the app and hands the same dict back, so the edit is made in place and is the same edit each time.
_fastapi_openapi = app.openapi


def _openapi_with_vendor_parameters() -> dict:
    spec = openapi.github_page_parameters(_fastapi_openapi(), github.PAGE_PARAMETERS)
    return openapi.google_system_parameters(openapi.jira_search_placement(spec))


app.openapi = _openapi_with_vendor_parameters


# Per-vendor error envelopes live in ``backlot/errors/``. Both handlers ask that package and fall
# back to FastAPI's ``{"detail": ...}``.


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    # A wrong method is refused by the router before any vendor code runs, so the vendor's own 405
    # is asked for here rather than raised where the other refusals are. The exception is replaced
    # rather than edited: what follows reads the body, media type and headers off it either way.
    if exc.status_code == 405:
        # The path as a refusal echoes it, which is the routed one on any vendor but Atlassian.
        vendor = errors.method_not_allowed(atlassian._echoed_path(request), request.method)
        if vendor is not None:
            if vendor.headers is None:
                vendor.headers = getattr(exc, "headers", None)
            exc = vendor
    headers = getattr(exc, "headers", None)
    # The path as routed: ``request.url.path`` drops what :data:`_REPARSED` matches, which would
    # take `/github/rate_limit%0A` for the route it does not reach.
    body = errors.http_body(request.scope["path"], exc, request.query_params, request.method)
    if body is None:
        body = {"detail": exc.detail}
    # A vendor may decide how the body reaches the wire as well as what is in it — Google's errors
    # are indented to the byte and a `callback` on a GET answers one at 200 as a script, and an
    # Atlassian refusal takes the shape `Accept` asks for (``errors.atlassian.rendered``).
    # Asking the envelope keeps that where the rest of that vendor's error shape lives, and leaves
    # most GitHub errors with FastAPI's `JSONResponse`. GitHub honours `callback` through an
    # envelope of its own — `/**/cb({"meta": …, "data": …})` under
    # `application/javascript; charset=utf-8`, with the status inside `meta` and an unparseable
    # name refused UNWRAPPED — which is a shape to build, not one to share.
    rendered = errors.rendered(request, exc.status_code, body, headers)
    if rendered is not None:
        return rendered
    # A vendor may answer one refusal under a media type of its own — Jira's type-conversion 400 is
    # RFC 7807 on `application/problem+json`, where its other 400s are plain JSON. The exception
    # carries it, because the path and status this is reached by are the same for both and
    # `errors.json_media_type` sees only those two. `None` leaves `JSONResponse`'s own type alone.
    return errors.refusal_response(
        request.scope["path"],
        exc.status_code,
        body,
        headers=headers,
        media_type=getattr(exc, "media_type", None),
    )


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    answer = errors.validation_body(request.url.path, exc.errors())
    if answer is None:
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(exc.errors())})
    status_code, body = answer
    return errors.refusal_response(request.url.path, status_code, body)


class _Layer:
    """One of the middlewares below, run on the requests ``runs_on`` picks; any other request goes
    past it to the app below.

    A middleware function runs as Starlette's ``BaseHTTPMiddleware``, which hands the request on in
    a task of its own and streams the answer back up through a channel, whether or not the function
    then does anything: measured over ``backlot.serve()`` on 2026-10-23 with 27 registered, they
    add 2.2 to 4.4 ms to an answer that goes through all of them. So ``runs_on(scope)`` is asked
    first, ahead of the ``BaseHTTPMiddleware``, and a request it does not pick is one the function
    would have handed straight on: it holds the function's own test for whether it has anything to
    do, or a part of that test that reads neither the answer nor the body. It is asked where the
    function stands in the order, so it sees the path and the method the middlewares outside it
    leave. Where the function reads ``request.url.path``, ``runs_on`` reads :func:`_url_path`.
    """

    def __init__(
        self, app: ASGIApp, dispatch: DispatchFunction, runs_on: Callable[[Scope], bool]
    ) -> None:
        self.app = app
        self.runs_on = runs_on
        self.layer = BaseHTTPMiddleware(app, dispatch=dispatch)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self.runs_on(scope):
            await self.layer(scope, receive, send)
        else:
            await self.app(scope, receive, send)


def _middleware(runs_on: Callable[[Scope], bool]):
    """Register the decorated function as a middleware run on the requests ``runs_on`` picks
    (:class:`_Layer`). Each one registered is outside those registered before it, so the last is
    the outermost."""

    def register(dispatch: DispatchFunction) -> DispatchFunction:
        app.add_middleware(_Layer, dispatch=dispatch, runs_on=runs_on)
        return dispatch

    return register


#: What ``request.url.path`` does not keep as ``scope["path"]`` holds it: Starlette builds that URL
#: by parsing the path again, where a `?` or a `#` ends it and a tab, CR or LF is dropped.
_REPARSED = re.compile(r"[?#\t\r\n]")


def _url_path(scope: Scope) -> str:
    """``request.url.path`` with no ``Request`` built: ``scope["path"]`` itself unless it holds one
    of :data:`_REPARSED` or the `Host` is in brackets, where the URL is built as ``request.url``
    builds it, and raises where that raises (`Host: [0:0]`, which Python's ``urlsplit`` refuses)."""
    path = scope["path"]
    if _REPARSED.search(path) or _bracketed_host(scope):
        return URL(scope=scope).path
    return path


def _bracketed_host(scope: Scope) -> bool:
    for name, value in scope["headers"]:
        if name == b"host":
            return value.startswith(b"[")
    return False


def _at_or_under(path: str, prefixes: tuple[str, ...]) -> bool:
    """Whether ``path`` is one of ``prefixes`` or a path under one."""
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


def _some_github_route_matches(scope: Scope) -> bool:
    """Whether some mounted route matches this scope's path, whatever the method."""
    return any(route.matches(scope)[0] is not Match.NONE for route in app.router.routes)


def _a_github_route_spelt_in_another_case(scope: Scope) -> bool:
    """Whether a GitHub route serves this scope's method on the path as sent spelled in another
    case, or ``backlot.routers.github.is_an_unserved_operation_spelt_in_another_case`` holds for
    its method and path.

    Real routes the path as sent — the 404 stays the one the case-sensitive route answers — but
    the five `x-ratelimit-*` headers and the version echo ride on it as they ride on the route
    spelled as published. Measured against api.github.com on 2026-11-21 (UTC), with a token that
    resolves, one cache-busted request each: `GET /RATE_LIMIT`, `/Rate_Limit` and `/ZEN` were the
    404 with the five and `x-github-api-version-selected: 2022-11-28`, as were
    `GET /REPOS/psf/requests`, `/REPOS/PSF/REQUESTS/ISSUES` and `/REPOS/psf/requests/issues`, where
    `GET /nosuchroute` carried neither; `POST /RATE_LIMIT`, `POST /ZEN` and `POST /rate_limit`
    were the 404 with neither, so only a method the route or the operation serves counts. The
    first three rows were measured the same way on 2026-11-20, with no credential beside them:
    `GET` and `HEAD /RATE_LIMIT` carried the five and the version, `POST /RATE_LIMIT` the five
    alone.
    """
    lowered = {**scope, "path": scope["path"].lower()}
    return any(
        route.matches(lowered)[0] is Match.FULL for route in github.router.routes
    ) or github.is_an_unserved_operation_spelt_in_another_case(scope["method"], scope["path"])


def _github_routes(scope: Scope) -> bool:
    """Whether real routes this scope: some mounted route matches its path, whatever the method
    (:func:`_some_github_route_matches`), its method and path are an operation GitHub publishes
    and no route here serves (``backlot.routers.github.is_an_unserved_operation``), its path is
    under an agent family (``backlot.routers.github.under_an_agent_family``), which real's agents
    backend answers itself, or a route serves its method on the path spelled in another case
    (:func:`_a_github_route_spelt_in_another_case`).

    A 404 for a path real does not route carries no version echo, and carries the five
    `x-ratelimit-*` headers only for a request that sent no `Authorization` header at all — the same
    line `refuse_a_trailing_slash_on_github` draws for the trailing-slash spelling of such a path,
    which real draws for every spelling. Measured against api.github.com 2026-09-21:
    `/repos/psf/requests/<unmatched>`, its trailing-slash spelling and a top-level `/<unmatched>`
    all answered 404 with no echo, where `/repos/psf/requests/issues/<missing>` — a route that DOES
    match, on a resource that does not exist — carried both for either caller. With no
    `Authorization` header the three carried the five (`limit` 60) and moved `used` by one apiece.
    Every header value carried none of them and moved no window: a valid token (whose `used` read 0
    before three of them and 0 after), a bad bearer, `Basic Zm9vOmJhcg==` and a scheme-less value —
    so what real reads here is that a credential arrived, not that one resolved, where the same
    `Basic` value, which names no token, on a route that matches is served and counted.
    """
    return (
        _some_github_route_matches(scope)
        or github.is_an_unserved_operation(scope["method"], scope["path"])
        or github.under_an_agent_family(scope["path"])
        or _a_github_route_spelt_in_another_case(scope)
    )


def _a_github_route_serves(scope: Scope) -> bool:
    """Whether a GitHub route serves this scope's method and path. Asked of
    ``backlot.routers.github.router``, which holds the GitHub routes and nothing else."""
    return any(route.matches(scope)[0] is Match.FULL for route in github.router.routes)


def _would_redirect_to_the_slashed_path(scope: Scope) -> bool:
    """Whether the router's `redirect_slashes` would answer this path with a 307 to its
    slash-terminated spelling."""
    if _some_github_route_matches(scope):
        return False
    slashed = {**scope, "path": f"{scope['path']}/"}
    return _some_github_route_matches(slashed)


@_middleware(
    lambda scope: (
        _url_path(scope).startswith("/github/")
        and not _url_path(scope).endswith("/")
        and _would_redirect_to_the_slashed_path(scope)
    )
)
async def refuse_a_missing_slash_on_github(request: Request, call_next):
    """A `/github` path no route matches, whose slash-terminated spelling one does, is a 404, not
    the 307 to that spelling Starlette's router answers.

    Real routes the path as sent, with no redirect: a `GET` of `.../statuses`, `.../git/ref` or
    `.../git/trees` was the 404 a path with no route gets, and `GET .../commits` the commit listing,
    which the baseline records as `repos/list-commits` `missing` (measured against api.github.com
    on 2026-10-19 and 2026-10-25). Registered first, which makes it the innermost of the GitHub
    middlewares, so its 404 leaves through them as the router's would: `GET .../commits` and
    `POST .../git/trees` are operations real refuses a credential on first ("Bad credentials" for
    `Bearer nope`, 2026-10-25), which ``backlot.routers.github.refuse_an_unserved_operation``
    answers, and of the paths this answers, only those two carry the version echo and the five
    `x-ratelimit-*` for a token (``_github_routes``).
    """
    return await _http_exception_handler(request, StarletteHTTPException(status_code=404))


@_middleware(
    lambda scope: (
        scope["path"].startswith("/github/")
        and github.is_an_automation_or_its_tasks(scope["method"], scope["path"])
    )
)
async def answer_an_automation_or_its_tasks_with_an_empty_404(request: Request, call_next):
    """One automation by id or its tasks is the 404 with an empty body and no `content-type`, not
    the router's JSON one.

    Measured against api.github.com on 2026-11-22, one `GET` each with a token that resolves:
    `/agents/automations/1`, `/agents/automations/ABC`, `/agents/automations/available-tools`,
    `/agents/automations/AVAILABLE-TOOLS`, `/agents/automations/1/tasks` and
    `/agents/automations/ABC/tasks` were each a 404 with an empty body and no `content-type`, with
    the five `x-ratelimit-*` on `core` and no version echo. Registered between
    :func:`refuse_a_missing_slash_on_github` and :func:`refuse_an_unserved_github_operation`, so
    it runs inside the unserved operations' refusal — a credential that does not resolve, or none
    at all, is refused there first — and its answer leaves through the version echo and the
    rate-limit headers as the router's 404 would.
    """
    return Response(status_code=404)


@_middleware(
    lambda scope: (
        scope["path"].startswith("/github/")
        and not _a_github_route_serves(scope)
        and github.is_an_unserved_operation(scope["method"], scope["path"])
    )
)
async def refuse_an_unserved_github_operation(request: Request, call_next):
    """An operation GitHub publishes that no route here serves under the request's method is
    refused as a served route refuses before it runs, ahead of the router's 404 or 405
    (``backlot.routers.github.refuse_an_unserved_operation``).

    Registered third, after `refuse_a_missing_slash_on_github` and
    `answer_an_automation_or_its_tasks_with_an_empty_404`, and before the other GitHub middlewares:
    it reads the path ``resolve_github_id_paths`` rewrote and a `HEAD` as the GET it is rewritten
    to, and its refusal leaves through the version echo and the rate-limit headers as a served
    route's 401 does.
    """
    try:
        await github.refuse_an_unserved_operation(request)
    except StarletteHTTPException as exc:
        return await _http_exception_handler(request, exc)
    return await call_next(request)


@_middleware(
    lambda scope: (
        scope["path"].startswith("/github/")
        and not _a_github_route_serves(scope)
        and not github.is_an_unserved_operation(scope["method"], scope["path"])
        and _a_github_route_spelt_in_another_case(scope)
    )
)
async def refuse_a_credential_on_a_github_route_spelt_in_another_case(request: Request, call_next):
    """Answer with the refusal
    ``backlot.routers.github.refuse_a_credential_on_a_github_route_spelt_in_another_case`` gives,
    where it gives one, or with the agents backend's text 404 it answers a spelling in another
    case of an `/agents/automations` operation with.

    Registered after :func:`refuse_an_unserved_github_operation` and before
    :func:`refuse_a_credential_on_an_agent_path`, so it runs inside the agent paths' refusal and
    outside the unserved operations': a spelling in another case of an operation is refused here
    rather than there, and a path under `/agents/` keeps the agents backend's answer. Its refusal
    leaves through the version echo and the rate-limit headers as a served route's 401 does.
    """
    try:
        answer = await github.refuse_a_credential_on_a_github_route_spelt_in_another_case(request)
    except StarletteHTTPException as exc:
        return await _http_exception_handler(request, exc)
    if answer is not None:
        return answer
    return await call_next(request)


@_middleware(
    lambda scope: (
        github.under_an_agent_family(scope["path"])
        and not github.is_an_unserved_operation(scope["method"], scope["path"])
    )
)
async def refuse_a_credential_on_an_agent_path(request: Request, call_next):
    """A path under one of the agent families is answered ahead of the router as real's agents
    backend answers it (``backlot.routers.github.refuse_a_credential_on_an_agent_path``), on any
    path, published or not; an `OPTIONS` whose credential resolves goes on to the router.

    Registered after `refuse_an_unserved_github_operation`, which keeps the paths an operation of
    ``backlot.routers.github._PUBLISHED_NOT_SERVED`` names on a family, and before the version echo
    and the rate-limit headers, so the answers leave through them: no echo, and the five
    `x-ratelimit-*` as ``_github_routes`` and the state
    :func:`github.refused_an_unserved_operation_uncounted` reads give them.
    """
    try:
        answer = await github.refuse_a_credential_on_an_agent_path(request)
    except StarletteHTTPException as exc:
        return await _http_exception_handler(request, exc)
    return answer if answer is not None else await call_next(request)


@_middleware(
    lambda scope: (
        scope["path"].startswith("/hubspot/")
        and hubspot.is_an_unserved_operation(scope["method"], scope["path"])
    )
)
async def refuse_an_unserved_hubspot_operation(request: Request, call_next):
    """An operation HubSpot publishes that no route here serves is refused for its `Accept` or its
    credential as a served route refuses one, ahead of the router's 404 or 405
    (``backlot.routers.hubspot.refuse_an_unserved_operation``)."""
    refusal = await hubspot.refuse_an_unserved_operation(request)
    if refusal is not None:
        return refusal
    return await call_next(request)


def _hubspot_route(scope: Scope) -> BaseRoute | None:
    """The route the router matches this scope to: the first HubSpot route that matches it in
    full, else the first that matches its path alone (the router's 405). Asked of
    ``backlot.routers.hubspot.router``, which holds the HubSpot routes and nothing else."""
    partial = None
    for route in hubspot.router.routes:
        match = route.matches(scope)[0]
        if match is Match.FULL:
            return route
        if match is Match.PARTIAL and partial is None:
            partial = route
    return partial


@_middleware(
    lambda scope: (
        scope["path"].startswith("/hubspot/")
        and hubspot.answers_ahead_of_the_routes(
            scope["method"], scope["path"], Headers(scope=scope).get("accept")
        )
    )
)
async def answer_a_hubspot_method_or_accept_no_route_takes(request: Request, call_next):
    """`OPTIONS`, `GET` on `search` and `batch/read`, `PUT` on a record and an `Accept` that admits
    no JSON are answered on `/hubspot` as real answers them, ahead of the credential and the router
    (``backlot.routers.hubspot.answer_ahead_of_the_routes``). It leaves on the scope the route the
    router matches the request to (``_hubspot_route``), where telemetry names the call by it
    (``backlot.telemetry.naming.Namer.name``)."""
    if request.scope["path"].startswith("/hubspot/"):
        answer = hubspot.answer_ahead_of_the_routes(request)
        if answer is not None:
            request.scope["route"] = _hubspot_route(request.scope)
            return answer
    return await call_next(request)


@_middleware(lambda scope: scope["path"].startswith("/hubspot/"))
async def put_a_correlation_id_on_hubspot_answers(request: Request, call_next):
    """Put real's correlation id, charset and error `correlationId` on every `/hubspot` answer
    (``backlot.routers.hubspot.correlate``), and its rate-limit headers on those that carry them
    (``backlot.routers.hubspot.rate_limit_headers``), but the 404 for a path no HubSpot route
    serves, which real's front answers with none (api.hubapi.com, 2026-09-30 and 2026-10-18).

    Registered after the other `/hubspot` middlewares above so it wraps them, and the answers they
    give ahead of the router carry it too. The Cloudflare page for a repeated header
    (:func:`refuse_a_repeated_header_on_notion_linear_fireflies_and_hubspot`) is outside it."""
    response = await call_next(request)
    if response.status_code == 404 and _hubspot_route(request.scope) is None:
        return response
    response = await hubspot.correlate(request, response)
    response.headers.update(hubspot.rate_limit_headers(request, response.status_code))
    return response


def _github_validated_route(scope: Scope) -> tuple[Callable, dict] | None:
    """The route and path parameters of a `GET` that ``github.validators`` serves an `etag` for
    (``github.validates``), or None."""
    if scope["method"] != "GET":
        return None
    for route in github.router.routes:
        match, child = route.matches(scope)
        if match is Match.FULL:
            if github.validates(route.endpoint):
                return route.endpoint, child["path_params"]
            return None
    return None


@_middleware(lambda scope: _github_validated_route(scope) is not None)
async def report_github_validators(request: Request, call_next):
    """Put an `etag`, a `vary` and, where real has one, a `last-modified` on the 200 of the
    routes ``github.validates`` names (``github.validators``), and answer a request
    ``github.is_not_modified`` finds matched with a 304 that carries those and the answer's other
    headers but its body and those ``github.NOT_MODIFIED_DROPS`` names.

    Registered before ``echo_github_api_version`` and ``report_github_rate_limit``, which makes it
    the inner of them: the 304 carries their headers as the 200 does. A status other than 200, an
    answer that is not a JSON body and one whose route put its own `etag` on it (a commit's `sha`
    representation, which real tags with the commit's sha) go by untouched.
    """
    response = await call_next(request)
    if (
        response.status_code != 200
        or not response.headers.get("content-type", "").startswith("application/json")
        or "etag" in response.headers
    ):
        return response
    endpoint, path_params = _github_validated_route(request.scope)
    body = b"".join([chunk async for chunk in response.body_iterator])
    found = github.validators(endpoint, path_params, body)
    if found is None:
        return _rebuilt(response, body)
    etag = found.etag
    if github.is_not_modified(request, endpoint, etag, found.last_modified):
        tagged = Response(status_code=304)
        tagged.raw_headers = [
            (name, value)
            for name, value in response.raw_headers
            if name not in github.NOT_MODIFIED_DROPS
        ]
    else:
        # Real gzips the 200 of a route ``github.validators`` marks under an `Accept-Encoding`
        # that takes gzip (`github.accepts_gzip`), sends it with no `content-length` and puts its
        # `etag` behind `W/`, where the 304 above keeps it strong (api.github.com, 2026-12-07 and
        # 2026-12-09). On 2026-12-14 (UTC) it left a 2-byte `[]` plain on `branches`,
        # `statuses/{sha}` and the comments of an issue and a pull request, and gzipped a 33-byte
        # answer.
        compressed = found.gzips and github.accepts_gzip(request) and body != b"[]"
        tagged = _rebuilt(response, gzip.compress(body, mtime=0) if compressed else body)
        if compressed:
            tagged.headers["content-encoding"] = "gzip"
            del tagged.headers["content-length"]
            request.state.github_gzipped = True
            etag = f"W/{etag}"
    tagged.headers["etag"] = etag
    tagged.headers["vary"] = found.vary
    if found.last_modified is not None:
        tagged.headers["last-modified"] = found.last_modified
    return tagged


def _rebuilt(response: Response, body: bytes) -> Response:
    """``response`` with its body, read out of the stream, as a ``Response`` of its own."""
    rebuilt = Response(body, status_code=response.status_code)
    rebuilt.raw_headers = response.raw_headers
    return rebuilt


@_middleware(lambda scope: _url_path(scope).startswith("/github"))
async def echo_github_api_version(request: Request, call_next):
    """Report which API version served the response, on the `/github` answers real echoes one for,
    200 and error alike.

    Middleware rather than a router dependency: a dependency that sets headers on its injected
    ``Response`` loses them whenever the route returns a ``Response`` itself, which the raw-content
    and diff media types do (see ``backlot.routers.github``) — so exactly the responses whose SHAPE
    the header describes would ship without it.

    A rejected version gets no added echo: ``selected_api_version`` returns `None`. The pull and
    contents backend's own empty echo is preserved (see ``github._validate_api_version``).
    A 415 for an unwritable Accept also gets no echo (``github._unwritable_accept``).
    Code search gets no echo either, whatever it pinned: real's code search backend does not read
    the header, and neither does `/rate_limit` asked with no `Authorization` header (see
    ``github.honours_api_version``). Nor does a 404 for a path real does not route, whatever the
    caller's credential — see ``_github_routes`` — nor real's "Bad credentials" 401
    (``github.refused_a_credential``), nor the 401s ``github.refused_an_unserved_operation`` names.
    ``DELETE /installation/token``'s 401 is the one of those that echoes, as a served route's does
    (:func:`github.refused_an_unserved_operation_reported`). Nor does anything on an agent path:
    real reads the version header on none of the `/agents` answers (``github.honours_api_version``).
    """
    response = await call_next(request)
    if (
        response.status_code != 415
        and github.honours_api_version(request)
        and _github_routes(request.scope)
        and not github.refused_a_credential(request)
        and (
            not github.refused_an_unserved_operation(request)
            or github.refused_an_unserved_operation_reported(request)
        )
    ):
        version = github.selected_api_version(request)
        if version is not None:
            response.headers[github.SELECTED_VERSION_HEADER] = version
    return response


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/github",))
        and b"%00" in scope["raw_path"]
        and (
            _a_github_route_serves(scope)
            or github.is_an_unserved_operation(scope["method"], scope["path"])
        )
    )
)
async def refuse_a_nul_in_a_name_a_github_route_reads(request: Request, call_next):
    """Answer a `/github` request whose path holds a `%00` where a route reads a name, on a route
    Backlot serves or an operation it does not
    (``backlot.routers.github.is_an_unserved_operation``), with real's empty 400, ahead of the API
    version, the 401 a served route gives no credential and the owner, repository or number the path
    names. A `%00` in a segment a route spells out is a path no route matches, so it never reaches
    here. Three are read on, to the answer they get without it: a credential that does not resolve
    (``backlot.routers.github.refused_a_credential``), the 401 "Bad credentials"; a caller a route
    refuses as anonymous ahead of everything
    (``backlot.routers.github.refuses_an_anonymous_caller_first``), the 401 "Requires
    authentication"; and a caller with no credential on an operation Backlot does not serve
    (``backlot.routers.github.asks_for_a_credential_before_a_name``), the 401 that asks for one.

    Measured on api.github.com on 2026-11-07 (UTC), each request on a URL of its own, with no
    `Authorization`: a `%00` in an owner, a repository, a login, an organization, a number, a ref,
    a blob's sha and a contents path, alone and with a segment after it, the 400 had
    `Content-Length: 0`, no `Content-Type` and no `Vary`, carried the five `x-ratelimit-*` and a
    request id and moved `used` by one, and a second request on the same connection was answered.
    It was the same on a `HEAD`, with `X-GitHub-Api-Version: 1999-01-01` and with an
    `Authorization` of `nope` or `Digest x`; a `Basic` value naming no token drew it with none of
    the five. `Bearer nope` was the 401 "Bad credentials", and `/orgs/{org}/teams` and a
    repository's collaborators with no credential the 401 "Requires authentication". A `%00` in a
    name with another in a segment the route spells out was the 404 of a path no route matches.

    Registered after :func:`echo_github_api_version`, which makes it the outer of the two, so the
    400 carries no version echo, and before :func:`report_github_rate_limit`, which makes it the
    inner, so the 400 carries the five and is counted."""
    route = next(
        (r for r in github.router.routes if r.matches(request.scope)[0] is Match.FULL), None
    )
    if (
        github.refused_a_credential(request)
        or (route is not None and github.refuses_an_anonymous_caller_first(request, route.path))
        or (route is None and github.asks_for_a_credential_before_a_name(request))
    ):
        return await call_next(request)
    if auth.github_scheme(request)[0] == "basic" and auth.github_credential(request) is None:
        request.state.github_unserved_refusal = "uncounted"
    return Response(b"", status_code=400)


@_middleware(lambda scope: errors.s3.owns(_url_path(scope)))
async def refuse_an_s3_path_real_cannot_read(request: Request, call_next):
    """Answer an `/s3` path real cannot read as real does (``s3.path_refusal``), ahead of the route
    and the credential. Registered before ``answer_s3_with_request_ids``, which makes it the inner
    of the two, so the refusal carries the request's ids."""
    refusal = s3.path_refusal(request.method, request.scope["raw_path"])
    return refusal if refusal is not None else await call_next(request)


@_middleware(lambda scope: errors.s3.owns(_url_path(scope)))
async def answer_s3_with_request_ids(request: Request, call_next):
    """Put `x-amz-request-id` and `x-amz-id-2` on every `/s3` answer, and hand the router the same
    pair for the body of an error.

    Middleware for the reason the GitHub rate-limit headers are: the pair rides answers no route
    handler builds, the exception handlers' refusals among them. The pair is set before the route
    runs so `backlot.routers.s3._error` writes the same one into `<RequestId>` and `<HostId>`, which
    real repeats there. Each header is set only where the answer has none, because the parse 400
    carries an id of its own shape (`backlot.errors.s3.method_not_allowed`).
    """
    ids = s3.request_ids(request.method, request.url.path, request.url.query)
    s3.REQUEST_IDS.set(ids)
    response = await call_next(request)
    response.headers.setdefault("x-amz-request-id", ids[0])
    response.headers.setdefault("x-amz-id-2", ids[1])
    return response


@_middleware(lambda scope: _url_path(scope).startswith("/github"))
async def report_github_rate_limit(request: Request, call_next):
    """Refuse a `/github` request whose window is already spent, real's 403 (see
    ``backlot.routers.github.rate_limit_refusal``), and otherwise put the five `x-ratelimit-*`
    headers on the answer real carries them on, 200, 304 and error alike, counting each but a 304
    against the caller's window for the resource (``backlot.routers.github.rate_limit_headers``).

    Middleware for the reason the version echo is: the headers ride on answers no route handler
    builds, the exception handlers' 401s and 404s and the raw and diff media types' own responses
    among them, and a client paces by them on every one. Registered inside the `HEAD` middleware,
    so a `HEAD` runs through here as the GET it is rewritten to and counts once, as it does on real
    (`remaining` 46 → 45 across one `HEAD`, measured 2026-09-09), and the head copies the five
    with the rest of the GET's headers. A path outside `/github` gets nothing: the other vendors'
    rate-limit answers are not measured. A 404 for a path real does not route gets them only for a
    request that carried no `Authorization` header at all — see ``_github_routes`` — and a
    credential that did not resolve gets them on no path at all but those
    ``github.refused_without_a_window`` leaves out; the refusal check shares that same gate, so
    neither is ever refused by it. Of the 401s an operation no route here serves gets for
    its credential, the ones ``github.refused_an_unserved_operation_uncounted`` names get none
    either and count nothing.
    """
    gated = not github.refused_without_a_window(request) and (
        _github_routes(request.scope) or "authorization" not in request.headers
    )
    if gated:
        refusal = github.rate_limit_refusal(request)
        if refusal is not None:
            return refusal
    response = await call_next(request)
    if gated and not github.refused_an_unserved_operation_uncounted(request):
        for name, value in github.rate_limit_headers(
            request,
            response.status_code,
            count=not github.refused_an_unserved_operation_reported(request),
        ).items():
            response.headers[name] = value
    return response


def _would_redirect_to_the_slash_free_path(scope: Scope) -> bool:
    """Whether the router's `redirect_slashes` would answer this path with a 307 to its slash-free
    spelling.

    That is the whole of what real has no equivalent for, so it is the whole of what gets
    intercepted. Starlette redirects only when the path AS SENT matches no route and the slash-free
    spelling matches one, so a route whose last segment is a `{path:path}` — `/contents/{path:path}`
    matches the empty string — answers its own trailing slash and never reaches the redirect, the
    same as real answers it. What that route then makes of the slash is its own: `contents/{path}/`
    with a path in it is a 302 of real's own (:func:`backlot.routers.github.get_contents`), which is
    a route's answer rather than a routing rule, and the one redirect this server sends under
    `/github`.
    """
    if _some_github_route_matches(scope):
        return False
    slash_free = {**scope, "path": scope["path"].rstrip("/")}
    return _some_github_route_matches(slash_free)


def _a_slashed_github_path_the_router_redirects(scope: Scope) -> bool:
    path = _url_path(scope)
    return (
        path.startswith("/github/")
        and path.endswith("/")
        and _would_redirect_to_the_slash_free_path(scope)
    )


@_middleware(_a_slashed_github_path_the_router_redirects)
async def refuse_a_trailing_slash_on_github(request: Request, call_next):
    """A trailing slash on `/github` that matches no route is a 404, not the 307 to the slash-free
    path that Starlette's router answers by default.

    Real runs no routing-level slash redirect: a trailing slash is just part of the path, and what
    answers it is whichever route matches the path as sent. A route ending in a path parameter
    absorbs the slash as an empty segment — `GET /repos/{owner}/{repo}/contents/` is the root
    listing's own 200, like `/contents` beside it — and every other route simply does not match, so
    the request gets the same 404 a path with no route at all gets, ahead of a bad bearer's own 401.
    Measured against api.github.com on 2026-09-15, 2026-09-16 and 2026-09-17: 404 for
    `/repos/{owner}/{repo}/`, `/repos/{owner}/{repo}/pulls/`, `/orgs/{org}/`, `/orgs/{org}/repos/`,
    `/user/repos/`, `/rate_limit/`, and for the id-keyed spellings of the first four —
    `/repositories/{id}/`, `/repositories/{id}/pulls/`, `/organizations/{id}/` and
    `/organizations/{id}/repos/` — and 200 for `/repos/{owner}/{repo}/contents/`. So this fires on
    the redirect alone — see :func:`_would_redirect_to_the_slash_free_path` — and leaves a trailing
    slash a route does match to that route.

    The five `x-ratelimit-*` headers ride on this 404, via `rate_limit_headers`, for a caller that
    sent no `Authorization` header at all, and on no other: the anonymous limit is counted by
    address, ahead of and independent of routing, where a credential's window only starts once a
    route is reached (anonymous `/repos/psf/requests/` answered `used` 45, 46 then 47 across a pair
    of bad-bearer 404s that carried no headers and moved no window between them, measured
    2026-09-17) — see `_github_routes` for a header real reads as no credential and
    for a matched route, which draw the same line.

    `redirect_slashes` is a setting of the whole app's `Router`, shared by every vendor mounted
    here, and the vendors measured answer a trailing slash each their own way (Notion, Atlassian and
    Google have middlewares of their own below) — so this intercepts ahead of routing rather than
    turning the flag off for all of them. Registered inside `resolve_github_id_paths`, so an
    id-keyed path is already its login-keyed spelling by the time the question is asked and refuses
    its slash with the rest; and outside `report_github_rate_limit` and the version echo, so a
    refused path reaches the rate limiter only through the call below and never carries the echo.

    An anonymous caller's spent rate-limit window outranks this 404 too: `GET /repos/{owner}/{repo}/`
    answers real's 403 rather than this 404 once the window is spent, `server: Varnish` (measured
    against api.github.com 2026-09-23) — this middleware runs OUTSIDE `report_github_rate_limit`, so
    a path this middleware intercepts would otherwise never reach ``rate_limit_refusal`` at all. A
    token is unaffected: the same window spent under a token still answers this 404 (measured the
    same day, on `/search/issues/`), which is why the refusal is checked only for a caller with no
    `Authorization` header, matching the header-reporting branch below it.

    `/rate_limit/` with no `Authorization` header is neither: it is answered by the `server:
    fasthttp` front that answers `/rate_limit` itself, `404 Not Found` in `text/plain` with none of
    the five, never counted (`used` stayed put across two of them) and never refused, the anonymous
    `core` window spent or not (measured against api.github.com 2026-09-23). Any `Authorization`
    header — a valid token, a bad bearer or `Basic` — gets the JSON 404 below, from `server:
    github.com`.
    """
    anonymous = "authorization" not in request.headers
    if anonymous and request.url.path.rstrip("/") == github.RATE_LIMIT_PATH:
        return PlainTextResponse("404 Not Found", status_code=404)
    if anonymous:
        refusal = github.rate_limit_refusal(request)
        if refusal is not None:
            return refusal
    response = await _http_exception_handler(request, StarletteHTTPException(status_code=404))
    if anonymous:
        headers = github.rate_limit_headers(request, response.status_code)
        for name, value in headers.items():
            response.headers[name] = value
    return response


@_middleware(
    lambda scope: errors.notion.owns(_url_path(scope)) and scope["method"] in notion.ROUTED_METHODS
)
async def report_notion_headers(request: Request, call_next):
    """Put ``notion.APPLICATION_HEADERS`` on a `/notion` answer to one of ``notion.ROUTED_METHODS``,
    a `HEAD` among them as the GET it is rewritten to outside this one. Registered before
    ``read_a_notion_body_as_express_does``, which makes it the inner of the two, so a body that one
    refuses is answered without them, as real answers it."""
    response = await call_next(request)
    for name, value in notion.APPLICATION_HEADERS.items():
        response.headers[name] = value
    return response


@_middleware(
    lambda scope: errors.notion.owns(_url_path(scope)) and scope["method"] in notion.ROUTED_METHODS
)
async def refuse_a_notion_path_that_does_not_decode(request: Request, call_next):
    """Answer a `/notion` path with ``notion.undecodable_url``'s 400 where it gives one. Registered
    after ``report_notion_headers``, which makes it the outer of the two, so its 400 goes without
    that one's headers, and before ``read_a_notion_body_as_express_does``, which makes it the inner
    of those two, so a body Express refuses is refused first."""
    refusal = notion.undecodable_url(request)
    return refusal if refusal is not None else await call_next(request)


@_middleware(lambda scope: errors.notion.owns(_url_path(scope)))
async def read_a_notion_body_as_express_does(request: Request, call_next):
    """Read a `/notion` request's body the way Express reads one in front of every Notion route,
    and answer the refusal it draws there, ahead of the route, the credential and the version
    (``notion.front_door_body``). Registered before the trailing-slash rewrite below, which makes it
    the inner of the two, so the path it derives an answer's ids from is the one the route sees."""
    refusal = await notion.front_door_body(request)
    return refusal if refusal is not None else await call_next(request)


@_middleware(
    lambda scope: errors.notion.owns(_url_path(scope)) and scope["method"] in notion.ROUTED_METHODS
)
async def report_notion_etag(request: Request, call_next):
    """Put ``express_http.weak_etag``, computed over its body, on each JSON Notion answer, and
    answer a request ``notion.not_modified`` finds fresh with a 304 that carries the tag and the
    answer's headers but its body, `content-type` and `content-length`.

    Measured against api.notion.com on 2026-10-27: the 200s of `users/me`, `pages/{id}` and
    `search`, the 401s (the OAuth client endpoints' among them), the 400s, a 404 and a 503, and
    the body reader's 413 and 415 each carried the tag over its own body, a `HEAD` the tag of the
    body its `GET` answers; the root's 302 and a CORS preflight's 204 carried none. The
    computation was checked against the bodies kept whole.

    Registered after ``read_a_notion_body_as_express_does``, which makes it the outer of the
    two, so a refusal that reader answers carries the tag too; and long before the `HEAD` rewrite
    below, which makes it the inner of those two, so a `HEAD` is tagged over the body of the `GET`
    it is rewritten to. A method outside ``notion.ROUTED_METHODS`` is left out, as
    ``report_notion_headers`` leaves it: its 405 is the framework's, where real's front door answers
    with a page of its own. An answer that is not a JSON body carries none either.
    """
    response = await call_next(request)
    if not response.headers.get("content-type", "").startswith("application/json"):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    if notion.not_modified(request, response.status_code):
        tagged = Response(status_code=304)
        tagged.raw_headers = [
            (name, value)
            for name, value in response.raw_headers
            if name not in (b"content-type", b"content-length")
        ]
    else:
        tagged = Response(body, status_code=response.status_code)
        tagged.raw_headers = response.raw_headers
    tagged.headers["etag"] = express_http.weak_etag(body)
    return tagged


def _is_guid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


@_middleware(lambda scope: _url_path(scope).startswith("/msgraph/"))
async def read_a_graph_request_the_way_graph_does(request: Request, call_next):
    """A `/msgraph` request reaches the Teams routes as Graph reads it, and answers with the headers
    Graph sends.

    Two `Authorization` headers are refused by the front Graph sits behind before anything is read,
    with an HTML page rather than a Graph error, and an `OPTIONS` or `HEAD` with an empty 405,
    credential or none. Every other request has its path rewritten to the spelling the routes match
    (``msteams.normalize_path``), and every answer carries the request's id as `request-id` and
    `client-request-id` — the ids its `innerError` names, the second being the caller's own where it
    sent a GUID one — with a 200's JSON served as OData under `OData-Version: 4.0` (measured against
    graph.microsoft.com, 2026-10-21).
    """
    if len(request.headers.getlist("authorization")) > 1:
        return Response(
            msteams.DUPLICATE_HEADER_PAGE,
            status_code=400,
            media_type="text/html; charset=us-ascii",
            headers={"Connection": "close"},
        )
    msteams.normalize_path(request.scope)
    request_id = str(uuid.uuid4())
    sent = request.headers.get("client-request-id", "")
    client_id = sent if _is_guid(sent) else None
    reset = msgraph_errors.REQUEST_ID.set(request_id)
    reset_client = msgraph_errors.CLIENT_REQUEST_ID.set(client_id)
    try:
        if request.method in ("OPTIONS", "HEAD"):
            response = Response(status_code=405)
        else:
            response = await call_next(request)
    finally:
        msgraph_errors.REQUEST_ID.reset(reset)
        msgraph_errors.CLIENT_REQUEST_ID.reset(reset_client)
    response.headers["request-id"] = request_id
    response.headers["client-request-id"] = client_id or request_id
    if response.status_code == 200 and response.headers.get("content-type", "").startswith(
        "application/json"
    ):
        response.headers["content-type"] = msgraph_errors.JSON_MEDIA_TYPE
        response.headers["OData-Version"] = "4.0"
    return response


def _a_slashed_notion_path(scope: Scope) -> bool:
    path = _url_path(scope)
    return path.startswith("/notion/") and path.endswith("/") and len(path) > len("/notion//")


@_middleware(_a_slashed_notion_path)
async def serve_a_slashed_notion_path_as_the_path_without_it(request: Request, call_next):
    """One trailing slash on a `/notion` path is not part of the path: real serves what the
    slash-free spelling serves.

    Measured against api.notion.com on 2026-09-22: `GET /v1/users/me/` and `POST /v1/search/`
    answer the credential's 401, the same as without the slash, where `GET /v1/users/me//` is
    `invalid_request_url` at 400 — so exactly one slash is dropped and a second is a path segment
    like any other. The rewrite runs ahead of routing because ``notion.unmatched_router`` would
    otherwise claim every slashed spelling and answer 400 where real answers what the route
    answers.

    The vendor root is not rewritten, and neither is `/notion//`: on 2026-10-31 real answered `//`
    the URL's 400, where `/` is its redirect (``notion.root``).

    GitHub's trailing slash is the opposite rule and has its own middleware above; the two are
    measured separately because the vendors answer differently.
    """
    trimmed = request.url.path[:-1]
    request.scope["path"] = trimmed
    request.scope["raw_path"] = trimmed.encode()
    return await call_next(request)


@_middleware(
    lambda scope: errors.notion.owns(_url_path(scope)) and scope["method"] in notion.ROUTED_METHODS
)
async def report_notion_cors(request: Request, call_next):
    """Answer a `/notion` request as real's CORS layer does on the paths it sits in front of
    (``notion.answers_cors``), and put a `vary` on each answer.

    Measured against api.notion.com on 2026-10-27: on those paths a request whose `Origin` has a
    value got ``notion.CORS_HEADERS`` on its answer, the URL's 400 and the body reader's
    `invalid_json` and 415 among them, and each answer there with a `content-type` was
    `vary: Origin, Accept-Encoding`, with `Origin` or without; an `OPTIONS` with
    `Access-Control-Request-Method` beside that `Origin` (`POST`, `FOO` and an empty one alike) was
    instead a 204 with no body and `vary: Origin`, ahead of the URL check. An `Origin` that is
    empty, a space or a tab counted as none, and on 2026-10-28 an `Origin` sent twice or three
    times counted when one of them had a value. On the other paths `Origin` changed nothing
    (``notion.answers_cors`` has their `vary`), and on 2026-10-31 the root's `vary: Accept`
    (``notion.root``) came first, with `Accept-Encoding` after it where the answer had a
    `content-type`. On 2026-10-28 the 304 an `If-None-Match: *` draws, which carries no
    `content-type`, was `vary: Origin`, with the CORS headers as `Origin` asked.

    Registered after ``serve_a_slashed_notion_path_as_the_path_without_it``,
    ``read_a_notion_body_as_express_does`` and ``report_notion_etag``, which makes it the outer of
    the four: it reads the path with its trailing slash as sent, answers a preflight before the
    body is read, and puts its headers on a 304.
    """
    origin = any(value.strip(" \t") for value in request.headers.getlist("origin"))
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    if not notion.answers_cors(raw_path.decode("latin-1")):
        response = await call_next(request)
        vary = response.headers.get("vary")
        if "content-type" in response.headers:
            response.headers["vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
        return response
    if (
        origin
        and request.method == "OPTIONS"
        and "access-control-request-method" in request.headers
    ):
        response = Response(status_code=204, headers={"vary": "Origin"})
    else:
        response = await call_next(request)
        response.headers["vary"] = (
            "Origin, Accept-Encoding" if "content-type" in response.headers else "Origin"
        )
    if origin:
        for name, value in notion.CORS_HEADERS.items():
            response.headers[name] = value
    return response


def _a_notion_path_as_routed(path: str) -> str:
    """``path`` as the router will read it, under either spelling: the one trailing slash
    :func:`serve_a_slashed_notion_path_as_the_path_without_it` drops, dropped."""
    if path.startswith("/notion/") and path.endswith("/") and len(path) > len("/notion//"):
        return path[:-1]
    return path


@_middleware(
    lambda scope: errors.notion.owns(_url_path(scope)) and scope["method"] in notion.ROUTED_METHODS
)
async def route_a_notion_path_as_sent(request: Request, call_next):
    """Route a `/notion` request by its path as sent, where reading it as the server decoded it
    would change the answer: the scope's path is replaced with the raw path's spelling, and
    routing reads that.

    The server decodes the whole path before routing, so an escape in a segment a route reads as a
    name routes where the decoded segment routes. Measured against api.notion.com on 2026-10-28,
    Notion reads the path as sent instead: `/v1/user%73/me`, `/v1%2Fusers/me`, `/v1/users%2Fme`,
    `/%761/users/me`, `/v%31/users/me` and `/v1/%75sers/me` are the URL's 400 `invalid_request_url`
    (on 2026-11-04 with no `Authorization` and with a bad token too), where an escape in the segment
    a route reads as a value is decoded into the value: `/v1/users/m%65` and `/v1/users/%6De` are
    the `users/{user_id}` route reading `me`, and `/v1/users/me%2F` that route reading `me/`. An
    escaped slash at the end of a value stays in it: on 2026-11-04 `/v1/users/{id}%2F` with the
    bot's id (and `%2f`), and `/v1/pages/{id}%2F` and `/v1/blocks/{id}%2F` with a page's id, were
    the validator's 400 naming the id with its `/`, where `/v1/users/{id}/` and `/v1/pages/{id}/`
    were the user and the page, and `/v1/users/m%65/` the 400 naming `me`. So, of the paths that
    keep the slash after `/notion` (the mount's, which is not part of the path Notion reads), one
    that ends in an escaped slash is routed as sent, which keeps the trailing-slash rewrite from
    dropping that slash, and so is one whose two spellings :func:`backlot.routers.notion.reading`
    reads differently; any other path is not rewritten.

    Registered after :func:`report_notion_cors`, which makes it the outermost of the Notion
    layers: it reads the raw path before the trailing-slash rewrite replaces it. It leaves
    `raw_path` as sent, and the CORS layer inside reads the path off that. A route the spelling
    as sent routes to captures a value still escaped, which the `notion_path_as_sent` scope key
    marks."""
    sent = (request.scope.get("raw_path") or b"").decode("latin-1")
    if "%" not in sent or not sent.startswith("/notion/"):
        return await call_next(request)
    scope = request.scope
    if sent.endswith(("%2F", "%2f")) or notion.reading(
        scope, _a_notion_path_as_routed(scope["path"])
    ) != notion.reading(scope, _a_notion_path_as_routed(sent)):
        request.scope["path"] = sent
        request.scope["notion_path_as_sent"] = True
    return await call_next(request)


def _a_slashed_hubspot_path(scope: Scope) -> bool:
    path = _url_path(scope)
    return (
        path.startswith("/hubspot/")
        and path.endswith("/")
        and len(path.rstrip("/")) > len("/hubspot")
    )


@_middleware(_a_slashed_hubspot_path)
async def serve_a_slashed_hubspot_path_as_the_path_without_it(request: Request, call_next):
    """Trailing slashes on a `/hubspot` path are not part of the path: real serves what the
    slash-free spelling serves, where Starlette's router would answer a 307 to it.

    Measured against api.hubapi.com with a service key: on 2026-10-19, `GET` on the contacts
    listing, a contact and its v4 associations, and `POST` on `search` and `batch/read`, each with a
    slash, answered 200; the associations page and the search answer were byte for byte the
    slash-free ones, and the contact was the same contact. On 2026-10-22 `contacts//` and
    `contacts///` were the listing and `contacts/1//` the 404 page `contacts/1` gets, so every
    trailing slash is dropped."""
    trimmed = request.url.path.rstrip("/")
    request.scope["path"] = trimmed
    request.scope["raw_path"] = trimmed.encode()
    return await call_next(request)


def _a_hubspot_record_id_holding_an_escaped_slash(scope: Scope) -> bool:
    raw = scope.get("raw_path") or b""
    return raw.startswith(b"/hubspot/") and hubspot.record_id_path_as_sent(raw) is not None


@_middleware(_a_hubspot_record_id_holding_an_escaped_slash)
async def route_a_hubspot_record_id_with_an_escaped_slash(request: Request, call_next):
    """Route a `%2F` in a HubSpot record id as part of the id, where a bare `/` still splits the
    path: measured against api.hubapi.com on 2026-10-31 (UTC), `GET
    /crm/v3/objects/contacts/nope%2Fx` answered the record 404 naming `nope/x` in `context.id`,
    while `nope/x` unescaped was the 197-byte not-found page. The route captures the id as sent,
    and ``hubspot.record_id_from_path`` decodes it once."""
    request.scope["path"] = hubspot.record_id_path_as_sent(request.scope["raw_path"])
    request.scope[hubspot.RECORD_ID_AS_SENT] = True
    return await call_next(request)


_GRAPHQL_ENDPOINTS = ("/linear/graphql", "/fireflies/graphql")


def _off_a_graphql_endpoint(scope: Scope) -> bool:
    path = scope["path"]
    return path.startswith(("/linear/", "/fireflies/")) and path not in _GRAPHQL_ENDPOINTS


@_middleware(_off_a_graphql_endpoint)
async def route_a_linear_or_fireflies_path_as_its_front_does(request: Request, call_next):
    """Route a `/linear` or `/fireflies` path but the endpoint's own to the route that answers it as
    the vendor's front does: a `/linear` path Express hands Apollo Server
    (``linear.routes_to_apollo``) to ``linear.graphql``, and any other to the vendor's root route
    (``linear.express``, ``fireflies.unrouted``), each of which reads the path as sent off the raw
    path, which is left alone. Starlette's own routing is not asked: its pattern for the endpoint
    takes a path with a newline after it (`/graphql%0A`), and its `path` convertor none with a
    newline inside it, where each vendor's front reads both as another path."""
    vendor = request.scope["path"].split("/")[1]
    served = vendor == "linear" and linear.routes_to_apollo(
        linear.express_path(sent_path(request.scope))
    )
    request.scope["path"] = f"/{vendor}/graphql" if served else f"/{vendor}/"
    return await call_next(request)


def _google_route_match(scope: Scope) -> Match:
    """How the best Google route matches this scope: in full, by its path alone (``PARTIAL``, the
    router's 405), or not at all. Asked of ``backlot.routers.google.router``, which holds the Google
    routes and nothing else."""
    best = Match.NONE
    for route in google.router.routes:
        match = route.matches(scope)[0]
        if match is Match.FULL:
            return match
        if match is Match.PARTIAL:
            best = match
    return best


def _google_path_not_routed_as_sent(scope: Scope) -> bool:
    """Whether this scope's path is a Google family path whose raw path ends in a slash, or that no
    Google route serves under its method. Drive's and Gmail's mounts alone and a path that runs on
    from one (`/drive/v3x`) are family paths too, where the editor APIs' are those under their
    mount."""
    path = scope["path"]
    family = errors.google.family(path)
    if family is None or (
        family == errors.google.EDITOR
        and not any(path.startswith(f"{p}/") for p in errors.google.PREFIXES)
    ):
        return False
    raw = scope.get("raw_path") or path.encode()
    return raw.endswith(b"/") or _google_route_match(scope) is not Match.FULL


@_middleware(_google_path_not_routed_as_sent)
async def route_a_google_path_the_way_google_does(request: Request, call_next):
    """Trailing slashes on a Google family path are not part of the path: real serves what the
    slash-free spelling serves, however many there are, refusals included. Measured 2026-10-11
    against the five hosts, on the spellings ``tests/test_google.py::_SLASHED_ROWS`` lists. And an
    operation Google publishes that no route here serves under the request's method is refused as a
    served route refuses before it runs, ahead of the router's 404 or 405
    (``backlot.routers.google.refuse_an_unserved_operation``). A standard method no Drive or
    Gmail operation serves is the front end's HTML 404 instead
    (``backlot.routers.google.front_end_not_found``).

    An escaped slash is not one of them — `values/A1%2F` is real's 400 `Unable to parse range: A1/`
    — so the slashes counted are the raw path's. Nor is a run of slashes inside a path:
    `/drive/v3//files` and `users/me//labels` are real's unrouted 404, and so are `values` and
    `values/`, whose range would be empty. With the slash gone no route here matches `values`, and
    the router's `redirect_slashes` would answer it with a 307 to `values/`, which the route reading
    `values/{a1_range:path}` takes; so a path that matches no route once its slashes are gone is the
    unrouted 404 here.

    The raw path keeps the slashes, because a Drive download sent as a batch part is redirected to
    its path as sent, slashes and all, which ``backlot.routers.google._drive_batch_redirect`` builds
    from the raw bytes. The path is the scope's rather than ``request.url``'s (:data:`_REPARSED`).
    """
    path = request.scope["path"]
    raw = request.scope.get("raw_path") or path.encode()
    slashes = len(raw) - len(raw.rstrip(b"/"))
    request.scope["path"] = path[: len(path) - slashes]
    match = _google_route_match(request.scope)
    if match is not Match.FULL:
        if (
            errors.google.family(path) in (errors.google.DRIVE, errors.google.GMAIL)
            and request.method in ("GET", "POST", "PUT", "PATCH", "DELETE")
            and not google.is_an_unserved_operation(request)
        ):
            return google.front_end_not_found(request)
        try:
            google.refuse_an_unserved_operation(request)
        except StarletteHTTPException as exc:
            return await _http_exception_handler(request, exc)
        if match is Match.NONE:
            return await _http_exception_handler(request, StarletteHTTPException(status_code=404))
    return await call_next(request)


def _a_drive_batch_subpath(scope: Scope) -> bool:
    """Whether this scope is a ``POST`` below Drive's batch endpoint, which real reads as the
    endpoint itself."""
    return scope["method"] == "POST" and _url_path(scope).startswith("/batch/drive/v3/")


@_middleware(_a_drive_batch_subpath)
async def route_a_drive_batch_subpath_as_the_endpoint(request: Request, call_next):
    """Read a ``POST`` to any path below ``/batch/drive/v3/`` as that endpoint, as
    www.googleapis.com did on 2026-10-30 (UTC): ``/batch/drive/v3/nopex``,
    ``/batch/drive/v3/nope%80x``, ``/batch/drive/v3/nope%C3%A9x`` and ``/batch/drive/v3/`` each
    answered the batch endpoint with its part, not the router's 404 or a redirect to the
    slash-free path."""
    request.scope["path"] = "/batch/drive/v3"
    if "raw_path" in request.scope:
        request.scope["raw_path"] = b"/batch/drive/v3"
    return await call_next(request)


#: The prefixes of the Drive and Gmail batch endpoints of www.googleapis.com.
_BATCH_ENDPOINTS = ("/batch/drive/", "/batch/gmail/")


def _a_www_googleapis_target_the_front_end_answers(scope: Scope) -> bool:
    """Whether this scope's path is one of www.googleapis.com that no route here serves and the
    front end answers itself: a path under `/drive` that is no family path, a `GET`, a `PUT`, a
    `PATCH` or a `DELETE` under a batch endpoint (:data:`_BATCH_ENDPOINTS`), and a path under
    `/upload/drive`."""
    path = _url_path(scope).rstrip("/")
    method = scope["method"]
    if errors.google.family(path) is not None:
        return False
    if path.startswith("/upload/drive"):
        return path == "/upload/drive" or path.startswith("/upload/drive/")
    if path.startswith("/drive"):
        return True
    return path.startswith(_BATCH_ENDPOINTS) and method in ("GET", "PUT", "PATCH", "DELETE")


@_middleware(_a_www_googleapis_target_the_front_end_answers)
async def answer_a_www_googleapis_target_no_route_serves_as_the_front_end_does(
    request: Request, call_next
):
    """Answer a target :func:`_a_www_googleapis_target_the_front_end_answers` names: a `GET`, a
    `HEAD` or a `DELETE` under `/upload/drive` with the uploads' 405
    (``google.upload_server_refusal``), and a `GET`, a `POST`, a `PUT`, a `PATCH` or a `DELETE`
    elsewhere with the 404 page (``google.front_end_not_found``); another method goes on to the
    router. Measured on www.googleapis.com with no credential and one connection per request:
    `GET /drive`, `/drive/v1/about`, `/batch/drive/v3` and `/batch/drive/v3/` were that page on
    2026-11-27 (UTC), and so were a `POST`, a `PUT`, a `PATCH` and a `DELETE` on `/drive`,
    `GET /batch/drive/v2`, `/batch/gmail/v1` and `/batch/drive/v3/x`, and a `PUT`, a `PATCH` and a
    `DELETE` on `/batch/drive/v3` on 2026-11-28."""
    if request.url.path.startswith("/upload/"):
        if request.method in ("GET", "HEAD", "DELETE"):
            return google.upload_server_refusal()
        return await call_next(request)
    if request.method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return google.front_end_not_found(request)
    return await call_next(request)


@_middleware(lambda scope: errors.atlassian.is_confluence(_url_path(scope)))
async def refuse_a_confluence_content_type_spring_fails(request: Request, call_next):
    """Answer a Spring Confluence request whose `Content-Type` carries a charset Java cannot name
    with the empty 500 real answers (``atlassian.refuse_a_spring_confluence_charset``), and then one
    its multipart parser fails (``atlassian.refuse_a_spring_confluence_multipart``), ahead of
    routing. Registered before the slash rewrite, which makes it the inner of the two, so it reads
    the path that rewrite leaves and the spelling it keeps; the front door stays outside both, so
    the gateway's `PATCH` 405 still comes first.
    """
    refused = atlassian.refuse_a_spring_confluence_charset(request)
    if refused is None:
        refused = atlassian.refuse_a_spring_confluence_multipart(request)
    if refused is not None:
        return refused
    return await call_next(request)


@_middleware(lambda scope: errors.atlassian.is_confluence(_url_path(scope)))
async def refuse_an_unreadable_confluence_basic(request: Request, call_next):
    """Answer a Confluence request carrying a Basic value Tomcat cannot read with Tomcat's 401
    page (``atlassian.refuse_an_unreadable_confluence_basic``), ahead of routing and of the
    charset refusal. Registered between that refusal and the slash rewrite, so it reads the path
    the rewrite leaves, as that refusal does, and runs before it; the front door stays outside
    both, so the gateway's `PATCH` 405 still comes first.
    """
    refused = atlassian.refuse_an_unreadable_confluence_basic(request)
    if refused is not None:
        return refused
    return await call_next(request)


@_middleware(lambda scope: scope["path"].startswith(f"{errors.atlassian.PREFIX}/"))
async def normalise_the_slashes_in_an_atlassian_path(request: Request, call_next):
    """Route an `/atlassian` path the way the real gateway does: runs of slashes are one, and a
    trailing slash is not part of the path.

    Measured on Atlassian Cloud, 2026-09-22: `/rest/api/3/serverInfo/`, `/rest/api/2/field/`,
    `/rest/api/3/issue/{key}/`, `/wiki/rest/api/space/`, `/wiki/rest/api/content/` and
    `/wiki/rest/api/space/{key}/` each answer 200, as do the same paths with the slash doubled and
    `/rest/api/3//serverInfo` with the run in the middle; a `HEAD` and an `OPTIONS` on the slashed
    spelling answer what the slash-free one answers.

    What the request ECHOES is not normalised the same way, which is why the path is kept: real
    collapses an interior run in `detail`, `instance` and Confluence's `null for uri:` message
    (`/api/3//nope` comes back `/api/3/nope`) but leaves a trailing slash in all three
    (`/nopesuchroute/` comes back `/nopesuchroute/`). Nor are its escapes: real echoes the path as
    it arrived, decoding only some of them (``errors.atlassian.echoed_spelling``), where routing
    reads the decoded path. That spelling is built from `raw_path` before the rewrite below
    replaces it, and stashed on the scope for ``backlot.routers.atlassian._echoed_path`` to read.

    Ahead of routing, because the answer for a path no route matches is a route of its own
    (`atlassian.unmatched_router`), which would otherwise claim every slashed spelling of a served
    one. GitHub's trailing slash is the opposite rule and has its own middleware above -- the two
    vendors are measured separately.
    """
    # the decoded path as the server parsed it rather than `request.url`'s (:data:`_REPARSED`): an
    # escaped `#` would hide a trailing slash after it (`POST /rest/api/3/issue/A%23B/` is real's
    # 405, 2026-10-17)
    original = request.scope["path"]
    raw = request.scope.get("raw_path") or original.encode()
    path = utf8_escapes.decode_path(raw) if errors.atlassian.is_confluence(original) else original
    collapsed = re.sub("/{2,}", "/", path)
    routed = collapsed.rstrip("/")
    # `/atlassian/` is the mount itself rather than a path under it: stripping its slash leaves a
    # path no route matches, which Starlette answers with a 307 back to the spelling that arrived.
    # It keeps its slash and reaches the catch-all like any other unserved path.
    if routed == errors.atlassian.PREFIX:
        routed = collapsed
    request.scope["atlassian_echo_path"] = errors.atlassian.echoed_spelling(
        raw.decode("latin-1"), confluence=errors.atlassian.is_confluence(path)
    )
    if routed != path:
        request.scope["raw_path"] = routed.encode()
    if routed != original:
        request.scope["path"] = routed
    return await call_next(request)


@_middleware(
    lambda scope: _url_path(scope).startswith(("/github/repositories/", "/github/organizations/"))
)
async def resolve_github_id_paths(request: Request, call_next):
    """Serve `/github/repositories/{id}/…` and `/github/organizations/{id}/…` as what the
    login-keyed paths serve, because that is the form real's page urls take (see
    ``_page_base_url``) and a page url a client cannot follow is worse than no header at all.

    A rewrite rather than a redirect: real answers 200 on `/repositories/{id}/collaborators`
    directly, so a 302 would be a shape a client only meets here.

    The rewrite happens on the PREFIX, whatever the id turns out to name, so that these paths
    answer in the order the named ones do — see ``canonical_id_path`` for why resolving first would
    tell an unauthenticated caller which ids the corpus holds.
    """
    path = request.url.path
    acl = getattr(request.app.state, "acl", None)
    canonical = github.canonical_id_path(
        request.app.state.conn, getattr(acl, "org_name", None) or get_settings().org_name, path
    )
    if canonical is not None:
        request.scope["path"] = canonical
        request.scope["raw_path"] = canonical.encode()
    return await call_next(request)


def _a_github_path_holding_an_escaped_slash(scope: Scope) -> bool:
    """Whether this scope's `/github` path holds a `%2F` as sent and is not already the path as
    sent, which :func:`route_a_github_route_spelt_with_an_escape_as_sent` makes it."""
    raw = scope.get("raw_path") or b""
    return (
        raw.startswith(b"/github/")
        and re.search(rb"%2[Ff]", raw) is not None
        and scope["path"] != raw.decode("latin-1")
    )


def _github_path_as_real_routes_it(scope: Scope) -> str:
    """This scope's raw path with each segment decoded on its own and a `/` it decodes to kept as
    `%2F`, but for the segments the route that matches reads as one ``path`` parameter, which are
    decoded together. An id-keyed path is matched as the login-keyed one it stands for
    (:func:`resolve_github_id_paths`)."""
    raw = scope["raw_path"].decode("latin-1").split("/")
    kept = [urllib.parse.unquote(segment).replace("/", "%2F") for segment in raw]
    shift = 1 if kept[2] == "repositories" else 0
    named = [*kept[:2], "repos", "-", *kept[3:]] if shift else kept
    route = next(
        (
            r
            for r in github.router.routes
            if r.matches({**scope, "path": "/".join(named)})[0] is not Match.NONE
        ),
        None,
    )
    pattern = getattr(route, "path", "").split("/")
    at = next((i - shift for i, part in enumerate(pattern) if part.endswith(":path}")), None)
    if at is None:
        return "/".join(kept)
    end = len(raw) - (len(pattern) - shift - at - 1)
    return "/".join([*kept[:at], urllib.parse.unquote("/".join(raw[at:end])), *kept[end:]])


@_middleware(_a_github_path_holding_an_escaped_slash)
async def route_a_github_path_the_way_github_does(request: Request, call_next):
    """Route a `/github` path holding an escaped slash as real routes it
    (:func:`_github_path_as_real_routes_it`): a `%2F` is part of the segment that holds it, but in
    the branch, ref, commit or file a route reads as the rest of the path it stands for a `/`.

    Measured against api.github.com on 2026-11-10 and 2026-11-11 with a token, each request with its
    own cache-buster. `repos/octocat/Hello-World%2Fissues%2F1` was the 404 of a repository that does
    not exist, `orgs/psf%2Frepos` the organization route's 404, and `search%2Fcode`,
    `repos/psf/requests/statuses%2F`, `repos/octocat/Hello-World/issues%2F1` and
    `agents%2Frepos/psf/gateway/nosuch` the 404 of a path no route matches, the last with no
    credential and with `Bearer nope` too. On Hello-World, `issues/1%2F1`, `issues/1%2F`,
    `issues/1%2Fx`, `issues/1%252F1`, `issues/1%2F1/comments` and `pulls/1%2F1` answered as
    `issues/1x`, `issues/1x/comments` and `pulls/1x` do. On psf/requests, `branches/`, `commits/`,
    `git/ref/heads/`, `git/trees/` and `statuses/` followed by `proposed%2F3.0.0`,
    `git/ref/heads%2Fproposed%2F3.0.0` and `contents/src%2Frequests%2Fapi.py` answered as the
    spelling with a `/` does, as `branches/`, `git/trees/` and `contents/` did under
    `repositories/{id}`, while `branches/proposed%252F3.0.0` and
    `git/ref/heads%2Fproposed%252F3.0.0` answered as a branch the repository does not have. On
    2026-11-11 each of these paths carried the same `x-ratelimit-*` and
    `x-github-api-version-selected` header names as the answer named for it.

    Registered after :func:`resolve_github_id_paths`, which makes it the outer of the two, so an
    id-keyed path is routed with its `%2F` intact before the id is resolved to its login-keyed
    spelling.
    """
    request.scope["path"] = _github_path_as_real_routes_it(request.scope)
    return await call_next(request)


def _github_path_by_login(path: str) -> str:
    """``path`` with a `/github/repositories/{id}` or `/github/organizations/{id}` in front read as
    the `/github/repos/{owner}/{repo}` or `/github/orgs/{org}` it stands for
    (:func:`resolve_github_id_paths`), with `-` for the owner and the id for the name, so the
    GitHub routes can be matched against it."""
    for by_id, by_login in (
        ("/github/repositories/", "/github/repos/-/"),
        ("/github/organizations/", "/github/orgs/"),
    ):
        if path.startswith(by_id):
            return by_login + path.removeprefix(by_id)
    return path


def _a_github_route_spelt_with_an_escape(scope: Scope) -> bool:
    """Whether real routes this scope's `/github` path as decoded (:func:`_github_routes`) but not
    as sent: an escape, in either case of hex, in a segment the route spells out rather than reads
    as a parameter. A path holding a `%2F` is read as
    :func:`route_a_github_path_the_way_github_does` routes it, and an id-keyed one as
    :func:`_github_path_by_login` reads it."""
    raw = scope.get("raw_path") or b""
    if not raw.startswith(b"/github/") or b"%" not in raw:
        return False
    decoded = (
        _github_path_as_real_routes_it(scope)
        if _a_github_path_holding_an_escaped_slash(scope)
        else scope["path"]
    )
    sent = raw.decode("latin-1")
    return _github_routes({**scope, "path": _github_path_by_login(decoded)}) and not _github_routes(
        {**scope, "path": _github_path_by_login(sent)}
    )


@_middleware(_a_github_route_spelt_with_an_escape)
async def route_a_github_route_spelt_with_an_escape_as_sent(request: Request, call_next):
    """Route a `/github` path with an escape in a segment its route spells out as real routes it:
    as the path as sent, which no route serves, so it answers as a path real does not route
    (:func:`_github_routes`).

    Measured against api.github.com on 2026-11-20 (UTC) over raw HTTP/1.1 on TLS, each request with
    its own cache-buster. With a token, a `GET` of `/rate%5Flimit`, `/rate%5flimit`,
    `/%72ate_limit`, `/z%65n`, `/rep%6Fs/psf/requests`, `/repos/psf/requests/issue%73`,
    `/repositories/1362490/issue%73`, `/re%70ositories/1362490/issues`,
    `/organizati%6Fns/50630501/repos`, `/organizations/50630501/rep%6Fs`,
    `/rep%6Fs/psf/requests/contents/src%2Frequests%2Fapi.py` and
    `/repos/psf/requests/c%6Fntents/src%2Frequests%2Fapi.py` was the 404 of `/nosuchroute`, byte for
    byte, with none of the five `x-ratelimit-*` and no `x-github-api-version-selected`, where the
    spelling with no escape was a 200. `/rep%6Fs/psf/requests%2Fnope` was that 404 as well, where
    `/repos/psf/requests%2Fnope` was the repository route's 404 with the five and the echo;
    `/repos/psf/requests/c%6Fntents/src/` and `/rep%6Fs/psf/re%00quests` were that 404 too, where
    `/repos/psf/requests/contents/src/` was a 302 and `/repos/psf/re%00quests` a 400; and
    `/repos/ps%66/requests` and `/organizations/5063050%31/repos` were the 200 of the spelling with
    no escape. With `Bearer nope`, `/z%65n`, `/rate%5Flimit`, `/rep%6Fs/psf/requests`,
    `/agent%73/repos/psf/requests/nosuch` and `/agents/rep%6Fs/psf/requests/nosuch` were that 404
    too, where `/zen` and `/agents/repos/psf/requests/nosuch` were the 401 "Bad credentials". With
    no `Authorization`, `/rate%5Flimit`, `/rep%6Fs/psf/requests`, `/rep%6Fs/psf/re%00quests`,
    `/repos/psf/requests/issue%73`, `/z%65n` and `/agents/rep%6Fs/psf/requests/nosuch` were the 404
    of `/nosuchroute` with the five.

    Registered after :func:`route_a_github_path_the_way_github_does` and
    :func:`resolve_github_id_paths`, which makes it the outer of the three, so an id-keyed path is
    rewritten before its id is resolved.
    """
    request.scope["path"] = request.scope["raw_path"].decode("latin-1")
    return await call_next(request)


@_middleware(
    lambda scope: (
        errors.atlassian.owns(_url_path(scope))
        and re.sub("/{2,}", "/", _url_path(scope)).startswith("/atlassian/rest/")
        and errors.atlassian.is_unsupported_browser(Headers(scope=scope).get("user-agent"))
    )
)
async def redirect_an_unsupported_browser_off_jira(request: Request, call_next):
    """Redirect a Jira REST request from Internet Explorer 11 to the unsupported-browser page, as
    Jira does (``atlassian.unsupported_browser_redirect``), ahead of every route and every refusal
    Jira itself gives: its 415, its 406, the body it cannot parse, its 404s, an `OPTIONS` and
    Spring's 500 for an `Accept` it cannot sort alike.

    Registered before :func:`refuse_a_bearer_jira_cannot_read`, so it runs inside it and inside the
    front door: the Connect-token 403, the CDN's 400 for a `%00` and the edge's 400 for a `PATCH`
    are answered first, as on real. Confluence is not here: both its mounts answered the same
    `User-Agent` as `curl/8` (``errors.atlassian.is_unsupported_browser``). The path under the mount
    is read with each run of slashes as one, as the gateway routes it, since the slash rewrite runs
    inside this one: `//rest/api/3/serverInfo` and `///rest/api/3/serverInfo` redirected too (Jira
    Cloud, 2026-11-17).
    """
    request.scope["atlassian_unsupported_browser"] = True
    return atlassian.unsupported_browser_redirect(request)


@_middleware(
    lambda scope: (
        scope["method"] != "OPTIONS"
        and errors.atlassian.owns(_url_path(scope))
        and errors.atlassian.jira_gateway_path(
            (scope.get("raw_path") or scope["path"].encode()).decode("latin-1"),
            "HEAD" if getattr(Request(scope).state, "answering_head", False) else scope["method"],
        )
        and auth.atlassian_bearer_unreadable(Request(scope))
    )
)
async def refuse_a_bearer_jira_cannot_read(request: Request, call_next):
    """Refuse a Jira read whose bearer the real gateway would not read, before the route runs.

    Unlike the Basic pair, which Jira serves anonymously, an unreadable bearer is refused — and
    refused ahead of every route, behind only the front door
    (:func:`answer_at_the_atlassian_front_door`), so `serverInfo` and `field` answer it too even
    though neither needs a credential. That is why this short-circuits rather than living in
    ``atlassian._jira_caller``. Confluence is not here: it answers its own 403 for any credential
    that fails, which ``atlassian._confluence_caller`` already gives. Measured on two Jira Cloud
    sites on 2026-09-04.

    The body is spelled the way real spells it, a space after the colon (fifteen of them on
    2026-09-30), or is the XML for the `Accept` values ``errors.atlassian.connect_token_answer``
    names, and this runs inside :func:`answer_head_as_the_get_without_its_body`: a `HEAD` is read as
    the `HEAD` it was sent as, and a refused one carries no `content-length`, as real's did on
    `serverInfo` and on `nopesuchroute` the same day. An `OPTIONS` is not refused here: real answers
    one with an unreadable bearer as it answers one with none
    (``backlot.routers.atlassian._options_answer``), and did on `/`, `/foo`, `/browse/` and
    `/browse/x` (Jira Cloud, 2026-11-19). The path under the mount is read as sent, since the slash
    rewrite runs inside this one, and the request is refused when
    ``errors.atlassian.jira_gateway_path`` puts it on Jira's side of the site, `/rest` itself
    included: `//rest/api/3/serverInfo`, `///rest/api/3/serverInfo`, `/rest`, `//rest` and `///rest`
    were refused as `/rest/api/3/serverInfo` was (Jira Cloud, 2026-11-17).
    """
    media_type, body = errors.atlassian.connect_token_answer(request.headers.get("accept"))
    return Response(body, status_code=403, media_type=media_type)


@_middleware(
    lambda scope: scope["method"] == "HEAD" and errors.google.refuses_head(_url_path(scope))
)
async def refuse_a_head_on_the_google_editor_hosts(request: Request, call_next):
    """Refuse a `HEAD` on Docs, Sheets or Slides the way their host does, before anything else
    reads the request: ``errors.google.head_refusal``, where the measurement is.

    Inside the `HEAD` middleware below, whose tuple leaves these prefixes out, so the method is
    still `HEAD` when it gets here.
    """
    return errors.google.head_refusal()


def _a_google_operation(scope: Scope) -> bool:
    """Whether real reads this request on a Google family's path as an operation: a method and path
    a route here serves or Google publishes (``google.is_an_unserved_operation``), the path's
    trailing slashes dropped (:func:`route_a_google_path_the_way_google_does`), or a path below
    Drive's batch endpoint (:func:`route_a_drive_batch_subpath_as_the_endpoint`)."""
    if _a_drive_batch_subpath(scope):
        return True
    path = scope["path"]
    raw = scope.get("raw_path") or path.encode()
    slashes = len(raw) - len(raw.rstrip(b"/"))
    trimmed = {**scope, "path": path[: len(path) - slashes]}
    return _google_route_match(trimmed) is Match.FULL or google.is_an_unserved_operation(
        Request(scope)
    )


def _front_end_error(scope: Scope, exc: errors.google.GoogleError) -> Response:
    """``exc`` in its family's envelope, as the script that calls it where
    ``errors.google.jsonp_callback`` names a callback, whatever the name: real wrapped its 415 under
    `callback=a-b` on 2026-10-30 (UTC), a name ``errors.google.validate_system_parameters`` refuses
    on a route."""
    request = Request(scope)
    body = errors.google.http_body(request.url.path, exc, request.query_params)
    callback = errors.google.jsonp_callback(request)
    return errors.google.respond(body, callback=callback, status_code=exc.status_code)


class _ReadAGoogleBodyUnderItsCoding:
    """Read the body of a request on a Google family's path under its `Content-Encoding`, as real's
    front end does ahead of the route, the credential and the system parameters, where real reads
    the request as an operation (:func:`_a_google_operation`): a coding it does not read
    (``google.refuses_coding``) is ``errors.google.unsupported_coding``'s 415, and a body under
    `gzip` goes on as ``google.inflated`` reads it, or is ``errors.google.payload_too_large``'s 400.
    On Docs, Sheets and Slides such a coding on any other request is a 415 on `text/html` with no
    body.

    An ASGI layer rather than one of :func:`_middleware`'s, because the body it hands on is not the
    one that arrived. Registered inside :func:`answer_head_as_the_get_without_its_body`, so a `HEAD`
    on Drive and Gmail reaches it as the GET, and outside
    :func:`refuse_a_head_on_the_google_editor_hosts`, and inside
    :func:`answer_a_google_read_sent_as_a_post`, whose read of a form body under its coding
    (``request.state.form_read``) is the one this hands on, so the body is decompressed once.
    Measured with `br` on 2026-10-30 (UTC): real answered the 415 ahead of the credential,
    `$.xgafv=3` and `alt=zzz`. The editor hosts answered the one with no body to a `HEAD` on a
    routed path, and to `GET`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` and `HEAD` on
    `/v4/nosuch` on Sheets, `GET` on `/v1/nosuch` on Docs and Slides, and `PUT`, `DELETE` and `POST`
    on a spreadsheet, where with no coding each was the host's 400 page; Drive's and Gmail's host
    answered a path it does not route with its 404 page whatever the coding.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or errors.google.family(scope["path"]) is None:
            await self.app(scope, receive, send)
            return
        codings = Headers(scope=scope).getlist("content-encoding")
        if not codings:
            await self.app(scope, receive, send)
            return
        operation = _a_google_operation(scope)
        editor = errors.google.family(scope["path"]) == errors.google.EDITOR
        if google.refuses_coding(codings) and (operation or editor):
            if operation:
                answer = _front_end_error(scope, errors.google.unsupported_coding())
            else:
                answer = Response(status_code=415, headers={"Content-Type": "text/html"})
            await answer(scope, receive, send)
            return
        if not operation:
            await self.app(scope, receive, send)
            return
        state = Request(scope).state
        if hasattr(state, "form_read"):
            read = state.form_read
        else:
            chunks = []
            more = True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    return
                chunks.append(message.get("body", b""))
                more = message.get("more_body", False)
            read = google.inflated(b"".join(chunks), codings)
        if read is None:
            await _front_end_error(scope, errors.google.payload_too_large())(scope, receive, send)
            return
        handed = False

        async def receive_read() -> Message:
            nonlocal handed
            if handed:
                return await receive()
            handed = True
            return {"type": "http.request", "body": read, "more_body": False}

        await self.app(scope, receive_read, send)


app.add_middleware(_ReadAGoogleBodyUnderItsCoding)


class _NameGooglesFrontEnd:
    """Put `Server: ESF` and the three headers that come with it on an answer of a Google
    operation, and the three on the front end's 404 that names `Server: ESF` already
    (``google.front_end_not_found``). An answer that names another `Server`, the uploads', the page
    with no `Server` and a batch's parts (which ``backlot.routers.google._batch_sub_response``
    rebuilds) have none of them, and neither has the editor hosts' `HEAD` refusal, which real sent
    with `Server: ESF` and all but `X-Frame-Options` on Docs on 2026-12-24 (UTC).

    Measured on www.googleapis.com, 2026-11-28 (UTC): all 77 answers with `Server: ESF`, 401s,
    403s, 400s, 415s, JSONP 200s and 404 pages on Drive, Gmail and the batch endpoint, carried the
    three. On 2026-12-15 so did the 200s of Drive's, Docs', Sheets' and Gmail's reads and of a
    Drive and a Gmail batch, and the anonymous refusals of Docs, Slides, Gmail and Sheets. On
    2026-12-24, with no credential, so did Drive's `about/`, `about//` and `files/`, Gmail's
    `profile/` and Docs' `documents/x/`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not (
            errors.google.owns(scope["path"]) or scope["path"].startswith("/batch")
        ):
            await self.app(scope, receive, send)
            return

        # Asked before the app runs, which takes the trailing slashes off the scope's path
        # (`route_a_google_path_the_way_google_does`).
        operation = _a_google_operation(scope) and not _a_refused_head(scope)

        async def send_named(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                server = next((value for name, value in headers if name == b"server"), None)
                if server is None and operation:
                    headers.append((b"server", b"ESF"))
                    server = b"ESF"
                if server == b"ESF":
                    headers += [
                        (b"x-xss-protection", b"0"),
                        (b"x-frame-options", b"SAMEORIGIN"),
                        (b"x-content-type-options", b"nosniff"),
                    ]
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_named)


def _a_refused_head(scope: Scope) -> bool:
    return scope["method"] == "HEAD" and errors.google.refuses_head(_url_path(scope))


app.add_middleware(_NameGooglesFrontEnd)


# The path prefixes whose `HEAD` is the GET with the body left off. GitHub, Atlassian, Notion,
# Drive and Gmail because each is measured to be, and a vendor is added here once its own is rather
# than by a rewrite that assumes they share GitHub's: both Atlassian products answered a `HEAD` with
# the `GET`'s status and `content-type` and nothing in the body, on every route served here and on
# an unknown issue's and an unknown space's 404, measured 2026-09-22 and on Confluence's
# `child/attachment` 2026-10-10, and api.notion.com answered `HEAD /v1/users/me` the credential's
# 401 and `HEAD /v1/nonexistent_thing/xyz` the URL's 400 on 2026-09-22, each with the
# `content-length` and `content-type` of the GET body beside it (178 and 145 bytes). Drive and
# Gmail answered each route served here that way on 2026-10-11, refusals included
# (``errors.google.head_content_length`` lists them), and so did Drive v2's `about` and
# `/drive/v2/nope` on 2026-11-28 (UTC), with no credential; the other three Google hosts refuse the
# method (``errors.google.refuses_head``, asked by the middleware above). What the vendors do NOT
# share is the length — see ``errors.head_content_length``, asked below. `/health` and `/_meta` are
# Backlot's own routes, with no vendor to measure against: a `HEAD /health` is the shape a liveness
# probe takes, and with `/health` left out of this tuple it is the 405 with `allow: GET` a GitHub
# route gets with `/github` left out.
_HEAD_IS_THE_GET_WITHOUT_ITS_BODY = (
    "/github",
    "/atlassian",
    "/notion",
    "/drive/v3",
    "/drive/v2",
    "/gmail/v1",
    "/hubspot",
    "/health",
    "/_meta",
)


def _spring_failure(scope: Scope):
    """Which of ``atlassian.spring_sort_failure`` and ``atlassian.spring_write_failure``
    :func:`answer_an_atlassian_write_that_fails` hands this request's answer to, or ``None``
    where it hands the answer on as it is."""
    path = _url_path(scope)
    if not errors.atlassian.owns(path):
        return None
    # the product the gateway routes to, which reads each run of slashes as one
    # (``errors.atlassian.front_door``): under an `Accept` Spring cannot sort and under one it
    # cannot write its answer under, `GET` and `OPTIONS` on `//wiki/rest/api/space` and
    # `GET //wiki/rest/api/content` drew what each draws with one slash (Confluence Cloud,
    # 2026-10-25)
    product = re.sub("/{2,}", "/", path)
    reader = "spring" if errors.atlassian.is_confluence(product) else "jira"
    accept = Headers(scope=scope).get("accept")
    if errors.atlassian.spring_cannot_sort(accept, reader=reader):
        return atlassian.spring_sort_failure
    if errors.atlassian.quality_spring_cannot_copy(accept, reader=reader):
        return atlassian.spring_write_failure
    return None


@_middleware(lambda scope: errors.atlassian.is_confluence(re.sub("/{2,}", "/", _url_path(scope))))
async def escape_past_the_bmp_in_a_confluence_answer(request: Request, call_next):
    """Write each character past U+FFFF in a Confluence 2xx JSON answer as its two surrogate
    escapes, as real writes every one (``errors.atlassian.escape_past_bmp``).

    Middleware because each Confluence route but the search builds its 200 with ``JSONResponse``,
    which writes such a character as its UTF-8 bytes. Registered before the `HEAD` rewrite below,
    so a `HEAD` carries the `content-length` of the GET's escaped body, as real's `HEAD` beside each
    such 200 did. The path is read with each run of slashes as one, as the gateway routes it, since
    the slash rewrite runs inside this one: `//wiki/rest/api/content/{id}` and
    `///wiki/rest/api/content/{id}` answered the page with the escapes (Confluence Cloud,
    2026-10-31).
    """
    response = await call_next(request)
    media_type = response.headers.get("content-type") or ""
    if not (200 <= response.status_code < 300 and media_type.startswith("application/json")):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    written = errors.atlassian.escape_past_bmp(body.decode()).encode()
    escaped = Response(written, status_code=response.status_code)
    escaped.raw_headers = [
        (name, value) for name, value in response.raw_headers if name != b"content-length"
    ] + [(b"content-length", str(len(written)).encode())]
    return escaped


@_middleware(lambda scope: _spring_failure(scope) is not None)
async def answer_an_atlassian_write_that_fails(request: Request, call_next):
    """Answer as real does where a Spring service could not sort `Accept`'s members
    (``errors.atlassian.spring_cannot_sort``) or could not write its answer under it
    (``errors.atlassian.quality_spring_cannot_copy``); what each answer becomes is
    ``backlot.routers.atlassian.spring_sort_failure``'s and ``spring_write_failure``'s.

    Middleware because what Spring would have answered decides what replaces it: this reads the
    answer the route or the refusal gave and replaces it. Registered before the `HEAD` rewrite
    below, so it reads a `HEAD`'s answer as its GET's, and the front door and the headers are put on
    what it gives as on any answer. A 500 it answers carries `answered_5xx` on the request's state,
    which the telemetry middleware reads: the vendor's answer to a wrong request.
    """
    answer = _spring_failure(request.scope)
    response = await call_next(request)
    body = b"".join([chunk async for chunk in response.body_iterator])
    failed = answer(request, response.status_code, response.headers, body)
    if failed is None:
        failed = Response(body, status_code=response.status_code)
        failed.raw_headers = response.raw_headers
    elif failed.status_code == 500:
        request.state.answered_5xx = True
    return failed


@_middleware(
    lambda scope: (
        scope["method"] == "HEAD"
        and _at_or_under(_url_path(scope), _HEAD_IS_THE_GET_WITHOUT_ITS_BODY)
    )
)
async def answer_head_as_the_get_without_its_body(request: Request, call_next):
    """Answer a `HEAD` as the `GET` with the body left off, which is how real GitHub, both Atlassian
    products, Notion, Drive, Gmail and HubSpot answer one — but for a `HEAD` on one of GitHub's
    `/agents/automations`, `/agents/repos` or `/agents/tasks` operations, which real's agents
    backend refuses with a 405 (:func:`errors.github.head_method_not_allowed`).

    FastAPI's ``APIRoute`` does not add `HEAD` to a GET route the way Starlette's ``Route`` does, so
    without this a `HEAD` on a route that serves the GET is a 405, whatever the GET answers. Real
    GitHub answers the GET's own status and headers with nothing in the body: `content-length` of
    the body the GET would have carried and `Link` where the GET has one, on the 200s, the 404 for a
    repository that does not exist, the 401 for no credential, the 422 for a blank search `q` and
    code search's text/plain 400 alike (measured against api.github.com on 2026-09-07 with
    `curl -I`, each `HEAD` beside its `GET` the same minute). An existence check,
    `requests.head(url)` or `curl -I`, is what a client sends a `HEAD` for, and a 405 for both the
    repository that exists and the one that does not cannot tell them apart.

    A middleware rather than `HEAD` in each route's ``methods``: FastAPI writes a `head` operation
    into `/openapi.json` for every method a route declares, where real's own description declares no
    `head` operation at all, so declaring it would hand `backlot diff --source github` operations
    real lacks and the MCP slice tools that answer nothing a GET does not. The method is rewritten
    on the scope before routing, so the GET runs in full: the router's dependencies, the handler and
    every middleware defined above this one — the version echo, the rate-limit count, the slash and
    id-path rewrites and the Connect-token refusal among them — see a GET and land on the answer by
    construction, and the charset middleware outside it rewrites the copied `content-type` as it
    does the GET's. The body is read to the end to be measured rather than sent, because the
    `content-length` a client reads a `HEAD` for is the GET body's length and computing the body is
    the only way to have that number; a `HEAD` costs what its GET costs, here as on real.

    What the vendors do NOT share is the `content-length`: HubSpot declares the length of the
    body the `GET` would have carried (its `HEAD` on `search` declared the 229 of its `GET`'s 405
    page, measured 2026-10-19), and Atlassian's, GitHub's, Google's and Notion's answers split, so
    that header is asked for rather than assumed, through ``errors.head_content_length``. The
    request is marked ``answering_head`` on its state for ``errors.google.jsonp_callback`` and
    ``routers.github._validate_api_version``, which read it.

    The method goes back to `HEAD` on the scope once the GET has answered, because the server frames
    the response by it: uvicorn's httptools protocol reads ``scope["method"]`` when it writes the
    body, sends nothing for a `HEAD`, and for a `GET` holds the body to the declared
    `content-length`, so with the scope left saying `GET` the empty body this middleware sends was
    `RuntimeError: Response content shorter than Content-Length` in the server log and a reset
    connection for the client's next request (measured over uvicorn on a one-record corpus: a
    `requests.Session` that sent a `HEAD` had its following `GET /health` fail with
    `ConnectionResetError`; with the method restored that request is a 200 and the log is clean).
    """
    request.scope["method"] = "GET"
    request.state.answering_head = True
    response = await call_next(request)
    request.scope["method"] = "HEAD"
    refusal = errors.head_method_not_allowed(request, response)
    if refusal is not None:
        return refusal
    length = 0
    async for chunk in response.body_iterator:
        length += len(chunk)
    head = Response(status_code=response.status_code, headers=response.headers)
    declares = errors.head_content_length(request, response.status_code)
    if declares is False:
        del head.headers["content-length"]
    else:
        head.headers["content-length"] = str(length)
    return head


@_middleware(
    lambda scope: (
        _url_path(scope).startswith(f"{errors.atlassian.PREFIX}/")
        and auth.basic_names_a_user(Request(scope))
    )
)
async def report_failed_jira_login(request: Request, call_next):
    """Say that a Jira read presented a credential Backlot could not resolve, as real Jira does.

    Jira serves those reads anonymously rather than refusing them (see
    ``backlot.routers.atlassian._jira_caller``) and reports the failure only in this header, on
    every answer it gives — the 200s included, which is why this is middleware rather than
    something a refusal path could carry. The header is keyed on the username alone, and
    Confluence sends it on nothing. Measured against ecosystem.atlassian.net and
    a site with no public project on 2026-09-04.
    """
    response = await call_next(request)
    # the path once the slash rewrite inside this has run, anywhere but Confluence's: real sent the
    # header at `/rest`, `//rest` and `///rest` as at `/rest/nope` (2026-11-17), and on the site's
    # web pages and at `/wikix` (2026-11-19), Jira Cloud both days
    if not errors.atlassian.is_confluence(request.url.path):
        if auth.atlassian_caller(request).is_anonymous:
            response.headers["X-Seraph-LoginReason"] = "AUTHENTICATED_FAILED"
    return response


def _atlassian_front_door(scope: Scope):
    """The page :func:`answer_at_the_atlassian_front_door` answers this request with, or ``None``
    for a request it hands on."""
    path = _url_path(scope)
    if not errors.atlassian.owns(path):
        return None
    # the decoded path stands in for a missing `raw_path`: the pages echo no path verbatim (the
    # CloudFront id is a hash of it, the rest are static)
    raw_path = scope.get("raw_path") or path.encode()
    return errors.atlassian.front_door(
        scope["method"],
        raw_path.decode("latin-1"),
        scope.get("query_string", b"").decode("latin-1"),
        Headers(scope=scope).get("accept"),
    )


@_middleware(lambda scope: _atlassian_front_door(scope) is not None)
async def answer_at_the_atlassian_front_door(request: Request, call_next):
    """Answer an `/atlassian` request the way a layer in front of Jira and Confluence does, where
    one answers it: the CDN, its firewall, the gateway and Confluence's Tomcat, each with its own
    page (which, and in what order, is ``errors.atlassian.front_door``).

    Registered after the slash rewrite, the Connect-token refusal, the `HEAD` rewrite and the
    Seraph header, so it runs ahead of each of them: a `HEAD` arrives here as a `HEAD` (real
    declares each page's length on one and sends no body), and none of the other three runs for a
    request this refuses, as none of them runs on real. Whose headers the answer carries
    (``errors.atlassian.FrontDoor``) is left on the scope for
    ``backlot.routers.atlassian.vendor_headers``.
    """
    answer = _atlassian_front_door(request.scope)
    request.scope["atlassian_front_door"] = answer.layer
    body = answer.body.encode()
    headers = {"Content-Type": answer.media_type, **answer.headers}
    if request.method == "HEAD":
        headers["Content-Length"] = str(len(body))
        body = b""
    return Response(body, status_code=answer.status, headers=headers)


@_middleware(lambda scope: errors.atlassian.owns(_url_path(scope)))
async def report_atlassian_headers(request: Request, call_next):
    """Put on every `/atlassian` answer the headers real sends beside the body: which ones, on
    which answers, and what each is measured from is ``backlot.routers.atlassian.vendor_headers``.

    Middleware for the reason GitHub's rate-limit headers are: they ride on answers no route
    handler builds — the exception handlers' refusals, the Connect-token 403 above, the catch-all's
    404 — and a client logging an id for a failed call needs the failed calls to carry one.

    Deliberately not served: `set-cookie`, which real sends as an XSRF token on an ANONYMOUS Jira
    200 alone (measured 2026-09-22; none of the authenticated answers carried one) and which would
    change what a browser-shaped client does next; `atl-confluence-via`, whose value names the
    Atlassian host that served the request and which Backlot has nothing to derive from;
    `strict-transport-security`, which real's CDN sends on every answer and which pins a host to
    HTTPS in a browser that reads it, so it has no place on a server reached over plain HTTP; and
    `vary`, which names the negotiation real's edge does on `Accept-Encoding` and this server does
    not do.
    """
    response = await call_next(request)
    response = errors.atlassian.confluence_edge_error(request, response)
    for name, value in atlassian.vendor_headers(request, response.status_code).items():
        response.headers[name] = value
    return response


def _some_slack_route_matches(scope: Scope) -> bool:
    """Whether a Slack route matches this scope's path, whatever the method. Asked of
    ``backlot.routers.slack.router``, which holds the Slack routes and nothing else."""
    return any(route.matches(scope)[0] is not Match.NONE for route in slack.router.routes)


@_middleware(
    lambda scope: (
        scope["method"] in slack.UNSERVED_METHODS
        and scope["path"].startswith("/slack/api/")
        and (scope["method"] == "OPTIONS" or not _some_slack_route_matches(scope))
    )
)
async def answer_an_unserved_slack_method(request: Request, call_next):
    """A request to a `/slack/api/` path no Slack route matches, by one of
    ``slack.UNSERVED_METHODS``, and an `OPTIONS` on one a route does, is answered as real answers it
    (``slack.unserved_answer``). Registered before ``parse_slack_form``, which makes it the inner of
    the two: a query or a body real refuses is refused first, as real refuses it, and a token sent
    in the body is read here."""
    answer = slack.unserved_answer(request)
    if answer is not None:
        return answer
    return await call_next(request)


@_middleware(
    lambda scope: (
        scope["method"] in slack.UNSERVED_METHODS and slack.method_name(scope["path"]) is not None
    )
)
async def parse_slack_form(request: Request, call_next):
    """Read the query string of a Slack request by any of ``slack.UNSERVED_METHODS``, and its body
    but on a `GET`, to a path ``slack.method_name`` reads as a method's name, served here or not,
    before the method runs, as real does (``slack.registered_query``, ``slack.read_body``): answer
    one real refuses with its error, or stash the arguments the body carries for the router's param
    lookup and the token's (``slack._param``, ``auth.slack_token``).

    A name real does not take in the query is refused ahead of any refusal of the body, a name it
    does not take in the body ahead of an array in the query, and that array ahead of the body's
    other refusals. Measured against slack.com/api on 2026-12-09 on `api.test`, `auth.test`,
    `conversations.list` and a method no route here serves: a query name real does not take was
    refused under no token, a bogus one, a bogus `token` query parameter and a user token that
    resolves, and ahead of an unreadable `limit`; an array was refused under a bogus token and the
    user token.

    A `PUT`, `PATCH` or `DELETE` then runs the method as a `POST` does (slack.com/api, 2026-10-20).
    The routes declare `GET` and `POST` alone, so the scope says `POST` while the method runs and
    the verb sent again after it, for the layers outside this one."""
    method = slack.method_name(request.scope["path"])
    _, error = slack.registered_query(request)
    if request.method != "GET" and error != "invalid_arg_name":
        content_type = slack.post_content_type(request)
        args, body_error = slack.read_body(
            request.method,
            content_type,
            await request.body(),
            method,
            bool(request.scope.get("query_string")),
        )
        no_credential = method == "api.test" and not slack._credential_sent(request)
        if no_credential and content_type.split(";", 1)[0] == "application/json":
            # With no credential `api.test` reads no member of a JSON body and refuses none.
            args = slack.JsonArgs()
            if body_error in slack.JSON_REFUSALS:
                body_error = None
        elif error is None and body_error in slack.JSON_REFUSALS:
            # Real reads the credential ahead of these two refusals and answers its error, and an
            # array in the query string ahead of the credential: `?a[]=1` beside `{` is
            # `invalid_array_arg` under a bogus token and none (slack.com/api, 2026-12-12).
            _, credential_error = slack._caller_or_error(request)
            if credential_error is not None:
                return credential_error
        if error is None or body_error == "invalid_arg_name":
            error = body_error
        request.state._form = args
    if error is not None:
        request.state.slack_arguments_refused = True
        return JSONResponse({"ok": False, "error": error})
    sent = request.method
    if sent in ("PUT", "PATCH", "DELETE"):
        request.scope["method"] = "POST"
    response = await call_next(request)
    request.scope["method"] = sent
    return response


@_middleware(lambda scope: _url_path(scope).startswith("/slack/") and scope["method"] == "POST")
async def warn_slack_post_charset(request: Request, call_next):
    """Add the charset warning ``slack.post_charset_warning`` decides to a Slack POST's answer.

    Middleware because the answers it goes on are built all over the router, the refusals of
    ``slack._caller_or_error`` and ``slack._missing_argument`` among them. ``slack.attach_warning``
    places the two keys before ``render_slack_callback_and_pretty`` escapes the whole answer.
    A query or a body ``parse_slack_form`` refuses is answered with no warning, as real answers it.
    """
    warning = slack.post_charset_warning(
        slack.post_content_type(request), bool(await request.body())
    )
    response = await call_next(request)
    refused = getattr(request.state, "slack_arguments_refused", False)
    if warning is None or response.status_code != 200 or refused:
        return response

    body = b"".join([chunk async for chunk in response.body_iterator])
    headers = {k: v for k, v in response.headers.items() if k != "content-length"}
    return JSONResponse(
        slack.attach_warning(json.loads(body), warning),
        status_code=response.status_code,
        headers=headers,
    )


def _registered_last(pairs, name: str) -> str | None:
    """The value of the last of `pairs` whose name real registers as `name`, or None. A name is
    read by ``slack._registered_name``: ` callback`, a space ahead of it, is `callback`, and
    `callback[]` is no `callback`."""
    found = None
    for raw_name, raw_value in pairs:
        if raw_value is not None and slack._registered_name(raw_name) == (name, False):
            try:
                found = raw_value.decode("utf-8")
            except UnicodeDecodeError:
                found = slack.Undecodable(raw_value)
    return found


def _slack_shaping_param(request: Request, sent: bytes, name: str) -> str | None:
    """The `callback` or `pretty` that shapes a Slack answer: the body's where it sends one, else
    the query string's, whether or not real refuses either. A multipart or form body is read as
    ``slack.read_post_body`` reads one, on a method but `GET`, and a JSON object under
    `application/json` on a `POST` alone.

    On 2026-12-11 real answered each row of ``tests/test_slack.py::_SLACK_BODY_BEFORE_QUERY`` as
    that table gives it. On 2026-12-10 a `text/plain` body `callback=f&pretty=1&foo=bar` and a
    `GET`'s form body sending the same were read as no body: neither shaped the answer or put `foo`
    in `args`."""
    if request.method != "GET" and sent:
        content_type = slack.post_content_type(request)
        pairs = slack._multipart_parts(content_type, sent)
        if pairs is None and content_type.lower().startswith(slack._FORM):
            pairs = slack._form_pairs(sent)
        if pairs is not None:
            found = _registered_last(pairs, name)
        elif request.method == "POST" and content_type.split(";", 1)[0] == "application/json":
            found = slack.json_members(sent, raw_text=True).get(name)
        else:
            found = None
        if found is not None:
            return found
    return _registered_last(slack._query_pairs(request.scope.get("query_string", b"")), name)


#: The `callback` names slack.com/api wraps an answer in, as
#: :func:`render_slack_callback_and_pretty` records.
_SLACK_CALLBACK_NAME = re.compile(r"[A-Za-z0-9._-]+")


@_middleware(
    lambda scope: (
        _url_path(scope).startswith("/slack/api/") and scope["method"] in slack.UNSERVED_METHODS
    )
)
async def render_slack_callback_and_pretty(request: Request, call_next):
    """Escape each Slack JSON answer, indenting it for `pretty` and wrapping it for `callback`.

    On 2026-10-10 slack.com/api answered all twelve methods measured, `not_authed`, `invalid_auth`
    and `unknown_method` under `application/json; charset=utf-8`. Apply that type and
    ``slack.escape_json`` together, after any POST warning and before the callback's own slashes.

    Measured against slack.com/api on 2026-10-20: `callback=f` answered `/* */ f(<JSON>);` under
    `application/json; charset=utf-8` on `auth.test`'s `not_authed`, `api.test`,
    `conversations.list`'s `invalid_arguments`, `emoji.list` and a name no method has
    (`unknown_method`), and an empty `callback` answered plain. A `pretty` that is present,
    non-empty and not `0` (`1`, `2`, `true`, `false`, `x` and `yes` among them) answers the JSON
    at four-space indent with a trailing newline, which comes after the `;` when both are sent. A
    `callback` UTF-8 cannot encode, a lone surrogate a JSON body carries, leaves the answer plain
    and unindented. On 2026-12-10 `api.test` shaped its `invalid_array_arg` and `invalid_arg_name`
    the same way, answered `?callback=f` by `PUT`, `PATCH` and `DELETE` as by `GET`, and
    `PUT nonexistent.method?callback=f&pretty=1` answered the wrap around the indented
    `unknown_method`. On 2026-12-11 `api.test?callback=%FF` answered unwrapped, and
    `?callback=%FF&pretty=1` and `?pretty=%FF` indented: a `callback` whose bytes are not UTF-8
    wraps nothing, and such a `pretty` indents. On 2026-12-13 `api.test` wrapped each `callback`
    made of ASCII letters, digits, `.`, `_` and `-` (`a`, `A9`, `1a`, `_a`, `a-b`, `a.b`, `.a`,
    `a.`, `a..b`, `a.b.c.d` among them) and answered as with no `callback` one holding any other
    character: each of the other 29 ASCII punctuation characters, a space, a tab and `é` between
    `a` and `b`, `$a` and `a[0]`; `?callback=a/b&pretty=1` answered the indented JSON unwrapped
    (:data:`_SLACK_CALLBACK_NAME`). `<script>` is one of those. On 2026-12-14
    `api.test?callback=q.r` answered a form or JSON body's `callback=a/b` unwrapped and wrapped a
    JSON body's `f.g` in `f.g`: a body's `callback` is held to the same names, and the query's
    wraps nothing when the body sends one outside them.

    Only a JSON 200 is shaped. The router's 405 and the 404 pages keep their own types and
    bodies. Registered outside :func:`parse_slack_form` and :func:`warn_slack_post_charset` so
    their refusals and warnings get the same rendering as a method's answer.
    """
    sent = await request.body() if request.method != "GET" else b""
    response = await call_next(request)
    if response.status_code != 200 or response.headers.get("content-type") != "application/json":
        return response
    callback = _slack_shaping_param(request, sent, "callback")
    pretty = _slack_shaping_param(request, sent, "pretty")
    wrap = callback if callback and not isinstance(callback, slack.Undecodable) else None
    indent = pretty is not None and pretty != "" and pretty != "0"
    try:
        wrap_bytes = wrap.encode("utf-8") if wrap is not None else None
    except UnicodeEncodeError:
        wrap_bytes = None
        indent = False
    if wrap_bytes is not None and _SLACK_CALLBACK_NAME.fullmatch(wrap) is None:
        wrap_bytes = None
    body = b"".join([chunk async for chunk in response.body_iterator])
    if indent:
        body = json.dumps(json.loads(body), ensure_ascii=False, indent=4).encode("utf-8")
    body = slack.escape_json(body)
    if wrap_bytes is not None:
        body = b"/* */ " + wrap_bytes + b"(" + body + b");"
    if indent:
        body += b"\n"
    rendered = _rebuilt(response, body)
    rendered.headers["content-type"] = "application/json; charset=utf-8"
    rendered.headers["content-length"] = str(len(body))
    return rendered


#: The headers Cloudflare puts beside the `Content-Type` of its answers to a `CONNECT`, a `PURGE`
#: and a cut escape in front of Linear and Fireflies.
_CLOUDFLARE_PRIVATE = {
    "cache-control": "private, max-age=0, no-store, no-cache, must-revalidate, "
    "post-check=0, pre-check=0",
    "expires": "Thu, 01 Jan 1970 00:00:01 GMT",
    "referrer-policy": "same-origin",
    "x-frame-options": "SAMEORIGIN",
}

#: Cloudflare's answer to each method it refuses in front of Linear and Fireflies, as
#: api.linear.app and api.fireflies.ai answered each on `/graphql`, `/graphql/`, `/nosuch` and `/`
#: on 2026-10-25 (UTC): a page with CRLF line ends, or a line of text, and the headers it puts on
#: it. Both closed the connection after the `TRACE` answer and answered a second request on it after
#: the other two (`/graphql`, 2026-10-26).
_CLOUDFLARE_METHOD = {
    "TRACE": (
        405,
        b"<html>\r\n<head><title>405 Not Allowed</title></head>\r\n<body>\r\n"
        b"<center><h1>405 Not Allowed</h1></center>\r\n<hr><center>cloudflare</center>\r\n"
        b"</body>\r\n</html>\r\n",
        {"content-type": "text/html", "connection": "close"},
    ),
    "CONNECT": (
        400,
        b"error code: 1045\n",
        {"content-type": "text/plain; charset=UTF-8", **_CLOUDFLARE_PRIVATE},
    ),
    "PURGE": (
        400,
        request_target.CLOUDFLARE_PAGE,
        {"content-type": "text/html; charset=UTF-8", **_CLOUDFLARE_PRIVATE},
    ),
}


def _sent(scope: Scope) -> tuple[bytes, bool]:
    """The vendor's path as sent, and whether it ends the target
    (``request_target.path_ends_the_target``)."""
    return sent_path(scope).encode("latin-1"), request_target.path_ends_the_target(scope)


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/fireflies",))
        and fireflies.printable_refusal(Request(scope)) is not None
    )
)
async def refuse_a_printable_character_on_fireflies(request: Request, call_next):
    """Answer a `/fireflies` request whose target holds a printable character Fireflies refuses
    with ``fireflies.printable_refusal``'s empty 400. Registered before
    :func:`refuse_a_cut_escape_on_linear_and_fireflies`, the first of the middlewares that give
    Cloudflare's answers on Fireflies, which makes it inside each of them: on 2026-11-13 (UTC)
    api.fireflies.ai answered a `<` in the path with Cloudflare's answer by `TRACE`, `CONNECT` and
    `PURGE`, beside `Authorization` or `If-None-Match` sent twice, a raw byte or a `Host` of `[x]`,
    in a path that a `%2` or a `%` ends, that holds a `%zz` or a `%00` or that climbs past the root,
    and behind a `\\` ahead of the path; a `<` in the query by `CONNECT` and `PURGE`, beside
    `Authorization` sent twice and in a path that climbs past the root; and a `>` in the query by
    `TRACE`."""
    return fireflies.printable_refusal(request)


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/linear", "/fireflies"))
        and request_target.cut_escape(*_sent(scope))
    )
)
async def refuse_a_cut_escape_on_linear_and_fireflies(request: Request, call_next):
    """Answer a `/linear` or `/fireflies` request whose path the end cuts short in a `%`
    (``request_target.cut_escape``) with Cloudflare's 400, ahead of the route and the credential
    and behind :func:`refuse_cloudflares_methods_on_linear_and_fireflies`. api.linear.app and
    api.fireflies.ai answered so `/a%2`, `/a%`, `/a%0`, `/a%F`, `/%`, `/nosucha%b`, `/a%2b%2`,
    `/graphql%2` and `/graphql/%2` by `POST`, and `/a%2` by `GET`, `HEAD`, `OPTIONS` and `DELETE`,
    on 2026-10-29 (UTC), and answered a second request on the connection after it. `TRACE`,
    `CONNECT` and `PURGE` at `/a%2` drew their own answer, and so did `Authorization` or
    `If-None-Match` sent twice. Linear's answer came in chunks and Fireflies' with a length."""
    page = request_target.CLOUDFLARE_PAGE
    headers = {"content-type": "text/html; charset=UTF-8", **_CLOUDFLARE_PRIVATE}
    if _url_path(request.scope).startswith("/linear"):
        return StreamingResponse(iter([page]), status_code=400, headers=headers)
    return Response(page, status_code=400, headers=headers)


@_middleware(
    lambda scope: (
        scope["method"] in _CLOUDFLARE_METHOD
        and _at_or_under(_url_path(scope), ("/linear", "/fireflies"))
    )
)
async def refuse_cloudflares_methods_on_linear_and_fireflies(request: Request, call_next):
    """Answer a `/linear` or `/fireflies` request by one of :data:`_CLOUDFLARE_METHOD`'s methods
    with Cloudflare's answer, ahead of the route and the credential. Registered before
    :func:`refuse_a_repeated_header_on_notion_linear_fireflies_and_hubspot`, which answers first: a
    `TRACE`, `CONNECT` or `PURGE` carrying `Authorization` twice drew its 400 from both vendors on
    2026-10-25 (UTC), and one carrying `If-None-Match` or `If-Modified-Since` twice on
    2026-10-28. `nosniff` goes on Linear's `CONNECT` where ``backlot.routers.linear.slashes_alone``
    holds."""
    status, body, headers = _CLOUDFLARE_METHOD[request.method]
    response = Response(body, status_code=status, headers=headers)
    linear_root = request.scope["path"].startswith("/linear/") and linear.slashes_alone(
        request.scope
    )
    if request.method == "CONNECT" and linear_root:
        response.headers["x-content-type-options"] = "nosniff"
    return response


@_middleware(
    lambda scope: (scope.get("raw_path") or b"").startswith((b"/slack/api//", b"/slack/api/\\"))
)
async def merge_slashes_before_a_slack_method_name(request: Request, call_next):
    """Serve a `/slack/api/` path whose method name follows a run of `/`s and `\\`s as the method
    it names, because real does: measured against slack.com/api on 2026-10-20 and 2026-10-25,
    `api.test` (no token, a bogus one, a form `POST`) and `conversations.list` (no token, a bogus
    one, a user token by `GET` and `POST`) after `/api/` and a run of `/`, `//`, `\\`, `\\\\`, `\\/`
    or `/\\` answered as on their own spelling, and so did `emoji.list` and `nonexistent.method`
    after `/api//`.

    The run is read off the bytes sent (``scope["raw_path"]``), because a `/` or `\\` sent escaped
    is no part of it: real's front end refused `%2Fapi.test` and `%5Capi.test` with an empty 400
    on 2026-10-25, so the rewrite does not touch such a path.

    Registered after the other Slack middlewares, which makes it the outermost of them: the path
    is rewritten before the body is read, before an unserved name is answered and before any route
    is matched, so every served method gains the second spelling with its own credential, body and
    charset rules intact, rather than each layer learning the run for itself. Only a path whose
    name after the run ``slack.method_name`` reads as a method's is rewritten: a run anywhere else
    names no method (`/api/a//b.c` is real's 404 page, which the unserved layer answers), and a name
    it cannot read (`/api//a-b`) is left for that layer's page too."""
    raw = request.scope["raw_path"]
    name = raw.removeprefix(b"/slack/api/").lstrip(b"/\\")
    run = len(raw) - len(b"/slack/api/") - len(name)
    merged = "/slack/api/" + request.scope["path"].removeprefix("/slack/api/")[run:]
    if slack.method_name(merged) is not None:
        request.scope["path"] = merged
        request.scope["raw_path"] = b"/slack/api/" + name
    return await call_next(request)


@_middleware(slack.has_a_dot_segment)
async def resolve_dot_segments_before_a_slack_method_name(request: Request, call_next):
    """Serve a `/slack/api/` path with a `.` or `..` segment ahead of its last as the path it
    resolves to, because real does: measured against slack.com on 2026-12-30 (UTC) with no token,
    `api.test` by `GET` after `/api/./`, `/api/././`, `/api/%2e/`, `/api/x/../`, `/api//../`,
    `/api/../api/`, `/api/.\\`, `/api/x\\..\\`, `/./api/` and `/x/../api/`, and by `POST` after
    `/api/./`, `/api/.\\` and `/api/x/../`, answered as on its own spelling, and
    `/api/./nosuch.method` was `nosuch.method`'s `unknown_method`. A path that resolves to one
    outside `/api/` goes on as sent: real's answer to `/api/../api.test` is the 404 page
    ``slack.unserved_answer`` gives a path that names no method.

    Registered inside :func:`answer_a_slack_path_escape_or_redirect`, so a path with an escaped `/`
    or `\\` is refused and one that ends in a dot segment is redirected first, and outside
    :func:`merge_slashes_before_a_slack_method_name`, which merges the run `/api/.//` leaves."""
    resolved = slack.resolve_dot_segments(request.scope["path"])
    if resolved.startswith("/slack/api/"):
        request.scope["path"] = resolved
        request.scope["raw_path"] = resolved.encode()
    return await call_next(request)


@_middleware(slack.needs_path_escape_or_redirect)
async def answer_a_slack_path_escape_or_redirect(request: Request, call_next):
    """Give a request the answer ``slack.path_escape_or_redirect`` has for it, if it has one.
    Registered inside :func:`drop_what_slack_drops_off_the_end_of_a_path` and outside
    :func:`merge_slashes_before_a_slack_method_name`, so a trailing LF is gone before the slash is
    checked and a leading run of `/`s and `\\`s is still visible for the redirect's target."""
    answer = slack.path_escape_or_redirect(request)
    if answer is not None:
        return answer
    return await call_next(request)


@_middleware(lambda scope: slack.drops_an_end(scope["path"]))
async def drop_what_slack_drops_off_the_end_of_a_path(request: Request, call_next):
    """Read a `/slack/api/` path as real does without the run at its end it drops, or answer one
    holding an LF elsewhere as real does (``slack.drop_the_end``, which has the measurement).
    Registered after :func:`merge_slashes_before_a_slack_method_name`, which makes it the outer of
    the two, so that a run of `/`s before the name is merged once the end is gone."""
    answer = slack.drop_the_end(request.scope)
    if answer is not None:
        return answer
    return await call_next(request)


class _RefuseASlackBodyPastTheLimit:
    """Answer a body past ``slack.MAX_BODY_BYTES`` with ``slack.payload_too_large``'s 413, where
    real bounds it (``slack.bounds_the_body``), and hand any other on as it arrived. The bytes are
    counted as they come and the `Content-Length` is not read: sent the headers of a `POST` or a
    `PUT` of 2097153 bytes alone, real answered nothing in 5 seconds, and the 413 once the body came
    (slack.com/api, 2026-11-23).

    An ASGI layer rather than one of :func:`_middleware`'s, so that it stops reading once the body
    is past the limit. Registered outside the Slack middlewares above, so that none of them reads
    such a body first, and inside the one that answers a `HEAD` as its `GET`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not (
            scope["type"] == "http"
            and scope["method"] in slack.UNSERVED_METHODS
            and slack.bounds_the_body(scope)
        ):
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        length = 0
        more = True
        while more:
            message = await receive()
            messages.append(message)
            length += len(message.get("body", b""))
            if length > slack.MAX_BODY_BYTES:
                await slack.payload_too_large()(scope, receive, send)
                return
            more = message.get("more_body", False)

        async def receive_again() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, receive_again, send)


app.add_middleware(_RefuseASlackBodyPastTheLimit)


# A `HEAD` on Slack is the `GET` with its body left off, its `Content-Length` included: 163 on
# `auth.test` under a valid token (slack.com/api, 2026-10-20), and on 2026-12-28 the length of the
# `GET` on `api.test?callback=f&pretty=1` and the 1736 of the 404 page. Registered here, outside the
# Slack middlewares above, so that each of them reads a `GET`.
_middleware(lambda scope: scope["method"] == "HEAD" and _url_path(scope).startswith("/slack/api/"))(
    answer_head_as_the_get_without_its_body
)


@_middleware(lambda scope: scope["method"] == "TRACE" and scope["path"].startswith("/slack/api/"))
async def refuse_a_trace_on_slack(request: Request, call_next):
    """Answer a `TRACE` with the 405 page of the CDN in front of Slack, whatever the path names: 915
    bytes of `text/html` on `api.test`, `auth.test`, `nonexistent.method` and `nonexistent-xyz`
    (slack.com/api, 2026-12-28)."""
    raw_path = request.scope["raw_path"].decode("latin-1")
    page = errors.atlassian.cdn_page(405, "TRACE", raw_path)
    return Response(page, status_code=405, headers={"Content-Type": "text/html"})


def _notion_brotli(scope: Scope) -> bool:
    return (
        _at_or_under(_url_path(scope), ("/notion",))
        and scope["method"] not in _CLOUDFLARE_METHOD
        and any(
            coding.strip().lower() == b"br"
            for name, value in scope["headers"]
            if name.lower() == b"content-encoding"
            for coding in value.split(b",")
        )
    )


@_middleware(_notion_brotli)
async def refuse_notion_brotli_with_cloudflare(request: Request, call_next):
    """Answer a `/notion` request whose `Content-Encoding` names `br` among its codings, in any
    case, with Cloudflare's 403 block page naming `notion.com` (``hubspot.cloudflare_block``), ahead
    of the route, the body and the credential.

    On 2026-11-15 (UTC) api.notion.com blocked `br` on `POST /v1/search` with a token, without one
    and with a header of `identity` before it, on `/v1/search/`, `GET /v1/search`,
    `GET /v1/users/me`, a database's query, `POST /v1/nosuch` and `GET /`, and by `HEAD`, `OPTIONS`,
    `PATCH`, `DELETE` and `PUT`; on 2026-10-27 `br` drew it for a plain, Brotli-compressed or empty
    body, and `BR` and `gzip, br` for a plain one. `TRACE` and `PURGE` drew the answers they draw
    with no coding, which are left to what answers the method here. Registered inside
    :func:`refuse_a_repeated_header_on_notion_linear_fireflies_and_hubspot`, and so inside the front
    door's refusals of a target and a `Host`: on 2026-11-15 real answered `br` beside two
    `Authorization` headers with that 400, and beside a bracketed `Host`, a `\\` first in the path
    or `%zz`, `%00` or a control byte in it with its front door's 400."""
    seed = f"{request.method} {request.url.path}?{request.url.query}"
    return hubspot.cloudflare_block(request, host="notion.com", ray=synth.cloudflare_ray_id(seed))


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/hubspot",))
        and scope["method"] not in _CLOUDFLARE_METHOD
        and hubspot.blocks_a_header_value(scope["headers"])
    )
)
async def answer_a_header_value_cloudflare_blocks_on_hubspot(request: Request, call_next):
    """Answer a `/hubspot` request with a header value that is not UTF-8 with Cloudflare's 403
    block page (``hubspot.cloudflare_block``), ahead of the route, the `Accept` and the credential.

    Registered just inside :func:`refuse_a_repeated_header_on_notion_linear_fireflies_and_hubspot`:
    on 2026-10-30 (UTC) api.hubapi.com answered `a<80>b` beside two `Authorization` headers with
    that 400. Cloudflare's own answers to the methods of :data:`_CLOUDFLARE_METHOD` came ahead of
    the block as well, the same as with no such byte, and those are left to what answers the method
    here. Real kept the connection open after the block where the request asked to keep it."""
    return hubspot.cloudflare_block(request)


#: How long Cloudflare keeps reading a request body after it answers a repeated header with its
#: 400 page, and how long a pause in the writing it tolerates before it stops.
_CLOUDFLARE_BODY_READ_SECONDS = 30.0
_CLOUDFLARE_BODY_PAUSE_SECONDS = 5.0


class _CloudflarePageThenTheBody(Response):
    """:data:`backlot.request_target.CLOUDFLARE_PAGE`'s 400, sent ahead of the request body, which
    it then reads to its end, stopping at 30 seconds from ``head_at`` or at a 5-second pause in the
    writing, as Cloudflare did: on 2026-10-31 (UTC) it took every byte of bodies up to 256 MiB on
    Linear and 32 MiB on Fireflies, Notion and HubSpot, the page readable after the first 196,608
    bytes, and closed at 29.1 to 29.7 seconds, or at a 5-second pause where a 4-second one kept the
    connection. It reads ``receive`` itself: uvicorn's scope names ASGI 2.3, and below 2.4 a
    ``StreamingResponse`` also listens for the disconnect on ``receive``, taking the body's chunks
    from a reader beside it."""

    def __init__(self, head_at: float) -> None:
        super().__init__(
            request_target.CLOUDFLARE_PAGE,
            status_code=400,
            headers={"Content-Type": "text/html", "Connection": "close"},
        )
        self.head_at = head_at

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 400, "headers": self.raw_headers})
        await send({"type": "http.response.body", "body": self.body, "more_body": True})
        deadline = self.head_at + _CLOUDFLARE_BODY_READ_SECONDS
        more = True
        while more and (left := deadline - time.monotonic()) > 0:
            try:
                message = await asyncio.wait_for(
                    receive(), min(_CLOUDFLARE_BODY_PAUSE_SECONDS, left)
                )
            except TimeoutError:
                break
            more = message["type"] == "http.request" and message.get("more_body", False)
        await send({"type": "http.response.body", "body": b"", "more_body": False})


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/notion", "/linear", "/fireflies", "/hubspot"))
        and auth.repeated_cloudflare_refused_header(Request(scope))
    )
)
async def refuse_a_repeated_header_on_notion_linear_fireflies_and_hubspot(
    request: Request, call_next
):
    """Answer a `/notion`, `/linear`, `/fireflies` or `/hubspot` request that carries
    `Authorization` or one of the five conditional headers more than once with
    :data:`backlot.request_target.CLOUDFLARE_PAGE`'s 400, ahead of the route and the credential, and
    read the request body after it (:class:`_CloudflarePageThenTheBody`). api.linear.app and
    api.fireflies.ai answered a repeated `Authorization` on 2026-10-19 (UTC) to two copies of a key,
    a key and `nope` in either order, a key and an empty value, two empty values, three copies and a
    second header named in lower case; on `POST /graphql` with a query, with no bytes, with `{` and
    with a body past each vendor's size limit, on `GET /graphql`, on `HEAD /graphql`, which declared
    the 155 bytes and sent none, and on `POST /nosuch` and `POST /`. Both closed the connection
    after it (`GET /graphql`, 2026-10-23). Which headers, on all four vendors, is
    :func:`backlot.auth.repeated_cloudflare_refused_header`'s."""
    return _CloudflarePageThenTheBody(time.monotonic())


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/linear", "/fireflies"))
        and request_target.refused_path(*_sent(scope))
    )
)
async def refuse_a_path_cloudflare_refuses_on_linear_and_fireflies(request: Request, call_next):
    """Answer a `/linear` or `/fireflies` request whose path Cloudflare refuses
    (``request_target.refused_path``) with :data:`backlot.request_target.CLOUDFLARE_PAGE`'s 400,
    ahead of :func:`refuse_cloudflares_methods_on_linear_and_fireflies`. api.linear.app and
    api.fireflies.ai answered so `/a%zz` and `/a%00b` by each method of :data:`_CLOUDFLARE_METHOD`,
    and `/graphql%zz` by `POST`, on 2026-10-25 (UTC), and `/../graphql` by `POST`, `GET` and each
    method of :data:`_CLOUDFLARE_METHOD`, and `/a%2?x=1`, `/a%2/` and `/a%z` by `POST`, on
    2026-10-29, and passed `?a=%zz`, `?a=%`, `?a=%2` and `?a=%00` after `/graphql` on to the
    vendor. Both closed the connection after the 400 (`POST /graphql%zz`, `POST /a%00b`,
    2026-10-26; `POST /../graphql`, `POST /a%2/`, 2026-10-29)."""
    return Response(
        request_target.CLOUDFLARE_PAGE,
        status_code=400,
        headers={"Content-Type": "text/html", "Connection": "close"},
    )


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/github",))
        and request_target.breaks_an_escape(scope["query_string"])
        and _a_github_route_serves(scope)
    )
)
async def refuse_a_broken_escape_in_a_github_query(request: Request, call_next):
    """Answer a `/github` request a route serves, whose query holds a `%` two hex digits do not
    follow, with real's empty 400, ahead of the route and every other `/github` middleware but
    :func:`put_a_request_id_on_github_answers`, which wraps it. Three are read on, to the route's
    own answer: a credential that does not resolve
    (``backlot.routers.github.refused_a_credential``), the 401 "Bad credentials"; a caller the route
    refuses as anonymous ahead of everything
    (``backlot.routers.github.refuses_an_anonymous_caller_first``), the 401
    "Requires authentication"; and `/rate_limit` with no `Authorization`, its 200.

    Measured on api.github.com on 2026-10-31 (UTC), each request on a URL of its own, on
    `/rate_limit`, `/`, a repository, one that does not exist, its issues, `/user/repos`, an
    organization, a user, a search and each route that refuses an anonymous caller first, under a
    token it accepts, one it does not, no `Authorization` and one naming no credential
    (``tests/test_request_target.py`` holds the cases): the 400 had no `Content-Type` and a `Vary`
    and a request id among its headers, and a second request on the same connection was answered.
    `/nope?b=%x`, which no route serves, was its JSON 404. On 2026-11-03 a raw `\\x01` in the path,
    a `#` after the query and a target past the bound each drew its own answer ahead of the 400,
    and so did a `%00` in the path, `/rate_limit%00` being a path no route serves."""
    route = next(r for r in github.router.routes if r.matches(request.scope)[0] is Match.FULL)
    if (
        github.refused_a_credential(request)
        or github.refuses_an_anonymous_caller_first(request, route.path)
        or (route.path == github.RATE_LIMIT_PATH and "authorization" not in request.headers)
    ):
        return await call_next(request)
    # api.github.com, 2026-12-07: this empty query-escape 400 carries no x-github-media-type,
    # with a token or without one.
    request.state.github_no_media_type = True
    return Response(
        b"", status_code=400, headers={"Vary": "Accept-Encoding, Accept, X-Requested-With"}
    )


def _a_broken_escape_after_github_rate_limit(raw_path: bytes) -> bool:
    """Whether ``raw_path``, after `/github`, starts `/rate_limit`, whatever follows in that
    segment, and holds a `%` two hex digits do not follow."""
    own = raw_path.removeprefix(b"/github")
    return own.startswith(b"/rate_limit") and request_target.breaks_an_escape(own)


@_middleware(
    lambda scope: (
        _at_or_under(_url_path(scope), ("/github",))
        and request_target.breaks_an_escape(scope["raw_path"])
        and not any(name == b"authorization" for name, _ in scope["headers"])
    )
)
async def refuse_a_broken_escape_in_a_github_path(request: Request, call_next):
    """Answer a `/github` request whose path holds a `%` two hex digits do not follow, and which
    sent no `Authorization`, with the front end's 400, ahead of the route's 404 or 401. The body
    is the 159-byte JSON ``errors.github.INVALID_REQUEST``, `application/json; charset=utf-8`,
    with a request id and none of the five `x-ratelimit-*`. A path that starts `/rate_limit`
    (:func:`_a_broken_escape_after_github_rate_limit`) is the fasthttp `text/plain` 404, 13 bytes
    `404 Not Found`, also with a request id and none of the five. A `HEAD` is the `GET` with no body
    and the same `content-length`. Any `Authorization` — a token that resolves, one that does not, a
    value that names no credential or an empty one — is read on, to the route's own answer or the
    JSON 404 of a path no route serves. The control `%25x` is a valid escape, so it never reaches
    here.

    Measured on api.github.com on 2026-10-31 and 2026-11-10 (UTC) over raw HTTP/1.1 on TLS, each
    path cache-busted, with no `Authorization` and with `token …`, `Bearer …`, `nope`, `Digest x`,
    `Basic eDp5` and an empty one. After the 400 and after the 404 a second request on the same
    connection was answered, and two `GET /rate_limit`, one before three of them and one after, read
    the same `used`. A `#` in the target and a raw byte stay the outer middlewares' answers, ahead
    of this one, and on a path that does not start `/rate_limit` so does a target past the bound of
    :func:`answer_a_github_request_target_past_its_bound`.

    Registered after :func:`refuse_a_broken_escape_in_a_github_query` and before
    :func:`put_a_request_id_on_github_answers`, so the answers carry a request id, and outside
    :func:`report_github_rate_limit`, so they carry none of the five and are not counted.
    ``tests/test_request_target.py`` holds the cases."""
    if _a_broken_escape_after_github_rate_limit(request.scope["raw_path"]):
        return PlainTextResponse("404 Not Found", status_code=404)
    return Response(
        errors.github.INVALID_REQUEST,
        status_code=400,
        headers={"Content-Type": errors.github.JSON_MEDIA_TYPE},
    )


def _github_rate_limit_front(scope: Scope) -> bool:
    """Whether the request is one the `fasthttp` front that serves `/rate_limit` itself answers: a
    `GET`, a `HEAD` or a `POST` with no `Authorization` header, on a path that starts `/rate_limit`
    as sent and is shorter than 8,192 bytes, whatever its query. A header of that name counts as a
    credential here, an empty one included.

    Measured against api.github.com over raw HTTP/1.1 on TLS, "the 414" below being the JSON one
    :func:`answer_a_github_request_target_past_its_bound` gives. On 2026-11-10 that front served a
    `GET /rate_limit` whose target was 8,192, 16,384 or 32,768 bytes with the 200 and a `HEAD` of
    8,192 bytes with its 404; with an `Authorization`, a bearer, a `Digest` or an empty one, the
    8,192-byte `GET` was the 414. On 2026-11-19, with no `Authorization`, a `HEAD` of 16,384 and of
    32,768 bytes was that 404 as well, and bare and with a target of 8,192 bytes that front answered
    a `POST` of `/rate_limit` and a `GET` of `/rate_limit/`, `/rate_limit/x`, `/rate_limitx`,
    `/rate_limit.json`, `/rate_limit;x`, `/rate_limit%20`, `/rate_limit%3F`, `/rate_limit%2F`,
    `/rate_limit%2f` and `/rate_limit%2Fx`. A path of 8,192 bytes was the 414, under a `GET` of
    `/rate_limit/…` and of `/rate_limitx…` and under a `POST` and a `HEAD` of `/rate_limit/…`. The
    rest of the API, with its JSON 404 bare (a 204 to the `OPTIONS`) and the 414 at 8,192 bytes,
    answered a `GET` of `/RATE_LIMIT`, `/Rate_Limit`, `//rate_limit`, `/rate%5Flimit`,
    `/rate%5flimit` and `/%72ate_limit`, and `/rate_limit` under `PUT`, `PATCH`, `DELETE` and
    `OPTIONS`. With a bearer that does not resolve, a bare `HEAD` and `POST` of `/rate_limit` were
    the rest of the API's as well, a 401 and a JSON 404."""
    path = scope["raw_path"]
    return (
        scope["method"] in ("GET", "HEAD", "POST")
        and path.startswith(b"/github/rate_limit")
        and len(path) - len(b"/github") < 8_192
        and not any(name == b"authorization" for name, _ in scope["headers"])
    )


@_middleware(
    lambda scope: (
        _github_rate_limit_front(scope)
        and not (scope["method"] == "GET" and scope["raw_path"] == b"/github/rate_limit")
    )
)
async def answer_a_github_rate_limit_front_404(request: Request, call_next):
    """Answer a request :func:`_github_rate_limit_front` names, but a `GET` of `/rate_limit`
    itself, as that front answered each one measured whose path was under 7,110 bytes:
    `404 Not Found` in `text/plain`, 13 bytes, with an `x-github-request-id` and none of the five
    `x-ratelimit-*`. Registered inside :func:`answer_a_github_request_target_past_its_bound`,
    which lets such a request through, and inside :func:`put_a_request_id_on_github_answers`, so
    the answer carries its request id, and outside :func:`report_github_rate_limit`, so it is not
    counted. That front's 404 to a `GET` of `/rate_limit/x` and to a `HEAD` and a `POST` of
    `/rate_limit` carried no `x-github-media-type` (api.github.com, 2026-12-07), so the request is
    marked ``request.state.github_no_media_type``."""
    request.state.github_no_media_type = True
    return PlainTextResponse("404 Not Found", status_code=404)


@_middleware(lambda scope: _url_path(scope).startswith("/github"))
async def put_a_request_id_on_github_answers(request: Request, call_next):
    """Put an `x-github-request-id` on every `/github` answer the API gives, as real does on each
    one measured. The 400 for a raw byte in the target
    (:func:`answer_a_raw_byte_in_the_request_target`) and the 414 for a long one
    (:func:`answer_a_github_request_target_past_its_bound`) are outside it and carry none, as on
    real (api.github.com, 2026-10-23 and 2026-10-29).

    It also puts an `x-github-media-type` on `/github` answers, except on the agents backend's
    answers and those whose request is marked ``request.state.github_no_media_type``. A 404 for
    a path :func:`_github_routes` does not name gets ``github.DEFAULT_MEDIA_TYPE``, independent
    of `Accept`. Measurements reported for api.github.com on 2026-12-08:
    `/nosuchroute`, its nested spelling, a repository's `/nosuch` and its trailing slash kept
    `github.v3; format=json` across the Accept values sent, credentials and methods, including
    OPTIONS. A routed missing issue or repository followed `Accept`. Any other answer keeps
    ``github.media_type_header``'s value.

    Registered after the other `/github` middlewares but
    :func:`answer_a_github_request_target_past_its_bound`, so it wraps them and the refusals they
    answer early carry it too. Made before the route runs (``backlot.routers.github.request_id`` has
    why) and left on ``request.state`` for the token's spent-window `message`, which quotes it
    (``github._rate_limit_exceeded_message``)."""
    rid = github.request_id(request.method, request.url.path, request.url.query)
    request.state.github_request_id = rid
    response = await call_next(request)
    response.headers.setdefault(github.REQUEST_ID_HEADER, rid)
    if (
        (request.url.path == "/github" or request.url.path.startswith("/github/"))
        and not getattr(request.state, "github_no_media_type", False)
        and not github.answered_by_the_agents_backend(request)
    ):
        representation = (
            github.DEFAULT_MEDIA_TYPE
            if response.status_code == 404 and not _github_routes(request.scope)
            else github.media_type_header(request, response.status_code)
        )
        if representation is not None:
            response.headers["x-github-media-type"] = representation
    return response


#: Real's body for a request target past its bound
#: (:func:`answer_a_github_request_target_past_its_bound`).
_GITHUB_TARGET_TOO_LONG = (
    b'{"message": "We received a Request-URL that is too long from your client."}\r\n'
)


@_middleware(lambda scope: _at_or_under(_url_path(scope), ("/github",)))
async def answer_a_github_request_target_past_its_bound(request: Request, call_next):
    """414 a `/github` request on any path and any method whose target is too long for real, ahead
    of the route and its refusals, which a shorter target meets
    (``backlot.routers.github.target_past_its_bound``).

    On api.github.com, 2026-10-29, each request cache-busted: on `/repos/{owner}/{repo}` a `GET`, a
    `HEAD` and a `POST` with a target of 8,192 were this 414, and so were a `GET` on a path no route
    matches and one with no query on `contents/{path}`, where 8,191 was each one's own answer; on
    `/search/code` 8,174 was this 414 and 8,173 the 200, twice each. A bad token was this 414, and a
    raw byte in the target was the front door's 400
    (:func:`answer_a_raw_byte_in_the_request_target`) ahead of it. Real's status line reads
    `414 Request-URI Too Large`, and the answer carries no rate limit.

    A request :func:`_github_rate_limit_front` names is not this front door's to refuse, however
    long its query."""
    if _github_rate_limit_front(request.scope):
        return await call_next(request)
    if github.target_past_its_bound(request.scope):
        return Response(
            _GITHUB_TARGET_TOO_LONG,
            status_code=414,
            headers={"Content-Type": "application/json; charset=utf-8", "Connection": "close"},
        )
    return await call_next(request)


# The Google paths whose reads real answers when they arrive as a POST that names one in
# `X-HTTP-Method-Override` (`answer_a_google_read_sent_as_a_post`), each with the overrides it reads
# as the GET once the spaces and tabs around one are gone. Measured on 2026-10-25: Drive's `about`
# and `files.list` read `GET` and `HEAD` in any case (`get`, `gET`, `hEAD`); Gmail's `labels.list`
# and `messages.list` read the two as spelt and not `get`, `Get` or `head`; and Docs'
# `documents.get` and Sheets' `spreadsheets.get` and `values.get` read `GET` as spelt and not `get`,
# `Get`, `HEAD` or `head`. On Drive's `about`, Gmail's `labels.list` and Sheets' `values.get`,
# `\xa0GET`, `\x85GET` and two `X-HTTP-Method-Override` headers, `GET` both times among them, were
# not read. On 2026-11-28 (UTC), with no credential, Drive v2's `about` read `GET`, `get`, `HEAD`
# and `hEAD`. Slides' `presentations.get` read `GET` on 2026-10-31 (UTC).
_GOOGLE_READ_OVERRIDES = {
    "/drive/v3": ("GET", "HEAD"),
    "/drive/v2": ("GET", "HEAD"),
    "/gmail/v1": ("GET", "HEAD"),
    "/docs/v1": ("GET",),
    "/sheets/v4": ("GET",),
    "/slides/v1": ("GET",),
}
_GOOGLE_OVERRIDE_IN_ANY_CASE = ("/drive/v3", "/drive/v2")
_FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
_BYTE_PAST_0X7F = re.compile(rb"[\x80-\xff]")


@_middleware(
    lambda scope: (
        errors.google.family(_url_path(scope)) in (errors.google.DRIVE, errors.google.EDITOR)
        and b"%" in scope["query_string"]
    )
)
async def read_a_drive_or_editor_query_as_google_does(request: Request, call_next):
    """Spell each escape of a Drive, Docs, Sheets or Slides query value as those APIs read it
    (``backlot.utf8_escapes.google_query``). Gmail's `fields` quoted a byte outside any UTF-8
    sequence back as nothing on 2026-10-30 (UTC), `a%80b` as `ab`, so a Gmail query is left to the
    router. Registered before ``answer_a_google_read_sent_as_a_post``, which makes it the inner of
    the two, so it reads the form that one adds to the query too."""
    query = request.scope["query_string"]
    request.scope.setdefault(google.QUERY_AS_SENT, query)
    request.scope["query_string"] = utf8_escapes.google_query(query, errors.google.QUERY_TOKENS)
    return await call_next(request)


@_middleware(
    lambda scope: (
        scope["method"] == "POST"
        and any(scope["path"].startswith(f"{prefix}/") for prefix in _GOOGLE_READ_OVERRIDES)
    )
)
async def answer_a_google_read_sent_as_a_post(request: Request, call_next):
    """A Google read sent as a POST that names it in `X-HTTP-Method-Override` is answered as the
    GET it stands for, its form body read as the query string after the URL's own. Which overrides
    each family reads is :data:`_GOOGLE_READ_OVERRIDES`.

    The Google API Python client sends a read this way on its own: `HttpRequest.execute`
    (google-api-python-client 2.201.0) turns a GET whose URI passes 2048 characters into a POST with
    `x-http-method-override: GET`, `content-type: application/x-www-form-urlencoded` and the query
    string as the body. Measured with a Workspace member's token: on www.googleapis.com/drive/v3 on
    2026-10-21, `files.list` with a 2,058-byte form body and `about` with `fields=kind` each
    answered 200 and what the same parameters get on a GET. On 2026-10-23 so did `files.get`,
    `drives.list` and `changes/startPageToken`, Docs' `documents.get` and Sheets' `values.get`, and
    on 2026-10-25, with a `gmail.readonly` token, Gmail's `labels.list`, `messages.list` and
    `getProfile`. A `HEAD` read there was answered as the GET, body and all. On 2026-10-25 the body
    was read on each of the four when its `Content-Type`, the first where two were sent, held
    `application/x-www-form-urlencoded` anywhere and in any case, as in
    `text/plain;application/x-www-form-urlencoded`, where `application/x-www-form-urlencode` was not
    read. It was not read under no `Content-Type` or `text/plain` on any of the four, nor under
    `application/json` or `multipart/form-data` on `about`, where `about` was the 400 a GET with no
    `fields` gets. A `fields` in the URL was read over one in the body, as the first of two in a
    GET's query is. A POST naming `PUT`, `PATCH`, `DELETE` or `GET, PUT` goes on as a POST: real
    answered each on `about` as it answers a `PUT` there, with its 404 page, and on 2026-10-25 so it
    answered a `PUT`, `PATCH` or `DELETE` naming `GET` there. The form body is read under its
    `Content-Encoding` as a route reads its own (``google.inflated``): on 2026-10-23 a gzipped one
    on Drive's `about` was decompressed. A byte past 0x7F in it is read as its percent-encoding:
    on 2026-10-30 (UTC) real answered `about` with 0x80, 0x8B, 0xFF or `C3 A9` in the form body as
    the GET with those bytes percent-encoded in its query, where 0x7F was read as sent, and a form
    body gzipped and cut short as the GET with no `fields`, whether its `Content-Encoding` named
    the coding or not.

    Registered inside ``answer_a_raw_byte_in_the_request_target``, whose refusals real gave such a
    POST on Drive's `about` on 2026-10-25 as it gives a GET, and inside
    ``answer_an_escape_a_front_door_refuses``, which reads the path alone, and inside
    :func:`refuse_a_body_on_a_google_get_or_head`, which reads the method as sent; and outside every
    other middleware that reads the method or the query, so they and the router see the GET. The
    request is marked ``sent_as_a_post`` on its state for ``errors.google.jsonp_callback``, which
    reads it.
    """
    path = request.scope["path"]
    prefix = next(p for p in _GOOGLE_READ_OVERRIDES if path.startswith(f"{p}/"))
    sent = request.headers.getlist("x-http-method-override")
    override = sent[0].strip(" \t") if len(sent) == 1 else ""
    if prefix in _GOOGLE_OVERRIDE_IN_ANY_CASE:
        override = override.upper()
    if override in _GOOGLE_READ_OVERRIDES[prefix]:
        form = _FORM_MEDIA_TYPE in request.headers.get("content-type", "").lower()
        codings = request.headers.getlist("content-encoding")
        body = google.inflated(await request.body(), codings) if form else b""
        if form:
            request.state.form_read = body
        body = _BYTE_PAST_0X7F.sub(lambda m: b"%%%02X" % m[0][0], body or b"")
        query = request.scope.get("query_string", b"")
        request.scope.setdefault(google.QUERY_AS_SENT, query)
        request.scope["method"] = "GET"
        request.state.sent_as_a_post = True
        request.scope["query_string"] = b"&".join(part for part in (query, body) if part)
    return await call_next(request)


@_middleware(lambda scope: request_target.printable_reading(scope) is not None)
async def read_a_printable_character_as_the_front_door_does(request: Request, call_next):
    """Hand a request on as the vendor's front door reads a printable character in its target
    (``backlot.request_target.printable_reading``). Registered after every vendor's middleware,
    which makes it outside each of them, so each reads the path and the credential the front door
    hands the API behind it."""
    request.scope.update(request_target.printable_reading(request.scope))
    return await call_next(request)


@_middleware(lambda scope: request_target.printable_answer(scope) is not None)
async def answer_a_printable_character_a_front_door_refuses(request: Request, call_next):
    """Answer a target holding a printable character the vendor's front door refuses as it does
    (``backlot.request_target.printable_answer``). Registered after
    :func:`read_a_printable_character_as_the_front_door_does`, which makes it the outer of the two,
    and before :func:`answer_an_escape_a_front_door_refuses`, which makes it the inner of those two:
    on 2026-10-31 (UTC) slack.com answered `%00` and a broken escape, in either order, with the 400
    `%00` alone gets."""
    return request_target.printable_answer(request.scope)


@_middleware(lambda scope: request_target.escape_answer(scope) is not None)
async def answer_an_escape_a_front_door_refuses(request: Request, call_next):
    """Answer a path holding an escape the vendor's front door refuses as it does
    (``backlot.request_target.escape_answer``), ahead of every vendor's middleware, as a front door
    answers ahead of the API behind it."""
    return request_target.escape_answer(request.scope)


@_middleware(
    lambda scope: (
        scope["method"] in ("GET", "HEAD")
        and (request_target.front_door(scope["path"]) or ("",))[0] == "google"
        and Headers(scope=scope).get("content-length", "").lstrip("0") != ""
    )
)
async def refuse_a_body_on_a_google_get_or_head(request: Request, call_next):
    """Answer a `GET` or `HEAD` on a Google path whose `Content-Length` is past 0 as Google's front
    door does, ahead of the API: a `GET` with ``request_target.GOOGLE_PAGE_1555`` and
    `Referrer-Policy: no-referrer`, a `HEAD` with no body, each a 400 on `text/html; charset=UTF-8`
    after which the connection is closed.

    Measured with `Content-Length: 1` and the body `x` on 2026-10-29 and 2026-10-30 (UTC): on
    Drive's `about`, Gmail's `labels`, `/batch/drive/v3`, Docs, Sheets and Slides, with no
    credential and with `Bearer x`, under `Accept: application/json`, `X-HTTP-Method-Override: POST`
    and `Content-Encoding: br` or `gzip`, and on a connection asked to stay open;
    `Content-Length: 5` with no body sent was the same 400. `Content-Length: 0` and `00`, a chunked
    body, a `DELETE` with a body and a `POST` naming `GET` in `X-HTTP-Method-Override` were served.

    Registered just inside :func:`answer_a_raw_byte_in_the_request_target`: real answered a
    control byte in the path beside a body with the 54-byte page, a space with the 1,555-byte one,
    and a byte past 0x7F, which it reads as its percent-encoding, with this 400.
    """
    if request.method == "HEAD":
        return Response(
            status_code=400,
            headers={"Content-Type": "text/html; charset=UTF-8", "Connection": "close"},
        )
    return Response(
        request_target.GOOGLE_PAGE_1555,
        status_code=400,
        headers={
            "Content-Type": "text/html; charset=UTF-8",
            "Referrer-Policy": "no-referrer",
            "Connection": "close",
        },
    )


@_middleware(lambda scope: request_target.SENT in scope)
async def answer_a_raw_byte_in_the_request_target(request: Request, call_next):
    """Answer a request whose target held a raw byte as the vendor's front door answers it
    (``backlot.request_target.answer``), or hand it on as the request the front door reads it as.

    Registered after every vendor's middleware but the JSON media type's, so it answers ahead of
    each of them, as a front door answers ahead of the API behind it.
    """
    answer = request_target.answer(request.scope)
    if answer is not None:
        return answer
    response = await call_next(request)
    if request.scope.get(request_target.CLOSE):
        response.headers["Connection"] = "close"
    return response


@_middleware(lambda scope: errors.has_json_media_type(_url_path(scope)))
async def vendor_json_media_type(request: Request, call_next):
    """Put the vendor's own `content-type` on a JSON body, where one is measured.

    Real GitHub answers `application/json; charset=utf-8` on every JSON response but code search's
    (see ``backlot.errors.github.json_media_type``) and the agents backend's
    (``github.answered_by_the_agents_backend``), Jira `application/json;charset=UTF-8` on
    every `application/json` body but its gateway's 403
    (``backlot.errors.atlassian.json_media_type``), and Notion `application/json; charset=utf-8` on
    every JSON answer (``backlot.errors.notion.json_media_type``); FastAPI's ``JSONResponse``
    answers `application/json`. A middleware rather than a ``default_response_class`` on the router,
    because FastAPI writes a response class's media type into the OpenAPI document as the content
    key, and real's own spec says `application/json` there: the charset is a fact about the wire,
    not about the contract, and `backlot diff` compares the contract. Only a response that is
    exactly `application/json` is touched, so the raw, diff and text/plain answers keep their own
    types. Registered after every middleware above it, which makes it outside each of them, so a
    JSON body another middleware returns (``refuse_a_bearer_jira_cannot_read``'s 403) passes through
    it too rather than around it; the route handlers and the two exception handlers above are
    covered from either position, those handlers because they run inside ``ExceptionMiddleware``.
    The status goes along with the path because the answer can depend on it: code search's own 200
    and 422 carry no charset where the gateway's 401 on the same path does. An answer given in front
    of Jira is not Jira's, and keeps the type its layer gives (the edge's `;` 400,
    ``errors.atlassian.front_door``), and so does one the GitHub agents backend gives, whose path
    and status do not tell it.
    """
    response = await call_next(request)
    if (
        response.headers.get("content-type") == "application/json"
        and not request.scope.get("atlassian_front_door")
        and not github.answered_by_the_agents_backend(request)
    ):
        media_type = errors.json_media_type(request.url.path, response.status_code)
        if media_type is not None:
            response.headers["content-type"] = media_type
    return response


@_middleware(bracketed_host.holds_no_address)
async def answer_a_host_in_brackets_that_holds_no_ipv6_address(request: Request, call_next):
    """Answer a request whose `Host` ``backlot.bracketed_host.holds_no_address`` picks as the
    vendor's front door answers it (``backlot.bracketed_host.answer``), or hand it on without its
    `Host`, so that ``request.url`` is built from the server's address. Registered after every
    middleware but telemetry's, which makes it outside each of them: those read ``request.url``,
    which cannot be built from such a `Host` (``backlot.bracketed_host`` says why)."""
    answer = bracketed_host.answer(request.scope)
    if answer is not None:
        return answer
    request.scope["headers"] = [(k, v) for k, v in request.scope["headers"] if k != b"host"]
    return await call_next(request)


# Registered after every middleware above, which makes it outside each of them: it sees every
# answer, including one a middleware gives without reaching a route.
app.add_middleware(TelemetryMiddleware)


class _Dated:
    """Put a `Date` on every answer the app gives, from the clock when the answer starts.

    Written here rather than left to uvicorn, which `backlot serve` starts with its own `Date` off
    (``backlot.cli``): uvicorn formats that header from the clock once a second and reuses it, so an
    answer to a request that arrived early in a second could carry the second before the one its
    `x-github-request-id` names (``backlot.routers.github.request_id``). Real's `Date` was the id's
    second or up to two past it on all 160 answers measured on api.github.com on 2026-10-18 and
    2026-10-19. A server started as `uvicorn backlot.main:app` sends two `Date`s unless it is also
    given `--no-date-header`. It wraps the stack Starlette builds, outside the
    `ServerErrorMiddleware` Starlette puts around every middleware `add_middleware` registers, whose
    500 for an exception no handler takes goes out past them: it dates every answer, a middleware's
    and that 500 included, and reads the clock after any route or middleware inside it has."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_dated(message: Message) -> None:
            if message["type"] == "http.response.start":
                date = email.utils.formatdate(time.time(), usegmt=True)
                headers = [*message.get("headers", []), (b"date", date.encode("latin-1"))]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_dated)


_build_middleware_stack = app.build_middleware_stack
app.build_middleware_stack = lambda: _Dated(_build_middleware_stack())


@app.get("/health")
async def health(request: Request):
    # Two counts, deliberately. `documents` sums the root-document tables only (SOURCE_TABLE, not
    # COMMENT_TABLE); `source_documents` is what the corpus OFFERED, which is smaller because
    # parsing turns one Slack transcript into many messages. Reporting only the larger inflates.
    counts = getattr(request.app.state, "doc_counts", None)
    warm_error = getattr(request.app.state, "warm_error", None)
    # `degraded`, not a non-200: the corpus is still served correctly (see the fallbacks), so
    # failing the check would take down a working server. Only `ok` with null counts is wrong.
    body = {
        "status": "degraded" if warm_error else "ok",
        "source_documents": getattr(request.app.state, "source_documents", None),
    }
    if counts is not None:
        body["documents"] = sum(counts.values())
        body["by_source"] = counts
    else:
        body["documents"] = None
        body["by_source"] = {}
    if warm_error:
        # Reported even when the counts landed: the warm-up fills three caches in sequence, so it
        # can fail part-way.
        body["warm_error"] = warm_error
    return body


@app.get("/_meta/users")
async def meta_users(request: Request):
    """Directory of every generated user + their token, for testing per-user ACL.

    Not part of any emulated vendor API — a Backlot-only affordance. Present each user's
    token in the same shape as ``data/tokens.yaml`` plus the groups they belong to, so a
    caller can pick a token, send it to any of the APIs, and see the ACL-filtered view.
    S3 doesn't use bearer tokens — it uses AWS SigV4 — so each user (and the admin) also
    carries an ``s3_access_key_id`` / ``s3_secret_access_key`` pair (derived from the token,
    which is what the SigV4 verifier resolves) to hand straight to boto3 / the AWS CLI.
    The admin/service token bypasses all filtering. Always served: ``backlot mcp --user <email>``
    resolves a person to their whole credential set here.
    """
    conn = request.app.state.conn
    acl = request.app.state.acl
    tok = acl.email_to_token()
    # Only users with a token: everyone else the corpus names is display-only (an author or owner,
    # not an identity you can authenticate as).
    users = [
        {
            "email": u["email"],
            "name": u["display_name"],
            "token": tok[u["email"]],
            "s3_access_key_id": synth.s3_access_key_id(tok[u["email"]]),
            "s3_secret_access_key": synth.s3_secret_access_key(tok[u["email"]]),
            "groups": store.user_group_ids(conn, u["email"]),
        }
        for u in store.list_users(conn)
        if u["email"] in tok
    ]
    return {
        "org": acl.org_name,
        "admin_token": acl.admin_token,
        "admin_s3_access_key_id": synth.s3_access_key_id(acl.admin_token),
        "admin_s3_secret_access_key": synth.s3_secret_access_key(acl.admin_token),
        "count": len(users),
        "users": users,
    }


@app.get("/_meta/credentials")
async def meta_credentials(request: Request):
    """Directory of Google-style OAuth client credentials, for driving connectors that
    configure with an OAuth client / service account rather than a raw access token.

    Returns only the **shared** credentials: the single ``oauth_client`` (client_id/secret) and
    the org ``service_account`` JSON (with its private key). There is no per-user data here — a
    user's ``refresh_token`` is simply their bearer token from ``/_meta/users``, so build an
    ``authorized_user`` credential by combining ``oauth_client`` + a token from ``/_meta/users`` +
    ``token_uri``. ``token_uri`` points back at Backlot's ``/oauth2/token``, so the client's
    refresh / JWT-bearer exchange lands here. Impersonate a user with the service account by
    setting ``subject=<email>``; a bare service account (no subject) resolves to the
    admin/service token. Backlot-only affordance. See ``examples/using-official-sdk/gmail.py``.
    """
    o = getattr(request.app.state, "oauth", None)
    if o is None:
        raise HTTPException(status_code=404, detail="Not Found")
    token_uri = f"{request.url.scheme}://{request.headers.get('host', 'localhost')}/oauth2/token"
    return {
        "org": request.app.state.acl.org_name,
        "token_uri": token_uri,
        "oauth_client": o.client_config(),
        "service_account": o.service_account_json(token_uri),
    }


@app.get("/_meta/openapi/{source}")
async def meta_openapi(source: str, request: Request):
    """An MCP-ready OpenAPI spec for one source: the app's own ``/openapi.json`` sliced to that
    source and with its GET/POST and v2/v3 fidelity aliases collapsed to one operation each, so an
    OpenAPI→MCP bridge can feed it straight to ``FastMCP.from_openapi()`` (see ``backlot.openapi``)."""
    if source not in openapi.SOURCE_PREFIXES:
        raise HTTPException(
            status_code=404,
            detail=f"no MCP spec for {source!r}; one of {sorted(openapi.SOURCE_PREFIXES)}",
        )
    return openapi.build_mcp_spec(request.app.openapi(), source)


def _require_admin(request: Request) -> None:
    """Refuse a caller who is not the admin/service token.

    Used by the one `/_meta` route that destroys state. The rest of the namespace is open on
    purpose — `/_meta/users` hands out every user's token — but "this server is a fixture" is an
    argument about READS.
    """
    caller = app.state.acl.resolve(auth.bearer_token(request))
    if caller is None or not caller.is_admin:
        raise HTTPException(status_code=403, detail="admin token required")


@app.get("/_meta/overlay")
def meta_overlay():
    """Everything written since the last reset — the read an evaluation's grader makes.

    An ACL oracle asks what an agent did, and answering it by diffing the served surface against
    itself means knowing what the surface looked like before. The overlay already IS that
    difference, so it is reported directly: the documents written, the grants they carry, the
    columns overwritten, the parts replaced (a spreadsheet's sheets), and the documents subtracted.

    The FTS index is left out. It holds no fact the document rows do not.

    Unauthenticated, like every other `/_meta` route: `/_meta/users` already hands out every
    user's token to any caller, so this namespace is a test fixture's control surface rather than
    a secured one, and a gate on this route alone would be the only one of its kind.
    """
    conn = app.state.conn
    out: dict[str, list[dict]] = {}
    for src in sorted(store.WRITABLE):
        names = [n for n in overlay.table_names(src).values() if not n.endswith("_fts_ov")]
        for name in [*names, *store.SATELLITES.get(src, {})]:
            out[name] = [dict(r) for r in conn.execute(f"SELECT * FROM ov.{name}")]
    return out


@app.post("/_meta/overlay/reset")
def meta_overlay_reset(request: Request):
    """Throw the overlay away — an evaluation run's teardown.

    Every write goes, including a tombstone, so a message deleted in one run is back for the next.
    That is what makes two runs over one server comparable. The corpus is untouched either way; it
    was never opened writable.

    Admin token only, unlike every other `/_meta` route — this is the one that DESTROYS
    something. An evaluation is graded from `/_meta/overlay`, so an agent that could reach this
    without a credential could erase the record of what it had just done, which is the one thing
    the oracle exists to hold.
    """
    _require_admin(request)
    overlay.reset(app.state.conn, app.state.overlay_name)
    # The member-count cache is left alone: it holds the corpus's own counts, which a write
    # never moved (`slack._member_count`), so a reset has nothing to put back.
    return {"ok": True}


app.include_router(oauth.router)
app.include_router(slack.router)
app.include_router(msteams.router)
# after the routes it serves, so only a path none of them match reaches it
app.include_router(msteams.unmatched_router)
app.include_router(google.router)
app.include_router(github.router)
app.include_router(atlassian.router)
# after the routes it serves, so only a path none of them match reaches it
app.include_router(atlassian.unmatched_router)
app.include_router(notion.router)
# after the routes it serves, so only a path none of them match reaches it
app.include_router(notion.unmatched_router)
app.include_router(s3.router)
app.include_router(hubspot.router)
app.include_router(linear.router)
app.include_router(fireflies.router)
