"""Notion's REST surface: pages, blocks, databases, data sources and search.

One file per router, so a source's shape assertions live in one place whether they go over HTTP
or call the response builder directly.
"""

from __future__ import annotations

import gzip
import json
import re
import time
import zlib
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import pytest
import yaml

from backlot import store, synth
from backlot.express_http import weak_etag
from backlot.routers.notion import DATA_SOURCES_VERSION, PUBLISHED_VERSIONS
from backlot.routers.notion import router as notion_router
from tests._helpers import (
    CLOUDFLARE_BLOCK_HEADERS,
    client_for,
    cloudflare_blocked,
    outcome,
    sent_as,
    served_id,
    tiny_corpus,
    tok,
)


@pytest.fixture
def notion_h(admin_h):
    """`admin_h` plus a `Notion-Version`, which every route requires the way the real API requires
    it on every request. Tests that are about the header itself build their own headers instead."""
    return {**admin_h, "Notion-Version": DATA_SOURCES_VERSION}


def _notion_routes() -> list[tuple[str, str]]:
    """Every (method, URL) this router serves, with a served id in each path placeholder -- so a
    route added later is swept by the tests below without being listed anywhere by hand.

    Read off the router rather than off ``/openapi.json``, so a route that keeps itself out of the
    schema is swept too: ``include_in_schema=False`` is a thing this repo does (the GraphQL
    sources register their POST that way), and a route invisible to the spec is exactly the one
    that would be left behind by a rule everything else follows."""
    pid = synth.notion_id("nt-runbook")
    return [
        (method, re.sub(r"\{[^}]+\}", pid, route.path))
        for route in notion_router.routes
        for method in sorted(route.methods - {"HEAD", "OPTIONS"})
    ]


# What a Notion refusal carries, measured against api.notion.com on 2026-09-22 with no valid
# credential — which is enough, because that API checks the URL and then the credential before
# anything else.

_NOT_A_BEARER = 'Authorization header must use the format "Bearer <token>".'

_CREDENTIAL_ROWS = [
    # label, the `Authorization` sent, and which of the two 401 messages it gets
    ("no header", None, _NOT_A_BEARER),
    ("no scheme", "nope", _NOT_A_BEARER),
    ("basic", "Basic YTpi", _NOT_A_BEARER),
    ("bearer with no token", "Bearer", _NOT_A_BEARER),
    ("github's legacy scheme", "token {token}", _NOT_A_BEARER),
    ("bearer with two words", "Bearer a b", _NOT_A_BEARER),
    ("Bearer", "Bearer nope", "API token is invalid."),
    ("bearer", "bearer nope", "API token is invalid."),
    ("BEARER", "BEARER nope", "API token is invalid."),
    ("two spaces", "Bearer  nope", "API token is invalid."),
    ("a tab", "Bearer" + chr(9) + "nope", "API token is invalid."),
]


def test_notion_a_credential_it_cannot_use_names_the_format_or_the_token(client, admin_h):
    """Measured: real refuses a header that is not `Bearer <token>` by naming the format, where a
    bearer whose token does not resolve is `API token is invalid.`. The legacy `token <t>` scheme
    GitHub takes is refused here too, and so is a bearer with a second word after its token; the
    scheme is read without its case, and two spaces or a tab between the words count as one."""
    answered = {}
    for label, header, _ in _CREDENTIAL_ROWS:
        headers = {"Notion-Version": DATA_SOURCES_VERSION}
        if header is not None:
            headers["Authorization"] = header.format(token=admin_h["Authorization"].split()[1])
        r = client.get("/notion/v1/users/me", headers=headers)
        body = r.json()
        answered[label] = (r.status_code, body["message"], list(body), body.get("additional_data"))

    def expected(message):
        if message == _NOT_A_BEARER:
            return (401, message, ["object", "status", "code", "message", "request_id"], None)
        members = ["object", "status", "code", "message", "additional_data", "request_id"]
        return (401, message, members, {"reason": "token_invalid"})

    assert answered == {label: expected(message) for label, _, message in _CREDENTIAL_ROWS}


def test_notion_every_answer_names_itself_by_a_request_id(client, notion_h):
    """Measured: the body carries `request_id` as its last member and the response
    `x-notion-request-id`, one value. Three refusal kinds here, the credential's 401, the version's
    400 and a page's 404, and a 200 of each kind: an object, a list and the bot."""
    import uuid

    rows = [
        ("GET", "/notion/v1/users/me", {"Notion-Version": DATA_SOURCES_VERSION}, 401),
        ("GET", "/notion/v1/users/me", {"Authorization": notion_h["Authorization"]}, 400),
        ("GET", "/notion/v1/pages/00000000000000000000000000000000", notion_h, 404),
        ("GET", f"/notion/v1/pages/{synth.notion_id('nt-runbook')}", notion_h, 200),
        ("POST", "/notion/v1/search", notion_h, 200),
        ("GET", "/notion/v1/users/me", notion_h, 200),
    ]
    for method, path, headers, status in rows:
        r = client.request(method, path, headers=headers, json={} if method == "POST" else None)
        assert r.status_code == status, path
        body = r.json()
        assert body["request_id"] == r.headers["x-notion-request-id"], path
        assert list(body)[-1] == "request_id", path
        assert uuid.UUID(body["request_id"]).version == 4, path


def test_notion_the_same_request_gets_the_same_id_and_another_a_different_one(client, notion_h):
    """Pins the divergence ``backlot.routers.notion._request_id`` states: one request answers one
    id, and another request a different one."""
    first = client.get("/notion/v1/users/me", headers={"Notion-Version": DATA_SOURCES_VERSION})
    again = client.get("/notion/v1/users/me", headers={"Notion-Version": DATA_SOURCES_VERSION})
    other = client.get("/notion/v1/nonexistent_thing/xyz", headers=notion_h)
    assert first.json()["request_id"] == again.json()["request_id"]
    assert first.json()["request_id"] != other.json()["request_id"]


# A path sent as written, with `{bot}` for the bot user's id, and the value real's validator named
# reading it; the measurements are dated in `backlot.main.route_a_notion_path_as_sent`.
_ESCAPED_VALUE_ROWS = [
    ("/notion/v1/users/m%65", "me"),
    ("/notion/v1/users/%6De", "me"),
    ("/notion/v1/users/m%65/", "me"),
    ("/notion/v1/users/me%2F", "me/"),
    ("/notion/v1/users/{bot}%2F", "{bot}/"),
    ("/notion/v1/users/{bot}%2f", "{bot}/"),
]


def test_notion_an_escape_in_a_path_segment_is_read_as_sent(client, notion_h):
    """`/v1/users/me` is the bot user, so the `{bot}` rows spell its id. The slash after `/notion`
    is the mount's, so escaping it still reaches that user."""
    me = client.get("/notion/v1/users/me", headers=notion_h)
    assert me.status_code == 200
    bot = me.json()["id"]
    mounted = client.get("/notion%2Fv1/users/me", headers=notion_h)
    assert mounted.status_code == 200
    assert mounted.json()["id"] == bot
    for path, value in _ESCAPED_VALUE_ROWS:
        path, value = path.format(bot=bot), value.format(bot=bot)
        r = client.get(path, headers=notion_h)
        assert r.status_code == 400, path
        body = r.json()
        assert body["code"] == "validation_error", path
        assert body["message"] == (
            f'path failed validation: path.user_id should be a valid uuid, instead was `"{value}"`.'
        ), path


_ID = "5c6a2821-6bb1-4a7e-b6e1-c50111515c3d"

# URLs Notion does not publish: paths it has no operation on, paths it publishes only under another
# method, and paths with an escape outside the route's values, which
# `backlot.main.route_a_notion_path_as_sent` routes as sent
_UNPUBLISHED_ROWS = [
    ("GET", "/notion/v1/nonexistent_thing/xyz"),
    ("GET", "/notion/v1/pages"),
    ("GET", "/notion/foo"),
    ("PUT", f"/notion/v1/pages/{_ID}"),
    ("PATCH", "/notion/v1/pages/"),
    ("DELETE", f"/notion/v1/blocks/{_ID}//"),
    ("GET", "/notion/v1/oauth/token"),
    ("POST", "/notion/v1/oauth/other"),
    ("GET", f"/notion/v1/ai/skills/{_ID}/upload"),
    ("GET", "/notion/v1/meeting_notes"),
    ("DELETE", f"/notion/v1/meeting_notes/{_ID}"),
    ("GET", "/notion/v1/user%73/me"),
    ("GET", "/notion/v1%2Fusers/me"),
    ("GET", "/notion/v1/users%2Fme"),
    ("GET", "/notion/%761/users/me"),
    ("GET", "/notion/v%31/users/me"),
    ("GET", "/notion/v1/%75sers/me"),
]


@pytest.mark.parametrize("method, path", _UNPUBLISHED_ROWS)
def test_notion_a_url_notion_does_not_publish_is_the_url_400(client, notion_h, method, path):
    """Measured: a URL Notion does not publish is 400 `invalid_request_url`, and it answers that
    before it reads the credential or the version — a path outside `/v1` included."""
    for headers in ({}, {"Authorization": "Bearer nope"}, notion_h):
        r = client.request(method, path, headers=headers)
        assert r.status_code == 400, (path, headers)
        assert r.json()["code"] == "invalid_request_url"
        assert r.json()["message"] == "Invalid request URL."


# (method, path) for operations Notion publishes and no route here serves
_PUBLISHED_NOT_SERVED_ROWS = [
    ("PATCH", f"/notion/v1/pages/{_ID}"),
    ("POST", "/notion/v1/pages"),
    ("POST", "/notion/v1/comments"),
    ("GET", f"/notion/v1/comments/{_ID}"),
    ("GET", "/notion/v1/file_uploads"),
    ("GET", f"/notion/v1/pages/{_ID}/properties/title"),
    ("DELETE", f"/notion/v1/blocks/{_ID}"),
    ("DELETE", f"/notion/v1/views/{_ID}/queries/{_ID}"),
    ("PATCH", "/notion/v1/pages/abc"),
    ("PATCH", f"/notion/v1/pages/{_ID}/"),
    ("POST", f"/notion/v1/ai/skills/{_ID}/upload"),
    ("POST", "/notion/v1/meeting_notes"),
    ("PATCH", f"/notion/v1/meeting_notes/{_ID}"),
    ("GET", f"/notion/v1/custom_block_definitions/{_ID}"),
    ("PATCH", f"/notion/v1/custom_block_definitions/{_ID}"),
]


@pytest.mark.parametrize("method, path", _PUBLISHED_NOT_SERVED_ROWS)
def test_notion_an_operation_notion_publishes_answers_the_credential(
    client, notion_h, method, path
):
    """Measured: an operation Notion publishes answers the credential's two 401s whether or not
    Backlot serves it, with `abc` in an id's place and with one trailing slash, where the same
    path under a method Notion does not publish for it is the URL's 400 (the rows above).
    A token and a version that clear both get the URL's 400 here, as Backlot has no operation to
    run: the gap the baseline's `missing` operation acknowledges."""
    body = {} if method in ("POST", "PATCH") else None
    bare = client.request(method, path, json=body)
    assert bare.status_code == 401 and bare.json()["message"] == _NOT_A_BEARER, path
    wrong = client.request(method, path, json=body, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401 and wrong.json()["message"] == "API token is invalid.", path
    assert wrong.json()["additional_data"] == {"reason": "token_invalid"}, path
    cleared = client.request(method, path, json=body, headers=notion_h)
    assert cleared.status_code == 400 and cleared.json()["code"] == "invalid_request_url", path


@pytest.mark.parametrize("operation", ["token", "introspect", "revoke"])
def test_notion_an_oauth_client_endpoint_refuses_as_a_client(client, notion_h, operation):
    """Measured: the three endpoints Notion puts behind Basic auth refuse a request as an unknown
    client, `{"error":"invalid_client","request_id":…}` at 401 with `WWW-Authenticate`, rather than
    in the envelope the bearer routes use — with no header, a bearer and a Basic credential alike.
    The admin token is refused the same way, as Backlot registers no OAuth client."""
    basic = {"Authorization": "Basic YTpi"}
    for headers in ({}, {"Authorization": "Bearer nope"}, basic, notion_h):
        r = client.post(f"/notion/v1/oauth/{operation}", json={}, headers=headers)
        assert r.status_code == 401, headers
        request_id = r.headers["x-notion-request-id"]
        assert r.json() == {"error": "invalid_client", "request_id": request_id}, headers
        assert r.headers["www-authenticate"] == 'Basic realm="OAuth"', headers


_WRONG_METHOD_ROWS = [
    ("GET", "/notion/v1/search", 400),
    ("GET", "/notion/v1/pages", 400),
    ("DELETE", "/notion/v1/users/me", 400),
    ("PUT", "/notion/v1/users/me", 400),
    ("PATCH", "/notion/v1/users/me", 400),
    ("OPTIONS", "/notion/v1/users/me", 400),
    ("TRACE", "/notion/v1/users/me", 405),
    ("TRACE", "/notion/v1/nope", 405),
    ("TRACE", "/notion/v1/nope%80x", 405),
    ("TRACE", "/notion/v1/nope%C3%A9x", 405),
]


def test_notion_a_method_a_route_does_not_answer(client, notion_h):
    """Measured: the method is part of the URL Notion checks. `GET` on the two POST routes and
    `DELETE`, `PUT`, `PATCH` and `OPTIONS` on a GET route are each `invalid_request_url` at 400,
    not a 405 — so the catch-all takes those methods rather than the ones the routes declare.
    `TRACE` is refused with Cloudflare's own `405 Not Allowed` page before the API reads the URL,
    so the catch-all leaves it off and it is the framework's 405."""
    got, expected = {}, {}
    for method, path, status in _WRONG_METHOD_ROWS:
        r = client.request(method, path, headers=notion_h)
        code = r.json()["code"] if status == 400 else None
        got[f"{method} {path}"] = (r.status_code, code)
        expected[f"{method} {path}"] = (status, "invalid_request_url" if status == 400 else None)
    assert len(got) == len(_WRONG_METHOD_ROWS)
    assert got == expected


def test_notion_one_trailing_slash_is_the_path_without_it_and_two_is_not(client, notion_h):
    """Measured: `GET /v1/users/me/` and `POST /v1/search/` answer what the slash-free spelling
    answers, where `GET /v1/users/me//` is the URL 400 — exactly one slash is dropped."""
    plain = client.get("/notion/v1/users/me", headers=notion_h)
    slashed = client.get("/notion/v1/users/me/", headers=notion_h, follow_redirects=False)
    assert slashed.status_code == 200 and slashed.json() == plain.json()
    searched = client.post("/notion/v1/search/", json={}, headers=notion_h, follow_redirects=False)
    assert searched.status_code == 200
    assert searched.json() == client.post("/notion/v1/search", json={}, headers=notion_h).json()
    for twice in ("/notion/v1/users/me//", "/notion//", "/notion/%2F"):
        r = client.get(twice, headers=notion_h, follow_redirects=False)
        assert (r.status_code, r.json()["code"]) == (400, "invalid_request_url"), twice


# The `Accept` lines of a request, none for the first row, and the type real's root answered
# `GET`, `HEAD` and `POST` with them in, None for neither (``notion.root``).
_ROOT_ACCEPT_ROWS = [
    ((), "text/plain"),
    (("",), "text/plain"),
    ((" ",), "text/plain"),
    (("\t",), "text/plain"),
    ((" \t ",), "text/plain"),
    (("\xa0",), None),
    (("*/*",), "text/plain"),
    (("text/plain",), "text/plain"),
    (("text/html",), "text/html"),
    (("application/json",), None),
    (("application/xml",), None),
    (("image/png",), None),
    (("text/plain, text/html",), "text/plain"),
    (("text/html, text/plain",), "text/html"),
    (("text/html,,text/plain",), "text/html"),
    (("text/html;q=0.5, text/plain;q=0.4",), "text/html"),
    (("text/plain;q=.5, text/html;q=0.50",), "text/plain"),
    (("text/plain;q=0.1, */*",), "text/html"),
    (("text/html;q=0.5, */*",), "text/plain"),
    (("application/json, */*;q=0.1",), "text/plain"),
    (("TEXT/HTML",), "text/html"),
    (("text/*",), "text/plain"),
    (("*/html",), "text/html"),
    (("image/html",), None),
    (("foo/plain",), None),
    (("text",), None),
    (("text/plain;q=0",), None),
    (("text/plain;q=0, text/html;q=0",), None),
    (("*/*;q=0",), None),
    (("text/html;level=1",), None),
    (("text/plain; charset=utf-8",), None),
    (("text/plain;, text/html",), "text/plain"),
    (("text/html;charset=*",), "text/html"),
    (('text/html;charset="*"',), "text/html"),
    (("text/html;charset=",), "text/html"),
    (("text/html;charset=*;q=0.3, text/html;q=0.6, text/plain;q=0.5",), "text/plain"),
    (("text/*;q=0.5, text/html",), "text/html"),
    (("text/*;q=0.3, */html;q=0.6",), "text/plain"),
    (("text/plain;q=0.4, text/html;q=0.5, text/html;q=0.1",), "text/html"),
    (("text/html;Q=0.6, text/plain;q=0.5",), "text/html"),
    (("text/html;q= 0.6, text/plain;q=0.5",), "text/html"),
    (('text/html;q="0.9", text/plain;q=0.5',), "text/html"),
    (("text/html;q=abc",), None),
    (("text/html, text/html;q=abc",), None),
    (("text/html;q=0.5abc, text/plain;q=0.4",), "text/html"),
    (("text/html;q=1e1x, text/plain;q=2",), "text/html"),
    (("text/html;q=Infinity, text/plain;q=0.5",), "text/html"),
    (("text/html;q=infinity, text/plain;q=0.5",), "text/plain"),
    (('text/html;q="1;x=y"',), "text/html"),
    (('text/plain;a="x, text/html, y"',), None),
    (('text/plain;a=", text/html',), None),
    (('text/html;q="0;5", text/plain;q=0.5',), "text/plain"),
    (('text/html;q="0,5", text/plain;q=0.5',), "text/plain"),
    (("text/html;\xa0q=0.6, text/plain;q=0.5",), "text/html"),
    (("text/html;q=\xa00.6, text/plain;q=0.5",), "text/html"),
    (("text/html;\x85q=0.6, text/plain;q=0.5",), "text/plain"),
    (("text/html;q=\x850.6, text/plain;q=0.5",), "text/plain"),
    (("\xa0text/html",), "text/html"),
    (("text/html\xa0",), "text/html"),
    (("text/html\x85",), None),
    (("application/json", "text/html"), "text/html"),
    (("text/html", "application/json"), "text/html"),
    (("application/json", "application/xml"), None),
]


def test_notion_the_root_redirects_to_the_marketing_site_as_real_does(client, notion_h):
    """``notion.root`` on each method, with a credential and without, on both spellings of the
    root and with a query, under the client's own `Accept: */*`; then each row of
    ``_ROOT_ACCEPT_ROWS``, its header bytes as sent. The HTML body declares no `content-length`,
    the plain-text and the empty one declare theirs."""
    site = "https://www.notion.so"
    bodies = {
        "text/plain": f"Found. Redirecting to {site}".encode(),
        "text/html": f'<p>Found. Redirecting to <a href="{site}">{site}</a></p>'.encode(),
        None: b"",
    }

    def answer(r):
        return (
            r.status_code,
            r.headers.get("location"),
            r.headers.get("content-type"),
            r.headers.get("vary"),
            r.headers.get("content-length"),
            "x-notion-request-id" in r.headers,
            r.content,
        )

    def expected(method, kind):
        body = bodies[kind]
        content_type = kind and f"{kind}; charset=utf-8"
        vary = "Accept, Accept-Encoding" if kind else "Accept"
        return (
            302,
            site,
            content_type,
            vary,
            None if kind == "text/html" else str(len(body)),
            True,
            b"" if method == "HEAD" else body,
        )

    observed, wanted = [], []
    for headers in ({}, notion_h):
        for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for path in ("/notion", "/notion/", "/notion?x=1", "/notion/?x=1"):
                r = client.request(method, path, headers=headers, follow_redirects=False)
                observed.append((method, path, bool(headers), answer(r)))
                wanted.append((method, path, bool(headers), expected(method, "text/plain")))
    for accepts, kind in _ROOT_ACCEPT_ROWS:
        for method in ("GET", "HEAD", "POST"):
            sent = [("accept", accept) for accept in accepts]
            r = sent_as(client, method, "/notion/", sent, bare=True)
            observed.append((method, accepts, answer(r)))
            wanted.append((method, accepts, expected(method, kind)))
    assert observed == wanted


# The framing ``notion.root`` answers each method and body with: the `Accept` it is asked for, and
# the `content-length` and `transfer-encoding` of the answer.
_ROOT_FRAMING = [
    ("GET", "text/html", None, "chunked"),
    ("POST", "text/html", None, "chunked"),
    ("HEAD", "text/html", None, None),
    ("PUT", "text/html", None, "chunked"),
    ("PATCH", "text/html", None, "chunked"),
    ("DELETE", "text/html", None, "chunked"),
    ("OPTIONS", "text/html", None, "chunked"),
    ("GET", "text/plain", "43", None),
    ("POST", "text/plain", "43", None),
    ("HEAD", "text/plain", "43", None),
    ("PUT", "text/plain", "43", None),
    ("PATCH", "text/plain", "43", None),
    ("DELETE", "text/plain", "43", None),
    ("OPTIONS", "text/plain", "43", None),
    ("GET", "image/png", "0", None),
    ("POST", "image/png", "0", None),
    ("HEAD", "image/png", "0", None),
    ("PUT", "image/png", "0", None),
    ("PATCH", "image/png", "0", None),
    ("DELETE", "image/png", "0", None),
    ("OPTIONS", "image/png", "0", None),
]


def test_notion_the_roots_html_redirect_is_sent_chunked_as_real_sends_it(live_server):
    """Each row of ``_ROOT_FRAMING``, read off a real uvicorn server, since the framing is what it
    writes where the answer declares no length: the HTML body is sent in chunks to each method but
    `HEAD`, which gets no framing header, where the plain-text and the empty body carry a
    `content-length`."""
    import httpx

    base_url, _ = live_server
    bodies = {
        "text/html": b'<p>Found. Redirecting to <a href="https://www.notion.so">'
        b"https://www.notion.so</a></p>",
        "text/plain": b"Found. Redirecting to https://www.notion.so",
        "image/png": b"",
    }
    answers, expected = {}, {}
    for method, accept, length, coding in _ROOT_FRAMING:
        r = httpx.request(method, f"{base_url}/notion/", headers={"Accept": accept})
        row = f"{method} {accept}"
        answers[row] = (
            r.status_code,
            r.headers.get("content-length"),
            r.headers.get("transfer-encoding"),
            r.content,
        )
        expected[row] = (302, length, coding, b"" if method == "HEAD" else bodies[accept])
    assert len(answers) == len(_ROOT_FRAMING)
    assert answers == expected


def test_notion_a_slashed_path_is_acl_scoped_like_the_path_without_it(client, admin_h, tokens):
    """The slash rewrite reaches the corpus routes, so the spelling it produces has to be scoped
    the way the spelling it replaces is: a page a user token cannot see is that token's 404 with
    the slash as without it, and the page it can see is the same object either way."""
    version = {"Notion-Version": DATA_SOURCES_VERSION}
    admin = {**admin_h, **version}
    user_token = sorted(tokens.values())[0]
    user = {"Authorization": f"Bearer {user_token}", **version}
    everything = {
        r["id"] for r in client.post("/notion/v1/search", json={}, headers=admin).json()["results"]
    }
    theirs = {
        r["id"] for r in client.post("/notion/v1/search", json={}, headers=user).json()["results"]
    }
    hidden = sorted(everything - theirs)
    assert hidden and theirs, (len(everything), len(theirs))
    for page in (hidden[0], sorted(theirs)[0]):
        plain = client.get(f"/notion/v1/pages/{page}", headers=user)
        slashed = client.get(f"/notion/v1/pages/{page}/", headers=user, follow_redirects=False)
        assert slashed.status_code == plain.status_code, page
        assert slashed.json() == plain.json(), page
    assert client.get(f"/notion/v1/pages/{hidden[0]}/", headers=user).status_code == 404
    assert client.get(f"/notion/v1/pages/{hidden[0]}/", headers=admin).status_code == 200


def test_notion_a_head_is_the_get_without_its_body(client, notion_h):
    """Measured with `curl -I` beside each `GET` the same minute: `HEAD /v1/users/me` is the
    credential's 401 and `HEAD /v1/nonexistent_thing/xyz` the URL's 400, each carrying the GET
    body's own `content-length` and `content-type` (178 and 145 bytes) and nothing in the body;
    `HEAD /v1/comments/{id}`, an operation Backlot does not serve, was the credential's 401 at 178
    on 2026-09-28."""
    from tests._helpers import TestClient

    rows = [
        ("/notion/v1/users/me", {"Notion-Version": DATA_SOURCES_VERSION}),
        ("/notion/v1/nonexistent_thing/xyz", notion_h),
        ("/notion/v1/users/me", notion_h),
        (f"/notion/v1/comments/{_ID}", {}),
        ("/notion/v1/users/me/", notion_h),
    ]
    sent = []

    async def recording(scope, receive, send):
        async def record(message):
            sent.append(message)
            await send(message)

        await client.app(scope, receive, record)

    statuses = []
    for path, headers in rows:
        got = client.get(path.rstrip("/"), headers=headers)
        head = client.head(path, headers=headers, follow_redirects=False)
        assert head.status_code == got.status_code, path
        assert head.headers["content-length"] == str(len(got.content)), path
        assert head.headers["content-type"] == got.headers["content-type"], path
        statuses.append(head.status_code)
        # The test client drops a HEAD body itself, so what the app sends is read at the ASGI
        # layer. No `with`: a second lifespan would overwrite the state `client` started.
        sent.clear()
        TestClient(recording).head(path, headers=headers, follow_redirects=False)
        bodies = [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]
        assert b"".join(bodies) == b"", path
    assert statuses == [401, 400, 200, 401, 200]


def test_notion_json_carries_the_charset_and_the_headers_real_sends(client, notion_h):
    """Pins ``backlot.errors.notion.json_media_type``, ``backlot.express_http.weak_etag`` and
    ``backlot.routers.notion.APPLICATION_HEADERS`` on 200s and refusals, a `HEAD` among them: each
    carries the charset; each but the framework's 405 for `TRACE` the `ETag` over its body, a `HEAD`
    its `GET`'s; and each but that 405, a refusal of the body reader
    (``backlot.routers.notion.front_door_body``) and the 400 for a path that does not decode
    (``backlot.routers.notion.undecodable_url``) the headers, which a body that reader leaves unread
    gets too. The OpenAPI document and the app's own routes keep `application/json` and carry none
    of the headers."""
    # two answers real sent, kept whole, the second's length counted in bytes, not characters
    for body, etag in (
        (
            b'{"object":"error","status":401,"code":"unauthorized","message":"Authorization header'
            b' must use the format \\"Bearer <token>\\".","request_id":"675f0ca5-96f1-43d8-bd09-'
            b'ac2433e235e9"}',
            'W/"b2-r883nfyX+MtL2hM795u3RMqBGaA"',
        ),
        (
            '{"object":"error","status":400,"code":"validation_error","message":"body failed '
            "validation: body.query should be a string or `undefined`, instead was "
            '`[\\"é한\\"]`.","request_id":"d45596aa-6b18-4338-a9c3-32f8256e710c"}'.encode(),
            'W/"da-AeKifXGEFVtPdfWp2X1QNdbc2FE"',
        ),
    ):
        assert weak_etag(body) == etag
    utf8 = "application/json; charset=utf-8"
    real = {
        "content-security-policy": "default-src 'none'",
        "referrer-policy": "strict-origin-when-cross-origin",
        "x-content-type-options": "nosniff",
        "x-dns-prefetch-control": "off",
        "x-download-options": "noopen",
        "x-frame-options": "SAMEORIGIN",
        "x-permitted-cross-domain-policies": "none",
        "x-xss-protection": "0",
    }
    none = dict.fromkeys(real)
    # each with `etag` True for the tag over the body, None for no tag
    app, refused, bare = {**real, "etag": True}, {**none, "etag": True}, {**none, "etag": None}
    versioned = {"Notion-Version": DATA_SOURCES_VERSION}
    rows = [
        ("GET", "/notion/v1/users/me", notion_h, None, 200, app),
        ("POST", "/notion/v1/search", {**notion_h, **_JSON}, b"{}", 200, app),
        ("GET", f"/notion/v1/pages/{synth.notion_id('nt-runbook')}", notion_h, None, 200, app),
        ("GET", "/notion/v1/users/me", versioned, None, 401, app),
        ("POST", "/notion/v1/search", {**versioned, **_JSON}, b"{}", 401, app),
        (
            "GET",
            "/notion/v1/users/me",
            {"Authorization": notion_h["Authorization"]},
            None,
            400,
            app,
        ),
        ("GET", "/notion/v1/nonexistent_thing/xyz", notion_h, None, 400, app),
        ("GET", "/notion/v1/pages/00000000000000000000000000000000", notion_h, None, 404, app),
        ("POST", "/notion/v1/oauth/token", {**versioned, **_JSON}, b"{}", 401, app),
        # the framework's 405 for a method no route takes, which real's front door answers itself
        ("TRACE", "/notion/v1/users/me", notion_h, None, 405, bare),
        # the body reader's refusals, and a body it does not read
        ("POST", "/notion/v1/search", {**notion_h, **_JSON}, b"{", 400, refused),
        (
            "POST",
            "/notion/v1/search",
            {**notion_h, "Content-Type": "application/json; charset=latin1"},
            b"{}",
            415,
            refused,
        ),
        (
            "POST",
            "/notion/v1/search",
            {**notion_h, **_JSON},
            b'{"x":"' + b"a" * 600_000 + b'"}',
            413,
            refused,
        ),
        ("POST", "/notion/v1/search", {**notion_h, "Content-Type": "text/plain"}, b"{", 200, app),
        # ``backlot.routers.notion.undecodable_url``'s refusal
        ("GET", "/notion/v1/nope%80x", notion_h, None, 400, refused),
        ("GET", "/notion/v1/users/nope%80x", notion_h, None, 400, refused),
        ("HEAD", "/notion/v1/users/nope%80x", notion_h, None, 400, refused),
    ]
    for method, path, headers, body, status, sent in rows:
        r = client.request(method, path, headers=headers, content=body)
        got = {name: r.headers.get(name) for name in real}
        # a `HEAD`'s tag is its `GET`'s body's
        tagged = client.get(path, headers=headers).content if method == "HEAD" else r.content
        got["etag"] = r.headers.get("etag") and r.headers["etag"] == weak_etag(tagged)
        assert (r.status_code, r.headers["content-type"], got) == (status, utf8, sent), (path, body)
    head = client.head("/notion/v1/users/me", headers=versioned)
    got = {name: head.headers.get(name) for name in real}
    get = client.get("/notion/v1/users/me", headers=versioned)
    got["etag"] = head.headers.get("etag") and head.headers["etag"] == weak_etag(get.content)
    assert (head.status_code, head.headers["content-type"], got) == (401, utf8, app)
    # the contract keeps the bare type, and so do the app's own routes, with none of the headers
    op = client.get("/openapi.json").json()["paths"]["/notion/v1/users/me"]["get"]
    assert list(op["responses"]["200"]["content"]) == ["application/json"]
    for path in ("/openapi.json", "/health", "/notionx/v1/users/me"):
        r = client.get(path)
        got = {name: r.headers.get(name) for name in bare}
        assert (r.headers["content-type"], got) == ("application/json", bare), path
    # The root's non-JSON redirect carries no entity tag.
    root = client.get("/notion", headers=notion_h, follow_redirects=False)
    assert (root.status_code, root.headers.get("etag")) == (302, None)


def test_notion_answers_an_if_none_match_of_a_star_as_real_does(client, notion_h):
    """Each request below is answered as ``backlot.routers.notion.not_modified`` records real
    answering it: with the 304 ``backlot.main.report_notion_etag`` makes of the answer it stands
    for, under the `vary` ``backlot.main.report_notion_cors`` gives an answer with no
    `content-type` and the `date` ``backlot.main._Dated`` gives it, or with the status it gets
    without `If-None-Match`."""
    me, page = "/notion/v1/users/me", f"/notion/v1/pages/{synth.notion_id('nt-runbook')}"
    stands_for = {}
    for path in (me, page):
        headers = dict(client.get(path, headers=notion_h).headers)
        del headers["content-type"], headers["content-length"]
        stands_for[path] = (304, b"", {**headers, "vary": "Origin", "date": True})
    star = ("If-None-Match", "*")
    wanted = {
        ("GET", me, (star,)): stands_for[me],
        ("HEAD", me, (star,)): stands_for[me],
        ("GET", page, (star,)): stands_for[page],
        ("GET", me, (("If-None-Match", " \t* "),)): stands_for[me],
        ("GET", me, (star, ("If-Modified-Since", ""))): stands_for[me],
        ("GET", me, (star, ("If-Modified-Since", "  "))): stands_for[me],
        ("GET", me, (star, ("Cache-Control", "NO-CACHE"))): stands_for[me],
        ("GET", me, (star, ("Cache-Control", "max-age=0"))): stands_for[me],
        ("GET", me, (star, ("If-Modified-Since", "Fri, 01 Jan 2100 00:00:00 GMT"))): 200,
        ("GET", me, (star, ("If-Modified-Since", "\xa0"))): 200,
        ("GET", me, (star, ("Cache-Control", "max-age=0, no-cache"))): 200,
        ("GET", me, (star, ("Cache-Control", "max-age=0"), ("Cache-Control", "no-cache"))): 200,
        ("GET", me, (star, ("Cache-Control", "xno-cache"))): stands_for[me],
        ("GET", me, (star, ("Cache-Control", "\xa0no-cache"))): 200,
        ("GET", me, (star, ("Cache-Control", 'no-cache="set-cookie"'))): stands_for[me],
        ("GET", me, (("If-None-Match", '"*"'),)): 200,
        ("GET", me, (("If-None-Match", 'W/"0-x", *'),)): 200,
        ("GET", me, (("If-None-Match", "\xa0*"),)): 200,
        ("GET", me, (("If-None-Match", "*\xa0"),)): 200,
        # real's tag is new on each answer, so the one an answer carried matches no later one
        ("GET", me, (("If-None-Match", stands_for[me][2]["etag"]),)): 200,
        ("GET", "/notion/v1/pages/00000000000000000000000000000000", (star,)): 404,
        ("GET", "/notion/v1/nonexistent_thing/xyz", (star,)): 400,
        ("POST", "/notion/v1/search", (star, *_JSON.items())): 200,
    }
    answered = {}
    for method, path, sent in wanted:
        body = b"{}" if method == "POST" else None
        sent_at = int(time.time())
        r = sent_as(client, method, path, [*notion_h.items(), *sent], content=body)
        answer = r.status_code
        if r.status_code == 304:
            second = parsedate_to_datetime(r.headers["date"]).timestamp()
            answer = (304, r.content, {**r.headers, "date": sent_at <= second <= time.time()})
        answered[method, path, sent] = answer
    assert answered == wanted


_NOTION_CORS_HEADERS = {
    "access-control-allow-origin": "*",
    "access-control-allow-headers": (
        "Authorization, Content-Type, Accept, Notion-Version, Notion-Beta, Idempotency-Key, "
        "User-Agent, X-Notion-Mcp-Redirect-Uri, X-Notion-Mcp-Client-Id, "
        "X-Notion-Mcp-Client-Name, X-Notion-Mcp-Client-Version"
    ),
    "access-control-allow-methods": "GET, POST, PATCH, PUT, DELETE, OPTIONS",
    "access-control-expose-headers": "X-Notion-Request-Id, Retry-After",
    "access-control-max-age": "0",
}


def test_notion_cors_headers_preflight_and_vary_are_reals(client, notion_h):
    """Pins ``backlot.main.report_notion_cors`` and ``backlot.routers.notion.answers_cors``, each
    row a request real answered that way."""
    versioned = {"Notion-Version": DATA_SOURCES_VERSION}
    origin = {"Origin": "https://example.com"}
    asks = {"Access-Control-Request-Method": "POST"}
    preflight = {**origin, **asks}
    five, none = _NOTION_CORS_HEADERS, dict.fromkeys(_NOTION_CORS_HEADERS)
    both, compression = "Origin, Accept-Encoding", "Accept-Encoding"
    fresh = {"If-None-Match": "*"}
    rows = [
        ("GET", "/notion/v1/users/me", {**notion_h, **origin}, None, 200, five, both),
        ("HEAD", "/notion/v1/users/me", {**notion_h, **origin}, None, 200, five, both),
        ("GET", "/notion/v1/users/me", {**notion_h, **origin, **fresh}, None, 304, five, "Origin"),
        ("HEAD", "/notion/v1/users/me", {**notion_h, **origin, **fresh}, None, 304, five, "Origin"),
        ("GET", "/notion/v1/users/me", {**notion_h, **fresh}, None, 304, none, "Origin"),
        ("GET", "/notion/v1/users/me", {**notion_h, "Origin": "null"}, None, 200, five, both),
        ("GET", "/notion/v1/users/me", {**notion_h, "Origin": "\xa0"}, None, 200, five, both),
        ("GET", "/notion/v1/users/me", {**versioned, **origin}, None, 401, five, both),
        ("POST", "/notion/v1/search", {**notion_h, **_JSON, **origin}, b"{", 400, five, both),
        ("GET", "/notion/v1/nonexistent_thing/xyz", {**notion_h, **origin}, None, 400, five, both),
        ("GET", "/notion/v1/users/me", notion_h, None, 200, none, both),
        ("GET", "/notion/v1/users/me", {**notion_h, "Origin": ""}, None, 200, none, both),
        ("GET", "/notion/v1/users/me", {**notion_h, "Origin": " "}, None, 200, none, both),
        (
            "GET",
            "/notion/v1/users/me",
            (*notion_h.items(), ("Origin", ""), *origin.items()),
            None,
            200,
            five,
            both,
        ),
        (
            "GET",
            "/notion/v1/users/me",
            (*notion_h.items(), ("Origin", ""), ("Origin", "")),
            None,
            200,
            none,
            both,
        ),
        (
            "OPTIONS",
            "/notion/v1/users/me",
            (("Origin", ""), *preflight.items()),
            None,
            204,
            five,
            "Origin",
        ),
        ("TRACE", "/notion/v1/users/me", {**notion_h, **origin}, None, 405, none, None),
        ("OPTIONS", "/notion/v1/search", preflight, None, 204, five, "Origin"),
        ("OPTIONS", "/notion/v1/nonexistent_thing/xyz", preflight, None, 204, five, "Origin"),
        (
            "OPTIONS",
            "/notion/v1/search",
            {**origin, "Access-Control-Request-Method": ""},
            None,
            204,
            five,
            "Origin",
        ),
        ("OPTIONS", "/notion/v1/search", origin, None, 400, five, both),
        ("OPTIONS", "/notion/v1/search", asks, None, 400, none, both),
        ("OPTIONS", "/notion/v1/search", {**preflight, "Origin": ""}, None, 400, none, both),
        *(
            (method, "/notion/v1/users/me", {**notion_h, **preflight}, None, status, five, both)
            for method, status in [
                ("GET", 200),
                ("HEAD", 200),
                ("POST", 400),
                ("PUT", 400),
                ("PATCH", 400),
                ("DELETE", 400),
            ]
        ),
        ("POST", "/notion/v1/oauth/token", {**_JSON, **origin}, b"{}", 401, none, compression),
        ("GET", "/notion/v1/oauth/token", {**notion_h, **origin}, None, 400, none, compression),
        ("OPTIONS", "/notion/v1/oauth/token", preflight, None, 400, none, compression),
        ("OPTIONS", "/notion/v1/oauth", preflight, None, 204, five, "Origin"),
        ("GET", "/notion/v1", {**notion_h, **origin}, None, 400, none, compression),
        ("OPTIONS", "/notion/v2/users/me", preflight, None, 400, none, compression),
        ("OPTIONS", "/notion/v1/", preflight, None, 204, five, "Origin"),
        ("OPTIONS", "/notion/v1/oauth/", preflight, None, 400, none, compression),
        ("GET", "/notion/v1/%6Fauth/token", {**notion_h, **origin}, None, 400, five, both),
        ("OPTIONS", "/notion/v1/oauth%2Ftoken", preflight, None, 204, five, "Origin"),
        ("OPTIONS", "/notion/v1%2Fusers/me", preflight, None, 400, none, compression),
    ]
    answered, wanted = {}, {}
    for method, path, headers, body, status, sent, vary in rows:
        pairs = tuple(headers.items() if isinstance(headers, dict) else headers)
        r = sent_as(client, method, path, pairs, body)
        row = (method, path, pairs)
        got = {name: r.headers.get(name) for name in _NOTION_CORS_HEADERS}
        answered[row] = (r.status_code, got, r.headers.get("vary"))
        wanted[row] = (status, sent, vary)
    assert answered == wanted


def test_notion_page_retrieve_and_blocks(client, notion_h):
    pid = synth.notion_id("nt-runbook")
    row_id = synth.notion_id("nt-task-1")
    invalid = (
        "The schema for the data source with the following ID is malformed: "
        f"{synth.notion_data_source_id('nt-tasks-db')}. The provided `filter_properties` "
        "contains an invalid attribute: {}."
    )
    rows = [
        (pid, "", ["title"]),
        (row_id, "", ["title", "Priority", "Status"]),
        (row_id, "?filter_properties=title", ["title"]),
        (row_id, "?filter_properties=Name", ["title"]),
        (row_id, "?filter_properties=title&filter_properties=Name", ["title"]),
        (row_id, "?filter_properties=Status", ["Status"]),
        (row_id, "?filter_properties=%50riority", ["Priority"]),
        (row_id, "?filter_properties=Status&filter_properties=Status", ["Status"]),
        (row_id, "?filter_properties=Status&filter_properties=title", ["Status", "title"]),
        (row_id, "?filter_properties=Status&filter_properties=Priority", ["Status", "Priority"]),
        (row_id, "?filter_properties=", []),
        (row_id, "?filter_properties[]=", ""),
        (row_id, "?filter_properties[0]=", ""),
        (row_id, "?filter_properties=&filter_properties=", ""),
        (row_id, "?filter_properties=title&filter_properties=", ""),
        (row_id, "?filter_properties[]=&filter_properties[]=title", ""),
        (row_id, "?filter_properties=&filter_properties=title", ""),
        (row_id, "?filter_properties=nope", "nope"),
        (row_id, "?filter_properties=TITLE", "TITLE"),
        (pid, "?filter_properties=title", ["title"]),
        (pid, "?filter_properties=", ["title"]),
        (pid, "?filter_properties=nope", ["title"]),
    ]
    answered, expected = {}, {}
    for target, query, want in rows:
        r = client.get(f"/notion/v1/pages/{target}{query}", headers=notion_h)
        page = r.json()
        if (target, query) == (pid, ""):
            body = page
        answered[target, query] = (
            r.status_code,
            list(page["properties"]) if r.status_code == 200 else (page["code"], page["message"]),
        )
        expected[target, query] = (
            (400, ("validation_error", invalid.format(want)))
            if isinstance(want, str)
            else (200, want)
        )
    assert answered == expected
    op = client.get("/openapi.json").json()["paths"]["/notion/v1/pages/{page_id}"]["get"]
    assert [p["name"] for p in op["parameters"] if p["in"] == "query"] == ["filter_properties"]
    assert body["object"] == "page" and body["id"] == pid
    assert body["properties"]["title"]["title"][0]["plain_text"] == "Notion On-call Runbook"
    assert body["icon"] == {"type": "emoji", "emoji": "📟"}
    ch = client.get(f"/notion/v1/blocks/{pid}/children", headers=notion_h).json()
    text = synth.notion_blocks_to_text(ch["results"])
    assert text == "# On-call\n\nCheck dashboards, roll back, page on-call."
    payloads = [
        ("heading_1", "On-call", [("is_toggleable", False)]),
        ("paragraph", "", [("icon", None)]),
        ("paragraph", "Check dashboards, roll back, page on-call.", [("icon", None)]),
    ]
    assert [(block["type"], list(block[block["type"]].items())) for block in ch["results"]] == [
        (kind, [("rich_text", synth.notion_rich_text(text)), *extra, ("color", "default")])
        for kind, text, extra in payloads
    ]


def test_notion_reads_a_path_id_as_real_does(client, notion_h):
    """An id is read as a uuid, dashed or dashless, before it is looked up, its case is not
    folded, a page's id and a database's are each refused on the other's route by name, and a 404
    names the integration: the measurements are in `routers.notion._bad_path_id`, `_norm` and
    `_not_found`."""
    page, database = synth.notion_id("nt-runbook"), synth.notion_id("nt-tasks-db")
    source = client.get(f"/notion/v1/databases/{database}", headers=notion_h).json()
    source = source["data_sources"][0]["id"]
    bot = client.get("/notion/v1/users/me", headers=notion_h).json()["id"]
    shared = (
        'Make sure the relevant pages and databases are shared with your integration "backlot".'
    )
    readable = (
        "Make sure your integration has capabilities to read user information. With those "
        "capabilities, only members and guests in the integration's workspace are visible."
    )

    def not_a_uuid(member, value):
        message = f"path failed validation: path.{member} should be a valid uuid, instead was "
        return 400, "validation_error", f'{message}`"{value}"`.', False

    def bare(value):
        return value.replace("-", "")

    def missing(kind, value, advice=shared):
        return 404, "object_not_found", f"Could not find {kind} with ID: {value}. {advice}", True

    rows = [
        # the id's shape
        ("GET", "/pages/nope", not_a_uuid("page_id", "nope")),
        ("GET", "/blocks/nope", not_a_uuid("block_id", "nope")),
        ("GET", "/blocks/nope/children", not_a_uuid("block_id", "nope")),
        ("GET", "/databases/nope", not_a_uuid("database_id", "nope")),
        ("GET", "/data_sources/nope", not_a_uuid("data_source_id", "nope")),
        ("POST", "/data_sources/nope/query", not_a_uuid("data_source_id", "nope")),
        ("GET", "/users/nope", not_a_uuid("user_id", "nope")),
        # its spelling
        ("GET", f"/pages/{page}", (200, None, page, False)),
        ("GET", f"/pages/{bare(page)}", (200, None, page, False)),
        ("GET", f"/pages/{page.upper()}", missing("page", page.upper())),
        ("GET", f"/pages/{bare(page).upper()}", not_a_uuid("page_id", bare(page).upper())),
        # an id of another kind
        (
            "GET",
            f"/pages/{bare(database)}",
            (
                400,
                "validation_error",
                f"Provided ID {database} is a database, not a page. Use the retrieve database API "
                "instead.",
                False,
            ),
        ),
        (
            "GET",
            f"/databases/{bare(page)}",
            (
                400,
                "validation_error",
                f"Provided database_id {page} is a page, not a database. Use the pages API "
                "instead, or pass the ID of the database itself.",
                False,
            ),
        ),
        ("GET", f"/pages/{source}", missing("page", source)),
        ("GET", f"/databases/{source}", missing("database", source)),
        ("GET", f"/blocks/{source}", missing("block", source)),
        ("GET", f"/data_sources/{database}", missing("data_source", database)),
        ("GET", f"/users/{database}", missing("user", database, readable)),
        ("GET", f"/blocks/{database}", (200, None, database, False)),
        # the integration's own user
        ("GET", f"/users/{bot}", (200, None, bot, False)),
        # an id that names nothing
        ("GET", f"/pages/{_ZERO}", missing("page", _ZERO)),
        ("GET", f"/blocks/{_ZERO}", missing("block", _ZERO)),
        ("GET", f"/blocks/{_ZERO}/children", missing("block", _ZERO)),
        ("GET", f"/databases/{_ZERO}", missing("database", _ZERO)),
        ("GET", f"/data_sources/{_ZERO}", missing("data_source", _ZERO)),
        ("POST", f"/data_sources/{_ZERO}/query", missing("data_source", _ZERO)),
        ("GET", f"/users/{_ZERO}", missing("user", _ZERO, readable)),
        # and is named dashed, but for a user's
        ("GET", f"/pages/{bare(_ZERO)}", missing("page", _ZERO)),
        ("GET", f"/blocks/{bare(_ZERO)}/children", missing("block", _ZERO)),
        ("POST", f"/data_sources/{bare(_ZERO)}/query", missing("data_source", _ZERO)),
        ("GET", f"/users/{bare(_ZERO)}", missing("user", bare(_ZERO), readable)),
    ]
    answered = []
    for method, path, _ in rows:
        r = client.request(method, f"/notion/v1{path}", headers=notion_h)
        body = r.json()
        named = body.get("additional_data", {}).get("integration_id") is not None
        answered.append(
            (
                method,
                path,
                (r.status_code, body.get("code"), body.get("message", body.get("id")), named),
            )
        )
    assert answered == rows


def test_notion_looks_a_database_up_first_before_2025_09_03(client, notion_h):
    """Under 2022-06-28 a database's id is looked up ahead of the query string, the body and the
    id's shape: the measurements are in `routers.notion.get_database` and `_query_rows`."""
    page, database = synth.notion_id("nt-runbook"), synth.notion_id("nt-tasks-db")

    def missing(named):
        message = f"Could not find database with ID: {named}. Make sure the relevant pages and "
        return 404, message + 'databases are shared with your integration "backlot".'

    def not_present(part):
        message = f"{part} failed validation: {part}.bogus should be not present, instead was `1`."
        return 400, message

    a_page = f"Provided ID {page} is a page, not a database. Use the retrieve page API instead"
    rows = {
        ("GET", f"{database}?bogus=1", ""): not_present("query"),
        ("POST", f"{database}/query?bogus=1", '{"bogus":1}'): not_present("query"),
        ("POST", f"{database}/query", '{"bogus":1}'): not_present("body"),
        ("POST", f"{_ZERO}/query", "{bad"): (400, "Error parsing JSON body."),
    }
    for sent, refusal in [
        ("nope", missing("nope----")),
        (_ZERO.replace("-", ""), missing(_ZERO)),
        (page.replace("-", ""), (400, a_page)),
    ]:
        rows["GET", f"{sent}?bogus=1", ""] = refusal
        for asked, body in [("?bogus=1", "{}"), ("", '{"bogus":1}'), ("", '{"page_size":0}')]:
            rows["POST", f"{sent}/query{asked}", body] = refusal
    headers = {**notion_h, "Notion-Version": "2022-06-28", "Content-Type": "application/json"}
    answered = {}
    for method, path, body in rows:
        r = client.request(
            method, f"/notion/v1/databases/{path}", headers=headers, content=body or None
        )
        answered[method, path, body] = (r.status_code, r.json()["message"])
    assert answered == rows


@pytest.mark.parametrize("path", ["/pages/{}", "/blocks/{}", "/blocks/{}/children"])
def test_notion_a_hidden_page_is_an_id_that_names_nothing(client, notion_h, tokens_yaml, path):
    """The refusals above say what an id names, so a page the caller may not read has to answer as
    one that does not exist, on the other kind's route too."""
    scoped = {**notion_h, "Authorization": f"Bearer {tok(tokens_yaml, 'ava@acme.com')}"}
    hidden = synth.notion_id("nt-secret")
    assert client.get(f"/notion/v1{path.format(hidden)}", headers=notion_h).status_code == 200
    r = client.get(f"/notion/v1{path.format(hidden)}", headers=scoped)
    assert (r.status_code, r.json()["code"]) == (404, "object_not_found")
    r = client.get(f"/notion/v1/databases/{hidden}", headers=scoped)
    assert (r.status_code, r.json()["code"]) == (404, "object_not_found")


def test_notion_search_and_comments(client, notion_h):
    s = client.post("/notion/v1/search", json={"query": "on-call"}, headers=notion_h).json()
    assert any(r["id"] == synth.notion_id("nt-runbook") for r in s["results"])
    c = client.get(
        "/notion/v1/comments", params={"block_id": synth.notion_id("nt-runbook")}, headers=notion_h
    ).json()
    assert c["results"][0]["rich_text"][0]["plain_text"] == "add rate-limiter step"
    assert c["results"][0]["object"] == "comment"


_RUNBOOK = synth.notion_id("nt-runbook")
_SECRET = synth.notion_id("nt-secret")
_ZERO = "00000000-0000-0000-0000-000000000000"
_NOT_A_UUID = "query failed validation: query.block_id should be a valid uuid, instead was "
_NOT_A_STRING_ID = "query failed validation: query.block_id should be a string, instead was "
_NO_BLOCK = (
    "Could not find block with ID: {}. Make sure the relevant pages and databases are shared with "
    'your integration "backlot".'
)

# label, who asks, the query string, and what comes back: the status, then a refusal's code and
# message, or the text of each comment in a list
_COMMENTS_QUERY_ROWS = [
    (
        "absent",
        "admin",
        "",
        400,
        "validation_error",
        "query failed validation: query.block_id should be defined, instead was `undefined`.",
    ),
    (
        "empty",
        "admin",
        "?block_id=",
        400,
        "validation_error",
        "query failed validation: query.block_id should be a string, instead was `0`.",
    ),
    ("not a uuid", "admin", "?block_id=nope", 400, "validation_error", _NOT_A_UUID + '`"nope"`.'),
    (
        "braced",
        "admin",
        f"?block_id=%7B{_ZERO}%7D",
        400,
        "validation_error",
        _NOT_A_UUID + f'`"{{{_ZERO}}}"`.',
    ),
    ("a quote", "admin", "?block_id=a%22b", 400, "validation_error", _NOT_A_UUID + '`"a\\"b"`.'),
    ("a number", "admin", "?block_id=5", 400, "validation_error", _NOT_A_STRING_ID + "`5`."),
    (
        "an exponent",
        "admin",
        "?block_id=1e3",
        400,
        "validation_error",
        _NOT_A_STRING_ID + "`1000`.",
    ),
    ("true", "admin", "?block_id=true", 400, "validation_error", _NOT_A_STRING_ID + "`true`."),
    ("null", "admin", "?block_id=null", 400, "validation_error", _NOT_A_UUID + '`"null"`.'),
    (
        "dashless",
        "admin",
        "?block_id=" + _RUNBOOK.replace("-", ""),
        200,
        None,
        ["add rate-limiter step"],
    ),
    (
        "dashless in upper case",
        "admin",
        "?block_id=" + _RUNBOOK.replace("-", "").upper(),
        400,
        "validation_error",
        _NOT_A_UUID + '`"' + _RUNBOOK.replace("-", "").upper() + '"`.',
    ),
    (
        "a cursor on a block's list",
        "admin",
        f"?block_id={synth.notion_block_id(_RUNBOOK, 0)}&start_cursor={synth.notion_block_id(_RUNBOOK, 0)}",
        400,
        "validation_error",
        f"The start_cursor provided is invalid: {synth.notion_block_id(_RUNBOOK, 0)}",
    ),
    (
        "54 a's, cut",
        "admin",
        "?block_id=" + "a" * 54,
        400,
        "validation_error",
        _NOT_A_UUID + '`"' + "a" * 54 + "...`.",
    ),
    (
        "twice",
        "admin",
        f"?block_id={_RUNBOOK}&block_id={_RUNBOOK}",
        400,
        "validation_error",
        'Conflicting values for "block_id" in query parameters.',
    ),
    (
        "a key it does not read",
        "admin",
        f"?block_id={_RUNBOOK}&foo=1",
        200,
        None,
        ["add rate-limiter step"],
    ),
    (
        "a key that is an object",
        "admin",
        f"?block_id={_RUNBOOK}&foo[a]=1",
        400,
        "validation_error",
        'The value of "foo" in query parameters must be a string, number, or boolean.',
    ),
    (
        "page_size 0",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=0",
        400,
        "validation_error",
        "query failed validation: query.page_size should be ≥ `1` or `undefined`, instead was `0`.",
    ),
    (
        "page_size empty",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=",
        400,
        "validation_error",
        "query failed validation: query.page_size should be ≥ `1` or `undefined`, instead was `0`.",
    ),
    (
        "page_size 1e3",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=1e3",
        400,
        "validation_error",
        "query failed validation: query.page_size should be ≤ `100` or `undefined`, instead was "
        "`1000`.",
    ),
    (
        "page_size 5.0",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=5.0",
        200,
        None,
        ["add rate-limiter step"],
    ),
    (
        "page_size 1.5",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=1.5",
        400,
        "validation_error",
        'query failed validation: query.page_size should be a number or `undefined`, instead was `"1.5"`.',
    ),
    (
        "a cursor that is a number, ahead of the page size",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=abc&start_cursor=5",
        400,
        "validation_error",
        "query failed validation: query.start_cursor should be a string or `undefined`, instead was "
        "`5`.",
    ),
    (
        "a cursor that is not a uuid, ahead of the page size",
        "admin",
        f"?block_id={_RUNBOOK}&page_size=abc&start_cursor=bogus",
        400,
        "validation_error",
        "query failed validation: query.start_cursor should be a valid uuid or `undefined`, instead "
        'was `"bogus"`.',
    ),
    (
        "block_id ahead of the cursor",
        "admin",
        "?block_id=5&start_cursor=5",
        400,
        "validation_error",
        _NOT_A_STRING_ID + "`5`.",
    ),
    (
        "a cursor no comment has",
        "admin",
        f"?block_id={_RUNBOOK}&start_cursor={_ZERO}",
        400,
        "validation_error",
        f"The start_cursor provided is invalid: {_ZERO}",
    ),
    (
        "a cursor on no block, after the lookup",
        "admin",
        f"?block_id={_ZERO}&start_cursor={_ZERO}",
        404,
        "object_not_found",
        _NO_BLOCK.format(_ZERO),
    ),
    (
        "no such block",
        "admin",
        f"?block_id={_ZERO}",
        404,
        "object_not_found",
        _NO_BLOCK.format(_ZERO),
    ),
    (
        "a database",
        "admin",
        f"?block_id={synth.notion_id('nt-tasks-db')}",
        403,
        "restricted_resource",
        "This object is managed by Notion and isn’t accessible via MCP",
    ),
    ("a page", "admin", f"?block_id={_RUNBOOK}", 200, None, ["add rate-limiter step"]),
    ("a block", "admin", f"?block_id={synth.notion_block_id(_RUNBOOK, 0)}", 200, None, []),
    (
        "a hidden page's block",
        "ava@acme.com",
        f"?block_id={synth.notion_block_id(_SECRET, 0)}",
        404,
        "object_not_found",
        _NO_BLOCK.format(synth.notion_block_id(_SECRET, 0)),
    ),
    (
        "the same block, seen",
        "hana@acme.com",
        f"?block_id={synth.notion_block_id(_SECRET, 0)}",
        200,
        None,
        [],
    ),
]


@pytest.mark.parametrize(
    "label, who, query, status, code, expected",
    _COMMENTS_QUERY_ROWS,
    ids=[r[0] for r in _COMMENTS_QUERY_ROWS],
)
def test_notion_comments_reads_its_query_string_as_real_does(
    client, notion_h, tokens, label, who, query, status, code, expected
):
    """Real's answer to each query string, read in ``notion_request.COMMENTS_QUERY``'s order: a
    uuid that names nothing is 404 `object_not_found`, a database's id 403 `restricted_resource`,
    and a page's or a block's id the comment list, empty for a block. A block is found only on a
    page the token can see, so `nt-secret`'s splits the way that page does."""
    headers = notion_h if who == "admin" else {**notion_h, "Authorization": f"Bearer {tokens[who]}"}
    r = client.get(f"/notion/v1/comments{query}", headers=headers)
    assert r.status_code == status, r.text
    body = r.json()
    if code is None:
        assert [c["rich_text"][0]["plain_text"] for c in body["results"]] == expected
    else:
        assert (body["object"], body["status"], body["code"]) == ("error", status, code)
        assert body["message"] == expected


_NOT_A_STRING = "body failed validation: body.query should be a string or `undefined`, instead was "
_NOT_AN_OBJECT = (
    "body failed validation: body.filter should be an object or `undefined`, instead was "
)
_NO_VERSION = (
    "Notion-Version header failed validation: Notion-Version header should be defined, "
    "instead was `undefined`."
)

_NEW, _OLD = DATA_SOURCES_VERSION, "2022-06-28"
_FIX_ONE = "body failed validation. Fix one:\n"
_IN_TRASH = "body.filter.in_trash should be defined, instead was `undefined`."
_SORT_EITHER = (
    'body.sort should specify either `{ "property": "relevance" }` or '
    '`{ "timestamp": "last_edited_time", "direction": "ascending" | "descending" }`.'
)
_ASC_DESC = '`"ascending"`, `"descending"`'

# label, body, the Notion-Version sent (None for none), status, error code, message
_SEARCH_BODY_TYPE_ROWS = [
    ("neither member", {}, _NEW, 200, None, None),
    ("string query", {"query": "on-call"}, _NEW, 200, None, None),
    ("object filter", {"filter": {"property": "object", "value": "page"}}, _NEW, 200, None, None),
    ("numeric query", {"query": 5}, _NEW, 400, "validation_error", _NOT_A_STRING + "`5`."),
    ("list query", {"query": ["x"]}, _NEW, 400, "validation_error", _NOT_A_STRING + '`["x"]`.'),
    ("null query", {"query": None}, _NEW, 400, "validation_error", _NOT_A_STRING + "`null`."),
    (
        "object query",
        {"query": {"a": 1, "b": [1, 2]}},
        _NEW,
        400,
        "validation_error",
        _NOT_A_STRING + '`{"a":1,"b":[1,2]}`.',
    ),
    (
        "string filter",
        {"filter": "page"},
        _NEW,
        400,
        "validation_error",
        _NOT_AN_OBJECT + '`"page"`.',
    ),
    ("non-ascii filter", {"filter": "é"}, _NEW, 400, "validation_error", _NOT_AN_OBJECT + '`"é"`.'),
    (
        "list filter",
        {"filter": ["page"]},
        _NEW,
        400,
        "validation_error",
        _NOT_AN_OBJECT + '`["page"]`.',
    ),
    ("null filter", {"filter": None}, _NEW, 400, "validation_error", _NOT_AN_OBJECT + "`null`."),
    (
        "both, filter first",
        {"filter": "page", "query": 5},
        _NEW,
        400,
        "validation_error",
        _NOT_A_STRING + "`5`.",
    ),
    ("no version", {"query": 5}, None, 400, "missing_version", _NO_VERSION),
    # `sort`, its schema and then what it serves
    ("relevance", {"sort": {"property": "relevance"}}, _NEW, 200, None, None),
    (
        "last edited, ascending",
        {"sort": {"timestamp": "last_edited_time", "direction": "ascending"}},
        _NEW,
        200,
        None,
        None,
    ),
    (
        "sort null",
        {"sort": None},
        _NEW,
        400,
        "validation_error",
        "body failed validation: body.sort should be an object or `undefined`, instead was `null`.",
    ),
    ("sort empty", {"sort": {}}, _NEW, 400, "validation_error", _SORT_EITHER),
    (
        "relevance with a timestamp",
        {"sort": {"property": "relevance", "timestamp": "last_edited_time"}},
        _NEW,
        400,
        "validation_error",
        'body.sort with `{ "property": "relevance" }` cannot include `timestamp` or `direction`.',
    ),
    (
        "a property not relevance, with a direction",
        {"sort": {"property": "x", "direction": "ascending"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.property should be "relevance", instead was `x`.',
    ),
    (
        "a property not relevance, with the timestamp",
        {"sort": {"property": "x", "timestamp": "last_edited_time"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.property should be "relevance", instead was `x`.',
    ),
    (
        "another timestamp, and no direction",
        {"sort": {"timestamp": "created_time"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.timestamp should be "last_edited_time" when sorting by timestamp.',
    ),
    (
        "relevance with a timestamp it does not take",
        {"sort": {"property": "relevance", "timestamp": "x"}},
        _NEW,
        400,
        "validation_error",
        'body.sort with `{ "property": "relevance" }` cannot include `timestamp` or `direction`.',
    ),
    (
        "relevance with a direction",
        {"sort": {"property": "relevance", "direction": "ascending"}},
        _NEW,
        400,
        "validation_error",
        'body.sort with `{ "property": "relevance" }` cannot include `timestamp` or `direction`.',
    ),
    (
        "relevance with a direction real has not",
        {"sort": {"property": "relevance", "direction": "up"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.sort.timestamp should be defined, instead was `undefined`.\nbody.sort.direction should be not present, "
        + _ASC_DESC
        + ', or `undefined`, instead was `"up"`.',
    ),
    (
        "a property not relevance",
        {"sort": {"property": "x"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.property should be "relevance", instead was `x`.',
    ),
    (
        "a timestamp alone",
        {"sort": {"timestamp": "last_edited_time"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.direction should be defined when body.sort.timestamp is "last_edited_time".',
    ),
    (
        "a direction real has not",
        {"sort": {"timestamp": "last_edited_time", "direction": "up"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.sort.direction should be "
        + _ASC_DESC
        + ', or `undefined`, instead was `"up"`.\nbody.sort.property should be defined, instead was `undefined`.',
    ),
    (
        "created time",
        {"sort": {"timestamp": "created_time", "direction": "ascending"}},
        _NEW,
        400,
        "validation_error",
        'body.sort.timestamp should be "last_edited_time" when sorting by timestamp.',
    ),
    (
        "a direction alone",
        {"sort": {"direction": "up"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.sort.timestamp should be defined, instead was `undefined`.\nbody.sort.property should be defined, instead was `undefined`.\nbody.sort.direction should be "
        + _ASC_DESC
        + ', or `undefined`, instead was `"up"`.',
    ),
    (
        "all three, a direction real has not",
        {"sort": {"timestamp": "last_edited_time", "direction": "up", "property": "relevance"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.sort.direction should be "
        + _ASC_DESC
        + ', not present, or `undefined`, instead was `"up"`.\nbody.sort.timestamp should be not present, instead was `"last_edited_time"`.',
    ),
    (
        "a timestamp that is a number",
        {"sort": {"timestamp": 1}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + 'body.sort.timestamp should be `"last_edited_time"`, a string, or `undefined`, instead was `1`.\nbody.sort.property should be defined, instead was `undefined`.',
    ),
    (
        "a member sort does not take",
        {"sort": {"timestamp": "last_edited_time", "direction": "ascending", "foo": 1}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.sort.foo should be not present, instead was `1`.\nbody.sort.property should be defined, instead was `undefined`.",
    ),
    (
        "a created time with a member sort does not take",
        {"sort": {"timestamp": "created_time", "foo": 1}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + 'body.sort.timestamp should be `"last_edited_time"`, instead was `"created_time"`.\nbody.sort.property should be defined, instead was `undefined`.\nbody.sort.foo should be not present, instead was `1`.',
    ),
    # `filter`
    ("pages", {"filter": {"property": "object", "value": "page"}}, _NEW, 200, None, None),
    ("the trash", {"filter": {"in_trash": True}}, _NEW, 200, None, None),
    (
        "an empty filter",
        {"filter": {}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.filter.property should be defined, instead was `undefined`."
        + "\n"
        + _IN_TRASH,
    ),
    (
        "a value alone",
        {"filter": {"value": "page"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.filter.property should be defined, instead was `undefined`."
        + "\n"
        + _IN_TRASH,
    ),
    (
        "database, which 2025-09-03 does not read",
        {"filter": {"property": "object", "value": "database"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + 'body.filter.value should be `"page"` or `"data_source"`, instead was `"database"`.\n'
        + _IN_TRASH,
    ),
    (
        "database, which 2022-06-28 serves",
        {"filter": {"property": "object", "value": "database"}},
        _OLD,
        200,
        None,
        None,
    ),
    (
        "database beside the trash, quoted as sent",
        {"filter": {"in_trash": False, "value": "database"}},
        _OLD,
        400,
        "validation_error",
        _FIX_ONE
        + "body.filter.property should be defined, instead was `undefined`."
        + '\nbody.filter.value should be not present, instead was `"database"`.',
    ),
    (
        "another property",
        {"filter": {"property": "type", "value": "page"}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE + 'body.filter.property should be `"object"`, instead was `"type"`.\n' + _IN_TRASH,
    ),
    (
        "another property beside the trash",
        {"filter": {"property": "type", "in_trash": True}},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.filter.property should be `"object"` or not present, instead was `"type"`.',
    ),
    (
        "a trash that is not a boolean",
        {"filter": {"property": "object", "value": "page", "in_trash": "x"}},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.filter.in_trash should be a boolean or `undefined`, instead was `"x"`.',
    ),
    (
        "all of it and a member more",
        {"filter": {"property": "object", "value": "page", "in_trash": True, "foo": 1}},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + 'body.filter.foo should be not present, instead was `1`.\nbody.filter.property should be not present, instead was `"object"`.\nbody.filter.value should be not present, instead was `"page"`.',
    ),
    # the members in the order they are read, whatever order they are sent in
    (
        "sort ahead of query",
        {"query": 1, "sort": "x"},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.sort should be an object or `undefined`, instead was `"x"`.',
    ),
    (
        "query ahead of a sort the schema admits",
        {"sort": {"timestamp": "created_time", "direction": "ascending"}, "query": 1},
        _NEW,
        400,
        "validation_error",
        _NOT_A_STRING + "`1`.",
    ),
    (
        "query ahead of the cursor",
        {"start_cursor": 5, "query": 1},
        _NEW,
        400,
        "validation_error",
        _NOT_A_STRING + "`1`.",
    ),
    (
        "the cursor ahead of the page size",
        {"page_size": "x", "start_cursor": 5},
        _NEW,
        400,
        "validation_error",
        "body failed validation: body.start_cursor should be a string or `undefined`, instead was `5`.",
    ),
    (
        "a cursor not a uuid ahead of the page size",
        {"page_size": "x", "start_cursor": "bogus"},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.start_cursor should be a valid uuid or `undefined`, instead was `"bogus"`.',
    ),
    (
        "the page size ahead of the filter",
        {"filter": 1, "page_size": "x"},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.page_size should be a number or `undefined`, instead was `"x"`.',
    ),
    (
        "the filter ahead of a member search does not take",
        {"foo": 1, "filter": 1},
        _NEW,
        400,
        "validation_error",
        _NOT_AN_OBJECT + "`1`.",
    ),
    (
        "two members search does not take",
        {"bar": 2, "foo": 1},
        _NEW,
        400,
        "validation_error",
        _FIX_ONE
        + "body.bar should be not present, instead was `2`.\nbody.foo should be not present, instead was `1`.",
    ),
    (
        "a page size that is null",
        {"page_size": None},
        _NEW,
        400,
        "validation_error",
        "body failed validation: body.page_size should be a number or `undefined`, instead was `null`.",
    ),
    (
        "a value cut at 55 units",
        {"foo": "x" * 60},
        _NEW,
        400,
        "validation_error",
        'body failed validation: body.foo should be not present, instead was `"'
        + "x" * 54
        + "...`.",
    ),
]


def test_notion_search_reads_its_body_as_real_does(client, admin_h, monkeypatch):
    """Real's answer to each body, read by ``notion_request.search_body`` and then
    ``search_sort_refusal``, the version ahead of both. A refusal comes ahead of
    ``auth.visible_ids``, and a 200 runs it."""
    from backlot import auth

    looked_up = []
    see = auth.visible_ids
    monkeypatch.setattr(auth, "visible_ids", lambda *a, **k: looked_up.append(a) or see(*a, **k))
    answered, wanted = {}, {}
    for label, body, version, status, code, message in _SEARCH_BODY_TYPE_ROWS:
        looked_up.clear()
        headers = admin_h if version is None else {**admin_h, "Notion-Version": version}
        r = client.post("/notion/v1/search", json=body, headers=headers)
        payload = r.json()
        if code is None:
            answered[label] = (r.status_code, bool(looked_up), payload["object"])
            wanted[label] = (status, True, "list")
        else:
            echoed = payload.get("request_id") == r.headers["x-notion-request-id"]
            answered[label] = (
                r.status_code,
                bool(looked_up),
                [payload.get(k) for k in ("object", "status", "code", "message")],
                echoed,
            )
            wanted[label] = (status, False, ["error", status, code, message], True)
    assert answered == wanted


#: What ``cloudflare_blocked`` reads api.notion.com's page as, the same in each of the ten answers
#: it was read from.
_BLOCK_PAGE_SHA256 = "0659ebaab8237c07bac1df78436cd51d056d2ea308545d421b8279a54ad0eaf3"
_KEY = ("Authorization", "{key}")
_VERSION = ("Notion-Version", DATA_SOURCES_VERSION)
_TYPE = ("Content-Type", "application/json")
_BR = ("Content-Encoding", "br")

# Requests with a Brotli coding, each sent as it was to api.notion.com, beside what real answered:
# its block, or (`without`) what it answers with no coding, here this server's answer to the request
# with none. `{key}` is a token that resolves, and `{rand}` an id no object has.
_BROTLI_ROWS = [
    ("br", "POST", "/v1/search", [_KEY, _VERSION, _TYPE, _BR], b'{"foo":1}', "block"),
    (
        "BR",
        "POST",
        "/v1/search",
        [_KEY, _VERSION, _TYPE, ("Content-Encoding", "BR")],
        b'{"foo":1}',
        "block",
    ),
    (
        "gzip, br",
        "POST",
        "/v1/search",
        [_KEY, _VERSION, _TYPE, ("Content-Encoding", "gzip, br")],
        b'{"foo":1}',
        "block",
    ),
    ("no body", "POST", "/v1/search", [_KEY, _VERSION, _TYPE, _BR], b"", "block"),
    (
        "identity, then br",
        "POST",
        "/v1/search",
        [_KEY, _VERSION, _TYPE, ("Content-Encoding", "identity"), _BR],
        b'{"page_size":1}',
        "block",
    ),
    ("no token", "POST", "/v1/search", [_VERSION, _TYPE, _BR], b'{"page_size":1}', "block"),
    (
        "a trailing slash",
        "POST",
        "/v1/search/",
        [_KEY, _VERSION, _TYPE, _BR],
        b'{"page_size":1}',
        "block",
    ),
    ("GET", "GET", "/v1/search", [_KEY, _VERSION, _BR], None, "block"),
    ("the token's user", "GET", "/v1/users/me", [_KEY, _VERSION, _BR], None, "block"),
    (
        "a database query",
        "POST",
        "/v1/databases/{rand}/query",
        [_KEY, _VERSION, _TYPE, _BR],
        b"{}",
        "block",
    ),
    ("no route", "POST", "/v1/nosuch", [_KEY, _VERSION, _TYPE, _BR], b"{}", "block"),
    ("root", "GET", "", [_BR], None, "block"),
    ("HEAD", "HEAD", "/v1/users/me", [_VERSION, _BR], None, "block"),
    ("OPTIONS", "OPTIONS", "/v1/search", [_VERSION, _BR], None, "block"),
    ("PATCH", "PATCH", "/v1/pages/{rand}", [_VERSION, _TYPE, _BR], b"{}", "block"),
    ("DELETE", "DELETE", "/v1/blocks/{rand}", [_VERSION, _BR], None, "block"),
    ("PUT", "PUT", "/v1/search", [_VERSION, _TYPE, _BR], b"{}", "block"),
    (
        "Authorization twice",
        "POST",
        "/v1/search",
        [_KEY, _KEY, _VERSION, _TYPE, _BR],
        b'{"page_size":1}',
        "without",
    ),
    ("TRACE", "TRACE", "/v1/search", [_VERSION, _BR], None, "without"),
    ("PURGE", "PURGE", "/v1/search", [_VERSION, _BR], None, "without"),
]


def test_notion_answers_a_brotli_coding_with_cloudflares_block(client, admin_h):
    def answered(method, url, sent, body, answer):
        r = sent_as(client, method, url, sent, content=body)
        if answer == "without":
            return r.status_code, r.content
        if method == "HEAD":
            return r.status_code, r.headers["content-type"]
        return cloudflare_blocked(r)

    got, expected = {}, {}
    for row, method, path, sent, body, answer in _BROTLI_ROWS:
        url = "/notion" + path.format(rand=_RAND)
        sent = [(name, value.format(key=admin_h["Authorization"])) for name, value in sent]
        got[row] = outcome(answered, method, url, sent, body, answer)
        if answer == "without":
            plain = [(name, value) for name, value in sent if name != "Content-Encoding"]
            without = sent_as(client, method, url, plain, content=body)
            expected[row] = (without.status_code, without.content)
        elif method == "HEAD":
            expected[row] = (403, "text/html; charset=UTF-8")
        else:
            expected[row] = (403, CLOUDFLARE_BLOCK_HEADERS, _BLOCK_PAGE_SHA256)
    assert got == expected


_SEARCHED_DATABASES = [
    ("2025-09-03", "", "data_source", "data_source"),
    ("2026-03-11", "", "data_source", "data_source"),
    ("2022-06-28", "", "data_source", "database"),
    ("2022-06-28", "", "database", "database"),
    ("2025-09-03", "", None, "data_source"),
    ("2026-03-11", "", None, "data_source"),
    ("2022-06-28", "", None, "database"),
    ("2025-09-03", "Eng Tasks", None, "data_source"),
]


def test_notion_search_lists_the_databases_in_the_versions_shape(client, admin_h):
    """Each search lists the databases as the comment in `search` records, each in the shape its
    own `GET` answers, and beside the pages when it sends neither a filter nor a query."""
    answered, expected = {}, {}
    for version, query, value, kind in _SEARCHED_DATABASES:
        h = {**admin_h, "Notion-Version": version}
        body = {"query": query} | (
            {"filter": {"property": "object", "value": value}} if value else {}
        )
        s = client.post("/notion/v1/search", json=body, headers=h).json()
        listed = [r for r in s["results"] if r["object"] != "page"]
        as_kind = synth.notion_data_source_id if kind == "data_source" else synth.notion_id
        served_id = as_kind("nt-tasks-db")
        got = next((r for r in listed if r["id"] == served_id), None)
        fetched = client.get(f"/notion/v1/{kind}s/{served_id}", headers=h).json()
        # `request_id` names the response, not the object: it rides the list body in a search and
        # the object's own body in the `GET`, so it is dropped from the latter before comparing
        # shapes.
        fetched.pop("request_id", None)
        row = (version, query, value)
        answered[row] = (
            {r["object"] for r in listed},
            len(listed) < len(s["results"]),
            got,
            "archived" in got,
            got.get("in_trash"),
        )
        expected[row] = (
            {kind},
            body == {"query": ""},
            fetched,
            version != "2026-03-11",
            False,
        )
    assert answered == expected


@pytest.mark.parametrize(
    "route, query, row_keys",
    [
        ("query", "", ["title", "Priority", "Status"]),
        ("query", "?filter_properties=Status", ["Status"]),
        ("query", "?filter_properties=title", ["title"]),
        ("query", "?filter_properties[]=Status&filter_properties[]=title", ["Status", "title"]),
        ("query", "?filter_properties=", []),
        ("query", "?filter_properties=Name&filter_properties=Status", ["title", "Status"]),
        ("query", "?filter_properties=title&filter_properties=Name", ["title"]),
        ("database", "?filter_properties=Name&filter_properties=Status", ["title", "Status"]),
        ("database", "?filter_properties=Status&filter_properties=title", ["Status", "title"]),
        ("database", "?filter_properties=", []),
        ("search", "", {"title", "Status", "Priority"}),
        ("search", "?filter_properties=Status", {"Status"}),
        ("search", "?filter_properties=title", {"title"}),
        ("search", "?filter_properties=Status&filter_properties=Priority", {"Status", "Priority"}),
        ("search", "?filter_properties=nope", set()),
        ("search", "?filter_properties=", set()),
        ("search", "?filter_properties[]=Status", {"Status"}),
        ("search", "?filter_properties%5B%5D=Status", {"Status"}),
        (
            "search",
            "?filter_properties[20]=Status&filter_properties=Priority",
            {"Status", "Priority"},
        ),
        ("search", "?filter_properties=Status&filter_properties[x]=Priority", {"Status"}),
        ("search", "?filter_properties=Status&filter_properties[0][x]=Priority", {"Status"}),
        ("search", "?filter_properties[0][x]=Status", set()),
        ("search", "?filter_properties[0]=Status&filter_properties[0]=Priority", set()),
        ("search", "?filter_properties[x]=Status", None),
        ("search", "?filter_properties[21]=Status", None),
        ("search", "?filter_properties[01]=Status", None),
        ("search", "?filter_properties[]=Status&filter_properties[x]=Priority", None),
        ("search", "?filter_properties[x]=Status&filter_properties=Priority", None),
    ],
)
def test_notion_filter_properties_keeps_only_the_named_row_properties(
    client, notion_h, route, query, row_keys
):
    """The properties a row of `search` or of a data source query comes back with; ``row_keys`` of
    ``None`` is real's 400, answered ahead of the body's own error."""
    if route == "search":
        path, body = "search", {"query": "", "filter": {"property": "object", "value": "page"}}
    elif route == "database":
        path, body = f"databases/{synth.notion_id('nt-tasks-db')}/query", {}
    else:
        path, body = f"data_sources/{synth.notion_data_source_id('nt-tasks-db')}/query", {}
    headers = {**notion_h, **({"Notion-Version": "2022-06-28"} if route == "database" else {})}
    r = client.post(
        f"/notion/v1/{path}{query}",
        json=body if row_keys is not None else {**body, "query": 5},
        headers=headers,
    )
    if row_keys is None:
        assert (r.status_code, r.json()["code"], r.json()["message"]) == (
            400,
            "validation_error",
            'The value of "filter_properties" in query parameters must be a string or list of '
            "strings",
        )
        # behind the credential and the version
        anon = {"Notion-Version": notion_h["Notion-Version"]}
        r = client.post(f"/notion/v1/search{query}", json=body, headers=anon)
        assert (r.status_code, r.json()["code"]) == (401, "unauthorized")
        unversioned = {"Authorization": notion_h["Authorization"]}
        r = client.post(f"/notion/v1/search{query}", json=body, headers=unversioned)
        assert (r.status_code, r.json()["code"]) == (400, "missing_version")
        return
    results = r.json()["results"]
    row = next(r for r in results if r["id"] == synth.notion_id("nt-task-1"))
    assert (set if route == "search" else list)(row["properties"]) == row_keys
    if route == "search":
        # A row outside a database is the workspace page and keeps its title.
        outside = next(r for r in results if r["parent"]["type"] == "workspace")
        assert "title" in outside["properties"]


def test_notion_users(client, notion_h):
    me = client.get("/notion/v1/users/me", headers=notion_h).json()
    assert me["object"] == "user" and me["type"] == "bot"
    lst = client.get("/notion/v1/users", headers=notion_h).json()
    assert lst["results"] and all(u["object"] == "user" for u in lst["results"])
    person = next(u for u in lst["results"] if u.get("type") == "person")
    assert person["person"]["email_verified"] is True
    uid = person["id"]
    retrieved = client.get(f"/notion/v1/users/{uid}", headers=notion_h).json()
    assert retrieved["id"] == uid and retrieved["person"]["email_verified"] is True


def test_notion_unauth_is_401(client):
    r = client.get(f"/notion/v1/pages/{synth.notion_id('nt-runbook')}")
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    assert r.json()["message"] == _NOT_A_BEARER


def test_notion_acl_hides_group_doc_from_outsider(client, tokens_yaml):
    pid = synth.notion_id("nt-secret")
    outsider = tok(tokens_yaml, "ava@acme.com")  # ava is engineering, not people
    v = {"Notion-Version": DATA_SOURCES_VERSION}
    r = client.get(f"/notion/v1/pages/{pid}", headers={"Authorization": f"Bearer {outsider}", **v})
    assert r.status_code == 404 and r.json()["code"] == "object_not_found"
    # the owner (hana, in people) can see it
    owner = tok(tokens_yaml, "hana@acme.com")
    assert (
        client.get(
            f"/notion/v1/pages/{pid}", headers={"Authorization": f"Bearer {owner}", **v}
        ).status_code
        == 200
    )


@pytest.mark.parametrize("principal", ["admin", "ava@acme.com"])
def test_notion_page_projection_keeps_private_rows_behind_their_acl(tmp_path, principal):
    """Property validation follows the page's scoped lookup, so an unknown name cannot reveal
    that a private row or its schema exists."""
    records = [
        {
            "source_type": "notion",
            "doc_id": "db",
            "subtype": "database",
            "title": "Tasks",
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "private-row",
            "parent": "db",
            "title": "Private",
            "author_email": "hana@acme.com",
            "visibility": "private",
        },
    ]
    settings = tiny_corpus(tmp_path, records)
    tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    token = settings.admin_token if principal == "admin" else tok(tokens, principal)
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": DATA_SOURCES_VERSION}
    page_id = synth.notion_id("private-row")
    answered = {}
    with client_for(settings) as c:
        for name in ("title", "nope"):
            r = c.get(
                f"/notion/v1/pages/{page_id}", headers=headers, params={"filter_properties": name}
            )
            page = r.json()
            answered[name] = (
                r.status_code,
                list(page["properties"]) if r.status_code == 200 else page["code"],
            )
    expected = (
        {"title": (200, ["title"]), "nope": (400, "validation_error")}
        if principal == "admin"
        else {name: (404, "object_not_found") for name in ("title", "nope")}
    )
    assert answered == expected


def test_notion_database_new_vs_legacy_shape(client, notion_h):
    did = synth.notion_id("nt-tasks-db")
    new = client.get(f"/notion/v1/databases/{did}", headers=notion_h).json()
    assert new["object"] == "database"
    assert new["data_sources"][0]["id"] == synth.notion_data_source_id("nt-tasks-db")
    assert "properties" not in new
    legacy = client.get(
        f"/notion/v1/databases/{did}", headers={**notion_h, "Notion-Version": "2022-06-28"}
    ).json()
    assert "properties" in legacy and "Status" in legacy["properties"]
    assert "data_sources" not in legacy


def test_notion_query_rows_one_path_per_version(client, notion_h):
    """Each version serves one of the two query paths and answers `invalid_request_url` on the
    other, the way real Notion does: 2025-09-03 moved row reads onto data sources and took the
    database path away, so a client cannot reach rows by whichever path it likes."""
    did = synth.notion_id("nt-tasks-db")
    dsid = synth.notion_data_source_id("nt-tasks-db")
    task = synth.notion_id("nt-task-1")
    for version, served, refused in (
        ("2025-09-03", f"data_sources/{dsid}", f"databases/{did}"),
        ("2022-06-28", f"databases/{did}", f"data_sources/{dsid}"),
    ):
        h = {**notion_h, "Notion-Version": version}
        rows = client.post(f"/notion/v1/{served}/query", json={}, headers=h)
        assert rows.status_code == 200, version
        assert any(r["id"] == task for r in rows.json()["results"]), version
        gone = client.post(f"/notion/v1/{refused}/query", json={}, headers=h)
        assert gone.status_code == 400, version
        assert gone.json() == {
            "request_id": gone.headers["x-notion-request-id"],
            "object": "error",
            "status": 400,
            "code": "invalid_request_url",
            "message": "Invalid request URL.",
        }, version


def test_notion_version_cut_is_the_date_on_both_sides_of_it(client, notion_h):
    """The cut is the 2025-09-03 release date, not an equality test against either version this
    repo's own clients send. Below it: 2022-02-22 predates data sources just as much as 2022-06-28
    does, so it reads rows through the database and sees the schema inline. Above it: 2026-03-11 is
    what Notion publishes as current -- its OpenAPI declares `Notion-Version` with
    `enum: ["2026-03-11"]`, read 2026-09-16 -- and reads them through the data source.

    Both sides, because a comparison narrowed back to equality answers 2025-09-03 and 2022-06-28
    exactly as the date cut does: only a version outside that pair separates them, and the half of
    the rule that names no version at all ("2025-09-03 and later") is the half a client on a
    version Notion has not published yet arrives on."""
    did = synth.notion_id("nt-tasks-db")
    dsid = synth.notion_data_source_id("nt-tasks-db")
    task = synth.notion_id("nt-task-1")
    for version, served, refused, carries, lacks in (
        ("2022-02-22", f"databases/{did}", f"data_sources/{dsid}", "properties", "data_sources"),
        ("2026-03-11", f"data_sources/{dsid}", f"databases/{did}", "data_sources", "properties"),
    ):
        h = {**notion_h, "Notion-Version": version}
        rows = client.post(f"/notion/v1/{served}/query", json={}, headers=h)
        assert rows.status_code == 200, version
        assert any(r["id"] == task for r in rows.json()["results"]), version
        gone = client.post(f"/notion/v1/{refused}/query", json={}, headers=h)
        assert gone.status_code == 400 and gone.json()["code"] == "invalid_request_url", version
        db = client.get(f"/notion/v1/databases/{did}", headers=h).json()
        assert carries in db and lacks not in db, version


def test_notion_every_route_requires_the_version_header(client, admin_h, notion_h):
    """Notion requires `Notion-Version` on every REST request and answers `missing_version`
    without it, so every route here refuses a header-less request rather than reading one on a
    default. Swept off the router rather than listed, so a route added later is held to it too."""
    routes = _notion_routes()
    assert routes, "expected the notion router to have routes"
    for method, url in routes:
        r = client.request(method, url, headers=admin_h, json={} if method == "POST" else None)
        assert r.status_code == 400, (method, url)
        assert r.json() == {
            "request_id": r.headers["x-notion-request-id"],
            "object": "error",
            "status": 400,
            "code": "missing_version",
            "message": "Notion-Version header failed validation: Notion-Version header should be "
            "defined, instead was `undefined`.",
        }, (method, url)
    # The refusal comes before the lookup, so it is not something a failed lookup could have
    # produced: the ids swept in above are a page's, and the same URL with a version reaches the
    # lookup and is answered by it.
    url = f"/notion/v1/data_sources/{synth.notion_id('nt-runbook')}"
    assert client.get(url, headers=admin_h).json()["code"] == "missing_version"
    assert client.get(url, headers=notion_h).json()["code"] == "object_not_found"
    # An empty header carries a value rather than no header, and real answers it by enumerating
    # what it publishes rather than with the `undefined` sentence (measured 2026-09-17). Either
    # way it is refused, which is what keeps it from sorting below 2025-09-03 and quietly picking
    # the legacy model for a caller that named nothing.
    empty = client.get(url, headers={**admin_h, "Notion-Version": ""})
    assert empty.status_code == 400 and empty.json()["code"] == "missing_version"
    assert empty.json()["message"].endswith('instead was `""`.')


def test_notion_refuses_a_version_it_does_not_publish(client, admin_h):
    """A version Notion does not publish is refused rather than sorted: `2024-01-01` would fall
    below the 2025-09-03 cut and hand a client the legacy database model for a version that never
    existed. Measured against api.notion.com on 2026-09-17 with an integration token -- `banana`,
    `2024-01-01` and `2099-01-01` are each answered 400 `missing_version` with the enumeration of
    the seven versions it publishes, and that refusal is where this list of seven comes from.
    Swept off the router, so a route added later is held to it too."""
    message = (
        "Notion-Version header failed validation: Notion-Version header should be "
        '`"2021-05-11"`, `"2021-05-13"`, `"2021-08-16"`, `"2022-02-22"`, `"2022-06-28"`, '
        '`"2025-09-03"`, or `"2026-03-11"`, instead was `"2024-01-01"`.'
    )
    for method, url in _notion_routes():
        r = client.request(
            method,
            url,
            headers={**admin_h, "Notion-Version": "2024-01-01"},
            json={} if method == "POST" else None,
        )
        assert r.status_code == 400, (method, url)
        assert r.json() == {
            "request_id": r.headers["x-notion-request-id"],
            "object": "error",
            "status": 400,
            "code": "missing_version",
            "message": message,
        }, (method, url)
    # The value comes back as every refusal quotes one (``notion_request.quoted``).
    for sent, quoted in (
        ('a"b', '"a\\"b"'),
        ("x" * 53, '"' + "x" * 53 + '"'),
        ("x" * 60, '"' + "x" * 54 + "..."),
    ):
        r = client.get("/notion/v1/users/me", headers={**admin_h, "Notion-Version": sent})
        assert r.json()["message"].endswith(f"instead was `{quoted}`."), sent
    # The seven pass, so what is refused above is the value and not the check: each reads a page,
    # a route every version mounts.
    page = f"/notion/v1/pages/{synth.notion_id('nt-runbook')}"
    for version in PUBLISHED_VERSIONS:
        r = client.get(page, headers={**admin_h, "Notion-Version": version})
        assert r.status_code == 200, version


def test_notion_credential_is_checked_before_the_version(client):
    """Ordering, measured against api.notion.com on 2026-09-15: an invalid token answered 401 on
    both query paths under 2022-06-28, under 2025-09-03 and with no version header at all, so
    neither version refusal is reachable without a credential that resolves. Held on every route
    for the missing header, and on the query pair for a version the path does not serve, because
    either refusal could be moved above the 401 without another test noticing."""
    bad = {"Authorization": "Bearer nope"}
    for method, url in _notion_routes():
        r = client.request(method, url, headers=bad, json={} if method == "POST" else None)
        assert r.status_code == 401, (method, url)
        assert r.json()["code"] == "unauthorized", (method, url)
    did = synth.notion_id("nt-tasks-db")
    dsid = synth.notion_data_source_id("nt-tasks-db")
    for path, version in (
        (f"databases/{did}", "2025-09-03"),  # the path that version does not serve
        (f"data_sources/{dsid}", "2022-06-28"),
    ):
        r = client.post(
            f"/notion/v1/{path}/query", json={}, headers={**bad, "Notion-Version": version}
        )
        assert r.status_code == 401, (path, version)
        assert r.json()["code"] == "unauthorized", (path, version)


def test_notion_data_source_retrieve_is_mounted_only_above_the_cut(client, notion_h):
    """`GET /data_sources/{id}` is gated on the version the way the query pair is: a version older
    than the split mounts no data source route at all, so it answers `invalid_request_url` rather
    than the object. Measured against api.notion.com on 2026-09-17 with an id that exists and is
    not a data source: 2021-05-11 and 2022-06-28 refuse, 2025-09-03 and 2026-03-11 answer
    `object_not_found`, which is the route answering. `GET /databases/{id}` is the control -- it is
    mounted under all seven, so what is refused below the cut is this route and not the request."""
    dsid = synth.notion_data_source_id("nt-tasks-db")
    did = synth.notion_id("nt-tasks-db")
    for version in ("2025-09-03", "2026-03-11"):
        ds = client.get(
            f"/notion/v1/data_sources/{dsid}", headers={**notion_h, "Notion-Version": version}
        )
        assert ds.status_code == 200, version
        body = ds.json()
        assert body["object"] == "data_source" and "Status" in body["properties"], version
    for version in ("2021-05-11", "2022-06-28"):
        h = {**notion_h, "Notion-Version": version}
        gone = client.get(f"/notion/v1/data_sources/{dsid}", headers=h)
        assert gone.status_code == 400, version
        assert gone.json() == {
            "request_id": gone.headers["x-notion-request-id"],
            "object": "error",
            "status": 400,
            "code": "invalid_request_url",
            "message": "Invalid request URL.",
        }, version
        assert client.get(f"/notion/v1/databases/{did}", headers=h).status_code == 200, version


# --- Notion: typed response schema ---------------------------------------------------------


_QUERY_MEMBERS = ["sorts", "filter", "start_cursor", "page_size", "result_type"]


_BODY_ROUTE_MEMBERS = [
    ("/notion/v1/search", ["query", "filter", "sort", "start_cursor", "page_size"]),
    ("/notion/v1/data_sources/{data_source_id}/query", _QUERY_MEMBERS),
    ("/notion/v1/databases/{database_id}/query", _QUERY_MEMBERS),
]


def test_notion_a_body_route_declares_the_members_it_reads(client):
    paths = client.get("/openapi.json").json()["paths"]
    declared = {}
    for path, _ in _BODY_ROUTE_MEMBERS:
        op = paths[path]["post"]
        declared[path] = list(
            op["requestBody"]["content"]["application/json"]["schema"]["properties"]
        )
    assert declared == dict(_BODY_ROUTE_MEMBERS)


def test_notion_every_route_declares_the_version_header_it_enforces(client):
    """A route that requires the header has to declare it: the spec is the whole of what a
    generated client knows, and `backlot mcp` builds its tools off this one while its bridge sends
    no version of its own (see `tests/test_mcp.py`), so an undeclared requirement would hand an
    agent tools it could not call. Declared as the seven versions the route accepts rather than as
    a string, so a generated client is handed the set the route keeps."""
    paths = client.get("/openapi.json").json()["paths"]
    ops = [
        (method, path, op)
        for path, item in paths.items()
        if path.startswith("/notion/v1")
        for method, op in item.items()
    ]
    assert ops, "expected the notion operations in the spec"
    for method, path, op in ops:
        version = [p for p in op.get("parameters", []) if p["name"] == "Notion-Version"]
        assert len(version) == 1, (method, path)
        assert version[0]["in"] == "header" and version[0]["required"] is True, (method, path)
        assert version[0]["schema"] == {
            "type": "string",
            "enum": list(PUBLISHED_VERSIONS),
        }, (method, path)


def test_notion_query_routes_name_the_versions_they_serve(client):
    """The version is the one parameter whose value decides which of the two query routes answers,
    so each says which versions it is the path for rather than repeating the generic sentence --
    a tool description is all an agent has to pick a value from."""
    paths = client.get("/openapi.json").json()["paths"]
    for path, serves, refuses in (
        (
            "/notion/v1/databases/{database_id}/query",
            "versions up to and including 2022-06-28",
            "2025-09-03 and later",
        ),
        (
            "/notion/v1/data_sources/{data_source_id}/query",
            "2025-09-03 and later",
            "versions before it",
        ),
    ):
        params = paths[path]["post"]["parameters"]
        version = next(p for p in params if p["name"] == "Notion-Version")
        assert version["in"] == "header" and version["required"] is True, path
        assert f"serves {serves}" in version["description"], path
        assert refuses in version["description"], path


def test_notion_page_has_typed_response_schema(client):
    from backlot.openapi import build_mcp_spec

    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/notion/v1/pages/{page_id}"]["get"]
    assert op["responses"]["200"]["content"]["application/json"]["schema"] != {}

    page = build_mcp_spec(spec, "notion")["paths"]["/notion/v1/pages/{page_id}"]["get"]
    assert [p["name"] for p in page["parameters"] if p["in"] == "query"] == ["filter_properties"]


def test_notion_responses_unchanged_by_enrichment(client, notion_h):
    res = client.post("/notion/v1/search", json={}, headers=notion_h).json()
    assert res["object"] == "list" and "results" in res
    pages = [r for r in res["results"] if r.get("object") == "page"]
    assert pages, "expected notion pages in search"
    page = client.get(f"/notion/v1/pages/{pages[0]['id']}", headers=notion_h).json()
    for k in ("object", "id", "created_time", "last_edited_time", "properties", "parent", "url"):
        assert k in page, f"notion page missing {k} (fidelity regression)"
    dbs = [r for r in res["results"] if r.get("object") == "database"]
    if dbs:  # version-dependent database shape must survive both header values
        did = dbs[0]["id"]
        legacy = client.get(
            f"/notion/v1/databases/{did}", headers={**notion_h, "Notion-Version": "2022-06-28"}
        ).json()
        default = client.get(
            f"/notion/v1/databases/{did}", headers={**notion_h, "Notion-Version": "2025-09-03"}
        ).json()
        assert "properties" in legacy and "data_sources" in default


# --- Notion ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def notion_conn(tmp_path_factory):
    """A read-only connection to a page with a comment, a database and one row of it."""
    s = tiny_corpus(
        tmp_path_factory.mktemp("notion_conn"),
        [
            {
                "source_type": "notion",
                "doc_id": "nf-page",
                "teamspace": "eng",
                "title": "Runbook",
                "content": "# On-call\n\nRoll back and page.",
                "author_email": "ava@acme.com",
                "visibility": "public",
                "icon": "📟",
                "comments": [{"content": "add rate-limiter step", "author_email": "bob@acme.com"}],
            },
            {
                "source_type": "notion",
                "doc_id": "nf-db",
                "subtype": "database",
                "teamspace": "eng",
                "title": "Tasks",
                "content": "Tracker",
                "author_email": "ava@acme.com",
                "visibility": "public",
                "properties": {"Status": {"type": "select"}},
            },
            {
                "source_type": "notion",
                "doc_id": "nf-row",
                "parent": "nf-db",
                "teamspace": "eng",
                "title": "Fix bug",
                "content": "body",
                "author_email": "bob@acme.com",
                "visibility": "public",
                "properties": {"Status": "In Progress"},
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    yield conn
    conn.close()


def test_notion_page_shape(notion_conn):
    from backlot.routers.notion import _page_obj

    conn = notion_conn
    obj = _page_obj(conn, store.get_document(conn, "notion", served_id("notion", "nf-page")))
    assert obj["object"] == "page"
    assert obj["id"] == synth.notion_id("nf-page")
    assert obj["created_by"]["object"] == "user"
    assert obj["parent"] == {"type": "workspace", "workspace": True}
    assert obj["properties"]["title"]["type"] == "title"
    assert obj["properties"]["title"]["title"][0]["plain_text"] == "Runbook"
    assert obj["icon"] == {"type": "emoji", "emoji": "📟"}
    assert obj["url"] == "https://app.notion.com/p/" + obj["id"].replace("-", "")
    # a database row exposes its property values + a database_id parent
    row = _page_obj(conn, store.get_document(conn, "notion", served_id("notion", "nf-row")))
    assert row["parent"]["type"] == "database_id"
    # ...and it is the database's OWN served id, which `parent_id` already holds. Hashing
    # that column again named a database nothing serves, so every row in every database
    # advertised a parent that 404s.
    assert row["parent"]["database_id"] == served_id("notion", "nf-db")
    assert row["properties"]["Status"]["select"]["name"] == "In Progress"


def test_notion_database_and_data_source_shape(notion_conn):
    from backlot.routers.notion import _data_source_obj, _database_obj

    conn = notion_conn
    dbrow = store.get_document(conn, "notion", served_id("notion", "nf-db"))
    new = _database_obj(conn, dbrow, "2025-09-03")
    assert new["object"] == "database"
    assert new["data_sources"][0]["id"] == synth.notion_data_source_id("nf-db")
    assert "properties" not in new
    legacy = _database_obj(conn, dbrow, "2022-06-28")
    assert "data_sources" not in legacy
    assert legacy["properties"]["Status"]["type"] == "select"
    ds = _data_source_obj(conn, dbrow)
    assert ds["object"] == "data_source" and ds["properties"]["title"]["type"] == "title"


def test_notion_user_and_block_shape(notion_conn):
    from backlot.routers.notion import _block_child, _user_obj

    conn = notion_conn
    u = _user_obj(conn, "ava@acme.com")
    assert u["object"] == "user" and u["type"] == "person"
    assert list(u["person"]) == ["email", "email_verified"]
    assert u["person"]["email"] == "ava@acme.com" and u["person"]["email_verified"] is True
    assert u["id"] == synth.notion_user_id("ava@acme.com")
    blocks = synth.notion_blocks("nf-page", "# On-call\n\nRoll back and page.")
    b = blocks[0]
    assert b["object"] == "block" and b["type"] == "heading_1"
    assert b["heading_1"]["rich_text"][0]["plain_text"] == "On-call"
    page = store.get_document(conn, "notion", served_id("notion", "nf-page"))
    served = [
        _block_child(conn, page, x)
        for x in synth.notion_blocks("nf-page", "## a\n### b\n- c\n1. d")
    ]
    assert [(x["type"], list(x[x["type"]].items())) for x in served] == [
        (kind, [("rich_text", synth.notion_rich_text(text)), *extra, ("color", "default")])
        for kind, text, extra in [
            ("heading_2", "a", [("is_toggleable", False)]),
            ("heading_3", "b", [("is_toggleable", False)]),
            ("bulleted_list_item", "c", []),
            ("numbered_list_item", "d", []),
        ]
    ]


def test_page_block_is_read_by_its_id(client, admin_h, tokens):
    """Each block `blocks/{page}/children` lists is, read by its id, the block the list holds, and
    lists no children (see `_page_block`). A block of a page a person cannot see is the 404 of a
    uuid that names nothing, where the page's owner reads it."""
    empty = [("object", "list"), ("results", []), ("next_cursor", None), ("has_more", False)]
    empty += [("type", "block"), ("block", {})]
    hidden = synth.notion_block_id(_SECRET, 0)
    answered, wanted = {}, {}
    for version in ("2022-06-28", "2025-09-03", "2026-03-11"):
        h = {**admin_h, "Notion-Version": version}
        listed = client.get(f"/notion/v1/blocks/{_RUNBOOK}/children", headers=h).json()["results"]
        assert listed, version
        for block in listed:
            one = client.get(f"/notion/v1/blocks/{block['id']}", headers=h)
            children = client.get(f"/notion/v1/blocks/{block['id']}/children", headers=h)
            answered[version, block["id"]] = [
                (r.status_code, list(r.json().items())[:-1]) for r in (one, children)
            ]
            wanted[version, block["id"]] = [(200, list(block.items())), (200, empty)]
        for who, status in (("ava@acme.com", 404), ("hana@acme.com", 200)):
            person = {"Authorization": f"Bearer {tokens[who]}", "Notion-Version": version}
            answered[version, who] = [
                client.get(f"/notion/v1/blocks/{hidden}{tail}", headers=person).status_code
                for tail in ("", "/children")
            ]
            wanted[version, who] = [status, status]
    assert answered == wanted


@pytest.mark.parametrize("version", ["2022-06-28", "2025-09-03"])
def test_database_blocks_have_no_children(client, admin_h, version):
    """A database's block has no children and lists none, beside a page that has both (see
    `get_block_children`)."""
    h = {**admin_h, "Notion-Version": version}
    bid = synth.notion_id("nt-tasks-db")
    block = client.get(f"/notion/v1/blocks/{bid}", headers=h)
    assert block.status_code == 200
    assert block.json()["type"] == "child_database"
    assert block.json()["has_children"] is False
    children = client.get(f"/notion/v1/blocks/{bid}/children", headers=h)
    assert children.status_code == 200
    assert children.json()["results"] == []
    assert children.json()["next_cursor"] is None
    assert children.json()["has_more"] is False
    pid = synth.notion_id("nt-runbook")
    assert client.get(f"/notion/v1/blocks/{pid}", headers=h).json()["has_children"] is True
    assert client.get(f"/notion/v1/blocks/{pid}/children", headers=h).json()["results"]


# --- the members real serves ----------------------------------------------------
# The measurements are recorded, with their date, in backlot/routers/notion.py: the partial user
# on `_partial_user`, the version-typed parent on `_parent_field`, each object's members and their
# order on the function that renders it, the URL on `_object_url` and the 200's request id on
# `_answer`.

_PAGE_MEMBERS = [
    "object",
    "id",
    "created_time",
    "last_edited_time",
    "created_by",
    "last_edited_by",
    "cover",
    "icon",
    "parent",
    "in_trash",
    "is_archived",
    "is_locked",
    "properties",
    "url",
    "public_url",
    "archived",
]
_BLOCK_MEMBERS = [
    "object",
    "id",
    "parent",
    "created_time",
    "last_edited_time",
    "created_by",
    "last_edited_by",
    "has_children",
    "in_trash",
    "type",
    "<type>",
    "archived",
]
_DATABASE_MEMBERS = {
    "2025-09-03": [
        "object",
        "id",
        "title",
        "description",
        "parent",
        "is_inline",
        "database_type",
        "in_trash",
        "is_locked",
        "created_time",
        "last_edited_time",
        "data_sources",
        "icon",
        "cover",
        "url",
        "public_url",
        "archived",
    ],
    "2022-06-28": [
        "object",
        "id",
        "cover",
        "icon",
        "created_time",
        "created_by",
        "last_edited_by",
        "last_edited_time",
        "title",
        "description",
        "is_inline",
        "database_type",
        "properties",
        "parent",
        "url",
        "public_url",
        "in_trash",
        "archived",
    ],
}
_DATA_SOURCE_MEMBERS = [
    *_DATABASE_MEMBERS["2022-06-28"][:14],
    "database_parent",
    *_DATABASE_MEMBERS["2022-06-28"][14:],
]
_RUNBOOK_ID = synth.notion_id("nt-runbook")
_ROW_ID = synth.notion_id("nt-task-1")
_TASKS_DB = synth.notion_id("nt-tasks-db")
_TASKS_DS = synth.notion_data_source_id("nt-tasks-db")

_PERSON_MEMBERS = ["object", "id", "name", "avatar_url", "type", "person"]
_COMMENT_MEMBERS = [
    "object",
    "id",
    "parent",
    "discussion_id",
    "created_time",
    "last_edited_time",
    "created_by",
    "rich_text",
    "display_name",
    "original_content_deleted",
    "has_pending_attachments",
]

_MEMBER_ROWS = [
    # label, method, path, version, the object read off the body, real's members in real's order;
    # the admin token calls each but the last, which a person's token calls
    ("page", "GET", f"pages/{_RUNBOOK_ID}", "2025-09-03", None, _PAGE_MEMBERS),
    ("page 2022", "GET", f"pages/{_RUNBOOK_ID}", "2022-06-28", None, _PAGE_MEMBERS),
    ("row", "GET", f"pages/{_ROW_ID}", "2025-09-03", None, _PAGE_MEMBERS),
    ("searched page", "POST", "search", "2025-09-03", "results", _PAGE_MEMBERS),
    (
        "queried row",
        "POST",
        f"data_sources/{_TASKS_DS}/query",
        "2025-09-03",
        "results",
        _PAGE_MEMBERS,
    ),
    ("page's block", "GET", f"blocks/{_RUNBOOK_ID}", "2025-09-03", None, _BLOCK_MEMBERS),
    ("row's block 2022", "GET", f"blocks/{_ROW_ID}", "2022-06-28", None, _BLOCK_MEMBERS),
    (
        "child block",
        "GET",
        f"blocks/{_RUNBOOK_ID}/children",
        "2025-09-03",
        "results",
        _BLOCK_MEMBERS,
    ),
    (
        "database",
        "GET",
        f"databases/{_TASKS_DB}",
        "2025-09-03",
        None,
        _DATABASE_MEMBERS["2025-09-03"],
    ),
    (
        "database 2022",
        "GET",
        f"databases/{_TASKS_DB}",
        "2022-06-28",
        None,
        _DATABASE_MEMBERS["2022-06-28"],
    ),
    ("data source", "GET", f"data_sources/{_TASKS_DS}", "2025-09-03", None, _DATA_SOURCE_MEMBERS),
    (
        "bot",
        "GET",
        "users/me",
        "2025-09-03",
        None,
        ["object", "id", "name", "avatar_url", "type", "bot"],
    ),
    (
        "person",
        "GET",
        f"users/{synth.notion_user_id('ava@acme.com')}",
        "2025-09-03",
        None,
        _PERSON_MEMBERS,
    ),
    ("listed person", "GET", "users", "2025-09-03", "results", _PERSON_MEMBERS),
    (
        "comment 2022",
        "GET",
        f"comments?block_id={_RUNBOOK_ID}",
        "2022-06-28",
        "results",
        _COMMENT_MEMBERS,
    ),
    (
        "comment",
        "GET",
        f"comments?block_id={_RUNBOOK_ID}",
        "2025-09-03",
        "results",
        _COMMENT_MEMBERS,
    ),
    (
        "comment 2026",
        "GET",
        f"comments?block_id={_RUNBOOK_ID}",
        "2026-03-11",
        "results",
        _COMMENT_MEMBERS,
    ),
    ("me as a person", "GET", "users/me", "2025-09-03", None, _PERSON_MEMBERS),
]


def test_notion_an_object_carries_reals_members_in_reals_order(client, admin_h, tokens_yaml):
    rows = [
        *_MEMBER_ROWS,
        ("database's block", "GET", f"blocks/{_TASKS_DB}", "2025-09-03", None, _BLOCK_MEMBERS),
        ("row's block", "GET", f"blocks/{_ROW_ID}", "2025-09-03", None, _BLOCK_MEMBERS),
    ]
    rows += [
        (
            label + " 2026",
            method,
            path,
            "2026-03-11",
            listed,
            [member for member in members if member != "archived"],
        )
        for label, method, path, version, listed, members in rows
        if version == "2025-09-03" and "archived" in members
    ]
    answered, wanted = {}, {}
    for label, method, path, version, listed, members in rows:
        h = {**admin_h, "Notion-Version": version}
        if label == "me as a person":
            h["Authorization"] = f"Bearer {tok(tokens_yaml, 'bob@acme.com')}"
        body = {"filter": {"property": "object", "value": "page"}} if path == "search" else {}
        r = client.request(
            method, f"/notion/v1/{path}", headers=h, json=body if method == "POST" else None
        )
        got = r.json()[listed][0] if listed else r.json()
        expected = [got.get("type") if m == "<type>" else m for m in members]
        falses = ("in_trash", "archived", "original_content_deleted", "has_pending_attachments")
        flags = {key: False for key in falses if key in members}
        answered[label] = (r.status_code, list(got), {key: got.get(key) for key in flags})
        wanted[label] = (200, expected if listed else [*expected, "request_id"], flags)
    assert answered == wanted


_PARENT_RECORDS = [
    {
        "source_type": "notion",
        "doc_id": "nf-parent",
        "title": "Parent",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-03-01T08:15:42Z",
        "updated": "2026-03-02T09:30:17Z",
        "comments": [
            {
                "content": "Looks good.",
                "author_email": "ava@acme.com",
                "created_ts": "2026-03-02T10:20:33Z",
            }
        ],
    },
    {
        "source_type": "notion",
        "doc_id": "nf-child",
        "parent": "nf-parent",
        "title": "Child",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "nf-db",
        "subtype": "database",
        "title": "Tasks",
        "content": "Tracker",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "properties": {"Status": {"type": "select"}},
        "created": "2026-03-03T10:00:51Z",
        "updated": "2026-03-04T11:45:09Z",
    },
    {
        "source_type": "notion",
        "doc_id": "nf-row",
        "parent": "nf-db",
        "title": "Fix bug",
        "content": "body",
        "author_email": "bob@acme.com",
        "visibility": "public",
        "properties": {"Status": "Open"},
    },
]


@pytest.fixture(scope="module")
def parent_corpus(tmp_path_factory):
    """`_PARENT_RECORDS` built."""
    return tiny_corpus(tmp_path_factory.mktemp("parent_corpus"), _PARENT_RECORDS)


_PARENT_ROWS = [
    # label, the record, version, its parent on the page and on its block alike
    ("page under a page", "nf-child", "2025-09-03", {"type": "page_id", "page_id": "nf-parent"}),
    (
        "page under a page 2022",
        "nf-child",
        "2022-06-28",
        {"type": "page_id", "page_id": "nf-parent"},
    ),
    (
        "row",
        "nf-row",
        "2025-09-03",
        {"type": "data_source_id", "data_source_id": "ds:nf-db", "database_id": "nf-db"},
    ),
    ("row 2022", "nf-row", "2022-06-28", {"type": "database_id", "database_id": "nf-db"}),
    ("top-level page", "nf-parent", "2025-09-03", {"type": "workspace", "workspace": True}),
]


def test_notion_a_page_and_its_block_name_the_parent_the_version_reads(parent_corpus):
    def served(value):
        if value.startswith("ds:"):
            return synth.notion_data_source_id(value[3:])
        return served_id("notion", value)

    settings = parent_corpus
    with client_for(settings) as client:
        for label, doc, version, parent in _PARENT_ROWS:
            h = {"Authorization": f"Bearer {settings.admin_token}", "Notion-Version": version}
            expected = {k: served(v) if k.endswith("_id") else v for k, v in parent.items()}
            for route in ("pages", "blocks"):
                got = client.get(f"/notion/v1/{route}/{served_id('notion', doc)}", headers=h)
                assert got.json()["parent"] == expected, (label, route)


def test_notion_an_author_is_the_partial_user(client, notion_h):
    ava = {"object": "user", "id": synth.notion_user_id("ava@acme.com")}
    bob = {"object": "user", "id": synth.notion_user_id("bob@acme.com")}
    legacy = {**notion_h, "Notion-Version": "2022-06-28"}
    answers = [
        (ava, client.get(f"/notion/v1/pages/{_RUNBOOK_ID}", headers=notion_h).json()),
        (bob, client.get(f"/notion/v1/pages/{_ROW_ID}", headers=notion_h).json()),
        (ava, client.get(f"/notion/v1/blocks/{_RUNBOOK_ID}", headers=notion_h).json()),
        (
            ava,
            client.get(f"/notion/v1/blocks/{_RUNBOOK_ID}/children", headers=notion_h).json()[
                "results"
            ][0],
        ),
        (ava, client.get(f"/notion/v1/databases/{_TASKS_DB}", headers=legacy).json()),
        (ava, client.get(f"/notion/v1/data_sources/{_TASKS_DS}", headers=notion_h).json()),
    ]
    for author, obj in answers:
        assert obj["created_by"] == author and obj["last_edited_by"] == author, obj["object"]
    comment = client.get(
        "/notion/v1/comments", params={"block_id": _RUNBOOK_ID}, headers=notion_h
    ).json()["results"][0]
    name = client.get(f"/notion/v1/users/{bob['id']}", headers=notion_h).json()["name"]
    assert comment["created_by"] == bob
    assert comment["display_name"] == {"type": "user", "resolved_name": name}


def test_notion_url_is_the_app_host_and_a_data_source_names_its_databases(client, notion_h):
    def url(served):
        return "https://app.notion.com/p/" + served.replace("-", "")

    page = client.get(f"/notion/v1/pages/{_RUNBOOK_ID}", headers=notion_h).json()
    database = client.get(f"/notion/v1/databases/{_TASKS_DB}", headers=notion_h).json()
    source = client.get(f"/notion/v1/data_sources/{_TASKS_DS}", headers=notion_h).json()
    assert page["url"] == url(_RUNBOOK_ID)
    assert database["url"] == url(_TASKS_DB)
    assert source["url"] == url(_TASKS_DB)
    assert source["parent"] == {"type": "database_id", "database_id": _TASKS_DB}
    assert (
        source["database_parent"] == database["parent"] == {"type": "workspace", "workspace": True}
    )


def test_notion_timestamps_follow_the_minute_and_the_database_its_version(parent_corpus):
    """`_PARENT_RECORDS` dates its page, its comment and its database to the second, so the minute
    and the second differ."""
    minute = ("2026-03-03T10:00:00.000Z", "2026-03-04T11:45:00.000Z")
    offset = ("2026-03-03T10:00:51.000+00:00", "2026-03-04T11:45:09.000+00:00")
    database = {
        "2021-05-11": minute,
        "2021-05-13": minute,
        "2021-08-16": minute,
        "2022-02-22": minute,
        "2022-06-28": minute,
        "2025-09-03": offset,
        "2026-03-11": offset,
    }
    settings = parent_corpus
    with client_for(settings) as client:
        h = {"Authorization": f"Bearer {settings.admin_token}", "Notion-Version": "2025-09-03"}
        page = served_id("notion", "nf-parent")
        answers = [
            client.get(f"/notion/v1/pages/{page}", headers=h).json(),
            client.get(f"/notion/v1/blocks/{page}", headers=h).json(),
            client.get(f"/notion/v1/blocks/{page}/children", headers=h).json()["results"][0],
        ]
        for obj in answers:
            assert obj["created_time"] == "2026-03-01T08:15:00.000Z", obj["object"]
            assert obj["last_edited_time"] == "2026-03-02T09:30:00.000Z", obj["object"]
        listed = client.get("/notion/v1/comments", params={"block_id": page}, headers=h).json()
        (comment,) = listed["results"]
        assert (comment["created_time"], comment["last_edited_time"]) == (
            "2026-03-02T10:20:00.000Z",
            "2026-03-02T10:20:00.000Z",
        )
        source = client.get(
            f"/notion/v1/data_sources/{synth.notion_data_source_id('nf-db')}", headers=h
        ).json()
        assert (source["created_time"], source["last_edited_time"]) == minute
        db = served_id("notion", "nf-db")
        for version, times in database.items():
            got = client.get(
                f"/notion/v1/databases/{db}", headers={**h, "Notion-Version": version}
            ).json()
            assert (got["created_time"], got["last_edited_time"]) == times, version


def test_notion_search_and_query_trailers_follow_the_version(client, admin_h):
    def post(h, path="/notion/v1/search", body=None):
        return client.post(path, json=body or {}, headers=h).json()

    new = post({**admin_h, "Notion-Version": "2025-09-03"})
    assert new["type"] == "page_or_data_source" and "page_or_data_source" in new
    old = post({**admin_h, "Notion-Version": "2022-06-28"})
    assert old["type"] == "page_or_database" and "page_or_database" in old
    dsid = synth.notion_data_source_id("nt-tasks-db")
    new_rows = post(
        {**admin_h, "Notion-Version": "2025-09-03"}, f"/notion/v1/data_sources/{dsid}/query"
    )
    assert new_rows["type"] == "page_or_data_source" and "page_or_data_source" in new_rows
    dbid = synth.notion_id("nt-tasks-db")
    old_rows = post(
        {**admin_h, "Notion-Version": "2022-06-28"}, f"/notion/v1/databases/{dbid}/query"
    )
    assert old_rows["type"] == "page_or_database" and "page_or_database" in old_rows


def test_notion_bot_names_its_workspace(client, notion_h):
    import uuid

    bot = client.get("/notion/v1/users/me", headers=notion_h).json()["bot"]
    assert list(bot) == ["owner", "workspace_name", "workspace_id", "workspace_limits"]
    assert uuid.UUID(bot["workspace_id"]).version == 4
    assert bot["workspace_limits"] == {"max_file_upload_size_in_bytes": 5242880}


# --- what a request carries, ahead of what it asks for -----------------------------------------
#
# Each row is api.notion.com's answer to the request under 2025-09-03 (and 2022-06-28 for the
# database query): status, then the message of a refusal, or the members a body Express refuses
# carries, or None for a 200. `{page}`, `{ds}`, `{db}` and `{user}` are a page, the
# data source, its database and a user the corpus serves, and `{rand}` a uuid naming nothing.

_RAND = "11111111-2222-4333-8444-555555555555"
_FIX = "query failed validation. Fix one:\n"
_BODY_FIX = "body failed validation. Fix one:\n"


def _absent(where: str, key: str, value: str) -> str:
    return f"{where} failed validation: {where}.{key} should be not present, instead was `{value}`."


def _foo(value: str) -> str:
    return _absent("query", "foo", value)


_CONFLICT = 'Conflicting values for "{}" in query parameters.'
_OBJECT = 'The value of "{}" in query parameters must be a string, number, or boolean.'
_NOT_A_NUMBER = (
    "query failed validation: query.page_size should be a number or `undefined`, instead was "
)
_NOT_A_CURSOR = (
    "query failed validation: query.start_cursor should be a string or `undefined`, instead was "
)
_NOT_A_UUID_CURSOR = "query failed validation: query.start_cursor should be a valid uuid or `undefined`, instead was "
_INVALID = "The start_cursor provided is invalid: "
_NOT_A_LIST = (
    'The value of "filter_properties" in query parameters must be a string or list of strings'
)
_UNKNOWN_API = {
    "isNotionError": False,
    "name": "UnknownApiError",
    "message": "Something went wrong.",
}
_TOO_LARGE = {
    "isNotionError": False,
    "name": "PayloadTooLargeError",
    "message": "Request body too large.",
    "code": 413,
}
_INVALID_JSON = "Error parsing JSON body."
_UNDECODABLE = "Failed to decode url."
_BAD_URL = "Invalid request URL."
_NO_TOKEN = {"Authorization": None}
_JSON = {"Content-Type": "application/json"}
_LONE_HIGH = chr(0xD83D)
_EMOJI = "%F0%9F%98%80"

#: What a data source query's filter is refused with when it names none of the filter types: the
#: lines, at the top or inside a compound, in the order real listed them.
_FILTER_TYPES = [
    "title",
    "rich_text",
    "number",
    "checkbox",
    "select",
    "multi_select",
    "status",
    "date",
    "people",
    "files",
    "url",
    "email",
    "phone_number",
    "relation",
    "created_by",
    "created_time",
    "last_edited_by",
    "last_edited_time",
    "formula",
    "unique_id",
    "rollup",
    "verification",
]


def _defined(where: str, keys: list[str]) -> str:
    return _BODY_FIX + "\n".join(
        f"{where}.{k} should be defined, instead was `undefined`." for k in keys
    )


_TOP = ["or", "and", *_FILTER_TYPES]
_INSIDE = [*_FILTER_TYPES, "or", "and"]
_TIMESTAMP_INSIDE = [
    *(("property" if k == "created_time" else k) for k in _FILTER_TYPES),
    "timestamp",
    "or",
    "and",
]
_Q = "/data_sources/{ds}/query"

# label, method, path under /notion/v1 (or `/notion`, the root itself), query string, what the
# body is (a dict sent as JSON, bytes or a str sent as they stand, None for no body), headers
# beyond the token and the version (None drops one; a list of pairs to send one twice), each sent
# byte for byte, status, and what is expected; a 404's words are their own gap, so a 404 row
# names only its status
_REQUEST_ROWS = [
    # the query string as `qs` parses it, and each value as the validator coerces it
    ("unknown key", "GET", "/users", "foo=1", None, {}, 400, _foo("1")),
    ("a string", "GET", "/users", "foo=abc", None, {}, 400, _foo('"abc"')),
    ("empty", "GET", "/users", "foo=", None, {}, 400, _foo("0")),
    ("no equals", "GET", "/users", "foo", None, {}, 400, _foo("0")),
    ("a space", "GET", "/users", "foo=%20", None, {}, 400, _foo("0")),
    ("zero-padded", "GET", "/users", "foo=01", None, {}, 400, _foo("1")),
    ("a point zero", "GET", "/users", "foo=1.0", None, {}, 400, _foo("1")),
    ("a fraction", "GET", "/users", "foo=1.5", None, {}, 400, _foo('"1.5"')),
    ("a fraction alone", "GET", "/users", "foo=.5", None, {}, 400, _foo('".5"')),
    ("TRUE", "GET", "/users", "foo=TRUE", None, {}, 400, _foo("true")),
    ("False", "GET", "/users", "foo=False", None, {}, 400, _foo("false")),
    ("true after a space", "GET", "/users", "foo=%20true", None, {}, 400, _foo('" true"')),
    ("null", "GET", "/users", "foo=null", None, {}, 400, _foo('"null"')),
    ("1e21", "GET", "/users", "foo=1e21", None, {}, 400, _foo("1e+21")),
    ("1e20", "GET", "/users", "foo=1e20", None, {}, 400, _foo("100000000000000000000")),
    ("1e-7", "GET", "/users", "foo=1e-7", None, {}, 400, _foo('"1e-7"')),
    ("1e400", "GET", "/users", "foo=1e400", None, {}, 400, _foo('"1e400"')),
    ("Infinity", "GET", "/users", "foo=Infinity", None, {}, 400, _foo('"Infinity"')),
    ("hexadecimal", "GET", "/users", "foo=0x10", None, {}, 400, _foo("16")),
    ("signed hexadecimal", "GET", "/users", "foo=-0x10", None, {}, 400, _foo('"-0x10"')),
    ("binary", "GET", "/users", "foo=0b11", None, {}, 400, _foo("3")),
    ("a hexadecimal prefix alone", "GET", "/users", "foo=0x", None, {}, 400, _foo('"0x"')),
    ("a hexadecimal prefix and no digit", "GET", "/users", "foo=0xg", None, {}, 400, _foo('"0xg"')),
    ("hexadecimal in upper case", "GET", "/users", "foo=0xFF", None, {}, 400, _foo("255")),
    (
        "hexadecimal under an upper-case prefix",
        "GET",
        "/users",
        "foo=0XfF",
        None,
        {},
        400,
        _foo("255"),
    ),
    ("octal", "GET", "/users", "foo=0o17", None, {}, 400, _foo("15")),
    ("octal under an upper-case prefix", "GET", "/users", "foo=0O17", None, {}, 400, _foo("15")),
    ("octal with an 8", "GET", "/users", "foo=0o8", None, {}, 400, _foo('"0o8"')),
    ("binary under an upper-case prefix", "GET", "/users", "foo=0B11", None, {}, 400, _foo("3")),
    ("binary with a 2", "GET", "/users", "foo=0b2", None, {}, 400, _foo('"0b2"')),
    ("hexadecimal after a space", "GET", "/users", "foo=%200x10", None, {}, 400, _foo("16")),
    ("hexadecimal before a space", "GET", "/users", "foo=0x10%20", None, {}, 400, _foo("16")),
    (
        "hexadecimal with a space inside",
        "GET",
        "/users",
        "foo=0x%2010",
        None,
        {},
        400,
        _foo('"0x 10"'),
    ),
    (
        "hexadecimal with an underscore",
        "GET",
        "/users",
        "foo=0x1_0",
        None,
        {},
        400,
        _foo('"0x1_0"'),
    ),
    (
        "a hexadecimal past every double",
        "GET",
        "/users",
        "foo=0x" + "f" * 260,
        None,
        {},
        400,
        _foo('"0x' + "f" * 52 + "..."),
    ),
    (
        "a hexadecimal below the largest double",
        "GET",
        "/users",
        "foo=0x" + "f" * 255,
        None,
        {},
        400,
        _foo("1.1235582092889474e+307"),
    ),
    ("an underscore", "GET", "/users", "foo=1_0", None, {}, 400, _foo('"1_0"')),
    ("minus zero", "GET", "/users", "foo=-0", None, {}, 400, _foo("0")),
    ("a plus, read as a space", "GET", "/users", "foo=+1", None, {}, 400, _foo("1")),
    ("an escaped plus", "GET", "/users", "foo=%2B.5", None, {}, 400, _foo('"+.5"')),
    (
        "past 2**53",
        "GET",
        "/users",
        "foo=9007199254740993",
        None,
        {},
        400,
        _foo("9007199254740992"),
    ),
    (
        "thirty digits",
        "GET",
        "/users",
        "foo=123456789012345678901234567890",
        None,
        {},
        400,
        _foo("1.2345678901234568e+29"),
    ),
    ("a no-break space trimmed", "GET", "/users", "foo=%C2%A01", None, {}, 400, _foo("1")),
    ("U+0085 kept", "GET", "/users", "foo=%C2%851", None, {}, 400, _foo('"' + chr(0x85) + '1"')),
    ("U+001C kept", "GET", "/users", "foo=%1C1", None, {}, 400, _foo('"\\u001c1"')),
    *[
        (f"U+{cp:04X} trimmed", "GET", "/users", f"foo={quote(chr(cp))}1", None, {}, 400, _foo("1"))
        for cp in (
            0x09,
            0x0B,
            0x0C,
            0x0D,
            0x1680,
            0x2000,
            0x2003,
            0x200A,
            0x2028,
            0x2029,
            0x202F,
            0x205F,
            0x3000,
            0xFEFF,
        )
    ],
    ("a line feed after, trimmed", "GET", "/users", "foo=1%0A", None, {}, 400, _foo("1")),
    ("a carriage return after, trimmed", "GET", "/users", "foo=1%0D", None, {}, 400, _foo("1")),
    (
        "U+200B kept",
        "GET",
        "/users",
        "foo=1%E2%80%8B",
        None,
        {},
        400,
        _foo('"1' + chr(0x200B) + '"'),
    ),
    (
        "U+2060 kept",
        "GET",
        "/users",
        "foo=%E2%81%A01",
        None,
        {},
        400,
        _foo('"' + chr(0x2060) + '1"'),
    ),
    ("a quote", "GET", "/users", "foo=x%22y", None, {}, 400, _foo('"x\\"y"')),
    ("a bad escape", "GET", "/users", "foo=%ZZ", None, {}, 400, _foo('"%ZZ"')),
    (
        "a bad escape, then a good one",
        "GET",
        "/users",
        "foo=%zz%41",
        None,
        {},
        400,
        _foo('"%zz%41"'),
    ),
    (
        "a good escape, then a bad one",
        "GET",
        "/users",
        "foo=%41%zz",
        None,
        {},
        400,
        _foo('"%41%zz"'),
    ),
    ("an escape", "GET", "/users", "foo=%41", None, {}, 400, _foo('"A"')),
    ("an escape that is not UTF-8", "GET", "/users", "foo=%FF", None, {}, 400, _foo('"%FF"')),
    ("54 x, cut", "GET", "/users", "foo=" + "x" * 54, None, {}, 400, _foo('"' + "x" * 54 + "...")),
    (
        "53 x and U+1F600, cut inside it",
        "GET",
        "/users",
        "foo=" + "x" * 53 + _EMOJI,
        None,
        {},
        400,
        _foo('"' + "x" * 53 + _LONE_HIGH + "..."),
    ),
    (
        "52 x and U+1F600, cut after it",
        "GET",
        "/users",
        "foo=" + "x" * 52 + _EMOJI,
        None,
        {},
        400,
        _foo('"' + "x" * 52 + chr(0x1F600) + "..."),
    ),
    (
        "two unknown keys",
        "GET",
        "/users",
        "bar=2&foo=1",
        None,
        {},
        400,
        _FIX
        + "query.bar should be not present, instead was `2`.\nquery.foo should be not present, instead was `1`.",
    ),
    (
        "a key in another case",
        "GET",
        "/users",
        "foo=1&FOO=2",
        None,
        {},
        400,
        _FIX
        + "query.foo should be not present, instead was `1`.\nquery.FOO should be not present, instead was `2`.",
    ),
    (
        "a long key, whole",
        "GET",
        "/users",
        "k" * 70 + "=1",
        None,
        {},
        400,
        _absent("query", "k" * 70, "1"),
    ),
    ("repeated", "GET", "/users", "foo=1&foo=1", None, {}, 400, _CONFLICT.format("foo")),
    ("[]", "GET", "/users", "foo[]=1", None, {}, 400, _CONFLICT.format("foo")),
    ("[20]", "GET", "/users", "foo[20]=1", None, {}, 400, _CONFLICT.format("foo")),
    ("[21]", "GET", "/users", "foo[21]=1", None, {}, 400, _OBJECT.format("foo")),
    ("[-1]", "GET", "/users", "foo[-1]=1", None, {}, 400, _OBJECT.format("foo")),
    ("[a]", "GET", "/users", "foo[a]=1", None, {}, 400, _OBJECT.format("foo")),
    (
        "an equals sign inside the bracket",
        "GET",
        "/users",
        "foo[a=b]=1",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    ("a closing bracket after", "GET", "/users", "foo[a]]=1", None, {}, 400, _OBJECT.format("foo")),
    (
        "a bracket inside a bracket",
        "GET",
        "/users",
        "foo[a[b]]=1",
        None,
        {},
        400,
        _OBJECT.format("foo[a"),
    ),
    ("[01]", "GET", "/users", "foo[01]=1", None, {}, 400, _OBJECT.format("foo")),
    ("[00]", "GET", "/users", "foo[00]=1", None, {}, 400, _OBJECT.format("foo")),
    ("a superscript digit", "GET", "/users", "foo[%C2%B2]=1", None, {}, 400, _OBJECT.format("foo")),
    (
        "an Arabic-Indic digit",
        "GET",
        "/users",
        "foo[%D9%A3]=1",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    ("a value, then []", "GET", "/users", "foo=1&foo[]=2", None, {}, 400, _CONFLICT.format("foo")),
    ("[], then a value", "GET", "/users", "foo[]=1&foo=2", None, {}, 400, _CONFLICT.format("foo")),
    ("[] twice", "GET", "/users", "foo[]=1&foo[]=2", None, {}, 400, _CONFLICT.format("foo")),
    (
        "[0], then a value",
        "GET",
        "/users",
        "foo[0]=1&foo=2",
        None,
        {},
        400,
        _CONFLICT.format("foo"),
    ),
    ("[a], then []", "GET", "/users", "foo[a]=1&foo[]=2", None, {}, 400, _OBJECT.format("foo")),
    ("two objects", "GET", "/users", "foo[a]=1&foo[b]=2", None, {}, 400, _OBJECT.format("foo")),
    ("an empty part", "GET", "/users", "&&foo=1", None, {}, 400, _foo("1")),
    ("escaped []", "GET", "/users", "foo%5B%5D=1", None, {}, 400, _CONFLICT.format("foo")),
    ("an open bracket", "GET", "/users", "foo[=1", None, {}, 400, _absent("query", "foo[", "1")),
    (
        "a key that is a bracket",
        "GET",
        "/users",
        "[a]=1",
        None,
        {},
        400,
        _absent("query", "a", "1"),
    ),
    ("a key that is []", "GET", "/users", "[]=1", None, {}, 400, _absent("query", "0", "1")),
    ("no key", "GET", "/users", "=1", None, {}, 200, None),
    (
        "a value then an object",
        "GET",
        "/users",
        "foo=1&foo[a]=2",
        None,
        {},
        400,
        _CONFLICT.format("foo"),
    ),
    (
        "an object then a value",
        "GET",
        "/users",
        "foo[a]=2&foo=1",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    (
        "a list then an object",
        "GET",
        "/users",
        "foo[]=1&foo[a]=2",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    (
        "the first key's shape",
        "GET",
        "/users",
        "bar[a]=1&foo=1&foo=2",
        None,
        {},
        400,
        _OBJECT.format("bar"),
    ),
    (
        "the first key's shape, the other way",
        "GET",
        "/users",
        "foo=1&foo=2&bar[a]=1",
        None,
        {},
        400,
        _CONFLICT.format("foo"),
    ),
    (
        "a shape ahead of a member",
        "GET",
        "/users",
        "foo[a]=1&page_size=abc",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    # `users`
    (
        "page size not a number",
        "GET",
        "/users",
        "page_size=abc",
        None,
        {},
        400,
        _NOT_A_NUMBER + '`"abc"`.',
    ),
    ("page size true", "GET", "/users", "page_size=true", None, {}, 400, _NOT_A_NUMBER + "`true`."),
    (
        "page size 1e309",
        "GET",
        "/users",
        "page_size=1e309",
        None,
        {},
        400,
        _NOT_A_NUMBER + '`"1e309"`.',
    ),
    (
        "page size ahead of an unknown key",
        "GET",
        "/users",
        "foo=1&page_size=abc",
        None,
        {},
        400,
        _NOT_A_NUMBER + '`"abc"`.',
    ),
    (
        "cursor ahead of page size",
        "GET",
        "/users",
        "page_size=abc&start_cursor=5",
        None,
        {},
        400,
        _NOT_A_CURSOR + "`5`.",
    ),
    ("cursor empty", "GET", "/users", "start_cursor=", None, {}, 400, _NOT_A_CURSOR + "`0`."),
    (
        "cursor of 32 digits",
        "GET",
        "/users",
        "start_cursor=11111111222243338444555555555555",
        None,
        {},
        400,
        _NOT_A_CURSOR + "`1.111111122224334e+31`.",
    ),
    (
        "unknown key ahead of a cursor naming nothing",
        "GET",
        "/users",
        "start_cursor=bogus&foo=1",
        None,
        {},
        400,
        _foo("1"),
    ),
    (
        "cursor naming nothing",
        "GET",
        "/users",
        "start_cursor=bogus",
        None,
        {},
        400,
        _INVALID + "bogus",
    ),
    ("cursor null", "GET", "/users", "start_cursor=null", None, {}, 400, _INVALID + "null"),
    (
        "a long cursor, whole",
        "GET",
        "/users",
        "start_cursor=" + "x" * 70,
        None,
        {},
        400,
        _INVALID + "x" * 70,
    ),
    (
        "cursor naming nothing ahead of -2",
        "GET",
        "/users",
        "page_size=-2&start_cursor=bogus",
        None,
        {},
        400,
        _INVALID + "bogus",
    ),
    (
        "page size -2",
        "GET",
        "/users",
        "page_size=-2",
        None,
        {},
        503,
        "Public API service is temporarily unavailable, please try again later.",
    ),
    # `blocks/{id}/children`
    (
        "children: a cursor of a space, a number",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=%20",
        None,
        {},
        400,
        _NOT_A_CURSOR + "`0`.",
    ),
    (
        "children: a cursor naming a block, in upper case",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=" + synth.notion_block_id(_RUNBOOK, 0).upper(),
        None,
        {},
        400,
        _INVALID + synth.notion_block_id(_RUNBOOK, 0).upper(),
    ),
    (
        "children of a page's block: a cursor naming that block",
        "GET",
        f"/blocks/{synth.notion_block_id(_RUNBOOK, 1)}/children",
        "start_cursor=" + synth.notion_block_id(_RUNBOOK, 1),
        None,
        {},
        400,
        _INVALID + synth.notion_block_id(_RUNBOOK, 1),
    ),
    (
        "children: a cursor not a uuid",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=bogus",
        None,
        {},
        400,
        _NOT_A_UUID_CURSOR + '`"bogus"`.',
    ),
    (
        "children: a cursor without its dashes",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=11111111222243338444555555555abc",
        None,
        {},
        400,
        _NOT_A_UUID_CURSOR + '`"11111111222243338444555555555abc"`.',
    ),
    (
        "children: the cursor ahead of the page size",
        "GET",
        "/blocks/{page}/children",
        "page_size=abc&start_cursor=bogus",
        None,
        {},
        400,
        _NOT_A_UUID_CURSOR + '`"bogus"`.',
    ),
    (
        "children: the cursor's shape ahead of an unknown key",
        "GET",
        "/blocks/{page}/children",
        "foo=1&start_cursor=bogus",
        None,
        {},
        400,
        _NOT_A_UUID_CURSOR + '`"bogus"`.',
    ),
    (
        "children: a cursor naming nothing",
        "GET",
        "/blocks/{page}/children",
        "start_cursor={rand}",
        None,
        {},
        400,
        _INVALID + _RAND,
    ),
    (
        "children: a cursor in upper case",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=" + _RAND.upper(),
        None,
        {},
        400,
        _INVALID + _RAND.upper(),
    ),
    (
        "children: no block, a cursor not a uuid",
        "GET",
        "/blocks/{rand}/children",
        "start_cursor=bogus",
        None,
        {},
        400,
        _NOT_A_UUID_CURSOR + '`"bogus"`.',
    ),
    (
        "children: no block, an unknown key",
        "GET",
        "/blocks/{rand}/children",
        "foo=1",
        None,
        {},
        400,
        _foo("1"),
    ),
    (
        "children: no block, a uuid cursor",
        "GET",
        "/blocks/{rand}/children",
        "start_cursor={rand}",
        None,
        {},
        404,
        None,
    ),
    (
        "children: no block, page size -1",
        "GET",
        "/blocks/{rand}/children",
        "page_size=-1",
        None,
        {},
        404,
        None,
    ),
    # the routes that read no query member, and the page, which serves one
    (
        "block",
        "GET",
        "/blocks/{page}",
        "foo=1&bar=2",
        None,
        {},
        400,
        _FIX
        + "query.foo should be not present, instead was `1`.\nquery.bar should be not present, instead was `2`.",
    ),
    (
        "me: a page size",
        "GET",
        "/users/me",
        "page_size=1",
        None,
        {},
        400,
        _absent("query", "page_size", "1"),
    ),
    (
        "me: filter_properties, a list",
        "GET",
        "/users/me",
        "filter_properties=title",
        None,
        {},
        400,
        _absent("query", "filter_properties", '["title"]'),
    ),
    (
        "block: filter_properties twice, one list",
        "GET",
        "/blocks/{page}",
        "filter_properties=a&filter_properties=b",
        None,
        {},
        400,
        _absent("query", "filter_properties", '["a","b"]'),
    ),
    (
        "block: filter_properties[], a list",
        "GET",
        "/blocks/{page}",
        "filter_properties[]=a",
        None,
        {},
        400,
        _absent("query", "filter_properties", '["a"]'),
    ),
    (
        "block: filter_properties as an object",
        "GET",
        "/blocks/{page}",
        "filter_properties[x]=a",
        None,
        {},
        400,
        _NOT_A_LIST,
    ),
    (
        "block: an object, then filter_properties as one",
        "GET",
        "/blocks/{page}",
        "foo[a]=1&filter_properties[x]=a",
        None,
        {},
        400,
        _OBJECT.format("foo"),
    ),
    (
        "block: filter_properties as an object, then an object",
        "GET",
        "/blocks/{page}",
        "filter_properties[x]=a&foo[a]=1",
        None,
        {},
        400,
        _NOT_A_LIST,
    ),
    (
        "search: an unknown key, then filter_properties as an object",
        "POST",
        "/search",
        "foo=1&filter_properties[x]=a",
        {},
        _JSON,
        400,
        _NOT_A_LIST,
    ),
    (
        "search: a repeated key, then filter_properties as an object",
        "POST",
        "/search",
        "foo=1&foo=2&filter_properties[x]=a",
        {},
        _JSON,
        400,
        _CONFLICT.format("foo"),
    ),
    (
        "search: filter_properties as an object, then a repeated key",
        "POST",
        "/search",
        "filter_properties[x]=a&foo=1&foo=2",
        {},
        _JSON,
        400,
        _NOT_A_LIST,
    ),
    (
        "search: filter_properties as an object, and a body it refuses",
        "POST",
        "/search",
        "filter_properties[x]=a",
        {"page_size": "x"},
        _JSON,
        400,
        _NOT_A_LIST,
    ),
    (
        "query: an unknown key, then filter_properties as an object",
        "POST",
        _Q,
        "foo=1&filter_properties[x]=a",
        {},
        _JSON,
        400,
        _NOT_A_LIST,
    ),
    (
        "query: filter_properties as an object, and a body it refuses",
        "POST",
        _Q,
        "filter_properties[x]=a",
        {"page_size": "x"},
        _JSON,
        400,
        _NOT_A_LIST,
    ),
    (
        "query: filter_properties[], then an object",
        "POST",
        _Q,
        "filter_properties[]=a&foo[a]=1",
        {},
        _JSON,
        400,
        _OBJECT.format("foo"),
    ),
    (
        "page: a page size, then filter_properties as an object",
        "GET",
        "/pages/{page}",
        "page_size=x&filter_properties[x]=a",
        None,
        {},
        400,
        _NOT_A_LIST,
    ),
    ("user", "GET", "/users/{user}", "foo=1", None, {}, 400, _foo("1")),
    ("database", "GET", "/databases/{db}", "foo=1", None, {}, 400, _foo("1")),
    ("data source", "GET", "/data_sources/{ds}", "foo=1", None, {}, 400, _foo("1")),
    ("page: an unknown key", "GET", "/pages/{page}", "foo=1&bar=2", None, {}, 200, None),
    (
        "page: repeated",
        "GET",
        "/pages/{page}",
        "foo=1&foo=2",
        None,
        {},
        400,
        _CONFLICT.format("foo"),
    ),
    ("page: an object", "GET", "/pages/{page}", "foo[a]=1", None, {}, 400, _OBJECT.format("foo")),
    ("search: an unknown key", "POST", "/search", "foo=1", {}, _JSON, 400, _foo("1")),
    (
        "search: a page size in the query string",
        "POST",
        "/search",
        "page_size=1",
        {},
        _JSON,
        400,
        _absent("query", "page_size", "1"),
    ),
    (
        "search: the query string ahead of the body",
        "POST",
        "/search",
        "foo=1",
        {"page_size": "x"},
        _JSON,
        400,
        _foo("1"),
    ),
    # a body on a `GET`
    (
        "a body member on users",
        "GET",
        "/users",
        "",
        b'{"a":1}',
        _JSON,
        400,
        _absent("body", "a", "1"),
    ),
    (
        "a page size in a GET's body",
        "GET",
        "/users/me",
        "",
        b'{"page_size":1}',
        _JSON,
        400,
        _absent("body", "page_size", "1"),
    ),
    (
        "a GET's array body",
        "GET",
        "/pages/{page}",
        "",
        b"[]",
        _JSON,
        400,
        "body failed validation: body should be an object, instead was `[]`.",
    ),
    (
        "a GET's body after its query string",
        "GET",
        "/users",
        "foo=1",
        b'{"a":1}',
        _JSON,
        400,
        _foo("1"),
    ),
    (
        "a GET's body ahead of the lookup",
        "GET",
        "/blocks/{rand}/children",
        "",
        b'{"a":1}',
        _JSON,
        400,
        _absent("body", "a", "1"),
    ),
    (
        "a GET's body after the credential",
        "GET",
        "/users",
        "",
        b'{"a":1}',
        {**_JSON, "Authorization": None},
        401,
        'Authorization header must use the format "Bearer <token>".',
    ),
    # the body as Express reads it, ahead of everything
    ("invalid JSON", "POST", "/search", "", b"{", _JSON, 400, _INVALID_JSON),
    (
        "invalid JSON with no credential",
        "POST",
        "/search",
        "",
        b"{",
        {**_JSON, "Authorization": None},
        400,
        _INVALID_JSON,
    ),
    (
        "invalid JSON with a token that does not resolve",
        "POST",
        "/search",
        "",
        b"{",
        {**_JSON, "Authorization": "Bearer ntn_bogus"},
        400,
        _INVALID_JSON,
    ),
    (
        "invalid JSON with no version",
        "POST",
        "/search",
        "",
        b"{",
        {**_JSON, "Notion-Version": None},
        400,
        _INVALID_JSON,
    ),
    (
        "invalid JSON with a version not published",
        "POST",
        "/search",
        "",
        b"{",
        {**_JSON, "Notion-Version": "banana"},
        400,
        _INVALID_JSON,
    ),
    (
        "invalid JSON ahead of the query string",
        "POST",
        "/search",
        "foo=1&foo=2",
        b"{",
        _JSON,
        400,
        _INVALID_JSON,
    ),
    (
        "invalid JSON on a path no route serves",
        "POST",
        "/nope",
        "",
        b"{",
        _JSON,
        400,
        _INVALID_JSON,
    ),
    ("invalid JSON on a GET", "GET", "/users", "", b"{", _JSON, 400, _INVALID_JSON),
    # the path ``backlot.routers.notion.undecodable_url`` refuses, after the body and ahead of the
    # credential, where one whose escapes decode is a URL like any other
    *[
        (f"undecodable {escape}", "GET", f"/nope{escape}x", "", None, {}, 400, _UNDECODABLE)
        for escape in ("%80", "%e9", "%C3", "%C0%80", "%E2%82", "%ED%A0%80", "%F4%90%80%80")
    ],
    ("undecodable on a route", "GET", "/users%80", "", None, {}, 400, _UNDECODABLE),
    ("undecodable in an id", "GET", "/users/nope%80x", "", None, {}, 400, _UNDECODABLE),
    ("undecodable in a page id", "GET", "/pages/nope%80x", "", None, {}, 400, _UNDECODABLE),
    ("undecodable beside %01", "GET", "/users/nope%01%80x", "", None, {}, 400, _UNDECODABLE),
    *[
        (f"undecodable {path}, no token", "GET", path, "", None, _NO_TOKEN, 400, _UNDECODABLE)
        for path in ("/nope%80x", "/users/nope%80x")
    ],
    *[
        (f"invalid JSON at {path}{who}", "POST", path, "", b"{", headers, 400, _INVALID_JSON)
        for path, who, headers in [
            ("/search%80", "", _JSON),
            ("/nope%80x", ", no token", {**_JSON, **_NO_TOKEN}),
            ("/nope%C3%A9x", "", _JSON),
        ]
    ],
    ("a decoding escape", "GET", "/nope%C3%A9x", "", None, {}, 400, _BAD_URL),
    ("a decoding escape on a route", "GET", "/users%C3%A9", "", None, {}, 400, _BAD_URL),
    (
        "invalid JSON ahead of an unknown data source",
        "POST",
        "/data_sources/{rand}/query",
        "",
        b"{",
        _JSON,
        400,
        _INVALID_JSON,
    ),
    (
        "an array with no credential is the credential's",
        "POST",
        "/search",
        "",
        b"[]",
        {**_JSON, "Authorization": None},
        401,
        'Authorization header must use the format "Bearer <token>".',
    ),
    ("a scalar", "POST", "/search", "", b"null", _JSON, 400, _INVALID_JSON),
    ("a string", "POST", "/search", "", b'"x"', _JSON, 400, _INVALID_JSON),
    ("spaces", "POST", "/search", "", b"   ", _JSON, 400, _INVALID_JSON),
    ("NaN", "POST", "/search", "", b'{"page_size":NaN}', _JSON, 400, _INVALID_JSON),
    ("a trailing comma", "POST", "/search", "", b'{"foo":1,}', _JSON, 400, _INVALID_JSON),
    ("text after it", "POST", "/search", "", b"{} x", _JSON, 400, _INVALID_JSON),
    ("empty", "POST", "/search", "", b"", _JSON, 200, None),
    ("a byte-order mark", "POST", "/search", "", "﻿{}".encode(), _JSON, 200, None),
    (
        "an array",
        "POST",
        "/search",
        "",
        b"[1]",
        _JSON,
        400,
        "body failed validation: body should be an object, instead was `[1]`.",
    ),
    (
        "__proto__ is a member",
        "POST",
        "/search",
        "",
        b'{"__proto__":{"a":1}}',
        _JSON,
        400,
        _absent("body", "__proto__", '{"a":1}'),
    ),
    (
        "a member repeated, the last read",
        "POST",
        "/search",
        "",
        b'{"page_size":1,"page_size":"x"}',
        _JSON,
        400,
        'body failed validation: body.page_size should be a number or `undefined`, instead was `"x"`.',
    ),
    (
        "a parameter",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json; foo=bar"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "in another case",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "Application/Json; Charset=UTF-8"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "text/plain is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "text/plain"},
        200,
        None,
    ),
    (
        "text/plain invalid is not read",
        "POST",
        "/search",
        "",
        b"{",
        {"Content-Type": "text/plain"},
        200,
        None,
    ),
    ("no type is not read", "POST", "/search", "", b'{"foo":1}', {}, 200, None),
    (
        "merge-patch is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/merge-patch+json"},
        200,
        None,
    ),
    (
        "text/json is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "text/json"},
        200,
        None,
    ),
    (
        "a type that does not parse is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json;"},
        200,
        None,
    ),
    (
        "an empty charset is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json; charset="},
        200,
        None,
    ),
    (
        "latin1",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json; charset=latin1"},
        415,
        _UNKNOWN_API,
    ),
    (
        "utf8",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json; charset=utf8"},
        415,
        _UNKNOWN_API,
    ),
    (
        "utf-nope",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json; charset=utf-nope"},
        415,
        _UNKNOWN_API,
    ),
    (
        "latin1 with no credential",
        "POST",
        "/search",
        "",
        b"{}",
        {"Content-Type": "application/json; charset=latin1", "Authorization": None},
        415,
        _UNKNOWN_API,
    ),
    (
        "latin1 on text/plain is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "text/plain; charset=latin1"},
        200,
        None,
    ),
    (
        "UTF-8 read as utf-16le",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json;charset=utf-16le"},
        400,
        _INVALID_JSON,
    ),
    (
        "utf-16le with its mark",
        "POST",
        "/search",
        "",
        "﻿".encode("utf-16-le") + '{"foo":1}'.encode("utf-16-le"),
        {"Content-Type": "application/json; charset=utf-16le"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "utf-7, a run for 1",
        "POST",
        "/search",
        "",
        b'{"page_size":+ADE-}',
        {"Content-Type": "application/json; charset=utf-7"},
        200,
        None,
    ),
    (
        "utf-7, a run the body ends in holding two marks",
        "POST",
        "/search",
        "",
        b"+/v/+/w",
        {"Content-Type": "application/json; charset=utf-7"},
        400,
        _INVALID_JSON,
    ),
    (
        "gzip",
        "POST",
        "/search",
        "",
        gzip.compress(b'{"foo":1}'),
        {**_JSON, "Content-Encoding": "gzip"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "deflate",
        "POST",
        "/search",
        "",
        zlib.compress(b'{"foo":1}'),
        {**_JSON, "Content-Encoding": "deflate"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "an encoding not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {**_JSON, "Content-Encoding": "bogus"},
        415,
        _UNKNOWN_API,
    ),
    (
        "gzip that is not",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {**_JSON, "Content-Encoding": "gzip"},
        400,
        _UNKNOWN_API,
    ),
    (
        "a coding that ends in br",
        "POST",
        "/search",
        "",
        b'{"page_size":1}',
        {**_JSON, "Content-Encoding": "not-br"},
        415,
        _UNKNOWN_API,
    ),
    (
        "a coding that starts with br",
        "POST",
        "/search",
        "",
        b'{"page_size":1}',
        {**_JSON, "Content-Encoding": "brotli"},
        415,
        _UNKNOWN_API,
    ),
    (
        "an empty encoding, then gzip",
        "POST",
        "/search",
        "",
        gzip.compress(b'{"foo":1}'),
        [
            ("Content-Type", "application/json"),
            ("Content-Encoding", ""),
            ("Content-Encoding", "gzip"),
        ],
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "gzip, then an empty encoding",
        "POST",
        "/search",
        "",
        gzip.compress(b'{"foo":1}'),
        [
            ("Content-Type", "application/json"),
            ("Content-Encoding", "gzip"),
            ("Content-Encoding", ""),
        ],
        415,
        _UNKNOWN_API,
    ),
    (
        "identity twice",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [
            ("Content-Type", "application/json"),
            ("Content-Encoding", "identity"),
            ("Content-Encoding", "identity"),
        ],
        415,
        _UNKNOWN_API,
    ),
    (
        "gzip between a space and a tab",
        "POST",
        "/search",
        "",
        gzip.compress(b'{"foo":1}'),
        {**_JSON, "Content-Encoding": " gzip\t"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "an empty type, then JSON",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [("Content-Type", ""), ("Content-Type", "application/json")],
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "JSON, then an empty type",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [("Content-Type", "application/json"), ("Content-Type", "")],
        200,
        None,
    ),
    ("an empty type", "POST", "/search", "", b'{"foo":1}', {"Content-Type": ""}, 200, None),
    (
        "utf-16be",
        "POST",
        "/search",
        "",
        '{"foo":1}'.encode("utf-16-be"),
        {"Content-Type": "application/json; charset=utf-16be"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "a charset it does not know, past the limit",
        "POST",
        "/search",
        "",
        b'{"query":"' + b"a" * 600000 + b'"}',
        {"Content-Type": "application/json; charset=utf-nope"},
        413,
        _TOO_LARGE,
    ),
    (
        "a list of a small number, quoted",
        "POST",
        "/search",
        "",
        b'{"query":[0.000001]}',
        _JSON,
        400,
        _NOT_A_STRING + "`[0.000001]`.",
    ),
    (
        "an object of numbers, quoted",
        "POST",
        "/search",
        "",
        b'{"query":{"a":1e-7,"b":[1.5e300]}}',
        _JSON,
        400,
        _NOT_A_STRING + '`{"a":1e-7,"b":[1.5e+300]}`.',
    ),
    (
        "a list of large and signed numbers, quoted",
        "POST",
        "/search",
        "",
        b'{"query":[1e16,1e21,-0.0,5]}',
        _JSON,
        400,
        _NOT_A_STRING + "`[10000000000000000,1e+21,0,5]`.",
    ),
    (
        "page: no credential, and a key that is an object",
        "GET",
        "/pages/{page}",
        "foo[a]=1",
        None,
        {"Authorization": None},
        401,
        _NOT_A_BEARER,
    ),
    (
        "page: no version, and a key that is an object",
        "GET",
        "/pages/{page}",
        "foo[a]=1",
        None,
        {"Notion-Version": None},
        400,
        _NO_VERSION,
    ),
    (
        "children: no credential, and a cursor not a uuid",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=bogus",
        None,
        {"Authorization": None},
        401,
        _NOT_A_BEARER,
    ),
    (
        "children: no version, and a cursor not a uuid",
        "GET",
        "/blocks/{page}/children",
        "start_cursor=bogus",
        None,
        {"Notion-Version": None},
        400,
        _NO_VERSION,
    ),
    (
        "gzip inflating past the limit",
        "POST",
        "/search",
        "",
        gzip.compress(b'{"query":"' + b"a" * 520000 + b'"}'),
        {**_JSON, "Content-Encoding": "gzip"},
        413,
        _TOO_LARGE,
    ),
    (
        "two types are not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [("Content-Type", "application/json"), ("Content-Type", "text/plain")],
        200,
        None,
    ),
    (
        "two types the other way round are not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [("Content-Type", "text/plain"), ("Content-Type", "application/json")],
        200,
        None,
    ),
    (
        "one type twice is not read",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        [("Content-Type", "application/json"), ("Content-Type", "application/json")],
        200,
        None,
    ),
    (
        "a space and a tab after the type",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json \t"},
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "a no-break space after the type",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json\xa0"},
        200,
        None,
    ),
    (
        "0x85 after the type",
        "POST",
        "/search",
        "",
        b'{"foo":1}',
        {"Content-Type": "application/json\x85"},
        200,
        None,
    ),
    ("the root, invalid JSON", "POST", "/notion", "", b"{", _JSON, 400, _INVALID_JSON),
    (
        "the root, a charset it cannot read",
        "POST",
        "/notion",
        "",
        b"{",
        {"Content-Type": "application/json; charset=latin1"},
        415,
        _UNKNOWN_API,
    ),
    (
        "512000 bytes",
        "POST",
        "/search",
        "",
        b'{"query":"' + b"a" * 511988 + b'"}',
        _JSON,
        200,
        None,
    ),
    (
        "512001 bytes",
        "POST",
        "/search",
        "",
        b'{"query":"' + b"a" * 511989 + b'"}',
        _JSON,
        413,
        _TOO_LARGE,
    ),
    (
        "512001 bytes with no credential",
        "POST",
        "/search",
        "",
        b'{"query":"' + b"a" * 511989 + b'"}',
        {**_JSON, "Authorization": None},
        413,
        _TOO_LARGE,
    ),
    # a data source query's query string and body, ahead of its lookup
    ("query: an unknown key", "POST", _Q, "foo=1", {}, _JSON, 400, _foo("1")),
    (
        "query: a cursor in the query string",
        "POST",
        _Q,
        "start_cursor=x",
        {},
        _JSON,
        400,
        _absent("query", "start_cursor", '"x"'),
    ),
    (
        "query: an unknown key ahead of an unknown data source",
        "POST",
        "/data_sources/{rand}/query",
        "foo=1",
        {},
        _JSON,
        400,
        _foo("1"),
    ),
    (
        "query: a member it does not take",
        "POST",
        _Q,
        "",
        {"foo": 1},
        _JSON,
        400,
        _absent("body", "foo", "1"),
    ),
    (
        "query: in_trash, which search takes",
        "POST",
        _Q,
        "",
        {"in_trash": True},
        _JSON,
        400,
        _absent("body", "in_trash", "true"),
    ),
    (
        "query: page size 0",
        "POST",
        _Q,
        "",
        {"page_size": 0},
        _JSON,
        400,
        "body failed validation: body.page_size should be ≥ `1` or `undefined`, instead was `0`.",
    ),
    (
        "query: page size -1",
        "POST",
        _Q,
        "",
        {"page_size": -1},
        _JSON,
        400,
        "body failed validation: body.page_size should be ≥ `1` or `undefined`, instead was `-1`.",
    ),
    (
        "query: page size 1.5",
        "POST",
        _Q,
        "",
        {"page_size": 1.5},
        _JSON,
        400,
        "body failed validation: body.page_size should be an integer or `undefined`, instead was `1.5`.",
    ),
    (
        "query: page size 1e400",
        "POST",
        _Q,
        "",
        b'{"page_size":1e400}',
        _JSON,
        400,
        "body failed validation: body.page_size should be an integer or `undefined`, instead was `null`.",
    ),
    (
        "query: page size a string",
        "POST",
        _Q,
        "",
        {"page_size": "5"},
        _JSON,
        400,
        'body failed validation: body.page_size should be a number or `undefined`, instead was `"5"`.',
    ),
    (
        "query: page size true",
        "POST",
        _Q,
        "",
        {"page_size": True},
        _JSON,
        400,
        "body failed validation: body.page_size should be a number or `undefined`, instead was `true`.",
    ),
    (
        "query: a result type it does not know",
        "POST",
        _Q,
        "",
        {"result_type": "bogus"},
        _JSON,
        400,
        'body failed validation: body.result_type should be `"page"`, `"data_source"`, or `undefined`, instead was `"bogus"`.',
    ),
    (
        "query: a filter not an object",
        "POST",
        _Q,
        "",
        {"filter": "x"},
        _JSON,
        400,
        'body failed validation: body.filter should be an object or `undefined`, instead was `"x"`.',
    ),
    (
        "query: an empty filter",
        "POST",
        _Q,
        "",
        {"filter": {}},
        _JSON,
        400,
        _defined("body.filter", _TOP),
    ),
    (
        "query: a filter of a property alone",
        "POST",
        _Q,
        "",
        {"filter": {"property": "Nope"}},
        _JSON,
        400,
        _defined("body.filter", _TOP),
    ),
    (
        "query: an empty condition in a compound",
        "POST",
        _Q,
        "",
        {"filter": {"and": [{}]}},
        _JSON,
        400,
        _defined("body.filter.and[0]", _INSIDE),
    ),
    (
        "query: an empty condition two compounds deep",
        "POST",
        _Q,
        "",
        {"filter": {"and": [{"or": [{}]}]}},
        _JSON,
        400,
        _defined("body.filter.and[0].or[0]", _FILTER_TYPES),
    ),
    (
        "query: a timestamp's filter with neither name in a compound",
        "POST",
        _Q,
        "",
        {"filter": {"and": [{"created_time": {"after": "2020-01-01"}}]}},
        _JSON,
        400,
        _defined("body.filter.and[0]", _TIMESTAMP_INSIDE),
    ),
    (
        "query: a compound not an array",
        "POST",
        _Q,
        "",
        {"filter": {"and": "x"}},
        _JSON,
        400,
        _defined("body.filter", _TOP).replace(
            "body.filter.and should be defined, instead was `undefined`.",
            'body.filter.and should be an array, instead was `"x"`.',
        ),
    ),
    (
        "query: a condition not an object",
        "POST",
        _Q,
        "",
        {"filter": {"property": 1, "number": "x"}},
        _JSON,
        400,
        _defined("body.filter", _TOP).replace(
            "body.filter.number should be defined, instead was `undefined`.",
            'body.filter.number should be an object, instead was `"x"`.',
        ),
    ),
    (
        "query: a property that is a number",
        "POST",
        _Q,
        "",
        {"filter": {"property": 1, "number": {"equals": 1}}},
        _JSON,
        400,
        _defined("body.filter", _TOP).replace(
            "body.filter.number should be defined, instead was `undefined`.",
            "body.filter.property should be a string, instead was `1`.",
        ),
    ),
    (
        "query: two filter types",
        "POST",
        _Q,
        "",
        {"filter": {"title": {"equals": "x"}, "number": {"equals": 1}, "property": "Priority"}},
        _JSON,
        400,
        _defined("body.filter", _TOP)
        .replace(
            "body.filter.title should be defined, instead was `undefined`.",
            'body.filter.number should be not present, instead was `{"equals":1}`.',
        )
        .replace(
            "body.filter.number should be defined, instead was `undefined`.",
            'body.filter.title should be not present, instead was `{"equals":"x"}`.',
        ),
    ),
    (
        "query: a compound's own property is read by nothing",
        "POST",
        _Q,
        "",
        {"filter": {"and": [], "property": "Nope"}},
        _JSON,
        200,
        None,
    ),
    (
        "query: sorts not an array",
        "POST",
        _Q,
        "",
        {"sorts": "x"},
        _JSON,
        400,
        'body failed validation: body.sorts should be an array or `undefined`, instead was `"x"`.',
    ),
    (
        "query: a sort not an object",
        "POST",
        _Q,
        "",
        {"sorts": ["x"]},
        _JSON,
        400,
        'body failed validation: body.sorts[0] should be an object, instead was `"x"`.',
    ),
    (
        "query: the second sort not an object",
        "POST",
        _Q,
        "",
        {"sorts": [{"property": "Priority", "direction": "ascending"}, "x"]},
        _JSON,
        400,
        'body failed validation: body.sorts[1] should be an object, instead was `"x"`.',
    ),
    (
        "query: an empty sort, the first named",
        "POST",
        _Q,
        "",
        {"sorts": [{}, {}]},
        _JSON,
        400,
        _BODY_FIX
        + "body.sorts[0].property should be defined, instead was `undefined`.\nbody.sorts[0].timestamp should be defined, instead was `undefined`.",
    ),
    (
        "query: a sort with no direction",
        "POST",
        _Q,
        "",
        {"sorts": [{"property": "Nope"}]},
        _JSON,
        400,
        _BODY_FIX
        + "body.sorts[0].direction should be defined, instead was `undefined`.\nbody.sorts[0].timestamp should be defined, instead was `undefined`.",
    ),
    (
        "query: a timestamp sort with no direction",
        "POST",
        _Q,
        "",
        {"sorts": [{"timestamp": "created_time"}]},
        _JSON,
        400,
        _BODY_FIX
        + "body.sorts[0].property should be defined, instead was `undefined`.\nbody.sorts[0].direction should be defined, instead was `undefined`.",
    ),
    (
        "query: a timestamp it does not sort by",
        "POST",
        _Q,
        "",
        {"sorts": [{"timestamp": "bogus", "direction": "ascending"}]},
        _JSON,
        400,
        _BODY_FIX
        + 'body.sorts[0].property should be defined, instead was `undefined`.\nbody.sorts[0].timestamp should be `"created_time"` or `"last_edited_time"`, instead was `"bogus"`.',
    ),
    (
        "query: a direction it does not have",
        "POST",
        _Q,
        "",
        {"sorts": [{"property": "Priority", "direction": "up"}]},
        _JSON,
        400,
        _BODY_FIX
        + 'body.sorts[0].direction should be `"ascending"` or `"descending"`, instead was `"up"`.\nbody.sorts[0].timestamp should be defined, instead was `undefined`.',
    ),
    (
        "query: a member beside a sort",
        "POST",
        _Q,
        "",
        {"sorts": [{"property": "Priority", "direction": "ascending", "foo": 1}]},
        _JSON,
        200,
        None,
    ),
    (
        "query: a sort by a timestamp",
        "POST",
        _Q,
        "",
        {"sorts": [{"timestamp": "created_time", "direction": "ascending"}]},
        _JSON,
        200,
        None,
    ),
    (
        "query: a filter on a property it has",
        "POST",
        _Q,
        "",
        {"filter": {"property": "Priority", "select": {"equals": "x"}}},
        _JSON,
        200,
        None,
    ),
    (
        "query under 2022-06-28, with a key it refuses",
        "POST",
        _Q,
        "foo=1",
        {},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        "Invalid request URL.",
    ),
    (
        "query under 2022-06-28, with a body it refuses",
        "POST",
        _Q,
        "",
        {"page_size": "x"},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        "Invalid request URL.",
    ),
    (
        "a database query under 2025-09-03, with a key it refuses",
        "POST",
        "/databases/{db}/query",
        "foo=1",
        {},
        _JSON,
        400,
        "Invalid request URL.",
    ),
    (
        "a data source under 2022-06-28, with a key it refuses",
        "GET",
        "/data_sources/{ds}",
        "foo=1",
        None,
        {"Notion-Version": "2022-06-28"},
        400,
        "Invalid request URL.",
    ),
    (
        "query: sorts ahead of filter",
        "POST",
        _Q,
        "",
        {"filter": "x", "sorts": "x"},
        _JSON,
        400,
        'body failed validation: body.sorts should be an array or `undefined`, instead was `"x"`.',
    ),
    (
        "query: filter ahead of the page size",
        "POST",
        _Q,
        "",
        {"page_size": "x", "filter": "x"},
        _JSON,
        400,
        'body failed validation: body.filter should be an object or `undefined`, instead was `"x"`.',
    ),
    (
        "query: the cursor ahead of the page size",
        "POST",
        _Q,
        "",
        {"page_size": "x", "start_cursor": 5},
        _JSON,
        400,
        "body failed validation: body.start_cursor should be a string or `undefined`, instead was `5`.",
    ),
    (
        "query: the page size ahead of a cursor naming nothing",
        "POST",
        _Q,
        "",
        {"start_cursor": "bogus", "page_size": "x"},
        _JSON,
        400,
        'body failed validation: body.page_size should be a number or `undefined`, instead was `"x"`.',
    ),
    (
        "query: a body's schema ahead of the lookup",
        "POST",
        "/data_sources/{rand}/query",
        "",
        {"sorts": [{}]},
        _JSON,
        400,
        _BODY_FIX
        + "body.sorts[0].property should be defined, instead was `undefined`.\nbody.sorts[0].timestamp should be defined, instead was `undefined`.",
    ),
    (
        "query: a cursor after the lookup",
        "POST",
        "/data_sources/{rand}/query",
        "",
        {"start_cursor": "bogus"},
        _JSON,
        404,
        None,
    ),
    (
        "query: a property after the lookup",
        "POST",
        "/data_sources/{rand}/query",
        "",
        {"filter": {"property": "Nope", "title": {"equals": "x"}}},
        _JSON,
        404,
        None,
    ),
    (
        "query: filter_properties after the lookup",
        "POST",
        "/data_sources/{rand}/query",
        "filter_properties=x",
        {},
        _JSON,
        404,
        None,
    ),
    # after the lookup
    (
        "query: a sort on a property it does not have",
        "POST",
        _Q,
        "",
        {"sorts": [{"property": "Nope", "direction": "ascending"}]},
        _JSON,
        400,
        "Could not find sort property with name or id: Nope",
    ),
    (
        "query: a filter on a property it does not have",
        "POST",
        _Q,
        "",
        {"filter": {"property": "Nope", "title": {"equals": "x"}}},
        _JSON,
        400,
        "Could not find property with name or id: Nope",
    ),
    (
        "query: the sort's property ahead of the filter's",
        "POST",
        _Q,
        "",
        {
            "sorts": [{"property": "Nope", "direction": "ascending"}],
            "filter": {"property": "Nope2", "title": {"equals": "x"}},
        },
        _JSON,
        400,
        "Could not find sort property with name or id: Nope",
    ),
    (
        "query: a property under `or`",
        "POST",
        _Q,
        "",
        {"filter": {"or": [{"property": "Nope", "number": {"equals": 1}}]}},
        _JSON,
        400,
        "Could not find property with name or id: Nope",
    ),
    (
        "query: `and` ahead of `or`",
        "POST",
        _Q,
        "",
        {
            "filter": {
                "or": [{"property": "Nope2", "title": {"equals": "y"}}],
                "and": [{"property": "Nope", "title": {"equals": "x"}}],
            }
        },
        _JSON,
        400,
        "Could not find property with name or id: Nope",
    ),
    (
        "query: the filter's property ahead of the cursor",
        "POST",
        _Q,
        "",
        {"start_cursor": "bogus", "filter": {"property": "Nope", "title": {"equals": "x"}}},
        _JSON,
        400,
        "Could not find property with name or id: Nope",
    ),
    (
        "query: a cursor naming nothing",
        "POST",
        _Q,
        "",
        {"start_cursor": "bogus"},
        _JSON,
        400,
        _INVALID + "bogus",
    ),
    (
        "query: the cursor ahead of filter_properties",
        "POST",
        _Q,
        "filter_properties=x",
        {"start_cursor": "bogus"},
        _JSON,
        400,
        _INVALID + "bogus",
    ),
    (
        "query: filter_properties naming nothing",
        "POST",
        _Q,
        "filter_properties=title&filter_properties=Nope",
        {},
        _JSON,
        400,
        "The schema for the data source with the following ID is malformed: {ds}. The provided `filter_properties` contains an invalid attribute: Nope.",
    ),
    (
        "query: no rows of a data source's",
        "POST",
        _Q,
        "",
        {"result_type": "data_source", "start_cursor": "bogus"},
        _JSON,
        400,
        _INVALID + "bogus",
    ),
    (
        "query: an empty filter_properties beside a name",
        "POST",
        _Q,
        "filter_properties=&filter_properties=title",
        {},
        _JSON,
        400,
        "The schema for the data source with the following ID is malformed: {ds}. The provided `filter_properties` contains an invalid attribute: .",
    ),
    # 2022-06-28's database query reads the same body
    (
        "database query: page size 1.5",
        "POST",
        "/databases/{db}/query",
        "",
        {"page_size": 1.5},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        "body failed validation: body.page_size should be an integer or `undefined`, instead was `1.5`.",
    ),
    (
        "database query: an unknown key",
        "POST",
        "/databases/{db}/query",
        "foo=1",
        {},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        _foo("1"),
    ),
    (
        "database query: filter_properties naming nothing",
        "POST",
        "/databases/{db}/query",
        "filter_properties=x",
        {},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        "The schema for the data source with the following ID is malformed: {ds}. The provided `filter_properties` contains an invalid attribute: x.",
    ),
    (
        "database query: an empty filter_properties beside a name",
        "POST",
        "/databases/{db}/query",
        "filter_properties=&filter_properties=title",
        {},
        {**_JSON, "Notion-Version": "2022-06-28"},
        400,
        "The schema for the data source with the following ID is malformed: {ds}. The provided `filter_properties` contains an invalid attribute: .",
    ),
]


def test_notion_reads_a_request_as_real_does(client, notion_h):
    """Real's answer to each request: the body Express reads first (``notion_request.read_body``),
    then the credential, the version and whether the version mounts the route, then the query
    string and the body against the route's schema, then what names a property or a row."""
    ids = {
        "page": _RUNBOOK,
        "ds": synth.notion_data_source_id("nt-tasks-db"),
        "db": synth.notion_id("nt-tasks-db"),
        "user": synth.notion_user_id("ava@acme.com"),
        "rand": _RAND,
    }
    answered, wanted = {}, {}
    for label, method, path, query, send, headers, status, expected in _REQUEST_ROWS:
        if isinstance(headers, list):  # a header sent more than once
            sent = [*notion_h.items(), *headers]
        else:
            sent = {**notion_h, **{k: v for k, v in headers.items() if v is not None}}
            for k, v in headers.items():
                if v is None:
                    sent.pop(k, None)
        full = path if path == "/notion" else f"/notion/v1{path.format(**ids)}"
        url = full + (f"?{query.format(**ids)}" if query else "")
        content = json.dumps(send).encode() if isinstance(send, dict) else send
        r = sent_as(client, method, url, sent, content)
        body = r.json()
        row = (method, path, label)
        if isinstance(expected, dict):
            members = ["isNotionError", "errorId", *(k for k in expected if k != "isNotionError")]
            answered[row] = (r.status_code, list(body), {k: body.get(k) for k in expected})
            wanted[row] = (status, members, expected)
        elif isinstance(expected, str):
            answered[row] = (r.status_code, body.get("message"))
            wanted[row] = (status, expected.replace("{ds}", ids["ds"]))
        else:
            answered[row], wanted[row] = r.status_code, status
    assert answered == wanted


# --- where a page starts, and how long it is ---------------------------------------------------

_PAGING_RECORDS = [
    {
        "source_type": "notion",
        "doc_id": "np-page",
        "title": "Paged",
        "content": "one\n\ntwo\n\nthree",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "comments": [
            {"body": "first", "author_email": "ava@acme.com"},
            {"body": "second", "author_email": "bob@acme.com"},
            {"body": "third", "author_email": "carol@acme.com"},
        ],
    },
    {
        "source_type": "notion",
        "doc_id": "np-db",
        "subtype": "database",
        "title": "Rows",
        "content": "Tracker",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "properties": {"Status": {"type": "select"}},
    },
    *(
        {
            "source_type": "notion",
            "doc_id": f"np-row-{n}",
            "parent": "np-db",
            "title": f"Row {n}",
            "content": "body",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "properties": {"Status": "Open"},
        }
        for n in (1, 2, 3)
    ),
]


@pytest.fixture(scope="module")
def paging_corpus(tmp_path_factory):
    """`_PAGING_RECORDS` built."""
    return tiny_corpus(tmp_path_factory.mktemp("paging_corpus"), _PAGING_RECORDS)


def _lister(route: str):
    """How to ask one list for a page: a function of the client, the headers and the paging members,
    answering the response."""
    page = synth.notion_id("np-page")
    ds = synth.notion_data_source_id("np-db")
    if route == "users":
        return lambda c, h, m: c.get("/notion/v1/users", params=m, headers=h)
    if route == "children":
        return lambda c, h, m: c.get(f"/notion/v1/blocks/{page}/children", params=m, headers=h)
    if route == "comments":
        return lambda c, h, m: c.get(
            "/notion/v1/comments", params={"block_id": page, **m}, headers=h
        )
    if route == "search":
        return lambda c, h, m: c.post("/notion/v1/search", json=m, headers=h)
    return lambda c, h, m: c.post(f"/notion/v1/data_sources/{ds}/query", json=m, headers=h)


@pytest.mark.parametrize("route", ["users", "children", "comments", "search", "query"])
def test_notion_a_cursor_starts_the_page_at_the_item_it_names(paging_corpus, route):
    """The page a cursor asks for starts with the item it names, and the cursor after a page is the
    next item's id (``routers.notion._start``). A cursor naming nothing is refused, `comments` with
    the three members real adds there."""
    ask = _lister(route)
    settings = paging_corpus
    with client_for(settings) as client:
        h = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        ids = [x["id"] for x in ask(client, h, {}).json()["results"]]
        assert len(ids) >= 3, ids
        first = ask(client, h, {"page_size": 1}).json()
        assert [x["id"] for x in first["results"]] == ids[:1]
        assert first["has_more"] is True
        assert first["next_cursor"].endswith(ids[1])  # the query's names a session first
        second = ask(client, h, {"page_size": 1, "start_cursor": ids[1]}).json()
        assert [x["id"] for x in second["results"]] == ids[1:2]
        assert second["next_cursor"] == ids[2]
        refused = ask(client, h, {"start_cursor": "11111111-2222-4333-8444-555555555555"})
        assert refused.status_code == 400, refused.text
        assert refused.json()["message"] == (
            "The start_cursor provided is invalid: 11111111-2222-4333-8444-555555555555"
        )
        extra = refused.json().get("additional_data")
        assert extra == (
            {
                "tool_error_code": "invalid_cursor",
                "tool_error_class": "validation",
                "tool_error_retryable": "false",
            }
            if route == "comments"
            else None
        )


@pytest.mark.parametrize(
    "route, members, shown",
    [
        # the route, the members sent (`{2nd}` the second item's id), and the results shown: a
        # count, `all` of them, or which of the empty pages ``routers.notion._paged`` answers
        ("users", {"page_size": -1}, "empty"),
        ("users", {"page_size": -1, "start_cursor": "{2nd}"}, "empty at the 2nd"),
        ("users", {"page_size": "-1.0"}, "empty"),
        ("users", {"page_size": 0}, "all"),
        ("users", {"page_size": "-0"}, "all"),
        ("users", {"page_size": 101}, "all"),
        ("users", {"page_size": "0x2"}, 2),
        ("children", {"page_size": -5}, "empty"),
        ("children", {"page_size": " "}, "all"),
        ("search", {"page_size": 0.5}, "empty"),
        ("search", {"page_size": -0.5}, "empty"),
        ("search", {"page_size": 1.5}, 1),
        ("search", {"page_size": 2.5}, 2),
        ("search", {"page_size": 0}, "all"),
        ("search", {"page_size": 1e308}, "all"),
        ("search", {"filter": {"in_trash": True}}, 0),
        ("search", {"filter": {"in_trash": False}, "page_size": 2}, 2),
        ("query", {"page_size": 101}, "all"),
        ("query", {"result_type": "data_source"}, 0),
        ("search", {"query": "zzzqqq", "page_size": -1}, "nothing"),
    ],
)
def test_notion_a_page_is_as_long_as_real_reads_its_page_size(paging_corpus, route, members, shown):
    """Real's page for each `page_size`, as ``routers.notion._size`` reads it; the trash holds
    nothing here, and a data source holds no data source."""
    ask = _lister(route)
    settings = paging_corpus
    with client_for(settings) as client:
        h = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        everything = [x["id"] for x in ask(client, h, {}).json()["results"]]
        sent = {k: everything[1] if v == "{2nd}" else v for k, v in members.items()}
        r = ask(client, h, sent)
        assert r.status_code == 200, r.text
        page = r.json()
        if shown in ("empty", "empty at the 2nd", "nothing"):
            named = {"empty": everything[:1], "empty at the 2nd": everything[1:2]}.get(
                shown, [None]
            )
            assert page["results"] == []
            assert (page["next_cursor"], page["has_more"]) == (named[0], shown != "nothing")
        else:
            assert [x["id"] for x in page["results"]] == everything[
                : len(everything) if shown == "all" else shown
            ]


def test_notion_data_source_query_reads_its_cursor_as_real_does(paging_corpus):
    """Each spelling of a data source query's cursor, as ``routers.notion._row_start`` reads it:
    where the page starts, or what the refusal names, and the cursor after it."""
    ds = synth.notion_data_source_id("np-db")
    settings = paging_corpus
    with client_for(settings) as client:
        h = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }

        def ask(cursor):
            body = {"page_size": 1} if cursor is None else {"page_size": 1, "start_cursor": cursor}
            return client.post(f"/notion/v1/data_sources/{ds}/query", json=body, headers=h)

        first = ask(None).json()
        rows = [
            r["id"]
            for r in client.post(f"/notion/v1/data_sources/{ds}/query", json={}, headers=h).json()[
                "results"
            ]
        ]
        issued = first["next_cursor"].split(":")[1]
        assert first["next_cursor"] == f"s:{issued}:{rows[1]}"
        dashless = rows[1].replace("-", "")
        cases = [
            # the cursor, then the row the page starts at and the cursor after it, or the refusal's
            # name for the cursor
            ("", (0, f"s:{issued}:{rows[1]}")),
            (rows[1], (1, rows[2])),
            (f"s:{issued}:{rows[1]}", (1, f"s:{issued}:{rows[2]}")),
            (f"s:{issued}:{rows[2]}", (2, None)),
            (f"s:{issued}:{dashless}", dashless),
            (f"s:{issued}:y", "y"),
            (f"s:fresh:{dashless}", (1, f"s:fresh:{rows[2]}")),
            (f"s:fresh:{rows[1].upper()}", (0, f"s:fresh:{rows[1]}")),
            (f"s:fresh:{dashless.upper()}", (0, f"s:fresh:{rows[1]}")),
            ("s:fresh:y", (0, f"s:fresh:{rows[1]}")),
            (f"s:fresh:b:{rows[1]}", (0, f"s:fresh:{rows[1]}")),
            ("s:", "s:"),
            ("s:x:", "s:x:"),
            (f"s::{rows[1]}", f"s::{rows[1]}"),
            (f"S:x:{rows[1]}", f"S:x:{rows[1]}"),
            (dashless, dashless),
            (rows[1].upper(), rows[1].upper()),
        ]
        for cursor, want in cases:
            r = ask(cursor)
            if isinstance(want, str):
                assert r.status_code == 400, (cursor, r.text)
                assert r.json()["message"] == f"The start_cursor provided is invalid: {want}"
            else:
                assert r.status_code == 200, (cursor, r.text)
                page = r.json()
                assert ([x["id"] for x in page["results"]], page["next_cursor"]) == (
                    [rows[want[0]]],
                    want[1],
                ), cursor


def test_notion_a_cursor_naming_a_page_the_caller_cannot_see_names_nothing(
    client, notion_h, tokens
):
    """A search cursor naming a page the caller cannot see is refused as a cursor naming nothing,
    so a refusal tells an outsider nothing the page's absence from the results did not. The admin's
    page starting at it is the control."""
    seen = client.post("/notion/v1/search", json={"start_cursor": _SECRET}, headers=notion_h)
    assert seen.status_code == 200 and seen.json()["results"][0]["id"] == _SECRET
    outsider = {**notion_h, "Authorization": f"Bearer {tokens['ava@acme.com']}"}
    hidden = client.post("/notion/v1/search", json={"start_cursor": _SECRET}, headers=outsider)
    made_up = client.post("/notion/v1/search", json={"start_cursor": _RAND}, headers=outsider)
    assert hidden.status_code == made_up.status_code == 400
    assert hidden.json()["message"].replace(_SECRET, _RAND) == made_up.json()["message"]


@pytest.mark.parametrize("value", ["page", "data_source", None])
def test_notion_search_fills_a_page_of_the_object_type_it_filters_to(
    paging_corpus, monkeypatch, value
):
    """A page of one object type, or of any with no filter, holds the next results and names the
    one after it, an empty page names the first, and a cursor starts at its result wherever that
    sits in the corpus. With the window ``routers.notion._OVERFETCH`` sizes cut to the page and one
    more, the corpus's one database and four pages leave at least one of the two filters short of a
    page in the first window, so the search has to read on, and the last result lies past it."""
    from backlot.routers import notion as notion_routes

    monkeypatch.setattr(notion_routes, "_OVERFETCH", 1)
    settings = paging_corpus
    with client_for(settings) as client:
        h = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        flt = {"filter": {"property": "object", "value": value}} if value else {}
        every = client.post("/notion/v1/search", json=flt, headers=h).json()["results"]
        assert {x["object"] for x in every} == ({value} if value else {"page", "data_source"})
        ids = [x["id"] for x in every]
        page = client.post("/notion/v1/search", json={**flt, "page_size": 1}, headers=h).json()
        assert [x["id"] for x in page["results"]] == ids[:1]
        assert page["next_cursor"] == (ids[1] if len(ids) > 1 else None)
        empty = client.post("/notion/v1/search", json={**flt, "page_size": -1}, headers=h).json()
        assert (empty["results"], empty["next_cursor"]) == ([], ids[0])
        last = client.post(
            "/notion/v1/search",
            json={**flt, "page_size": 1, "start_cursor": ids[-1]},
            headers=h,
        ).json()
        assert ([x["id"] for x in last["results"]], last["next_cursor"]) == (ids[-1:], None)


@pytest.mark.parametrize(
    "version, by, starts",
    [
        # the version, which id the cursor names the database by, and whether the page starts there
        ("2022-06-28", "database", True),
        ("2022-06-28", "data_source", True),
        (DATA_SOURCES_VERSION, "data_source", True),
        (DATA_SOURCES_VERSION, "database", False),
    ],
)
def test_notion_search_starts_at_a_database_by_the_ids_its_version_reads(
    paging_corpus, version, by, starts
):
    """Real's search starts at a database named by the id each version lists it under, and under
    2022-06-28 by its data source's too."""
    db, ds = synth.notion_id("np-db"), synth.notion_data_source_id("np-db")
    listed = ds if version == DATA_SOURCES_VERSION else db
    settings = paging_corpus
    with client_for(settings) as client:
        h = {"Authorization": f"Bearer {settings.admin_token}", "Notion-Version": version}
        body = {"start_cursor": db if by == "database" else ds, "page_size": 1}
        r = client.post("/notion/v1/search", json=body, headers=h)
        if starts:
            assert r.status_code == 200, r.text
            assert r.json()["results"][0]["id"] == listed
        else:
            assert r.status_code == 400 and r.json()["message"].endswith(db)


def test_notion_search_orders_by_last_edit_before_paging(tmp_path, monkeypatch):
    """Order the whole result before taking the first window of ids. Tied edits keep id order."""
    from backlot.routers import notion as notion_routes

    monkeypatch.setattr(notion_routes, "_OVERFETCH", 1)
    parent, child, database, row = _PARENT_RECORDS
    # The database was created before the two tied pages but edited after them.
    tied = "2026-03-03T10:20:00Z"
    settings = tiny_corpus(
        tmp_path,
        [
            parent,
            {**child, "created": tied, "updated": tied},
            database,
            {**row, "created": tied, "updated": tied},
        ],
    )
    oldest = synth.notion_id("nf-parent")
    newest = synth.notion_data_source_id("nf-db")
    middle = sorted([synth.notion_id("nf-child"), synth.notion_id("nf-row")])
    descending = [newest, *middle, oldest]
    ascending = [oldest, *middle, newest]
    cases = [(None, descending), ("descending", descending), ("ascending", ascending)]
    got = []
    with client_for(settings) as client:
        h = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        for direction, expected in cases:
            body = {}
            if direction:
                body["sort"] = {"timestamp": "last_edited_time", "direction": direction}
            for _ in expected:
                page = client.post(
                    "/notion/v1/search", json={**body, "page_size": 1}, headers=h
                ).json()
                got.append(([r["id"] for r in page["results"]], page["next_cursor"]))
                if page["next_cursor"] is None:
                    break
                body["start_cursor"] = page["next_cursor"]
    assert got == [
        ([item], following)
        for _, ids in cases
        for item, following in zip(ids, [*ids[1:], None], strict=True)
    ]


_JS_TRIMMED = [
    # a `query` of each, and whether real answered every result or none
    ("\n", True),
    ("\t", True),
    (" ", True),
    ("\u00a0", True),
    ("\u3000", True),
    ("\u2028", True),
    ("\ufeff", True),
    ("\x1c", False),
    ("\x85", False),
    ("\u200b", False),
]


def test_notion_search_trims_its_query_as_javascript_does(client, notion_h):
    """A `query` of nothing but what JavaScript trims (``notion_request.JS_SPACE``) is no query
    at all, and anything else is searched for, which finds nothing here."""
    everything = client.post("/notion/v1/search", json={}, headers=notion_h).json()["results"]
    answered = {}
    for text, _ in _JS_TRIMMED:
        r = client.post("/notion/v1/search", json={"query": text}, headers=notion_h)
        answered[text] = (r.status_code, r.json().get("results"))
    assert answered == {text: (200, everything if every else []) for text, every in _JS_TRIMMED}


# Pages and one database whose bodies hold words no title holds, and a page only its author can
# see. `title` is what search reads; `content` is what it must not.
_TITLE_SEARCH_RECORDS = [
    {
        "source_type": "notion",
        "doc_id": "ns-payroll",
        "title": "Payroll notes",
        "content": "rollout",
        "author_email": "hana@acme.com",
        "visibility": "private",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-sprint",
        "title": "Sprint Board",
        "content": "rollout notes and the Runbooks index",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-home",
        "title": "Platform Team Home",
        "content": "the current sprint",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-oncall",
        "title": "Notion On-call Runbook",
        "content": "Check dashboards, roll back, page on-call.",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-running",
        "title": "Running notes",
        "content": "unrelated",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-ko",
        "title": "스프린트 계획",
        "content": "rollout",
        "author_email": "ava@acme.com",
        "visibility": "public",
    },
    {
        "source_type": "notion",
        "doc_id": "ns-tasks",
        "subtype": "database",
        "title": "Eng Tasks",
        "content": "Team task tracker.",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "properties": {"Status": {"type": "select"}},
    },
]


def test_notion_search_matches_a_prefix_of_a_title_word(tmp_path):
    """What `POST /v1/search` lists for each query, in its order. The rule is
    ``store._title_has_word_prefixes``."""
    page, source = synth.notion_id, synth.notion_data_source_id
    sprint, oncall, running, ko, payroll = (
        page("ns-sprint"),
        page("ns-oncall"),
        page("ns-running"),
        page("ns-ko"),
        page("ns-payroll"),
    )
    tasks = source("ns-tasks")
    # query, object filter or none, the ids search lists
    rows = [
        ("rollout", None, []),
        ("Runbooks", None, []),
        ("dashboards", None, []),
        ("tracker", None, []),
        ("Spri", None, [sprint]),
        ("spri", None, [sprint]),
        ("SPRINT", None, [sprint]),
        ("Spri Boa", None, [sprint]),
        ("on-call", None, [oncall]),
        ("runn", None, [running]),
        ("running", None, [running]),
        ("runbook", None, [oncall]),
        ("run", None, [oncall, running]),
        ("Pay", None, [payroll]),
        ("스프", None, [ko]),
        ("스프린", None, [ko]),
        ("계획", None, [ko]),
        ("스프 계", None, [ko]),
        ("Tas", None, [tasks]),
        ("Eng Tasks", None, [tasks]),
        ("Tas", "page", []),
        ("Tas", "data_source", [tasks]),
        ("Spri", "page", [sprint]),
        ("Spri", "data_source", []),
    ]
    settings = tiny_corpus(tmp_path, _TITLE_SEARCH_RECORDS)
    with client_for(settings) as client:
        headers = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        answered = {}
        for query, kind, _ids in rows:
            body = {"query": query}
            if kind:
                body["filter"] = {"property": "object", "value": kind}
            r = client.post("/notion/v1/search", json=body, headers=headers)
            answered[(query, kind)] = (
                r.status_code,
                [hit["id"] for hit in r.json()["results"]],
            )
        cursor = client.post(
            "/notion/v1/search",
            json={"query": "Spri", "start_cursor": sprint, "page_size": 1},
            headers=headers,
        )
        answered["cursor"] = (
            cursor.status_code,
            [hit["id"] for hit in cursor.json().get("results", [])],
        )
        ava = tok(yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8")), "ava@acme.com")
        scoped = client.post(
            "/notion/v1/search",
            json={"query": "Pay"},
            headers={**headers, "Authorization": f"Bearer {ava}"},
        )
        answered["Pay for ava"] = (
            scoped.status_code,
            [hit["id"] for hit in scoped.json()["results"]],
        )
    assert answered == {
        **{(query, kind): (200, ids) for query, kind, ids in rows},
        "cursor": (200, [sprint]),
        "Pay for ava": (200, []),
    }


def test_notion_data_source_query_applies_filter_and_sorts(tmp_path):
    db_rec = {
        "source_type": "notion",
        "doc_id": "nq-db",
        "teamspace": "engineering",
        "group": "engineering",
        "title": "Tasks",
        "subtype": "database",
        "content": "Tasks",
        "properties": {
            "Name": {"title": {}},
            "Status": {"select": {"options": [{"name": "Todo"}, {"name": "Done"}]}},
            "Points": {"number": {}},
            "Done": {"checkbox": {}},
            "Tags": {"type": "multi_select"},
            "Due": {"type": "date"},
            "Created": {"type": "created_time"},
            "Author": {"type": "created_by"},
        },
        "created": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
        "visibility": "public",
        "author_email": "ava@acme.com",
        "author_name": "Ava",
        "author_groups": ["engineering"],
    }

    def row(doc_id, title, props, created, updated=None, author="ava@acme.com"):
        return {
            "source_type": "notion",
            "doc_id": doc_id,
            "teamspace": "engineering",
            "group": "engineering",
            "title": title,
            "subtype": "page",
            "parent": "nq-db",
            "content": title,
            "properties": props,
            "created": created,
            "updated": updated or created,
            "visibility": "public",
            "author_email": author,
            "author_name": author,
            "author_groups": ["engineering"],
        }

    records = [
        db_rec,
        row(
            "nq-a",
            "Alpha fix",
            {"Status": "Todo", "Points": 5, "Done": False, "Tags": ["backend"], "Due": -86400},
            "2026-01-02T00:00:00Z",
        ),
        row(
            "nq-b",
            "Beta doc",
            {"Status": "Done", "Points": 3, "Done": True, "Tags": ["docs", "backend"]},
            "2026-01-04T00:00:00Z",
            author="hana@acme.com",
        ),
        row(
            "nq-c",
            "Gamma task",
            {"Status": "Todo", "Points": 8, "Done": False, "Tags": [], "Due": "2026-01-03"},
            "2026-01-03T00:00:30Z",
        ),
        row(
            "nq-d",
            "Delta empty",
            {"Status": "Done"},
            "2026-01-05T00:00:00Z",
        ),
        row(
            "nq-e",
            "Epsilon zero",
            {"Points": 0, "Done": False},
            "2026-01-06T00:00:00Z",
        ),
    ]
    a, b, c, d, e = (synth.notion_id(x) for x in ("nq-a", "nq-b", "nq-c", "nq-d", "nq-e"))
    ds = synth.notion_data_source_id("nq-db")
    db_id = synth.notion_id("nq-db")
    ava_id = synth.notion_user_id("ava@acme.com")
    cases = [
        ("select miss", {"filter": {"property": "Status", "select": {"equals": "Nope"}}}, []),
        (
            "select equals null",
            {"filter": {"property": "Status", "select": {"equals": None}}},
            [],
        ),
        ("select hit", {"filter": {"property": "Status", "select": {"equals": "Todo"}}}, [a, c]),
        (
            "select does_not_equal",
            {"filter": {"property": "Status", "select": {"does_not_equal": "Todo"}}},
            [d, b, e],
        ),
        (
            "number equals",
            {"filter": {"property": "Points", "number": {"equals": 5}}},
            [a],
        ),
        (
            "number zero equals",
            {"filter": {"property": "Points", "number": {"equals": 0}}},
            [e],
        ),
        (
            "number zero is_empty false",
            {"filter": {"property": "Points", "number": {"is_empty": True}}},
            [d],
        ),
        (
            "number zero is_not_empty",
            {"filter": {"property": "Points", "number": {"is_not_empty": True, "equals": 0}}},
            [e],
        ),
        (
            "number gte",
            {"filter": {"property": "Points", "number": {"greater_than_or_equal_to": 5}}},
            [a, c],
        ),
        (
            "title by key",
            {"filter": {"property": "title", "title": {"starts_with": "Alpha"}}},
            [a],
        ),
        (
            "title by Name",
            {"filter": {"property": "Name", "title": {"contains": "Beta"}}},
            [b],
        ),
        (
            "checkbox true",
            {"filter": {"property": "Done", "checkbox": {"equals": True}}},
            [b],
        ),
        (
            "checkbox false not empty",
            {"filter": {"property": "Done", "checkbox": {"is_not_empty": True, "equals": False}}},
            [a, c, e],
        ),
        (
            "multi_select contains",
            {"filter": {"property": "Tags", "multi_select": {"contains": "backend"}}},
            [a, b],
        ),
        (
            "multi_select does_not_contain",
            {"filter": {"property": "Tags", "multi_select": {"does_not_contain": "backend"}}},
            [d, c, e],
        ),
        (
            "multi_select is_empty",
            {"filter": {"property": "Tags", "multi_select": {"is_empty": True}}},
            [d, c, e],
        ),
        (
            "date pre-1970 epoch",
            {"filter": {"property": "Due", "date": {"before": "1970-01-01T00:00:00Z"}}},
            [a],
        ),
        (
            "date is_empty with bogus fails closed",
            {"filter": {"property": "Due", "date": {"is_empty": True, "bogus": 1}}},
            [],
        ),
        (
            "date is_not_empty combined with after",
            {"filter": {"property": "Due", "date": {"is_empty": False, "after": "2026-01-01"}}},
            [c],
        ),
        (
            "nested compound",
            {
                "filter": {
                    "and": [
                        {"property": "Status", "select": {"equals": "Todo"}},
                        {
                            "or": [
                                {"property": "Points", "number": {"greater_than": 6}},
                                {"property": "Name", "title": {"equals": "Alpha fix"}},
                            ]
                        },
                    ]
                }
            },
            [a, c],
        ),
        (
            "compound ignores sibling property",
            {
                "filter": {
                    "and": [{"property": "Points", "number": {"equals": 5}}],
                    "property": "Nope",
                }
            },
            [a],
        ),
        (
            "compound and plus or",
            {
                "filter": {
                    "and": [{"property": "Status", "select": {"equals": "Todo"}}],
                    "or": [{"property": "Points", "number": {"equals": 5}}],
                }
            },
            [a],
        ),
        (
            "timestamp minute-truncated equals",
            {
                "filter": {
                    "timestamp": "created_time",
                    "created_time": {"equals": "2026-01-03T00:00:00Z"},
                }
            },
            [c],
        ),
        (
            "timestamp date-only equals",
            {
                "filter": {
                    "timestamp": "created_time",
                    "created_time": {"equals": "2026-01-03"},
                }
            },
            [c],
        ),
        (
            "timestamp offset equals",
            {
                "filter": {
                    "timestamp": "created_time",
                    "created_time": {"equals": "2026-01-03T02:00:00+02:00"},
                }
            },
            [c],
        ),
        (
            "timestamp after excludes sub-minute row",
            {
                "filter": {
                    "timestamp": "created_time",
                    "created_time": {"after": "2026-01-03T00:00:00Z"},
                }
            },
            [d, b, e],
        ),
        (
            "property created_time",
            {
                "filter": {
                    "property": "Created",
                    "created_time": {"equals": "2026-01-03T00:00:00Z"},
                }
            },
            [c],
        ),
        (
            "property created_by",
            {
                "filter": {
                    "property": "Author",
                    "created_by": {"contains": ava_id},
                }
            },
            [d, a, c, e],
        ),
        (
            "empty and",
            {"filter": {"and": []}},
            [d, a, c, b, e],
        ),
        (
            "empty or",
            {"filter": {"or": []}},
            [],
        ),
        (
            "sort Points desc missing last",
            {"sorts": [{"property": "Points", "direction": "descending"}]},
            [c, a, b, e, d],
        ),
        (
            "sort Points asc missing last",
            {"sorts": [{"property": "Points", "direction": "ascending"}]},
            [e, b, a, c, d],
        ),
        (
            "sort created_time asc",
            {"sorts": [{"timestamp": "created_time", "direction": "ascending"}]},
            [a, c, b, d, e],
        ),
        (
            "multi sort Status asc Points desc",
            {
                "sorts": [
                    {"property": "Status", "direction": "ascending"},
                    {"property": "Points", "direction": "descending"},
                ]
            },
            [b, d, c, a, e],
        ),
    ]
    settings = tiny_corpus(tmp_path, records)
    with client_for(settings) as client:
        headers = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        legacy_headers = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": "2022-06-28",
        }
        answered = {}
        for label, body, _want in cases:
            r = client.post(f"/notion/v1/data_sources/{ds}/query", json=body, headers=headers)
            answered[label] = (r.status_code, [item["id"] for item in r.json()["results"]])
        legacy = client.post(
            f"/notion/v1/databases/{db_id}/query",
            json={
                "filter": {"property": "Status", "select": {"equals": "Todo"}},
                "sorts": [{"property": "Points", "direction": "descending"}],
            },
            headers=legacy_headers,
        )
        answered["legacy databases query"] = (
            legacy.status_code,
            [item["id"] for item in legacy.json()["results"]],
        )
        p1 = client.post(
            f"/notion/v1/data_sources/{ds}/query?filter_properties=title",
            json={"sorts": [{"property": "Points", "direction": "descending"}], "page_size": 2},
            headers=headers,
        ).json()
        p2 = client.post(
            f"/notion/v1/data_sources/{ds}/query",
            json={
                "sorts": [{"property": "Points", "direction": "descending"}],
                "page_size": 2,
                "start_cursor": p1["next_cursor"],
            },
            headers=headers,
        ).json()
        bare = client.post(
            f"/notion/v1/data_sources/{ds}/query",
            json={
                "filter": {"property": "Status", "select": {"equals": "Todo"}},
                "sorts": [{"property": "Points", "direction": "descending"}],
                "start_cursor": a,
            },
            headers=headers,
        ).json()
        answered["paged"] = (
            [x["id"] for x in p1["results"]],
            p1["has_more"],
            [x["id"] for x in p2["results"]],
            p2["has_more"],
            [x["id"] for x in bare["results"]],
        )
    assert answered == {
        **{label: (200, want) for label, _body, want in cases},
        "legacy databases query": (200, [c, a]),
        "paged": ([c, a], True, [b, e], True, [a]),
    }


def test_notion_query_sort_and_name_precedence_edge_cases(tmp_path):
    from backlot.routers import notion as notion_router

    big = 10**310
    p53 = 2**53
    records = [
        {
            "source_type": "notion",
            "doc_id": "ne-db",
            "subtype": "database",
            "title": "Mixed",
            "properties": {
                "Name": {"type": "rich_text"},
                "Val": {"type": "number"},
                "Due": {"type": "date"},
            },
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "ne-1",
            "parent": "ne-db",
            "title": "TitleOne",
            "properties": {"Name": "zeta"},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "ne-2",
            "parent": "ne-db",
            "title": "TitleTwo",
            "properties": {"Name": "Beta", "Val": False, "Due": 1e20},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "ne-3",
            "parent": "ne-db",
            "title": "TitleThree",
            "properties": {"Name": "alpha", "Val": 1},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "ne-4",
            "parent": "ne-db",
            "title": "TitleFour",
            "properties": {"Name": "gamma", "Val": True},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
    ]
    settings = tiny_corpus(tmp_path, records)
    ds = synth.notion_data_source_id("ne-db")
    n1, n2, n3, n4 = (synth.notion_id(x) for x in ("ne-1", "ne-2", "ne-3", "ne-4"))
    with client_for(settings) as client:
        headers = {
            "Authorization": f"Bearer {settings.admin_token}",
            "Notion-Version": DATA_SOURCES_VERSION,
        }
        mixed_sort = client.post(
            f"/notion/v1/data_sources/{ds}/query",
            json={"sorts": [{"property": "Val", "direction": "ascending"}]},
            headers=headers,
        )
        name_filter = client.post(
            f"/notion/v1/data_sources/{ds}/query?filter_properties=Name",
            json={
                "filter": {"property": "Name", "rich_text": {"equals": "Beta"}},
                "sorts": [{"property": "Name", "direction": "ascending"}],
            },
            headers=headers,
        )
        bad_date = client.post(
            f"/notion/v1/data_sources/{ds}/query",
            json={"filter": {"property": "Due", "date": {"after": "2020-01-01"}}},
            headers=headers,
        )
    assert mixed_sort.status_code == 200
    assert [x["id"] for x in mixed_sort.json()["results"]] == [n2, n4, n3, n1]
    assert name_filter.status_code == 200
    assert [(x["id"], list(x["properties"])) for x in name_filter.json()["results"]] == [
        (n2, ["Name"])
    ]
    assert bad_date.status_code == 200 and bad_date.json()["results"] == []
    assert notion_router._parse_date_value(float("nan")) is None
    assert notion_router._parse_date_value(1e20) is None
    assert sorted([big, p53 + 1, p53], key=notion_router._sort_key) == [p53, p53 + 1, big]
    db_row = {"properties": '{"Name": {"type": "rich_text"}, "Val": {"type": "number"}}'}
    nan_rows = [
        {
            "id": "a",
            "title": "a",
            "properties": '{"Name": "zeta", "Val": 5}',
            "created_ts": 0,
            "updated_ts": 0,
        },
        {
            "id": "b",
            "title": "b",
            "properties": '{"Name": "Beta", "Val": NaN}',
            "created_ts": 0,
            "updated_ts": 0,
        },
        {
            "id": "c",
            "title": "c",
            "properties": '{"Name": "alpha", "Val": 1}',
            "created_ts": 0,
            "updated_ts": 0,
        },
    ]
    assert [
        r["id"]
        for r in notion_router._filter_and_sort_rows(
            nan_rows, None, [{"property": "Val", "direction": "ascending"}], db_row
        )
    ] == ["c", "a", "b"]
    assert [
        r["id"]
        for r in notion_router._filter_and_sort_rows(
            nan_rows, None, [{"property": "Name", "direction": "ascending"}], db_row
        )
    ] == ["c", "b", "a"]


@pytest.mark.parametrize("principal", ["admin", "ava@acme.com"])
def test_notion_query_filter_and_sorts_keeps_private_rows_behind_acl(tmp_path, principal):
    records = [
        {
            "source_type": "notion",
            "doc_id": "acl-db",
            "subtype": "database",
            "title": "Tasks",
            "properties": {"Status": {"type": "select"}, "Points": {"type": "number"}},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "acl-pub",
            "parent": "acl-db",
            "title": "Public",
            "properties": {"Status": "Todo", "Points": 1},
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "notion",
            "doc_id": "acl-priv",
            "parent": "acl-db",
            "title": "Private",
            "properties": {"Status": "Todo", "Points": 9},
            "author_email": "hana@acme.com",
            "visibility": "private",
        },
    ]
    settings = tiny_corpus(tmp_path, records)
    tokens = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    token = settings.admin_token if principal == "admin" else tok(tokens, principal)
    ds = synth.notion_data_source_id("acl-db")
    pub_id, priv_id = synth.notion_id("acl-pub"), synth.notion_id("acl-priv")
    with client_for(settings) as client:
        r = client.post(
            f"/notion/v1/data_sources/{ds}/query",
            json={
                "filter": {"property": "Status", "select": {"equals": "Todo"}},
                "sorts": [{"property": "Points", "direction": "descending"}],
            },
            headers={"Authorization": f"Bearer {token}", "Notion-Version": DATA_SOURCES_VERSION},
        )
    assert r.status_code == 200
    want = [priv_id, pub_id] if principal == "admin" else [pub_id]
    assert [item["id"] for item in r.json()["results"]] == want
