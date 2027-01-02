"""HubSpot CRM v3 read surface (+ v4 associations), served under ``/hubspot``.

The API is **polymorphic over ``{objectType}``** — one set of routes serves contacts, companies,
deals, notes, and any custom object — so this router dispatches on a path variable rather than
having a route per type, and the store keeps one table with the typed fields in a ``properties``
JSON column (see ``backlot/store.py``).

Paths and shapes follow what the official ``hubspot-api-client`` actually calls: **v3 for objects,
v4 for associations**. HubSpot also publishes a newer date-versioned scheme
(``/crm/objects/2026-03/…``); the SDK does not use it, so neither does Backlot.

Read-only: ``search`` and ``batch/read`` are reads issued over POST and are served; create/update/
delete are not.

One contract deserves calling out because getting it wrong hangs clients rather than erroring: the
official client's ``fetch_all`` loops until a page has **no** ``paging.next``, so the last page must
omit it. :func:`_page` decides this for a listing and :func:`search_objects` for a search.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import time
import unicodedata
import urllib.parse
import uuid
from collections import deque
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from backlot import ascii_folding, auth, published, store, synth
from backlot.acl import Caller
from backlot.config import get_settings
from backlot.errors.atlassian import _JAVA_TRIMMED, strip_java_whitespace, uppercase_control_escapes
from backlot.errors.atlassian import _java_double as _parse_java_double
from backlot.openapi import qp
from backlot.routers import json_body

router = APIRouter(prefix="/hubspot", tags=["hubspot"])

# The most a page holds, past which real refuses a `limit`: on the object listing
# (`_listing_limit`) and on the search (`search_objects`). `hubspot/utils/objects.py` in the
# official client pages at 100 (PAGE_MAX_SIZE).
_PAGE_MAX = 100
_SEARCH_PAGE_MAX = 200
# "The search endpoints are limited to 10,000 total results for any given query", and paging beyond
# them is a 400 (developers.hubspot.com, Search the CRM).
_SEARCH_RESULTS_MAX = 10_000
# The associations endpoint pages at 500 per request, like the vendor's.
_ASSOC_PAGE_MAX = 500

# Object types whose archived listing api.hubapi.com refused with a 400, measured 2026-10-08,
# mapped to the objectTypeId and name that 400's message gives. The standard types the key had no
# scope for, and custom objects (the key cannot read their schemas), were not measured and serve
# the archived view here.
_NO_ARCHIVED_PAGING = {
    "meetings": "0-47 (MEETING_EVENT)",
    "communications": "0-18 (COMMUNICATION)",
    "deal_splits": "0-72 (DEAL_SPLIT)",
    "quote_templates": "0-64 (QUOTE_TEMPLATE)",
}


# --- OpenAPI enrichment --------------------------------------------------
# Query params are documented with openapi_extra (merges with path params, no signature change);
# POST bodies are read via _json_body, so they are declared as a requestBody the same way.


class _HLoose(BaseModel):
    model_config = ConfigDict(extra="allow")


class HubspotObject(_HLoose):
    id: str
    properties: dict = {}


class HubspotPage(_HLoose):
    results: list[dict] = []


# Only parameters Backlot actually honours are advertised: `propertiesWithHistory` is not
# implemented, and declaring it would have clients ask for data that silently never arrives
# (worse there, it also makes the official client drop its page size to 50). The `associations`
# expansion a read or a listing honours is advertised on those routes only — search and
# batch/read still do not read it.
_P_LIST = [
    qp("limit", "integer"),
    qp("after"),
    qp("properties"),
    qp("archived", "boolean"),
    qp("associations"),
]
_P_READ = [qp("properties"), qp("archived", "boolean"), qp("associations"), qp("idProperty")]
_P_ASSOC = [qp("limit", "integer"), qp("after")]

_FILTER_SCHEMA = {
    "type": "object",
    "properties": {
        "propertyName": {"type": "string"},
        "operator": {"type": "string"},
        "value": {"type": "string"},
        "values": {"type": "array", "items": {"type": "string"}},
        "highValue": {"type": "string"},
    },
}
_B_SEARCH = {
    "requestBody": {
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "filterGroups": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "filters": {"type": "array", "items": _FILTER_SCHEMA}
                                },
                            },
                        },
                        "sorts": {
                            "type": "array",
                            "items": {"anyOf": [{"type": "string"}, {"type": "object"}]},
                        },
                        "query": {"type": "string"},
                        "properties": {"type": "array", "items": {"type": "string"}},
                        "limit": {"type": "integer"},
                        "after": {"type": "string"},
                    },
                }
            }
        }
    }
}
_B_BATCH = {
    "parameters": [qp("archived", "boolean")],
    "requestBody": {
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "inputs": {
                            "type": "array",
                            "items": {"type": "object", "properties": {"id": {"type": "string"}}},
                        },
                        "properties": {"type": "array", "items": {"type": "string"}},
                        "idProperty": {"type": "string"},
                    },
                }
            }
        }
    },
}


# --------------------------------------------------------------------------- helpers


# A UTF-16 surrogate, which a `\ud800` escape in a body that no low surrogate follows decodes
# to. UTF-8 has no bytes for one, so `JSONResponse` raises on it.
_SURROGATE = re.compile("[\ud800-\udfff]")


class _EscapedJSONResponse(JSONResponse):
    """`JSONResponse` with each surrogate written as a `\\u` escape in upper-case hex: real echoed
    a `\\ud800` sent as a sort `direction` and as a `filterGroups` element as `\\uD800`
    (2026-11-15)."""

    def render(self, content) -> bytes:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return _SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04X}", text).encode()


class _UppercaseEscapedJSONResponse(_EscapedJSONResponse):
    """`_EscapedJSONResponse` with each control character's own `\\u` escape in upper-case hex
    too, as `errors.atlassian.uppercase_control_escapes` writes it: batch/read's 207, the one
    answer measured to take that spelling. Its 200 keeps `JSONResponse`'s own."""

    def render(self, content) -> bytes:
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        text = _SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04X}", text)
        return uppercase_control_escapes(text).encode()


def _error(status: int, message: str, category: str = "VALIDATION_ERROR") -> JSONResponse:
    return _EscapedJSONResponse(
        status_code=status, content={"status": "error", "message": message, "category": category}
    )


# Real's INVALID_AUTHENTICATION 401, with no key, with `Bearer nope` and with `bearer <key>`
# (api.hubapi.com, 2026-09-28 and 2026-10-18), has this message. `x-hubspot-auth-failure` came on
# each of those 401s and on the `OPTIONS` 401 (:data:`_OPTIONS_REFUSAL`; 2026-10-19 and 2026-11-02),
# and on no other answer of 2026-10-18.
_NO_CREDENTIALS = (
    "Authentication credentials not found. This API supports OAuth 2.0 authentication and you can "
    "find more details at https://developers.hubspot.com/docs/methods/auth/oauth-overview"
)
_AUTH_FAILURE = {"x-hubspot-auth-failure": "401 Unauthorized"}


def _unauthenticated() -> JSONResponse:
    response = _error(401, _NO_CREDENTIALS, "INVALID_AUTHENTICATION")
    response.headers.update(_AUTH_FAILURE)
    return response


CORRELATION_ID_HEADER = "x-hubspot-correlation-id"
_JSON = "application/json;charset=utf-8"

#: The reads whose answers carry `X-Content-Type-Options: nosniff` and whose `GET` with an
#: `Accept` that admits no JSON is the 406 :func:`_error_page` writes, ahead of the credential:
#: the account, the owners, a type's properties and a list's memberships (api.hubapi.com,
#: 2026-12-16). Their 405 is the router's, but for the owners' `DELETE` (:func:`_answered_ahead`).
_NOSNIFF_READS = re.compile(
    r"/account-info/v3/details|/crm/v3/owners|/crm/v3/properties/[^/]+"
    r"|/crm/v3/lists/[^/]+/memberships"
)


def correlation_id(method: str, path: str, query: str) -> str:
    """The `x-hubspot-correlation-id` for one request, which an error body also carries as
    `correlationId` (:func:`correlate`).

    Real's was a UUIDv7 on each of 96 answers on 2026-10-18, a different one on each, its first 48
    bits the millisecond it was made. This one is derived from the method, path and query string
    instead, as ``backlot.routers.notion._request_id`` derives Notion's, so that a corpus served
    twice answers the same id; it carries version 7, but its first 48 bits come from that hash and
    not from the clock."""
    raw = bytearray(hashlib.shake_256(f"hubspot-corr:{method} {path}?{query}".encode()).digest(16))
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw)))


async def correlate(request: Request, response: Response) -> Response:
    """``response`` as real sends it: with :func:`correlation_id`'s header, a JSON content type that
    names its charset, an error body's `correlationId`, and `nosniff` on the reads `_NOSNIFF_READS`
    names, their 405 aside.

    Measured against api.hubapi.com on 2026-09-30, over 165 answers, and on 2026-10-18, over 100:
    the header came on every answer but the 404 its front gives a path no route serves
    (``backlot.main.put_a_correlation_id_on_hubspot_answers`` leaves that one alone), and every
    JSON answer came under `application/json;charset=utf-8`, with no space. Each of the 24 JSON
    error bodies of 2026-10-18 carried a `correlationId` equal to the header, the third member,
    right after `message`; a 200's body and a 207's, whose error items carry none, have the header
    only."""
    rid = correlation_id(request.method, request.url.path, request.url.query)
    response.headers[CORRELATION_ID_HEADER] = rid
    path = request.url.path.removeprefix("/hubspot")
    if response.status_code != 405 and _NOSNIFF_READS.fullmatch(path):
        response.headers["x-content-type-options"] = "nosniff"
    if response.headers.get("content-type") != "application/json":
        return response
    if response.status_code < 400:
        response.headers["content-type"] = _JSON
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    content = json.loads(body)
    if isinstance(content, dict) and content.get("status") == "error" and "message" in content:
        members = list(content.items())
        at = list(content).index("message") + 1
        content = dict([*members[:at], ("correlationId", rid), *members[at:]])
        body = _EscapedJSONResponse(content).body
    headers = {
        k: v for k, v in response.headers.items() if k not in ("content-length", "content-type")
    }
    return Response(body, status_code=response.status_code, headers=headers, media_type=_JSON)


_RATE_LIMIT_MAX = 100
_RATE_LIMIT_WINDOW = 10


class RateLimitCounts:
    """Each key's requests in real's sliding 10-second window and in two days: one for the requests
    counted in the window, and one that search and `/crm/v4/associations/` share. Measured against
    api.hubapi.com on 2026-10-18 with a service key over 100 answers: `x-hubspot-ratelimit-daily`
    was 250000 on each, and `-daily-remaining` one lower on each answer than on the one before,
    249790 down to 249710 over the 81 outside search, while search's seven went from 249977 to
    249971 and left the other count where it was. `-remaining` was 100 less the requests of the 10
    seconds up to the answer, this one included, on 62 of those 81 and one or two higher on the
    rest; after 11 seconds with none it was 99 again. `-secondly-remaining` was `-remaining` divided
    by 10 and rounded down on all 81. On 2026-11-09 a `/crm/v4/associations/` batch read between two
    searches answered 249988 between their 249989 and 249987, and the listing after them was one
    lower than the one before. When the day turns over was not measured: this takes the calendar day
    in UTC, as ``backlot.routers.fireflies.Budget`` does. Nothing is refused past either count,
    which stops at 0. ``clock`` is `time.time` unless a test hands in another."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self._windows: dict[str, deque[float]] = {}
        self._days: dict[tuple[str, bool], list[int]] = {}

    @staticmethod
    def of(app) -> "RateLimitCounts":
        """The app's counts, made on first use."""
        counts = getattr(app.state, "hubspot_rate_limits", None)
        if counts is None:
            counts = app.state.hubspot_rate_limits = RateLimitCounts()
        return counts

    def count(self, key: str, windowed: bool) -> dict[str, str]:
        """The `x-hubspot-ratelimit-*` headers once one request of ``key`` is counted: in its
        10-second window and the day of the requests counted there where ``windowed``, else in the
        day search and `/crm/v4/associations/` share."""
        now = self.clock()
        today = self._days.get((key, windowed))
        if today is None or today[0] != int(now // 86400):
            today = self._days[(key, windowed)] = [int(now // 86400), 0]
        today[1] += 1
        per_day = get_settings().hubspot_per_day
        headers = {
            "x-hubspot-ratelimit-daily": str(per_day),
            "x-hubspot-ratelimit-daily-remaining": str(max(per_day - today[1], 0)),
        }
        if not windowed:
            return headers
        window = self._windows.setdefault(key, deque())
        while window and window[0] <= now - _RATE_LIMIT_WINDOW:
            window.popleft()
        window.append(now)
        remaining = max(_RATE_LIMIT_MAX - len(window), 0)
        return headers | {
            "x-hubspot-ratelimit-max": str(_RATE_LIMIT_MAX),
            "x-hubspot-ratelimit-remaining": str(remaining),
            "x-hubspot-ratelimit-interval-milliseconds": str(_RATE_LIMIT_WINDOW * 1000),
            "x-hubspot-ratelimit-secondly": str(_RATE_LIMIT_MAX // _RATE_LIMIT_WINDOW),
            "x-hubspot-ratelimit-secondly-remaining": str(remaining // _RATE_LIMIT_WINDOW),
        }


def rate_limit_headers(request: Request, status_code: int) -> dict[str, str]:
    """The `x-hubspot-ratelimit-*` headers real puts on this answer, counted in
    :class:`RateLimitCounts`, or none. Over the 165 answers of 2026-09-30 the two daily ones came on
    147, all but the 401s, the 405s, the 406s, a `text/plain` 415 and the front's 404, and the other
    five on 106, those less every search answer, a 200 among them. On 2026-10-18 the
    `/crm/v4/associations/` answers, a 200, a 207, a 400, a 403 and a 500, carried only the daily
    two, and a 401 or the front's 404 counted against neither count. A request counts in each
    count its answer reports and in no other: on 2026-11-09 five searches, five
    `/crm/v4/associations/` batch reads, three 405s, three 406s and three 401s, each set sent
    between two listings under three seconds apart, left the second listing at `-remaining` 98."""
    key = _bearer_credential(request)
    if key is None or status_code in (401, 405, 406):
        return {}
    path = request.url.path.removeprefix("/hubspot").rstrip("/")
    search = path.startswith("/crm/v3/objects/") and path.endswith("/search")
    windowed = not search and not path.startswith("/crm/v4/associations/")
    return RateLimitCounts.of(request.app).count(key, windowed)


# batch/read refuses more than this many ids, each counted once as `_batch_read_id` reads it.
# Measured against api.hubapi.com on 2026-10-01 and 2026-10-22: 101 ids is 400 with this message
# on contacts, companies, deals and `0-1`, sent as strings or as `{"id": …}`, under `idProperty`
# and `archived=true` alike; 100 is still read, and so are 101 copies of one id, 200 inputs naming
# 100 ids twice, and the ids `1` to `100` with `{"id": 5}` among them. Beside those 100, `" 1"`,
# `"01"`, `5.0`, `1e0`, `true` and `{"id": 101}` each made a 101st, and so did an email differing
# from another only in case under `idProperty=email`. A `null` input, and a body
# `_refuse_a_batch_read_shape` refuses, are refused first at any count. An empty `inputs`, and a
# body without one, stay 200.
_HUBSPOT_BATCH_MAX = 100
_HUBSPOT_BATCH_TOO_MANY = (
    "The maximum number of inputs supported in a batch is 100. "
    "Please reduce the number of items and try again"
)

# A listing and a batch/read that ask for property histories take 50, not 100. Measured against
# api.hubapi.com's contacts on 2026-11-28: `limit=51` with `propertiesWithHistory=nosuch`, and
# `limit=100` and `limit=101` with `=email`, drew the listing's message below, where `limit=51`
# with an empty `propertiesWithHistory=` was 200 and `limit=0` with `=email` the below-1 message.
# A batch of 51 inputs with `["nosuch"]` and one of 101 with `["email"]` drew the batch's message,
# where 50 with `["email"]`, and 51 with `[]` or without the member, were 207. On 2026-12-05,
# `limit=51` was served beside a `propertiesWithHistory` of a space, a tab, `,`, `, ,`, U+001F or
# U+3000, and refused beside one of U+0001, U+0085 or U+00A0 and beside an empty one repeated with
# `email` before or after it. A named property drew the same 400 on companies, deals and `0-1`, and
# on the `archived=true` listings of contacts and of meetings, the second ahead of
# `_NO_ARCHIVED_PAGING`'s 400. A batch of 50 ids in 51 inputs with `["email"]` was 207, and 51
# inputs with `[""]` drew the batch's message.
_HISTORY_MAX = 50
_HISTORY_LIMIT_TOO_HIGH = (
    "You can only request at most 50 objects in one request for properties with history."
)
_HISTORY_BATCH_TOO_MANY = (
    "The maximum number of inputs supported in a batch request for property histories is 50. "
    "Please reduce the number of items and try again"
)


def _batch_read_id(raw: bytes, i: int, item) -> str:
    """The id `batch_read` looks ``inputs[i]`` up by. A string in `inputs` is answered as
    ``{"id": <that string>}`` is (measured 2026-10-11), and a number or boolean id is echoed as the
    body ``raw`` spells it (`1e3`, `1E3`, `1.0`, `-0.0`, `true`), measured 2026-10-11 and
    2026-10-18; an integer naming a record finds it."""
    rid = item if isinstance(item, str) else item["id"]
    if isinstance(rid, str):
        return rid
    text, start, end = _token_span(raw, ("inputs", i, "id"))
    return text[start:end]


# Real's answer on the record route for an id that parses but names nothing visible: this page,
# 197 bytes, under a Latin-1 content type although its own `<meta>` says utf-8. `contacts/1`,
# `contacts/9223372036854775807` and `deals/{a contact's id}` answered it byte for byte the same
# against api.hubapi.com on 2026-09-30, 2026-10-14 and 2026-10-15.
_MISSING_RECORD_PAGE = (
    b"<html>\n<head>\n"
    b'<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>\n'
    b"<title>Error 404 Not Found</title>\n</head>\n"
    b"<body><h2>HTTP ERROR 404</h2>\n<p>Resource not found</p>\n</body>\n</html>\n"
)


# Real's header on a 404 about a record id, the page above and `_record_id`'s JSON alike, and on no
# other answer: not a 207 for a missing id, a 400 or the 404 its front gives an unserved path
# (api.hubapi.com, 2026-09-30 and 2026-10-18).
_NOT_FOUND = {"x-hubspot-notfound": "true"}


def _missing_record(request: Request, *, owner: bool = False) -> Response:
    """Real's 404 for a record id that names nothing visible, and for an owner id no owner has
    (``owner``): the page where :func:`_asks_for_the_page` gives the 405's and the 406's page, and
    no body otherwise, each with `Cache-Control`, and `nosniff` on the owner's alone. Measured on
    api.hubapi.com on 2026-12-21: `contacts/1` under no `Accept` and `application/json`, and
    `owners/999999999` under those and `*/*`; another `Accept` is read by that function's rule,
    unmeasured on the 404."""
    headers = {**_NOT_FOUND, **_NO_STORE}
    if owner:
        headers["X-Content-Type-Options"] = "nosniff"
    if not _asks_for_the_page(request.headers.get("accept")):
        return Response(status_code=404, headers=headers)
    return Response(
        _MISSING_RECORD_PAGE,
        status_code=404,
        headers=headers,
        media_type="text/html;charset=iso-8859-1",
    )


def _reason_page(status: int, reason: str) -> bytes:
    """Real's page for a 405 and a 406, which names its reason where the 404's page has a sentence.
    Measured against api.hubapi.com on 2026-10-19: 229 bytes for the 405 and 221 for the 406, the
    same on every request."""
    return (
        b"<html>\n<head>\n"
        b'<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>\n'
        b"<title>Error %d %s</title>\n</head>\n"
        b"<body><h2>HTTP ERROR %d</h2>\n<p>Reason:\n<pre>    %s</pre></p>\n</body>\n</html>\n"
    ) % (status, reason.encode(), status, reason.encode())


# The `Cache-Control` real's 405 and 406 carry on a `GET`, `POST` or `HEAD` (api.hubapi.com,
# 2026-10-19 and 2026-10-22).
_NO_STORE = {"Cache-Control": "must-revalidate,no-cache,no-store"}


def _asks_for_the_page(accept: str | None) -> bool:
    """Whether an `Accept` gets real's 405 and 406 page: absent, or listing `text/html`, `text/*` or
    `*/*` exactly as written, with no parameter but a `q` that is not zero, and no member's `q`
    negative, `-0` included. A member's `q` is its last `q=` (lower-case), read the way Java's
    `Double.parseDouble` reads one, and zero where that throws; real's answers below match that
    reading, which HubSpot does not document.

    Measured against api.hubapi.com on 2026-10-22, on `GET …/search` and the contacts listing: no
    `Accept`, `*/*`, `text/*`, `application/json, text/html`, ` text/html`, `text/html;q=0.5` and
    `text/html ; q=0.5` got the page, and `application/json`, `application/xml`, `text/plain`,
    `TEXT/HTML`, `text/html;level=1` and `text/html; q=0` got the status with no body. On
    2026-10-23, on `GET …/search`: `text/html` with `q=NaN`, `q=-NaN`, `q=Infinity`, `q=1e0`,
    `q=0x1p0`, `q=1d`, `q=.5` or `q=0;q=0.5` got the page, and with `q=abc`, `q=`, `q=inf`, `q=1_0`,
    `q=-1`, `q=-0`, `q=-Infinity`, `q=0.5;q=0` or `Q=0.5` did not, nor did `application/*`,
    `text/html, application/json;q=-1` or `application/json;q=-1, text/html`.
    """
    if accept is None:
        return True
    page = False
    for entry in accept.split(","):
        media, *params = (part.strip() for part in entry.split(";"))
        weights = [p[2:] for p in params if p.startswith("q=")]
        weight = _parse_java_double(weights[-1]) if weights else 1.0
        if weight is None:
            weight = 0.0
        if weight == weight and math.copysign(1.0, weight) < 0:
            return False
        if media in ("text/html", "text/*", "*/*") and len(weights) == len(params) and weight != 0:
            page = True
    return page


def _error_page(request: Request, status: int, reason: str, headers: dict) -> Response:
    """Real's 405 or 406, which its server writes for itself: a `GET`, `POST` or `HEAD` carries
    :data:`_NO_STORE`, and the page when :func:`_asks_for_the_page`; a `PUT`, `PATCH` or `DELETE`
    carries neither (measured 2026-10-22: `PATCH` and `DELETE` on a record with `Accept: text/html`
    got a bare 406, and `PUT` on a record a bare 405)."""
    if request.method not in ("GET", "POST", "HEAD"):
        return Response(status_code=status, headers=headers)
    headers = {**headers, **_NO_STORE}
    if not _asks_for_the_page(request.headers.get("accept")):
        return Response(status_code=status, headers=headers)
    return Response(
        _reason_page(status, reason),
        status_code=status,
        headers=headers,
        media_type="text/html;charset=iso-8859-1",
    )


def blocks_a_header_value(headers: list[tuple[bytes, bytes]]) -> bool:
    """Whether Cloudflare, in front of api.hubapi.com, answers a request carrying ``headers`` with
    :func:`cloudflare_block`: one of their values is not UTF-8, as Python's codec reads it.

    Measured on 2026-10-30 (UTC) with no credential and the value in `X-Probe` on
    `GET /crm/v3/objects/contacts`: each well-formed UTF-8 value sent was served, and each other one
    blocked, a lone byte past 0x7F, a sequence cut short, an overlong form, a surrogate and a code
    point past U+10FFFF among them. `Bearer a<80>b` in `Authorization` was blocked too."""
    for _, value in headers:
        try:
            value.decode("utf-8")
        except UnicodeDecodeError:
            return True
    return False


#: The page :func:`cloudflare_block` answers, with ``{ray}`` and ``{ip}`` where it puts the
#: request's Ray ID and the client's address, the only bytes that differed across 34 of real's
#: answers on 2026-10-30, and `hubapi.com` where it puts the ``host`` it is given.
_BLOCK_PAGE = (Path(__file__).parent.parent / "data" / "hubspot_block.html").read_bytes()


def cloudflare_block(
    request: Request, *, host: str = "hubapi.com", ray: str | None = None
) -> Response:
    """Cloudflare's 403 block page, titled `Attention Required! | Cloudflare`, on
    `text/html; charset=UTF-8` with the headers below. Real's Ray ID was 16 lower-case hex digits in
    each of the 34 answers :data:`_BLOCK_PAGE` was read from, a different one each time, and the
    same as the `CF-RAY` header's up to its `-`; absent a supplied ``ray``, here it is 16 random
    ones. The address is the client's as the server saw it, where real's was the address the probe
    sent from."""
    ray = secrets.token_hex(8) if ray is None else ray
    address = request.client.host if request.client else ""
    body = (
        _BLOCK_PAGE.replace(b"hubapi.com", host.encode("ascii"))
        .replace(b"{ray}", ray.encode("ascii"))
        .replace(b"{ip}", address.encode())
    )
    return Response(
        body,
        status_code=403,
        headers={
            "Content-Type": "text/html; charset=UTF-8",
            "Cache-Control": "private, max-age=0, no-store, no-cache, must-revalidate, "
            "post-check=0, pre-check=0",
            "Expires": "Thu, 01 Jan 1970 00:00:01 GMT",
            "Referrer-Policy": "same-origin",
            "X-Frame-Options": "SAMEORIGIN",
        },
    )


def _record_id(record_id: str) -> str | JSONResponse:
    """The id to look up, or real's 404 for one it won't look up.

    Measured on the record and v4 associations routes (api.hubapi.com, 2026-09-30, 2026-10-14):
    `0<a contact's id>`, `1` and `9223372036854775807` are looked up; `0` and `-1` are
    `objectId is usually positive.`; `+1`, `1.0`, U+0661, `abc`, `9223372036854775808` and
    `99999999999999999999999` are `objectId are usually numeric.`, with two spaces. `context.id`
    holds the id as sent. Those ids fit one reading, applied here to every id: ASCII digits, an
    optional `-` and leading zeros, naming a signed 64-bit value, looked up above 0 and "positive"
    otherwise, and anything that doesn't parse "numeric". The 404 carries :data:`_NOT_FOUND`."""
    # At most 19 significant digits, so `int` never meets a string too long for it to convert.
    m = re.fullmatch(r"(-?)0*([0-9]{1,19})", record_id)
    value = int(m[1] + m[2]) if m else None
    if value is not None and -(2**63) <= value < 2**63:
        if value > 0:
            return str(value)
        message = "Object not found. objectId is usually positive."
    else:
        message = "Object not found.  objectId are usually numeric."
    return JSONResponse(
        status_code=404,
        content={
            "status": "error",
            "message": message,
            "context": {"id": [record_id]},
            "category": "OBJECT_NOT_FOUND",
        },
        headers=_NOT_FOUND,
    )


#: The scope key set where a record id was sent with an escaped slash, so the route receives the
#: id as sent and decodes it once (:func:`record_id_from_path`).
RECORD_ID_AS_SENT = "hubspot_record_id_as_sent"


def record_id_path_as_sent(raw_path: bytes) -> str | None:
    """The routed path for a HubSpot record id holding an escaped slash, or None for any other
    path. A `%2F` in the record id stays in it while a bare `/` still splits the path, so the
    record route captures the whole id; the handler decodes the escapes once
    (:func:`record_id_from_path`). The bare slashes at the end of the path are dropped, as they are
    from every other HubSpot path: on 2027-01-02 (UTC) `nope%2Fx/` was the 404 naming `nope/x`."""
    sent = raw_path.decode("latin-1").rstrip("/")
    parts = sent.split("/")
    if len(parts) == 7 and parts[1:5] == ["hubspot", "crm", "v3", "objects"]:
        record = 6
    elif (
        len(parts) == 9
        and parts[1:5] == ["hubspot", "crm", "v4", "objects"]
        and parts[7] == "associations"
    ):
        record = 6
    else:
        return None
    if re.search(r"%2[fF]", parts[record]) is None:
        return None
    decoded = [urllib.parse.unquote(part) if i != record else part for i, part in enumerate(parts)]
    return "/".join(decoded)


def record_id_from_path(request: Request, record_id: str) -> str:
    """``record_id`` as the route captured it, decoded once where the route was given the path as
    sent because the id held an escaped slash (:func:`record_id_path_as_sent`)."""
    if request.scope.get(RECORD_ID_AS_SENT):
        return urllib.parse.unquote(record_id)
    return record_id


def _existing_id(request: Request, record_id: str) -> str | None:
    """``record_id`` if a record holds it, else None -- a PRIMARY KEY lookup (see
    store.hubspot_by_id). All it does is confirm a row holds that id.

    Unscoped by ACL on purpose: used only by _resolve_cursor, which needs the id to drive a
    further, separately ACL-scoped query (list_hubspot_objects/hubspot_associations,
    keyset-paginated past it) rather than to serve this row itself.

    ``columns="id"``: this runs on every paged listing/association request's ``after``, and the row
    it would otherwise pull in full is never used for anything but its existence."""
    row = store.hubspot_by_id(auth.conn(request), record_id, columns="id")
    return row["id"] if row is not None else None


def _query_limit(request: Request, default: int) -> int | JSONResponse:
    """The first `limit` in the query as real's listings read it: ``default`` when there is none or
    `trim()` empties it, and otherwise `Integer.parseInt` of the value as sent (`_java_int`), or a
    400 with no `category` where that throws. Measured against api.hubapi.com on 2026-11-13: on the
    object listing an empty `limit`, a space, a tab and a newline were served, `0101`, `+101` and
    `１０１` were read as 101, and ` 5`, `5 `, `1.5`, `1e2`, `0x10`, `+`, a no-break space and
    `2147483648` got the 400, as `limit=abc&limit=2` did where `limit=2&limit=abc` served two
    records; on the associations listing a tab was served and `+501`, `0501` and `５０１` were read
    as 501."""
    raw = _first_query(request.query_params, "limit")
    if raw is None or not raw.strip(_TRIM):
        return default
    n = _java_int(raw)
    if n is None:
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": "Unable to parse value for query parameter: limit",
            },
        )
    return n


def _limit_out_of_range(message: str, n: int, category: str = "VALIDATION_ERROR") -> JSONResponse:
    """Real's 400 for a `limit` it read as ``n`` and refuses, naming ``n`` in `context`: `-0` and
    `000` are named `0` (api.hubapi.com, 2026-11-13)."""
    return JSONResponse(
        status_code=400,
        content={
            "status": "error",
            "message": message,
            "context": {"limit": [str(n)]},
            "category": category,
        },
    )


def _listing_limit(request: Request, n: int) -> int | JSONResponse:
    """``n``, the object listing's `limit` as `_query_limit` reads it, or real's 400 for one below
    1, past `_HISTORY_MAX` beside a `propertiesWithHistory` that names a property, or past
    `_PAGE_MAX`. A `propertiesWithHistory` names one when a comma-separated piece of any of its
    values keeps a character through `strip_java_whitespace`."""
    if n < 1:
        return _limit_out_of_range("Limit must be greater than or equal to 1.", n)
    names = (
        strip_java_whitespace(name)
        for value in request.query_params.getlist("propertiesWithHistory")
        for name in value.split(",")
    )
    if n > _HISTORY_MAX and any(names):
        return _limit_out_of_range(_HISTORY_LIMIT_TOO_HIGH, n)
    if n > _PAGE_MAX:
        return _limit_out_of_range("You can only request at most 100 objects in one request.", n)
    return n


def _assoc_limit(request: Request) -> int | JSONResponse:
    """The associations listing's `limit` (`_query_limit`), or real's API_LIMIT 400 for one below 0
    or past `_ASSOC_PAGE_MAX`: `-1`, `-5` and `501` got it from api.hubapi.com on 2026-11-13."""
    n = _query_limit(request, _ASSOC_PAGE_MAX)
    if isinstance(n, JSONResponse):
        return n
    if not 0 <= n <= _ASSOC_PAGE_MAX:
        return _limit_out_of_range(
            f"Limit must be between 0 and {_ASSOC_PAGE_MAX}.", n, "API_LIMIT"
        )
    return n


def _unreadable_int(
    raw: bytes, key: str, value, occurrences: dict | None = None
) -> JSONResponse | None:
    """Real's 400 for a search body `limit` or `after` it cannot read as a Java `int`, or None.
    Measured on `limit` against api.hubapi.com on 2026-11-13: it names a boolean, an array or an
    object where it starts; a number outside Java's int (`2147483648`, `1e10`, `-2147483649.0`)
    just past it, with no `category` (`_past_int`); and a string that, trimmed (`_TRIM`), is not
    empty, not `null` and not read by `Integer.parseInt` (`_java_int`), such as `abc`, `1.5`, `+`
    and `2147483648`, by its field, echoed trimmed (`_unreadable_field`). An `after` of `bogus`
    (2026-09-30) and of `abc` (2026-11-12) got that last 400, and one of `true`, `[]`, `{}`,
    `2147483648` and `"2147483648"` the one `limit` gets (2027-01-01)."""
    if isinstance(value, (bool, list, dict)):
        kind, token = _json_kind(value)
        text = (
            f"Cannot deserialize value of type `int` from {kind} value (token `JsonToken.{token}`)"
        )
        return _invalid_at(raw, (key,), text, occurrences)
    if isinstance(value, (int, float)) and not -(2**31) <= value <= 2**31 - 1:
        return _past_int(raw, (key,), occurrences)
    if isinstance(value, str):
        text = value.strip(_TRIM)
        if text not in ("", "null") and _java_int(text) is None:
            return _unreadable_field((key,), text)
    return None


def _search_int(body: dict, key: str, default: int) -> int:
    """The search body's `limit` or `after` as real reads one `_unreadable_int` passes: `default`
    when the body has none, 0 for `null` and for a string that trims to nothing or to `null`, a
    float cut toward zero, and a string as `_java_int` reads it trimmed. Measured on `limit`
    against api.hubapi.com on 2026-11-13: `null`, `""`, `"  "`, `"null"`, `-0.5` and `"-0"`
    answered the empty page `0` does and `1.5` the page `1` does; `"5"`, `" 5"`, `"+5"`, `"05"` and
    `"٥"` were served; `"201"` and `"0201"` got the range 400 for 201, and `300.5` and `-1.5` the
    one for 300 and -1. Measured on `after`: `1` and `"1"` are the same offset (2026-09-30), and
    `null` and `""` are 0 and `1.5` is 1 (2027-01-01)."""
    if key not in body:
        return default
    value = body[key]
    if isinstance(value, str):
        value = value.strip(_TRIM)
        return 0 if value in ("", "null") else _java_int(value)
    return 0 if value is None else int(value)


def _flag(raw) -> bool:
    """`archived` is true when its value is `true` in any letter case, with nothing trimmed.
    Measured against api.hubapi.com (2026-10-01, 2026-10-07, 2026-10-08): `true`, `TRUE` and `True`
    serve the archived view (a 400 on the types in `_NO_ARCHIVED_PAGING`); `1`, `yes`, `abc`, an
    empty value, and `true` with whitespace before or after it (a space, tab, newline, carriage
    return or no-break space) serve the active one. The Python client `hubspot-api-client` 12.0.0
    sends `True`/`False`, and the Node client `@hubspot/api-client` 14.0.1 sends `true`/`false`."""
    return str(raw or "").lower() == "true"


def _hidden_archived(row, request: Request) -> bool:
    """Whether ``row`` is archived and the request did not ask for archived records, reading
    `archived` as the listing does (`_flag` of its first value). Measured against api.hubapi.com
    over a portal with one archived contact (2026-09-30, 2026-10-09): `GET …/{id}` answers it with
    the 404 a missing id gets, and batch/read with the not-found error a missing id gets, unless the
    first `archived` is `true` in any letter case; an active contact is served by both whatever
    `archived` is."""
    return row["archived"] is not None and not _flag(_first_query(request.query_params, "archived"))


def _first_query(qp, name: str):
    """The first value the query carries for ``name``, or ``None`` when it carries none.
    Real reads a repeated `archived` on an object listing from its first value, where Starlette's
    `QueryParams.get` returns the last. Measured against api.hubapi.com (2026-10-07, 2026-10-08):
    `archived=true&archived=false` answers like `archived=true`, and `archived=false&archived=true`,
    `archived=&archived=true` and `archived=yes&archived=true` like `archived=false`."""
    values = qp.getlist(name)
    return values[0] if values else None


def _java_case_key(value: str) -> str:
    """``value`` with each character upper-cased and then lower-cased, keeping a character whose
    mapping is longer than one, so two strings share a key when Java's `equalsIgnoreCase` calls
    them equal. Java lower-cases U+0130 to `i`, where Python's lower case of it is two
    characters."""
    out = []
    for c in value:
        upper = c.upper() if len(c.upper()) == 1 else c
        lower = "i" if upper == "\u0130" else upper.lower()
        out.append(lower if len(lower) == 1 else upper)
    return "".join(out)


def _props(row) -> dict:
    return store.jcol(row, "properties", {}) or {}


def _served_property(value):
    """One CRM property as the object reads serve it. Measured against api.hubapi.com on 2026-11-28,
    every property the listing, ``GET`` by id, search and batch/read served was a string or null: a
    number its text (``"1.0"``, ``"1.5"``, ``"100"``, ``"-0.0"``), a bool or a booleancheckbox
    enumeration ``"true"`` or ``"false"``, and a multi-select its options joined by ``;``. A list of
    strings, numbers and booleans is a multi-select here, as :func:`_values_of` reads it. An object
    and any other list are served as stored, since no property read was one.
    """
    # A bool is an int, and str(True) is "True". HubSpot serves "true".
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list) and all(isinstance(v, (str, int, float)) for v in value):
        return ";".join(_served_property(v) for v in value)
    return value


def _crm_time(second: int | float) -> str:
    """HubSpot `createdAt` and `updatedAt` carry milliseconds (api.hubapi.com,
    `POST /crm/v3/objects/{objectType}/search` on nine object types, measured 2026-11-13)."""
    whole, millis = divmod(round(second * 1000), 1000)
    clock = synth.utc_datetime(whole).isoformat(timespec="seconds")
    return clock.removesuffix("+00:00") + f".{millis:03d}Z"


def _record(row, keep: list[str] | None = None, associations: dict | None = None) -> dict:
    """One CRM record in HubSpot's object shape. ``keep`` mirrors the ``properties`` query param:
    a projection, not a different record. ``associations`` is the member a read carries when the
    caller asked for links the record has (see :func:`_association_member`)."""
    props = _props(row)
    if keep:
        props = {k: v for k, v in props.items() if k in keep}
    props = {k: _served_property(v) for k, v in props.items()}
    out = {
        # The stored column (assigned at import, see backlot.importer.byo), not a re-hash of
        # HubSpot's id space is probed on a collision, so the row's own stored value
        # with the value this very row was actually assigned and is looked up by.
        "id": row["id"],
        "properties": props,
        "createdAt": _crm_time(row["created_ts"]),
        "updatedAt": _crm_time(
            row["created_ts"] if row["updated_ts"] is None else row["updated_ts"]
        ),
        "archived": bool(row["archived"]),
    }
    if associations is not None:
        out["associations"] = associations
    return out


def _page(rows, limit: int, keep: list[str] | None, associations=None, cursor=None) -> dict:
    """A paged listing. ``rows`` is limit+1 rows when a further page exists — the extra row is the
    only evidence needed, and it is dropped from the response. ``paging.next`` is emitted ONLY
    when it exists: the official client's fetch_all treats its absence as "done", so a server that
    always emits it makes a real client loop forever. ``associations``, when given, maps a row to
    the member its read carries (see :func:`_association_member`). ``cursor`` maps the last row
    to its `after`; without it that is the row's id."""
    has_more = len(rows) > limit
    rows = rows[:limit]
    out: dict = {
        "results": [_record(r, keep, associations(r) if associations else None) for r in rows]
    }
    if has_more:
        after = cursor(rows[-1]) if cursor else rows[-1]["id"]
        out["paging"] = {"next": {"after": after, "link": f"?after={after}"}}
    return out


def _archived_token(row) -> str:
    """The `after` of an archived listing: base64 of `<record id>-<milliseconds>` with each `=`
    written `%3D` (api.hubapi.com, contacts, 2026-12-15). Real's time is `archivedAt`, which a
    corpus does not state, and only the id is read back, so this is `updatedAt`."""
    second = row["created_ts"] if row["updated_ts"] is None else row["updated_ts"]
    token = f"{row['id']}-{round(second * 1000)}".encode()
    return base64.b64encode(token).decode().replace("=", "%3D")


def _archived_token_id(after: str) -> str | None:
    """The record id in an archived listing's `after`, or None for a value real refuses. The `=`
    padding is read as `=`, as `%3D` or left out; the id need not name a record and the time is
    not read (api.hubapi.com, 2026-12-15)."""
    bare = after.replace("%3D", "=").rstrip("=")
    try:
        token = base64.b64decode(bare + "=" * (-len(bare) % 4), validate=True)
    except ValueError:
        return None
    match = re.fullmatch(rb"([0-9]+)-[0-9]+", token)
    return match[1].decode() if match else None


def _keep(raw) -> list[str] | None:
    """`properties` arrives comma-separated on GET and as a list on POST."""
    if raw is None:
        return None
    if isinstance(raw, list):
        return [str(p) for p in raw]
    return [p for p in str(raw).split(",") if p]


# The pairs real answers with a second, `_unlabeled`-suffixed entry for the same link, from the
# same measurement as the member itself (api.hubapi.com, 2026-11-28): the contact-company link
# answered `contact_to_company` AND `contact_to_company_unlabeled` in both directions, and the
# company-deal link `company_to_deal` and `deal_to_company` with their `_unlabeled` twins, while
# contact-deal in both directions answered one entry and no twin. On 2026-12-07 the company-ticket
# link answered `company_to_ticket` and `ticket_to_company` with their twins, while contact-ticket
# and each note, task, call, email and meeting link read answered one entry. Other pairs were not
# measured and are served as contact-deal is.
_ASSOCIATION_TWIN_PAIRS = frozenset(
    {
        ("contacts", "companies"),
        ("companies", "contacts"),
        ("companies", "deals"),
        ("deals", "companies"),
        ("companies", "tickets"),
        ("tickets", "companies"),
    }
)


def _association_side(object_type: str) -> str:
    """The name ``object_type`` takes on its side of an association type: `meeting_event` for
    meetings, as real answered `contact_to_meeting_event` and `meeting_event_to_contact`
    (api.hubapi.com, 2026-12-07), else its singular in :data:`_PLURAL`, or itself where that has
    none."""
    return "meeting_event" if object_type == "meetings" else _PLURAL.get(object_type, object_type)


def _asked_associations(request: Request) -> list[str]:
    """The canonical object types the `associations` parameter asks for, in order of first
    appearance. Measured against api.hubapi.com on 2026-11-28: `company`, `0-2` and `COMPANIES`
    each answered under the key `companies`, and a repeated parameter and a trailing comma
    (`companies,`) as `companies` does; the keys of the member did not follow the order asked, so
    the order here is Backlot's own. A piece that names no type — an `0-<n>` outside
    :data:`_TYPE_IDS` — adds no key, as only the key `companies` was measured to answer."""
    out: list[str] = []
    for value in request.query_params.getlist("associations"):
        pieces = value.split(",")
        if len(pieces) > 1:
            while pieces and not pieces[-1]:
                pieces.pop()
        for piece in pieces:
            canonical = _canonical(piece)
            if canonical is not None and canonical not in out:
                out.append(canonical)
    return out


def _association_member(request: Request, row, asked: list[str], visible) -> dict | None:
    """The `associations` member a record read carries when the caller asked for types the record
    links to, or None. Measured against api.hubapi.com on 2026-11-28, on a portal of five
    contacts, five companies and three deals: one key per asked type the record has a link of,
    `results` holding `{id, type}` with the id a string and the type named `<from>_to_<to>` from
    :func:`_association_side`, a second `_unlabeled` entry for the same link on the pairs in
    :data:`_ASSOCIATION_TWIN_PAIRS`, and no member at all on a record with no link to the asked
    types (2 of the 5 companies).

    A link whose target the caller cannot see is not served: the same target-side ACL the v4
    associations read applies, so a scoped token's record carries only the links it may follow.
    Inside `results` the entries named `<from>_to_<to>` come first and the `_unlabeled` ones after
    them, each run ordered by target id, the store's own order: real answered so on 2026-12-07 for
    each of the three lists that held two targets and their twins (two companies' contacts and one
    company's deals)."""
    conn = auth.conn(request)
    from_type = _canonical(row["object_type"]) or row["object_type"]
    side_from = _association_side(from_type)
    member: dict = {}
    for to_type in asked:
        links: list = []
        after = None
        # Page at 500 like the v4 read: every link is reached, and a page short of the limit is
        # the only evidence there are no more.
        while True:
            page = store.hubspot_associations(
                conn,
                row["id"],
                _aliases(to_type),
                after_to_id=after,
                visible_ids=visible,
                limit=500,
            )
            links += page
            if len(page) < 500:
                break
            after = page[-1]["to_id"]
        if not links:
            continue
        labeled, unlabeled = [], []
        for r in links:
            to = _canonical(r["to_type"]) or r["to_type"]
            name = f"{side_from}_to_{_association_side(to)}"
            labeled.append({"id": r["to_id"], "type": name})
            if (from_type, to) in _ASSOCIATION_TWIN_PAIRS:
                unlabeled.append({"id": r["to_id"], "type": f"{name}_unlabeled"})
        member[to_type] = {"results": labeled + unlabeled}
    return member or None


# HubSpot's standard CRM objects exist in every portal whether or not any records do, so an empty
# `deals` is an empty listing rather than an unknown type. Custom objects exist only where defined,
# which for Backlot means present in the corpus.
_STANDARD_OBJECT_TYPES = frozenset(
    {
        "contacts",
        "companies",
        "deals",
        "tickets",
        "line_items",
        "products",
        "quotes",
        "notes",
        "emails",
        "meetings",
        "calls",
        "tasks",
        "feedback_submissions",
        # Standard objects beyond the CRM's original set -- commerce, sales and marketing types a
        # portal answers for whether or not it holds any records. Each was asked of
        # api.hubapi.com on 2026-08-24 with a scope-less key and answered 403 MISSING_SCOPES,
        # the same as `deals`; `audit_logs`, `objects` and `tickets_pipelines` answered 400 and are
        # therefore absent. This matters to a corpus that holds none of them: a type HubSpot
        # resolves has to answer with an empty page, and answering 400 told the caller that a real
        # type does not exist.
        "orders",
        "carts",
        "subscriptions",
        "commerce_payments",
        "payments",
        "invoices",
        "quote_templates",
        "discounts",
        "fees",
        "taxes",
        "deal_splits",
        "leads",
        "appointments",
        "courses",
        "listings",
        "services",
        "users",
        "goal_targets",
        "marketing_events",
        "campaigns",
        "communications",
        "postal_mail",
        "partner_clients",
    }
)


# A standard object answers to its singular as well as its plural: HubSpot resolves the path
# segment through its object-type registry, so `/crm/v3/objects/deal` reaches the same records as
# `/crm/v3/objects/deals`. Measured against api.hubapi.com on 2026-08-21: with a key that
# authenticates but holds no CRM scopes, the type is resolved BEFORE the scope check, so a
# recognized type — either spelling, and an objectTypeId like `0-3` — answers 403 MISSING_SCOPES
# while an unrecognized word answers 400 `{"status": "error", "message": "Unable to infer object
# type from: nonsuch"}`. Spelled out rather than pluralized by rule: `companies` is not `company`
# plus an `s`, and a wrong guess would invent a type no portal has.
_SINGULAR = {
    "contact": "contacts",
    "company": "companies",
    "deal": "deals",
    "ticket": "tickets",
    "line_item": "line_items",
    "product": "products",
    "quote": "quotes",
    "note": "notes",
    "email": "emails",
    "meeting": "meetings",
    "call": "calls",
    "task": "tasks",
    "feedback_submission": "feedback_submissions",
    # Measured the same way and on the same day as the plurals above. Only these singulars
    # resolve: `appointment`, `course`, `listing` and `payment` answer 400 while their plurals
    # answer 403, so the singular is not a spelling every standard type answers to.
    "order": "orders",
    "cart": "carts",
    "subscription": "subscriptions",
    "commerce_payment": "commerce_payments",
    "invoice": "invoices",
    "quote_template": "quote_templates",
    "discount": "discounts",
    "fee": "fees",
    "tax": "taxes",
    "deal_split": "deal_splits",
    "lead": "leads",
    "service": "services",
    "user": "users",
    "goal_target": "goal_targets",
    "marketing_event": "marketing_events",
    "campaign": "campaigns",
    "communication": "communications",
    "partner_client": "partner_clients",
}
_PLURAL = {plural: singular for singular, plural in _SINGULAR.items()}
# The objectTypeId a standard object ALSO answers to: `/crm/v3/objects/0-3` is deals. These are the
# thirteen pairings HubSpot publishes, each checked against api.hubapi.com on 2026-08-23 — every
# one answers 403 MISSING_SCOPES exactly as its name does, while `0-6`, `0-9`, `0-12`, `0-41` and
# `2-12345` answer 400 `Invalid object or event type id: <id>`, which is the message below.
#
# `0-<n>` is a much wider space than these thirteen: swept on 2026-08-24 and again on 2026-10-19,
# every id from `0-1` to `0-165` resolves apart from eleven gaps, and of `0-166` to `0-700` on
# 2026-10-19 eleven resolve (`0-410`, `0-420` to `0-422`, `0-500`, `0-580`, `0-600`, `0-620`,
# `0-621`, `0-633` and `0-634`) -- so most of the space is internal types with no published name.
# Only measured pairings are mapped, because a name Backlot cannot verify is a name it would be
# inventing; an unmapped id stays a 400 rather than resolving to a guess.
#
# Three more are mapped from real's own answers rather than from that list (measured 2026-10-09
# and 2026-10-15): `0-18`, `0-72` and `0-64` serve the same records as `communications`,
# `deal_splits` and `quote_templates` on the listing, and `0-64` on a record, search and batch/read
# too; `archived=true` on each id is the refusal its name gets, naming the same id; and the v4
# associations route reads each id on either side as it reads the name.
#
# Thirteen more are mapped from real's 403s (measured 2026-10-19 with a key holding no scope on
# them): `PATCH /crm/v3/objects/{type}/1` answered the same 403 MISSING_SCOPES on each id as on the
# name below, byte for byte but for `correlationId`, and so did the listing where it was sent.
# `0-101` answered as both `commerce_payments` and `payments`, and `0-35`, `0-130` and `0-131` as
# `campaigns`, so they stay unmapped, as do `discounts`, `fees`, `taxes` and `postal_mail`, which
# that key could not settle.
#
# A custom object is a `2-<n>`, and its records are addressed here by the name the corpus gave it.
# HubSpot's own alias for one is `p_<name>` (or the fully qualified `p<portalId>_<name>`), but both
# forms answer 400 `Unable to infer object type from: <name>` on a portal that does not hold that
# custom object, so this key cannot show what an EXISTING custom object answers to. Reaching one by
# `p_<name>` is therefore unimplemented rather than decided against.
_TYPE_IDS = {
    "0-1": "contacts",
    "0-2": "companies",
    "0-3": "deals",
    "0-5": "tickets",
    "0-7": "products",
    "0-8": "line_items",
    "0-14": "quotes",
    "0-18": "communications",
    "0-19": "feedback_submissions",
    "0-27": "tasks",
    "0-46": "notes",
    "0-47": "meetings",
    "0-48": "calls",
    "0-49": "emails",
    "0-53": "invoices",
    "0-54": "marketing_events",
    "0-64": "quote_templates",
    "0-69": "subscriptions",
    "0-72": "deal_splits",
    "0-74": "goal_targets",
    "0-115": "users",
    "0-123": "orders",
    "0-136": "leads",
    "0-142": "carts",
    "0-145": "partner_clients",
    "0-162": "services",
    "0-410": "courses",
    "0-420": "listings",
    "0-421": "appointments",
}
# The shape of an objectTypeId, for telling "an id I do not know" apart from "not a type at all":
# HubSpot answers those two with different messages. Its digits are ASCII: `٠-٩٩` and `０-９９`
# (Arabic-Indic and fullwidth) were `Unable to infer object type from` as a path segment and in
# `associations` on 2026-12-06.
_TYPE_ID = re.compile(r"([0-9]+)-([0-9]+)")

# Every spelling of a standard object -> the one Backlot calls canonical (the API's plural).
_CANONICAL = {name: name for name in _STANDARD_OBJECT_TYPES}
_CANONICAL.update(_SINGULAR)
_CANONICAL.update(_TYPE_IDS)
# `meeting_event`, the event-type name real's errors give `meetings`, is a spelling of that type
# too. Measured against api.hubapi.com on 2026-12-05: `meeting_event` answered batch/read with the
# 207 naming MEETING_EVENT, and the listing, `archived=true`, a record, search and the v4
# associations read on either side as `meetings` did, while `meeting_events` answered 400
# `Unable to infer object type from: meeting_events` on each. No write was sent it. It stays out
# of `_SINGULAR`, which `_PLURAL` inverts.
_CANONICAL["meeting_event"] = "meetings"


# `_CANONICAL` keyed by each spelling in upper case, the form `_canonical` reads a segment in.
_CANONICAL_UPPER = {spelling.upper(): name for spelling, name in _CANONICAL.items()}


def _canonical(object_type: str) -> str | None:
    """The canonical name of a standard object type, read in upper case as real reads the path
    segment. Asked of api.hubapi.com (2026-09-30, 2026-10-12), `Contacts`, `CONTACT`, `Companies`
    and `COMPANY` serve the type they spell, and so does a spelling whose upper case is a standard
    one: `contact` followed by U+017F, the long s, upper-cases to `CONTACTS`, and `companies` with
    U+0131, the dotless i, in place of its `i` to `COMPANIES`. The company spellings answered as
    `companies` does on the listing, a record, search and batch/read. `tasks` with U+212A, the
    Kelvin sign, in place of its `k` is `Unable to infer object type`, since that sign upper-cases
    to itself. A custom object keeps its exact spelling: the portal measured holds no custom object
    to ask for in another case."""
    return _CANONICAL_UPPER.get(object_type.upper())


def _aliases(object_type: str) -> list[str]:
    """Every spelling of this object type — plural, singular and objectTypeId — with the one the
    caller asked for first, so a corpus that states two of them keeps the caller's own.

    A type outside the standard set is its own only spelling: a custom object is whatever the corpus
    called it."""
    canonical = _canonical(object_type)
    if canonical is None:
        return [object_type]
    rest = [spelling for spelling in _CANONICAL if _CANONICAL[spelling] == canonical]
    return [object_type] + [spelling for spelling in rest if spelling != object_type]


def _resolve_type(request: Request, object_type: str) -> list[str] | None:
    """Every stored spelling this object type's records may sit under, or None if HubSpot would not
    recognize the type at all.

    A corpus states an object type in whichever spelling it likes — ERB writes `notes`, a converted
    dataset commonly writes `note` — and the records have to be reachable under the vendor's own
    path either way. ALL the spellings, not the first one that exists: a portal has one `deals`
    type, so a record `/objects/deal/{id}` serves cannot be one `/objects/deal` never lists, which
    is what resolving to a single container did to a corpus that stated both.

    Independent of the caller's ACL and of whether any record is visible: a standard type whose
    every record the caller cannot read still exists, and still returns an empty page rather than
    an error."""
    conn = auth.conn(request)
    names = _aliases(object_type)
    if any(store.get_container(conn, "hubspot", name) is not None for name in names):
        return names
    canonical = _canonical(object_type)
    return [canonical] if canonical else None


def _unknown_type(object_type: str) -> JSONResponse:
    """The 400 HubSpot answers a path segment it cannot resolve to a type with — measured, envelope
    included: `status` and `message`, and no `category`."""
    message = (
        f"Invalid object or event type id: {object_type}"
        if _TYPE_ID.fullmatch(object_type)
        else f"Unable to infer object type from: {object_type}"
    )
    return JSONResponse(status_code=400, content={"status": "error", "message": message})


# The 25 code points of Unicode's White_Space property. An `associations` piece of only these was
# `Given empty object or event type id` on 2026-12-06, each alone, where U+0000, U+0001, U+001C to
# U+001F, U+007F, U+00AD, U+180E, U+200B, U+2060 and U+FEFF were each
# `Unable to infer object type from` the piece.
_WHITE_SPACE = "\t\n\x0b\x0c\r \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000" + "".join(
    map(chr, range(0x2000, 0x200B))
)


def _validate_associations(request: Request) -> JSONResponse | None:
    """Real's 400 for an `associations` query parameter, or None. Each value is split at its commas
    as Java's `String.split` splits it, which drops the empty pieces at its end, and the pieces are
    read, the values taken in order, until one is refused with no `category`: an empty piece, or
    one of :data:`_WHITE_SPACE` only, as `Given empty object or event type id`; one that names no
    type and is a `_TYPE_ID` whose numbers are each a Java `int`, served if its first number is 0
    and otherwise refused as `Invalid object or event type id: <piece>`; and any other piece that
    names no type as `Unable to infer object type from: <piece>`, the piece as sent.

    Measured against api.hubapi.com on 2026-11-28 and 2026-12-06, on a contact and on the contacts
    and companies listings: `companies,`, `companies,,`, `,` and `0-99` were served; an empty value,
    `,companies`, `companies,,deals`, `companies, ` and an empty value beside `companies` were
    `Given empty`; `1-99`, `2-99`, `02-99` and `10-99` were `Invalid`; ` companies`,
    `0-2147483648` and `2147483648-1` were `Unable to infer`. `0-0`, `0-100` and `0-500` were
    served where `0-6`, `0-250`, `0-999` and `0-2147483647` were `Invalid`: these answers do not
    settle which `0-<n>` real knows, and here each is served. The 400 comes after a path type real
    cannot infer and before the record id is read (`abc`, `-1`, a missing one), and on a listing
    after a `limit` the parse refuses and before `limit`'s range and `after` are read."""
    for value in request.query_params.getlist("associations"):
        pieces = value.split(",")
        if len(pieces) > 1:
            while pieces and not pieces[-1]:
                pieces.pop()
        for piece in pieces:
            m = _TYPE_ID.fullmatch(piece)
            ids = [_java_int(n) for n in m.groups()] if m else [None]
            if not piece.strip(_WHITE_SPACE):
                message = "Given empty object or event type id"
            elif _resolve_type(request, piece) is not None or ids[0] == 0 and None not in ids:
                continue
            elif None in ids:
                message = f"Unable to infer object type from: {piece}"
            else:
                message = f"Invalid object or event type id: {piece}"
            return JSONResponse(status_code=400, content={"status": "error", "message": message})


def _resolve_cursor(request: Request, after: str | None):
    """(record id, error) for an ``after`` cursor. A cursor that names no record is an error rather
    than a silent restart — a client resuming with a stale cursor would otherwise re-read the whole
    object type as though it were the first page.

    An existence oracle, called out rather than closed: `_existing_id` is unscoped by ACL, so an
    `after` naming a record the caller cannot see resolves (400 only for an id that names NOTHING),
    while the same id as a `GET .../objects/{type}/{id}` path segment is 404 either way. So a caller
    who knows an id is restricted can still learn it EXISTS by passing it as `after` and getting a
    200 instead of a 400. Closing it is a deliberate change of its own — give `_resolve_cursor` a
    `visible_ids` narrowing, like every other reader here."""
    if not after:
        return None, None
    rid = _existing_id(request, after)
    if rid is None:
        return None, _error(400, f"Invalid 'after' cursor: {after}")
    return rid, None


# --------------------------------------------------------------------------- search filters


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _values_of(prop):
    """A property may hold a list (our custom CRM properties do); a filter matches if ANY element
    matches, which is how HubSpot treats multi-value properties."""
    if isinstance(prop, list):
        return [str(x) for x in prop]
    return [str(prop)]


# A token is a run of alphanumerics; `_` separates, so "audit_logging" holds the token "audit".
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Same class as a lookaround pair, so a needle matches only on token boundaries — equivalent to
# testing membership in the haystack's token set, without having to build that set.
_TOK = r"[^\W_]"
# A needle token may carry `*`, which real reads as any run of token characters, the empty run
# included (measured 2026-10-03 and 2026-10-05 on a contact named `Maria`: `Mar*`, `*ari*`,
# `*ria`, `Maria*`, `M*a` and `M**a` find it, `Mar` and `?aria` do not).
_NEEDLE_RE = re.compile(r"(?:[^\W_]|\*)+", re.UNICODE)


def _tokens(s: str) -> set[str]:
    return set(_TOKEN_RE.findall(s.lower()))


def _wildcard_match(needle: str, token: str) -> bool:
    """Whether `token` matches `needle`, where `*` stands for any run of characters.

    Greedy with a single backtrack point, so it is linear in practice and O(len(needle) *
    len(token)) at worst. A regex built from the needle backtracks polynomially on a needle with
    many `*`, and the needle comes from the request."""
    n = t = 0
    star = mark = -1
    while t < len(token):
        if n < len(needle) and needle[n] == "*":
            star, mark = n, t
            n += 1
        elif n < len(needle) and needle[n] == token[t]:
            n += 1
            t += 1
        elif star != -1:
            mark += 1
            n, t = star + 1, mark
        else:
            return False
    return needle[n:].strip("*") == ""


def _needle_matcher(needle: str):
    if "*" not in needle:
        return re.compile(f"(?<!{_TOK}){re.escape(needle)}(?!{_TOK})").search
    return lambda hay: any(_wildcard_match(needle, t) for t in _TOKEN_RE.findall(hay))


@lru_cache(maxsize=512)
def _token_patterns(target: str) -> tuple:
    """One matcher per token in the needle, each called with the lowercased haystack.

    Scanning a large object type called this once per row with the same needle, and tokenizing the
    whole haystack to test a couple of needle tokens: both are wasted. Compiling per needle (cached)
    and searching the haystack lets a miss bail on the first absent token instead of building a full
    token set for every row. A needle token with `*` does tokenize the haystack, to match token by
    token. A token that is only `*` matches any token, so it asks only that the value has one:
    `*` alone found the two contacts with a `jobtitle` and none of the three without (measured
    2026-10-05)."""
    needles = set(_NEEDLE_RE.findall(target.lower()))
    return tuple(_needle_matcher(t) for t in needles)


# The thirteen filter operators, in the order real's refusal lists them (the same order on
# 2026-09-30 and 2026-10-06).
_OPERATORS = (
    "IN",
    "NOT_HAS_PROPERTY",
    "LT",
    "EQ",
    "GT",
    "NOT_IN",
    "GTE",
    "CONTAINS_TOKEN",
    "HAS_PROPERTY",
    "LTE",
    "NOT_CONTAINS_TOKEN",
    "BETWEEN",
    "NEQ",
)
# The thirteen operators in the order real reads an index into them: an integer, or a string of
# digits, from 0 to 12 is the operator at that position, and "13" and "01" are refused as names
# (2026-10-06). Measured against api.hubapi.com on 2026-11-09 with each integer and no `value`: 9
# and 10 answered HAS_PROPERTY's and NOT_HAS_PROPERTY's pages, 6 was refused as "6" is, as BETWEEN
# without a `highValue` (2026-10-06), and each other index as "operator <name> requires a value",
# or "values" for 7 and 8, naming the operator at its position. "9" answered 9's page.
_OPERATORS_BY_INDEX = (
    "EQ",
    "NEQ",
    "LT",
    "LTE",
    "GT",
    "GTE",
    "BETWEEN",
    "IN",
    "NOT_IN",
    "HAS_PROPERTY",
    "NOT_HAS_PROPERTY",
    "CONTAINS_TOKEN",
    "NOT_CONTAINS_TOKEN",
)
_OPERATOR_INDEXES = {str(i): name for i, name in enumerate(_OPERATORS_BY_INDEX)}
# What Java's `String.trim` strips from both ends, which real does to an operator before reading
# it: `EQ` after a space, a tab or a U+0001 still reads as `EQ`, after a U+00A0 or before a U+2003
# it does not (measured 2026-10-06).
_TRIM = "".join(map(chr, range(0x21)))
_WS = re.compile(r"[ \t\n\r]*")
_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


def _operator(f: dict):
    """The operator filter `f` reads as: an index (`_OPERATORS_BY_INDEX`) as the operator at that
    position, and a name trimmed (`_TRIM`). A filter with no operator or a null one reads as EQ;
    `_incomplete_filter` refuses it."""
    op = f.get("operator")
    if isinstance(op, int):
        return _OPERATORS_BY_INDEX[op]
    op = (op or "EQ").strip(_TRIM)
    return _OPERATOR_INDEXES.get(op, op)


def _token_span(raw: bytes, path: tuple, occurrences: dict | None = None) -> tuple[str, int, int]:
    """The decoded body and the start/end offsets of its value at `path`.

    Walk parsed values, so braces in strings or nested objects do not end a value early. A key
    repeated in an object resolves to its last occurrence, the one `json.loads` keeps, unless
    `occurrences` maps the step's depth in `path` to the occurrence to resolve to instead.
    """
    encoding = json.detect_encoding(raw)
    if encoding == "utf-8-sig":
        encoding = "utf-8"
    text = raw.decode(encoding, "surrogatepass")
    decoder = json.JSONDecoder()
    pos = _WS.match(text, 1 if text.startswith("\ufeff") else 0).end()
    for depth, step in enumerate(path):
        pos = _WS.match(text, pos + 1).end()
        if isinstance(step, int):
            for _ in range(step):
                pos = _WS.match(text, decoder.raw_decode(text, pos)[1]).end()
                pos = _WS.match(text, pos + 1).end()
            continue
        target = (occurrences or {}).get(depth)
        seen = 0
        found = pos
        while text[pos] != "}":
            key, pos = decoder.raw_decode(text, pos)
            pos = _WS.match(text, _WS.match(text, pos).end() + 1).end()
            if key == step:
                if target is None or seen == target:
                    found = pos
                seen += 1
            pos = _WS.match(text, decoder.raw_decode(text, pos)[1]).end()
            if text[pos] == ",":
                pos = _WS.match(text, pos + 1).end()
        pos = found
    return text, pos, decoder.raw_decode(text, pos)[1]


def _token_at(raw: bytes, path: tuple, occurrences: dict | None = None) -> tuple[int, int]:
    """Where the value at `path` starts in the JSON body `raw`, as real reports a position: a
    1-based line and a 1-based column counted in UTF-8 bytes, so `ééé` before the value moves it
    six columns and a CRLF line ending none (measured 2026-10-06), a lone CR is a line break and a
    byte-order mark three columns of line 1 (2026-10-13). A key the body repeats resolves as in
    `_token_span`."""
    text, pos, _ = _token_span(raw, path, occurrences)
    return _position(text, pos)


def _closing_at(raw: bytes, path: tuple, occurrences: dict | None = None) -> tuple[int, int]:
    """The closing brace of the object at `path`, in the same coordinates as `_token_at`."""
    text, _, end = _token_span(raw, path, occurrences)
    return _position(text, end - 1)


class _InOrder(dict):
    """A JSON object as `json.loads` reads it, a key it repeats holding its last value, with
    `members`: its members in body order, a repeated key once per occurrence with the value that
    occurrence holds."""

    def __init__(self, members: list):
        super().__init__(members)
        self.members = members


def _in_order(raw: bytes) -> _InOrder:
    """`raw` read as `json_body` reads it, with each object an `_InOrder`, and an empty one where
    `json_body` answers `{}`."""
    try:
        body = json.loads(raw, object_pairs_hook=_InOrder)
    except (ValueError, RecursionError):
        return _InOrder([])
    return body if isinstance(body, _InOrder) else _InOrder([])


def _position(text: str, pos: int) -> tuple[int, int]:
    """The offset `pos` into the decoded body `text` as `_token_at` reports a position."""
    line_start = 0
    line = 1
    for m in _LINE_BREAK_RE.finditer(text[:pos]):
        line_start = m.end()
        line += 1
    column = len(text[line_start:pos].encode("utf-8", "surrogatepass")) + 1
    return line, column


# A JSON string, or one of the three number tokens `json.loads` reads and JSON does not have. A
# string is matched so that a token spelled inside one is passed over.
_NON_STANDARD_NUMBER = re.compile(r'"(?:[^"\\]|\\.)*"|-?Infinity|NaN')


def _non_standard_number(raw: bytes) -> tuple[tuple[int, int], JSONResponse] | tuple[None, None]:
    """Where the first `NaN`, `Infinity` or `-Infinity` in a POST body starts, and real's 400 for
    it; `(None, None)` when the body holds none.

    Measured against api.hubapi.com on 2026-10-12 and 2026-10-13, on `batch/read` and `search`: real
    refuses the token wherever it stands, in a member it does not read and as the whole body too,
    names it with its sign, and gives the column just past it, in an envelope with no `category`. It
    reads the body in order and stops at the first value it cannot read, so a value
    `_refuse_a_batch_read_shape`, `_refuse_a_search_shape` or `_refuse_an_operator` refuses is named
    instead when it starts ahead of the token (`{"inputs":[5,NaN]}` names the `5`,
    `{"inputs":[NaN,5]}` the token). A byte that does not decode in the body's encoding stops real
    too, with a 400 of its own that this router does not send, so only the text ahead of the first
    such byte is scanned: a token there is named, and a body with none is left to the route.
    `json.loads` reads the three as floats, so without this the routes answer for a float there."""
    encoding = json.detect_encoding(raw)
    if encoding == "utf-8-sig":
        encoding = "utf-8"
    try:
        text = raw.decode(encoding, "surrogatepass")
    except UnicodeDecodeError as e:
        # `e.start` counts from past a UTF-8 byte-order mark, as `e.object` does and `raw` does not
        text = e.object[: e.start].decode(encoding, "surrogatepass")
    for found in _NON_STANDARD_NUMBER.finditer(text):
        token = found[0]
        if token.startswith('"'):
            continue
        line, column = _position(text, found.end())
        return _position(text, found.start()), JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": f"Invalid input JSON on line {line}, column {column}: Non-standard "
                f"token '{token}': enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow",
            },
        )
    return None, None


def _ahead(raw: bytes, path: tuple, before: tuple[int, int] | None) -> bool:
    """Whether the value at `path` starts ahead of `before`, as every value does when `before` is
    None."""
    return before is None or _token_at(raw, path) < before


def _refuse_an_operator(
    raw: bytes, body: _InOrder, before: tuple[int, int] | None = None
) -> JSONResponse | None:
    """Real's 400 for the first filter, in body order, whose operator is a string it cannot read, or
    None.

    An operator that trims to nothing is named by its path in the body; one that trims to anything
    but a name in `_OPERATORS` or an index (`_OPERATOR_INDEXES`) is named by where it starts
    (`_token_at`). Real reads the body in order and stops at the first operator of either kind. It
    stops there too when the filter repeats `operator` with a readable one after it, and when
    `filterGroups` itself repeats with an unreadable operator in an earlier value, so each
    occurrence of a repeated key is read in turn (measured 2026-11-10). An operator that is not a
    string is `_unreadable_member`'s. An operator from `before` on is left to what starts there:
    the token `_non_standard_number` found, or the value `_refuse_a_search_shape` names."""
    seen: dict = {}
    for key, groups in body.members:
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        if key != "filterGroups" or not isinstance(groups, list):
            continue
        for i, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            counted: dict = {}
            for name, filters in group.members:
                index = counted.get(name, 0)
                counted[name] = index + 1
                if name != "filters" or not isinstance(filters, list):
                    continue
                for j, f in enumerate(filters):
                    if not isinstance(f, dict):
                        continue
                    taken: dict = {}
                    for member, op in f.members:
                        spot = taken.get(member, 0)
                        taken[member] = spot + 1
                        if member != "operator" or not isinstance(op, str):
                            continue
                        op = op.strip(_TRIM)
                        if op in _OPERATORS or op in _OPERATOR_INDEXES:
                            continue
                        path = ("filterGroups", i, "filters", j, "operator")
                        position = _token_at(raw, path, {0: occurrence, 2: index, 4: spot})
                        if before is not None and position >= before:
                            return None
                        if op == "":
                            return _unreadable_field(path)
                        return _invalid(
                            position,
                            f"Enum type must be one of: [{', '.join(_OPERATORS)}]",
                        )
    return None


def _refuse_too_many_in_values(
    raw: bytes, body: _InOrder, before: tuple[int, int] | None = None
) -> tuple[tuple[int, int], JSONResponse] | tuple[None, None]:
    """Where the first filter, in body order, whose `IN` or `NOT_IN` names more than 100
    distinct values closes, and real's 400 for it, or `(None, None)`.

    Measured against api.hubapi.com on 2026-11-15 and 2026-11-17, contacts search: real refuses
    the count however the search is evaluated, one filter group or many, and reports it at the
    filter's closing brace (101 values at column 784 and 994 at column 7928 of the bodies that
    carried them, a `NOT_IN` of 101 at column 788). It counts the distinct values, each by the
    text `_scalars_as_text` reads it as: 100 texts with a repeat of one, `"\\u00760"` beside
    `"v0"`, `"1"` beside `1`, `"1.0"` beside `1.0`, `"1e1"` beside `1e1`, `"true"` beside `true`
    and 994 copies of one text were served, while `"1"` beside `1.0`, `"10"` beside `1e1`, a
    text in another case or after a space, `""`, and `null` beside `"null"` each counted once
    more. The walk follows `_refuse_an_operator`'s, occurrences of a repeated key included, and of
    a filter's repeated `values` the last is counted (2026-11-17). A filter closing at or past
    `before` is left to what starts there.
    """
    seen: dict = {}
    for key, groups in body.members:
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        if key != "filterGroups" or not isinstance(groups, list):
            continue
        for i, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            counted: dict = {}
            for name, filters in group.members:
                index = counted.get(name, 0)
                counted[name] = index + 1
                if name != "filters" or not isinstance(filters, list):
                    continue
                for j, f in enumerate(filters):
                    if not isinstance(f, dict):
                        continue
                    try:
                        if _operator(f) not in ("IN", "NOT_IN"):
                            continue
                    except (IndexError, KeyError, AttributeError):
                        # an operator `_operator` cannot read is the shape refusal's to name
                        continue
                    values = f.get("values")
                    if not isinstance(values, list) or len(values) <= 100:
                        continue
                    path = ("filterGroups", i, "filters", j)
                    at = {0: occurrence, 2: index}
                    position = _closing_at(raw, path, at)
                    if before is not None and position >= before:
                        return None, None
                    text, start, end = _token_span(raw, path + ("values",), at)
                    spelt = json.loads(text[start:end], parse_int=str, parse_float=str)
                    count = len({json.dumps(s) if isinstance(s, bool) else s for s in spelt})
                    if count > 100:
                        message = f"too many IN list values (count: {count}, max allowed: 100)"
                        return position, _invalid(position, message)
    return None, None


def _java_double(x: float) -> str:
    """``x`` as real echoes it, in the form of Java's `Double.toString`: plain from 10^-3 up to
    10^7, and otherwise with one digit before the point (`1.0E7`, `1.23456789125E8`, `1.0E-4`)."""
    if x == 0 or 1e-3 <= abs(x) < 1e7:
        return repr(x)
    if abs(x) == float("inf"):
        return "Infinity" if x > 0 else "-Infinity"
    digits = repr(abs(x)).split("e")[0].replace(".", "").strip("0")
    mantissa, exponent = format(x, f".{max(len(digits) - 1, 1)}e").split("e")
    return f"{mantissa}E{int(exponent)}"


def _json_kind(value) -> tuple[str, str]:
    """The JSON value `value` as real's type-mismatch texts name it: its kind and its token."""
    if isinstance(value, bool):
        return "Boolean", "VALUE_TRUE" if value else "VALUE_FALSE"
    if isinstance(value, int):
        return "Integer", "VALUE_NUMBER_INT"
    if isinstance(value, float):
        return "Floating-point", "VALUE_NUMBER_FLOAT"
    if isinstance(value, str):
        return "String", "VALUE_STRING"
    if isinstance(value, list):
        return "Array", "START_ARRAY"
    return "Object", "START_OBJECT"


def _not_a_list(value) -> str:
    """Real's text for a member it reads as a list when the body holds something else there."""
    kind, token = _json_kind(value)
    return f"Cannot deserialize value of type <>` from {kind} value (token `JsonToken.{token}`)"


def _mismatched(value) -> str:
    """Real's text for an array or object where it reads a string, an array where it reads an
    object, and a boolean, float, array or object where it reads an operator."""
    kind, token = _json_kind(value)
    return f"Cannot deserialize value of type  from {kind} value (token `JsonToken.{token}`)"


def _not_an_object(item) -> str:
    """Real's text for a list element it reads as an object when the body holds a string, an array,
    a boolean or a number there, and for a string `properties`, `propertiesWithHistory` or filter
    `values`. A string is echoed trimmed (`_TRIM`); for an integer it names the narrowest of Java's
    int, long and BigInteger that holds the value."""
    if isinstance(item, list):
        return _mismatched(item)
    if isinstance(item, str):
        arg, shown = "String", f"String value ('{item.strip(_TRIM)}')"
    elif isinstance(item, bool):
        arg, shown = "boolean/Boolean", f"boolean value ({str(item).lower()})"
    elif isinstance(item, float):
        arg, shown = "double/Double", f"Number value ({_java_double(item)})"
    elif -(2**31) <= item < 2**31:
        arg, shown = "int/Int", f"Number value ({item})"
    elif -(2**63) <= item < 2**63:
        arg, shown = "long/Long", f"Number value ({item})"
    else:
        arg, shown = "BigInteger", f"Number value ({item})"
    return (
        "Cannot construct instance of  (although at least one Creator exists): "
        f"no {arg}-argument constructor/factory method to deserialize from {shown}"
    )


def _invalid(position: tuple[int, int], text: str) -> JSONResponse:
    line, column = position
    return _error(400, f"Invalid input JSON on line {line}, column {column}: {text}")


def _invalid_at(
    raw: bytes, path: tuple, text: str, occurrences: dict | None = None
) -> JSONResponse:
    return _invalid(_token_at(raw, path, occurrences), text)


def _field(path: tuple) -> str:
    """The body path `path` as real names a field: `filterGroups[0].filters[1].operator`."""
    return "".join(f"[{step}]" if isinstance(step, int) else f".{step}" for step in path)[1:]


def _unreadable_field(path: tuple, value: str = "") -> JSONResponse:
    """Real's 400 naming the field at `path` and echoing `value`, for a value there that it parses
    and cannot take: a string that trims (`_TRIM`) to nothing, echoed as nothing, or an integer
    operator in Java's int that indexes no operator (`_OPERATORS_BY_INDEX`), echoed as itself."""
    text = f'unable to deserialize field "{_field(path)}". Invalid value: {value}'
    return _error(400, "Invalid input JSON: " + text)


def _past_int(raw: bytes, path: tuple, occurrences: dict | None = None) -> JSONResponse:
    """Real's 400 for an integer at `path` outside Java's int where it reads an int, named just past
    the integer, in an envelope with no `category`."""
    text, start, end = _token_span(raw, path, occurrences)
    line, column = _position(text, end)
    return JSONResponse(
        status_code=400,
        content={
            "status": "error",
            "message": f"Invalid input JSON on line {line}, column {column}: Numeric value "
            f"({text[start:end]}) out of range of int (-2147483648 - 2147483647)",
        },
    )


def _unbuildable(
    raw: bytes, path: tuple, item, occurrences: dict | None = None
) -> tuple[tuple[int, int], JSONResponse]:
    """Where the value at `path` starts, and real's 400 for it, for a list element that is not an
    object, or for a string where real reads a list: a string that trims (`_TRIM`) to nothing is
    named by its field (`_unreadable_field`), anything else where it starts (`_not_an_object`)."""
    position = _token_at(raw, path, occurrences)
    if isinstance(item, str) and not item.strip(_TRIM):
        return position, _unreadable_field(path)
    return position, _invalid(position, _not_an_object(item))


def _refuse_a_batch_read_shape(
    raw: bytes, body: dict, before: tuple[int, int] | None = None
) -> JSONResponse | None:
    """Real's 400 for a batch/read body it cannot read, or None. Measured against api.hubapi.com on
    2026-10-09, 2026-10-11 and 2026-10-12: real reads `inputs`, `properties` and
    `propertiesWithHistory` in body order and stops at the first that is neither null nor a list, or
    at the first element of `inputs` that is neither an object nor a string, naming where that value
    starts. An object or array in an input's `id` or either properties list is named where it
    starts too, and so is one in `idProperty`, measured on 2026-10-11 for an array and on 2026-12-26
    for an object. A missing or null `id` is refused at the input's closing brace. A string
    `properties` or `propertiesWithHistory` is echoed trimmed (`_TRIM`), and one that trims to
    nothing is named by its field alone. A null element of either properties list, and a null
    element of `inputs`, are deferred until after the other value refusals. Then `properties`
    is named first, followed by `propertiesWithHistory`, then a null input, whatever their order
    in the body (measured 2026-10-18). A properties element is named at the body's closing brace;
    a null input's envelope has no `category`. With a `before` from `_non_standard_number`, a
    refusal from there on and the deferred null elements are left to the token."""
    null_input = False
    null_properties = set()
    for key, value in body.items():
        if key == "idProperty":
            if isinstance(value, (dict, list)):
                if not _ahead(raw, (key,), before):
                    return None
                return _invalid_at(raw, (key,), _mismatched(value))
            continue
        if key not in ("inputs", "properties", "propertiesWithHistory") or value is None:
            continue
        if not isinstance(value, list):
            if not _ahead(raw, (key,), before):
                return None
            if key == "inputs" or not isinstance(value, str):
                return _invalid_at(raw, (key,), _not_a_list(value))
            return _unbuildable(raw, (key,), value)[1]
        for i, item in enumerate(value):
            path = (key, i)
            if key == "inputs":
                if item is None:
                    null_input = True
                    continue
                if not isinstance(item, (str, dict)):
                    if not _ahead(raw, path, before):
                        return None
                    return _invalid_at(raw, path, _not_an_object(item))
                if isinstance(item, str):
                    continue
                if item.get("id") is None:
                    position = _closing_at(raw, path)
                    if before is not None and position >= before:
                        return None
                    line, column = position
                    return _error(
                        400,
                        f"Invalid input JSON on line {line}, column {column}. "
                        "Some required fields were not set: [id]",
                    )
                item = item["id"]
                path += ("id",)
            elif item is None:
                null_properties.add(key)
                continue
            if isinstance(item, (dict, list)):
                if not _ahead(raw, path, before):
                    return None
                return _invalid_at(raw, path, _mismatched(item))
    if before is None:
        for key in ("properties", "propertiesWithHistory"):
            if key in null_properties:
                line, column = _closing_at(raw, ())
                return _error(
                    400, f"Invalid input JSON on line {line}, column {column}: {key} element"
                )
        if null_input:
            return JSONResponse(
                status_code=400,
                content={"status": "error", "message": "Input IDs must be non-null."},
            )
    return None


# The filter members real reads as text.
_TEXT_MEMBERS = ("propertyName", "value", "highValue")


def _incomplete_filter(f: dict) -> str | None:
    """What real's 400 says after the column for a filter that lacks a member it needs, or that asks
    `HAS_PROPERTY` or `NOT_HAS_PROPERTY` with a `value`, or None for any other filter.

    Measured against api.hubapi.com on 2026-09-30, 2026-10-03 and 2026-11-09, contacts search. A
    null `propertyName`, `operator` or `value` is one the filter lacks. A `BETWEEN` with neither
    `value` nor `highValue` got `Error validating request.` in place of the two texts.

    Not measured, and refused by the same rule: a filter with neither `propertyName` nor `operator`,
    a `BETWEEN` with a `highValue` alone or a null one, a `NOT_HAS_PROPERTY` with a `value`, a
    `HAS_PROPERTY` with an empty one, and a null `values`. Nor is the order against another refusal
    in the body: it is the one `_refuse_too_many_in_values` was measured to have, by position."""
    unset = [name for name in ("propertyName", "operator") if f.get(name) is None]
    if unset:
        return f". Some required fields were not set: [{', '.join(unset)}]"
    op = _operator(f)
    if op in ("HAS_PROPERTY", "NOT_HAS_PROPERTY"):
        wrong = [] if f.get("value") is None else ["no value"]
    elif op in ("IN", "NOT_IN"):
        wrong = ["values"] if f.get("values") is None else []
    else:
        wrong = ["a value"] if f.get("value") is None else []
        if op == "BETWEEN" and f.get("highValue") is None:
            wrong.append("a highValue")
    if len(wrong) > 1:
        return ": Error validating request."
    return f": operator {op} requires {wrong[0]}" if wrong else None


def _unreadable_member(
    raw: bytes, path: tuple, f: _InOrder, occurrences: dict
) -> tuple[tuple[int, int], JSONResponse] | tuple[None, None]:
    """Where the first member of the filter `f` at `path`, in body order, that real cannot read
    starts, and real's 400 for it, or `(None, None)`.

    Measured against api.hubapi.com on 2026-11-09. Real refuses an array or object in a member of
    `_TEXT_MEMBERS` (`_mismatched`), and reads a number or boolean there (`_scalars_as_text`). It
    reads an integer `operator` from 0 to 12 as an index (`_operator`), refuses any other integer in
    Java's int by its field (`_unreadable_field`) and one outside Java's int just past it
    (`_past_int`), and refuses a boolean, float, array or object operator (`_mismatched`); a string
    operator is `_refuse_an_operator`'s. It reads a list or a null `values`, refuses a string there
    as `_unbuildable` does and any other value with `_not_a_list`, and refuses an array or object
    element of the list (`_mismatched`). A member real does not read, `"x": []` among them, is
    passed over. A member a filter repeats is read at each occurrence in turn (`occurrences` names,
    by depth in `path`, the occurrence of each key on the way to the filter), so an unreadable first
    value is named even with a readable one after it: the array in
    `"operator": [], "operator": "EQ"` (2026-11-10) and in `"value": [], "value": "x"`, and the `5`
    in `"values": 5, "values": ["x"]` (2026-11-15).

    Real also refuses a null element of `values` with a 400 of its own, which this router does not
    model."""

    def refused(at: tuple, text: str, at_occurrences: dict):
        position = _token_at(raw, at, at_occurrences)
        return position, _invalid(position, text)

    seen: dict = {}
    for name, value in f.members:
        index = seen.get(name, 0)
        seen[name] = index + 1
        at = path + (name,)
        at_occurrences = {**occurrences, len(path): index}
        if name in _TEXT_MEMBERS and isinstance(value, (dict, list)):
            return refused(at, _mismatched(value), at_occurrences)
        if name == "operator" and not isinstance(value, (str, type(None))):
            if isinstance(value, (bool, float, dict, list)):
                return refused(at, _mismatched(value), at_occurrences)
            if not 0 <= value < len(_OPERATORS_BY_INDEX):
                in_int = -(2**31) <= value < 2**31
                response = (
                    _unreadable_field(at, str(value))
                    if in_int
                    else _past_int(raw, at, at_occurrences)
                )
                return _token_at(raw, at, at_occurrences), response
        if name == "values" and value is not None:
            if isinstance(value, str):
                return _unbuildable(raw, at, value, at_occurrences)
            if not isinstance(value, list):
                return refused(at, _not_a_list(value), at_occurrences)
            for k, item in enumerate(value):
                if isinstance(item, (dict, list)):
                    return refused(at + (k,), _mismatched(item), at_occurrences)
    return None, None


def _refuse_a_search_shape(
    raw: bytes, body: _InOrder, before: tuple[int, int] | None = None
) -> tuple[tuple[int, int], JSONResponse] | tuple[None, None]:
    """Real's 400 for a search body it cannot read, with where the value it names starts, or
    `(None, None)`. Measured against api.hubapi.com on 2026-10-01, 2026-11-09, 2026-11-12,
    2026-11-13 and 2026-11-15: real reads the body in order and stops at the first value it cannot
    read, naming where it starts: a `sorts`, `filterGroups` or a group's `filters` that is neither
    null nor a list (`_not_a_list`), an element of `sorts` that is neither a string nor an object
    (`_mismatched`), an element of `filterGroups` or `filters` that is not an object
    (`_unbuildable`), a filter member `_unreadable_member` refuses, a `query` that is an array or an
    object, or a `limit` or `after` `_unreadable_int` refuses. A filter `_incomplete_filter` names
    is refused at its closing brace. A sort object whose `direction` is a
    string other than `ASCENDING` and `DESCENDING`, or that has no string `propertyName`, is refused
    at its closing brace, the direction first; a `direction` the object repeats is read by its last
    value, so `{"direction": "x", "direction": "ASCENDING"}` was served on 2026-11-16. A null
    element is named at the closing brace of the object holding its list, the body's for `sorts` and
    `filterGroups` and the group's for `filters`: after that object's other values and ahead of a
    later element, `query` or non-standard token. With a null in both `sorts` and `filterGroups`,
    the `filterGroups` one is named, whichever comes first. A null `sorts`, `filterGroups`,
    `filters` or `query`, and a group with no `filters`, are read. With a `before` from
    `_non_standard_number`, a value from there on is left to the token. A key the body repeats is
    read at each of its occurrences in order, not only by the last value, the one `json.loads`
    keeps, so the first value real cannot read is the one named:
    `{"filterGroups": "x", "filterGroups": []}` names the `"x"` and
    `{"filterGroups": [], "filterGroups": "x"}` the later `"x"` (measured 2026-11-10). A null
    element is named only in the last `sorts` or `filterGroups` the body holds and the last
    `filters` its group holds: `{"filterGroups": [null], "filterGroups": []}` and
    `{"filterGroups": [{"filters": [null], "filters": []}]}` were the page of the empty list on
    2026-11-15, as `{"sorts": [null], "sorts": []}` was on 2026-11-16, and
    `{"filterGroups": [{"filters": [null]}], "filterGroups": [{"filters": []}]}` the 400 at the
    first group's closing brace (2026-11-15)."""

    def named(position, response):
        if before is not None and position >= before:
            return None, None
        return position, response

    null_group = null_sort = False
    seen: dict = {}
    for key, value in body.members:
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        at = {0: occurrence}
        if key == "query":
            if isinstance(value, (dict, list)):
                position = _token_at(raw, (key,), at)
                return named(position, _invalid(position, _mismatched(value)))
            continue
        if key in ("limit", "after"):
            refusal = _unreadable_int(raw, key, value, at)
            if refusal is not None:
                return named(_token_at(raw, (key,), at), refusal)
            continue
        if key == "sorts":
            null_sort = False
            if value is None:
                continue
            if not isinstance(value, list):
                position = _token_at(raw, (key,), at)
                return named(position, _invalid(position, _not_a_list(value)))
            for j, item in enumerate(value):
                if item is None:
                    null_sort = True
                    continue
                path = (key, j)
                if not isinstance(item, (str, dict)):
                    position = _token_at(raw, path, at)
                    return named(position, _invalid(position, _mismatched(item)))
                if isinstance(item, dict):
                    position = _closing_at(raw, path, at)
                    direction = item.get("direction")
                    if isinstance(direction, str) and direction not in ("ASCENDING", "DESCENDING"):
                        return named(
                            position,
                            _error(400, f"Invalid input JSON: No enum constant .{direction}"),
                        )
                    if not isinstance(item.get("propertyName"), str):
                        return named(
                            position,
                            _bare_error(
                                400,
                                {
                                    "message": (
                                        "Invalid input JSON: Cannot build SortField, "
                                        "some of required attributes are not set [propertyName]"
                                    )
                                },
                            ),
                        )
            continue
        if key != "filterGroups":
            continue
        null_group = False
        if value is None:
            continue
        if not isinstance(value, list):
            position = _token_at(raw, (key,), at)
            return named(position, _invalid(position, _not_a_list(value)))
        for i, group in enumerate(value):
            if group is None:
                null_group = True
                continue
            if not isinstance(group, dict):
                return named(*_unbuildable(raw, (key, i), group, at))
            counted: dict = {}
            null_filter = False
            for name, filters in group.members:
                index = counted.get(name, 0)
                counted[name] = index + 1
                if name != "filters":
                    continue
                null_filter = False
                if filters is None:
                    continue
                filters_at = {**at, 2: index}
                if not isinstance(filters, list):
                    position = _token_at(raw, (key, i, "filters"), filters_at)
                    return named(position, _invalid(position, _not_a_list(filters)))
                for j, f in enumerate(filters):
                    if f is None:
                        null_filter = True
                        continue
                    path = (key, i, "filters", j)
                    if not isinstance(f, dict):
                        return named(*_unbuildable(raw, path, f, filters_at))
                    position, response = _unreadable_member(raw, path, f, filters_at)
                    if response is not None:
                        return named(position, response)
                    incomplete = _incomplete_filter(f)
                    if incomplete is not None:
                        position = _closing_at(raw, path, filters_at)
                        line, column = position
                        message = f"Invalid input JSON on line {line}, column {column}{incomplete}"
                        return named(position, _error(400, message))
            if null_filter:
                position = _closing_at(raw, (key, i), at)
                return named(position, _invalid(position, "filters element"))
    if null_group or null_sort:
        position = _closing_at(raw, ())
        element = "filterGroups element" if null_group else "sorts element"
        return named(position, _invalid(position, element))
    return None, None


def _scalars_as_text(raw: bytes, body: dict) -> dict:
    """`body` with each number or boolean real reads as text spelt as the body spells it: `query`,
    and in each filter `propertyName`, `value`, `highValue` and the elements of `values`. Measured
    against api.hubapi.com on 2026-11-09, each body against the same body with the text in its
    place: `5`, `1.5` and `true` in `query`, `value` and `values`, `1.50` in `query` and `values`,
    and `5` and `true` in `highValue`, answered the page their text does, and `5` and `1.5` in
    `propertyName` the 400 their text does, for a property the portal does not have. A number keeps
    its spelling, as a number id in a batch/read body does in real's 207 (`_batch_read_id`). `body`
    is one `_refuse_a_search_shape` has passed, so each of its groups and filters is an object."""
    if not body:
        # `json_body`'s answer for a body it could not read as an object: nothing to spell
        return body
    spelt = json.loads(raw, parse_int=str, parse_float=str)

    def text(spelling):
        return json.dumps(spelling) if isinstance(spelling, bool) else spelling

    def filter_as_text(f: dict, sf: dict) -> dict:
        f = {k: text(sf[k]) if k in _TEXT_MEMBERS else v for k, v in f.items()}
        if isinstance(f.get("values"), list):
            f["values"] = [text(s) for s in sf["values"]]
        return f

    out = dict(body)
    if "query" in body:
        out["query"] = text(spelt["query"])
    if body.get("filterGroups"):
        out["filterGroups"] = [
            {**g, "filters": [filter_as_text(f, sf) for f, sf in zip(g["filters"], sg["filters"])]}
            if g.get("filters")
            else g
            for g, sg in zip(body["filterGroups"], spelt["filterGroups"])
        ]
    return out


def _hubspot_fold(value: str) -> str:
    """A string property as a search filter compares it: in NFKC, folded as Lucene's
    `ASCIIFoldingFilter` folds it (:mod:`backlot.ascii_folding`), then in lower case. Read off
    real's answers; the vendor does not say which analyzer its search runs.

    Measured against api.hubapi.com on 2026-10-16 and 2026-10-25, ``firstname EQ`` against
    contacts stored as ``Maria``, ``Brian``, ``bob`` and ``cara``. Each letter the table folds that
    was sent matched the letter it folds to: ``MARÍA``, ``MARİA``, ``marıa``, ``maʀia``, ``BØB``,
    ``bᴏb``, ``ƀob``, ``ʙob``, ``Mɐria``, ``Məria``, ``bɔb``, ``Briaŋ``, ``ɯaria``, ``ᴄara``,
    ``ȼara``, ``MarƗa`` and ``Maɍia`` among them. So did each that NFKC takes to one, fullwidth
    ``ＭＡＲＩＡ``, ``Mªria``, ``bºb``, ``bⓞb``, ``Marⅰa``, ``Marℹa`` and ``ℳaria``, and an acute or a
    diaeresis NFKC composes with the letter before it, ``maria`` + U+0301 and ``bo`` + U+0308 +
    ``b``. ``Mɑria`` (U+0251), ``Marɩa`` (U+0269) and ``bᴑb`` (U+1D11), which the table leaves, did
    not, nor did a Greek capital iota, a Cyrillic ``о`` or ``і``, a mark NFKC leaves on its own
    (``b`` + U+0302 + ``ob``, ``bob`` + U+0308) or a value whose spaces differ. ``IN`` and ``NEQ``
    compare the same way; an enumeration property does not fold at all, which its caller decides.
    """
    text = unicodedata.normalize("NFKC", str(value))
    return text.translate(ascii_folding.TABLE).lower()


def _match_one(prop, f: dict) -> bool:
    op = _operator(f)
    present = prop is not None
    if op == "HAS_PROPERTY":
        return present
    if op == "NOT_HAS_PROPERTY":
        return not present
    if not present:
        # Of the operators below, a record without the property matches only the three negative
        # ones: real includes it under NEQ, NOT_IN and NOT_CONTAINS_TOKEN and leaves it out under
        # EQ, IN, CONTAINS_TOKEN, BETWEEN, LT, LTE, GT and GTE, measured against api.hubapi.com on
        # 2026-10-05 and 2026-10-06.
        return op in ("NEQ", "NOT_IN", "NOT_CONTAINS_TOKEN")
    target = f.get("value")
    cands = _values_of(prop)

    # Real compares a value with no regard to case, except on an enumeration property, which it
    # compares exactly: "When filtering for an enumeration property, search is case-sensitive for
    # all filter operators" (the search guide). Measured against api.hubapi.com: `firstname`,
    # `name` and `domain` matched in any case on 2026-10-09 and 2026-10-16, and on 2026-10-16
    # `lifecyclestage EQ LEAD`, `dealstage EQ APPOINTMENTSCHEDULED` and `pipeline EQ DEFAULT`
    # answered nothing where the lower-case values matched. The four below are the enumerations
    # (`/crm/v3/properties`, 2026-10-16) among the properties the bundled records carry. A string
    # property is compared through :func:`_hubspot_fold`.
    exact = f.get("propertyName") in {"lifecyclestage", "dealstage", "pipeline", "industry"}
    fold = str if exact else _hubspot_fold
    if op in ("EQ", "NEQ"):
        hit = any(fold(c) == fold(str(target)) for c in cands)
        return hit if op == "EQ" else not hit
    if op in ("IN", "NOT_IN"):
        wanted = {fold(str(v)) for v in (f.get("values") or [])}
        hit = any(fold(c) in wanted for c in cands)
        return hit if op == "IN" else not hit
    if op in ("CONTAINS_TOKEN", "NOT_CONTAINS_TOKEN"):
        pats = _token_patterns(str(target or ""))
        hit = bool(pats) and any(all(match(c.lower()) for match in pats) for c in cands)
        return hit if op == "CONTAINS_TOKEN" else not hit
    if op == "BETWEEN":
        # Numeric when all three parse as numbers, else lexicographic — the same fallback LT/GT
        # use. Without it an ISO-8601 range returns nothing while `GT` on the same property works,
        # which bites Backlot's own `hs_timestamp` values.
        hi_raw = f.get("highValue")
        lo_n, hi_n = _num(target), _num(hi_raw)
        for c in cands:
            c_n = _num(c)
            if None not in (lo_n, hi_n, c_n):
                if lo_n <= c_n <= hi_n:
                    return True
            elif str(target) <= c <= str(hi_raw):
                return True
        return False
    if op in ("LT", "LTE", "GT", "GTE"):
        # numeric when both sides parse as numbers, else a string comparison — HubSpot property
        # types are not declared to Backlot, so the values decide.
        t_num = _num(target)
        for c in cands:
            c_num = _num(c)
            a, b = (c_num, t_num) if c_num is not None and t_num is not None else (c, str(target))
            if (
                (op == "LT" and a < b)
                or (op == "LTE" and a <= b)
                or (op == "GT" and a > b)
                or (op == "GTE" and a >= b)
            ):
                return True
        return False
    return False


def _sort_field(spec) -> tuple[str, bool] | None:
    """The property one element of a search's `sorts` names and whether it sorts descending, or
    None when it names none. HubSpot's contacts search read a string as the property's name,
    descending after a leading `-`, and answered it as the object naming the same property and
    direction (2026-11-10). It sorted an object whose `direction` is not a string ascending: `5`,
    null, `0`, `1`, `true`, `1.5`, `[]` and `{}` (2026-11-15)."""
    if isinstance(spec, str):
        return spec.removeprefix("-"), spec.startswith("-")
    if isinstance(spec, dict) and isinstance(spec.get("propertyName"), str):
        descending = str(spec.get("direction", "ASCENDING")).upper() == "DESCENDING"
        return spec["propertyName"], descending
    return None


def _sorted(rows, field: tuple[str, bool] | None):
    """Order the full match set by one :func:`_sort_field`. HubSpot's contacts search ordered text
    by its lower-case form (2026-11-10), and a contact without the property as the lowest value,
    first ascending and last descending (2026-11-12). Numeric when every present value parses as a
    number, since Backlot is not told property types."""
    if field is None:
        return rows
    name, descending = field
    # Decorate once: the properties JSON is parsed per row here, and re-parsing it inside the sort
    # key would double that over the whole match set (15k+ rows at the scale measured).
    decorated = [(_props(r).get(name), r) for r in rows]
    vals = [v for v, _ in decorated]
    numeric = any(v is not None for v in vals) and all(
        _num(v) is not None for v in vals if v is not None
    )

    def key(pair):
        v = pair[0]
        if v is None:
            return (0, 0.0 if numeric else "")
        return (1, _num(v) if numeric else str(v).lower())

    decorated.sort(key=key, reverse=descending)
    return [r for _, r in decorated]


def _ascii_scalar(v) -> str | None:
    """A value usable in a substring pre-filter: stored `properties` JSON is written with
    `json.dumps` defaults, so non-ASCII lands escaped as \\uXXXX and a raw needle would not be
    found — which for a *necessary* condition would wrongly drop real matches."""
    if not isinstance(v, str) or not v or not v.isascii():
        return None
    return v if '"' not in v and "\\" not in v else None


def _join_balanced(frags: list[str], op: str) -> str:
    """`frags` joined by `op`, paired level by level so the tree stays balanced.

    A flat chain is one left-deep expression tree to SQLite, which refuses it past a depth of
    1000 (`Expression tree is too large`), and real serves a search group of 993 filters
    (measured 2026-11-15) and an `IN` that names one value more often than such a chain holds
    (`_refuse_too_many_in_values`). Paired, the depth grows with the logarithm of the count
    instead. AND and OR associate, three-valued logic included, so the pairing cannot change
    which rows the condition holds for.
    """
    while len(frags) > 1:
        frags = [
            f"({frags[i]} {op} {frags[i + 1]})" if i + 1 < len(frags) else frags[i]
            for i in range(0, len(frags), 2)
        ]
    return frags[0]


def _sql_prefilter(body: dict):
    """A SQL condition every match must satisfy, or None.

    Only a single filter group qualifies: within one group the filters are AND-ed, so each one is
    individually necessary. Across groups they are OR-ed and no single filter has to hold. Python
    stays the authority on what actually matches — this only shrinks what Python has to look at.
    """
    groups = body.get("filterGroups") or []
    if len(groups) != 1 or (body.get("query") or "").strip():
        return None
    frags, params = [], []
    for f in groups[0].get("filters") or []:
        if not isinstance(f, dict) or not f.get("propertyName"):
            return None
        name, op = f["propertyName"], _operator(f)
        if not name.isascii() or not name.replace("_", "").isalnum():
            return None  # keep the JSON path a literal we can trust
        path = f"$.{name}"
        if op == "HAS_PROPERTY":
            frags.append("json_extract(properties, ?) IS NOT NULL")
            params.append(path)
        elif op in ("EQ", "IN", "CONTAINS_TOKEN"):
            # A substring of the properties text, whether the value is a scalar or a list. An
            # ascii needle also keeps a row whose JSON holds a `\u` escape: accent folding matches
            # that stored value, and the escape does not contain the needle. `_match_one` decides
            # those rows. A row with neither the needle nor an escape cannot match.
            needles = [f.get("value")] if op != "IN" else list(f.get("values") or [])
            if op == "CONTAINS_TOKEN":
                needles = list(_tokens(str(f.get("value") or "")))
            vals = [_ascii_scalar(v) for v in needles]
            if not vals or any(v is None for v in vals):
                return None
            needle = (
                "(instr(lower(properties), lower(?)) > 0 OR instr(properties, char(92) || 'u') > 0)"
            )
            if op == "IN":
                frags.append("(" + _join_balanced([needle] * len(vals), "OR") + ")")
            else:
                frags += [needle] * len(vals)
            params += vals
        # every other operator (NEQ/NOT_*/comparisons/BETWEEN) has no safe necessary condition here
    return (_join_balanced(frags, "AND"), params) if frags else None


# The properties a contact or company `query` is read against. HubSpot search, 2026-11-28 and
# 2026-12-08: the record id, `lifecyclestage` and, on contacts, `city` and `jobtitle` matched no
# record.
_SEARCHED = {
    "contacts": ("firstname", "lastname", "email"),
    "companies": ("name", "domain"),
}
# The characters real cuts a query into chunks at. HubSpot contacts search, 2026-12-08, with one
# character between a first name and a last name: the contact was found for a tab, a line feed, a
# carriage return, U+0020, U+00A0, U+2000 to U+200A, U+202F, U+205F and U+3000. No record was found
# for the other characters of U+0001 to U+0020 and U+007F to U+00A0, nor for U+00AD, U+1680,
# U+180E, U+200B to U+200D, U+2028, U+2029, U+2060 and U+FEFF.
_QUERY_SPACE = re.compile(r"[\t\n\r \xa0\u2000-\u200a\u202f\u205f\u3000]+")
# A query of a single character of this class listed all five contacts, as did U+00A0 and U+3000
# together. A single character of the other code points above listed none.
_QUERY_BLANK = re.compile(r"[\t-\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*")


def _search_words(text: str) -> list[str]:
    """The words real's search reads in ``text``, folded by :func:`_hubspot_fold`. On HubSpot
    contacts search, 2026-12-08, appending U+0439, U+03B1, U+3042, U+6F22, U+0661, U+02B0, U+00AA,
    U+2160 or U+2170 to a first name left no contact, and appending U+00B2, U+00BD, U+2460,
    U+2665, U+20AC, ``_`` or ``-`` left the contact the bare name found. So a word is a run of
    characters of categories L, Nd and Nl. A mark joins the word before it: ``b``, U+0302 and
    ``ob`` matched no contact where ``bob`` did, and ``a`` with U+0301 after it matched as U+00E1
    does. U+0301 at the start of a query matched as the query without it did."""
    runs, run = [], ""
    for ch in text:
        kind = unicodedata.category(ch)
        if kind[0] == "L" or kind in ("Nd", "Nl") or (kind[0] == "M" and run):
            run += ch
        else:
            runs.append(run)
            run = ""
    runs.append(run)
    return [word for word in map(_hubspot_fold, runs) if word]


def _query_hits(props: dict, fields: tuple[str, ...], query: str) -> bool:
    """Whether a record's ``fields`` answer a free-text ``query``. HubSpot contacts and companies
    search, 2026-12-08: a record matched when each chunk of the query, the text between spaces, had
    its words in one property, in either order and apart, and the last word of the last chunk began
    a word. A chunk with its words in two properties, or with a word before the last that only
    began a word, matched no record. A chunk with no word, such as ``.``, added no condition, and a
    query of such chunks matched no record. A query of the blank characters of ``_QUERY_BLANK``
    matched every contact, and the empty query and spaces every company."""
    if _QUERY_BLANK.fullmatch(query):
        return True
    chunks = [words for chunk in _QUERY_SPACE.split(query) if (words := _search_words(chunk))]
    held = [set(_search_words(str(props.get(field) or ""))) for field in fields]
    for i, words in enumerate(chunks):
        whole, prefix = (words[:-1], words[-1]) if i == len(chunks) - 1 else (words, None)
        if not any(
            set(whole) <= have and (prefix is None or any(w.startswith(prefix) for w in have))
            for have in held
        ):
            return False
    return bool(chunks)


def _matches(row, body: dict) -> bool:
    """``filterGroups`` are OR-ed; the ``filters`` inside one group are AND-ed. A free-text
    ``query`` additionally has to hit the record's text."""
    query = body.get("query") or ""
    fields = _SEARCHED.get(_canonical(row["object_type"]))
    if fields is None:
        q = query.strip().lower()
        if q and q not in f"{row['title']} {row['content']}".lower():
            return False
    elif not _query_hits(_props(row), fields, query):
        return False
    groups = body.get("filterGroups") or []
    if not groups:
        return True
    props = _props(row)
    return any(
        all(_match_one(props.get(f.get("propertyName")), f) for f in (g.get("filters") or []))
        for g in groups
    )


def _bearer_credential(request: Request) -> str | None:
    """The key from `Authorization: Bearer <key>`: the scheme in that case, one space, and a key
    with no whitespace in it. Space or tab around the whole value is not part of it.

    `auth.bearer_token` reads the scheme in any case and any run of whitespace after it, and takes
    GitHub's `token <t>` as well. HubSpot does not: measured against api.hubapi.com on 2026-09-30
    with a valid key, `bearer <key>`, `Bearer  <key>` (two spaces), `Bearer <key> x`,
    `Basic Zm9vOmJhcg==` and the bare key were each answered with the INVALID_AUTHENTICATION 401
    where `Bearer <key>` is served. On 2026-10-09 `BEARER <key>`, a tab after the scheme and
    `token <key>` were the 401 too, and a space or tab before or after `Bearer <key>` was served.
    """
    scheme, _, key = (request.headers.get("authorization") or "").strip(" \t").partition(" ")
    if scheme == "Bearer" and key and not any(c.isspace() for c in key):
        return key
    return None


def _caller(request: Request) -> Caller | None:
    return auth.acl(request).resolve(_bearer_credential(request))


#: The HubSpot baseline's ``missing`` operations (``backlot.published``): what HubSpot publishes
#: that no route here serves, its CRM writes and the v4 association `batch/read` among them.
_PUBLISHED_NOT_SERVED = published.not_served("hubspot")


#: The scopes real's 403 lists for a write on each object type, in its order. Measured against
#: api.hubapi.com on 2026-10-18 with a service key: `PATCH` and `DELETE` on
#: `/crm/v3/objects/{type}/1` answered each list the same on every request, for `contact`,
#: `CONTACTS` and `0-1` as for `contacts`. That key passes the scope check on `tickets`, `notes`,
#: `tasks`, `calls`, `emails`, `meetings`, `line_items` and `products`, and no other standard type
#: was sent, so no other type's list is measured.
_WRITE_SCOPES = {
    "contacts": [
        "crm.schemas.contacts.write",
        "crm.objects.contacts.write",
        "crm.objects.contacts.sensitive.write.v2",
        "crm.objects.contacts.highly_sensitive.write.v2",
    ],
    "companies": [
        "crm.objects.companies.write",
        "crm.schemas.companies.write",
        "crm.objects.companies.highly_sensitive.write.v2",
        "crm.objects.companies.sensitive.write.v2",
    ],
    "deals": [
        "crm.objects.deals.write",
        "crm.schemas.deals.write",
        "crm.objects.deals.sensitive.write.v2",
        "crm.objects.deals.highly_sensitive.write.v2",
    ],
    "quotes": ["crm.schemas.quotes.write", "crm.objects.quotes.write", "cpq.quotes.write"],
    "orders": [
        "crm.schemas.orders.write",
        "crm.objects.orders.write",
        "crm.pipelines.orders.write",
    ],
}

_RECORD_PATH = re.compile(r"/crm/v3/objects/([^/]+)/([^/]+)")
# The keyed writes real answers ahead of their operation, each with the object types it names.
_V3_CREATE_OR_BATCH_WRITE = re.compile(
    r"/crm/v3/objects/([^/]+)(?:/batch/(?:archive|create|update|upsert))?"
)
_MERGE_PATH = re.compile(r"/crm/v3/objects/([^/]+)/merge")
_RECORD_ASSOCIATION_PATH = re.compile(
    r"/crm/v4/objects/([^/]+)/[^/]+/associations/(?:default/)?([^/]+)/[^/]+"
)
_ASSOCIATION_BATCH_WRITE = re.compile(
    r"/crm/v4/associations/([^/]+)/([^/]+)/batch/"
    r"(?:archive|associate/default|create|labels/archive)"
)
_HIGH_USAGE_REPORT = re.compile(r"/crm/v4/associations/usage/high-usage-report/([^/]+)")

#: The order real's 403 lists two types' scopes in on a v4 association write, whichever side of the
#: path each is on: all 25 ordered pairs of these on `batch/create` answered so on 2026-10-25.
_PAIR_ORDER = ("contacts", "companies", "deals", "orders", "quotes")

# A Java `int`, as `Integer.parseInt` reads one: a sign, then decimal digits. `parseInt` takes the
# digits of other scripts too, as `\d` and `int` do here; `١` (U+0661) is the one sent to real.
_JAVA_INT = re.compile(r"[+-]?\d+")


def _missing_scopes(scopes: list[str]) -> JSONResponse:
    """Real's 403 for a write the key has no scope for."""
    return JSONResponse(
        status_code=403,
        content={
            "status": "error",
            "message": "This app hasn't been granted all required scopes to make this call. "
            "Read more about required scopes here: https://developers.hubspot.com/scopes.",
            "errors": [
                {
                    "message": "One or more of the following scopes are required.",
                    "context": {"requiredGranularScopes": scopes},
                }
            ],
            "links": {"scopes": "https://developers.hubspot.com/scopes"},
            "category": "MISSING_SCOPES",
        },
    )


def _bare_error(status: int, content: dict) -> JSONResponse:
    """One of real's errors with no `category`: `status`, then ``content``, `message` first."""
    return JSONResponse(status_code=status, content={"status": "error", **content})


def _java_int(value: str) -> int | None:
    """``value`` as `Integer.parseInt` reads it, or None where that throws. That parse reads one
    UTF-16 unit at a time, so a digit past U+FFFF is two units and no digit to it, and reads any
    number of leading zeros, where `int` refuses a string of more than 4,300 digits. Real answered
    U+1D7CF and `1` 5,000 times with the parse 400, and `0` 4,400 times then `7` as `7`, on
    2026-10-26."""
    if not _JAVA_INT.fullmatch(value) or max(map(ord, value)) > 0xFFFF:
        return None
    number = 0
    for digit in value.lstrip("+-"):
        number = number * 10 + int(digit)
        if number > 2**31:
            return None
    number = -number if value[0] == "-" else number
    return number if number < 2**31 else None


def is_an_unserved_operation(method: str, path: str) -> bool:
    """Whether ``method`` on the `/hubspot` ``path`` is in :data:`_PUBLISHED_NOT_SERVED`, the path
    read as ``backlot.routers.github.is_an_unserved_operation`` reads one."""
    return published.includes(_PUBLISHED_NOT_SERVED, method, path.removeprefix("/hubspot"))


async def refuse_an_unserved_operation(request: Request) -> Response | None:
    """The INVALID_AUTHENTICATION 401 for an operation of :data:`_PUBLISHED_NOT_SERVED` sent with no
    key or one that does not resolve, as a served route refuses it before running. With a key that
    resolves, a write is refused as real refuses it for this key, which may write none of
    :data:`_WRITE_SCOPES`' types, and goes on to the router otherwise: its 404 or 405 stands for an
    operation Backlot cannot run. Measured against api.hubapi.com on 2026-10-18, 2026-10-25 and
    2026-10-26 with a service key, real checks in this order: the 415 (`text/plain`, or a body with
    no `Content-Type`), the credential, the object types in the path (:func:`_unknown_type`, on
    either side of a v4 pair), the body, and then the scopes. The body is a 400 where it is empty,
    `null`, doesn't parse (`{`) or doesn't fit the operation (`{}` on `merge`, which names
    `primaryObjectId` and `objectIdToMerge` as required, or an object where `PUT` on a record's
    association takes a list), and the answer below where none is sent and the `Content-Type` is
    absent or blank (empty, spaces or a tab); `PUT` on `…/associations/default/…` reads no body
    but for the 415. The 415 and those 400s belong with request bodies, so a request sent with a
    body or a `Content-Type` that isn't blank goes on to the scopes here, as `{` does.

    - `PATCH` and `DELETE` on a record, and `POST` on `merge`: the 403 naming the type's scopes.
      The record is not looked up first: `1` names no contact and was the 403.
    - `POST` creating a record or on `batch/archive`, `batch/create`, `batch/update` or
      `batch/upsert`: the same 403, and the 400 `The request body may not be null` for a request
      with no body and no `Content-Type`, whatever the type: `tickets`, which the key may write,
      was that 400 too.
    - `DELETE` and `PUT` on a record's association, `default` or not: the 403 naming the first
      type's scopes, whatever the second type is.
    - `POST` on a v4 association batch write other than `batch/read`, which is a read the key is
      allowed: the 403 naming both types' scopes, one after the other in :data:`_PAIR_ORDER`, or a
      type's once when both are the same type; a 500 for a request with no body and no
      `Content-Type`, `contacts/tickets` and `tickets/contacts` included. A pair with a type
      outside :data:`_WRITE_SCOPES` and a body goes on to the operation: real answered
      `contacts/tickets` with an empty `inputs` with a 201.
    - `high-usage-report`: the 400 real answers an id that names no user, which every id is here
      since Backlot serves no HubSpot user, ahead of the body. It names the id as `Integer.parseInt`
      reads it (:func:`_java_int`; `+1`, `01` and `١` are `1`), and is
      `Unable to parse value for path parameter: userId` where that parse throws. Real doesn't say
      which parse it uses; that one matches its answers to the 18 ids sent on 2026-10-25.

    Measured against api.hubapi.com on 2026-09-28 with no `Authorization` header and with
    `Bearer nope`: `POST /crm/v3/objects/contacts`, `PATCH` and `DELETE`
    `/crm/v3/objects/contacts/abc123` and `POST /crm/v3/objects/contacts/batch/create` each answered
    the 401 a served route answers, where `GET /crm/v3/nonexistent-xyz`, which HubSpot does not
    publish, was a 404 with no key, so only the baseline's operations are refused. On 2026-10-19
    every other operation the baseline lists answered the same 401 both ways, the v4 association
    writes and `batch/read` among them, and so did `PATCH` on `zzz/1` and `DELETE` on `2-999/1`,
    whose types real can't resolve.

    Ahead of the credential, an operation of :data:`_PUBLISHED_NOT_SERVED` sent with an `Accept`
    that does not :func:`_admits_json` is the 406 :func:`_error_page` writes, the key sent or not,
    with `nosniff` under `/crm/v4/associations/`. Measured against api.hubapi.com on 2026-10-28 and
    2026-11-04.
    """
    if not is_an_unserved_operation(request.method, request.scope["path"]):
        return None
    path = request.scope["path"].removeprefix("/hubspot")
    if not _admits_json(request.headers.get("accept") or "*/*"):
        sniff = path.startswith("/crm/v4/associations/")
        headers = {"X-Content-Type-Options": "nosniff"} if sniff else {}
        return _error_page(request, 406, "Not Acceptable", headers)
    if _caller(request) is None:
        return _unauthenticated()
    report = _HIGH_USAGE_REPORT.fullmatch(path)
    if report:
        user_id = _java_int(report[1])
        if user_id is None:
            message = "Unable to parse value for path parameter: userId"
        else:
            message = f"This is not a valid userId ({user_id}) for your portal "
        return _bare_error(400, {"message": message})
    # Each write: the types its path names, how many of them its 403 names, and its answer to a
    # request with no body and no `Content-Type`.
    if request.method in ("PATCH", "DELETE") and (match := _RECORD_PATH.fullmatch(path)):
        types, scoped, no_body = [match[1]], 1, None
    elif request.method == "POST" and (match := _MERGE_PATH.fullmatch(path)):
        types, scoped, no_body = [match[1]], 1, None
    elif request.method == "POST" and (match := _V3_CREATE_OR_BATCH_WRITE.fullmatch(path)):
        null = {"message": "validation error", "errors": ["The request body may not be null"]}
        types, scoped, no_body = [match[1]], 1, (400, null)
    elif match := _RECORD_ASSOCIATION_PATH.fullmatch(path):
        types, scoped, no_body = [match[1], match[2]], 1, None
    elif request.method == "POST" and (match := _ASSOCIATION_BATCH_WRITE.fullmatch(path)):
        types, scoped, no_body = [match[1], match[2]], 2, (500, {"message": "internal error"})
    else:
        return None
    for object_type in types:
        if _resolve_type(request, object_type) is None:
            return _unknown_type(object_type)
    if (
        no_body
        and not request.headers.get("content-type", "").strip(" \t")
        and not await request.body()
    ):
        return _bare_error(*no_body)
    canonical = {_canonical(object_type) for object_type in types[:scoped]}
    if not canonical <= _WRITE_SCOPES.keys():
        return None
    return _missing_scopes([s for t in _PAIR_ORDER if t in canonical for s in _WRITE_SCOPES[t]])


#: The body of real's 401 for `OPTIONS`, which is not the INVALID_AUTHENTICATION one a route
#: answers.
_OPTIONS_REFUSAL = {
    "status": "error",
    "message": "Any of the listed authentication credentials are missing",
    "engagement": {
        "service-to-service": "service-to-service not engaged. Metadata for service-to-service "
        "request not found.",
        "internal-cookie": "internal-cookie not engaged. You can get a new internal auth cookie "
        "for host 'api.hubapi.com' by visiting following link from your current browser window: "
        "https://tools.hubteam.com/login/host/api.hubapi.com .",
        "app-cookie": "app-cookie not engaged. App cookie is not present on the request.",
    },
}

# The paths a route here serves, and `merge`, each with the methods real takes on it in the order
# its 405's `Allow` lists them (api.hubapi.com, 2026-10-19, 2026-10-22 and 2026-10-26).
_ALLOWED_METHODS = (
    (re.compile(r"/crm/v3/objects/[^/]+/(?:search|batch/read|merge)"), "POST,OPTIONS"),
    (re.compile(r"/crm/v3/objects/[^/]+/[^/]+"), "DELETE,GET,OPTIONS,PATCH"),
    (re.compile(r"/crm/v3/objects/[^/]+"), "POST,GET,OPTIONS"),
    (re.compile(r"/crm/v4/objects/[^/]+/[^/]+/associations/[^/]+"), "GET,OPTIONS"),
)


def _admits_json(accept: str) -> bool:
    """Whether an `Accept` names `application/json`, `application/*` or `*/*`, in any case and
    whatever its `q`: `Application/JSON`, `APPLICATION/*`, `application/json;q=0` and `*/*;q=0` were
    served on 2026-10-22, and `application/hal+json` was the 406."""
    ranges = {entry.partition(";")[0].strip().lower() for entry in accept.split(",")}
    return bool(ranges & {"application/json", "application/*", "*/*"})


def answer_ahead_of_the_routes(request: Request) -> Response | None:
    """Real's answer to a method or an `Accept` that no route here takes on a path one serves or on
    `merge`, or None to go on to the routes. Measured against api.hubapi.com on 2026-09-30,
    2026-10-19 and 2026-10-22 with a service key.

    `OPTIONS` is :data:`_OPTIONS_REFUSAL` at 401, the key sent or not: on the listing, a record,
    `search`, the listing of a type real cannot infer and the v4 associations path, and as a CORS
    preflight, with no `Allow` and no CORS headers. A `GET`, `POST`, `PUT`, `PATCH` or `DELETE` the
    path's `Allow` (:data:`_ALLOWED_METHODS`) does not list is the 405 :func:`_error_page` writes,
    with no key as with one and ahead of the type: `GET`, `PUT`, `PATCH` and `DELETE` on `search`
    and `batch/read`, `PUT`, `PATCH` and `DELETE` on the listing, `PUT` and `POST` on a record and
    `PUT` on the v4 associations path were each that 405, and on 2026-10-26 so were `GET`, `PUT`,
    `PATCH` and `DELETE` on `merge`, with `search`'s `Allow` rather than a record's. Every answer
    on `search` carries `nosniff`, its `OPTIONS` and its 200 among them. Then an `Accept` that does
    not :func:`_admits_json` is the 406 it writes, ahead of the credential, on each of those paths,
    `POST` on `merge` among them (2026-10-26). Any other path goes on to the router: real's
    `OPTIONS` on `/crm/v3/nonexistent-xyz` is not this 401, and its `GET` with `Accept: text/html`
    is the 404 that path gets, not the 406. A `HEAD` arrives here as its `GET`
    (``backlot.main.answer_head_as_the_get_without_its_body``).
    """
    path = request.scope["path"]
    answered = _answered_ahead(request.method, path, request.headers.get("accept"))
    if answered is None:
        return None
    status, allowed = answered
    sniff = (
        {"X-Content-Type-Options": "nosniff"}
        if path.endswith("/search") or _NOSNIFF_READS.fullmatch(path.removeprefix("/hubspot"))
        else {}
    )
    if status == 401:
        return JSONResponse(
            status_code=401, content=_OPTIONS_REFUSAL, headers={**_AUTH_FAILURE, **sniff}
        )
    if status == 405:
        return _error_page(request, 405, "Method Not Allowed", {"Allow": allowed, **sniff})
    return _error_page(request, 406, "Not Acceptable", sniff)


def answers_ahead_of_the_routes(method: str, path: str, accept: str | None) -> bool:
    """Whether :func:`answer_ahead_of_the_routes` answers a request with this method, path and
    `Accept` rather than going on to the routes."""
    return _answered_ahead(method, path, accept) is not None


def _answered_ahead(method: str, path: str, accept: str | None) -> tuple[int, str] | None:
    """The status :func:`answer_ahead_of_the_routes` answers with and the path's `Allow`, or None
    to go on to the routes."""
    path = path.removeprefix("/hubspot")
    # On api.hubapi.com, 2026-12-21, DELETE /crm/v3/owners gave a bare 405 with nosniff
    # for no Accept, */* and application/json. Other methods were not measured.
    if path == "/crm/v3/owners" and method == "DELETE":
        return 405, "GET,OPTIONS"
    allowed = next((methods for route, methods in _ALLOWED_METHODS if route.fullmatch(path)), None)
    if allowed is None:
        # The account, the owners and a list's memberships go to the 406 alone (`_NOSNIFF_READS`).
        # A type's properties answer the same 406 from `_asked_properties`.
        if (
            method == "GET"
            and _NOSNIFF_READS.fullmatch(path)
            and not path.startswith("/crm/v3/properties/")
            and not _admits_json(accept or "*/*")
        ):
            return 406, ""
        return None
    if method == "OPTIONS":
        return 401, allowed
    if method in ("GET", "POST", "PUT", "PATCH", "DELETE") and method not in allowed.split(","):
        return 405, allowed
    if not _admits_json(accept or "*/*"):
        return 406, allowed
    return None


# --------------------------------------------------------------------------- routes


@router.get(
    "/crm/v3/objects/{object_type}",
    response_model=HubspotPage,
    openapi_extra={"parameters": _P_LIST},
)
async def list_objects(object_type: str, request: Request):
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    spellings = _resolve_type(request, object_type)
    if spellings is None:
        return _unknown_type(object_type)
    qp = request.query_params
    limit = _query_limit(request, 10)
    if isinstance(limit, JSONResponse):
        return limit
    if (err := _validate_associations(request)) is not None:
        return err
    limit = _listing_limit(request, limit)
    if isinstance(limit, JSONResponse):
        return limit
    archived = _flag(_first_query(qp, "archived"))
    if archived:
        # The archived view pages by its own token, checked before the type is refused: real
        # answered a record id on `meetings` with the token's 400 (2026-12-15).
        after = _first_query(qp, "after")
        after_doc = None if after is None else _archived_token_id(after)
        if after is not None and after_doc is None:
            return _invalid_paging_token(after)
    else:
        after_doc, err = _resolve_cursor(request, qp.get("after"))
        if err is not None:
            return err
    type_label = _NO_ARCHIVED_PAGING.get(_canonical(object_type))
    if archived and type_label is not None:
        return _error(
            400,
            f"Paging through deleted objects is not yet supported for object type {type_label}",
        )
    visible = auth.visible_ids(request, caller)
    rows = store.list_hubspot_objects(
        auth.conn(request),
        spellings,
        after_id=after_doc,
        visible_ids=visible,
        limit=limit + 1,
        archived=archived,
    )
    asked = _asked_associations(request)
    return _page(
        rows,
        limit,
        _keep(qp.get("properties")),
        (lambda row: _association_member(request, row, asked, visible)) if asked else None,
        _archived_token if archived else None,
    )


def _contact_by_email(conn, spellings, value: str, visible):
    """The first contact the caller may read, in id order, whose address matches ``value`` as
    api.hubapi.com matched an address sent as the record's id on 2026-12-16. ``value``
    loses the characters :data:`_JAVA_TRIMMED` holds at both ends, so a tab, a line feed, U+001F
    and spaces around the address went, while a U+00A0 or a U+2003 before it matched nothing. The
    two are then compared by :func:`_java_case_key`, under which the address with `ſ` for an `s`,
    `ı` or U+0130 for an `i`, or in upper case matched."""
    key = _java_case_key(value.strip(_JAVA_TRIMMED))
    after = None
    while batch := store.list_hubspot_objects(
        conn,
        spellings,
        after_id=after,
        visible_ids=visible,
        limit=2000,
        prefilter=("length(json_extract(properties, '$.email')) = ?", [len(key)]),
    ):
        after = batch[-1]["id"]
        for row in batch:
            email = _props(row).get("email")
            if isinstance(email, str) and _java_case_key(email) == key:
                return row
    return None


@router.get(
    "/crm/v3/objects/{object_type}/{record_id}",
    response_model=HubspotObject,
    openapi_extra={"parameters": _P_READ},
)
async def get_object(object_type: str, record_id: str, request: Request):
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    record_id = record_id_from_path(request, record_id)
    # The type is resolved ahead of the record: on api.hubapi.com, `/crm/v3/objects/nosuch/{id}`
    # answered `Unable to infer object type from: nosuch` for a contact's id (2026-09-30) and for a
    # non-numeric and a negative one (2026-10-12).
    if _resolve_type(request, object_type) is None:
        return _unknown_type(object_type)
    if (err := _validate_associations(request)) is not None:
        return err
    visible = auth.visible_ids(request, caller)
    prop = _first_query(request.query_params, "idProperty")
    if prop is not None:
        # Real refused `archived=true` beside each `idProperty` it was sent with (`email`,
        # `domain`, `bogus`, an empty one) on contacts, companies and deals, whether the value
        # named a record or not (2026-12-15, 2026-12-16).
        if _flag(_first_query(request.query_params, "archived")):
            return _error(
                400,
                "Cannot fetch deleted objects by unique property. "
                "More than one deleted object may have the same unique property",
            )
        if _canonical(object_type) != "contacts" or prop not in ("email", "hs_additional_emails"):
            return _missing_record(request)
        row = _contact_by_email(auth.conn(request), _aliases(object_type), record_id, visible)
    else:
        record_id = _record_id(record_id)
        if isinstance(record_id, JSONResponse):
            return record_id
        row = store.hubspot_by_id(auth.conn(request), record_id, visible)
    if (
        row is None
        or row["object_type"] not in _aliases(object_type)
        or _hidden_archived(row, request)
    ):
        return _missing_record(request)
    out = _record(row, _keep(request.query_params.get("properties")))
    if prop is not None:
        out["properties"]["email"] = _served_property(_props(row)["email"])
    asked = _asked_associations(request)
    if asked:
        member = _association_member(request, row, asked, visible)
        if member is not None:
            out["associations"] = member
    return out


@router.post(
    "/crm/v3/objects/{object_type}/search", response_model=HubspotPage, openapi_extra=_B_SEARCH
)
async def search_objects(object_type: str, request: Request):
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    spellings = _resolve_type(request, object_type)
    if spellings is None:
        return _unknown_type(object_type)
    body = await json_body(request)
    raw = await request.body()
    before, refused = _non_standard_number(raw)
    pairs = _in_order(raw)
    at, unreadable = _refuse_a_search_shape(raw, pairs, before)
    # Before the range of `after`: real refuses the operator ahead of an `after` of "10000"
    # (measured 2026-10-06), and a `filterGroups` or `query` it cannot read ahead of one
    # (2026-11-09). The operator is named when it starts ahead of the value the shape
    # refusal names, that value when it starts ahead of the non-standard token. A filter of more
    # than 100 distinct values is named when it closes ahead of that value or token, and an
    # operator when it starts ahead of that filter's closing brace (2026-11-17).
    stop = before if at is None else at
    counted, too_many = _refuse_too_many_in_values(raw, pairs, stop)
    refused = (
        _refuse_an_operator(raw, pairs, stop if counted is None else counted)
        or too_many
        or unreadable
        or refused
    )
    if refused is not None:
        return refused
    body = _scalars_as_text(raw, body)
    limit, offset = _search_int(body, "limit", 10), _search_int(body, "after", 0)
    # After the whole body is read: real named the `query` of `{"limit": 201, "query": ["x"]}` and
    # the `filterGroups` of `{"limit": 201, "filterGroups": "x"}` (2026-11-13).
    refusals = []
    if not 0 <= limit <= _SEARCH_PAGE_MAX:
        message = f"limit must be in range [0..{_SEARCH_PAGE_MAX}] (actual value: {limit})"
        refusals.append({"message": message, "context": {"limit": [str(limit)]}})
    if offset > _SEARCH_RESULTS_MAX:
        message = (
            f"This endpoint is limited to {_SEARCH_RESULTS_MAX} total results for any given query. "
            "Try adding filters or updating your query to return fewer results."
        )
        refusals.append({"message": message, "context": {"after": [str(offset)]}})
    visible = auth.visible_ids(request, caller)
    conn = auth.conn(request)
    # Real counts each property and direction once, however often and in whichever form `sorts`
    # names it, and refuses more than one ahead of an `after` of "10000" (contacts search,
    # 2026-11-12).
    sorts = body.get("sorts")
    fields = dict.fromkeys(_sort_field(s) for s in (sorts if isinstance(sorts, list) else []))
    fields.pop(None, None)
    if len(fields) > 1:
        refusals.append({"message": f"too many sorts (count: {len(fields)}, max allowed: 1)"})
    # An `IN` whose `values` is empty, with no column (2026-10-03). A `NOT_IN` with one, and this
    # beside a refused `limit`, `after` or `sorts`, are not measured.
    filters = [f for g in body.get("filterGroups") or [] for f in g.get("filters") or []]
    if any(_operator(f) in ("IN", "NOT_IN") and f.get("values") == [] for f in filters):
        refusals.append({"message": "filters are invalid"})
    # Two or three of these came as one 400 listing them in this order: `limit` and `sorts` on
    # 2026-11-12, and `after` with either and with both on 2027-01-01.
    if refusals:
        content, category = refusals[0], "VALIDATION_ERROR"
        if len(refusals) > 1:
            content = {"message": "Error validating request.", "errors": refusals}
        elif offset > _SEARCH_RESULTS_MAX:
            category = "API_LIMIT"
        return JSONResponse(
            status_code=400, content={"status": "error", **content, "category": category}
        )
    # Over five contacts on 2027-01-01, real served `after` 9800 with `limit` 200, 9900 with 100,
    # 9999 with 1 and 10000 with 0, and gave this 400 to 9801 with 200, 9901 with 100, 9990 with 30,
    # 9999 and 10000 with no `limit`, and -1. 10001 got the one above with a `limit` of 0 too.
    if offset < 0 or offset + limit > _SEARCH_RESULTS_MAX:
        return _bare_error(400, {"message": "There was a problem with the request."})

    # Filters may name ANY property, so they are evaluated over the JSON column rather than compiled
    # to SQL; the object-type and ACL predicates stay in SQL. The whole object type is matched on
    # every request, NOT just the rows past the cursor: `total` is a property of the query, so it
    # must not shrink as the caller pages. `sorts` then orders the full match set, which is the only
    # place a stable order can be established.
    # Read only the columns the scan will actually use. `title`/`content` are needed solely to match
    # a free-text `query`, and `content` is the widest column there is (a note's whole body), so
    # pulling it for every row of a 69k-row object type dwarfs the filtering itself.
    # `id` rides along as the row's identity.
    cols = "id, object_type, properties, archived, created_ts, updated_ts, owner_display" + (
        ", title, content" if (body.get("query") or "").strip() else ""
    )
    pre = _sql_prefilter(body)
    hits: list = []
    cursor = None
    while True:
        batch = store.list_hubspot_objects(
            conn,
            spellings,
            after_id=cursor,
            visible_ids=visible,
            limit=2000,
            columns=cols,
            prefilter=pre,
        )
        if not batch:
            break
        cursor = batch[-1]["id"]
        hits += [r for r in batch if _matches(r, body)]
    total = len(hits)
    if fields:
        hits = _sorted(hits, next(iter(fields), None))
    elif not sorts:
        # No sort asked for — real answered `{}`, `{"sorts": []}` and `{"sorts": null}` oldest
        # `createdate` first on contacts, companies, tasks and meetings (api.hubapi.com,
        # 2026-11-13). `created_ts` serves `createdAt` with its milliseconds. Rows sharing that
        # time keep ascending id: no two records of the portal measured share a `createdate`,
        # so real's order for a tie is unknown.
        hits.sort(key=lambda r: r["created_ts"])

    keep = _keep(body.get("properties"))
    end = offset + limit
    out: dict = {"results": [_record(r, keep) for r in hits[offset:end]]}
    # The offset the next page starts at, with no `link` (2026-09-30): a `limit` of 0 answered "0",
    # and "2" beside an `after` of "2" (2026-11-13).
    if end < total:
        out["paging"] = {"next": {"after": str(end)}}
    out["total"] = total
    return out


@router.post(
    "/crm/v3/objects/{object_type}/batch/read", response_model=HubspotPage, openapi_extra=_B_BATCH
)
async def batch_read(object_type: str, request: Request):
    """A missing id's error names the type as real named it for each standard type it answered on
    2026-12-05 (api.hubapi.com): its singular in upper case, `LINE_ITEM` and `POSTAL_MAIL` among
    them, and `MEETING_EVENT` for meetings, the same under each singular, upper-case and
    objectTypeId spelling asked. The types real answered with a 403 for want of a scope
    (appointments, courses, listings and payments among them) take their singular by inference, and
    a custom type its corpus spelling in upper case: the same token was refused the portal's
    schemas."""
    started = time.time()
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    spellings = _resolve_type(request, object_type)
    if spellings is None:
        return _unknown_type(object_type)
    body = await json_body(request)
    before, refused = _non_standard_number(await request.body())
    refused = _refuse_a_batch_read_shape(await request.body(), body, before) or refused
    if refused is not None:
        return refused
    inputs = body.get("inputs") or []
    raw = await request.body()
    ids = dict.fromkeys(_batch_read_id(raw, i, item) for i, item in enumerate(inputs))
    if body.get("propertiesWithHistory") and len(ids) > _HISTORY_MAX:
        return _error(400, _HISTORY_BATCH_TOO_MANY)
    if len(ids) > _HUBSPOT_BATCH_MAX:
        return _error(400, _HUBSPOT_BATCH_TOO_MANY)
    conn, visible = auth.conn(request), auth.visible_ids(request, caller)
    keep = _keep(body.get("properties"))
    prop = body.get("idProperty")
    results, missing, served = [], [], set()
    for rid in ids:
        # Measured against api.hubapi.com on contacts' batch/read, 2026-10-11 and 2026-10-31:
        # `email` finds a contact by its address in either letter case, `hs_additional_emails`
        # finds it by its primary email, and `hs_object_id` reads the record id. The property
        # name is case-sensitive. `firstname`, `lastname`, `company`, an unknown or empty
        # property and a number do not fall back to a record id. Custom unique property
        # lookups and an actual secondary address are not modeled.
        if prop is None or prop == "hs_object_id":
            row = store.hubspot_by_id(conn, rid, visible)
        elif _canonical(object_type) == "contacts" and prop in ("email", "hs_additional_emails"):
            row = _contact_by_email(conn, spellings, rid, visible)
        else:
            row = None
        if (
            row is None
            or row["object_type"] not in _aliases(object_type)
            or _hidden_archived(row, request)
        ):
            missing.append(rid)
            continue
        # Measured against api.hubapi.com on 2026-12-26: a contact asked for under two
        # spellings of its email is one result and the other spelling a missing id.
        # Real's choice did not follow input order; here the first spelling serves the contact.
        if row["id"] in served:
            missing.append(rid)
            continue
        served.add(row["id"])
        results.append(_record(row, keep))
    # The keys in real's order, `startedAt` and `completedAt` in UTC with milliseconds and the first
    # not after the second, as in every 200 and 207 batch/read answer api.hubapi.com gave on
    # 2026-12-05.
    out: dict = {
        "completedAt": _crm_time(max(started, time.time())),
        "status": "COMPLETE",
        "startedAt": _crm_time(started),
        "results": results,
    }
    if missing:
        canonical = _canonical(object_type)
        name = (
            _PLURAL.get(canonical, canonical.removesuffix("s")) if canonical else object_type
        ).upper()
        if canonical == "meetings":
            name = "MEETING_EVENT"
        # Real's missing-id order varied between runs; retain first input occurrence here.
        out["errors"] = [
            {
                "status": "error",
                "category": "OBJECT_NOT_FOUND",
                "message": f"Could not get some {name} objects, they may be deleted or not exist. "
                "Check that ids are valid.",
                "context": {"ids": missing},
            }
        ]
        out["numErrors"] = 1
    if missing:
        return _UppercaseEscapedJSONResponse(status_code=207, content=out)
    return JSONResponse(status_code=200, content=out)


@router.get(
    "/crm/v4/objects/{object_type}/{record_id}/associations/{to_object_type}",
    response_model=HubspotPage,
    openapi_extra={"parameters": _P_ASSOC},
)
async def list_associations(
    object_type: str, record_id: str, to_object_type: str, request: Request
):
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    record_id = record_id_from_path(request, record_id)
    # In the order real answers them (api.hubapi.com, 2026-09-30 for the types and the empty page,
    # 2026-10-12 and 2026-10-14 for the rest): a type real cannot infer is its 400 on either side of
    # the path, the source's when both are; a record id it won't look up is the 404 `_record_id`
    # describes; then the `after` cursor; then a record that does not exist, or is of another type,
    # is an empty page, not the record route's HTML 404. The target is read under any of its
    # spellings (`company` and `0-2` answer as `companies`).
    for name in (object_type, to_object_type):
        if _resolve_type(request, name) is None:
            return _unknown_type(name)
    record_id = _record_id(record_id)
    if isinstance(record_id, JSONResponse):
        return record_id
    conn, visible = auth.conn(request), auth.visible_ids(request, caller)
    limit = _assoc_limit(request)
    if isinstance(limit, JSONResponse):
        return limit
    after_to, err = _resolve_cursor(request, request.query_params.get("after"))
    if err is not None:
        return err
    # One ACL-scoped query, not a resolve followed by a get_document refetch of the same row --
    # see get_object's comment for why the collapse is safe.
    row = store.hubspot_by_id(conn, record_id, visible)
    if row is None or row["object_type"] not in _aliases(object_type):
        return {"results": []}
    # limit+1 for the same reason listings do it: the extra row is the only evidence of a further
    # page, and without paging here every association past the first page would be unreachable.
    rows = store.hubspot_associations(
        conn,
        row["id"],
        _aliases(to_object_type),
        after_to_id=after_to,
        visible_ids=visible,
        limit=limit + 1,
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    out: dict = {
        "results": [
            {
                # The target's own served id, stored on the association row itself —
                # there is no join and no re-hash, because the link names the target by the id
                # the API reports it under. `int`, because real v4 sends this one as a NUMBER
                # while the v3 `id` beside it is a string, and the official python client models
                # it as an int — a typed SDK rejects the string the TEXT column holds.
                "toObjectId": int(r["to_id"]),
                "associationTypes": [
                    {
                        "category": r["assoc_category"],
                        "typeId": r["assoc_type_id"],
                        "label": r["label"],
                    }
                ],
            }
            for r in rows
        ]
    }
    # Real answered `limit=0` with `paging.next.after` "0" and a `link` to it, and `after=0` with
    # the first page (2026-11-13); `_resolve_cursor` refuses an `after` that names no record, so an
    # empty page here has no `paging`.
    if has_more and out["results"]:
        after = out["results"][-1]["toObjectId"]
        out["paging"] = {"next": {"after": after, "link": f"?after={after}"}}
    return out


# --------------------------------------------------------------------------- account, owners,
# properties and lists
#
# Shapes, parameters and page sizes below follow HubSpot's published documents for Account Info v3,
# CRM Owners v3, Properties v3 and Lists v3 as read on 2026-12-13. The account details, owners and
# properties reads were measured against api.hubapi.com on 2026-12-14, with a private app's key on a
# portal with one owner.

_DIGITS = re.compile(r"[0-9]+")


class HubspotAccount(_HLoose):
    portalId: int
    accountType: str
    timeZone: str
    companyCurrency: str
    additionalCurrencies: list[str]
    utcOffset: str
    utcOffsetMilliseconds: int
    uiDomain: str
    dataHostingLocation: str


# One portal serves every key. A corpus states no time zone, currency or hosting region, so the
# portal is a standard one in North America on UTC and USD.
_PORTAL_ID = 10_000_000 + synth.hnum("hubspot-portal") % 90_000_000


@router.get("/account-info/v3/details", response_model=HubspotAccount)
async def account_details(request: Request):
    if _caller(request) is None:
        return _unauthenticated()
    return {
        "portalId": _PORTAL_ID,
        "accountType": "STANDARD",
        "timeZone": "UTC",
        "companyCurrency": "USD",
        "additionalCurrencies": [],
        "utcOffset": "+00:00",
        "utcOffsetMilliseconds": 0,
        "uiDomain": "app.hubspot.com",
        "dataHostingLocation": "na1",
    }


_OWNERS_PAGE_MAX = 500
_P_OWNERS = [qp("limit", "integer"), qp("after"), qp("email"), qp("archived", "boolean")]


def _user_id(email: str) -> int:
    return 1_000_000 + synth.hnum("hubspot-user:" + email) % 99_000_000


def _id_order(oid: str) -> tuple:
    """An id of digits ordered as a number without `int`, which refuses one of 4301 digits."""
    return len(oid.lstrip("0")), oid.lstrip("0"), oid


def _smallest_id(stated: str | None) -> str | None:
    """The smallest of the comma-separated ids :func:`store.hubspot_owner_rows` gives."""
    return min(stated.split(","), key=_id_order) if stated else None


def _owners(conn) -> list[dict]:
    """Every owner, in id order. An owner is an author of CRM records, and its id is the smallest
    `hubspot_owner_id` made of digits that those records state, so a record and its owner name each
    other. An author whose records state none gets one derived from the address, moved past any id
    already taken. `firstName` is the stated name up to its first space and `lastName` the rest."""
    rows = store.hubspot_owner_rows(conn)
    stated = {r["author_email"]: _smallest_id(r["stated_ids"]) for r in rows}
    taken = {oid for oid in stated.values() if oid}
    used: set[str] = set()
    owners = []
    for r in rows:
        oid = stated[r["author_email"]]
        if oid not in taken or oid in used:
            n = synth.hnum("hubspot-owner:" + r["author_email"]) % 900_000_000
            while str(100_000_000 + n) in taken:
                n = (n + 1) % 900_000_000
            oid = str(100_000_000 + n)
            taken.add(oid)
        used.add(oid)
        first, _, last = (r["owner_display"] or "").partition(" ")
        user_id = _user_id(r["author_email"])
        owners.append(
            {
                "id": oid,
                "email": r["author_email"],
                "type": "PERSON",
                "firstName": first,
                "lastName": last,
                "userId": user_id,
                "userIdIncludingInactive": user_id,
                "createdAt": _crm_time(r["created_ts"]),
                "updatedAt": _crm_time(r["updated_ts"]),
                "archived": False,
            }
        )
    return sorted(owners, key=lambda o: _id_order(o["id"]))


_SQLITE_INT_MAX = 2**63 - 1


def _numeric_cursor(request: Request, name: str) -> int | None | JSONResponse:
    """The first ``name`` in the query as a record id, None when absent, or a 400 for one that is
    not digits or is past the largest integer SQLite compares a record id with."""
    raw = _first_query(request.query_params, name)
    if raw is None or raw == "":
        return None
    digits = raw.lstrip("0") or "0"
    if not _DIGITS.fullmatch(raw) or len(digits) > 19 or int(digits) > _SQLITE_INT_MAX:
        return _error(400, f"Invalid '{name}' cursor: {raw}")
    return int(digits)


def _ranged_limit(request: Request, default: int, most: int) -> int | JSONResponse:
    """`limit` as :func:`_query_limit` reads it, or a 400 for one below 1 or past ``most``, with
    the messages the owners read answered `0`, `-1` and `501` with (api.hubapi.com, 2026-12-14)."""
    limit = _query_limit(request, default)
    if isinstance(limit, JSONResponse):
        return limit
    if limit < 1:
        return _limit_out_of_range("Limit must be positive.", limit)
    if limit > most:
        return _limit_out_of_range(f"Maximum limit is {most}", limit)
    return limit


def _invalid_paging_token(raw: str) -> JSONResponse:
    """Real's 400 for an owners or archived-listing `after` it did not issue: `abc`, `1` and an
    empty value each got it from api.hubapi.com on 2026-12-14 (owners) and 2026-12-15 (archived
    contacts), naming the value as Java's `Optional` prints it."""
    return _EscapedJSONResponse(
        status_code=400,
        content={
            "status": "error",
            "message": "Invalid paging token provided.",
            "context": {"after": [f"Optional[{raw}]"]},
            "category": "VALIDATION_ERROR",
        },
    )


@router.get("/crm/v3/owners", response_model=HubspotPage, openapi_extra={"parameters": _P_OWNERS})
async def list_owners(request: Request):
    """The portal's owners, paged by id. `email` keeps the owner with that address, in any case,
    and an empty one none, and `archived=true` lists none, since no owner is archived. `after` is
    a paging token: one this read would not put in `paging.next.after` is refused."""
    if _caller(request) is None:
        return _unauthenticated()
    limit = _ranged_limit(request, 100, _OWNERS_PAGE_MAX)
    if isinstance(limit, JSONResponse):
        return limit
    owners = _owners(auth.conn(request))
    email = request.query_params.get("email")
    if email is not None:
        owners = [o for o in owners if o["email"].lower() == email.lower()]
    after = _first_query(request.query_params, "after")
    if after is not None:
        issued = [o["id"] for o in owners[:-1]]
        if after not in issued:
            return _invalid_paging_token(after)
        owners = owners[issued.index(after) + 1 :]
    if _flag(_first_query(request.query_params, "archived")):
        return {"results": []}
    out: dict = {"results": owners[:limit]}
    if len(owners) > limit:
        last = owners[limit - 1]["id"]
        out["paging"] = {"next": {"after": last, "link": f"?after={last}"}}
    return out


@router.get("/crm/v3/owners/{ownerId}/", include_in_schema=False)
@router.get(
    "/crm/v3/owners/{ownerId}",
    openapi_extra={"parameters": [qp("idProperty"), qp("archived", "boolean")]},
)
async def get_owner(ownerId: str, request: Request):
    """HubSpot reads an owner by id or userId, parsing the path before the query enum
    (measured 2026-12-15). Owners are portal-wide, as on the list route. The enum is matched the
    way Java's `equalsIgnoreCase` matches (:func:`_java_case_key`): `ıd`, `İD` and `uſerId` were
    read as `id` and `userId`, and ` id` and `user_id` named in the 400 (2026-12-16). The path's
    number is compared with each owner's, so an id a corpus states with leading zeros is read by
    its number, as real reads the path."""
    if _caller(request) is None:
        return _unauthenticated()
    number = _java_int(ownerId)
    prop = _first_query(request.query_params, "idProperty") or "id"
    key = {"id": "id", "userid": "userId"}.get(_java_case_key(prop))
    if number is None:
        message = "Unable to parse value for path parameter: ownerId"
    elif key is None:
        message = f"Invalid enum constant '{prop}' for class IdProperty"
    else:
        if not _flag(_first_query(request.query_params, "archived")):
            for owner in _owners(auth.conn(request)):
                if _java_int(str(owner[key])) == number:
                    return owner
        return _missing_record(request, owner=True)
    return _EscapedJSONResponse(status_code=400, content={"status": "error", "message": message})


_P_PROPERTIES = [qp("archived", "boolean"), qp("dataSensitivity"), qp("properties")]
_DATA_SENSITIVITIES = ("highly_sensitive", "non_sensitive", "sensitive")
_DATA_SENSITIVITY_BY_KEY = {_java_case_key(name): name for name in _DATA_SENSITIVITIES}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9:.]+(?:Z|[+-][0-9]{2}:?[0-9]{2})?)?")


def _property_type(values: list) -> tuple[str, str]:
    """The `type` and `fieldType` a property's stored values read as: `bool` where each is a
    boolean, `number` where each is a number, `enumeration` shown as checkboxes where any is a
    list, `date` where each is an ISO 8601 date, `datetime` where each is a date or a date and
    time, and `string` otherwise."""
    if not values:
        return "string", "text"
    if all(isinstance(v, bool) for v in values):
        return "bool", "booleancheckbox"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return "number", "number"
    if any(isinstance(v, list) for v in values):
        return "enumeration", "checkbox"
    if all(isinstance(v, str) and _DATE.fullmatch(v) for v in values):
        return "date", "date"
    if all(isinstance(v, str) and _DATETIME.fullmatch(v) for v in values):
        return "datetime", "date"
    return "string", "text"


def _property_not_found(name: str) -> JSONResponse:
    """Real's 404 for a property name the type does not have, written as sent: the name in the
    message and in `context`, `OBJECT_NOT_FOUND` as the category and `Properties.PROPERTY_NOT_FOUND`
    as the sub-category (api.hubapi.com, 2026-12-15). :func:`correlate` adds the `correlationId`."""
    return _EscapedJSONResponse(
        status_code=404,
        content={
            "status": "error",
            "message": f"No property named '{name}' exists.",
            "context": {"name": [name]},
            "category": "OBJECT_NOT_FOUND",
            "subCategory": "Properties.PROPERTY_NOT_FOUND",
        },
        headers=_NOT_FOUND,
    )


def _asked_properties(request: Request, object_type: str) -> list[dict] | Response:
    """The definitions :func:`list_properties` and :func:`get_property` serve from, by name, or the
    answer that refuses the read. `archived` and `dataSensitivity` are each read from their first
    value, and either can leave none. A `dataSensitivity` of :data:`_WHITE_SPACE` alone is read as
    none sent, and any other is read untrimmed and matched as Java's `equalsIgnoreCase` matches
    (:func:`_java_case_key`): on both reads, `%20` and `%C2%A0` were served as `non_sensitive`,
    `%E2%80%8B` and `%20non_sensitive` were the 400 that names the value, and `ſensitive`,
    `sensıtıve` and `SENSİTİVE` were read as `sensitive` and `non_ſenſitive` as `non_sensitive`
    (api.hubapi.com, the list on 2026-12-16 and one property on 2026-12-17; the four spellings on
    2026-12-17, both reads). An `Accept` that does not :func:`_admits_json` is the 406
    :func:`_error_page` writes, ahead of the credential (api.hubapi.com, 2026-12-16, both reads)."""
    if not _admits_json(request.headers.get("accept") or "*/*"):
        return _error_page(request, 406, "Not Acceptable", {})
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    spellings = _resolve_type(request, object_type)
    if spellings is None:
        return _unknown_type(object_type)
    qp = request.query_params
    raw_sensitivity = _first_query(qp, "dataSensitivity")
    if raw_sensitivity is None or not raw_sensitivity.strip(_WHITE_SPACE):
        sensitivity = "non_sensitive"
    else:
        sensitivity = _DATA_SENSITIVITY_BY_KEY.get(_java_case_key(raw_sensitivity))
    if sensitivity is None:
        return _EscapedJSONResponse(
            status_code=400,
            content={
                "status": "error",
                "message": (f"Invalid enum constant '{raw_sensitivity}' for class DataSensitivity"),
            },
        )
    if _flag(_first_query(qp, "archived")) or sensitivity != "non_sensitive":
        return []
    return _type_property_definitions(request, caller, spellings, object_type)


def _type_property_definitions(
    request: Request, caller: Caller, spellings: list[str], object_type: str
) -> list[dict]:
    """Every property definition the caller's records of the type hold, by name, each built the way
    :func:`_property_definition` reads one. The list and the single-property read both come through
    here, so the two cannot disagree about a definition."""
    seen: dict[str, dict] = {}
    rows = store.hubspot_property_rows(
        auth.conn(request), spellings, auth.visible_ids(request, caller)
    )
    for row in rows:
        updated = row["created_ts"] if row["updated_ts"] is None else row["updated_ts"]
        for name, value in _props(row).items():
            entry = seen.setdefault(
                name,
                {
                    "values": [],
                    "created": row["created_ts"],
                    "creator": row["author_email"],
                    "updated": updated,
                    "updater": row["author_email"],
                },
            )
            if value is not None:
                entry["values"].append(value)
            if row["created_ts"] < entry["created"]:
                entry["created"], entry["creator"] = row["created_ts"], row["author_email"]
            if updated > entry["updated"]:
                entry["updated"], entry["updater"] = updated, row["author_email"]
    canonical = _canonical(object_type) or object_type
    group = f"{_PLURAL.get(canonical, canonical)}information"
    return [_property_definition(name, group, seen[name]) for name in sorted(seen)]


def _named_members(request: Request, definition: dict) -> dict:
    """The members of ``definition`` that `properties` names, or all of them where it names none.
    Each value is split at its commas and each name trimmed (`_TRIM`), and a name with nothing left
    names none: on both reads, `name%20` and `%1Fname` kept `name`, `%20` and `,` kept every
    member, and `name%C2%A0` kept none (api.hubapi.com, the list on 2026-12-16 and one property on
    2026-12-17)."""
    sent = request.query_params.getlist("properties")
    members = {m for value in sent for part in value.split(",") if (m := part.strip(_TRIM))}
    return {k: v for k, v in definition.items() if k in members} if members else definition


def _property_definition(name: str, group: str, seen: dict) -> dict:
    """One property definition, read off the values the caller's records hold for it, in the
    members and order real served a custom contact property in (api.hubapi.com, 2026-12-14). The
    corpus does not say which properties HubSpot defines, so each reads as a custom property
    labelled by its name, created by the author of the earliest record holding it and updated by
    the author of the latest. An enumeration's options are the strings, numbers and booleans those
    records hold, in sorted order."""
    kind, field = _property_type(seen["values"])
    options: set[str] = set()
    if kind == "enumeration":
        for value in seen["values"]:
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, (str, int, float)):
                    options.add(_served_property(item))
    return {
        "updatedAt": _crm_time(seen["updated"]),
        "createdAt": _crm_time(seen["created"]),
        "name": name,
        "label": name,
        "type": kind,
        "fieldType": field,
        "description": "",
        "groupName": group,
        "options": [
            {"label": value, "value": value, "displayOrder": i, "hidden": False}
            for i, value in enumerate(sorted(options))
        ],
        "createdUserId": str(_user_id(seen["creator"])),
        "updatedUserId": str(_user_id(seen["updater"])),
        "displayOrder": -1,
        "calculated": False,
        "externalOptions": False,
        "archived": False,
        "hasUniqueValue": False,
        "hidden": False,
        "modificationMetadata": {
            "archivable": True,
            "readOnlyDefinition": False,
            "readOnlyValue": False,
        },
        "formField": True,
        "dataSensitivity": "non_sensitive",
    }


@router.get(
    "/crm/v3/properties/{object_type}",
    response_model=HubspotPage,
    openapi_extra={"parameters": _P_PROPERTIES},
)
async def list_properties(object_type: str, request: Request):
    """Every property the caller's records of the type hold, by name. `archived=true` and a
    `dataSensitivity` of `sensitive` or `highly_sensitive` list none, since no property here is
    archived or sensitive. Measured against api.hubapi.com on 2026-12-14: `properties`,
    comma-separated or repeated, names the members each definition keeps, so a name no definition
    has leaves each `{}` and an empty one keeps them whole; `dataSensitivity` is read in any case,
    and a value outside its enum is a 400 with no `category`."""
    definitions = _asked_properties(request, object_type)
    if isinstance(definitions, Response):
        return definitions
    return {"results": [_named_members(request, d) for d in definitions]}


@router.get(
    "/crm/v3/properties/{object_type}/{property_name}",
    openapi_extra={"parameters": _P_PROPERTIES},
)
async def get_property(object_type: str, property_name: str, request: Request):
    """The definition the list holds under that name, matched in any letter case, and where a type
    holds two names that differ only in case, the one spelt as sent. A name the list does not hold
    for the same `archived` and `dataSensitivity` is the 404 that names it.

    Measured against api.hubapi.com on 2026-12-15: each of 40 contact properties was the entry
    `GET /crm/v3/properties/contacts` listed under that name, member order included. `groups` is
    another read, of the type's property groups, which no route here serves, so it keeps the 404 an
    unserved path gets. In any other case it is a property's name: `GROUPS` and `Groups` were each
    the 404 that names them (2026-12-16)."""
    definitions = _asked_properties(request, object_type)
    if isinstance(definitions, Response):
        return definitions
    if property_name == "groups":
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    named = [d for d in definitions if d["name"].lower() == property_name.lower()]
    if not named:
        return _property_not_found(property_name)
    served = next((d for d in named if d["name"] == property_name), named[0])
    return _named_members(request, served)


_LISTS_COUNT_MAX = 500
_MEMBERS_PAGE_MAX = 250
_B_LIST_SEARCH = {
    "requestBody": {
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "processingTypes": {"type": "array", "items": {"type": "string"}},
                        "listIds": {"type": "array", "items": {"type": "string"}},
                        "objectTypeId": {"type": "string"},
                        "additionalProperties": {"type": "array", "items": {"type": "string"}},
                        "count": {"type": "integer"},
                        "offset": {"type": "integer"},
                    },
                }
            }
        }
    }
}
_P_MEMBERS = [qp("limit", "integer"), qp("after"), qp("before")]


class HubspotListSearch(_HLoose):
    hasMore: bool
    lists: list[dict]
    offset: int
    total: int


def _object_type_id(canonical: str) -> str:
    """The objectTypeId of a standard type, or a custom type's own name, which has none here."""
    return next((tid for tid, name in _TYPE_IDS.items() if name == canonical), canonical)


def _merged_lists(rows) -> dict[tuple[str, str], dict]:
    """:func:`store.hubspot_lists` rows keyed by each type's canonical name and the list's name, so
    a list the corpus filed under two spellings of one type is one list."""
    merged: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = (_canonical(r["object_type"]) or r["object_type"], r["list_name"])
        entry = merged.setdefault(key, {"size": 0, "first": r["first_ts"], "last": r["last_ts"]})
        entry["size"] += r["size"]
        entry["first"] = min(entry["first"], r["first_ts"])
        entry["last"] = max(entry["last"], r["last_ts"])
    return merged


def _visible_lists(request: Request, caller: Caller) -> list[dict]:
    """The lists the caller can see a member of, in listId order. A listId is derived from the
    list's type and name, and assigned over every list in the portal, so a caller who sees fewer
    lists sees the same ids."""
    conn = auth.conn(request)
    ids: dict[tuple[str, str], str] = {}
    taken: set[int] = set()
    for key in sorted(_merged_lists(store.hubspot_lists(conn))):
        n = synth.hnum(f"hubspot-list:{key[0]}:{key[1]}") % 999_999 + 1
        while n in taken:
            n = n % 999_999 + 1
        taken.add(n)
        ids[key] = str(n)
    visible = _merged_lists(store.hubspot_lists(conn, auth.visible_ids(request, caller)))
    out = [
        {"listId": ids[key], "type": key[0], "name": key[1], **entry}
        for key, entry in visible.items()
    ]
    return sorted(out, key=lambda entry: int(entry["listId"]))


def _list_result(entry: dict) -> dict:
    """One list as the search answers it: a MANUAL list, its size and its latest member's
    addition among the default `additionalProperties`. HubSpot leaves out one that is empty, and
    a corpus list has no folder, reference or removal to report."""
    return {
        "additionalProperties": {
            "hs_last_record_added_at": str(round(entry["last"] * 1000)),
            "hs_list_size": str(entry["size"]),
        },
        "createdAt": _crm_time(entry["first"]),
        "listId": entry["listId"],
        "listVersion": 1,
        "name": entry["name"],
        "objectTypeId": _object_type_id(entry["type"]),
        "processingStatus": "COMPLETE",
        "processingType": "MANUAL",
        "updatedAt": _crm_time(entry["last"]),
    }


def _string_list(value) -> list[str] | None:
    """A body member that must be a list of strings, or None where it is absent or is not."""
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    return None


@router.post("/crm/v3/lists/search", response_model=HubspotListSearch, openapi_extra=_B_LIST_SEARCH)
async def search_lists(request: Request):
    """The lists whose name holds `query` in any case, narrowed to the `processingTypes`, `listIds`
    and `objectTypeId` given, `count` of them (20 unless asked) from `offset` on. The `offset`
    answered is where the next page starts. `sort` is not read."""
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    body = await json_body(request)
    count, offset = body.get("count", 20), body.get("offset", 0)
    for name, value in (("count", count), ("offset", offset)):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return _error(400, f"Invalid input: {name} must be a whole number of 0 or more")
    if count > _LISTS_COUNT_MAX:
        return _error(400, f"Invalid input: count must be at most {_LISTS_COUNT_MAX}")
    lists = _visible_lists(request, caller)
    query = body.get("query")
    if isinstance(query, str) and query:
        lists = [entry for entry in lists if query.lower() in entry["name"].lower()]
    if _string_list(body.get("processingTypes")):
        lists = [entry for entry in lists if "MANUAL" in body["processingTypes"]]
    if _string_list(body.get("listIds")):
        lists = [entry for entry in lists if entry["listId"] in body["listIds"]]
    if isinstance(body.get("objectTypeId"), str):
        lists = [e for e in lists if _object_type_id(e["type"]) == body["objectTypeId"]]
    page = lists[offset : offset + count]
    return {
        "hasMore": offset + len(page) < len(lists),
        "lists": [_list_result(entry) for entry in page],
        "offset": offset + len(page),
        "total": len(lists),
    }


@router.get(
    "/crm/v3/lists/{list_id}/memberships",
    response_model=HubspotPage,
    openapi_extra={"parameters": _P_MEMBERS},
)
async def list_memberships(list_id: str, request: Request):
    """A list's members the caller can read, by record id: ascending past `after`, or descending
    below `before` when only that is given, `limit` of them (100 unless asked, at most 250). Each
    is the record's id and the time it was created, which stands for when it joined the list.
    `total` counts every member the caller can read."""
    caller = _caller(request)
    if caller is None:
        return _unauthenticated()
    limit = _ranged_limit(request, 100, _MEMBERS_PAGE_MAX)
    if isinstance(limit, JSONResponse):
        return limit
    after = _numeric_cursor(request, "after")
    if isinstance(after, JSONResponse):
        return after
    before = _numeric_cursor(request, "before")
    if isinstance(before, JSONResponse):
        return before
    entry = next((e for e in _visible_lists(request, caller) if e["listId"] == list_id), None)
    if entry is None:
        return _error(404, f"List {list_id} does not exist.", "OBJECT_NOT_FOUND")
    rows = store.hubspot_list_members(
        auth.conn(request),
        _aliases(entry["type"]),
        entry["name"],
        after=after,
        before=before,
        visible_ids=auth.visible_ids(request, caller),
        limit=limit + 1,
    )
    results = [
        {"recordId": r["record_id"], "membershipTimestamp": _crm_time(r["created_ts"])}
        for r in rows[:limit]
    ]
    out: dict = {"results": results}
    paging: dict = {}
    descending = after is None and before is not None
    if results:
        first, last = results[0]["recordId"], results[-1]["recordId"]
        more = len(rows) > limit
        if descending:
            paging["next"] = {"after": first, "link": f"?after={first}"}
            if more:
                paging["prev"] = {"before": last, "link": f"?before={last}"}
        else:
            if more:
                paging["next"] = {"after": last, "link": f"?after={last}"}
            if after is not None:
                paging["prev"] = {"before": first, "link": f"?before={first}"}
    if paging:
        out["paging"] = paging
    out["total"] = entry["size"]
    return out
