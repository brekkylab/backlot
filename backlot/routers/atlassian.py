"""Atlassian Cloud APIs (read-only): Jira (``/rest/api/3``) and Confluence
(``/wiki/rest/api``). Client base_url: ``http://<host>/atlassian``.

Auth: HTTP Basic ``email:api_token`` (or Bearer). Jira issue descriptions are ADF,
and text under ``/rest/api/2``; Confluence bodies are storage-format XHTML — matching the real APIs.

Beside the routes, this module answers what the two products answer AROUND them: what they refuse
before a route runs (:func:`_checked_before_the_route`), an `OPTIONS`, a path neither serves and a
method neither declares (:func:`unmatched_path`), and the headers every answer carries
(:func:`vendor_headers`, put on by ``backlot.main.report_atlassian_headers``).
"""

from __future__ import annotations

import base64
import binascii
import calendar
import copy
import hashlib
import json
import math
import re
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import cache
from html.entities import codepoint2name
from operator import and_, eq, ge, gt, le, lt, or_
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as PathParameter
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict
from starlette.routing import Match

from backlot import auth, gdocs, published, store, synth
from backlot.acl import Caller
from backlot.config import get_settings
from backlot.errors import atlassian as errors_atlassian
from backlot.openapi import qp
from backlot.pagination import (
    confluence_link_query,
    confluence_page_links,
    decode_cursor_or_none,
    next_page_token,
)


async def _checked_before_the_route(request: Request) -> None:
    """What real refuses once a request has reached one of the routes below and before the route
    runs, in the order it checks, measured 2026-10-13 with each pair of them sent wrong together.

    Confluence answers a Basic value it cannot read with its 401 (:func:`_confluence_caller`), and
    then an `Accept` that admits no JSON with its 406 (``errors.atlassian.not_acceptable``), the
    empty one JAX-RS gives on `search` and on the others Tomcat's page or, under a `+json` type
    `Accept` names, the `errors` list, ahead of the anonymous 403, a parameter's 400 and the route's
    own 404. Jira answers a `POST search/jql` body of a type it does not read with its 415
    (:func:`_refuse_a_search_media_type`) and then the 406, ahead of an empty body's 400, an
    unbounded query's 400, a parameter's 400 and the route's own answer. `space/{key}/permission` is
    the one route this asks the 401 alone of: the 405 it answers comes before the 406. On `search`
    and the conversion-task reads, a `Content-Type` their JAX-RS service will not read is
    refused between the 401 and the 406 (:func:`_refuse_the_search_media_type`).
    """
    endpoint = getattr(request.scope.get("route"), "endpoint", None)
    jaxrs = False
    # the decoded path picks the product only; the refusals echo `_echoed_path` where they echo one
    if errors_atlassian.is_confluence(request.url.path):
        if auth.basic_credential_kind(request) == auth.BASIC_UNPARSEABLE:
            _confluence_caller(request)
        if endpoint is confluence_space_permission:
            return
        jaxrs = endpoint in (
            confluence_cql_search,
            confluence_conversion_task,
            confluence_conversion_tasks,
        )
        if jaxrs:
            _refuse_the_search_media_type(request)
    elif endpoint is jira_search and request.method == "POST":
        _refuse_a_search_media_type(request)
    _refuse_the_accept(
        request,
        errors_atlassian.not_acceptable(
            _echoed_path(request), request.headers.get("accept"), jaxrs=jaxrs
        ),
    )


def _refuse_the_accept(request: Request, refused: errors_atlassian.AtlassianError | None) -> None:
    """Raise ``refused``, the answer to an `Accept` (``errors.atlassian.not_acceptable``), where
    there is one, marking the request so that :func:`vendor_headers` leaves off it what real does:
    the quota and `search`'s cache pair, on the 406 and on the JAX-RS 400 alike (2026-10-13)."""
    if refused is not None:
        request.scope["atlassian_accept_refused"] = True
        if refused.status_code == 500:
            # Jersey's 500 for an `Accept` it fails on is the vendor's own answer
            request.state.answered_5xx = True
        raise refused


router = APIRouter(
    prefix="/atlassian", tags=["atlassian"], dependencies=[Depends(_checked_before_the_route)]
)


# --- OpenAPI enrichment --------------------------------------------------
# Parameters are documented with openapi_extra (no signature change); confluence params are
# query-only. Response models use extra="allow" to
# preserve every field. Error paths raise HTTPException (Atlassian-shaped), not filtered here.
# Secondary metadata routes (roles / linktypes / labels / restrictions) are left untyped — the
# bridge still exposes them as tools; they aren't retrieval surfaces.


class _ALoose(BaseModel):
    model_config = ConfigDict(extra="allow")


# Every member `jira_server_info` answers, declared in the order Jira Cloud answers them: the
# response is written in declaration order whatever order the handler's dict has. `serverTime`,
# absent for the anonymous caller, falls back to `None`, which the routes'
# `response_model_exclude_none` leaves out.
class JiraServerInfo(_ALoose):
    baseUrl: str
    displayUrl: str
    displayUrlServicedeskHelpCenter: str
    displayUrlCSMHelpSeeker: str
    displayUrlConfluence: str
    version: str
    versionNumbers: list[int]
    deploymentType: str = "Cloud"
    buildNumber: int
    buildDate: str
    serverTime: str | None = None
    scmInfo: str
    serverTitle: str
    defaultLocale: dict
    serverTimeZone: str


class JiraSearchResult(_ALoose):
    issues: list[dict] = []
    isLast: bool = True


class JiraIssue(_ALoose):
    id: str
    key: str


class JiraComments(_ALoose):
    comments: list[dict] = []
    total: int = 0


class JiraField(_ALoose):
    id: str
    name: str


class ConfluenceResults(_ALoose):
    results: list[dict] = []


class ConfluencePage(_ALoose):
    pass


# The two take the same three parameters in different places: the GET form in the query string, the
# POST form in a `SearchAndReconcileRequestBean` body. Both of Atlassian's documents split them this
# way, down to the schema name, and the live service follows. Both placements are declared here and
# separated per method after FastAPI has built the document, by
# :func:`backlot.openapi.jira_search_placement`, because one ROUTE serves both methods.
_X_JIRA_SEARCH = {
    "parameters": [qp("jql"), qp("maxResults", "integer"), qp("nextPageToken"), qp("fields")],
    "requestBody": {
        # Real refuses a POST carrying no body: the missing `Content-Type` is its 415, and the
        # header with an empty body is `No content to map to Object due to end of input`.
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "jql": {"type": "string"},
                        "maxResults": {"type": "integer"},
                        "nextPageToken": {"type": "string"},
                        "fields": {"type": "array", "items": {"type": "string"}},
                    },
                }
            }
        },
    },
}
_P_EXPAND = {"parameters": [qp("expand")]}
# `GET issue` honours `fields` too, but `_P_EXPAND` is shared with a Confluence route that does
# not, so the issue routes declare the pair themselves.
_P_ISSUE = {"parameters": [qp("expand"), qp("fields")]}
_P_CONTENT_GET = {"parameters": [qp("expand"), qp("status"), qp("version", "integer")]}
# `expand` is NOT declared here. The endpoint takes one on real Jira, and `expand=renderedBody`
# returns each comment's body as HTML, which Backlot does not produce — and `qp` exists only for
# parameters Backlot honours, because advertising one it ignores makes a client ask for data that
# never arrives. The gap stays where it is legible: `backlot diff --source jira` reports it, and
# the baseline records it as a `missing_param` under that operation's `params`.
_P_JIRA_COMMENTS = {
    "parameters": [qp("startAt", "integer"), qp("maxResults", "integer"), qp("orderBy")]
}
_P_CQL = {
    "parameters": [
        qp("cql", required=True),
        qp("cqlcontext"),
        qp("cursor"),
        qp("excerpt"),
        qp("limit", "integer"),
        qp("start", "integer"),
    ]
}
_P_CONTENT = {
    "parameters": [
        qp("expand"),
        qp("spaceKey"),
        qp("type"),
        qp("title"),
        qp("postingDay"),
        qp(
            "orderby",
            description=(
                "`title` or `history.createdDate`, optionally followed by a space and then `asc`, "
                "`desc` or nothing; other values but an empty one are refused. The listing's order "
                "does not follow it."
            ),
        ),
        qp("limit", "integer"),
        qp("start", "integer"),
    ]
}
_P_SPACE = {
    "parameters": [
        qp("expand"),
        qp("spaceKey"),
        qp("type"),
        qp("status"),
        qp("favourite", "boolean"),
        qp("label"),
        qp("limit", "integer"),
        qp("start", "integer"),
    ]
}
# The four listings under `content/{id}`, which read the same pair with their own defaults and
# caps. This router also reads an `expand` on `child/page` and `child/comment`.
_P_CONTENT_CHILD = {"parameters": [qp("limit", "integer"), qp("start", "integer")]}
_P_CHILD_PAGE = {
    "parameters": [qp("expand"), qp("parentVersion", "integer"), *_P_CONTENT_CHILD["parameters"]]
}
_P_CHILD_COMMENT = {
    "parameters": [
        qp("expand"),
        qp("parentVersion", "integer"),
        qp("location", description="Comma-separated comment locations."),
        *_P_CONTENT_CHILD["parameters"],
    ]
}

# The page a comment read serves. Measured against Jira Cloud (2026-09-09) on a real issue,
# which settles what no document states: `maxResults` is CAPPED at 100 as well as defaulted
# to it, and floors UP to 1 (0 and -1 both answer 1). `startAt` floors at 0, and one past the
# end is echoed back unchanged with an empty page rather than refused.
_JIRA_COMMENT_PAGE_MAX = 100
_JIRA_ORDER_FIELD = "created"

# Java's `^([+-]?)\s*(.*)$` under `find`: `\s` is the six ASCII spaces, `.` stops at a line
# terminator, and `$` matches at the end or before one final line terminator (`_jira_order_desc`).
_JIRA_ORDER = re.compile(
    "([+-]?)[ \t\n\x0b\x0c\r]*([^\n\r\x85\u2028\u2029]*)(?:\r\n|[\n\r\x85\u2028\u2029])?\\Z"
)


def _jira_order_desc(raw: str) -> bool:
    """Whether ``orderBy`` asks for the reverse, or Jira's 400 for a field it does not order by.

    Measured against Jira Cloud (2026-09-10). Exactly ONE leading sigil is stripped: `--created`
    keeps a `-created` that is no field, and Jira's own message echoes `-created` rather than what
    was sent. Whitespace around the sigil is ignored (`%20created`, `created%20`, `-%20created`
    are each 200) and the field matches case-insensitively (`Created`, `CREATED`).

    Whitespace matters because a literal `+` in a query string decodes to a space, so `+created` —
    the ascending spelling Atlassian's own document writes — arrives here as `" created"`. Real
    Jira answers 200 to it, so stripping is what matches rather than a special case for `+`.

    Real's answers fit Java reading the value, though Jira does not say so: `String.trim` (every
    character up to U+0020 off both ends, as :func:`_jira_project_order` measured on
    `project/search`), then the pattern `^([+-]?)\\s*(.*)$` (:data:`_JIRA_ORDER`), whose `\\s` is
    ASCII and whose `.` and `$` stop at a line terminator. Measured against Jira Cloud on the
    comment read (2026-10-16 and 2026-10-17): `%01created`, `created%01` and `%01-created` are 200;
    after the sigil `%20`, `%09`, `%0A`, `%0B`, `%0C` and `%0D` go and `%01`, `%1F`, a no-break
    space and an em space stay (`-%01created` names U+0001 and `created`); a no-break space or an em
    space in front stays in the field too; one line terminator at the end goes (`created%C2%85` is
    200) and one anywhere else matches nothing, so the 400 names the value whole, sigil and all
    (`-%C2%85created`, `-cre%0Aated`).

    An EMPTY value is refused, not read as absent: the field it leaves is the empty string, and
    real Jira answers 400 to `?orderBy=`.
    """
    field = raw.strip(_JAVA_TRIMMED)
    desc = False
    if (m := _JIRA_ORDER.match(field)) is not None:
        desc, field = m[1] == "-", m[2]
    if field.casefold() != _JIRA_ORDER_FIELD:
        # The sentence an account set to English receives (Jira Cloud, 2026-10-12, locale `en_US`):
        # it ends with a period whatever the field is, an empty one included, and was the same
        # with no `Accept-Language` and with `ko-KR`, `de-DE` and `en-US`.
        raise HTTPException(
            status_code=400,
            detail=(
                f"The field to order by should be one of [{_JIRA_ORDER_FIELD}]. "
                f"Instead, it was: {field}."
            ),
        )
    return desc


def _jira_caller(request: Request) -> Caller:
    """The caller for a Jira read, anonymous when no credential resolved.

    Jira does not refuse an unresolvable credential on the routes served here: it processes the
    request as an anonymous caller, and says so in ``X-Seraph-LoginReason`` (added for every
    ``/atlassian/rest`` answer in ``backlot.main``). Measured against ecosystem.atlassian.net and
    a site with no public project on 2026-09-04 with a failed ``email:api_token`` pair, with an
    empty password, with a value that is not base64, with an unknown scheme and with no header: each
    one answers `project/search` 200, a bounded `search/jql` 200, and `issue/{key}` 404. Only
    ``GET /rest/api/3/myself``, which Backlot does not serve, answers 401.
    """
    return auth.atlassian_caller(request)


def _confluence_caller(request: Request, *, not_permitted: bool = False) -> Caller:
    """The caller for a Confluence read, refusing where Jira would go anonymous.

    Confluence rejects the request outright: a pair it read and rejected, and a request carrying
    none, are a 403 (which one is the route's, below); a Basic value it could not read is a 401
    naming the site's OAuth realm on every route. Measured on both sites on 2026-09-04, every route
    and every credential shape (see ``auth.basic_credential_kind``). The 401's body is Tomcat's
    HTML page (:func:`errors.atlassian.tomcat_page`), measured on Confluence Cloud on 2026-10-13
    under no `Accept` and under `Accept: application/json`.

    ``not_permitted`` picks the other anonymous 403, the one `search` gives
    (``errors.atlassian.CONFLUENCE_NOT_PERMITTED_BODY``), where every other served route gives the
    Stackless 403; measured on Confluence Cloud 2026-09-30 and 2026-10-12.
    """
    caller = auth.atlassian_caller(request)
    if not caller.is_anonymous:
        return caller
    if auth.basic_credential_kind(request) == auth.BASIC_UNPARSEABLE:
        realm = quote(f"{_site(request)}/wiki", safe="")
        raise errors_atlassian.AtlassianError(
            401,
            errors_atlassian.tomcat_page(401).encode(),
            headers={
                "Content-Type": errors_atlassian.TOMCAT_MEDIA_TYPE,
                "Content-Language": "en",
                "WWW-Authenticate": f'OAuth realm="{realm}"',
            },
        )
    if not_permitted:
        raise errors_atlassian.AtlassianError(
            403,
            json.loads(errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY),
            media_type="application/json",
        )
    raise HTTPException(status_code=403, detail=errors_atlassian.CONFLUENCE_FORBIDDEN)


def _site(request: Request) -> str:
    """The base of every ``self`` URL Jira/Confluence emit, from the REQUEST first.

    Echoing the caller's own ``Host`` is what makes a returned URL usable: a client reaching
    Backlot through a proxy, a container alias or a tunnel gets links back to the host it actually
    called, not to one this process was configured with. Every SDK sends the header, so the
    ``<org>.atlassian.net`` fallback is only for a hand-rolled HTTP/1.0 request — which is also why
    there is no setting here to override it. The org half is already configurable
    (``BACKLOT_ORG_NAME``).
    """
    s = get_settings()
    host = request.headers.get("host") or f"{s.org_name}.atlassian.net"
    return f"{request.url.scheme}://{host}"


# ================================ Jira ==========================================


def _adf(content: str) -> dict:
    paras = [p for p in content.split("\n\n") if p.strip()] or [content]
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paras],
    }


#: The macro openings `/rest/api/2` escapes in a body, `{<name>}` and `{<name>:…}` for a name that
#: starts with one of six macros' in any case, and the `!…!` pairs it escapes as images (see
#: :func:`_jira_text`).
_JIRA_ESCAPED_MACRO = re.compile(
    r"\{(?=(?:code|noformat|quote|panel|color|anchor)\w*(?::[^{}]*)?\})", re.IGNORECASE
)
_JIRA_ESCAPED_IMAGE = re.compile(r"!([^ !]+)!")


def _jira_text(content: str) -> str:
    """The text `/rest/api/2` writes for the document :func:`_adf` builds from ``content``.

    Measured on Jira Cloud on 2026-10-25, on 127 comment bodies each read under `/rest/api/2` and
    `/rest/api/3`: the paragraphs' texts joined by a blank line, and `""` for a document with no
    content. The `{` of `{code}`, `{Code}`, `{codeblock}`, `{color:#fff}` and `{anchor:x}` has a
    `\\` before it, and so has each `!` of `!img!` and of `!a.png!`, the pairs taken from the left
    (`!!x!!` is `!\\!x\\!!`). `{code` with no `}`, `{jira}`, `{{x}}`, `!a b!` and wiki markup such as
    `*b*`, `[a|b]` and `h1. Title` are as written, and a `\\` already in the text is written once.
    """
    paras = [p for p in content.split("\n\n") if p.strip()] or [content]
    return "\n\n".join(
        _JIRA_ESCAPED_IMAGE.sub(r"\\!\1\\!", _JIRA_ESCAPED_MACRO.sub(r"\\{", p)) for p in paras
    )


def _jira_api(request: Request) -> str:
    """The URL of the API version the request came in on, which every link in an issue and a comment
    is under: `/rest/api/2` from a `/rest/api/2` read and `/rest/api/3` from a `/rest/api/3` one
    (Jira Cloud, 2026-10-25)."""
    mount = _JIRA_MOUNT.search(request.url.path)
    return _site(request) + (mount.group().rstrip("/") if mount else "/rest/api/3")


def _jira_body(api: str, content: str) -> dict | str:
    """A description or a comment's body: text under `/rest/api/2`, ADF under `/rest/api/3`."""
    return _jira_text(content) if api.endswith("/2") else _adf(content)


def _project_key(conn, container: str) -> str:
    """The project key a container serves and navigates by: the prefix its corpus-provided
    issue keys carry (aliased at index build) when the corpus wrote any, else the
    synthesized key. One spelling for the issue prefix, the project payload, JQL and the
    picker — real Jira guarantees an issue key's prefix IS its project's key, and an agent
    that reads PAY-7 out of a document will navigate by PAY."""
    return store.jira_project_key(conn, container) or synth.jira_project_key(container)


def _index_maps(request: Request) -> dict:
    # A bare Request (unit tests build them without an app scope) has no app.state;
    # absence of the maps just means "no aliases", never an error.
    try:
        return getattr(request.app.state, "index", None) or {}
    except KeyError:
        return {}


def _jira_container_for_key(conn, token: str, request: Request | None = None) -> str | None:
    """Resolve a JQL project token to its backing container. Matches the corpus-provided
    key prefix (``PAY``), the synthesized project key (``PAY3F9A2C``, case-insensitive) or
    the literal container name (e.g. ``payments``, case-insensitive) — real Jira project
    pickers accept both key and name. Anything else is unresolvable -> None (callers must
    treat this as "0 results", never silently fall back to the unfiltered corpus)."""
    stored = store.jira_project_by_key(conn, token)
    if stored is not None:
        return stored
    for r in store.list_containers(conn, "jira"):
        if synth.jira_project_key(r["name"]) == token.upper() or r["name"].lower() == token.lower():
            return r["name"]
    return None


def _normalize_jira_key_number(key: str) -> str:
    """``key`` with its number, what follows the first `-`, written in plain decimal where it is
    an optional `+` and then digits :func:`_java_digit` reads, within a Java `long`; any other
    ``key`` comes back as sent.

    Measured on Jira Cloud 2026-11-28 over an issue keyed `SCRUM-7`: `/rest/api/3/issue/{key}`
    found it by `SCRUM-07`, `SCRUM-007`, `SCRUM-+7`, `SCRUM-٧` and `SCRUM-７`, its `key` `SCRUM-7`,
    as `/rest/api/2/issue/{key}` and `/rest/api/3/issue/{key}/comment` did by `SCRUM-07`, and
    answered the issue's 404 to `SCRUM--7`, `SCRUM-7x`, `SCRUM-9223372036854775807`,
    `SCRUM-9223372036854775808` and `SCRUM-𝟕` (U+1D7D5).
    """
    prefix, separator, number = key.partition("-")
    digits = number[1:] if number.startswith("+") else number
    if not separator or not digits:
        return key
    value = 0
    for char in digits:
        digit = _java_digit(char, 10)
        if digit is None:
            return key
        value = value * 10 + digit
        if value > 2**63 - 1:
            return key
    return f"{prefix}-{value}"


def _resolve_jira_key(request: Request, conn, key: str, ids):
    """One issue by its served key or its numeric id, ACL-scoped (see store.jira_by_key and
    store.jira_by_numeric_id).

    The key is matched whole, upper-cased by `str.upper` after `_normalize_jira_key_number` has
    rewritten its number, since stored keys are upper case (the jira schema's pattern). Measured on
    Jira Cloud 2026-11-28 over an issue keyed `SCRUM-7`: under `/rest/api/2` and `/rest/api/3` the
    issue's `GET` and `PUT` and its comments' `GET` and `POST` found it by `scrum-7` and `Scrum-7`
    as by `SCRUM-7`, and its `GET` by `sCRUM-7`, the issue's `key` upper case; under `/rest/api/3`
    the same four found it by `ſcrum-7`, whose `ſ` (U+017F) `str.upper` turns into `S`, and its
    `GET` was the 404 for `ＳＣＲＵＭ-7`, in fullwidth letters, which `str.upper` keeps. The other
    letters `str.upper` turns into ASCII ones, `ß`, `ı` and the ligatures U+FB00 to U+FB06,
    upper-case to no spelling of `SCRUM-7`, and are not measured.

    It is not resolved in parts: splitting the key and mapping the prefix to a project through
    `_jira_container_for_key` would also take a project NAME there, making `payments-7` resolve to
    `PAY-7`'s issue."""
    key = _normalize_jira_key_number(key)
    row = store.jira_by_key(conn, key.upper(), visible_ids=ids)
    if row is None and key.isascii() and key.isdigit():
        return store.jira_by_numeric_id(conn, key, visible_ids=ids)
    return row


def _require_issue(request: Request, conn, key: str):
    """The issue behind ``key`` the caller can see, or Jira's 404 for it, which reports an issue the
    caller cannot see as one that does not exist."""
    row = _resolve_jira_key(request, conn, key, auth.visible_ids(request, _jira_caller(request)))
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Issue does not exist or you do not have permission to see it.",
        )
    return row


@router.get(
    "/rest/api/2/serverInfo",
    response_model=JiraServerInfo,
    response_model_exclude_none=True,
)  # jira PyPI client probes this on connect
@router.get(
    "/rest/api/3/serverInfo",
    response_model=JiraServerInfo,
    response_model_exclude_none=True,
)
async def jira_server_info(request: Request):
    """The members Jira Cloud answers, the same on v2 and v3 (measured 2026-10-03, 2026-10-05 and
    2026-10-07).

    A signed-in caller gets fifteen, in the order `JiraServerInfo` declares them. The anonymous
    caller `_jira_caller` returns gets all of them but `serverTime`: measured with no
    `Authorization` header, a failed `email:api_token` pair, an empty password, a Basic value that
    is not base64 and an unknown scheme. `serverTime` is milliseconds and a `+HHMM` offset, the form
    of `buildDate` (`synth.jira_datetime`). The offset is the tenant's own and not read from
    `serverTimeZone`: the tenant measured wrote both members with `+0900` while `serverTimeZone`
    answered `Etc/UTC`. This server writes `+0000`. The four display URLs are the site's URL,
    `serverTitle` is `Jira`, and the version and build number are the ones that site served.
    `scmInfo` is a synthesized 40-hex commit id, and `buildDate` a day before `serverTime`, since a
    build precedes the server running it."""
    site = _site(request)
    ts = synth.epoch("serverInfo")
    body = {
        "baseUrl": site,
        "displayUrl": site,
        "displayUrlServicedeskHelpCenter": site,
        "displayUrlCSMHelpSeeker": site,
        "displayUrlConfluence": site,
        "version": "1001.0.0-SNAPSHOT",
        "versionNumbers": [1001, 0, 0],
        "deploymentType": "Cloud",
        "buildNumber": 100294,
        "buildDate": synth.jira_datetime(ts - 86400),
        "serverTime": synth.jira_datetime(ts),
        "scmInfo": hashlib.sha1(b"serverInfo").hexdigest(),
        "serverTitle": "Jira",
        "defaultLocale": {"locale": "en_US"},
        "serverTimeZone": "Etc/UTC",
    }
    if _jira_caller(request).is_anonymous:
        del body["serverTime"]
    return body


def _reachable_projects(conn, ids) -> list:
    """The projects the caller can reach, as container rows.

    A project is listed when the caller can see an issue in it. Backlot's ACL grants per document
    rather than per project, so there is nothing else to read "can browse this project" off.

    Measured for the ANONYMOUS caller, on 2026-09-04: `project/search` answers 200 with an empty
    `values` on a site whose projects are all private and with the public ones on a site that has
    them (ecosystem.atlassian.net). The same rule is applied to a scoped caller, which is NOT
    measured — real Jira lists a project by its browse permission, and a project can carry one while
    showing the caller no issue, so a listing there can hold a project this one drops. Measuring it
    needs two accounts and a per-project permission scheme on a live site. What the rule does rule
    out is the unfiltered listing, which handed every project to a caller who can open nothing in
    any of them.
    """
    rows = store.list_containers(conn, "jira")
    if ids is None:
        return rows
    return [r for r in rows if store.has_visible_document(conn, "jira", r["name"], ids)]


# The fields `project/search` sorts by, in the order its 400 names them (Jira Cloud, 2026-10-16).
_JIRA_PROJECT_ORDER_FIELDS = (
    "name",
    "key",
    "owner",
    "category",
    "issueCount",
    "lastIssueUpdatedTime",
    "archivedDate",
    "deletedDate",
)
_JIRA_PROJECT_ORDER_LOWER = frozenset(name.lower() for name in _JIRA_PROJECT_ORDER_FIELDS)
# The four characters past ASCII that Java's `equalsIgnoreCase` takes for an ASCII letter.
_JAVA_ASCII_CASE_ALIASES = str.maketrans(
    {"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"}
)


def _jira_project_order(raw: str) -> None:
    """Jira's 400 when ``project/search`` ``orderBy`` names no field it sorts by.

    Measured against Jira Cloud on 2026-10-16. Only an empty value is read as no `orderBy`. What
    Java's `String.trim` removes (:data:`_JAVA_TRIMMED`) comes off both ends, then one leading
    ``+`` or ``-``, then the trim again: `%01key` and `-%09key` are 200, `%C2%A0key` and
    `%E2%80%83key` are the 400. The field is compared the way `equalsIgnoreCase` compares, so
    `ıssueCount`, `İssueCount` and `iſsueCount` are 200 and `ißueCount` is the 400. The 400 names
    what is left, which a value holding only a sign or whitespace leaves empty: `-bogus` is named
    `bogus`, `--key` `-key`, and `-` or `%20` the empty string.
    """
    if raw == "":
        return
    field = raw.strip(_JAVA_TRIMMED)
    if field[:1] in ("+", "-"):
        field = field[1:].strip(_JAVA_TRIMMED)
    if field.translate(_JAVA_ASCII_CASE_ALIASES).lower() in _JIRA_PROJECT_ORDER_LOWER:
        return
    allowed = ", ".join(_JIRA_PROJECT_ORDER_FIELDS)
    raise errors_atlassian.AtlassianError(
        400,
        {
            "errorMessages": [
                f"The field to order by should be one of [{allowed}]. Instead, it was: {field}."
            ],
            "errors": {},
        },
    )


# The `projectTypeKey` of every project served here.
_JIRA_PROJECT_TYPE = "software"
# Case-sensitive enum values accepted by Jira Cloud's `GET /rest/api/3/project/search` for `status`
# (comma-separated or repeated) and `action`.
_JIRA_PROJECT_STATUSES = frozenset({"live", "archived", "deleted"})
_JIRA_PROJECT_ACTIONS = frozenset({"view", "browse", "edit", "create"})


def _jira_project_statuses(request: Request) -> set[str] | None:
    """The `status` values ``project/search`` narrows the listing to, or ``None`` when it was sent
    none or a lone empty one; Jira's conversion 400 for a value naming no status.

    Measured against Jira Cloud on 2026-12-02. A lone `status` is a list split at its commas and a
    repeated one a value per entry, each trimmed of what Java's `String.trim` removes
    (:data:`_JAVA_TRIMMED`) and compared in its case. `live`, `live,archived` and `live, archived`
    kept the project, as did `live` with a space or U+0001 in front or a space or U+001F behind and
    `live` beside a second `status` of ` archived`; `archived`, `deleted` and `archived,deleted`
    kept none, and a lone empty value filtered nothing. `LIVE`, `bogus`, ` bogus`, `live` behind a
    no-break space, `live,bogus` and `bogus,` were the 400 naming the value as sent, and `live`
    beside a second `status` of `bogus` or of `live,archived` the 400 naming a Java array. A member
    the trim leaves empty (in `live,`, `,live`, a lone space and `,`, and an empty value or a space
    beside a second `status`) is the empty string in the set, which :func:`jira_project_search`
    answers with real's 500.
    """
    values = request.query_params.getlist("status")
    if not values or values == [""]:
        return None
    members = values[0].split(",") if len(values) == 1 else values
    statuses = {member.strip(_JAVA_TRIMMED) for member in members}
    if statuses - _JIRA_PROJECT_STATUSES - {""}:
        raise errors_atlassian.integer_conversion_failure(_echoed_path(request), "status", values)
    return statuses


def _jira_project_action(request: Request) -> None:
    """Jira's conversion 400 for a ``project/search`` `action` naming no action.

    Measured against Jira Cloud on 2026-12-02. The first `action` is the one read, trimmed of
    :data:`_JAVA_TRIMMED`, compared in its case and not split at its commas: `view`, `browse`,
    `create`, ` browse`, `browse` behind U+0001, and `browse` or ` browse` before a second `action`
    of `bogus` listed the project, and `VIEW`, `Browse`, `bogus`, ` bogus`, `browse` behind a
    no-break space, `browse,view` and `browse,` were the 400 naming the value as sent, as `bogus` or
    `BROWSE` before a second `action` and a space before `bogus` were the 400 naming a Java array.
    An empty first value filters nothing, before `browse` and before `bogus`, and so does a lone
    value the trim leaves empty. `edit` listed no project for the account measured, which is not
    modelled: an `action` that converts keeps the listing here.
    """
    values = request.query_params.getlist("action")
    if not values or values[0] == "" or (len(values) == 1 and not values[0].strip(_JAVA_TRIMMED)):
        return
    if values[0].strip(_JAVA_TRIMMED) not in _JIRA_PROJECT_ACTIONS:
        raise errors_atlassian.integer_conversion_failure(_echoed_path(request), "action", values)


# What `typeKey` trims from each value: the 25 code points of Unicode's White_Space property, each
# of which kept the project on 2026-10-25 in front of `software` and after it, where U+0001,
# U+001C to U+001F, U+007F, U+00AD, U+180E, U+200B and U+FEFF kept none. `str.strip()` would take
# U+001C to U+001F as well.
_JIRA_TYPE_KEY_SPACE = "\t\n\x0b\x0c\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(
    map(chr, range(0x2000, 0x200B))
)


def _jira_project_kept(
    request: Request,
    name: str,
    key: str,
    category: int | None,
    statuses: set[str] | None,
) -> bool:
    """Whether ``project/search`` keeps this project under `query`, `keys`, `typeKey`, the
    ``category`` its `categoryId` converted to and the ``statuses`` its `status` named.

    Measured against Jira Cloud on 2026-10-09 and 2026-10-22, on a site of one project. `query`
    keeps a project whose name or key holds the text, both lower-cased and nothing trimmed: the
    first three letters of the name, a fragment of the key in either case and the name with a
    KELVIN SIGN (U+212A) for its `k` kept that project, where `zzqq`, a space or a tab in front of
    the name's first letters, `bre*` and the key with a LONG S (U+017F) for its `s` kept none.
    `keys` keeps a project whose key is one of the values as sent, so `keys=PA&keys=PB` keeps
    either: the key kept the project, and the key in lower case, with a space in front, `NOPE` and
    `<KEY>,NOPE` kept none. A lone empty `keys=` filters nothing, where `keys=&keys=` kept none.
    `typeKey` is a list split at its commas over every value sent, each trimmed of
    :data:`_JIRA_TYPE_KEY_SPACE` and lower-cased:
    `software`, `Software`, `%20software`, `%C2%A0software`, `software,business` and
    `typeKey=business&typeKey=software` kept the project, `business`, `bogus`, `%01software` and
    `ſoftware` kept none, and an empty value or `,` filtered nothing, all at 200. A project here
    is software and carries no category, so any `categoryId` that converts keeps none
    (`categoryId=99`, `0` and `-1` kept none). Every project here is `live`, so ``statuses`` without
    `live` keeps none.
    """
    query = request.query_params.get("query")
    if query:
        lowered = query.lower()
        if lowered not in name.lower() and lowered not in key.lower():
            return False
    keys = request.query_params.getlist("keys")
    if keys and keys != [""] and key not in keys:
        return False
    types = {
        part.strip(_JIRA_TYPE_KEY_SPACE).lower()
        for value in request.query_params.getlist("typeKey")
        for part in value.split(",")
    }
    if types - {""} and _JIRA_PROJECT_TYPE not in types:
        return False
    if statuses is not None and "live" not in statuses:
        return False
    return category is None


def _jira_listed_project(request: Request, conn, ids, r, key: str, expand: set[str]) -> dict:
    """One project as `project/search` lists it, with the members `expand` names."""
    project_id = _jira_project_id(conn, r["name"])
    # The members real answers for a classic project with no category, in the order it lists
    # them. Measured 2026-12-02 on the 100 projects ecosystem.atlassian.net lists anonymously:
    # every one classic, with this `expand` and an empty `properties` and with no `entityId` or
    # `uuid`, and the 53 with a category adding `projectCategory` after `avatarUrls`. A next-gen
    # project on another site carried `entityId` and `uuid` after `properties` the same day.
    # Each of the 100 had a `self` ending in its `id`.
    #
    # Jira Cloud, `GET /rest/api/3/project/search`, 2026-12-15: each `expand` value adds the
    # member of its name and `url` adds nothing, in the order `expand`, `self`, `id`, `key`,
    # `description`, `lead`, `issueTypes`, `name`, `avatarUrls`, `projectKeys`, `projectCategory`
    # where there is one, `projectTypeKey`, `simplified`, `style`, `isPrivate`, `permissions`,
    # `properties` and `insight`; a project with no issue had `insight` `{"totalIssueCount": 0}`
    # alone. `lead` is not served: the corpus names no project lead.
    project = {
        "expand": "description,lead,issueTypes,url,projectKeys,permissions,insight",
        "self": f"{_site(request)}/rest/api/3/project/{project_id}",
        "id": project_id,
        "key": key,
    }
    if "description" in expand:
        project["description"] = ""
    # Of the issues the caller can see alone: a token lists a project while some of its issues
    # stay hidden, and counting those would disclose them.
    issues = (
        store.list_documents(conn, "jira", r["name"], ids, limit=-1)
        if expand & {"issueTypes", "insight"}
        else []
    )
    if "issueTypes" in expand:
        # Live, the order is the project's issue type scheme's: on a public Jira Cloud site on
        # 2026-12-20, seven of eight projects listed theirs neither by name nor by id. A corpus
        # states no scheme, so the types are by name here.
        types = {t["name"]: t for t in (_issuetype(i["issuetype"], i["key"]) for i in issues)}
        project["issueTypes"] = [types[name] for name in sorted(types)]
    project |= {"name": r["name"], "avatarUrls": synth.avatar_urls("proj:" + key)}
    if "projectKeys" in expand:
        project["projectKeys"] = [key]
    project |= {
        "projectTypeKey": _JIRA_PROJECT_TYPE,
        "simplified": False,
        "style": "classic",
        "isPrivate": False,
    }
    if "permissions" in expand:
        project["permissions"] = {"canEdit": False}
    project["properties"] = {}
    if "insight" in expand:
        project["insight"] = {"totalIssueCount": len(issues)}
        if issues:
            updated = max(_jira_times(i)[1] for i in issues)
            project["insight"]["lastIssueUpdateTime"] = synth.jira_datetime(updated)
    return project


@router.get(
    "/rest/api/3/project/search",
    openapi_extra={
        "parameters": [
            qp("startAt", "integer"),
            qp("maxResults", "integer"),
            qp("query"),
            qp("keys"),
            qp("expand"),
            qp("typeKey"),
            qp("categoryId", "integer"),
            qp("status"),
            qp("action"),
        ]
    },
)
async def jira_project_search(request: Request):
    # Jira Cloud, measured 2026-10-16: integer conversion precedes orderBy;
    # startAt is a long floored at zero, and maxResults is clamped to 1..100.
    start = max(0, _int_param(request, "startAt", 0, width=JAVA_LONG))
    limit = min(100, max(1, _int_param(request, "maxResults", 50)))
    # Converted after `startAt` and `maxResults` and before `orderBy` is read, as real converts it.
    category = _int_param(request, "categoryId", None, width=JAVA_LONG)
    # Then `action`, then `status`, each ahead of `orderBy` (Jira Cloud, 2026-12-02).
    _jira_project_action(request)
    statuses = _jira_project_statuses(request)
    # Converted after `status` (Jira Cloud, 2026-12-03) and before `orderBy` is read (2026-12-02),
    # as real converts it, and read for that refusal alone: the baseline's `nullsLast` entry says
    # why the parameter is a gap.
    _bool_param(request, "nullsLast")
    # Read for the refusal of `_jira_project_order`. The sort itself is not served, so `orderBy`
    # stays undeclared: `qp` is for a parameter Backlot honours, and advertising this one would
    # offer a client an order the listing never applies. `backlot diff --source jira` keeps the gap.
    raw_order = _str_param(request, "orderBy")
    if raw_order is not None:
        _jira_project_order(raw_order)
    if statuses is not None and "" in statuses:
        # After the `orderBy` refusal: `orderBy=name`, `query=zzqq` and `startAt=5` beside
        # `status=live,` left the 500 in place (Jira Cloud, 2026-12-02).
        request.state.answered_5xx = True  # the vendor's own answer, not this server's
        raise errors_atlassian.project_search_empty_status()
    conn = auth.conn(request)
    caller = _jira_caller(request)
    ids = auth.visible_ids(request, caller)
    expand = _jira_expand_tokens(_str_param(request, "expand"))
    kept = [
        (r, key)
        for r in _reachable_projects(conn, ids)
        if _jira_project_kept(
            request, r["name"], key := _project_key(conn, r["name"]), category, statuses
        )
    ]
    total = len(kept)
    # Built for the page alone: an expansion reads the project's issues.
    page = [
        _jira_listed_project(request, conn, ids, r, key, expand)
        for r, key in kept[start : start + limit]
    ]
    answer = {"self": _project_search_link(request, start, limit)}
    if start + len(page) < total:
        answer["nextPage"] = _project_search_link(request, start + limit, limit)
    return answer | {
        "maxResults": limit,
        "startAt": start,
        "total": total,
        "isLast": start + len(page) >= total,
        "values": page,
    }


def _project_search_link(request: Request, start: int, limit: int) -> str:
    """`project/search`'s `self` at ``start``, and its `nextPage` at the page after: every parameter
    the request sent but `startAt` and `maxResults`, each value of a repeated one, by its name and
    value as sent (`a%2Bb`, `a+b`, `b%6Fgus`; a bare `bogus` as `bogus=`, and `=x` as `x=`), then
    `maxResults` and `startAt` as read. Real lists them in the order a `java.util.HashMap` holding
    them in that order iterates: by the bucket each name's `String.hashCode` spreads to, over
    sixteen buckets doubled while the map is more than three quarters full, and in the order put
    within a bucket (`maxResults=1&Zeta=1&alpha=2` links `Zeta=1&maxResults=1&alpha=2&startAt=0`).
    Measured 2026-10-17 on a site of one project and on ecosystem.atlassian.net (100 projects,
    anonymous), where `nextPage` came with every page but the last."""
    params: dict[str, list[str]] = {}
    for piece in request.scope["query_string"].decode("latin-1").split("&"):
        name, _, value = piece.partition("=")
        if not name:
            name, value = value, ""
        if name and name not in ("startAt", "maxResults"):
            params.setdefault(name, []).append(value)
    params["maxResults"], params["startAt"] = [str(limit)], [str(start)]
    capacity = 16
    while len(params) > capacity * 3 // 4:
        capacity *= 2

    def bucket(name: str) -> int:
        code = 0
        for char in name:
            code = (31 * code + ord(char)) & 0xFFFFFFFF
        return (code ^ (code >> 16)) & (capacity - 1)

    query = "&".join(
        f"{name}={value}" for name in sorted(params, key=bucket) for value in params[name]
    )
    return f"{_site(request)}/rest/api/3/project/search?{query}"


def _jira_project_id(conn, container: str) -> str:
    """A project's id: the one `project/search` lists and an issue's `fields.project.id` carries."""
    return str(store.atlassian_container_id(conn, "jira", container))


def _require_project(request: Request, conn, key: str) -> str:
    """The container behind a project key or id the caller can reach, or Jira's own 404 for it.

    An unreachable project is reported as an absent one, the way `issue/{key}` reports an issue
    the caller cannot see.

    The segment is an `id` when it is one to eighteen ASCII digits with no leading zero, and a
    `key` otherwise; the 404 calls it by that word, and an id finds the project
    (:func:`_jira_project_id`) as its key does. Measured against Jira Cloud on 2026-10-14, with and
    without a credential, on `role` and `role/10002`: `1`, `10002` and `999999999999999999` are
    ids; `0`, `007`, `-1`, `1000000000000000000` (nineteen digits, still a Java `long`) and `1２` (a
    full-width `２`) are keys. A credentialled caller got the same answer from a project's id as from
    its key, on `role`, `role/10002` and `POST role/99999`, on 2026-10-14 and 2026-10-15.

    A key is the project's own as written: on 2026-10-17 the key in lower case or with only its
    first letter in upper case, and the project's name in either case, were each the 404 by key,
    with and without a credential, on `role` and `role/10002`.
    """
    ids = auth.visible_ids(request, _jira_caller(request))
    kind = "id" if re.fullmatch(r"[1-9][0-9]{0,17}", key) else "key"
    if kind == "id":
        container = store.atlassian_container_by_id(conn, "jira", key)
    else:
        rows = store.list_containers(conn, "jira")
        container = next((r["name"] for r in rows if _project_key(conn, r["name"]) == key), None)
    # The `ids is None` short-circuit mirrors `github._repo_visible`, where it is load-bearing: a
    # `subtype: repo` record creates a container holding no document, and the admin keeps the repo
    # as soon as that record exists. No Jira record can do that — `project` is required on every
    # one of them and none omits the issue — so here it only keeps the two readers alike.
    if container is not None and (
        ids is None or store.has_visible_document(conn, "jira", container, ids)
    ):
        return container
    raise HTTPException(status_code=404, detail=f"No project could be found with {kind} '{key}'.")


def _require_project_admin(request: Request, conn, key: str) -> str:
    """:func:`_require_project`, then the 401 ``errors.atlassian.not_a_project_admin`` describes,
    for every caller but the admin.

    The 401 comes after the role id's 400 (:func:`_role_id`) and the project's 404, and ahead of
    whatever the role id names: on 2026-10-15 real gave the 400 for `abc`, `0xİ` and a blank id
    ahead of it. Anonymous sees no project here, so it always gets the 404. Where anonymous can see
    the project, real's 401 lists a second message after the one ``not_a_project_admin`` carries,
    `You are not authorized to perform this operation.  Please log in.`, 152 bytes in all: a Jira
    Cloud site whose project `AA` is public answered it on `role` and `role/10002` by the key and by
    the id, and on `role/99999` by the key, on 2026-10-16.
    """
    container = _require_project(request, conn, key)
    if not _jira_caller(request).is_admin:
        raise errors_atlassian.not_a_project_admin(quote(_site(request), safe=""))
    return container


#: The id of the one role a project has here.
_JIRA_ROLE = 10002

#: The one role's description, this server's own: the vendor's document gives "A project role that
#: represents developers in a project" for its `Developers`, and a site's roles are its own.
_JIRA_ROLE_DESCRIPTION = "A project role that represents users in a project"


def _jira_role_link(request: Request, container: str) -> str:
    """The one role's `self`, by the project's id where the vendor's document shows its key, however
    the request names the project. Measured with an administrator's credential for a project keyed
    `SCRUM`: real's role list linked `…/project/10000/role/10005` on 2026-10-14, and its read of
    `project/SCRUM/role/10005` gave that same `self` on 2026-10-16."""
    pid = _jira_project_id(auth.conn(request), container)
    return f"{_site(request)}/rest/api/3/project/{pid}/role/{_JIRA_ROLE}"


@router.get("/rest/api/3/project/{key}/role")
async def jira_project_roles(key: str, request: Request):
    container = _require_project_admin(request, auth.conn(request), key)
    return {"Users": _jira_role_link(request, container)}


def _java_digit(ch: str, radix: int) -> int | None:
    """``ch`` as Java's `Character.digit` reads it in ``radix``: a decimal digit of any script in
    the Basic Multilingual Plane (`١`, `１`), and in hexadecimal `a` to `f` in either case,
    full-width ones included (`Ａ`); a character past U+FFFF is two `char`s to Java, neither of them
    a digit."""
    if ord(ch) > 0xFFFF:
        return None
    decimal = unicodedata.decimal(ch, None)
    if decimal is not None:
        return decimal
    for first in ("a", "A", "\uff41", "\uff21"):
        if radix == 16 and ord(first) <= ord(ch) <= ord(first) + 5:
            return ord(ch) - ord(first) + 10
    return None


def _java_long(raw: str, width: tuple[int, int] = (-(2**63), 2**63 - 1)) -> int | None:
    """``raw`` as Spring's `NumberUtils.parseNumber` reads it into a Java integer of ``width``, or
    None where it throws: whitespace removed (``errors.atlassian.strip_java_whitespace``), then
    hexadecimal after `0x`, `0X` or `#` with an optional `-` in front, otherwise decimal with an
    optional sign, each digit as :func:`_java_digit` reads it, within ``width``. Measured on
    `project/{key}/role/{id}` 2026-10-13: `-%231`, `0x１` and a 1 behind 4400 zeros read, `+0x1`
    and `0x-1` do not."""
    text = errors_atlassian.strip_java_whitespace(raw)
    negative = text.startswith("-")
    rest = text[1:] if negative else text
    if rest.startswith(("0x", "0X", "#")):
        radix, digits = 16, rest[1:] if rest.startswith("#") else rest[2:]
    else:
        radix, digits = 10, (text[1:] if text.startswith(("+", "-")) else text)
    if not digits:
        return None
    value = 0
    for ch in digits:
        digit = _java_digit(ch, radix)
        if digit is None:
            return None
        value = value * radix + digit
        if value > -width[0]:
            return None
    value = -value if negative else value
    return value if width[0] <= value <= width[1] else None


def _parse_long(raw: str) -> int | None:
    """``raw`` as Java's `Long.parseLong` reads it, or None where it throws: an optional sign, then
    decimal digits as :func:`_java_digit` reads them, within a `long`. Nothing is trimmed and there
    is no hexadecimal, unlike :func:`_java_long`."""
    negative = raw.startswith("-")
    digits = raw[1:] if raw[:1] in ("+", "-") else raw
    if not digits:
        return None
    value = 0
    for ch in digits:
        digit = _java_digit(ch, 10)
        if digit is None:
            return None
        value = value * 10 + digit
    value = -value if negative else value
    return value if -(2**63) <= value < 2**63 else None


def _content_id(raw: str) -> tuple[int, bool]:
    """The ``content_id`` path variable as Confluence's `ContentId` reads it, and whether it was
    sent as an attachment's, or the 400 it answers.

    An id is :func:`_parse_long` of the value, or of what follows a leading `att`, which marks an
    attachment's (:func:`backlot.errors.atlassian.content_not_found` says what that changes).
    Measured on Confluence Cloud, 2026-10-16 and 2026-10-21: `05`, `٥` and `att5` are 5, and
    `0x10`, a space beside the digits, `Att5` and `attabc` are the 400.

    Every route under `content/{id}` reads it in its body rather than declaring it in the
    signature: Spring converts the path variable after the credential's 403 and before the route's
    own parameter refusals (`content/abc/child/page?limit=abc`, `?limit=-1` and
    `content/abc/label?prefix=bogus` are this 400), and a declared type is checked before the
    route runs.
    """
    attachment = raw.startswith("att")
    content_id = _parse_long(raw[3:] if attachment else raw)
    if content_id is None:
        raise errors_atlassian.content_id_not_convertible(raw)
    return content_id, attachment


def _linked_id(raw: str) -> str:
    """The ``content_id`` path variable, which arrives with its escapes decoded, as `child/page`,
    `child/comment`, `child/attachment` and `label` name it in `self`, `next` and `prev`: each digit
    outside ASCII as its UTF-8 escapes in upper case, and `att`, a `+` and ASCII digits as
    themselves. Measured on Confluence Cloud on 2026-10-21 with Arabic-Indic digits and on
    2026-11-12 with Arabic-Indic and fullwidth digits."""
    return quote(raw, safe="+")


def _role_id(request: Request, raw: str) -> int:
    """A project role's id as real reads it (:func:`_java_long`), or the 400 it answers: one naming
    the variable as missing where removing the whitespace leaves nothing
    (``errors.atlassian.missing_path_variable``) and one naming the value it could not convert
    otherwise. Real answers either ahead of the project's 404 and, on a write, behind its 415, for
    every caller (2026-10-13)."""
    if errors_atlassian.strip_java_whitespace(raw) == "":
        raise errors_atlassian.missing_path_variable(_echoed_path(request), "id")
    role = _java_long(raw)
    if role is None:
        raise errors_atlassian.integer_conversion_failure(_echoed_path(request), "id", [raw])
    return role


@router.get("/rest/api/3/project/{key}/role/{role_id}")
async def jira_project_role(
    key: str, request: Request, role_id: str = PathParameter(json_schema_extra={"type": "integer"})
):
    """One project role, its id read as :func:`_role_id` reads it; the schema still declares the
    integer the vendor's document does. An id other than :data:`_JIRA_ROLE` names no role of the
    project (``errors.atlassian.no_such_role``).

    The role carries the six members real's did for an administrator on 2026-10-14: `self`
    (:func:`_jira_role_link`), `name`, `id`, `description`, `actors` and a `scope` naming the
    project by its id alone. An actor's `id` counts up from 10000, as real's user actors' did
    (10000, 10002, …); here it is the member's place in the role."""
    role = _role_id(request, role_id)
    conn = auth.conn(request)
    container = _require_project_admin(request, conn, key)
    if role != _JIRA_ROLE:
        raise errors_atlassian.no_such_role()
    members = store.group_members(conn, store.get_container(conn, "jira", container)["group_id"])
    actors = [
        {
            "id": 10000 + n,
            "displayName": m["display_name"],
            "type": "atlassian-user-role-actor",
            "actorUser": {"accountId": synth.atlassian_account_id(m["email"])},
        }
        for n, m in enumerate(members)
    ]
    return {
        "self": _jira_role_link(request, container),
        "name": "Users",
        "id": role,
        "description": _JIRA_ROLE_DESCRIPTION,
        "actors": actors,
        "scope": {"type": "PROJECT", "project": {"id": _jira_project_id(conn, container)}},
    }


# The `SearchAndReconcileRequestBean` fields real's POST form accepts, measured 2026-09-18 against
# Jira Cloud (`failFast` 2026-10-12): `fields`, `fieldsByKeys`, `failFast`, `expand`, `properties`
# and `reconcileIssues` are all read without a refusal, alongside the three Backlot itself acts on.
# Backlot implements `fields` (it narrows the issues served, Jira Cloud 2026-11-28) and none of
# the other five, the same gap `_P_EXPAND`'s comment notes for the comment read, but they must
# stay off the unknown-property refusal below or that refusal would catch a client using them.
_JIRA_SEARCH_BODY_KEYS = frozenset(
    {
        "jql",
        "maxResults",
        "nextPageToken",
        "fields",
        "fieldsByKeys",
        "failFast",
        "expand",
        "properties",
        "reconcileIssues",
    }
)
# search/jql's own maxResults range on both methods; see errors_atlassian.max_results_out_of_range
# for the measurement. Unlike a type-conversion failure, this range is not either parser's (Jackson
# reads the body, Spring binds the query string) — it belongs to the operation itself, which is why
# it applies identically to both placements.
_JIRA_SEARCH_MAX_RESULTS_RANGE = (1, 5000)


def _jira_max_results_was_sent(request: Request) -> bool:
    """Whether the GET form's `maxResults` is one real would attempt to convert at all, mirroring
    the cases :func:`_int_param` itself folds into "absent": no parameter, an empty value, or one
    that is whitespace after Java's own whitespace stripping. `jira_search` uses this to keep
    Backlot's own default — never something the caller sent — off the 1-5000 range check: a
    deployment's `default_page_size` is not a value the vendor ever validated.
    """
    values = request.query_params.getlist("maxResults")
    if not values or values[0] == "":
        return False
    return errors_atlassian.strip_java_whitespace(values[0]) != ""


def _jira_search_max_results(value) -> int:
    """A POST body's `maxResults`, once the caller has established the key is present, coerced the
    way Jackson coerces it into the bean's int field. Presence, not this function, is what decides
    whether the 1-5000 range in :data:`_JIRA_SEARCH_MAX_RESULTS_RANGE` applies at all — see
    :func:`_jira_max_results_was_sent` for why the GET form needs its own version of that same
    question.

    A JSON `null` is NOT absence here as it is for `jql`'s own null handling in this endpoint:
    Jackson reads a null int field as `0`, which then fails the range check like any other
    out-of-bounds value (measured 2026-09-18, `{"maxResults": null}` draws the same refusal as
    `{"maxResults": 0}`).

    A digit string and a float are read fine — `"5"` as `5`, `1.5` truncated to `1` — where a
    non-numeral string and a boolean are refused with the body-wide sentence a body Jackson cannot
    deserialize at all gets (:data:`errors_atlassian.BODY_NOT_AN_OBJECT`): `bool` is checked before
    `int`/`float` because Python's `int` is their common base class.

    A number must also fit the bean's Java `int`. 2147483647 and -2147483648 bind and reach the
    1-5000 range check, where 2147483648, -2147483649, 2147483647.5, -2147483648.5 and the infinite
    float `1e400` reads as are the body-wide sentence (measured 2026-10-06, the fractions
    2026-10-09). A float is compared with the bounds before it is truncated, since
    `int(2147483647.5)` is in range.
    """
    if isinstance(value, bool):
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        n = value
    elif isinstance(value, str):
        try:
            n = int(value)
        except ValueError:
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT) from None
    else:
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
    if not -(2**31) <= n <= 2**31 - 1:
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
    return int(n)


_JIRA_BOOLEAN_TEXTS = frozenset({"", "null", "true", "True", "TRUE", "false", "False", "FALSE"})


def _jira_bean_boolean_ok(value) -> bool:
    """Whether a `fieldsByKeys` or a `failFast` binds to the bean's boolean. Jira Cloud bound
    `fieldsByKeys` this way on 2026-10-10 and 2026-10-11, and the two alike, value for value, on
    2026-10-13. `null`, a boolean and any integer bind. A string binds when, trimmed (see
    :data:`_JAVA_TRIMMED`), it is empty, `null`, or `true` or `false` in lower, title or upper case:
    `" TRUE "`, `"False"`, `""` and `"null"` bind, where `"tRuE"`, `"NULL"`, `"1"`, `"yes"` and a
    `true` behind a no-break space do not. A float, a list and an object do not bind.
    """
    if value is None or isinstance(value, int):
        return True
    if isinstance(value, str):
        return value.strip(_JAVA_TRIMMED) in _JIRA_BOOLEAN_TEXTS
    return False


def _jira_reconcile_issue_ok(value) -> bool:
    """Whether one `reconcileIssues` element binds to the bean's Java `Long`, as measured against
    Jira Cloud on 2026-10-10 and 2026-10-11. A null binds, as a null `Long`, where a bare null
    `reconcileIssues` does not (see `jira_search`). An integer binds from -2**63 up to 2**63 - 1. A
    float binds from -2**63 up to 2**63, both ends included, and is truncated: `1.5`, `9.2e18` and
    `9223372036854775807.0` (2**63 as a double) bind, where `9.3e18`, `1e19` and the next double
    past either end do not. A string binds when, trimmed (see :data:`_JAVA_TRIMMED`), it is empty,
    `null`, or at most 1000 characters of a sign and decimal digits, in any script up to U+FFFF,
    naming an integer in range: `" 1"`, `"+1"`, `"٥"` and a `1` behind 999 zeros bind, where
    `"1.5"`, `"1_000"`, `"0x10"`, `"𝟓"`, a `1` behind 1000 zeros and a `1` behind a no-break space
    do not. A boolean, a list and an object do not bind.
    """
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return -(2**63) <= value <= 2**63
    if isinstance(value, str):
        text = value.strip(_JAVA_TRIMMED)
        if text in ("", "null"):
            return True
        if len(text) > 1000 or not re.fullmatch(r"[+-]?\d+", text) or max(map(ord, text)) > 0xFFFF:
            return False
        value = int(text)
    return isinstance(value, int) and -(2**63) <= value < 2**63


@router.api_route(
    "/rest/api/2/search/jql",
    methods=["GET", "POST"],  # atlassian-python-api uses v2
    response_model=JiraSearchResult,
    openapi_extra=_X_JIRA_SEARCH,
)
@router.api_route(
    "/rest/api/3/search/jql",
    methods=["GET", "POST"],
    response_model=JiraSearchResult,
    openapi_extra=_X_JIRA_SEARCH,
)
async def jira_search(request: Request):
    conn = auth.conn(request)
    caller = _jira_caller(request)
    ids = auth.visible_ids(request, caller)
    default_size = get_settings().default_page_size
    if request.method == "POST":
        body = await _jira_search_body(request)
        if not _JIRA_SEARCH_BODY_KEYS.issuperset(body):
            # The body deserializes into a fixed bean, and a property it does not declare is a
            # failure, not surplus (measured 2026-09-18, `{"bogus": 1}` and `{"startAt": 0}` —
            # `startAt` belongs to the older `search` operation, not this one). Same sentence a
            # body Jackson cannot deserialize at all gets, below.
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        raw_jql = body.get("jql")
        raw_token = body.get("nextPageToken")
        if isinstance(raw_jql, (list, dict)) or isinstance(raw_token, (list, dict)):
            # Measured 2026-09-18 on both fields: a `jql` or `nextPageToken` shaped as a list or an
            # object is the same refusal as an unknown field, where a scalar (a number, a bool)
            # instead reaches its own handling below: the JQL parser for `jql`, where `{"jql": 1}`
            # is the parse error for a field with no operator (2026-11-23), and the token decoder
            # for `nextPageToken`.
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        raw_fields = body.get("fields")
        if raw_fields is not None and (
            not isinstance(raw_fields, list)
            or any(isinstance(field, (list, dict)) for field in raw_fields)
        ):
            # `fields` is declared by the request bean and Backlot applies it: a list of scalars
            # is served (`["id"]`, `[1]`, `[null]`, `[true]`), while an object, a bare string, a
            # nested list or a list holding an object is a body-wide invalid-payload refusal
            # (measured 2026-10-06; the lists of scalars and the bare string 2026-10-09).
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        # A scalar is its own spelling as a field name (`[1]`, `[null]`, `[true]` were all
        # served, and none of those spellings names a field), and an empty list is the
        # parameter unsent.
        search_fields = None
        if raw_fields is not None:
            search_fields = [
                token for token in (str(field).strip(" \t") for field in raw_fields) if token
            ] or None
        # The other five members Backlot does not act on still have their values bound by the bean
        # (measured 2026-10-10 and 2026-10-11, `failFast` 2026-10-13): `expand` takes a scalar,
        # `properties` a list of scalars, `reconcileIssues` a list of what
        # `_jira_reconcile_issue_ok` accepts, and `fieldsByKeys` and `failFast` what
        # `_jira_bean_boolean_ok` accepts. Anything else is the body-wide refusal, which real gives
        # ahead of the 500s a null `properties` element and a null `reconcileIssues` draw further
        # down.
        if isinstance(body.get("expand"), (list, dict)):
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        if not _jira_bean_boolean_ok(body.get("fieldsByKeys")):
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        if not _jira_bean_boolean_ok(body.get("failFast")):
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        raw_properties = body.get("properties")
        if raw_properties is not None and (
            not isinstance(raw_properties, list)
            or any(isinstance(prop, (list, dict)) for prop in raw_properties)
        ):
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        raw_reconcile = body.get("reconcileIssues")
        if raw_reconcile is not None and (
            not isinstance(raw_reconcile, list)
            or not all(_jira_reconcile_issue_ok(issue) for issue in raw_reconcile)
        ):
            raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
        # A JSON null is the parameter unsent, not the string "None": real answers
        # `{"jql": null}` with the same unbounded-JQL refusal it gives `{}` (measured 2026-09-16).
        jql = "" if raw_jql is None else str(raw_jql)
        raw_expand = body.get("expand")
        search_expand = "" if raw_expand is None else str(raw_expand)
        max_results_sent = "maxResults" in body
        limit = _jira_search_max_results(body["maxResults"]) if max_results_sent else default_size
        if raw_properties is not None and None in raw_properties:
            # Real answers this after the binding refusals above (measured beside `maxResults`,
            # `reconcileIssues`, `expand`, `jql` and an unknown member) and ahead of every refusal
            # below (measured 2026-10-11).
            raise errors_atlassian.properties_null_element(raw_properties.index(None))
        token = raw_token
        reconcile_null = "reconcileIssues" in body and raw_reconcile is None
        reconcile_count = len(raw_reconcile) if isinstance(raw_reconcile, list) else 0
    else:
        jql = _str_param(request, "jql") or ""
        search_expand = _str_param(request, "expand", "") or ""
        search_fields = _jira_fields_tokens(_str_param(request, "fields"))
        max_results_sent = _jira_max_results_was_sent(request)
        limit = _int_param(request, "maxResults", default_size)
        # Each conversion is refused ahead of the page token, the range and the unbounded JQL:
        # `maxResults` first, then `fieldsByKeys`, then `failFast`, then `reconcileIssues`,
        # whichever order the query sends them in (measured 2026-10-12).
        _bool_param(request, "fieldsByKeys")
        _bool_param(request, "failFast")
        _jira_long_list_param(request, "reconcileIssues")
        token = _str_param(request, "nextPageToken")
        reconcile_null = False
        reconcile_count = len(request.query_params.getlist("reconcileIssues"))
    # An undecodable token is refused before the project clause is resolved (measured
    # 2026-09-16; see test_jira_search_refuses_a_page_token_it_cannot_decode).
    offset = decode_cursor_or_none(None if token is None else str(token), bind=jql)
    if offset is None:
        # A token is bound to the `jql` that minted it, as spelt: real refused one for another
        # `jql`, for the minting `jql` with `ORDER BY` added or its spaces doubled, and by POST with
        # another `jql`, and served it for the minting `jql` with another `maxResults` and by POST
        # (Jira Cloud, 2026-11-28). Real worded that refusal as the one `BOGUS` draws and gave it
        # ahead of an out-of-range `maxResults`, an empty `jql`, one that is only an `ORDER BY`, a
        # parse error and an unresolved project (2026-12-01).
        raise errors_atlassian.bad_page_token()
    if reconcile_count > 50:
        # Real counts every value it was sent, a blank one on GET and a null element on POST
        # included, and answers this after the page token and ahead of the range and the unbounded
        # JQL (measured 2026-10-12, the null elements 2026-10-13).
        raise errors_atlassian.reconcile_issues_too_many()
    if max_results_sent and not (
        _JIRA_SEARCH_MAX_RESULTS_RANGE[0] <= limit <= _JIRA_SEARCH_MAX_RESULTS_RANGE[1]
    ):
        # Checked after the page token and before the unbounded-JQL refusal, both measured too
        # (2026-09-18).
        raise errors_atlassian.max_results_out_of_range()
    # No `jql` at all (measured 2026-09-16) is refused rather than answered as the unfiltered
    # corpus.
    if not jql.strip():
        raise errors_atlassian.unbounded_jql()
    try:
        parser = _JqlParser(jql)
        order_by = parser.parse()
    except _JqlTooDeep:
        # A `jql` nested past the depth real's parser answers with a 500 (see `_JqlParser`).
        raise errors_atlassian.jql_stack_overflow()
    except _JqlParseError as exc:
        # A `jql` Jira's parser cannot parse is its 400 naming what the parser expected, not
        # the unbounded refusal below: the parser runs first, so an `ORDER BY` with no field
        # or with junk after it is this 400, while one that parses still draws the refusal.
        raise errors_atlassian.jql_parse_error(str(exc))
    # One with nothing before its `ORDER BY` (measured 2026-11-21 and 2026-11-22) is refused
    # rather than answered as the unfiltered corpus: the requests real refused with this on Jira
    # Cloud, and those it served beside them, are rows of test_jira_search_reads_a_jql_as_real_does.
    if re.match(r"[ \t\n\r]*order[ \t\n\r]+by\b", jql, flags=re.IGNORECASE | re.ASCII):
        raise errors_atlassian.unbounded_jql()
    if reconcile_null:
        # Real answers this after the page token, the range and the JQL, and before it looks up
        # the project (measured 2026-10-11).
        raise errors_atlassian.reconcile_issues_null()
    known = cache(lambda: _jira_known_users(conn, caller))
    if _jql_needs_tree(parser):
        projects, term = None, None
        tests = [_jql_tree_test(conn, parser, caller, request, ids, known)]
    else:
        projects = _project_from_jql(conn, jql, request)
        term = _text_from_jql(jql)
        tests = _jql_tests(jql, conn, caller, ids, known)
    if projects is not None and not projects:
        # the project clauses keep no project: strict 0 matches, not the unfiltered corpus.
        return {"issues": [], "isLast": True}
    # One project is scoped in the query; several are kept from the whole match set below.
    container = next(iter(projects)) if projects and len(projects) == 1 else None
    if projects and len(projects) > 1:
        tests.append(lambda row: row["project"] in projects)
    if tests:
        # A clause read into one of `tests` narrows the full match set before pagination so the
        # cursor counts only issues the search keeps.
        if term:
            matched = store.search_documents(
                conn, term, "jira", ids, limit=None, container=container, jira_order=order_by
            )
        else:
            matched = store.list_documents(
                conn, "jira", container, ids, limit=-1, jira_order=order_by
            )
        kept = [row for row in matched if all(test(row) for test in tests)]
        total = len(kept)
        rows = kept[offset : offset + limit]
    elif term:  # text ~ / summary ~ / description ~ → full-text search (FTS), scoped to project
        total = store.count_search(conn, term, "jira", ids, container=container)
        rows = store.search_documents(
            conn,
            term,
            "jira",
            ids,
            limit=limit,
            offset=offset,
            container=container,
            jira_order=order_by,
        )
    else:
        total = store.count_documents(conn, "jira", container, ids)
        rows = store.list_documents(
            conn, "jira", container, ids, limit=limit, offset=offset, jira_order=order_by
        )
    issues = [
        _jira_issue(conn, request, r, fields_only=True, fields_request=search_fields) for r in rows
    ]
    token = next_page_token(offset, len(rows), total, bind=jql)
    page = {"issues": issues, "isLast": token is None}
    expand_tokens = _jira_expand_tokens(search_expand)
    if issues:  # Jira Cloud serves neither map on a page with no issues (2026-12-03).
        # The maps cover the fields the page serves, which are none when no `fields` was sent
        # (the issues are the id alone then) or when the names it named match nothing.
        served_fields = issues[0].get("fields", {})
        if "names" in expand_tokens:
            page["names"] = _jira_expand_names(served_fields)
        if "schema" in expand_tokens:
            page["schema"] = _jira_expand_schema(served_fields)
    if token:
        page["nextPageToken"] = token
    return page


@router.get(
    "/rest/api/2/issue/{key}",  # atlassian-python-api uses v2 for issue fetch
    response_model=JiraIssue,
    openapi_extra=_P_ISSUE,
)
@router.get("/rest/api/3/issue/{key}", response_model=JiraIssue, openapi_extra=_P_ISSUE)
async def jira_get_issue(key: str, request: Request):
    # Jira Cloud GET issue validates the flags before looking up the issue, including with
    # no credential. Both API versions reject a lone empty value and use this priority
    # regardless of query order (2026-11-29).
    for name in ("fieldsByKeys", "updateHistory", "failFast"):
        _bool_param(request, name, empty_as_default=False)
    conn = auth.conn(request)
    row = _require_issue(request, conn, key)
    return _jira_issue(
        conn,
        request,
        row,
        expand=_str_param(request, "expand", ""),
        fields_request=_jira_fields_tokens(_str_param(request, "fields")),
    )


@router.get(
    "/rest/api/2/issue/{key}/comment",
    response_model=JiraComments,
    openapi_extra=_P_JIRA_COMMENTS,
)
@router.get(
    "/rest/api/3/issue/{key}/comment",
    response_model=JiraComments,
    openapi_extra=_P_JIRA_COMMENTS,
)
async def jira_issue_comments(key: str, request: Request):
    """One PAGE of an issue's comments.

    `total` counts the whole collection while `startAt` and `maxResults` describe the slice, which
    is what makes the envelope a page rather than a restatement of its own length.

    Ordering is by `orderBy`, which real Jira accepts as `created` with an optional single leading
    `+`/`-`, case-insensitively and ignoring whitespace — see :func:`_jira_order_desc` — and
    answers 400 for anything else. Reproduced, because accepting one silently would serve corpus
    order to a client that asked for something else with nothing in the response to say the sort
    was dropped — and would pass here while failing against Jira. Its sentence is the one
    :func:`_jira_order_desc` writes.
    """
    # BEFORE the issue is resolved. Measured 2026-09-10: a bad `orderBy` on a key that does
    # not exist is 400 on real Jira where the same key without the parameter is 404, so the
    # parameter is checked first. It separates nothing a caller could not already tell — the
    # 400 is identical for a key that exists, one hidden from the caller, and one that never
    # existed.
    #
    # An ABSENT `orderBy` is "not asked" and leaves the corpus's own order alone. What real Jira
    # returns without one is not established: its REST intro says responses are "listed in
    # ascending order by default", but that is a general statement its own operations contradict
    # (project classification: "If not provided, values will not be sorted"), and the site
    # available for measuring had no issue carrying a comment. Sorting on that would be picking a
    # default, not reproducing one.
    #
    # The integers are read here too, and BEFORE `orderBy`, because the binder outranks both. All
    # measured 2026-09-15: `?maxResults=abc` on a key that does not exist is the conversion 400
    # where the same key alone is 404; `?maxResults=abc&orderBy=bogus` is the conversion 400 in
    # either query order; and `?startAt=abc&maxResults=xyz` names `startAt` in either order, which
    # is the handler signature's order rather than the URL's, so `startAt` is read first.
    #
    # `startAt` is the one parameter measured to take a Java LONG rather than an int.
    start = max(0, _int_param(request, "startAt", 0, width=JAVA_LONG))
    limit = min(
        _JIRA_COMMENT_PAGE_MAX,
        max(1, _int_param(request, "maxResults", _JIRA_COMMENT_PAGE_MAX)),
    )
    raw_order = _str_param(request, "orderBy")
    desc = _jira_order_desc(raw_order) if raw_order is not None else None

    conn = auth.conn(request)
    row = _require_issue(request, conn, key)

    cs = store.doc_comments(conn, "jira", row["key"])
    if desc is not None:
        # Sorted for BOTH directions, not only the descending one: `store.doc_comments` orders by
        # `seq`, the comment's position in the corpus record, and a corpus is free to list
        # comments in an order its own timestamps contradict. Passing those rows through for
        # `created` would accept the parameter and apply nothing.
        #
        # The whole collection, before the slice below — sorting a page instead would answer
        # correctly only while `startAt` is 0.
        #
        # `seq` breaks a tie, so two comments written in the same second keep a stable order
        # instead of one that depends on the rows coming back the same way twice.
        cs = sorted(cs, key=lambda c: (c["created_ts"], c["seq"]), reverse=desc)
    api = _jira_api(request)
    return {
        "startAt": start,
        "maxResults": limit,
        "total": len(cs),
        "comments": [_jira_comment(c, api, row["numeric_id"]) for c in cs[start : start + limit]],
    }


#: The four default link types, by id: name, inward and outward. Measured on Jira Cloud on
#: 2026-10-09; this is that default set, not a site's customized one.
_JIRA_LINK_TYPES = {
    "10000": ("Blocks", "is blocked by", "blocks"),
    "10001": ("Cloners", "is cloned by", "clones"),
    "10002": ("Duplicate", "is duplicated by", "duplicates"),
    "10003": ("Relates", "relates to", "relates to"),
}


def _jira_link_type(request: Request, type_id: str) -> dict:
    """One link type, members in real's order, its `self` under the mount the request came in on:
    `/rest/api/2/` from the v2 list, measured 2026-10-15."""
    name, inward, outward = _JIRA_LINK_TYPES[type_id]
    return {
        "id": type_id,
        "name": name,
        "inward": inward,
        "outward": outward,
        "self": f"{_jira_api(request)}/issueLinkType/{type_id}",
    }


@router.get("/rest/api/2/issueLinkType")
@router.get("/rest/api/3/issueLinkType")
async def jira_link_types(request: Request):
    """Every link type to a caller whose credential resolves, and none to a caller with no
    credential, a failed pair or an unknown scheme, as a site whose anonymous caller sees no project
    answers (Jira Cloud: `/3` on 2026-10-15, `/2` and `/3` on 2026-11-23). A site with public
    projects lists its types to a caller with no credential (Jira Cloud, 2026-10-15); Backlot's
    anonymous caller sees no project, so it answers as the first site does."""
    if _jira_caller(request).is_anonymous:
        return {"issueLinkTypes": []}
    return {"issueLinkTypes": [_jira_link_type(request, i) for i in _JIRA_LINK_TYPES]}


@router.get("/rest/api/2/issueLinkType/{type_id}")
@router.get("/rest/api/3/issueLinkType/{type_id}")
async def jira_link_type(type_id: str, request: Request):
    """One link type, the URL each listed type's `self` names, its id read as :func:`_parse_long`
    reads it (Jira Cloud, `/3` on 2026-10-15, `/2` and `/3` on 2026-11-23). An id it cannot read is
    ``errors.atlassian.invalid_link_type_id`` from every caller, and one that names no type, or is
    asked for by a caller :func:`jira_link_types` lists none to, is
    ``errors.atlassian.no_such_link_type``. Each names the id as sent."""
    type_long = _parse_long(type_id)
    if type_long is None:
        raise errors_atlassian.invalid_link_type_id(type_id)
    canonical = str(type_long)
    if _jira_caller(request).is_anonymous or canonical not in _JIRA_LINK_TYPES:
        raise errors_atlassian.no_such_link_type(type_id)
    return _jira_link_type(request, canonical)


# The standard system fields, used by clients (e.g. mcp-atlassian) for field/epic discovery.
_JIRA_FIELDS = [
    {
        "id": "summary",
        "key": "summary",
        "name": "Summary",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "string", "system": "summary"},
    },
    {
        "id": "description",
        "key": "description",
        "name": "Description",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "string", "system": "description"},
    },
    {
        "id": "status",
        "key": "status",
        "name": "Status",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "status", "system": "status"},
    },
    {
        "id": "issuetype",
        "key": "issuetype",
        "name": "Issue Type",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "issuetype", "system": "issuetype"},
    },
    {
        "id": "priority",
        "key": "priority",
        "name": "Priority",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "priority", "system": "priority"},
    },
    {
        "id": "labels",
        "key": "labels",
        "name": "Labels",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "array", "items": "string", "system": "labels"},
    },
    {
        "id": "assignee",
        "key": "assignee",
        "name": "Assignee",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "user", "system": "assignee"},
    },
    {
        "id": "reporter",
        "key": "reporter",
        "name": "Reporter",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "user", "system": "reporter"},
    },
    {
        "id": "created",
        "key": "created",
        "name": "Created",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "datetime", "system": "created"},
    },
    {
        "id": "updated",
        "key": "updated",
        "name": "Updated",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "datetime", "system": "updated"},
    },
    {
        "id": "project",
        "key": "project",
        "name": "Project",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "project", "system": "project"},
    },
    {
        "id": "comment",
        "key": "comment",
        "name": "Comment",
        "custom": False,
        "navigable": False,
        "searchable": True,
        "schema": {"type": "comments-page", "system": "comment"},
    },
    {
        "id": "issuelinks",
        "key": "issuelinks",
        "name": "Linked Issues",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "array", "items": "issuelinks", "system": "issuelinks"},
    },
    {
        "id": "parent",
        "key": "parent",
        "name": "Parent",
        "custom": False,
        "navigable": True,
        "searchable": True,
    },
    {
        "id": "subtasks",
        "key": "subtasks",
        "name": "Sub-tasks",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "array", "items": "issuelinks", "system": "subtasks"},
    },
    # The other 29 system fields of a Jira Cloud site, as `GET /rest/api/3/field` and
    # `GET /rest/api/2/field` listed them on 2026-11-28 (both answered the same 44 system fields).
    # `issuekey` and `thumbnail` had no `schema` member on either version (measured 2026-12-01).
    {
        "id": "aggregateprogress",
        "key": "aggregateprogress",
        "name": "Σ Progress",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "progress", "system": "aggregateprogress"},
    },
    {
        "id": "aggregatetimeestimate",
        "key": "aggregatetimeestimate",
        "name": "Σ Remaining Estimate",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "aggregatetimeestimate"},
    },
    {
        "id": "aggregatetimeoriginalestimate",
        "key": "aggregatetimeoriginalestimate",
        "name": "Σ Original Estimate",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "aggregatetimeoriginalestimate"},
    },
    {
        "id": "aggregatetimespent",
        "key": "aggregatetimespent",
        "name": "Σ Time Spent",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "aggregatetimespent"},
    },
    {
        "id": "attachment",
        "key": "attachment",
        "name": "Attachment",
        "custom": False,
        "navigable": False,
        "searchable": True,
        "schema": {"type": "array", "items": "attachment", "system": "attachment"},
    },
    {
        "id": "components",
        "key": "components",
        "name": "Components",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "array", "items": "component", "system": "components"},
    },
    {
        "id": "creator",
        "key": "creator",
        "name": "Creator",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "user", "system": "creator"},
    },
    {
        "id": "duedate",
        "key": "duedate",
        "name": "Due date",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "date", "system": "duedate"},
    },
    {
        "id": "environment",
        "key": "environment",
        "name": "Environment",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "string", "system": "environment"},
    },
    {
        "id": "fixVersions",
        "key": "fixVersions",
        "name": "Fix versions",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "array", "items": "version", "system": "fixVersions"},
    },
    {
        "id": "issuekey",
        "key": "issuekey",
        "name": "Key",
        "custom": False,
        "navigable": True,
        "searchable": False,
    },
    {
        "id": "issuerestriction",
        "key": "issuerestriction",
        "name": "Restrict to",
        "custom": False,
        "navigable": False,
        "searchable": True,
        "schema": {"type": "issuerestriction", "system": "issuerestriction"},
    },
    {
        "id": "lastViewed",
        "key": "lastViewed",
        "name": "Last Viewed",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "datetime", "system": "lastViewed"},
    },
    {
        "id": "progress",
        "key": "progress",
        "name": "Progress",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "progress", "system": "progress"},
    },
    {
        "id": "resolution",
        "key": "resolution",
        "name": "Resolution",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "resolution", "system": "resolution"},
    },
    {
        "id": "resolutiondate",
        "key": "resolutiondate",
        "name": "Resolved",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "datetime", "system": "resolutiondate"},
    },
    {
        "id": "security",
        "key": "security",
        "name": "Security Level",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "securitylevel", "system": "security"},
    },
    {
        "id": "statusCategory",
        "key": "statusCategory",
        "name": "Status category",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "statusCategory", "system": "statusCategory"},
    },
    {
        "id": "statuscategorychangedate",
        "key": "statuscategorychangedate",
        "name": "Status category changed",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "datetime", "system": "statuscategorychangedate"},
    },
    {
        "id": "thumbnail",
        "key": "thumbnail",
        "name": "Images",
        "custom": False,
        "navigable": True,
        "searchable": False,
    },
    {
        "id": "timeestimate",
        "key": "timeestimate",
        "name": "Remaining Estimate",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "timeestimate"},
    },
    {
        "id": "timeoriginalestimate",
        "key": "timeoriginalestimate",
        "name": "Original estimate",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "timeoriginalestimate"},
    },
    {
        "id": "timespent",
        "key": "timespent",
        "name": "Time Spent",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "number", "system": "timespent"},
    },
    {
        "id": "timetracking",
        "key": "timetracking",
        "name": "Time tracking",
        "custom": False,
        "navigable": False,
        "searchable": True,
        "schema": {"type": "timetracking", "system": "timetracking"},
    },
    {
        "id": "versions",
        "key": "versions",
        "name": "Affects versions",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "array", "items": "version", "system": "versions"},
    },
    {
        "id": "votes",
        "key": "votes",
        "name": "Votes",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "votes", "system": "votes"},
    },
    {
        "id": "watches",
        "key": "watches",
        "name": "Watchers",
        "custom": False,
        "navigable": True,
        "searchable": False,
        "schema": {"type": "watches", "system": "watches"},
    },
    {
        "id": "worklog",
        "key": "worklog",
        "name": "Log Work",
        "custom": False,
        "navigable": False,
        "searchable": True,
        "schema": {"type": "array", "items": "worklog", "system": "worklog"},
    },
    {
        "id": "workratio",
        "key": "workratio",
        "name": "Work Ratio",
        "custom": False,
        "navigable": True,
        "searchable": True,
        "schema": {"type": "number", "system": "workratio"},
    },
]

# `orderable` and `clauseNames` of each field above, as Jira Cloud's `/2/field` and `/3/field`
# answered them on 2026-12-01, the first 15 as on 2026-11-28; real's `parent` carried no schema.
_JIRA_FIELD_JQL = {
    "summary": (True, ["summary"]),
    "description": (True, ["description"]),
    "status": (False, ["status"]),
    "issuetype": (True, ["issuetype", "type", "worktype"]),
    "priority": (True, ["priority"]),
    "labels": (True, ["labels"]),
    "assignee": (True, ["assignee"]),
    "reporter": (True, ["reporter"]),
    "created": (False, ["created", "createdDate"]),
    "updated": (False, ["updated", "updatedDate"]),
    "project": (False, ["project", "spaceJira"]),
    "comment": (True, ["comment"]),
    "issuelinks": (True, ["issueLink", "workItemLink"]),
    "parent": (True, ["parent"]),
    "subtasks": (False, ["subtasks"]),
    "aggregateprogress": (False, []),
    "aggregatetimeestimate": (False, []),
    "aggregatetimeoriginalestimate": (False, []),
    "aggregatetimespent": (False, []),
    "attachment": (True, ["attachments"]),
    "components": (True, ["component"]),
    "creator": (False, ["creator"]),
    "duedate": (True, ["due", "duedate"]),
    "environment": (True, ["environment"]),
    "fixVersions": (True, ["fixVersion"]),
    "issuekey": (False, ["id", "issue", "issuekey", "key", "workItem", "workItemKey"]),
    "issuerestriction": (True, []),
    "lastViewed": (False, ["lastViewed"]),
    "progress": (False, ["progress"]),
    "resolution": (True, ["resolution"]),
    "resolutiondate": (False, ["resolutiondate", "resolved"]),
    "security": (True, ["level"]),
    "statusCategory": (False, ["statusCategory"]),
    "statuscategorychangedate": (False, ["statusCategoryChangedDate"]),
    "thumbnail": (False, []),
    "timeestimate": (False, ["remainingEstimate", "timeestimate"]),
    "timeoriginalestimate": (False, ["originalEstimate", "timeoriginalestimate"]),
    "timespent": (False, ["timespent"]),
    "timetracking": (True, []),
    "versions": (True, ["affectedVersion"]),
    "votes": (False, ["votes"]),
    "watches": (False, ["watchers"]),
    "worklog": (True, []),
    "workratio": (False, ["workratio"]),
}
for _field in _JIRA_FIELDS:
    _field["orderable"], _field["clauseNames"] = _JIRA_FIELD_JQL[_field["id"]]
del _field


@router.get(
    "/rest/api/2/field", response_model=list[JiraField]
)  # atlassian-python-api / mcp-atlassian field discovery
@router.get("/rest/api/3/field", response_model=list[JiraField])
async def jira_fields(request: Request):
    # No credential check: real Jira answers this to an anonymous caller (measured 2026-09-04).
    return _JIRA_FIELDS


#: The characters JQL separates words with. A no-break space or U+2003 is part of the word beside
#: it, and U+000B, U+000C and U+001C are characters real asks to have escaped (Jira Cloud,
#: 2026-11-22).
_JQL_WHITESPACE = " \t\n\r"

#: Characters real refuses outside quotes, each where it followed a word (`labels = a+b`) on
#: 2026-11-23, where `.` and `-` were read as part of the word (`labels = a.b`, `created > -7d`).
_JQL_RESERVED_CHARACTERS = "@*?/+;#%"

#: The operators and punctuation of JQL, longest first so `!=` is not read as `!` and `=`.
#: `&&` and `&` are `AND`, `||` and `|` are `OR`, `!` is `NOT` (each served on 2026-11-23).
_JQL_SYMBOLS = (
    *("!=", "!~", "<=", ">=", "&&", "||"),
    *("=", "<", ">", "~", "!", "&", "|", "(", ")", ",", "[", "]"),
)

#: A word outside quotes is a run of anything that is not whitespace, a quote, a symbol's
#: character or a reserved character, with backslash escapes inside it (`a\ b`). `café` and `가나`
#: are words (both served on 2026-11-23). `_lex` reads a word as runs of this pattern and the
#: escapes between them.
_JQL_WORD = re.compile(
    "[^"
    + re.escape(_JQL_WHITESPACE + "\"'=!<>~&|(),[]\\" + _JQL_RESERVED_CHARACTERS)
    + "\\x00-\\x1f]+"
)

#: The words that open a history predicate (`status was Open by zzq`).
_JQL_HISTORY_WORDS = ("after", "before", "by", "during", "from", "on", "to")

#: Words real refuses unquoted where a field name goes, and where a value goes. `empty` and `null`
#: are values (measured 2026-11-22, 2026-11-23 and 2026-11-24).
_JQL_FIELD_WORDS = frozenset(
    {"and", "or", "in", "is", "empty", "null", "order", "asc", "desc", "was", "changed"}
    | set(_JQL_HISTORY_WORDS)
)
_JQL_VALUE_WORDS = frozenset(
    {"and", "or", "not", "in", "is", "order", "asc", "desc", "was", "changed", "cf"}
    | set(_JQL_HISTORY_WORDS)
)

#: Words real refuses unquoted as a field or a value, with the reserved-word sentence rather than
#: the field or value one (`SELECT` and `True` too). Of the 195 words the vendor's documentation
#: lists as reserved, these 159 drew it, each sent as a value and as a field on Jira Cloud on
#: 2026-11-24; the other 36 (`a`, `the`, `and`, `empty` …) were served or drew another sentence.
_JQL_RESERVED_WORDS = frozenset(
    """
    abort access add alias alter any as audit avg begin between boolean break byte catch char
    character check checkpoint collate collation column commit connect continue count create current
    date decimal declare decrement default defaults define delete delimiter difference distinct
    divide do double drop else encoding end equals escape exclusive exec execute exists explain
    false fetch field file first float for function go goto grant greater group having identified if
    immediate increment index initial inner inout input insert int integer intersect intersection
    into isempty isnull join last left less like limit lock long max min minus mode modify modulo
    more multiply next noaudit notin nowait number object of option outer output power previous
    prior privileges public raise raw remainder rename resource return returns revoke right row
    rowid rownum rows select session set share size sqrt start strict string subtract sum synonym
    table then trans transaction trigger true uid union unique update user validate values view when
    whenever where while with
    """.split()
)

#: The valid backslash escapes, as real's illegal-escape sentence lists them (Jira Cloud,
#: 2026-11-23).
_JQL_ESCAPE_LIST = (
    "The valid escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX."
)

#: The operator list real's sentence names when a field is not followed by one.
_JQL_OPERATORS = "'=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and 'IS NOT'"

_JQL_PREFIX = "Error in the JQL Query: "
#: Real's sentences for a missing or unquoted value open without `the` (2026-11-23).
_JQL_VALUE_PREFIX = "Error in JQL Query: "
_JQL_CLOSE_AT_END = _JQL_PREFIX + "Expecting ')' before the end of the query."

#: The words real refuses with the reserved-word sentence when a `\uXXXX` escape spells them
#: (`\u0061nd`): `_JQL_RESERVED_WORDS`, as `sel\u0065ct` was on 2026-11-24, and the words
#: listed here, which its parser reads as its own when they are written plainly, each sent as a
#: value and as a field on Jira Cloud on 2026-11-25. Of the 36 words the vendor's documentation
#: lists beyond `_JQL_RESERVED_WORDS`, 18 drew it and the other 18 were served spelt that way
#: (`\u0074he`); `changed` drew it as well and `during` was served.
_JQL_ESCAPED_RESERVED_WORDS = _JQL_RESERVED_WORDS | frozenset(
    "after and asc before by cf changed desc empty from in is not null on or order to was".split()
)

#: A backslash escape in a word or a quoted string, one `_JqlParser._escape` lets through.
_JQL_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.DOTALL)

#: The name real's sentence gives an operator a history predicate followed (Jira Cloud,
#: 2026-11-25).
_JQL_OPERATOR_NAMES = {
    "=": "EQUALS",
    "!=": "NOT_EQUALS",
    "<": "LESS_THAN",
    ">": "GREATER_THAN",
    "<=": "LESS_THAN_EQUALS",
    ">=": "GREATER_THAN_EQUALS",
    "~": "LIKE",
    "!~": "NOT_LIKE",
    "in": "IN",
    "not in": "NOT_IN",
    "is": "IS",
    "is not": "IS_NOT",
}

#: The clause-parenthesis depth past which real answers a 500. On Jira Cloud on 2026-11-25 every
#: request nested 6000 to 7200 levels deep was parsed, every one nested 7800 to 8000 levels deep
#: drew the 500, and between them 7300, 7400, 7500, 7550, 7700 and 7750 levels each drew the parse
#: error from one request and the 500 from another, so the bound is the deepest depth measured
#: below 7300. Only clause parentheses were measured; a value list's own depth is not bounded
#: here.
_JQL_MAX_PARENS = 7200


def _jql_text(text: str) -> str:
    """The text a word or a quoted string stands for: its quotes off and its escapes read."""
    if text[0] in "\"'":
        text = text[1:-1]
    return _JQL_ESCAPE.sub(
        lambda m: (
            chr(int(m[1][1:], 16))
            if len(m[1]) == 5
            else {"t": "\t", "n": "\n", "r": "\r"}.get(m[1], m[1])
        ),
        text,
    )


def _jql_got(text: str) -> str:
    """A token as `_JqlParser._or_and` and `_JqlParser._parse_order_by` name it after `but got`:
    the text `_jql_text` reads, with each CR and each LF a space, sent raw or escaped alike
    (`"x\\r\\ny"` is `x  y`, where `"x\\ty"` keeps its tab; Jira Cloud, 2026-11-27)."""
    return _jql_text(text).translate({0x0D: " ", 0x0A: " "})


def _jql_operand(text: str) -> str:
    """A value in `_JqlParser._refuse_history`'s sentence: `EMPTY` for an unquoted `empty` or
    `null`, an unquoted whole number that fits a Java `long` as that number (`05` is `5`, `-0` is
    `0`), and any other value as its text in double quotes, escapes read and none added (`'zzq'`
    is `"zzq"`, `"zz\\"q"` is `"zz"q"`, `5.5` is `"5.5"`).

    Every value of a query is read here, so a number of any length has to be read: on
    `GET search/jql`, `created >= ` and `labels = ` followed by 5000 `1`s each answered `200` (Jira
    Cloud, 2026-12-05)."""
    if text[0] not in "\"'":
        if text.lower() in ("empty", "null"):
            return "EMPTY"
        if re.fullmatch("-?[0-9]+", text) and (number := _java_long(text)) is not None:
            return str(number)
    return f'"{_jql_text(text)}"'


class _JqlParseError(Exception):
    """Raised with Jira's error message for a malformed query."""


class _JqlTooDeep(Exception):
    """Raised when a `jql` nests clause parentheses past `_JQL_MAX_PARENS`: real answers that
    with a 500 rather than a parse error."""


class _JqlParser:
    """A `jql` read the way Jira's parser reads it: clauses (`field operator value`, `IN`, `IS`,
    `WAS`, `CHANGED` and their history clauses), `AND`, `OR`, `NOT` and parentheses, values, lists
    and function calls, and an `ORDER BY` of fields with optional `ASC` or `DESC`. Each refusal is
    real's sentence, measured on Jira Cloud between 2026-11-22 and 2026-11-25 in the rows of
    test_jira_search_reads_a_jql_as_real_does. A token is read when the parser first asks for it,
    so a parse error ahead of a character real refuses is the one it answers (`labels = = a@b`,
    2026-11-24). Parentheses are stacked rather than followed by recursion, and past
    `_JQL_MAX_PARENS` of them real answers a 500, which `_JqlTooDeep` carries.

    `steps` is the query in postfix order with each `NOT` carried down to the clauses under it: a
    clause as its first token, the token past it and whether it is negated, and `and_` or `or_`,
    each the other where it is under a `NOT`. `joined_by_and` is whether the query holds no `OR`
    and no `NOT`.
    """

    def __init__(self, jql: str):
        self.jql = jql
        self.tokens: list[tuple[str, int, bool]] = []
        self.offset = 0
        self.pos = 0
        self.steps: list = []
        self.joined_by_and = True

    def _position(self, offset: int) -> tuple[int, int]:
        """The line and character of `offset`, the character counted in UTF-16 code units as real
        counts it: an emoji before the error moves it by two (2026-11-23)."""
        start = self.jql.rfind("\n", 0, offset) + 1
        character = len(self.jql[start:offset].encode("utf-16-le")) // 2 + 1
        return self.jql.count("\n", 0, offset) + 1, character

    def _at(self, offset: int) -> str:
        return " (line {}, character {})".format(*self._position(offset))

    def _lex(self) -> bool:
        """Append the next token to `tokens`: its text, its offset, and whether it is a string (a
        word or a quoted string). False at the end of the `jql`."""
        jql, i = self.jql, self.offset
        while i < len(jql) and jql[i] in _JQL_WHITESPACE:
            i += 1
        if i == len(jql):
            self.offset = i
            return False
        c = jql[i]
        if c < " ":
            line, character = self._position(i)
            raise _JqlParseError(
                f"{_JQL_PREFIX}The character 'U+{ord(c):04X}' on line {line} at position"
                f" {character} must be escaped. Use the escape '\\u{ord(c):04x}' instead."
                f"{self._at(i)}"
            )
        if c in _JQL_RESERVED_CHARACTERS:
            raise _JqlParseError(
                f"{_JQL_PREFIX}The character '{c}' is a reserved JQL character. You must"
                f" enclose it in a string or use the escape '\\u{ord(c):04x}' instead."
                f"{self._at(i)}"
            )
        if c in "\"'":
            j = i + 1
            while j < len(jql) and jql[j] != c:
                j = self._escape(j) if jql[j] == "\\" else j + 1
            if j == len(jql):
                raise _JqlParseError(
                    f"{_JQL_PREFIX}The quoted string '{jql[i + 1 :]}' has not been completed."
                    f"{self._at(i)}"
                )
            self.tokens.append((jql[i : j + 1], i, True))
            self.offset = j + 1
        elif symbol := next((s for s in _JQL_SYMBOLS if jql.startswith(s, i)), None):
            self.tokens.append((symbol, i, False))
            self.offset = i + len(symbol)
        else:
            j = i
            while j < len(jql):
                if jql[j] == "\\":
                    j = self._escape(j)
                elif run := _JQL_WORD.match(jql, j):
                    j = run.end()
                else:
                    break
            self.tokens.append((jql[i:j], i, True))
            self.offset = j
        return True

    def _escape(self, i: int) -> int:
        """The offset past the backslash escape at `i`, in a word or a quoted string. One real does
        not know is refused with a sentence naming it through the first character that does not
        fit, or with no sequence when the `jql` ends at the backslash, and where the backslash sits
        (Jira Cloud, 2026-11-23 and 2026-11-24)."""
        jql, j = self.jql, i + 2
        if j > len(jql):
            raise _JqlParseError(
                f"{_JQL_PREFIX}The escape sequence has not been completed. {_JQL_ESCAPE_LIST}"
                f"{self._at(i)}"
            )
        if jql[i + 1] in "'\"tnr\\ ":
            return j
        if jql[i + 1] == "u":
            while j < min(i + 6, len(jql)) and jql[j] in "0123456789abcdefABCDEF":
                j += 1
            if j == i + 6:
                return j
            j += 1
        raise _JqlParseError(
            f"{_JQL_PREFIX}'{jql[i:j]}' is an illegal JQL escape sequence. "
            f"{_JQL_ESCAPE_LIST}{self._at(i)}"
        )

    def _peek(self, ahead: int = 0) -> tuple[str, int, bool] | None:
        i = self.pos + ahead
        while len(self.tokens) <= i:
            if not self._lex():
                return None
        return self.tokens[i]

    def _next(self) -> tuple[str, int, bool] | None:
        tok = self._peek()
        self.pos += 1
        return tok

    def _is_word(self, tok: tuple[str, int, bool] | None, *words: str) -> bool:
        return tok is not None and tok[0].lower() in words

    def _or_and(self, tok: tuple[str, int, bool]) -> _JqlParseError:
        self._reserved_word(tok)
        return _JqlParseError(
            f"{_JQL_PREFIX}Expecting either 'OR' or 'AND' but got '{_jql_got(tok[0])}'."
            f"{self._at(tok[1])}"
        )

    def parse(self) -> list[tuple[str, str | None]]:
        if not self._is_word(self._peek(), "order"):
            self._parse_clause()
        order = self._parse_order_by() if self._is_word(self._peek(), "order") else []
        rest = self._peek()
        if rest is not None:
            raise self._or_and(rest)
        return order

    def _parse_clause(self) -> None:
        groups: list[tuple[bool, list[bool]]] = []  # the enclosing groups' `negated` and `joins`
        negated = flip = False  # whether this group is under a `NOT`, and the next operand is
        joins: list[bool] = []  # this group's joins not yet in `steps`, each whether it is an `OR`

        def close(while_: Callable[[bool], bool] = lambda is_or: True) -> None:
            while joins and while_(joins[-1]):
                self.steps.append(or_ if joins.pop() != negated else and_)

        while True:
            while self._is_word(tok := self._peek(), "not", "!", "("):
                self._next()
                if tok[0] == "(":
                    if len(groups) == _JQL_MAX_PARENS:
                        raise _JqlTooDeep
                    groups.append((negated, joins))
                    negated, flip, joins = negated != flip, False, []
                else:
                    flip = not flip
                    self.joined_by_and = False
            start = self.pos
            self._parse_predicate()
            self.steps.append((start, self.pos, negated != flip))
            flip = False
            while not self._is_word(self._peek(), "and", "&&", "&", "or", "||", "|"):
                if not groups:
                    close()
                    return
                closer = self._next()
                if closer is None:
                    raise _JqlParseError(_JQL_CLOSE_AT_END)
                if closer[0] != ")":
                    raise self._or_and(closer)
                close()
                negated, joins = groups.pop()
            if self._is_word(self._next(), "or", "||", "|"):
                self.joined_by_and = False
                close()
                joins.append(True)
            else:
                close(lambda is_or: not is_or)
                joins.append(False)

    def _reserved_word(self, tok: tuple[str, int, bool]) -> None:
        """A reserved word where a field or a value goes, or at a token `_or_and` or
        `_parse_order_by` would refuse: real's sentence names the word and where it starts (Jira
        Cloud, 2026-11-23 and 2026-11-25). A word spelt with an escape is the word the escape spells
        (`sel\\u0065ct` is refused as `select`, 2026-11-24), and spelt that way it is refused as
        any of `_JQL_ESCAPED_RESERVED_WORDS`."""
        if tok[2] and tok[0][0] not in "\"'":
            word = _jql_text(tok[0])
            if word.lower() in (
                _JQL_RESERVED_WORDS if word == tok[0] else _JQL_ESCAPED_RESERVED_WORDS
            ):
                raise _JqlParseError(
                    f"{_JQL_PREFIX}'{word}' is a reserved JQL word. You must surround it in"
                    f" quotation marks to use it in a query.{self._at(tok[1])}"
                )

    def _expect_field(self) -> str:
        tok = self._next()
        if tok is None:
            raise _JqlParseError(f"{_JQL_PREFIX}Expecting a field name at the end of the query.")
        self._reserved_word(tok)
        if not tok[2] or tok[0].lower() in _JQL_FIELD_WORDS:
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting a field name but got '{tok[0]}'. You must surround"
                f" '{tok[0]}' in quotation marks to use it as a field name.{self._at(tok[1])}"
            )
        if tok[0].lower() == "cf":
            self._custom_field_id()
        return _jql_text(tok[0]).lower()

    def _custom_field_id(self) -> None:
        """The `[10016]` after `cf`, in any case and with spaces inside the brackets (each served
        on 2026-11-23), where `cf` alone is no field name."""
        bracket = self._next()
        if bracket is None:
            raise _JqlParseError(f"{_JQL_PREFIX}Expecting '[' before the end of the query.")
        if bracket[0] != "[":
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting '[' but got '{bracket[0]}'.{self._at(bracket[1])}"
            )
        number = self._next()
        if number is None:
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting a custom field id (a positive number) before the end of"
                " the query."
            )
        if not re.fullmatch("[0-9]+", number[0]):
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting a custom field id (a positive number) but got"
                f" '{number[0]}'.{self._at(number[1])}"
            )
        closer = self._next()
        if closer is None:
            raise _JqlParseError(f"{_JQL_PREFIX}Expecting ']' before the end of the query.")
        if closer[0] != "]":
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting ']' but got '{closer[0]}'.{self._at(closer[1])}"
            )

    def _parse_predicate(self) -> None:
        self._expect_field()
        tok = self._peek()
        if tok is None:
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting operator before the end of the query. The valid operators"
                f" are {_JQL_OPERATORS}."
            )
        operator = ""
        if self._is_word(tok, "not") and self._is_word(self._peek(1), "in"):
            self._next()
            tok = self._peek()
            operator = "not "
        if self._is_word(tok, "is", "in"):
            # `IS` and `IS NOT` take any value, as `IN` does: `labels is foo` was served
            # (2026-11-23), and `labels is not foo` on GET and POST (2026-11-24).
            self._next()
            operator += tok[0].lower()
            if self._is_word(tok, "is") and self._is_word(self._peek(), "not"):
                self._next()
                operator += " not"
            self._parse_operand()
            self._refuse_history(operator)
        elif self._is_word(tok, "was"):
            self._next()
            while self._is_word(self._peek(), "not", "in"):
                self._next()
            self._parse_operand()
            self._parse_history()
        elif self._is_word(tok, "changed"):
            self._next()
            self._parse_history()
            value = self._peek()
            if (
                value is not None
                and value[2]
                and value[0][0] not in "\"'"
                and value[0].lower() not in ("and", "or", "order")
            ):
                raise _JqlParseError(
                    f"{_JQL_VALUE_PREFIX}The CHANGED operator does not support the use of values"
                    f' without predicates. You must prefix the "{value[0]}" value with a suitable'
                    " predicate."
                )
        elif not tok[2] and tok[0] in ("=", "!=", "<", ">", "<=", ">=", "~", "!~"):
            self._next()
            self._parse_operand()
            self._refuse_history(tok[0])
        else:
            raise _JqlParseError(
                f"{_JQL_PREFIX}Expecting operator but got '{tok[0]}'. The valid operators are"
                f" {_JQL_OPERATORS}.{self._at(tok[1])}"
            )

    def _refuse_history(self, operator: str) -> None:
        """History predicates after the value of `operator` (`labels = zzq by zzq`): real reads
        them as `_parse_history` does, a reserved word or a missing value in them refused there,
        then answers `_or_and` at the token after them unless that is the end, `AND`, `OR`,
        `ORDER`, `)` or `,`, and refuses the predicates otherwise. Its sentence names the operator
        as `_JQL_OPERATOR_NAMES` does and then each predicate as `_parse_history` returns it,
        first to last, each followed by a space when there are two or more
        (`by "zzq" after "zzq"  predicate`), measured on Jira Cloud on 2026-11-25."""
        predicates = self._parse_history()
        if not predicates:
            return
        tok = self._peek()
        if tok is not None and not self._is_word(
            tok, "and", "&&", "&", "or", "||", "|", "order", ")", ","
        ):
            raise self._or_and(tok)
        named = predicates[0] if len(predicates) == 1 else "".join(f"{p} " for p in predicates)
        raise _JqlParseError(
            f"{_JQL_VALUE_PREFIX}The {_JQL_OPERATOR_NAMES[operator]} operator does not support"
            f" the use of the {named} predicate."
        )

    def _parse_operand(self) -> None:
        """The value after an operator. A history word there opens history predicates with the
        value left out: real reads them, then asks for the value at the token after them when that
        token can follow a clause (the end, `AND`, `OR`, `ORDER` or `)`, as in `labels = by zzq`),
        and for `OR` or `AND` at any other, as at the word in `labels = by zzq zzq` (2026-11-24)."""
        if not self._is_word(self._peek(), *_JQL_HISTORY_WORDS):
            self._parse_value()
            return
        self._parse_history()
        tok = self._peek()
        if tok is not None and not self._is_word(
            tok, "and", "&&", "&", "or", "||", "|", "order", ")"
        ):
            raise self._or_and(tok)
        self._parse_value()

    def _parse_history(self) -> list[str]:
        """The history predicates at this token, each its word in lower case and the value
        `_parse_value` returns (`by "zzq"`)."""
        predicates = []
        while self._is_word(word := self._peek(), *_JQL_HISTORY_WORDS):
            self._next()
            predicates.append(f"{word[0].lower()} {self._parse_value()}")
        return predicates

    def _parse_value(self) -> str:
        """A value, a function call, or a list of them in parentheses, nested to any depth.
        Returns it in `_refuse_history`'s words: each value as `_jql_operand` writes it, a call as
        its name and the text of its arguments (`membersOf(x, y)`), and a list's members between
        `, ` (`(("a", "b"), "c")`)."""
        open_ = 0
        shown = ""
        while True:
            tok = self._next()
            if tok is None:
                raise _JqlParseError(
                    f"{_JQL_VALUE_PREFIX}Expecting either a value, list or function before the"
                    " end of the query."
                )
            self._reserved_word(tok)
            if tok[0] == "(":
                open_ += 1
                shown += "("
                continue
            if not tok[2] or tok[0].lower() in _JQL_VALUE_WORDS:
                raise _JqlParseError(
                    f"{_JQL_VALUE_PREFIX}Expecting either a value, list or function but got"
                    f" '{tok[0]}'. You must surround '{tok[0]}' in quotation marks to use it as a"
                    f" value.{self._at(tok[1])}"
                )
            if self._is_word(self._peek(), "("):
                shown += f"{_jql_text(tok[0])}({self._parse_arguments()})"
            else:
                shown += _jql_operand(tok[0])
            while open_:
                tok = self._next()
                if tok is None:
                    raise _JqlParseError(_JQL_CLOSE_AT_END)
                if tok[0] == ",":
                    shown += ", "
                    break
                if tok[0] != ")":
                    raise _JqlParseError(
                        f"{_JQL_PREFIX}Expecting ',' or ')' but got '{tok[0]}'.{self._at(tok[1])}"
                    )
                open_ -= 1
                shown += ")"
            if not open_:
                return shown

    def _parse_arguments(self) -> str:
        """A function call's arguments (`currentUser()`, `startOfDay(-1d)`): words and quoted
        strings between `,`, a reserved word among them refused as anywhere else
        (`membersOf(select)`, 2026-11-24). Anything else is refused where it stands, with the
        sentence for what was expected there, measured on Jira Cloud on 2026-12-19: a token
        after an argument that is neither `,` nor `)` (`f(a b)`, `f(a = b)`, `f(g(x))`), `=` or
        `(` where the first argument goes (`f(=)`, `f((a))`), a `,` there (`f(,a)`), and the `)`
        after a `,` (`f(a,)`), named at the closing parenthesis. On 2026-12-20 `!=`, `~` and `<`
        where the first argument goes drew the sentence `=` does, and so did an unquoted `empty`,
        `null` or word of `_JQL_VALUE_WORDS` where an argument goes, each of them sent (`f(after)`,
        `f(a, EMPTY)`), where `f("empty")` was served. Returns each argument's text between `, `."""
        self._next()  # `(`
        arguments = []
        tok = self._next()
        if tok is not None and tok[0] == ")":
            return ""
        while True:
            if tok is None:
                raise _JqlParseError(_JQL_CLOSE_AT_END)
            if tok[0] == "," and not arguments:
                raise _JqlParseError(f"{_JQL_PREFIX}Expecting ')' but got ','.{self._at(tok[1])}")
            self._reserved_word(tok)
            if not tok[2] or tok[0].lower() in _JQL_VALUE_WORDS | {"empty", "null"}:
                raise _JqlParseError(
                    f"{_JQL_PREFIX}Expecting a function argument but got '{_jql_got(tok[0])}'. "
                    f"You must surround '{_jql_got(tok[0])}' in quotation marks to use it as an "
                    f"argument.{self._at(tok[1])}"
                )
            arguments.append(_jql_text(tok[0]))
            tok = self._next()
            if tok is None:
                raise _JqlParseError(_JQL_CLOSE_AT_END)
            if tok[0] == ")":
                return ", ".join(arguments)
            if tok[0] != ",":
                self._reserved_word(tok)
                raise _JqlParseError(
                    f"{_JQL_PREFIX}Expecting ')' or ',' but got '{_jql_got(tok[0])}'."
                    f"{self._at(tok[1])}"
                )
            tok = self._next()
            if tok is not None and tok[0] == ")":
                raise _JqlParseError(
                    f"{_JQL_PREFIX}Function argument must be specified.{self._at(tok[1])}"
                )

    def _parse_order_by(self) -> list[tuple[str, str | None]]:
        self._next()  # `order`
        by = self._next()
        if by is None:
            raise _JqlParseError(f"{_JQL_PREFIX}Expecting 'by' before the end of the query.")
        if not self._is_word(by, "by"):
            raise _JqlParseError(f"{_JQL_PREFIX}Expecting 'by' but got '{by[0]}'.{self._at(by[1])}")
        order = []
        while True:
            field = self._expect_field()
            direction = None
            tok = self._peek()
            if tok is not None and self._is_word(tok, "asc", "desc"):
                direction = tok[0].lower()
                self._next()
                tok = self._peek()
                if tok is not None and tok[0] != ",":
                    raise _JqlParseError(
                        f"{_JQL_PREFIX}Expecting ',' but got '{tok[0]}'.{self._at(tok[1])}"
                    )
            elif tok is not None and tok[0] != ",":
                self._reserved_word(tok)
                raise _JqlParseError(
                    f"{_JQL_PREFIX}Expecting either 'ASC' or 'DESC' but got"
                    f" '{_jql_got(tok[0])}'.{self._at(tok[1])}"
                )
            order.append((field, direction))
            if tok is None:
                return order
            self._next()


def _jql_field(*names: str) -> str:
    """A regex for a clause's field, one of ``names``: unquoted, or in double or single quotes, as
    Jira Cloud reads `"status" = "In Progress"` and `'project' = SCRUM` (2026-12-03). The caller
    makes the match case-blind, as `"PROJECT"` is read too."""
    group = "|".join(names)
    return rf"""(?:\b(?:{group})|"(?:{group})"|'(?:{group})')"""


def _project_from_jql(conn, jql: str, request: Request | None = None) -> set[str] | None:
    """The projects the `project` clauses in ``jql`` keep, or ``None`` when none is read. An empty
    set keeps no issue.

    Measured on Jira Cloud on 2026-11-28, on a site of one project (`SCRUM`, id 10000) of six
    issues: `project = scrum`, `project = "SCRUM"`, `project = 10000`, `project in (SCRUM)`,
    `project in (SCRUM, ZZNOPE)`, `project not in (ZZNOPE)` and
    `project = SCRUM OR project = ZZNOPE` kept all six, and `project = ZZNOPE`, `project = 99999`,
    `project in (ZZNOPE)`, `project != SCRUM` and `project not in (SCRUM)` none. On 2026-12-05,
    on a site whose one project was `SCRUM`, id 10000, with 12 issues, `project = "10000"`,
    `project in ("10000")` and the project's name bare, quoted and in lower case kept all 12, and
    `!=` with its name none.

    Read beyond those: a project that no value names is kept by `!=` and `not in`, and each clause
    narrows the answer, as `AND` does. Left unread: `is` and a function call."""

    def named(values: list[str]) -> set[str]:
        found = set()
        for value in values:
            container = _jira_container_for_key(conn, value, request)
            if container is None:
                container = store.atlassian_container_by_id(conn, "jira", value)
            if container is not None:
                found.add(container)
        return found

    clauses = _jql_value_clauses(jql, ("project",), with_is=False)
    if not clauses:
        return None
    kept = {r["name"] for r in store.list_containers(conn, "jira")}
    for _, values, negate in clauses:
        kept = kept - named(values) if negate else kept & named(values)
    return kept


def _text_from_jql(jql: str) -> str | None:
    """Extract the search term from a ``text ~``/``summary ~``/``description ~`` JQL clause
    (the `~` "contains" operator). Returns None when the JQL carries no text predicate."""
    field = _jql_field("text", "summary", "description")
    m = (
        re.search(field + r'\s*~\s*"([^"]+)"', jql, re.IGNORECASE)
        or re.search(field + r"\s*~\s*'([^']+)'", jql, re.IGNORECASE)
        or re.search(field + r"\s*~\s*([^\s()]+)", jql, re.IGNORECASE)
    )
    return m.group(1).strip() if m else None


_JQL_VALUE = r"""(?:"[^"]*"|'[^']*'|[^\s,()"']+(?:\s*\(\s*\))?)"""
_JQL_PERSON_CLAUSES = {
    field: re.compile(
        rf"""{_jql_field(field)}\s*(?:
            (?P<cmp>!?=)\s*(?P<one>{_JQL_VALUE})
            | (?P<in>not\s+in|in)\s*\((?P<many>(?:[^()]|\(\s*\))*)\)
            | is\s+(?P<neg>not\s+)?(?:empty|null)\b
        )""",
        re.IGNORECASE | re.VERBOSE,
    )
    for field in ("assignee", "reporter", "creator")
}


def _person_from_jql(jql: str, caller: Caller, field: str):
    """A test of a row's email for a ``field`` clause in ``jql`` (`assignee`, `reporter` or
    `creator`), or ``None`` when it carries none.

    The email is the row's `assignee_email` for `assignee`, its `reporter_email` or else its
    `author_email` for `reporter`, and its `author_email` for `creator`: the three people
    `_jira_issue` serves.

    Measured on Jira Cloud on 2026-11-28: `assignee = X` and `assignee in (X, Y)` keep the issues
    whose assignee is named by X, where X is the account id (case-sensitive: the id in upper case
    matched nothing), the email or the display name (both ignoring case), or `currentUser()`; a
    name nobody has matches nothing. `!=` and `not in` keep only issues that HAVE an assignee other
    than the ones named, so an unassigned issue is in neither `=` nor `!=`. `is EMPTY` keeps the
    unassigned issues and `is not EMPTY` the assigned ones. On 2026-11-30 `= EMPTY`, `= null`,
    `= NULL` and `in (EMPTY)` kept the unassigned issues too, and `= "EMPTY"` none, and
    `assignee = currentUser() OR assignee is EMPTY` kept the unassigned issues.

    `reporter` and `creator` answered as `assignee` does on two Jira Cloud sites on 2026-12-15. The
    account id in upper case kept the person's issues on one of them and none on the other, so its
    case is read as `assignee` reads it. On 2026-12-16, for each of the three fields, two clauses
    joined by `AND` each narrowed the answer and a `NOT` ahead of a clause kept the issues of the
    people it does not name, and `text ~ "creator is null"` searched for the words. So a clause is
    read where the query begins one, and each narrows the answer."""
    tokens, starts = _jql_clause_starts(jql, (field,))
    clauses = [_JQL_PERSON_CLAUSES[field].match(jql, tokens[i][1]) for i, _ in starts]
    tests = [_person_test(m, caller) for m in clauses if m]
    return (lambda email: all(test(email) for test in tests)) if tests else None


def _person_test(m: re.Match, caller: Caller):
    """The test of a row's email made by one clause that :func:`_person_from_jql` reads."""
    if m["cmp"] is None and m["in"] is None:
        want_empty = m["neg"] is None
        return lambda email: (not email) == want_empty
    negate = m["cmp"] == "!=" or (m["in"] is not None and m["in"].lower() != "in")
    raw = [m["one"]] if m["one"] is not None else re.findall(_JQL_VALUE, m["many"])
    empty = any(v.lower() in ("empty", "null") for v in raw)
    names = [v[1:-1] if v[0] in "\"'" else v for v in raw if v.lower() not in ("empty", "null")]
    me = synth.atlassian_account_id(caller.email) if caller.email else None

    def named(email: str) -> bool:
        actor = _jira_actor(email)
        for name in names:
            if re.fullmatch(r"currentuser\s*\(\s*\)", name, re.IGNORECASE):
                if me is not None and actor["accountId"] == me:
                    return True
            elif name == actor["accountId"] or name.lower() in (
                email.lower(),
                actor["displayName"].lower(),
            ):
                return True
        return False

    if negate:
        return lambda email: bool(email) and not named(email)
    return lambda email: named(email) if email else empty


#: The tokens that may follow a history clause that is read: the end of the query, the `)` that
#: closes a group, `AND` and `ORDER BY`. A clause followed by anything else (a time, an author, a
#: second `from`) is not consumed whole, so it is not read.
_JQL_HISTORY_ENDS = ("", ")", "&&", "&", "and", "order")


def _jql_clause_level(tokens) -> list[bool]:
    """For each token, whether it stands where a clause can begin, not inside the parentheses of
    a value list or a function call: a `(` opens a group at the start of the query or after `(`,
    `AND`, `OR`, `NOT` or their symbols, and any other `(` opens a list or a call."""
    level, stack = [], []
    for i, (text, _, _) in enumerate(tokens):
        if text == ")" and stack:
            stack.pop()
        level.append(all(stack))
        if text == "(":
            opens = i == 0 or tokens[i - 1][0] in ("(", "&&", "&", "||", "|", "!")
            stack.append(opens or _jql_word(tokens, i - 1) in ("and", "or", "not"))
    return level


def _jira_assignee_changes(row):
    """The two sides of each change to the assignee in ``row``'s `changelog`, each an account id
    and a name, empty when the change names none."""
    log = store.jcol(row, "changelog")
    if isinstance(log, dict):
        log = log.get("histories")
    for entry in log if isinstance(log, list) else ():
        items = entry.get("items") if isinstance(entry, dict) else None
        for item in items if isinstance(items, list) else ():
            if isinstance(item, dict) and item.get("field") == "assignee":
                ends = [item.get(key) for key in ("from", "fromString", "to", "toString")]
                if all(end is None or isinstance(end, str) for end in ends):
                    old_id, old_name, new_id, new_name = (end or "" for end in ends)
                    yield (old_id, old_name), (new_id, new_name)


def _jira_known_users(conn, caller: Caller) -> set[str]:
    """Every account id, display name (lower case) and email (lower case) the Jira corpus knows:
    the people on its issues and comments and the caller, named as `assignee =` names them, and
    the account id and name (lower case) of each side of a change to an issue's assignee."""
    emails = {caller.email} if caller.email else set()
    for sql in (
        "SELECT assignee_email, reporter_email, author_email FROM jira_issues",
        "SELECT author_email FROM jira_comments",
    ):
        for row in conn.execute(sql):
            emails.update(e for e in row if isinstance(e, str) and e)
    known = set()
    for row in conn.execute("SELECT changelog FROM jira_issues"):
        for change in _jira_assignee_changes(row):
            known |= {part for ident, name in change for part in (ident, name.lower())} - {""}
    for email in emails:
        actor = _jira_actor(email)
        known |= {actor["accountId"], actor["displayName"].lower(), email.lower()}
    return known


#: Words that follow or end a history clause, so are not read as a user's name.
_JQL_NOT_A_NAME = ("by", "after", "before", "on", "during", "from", "to", "in", "not", "null")


def _assignee_history_from_jql(
    jql: str, caller: Caller, known: Callable[[], set[str]] | None = None
):
    """A test of a row for the `assignee` clauses in ``jql`` that read its history, or ``None``
    when it carries none.

    Measured on Jira Cloud on 2026-11-30 with `GET /rest/api/3/search/jql`, on a site of one
    project of six unassigned issues, one of which had its assignee set to the caller and cleared
    again: `assignee was currentUser()`, `was in (currentUser())`, `changed`,
    `changed from currentUser()`, `changed to EMPTY` and `changed from EMPTY to currentUser()` kept
    that issue alone, and so did `was EMPTY`, leaving out the five that never had an assignee.
    `was not currentUser()` and `was not in (currentUser())` kept the five others.

    Documented, not measured: Atlassian says `WAS` finds issues that "currently have or previously
    had the specified value"
    (https://support.atlassian.com/jira-software-cloud/docs/jql-operators/#WAS),
    `WAS IN` those that had "any of multiple specified values" and `WAS NOT IN` those that have
    "never been one of multiple specified values", and `CHANGED` those with "a value that had
    changed for the specified field" with `FROM` and `TO` as its optional sides.

    So `was`, `was in`, `was not` and `was not in` read the values an issue's assignee has held:
    both sides of each `assignee` item of its `changelog`, and a non-empty `assignee_email`, the
    value it holds now, with or without a change for it. `was EMPTY` reads the changelog alone, as
    the five never assigned were not kept. `changed`, `changed from X`, `changed to Y` and
    `changed from X to Y` read the `assignee` items alone, and `from` and `to` are the two sides of
    one item, not of two.

    A value is `currentUser()` or `EMPTY`. A side of an item is the caller's by its account id
    (`from` or `to`) when it has one; only a side with no id falls back to its display name
    (`fromString` or `toString`, ignoring case), which is how the corpus names an assignee it has
    no id for and is local to it. A side with neither is `EMPTY`. A list is read only when every
    member is one of these, and `was in` keeps an issue that held any of them, `was not in` one
    that held none. A `changelog` is a list or an object with a `histories` list; an entry or
    `items` of another type, and an item with a value that is not a string, are skipped.

    Read beyond those: each clause narrowing the answer, as `AND` does.

    The same measurement, on 2026-11-30: `assignee was nosuchuser` and
    `assignee changed from nosuchuser` answered no issues and no `warningMessages`. So a named
    operand, a quoted or bare name or an account id, that matches none of the account ids and
    lower-case names and emails ``known`` returns keeps no issue, as does a list of nothing but
    such names. Under `was not` such a name keeps every issue, as an unread clause does. ``known``
    is called once, at the first named operand, so a search with none does not scan the corpus.

    Left unread, so the clause filters nothing: a name or an account id ``known`` returns (the
    answer for one was not measured), a list that mixes names with other values, a clause that is
    not consumed whole (a time or an author after it, `by`, `after`, `before`, `on`, `during`, a
    second `from` or `to`, `to` ahead of `from`, `was X from Y`), a function other than
    `currentUser()`, `null`, `EMPTY` under `was not`, `was (X)`, a list that is not closed, and a
    clause inside a value list or a function call."""
    tokens, starts = _jql_clause_starts(jql, ("assignee",))
    level = _jql_clause_level(tokens)
    me_id = me_name = None
    if caller.email:
        actor = _jira_actor(caller.email)
        me_id, me_name = actor["accountId"], actor["displayName"].lower()
    users = None  # what ``known`` returns, read at the first named operand

    def is_known(name: str) -> bool:
        nonlocal users
        if users is None:
            users = known()
        return name in users or name.lower() in users

    def word(i: int) -> str | None:
        return _jql_word(tokens, i)

    def raw(i: int) -> str | None:
        return tokens[i][0] if 0 <= i < len(tokens) else None

    def mine(side) -> bool:
        """Whether a side, an account id and a name, is the caller's."""
        ident, name = side
        if ident:
            return me_id is not None and ident == me_id
        return bool(name) and name.lower() == me_name

    def unknown(side) -> bool:
        """The test of a name no known user has: no side is it."""
        return False

    def value(i: int):
        """A test of one side for the value at token ``i``, and the token after it, or ``None``
        for a value that is not read."""
        if word(i) == "currentuser" and raw(i + 1) == "(" and raw(i + 2) == ")":
            return mine, i + 3
        if word(i) == "empty" and raw(i + 1) != "(":
            return (lambda side: side == ("", "")), i + 1
        if known is not None and 0 <= i < len(tokens) and tokens[i][2] and raw(i + 1) != "(":
            bare = word(i)
            if bare is None or bare not in _JQL_NOT_A_NAME:
                if not is_known(_jql_text(tokens[i][0])):
                    return unknown, i + 1
        return None

    def values(i: int):
        """The tests for the one value or the list of values from token ``i``, and the token
        after them, or ``None`` when one is not read or the list is not closed."""
        listed = word(i) == "in" and raw(i + 1) == "("
        i += 2 if listed else 0
        tests = []
        while (one := value(i)) is not None:
            tests.append(one[0])
            i = one[1]
            if listed and raw(i) == ",":
                i += 1
            elif listed and raw(i) != ")":
                return None
            elif unknown in tests and any(t is not unknown for t in tests):
                return None  # names mixed with other values
            else:
                return tests, i + listed
        return None

    def held(row):
        """Each value ``row``'s assignee has had: the sides of its changes and the one it holds."""
        for change in _jira_assignee_changes(row):
            yield from change
        email = row["assignee_email"]
        if isinstance(email, str) and email:
            actor = _jira_actor(email)
            yield actor["accountId"], actor["displayName"]

    def clause(i: int):
        kind, j = word(i + 1), i + 2
        if kind == "was":
            negate = word(j) == "not"
            parsed = values(j + negate)
            if parsed is None:
                return None
            tests, j = parsed
            if negate and any(t(("", "")) for t in tests):  # `EMPTY` under `was not`
                return None

            def test(row) -> bool:
                return any(t(side) for side in held(row) for t in tests) != negate

        elif kind == "changed":
            ends = {"from": None, "to": None}
            for end in ends:
                if word(j) == end:
                    one = value(j + 1)
                    if one is None:
                        return None
                    ends[end], j = one
            old, new = ends["from"], ends["to"]

            def test(row) -> bool:
                return any(
                    (old is None or old(a)) and (new is None or new(b))
                    for a, b in _jira_assignee_changes(row)
                )

        else:
            return None
        return test if (raw(j) or "").lower() in _JQL_HISTORY_ENDS else None

    tests = [test for i, _ in starts if level[i] and (test := clause(i)) is not None]
    return (lambda row: all(test(row) for test in tests)) if tests else None


#: What a value of each field is read as: a key of letters, digits and `_`, a `-` and a number, or
#: a numeric id. A value of another shape leaves its equality clause unread.
_JQL_KEY_VALUE = re.compile(r"(?:[A-Za-z][A-Za-z0-9_]*-)?[0-9]+", re.ASCII)


def _jql_key_issue(conn, value: str | None, ids):
    """The issue a key value names: its key in any case, or its numeric id as spelled, or ``None``
    when it names none the caller can read (``ids``). Unlike equality, a range or linkedIssues
    operand is resolved to one issue rather than compared with the row's two names."""
    if not isinstance(value, str) or not value:
        return None
    row = store.jira_by_key(conn, value.upper(), ids)
    if row is None and value.isascii() and value.isdigit():
        row = store.jira_by_numeric_id(conn, value, ids)
    return row


def _jql_key_position(key: str):
    """An issue key's project prefix in lower case and its numeric suffix, ordered as an integer:
    the length of the canonical digits first, then the digits themselves."""
    prefix, _, number = str(key).rpartition("-")
    digits = number.lstrip("0") or "0"
    return prefix.lower(), (len(digits), digits)


def _jql_link_ref_names(ref) -> set[str]:
    """The names a linked issue reference carries: its key in lower case and its id as text."""
    if not isinstance(ref, dict):
        return set()
    names = set()
    key = ref.get("key")
    if isinstance(key, str) and key:
        names.add(key.lower())
    issue_id = ref.get("id")
    if isinstance(issue_id, (str, int)) and not isinstance(issue_id, bool):
        names.add(str(issue_id))
    return names


def _jql_link_ref_matches(ref, key: str, numeric_id: str) -> bool:
    """Whether a linked issue reference points at the issue with ``key`` and ``numeric_id``."""
    if not isinstance(ref, dict):
        return False
    ref_key = ref.get("key")
    if isinstance(ref_key, str) and ref_key.lower() == key.lower():
        return True
    ref_id = ref.get("id")
    return (
        isinstance(ref_id, (str, int))
        and not isinstance(ref_id, bool)
        and str(ref_id) == str(numeric_id)
    )


def _jql_linked_issue_names(conn, issue_row, types) -> set[str]:
    """The names of the issues linked to ``issue_row``, in either direction, whose link
    description from ``issue_row``'s side is one of ``types`` in lower case when any is given.

    A corpus may store a link on only one of its two issues, so links on the named issue and links
    on any other issue that point to it are both read. An issue name matches its key without case
    or its numeric id as spelled."""
    named_key = str(issue_row["key"])
    named_id = str(issue_row["numeric_id"])
    wanted = {t.lower() for t in types if isinstance(t, str)}

    def allowed(link_type: dict, side: str) -> bool:
        if not wanted:
            return True
        description = link_type.get(side)
        return isinstance(description, str) and description.lower() in wanted

    found = set()
    rows = conn.execute("SELECT key, numeric_id, issuelinks FROM jira_issues").fetchall()
    for row in rows:
        links = store.jcol(row, "issuelinks")
        if not isinstance(links, list):
            continue
        same = isinstance(row["key"], str) and row["key"].lower() == named_key.lower()
        if same:
            for link in links:
                if not isinstance(link, dict):
                    continue
                link_type = link.get("type")
                if not isinstance(link_type, dict):
                    link_type = {}
                for ref_field, description in (
                    ("outwardIssue", "outward"),
                    ("inwardIssue", "inward"),
                ):
                    if allowed(link_type, description):
                        found.update(_jql_link_ref_names(link.get(ref_field)))
            continue
        other = set()
        if isinstance(row["key"], str) and row["key"]:
            other.add(row["key"].lower())
        if row["numeric_id"] is not None:
            other.add(str(row["numeric_id"]))
        if not other:
            continue
        for link in links:
            if not isinstance(link, dict):
                continue
            link_type = link.get("type")
            if not isinstance(link_type, dict):
                link_type = {}
            if _jql_link_ref_matches(link.get("outwardIssue"), named_key, named_id):
                if allowed(link_type, "inward"):
                    found.update(other)
            if _jql_link_ref_matches(link.get("inwardIssue"), named_key, named_id):
                if allowed(link_type, "outward"):
                    found.update(other)
    return found


def _key_from_jql(jql: str, conn, ids):
    """A test of a row for the `key`, `issuekey` and `id` clauses in ``jql``, or ``None`` when it
    carries none.

    Measured on Jira Cloud on 2026-11-28, on a site of one project of six issues: `key = K`,
    `key = k` (the key in lower case) and `issuekey = K` kept the issue keyed K, `id = N` the issue
    whose id is N, and `key in (K, L)` the two issues named; `key != K` kept the five others, and a
    key no issue has, in the project or in a project the site does not have, kept none. On the same
    site on 2026-12-01, `!=` and `in` kept under `issuekey` and `id` what they keep under `key`, `k`
    inside `in` or `!=` and a quoted K or N what the value unquoted keeps, and K with a zero before
    its number, or `0N`, none; `key not in (K)` and `id not in (N)` kept the five others, and
    `issuekey not in (K, L)` the four others.

    On 2026-12-01, `key = 10006` and `id = SCRUM-7` both kept SCRUM-7, whose id was 10006.
    `key is EMPTY`, `key = EMPTY` and `key = null` kept none and `key is not EMPTY` all six.

    Measured on Jira Cloud with `GET /rest/api/3/search/jql` on 2027-01-01: `key`, `issuekey` and
    `id` under `>`, `>=`, `<` and `<=` order issues of the operand's project by the number after
    the last `-` as an integer, so `key > K-99` kept K-101 onwards and `key < K-3` kept K-1 and
    K-2, and a range kept no issue of another project even beside no project clause or beside a
    project list. The operand is resolved to an issue as `=` resolves it, by key in any case or by
    numeric id, and the comparison is against that issue's current key; an operand naming no issue,
    such as one with a leading zero, an id with a leading zero, `99`, an unknown key, a fraction
    or `EMPTY`, kept none. Quoted and lower-case operands and upper-case field names behaved as
    their plain forms did.

    Also measured on that date and endpoint: a function call names no issue under `=`, `in`, `!=`,
    `not in` or a range, so `key = nosuch()`, `key = K()` and `key = currentUser()` kept none,
    `key != K()` and `key not in (K())` every issue, and a mixed list such as `key in (K, L())`
    kept K while `key not in (K, L())` kept everything except K. `linkedIssues` was evaluated under
    `key`, `issuekey` and `id`: it named the issues linked to its argument in either direction, by
    key in any case or numeric id, with an optional link-type argument matching the link's
    description seen from the named issue in lower case, so a type's name kept none. A range with
    any function call kept none. The tree turns `>` under `NOT` into `<=`, so the range operators
    read under `NOT` as well.

    Each issue has both a key and an id. Equality compares keys without case and ids as spelled;
    ranges compare an issue's key with the resolved operand's key in the same project, by the
    integer suffix. Values of another shape leave their equality clause unread."""

    def names(row):
        return {row["key"].lower(), str(row["numeric_id"])}

    def call(name: str, args: list[str]) -> set[str]:
        issue = _jql_key_issue(conn, args[0], ids) if name == "linkedissues" and args else None
        linked = set() if issue is None else _jql_linked_issue_names(conn, issue, args[1:])
        return {value for value in linked if _JQL_KEY_VALUE.fullmatch(value)}

    fields = dict.fromkeys(("key", "issuekey", "id"), names)
    clauses = _jql_value_clauses(jql, fields, empty_as_none=True, call=call)
    named = _jql_members_test(
        [
            clause
            for clause in clauses
            if all(v is None or _JQL_KEY_VALUE.fullmatch(v) for v in clause[1])
        ],
        fields,
    )
    tokens, starts = _jql_clause_starts(jql, fields)
    ranges = []
    for i, _ in starts:
        op = tokens[i + 1][0] if i + 1 < len(tokens) else None
        if op not in ("<", "<=", ">", ">=") or i + 2 >= len(tokens) or not tokens[i + 2][2]:
            continue
        called = i + 3 < len(tokens) and tokens[i + 3][0] == "("
        issue = None if called else _jql_key_issue(conn, _jql_text(tokens[i + 2][0]), ids)
        operand = None if issue is None else _jql_key_position(issue["key"])
        ranges.append((_JQL_COMPARISONS[op], operand))
    if not ranges:
        return named

    def matches(row) -> bool:
        project, number = _jql_key_position(row["key"])
        return all(
            operand is not None and operand[0] == project and compare(number, operand[1])
            for compare, operand in ranges
        ) and (named is None or named(row))

    return matches


def _jql_word(tokens, i: int) -> str | None:
    """Token ``i`` in lower case when it is an unquoted word, else ``None``."""
    if 0 <= i < len(tokens) and tokens[i][2] and tokens[i][0][0] not in "\"'":
        return tokens[i][0].lower()
    return None


def _jql_clause_starts(jql: str, fields):
    """The tokens of ``jql``, one clause or several joined by `AND`, and, for each clause on a field
    named in ``fields``, the index of the token naming it with that name in lower case."""
    parser = _JqlParser(jql)
    parser.parse()
    tokens = parser.tokens

    def opens_clause(i: int) -> bool:
        return i == 0 or tokens[i - 1][0] in ("(", "&&", "&") or _jql_word(tokens, i - 1) == "and"

    starts = []
    for i in range(len(tokens)):
        # A field is read in quotes too, as `_jql_field` records.
        name = _jql_text(tokens[i][0]).lower() if tokens[i][2] else None
        if name in fields and opens_clause(i):
            starts.append((i, name))
    return tokens, starts


def _jql_value_clauses(
    jql: str, fields, with_is: bool = True, *, empty_as_none: bool = False, call=None
):
    """The `=`, `!=`, `in`, `not in`, `is` and `is not` clauses ``jql`` puts on a field named in
    ``fields``, each as the field, its values and whether it is negated. A value is its text,
    unquoted, or ``None`` in place of an unquoted `EMPTY` or `null` when ``empty_as_none`` is true.
    An `is` clause is kept only when its value is `EMPTY` or `null` and ``with_is`` is true. A
    function call stands for the values ``call`` returns for its name, in lower case, and its
    arguments, and a clause with one is left out when ``call`` is ``None``."""
    tokens, starts = _jql_clause_starts(jql, fields)

    def word(i: int) -> str | None:
        return _jql_word(tokens, i)

    def raw(i: int) -> str | None:
        return tokens[i][0] if 0 <= i < len(tokens) else None

    def value(i: int) -> str | None:
        if empty_as_none and word(i) in ("empty", "null"):
            return None
        return _jql_text(tokens[i][0])

    def read(i: int) -> tuple[list | None, int]:
        """The values token ``i`` stands for, ``None`` for a call left out, and the token past
        them."""
        if raw(i + 1) != "(":
            return [value(i)], i + 1
        if call is None:
            return None, i + 1
        args, j, depth = [], i + 2, 1
        while depth and raw(j) is not None:
            depth += {"(": 1, ")": -1}.get(raw(j), 0)
            if depth == 1 and tokens[j][2]:
                args.append(_jql_text(tokens[j][0]))
            j += 1
        return list(call(_jql_text(tokens[i][0]).lower(), args)), j

    clauses = []
    for i, text in starts:
        if raw(i + 1) in ("=", "!=") and i + 2 < len(tokens) and tokens[i + 2][2]:
            values, _ = read(i + 2)
            negate = raw(i + 1) == "!="
        elif not with_is and word(i + 1) == "is":
            continue
        elif word(i + 1) == "is" and word(i + 2) in ("empty", "null"):
            values, negate = [value(i + 2) if empty_as_none else word(i + 2)], False
        elif (word(i + 1), word(i + 2)) == ("is", "not") and word(i + 3) in ("empty", "null"):
            values, negate = [value(i + 3) if empty_as_none else word(i + 3)], True
        else:
            negate = word(i + 1) == "not"
            j = i + 2 if negate else i + 1
            if word(j) != "in" or "(" not in (raw(j + 1), raw(j + 2)):
                continue
            if raw(j + 1) != "(":  # a function call in place of the list
                values, _ = read(j + 1)
            else:
                values, j = [], j + 2
                while values is not None and raw(j) not in (")", None):
                    if raw(j) == "(":
                        values = None
                    elif tokens[j][2]:
                        more, j = read(j)
                        values = None if more is None else values + more
                    else:
                        j += 1
        if values is not None:
            clauses.append((text, values, negate))
    return clauses


def _labels_from_jql(jql: str):
    """A test of a row for the `labels` clauses in ``jql``, or ``None`` when it carries none.

    Measured on Jira Cloud on 2026-11-28, on a site of one project of six issues, one of which
    carried two labels, L and M: `labels = L`, `labels = "L"` and L in upper case kept that issue,
    and a prefix of L none; `labels in (L, nosuch)` kept that issue and `labels in (nosuch)` none.
    `labels != L`, `labels not in (L)` and `labels not in (L, M)` kept none, leaving out the five
    issues with no label too. `labels is EMPTY` kept those five, `labels is not EMPTY` the one and
    `labels = L AND labels = M` the one. On 2026-12-06, on that project of twelve issues with no
    label, `labels = EMPTY`, `= null`, `= NULL`, `in (EMPTY)` and `in (nosuch, EMPTY)` kept all
    twelve, as `is EMPTY` did, and `= "EMPTY"`, `= "empty"`, `!= EMPTY` and `not in (EMPTY)` none,
    as `is not EMPTY` did.

    So a value is compared with each label, both in lower case, and an unquoted `EMPTY` or `null`
    names an issue with no label. `=`, `in` and `is` keep an issue a value names, and `!=`,
    `not in` and `is not` an issue that has a label and none of those named. Each clause narrows
    the answer, as `AND` does. Left unread: `~`, a function call, and `is` with another value."""
    clauses = _jql_value_clauses(jql, {"labels"}, empty_as_none=True)
    return _jql_members_test(clauses, {"labels": _jql_labels})


def _jql_labels(row) -> set[str]:
    return {label.lower() for label in store.jcol(row, "labels")}


def _jql_members_test(clauses, members):
    """A test of a row for ``clauses`` from `_jql_value_clauses` with ``empty_as_none``, or
    ``None`` when there are none. ``members`` maps each clause's field to the set of names and ids,
    in lower case, a row carries on it. `=`, `in` and `is` keep a row a value names, or one with no
    member for ``None``; `!=`, `not in` and `is not` keep a row that has a member and none named."""
    if not clauses:
        return None
    tests = [
        (members[field], {v.lower() for v in values if v is not None}, None in values, negate)
        for field, values, negate in clauses
    ]

    def matches(row):
        read = {}  # each field's members, read once per row however many clauses name it
        for of, named, empty, negate in tests:
            have = read[of] if of in read else read.setdefault(of, of(row))
            if negate:
                kept = bool(have) and have.isdisjoint(named)
            else:
                kept = not have.isdisjoint(named) or (empty and not have)
            if not kept:
                return False
        return True

    return matches


def _jql_named(prefix: str, names) -> set[str]:
    """The names, in lower case, and ids of the resolutions, components or fix versions ``names``,
    each id built from ``prefix`` and its name as `_jira_issue` serves it."""
    return {n.lower() for n in names} | {str(synth.github_user_id(prefix + n)) for n in names}


def _jql_resolution(row) -> set[str]:
    return _jql_named("res:", [row["resolution"]] if row["resolution"] else [])


def _jql_components(row) -> set[str]:
    return _jql_named("comp:", store.jcol(row, "components"))


def _jql_fix_versions(row) -> set[str]:
    return _jql_named("ver:", store.jcol(row, "fix_versions"))


#: The names and ids a `resolution`, `component` or `fixVersion` clause compares, per field.
_JQL_MEMBER_FIELD = {
    "resolution": _jql_resolution,
    "component": _jql_components,
    "components": _jql_components,
    "fixversion": _jql_fix_versions,
    "fixversions": _jql_fix_versions,
}


def _members_from_jql(jql: str):
    """A test of a row for the `resolution`, `component` and `fixVersion` clauses in ``jql``, or
    ``None`` when it carries none.

    Measured on Jira Cloud on 2026-12-15, `GET /rest/api/3/search/jql` read anonymously on a public
    project of 73 issues, each answer compared with the issues read once with `fields=*all`. 9 had
    a resolution, 6 `Done`, 2 `Won't Do` and 1 `Duplicate`: `resolution = Done`, `= done`, `=` its
    id and `in (Done, Nope)` kept the 6, `in (Done, Duplicate)` 7; `= Unresolved`, `= "unresolved"`,
    `is EMPTY` and `= EMPTY` the 64 with none, `in (Unresolved, Done)` 70; `!= Done`,
    `not in (Done)` and `not in (Unresolved, Done)` the 3 with another resolution; `!= Unresolved`,
    `is not EMPTY` and `!= Nope` the 9, and `= Nope` none. 36 had one component, 9 of them C and 6
    D: `component = C`, `= c`, `=` its id, `in (C, Nope)` and `components = C` kept the 9,
    `in (C, D)` 15, `in (C, EMPTY)` 46, `is EMPTY` and `= EMPTY` the 37 with none, `!= C` and
    `not in (C)` 27, `!= Nope` and `is not EMPTY` 36, and `= Nope` none. 18 had a fix version, 5 of
    them V and 8 W: `fixVersion = "V"`, `= "v"` and `fixVersions = "V"` kept the 5, `=` W's id the
    8, `in ("V", EMPTY)` 60, `is EMPTY` 55, `!= "V"` 13, `not in ("V", "W")` 5, and `!= nope` and
    `is not EMPTY` 18; `= nope` none.

    So a value is compared with each name in lower case and with each id as spelled, and
    `Unresolved` in any case, quoted or not, names an issue with no resolution as `EMPTY` does; the
    rest is `_jql_members_test`. Left unread: `~`, a range operator, and a function call such as
    `unreleasedVersions()`."""
    clauses = _jql_value_clauses(jql, _JQL_MEMBER_FIELD, empty_as_none=True)
    for field, values, _ in clauses:
        if field == "resolution":
            values[:] = [None if (v or "").lower() == "unresolved" else v for v in values]
    return _jql_members_test(clauses, _JQL_MEMBER_FIELD)


#: The status, status category, issue type or priority each field's clause is compared with: the
#: one the issue serves.
_JQL_NAME_FIELD = {
    "status": lambda row: _jira_status(row["status"]),
    "statuscategory": lambda row: _jql_status_category(row["status"]),
    "issuetype": lambda row: _issuetype(row["issuetype"], row["key"]),
    "type": lambda row: _issuetype(row["issuetype"], row["key"]),
    "worktype": lambda row: _issuetype(row["issuetype"], row["key"]),
    "priority": lambda row: _jira_priority(row["priority"]),
}


def _jira_priority(priority: str | None) -> dict:
    """The `id` and `name` of the `priority` an issue serves: the corpus's, or `Medium` where it
    states none. A name that is one of :data:`_JIRA_PRIORITY_RANK` in another case serves that
    priority's id, as Jira reads a priority's name in any case."""
    name = priority or "Medium"
    ranked = name.title() if name.lower() in _JIRA_PRIORITY_RANK else name
    return {"id": str(synth.github_user_id("prio:" + ranked)), "name": name}


def _jql_status_category(status: str) -> dict:
    """The status category a `statusCategory` clause is compared with: its name, its id as text and,
    as `aliases`, its key, with `complete` for `Done`."""
    category = _status_category(status)
    aliases = {category["key"]} | ({"complete"} if category["key"] == "done" else set())
    return {"id": str(category["id"]), "name": category["name"], "aliases": aliases}


def _name_from_jql(jql: str):
    """A test of a row for the status, status category, issue type and priority clauses in ``jql``,
    or ``None`` when it carries none.

    Measured on Jira Cloud on 2026-11-28, on a site of one project of six issues, four `To Do` and
    two `In Progress`: `status = "To Do"` and `status = "to do"` kept the four `To Do` issues,
    `status = "In Progress"` the two others, `status in ("To Do", "In Progress")` all six and
    `status != "To Do"` the two `In Progress`; `status = Done` and `status = "No Such Status"` kept
    none. `issuetype = Task` kept four of the six and `issuetype = Nope` none.

    On the same site on 2026-12-01, `type` kept what `issuetype` keeps under `=`, `!=`, `in` and
    `not in`, and `not in` the issues whose status or type it does not name. An id kept what the
    name of its status or type keeps, as `status = 10000`, `status = "10001"`, `issuetype = 10003`
    and `type = 10004` did, and `99999` kept none. Under `status`, `= EMPTY`, `= null`,
    `in (EMPTY)`, `is EMPTY` and `= "EMPTY"` kept none, as `issuetype = null` and
    `issuetype is EMPTY` did, and `!= EMPTY`, `!= null`, `not in (EMPTY)` and `is not EMPTY` all
    six. `"TO DO"` kept the `To Do` issues and `Tas` with a Kelvin sign (U+212A) after it the four
    tasks, where `" To Do"`, `"To  Do"`, `"To Do "`, `"İn Progress"` (U+0130), `"ın progress"`
    (U+0131) and `"In Progreſs"` (U+017F) kept none.

    Jira Cloud GET /rest/api/3/search/jql measured on 2026-12-16 kept the same keys for `workType`,
    `WORKTYPE` and `worktype` as for `issuetype` under `=`, `!=`, `in`, `not in`, `is EMPTY` and
    `is not EMPTY`, including a quoted field name and `ORDER BY` in either direction.

    The same endpoint measured on 2026-12-15, on a project with issues of each of the five
    priorities, kept the `High` issues for `priority = High`, `= high`, `= 2` (its id), `= "2"` and
    `in (High, Nope)`, all but the `Medium` ones for `!= Medium`, and none for `= Nope`,
    `is EMPTY` and `= EMPTY`, where `!= Nope` and `is not EMPTY` kept every issue. On a project of
    `To Do`, `In Progress` and `Done` issues, `statusCategory = Done`, `= done`, `= Complete` and
    `= 3` kept the `Done` issues, `= indeterminate` (its key) and `= 4` the `In Progress` ones,
    `= new` and `= 2` the `To Do` ones, `!= Done` and `not in (Done)` the `To Do` and
    `In Progress` ones, and `= Nope` and `is EMPTY` none.

    So a value is compared with the name the issue serves, both in lower case, or with its id, and
    with a status category's key too, and each clause narrows the answer, as `AND` does. `EMPTY`
    and `null` name no issue, as every issue serves a status, a type and a priority. Left unread:
    `was`, `changed`, a function call, and `is` with another value."""
    clauses = _jql_value_clauses(jql, _JQL_NAME_FIELD)
    if not clauses:
        return None
    tests = [
        (_JQL_NAME_FIELD[field], {value.lower() for value in values} - {"empty", "null"}, negate)
        for field, values, negate in clauses
    ]

    def named(served: dict, values: set[str]) -> bool:
        return (
            served["name"].lower() in values
            or served["id"] in values
            or not values.isdisjoint(served.get("aliases", ()))
        )

    return lambda row: all(named(served(row), values) != negate for served, values, negate in tests)


#: The priorities a `<`, `<=`, `>` or `>=` clause on `priority` ranks, from the lowest up, in lower
#: case: the five of the site `_priority_rank_from_jql` was measured on.
_JIRA_PRIORITY_RANK = ("lowest", "low", "medium", "high", "highest")


def _priority_rank_from_jql(jql: str):
    """A test of a row for the `<`, `<=`, `>`, `>=` and `~` clauses on `priority` in ``jql``, or
    ``None`` when it carries none.

    On the project :func:`_name_from_jql` measured the priorities on, on 2026-12-15, the same
    endpoint kept the `High` and `Highest` issues for `priority > Medium` and `> 3`, the id of
    `Medium`, those and the `Medium` ones for `>= Medium`, the `Low` and `Lowest` ones for
    `< Medium`, those and the `Medium` ones for `<= Medium`, and none for `> Nope` and `~ High`.

    So a value is a priority's name in any case or its id, and a comparison keeps the issues
    ranked on that side of it. A value that names none of the five, and `~`, keep nothing, and an
    issue whose priority is none of the five is kept by no comparison."""
    tokens, starts = _jql_clause_starts(jql, {"priority"})
    by_id = {_jira_priority(name.title())["id"]: n for n, name in enumerate(_JIRA_PRIORITY_RANK)}

    def rank(name: str) -> int | None:
        name = name.lower()
        if name in _JIRA_PRIORITY_RANK:
            return _JIRA_PRIORITY_RANK.index(name)
        return by_id.get(name)

    tests = []
    for i, _ in starts:
        op = tokens[i + 1][0] if i + 1 < len(tokens) else None
        if op not in ("<", "<=", ">", ">=", "~") or i + 2 >= len(tokens) or not tokens[i + 2][2]:
            continue
        if i + 3 < len(tokens) and tokens[i + 3][0] == "(":  # a function call
            continue
        if op == "~":
            return lambda row: False
        tests.append((_JQL_COMPARISONS[op], rank(_jql_text(tokens[i + 2][0]))))
    if not tests:
        return None

    def matches(row) -> bool:
        served = rank(_jira_priority(row["priority"])["name"])
        return all(
            served is not None and value is not None and compare(served, value)
            for compare, value in tests
        )

    return matches


#: The date each field's clause is compared with, by the names `field` lists for it in
#: `clauseNames`, as :func:`_jql_date` reads it.
_JQL_DATE_FIELDS = {
    **dict.fromkeys(("created", "createddate"), "created"),
    **dict.fromkeys(("updated", "updateddate"), "updated"),
    **dict.fromkeys(("resolved", "resolutiondate"), "resolved"),
    **dict.fromkeys(("duedate", "due"), "due"),
}
_JQL_COMPARISONS = {
    "=": eq,
    "<": lt,
    "<=": le,
    ">": gt,
    ">=": ge,
}
_JQL_DATE = re.compile(
    r"([0-9]{4})([-/])([0-9]{1,2})\2([0-9]{1,2})(?: ([0-9]{1,2}):([0-9]{2})(?::[0-9]{2})?)?"
)
_JQL_RELATIVE_DATE = re.compile(
    r"([+-]?)([0-9]{1,9}[wdhm](?: [0-9]{1,9}[wdhm])*)", flags=re.IGNORECASE | re.ASCII
)
_JQL_UNIT_SECONDS = {"w": 604800, "d": 86400, "h": 3600, "m": 60}


def _jql_moment(value: str, now: float, *, quoted: bool = False) -> float:
    """The epoch second a date value names at ``now``: a date, its midnight when it has no time, in
    UTC as the users served here are, an offset from ``now`` of one or more terms, the sign before
    the first covering them all, or an integer with no unit: unquoted, milliseconds since the epoch,
    and NaN past Java's `long`; quoted, minutes from ``now``, and minus infinity, before every
    moment, past 2**62 milliseconds either way. A day past the end of its month, up to 31, names the
    month's last day, `24:00` the next midnight, and seconds are dropped. NaN, which no comparison
    matches, for any other value.

    Measured on Jira Cloud on 2026-12-03, on a project of twelve issues and a user at UTC+9, under
    `>=`: `-1D`, `-24H` and `-60M` kept what `"-1d"`, `-24h` and `-60m` kept, `"-2w 4d"` two issues
    created 17 days before beside those `-2w` kept, `"2026-11-16 11:02:20"` one created at 11:02:16
    on 2026-11-16, `"2026-11-16 24:00"` none of that date's, and `"2026-1-5"`, `"2026-11-16 9:05"`
    and `"2026-02-30"` what a date there keeps, where `-1y`, `"-2w4d"`, `"-2w -4d"`,
    `"0000-01-01"`, `"2026-11-16T11:00"`, `"16/Nov/26"` and `"2026-11-16 25:00"` kept none, as
    `-1y`, `"0000-01-01"`, `"2026-1-5"`, `"2026-02-30"`, `"2026-11-16 25:00"` and
    `"2026-11-16 11:60"` did under `<`. On the same site and date: unquoted `1790812800000`,
    `01790812800000`, `1794794542095` (exact millisecond match), `1790812800`, `0` and `-2880`
    compared as milliseconds since the epoch (`1790812800000.5` matched neither `>=` nor `<`),
    while quoted `"-1440"`, `"-2880"`, `"-43200"`, `"1"` and `"1790812800000"` compared as minutes
    from ``now``. On 2026-12-05, unquoted, `9223372036854775807` kept none under `>=` and every
    issue under `<`, where `9223372036854775808` and 400 nines, with or without a minus, kept none
    under either; quoted, `"76861433640456"` kept none under `>=`, where `"76861433640457"`, the
    first count of minutes past 2**62 milliseconds, kept every issue, and `"9223372036854775807"`,
    `"-153722850000000"` and 400 nines, with or without a minus, kept every issue under `>=` and
    none under `<`."""
    if relative := _JQL_RELATIVE_DATE.fullmatch(value):
        terms = relative[2].lower().split(" ")
        offset = sum(int(term[:-1]) * _JQL_UNIT_SECONDS[term[-1]] for term in terms)
        return now - offset if relative[1] == "-" else now + offset
    if date := _JQL_DATE.fullmatch(value):
        year, month, day, hour, minute = (int(part or 0) for part in date.group(1, 3, 4, 5, 6))
        if not (1 <= month <= 12 and 1 <= day <= 31 and minute < 60 and hour * 60 + minute <= 1440):
            return math.nan
        try:
            day = min(day, calendar.monthrange(year, month)[1])
            midnight = datetime(year, month, day, tzinfo=timezone.utc).timestamp()
        except ValueError:
            return math.nan
        return midnight + hour * 3600 + minute * 60
    if re.fullmatch("[+-]?[0-9]+" if quoted else "-?[0-9]+", value):
        # Past 19 digits the value is out of both ranges below, so ``int`` never reads a long one.
        number = int(value) if len(value.lstrip("+-0")) <= 19 else math.inf
        if quoted:
            return now + number * 60 if abs(number) * 60_000 <= 2**62 else -math.inf
        return number / 1000 if -(2**63) <= number < 2**63 else math.nan
    return math.nan


#: The functions of `_jql_date_function_moment` other than `now()`, and each one's own unit.
_JQL_DATE_FUNCTION = re.compile(r"(start|end)of(day|week|month|year)")
_JQL_FUNCTION_UNIT = {"day": "d", "week": "w", "month": "M", "year": "y"}
_JQL_FUNCTION_OFFSET = re.compile(r"([+-]?[0-9]+)([yMwdhm]?)", re.ASCII)


def _jql_date_function_moment(name: str, args: list[str], now: float) -> float | None:
    """The epoch second a call of the date function ``name`` with the argument tokens ``args``
    names at ``now``, in UTC; NaN, which no comparison matches, for a call that names none; and
    ``None`` for a function that is none of these. `now()` is ``now``. `startOfDay`, `startOfWeek`,
    `startOfMonth` and `startOfYear`, their names in any case, are the first moment of the current
    day, week (from its Sunday), month or year, and `endOf…` its last, a millisecond before the next
    one starts. One argument, quoted or not, moves it: a whole number and one of `y`, `M`, `w`, `d`,
    `h` and `m`, or no unit for the function's own. Weeks, days, hours and minutes are added to the
    moment; months and years move the period, keeping the day of the month or the month's last, and
    an `endOf…` is then the end of the period moved to.

    Measured on Jira Cloud on 2026-12-15, `GET /rest/api/3/search/jql`, on three projects of 245
    issues: `created >= startOfDay(-120)`, `startOfDay("-120d")` and `startofday(-120d)` kept the
    14 created since that midnight and `endOfDay(-120)` the 13 after that day; `startOfWeek(-52)`
    kept the 37 since that Sunday, and six other `startOfWeek(-n)` an issue created on the Sunday
    starting theirs; `startOfDay(-20w)`, `(-6M)` and `(-2y)` kept 17, 21 and 68;
    `startOfMonth(-3)` kept the 11 created since 2026-09-01 and `endOfMonth(-3)` the 7 after
    September; `startOfMonth(-120d)` kept the 16 from 120 days before this month and
    `startOfYear(-3M)` the 54 since 2025-10-01; `startOfYear()`, `startOfYear(-1)` and
    `endOfYear(-1)` kept 35, 68 and 35; and `startOfDay(foo)`, `(-1.5)`, `("")`, `now(-120d)` and
    `nosuch()` kept none. `duedate = endOfDay(-1937)` kept the issues due that day (at
    `_date_from_jql`), where Confluence's `endOfDay()` is the next midnight and its week starts on a
    Monday (:func:`_cql_date_function_moment`). Not measured: an argument with `+` or a second
    argument, `M` or `y` on a week, and a day of the month that the month moved to lacks.

    Real reads the offset's digits as a Java `int`, their leading zeros as none, and a number that
    does not fit one moves nothing. On Jira Cloud on 2026-12-20 and 2026-12-24, on a project of
    twelve issues, the last six of 2026-12-02, `created >= startOfDay(-2147483647)` kept all twelve
    and `startOfDay(-2147483648)` and `startOfDay(-` and 5,000 nines `)`, quoted or not, none;
    `startOfMonth(-2147483648)` kept the six of `startOfMonth()`, and `startOfMonth(-0000000000001)`
    the eight of `startOfMonth(-1)`. A month or year move reaches years `datetime` does not hold:
    `startOfYear(-292000000)` kept all twelve and `startOfYear(-293000000)` none. The years here are
    those of `_cql_apply_offset`, and a move past them names no moment."""
    name = name.lower()
    if name == "now":
        return math.nan if args else now
    if not (period := _JQL_DATE_FUNCTION.fullmatch(name)):
        return None
    offset = _JQL_FUNCTION_OFFSET.fullmatch(_jql_text(args[0])) if len(args) == 1 else None
    if args and not offset:
        return math.nan
    day = datetime.fromtimestamp(now // 86400 * 86400, timezone.utc)
    start = {
        "day": day,
        "week": day - timedelta(days=(day.weekday() + 1) % 7),
        "month": day.replace(day=1),
        "year": day.replace(month=1, day=1),
    }[period[2]]
    own = _JQL_FUNCTION_UNIT[period[2]]
    number, unit = (offset[1], offset[2] or own) if offset else ("", own)
    digits = number.lstrip("+-0")
    amount = int(digits or 0) if len(digits) <= 10 else 0
    if amount > JAVA_INT[1]:
        amount = 0
    moves = [(-amount if number.startswith("-") else amount, unit)]
    if period[1] == "end":  # of the period a month or year move lands in, or of this one, moved
        moves.insert(1 if unit in "My" else 0, (1, own))
    moment = int(start.timestamp())
    for amount, unit in moves:
        moment, failed = _cql_apply_offset(moment, timezone.utc, amount, unit)
        if failed:
            return math.nan
    return moment - 0.001 if period[1] == "end" else moment


def _jql_date(row, field: str) -> float | None:
    """An issue's date for ``field``, a value of `_JQL_DATE_FIELDS`, in epoch seconds, or ``None``
    when it has none: its due date's midnight, ``None`` for one that is not a `YYYY-MM-DD` date, and
    its resolution date as `_jira_issue` serves it, ``None`` where that is `null`."""
    if field == "due":
        try:
            due = datetime.strptime(row["duedate"], "%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        return due.replace(tzinfo=timezone.utc).timestamp()
    if field == "resolved":
        return row["resolution_ts"] or None
    return _jira_times(row)[field == "updated"]


def _date_from_jql(jql: str):
    """A test of a row for the `created`, `updated`, `resolved` and `duedate` clauses in ``jql``,
    or ``None`` when it carries none.

    Measured on Jira Cloud on 2026-11-28, on a site of one project of six issues, two created on
    2026-11-16 and four on 2026-09-03: `created >= "2026-03-01"` kept all six and
    `created < "2026-02-01"` none; `created >= "2026-11-01"` kept the two and
    `created < "2026-11-01"` the four; `created > "2026-09-03" AND created < "2026-11-16"` kept
    four, those of the first date; `updated >= "2026-10-01"` kept three and
    `updated >= "2030-01-01"` none; `created >= -30d` kept the two and `created >= -1d` none; and
    `created = "2026-11-16"`, `created >= nope` and `created >= "2026-13-45"` kept none, at 200.

    Measured on Jira Cloud on 2026-12-15, `GET /rest/api/3/search/jql`, on three projects of 245
    issues, 175 of them resolved: `resolved >= "2026-01-01"` and the same with `resolutiondate`
    kept 38 and `resolved < "2026-01-01"` 137; `resolved != "2026-01-01"`, `not in ("2026-01-01")`,
    `is not EMPTY` and `!= EMPTY` the 175, and `is EMPTY`, `= EMPTY` and `in (EMPTY)` the other 70;
    `created != "2026-01-01"`, `not in ("2026-01-01")`, `is not EMPTY`, `!= EMPTY` and
    `!= nosuch()`, and `updated != "2026-01-01"` and `is not EMPTY`, kept all 245, where
    `created is EMPTY`, `= EMPTY`, `in ("2026-01-01")`, `!= nope` and `< nosuch()`,
    `updated is EMPTY` and `resolved < nope` kept none. On a project of 862 issues, 51 with a due
    date, three of them due 2021-08-26, 1937 days back: `duedate = "2021-08-26"`, `in (…)`,
    `due = …`, `= startOfDay(-1937)` and `= endOfDay(-1937)` kept the three; `>=` the date,
    `startOfDay(-1937)` or `-1937d` kept 24 and `>` the date or `-1937d` 21; `<=` the date,
    `endOfDay(-1937)` or `-1937d` 30 and `<` the date, `startOfDay(-1937)` or `-1937d` 27;
    `!= "2021-08-26"` and `not in (…)` 48; `< now()`, `is not EMPTY` and `!= EMPTY` the 51;
    `is EMPTY` and `= EMPTY` the 811 others; and `>= "2021-08-26 12:00"`, `< "2021-08-26 12:00"`
    and `< nope` none.

    Measured on Jira Cloud on 2026-12-20, on a project of twelve issues, two of them due 2026-09-08
    and 2026-09-13: `duedate in (("2026-09-07"), "2026-09-08")` and
    `in ("2026-09-08", ("2026-09-07"))` kept the one due 2026-09-08,
    `not in (("2026-09-07"), "2026-09-08")` the other, and `in (("2026-09-08"), "2026-09-13")` both.

    So `created`, `updated` and `resolved` compare instants and `duedate` days, a value's UTC day
    and nothing for a date with a time. An unquoted `EMPTY` or `null` names an issue with no date.
    `=`, `in` and `is` keep an issue a value names, `!=`, `not in` and `is not` one that has the
    date and none named, and the comparisons one that has the date and compares. A value that
    names no moment keeps nothing, but `!=` with an unknown function keeps every issue. A list is
    read through the parentheses inside it. Not measured: a function among an `in` list's values,
    and a list mixing a value that names no moment with one that does, which keeps nothing here.

    Atlassian's "JQL fields" page says of `created` and `updated` that "if a time-component is not
    specified, midnight will be assumed", that results are relative to the user's time zone, and
    names the formats "yyyy/MM/dd HH:mm", "yyyy-MM-dd HH:mm", "yyyy/MM/dd" and "yyyy-MM-dd" and the
    relative units "w", "d", "h" and "m" (read 2026-12-03).

    Left unread: `~`, `is` with another value, and the history operators."""
    tokens, starts = _jql_clause_starts(jql, _JQL_DATE_FIELDS)
    now = time.time()

    def raw(j: int) -> str | None:
        return tokens[j][0] if 0 <= j < len(tokens) else None

    def value(j: int, day: bool) -> tuple[float | None, bool, int]:
        """The moment the value at token ``j`` names, its UTC day's midnight when ``day``, or
        ``None`` for an unquoted `EMPTY` or `null`; whether it calls a function
        `_jql_date_function_moment` does not know; and the token past it."""
        text, unknown, after = tokens[j][0], False, j + 1
        if raw(j + 1) == "(":
            after = j + 2
            while raw(after) not in (")", None):
                after += 1
            args = [token[0] for token in tokens[j + 2 : after] if token[2]]
            moment, after = _jql_date_function_moment(text, args, now), after + 1
            moment, unknown = (math.nan, True) if moment is None else (moment, False)
        elif _jql_word(tokens, j) in ("empty", "null"):
            return None, False, after
        else:
            plain = _jql_text(text)
            moment = _jql_moment(plain, now, quoted=text[0] in "\"'")
            if day and (date := _JQL_DATE.fullmatch(plain)) and date[5] is not None:
                moment = math.nan
        if day and math.isfinite(moment):
            moment = moment // 86400 * 86400
        return moment, unknown, after

    tests = []
    for i, name in starts:
        field, op, word = _JQL_DATE_FIELDS[name], raw(i + 1), _jql_word(tokens, i + 1)
        if op in _JQL_COMPARISONS or op == "!=":
            if i + 2 >= len(tokens) or not tokens[i + 2][2]:
                continue
            moment, unknown, _ = value(i + 2, field == "due")
            if unknown and op == "!=":
                continue
            values = [moment]
        elif word == "is":
            negate = _jql_word(tokens, i + 2) == "not"
            if _jql_word(tokens, i + 2 + negate) not in ("empty", "null"):
                continue
            op, values = "!=" if negate else "=", [None]
        else:
            negate = word == "not"
            j = i + 2 + negate
            if _jql_word(tokens, j - 1) != "in" or raw(j) != "(":
                continue
            op, values, j, depth = "!=" if negate else "=", [], j + 1, 1
            while depth and raw(j) is not None:
                if tokens[j][2]:
                    moment, _, j = value(j, field == "due")
                    values.append(moment)
                else:
                    depth += {"(": 1, ")": -1}.get(raw(j), 0)
                    j += 1
        tests.append((field, op, values))
    if not tests:
        return None
    if any(v is not None and math.isnan(v) for _, _, values in tests for v in values):
        return lambda row: False

    def hit(have: float | None, op: str, values: list) -> bool:
        if op == "=":
            return have in values
        if op == "!=":
            return have is not None and have not in values
        return None not in (have, values[0]) and _JQL_COMPARISONS[op](have, values[0])

    def kept(row) -> bool:
        return all(hit(_jql_date(row, field), op, values) for field, op, values in tests)

    return kept


def _jql_tests(jql: str, conn, caller: Caller, ids, known: Callable[[], set[str]]) -> list:
    """A test of a row for each reader of ``jql``, one clause or several joined by `AND`, that reads
    a clause of it. `project` and the text fields, which the store narrows by, are not among them.
    ``known`` is :func:`_assignee_history_from_jql`'s."""

    def person(field: str, email: Callable):
        test = _person_from_jql(jql, caller, field)
        return test and (lambda row: test(email(row)))

    tests = (
        person("assignee", lambda row: row["assignee_email"]),
        person("reporter", lambda row: row["reporter_email"] or row["author_email"]),
        person("creator", lambda row: row["author_email"]),
        _assignee_history_from_jql(jql, caller, known),
        _key_from_jql(jql, conn, ids),
        _name_from_jql(jql),
        _priority_rank_from_jql(jql),
        _date_from_jql(jql),
        _labels_from_jql(jql),
        _members_from_jql(jql),
    )
    return [test for test in tests if test is not None]


_JQL_TEXT_FIELDS = ("text", "summary", "description")

#: Each operator and the one that negates it. `CHANGED` has none.
_JQL_NEGATED = {
    **{"=": "!=", "~": "!~", "<": ">=", ">": "<="},
    **{"in": "not in", "is": "is not", "was": "was not", "was in": "was not in"},
}
_JQL_NEGATED |= {negation: operator for operator, negation in _JQL_NEGATED.items()}


def _jql_needs_tree(parser: _JqlParser) -> bool:
    """Whether the parsed query is one for :func:`_jql_tree_test`: it holds an `OR`, a `NOT` or a
    `!~` on a text field."""
    tokens = parser.tokens
    return not parser.joined_by_and or any(
        tokens[step[0] + 1][0] == "!~" and _jql_text(tokens[step[0]][0]).lower() in _JQL_TEXT_FIELDS
        for step in parser.steps
        if isinstance(step, tuple)
    )


def _jql_tree_test(conn, parser: _JqlParser, caller: Caller, request: Request, ids, known):
    """A test of a row for the whole parsed query, each clause read by the reader of its field.

    Measured on Jira Cloud on 2026-11-30, `GET /rest/api/3/search/jql`, on a site of one project
    (`SCRUM`) of six issues, `edited` in the summary of one and `backlot` in those of that one and
    another: `project = ZZNOPE OR project = SCRUM` and `project = SCRUM OR text ~ edited`, its sides
    in either order, kept all six, `project = ZZNOPE OR` with `text ~ edited` or `summary ~ edited`
    the one, and `project = SCRUM AND (text ~ edited OR text ~ backlot)`, and the same with
    `summary`, the two. `NOT project = SCRUM` kept none and `NOT project = ZZNOPE` all six;
    `NOT summary ~ edited` and `summary !~ edited` the five others, and `NOT text ~ edited` and
    `text !~ edited` none.

    So a `NOT` turns each clause under it to the operator that negates its own, as Atlassian says of
    `=`: "typing `field != value` is the same as typing `NOT field = value`"
    (https://support.atlassian.com/jira-software-cloud/docs/jql-operators/, read 2026-12-26), and a
    negated `text` clause keeps nothing. Read beyond those: `AND` binding tighter than `OR`, the
    other operators turned as `=` is (`NOT labels = L` leaves out an issue with no label, as
    `labels != L` does), `description` negated as `summary` is, and `changed`, which no operator
    negates, by the issues it leaves out.

    A clause no reader reads keeps every issue, under a `NOT` too, so it only widens the answer:
    ``x OR unread`` and `NOT unread` keep every issue and ``x AND unread`` those of ``x``."""
    tokens = parser.tokens

    def clause_test(start: int, stop: int, negated: bool):
        after = start + 1
        while _jql_word(tokens, after) in ("not", "in", "is", "was"):
            after += 1
        after = max(after, start + 2)
        operator = " ".join(token[0].lower() for token in tokens[start + 1 : after])
        if negated and operator in _JQL_NEGATED:
            operator, negated = _JQL_NEGATED[operator], False
        value = " ".join(token[0] for token in tokens[after:stop])
        field = _jql_text(tokens[start][0]).lower()
        if field in _JQL_TEXT_FIELDS and operator in ("~", "!~"):
            term = _text_from_jql(f"{field} ~ {value}")
            if term is None:
                return lambda row: True
            if field == "text" and operator == "!~":
                return lambda row: False
            column = {"summary": "title", "description": "content"}.get(field)
            found = store.search_documents(conn, term, "jira", ids, limit=None, column=column)
            keys = {row["key"] for row in found}
            return lambda row: (row["key"] in keys) == (operator == "~")
        clause = f"{tokens[start][0]} {operator} {value}"
        projects = _project_from_jql(conn, clause, request)
        if projects is not None:
            return lambda row: row["project"] in projects
        tests = _jql_tests(clause, conn, caller, ids, known)
        if not tests:
            return lambda row: True
        return lambda row: all(test(row) for test in tests) != negated

    steps = [clause_test(*step) if isinstance(step, tuple) else step for step in parser.steps]

    def kept(row) -> bool:
        answers = []
        for step in steps:
            if step in (and_, or_):
                right = answers.pop()
                answers[-1] = step(answers[-1], right)
            else:
                answers.append(step(row))
        return answers[0]

    return kept


# Jira Cloud has exactly three status categories; a status name maps to one of them.
_STATUS_CATEGORY = {
    "to do": (2, "new", "blue-gray", "To Do"),
    "open": (2, "new", "blue-gray", "To Do"),
    "backlog": (2, "new", "blue-gray", "To Do"),
    "selected for development": (2, "new", "blue-gray", "To Do"),
    "reopened": (2, "new", "blue-gray", "To Do"),
    "new": (2, "new", "blue-gray", "To Do"),
    "in progress": (4, "indeterminate", "yellow", "In Progress"),
    "in review": (4, "indeterminate", "yellow", "In Progress"),
    "in development": (4, "indeterminate", "yellow", "In Progress"),
    "blocked": (4, "indeterminate", "yellow", "In Progress"),
    "done": (3, "done", "green", "Done"),
    "closed": (3, "done", "green", "Done"),
    "resolved": (3, "done", "green", "Done"),
    "complete": (3, "done", "green", "Done"),
}


def _status_category(status: str) -> dict:
    cid, key, color, name = _STATUS_CATEGORY.get(
        (status or "").strip().lower(), (2, "new", "blue-gray", "To Do")
    )
    return {"id": cid, "key": key, "colorName": color, "name": name}


def _jira_status(status: str) -> dict:
    # Jira Cloud's status carries a `description`, `""` on a `To Do` status (2026-12-05); the
    # corpus records none, so it is served empty.
    return {
        "id": str(synth.github_user_id("status:" + status)),
        "name": status,
        "description": "",
        "statusCategory": _status_category(status),
    }


def _jira_actor(email: str, api: str = "") -> dict:
    email = email or "unknown"
    display = email.split("@")[0].replace(".", " ").replace("_", " ").title()
    aid = synth.atlassian_account_id(email)
    return {
        "accountId": aid,
        "accountType": "atlassian",
        "active": True,
        "displayName": display,
        "emailAddress": email,
        "avatarUrls": synth.avatar_urls(aid),
        "timeZone": "UTC",
        "self": f"{api}/user?accountId={aid}" if api else None,
    }


def _issue_key(request: Request, row) -> str:
    """The key this issue answers to — its own stored `key` column, whole.

    Nothing is composed here. The prefix and the suffix are joined at import by
    `resolve_jira_keys`, at the one moment the project's prefix is settled for the whole corpus, so
    a stated key and a derived one are the same kind of value by the time they reach here.

    Asserted, not defensively re-derived: every jira row gets a key at import (`resolve_jira_keys`
    raises rather than leave one NULL), so reaching this with a NULL one is a bug upstream. A silent
    re-derive would serve a PROBED row's synthesized suffix instead of failing where the problem
    is."""
    assert row["key"] is not None, "jira: a row reached the serializer with no key"
    return row["key"]


def _jira_ref(request: Request, row) -> dict:
    status = row["status"]
    return {
        "id": row["numeric_id"],
        "key": _issue_key(request, row),
        "self": f"{_jira_api(request)}/issue/{row['numeric_id']}",
        "fields": {
            "summary": row["title"],
            "status": {
                "name": status,
                "description": "",
                "statusCategory": _status_category(status),
            },
            "priority": {"name": row["priority"] or "Medium"},
            "issuetype": {"name": row["issuetype"]},
        },
    }


def _jira_comment(c, api: str, issue_id: int) -> dict:
    ts = c["created_ts"] if c["created_ts"] is not None else synth.epoch(str(c["id"]))
    actor = _jira_actor(c["author_email"], api)
    cid = synth.atlassian_comment_id(c["id"])
    return {
        "id": cid,
        # The numeric ids of the issue and the comment (Jira Cloud, `/2` and `/3`, 2026-10-25).
        "self": f"{api}/issue/{issue_id}/comment/{cid}",
        "author": actor,
        "body": _jira_body(api, c["body"]),
        "updateAuthor": actor,
        "created": synth.jira_datetime(ts),
        "updated": synth.jira_datetime(ts),
        "jsdPublic": True,
    }


# The `expand` member Jira Cloud serves on an issue, from GET issue and search/jql alike
# (2026-11-28 and 2026-12-03).
_JIRA_ISSUE_EXPAND = (
    "renderedFields,names,schema,operations,editmeta,changelog,versionedRepresentations"
)
_JIRA_FIELD_BY_ID = {f["id"]: f for f in _JIRA_FIELDS}

#: The fields Jira Cloud's field list marks not navigable, which `*navigable` drops: the five
#: `GET /rest/api/3/field` listed with `navigable: false` on 2026-11-28 (`attachment`, `comment`,
#: `issuerestriction`, `timetracking`, `worklog`), the difference between the 52 fields `*all`
#: served and the 47 `*navigable` served on the same site the same day.
_JIRA_FIELDS_NOT_NAVIGABLE = {f["id"] for f in _JIRA_FIELDS if not f.get("navigable", True)}


def _jira_fields_tokens(value: str | None) -> list[str] | None:
    """The tokens of a Jira `fields` query value, or None when it was not sent.

    Jira Cloud reads the value comma-separated, with a space or a tab around a name still
    naming it (`fields=summary, status` served `status` and `summary`, 2026-11-28), and a
    repeated parameter as one more comma-separated value (`fields=summary&fields=status`
    served both, same day). An empty value is the parameter unsent: `fields=` served the
    same 52 fields as no `fields` on `issue/{key}` the same day.
    """
    if not value:
        return None
    tokens = [part.strip(" \t") for part in value.split(",")]
    tokens = [token for token in tokens if token]
    return tokens or None


def _jira_apply_fields(fields: dict, tokens: list[str], default: str) -> dict:
    """The `fields` of an issue after Jira Cloud's `fields` parameter is applied.

    Jira Cloud, measured 2026-11-28 on `search/jql` and `issue/{key}`: a name keeps that
    field only, `*all` keeps every field, `*navigable` keeps every field its field list
    marks navigable, and `-name` drops a name from whatever the rest keeps. Names match
    case-sensitively, so `SUMMARY` keeps nothing, and `key` and `id` are not fields, so
    neither keeps anything. An empty result is the empty dict: the issue then carries no
    `fields` member at all, as `fields=nope` showed.

    A value of exclusions alone drops them from ``default``, the route's own selection:
    on 2026-12-05 `-description` served 51 of the 52 fields on `issue/{key}` and 46 on
    `search/jql`, which left out the five not navigable as well, while `nope,-description`
    served no `fields` on either.
    """
    drop = {token[1:] for token in tokens if token.startswith("-")}
    keep: set[str] = set()
    for token in [token for token in tokens if not token.startswith("-")] or [default]:
        if token == "*all":
            keep.update(fields)
        elif token == "*navigable":
            keep.update(k for k in fields if k not in _JIRA_FIELDS_NOT_NAVIGABLE)
        else:
            keep.add(token)
    return {k: fields[k] for k in fields if k in keep and k not in drop}


def _jira_expand_tokens(expand: str | None) -> set[str]:
    """The comma-separated parts of a Jira `expand` value, without the spaces and tabs around each.

    Jira Cloud reads them case-sensitively on `GET /rest/api/{2,3}/issue/{key}` and on
    `GET`/`POST /rest/api/3/search/jql` (2026-11-28 and 2026-12-03): `names` and `schema` add the
    matching map, and `NAMES` and `bogus` add neither. A part with a space or a tab around it still
    adds its map, which on GET issue is empty when the space or tab comes first (`_jira_issue`).
    """
    return {part.strip(" \t") for part in (expand or "").split(",")}


def _jira_expand_names(field_keys) -> dict[str, str]:
    return {k: _JIRA_FIELD_BY_ID[k]["name"] for k in field_keys if k in _JIRA_FIELD_BY_ID}


def _jira_expand_schema(field_keys) -> dict[str, dict]:
    # `parent`, `issuekey` and `thumbnail` have no schema in Jira Cloud's field list (2026-12-03).
    return {
        k: _JIRA_FIELD_BY_ID[k]["schema"]
        for k in field_keys
        if "schema" in _JIRA_FIELD_BY_ID.get(k, {})
    }


def _issuetype(name: str, seed: str) -> dict:
    name = name or "Task"
    subtask = name.lower() in ("sub-task", "subtask")
    return {
        "id": str(synth.github_user_id("itype:" + name)),
        "name": name,
        "subtask": subtask,
        "hierarchyLevel": -1 if subtask else 0,
        "iconUrl": f"https://jira.example.com/issuetype/{name.lower().replace(' ', '-')}.png",
    }


def _jira_times(row) -> tuple[int, int]:
    """The epoch seconds an issue was created and last updated, as it is served."""
    # `is not None`: an issue dated 1970-01-01T00:00:00Z stores 0 and must serve it.
    created = row["created_ts"] if row["created_ts"] is not None else synth.epoch(row["key"])
    updated = row["updated_ts"] if row["updated_ts"] is not None else created + 3600
    return created, updated


def _jira_issue(
    conn,
    request: Request,
    row,
    expand: str = "",
    fields_only: bool = False,
    fields_request: list[str] | None = None,
) -> dict:
    site, api = _site(request), _jira_api(request)
    created, updated = _jira_times(row)
    pkey = _project_key(conn, row["project"])
    project_id = _jira_project_id(conn, row["project"])
    reporter = _jira_actor(row["reporter_email"] or row["author_email"], api)
    creator = _jira_actor(row["author_email"], api)
    assignee = _jira_actor(row["assignee_email"], api) if row["assignee_email"] else None
    status = row["status"]
    resolution = (
        None
        if not row["resolution"]
        else {
            "id": str(synth.github_user_id("res:" + row["resolution"])),
            "name": row["resolution"],
            "description": "",
        }
    )
    fields = {
        "summary": row["title"],
        "description": _jira_body(api, row["content"]),
        "issuetype": _issuetype(row["issuetype"], row["key"]),
        "project": {
            # Jira Cloud issue/{key} and search/jql (2026-12-02) put self first and use the id.
            "self": f"{api}/project/{project_id}",
            "id": project_id,
            "key": pkey,
            "name": row["project"],
            "projectTypeKey": _JIRA_PROJECT_TYPE,
            "simplified": False,
            "avatarUrls": synth.avatar_urls("proj:" + pkey),
        },
        "status": _jira_status(status),
        "priority": {
            **_jira_priority(row["priority"]),
            "iconUrl": f"{site}/images/icons/priorities/{(row['priority'] or 'medium').lower()}.svg",
        },
        "labels": store.jcol(row, "labels"),
        "components": [
            {
                "id": str(synth.github_user_id("comp:" + c)),
                "name": c,
                "self": f"{api}/component/{synth.github_user_id('comp:' + c)}",
            }
            for c in store.jcol(row, "components")
        ],
        "created": synth.jira_datetime(created),
        "updated": synth.jira_datetime(updated),
        "creator": creator,
        "reporter": reporter,
        "assignee": assignee,
        "resolution": resolution,
        "resolutiondate": synth.jira_datetime(row["resolution_ts"])
        if row["resolution_ts"]
        else None,
        "duedate": row["duedate"],
        "fixVersions": [
            {"id": str(synth.github_user_id("ver:" + v)), "name": v, "released": False}
            for v in store.jcol(row, "fix_versions")
        ],
        "versions": [],
        "attachment": [],
        "votes": {"votes": 0, "hasVoted": False},
        "watches": {"watchCount": 0, "isWatching": False},
        "timetracking": {},
    }
    if not fields_only or fields_request is not None:
        # A search builds these too once it is sent `fields`: on 2026-12-05 `*all` served the
        # same fields on `search/jql` as on `issue/{key}`, and `fields=comment` the comment on both.
        cs = store.doc_comments(conn, "jira", row["key"])
        fields["comment"] = {
            "comments": [_jira_comment(c, api, row["numeric_id"]) for c in cs],
            "maxResults": len(cs),
            "total": len(cs),
            "startAt": 0,
        }
        fields["issuelinks"] = store.jcol(row, "issuelinks")
        subs = store.children(conn, "jira", row["key"])
        fields["subtasks"] = [_jira_ref(request, s) for s in subs]
        if row["parent_id"]:
            prow = store.get_document(conn, "jira", row["parent_id"])
            if prow:
                fields["parent"] = _jira_ref(request, prow)
        # The system fields a Jira Cloud GET issue also served on a task with no time logged:
        # `statusCategory` equal to `status.statusCategory`, the progress and time-tracking numbers
        # empty, and `statuscategorychangedate` a datetime (measured 2026-11-28, and on 2026-12-03
        # on each of 12 issues through API versions 2 and 3). On 2026-12-03
        # `statuscategorychangedate` was under a second after `created` on an issue whose status
        # never left its first category, and within a millisecond of the move on one moved to
        # another category. The corpus records no category change, so the date is the
        # resolution's, else the creation's.
        fields.update(
            {
                "statusCategory": dict(fields["status"]["statusCategory"]),
                "statuscategorychangedate": synth.jira_datetime(
                    row["resolution_ts"] if row["resolution_ts"] else created
                ),
                "progress": {"progress": 0, "total": 0},
                "aggregateprogress": {"progress": 0, "total": 0},
                "timespent": None,
                "timeestimate": None,
                "timeoriginalestimate": None,
                "aggregatetimespent": None,
                "aggregatetimeestimate": None,
                "aggregatetimeoriginalestimate": None,
                "workratio": -1,
                "worklog": {"startAt": 0, "maxResults": 20, "total": 0, "worklogs": []},
                "environment": None,
                "security": None,
            }
        )
    if fields_request is not None:
        # The `fields` parameter narrows the members served, on `search/jql` and on
        # `issue/{key}` alike (Jira Cloud, 2026-11-28; see `_jira_apply_fields`).
        fields = _jira_apply_fields(fields, fields_request, "*navigable" if fields_only else "*all")
    nid = row["numeric_id"]
    if fields_only and fields_request is None:
        # A search issue with no `fields` is the id alone (Jira Cloud, 2026-11-28).
        return {"id": str(nid)}
    issue = {
        "expand": _JIRA_ISSUE_EXPAND,
        "id": str(nid),
        "key": _issue_key(request, row),
        "self": f"{api}/issue/{nid}",
    }
    if not fields_only:
        # Jira Cloud put both maps before `fields`, and served `"names": {}` for ` names` and
        # `\tnames` where `names ` got the full map (2026-12-03).
        expand_tokens = _jira_expand_tokens(expand)
        unpadded = {part.rstrip(" \t") for part in expand.split(",")}
        if "names" in expand_tokens:
            issue["names"] = _jira_expand_names(fields) if "names" in unpadded else {}
        if "schema" in expand_tokens:
            issue["schema"] = _jira_expand_schema(fields) if "schema" in unpadded else {}
    if fields:
        # An empty selection carries no `fields` member at all (Jira Cloud, 2026-11-28:
        # `fields=nope` served the issue without one).
        issue["fields"] = fields
    if not fields_only and "changelog" in (expand or ""):
        hist = store.jcol(row, "changelog")
        issue["changelog"] = {
            "startAt": 0,
            "maxResults": len(hist),
            "total": len(hist),
            "histories": hist,
        }
    return issue


# ============================== Confluence ======================================


#: How a body's characters are written: storage writes each character HTML 4 names
#: (`codepoint2name`) as that entity but `Š` and `š`, view and export_view write only `"`, `&`, `<`
#: and `>` as entities, and every other character measured is itself in all three, `'` among them.
#: Measured against Confluence Cloud on pages on 2026-10-23, and with twelve of those characters on
#: a comment and a blog post on 2026-10-25.
_CONFLUENCE_STORAGE_ENTITIES = {
    cp: f"&{name};" for cp, name in codepoint2name.items() if cp not in (0x160, 0x161)
}
_CONFLUENCE_RENDERED_ENTITIES = str.maketrans(
    {'"': "&quot;", "&": "&amp;", "<": "&lt;", ">": "&gt;"}
)
#: A search row's escaped `title` and `excerpt` write `&`, `<`, `>`, `"` and `'` as these entities
#: and no other character changed, measured on `GET /wiki/rest/api/search` against Confluence Cloud
#: on 2026-12-15.
_CONFLUENCE_SEARCH_ENTITIES = str.maketrans(
    {'"': "&quot;", "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;"}
)
#: A search's `excerpt` mode, in exact case, to how many characters of the text a row's `excerpt`
#: keeps and whether it then escapes them. Any other value gives `""`.
_CQL_EXCERPT_MODES = {
    "highlight": (360, True),
    "highlight_unescaped": (360, False),
    "indexed": (50, True),
    "indexed_unescaped": (50, False),
}


def _storage(content: str) -> str:
    """Confluence storage format — XHTML with a leading structured macro, as the real
    editor emits (distinct from the rendered view below)."""
    paras = [p for p in content.split("\n\n") if p.strip()] or [content]
    return "".join(f"<p>{p.translate(_CONFLUENCE_STORAGE_ENTITIES)}</p>" for p in paras)


def _view(content: str) -> str:
    """Rendered ``view`` HTML — differs from storage (wrapped, ids, no ac: macros), as the
    real API returns a rendered representation, not the storage source."""
    paras = [p for p in content.split("\n\n") if p.strip()] or [content]
    body = "".join(
        f'<p class="auto-cursor-target">{p.translate(_CONFLUENCE_RENDERED_ENTITIES)}</p>'
        for p in paras
    )
    return f'<div class="contentLayout2"><div class="columnLayout single">{body}</div></div>'


def _export_view(content: str) -> str:
    """Rendered ``export_view`` HTML — the real API's export-oriented rendering (same content
    as ``view``, without editor-only attributes like ``auto-cursor-target``)."""
    paras = [p for p in content.split("\n\n") if p.strip()] or [content]
    body = "".join(f"<p>{p.translate(_CONFLUENCE_RENDERED_ENTITIES)}</p>" for p in paras)
    return f'<div class="contentLayout2"><div class="columnLayout single">{body}</div></div>'


def _space_container_for_key(conn, space_key: str) -> str | None:
    """Resolve a Confluence ``spaceKey`` to its backing container name. Backlot models a space by
    its corpus name, so both the synthesized key (``synth.confluence_space_key(name)``, the
    hash-suffixed value ``/space`` advertises) and the literal container name (e.g. ``"handbook"``,
    a legitimate natural key) resolve. Anything else is unresolvable -> ``None``, which no caller
    reads as "no filter": a CQL search matches nothing, `content` 404s and `space` leaves it out.
    Case does not decide whether a key resolves: real reads a key whatever its case (measured
    2026-10-10, `space/mfs` and `space/MfS` answering the space `space/MFS` does), and the name half
    is folded too because a natural key the corpus names may be typed in any case. The fold is
    `str.lower`: real answers `space/MFſ` and `content?spaceKey=MFſ` with the 404 a key naming no
    space gets (measured 2026-10-11), and `str.casefold` would read that `ſ` as `s`. An exact
    spelling is tried first, so two spaces whose names differ only in case each keep their own
    name."""
    names = [r["name"] for r in store.list_containers(conn, "confluence")]
    for fold in (str, str.lower):
        for name in names:
            if fold(space_key) in (fold(synth.confluence_space_key(name)), fold(name)):
                return name
    return None


def _content_space(conn, ids, space_key: str) -> str:
    """The container `content?spaceKey=` filters by, or :func:`errors_atlassian.no_space_with_key`.

    A space the caller reaches no page in is refused the same way as a key naming nothing, as
    :func:`_require_space` refuses it on the space reads, so the listing does not confirm that the
    space exists. Unmeasured for a scoped caller, see :func:`_reachable_spaces`. A repeated
    `spaceKey` is one value with a comma in it (:func:`_str_param`), which no key holds."""
    container = _space_container_for_key(conn, space_key)
    if container is not None and (
        ids is None or store.has_visible_document(conn, "confluence", container, ids)
    ):
        return container
    raise errors_atlassian.no_space_with_key(space_key)


def _reachable_spaces(conn, ids) -> list:
    """The spaces the caller can reach, as container rows — `_reachable_projects` for Confluence.

    A space is listed when the caller can read a page in it: the ACL grants per document, so there
    is nothing else to read "can view this space" off. NOT measured — Confluence 403s an anonymous
    request before resolving a space, and a scoped measurement needs two accounts and a space
    permission scheme on a live site. Real Confluence lists by space permission, which can grant
    `read` while showing the caller no page, so a real listing can hold a space this one drops.
    """
    rows = store.list_containers(conn, "confluence")
    if ids is None:
        return rows
    return [r for r in rows if store.has_visible_document(conn, "confluence", r["name"], ids)]


def _space_keys(request: Request) -> list[str] | None:
    """The keys `space?spaceKey=` narrows the listing to, or ``None`` for no narrowing.

    Read the way Spring binds a list parameter, measured 2026-10-12 on Confluence Cloud. One value
    is split at each comma and each piece trimmed as Java's `String.trim()` trims: `spaceKey=A,B`
    names two spaces, `%20A` and `%09A` are `A`, and a no-break space is kept, so `%C2%A0A` names
    nothing. Two or more values are taken as sent, neither split nor trimmed:
    `spaceKey=NOSUCH&spaceKey=%20A` lists nothing, and `spaceKey=NOSUCH&spaceKey=A,B` lists nothing
    either. An empty value alone is no narrowing at all, while a piece that trims to nothing names
    no space, so `spaceKey=%20` and `spaceKey=%2C` list nothing.
    """
    values = request.query_params.getlist("spaceKey")
    if len(values) == 1:
        values = [v.strip(_JAVA_TRIMMED) for v in values[0].split(",")] if values[0] else []
    return values or None


def _require_space(request: Request, conn, key: str) -> str:
    """The container behind a space key the caller can reach — `_require_project` for Confluence.

    Both space reads answer an unreachable key with the 404 a key naming nothing gets
    (:func:`errors_atlassian.space_not_found`, which names only the key the caller sent), so neither
    confirms the space exists — worth withholding because ``?expand=permissions`` names a principal
    granted a space the caller cannot open. Unmeasured for a scoped caller, see
    :func:`_reachable_spaces`.
    """
    ids = auth.visible_ids(request, _confluence_caller(request))
    container = _space_container_for_key(conn, key)
    # The `ids is None` short-circuit is load-bearing only on GitHub (see `_require_project`'s
    # note): `confluence.schema.json` requires `space` on every record, so no space exists
    # without a page, and here it keeps the readers of the two APIs alike.
    if container is not None and (
        ids is None or store.has_visible_document(conn, "confluence", container, ids)
    ):
        return container
    raise errors_atlassian.space_not_found(key)


# The thirteen keys real names under `_expandable` on a space, in real's own order. Measured on
# Confluence Cloud, 2026-09-16, on a global space and two personal ones, which agreed: four of the
# keys carry a path (`settings`, `lookAndFeel`, `theme`, `homepage`) and nine are the empty string.
# A read that expands any of the thirteen lists the others in the second order below, measured on
# 2026-12-15 on one personal and one global space with each of the thirteen alone, with four of them
# and with nine.
def _space_expandable(key: str, expanded: set[str], *, homepage_id: int | None = None) -> dict:
    paths = {
        "settings": f"/rest/api/space/{key}/settings",
        "lookAndFeel": f"/rest/api/settings/lookandfeel?spaceKey={key}",
        "theme": f"/rest/api/space/{key}/theme",
        "homepage": f"/rest/api/content/{homepage_id}" if homepage_id is not None else "",
    }
    if expanded:
        order = (
            "settings",
            "metadata",
            "operations",
            "lookAndFeel",
            "identifiers",
            "permissions",
            "roles",
            "icon",
            "typeSettings",
            "description",
            "theme",
            "history",
            "homepage",
        )
    else:
        order = (
            "settings",
            "metadata",
            "identifiers",
            "roles",
            "icon",
            "typeSettings",
            "description",
            "history",
            "operations",
            "lookAndFeel",
            "permissions",
            "theme",
            "homepage",
        )
    return {name: paths.get(name, "") for name in order if name not in expanded}


def _space_homepage(request: Request, conn, row, expand: str) -> dict:
    """One space's home page, as `?expand=homepage` renders it.

    Measured on Confluence Cloud on 2026-12-13 and 2026-12-14 on a personal space and a global
    space: the expanded `homepage` carries `id`, `type`, `ari`, `base64EncodedAri`, `status`,
    `title`, `macroRenderedOutput`, `extensions`, an `_expandable` of fifteen names, and `_links` of
    `self`, `tinyui`, `editui`, `webui` and `edituiv2`, its `webui` the space's overview and its
    `editui` and `edituiv2` the page's `edit-v2` path. Real's `extensions` held a `position` on both
    spaces (`_confluence_position`).
    """
    page = _confluence_page(conn, request, row, expand)
    out = {
        "id": page["id"],
        "type": page["type"],
        **{k: page[k] for k in ("ari", "base64EncodedAri", "status", "title") if k in page},
    }
    for member in (
        "space",
        "history",
        "version",
        "ancestors",
        "operations",
        "children",
        "childTypes",
        "descendants",
        "container",
    ):
        if member in page:
            out[member] = page[member]
    out["macroRenderedOutput"] = {}
    for member in ("body", "metadata"):
        if member in page:
            out[member] = page[member]
    out["extensions"] = page["extensions"]
    if "restrictions" in page:
        out["restrictions"] = page["restrictions"]
    out["_expandable"] = page["_expandable"]
    out["_links"] = page["_links"]
    return out


def _space_permissions(request: Request, conn, container: str) -> list[dict]:
    """The space permission roster, as `?expand=permissions` answers it.

    One entry per GRANT, which is real's unit: of the 120 entries on the space measured
    (Confluence Cloud, 2026-09-17) 81 carry a subject and every one of those is a single
    user, while the other 39 carry no `subjects` key at all. So the roster's length tracks grants
    rather than membership, and `permissions[i].subjects.user.results[0]` names one principal. A
    `group` or `org` grant is an entry with no `subjects` here for the same reason real leaves those
    collapsed — no group subject appeared under this expansion on the space measured.

    One operation, `read`/`space`, because it is the only one a corpus states: the ACL says who can
    read a document and nothing at all about who may administer the space or delete a comment. Real
    answered 26 operations there, five of them `read`/`space`; inventing the other 25 would put a
    permission model on the wire that the corpus never licensed.

    ``anonymousAccess`` is False whatever the grant, because no grant a corpus can write says "the
    public": an org grant is every MEMBER and not every visitor (`store._expand_grants` returns
    ``None`` for `principal_type == "org"`), and ``_confluence_caller`` refuses an anonymous caller
    before a space is resolved at all. Real's was False on every entry measured.

    The order is this function's own — real's was not measured — and it is sorted so that two reads
    of the same space agree.
    """
    entries = []
    for g in sorted(store.container_grants(conn, "confluence", container), key=tuple):
        ptype, pid = g["principal_type"], g["principal_id"]
        entry = {"id": synth.confluence_id(f"perm:{container}:read:{ptype}:{pid}")}
        if ptype == "user":
            entry["subjects"] = {
                "user": {"results": [_conf_user(pid, _site(request))], "size": 1},
                "_expandable": {"group": ""},
            }
        entry["operation"] = {"operation": "read", "targetType": "space"}
        entry["anonymousAccess"] = False
        entry["unlicensedAccess"] = False
        entries.append(entry)
    return entries


def _space_description(container: str, subs: set[str]) -> dict:
    """A space description, as the sub-properties in ``subs`` select it.

    Measured on Confluence Cloud, 2026-09-17: the bare `expand=description` carries NO value,
    only `{"_expandable": {"view": "", "plain": ""}}`. The value arrives for `description.plain` or
    `description.view`, each leaving the other spelling in a nested `_expandable`, and asking for
    both leaves no `_expandable` at all. A client that reads `description.plain.value` off the bare
    spelling gets nothing from real, so serving it there would answer a body real does not send.

    The two renderings differ only in `representation` here, because a corpus states one description
    text and real's was empty on the space measured.
    """
    out = {
        sub: {"value": f"{container} space", "representation": sub, "embeddedContent": []}
        for sub in ("plain", "view")
        if sub in subs
    }
    rest = {sub: "" for sub in ("view", "plain") if sub not in subs}
    if rest:
        out["_expandable"] = rest
    return out


# The expansions a space serves here. Real serves two more, `lookAndFeel` and `roles`; they add no
# member here and stay in `_expandable`.
_SPACE_EXPANSIONS = frozenset(
    (
        "description",
        "history",
        "homepage",
        "icon",
        "identifiers",
        "metadata",
        "operations",
        "permissions",
        "settings",
        "theme",
        "typeSettings",
    )
)

# The keys of a space in real's order, measured on Confluence Cloud on 2026-12-15 on one personal
# and one global space, in the single read and in the listing, with every expansion together. Each
# expansion alone put its member at the same place. The two members not served here stand after
# `permissions` (`roles`) and `settings` (`lookAndFeel`); `typeSettings` stands after `history`.
_SPACE_KEYS = (
    "id",
    "ari",
    "key",
    "alias",
    "identifiers",
    "name",
    "icon",
    "description",
    "homepage",
    "type",
    "metadata",
    "operations",
    "permissions",
    "status",
    "settings",
    "history",
    "typeSettings",
    "_expandable",
    "_links",
)

# The type settings `expand=typeSettings` serves on a space. Measured on Confluence Cloud on
# 2026-12-15 on a global space, in real's order. A corpus says nothing about which content types or
# features a space enables, so every space is served these. The personal space measured differed in
# four, each `True`: `isBlogsEnabled`, `isAutomationEnabled`, `isCalendarsEnabled` and
# `isShortcutsEnabled`. This server serves only global spaces, so it does not model those.
_SPACE_TYPE_SETTINGS = {
    "enabledContentTypes": {
        "isBlogsEnabled": False,
        "isDatabasesEnabled": True,
        "isLivePagesEnabled": True,
        "isWhiteboardsEnabled": True,
        "isSlidesEnabled": True,
        "isEmbedsEnabled": True,
        "isFoldersEnabled": True,
        "isSmartFoldersEnabled": False,
    },
    "enabledFeatures": {
        "isAnalyticsEnabled": False,
        "isAutomationEnabled": False,
        "isCalendarsEnabled": False,
        "isQuestionsEnabled": False,
        "isShortcutsEnabled": False,
        "isAppsEnabled": True,
        "isContentManagerEnabled": False,
    },
}

# The operations `expand=operations` serves on a space, in real's order. Measured on Confluence
# Cloud on 2026-12-15 on a global space. They are what the caller may do there: on a personal space
# of its own the same account was served nineteen. A corpus says nothing about who may create or
# administer, so every caller is served these six.
_SPACE_OPERATIONS = (
    ("read", "space"),
    ("view_analytics", "space"),
    ("create", "page"),
    ("create", "blogpost"),
    ("create", "comment"),
    ("create", "attachment"),
)


def _space_members(
    request: Request, container: str, key: str, space_id: int, home_row, wanted
) -> dict:
    """The members `identifiers`, `icon`, `metadata`, `operations`, `settings`, `history` and
    `typeSettings` add to a space, each named by ``wanted``. `theme` adds none, on real too.

    Measured on Confluence Cloud on 2026-12-15 on `space/{key}`, on one personal and one global
    space:

    - `identifiers`: `spaceIdentifier`, the site's cloud id and the space's id joined by `_`.
    - `icon`: on the global space, a download path whose number is one below the space's id and
      whose `modificationDate` is in the second the space was created.
    - `metadata`: an `_expandable` of `recentWatcherConnection`, `recentCommenterConnection` and
      `labels`. `metadata.labels` serves `labels` ahead of it and takes its name off it. Backlot
      serves no labelled spaces (:func:`confluence_spaces`' `label`), so `results` is empty.
      `metadata.recentWatcherConnection` and `metadata.recentCommenterConnection` each add that
      member and take its name off the `_expandable`. On the global space the second held one user
      (measured on 2026-12-15). Which comments count as recent was not measured, so both are served
      as `{"results": [], "size": 0}`, as real answered them on the personal space.
    - `typeSettings`: :data:`_SPACE_TYPE_SETTINGS`.
    - `history`: `createdBy` and `createdDate`. A corpus dates no space, so they are those of the
      home page the caller is served (:func:`_space_homepage`): on the three spaces of the site the
      two had one creator and were created within two seconds. With no home page the caller can see,
      the creator is unknown and the date is seeded from the space's name."""
    site = _site(request)
    if home_row is None:
        created, author = synth.epoch(f"space:{container}"), None
    else:
        created, author = home_row["created_ts"], home_row["author_email"]
        if created is None:
            created = synth.epoch(str(home_row["id"]))
    out: dict = {}
    if "identifiers" in wanted:
        cloud_id = synth.atlassian_cloud_id(get_settings().org_name)
        out["identifiers"] = {"spaceIdentifier": f"{cloud_id}_{space_id}"}
    if "icon" in wanted:
        out["icon"] = {
            "path": (
                f"/download/attachments/{space_id - 1}/{key}-default"
                f"?version=1&modificationDate={created * 1000}&cacheVersion=1&api=v2"
            ),
            "width": 48,
            "height": 48,
            "isDefault": False,
        }
    if "metadata" in wanted:
        names = ["recentWatcherConnection", "recentCommenterConnection", "labels"]
        out["metadata"] = {}
        if any(sub.partition(".")[0] == "labels" for sub in wanted["metadata"]):
            out["metadata"]["labels"] = {"results": [], "start": 0, "limit": 200, "size": 0}
            names.remove("labels")
        for name in ("recentWatcherConnection", "recentCommenterConnection"):
            if any(sub.partition(".")[0] == name for sub in wanted["metadata"]):
                out["metadata"][name] = {"results": [], "size": 0}
                names.remove(name)
        out["metadata"]["_expandable"] = dict.fromkeys(names, "")
    if "operations" in wanted:
        out["operations"] = [
            {"operation": op, "targetType": target} for op, target in _SPACE_OPERATIONS
        ]
    if "settings" in wanted:
        out["settings"] = {
            "routeOverrideEnabled": True,
            "isPdfExportNoCodeStylingOptedIn": True,
            "editor": {"page": "v2", "blogpost": "v2", "default": "v2"},
            "spaceKey": key,
            "_links": {"self": f"{site}/wiki/rest/api/space/{key}/settings"},
        }
    if "history" in wanted:
        out["history"] = {
            "createdBy": _conf_user(author, site),
            "createdDate": synth.rfc3339_millis(created),
        }
    if "typeSettings" in wanted:
        out["typeSettings"] = copy.deepcopy(_SPACE_TYPE_SETTINGS)
    return out


def _space_homepage_row(request: Request, conn, container: str):
    """The caller's home page of ``container`` (``store.confluence_space_homepage``), looked up
    once per request: a `content` listing under `expand=space` renders the space of each row it
    serves, and the rows of one space share it."""
    homes = request.scope.setdefault("atlassian_space_homepages", {})
    if container not in homes:
        ids = auth.visible_ids(request, _confluence_caller(request))
        homes[container] = store.confluence_space_homepage(conn, container, visible_ids=ids)
    return homes[container]


def _space(request: Request, conn, container: str, expand: str, *, listed: bool) -> dict:
    """One space, as both reads render it.

    ``listed`` is the one difference real draws between them, and it is in `_links`: a space inside
    the listing carries `webui` and `self` alone, where the single read carries `context`,
    `collection` and `base` beside them. Measured 2026-09-16 on the same site, the same minute.

    An expansion real serves is REMOVED from `_expandable` once it is served, which is how a client
    tells an expansion it asked for and got from one it asked for and did not.
    """
    key = synth.confluence_space_key(container)
    site = _site(request)
    # A term names its property before the first dot and its sub-property after: real answers
    # `expand=description.plain` and `expand=permissions.bogus` with the property expanded, and
    # ignores a term naming no property (`descriptions`, `bogus`) rather than refusing it. Measured
    # on Confluence Cloud, 2026-09-17, on `space/{key}`.
    wanted: dict[str, set[str]] = {}
    homepage_subs: list[str] = []
    for term in (expand or "").split(","):
        head, _, sub = term.strip().partition(".")
        if head:
            wanted.setdefault(head, set()).update([sub] if sub else [])
            if head == "homepage" and sub:
                homepage_subs.append(sub)
    home_row = _space_homepage_row(request, conn, container)
    expanded = _SPACE_EXPANSIONS & wanted.keys()
    if home_row is None:
        expanded -= {"homepage"}
    space_id = store.atlassian_container_id(conn, "confluence", container)
    space = {
        "id": space_id,
        "ari": (
            f"ari:cloud:confluence:{synth.atlassian_cloud_id(get_settings().org_name)}"
            f":space/{space_id}"
        ),
        "key": key,
        "alias": key,
        "name": container,
    }
    if "homepage" in expanded:
        space["homepage"] = _space_homepage(
            request, conn, home_row, ",".join(dict.fromkeys(homepage_subs))
        )
    space["type"] = "global"
    space["status"] = "current"
    space["_expandable"] = _space_expandable(
        key, expanded, homepage_id=home_row["id"] if home_row is not None else None
    )
    if "description" in wanted:
        space["description"] = _space_description(container, wanted["description"])
    if "permissions" in wanted:
        space["permissions"] = _space_permissions(request, conn, container)
    space.update(_space_members(request, container, key, space["id"], home_row, wanted))
    links = {"webui": f"/spaces/{key}", "self": f"{site}/wiki/rest/api/space/{key}"}
    if not listed:
        links = {
            "context": "/wiki",
            "self": links["self"],
            "collection": "/rest/api/space",
            "webui": links["webui"],
            "base": f"{site}/wiki",
        }
    space["_links"] = links
    return {name: space[name] for name in _SPACE_KEYS if name in space}


def _favourite(request: Request) -> bool | None:
    """The space listing's `favourite`, or None when it narrows nothing.

    Measured on Confluence Cloud on 2026-12-13: the first value is read, trimmed as Java's
    `String.trim` trims and in any case, as a key of :data:`_JIRA_QUERY_BOOLEANS`, and a first
    value the trim empties narrows nothing. Any other first value is
    :func:`errors_atlassian.invalid_boolean`, ahead of the listing's other refusals."""
    values = request.query_params.getlist("favourite")
    if not values:
        return None
    word = values[0].strip(_JAVA_TRIMMED).lower()
    if not word:
        return None
    if word not in _JIRA_QUERY_BOOLEANS:
        raise errors_atlassian.invalid_boolean(values)
    return _JIRA_QUERY_BOOLEANS[word]


@router.get("/wiki/rest/api/space", response_model=ConfluenceResults, openapi_extra=_P_SPACE)
async def confluence_spaces(request: Request):
    """Paged the way `content` is (`?limit`/`?start`, read here as `content` reads them, with the
    `status` refusal below between their conversion and their other refusals), and answering the
    `_links` every paged listing answers (:func:`_confluence_envelope`). `expand` is applied per
    space through :func:`_space` and carried into `next`/`prev`/`self` too.

    `limit` is capped at 1000, as real caps it.

    `spaceKey` narrows the listing to the spaces it names (:func:`_space_keys`), each resolved as
    every other reader resolves a key (:func:`_space_container_for_key`), and `total`, `next` and
    `prev` count the narrowed listing. Measured 2026-10-12 on Confluence Cloud: the spaces come back
    in the listing's own order whatever order the keys were sent in, a space named twice is listed
    once, and a key naming no space is no refusal, so `spaceKey=NOSUCH` is a 200 with no results
    where `content?spaceKey=NOSUCH` is a 404. The narrowing applies to the spaces the caller
    reaches, so a key naming a space they reach no page in is left out as a key naming nothing is.

    `type` narrows the listing to the spaces of that type. Measured 2026-11-28 on a Confluence
    Cloud site with one global and two personal spaces: `type=global` listed the global one,
    `type=personal` the two personal ones, and `type=bogus` was a 200 with no results. On
    2026-12-01 the same site matched the type in any case (`GLOBAL`, `Global` and `gLoBaL` listed
    the global space, `PERSONAL` the personal ones) but trimmed nothing (`%20global` and `global%20`
    listed none), read an empty `type` as no narrowing, as an empty `spaceKey` is, and listed
    nothing for a repeated `type`, `type=global&type=global` and `type=&type=global` among them.
    Every space Backlot serves is `global` (:func:`_space`), so `global` in any case keeps the
    listing, and any other value or a repeated `type` empties it.

    `status` narrows the listing to the spaces of that status. Measured on the same site on
    2026-11-28: `status=current` listed its three spaces, `status=archived` was a 200 with no
    results, and `status=bogus` was a 400 whose `message` named the value
    (:func:`errors_atlassian.unrecognized_space_status`). On 2026-12-02 the site matched the status
    in any case (`CURRENT` listed the three spaces, `ARCHIVED` none) but trimmed nothing: a space
    before or after `current`, a lone space and `archıved` with a dotless i (U+0131) were each the
    400 naming the value as sent, as `BOGUS` was. It read an empty `status` as no narrowing, and
    refused a repeated `status` naming the comma-join of its values (`current,current`,
    `,archived`, and `,` for two empty values), as it refused `current,archived` sent as one value.
    Every space Backlot serves is `current` (:func:`_space`), so `current` keeps the listing and
    `archived` empties it. The refusal comes after a `limit` or `start` that does not convert, and
    ahead of a broken escape in the query and of a negative `limit` or `start`, each measured that
    day beside `status=bogus`.

    `label` narrows the listing to the spaces that carry one of the labels it names. Measured on
    2026-11-28 on a site of three spaces, one labelled `teams`: `label=nope` listed none, `teams`,
    `teams,nope` and `nope,teams` listed that space, and an empty `label` listed all three. On
    2026-12-05 Confluence Cloud read the value as a comma-separated list and refused it if a member,
    trimmed as Java's `String.trim` trims, was empty or held an empty name after its first `:`
    (:func:`errors_atlassian.blank_label_name`): `,`, `,teams`, `teams,`, a lone space or tab, `:`,
    `global:` and `teams:` were the 400, and so were `label=&label=teams` and `label=nope&label=`,
    whose comma-join holds an empty member. A no-break space or an em space alone, `:teams`,
    `a:b:teams` and `global: teams` were 200. The refusal comes after `status`'s and ahead of a
    broken escape in the query and of a negative `limit` or `start`, each measured beside
    `label=,`. Backlot serves no labelled spaces, so any other non-empty value empties the listing.

    `favourite` narrows the listing to the spaces the caller marked as a favourite, or to the
    others, as :func:`_favourite` reads it. Backlot records no favourites, so a favourite listing
    is empty and the other is the whole listing.
    """
    conn = auth.conn(request)
    ids = auth.visible_ids(request, _confluence_caller(request))
    favourite = _favourite(request)
    limit = _int_param(request, "limit", 25)
    start = _int_param(request, "start", 0)
    status = ",".join(request.query_params.getlist("status"))
    if status and status.lower() not in ("current", "archived"):
        raise errors_atlassian.unrecognized_space_status(status)
    label = ",".join(request.query_params.getlist("label"))
    for member in label.split(",") if label else ():
        if not member.strip(_JAVA_TRIMMED).split(":", 1)[-1]:
            raise errors_atlassian.blank_label_name()
    _refuse_a_malformed_escape(request)
    _refuse_negative_page_params(limit, start)
    limit = min(limit, 1000)
    expand = _str_param(request, "expand", "") or ""
    # store.list_containers orders by name; real's own order is none of name, key or id (measured
    # 2026-09-17).
    reachable = _reachable_spaces(conn, ids)
    if label:
        reachable = []
    keys = _space_keys(request)
    if keys is not None:
        named = {_space_container_for_key(conn, key) for key in keys}
        reachable = [r for r in reachable if r["name"] in named]
    if status.lower() == "archived":
        reachable = []
    if favourite:
        reachable = []
    space_type = ",".join(request.query_params.getlist("type"))
    if space_type and space_type.lower() != "global":
        reachable = []
    total = len(reachable)
    results = [
        _space(request, conn, r["name"], expand, listed=True)
        for r in reachable[start : start + limit]
    ]
    links = _confluence_envelope(
        request,
        "/rest/api/space",
        start=start,
        limit=limit,
        size=len(results),
        total=total,
    )
    return {
        "results": results,
        "start": start,
        "limit": limit,
        "size": len(results),
        "_links": links,
    }


@router.get("/wiki/rest/api/space/{key}/permission", include_in_schema=False)
async def confluence_space_permission(key: str, request: Request):
    """Real refuses a `GET` here, so Backlot refuses one too, and the roster is served where real
    serves it: `space/{key}?expand=permissions`.

    A route rather than nothing at all, because the path having no handler is a 404 and real's
    answer is a 405 — the vendor's own document declares one operation here and it is a `POST`
    (add a space permission), a write no source in Backlot serves. ``include_in_schema=False``
    keeps the refusal off ``app.openapi()``, which is what `backlot diff` compares: the 405 is a
    fact about the wire, and a `GET` operation on this path is a declaration the vendor's document
    does not make.

    A `POST` here is the published write, which ``_published_answer`` answers as real does before
    it runs (its 415, then the 406 for an `Accept` admitting no JSON, then the caller's refusal,
    :data:`_CONFLUENCE_CONSUMES`).

    ``key`` is unused and declared because the path carries it: the refusal comes before any lookup
    on real, where `GET space/NOSUCHSPACE/permission` answers the same 405 as a key that names a
    space (measured 2026-09-16), so resolving one here would only be able to disagree.
    """
    raise errors_atlassian.method_not_allowed(request.url.path, request.method)


@router.get("/wiki/rest/api/space/{key}", response_model=ConfluencePage, openapi_extra=_P_EXPAND)
async def confluence_space_get(key: str, request: Request):
    """Single-space fetch (atlassian-python-api's ``get_space`` / mcp-atlassian result enrichment).
    404s (Atlassian-shaped) for a key naming no space the caller can reach (:func:`_require_space`)."""
    conn = auth.conn(request)
    container = _require_space(request, conn, key)
    return _space(request, conn, container, _str_param(request, "expand", "") or "", listed=False)


_P_V2_PAGE_GET = {"parameters": [qp("body-format")]}
_P_V2_SPACE_GET = {"parameters": [qp("description-format")]}
_P_V2_SPACES = {
    "parameters": [
        qp("ids"),
        qp("keys"),
        qp("type"),
        qp("status"),
        qp("description-format"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
_P_V2_PAGES = {
    "parameters": [
        qp("id"),
        qp("space-id"),
        qp("status"),
        qp("title"),
        qp("body-format"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
_P_V2_SPACE_PAGES = {
    "parameters": [
        qp("depth"),
        qp("status"),
        qp("title"),
        qp("body-format"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
_P_V2_BLOGPOSTS = {
    "parameters": [
        qp("id"),
        qp("space-id"),
        qp("status"),
        qp("title"),
        qp("body-format"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
# The values v2 takes for its two format parameters, in the order its 400 lists them (Confluence
# Cloud, 2026-12-28).
_V2_BODY_FORMATS = (
    "STORAGE",
    "ATLAS_DOC_FORMAT",
    "VIEW",
    "EXPORT_VIEW",
    "ANONYMOUS_EXPORT_VIEW",
    "STYLED_VIEW",
    "EDITOR",
    "MARKDOWN",
)
# Listings accept only this subset; `view` is a 400 (Confluence Cloud, 2026-12-29).
_V2_LIST_BODY_FORMATS = ("STORAGE", "ATLAS_DOC_FORMAT", "MARKDOWN")
_V2_DESCRIPTION_FORMATS = ("PLAIN", "VIEW")
# In the order and the case each 400 lists them (Confluence Cloud, 2026-12-29).
_V2_PAGE_STATUSES = ("ARCHIVED", "CURRENT", "DELETED", "TRASHED")
_V2_BLOGPOST_STATUSES = ("CURRENT", "DELETED", "TRASHED")
_V2_SPACE_STATUSES = ("current", "archived", "trashed")
_V2_SPACE_TYPES = (
    "global",
    "personal",
    "system",
    "collaboration",
    "knowledge_base",
    "onboarding",
    "xflow_sample_space",
)
_V2_DEPTHS = ("all", "root")
_V2_PAGE_SORTS = (
    "id",
    "-id",
    "created-date",
    "-created-date",
    "modified-date",
    "-modified-date",
    "title",
    "-title",
)
_V2_SPACE_SORTS = ("id", "-id", "key", "-key", "name", "-name")


def _v2_caller(request: Request) -> Caller:
    """The caller for a Confluence v2 read.

    An anonymous caller (no header or rejected credential) receives the JSON 404 measured on
    Confluence Cloud 2026-10-25 and 2026-11-10 rather than v1's 403. An unparseable Basic value
    has already been answered with Tomcat's 401 by :func:`_checked_before_the_route`."""
    caller = auth.atlassian_caller(request)
    if caller.is_anonymous:
        raise errors_atlassian.v2_error(404, "NOT_FOUND", "Not Found")
    return caller


def _v2_id(raw: str) -> int:
    """An id in a v2 path as :func:`_java_long` reads it, or v2's 400: ` 5`, `+5` and `05` name 5,
    and `0x10` names 16 (Confluence Cloud, 2026-12-28)."""
    number = _java_long(raw)
    if number is None:
        raise errors_atlassian.v2_invalid_param("id", raw, "long")
    return number


def _v2_format(
    request: Request,
    name: str,
    expected_type: str,
    allowed: tuple[str, ...],
    *,
    allow_empty: bool = False,
) -> str | None:
    """The format parameter ``name`` in lower case, None where it is not sent, or v2's 400 for a
    value that is none of ``allowed``, an empty one included unless ``allow_empty``. The first
    value counts where it repeats, in any case and untrimmed (Confluence Cloud, 2026-12-28)."""
    values = request.query_params.getlist(name)
    if not values:
        return None
    if allow_empty and values[0] == "":
        return None
    if values[0].upper() not in {member.upper() for member in allowed}:
        raise errors_atlassian.v2_invalid_param(name, values[0], expected_type, allowed)
    return values[0].upper().lower()


def _v2_list_values(request: Request, name: str) -> list[str]:
    """Comma-separated or repeated query values for ``name``, trimmed, dropping empty items."""
    return [
        item
        for raw in request.query_params.getlist(name)
        for item in (part.strip(_JAVA_TRIMMED) for part in raw.split(","))
        if item != ""
    ]


def _v2_id_list(request: Request, name: str) -> set[int] | None:
    """Parse ``name`` as a list of Java longs, or None when absent/empty. The refusal of an item
    names the whole value the item came in (Confluence Cloud, 2026-12-29)."""
    parsed: set[int] = set()
    for raw in request.query_params.getlist(name):
        for item in raw.split(","):
            number = _java_long(item)
            if number is not None:
                parsed.add(number)
            elif item != "":
                raise errors_atlassian.v2_invalid_param(name, raw, "List")
    return parsed or None


def _v2_status_list(
    request: Request, expected_type: str, allowed: tuple[str, ...], *, name: str = "status"
) -> list[str]:
    """Parse comma-separated or repeated enum values for ``name``; an empty list filters nothing."""
    items = _v2_list_values(request, name)
    out: list[str] = []
    for raw in items:
        if raw.upper() not in allowed:
            raise errors_atlassian.v2_invalid_param(name, raw, expected_type, allowed)
        out.append(raw.upper().lower())
    return out


def _v2_sort(request: Request, expected_type: str, allowed: tuple[str, ...]) -> str:
    """Validate ``sort``: the first value counts, in any case, and an empty one is refused
    (Confluence Cloud, 2026-12-29)."""
    values = request.query_params.getlist("sort")
    if not values:
        return "id"
    order = values[0].strip(_JAVA_TRIMMED).lower()
    if order not in allowed:
        raise errors_atlassian.v2_invalid_sort(values[0], expected_type)
    return order


def _v2_limit_parse(request: Request, *, default: int = 25) -> int:
    """Parse ``limit`` as a Java ``int`` (first value wins, empty/absent defaults to ``default``)."""
    values = request.query_params.getlist("limit")
    if not values or values[0] == "":
        return default
    number = _java_long(values[0], (-(2**31), 2**31 - 1))
    if number is None:
        raise errors_atlassian.v2_invalid_param("limit", values[0], "int")
    return number


def _v2_limit_check(limit: int) -> int:
    """Refuse ``limit`` outside 0..250 (checked after format parameters per Confluence Cloud)."""
    if limit < 0 or limit > 250:
        raise errors_atlassian.v2_limit_out_of_range(limit)
    return limit


def _v2_encode_cursor(kind: str, sort: str, last_id: int, name: str | None = None) -> str:
    """Opaque cursor for Confluence v2 listings; ``kind`` is ``"c"`` (content) or ``"s"`` (spaces).
    Space cursors carry ``name`` so colliding space ids do not skip rows across pages."""
    payload: dict = {"k": kind, "s": sort, "id": last_id}
    if name is not None:
        payload["n"] = name
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(encoded).decode("ascii")


def _v2_decode_cursor(request: Request, *, expected_kind: str) -> dict | None:
    """Decode ``cursor`` for a v2 listing.

    Measured on Confluence Cloud (2026-12-29): empty ``cursor=`` and a ``spaces`` cursor sent to
    content listings return 400; a content cursor sent to ``spaces`` returns 500."""
    values = request.query_params.getlist("cursor")
    if not values:
        return None
    raw = values[0]
    if not raw:
        raise errors_atlassian.v2_invalid_cursor(raw)
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
    except (ValueError, RecursionError):
        raise errors_atlassian.v2_invalid_cursor(raw) from None
    if (
        not isinstance(data, dict)
        or data.get("k") not in ("c", "s", "cm", "lb", "at")
        or type(data.get("id")) is not int
        or not -(2**63) <= data["id"] < 2**63
        or not isinstance(data.get("s"), str)
        or (data["k"] == "s" and not isinstance(data.get("n"), str))
    ):
        raise errors_atlassian.v2_invalid_cursor(raw)
    if expected_kind == "s" and data["k"] == "c":
        request.state.answered_5xx = True
        raise errors_atlassian.v2_internal_error()
    if data["k"] != expected_kind:
        raise errors_atlassian.v2_invalid_cursor(raw)
    return data


def _v2_next_url(request: Request, cursor: str) -> str:
    """Relative ``next`` link preserving original query parameters.

    Measured on Confluence Cloud (2026-12-29): ``cursor`` is appended when absent, or replaces
    the existing ``cursor`` at the front of the query string, and the path is spelled as sent
    (`spaces/%205/pages`)."""
    raw_qs = request.scope.get("query_string", b"").decode("latin-1")
    had_cursor = False
    kept: list[str] = []
    for pair in raw_qs.split("&") if raw_qs else ():
        if pair.split("=", 1)[0] == "cursor":
            had_cursor = True
            continue
        kept.append(pair)
    cursor_pair = f"cursor={quote(cursor, safe='-_.')}"
    if had_cursor:
        kept.insert(0, cursor_pair)
    else:
        kept.append(cursor_pair)
    path = (request.scope.get("raw_path") or request.url.path.encode()).decode("latin-1")
    return f"{_vendor_path(path)}?{'&'.join(kept)}"


def _v2_list_response(
    request: Request,
    response: Response,
    results: list[dict],
    *,
    limit: int,
    has_more: bool,
    next_cursor: str | None,
) -> dict:
    site = _site(request)
    base = f"{site}/wiki"
    links: dict[str, str] = {}
    if limit > 0 and has_more and next_cursor is not None:
        next_url = _v2_next_url(request, next_cursor)
        links["next"] = next_url
        response.headers["Link"] = f'<{next_url}>; rel="next", <{base}>; rel="base"'
    else:
        response.headers["Link"] = f'<{base}>; rel="base"'
    links["base"] = base
    return {"results": results, "_links": links}


def _v2_page_row(
    conn, request: Request, row, body_format: str | None, *, single: bool = False
) -> dict:
    created = row["created_ts"] if row["created_ts"] is not None else synth.epoch(str(row["id"]))
    updated = row["updated_ts"] if row["updated_ts"] is not None else created
    author_id = synth.atlassian_account_id(row["author_email"] or "unknown")
    parent_id = row["parent_id"]
    key = synth.confluence_space_key(row["space"])
    cid = row["id"]
    editui = f"/spaces/{key}/pages/edit-v2/{cid}"
    webui = _confluence_webui(request, conn, row, key, "page", created)
    writer = _confluence_body_writers(row["content"]).get(body_format)
    body = {body_format: {"representation": body_format, "value": writer()}} if writer else {}
    links = {
        "editui": editui,
        "webui": webui,
        "edituiv2": editui,
        "tinyui": _confluence_tinyui(cid),
    }
    if single:
        links["base"] = f"{_site(request)}/wiki"
    # Key order measured on Confluence Cloud, 2026-12-28. Only a live doc had a `subtype` there, and
    # each page a number for `position`, the one v1's `extensions.position` gave on 2026-10-31.
    return {
        "authorId": author_id,
        "parentType": "page" if parent_id is not None else None,
        "parentId": str(parent_id) if parent_id is not None else None,
        "ownerId": author_id,
        "lastOwnerId": None,
        "createdAt": synth.rfc3339_millis(created),
        "version": {
            "number": _confluence_version(row),
            "message": row["version_message"] or "",
            "minorEdit": bool(row["minor_edit"]),
            "authorId": author_id,
            "createdAt": synth.rfc3339_millis(updated),
            "ncsStepVersion": None,
        },
        "position": _confluence_position(conn, request, row),
        "id": str(cid),
        "spaceId": str(store.atlassian_container_id(conn, "confluence", row["space"])),
        "body": body,
        "status": "current",
        "title": row["title"],
        "_links": links,
    }


def _v2_blogpost_row(conn, request: Request, row, body_format: str | None) -> dict:
    """A Confluence v2 blogpost listing row: omits ``parentType``, ``parentId``, ``ownerId``,
    ``lastOwnerId``, and ``position``, and links ``editui`` under ``/blog/edit-v2/{id}``
    (Confluence Cloud, 2026-12-29)."""
    created = row["created_ts"] if row["created_ts"] is not None else synth.epoch(str(row["id"]))
    updated = row["updated_ts"] if row["updated_ts"] is not None else created
    author_id = synth.atlassian_account_id(row["author_email"] or "unknown")
    key = synth.confluence_space_key(row["space"])
    cid = row["id"]
    editui = f"/spaces/{key}/blog/edit-v2/{cid}"
    webui = _confluence_webui(request, conn, row, key, "blogpost", created)
    writer = _confluence_body_writers(row["content"]).get(body_format)
    body = {body_format: {"representation": body_format, "value": writer()}} if writer else {}
    return {
        "authorId": author_id,
        "createdAt": synth.rfc3339_millis(created),
        "version": {
            "number": _confluence_version(row),
            "message": row["version_message"] or "",
            "minorEdit": bool(row["minor_edit"]),
            "authorId": author_id,
            "createdAt": synth.rfc3339_millis(updated),
            "ncsStepVersion": None,
        },
        "id": str(cid),
        "spaceId": str(store.atlassian_container_id(conn, "confluence", row["space"])),
        "body": body,
        "status": "current",
        "title": row["title"],
        "_links": {
            "editui": editui,
            "webui": webui,
            "edituiv2": editui,
            "tinyui": _confluence_tinyui(cid),
        },
    }


def _v2_space_row(
    conn,
    request: Request,
    container: str,
    parsed_id: int,
    description_format: str | None,
    *,
    single: bool = False,
) -> dict:
    key = synth.confluence_space_key(container)
    home_row = _space_homepage_row(request, conn, container)
    if home_row is None:
        created, author = synth.epoch(f"space:{container}"), None
        homepage_id = None
    else:
        created, author = home_row["created_ts"], home_row["author_email"]
        if created is None:
            created = synth.epoch(str(home_row["id"]))
        homepage_id = str(home_row["id"])
    account_id = synth.atlassian_account_id(author or "unknown")
    if description_format:
        text = _space_description(container, {description_format})[description_format]["value"]
        description: dict | None = {
            description_format: {"representation": description_format, "value": text}
        }
    else:
        description = {} if single else None
    links = {"webui": f"/spaces/{key}"}
    if single:
        links["base"] = f"{_site(request)}/wiki"
    # Key order measured on Confluence Cloud, 2026-12-28 (`icon` ahead of `name`).
    return {
        "spaceOwnerId": account_id,
        "authorId": account_id,
        "homepageId": homepage_id,
        "createdAt": synth.rfc3339_millis(created),
        "icon": None,
        "name": container,
        "key": key,
        "id": str(parsed_id),
        "type": "global",
        "description": description,
        "status": "current",
        "_links": links,
        "currentActiveAlias": key,
    }


@router.get("/wiki/api/v2/spaces", response_model=ConfluenceResults, openapi_extra=_P_V2_SPACES)
async def confluence_v2_spaces(request: Request, response: Response):
    """Paged Confluence v2 space listing."""
    caller = _v2_caller(request)
    # Measured refusal precedence (2026-12-29): cursor, non-int limit, ids, type, status, sort,
    # description-format, limit range.
    cursor = _v2_decode_cursor(request, expected_kind="s")
    limit = _v2_limit_parse(request)
    wanted_ids = _v2_id_list(request, "ids")
    space_type = _v2_format(request, "type", "SpaceTypeEnum", _V2_SPACE_TYPES)
    status = _v2_format(request, "status", "SpaceStatusEnum", _V2_SPACE_STATUSES)
    sort = _v2_sort(request, "SpaceSortOrder", _V2_SPACE_SORTS)
    description_format = _v2_format(
        request, "description-format", "SpaceDescriptionBodyRepresentation", _V2_DESCRIPTION_FORMATS
    )
    _v2_limit_check(limit)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (space_type and space_type != "global") or (status and status != "current"):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    wanted_keys = {k.lower() for k in _v2_list_values(request, "keys")}
    rows = []
    for r in _reachable_spaces(conn, ids):
        name = r["name"]
        sid = store.atlassian_container_id(conn, "confluence", name)
        if wanted_ids is not None and sid not in wanted_ids:
            continue
        if wanted_keys and synth.confluence_space_key(name).lower() not in wanted_keys:
            continue
        if cursor is not None and (sid, name) <= (cursor["id"], cursor["n"]):
            continue
        rows.append((sid, name))
    rows.sort()
    page = rows[:limit]
    has_more = len(rows) > limit
    results = [
        _v2_space_row(conn, request, name, sid, description_format, single=False)
        for sid, name in page
    ]
    next_cur = (
        _v2_encode_cursor("s", active_sort, page[-1][0], name=page[-1][1])
        if has_more and page
        else None
    )
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get("/wiki/api/v2/pages", response_model=ConfluenceResults, openapi_extra=_P_V2_PAGES)
async def confluence_v2_pages(request: Request, response: Response):
    """Paged Confluence v2 page listing."""
    caller = _v2_caller(request)
    # Measured refusal precedence (2026-12-29): status, id, space-id, sort, cursor, non-int limit,
    # body-format, limit range.
    statuses = _v2_status_list(request, "BulkFetchAllowedPageStatus", _V2_PAGE_STATUSES)
    wanted_ids = _v2_id_list(request, "id")
    wanted_space_ids = _v2_id_list(request, "space-id")
    sort = _v2_sort(request, "AbstractPageSortOrder", _V2_PAGE_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="c")
    limit = _v2_limit_parse(request)
    body_format = _v2_format(
        request, "body-format", "PrimaryBodyRepresentation", _V2_LIST_BODY_FORMATS
    )
    _v2_limit_check(limit)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (statuses and "current" not in statuses):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    spaces: list[str] | None = None
    if wanted_space_ids is not None:
        spaces = [
            r["name"]
            for r in _reachable_spaces(conn, ids)
            if store.atlassian_container_id(conn, "confluence", r["name"]) in wanted_space_ids
        ]
    title = request.query_params.get("title")
    rows = store.list_confluence_v2(
        conn,
        "page",
        visible_ids=ids,
        ids=wanted_ids,
        spaces=spaces,
        title=title,
        after_id=cursor["id"] if cursor is not None else None,
        limit=limit + 1,
    )
    page = rows[:limit]
    has_more = len(rows) > limit
    results = [_v2_page_row(conn, request, r, body_format, single=False) for r in page]
    next_cur = _v2_encode_cursor("c", active_sort, page[-1]["id"]) if has_more and page else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/spaces/{space_id}/pages",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_SPACE_PAGES,
)
async def confluence_v2_space_pages(
    request: Request,
    response: Response,
    space_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 listing of pages in a single space."""
    caller = _v2_caller(request)
    # Measured refusal precedence (2026-12-29): path id, status, depth, sort, cursor, non-int
    # limit, body-format, limit range, missing/unreadable space.
    parsed_id = _v2_id(space_id)
    statuses = _v2_status_list(request, "BulkFetchAllowedPageStatus", _V2_PAGE_STATUSES)
    depth = _v2_format(request, "depth", "ContentDepth", _V2_DEPTHS, allow_empty=True) or "all"
    sort = _v2_sort(request, "AbstractPageSortOrder", _V2_PAGE_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="c")
    limit = _v2_limit_parse(request)
    body_format = _v2_format(
        request, "body-format", "PrimaryBodyRepresentation", _V2_LIST_BODY_FORMATS
    )
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    spaces = [
        r["name"]
        for r in _reachable_spaces(conn, ids)
        if store.atlassian_container_id(conn, "confluence", r["name"]) == parsed_id
    ]
    if not spaces:
        raise errors_atlassian.v2_space_not_found(parsed_id)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (statuses and "current" not in statuses):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    title = request.query_params.get("title")
    rows = store.list_confluence_v2(
        conn,
        "page",
        visible_ids=ids,
        spaces=spaces,
        title=title,
        root_only=depth == "root",
        after_id=cursor["id"] if cursor is not None else None,
        limit=limit + 1,
    )
    page = rows[:limit]
    has_more = len(rows) > limit
    results = [_v2_page_row(conn, request, r, body_format, single=False) for r in page]
    next_cur = _v2_encode_cursor("c", active_sort, page[-1]["id"]) if has_more and page else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/blogposts",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_BLOGPOSTS,
)
async def confluence_v2_blogposts(request: Request, response: Response):
    """Paged Confluence v2 blogpost listing."""
    caller = _v2_caller(request)
    # Measured refusal precedence (2026-12-29): status, id, space-id, sort, cursor, non-int limit,
    # body-format, limit range.
    statuses = _v2_status_list(request, "BulkFetchAllowedBlogPostStatus", _V2_BLOGPOST_STATUSES)
    wanted_ids = _v2_id_list(request, "id")
    wanted_space_ids = _v2_id_list(request, "space-id")
    sort = _v2_sort(request, "AbstractPageSortOrder", _V2_PAGE_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="c")
    limit = _v2_limit_parse(request)
    body_format = _v2_format(
        request, "body-format", "PrimaryBodyRepresentation", _V2_LIST_BODY_FORMATS
    )
    _v2_limit_check(limit)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (statuses and "current" not in statuses):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    spaces: list[str] | None = None
    if wanted_space_ids is not None:
        spaces = [
            r["name"]
            for r in _reachable_spaces(conn, ids)
            if store.atlassian_container_id(conn, "confluence", r["name"]) in wanted_space_ids
        ]
    title = request.query_params.get("title")
    rows = store.list_confluence_v2(
        conn,
        "blogpost",
        visible_ids=ids,
        ids=wanted_ids,
        spaces=spaces,
        title=title,
        after_id=cursor["id"] if cursor is not None else None,
        limit=limit + 1,
    )
    page = rows[:limit]
    has_more = len(rows) > limit
    results = [_v2_blogpost_row(conn, request, r, body_format) for r in page]
    next_cur = _v2_encode_cursor("c", active_sort, page[-1]["id"]) if has_more and page else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/pages/{page_id}",
    response_model=ConfluencePage,
    openapi_extra=_P_V2_PAGE_GET,
)
async def confluence_v2_page_get(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Single-page fetch on the Confluence v2 REST API. A `body-format` real renders and
    :func:`_confluence_body_writers` does not leaves `body` empty."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    body_format = _v2_format(
        request, "body-format", "PrimaryBodyRepresentationSingle", _V2_BODY_FORMATS
    )
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    row = _v2_require_page(conn, ids, parsed_id)
    response.headers["Link"] = f'<{_site(request)}/wiki>; rel="base"'
    return _v2_page_row(conn, request, row, body_format, single=True)


_P_V2_DIRECT_CHILDREN = {"parameters": [qp("cursor"), qp("limit", "integer"), qp("sort")]}
_P_V2_FOOTER_COMMENTS = {
    "parameters": [
        qp("body-format"),
        qp("status"),
        qp("sort"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
_P_V2_INLINE_COMMENTS = {
    "parameters": [
        qp("body-format"),
        qp("status"),
        qp("resolution-status"),
        qp("sort"),
        qp("cursor"),
        qp("limit", "integer"),
    ]
}
_P_V2_ATTACHMENTS = {
    "parameters": [
        qp("sort"),
        qp("cursor"),
        qp("status"),
        qp("mediaType"),
        qp("filename"),
        qp("limit", "integer"),
    ]
}
_P_V2_LABELS = {"parameters": [qp("prefix"), qp("sort"), qp("cursor"), qp("limit", "integer")]}

_V2_CHILD_PAGE_SORTS = (
    "created-date",
    "-created-date",
    "id",
    "-id",
    "child-position",
    "-child-position",
    "modified-date",
    "-modified-date",
)
_V2_COMMENT_STATUSES = ("CURRENT", "ARCHIVED", "TRASHED", "DELETED", "HISTORICAL", "DRAFT")
_V2_COMMENT_SORTS = ("created-date", "-created-date", "modified-date", "-modified-date")
_V2_RESOLUTION_STATUSES = ("RESOLVED", "OPEN", "DANGLING", "REOPENED")
_V2_ATTACHMENT_STATUSES = ("CURRENT", "ARCHIVED", "TRASHED")
_V2_ATTACHMENT_SORTS = ("created-date", "-created-date", "modified-date", "-modified-date")
_V2_LABEL_PREFIXES = ("MY", "TEAM", "GLOBAL", "SYSTEM")
_V2_LABEL_SORTS = ("created-date", "-created-date", "id", "-id", "name", "-name")


def _v2_require_page(conn, ids, parsed_id: int):
    """Two-step page lookup shared by `pages/{id}` and its sub-resource listings."""
    row = store.confluence_by_id(conn, parsed_id)
    if row is None or (row["subtype"] or "page") != "page":
        raise errors_atlassian.v2_not_found("page", parsed_id)
    # A page the caller cannot view has a title of its own (Confluence Cloud, 2026-12-28).
    if store.confluence_by_id(conn, parsed_id, visible_ids=ids) is None:
        raise errors_atlassian.v2_error(404, "NOT_FOUND", "Not Found")
    return row


def _v2_footer_comment_row(conn, request: Request, page, comment, body_format: str | None) -> dict:
    """One footer comment row for `pages/{id}/footer-comments`."""
    ts = (
        comment["created_ts"]
        if comment["created_ts"] is not None
        else synth.epoch(str(comment["id"]))
    )
    author = comment["author_email"] or "unknown"
    cid = synth.atlassian_comment_id(comment["id"])
    key = synth.confluence_space_key(page["space"])
    created = page["created_ts"] if page["created_ts"] is not None else synth.epoch(str(page["id"]))
    webui = _confluence_webui(request, conn, page, key, "page", created)
    row = {
        "id": cid,
        "status": "current",
        "title": f"Re: {page['id']}",
        "pageId": str(page["id"]),
        "version": {
            "number": 1,
            "message": "",
            "minorEdit": False,
            "authorId": synth.atlassian_account_id(author),
            "createdAt": synth.rfc3339_millis(ts),
            "ncsStepVersion": None,
        },
        "resolutionStatus": None,
        "_links": {"webui": f"{webui}?focusedCommentId={cid}"},
    }
    if body_format is not None:
        writer = _confluence_body_writers(comment["body"]).get(body_format)
        row["body"] = (
            {body_format: {"representation": body_format, "value": writer()}} if writer else {}
        )
    return row


@router.get(
    "/wiki/api/v2/pages/{page_id}/direct-children",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_DIRECT_CHILDREN,
)
async def confluence_v2_page_direct_children(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 direct child pages listing."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    sort = _v2_sort(request, "ChildPageSortOrder", _V2_CHILD_PAGE_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="c")
    limit = _v2_limit_parse(request)
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    _v2_require_page(conn, ids, parsed_id)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0:
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    kids = sorted(
        (
            k
            for k in store.children(conn, "confluence", parsed_id, visible_ids=ids)
            if (k["subtype"] or "page") == "page" and (cursor is None or k["id"] > cursor["id"])
        ),
        key=lambda k: k["id"],
    )
    page = kids[:limit]
    has_more = len(kids) > limit
    # Corpus gives no sibling position, so `childPosition` is omitted.
    results = [
        {"id": str(k["id"]), "status": "current", "title": k["title"], "type": "page"} for k in page
    ]
    next_cur = _v2_encode_cursor("c", active_sort, page[-1]["id"]) if has_more and page else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/pages/{page_id}/footer-comments",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_FOOTER_COMMENTS,
)
async def confluence_v2_page_footer_comments(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 footer comments listing for a page."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    statuses = _v2_status_list(request, "ContentStatus", _V2_COMMENT_STATUSES)
    sort = _v2_sort(request, "CommentSortOrder", _V2_COMMENT_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="cm")
    limit = _v2_limit_parse(request)
    body_format = _v2_format(
        request, "body-format", "PrimaryBodyRepresentation", _V2_LIST_BODY_FORMATS
    )
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    page_row = _v2_require_page(conn, ids, parsed_id)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (statuses and "current" not in statuses):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    comments = sorted(
        (
            (int(synth.atlassian_comment_id(c["id"])), c)
            for c in store.doc_comments(conn, "confluence", parsed_id)
            if cursor is None or int(synth.atlassian_comment_id(c["id"])) > cursor["id"]
        ),
        key=lambda item: item[0],
    )
    window = comments[:limit]
    has_more = len(comments) > limit
    results = [_v2_footer_comment_row(conn, request, page_row, c, body_format) for _, c in window]
    next_cur = _v2_encode_cursor("cm", active_sort, window[-1][0]) if has_more and window else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/pages/{page_id}/inline-comments",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_INLINE_COMMENTS,
)
async def confluence_v2_page_inline_comments(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 inline comments listing (always empty: corpus holds footer comments)."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    _v2_status_list(request, "ContentStatus", _V2_COMMENT_STATUSES)
    _v2_status_list(
        request,
        "InlineCommentResolutionStatus",
        _V2_RESOLUTION_STATUSES,
        name="resolution-status",
    )
    _v2_sort(request, "CommentSortOrder", _V2_COMMENT_SORTS)
    _v2_decode_cursor(request, expected_kind="cm")
    limit = _v2_limit_parse(request)
    _v2_format(request, "body-format", "PrimaryBodyRepresentation", _V2_LIST_BODY_FORMATS)
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    _v2_require_page(conn, ids, parsed_id)
    return _v2_list_response(request, response, [], limit=limit, has_more=False, next_cursor=None)


@router.get(
    "/wiki/api/v2/pages/{page_id}/attachments",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_ATTACHMENTS,
)
async def confluence_v2_page_attachments(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 attachments listing (always empty: corpus states no attachment)."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    _v2_status_list(request, "AttachmentStatus", _V2_ATTACHMENT_STATUSES)
    _v2_sort(request, "AttachmentSortOrder", _V2_ATTACHMENT_SORTS)
    _v2_decode_cursor(request, expected_kind="at")
    limit = _v2_limit_parse(request, default=50)
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    _v2_require_page(conn, ids, parsed_id)
    return _v2_list_response(request, response, [], limit=limit, has_more=False, next_cursor=None)


@router.get(
    "/wiki/api/v2/pages/{page_id}/labels",
    response_model=ConfluenceResults,
    openapi_extra=_P_V2_LABELS,
)
async def confluence_v2_page_labels(
    request: Request,
    response: Response,
    page_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Paged Confluence v2 labels listing for a page."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(page_id)
    prefix = _v2_format(request, "prefix", "LabelPrefix", _V2_LABEL_PREFIXES, allow_empty=True)
    sort = _v2_sort(request, "LabelSortOrder", _V2_LABEL_SORTS)
    cursor = _v2_decode_cursor(request, expected_kind="lb")
    limit = _v2_limit_parse(request)
    _v2_limit_check(limit)
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    row = store.confluence_by_id(conn, parsed_id, visible_ids=ids)
    if row is None or (row["subtype"] or "page") != "page":
        raise errors_atlassian.v2_content_not_found(parsed_id)
    active_sort = cursor["s"] if cursor is not None else sort
    if limit == 0 or (prefix is not None and prefix != "global"):
        return _v2_list_response(
            request, response, [], limit=limit, has_more=False, next_cursor=None
        )
    labels = sorted(
        (
            (synth.confluence_id(lbl), lbl)
            for lbl in store.jcol(row, "labels")
            if cursor is None or synth.confluence_id(lbl) > cursor["id"]
        ),
        key=lambda item: item[0],
    )
    window = labels[:limit]
    has_more = len(labels) > limit
    results = [{"id": str(lid), "name": lbl, "prefix": "global"} for lid, lbl in window]
    next_cur = _v2_encode_cursor("lb", active_sort, window[-1][0]) if has_more and window else None
    return _v2_list_response(
        request, response, results, limit=limit, has_more=has_more, next_cursor=next_cur
    )


@router.get(
    "/wiki/api/v2/spaces/{space_id}",
    response_model=ConfluencePage,
    openapi_extra=_P_V2_SPACE_GET,
)
async def confluence_v2_space_get(
    request: Request,
    response: Response,
    space_id: str = PathParameter(json_schema_extra={"type": "integer"}),
):
    """Single-space fetch on the Confluence v2 REST API."""
    caller = _v2_caller(request)
    parsed_id = _v2_id(space_id)
    description_format = _v2_format(
        request, "description-format", "SpaceDescriptionBodyRepresentation", _V2_DESCRIPTION_FORMATS
    )
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    container = store.atlassian_container_by_id(conn, "confluence", str(parsed_id))
    if container is None:
        raise errors_atlassian.v2_not_found("space", parsed_id)
    # A space the caller cannot view has a title of its own (Confluence Cloud, 2026-12-29).
    if not any(r["name"] == container for r in _reachable_spaces(conn, ids)):
        raise errors_atlassian.v2_error(404, "NOT_FOUND", "Not Found")
    response.headers["Link"] = f'<{_site(request)}/wiki>; rel="base"'
    return _v2_space_row(conn, request, container, parsed_id, description_format, single=True)


def _cql_context(value: str) -> dict | None:
    """The search context real reads from ``value``, or None when it refuses it.

    Measured on Confluence Cloud on 2026-12-07. Real reads the first JSON value and ignores what
    follows it, so `{"a":1} x` and `{"a":1}{"b":2}` are read. It refuses `NaN` and `Infinity`, a
    number of more than 1000 digits as :func:`_jira_json_number` counts them, and nesting deeper
    than 1000 levels; a value nested deep enough to exhaust Python's reader first is refused too.
    The value is an object. A `spaceKey` that is an array or an object is refused, a `contentId`
    is an integer or a string :func:`_parse_long` reads, within a `long` either way, and
    `contentStatuses` is an array of strings; each of the three may be null. Seven other names
    given an object were not read. Real answers a JSON null as the value, or among
    `contentStatuses`, with a null-pointer 500, which this server refuses."""
    oversized: list[_JiraOversizedNumber] = []
    try:
        context, _end = json.JSONDecoder(
            parse_constant=_refuse_a_json_constant,
            parse_int=_jira_json_number(int, oversized),
            parse_float=_jira_json_number(float, oversized),
        ).raw_decode(value.lstrip(" \t\n\r"))
    except (ValueError, RecursionError):
        return None
    if oversized or not isinstance(context, dict):
        return None
    level, depth = [context], 0
    while level and depth <= 1000:
        depth += 1
        level = [
            inner
            for outer in level
            for inner in (outer.values() if isinstance(outer, dict) else outer)
            if isinstance(inner, (dict, list))
        ]
    content_id = context.get("contentId")
    statuses = context.get("contentStatuses")
    valid = (
        depth <= 1000
        and not isinstance(context.get("spaceKey"), (list, dict))
        and (
            content_id is None
            or (isinstance(content_id, str) and _parse_long(content_id) is not None)
            or (type(content_id) is int and -(2**63) <= content_id < 2**63)
        )
        and (
            statuses is None
            or (isinstance(statuses, list) and all(isinstance(each, str) for each in statuses))
        )
    )
    return context if valid else None


@router.get("/wiki/rest/api/search", response_model=ConfluenceResults, openapi_extra=_P_CQL)
async def confluence_cql_search(request: Request):
    """CQL search used by Confluence clients (e.g. mcp-atlassian). Real reads a query as a
    boolean expression, which this server evaluates through `_cql_parse`. Eleven clauses are read:
    a `~` operand matches the rows a keyword search over the ACL-visible corpus finds, and
    `space`, `type`, `label`, `id`, `ancestor` and `parent` match on their fields. `created` and
    `lastmodified` match on their seconds, a bare date its whole UTC day; `creator` and
    `contributor` match on the author's account id, `currentUser()` the caller's; `title` under `=`
    or `in (...)` matches the whole title, case aside. `id`, `ancestor` and `parent` take `=` or
    `in (...)` and name the content id the content reads serve; `parent` selects the direct
    children and `ancestor` every descendant, grandchildren included (Confluence Cloud, 2026-10-26,
    over a chain of three pages). Each clause also reads negated — `!=`, `not in (...)`, or a
    `not` after `and` before the clause, in parentheses or not — and leaves out the rows the clause
    names, every negated clause read and a row the field is absent on passing: a page with no
    parent passes `parent != …` and one with no label passes `label != …` (measured over the same
    chain on 2026-10-26 and 2026-10-27). Real answers `parent in (...)` and `parent not in (...)`
    with a 500, where this server selects, or leaves out, the children of each id the list names.

    Measured 2026-10-05 with no `~`: real's `type=page` is every page on the site and
    `space=<KEY> and type=page` that space's pages; its `space=<KEY>` also holds the space's
    attachments, comments and the space itself, where this server answers the space's pages and
    blogposts. A CQL holding none of the eleven names only fields this route does not read, and
    answers no row. A `Content-Type` it will not read is refused before this runs
    (:func:`_refuse_the_search_media_type`)."""
    conn = auth.conn(request)
    caller = _confluence_caller(request, not_permitted=True)
    ids = auth.visible_ids(request, caller)
    # Not `_confluence_page_params`: see `_cql_page_param`.
    limit = _cql_page_param(request, "limit", 25)
    start = _cql_page_param(request, "start", 0)
    if limit is None or start is None:
        return Response(status_code=404)
    # the first value, between the 404 and the negative check: see `errors_atlassian.cql_required`
    cqls = request.query_params.getlist("cql")
    if not cqls or not cqls[0]:
        raise errors_atlassian.cql_required()
    cql = cqls[0]
    # the first value, before the negative check (Confluence Cloud, 2026-12-07)
    context = (request.query_params.getlist("cqlcontext") or [""])[0]
    parsed_context = _cql_context(context) if context else {}
    if parsed_context is None:
        raise errors_atlassian.cql_context_not_parsed(context)
    m = re.search(r'(?:text|title)\s*~\s*"?([^"~]+)"?', cql) or re.search(r'~\s*"?([^"~]+)"?', cql)
    term = m.group(1).strip() if m else ""

    # the position each `not` in the query reaches to, over the whitespace and the one parenthesis
    # that may stand between it and a clause: a clause starting there is the one that `not` negates.
    # Read once for the clause readers below, so telling whether a `not` negates a match is one
    # lookup.
    not_reaches = {m.end() for m in re.finditer(r"\bnot\s*\(?\s*", cql, re.IGNORECASE)}

    # honor the common structured CQL clauses: space / type / label / id / ancestor / parent

    def _first_unnegated(pattern: str, flags: int = 0):
        # the first match of `pattern` no `not` straight before it negates, the clause in
        # parentheses or not: a clause a `not` rides on is read by `_negated` below, not as the
        # clause it negates.
        for m in re.finditer(pattern, cql, flags):
            if m.start() not in not_reaches:
                return m
        return None

    ms = _first_unnegated(r'space(?:\.key)?\s*=\s*"?([A-Za-z0-9_-]+)"?')
    space_key = ms.group(1) if ms else None
    space_unresolvable = False
    container = None
    if space_key:
        container = _space_container_for_key(conn, space_key)
        if container is None:
            # unresolvable space=/space.key= clause: strict 0 matches, not the unfiltered corpus.
            space_unresolvable = True
    mt = _first_unnegated(r'type\s*=\s*"?(page|blogpost|comment)"?')
    want_type = mt.group(1) if mt else None
    ml = _first_unnegated(r'label\s*(?:=|in)\s*"?([^")\s]+)"?')
    want_label = ml.group(1) if ml else None

    def _content_ids(field: str) -> list[set[str]]:
        # the ids each `<field> = <id>` and `<field> in (<id>, ...)` clause names, bare or quoted,
        # the first of each spelling read, as for the clauses above; a list that is empty or ends
        # in a comma is `_cql_refusal`'s 400 below.
        clauses = []
        m = _first_unnegated(rf'\b{field}\s*=\s*"?([A-Za-z0-9_-]+)"?', re.IGNORECASE)
        if m:
            clauses.append({m.group(1)})
        m = _first_unnegated(rf"\b{field}\s+in\s*\(([^)]*)\)", re.IGNORECASE)
        if m:
            clauses.append({v.strip().strip("\"'") for v in m.group(1).split(",")})
        return clauses

    want_ids = _content_ids("id")
    want_ancestors = _content_ids("ancestor")
    want_parents = _content_ids("parent")

    def _negated(field: str, value: str = r'"?([A-Za-z0-9_-]+)"?') -> list[set[str]]:
        # the values each negated `<field>` clause names, every one of them, as `_content_ids`
        # reads a value or a list: `<field> != <value>`, `<field> not in (...)`, and
        # `<field> = <value>` or `<field> in (...)` after a `not`, in parentheses or not.
        clauses = []
        one = rf"\b{field}\s*!=\s*{value}|\bnot\s*\(?\s*\b{field}\s*=\s*{value}"
        for m in re.finditer(one, cql, re.IGNORECASE):
            clauses.append({m.group(1) or m.group(2)})
        listed = rf"(?:\b{field}\s+not|\bnot\s*\(?\s*\b{field})\s+in\s*\(([^)]*)\)"
        for m in re.finditer(listed, cql, re.IGNORECASE):
            clauses.append({v.strip().strip("\"'") for v in m.group(1).split(",")})
        return clauses

    not_ids = _negated("id")
    not_ancestors = _negated("ancestor")
    not_parents = _negated("parent")
    not_types = _negated("type")
    not_labels = _negated("label", r'"?([^")\s]+)"?')
    # a negated space clause names keys, as the positive one does; a key naming no space leaves
    # nothing out, where the positive clause matches nothing (Confluence Cloud, 2026-10-27).
    not_spaces = _negated(r"space(?:\.key)?")
    not_containers: set[str] = set()
    for named in not_spaces:
        for key in named:
            resolved = _space_container_for_key(conn, key)
            if resolved is not None:
                not_containers.add(resolved)
    _refuse_negative_page_params(limit, start)
    tokens = _cql_tokens(cql)
    grammar = _cql_grammar_refusal(tokens)
    if grammar is not None:
        raise grammar
    refusal = _cql_refusal(tokens)
    if refusal is not None:
        raise refusal
    # the caller `currentUser()` names and the moment the date functions read, for the refusals that
    # name a value and for the reading below
    account = synth.atlassian_account_id(caller.email) if caller.email else None
    now = datetime.now(timezone.utc)
    trace = request_ids(request)["atl-traceid"]
    cannot_run = _cql_cannot_run(tokens, account, now, trace) or _cql_order_failure(tokens)
    if cannot_run is not None:
        raise cannot_run

    # the rows the clause readers filter, read only for a query `_cql_parse` does not cover: the
    # full ACL-visible match set, filtered by the clauses, then paginated — so totalSize reflects
    # the true match count (not just the returned page).
    def _clause_rows() -> list:
        if term:
            return store.search_documents(conn, term, "confluence", ids, limit=None, offset=0)
        if (
            space_key
            or want_type
            or want_label
            or want_ids
            or want_ancestors
            or want_parents
            or not_ids
            or not_ancestors
            or not_parents
            or not_types
            or not_labels
            or not_spaces
        ):
            return store.list_documents(
                conn, "confluence", container=None, visible_ids=ids, limit=-1, offset=0
            )
        return []

    # the parent of every row fetched, and of every page read since, so each link of a chain is
    # read once; a link outside the fetched rows (a page the `~` term missed, or one the caller
    # cannot see) is read from the store, as the content read's `ancestors` expansion does.
    parents: dict = {}

    def _ancestor_ids(row) -> set[str]:
        chain: set[str] = set()
        pid = row["parent_id"]
        while pid is not None and str(pid) not in chain:  # a chain that loops stops here
            key = str(pid)
            chain.add(key)
            if key not in parents:
                prow = store.get_document(conn, "confluence", pid)
                parents[key] = prow["parent_id"] if prow is not None else None
            pid = parents[key]
        return chain

    def _match(r) -> bool:
        if space_unresolvable:
            return False
        if container and r["space"] != container:
            return False
        if want_type and (r["subtype"] or "page") != want_type:
            return False
        if want_label and want_label not in store.jcol(r, "labels"):
            return False
        if any(str(r["id"]) not in named for named in want_ids):
            return False
        if want_parents and (
            r["parent_id"] is None
            or any(str(r["parent_id"]) not in named for named in want_parents)
        ):
            return False
        if want_ancestors:
            chain = _ancestor_ids(r)
            if any(named.isdisjoint(chain) for named in want_ancestors):
                return False
        # a negated clause leaves out the rows the clause it negates selects, so a row the
        # field is absent on — no parent, no label, no ancestor — passes it
        if r["space"] in not_containers:
            return False
        if any((r["subtype"] or "page") in named for named in not_types):
            return False
        if any(not named.isdisjoint(store.jcol(r, "labels")) for named in not_labels):
            return False
        if any(str(r["id"]) in named for named in not_ids):
            return False
        if r["parent_id"] is not None and any(
            str(r["parent_id"]) in named for named in not_parents
        ):
            return False
        if not_ancestors:
            chain = _ancestor_ids(r)
            if any(not named.isdisjoint(chain) for named in not_ancestors):
                return False
        return True

    # The boolean reading of the query (`_cql_parse`). A `~` atom is membership in that term's
    # keyword-search set; the other atoms read their fields as the readers above do (an absent field
    # passes a negated clause, a space key resolves through `_space_container_for_key`, an
    # unresolvable positive space key matches nothing). The rows read are the matches of the
    # leftmost positive `~` atom on the query's top-level `and`s, where there is one, and the full
    # ACL-visible corpus otherwise, so a lone negated `~` answers every
    # row but the term's matches, as real does. An atom this route does not read passes, negated or
    # not, and a query with no atom it reads answers no row. Beside an `id in (...)` naming three
    # pages made that day, real answered `lastmodified > 2020-01-01`, `created >= "2020-01-01"`,
    # `creator = currentUser()` and `not lastmodified > 2999-01-01` with the three, and
    # `lastmodified > 2999-01-01`, `not lastmodified > 2020-01-01` and `not creator = currentUser()`
    # with none, as this route does (Confluence Cloud, 2026-10-28). Where the tokens do not parse
    # this way, the clause readers above stay the answer.
    try:
        expr = _cql_parse(tokens, account, now)
        term_sets: dict[str, set[str]] = {}

        # `expr` nests a level per operator on its deepest path, as deep as Python's recursion
        # limit in queries real answers (`_cql_parse`), so each walk over it below keeps a stack
        # rather than recursing.
        def _needed_term(node) -> str | None:
            pending = [node]
            while pending:
                node = pending.pop()
                if node[0] == "and":
                    pending += (node[2], node[1])
                elif node[0] == "atom" and node[2] == "~" and node[5] and not node[4]:
                    return node[3][0]
            return None

        needed = _needed_term(expr)
        if needed is None:
            eval_rows = store.list_documents(
                conn, "confluence", container=None, visible_ids=ids, limit=-1, offset=0
            )
        else:
            eval_rows = store.search_documents(
                conn, needed, "confluence", ids, limit=None, offset=0
            )
            term_sets[needed] = {str(r["id"]) for r in eval_rows}
        parents.update({str(r["id"]): r["parent_id"] for r in eval_rows})

        def _term_ids(term: str) -> set[str]:
            if term not in term_sets:
                term_sets[term] = {
                    str(h["id"])
                    for h in store.search_documents(
                        conn, term, "confluence", ids, limit=None, offset=0
                    )
                }
            return term_sets[term]

        def _eval(node, r) -> bool:
            # `and` and `or` read their right side only where the left leaves the answer open.
            waiting = []  # (node, right): an operator waiting on a side's answer
            while True:
                kind = node[0]
                if kind in ("and", "or") or (
                    kind == "not" and (node[1][0] != "atom" or node[1][5])
                ):
                    waiting.append((node, False))
                    node = node[1]
                    continue
                answer = True if kind == "not" else _holds(node, r)
                while waiting:
                    above, right = waiting.pop()
                    if above[0] == "not":
                        answer = not answer
                    elif not right and answer == (above[0] == "and"):
                        waiting.append((above, True))
                        node = above[2]
                        break
                else:
                    return answer

        def _holds(node, r) -> bool:
            _, field, op, values, negated, readable = node
            if not readable:
                return True
            if field in ("text", "sitesearch") or (field == "title" and op == "~"):
                hit = str(r["id"]) in _term_ids(values[0])
            elif field == "title":
                hit = r["title"].lower() in {v.lower() for v in values}
            elif field in _CQL_DATE_FIELDS:
                moment = (
                    _confluence_ts(r["updated_ts"], r["created_ts"], r["id"])
                    if field == "lastmodified"
                    else (
                        r["created_ts"]
                        if r["created_ts"] is not None
                        else synth.epoch(str(r["id"]))
                    )
                )
                hit = _cql_date_hit(values[0], op, moment)
            elif field in _CQL_PERSON_FIELDS:
                hit = synth.atlassian_account_id(r["author_email"] or "unknown") in values
            elif field in ("space", "space.key"):
                containers = {_space_container_for_key(conn, v) for v in values} - {None}
                hit = r["space"] in containers
            elif field == "type":
                hit = (r["subtype"] or "page") in values
            elif field == "label":
                hit = not set(values).isdisjoint(store.jcol(r, "labels"))
            elif field == "id":
                hit = str(r["id"]) in values
            elif field == "ancestor":
                hit = not set(values).isdisjoint(_ancestor_ids(r))
            elif field == "parent":
                hit = r["parent_id"] is not None and str(r["parent_id"]) in values
            else:  # pragma: no cover - readable is False for any other field
                hit = False
            return (not hit) if negated else hit

        def _reads(node) -> bool:
            pending = [node]
            while pending:
                node = pending.pop()
                if node[0] != "atom":
                    pending += node[1:]
                elif node[5]:
                    return True
            return False

        matched = [r for r in eval_rows if _eval(expr, r)] if _reads(expr) else []
    except _CQLRefusal as refuse:
        raise refuse.refusal
    except _CQLParseError:
        everything = _clause_rows()
        parents.update({str(r["id"]): r["parent_id"] for r in everything})
        matched = [r for r in everything if _match(r)]

    # The corpus holds current content only, so a nonempty contentStatuses containing only
    # draft/archived, in any case, lists nothing. Confluence Cloud GET /wiki/rest/api/search
    # listed 9 pages without a context, and none for draft, archived or both (2026-12-07), or for
    # ["DRAFT"], ["Draft"], ["ARCHIVED"], ["draft","draft"] or ["archived","draft"] (2026-12-09).
    # Current/unknown statuses beside draft, an empty list and null kept current pages.
    statuses = parsed_context.get("contentStatuses")
    if statuses and all(status.lower() in ("draft", "archived") for status in statuses):
        matched = []

    # Measured against Confluence Cloud on 2026-10-04 and 2026-10-31: text searches and
    # type lists with no explicit order serve content in descending order of its id as a string,
    # independent of relevance; the number after `att` is used for an attachment. The content
    # rows served here store their numeric id, and this does not change explicit orders.
    default_order = not any(
        a[0] == b[0] == "WORD" and a[1].lower() == "order" and b[1].lower() == "by"
        for a, b in zip(tokens, tokens[1:])
    )
    if default_order:
        matched.sort(key=_cql_sort_value, reverse=True)

    # An empty `cursor` is none, and of a repeated one the first is read, measured 2026-10-04.
    sent_cursor = (request.query_params.getlist("cursor") or [None])[0]
    after = _cql_search_after(sent_cursor) if sent_cursor else None
    total = len(matched)
    position = _cql_position(matched, after[0], default_order=default_order) if after else 0
    rows = matched[position : position + limit]
    reached = position + max(len(rows), 1)
    if reached < total and start + max(len(rows), 1) > 2**31 - 1:
        raise errors_atlassian.search_next_out_of_range()
    # A search's `expand` names members of the row: a term under `content.` names on the row's
    # `content` what the rest of the term names on a content read, and any other term
    # (`body.storage`, ` content.space`) names nothing there, measured on Confluence Cloud on
    # 2026-11-17 and 2026-11-18.
    content_expand = ",".join(
        term.removeprefix("content.")
        for term in (_str_param(request, "expand", "") or "").split(",")
        if term.startswith("content.")
    )
    excerpt_mode = (request.query_params.getlist("excerpt") or ["highlight"])[0]
    cut, escape = _CQL_EXCERPT_MODES.get(excerpt_mode, (0, False))
    results = []
    for r in rows:
        page = _confluence_page(conn, request, r, content_expand, search=True)
        excerpt = r["content"][:cut]
        last_modified = _confluence_ts(r["updated_ts"], r["created_ts"], r["id"])
        key = synth.confluence_space_key(r["space"])
        # Measured on Confluence Cloud on 2026-12-08 over its nine pages: a page row carried the
        # members below in this order. Its `breadcrumbs` was `[]` on all nine, six of which have
        # an ancestor, its `score` was `0.0`, and its `resultGlobalContainer` was
        # `{"title": <space name>, "displayUrl": "/spaces/<key>"}`. Its `iconCssClass` was
        # `aui-icon content-type-page` on a page and `aui-icon content-type-live-page` on a live
        # doc; the site held no blog post, so a blog post's is this server's reading. Its
        # `friendlyLastModified` was the UTC date of `lastModified` as `Sep 03, 2026`, on dates
        # from 2026-09-03 to 2026-10-31.
        results.append(
            {
                "content": page,
                # On Confluence Cloud a search result's `excerpt` stopped partway through the page's
                # text at 334 characters on one page and at 360 on another, measured 2026-12-08 and
                # 2026-12-09: no one count of characters gives both stops, and this server stops at
                # the longer. Measured on 2026-12-15, `indexed` and `indexed_unescaped` stopped at
                # 50, the entities came after the cut, of a repeated `excerpt` the first was read,
                # and the `title` was escaped only under `highlight`, sent or not. On 2026-12-19
                # the `title` was as stored, and the `excerpt` `""`, under `HIGHLIGHT`, an
                # `excerpt` with no value and `highlight,none`.
                "title": (
                    r["title"].translate(_CONFLUENCE_SEARCH_ENTITIES)
                    if excerpt_mode == "highlight"
                    else r["title"]
                ),
                "excerpt": excerpt.translate(_CONFLUENCE_SEARCH_ENTITIES) if escape else excerpt,
                "url": page["_links"]["webui"],
                "resultGlobalContainer": {
                    "title": r["space"],
                    "displayUrl": f"/spaces/{key}",
                },
                "breadcrumbs": [],
                "entityType": "content",
                "iconCssClass": f"aui-icon content-type-{r['subtype'] or 'page'}",
                "lastModified": synth.rfc3339_millis(last_modified),
                "friendlyLastModified": synth.utc_datetime(last_modified).strftime("%b %d, %Y"),
                "score": 0.0,
            }
        )
    links = _confluence_envelope(
        request,
        "/rest/api/search",
        start=start,
        limit=limit,
        size=len(results),
        total=total,
        cursor=_cql_cursor(rows, matched, position),
        sent_cursor=sent_cursor,
        reached=reached,
    )
    return Response(
        errors_atlassian._confluence_json(
            {
                "results": results,
                "start": start,
                "limit": limit,
                "size": len(results),
                "totalSize": total,
                "cqlQuery": _cql_written_back(tokens, _cql_space_key_spelling(conn, ids)),
                "searchDuration": 5,
                "archivedResultCount": 0,
                "_links": links,
            }
        ),
        media_type="application/json",
    )


@router.get(
    "/wiki/rest/api/contentbody/convert/async/bulk/tasks",
    openapi_extra={
        "parameters": [
            {
                "name": "ids",
                "in": "query",
                "required": False,
                "schema": {"type": "array", "items": {"type": "string"}},
            }
        ]
    },
)
async def confluence_conversion_tasks(request: Request):
    """The bulk read Confluence Cloud answered on 2026-10-22 and 2026-11-17 with a FAILED task for
    each `ids` value, in request order with a repeat kept: `ids=a,b` is the one id `a,b`, and an
    `ids` with an empty value or no `=` is one task with an empty id. No id names a task here
    (:func:`confluence_conversion_task`)."""
    return [
        {
            "webresource": None,
            "embeddedContent": [],
            "content": None,
            "mediaToken": None,
            "renderTaskId": task_id,
            "status": "FAILED",
            "error": "ID is invalid or nonexistent",
        }
        for task_id in request.query_params.getlist("ids")
    ]


@router.get("/wiki/rest/api/contentbody/convert/async/{task_id}")
async def confluence_conversion_task(task_id: str, request: Request):
    """Confluence Cloud conversion-task read, measured 2026-10-22 and 2026-11-17: an id outside the
    pattern, a non-ASCII letter included, is a 400 with a credential or without; one inside it is a
    403 to a caller a credential resolves, and a 401 naming the site's OAuth realm to a request with
    no credential or a Basic pair real rejects. Backlot starts no conversions, so no id names a
    task."""
    headers = None
    pattern = r"^[\w-:]*_-{0,1}\w*_{0,1}\w*$"
    # Keep Java's pattern in the message; Python requires the literal hyphen last.
    if re.fullmatch(r"^[\w:-]*_-{0,1}\w*_{0,1}\w*$", task_id, re.ASCII) is None:
        status = 400
        message = f"api.BadRequestException: ID must match pattern: {pattern}"
    elif auth.atlassian_caller(request).is_anonymous:
        status = 401
        message = (
            "AuthenticationRequiredException: User must be authenticated "
            "to get non anonymous conversion job."
        )
        realm = quote(f"{_site(request)}/wiki", safe="")
        headers = {"WWW-Authenticate": f'OAuth realm="{realm}"'}
    else:
        status = 403
        message = "api.PermissionException: null"
    allowed = status != 401
    raise errors_atlassian.AtlassianError(
        status,
        {
            "statusCode": status,
            "data": {"authorized": allowed, "valid": True, "errors": [], "successful": allowed},
            "message": "com.atlassian.confluence.api.service.exceptions." + message,
        },
        headers=headers,
    )


def _refuse_content_orderby(orderby: str) -> None:
    """Confluence Cloud's refusals of an `orderby` on `GET /wiki/rest/api/content` it cannot read,
    measured 2026-11-28 and 2026-12-06. The text after the first space is the direction, which
    must be `asc` or `desc` when there is any, and the text before it is the field, which must be
    `title`, `history.createdDate` or `id`. The direction is read first, each refusal names the
    whole value, and an empty value is no `orderby`. Real answered these after a malformed escape
    and `start`'s bound and ahead of the space lookup, `postingDay`, the type refusals and a
    negative `limit`. After those, :func:`confluence_content_list` refuses a value this passes
    beside a type Confluence does not have, and then `id`.
    """
    if not orderby:
        return
    field, _, direction = orderby.partition(" ")
    if direction and direction not in ("asc", "desc"):
        raise errors_atlassian.unsupported_content_orderby(orderby, "direction")
    if field not in ("title", "history.createdDate", "id"):
        raise errors_atlassian.unsupported_content_orderby(orderby, "field")


def _all_content_rows(conn, container, ids, title, subtype):
    """Every row `confluence_content_list` serves, in id order, in 1000-row batches: the listing
    a sort or a day filter needs whole before it pages."""
    rows = []
    offset = 0
    while True:
        batch = store.list_documents(
            conn,
            "confluence",
            container,
            ids,
            limit=1000,
            offset=offset,
            title=title,
            subtype=subtype,
        )
        rows.extend(batch)
        if len(batch) < 1000:
            break
        offset += len(batch)
    return rows


def _sort_content_rows(rows, orderby):
    """Sort content rows as `orderby` asks: `title` by title, `history.createdDate` by creation
    time, ascending unless the value ends with ` desc`. A row with no creation time takes the
    synthesized one the `postingDay` filter uses. Rows with equal keys keep the id order they
    arrived in, and `desc` reverses the whole ascending order, equal keys included: Confluence
    Cloud listed two pages with one title in one order under `title` and in the opposite order
    under `title desc` (2026-12-08, `limit=50`), but in one order under both beside a `title`
    filter naming that title, which this does not reproduce. Title order here is code-point
    order, which does not reproduce locale-specific collation; no `orderby` beside a `postingDay`
    keeps the title order that filter measured."""
    field, _, direction = orderby.partition(" ")
    if field == "history.createdDate":

        def created(row):
            created = row["created_ts"]
            if created is None:
                created = synth.epoch(str(row["id"]))
            return created

        rows.sort(key=created)
    else:
        rows.sort(key=lambda row: row["title"])
    if direction == "desc":
        rows.reverse()
    return rows


@router.get("/wiki/rest/api/content", response_model=ConfluenceResults, openapi_extra=_P_CONTENT)
async def confluence_content_list(request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    ids = auth.visible_ids(request, caller)
    expand = _str_param(request, "expand", "") or ""
    # The refusals in the order `_CONTENT_TYPES` records. An empty `type` is no type, and a
    # repeated one is a single value with a comma in it, which names no type.
    limit = _int_param(request, "limit", 25)
    start = _int_param(request, "start", 0)
    content_type = _str_param(request, "type") or "page"
    answer = _CONTENT_TYPES.get(content_type)
    if answer is not None and start > _CONTENT_START_BOUND:
        raise errors_atlassian.start_too_large()
    _refuse_expand_beyond_eight_subexpansions(expand)
    _refuse_a_malformed_escape(request)
    orderby = _str_param(request, "orderby", "") or ""
    _refuse_content_orderby(orderby)
    space_key = _str_param(request, "spaceKey")
    container = _content_space(conn, ids, space_key) if space_key else None
    posting_day = _str_param(request, "postingDay", "") or ""
    _refuse_a_malformed_posting_day(posting_day)
    # Backlot holds current content only. Measured on Confluence Cloud on 2026-12-08 and 2026-12-09,
    # with `status` read as `_content_statuses` reads it: an empty `status` and a set naming
    # `current` listed the pages (`any`; `current` after a space or a tab, or before a space;
    # `current,trashed`; `trashed,current`; `current` and `trashed` sent as two `status`), and
    # these none: `trashed`, `archived`, `draft`, `historical`, `bogus`, `CURRENT`, `current` after
    # a no-break space, `trashed,archived`. Beside a `spaceKey`, `trashed` alone was refused
    # (`trashed`, after a space or a tab, `trashed,trashed`, `trashed` sent twice), and these were
    # not: `current`, `any`, `archived`, `draft`, `historical`, `bogus`, `TRASHED`, `trashed` after
    # a no-break space, `trashed,archived`, `archived,trashed`, `trashed,draft`, `current,trashed`,
    # `any,trashed`.
    statuses = _content_statuses(request)
    if space_key and statuses == ["trashed"]:
        raise errors_atlassian.trashed_content_in_space()
    if answer == "unfetchable":
        raise errors_atlassian.content_finder_cannot_fetch(content_type)
    _refuse_negative_page_params(limit, start)
    limit = min(limit, 1000)
    if answer == "not_custom":
        raise errors_atlassian.not_a_custom_content_type(content_type)
    if answer == "no_container":
        raise errors_atlassian.attachment_without_container()
    # Measured on a Confluence Cloud tenant on 2026-10-03 and 2026-10-05: `title` answered the page
    # with that title whether spelled as stored, in lower case or in upper case, with or without
    # `spaceKey`, with no `next` when asked for one page at a time. A title no page has answered
    # `size: 0`, and so did the title's first word, the title with a space before or after it, a
    # space alone, and a repeated `title` in either order (`_str_param` joins it with a comma); an
    # empty `title` filters nothing.
    title = _str_param(request, "title") or None
    # A type Confluence does not have: refused on its own, and beside a space or a title the
    # filter that matches nothing.
    if answer is None and container is None and title is None:
        raise errors_atlassian.unknown_content_type(content_type)
    # The `orderby` refusals that come last, as `_refuse_content_orderby` gives them.
    if orderby and answer is None:
        raise errors_atlassian.custom_content_orderby()
    if orderby.partition(" ")[0] == "id":
        raise errors_atlassian.unknown_content_orderby_id()
    current = not statuses or "current" in statuses
    if answer is None or not current:
        total, rows = 0, []
    else:
        subtype = content_type if _str_param(request, "type") else None
        total = store.count_documents(
            conn, "confluence", container, ids, title=title, subtype=subtype
        )
        # An `orderby` sorts the whole listing before pagination (measured on Confluence Cloud
        # on 2026-12-06), so the page is a slice of the sorted rows, not of the id order
        # `list_documents` serves. A `postingDay` below re-sorts its own day's rows.
        if orderby and not posting_day:
            rows = _sort_content_rows(
                _all_content_rows(conn, container, ids, title, subtype), orderby
            )[start : start + limit]
        else:
            rows = store.list_documents(
                conn,
                "confluence",
                container,
                ids,
                limit=limit,
                offset=start,
                title=title,
                subtype=subtype,
            )
    if answer is not None and current and posting_day:
        parts = posting_day.split("-")
        if len(parts) >= 3 and all(_parse_long(part) is not None for part in parts[:3]):
            wanted = tuple(_parse_long(part) for part in parts[:3])
            # A day's pages are listed before pagination (measured on Confluence Cloud on
            # 2026-12-06): by title, unless an `orderby` names `history.createdDate`. The day is
            # read in UTC here. Code-point title order does not reproduce locale-specific
            # collation.
            matching = []
            for row in _all_content_rows(conn, container, ids, title, subtype):
                created = row["created_ts"]
                if created is None:
                    created = synth.epoch(str(row["id"]))
                stamp = datetime.fromtimestamp(created, timezone.utc)
                if (stamp.year, stamp.month, stamp.day) == wanted:
                    matching.append(row)
            _sort_content_rows(matching, orderby)
            total = len(matching)
            rows = matching[start : start + limit]
    results = [_confluence_page(conn, request, r, expand) for r in rows]
    links = _confluence_envelope(
        request,
        "/rest/api/content",
        start=start,
        limit=limit,
        size=len(rows),
        total=total,
    )
    return {"results": results, "start": start, "limit": limit, "size": len(rows), "_links": links}


@router.get(
    "/wiki/rest/api/content/{content_id}",
    response_model=ConfluencePage,
    openapi_extra=_P_CONTENT_GET,
)
async def confluence_content_get(content_id: str, request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    content_id, attachment = _content_id(content_id)
    # `version` and `status` as Confluence Cloud answered them on pages at version 1, on 2026-11-28
    # and 2026-12-05. A `version` below 1 is none: `0` and `-1` served the page and left `status`
    # to decide. Without one, a `status` holding `historical` was a 400, even beside `current`.
    # With one, a member other than `current`, `trashed`, `archived` and `historical` was a 400
    # naming the first such member in the set's order, and otherwise the version alone decided:
    # `2` to `5`, `999` and 2147483647 were the 404 an id naming nothing gets. Both 400s came
    # ahead of the page lookup: an id naming no page got them too. After it, with no version, a
    # `status` holding `current` (or `any`) served the page, `draft` alone was that same 404 on
    # seven pages and a draft on the other two (Backlot serves no drafts), and any other set was
    # the 404 naming it. No page past version 1 was measured, so a lower `version` of a later page
    # serves the current one.
    version = _int_param(request, "version", None, confluence_type="java.lang.Integer")
    expand = _str_param(request, "expand", None)
    _refuse_expand_beyond_eight_subexpansions(expand or "")
    if version is not None and version < 1:
        version = None
    statuses = _content_statuses(request)
    if version is None and "historical" in statuses:
        raise errors_atlassian.historical_content_without_a_version()
    fetched_by_version = ("current", "trashed", "archived", "historical")
    unfetched = [s for s in statuses if version is not None and s not in fetched_by_version]
    if unfetched:
        raise errors_atlassian.status_beside_a_version(unfetched[0])
    ids = auth.visible_ids(request, caller)
    row = store.confluence_by_id(conn, content_id, visible_ids=ids)
    if row is None or attachment:
        raise errors_atlassian.content_not_found("content", content_id, attachment=attachment)
    if version is not None and version > _confluence_version(row):
        raise errors_atlassian.content_not_found("content", content_id)
    if version is None and statuses and "current" not in statuses:
        if statuses == ["draft"]:
            raise errors_atlassian.content_not_found("content", content_id)
        named = ", ".join(statuses)
        raise errors_atlassian.content_not_found("content", content_id, status=named)
    # With no `expand` sent, or an empty one, real expands `space`, `history` and `version` and
    # leaves the body unexpanded, measured on Confluence Cloud on 2026-10-23; a sent one expands
    # exactly what it names (:func:`_confluence_page`).
    if not expand:
        expand = "space,history,version"
    return _confluence_page(conn, request, row, expand, single=True)


def _confluence_children_at_current_version(parent, version: int | None) -> bool:
    """On Confluence Cloud child/page and child/comment (measured 2026-12-15), 0 and the current
    parentVersion list the children. Earlier positive versions have none. Negative and future
    versions give a 404 after a `limit` or `start` that does not convert or is negative and after
    resolving the parent, and ahead of :func:`_refuse_a_start_past_java_int` (2026-12-16)."""
    if not version:
        return True
    current = _confluence_version(parent)
    if version < 0 or version > current:
        raise errors_atlassian.parent_content_version_not_found(parent["id"], version)
    return version == current


@router.get(
    "/wiki/rest/api/content/{content_id}/child/page",
    response_model=ConfluenceResults,
    openapi_extra=_P_CHILD_PAGE,
)
async def confluence_child_pages(content_id: str, request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    requested_id = content_id
    content_id, _ = _content_id(content_id)
    parent_version = _int_param(request, "parentVersion", None, confluence_type="java.lang.Integer")
    limit, start = _confluence_page_params(request)
    ids = auth.visible_ids(request, caller)
    parent = store.get_document(conn, "confluence", content_id, visible_ids=ids)
    if parent is None:
        raise errors_atlassian.content_not_found("child/page", content_id)
    current_version = _confluence_children_at_current_version(parent, parent_version)
    _refuse_a_start_past_java_int(limit, start)
    expand = _str_param(request, "expand", "") or ""
    kids = (
        store.children(conn, "confluence", content_id, visible_ids=ids) if current_version else []
    )
    page = kids[start : start + limit]
    results = [_confluence_page(conn, request, k, expand) for k in page]
    return {
        "results": results,
        "start": start,
        "limit": limit,
        "size": len(results),
        "_links": _confluence_envelope(
            request,
            f"/rest/api/content/{_linked_id(requested_id)}/child/page",
            start=start,
            limit=limit,
            size=len(results),
            total=len(kids),
        ),
    }


_CONFLUENCE_COMMENT_LOCATION = "footer"


def _confluence_comment(conn, request: Request, page, comment, expand: str) -> dict:
    """One comment of ``page``, as `child/comment` lists it.

    Measured on Confluence Cloud on 2026-12-16 on `child/comment`: `version`, `container` (the
    page's own row) and `body` are served where `expand` names them, `body` after `version`, and a
    name not served stays under `_expandable`. `space` stands where a page's row has it.

    An item that names `container` again anywhere behind a leading `container` is a 400, as
    `container.container` and `container.space.homepage.container` are; a page with no comments
    answers `container.children.comment.container` at 200 (Confluence Cloud, 2026-12-26)."""
    for item in expand.split(","):
        head, *rest = item.split(".")
        if head == "container" and "container" in rest:
            raise errors_atlassian.cannot_recursively_expand("container")
    ts = (
        comment["created_ts"]
        if comment["created_ts"] is not None
        else synth.epoch(str(comment["id"]))
    )
    author = comment["author_email"] or "unknown"
    cid = synth.atlassian_comment_id(comment["id"])
    named = {term.partition(".")[0] for term in expand.split(",")}
    row = {
        "id": cid,
        "type": "comment",
        **_confluence_content_aris(cid, "comment"),
        "status": "current",
        "title": f"Re: {page['id']}",
    }
    if "space" in named:
        tail = _confluence_expand_tail(expand, "space")
        row["space"] = _space(request, conn, page["space"], tail, listed=True)
    if "version" in named:
        row["version"] = {
            "number": 1,
            "when": synth.rfc3339_millis(ts),
            "by": _conf_user(author, _site(request)),
            "minorEdit": False,
            "message": "",
        }
    if "container" in named:
        tail = _confluence_expand_tail(expand, "container")
        row["container"] = _confluence_page(conn, request, page, tail)
    if "body" in named:
        terms = _confluence_expand_tail(expand, "body").split(",")
        body_named = {term.partition(".")[0] for term in terms}
        body = {
            name: {"value": write(), "representation": name}
            for name, write in _confluence_body_writers(comment["body"]).items()
            if name in body_named
        }
        unexpanded = [name for name in _CONFLUENCE_BODY_REPRESENTATIONS if name not in body]
        row["body"] = {**body, "_expandable": dict.fromkeys(unexpanded, "")}
    # Confluence Cloud, 2026-10-23: these are present even without an expand term.
    row["macroRenderedOutput"] = {}
    row["extensions"] = {
        "location": _CONFLUENCE_COMMENT_LOCATION,
        "_expandable": {"resolution": ""},
    }
    served = row.keys() & {"space", "version", "container", "body"}
    key = synth.confluence_space_key(page["space"])
    listed = _confluence_expandable(cid, f"/rest/api/content/{page['id']}", key, len(served))
    row["_expandable"] = {name: link for name, link in listed.items() if name not in served}
    row["_links"] = _confluence_comment_links(conn, request, page, cid)
    return row


def _confluence_comment_links(conn, request: Request, page, cid) -> dict:
    """A comment's `_links`: the `webui` of its page or blog post with `focusedCommentId`, then
    `self`. Measured on Confluence Cloud on 2026-12-16 on 351 `child/comment` rows under 62 pages
    and 8 blog posts."""
    key = synth.confluence_space_key(page["space"])
    created = page["created_ts"] if page["created_ts"] is not None else synth.epoch(str(page["id"]))
    webui = _confluence_webui(request, conn, page, key, page["subtype"] or "page", created)
    return {
        "webui": f"{webui}?focusedCommentId={cid}",
        "self": f"{_site(request)}/wiki/rest/api/content/{cid}",
    }


@router.get("/wiki/rest/api/content/{content_id}/child/comment", openapi_extra=_P_CHILD_COMMENT)
async def confluence_comments(content_id: str, request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    requested_id = content_id
    content_id, _ = _content_id(content_id)
    parent_version = _int_param(request, "parentVersion", None, confluence_type="java.lang.Integer")
    limit, start = _confluence_page_params(request, cap=1000)
    ids = auth.visible_ids(request, caller)
    parent = store.get_document(conn, "confluence", content_id, visible_ids=ids)
    if parent is None:
        raise errors_atlassian.content_not_found("child/comment", content_id)
    current_version = _confluence_children_at_current_version(parent, parent_version)
    _refuse_a_start_past_java_int(limit, start)
    expand = _str_param(request, "expand", "") or ""
    # Confluence Cloud child/comment on 2026-12-16 split a lone `location` at its commas and trimmed
    # each member, and took the values of a repeated one whole and untrimmed: `inline` beside
    # `bogus,footer` kept the inline comments alone, and `bogus` beside ` footer` none. A lone empty
    # value listed every comment, and a lone space none.
    locations = request.query_params.getlist("location")
    unsent = locations in ([], [""])
    if len(locations) == 1:
        locations = [member.strip(_JAVA_TRIMMED) for member in locations[0].split(",")]
    include_footer = unsent or _CONFLUENCE_COMMENT_LOCATION in locations
    comments = (
        store.doc_comments(conn, "confluence", content_id)
        if current_version and include_footer
        else []
    )
    results = [
        _confluence_comment(conn, request, parent, c, expand)
        for c in comments[start : start + limit]
    ]
    return {
        "results": results,
        "start": start,
        "limit": limit,
        "size": len(results),
        "_links": _confluence_envelope(
            request,
            f"/rest/api/content/{_linked_id(requested_id)}/child/comment",
            start=start,
            limit=limit,
            size=len(results),
            total=len(comments),
        ),
    }


@router.get("/wiki/rest/api/content/{content_id}/child/attachment", openapi_extra=_P_CONTENT_CHILD)
async def confluence_attachments(content_id: str, request: Request):
    """A page's attachments, which is the empty page for every page: a corpus record states no
    attachment, and this is the page real answers for a page holding none.
    """
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    requested_id = content_id
    content_id, _ = _content_id(content_id)
    limit, start = _confluence_page_params(request, default=50, absolute_uri=True)
    _refuse_a_start_past_java_int(limit, start)
    ids = auth.visible_ids(request, caller)
    if store.get_document(conn, "confluence", content_id, visible_ids=ids) is None:
        raise errors_atlassian.content_not_found("child/attachment", content_id)
    return {
        "results": [],
        "start": start,
        "limit": limit,
        "size": 0,
        "_links": _confluence_envelope(
            request,
            f"/rest/api/content/{_linked_id(requested_id)}/child/attachment",
            start=start,
            limit=limit,
            size=0,
            total=0,
        ),
    }


# The label prefixes real reads, in this case only (Confluence Cloud, 2026-10-14).
_LABEL_PREFIXES = frozenset({"global", "my", "team", "system"})


def _refuse_a_label_prefix(request: Request) -> None:
    """Confluence's 400 for a `prefix` it cannot convert, measured on `content/{id}/label` on
    2026-10-09 and 2026-10-14.

    Every `prefix` value is read, each split at its commas and each element trimmed as Java's
    `String.trim` trims (`%09global` is `global`); a single empty `prefix` is the parameter unsent.
    Any element outside :data:`_LABEL_PREFIXES` is the refusal, which names every element in the
    order sent: `?prefix=global&prefix=bogus` names `[global, bogus]`, `?prefix=global,` names
    `[global, ]` and `?prefix=%20` names `[]`."""
    values = request.query_params.getlist("prefix")
    if values in ([], [""]):
        return
    parts = [part.strip(_JAVA_TRIMMED) for value in values for part in value.split(",")]
    if not _LABEL_PREFIXES.issuperset(parts):
        raise errors_atlassian.label_prefixes_not_converted(parts)


@router.get("/wiki/rest/api/content/{content_id}/label", openapi_extra=_P_CONTENT_CHILD)
async def confluence_labels(content_id: str, request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    requested_id = content_id
    content_id, attachment = _content_id(content_id)
    # Real converts `limit` and `start`, then reads `prefix`, then refuses a broken escape in the
    # query, before it looks the page up, and refuses a negative or zero one after it: on an id
    # naming nothing, `?limit=abc` and `?prefix=bogus` are their 400s and `?limit=-1` and
    # `?limit=0` the 404 (Confluence Cloud, 2026-10-14, 2026-10-16, 2026-10-21 and 2026-11-27).
    _int_param(request, "limit", 200)
    _int_param(request, "start", 0)
    _refuse_a_label_prefix(request)
    _refuse_a_malformed_escape(request)
    ids = auth.visible_ids(request, caller)
    row = store.get_document(conn, "confluence", content_id, visible_ids=ids)
    if row is None or attachment:
        raise errors_atlassian.content_not_found("label", content_id, attachment=attachment)
    limit, start = _confluence_page_params(request, default=200, cap=200, refuse_zero=True)
    labels = store.jcol(row, "labels")
    results = [
        {"prefix": "global", "name": lbl, "id": str(synth.confluence_id(lbl)), "label": lbl}
        for lbl in labels[start : start + limit]
    ]
    return {
        "results": results,
        "start": start,
        "limit": limit,
        "size": len(results),
        "_links": _confluence_envelope(
            request,
            f"/rest/api/content/{_linked_id(requested_id)}/label",
            start=start,
            limit=limit,
            size=len(results),
            total=len(labels),
        ),
    }


@router.get("/wiki/rest/api/content/{content_id}/restriction/byOperation")
async def confluence_restrictions(content_id: str, request: Request):
    conn = auth.conn(request)
    caller = _confluence_caller(request)
    content_id, attachment = _content_id(content_id)
    ids = auth.visible_ids(request, caller)
    if store.get_document(conn, "confluence", content_id, visible_ids=ids) is None:
        raise errors_atlassian.content_not_found("restriction/byOperation", content_id)
    site = _site(request)
    named = _restriction_expansions(request)
    if named is not None and _expands_content_in_restrictions(
        [".".join(p[1:]) for paths in named.values() for p in paths if p[:1] == ["content"]]
    ):
        raise errors_atlassian.cannot_recursively_expand()
    answer = _restriction_operations(conn, request, content_id, ids, named)
    # The answer's own `self` names the id as read, after `att` when it was sent with one, where the
    # operations' links and `content` name it alone (Confluence Cloud, 2026-10-21 and 2026-11-12).
    listing_id = f"att{content_id}" if attachment else str(content_id)
    answer["_links"] = {
        "self": f"{site}/wiki/rest/api/content/{listing_id}/restriction/byOperation",
        "base": f"{site}/wiki",
        "context": "/wiki",
    }
    return answer


#: The operations `restriction/byOperation` answers, in the order real lists them.
_RESTRICTION_OPERATIONS = ("read", "update")


def _restriction_operations(
    conn,
    request: Request,
    content_id: str,
    ids,
    named: dict[str, list[list[str]]] | None,
    *,
    nested: bool = False,
) -> dict:
    """The operations `restriction/byOperation` serves for `named` (see
    :func:`_restriction_expansions`), each under its name, in real's order: both, with both lists,
    for None, and otherwise those `named` names, with the others under an `_expandable`. A page's
    `restrictions` serves the same objects, built with ``nested``, which serves no page inside an
    operation (see `_confluence_page`)."""
    emails = store.doc_member_emails(conn, "confluence", content_id)
    site = _site(request)
    users = [] if emails is None else [_conf_user(e, site) for e in sorted(emails)]
    path = f"{site}/wiki/rest/api/content/{content_id}/restriction/byOperation"
    content = f"/rest/api/content/{content_id}"
    lists = {
        "user": {"results": users, "start": 0, "limit": 200, "size": len(users)},
        "group": {"results": [], "start": 0, "limit": 200, "size": 0},
    }

    # Real's members in real's order (Confluence Cloud, 2026-10-09, 2026-10-14 and 2026-10-17):
    # each operation links to itself under this path, and the answer ends with the links a listing
    # carries. With no `expand`, both operations come with both lists. Once `expand` names
    # something, an operation it does not name is listed under the answer's `_expandable`, read
    # ahead of update whatever order `expand` names them in. A named operation comes with its
    # `restrictions` only when `expand` names them, and then with the lists it names, user ahead of
    # group, and the others under the `restrictions` object's own `_expandable`.
    def _op(name, paths, *, nested=False):
        op = {"operation": name}
        if paths is None or any(p[:1] == ["restrictions"] for p in paths):
            kinds = [
                k
                for k in lists
                if paths is None or any(p[:2] == ["restrictions", k] for p in paths)
            ]
            op["restrictions"] = {k: lists[k] for k in kinds}
            if unnamed := [k for k in lists if k not in kinds]:
                op["restrictions"]["_expandable"] = dict.fromkeys(unnamed, "")
            op["_expandable"] = {"content": content}
        else:
            op["_expandable"] = {"restrictions": "", "content": content}
        # Confluence Cloud, 2026-12-08: an item whose first segment after the operation is `content`
        # (`read.content`, `read.content.bogus`, `read.content.`) serves the page as the operation's
        # first member and takes `content` off its `_expandable`, which goes when nothing is left,
        # as under `read.content,read.restrictions.user`. An item naming a member past `content`
        # serves that member on the page with its name off the page's `_expandable`, in the order
        # `space`, `history`, `version`, `ancestors`, `operations`, `children`, `childTypes`,
        # `descendants`, `container`, then `macroRenderedOutput`, `body`, `metadata`, `extensions`
        # and `restrictions`, the same with the items named in opposite orders (2026-12-13,
        # `operations` and `childTypes` on a live doc, each as a content read serves it); `bogus`
        # and an item naming only `content` serve none. The page's `space` and `container` are each
        # the space read's own object (id, ari, key, alias, name, type, status, …), as a content
        # read serves them, and its `version` opens `by`, `when`, `friendlyWhen`,
        # `message`, `number`, where a content read's opens `number`. The page's `restrictions` is
        # this answer for the items past `restrictions`, with `_links` naming only `self`:
        # `restrictions` alone serves no operation and lists both under its `_expandable`,
        # `restrictions.read` serves `read` without its lists, and
        # `restrictions.read.restrictions.user` serves `read` with the user list (2026-12-13). An
        # item naming `content` again past `restrictions` (`read.content.restrictions.read.content`)
        # is refused before this, by :func:`_expands_content_in_restrictions`. On the nine pages
        # measured, `subType` and `subtype` were on the two live docs, not the rest.
        if not nested and paths is not None and any(p[:1] == ["content"] for p in paths):
            page_row = store.confluence_by_id(conn, content_id, visible_ids=ids)
            members = [
                ".".join(p[1:]) for p in paths if p[:1] == ["content"] and len(p) > 1 and p[1]
            ]
            under = [t.split(".")[1:] for t in members if t.split(".")[0] == "restrictions"]
            page_expand = ",".join(t for t in members if t.split(".")[0] != "restrictions")
            page = _confluence_page(conn, request, page_row, page_expand)
            if under:
                page["_expandable"].pop("restrictions")
            content_page = {
                "id": page["id"],
                "type": page["type"],
                **{k: page[k] for k in ("ari", "base64EncodedAri", "status", "title")},
            }
            for member in (
                "space",
                "history",
                "version",
                "ancestors",
                "operations",
                "children",
                "childTypes",
                "descendants",
                "container",
            ):
                if member not in page:
                    continue
                if member == "version":
                    content_page["version"] = _confluence_version_by_first(page["version"])
                else:
                    content_page[member] = page[member]
            content_page["macroRenderedOutput"] = {}
            for member in ("body", "metadata"):
                if member in page:
                    content_page[member] = page[member]
            content_page["extensions"] = {}
            if under:
                inner: dict[str, list[list[str]]] = {}
                for segments in under:
                    if segments and segments[0] in _RESTRICTION_OPERATIONS:
                        inner.setdefault(segments[0], []).append(segments[1:])
                content_page["restrictions"] = {
                    **_restriction_operations(conn, request, content_id, ids, inner, nested=True),
                    "_links": {"self": path},
                }
            content_page["_expandable"] = page["_expandable"]
            content_page["_links"] = page["_links"]
            op["content"] = content_page
            op["_expandable"].pop("content")
            if not op["_expandable"]:
                del op["_expandable"]
            op = {"content": op.pop("content"), **op}
        op["_links"] = {"self": f"{path}/{name}"}
        return op

    answer = {
        name: _op(name, None if named is None else named[name], nested=nested)
        for name in _RESTRICTION_OPERATIONS
        if named is None or name in named
    }
    if unnamed := [name for name in _RESTRICTION_OPERATIONS if name not in answer]:
        answer["_expandable"] = dict.fromkeys(unnamed, "")
    return answer


def _restriction_expansions(request: Request) -> dict[str, list[list[str]]] | None:
    """What `expand` names under each operation of `restriction/byOperation`: for each operation
    it names, the dotted segments after the operation's name, one list per item; None when no
    `expand` value holds an item, which real answers as it answers no `expand`.

    Measured on Confluence Cloud, 2026-10-17: real joins repeated `expand` parameters, splits each
    value at `,` and each item at `.`, skips empty items (`read,`, `,read`, `read,,update`), and
    compares each segment as sent. `READ`, ` read`, `read ` and `.read` name no operation;
    `read.restrictions.USER`, `read..restrictions` and `read.Restrictions.user` name no list; a
    segment past the list (`read.restrictions.user.bogus`) is ignored. `expand=` answers as no
    `expand` does, and `expand=%20` names nothing."""
    items = [i for value in request.query_params.getlist("expand") for i in value.split(",") if i]
    if not items:
        return None
    return _restriction_items(items)


def _refuse_expand_beyond_eight_subexpansions(expand: str) -> None:
    """Refuse an `expand` term of ten or more dotted names, as real's content read and content
    listing do (measured on Confluence Cloud on 2026-12-21): nine names (`a.b.c.d.e.f.g.h.i`,
    `space........`, nine segments with eight empty ones) were served on both reads, and ten or
    more, plain (`a.b.c.d.e.f.g.h.i.j.k.l`), nested
    (`children.page.space.homepage.children.page.space.homepage.children.page`) or repeated
    (`ancestors` ten and twelve times, where real answers this ahead of
    `Cannot recursively expand : ancestors`), were the 400
    `Expand query parameter cannot have more than 8 sub-expansions`
    (:func:`errors_atlassian.expand_subexpansion_limit`). The same ten names were served on
    `content/{id}/child/page`, `space/{key}`, the `space` listing and `search`, so only the
    content read and the content listing refuse them. An empty name counts: `space` and nine dots,
    and nine dots alone, were the 400 (2026-12-22).

    On the content read the 400 came behind a `version` it could not convert, and ahead of the 404
    for an id or a `version` naming nothing and of the refusals of a `status` (2026-12-22). Its
    place among the listing's refusals is in ``_CONTENT_TYPES``."""
    for term in expand.split(","):
        if len(term.split(".")) > 9:
            raise errors_atlassian.expand_subexpansion_limit()


def _expands_content_in_restrictions(items: list[str]) -> bool:
    """Whether one of ``items``, the `expand` items of a page, names `content` at any depth after
    the page's `restrictions`, or after the `restrictions` of a page nested under `version.content`,
    `history.lastUpdated.content` or `space.homepage`.

    Measured on Confluence Cloud, 2026-12-13 and 2026-12-15 (UTC): a content read answered a 400,
    `Cannot recursively expand : content` (:func:`errors_atlassian.cannot_recursively_expand`), to
    `restrictions.content`, `restrictions.read.content`, `restrictions.update.content`,
    `restrictions.bogus.content`, `restrictions.read.restrictions.content` and
    `restrictions.a.b.c.d.content`. `.space`, `.bogus` or a `.` after `restrictions.read.content`
    changed nothing, nor did another item beside it, and `restrictions.contents` and
    ` restrictions.read.content` were each a 200. `restriction/byOperation` answered the same to the
    first five after `read.content.`, and a 200 to `read.content.restrictions.read.CONTENT`. On both
    an id naming no page got its 404 instead.

    On 2026-12-15 (UTC) a `content` listing, `child/page`, a `children.page` expansion and a CQL
    search (`content.restrictions.read.content`) answered that 400 for a page they held, and a 200
    when they held none, so :func:`_confluence_page` asks this of each page it builds. The same day
    `restrictions.read.content` after `version.content`, `history.lastUpdated.content` and
    `space.homepage` answered that 400 in all five answers on two pages with a parent, and on a page
    with no parent too. A content read here serves neither of the first two members, and serves
    `space.homepage` only where the caller can see a page of the space, so the items are refused
    by name."""
    prefixes: list[tuple[str, ...]] = [
        ("version", "content"),
        ("history", "lastUpdated", "content"),
        ("space", "homepage"),
    ]
    for item in items:
        parts = item.split(".")
        if parts[0] == "restrictions" and "content" in parts[1:]:
            return True
        for prefix in prefixes:
            n = len(prefix)
            if tuple(parts[:n]) == prefix and len(parts) > n + 1 and parts[n] == "restrictions":
                if "content" in parts[n + 1 :]:
                    return True
    return False


def _expands_ancestors_twice_in_nested_page(items: list[str]) -> bool:
    """Whether one of ``items``, the `expand` items of a page, names `ancestors` again after the
    `ancestors` of a page nested under `version.content`, `history.lastUpdated.content` or
    `space.homepage`.

    Measured on Confluence Cloud, 2026-12-16 (UTC): with `X` each of those three members, a content
    read, a `content` listing, `child/page`, a CQL search (behind `content.`) and
    `restriction/byOperation` (behind `read.content.`) all answered a 400,
    `Cannot recursively expand : ancestors` (:func:`errors_atlassian.cannot_recursively_expand`), to
    `X.ancestors.ancestors`, `X.ancestors.version.ancestors` and `X.ancestors.ancestors.version` on
    two pages with a parent, and a 200 to `X.ancestors` and `X.ancestors.version`. A content read
    answered the 400 to `space.homepage.ancestors.ancestors` and
    `version.content.ancestors.ancestors` on two pages with no parent too. A content read here
    serves none of those three members, so the items are refused by name."""
    prefixes: list[tuple[str, ...]] = [
        ("version", "content"),
        ("history", "lastUpdated", "content"),
        ("space", "homepage"),
    ]
    for item in items:
        parts = item.split(".")
        for prefix in prefixes:
            n = len(prefix)
            if tuple(parts[:n]) == prefix and parts[n : n + 1] == ["ancestors"]:
                if "ancestors" in parts[n + 1 :]:
                    return True
    return False


def _restriction_items(items: list[str]) -> dict[str, list[list[str]]]:
    """For each operation the `expand` items name, the dotted segments after its name, one list
    per item (see :func:`_restriction_expansions`)."""
    named: dict[str, list[list[str]]] = {}
    for item in items:
        operation, *rest = item.split(".")
        if operation in _RESTRICTION_OPERATIONS:
            named.setdefault(operation, []).append(rest)
    return named


def _conf_user(email: str, site: str) -> dict:
    """The user object every Confluence read carries.

    One helper for all of them because real sends ONE object: the space roster's subject, a page's
    `version.by` and `history.createdBy`, and a comment's own two are the same thirteen keys in the
    same order, measured on Confluence Cloud, 2026-09-17, on `space/{key}?expand=permissions`,
    `content?expand=version` and `content/{id}/child/comment?expand=version,history`.

    Four of the thirteen are constants on the site measured and a corpus states nothing that could
    vary them: `isExternalCollaborator`, `isGuest`, `accountStatus` and `_expandable`. `locale` is
    real's ACCOUNT language setting (`"ko"` there, and it is what the error messages follow), which
    is a property of the reader rather than of the corpus, so it is one value here.

    ``site`` is the caller's own base (:func:`_site`) because `_links.self` is an address a client
    follows — the shape `github._gh_user` takes `_api_base(request)` for.
    """
    aid = synth.atlassian_account_id(email or "unknown")
    name = (email or "unknown").split("@")[0]
    return {
        "type": "known",
        "accountId": aid,
        "accountType": "atlassian",
        "email": email,
        "publicName": name,
        "profilePicture": {
            "path": f"/wiki/aa-avatar/{aid}",
            "width": 48,
            "height": 48,
            "isDefault": False,
        },
        "displayName": name.replace(".", " ").title(),
        "isExternalCollaborator": False,
        "isGuest": False,
        "locale": "en",
        "accountStatus": "active",
        "_expandable": {"operations": "", "personalSpace": ""},
        "_links": {"self": f"{site}/wiki/rest/api/user?accountId={aid}"},
    }


def _confluence_ts(updated_ts, created_ts, cid) -> int:
    """A page's last-modified second: its own, else its creation second, else one seeded from its
    id. One helper for the two places that need it, because the CQL result and the page body must
    date the same page the same way — and because reaching for a jira column here (`key`) raised
    IndexError on the search route while the page route was fine.

    `is not None` at each step: 1970-01-01T00:00:00Z stores as 0, and a page that HAS a second
    must serve it rather than a seeded one."""
    if updated_ts is not None:
        return updated_ts
    if created_ts is not None:
        return created_ts
    return synth.epoch(str(cid))


def _confluence_webresource(terms: list[str]) -> dict:
    """The `webresource` member a body representation serves when an `expand` term names it.

    The member alone is `superbatch` with its three names still under `_expandable`, then an
    `_expandable` of `uris`, `keys`, `contexts` and `tags`. A name under it is expanded inside
    it, measured on Confluence Cloud on 2026-11-17: `uris`, `tags`, `keys` and `contexts` stand
    before `superbatch` in the order `keys`, `contexts`, `uris`, `tags`, and leave `_expandable`;
    all four named leave no `_expandable`. `uris` and `tags` start as `_expandable` objects;
    `keys` and `contexts` are `[]`. Under `superbatch`, `uris` and `tags` are those same objects
    and `metatags` is the `ajs-context-path` tag; all three named stand as `uris`, `tags`,
    `metatags` with no `_expandable`. Directly under `webresource`, only `uris.all` expands
    (to `[]`); `uris.css` and `uris.js` expand nothing. Each name under `tags` is `""`, in the
    order `all`, `data`, `css`, `js`. Under `superbatch`, `uris.all`, `uris.css` and `uris.js`
    are `[]` and each `tags.*` is `""`, as `uris.all` and `tags.*` are outside it, where real
    served the site's asset URLs and script tags; `keys` is `[]` on every representation, as on
    `storage`, where real listed web-resource keys on `view`. An unknown name (`x`, `metatags`,
    `Uris`, `superbatch` or `superbatch.x`) leaves the member as the member alone is, and so
    does an empty one (`webresource..uris`, `superbatch..uris`, 2026-11-23); a name under an
    expanded member (`uris.x`, `uris..all`, `superbatch.metatags.x`) still expands that member.
    """
    wr_names = ("uris", "keys", "contexts", "tags")
    sb_names = ("uris", "metatags", "tags")
    wr_requested: dict[str, set[str]] = {}
    sb_requested: dict[str, set[str]] = {}
    for term in terms:
        head, *rest = term.split(".")
        if head in wr_names:
            wr_requested.setdefault(head, set()).update(rest[:1])
        elif head == "superbatch" and rest and rest[0] in sb_names:
            sb_requested.setdefault(rest[0], set()).update(rest[1:2])

    def uris_value(children: set[str], *, under_superbatch: bool) -> dict:
        expandable = ("all", "css", "js")
        served_names = expandable if under_superbatch else ("all",)
        served = [name for name in served_names if name in children]
        if not served:
            return {"_expandable": dict.fromkeys(expandable, "")}
        out = {name: [] for name in served}
        leftover = [name for name in expandable if name not in served]
        if leftover:
            out["_expandable"] = dict.fromkeys(leftover, "")
        return out

    def tags_value(children: set[str]) -> dict:
        # Served names stand in the measured order all, data, css, js. The unexpanded
        # `_expandable` object, measured 2026-11-17, lists all, css, data, js.
        served_order = ("all", "data", "css", "js")
        expandable_order = ("all", "css", "data", "js")
        served = [name for name in served_order if name in children]
        if not served:
            return {"_expandable": dict.fromkeys(expandable_order, "")}
        out = {name: "" for name in served}
        leftover = [name for name in expandable_order if name not in served]
        if leftover:
            out["_expandable"] = dict.fromkeys(leftover, "")
        return out

    out: dict = {}
    builders = {
        "keys": lambda _c: [],
        "contexts": lambda _c: [],
        "uris": lambda c: uris_value(c, under_superbatch=False),
        "tags": tags_value,
    }
    for name in ("keys", "contexts", "uris", "tags"):
        if name in wr_requested:
            out[name] = builders[name](wr_requested[name])

    superbatch: dict = {}
    for name in ("uris", "tags", "metatags"):
        if name not in sb_requested:
            continue
        if name == "uris":
            superbatch[name] = uris_value(sb_requested[name], under_superbatch=True)
        elif name == "tags":
            superbatch[name] = tags_value(sb_requested[name])
        else:
            superbatch[name] = "<meta name='ajs-context-path' content='/wiki'>"
    leftover = [name for name in sb_names if name not in sb_requested]
    if leftover:
        superbatch["_expandable"] = dict.fromkeys(leftover, "")
    out["superbatch"] = superbatch

    leftover = [name for name in wr_names if name not in wr_requested]
    if leftover:
        out["_expandable"] = dict.fromkeys(leftover, "")
    return out


def _confluence_media_token(request: Request, cid) -> dict:
    """The `mediaToken` member a body representation serves when an `expand` term names it.

    Measured on Confluence Cloud on 2026-11-13, on a page with no attachments: seven members in
    this order — `contentId` the page id as a string, `token`, `fileIds`, `collectionIds` the
    one `contentId-<id>`, `expiryDateTime`, `clientId` and `descriptors`. `token` was a JWT of
    three segments whose header is `{"alg": "HS256"}`. `expiryDateTime` was 48 minutes after the
    request, with milliseconds and a `Z`. `fileIds` and `descriptors` were empty on a page with
    no attachments, which every page here is: a corpus record states none
    (`confluence_attachments`).

    Measured 2026-11-17 on two pages read with an API token over Basic, the token's payload held,
    in this order, `iss` the `clientId`, `access` granting `read` on the `collectionIds` one,
    `exp` and `nbf` the expiry and the request in whole seconds, `aaId` the caller's account id,
    `https://id.atlassian.com/appAccredited` false, `authType` `api-token` and
    `https://atlassian.com/authProfile` `identity.classicApiToken`. The signature does not follow
    from a corpus, so it is a digest of the two segments and the content id: the shape is
    real's, the value is this server's own.
    """
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(minutes=48)
    client = synth.confluence_media_client_id(get_settings().org_name)
    caller = auth.atlassian_caller(request)

    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def segment(claims: dict) -> str:
        return b64(json.dumps(claims, separators=(",", ":")).encode())

    head = segment({"alg": "HS256"})
    payload = segment(
        {
            "iss": client,
            "access": {f"urn:filestore:collection:contentId-{cid}": ["read"]},
            "exp": int(expiry.timestamp()),
            "nbf": int(now.timestamp()),
            "aaId": synth.atlassian_account_id(caller.email or "unknown"),
            "https://id.atlassian.com/appAccredited": False,
            "authType": "api-token",
            "https://atlassian.com/authProfile": "identity.classicApiToken",
        }
    )
    signature = b64(hashlib.sha256(f"confluence-media:{cid}:{head}.{payload}".encode()).digest())
    expiry_text = expiry.strftime("%Y-%m-%dT%H:%M:%S.") + f"{expiry.microsecond // 1000:03d}Z"
    return {
        "contentId": str(cid),
        "token": f"{head}.{payload}.{signature}",
        "fileIds": [],
        "collectionIds": [f"contentId-{cid}"],
        "expiryDateTime": expiry_text,
        "clientId": client,
        "descriptors": [],
    }


def _confluence_content_aris(content_id, kind: str) -> dict:
    """The `ari` and `base64EncodedAri` real serves between the `type` and `status` of a page or a
    comment, under the cloud id a space read's `ari` carries: a page's `ari` names `page/<id>` and
    its `base64EncodedAri` encodes `content/<id>`, and both of a comment's name `comment/<id>`. The
    values were measured on Confluence Cloud on 2026-10-23 and the position on 2026-11-17,
    2026-11-18 and 2026-11-19."""
    prefix = f"ari:cloud:confluence:{synth.atlassian_cloud_id(get_settings().org_name)}:"
    encoded_kind = "content" if kind == "page" else kind
    encoded = base64.b64encode(f"{prefix}{encoded_kind}/{content_id}".encode()).decode("ascii")
    return {"ari": f"{prefix}{kind}/{content_id}", "base64EncodedAri": encoded}


def _confluence_version(row) -> int:
    """A page's current version number: BYO override, else 2 if the page was updated after
    creation, else 1."""
    created = row["created_ts"] if row["created_ts"] is not None else synth.epoch(str(row["id"]))
    return row["version_number"] or (2 if row["updated_ts"] and row["updated_ts"] != created else 1)


def _content_statuses(request: Request) -> list[str]:
    """`content`'s and `content/{id}`'s `status` as the set real reads it into, in the order real
    names it.

    A lone value is split at its commas and each member trimmed as Java's `String.trim` trims; the
    values of a repeated `status` are taken whole and untrimmed. `any` stands for `current` and
    `draft`, and the set iterates as a `java.util.HashSet` does (:func:`gdocs._java_hash_order`).
    Measured on Confluence Cloud on 2026-12-05: a space or a tab before `current` served the page
    and a no-break space did not. Real named `trashed,draft` as `[draft, trashed]`, `trashed,xyz`
    as `[xyz, trashed]`, `zz,aa` as `[zz, aa]`, `bogus,bogus` as `[bogus]`, a `status` of
    `bogus,current` beside one of `trashed` as `[bogus,current, trashed]`, and ` current` beside
    `bogus` as `[bogus,  current]`. Beside a `version` it refused `any,xyz` as `draft` and
    `any,bogus` as `bogus`. An empty member, as in `,`, `current,`, a lone space or `current`
    beside an empty `status`, was a 500, and is left out here."""
    values = request.query_params.getlist("status")
    if len(values) == 1:
        values = [v.strip(_JAVA_TRIMMED) for v in values[0].split(",")] if values[0] else []
    members: list[str] = []
    for value in values:
        members += ["current", "draft"] if value == "any" else [value] if value else []
    return gdocs._java_hash_order(dict.fromkeys(members))


#: The child types a page's `childTypes` serves, in the order real serves them (Confluence Cloud,
#: 2026-12-13), which puts `embed` before `page` where `children` lists `page` first.
_CHILD_TYPES = (
    "database",
    "folder",
    "attachment",
    "slide",
    "comment",
    "embed",
    "page",
    "whiteboard",
)


_VERSION_BY_FIRST = ("by", "when", "friendlyWhen", "message", "number")


def _confluence_version_by_first(version: dict) -> dict:
    """``version`` with `by`, `when`, `friendlyWhen`, `message` and `number` first, the order
    Confluence Cloud serves on `restriction/byOperation`'s `content.version` (2026-12-13) and on
    `history.lastUpdated` (2026-12-15)."""
    return {
        **{k: version[k] for k in _VERSION_BY_FIRST},
        **{k: v for k, v in version.items() if k not in _VERSION_BY_FIRST},
    }


def _confluence_title_segment(title: str) -> str:
    """A Confluence URL's title segment: each run of characters other than ASCII letters, digits,
    `-`, `_` and `.` as one space, the ends dropped, each space left written `+` (measured on
    Confluence Cloud on 2026-12-15 and 2026-12-16)."""
    return "+".join(re.sub(r"[^A-Za-z0-9_.-]+", " ", title).split())


def _confluence_tinyui(cid: int) -> str:
    """A Confluence content's `tinyui`: `/x/` and the id as eight little-endian bytes in base64,
    with `+` written `_`, `/` written `-`, and trailing `A` and `=` dropped (measured on
    Confluence Cloud on 2026-12-15 on 2,742 pages of four public sites: `3216806` is `/x/phUx`)."""
    encoded = base64.b64encode(int(cid).to_bytes(8, "little", signed=False)).decode("ascii")
    return "/x/" + encoded.replace("+", "_").replace("/", "-").rstrip("A=")


def _confluence_webui(request: Request, conn, row, key: str, ctype: str, created: int) -> str:
    """A Confluence content's `webui`.

    Measured on Confluence Cloud on 2026-12-15 and 2026-12-16 on public sites: a space's home page
    is `/spaces/{key}/overview`, another page is `/spaces/{key}/pages/{id}/{segment}` (with no
    slash when the title leaves no segment), and a blog post is
    `/spaces/{key}/blog/{YYYY/MM/DD}/{id}` with the same optional segment. The blog post date was
    the UTC date of `history.createdDate` on 28 of 30 public blog posts and the day before it on
    two; a corpus gives no time zone, so this server takes the UTC date."""
    cid = row["id"]
    segment = _confluence_title_segment(row["title"])
    suffix = f"/{segment}" if segment else ""
    if ctype == "blogpost":
        day = synth.utc_datetime(created).strftime("%Y/%m/%d")
        return f"/spaces/{key}/blog/{day}/{cid}{suffix}"
    if ctype == "page":
        home = _space_homepage_row(request, conn, row["space"])
        if home is not None and home["id"] == cid:
            return f"/spaces/{key}/overview"
    return f"/spaces/{key}/{ctype}s/{cid}{suffix}"


def _confluence_expand_tail(expand: str, member: str) -> str:
    """What the terms of ``expand`` name after `<member>.`, as an `expand` of the member's own."""
    parts = (term.partition(".") for term in expand.split(","))
    return ",".join(dict.fromkeys(tail for head, _, tail in parts if head == member))


#: The representations real names under `body._expandable`, in real's order, measured on
#: Confluence Cloud on 2026-11-03: the four `_confluence_body_writers` renders plus six this server
#: does not render, which a `body.editor` expansion leaves unexpanded.
_CONFLUENCE_BODY_REPRESENTATIONS = (
    "editor",
    "atlas_doc_format",
    "view",
    "export_view",
    "styled_view",
    "markdown",
    "dynamic",
    "storage",
    "editor2",
    "anonymous_export_view",
)


def _confluence_body_writers(text: str) -> dict:
    """The representations this server renders for a `body` expansion, in the order they are
    served."""
    return {
        "storage": lambda: _storage(text),
        "view": lambda: _view(text),
        "export_view": lambda: _export_view(text),
        "atlas_doc_format": lambda: json.dumps(_adf(text)),
    }


def _confluence_expandable(cid, container: str, key: str, served: int) -> dict:
    """The fifteen names a content row lists under `_expandable`, with their values, in the order
    real gives them when ``served`` of them are expanded; the caller takes those off.
    :func:`_confluence_page` records the measurements, and :func:`_confluence_comment` a comment's
    row, whose ``container`` is its page."""
    links = {
        "container": container,
        "children": f"/rest/api/content/{cid}/child",
        "restrictions": f"/rest/api/content/{cid}/restriction/byOperation",
        "history": f"/rest/api/content/{cid}/history",
        "descendants": f"/rest/api/content/{cid}/descendant",
        "space": f"/rest/api/space/{key}",
    }
    few = (
        "childTypes",
        "container",
        "schedulePublishInfo",
        "metadata",
        "operations",
        "schedulePublishDate",
        "children",
        "restrictions",
        "history",
        "ancestors",
        "body",
        "version",
        "draftVersion",
        "descendants",
        "space",
    )
    many = (
        "container",
        "metadata",
        "restrictions",
        "history",
        "body",
        "version",
        "descendants",
        "space",
        "childTypes",
        "schedulePublishInfo",
        "operations",
        "schedulePublishDate",
        "children",
        "ancestors",
        "draftVersion",
    )
    order = few if len(few) - served <= 12 else many
    return {name: links.get(name, "") for name in order}


def _confluence_position(conn, request: Request, row) -> int:
    """Cloud returned increasing positions among siblings on 2026-10-31. A corpus has only
    creation times, so number visible siblings from zero, breaking ties by served id."""
    positions = getattr(request.state, "confluence_positions", None)
    if positions is None:
        positions = request.state.confluence_positions = {}
    if row["id"] not in positions:
        ids = auth.visible_ids(request, auth.atlassian_caller(request))
        siblings = store.confluence_sibling_ids(conn, row["space"], row["parent_id"], ids)
        positions.update({cid: index for index, cid in enumerate(siblings)})
    return positions[row["id"]]


def _confluence_page(
    conn, request: Request, row, expand: str, search: bool = False, single: bool = False
) -> dict:
    created = row["created_ts"] if row["created_ts"] is not None else synth.epoch(str(row["id"]))
    updated = row["updated_ts"] if row["updated_ts"] is not None else created
    cid = row["id"]
    key = synth.confluence_space_key(row["space"])
    author = row["author_email"]
    ctype = row["subtype"] or "page"  # page | blogpost
    vnum = _confluence_version(row)
    # On Confluence Cloud on 2026-12-15, `editui` and `edituiv2` were both the content's `edit-v2`
    # path, under `pages` on seven pages and under `blog` on a blog post read by `content/{id}`,
    # and a `content?type=blogpost` listing gave 30 blog posts on public sites the same forms.
    webui = _confluence_webui(request, conn, row, key, ctype, created)
    editui = f"/spaces/{key}/{'blog' if ctype == 'blogpost' else f'{ctype}s'}/edit-v2/{cid}"
    # The properties `expand` names, read up to the first dot: the part before it is the
    # property, and what follows names something inside that property — so `body.storage`
    # expands `body`'s storage representation and `history.lastUpdated` expands `history`.
    # Measured on Confluence Cloud on 2026-11-03; a padded term (` space`, `space `) names
    # nothing, as real expands nothing for it, so terms are deliberately not stripped.
    wanted: dict[str, set[str]] = {}
    for term in (expand or "").split(","):
        head, _, sub = term.partition(".")
        if head:
            wanted.setdefault(head, set()).update([sub.partition(".")[0]] if sub else [])
    # What each item names past `ancestors.`, read below as an `expand` item of the ancestor's own.
    past_ancestors = [
        term.removeprefix("ancestors.")
        for term in (expand or "").split(",")
        if term.startswith("ancestors.")
    ]
    if any("ancestors" in item.split(".") for item in past_ancestors):
        raise errors_atlassian.cannot_recursively_expand("ancestors")
    if _expands_ancestors_twice_in_nested_page((expand or "").split(",")):
        raise errors_atlassian.cannot_recursively_expand("ancestors")
    if _expands_content_in_restrictions((expand or "").split(",")):
        raise errors_atlassian.cannot_recursively_expand()
    # The three members a content read serves beside the nine below, as `expand` names them.
    extra = {
        "operations": not search and ctype == "page" and "operations" in wanted,
        "childTypes": not search and ctype == "page" and "childTypes" in wanted,
        "restrictions": not search and "restrictions" in wanted,
    }
    storage_named = any(
        term.startswith("body.storage.") and term.split(".")[2]
        for term in (expand or "").split(",")
    )
    # The members of a body representation an `expand` term names, by representation: the
    # third segment of `body.<representation>.<name>`, where the name is one of the three a
    # representation carries beside `value` and `representation`. A name under `embeddedContent`
    # or `mediaToken` names the member, as real answers it with what the member alone draws
    # (2026-11-17: `x` under each, `token` under `mediaToken`). A name under `webresource` is
    # expanded inside it, by `_confluence_webresource`. The tuple is the order real names the
    # unserved ones under `_expandable`.
    body_member_names = ("webresource", "embeddedContent", "mediaToken")
    body_members: dict[str, set[str]] = {}
    webresource_terms: dict[str, list[str]] = {}
    for term in (expand or "").split(","):
        parts = term.split(".")
        if len(parts) >= 3 and parts[0] == "body" and parts[2] in body_member_names:
            body_members.setdefault(parts[1], set()).add(parts[2])
            if parts[2] == "webresource":
                webresource_terms.setdefault(parts[1], []).append(".".join(parts[3:]))

    # The space `space` and `container` each serve is a row of the space listing, for an `expand`
    # of what the terms name after `space.` or `container.`: on Confluence Cloud on 2026-12-15, on a
    # page of one global and one personal space, `content/{id}?expand=space`, a `content` listing
    # row, `expand=container` and a search row under `content.space` each served that row's nine
    # members, `space.homepage`, `space.description.plain` and `container.icon` added `homepage`,
    # `description` and `icon` and left twelve names under `_expandable`, and `space.bogus` was
    # answered as `space`.
    def space_obj(member: str) -> dict:
        tails = _confluence_expand_tail(expand or "", member)
        return _space(request, conn, row["space"], tails, listed=True)

    page = {
        "id": str(cid),
        "type": ctype,
        "status": "current",
        "title": row["title"],
    }
    # A search row's `content` carries `ari` and `base64EncodedAri` only when the search's
    # `expand` names something under `content.`, measured on Confluence Cloud on 2026-11-18.
    if ctype == "page" and (not search or wanted):
        page.update(_confluence_content_aris(cid, "page"))
        page["status"] = page.pop("status")
        page["title"] = page.pop("title")
    if "space" in wanted:
        page["space"] = space_obj("space")
    # A page's `container` is its space, equal to what `space` serves, and its `children` names
    # eight child types under `_expandable`, each with the link of its child listing, measured on
    # Confluence Cloud on 2026-11-18.
    if "container" in wanted:
        page["container"] = space_obj("container")
    child_types = (
        "database",
        "folder",
        "attachment",
        "slide",
        "comment",
        "page",
        "embed",
        "whiteboard",
    )
    # `descendants` names the same eight under `_expandable`, each with the link of its `descendant`
    # listing, measured on Confluence Cloud on 2026-12-03. `children.page` and `descendants.page`
    # add a `page` in place of that name: a listing of `limit` 25 whatever `limit` the read sent,
    # its `size` the pages it holds and 0 under a page with no children, each result the row
    # `child/page` serves for an `expand` of what the term names after `page.`
    # (`children.page.history` expands each row's `history`), measured on 2026-11-28 and 2026-12-03.
    # Under a page whose children have none, the descendants are the pages `child/page` lists.
    # Confluence's REST reference has `descendant` return "child pages at all levels, rather than
    # just the direct child pages"; this server lists the deeper ones after them, a level at a time,
    # an order not measured, as no page on the site measured sits two levels below another.
    # `children.attachment`, `children.comment`, `descendants.attachment` and `descendants.comment`
    # each add a listing of that type in place of its name, of `limit` 25, its `_links.self` the
    # member's `child/<type>` or `descendant/<type>` listing. The comment listing holds the page's
    # own comments under `descendants` too, each the row `child/comment` serves for an `expand` of
    # what the term names after `comment.`, and the attachment listing is empty, as
    # `child/attachment` serves, a corpus record stating no attachment. On Confluence Cloud on
    # 2026-12-06, `children` served `attachment`, `comment` and `page` in that order and
    # `descendants` `comment` before `page`, whichever term came first, and a page with no comment
    # of its own and a child with one listed no comment in either member, as `descendant/comment`
    # did, while the child listed its comment in both.
    expanded_child_types: dict[str, set[str]] = {}
    pages_named: dict[str, list[str]] = {}
    for term in (expand or "").split(","):
        name, _, rest = term.partition(".")
        sub, _, row_term = rest.partition(".")
        if name in ("children", "descendants") and sub in ("page", "attachment", "comment"):
            expanded_child_types.setdefault(name, set()).add(sub)
            if sub == "page":
                pages_named.setdefault(name, []).append(row_term)
    ids = auth.visible_ids(request, auth.atlassian_caller(request)) if pages_named else None

    def listing(results: list[dict], route: str) -> dict:
        return {
            "results": results,
            "start": 0,
            "limit": 25,
            "size": len(results),
            "_links": {"self": f"{_site(request)}/wiki/rest/api/content/{cid}/{route}"},
        }

    def member(route: str, kids: list | None, name: str) -> dict:
        named = expanded_child_types.get(name, set())
        out: dict = {}
        if "attachment" in named:
            out["attachment"] = listing([], f"{route}/attachment")
        if "comment" in named:
            comments = store.doc_comments(conn, "confluence", cid)[:25]
            row_expand = _confluence_expand_tail(
                _confluence_expand_tail(expand or "", name), "comment"
            )
            out["comment"] = listing(
                [_confluence_comment(conn, request, row, c, row_expand) for c in comments],
                f"{route}/comment",
            )
        if "page" in named and kids is not None:
            row_expand = ",".join(term for term in pages_named.get(name, ()) if term)
            out["page"] = listing(
                [_confluence_page(conn, request, k, row_expand) for k in kids[:25]],
                f"{route}/page",
            )
        types = [t for t in child_types if t not in named]
        out["_expandable"] = {t: f"/rest/api/content/{cid}/{route}/{t}" for t in types}
        out["_links"] = {"self": f"{_site(request)}/wiki/rest/api/content/{cid}/{route}"}
        return out

    if "children" in wanted:
        kids = None
        if "page" in expanded_child_types.get("children", ()):
            kids = store.children(conn, "confluence", cid, visible_ids=ids, limit=25)
        page["children"] = member("child", kids, "children")
    if "descendants" in wanted:
        found = None
        if "page" in expanded_child_types.get("descendants", ()):
            found, seen, level = [], {str(cid)}, [cid]
            while level and len(found) < 25:
                below = []
                for parent in level:
                    for kid in store.children(conn, "confluence", parent, visible_ids=ids):
                        if str(kid["id"]) not in seen:
                            seen.add(str(kid["id"]))
                            below.append(kid)
                found.extend(below)
                level = [kid["id"] for kid in below]
        page["descendants"] = member("descendant", found, "descendants")
    site = _site(request)
    self_url = f"{site}/wiki/rest/api/content/{cid}"
    tinyui = _confluence_tinyui(cid)
    # The read of one content carries eight `_links` in this order, measured on a Confluence Cloud
    # site's `/wiki/rest/api/content/{id}` on 2026-12-07 over seven pages, each of which gave
    # `edituiv2`, `context`, `self`, `collection` and `base` in the form served here. A search
    # row's `content._links` is `webui`, `self` and `tinyui` when its `expand` names nothing under
    # `content.`, and a listing row, a child row, a `children.page` row and a search row whose
    # `expand` names anything under `content.` carry `self`, `tinyui`, `editui`, `webui` and
    # `edituiv2` in that order (2026-12-07, nine pages; 2026-12-08, three under each of
    # `content.unknown`, `content.body.storage` and `content.version`).
    if single:
        links = {
            "editui": editui,
            "webui": webui,
            "edituiv2": editui,
            "context": "/wiki",
            "self": self_url,
            "tinyui": tinyui,
            "collection": "/rest/api/content",
            "base": f"{site}/wiki",
        }
    elif search and not wanted:
        links = {"webui": webui, "self": self_url, "tinyui": tinyui}
    else:
        links = {
            "self": self_url,
            "tinyui": tinyui,
            "editui": editui,
            "webui": webui,
            "edituiv2": editui,
        }
    page["_links"] = links

    body_writers = _confluence_body_writers(row["content"])
    body_named = [name for name in body_writers if name in wanted.get("body", ())]
    # The names real lists under `_expandable`, with their values, measured on Confluence Cloud on
    # 2026-11-03: a search row's eleven, and a content read's fifteen less those an `expand`
    # serves. Real orders a content read's by how many are left: twelve or fewer in `few`'s order,
    # as on the bare read and after `expand=body,metadata,ancestors`, and thirteen or more in
    # `many`'s, as on a listing row and after `expand=body,metadata` (2026-11-03 and 2026-11-09);
    # `_confluence_expandable` holds the two. A search row whose `expand` names anything under
    # `content.`, served or not (`content.unknown`, `content.space `), lists a content read's names
    # in place of the eleven, measured on 2026-11-18.
    if search and not wanted:
        expandable = {
            "container": "",
            "metadata": "",
            "extensions": "",
            "operations": "",
            "children": "",
            "history": f"/rest/api/content/{cid}/history",
            "ancestors": "",
            "body": "",
            "version": "",
            "descendants": "",
            "space": f"/rest/api/space/{key}",
        }
        # A search row's content carries these three, each empty, right after `title`, measured
        # on Confluence Cloud on page, blog post, comment and attachment rows on 2026-11-12.
        page.update(childTypes={}, macroRenderedOutput={}, restrictions={})
    else:
        # The twelve an `expand` serves, each of which leaves `_expandable` below.
        served = wanted.keys() & {
            "space",
            "container",
            "children",
            "descendants",
            "history",
            "version",
            "body",
            "metadata",
            "ancestors",
        }
        served |= {name for name in ("operations", "childTypes", "restrictions") if extra[name]}
        expandable = _confluence_expandable(cid, f"/rest/api/space/{key}", key, len(served))
    # `space`, `container`, `children` and `descendants` were served above, before this dict
    # existed, so they leave `_expandable` here.
    for name in ("space", "container", "children", "descendants"):
        if name in page:
            expandable.pop(name)

    # A property that is served leaves `_expandable`: on the bare read real's `_expandable` lists
    # `body` and none of the three that read expanded, measured on 2026-10-23.
    #
    # Beside `number`, `when`, `by`, `minorEdit` and `message`, real's `version` carries
    # `friendlyWhen`, the date of `when` as `Mon DD, YYYY`, `contentTypeModified` as `false`, an
    # `_expandable` of `collaborators` as `""` and `content` as `/rest/api/content/{id}`, and a
    # `_links.self` of `{site}/wiki/rest/api/content/{id}/version/{number}`. Measured on Confluence
    # Cloud on the content read on 2026-10-31, 2026-11-28 and 2026-12-07, on a listing's rows on
    # 2026-10-31, and on a search's rows (`expand=content.version`) on 2026-12-08, over 9 pages.
    # Each page's `when` fell on 2026-09-03 or 2026-09-15 between 05:42 and 06:12 UTC, so the form
    # `friendlyWhen` takes for a `when` closer to the reading than six weeks, and the timezone
    # whose date it gives, were not settled. `confRev`, `ncsStepVersion` and `ncsStepVersionSource`
    # are not served.
    def version_obj() -> dict:
        return {
            "number": vnum,
            "when": synth.rfc3339_millis(updated),
            "friendlyWhen": synth.utc_datetime(updated).strftime("%b %d, %Y"),
            "by": _conf_user(author, site),
            "minorEdit": bool(row["minor_edit"]),
            "message": row["version_message"] or "",
            "contentTypeModified": False,
            "_expandable": {"collaborators": "", "content": f"/rest/api/content/{cid}"},
            "_links": {"self": f"{site}/wiki/rest/api/content/{cid}/version/{vnum}"},
        }

    if "history" in wanted:
        expandable.pop("history")
        # A `history` serves `lastUpdated` first and only to an `expand` that names it
        # (`history.lastUpdated`), then `latest`, `createdBy`, `ownedBy` when named, `createdDate`,
        # `contributors` when named, an `_expandable` naming the six members below, each empty,
        # less each one `expand` names under `history.`, and a `_links.self` to the history.
        # Measured on Confluence Cloud on 2026-12-07 on the content read, a listing row, a child
        # listing's row, a `children.page` row and a search row's `content`, each at version 1; a
        # name real does not know (`history.bogus`) takes none away. Measured on 2026-12-15 on
        # eight pages at version 1: `lastUpdated` carries `version_obj`'s members in
        # `_confluence_version_by_first`'s order (with `confRev` on real, omitted here because no
        # rule for its suffix is known), `ownedBy` equals `createdBy` (a corpus names no owner),
        # and `contributors` is `{"_expandable": {"publishers": ""}}`, or under
        # `history.contributors.publishers` the author's account id in `userAccountIds` with
        # `_expandable: {"users": ""}`.
        created_by = _conf_user(author, site)
        history = {}
        if "lastUpdated" in wanted["history"]:
            history["lastUpdated"] = _confluence_version_by_first(version_obj())
        history["latest"] = True
        history["createdBy"] = created_by
        if "ownedBy" in wanted["history"]:
            history["ownedBy"] = _conf_user(author, site)
        history["createdDate"] = synth.rfc3339_millis(created)
        if "contributors" in wanted["history"]:
            publishers_named = any(
                len(parts := term.split(".")) >= 3
                and parts[0] == "history"
                and parts[1] == "contributors"
                and parts[2] == "publishers"
                for term in (expand or "").split(",")
            )
            if publishers_named:
                history["contributors"] = {
                    "publishers": {
                        "userAccountIds": [created_by["accountId"]],
                        "_expandable": {"users": ""},
                    }
                }
            else:
                history["contributors"] = {"_expandable": {"publishers": ""}}
        history["_expandable"] = {
            name: ""
            for name in (
                "lastUpdated",
                "previousVersion",
                "lastOwnedBy",
                "contributors",
                "nextVersion",
                "ownedBy",
            )
            if name not in wanted["history"]
        }
        history["_links"] = {"self": f"{site}/wiki/rest/api/content/{cid}/history"}
        page["history"] = history
    if "version" in wanted:
        expandable.pop("version")
        page["version"] = version_obj()
    if "body" in wanted:
        expandable.pop("body")
        body = {}
        for name in body_named:
            # A representation real serves carries more than `value` and `representation`:
            # `storage` adds `embeddedContent: []` and an `_expandable` naming the content, and
            # the other three this server renders add an `_expandable` of four names (Confluence
            # Cloud: `storage` and `export_view` on 2026-11-03, `view` and `atlas_doc_format` on
            # 2026-11-04). A term naming anything inside `storage` gives it the four names instead
            # and no `embeddedContent`: `body.storage.value` on 2026-11-03, and
            # `body.storage.representation`, `body.storage.content`, `body.storage.x`,
            # `body.storage.Value` and `body.storage.value.x` on 2026-11-13, where `body.storage.`
            # drew the first form. A term naming one of the three members serves that member in
            # place of its `_expandable` name, on each of the four representations this server
            # renders (2026-11-13): the members stand in the order `mediaToken`, `value`,
            # `webresource`, `representation`, `embeddedContent`, `_expandable`, each where it
            # is served, and `_expandable` keeps the other two names at "" and `content` — all
            # three named together leave `content` alone, and `webresource` and `mediaToken`
            # draw no `embeddedContent`, on `storage` as well.
            members = body_members.get(name, set())
            rep = {}
            if "mediaToken" in members:
                rep["mediaToken"] = _confluence_media_token(request, cid)
            rep["value"] = body_writers[name]()
            if "webresource" in members:
                rep["webresource"] = _confluence_webresource(webresource_terms.get(name, []))
            rep["representation"] = name
            if "embeddedContent" in members:
                rep["embeddedContent"] = []
            if members:
                rep["_expandable"] = {
                    **{m: "" for m in body_member_names if m not in members},
                    "content": f"/rest/api/content/{cid}",
                }
            elif name == "storage" and not storage_named:
                rep["embeddedContent"] = []
                rep["_expandable"] = {"content": f"/rest/api/content/{cid}"}
            else:
                rep["_expandable"] = {
                    "webresource": "",
                    "embeddedContent": "",
                    "mediaToken": "",
                    "content": f"/rest/api/content/{cid}",
                }
            body[name] = rep
        unexpanded = [name for name in _CONFLUENCE_BODY_REPRESENTATIONS if name not in body_named]
        body["_expandable"] = dict.fromkeys(unexpanded, "")
        page["body"] = body
    # `metadata` holds an `_expandable` of eleven names, each "", and a term naming `labels` under
    # it serves `labels` before that `_expandable`, which then lists the other ten, measured on
    # Confluence Cloud on 2026-11-18. `labels` is the first page of the content's `label` listing,
    # whose `_links` carry a `next` before `self` even on a page with no label, measured on
    # `content/{id}` on 2026-11-18; that `next` is at `start=200` in nine search rows, each a page
    # with no label, on 2026-11-19.
    if "metadata" in wanted:
        metadata_expandable_names = (
            "lastEditedTime",
            "currentuser",
            "comments",
            "createdBySpaceBlueprint",
            "isActiveLiveEditSession",
            "sourceTemplateEntityId",
            "simple",
            "properties",
            "frontend",
            "labels",
            "likes",
        )
        if "labels" in wanted["metadata"]:
            labels = store.jcol(row, "labels")[:200]
            page["metadata"] = {
                "labels": {
                    "results": [
                        {
                            "prefix": "global",
                            "name": lbl,
                            "id": str(synth.confluence_id(lbl)),
                            "label": lbl,
                        }
                        for lbl in labels
                    ],
                    "start": 0,
                    "limit": 200,
                    "size": len(labels),
                    "_links": {
                        "next": f"/rest/api/content/{cid}/label?next=true&limit=200&start=200",
                        "self": f"{_site(request)}/wiki/rest/api/content/{cid}/label",
                    },
                },
                "_expandable": {name: "" for name in metadata_expandable_names if name != "labels"},
            }
        else:
            page["metadata"] = {"_expandable": dict.fromkeys(metadata_expandable_names, "")}
        expandable.pop("metadata")
    # Each ancestor carries these members in this order, `macroRenderedOutput` empty, the fifteen
    # `_expandable` names and values its own content read gives with none of them expanded, and an
    # `editui` equal to its `edituiv2`. Measured on Confluence Cloud on 2026-12-13 and 2026-12-15
    # (UTC), on ancestors that are a space's home page and on two that are not, in
    # `content/{id}?expand=ancestors`, and on a home page in `restriction/byOperation`
    # (`read.content.ancestors`), a `content` and a `child/page` row and a search row
    # (`content.ancestors`). Real's `extensions` held the page's `position`, served here on an
    # ancestor the caller can read, and `tinyui` and `webui` take the forms a content read has here.
    #
    # What an item names past `ancestors.` is expanded on each ancestor: the eleven names below in
    # these places, the member and the ancestor's `_expandable` equal to those of the ancestor's own
    # read with that item, `version.by` and `body.storage` as `version`; the three after them leave
    # `_expandable` and add nothing; and an item naming `ancestors` again at any depth
    # (`ancestors.ancestors`, `ancestors.version.ancestors`) is a 400, on a page with no ancestor
    # too. Measured on Confluence Cloud on 2026-12-15 and 2026-12-16 (UTC), on two pages whose one
    # ancestor was their space's home page. An ancestor the caller cannot read is served with none
    # of them.
    if "ancestors" in wanted:
        after_title = (
            "space",
            "history",
            "version",
            "operations",
            "children",
            "childTypes",
            "descendants",
            "container",
        )
        named = {item.partition(".")[0] for item in past_ancestors}
        unserved = named & {"schedulePublishInfo", "schedulePublishDate", "draftVersion"}
        readable = auth.visible_ids(request, auth.atlassian_caller(request))
        ancestors, pid = [], row["parent_id"]
        while pid:
            prow = store.get_document(conn, "confluence", pid)
            if prow is None:
                break
            pcid = prow["id"]
            ptype = prow["subtype"] or "page"
            pcreated = (
                prow["created_ts"] if prow["created_ts"] is not None else synth.epoch(str(pcid))
            )
            own: dict = {}
            shown = store.get_document(conn, "confluence", pid, visible_ids=readable) is not None
            if named and shown:
                own = _confluence_page(conn, request, prow, ",".join(past_ancestors))
                for name in unserved:
                    own["_expandable"].pop(name)

            def members(names, own=own):
                return {name: own[name] for name in names if name in named and name in own}

            ancestors.insert(
                0,
                {
                    "id": str(pcid),
                    "type": ptype,
                    **(_confluence_content_aris(pcid, "page") if ptype == "page" else {}),
                    "status": "current",
                    "title": prow["title"],
                    **members(after_title),
                    "macroRenderedOutput": {},
                    **members(("body", "metadata")),
                    "extensions": {"position": _confluence_position(conn, request, prow)}
                    if shown and ptype == "page"
                    else {},
                    **members(("restrictions",)),
                    "_expandable": own.get("_expandable")
                    or _confluence_expandable(pcid, f"/rest/api/space/{key}", key, 0),
                    "_links": {
                        "self": f"{site}/wiki/rest/api/content/{pcid}",
                        "tinyui": _confluence_tinyui(pcid),
                        "editui": f"/spaces/{key}/pages/edit-v2/{pcid}",
                        "webui": _confluence_webui(request, conn, prow, key, ptype, pcreated),
                        "edituiv2": f"/spaces/{key}/pages/edit-v2/{pcid}",
                    },
                },
            )
            pid = prow["parent_id"]
        page["ancestors"] = ancestors
        expandable.pop("ancestors")
    # `operations`, `childTypes` and `restrictions` each add their member and take its name off
    # `_expandable`, measured on a page's `content/{id}` on Confluence Cloud on 2026-11-28 and
    # 2026-12-13, and on a `content` listing's row and a `child/page` row on 2026-12-13. A page's
    # `operations` are these fifteen, in this order. Its `childTypes` serves each child type a term
    # names after `childTypes.` (`all` names the eight), in the order of `_CHILD_TYPES`, each with a
    # boolean `value` and the link of its child listing, and lists `all` and the types it does not
    # serve under its `_expandable`, so `childTypes` alone and `childTypes.bogus` serve the
    # `_expandable` alone. On a page with child pages and no comment `page` was true and the other
    # seven false, and on a page with one comment and no child page `comment` was true and the other
    # seven false; here `page` is whether the page has a child page the caller can see, `comment`
    # whether it has a comment, and the other six are false, as a corpus holds none of them. A blog
    # post's two were not measured, the site holding no blog post, so neither is served.
    # `restrictions` holds each operation a term names after `restrictions.`, as
    # :func:`_restriction_operations` builds it for the rest of the term, then an `_expandable` of
    # the operations not named and a `_links.self` to `restriction/byOperation`.
    if extra["operations"]:
        page["operations"] = [
            {"operation": operation, "targetType": target}
            for operation, target in (
                ("read", "page"),
                ("update", "page"),
                ("clear_permissions", "page"),
                ("view_analytics", "page"),
                ("set_reaction", "page"),
                ("view_reaction", "page"),
                ("create_public_link", "page"),
                ("create", "database"),
                ("create", "folder"),
                ("create", "attachment"),
                ("create", "slide"),
                ("create", "comment"),
                ("create", "page"),
                ("create", "embed"),
                ("create", "whiteboard"),
            )
        ]
    if extra["childTypes"] or extra["restrictions"]:
        ids = auth.visible_ids(request, auth.atlassian_caller(request))
    if extra["childTypes"]:
        has = {
            "page": bool(store.children(conn, "confluence", cid, visible_ids=ids, limit=1)),
            "comment": bool(store.doc_comments(conn, "confluence", cid)),
        }
        terms = wanted["childTypes"]
        kinds = [k for k in _CHILD_TYPES if "all" in terms or k in terms]
        page["childTypes"] = {
            kind: {
                "value": has.get(kind, False),
                "_links": {"self": f"{site}/wiki/rest/api/content/{cid}/child/{kind}"},
            }
            for kind in kinds
        }
        if len(kinds) < len(_CHILD_TYPES):
            page["childTypes"]["_expandable"] = dict.fromkeys(
                ["all", *(k for k in _CHILD_TYPES if k not in kinds)], ""
            )
    if extra["restrictions"]:
        named = _restriction_items(
            [
                term.removeprefix("restrictions.")
                for term in (expand or "").split(",")
                if term.startswith("restrictions.") and term != "restrictions."
            ]
        )
        page["restrictions"] = {
            **_restriction_operations(conn, request, str(cid), ids, named, nested=True),
            "_links": {"self": f"{site}/wiki/rest/api/content/{cid}/restriction/byOperation"},
        }
    for name in ("operations", "childTypes", "restrictions"):
        if extra[name]:
            expandable.pop(name)
    if not search and ctype == "page":
        page["macroRenderedOutput"] = {}
        page["extensions"] = {"position": _confluence_position(conn, request, row)}
    # Real serves what an `expand` names in this order, the same with all eight named in two
    # orders, measured on Confluence Cloud on 2026-11-19, and with twelve named in two orders on
    # 2026-12-13. A search row whose `expand` names anything under `content.` carries
    # `macroRenderedOutput`, empty, before `body` and `metadata`, measured on 2026-11-17 and
    # 2026-11-18.
    if wanted:
        if search:
            page["macroRenderedOutput"] = {}
        for name in (
            "space",
            "history",
            "version",
            "ancestors",
            "operations",
            "children",
            "childTypes",
            "descendants",
            "container",
            "macroRenderedOutput",
            "body",
            "metadata",
            "extensions",
            "restrictions",
        ):
            if name in page:
                page[name] = page.pop(name)
    # `_expandable` is assigned after every property, so a property served above has already left
    # it, and `_links` is moved after it: real serves the two last, `_expandable` then `_links`, on
    # `content/{id}` (bare and with `expand=space,version`), a `content` row and a search row's
    # `content`, measured on Confluence Cloud on 2026-11-12.
    page["_expandable"] = expandable
    page["_links"] = page.pop("_links")
    return page


# What real converts a query parameter with. Measured on Atlassian Cloud, 2026-09-14,
# against Jira's comment read and Confluence's space listing, which agree on every case:
#
#   ?maxResults=          the default, as though unsent -- an empty value is not a failure
#   ?maxResults=%2B3      3, so a leading sign is read (a RAW `+` decodes to a space and reaches
#                         the binder as ` 3`, which reads 3 by the whitespace removal below)
#   ?maxResults=%203%20   3, and ?maxResults=3%204 is 34 -- whitespace is REMOVED, not trimmed
#   ?maxResults=<U+0663>  3, so the digits are Unicode's, not ASCII's
#   ?maxResults=1_0       400 -- where Python's own int() reads 10
#   ?maxResults=1.5       400
#
# and, measured 2026-11-04 on those two, Jira's `search/jql` and `project/search`, and
# Confluence's content, label and child listings:
#
#   ?maxResults=0x2       2, as are `0X2` and `%232` -- hexadecimal after `0x`, `0X` or `#`
#   ?startAt=-0x2         0, as `-2` is -- the `-` goes in front of the prefix; `%2B0x2` and
#                         `0x-2` are 400
#   ?maxResults=010       10 -- a leading zero is decimal, not octal
#
# That is Spring's `NumberUtils.parseNumber`, which `_java_long` ports, so neither Python's `int`
# nor a pattern stands in for it here.
#
# The products part on TWO cases, both of them a value that cleans away to nothing:
#
#   - whitespace and nothing else. Jira reads it as absent and answers 200 with the default
#     (`?maxResults=%20` and `?maxResults=%09` both); Confluence cleans it to the empty string and
#     fails to convert THAT, reporting `For input string: ""`. A genuinely empty `?limit=` is the
#     default on both, so it is the whitespace, not the emptiness, that separates them.
#   - an empty FIRST value of a repeated parameter. Jira takes the default (`?startAt=&startAt=5`);
#     Confluence refuses, naming `",5"`. See :func:`_int_param`.
#
# The WIDTH is per parameter, not per product, and measured one parameter at a time: Jira's
# `startAt` takes a Java long (`2147483648` and `9223372036854775807` are both echoed back, and
# only past a long is it refused), while its `maxResults` and both Confluence parameters are a Java
# int. Reading one width off another is what put a 400 on `?startAt=-2147483649`, which real
# answers 200.
JAVA_INT = (-(2**31), 2**31 - 1)
JAVA_LONG = (-(2**63), 2**63 - 1)


def _int_param(
    request: Request,
    name: str,
    default: int | None,
    *,
    width: tuple[int, int] = JAVA_INT,
    confluence_type: str = "int",
) -> int | None:
    """One query parameter as an int, refused the way real refuses it.

    The FIRST value when the parameter repeats, not the last: `?startAt=3&startAt=5` is 3 on both
    products, where Starlette's ``QueryParams.get`` returns 5. A client that appends to a URL
    rather than replacing in it — a retry layer adding `startAt` to a URL that already carries one
    is the ordinary way — was being served real's other page under a 200.

    A value that converts to nothing is where the products part, and they part twice. A LONE empty
    value is the default on both (`?limit=` and `?maxResults=` are each 200). A first value that is
    empty or whitespace-only is the default on Jira (`?startAt=&startAt=5` and `?maxResults=%20`
    are 200 with it) and, on Confluence, the default only when the parameter does not repeat:
    `?limit=&limit=5` is a 400 naming `",5"`, the array with an empty element in front.

    ``confluence_type`` names the type Confluence converts to. A lone whitespace-only value is a
    400 naming `""` for an `int`, as `content?limit=%20` is, and the default for a
    `java.lang.Integer`: `content/{id}?version=%20` served the page, measured on Confluence Cloud
    on 2026-12-05.
    """
    values = request.query_params.getlist(name)
    if not values:
        return default
    confluence = errors_atlassian.is_confluence(request.url.path)
    if values[0] == "" and (len(values) == 1 or not confluence):
        return default
    raw = values[0]
    cleaned = errors_atlassian.strip_java_whitespace(raw)
    if cleaned == "" and (not confluence or (confluence_type != "int" and len(values) == 1)):
        return default
    n = _java_long(raw, width)
    if n is None:
        raise errors_atlassian.integer_conversion_failure(
            _echoed_path(request), name, values, confluence_type=confluence_type
        )
    return n


# The words `_bool_param` reads, and the value each one stands for.
_JIRA_QUERY_BOOLEANS = {
    "true": True,
    "on": True,
    "yes": True,
    "1": True,
    "false": False,
    "off": False,
    "no": False,
    "0": False,
}


def _bool_param(
    request: Request, name: str, default: bool | None = None, *, empty_as_default: bool = True
) -> bool | None:
    """One query parameter as a boolean, read the way Jira reads `search/jql`'s `fieldsByKeys` and
    `failFast` (Jira Cloud, 2026-10-12 and 2026-10-13), and as ``jira_get_issue`` reads its three.

    The first value is the one read. What Java's `String.trim` removes comes off it, every character
    up to U+0020 at either end (`%01true` is read), and no character past U+0020 does (`%C2%A0true`
    and `%E2%80%80true` are refused). What is left matches a key of :data:`_JIRA_QUERY_BOOLEANS` in
    any case, compared the way Java's `equalsIgnoreCase` compares, which also reads `ſ` (U+017F) as
    `s`. A lone empty value uses the default on `search/jql` and is refused on `GET issue`.
    A value the trim empties is refused (`%20`, `%01`), as is an empty first value of a repeated
    parameter (`?fieldsByKeys=&fieldsByKeys=yes`).
    """
    values = request.query_params.getlist(name)
    if not values or (empty_as_default and values == [""]):
        return default
    word = values[0].strip(_JAVA_TRIMMED).lower().replace("\u017f", "s")
    if word not in _JIRA_QUERY_BOOLEANS:
        raise errors_atlassian.integer_conversion_failure(_echoed_path(request), name, values)
    return _JIRA_QUERY_BOOLEANS[word]


def _jira_long_list_param(request: Request, name: str) -> list[int]:
    """Every value of a repeated query parameter as a Java `long`, as Jira converts the
    `reconcileIssues` of a `search/jql` GET (Jira Cloud, 2026-10-12).

    `?reconcileIssues=1&reconcileIssues=2` is served, and a value that will not convert is refused
    wherever it sits: `1&a` names the array as `a&1` does, where :func:`_int_param` reads the first
    value alone. A value :func:`errors_atlassian.strip_java_whitespace` empties is passed over, as
    in `?reconcileIssues=%20&reconcileIssues=1`. The rest convert by :func:`_int_param`'s rules, so
    `1,2` is refused rather than split.
    """
    values = request.query_params.getlist(name)
    numbers = []
    for raw in values:
        cleaned = errors_atlassian.strip_java_whitespace(raw)
        if cleaned == "":
            continue
        n = _java_long(raw, JAVA_LONG)
        if n is None:
            raise errors_atlassian.integer_conversion_failure(_echoed_path(request), name, values)
        numbers.append(n)
    return numbers


def _reject_json_constant(value: str):
    """A `parse_constant` hook. Python's decoder reads `NaN`, `Infinity` and `-Infinity`, which real
    refuses as malformed JSON (measured 2026-10-06, `-Infinity` 2026-10-09), so raising here sends
    them to the parse error `_jira_search_body` answers a body it cannot parse with.
    """
    raise ValueError(value)


class _JiraOversizedNumber:
    """A number literal of more than 1000 digits, left unconverted for the body checks to refuse."""

    def __init__(self, raw: str):
        self.raw = raw


def _jira_json_number(read, oversized: list[_JiraOversizedNumber]):
    """A `parse_int` / `parse_float` hook that counts a literal's digits before `read` sees it, and
    returns a literal past 1000 as a `_JiraOversizedNumber` it also appends to `oversized`.

    Real counts every digit, the fraction's and the exponent's included, and reads a literal of up
    to 1000. As `maxResults`, `1.` and 998 digits then `e1` is served, while `1.` and 999 then
    `e1`, `0.` and 999 zeros then `1`, and 1000 digits then `.5` get `Failed to read request`, as
    integers of 1001, 4300, 4301 and 5000 digits do (Jira Cloud, 2026-10-06 and 2026-10-09).
    Counting here also keeps a literal past Python's own 4300-digit `int` limit away from `int()`.
    Which refusal such a literal draws depends on where it sits; see :func:`_jira_search_body`.
    """

    def parse(raw: str):
        if sum(ch.isdigit() for ch in raw) > 1000:
            number = _JiraOversizedNumber(raw)
            oversized.append(number)
            return number
        return read(raw)

    return parse


def _refuse_a_search_media_type(request: Request) -> None:
    """Raises the 415 ``errors.atlassian.refuse_a_media_type`` builds for a `POST search/jql` whose
    `Content-Type` is not JSON.

    The header decides on its own, before the bytes are looked at: a perfectly good JSON body sent
    without it is the same 415 as one sent with `text/plain` (measured 2026-09-15).
    """
    refusal = errors_atlassian.refuse_a_media_type(
        _echoed_path(request), request.headers, ("application/json",)
    )
    if refusal is not None:
        raise refusal


async def _jira_search_body(request: Request) -> dict:
    """The `search/jql` request body, or the refusal real gives for one it will not read.

    Measured 2026-09-15. Its `Content-Type` has been read by then
    (:func:`_refuse_a_search_media_type`); the body itself real sorts into three sentences (a number
    too long to read aside, below), and the boundaries between them are not where a JSON parser
    would draw them:

    - a body of zero length, and a literal `null`, are "no content"
    - bytes that do not parse are a parse error — but a body that is only WHITESPACE is not, it is
      the not-an-object sentence, which is why emptiness here means length and not `strip()`
    - JSON that parses to anything but an object — `[]`, `5`, `"x"`, `true` — is not-an-object

    Trailing bytes after a complete value are IGNORED rather than refused: `{"jql": …} junk` is
    answered 200. That is what `raw_decode` reproduces and `json.loads` would not, reading the
    first value and letting the rest go.

    The leading bytes are the other side of that and are NOT ignored so freely. JSON's whitespace is
    the four ASCII ones, so a non-breaking space in front of the object is the parse error, where
    `str.lstrip()` would skip it and read the object behind it. Bytes that are not UTF-8 are the
    not-an-object sentence, where `errors="replace"` would repair them into U+FFFD and parse.

    Python's decoder is constrained in three places where it reads differently from real. `NaN` and
    `Infinity` are the parse error (see :func:`_reject_json_constant`). A number literal past 1000
    digits (see :func:`_jira_json_number`) is real's problem+json `Failed to read request` when it
    is the body or the value of a member, and the not-an-object sentence when it sits inside a list
    or an object. Both hold whichever member it is, an undeclared one included (measured on each
    member `_JIRA_SEARCH_BODY_KEYS` declares, on `bogus`, and on a body of the number alone or in a
    list, 2026-10-09 and 2026-10-10). Nesting deep enough to exhaust Python's reader is the
    not-an-object sentence, the refusal real gives such a body at every depth measured.

    Real reads the members in order and answers the first one it cannot read or bind, so
    `{"bogus": 1, "jql": <1001 digits>}` is the not-an-object sentence there, and the other way
    round it is `Failed to read request` (2026-10-10). This reader refuses an oversized literal
    before it looks at any member, whatever the order.
    """
    raw = await request.body()
    if not raw:
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_EMPTY)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT) from None
    oversized: list[_JiraOversizedNumber] = []
    try:
        parsed, _end = json.JSONDecoder(
            parse_constant=_reject_json_constant,
            parse_int=_jira_json_number(int, oversized),
            parse_float=_jira_json_number(float, oversized),
        ).raw_decode(text.lstrip(" \t\n\r"))
    except RecursionError:
        # Real refuses a `fields` nested 998 to 300000 deep as a payload it cannot bind (measured
        # 2026-10-06), so the depth Python's reader gives out at must not change the answer.
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT) from None
    except ValueError:
        message = (
            errors_atlassian.BODY_NOT_AN_OBJECT
            if not raw.strip()
            else errors_atlassian.BODY_UNPARSEABLE
        )
        raise errors_atlassian.body_not_read(message) from None
    if parsed is None:
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_EMPTY)
    members = parsed.values() if isinstance(parsed, dict) else [parsed]
    if any(isinstance(value, _JiraOversizedNumber) for value in members):
        raise errors_atlassian.failed_to_read_request(_echoed_path(request))
    if oversized or not isinstance(parsed, dict):
        raise errors_atlassian.body_not_read(errors_atlassian.BODY_NOT_AN_OBJECT)
    return parsed


def _str_param(request: Request, name: str, default: str | None = None) -> str | None:
    """One query parameter as a string, comma-joined when it repeats.

    Measured on three parameters across both products: Jira's `?orderBy=bogus&orderBy=created` is
    refused naming `bogus,created` in either order, its repeated `jql` is refused with a parse error
    at the character the comma lands on, and Confluence's `?spaceKey=NOPE1&spaceKey=NOPE2` is a 404
    naming `NOPE1,NOPE2`. So a repeated string is one value with a comma in it, and reading the last
    alone answers 200 to whichever ordering happens to put a valid spelling second.

    A repeated `jql` reaches the JQL parser joined: `?jql=labels = zzq&jql=labels = zzq` is the
    parse error at the comma, as real answered it on 2026-11-23.
    """
    values = request.query_params.getlist(name)
    return ",".join(values) if values else default


def _confluence_page_params(
    request: Request,
    *,
    default: int = 25,
    cap: int | None = None,
    refuse_zero: bool = False,
    absolute_uri: bool = False,
) -> tuple[int, int]:
    """Confluence's `limit` and `start`, which refuse a negative where Jira's clamp one.

    Measured on `space` on 2026-09-14, and on the four routes that call it, `child/page`,
    `child/comment` and `label` on 2026-09-23 and `child/attachment` on 2026-10-10: `?limit=-1` and
    `?start=-1` are 400. Unclamped, a listing would hand them to SQLite, which reads a negative
    LIMIT as no limit at all and so would answer `?limit=-1` with the whole collection. `content`
    and `space` read the pair themselves, since each puts a refusal of its own between these
    (``_CONTENT_TYPES``, :func:`confluence_spaces`).

    The three `child/*` listings call it before they look the page up, so on an id naming nothing
    its refusals come ahead of the 404: `?limit=abc` and `?limit=-1` are its 400s there. Measured
    on `child/attachment` 2026-10-10 and on `child/page` and `child/comment` 2026-10-16. `label`
    converts the pair before its lookup and calls this after it (:func:`confluence_labels`).

    Order is measured too, because both parameters can be wrong at once. Conversion comes first for
    BOTH — `?limit=-1&start=abc` is the conversion failure about `abc`, not the negative about
    `limit` — and among two negatives `start` is the one named: `?limit=-1&start=-1` reports
    `start cannot be less than zero`. A broken escape in the query is refused after the conversion
    and ahead of the negatives (:func:`_refuse_a_malformed_escape`), in the absolute URI where
    ``absolute_uri`` is set, as `child/attachment` sets it.

    The CQL search reads its own pair (:func:`_cql_page_param`), JAX-RS-bound rather than Spring's,
    and shares :func:`_refuse_negative_page_params`, which is measured on that route too.

    ``refuse_zero`` is `label`'s alone: it answers `?limit=0` with a 400 where every other listing
    answers an empty page (:func:`backlot.errors.atlassian.zero_limit_not_allowed`). It is reached
    after both refusals above, measured 2026-09-23: `?limit=0&start=abc` is the conversion failure
    and `?limit=0&start=-1` the negative about `start`.

    ``default`` and ``cap`` are per route, measured 2026-09-22 on a live site: `content`, `space`
    and `child/comment` cap `limit` at 1000, `label` defaults to 200 and caps there, `child/page`
    defaults to 25 and caps nowhere (`?limit=1001` is echoed), `child/attachment` defaults to 50
    and caps nowhere, and the CQL search caps nowhere either. A value above the cap is answered
    with the cap rather than refused, so a client asking for more than real serves gets real's page
    size back.
    """
    limit = _int_param(request, "limit", default)
    start = _int_param(request, "start", 0)
    _refuse_a_malformed_escape(request, absolute_uri=absolute_uri)
    _refuse_negative_page_params(limit, start)
    if refuse_zero and limit == 0:
        raise errors_atlassian.zero_limit_not_allowed()
    if cap is not None:
        limit = min(limit, cap)
    return limit, start


def _refuse_a_start_past_java_int(limit: int, start: int) -> None:
    """The `child/*` listings' refusal of a page that would end past Java's `int`: `start` plus
    `limit` up to 1000, whether or not the route caps the `limit` it echoes, refused with the
    message real gives a negative `limit`.

    Measured on Confluence Cloud on 2026-11-04 and 2026-11-05. `child/page` and `child/attachment`
    serve `?start=2147482647&limit=2147483647`, echoing that `limit`, and refuse
    `?start=2147482648&limit=1001`; `child/comment` serves the first, echoing 1000, and refuses
    the second. Under 1000 the sum is `start` plus the `limit` answered, the default included:
    `child/page` serves `?start=2147483622` and refuses `?start=2147483623`, and
    `child/attachment` does the same at 2147483597 and 2147483598.

    On an id naming nothing, `child/attachment` refuses this ahead of its 404 and `child/page` and
    `child/comment` only after theirs, so each route calls it on its own side of the lookup.
    """
    if start + min(limit, 1000) > JAVA_INT[1]:
        raise errors_atlassian.negative_not_allowed("limit")


# What Java's `String.trim()` removes: every character up to and including the space.
_JAVA_TRIMMED = "".join(map(chr, range(0x21)))


# CQL as real's reader splits it, measured on Confluence Cloud on 2026-10-22 and 2026-10-25, the
# second time with `title~a<c>b` and `title~a<c>` for each ASCII punctuation character `<c>`: a
# quoted value in either quotes, in which a backslash keeps the next character, or which runs to
# the next quote where that reading finds no closing one (`"a\"` on 2026-11-04); an operator, a
# bracket or a comma; a date such as `2026-01-01` and a number, both in ASCII digits; and a word of
# ASCII letters, digits and `_`, dotted as `space.key` is. A control character, one past ASCII and
# those in `DROPPED` are left out as a space is: `title ~ probe*` is `title ~ probe`, `title~a#b`
# reads `a` and then `b`, and on 2026-10-26 `title~` and U+0663 (an Arabic-Indic three) or U+FF11 (a
# fullwidth one) had no value. Each other character is a token no clause takes, so `label=a-b` and
# `title~a:b` cannot be parsed. On 2026-11-06 a number ended at a letter or `_`: `5b16` was `5` and
# then `b16`, and `12_a` was `12` and then `_a`. A number takes one `.` before, among or after its
# digits, so `12.5`, `5.` and `.5` are each one number and real served each as a `label` value
# (2026-11-06 and 2026-11-07); what follows the number is read on its own, so `12.5a` is `12.5` and
# then `a`, `1.2.3` is `1.2` and then `.3`, and `5..a` is `5.`, a `.` no clause takes, and `a`.
_CQL_TOKEN = re.compile(
    r"""(?P<QUOTED>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|"[^"]*"|'[^']*')"""
    r"|(?P<OP>!=|!~|>=|<=|=|~|>|<)"
    r"|(?P<PUNCT>[(),])"
    r"|(?P<DATE>[0-9]{4}-[0-9]{2}-[0-9]{2})"
    r"|(?P<NUMBER>-[0-9]+|[0-9]+(?:[.][0-9]*)?|[.][0-9]+)"
    r"|(?P<WORD>[A-Za-z0-9_]+(?:[.][A-Za-z0-9_]+)*)"
    r"|(?P<DROPPED>[\s#$%&*+;?@^`{|}\x00-\x1f\x7f]|[^\x00-\x7f])"
    r"|(?P<OTHER>.)",
    re.DOTALL,
)
_CQL_OPERATORS = frozenset(("!=", "!~", ">=", "<=", "=", "~", ">", "<"))
# The words real refuses where a value goes (Confluence Cloud, 2026-10-31):
# sent as `type = <word>` for 181 English and SQL words, these 43 answered
# `'<word>' is a reserved keyword.  You must surround '<word>' in quotation marks to use it.`
# Eight of them (`and`, `or`, `not`, `in`, `order`, `by`, `asc`, `desc`) are also the grammar's
# own: a conjunction, a negation, a list, and `order by` with a direction.
_CQL_KEYWORDS = frozenset(
    (
        "after",
        "and",
        "as",
        "asc",
        "avg",
        "before",
        "begin",
        "by",
        "commit",
        "contains",
        "count",
        "desc",
        "distinct",
        "else",
        "empty",
        "end",
        "explain",
        "from",
        "having",
        "if",
        "in",
        "inner",
        "insert",
        "into",
        "is",
        "isnull",
        "left",
        "like",
        "limit",
        "max",
        "min",
        "not",
        "null",
        "or",
        "order",
        "outer",
        "right",
        "select",
        "sum",
        "then",
        "update",
        "was",
        "where",
    )
)
_CQL_VALUES = frozenset(("WORD", "QUOTED", "NUMBER", "DATE"))


# The CQL query functions real runs, and how many arguments each takes, measured on Confluence
# Cloud on 2026-10-31: `currentUser`, `currentContent`, `currentSpace`, `now`, `startOfDay`,
# `startOfWeek`, `startOfMonth`, `startOfYear`, `endOfDay`, `endOfWeek`, `endOfMonth`,
# `endOfYear` and `recentlyViewedContent` are known, and any other name is refused with
# `Unable to find query function`. No other name was sent, so no other is known here. A date
# function takes an optional relative date, and `recentlyViewedContent` takes a count and an
# optional offset.
_CQL_FUNCTIONS = {
    "currentUser": (0, 0),
    "currentContent": (0, 0),
    "currentSpace": (0, 0),
    "now": (0, 1),
    "startOfDay": (0, 1),
    "startOfWeek": (0, 1),
    "startOfMonth": (0, 1),
    "startOfYear": (0, 1),
    "endOfDay": (0, 1),
    "endOfWeek": (0, 1),
    "endOfMonth": (0, 1),
    "endOfYear": (0, 1),
    "recentlyViewedContent": (1, 2),
}
_CQL_DATE_FUNCTIONS = frozenset(
    (
        "now",
        "startOfDay",
        "startOfWeek",
        "startOfMonth",
        "startOfYear",
        "endOfDay",
        "endOfWeek",
        "endOfMonth",
        "endOfYear",
    )
)
# The units of a relative date, the last character of a date function's argument
# (:func:`_cql_relative_date`). `now("-1d")` and `now("-4w")` were measured, and `now("x")` and
# `now("a'b")` (Confluence Cloud, 2026-10-31) and `now("1")`, `now("+1")` and `startOfDay("1")`
# (Confluence Cloud, 2026-11-04) were refused as invalid relative dates.
_CQL_RELATIVE_DATE_UNITS = frozenset("wdMyhm")
# A relative date's units that are a duration, in seconds; `M` and `y` are calendar steps.
_CQL_UNIT_SECONDS = {"w": 7 * 86_400, "d": 86_400, "h": 3_600, "m": 60}


# The 58 fields CQL has, in the 22 row-groups of the grid measured on Confluence Cloud on
# 2026-10-31: each group the fields, the operators real lists for them, the list as real spells
# it in a refusal, and how a value is judged. `string` takes any word, quoted value, number,
# date or function under `=` and `!=`; `date` takes a date or a date function under `=` and the
# comparators, and a word, a quoted word, an empty value or a bare number is refused;
# `number` takes a bare number under `=` and the comparators, and a word, a quoted word, an
# empty value or a date is refused; `tilde` lists only `~` and `!~`; `none` lists no operator.
_CQL_FIELD_GROUPS = (
    (("ancestor", "container", "content", "id"), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("approvalStatus",), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (
        (
            "commentsByUser",
            "commentsByUser.accountid",
            "contributor",
            "contributor.accountid",
            "creator",
            "creator.accountid",
            "lastModifier",
            "lastModifier.accountid",
            "mention",
            "mention.accountid",
            "owner",
            "owner.accountid",
            "space.key",
            "watcher",
            "watcher.accountid",
        ),
        ("=", "in"),
        "=, !=, IN, NOT IN",
        "string",
    ),
    (
        (
            "commentsByUser.fullname",
            "contributor.fullname",
            "creator.fullname",
            "lastModifier.fullname",
            "mention.fullname",
            "owner.fullname",
            "user.fullname",
            "watcher.fullname",
        ),
        ("~",),
        "~, !~",
        "tilde",
    ),
    (("content.property",), (), "", "none"),
    (("created", "lastmodified"), ("<", "<=", ">", ">=", "="), "<, <=, >, >=, =, !=", "date"),
    (
        (
            "embeddedProduct",
            "fileExtension",
            "generatedby",
            "pageStatus",
            "publicLinkStatus",
            "space.category",
            "subtype",
        ),
        ("=", "in"),
        "=, !=, IN, NOT IN",
        "string",
    ),
    (("favorite", "favourite"), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("filesize",), ("<", "<=", ">", ">=", "="), "<, <=, >, >=, =, !=", "number"),
    (("hasDecision", "isVerified"), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("jsdCategoryId", "jsdFeaturedInCategoryId"), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("label",), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("macro", "space.type", "user.accountid"), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("mediaType.description",), ("~", "=", "in"), "~, !~, =, !=, IN, NOT IN", "string"),
    (("parent",), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("siteSearch",), ("~",), "~, !~", "tilde"),
    (("space",), ("~", "=", "in"), "~, !~, =, !=, IN, NOT IN", "string"),
    (("space.title",), ("~",), "~, !~", "tilde"),
    (("text",), ("~",), "~, !~", "tilde"),
    (("title",), ("~", "=", "in"), "~, !~, =, !=, IN, NOT IN", "string"),
    (("type",), ("=", "in"), "=, !=, IN, NOT IN", "string"),
    (("user",), ("~", "=", "in"), "~, !~, =, !=, IN, NOT IN", "string"),
)
# The same 58 by their lower-case spelling, since CQL reads a field name case-blind: the
# operators, the list as real spells it, and the value shape above.
_CQL_FIELD_INFO = {
    field.lower(): (frozenset(ops), listing, shape)
    for fields, ops, listing, shape in _CQL_FIELD_GROUPS
    for field in fields
}
# The fields `order by` does not take, by their lower-case spelling: real answered
# `type = page order by <field>` with `Could not parse cql : ` for each of them (Confluence
# Cloud, 2026-11-28).
_CQL_UNORDERED_FIELDS = frozenset(
    (
        "ancestor",
        "container",
        "content.property",
        "hasdecision",
        "isverified",
        "label",
        "macro",
        "parent",
        "sitesearch",
        "space.key",
        "space.title",
        "space.type",
        "text",
    )
)
# The fields `order by` fails on with a 500, by their lower-case spelling, each with the handler
# and the name real's message carries: real answered `type = page order by <field>` with
# `<handler> supports ordering but does not implement buildOrder for <name>` for each of them
# (Confluence Cloud, 2026-11-28).
_CQL_ORDER_NOT_BUILT = {
    "approvalstatus": ("ApprovalStatusFieldHandler", "approvalStatus"),
    "embeddedproduct": ("EmbeddedProductFieldHandler", "embeddedProduct"),
    "fileextension": ("FileExtensionFieldHandler", "fileExtension"),
    "generatedby": ("GeneratedByFieldHandler", "generatedby"),
    "pagestatus": ("ContentStateNameFieldHandler", "pageStatus"),
    "publiclinkstatus": ("PublicLinkStatusFieldHandler", "publicLinkStatus"),
    "space.category": ("SpaceCategoryFieldHandler", "space.category"),
    "subtype": ("SubTypeFieldHandler", "subtype"),
}
# The 58 fields in the fixed order the Did-you-mean tie-break reads: by first letter, then
# shorter first, with the same-length ties in the order real offers them (measured on
# Confluence Cloud on 2026-11-04): `created, content, creator`, `favorite, filesize`,
# `lastmodified, lastModifier`, `siteSearch, space.type` and `type, text`. The sixth such tie,
# `creator.fullname` and `content.property`, never decides a suggestion: any name that ties them
# has five shorter `c` fields ranked before them.
_CQL_FIELD_ORDER = (
    "ancestor",
    "approvalStatus",
    "created",
    "content",
    "creator",
    "container",
    "contributor",
    "commentsByUser",
    "creator.fullname",
    "content.property",
    "creator.accountid",
    "contributor.fullname",
    "contributor.accountid",
    "commentsByUser.fullname",
    "commentsByUser.accountid",
    "embeddedProduct",
    "favorite",
    "filesize",
    "favourite",
    "fileExtension",
    "generatedby",
    "hasDecision",
    "id",
    "isVerified",
    "jsdCategoryId",
    "jsdFeaturedInCategoryId",
    "label",
    "lastmodified",
    "lastModifier",
    "lastModifier.fullname",
    "lastModifier.accountid",
    "macro",
    "mention",
    "mention.fullname",
    "mention.accountid",
    "mediaType.description",
    "owner",
    "owner.fullname",
    "owner.accountid",
    "parent",
    "pageStatus",
    "publicLinkStatus",
    "space",
    "subtype",
    "space.key",
    "siteSearch",
    "space.type",
    "space.title",
    "space.category",
    "type",
    "text",
    "title",
    "user",
    "user.fullname",
    "user.accountid",
    "watcher",
    "watcher.fullname",
    "watcher.accountid",
)
_CQL_FIELD_INDEX = {field: at for at, field in enumerate(_CQL_FIELD_ORDER)}


def _cql_common_prefix(left: str, right: str) -> int:
    """The length of the longest common prefix of `left` and `right`, case-sensitive."""
    length = 0
    for a, b in zip(left, right):
        if a != b:
            break
        length += 1
    return length


def _cql_suggest(name: str) -> tuple[str, ...]:
    """Up to five of the 58 fields for an unknown `name`, in the order real offers them
    (measured on Confluence Cloud on 2026-11-04 over 31 names): only fields whose first
    character equals the name's, case-sensitive; longest common prefix first, also
    case-sensitive; then shorter first; then the fixed order of `_CQL_FIELD_ORDER`; at most
    five."""
    if not name:
        return ()
    first = name[0]
    ranked = sorted(
        (field for field in _CQL_FIELD_ORDER if field[0] == first),
        key=lambda field: (
            -_cql_common_prefix(name, field),
            len(field),
            _CQL_FIELD_INDEX[field],
        ),
    )
    return tuple(ranked[:5])


def _cql_is_date_text(text: str) -> bool:
    """Whether `text` is a date or a datetime: a year first, then month and day, in dashes or
    slashes, and for a datetime hours and minutes with seconds optional. A quoted value of one
    is read as a date where a quoted word is not, as the grid behind `_CQL_FIELD_INFO` has it:
    `created > "2026-01-01"` is served and `created > "x"` is refused as unparsed. A shape that
    is no calendar date, `2026-02-30`, a day first, `10/09/2026`, and digits other than ASCII,
    `２０２６-01-01`, are not dates."""
    match = _CQL_DATETIME.fullmatch(text)
    if match:
        year, month, day, hour, minute, second = match.groups()
        try:
            datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
        except ValueError:
            return False
        return True
    match = _CQL_DATE.fullmatch(text)
    if match is None:
        return False
    year, month, day = match.groups()
    try:
        datetime(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _cql_value_is_date(kind: str, text: str) -> bool:
    """Whether a value token is a date: a DATE token, or a quoted value naming a real date."""
    if kind == "DATE":
        return True
    return kind == "QUOTED" and _cql_is_date_text(text[1:-1])


class _CQLFunctionError(Exception):
    """A function call whose arguments are not comma-separated values, or whose closing
    parenthesis never comes; the callers answer it as a CQL the grammar cannot read."""


def _cql_function_call(tokens: list[tuple[str, str]], at: int):
    """A function call at ``tokens[at]`` as ``(name, args, next)``: ``args`` is the list of
    argument values between the parentheses, each one a ``(kind, text)`` token, and ``next`` the
    index past the closing parenthesis. ``tokens[at]`` is the name and ``tokens[at + 1]`` its
    opening parenthesis. A reserved word is read as an argument like any other word, for
    :func:`_cql_refusal` to refuse. Raises :class:`_CQLFunctionError` for a call whose arguments
    are not comma-separated values, or whose closing parenthesis never comes."""
    name = tokens[at][1]
    at += 2
    kind, text = tokens[at] if at < len(tokens) else (None, None)
    if (kind, text) == ("PUNCT", ")"):
        return name, [], at + 1
    args = []
    while True:
        if kind not in _CQL_VALUES:
            raise _CQLFunctionError()
        args.append((kind, text))
        at += 1
        kind, text = tokens[at] if at < len(tokens) else (None, None)
        if (kind, text) == ("PUNCT", ")"):
            return name, args, at + 1
        if (kind, text) != ("PUNCT", ","):
            raise _CQLFunctionError()
        at += 1
        kind, text = tokens[at] if at < len(tokens) else (None, None)


def _cql_function_arity(name: str, args: list[tuple[str, str]]) -> bool:
    """Whether a call of ``name`` with ``args`` has the wrong arguments: too many or too few for
    what :data:`_CQL_FUNCTIONS` records, and a date for a `recentlyViewedContent` count. A quoted
    count and a date function's unquoted number are :func:`_cql_function_cannot_run`'s, as a quoted
    one is: real answered `type = now(1)` and `type = now(1.5)` with `Invalid relative date : 1` and
    `Invalid relative date : 1.5` (Confluence Cloud, 2026-11-28). A `recentlyViewedContent` count
    that is a word takes any argument count: real answered `recentlyViewedContent(x, 6)` as it
    answered `recentlyViewedContent(x)`, the invalid size limit of :func:`_cql_function_cannot_run`
    (Confluence Cloud, 2026-10-31 and 2026-11-07), and `id in recentlyViewedContent(5, 6)` ran
    (2026-11-25 and 2026-11-26). A negative number among a call's arguments is
    :func:`_cql_grammar_refusal`'s, and a reserved word for the count :func:`_cql_refusal`'s. Real
    answered `startOfMonth(-1)` with ``cql_not_parsed`` where it read `startOfMonth("-1")` as a
    relative date (Confluence Cloud, 2026-10-31)."""
    if name == "recentlyViewedContent" and args and args[0][0] == "WORD":
        return False
    low, high = _CQL_FUNCTIONS[name]
    if not low <= len(args) <= high:
        return True
    if name == "recentlyViewedContent":
        return args[0][0] not in ("NUMBER", "QUOTED")
    return False


def _cql_relative_date(value: str) -> tuple[int, str] | None:
    """A date function's argument as real reads a relative date, its amount and its unit, or None
    where it is no relative date: with what Java's `String.trim` removes (:data:`_JAVA_TRIMMED`)
    trimmed from both ends, all but its last character a Java `int` as :func:`_parse_long` reads its
    digits, and the last character the unit, which may be none of
    :data:`_CQL_RELATIVE_DATE_UNITS`. Measured on Confluence Cloud `GET /wiki/rest/api/search` on
    2026-12-01: `created > now(x)` ran for `"٥d"`, `" 1d"`, `"1d "` and `"+1d"`, and was refused as
    an invalid relative date for `"x1"`, `"1dd"`, `"1 d"`, `"2147483648d"` and `"9999999999d"`; on
    2026-12-13 it ran for `1d` after a tab and was refused the same for `1d` after an em space.
    `type = now(x)` was refused the same for `0`, `.5`, `1.5` and `9223372036854775807`, whose
    characters before the last are no Java `int`, and failed with
    :func:`backlot.errors.atlassian.cql_relative_date_failed` for `12`, `1.`, `00` and
    `2147483648`, whose characters before the last are one; so did `created > now(x)` for `"1x"`,
    `"-1x"`, `"1D"` and `"1s"`."""
    value = value.strip(_JAVA_TRIMMED)
    amount = _parse_long(value[:-1])
    if amount is None or not JAVA_INT[0] <= amount <= JAVA_INT[1]:
        return None
    return amount, value[-1]


def _cql_function_cannot_run(name: str, args: list[tuple[str, str]], trace: str = ""):
    """The refusal a call of ``name`` with ``args`` is answered with where it cannot run, or None
    for one that runs: `currentSpace()` for want of a space, a date function whose argument is
    empty once trimmed (``errors.atlassian.cql_relative_date_empty``), real cannot read as a
    relative date (:func:`_cql_relative_date`) or has a unit none of
    :data:`_CQL_RELATIVE_DATE_UNITS`, and `recentlyViewedContent` with a word or a decimal for its
    count, which real cannot read as a size limit: `id in recentlyViewedContent(x)` answered
    `Invalid size limit : x`, and `1.5`, `a.b` and `x, 6` for the `x` the same naming `1.5`, `a.b`
    and `x` (Confluence Cloud, 2026-11-05 and 2026-11-07); a quoted count :func:`_parse_long`
    cannot read, naming the count as sent between its quotes, where `"+6"` and `"٥"` ran
    (Confluence Cloud, 2026-12-21 and 2026-12-22); and `recentlyViewedContent` with a
    second argument real cannot read as an offset, a Java `int` as :func:`_parse_long` reads its
    digits: `id in recentlyViewedContent(5, x)` answered `Invalid offset : x` (Confluence Cloud,
    2026-11-25 and 2026-11-26), and `1.5`, `" 6"`, `2147483648` and `"-2147483649"` for the `x`
    the same naming the offset with its quotes off, where `"+1"` and `"٥"` ran (2026-11-28). A
    count that is no Java `int` is the invalid size limit too, `2147483648` by name, and so is one
    past a `long`: `9223372036854775808` answered `Invalid size limit : 9223372036854775808` bare
    and quoted (2026-12-21). A count of zero runs, and any other is added to its offset as a Java
    `int` adds: a sum below 1 is ``errors.atlassian.cql_recents_limit_exceeded``, whose id is
    derived from ``trace``, one past 200 ``cql_recents_page_size_exceeded``, and a negative offset
    under any other sum ``cql_recents_offset_out_of_bounds``. Measured on Confluence Cloud
    `GET /wiki/rest/api/search`: on 2026-11-28 `(201)`, `(1, 200)`, `(200, 1)`, `(5, 196)`,
    `(5, "196")` and `(5, 2147483642)` answered the page size, `(5, 2147483643)`, `(5, 2147483647)`
    and `(5, "-2147483648")` the exceeded limit and `(5, "-1")` the 500, where `(200)`, `(200, 0)`
    and `(0, 201)` ran; on 2026-12-22 `("-1")`, `("-1", 1)` and `(5, "-5")` answered the exceeded
    limit and `("-1", 202)` the page size, where `("-1", 2)` and `(0, "-1")` ran. A reserved word
    for the count is :func:`_cql_refusal`'s, read before this. `currentContent()` runs on this
    route, and `currentUser()`, `now()` and `recentlyViewedContent()` run with what the route
    has."""
    if name == "currentSpace":
        return errors_atlassian.cql_function_needs_context(name, "space")
    if name in _CQL_DATE_FUNCTIONS and args:
        kind, text = args[0]
        value = _cql_unquote(kind, text) if kind == "QUOTED" else text
        if not value.strip(_JAVA_TRIMMED):
            return errors_atlassian.cql_relative_date_empty()
        relative = _cql_relative_date(value)
        if relative is None:
            return errors_atlassian.cql_invalid_relative_date(value)
        if relative[1] not in _CQL_RELATIVE_DATE_UNITS:
            return errors_atlassian.cql_relative_date_failed()
    if name == "recentlyViewedContent" and args:
        kind, text = args[0]
        if kind == "WORD" or kind == "NUMBER" and "." in text:
            return errors_atlassian.cql_invalid_size_limit(text)
        value = _cql_unquote(kind, text) if kind == "QUOTED" else text
        count = _parse_long(value)
        if count is None or not JAVA_INT[0] <= count <= JAVA_INT[1]:
            return errors_atlassian.cql_invalid_size_limit(value)
        offset = 0
        if len(args) == 2:
            kind, text = args[1]
            value = _cql_unquote(kind, text) if kind == "QUOTED" else text
            offset = _parse_long(value) if kind in ("NUMBER", "QUOTED") else None
            if offset is None or not JAVA_INT[0] <= offset <= JAVA_INT[1]:
                return errors_atlassian.cql_invalid_offset(value)
        if count != 0:
            total = (count + offset - JAVA_INT[0]) % 2**32 + JAVA_INT[0]
            if total < 1:
                return errors_atlassian.cql_recents_limit_exceeded(
                    synth._digest(f"cql-error:{trace}")[:32]
                )
            if total > 200:
                return errors_atlassian.cql_recents_page_size_exceeded()
            if offset < 0:
                return errors_atlassian.cql_recents_offset_out_of_bounds(offset)
    return None


def _cql_tokens(cql: str) -> list[tuple[str, str]]:
    """The tokens of ``cql`` as ``(kind, text)``, those `_CQL_TOKEN` leaves out dropped."""
    return [(m.lastgroup, m.group()) for m in _CQL_TOKEN.finditer(cql) if m.lastgroup != "DROPPED"]


def _cql_space_key_spelling(conn, ids):
    """The spelling ``cqlQuery`` writes a `space.key` value in, or None when it names no space. A
    space answers to its corpus name and to the key the space reads advertise, in upper or lower
    case (:func:`_space_container_for_key`), and is written in the one the value spells, as stored.
    A space the caller reaches no page in names nothing, as on :func:`_content_space`, so the query
    does not confirm it exists."""

    def spell(value: str) -> str | None:
        name = _space_container_for_key(conn, value)
        if name is None or not store.has_visible_document(conn, "confluence", name, ids):
            return None
        key = synth.confluence_space_key(name)
        return key if value.lower() == key.lower() else name

    return spell


def _cql_space_value(kind: str, text: str) -> str:
    """A `space.key` value as real reads it, both to name a space and to write it back in
    ``cqlQuery``: a word as sent, and a quoted value without its quotes, an escaped `"` in it read
    as a `"` and, where that leaves an odd number of them, the last one taken out; a backslash
    before anything else stays. On Confluence Cloud on 2026-10-30 `'a"b'` was written back `'ab'`
    and `'a"b"c'` and `'M""FS'` as sent, the three answered the same in double quotes with each `"`
    escaped, `a"b"c"d` sent that way was `'a"b"cd'`, and `space.key = 'M"FS'` answered the pages of
    the space `MFS`, where `M""FS` answered none."""
    value = text[1:-1].replace('\\"', '"') if kind == "QUOTED" else text
    if value.count('"') % 2:
        value = "".join(value.rsplit('"', 1))
    return value


def _cql_space_key_holds_quote(tokens: list[tuple[str, str]]) -> bool:
    """Whether a `space.key` value, each one as `_cql_written_back` hands it to ``space_key``,
    holds a single quote: real cannot parse such a query (Confluence Cloud, 2026-10-26)."""
    values = []
    _cql_written_back(tokens, values.append)
    return any("'" in value for value in values)


def _cql_written_back(tokens: list[tuple[str, str]], space_key) -> str:
    """``cqlQuery`` as real writes the query back: its tokens one space apart, in the case and the
    quotes they were sent in, except each value of `space.key`, which is written in single quotes
    as :func:`_cql_space_value` reads it and, when it names a space, in the spelling
    ``space_key`` gives (Confluence Cloud, 2026-10-22, 2026-10-25, 2026-10-26 and 2026-10-30).
    A function on `space.key` is the exception to the single quotes: real writes the call as
    sent, with no spaces in it, `space.key = currentUser()`, where on any other field the
    parentheses are spaced out, `creator = currentUser ( )` (Confluence Cloud, 2026-10-31)."""
    out, key = [], False
    closed = set()  # the indices closing a function call written as one piece, below
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        before = tokens[i - 1] if i else (None, None)
        if kind == "OP" or kind == "WORD" and text.lower() == "in":
            field = i - 1 - (kind == "WORD" and i > 1 and before[1].lower() == "not")
            key = field >= 0 and tokens[field][1].lower() == "space.key"
        elif (
            kind in ("WORD", "QUOTED")
            and key
            and (before[0] == "OP" or before[1].lower() == "in" or before[1] in "(,")
        ):
            if kind == "WORD" and i + 1 < len(tokens) and tokens[i + 1] == ("PUNCT", "("):
                call, depth, j = [text], 0, i + 1
                while j < len(tokens):
                    call.append(tokens[j][1])
                    if tokens[j] == ("PUNCT", "("):
                        depth += 1
                    elif tokens[j] == ("PUNCT", ")"):
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                out.append("".join(call))
                closed.add(j)
                i = j + 1
                continue
            value = _cql_space_value(kind, text)
            text = f"'{space_key(value) or value}'"
        elif (before[1] == ")" and (i - 1) not in closed) or (
            kind == "WORD" and text.lower() in ("and", "or")
        ):
            key = False
        out.append(text)
        i += 1
    return " ".join(out)


def _cql_grammar_refusal(tokens: list[tuple[str, str]]):
    """The 400 real answers a CQL the grammar cannot read with, or None for one it can, before
    :func:`_cql_refusal` reads the faults it walks from the left: a function call with the wrong
    arguments, a third argument or an empty `recentlyViewedContent()` (a `recentlyViewedContent`
    straight after an operator is :func:`_cql_refusal`'s), a negative number among a call's
    arguments, a function other than `recentlyViewedContent` in place of an `in` list, and a `(`
    never closed with a `)` anywhere after it, a list's or a call's `)` included; a `(` never closed
    with no `)` after it is the missing parenthesis of :func:`_cql_refusal`. Measured on
    Confluence Cloud on 2026-10-31: an empty `recentlyViewedContent()` was answered
    `Could not parse cql : ` beside any other wrong in the CQL, even a missing value or an unknown
    field earlier in it, and `(label = foo()`, `(space = currentSpace()` and `(created > now("x")`
    the same, where `(type=page` is the missing parenthesis refusal. On 2026-11-28
    `id in recentlyViewedContent(5, x, 7)` was answered `Could not parse cql : ` too. On
    2026-11-04 `id in now("-1d")`, `label in currentUser()`, `id in currentContent()`,
    `id in currentSpace()`, `id in foo()`, `id in recentlyviewedcontent(5)` and
    `space.key in now("-1d")` were answered `Could not parse cql : ` as well, and `id in now("-1d")`
    the same after `type =` with no value, after `foo = x`, and before `and type =`. On 2026-11-05
    and 2026-11-07 `((type = page)`, `(type = page and (type = page)`, `((type = page) and type =`,
    `((type = and type = page)`, `(type in (page)`, `(created > now("-1d")`,
    `(id in recentlyViewedContent(5)` and `(label = foo(x)` were `Could not parse cql : `, where
    `((type = page) and type = page) and (type = page`, `(type = page) and (type = page` and
    `(type in (page` were the missing parenthesis, and `label = foo(-1)` and
    `type = and created > startOfMonth(-1)` were `Could not parse cql : `."""
    opens = []
    for at, (kind, text) in enumerate(tokens):
        if (kind, text) == ("PUNCT", "("):
            opens.append(at)
        elif (kind, text) == ("PUNCT", ")"):
            if opens:
                opens.pop()
        elif (
            kind == "WORD"
            and text.lower() not in _CQL_KEYWORDS
            and at + 1 < len(tokens)
            and tokens[at + 1] == ("PUNCT", "(")
        ):
            try:
                name, args, _ = _cql_function_call(tokens, at)
            except _CQLFunctionError:
                return errors_atlassian.cql_not_parsed()
            if any(k == "NUMBER" and t.startswith("-") for k, t in args):
                return errors_atlassian.cql_not_parsed()
            if (
                name in _CQL_FUNCTIONS
                and not (name == "recentlyViewedContent" and at and tokens[at - 1][0] == "OP")
                and _cql_function_arity(name, args)
            ):
                return errors_atlassian.cql_not_parsed()
            if name != "recentlyViewedContent" and at and tokens[at - 1][1].lower() == "in":
                return errors_atlassian.cql_not_parsed()
    if opens and ("PUNCT", ")") in tokens[opens[0] :]:
        return errors_atlassian.cql_not_parsed()
    return None


def _cql_refusal(tokens: list[tuple[str, str]]):
    """The 400 real answers a CQL it cannot read with, or None for one this server reads, by where
    the reading stops: ``errors.atlassian.cql_not_parsed`` at no clause at all, a token no clause
    takes, a `not` anywhere but straight after `and`, `order by` with no clause before it, a list
    that is empty or ends in a comma, and anything left after `order by`; ``cql_expecting_value`` at
    an operator followed by nothing or by a token that is no value, and at an `in` list never
    closed; ``cql_missing_closing_parenthesis`` at a `(` never closed, a value, an `in` list or a
    clause missing inside it included (a `(` never closed with a `)` after it is
    :func:`_cql_grammar_refusal`'s); a `)` where a value goes is ``cql_expecting_value`` without
    ` but got ')'` where it closes a group, and with it where it closes none; and
    ``cql_unrecognised_clause`` at words or quoted values left after a whole query. A function call
    real does not have is ``cql_unknown_function`` at its place among those faults, read from the
    left and named with its arguments as sent, and `recentlyViewedContent`, the one function real
    takes in place of an `in` list, is read as the list. Each one's docstring gives the queries that
    answered it. A reserved word where a value goes, a function's argument included, is
    ``errors.atlassian.cql_reserved_keyword`` at its place among those faults: it answers any fault
    read after it but ``cql_not_parsed``, and a `(` before it that is never closed is the missing
    parenthesis. Where a reserved word is a clause's whole value outside an `in` list, what follows
    it decides whether it is that value (see :func:`value` and :func:`clause_starts`). A field CQL
    does not have is ``errors.atlassian.cql_unknown_field`` with up to five suggestions in the order
    real offers them, a field with no operator ``errors.atlassian.cql_expecting_operator`` naming
    the operators it takes, an operator a field does not take
    ``errors.atlassian.cql_operator_not_supported`` naming the operator as sent and the operators
    the field takes, and a bare number or date after `~` or `!~` ``cql_expecting_value`` with the
    value as sent. Each of these is placed among those faults as a reserved word is, a field's at
    the field, an operator's after the value and a number's or a date's at the value, and the one
    furthest left of them and the reserved word answers. ``cql_not_parsed`` answers wherever it is
    read, a value no shape reads included: a word, a quoted value that is no date, an empty one
    included, or a date that is no calendar date, after a comparator on any field CQL has or after
    `=` or `!=` on one that takes no word. Measured on Confluence Cloud on 2026-11-13:
    `foo = x and space.key ~ x` answered the unknown field and `space.key ~ x and foo = x` the
    operator, `foo = select` the unknown field and `space.key ~ select` the reserved word, `foo =`
    the unknown field, and `foo = x and created > "x"`, `title and created > "x"` and
    `created > 20260910 and created > 2026-02-30` `Could not parse cql : `. A
    `recentlyViewedContent` straight after an operator is
    ``errors.atlassian.cql_function_returns_no_single_value`` at the call, placed among those faults
    as a reserved word is and before its arguments are read. Measured on Confluence Cloud on
    2026-11-25: `type = recentlyViewedContent()`, `type = recentlyViewedContent(5) and bogus = x`
    and `type = currentSpace() and type = recentlyViewedContent(5)` answered it, where
    `bogus = x and type = recentlyViewedContent(5)` answered the unknown field and
    `type = recentlyViewedContent(-1)` `Could not parse cql : `. A query read to its end with none
    of these is ``cql_not_parsed`` when a `space.key` value holds a single quote. A value real
    refuses for another reason, an escaped end quote included, is :func:`_cql_cannot_run`'s."""
    at = 0
    recorded = None  # (place, refusal) of the first fault recorded, the furthest left
    groups: list[int] = []  # the place of each group's `(` not yet closed, outermost first

    def peek(offset=0):
        return tokens[at + offset] if at + offset < len(tokens) else (None, None)

    def keyword(word, offset=0):
        kind, text = peek(offset)
        return kind == "WORD" and text.lower() == word

    def clause_starts(pos):
        """Whether the tokens at `pos` start a clause: a group, or a field CQL does not reserve
        and an operator (`type = page`, `type in (page)`, `type not in (page)`)."""
        kind, text = tokens[pos] if pos < len(tokens) else (None, None)
        if (kind, text) == ("PUNCT", "("):
            return True
        if kind != "WORD" or text.lower() in _CQL_KEYWORDS:
            return False
        kind, text = tokens[pos + 1] if pos + 1 < len(tokens) else (None, None)
        if kind == "OP" or (kind == "WORD" and text.lower() == "in"):
            return True
        if kind == "WORD" and text.lower() == "not":
            kind, text = tokens[pos + 2] if pos + 2 < len(tokens) else (None, None)
            return kind == "WORD" and text.lower() == "in"
        return False

    class _Stop(Exception):
        def __init__(self, refusal, final=False, place=None):
            self.refusal = refusal
            self.final = final  # `cql_not_parsed`, which no recorded fault before it answers
            self.place = place  # the outermost `(` a missing parenthesis is read at

    def not_parsed():
        return _Stop(errors_atlassian.cql_not_parsed(), final=True)

    def missing_parenthesis():
        return _Stop(errors_atlassian.cql_missing_closing_parenthesis(), place=groups[0])

    def record(place, refusal):
        nonlocal recorded
        if recorded is None:
            recorded = (place, refusal)

    def value(operator, field, in_list=False):
        nonlocal at
        kind, text = peek()
        if kind is None:
            # A value missing inside a group never closed is the missing parenthesis, not the
            # missing value: `(type = page and type =`, `(type = and type = page` and
            # `(type = page and title ~` (Confluence Cloud, 2026-11-05).
            if groups:
                raise missing_parenthesis()
            raise _Stop(errors_atlassian.cql_expecting_value(operator, field))
        if kind == "NUMBER" and text.startswith("-"):  # `id = -1`, `created > -1d`
            raise not_parsed()
        if kind in ("NUMBER", "DATE") and operator in ("~", "!~"):
            # A number or a date is no value for `~` or `!~`: real answered `title ~ 10.5`,
            # `title ~ 5.`, `title ~ .5`, `title ~ 10`, `title !~ 10` and `title !~ 10.5` with this
            # refusal naming the number (Confluence Cloud, 2026-11-06 and 2026-11-07).
            record(at, errors_atlassian.cql_expecting_value(operator, field, text))
        if kind not in _CQL_VALUES:
            # A `)` closing a group on a missing value is refused without ` but got ')'`; one
            # closing no group, `type = )` and `(type = page) and type = )`, keeps it (Confluence
            # Cloud, 2026-11-05 and 2026-11-07).
            got = None if text == ")" and groups else text
            raise _Stop(errors_atlassian.cql_expecting_value(operator, field, got))
        if kind == "WORD" and text.lower() in _CQL_KEYWORDS:
            # `and` or `or` before a clause, or `and` before one `not` and a clause, is the
            # conjunction and the value is missing, and `order` before `by` starts `order by` and
            # the value is missing too: both name no token after the operator (Confluence Cloud,
            # 2026-10-31). Any other reserved word before a clause leaves the query unparsed, as a
            # stray `)` after it does. Otherwise the word is the reserved value: recorded with its
            # place, and read on as the value.
            if not in_list:
                clause_at = at + 2 if text.lower() == "and" and keyword("not", 1) else at + 1
                if text.lower() in ("and", "or") and clause_starts(clause_at):
                    if groups:
                        raise missing_parenthesis()
                    raise _Stop(errors_atlassian.cql_expecting_value(operator, field))
                if text.lower() == "order" and keyword("by", 1):
                    raise _Stop(errors_atlassian.cql_expecting_value(operator, field))
                if clause_starts(at + 1):
                    raise not_parsed()
            record(at, errors_atlassian.cql_reserved_keyword(text))
        at += 1
        if peek() == ("PUNCT", "("):  # a function: now("-1d"), currentUser()
            try:
                name, args, after = _cql_function_call(tokens, at - 1)
            except _CQLFunctionError:
                raise not_parsed()
            if name not in _CQL_FUNCTIONS:
                # Real names the call as sent, arguments and all, joined by a comma with no
                # space, a quoted one with its quotes (Confluence Cloud, 2026-11-05).
                call = f"{name}({','.join(text for _, text in args)})"
                raise _Stop(errors_atlassian.cql_unknown_function(call))
            if name == "recentlyViewedContent" and tokens[at - 2][0] == "OP":
                record(at - 1, errors_atlassian.cql_function_returns_no_single_value(name))
            # `now(select)`: the arguments follow the `(`, one comma between each two.
            for i, (arg_kind, arg_text) in enumerate(args):
                if arg_kind == "WORD" and arg_text.lower() in _CQL_KEYWORDS:
                    record(at + 1 + 2 * i, errors_atlassian.cql_reserved_keyword(arg_text))
            at = after
            return kind, text, True
        return kind, text, False

    def structural(field, operator, info, read):
        """Raise the `_Stop` real answers the clause `field` under `operator` with the value
        `read` as ``(kind, text, is_function)``, or record an operator the field does not take,
        after the value; `info` is the field's ``_CQL_FIELD_INFO`` entry, None for a field
        :func:`clause` has recorded as unknown."""
        kind, text, is_function = read
        if info is None:
            return
        ops, listing, shape = info
        refusal = errors_atlassian.cql_operator_not_supported(operator, field, listing)
        if operator in ("~", "!~"):
            if "~" not in ops:
                record(at, refusal)
            return
        if not is_function and (
            (kind in ("WORD", "QUOTED") and not _cql_value_is_date(kind, text))
            or (kind == "DATE" and not _cql_is_date_text(text))
        ):
            if operator in (">", ">=", "<", "<=") or shape != "string":
                raise not_parsed()
            return
        # The operator refusal, unless the field takes the value's shape.
        if kind == "NUMBER":
            shapes = ("number",)
        elif is_function and kind != "DATE":
            shapes = ("date", "number")
        else:
            shapes = ("date",)
        if operator in ("=", "!="):
            shapes += ("string",)
        if shape not in shapes:
            record(at, refusal)

    def structural_list(field, operator, info):
        """Record an operator the field does not list, after the list, for the clause `field`
        under `in` or `not in`; `info` is as :func:`structural` reads it. A list's values carry
        no shape rule of their own."""
        if info is not None and "in" not in info[0]:
            record(at, errors_atlassian.cql_operator_not_supported(operator, field, info[1]))

    def clause():
        """A clause that is not a group: :func:`sequence` reads the groups."""
        nonlocal at
        kind, field = peek()
        if kind != "WORD" or field.lower() in _CQL_KEYWORDS:
            # A clause missing inside a group never closed is the missing parenthesis, not the
            # missing clause: `type = page and (` and `(type = page or` answered
            # `Missing closing parenthesis near field (()`, and a fault recorded ahead of the
            # group — an unknown field, a reserved word, a function that returns no single value —
            # answers instead (Confluence Cloud, 2026-11-25, 2026-11-26 and 2026-11-28).
            if kind is None and groups:
                raise missing_parenthesis()
            raise not_parsed()
        info = _CQL_FIELD_INFO.get(field.lower())
        if info is None:
            record(at, errors_atlassian.cql_unknown_field(field, _cql_suggest(field)))
        field_at = at
        at += 1
        negated = keyword("not") and keyword("in", 1)
        if negated or keyword("in"):
            operator = "".join(text for _, text in tokens[at : at + 1 + negated])
            at += 1 + negated
            if peek()[0] == "WORD" and peek(1) == ("PUNCT", "("):
                # a function in place of the list: `id in recentlyViewedContent(5)`
                value(operator, field)
                structural_list(field, operator, info)
                return
            if peek() != ("PUNCT", "("):
                after, got = peek()
                if after is None and groups:
                    raise missing_parenthesis()
                if got == ")" and groups:
                    got = None
                raise _Stop(errors_atlassian.cql_expecting_value(operator, field, got))
            at += 1
            # An `in` list never closed inside a group never closed is the missing parenthesis too:
            # `(type in (page`, `(type in (` and `(type in (page,` (Confluence Cloud, 2026-11-07).
            while True:
                if peek()[0] is None:
                    if groups:
                        raise missing_parenthesis()
                    raise _Stop(errors_atlassian.cql_expecting_value(operator, field, "("))
                if peek()[0] not in _CQL_VALUES:
                    raise not_parsed()
                value(operator, field, in_list=True)
                if peek() != ("PUNCT", ","):
                    break
                at += 1
            if peek()[0] is None:
                if groups:
                    raise missing_parenthesis()
                raise _Stop(errors_atlassian.cql_expecting_value(operator, field, "("))
            if peek() != ("PUNCT", ")"):
                raise not_parsed()
            at += 1
            structural_list(field, operator, info)
            return
        if peek()[0] != "OP":
            # A field and no operator: refused on real with a message of its own, naming the
            # field or, where CQL has no such field, the unknown field, and read on from the
            # token after the field. A call in place of a clause, and `is` in place of an
            # operator, are unparsed instead: a bare `currentUser()` and `title is null` are both
            # `Could not parse cql : `.
            if peek() == ("PUNCT", "(") or (
                peek()[0] == "WORD" and peek()[1].lower() in ("is", "isnull")
            ):
                raise not_parsed()
            if info is not None:
                record(field_at, errors_atlassian.cql_expecting_operator(field, info[1]))
            return
        operator = peek()[1]
        at += 1
        structural(field, operator, info, value(operator, field))

    def sequence():
        """Clauses joined by `and` and `or`, any of them inside groups, read in one loop (the depths
        real reads: :func:`_cql_parse`)."""
        nonlocal at
        while True:
            while peek() == ("PUNCT", "("):
                groups.append(at)
                at += 1
            clause()
            while not (keyword("and") or keyword("or")):
                if not groups:
                    return
                if peek() != ("PUNCT", ")"):
                    raise missing_parenthesis()
                groups.pop()
                at += 1
            conjunction = peek()[1].lower()
            at += 1
            if conjunction == "and" and keyword("not"):
                at += 1

    try:
        if not tokens:
            raise not_parsed()
        sequence()
        rest = tokens[at:]
        if rest and not (keyword("order") and keyword("by", 1)):
            if all(kind in ("WORD", "QUOTED") for kind, _ in rest) and not any(
                text.lower() in _CQL_KEYWORDS for _, text in rest
            ):
                raise _Stop(
                    errors_atlassian.cql_unrecognised_clause("".join(text for _, text in rest))
                )
            raise not_parsed()
        if rest:
            at += 2
            while True:
                kind, text = peek()
                if kind != "WORD" or text.lower() in _CQL_KEYWORDS:
                    raise not_parsed()
                # `order by` takes a field it orders by: `type = page order by bogus` answered
                # `Could not parse cql : `, where `type = page order by title` ran (Confluence
                # Cloud, 2026-11-25 and 2026-11-26), and `_CQL_UNORDERED_FIELDS` holds the fields
                # it does not order by.
                if text.lower() not in _CQL_FIELD_INFO or text.lower() in _CQL_UNORDERED_FIELDS:
                    raise not_parsed()
                at += 1
                if keyword("asc") or keyword("desc"):
                    at += 1
                if peek() != ("PUNCT", ","):
                    break
                at += 1
            if at < len(tokens):
                raise not_parsed()
    except _Stop as stop:
        # Measured on Confluence Cloud: `label = and and type` answered the reserved word
        # (2026-11-04), and so did `label = select and type =`, `label = select and label = foo()`
        # and `label = select and (type = page`, where `(label = select` and
        # `(label = select and (type = page` answered the missing parenthesis and
        # `label = select and type = -1` `Could not parse cql : ` (2026-11-05).
        if (
            recorded is not None
            and not stop.final
            and (stop.place is None or recorded[0] < stop.place)
        ):
            return recorded[1]
        return stop.refusal
    if recorded is not None:
        return recorded[1]
    # After the rest of the reading: `space.key = "a'b" b` answered `Unrecognised clause at : b`,
    # `(space.key = "a'b"` the missing parenthesis and `space.key = "a'b" and title~` the value
    # `title~` is missing (Confluence Cloud, 2026-10-30).
    if _cql_space_key_holds_quote(tokens):
        return errors_atlassian.cql_not_parsed()
    return None


def _cql_clauses(tokens: list[tuple[str, str]]):
    """Each clause of a query :func:`_cql_refusal` reads to its end, as ``(field, operator,
    values)``: the field in lower case, the operator as sent or as `in` or `not in`, and each value
    as ``(at, kind, text, call)``, ``at`` its place, and ``call`` the ``(name, args)`` of a
    function value or None. A function in place of an `in` list gives no value."""
    at = 0
    while at < len(tokens):
        kind, field = tokens[at]
        after = [text.lower() for _, text in tokens[at + 1 : at + 3]]
        if kind != "WORD" or field.lower() in _CQL_KEYWORDS or not after:
            at += 1
            continue
        if tokens[at + 1][0] == "OP":
            operator, at = tokens[at + 1][1], at + 2
        elif after[0] == "in":
            operator, at = "in", at + 2
        elif after == ["not", "in"]:
            operator, at = "not in", at + 3
        else:
            at += 1
            continue
        listed = operator in ("in", "not in")
        if listed and tokens[at] != ("PUNCT", "("):
            yield field.lower(), operator, []
            _, _, at = _cql_function_call(tokens, at)
            continue
        at += listed
        values = []
        while True:
            kind, text = tokens[at]
            if at + 1 < len(tokens) and tokens[at + 1] == ("PUNCT", "("):
                name, args, after_call = _cql_function_call(tokens, at)
                values.append((at, kind, text, (name, args)))
                at = after_call
            else:
                values.append((at, kind, text, None))
                at += 1
            if not listed or tokens[at] != ("PUNCT", ","):
                break
            at += 1
        yield field.lower(), operator, values
        at += listed


# The time zone real names a date function in when it refuses a value: the one site measured
# keeps Asia/Seoul, and this server carries no site time zone, so the refusal names the moment in
# that zone. Whether the site's setting or the caller's profile picks the zone was not measured,
# nor whether a date clause that is not refused is read in that zone too (Confluence Cloud,
# 2026-11-24).
_CQL_NAMED_VALUE_TZ = timezone(timedelta(hours=9))


def _cql_named_value(kind: str, text: str, call, current_user: str | None, now: datetime):
    """A value as real names it in a refusal: a quoted value without its quotes, a word or a number
    as sent, `currentUser()` the caller as :func:`_cql_function_value` reads it, `currentContent()`
    `0`, and a date function the minute of :func:`_cql_date_function_moment`, as `yyyy-MM-dd HH:mm`
    in the site's time zone (:data:`_CQL_NAMED_VALUE_TZ`). Real named `currentContent()` `0`,
    `currentUser()` the caller's account id and a date function as `yyyy-MM-dd HH:mm` (Confluence
    Cloud, 2026-11-24). `recentlyViewedContent` gives None: real refused
    `type = recentlyViewedContent(5)` as no function that returns a single value, which
    :func:`_cql_refusal` answers before a value is named. In an `in` list that refusal does not
    apply, and the call stands for the ids it gives: on an account that had viewed one page, real
    answered `type in (recentlyViewedContent(5))` with `Unsupported value for type` naming that
    page's id, and `type in (recentlyViewedContent(5, 1))`, which gives no id, with 200 and no
    results (Confluence Cloud, 2026-11-28). This server keeps no recently viewed content, so the
    call gives no id here and no value is named for the field to refuse. A date function
    :func:`_cql_apply_offset` fails on gives None too, as :func:`_cql_cannot_run` answers that
    failure where the call stands. One whose moment the search refuses
    (:func:`_cql_searched_instant`) is named all the same, in :func:`_cql_date`'s calendar: real
    named `type = now("3000000d")` `10240-09-03 01:35` and `type = now("-3000000d")`
    `-6187-03-26 01:35` (Confluence Cloud, 2026-12-13)."""
    if call is None:
        return _cql_unquote(kind, text)
    name, args = call
    if name == "currentContent":
        return "0"
    if name in _CQL_DATE_FUNCTIONS:
        moment, failure = _cql_date_function_moment(
            name, args, now.astimezone(_CQL_NAMED_VALUE_TZ), _CQL_NAMED_VALUE_TZ
        )
        if failure is not None:
            return None
        shift = int(_CQL_NAMED_VALUE_TZ.utcoffset(None).total_seconds())
        days, time = divmod(moment + shift, 86_400)
        year, month, day = _cql_date(days)
        return f"{year:04}-{month:02}-{day:02} {time // 3600:02}:{time // 60 % 60:02}"
    if name == "recentlyViewedContent":
        return None
    return _cql_function_value(name, args, current_user)


def _cql_value_fault(field: str, operator: str, named: str):
    """The 400 real answers a value its field does not take, named as :func:`_cql_named_value` names
    it, or None for one it takes: ``errors.atlassian.cql_unsupported_type_value`` for a `type` value
    outside ``errors.atlassian.CQL_TYPE_VALUES``; ``cql_content_id_not_parsed`` for an `ancestor`,
    `container`, `content`, `id` or `parent` value that does not start with `att` and
    :func:`_parse_long` does not read; ``cql_filesize_out_of_range`` for a `filesize` value
    :func:`_parse_long` does not read; and ``cql_user_operator_not_supported`` for any value under
    `user ~` or `user !~`. Real answered a 500 for a bare date on `type` and on those five fields,
    an empty value on those five fields, `id = attx`, and `parent in` and `parent not in` whatever
    the value, which are left standing here. Measured over the grid behind `_CQL_FIELD_INFO`, and on
    Confluence Cloud on 2026-11-24: `type = Page` and `Type = Page` named `Page`,
    `type in (page, Page, Blogpost)` named `Page`, `id = 05`, `id = 0`, `id = "5"`, `id = att5` and
    `id in (1, att5)` answered 200 where `id = 9223372036854775808` and `id = 1.5` were refused,
    `filesize = 1.5`, `filesize = .5` and `filesize = 9223372036854775808` named the number where
    `filesize = 05` answered 200, and `USER ~ x` and `FILESIZE = currentUser()` named the field in
    lower case."""
    if field == "type":
        if named not in errors_atlassian.CQL_TYPE_VALUES:
            return errors_atlassian.cql_unsupported_type_value(named)
    elif field in ("ancestor", "container", "content", "id", "parent"):
        if not named.startswith("att") and _parse_long(named) is None:
            return errors_atlassian.cql_content_id_not_parsed()
    elif field == "filesize":
        if _parse_long(named) is None:
            return errors_atlassian.cql_filesize_out_of_range(named)
    elif field == "user" and operator in ("~", "!~"):
        return errors_atlassian.cql_user_operator_not_supported()
    return None


# The clauses the search service behind the route refuses with the cursor's 400
# (``errors.atlassian.search_cursor_refused``), by field and operator, each with the values it
# refused: `""` an empty quoted value, `date` a bare date, `word` and `quoted` any other word or
# quoted value, and a function by its name. Measured over the grid behind `_CQL_FIELD_INFO`, whose
# values were `x`, `"x"`, `1`, `2026-01-01`, `"2026-01-01"`, `""`, `now("-1d")` and
# `currentUser()`; on Confluence Cloud on 2026-11-24 `space ~ currentContent()` and `label = ""`
# answered 200.
_CQL_SEARCH_REFUSES = {
    **{
        (field, "!="): {'""'}
        for field in (
            "approvalstatus",
            "embeddedproduct",
            "fileextension",
            "generatedby",
            "jsdcategoryid",
            "jsdfeaturedincategoryid",
            "label",
            "pagestatus",
            "publiclinkstatus",
            "space.category",
            "subtype",
            "title",
        )
    },
    ("mediatype.description", "!="): {'""', "date"},
    **{(field, "="): {'""'} for field in ("jsdcategoryid", "jsdfeaturedincategoryid", "title")},
    **{
        (field, operator): {"now", "currentUser"}
        for field in ("mediatype.description", "space", "space.title")
        for operator in ("~", "!~")
    },
    ("sitesearch", "!~"): {"word", "quoted", '""', "now", "currentUser"},
}


def _cql_search_refuses(field: str, operator: str, kind: str, text: str, call) -> bool:
    """Whether `_CQL_SEARCH_REFUSES` holds the clause `field` under `operator` with the value
    ``(kind, text, call)`` as :func:`_cql_clauses` gives it."""
    if call is not None:
        shape = call[0]
    elif kind == "QUOTED":
        shape = '""' if len(text) == 2 else "quoted"
    else:
        shape = kind.lower()
    return shape in _CQL_SEARCH_REFUSES.get((field, operator), ())


def _cql_cannot_run(
    tokens: list[tuple[str, str]], current_user: str | None, now: datetime, trace: str = ""
):
    """The refusal real answers a CQL it reads but cannot run, or None for one it runs, after
    :func:`_cql_refusal` and before :func:`_cql_search_after`: a function that cannot run, among
    them a date function whose relative date :func:`_cql_apply_offset` fails on, an escaped end
    quote (``errors.atlassian.cql_escaped_end_quote``) and a value its field does not take
    (:func:`_cql_value_fault`), the first of them from the left, and with none of them the cursor's
    400 for a date function whose moment the search refuses (:func:`_cql_searched_instant`) or a
    clause the search service refuses (`_CQL_SEARCH_REFUSES`). Where those fall against the 400s
    before them, :func:`_cql_refusal`'s, was not measured. A function value is named for
    ``current_user`` at ``now`` (:func:`_cql_named_value`). With an even number of backslashes
    before a quote, `_CQL_TOKEN` reads them in pairs and the quote closes the value; with an odd
    number the quote is escaped, and where no later quote closes the value the token ends at it all
    the same. Each of those tokens ends in a backslash and its quote, an escaped end quote. A value
    that is such a token, or a function that cannot run, answers that and not its field's refusal.
    Measured on Confluence Cloud on 2026-10-31 and 2026-11-04:
    `space = currentSpace() or created > now("x")` was answered with the first of the two, and
    either beside `title ~ "a\\"` with the first of the two in the CQL, and the cursor's 400 came
    after a function that cannot run and after an escaped end quote. On 2026-11-24
    `id=abc and created > now("x")`, `id = abc and title ~ "a\\"`, `type=Page and id=abc` and
    `user ~ x and type = Page` each answered the refusal of its first clause, and so did each with
    its two clauses the other way round, where `title = "" and type=Page`,
    `title = "" and created > now("x")` and `siteSearch !~ x and id = abc` answered the refusal of
    the second. On 2026-12-13 `created > now("2147483647y") and id = abc`,
    `created > now("1x") and id = abc` and `created > now("") and id = abc` each answered the
    failure of its first clause, and each with its two clauses the other way round, and
    `id = abc and created > now("300000000y")` and `created > now("3000000d") and id = abc`, the
    refusal of `id = abc`."""
    faults = []
    refused = False
    for at, (kind, text) in enumerate(tokens):
        if (
            kind == "WORD"
            and text.lower() not in _CQL_KEYWORDS
            and at + 1 < len(tokens)
            and tokens[at + 1] == ("PUNCT", "(")
        ):
            try:
                name, args, _ = _cql_function_call(tokens, at)
            except _CQLFunctionError:
                continue
            if name in _CQL_FUNCTIONS:
                fault = _cql_function_cannot_run(name, args, trace)
                if fault is None and name in _CQL_DATE_FUNCTIONS and args:
                    moment, fault = _cql_date_function_moment(name, args, now)
                    refused = refused or fault is None and _cql_searched_instant(moment) is None
                if fault is not None:
                    faults.append((at, fault))
        elif kind == "QUOTED" and text[-2] == "\\":
            faults.append((at, errors_atlassian.cql_escaped_end_quote(text)))
    faulted = {at for at, _ in faults}
    clauses = list(_cql_clauses(tokens))
    for field, operator, values in clauses:
        for at, kind, text, call in values:
            if at in faulted:
                continue
            named = _cql_named_value(kind, text, call, current_user, now)
            fault = None if named is None else _cql_value_fault(field, operator, named)
            if fault is not None:
                faults.append((at, fault))
    if faults:
        return min(faults, key=lambda fault: fault[0])[1]
    if refused:
        return errors_atlassian.search_cursor_refused()
    for field, operator, values in clauses:
        if any(_cql_search_refuses(field, operator, *value[1:]) for value in values):
            return errors_atlassian.search_cursor_refused()
    return None


def _cql_order_failure(tokens: list[tuple[str, str]]):
    """The failure real answers `order by` a field it cannot order by with, or None: a 500 for the
    first field of :data:`_CQL_ORDER_NOT_BUILT` and a 501 for `space`, in any case, wherever it
    stands in the order: `type = page order by title desc, Space ASC` answered the 501 and
    `type = page order by title, approvalstatus` the 500 (Confluence Cloud, 2026-12-21). It is read
    after :func:`_cql_refusal`, as `bogus = x order by space` answered the unknown field (Confluence
    Cloud, 2026-11-28), and here after :func:`_cql_cannot_run` too, which was not measured."""
    words = [text.lower() if kind == "WORD" else None for kind, text in tokens]
    for at in range(len(words) - 1):
        if words[at : at + 2] == ["order", "by"]:
            for field in words[at + 2 :]:
                if field in _CQL_ORDER_NOT_BUILT:
                    return errors_atlassian.cql_order_not_built(*_CQL_ORDER_NOT_BUILT[field])
                if field == "space":
                    return errors_atlassian.cql_order_not_supported(field)
    return None


class _CQLParseError(Exception):
    """A token shape the boolean reader below does not cover; the caller falls back to the
    clause readers in :func:`confluence_cql_search` rather than failing the request."""


class _CQLRefusal(Exception):
    """A value `_cql_parse` reads that real refuses with a 400 of its own; the route raises the
    refusal instead of falling back to the clause readers."""

    def __init__(self, refusal: HTTPException) -> None:
        self.refusal = refusal


_CQL_DATE_FIELDS = frozenset(("created", "lastmodified"))
_CQL_PERSON_FIELDS = frozenset(("creator", "contributor"))
_CQL_COMPARISON_OPS = frozenset(("<", "<=", ">", ">=", "="))
_CQL_DATE = re.compile(r"([0-9]{4})[-/]([0-9]{2})[-/]([0-9]{2})")
_CQL_DATETIME = re.compile(
    r"([0-9]{4})[-/]([0-9]{2})[-/]([0-9]{2}) ([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?"
)


def _cql_add_months(moment: datetime, months: int) -> datetime:
    """A calendar month added to `moment`, clamping the day to the last day of the target month
    when the day does not exist there (31 March minus one month is the last day of February)."""
    index = moment.month - 1 + months
    year = moment.year + index // 12
    month = index % 12 + 1
    if month == 12:
        last = 31
    else:
        last = (datetime(year, month + 1, 1, tzinfo=timezone.utc) - timedelta(days=1)).day
    return moment.replace(year=year, month=month, day=min(moment.day, last))


# The days from 0001-01-01 to 1970-01-01, as `datetime.toordinal` counts them.
_CQL_EPOCH_ORDINAL = datetime(1970, 1, 1).toordinal()


def _cql_days(year: int, month: int, day: int) -> int:
    """The days from 1970-01-01 to a date of the proleptic Gregorian calendar, with a year 0 before
    year 1, for any year: whole cycles of 400 years, 146,097 days, move it into the years
    `datetime` holds."""
    cycles, year = divmod(year - 1, 400)
    return cycles * 146_097 + datetime(year + 1, month, day).toordinal() - _CQL_EPOCH_ORDINAL


def _cql_date(days: int) -> tuple[int, int, int]:
    """The inverse of :func:`_cql_days`: the date ``days`` after 1970-01-01 as
    ``(year, month, day)``."""
    cycles, ordinal = divmod(days + _CQL_EPOCH_ORDINAL - 1, 146_097)
    date = datetime.fromordinal(ordinal + 1)
    return date.year + cycles * 400, date.month, date.day


# 1 January 1904 of the Julian calendar in days from 1970-01-01: it fell on 14 January 1904 of
# the Gregorian one.
_CQL_JULIAN_1904 = datetime(1904, 1, 14).toordinal() - _CQL_EPOCH_ORDINAL


def _cql_julian_date(days: int) -> tuple[int, int, int]:
    """The Julian calendar's ``(year, month, day)`` for ``days`` from 1970-01-01, with a year 0
    before year 1. Its leap years come every 4 years, 1,461 days, as the Gregorian calendar's do
    from 1904 to 1907, so the date is counted in those four years."""
    cycles, rest = divmod(days - _CQL_JULIAN_1904, 1461)
    date = datetime(1904, 1, 1) + timedelta(days=rest)
    return date.year + cycles * 4, date.month, date.day


# 15 October 1582, the first day of the Gregorian calendar, in days from 1970-01-01.
_CQL_GREGORIAN_START = _cql_days(1582, 10, 15)


def _cql_searched_instant(moment: int) -> int | None:
    """The instant real's search compares a date function's ``moment`` with, both in seconds from
    1970-01-01, or None where the search refuses it. Real writes the moment's date in UTC as
    `java.util.GregorianCalendar` does, Julian before :data:`_CQL_GREGORIAN_START` and with the
    year of its era for its year, and the search reads that date back, refusing a year past 9999
    and a 29 February the Gregorian calendar lacks in that year.

    On Confluence Cloud on 2026-12-13, a `created` clause ran with `now(x)` for `x` a number of
    hours that reached 9999-12-31 23:35 UTC and was refused for one that reached 10000-01-01 01:35
    UTC; it ran for 1 January 9999 BC 00:37 UTC of the Julian calendar and was refused an hour
    earlier. `created > now("-1500000d")`, about 2081 BC, matched no page where
    `created < now("-1500000d")` matched every one, and `"-800000d"`, about 165 BC, the other way
    round. On 2026-12-01 `"3000000d"`, `"2147483647h"` and `"-2147483648d"` were refused.

    On 2026-12-22, `now(x)` for `x` a number of days that reached 29 February of the Julian calendar
    was refused in 2081, 2025, 5 and 1 BC and in AD 1400 and 1500, and ran in AD 4 and 1200, whose
    years are leap years of the Gregorian calendar too. The day before and the day after each of
    the eight ran."""
    days, time = divmod(moment, 86_400)
    if days < _CQL_GREGORIAN_START:
        year, month, day = _cql_julian_date(days)
    else:
        year, month, day = _cql_date(days)
    year = year if year > 0 else 1 - year
    if year > 9999 or (month, day) == (2, 29) and not calendar.isleap(year):
        return None
    return _cql_days(year, month, day) * 86_400 + time


# The first and last years of Joda-Time's ISO chronology, which real moves a date function's
# moment in.
_CQL_YEARS = (-292_275_054, 292_278_993)


def _cql_apply_offset(
    moment: int, tz: timezone, amount: int, unit: str
) -> tuple[int, errors_atlassian.AtlassianError | None]:
    """A relative-date offset applied to ``moment``, in seconds from 1970-01-01, and the 500 real
    fails with where it cannot apply it, or None. Weeks, days, hours and minutes are durations;
    months and years are calendar steps in ``tz``, in :func:`_cql_days`'s calendar, which keep the
    day of the month and take the last day of a month that lacks it. Years fail with
    :func:`backlot.errors.atlassian.cql_date_overflow` where the year and the years added sum past a
    Java `int`, which a negative number of years never does, and otherwise with
    :func:`backlot.errors.atlassian.cql_relative_date_failed` where they reach a year outside
    :data:`_CQL_YEARS`.

    On Confluence Cloud `created > now("2147483647y")` failed with the overflow naming
    `2026 + 2147483647` (2026-12-01), and on 2026-12-13 `created > now(x)` failed with the other for
    `"292276968y"`, `"-292277081y"`, `"300000000y"` and `"-2147483648y"`, where `"-292277080y"` and
    `"292276967y"`, which reach the first and the last of those years, were the search's to
    refuse. On 2027-01-01 the last two were `"-292277081y"` and `"292276966y"`."""
    if unit not in ("M", "y"):
        return moment + amount * _CQL_UNIT_SECONDS[unit], None
    shift = int(tz.utcoffset(None).total_seconds())
    days, time = divmod(moment + shift, 86_400)
    year, month, day = _cql_date(days)
    if unit == "y":
        if year + amount > JAVA_INT[1]:
            return moment, errors_atlassian.cql_date_overflow(year, amount)
        if not _CQL_YEARS[0] <= year + amount <= _CQL_YEARS[1]:
            return moment, errors_atlassian.cql_relative_date_failed()
    year, month = divmod(year * 12 + month - 1 + (amount if unit == "M" else amount * 12), 12)
    month += 1
    last = 29 if month == 2 and calendar.isleap(year) else calendar.mdays[month]
    return _cql_days(year, month, min(day, last)) * 86_400 + time - shift, None


def _cql_date_function_moment(
    name: str, args: list[tuple[str, str]], now: datetime, tz: timezone = timezone.utc
) -> tuple[int, errors_atlassian.AtlassianError | None]:
    """The moment a call of the date function ``name`` with ``args`` reads at ``now``, in seconds
    from 1970-01-01, its calendar in ``tz``: `now` itself, the start of its day, week, month or
    year, or the start of the next day, week, month or year, moved by the relative date in its one
    quoted argument, if any; and the failure of :func:`_cql_apply_offset` where it gives one, or
    None. :func:`_cql_cannot_run` refuses an argument that is no relative date, and answers the
    failure, before the search reads the moment. `endOfMonth()` is the start of the next month, not
    its last minute: real named it `2026-12-01 00:00` for November (Confluence Cloud, 2026-11-24),
    and on 2026-11-25 and 2026-11-26 `endOfDay()` `2026-11-27 00:00`, `endOfWeek()`
    `2026-11-30 00:00`, a Monday, and `endOfYear()` `2027-01-01 00:00`."""
    base = now
    if name == "startOfYear":
        base = datetime(now.year, 1, 1, tzinfo=tz)
    elif name == "startOfMonth":
        base = datetime(now.year, now.month, 1, tzinfo=tz)
    elif name == "startOfDay":
        base = datetime(now.year, now.month, now.day, tzinfo=tz)
    elif name == "startOfWeek":
        base = datetime(now.year, now.month, now.day, tzinfo=tz) - timedelta(days=now.weekday())
    elif name == "endOfDay":
        base = datetime(now.year, now.month, now.day, tzinfo=tz) + timedelta(days=1)
    elif name == "endOfWeek":
        base = datetime(now.year, now.month, now.day, tzinfo=tz) + timedelta(days=7 - now.weekday())
    elif name == "endOfMonth":
        base = _cql_add_months(datetime(now.year, now.month, 1, tzinfo=tz), 1)
    elif name == "endOfYear":
        base = datetime(now.year + 1, 1, 1, tzinfo=tz)
    moment = int(base.timestamp())
    if args:
        return _cql_apply_offset(moment, tz, *_cql_relative_date(_cql_unquote(*args[0])))
    return moment, None


def _cql_date_hit(spec: tuple, op: str, moment: int) -> bool:
    """Whether a `created` or `lastmodified` epoch matches a date spec under `op`: a day spec is
    its whole day, so `>` on a day starts after the day ends and `<=` on a day ends before the
    day after starts; an instant spec compares exactly; a never spec matches nothing."""
    kind = spec[0]
    if kind == "never":
        return False
    if kind == "day":
        _, start, end = spec
        if op == ">":
            return moment >= end
        if op == ">=":
            return moment >= start
        if op == "=":
            return start <= moment < end
        if op == "<":
            return moment < start
        return moment < end
    _, point = spec
    if op == ">":
        return moment > point
    if op == ">=":
        return moment >= point
    if op == "=":
        return moment == point
    if op == "<":
        return moment < point
    return moment <= point


def _cql_day_spec(day: datetime) -> tuple:
    """A day spec for the UTC day `day` falls in: its start and the start of the next day."""
    start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    return ("day", int(start.timestamp()), int((start + timedelta(days=1)).timestamp()))


def _cql_unquote(kind: str, text: str, field: str | None = None) -> str:
    """A token's value: a quoted value without its quotes, any other value as sent. A `\\"` reads
    as a `"`, and where that leaves an odd number of them the last one is taken out, as
    :func:`_cql_space_value` reads it for `space.key`; a backslash before any other character
    stays, except in `title`, `text`, `sitesearch` and `space.title`, where it reads as that
    character. Measured on Confluence Cloud on 2026-10-30 for `space` and `space.key` and on
    2026-10-31 for nine more fields and for `title` and `text` under `~`: `space = "K\\"EY"` and
    `space = "KEY\\""` found the pages of `KEY`, `space = "K\\EY"` none, and `title ~ "A\\B"` what
    `"V"` found where `V` is the value split as `A` and `B`. `label` was not measured, since no
    content on the measured site carried one (2026-11-04); it is read as the other structured
    fields are, and `sitesearch` as `text` is."""
    if kind != "QUOTED":
        return text
    value = text[1:-1].replace('\\"', '"')
    if value.count('"') % 2:
        value = "".join(value.rsplit('"', 1))
    if field in ("title", "text", "sitesearch", "space.title"):
        value = re.sub(r"\\(.)", r"\1", value, flags=re.S)
    return value


def _cql_function_value(name: str, args: list[tuple[str, str]], current_user: str | None) -> str:
    """A function call's value: `currentUser()` the caller, or its name where the caller is the
    admin token, which names no user; `currentContent()` and `recentlyViewedContent()` a value
    naming no content, since this route has no current content and the server keeps no recently
    viewed content; and a date function the relative date it was given, or its name with no
    argument. On a field this route reads, `currentUser()`, `currentContent()` and
    `recentlyViewedContent()` name no row, as real answered for `label = currentUser()`,
    `space.key = currentUser()`, `ancestor = currentContent()` and `id in recentlyViewedContent(5)`
    (Confluence Cloud, 2026-10-31). A date function's term names the rows holding it on a label or
    text field: real answered `label = now("-1d")` with no rows (Confluence Cloud, 2026-10-31), and
    `text ~ now("1d")` with none on a site where `text ~ "1d"` named none either (Confluence Cloud,
    2026-11-04), so what real answers on a term a page holds is unmeasured. A date value never meets
    a date field here: a date field's value is read as a date spec by the date reader, not by this
    function."""
    if name == "currentUser":
        return current_user or "currentUser"
    if name == "currentContent":
        return "currentContent"
    if name == "currentSpace":
        raise _CQLParseError()  # `_cql_cannot_run` refuses it first
    if name == "recentlyViewedContent":
        return "recentlyViewedContent"
    if args:
        kind, text = args[0]
        return _cql_unquote(kind, text) if kind == "QUOTED" else text
    return name


# The fields :func:`confluence_cql_search` reads, and the operators each takes. A clause on a
# field this route does not read, or under an operator the field does not take, is refused in
# :func:`_cql_refusal` before this is read, where the grid behind `_CQL_FIELD_INFO` says real
# refuses it; what that walk leaves standing but this table does not read still passes, as a value
# real refuses for another reason does. `siteSearch ~` is read as `text ~` is. On 2026-10-28 real
# answered the two with the same pages for each of two words of the site's page bodies, but not
# over a chain of three pages whose last alone held a word: `siteSearch ~` for the word answered
# all three, and the same clause in an `or` beside the first page's `id` answered that page alone
# (Confluence Cloud). A bare date is its whole day in UTC: this server carries no site time zone,
# where the measurement read it in the site's (Asia/Seoul). A date field under `in (...)` or
# `not in (...)` does not pass: `_cql_parse` refuses it.
_CQL_READABLE = {
    "text": {"~"},
    "title": {"~", "=", "in"},
    "sitesearch": {"~"},
    "space": {"=", "in"},
    "space.key": {"=", "in"},
    "type": {"=", "in"},
    "label": {"=", "in"},
    "id": {"=", "in"},
    "ancestor": {"=", "in"},
    "parent": {"=", "in"},
    "created": {"<", "<=", ">", ">=", "="},
    "lastmodified": {"<", "<=", ">", ">=", "="},
    "creator": {"=", "in"},
    "contributor": {"=", "in"},
}


def _cql_parse(tokens: list[tuple[str, str]], current_user: str | None, now: datetime):
    """The tokens of a CQL query as a boolean expression, over the grammar `_cql_refusal`
    walks: an `or` of `and`s of `not`s of atoms and groups, `and` binding tighter than `or`,
    a `not` only straight after `and`, stopping at `order by`.

    An atom is ``("atom", field, op, values, negated, readable)``: `op` is `=`, `in` or `~`,
    `negated` covers `!=`, `!~` and `not in (...)`, and `readable` says whether the field takes
    the operator (see `_CQL_READABLE`). A function value is read as :func:`_cql_function_value`
    reads it, and `recentlyViewedContent` in place of an `in` list as its one value. A date field
    carries date specs, not strings: a day spec is a whole UTC day, an instant spec is one second,
    and a never spec matches nothing (a function the date reader does not know, whose 400 belongs
    to the function validation). `current_user` is the caller's account id, which `currentUser()`
    on a person field resolves to, or None for the admin token. Raises `_CQLParseError` for
    anything else, including a field with no operator, which :func:`_cql_refusal` refuses before
    this runs, and raises `_CQLRefusal` for a date value real refuses with a 400 of its own.

    A date value real cannot parse is refused where the reading meets it. An operator a date field
    does not take with its value, and `in` or `not in` before a list of values, is refused once the
    whole query is read, the leftmost of them, so an unparseable date value anywhere in the query
    answers first: real answered `created > 20260910 and created > "x"` and
    `created in ("2026-09-15") and created > "x"` with `Could not parse cql : `, `created in ("x")`
    with the operator refusal, and `created > 20260910 and created in ("2026-09-15")` with the one
    for `>` (Confluence Cloud, 2026-11-06).

    Read without recursion, with a stack of the levels the groups open, so no depth of groups
    reaches Python's recursion limit. Real answered `type=page` in 1000 pairs of parentheses, and
    `type=page` followed by 800 `or id=1`, each sent percent-encoded, with the pages `type=page`
    alone answered (Confluence Cloud, 2026-11-06)."""
    at = 0
    operator_refusals = []

    def peek(offset=0):
        return tokens[at + offset] if at + offset < len(tokens) else (None, None)

    def keyword(word, offset=0):
        kind, text = peek(offset)
        return kind == "WORD" and text.lower() == word

    def value(field=None):
        nonlocal at
        kind, text = peek()
        if kind not in _CQL_VALUES or text.lower() in _CQL_KEYWORDS:
            raise _CQLParseError()
        at += 1
        if peek() == ("PUNCT", "("):  # a function value: now("..."), currentUser()
            try:
                name, args, after = _cql_function_call(tokens, at - 1)
            except _CQLFunctionError:
                raise _CQLParseError()
            at = after
            return _cql_function_value(name, args, current_user)
        if field == "space.key":  # read as real reads it, see `_cql_space_value`
            return _cql_space_value(kind, text)
        return _cql_unquote(kind, text, field)

    def date_value(op, field):
        """A date field's value as a date spec, consuming the value and its function tail. A bare
        date is its whole UTC day; a datetime is one second; a date function resolves against `now`.
        Raises `_CQLRefusal` for a value real cannot parse: a word that is no function call, an
        unparseable date, or a date function's argument that is not a quoted string. A bare
        integer is the operator's refusal, kept for the end of the reading, and a never spec here.
        A quoted argument reaches here as a relative date, since `_cql_cannot_run` refuses any
        other first, and a function that is no date function is a never spec, matching nothing."""
        nonlocal at
        kind, text = peek()
        if kind not in _CQL_VALUES:
            raise _CQLParseError()
        at += 1
        if kind == "NUMBER":  # a bare integer is not a date: `created > 20260910` is a 400
            operator_refusals.append(
                errors_atlassian.cql_operator_not_supported(op, field, "<, <=, >, >=, =, !=")
            )
            return ("never",)
        if kind == "DATE":
            return _cql_parsed_date(text)
        if kind == "QUOTED":
            return _cql_parsed_date(text[1:-1])
        # a bare word: a function call, or a word with no parens, which real cannot parse
        if peek() != ("PUNCT", "("):
            raise _CQLRefusal(errors_atlassian.cql_not_parsed())
        try:
            name, args, at = _cql_function_call(tokens, at - 1)
        except _CQLFunctionError:
            raise _CQLParseError()
        if name not in _CQL_DATE_FUNCTIONS:
            return ("never",)
        if args and args[0][0] != "QUOTED":
            raise _CQLRefusal(errors_atlassian.cql_not_parsed())
        moment, _ = _cql_date_function_moment(name, args, now)
        return ("instant", _cql_searched_instant(moment))

    def _cql_parsed_date(text):
        """A date or datetime string as a spec: a date alone is its whole UTC day, a datetime
        with hours and minutes (seconds optional) is one second. Raises `_CQLRefusal` when the
        text is not a date at all, or not a real calendar date."""
        match = _CQL_DATETIME.fullmatch(text)
        if match:
            year, month, day, hour, minute, second = match.groups()
            try:
                point = datetime(
                    int(year),
                    int(month),
                    int(day),
                    int(hour),
                    int(minute),
                    int(second or 0),
                    tzinfo=timezone.utc,
                )
            except ValueError:
                raise _CQLRefusal(errors_atlassian.cql_not_parsed())
            return ("instant", int(point.timestamp()))
        match = _CQL_DATE.fullmatch(text)
        if match is None:
            raise _CQLRefusal(errors_atlassian.cql_not_parsed())
        year, month, day = match.groups()
        try:
            point = datetime(int(year), int(month), int(day), tzinfo=timezone.utc)
        except ValueError:
            raise _CQLRefusal(errors_atlassian.cql_not_parsed())
        return _cql_day_spec(point)

    def atom():
        nonlocal at
        kind, field = peek()
        if kind != "WORD" or field.lower() in _CQL_KEYWORDS:
            raise _CQLParseError()
        at += 1
        field = field.lower()
        negated = False
        if keyword("not") and keyword("in", 1):
            negated = True
            at += 2
        elif keyword("in"):
            at += 1
        elif peek()[0] == "OP":
            op = peek()[1]
            at += 1
            if op in ("!=", "!~"):
                negated = True
                op = "=" if op == "!=" else "~"
            if field in _CQL_DATE_FIELDS and op in _CQL_COMPARISON_OPS:
                sent = "!=" if negated else op
                return ("atom", field, op, (date_value(sent, field),), negated, True)
            if op not in ("=", "~"):
                value()  # an operator the field does not take: consume its value, read no row
                return ("atom", field, op, (), False, False)
            readable = op in _CQL_READABLE.get(field, set())
            return ("atom", field, op, (value(field),), negated, readable)
        else:
            raise _CQLParseError()
        if peek()[0] == "WORD" and peek(1) == ("PUNCT", "("):
            # a function in place of the list: `id in recentlyViewedContent(5)`
            return (
                "atom",
                field,
                "in",
                (value(field),),
                negated,
                "in" in _CQL_READABLE.get(field, set()),
            )
        if peek() != ("PUNCT", "("):
            raise _CQLParseError()
        at += 1
        if field in _CQL_DATE_FIELDS:
            refused = "notin" if negated else "in"
            operator_refusals.append(
                errors_atlassian.cql_operator_not_supported(refused, field, "<, <=, >, >=, =, !=")
            )
        values = []
        while True:
            values.append(value(field))
            if peek() == ("PUNCT", ","):
                at += 1
                continue
            break
        if peek() != ("PUNCT", ")"):
            raise _CQLParseError()
        at += 1
        return (
            "atom",
            field,
            "in",
            tuple(values),
            negated,
            "in" in _CQL_READABLE.get(field, set()),
        )

    def expression():
        # Each level, the whole query or a group, holds the `or` read so far, the `and` read so
        # far after its last `or`, and whether a `not` came before the operand being read; a `(`
        # pushes the level it opens in onto `outer`, and its `)` pops it, the group read as one
        # operand of that level.
        nonlocal at
        outer = []
        either = both = None
        negated = False
        while True:
            while peek() == ("PUNCT", "("):
                at += 1
                outer.append((either, both, negated))
                either = both = None
                negated = False
            node = atom()
            while True:
                if negated:
                    node = ("not", node)
                both = node if both is None else ("and", both, node)
                if keyword("and"):
                    at += 1
                    negated = keyword("not")
                    if negated:
                        at += 1
                    break
                either = both if either is None else ("or", either, both)
                both = None
                negated = False
                if keyword("or"):
                    at += 1
                    break
                if not outer:
                    return either
                if peek() != ("PUNCT", ")"):
                    raise _CQLParseError()
                at += 1
                node = either
                either, both, negated = outer.pop()

    try:
        node = expression()
        if tokens[at:] and not (keyword("order") and keyword("by", 1)):
            raise _CQLParseError()
    except _CQLParseError:
        if operator_refusals:
            raise _CQLRefusal(operator_refusals[0])
        raise
    if operator_refusals:
        raise _CQLRefusal(operator_refusals[0])
    return node


def _cql_page_param(request: Request, name: str, default: int) -> int | None:
    """The CQL search's `limit` or `start`, read the way its JAX-RS binding reads an `int`, or
    ``None`` where real answers the 404 with no body and no `content-type` a `@QueryParam` it
    cannot convert gets.

    Measured 2026-10-04 on a live site, with an `Accept` that takes JSON: the first of a repeated
    parameter is the one read (`limit=5&limit=abc` is five, `limit=abc&limit=5` the 404); an empty
    value or one `trim()` empties (a space, a tab, a newline, and on 2026-10-05 `%01` and `%1F`
    alone) is the default; anything else is `Integer.valueOf` of the value as sent, so a sign and
    leading zeros pass and a Unicode decimal digit counts (`٥` and `５` are five) unless it lies
    past U+FFFF, which Java reads as two halves of a surrogate pair (`𝟓` is the 404), where a space
    beside the digits, `1.5`, `1_0`, `0x10`, `1e3` and a value outside `int` are the 404 too. The
    404 comes after the credential's refusal and before every other one the route makes. A NUL
    never gets this far: Tomcat answers it with an HTML 400 page.
    """
    values = request.query_params.getlist(name)
    if not values or not values[0].strip(_JAVA_TRIMMED):
        return default
    if not re.fullmatch(r"[+-]?\d+", values[0]) or max(map(ord, values[0])) > 0xFFFF:
        return None
    value = int(values[0])
    return value if -(2**31) <= value < 2**31 else None


def _cql_search_after(token: str) -> list | None:
    """What a sent `cursor` says the page goes on after: a list holding the one sort value it
    carries, ``None`` for a token that reads as no cursor, or real's refusal of a token it cannot
    page by (:func:`backlot.errors.atlassian.search_cursor_refused`).

    Measured 2026-10-04 and 2026-10-05: a token is `_t_` and `_h_` around two base64 parts, either
    alphabet, each read as the first JSON value in it, leading whitespace skipped and whatever
    follows ignored, and real's own hold the sort value in a list and then `[]`. The 400 answers a
    token without `_t_` or `_h_`, a part that is not base64 or holds no JSON value, `NaN`,
    `Infinity` or `-Infinity` in either part, an `_h_` that is not a list or holds `null`, a list or
    an object, and a `_t_` that is neither a list nor `null` or holds two values. Past those, a
    `_t_` of `null` is no cursor, and the 500 answers an empty list or a list or an object as the
    value: `_t_` `[]` with `_h_` `[null]` is the 400 and with `_h_` `[1]` the 500. A string, a
    number, `true`, `false` and `null` as the value are served (:func:`_cql_position`). Both
    refusals come after the route's of `limit` and `start`: `?limit=abc&cursor=abc` is the 404 and
    `?limit=-1&cursor=abc` the negative 400.
    """
    parts = re.fullmatch(r"_t_(.*)_h_(.*)", token, re.S)
    first, then = (_cql_token_part(part) for part in parts.groups()) if parts else (_NO_JSON,) * 2
    if (
        not isinstance(then, list)
        or any(each is None or isinstance(each, (list, dict)) for each in then)
        or not (first is None or isinstance(first, list) and len(first) <= 1)
    ):
        raise errors_atlassian.search_cursor_refused()
    if first is not None and (not first or isinstance(first[0], (list, dict))):
        raise errors_atlassian.search_cursor_refused(failed=True)
    return first


# What `_cql_token_part` answers for a part holding no JSON value it reads.
_NO_JSON = object()


def _refuse_a_json_constant(name: str):
    """Refuses the three constants Python's JSON reads and real's does not
    (:func:`_cql_search_after`, :func:`_cql_context`)."""
    raise ValueError(name)


def _cql_token_part(part: str):
    """One part of a CQL search cursor read as :func:`_cql_search_after` says real reads it, or
    ``_NO_JSON``, which a part nesting deeper than Python's JSON reader recurses gets as well."""
    standard = part.replace("-", "+").replace("_", "/") + "=" * (-len(part) % 4)
    decoder = json.JSONDecoder(parse_constant=_refuse_a_json_constant)
    try:
        raw = base64.b64decode(standard, validate=True)
        return decoder.raw_decode(raw.decode("utf-8").lstrip(" \t\n\r"))[0]
    except (ValueError, binascii.Error, RecursionError):
        return _NO_JSON


def _cql_sort_value(row) -> str:
    """The part of a search row's default sort value that orders its numeric content id as text."""
    return f"\t{row['id']}"


def _cql_position(matched: list, sort_value, *, default_order: bool = True) -> int:
    """Where in ``matched`` the CQL search's page starts, given the value a sent cursor carries
    (:func:`_cql_search_after`): after the row whose id follows the tab a string value opens with,
    after every row for `null`, and at the first match for non-string, non-null values.

    Measured 2026-10-04 on a nine-page site: `start` is echoed and advanced in the links but never
    positions the page, so `?limit=1&start=100001` serves the first match, and a cursor naming the
    second match serves the third onwards at any `start`. Real's own value is `"\\t<id> …"`, and it
    serves rows whose value sorts after the one sent, in descending order. A hand-made `"\\t3"`
    started at the sixth of nine, a value above every row at the first, and a value below every
    row at the end. Compare that value against only the caller's sorted matches, even if no row
    has the named id. Other cursor spellings and explicitly ordered queries retain their reading.
    """
    if sort_value is None:
        return len(matched)
    named = re.match(r"\t(\S+)", sort_value) if isinstance(sort_value, str) else None
    for i, row in enumerate(matched if named else ()):
        if str(row["id"]) == named.group(1):
            return i + 1
    if default_order and isinstance(sort_value, str) and sort_value.startswith("\t"):
        return next(
            (i for i, row in enumerate(matched) if _cql_sort_value(row) < sort_value), len(matched)
        )
    return 0


# The `start` past which `content` answers `start_too_large`. The same `start` is a 200 on the
# neighbours: an empty page on `space` and on `child/page`, and on the CQL search the page `start`
# does not position (:func:`_cql_position`).
_CONTENT_START_BOUND = 100_000
# The types `content?type=` knows, and what each answers. Measured on a Confluence Cloud site on
# 2026-10-10, each type alone, beside a known space, an unknown one and a title, and beside a
# `limit` or `start` below zero and a `start` past `_CONTENT_START_BOUND`, matched as sent (`Page`,
# `Blogpost` and `COMMENT` are no type). After the conversion 400, a known type refuses a `start`
# past the bound, where a type Confluence does not have never reads it; then an `expand` term of ten
# or more names is `_refuse_expand_beyond_eight_subexpansions`'s 400 (2026-12-22); then a broken
# escape in the query is `_refuse_a_malformed_escape`'s 400 (2026-11-27); then an unknown space is
# the 404; then a `postingDay` that does not read is `_refuse_a_malformed_posting_day`'s 400, beside
# `bogus` (with a title too), `page`, `blogpost`, `comment`, `folder`, `whiteboard` and `attachment`
# (2026-12-05); then beside a known space `trashed_content_in_space`'s 403
# (`confluence_content_list` says for which `status`), beside `comment`, `whiteboard`, `bogus`,
# `bogus` with an `orderby`, a negative `limit` or `start` and `orderby=id` (2026-12-09); then
# `comment` and `folder` are `content_finder_cannot_fetch`'s 501; then a negative `limit` or `start`
# is the 400; then `whiteboard`, `database` and `embed` are `not_a_custom_content_type`'s 400 and
# `attachment` is `attachment_without_container`'s 500, beside a space or a title as alone. A type
# not in this table is `unknown_content_type`'s 501 alone, and an empty page beside a known space or
# a title, whatever `start` is.
_CONTENT_TYPES = {
    "page": "listed",
    "blogpost": "listed",
    "comment": "unfetchable",
    "folder": "unfetchable",
    "whiteboard": "not_custom",
    "database": "not_custom",
    "embed": "not_custom",
    "attachment": "no_container",
}


def _cql_cursor(served: list, matched: list, position: int) -> str | None:
    """The `cursor` real's CQL search carries on `next`: a token naming the last row the page
    served, or on a page that served none the row it would have started with
    (:func:`_cql_position`).

    Measured 2026-09-23 on a nine-page site: the token names the second match at `limit=2` and the
    fifth at `limit=5`, and moves with each `next` followed. Measured 2026-10-04, an empty page
    names the first match when no cursor was sent, whatever `start` says, and the row after the sent
    one's when one was: `?limit=0` with a cursor naming the second match names the third. Real's
    token carries the row's sort value (:func:`_cql_search_after`); this builds one of its own from
    the row's id, so a client sees a token shaped like real's, and real reads this one back as it
    reads its own.
    """
    row = served[-1] if served else (matched[position] if position < len(matched) else None)
    if row is None:
        return None
    payload = base64.b64encode(f'["\\t{row["id"]}"]'.encode()).decode("ascii")
    return quote(f"_t_{payload}_h_W10=", safe="")


def _confluence_sent(request: Request) -> dict[str, list[str]]:
    """The request's parameters as a page link carries them: each name to its values, as the request
    spelt both in the raw query string.

    Measured on `content` and `space` on 2026-10-15: a bare or escaped comma, a lower-case `%2c`,
    `+`, `%7E`, `~`, `;` and an escaped name (`%65xpand`) came back as sent, a name sent without
    `=` came back with one, and an empty part or name was dropped. A name is the spelt one, as
    real's is: `l%69mit=1` is read as `limit` and still carried, and `%65xpand` and `sp%61ceKey`,
    read as `expand` and `spaceKey`, are not placed as those are (measured 2026-10-16). A name sent
    twice has its values together (measured 2026-12-16).
    """
    sent: dict[str, list[str]] = {}
    for part in request.scope["query_string"].decode("latin-1").split("&"):
        name, _, value = part.partition("=")
        if name:
            sent.setdefault(name, []).append(value)
    return sent


def _confluence_envelope(
    request: Request,
    route: str,
    *,
    start: int,
    limit: int,
    size: int,
    total: int,
    cursor: str | None = None,
    sent_cursor: str | None = None,
    reached: int | None = None,
) -> dict:
    """`_links` as every paged Confluence listing answers it: `base`, `context` and `self` on every
    page, plus `next`/`prev` from :func:`backlot.pagination.confluence_page_links`.

    Measured 2026-09-22 on `content`, `space`, the CQL `search`, `child/page`, `child/comment` and
    `label`, and 2026-10-10 on `child/attachment`: all three keys ride every page, `context` is the
    product's own prefix and `self` is the request's URL with `limit`, `start` and the two markers
    removed and every other parameter kept — a cache-buster sent with the request comes back inside
    `self`.

    ``cursor``, ``sent_cursor`` and ``reached`` are the CQL search's: the token this page's `next`
    carries, the one the request brought, and where among the matches the page ends, as
    :func:`backlot.pagination.confluence_page_links` counts it. Measured 2026-09-23 following `next`
    three hops at `limit=0`, `1` and `2`: the sent one is not carried the way other parameters are,
    so `self` holds no cursor and `next` the new one alone, and `prev` is where it goes back out.

    `self` has its parameters in the order the page's own `next`, or else its `prev`, has them, the
    names that link adds counted in the size of the map. The CQL search's `next` can hold a `cursor`
    its `prev` does not, and which of the two sizes real's `self` has there is not known. A page
    with neither had 32 buckets from 12 names on, `start` counted where it was sent and `limit` not
    (measured 2026-12-16). The map grows at 13 names, so that is its order with a marker beside them.
    """
    written = ("limit", "start", "next", "prev", *(() if sent_cursor is None else ("cursor",)))
    sent = _confluence_sent(request)
    carried = {name: values for name, values in sent.items() if name not in written}
    links = confluence_page_links(
        route,
        start,
        limit,
        size,
        total,
        carried,
        cursor,
        quote(sent_cursor, safe="") if sent_cursor else None,
        reached,
    )
    if links:
        placed = next(iter(links.values())).partition("?")[2]
    else:
        beside = {"start": sent["start"]} if "start" in sent else {}
        placed = confluence_link_query({**carried, **beside, "next": ["true"]})
    query = "&".join(part for part in placed.split("&") if part.partition("=")[0] in carried)
    return {
        "base": f"{_site(request)}/wiki",
        "context": "/wiki",
        "self": f"{_site(request)}/wiki{route}" + (f"?{query}" if query else ""),
        **links,
    }


def _refuse_a_malformed_escape(request: Request, *, absolute_uri: bool = False) -> None:
    """Raise :func:`backlot.errors.atlassian.malformed_escape_pair` for this request's URI, with
    :func:`_site` before it where ``absolute_uri`` is set.

    Measured on Confluence Cloud on 2026-11-27 with `x=%zz` beside each: on `space`, the anonymous
    403, the 406 and the 401 for an unreadable Basic credential came ahead of the escape's 400, and
    so did a `limit` or `start` it could not convert on each listing, `content?start=100001` and
    `label?prefix=bogus`; a negative `limit` or `start` on each listing, a page ending past Java's
    `int` on the `child` ones and an id naming nothing on those and `label` came behind it.
    `_confluence_page_params`, `confluence_content_list`, `confluence_labels` and
    `confluence_spaces` raise it there."""
    query = request.scope["query_string"].decode("latin-1")
    uri = f"{_vendor_path(_echoed_path(request))}?{query}"
    if absolute_uri:
        uri = _site(request) + uri
    refused = errors_atlassian.malformed_escape_pair(uri)
    if refused is not None:
        raise refused


def _refuse_a_malformed_posting_day(value: str) -> None:
    """`content`'s 400s for a `postingDay` it cannot read. A value that passes with three numbers
    filters pages by creation date.

    Measured on Confluence Cloud on 2026-11-28 and 2026-12-05, with and without `type=blogpost`.
    The value is split at `-` as Java's `String.split` splits it, the empty parts at the end
    dropped, and its first three parts are read in turn as Java's `Integer.parseInt` reads them:
    the first that does not read is named (`nope`, ` 2026`, `01T00:00`, `01 `, an empty part,
    `3000000000`), so `2026-13-xx` names `xx`. A fourth part is not read (`2026-01-01-x` was a
    200), an empty value was a 200, and fewer than three parts (`2026`, `2026-13-`, `20260101`) was
    a 500, which is not copied. The three numbers are then checked as Joda's `LocalDate` checks
    them, the year, then the month, then the day: `300000000-13-45` named the year, `2026-13-45`
    the month and `2026-02-30` the day, with the year and month after it. Years 292278993 and
    292278994 were a 500, also not copied.
    """
    parts = value.split("-")
    while parts and not parts[-1]:
        parts.pop()
    numbers = []
    for part in parts[:3]:
        number = _parse_long(part)
        if number is None or number > JAVA_INT[1]:
            raise errors_atlassian.posting_day_not_a_number(part)
        numbers.append(number)
    if len(numbers) < 3:
        return
    year, month, day = numbers
    if year > _JODA_YEARS[1]:
        raise errors_atlassian.posting_day_out_of_range("year", year, *_JODA_YEARS)
    if not 1 <= month <= 12:
        raise errors_atlassian.posting_day_out_of_range("monthOfYear", month, 1, 12)
    days = (31, 29 if calendar.isleap(year) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    if not 1 <= day <= days[month - 1]:
        raise errors_atlassian.posting_day_out_of_range(
            "dayOfMonth", day, 1, days[month - 1], f": year: {year} month: {month}"
        )


# The years Joda's ISO chronology accepts in a date, as `content` names them refusing a
# `postingDay` past the second. A split `postingDay` holds no year below zero.
_JODA_YEARS = (-292275055, 292278994)


def _refuse_negative_page_params(limit: int, start: int) -> None:
    """Confluence's refusal of a negative page parameter, shared by every listing measured to give
    it. `start` is checked first because it is the one real names when both are negative."""
    for name, value in (("start", start), ("limit", limit)):
        if value < 0:
            raise errors_atlassian.negative_not_allowed(name)


# ======================== what answers before, and around, a route ==========================

#: Every method the catch-all below takes: the methods the application behind the real gateway ever
#: sees (``errors.atlassian.SERVED_METHODS``) but `HEAD`, which
#: ``backlot.main.answer_head_as_the_get_without_its_body`` turns into its GET before routing, so
#: that none reaches a route. Every method outside `SERVED_METHODS` is left off because a layer in
#: front of the application refuses it, which ``backlot.main.answer_at_the_atlassian_front_door``
#: answers before routing (``errors.atlassian.front_door``).
_UNMATCHED_METHODS = [m for m in errors_atlassian.SERVED_METHODS if m != "HEAD"]

#: The Confluence resources whose unmatched sub-paths real answers with the product's HTML page
#: rather than the API's 404, measured 2026-09-22. `space/MFS/nope`, `space/nope/deeper`,
#: `content/65851/nope`, `content/65851/child/page/nope` and `content/nope/deeper` are the page;
#: `search/nope`, `settings/nope`, `audit/nope` and a first segment no resource claims
#: (`nopesuchroute`, `nope/deeper/still`) are the JAX-RS 404. The split is which Java service owns
#: the prefix, not whether the resource exists — a space key no site has is the page too — so the
#: families Spring owns are named here and everything else takes the API's own 404. On 2026-11-10
#: `user/nope`, `group/nope`, `label/nope`, `contentbody/nope` and one segment below each were the
#: page too, and `User/nope` and `SPACE/nope/x` the JAX-RS 404.
_CONFLUENCE_HTML_RESOURCES = ("space", "content", "contentbody", "user", "group", "label")

#: The prefixes below those resources that Jersey answers, each a prefix of the path as written
#: rather than of its segments, measured 2026-11-10: `user/watch/nope`, `user/watchx/nope`,
#: `content/archive/nope`, `content/archivex/nope`, `content/blueprint/instance/1/nope`,
#: `content/blueprint/instancex/nope`, `contentbody/convert/nope/x` and `contentbody/convertx/nope`
#: were the JAX-RS 404 with no `Content-Type` and Tomcat's 400 page with `text/plain;charset=`,
#: where `user/watc/nope`, `content/blueprint/nope` and `content/blueprintx/nope` were the page and
#: the empty 500.
_CONFLUENCE_JAXRS_PREFIXES = (
    "user/watch",
    "content/archive",
    "content/blueprint/instance",
    "contentbody/convert",
)

#: A Confluence REST plugin mount under `/wiki/rest/`, whose paths Jersey answers rather than the
#: product's page: one of these plugins' names, then a version it is mounted at or `latest`, then a
#: slash, the name and `latest` in any ASCII case. Measured 2026-11-10 with `text/plain;charset=`:
#: a path below each name with each of its versions and with `latest`, `applinks/1.0/`,
#: `prototype/latest/`, `APPLINKS/1.0/x` and `Prototype/LATEST/x` were Tomcat's 400 page, and the
#: page's empty 500 answered the name with nothing after its version (`applinks/1.0`,
#: `atlassian-connect/latest`), another version (`applinks/1/x`, `applinks/4.0/x`,
#: `prototype/1.0/x`, `atlassian-connect/1.0/x`, `plugins/1/x`), a name not here (`nope/1/x`,
#: `tinymce/1/x`, `likes/1.0/x`, `quickreload/latest/x`) and `applinks` spelt with the Kelvin sign.
_CONFLUENCE_PLUGIN_MOUNT = re.compile(
    r"^/wiki/rest/(?ai:applinks/(?:1\.0|2\.0|3\.0|latest)|atlassian-connect/(?:1|latest)"
    r"|plugins/(?:1\.0|latest)|prototype/(?:1|latest))/"
)

unmatched_router = APIRouter(prefix="/atlassian", include_in_schema=False)

_PACKAGE = Path(__file__).resolve().parent.parent


#: The operations the vendor publishes and no route here serves: each baseline's ``missing``
#: operations, so an operation the vendor adds reaches :func:`unmatched_path` once the baseline
#: acknowledges it; a route added here wins over :func:`unmatched_path` whatever the file says.
_JIRA_PUBLISHED = published.not_served("jira") + published.operations(
    errors_atlassian.JIRA_V2_SPELLINGS
)
_CONFLUENCE_PUBLISHED = published.not_served("confluence")
#: What real answers before each Jira operation of those runs, operation by operation;
#: ``scripts/gen_jira_unserved.py`` writes the file from Jira's documents and says how that was
#: measured. A `/rest/api/2` spelling of a ``refused`` row is refused as its row is; the generator
#: sorts no row of ``errors.atlassian.JIRA_V2_SPELLINGS`` into ``run``, so ``run`` gets none.
_JIRA_UNSERVED = json.loads((_PACKAGE / "data" / "jira_unserved.json").read_text(encoding="utf-8"))
_JIRA_REFUSED = {
    **_JIRA_UNSERVED["refused"],
    **{
        spelling: _JIRA_UNSERVED["refused"][row]
        for spelling, row in errors_atlassian.JIRA_V2_SPELLINGS.items()
        if row in _JIRA_UNSERVED["refused"]
    },
}
_JIRA_ENTRIES = {**_JIRA_REFUSED, **_JIRA_UNSERVED["run"]}
_JIRA_OPERATIONS = tuple(
    (row, method, pattern)
    for row, (method, pattern) in zip(
        _JIRA_ENTRIES, published.operations(_JIRA_ENTRIES), strict=True
    )
)
#: The operations at a served route's path whose own lookup real runs next: an issue's `PUT` and
#: `DELETE` and its comments' `POST` reach :func:`_require_issue`, and a project role's three writes
#: reach :func:`_require_project_admin`, so a key naming nothing the caller sees is that resource's
#: 404. Measured on Jira Cloud 2026-10-12 (the issue's under `/rest/api/2` 2026-09-30),
#: credentialled and not.
_JIRA_ISSUE_WRITES = frozenset(
    f"{method} /rest/api/{version}/issue/{{}}{tail}"
    for version in ("2", "3")
    for method, tail in (("PUT", ""), ("DELETE", ""), ("POST", "/comment"))
)
_JIRA_ROLE_WRITES = frozenset(
    f"{method} /rest/api/3/project/{{}}/role/{{}}" for method in ("POST", "PUT", "DELETE")
)


def _jira_operation(method: str, vendor_path: str) -> str | None:
    """The operation of :data:`_JIRA_ENTRIES` a request names, or None.

    Of the ones its method and path match, the one with the fewest placeholders: `PUT issue/archive`
    is an operation of its own that `PUT issue/{}` also matches, and real answers it as itself (a
    400 for an empty body, 2026-10-12, where the issue's would be its 404).
    """
    matches = [
        row
        for row, verb, pattern in _JIRA_OPERATIONS
        if verb == method and pattern.fullmatch(vendor_path)
    ]
    return min(matches, key=lambda row: row.count("{}"), default=None)


_CONFLUENCE_NOT_PERMITTED_GETS = (
    "api/audit",
    "api/audit/export",
    "api/audit/retention",
    "api/audit/since",
    "api/content-states",
    "api/longtask",
    "api/longtask/{}",
    "api/relation/{}/from/{}/{}/to/{}",
    "api/relation/{}/from/{}/{}/to/{}/{}",
    "api/relation/{}/to/{}/{}/from/{}",
    "api/search/user",
    "api/settings/lookandfeel",
    "api/template/blueprint",
    "api/template/page",
    "api/template/{}",
    "api/user/watch/content/{}",
    "api/user/watch/label/{}",
    "api/user/watch/space/{}",
    "atlassian-connect/1/app/module/dynamic",
)

#: The Confluence writes its JAX-RS services answer, as opposed to its Spring ones: measured
#: 2026-10-13 with no credential on each of the 65 writes the Confluence baseline lists as
#: `missing_operation`, these 23 answered a JSON body or none with
#: ``errors.atlassian.CONFLUENCE_NOT_PERMITTED_BODY`` (but the two that ran,
#: :data:`_CONFLUENCE_RUN_ANONYMOUSLY`), another type with an empty 415 (but the three under
#: `settings/lookandfeel`, :data:`_CONFLUENCE_JAXRS_UNTYPED`), and a `Content-Type` Jersey cannot
#: read (`foo`) with Tomcat's 400 page, the two that ran included
#: (``errors.atlassian.jaxrs_media_type_refusal`` has which values those are).
_CONFLUENCE_JAXRS_WRITES = tuple(
    f"{method} /wiki/rest/{path}"
    for method, path in (
        ("POST", "api/audit"),
        ("PUT", "api/audit/retention"),
        ("POST", "api/content/archive"),
        ("POST", "api/content/blueprint/instance/{}"),
        ("PUT", "api/content/blueprint/instance/{}"),
        ("POST", "api/contentbody/convert/async/bulk/tasks"),
        ("POST", "api/contentbody/convert/async/{}"),
        ("PUT", "api/relation/{}/from/{}/{}/to/{}/{}"),
        ("DELETE", "api/relation/{}/from/{}/{}/to/{}/{}"),
        ("PUT", "api/settings/lookandfeel"),
        ("POST", "api/settings/lookandfeel/custom"),
        ("DELETE", "api/settings/lookandfeel/custom"),
        ("POST", "api/template"),
        ("PUT", "api/template"),
        ("DELETE", "api/template/{}"),
        *(
            (method, f"api/user/watch/{kind}/{{}}")
            for kind in ("content", "label", "space")
            for method in ("POST", "DELETE")
        ),
        ("POST", "atlassian-connect/1/app/module/dynamic"),
        ("DELETE", "atlassian-connect/1/app/module/dynamic"),
    )
)
_CONFLUENCE_JAXRS = published.operations(_CONFLUENCE_JAXRS_WRITES)
_CONFLUENCE_JAXRS_UNTYPED = published.operations(
    row for row in _CONFLUENCE_JAXRS_WRITES if "/settings/lookandfeel" in row
)
#: The JAX-RS GETs of :data:`_CONFLUENCE_NOT_PERMITTED_GETS` and the two `contentbody/convert`
#: reads, which read a request's `Content-Type` the way their writes do: measured 2026-10-19 on the
#: CQL search and on each of the first but one, a type JSON is not compatible with is the empty 415
#: ahead of the caller check and ahead of the operation's own 400, and a header Jersey cannot read
#: is Tomcat's 400 page, each with no credential and with one. The one is `settings/lookandfeel`,
#: untyped on its GET as on its writes (:data:`_CONFLUENCE_JAXRS_UNTYPED`): any type reaches the
#: caller check, and only the header Jersey cannot read is refused.
_CONFLUENCE_JAXRS_GETS = published.operations(
    [
        *(f"GET /wiki/rest/{path}" for path in _CONFLUENCE_NOT_PERMITTED_GETS),
        # measured 2026-10-22: `text/plain` was the empty 415 and `foo` Tomcat's 400 page on both,
        # where no `Content-Type` was a 400 and a 200 with no credential
        "GET /wiki/rest/api/contentbody/convert/async/{}",
        "GET /wiki/rest/api/contentbody/convert/async/bulk/tasks",
    ]
)
_CONFLUENCE_JAXRS_GETS_UNTYPED = published.operations(["GET /wiki/rest/api/settings/lookandfeel"])
#: The two of them that ran with no credential: `[]` at 200 and a 404 for an id naming nothing.
_CONFLUENCE_JAXRS_RUN = tuple(row for row in _CONFLUENCE_JAXRS_WRITES if "/contentbody/" in row)
#: ``_CONFLUENCE_JAXRS_RUN`` as operations, for :func:`unmatched_path`: real runs these writes, so a
#: route serving the GET on their path is no reason to answer them with a 405.
_CONFLUENCE_CONVERSION_WRITES = published.operations(_CONFLUENCE_JAXRS_RUN)
#: The methods a Confluence JAX-RS path does not take, with the `Allow` its empty 405 names the
#: ones it does in. Measured 2026-10-13 on `settings/lookandfeel/custom` with `PUT` and
#: `Content-Type: application/json`, with no credential and with one, and with `GET` and no
#: credential, and on `user/watch/space/NOPESUCHZZ` with that `PUT` and no credential; and
#: 2026-11-10 with no credential and no `Content-Type` on `user/watch` with `GET` and `POST` and on
#: `contentbody/convert` with `GET`, each `GET` with a slash after the path too, where
#: `GET user/watch/content` and `GET user/watch/space/` were the JAX-RS 404. Each answer had no
#: body and no `content-type`. A `Content-Type` Jersey cannot read was Tomcat's 400 page instead:
#: `foo` on the first `PUT`, and `text/plain;charset=` on each request of 2026-11-10.
_CONFLUENCE_JAXRS_NOT_TAKEN = tuple(
    (published.operations(f"{method} /wiki/rest/api/{path}" for method in methods), allow)
    for methods, path, allow in (
        (("GET", "PUT"), "settings/lookandfeel/custom", "DELETE,POST,OPTIONS"),
        (("PUT",), "user/watch/space/{}", "HEAD,DELETE,POST,GET,OPTIONS"),
        (("GET", "POST"), "user/watch", "OPTIONS"),
        (("GET",), "contentbody/convert", "OPTIONS"),
    )
)

#: The Confluence services whose refusal of a caller with no credential is
#: ``errors.atlassian.CONFLUENCE_NOT_PERMITTED_BODY`` rather than the one every other operation
#: gives. Measured 2026-09-30 with no credential on each of the 63 GETs the Confluence baseline
#: lists as `missing_operation`: these nineteen (:data:`_CONFLUENCE_NOT_PERMITTED_GETS`) answered
#: that body, 42 the other, and two ran (:data:`_CONFLUENCE_RUN_ANONYMOUSLY`); and the JAX-RS
#: writes (:data:`_CONFLUENCE_JAXRS_WRITES`) answered it too. No field of the vendor's document
#: separates the two refusals, so the services are named.
_CONFLUENCE_NOT_PERMITTED = published.operations(
    [
        *(f"GET /wiki/rest/{path}" for path in _CONFLUENCE_NOT_PERMITTED_GETS),
        *(row for row in _CONFLUENCE_JAXRS_WRITES if row not in _CONFLUENCE_JAXRS_RUN),
    ]
)
_CONFLUENCE_CONNECT_MODULES = "/wiki/rest/atlassian-connect/1/app/module/dynamic"
#: Confluence operations real serves that its document does not publish, so the baseline has no
#: entry for them: each refused a caller with no credential the way the published ones do. The
#: reads answered 200 with one, on 2026-09-30; the three writes, which a 405 here names in its
#: `Allow` (``errors.atlassian.method_not_allowed``), answered the refusal with a JSON body, a
#: `text/plain` one and none alike on 2026-10-13, and were sent with no credential alone.
_CONFLUENCE_OUTSIDE_THE_DOCUMENT = published.operations(
    (
        *(
            f"GET /wiki/rest/api/{path}"
            for path in (
                "content/{}/child",
                "content/{}/history",
                "content/{}/property",
                "content/{}/version",
                "space/{}/content",
                "space/{}/property",
            )
        ),
        "POST /wiki/rest/api/content",
        "PUT /wiki/rest/api/content/{}",
        "DELETE /wiki/rest/api/content/{}",
    )
)
#: Jira operations real serves that neither of its documents publishes, so the baseline has no entry
#: for them (``errors.atlassian.JIRA_OUTSIDE_THE_DOCUMENT``, whose 405 names them), which
#: :func:`_jira_outside_the_document` answers. Measured on Jira Cloud on 2026-10-13 under both
#: mounts, at `policies/{id}` with an id naming no policy: `GET` and `POST` were the 405 naming
#: `PUT` and `DELETE` in `Allow`, in either order, with no credential and with a
#: non-administrator's; with no credential, `PUT` (with `{}` as `application/json` and with
#: `text/plain`), `DELETE` and `OPTIONS` were the 401; and with that credential, `OPTIONS` was 200
#: with :data:`_JIRA_OUTSIDE_THE_DOCUMENT_OPTIONS_ALLOW` and the writes were refused, which is the
#: gap a caller whose credential resolves gets here, as on the published Policies writes. A path
#: below it (`policies/{id}/nosuchthing`) was the 404 of a path real serves nothing at. On
#: 2026-12-17, under both mounts, a `PUT` or `DELETE` whose `Accept` was `text/html` or
#: `application/xml` was the 406, ahead of the 401 with no credential or a failing Basic pair and,
#: under `text/html`, of a non-administrator's 415 for a `text/plain` body and 403; under
#: `/rest/api/3`, so were `text/*`, `application/problem+json` and `application/x-json`, and an
#: `OPTIONS` under `text/html` or `application/xml` was not refused.
_JIRA_OUTSIDE_THE_DOCUMENT = published.operations(errors_atlassian.JIRA_OUTSIDE_THE_DOCUMENT)
#: The `Allow` real sends on that `OPTIONS`, spelt as all thirteen sent it on 2026-12-17; the one of
#: 2026-10-13 sent `PUT,DELETE,OPTIONS`.
_JIRA_OUTSIDE_THE_DOCUMENT_OPTIONS_ALLOW = "DELETE,PUT,OPTIONS"
#: The two GETs the same sweep found running with no credential, a 200 with `[]` and a 400 for an
#: id that does not match the service's pattern, and the two JAX-RS writes beside them.
_CONFLUENCE_RUN_ANONYMOUSLY = published.operations(
    (
        "GET /wiki/rest/api/contentbody/convert/async/bulk/tasks",
        "GET /wiki/rest/api/contentbody/convert/async/{}",
        *_CONFLUENCE_JAXRS_RUN,
    )
)
#: The Confluence operations a Spring service checks the request's media type for ahead of the
#: caller, whoever it is: (method, pattern, the types taken). With no credential, `Bearer nope` and
#: a Basic pair it rejects, a body of another type, or none, is the 415 (``errors.atlassian`` names
#: how it reads the type) and a body of that type the refusal :func:`_confluence_refusal` gives,
#: measured 2026-10-12 on the attachment writes and `space/{key}/permission`, and 2026-10-13 on each
#: of the 65 writes the baseline lists: these sixteen answered no body and a `text/plain` one with
#: the 415, the JAX-RS ones (:data:`_CONFLUENCE_JAXRS_WRITES`) their own way, and the other 26 the
#: caller's refusal either way.
_CONFLUENCE_CONSUMES = tuple(
    (method, pattern, consumes)
    for rows, consumes in (
        (
            (
                "POST /wiki/rest/api/content/{}/child/attachment",
                "PUT /wiki/rest/api/content/{}/child/attachment",
                "POST /wiki/rest/api/content/{}/child/attachment/{}/data",
            ),
            ("multipart/form-data",),
        ),
        (
            (
                "POST /wiki/rest/api/content/{}/pagehierarchy/copy",
                "POST /wiki/rest/api/content/{}/permission/check",
                "POST /wiki/rest/api/content/{}/restriction",
                "PUT /wiki/rest/api/content/{}/restriction",
                "PUT /wiki/rest/api/content/{}/state",
                "POST /wiki/rest/api/content/{}/version",
                "POST /wiki/rest/api/group",
                "POST /wiki/rest/api/group/userByGroupId",
                "POST /wiki/rest/api/space/{}/permission",
                "POST /wiki/rest/api/space/{}/permission/custom-content",
                "PUT /wiki/rest/api/space/{}/theme",
                "POST /wiki/rest/api/user/{}/property/{}",
                "PUT /wiki/rest/api/user/{}/property/{}",
            ),
            ("application/json",),
        ),
    )
    for method, pattern in published.operations(rows)
)

#: The three Confluence attachment writes a credentialled caller reaches past the caller's refusal,
#: which ``errors.atlassian.refuse_a_credentialled_attachment_write`` answers. They are the
#: `multipart/form-data` rows of :data:`_CONFLUENCE_CONSUMES`, named here because the refusal is
#: theirs alone, not every operation that consumes the type.
_CONFLUENCE_ATTACHMENT_WRITES = published.operations(
    [
        "POST /wiki/rest/api/content/{}/child/attachment",
        "PUT /wiki/rest/api/content/{}/child/attachment",
        "POST /wiki/rest/api/content/{}/child/attachment/{}/data",
    ]
)


#: The Confluence operation that answers an `Accept` admitting no JSON with its anonymous 403, in
#: the shape that `Accept` asks for (``errors.atlassian.confluence_refusal``), rather than the 406,
#: under each method it is published for, measured 2026-10-13. Of the 69 GETs swept the same day,
#: the 63 the baseline lists and the six of :data:`_CONFLUENCE_OUTSIDE_THE_DOCUMENT`, this one did,
#: the 21 JAX-RS ones :data:`_CONFLUENCE_NOT_PERMITTED` and :data:`_CONFLUENCE_RUN_ANONYMOUSLY` name
#: answered the 406 with no body, and the other 47 Tomcat's page.
_CONFLUENCE_REFUSED_BY_ACCEPT = published.operations(
    f"{method} /wiki/rest/api/space/{{}}/label" for method in ("GET", "POST", "DELETE")
)


def _is(operations, method: str | None, vendor_path: str) -> bool:
    """Whether ``vendor_path`` is one of ``operations``, for ``method`` or, as None, any method."""
    return any(
        (method is None or verb == method) and pattern.fullmatch(vendor_path)
        for verb, pattern in operations
    )


def _jira_oops_page(request: Request) -> bytes:
    """Jira's 500 page for this request (``errors.atlassian.jira_oops_page``), carrying the trace id
    its headers carry."""
    trace = request_ids(request)["atl-traceid"]
    return errors_atlassian.jira_oops_page(synth._uuid_from(f"oops:{trace}"), trace)


def _jira_unauthenticated(request: Request) -> Response:
    """Jira's 401 for an operation that will not run for this caller, as real spells it under the
    request's `Accept` (``errors.atlassian.jira_unauthenticated``); the realm is the site,
    percent-encoded."""
    realm = quote(_site(request), safe="")
    status, media_type, body, headers = errors_atlassian.jira_unauthenticated(
        request.headers.get("accept"), request.method
    )
    if body is None:
        body = _jira_oops_page(request)
    return Response(
        body,
        status_code=status,
        headers={
            "Content-Type": media_type,
            "WWW-Authenticate": f'OAuth realm="{realm}"',
            **headers,
        },
    )


def _jira_media_refusal(
    request: Request, operation: str | None
) -> errors_atlassian.AtlassianError | None:
    """The 415 ``operation`` answers for a `Content-Type` it does not take, where its entry says
    what it takes (``errors.atlassian.refuse_a_media_type``), or None."""
    entry = _JIRA_ENTRIES.get(operation) if operation is not None else None
    if entry is None or "consumes" not in entry:
        return None
    return errors_atlassian.refuse_a_media_type(
        _echoed_path(request),
        request.headers,
        tuple(entry["consumes"]),
        body_optional=entry.get("body") == "optional",
        charset=entry.get("charset"),
    )


def _confluence_refusal(request: Request, vendor_path: str) -> Response | None:
    """Confluence's refusal of a caller with no credential it resolves on an operation it
    publishes and no route here serves, or None where the operation runs for that caller.

    The refusal a served route gives (:func:`_confluence_caller`), in real's two members, on every
    operation but the services named in :data:`_CONFLUENCE_NOT_PERMITTED`, and on writes too:
    `DELETE` on a content id's label and `POST` on its copy, each naming nothing, answered it with
    no credential on 2026-09-30. A caller whose credential resolves gets what an unserved path
    gets, the gap the baseline entry acknowledges.
    """
    if _is(_CONFLUENCE_RUN_ANONYMOUSLY, request.method, vendor_path):
        return None
    if not auth.atlassian_caller(request).is_anonymous:
        return None
    if _is(_CONFLUENCE_REFUSED_BY_ACCEPT, request.method, vendor_path):
        return errors_atlassian.confluence_refusal(
            403, errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, request.headers.get("accept")
        )
    if _is(_CONFLUENCE_NOT_PERMITTED, request.method, vendor_path):
        headers = {}
        if vendor_path != _CONFLUENCE_CONNECT_MODULES:
            headers = {
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Expires": "Thu, 01 Jan 1970 00:00:00 GMT",
            }
        return Response(
            errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,
            status_code=403,
            media_type="application/json",
            headers=headers,
        )
    if auth.basic_credential_kind(request) == auth.BASIC_UNPARSEABLE:
        _confluence_caller(request)  # its 401
    return Response(
        errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, status_code=403, media_type="application/json"
    )


#: The Confluence operations that answer in types other than JSON, and which: `audit/export`, whose
#: `Accept` of `application/zip` or `text/csv` reached the caller's refusal with no credential on
#: 2026-10-14 where `application/json`, `text/html` and `application/octet-stream` drew the empty
#: 406. None of the other 136 operations the baseline lists or
#: :data:`_CONFLUENCE_OUTSIDE_THE_DOCUMENT` names drew a 406 for `application/json` that day.
_CONFLUENCE_PRODUCES = tuple(
    (method, pattern, ("application/zip", "text/csv"))
    for method, pattern in published.operations(["GET /wiki/rest/api/audit/export"])
)


def _jaxrs_media_refusal(request: Request, *, checks_type: bool) -> Response | None:
    """What a Confluence JAX-RS service answers a `Content-Type` it will not read, or None:
    Tomcat's 400 page for one Jersey cannot read, or an empty 415 with no `content-type` where
    the service checks the type, as ``errors.atlassian.jaxrs_media_type_refusal`` decides, and the
    400 page for the header sent with more than one value that is not blank; blank ones are left
    out, and the header sent blank alone reads as an empty value. Measured with no credential on
    2026-10-22: the header twice, as `application/json` twice, `text/plain` twice or the two
    together, was the 400 page on `POST template`, on the `audit`, `settings/lookandfeel` and CQL
    search GETs and on `/wiki/rest/api/nosuch`, where the Spring `GET content/{id}` and
    `POST content` gave the 403 they give to one. On `audit` an empty, space or tab value beside
    `application/json` was its 403 and beside `text/plain` its 415, an empty one beside two
    `application/json` the 400 page, and two empty ones beside one `application/json` the 403; two
    empty ones alone were the 400 page there, on `POST template` and on `/wiki/rest/api/nosuch`."""
    values = request.headers.getlist("content-type")
    read = [value for value in values if value.strip(" \t")] or values[:1]
    if len(read) > 1:
        status = 400
    else:
        status = errors_atlassian.jaxrs_media_type_refusal(
            read[0] if read else None, checks_type=checks_type
        )
    if status == 400:
        return Response(
            errors_atlassian.tomcat_page(400),
            status_code=400,
            media_type=errors_atlassian.TOMCAT_MEDIA_TYPE,
            headers={"Content-Language": "en"},
        )
    return None if status is None else Response(status_code=status)


def _refuse_the_search_media_type(request: Request) -> None:
    """Raise what the CQL search answers a `Content-Type` it will not read
    (:func:`_jaxrs_media_refusal`): Tomcat's 400 page, or the empty 415 unless `Accept` is one
    Jersey cannot parse, whose 400 comes first. Measured on Confluence Cloud on 2026-10-22 with a
    credential: `text/plain` under `Accept: application/xml` was the 415 and under
    `Accept: application/json;q=2` the `Accept` 400, and `foo` under either the 400 page."""
    refused = _jaxrs_media_refusal(request, checks_type=True)
    if refused is None or (
        refused.status_code == 415
        and errors_atlassian.jaxrs_cannot_parse(request.headers.get("accept"))
    ):
        return
    raise errors_atlassian.AtlassianError(
        refused.status_code, bytes(refused.body), headers=dict(refused.headers)
    )


def _confluence_jaxrs_media_refusal(request: Request, vendor_path: str) -> Response | None:
    """What a Confluence JAX-RS write (:data:`_CONFLUENCE_JAXRS_WRITES`) or GET
    (:data:`_CONFLUENCE_JAXRS_GETS`) answers a `Content-Type` it will not read, or None, as
    :func:`_jaxrs_media_refusal` gives it: the services that check the type are all but the
    untyped ones of each kind (:data:`_CONFLUENCE_JAXRS_UNTYPED`,
    :data:`_CONFLUENCE_JAXRS_GETS_UNTYPED`)."""
    if _is(_CONFLUENCE_JAXRS, request.method, vendor_path):
        checks_type = not _is(_CONFLUENCE_JAXRS_UNTYPED, request.method, vendor_path)
    elif _is(_CONFLUENCE_JAXRS_GETS, request.method, vendor_path):
        checks_type = not _is(_CONFLUENCE_JAXRS_GETS_UNTYPED, request.method, vendor_path)
    else:
        return None
    return _jaxrs_media_refusal(request, checks_type=checks_type)


def refuse_an_unreadable_confluence_basic(request: Request) -> Response | None:
    """Tomcat's 401 page for a Basic value it cannot read, on a Confluence request no operation
    answers, or None.

    Under `/wiki/rest/` and `/wiki/api/v2/`, real answers an unreadable Basic value with Tomcat's
    401 page, naming the site's OAuth realm in `WWW-Authenticate`: before routing and ahead of the
    charset refusal at a path no operation serves, at a method none publishes and at the v2 API,
    and at each operation as well. A request a served route takes, or a published operation
    covers, is left to :func:`_confluence_caller`, which raises the same page. Paths outside the
    two mounts stay as they are.

    Measured on Confluence Cloud on 2026-10-31, each request on its own cache-busted URL, with
    `Authorization: Basic !!!` and a `Content-Type` of `text/plain;charset=nope` and of
    `text/plain;charset=`: `OPTIONS` and `DELETE` at `space` and at `user/current`, and `GET` at
    `space/{key}/nope`, `/wiki/rest/api`, `/wiki/rest/api/nosuch` and `/wiki/api/v2/spaces`
    answered the 401 page under both. On 2026-11-09, with no `Content-Type`, `OPTIONS space`,
    `GET /wiki/rest/api/nosuch` and `GET /wiki/api/v2/spaces` answered it under an `Accept` of
    none, `*/*`, `application/json` and `text/html`, each with `Content-Language: en` and the
    realm, and answered it to a value with no colon, an empty user, an empty password or a second
    colon as to `Basic !!!`.
    """
    vendor_path = _vendor_path(request.scope["path"])
    if not (vendor_path.startswith("/wiki/rest/") or vendor_path.startswith("/wiki/api/v2/")):
        return None
    if auth.basic_credential_kind(request) != auth.BASIC_UNPARSEABLE:
        return None
    if _a_route_answers(request):
        return None
    if _is(_CONFLUENCE_PUBLISHED, request.method, vendor_path) or _is(
        _CONFLUENCE_OUTSIDE_THE_DOCUMENT, request.method, vendor_path
    ):
        return None
    realm = quote(f"{_site(request)}/wiki", safe="")
    return Response(
        errors_atlassian.tomcat_page(401),
        status_code=401,
        media_type=errors_atlassian.TOMCAT_MEDIA_TYPE,
        headers={"Content-Language": "en", "WWW-Authenticate": f'OAuth realm="{realm}"'},
    )


def refuse_a_spring_confluence_charset(request: Request) -> Response | None:
    """The empty 500 Confluence answers a charset Java cannot name
    (``errors.atlassian.refuse_a_confluence_charset``) wherever its Spring application answers the
    path, or None. That is each path an operation is published at (the baseline's and
    :data:`_CONFLUENCE_OUTSIDE_THE_DOCUMENT`), whichever method reaches it (`OPTIONS` and the 405s
    among them), every path below `/wiki/api/v2/`, and the product's page under `/wiki/rest/`
    (:func:`_confluence_serves_html`). Jersey's paths (the CQL search, :data:`_CONFLUENCE_JAXRS`,
    :data:`_CONFLUENCE_JAXRS_GETS` and its 404) answer the header with Tomcat's 400 page instead,
    and a Basic value Tomcat cannot read is left alone, since real answers it with Tomcat's 401
    first.

    Measured on Confluence Cloud on 2026-10-31 with `text/plain;charset=` and no credential: of the
    147 operations the baseline lists or :data:`_CONFLUENCE_OUTSIDE_THE_DOCUMENT` names, the 102
    Spring ones answered the 500 and the 45 JAX-RS ones the 400 page, and `OPTIONS` at each of
    their 97 paths, and a method none of them publishes at the 95 paths that have one, answered as
    the path's operations did. Of the paths no operation names, `space/{key}/nope`,
    `content/{id}/nope`, `/wiki/rest/api`, `/wiki/rest/` and `/wiki/rest/nope` answered the 500, and
    `/wiki/rest/api/` and `/wiki/rest/api/nosuch` the 400 page. `GET` and `POST` at `spaces` and
    `pages` below `/wiki/api/v2/` answered the 500, and on 2026-11-10 so did `GET` at
    `/wiki/api/v2/` and at `nope`, `spaces/1/nope` and `pages/1` below it, `PUT`, `DELETE` and
    `HEAD` at `pages/1` and `OPTIONS` at `spaces`, where `GET /wiki/api/v2`, with no slash after it,
    answered the v2 API's JSON 404. With `Basic !!!` beside `text/plain;charset=`, `GET`, `HEAD`,
    `OPTIONS` and `DELETE` at `space`, `POST space/{key}/permission` and `GET space/{key}/nope`
    answered the 401.
    """
    if not _spring_answers_confluence(request):
        return None
    refused = errors_atlassian.refuse_a_confluence_charset(request.headers)
    if refused is None:
        return None
    # the vendor's answer to a wrong request, which the telemetry classes by this mark
    request.state.answered_5xx = True
    return Response(refused.body, status_code=refused.status_code)


def refuse_a_spring_confluence_multipart(request: Request) -> Response | None:
    """The 500 Confluence answers a `POST` or a `PUT` whose multipart `Content-Type` names no
    boundary (``errors.atlassian.refuse_a_multipart_write_with_no_boundary``) wherever its Spring
    application answers the path (:func:`_spring_answers_confluence`), in the v2 API's shape below
    `/wiki/api/v2/`, or None.

    Measured on Confluence Cloud on 2026-11-28 with `multipart/form-data` and the body `x`, with a
    credential and with none: a `POST` at `space`, `content`, `space/{key}/permission` and
    `/wiki/rest/api` and at `label`, `restriction`, `property`, `version` and `child/attachment`
    below `content/{id}`, a `PUT` at `space/{key}`, `content`, `content/{id}` and
    `content/{id}/property/x`, and below `/wiki/api/v2/` a `POST` at `pages`, `spaces`, `blogposts`,
    `footer-comments` and `nosuch` and a `PUT` at `pages/{id}` answered the 500, and with no
    credential so did a `POST` at `content/{id}`, `space/{key}/nope` and `/wiki/rest/nope`. A `POST`
    at `contentbody/convert/storage` answered Jersey's empty 415, at `search` its empty 405, and at
    `/wiki/rest/api/` and `/wiki/rest/api/nosuch` its 404. A `GET` at `pages` below `/wiki/api/v2/`
    and a `DELETE` at `content/{id}`, with a credential and with none, and with none a `HEAD` and an
    `OPTIONS` at `content`, an `OPTIONS` at `pages` and a `DELETE` at `pages/{id}` below
    `/wiki/api/v2/`, answered no 500. `multipart/form-data; charset=` was the charset's empty 500
    (:func:`refuse_a_spring_confluence_charset`), and a `Basic !!!` beside the type Tomcat's 401.
    """
    if request.method not in ("POST", "PUT") or not _spring_answers_confluence(request):
        return None
    refused = errors_atlassian.refuse_a_multipart_write_with_no_boundary(
        request.headers, v2=_vendor_path(_echoed_path(request)).startswith("/wiki/api/v2/")
    )
    if refused is None:
        return None
    # the vendor's answer to a wrong request, which the telemetry classes by this mark
    request.state.answered_5xx = True
    return Response(refused.body, status_code=refused.status_code, headers=refused.headers)


def _spring_answers_confluence(request: Request) -> bool:
    """Whether Confluence's Spring application answers ``request``'s path, which
    :func:`refuse_a_spring_confluence_charset` names and measures, under a Basic value Tomcat can
    read or none."""
    vendor_path = _vendor_path(request.scope["path"])
    # with its trailing slash, which the routed path has lost: `/wiki/rest/api/` is Jersey's 404
    # where `/wiki/rest/api` is the page
    sent = _vendor_path(_echoed_path(request))
    if not (sent.startswith("/wiki/rest/") or sent.startswith("/wiki/api/v2/")):
        return False
    if _is(_CONFLUENCE_JAXRS, None, vendor_path) or _is(_CONFLUENCE_JAXRS_GETS, None, vendor_path):
        return False
    spring = (
        sent.startswith("/wiki/api/v2/")
        or _is(_CONFLUENCE_PUBLISHED, None, vendor_path)
        or _is(_CONFLUENCE_OUTSIDE_THE_DOCUMENT, None, vendor_path)
        or _confluence_serves_html(sent)
    )
    return spring and auth.basic_credential_kind(request) != auth.BASIC_UNPARSEABLE


async def _published_answer(request: Request, vendor_path: str) -> Response | None:
    """What real answers before an operation it publishes at ``vendor_path`` and no route here
    serves runs for this caller, or None where it would run, which is where Backlot has nothing to
    give but the gap the baseline's `missing` operation acknowledges.

    Jira checks the request's media type where the operation does, for any caller the gateway lets
    through (:func:`_jira_media_refusal`), then `Accept` (``errors.atlassian.not_acceptable``, asked
    of no caller where the operation's entry says ``"accept": "unchecked"``, which was measured with
    no credential), then refuses a caller with no credential it resolves where the operation will
    not run anonymously, and any `OPTIONS` on one (:func:`_jira_unauthenticated`), each measured
    2026-09-30 and the `Accept` check's place 2026-10-13; where the operation runs and is one of
    :data:`_JIRA_ISSUE_WRITES` or :data:`_JIRA_ROLE_WRITES`, its lookup of a key that names nothing
    the caller can see is its 404, and a role write's is followed by the 401
    :func:`_require_project_admin` gives. The operation is the one :func:`_jira_operation` names.

    Confluence answers a Basic value it cannot read with Tomcat's 401 first, then fails an
    attachment write whose multipart request its parser cannot read
    (``errors.atlassian.refuse_a_multipart_it_cannot_read``), then checks the media type where the
    operation does (:data:`_CONFLUENCE_CONSUMES`, and its JAX-RS operations their own way,
    :func:`_confluence_jaxrs_media_refusal`), then `Accept` (on every operation but
    :data:`_CONFLUENCE_REFUSED_BY_ACCEPT`, and with no body on the JAX-RS ones), then refuses a
    caller with no credential it resolves on every operation but :data:`_CONFLUENCE_RUN_ANONYMOUSLY`
    (:func:`_confluence_refusal`); the 401's place was measured 2026-10-12 with an undecodable value
    and with one holding no colon, each with a body of a type the operation does not take, and the
    `Accept` check's 2026-10-13. A credentialled caller's attachment write is then checked before
    it runs (``errors.atlassian.refuse_a_credentialled_attachment_write``).
    """
    method = request.method
    # `request.url.path` here classifies the path by product and mount only; nothing echoes it (the
    # refusals below carry no path, and `_echoed_path` reads the raw spelling where one does)
    if errors_atlassian.is_confluence(request.url.path):
        if method == "OPTIONS" or not (
            _is(_CONFLUENCE_PUBLISHED, method, vendor_path)
            or _is(_CONFLUENCE_OUTSIDE_THE_DOCUMENT, method, vendor_path)
        ):
            return None
        if auth.basic_credential_kind(request) == auth.BASIC_UNPARSEABLE:
            _confluence_caller(request)  # Tomcat's 401, ahead of the media-type check too
        for verb, pattern, consumes in _CONFLUENCE_CONSUMES:
            if verb == method and pattern.fullmatch(vendor_path):
                if "multipart/form-data" in consumes:
                    unreadable = errors_atlassian.refuse_a_multipart_it_cannot_read(
                        request.headers, await request.body()
                    )
                    if unreadable is not None:
                        raise unreadable
                refused = errors_atlassian.refuse_a_confluence_media_type(request.headers, consumes)
                if refused is not None:
                    raise refused
        accept = request.headers.get("accept")
        jaxrs = _confluence_jaxrs_media_refusal(request, vendor_path)
        # Jersey parses `Accept` after Tomcat reads the body's type and before it matches it: a
        # header it cannot parse is its 400 ahead of the empty 415 (2026-10-14)
        if jaxrs is not None and not (
            jaxrs.status_code == 415 and errors_atlassian.jaxrs_cannot_parse(accept)
        ):
            return jaxrs
        if not _is(_CONFLUENCE_REFUSED_BY_ACCEPT, method, vendor_path):
            produces = next(
                (
                    made
                    for verb, pattern, made in _CONFLUENCE_PRODUCES
                    if verb == method and pattern.fullmatch(vendor_path)
                ),
                errors_atlassian.JSON_ONLY,
            )
            _refuse_the_accept(
                request,
                errors_atlassian.not_acceptable(
                    request.url.path,
                    accept,
                    jaxrs=_is(_CONFLUENCE_NOT_PERMITTED, method, vendor_path)
                    or _is(_CONFLUENCE_RUN_ANONYMOUSLY, method, vendor_path),
                    produces=produces,
                ),
            )
        refusal = _confluence_refusal(request, vendor_path)
        if refusal is not None:
            return refusal
        if _is(_CONFLUENCE_ATTACHMENT_WRITES, method, vendor_path):
            refused = errors_atlassian.refuse_a_credentialled_attachment_write(
                method, request.headers, await request.body()
            )
            if refused is not None:
                raise refused
        return None
    if not errors_atlassian.serves_the_jira_api(request.url.path):
        return None
    operation = _jira_operation(method, vendor_path)
    refused = _jira_media_refusal(request, operation)
    if refused is not None:
        raise refused
    entry = _JIRA_ENTRIES.get(operation) if operation is not None else None
    if entry is not None and entry.get("accept") != "unchecked":
        _refuse_the_accept(
            request,
            errors_atlassian.not_acceptable(
                _echoed_path(request),
                request.headers.get("accept"),
                produces=tuple(entry.get("produces", errors_atlassian.JSON_ONLY)),
            ),
        )
    if operation in _JIRA_ROLE_WRITES:
        _role_id(request, vendor_path.split("/")[7])
    if auth.atlassian_caller(request).is_anonymous and (
        operation in _JIRA_REFUSED
        or (method == "OPTIONS" and _is(_JIRA_PUBLISHED, None, vendor_path))
    ):
        return _jira_unauthenticated(request)
    if operation in _JIRA_ISSUE_WRITES:
        _require_issue(request, auth.conn(request), vendor_path.split("/")[5])
    elif operation in _JIRA_ROLE_WRITES:
        _require_project_admin(request, auth.conn(request), vendor_path.split("/")[5])
    return None


#: The start of the `orderBy` refusal (:func:`_jira_order_desc`), which real writes as it writes an
#: answer, where its other refusals are written by what refused them.
_JIRA_ORDER_REFUSAL = f"The field to order by should be one of [{_JIRA_ORDER_FIELD}]."


def spring_write_failure(request: Request, status: int, headers, body: bytes) -> Response | None:
    """What real answers where a Spring service fails to write an answer under the request's
    `Accept` (``errors.atlassian.quality_spring_cannot_copy``), given the answer this server built,
    or None where real answers as it would have. Measured 2026-10-13 under `application/json;Q=2`
    on every route here and on each refusal below.

    Jira: a JSON answer that succeeded, the 401 it answers a caller with no credential, and the
    `orderBy` refusal are its 500 page (``errors.atlassian.jira_oops_page``; an `OPTIONS` gets the
    500 with no body and seven methods in `Allow` its 401 picker gives a wildcard it has no type
    for). Its other refusals are written as they would have been.

    Confluence: a JSON answer that succeeded is a 400 with no body; a refusal Spring raised itself
    (the `errors` list of a 405 or a 415, a `org.springframework` exception, the anonymous 403) is
    Tomcat's page for its status, as an `Accept` taking no JSON draws it, or the product's HTML
    404 page for a 404; a refusal the API's own service layer raised is its status with no body; an
    `OPTIONS` is Tomcat's 403 page. What :func:`_confluence_not_found` answers is not Spring's to
    write, an `OPTIONS` included: the product's page stands under `Q=2` and under
    `application/json;q=0.5;Q=2;q=0.5`, and so does the JAX-RS 404 under that second header, which
    Jersey reads (JSON, and XML under `*/*;q=0.5;Q=2;q=0.5`), where under `application/json;Q=2`,
    which Jersey cannot read, it is the empty 500 that function gives (2026-10-16). `search` reads
    the `q` itself (``errors.atlassian._jaxrs_accept``), and the 401 for a Basic value Confluence
    cannot read is Tomcat's page either way, on an `OPTIONS` as well: under `application/json;Q=2`,
    `OPTIONS` at `space` and at `content/{id}` with `Authorization: Basic !!!` answered it
    (2026-10-16).
    """
    media_type = headers.get("content-type") or ""
    is_json = media_type.startswith("application/json")
    # the decoded path picks the product, the service and the page's headers; nothing echoes it
    if not errors_atlassian.is_confluence(request.url.path):
        gate = status == 401 and "www-authenticate" in headers
        refusal = status == 400 and is_json and _JIRA_ORDER_REFUSAL.encode() in body
        if not (gate or refusal or (200 <= status < 300 and is_json)):
            return None
        kept = {"WWW-Authenticate": headers["www-authenticate"]} if gate else {}
        media = errors_atlassian.JIRA_OOPS_MEDIA_TYPE
        if request.method == "OPTIONS":
            allow = {"Allow": errors_atlassian._JIRA_NO_TYPE_ALLOW}
            return Response(b"", status_code=500, media_type=media, headers={**kept, **allow})
        return Response(_jira_oops_page(request), status_code=500, media_type=media, headers=kept)
    vendor_path = _vendor_path(request.url.path)
    if vendor_path.startswith("/wiki/rest/api/search"):
        return None
    if request.scope.get("atlassian_outside_spring"):
        return None
    if status == 401:
        return None
    if request.method == "OPTIONS":
        return errors_atlassian.confluence_refusal(403, b"", "text/html")
    if not is_json:
        return None
    if 200 <= status < 300:
        return Response(b"", status_code=400)
    refused = json.loads(body)
    message = refused.get("message", "") if isinstance(refused, dict) else ""
    spring = isinstance(refused.get("errors"), list) or message.startswith(
        ("org.springframework.", "com.atlassian.confluence.mvc.rest.common.exception.")
    )
    if not spring:
        return Response(b"", status_code=status)
    if status == 404:
        return Response(
            errors_atlassian.HTML_NOT_FOUND, 404, media_type=errors_atlassian.HTML_MEDIA_TYPE
        )
    page_headers = {}
    if status == 405:
        page_headers = dict(
            errors_atlassian.method_not_allowed(request.url.path, request.method).headers
        )
    elif status == 415:
        for verb, pattern, consumes in _CONFLUENCE_CONSUMES:
            if verb == request.method and pattern.fullmatch(vendor_path):
                page_headers = {"Accept": ", ".join(consumes)}
    return errors_atlassian.confluence_refusal(status, b"", "text/html", page_headers)


def spring_sort_failure(request: Request, status: int, headers, body: bytes) -> Response | None:
    """The answer that replaces this server's where Spring fails as it sorts the request's `Accept`
    (``errors.atlassian.spring_cannot_sort``), or None where what answers comes before Spring.
    Measured 2026-10-14 with `application/json;Q=abc, text/plain` and its kin on each answer below.

    Spring sorts before it picks a handler, so every answer it would give is replaced, the 404s,
    405s, 406s and 415s among them: on Jira by its 500 page (``errors.atlassian.jira_oops_page``)
    with no `WWW-Authenticate`, an `OPTIONS` by the empty 500 and seven methods in `Allow`, whatever
    the credential; on Confluence by an empty 500 with no `content-type`. What comes before Spring
    stands: the gateway's Connect-token 403, Jira's redirect of an unsupported browser
    (:func:`unsupported_browser_redirect`, a `GET` and an `OPTIONS` on 2026-11-17), Tomcat's 401
    for an unreadable Basic value, and on Confluence's JAX-RS services Jersey's own reading of the
    header, its 400 (``errors.atlassian.not_acceptable``) or the 404's 500.
    """
    if not errors_atlassian.is_confluence(request.url.path):
        if request.scope.get("atlassian_unsupported_browser"):
            return None
        if status == 403 and auth.atlassian_bearer_unreadable(request):
            return None
        media = errors_atlassian.JIRA_OOPS_MEDIA_TYPE
        if request.method == "OPTIONS":
            allow = {"Allow": errors_atlassian._JIRA_NO_TYPE_ALLOW}
            return Response(b"", status_code=500, media_type=media, headers=allow)
        return Response(_jira_oops_page(request), status_code=500, media_type=media)
    jersey = status == 400 and (headers.get("content-type") or "").startswith("text/plain")
    if status in (401, 500) or jersey:
        return None
    return Response(b"", status_code=500)


def _vendor_path(path: str) -> str:
    return (
        path[len(errors_atlassian.PREFIX) :] if path.startswith(errors_atlassian.PREFIX) else path
    )


def _echoed_path(request: Request) -> str:
    """The path a refusal names, which is not always the one that was routed.

    Real collapses an interior run of slashes in what it echoes and keeps a trailing one, where
    routing ignores both, and keeps some escapes as sent, where routing decodes every one
    (``errors.atlassian.echoed_spelling``). Measured 2026-10-10 on Jira's 415, conversion 400 and
    405, each of which keeps the trailing slash in `instance`.
    """
    return request.scope.get("atlassian_echo_path", request.url.path)


def _wants_json(request: Request) -> bool:
    """Whether Confluence's JAX-RS 404 is JSON (``errors.atlassian.jaxrs_picks_json``)."""
    return errors_atlassian.jaxrs_picks_json(request.headers.get("accept"))


def _confluence_serves_html(vendor_path: str) -> bool:
    """Whether real answers this unmatched Confluence path with the product's page.

    Anything under `/wiki` that is not under `/wiki/rest/api/` and is not a plugin mount
    (:data:`_CONFLUENCE_PLUGIN_MOUNT`) is the page (`/wiki/rest/nope`, `/wiki/nope`, and
    `/wiki/rest/api` itself, where `/wiki/rest/api/` with the slash is the API's 404). Under the
    API mount it is the page only below one of :data:`_CONFLUENCE_HTML_RESOURCES` and outside
    :data:`_CONFLUENCE_JAXRS_PREFIXES`.
    """
    if _CONFLUENCE_PLUGIN_MOUNT.match(vendor_path):
        return False
    api = f"{errors_atlassian.WIKI[len(errors_atlassian.PREFIX) :]}/rest/api"
    if not vendor_path.startswith(f"{api}/"):
        return True
    rest = vendor_path[len(api) + 1 :]
    head, _, tail = rest.partition("/")
    return (
        bool(tail)
        and head in _CONFLUENCE_HTML_RESOURCES
        and not rest.startswith(_CONFLUENCE_JAXRS_PREFIXES)
    )


#: The versions Confluence's plugins REST API is mounted at under `/wiki/rest/plugins/`, the two
#: measured as mounts on 2026-11-10 (`plugins/1/x` is the product's page), in any ASCII case
#: (:func:`_confluence_plugins_answer` says where `latest` in another case stands).
_CONFLUENCE_PLUGINS_MOUNT = re.compile(
    r"^/wiki/rest/((?ai:plugins/(?:1\.0|latest)))/(?:([^/]+)/?)?$"
)

#: The methods the plugins REST API names in `Allow` on its 405 one segment below the mount,
#: measured 2026-11-15 on `POST plugins/1.0/x` with no credential.
_CONFLUENCE_PLUGINS_ALLOW = "HEAD,DELETE,GET,OPTIONS,PUT"


def _confluence_plugins_answer(request: Request, vendor_path: str) -> Response | None:
    """What Confluence's plugins REST API answers at its mount and one segment below it, or None
    where it does not answer (two segments below the mount is JAX-RS's 404, and the installed
    apps a caller with a credential reads at the mount itself are not copied, since no corpus
    holds apps, though a `HEAD` there is refused).

    Measured on Confluence Cloud on 2026-11-10 and 2026-11-15: a caller with no credential is the
    403 (``errors.atlassian.PLUGINS_NOT_PERMITTED``) at the mount and one segment below it; a caller
    with one is refused for the segment, as the task error (``errors.atlassian.PLUGINS_TASK_ERROR``)
    where it does not end in `-key` (`x-KEY` among them) and as an empty 404 under the plugin type
    where it does and names no app (`-key` alone among them), with a slash after the segment or
    none.

    `plugins/1.0/` is the mount in any case, and `plugins/latest/` in this case alone: in another
    (`PLUGINS/latest/`, `plugins/Latest/`) `latest` is the one segment itself, and a segment below
    it is JAX-RS's 404. Measured 2026-11-15 and 2026-12-16 on four spellings of the first and eight
    of the second.

    Ahead of all three, `Accept` is read as Jersey reads it, against the one type the path produces:
    `application/vnd.atl.plugins.installed+json` at the mount, the plugin type one segment below it.
    `application/json`, `text/html` and `foo` are an empty 406 with no `content-type`, and
    `application/json;q=2`, which Jersey cannot parse, is the 400 of
    ``errors.atlassian.not_acceptable``. Measured 2026-11-15 and 2026-12-16 with a credential and
    without one.

    A write one segment below the mount with no credential, measured 2026-11-15: `POST` on `x` is an
    empty 405 naming :data:`_CONFLUENCE_PLUGINS_ALLOW`, `PUT` on `x-key` with
    `Content-Type: application/json` an empty 415, and `DELETE` on `x-key` the 403. A write with a
    credential was not measured, since `x-key` would name an app, and stays JAX-RS's 404.

    A `HEAD` at the mount itself with a credential, measured 2026-12-16 at `plugins/1.0/` and
    `plugins/latest/` with `Accept: */*`, is a 403 on `application/vnd.atl.plugins.error+json` with
    no body, where the `GET` beside it lists the installed apps. `Accept` is read ahead of it as it
    is ahead of the three above: on 2026-12-16 and 2026-12-17 a `HEAD` there with a credential was
    the 406 under `application/json`, `text/html` and `foo`, and the 400 under
    `application/json;q=2`. One segment below the mount, and with no credential, a `HEAD` answered
    what the `GET` does.
    """
    match = _CONFLUENCE_PLUGINS_MOUNT.match(vendor_path)
    if match is None:
        return None
    mount, segment = match.groups()
    if mount != "plugins/latest" and mount.lower() == "plugins/latest":
        if segment is not None:
            return None
        segment = "latest"
    anonymous = auth.atlassian_caller(request).is_anonymous
    accept = request.headers.get("accept")
    if request.method != "GET":
        if not anonymous or segment is None or errors_atlassian.jaxrs_cannot_parse(accept):
            return None
        if request.method == "POST":
            return Response(status_code=405, headers={"Allow": _CONFLUENCE_PLUGINS_ALLOW})
        if request.method == "PUT":
            return Response(status_code=415)
        if request.method == "DELETE":
            return Response(
                errors_atlassian.PLUGINS_NOT_PERMITTED,
                status_code=403,
                media_type="application/json",
            )
        return None
    produces = (
        "application/vnd.atl.plugins.installed+json"
        if segment is None
        else errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE
    )
    refused = errors_atlassian.not_acceptable(
        request.url.path, accept, jaxrs=True, produces=(produces,)
    )
    if refused is not None:
        if refused.status_code == 406:
            request.state.confluence_plugins_406 = True
        if refused.status_code == 500:
            request.state.answered_5xx = True  # Jersey's, not this server's
        return Response(refused.body, status_code=refused.status_code, headers=refused.headers)
    if anonymous:
        return Response(
            errors_atlassian.PLUGINS_NOT_PERMITTED, status_code=403, media_type="application/json"
        )
    if segment is None:
        if getattr(request.state, "answering_head", False):
            return Response(
                b"", status_code=403, media_type=errors_atlassian.PLUGINS_ERROR_MEDIA_TYPE
            )
        return None
    if segment.endswith("-key"):
        return Response(b"", status_code=404, media_type=errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE)
    return Response(
        errors_atlassian.PLUGINS_TASK_ERROR,
        status_code=400,
        media_type=errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE,
    )


def _confluence_not_found(request: Request) -> Response:
    """Confluence's answer for a path it serves nothing at: the page, JAX-RS's own 404, its empty
    405 for a method a path does not take (:data:`_CONFLUENCE_JAXRS_NOT_TAKEN`), or the plugins REST
    API's refusal at its mount (:func:`_confluence_plugins_answer`). None is Spring's to write,
    which the request is marked with for :func:`spring_write_failure`."""
    request.scope["atlassian_outside_spring"] = True
    vendor_path = _vendor_path(_echoed_path(request))
    if _confluence_serves_html(vendor_path):
        return Response(
            errors_atlassian.HTML_NOT_FOUND,
            status_code=404,
            media_type=errors_atlassian.HTML_MEDIA_TYPE,
        )
    refused = _jaxrs_media_refusal(request, checks_type=False)
    if refused is not None:
        # ahead of this 404 and of the 500 below, measured 2026-10-19 on `/wiki/rest/api/nosuch`
        # with `foo`, `application/json;x=` and an empty value and 2026-10-22 with `foo` under
        # `Accept: application/json;q=2`, where a type Jersey reads leaves both alone; the page
        # above answered `foo` as it answers no type
        return refused
    plugins = _confluence_plugins_answer(request, vendor_path)
    if plugins is not None:
        return plugins
    if errors_atlassian.jaxrs_cannot_parse(request.headers.get("accept")):
        # Jersey fails to write its 404 under an `Accept` it cannot parse: an empty 500 with no
        # `content-type`, measured 2026-10-14 on `nopesuchroute` and `nope/deeper` with `q=2`, a
        # blank member and `;foo`, with a credential and without one, and 2026-10-16 with U+00A0
        request.state.answered_5xx = True  # the vendor's own answer, not this server's
        return Response(b"", status_code=500)
    # the path as routed, which a slash after it is no part of
    routed = _vendor_path(request.scope["path"])
    for operations, allow in _CONFLUENCE_JAXRS_NOT_TAKEN:
        if _is(operations, request.method, routed):
            return Response(status_code=405, headers={"Allow": allow})
    url = f"{_site(request)}{vendor_path}"
    # the query as it arrived, for the reason `normalise_the_slashes_in_an_atlassian_path` reads
    # the path from the scope
    if query := request.scope.get("query_string", b"").decode("latin-1"):
        url = f"{url}?{errors_atlassian.echoed_query(query)}"
    media_type, body = errors_atlassian.jaxrs_not_found(url, as_json=_wants_json(request))
    # JAX-RS's 404 says `no-transform` in both shapes and the page says nothing, measured 2026-09-30
    # with a credential and without one
    return Response(
        body, status_code=404, media_type=media_type, headers={"Cache-Control": "no-transform"}
    )


def _options_answer(request: Request) -> Response:
    """What an `OPTIONS` on a path one of the routes above serves answers.

    The two products split again. Jira answers 200 with an empty `text/html` body, an empty
    `Accept-Patch` and an `Allow` naming the VENDOR's methods for that route — `PUT` and `DELETE`
    on an issue, `POST` on `field` — which Backlot serves none of: the header describes the
    endpoint a client is asking about, so it is copied rather than derived from what this server
    happens to implement (`errors.atlassian.jira_options_allow`). Confluence answers 404 in the
    `errors` list its 405 uses, by `Accept` (``errors.atlassian.CONFLUENCE_OPTIONS_NOT_FOUND``,
    ``errors.atlassian.confluence_options``), but on `search` (:func:`_search_options`). Measured on
    Atlassian Cloud over every route here, `child/attachment` on 2026-10-10 and the others on
    2026-09-22.

    Jira's 200 is for a caller whose credential resolves. Anyone else — no credential, the Basic
    pair it rejects, an unknown scheme, and here an unreadable bearer too, which a `GET` draws the
    Connect-token 403 with — gets Jira's 401 (:func:`_jira_unauthenticated`), measured
    2026-09-30 on `serverInfo` and an issue with each of those four. Confluence's answer does not
    depend on the credential.
    """
    path = request.url.path
    if errors_atlassian.is_confluence(path):
        if _vendor_path(path) == errors_atlassian.CONFLUENCE_OPTIONS_BY_ACCEPT:
            return _search_options(request)
        return errors_atlassian.confluence_options(path, request.headers.get("accept"))
    if auth.atlassian_caller(request).is_anonymous:
        return _jira_unauthenticated(request)
    return _jira_options(errors_atlassian.jira_options_allow(path))


def _jira_options(allow: str | None) -> Response:
    """Jira's 200 to an `OPTIONS` from a caller whose credential resolves, `Allow` naming
    ``allow`` where it is not None."""
    # present with nothing after the colon, on every Jira `OPTIONS` measured: empty is the value
    headers = {"Accept-Patch": ""}
    if allow is not None:
        headers["Allow"] = allow
    return Response(
        b"", status_code=200, media_type=errors_atlassian.JIRA_OPTIONS_MEDIA_TYPE, headers=headers
    )


def _jira_outside_the_document(request: Request, vendor_path: str) -> Response | None:
    """What real answers at a path where it serves an operation of
    :data:`_JIRA_OUTSIDE_THE_DOCUMENT`, as measured there, or None where the URL's 404 answers.

    A method it does not serve there is the 405, `Allow` naming the ones it does, whoever asks. The
    ones it does are then the 406 for an `Accept` that admits no JSON
    (``errors.atlassian.not_acceptable``), whoever asks, and they and an `OPTIONS` are the 401
    (:func:`_jira_unauthenticated`) for a caller with no credential it resolves. For a caller whose
    credential resolves, an `OPTIONS` is real's 200 and a write the gap, the URL's 404, which is
    None here as it is at any other path.
    """
    methods = [
        verb for verb, pattern in _JIRA_OUTSIDE_THE_DOCUMENT if pattern.fullmatch(vendor_path)
    ]
    if not methods:
        return None
    if request.method != "OPTIONS" and request.method not in methods:
        raise errors_atlassian.method_not_allowed(_echoed_path(request), request.method)
    if request.method in methods:
        _refuse_the_accept(
            request,
            errors_atlassian.not_acceptable(_echoed_path(request), request.headers.get("accept")),
        )
    if auth.atlassian_caller(request).is_anonymous:
        return _jira_unauthenticated(request)
    if request.method == "OPTIONS":
        return _jira_options(_JIRA_OUTSIDE_THE_DOCUMENT_OPTIONS_ALLOW)
    return None


#: The WADL Jersey writes for `search`, with the site where real's names its own; read once.
_SEARCH_WADL = (_PACKAGE / "data" / "confluence_search_options.wadl").read_text(encoding="utf-8")


def _search_options(request: Request) -> Response:
    """Confluence's `search` answers an `OPTIONS` the way JAX-RS does, by what `Accept` asks for.

    Measured 2026-09-30, the same with a credential and without one: `*/*` and `application/xml`
    are 200 `application/xml` with the resource's WADL (3016 bytes on the site, the same bytes on
    every one of six), a request with no `Accept` header at all is the same document as
    `application/vnd.sun.wadl+xml`, and `application/json` and `text/html` are 204 with no body.
    All name the three methods in `Allow`. A header Jersey cannot parse is its 400
    (``errors.atlassian._jaxrs_accept``; `application/json;Q=2`, 2026-10-13).
    """
    headers = {"Allow": errors_atlassian.CONFLUENCE_SEARCH_OPTIONS_ALLOW}
    accept = request.headers.get("accept")
    # the decoded path picks the product only
    unparsed = errors_atlassian.not_acceptable(request.url.path, accept, jaxrs=True)
    if unparsed is not None and unparsed.status_code in (400, 500):
        if unparsed.status_code == 500:
            request.state.answered_5xx = True  # Jersey's, not this server's
        raise unparsed
    if accept is None:
        media_type = "application/vnd.sun.wadl+xml"
    elif "*/*" in accept or "application/xml" in accept:
        media_type = "application/xml"
    else:
        return Response(status_code=204, headers=headers)
    body = _SEARCH_WADL.replace("{site}", _site(request))
    return Response(body, status_code=200, headers={**headers, "Content-Type": media_type})


#: A stub for the Jira web app's own pages, which real serves at `/browse/…` as a client-side shell
#: whose script tags name the deploy; the status and the media type are what this copies.
_JIRA_WEB_PAGE = "<!DOCTYPE html><html><head><title>Jira</title></head><body></body></html>"

#: A stub for the Confluence web app's own page, which real serves under `/wiki/spaces/` as an
#: 842,933-byte client-side shell; the status and the media type are what this copies.
_CONFLUENCE_WEB_PAGE = (
    "<!DOCTYPE html><html><head><title>Confluence</title></head><body></body></html>"
)


def _confluence_web_app_page(request: Request, vendor_path: str) -> Response | None:
    """The Confluence web app's page where real serves it to a `GET` under `/wiki/spaces/`, or None
    where it does not.

    Measured on Confluence Cloud on 2026-10-13: with a credential `spaces/NOSUCH` and
    `spaces/MFS/overview` answered 200 on `text/html; charset="utf-8"` with the same page shell,
    whatever the key. With no credential `spaces/NOSUCH` was the login redirect
    :func:`unmatched_path` gives, and `spaces/NO%2FSUCH` and `spaces/A%5CB`, a path holding an
    encoded slash or backslash, answered the page.
    """
    if request.method != "GET" or not vendor_path.startswith("/wiki/spaces/"):
        return None
    # as sent, where an encoded slash can still be told from a decoded one
    sent = _vendor_path(_echoed_path(request)).lower()
    if auth.atlassian_caller(request).is_anonymous and "%2f" not in sent and "%5c" not in sent:
        return None
    return Response(_CONFLUENCE_WEB_PAGE, headers={"Content-Type": 'text/html; charset="utf-8"'})


def unsupported_browser_redirect(request: Request) -> Response:
    """Jira's answer to a request from a browser it does not support
    (``errors.atlassian.is_unsupported_browser``): `302 Found` with no body and no `content-type`,
    to the page on the site's own origin, the query not carried. Measured on a Jira Cloud site on
    2026-11-16 on every REST mount, every method, any credential short of a Bearer and none;
    `/wiki` answered the same `User-Agent` as any other."""
    location = f"{_site(request)}{errors_atlassian.UNSUPPORTED_BROWSER_PAGE}"
    return Response(status_code=302, headers={"Location": location})


def _site_surface(request: Request) -> Response:
    """What the site answers outside both API mounts, measured on 2026-09-30.

    The root is a 302: to `/login.jsp?os_destination=<the URL asked for>` for a caller with no
    credential and to `/jira/for-you` for one whose credential resolves, the query carried along.
    `/browse` is the Jira web app: 200, `text/html;charset=UTF-8` at `/browse` itself, a 55-byte
    `text/html` shell at `/browse/`, and below it `text/html` for a caller with no credential and
    `text/html; charset=utf-8` for one — a key that names nothing included. Everything else is
    Jira's own not-found page (``errors.atlassian.JIRA_SITE_HTML_MEDIA_TYPE``), with a credential
    and without one. What is not copied: a caller whose credential resolves is redirected from
    `/browse` to a project it last looked at, which Backlot has no record of, so it gets the
    anonymous page.
    """
    echoed = _vendor_path(_echoed_path(request))
    site = _site(request)
    query = f"?{request.url.query}" if request.url.query else ""
    anonymous = auth.atlassian_caller(request).is_anonymous
    if echoed == "/":
        if anonymous:
            destination = quote(f"{site}/{query}", safe="")
            return Response(
                status_code=302,
                headers={"Location": f"{site}/login.jsp?os_destination={destination}"},
            )
        return Response(status_code=302, headers={"Location": f"{site}/jira/for-you{query}"})
    if echoed == "/browse":
        return Response(_JIRA_WEB_PAGE, media_type=errors_atlassian.HTML_MEDIA_TYPE)
    if echoed.startswith("/browse/"):
        if echoed == "/browse/" or anonymous:
            media_type = "text/html"
        else:
            media_type = "text/html; charset=utf-8"
        return Response(_JIRA_WEB_PAGE, headers={"Content-Type": media_type})
    return Response(
        errors_atlassian.HTML_NOT_FOUND,
        status_code=404,
        media_type=errors_atlassian.JIRA_SITE_HTML_MEDIA_TYPE,
    )


@unmatched_router.api_route("/{rest:path}", methods=_UNMATCHED_METHODS)
async def unmatched_path(request: Request, rest: str) -> Response:
    """What either product answers for a path no route above serves, and for a method they do not.

    Mounted after `router`, so a request one of those routes answers never arrives here; what does
    is a path with no route at all, or a method a route does not declare, which Starlette would
    otherwise refuse before any vendor code ran.

    A path with no route is Jira's RFC 7807 `No endpoint <METHOD> <path>.` (see
    `errors.atlassian.no_endpoint`) or Confluence's own pair of shapes (see
    :func:`_confluence_not_found`), and an `OPTIONS` on such a path is that same answer — measured
    on both products 2026-09-22. Where Jira's documents publish operations at a path no route
    serves, a method other than `OPTIONS` that they do not publish there is the 405 instead, `Allow`
    naming the ones they do (`errors.atlassian.jira_allow`): measured on Jira Cloud 2026-10-19 with
    `DELETE`, `PUT` and `POST` on `myself`, `instance/license` and `invalid-jqls-access-log`, for a
    caller with no credential, a failing pair and a credential alike, ahead of the anonymous 401 and
    of `myself`'s `Accept` 406, and on 2026-11-24 with an unknown scheme, where a bearer real cannot
    read is the Connect-token 403 first. Where real serves operations its documents do not publish
    (:data:`_JIRA_OUTSIDE_THE_DOCUMENT`), the path answers as :func:`_jira_outside_the_document`
    says. A method a route does not declare is the 405 each product answers
    (`errors.atlassian.method_not_allowed`, measured too), raised here because this route takes
    every method on every path it owns and so receives that request; `OPTIONS` is the exception, and
    :func:`_options_answer` is what real gives it.

    Those are the answers where the vendor publishes nothing for the method at the path. An
    operation it does publish is looked at first, at a served route's path as at any other, since
    real reaches it whether or not Backlot serves it (:func:`_published_answer`); a caller it would
    run for gets the answer above, and a write :data:`_CONFLUENCE_CONVERSION_WRITES` names gets the
    answer of a path with no route though a route serves the GET on its path. Outside both API
    mounts the site is its web app (:func:`_site_surface`).
    """
    # the path as routed, not `request.url.path`: parsing the URL again drops a decoded newline or
    # tab and ends the path at a decoded `#`, so `myse%0Alf` would be looked up as `myself`
    path = request.scope["path"]
    vendor_path = _vendor_path(path)
    served = _some_atlassian_route_matches(request)
    if served and request.method == "OPTIONS":
        return _options_answer(request)
    answer = await _published_answer(request, vendor_path)
    if answer is not None:
        return answer
    if served and not _is(_CONFLUENCE_CONVERSION_WRITES, request.method, vendor_path):
        raise errors_atlassian.method_not_allowed(_echoed_path(request), request.method)
    if errors_atlassian.is_confluence(path):
        web_app = _confluence_web_app_page(request, vendor_path)
        if web_app is not None:
            return web_app
        if (
            auth.atlassian_caller(request).is_anonymous
            and vendor_path.startswith("/wiki/")
            and not vendor_path.startswith("/wiki/rest")
        ):
            # the web app, not an API: a caller with no credential is sent to log in (`/wiki/nope`,
            # measured 2026-09-30; with a credential it is the page below), `dest-url` quoting the
            # path as `null for uri:` spells it and the query as sent (`/wiki/nope%3Fx?a=1` gives
            # `%2Fwiki%2Fnope%253Fx%3Fa%3D1`, 2026-10-17)
            query = request.scope.get("query_string", b"").decode("latin-1")
            asked = quote(
                f"{_vendor_path(_echoed_path(request))}{'?' + query if query else ''}", safe=""
            )
            return Response(
                status_code=302,
                headers={
                    "Location": f"{_site(request)}/login?application=confluence&dest-url={asked}"
                },
            )
        return _confluence_not_found(request)
    if errors_atlassian.serves_the_jira_api(path):
        outside = _jira_outside_the_document(request, vendor_path)
        if outside is not None:
            return outside
        # a method the documents do not publish at a path no route serves is the 405 naming the ones
        # they do; real answers neither the published method nor an `OPTIONS` there with a 405, so
        # both stay the URL's 404, the baseline's `missing` entry acknowledging the first
        published_methods = [
            verb for verb, pattern in _JIRA_PUBLISHED if pattern.fullmatch(vendor_path)
        ]
        if (
            published_methods
            and request.method != "OPTIONS"
            and request.method not in published_methods
        ):
            raise errors_atlassian.method_not_allowed(_echoed_path(request), request.method)
        # on a path Jira publishes nothing at, the URL is what answers
        raise errors_atlassian.no_endpoint(_echoed_path(request), request.method)
    return _site_surface(request)


def _some_atlassian_route_matches(request: Request) -> bool:
    """Whether a route other than this catch-all matches the path, whatever its method.

    Asked of :data:`router` rather than of the app, which is both narrower and the only way to ask
    it: the catch-all matches every path under `/atlassian`, so scanning the app would always say
    yes, and the app's list holds the included ROUTER rather than its routes, so the catch-all
    cannot be filtered out of it by endpoint either.

    `Match.PARTIAL` counts, which is the point: a path that matches a route whose methods do not
    is exactly the request the 405 above answers.
    """
    return any(route.matches(request.scope)[0] is not Match.NONE for route in router.routes)


def _a_route_answers(request: Request) -> bool:
    """Whether a route above takes this request's method at its path, a `HEAD` read as its GET.

    ``Match.FULL`` only: an `OPTIONS` or a method a route does not take is answered around the
    route (see :func:`unmatched_path`), and a path no route matches by the catch-all.
    """
    method = "GET" if request.method == "HEAD" else request.method
    scope = {**request.scope, "method": method}
    return any(route.matches(scope)[0] is Match.FULL for route in router.routes)


# ============================== the headers real puts on every answer ========================


#: The two ids both products put on every answer, and Jira's third. Real mints a new value per
#: response; these are derived from the request, the choice this repository makes for a synthesised
#: id (as S3's two are, in `backlot.routers.s3.request_ids`), so that a corpus served twice answers
#: the same id and a test can assert one. Measured on Atlassian Cloud 2026-09-22 over 78
#: responses: `atl-request-id` is a UUID, `atl-traceid` is that same 32 hex WITHOUT the dashes, and
#: Jira's `x-arequestid` is 32 hex of its own.
def request_ids(request: Request) -> dict[str, str]:
    """`atl-request-id` and `atl-traceid`, plus `x-arequestid` where the request is Jira's."""
    seed = f"atl:{request.method} {request.url.path}?{request.url.query}"
    request_id = synth._uuid_from(seed)
    ids = {"atl-request-id": request_id, "atl-traceid": request_id.replace("-", "")}
    if not errors_atlassian.is_confluence(request.url.path):
        ids["x-arequestid"] = synth._digest("arequestid:" + seed)[:32]
    return ids


#: Jira's burst quota. Measured 2026-09-22 and 2026-09-30: `x-ratelimit-limit` is 350 on a `GET` of
#: every route here but two, 400 on `issue/{key}` and 500 on `project/{key}/role/{id}`, and 200 on a
#: `POST` to `search/jql`; the policy's `q` is 100, 150, 200 and 100 against those four limits,
#: always with `w=1`. A `HEAD` and an `OPTIONS` read a quota of their own, `q` and
#: `x-ratelimit-limit` both 1000000000000, on `serverInfo`, `field`, `search/jql`, `project/search`
#: and an issue alike.
_JIRA_BURST_POLICY = "jira-burst-based"
_JIRA_BURST_WINDOW = 1
_JIRA_BURST_DEFAULT = (100, 350)
_JIRA_BURST_BUCKETS = (
    ("GET", "/rest/api/{version}/issue/{key}", (150, 400)),
    ("GET", "/rest/api/{version}/project/{key}/role/{id}", (200, 500)),
    ("POST", "/rest/api/{version}/search/jql", (100, 200)),
)
_JIRA_BURST_PATTERNS = tuple(
    (method, errors_atlassian.route_regex(t), bucket) for method, t, bucket in _JIRA_BURST_BUCKETS
)
_JIRA_UNMETERED = (1000000000000, 1000000000000)
_JIRA_MOUNT = re.compile(r"/rest/api/[23]/")


def _jira_burst_bucket(method: str, path: str) -> tuple[int, int]:
    if method in ("HEAD", "OPTIONS"):
        return _JIRA_UNMETERED
    vendor_path = _vendor_path(path)
    for verb, pattern, bucket in _JIRA_BURST_PATTERNS:
        if verb == method and pattern.fullmatch(vendor_path):
            return bucket
    return _JIRA_BURST_DEFAULT


def _route_template(request: Request) -> str:
    """The template of the route at this request's path, either Jira mount read as one."""
    for route in router.routes:
        if route.matches(request.scope)[0] is not Match.NONE:
            return _JIRA_MOUNT.sub("/rest/api/{version}/", route.path, count=1)
    return request.url.path


class JiraBurstWindows:
    """What a caller has spent of a burst quota in the current second, per method and route.

    A window counts one method on one route template, `{version}` read as either mount and a path
    parameter as any value. Measured 2026-09-30 with five requests of each pair sent together:
    `serverInfo` and `field` each read 349…345, where the `/2` and `/3` spellings of `serverInfo`
    read 349…340 between them, and two issue keys read 399…390, as did an issue key beside one that
    does not exist; a `HEAD` and an `OPTIONS` on `serverInfo` each counted their own, and three
    `HEAD`s left the `GET` after them at 349. `remaining` stops at zero and nothing is refused: no
    429 was measured, and a mock that invents one fails a suite for pacing it never asked for —
    the same line ``backlot.routers.github.RateLimitWindows`` draws, whose shape this follows.
    ``clock`` is `time.time` unless a test hands in another.
    """

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self._windows: dict[tuple[str, str, str], list[int]] = {}

    def count(self, key: tuple[str, str, str], limit: int) -> int:
        """`remaining` after counting one more request in ``key``'s window against ``limit``."""
        now = int(self.clock())
        window = self._windows.get(key)
        if window is None or now >= window[0] + _JIRA_BURST_WINDOW:
            window = self._windows[key] = [now, 0]
        window[1] += 1
        return max(limit - window[1], 0)


def _burst_windows(app) -> JiraBurstWindows:
    windows = getattr(app.state, "jira_burst_windows", None)
    if windows is None:
        windows = app.state.jira_burst_windows = JiraBurstWindows()
    return windows


def rate_limit_headers(request: Request, caller: Caller) -> dict[str, str]:
    """Jira's four, for a caller whose credential resolved, counted in its window.

    An anonymous request carries none of them, and neither does the 404 for a path Jira mounts no
    endpoint at (both measured 2026-09-22) or a 405 (`POST serverInfo`, `PUT search/jql`,
    `POST issue/{key}`, measured 2026-09-30), so this is asked only where real answers them.
    """
    q, limit = _jira_burst_bucket(request.method, request.url.path)
    key = (caller.email or "anonymous", request.method, _route_template(request))
    remaining = _burst_windows(request.app).count(key, limit)
    return {
        "ratelimit": f'"{_JIRA_BURST_POLICY}";r={remaining};t={_JIRA_BURST_WINDOW}',
        "ratelimit-policy": f'"{_JIRA_BURST_POLICY}";q={q};w={_JIRA_BURST_WINDOW}',
        "x-ratelimit-limit": str(limit),
        "x-ratelimit-remaining": str(remaining),
    }


#: Confluence says its v1 REST API is deprecated, in three headers, on the answers the content and
#: space services give — including their 404s. Measured 2026-09-22: `content`, `content/{id}`,
#: `child/comment`, `child/page`, `label`, `space`, `space/{key}` and the 404s for an unknown space
#: and an unknown content id all carry them, and so do `child/attachment`, its 400 and an unknown
#: id's 404, measured 2026-10-10; `search`, the 405 at `space/{key}/permission`, the 403 an
#: anonymous request gets and an `OPTIONS` on `space`, `space/{key}`, an unknown space and
#: `permission` carry none, and neither does the 406 an `Accept` admitting no JSON draws
#: (`content/{id}`, an unknown id and `space`, 2026-10-13). Nor does an answer the catch-all gives,
#: measured 2026-09-30 over twenty of them on ten paths: the JAX-RS 404 in both shapes and the
#: product's HTML page, under `space/` and `content/` and outside the API mount. The dates are
#: real's own, a removal date that has already passed. `restriction/byOperation` has a notice of its
#: own, :data:`_BY_OPERATION_DEPRECATION`.
CONFLUENCE_DEPRECATION = {
    "deprecation": "Wed, 1 Mar 2023 00:00:00 GMT",
    "link": (
        "<https://developer.atlassian.com/cloud/confluence/changelog/#CHANGE-864>; "
        'rel="deprecation"'
    ),
    "warning": '299 - "Deprecated API, will be removed on Mon, 31 Mar 2025 00:00:00 GMT"',
}
#: `restriction/byOperation`'s own three, with dates and a changelog entry of their own. Measured
#: 2026-12-26 on four sites: its 200 carries them, and on the one read with an API token so do a
#: `HEAD`, the 404 for an unknown content id and the 400 for a malformed one, where the 403 with no
#: credential, the 406 and the 404 an `OPTIONS` gets do not.
_BY_OPERATION_DEPRECATION = {
    "deprecation": "Tue, 15 Dec 2026 00:00:00 GMT",
    "link": (
        "<https://developer.atlassian.com/cloud/confluence/changelog/#CHANGE-3693>; "
        'rel="deprecation"'
    ),
    "warning": '299 - "Deprecated API, will be removed on Tue, 15 Jun 2027 00:00:00 GMT"',
}
_BY_OPERATION_PATTERN = errors_atlassian.route_regex(
    "/wiki/rest/api/content/{id}/restriction/byOperation"
)
_NO_DEPRECATION_PATTERNS = tuple(
    errors_atlassian.route_regex(t)
    for t in ("/wiki/rest/api/search", "/wiki/rest/api/space/{key}/permission")
)


def deprecation_headers(path: str, status_code: int) -> dict[str, str]:
    """The deprecation trio this Confluence answer carries, or none."""
    if not errors_atlassian.is_confluence(path):
        return {}
    if status_code in (401, 403, 406):
        return {}
    vendor_path = _vendor_path(path)
    # v2 answers carry none of v1's deprecation headers (Confluence Cloud, 2026-12-28).
    if vendor_path.startswith("/wiki/api/v2/"):
        return {}
    if any(pattern.fullmatch(vendor_path) for pattern in _NO_DEPRECATION_PATTERNS):
        return {}
    if _BY_OPERATION_PATTERN.fullmatch(vendor_path):
        return _BY_OPERATION_DEPRECATION
    return CONFLUENCE_DEPRECATION


#: What the edge puts on every answer that passes it, a gateway's own refusal included, and on the
#: CDN's 403s, where its 405 and its 400 carry neither (``errors.atlassian.SERVED_METHODS`` has
#: those): on all 78 of 2026-09-22, on the Connect-token 403 and a `PATCH` measured 2026-09-30,
#: and on the firewall's 403 and Tomcat's 400 for an encoded slash measured 2026-10-12.
_EDGE = {"x-content-type-options": "nosniff", "x-xss-protection": "1; mode=block"}


def _gateway_headers(request: Request) -> dict[str, str]:
    """What the gateway in front of either product puts on a refusal it gives itself: the two ids
    both products carry and :data:`_EDGE`, without Jira's `x-arequestid`."""
    ids = {k: v for k, v in request_ids(request).items() if k != "x-arequestid"}
    return {**ids, **_EDGE}


def vendor_headers(request: Request, status_code: int) -> dict[str, str]:
    """Everything real puts on an `/atlassian` answer that is not the body's own.

    Both products: the two ids and :data:`_EDGE`. Jira adds `x-arequestid`, `timing-allow-origin`
    and a `cache-control`, its API's or the web app's page by page, and once a credential resolves
    the caller's own account id, with the rate-limit four where a route answers or an `OPTIONS` asks
    at its path. An answer given in front of the application carries what
    ``errors.atlassian.FrontDoor`` names for its layer, and the gateway's Connect-token 403 what
    that names for the gateway. Confluence: the millisecond clock it stamps every answer with, the
    deprecation trio where the v1 services send it, and the `cache-control` and `expires` of the
    search and of v2's `spaces/{id}`. Measured on Atlassian Cloud 2026-09-22 and 2026-09-30, the
    search's pair 2026-10-07; what is deliberately not here is in
    `backlot.main.report_atlassian_headers`.
    """
    raw_path = request.scope.get("raw_path") or request.url.path.encode()
    return _origin_headers(request, status_code) | errors_atlassian.cloudfront_headers(
        status_code, request.method, raw_path.decode("latin-1")
    )


def _origin_headers(request: Request, status_code: int) -> dict[str, str]:
    path = request.url.path
    layer = request.scope.get("atlassian_front_door")
    if layer is not None:
        # An answer given in front of the application never reaches what stamps the rest
        # (``errors.atlassian.FrontDoor`` names what each layer adds).
        if layer == "gateway":
            return _gateway_headers(request)
        return dict(_EDGE) if layer == "cdn edge" else {}
    headers = {**request_ids(request), **_EDGE}
    if errors_atlassian.is_confluence(path):
        # The search's GET/HEAD 200, 400, 403 and 404 carry the pair; Tomcat's 401 and the
        # refusal of an `Accept` do not (2026-10-13).
        if (
            request.method in ("GET", "HEAD")
            and status_code != 401
            and not request.scope.get("atlassian_accept_refused")
            and _vendor_path(path) == "/wiki/rest/api/search"
        ):
            headers["cache-control"] = "no-cache, no-store, must-revalidate"
            headers["expires"] = "Thu, 01 Jan 1970 00:00:00 GMT"
        # Every answer measured at v2's `spaces/{id}` and `spaces/{id}/nope` carries the pair,
        # Tomcat's 401 and the 406 included, and none at `pages/{id}` does (2026-12-28).
        if _vendor_path(path).startswith("/wiki/api/v2/spaces/"):
            headers["cache-control"] = "no-cache, no-store, must-revalidate"
            headers["expires"] = "Thu, 01 Jan 1970 00:00:00 GMT"
        headers["x-confluence-request-time"] = str(int(time.time() * 1000))
        # the notice rides on what a v1 service answers: a route's own answer, not one given
        # around it
        if _a_route_answers(request):
            headers.update(deprecation_headers(path, status_code))
        return headers
    if request.scope.get("atlassian_unsupported_browser"):
        # The redirect is given ahead of the application: Jira's request id and
        # `timing-allow-origin` beside the gateway's, and no `cache-control`, account id or quota,
        # with a credential that resolves as with none (:func:`unsupported_browser_redirect`).
        return {**headers, "timing-allow-origin": "*"}
    if status_code == 403 and auth.atlassian_bearer_unreadable(request):
        # The Connect-token 403 is the gateway's
        # (``backlot.main.refuse_a_bearer_jira_cannot_read``): real puts the two ids and
        # :data:`_EDGE` on it and none of Jira's own, measured 2026-09-30 on fifteen of them.
        return _gateway_headers(request)
    headers["timing-allow-origin"] = "*"
    if errors_atlassian.serves_the_jira_api(path):
        headers["cache-control"] = "no-cache, no-store, no-transform"
    else:
        # The web app's own caching, measured 2026-09-30: `/browse` says
        # `no-cache, no-store, must-revalidate`, `/browse/…` is a static shell served without Jira's
        # request id or `timing-allow-origin` and says `no-store, max-age=0, stale-if-error=0`, and
        # the root and the not-found page say nothing.
        echoed = _vendor_path(_echoed_path(request))
        if echoed == "/browse":
            headers["cache-control"] = "no-cache, no-store, must-revalidate"
        elif echoed.startswith("/browse/"):
            headers["cache-control"] = "no-store, max-age=0, stale-if-error=0"
            del headers["x-arequestid"], headers["timing-allow-origin"]
    caller = auth.atlassian_caller(request)
    if caller.is_anonymous:
        return headers
    # The admin/service token resolves to a caller with no address; `"unknown"` is what the rest
    # of this module seeds an account id from for one (see :func:`_conf_user`).
    headers["x-aaccountid"] = synth.atlassian_account_id(caller.email or "unknown")
    # the quota rides on what a route answers, and on an `OPTIONS` at its path; a 405 carries none,
    # and neither does the 415 a route refuses a `Content-Type` with or the 406 it refuses an
    # `Accept` with (`POST search/jql`, 2026-10-13)
    if (
        status_code != 415
        and not request.scope.get("atlassian_accept_refused")
        and (
            _a_route_answers(request)
            or (request.method == "OPTIONS" and _some_atlassian_route_matches(request))
        )
    ):
        headers.update(rate_limit_headers(request, caller))
    return headers
