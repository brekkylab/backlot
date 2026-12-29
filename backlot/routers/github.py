"""GitHub REST API (read-only). Client base_url: ``http://<host>/github``.

Each dataset ``github`` document is modelled as an issue in its repo (= container).
Responses are bare JSON arrays with an RFC5988 ``Link`` header for pagination, as the
real API does. Auth: ``Authorization: Bearer <token>`` (or ``token <token>``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
import unicodedata
from calendar import isleap, monthrange
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
from functools import cache
from typing import Annotated, NamedTuple
from urllib.parse import quote, unquote_plus
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, BeforeValidator, ConfigDict
from starlette.routing import Match
from starlette.types import Scope

from backlot import auth, odata, published, store, synth
from backlot.acl import Caller
from backlot.config import get_settings
from backlot.graphql import body as request_body
from backlot.pagination import (
    PageParam,
    clamp_page,
    github_code_search_link_header,
    github_code_search_query_refusal,
    github_cursor_link_header,
    github_cursor_offset,
    github_link_header,
    github_search_depth_refused,
    github_search_last_page,
)

# Real GitHub caps a recursive tree at 100k entries / 7 MB and reports `truncated: true`. Module
# level rather than settings, so a test can lower them: a corpus big enough to hit the real cap is
# not a practical fixture, and a client's truncation-handling path is only reachable if Backlot
# can set the flag at all.
TREE_MAX_ENTRIES = 100_000
TREE_MAX_BYTES = 7 * 1024 * 1024

# Real's two page-size numbers, not the server's `default_page_size` / `max_page_size`: 30 when
# `per_page` is not sent and 100 for any sent size at or above it, on every listing and search
# measured (api.github.com, 2026-09-06: `psf/requests/issues?state=all`, `/tags`, `/pulls?state=all`
# and `/search/issues?q=repo:psf/requests+timeout` each answer 30 unsent and 100 for `per_page=100`,
# `101` and `500` alike). GitHub's OpenAPI description declares the shared `per-page` parameter
# "The number of results per page (max 100)." with `default: 30`; the served spec declares the same
# 30 and the same cap by reading these constants (`PAGE_PARAMETERS` below, written onto the
# document by `backlot/main.py`), so moving one moves both. The settings stay the numbers of the
# vendors whose own are not measured; a client sized to real's page must not get three times it
# here and find out in production. Module level, like the tree caps, so a test can lower them: no
# repository in the bundled corpus spans a page of 30.
PER_PAGE_DEFAULT = 30
PER_PAGE_MAX = 100

# The two shared parameters as real's description declares them, `components/parameters` `per-page`
# and `page` (github/rest-api-description, read 2026-09-09): each one's default and its description,
# verbatim. The description is the only place real states the cap. Its schema is a bare
# `{type: integer}` with no `maximum`, and real serves `per_page=101` at the cap rather than
# refusing it, so a bound in the schema would have a generated client refuse what the server
# accepts; the prose is where the number belongs. FastAPI cannot be told to write a default onto a
# parameter whose runtime default is None, and the one `PageParam` annotation both parameters share
# cannot carry two descriptions (see `backlot.openapi.github_page_parameters`), so `backlot/main.py`
# writes both onto the served document from this mapping. The 100 in the prose is PER_PAGE_MAX and
# the 30 is PER_PAGE_DEFAULT, so the document cannot state one number while the route applies
# another; the `page` default is the 1 that `_clamp` starts a listing at.
_PAGINATION_DOCS = (
    'For more information, see "[Using pagination in the REST API]'
    '(https://docs.github.com/rest/using-the-rest-api/using-pagination-in-the-rest-api)."'
)
PAGE_PARAMETERS: dict[str, tuple[int, str]] = {
    "per_page": (
        PER_PAGE_DEFAULT,
        f"The number of results per page (max {PER_PAGE_MAX}). {_PAGINATION_DOCS}",
    ),
    "page": (1, f"The page number of the results to fetch. {_PAGINATION_DOCS}"),
}


def _require(request: Request) -> Caller:
    """The caller, or real's 401 for the reason it failed.

    Two reasons, two messages, as real has them: "Bad credentials" is for a credential that arrived
    and did not resolve, and a request carrying none gets "Requires authentication" (measured
    against api.github.com: a bad bearer at `/repos/{owner}/{repo}/collaborators`, no header at the same route
    and at `/user`). A client that branches on which — retry versus re-authenticate — reads one
    answer for both otherwise.

    A header real serves as no credential is the second case, not the first: real ignores an
    `Authorization` it does not read as one and serves the request anonymously (measured: a `Basic`
    value that names no token and a scheme-less value both answer 200 on a public repo; which values
    those are is :func:`backlot.auth.github_credential`'s table), so the caller reaches an
    auth-required route with no credential rather than with a rejected one. Backlot serves no
    document anonymously, which is why that lands here as the missing-credential 401 rather than as
    a public read (`/rate_limit`, which serves none, is the exception — see
    :func:`_validate_path_owner`).
    """
    token = auth.github_credential(request)
    if token is None:
        raise HTTPException(status_code=401, detail="Requires authentication")
    caller = auth.acl(request).resolve(token)
    if caller is None:
        raise HTTPException(status_code=401, detail="Bad credentials")
    return caller


async def _validate_bad_credential(request: Request) -> None:
    """401 a credential that arrived and did not resolve — ahead of the version check.

    Real resolves a presented credential before it looks at ``X-GitHub-Api-Version``: a bad bearer
    with an unsupported version pinned is "Bad credentials", not the version's 400 (measured against
    api.github.com 2026-09-15 on ``/repos/{owner}/{repo}`` and ``/rate_limit``). A request
    carrying no credential at all still meets the version check first, measured on ``/user/repos``,
    a served route real refuses an anonymous caller: an unsupported version there is the version's
    400 and a supported one is "Requires authentication" (2026-09-17, three runs of each on
    cache-busted URLs). The routes :func:`_refuse_an_anonymous_caller` names refuse that caller
    ahead of both. So this only fires for a token that arrived and failed to resolve;
    :func:`_validate_path_owner` answers the missing-credential case in its own place, after the
    version check.
    """
    if refused_a_credential(request):
        raise HTTPException(status_code=401, detail="Bad credentials")


#: The routes on which real answers neither the request line's 414 nor the path's
#: (:func:`_refuse_a_long_line_or_path`).
_SERVED_HOWEVER_LONG = frozenset(
    {
        "/github/repos/{owner}/{repo}/pulls/{number}",
        "/github/repos/{owner}/{repo}/contents",
        "/github/repos/{owner}/{repo}/contents/{path:path}",
    }
)

#: Real's page for a request line too long for it (:func:`_refuse_a_long_line_or_path`).
_LONG_LINE_PAGE = (
    b"<html>\r\n<head><title>414 Request-URI Too Large</title></head>\r\n<body>\r\n"
    b"<center><h1>414 Request-URI Too Large</h1></center>\r\n<hr><center>nginx</center>\r\n"
    b"</body>\r\n</html>\r\n"
)


#: An escape of a letter, a digit, `-`, `.`, `_` or `~`, in either case of hex, which real's path
#: 414 counts as the one character (:func:`_refuse_a_long_line_or_path`).
_UNRESERVED_ESCAPE = re.compile(rb"%(?:2[DEde]|3[0-9]|[46][1-9A-Fa-f]|[57][0-9Aa]|5[Ff]|7[Ee])")


def target_past_its_bound(scope: Scope) -> bool:
    """Whether a `/github` request's target is too long for real's front door, which answers it
    with a 414 of its own: 8,174 bytes on `/search/code` and 8,192 on every other path, counted as
    :func:`_refuse_a_long_line_or_path` counts the request line's, from after `/github`."""
    query = scope["query_string"]
    target = scope["raw_path"][len(router.prefix) :] + (b"?" + query if query else b"")
    bound = 8_174 if scope["path"] == f"{router.prefix}/search/code" else 8_192
    return len(target) >= bound


async def _refuse_a_long_line_or_path(request: Request) -> None:
    """414 a request line or a path too long for real, the line with :data:`_LONG_LINE_PAGE` and the
    path with an empty body, on every route but :data:`_SERVED_HOWEVER_LONG`. Both are counted from
    after `/github`, which real never receives, and the line as sent but for a `?` with nothing
    after it, which the scope does not hold.

    Measured against api.github.com on 2026-10-29 with a cache-buster on each request, on each of
    the 34 routes here with the path filled by each of its parameters in turn and with a long query;
    ``tests/test_github.py::_LONG_TARGET_ROWS`` holds the cases. A line of 8,192 bytes before its
    LF, the method, the spaces and the CR among them, was the page, and a path of 4,097 characters
    the empty 414. The escapes were measured on 2026-11-02, each of `%00` to `%FF` in upper and in
    lower hex 100 times in an `issues/{number}` path of 4,096 and 4,097 characters counted each
    way: those :data:`_UNRESERVED_ESCAPE` matches drew the 404 and then the 414 counted as one
    character, each other but `%00` counted as sent, and so did the two escapes of `é`. Real frames
    the path's empty 414 with `Transfer-Encoding: chunked` where a token came and with
    `Content-Length: 0` where none did; it is the second here."""
    if request.scope["route"].path in _SERVED_HOWEVER_LONG:
        return
    # `/rate_limit` with no `Authorization` is answered ahead of this front door's bounds
    # (`backlot.main._github_rate_limit_front`): a `GET` whose target was 8,180 bytes, past the
    # request line's bound below, was the 200 (api.github.com, 2026-11-19).
    if request.url.path == RATE_LIMIT_PATH and "authorization" not in request.headers:
        return
    method = "HEAD" if getattr(request.state, "answering_head", False) else request.method
    query = request.scope["query_string"]
    path = request.scope["raw_path"][len(router.prefix) :]
    target = path + (b"?" + query if query else b"")
    if len(method) + len(target) + len(" HTTP/1.1\r") + 1 >= 8_192:
        exc = HTTPException(status_code=414, headers={"Content-Type": "text/html"})
        exc.github_body = _LONG_LINE_PAGE
        raise exc
    if len(_UNRESERVED_ESCAPE.sub(b"x", path)) >= 4_097:
        exc = HTTPException(status_code=414)
        exc.github_body = b""
        raise exc


def _org(request: Request) -> str:
    """The single org Backlot serves. ``tokens.yaml``'s ``org`` wins over the setting and lands
    on the ACL (see ``backlot.main``), so read it from there when there is one."""
    return getattr(getattr(request.app.state, "acl", None), "org_name", None) or (
        get_settings().org_name
    )


# --- API version negotiation ----------------------------------------------------
#
# `X-GitHub-Api-Version` selects a PAYLOAD, not an encoding, and real GitHub currently supports two
# values. On this surface they differ by three fields: `2026-03-10` dropped `assignee` from issues
# and pulls (superseded by the `assignees` array) and `merge_commit_sha` from pulls.
#
# The behaviour to avoid is accepting the header and ignoring it. A client that pins a version then
# reads fields from a different one with no way to tell it had no effect — which is worse than not
# supporting the header at all, because the failure is silent and the client's own version handling
# looks tested. So: an unsupported value is refused, the selected value is echoed on every response
# (see `backlot.main`), and the builders take it as an argument rather than reading a global.

# Most recent first, which is the order real's own error message lists them in.
API_VERSIONS = ("2026-03-10", "2022-11-28")
# What real serves an UNPINNED request — read off the API, not chosen here.
DEFAULT_API_VERSION = "2022-11-28"
API_VERSION_HEADER = "X-GitHub-Api-Version"
SELECTED_VERSION_HEADER = "X-GitHub-Api-Version-Selected"
# The one route served by a backend that does not read the version header at all.
CODE_SEARCH_PATH = "/github/search/code"
SEARCH_PREFIX = "/github/search/"
# The search endpoints real counts against the `search` resource; `code` is `CODE_SEARCH_PATH`'s.
SEARCH_ENDPOINTS = frozenset({"commits", "issues", "labels", "repositories", "topics", "users"})
REQUEST_ID_HEADER = "x-github-request-id"
# Hex digits in each of the first four fields of real's request id (see `request_id`).
_REQUEST_ID_WIDTHS = ((4, 4), (4, 6), (6, 7), (6, 7))


def _hex_field(seed: bytes, fewest: int, most: int) -> str:
    """An unpadded uppercase hex value between ``fewest`` and ``most`` digits long."""
    digits = fewest + seed[0] % (most - fewest + 1)
    lowest = 16 ** (digits - 1)
    return f"{lowest + int.from_bytes(seed[1:]) % (16**digits - lowest):X}"


def request_id(method: str, path: str, query: str) -> str:
    """The `x-github-request-id` for one request.

    Real sends five uppercase hex fields joined by colons: four digits, four to six, six or seven,
    six or seven, then the second the request arrived (measured on api.github.com 2026-09-22 and
    2026-09-23 over eleven answers from a 200 to the spent-window 403s, and 2026-10-18 over fifteen
    more, code search's 200 and 401 among them, and over sixty-four across eight kinds of answer:
    the second field had four digits on four, two of them `0BF8`, and `Date` was a second past the
    last field on fourteen). Real answered three calls to one URL with three ids; here the first
    four fields are seeded from the request, as ``backlot.routers.s3.request_ids`` seeds S3's, so
    one request asked twice in the same second gets one id twice."""
    raw = hashlib.shake_256(f"github-req:{method} {path}?{query}".encode()).digest(20)
    fields = [
        _hex_field(raw[5 * i : 5 * i + 5], fewest, most)
        for i, (fewest, most) in enumerate(_REQUEST_ID_WIDTHS)
    ]
    return ":".join([*fields, f"{int(time.time()):X}"])


def honours_api_version(request: Request) -> bool:
    """Whether real reads `X-GitHub-Api-Version` on this request.

    Every GitHub route does but code search, whose backend is not the rest of the API's: on
    `/search/code` a pinned `1999-01-01` or `garbage` is a 200 where every other route answers the
    version 400, a pinned `2026-03-10` is a 200 too, and no response from it, 200, 400 or 422,
    carries `X-GitHub-Api-Version-Selected` (measured 2026-09-06; `/search/issues` beside it 400s
    the bad version and echoes the good one). So that route neither refuses a version nor echoes
    one, and `backlot.main`'s echo asks this before adding the header.

    `/rate_limit` reads it only from a request that carries an `Authorization` header: with none, a
    pinned `2026-03-10` is still `resources` AND `rate` with no echo and a pinned `1999-01-01` is a
    200 rather than the version's 400, where a token and a `Basic` value naming no token alike get
    `resources` alone with the echo and the 400. The route is the whole of the exception — that
    same `1999-01-01` with no credential is a 400 on `/repos/psf/requests`, `/users/psf` and
    `/user/repos` (measured against api.github.com 2026-09-21, on cache-busted urls).

    The agent paths read it from nobody: measured against api.github.com on 2026-10-28, a token
    that resolves was answered the same 404 on four `/agents/...` operations,
    `GET /agents/automations/1/tasks`, a repository's automations one by id and its tasks, and an
    agent-merge `GET`, with `1999-01-01` pinned as without it, and none of their answers carried
    `X-GitHub-Api-Version-Selected`. So no `/agents` answer here echoes a version and the version's
    400 does not run on one (see :func:`_an_agent_path` for how much of the path space that is).
    """
    if _an_agent_path(request.scope["path"]):
        return False
    if request.url.path == CODE_SEARCH_PATH:
        return False
    return request.url.path != RATE_LIMIT_PATH or "authorization" in request.headers


# What Go's `unicode.IsSpace` holds, the set `strings.TrimSpace` trims from both ends: the pull and
# contents backend trimmed each member a header value can carry (see `_read_api_version`), and CR,
# LF, VT and FF never reach it.
_GO_SPACE = (
    "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000"
)


def _answered_by_backend(request: Request) -> bool:
    """Whether the pull and contents backend reads this request's version, where the gateway reads
    it on the other routes that read it (see :func:`honours_api_version`).

    Measured against api.github.com on 2026-10-18: contents and the JSON pull backend answer a
    one-member body, newline and empty Selected header, ahead of a missing repository or path and
    of a missing credential, though a bad bearer is still `Bad credentials` first. A pull
    `_github_media` reads as a diff or a patch keeps the gateway's envelope, a diff after
    `application/json` included and one whose body a heavier `*/*` makes the JSON pull (measured
    2026-10-27), and so does a HEAD on the pull whatever `Accept` holds, where a HEAD on contents
    is the backend's (measured 2026-10-19).
    """
    route = getattr(request.scope.get("route"), "path", None)
    return route in {
        "/github/repos/{owner}/{repo}/contents",
        "/github/repos/{owner}/{repo}/contents/{path:path}",
    } or (
        route == "/github/repos/{owner}/{repo}/pulls/{number}"
        and not getattr(request.state, "answering_head", False)
        and not (_github_media(request, "diff") or _github_media(request, "patch"))
    )


def _read_api_version(request: Request) -> str | None:
    """The pinned value as the side reading it on this route reads it (see
    :func:`_answered_by_backend`), or ``None`` with no header.

    Starlette hands a header's bytes back decoded as latin-1, so encoding as latin-1 is the bytes
    that arrived. Measured against api.github.com on 2026-10-25, on `issues/1`, `contents/README.md`
    and `pulls/7619` of `psf/requests` with the bytes sent as they are:

    - The gateway reads them as UTF-8, a truncated sequence as one U+FFFD (`a`, 0xE2 0x82, `b` is
      `"a\\ufffdb"`) and each other byte that is not UTF-8 as one of its own (0xC0 0xAF is
      two), and trims the spaces and tabs around the value: `2022-11-28` with a space, a tab or two
      spaces after it, or a space before it, selects `2022-11-28`, where any character of
      ``_GO_SPACE`` past ASCII after it is the version's 400 naming it.
    - The backend keeps each byte that is not UTF-8 for :func:`_go_quoted` to name, and trims every
      character of ``_GO_SPACE`` from both ends: `2022-11-28` with any one of them after it, or
      U+00A0 before it, selects `2022-11-28`, a value of U+00A0 alone selects the default as an
      empty one does, and U+200B, U+180E and U+FEFF stay to be quoted.
    """
    raw = request.headers.get(API_VERSION_HEADER)
    if raw is None:
        return None
    data = raw.encode("latin-1")
    if _answered_by_backend(request):
        return data.decode("utf-8", "surrogateescape").strip(_GO_SPACE)
    return data.strip(b" \t").decode("utf-8", "replace")


def selected_api_version(request: Request) -> str | None:
    """The version this request selected, or ``None`` if it pinned one that does not exist.

    An empty header selects the default, as no header does: on api.github.com on 2026-10-18,
    `X-GitHub-Api-Version:` with nothing after it was answered as an unpinned request and echoed
    `2022-11-28` on `/repos/{owner}/{repo}`, its `/issues`, `/orgs/{org}`, `/zen` and
    `DELETE /installation/token`, where `1999-01-01` is the version's 400. So does a value the side
    reading it trims to nothing, U+00A0 alone on contents among them (see
    :func:`_read_api_version`).
    """
    pinned = _read_api_version(request)
    if not pinned:
        return DEFAULT_API_VERSION
    return pinned if pinned in API_VERSIONS else None


# Real's Go carries Unicode 15.0 (see `_go_quoted`), but `unicodedata` carries the running
# Python's database — 14.0 on 3.11, 15.1 on 3.13, 16.0 on 3.14, 17.0 on 3.15 — and a code point
# one database prints and the other leaves unassigned is where the two backends disagree. The
# disagreements are exactly the runs below, read off the two versions' UnicodeData.txt: a run
# one database assigns a letter, mark, number, punctuation or symbol and the other does not.
# `_PRINTABLE_FROM_15` is printed by 15.0 and not by 14.0; `_UNPRINTABLE_FROM_15` is keyed by
# the running database's version and lists what it prints that 15.0 does not.
# fmt: off
_PRINTABLE_FROM_15 = (
    (0xCF3, 0xCF3), (0xECE, 0xECE), (0x10EFD, 0x10EFF), (0x1123F, 0x11241), (0x11B00, 0x11B09),
    (0x11F00, 0x11F10), (0x11F12, 0x11F3A), (0x11F3E, 0x11F59), (0x1342F, 0x1342F),
    (0x13440, 0x13455), (0x1B132, 0x1B132), (0x1B155, 0x1B155), (0x1D2C0, 0x1D2D3),
    (0x1DF25, 0x1DF2A), (0x1E030, 0x1E06D), (0x1E08F, 0x1E08F), (0x1E4D0, 0x1E4F9),
    (0x1F6DC, 0x1F6DC), (0x1F774, 0x1F776), (0x1F77B, 0x1F77F), (0x1F7D9, 0x1F7D9),
    (0x1FA75, 0x1FA77), (0x1FA87, 0x1FA88), (0x1FAAD, 0x1FAAF), (0x1FABB, 0x1FABD),
    (0x1FABF, 0x1FABF), (0x1FACE, 0x1FACF), (0x1FADA, 0x1FADB), (0x1FAE8, 0x1FAE8),
    (0x1FAF7, 0x1FAF8), (0x2B739, 0x2B739), (0x31350, 0x323AF)
)
_UNPRINTABLE_FROM_15 = {
    "15.1.0": ((0x2FFC, 0x2FFF), (0x31EF, 0x31EF), (0x2EBF0, 0x2EE5D)),
    "16.0.0": (
        (0x897, 0x897), (0x1B4E, 0x1B4F), (0x1B7F, 0x1B7F), (0x1C89, 0x1C8A), (0x2427, 0x2429),
        (0x2FFC, 0x2FFF), (0x31E4, 0x31E5), (0x31EF, 0x31EF), (0xA7CB, 0xA7CD), (0xA7DA, 0xA7DC),
        (0x105C0, 0x105F3), (0x10D40, 0x10D65), (0x10D69, 0x10D85), (0x10D8E, 0x10D8F),
        (0x10EC2, 0x10EC4), (0x10EFC, 0x10EFC), (0x11380, 0x11389), (0x1138B, 0x1138B),
        (0x1138E, 0x1138E), (0x11390, 0x113B5), (0x113B7, 0x113C0), (0x113C2, 0x113C2),
        (0x113C5, 0x113C5), (0x113C7, 0x113CA), (0x113CC, 0x113D5), (0x113D7, 0x113D8),
        (0x113E1, 0x113E2), (0x116D0, 0x116E3), (0x11BC0, 0x11BE1), (0x11BF0, 0x11BF9),
        (0x11F5A, 0x11F5A), (0x13460, 0x143FA), (0x16100, 0x16139), (0x16D40, 0x16D79),
        (0x18CFF, 0x18CFF), (0x1CC00, 0x1CCF9), (0x1CD00, 0x1CEB3), (0x1E5D0, 0x1E5FA),
        (0x1E5FF, 0x1E5FF), (0x1F8B2, 0x1F8BB), (0x1F8C0, 0x1F8C1), (0x1FA89, 0x1FA89),
        (0x1FA8F, 0x1FA8F), (0x1FABE, 0x1FABE), (0x1FAC6, 0x1FAC6), (0x1FADC, 0x1FADC),
        (0x1FADF, 0x1FADF), (0x1FAE9, 0x1FAE9), (0x1FBCB, 0x1FBEF), (0x2EBF0, 0x2EE5D),
    ),
    "17.0.0": (
        (0x88F, 0x88F), (0x897, 0x897), (0xC5C, 0xC5C), (0xCDC, 0xCDC), (0x1ACF, 0x1ADD),
        (0x1AE0, 0x1AEB), (0x1B4E, 0x1B4F), (0x1B7F, 0x1B7F), (0x1C89, 0x1C8A), (0x20C1, 0x20C1),
        (0x2427, 0x2429), (0x2B96, 0x2B96), (0x2FFC, 0x2FFF), (0x31E4, 0x31E5), (0x31EF, 0x31EF),
        (0xA7CB, 0xA7CF), (0xA7D2, 0xA7D2), (0xA7D4, 0xA7D4), (0xA7DA, 0xA7DC), (0xA7F1, 0xA7F1),
        (0xFBC3, 0xFBD2), (0xFD90, 0xFD91), (0xFDC8, 0xFDCE), (0x105C0, 0x105F3),
        (0x10940, 0x10959), (0x10D40, 0x10D65), (0x10D69, 0x10D85), (0x10D8E, 0x10D8F),
        (0x10EC2, 0x10EC7), (0x10ED0, 0x10ED8), (0x10EFA, 0x10EFC), (0x11380, 0x11389),
        (0x1138B, 0x1138B), (0x1138E, 0x1138E), (0x11390, 0x113B5), (0x113B7, 0x113C0),
        (0x113C2, 0x113C2), (0x113C5, 0x113C5), (0x113C7, 0x113CA), (0x113CC, 0x113D5),
        (0x113D7, 0x113D8), (0x113E1, 0x113E2), (0x116D0, 0x116E3), (0x11B60, 0x11B67),
        (0x11BC0, 0x11BE1), (0x11BF0, 0x11BF9), (0x11DB0, 0x11DDB), (0x11DE0, 0x11DE9),
        (0x11F5A, 0x11F5A), (0x13460, 0x143FA), (0x16100, 0x16139), (0x16D40, 0x16D79),
        (0x16EA0, 0x16EB8), (0x16EBB, 0x16ED3), (0x16FF2, 0x16FF6), (0x187F8, 0x187FF),
        (0x18CFF, 0x18CFF), (0x18D09, 0x18D1E), (0x18D80, 0x18DF2), (0x1CC00, 0x1CCFC),
        (0x1CD00, 0x1CEB3), (0x1CEBA, 0x1CED0), (0x1CEE0, 0x1CEF0), (0x1E5D0, 0x1E5FA),
        (0x1E5FF, 0x1E5FF), (0x1E6C0, 0x1E6DE), (0x1E6E0, 0x1E6F5), (0x1E6FE, 0x1E6FF),
        (0x1F6D8, 0x1F6D8), (0x1F777, 0x1F77A), (0x1F8B2, 0x1F8BB), (0x1F8C0, 0x1F8C1),
        (0x1F8D0, 0x1F8D8), (0x1FA54, 0x1FA57), (0x1FA89, 0x1FA8A), (0x1FA8E, 0x1FA8F),
        (0x1FABE, 0x1FABE), (0x1FAC6, 0x1FAC6), (0x1FAC8, 0x1FAC8), (0x1FACD, 0x1FACD),
        (0x1FADC, 0x1FADC), (0x1FADF, 0x1FADF), (0x1FAE9, 0x1FAEA), (0x1FAEF, 0x1FAEF),
        (0x1FBCB, 0x1FBEF), (0x1FBFA, 0x1FBFA), (0x2B73A, 0x2B73F), (0x2CEA2, 0x2CEAD),
        (0x2EBF0, 0x2EE5D), (0x323B0, 0x33479),
    ),
}
# fmt: on


def _in_runs(runs: tuple[tuple[int, int], ...], cp: int) -> bool:
    return any(lo <= cp <= hi for lo, hi in runs)


def _go_printable(ch: str) -> bool:
    """Whether Go's `unicode.IsPrint` prints `ch`, by Unicode 15.0 as real's Go carries it:
    letters, marks, numbers, punctuation, symbols and the ASCII space. `str.isprintable`
    keeps the same classes by the running Python's database instead, so on a Python whose
    database is not 15.0 the runs above correct it (see the tables' comment)."""
    version = unicodedata.unidata_version
    if version == "15.0.0":
        return ch.isprintable()
    cp = ord(ch)
    if version == "14.0.0":
        return ch.isprintable() or _in_runs(_PRINTABLE_FROM_15, cp)
    later = _UNPRINTABLE_FROM_15.get(version)
    if later is not None:
        return ch.isprintable() and not _in_runs(later, cp)
    return ch.isprintable()


#: The control characters Go's `strconv.Quote` writes with a letter.
_GO_ESCAPES = {
    "\a": "\\a",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\v": "\\v",
}


def _go_quoted(value: str) -> str:
    """``value``'s bytes in double quotes as Go's `strconv.Quote` writes them, which is how real's
    backend names the version it refused and the `pull_number` an `agent-merge` read refused: `"`
    and `\\` behind a backslash, BEL, backspace, form feed, LF, CR, tab and vertical tab as `\\a`,
    `\\b`, `\\f`, `\\n`, `\\r`, `\\t` and `\\v`, any other byte below 0x20 and DEL as `\\x` and its
    two hex digits, a byte that is not UTF-8 the same way, a character Go does not print as `\\u`
    and four (`\\U` and eight past U+FFFF), and every other character as it came. What Go prints is
    what :func:`_go_printable` keeps. ``value`` is :func:`_read_api_version`'s reading on the
    backend, each byte that is not UTF-8 still a surrogate, or a `pull_number` as the path decodes
    it.

    Measured against api.github.com on 2026-10-19, sending each byte from 0x01 to 0xFF but CR and
    LF between an `a` and a `b` on `contents/README.md`, then UTF-8 sequences the same way: the
    printable ASCII came back as sent but for `"` and `\\`, a tab as `\\t`, a lone byte from 0x80
    up as `\\x` and its digits, `é`, U+FFFD, U+10000, an emoji and a combining acute as sent,
    U+00A0, U+2028, U+2029, U+200B, U+E000 and U+FFFF as `\\u` escapes, U+10FFFF as `\\U0010ffff`,
    and each byte of a truncated, overlong, surrogate or past-U+10FFFF sequence as `\\x`. The other
    control bytes and DEL were the front door's 400 and reached no backend. Real's Go carries
    Unicode 15.0, as Python 3.12 does: U+1F6DC and U+31350, new in 15.0, came back as sent, and
    U+2EBF0, U+31EF and U+2FFC from 15.1 and U+1CC00, U+0897 and U+1E5D0 from 16.0 as escapes, as
    were U+0C5C and U+1E6C0 from 17.0 on 2026-10-25. A path reaches the backend with those bytes:
    on 2026-12-14 an `agent-merge` read's `pull_number` of 0x07, 0x08, 0x0C, 0x0A, 0x0D or 0x0B
    between an `a` and a `b` was named with `\\a`, `\\b`, `\\f`, `\\n`, `\\r` or `\\v`, and 0x01,
    0x1F and DEL with `\\x01`, `\\x1f` and `\\x7f`.
    """
    out = []
    for ch in value:
        cp = ord(ch)
        if 0xDC80 <= cp <= 0xDCFF:  # where `surrogateescape` puts an undecodable byte
            out.append(f"\\x{cp & 0xFF:02x}")
        elif ch in '"\\':
            out.append("\\" + ch)
        elif ch in _GO_ESCAPES:
            out.append(_GO_ESCAPES[ch])
        elif cp < 0x20 or cp == 0x7F:
            out.append(f"\\x{cp:02x}")
        elif _go_printable(ch):
            out.append(ch)
        else:
            out.append(f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}")
    return '"' + "".join(out) + '"'


def _unsupported_version_error(pinned: str, *, backend: bool = False) -> HTTPException:
    """The gateway or backend's 400, including the wording a client can match on.

    Composed from ``API_VERSIONS`` rather than pasted, so the sentence cannot fall out of step with
    the list it describes. The gateway's "X (most recent) and Y" and backend's comma before "and"
    are measured for two versions; a third would need real's phrasing for three, not a guess at it.
    """
    newest, *rest = API_VERSIONS
    supported = ", ".join(f'"{v}"' for v in rest)
    if backend:
        quoted = _go_quoted(pinned)
        exc = HTTPException(status_code=400, headers={SELECTED_VERSION_HEADER: ""})
        exc.github_body = {
            "message": (
                f'The version you specified in the "X-GitHub-Api-Version" request header, {quoted}, '
                f"is not a supported version. The following versions are currently supported: "
                f'"{newest}" (most recent), and {supported}.'
            )
        }
        return exc
    exc = HTTPException(status_code=400, detail="Bad Request")
    # The github envelope, carried on the exception the way backlot.errors.google carries its extra
    # fields; backlot.errors.github renders it. `errors` is a STRING here, not the usual array.
    exc.github_body = {
        "message": "Bad Request",
        "errors": (
            f'The version you specified in the "X-GitHub-API-Version" request header, "{pinned}", '
            f"is not a supported version. The following versions are currently supported: "
            f'"{newest}" (most recent) and {supported}.'
        ),
        "documentation_url": "https://docs.github.com/rest",
        "status": "400",
    }
    return exc


def _version(request: Request) -> str:
    """The API version to build this response for.

    A request real does not read the header on is built for :data:`DEFAULT_API_VERSION` whatever it
    pinned (see :func:`honours_api_version`). Where real does read it the value is never ``None``:
    ``_validate_api_version`` is a router-wide dependency, so an unsupported version never reaches
    a handler on those routes."""
    if not honours_api_version(request):
        return DEFAULT_API_VERSION
    return selected_api_version(request) or DEFAULT_API_VERSION


# The routes that read the `vnd` of a GitHub media type in any letter case; the others read it in
# lower case only (:func:`_unwritable_accept`).
_ANY_CASE_VND_ROUTES = frozenset(
    {
        "/github/repos/{owner}/{repo}/contents",
        "/github/repos/{owner}/{repo}/contents/{path:path}",
        "/github/repos/{owner}/{repo}/pulls",
        "/github/repos/{owner}/{repo}/pulls/{number}",
    }
)


def _unwritable_accept(request: Request) -> str | None:
    """``Accept`` as sent where no member of it is a type GitHub writes, or None.

    Measured against api.github.com on 2026-12-27 with a token. `application/xml` was the 415 on a
    `GET` of 43 paths, listings, single resources and searches among them, and on a `HEAD` of six;
    code search served it. An `Authorization` that resolves to no one is refused ahead of it, and an
    unsupported version and a missing credential after it (2026-10-19 and 2026-11-28).

    GitHub writes `application/json`, `*/json`, `application/*`, `text/*` and `*/*`, at `q=0` too,
    and `application/vnd.github` with anything after it. A member with no `/` is not read: `foo` was
    served, and `text/html, foo` refused. `application/VND.github+json` was served on the routes of
    :data:`_ANY_CASE_VND_ROUTES` and refused on 27 other paths; on a pull, `VND` with `patch` was
    refused, where `diff`, `raw`, `html` and a name GitHub does not know were served. Two `Accept`
    headers are named as one value, joined with a comma and a space (2026-12-28).
    """
    if request.url.path == CODE_SEARCH_PATH:
        return None
    route = getattr(request.scope.get("route"), "path", None)
    members = [member[1] for member in _accept_members(request) if "/" in member[1]]
    for media in members:
        lower = media.lower()
        if lower in ("application/json", "*/json", "application/*", "text/*", "*/*"):
            return None
        if lower.startswith("application/vnd.github") and (
            media.partition("/")[2].startswith("vnd")
            or route in _ANY_CASE_VND_ROUTES
            and not (route.endswith("/pulls/{number}") and lower.endswith(".patch"))
        ):
            return None
    return ", ".join(request.headers.getlist("accept")) if members else None


async def _validate_accept(request: Request) -> None:
    accept = _unwritable_accept(request)
    if accept is None:
        return
    message = f"Unsupported 'Accept' header: '{accept}'. Must accept 'application/json'."
    exc = HTTPException(
        status_code=415,
        detail=message,
        headers={"Vary": "Accept-Encoding, Accept, X-Requested-With"},
    )
    exc.github_body = {
        "message": message,
        "documentation_url": "https://docs.github.com/v3/media",
        "status": "415",
    }
    raise exc


async def _validate_api_version(request: Request) -> None:
    """400 a pinned version that does not exist — ahead of a missing credential and the owner check.

    Ordering is real's, and it is verified rather than assumed: api.github.com 400s a bad version on
    a repo that does not exist while sending no credentials at all. It matters to the caller — a
    version typo reported as 401 sends them to their token, and as 404 to their path, when the header
    is what is wrong. A credential that arrived and failed to resolve is checked earlier still (see
    :func:`_validate_bad_credential`), so this only ever answers the
    version's 400 to a caller with no credential or a good one. Declared after
    ``_validate_bad_credential`` and before ``_validate_path_owner`` in the router's dependency list,
    which is what puts it in that order.
    """
    if honours_api_version(request) and selected_api_version(request) is None:
        # `None` is only reachable with the header present, so this read cannot miss.
        raise _unsupported_version_error(
            _read_api_version(request), backend=_answered_by_backend(request)
        )


async def _validate_path_owner(request: Request) -> None:
    """404 a request whose ``{owner}``/``{org}`` segment is not the org we serve, except on an
    `/agents` path, whose owner :func:`automation_configuration` answers itself, and hand the
    handlers the org's OWN spelling of it rather than the caller's.

    Real GitHub 404s a wrong owner; echoing whatever was asked for back into the response lets a
    client's owner-handling bug pass against Backlot and fail in production. A router-wide
    dependency rather than a call in each handler so a route added later cannot forget it — routes
    with neither path param (``/search/issues``, ``/user/repos``) are unaffected. Credentials are
    checked first, so a bad token still reports 401 rather than the owner's 404. `/rate_limit` is
    the one route a caller with no credential is served, as real serves it (200 at the anonymous
    limits, measured 2026-09-10); it names no owner and reads no document. A bad credential there
    still 401s, ahead of this dependency (see :func:`_validate_bad_credential`).

    The match is case-insensitive, as GitHub logins are, and real then answers in the canonical
    spelling whatever case was asked for: `/repos/PSF/REQUESTS` answers `full_name: psf/requests`
    with every url and template lowercase, `/orgs/PSF` answers `login: psf`, and an issue item's
    `url` and `html_url` are lowercase too (measured 2026-09-03, 200 each — no redirect, so the
    normalization is in the body). Canonicalizing the param here rather than at each url means the
    ~30 handlers that interpolate it, and everything they derive from it, cannot disagree: this is
    also what keeps `synth.github_user_id(org)` from minting one id per spelling. FastAPI solves
    router dependencies before it reads the endpoint's own path params, so the handler signature
    receives the value set here.

    The canonical spelling reaches the pagination `Link` header too, by way of the id it hashes to:
    real paginates by numeric repository id (`/repositories/1362490/issues`, measured on the same
    day), and :func:`_page_base_url` hashes the settled spelling rather than the one the request
    arrived with — this dependency's for the org, :func:`_canonical_path_repo`'s for the repo.
    """
    if request.url.path != RATE_LIMIT_PATH:
        _require(request)
    key = "owner" if "owner" in request.path_params else "org"
    owner = request.path_params.get(key)
    if owner is None:
        return
    canonical = _org(request)
    if owner.lower() != canonical.lower():
        if _an_agent_path(request.scope["path"]):
            return
        raise HTTPException(status_code=404, detail="Not Found")
    request.path_params[key] = canonical


async def _canonical_path_repo(request: Request) -> None:
    """Hand the handlers the corpus's spelling of ``{repo}``, whatever case it was asked for.

    Real resolves the name case-insensitively and answers in its own spelling — `/repos/PSF/Requests`
    is 200 with `name: requests` (measured 2026-09-03) — where a case-sensitive container lookup
    404'd it. Canonicalized, not merely matched, for the reason :func:`_validate_path_owner` gives.

    A NAME and nothing else: whether the caller may SEE the repo stays :func:`_require_repo`'s
    answer, taken afterwards on this name, so a repo hidden from a scoped token is a 404 in every
    spelling.
    """
    repo = request.path_params.get("repo")
    if repo is None:
        return
    spelled = store.container_spelling(auth.conn(request), "github", repo)
    if spelled is not None:
        request.path_params["repo"] = spelled


#: The baseline's operations api.github.com does not route as a `{}` for any one segment would:
#: `{archive_format}` routes `zip`, where the other three values sent, `tar` among them, were the
#: 404, and `POST …/releases/{}/assets` routes nothing. Nor does `GET` or `PUT` on
#: `/repos/{}/{}/dependabot/runner-settings`: on 2026-11-06 each was 404 `Not Found` with no
#: credential, with `Bearer nope`, `Digest x` and a bearer after a tab, and with a token, an
#: administrator's among them for the `GET`, where `GET …/dependabot/secrets` on the same public
#: repository was 401 for the first two. `{path}` on `contents`, `{ref}` on `git/refs`,
#: `git/matching-refs`, `tarball` and `zipball`, `{basehead}` on `compare`, `{branch}` on
#: `rules/branches`, `branches/rename` and the reads and writes to `branches/{}/protection` and its
#: sub-resources, and `{commit_sha}` / `{ref}` on `commits/comments` and the seven commit
#: sub-resource reads take several segments (`{+}`): `Bearer nope` was 401 "Bad credentials" for a
#: value of two segments as for one (2026-10-14 on `PUT …/contents`, `DELETE …/git/refs` and
#: `zipball`, 2026-11-10 on the other thirty-one), and on 2026-12-26 on `psf/requests` each of the
#: nine `GET …/branches/bug/5671/protection/<sub>` sub-resources answered its own
#: `branch-protection#…` 404 and each of the seven `GET …/commits/bug/5671/<sub>` sub-resources
#: answered 200, where `DELETE …/hooks/1/2`, `DELETE /gists/1/2`, `DELETE …/releases/1/2`,
#: `GET …/git/commits/a/b` and `GET …/dependency-graph/compare/a...b/c` were the 404.
_ROUTED_AS = {
    "GET /repos/{}/{}/actions/artifacts/{}/{}": "GET /repos/{}/{}/actions/artifacts/{}/zip",
    "DELETE /repos/{}/{}/contents/{}": "DELETE /repos/{}/{}/contents/{+}",
    "PUT /repos/{}/{}/contents/{}": "PUT /repos/{}/{}/contents/{+}",
    "DELETE /repos/{}/{}/git/refs/{}": "DELETE /repos/{}/{}/git/refs/{+}",
    "PATCH /repos/{}/{}/git/refs/{}": "PATCH /repos/{}/{}/git/refs/{+}",
    "GET /repos/{}/{}/git/matching-refs/{}": "GET /repos/{}/{}/git/matching-refs/{+}",
    "GET /repos/{}/{}/tarball/{}": "GET /repos/{}/{}/tarball/{+}",
    "GET /repos/{}/{}/zipball/{}": "GET /repos/{}/{}/zipball/{+}",
    "GET /repos/{}/{}/compare/{}": "GET /repos/{}/{}/compare/{+}",
    "GET /repos/{}/{}/rules/branches/{}": "GET /repos/{}/{}/rules/branches/{+}",
    "GET /repos/{}/{}/branches/{}/protection/enforce_admins": "GET /repos/{}/{}/branches/{+}/protection/enforce_admins",
    "GET /repos/{}/{}/branches/{}/protection/required_pull_request_reviews": "GET /repos/{}/{}/branches/{+}/protection/required_pull_request_reviews",
    "GET /repos/{}/{}/branches/{}/protection/required_signatures": "GET /repos/{}/{}/branches/{+}/protection/required_signatures",
    "GET /repos/{}/{}/branches/{}/protection/required_status_checks": "GET /repos/{}/{}/branches/{+}/protection/required_status_checks",
    "GET /repos/{}/{}/branches/{}/protection/required_status_checks/contexts": "GET /repos/{}/{}/branches/{+}/protection/required_status_checks/contexts",
    "GET /repos/{}/{}/branches/{}/protection/restrictions": "GET /repos/{}/{}/branches/{+}/protection/restrictions",
    "GET /repos/{}/{}/branches/{}/protection/restrictions/apps": "GET /repos/{}/{}/branches/{+}/protection/restrictions/apps",
    "GET /repos/{}/{}/branches/{}/protection/restrictions/teams": "GET /repos/{}/{}/branches/{+}/protection/restrictions/teams",
    "GET /repos/{}/{}/branches/{}/protection/restrictions/users": "GET /repos/{}/{}/branches/{+}/protection/restrictions/users",
    "GET /repos/{}/{}/commits/{}/branches-where-head": "GET /repos/{}/{}/commits/{+}/branches-where-head",
    "GET /repos/{}/{}/commits/{}/check-runs": "GET /repos/{}/{}/commits/{+}/check-runs",
    "GET /repos/{}/{}/commits/{}/check-suites": "GET /repos/{}/{}/commits/{+}/check-suites",
    "GET /repos/{}/{}/commits/{}/comments": "GET /repos/{}/{}/commits/{+}/comments",
    "GET /repos/{}/{}/commits/{}/pulls": "GET /repos/{}/{}/commits/{+}/pulls",
    "GET /repos/{}/{}/commits/{}/status": "GET /repos/{}/{}/commits/{+}/status",
    "GET /repos/{}/{}/commits/{}/statuses": "GET /repos/{}/{}/commits/{+}/statuses",
    "POST /repos/{}/{}/commits/{}/comments": "POST /repos/{}/{}/commits/{+}/comments",
    "POST /repos/{}/{}/branches/{}/rename": "POST /repos/{}/{}/branches/{+}/rename",
    "DELETE /repos/{}/{}/branches/{}/protection": "DELETE /repos/{}/{}/branches/{+}/protection",
    "DELETE /repos/{}/{}/branches/{}/protection/enforce_admins": "DELETE /repos/{}/{}/branches/{+}/protection/enforce_admins",
    "DELETE /repos/{}/{}/branches/{}/protection/required_pull_request_reviews": "DELETE /repos/{}/{}/branches/{+}/protection/required_pull_request_reviews",
    "DELETE /repos/{}/{}/branches/{}/protection/required_signatures": "DELETE /repos/{}/{}/branches/{+}/protection/required_signatures",
    "DELETE /repos/{}/{}/branches/{}/protection/required_status_checks": "DELETE /repos/{}/{}/branches/{+}/protection/required_status_checks",
    "DELETE /repos/{}/{}/branches/{}/protection/required_status_checks/contexts": "DELETE /repos/{}/{}/branches/{+}/protection/required_status_checks/contexts",
    "DELETE /repos/{}/{}/branches/{}/protection/restrictions": "DELETE /repos/{}/{}/branches/{+}/protection/restrictions",
    "DELETE /repos/{}/{}/branches/{}/protection/restrictions/apps": "DELETE /repos/{}/{}/branches/{+}/protection/restrictions/apps",
    "DELETE /repos/{}/{}/branches/{}/protection/restrictions/teams": "DELETE /repos/{}/{}/branches/{+}/protection/restrictions/teams",
    "DELETE /repos/{}/{}/branches/{}/protection/restrictions/users": "DELETE /repos/{}/{}/branches/{+}/protection/restrictions/users",
    "PATCH /repos/{}/{}/branches/{}/protection/required_pull_request_reviews": "PATCH /repos/{}/{}/branches/{+}/protection/required_pull_request_reviews",
    "PATCH /repos/{}/{}/branches/{}/protection/required_status_checks": "PATCH /repos/{}/{}/branches/{+}/protection/required_status_checks",
    "POST /repos/{}/{}/branches/{}/protection/enforce_admins": "POST /repos/{}/{}/branches/{+}/protection/enforce_admins",
    "POST /repos/{}/{}/branches/{}/protection/required_signatures": "POST /repos/{}/{}/branches/{+}/protection/required_signatures",
    "POST /repos/{}/{}/branches/{}/protection/required_status_checks/contexts": "POST /repos/{}/{}/branches/{+}/protection/required_status_checks/contexts",
    "POST /repos/{}/{}/branches/{}/protection/restrictions/apps": "POST /repos/{}/{}/branches/{+}/protection/restrictions/apps",
    "POST /repos/{}/{}/branches/{}/protection/restrictions/teams": "POST /repos/{}/{}/branches/{+}/protection/restrictions/teams",
    "POST /repos/{}/{}/branches/{}/protection/restrictions/users": "POST /repos/{}/{}/branches/{+}/protection/restrictions/users",
    "PUT /repos/{}/{}/branches/{}/protection": "PUT /repos/{}/{}/branches/{+}/protection",
    "PUT /repos/{}/{}/branches/{}/protection/required_status_checks/contexts": "PUT /repos/{}/{}/branches/{+}/protection/required_status_checks/contexts",
    "PUT /repos/{}/{}/branches/{}/protection/restrictions/apps": "PUT /repos/{}/{}/branches/{+}/protection/restrictions/apps",
    "PUT /repos/{}/{}/branches/{}/protection/restrictions/teams": "PUT /repos/{}/{}/branches/{+}/protection/restrictions/teams",
    "PUT /repos/{}/{}/branches/{}/protection/restrictions/users": "PUT /repos/{}/{}/branches/{+}/protection/restrictions/users",
}
_NOT_ROUTED = frozenset(
    {
        "POST /repos/{}/{}/releases/{}/assets",
        "GET /repos/{}/{}/dependabot/runner-settings",
        "PUT /repos/{}/{}/dependabot/runner-settings",
    }
)
#: The baseline's operations on automation tags, answered by
#: :func:`refuse_a_credential_on_an_agent_path` rather than :func:`refuse_an_unserved_operation`.
#: Measured against api.github.com on 2026-12-02 on `/agents/repos/psf/requests`, each request on
#: its own cache-busted URL: each of the seven with no credential and with `Bearer nope`, and each
#: of the five writes, a `POST` of one tag, a `PUT` of the list and a `PATCH` of a tag membership
#: with a token that has no Copilot license, with the body `{}` and with none, was refused as that
#: function records for a path no operation names. With that token,
#: `X-GitHub-Api-Version: 1999-01-01` sent or not, a `GET` of the list or of one tag (`1`, `abc`,
#: and the list on a repository that does not exist) was the empty 404 with no `content-type`, a
#: `GET` of a tag membership, which publishes no `GET`, the 405 with an empty body and the `Allow`
#: lines of :data:`_AGENT_HEAD_ALLOW`, and a `HEAD` the 405 of that table, each on `core` and
#: counted; a `GET` of `…/automation-tags/`, `…/AUTOMATION-TAGS`, `…/automation-tags/1/nosuch` and
#: `…/automations/1/tags` was the text `404 page not found`.
_AGENT_TAG_OPERATIONS = frozenset(
    {
        "GET /agents/repos/{}/{}/automation-tags",
        "POST /agents/repos/{}/{}/automation-tags",
        "GET /agents/repos/{}/{}/automation-tags/{}",
        "PATCH /agents/repos/{}/{}/automation-tags/{}",
        "DELETE /agents/repos/{}/{}/automation-tags/{}",
        "PUT /agents/repos/{}/{}/automations/{}/tags/{}",
        "DELETE /agents/repos/{}/{}/automations/{}/tags/{}",
    }
)
#: A repository's automations, answered by :func:`refuse_a_credential_on_an_agent_path` rather
#: than :func:`refuse_an_unserved_operation`, as :data:`_AGENT_TAG_OPERATIONS` are. Measured against
#: api.github.com on `/agents/repos/psf/requests` on 2026-12-02 between 08:47 and 08:49 UTC and on
#: 2026-12-03 between 12:36 and 12:37 UTC, each request on its own cache-busted URL, with
#: `Accept: application/vnd.github+json` and a token that resolves to an account with no Copilot
#: license: a `POST` of the list and of an automation's tasks (`1`), and a `PATCH` and a `DELETE` of
#: one automation (`1`), were each the 403 of :data:`_COPILOT_PLAN_REQUIRED`, 108 bytes, and a `GET`
#: of the list, of one automation (`1`, `0`, `abc`, `available-tools`, `available-triggers`), of its
#: revisions and of one revision (`1`) were each 404
#: `{"documentation_url":"https://docs.github.com/rest","message":"not found"}` and a newline, 75
#: bytes, and a `GET` of an automation's tasks (`1`) was the 404 of
#: :data:`_AGENT_AUTOMATION_TASKS_NOT_FOUND`, 148 bytes, each under `content-type: application/json`
#: with no charset, on `core` and counted.
_AGENT_AUTOMATION_OPERATIONS = frozenset(
    {
        "GET /agents/repos/{}/{}/automations",
        "POST /agents/repos/{}/{}/automations",
        "GET /agents/repos/{}/{}/automations/available-tools",
        "GET /agents/repos/{}/{}/automations/available-triggers",
        "GET /agents/repos/{}/{}/automations/{}",
        "PATCH /agents/repos/{}/{}/automations/{}",
        "DELETE /agents/repos/{}/{}/automations/{}",
        "GET /agents/repos/{}/{}/automations/{}/revisions",
        "GET /agents/repos/{}/{}/automations/{}/revisions/{}",
        "GET /agents/repos/{}/{}/automations/{}/tasks",
        "POST /agents/repos/{}/{}/automations/{}/tasks",
    }
)
#: A repository's task creation and a pull's agent-merge writes, answered by
#: :func:`refuse_a_credential_on_an_agent_path` with the 403 of :data:`_COPILOT_PLAN_REQUIRED` and
#: counted on `mission_control` (:func:`rate_limit_resource`). Measured as
#: :data:`_AGENT_AUTOMATION_OPERATIONS` are, at 12:37 UTC on 2026-12-03: each was that 403 under
#: `content-type: application/json` with no charset, with `x-ratelimit-resource: mission_control`,
#: `limit: 60` and `used` 1, 2, 3.
_AGENT_MISSION_CONTROL_OPERATIONS = frozenset(
    {
        "POST /agents/repos/{}/{}/tasks",
        "PUT /agents/repos/{}/{}/pulls/{}/agent-merge",
        "DELETE /agents/repos/{}/{}/pulls/{}/agent-merge",
    }
)
#: The five task and agent-merge `GET`s the baseline lists as missing, answered by
#: :func:`refuse_a_credential_on_an_agent_path` rather than :func:`refuse_an_unserved_operation`,
#: as :data:`_AGENT_TAG_OPERATIONS` and :data:`_AGENT_AUTOMATION_OPERATIONS` are. Measured against
#: api.github.com on 2026-11-25 between 15:22:03 and 15:22:10 UTC, one `GET` per path on its own
#: cache-busted URL with a token that resolves and `Accept: application/vnd.github+json`:
#: `/agents/tasks` and `/agents/repos/psf/requests/tasks` (as `PSF/REQUESTS`, and `t%61sks`)
#: were each 200 `{"tasks":[]}`; `/agents/tasks/1`, `/agents/tasks/abc`, the same two under
#: `/agents/repos/psf/requests/tasks` and the `abc` of
#: `/agents/repos/psf/requests/pulls/abc/agent-merge` were each 422 `Validation Failed`;
#: `/agents/tasks/00000000-0000-0000-0000-000000000000` and
#: `/agents/repos/nosuch-owner-q7x/nosuch/tasks` were each 404 with the `not_found` body, and
#: `/agents/repos/psf/requests/pulls/1/agent-merge` 404 `{"message":"Not found."}` — each
#: `content-type: application/json`, real's own bodies. Backlot stores no agent task, so a served
#: list is the empty one.
_AGENT_TASK_OPERATIONS = frozenset(
    {
        "GET /agents/tasks",
        "GET /agents/tasks/{}",
        "GET /agents/repos/{}/{}/tasks",
        "GET /agents/repos/{}/{}/tasks/{}",
        "GET /agents/repos/{}/{}/pulls/{}/agent-merge",
    }
)
#: The GitHub baseline's ``missing`` operations (``backlot.published``), read as `_ROUTED_AS` and
#: `_NOT_ROUTED` say, less :data:`_AGENT_TAG_OPERATIONS`, :data:`_AGENT_AUTOMATION_OPERATIONS`,
#: :data:`_AGENT_MISSION_CONTROL_OPERATIONS` and :data:`_AGENT_TASK_OPERATIONS`. One under
#: `/organizations/{}` is matched at `/orgs/{}`, the path ``backlot.main``'s
#: `resolve_github_id_paths` hands on for it; real answered each of the 13 under both with "Bad
#: credentials" for `Bearer nope` (2026-10-14).
_PUBLISHED_NOT_SERVED = published.operations(
    _ROUTED_AS.get(op, op).replace(" /organizations/", " /orgs/", 1)
    for op in published.missing_operations("github")
    if op not in _NOT_ROUTED
    and op not in _AGENT_TAG_OPERATIONS
    and op not in _AGENT_AUTOMATION_OPERATIONS
    and op not in _AGENT_MISSION_CONTROL_OPERATIONS
    and op not in _AGENT_TASK_OPERATIONS
)
#: The two operations api.github.com routes though its description does not publish them,
#: matched one segment at a time: `GET /agents/automations/{available-tools,available-triggers,1}`
#: and `…/1/tasks` were 401 "Requires authentication" with no credential, 401 "Bad credentials"
#: for `Bearer nope` and 404 with a token, where `…/1/nosuch` and `…/x/y/z` were 404 for every
#: credential (maintainer's measurement, 2026-10-28).
_ROUTED_UNPUBLISHED = published.operations(
    ("GET /agents/automations/{}", "GET /agents/automations/{}/tasks")
)
#: The operations under `/agents/automations`, the one the baseline publishes and the two of
#: :data:`_ROUTED_UNPUBLISHED`: the agents backend answers a spelling of one of them in another
#: case with its own text `404 page not found` rather than the operation's answer (measured against
#: api.github.com on 2026-11-21, one `GET` each with a token that resolves: `/AGENTS/automations`,
#: `/agents/AUTOMATIONS`, `/Agents/Automations`, `/AGENTS/automations/1` and
#: `/agents/automations/1/TASKS` were each the text 404, and `/agents/automations/1/nosuch` the
#: JSON 404 with none of the five `x-ratelimit-*`).
_AUTOMATIONS_OPERATIONS = published.operations(
    ("GET /agents/automations", "GET /agents/automations/{}", "GET /agents/automations/{}/tasks")
)
#: The methods real's agents backend names in the 405 a `HEAD` gets on each `/agents/repos` or
#: `/agents/tasks` operation, as (operations, methods): the methods real sends, not the methods the
#: baseline lists — `PATCH` on `/agents/repos/{o}/{r}/tasks/{}` and `DELETE` and `PATCH` on
#: `/agents/tasks/{}`, and `POST` on `/agents/tasks`, are in no published operation (measured
#: against api.github.com on 2026-11-23: each `HEAD` the 405 with no `content-type` and no
#: `content-length`). Real sends one `Allow` line for each method, in an order that changes from one
#: request to the next: eight `HEAD`s on `/agents/tasks/1` on 2026-11-24 named `GET`, `PATCH`,
#: `DELETE` twice and `DELETE`, `GET`, `PATCH` six times. Each order below is one real sent. The
#: three rows on automation tags are measured on :data:`_AGENT_TAG_OPERATIONS`;
#: :func:`refuse_a_credential_on_an_agent_path` reads the tag membership's for its `GET` too.
_AGENT_HEAD_ALLOW = (
    (published.operations(("GET /agents/repos/{}/{}/automations",)), ("GET", "POST")),
    (
        published.operations(
            (
                "GET /agents/repos/{}/{}/automations/available-tools",
                "GET /agents/repos/{}/{}/automations/available-triggers",
            )
        ),
        ("GET", "PATCH", "DELETE"),
    ),
    (
        published.operations(("GET /agents/repos/{}/{}/automations/{}",)),
        ("DELETE", "GET", "PATCH"),
    ),
    (
        published.operations(
            (
                "GET /agents/repos/{}/{}/automations/{}/revisions",
                "GET /agents/repos/{}/{}/automations/{}/revisions/{}",
            )
        ),
        ("GET",),
    ),
    (
        published.operations(("GET /agents/repos/{}/{}/automations/{}/tasks",)),
        ("GET", "POST"),
    ),
    (
        published.operations(("GET /agents/repos/{}/{}/pulls/{}/agent-merge",)),
        ("DELETE", "GET", "PUT"),
    ),
    (published.operations(("GET /agents/repos/{}/{}/tasks",)), ("GET", "POST")),
    (published.operations(("GET /agents/repos/{}/{}/tasks/{}",)), ("GET", "PATCH")),
    (published.operations(("GET /agents/tasks",)), ("GET", "POST")),
    (published.operations(("GET /agents/tasks/{}",)), ("DELETE", "GET", "PATCH")),
    (published.operations(("GET /agents/repos/{}/{}/automation-tags",)), ("GET", "POST")),
    (
        published.operations(("GET /agents/repos/{}/{}/automation-tags/{}",)),
        ("DELETE", "GET", "PATCH"),
    ),
    (published.operations(("GET /agents/repos/{}/{}/automations/{}/tags/{}",)), ("DELETE", "PUT")),
)
#: The `GET`s on automation tags :func:`refuse_a_credential_on_an_agent_path` answers for a token
#: with an empty 404, and the path of a tag membership, whose `GET` it answers with the 405.
_AGENT_TAG_READS = published.operations(
    ("GET /agents/repos/{}/{}/automation-tags", "GET /agents/repos/{}/{}/automation-tags/{}")
)
_AGENT_TAG_MEMBERSHIP = published.operations(("GET /agents/repos/{}/{}/automations/{}/tags/{}",))
#: The `GET`s of :data:`_AGENT_AUTOMATION_OPERATIONS`, which
#: :func:`refuse_a_credential_on_an_agent_path` answers for a token with the agents backend's own
#: `not found` rather than its text 404; `…/automations/{}` takes `available-tools` and
#: `available-triggers`, matched one segment at a time.
_AGENT_AUTOMATION_READS = published.operations(
    (
        "GET /agents/repos/{}/{}/automations",
        "GET /agents/repos/{}/{}/automations/{}",
        "GET /agents/repos/{}/{}/automations/{}/revisions",
        "GET /agents/repos/{}/{}/automations/{}/revisions/{}",
    )
)
#: Real's answer to a `GET` of :data:`_AGENT_AUTOMATION_READS` for a token that resolves, as that
#: data's note measures it.
_AGENT_AUTOMATION_NOT_FOUND = (
    b'{"documentation_url":"https://docs.github.com/rest","message":"not found"}\n'
)
_AGENT_AUTOMATION_TASKS_READ = published.operations(
    ("GET /agents/repos/{}/{}/automations/{}/tasks",)
)
#: Real's answer to :data:`_AGENT_AUTOMATION_TASKS_READ` for a token that resolves, measured on
#: :data:`_AGENT_AUTOMATION_OPERATIONS`.
_AGENT_AUTOMATION_TASKS_NOT_FOUND = (
    b'{"documentation_url":"https://docs.github.com/rest",'
    b'"error_code":"automation_not_found",'
    b'"message":"Automation not found or you do not have access"}\n'
)
_MISSION_CONTROL_WRITES = published.operations(_AGENT_MISSION_CONTROL_OPERATIONS)
#: A repository's automation configuration, matched ahead of :data:`_AGENT_AUTOMATION_READS`, whose
#: `…/automations/{}` would otherwise read `configuration` as an automation id.
_AGENT_AUTOMATION_CONFIGURATION = published.operations(
    ("GET /agents/repos/{}/{}/automations/configuration",)
)
#: Real's 200 to :data:`_AGENT_AUTOMATION_CONFIGURATION` (:func:`automation_configuration`).
_AGENT_AUTOMATION_CONFIGURATION_BODY = (
    b'{"allow_read_access_triggers":false,"automations_enabled":false,'
    b'"can_manage_automations":false,"require_trigger_scoped_writes":false}\n'
)
#: Real's 404 to :data:`_AGENT_AUTOMATION_CONFIGURATION` on a repository the caller cannot see or
#: that does not exist.
_AGENT_REPOSITORY_NOT_FOUND = (
    b'{"documentation_url":"https://docs.github.com/rest","message":"Repository not found"}\n'
)
#: The `GET`s of :data:`_AGENT_TASK_OPERATIONS`, which
#: :func:`refuse_a_credential_on_an_agent_path` answers for a token with the measurements its
#: comment records.
_AGENT_TASK_READS = published.operations(_AGENT_TASK_OPERATIONS)

#: The id a task path takes, matched on its UTF-8 bytes, which is how `github.com/google/uuid`'s
#: `Parse` counts it: the dashed hexadecimal form, the same with any one byte before and after it,
#: `urn:uuid:` before it with its ASCII letters in any case, and the dashless 32 digits. Measured on
#: api.github.com on 2026-12-13 and 2026-12-14: `{…}`, `(…)`, `x…x` and both cases of `urn:uuid:`
#: were each a 404, and `1`, `abc`, 37 characters, a `g` among the 32, underscores for the dashes,
#: a dash moved one place, `é` before the dashed form and `urn:uuıd:` with a dotless i the 422.
_TASK_ID = re.compile(
    rb"(?i:urn:uuid:)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    rb"|[\x00-\xff][0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    rb"[\x00-\xff]|[0-9a-fA-F]{32}"
)

#: The five paths' parameters, read off the decoded path the way `published` matches an operation.
_TASK_LIST = re.compile(r"/agents/tasks")
_REPO_TASKS = re.compile(r"/agents/repos/([^/]+)/([^/]+)/tasks")
_TASK = re.compile(r"/agents/tasks/([^/]+)")
_REPO_TASK = re.compile(r"/agents/repos/([^/]+)/([^/]+)/tasks/([^/]+)")
_AGENT_MERGE = re.compile(r"/agents/repos/([^/]+)/([^/]+)/pulls/([^/]+)/agent-merge")

#: Real's answer to a task list a token that resolves, an empty one, measured on api.github.com on
#: 2026-11-25. The trailing newline is the agents backend's own, as the 404 of a task id below
#: carries it and the 404 of a repository and the `strconv.ParseUint` 422s do not (2026-12-13).
_TASKS_EMPTY = b'{"tasks":[]}\n'

#: Real's answer to a task id no caller's task matches, measured on api.github.com on 2026-11-25:
#: real stores no agent task, so the id names none.
_TASK_NOT_FOUND = (
    b'{"documentation_url":"https://docs.github.com/rest",'
    b'"error_code":"not_found","message":"not found"}\n'
)

#: Real's answer to a repository a caller that resolves cannot read, measured on api.github.com on
#: 2026-12-13: the body of :data:`_TASK_NOT_FOUND` without the trailing newline, which the task id's
#: own 404 keeps.
_REPO_TASKS_NOT_FOUND = _TASK_NOT_FOUND[:-1]

#: Real's answer to a task id no UUID spells, measured on api.github.com on 2026-11-25.
_TASK_VALIDATION = (
    b'{"documentation_url":"https://docs.github.com/rest",'
    b'"error_code":"validation_failed","errors":[{"code":"invalid"}],'
    b'"message":"Validation Failed"}\n'
)

#: Real's answer to an `agent-merge` a number names, measured on api.github.com on 2026-11-25: no
#: pull the caller can read carries one whatever its size — `18446744073709551615` and `7` spelt
#: `007` take it too (2026-12-13).
_AGENT_MERGE_NOT_FOUND = (
    b'{"documentation_url":"https://docs.github.com/rest","message":"Not found."}\n'
)

#: Real's answer to a `pull_number` that parses to none, measured on api.github.com on 2026-12-13:
#: `0` names no pull, and the merge names its own state as the reason.
_AGENT_MERGE_NO_STATE = (
    b'{"documentation_url":"https://docs.github.com/rest",'
    b'"message":"invalid agent merge PR state: repository owner/name and pull request number'
    b' are required"}\n'
)


def _agent_merge_validation(pull: str, refusal: str) -> bytes:
    """Real's 422 for a `pull_number` `strconv.ParseUint` refuses — ``refusal`` names the refusal —
    the message naming the value as Go's `%q` quotes it (:func:`_go_quoted`), with no trailing
    newline: the JSON is Go's own, which leaves `é` as its UTF-8 bytes and writes `<` as `\\u003c`,
    where Python's `json.dumps` escapes and leaves them the other way round. The value is the path's
    as Starlette decodes it, so a byte that is not UTF-8 arrives as U+FFFD and is named as it came,
    where real named `%FF` with `\\xff` on 2026-12-14."""
    message = (
        "Invalid format for parameter pull_number: error binding string parameter: "
        f"strconv.ParseUint: parsing {_go_quoted(pull)}: {refusal}"
    )
    return (
        b'{"documentation_url":"https://docs.github.com/rest",'
        b'"errors":[{"code":"custom","message":'
        + json.dumps(message, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .encode()
        + b'}],"message":"Validation Failed"}'
    )


def _an_agent_task_read_answer(request: Request, path: str) -> Response:
    """Real's answer to one of :data:`_AGENT_TASK_READS` for a token that resolves, measured on
    api.github.com on 2026-11-25 and 2026-12-13: the empty task lists, the 422 a task id no UUID
    spells and a `pull_number` no number or no `uint64` spells, and the 404s a task or a repository
    the caller cannot read gets — the 422s ahead of the repository, as the parameter binding the
    `agent-merge` error names happens before any lookup. A repository's list asks whether the caller
    can see the repository at all, the same predicate every repo route resolves through
    (:func:`_repo_visible`), so a scoped token is told nothing about a repository hidden from it;
    its task read asks nothing, answered before the repository as real answered the all-zero UUID
    under one no caller can read. An `agent-merge` asks for no repository: the pull it names is not
    found in one the caller can read either way, and a `pull_number` that parses to `0` is told the
    state the merge names itself.
    """
    if m := _AGENT_MERGE.fullmatch(path):
        pull = m[3]
        if not re.fullmatch(r"[0-9]+", pull):
            return Response(
                _agent_merge_validation(pull, "invalid syntax"),
                status_code=422,
                media_type="application/json",
            )
        digits = pull.lstrip("0")
        # compared as digits first: `int` refuses a string past 4300 of them, and real answered 300
        # and 4301 nines alike with `value out of range` (2026-12-14)
        if len(digits) > 20 or int(digits or "0") > 0xFFFFFFFFFFFFFFFF:
            return Response(
                _agent_merge_validation(pull, "value out of range"),
                status_code=422,
                media_type="application/json",
            )
        if not digits:
            return Response(_AGENT_MERGE_NO_STATE, status_code=422, media_type="application/json")
        return Response(_AGENT_MERGE_NOT_FOUND, status_code=404, media_type="application/json")
    task = None
    repo = None
    if m := _TASK.fullmatch(path):
        task = m[1]
    elif m := _REPO_TASK.fullmatch(path):
        task, repo = m[3], (m[1], m[2])
    elif m := _REPO_TASKS.fullmatch(path):
        repo = (m[1], m[2])
    if task is not None:
        if not _TASK_ID.fullmatch(task.encode()):
            return Response(_TASK_VALIDATION, status_code=422, media_type="application/json")
        # no agent task is stored, so one the caller names is not found — in a repository the
        # caller can read as in one it cannot, the same 404 either way
        return Response(_TASK_NOT_FOUND, status_code=404, media_type="application/json")
    if repo is not None:
        owner, name = repo
        conn = auth.conn(request)
        caller = auth.acl(request).resolve(auth.github_credential(request))
        ids = auth.visible_ids(request, caller)
        spelled = store.container_spelling(conn, "github", name)
        org = _org(request)
        if spelled is None or owner.lower() != org.lower() or not _repo_visible(conn, spelled, ids):
            return Response(_REPO_TASKS_NOT_FOUND, status_code=404, media_type="application/json")
    return Response(_TASKS_EMPTY, status_code=200, media_type="application/json")


def agent_head_allow(method: str, path: str) -> tuple[str, ...] | None:
    """The methods :data:`_AGENT_HEAD_ALLOW` names for ``method`` on the `/github` ``path``, or
    ``None`` on a path it does not name."""
    path = path.removeprefix("/github")
    for ops, allow in _AGENT_HEAD_ALLOW:
        if published.includes(ops, method, path):
            return allow
    return None


#: The operations real answers a `Basic` value naming no token with the 404 "Not Found" on a
#: repository the caller cannot see, each with its own `documentation_url`
#: (:func:`refuse_an_unserved_operation`).
_BASIC_NO_TOKEN_NOT_FOUND = (
    (
        published.operations(("PATCH /repos/{}/{}",)),
        "https://docs.github.com/rest/repos/repos#update-a-repository",
    ),
    (
        published.operations(("DELETE /repos/{}/{}",)),
        "https://docs.github.com/rest/repos/repos#delete-a-repository",
    ),
    (
        published.operations(("POST /repos/{}/{}/forks",)),
        "https://docs.github.com/rest/repos/forks#create-a-fork",
    ),
    (
        published.operations(("PUT /teams/{}/repos/{}/{}",)),
        "https://docs.github.com/rest/teams/teams#add-or-update-team-repository-permissions-legacy",
    ),
    (
        published.operations(("POST /repos/{}/{}/git/trees",)),
        "https://docs.github.com/rest/git/trees#create-a-tree",
    ),
    (
        published.operations(("GET /repos/{}/{}/actions/artifacts/{}/zip",)),
        "https://docs.github.com/rest/actions/artifacts#download-an-artifact",
    ),
    (
        published.operations(("GET /orgs/{}/settings/billing/usage",)),
        "https://docs.github.com/rest/billing/usage#get-billing-usage-report-for-an-organization",
    ),
    (
        published.operations(("GET /repos/{}/{}/pulls/{}/artifacts",)),
        "https://docs.github.com/rest/pulls/artifacts#list-pull-request-artifacts",
    ),
    (
        published.operations(("GET /repos/{}/{}/pulls/{}/artifacts/{}",)),
        "https://docs.github.com/rest/pulls/artifacts#get-a-pull-request-artifact",
    ),
    (
        published.operations(("PUT /repos/{}/{}/pulls/{}/artifacts/{}",)),
        "https://docs.github.com/rest/pulls/artifacts#create-or-update-a-pull-request-artifact",
    ),
    (
        published.operations(("PATCH /repos/{}/{}/pulls/{}/artifacts/{}",)),
        "https://docs.github.com/rest/pulls/artifacts#update-a-pull-request-artifact",
    ),
    (
        published.operations(("DELETE /repos/{}/{}/pulls/{}/artifacts/{}",)),
        "https://docs.github.com/rest/pulls/artifacts#delete-a-pull-request-artifact",
    ),
    (
        published.operations(("POST /repos/{}/{}/code-scanning/agentic-autofixes",)),
        "https://docs.github.com/rest/code-scanning/code-scanning#send-code-scanning-alerts-to-agentic-autofix",
    ),
    (
        published.operations(("GET /repos/{}/{}/dependabot/updates/{}",)),
        "https://docs.github.com/rest/dependabot/updates#get-a-dependabot-version-update-job",
    ),
    (
        published.operations(("POST /repos/{}/{}/dependabot/updates",)),
        "https://docs.github.com/rest/dependabot/updates#trigger-a-dependabot-version-update",
    ),
    (
        published.operations(("POST /repos/{}/{}/dependabot/updates/multi-ecosystem-groups/{}",)),
        "https://docs.github.com/rest/dependabot/updates#trigger-dependabot-version-updates-for-a-multi-ecosystem-group",
    ),
)
#: The one of those whose body real reads ahead of the 404 (:func:`_a_repository_update_refusal`).
_REPOSITORY_UPDATE = published.operations(("PATCH /repos/{}/{}",))
#: The secret-scanning custom-pattern operations, each answered for a credential that resolves
#: with the 404 a repository or an organization without GitHub Advanced Security gets, with the
#: operation's own `documentation_url`, the version echo and the five `x-ratelimit-*`, counted
#: (:func:`refuse_an_unserved_operation`). Measured against api.github.com on 2026-12-10 on a
#: public repository and its organization with a token carrying `repo` and `read:org`; each
#: `documentation_url` is the operation's `externalDocs` in the vendor's published description
#: (`github/rest-api-description`, `secret-scanning`). Re-measured there on 2026-12-29 on a public
#: repository and its organization: the two lists and the dry-run read carried the echo and the
#: five and moved `x-ratelimit-used` by one, and a path beside them that is no operation answered
#: the plain 404 `Not Found`. On a repository and an organization that do not exist, each of the
#: fourteen was the 404 `Not Found` with its own `documentation_url` and the echo that day.
_CUSTOM_PATTERN_OPERATIONS = (
    (
        published.operations(("GET /repos/{}/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#list-repository-custom-patterns",
    ),
    (
        published.operations(("POST /repos/{}/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-create-repository-custom-patterns",
    ),
    (
        published.operations(("DELETE /repos/{}/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-delete-repository-custom-patterns",
    ),
    (
        published.operations(("GET /repos/{}/{}/secret-scanning/custom-patterns/dry-runs/{}",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#get-bulk-dry-run-status-for-repository-custom-patterns",
    ),
    (
        published.operations(("DELETE /repos/{}/{}/secret-scanning/custom-patterns/dry-runs/{}",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#cancel-bulk-dry-run-for-repository-custom-patterns",
    ),
    (
        published.operations(("POST /repos/{}/{}/secret-scanning/custom-patterns/dry-runs",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-dry-run-repository-custom-patterns",
    ),
    (
        published.operations(("PATCH /repos/{}/{}/secret-scanning/custom-patterns/{}",)),
        "Feature not available in this repository.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#update-a-repository-custom-pattern",
    ),
    (
        published.operations(("GET /orgs/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#list-organization-custom-patterns",
    ),
    (
        published.operations(("POST /orgs/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-create-organization-custom-patterns",
    ),
    (
        published.operations(("DELETE /orgs/{}/secret-scanning/custom-patterns",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-delete-organization-custom-patterns",
    ),
    (
        published.operations(("GET /orgs/{}/secret-scanning/custom-patterns/dry-runs/{}",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#get-bulk-dry-run-status-for-organization-custom-patterns",
    ),
    (
        published.operations(("DELETE /orgs/{}/secret-scanning/custom-patterns/dry-runs/{}",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#cancel-bulk-dry-run-for-organization-custom-patterns",
    ),
    (
        published.operations(("POST /orgs/{}/secret-scanning/custom-patterns/dry-runs",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#bulk-dry-run-organization-custom-patterns",
    ),
    (
        published.operations(("PATCH /orgs/{}/secret-scanning/custom-patterns/{}",)),
        "Feature not available in this organization.",
        "https://docs.github.com/rest/secret-scanning/custom-patterns"
        "#update-an-organization-custom-pattern",
    ),
)
#: The operations real answers a caller who sends no credential with the operation's own refusal,
#: its status and `documentation_url`, when the last segment of the path is spelled with an escape
#: (:func:`_an_escaped_operation_refusal`).
_ESCAPED_LAST_SEGMENT_REFUSED_AS_THE_OPERATION = {
    "GET /gists/starred": (401, "https://docs.github.com/rest/gists/gists#list-starred-gists"),
    "GET /user/blocks": (
        401,
        "https://docs.github.com/rest/users/blocking#list-users-blocked-by-the-authenticated-user",
    ),
    "GET /user/codespaces": (
        401,
        "https://docs.github.com/rest/codespaces/codespaces#list-codespaces-for-the-authenticated-user",
    ),
    "GET /user/emails": (
        401,
        "https://docs.github.com/rest/users/emails#list-email-addresses-for-the-authenticated-user",
    ),
    "GET /user/followers": (
        401,
        "https://docs.github.com/rest/users/followers#list-followers-of-the-authenticated-user",
    ),
    "GET /user/following": (
        401,
        "https://docs.github.com/rest/users/followers#list-the-people-the-authenticated-user-follows",
    ),
    "GET /user/gpg_keys": (
        401,
        "https://docs.github.com/rest/users/gpg-keys#list-gpg-keys-for-the-authenticated-user",
    ),
    "GET /user/installations": (
        401,
        "https://docs.github.com/rest/apps/installations#list-app-installations-accessible-to-the-user-access-token",
    ),
    "GET /user/interaction-limits": (
        401,
        "https://docs.github.com/rest/interactions/user#get-interaction-restrictions-for-your-public-repositories",
    ),
    "GET /user/issues": (
        404,
        "https://docs.github.com/rest/issues/issues#list-user-account-issues-assigned-to-the-authenticated-user",
    ),
    "GET /user/keys": (
        401,
        "https://docs.github.com/rest/users/keys#list-public-ssh-keys-for-the-authenticated-user",
    ),
    "GET /user/marketplace_purchases": (
        401,
        "https://docs.github.com/rest/apps/marketplace#list-subscriptions-for-the-authenticated-user",
    ),
    "GET /user/migrations": (
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    "GET /user/orgs": (
        401,
        "https://docs.github.com/rest/orgs/orgs#list-organizations-for-the-authenticated-user",
    ),
    "GET /user/packages": (
        401,
        "https://docs.github.com/rest/packages/packages#list-packages-for-the-authenticated-users-namespace",
    ),
    "GET /user/public_emails": (
        401,
        "https://docs.github.com/rest/users/emails#list-public-email-addresses-for-the-authenticated-user",
    ),
    "GET /user/repository_invitations": (
        401,
        "https://docs.github.com/rest/collaborators/invitations#list-repository-invitations-for-the-authenticated-user",
    ),
    "GET /user/social_accounts": (
        401,
        "https://docs.github.com/rest/users/social-accounts#list-social-accounts-for-the-authenticated-user",
    ),
    "GET /user/ssh_signing_keys": (
        401,
        "https://docs.github.com/rest/users/ssh-signing-keys#list-ssh-signing-keys-for-the-authenticated-user",
    ),
    "GET /user/starred": (
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    "GET /user/subscriptions": (
        401,
        "https://docs.github.com/rest/guides/getting-started-with-the-rest-api#authentication",
    ),
    "GET /user/teams": (
        404,
        "https://docs.github.com/rest/teams/teams#list-teams-for-the-authenticated-user",
    ),
}


def _a_repository_update_refusal(raw: bytes) -> str | None:
    """The message of real's 400 for ``raw`` as the body of `PATCH /repos/{owner}/{repo}` from a
    `Basic` value that names no token, or `None` for a body that is a JSON object.

    Measured against api.github.com on 2026-11-18 (UTC) on a repository that does not exist, each
    body sent with `Content-Type: application/json`. No body, `[]`, `null`, `"x"`, an array nested
    1,000 deep, and a space, a tab, a line feed, CR LF, a vertical tab or a form feed alone were
    "Body should be a JSON object". `x`, `{"a":1}x`, `{"a":NaN}` and an object holding the byte
    0xFF in a string were "Problems parsing JSON". `{}`, `  {}  `, an object holding a 5,000-digit
    integer and one holding an array nested 1,000 deep were the 404.
    """
    if not raw.strip():
        return "Body should be a JSON object"
    try:
        body = request_body.parse(raw.decode())
    except (UnicodeDecodeError, request_body.NotJson):
        return "Problems parsing JSON"
    return None if isinstance(body, dict) else "Body should be a JSON object"


#: The unserved reads real was measured serving a caller with no credential
#: (:func:`_a_tab_credential_on_a_read_real_serves_without_one`).
_READS_REAL_SERVES_WITHOUT_A_CREDENTIAL = published.operations(
    (
        "GET /",
        "GET /codes_of_conduct",
        "GET /emojis",
        "GET /events",
        "GET /gists/public",
        "GET /gitignore/templates",
        "GET /licenses",
        "GET /licenses/{}",
        "GET /meta",
        "GET /octocat",
        "GET /users/{}/repos",
        "GET /zen",
        "GET /repos/{}/{}/actions/artifacts",
        "GET /repos/{}/{}/commits",
        "GET /repos/{}/{}/compare/{+}",
        "GET /repos/{}/{}/contributors",
        "GET /repos/{}/{}/git/matching-refs/{+}",
        "GET /repos/{}/{}/labels",
        "GET /repos/{}/{}/languages",
        "GET /repos/{}/{}/releases",
        "GET /repos/{}/{}/rules/branches/{+}",
        "GET /repos/{}/{}/tarball/{+}",
        "GET /repos/{}/{}/zipball/{+}",
    )
)
#: The two of them whose "Bad credentials" leaves `used` where it was.
_ARCHIVE_READS = published.operations(
    ("GET /repos/{}/{}/tarball/{+}", "GET /repos/{}/{}/zipball/{+}")
)
#: The unserved operations real serves a caller with no credential whose "Bad credentials" for
#: a bearer after a tab counts in a window of their own (:func:`_a_tab_credential_counted_apart`).
_UNSERVED_COUNTED_APART = published.operations(
    (
        "POST /markdown",
        "GET /advisories",
        "GET /repos/{}/{}/planning-statuses",
    )
)


def _a_tab_credential_on(request: Request, operations: published.Operations) -> bool:
    """Whether this request carries a `Bearer` or `token` credential after a tab that resolves to
    no one, on an operation of ``operations``."""
    if not auth.github_scheme_then_a_tab(request):
        return False
    if auth.github_scheme(request)[0] not in ("bearer", "token"):
        return False
    if not refused_a_credential(request):
        return False
    path = request.scope["path"].removeprefix("/github")
    return published.includes(operations, request.method, path)


def _a_tab_credential_on_a_read_real_serves_without_one(request: Request) -> bool:
    """Whether :func:`_a_tab_credential_on` holds for this request on a read of
    :data:`_READS_REAL_SERVES_WITHOUT_A_CREDENTIAL`, which real answers "Bad credentials" with the
    five at `limit: 60`.

    Measured against api.github.com, one cache-busted request each. With no `Authorization` on
    2026-11-15 each of those reads was its 200, the archive reads their 302, and on 2026-11-16
    `…/compare/a...b` and `…/compare/a...b/c` were the 404 of the comparison and
    `…/rules/branches/master` and `…/rules/branches/a/b` the 200 `[]`. `Bearer<TAB>nope` was that
    401 on `…/zipball/a`, `…/tarball/a`, `…/git/matching-refs/x`, `/zen` and on `…/zipball/a/b`,
    `…/tarball/a/b` and `…/git/matching-refs/heads/x` on 2026-11-10, on the four compare and rules
    reads on 2026-11-16, and on each of the others on 2026-11-15, where `…/actions/secrets` and
    `…/hooks` answered it "Requires authentication" with none of the five; so was `token<TAB>nope`
    on `/zen`, `…/zipball/a` and `…/languages` (2026-11-15) and on `…/compare/a...b` and
    `…/rules/branches/master` (2026-11-16). On 2026-11-15 each read but the archive reads moved by
    one the `used` a bearer after a tab on `/zen` reads, as each of the four compare and rules reads
    did on 2026-11-16, and the archive reads (:data:`_ARCHIVE_READS`) left it where it was:
    `…/zipball/a` and `…/tarball/a/b`, sent twice each between two `/zen`, each read `used: 29`,
    where the two `/zen` read 29 and 30.

    A bearer after a tab that resolves, `Basic<TAB>!!!!` and `Digest x` keep the 401 for a header
    that carries no credential: real answered each where it was sent with the read's own answer,
    which Backlot cannot give on these reads. On 2026-11-15 the bearer that resolves was the 200 of
    `/zen` and `…/languages` at `limit: 60` and the 302 of `…/zipball/a` at the token's
    `limit: 5000`, and `Basic<TAB>!!!!` the answer of each of the three at `limit: 60`; on
    2026-11-10 `Digest x` was the 302 of the archive reads and the 200 of the matching-refs read.
    """
    return _a_tab_credential_on(request, _READS_REAL_SERVES_WITHOUT_A_CREDENTIAL)


def _a_tab_credential_counted_apart(request: Request) -> bool:
    """Whether :func:`_a_tab_credential_on` holds for this request on an operation of
    :data:`_UNSERVED_COUNTED_APART`, which real answers "Bad credentials" with the five at
    `limit: 60` and counts in a window apart from the one a bearer after a tab counts in on the
    reads of :data:`_READS_REAL_SERVES_WITHOUT_A_CREDENTIAL`.

    Measured against api.github.com, one connection and a cache-buster per request. On 2026-11-15
    `Bearer<TAB>nope` on the three read `used` 3 to 7 at one `x-ratelimit-reset`, where
    `GET /zen` with the same header, sent around them, read 31 to 43 at another; on 2026-11-17,
    three rounds each, so did `token<TAB>nope` and `Bearer<TAB>nope` pinned to `1999-01-01`, with
    no echo. With no `Authorization`, `POST /markdown` was its 200, `GET /advisories` its 200 list
    and `GET /repos/{owner}/{repo}/planning-statuses` its 404.
    """
    return _a_tab_credential_on(request, _UNSERVED_COUNTED_APART)


#: The five search endpoints GitHub publishes that Backlot does not serve
#: (:func:`_an_unserved_search_refusal`).
_UNSERVED_SEARCHES = frozenset(
    {
        "/search/commits",
        "/search/labels",
        "/search/repositories",
        "/search/topics",
        "/search/users",
    }
)


def _an_unserved_search_refusal(request: Request) -> HTTPException | None:
    """Real's 422 for a missing or blank `q` on the five searches Backlot does not serve, or a
    missing or blank `repository_id` on `/search/labels`, a value being blank when
    :func:`backlot.odata.strip_blanks` leaves nothing of it.

    Measured against api.github.com on 2026-10-31 and 2026-11-21 (UTC), each request on its own
    cache-busted URL. On `/search/commits`, `/search/labels`, `/search/repositories`,
    `/search/topics` and `/search/users`, a missing or blank `q` (`no q`, `q=`, `q=%20`) answered
    :func:`_search_validation_failed`'s 422 with the version echo and the five `x-ratelimit-*`
    counted in `search` (`limit: 10` for no `Authorization`, `Digest x`, `nope`, an empty value,
    `Basic eDp5` and `Basic<TAB>!!!!`; `limit: 30` for a token), and `400 Bad Request` when pinned
    to `1999-01-01`; `Bearer nope` and a token-shaped `Basic` value answered `401 Bad credentials`
    with neither echo nor rate-limit headers, and `Bearer<TAB>nope` answered `401 Bad credentials`
    with no echo and the five counted in `search`. On `/search/labels` with a non-blank `q`, a
    missing or blank `repository_id` (absent, empty or whitespace) answered `422 Validation Failed`
    with `documentation_url` `#search-labels` under the same credential, version and rate-limit
    rules. On 2026-11-21, each target sent once with no `Authorization`, a `q` of a space, a tab,
    LF, VT, FF, CR, U+0085, U+00A0, U+1680, U+2000, U+2028, U+202F, U+205F or U+3000 was the 422 on
    `/search/repositories`, where U+001C, U+001D, U+001E, U+001F and U+200B were each the search's
    200, as U+001F was on `/search/commits` where U+00A0 was the 422. On `/search/labels`, `q` of
    U+001F was the 422 for the missing `repository_id`, and with `q=x` a `repository_id` of a tab
    or U+00A0 was that 422, where U+001F was the 404 "Not Found".
    """
    path = request.scope["path"].removeprefix("/github")
    if path not in _UNSERVED_SEARCHES:
        return None
    if not odata.strip_blanks(request.query_params.get("q", "")):
        return _search_validation_failed("q")
    if path == "/search/labels" and not odata.strip_blanks(
        request.query_params.get("repository_id", "")
    ):
        exc = HTTPException(status_code=422, detail="Validation Failed")
        exc.github_body = {
            "message": "Validation Failed",
            "documentation_url": "https://docs.github.com/rest/search/search#search-labels",
            "status": "422",
        }
        return exc
    return None


def _an_escaped_operation_refusal(request: Request) -> HTTPException | None:
    """The refusal of the operation of :data:`_ESCAPED_LAST_SEGMENT_REFUSED_AS_THE_OPERATION` this
    request names with an escape in the last segment of its path and nowhere else, or `None`.

    Measured against api.github.com on 2026-11-21 and 2026-11-23 (UTC). With no `Authorization`,
    each operation of the table with an escape in its last segment (`GET /user/k%65ys`,
    `/user/%6Beys`, `/user/gpg%5Fkeys`, `/gists/st%61rred`, `/user/em%61ils`, `/user/team%73` and
    the rest) was answered with the table's status and `documentation_url`, on `core` with the
    version echo, where `/user/keys`, `/user/teams` and `/user/issues` were the 401 with
    `https://docs.github.com/rest` and no echo. An empty `Authorization`, `Digest x` and
    `Basic eDp5` drew the same answer on `/user/k%65ys`, and `Bearer nope` drew "Bad credentials".
    Pinned to `2026-03-10`, `/user/%6beys` echoed `2026-03-10`; pinned to `1999-01-01`,
    `/user/k%65ys` was the version's 400 with no `Authorization`, with `Digest x` and with
    `Basic eDp5`. An escape in an earlier segment (`/%75ser/keys`, `/%67ists/starred`,
    `/user/k%65ys/1`), a trailing slash after one (`/user/k%65ys/`), a path of one or three
    segments (`/notification%73`, `/gist%73`, `/us%65r`, `/user/memberships/org%73`,
    `/user/docker/conflict%73`) and `POST /user/k%65ys` were the 404 with no echo, and
    `GET /user/keys/%31` the 401 with no echo.
    """
    path = request.scope["path"].removeprefix("/github")
    sent = (request.scope.get("raw_path") or b"").decode("latin-1").removeprefix("/github")
    if sent == path or sent.rpartition("/")[0] != path.rpartition("/")[0]:
        return None
    refusal = _ESCAPED_LAST_SEGMENT_REFUSED_AS_THE_OPERATION.get(f"{request.method} {path}")
    if refusal is None:
        return None
    status, documentation_url = refusal
    message = "Requires authentication" if status == 401 else "Not Found"
    exc = HTTPException(status_code=status, detail=message)
    exc.github_body = {
        "message": message,
        "documentation_url": documentation_url,
        "status": str(status),
    }
    return exc


async def refuse_an_unserved_operation(request: Request) -> None:
    """Refuse a request whose method and path are an operation of :data:`_PUBLISHED_NOT_SERVED` or
    :data:`_ROUTED_UNPUBLISHED` as real refuses it before running it: no `Authorization` header, or
    one that carries no credential (:func:`_a_header_without_a_credential`), then a credential that
    does not resolve, then a version real does not have, then a `Basic` value that names no token.
    A request none of those refuse goes on to the router's own 404 or 405, an operation Backlot
    cannot run, but for an operation of :data:`_CUSTOM_PATTERN_OPERATIONS`, which is the 404 a
    repository or an organization without GitHub Advanced Security gets, or `Not Found` where the
    caller sees no such repository or organization (:func:`_names_one_the_caller_sees`). With no
    credential, an escape in the last segment of an operation of
    :data:`_ESCAPED_LAST_SEGMENT_REFUSED_AS_THE_OPERATION` is that operation's own refusal after the
    version, with the echo (:func:`_an_escaped_operation_refusal`).

    Measured against api.github.com on 2026-10-14, one cache-busted request each. With
    `Bearer nope`, every operation the baseline lists answered "Bad credentials", but the
    spellings :data:`_NOT_ROUTED` and :data:`_ROUTED_AS` leave out, with each `{}` past the owner
    and the repository sent as `1` and again as `x`. With no `Authorization` header, 31 of a sample
    of 42 answered "Requires authentication", and the four of them sent pinned to `1999-01-01` were
    the 401 rather than the version's 400: `PATCH /repos/{owner}/{repo}`, `POST /user/gpg_keys`,
    `GET /user/packages` and `GET /gists/starred`. Ten of the 42 real answered without asking for a
    credential, 200, 404 or 422 (`GET /zen`, `GET /users/{username}/repos` and `POST /markdown`
    among them), and the remaining one, `POST …/releases/{}/assets`, was the 404 :data:`_NOT_ROUTED`
    keeps out; here no credential is :func:`_require`'s 401 on those ten too, as it is on every
    served route but `/rate_limit`.

    Of the 31, only `DELETE /installation/token` carried the version echo, and only a `GET` or a
    `POST` carried the five `x-ratelimit-*` and counted: `PATCH`, `PUT` and `DELETE` were refused
    with neither and moved no window, but `DELETE /installation/token`, which carried the five at
    `used: 0`. On 2026-10-16, 2026-10-18 and 2026-10-19, each request on its own cache-busted URL
    from one address with no token, that one delete was answered as a served route answers a caller
    with no credential, header by header as ``GET /user/repos`` is here: no `Authorization`, an
    empty one, `Digest x` and a `Basic` value naming no token were the 401 "Requires authentication"
    with the version echo (`2026-03-10` when pinned to it) and the five; any of them pinned to
    `1999-01-01` the version's 400 with the five; `Bearer nope` and `token nope` the 401 "Bad
    credentials" with neither, and `Bearer<tab>x` that 401 with the five. None of them moved `used`
    (:func:`refused_an_unserved_operation_reported`). Every other operation here carries no echo,
    and the methods split as real's did; ``backlot.main`` asks
    :func:`refused_an_unserved_operation` for the echo and
    :func:`refused_an_unserved_operation_uncounted` for the headers. With a token, real's answers to
    `GET /user/packages` and `GET /gists/starred` carried the echo, and so does the router's 404 or
    405 here.

    An `Authorization` header that carries no credential is the same 401 with neither, whatever the
    method and ahead of the version: measured on 2026-10-16 on the 43 operations of a sample of 51
    that asked for a credential, `Digest x`, `nope`, `Bearer<TAB>nope` and `Basic<TAB>!!!!` were
    each "Requires authentication" with none of the five and no echo, and so was a bearer that
    resolves after a tab, on the 18 `GET`s among them, which served it after a space. On the reads
    of :data:`_READS_REAL_SERVES_WITHOUT_A_CREDENTIAL` a bearer after a tab that resolves to no one
    is "Bad credentials" instead (:func:`_a_tab_credential_on_a_read_real_serves_without_one`), and
    so it is on the operations of :data:`_UNSERVED_COUNTED_APART`, which real serves without a
    credential too, counted in a window of their own (:func:`_a_tab_credential_counted_apart`). On
    the eight operations the tests send, each pinned to `1999-01-01`, so was an empty
    `Authorization`.

    A `Basic` value that names no token, on a repository or organization that does not exist (which
    real answers as one the caller cannot see), was answered on the first seven operations of
    :data:`_BASIC_NO_TOKEN_NOT_FOUND` with the 404 "Not Found" and the operation's own
    `documentation_url`, and on `PATCH /repos/{owner}/{repo}` with the 400 of
    :func:`_a_repository_update_refusal` ahead of it, each with the echo and the five and each
    moving `x-ratelimit-used` by one (api.github.com, `Basic eDp5`, 2026-11-18 UTC). The other nine
    answered `Basic Zm9vOmJhcg==` there with the same 404, the writes among them with no body, `[]`
    and `x` alike, each with the echo and the five and each counted (2026-12-16). On a public
    repository real answered `DELETE /repos/{owner}/{repo}` with the 403 "Must have admin rights to
    Repository.", `POST …/forks` with the 401 "You must be logged in to do that." and
    `GET …/actions/artifacts/{artifact_id}/zip` with the 403 "You must have the actions scope to
    download artifacts." (2026-10-26), and `GET …/dependabot/updates/{update_job_id}` with the 401
    "Requires authentication" (2026-12-16); here every repository is answered as one the caller
    cannot see, as the served routes answer this caller as if every repository needed a credential.
    On `DELETE /user/keys/1`, `POST /user/gpg_keys`, `GET /user/packages` and `GET /gists/starred`
    real's answer was the 401 "Requires authentication" (2026-10-26); on those four and on each
    operation not measured, it is :func:`_require`'s 401 after the version, carrying both.

    A `Basic` value holding a token in one of real's shapes (``backlot.auth._GITHUB_TOKEN_SHAPE``)
    that resolves to no one is "Bad credentials" with neither the echo nor the five, ahead of the
    version: on 2026-10-25 the base64 of `x:ghp_<36 A>`, with and without `1999-01-01`, was that 401
    on ten operations, `DELETE /installation/token` and `PATCH /repos/{owner}/{repo}` among them.

    On an agent path no version is read (:func:`honours_api_version`), so
    :func:`_validate_api_version` does not run here on one, and the 404 the router answers for a
    token carries no echo, nor does :func:`_require`'s 401 for a `Basic` value that names no token.

    On the five searches of :data:`_UNSERVED_SEARCHES`, :func:`_an_unserved_search_refusal`'s 422
    comes after a credential that does not resolve and a version real does not have, and ahead of
    :func:`_require`.
    """
    if not is_an_unserved_operation(request.method, request.scope["path"]):
        return
    if request.scope["path"] == "/github/zen" and _unwritable_accept(request) is not None:
        await _validate_bad_credential(request)
        await _validate_accept(request)
    if _deletes_the_installation_token(request):
        request.state.github_unserved_refusal = "reported"
        await _validate_bad_credential(request)
        await _validate_api_version(request)
        _require(request)
        del request.state.github_unserved_refusal
        return
    search_refusal = _an_unserved_search_refusal(request)
    if search_refusal is not None:
        await _validate_bad_credential(request)
        await _validate_api_version(request)
        raise search_refusal
    escaped = _an_escaped_operation_refusal(request)
    if "authorization" not in request.headers:
        if escaped is not None:
            await _validate_api_version(request)
            raise escaped
        request.state.github_unserved_refusal = (
            "uncounted" if request.method in _UNCOUNTED_METHODS else "counted"
        )
        raise HTTPException(status_code=401, detail="Requires authentication")
    tab_credential = _a_tab_credential_on_a_read_real_serves_without_one(
        request
    ) or _a_tab_credential_counted_apart(request)
    if _a_header_without_a_credential(request) and not tab_credential:
        if escaped is not None:
            await _validate_api_version(request)
            raise escaped
        request.state.github_unserved_refusal = "uncounted"
        raise HTTPException(status_code=401, detail="Requires authentication")
    if tab_credential and published.includes(
        _ARCHIVE_READS, request.method, request.scope["path"].removeprefix("/github")
    ):
        request.state.github_unserved_refusal = "reported"
    await _validate_bad_credential(request)
    await _validate_api_version(request)
    if auth.github_scheme(request)[0] == "basic" and auth.github_credential(request) is None:
        if escaped is not None:
            raise escaped
        path = request.scope["path"].removeprefix("/github")
        documentation_url = next(
            (
                docs
                for operations, docs in _BASIC_NO_TOKEN_NOT_FOUND
                if published.includes(operations, request.method, path)
            ),
            None,
        )
        if documentation_url is not None:
            message = None
            if published.includes(_REPOSITORY_UPDATE, request.method, path):
                message = _a_repository_update_refusal(await request.body())
            status, message = (404, "Not Found") if message is None else (400, message)
            exc = HTTPException(status_code=status, detail=message)
            exc.github_body = {
                "message": message,
                "documentation_url": documentation_url,
                "status": str(status),
            }
            raise exc
    caller = _require(request)
    path = request.scope["path"].removeprefix("/github")
    for operations, message, documentation_url in _CUSTOM_PATTERN_OPERATIONS:
        if published.includes(operations, request.method, path):
            if not _names_one_the_caller_sees(request, caller, path):
                message = "Not Found"
            exc = HTTPException(status_code=404, detail=message)
            exc.github_body = {
                "message": message,
                "documentation_url": documentation_url,
                "status": "404",
            }
            raise exc


def _names_one_the_caller_sees(request: Request, caller: Caller, path: str) -> bool:
    """Whether ``path``, an operation under `/orgs/{org}` or `/repos/{owner}/{repo}`, names the
    organization served here and, under `/repos`, a repository of it the caller can see
    (:func:`_repo_visible`), in any case, as :func:`_validate_path_owner` and
    :func:`_canonical_path_repo` read a served route's."""
    _, collection, owner, name, *_ = path.split("/")
    if owner.lower() != _org(request).lower():
        return False
    if collection == "orgs":
        return True
    conn = auth.conn(request)
    repo = store.container_spelling(conn, "github", name)
    return repo is not None and _repo_visible(conn, repo, auth.visible_ids(request, caller))


#: The served routes real refuses a caller with no credential on ahead of everything else, as it
#: refuses an unserved operation (see :func:`_refuse_an_anonymous_caller`).
_REFUSE_AN_ANONYMOUS_CALLER_FIRST = frozenset(
    {
        "/github/orgs/{org}/teams",
        "/github/repos/{owner}/{repo}/collaborators",
        "/github/repos/{owner}/{repo}/teams",
        "/github/repos/{owner}/{repo}/branches/{branch:path}/protection",
        CODE_SEARCH_PATH,
    }
)
#: Of those, the ones whose answer to a `Basic` value that names no token is their 404.
_NOT_FOUND_FOR_A_BASIC_VALUE_WITHOUT_A_TOKEN = frozenset(
    {
        "/github/repos/{owner}/{repo}/teams",
        "/github/repos/{owner}/{repo}/branches/{branch:path}/protection",
    }
)


async def _refuse_an_anonymous_caller(request: Request) -> None:
    """Refuse a caller with no credential on a route of :data:`_REFUSE_AN_ANONYMOUS_CALLER_FIRST`
    as :func:`refuse_an_unserved_operation` refuses one on a `GET` it does not serve: ahead of the
    version and of the owner, repository or branch the path names, with no version echo.

    Measured against api.github.com with no token on 2026-10-18 and 2026-10-21, each request on its
    own cache-busted URL, on `psf`, `psf/requests` and its `main` branch. On `/orgs/{org}/teams`,
    `/repos/{owner}/{repo}/collaborators`, `/repos/{owner}/{repo}/teams`,
    `/repos/{owner}/{repo}/branches/{branch}/protection` and `/search/code`, no `Authorization` was
    the 401 "Requires authentication" with the five `x-ratelimit-*` and no
    `X-GitHub-Api-Version-Selected`, with no version or `1999-01-01`, and on the first four with
    `2022-11-28` too and ahead of an organization, a repository and a branch that do not exist.
    `Foo bar` with or without `1999-01-01`, and `Digest x` and `Bearer<TAB>nope` pinned to it, were
    that 401 without the five on each, where `token` with no value was `Bad credentials` without the
    five (:func:`_validate_bad_credential`), and so was `Basic` and the base64 of `x:ghp_<36 A>` on
    each, with or without `1999-01-01` (2026-10-25). A `Basic` value naming no token (`Basic eDp5`)
    was the version's 400 pinned to `1999-01-01` on the first four, and otherwise each route's own
    answer with the echo and the five: the 401 on the first two, and the 404 on a repository's teams
    and a branch's protection (:data:`_NOT_FOUND_FOR_A_BASIC_VALUE_WITHOUT_A_TOKEN`). `Basic` and
    the base64 of `x:<40 a>` or of `x:GHP_<36 A>` was `Bad credentials` with the five and no echo
    on each of the five, with or without `1999-01-01` (2026-10-26).
    """
    route = getattr(request.scope.get("route"), "path", None)
    if route not in _REFUSE_AN_ANONYMOUS_CALLER_FIRST:
        return
    if "authorization" not in request.headers:
        request.state.github_unserved_refusal = "counted"
        raise HTTPException(status_code=401, detail="Requires authentication")
    if _a_header_without_a_credential(request):
        request.state.github_unserved_refusal = "uncounted"
        raise HTTPException(status_code=401, detail="Requires authentication")
    if (
        route in _NOT_FOUND_FOR_A_BASIC_VALUE_WITHOUT_A_TOKEN
        and auth.github_credential(request) is None
    ):
        await _validate_api_version(request)
        raise HTTPException(status_code=404, detail="Not Found")


def refuses_an_anonymous_caller_first(request: Request, route: str) -> bool:
    """Whether :func:`_refuse_an_anonymous_caller` refuses this request on ``route``, the path of
    the route that serves it, with the 401 "Requires authentication"."""
    return route in _REFUSE_AN_ANONYMOUS_CALLER_FIRST and (
        "authorization" not in request.headers or _a_header_without_a_credential(request)
    )


#: The methods whose 401 for no credential at all, on an unserved operation, carries none of the
#: five `x-ratelimit-*` (see :func:`refuse_an_unserved_operation`).
_UNCOUNTED_METHODS = frozenset({"PATCH", "PUT", "DELETE"})


def _a_header_without_a_credential(request: Request) -> bool:
    """Whether the request carries an `Authorization` header that real reads no credential from on
    an unserved operation: one ``auth.github_scheme_then_a_tab`` holds for, whatever it names, or
    one ``auth.github_credential`` reads as no credential, but a `Basic` value."""
    if "authorization" not in request.headers:
        return False
    if auth.github_scheme_then_a_tab(request):
        return True
    scheme, _ = auth.github_scheme(request)
    return auth.github_credential(request) is None and scheme != "basic"


def is_an_unserved_operation(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` is in :data:`_PUBLISHED_NOT_SERVED` or
    :data:`_ROUTED_UNPUBLISHED`. The path is the scope's, decoded but whole, not
    ``request.url.path`` (``backlot.main._REPARSED``), which would take `/zen%23` for `/zen`, where
    real answered `GET /zen%23` and `POST …/forks%23` with the 404 on 2026-10-14."""
    path = path.removeprefix("/github")
    return published.includes(_PUBLISHED_NOT_SERVED, method, path) or published.includes(
        _ROUTED_UNPUBLISHED, method, path
    )


#: The operations of :data:`_PUBLISHED_NOT_SERVED` and :data:`_ROUTED_UNPUBLISHED` as patterns
#: that match a spelling in another case, for
#: :func:`is_an_unserved_operation_spelt_in_another_case`. The patterns spell a literal such as
#: `projectsV2` in its own case, so matching a lowered path against them would miss it.
_UNPUBLISHED_OPERATIONS_ANY_CASE = tuple(
    (verb, re.compile(pattern.pattern, re.IGNORECASE))
    for operations in (_PUBLISHED_NOT_SERVED, _ROUTED_UNPUBLISHED)
    for verb, pattern in operations
)


def is_an_unserved_operation_spelt_in_another_case(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` is an operation GitHub publishes and no route
    here serves, spelled in another case: the same operation :func:`is_an_unserved_operation`
    names, with the letters of the segments it spells out read without regard to case."""
    path = path.removeprefix("/github")
    return any(
        verb == method and pattern.fullmatch(path)
        for verb, pattern in _UNPUBLISHED_OPERATIONS_ANY_CASE
    )


def _an_automations_operation_spelt_in_another_case(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` is one of :data:`_AUTOMATIONS_OPERATIONS`
    spelled in another case: the path as sent, lowered as :data:`_ASCII_LOWER` lowers it, is one
    of them, and the sent spelling differs from it. A spelling that folds a letter real does not
    fold is not one: the lowered path still holds it, so it matches no operation. Only a `GET` is
    one: with a token, `POST /AGENTS/automations` was the JSON 404 with none of the five
    `x-ratelimit-*` (api.github.com, 2026-11-22)."""
    lowered = path.removeprefix("/github").translate(_ASCII_LOWER)
    return path.removeprefix("/github") != lowered and published.includes(
        _AUTOMATIONS_OPERATIONS, method, lowered
    )


#: Lower the ASCII letters of a path and nothing else, so a spelling that folds a letter real does
#: not fold (a KELVIN SIGN, a LONG S) is not read as the operation it only resembles.
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

#: The unserved operations real serves a caller with no credential, read by
#: :func:`_served_without_a_credential_spelt_in_another_case`.
_SERVED_WITHOUT_A_CREDENTIAL = (
    *_READS_REAL_SERVES_WITHOUT_A_CREDENTIAL,
    *_UNSERVED_COUNTED_APART,
    *published.operations(
        (
            "GET /user/{}",
            "GET /users/{}",
            *(f"GET {path}" for path in sorted(_UNSERVED_SEARCHES)),
        )
    ),
)


def _placeholders_in(pattern: re.Pattern[str]) -> int:
    """How many placeholders (``published``'s `{}` and `{+}`) an operation's path ``pattern``
    holds."""
    return pattern.pattern.count("[^/]+") + pattern.pattern.count(".+")


def _served_without_a_credential_spelt_in_another_case(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` names an operation of
    :data:`_SERVED_WITHOUT_A_CREDENTIAL` spelled in another case. Of the operations
    :func:`is_an_unserved_operation_spelt_in_another_case` reads the path as, the one with the
    fewest placeholders is the one it names."""
    path = path.removeprefix("/github")
    named = [
        _placeholders_in(pattern)
        for verb, pattern in _UNPUBLISHED_OPERATIONS_ANY_CASE
        if verb == method and pattern.fullmatch(path)
    ]
    if not named:
        return False
    lowered = path.translate(_ASCII_LOWER)
    return any(
        verb == method and pattern.fullmatch(lowered) and _placeholders_in(pattern) <= min(named)
        for verb, pattern in _SERVED_WITHOUT_A_CREDENTIAL
    )


async def refuse_a_credential_on_a_github_route_spelt_in_another_case(
    request: Request,
) -> Response | None:
    """Refuse a credential on a spelling in another case as real refuses it on the spelling as
    published, ahead of the router's 404: on an operation GitHub publishes and no route here
    serves, the whole of :func:`refuse_an_unserved_operation`'s refusal — "Requires
    authentication" with no credential, "Bad credentials" for one that does not resolve — and on
    a spelling of a route, the bad credential's 401 alone (:func:`_validate_bad_credential`). A
    spelling :func:`_served_without_a_credential_spelt_in_another_case` holds for is answered as a
    spelling of a route. With no credential, a spelling answered as a route's keeps the router's
    404, and with a credential that resolves, any spelling does.

    Measured against api.github.com on 2026-11-21 (UTC), each request sent once: with `Bearer nope`,
    `/ZEN`, `/RATE_LIMIT`, `/USER/keys`, `/User/Repos`, `/SEARCH/users` and `/Search/Labels?q=x`
    were each the 401 "Bad credentials" with no `x-ratelimit-resource` and no version echo, where
    `/nosuchroute-n` was the 404; with no `Authorization`, `/USER/keys`, `/User/Keys`,
    `/NOTIFICATIONS`, `/repos/psf/requests/HOOKS`, `/REPOS/psf/requests/hooks`,
    `/REPOS/psf/requests/HOOKS`, `/REPOS/psf/requests%00/hooks`, `/repositories/1362490/HOOKS` and a
    `HEAD` of `/USER/keys` were each the 401 "Requires authentication" on `core` with no echo, where
    `/USER/repos`, `/User/Repos`, `/RATE_LIMIT`, a `HEAD` of `/USER/repos`, `/SEARCH/users`,
    `/SEARCH/users?q=x`, `/search/USERS`, `/SEARCH/commits`, `/Search/Repositories?q=x`,
    `/search/TOPICS` and `/Search/Labels?q=x` were the 404 on `core` with the echo, as were `/ZEN`,
    `/GISTS/public`, `/USERS/octocat`, `/USER/583231`, `/USER/k%65ys`, `POST /MARKDOWN` and a
    spelling in another case of each other operation of :data:`_SERVED_WITHOUT_A_CREDENTIAL` but
    `GET /`, which has no letter, such as `/EMOJIS` and `/repos/psf/requests/LABELS`; and
    `PATCH /REPOS/psf/zz-probe-9876` with a token that resolves was the 404 on `core` with the echo.
    A path under `/agents/` is not refused here, except a spelling in another case of an
    `/agents/automations` operation: its credential is refused as on the spelling as published, and
    a credential that resolves is answered the agents backend's own text `404 page not found`, which
    the caller returns rather than passing on to the router. With no `Authorization`,
    `/AGENTS/automations` and `/agents/AUTOMATIONS` were each the 401 "Requires authentication" on
    `core` with no version echo, as `/agents/automations` was (measured against api.github.com on
    2026-11-21 between 20:29 and 20:34 UTC). On 2026-11-22 `/AGENTS/automations/6` and
    `/agents/automations/8/TASKS` were that 401 too, and with `Bearer nope`, `/AGENTS/automations`,
    `/AGENTS/automations/7` and `/agents/automations/8/TASKS` were each the 401 "Bad credentials"
    with neither the five `x-ratelimit-*` nor the echo.

    The operation is named on the path as sent, which real routes: an escape in a segment an
    operation spells out is not that segment. It is refused on that path as :data:`_ASCII_LOWER`
    lowers it.
    """
    path = request.scope["path"]
    sent = (request.scope.get("raw_path") or path.encode()).decode("latin-1")
    if _an_agent_path(path):
        if _an_automations_operation_spelt_in_another_case(request.method, sent):
            request.scope["path"] = sent.translate(_ASCII_LOWER)
            try:
                await refuse_an_unserved_operation(request)
            finally:
                request.scope["path"] = path
            request.state.github_agents_backend = True
            return PlainTextResponse("404 page not found\n", status_code=404)
        return None
    if not _served_without_a_credential_spelt_in_another_case(
        request.method, sent
    ) and is_an_unserved_operation_spelt_in_another_case(request.method, sent):
        request.scope["path"] = sent.translate(_ASCII_LOWER)
        try:
            await refuse_an_unserved_operation(request)
        finally:
            request.scope["path"] = path
        return
    await _validate_bad_credential(request)


#: The operations of :data:`_PUBLISHED_NOT_SERVED` that real reads the name of before it asks for a
#: credential: a `%00` in a name is its empty 400 for a caller with no credential
#: (:func:`asks_for_a_credential_before_a_name`), where the others it asked a credential of first.
_NAME_READ_BEFORE_A_CREDENTIAL = published.operations(
    ("GET /users/{}", "GET /users/{}/repos", "GET /repos/{}/{}/planning-statuses")
)


def asks_for_a_credential_before_a_name(request: Request) -> bool:
    """Whether an operation of :func:`is_an_unserved_operation` refuses this request for its
    credential ahead of a `%00` in a name: it carries no `Authorization` header, or one that carries
    no credential (:func:`_a_header_without_a_credential`), and the operation is not one of
    :data:`_NAME_READ_BEFORE_A_CREDENTIAL`. A token that resolves and a `Basic` value that names no
    token are read on to the name.

    Measured against api.github.com on 2026-11-07 (UTC), each request on a URL of its own. With no
    credential, `GET /users/octocat%00` and `GET /users/octocat%00/repos` were the empty 400, where
    `DELETE /repos/octocat/Hello-World%00` and a Dependabot alert,
    `GET /repos/octocat/Hello-World/dependabot/alerts/1%00`, were the 401
    :func:`refuse_an_unserved_operation` gives them, and so was the alert with an `Authorization` of
    `nope` or `Digest x`. With a token the alert was the empty 400 counted in the token's window,
    pinned to `1999-01-01` or not, and so were a workflow run, a deployment and an organization's
    billing usage summary; with `Basic eDp5` the alert was the 400 with none of the five.
    `Bearer nope` on `GET /users/octocat%00` and on the alert was the 401 "Bad credentials". On
    2026-11-15 (UTC) a `%00` in the owner or the repository of `GET …/planning-statuses` was the
    empty 400 with no credential, with `Digest x` and with a token, each counted, and with
    `Basic Zm9vOmJhcg==` with none of the five, and `Bearer nope` the 401 "Bad credentials". The
    path is the scope's, as :func:`is_an_unserved_operation` reads it."""
    path = request.scope["path"].removeprefix("/github")
    if published.includes(_NAME_READ_BEFORE_A_CREDENTIAL, request.method, path):
        return False
    return "authorization" not in request.headers or _a_header_without_a_credential(request)


def _an_agent_path(path: str) -> bool:
    """Whether the path is an `/agents` one, the `/github` prefix aside and `agents` compared
    ignoring ASCII case, as :func:`under_an_agent_family` compares it: the prefix the agent
    families share, and the one real reads no API version on (see :func:`honours_api_version`)."""
    head = path.removeprefix("/github")[: len("/agents/")]
    return head.isascii() and head.lower() == "/agents/"


#: The second segment of the two agent families, as :func:`under_an_agent_family` compares it.
_AGENT_FAMILIES = frozenset({"repos", "tasks"})


def is_an_automation_or_its_tasks(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` is one of :data:`_ROUTED_UNPUBLISHED` as the
    path is spelt: one automation by id or its tasks, whatever the id, `available-tools` and
    `available-triggers` among them."""
    return published.includes(_ROUTED_UNPUBLISHED, method, path.removeprefix("/github"))


def is_an_automations_operation(method: str, path: str) -> bool:
    """Whether ``method`` on the `/github` ``path`` is one of :data:`_AUTOMATIONS_OPERATIONS` as the
    path is spelt."""
    return published.includes(_AUTOMATIONS_OPERATIONS, method, path.removeprefix("/github"))


def answered_by_the_agents_backend(request: Request) -> bool:
    """Whether this request was answered with one of the agents backend's own bodies: the 403 of
    :data:`_COPILOT_PLAN_REQUIRED`, the 404 of :data:`_AGENT_AUTOMATION_NOT_FOUND` or
    :data:`_AGENT_AUTOMATION_TASKS_NOT_FOUND`, or an answer of
    :func:`_an_agent_task_read_answer` — the 200, the 422s and the 404s of :data:`_AGENT_TASK_READS`
    — or :func:`automation_configuration`'s 200 and its :data:`_AGENT_REPOSITORY_NOT_FOUND`, which
    real sends as `application/json` with no charset, or the text `404 page not found`,
    which real sends with no `x-github-media-type` (measured against api.github.com with a token
    that resolves: on 2026-12-08, a `GET` of three agent family paths no operation names and a
    `HEAD` of the first; on 2026-12-09, a `GET` of `/AGENTS/automations`, `/agents/AUTOMATIONS` and
    `/agents/automations/1/TASKS` and a `HEAD` of the first).

    The answer is marked where it is made because its path and status do not tell it from answers
    that carry the charset: real's spent-window 403 on `PATCH /agents/repos/1/1/automations/1`,
    `GET /agents/repos/1/1/tasks/1` and `DELETE /agents/repos/1/1/pulls/1/agent-merge` was
    `application/json; charset=utf-8` (measured against api.github.com on 2026-10-31 with
    `Basic eDp5`), as the 401s the gateway gives the same paths are (2026-10-30). Measured with no
    charset: the 403 on the writes of :data:`_AGENT_TAG_OPERATIONS` and on four paths under
    `/agents/repos` no operation names (2026-12-02), on `POST /agents/tasks` and on `PATCH` and
    `DELETE /agents/tasks/1` (2026-12-03), and each answer :data:`_AGENT_AUTOMATION_OPERATIONS` and
    :data:`_AGENT_MISSION_CONTROL_OPERATIONS` record.
    """
    return getattr(request.state, "github_agents_backend", False)


def under_an_agent_family(path: str) -> bool:
    """Whether the `/github` path is at or under `/agents/repos` or `/agents/tasks`, the two agent
    families real asks a credential on before anything else answers them, published or not: the
    two segments compared ignoring ASCII case, with anything after them, nothing or an empty
    segment included.

    Measured against api.github.com on 2026-10-28 and 2026-10-30, each request on its own
    cache-busted URL, with no credential, `Bearer nope` and a token: `/agents/repos`,
    `/agents/repos/{o}`, `/agents/repos/{o}/`, `/agents/repos/{o}/{r}`, `/agents/repos/{o}/{r}/`,
    `/agents/repos/{o}//nosuch`, `/agents/repos/{o}/{r}/nosuch`, `/agents/tasks/`,
    `/agents/tasks/1/nosuch`, `/Agents/repos/{o}/{r}/nosuch` and `/agents/REPOS/{o}/{r}/nosuch` were
    answered as :func:`refuse_a_credential_on_an_agent_path` answers. With `Bearer nope` and a
    token, `/agents//repos/{o}/{r}/nosuch`, `/agents/reposx/{o}/{r}`, `/agents/repo/{o}/{r}`,
    `/agents/tasksx`, `/agents/nosuchthing`, and `tasks` and `repos` spelt with a KELVIN SIGN and a
    LONG S, were the 404 of a path real does not route, and so were the paths under
    `/agents/automations/` that no operation of the baseline names (see
    :data:`_ROUTED_UNPUBLISHED`'s note).

    The paths an operation of the baseline publishes on a family keep their own refusal
    (:func:`refuse_an_unserved_operation`), but those of :data:`_AGENT_TAG_OPERATIONS` and
    :data:`_AGENT_AUTOMATION_OPERATIONS`; ``backlot.main`` asks this and
    :func:`is_an_unserved_operation` together to draw that line.
    """
    if not path.startswith("/github/"):
        return False
    parts = path.removeprefix("/github").split("/", 3)
    return (
        len(parts) > 2
        and parts[1].isascii()
        and parts[1].lower() == "agents"
        and parts[2].isascii()
        and parts[2].lower() in _AGENT_FAMILIES
    )


#: Real's answer to a write on an agent family path whose token resolves, for an account with no
#: Copilot license (see :func:`refuse_a_credential_on_an_agent_path`).
_COPILOT_PLAN_REQUIRED = (
    b'{"code":"copilot_plan_required","error":"forbidden",'
    b'"message":"This API requires a valid Copilot license."}\n'
)


async def refuse_a_credential_on_an_agent_path(request: Request) -> Response | None:
    """Answer a request whose path :func:`under_an_agent_family` names as real answers it, ahead of
    the router: no `Authorization` header, or one that carries no credential
    (:func:`_a_header_without_a_credential`), is the 401 "Requires authentication"; a credential
    that arrived and did not resolve is the 401 "Bad credentials"
    (:func:`_validate_bad_credential`); a `Basic` value that names no token is :func:`_require`'s
    401, where real answered 403 "API rate limit exceeded" for the caller's address. A token that
    resolves is answered the text `404 page not found` on a `GET`, which a `HEAD` arrives here as,
    but for the empty 404 on one of :data:`_AGENT_TAG_READS`, the 405 on a tag membership
    (:data:`_AGENT_TAG_OPERATIONS`), :data:`_AGENT_AUTOMATION_NOT_FOUND` on one of
    :data:`_AGENT_AUTOMATION_READS` and :data:`_AGENT_AUTOMATION_TASKS_NOT_FOUND` on an automation's
    tasks (:data:`_AGENT_AUTOMATION_TASKS_READ`), the empty task lists, the task-id and
    `pull_number` 422s and the 404s of :data:`_AGENT_TASK_READS`
    (:func:`_an_agent_task_read_answer`), and :data:`_COPILOT_PLAN_REQUIRED` on a `POST`,
    `PUT`, `PATCH` or `DELETE`; a `GET` of :data:`_AGENT_AUTOMATION_CONFIGURATION` goes on to
    :func:`automation_configuration`, and an `OPTIONS` to the router, though real answered it a 204
    with the `access-control-*` headers. No version is read on the way
    (:func:`honours_api_version`).

    Measured against api.github.com on 2026-10-30, each request on its own cache-busted URL, on
    `/agents/repos/{o}/{r}/nosuch`, `/agents/tasks/1/nosuch` and `/agents/repos/{o}/{r}` with each
    of those methods, a token and `Bearer nope`. With no credential the 401 carried the five
    `x-ratelimit-*` and counted on a `GET`, a `HEAD` and a `POST`, and carried none and moved no
    window on a `PUT`, a `PATCH`, a `DELETE` and an `OPTIONS` (every method on the first path;
    `GET`, `POST`, `PUT` and `OPTIONS` on the second; `GET` on the third). On the first, an empty
    value, `Digest x` and `Bearer<TAB>nope` were that 401 with none of the five, and so was the
    `Basic` value's 403. The token's 404 and 403 carried the five (`x-ratelimit-resource: core`) and
    counted, which ``backlot.main._github_routes`` gives them, and "Bad credentials" carried none. A
    repository's automations are measured on :data:`_AGENT_AUTOMATION_OPERATIONS`, and the writes
    that count on `mission_control` on :data:`_AGENT_MISSION_CONTROL_OPERATIONS`. The 403,
    :data:`_AGENT_AUTOMATION_NOT_FOUND` and :data:`_AGENT_AUTOMATION_TASKS_NOT_FOUND` are the agents
    backend's own and go without the charset the 401s here carry, so each is marked for
    :func:`answered_by_the_agents_backend`, as the text 404 is, which real sent with no
    `x-github-media-type`.
    """
    if "authorization" not in request.headers:
        counted = request.method not in _UNCOUNTED_METHODS and request.method != "OPTIONS"
        request.state.github_unserved_refusal = "counted" if counted else "uncounted"
        raise HTTPException(status_code=401, detail="Requires authentication")
    if _a_header_without_a_credential(request):
        request.state.github_unserved_refusal = "uncounted"
        raise HTTPException(status_code=401, detail="Requires authentication")
    await _validate_bad_credential(request)
    if auth.github_credential(request) is None:
        request.state.github_unserved_refusal = "uncounted"
        _require(request)
    if request.method == "GET":
        path = request.scope["path"].removeprefix("/github")
        if published.includes(_AGENT_AUTOMATION_CONFIGURATION, "GET", path):
            return None
        if published.includes(_AGENT_TAG_READS, "GET", path):
            return Response(status_code=404)
        if published.includes(_AGENT_TAG_MEMBERSHIP, "GET", path):
            refusal = Response(status_code=405)
            for method in agent_head_allow("GET", request.scope["path"]) or ():
                refusal.headers.append("allow", method)
            return refusal
        if published.includes(_AGENT_AUTOMATION_READS, "GET", path):
            request.state.github_agents_backend = True
            return Response(
                _AGENT_AUTOMATION_NOT_FOUND, status_code=404, media_type="application/json"
            )
        if published.includes(_AGENT_AUTOMATION_TASKS_READ, "GET", path):
            request.state.github_agents_backend = True
            return Response(
                _AGENT_AUTOMATION_TASKS_NOT_FOUND, status_code=404, media_type="application/json"
            )
        if published.includes(_AGENT_TASK_READS, "GET", path):
            request.state.github_agents_backend = True
            return _an_agent_task_read_answer(request, path)
        request.state.github_agents_backend = True
        return PlainTextResponse("404 page not found\n", status_code=404)
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        request.state.github_agents_backend = True
        return Response(_COPILOT_PLAN_REQUIRED, status_code=403, media_type="application/json")
    return None


def refused_an_unserved_operation(request: Request) -> bool:
    """Whether :func:`refuse_an_unserved_operation` refused this request with no credential: no
    `Authorization` header, or one that carries none. The refusal the agent families get
    (:func:`refuse_a_credential_on_an_agent_path`) marks the same state."""
    return getattr(request.state, "github_unserved_refusal", None) is not None


def refused_an_unserved_operation_uncounted(request: Request) -> bool:
    """Whether :func:`refuse_an_unserved_operation` refused this request with a 401 that real counts
    nowhere and sends without the five headers: for a header that carries no credential, on any
    method, and for no header on a method in :data:`_UNCOUNTED_METHODS`."""
    return getattr(request.state, "github_unserved_refusal", None) == "uncounted"


def refused_an_unserved_operation_reported(request: Request) -> bool:
    """Whether :func:`refuse_an_unserved_operation` answered with the five `x-ratelimit-*` and
    nothing counted: ``DELETE /installation/token`` as a served route does for a caller with no
    credential, with the version echo, or an archive read's "Bad credentials" for a bearer after a
    tab (:func:`_a_tab_credential_on_a_read_real_serves_without_one`). See those functions for the
    measurements."""
    return getattr(request.state, "github_unserved_refusal", None) == "reported"


def _deletes_the_installation_token(request: Request) -> bool:
    """Whether this is `DELETE /installation/token`, the one unpublished delete real answers as a
    served route."""
    return (
        request.method == "DELETE"
        and request.scope["path"].removeprefix("/github") == "/installation/token"
    )


# --- rate limits ----------------------------------------------------------------
#
# Real puts five `x-ratelimit-*` headers on every response its API gives, 200 and error alike, and
# serves `GET /rate_limit`. Measured against api.github.com on 2026-09-09 and 2026-09-10,
# unauthenticated with curl and authenticated with `gh api`: an anonymous caller has `limit: 60`
# on `core` and `10` on `search`, a token `5000`, `30` and `10` on `core`, `search` and
# `code_search`; the 404 for a repository that does not exist, the 401s, the blank-`q` 422 and the
# version 400 each carry the five and count (`remaining` 46, 45, 44 across a GET, a HEAD and a 404
# in a row); `reset` is epoch seconds and stayed put across every answer inside one window. The
# docs page "Rate limits for the REST API" states the 60 and the 5,000 and the five headers'
# meanings; the numbers below are the wire's. A spent window is refused — see
# ``rate_limit_refusal`` — everything below only reports the count, see :class:`RateLimitWindows`.

RATE_LIMIT_PATH = "/github/rate_limit"
RATE_LIMIT_WINDOW = 3600
#: The two search resources measure a minute, not `core`'s hour: three anonymous `/search/issues`
#: in the same second answered `used` 1, 2, 3 against one `reset` 60 seconds out and the same
#: request 65 seconds later answered `used: 1` against a fresh one, and `/search/code` under a
#: token did the same at `limit: 10` (measured against api.github.com 2026-09-21).
SEARCH_RATE_LIMIT_WINDOW = 60
#: A token's webhook window resets 60 seconds after its first request's Date; subsequent
#: requests use that reset, and the first request past it opens another 60-second window
#: (measured against api.github.com on webhook operations, 2026-11-23).
WEBHOOK_RATE_LIMIT_WINDOW = 60
#: A token's `mission_control` window runs a minute from its first request, and the first request
#: past it opens another: a `POST …/tasks` and a `PUT …/pulls/1/agent-merge` on
#: `/agents/repos/psf/requests` answered `used` 1 and 2 against a `reset` 59 seconds after their
#: Date, and a `POST …/tasks` sent once that `reset` had passed answered `used: 1` against a `reset`
#: 60 seconds after its own (measured against api.github.com on 2026-12-04, between 06:11 and 06:12
#: UTC).
MISSION_CONTROL_RATE_LIMIT_WINDOW = 60


class _ResourceLimit(NamedTuple):
    anonymous: int
    authenticated: int
    window: int


#: resource -> the requests real allows a caller with no credential and one with a token, and the
#: seconds its window runs for
RATE_LIMITS: dict[str, _ResourceLimit] = {
    "core": _ResourceLimit(60, 5000, RATE_LIMIT_WINDOW),
    "search": _ResourceLimit(10, 30, SEARCH_RATE_LIMIT_WINDOW),
    "code_search": _ResourceLimit(10, 10, SEARCH_RATE_LIMIT_WINDOW),
    "webhook_deliveries": _ResourceLimit(60, 500, WEBHOOK_RATE_LIMIT_WINDOW),
    "mission_control": _ResourceLimit(60, 60, MISSION_CONTROL_RATE_LIMIT_WINDOW),
}


def rate_limit_window(
    resource: str, authenticated: bool, unparseable: bool = False
) -> tuple[str, int]:
    """The window a request for ``resource`` lands in, and that window's limit for this caller.

    A request with no `Authorization` has no `code_search` window of its own: an anonymous
    `GET /rate_limit` reported it and `core` as one set of four numbers (`limit: 60, used: 29,
    remaining: 31, reset: 1789960795`) and a single anonymous `GET /repos/psf/requests` moved both
    from 29 to 30, so it is `core`'s window under both names (measured against api.github.com
    2026-09-21).

    An ``unparseable`` caller (:func:`rate_limit_caller`) has one, at `limit: 0`: with `Basic eDp5`,
    `Digest x`, `Foo bar` or `Basic<TAB>eDp5`, `GET /rate_limit` reported `code_search` at
    `limit: 0`, `used: 0`, `remaining: 0` and a `reset` a minute on, beside `core` at `limit: 60`
    (measured against api.github.com 2026-10-26).
    """
    if resource == "code_search" and unparseable:
        return "code_search", 0
    counted = "core" if resource == "code_search" and not authenticated else resource
    limits = RATE_LIMITS[counted]
    return counted, (limits.authenticated if authenticated else limits.anonymous)


#: A repository's or organization's webhooks and the operations under one.
_WEBHOOK_PATH = re.compile(
    r"/github/(?:repos/[^/]+/[^/]+|orgs/[^/]+)/hooks"
    r"(?:/[^/]+(?:/(?:config|pings|tests|deliveries(?:/[^/]+(?:/attempts)?)?))?)?",
    re.IGNORECASE | re.ASCII,
)


def rate_limit_resource(
    path: str,
    status_code: int,
    unparseable: bool = False,
    *,
    authenticated: bool,
    method: str,
) -> str:
    """The resource a request to ``path`` answered with ``status_code`` counts against.

    `code_search` for code search, `search` for the other search endpoints, `webhook_deliveries` for
    an authenticated caller's webhook operations, `mission_control` for an authenticated caller's
    writes of :data:`_AGENT_MISSION_CONTROL_OPERATIONS` and `core` for everything else, including
    the 401 code search answers a caller with no credential: that refusal is the gateway's, not the
    code search backend's, and counts against `core` (measured: `limit: 60`, `resource: core` on it,
    where the same route authenticated answers `limit: 10`, `resource: code_search`), the same split
    ``errors.github.json_media_type`` draws for the charset.

    A search endpoint's name carries its resource past the route: `/search/{name}/{rest}` counts
    against `search` at `limit: 10` although no route serves it, where `/search/{name}/` with
    nothing after the slash, a first segment real serves no endpoint for (`/search/nonexistent-zz`,
    `/search/repositories.zz`) and `/search/code/{rest}` count against `core` at `limit: 60`
    (measured against api.github.com 2026-09-21 with no credential, across `repositories`,
    `issues`, `users`, `topics`, `commits` and `labels`).

    An ``unparseable`` caller's 401 on code search counts against `code_search` instead: `Basic`
    and the base64 of `x:<40 a>` or `x:GHP_<36 A>` was the 401 "Bad credentials" with
    `limit: 0` and `resource: code_search` (measured against api.github.com 2026-10-26).

    Under a token with no admin access to the tested repository or organization, webhook reads
    and writes count in one `webhook_deliveries` window at `limit: 500`: the list, individual hook,
    configuration and delivery reads, a HEAD of the configuration, webhook creation, patching,
    deletion, pings and redelivery attempts, and a repository's webhook test were all 404s in
    that window. Uppercase literal segments behaved alike; a `GET` pinned to an unknown API version
    was the 400 in that window (api.github.com, 2026-11-22 and 2026-11-23,
    `/repos/{owner}/{repo}/hooks` and `/orgs/{org}/hooks` and their operations). The reads and
    writes were refused with the same 403 once the window was spent, while a forks read stayed on
    `core`. Under the token, the `GET`s of `…/hooks/1/pings`, `…/hooks/1/tests` and
    `…/hooks/1/deliveries/1/attempts`, `PUT …/hooks/1` and `POST /orgs/{org}/hooks/1/tests`, which
    real does not route, were the 404 with none of the five `x-ratelimit-*`. Anonymous
    list/configuration reads and webhook creation/pings were 401s on `core` (2026-11-23).
    """
    if authenticated and _WEBHOOK_PATH.fullmatch(path):
        return "webhook_deliveries"
    if authenticated and published.includes(
        _MISSION_CONTROL_WRITES, method, path.removeprefix("/github")
    ):
        return "mission_control"
    if path == CODE_SEARCH_PATH:
        return "core" if status_code == 401 and not unparseable else "code_search"
    if path.startswith(SEARCH_PREFIX):
        endpoint, slash, rest = path[len(SEARCH_PREFIX) :].partition("/")
        if endpoint in SEARCH_ENDPOINTS and (not slash or rest):
            return "search"
    return "core"


class RateLimitWindows:
    """The requests counted so far, per credential and per resource, each in its resource's window.

    A window opens at the first request counted or refused in a `(credential, resource)` and closes
    its resource's length later — an hour for `core`, a minute for the two search resources
    (:data:`SEARCH_RATE_LIMIT_WINDOW`) and for `webhook_deliveries`
    (:data:`WEBHOOK_RATE_LIMIT_WINDOW`); `reset` is its closing second, the same on every answer
    inside it. The windows measured stayed put across the requests inside them and differed between
    credentials and between resources (an anonymous caller's `core` and `search` resets 1552 seconds
    apart), which is a window per pair opened by use rather than one shared clock. `remaining`
    stops at 0 and the reported `used` is capped at `limit` — see :func:`rate_limit_refusal` and
    :func:`_rate_limit_exceeded_message` for the measurement behind the 403 real answers once a
    window is spent. One process, one set of windows: the server runs a single worker, and a
    client run against several would see each one's count. ``clock`` is `time.time` unless a test
    hands in another to move a window."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self.clock = clock
        self._windows: dict[tuple[str, str], list[int]] = {}

    def _window(self, key: str, resource: str) -> list[int]:
        now = int(self.clock())
        window = self._windows.get((key, resource))
        if window is None or now >= window[0] + RATE_LIMITS[resource].window:
            window = self._windows[(key, resource)] = [now, 0]
        return window

    def count(self, key: str, resource: str, limit: int) -> dict[str, int]:
        """The window after counting one more request in it."""
        window = self._window(key, resource)
        window[1] += 1
        return self._status(window, resource, limit)

    def status(self, key: str, resource: str, limit: int) -> dict[str, int]:
        """The window as it stands, nothing counted and nothing opened: a window nothing has opened
        yet, or whose time is up, reads as one this read opened.

        Measured against api.github.com 2026-10-30, each request on its own cache-busted URL four or
        five seconds after the one before: under a token, two reads answered `search` at `used: 0`
        with `reset` 60 and 59 seconds after their `Date`, a `/search/issues` opened the window 59
        seconds out, and the read after it answered 55; under `Digest x`, a read answered 60, a
        `/search/issues` opened the window 60 seconds out, and the read after it answered 55; with
        no `Authorization`, four reads answered `core`'s `reset` 3601 seconds after their `Date`, a
        `GET /repos/psf/requests` opened the window 3600 seconds out, and the read after it answered
        3596. Under `Digest x`, `core` still read 3600 after `DELETE /installation/token`, which
        reports it without counting, and after the uncounted 401s of `PATCH /repos/psf/requests`
        and `PUT /user/following/octocat`.
        """
        now = int(self.clock())
        window = self._windows.get((key, resource))
        if window is None or now >= window[0] + RATE_LIMITS[resource].window:
            window = [now, 0]
        return self._status(window, resource, limit)

    def unused(self, resource: str, limit: int) -> dict[str, int]:
        """A window nothing has counted in, as this read would open it, whatever has been counted.

        Real's `GET /rate_limit` with no `Authorization` reports `search` this way: after two
        anonymous `/search/issues` that answered `x-ratelimit-used` 1 and 2, the next two reads
        answered `used: 0`, `remaining: 10` and `reset` 61 and 60 seconds after their `Date`
        (measured against api.github.com 2026-11-02, each request on its own cache-busted URL,
        three to six seconds apart). Ten such searches spend the window, and a read right after an
        eleventh was refused its 403 answered the same `used: 0` and `remaining: 10` (2026-11-02). A
        token's read and an `Authorization` real cannot parse report the count (:meth:`status`).
        """
        return self._status([int(self.clock()), 0], resource, limit)

    def opened(self, key: str, resource: str, limit: int) -> dict[str, int]:
        """The window as it stands, nothing counted, opened now if nothing had opened it.

        Real's 403 on code search for a `code_search` window at `limit: 0` opens that window: with
        `Basic eDp5`, a read answered its `reset` 60 seconds after the read's `Date`, a 403 five
        seconds later 60 as well, and a 403 and a read four and eight seconds after that 56 and 52
        (measured against api.github.com 2026-10-30, each request on its own cache-busted URL).
        """
        return self._status(self._window(key, resource), resource, limit)

    @staticmethod
    def _status(window: list[int], resource: str, limit: int) -> dict[str, int]:
        start, used = window
        return {
            "limit": limit,
            "used": min(used, limit),
            "remaining": max(limit - used, 0),
            "reset": start + RATE_LIMITS[resource].window,
        }


def _rate_limit_windows(app) -> RateLimitWindows:
    """The app's windows, opened on first use so a request needs no lifespan step to be counted."""
    windows = getattr(app.state, "github_rate_limits", None)
    if windows is None:
        windows = app.state.github_rate_limits = RateLimitWindows()
    return windows


def rate_limit_caller(request: Request) -> tuple[str, bool]:
    """Whose requests these are for counting, and whether that is a credential.

    The token when it resolves; the client's address otherwise, which is how real counts a caller
    with no credential (the docs' 60 an hour "for unauthenticated requests", `limit: 60` on every
    anonymous answer measured).

    An `Authorization` real reads as no credential (see :func:`backlot.auth.github_credential`) is
    served rather than refused, and counted apart from the bare-anonymous requests from the same
    address, in ONE window shared by every such value: on `/repos/psf/requests`, alternating
    `Basic`, `Digest` and scheme-less values real had not seen before ran one counter 10 through 15
    at one `reset`, while the bare anonymous calls interleaved with them read 23, 24, 25 at another,
    both at `limit: 60` (measured against api.github.com 2026-09-21).

    Either bearer scheme followed by a tab rather than a space (``auth.github_scheme_then_a_tab``)
    is counted in that same window, though it is answered as Bad credentials: an unknown scheme and
    then a bad bearer after a tab, on `/repos/psf/requests`, read `used` 4 and 5, while the
    address's anonymous window stayed at 8 (2026-10-14). So is a `Basic` token
    ``auth.github_basic_token_counted`` holds for: six such 401s in a row read `used` 3 through 8
    (2026-10-25). Any other credential that does not resolve is keyed with the address here but
    never counted — see :func:`refused_without_a_window`. Callers that draw real's line themselves
    check `request.headers` for the presence of `Authorization` directly instead of asking
    `auth.github_credential`, which is `None` for a header real serves as anonymous — see
    `refuse_a_trailing_slash_on_github`.

    A bearer after a tab on an operation of :data:`_UNSERVED_COUNTED_APART` is counted in a window
    of its own (:func:`_a_tab_credential_counted_apart`), so its key carries `:unserved`."""
    token = auth.github_credential(request)
    if token is not None and auth.acl(request).resolve(token) is not None:
        return f"token:{token}", True
    host = request.client.host if request.client is not None else "anonymous"
    if "authorization" in request.headers and (
        token is None
        or auth.github_scheme_then_a_tab(request)
        or auth.github_basic_token_counted(request)
    ):
        if _a_tab_credential_counted_apart(request):
            return f"unparseable:{host}:unserved", False
        return f"unparseable:{host}", False
    return f"host:{host}", False


def refused_a_credential(request: Request) -> bool:
    """Whether a credential arrived and did not resolve — real's "Bad credentials" 401.

    `Bearer` and `token` separated from the token by a space are refused with none of the five
    `x-ratelimit-*` headers and no version echo, on `/repos/psf/requests` and on `/rate_limit`, and
    the address's `core` window read `used: 13` before three of them and after — where an anonymous
    401 on `/user/repos` carries all five, counts, and echoes (measured against api.github.com
    2026-09-21). A path real does not route is answered the same way for a wider set of callers,
    see ``backlot.main._github_routes``.

    A tab after the scheme is still "Bad credentials" and still carries no version echo: on
    2026-10-14 a bearer that does not resolve after a tab answered no
    `x-github-api-version-selected` on `/rate_limit` and `/repos/psf/requests`, with and without
    `X-GitHub-Api-Version: 2022-11-28`, and on `/user/repos` with it. Which of these 401s carry the
    five is
    :func:`refused_without_a_window`'s.
    """
    token = auth.github_credential(request)
    return token is not None and auth.acl(request).resolve(token) is None


def refused_without_a_window(request: Request) -> bool:
    """Whether :func:`refused_a_credential` holds and neither
    ``backlot.auth.github_scheme_then_a_tab`` nor ``backlot.auth.github_basic_token_counted`` does:
    the 401 real counts in no window and answers with none of the five headers, as each scheme with
    nothing after it and a value after `Basic` that does not decode were (2026-10-14), and so were
    `Bearer<TAB>,nope`, `token<TAB>,nope`, `Bearer<TAB>no,pe` and `Bearer<TAB>nope,` (2026-10-16),
    all on the rate-limit route.

    Where the first helper holds, the same 401 carries the five of the window it is counted in, the
    unparseable one: measured against api.github.com 2026-10-14 on `GET /rate_limit`,
    `Bearer<TAB>nope` and `token<TAB>nope` each answered 401 with `limit: 60`, `remaining: 60`,
    `used: 0`, `resource: core` and a `reset` an hour after `Date`, while the same two after a space
    answered the same 401 with none of the five. Once that window was spent, the two after a tab on
    a public repository, and the first on `/user/repos`, were its 403, as an unknown scheme was,
    where the bearer after a space was still the 401.

    Where the second holds, the 401 carries the five and counts: in that same window on
    `/user/repos`, a repository pinned to `1999-01-01` or not, its teams and `/zen` (2026-10-25),
    and on `PATCH`, `PUT`, `DELETE` and `POST` to operations Backlot does not serve, an
    organization's teams, a repository's collaborators, a branch's protection and `/search/issues`
    pinned or not (2026-10-26). `DELETE /installation/token` carries the five and leaves `used`
    where it was (:func:`refused_an_unserved_operation_reported`). After a space, unlike after a
    tab, such a value stays the 401 once that window is spent — see :func:`rate_limit_refusal`.
    """
    return (
        refused_a_credential(request)
        and not auth.github_scheme_then_a_tab(request)
        and not auth.github_basic_token_counted(request)
    )


def rate_limit_headers(request: Request, status_code: int, *, count: bool = True) -> dict[str, str]:
    """The five `x-ratelimit-*` headers for a `/github` answer.

    Counts the request against the window, except on :data:`RATE_LIMIT_PATH`, which reports its
    window without counting: two `GET /rate_limit` in a row both answered `remaining: 5000`,
    `used: 0`, each carrying the five with `resource: core`, and the description's own note says
    the route does not count. ``count`` False reports the same way, which is how
    ``DELETE /installation/token`` carries the five while leaving `used` where it was
    (:func:`refused_an_unserved_operation_reported`). A 304 reports without counting as well: on
    2026-12-07 (UTC) three conditional `GET`s and a conditional `HEAD` that each drew a 304 left
    `used` where the `GET` before them had put it, on each route :func:`validators` serves, and the
    `GET` after them counted one. `/rate_limit/` never reaches this — see
    ``backlot.main.refuse_a_trailing_slash_on_github``."""
    key, authenticated = rate_limit_caller(request)
    unparseable = key.startswith("unparseable:")
    resource = rate_limit_resource(
        request.url.path,
        status_code,
        unparseable,
        authenticated=authenticated,
        method=request.method,
    )
    counted, limit = rate_limit_window(resource, authenticated, unparseable)
    windows = _rate_limit_windows(request.app)
    read = (
        windows.count
        if count and status_code != 304 and request.url.path != RATE_LIMIT_PATH
        else windows.status
    )
    window = read(key, counted, limit)
    return {
        "x-ratelimit-limit": str(window["limit"]),
        "x-ratelimit-remaining": str(window["remaining"]),
        "x-ratelimit-used": str(window["used"]),
        "x-ratelimit-reset": str(window["reset"]),
        "x-ratelimit-resource": resource,
    }


#: What real's docs anchor an ANONYMOUS caller's rate-limit-exceeded 403 to (the same page
#: :data:`RATE_LIMITS`' numbers come from).
RATE_LIMIT_EXCEEDED_DOCS = (
    "https://docs.github.com/rest/overview/resources-in-the-rest-api#rate-limiting"
)

#: A token's own anchor for the same 403 — a different page from the anonymous caller's; see
#: :func:`_rate_limit_exceeded_message` for the measurement.
TOKEN_RATE_LIMIT_EXCEEDED_DOCS = (
    "https://docs.github.com/en/rest/using-the-rest-api/getting-started-with-the-rest-api"
    "#rate-limiting"
)


#: The page real names on that 403 for a `Basic` value naming no token after a space (`Basic eDp5`,
#: `Basic Zm9vOmJhcg==`), where `Digest x`, `Foo bar`, `nope`, `Bearer<TAB>nope`, `token<TAB>nope`,
#: `Basic<TAB>eDp5`, `Basic<TAB>!!!!` and `Basic<TAB>` and the base64 of `x:<40 a>` named
#: :data:`TOKEN_RATE_LIMIT_EXCEEDED_DOCS`, and so did a token that resolves after `Basic` and a
#: space (measured against api.github.com 2026-10-28 on `/repos/psf/requests`, the token on code
#: search).
BASIC_RATE_LIMIT_EXCEEDED_DOCS = (
    "https://docs.github.com/rest/overview/rate-limits-for-the-rest-api"
)


def _rate_limit_support_sentence(request: Request) -> str:
    """The sentence real ends a token's spent-window 403 with, and an unparseable caller's."""
    rid = request.state.github_request_id
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(rid.rsplit(":", 1)[1], 16)))
    return (
        f"If you reach out to GitHub Support for help, please include the request ID {rid} and "
        f"timestamp {stamp} UTC. For more on scraping GitHub and how it may affect your rights, "
        "please review our Terms of Service "
        "(https://docs.github.com/en/site-policy/github-terms/github-terms-of-service)"
    )


def _rate_limit_exceeded_message(
    request: Request, authenticated: bool, unparseable: bool = False
) -> str:
    """Real's `message` on the spent-window 403.

    No `Authorization` header: this sentence, with the caller's own address, measured against
    api.github.com 2026-09-17 (the 61st anonymous `core` request in the hour and three more after
    it, `used: 60` pinned at `limit: 60` on each, `server: Varnish` where a served answer is
    `server: github.com`).

    A token: measured against api.github.com 2026-09-23, a `search` window (30 a minute) driven to
    its cap. Real's sentence there is `API rate limit exceeded for user ID <id>. If you reach out
    to GitHub Support for help, please include the request ID <x-github-request-id> and timestamp
    <YYYY-MM-DD HH:MM:SS> UTC. For more on scraping GitHub and how it may affect your rights,
    please review our Terms of Service (…)`. The request id is the answer's own
    `x-github-request-id` and the timestamp is that id's last field, on each of four refusals
    measured 2026-10-18 the same way.

    An ``unparseable`` caller (:func:`rate_limit_caller`): the anonymous sentence, then the token's
    from "If you reach out", with the answer's own request id and `Date` (measured against
    api.github.com 2026-10-26 with `Basic eDp5`, `Digest x`, `Bearer<TAB>nope` and `Basic<TAB>`
    and base64 on `/repos/psf/requests`, and with `Basic eDp5` on `/user/repos` and code search)."""
    if not authenticated:
        host = request.client.host if request.client is not None else "anonymous"
        message = (
            f"API rate limit exceeded for {host}. (But here's the good news: Authenticated "
            "requests get a higher rate limit. Check out the documentation for more details.)"
        )
        return f"{message} {_rate_limit_support_sentence(request)}" if unparseable else message
    caller = auth.acl(request).resolve(auth.github_credential(request))
    email = caller.email if caller is not None and caller.email is not None else "admin"
    return (
        f"API rate limit exceeded for user ID {synth.github_user_id(email)}. "
        f"{_rate_limit_support_sentence(request)}"
    )


def rate_limit_refusal(request: Request) -> Response | None:
    """Real's 403 for a `/github` request whose window is already spent, or ``None`` to let the
    request reach its handler as usual.

    A read of the window's current status, never a count — docs/supported-sources.md's GitHub
    section has why the reported `used` holds at `limit` instead of climbing past it.
    :data:`RATE_LIMIT_PATH` is never refused — real keeps answering it through exhaustion, which is
    how a client reads its way out of a spent window. Its trailing-slash spelling never reaches
    this — see ``backlot.main.refuse_a_trailing_slash_on_github``. Off entirely when
    :attr:`backlot.config.Settings.github_enforce_rate_limits` is turned off.

    Checked ahead of every router dependency and routing itself, for the requests
    ``backlot.main.report_github_rate_limit`` gates: a bearer that does not resolve is not one of
    them, and gets its own 401 with the window spent as with it fresh — docs/supported-sources.md's
    GitHub section has the measurement and its dates. `server: Varnish` on an anonymous refusal,
    where a served answer — the version 400 included — runs on `server: github.com`, is that
    caller's mechanism: a tier in front of the one those dependencies run on. A token's own refusal
    answers from `server: github.com` instead, so the tier split explains the anonymous order
    rather than the order in general. The envelope differs by caller too (same doc section;
    :data:`TOKEN_RATE_LIMIT_EXCEEDED_DOCS` is the token's own `documentation_url`).

    A `Basic` value ``auth.github_basic_token_counted`` holds for is not refused unless a tab
    follows `Basic`: with the window it is counted in spent, the base64 of `x:<40 a>` after a space
    was still the 401 "Bad credentials" at `used: 60` and `remaining: 0` on `/repos/psf/requests`
    pinned to `1999-01-01` or not, `/user/repos`, `/user` and `/orgs/psf/teams`, and so was that of
    `x:GHP_<36 A>` on the repository and the organization's teams, where `Basic eDp5` and the base64
    of `x:<40 a>` after a tab were the 403 (2026-10-26).

    Code search refuses a `Basic` value naming no token at once, since that caller's `code_search`
    window is at `limit: 0` (:func:`rate_limit_window`): `Basic eDp5` and `Basic Zm9vOmJhcg==`
    were the 403 with `used: 0`, pinned to a version or not and with no `q`, where `Digest x` and
    `Basic<TAB>eDp5` were the 401 "Requires authentication" with none of the five (2026-10-26).
    That 401 comes ahead of the window for a header ``_a_header_without_a_credential`` holds for:
    `Digest x`, `Foo bar`, `nope` and a tab after `Basic`, `Bearer` or `token` were the 401 with
    the window those values share spent, and so was a token that resolves after a tab, with that
    token's `code_search` window fresh and spent (2026-10-28).
    """
    if not get_settings().github_enforce_rate_limits:
        return None
    if request.url.path == RATE_LIMIT_PATH:
        return None
    if auth.github_basic_token_counted(request) and not auth.github_scheme_then_a_tab(request):
        return None
    key, authenticated = rate_limit_caller(request)
    unparseable = key.startswith("unparseable:")
    resource = rate_limit_resource(
        request.url.path,
        401 if not authenticated else 200,
        unparseable,
        authenticated=authenticated,
        method=request.method,
    )
    if resource == "code_search" and _a_header_without_a_credential(request):
        return None
    counted, limit = rate_limit_window(resource, authenticated, unparseable)
    windows = _rate_limit_windows(request.app)
    if windows.status(key, counted, limit)["used"] < limit:
        return None
    status = windows.opened(key, counted, limit)
    headers = {
        "x-ratelimit-limit": str(status["limit"]),
        "x-ratelimit-remaining": str(status["remaining"]),
        "x-ratelimit-used": str(status["used"]),
        "x-ratelimit-reset": str(status["reset"]),
        "x-ratelimit-resource": resource,
    }
    message = _rate_limit_exceeded_message(request, authenticated, unparseable)
    if authenticated or unparseable:
        basic = auth.github_scheme(request)[0] == "basic"
        docs = (
            BASIC_RATE_LIMIT_EXCEEDED_DOCS
            if unparseable and basic and not auth.github_scheme_then_a_tab(request)
            else TOKEN_RATE_LIMIT_EXCEEDED_DOCS
        )
        body = {"message": message, "documentation_url": docs, "status": "403"}
    else:
        body = {"message": message, "documentation_url": RATE_LIMIT_EXCEEDED_DOCS}
    return JSONResponse(body, status_code=403, headers=headers)


router = APIRouter(
    prefix="/github",
    tags=["github"],
    # Order is the answering order: real resolves a credential that arrived before it looks at the
    # version or the path, refuses a request line or path too long for it next, then an `Accept` it
    # cannot write, and then an unsupported API version as a malformed request — ahead of a MISSING
    # credential and of the owner the path names. The repo's spelling is resolved last, never for a
    # request refused earlier. A path no route matches is 404 ahead of the credential, the version
    # and the owner on real (measured 2026-09-17 on an unrouted path and on a nonexistent
    # subresource) and ahead of a long request line (2026-10-29, a target of 8,191 bytes), and a
    # router-wide dependency does not run for one either.
    dependencies=[
        Depends(_refuse_an_anonymous_caller),
        Depends(_validate_bad_credential),
        Depends(_refuse_a_long_line_or_path),
        Depends(_validate_accept),
        Depends(_validate_api_version),
        Depends(_validate_path_owner),
        Depends(_canonical_path_repo),
    ],
)


# --- media-type negotiation -----------------------------------------------------
#
# The `Accept` header selects a REPRESENTATION on GitHub, not just an encoding: a content endpoint
# asked for `raw` answers the file's bytes, and a pull asked for `diff`/`patch` answers a diff. A
# handler that ignores it returns a JSON envelope with a 200 and no way for the caller to tell,
# which is silent corruption rather than a missing feature.


# `application/vnd.github.` or legacy `…github.v3.`, a representation's name, `+json` if present.
_GITHUB_MEDIA = re.compile(r"(application/vnd\.github\.(?:v3\.)?)([^+]*)(\+json)?", re.IGNORECASE)


def _accept_types(request: Request) -> list[str]:
    """The media types ``Accept`` lists, read as api.github.com read them on 2026-10-21.

    A representation's name is read as spelt, and `application`, `github`, `v3` and `json` in any
    case: a pull answers `…github.DIFF` with its JSON and `Application/vnd.github.diff`,
    `…vnd.GitHub.diff`, `…github.V3.diff` and `…diff+JSON` each with the diff, and `raw` on
    contents, readme and blobs and `text-match` on code search read those spellings the same way.
    A ``diff`` whose ``q`` weight reads as zero (:func:`_zero_q`) is left out, and no other name
    is: `patch;q=0`, `raw;q=0` and `text-match+json;q=0` are served as asked, and so is a diff
    under `Q=0`, `q = 0` or a `q` after `charset=utf-8`. A zero-weight diff is kept beside a named
    patch: `diff;q=0, patch` and `diff;q=0, patch;q=0` were the diff on 2026-10-27."""
    types: list[str] = []
    zero_diffs: set[int] = set()
    has_patch = False
    for member in _accept_members(request):
        media_type, params = member[1], member[3] or ""
        m = _GITHUB_MEDIA.fullmatch(media_type)
        if m is not None:
            if m[2] == "diff" and _zero_q(params):
                zero_diffs.add(len(types))
            has_patch |= m[2] == "patch"
            media_type = m[1].lower() + m[2] + (m[3] or "").lower()
        types.append(media_type)
    return [t for i, t in enumerate(types) if has_patch or i not in zero_diffs]


def _zero_q(params: str) -> bool:
    """Whether the `q` a member's parameters give it (:func:`_accept_q`) is a zero ``float()``
    reads. Measured against api.github.com on 2026-10-21: `q=0;q=1` kept the diff and `q=1;q=0`
    left it out; a sign or a space ahead of the digits leaves the `q` with no value (`q=-0`,
    `q=+0`, `q=-0.0` and `q= 0` kept the diff), and a quote after the zero ends the parameters once
    the zero is read (`q=0"` left the diff out, as `q="0"` did, and `q="0`, which no quote closes,
    kept it)."""
    value = _accept_q(params)
    try:
        return value is not None and float(value) == 0
    except ValueError:
        return False


def _github_media(request: Request, name: str) -> bool:
    """True if `Accept` names GitHub's ``<name>`` representation, in any of the spellings the real
    API honours: ``application/vnd.github.<name>``, the legacy ``…github.v3.<name>``, and the
    ``…github.<name>+json`` form. A route that serves it asks :func:`_wildcard_leads` too."""
    wanted = {
        f"application/vnd.github.{v}{name}{suffix}"
        for v in ("", "v3.")  # the legacy version segment GitHub's own docs used
        for suffix in ("", "+json")
    }
    return any(t in wanted for t in _accept_types(request))


# A parameter of an `Accept` member, as api.github.com reads one: spaces or tabs, a name of ASCII
# word characters and dots, `=`, and a value of the same or in quotes. The first parameter that does
# not read so ends the member's parameters, and so does anything but spaces and tabs left after the
# value of one that does. Measured on 2026-10-22 on the pull and under the version
# :func:`_representation_content_type` names: `application/vnd.github.diff` with `foo=a.b;q=0`,
# `foo=;q=0`, `foo="a-b";q=0`, `charset=utf8;q=0` or `q=1;foo=bar;q=0` was the JSON pull, and with
# `foo=a-b;q=0`, `charset=utf-8;q=0`, `foo;q=0`, `foo-bar=x;q=0`, `foo=é;q=0`, `foo=1e-1;q=0` or
# `q=0.5-;q=0` the diff. As a member's weight, `; q=0.1`, `;\tq=0.1`, `;a.b=c;q=0.1` and
# `;q=0.9 ;q=0.1` read as `0.1`, `;foo=\xe9;q=0.1` as no `q` and `;q=0.9\xa0;q=0.1` as `0.9`, each
# `\x..` one byte.
_ACCEPT_PARAM = re.compile(r'[ \t]*([\w.]+)=("[^"]*"|[\w.]*)', re.ASCII)
# The number a `q` value that `float()` cannot read, or reads as no finite number, starts with.
_Q_LEAD = re.compile(r"\d+(?:\.\d*)?|\.\d+", re.ASCII)


def _accept_q(params: str) -> str | None:
    """The value of the last `q` among a member's parameters (:data:`_ACCEPT_PARAM` reads them),
    out of its quotes, or None with no `q`."""
    value = None
    for param in params.split(";"):
        m = _ACCEPT_PARAM.match(param)
        if m is None:
            break
        if m[1] == "q":
            value = m[2][1:-1] if m[2][:1] == '"' else m[2]
        if param[m.end() :].strip(" \t"):
            break
    return value


def _q_weight(params: str, unread: float | None = None) -> float:
    """The weight a member's parameters give it: 1 with no `q`; else with ``unread``, as on
    contents, whatever ``float()`` reads of its `q` (:func:`_accept_q`), `inf` and `nan` too, and
    ``unread`` where it reads nothing; else its `q` read as a finite number, the number the value
    starts with, or 0 where it starts with none. Measured on 2026-10-27: on contents `q=inf` came
    ahead of a member at 1 and `q=nan` stayed between the members on either side of it
    (:func:`_ordered_accept`), and on the pull and the readme `q=nan` ranked at zero."""
    value = _accept_q(params)
    if value is None:
        return 1.0
    try:
        weight = float(value)
    except ValueError:
        pass
    else:
        if unread is not None or math.isfinite(weight):
            return weight
    if unread is not None:
        return unread
    lead = _Q_LEAD.match(value)
    return float(lead[0]) if lead else 0.0


def _ordered_accept(request: Request, unread: float | None = None) -> list[tuple[str, float]]:
    """Members in the order `_representation_content_type` measures, each spelt as it echoes them:
    with ``unread`` as contents does, without it as the pull and the readme do
    (:data:`_ACCEPT_MEMBER`)."""
    members = []
    for m in _accept_members(request):
        if unread is None:
            echoed = m[1] + m[2].replace(" ", "")
        else:
            echoed = m[1] + m[2] if m[3] is not None else m[1]
        members.append((echoed, _q_weight(m[3] or "", unread)))
    # A NaN does not cross another member; the runs on either side still sort. All six
    # permutations of nan, 0 and 0.5 on contents kept that boundary on 2026-10-27.
    start = 0
    for end in [i for i, (_, weight) in enumerate(members) if math.isnan(weight)] + [len(members)]:
        members[start:end] = sorted(members[start:end], key=lambda m: (-m[1], m[0].count("*")))
        start = end + 1
    return members


# One `Accept` member as api.github.com read it on 2026-10-27 on `pulls/7619` of `psf/requests` and
# its `README.md` through `readme` and `contents`: white space before it, its type (the visible
# ASCII up to the first other character or `;`), spaces and tabs, and parameters only where a `;`
# comes next. Anything else after the type ends the member, parameters and all: `diff x;q=0` was
# the diff and `*/*\xa0;q=0.1` a `*/*` at full weight. Of those spaces and tabs the pull and the
# readme echoed the tabs (`diff \t,` as `diff\t`, `diff\t\xa0\t,` as `diff\t`), and contents
# echoed them all where a `;` came next and none where it did not (`raw \t;q=0.5` as `raw \t`,
# `raw\t,` as `raw`).
_ACCEPT_MEMBER = re.compile(r"([!-:<-~]*)([ \t]*)(?:;(.*))?", re.S)


def _accept_members(request: Request) -> list[re.Match]:
    """``Accept``'s members (:data:`_ACCEPT_MEMBER`), each header sent trimmed of spaces and tabs at
    both ends and the headers joined with commas in the order sent: real answered `Accept` sent
    twice as that one header, and echoed `application/json, application/vnd.github.diff` and a tab
    without the tab."""
    joined = ",".join(value.strip(" \t") for value in request.headers.getlist("accept"))
    members = (_ACCEPT_MEMBER.match(member.lstrip()) for member in joined.split(","))
    return [m for m in members if m[1]]


#: The default Accept representation, also reported for unrouted 404s in the api.github.com
#: measurements cited by `put_a_request_id_on_github_answers` (backlot.main).
DEFAULT_MEDIA_TYPE = "github.v3; format=json"


def media_type_header(request: Request, status_code: int) -> str | None:
    """The `x-github-media-type` api.github.com sent on 2026-11-28 and 2026-12-07 on repository,
    issue, tag, file, readme, issue-search and rate-limit reads, a missing repository, a bad
    bearer, an unsupported API version and an issue search with no `q`, read off its answers: the
    vendor does not say how it builds one.

    `Accept`'s members count in the order :func:`_ordered_accept` gives them. The first that is
    `application/json`, `application/*`, `text/*` or `*/*`, in any case (`Application/JSON`,
    `APPLICATION/*` and `TEXT/*` did), or `application/vnd.github[.<version>][.<param>][+json]`,
    as spelt, names the version, `v3` where it names none, and with `+json` the format, and the
    param of each member of the second form joins in, in that order, with a `.`. Members of
    neither form ahead of that first one put one `unknown, ` before the value, and ones after it
    are left out; with no member of either form the value is `unknown`. An `Accept` that is
    missing, empty or only `*/*` gives :data:`DEFAULT_MEDIA_TYPE`, and a 401 gives it whatever the
    `Accept`, as it did under `application/xml` and `text/html`.

    A 304, OPTIONS, the 302 of a contents path that ends in `/` and code search's 200, with no
    `Accept` and under `application/xml`, carried none. The 403s of collaborators and an
    organization's teams carried the default, but the one 403 a core read gets here is a spent
    window's, left out since spending one takes the 60 requests an hour an address gets with no
    token; it keeps none, as do code search's other answers and the other statuses this server
    answers.
    """
    if status_code == 415:
        return "unknown"
    if (
        request.method == "OPTIONS"
        or request.url.path == CODE_SEARCH_PATH
        or status_code not in (200, 400, 401, 404, 422)
    ):
        return None
    default = DEFAULT_MEDIA_TYPE
    members = [media.strip(" \t") for media, _ in _ordered_accept(request)]
    if status_code == 401 or all(media == "*/*" for media in members):
        return default
    plain = ("application/json", "application/*", "text/*", "*/*")
    unknown, version, json_format, params = False, None, False, []
    for media in members:
        m = re.fullmatch(r"application/vnd\.github(?:\.(v3|v4))?(?:\.([^+]+))?(\+json)?", media)
        if m is None and media.lower() not in plain:
            unknown = unknown or version is None
            continue
        if version is None:
            version = (m[1] if m else None) or "v3"
            json_format = bool(m and m[3])
        if m and m[2]:
            params.append(m[2])
    if version is None:
        return "unknown"
    value = f"github.{version}"
    if params:
        value += f"; param={'.'.join(params)}"
    if json_format:
        value += "; format=json"
    return f"unknown, {value}" if unknown else value


def _wildcard_leads(request: Request, unread: float | None = None) -> bool:
    """Whether `*/*` comes first in the order :func:`_ordered_accept` gives `Accept`'s members,
    which serves a pull, a file's contents, a readme or a blob as its JSON in place of the diff,
    patch or raw `Accept` names.

    Measured on api.github.com on 2026-10-26 and 2026-10-27 under 2022-11-28, on `pulls/7619` of
    `psf/requests` and its `README.md` through `contents`, `readme` and `git/blobs`: a heavier `*/*`
    serves the JSON on whichever side of the representation it is sent; at the same weight the
    representation is served, and so it is behind a type heavier than `*/*` (`text/html`,
    `application/json`, and on the pull `application/*`) or behind a bare `*`. A weight `float()`
    cannot read ranks as :func:`_q_weight` reads it with ``unread``: `*/*;q=abc` leads on contents
    (``unread`` 1) and not on the pull, the readme or the blob. Code search serves `text-match`
    beside a heavier `*/*` too, and does not ask."""
    members = _ordered_accept(request, unread)
    return bool(members) and members[0][0].strip() == "*/*"


def _representation_content_type(request: Request, unread: float | None = None) -> str:
    """The `Content-Type` of a diff, a patch, or a raw file or readme: each `Accept` member with
    nothing after its `;`, spelt as sent, heaviest first (:func:`_q_weight`, with ``unread``), and
    at the same weight a concrete type before a `type/*` and that before `*/*`, otherwise in the
    order sent; a member with nothing before its `;` is left out.

    Measured on api.github.com on 2026-10-21 and 2026-10-22 under
    `X-GitHub-Api-Version: 2022-11-28`, on `pulls/7619` of `psf/requests` and its `README.md`
    through `contents` and `readme`: `application/vnd.github.v3.diff`, `Application/vnd.github.diff`
    and `application/vnd.github.diff;foo=bar` were echoed without the parameter;
    `application/json;q=0.1, application/vnd.github.diff;q=0.9, text/plain;q=0.5` as
    `application/vnd.github.diff,text/plain,application/json`, a member at `q=0` kept, last, and the
    same member twice kept twice; `*/*, text/*, application/vnd.github.diff` and
    `text/*, */*, application/vnd.github.diff` as `application/vnd.github.diff,text/*,*/*` and
    `application/*, */*, text/*, application/vnd.github.diff` as
    `application/vnd.github.diff,application/*,text/*,*/*`; and `application/vnd.github.diff,`,
    `,application/vnd.github.diff` and `;q=0.5, application/vnd.github.diff` as
    `application/vnd.github.diff`. Beside a diff at `q=0.5`, `application/json` came first under
    `q=0.1;q=0.9`, `foo=bar;q=0.6`, `q="0.9"`, `charset=utf-8;q=0.1`, `foo=a-b;q=0.1` and
    `q=0.9;foo=a-b;q=0.1`, and after it under `q=0.9;q=0.1`, `foo=bar;q=0.1`, `q="0.1"`,
    `charset=x;q=0.1` and `q=0.1-;q=0.9`; it came first under `q=9e-1`, `q=9E-1`, `q=1e-1`,
    `q=9e-1x`, `q=0.9x` and `q=.9x` too, read as the number they start with. Under `q=abc`, `q=`,
    `q=+0.9`, `q=inf` and `q=-0.9` it ranked as `q=0` does on the pull
    (`application/json;q=abc, text/plain;q=0, …` kept that order), and under those, `q= 0.9` and
    `q=nan` below a raw at `q=0.5` on the readme; on contents all of those seven but `q=nan` ranked
    above the raw, `q=inf` as infinity and the rest at ``unread`` 1 (:func:`_q_weight`). A member's
    spaces and tabs echo as :data:`_ACCEPT_MEMBER` says."""
    members = _ordered_accept(request, unread)
    return ",".join(media_type for media_type, _ in members) + "; charset=utf-8"


def _raw_response(
    request: Request, content: str, media_type: str | None = None, unread: float | None = None
) -> Response | None:
    """The raw body when the caller asked for it, else ``None`` so the handler falls through to its
    JSON envelope. A blob names ``media_type``; contents and readme name what they were sent
    (`_representation_content_type`)."""
    if not _github_media(request, "raw") or _wildcard_leads(request, unread):
        return None
    content_type = media_type or _representation_content_type(request, unread)
    return Response(content=content.encode(), headers={"Content-Type": content_type})


# A raw git blob's type, however `Accept` spells the raw type: api.github.com answered `git/blobs`
# with it under `application/json, application/vnd.github.raw` on 2026-10-21, and under
# `application/vnd.github.raw`, `…v3.raw`, `…raw+json`, `…v3.raw+json`,
# `Application/vnd.GitHub.V3.raw+JSON` and `application/vnd.github.raw;q=0` on 2026-10-22.
_BLOB_RAW_TYPE = "text/plain; charset=utf-8"


class _Loose(BaseModel):
    """Documents the fields the bridge/agent rely on while ``extra='allow'`` lets the
    builders' full (real-API-shaped) field set pass through unfiltered — the OpenAPI schema
    gains structure with zero fidelity loss."""

    model_config = ConfigDict(extra="allow")


class GitHubIssue(_Loose):
    id: int
    number: int
    title: str | None = None
    body: str | None = None
    state: str
    html_url: str
    url: str


class GitHubIssueSearch(_Loose):
    total_count: int
    incomplete_results: bool
    items: list[GitHubIssue]
    # After `items`, where real sends them; a response's members go out in the order declared here.
    search_type: str
    # Sent only on a search real falls back from (`_lexical_fallback_reason`).
    lexical_fallback_reason: list[str] = []


class GitHubCodeHit(_Loose):
    name: str
    path: str
    sha: str
    url: str
    git_url: str
    html_url: str
    repository: dict


class GitHubCodeSearch(_Loose):
    total_count: int
    incomplete_results: bool
    items: list[GitHubCodeHit]


def _api_base(request: Request) -> str:
    """Backlot's GitHub API root (…/github), used for resource `url` fields so SDK
    clients (e.g. PyGithub) that lazily complete objects fetch back from Backlot."""
    host = request.headers.get("host", "localhost")
    return f"{request.url.scheme}://{host}/github"


#: The id-keyed prefixes real's page urls use.
_ID_PATHS = {"repositories", "organizations"}


def _page_base_url(request: Request) -> str:
    """The url a page LINK is built on, which names a repository and an organization by ID.

    Real's page urls do, where the resource urls in the same response do not: `/collaborators` at
    `per_page=1` links `/repositories/1287077005/collaborators?…` and an org's `/repos` links
    `/organizations/130592615/repos?…`, while a comment in that body still carries
    `url: …/repos/psf/requests/issues/comments/…` (measured on api.github.com on 2026-09-04). So
    the two forms are not interchangeable and only the page urls carry the id; `/user/repos` and
    `/search/…` keep their own paths, naming no owner to swap.

    The form has to resolve, which is ``resolve_github_id_paths`` in :mod:`backlot.main`.

    The id is the CORPUS's, not one minted from the spelling the request used: both segments
    resolve in any case, so hashing the caller's spelling would name an id nothing holds and 404
    the client that followed the url. Both spellings are already to hand — `_canonical_path_repo`
    has put the corpus's in ``path_params`` and the org route only answers for the one org.
    """
    parts = request.url.path.strip("/").split("/")
    path = request.url.path
    if parts[1:2] == ["repos"] and len(parts) >= 4:
        repo = request.path_params.get("repo") or parts[3]
        path = "/".join(["/github/repositories", str(synth.github_user_id(repo)), *parts[4:]])
    elif parts[1:2] == ["orgs"] and len(parts) >= 3:
        # the one org served, which is the spelling `_validate_path_owner` accepted this path for
        path = "/".join(
            ["/github/organizations", str(synth.github_user_id(_org(request))), *parts[3:]]
        )
    host = request.headers.get("host", "localhost")
    return f"{request.url.scheme}://{host}{path}"


def canonical_id_path(conn, org: str, path: str) -> str | None:
    """The login-keyed path an id-keyed one stands for, or ``None`` when the path is not one.

    The inverse of :func:`_page_base_url`, so that the page urls Backlot emits can be followed.
    Resolution is by id alone and says nothing about visibility — the route it lands on applies the
    caller's ACL, so a repository this caller cannot read 404s exactly as it does by name.

    An id that names NOTHING is still rewritten, with the id left where the name goes, so that this
    path answers in the order the named one does: :func:`_validate_path_owner` puts credentials
    ahead of existence, and resolving here first would let a caller with none tell an id the corpus
    holds (401) from one it does not (404) — and since the id is ``github_user_id(name)``, confirm
    a guessed name that way.

    A repository or organization id with nothing after it is read as real reads one: past any
    spaces, tabs, LFs, VTs, FFs and CRs in front of it, an optional `+` and an optional `0d` in
    either case, up to the first character that is neither an ASCII digit nor a `_` between two
    digits. A path under an id holding anything but ASCII digits is ``None`` and so answers the 404
    of a path no route matches. Measured against api.github.com on 2026-11-10, 2026-11-11 and
    2026-11-15 with a token, each request with its own cache-buster;
    `test_github_repository_id_leading_integer` and `test_github_organization_id_canonicalization`
    in ``tests/test_github.py`` hold the spellings sent.

    An id TWO repositories share names neither. `github_user_id` is `1000 + digest % 9_000_000` and
    so not injective — `repo485` and `repo4107` both hash to 7755679 — and answering with whichever
    name sorts first would walk a client onto another repository's page with nothing in the response
    to say so. :func:`store.container_spelling` settles the ambiguous spelling the same way.
    """
    parts = path.strip("/").split("/", 3)
    if len(parts) < 3 or parts[1] not in _ID_PATHS:
        return None
    tail = parts[3:]
    # A trailing slash survives the rewrite. `/repositories/{id}/` is real's 404, the same as the
    # `/repos/{owner}/{repo}/` it stands for, so dropping it with the rest of the stripping would
    # answer the resource on a spelling real refuses.
    slash = "/" if path.endswith("/") else ""
    if tail and not re.fullmatch(r"[0-9]+", parts[2]):
        return None
    read = re.match(r"[ \t\n\v\f\r]*\+?(?:0[dD])?([0-9]+(?:_[0-9]+)*)", parts[2])
    # compared as text, since `int()` refuses more than 4,300 digits
    digits = read.group(1).replace("_", "").lstrip("0") if read else ""
    if parts[1] == "organizations":
        named = org if str(synth.github_user_id(org)) == digits else parts[2]
        return "/".join(["/github/orgs", named, *tail]) + slash
    hits = [
        r["name"]
        for r in store.list_containers(conn, "github")
        if str(synth.github_user_id(r["name"])) == digits
    ]
    named = hits[0] if len(hits) == 1 else parts[2]
    return "/".join(["/github/repos", org, named, *tail]) + slash


def _link_response(link: str | None, body: list) -> Response:
    return JSONResponse(body, headers={"Link": link} if link else {})


def _clamp(page: int | None, per_page: int | None) -> tuple[int, int]:
    """The page and size a request pages by: `page` defaulted to 1, `per_page` to
    :data:`PER_PAGE_DEFAULT` and capped at :data:`PER_PAGE_MAX`, real's numbers rather than the
    server's settings."""
    return clamp_page(page, per_page, PER_PAGE_DEFAULT, PER_PAGE_MAX)


def _paged(
    request: Request, rows_total: int, extra: dict, body: list, page: int, per_page: int
) -> Response:
    link = github_link_header(
        _page_base_url(request),
        extra,
        page,
        per_page,
        rows_total,
        per_page_param=request.query_params.get("per_page"),
    )
    return _link_response(link, body)


def _paged_by_cursor(
    request: Request,
    rows_total: int,
    extra: dict,
    body: list,
    page: int | None,
    per_page: int,
    offset: int,
) -> Response:
    """:func:`_paged` for the one listing real pages by cursor rather than by offset — see
    :func:`backlot.pagination.github_cursor_link_header`."""
    link = github_cursor_link_header(
        _page_base_url(request), extra, page, per_page, rows_total, offset
    )
    return _link_response(link, body)


def _echo(request: Request, **params) -> dict:
    """The FILTERS a next-page url spells out: the ones the caller sent, in `_paged`'s shape.

    Real echoes a listing's filter only when the request carried it — `/pulls?per_page=1` links
    `per_page` and `page` alone where `?state=open&per_page=1` links `state=open` too, and an empty
    `?protected=` is echoed as well (measured on psf/requests and fastapi/fastapi). A default the
    handler applied is not one the caller asked for: echoing `state`'s `open` narrows the url a
    paginator follows, dropping the rows a `state=all` walk asked for.

    Filters only. `per_page` is `github_link_header`'s to write, and it applies the same rule to it:
    the caller's own spelling of the size when they named one, and nothing at all when they did not.
    """
    return {k: v for k, v in params.items() if k in request.query_params}


def _sent(request: Request, *names: str) -> dict:
    """The caller's own spelling of each of ``names`` it sent, for :func:`_echo`."""
    q = request.query_params
    return {n: q[n] for n in names if n in q}


def _enum_param(
    default: str | None, description: str, values: tuple[str, ...], *, alias: str | None = None
):
    """A query parameter declared as real's description declares it: `{type: string, enum: […]}`
    with the default real states, or none, under the route's own description.

    Written into the schema by hand rather than as a `Literal`: a `Literal` has FastAPI refuse a
    value outside it before the handler runs, and real refuses none of these parameters' values on
    any of the routes measured (see :data:`_ISSUE_ORDERING` and its siblings, and
    :func:`_invalid_issue_state` for the one parameter one route does refuse). ``alias`` is the
    wire name when the Python name cannot be it (`type`)."""
    return Query(
        default, alias=alias, description=description, json_schema_extra={"enum": list(values)}
    )


# --- sort and direction -------------------------------------------------------------
#
# Four listings take `sort` and `direction` (a repository's issues and its pulls, an organization's
# repositories and the token's own). GitHub's OpenAPI description declares each pair with an enum
# and a default, states the pull and repository listings' direction default in prose ("`desc` when
# sort is `created` or sort is not specified, otherwise `asc`"; "`asc` when using `full_name`,
# otherwise `desc`"), and is not what the wire answers in several cells. The wire is what a client
# meets, so each listing carries an `_Ordering` measured cell by cell against api.github.com on
# 2026-09-09 and 2026-09-10, three rows a page, against `psf/requests`, the `psf` organization and
# the token's own repositories; the cells the description gets right are not repeated below, the
# ones it does not are. Every value outside an enum was absorbed and answered 200 on every route
# measured; which order an absorbed value yields is the listing's own, and the last two fields of
# each `_Ordering` state it.

_DIRECTIONS = ("asc", "desc")


class _Ordering(NamedTuple):
    """How one listing reads `sort` and `direction`, as measured."""

    #: real's enum, in real's order
    sorts: tuple[str, ...]
    #: real's declared default, which is also the key of the order a request with no `sort` and no
    #: `direction` gets
    default: str
    #: whether that unsent order descends
    unsent_descending: bool
    #: the sorts that descend when sent with no `direction`; the rest ascend
    descends_when_sent: frozenset[str]
    #: what a `sort` outside the enum is read as: a sort name, applied with `direction` read as
    #: usual, or "unsent" for the unsent order with `direction` ignored
    unknown_sort: str
    #: what a `direction` outside the enum yields, `sort` kept: "asc", "desc", or "unsent" for the
    #: unsent order with `sort` dropped too
    unknown_direction: str


#: Issues: every sort descends unless told otherwise, so the unsent order is `sort=created`'s
#: (7620, 7619, 7618; `sort=updated` 7620, 7619, 7610 by `updated_at`; `sort=comments` 2966, 5797,
#: 1573; `direction=asc` 1, 2, 3; `sort=updated&direction=asc` 482, 2117, 1812 by `updated_at`
#: ascending). `sort=bogus`, `sort=bogus&direction=asc`, `direction=bogus` and
#: `sort=updated&direction=bogus` each answer the unsent order, so here an unknown value in either
#: parameter drops the other. `comments` orders by the issue's conversation comments AND, for a
#: pull seen through this listing, its review comments: 5797 (`comments: 105`, `review_comments:
#: 25`) sits between 2966 (211) and 1573 (122), which no single member orders. Ties keep the
#: unsent order whatever the direction: `sort=comments&direction=asc` answers 7620, 7619, 7618,
#: three rows at 0 comments, newest first, and on 2026-10-13 `labels=Bug&state=all&sort=updated`
#: answered 1703 before 1642, 1755 before 1746 and 1029 before 639, each pair sharing one
#: `updated_at`, with `direction=asc` and with `direction=desc`.
_ISSUE_ORDERING = _Ordering(
    sorts=("created", "updated", "comments"),
    default="created",
    unsent_descending=True,
    descends_when_sent=frozenset({"created", "updated", "comments"}),
    unknown_sort="unsent",
    unknown_direction="unsent",
)

#: Pulls: newest first with no `sort` (7619, 7616, 7609), and OLDEST first the moment one is sent:
#: `sort=created` 4, 8, 10, where the description says `desc` for exactly that case; `sort=updated`
#: 519, 929, 1350 by `updated_at` ascending; `sort=popularity` 10, 15, 42, each at 0 comments, and
#: `direction=desc` with it 5797, 3014, 2567, the same conversation-plus-review count the issue
#: listing's `comments` orders by; `sort=long-running` 3335, 3443, 3900, closed pulls from 2016 in
#: `created_at` order with `state=all`, and 5922, 6166, 6185 with `state=open`, pulls with no
#: activity since 2021, so the filter the description attaches to it ("open for more than a month
#: and have had activity within the past month") is not applied on the wire and is not applied
#: here. `direction=asc` alone 4, 8, 10. `sort=bogus` 4, 8, 10 and `sort=bogus&direction=desc`
#: 7619, 7616, 7609, so an unknown sort is read as `created` with the direction honoured;
#: `direction=bogus` alone the unsent order and `sort=updated&direction=bogus` 7025, 7026, 6675,
#: the `direction=desc` order, so an unknown direction is `desc` with the sort kept. Pulls that
#: share an `updated_at` are ordered by number in the direction asked: on 2026-10-13, with
#: `state=all&per_page=100`, the first page of `sort=updated` held 27 such groups, each lowest
#: number first (192 before 196), and that of `sort=updated&direction=desc` 4, each highest number
#: first (7543 before 7520).
_PULL_ORDERING = _Ordering(
    sorts=("created", "updated", "popularity", "long-running"),
    default="created",
    unsent_descending=True,
    descends_when_sent=frozenset(),
    unknown_sort="created",
    unknown_direction="desc",
)

#: An organization's repositories: OLDEST first with no `sort` (`requests`, `cachecontrol`,
#: `pyperf`, created 2011, 2013, 2016, the `sort=created&direction=asc` order), newest first the
#: moment `sort=created` is sent (`wiki`, `blog`, `organizer-toolkit`), as `direction=desc` alone
#: is; `sort=updated` and `sort=pushed` descend (`black`, `requests`, `advisory-database` by
#: `updated_at`; `advisory-database`, `cachecontrol`, `requests` by `pushed_at`); `sort=full_name`
#: ascends (`.github`, `advisory-database`, `black`) and `direction=desc` reverses it (`wiki`,
#: `webassembly`, `user-success-wg`). `sort=bogus` answers the `sort=created` order;
#: `direction=bogus` alone the unsent order, `sort=pushed&direction=bogus` `bpo-django-gae2django`,
#: `bpo-rietveld`, `packaging-wg`, the least recently pushed, and `sort=full_name&direction=bogus`
#: `.github`, `advisory-database`, `black`, so an unknown direction is `asc` with the sort kept.
_ORG_REPO_ORDERING = _Ordering(
    sorts=("created", "updated", "pushed", "full_name"),
    default="created",
    unsent_descending=False,
    descends_when_sent=frozenset({"created", "updated", "pushed"}),
    unknown_sort="created",
    unknown_direction="asc",
)

#: The token's own repositories: the description declares `default: full_name`, and with no `sort`
#: real answers an order that is neither the names' nor `created_at`'s nor `pushed_at`'s (the first
#: four created 2026-07, 2026-09, 2026-03, 2026-08 and pushed 09-02, 09-05, 08-15, 08-31), and
#: `sort=full_name` the same first three, which are not in full-name order either; Backlot answers
#: the declared default, name order, for both. `sort=created` newest first; `sort=bogus` the same;
#: `sort=created&direction=bogus` newest first too. `direction=bogus` alone answers what
#: `direction=desc` answers, the REVERSE of the unsent order, and a second unknown value answers
#: the same, so an unknown direction is read as `desc` whether or not a sort was sent. That is this
#: listing alone: the three above answer their unsent order for a bare unknown direction, which is
#: why the cell is measured here rather than carried over. `type=bogus` and `visibility=bogus` keep
#: every repository. The names are left out because this listing is one token's own: a reader
#: cannot reach it with them, and the dates carry the claim on their own.
_USER_REPO_ORDERING = _Ordering(
    sorts=("created", "updated", "pushed", "full_name"),
    default="full_name",
    unsent_descending=False,
    descends_when_sent=frozenset({"created", "updated", "pushed"}),
    unknown_sort="created",
    unknown_direction="desc",
)


def _order(request: Request, spec: _Ordering) -> tuple[str, bool]:
    """The `(sort, descending)` a listing applies to the request, read off the query as sent.

    Read off the query rather than off the declared parameters because sent and unsent differ on
    the wire (a pull listing with `sort=created` is the reverse of one without), and FastAPI hands
    the handler the default for both."""
    q = request.query_params
    sort, direction = q.get("sort"), q.get("direction")
    unsent = (spec.default, spec.unsent_descending)
    if direction is not None and direction not in _DIRECTIONS:
        if spec.unknown_direction == "unsent":
            return unsent
        if sort is None:
            key = spec.default
        elif sort in spec.sorts:
            key = sort
        elif spec.unknown_sort == "unsent":
            return unsent
        else:
            key = spec.unknown_sort
        return key, spec.unknown_direction == "desc"
    if sort is not None and sort not in spec.sorts:
        if spec.unknown_sort == "unsent":
            return unsent
        sort = spec.unknown_sort
    if sort is None:
        if direction is None:
            return unsent
        return spec.default, direction == "desc"
    if direction is not None:
        return sort, direction == "desc"
    return sort, sort in spec.descends_when_sent


def _ordered(items: list, keys: dict[str, Callable], spec: _Ordering, sort: str, descending: bool):
    """``items`` in the unsent order, then stably by the sort asked for: a tie under the sort keeps
    the unsent order whatever the direction, as measured on the issue listing (see
    :data:`_ISSUE_ORDERING`)."""
    rows = sorted(items, key=keys[spec.default], reverse=spec.unsent_descending)
    rows.sort(key=keys[sort], reverse=descending)
    return rows


def _created_ts(row) -> int:
    return row["created_ts"] or synth.epoch(_seed(row))


def _updated_ts(row) -> int:
    return row["updated_ts"] or _created_ts(row) + 3600


def _closed_ts(row) -> int | None:
    return row["closed_ts"] or (_updated_ts(row) if row["state"] == "closed" else None)


def _issue_sort_keys(
    conn, repo: str, sort: str, ids, *, updated_keeps_unsent: bool = False
) -> dict[str, Callable]:
    """The sort keys of the issue and pull listings, over the store's rows.

    The timestamps are the ones the bodies serve (:func:`_shared_obj` reads the same two functions).
    `created` breaks a same-second tie by number, and so does `updated` on the pull listing, so that
    number reverses with the direction (see :data:`_PULL_ORDERING`). The issue listing passes
    ``updated_keeps_unsent``, which makes `updated` the timestamp alone, so rows that share an
    `updated_at` keep the unsent order, newest first, in either direction (see
    :data:`_ISSUE_ORDERING`). `comments` and `popularity` are one key: both order by the
    conversation and review comments added together, which is the count real orders by (see
    :data:`_ISSUE_ORDERING`), read in one query for the repository and only when asked for.
    `long-running` is `created` with no filter (see :data:`_PULL_ORDERING`).

    ``ids`` scopes that count to the comments the caller is served, so a row's position is the
    position its own served numbers put it in (see :func:`store.github_comment_counts`)."""
    counts = (
        store.github_comment_counts(conn, repo, ids) if sort in ("comments", "popularity") else {}
    )

    def created(row):
        return _created_ts(row), row["number"]

    def updated(row):
        ts = _updated_ts(row)
        if updated_keeps_unsent:
            return ts
        return ts, row["number"]

    def comments(row):
        return counts.get(row["number"], 0)

    return {
        "created": created,
        "updated": updated,
        "comments": comments,
        "popularity": comments,
        "long-running": created,
    }


def _repo_timestamps(name: str) -> tuple[int, int, int]:
    """A repository's `(created, updated, pushed)`, derived as :func:`_repo_obj` has always derived
    them: the epoch of the name and two fixed offsets from it, so the three orders they give are
    one order."""
    ts = synth.epoch("repo:" + name)
    return ts, ts + 3600, ts + 7200


#: The `vary` api.github.com sent on the repository and its issue and tag listings, spelt as it
#: sent it, with no space after `X-GitHub-OTP`. Measured against api.github.com on 2026-12-07 (UTC)
#: on public repositories, as on the repository on 2026-11-28, with a token and no `Accept`; the
#: 200 and the 304 alike carried it.
VALIDATED_VARY = (
    "Accept, Authorization, Cookie, X-GitHub-OTP,Accept-Encoding, Accept, X-Requested-With"
)

#: The `vary` api.github.com sent on a contents file, with a space after `X-GitHub-OTP`, measured
#: as :data:`VALIDATED_VARY` was on 2026-12-07: the 200 and the 304 of `README.md` of
#: `psf/requests` carried it, and so did the 200 of each of 20 files under its `src/requests`.
CONTENTS_VARY = (
    "Accept, Authorization, Cookie, X-GitHub-OTP, Accept-Encoding, Accept, X-Requested-With"
)

#: The headers of a 200 that its 304 leaves out: measured against api.github.com on 2026-11-28
#: (UTC), the 304 of each route :func:`validators` serves had an empty body and no `content-type`
#: and no `x-github-media-type`, and kept the `etag`, the `vary` and, where the 200 had one, the
#: `last-modified`. On 2026-12-07 none of those 304s had a `content-length`, and the 304 of the
#: issue and tag listings had no `link` where their 200 had one.
NOT_MODIFIED_DROPS = (b"content-type", b"content-length", b"link", b"x-github-media-type")


def accepts_gzip(request: Request) -> bool:
    """Whether real gzips a 200 for ``request``'s `Accept-Encoding`, which the first member whose
    coding is `gzip`, in any case, decides: gzip with no parameter or with a `q` of 0.001 to 1 in
    at most three decimals, and no gzip with a `q` of 0, a `q` it cannot read or any parameter but
    `q`. Another coding is not read, `*` and `x-gzip` among them, and two `Accept-Encoding` lines
    are read as one list in their order. Measured against api.github.com on 2026-12-09 (UTC) with
    `GET` and a token that resolves, each spelling on its own cache-busted URL, on
    `/repos/psf/requests` and, for `*`, on its issue and tag listings too.
    """
    for value in request.headers.getlist("accept-encoding"):
        for member in value.split(","):
            coding, _, parameters = member.partition(";")
            if coding.strip(" \t").lower() == "gzip":
                weight = re.fullmatch(
                    r"[ \t]*(?:q=(0(?:[.][0-9]{0,3})?|1(?:[.]0{0,3})?)[ \t]*)?",
                    parameters,
                    re.IGNORECASE,
                )
                return weight is not None and float(weight[1] or "1") > 0
    return False


class Validators(NamedTuple):
    """What real puts on the 200 of a route :func:`validators` serves: the `etag`, the
    `last-modified` where it has one, the `vary`, and whether real gzips the 200 for an
    `Accept-Encoding` that takes gzip (``backlot.main.report_github_validators``)."""

    etag: str
    last_modified: str | None
    vary: str
    gzips: bool


def validates(endpoint: Callable) -> bool:
    """Whether a `GET` to ``endpoint`` carries the validators :func:`validators` names."""
    return endpoint in (
        get_repo,
        list_issues,
        list_tags,
        get_contents,
        get_contents_root,
        get_org,
        list_repos,
        list_user_repos,
        get_issue,
        issue_comments,
        get_issue_comment,
        list_pulls,
        get_pull,
        pull_reviews,
        pull_review_comments,
        pull_commits,
        pull_files,
        commit_statuses,
        get_git_ref,
        get_tree,
        get_blob,
        list_branches,
        get_branch,
        get_commit,
        get_readme,
    )


def validators(endpoint: Callable, path_params: dict, body: bytes) -> Validators | None:
    """The validators real puts on the 200 of ``endpoint``'s JSON ``body``, or None for an answer it
    carries none on.

    Measured against api.github.com on 2026-11-28 (UTC), on a public repository:
    `repos/{owner}/{repo}`, its issue listing, its tag listing and `contents/README.md` each had a
    strong `etag`, a quoted 64-hex value on the first three and a quoted 40-hex one on the file; the
    repository and the tag listing had a `last-modified` that equalled the repository's
    `updated_at`, the file had one too, and the issue listing had none. How real computes the 64-hex
    value is not known; here it is the SHA-256 of the body, so the tag changes with the body, as a
    validator must. A file's 40-hex value is its blob `sha`, as real's was on each of 20 files under
    `src/requests` of `psf/requests` on 2026-12-07 (UTC). Nothing measured says what real's file
    `last-modified` is, which is a commit's date there and no commit date here, so it is the
    repository's `pushed_at`, the time of the one snapshot commit Backlot keeps. A file in a media
    type other than JSON is not measured and is left without.

    Measured against api.github.com on 2026-12-07 (UTC) with a token that resolves, on
    `psf/requests` and the organization `psf`, the 200 of each of 21 more routes had a strong
    `etag`: a quoted 40-hex value on a directory listing of `contents` and on `readme`, and a
    quoted 64-hex value on `orgs/{org}`, `orgs/{org}/repos`, `user/repos` and, under the
    repository, `issues/{number}`, `issues/{number}/comments`, `issues/comments/{id}`, `pulls`,
    `pulls/{number}` and its `reviews`, `comments`, `commits` and `files`, `statuses/{sha}`,
    `git/ref/{ref}`, `git/trees/{ref}`, `git/blobs/{sha}`, `branches`, `branches/{branch}` and
    `commits/{ref}`. Ten of them had a `last-modified` too: `orgs/{org}`, `issues/{number}`,
    `pulls/{number}` and its `commits` and `files`, `git/ref/{ref}`, `git/trees/{ref}`, the
    `contents` directory, `commits/{ref}` and `readme`. `readme` is a file, so its 40-hex value is
    its blob `sha`. On 2026-12-14 (UTC) `contents`, `contents/src` and `contents/src/requests` of
    `psf/requests` each had the `sha` of the root tree of the commit `main` names as its `etag`,
    so a directory listing here has the repository's tree `sha` (:func:`_repo_tree_sha`). The same
    day each of the 21 but `pulls/{number}` and `contents` carried :data:`VALIDATED_VARY` and
    gzipped its 200 for an `Accept-Encoding` of `gzip`; those two, and `contents/src` and
    `contents/src/requests`, carried :data:`CONTENTS_VARY` and were not gzipped, as a contents file
    is not.
    """
    if endpoint in (get_contents, get_contents_root, get_readme):
        try:
            answer = json.loads(body)
        except ValueError:
            return None
        pushed = _http_date(_repo_timestamps(path_params["repo"])[2])
        if isinstance(answer, list):
            tree = f'"{_repo_tree_sha(path_params["repo"])}"'
            return Validators(tree, pushed, CONTENTS_VARY, False)
        if not isinstance(answer, dict) or answer.get("type") != "file" or "sha" not in answer:
            return None
        if endpoint is get_readme:
            return Validators(f'"{answer["sha"]}"', pushed, VALIDATED_VARY, True)
        return Validators(f'"{answer["sha"]}"', pushed, CONTENTS_VARY, False)
    etag = f'"{hashlib.sha256(body).hexdigest()}"'
    if endpoint is list_issues:
        return Validators(etag, None, VALIDATED_VARY, True)
    if endpoint in (get_repo, list_tags):
        updated = _http_date(_repo_timestamps(path_params["repo"])[1])
        return Validators(etag, updated, VALIDATED_VARY, True)
    last_modified = _last_modified(endpoint, path_params, body)
    if endpoint is get_pull:
        return Validators(etag, last_modified, CONTENTS_VARY, False)
    return Validators(etag, last_modified, VALIDATED_VARY, True)


def _last_modified(endpoint: Callable, path_params: dict, body: bytes) -> str | None:
    """The `last-modified` of the 200 of one of the 21 routes :func:`validators` names for
    2026-12-07, or None on the eleven of them real put none on.

    Which routes carry one is measured; what real's value is was not. Here an issue and a pull
    request take their own `updated_at`, as the repository's `last-modified` is its `updated_at`.
    An organization carries no date of its own, so its value is derived from its name as a
    repository's dates are (:func:`_repo_timestamps`). A pull request's commits and files, a ref, a
    tree and a commit take the repository's `pushed_at`, the time of the one snapshot commit
    Backlot keeps, as a contents file does.
    """
    if endpoint is get_org:
        return _http_date(synth.epoch("org:" + path_params["org"]))
    if endpoint in (get_issue, get_pull):
        try:
            updated = json.loads(body)["updated_at"]
        except (ValueError, KeyError, TypeError):
            return None
        return format_datetime(
            datetime.strptime(updated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc),
            usegmt=True,
        )
    if endpoint in (pull_commits, pull_files, get_git_ref, get_tree, get_commit):
        return _http_date(_repo_timestamps(path_params["repo"])[2])
    return None


def _http_date(ts: int) -> str:
    return format_datetime(synth.utc_datetime(ts), usegmt=True)


def is_not_modified(
    request: Request, endpoint: Callable, etag: str, last_modified: str | None
) -> bool:
    """Whether a `GET` to ``endpoint`` carrying ``etag`` and ``last_modified`` is answered with a
    304: the conditional request RFC 9110 (13.1.2, 13.1.3) describes, which api.github.com answered
    on 2026-11-28 (UTC) on the repository, its issue and tag listings and a contents file.

    An `If-None-Match` of `*` or naming the answer's `etag`, weakly or not, matched on all four. A
    value that named another tag (`"bogus"`) did not, and drew the 200. An `If-Modified-Since` at
    or after the answer's `last-modified` matched where it had one (`Sat, 03 Oct 2099 00:00:00 GMT`
    on the repository, a 304); one before it (1990), one that is no date (`garbage`) and any on the
    issue listing, which has none, drew the 200. An `If-None-Match` that is sent is the only one
    read, as RFC 9110 has it and as real answered on 2026-12-07 (UTC): `"bogus"` sent with an
    `If-Modified-Since` of 2099 drew the 200 on all four. An empty one sent with that date drew the
    200 on the repository and the tag listing, and the 304 on `README.md`, `src/requests/api.py` and
    `src/requests/models.py` of `psf/requests`, so it is read as sent on the repository and its
    listings and as absent on a contents file. Measured on 2026-12-14 (UTC), a `W/`-prefixed tag
    did not match on `pulls/{number}`, and an empty `If-None-Match` was likewise read as absent
    on the contents directory and on `pulls/{number}`.
    """
    none_match = ",".join(request.headers.getlist("if-none-match")).strip(" \t")
    if none_match or (
        "if-none-match" in request.headers
        and endpoint not in (get_contents, get_contents_root, get_pull)
    ):
        if none_match == "*":
            return True
        if endpoint is get_pull:
            sent = (tag.strip(" \t") for tag in none_match.split(","))
        else:
            sent = (tag.strip(" \t").removeprefix("W/") for tag in none_match.split(","))
        return etag in sent
    since = request.headers.get("if-modified-since")
    if since is None or last_modified is None:
        return False
    try:
        return parsedate_to_datetime(since) >= parsedate_to_datetime(last_modified)
    except (TypeError, ValueError):
        return False


def _repo_sort_keys(owner: str) -> dict[str, Callable]:
    """The sort keys of the two repository listings, over repository names."""
    return {
        "created": lambda name: (_repo_timestamps(name)[0], name),
        "updated": lambda name: (_repo_timestamps(name)[1], name),
        "pushed": lambda name: (_repo_timestamps(name)[2], name),
        "full_name": lambda name: f"{owner}/{name}",
    }


#: `type` on an organization's repositories and `visibility` on the token's own, as the description
#: declares them (`enum` in its order, `default: all`, read 2026-09-10). `type=forks` answers the
#: forks alone (`matterbridge-configuration`, `httpbin`, `plausible-analytics` for `psf`, each
#: `fork: true`), `type=member` answers `[]` for `psf`, `type=sources` and `type=bogus` every
#: repository, measured the same days as the orders above.
_ORG_REPO_TYPES = ("all", "public", "private", "forks", "sources", "member")
_USER_REPO_VISIBILITIES = ("all", "public", "private")


def _keeps_nothing(private: bool) -> bool:
    """A filter that keeps no repository at all.

    A named function rather than a lambda so :func:`_repo_page` can recognise it: this filter's
    answer does not depend on `private`, so reading the ACL to compute one would be a query per
    visible repository whose every row is then discarded.
    """
    return False


def _repo_type_keeps(value: str | None) -> Callable[[bool], bool] | None:
    """The filter `type=value` applies to a repository's `private` flag, or ``None`` for one that
    keeps every repository.

    `public` and `private` select on the one fact a corpus states about a repository's kind, the
    ACL (see :func:`_repo_obj`). Every repository here is one the organization owns outright and
    none is a fork, which the repository object says of each (`fork: false`), so `forks` and
    `member` keep none and `sources` keeps every one; `all`, no value and a value outside the enum
    keep every one too, as measured."""
    if value in ("public", "private"):
        return lambda private: private == (value == "private")
    if value in ("forks", "member"):
        return _keeps_nothing
    return None


def _repo_visibility_keeps(value: str | None) -> Callable[[bool], bool] | None:
    """The filter `visibility=value` applies to a repository's `private` flag, or ``None`` for
    `all`, no value and a value outside the enum, which keep every repository."""
    if value in ("public", "private"):
        return lambda private: private == (value == "private")
    return None


# The whitespace an issue search `q` is split on: Python's `\s` without the separators
# U+001C-U+001F, the line :func:`odata.is_blank` draws. Every run collapses to one space, so the
# ends are stripped of spaces only and a separator at an end stays free text.
_GH_Q_WS = re.compile(r"[^\S\x1c-\x1f]+")
# A qualifier as an issue search reads one, with the `-` that negates it, and what it follows in
# the first group: the start of `q` or a space, a tab, LF, CR, FF or VT, with the `"` between them
# when no later `"` closes it, or a quoted run. After U+00A0, U+001C, `-`, `.`, `,`, `(` or `)` it
# is free text, and the last alternative keeps a quoted run, with what looks like a qualifier
# inside it, as free text too (see :func:`search_issues`). The key may hold a `-`, so
# `review-requested:` is read as one qualifier. No key the issue search applies has a `-`, so the
# count can leave those qualifiers out (see :func:`_search_counted_chars`). A quoted value ends at
# its closing `"` and any other at the next space, and only a key read can have none, as in
# `created:`. `%s` takes the keys read, and a word with another key ends at any whitespace a
# qualifier may follow: beside `timeout`, real read the `repo:` of `refill:tick` and of `LABEL:Bug`,
# a tab and `repo:psf/nope-zzqx`, a 422, and not the one after `refill:tick` and U+00A0, at 0
# (measured 2026-12-22, UTC).
_GH_OP = (
    r'((?<![^ \t\n\r\f\v])(?:"(?![^"]*"))?|"[^"]*")(-)?(?:(%s)|[\w-]+):'
    r'("[^"]*"|(?(3)[^ ]*|[^ \t\n\r\f\v]+))|"[^"]*"'
)
# The quoted and bare runs :func:`_search_counted_chars` counts in an issue search.
_GH_TERM = re.compile(r'"([^"]*)"|(\S+)')
# The issue-search qualifiers read by :func:`_issue_value_tests`, with those that narrow nothing.
_GH_ISSUE_VALUE_QUALS = set(
    "created updated closed comments assignee milestone no archived language sort has".split()
)
# The value qualifiers whose negation keeps what the plain form leaves out. `-no:`, `-has:` and
# `-sort:` narrow nothing, and `-archived:` and `-language:` stay free text.
_GH_ISSUE_VALUE_NEGATED = {"created", "updated", "closed", "comments", "assignee", "milestone"}
# A key outside the issue-search vocabulary stays free text.
_GH_ISSUE_QUALS = {
    *("repo", "is", "state", "type", "label", "author", "in", "org", "user"),
    *_GH_ISSUE_VALUE_QUALS,
}
# The issue-search qualifiers whose negation is read as one (see :func:`_issue_negations`).
_GH_ISSUE_NEGATABLE = {
    *("is", "state", "type", "label", "author", "in"),
    *_GH_ISSUE_VALUE_NEGATED,
    *("no", "has", "sort"),
}
# The negated qualifiers an issue search applies, each with how a value is compared with another:
# in any case, or as written.
_GH_ISSUE_NEGATION_FOLDS = {"label": str.lower, "author": str.lower, "state": str, "is": str.lower}


def _parse_q(
    q: str,
    keys: set[str],
    negatable: set[str] = frozenset(),
    *,
    preserve_spacing=False,
    reads: Callable[[str, str], bool] = lambda name, value: bool(value),
) -> tuple[str, dict]:
    """Split an issue search `q` into (free_text, qualifiers), honoring the keys in `keys` as
    written. Everything else is free text, matched full-text, a separator U+001C-U+001F among it:
    real searches for one beside a qualifier (see :func:`search_issues`). The end of `q` is first
    stripped of the whitespace a qualifier may follow, so a value ending `q` does not take it in.

    A `-` starting a qualifier whose key is in `negatable` negates it, and the value is kept
    under the key with a `-` before it (`-label:bug` as ``{"-label": ["bug"]}``). Under a key
    outside `negatable` the `-` stays as free text and the qualifier is read as written.

    ``reads`` answers whether a qualifier, named with its `-`, is read with the value it has. One
    that is not stays free text whole, and by default that is one with no value."""
    quals: dict[str, list[str]] = {}

    def _take(m):
        before, minus, key, value = m.groups()
        if key is not None and reads((minus or "") + key, value):
            negated = minus is not None
            name = "-" + key if negated and key in negatable else key
            quals.setdefault(name, []).append(value.strip('"'))
            return before + ("- " if negated and key not in negatable else " ")
        return m.group(0)

    op = re.compile(_GH_OP % "|".join(sorted(keys)))
    free = op.sub(_take, q.rstrip(" \t\n\r\f\v"))
    if not preserve_spacing:
        free = _GH_Q_WS.sub(" ", free).strip(" ")
    return free, quals


# The qualifiers real reads in an issue search that can stay free text here. Each was served
# beside a word of 256 `a` (measured against api.github.com on 2026-12-16), so the count below
# leaves them out. `field.priority:`, `blocked-by:`, `hash:`, `visibility:`, `locked:`, `app:`,
# `title:` and `body:` were refused there, and are counted, and so was `LINKED:pr` (measured
# 2026-12-21, UTC): a key is read as written.
_GH_ISSUE_UNAPPLIED: set[str] = set(
    """archived assignee base closed commenter comments created draft has head interactions
    involves language linked mentions merged milestone no parent-issue project reactions reason
    review review-involves review-requested reviewed-by sort status sub-issue
    team-review-requested-user updated user-review-requested""".split()
)


def _search_counted_chars(free: str) -> int:
    """The characters of ``free``, the free text :func:`_parse_q` returns, that count against an
    issue search's bound of 256.

    Measured against api.github.com on 2026-12-15 and 2026-12-16, beside `repo:psf/requests`, each
    length below the longest served:

    - one run counts as it is spelt, its quotes included, and by the character: 256 `a`, 가 or
      U+1F600, and 254 `a` in quotes
    - from two runs on the count is the length of `(a & b & c)`, the quotes left out: `a*100 b*151`,
      `"a*50 b*47" c*153`, and four words of 50, 50, 50 and 95
    - with an upper-case `AND`, `OR` or `NOT` among the words the text counts as it is spelt:
      `a*100 OR b*152`, `NOT a*252`
    - a qualifier is not counted, one that stays free text here among them
      (`_GH_ISSUE_UNAPPLIED`), nor is a `"` that nothing closes: `"a*256`, `a*100 "b*151`"""
    free, _ = _parse_q(free, _GH_ISSUE_UNAPPLIED, _GH_ISSUE_UNAPPLIED)
    if free.count('"') % 2:
        free = "".join(free.rsplit('"', 1))
    runs = [quoted or bare for quoted, bare in _GH_TERM.findall(free)]
    if len(runs) < 2 or not {"AND", "OR", "NOT"}.isdisjoint(free.split()):
        return len(free)
    return len(" & ".join(runs)) + 2


#: The `is:` values an issue search applies, `public` and `private` aside, each with the rows it
#: keeps; a value outside them keeps none, and a `type:` value is read as an `is:` one when it is
#: `issue` or `pr`. Measured against api.github.com on 2026-12-15 beside
#: `repo:psf/requests timeout`, which alone answered 843: `is:unmerged` answered 71 and
#: `is:issue is:unmerged` 0, `is:draft` 4, `is:locked` 767, `is:unlocked` 76, `is:public` 843,
#: and `is:private`, `is:bogus`, `type:open`, `type:merged` and `type:bogus` 0; `is:UNMERGED`,
#: `is:DRAFT`, `is:PUBLIC`, `is:UNLOCKED`, `is:PRIVATE` and `type:PUBLIC` answered 71, 4, 843,
#: 76, 0 and 0 (measured 2026-12-21, UTC). Every row here is served unlocked and every pull as no
#: draft, so `is:locked` and `is:draft` keep none.
_GH_ISSUE_IS: dict[str, Callable[..., bool]] = {
    "issue": lambda row: row["kind"] != "pull_request",
    "pr": lambda row: row["kind"] == "pull_request",
    "open": lambda row: row["state"] == "open",
    "closed": lambda row: row["state"] == "closed",
    "merged": lambda row: bool(row["merged_at"]),
    "unmerged": lambda row: row["kind"] == "pull_request" and not row["merged_at"],
    "unlocked": lambda row: True,
}
_GH_ISSUE_TYPES = ("issue", "pr")
#: The negated `is:` values an issue search applies, each with the rows it keeps (see
#: :func:`_issue_negations`). No pull is a draft, so `-is:draft` keeps every pull and no issue.
_GH_ISSUE_NOT_IS: dict[str, Callable[..., bool]] = {
    "merged": lambda row: not row["merged_at"],
    "unmerged": lambda row: row["kind"] != "pull_request" or bool(row["merged_at"]),
    "draft": lambda row: row["kind"] == "pull_request",
}


def _issue_negations(quals: dict) -> dict:
    """The qualifiers an issue search applies once its negated ones are read as real reads them.

    Measured against api.github.com on 2026-12-14, one `GET /search/issues` per `q` beside
    `repo:psf/requests timeout`, which alone answered 843:

    - `-label:Bug` answered 818, the 843 less the 25 of `label:Bug`, and `-label:bug` the same;
      `-author:kennethreitz` and `-author:KENNETHREITZ` 835, less the 8 of `author:kennethreitz`;
      `-is:merged` and `-is:MERGED` 789, less the 54 of `is:merged`; `-state:open` 803 and
      `-state:closed` 40
    - `-state:OPEN` answered 843, as `state:OPEN` answers 0, and `state:closed -state:CLOSED` the
      803 of `state:closed`: a negated state is matched as written
    - `-is:pr`, `-is:issue`, `-is:open`, `-is:closed`, `-type:pr`, `-type:issue` and
      `-in:title` each answered 843, as if they were not there, and `is:issue -is:issue` the 718
      of `is:issue`
    - beside a negation, the same qualifier with the same value is dropped: `label:Bug -label:Bug`
      and `-label:bug label:Bug` answered the 818 of `-label:Bug`,
      `author:kennethreitz -author:KENNETHREITZ` 835, `is:merged -is:merged` 789 and
      `state:closed -state:closed` 40, where `label:Bug -label:Planned` answered 20 of the 25
    - `-is:draft` answered 121, the 125 of `is:pr` less the 4 of `is:draft`, and `-is:unmerged`
      772, less the 71 of `is:unmerged`, where `-is:locked`, `-is:private`, `-is:public`,
      `-is:bogus` and `-type:bogus` each answered 843 (measured 2026-12-15); `-is:DRAFT` and
      `is:draft -is:draft` answered the 121, `is:issue -is:draft` 0, `-is:UNMERGED` and
      `is:unmerged -is:unmerged` the 772, and `-is:unlocked`, `-type:open` and `-type:merged` 843
      (measured 2026-12-21, UTC)

    So `-is:` keeps only the values of :data:`_GH_ISSUE_NOT_IS`, and `-type:`, `-in:`, `-no:`,
    `-has:` and `-sort:` keep nothing. Measured against api.github.com GET /search/issues on
    2026-12-26 beside `repo:psf/requests timeout` (843): `-created:>2020-01-01` answered 614,
    `-created:2019-11-14` 842, `-created:2020-01-01..2021-01-01` 792, `-updated:>2020-01-01` 39,
    `-closed:>2020-01-01` 603, `-comments:>10` 634, `-comments:14` 828, `-assignee:kennethreitz`
    837, `-assignee:*` 825 and `-milestone:nope` 843, each the complement of its plain form;
    `-milestone:"3.0.0"` answered 4181 of 4209 on `repo:psf/requests is:issue`, and
    `-milestone:Backlog` and `-milestone:bAcKlOg` both answered 255 of 269 on
    `repo:microsoft/vscode is:issue created:2020-01-01..2020-01-07`.
    `-created:>2020-01-01 -comments:>10` answered 421, and `-assignee:kennethreitz -assignee:Lukasa`
    830. `-no:label`, `-no:assignee`, `-no:milestone`, `-no:bogus`, `-has:label` and `-sort:updated`
    each answered 843, while `-archived:false` and `-language:python` answered 0."""
    out = {
        k: v for k, v in quals.items() if not k.startswith("-") or k[1:] in _GH_ISSUE_VALUE_NEGATED
    }
    for key, fold in _GH_ISSUE_NEGATION_FOLDS.items():
        negated = quals.get("-" + key, [])
        if key == "is":
            negated = [v for v in negated if v.lower() in _GH_ISSUE_NOT_IS]
        if negated:
            dropped = {fold(v) for v in negated}
            out[key] = [v for v in out.get(key, []) if fold(v) not in dropped]
            out["-" + key] = negated
    return out


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


#: The runs of digits a date qualifier takes besides a year, by length: each has to spell a day.
_DAY_DIGITS = {5: "%y%j", 6: "%y%m%d", 8: "%Y%m%d"}


def _iso_span(text: str) -> tuple[int, int]:
    """The half-open Unix timestamp range for a year, month, day, or ISO date-time.

    A longer run of digits that spells a day is read as a count from 1970, so as a moment before any
    issue: on api.github.com GET /search/issues (2026-12-28), beside `repo:psf/requests timeout`
    (843), `created:>20191114`, `created:>200101` and `created:>19365` each answered 843,
    `created:20191114`, `created:<20191114` and `created:2019-01-01..20191114` 0, and
    `-created:20191114` 843. `20191314`, `19366`, `2020001` and `1577836800` were each the 422."""
    try:
        if form := _DAY_DIGITS.get(len(text) if re.fullmatch(r"[0-9]+", text) else 0):
            if datetime.strptime(text, form).strftime(form) != text:
                raise ValueError
            return int(text), int(text) + 1
        if form := re.fullmatch(r"([0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?", text):
            year, month, day = form.groups()
            first = date(int(year), int(month or 1), int(day or 1))
            start = (first - _UNIX_EPOCH.date()).days * 86400
            if day:
                days = 1
            elif month:
                days = monthrange(first.year, first.month)[1]
            else:
                days = 365 + isleap(first.year)
            return start, start + days * 86400
        if not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            raise ValueError
        when = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(text) from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    start = (when - _UNIX_EPOCH) // timedelta(seconds=1)
    return start, start + 1


def _integer_span(text: str) -> tuple[int, int]:
    """The half-open range covering one integer count."""
    if not re.fullmatch(r"[0-9]{1,18}", text):
        raise ValueError(text)
    value = int(text)
    return value, value + 1


def _issue_span(value: str, read: Callable[[str], tuple[int, int]]) -> tuple[float, float]:
    """Read a single value, a comparison, or a range with optional open endpoints.

    A month or a year is compared whole: on api.github.com GET /search/issues (2026-12-26), beside
    `repo:psf/requests timeout`, which alone answered 843, `created:2019-11` answered 8, `<` it 602,
    `<=` it 610 and `>` it 233. A range took `*` at either end, and the 422 named the endpoint it
    could not read."""
    first, dots, last = value.partition("..")
    if dots and first and last:
        start = float("-inf") if first == "*" else read(first)[0]
        end = float("inf") if last == "*" else read(last)[1]
        return start, end
    sign = re.match(r"[<>]=?|", value)[0]
    start, end = read(value[len(sign) :])
    if not sign:
        return start, end
    edge = start if sign in ("<", ">=") else end
    return (float("-inf"), edge) if sign[0] == "<" else (edge, float("inf"))


def _issue_date_span(value: str) -> tuple[float, float] | None:
    """Return the timestamp range, or None for date forms GitHub reads as free text."""
    try:
        return _issue_span(value, _iso_span)
    except ValueError as unread:
        # `=2019-11-14`, `..2019-11-14` and `2019-11-14..` each answered 0 at 200 on
        # api.github.com on 2026-12-26, where `2019-11-14` answered 1.
        if re.fullmatch(r"=.*|[.]{2}.*|.*[.]{2}", str(unread)):
            return None
        raise


def _issue_count_span(value: str) -> tuple[float, float]:
    """Return the count range for an issue search qualifier."""
    return _issue_span(value, _integer_span)


#: The date qualifiers an issue search filters by, each with the timestamp :func:`_shared_obj`
#: serves.
_GH_ISSUE_DATES = {"created": _created_ts, "updated": _updated_ts, "closed": _closed_ts}
#: The `no:` values an issue search filters by, each with the rows it keeps.
_GH_ISSUE_NO: dict[str, Callable[..., bool]] = {
    "assignee": lambda row: not store.jcol(row, "assignees"),
    "label": lambda row: not store.jcol(row, "labels"),
    "milestone": lambda row: not row["milestone"],
}


def _issue_qualifier_reads(name: str, value: str) -> bool:
    """Whether an issue search reads this qualifier, rather than searching for it as text.

    With no value, `-milestone:`, `no:`, `-no:`, `has:`, `-has:`, `sort:`, `-sort:`, `archived:`
    and `language:` each answered 843 beside `repo:psf/requests timeout` (843), so each asks
    nothing, and `milestone:` answered 0 (measured against api.github.com on 2026-12-28)."""
    key = name.removeprefix("-")
    if key not in _GH_ISSUE_VALUE_QUALS:
        return bool(value)
    if name in ("-archived", "-language") or (name == "milestone" and not value):
        return False
    try:
        if key in _GH_ISSUE_DATES:
            return _issue_date_span(value.strip('"')) is not None
        if key == "comments":
            _issue_count_span(value.strip('"'))
    except ValueError:
        return False
    return True


def _issue_value_tests(conn, quals: dict) -> list[Callable[..., bool]]:
    """What `created:`, `updated:`, `closed:`, `comments:`, `assignee:`, `milestone:` and `no:` ask
    of a row, by the values its item serves.

    Measured against api.github.com GET /search/issues on 2026-12-16, beside
    `repo:psf/requests timeout`, which alone answered 843: `created:>2020-01-01` answered 229,
    `created:2020-01-01..2021-01-01` 51, `updated:>2020-01-01` 804, `closed:>2020-01-01` 240,
    `comments:>10` 209, `assignee:kennethreitz` 6, `assignee:*` 18, `milestone:nope` 0 and
    `no:label` 731. `no:bogus`, and `archived:`, `language:`, `sort:` and `has:` with each value
    sent, answered the 843, so they ask nothing. On 2026-12-26, `no:Label` also answered 731 and
    `milestone:Backlog` and `milestone:bAcKlOg` beside `repo:microsoft/vscode is:issue` matched."""
    counts = cache(lambda repo: store.github_conversation_counts(conn, repo))
    tests: list[Callable[..., bool]] = []

    def within(served, span, negated=False):
        def test(row):
            at = served(row)
            hit = at is not None and span[0] <= at < span[1]
            return not hit if negated else hit

        tests.append(test)

    def assigned(login, negated=False):
        def test(row):
            logins = [synth.github_login(a).lower() for a in store.jcol(row, "assignees")]
            hit = bool(logins) if login == "*" else login in logins
            return not hit if negated else hit

        tests.append(test)

    for prefix, negated in (("", False), ("-", True)):
        for key, served in _GH_ISSUE_DATES.items():
            for v in quals.get(prefix + key, []):
                within(served, _issue_date_span(v), negated)
        for v in quals.get(prefix + "comments", []):
            within(
                lambda row: counts(row["repo"]).get(row["number"], 0),
                _issue_count_span(v),
                negated,
            )
        for v in quals.get(prefix + "assignee", []):
            assigned(v.lower(), negated)
    if titles := {value.lower() for value in quals.get("milestone", [])}:
        tests.append(lambda row: titles == {(row["milestone"] or "").lower()})
    if excluded := {value.lower() for value in quals.get("-milestone", []) if value}:
        tests.append(lambda row: (row["milestone"] or "").lower() not in excluded)
    tests += [_GH_ISSUE_NO[v] for v in map(str.lower, quals.get("no", [])) if v in _GH_ISSUE_NO]
    return tests


def _team_slugs(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT id FROM principals WHERE type = 'group'")]


def _account_logins(conn, owner: str, ids) -> set[str]:
    """The logins that have an account here, in lower case: the org, the corpus's users and those
    named on the GitHub rows the caller can see."""
    emails = (*store.all_user_emails(conn), *store.github_named_emails(conn, ids))
    return {login.lower() for login in (owner, *map(synth.github_login, emails))}


_GH_ISSUE_COUNTS = {"comments", "reactions", "interactions"}
#: The values of `status:` and `linked:` that are not refused: `success` and `pr` were served
#: (measured 2026-12-16), and GitHub's documentation gives the others ("Searching issues and pull
#: requests", docs.github.com, read 2026-12-26).
_GH_ISSUE_STATUSES = {"success", "pending", "failure", "in_progress", "in progress"}
_GH_ISSUE_LINKED = {"pr", "issue"}
#: The qualifiers :func:`_issue_value_refusal` can refuse.
_GH_ISSUE_REFUSABLE = {
    *(*_GH_ISSUE_DATES, "merged", *_GH_ISSUE_COUNTS),
    *("author", "assignee", "commenter", "team", "project", "status", "linked"),
}


def _issue_value_refusal(conn, q: str, org: str, ids) -> HTTPException | None:
    """Real's 422 for the first qualifier of an issue search whose value it refuses.

    Measured against api.github.com GET /search/issues on 2026-12-16, each a Validation Failed with
    one error: `created:`, `updated:`, `closed:` and `merged:bogus`, `created:>bogus`,
    `-created:bogus`, `created:2020-13-01` and `created:` with no value; `comments:`, `reactions:`
    and `interactions:abc`, and `comments:` with no value; `assignee:`, `commenter:` and `author:`
    with a login nobody has; `team:psf/core` and `team:bogus`; `project:psf/1` and `project:bogus`;
    `status:bogus`; `linked:bogus`.

    No project is served here, so each is refused, and a team is one `/orgs/{org}/teams` lists."""
    keys = _GH_ISSUE_QUALS | _GH_ISSUE_REFUSABLE
    _, quals = _parse_q(q, keys, keys, reads=lambda name, value: True)
    accounts = cache(lambda: _account_logins(conn, org, ids))

    def message(name: str, value: str) -> str | None:
        key = name.removeprefix("-")
        try:
            if key in {*_GH_ISSUE_DATES, "merged"}:
                _issue_date_span(value)
        except ValueError as unread:
            return (
                f'"{unread}" is not a recognized date/time format. Please provide an ISO 8601 '
                "date/time value, such as YYYY-MM-DD."
            )
        try:
            if key in _GH_ISSUE_COUNTS:
                _issue_count_span(value)
        except ValueError as unread:
            return f'"{unread}" is not a numeric value - please provide an integer value'
        names_users = key in ("author", "assignee", "commenter")
        if not value and not names_users:
            return None
        if names_users:
            # `@me`, `app/x` and an email address are no login, and were not measured. No value at
            # all was this 422, with and without the `-` (2026-12-28).
            if re.fullmatch(r"[A-Za-z0-9_-]*", value) and value.lower() not in accounts():
                return (
                    "The listed users cannot be searched either because the users do not exist or "
                    "you do not have permission to view the users."
                )
        elif name == "team":
            owner, _, slug = value.lower().rpartition("/")
            if owner != org.lower() or slug not in map(str.lower, _team_slugs(conn)):
                return f'"{value}" is not a valid team name.'
        elif name == "project":
            return "An invalid project was specified."
        elif name == "status" and value.lower() not in _GH_ISSUE_STATUSES:
            return "Unknown issue status. Use an exact status name or category key."
        elif name == "linked" and value.lower() not in _GH_ISSUE_LINKED:
            return "Unsupported type for the closing reference filter."
        return None

    for name, values in quals.items():
        for value in values:
            if refused := message(name, value):
                exc = HTTPException(status_code=422, detail="Validation Failed")
                exc.github_body = _search_invalid_q(refused)
                return exc
    return None


def _issue_author_is(row, value: str) -> bool:
    """Whether `author:value` names the row's author: its login, or a part of its email."""
    login = synth.github_login(row["author_email"]).lower()
    return value.lower() == login or value.lower() in (row["author_email"] or "").lower()


def _issue_groups(text: str) -> list[list[str]]:
    """The words of each term in the free text of an issue search. A term ends at the six characters
    a qualifier can follow (see :func:`search_issues`), and its words are looked for in one field:
    the title, the body, or the comments, which :func:`store.github_issue_search` lists, taken
    together.

    GitHub GET /search/issues on 2026-12-16 and 2026-12-22, in a single repository: `timeout` and
    `connection` with any of those six between them answered 503. Each of 35 other characters
    answered 468, among them `-`, `/`, `,`, `+`, `(`, U+00A0 and U+001C, and so did `--`. Both
    words are in the title or the body of 298 of the 468, in the conversation comments of 168, and
    in review comments on two pulls. `.`, `:`, `'` and `_` answered 0 by a rule that was not found.
    The first three join words here as `-` does."""
    terms = re.split(r"[ \t\n\r\f\v]+", text)
    return [words for term in terms if (words := re.findall(r"\w+", term))]


def _issue_qual_match(row, quals: dict, private: Callable[[str], bool]) -> bool:
    """Whether the row is kept by `quals`, as :func:`_issue_negations` leaves them. ``private``
    answers whether a repository is, for `is:public` and `is:private`."""
    labels = [x.lower() for x in store.jcol(row, "labels")]
    if not all(_GH_ISSUE_NOT_IS[v.lower()](row) for v in quals.get("-is", [])):
        return False
    if row["state"] in quals.get("-state", []):
        return False
    if any(v.lower() in labels for v in quals.get("-label", [])):
        return False
    if any(_issue_author_is(row, v) for v in quals.get("-author", [])):
        return False
    for v in quals.get("type", []):
        v = v.lower()
        if v not in _GH_ISSUE_TYPES or not _GH_ISSUE_IS[v](row):
            return False
    for v in quals.get("is", []):
        v = v.lower()
        if v in ("public", "private"):
            kept = private(row["repo"]) == (v == "private")
        else:
            kept = v in _GH_ISSUE_IS and _GH_ISSUE_IS[v](row)
        if not kept:
            return False
    # A state is matched as written, as a negated one is (see :func:`_issue_negations`):
    # `state:closed timeout` answered 803 beside `repo:psf/requests`, where `state:CLOSED timeout`
    # and `state:Open timeout` answered 0 (measured against api.github.com on 2026-12-14). An `is:`
    # or `type:` value is matched in any case: `is:CLOSED timeout` answered that 803 too, and
    # `is:PR timeout` and `type:PR timeout` the 125 of `is:pr timeout` (measured 2026-12-15).
    for v in quals.get("state", []):
        if row["state"] != v:
            return False
    for v in quals.get("label", []):
        if v.lower() not in labels:
            return False
    for v in quals.get("author", []):
        if not _issue_author_is(row, v):
            return False
    return True


#: The `search_type` values that ask real for something other than a lexical search. It matches
#: them as written: `SEMANTIC` is answered as a request without the parameter is.
_ISSUE_SEARCH_TYPES = ("semantic", "hybrid")


def _lexical_fallback_reason(free: str, quals: dict) -> list[str]:
    """Why real answers a `semantic` or `hybrid` search of this `q` with a lexical one, in the
    order it lists the reasons, or nothing where it runs the search it was asked for.

    Measured against api.github.com on 2026-10-10, 2026-12-13 and 2026-12-14 on `repo:psf/requests`
    beside each `q` below, `hybrid` falling back wherever both were asked:

    - no free text (`is:issue`, `is:issue label:bug`, `is:issue in:title`) is `no_text_terms`
    - a `"` in the free text, closed or not, is `quoted_text`; one around a qualifier's value is not
    - a `q` not limited to issues is `non_issue_target`: neither `is:issue` nor `type:issue`, or
      `is:pr` or `type:pr` beside it. The value is matched as written, so `is:ISSUE` is one too. A
      negated one counts for neither: `is:issue -is:pr timeout` and `is:issue -type:pr timeout` ran
      the semantic search, and `-is:issue timeout` fell back as `timeout` does
    - an upper-case `OR` is `or_boolean_not_supported`, where `or`, `AND` and `NOT` are searched

    `is:pr "timeout"` answers the second and third together and `is:pr timeout OR connection` the
    third and fourth. GitHub's description lists four more reasons, none of which follows from `q`
    alone."""
    targets = quals.get("is", []) + quals.get("type", [])
    reasons = []
    if not free:
        reasons.append("no_text_terms")
    if '"' in free:
        reasons.append("quoted_text")
    if "issue" not in targets or "pr" in targets:
        reasons.append("non_issue_target")
    if "OR" in free.split():
        reasons.append("or_boolean_not_supported")
    return reasons


def _search_paged(
    request: Request,
    response: Response,
    q: str,
    page: int,
    per_page: int,
    total: int,
    *,
    code: bool = False,
) -> None:
    """Carry the RFC5988 `Link` real sends on a search onto ``response``.

    A search envelope reports `total_count`, so the header is not the only way to learn there is
    more — it is how a client that FOLLOWS links pages without composing a URL of its own, which is
    what :func:`_paged` already gives every listing on this router. Set on the injected response
    rather than by returning a ``JSONResponse``, so the handler keeps its ``response_model`` and the
    operation keeps the typed schema the MCP bridge reads.

    ``code`` picks the builder, because the two search routes do not share one: `/search/issues`
    pages by the listings' rules, down to carrying the caller's own spelling of the size, and
    `/search/code` by its own, which carries the size applied (see
    :func:`backlot.pagination.github_code_search_link_header`).
    """
    if code:
        link = github_code_search_link_header(
            _page_base_url(request), {"q": q}, page, per_page, total
        )
    else:
        # Real's page urls carry `search_type` as the caller sent it, an empty one included, so a
        # client that follows them stays in the search it asked for. Real writes the parameters in
        # the order the caller sent them, `page` last when it was not sent, and a repeated
        # `search_type` once, at its first position, with its last value (measured 2026-12-13).
        sent = [k for k in request.query_params if k in ("q", "search_type", "per_page", "page")]
        link = github_link_header(
            _page_base_url(request),
            _sent(request, *sent),
            page,
            per_page,
            total,
            per_page_param=request.query_params.get("per_page"),
            max_page=github_search_last_page(per_page),
        )
    if link:
        response.headers["Link"] = link


def _search_hit(issue: dict) -> dict:
    """An issue as `/search/issues` lists it: real's hits had no `closed_by` and a `score` of 1.0,
    on open and closed issues and pulls of psf/requests and pallets/flask (measured 2026-12-15)."""
    issue.pop("closed_by")
    issue["score"] = 1.0
    return issue


@router.get("/search/issues", response_model=GitHubIssueSearch, response_model_exclude_unset=True)
async def search_issues(
    request: Request,
    response: Response,
    q: str = Query("", description="Issues/PRs search query"),
    search_type: str = _enum_param(
        None,
        "The search to run over issues, lexical when not given. Backlot matches lexically for "
        "each of them.",
        _ISSUE_SEARCH_TYPES,
    ),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """Issues-and-PRs search (GitHub `GET /search/issues`): free text over title, body and comments
    plus in:/repo:/is:/state:/type:/label:/author:/created:/updated:/closed:/comments:/assignee:/
    milestone:/no: qualifiers, ACL-scoped to the caller. archived:/language:/sort:/has: narrow
    nothing, and a value real refuses is its 422 (see :func:`_issue_value_refusal`).

    A missing or blank `q` is real's 422, field `q`, code `missing`, a value being blank when
    :func:`backlot.odata.strip_blanks` leaves nothing of it: a space, a tab, LF, VT, FF, CR,
    U+0085, U+00A0, U+2000 and U+3000 were each the 422, where U+001C, U+001D, U+001E, U+001F and
    U+200B were each the search's 200 with `total_count` 0 (measured against api.github.com on
    2026-11-21 and 2026-11-24, UTC). So was each of U+001C to U+001F followed by a space and
    `is:issue`, and `is:issue` followed by U+001C with or without a space between (measured
    2026-11-26, UTC).

    A qualifier is one only at the start of `q` or after a space, a tab, LF, CR, FF or VT. Beside
    `repo:psf/requests`, `timeout` and one of those six before `-label:Bug` answered 818, the 843
    of `timeout` less the 25 of `label:Bug`, where `timeout`, a space, U+001C and `label:Bug`
    answered 0, and so did `-label:Bug` after a space and U+001C, after a space and U+00A0, and
    after U+00A0 alone (measured 2026-12-14, UTC).

    A `"` changes that (measured 2026-12-15, UTC). One that opens a term and that no later `"`
    closes is dropped: `"label:Bug` and `"timeout label:Bug` answered the 25 of `label:Bug` beside
    `timeout`, and `"-label:Bug` the 818. A closed run is a phrase and holds no qualifier:
    `"label:Bug"`, `"-label:Bug"` and `"timeout label:Bug"` answered 0. A qualifier right after a
    closed run is read, `"x"label:Bug` answering the 7 of `"x" label:Bug`, and one after a `"`
    inside a term, `x"label:Bug`, is not, at 0."""
    caller = _require(request)
    if not odata.strip_blanks(q):
        raise _search_validation_failed("q")
    text, quals = _parse_q(
        q,
        _GH_ISSUE_QUALS,
        _GH_ISSUE_NEGATABLE,
        preserve_spacing=True,
        reads=_issue_qualifier_reads,
    )
    free = _GH_Q_WS.sub(" ", text).strip(" ")
    quals = _issue_negations(quals)
    # The bound is the lexical search's. Where real runs the semantic search it was asked for, 250
    # words in 1,999 characters were served, and where it falls back a word of 257 was refused
    # (measured 2026-12-16). Answered after the blank-`q` 422 and before the unsearchable `repo:`
    # and the depth ones.
    reasons = _lexical_fallback_reason(free, quals) if search_type in _ISSUE_SEARCH_TYPES else []
    lexical = search_type not in _ISSUE_SEARCH_TYPES or bool(reasons)
    if lexical and _search_counted_chars(free) > 256:
        raise _search_too_long()
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    # _org, not the setting directly: the owner a `repo:` is compared against, and the one in the
    # URLs these items carry, has to be the one the repo routes accept, or every link a client
    # follows out of a search hit 404s
    owner = _org(request)
    # Any case, as real takes it: `repo:PSF/Requests is:issue` answers the same 4,173 as the
    # lowercase spelling (measured 2026-09-04). A qualifier that resolves to NOTHING is refused
    # rather than dropped — dropping it left `container` None, which widened this search to the
    # whole corpus and answered a client that scoped its search with other repositories' issues.
    named = _qual_repos(conn, quals, owner, ids)
    if named is not None and not named:
        raise _search_unsearchable_repo()
    # Its place among the other 422s is not measured, so it sits with the `repo:` one, whose
    # envelope it has.
    if refusal := _issue_value_refusal(conn, q, owner, ids):
        raise refusal
    container = named[-1] if named else None
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    # A page that STARTS past the first 1000 results is refused, whatever the total: at real's
    # default 30 a page, page 34 (results 991 to 1020) is served in full and page 35 refused, at
    # 7 a page, page 143 (995 to 1001) is served and 144 refused, at 100 a page, 10 is served and
    # 11 refused, and an 846-result search refuses page 11 at 100 a page just the same, after
    # serving page 10 empty (measured 2026-09-06; the rule is `github_search_depth_refused`'s).
    # After the blank-`q` and `repo:` 422s, which real answers first on this route; `/search/code`
    # draws its line elsewhere, see there.
    if github_search_depth_refused(page, per_page, code=False):
        raise _search_beyond_first_results(code=False)
    if free:
        groups = _issue_groups(text)
        requested = {v.lower() for val in quals.get("in", []) for v in val.split(",")}
        fields = ("title", "body", "comments")
        targets = [field for field in fields if field in requested] or fields
        cand = (
            store.github_issue_search(conn, free, groups, targets, ids, container) if groups else []
        )
    else:
        cand = store.list_documents(conn, "github", container, ids, limit=-1, not_kind="file")
    # The ACL read :func:`_repo_obj` makes for `private`, once per repository and only for a
    # search with `is:public` or `is:private`.
    private = cache(lambda repo: not store.container_has_public(conn, "github", repo))
    tests = _issue_value_tests(conn, quals)
    matched = [
        r
        for r in cand
        if r["kind"] != "file"
        and _issue_qual_match(r, quals, private)
        and all(test(r) for test in tests)
    ]
    ab = _api_base(request)
    items = [
        _search_hit(_issue_obj(conn, owner, r["repo"], r, ab, _version(request)))
        for r in matched[start : start + per_page]
    ]
    _search_paged(request, response, q, page, per_page, len(matched))
    answer = {
        "total_count": len(matched),
        "incomplete_results": False,
        "items": items,
        "search_type": "lexical",
    }
    # Real answers `lexical` to a search that does not ask for `search_type=semantic` or `hybrid`,
    # an empty one included (measured 2026-10-10), and to one that does where it falls back. The
    # matches are lexical here whichever is answered: for `semantic` real's are fewer and others.
    if search_type in _ISSUE_SEARCH_TYPES:
        if reasons:
            answer["lexical_fallback_reason"] = reasons
        else:
            answer["search_type"] = search_type
    return answer


# --- code search ----------------------------------------------------------------


# A quoted run can be a term on its own or the value of a qualifier.
_GH_CODE_TERM = re.compile(r'(?:[^ \t"]|"[^"]*")+')
_GH_CODE_QUALS = {"repo", "path", "filename", "extension", "in"}


def _parse_code_q(q: str) -> tuple[str, dict[str, list[str]]]:
    """Split code search on spaces and tabs outside quotes (see :func:`search_code`)."""
    if q.count('"') % 2:
        raise _search_query_parsing_fatal()
    free = []
    quals: dict[str, list[str]] = {}
    for term in _GH_CODE_TERM.findall(q):
        if term.startswith(("(", "--")):
            raise _search_query_parsing_fatal()
        key, _, value = term.partition(":")
        if not value or key.removeprefix("-") not in _GH_CODE_QUALS:
            free.append(term)
            continue
        # Only path, filename and extension have measured negations. Keep the dash as
        # free text on the other two, as :func:`_parse_q` does for an unnegatable key.
        if key in ("-repo", "-in"):
            free.append("-")
            key = key[1:]
        quals.setdefault(key, []).append(value.strip('"'))
    return " ".join(free), quals


def _code_path_match(path: str, value: str) -> bool:
    """`path:` — the value's segments as a contiguous run of WHOLE segments of `path`, anchored at
    the root when the value is (`path:/src`).

    Whole segments rather than a substring: `path:pkg` names a directory, and answering it with
    `mypkg/x.py` is the kind of hit that makes a result set untrustworthy. The run may reach the
    filename, so `path:src/pkg/utils.py` matches the one file it spells out.

    A bare `path:/` names the root itself and selects the files directly in it, which is real's own
    reading — matching everything there would make the qualifier a no-op at its most specific.
    """
    want = [s.lower() for s in value.split("/") if s]
    parts = [s.lower() for s in path.split("/")]
    if not want:
        return len(parts) == 1 if value.startswith("/") else True
    starts = [0] if value.startswith("/") else range(len(parts) - len(want) + 1)
    return any(parts[i : i + len(want)] == want for i in starts)


def _code_filename_match(path: str, value: str) -> bool:
    """`filename:` — the file's name, with or without its extension, so `filename:utils` and
    `filename:utils.py` both find `src/pkg/utils.py`."""
    name = path.rsplit("/", 1)[-1].lower()
    return value.lower() in (name, name.rsplit(".", 1)[0])


def _code_extension_match(path: str, value: str) -> bool:
    """`extension:` — the path's last extension. A leading dot is accepted; real's own docs spell
    the qualifier both ways."""
    return path.lower().endswith("." + value.lower().lstrip("."))


def _code_terms(free: str) -> list[str]:
    """The free text as the terms a PATH and a `text_matches` fragment are searched for.

    Quotes group a term rather than being part of it: `"svc/other"` is how a caller spells one
    term containing a space, and hunting the path for a literal `"` finds nothing — so a quoted
    query answered zero where its bare form answered a file. FTS never saw the problem, since
    :func:`store._fts_match` tokenizes on word characters and drops the quotes on its own.

    Deduplicated, because a term the query repeats is still one occurrence of it in the file and
    reporting the same span twice would have a client highlight it twice.
    """
    terms = (term.strip('"') for term in _GH_CODE_TERM.findall(free))
    return list(dict.fromkeys(t for t in terms if t))


def _code_in_targets(quals: dict) -> set[str]:
    """Where `in:` says the free text has to match. Real searches the content AND the path when the
    qualifier is absent, and takes a comma-joined list (`in:file,path`).

    A value naming neither falls back to both rather than to nothing: `in:` is a NARROWING, and one
    the endpoint cannot honour is better answered too widely than with a silent zero.
    """
    named = {v.strip().lower() for val in quals.get("in", []) for v in val.split(",")}
    return (named & {"file", "path"}) or {"file", "path"}


def _qual_repos(conn, quals: dict, org: str, ids) -> list[str] | None:
    """The corpus spellings a `repo:` qualifier names, in the order named, or ``None`` when the
    query carries no `repo:` at all. EMPTY when every name it carried resolves to nothing.

    Both search routes read the qualifier through here, because a name that resolves for one and
    not the other is two answers to one question. Resolution is by spelling AND by visibility: a
    repo the caller cannot see counts as unresolved, which is real's own answer — its 422 for an
    unsearchable repository covers "does not exist" and "you cannot view it" in one message, so
    neither answer confirms which.

    An empty list is a restriction nothing satisfies, and that is the point: a `repo:` naming a
    repo Backlot does not serve — or one under another owner, which `_validate_path_owner` 404s
    everywhere else — has to be refused rather than quietly widening back to the whole corpus.
    """
    if "repo" not in quals:
        return None
    names = []
    for v in quals["repo"]:
        owner, _, name = v.rpartition("/")
        if owner and owner.lower() != org.lower():
            continue
        # The corpus's spelling, from a qualifier in any case — as the owner half is already
        # compared (see :func:`store.container_spelling` for what real answers).
        spelled = store.container_spelling(conn, "github", name)
        if spelled is None:
            continue
        # `_visible_repos`'s rule for the one name asked about rather than for every repo in the
        # corpus: a repo with no document this caller can read is not visible to them.
        if ids is not None and not store.has_visible_document(conn, "github", spelled, ids):
            continue
        names.append(spelled)
    return names


def _code_repos(conn, quals: dict, org: str, ids) -> set[str] | None:
    """:func:`_qual_repos` as the set `search_code` filters on. Several repos OR, as on real."""
    named = _qual_repos(conn, quals, org, ids)
    return None if named is None else set(named)


# Real's fragment is a couple of hundred characters of the file around the match.
_TEXT_MATCH_CHARS = 200


def _text_matches(content: str, object_url: str, terms: list[str]) -> list[dict]:
    """Real's `text_matches`: one fragment of the file's content, with the indices of each search
    term inside it (`indices` are into the FRAGMENT, not the file).

    `property` is always `content` and `matches` may be EMPTY — real's own answer for a hit matched
    on its path, read off api.github.com rather than assumed. The fragment spans whole lines, so a
    code hit arrives readable.

    `terms` comes from :func:`_code_terms` — quoting grouped, duplicates dropped.
    """
    lowered = content.lower()
    found = [i for t in terms if (i := lowered.find(t.lower())) >= 0]
    start = content.rfind("\n", 0, max(0, min(found, default=0) - 60)) + 1
    end = content.find("\n", start + _TEXT_MATCH_CHARS)
    fragment = content[start : end + 1 if end >= 0 else len(content)]
    low = fragment.lower()
    matches = []
    for t in terms:
        at = low.find(t.lower())
        while at >= 0:
            matches.append({"text": fragment[at : at + len(t)], "indices": [at, at + len(t)]})
            at = low.find(t.lower(), at + 1)
    matches.sort(key=lambda m: m["indices"])
    return [
        {
            "object_url": object_url,
            "object_type": "FileContent",
            "property": "content",
            "fragment": fragment,
            "matches": matches,
        }
    ]


def _code_hit(conn, owner: str, row, api_base: str) -> dict:
    """One `/search/code` result — real's field set, which carries no body and no `_links`: a hit
    LOCATES a file, and `url` is where its content is then fetched from.

    Real's `url`/`git_url` name `/repositories/{id}/…` and pin `?ref=` to the commit it indexed.
    Backlot serves no `/repositories/{id}` route, so the links take the `/repos/{owner}/{repo}/…`
    form it does serve — a link the caller can follow beats one that matches real's spelling and
    404s, which is the rule :func:`_repo_obj` states for its url templates. The snapshot pin is
    kept, as the HEAD row's own `ref`, so following `url` returns the bytes that were searched.
    """
    repo, path, content = row["repo"], row["path"], row["content"]
    sha = _blob_sha(content)
    ref = row["ref"]
    rev = quote(ref, safe="") if ref else "main"
    return {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "sha": sha,
        "url": f"{api_base}/repos/{owner}/{repo}/contents/{path}" + (f"?ref={rev}" if ref else ""),
        "git_url": f"{api_base}/repos/{owner}/{repo}/git/blobs/{sha}",
        "html_url": f"https://github.com/{owner}/{repo}/blob/{rev}/{path}",
        "repository": _repo_obj(conn, owner, repo, api_base),
        # Real reports a flat 1.0 for every hit: its index exposes no per-hit score and the ORDER
        # carries the relevance. A bm25 value here would be a number real never sends.
        "score": 1.0,
    }


def _search_query_parsing_fatal() -> HTTPException:
    """Real's 422 for a blank or malformed code search (see :func:`search_code`)."""
    message = "ERROR_TYPE_QUERY_PARSING_FATAL unable to parse query!"
    exc = HTTPException(status_code=422, detail=message)
    exc.github_body = {
        "message": message,
        "documentation_url": "https://docs.github.com/rest/search/search#search-code",
        "status": "422",
    }
    return exc


def _search_validation_failed(field: str) -> HTTPException:
    """Real's 422 for a search missing a required parameter, in its own envelope — here `errors` is
    the usual array, unlike the version 400's string (see :func:`_unsupported_version_error`)."""
    exc = HTTPException(status_code=422, detail="Validation Failed")
    exc.github_body = {
        "message": "Validation Failed",
        "documentation_url": "https://docs.github.com/v3/search",
        "errors": [{"resource": "Search", "field": field, "code": "missing"}],
        "status": "422",
    }
    return exc


def _search_invalid_q(message: str) -> dict:
    """Real's 422 envelope for a `q` it will not search, `code` `invalid`. One shape for the
    unsearchable `repo:`, for free text past 256 characters and for a value
    :func:`_issue_value_refusal` refuses, which differ by `message` alone (measured against
    api.github.com on 2026-09-04, 2026-12-15 and 2026-12-16)."""
    return {
        "message": "Validation Failed",
        "errors": [{"message": message, "resource": "Search", "field": "q", "code": "invalid"}],
        "documentation_url": "https://docs.github.com/v3/search/",
        "status": "422",
    }


def _search_unsearchable_repo() -> HTTPException:
    """Real's 422 for a `repo:` qualifier that names no repository it can search.

    Measured on api.github.com on 2026-09-04: `search/issues?q=repo:psf/ghost-zz-9876` and
    `repo:someone-else-zz/requests` both answer this body, and so does a repository the token
    cannot view — one message for all three, which is why :func:`_qual_repos` treats an invisible
    repo as unresolved. `code` is `invalid` where the missing-parameter 422 says `missing`, the
    error carries a `message` that one has none, and the `documentation_url` differs from it by a
    trailing slash — real's, not a typo.
    """
    exc = HTTPException(status_code=422, detail="Validation Failed")
    exc.github_body = _search_invalid_q(
        "The listed users and repositories cannot be searched either because the resources do "
        "not exist or you do not have permission to view them."
    )
    return exc


def _search_too_long() -> HTTPException:
    """Real's 422 when an issue search's free text runs past 256 characters.

    Measured on api.github.com on 2026-12-15, with a token and without: the same Validation Failed
    envelope as the unsearchable `repo:`'s, with a `message` of its own. `/search/code` has no such
    bound — it served one word of 257 characters and two of 100 and 156 — so it does not raise this.
    """
    exc = HTTPException(status_code=422, detail="Validation Failed")
    exc.github_body = _search_invalid_q("The search is longer than 256 characters.")
    return exc


def _search_beyond_first_results(*, code: bool) -> HTTPException:
    """Real's 422 for a search page past the first 1000 results, which is as deep as any search
    goes whatever `total_count` says. The two search routes are served by two backends and the
    envelope is each one's own (measured 2026-09-06): `/search/issues` and `/search/repositories`
    answer `Only the first 1000 search results are available` with the bare `/v3/search/` anchor,
    `/search/code` answers `Cannot access beyond the first 1000 results` with its own route's
    anchor. Neither carries an `errors` array, unlike the two Validation Failed 422s above."""
    if code:
        message = "Cannot access beyond the first 1000 results"
        docs = "https://docs.github.com/rest/search/search#search-code"
    else:
        message = "Only the first 1000 search results are available"
        docs = "https://docs.github.com/v3/search/"
    exc = HTTPException(status_code=422, detail=message)
    exc.github_body = {"message": message, "documentation_url": docs, "status": "422"}
    return exc


@router.get("/search/code", response_model=GitHubCodeSearch)
async def search_code(
    request: Request,
    response: Response,
    q: str = Query(
        "",
        description=(
            "Required. Free text matched against a file's body and its path, plus "
            "repo:/path:/filename:/extension:/in:file/in:path qualifiers."
        ),
    ),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """Code search (GitHub `GET /search/code`): free text over a file's body and its path, plus
    repo:/path:/filename:/extension:/in: qualifiers, ACL-scoped to the caller.

    On GitHub `GET /search/code` (measured 2026-12-15), a query with 44 hits gave 14 and 30
    for `path:tests` and `-path:tests`, 32 and 12 for `extension:py` and `-extension:py`, and 1
    and 43 for a filename and its negation. Upper-case `PATH:` and `EXTENSION:` gave zero.
    A space or tab separated terms, while LF, VT, FF and CR before a qualifier each gave zero,
    as did LF between words. An unclosed quote or a term starting with `(` or `--` got the
    parse-fatal 422. A trailing `)` is part of its term: `import)` gave zero hits at 200, and on
    2026-12-19 `self)` found 13 of the 20 files `self` found. A trailing `,`, `.`, `(` or `:` is
    part of its term the same way: measured against api.github.com `GET /search/code` on
    2026-12-20, `self,` found 18 of those 20 files, `self.` 14, `self(` none and `self:` 2, and
    every file each answer held contained the term with its mark, the `self:` pair by holding
    `Self:`, so the mark matches as a case-insensitive literal suffix.

    ONE RESULT PER (repo, path) — the HEAD snapshot's. Real code search indexes the DEFAULT BRANCH
    only, while Backlot stores a row per snapshot of a path (see ``store._file_head_clause``), so
    without that restriction a path would answer once per revision it was ever recorded at and one
    repo's history would crowd the rest of the corpus out of the result set. The cost is deliberate,
    and it is real's cost too: a string surviving only in a SUPERSEDED snapshot is not findable
    here. It stays reachable by path at `/contents/{path}?ref=` and by digest at `/git/blobs/{sha}`.

    `Accept: application/vnd.github.text-match+json` adds `text_matches` — the part that makes a hit
    useful rather than merely located.

    A missing `q` is the deserializer's text/plain 400 (see
    :func:`backlot.pagination.github_code_search_query_refusal`) and `q=` the missing-q 422. `+`,
    `++`, `+++`, `%09`, `%09%09` and `+%09`, spaces and tabs alone, were each the parse-fatal 422
    :func:`_search_query_parsing_fatal` answers. The other blanks measured were searched for as text
    with spaces and tabs trimmed from their ends: `%1D` found 69 files, `%1E` 48 and `%0A%0A`
    4,009,754,624, where `%0A`, `+%0A`, `%0A+` and `%09%0A%09` found 6,652,166,144 each (measured
    against api.github.com on 2026-11-21 and 2026-11-24, UTC). `%1D extension:md`, a separator
    beside a qualifier, found 45 files (measured 2026-11-26, UTC).

    A `page` / `per_page` that is not an unsigned 32-bit integer, or a `q`, `page` or `per_page`
    given twice, is refused once the credential is, and in text/plain: of the ten GitHub surfaces
    measured this is the one that does not absorb such a value (see
    :func:`backlot.pagination.github_code_search_query_refusal` for the measured shape). The
    `PageParam` validator has already absorbed it by the time this runs, so the raw query string is
    what is read. The order is real's: an unauthenticated request with `per_page=abc` is the 401,
    an authenticated one the 400, and the 400 precedes the blank-`q` 422 (measured 2026-09-06). The
    401 is the router's before any handler runs, so what this function's order settles is only
    that the parse is refused before the query is read.

    Then the depth. Code search serves the first 1000 results and refuses a page that would REACH
    past them, `page * per_page > 1000`: at 30 a page, page 33 (results 961 to 990) is served and
    page 34 (991 to 1020) refused, at 7 a page, 142 is served and 143 refused, at 1 a page, 1000 is
    served and 1001 refused, at 100 a page, 10 is served and 11 refused, and `per_page=101` is
    refused at 11 too because it is served at 100. The total does not enter: a 44-result search
    refuses page 34 at 30 a page after serving pages 3 to 33 empty. That is not `/search/issues`'s
    line, which serves page 34 in full and refuses the page that STARTS past 1000 (both rules are
    :func:`backlot.pagination.github_search_depth_refused`'s). The refusal comes after the missing-q
    422 and before the `repo:` qualifier is read: `repo:psf/ghost-zz-9876` at page 11 of 100 is
    this 422, not the qualifier's answer (all measured 2026-09-06). It comes before the parse-fatal
    422 too: `q=+` at page 11 of 100 is this 422 (measured 2026-11-24).
    """
    caller = _require(request)
    refusal = github_code_search_query_refusal(request.query_params)
    if refusal is not None:
        return PlainTextResponse(refusal, status_code=400)
    if not q:
        raise _search_validation_failed("q")
    page, per_page = _clamp(page, per_page)
    if github_search_depth_refused(page, per_page, code=True):
        raise _search_beyond_first_results(code=True)
    if not q.strip(" \t"):
        raise _search_query_parsing_fatal()
    conn = auth.conn(request)
    ids = auth.visible_ids(request, caller)
    free, quals = _parse_code_q(q)
    org = _org(request)
    repos = _code_repos(conn, quals, org, ids)
    # A `repo:` that resolved to nothing: no row can satisfy it, so there is nothing to read. Real
    # answers this route 200 rather than `/search/issues`'s 422, and says so in `incomplete_results`
    # — `search/code?q=repo:psf/ghost-zz-9876+def` is `total_count: 0` with the flag TRUE, where a
    # name that resolves beside it makes it false again (measured 2026-09-04).
    if repos is not None and not repos:
        return {"total_count": 0, "incomplete_results": True, "items": []}
    one = next(iter(repos)) if repos and len(repos) == 1 else None
    targets = _code_in_targets(quals)
    terms = _code_terms(free)

    def candidates():
        # FTS relevance order first, then the paths that matched on their name alone.
        if not free.strip():
            # A qualifier alone or separators alone give the index no words to search for. A
            # qualifier alone selects every candidate. A separator still has to occur in the
            # content, with only spaces and tabs trimmed from the ends of the query.
            text = free if quals else q.strip(" \t")
            for row in store.search_repo_files(conn, None, ids, repo=one):
                if not text or text in (row["content"] or ""):
                    yield row
            return
        if "file" in targets:
            # FTS discards punctuation and splits on every kind of whitespace. Keep a trailing
            # mark and embedded separators literal, as the path search does.
            literals = [t.lower() for t in terms if re.search(r"[^\S \t]|[,.(:)]$", t)]
            for row in store.search_repo_files(conn, free, ids, repo=one):
                if literals:
                    content = (row["content"] or "").lower()
                    if not all(t in content for t in literals):
                        continue
                yield row
        if "path" in targets:
            yield from store.search_repo_files(conn, None, ids, repo=one, path_like=terms)

    # Every candidate is read, so the count goes past 10,000 and a qualifier finds its files among
    # all of them: real counted 63,360 for `include repo:torvalds/linux`, 113 with
    # `path:tools/perf/tests` beside it and 130 with `extension:rs` (measured 2026-12-19). A file
    # both searches find counts once, under the address it has, and only the requested page's rows
    # are kept.
    start = (page - 1) * per_page
    seen = set()
    page_rows = []
    for row in candidates():
        path = row["path"]
        key = (row["repo"], path)
        if key in seen or (repos is not None and row["repo"] not in repos):
            continue
        if not (
            all(_code_path_match(path, v) for v in quals.get("path", []))
            and all(_code_filename_match(path, v) for v in quals.get("filename", []))
            and all(_code_extension_match(path, v) for v in quals.get("extension", []))
            and not any(_code_path_match(path, v) for v in quals.get("-path", []))
            and not any(_code_filename_match(path, v) for v in quals.get("-filename", []))
            and not any(_code_extension_match(path, v) for v in quals.get("-extension", []))
        ):
            continue
        if start <= len(seen) < start + per_page:
            page_rows.append(row)
        seen.add(key)

    ab = _api_base(request)
    want_matches = _github_media(request, "text-match")
    items = []
    for row in page_rows:
        hit = _code_hit(conn, org, row, ab)
        if want_matches:
            hit["text_matches"] = _text_matches(row["content"], hit["url"], terms)
        items.append(hit)
    _search_paged(request, response, q, page, per_page, len(seen), code=True)
    return {"total_count": len(seen), "incomplete_results": False, "items": items}


@router.get("/orgs/{org}")
async def get_org(org: str, request: Request):
    """The org, in its own spelling — `org` arrives canonical from :func:`_validate_path_owner`.

    The two urls are built from that name rather than from the path the request came in on, which
    is the only difference a mixed-case `/orgs/{org}` can still see.
    """
    _require(request)
    ab = _api_base(request)
    return {
        "login": org,
        "id": synth.github_user_id(org),
        "type": "Organization",
        "url": f"{ab}/orgs/{org}",
        "repos_url": f"{ab}/orgs/{org}/repos",
        "html_url": f"https://github.com/{org}",
    }


@router.get("/rate_limit")
async def get_rate_limit(request: Request):
    """The caller's rate limit status, as real's `GET /rate_limit` serves it: `resources.core`,
    `.search` and `.code_search`, each `{limit, used, remaining, reset}`, read from the windows the
    `x-ratelimit-*` headers report (:class:`RateLimitWindows`) without counting the read.

    The three resources reported here are among the fifteen real's authenticated answer
    carries (`graphql`, `integration_manifest`, `scim`, …) and the five its anonymous one does.
    They are listed in the order that answer lists them in, which is not the same order for a
    request with no `Authorization` as for one with a token or a value real cannot parse
    (:data:`_RESOURCE_ORDER`). A request with no `Authorization` reads `core`'s own window under
    `code_search` as well, and a value real cannot parse a `code_search` window at `limit: 0`
    (:func:`rate_limit_window`). With no `Authorization`, `search` is a window nothing has counted
    in, whatever the address has searched (:meth:`RateLimitWindows.unused`).

    `rate`, `core` under a second name, is served to `2022-11-28` and not to `2026-03-10`, which
    removed it (measured 2026-09-20: the body's keys are `resources`, `rate` under the one and
    `resources` alone under the other) — and only for a request that carries an `Authorization`
    header, since real reads the version header here for no other (:func:`honours_api_version`). A
    caller with no credential is answered at the anonymous limits, as real answers one; a bearer
    that does not resolve is real's 401 (measured — see :func:`_validate_bad_credential`, which
    answers it router-wide before this handler runs).

    Under a token, real's route reports the windows its headers report: a read three seconds after a
    `GET /repos/psf/requests` that carried `used: 34` answered `core` at `used: 34` with the same
    `reset` (measured against api.github.com 2026-10-30). :meth:`RateLimitWindows.status` has the
    reads before and after the request that opens a window.
    """
    key, authenticated = rate_limit_caller(request)
    unparseable = key.startswith("unparseable:")
    windows = _rate_limit_windows(request.app)
    credentialed = authenticated or unparseable
    resources = {}
    for resource in _RESOURCE_ORDER[credentialed]:
        counted, limit = rate_limit_window(resource, authenticated, unparseable)
        if counted == "search" and not credentialed:
            resources[resource] = windows.unused(counted, limit)
        else:
            resources[resource] = windows.status(key, counted, limit)
    if _version(request) not in _HAS_RATE_ALIAS:
        return {"resources": resources}
    return {"resources": resources, "rate": resources["core"]}


def _repo_visible(conn, repo: str, ids) -> bool:
    """Whether the caller can see this repo at all. One with no visible document is not visible.

    ``store.get_container`` alone answers "does this repo exist", which is a different question: a
    repo every one of whose documents is hidden from a caller is one they must not be able to
    confirm the existence of. Every repo route resolves it through here so the answer cannot drift
    between them, and it is the same predicate :func:`_visible_repos` filters the listing by.

    The ``ids is None`` short-circuit is load-bearing, not a fast path: a ``subtype: repo`` record
    creates a container holding no document, and ``github.schema.json`` says the repo "stays visible
    to a scoped caller exactly when one of its documents is, and to the admin as soon as the record
    itself exists". :func:`store.has_visible_document` is False for such a repo under every ACL,
    the admin's included, so the existence read is only ever asked for a scoped caller.
    """
    if store.get_container(conn, "github", repo) is None:
        return False
    return ids is None or store.has_visible_document(conn, "github", repo, ids)


def _require_repo(conn, repo: str, ids) -> None:
    """404 unless the caller can see the repo (see :func:`_repo_visible`)."""
    if not _repo_visible(conn, repo, ids):
        raise HTTPException(status_code=404, detail="Not Found")


def _visible_repos(conn, ids) -> list[str]:
    """Repo names the caller can see at all — one with no visible document is not visible.

    An existence read per repo rather than a count: the listing asks "anything visible here?" once
    per repo in the corpus, and a count walks every visible document in each to total a number
    nothing uses. The ``ids is None`` branch keeps the container-only repo for the admin, as
    :func:`_repo_visible` explains.
    """
    repos = [r["name"] for r in store.list_containers(conn, "github")]
    if ids is not None:
        repos = [n for n in repos if store.has_visible_document(conn, "github", n, ids)]
    return repos


def _repo_page(
    request,
    conn,
    owner: str,
    ids,
    page,
    per_page,
    *,
    ordering: _Ordering,
    keeps: Callable[[bool], bool] | None,
    echoed: tuple[str, ...],
) -> Response:
    """One page of a repository listing: the visible repositories ``keeps`` keeps, in the order
    ``ordering`` reads off the request, paged after both so a `Link` walk sees one sequence.

    ``keeps`` is ``None`` when the request selects on nothing, so the ACL read that decides
    `private` happens once per repository on the page, as before, and once per visible repository
    only when a `type` or `visibility` value asks it of every one. :func:`_keeps_nothing` asks it
    of none: its answer is the same for both flags, so the page is empty without a single read."""
    repos = _visible_repos(conn, ids)
    private: dict[str, bool] = {}
    if keeps is _keeps_nothing:
        repos = []
    elif keeps is not None:
        private = {n: not store.container_has_public(conn, "github", n) for n in repos}
        repos = [n for n in repos if keeps(private[n])]
    sort, descending = _order(request, ordering)
    repos = _ordered(repos, _repo_sort_keys(owner), ordering, sort, descending)
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab = _api_base(request)
    body = [
        _repo_obj(conn, owner, n, ab, private=private.get(n))
        for n in repos[start : start + per_page]
    ]
    return _paged(request, len(repos), _sent(request, *echoed), body, page, per_page)


_REPO_SORT_DESCRIPTION = "The property to sort the results by."
_REPO_DIRECTION_DESCRIPTION = (
    "The order to sort by. Default: `asc` when using `full_name`, otherwise `desc`."
)


@router.get("/orgs/{org}/repos")
async def list_repos(
    org: str,
    request: Request,
    type_: str = _enum_param(
        "all",
        "Specifies the types of repositories you want returned.",
        _ORG_REPO_TYPES,
        alias="type",
    ),
    sort: str = _enum_param("created", _REPO_SORT_DESCRIPTION, _ORG_REPO_ORDERING.sorts),
    direction: str = _enum_param(None, _REPO_DIRECTION_DESCRIPTION, _DIRECTIONS),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The organization's repositories, filtered by `type` and ordered by `sort` and `direction`
    as measured (:data:`_ORG_REPO_ORDERING`, :func:`_repo_type_keeps`). The three are declared for
    the document and read off the query by :func:`_order`."""
    conn = auth.conn(request)
    caller = _require(request)
    return _repo_page(
        request,
        conn,
        org,
        auth.visible_ids(request, caller),
        page,
        per_page,
        ordering=_ORG_REPO_ORDERING,
        keeps=_repo_type_keeps(request.query_params.get("type")),
        echoed=("type", "sort", "direction"),
    )


@router.get("/user/repos")
async def list_user_repos(
    request: Request,
    visibility: str = _enum_param(
        "all",
        "Limit results to repositories with the specified visibility.",
        _USER_REPO_VISIBILITIES,
    ),
    sort: str = _enum_param("full_name", _REPO_SORT_DESCRIPTION, _USER_REPO_ORDERING.sorts),
    direction: str = _enum_param(None, _REPO_DIRECTION_DESCRIPTION, _DIRECTIONS),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The repositories the CREDENTIAL can reach (real ``GET /user/repos``).

    ``/orgs/{org}/repos`` answers a different question and is not a substitute: a real fine-grained
    token may span several orgs or cover only personal repos, so an org listing is not the token's
    view of the world. This is the endpoint a credential uses to discover its own reach, and
    without it a client has to be configured with an explicit repo name per mount.

    `visibility`, `sort` and `direction` select on facts a corpus states (the ACL, the name) or on
    what Backlot derives (the timestamps), and are read as measured (:data:`_USER_REPO_ORDERING`,
    :func:`_repo_visibility_keeps`). Real also takes ``type`` and ``affiliation``, which select on
    what the caller is to each repository — its owner, a collaborator, a member of the owning
    organization — and a corpus states no such fact: Backlot serves a single org whose repos are
    all its own, so both are left out rather than declared and ignored (the rule
    ``backlot.openapi.qp`` states), and the 422 real answers for ``type`` beside ``visibility`` is
    not reachable here.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    return _repo_page(
        request,
        conn,
        _org(request),
        ids,
        page,
        per_page,
        ordering=_USER_REPO_ORDERING,
        keeps=_repo_visibility_keeps(request.query_params.get("visibility")),
        echoed=("visibility", "sort", "direction"),
    )


@router.get("/repos/{owner}/{repo}")
async def get_repo(owner: str, repo: str, request: Request):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    return _repo_obj(conn, owner, repo, _api_base(request))


@router.get("/agents/repos/{owner}/{repo}/automations/configuration")
async def automation_configuration(owner: str, repo: str, request: Request):
    """A repository's automation configuration. No corpus record states a plan or a repository's
    automation setting, so this answers as an account with no Copilot license, as the writes of
    :data:`_AGENT_AUTOMATION_OPERATIONS` do.

    Measured against api.github.com on 2026-12-14 between 03:57 and 03:59 UTC, each request on its
    own cache-busted URL with `Accept: application/vnd.github+json`, each answer `application/json`
    with no charset: a token of an account with no Copilot license got
    :data:`_AGENT_AUTOMATION_CONFIGURATION_BODY`, 134 bytes with the keys in alphabetical order
    rather than the published schema's, and `cache-control: private, no-store`,
    on `core` and counted, on a public repository it does not own, one it maintains, and a public
    repository and a fork another account owns; and :data:`_AGENT_REPOSITORY_NOT_FOUND`, 86 bytes,
    on a repository that does not exist and on a private one it cannot see. An account on GitHub
    Pro got `automations_enabled` and `can_manage_automations` `true` on each of the four private
    repositories it owns, and every flag `false` on its public repository, its fork and a public
    repository it does not own. `…/automations/1` and `…/automations/configuratio` were the 404 of
    :data:`_AGENT_AUTOMATION_NOT_FOUND`, so `configuration` is a route of its own. On 2026-12-14 at
    04:38 UTC, with the same token, an owner and repository in upper or mixed case got the same
    200, and `…/automations/CONFIGURATION` and `…/automations/Configuration` the 404 of
    :data:`_AGENT_AUTOMATION_NOT_FOUND`, so only the segment's own spelling names this route.

    An owner other than the org served, whose repositories no corpus holds, gets the same
    :data:`_AGENT_REPOSITORY_NOT_FOUND`.
    """
    request.state.github_agents_backend = True
    ids = auth.visible_ids(request, _require(request))
    if owner != _org(request) or not _repo_visible(auth.conn(request), repo, ids):
        return Response(_AGENT_REPOSITORY_NOT_FOUND, status_code=404, media_type="application/json")
    return Response(
        _AGENT_AUTOMATION_CONFIGURATION_BODY,
        media_type="application/json",
        headers={"cache-control": "private, no-store"},
    )


#: The values `state` takes on the issue and pull listings, as GitHub's OpenAPI description declares
#: them on both routes (`enum: [open, closed, all]`, `default: open`, read 2026-09-09), each with the
#: description its route carries. Written into the schema by hand rather than as a `Literal`: a
#: `Literal` has FastAPI refuse a value outside it before the handler runs, with one answer for both
#: routes, and real's two routes answer differently (see :func:`_invalid_issue_state`).
ISSUE_STATES = ("open", "closed", "all")
_ISSUE_STATE_DESCRIPTION = "Indicates the state of the issues to return."
_PULL_STATE_DESCRIPTION = "Either `open`, `closed`, or `all` to filter by state."


def _state_param(description: str):
    return _enum_param("open", description, ISSUE_STATES)


_ISSUE_SORT_DESCRIPTION = "What to sort results by."
_ISSUE_DIRECTION_DESCRIPTION = "The direction to sort the results by."
_PULL_SORT_DESCRIPTION = (
    "What to sort results by. `popularity` will sort by the number of comments. `long-running` "
    "will sort by date created and will limit the results to pull requests that have been open "
    "for more than a month and have had activity within the past month."
)
_PULL_DIRECTION_DESCRIPTION = (
    "The direction of the sort. Default: `desc` when sort is `created` or sort is not specified, "
    "otherwise `asc`."
)


def _invalid_issue_state(value: str) -> HTTPException:
    """Real's 422 for a `state` the issue listing does not take.

    Measured on api.github.com on 2026-09-09 against `psf/requests/issues`: `state=bogus`,
    `state=OPEN` and `state=` (empty) each answer `Validation Failed` with one `errors` entry
    carrying the value sent, `resource: Issue`, `field: state` and `code: invalid`, under a
    `documentation_url` that is not the route's anchor in ``errors.github.ROUTE_DOCS``
    (`/v3/issues/#list-issues`, where the 404 on this route names
    `issues/issues#list-repository-issues`); the repository is checked first, so the same value on
    a repository that does not exist is that 404. The pull listing does not refuse: `pulls?state=bogus`
    and `?state=OPEN` answer the open set, the 87 rows `state=open` answers there, where `closed`
    and `all` each answer a different, larger set (same day). So the pull listing applies `open`
    for a value it does not know, and this exception is the issue listing's alone.
    """
    return _invalid_issue_filter("state", value)


def _invalid_issue_filter(field: str, value: str) -> HTTPException:
    exc = HTTPException(status_code=422, detail="Validation Failed")
    exc.github_body = {
        "message": "Validation Failed",
        "errors": [{"value": value, "resource": "Issue", "field": field, "code": "invalid"}],
        "documentation_url": "https://docs.github.com/v3/issues/#list-issues",
        "status": "422",
    }
    return exc


# The `since` description on GitHub's repository issues and issue comments documentation,
# docs.github.com/en/rest/issues/{issues,comments}, read 2026-12-01.
_SINCE_DESCRIPTION = (
    "Only show results that were last updated after the given time. "
    "This is a timestamp in ISO 8601 format: `YYYY-MM-DDTHH:MM:SSZ`."
)


def _today() -> date:
    """The day of the request in US Pacific time, the day a week date before a time is read on.
    The week dates measured were sent while US Pacific time and UTC had the same date."""
    return datetime.now(ZoneInfo("America/Los_Angeles")).date()


def _since(
    value: str | None, *, comments: bool = False, today: date | None = None
) -> datetime | None:
    """GitHub's listing cutoff: api.github.com issue measurements on 2026-11-28, supplemented
    for both listings on 2026-12-01.

    Both accept dates alone, a space or T separator, omitted zones and explicit offsets, and read a
    value with no zone, a date alone among them, as US Pacific time with daylight saving: on
    2026-12-01 `2026-11-20T16:04:20` kept an issue updated at `2026-11-21T00:04:20Z` and
    `2026-09-28T17:54:10` a comment updated at `2026-09-29T00:54:10Z`, one second later left each
    out, and `2026-11-21` left the issue out. Both refuse `nope` and epoch-second text with the same
    message but their own documentation anchor, and neither refusal carries `errors`. An empty value
    is refused only on the issue listing, with its older documentation anchor and different message;
    on comments it filters nothing. The 404 for an unknown repository or issue and
    :func:`_invalid_issue_state` answer ahead of a refused `since`, which answers ahead of
    `sort=bogus`, `direction=bogus` and `per_page=abc`. Despite the published description's "after",
    both include the exact updated second. Issues also include that second for fractional cutoffs
    through .999999; comments exclude it for even .000001. So issues compare whole seconds, while
    comments preserve the cutoff's fraction.

    The same measurement (2026-12-01, `psf/requests`), and one on 2026-12-02, found readings
    `datetime.fromisoformat` does not give on every Python, so they are made here: an ISO week date
    (`2026-W47-5`) is refused; a lowercase `z` is `Z`; second 60 is the next minute's first second
    (`2026-11-20T23:59:60Z` is `2026-11-21T00:00:00Z`); `24:00`, and `24:00:00` with or without a
    fraction, are the next midnight, with a zone or without one, and so is a space and `24` with
    nothing after it (`2026-11-16 24` kept what `2026-11-17T00:00:00` keeps); and `T24` alone or
    before `Z`, and a space and `24` before `Z`, are the date alone (`2026-11-16T24Z` kept what
    `2026-11-16T00:00:00` keeps). Real refused `T24:30:00Z`, `T24:01Z` and `T24:00:01Z`.

    Measured on 2026-12-02 and 2026-12-03, an hour with no colon after it is the date alone after
    `T`, alone or with minutes, seconds, `Z` or an offset with no colon (`2026-11-16T02`, `T02Z`,
    `T0000Z`, `T0230`, `T0230Z`, `T023000Z`, `T1230`, `T2400`, `T240000Z`, `T02+0900`, `T02+09`,
    `T02-0900`, `T24-12` and `T24-0100` each kept what `2026-11-16T00:00:00` keeps). After a space
    it is that hour (`2026-11-16 02` kept what `T02:00:00` keeps and ` 12` what `T12:00:00` keeps),
    and the date alone with minutes, `Z` or an offset with no colon after it (` 02Z`, ` 0230`,
    ` 0230Z`, ` 1230`, ` 2400`, ` 02+0900`, ` 02+09` and ` 02-0900`). An offset with a colon after
    an hour with no colon is that time of day in US Pacific time, the hour before it and the
    offset's sign dropped: `T02+09:00` and ` 02+09:00` kept what `T09:00:00` keeps, `T02-12:00`
    what `T12:00:00` keeps, `T24+05:30` what `T05:30:00` keeps and ` 02-09:00` what `T09:00:00`
    keeps.

    A week date with its day before `T` or a space and a time with a colon is that time on the day
    of the request, whichever day the week date names: sent on 2026-12-02, `2026-W47-5T00:04:23Z`
    and `2026-W01-1T00:04:23Z` kept an issue updated at `2026-12-02T00:04:23Z`, and
    `2026-W40-2T00:54:10Z` no comment of 2026-09-29; sent on 2026-12-03, `2026-W47-5T03:00:00Z`,
    `2026-W47-5 03:00:00Z`, and `W47-8`, `W47-0`, `W53-1`, `W54-1` and `W00-1` before the same
    time, kept what `2026-12-03T03:00:00Z` keeps. Real refused `2026-W4`, `2026-W`,
    `2026-W47T03:00:00Z`, `2026W475T03:00:00Z`, `2026-W4T03:00:00Z` and `2026-W47-5T03Z`. The
    day of the request is :func:`_today`'s unless a caller gives one.
    """
    if value is None or (comments and not value):
        return None
    # GitHub's two listings normalize February 30/31 and April 31 into the following month,
    # but refuse day 32 and month 0 (api.github.com, measured 2026-12-01). Keep the time/zone
    # suffix intact so normalizing a calendar day cannot discard its offset or fractional second.
    form = re.match(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", value)
    if form and 1 <= int(form[3]) <= 31:
        try:
            day = datetime(int(form[1]), int(form[2]), 1) + timedelta(days=int(form[3]) - 1)
            value = day.date().isoformat() + value[10:]
        except ValueError:
            pass  # The original text still receives the listing's malformed-value refusal.
    carry = timedelta(0)
    if re.match(r"[0-9]{4}-?W", value):
        # Real reads a week date with its day before a time with a colon on the day of the request
        # and refused the other forms measured (the docstring), where `fromisoformat` reads a week
        # date as its day.
        week_date = re.match(r"[0-9]{4}-W[0-9]{2}-[0-9](?=[T ][0-9]{2}:)", value)
        if week_date is None:
            value = "week date"
        else:
            value = (today or _today()).isoformat() + value[week_date.end() :]
    value = re.sub(r"(?<=[0-9])z$", "Z", value)
    if re.search(r"(?<=[T ][0-9]{2}:[0-9]{2}):60(?=[.,]|[Z+-]|$)", value):
        value = re.sub(r"(?<=[T ][0-9]{2}:[0-9]{2}):60", ":59", value, count=1)
        carry = timedelta(seconds=1)
    value = re.sub(r"(?<=[0-9])(?:T24Z?| 24Z)$", "", value)
    hour_24 = r"(?<=[0-9][T ])24(?=:00(?::00(?:[.,][0-9]+)?)?(?:[Z+-]|$)|$)"
    if re.search(hour_24, value):
        value = re.sub(hour_24, "00", value, count=1)
        carry += timedelta(days=1)
    # An hour with no colon after it, read as the docstring gives.
    hour_alone = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2})([T ])[0-9]{2}(?!:)(.*)", value)
    if hour_alone:
        day, separator, rest = hour_alone.groups()
        offset = re.fullmatch(r"[+-]([0-9]{2}):([0-9]{2})", rest)
        if offset:
            value = f"{day}T{offset[1]}:{offset[2]}"
        elif (rest or separator == "T") and re.fullmatch(
            r"(?:[0-9]{2}){0,2}Z?|[+-][0-9]{2}(?:[0-9]{2})?", rest
        ):
            value = day
    try:
        when = datetime.fromisoformat(value) + carry
    except ValueError:
        empty_issues = not value and not comments
        message = (
            "Invalid datetime for since"
            if empty_issues
            else "The since parameter needs to be in ISO 8601 format: YYYY-MM-DDTHH:MM:SSZ"
        )
        anchor = (
            "v3/issues/#list-issues"
            if empty_issues
            else "rest/issues/comments#list-issue-comments"
            if comments
            else "rest/issues/issues#list-repository-issues"
        )
        exc = HTTPException(status_code=422, detail=message)
        exc.github_body = {
            "message": message,
            "documentation_url": f"https://docs.github.com/{anchor}",
            "status": "422",
        }
        raise exc from None
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo("America/Los_Angeles"))
    when = when.astimezone(timezone.utc)
    return when if comments else when.replace(microsecond=0)


@router.get("/repos/{owner}/{repo}/issues", response_model=list[GitHubIssue])
async def list_issues(
    owner: str,
    repo: str,
    request: Request,
    state: str = _state_param(_ISSUE_STATE_DESCRIPTION),
    sort: str = _enum_param("created", _ISSUE_SORT_DESCRIPTION, _ISSUE_ORDERING.sorts),
    direction: str = _enum_param("desc", _ISSUE_DIRECTION_DESCRIPTION, _DIRECTIONS),
    labels: str = Query(
        None, description="A list of comma separated label names. Example: `bug,ui,@high`"
    ),
    creator: str = Query(None, description="The login that opened the issue"),
    milestone: str | None = Query(
        None, description="Filter by milestone number, any milestone (*) or no milestone (none)"
    ),
    assignee: str | None = Query(
        None, description="Filter by an assignee's login, any assignee (*) or no assignee (none)"
    ),
    since: str | None = Query(None, description=_SINCE_DESCRIPTION),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The repo's issues AND pulls, ordered by `sort` and `direction` as measured
    (:data:`_ISSUE_ORDERING`) and cursor-paged the way real pages this one listing.

    `after`/`before` are read off the query rather than declared: GitHub's published OpenAPI
    declares neither for this operation, so a declared parameter would put in Backlot's contract —
    and in the tool `backlot mcp` builds from it — an argument the vendor's spec does not have. The
    live API both emits and honours them (see :func:`backlot.pagination.github_cursor_offset`).
    `sort` and `direction` are declared, for the document, and read off the query too, by
    :func:`_order`.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    if state not in ISSUE_STATES:
        raise _invalid_issue_state(state)
    state_filter = state if state != "all" else None
    # Measured on api.github.com, on microsoft/vscode on 2026-12-01 and psf/requests on 2026-12-02:
    # an issue or pull stays for its milestone number, for `*` with any milestone or for `none`
    # without one. The number is read as `_read_path_number` reads a path number: on vscode `8.5`,
    # `8abc` and `8e0` each selected milestone 8 and `1.5` milestone 1, and on psf/requests `+6`,
    # `%206`, `006`, `0d6`, `6.5`, `6abc` and `6e0` each selected milestone 6 and `1_0` selected 10,
    # while `-6` and a full-width digit were refused. `none` and `*` are matched as spelt (`NONE`,
    # `%20none` and `*%20` were refused). An empty value, a value with no leading number and a
    # number the repository does not have each give the route's 422 Validation Failed envelope.
    # With an invalid `state` the only error is the `state` one, and the envelope comes ahead of a
    # `since` that cannot be read: `since=nope` beside `milestone=abc` or `milestone=999` was the
    # `milestone` 422, and beside `milestone=6` the `since` one, so the cutoff is read after the
    # milestone. A `milestone` with no `=` filters nothing, and links carry it as `milestone=`. Of
    # repeated values the last is read and echoed in links.
    milestone_number = None
    if milestone not in {None, "none", "*"} and not _written_bare(request, "milestone"):
        try:
            milestone_number = _read_path_number(milestone)
        except ValueError:
            raise _invalid_issue_filter("milestone", milestone) from None
    # kind='file' docs (source code, not issues/PRs) never appear here: the store leaves them out
    # before the rows are read, so no file takes a place a row of this repository could hold.
    all_rows = store.list_documents(
        conn,
        "github",
        repo,
        ids,
        limit=-1,
        state=state_filter if milestone_number is None else None,
        not_kind="file",
    )
    if milestone_number is not None:
        # The corpus represents milestones on rows. Validate against all visible issue and
        # pull rows in the repository before applying the state or the other filters.
        all_rows = [
            r for r in all_rows if r["milestone"] and _milestone_number(r) == milestone_number
        ]
        if not all_rows:
            raise _invalid_issue_filter("milestone", milestone)
        if state_filter is not None:
            all_rows = [
                r
                for r in all_rows
                if (r["state"] if r["state"] is not None else "open") == state_filter
            ]
    elif milestone in {"none", "*"}:
        all_rows = [r for r in all_rows if bool(r["milestone"]) == (milestone == "*")]
    # Measured on psf/requests, api.github.com, 2026-11-28 and 2026-12-05: `assignee` keeps the rows
    # the login is among the assignees of, first or not, compared without case and with trailing
    # spaces dropped; `*` keeps those with any assignee and `none` those with none, both matched as
    # sent (`*%20` and `none%20` were the 422, as a leading space and a trailing tab were). A login
    # with an account, a user's or an organization's, and nothing assigned was `[]`. Values whose
    # `users/{value}` was a 404 were the 422, and so were the empty value and `NONE`. An `assignee`
    # with no `=` filters nothing and its page links carry `assignee=`, which real answered with the
    # 422 when its own `next` was followed. Of a repeated parameter the last is read. A `state` or
    # `milestone` refused beside it is the only error, and its 422 comes ahead of a `since` that
    # cannot be read. The accounts here are the org, the corpus's users and the logins on the GitHub
    # rows the caller can see.
    if assignee is not None and not _written_bare(request, "assignee"):
        if assignee in {"none", "*"}:
            all_rows = [
                r for r in all_rows if bool(store.jcol(r, "assignees")) == (assignee == "*")
            ]
        else:
            wanted_assignee = assignee.rstrip(" ").lower()
            kept = [
                r
                for r in all_rows
                if wanted_assignee
                in {synth.github_login(a).lower() for a in store.jcol(r, "assignees")}
            ]
            if not kept:
                if wanted_assignee not in _account_logins(conn, owner, ids):
                    raise _invalid_issue_filter("assignee", assignee)
            all_rows = kept
    cutoff = _since(since)
    if cutoff is not None:
        all_rows = [r for r in all_rows if synth.utc_datetime(_updated_ts(r)) >= cutoff]
    # Measured on psf/requests, api.github.com, 2026-10-12 and 2026-10-13: an issue is served when
    # its labels include every name the value lists, comma-separated and compared without case, and
    # the last repeated parameter is the one read and the one a page link carries. A space is part
    # of a name (`%20Bug` and `Bug%20` match nothing) and an empty name between two others is a name
    # too (`Bug,,Documentation` matches nothing), but empty names at the end are dropped
    # (`Bug,` is `Bug`). A value of commas alone (`,`) or of whitespace alone (`%20`, `%09`,
    # `%C2%A0`, `%E3%80%80`) filters nothing; `%1C` to `%1F`, which `str.isspace` counts too, match
    # nothing.
    named = (labels or "").rstrip(",")
    if named and not all(ch.isspace() and not 0x1C <= ord(ch) <= 0x1F for ch in labels):
        wanted = {name.lower() for name in named.split(",")}
        all_rows = [
            row
            for row in all_rows
            if wanted <= {name.lower() for name in store.jcol(row, "labels")}
        ]
    # Measured on psf/requests, api.github.com, 2026-11-29: `creator` keeps the rows whose opening
    # login it names, compared without case, and a login that opened none is `[]` with a 200 rather
    # than a 422. An empty value filters nothing, and of a repeated parameter the last is read, as
    # `labels` is. The login is the one `_shared_obj` serves under `user.login` for the row, built
    # by the same `synth.github_login` from the same email, so the filter and the answer cannot
    # disagree about who opened an issue.
    if creator:
        wanted_creator = creator.lower()
        all_rows = [
            r for r in all_rows if synth.github_login(r["author_email"]).lower() == wanted_creator
        ]
    sort, descending = _order(request, _ISSUE_ORDERING)
    all_rows = _ordered(
        all_rows,
        _issue_sort_keys(conn, repo, sort, ids, updated_keeps_unsent=True),
        _ISSUE_ORDERING,
        sort,
        descending,
    )
    asserted = page  # kept: the page urls carry the number the caller claimed, or none at all
    page, per_page = _clamp(page, per_page)
    q = request.query_params
    start = github_cursor_offset(page, per_page, q.get("after"), q.get("before"))
    rows = all_rows[start : start + per_page]
    # A cursor and no page of 2 or more asserted beside it is the one case real writes no page
    # number, so `None` says exactly that (see `github_cursor_link_header`). Without a cursor the
    # page is the caller's own position and real writes it.
    cursored = "after" in q or "before" in q
    if not cursored:
        link_page = page
    else:
        link_page = asserted if asserted and asserted >= 2 else None
    # like the real API, /issues returns issues AND PRs (PRs carry a pull_request marker)
    ab = _api_base(request)
    body = [_issue_obj(conn, owner, repo, r, ab, _version(request)) for r in rows]
    return _paged_by_cursor(
        request,
        len(all_rows),
        _echo(
            request,
            state=state,
            **_sent(
                request, "sort", "direction", "labels", "creator", "milestone", "assignee", "since"
            ),
        ),
        body,
        link_page,
        per_page,
        start,
    )


_INT64_MAX = 2**63 - 1
_LEADING_INT_RE = re.compile(r"[ \t\n\v\f\r]*\+?(?:0[dD])?([0-9]+(?:_[0-9]+)*)")
_LEADING_DIGITS_RE = re.compile(r"[ \t\n\v\f\r]*([0-9]+)")
_LEADING_DECIMAL_RE = re.compile(
    r"[ \t\n\v\f\r]*\+?([0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE]([+-]?[0-9]+))?"
)


def _digits_to_int64(digits: str) -> int:
    """Unsigned ASCII digits to a signed 64-bit integer, or ``ValueError`` past it.

    Leading zeros are stripped first so a long run of them stays readable while an overflowing
    number is rejected before Python's 4,300-digit ``int()`` limit is reached.
    """
    trimmed = digits.lstrip("0")
    if not trimmed:
        return 0
    if len(trimmed) > 19:
        raise ValueError("path number out of range")
    value = int(trimmed)
    if value > _INT64_MAX:
        raise ValueError("path number out of range")
    return value


def _read_path_number(value: str, *, mode: str = "ruby") -> int:
    """Read an issue, pull or comment path number as real GitHub reads it.

    Seven of the nine routes that read one — ``issues/{number}``, ``issues/{number}/comments``,
    ``issues/comments/{comment_id}``, ``pulls/comments/{comment_id}``, ``pulls/{number}/comments``,
    ``pulls/{number}/commits`` and ``pulls/{number}/files`` — read the leading unsigned integer the
    way Ruby's ``String#to_i`` does: past ASCII whitespace, an optional ``+`` and an optional
    ``0d``/``0D``, taking ASCII digits with single ``_`` separators and dropping whatever follows
    (so ``1.5``, ``1.x``, ``1.json``, ``1abc``, ``1e0``, ``0d1`` and ``1_0`` are served, while
    ``-01``, ``abc`` and non-ASCII digits such as ``²`` are 404).

    Two routes depart from that. ``pulls/{number}`` (``mode="digits"``) reads leading ASCII digits
    after ASCII whitespace with no ``+``, no ``0d`` and no ``_`` grouping, so ``pulls/+1`` and
    ``pulls/0d1`` 404 while ``pulls/1.5`` and ``pulls/1abc`` are served. ``pulls/{number}/reviews``
    (``mode="decimal"``) reads a leading non-negative decimal or scientific number (optional ``+``,
    no ``0d`` or ``_``) and accepts it only when its value is a whole integer — so ``1.0``, ``1.x``,
    ``1e0``, ``1148e1``, ``1148.e1``, ``1.148e4`` and ``114800e-1`` are served while ``1.5``,
    ``1.9`` and ``1.e99999`` 404.

    Measured against api.github.com on 2026-10-10, 2026-11-20 and 2026-11-21 with a token on
    octocat/Hello-World, each request with its own cache-buster.

    A ``BeforeValidator`` rather than a ``str`` annotation keeps the parameter an ``integer`` in
    the OpenAPI schema, matching real's own spec, while turning any unparseable or out-of-range
    spelling into the route's 404 via ``errors.github.validation_body``.
    """
    if mode == "ruby":
        match = _LEADING_INT_RE.match(value)
        if not match:
            raise ValueError("invalid path number")
        return _digits_to_int64(match.group(1).replace("_", ""))
    if mode == "digits":
        match = _LEADING_DIGITS_RE.match(value)
        if not match:
            raise ValueError("invalid path number")
        return _digits_to_int64(match.group(1))
    match = _LEADING_DECIMAL_RE.match(value)
    if not match:
        raise ValueError("invalid path number")
    whole, _, frac = match.group(1).partition(".")
    stripped_left = (whole + frac).lstrip("0")
    if not stripped_left:
        return 0
    sig = stripped_left.rstrip("0")
    trailing_zeros = len(stripped_left) - len(sig)
    scale = int(match.group(2) or 0) - len(frac) + trailing_zeros
    if scale < 0 or len(sig) + scale > 19:
        raise ValueError("path number is not a 64-bit integer")
    n = int(sig) * (10**scale)
    if n > _INT64_MAX:
        raise ValueError("path number out of range")
    return n


def _read_pull_path_number(value) -> int:
    return _read_path_number(value, mode="digits")


def _read_pull_reviews_path_number(value) -> int:
    return _read_path_number(value, mode="decimal")


_PathNumber = Annotated[int, BeforeValidator(_read_path_number)]
_PullPathNumber = Annotated[int, BeforeValidator(_read_pull_path_number)]
_PullReviewsPathNumber = Annotated[int, BeforeValidator(_read_pull_reviews_path_number)]


# --- a comment by its own id ----------------------------------------------------
#
# Both routes MUST be declared ahead of `…/issues/{number}/comments` and `…/pulls/{number}/comments`:
# FastAPI matches in declaration order, and the literal `comments` would otherwise be parsed as the
# `{number}` path param and rejected as a non-integer.


def _comment_by_id(request, conn, repo: str, cid: int, ids, *, anchored: bool):
    """Resolve a served comment id back to (comment, document), or raise 404.

    404 rather than 403 for every failure — a comment the caller cannot read, one belonging to
    another repo, and one of the other kind all have to be indistinguishable from a comment that
    does not exist, or the response confirms what it is refusing to serve.
    """
    row = store.get_github_comment(conn, cid)
    if row is None or (row["path"] is not None) != anchored:
        raise HTTPException(status_code=404, detail="Not Found")
    doc = store.get_document(conn, "github", row["repo"], row["number"], visible_ids=ids)
    if doc is None or doc["repo"] != repo:
        raise HTTPException(status_code=404, detail="Not Found")
    return row, doc


@router.get("/repos/{owner}/{repo}/issues/comments/{comment_id}")
async def get_issue_comment(owner: str, repo: str, comment_id: _PathNumber, request: Request):
    """One conversation comment, the resource its own `url` points at."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row, doc = _comment_by_id(request, conn, repo, comment_id, ids, anchored=False)
    number = _issue_number(doc)
    return _gh_comment(owner, repo, number, row, _api_base(request))


@router.get("/repos/{owner}/{repo}/pulls/comments/{comment_id}")
async def get_pull_review_comment(owner: str, repo: str, comment_id: _PathNumber, request: Request):
    """One line-anchored review comment. The file it is anchored to has to be readable by this
    caller too — the collection drops such a comment, so serving it by id would be a way around
    that."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row, doc = _comment_by_id(request, conn, repo, comment_id, ids, anchored=True)
    src = _RepoFiles(conn, repo, ids)
    f = src.get(row["path"])
    if f is None:
        raise HTTPException(status_code=404, detail="Not Found")
    ab = _api_base(request)
    number = _issue_number(doc)
    patches = {
        x["filename"]: x.get("patch") for x in _pr_files(conn, owner, repo, doc, ab, ids, src)
    }
    return _gh_review_comment(owner, repo, number, doc, row, f, patches, ab)


@router.get("/repos/{owner}/{repo}/issues/{number}", response_model=GitHubIssue)
async def get_issue(owner: str, repo: str, number: _PathNumber, request: Request):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return _issue_obj(conn, owner, repo, row, _api_base(request), _version(request))


@router.get("/repos/{owner}/{repo}/issues/{number}/comments")
async def issue_comments(
    owner: str,
    repo: str,
    number: _PathNumber,
    request: Request,
    since: str | None = Query(None, description=_SINCE_DESCRIPTION),
    page: PageParam = None,
    per_page: PageParam = None,
):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None:
        raise HTTPException(status_code=404, detail="Not Found")
    # anchored=False: a line-anchored review comment belongs to /pulls/{n}/comments, and serving it
    # here too would duplicate it under a resource that means something else
    cutoff = _since(since, comments=True)
    rows = [
        c
        for c in store.github_comments(conn, row["repo"], row["number"], anchored=False)
        if cutoff is None or synth.utc_datetime(_comment_ts(c)) >= cutoff
    ]
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab = _api_base(request)
    body = [_gh_comment(owner, repo, number, c, ab) for c in rows[start : start + per_page]]
    return _paged(request, len(rows), _sent(request, "since"), body, page, per_page)


@router.get("/repos/{owner}/{repo}/pulls")
async def list_pulls(
    owner: str,
    repo: str,
    request: Request,
    state: str = _state_param(_PULL_STATE_DESCRIPTION),
    head: str | None = Query(
        None,
        description="Filter pulls by head user or head organization and branch name in the format "
        "of `user:ref-name` or `organization:ref-name`. For example: `github:new-script-format` or "
        "`octocat:test-branch`.",
    ),
    base: str | None = Query(
        None, description="Filter pulls by base branch name. Example: `gh-pages`."
    ),
    sort: str = _enum_param("created", _PULL_SORT_DESCRIPTION, _PULL_ORDERING.sorts),
    direction: str = _enum_param(None, _PULL_DIRECTION_DESCRIPTION, _DIRECTIONS),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The repo's pulls, ordered by `sort` and `direction` as measured (:data:`_PULL_ORDERING`);
    both are declared for the document and read off the query by :func:`_order`."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    # a value real does not know is served as `open`, the default (see `_invalid_issue_state`)
    applied = state if state in ISSUE_STATES else "open"
    state_filter = applied if applied != "all" else None
    prs = [
        r
        for r in store.list_documents(
            conn, "github", repo, ids, limit=-1, state=state_filter, not_kind="file"
        )
        if r["kind"] == "pull_request"
    ]
    # Measured on psf/requests, 2026-11-28 and 2026-11-30: `base` matches the base branch as
    # spelt, and an empty `base` matches none. `head` matches the owner before its last colon in
    # upper case too (`PSF:main`) and the branch after it as spelt (`psf:MAIN` matches none); a
    # `head` with no colon, or with nothing after its last one (`psf:`, `psf::`, `:`), filters
    # nothing.
    if base is not None:
        default_branch = _default_branch(conn, repo)
        prs = [r for r in prs if (r["base_ref"] or default_branch) == base]
    head_owner, colon, head_ref = (head or "").rpartition(":")
    if colon and head_ref:
        prs = [
            r
            for r in prs
            if (r["head_repo"] or f"{owner}/{repo}").split("/", 1)[0].lower() == head_owner.lower()
            and (r["head_ref"] or _UNSTATED_HEAD_REF) == head_ref
        ]
    sort, descending = _order(request, _PULL_ORDERING)
    prs = _ordered(prs, _issue_sort_keys(conn, repo, sort, ids), _PULL_ORDERING, sort, descending)
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab = _api_base(request)
    # one repository object for the whole page: every row's `base.repo` is this repository
    base_repo = _repo_obj(conn, owner, repo, ab)
    body = [
        _pr_obj(
            conn,
            owner,
            repo,
            r,
            ab,
            ids=ids,
            version=_version(request),
            listing=True,
            base_repo=base_repo,
        )
        for r in prs[start : start + per_page]
    ]
    return _paged(
        request,
        len(prs),
        _echo(request, state=state, **_sent(request, "base", "head", "sort", "direction")),
        body,
        page,
        per_page,
    )


@router.get("/repos/{owner}/{repo}/pulls/{number}")
async def get_pull(owner: str, repo: str, number: _PullPathNumber, request: Request):
    """The pull as JSON, or as its diff when `Accept` asks for one.

    ``application/vnd.github.diff`` and ``…patch`` are representations of this resource, not
    separate endpoints, so ignoring them meant a caller that piped the result to `git apply` or a
    diff viewer got the pull's JSON with a 200 and no way to notice."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None or row["kind"] != "pull_request":
        raise HTTPException(status_code=404, detail="Not Found")
    ab = _api_base(request)
    wants_diff, wants_patch = _github_media(request, "diff"), _github_media(request, "patch")
    if not (wants_diff or wants_patch) or _wildcard_leads(request):
        return _pr_obj(conn, owner, repo, row, ab, ids=ids, version=_version(request))
    files = _pr_files(conn, owner, repo, row, ab, ids)
    obj = _pr_obj(conn, owner, repo, row, ab, ids=ids, files=files, version=_version(request))
    diff = _pr_diff(files, obj["base"]["sha"])
    # A diff named beside a patch is served, at any weight of either (measured 2026-10-26).
    if wants_patch and not wants_diff:
        return Response(
            content=_pr_mbox(row, obj, files, diff).encode(),
            headers={"Content-Type": _representation_content_type(request)},
        )
    return Response(
        content=diff.encode(), headers={"Content-Type": _representation_content_type(request)}
    )


@router.get("/repos/{owner}/{repo}/pulls/{number}/reviews")
async def pull_reviews(
    owner: str,
    repo: str,
    number: _PullReviewsPathNumber,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None:
        raise HTTPException(status_code=404, detail="Not Found")
    ab = _api_base(request)
    number = _issue_number(row)
    sha = hashlib.sha1(_seed(row).encode()).hexdigest()[:40]
    reviews = store.jcol(row, "reviews")
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    out = []
    # the enumeration counts from the review's place in the WHOLE listing, not in the page: `i`
    # seeds the id and the timestamp, so a review's identity has to stay put whatever page it is on
    for i, rv in enumerate(reviews[start : start + per_page], start=start + 1):
        rid = synth.github_number(_seed(row) + str(i))
        pr_url = f"{ab}/repos/{owner}/{repo}/pulls/{number}"
        out.append(
            {
                "id": rid,
                "node_id": synth.node_id("PullRequestReview", rid),
                "user": _gh_user(rv.get("author_email", "reviewer@x"), ab),
                "body": rv.get("body", ""),
                "state": rv.get("state", "COMMENTED"),
                "submitted_at": synth.rfc3339(synth.epoch(_seed(row)) + i * 60),
                "commit_id": sha,
                "author_association": "MEMBER",
                "html_url": f"https://github.com/{owner}/{repo}/pull/{number}#pullrequestreview-{rid}",
                "pull_request_url": pr_url,
                "_links": {
                    "html": {
                        "href": f"https://github.com/{owner}/{repo}/pull/{number}#pullrequestreview-{rid}"
                    },
                    "pull_request": {"href": pr_url},
                },
            }
        )
    return _paged(request, len(reviews), {}, out, page, per_page)


@router.get("/repos/{owner}/{repo}/pulls/{number}/comments")
async def pull_review_comments(
    owner: str,
    repo: str,
    number: _PathNumber,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    """A pull's REVIEW comments — the line-anchored ones. A different resource from both
    ``/issues/{n}/comments`` (the conversation) and ``/pulls/{n}/reviews`` (approve/request-changes
    events): a corpus marks a comment as this one by giving it a ``path``.

    A pull with none answers ``[]``, which is also what real GitHub does — and what this returned for
    every pull before ``github_comments`` could hold the anchoring. A 404 (the behaviour before that)
    aborts any client that renders a pull from its metadata, conversation, review comments and files.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None or row["kind"] != "pull_request":
        raise HTTPException(status_code=404, detail="Not Found")
    src = _RepoFiles(conn, repo, ids)
    resolved = _resolved_review_comments(conn, row, src)
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    window = resolved[start : start + per_page]
    body = []
    if window:  # the pull may have no review comments, or the page be past the ones it has
        ab = _api_base(request)
        # The same changeset this pull's diff serves, so a comment's `diff_hunk` and the diff agree.
        patches = {
            f["filename"]: f.get("patch") for f in _pr_files(conn, owner, repo, row, ab, ids, src)
        }
        body = [_gh_review_comment(owner, repo, number, row, c, f, patches, ab) for c, f in window]
    return _paged(request, len(resolved), {}, body, page, per_page)


@router.get("/repos/{owner}/{repo}/pulls/{number}/commits")
async def pull_commits(
    owner: str,
    repo: str,
    number: _PathNumber,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The pull's commits — one, the head, which is what the pull object already claims.

    Here because ``_links.commits``/``commits_url`` name it: a field whose whole purpose is to be
    followed must lead somewhere, and a 404 at the end of an advertised link is a worse answer for
    the caller than no link at all. Nothing is invented — the sha, the message and the author are the
    pull's own, and Backlot keeps no history to draw a second commit from (see ``get_tree``).
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None or row["kind"] != "pull_request":
        raise HTTPException(status_code=404, detail="Not Found")
    ab = _api_base(request)
    sha = hashlib.sha1(_seed(row).encode()).hexdigest()
    author = _gh_user(row["author_email"], ab)
    created = synth.rfc3339(row["created_ts"] or synth.epoch(_seed(row)))
    # `commit.author` is a GIT author — name/email/date — and not the GitHub user beside it. Real
    # serves both because they are different things: one signed the commit, one has an account.
    git_author = {"name": author["login"], "email": row["author_email"], "date": created}
    tree_sha = _repo_tree_sha(repo)
    commits = [
        {
            "sha": sha,
            "node_id": synth.node_id("Commit", sha[:12]),
            "commit": {
                "author": git_author,
                "committer": git_author,
                "message": row["title"],
                "tree": {"sha": tree_sha, "url": f"{ab}/repos/{owner}/{repo}/git/trees/{tree_sha}"},
                "url": f"{ab}/repos/{owner}/{repo}/git/commits/{sha}",
                "comment_count": 0,
            },
            "url": f"{ab}/repos/{owner}/{repo}/commits/{sha}",
            "html_url": f"https://github.com/{owner}/{repo}/commit/{sha}",
            "author": author,
            "committer": author,
            "parents": [],  # no history is kept, so the head has no parent to name
        }
    ]
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    return _paged(request, len(commits), {}, commits[start : start + per_page], page, per_page)


@router.get("/repos/{owner}/{repo}/statuses/{sha:path}")
async def commit_statuses(
    owner: str,
    repo: str,
    sha: str,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    """Statuses for a commit: always empty, and empty is the honest answer rather than a stub.

    A corpus records no CI, and real GitHub answers `[]` for a sha nobody reported a status on — so
    this is a shape a client will meet in production, not a Backlot-only degenerate case. It exists
    because a pull's ``statuses_url`` and ``_links.statuses`` name it.

    Empty is the answer for a ref that EXISTS. One that names nothing is a 404, as on real, where
    `/statuses/main` answers `[]` and `/statuses/totally-made-up` 404s (measured on psf/requests) —
    the same question :func:`_resolve_commit_ish` answers for `/commits` and `git/trees`. The ref is
    the trailing path for the same reason it is there: `/statuses/bug/5671` resolves on real.

    The page parameters change no body while the listing is empty; they are here because real accepts
    them — `kubernetes/kubernetes` at `?per_page=1` answers one status with a `Link` (measured
    2026-09-04) — and the contract is what `backlot mcp` hands an agent as a tool.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)  # a repo this caller cannot see must not answer for its shas
    resolved, _ = _resolve_commit_ish(
        conn, owner, repo, _ref_as_sent(sha), ids, allow_bare_tags=True
    )
    if resolved is None:
        raise HTTPException(status_code=404, detail="Not Found")
    page, per_page = _clamp(page, per_page)
    return _paged(request, 0, {}, [], page, per_page)


@router.get("/repos/{owner}/{repo}/pulls/{number}/files")
async def pull_files(
    owner: str,
    repo: str,
    number: _PathNumber,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The pull's changed-file list (``filename``/``status``/``additions``/``deletions``/``patch``),
    paginated as the real API paginates it. See the changeset note below for where it comes from."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    row = _resolve(conn, repo, number, ids)
    if row is None or row["kind"] != "pull_request":
        raise HTTPException(status_code=404, detail="Not Found")
    files = _json_file_objects(_pr_files(conn, owner, repo, row, _api_base(request), ids))
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    return _paged(request, len(files), {}, files[start : start + per_page], page, per_page)


@router.get("/repos/{owner}/{repo}/git/ref/{ref:path}")
async def get_git_ref(owner: str, repo: str, ref: str, request: Request):
    """Resolve a ref (``heads/main``, ``heads/release/2026-03``, ``tags/v1``) to a commit.

    The ref is the trailing PATH, which is the whole reason a client reaches for this instead of
    ``/branches/{branch}``: a branch name containing a slash does not fit in one path segment, so
    without this route such a branch cannot be pinned to a commit at all.

    A ref that exists resolves to the repo's snapshot commit, since Backlot keeps no commit
    history (see :func:`get_tree`). WHICH refs exist is knowable, and real 404s the rest:

    - ``heads/{name}`` for a name :func:`_branch_names` holds. `heads/totally-made-up` is a 404 on
      psf/requests, and answering it here made "which branches does this repo have" resolve one
      way through ``/branches`` and another through this route.
    - ``pull/{n}/head`` for a pull that exists, and ``pull/{n}/merge`` only while it is still
      OPEN. Real drops the merge ref when the pull closes: on psf/requests, #7616 (merged) and
      #7589 (closed, unmerged) answer 404 on ``…/merge`` and 200 on ``…/head``, where open #7586
      answers 200 on both. A number that names no pull is a 404 either way (#999999 on
      pydantic/pydantic). Restricting this route to branches would 404 a ref real resolves.
    - ``tags/{name}`` for a tag the repo states. One it does not state has nothing to resolve to,
      which is the same answer ``/tags`` gives for it.
    - Nothing else — ``refs/heads/main``, the fully-qualified git spelling, included. Real takes
      ``heads/main`` here and 404s the qualified form with the get-a-reference endpoint's own body
      (measured on psf/requests), so it is a missing ref rather than a missing route. This used to
      be stripped and accepted, which let a client sending the git spelling pass here and 404 in
      production. The ref this route ANSWERS with is still fully qualified, as real's is.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    ref = _ref_as_sent(ref)
    if not _ref_exists(conn, owner, repo, ref, ids):
        raise HTTPException(status_code=404, detail="Not Found")
    ab = _api_base(request)
    sha = _repo_commit_sha(repo)
    return {
        "ref": f"refs/{ref}",
        "node_id": synth.node_id("Ref", synth.github_number(f"{repo}:{ref}")),
        "url": f"{ab}/repos/{owner}/{repo}/git/ref/{ref}",
        "object": {
            "type": "commit",
            "sha": sha,
            "url": f"{ab}/repos/{owner}/{repo}/git/commits/{sha}",
        },
    }


def _ref_exists(conn, owner: str, repo: str, ref: str, ids) -> bool:
    """Whether `ref` — already stripped of any `refs/` prefix — names something in this repo. The
    namespaces are :func:`get_git_ref`'s; a pull's number is checked against the pulls the CALLER
    can see, so a ref is not a way to learn a restricted pull exists."""
    head, _, name = ref.partition("/")
    if head == "heads":
        return bool(name) and name in _branch_names(conn, owner, repo, ids)
    if head == "tags":
        return bool(name) and name in _repo_tags(conn, repo)
    if head == "pull":
        number, _, kind = name.partition("/")
        # Only a pull's number in its own decimal spelling names its ref. Measured on
        # octocat/Hello-World (api.github.com, 2026-10-11): `pull/11482/head` and `…/merge` are
        # 200, and the same number in fullwidth, Arabic-Indic or Devanagari digits, with leading
        # zeros or a sign, and `²` are each the 404 an unknown number gets. Nineteen digits hold
        # every number SQLite stores (`store.github_by_number` misses one past 64 bits), and the
        # bound keeps `int()` off a string longer than the 4,300 digits it converts.
        if kind not in ("head", "merge") or not (
            number.isascii()
            and number.isdigit()
            and len(number) <= 19
            and str(int(number)) == number
        ):
            return False
        row = store.github_by_number(conn, repo, int(number), ids)
        if row is None or row["kind"] != "pull_request":
            return False
        # A merge ref is git's preview of the pull applied to its base, and it stops existing when
        # there is nothing left to merge — so it is the pull's state, not its existence, that
        # decides. `state` is COALESCEd because a corpus that states none means open.
        open_pull = (row["state"] or "open") == "open" and not row["merged_at"]
        return kind == "head" or open_pull
    return False


@router.get("/repos/{owner}/{repo}/git/trees/{ref:path}")
async def get_tree(
    owner: str, repo: str, ref: str, request: Request, recursive: str | None = Query(None)
):
    """The repo's file set as a git tree (real API shape). `recursive=` with any value, the empty
    one, `0` and `false` included, returns every blob/tree entry; without it, or written bare as
    `?recursive`, only the entries directly under root. Repeated, the last one decides. Measured on
    api.github.com (2026-10-04): psf/requests answers 21 entries flat and 153 recursive.

    `ref` selects WHICH tree, exactly as on real GitHub: a SUBTREE's own sha — the one a client
    reads out of a parent listing's `tree` entry — answers that directory's entries, with paths
    relative to it. That is how a client walks a repo one level at a time (fsspec's
    `GithubFileSystem` does), and answering the root instead does not fail loudly: it reports the
    root's entries under the child's name, so listing `src` yields `src/src` and `src/config` and a
    recursive walk descends until it runs out of stack.

    Everything else `ref` may be is a commit-ish resolving to the ROOT tree: a branch or a tag, by
    name or as `refs/heads/…`, `heads/…` or `refs/tags/…`, or a sha this server hands out as a
    commit, in full or by a prefix of 5 or more characters (see :func:`_resolve_commit_ish`).
    `tags/{tag}` answers real's 422, `Invalid object requested`, and a ref that is none of those is
    a 404, as on real, where both `totally-made-up` and a 40-hex sha naming no object answer 404
    (measured on psf/requests). This route used to answer the root for any of them, which made a
    name no branch listing held resolve to a tree.

    A tree sha, the root's or a subtree's, resolves in full or by a prefix of 5 or more characters,
    as a commit sha does, and `sha` and `url` name what `ref` resolved to: that tree, or the commit a
    commit-ish resolves to. Measured on psf/requests on 2026-12-06, where 4 of 11 five-character
    prefixes of tree and commit shas answered 404 though no other object of its branches, tags and
    pull heads starts with them.

    A subtree sha resolves PER CALLER, because the entries it is matched against are already
    `visible_ids`-scoped: a token that can see nothing inside a folder does not find that folder's
    sha, and gets a 404 where a wider token gets the folder. No content crosses the ACL.

    **A tree keeps no history**, so every other `ref` — a branch name, or a sha from /branches,
    /commits or git/ref — resolves to the repo's CURRENT root. FILES themselves do have history: a
    corpus may state several snapshots of one path, and `/contents/{path}?ref=` reaches them (see
    :func:`get_contents`). What has no per-ref shape is the tree — there is no mapping from a ref to
    the set of snapshots that were current at it — so this route answers HEAD for every ref, and a
    path appears exactly once however many snapshots it holds. Two consequences a client author will
    otherwise assume away:

    - Pinning to a commit sha gives no immutability guarantee. A blob sha is content-addressed and
      stable, but the tree a commit sha resolves to moves whenever the corpus changes, so caching a
      snapshot against a commit sha caches a moving target.
    - Because there is no before/after state, a pull's changeset is synthesized out of this same
      snapshot rather than diffed from it (see :func:`_pr_files`) — which is also why a file the
      changeset reports as `removed` is still present here.

    The ref is the trailing PATH, as on `git/ref`: a branch name may contain a slash and real
    resolves one here (`git/trees/bug/5671` on psf/requests answers that branch's tree).

    `truncated` follows the real caps (:data:`TREE_MAX_ENTRIES` / :data:`TREE_MAX_BYTES`)."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    ref = _ref_as_sent(ref)
    ab = _api_base(request)
    rows = store.list_repo_files(conn, repo, ids)
    entries = _tree_from_paths(owner, repo, rows, ab)
    # The trees `ref` may name, each with its directory, None for the root. `_dir_sha` is a pure
    # function of (repo, path), so these are exactly the shas a listing hands out.
    trees = {_repo_tree_sha(repo): None}
    trees.update({_dir_sha(repo, e["path"]): e["path"] for e in entries if e["type"] == "tree"})
    named = [t for t in trees if _HEX_SHA_PREFIX.fullmatch(ref) and t.startswith(ref.lower())]
    if len(named) == 1:
        sha = named[0]
    else:
        sha, is_bare_tag = _resolve_commit_ish(conn, owner, repo, ref, ids)
        if is_bare_tag:
            raise HTTPException(
                status_code=422,
                detail="Invalid object requested. SHA must identify a commit or a tree.",
            )
        if sha is None:
            raise HTTPException(status_code=404, detail="Not Found")
    subtree = trees.get(sha)
    if subtree is not None:
        prefix = subtree + "/"
        entries = [
            {**e, "path": e["path"][len(prefix) :]} for e in entries if e["path"].startswith(prefix)
        ]
    if recursive is None or _written_bare(request, "recursive"):
        entries = [e for e in entries if "/" not in e["path"]]
    entries, truncated = _cap_tree(entries)
    return {
        "sha": sha,
        "url": f"{ab}/repos/{owner}/{repo}/git/trees/{sha}",
        "tree": entries,
        "truncated": truncated,
    }


def _cap_tree(entries: list[dict]) -> tuple[list[dict], bool]:
    """Apply the real API's tree caps, returning ``(entries, truncated)``.

    Real GitHub caps a recursive tree at 100k entries / 7 MB and sets `truncated: true`; a server
    reports `false` unconditionally means a client's truncation-handling path — the fallback where
    it walks the tree one level at a time instead — is never exercised. The whole-list `dumps` is
    the common case and runs once; the per-entry loop only runs for a tree that actually overflows.
    """
    if len(entries) > TREE_MAX_ENTRIES:
        return entries[:TREE_MAX_ENTRIES], True
    if len(json.dumps(entries)) <= TREE_MAX_BYTES:
        return entries, False
    kept, size = [], 2  # the enclosing brackets
    for e in entries:
        size += len(json.dumps(e)) + 1
        if size > TREE_MAX_BYTES:
            break
        kept.append(e)
    return kept, True


async def _contents_response(
    owner: str, repo: str, path: str, request: Request, ref: str | None = None
):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    _require_ref(conn, owner, repo, ref, ids, allow_bare_tags=True)
    ab = _api_base(request)
    effective_ref = ref or _default_branch(conn, repo)
    path = path.strip("/")
    if path:
        row = store.get_repo_file(conn, repo, path, ids, ref=ref)
        if row is not None:
            return _raw_response(request, row["content"], unread=1.0) or _file_obj(
                owner, repo, row, ab, effective_ref
            )
    rows = store.list_repo_files(conn, repo, ids)
    if ref in store.github_file_refs(conn, repo, ids):
        # each file here is listed as the snapshot `ref` names, the one its entry's `url` serves
        rows = [
            store.get_repo_file(conn, repo, r["path"], ids, ref=ref)
            if _dirname(r["path"]) == path
            else r
            for r in rows
        ]
    entries = _tree_from_paths(owner, repo, rows, ab)
    is_dir = path == "" or any(
        e["path"] == path or e["path"].startswith(path + "/") for e in entries
    )
    if not is_dir:
        raise HTTPException(status_code=404, detail="Not Found")
    children = [e for e in entries if _dirname(e["path"]) == path]
    body = [_contents_child(owner, repo, e, ab, effective_ref) for e in children]
    # api.github.com, GET /repos/{owner}/{repo}/contents[/{path}], 2026-12-03: object and
    # object+json describe a directory with the ordinary array under `entries`, at root too. Raw
    # keeps the array; a heavier wildcard keeps it beside object, while object at q=0 or beside raw
    # still wraps it. The object's links name the ref the read sent, a slash kept as it is
    # (`?ref=bug/5671`), and the default branch when it sent none or an empty one.
    if _github_media(request, "object") and not _wildcard_leads(request, unread=1.0):
        sha = _dir_sha(repo, path) if path else _repo_tree_sha(repo)
        tree = {"path": path, "type": "tree", "sha": sha}
        return {**_contents_child(owner, repo, tree, ab, effective_ref), "entries": body}
    return body


def _require_ref(
    conn, owner: str, repo: str, ref: str | None, ids, *, allow_bare_tags: bool
) -> None:
    """404 unless `ref` names something on this repo, which real does for a ref it has no object
    for (`?ref=totally-made-up` on psf/requests).

    Wider than the branch listing by one set: a corpus NAMES the snapshots of a file it states
    (`store.github_file_refs`), and those refs are how an older revision is addressable at all.
    They are refs without being branches, so they resolve here and are absent from `/branches`.

    An EMPTY value is an absent one — real answers `contents/README.md?ref=` with the file — the
    same reading `list_branches` gives an empty `?protected=`.

    The 404 carries real's own body, which is not the generic one every other ref route sends:
    `No commit found for the ref {ref}`, against the contents documentation (measured). A client
    matching on the message needs the real text, the reason :func:`_no_commit_for_sha` exists for
    `/commits`.
    """
    if not ref:
        return
    resolved, _ = _resolve_commit_ish(conn, owner, repo, ref, ids, allow_bare_tags=allow_bare_tags)
    if resolved is not None:
        return
    if ref not in store.github_file_refs(conn, repo, ids):
        exc = HTTPException(status_code=404, detail="Not Found")
        exc.github_body = {
            "message": f"No commit found for the ref {ref}",
            "documentation_url": "https://docs.github.com/v3/repos/contents/",
            "status": "404",
        }
        raise exc


@router.get("/repos/{owner}/{repo}/contents")
async def get_contents_root(owner: str, repo: str, request: Request, ref: str | None = Query(None)):
    return await _contents_response(owner, repo, "", request, ref)


@router.get("/repos/{owner}/{repo}/contents/{path:path}")
async def get_contents(
    owner: str, repo: str, path: str, request: Request, ref: str | None = Query(None)
):
    """`ref` selects a SNAPSHOT of the file when the corpus named one; see store.get_repo_file for
    why an unnamed ref answers HEAD instead of 404. A directory listing ignores it — the tree has
    no per-ref shape here (the no-history simplification in :func:`get_tree`).

    A path ending in a slash is a 302 to the id-keyed spelling without it, which is real's own
    answer. Measured 2026-09-22: `contents/backlot/`, `contents/README.md/` and
    `contents/no-such-dir/` all answer `302` to
    `https://api.github.com/repositories/{id}/contents/{path}`, so the redirect is reached before
    the path resolves to anything; the `Location` carries no query, `?ref=main` included; and the
    id-keyed spelling redirects to itself the same way.

    What it does NOT precede is the repository: a repository that does not exist, an owner that
    does not, and one the caller cannot see are each a 404 rather than a redirect (measured the
    same day on three such paths), so the credential and the repository are resolved first and the
    redirect answers only for a repository this caller can read.
    """
    if path.endswith("/"):
        conn = auth.conn(request)
        caller = _require(request)
        _require_repo(conn, repo, auth.visible_ids(request, caller))
        target = _redirect_to_the_slash_free_contents_path(request, repo, path)
        # Real's redirect carries `text/html;charset=utf-8`, no space, and an empty body, measured
        # on the four redirects the docstring lists.
        return Response(
            status_code=302,
            headers={"Location": target, "Content-Type": "text/html;charset=utf-8"},
        )
    return await _contents_response(owner, repo, path, request, ref)


# What the contents redirect's `Location` leaves unencoded, beside the letters, digits and `-._~`
# that `quote` always leaves. Measured 2026-09-28 by sending each byte 0x01-0x7F percent-encoded in
# `contents/x%XXy/` on python/cpython: these come back as the character, `%2F` included as a `/`,
# and every other byte comes back as `%XX` in upper case (the controls, the space, the backtick
# and `"#$%<>?@\^{|}`), as does UTF-8 (`%C3%A9`, and `%eb` sent is `%EB`). So real decodes the
# path and encodes it again rather than echoing what was sent: `%28` sent is `(` in the `Location`.
_CONTENTS_LOCATION_SAFE = "/!&'()*+,:;=[]"


def _redirect_to_the_slash_free_contents_path(request: Request, repo: str, path: str) -> str:
    """Where real points a `contents` path that ends in a slash: the id-keyed spelling of the same
    path with ONE slash gone, absolute, and carrying no query.

    One, not all of them: measured 2026-09-22, `contents/backlot//` points at `contents/backlot/`
    and `contents///` at `contents//`, so a path carrying several takes a hop per slash and a
    client following redirects walks them off one at a time.

    `path` arrives decoded, so it is encoded again the way real encodes it
    (``_CONTENTS_LOCATION_SAFE``): `contents/a%3Fb/` points at `contents/a%3Fb`, where the decoded
    `a?b` would name the file `a` with a query.
    """
    rest = quote(path[:-1], safe=_CONTENTS_LOCATION_SAFE)
    return f"{_api_base(request)}/repositories/{synth.github_user_id(repo)}/contents/{rest}"


@router.get("/repos/{owner}/{repo}/git/blobs/{sha}")
async def get_blob(owner: str, repo: str, sha: str, request: Request):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    # Measured on psf/requests on 2026-10-03: a seven-character prefix, an upper-case sha and
    # `zzzz` each answered this 422 with the route's own documentation_url, where a well-formed
    # sha naming no blob is the 404 below. Upper case is refused here though `commits/{ref}`
    # resolves it. A repository that does not exist is the 404 above, whatever the sha (measured
    # 2026-10-05 with `zzzz` on a missing repository and on a missing owner).
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise HTTPException(
            status_code=422,
            detail="The sha parameter must be exactly 40 characters and contain only [0-9a-f].",
        )
    # every snapshot, not just HEAD: a blob sha is content-addressed, so a superseded snapshot
    # keeps its own and stays fetchable at it (see store.iter_repo_file_snapshots). Streamed, so a
    # match stops the scan rather than reading the repo's every file first.
    row = next(
        (
            r
            for r in store.iter_repo_file_snapshots(conn, repo, ids)
            if _blob_sha(r["content"]) == sha
        ),
        None,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Not Found")
    content = row["content"]
    ab = _api_base(request)
    raw = _raw_response(request, content, _BLOB_RAW_TYPE)
    if raw is not None:
        return raw
    return {
        "sha": sha,
        "node_id": synth.node_id("Blob", sha[:12]),
        "size": len(content.encode()),
        "encoding": "base64",
        "content": base64.b64encode(content.encode()).decode(),
        "url": f"{ab}/repos/{owner}/{repo}/git/blobs/{sha}",
    }


@router.get("/repos/{owner}/{repo}/branches")
async def list_branches(
    owner: str,
    repo: str,
    request: Request,
    protected: str | None = Query(None),
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The repo's branches: the default branch, plus the refs its pulls advertise.

    Which refs those are, and why, is :func:`_branch_names` — including the caller scoping, since
    the listing is built from pulls and pulls are ACL-filtered.

    A listed branch is real's SHORT branch, not the object :func:`get_branch` serves below: on
    api.github.com an item's `commit` carries `sha` and `url` and stops there, where the
    single-branch route nests the whole commit under the same key. Serving the longer object from
    both would hand a client a field real GitHub never sends here.

    `?protected=` selects, so it is honoured rather than ignored: a client that asked for the
    protected branches and got an unprotected one back would read that branch as push-guarded. Real
    has three answers — only protected branches for a true value, only unprotected ones for a false
    value, and all of them when the parameter is omitted or empty. Which spellings real reads as
    false is :func:`_truthy`, with the measurement.

    All three answers are distinct for a repo whose `subtype: "repo"` record states which branches
    are protected. For one that does not, every branch is unprotected and real's last two coincide
    — a pull cannot imply protection, so an inferred listing has none (see :func:`_branch_rows`).

    `?protected=` selects AHEAD of the page cut, so the `Link` counts the pages of the selection:
    `?protected=false&per_page=1` on fastapi/fastapi (2026-10-05) answers one of the 24 unprotected
    branches and reports `rel="last"` page 24, not the 25 of the whole listing.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    rows = _branch_rows(conn, owner, repo, ids)
    if protected:  # an empty or absent value leaves the listing unfiltered
        rows = [b for b in rows if b["protected"] is _truthy(protected)]
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    sha = _repo_commit_sha(repo)
    url = f"{_api_base(request)}/repos/{owner}/{repo}/commits/{sha}"
    body = [
        {"name": b["name"], "commit": {"sha": sha, "url": url}, "protected": b["protected"]}
        for b in rows[start : start + per_page]
    ]
    return _paged(request, len(rows), _echo(request, protected=protected), body, page, per_page)


@router.get("/repos/{owner}/{repo}/tags")
async def list_tags(
    owner: str,
    repo: str,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    """The tags a `subtype: "repo"` record stated, or `[]` for a repo that stated none.

    Empty rather than absent for a repo with no tags. Real GitHub answers `[]` there —
    octocat/Hello-World does — so this is a shape a client meets in production, where a 404 would
    be one it only ever meets here. Same reasoning as `/statuses/{sha}`, empty because Backlot has
    no CI.

    The item is real's, measured on psf/requests: `name`, `commit: {sha, url}`, `zipball_url`,
    `tarball_url` and `node_id`, with the archive urls spelling the ref out in full as
    `refs/tags/{name}`. Every tag resolves to the repo's one snapshot commit, as every branch does
    — Backlot keeps no commit history (see :func:`get_tree`), so a tag cannot point at a different
    one.

    Paged like the rest of the router, and real pages it too: `?per_page=2` there answers two tags
    with a `rel="last"` counting all 161.
    """
    conn = auth.conn(request)
    caller = _require(request)
    _require_repo(conn, repo, auth.visible_ids(request, caller))
    names = _repo_tags(conn, repo)
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab, sha = _api_base(request), _repo_commit_sha(repo)
    body = [
        {
            "name": name,
            "commit": {"sha": sha, "url": f"{ab}/repos/{owner}/{repo}/commits/{sha}"},
            "zipball_url": f"{ab}/repos/{owner}/{repo}/zipball/refs/tags/{name}",
            "tarball_url": f"{ab}/repos/{owner}/{repo}/tarball/refs/tags/{name}",
            "node_id": synth.node_id("Ref", synth.github_number(f"{repo}:tags/{name}")),
        }
        for name in names[start : start + per_page]
    ]
    return _paged(request, len(names), {}, body, page, per_page)


async def get_branch_protection(owner: str, repo: str, branch: str, request: Request):
    """Where `protection_url` points: real's 404 for a caller without repo-admin rights.

    Real gates this on those rights and answers everyone else `Not Found`, protected branch or not
    (psf/requests `main` and `3.0`, 2026-09-03). The admin answers need what a corpus does not
    state — `Branch not protected`, or a 200 carrying the classic configuration — so nothing here
    resolves; the credential and the owner are still the router-wide dependencies'.

    Registered above :func:`get_branch` so the trailing `/protection` beats a name that could
    swallow it, which is real's precedence: `/branches/bug/5671/protection` on psf/requests, where
    `bug/5671` IS a branch, answers this anchor and not get-a-branch's. A branch actually named
    `…/protection` is therefore unreachable on both.
    """
    raise HTTPException(status_code=404, detail="Not Found")


class _GreedyPathRoute(APIRoute):
    """A route whose `:path` parameter yields to any operation of :data:`_PUBLISHED_NOT_SERVED` on
    the same method and path.

    `GET /repos/{owner}/{repo}/branches/{branch:path}`, its `/protection` and
    `GET /repos/{owner}/{repo}/commits/{sha:path}` take a slash so a slashed branch or ref name
    such as `bug/5671` resolves, while still leaving the published operations under
    `branches/{branch}/` and `commits/{sha}/`, `PUT` and `DELETE` of `/protection` among them, to
    :func:`refuse_an_unserved_operation` and the router's 404. Measured against api.github.com on
    2026-12-26 on `psf/requests`: `GET` of each of the nine `branches/bug/5671/protection/<sub>`
    sub-resources answered its own `branch-protection#…` 404 and each of the seven
    `commits/bug/5671/<sub>` sub-resources answered 200, while
    `GET …/branches/bug/5671/nosuchthing`, `…/branches/bug/5671/rename`, `…/branches/main/rename`,
    `…/branches/bug/5671/protection/nosuch` and `…/branches/main/protection/ENFORCE_ADMINS` were
    `get-a-branch`'s 404 "Branch not found", and `GET …/commits/bug/5671/nosuchthing` was
    `get-a-commit`'s 422.
    """

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] == "http" and is_an_unserved_operation(scope["method"], scope["path"]):
            return Match.NONE, {}
        return super().matches(scope)


async def get_branch(owner: str, repo: str, branch: str, request: Request):
    """One branch, if the listing holds it — 404 otherwise, as real answers for a name no branch
    has (measured on psf/requests).

    The name is the trailing PATH because a branch name may contain a slash and real serves it
    whole: `/branches/bug/5671` on psf/requests answers that branch, where a single path segment
    could only 404 it. A slash stays a slash in the urls below, unescaped, as real spells them.

    Six members on every branch, protected or not — measured 2026-09-03 across 30 branches of 28
    repos, none omitting one or carrying a seventh. `_links.html` is github.com, the host every
    `html_url` here is already spelt against; `self` and `protection_url` are Backlot's own, built
    from the branch this route resolved, like the `commit.url` beside them.

    **`protection.enabled` is not `protected`.** It reports CLASSIC protection where `protected`
    covers any mechanism, so real answers `protected: true` with `enabled: false` for a
    ruleset-protected branch (fastapi/fastapi `master`, brekkylab/backlot `main`) and
    `enabled: true` for a classic one (psf/requests `main`, 15 of the 22 protected branches
    measured). A corpus states the one bit and no mechanism, and Backlot serves no rulesets route,
    so it reads as classic — the other reading calls a branch protected with nothing served to say
    why.

    `required_status_checks` is real's empty block either way, measured on an unprotected branch
    (psf/requests `3.0`) and a classic-protected one requiring no check (django/django `main`): a
    corpus records no CI, which is also why `/statuses/{sha}` answers `[]`.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    branch = _ref_as_sent(branch).removeprefix("refs/heads/")
    found = next((b for b in _branch_rows(conn, owner, repo, ids) if b["name"] == branch), None)
    if found is None:
        raise HTTPException(status_code=404, detail="Branch not found")
    ab = _api_base(request)
    commit_sha, tree_sha = _repo_commit_sha(repo), _repo_tree_sha(repo)
    self_url = f"{ab}/repos/{owner}/{repo}/branches/{branch}"
    return {
        "name": branch,
        "commit": {
            "sha": commit_sha,
            "commit": {"tree": {"sha": tree_sha}},
            "url": f"{ab}/repos/{owner}/{repo}/commits/{commit_sha}",
        },
        "_links": {
            "self": self_url,
            "html": f"https://github.com/{owner}/{repo}/tree/{branch}",
        },
        "protected": found["protected"],
        "protection": {
            "enabled": found["protected"],
            "required_status_checks": {
                "enforcement_level": "off",
                "contexts": [],
                "checks": [],
            },
        },
        "protection_url": f"{self_url}/protection",
    }


router.add_api_route(
    "/repos/{owner}/{repo}/branches/{branch:path}/protection",
    get_branch_protection,
    methods=["GET"],
    route_class_override=_GreedyPathRoute,
)

router.add_api_route(
    "/repos/{owner}/{repo}/branches/{branch:path}",
    get_branch,
    methods=["GET"],
    route_class_override=_GreedyPathRoute,
)


async def get_commit(owner: str, repo: str, sha: str, request: Request):
    """One commit, by sha or by a ref standing for one — real takes a branch name here and answers
    that branch's head (`/commits/main` and `git/trees/main` report the same sha on psf/requests),
    a slashed one included, which is why the ref is the trailing path.

    A ref naming no commit is real's 422 rather than a 404 (see :func:`_no_commit_for_sha`). This
    route used to echo any string back as a sha with a 200, so a client that pinned to a name it
    had misspelled read a commit that does not exist.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    sha = _ref_as_sent(sha)
    resolved, _ = _resolve_commit_ish(conn, owner, repo, sha, ids)
    if resolved is None:
        raise _no_commit_for_sha(sha)
    # A NAME, qualified ref or sha prefix resolves to the 40-hex commit sha it stands for rather
    # than being echoed back as one: real answers `/commits/main` with the branch's own sha, the
    # value `/branches/main` reports under `commit.sha` (both `dae7ef63…` on psf/requests), and
    # carries it in `url` and `node_id` too.
    sha = resolved
    # `diff`, `patch` and `sha` are representations of the commit: the diff and the patch are
    # :func:`_commit_diff_response`'s, and the sha is the 40-hex sha alone with the sha in quotes as
    # its `ETag`. A member names one at any weight, `q=0` too, by its name as spelt (`DIFF` and
    # `PATCH` are the JSON). A diff or a patch named beside the sha is the diff or the patch, a diff
    # beside a patch is the diff, and a `*/*` weighted above all of them is the JSON. Measured on
    # psf/requests at 2022-11-28: `…diff`, `…v3.diff`, `…diff+json`, `…patch` and `…patch+json` on
    # 2026-11-28; `…sha`, `…sha+json` and `…v3.sha` on a branch name, a 7-character prefix and the
    # full sha alike on 2026-11-29; `diff;q=0, sha` and `sha;q=0, diff;q=0` on 2026-11-30; and on
    # 2026-12-10 `diff;q=0`, `sha;q=0`, `…DIFF` and `…PATCH` alone, `diff;q=0` beside
    # `application/json`, `text/html` and `raw` and, as the JSON, beside `*/*` on either side,
    # `patch;q=0` beside `sha`, and `diff, patch` and `patch, diff`. `raw` alone is the JSON.
    named = {
        m[2] for member in _accept_members(request) if (m := _GITHUB_MEDIA.fullmatch(member[1]))
    }
    if not _wildcard_leads(request):
        if named & {"diff", "patch"}:
            return _commit_diff_response(
                conn, owner, repo, sha, ids, request, as_patch="diff" not in named
            )
        if "sha" in named:
            return Response(
                content=sha.encode(),
                headers={
                    "Content-Type": _representation_content_type(request),
                    "ETag": f'"{sha}"',
                },
            )
    ab = _api_base(request)
    tree_sha = _repo_tree_sha(repo)
    return {
        "sha": sha,
        "node_id": synth.node_id("Commit", sha[:12]),
        "commit": {
            "tree": {"sha": tree_sha, "url": f"{ab}/repos/{owner}/{repo}/git/trees/{tree_sha}"},
            "message": f"Snapshot of {repo}",
            "url": f"{ab}/repos/{owner}/{repo}/git/commits/{sha}",
        },
        "url": f"{ab}/repos/{owner}/{repo}/commits/{sha}",
        "html_url": f"https://github.com/{owner}/{repo}/commit/{sha}",
    }


router.add_api_route(
    "/repos/{owner}/{repo}/commits/{sha:path}",
    get_commit,
    methods=["GET"],
    route_class_override=_GreedyPathRoute,
)


#: The names a README is looked up by, the first the corpus holds winning. Measured 2026-10-07:
#: curl/curl holds `README` and `README.md` and is served `README.md`, octocat/Hello-World's
#: `README` is served at `readme` and at `readme/`, and torvalds/linux's `fs/cramfs/README` at
#: `readme/fs/cramfs`.
_README_NAMES = ("README.md", "readme.md", "README")


def _readme_row(conn, repo: str, directory: str, ids, ref: str | None):
    """The first of :data:`_README_NAMES` the corpus holds in ``directory`` for this caller."""
    for name in _README_NAMES:
        row = store.get_repo_file(conn, repo, f"{directory}{name}", ids, ref=ref)
        if row is not None:
            return row
    return None


@router.get("/repos/{owner}/{repo}/readme/{dir:path}")
async def get_readme_for_a_directory(
    owner: str, repo: str, dir: str, request: Request, ref: str | None = Query(None)
):
    """The README of a directory, which real serves at its own route beside the root one.

    Measured 2026-09-22: `readme/Doc` on python/cpython is that directory's README at 200, a
    directory holding none is a 404 whose `documentation_url` names the directory anchor rather
    than the root one, and `readme/` — the empty directory — is the repository's own README, which
    is why a trailing slash answers 200 here where it is a refusal on the routes around it.

    The empty directory is a directory like any other, so it is looked up here rather than handed
    to :func:`get_readme`, whose 404 names the root anchor: measured 2026-09-28, `readme/` on a
    repository holding no README (octocat/test-repo1) is the same directory-anchor 404.

    Slashes, measured 2026-09-28 on github/gitignore and python/cpython: a path ending in up to two
    still names the directory, and one ending in three does not. `readme//` and `readme/Doc//` are
    still the README, `readme///` and `readme/Doc///` are the directory 404, and a doubled slash
    before the directory (`readme//Doc`) is `Doc`'s README. The slash 404 comes after the
    credential and after `?ref=` (`readme///?ref=nope` is the ref's own 404).

    WHICH file it serves is where this and real part: real answers whatever the directory's README
    is, `Doc/README.rst` on python/cpython among them, and this looks for :data:`_README_NAMES`, as
    the root route does. A corpus stating `docs/README.rst` gets a 404 here and a 200 on real.
    """
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    _require_ref(conn, owner, repo, ref, ids, allow_bare_tags=False)
    sent = f"/{dir}"
    if len(sent) - len(sent.rstrip("/")) > 2:
        raise HTTPException(status_code=404, detail="Not Found")
    inside = dir.strip("/")
    row = _readme_row(conn, repo, f"{inside}/" if inside else "", ids, ref)
    if row is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return _raw_response(request, row["content"]) or _file_obj(
        owner, repo, row, _api_base(request), ref or _default_branch(conn, repo)
    )


@router.get("/repos/{owner}/{repo}/readme")
async def get_readme(owner: str, repo: str, request: Request, ref: str | None = Query(None)):
    """The repository's README (:func:`_readme_row`), and where the corpus holds none the 404 real
    gives octocat/test-repo1 in either media type (measured 2026-10-07).

    `ref` selects a snapshot, as on `/contents` — real GitHub takes it here too, and both serve
    the same underlying object (see :func:`_file_obj`), so a README the corpus snapshots would
    otherwise be reachable at an older revision through one route and not the other."""
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    _require_ref(conn, owner, repo, ref, ids, allow_bare_tags=False)
    ab = _api_base(request)
    row = _readme_row(conn, repo, "", ids, ref)
    if row is not None:
        return _raw_response(request, row["content"]) or _file_obj(
            owner, repo, row, ab, ref or _default_branch(conn, repo)
        )
    raise HTTPException(status_code=404, detail="Not Found")


@router.get("/repos/{owner}/{repo}/collaborators")
async def list_collaborators(
    owner: str,
    repo: str,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    emails = store.container_member_emails(conn, "github", repo)
    if emails is None:
        emails = store.all_user_emails(conn)
    emails = sorted(emails)
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab = _api_base(request)
    body = [
        {
            **_gh_user(e, ab),
            "role_name": "read",
            "permissions": {
                "admin": False,
                "maintain": False,
                "push": False,
                "triage": False,
                "pull": True,
            },
        }
        for e in emails[start : start + per_page]
    ]
    return _paged(request, len(emails), {}, body, page, per_page)


@router.get("/orgs/{org}/teams")
async def list_teams(
    org: str, request: Request, page: PageParam = None, per_page: PageParam = None
):
    conn = auth.conn(request)
    _require(request)
    rows = conn.execute(
        "SELECT id, display_name FROM principals WHERE type = 'group' ORDER BY id"
    ).fetchall()
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    ab = _api_base(request)
    body = [
        {
            "id": synth.github_user_id(r["id"]),
            "node_id": synth.node_id("Team", synth.github_user_id(r["id"])),
            "name": r["display_name"],
            "slug": r["id"],
            "description": f"{r['display_name']} team",
            "privacy": "closed",
            "permission": "pull",
            "parent": None,
            "url": f"{ab}/orgs/{org}/teams/{r['id']}",
            "html_url": f"https://github.com/orgs/{org}/teams/{r['id']}",
        }
        for r in rows[start : start + per_page]
    ]
    return _paged(request, len(rows), {}, body, page, per_page)


@router.get("/repos/{owner}/{repo}/teams")
async def list_repo_teams(
    owner: str,
    repo: str,
    request: Request,
    page: PageParam = None,
    per_page: PageParam = None,
):
    conn = auth.conn(request)
    caller = _require(request)
    ids = auth.visible_ids(request, caller)
    _require_repo(conn, repo, ids)
    c = store.get_container(conn, "github", repo)
    teams = []
    if c["group_id"]:
        teams.append(
            {
                "id": synth.github_user_id(c["group_id"]),
                "name": c["group_id"],
                "slug": c["group_id"],
                "permission": "pull",
            }
        )
    page, per_page = _clamp(page, per_page)
    start = (page - 1) * per_page
    return _paged(request, len(teams), {}, teams[start : start + per_page], page, per_page)


# --- repo file tree / contents / blobs ------------------------------------------


# The refs a pull advertises when the corpus states neither. `_pr_obj` serves these and
# `_branch_names` lists them: a corpus that names no branches must still not contradict itself.
# The branch is `store`'s, because the importer checks an open pull's base against the same
# fallback and a second copy of it here is a second answer.
_DEFAULT_BRANCH = store.GITHUB_DEFAULT_BRANCH
_UNSTATED_HEAD_REF = "feature"


def _written_bare(request: Request, name: str) -> bool:
    """Whether the last `name` in the query string has no `=`. Starlette reads `?name` and `?name=`
    alike as the empty string, and :func:`get_tree` answers them differently. Keys are matched
    percent-decoded, as Starlette and api.github.com both read them: on psf/requests (2026-10-05)
    `?%72ecursive` answers the flat tree and `?%72ecursive=0` the recursive one."""
    last = None
    for pair in request.scope.get("query_string", b"").decode("latin-1").split("&"):
        key, eq, _ = pair.partition("=")
        if unquote_plus(key) == name:
            last = eq
    return last == ""


def _truthy(v: str) -> bool:
    """How :func:`list_branches` reads `?protected=`. Measured on fastapi/fastapi (25 branches, one
    protected), 2026-10-05, unauthenticated with API version 2022-11-28 and a fresh nonce per
    request: `0`, `f`, `F`, `false`, `FALSE`, `off`, `OFF` select the 24 unprotected branches.
    `False`, `fAlSe`, `Off`, `oFF`, `0 `, ` false`, `f `, `false ` and ` off ` select the protected
    one: do not fold case or strip. An empty or omitted value answers all 25, so the route leaves it
    unfiltered.
    """
    return v not in ("0", "f", "F", "false", "FALSE", "off", "OFF")


def _blob_sha(content: str) -> str:
    return hashlib.sha1(content.encode()).hexdigest()


def _repo_tree_sha(repo: str) -> str:
    return hashlib.sha1(f"tree:{repo}".encode()).hexdigest()


def _repo_commit_sha(repo: str) -> str:
    return hashlib.sha1(f"commit:{repo}".encode()).hexdigest()


def _default_branch(conn, repo: str) -> str:
    """The branch a repo object reports and every unstated ref falls back to — the corpus's
    `default_branch` if a `subtype: "repo"` record stated one, else `main`."""
    meta = store.github_repo_meta(conn, repo)
    return (meta["default_branch"] if meta else None) or _DEFAULT_BRANCH


def _repo_tags(conn, repo: str) -> list[str]:
    """The tags a `subtype: "repo"` record stated, in the order it stated them. `[]` for a repo
    that stated none, which is also what a repo record's absence means: nothing in a corpus but
    that record can imply a tag."""
    meta = store.github_repo_meta(conn, repo)
    return json.loads(meta["tags"]) if meta and meta["tags"] else []


def _branch_rows(conn, owner: str, repo: str, ids, pulls=None) -> list[dict]:
    """The repo's branches, each with its `protected` flag, ascending by name.

    **Stated wins.** A `subtype: "repo"` record naming `branches` is the repo answering for itself,
    and the pulls are not consulted — so an open pull heading a branch the record omits does not
    add it back, exactly as real behaves for a pull whose branch was deleted under it. The default
    branch is listed either way; a repo record that omits it from `branches` has still named it.

    **Inferred otherwise**, from the pulls, measured on api.github.com (2026-09-03):

    - An OPEN pull's same-repo head ref is a branch — 27 of 27 across seven repos. Omitting it told
      a client that reads a pull and then resolves its head here that the branch was deleted or
      lives in a fork, contradicting `head.repo.full_name` in the same pull.
    - A MERGED pull's head ref is not — 0 of 54 across ten repos, GitHub's "automatically delete
      head branches" at work. This is the one place the listing must not hold what a pull says.
    - A CLOSED-but-unmerged pull's head ref is left out with it, and that one is a coin toss rather
      than a rule: 6 of 28 such heads still exist. Neither answer is right often enough to be
      right, which is what a repo record exists to settle — a corpus that knows says so, and this
      inference stops guessing for it.
    - A FORK's head ref is not either: it is a branch of the fork. `head_repo` is how a corpus says
      so — a `head_repo` naming THIS repo is not a fork — and without it every pull looked
      same-repo.
    - A `base.ref` is a branch, always, whether or not it is the default branch (pydantic/pydantic
      lists its non-default base `pure-annotation-schema-cache`). A base outlives the pull on it.

    A pull the corpus states no refs for still advertises the fallbacks used here, so they are
    listed for the same reason a stated ref is: the listing has to hold what the pulls say.

    `protected` is false throughout an inferred listing — a pull cannot imply protection — which is
    why `?protected=` only really selects for a repo that states its branches.

    Scoped to `ids` when inferred: pulls are ACL-filtered, so the branches drawn from them are too.
    Deliberate, and the same answer `/user/repos` already gives — a caller who cannot see the pull
    is not told its branch exists — rather than a side effect of where the material happens to
    live. A STATED listing is the same for every caller, because the record it comes from carries
    no ACL of its own (see `store.github_repo_meta`).
    """
    meta = store.github_repo_meta(conn, repo)
    default = (meta["default_branch"] if meta else None) or _DEFAULT_BRANCH
    if meta is not None and meta["branches"] is not None:  # stated: the pulls are not read at all
        protection = {b["name"]: bool(b.get("protected")) for b in json.loads(meta["branches"])}
        protection.setdefault(default, False)
        return [{"name": n, "protected": protection[n]} for n in sorted(protection)]
    names = {default}
    here = f"{owner}/{repo}"
    for row in store.github_pull_refs(conn, repo, ids) if pulls is None else pulls:
        names.add(row["base_ref"] or default)
        # `head_repo` is compared, not merely tested for presence: a corpus may write this repo's
        # own `owner/name` there, and reading that as a fork dropped a head the pull advertises —
        # `_pr_obj` resolves the same field the same way, so the two cannot disagree.
        if row["state"] == "open" and not row["merged_at"] and (row["head_repo"] or here) == here:
            names.add(row["head_ref"] or _UNSTATED_HEAD_REF)
    return [{"name": n, "protected": False} for n in sorted(names)]


def _branch_names(conn, owner: str, repo: str, ids) -> list[str]:
    return [b["name"] for b in _branch_rows(conn, owner, repo, ids)]


def _commit_shas(repo: str, pulls) -> set[str]:
    """Every sha this server hands the caller AS A COMMIT of `repo`.

    The repo's one snapshot commit, plus the head and base shas each visible pull reports — those
    are advertised in the pull object, in `/pulls/{n}/commits` and in the `commits_url` a client
    follows, so a `/commits/{sha}` that rejected them would 422 a link this same server printed.

    Takes the pull rows rather than reading them, so :func:`_resolve_commit_ish` can derive both
    halves of its answer from one scan.
    """
    shas = {_repo_commit_sha(repo)}
    for row in pulls:
        head = hashlib.sha1(_seed(row).encode()).hexdigest()
        shas.update((head, head[::-1]))  # the pull's head and its base, as `_pr_obj` derives them
    return shas


_HEX_SHA_PREFIX = re.compile(r"[0-9a-fA-F]{5,40}")


def _resolve_commit_ish(
    conn, owner: str, repo: str, ref: str, ids, *, allow_bare_tags: bool = False
) -> tuple[str | None, bool]:
    """Resolve a commit-ish ``ref`` to a 40-hex commit sha, returning ``(sha, is_bare_tag)``.

    What resolves (measured against api.github.com on ``psf/requests`` on 2026-11-28):

    - Exact branch name, ``refs/heads/{branch}`` or ``heads/{branch}`` (case-sensitive).
    - Exact tag name or ``refs/tags/{tag}``; ``tags/{tag}`` resolves on ``contents`` and
      ``statuses`` (``allow_bare_tags=True``) and sets ``is_bare_tag=True`` otherwise, so
      ``commits`` returns 422 and ``git/trees`` returns its invalid-object 422. ``readme`` and
      ``readme/{dir}`` refuse it with their ``No commit found for the ref`` 404 (measured
      2026-12-06, ``?ref=tags/v2.32.3``).
    - Any 5..40 hex prefix (any case) matching a unique commit sha of this repo, resolved to its
      40-hex lower-case sha; 4-hex prefixes are refused.

    A tag counts wherever a branch does: `GithubFileSystem.refs` offers a client the tags beside
    the branches, and `fs.ls("", sha=…)` reads at whichever of them it is given.

    One read of the repo's pulls, shared by every half, so the branch names and commit shas
    come from the same rows.
    """
    pulls = store.github_pull_refs(conn, repo, ids)
    branches = {b["name"] for b in _branch_rows(conn, owner, repo, ids, pulls=pulls)}
    tags = set(_repo_tags(conn, repo))
    if ref in branches or ref in tags:
        return _repo_commit_sha(repo), False
    if ref.startswith("refs/heads/") and ref[11:] in branches:
        return _repo_commit_sha(repo), False
    if ref.startswith("heads/") and ref[6:] in branches:
        return _repo_commit_sha(repo), False
    if ref.startswith("refs/tags/") and ref[10:] in tags:
        return _repo_commit_sha(repo), False
    if ref.startswith("tags/") and ref[5:] in tags:
        return (_repo_commit_sha(repo), False) if allow_bare_tags else (None, True)
    if _HEX_SHA_PREFIX.fullmatch(ref):
        low = ref.lower()
        matches = [s for s in _commit_shas(repo, pulls) if s.startswith(low)]
        if len(matches) == 1:
            return matches[0], False
    return None, False


def _ref_as_sent(ref: str) -> str:
    """The ref the caller sent, with only a LEADING slash dropped.

    A TRAILING one is part of the name real reads, and each route refuses the name it then fails to
    find: measured 2026-09-22, `git/trees/main/` and `git/ref/heads/main/` are 404 `Not Found`,
    `statuses/main/` a 404, `branches/main/` a 404 `Branch not found`, and `commits/main/` a 422
    whose message echoes the slash.

    The leading slash is dropped because a ref arriving as `//main` — a client joining a base and a
    ref that both carry one — otherwise reaches the lookup with a name no corpus holds.
    """
    return ref.lstrip("/")


def _no_commit_for_sha(sha: str) -> HTTPException:
    """Real's answer for a `/commits/{ref}` naming nothing — a 422, not the 404 every other ref
    route gives, and with the ref echoed in the message (measured on psf/requests for both a
    made-up name and a 40-hex sha naming no commit)."""
    exc = HTTPException(status_code=422, detail="Unprocessable Entity")
    exc.github_body = {
        "message": f"No commit found for SHA: {sha}",
        "documentation_url": "https://docs.github.com/rest/commits/commits#get-a-commit",
        "status": "422",
    }
    return exc


def _dir_sha(repo: str, dirpath: str) -> str:
    return hashlib.sha1(f"tree:{repo}:{dirpath}".encode()).hexdigest()


def _dirname(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _tree_from_paths(owner: str, repo: str, files, api_base: str = "") -> list[dict]:
    """Flat repo file rows -> full recursive git-tree entries: a blob per file plus an
    inferred `tree` (directory) entry for every distinct path prefix. Deterministic and
    sorted by path; callers needing only the top level filter out any path containing '/'."""
    entries: dict[str, dict] = {}
    dirs: set[str] = set()
    for row in files:
        path, content = row["path"], row["content"]
        sha = _blob_sha(content)
        entries[path] = {
            "path": path,
            "mode": "100644",
            "type": "blob",
            "sha": sha,
            "size": len(content.encode()),
            "url": f"{api_base}/repos/{owner}/{repo}/git/blobs/{sha}",
        }
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:i]))
    for d in dirs:
        dsha = _dir_sha(repo, d)
        entries[d] = {
            "path": d,
            "mode": "040000",
            "type": "tree",
            "sha": dsha,
            "url": f"{api_base}/repos/{owner}/{repo}/git/trees/{dsha}",
        }
    return [entries[p] for p in sorted(entries)]


def _file_obj(owner: str, repo: str, row, api_base: str = "", ref: str | None = None) -> dict:
    """The Contents API's file-object shape (base64 body), used by both /contents/{path}
    and /readme — real GitHub serves both from the same underlying object.

    Its `url`, `html_url` and `download_url`, and the `_links` that repeat them, name `ref` with its
    `/` unencoded, and for a read that sent no ref, or an empty one, the callers pass the
    repository's default branch, as real does. Measured on api.github.com on psf/requests: on
    2026-12-03 `contents/.coveragerc` and `contents` with `?ref=bug/5671`, `?ref=v2.32.3` and no
    ref, and on 2026-12-04 `readme` with the same three, `contents/docs` with `?ref=bug/5671` and no
    ref, `contents/.coveragerc?ref=`, whose links name `main`, and `?ref=bug%2F5671` on
    `contents/.coveragerc`, `contents` and `readme`, whose links name `bug/5671`; and on
    python/cpython `readme/Doc`. It is the SELECTED ref rather than the row's own, so a ref that
    named no snapshot (and fell back to HEAD) does not invent a revision the corpus never stated.
    """
    content = row["content"]
    path = row["path"]
    name = path.rsplit("/", 1)[-1]
    sha = _blob_sha(content)
    rev = quote(ref or _DEFAULT_BRANCH, safe="/")
    url = f"{api_base}/repos/{owner}/{repo}/contents/{path}?ref={rev}"
    git_url = f"{api_base}/repos/{owner}/{repo}/git/blobs/{sha}"
    html_url = f"https://github.com/{owner}/{repo}/blob/{rev}/{path}"
    download_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{rev}/{path}"
    return {
        "type": "file",
        "name": name,
        "path": path,
        "encoding": "base64",
        "content": base64.b64encode(content.encode()).decode(),
        "size": len(content.encode()),
        "sha": sha,
        "node_id": synth.node_id("Blob", sha[:12]),
        "url": url,
        "git_url": git_url,
        "html_url": html_url,
        "download_url": download_url,
        "_links": {"self": url, "git": git_url, "html": html_url},
    }


def _contents_child(
    owner: str, repo: str, entry: dict, api_base: str = "", ref: str | None = None
) -> dict:
    """One element of a directory listing (real Contents API array shape).

    Its links name `ref` as :func:`_file_obj` describes, a subdirectory's as well as a file's, and
    the measurements are there.
    """
    is_file = entry["type"] == "blob"
    name = entry["path"].rsplit("/", 1)[-1]
    rev = quote(ref or _DEFAULT_BRANCH, safe="/")
    self_url = f"{api_base}/repos/{owner}/{repo}/contents/{entry['path']}?ref={rev}"
    git_url = (
        f"{api_base}/repos/{owner}/{repo}/git/blobs/{entry['sha']}"
        if is_file
        else f"{api_base}/repos/{owner}/{repo}/git/trees/{entry['sha']}"
    )
    html_url = (
        f"https://github.com/{owner}/{repo}/{'blob' if is_file else 'tree'}/{rev}/{entry['path']}"
    )
    return {
        "name": name,
        "path": entry["path"],
        "sha": entry["sha"],
        "size": entry.get("size", 0),
        "url": self_url,
        "html_url": html_url,
        "git_url": git_url,
        "download_url": (
            f"https://raw.githubusercontent.com/{owner}/{repo}/{rev}/{entry['path']}"
            if is_file
            else None
        ),
        "type": "file" if is_file else "dir",
        "_links": {"self": self_url, "git": git_url, "html": html_url},
    }


# --- object builders ------------------------------------------------------------


def _gh_user(email: str, api_base: str = "") -> dict:
    """A full Simple User object (login/id/node_id/avatar/urls/type/site_admin)."""
    login = synth.github_login(email)
    uid = synth.github_user_id(email)
    return {
        "login": login,
        "id": uid,
        "node_id": synth.node_id("User", uid),
        "avatar_url": synth.github_avatar(uid),
        "gravatar_id": "",
        "url": f"{api_base}/users/{login}",
        "html_url": f"https://github.com/{login}",
        "type": "User",
        "site_admin": False,
    }


def _reactions(val, api_url: str = "") -> dict:
    """Normalize a stored reactions blob into the real GitHub rollup shape (all 8 keys)."""
    roll = {
        "+1": 0,
        "-1": 0,
        "laugh": 0,
        "hooray": 0,
        "confused": 0,
        "heart": 0,
        "rocket": 0,
        "eyes": 0,
    }
    if isinstance(val, dict):
        for k, v in val.items():
            if k in roll and isinstance(v, int):
                roll[k] = v
    total = sum(roll.values())
    return {"url": f"{api_url}/reactions", "total_count": total, **roll}


def _repo_obj(
    conn, owner: str, name: str, api_base: str = "", *, private: bool | None = None
) -> dict:
    """A repository, carrying a URL template for each sub-resource Backlot serves.

    ``private`` is the ACL fact the object reports (no org-wide grant on any of the repository's
    documents), passed in by a listing that has already read it to filter on (see
    :func:`_repo_page`); every other caller leaves it to be read here.

    The templates are how an SDK completes a repository lazily — PyGithub expands them for the
    example this repo ships — so without them the client assembles the URLs from parts, which is the
    work hypermedia exists to remove. All of them derive from owner/repo; none needs stored data.

    THE RULE IS "a template iff the resource". Real serves 42 of these and Backlot has routes for a
    third, so the rest are absent rather than inviting a caller into a 404: a key set that lies about
    what can be fetched is a worse deal than a short one, and short is something the caller can
    detect and work around. Adding a route later means adding its template here. (`git_refs_url` is
    absent for a subtler version of the same reason — Backlot serves `/git/ref/{ref}`, singular,
    not real's plural `/git/refs{/sha}`.)

    The git-protocol URLs are the exception: they name github.com rather than Backlot, so they
    promise it nothing and cost nothing to state.
    """
    if private is None:
        private = not store.container_has_public(conn, "github", name)
    rid = synth.github_user_id(name)
    created, updated, pushed = _repo_timestamps(name)
    repo_url = f"{api_base}/repos/{owner}/{name}"
    return {
        "id": rid,
        "node_id": synth.node_id("Repository", rid),
        "name": name,
        "full_name": f"{owner}/{name}",
        "private": private,
        "visibility": "private" if private else "public",
        "owner": {**_gh_user(f"{owner}@org", api_base), "login": owner, "type": "Organization"},
        "html_url": f"https://github.com/{owner}/{name}",
        "url": repo_url,
        "description": f"{name} service repository.",
        "fork": False,
        "archived": False,
        "disabled": False,
        "created_at": synth.rfc3339(created),
        "updated_at": synth.rfc3339(updated),
        "pushed_at": synth.rfc3339(pushed),
        "default_branch": _default_branch(conn, name),
        "issues_url": f"{repo_url}/issues{{/number}}",
        "pulls_url": f"{repo_url}/pulls{{/number}}",
        "issue_comment_url": f"{repo_url}/issues/comments{{/number}}",
        "contents_url": f"{repo_url}/contents/{{+path}}",
        "blobs_url": f"{repo_url}/git/blobs{{/sha}}",
        "trees_url": f"{repo_url}/git/trees{{/sha}}",
        "branches_url": f"{repo_url}/branches{{/branch}}",
        "tags_url": f"{repo_url}/tags",
        "commits_url": f"{repo_url}/commits{{/sha}}",
        "statuses_url": f"{repo_url}/statuses/{{sha}}",
        "collaborators_url": f"{repo_url}/collaborators{{/collaborator}}",
        "teams_url": f"{repo_url}/teams",
        "clone_url": f"https://github.com/{owner}/{name}.git",
        "ssh_url": f"git@github.com:{owner}/{name}.git",
        "git_url": f"git://github.com/{owner}/{name}.git",
        "svn_url": f"https://github.com/{owner}/{name}",
    }


def _fork_repo_obj(conn, full_name: str, base_repo: dict, author: dict, api_base: str = "") -> dict:
    """The fork a pull's head lives in, as `head.repo` names it.

    A corpus states a fork only as the `head_repo` of a pull, so this carries the members that
    name no route of Backlot's and nothing a route would have to answer for. Its owner is the
    account the fork's login names, the pull's author or another of the corpus's users, so a login
    keeps one `id` across the pulls from its fork; a login no user has is a `User` with that login.
    Measured on api.github.com, 2026-12-15, over the open and closed pulls of four public
    repositories (690 pulls): `base.user` was always the repository's owner and `base.repo` the
    repository's object, a same-repo head named the same, and on 421 pulls from a live fork
    `head.user` was the fork's owner and `head.repo` that fork's repository object.
    """
    fork_owner, name = full_name.split("/", 1)
    if fork_owner == author["login"]:
        owner_obj = author
    else:
        email = next(
            (e for e in store.all_user_emails(conn) if synth.github_login(e) == fork_owner),
            f"{fork_owner}@fork",
        )
        owner_obj = _gh_user(email, api_base)
    rid = synth.github_user_id(full_name)
    return {
        "id": rid,
        "node_id": synth.node_id("Repository", rid),
        "name": name,
        "full_name": full_name,
        "private": base_repo["private"],
        "owner": owner_obj,
        "html_url": f"https://github.com/{full_name}",
        "fork": True,
        "clone_url": f"https://github.com/{full_name}.git",
        "ssh_url": f"git@github.com:{full_name}.git",
        "git_url": f"git://github.com/{full_name}.git",
        "svn_url": f"https://github.com/{full_name}",
    }


def _resolve(conn, repo: str, number: int, ids):
    """One issue/PR by its served number, ACL-scoped — a PRIMARY KEY lookup (see
    store.github_by_number).

    A `kind='file'` row carries a number too (the table holds two resources and only one key can be
    primary — see the schema), so this guard is load-bearing: a file has no title/body/state in the
    issue sense and is addressed by (repo, path)."""
    row = store.github_by_number(conn, repo, number, visible_ids=ids)
    return row if row is not None and row["kind"] != "file" else None


def _milestone_number(row) -> int:
    """One positive number per repository and title, shared by issues and pulls."""
    return synth.github_number(f"{row['repo']}:ms:{row['milestone']}")


def _milestone(row, owner, repo, api_base):
    title = row["milestone"]
    if not title:
        return None
    num = _milestone_number(row)
    return {
        "number": num,
        "title": title,
        "state": "open",
        "url": f"{api_base}/repos/{owner}/{repo}/milestones/{num}",
        "html_url": f"https://github.com/{owner}/{repo}/milestone/{num}",
    }


#: A label's members in a pull body, where real serves `description` ahead of `color` and `default`
#: (all 102 labels on the pull listings of psf/requests and pallets/flask, read 2026-12-19). An
#: issue body, a pull served as an issue among them, keeps `_label`'s order (98 labels, same day).
_PULL_LABEL_ORDER = (
    "id",
    "node_id",
    "name",
    "description",
    "color",
    "default",
    "archived_at",
    "archived_by",
)


def _label(row, name: str) -> dict:
    """A label as real serves it on an issue: one `id` for a name throughout a repository, and
    `id`, `node_id`, `url`, `name`, `color`, `default`, `description`, `archived_at` and
    `archived_by`, measured against api.github.com on 2026-12-15 on 181 labels of psf/requests,
    pallets/flask and microsoft/vscode. A name in any case names one label:
    `GET /repos/psf/requests/labels/{name}` with `Bug`, `bug` or `BUG` answered the label `Bug`, id
    117744, on 2026-12-19. The `id` is a hash of the repository and the name in lower case into the
    nine billion values a comment's id is drawn from, not an allocated id, so two of n names of one
    repository meet on one with odds of about n²/1.8e10. `url` is left out: it names
    `GET /repos/{owner}/{repo}/labels/{name}`, which Backlot does not serve."""
    label_id = synth.github_comment_id(f"{row['repo']}:label:{name.lower()}")
    return {
        "id": label_id,
        "node_id": synth.node_id("Label", label_id),
        "name": name,
        "color": "ededed",
        "default": False,
        "description": None,
        "archived_at": None,
        "archived_by": None,
    }


def _issue_number(row) -> int:
    """The number this document answers to — its own stored `number`, assigned at import (see
    backlot.importer.byo's `resolve_github_numbers`).

    Deriving it here would disagree with that assignment whenever a row's plain hash was already
    claimed by a record that stated it outright: this row would advertise a number that fetches
    somebody else, and be reachable at nothing. Asserted rather than re-derived, because every
    github row carries a number by the time it is served."""
    assert row["number"] is not None, "github: a row reached the serializer with no number"
    return row["number"]


# Which versions still carry a field a later one removed. Stated as "who HAS it" rather than "who
# dropped it" so that adding a third version has to answer the question instead of inheriting an
# answer from whichever side the condition happened to be written on.
_HAS_SINGULAR_ASSIGNEE = frozenset({"2022-11-28"})  # 2026-03-10: superseded by `assignees`
_HAS_MERGE_COMMIT_SHA = frozenset({"2022-11-28"})  # 2026-03-10: removed from every pull body
_HAS_RATE_ALIAS = frozenset({"2022-11-28"})  # 2026-03-10: `rate` removed from `/rate_limit`
#: authenticated or unparseable? -> the order `/rate_limit` lists `resources` in: real runs `core`,
#: `search`, …, `code_search` for a token and `code_search`, `core`, …, `search` with no
#: `Authorization`, so the two answers differ in order as well as in membership (measured against
#: api.github.com 2026-09-21); an `Authorization` real cannot parse gets the token's fifteen in the
#: token's order (`Basic eDp5`, `Basic Zm9vOmJhcg==`, `Digest x`, `Foo bar`, `nope`,
#: `Basic<TAB>eDp5` and `Basic<TAB>!!!!`, 2026-10-28).
_RESOURCE_ORDER = {
    True: ("core", "search", "code_search"),
    False: ("code_search", "core", "search"),
}


def _shared_obj(conn, owner: str, repo: str, row, api_base: str, version: str) -> dict:
    """The fields real GitHub's issue body and its pull body BOTH carry.

    Split out because a pull is not an issue with extra keys — real serves each its own field set,
    and building the pull as ``_issue_obj`` plus additions leaked ten issue-only fields onto it,
    ``pull_request`` included. That marker exists to tell a caller an ISSUE is really a pull, so a
    pull carrying one points at itself and tells a client the opposite of the truth.

    ``comments_url`` is shared and shared in VALUE too: a pull's conversation comments are the
    issue's, and real points both objects at the same collection.
    """
    closed = _closed_ts(row)
    number = _issue_number(row)
    iid = synth.jira_numeric_id(_seed(row))  # a stable large numeric db id (≠ number)
    is_pr = row["kind"] == "pull_request"
    state = row["state"]
    assignees = [_gh_user(a, api_base) for a in store.jcol(row, "assignees")]
    issue_url = f"{api_base}/repos/{owner}/{repo}/issues/{number}"
    obj = {
        "id": iid,
        "node_id": synth.node_id("Issue", iid),
        "number": number,
        "title": row["title"],
        "body": row["content"],
        "state": state,
        "locked": False,
        "active_lock_reason": None,
        "user": _gh_user(row["author_email"], api_base),
        "labels": [_label(row, lbl) for lbl in store.jcol(row, "labels")],
        "assignees": assignees,
        "milestone": _milestone(row, owner, repo, api_base),
        "comments": len(store.github_comments(conn, row["repo"], row["number"], anchored=False)),
        "author_association": "MEMBER",
        "created_at": synth.rfc3339(_created_ts(row)),
        "updated_at": synth.rfc3339(_updated_ts(row)),
        "closed_at": synth.rfc3339(closed) if closed is not None else None,
        "comments_url": f"{issue_url}/comments",
        "html_url": f"https://github.com/{owner}/{repo}/{'pull' if is_pr else 'issues'}/{number}",
    }
    if version in _HAS_SINGULAR_ASSIGNEE:
        # Both objects carried it and both lost it in the same version, so the gate is here rather
        # than repeated in each builder.
        obj["assignee"] = assignees[0] if assignees else None
    return obj


def _issue_obj(
    conn,
    owner: str,
    repo: str,
    row,
    api_base: str = "",
    version: str = DEFAULT_API_VERSION,
) -> dict:
    """An issue. A pull seen through ``/issues`` is one of these too — plus the marker saying so.

    Measured against api.github.com on 2026-12-15 over the open and closed issue listings of
    psf/requests, pallets/flask and octocat/Hello-World: an issue has 35 members under 2022-11-28
    and a pull 33. A pull's `state_reason` is null, merged or not, since a reason belongs to an
    issue, and it carries `draft`. `type`, `issue_field_values` and `performed_via_github_app` were
    null, empty and null on every row; an issue's two summaries were all zeros and its
    `pinned_comment` null. `status` was null on 125 of 230 issues and an object on the rest, which
    no corpus states, so it is served null. A closed issue stays `completed`: the corpus states no
    reason, and no closed issue measured had a null one."""
    obj = _shared_obj(conn, owner, repo, row, api_base, version)
    self_url = f"{api_base}/repos/{owner}/{repo}/issues/{obj['number']}"
    is_pr = row["kind"] == "pull_request"
    obj.update(
        {
            "url": self_url,
            "state_reason": ("completed" if obj["state"] == "closed" and not is_pr else None),
            "reactions": _reactions(store.jcol(row, "reactions", {}), self_url),
            "closed_by": _gh_user(row["closed_by"], api_base) if row["closed_by"] else None,
            "repository_url": f"{api_base}/repos/{owner}/{repo}",
            "labels_url": f"{self_url}/labels{{/name}}",
            "events_url": f"{self_url}/events",
            "timeline_url": f"{self_url}/timeline",
            "type": None,
            "issue_field_values": [],
            "performed_via_github_app": None,
        }
    )
    if not is_pr:
        obj.update(
            {
                "sub_issues_summary": {"total": 0, "completed": 0, "percent_completed": 0},
                "issue_dependencies_summary": {
                    "blocked_by": 0,
                    "total_blocked_by": 0,
                    "blocking": 0,
                    "total_blocking": 0,
                },
                "pinned_comment": None,
                "status": None,
            }
        )
    else:  # a pull: `pull_request` is what connectors read to tell PRs apart in the stream
        number = obj["number"]
        obj["draft"] = False  # what _pr_obj answers for the same pull
        obj["pull_request"] = {
            "url": f"{api_base}/repos/{owner}/{repo}/pulls/{number}",
            "html_url": f"https://github.com/{owner}/{repo}/pull/{number}",
            "diff_url": f"https://github.com/{owner}/{repo}/pull/{number}.diff",
            "patch_url": f"https://github.com/{owner}/{repo}/pull/{number}.patch",
            "merged_at": row["merged_at"],
        }
    return obj


# Measured on api.github.com, 2026-12-15, under `2022-11-28` and `2026-03-10`: a row of
# `GET /repos/{o}/{r}/pulls` has none of these twelve, and `GET /repos/{o}/{r}/pulls/{n}` has all
# of them, in sixteen listing-and-pull comparisons over four repositories and both states.
_PULL_ONLY_MEMBERS = (
    "merged",
    "mergeable",
    "rebaseable",
    "mergeable_state",
    "merged_by",
    "comments",
    "review_comments",
    "maintainer_can_modify",
    "commits",
    "additions",
    "deletions",
    "changed_files",
)


def _pr_obj(
    conn,
    owner: str,
    repo: str,
    row,
    api_base: str = "",
    ids=None,
    files=None,
    version: str = DEFAULT_API_VERSION,
    listing: bool = False,
    base_repo: dict | None = None,
) -> dict:
    """A pull, in real GitHub's PULL shape — see ``_shared_obj`` for why that is not the issue's.

    ``listing`` builds a row of ``GET /repos/{o}/{r}/pulls`` instead: the same object without
    :data:`_PULL_ONLY_MEMBERS`, and without reading the changeset or the review comments that
    ``additions``, ``deletions``, ``changed_files`` and ``review_comments`` are counted from.

    The hypermedia half (``_links`` and the ``*_url`` siblings) is the point of the field set: it is
    how a caller reaches a pull's sub-resources without assembling URLs from parts, which is what
    hypermedia is for. Every href here names a route Backlot serves, so following one gets an
    answer rather than a 404 — ``review_comment`` excepted, which real serves as a template too.

    ``base_repo`` is this repository's :func:`_repo_obj`, which a listing builds once for its page
    rather than once for each row; a single pull leaves it to be built here.
    """
    obj = _shared_obj(conn, owner, repo, row, api_base, version)
    obj["labels"] = [{key: label[key] for key in _PULL_LABEL_ORDER} for label in obj["labels"]]
    sha = hashlib.sha1(_seed(row).encode()).hexdigest()
    number = obj["number"]
    repo_url = f"{api_base}/repos/{owner}/{repo}"
    self_url = f"{repo_url}/pulls/{number}"
    issue_url = f"{repo_url}/issues/{number}"
    commits_url = f"{self_url}/commits"
    review_comments_url = f"{self_url}/comments"
    # A template, as real serves it: one comment id is not knowable from the pull alone.
    review_comment_url = f"{repo_url}/pulls/comments{{/number}}"
    # Real anchors this on the HEAD sha rather than templating it — the pull knows its own head.
    statuses_url = f"{repo_url}/statuses/{sha}"
    reviewers = [_gh_user(e, api_base) for e in store.jcol(row, "requested_reviewers")]
    counts = {}
    if not listing:
        # one _RepoFiles for both the changeset and the review-comment resolution below, so a file
        # either of them touches is read once
        src = _RepoFiles(conn, repo, ids)
        if files is None:
            files = _pr_files(conn, owner, repo, row, api_base, ids, src)
        counts = {
            "commits": 1,
            # Summed over the synthesized changeset rather than guessed from the body length, so
            # these agree with what /pulls/{n}/files reports.
            "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files),
            "changed_files": len(files),
            # The anchored half of github_comments; `comments` is the conversation half. Real
            # GitHub reports the two separately, and one number covering both would contradict
            # whichever list the caller then fetched. Resolved the same way /pulls/{n}/comments
            # resolves it, so the count describes the list the caller actually gets.
            "review_comments": len(_resolved_review_comments(conn, row, src)),
        }
    # `head_repo` is a full `owner/name` precisely because a fork's owner is what differs; an
    # unstated one means the head is a branch of this repo, under this owner.
    head_repo = row["head_repo"] or f"{owner}/{repo}"
    head_owner = head_repo.split("/", 1)[0]
    base_branch = _default_branch(conn, repo)
    if base_repo is None:
        base_repo = _repo_obj(conn, owner, repo, api_base)
    if head_repo == base_repo["full_name"]:
        head_side_repo = base_repo
    else:
        head_side_repo = _fork_repo_obj(conn, head_repo, base_repo, obj["user"], api_base)
    obj.update(
        {
            # A PR's issue view and its pull view are two DISTINCT nodes on real GitHub, so this
            # overrides the Issue-typed id _shared_obj built. /issues keeps the Issue one on purpose.
            "node_id": synth.node_id("PullRequest", obj["id"]),
            "draft": False,
            "merged": bool(row["merged_at"]),
            "merged_at": row["merged_at"],
            "merged_by": _gh_user(row["merged_by"], api_base) if row["merged_by"] else None,
            "mergeable": None,
            "mergeable_state": "unknown",
            "rebaseable": None,
            "auto_merge": None,  # nothing in a corpus says a pull was queued to auto-merge
            "maintainer_can_modify": False,
            "requested_reviewers": reviewers,
            "requested_teams": [],
            # `head_repo` is the fork the head branch lives in, when the corpus states one. Real
            # spells the difference in both fields: an outside pull on pydantic/pydantic reports
            # `head.repo.full_name` `chenlichao/pydantic` and `head.label`
            # `chenlichao:fix/…` — the FORK's owner, not the base repo's. The base is always this
            # repo, so its label keeps this owner.
            "head": {
                "ref": row["head_ref"] or _UNSTATED_HEAD_REF,
                "sha": sha,
                "label": f"{head_owner}:{row['head_ref'] or _UNSTATED_HEAD_REF}",
                "user": head_side_repo["owner"],
                "repo": head_side_repo,
            },
            "base": {
                "ref": row["base_ref"] or base_branch,
                "sha": sha[::-1],
                "label": f"{owner}:{row['base_ref'] or base_branch}",
                "user": base_repo["owner"],
                "repo": base_repo,
            },
            "url": self_url,
            "diff_url": f"https://github.com/{owner}/{repo}/pull/{number}.diff",
            "patch_url": f"https://github.com/{owner}/{repo}/pull/{number}.patch",
            "issue_url": issue_url,
            "commits_url": commits_url,
            "review_comments_url": review_comments_url,
            "review_comment_url": review_comment_url,
            "statuses_url": statuses_url,
            # The same eight targets, in the envelope a client walks instead of reading the flat
            # fields. Real serves both; a caller following `_links` and a caller reading
            # `review_comments_url` must land on the same resource, so they are built from one set of
            # locals rather than assembled twice.
            "_links": {
                "self": {"href": self_url},
                "html": {"href": obj["html_url"]},
                "issue": {"href": issue_url},
                "comments": {"href": obj["comments_url"]},
                "review_comments": {"href": review_comments_url},
                "review_comment": {"href": review_comment_url},
                "commits": {"href": commits_url},
                "statuses": {"href": statuses_url},
            },
        }
    )
    if version in _HAS_MERGE_COMMIT_SHA:
        obj["merge_commit_sha"] = sha[:40] if row["merged_at"] else None
    if listing:
        for member in _PULL_ONLY_MEMBERS:
            obj.pop(member, None)
    else:
        obj.update(counts)
    return obj


# --- pull request changesets ----------------------------------------------------
#
# WHICH files a pull changed comes from its `changed_paths` when the corpus declared it. Nothing
# records the HUNKS, so those are always synthesized — deterministically, seeded on the pull's
# served key — but they invent no content: every line on either side is a line of that file's own
# snapshot. A `modified` file's "before" state is the snapshot with one real block either taken out
# or duplicated (see _patch_modified), so the hunk is a well-formed diff against real bytes in both
# directions. Without `changed_paths` the file list is chosen deterministically too, which is
# well-formed but unrelated to what the pull is about.
#
# What that buys, none of which was reachable before: a client's diff path, its handling of an
# omitted `patch`, and — for a corpus that declares more paths than one page holds — its paging over
# a changed-file list. A synthesized list caps at _MAX_CHANGED_FILES and will not fill a page.
#
# THE SNAPSHOT IS THE PULL'S HEAD. Every hunk here is expressed against that one convention, which
# is what makes the diff actually apply: `git apply --reverse` walks the snapshot back to the base
# (tests/test_github.py checks exactly that with real git). Two consequences:
#   - A repo with no `file` docs has an EMPTY changeset, and the pull object's counts follow it to
#     zero. There is no snapshot to diff, and naming a file the repo does not contain would
#     contradict its own tree.
#   - `status: "removed"` is NOT produced. A deleted file is absent from the head, but the snapshot
#     is the only state Backlot has, so a file it names as removed would still be in the tree — and
#     a diff mixing that with a `modified` hunk claims the snapshot is base and head at once, which
#     no client can apply. Deletions come from the `dedup` flavour below instead.

_MAX_CHANGED_FILES = 3  # only bounds a SYNTHESIZED changeset; `changed_paths` is taken in full
_MAX_BLOCK_LINES = 3  # how many lines one hunk adds or removes
_PATCH_CONTEXT = 3
# Real GitHub omits `patch` from the JSON file object for a binary file or a diff too large to
# inline. That is a limit on THAT representation only — the `.diff` media type still carries the
# hunks — so it is applied where the JSON is built (see _json_file_objects), never when the hunk is.
PATCH_MAX_BYTES = 1024 * 1024
_CHANGE_STATUSES = ("modified", "added")


class _RepoFiles:
    """One repo's files for the life of one request: the path listing, fetched lazily, plus a memo
    of the rows actually read.

    Both halves matter on a list endpoint. A ``/pulls`` page builds a changeset per row and those
    changesets overlap heavily — a synthesized one draws from the same pool, and a declared
    ``changed_paths`` repeats across pulls — so without the memo the same file's content is read once
    per pull. Lazy because a pull that declares its paths never needs the listing at all.
    """

    def __init__(self, conn, repo: str, ids):
        self._conn, self._repo, self._ids = conn, repo, ids
        self._paths: list[str] | None = None
        self._rows: dict[str, object] = {}

    @property
    def paths(self) -> list[str]:
        if self._paths is None:
            self._paths = store.list_repo_file_paths(self._conn, self._repo, self._ids)
        return self._paths

    def get(self, path: str):
        """The file row, or None when the caller cannot see it or the repo has no such file. The two
        are deliberately indistinguishable to callers: a path the corpus named but this caller may
        not read must behave exactly like one that was a typo, or the response reveals which."""
        if path not in self._rows:
            self._rows[path] = store.get_repo_file(self._conn, self._repo, path, self._ids)
        return self._rows[path]


def _pr_files(
    conn, owner: str, repo: str, row, api_base: str = "", ids=None, repo_files=None
) -> list[dict]:
    """The pull's changed files in the real API's shape. See the changeset note above.

    ``changed_paths`` on the pull wins when the corpus set it — in full and in its declared order,
    uncapped, because the corpus is stating a fact rather than asking for a plausible one. Otherwise
    up to :data:`_MAX_CHANGED_FILES` paths are chosen deterministically.

    Either way only the chosen files are read, never the whole repo — pass ``repo_files`` to share
    one :class:`_RepoFiles` across a page of pulls.
    """
    src = repo_files if repo_files is not None else _RepoFiles(conn, repo, ids)
    seed = _seed(row)
    declared = store.jcol(row, "changed_paths")
    if declared:
        # dict.fromkeys: declared order, minus repeats. A path named twice would put the same file
        # in the diff twice, which `git apply` refuses outright.
        chosen = list(dict.fromkeys(declared))
        # A corpus naming a path says the pull CHANGED a file the repo already has, so every
        # declared file is `modified` (bar the ones _changed_file has to downgrade for want of a
        # hunk). Varying it would have Backlot claim the pull CREATED a file, which is more than
        # the corpus said. A synthesized changeset still varies, so `added` stays exercisable.
        statuses = dict.fromkeys(chosen, "modified")
    else:
        paths = src.paths
        if not paths:
            return []
        n = 1 + synth.hnum(seed, salt="pr-nfiles") % min(_MAX_CHANGED_FILES, len(paths))
        start = synth.hnum(seed, salt="pr-offset") % len(paths)
        chosen = [paths[(start + i) % len(paths)] for i in range(n)]
        # Seeded on (pull, path) rather than the file's position, so a file's status does not shift
        # when an ACL-hidden sibling drops out of the list.
        statuses = {
            p: _CHANGE_STATUSES[synth.hnum(f"{seed}:{p}", salt="pr-status") % 2] for p in chosen
        }
    head_sha = hashlib.sha1(seed.encode()).hexdigest()
    out = []
    for path in chosen:
        f = src.get(path)
        if f is None:  # not visible to this caller, or no such file — see _RepoFiles.get
            continue
        out.append(_changed_file(seed, owner, repo, f, statuses[path], head_sha, api_base))
    return out


def _seed(row) -> str:
    """A stable seed for derived values tied to one issue or pull, such as a commit SHA or review
    ID. The row's repository and served number identify it."""
    return f"{row['repo']}#{row['number']}"


def _changed_file(
    seed: str, owner: str, repo: str, row, status: str, head_sha: str, api_base: str
) -> dict:
    content = row["content"] or ""
    path = row["path"]
    lines = content.splitlines(keepends=True)
    # A final line with its own newline missing can be hunk CONTEXT (git's own `\ No newline`
    # marker covers that) but never part of a chosen block: duplicating or inserting it mid-file
    # would put the marker somewhere git rejects.
    selectable = len(lines) if content.endswith("\n") else len(lines) - 1
    if status == "modified" and selectable < 1:
        status = "added"  # nothing to build a hunk out of; the whole file is the change
    if not lines:
        added, deleted, patch = 0, 0, None
    elif status == "added":
        added, deleted, patch = len(lines), 0, _patch_new_file(lines)
    else:
        added, deleted, patch = _patch_modified(f"{seed}:{path}", lines, selectable)
    sha = _blob_sha(content)
    obj = {
        "sha": sha,
        "filename": path,
        "status": status,
        "additions": added,
        "deletions": deleted,
        "changes": added + deleted,
        "blob_url": f"https://github.com/{owner}/{repo}/blob/{head_sha}/{path}",
        "raw_url": f"https://github.com/{owner}/{repo}/raw/{head_sha}/{path}",
        "contents_url": f"{api_base}/repos/{owner}/{repo}/contents/{path}?ref={head_sha}",
    }
    if patch is not None:
        obj["patch"] = patch
    return obj


def _patch_new_file(lines: list[str]) -> str:
    """The hunk for a file the pull ADDED: the old side is empty, so there is no "before" to
    reconstruct at all and every line is a real line of the snapshot."""
    return f"@@ -0,0 +1,{len(lines)} @@\n" + "".join("+" + ln for ln in _nl_terminated(lines))


def _patch_modified(seed: str, lines: list[str], selectable: int) -> tuple[int, int, str]:
    """A hunk for a file the pull MODIFIED, in one of two flavours. Returns
    ``(additions, deletions, patch)``.

    Both express the change against the snapshot as the HEAD, and neither writes a line the file
    does not already contain. A replacement would need "before" text that is nowhere in the corpus,
    and inventing a line is the fabrication this module exists to avoid:

    - ``insertion`` — the pull added a real block of the file; the base is the snapshot with that
      block taken out. Pure additions.
    - ``dedup`` — the pull removed a duplicated copy of a real block; the base is the snapshot with
      that block appearing twice. Pure deletions, and a realistic change to have made.
    """
    k = 1 + synth.hnum(seed, salt="pr-block") % min(_MAX_BLOCK_LINES, max(1, selectable - 1))
    at = synth.hnum(seed, salt="pr-at") % (selectable - k + 1)
    pre = lines[max(0, at - _PATCH_CONTEXT) : at]
    block = lines[at : at + k]
    post = lines[at + k : at + k + _PATCH_CONTEXT]
    start = max(0, at - _PATCH_CONTEXT) + 1  # the pre-context sits at the same offset on both sides
    if synth.hnum(seed, salt="pr-flavour") % 2:
        old_n, new_n = len(pre) + len(post), len(pre) + k + len(post)
        body = [" " + ln for ln in pre] + ["+" + ln for ln in block]
        added, deleted = k, 0
    else:
        old_n, new_n = len(pre) + 2 * k + len(post), len(pre) + k + len(post)
        body = [" " + ln for ln in pre] + ["-" + ln for ln in block] + [" " + ln for ln in block]
        added, deleted = 0, k
    body += [" " + ln for ln in _nl_terminated(post)]
    return added, deleted, f"@@ -{start},{old_n} +{start},{new_n} @@\n" + "".join(body)


def _nl_terminated(lines: list[str]) -> list[str]:
    """Each line newline-terminated, so a hunk's rows cannot run together. A final line with no
    newline of its own gets git's own marker."""
    out = []
    for ln in lines:
        out.append(ln if ln.endswith("\n") else ln + "\n\\ No newline at end of file\n")
    return out


def _json_file_objects(files: list[dict]) -> list[dict]:
    """The file objects as the JSON endpoint serves them: `patch` dropped when it is too large to
    inline, which is what real GitHub does for that field. See :data:`PATCH_MAX_BYTES` — the cap
    belongs to this representation, so the diff built from the same list keeps its hunks."""
    return [
        {k: v for k, v in f.items() if k != "patch"}
        if f.get("patch") and len(f["patch"].encode()) > PATCH_MAX_BYTES
        else f
        for f in files
    ]


def _pr_diff(files: list[dict], base_sha: str) -> str:
    """The pull's unified diff (`Accept: application/vnd.github.diff`), git-apply-able.

    A file with no hunk at all is left out rather than given a header: `diff --git` followed by
    nothing is not an empty diff, it is what real git reports as "patch with only garbage", and it
    would make the WHOLE diff unapplyable rather than that one file."""
    out = []
    for f in files:
        if not f.get("patch"):
            continue
        # Each name goes through `_git_quoted` with its `a/` or `b/` inside the quotes, as real
        # wrote every name but `README.md` in the diff and the patch of commit ea12e107 of
        # labuladong/fucking-algorithm on 2026-12-11 and in the diff of that repository's pull 2654
        # on 2026-12-12. A `---` or `+++` name holding a space is followed by a tab, quoted or not,
        # where `/dev/null` and the `diff --git` line are not: real in the diff of commit 855a4079
        # of phw198/OutlookGoogleCalendarSync on 2026-12-12, and git 2.54 on 2026-12-14.
        a, b = _git_quoted(f"a/{f['filename']}"), _git_quoted(f"b/{f['filename']}")
        tab = "\t" if " " in f["filename"] else ""
        out.append(f"diff --git {a} {b}\n")
        short = f["sha"][:7]
        if f["status"] == "added":
            out.append(
                f"new file mode 100644\nindex 0000000..{short}\n--- /dev/null\n+++ {b}{tab}\n"
            )
        else:  # `removed` is never synthesized — see the changeset note above
            out.append(f"index {base_sha[:7]}..{short} 100644\n--- {a}{tab}\n+++ {b}{tab}\n")
        out.append(f["patch"] if f["patch"].endswith("\n") else f["patch"] + "\n")
    return "".join(out)


#: The bytes git's `quote_c_style` escapes by name, after a backslash (`cq_lookup` in quote.c).
_GIT_NAMED_ESCAPES = {7: "a", 8: "b", 9: "t", 10: "n", 11: "v", 12: "f", 13: "r", 34: '"', 92: "\\"}


def _git_quoted(path: str) -> str:
    """`path` as git writes a name with `core.quotePath` on, its default. A name of printable ASCII
    bytes other than `"` and a backslash is written as it is. Any other name goes in double quotes,
    with `"`, the backslash and the control characters of :data:`_GIT_NAMED_ESCAPES` escaped by
    name, and the remaining bytes outside printable ASCII, those of a UTF-8 character included, as
    a backslash and three octal digits each."""
    raw = path.encode("utf-8")
    if all(0x20 <= byte < 0x7F and byte not in (34, 92) for byte in raw):
        return path
    out = []
    for byte in raw:
        if byte in _GIT_NAMED_ESCAPES:
            out.append(f"\\{_GIT_NAMED_ESCAPES[byte]}")
        elif 0x20 <= byte < 0x7F:
            out.append(chr(byte))
        else:
            out.append(f"\\{byte:03o}")
    return '"' + "".join(out) + '"'


def _diffstat(files: list[dict]) -> str:
    """The `git format-patch` diffstat of the files :func:`_pr_diff` writes, with the blank line
    that ends it: the per-file lines at a width of 72, the totals and a `create mode` line per added
    file. On 2026-12-10 the patches real served for pull 7619 of psf/requests and for commits
    07a33bd3 and 43dff62c of spring-projects/spring-boot carried the same bytes `git format-patch`
    writes for them, truncated paths and scaled bars included. Each name is :func:`_git_quoted`,
    and a quoted name is measured and truncated as written: on 2026-12-11 the patch real served
    for commit ea12e107 of labuladong/fucking-algorithm wrote `数据结构系列/dijkstra算法.md` in its
    diffstat as `.../dijkstra\\347\\256\\227\\346\\263\\225.md"`.

    Mirrors `show_stats` and `print_stat_summary` in git's diff.c for text files, which are all
    Backlot diffs: no binary, renamed or removed file reaches here."""
    shown = [f for f in files if f.get("patch")]
    if not shown:
        return ""
    names = [_git_quoted(f["filename"]) for f in shown]
    width = 72
    max_change = max(f["additions"] + f["deletions"] for f in shown)
    number_width = len(str(max_change))
    name_width = max(len(name) for name in names)
    graph_width = max_change
    if name_width + number_width + 6 + graph_width > width:
        if graph_width > width * 3 // 8 - number_width - 6:
            graph_width = max(width * 3 // 8 - number_width - 6, 6)
        if name_width > width - number_width - 6 - graph_width:
            name_width = width - number_width - 6 - graph_width
        else:
            graph_width = width - number_width - 6 - name_width

    def scale(n: int) -> int:
        return 1 + n * (graph_width - 1) // max_change if n else 0

    out = []
    for f, name in zip(shown, names):
        prefix, room = "", name_width
        if len(name) > name_width:
            prefix, room = "...", max(name_width - 3, 0)
            name = name[len(name) - room :]
            if "/" in name:
                name = name[name.index("/") :]
        added, deleted = f["additions"], f["deletions"]
        plus, minus = added, deleted
        if graph_width <= max_change:
            total = max(scale(added + deleted), 2 if added and deleted else 0)
            if added < deleted:
                plus = scale(added)
                minus = total - plus
            else:
                minus = scale(deleted)
                plus = total - minus
        out.append(
            f" {prefix}{name:<{room}} | {added + deleted:>{number_width}} {'+' * plus}{'-' * minus}\n"
        )
    ins = sum(f["additions"] for f in shown)
    dels = sum(f["deletions"] for f in shown)
    summary = f" {len(shown)} file{'' if len(shown) == 1 else 's'} changed"
    if ins or not dels:
        summary += f", {ins} insertion{'' if ins == 1 else 's'}(+)"
    if dels or not ins:
        summary += f", {dels} deletion{'' if dels == 1 else 's'}(-)"
    out.append(summary + "\n")
    out.extend(
        f" create mode 100644 {name}\n" for f, name in zip(shown, names) if f["status"] == "added"
    )
    return "".join(out) + "\n"


def _format_mbox(
    sha: str,
    login: str,
    email_addr: str,
    ts: int,
    subject: str,
    body: str,
    files: list[dict],
    diff: str,
) -> str:
    """One commit or pull as a `git am`-able mail patch (`Accept: application/vnd.github.patch`):
    the diffstat between `---` and the diff, and nothing after the diff's last line. The patches
    real served on 2026-12-10 for the head commit of psf/requests and for its pull 7619 carried
    a diffstat there and no `-- ` signature after the diff."""
    body_block = f"{body}\n" if body else ""
    return (
        f"From {sha} Mon Sep 17 00:00:00 2001\n"
        f"From: {login} <{email_addr}>\n"
        f"Date: {format_datetime(synth.utc_datetime(ts), usegmt=True)}\n"
        f"Subject: [PATCH] {subject}\n\n"
        f"{body_block}---\n{_diffstat(files)}{diff}"
    )


def _pr_mbox(row, obj: dict, files: list[dict], diff: str) -> str:
    """The pull as a mail patch (`Accept: application/vnd.github.patch`). Real GitHub's `patch`
    media type is a `git am`-able mbox, NOT the same bytes as `diff` — a client that pipes one to
    the wrong tool has to be able to tell them apart here too."""
    ts = row["created_ts"] or synth.epoch(_seed(row))
    email_addr = row["author_email"] or "unknown@users.noreply.github.com"
    login = synth.github_login(email_addr)
    return _format_mbox(
        obj["head"]["sha"],
        login,
        email_addr,
        ts,
        obj["title"],
        (row["content"] or "").rstrip("\n"),
        files,
        diff,
    )


def _commit_pull(conn, repo: str, sha: str, ids):
    """The visible pull whose head commit is ``sha``, or ``None`` for the snapshot or a base."""
    if sha == _repo_commit_sha(repo):
        return None
    for row in store.github_pull_refs(conn, repo, ids):
        if hashlib.sha1(_seed(row).encode()).hexdigest() == sha:
            return store.github_by_number(conn, repo, row["number"], ids)
    return None


def _commit_diff_response(
    conn, owner: str, repo: str, sha: str, ids, request: Request, *, as_patch: bool
) -> Response:
    """The commit as a unified diff or an mbox patch, echoing `Accept` in `Content-Type`. A visible
    pull's head commit is that pull's diff or patch, as :func:`get_pull` serves it; the repository's
    snapshot commit and a pull's base diff the files visible to the caller as added, so ACL scoping
    holds and the diff applies to an empty tree.

    The `ETag` is a strong 64-hex value that follows the `Accept` sent: on 2026-12-10 `…diff` and
    `…diff;q=0` drew the same `etag` each time they were sent, three times and twice, and those two
    and `…diff;Q=0` drew three different ones under the same `content-type`."""
    ab = _api_base(request)
    pr_row = _commit_pull(conn, repo, sha, ids)
    if pr_row is not None:
        files = _pr_files(conn, owner, repo, pr_row, ab, ids)
        obj = _pr_obj(conn, owner, repo, pr_row, ab, ids=ids, files=files)
        diff = _pr_diff(files, obj["base"]["sha"])
        text = _pr_mbox(pr_row, obj, files, diff) if as_patch else diff
    else:
        files = [
            _changed_file(f"commit:{repo}", owner, repo, row, "added", sha, ab)
            for row in store.list_repo_files(conn, repo, ids)
        ]
        diff = _pr_diff(files, "0" * 40)
        email_addr = f"{owner}@users.noreply.github.com"
        ts = _repo_timestamps(repo)[2]
        text = (
            _format_mbox(sha, owner, email_addr, ts, f"Snapshot of {repo}", "", files, diff)
            if as_patch
            else diff
        )
    body = text.encode()
    accept = ",".join(request.headers.getlist("accept")).encode("latin-1")
    etag = hashlib.sha256(accept + b"\x00" + body).hexdigest()
    return Response(
        content=body,
        headers={"Content-Type": _representation_content_type(request), "ETag": f'"{etag}"'},
    )


def _resolved_review_comments(conn, row, repo_files) -> list[tuple]:
    """This pull's anchored comments paired with the file each one resolves to, dropping any whose
    ``path`` names no file the caller can read.

    One resolution, used by both the list endpoint and the ``review_comments`` count on the pull.
    Counting the raw rows instead made the two contradict each other — a client paging until it had
    ``review_comments`` items never finished — and leaked that a hidden file carries a comment.
    """
    out = []
    for c in store.github_comments(conn, row["repo"], row["number"], anchored=True):
        f = repo_files.get(c["path"])
        if f is not None:  # else: hidden from this caller, or no such file — see _RepoFiles.get
            out.append((c, f))
    return out


def _gh_review_comment(
    owner: str, repo: str, number: int, pr_row, c, file_row, patches: dict, api_base: str = ""
) -> dict:
    """One line-anchored review comment, in the real API's shape.

    ``diff_hunk`` prefers what the corpus supplied, then the hunk this pull's own diff carries for
    that file, so the comment and the diff agree. It falls back to a context window from the
    snapshot when the comment anchors to a file the changeset does not touch — real GitHub cannot
    produce that, but there is no reason to drop the comment over it.
    """
    ts = c["created_ts"] or synth.epoch(c["id"])
    email = c["author_email"] or "unknown@x"
    cid = c["id"]
    head = hashlib.sha1(_seed(pr_row).encode()).hexdigest()
    self_url = f"{api_base}/repos/{owner}/{repo}/pulls/comments/{cid}"
    pr_url = f"{api_base}/repos/{owner}/{repo}/pulls/{number}"
    html_url = f"https://github.com/{owner}/{repo}/pull/{number}#discussion_r{cid}"
    hunk = _comment_hunk(c, patches.get(c["path"]), file_row)
    return {
        "id": cid,
        "node_id": synth.node_id("PullRequestReviewComment", cid),
        "pull_request_review_id": synth.github_number(_seed(pr_row) + ":review"),
        "path": c["path"],
        "line": c["line"],
        "original_line": c["line"],
        "start_line": None,
        "original_start_line": None,
        "side": "RIGHT",
        "start_side": None,
        # no history here, so the commit a comment is "original" to is the pull's head
        "commit_id": head,
        "original_commit_id": head,
        "diff_hunk": hunk,
        "position": _hunk_position(hunk, c["line"]),
        "original_position": _hunk_position(hunk, c["line"]),
        # real GitHub's own discriminator for a comment on a whole file rather than one line
        "subject_type": "line" if c["line"] else "file",
        "body": c["body"],
        "user": _gh_user(email, api_base),
        "created_at": synth.rfc3339(ts),
        "updated_at": synth.rfc3339(ts),
        "author_association": "MEMBER",
        "reactions": _reactions(store.jcol(c, "reactions", {}), self_url),
        "url": self_url,
        "pull_request_url": pr_url,
        "html_url": html_url,
        "_links": {
            "self": {"href": self_url},
            "html": {"href": html_url},
            "pull_request": {"href": pr_url},
        },
    }


_HUNK_HEADER = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _hunk_position(hunk: str, line: int | None) -> int | None:
    """``position`` is the row's offset INSIDE the diff hunk — 1-based, counting every row after the
    ``@@`` header — not the line number in the file, which is what ``line`` reports. Real GitHub
    returns both, and a client resolving a comment against a diff uses this one, so reporting
    ``line`` for it would look right and point at the wrong row.

    None when the comment has no line (a file-level comment) or the hunk does not cover it, which is
    a state the real API has too."""
    if not hunk or line is None:
        return None
    rows = hunk.split("\n")
    m = _HUNK_HEADER.match(rows[0])
    if m is None:
        return None
    cur = int(m.group(1))
    for offset, row in enumerate(rows[1:], start=1):
        # A removed row occupies no line on the new side, and `\ No newline at end of file` is a
        # hunk row but not a line of the file at all — counting it lets a line past the end of the
        # file resolve to the marker's own offset.
        if not row or row[0] in "-\\":
            continue
        if cur == line:
            return offset
        cur += 1
    return None


def _comment_hunk(c, patch: str | None, file_row) -> str:
    """The hunk a review comment is anchored to: what the corpus supplied, else this pull's own hunk
    for that file, else a context window from the snapshot.

    The middle rung is taken only when the pull's hunk actually COVERS the commented line — a pull
    changes one part of a file and a comment may sit anywhere in it, so handing back a hunk the
    comment's own `line` is nowhere inside would leave `position` null against a `diff_hunk` that
    looks authoritative."""
    if c["diff_hunk"]:
        return c["diff_hunk"]
    if patch and (c["line"] is None or _hunk_position(patch, c["line"]) is not None):
        return patch
    return _hunk_around(file_row, c["line"])


def _hunk_around(file_row, line: int | None) -> str:
    """A context-only hunk covering ``line`` of the file's snapshot — the fallback for a review
    comment on a file this pull's changeset does not touch. All-context because nothing changed on
    that file: inventing +/- rows to look more like a diff would claim an edit that is not in the
    changeset the same pull serves."""
    lines = (file_row["content"] or "").splitlines(keepends=True)
    if not lines:
        return ""
    idx = max(0, min((line - 1) if line else 0, len(lines) - 1))
    lo = max(0, idx - _PATCH_CONTEXT)
    window = lines[lo : idx + _PATCH_CONTEXT + 1]
    header = f"@@ -{lo + 1},{len(window)} +{lo + 1},{len(window)} @@"
    return header + "\n" + "".join(" " + ln for ln in _nl_terminated(window))


def _comment_ts(c) -> int:
    # `is not None`, and str(): a comment's id is an INTEGER, and 0 is a second a corpus can write,
    # so under truthiness a comment dated 1970-01-01T00:00:00Z reaches `synth.epoch` — which hashes
    # a STRING.
    return c["created_ts"] if c["created_ts"] is not None else synth.epoch(str(c["id"]))


def _gh_comment(owner: str, repo: str, number: int, c, api_base: str = "") -> dict:
    ts = _comment_ts(c)
    email = c["author_email"] or "unknown@x"
    cid = c["id"]
    self_url = f"{api_base}/repos/{owner}/{repo}/issues/comments/{cid}"
    return {
        "id": cid,
        "node_id": synth.node_id("IssueComment", cid),
        "body": c["body"],
        "user": _gh_user(email, api_base),
        "created_at": synth.rfc3339(ts),
        "updated_at": synth.rfc3339(ts),
        "author_association": "MEMBER",
        "reactions": _reactions(store.jcol(c, "reactions", {}), self_url),
        "url": self_url,
        "issue_url": f"{api_base}/repos/{owner}/{repo}/issues/{number}",
        "html_url": f"https://github.com/{owner}/{repo}/issues/{number}#issuecomment-{cid}",
    }
