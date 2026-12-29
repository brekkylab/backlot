"""The answers ``backlot.protocol`` gives a request head at its front door's bound
(``backlot.head_bounds``), each held against the answer real gave at that bound, and what it leaves
alone: a head within the bound, the body after a head, and the app, which a head answered at its
bound never reaches.

A head that has not ended cannot be sent through a client library, so each one here goes over a
socket of its own, to the server ``live_server`` starts or, where what reaches the app is the
question, to ``recording_server``.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import re
import select
import socket
import threading
import time
import urllib.parse

import pytest
import uvicorn

from backlot import head_bounds, protocol, request_target
from tests._helpers import in_process

#: Real's answer at each bound and to a request line refused ahead of one (``backlot.head_bounds``
#: and ``backlot.request_target.refused_in_the_line`` have the measurements): the status line,
#: `Content-Type` (``None`` where it sent none), and the body's length and SHA-256, with the
#: `Request ID` line of CloudFront's page emptied.
_REAL = {
    "github 414": (
        "HTTP/1.1 414 URI Too Long",
        "text/html",
        110,
        "b60bdb8b0fdb09109c450993650a2ae3f04ab4169410039915e1edd4badb9860",
    ),
    "github 431": (
        "HTTP/1.1 431 Request Header Fields Too Large",
        "text/html",
        105,
        "b1c2bb42cc28d09ad56bfed1d3c2674dcf8f748db59fcbd72575ac8e308ceb15",
    ),
    "slack": (
        "HTTP/1.1 431 Request Header Fields Too Large",
        "text/plain",
        31,
        "56d32f525c4d72892347ae17a6a6db25ba9e88ff2071590b39643a31f6a33c17",
    ),
    "google": (
        "HTTP/1.0 413 Request Entity Too Large",
        "text/html; charset=UTF-8",
        2398,
        "23121050b9f5557057cce44c048d0390cce17c61671d4886c601f377089ef540",
    ),
    "jira 414": (
        "HTTP/1.1 414 Request-URI Too Large",
        "text/html",
        859,
        "081036ab43335282e8b0b52d07d995eb53f3396a87c37cab9622768f3d3194cf",
    ),
    "jira 494": (
        "HTTP/1.1 494 ",
        "text/html",
        859,
        "ac73c6f475394e1e902c08c33708b20caa7300465f81bde1794b65a1185a58ec",
    ),
    "cloudflare 414": (
        "HTTP/1.1 414 Request-URI Too Large",
        "text/html",
        175,
        "c9dafe24dc24cf39ca16172cb377dd858a6f0f2466fdcc906f564de61d108a5a",
    ),
    "cloudflare 400": (
        "HTTP/1.1 400 Bad Request",
        "text/html",
        231,
        "a4ea3faf060301c504a3290a4aaa3a3045dbcd8f3bd43c567c5686d6d35a41e1",
    ),
    "s3": (
        "HTTP/1.1 400 Bad Request",
        None,
        0,
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    ),
    "graph 414": (
        "HTTP/1.1 414 Request-URI Too Long",
        "text/html; charset=us-ascii",
        329,
        "ef972000aa66e129b77e955e2cdfe3bc43df42c777cd3973204cafc8c4a37084",
    ),
    "graph 400": (
        "HTTP/1.1 400 Bad Request",
        "text/html; charset=us-ascii",
        346,
        "437f2e5f4e6aef7dae3d4e4894234596f579f2bf85a7a20a8482fdbfafd33c56",
    ),
    "github 400": (
        "HTTP/1.1 400 Bad Request",
        "text/html; charset=utf-8",
        1440,
        "06538877fab513379b1d448af80c1f1a8dcfe237ed50df3bb3824e4b66535873",
    ),
    "slack 400": (
        "HTTP/1.1 400 Bad Request",
        "text/plain",
        11,
        "7c41b898c5da0cfa4aa049b65ef50248bce9a72d24bef4c723786431921b75aa",
    ),
    "google 400": (
        "HTTP/1.0 400 Bad Request",
        "text/html; charset=UTF-8",
        54,
        "0fbc74daf7e1cd0368a530244c856bbd18eea886cfce777ee20c13728b1bbcea",
    ),
    "jira 400": (
        "HTTP/1.1 400 Bad Request",
        "text/html",
        859,
        "277e596aea250866337726f97b3ed1b95807a3bc122ea8a215c8b2c6ab4e75ee",
    ),
    "cloudflare bad request": (
        "HTTP/1.1 400 Bad Request",
        "text/html",
        155,
        "efca0895b4d88b27a94249f8e7ac0083eff0a4ff3ac37c2841b3f6d7e11c1905",
    ),
    "graph invalid url": (
        "HTTP/1.1 400 Bad Request",
        "text/html; charset=us-ascii",
        324,
        "14c08afc15e276b96c48de6598e86fcc933f3b105a2a18667d395d82c1ea97d5",
    ),
    "graph badly formed": (
        "HTTP/1.1 400 Bad Request",
        "text/html; charset=us-ascii",
        311,
        "1e47d302a6bb3d7706f196affb399da5e6d0fe9b589f53cb09d03f5a3677c2b0",
    ),
}

#: Each front door's bound on a head that has not ended: the prefix real never receives, the path
#: after it, the bytes it reads, whether of one line or of the whole head, and its answer in the
#: request line and in a header.
_BOUNDS = [
    ("/github", "/repos/acme/docs-site", 68_552, False, "github 414", "github 431"),
    ("/slack", "/api/api.test", 61_440, False, "slack", "slack"),
    ("/slack", "", 61_440, False, "slack", "slack"),
    ("", "/drive/v3/files", 65_536, False, "google", "google"),
    ("", "/gmail/v1/users/me/profile", 65_536, False, "google", "google"),
    ("/docs", "/v1/documents/x", 65_536, False, "google", "google"),
    ("/sheets", "/v4/spreadsheets/x", 65_536, False, "google", "google"),
    ("/slides", "/v1/presentations/x", 65_536, False, "google", "google"),
    ("/atlassian", "/rest/api/3/myself", 32_768, True, "jira 414", "jira 494"),
    ("/notion", "/v1/users", 131_072, True, "cloudflare 414", "cloudflare 400"),
    ("/hubspot", "/crm/v3/objects/contacts", 131_072, True, "cloudflare 414", "cloudflare 400"),
    ("/linear", "/graphql", 131_072, True, "cloudflare 414", "cloudflare 400"),
    ("/fireflies", "/graphql", 131_072, True, "cloudflare 414", "cloudflare 400"),
    ("/s3", "/", 16_384, False, "s3", "s3"),
    ("/msgraph", "/v1.0/me", 40_960, False, "graph 414", "graph 400"),
]

#: A request line holding a byte, a broken escape, a `..`, a `#` or a leading `\` the front door
#: refuses, and real's answer where the line reaches the bound and where a header after it does: the
#: refusal where the front door refuses the line ahead of its bound
#: (``backlot.request_target.refused_in_the_line``), its bound's page where it does not. The path is
#: a row of :data:`_BOUNDS` with the bytes after it, in the path or in a query before the test's
#: own, or with its first `/` sent as a `\`, each latin-1, so `\xc3\xa9` is the two bytes of a UTF-8
#: `é`.
_REFUSED_LINES = [
    ("/github", "/repos/acme/docs-site\t", "github 400", "github 400"),
    ("/github", "/repos/acme/docs-site\xc3\xa9", "github 400", "github 400"),
    ("/github", "/repos/acme/docs-site%zz", "github 414", "github 431"),
    ("/github", "/repos/acme/docs-site#x", "github 400", "github 400"),
    ("/github", "/repos/acme/docs-site?q=\x01x", "github 400", "github 400"),
    ("/github", "/repos/acme/docs-site?pad=" + "a" * 100 + "&q=\x01x", "github 400", "github 400"),
    ("/slack", "/api/api.test\xc3\xa9", "slack", "slack 400"),
    ("/slack", "/api/api.test\x00", "slack", "slack 400"),
    ("/slack", "/api/api.test%zz", "slack", "slack"),
    ("/slack", "/api/api.test?q=\x00x", "slack", "slack 400"),
    ("/slack", "/api/api.test?pad=" + "a" * 100 + "&q=\x00x", "slack", "slack 400"),
    # The LF at the 49,152nd byte of the head real gets, the last of the third piece of
    # ``backlot.head_bounds.PIECE`` bytes, and at the 49,153rd, in the piece that reaches the bound.
    ("/slack", "/api/api.test?q=\x01x&pad=" + "a" * 49_110, "slack", "slack 400"),
    ("/slack", "/api/api.test?q=\x01x&pad=" + "a" * 49_111, "slack", "slack"),
    ("", "/drive/v3/files\x01", "google 400", "google 400"),
    ("", "/drive/v3/files\x00", "google 400", "google 400"),
    ("", "/drive/v3/files\t", "google", "google"),
    ("", "/drive/v3/files\r", "google", "google"),
    ("/atlassian", "/rest/api/3/myself\x00", "jira 400", "jira 400"),
    ("/atlassian", "/rest/api/3/myself\r", "jira 400", "jira 400"),
    ("/atlassian", "/rest/api/3/myself%zz", "jira 414", "jira 400"),
    # A line of 20,000 bytes, which ends in the piece a head's 32,768th byte comes in.
    ("/atlassian", "/rest/api/3/myself%zz?pad=" + "a" * 19_956, "jira 414", "jira 400"),
    ("/atlassian", "/rest/api/3/myself\x01", "jira 414", "jira 494"),
    ("/atlassian", "\\rest/api/3/myself", "jira 400", "jira 400"),
    ("/docs", "\\v1/documents/x", "google", "google"),
    ("/notion", "/v1/users%zz", "cloudflare 414", "cloudflare bad request"),
    ("/notion", "/v1/users\r", "cloudflare bad request", "cloudflare bad request"),
    ("/notion", "/v1/x%2", "cloudflare 414", "cloudflare bad request"),
    ("/notion", "/v1/users\x01", "cloudflare 414", "cloudflare 400"),
    (
        "/hubspot",
        "/crm/v3/objects/contacts\x00",
        "cloudflare bad request",
        "cloudflare bad request",
    ),
    ("/linear", "/../graphql", "cloudflare 414", "cloudflare bad request"),
    ("/msgraph", "/v1.0/me\t", "graph badly formed", "graph badly formed"),
    ("/msgraph", "/v1.0/me\x01", "graph invalid url", "graph invalid url"),
    ("/msgraph", "/v1.0/me x", "graph badly formed", "graph badly formed"),
    ("/msgraph", "/v1.0/me\xc3\xa9", "graph 414", "graph 400"),
    ("/msgraph", "/v1.0/me?q=\tx", "graph badly formed", "graph badly formed"),
]
_BOUND_OF = {mount: (bound, per_line) for mount, _, bound, per_line, _, _ in _BOUNDS}

#: One path of :data:`_BOUNDS` for each front door, the one the targets below follow.
_MEASURED_PAST_THE_BOUND = {
    "/repos/acme/docs-site",
    "/api/api.test",
    "/drive/v3/files",
    "/rest/api/3/myself",
    "/v1/users",
    "/crm/v3/objects/contacts",
    "/graphql",
    "/",
    "/v1.0/me",
}

#: A `%00`, a `%80` or one of `"`, `{`, `|`, `\`, `<` and `#` in the path and a `%0A` at its end,
#: after a row of :data:`_BOUNDS`, and real's answer where the line reaches the bound and where a
#: header after it does, measured on 2026-11-03 (UTC): the bound's page, but for a `%00` ahead of a
#: header past the bound on Jira Cloud and behind Cloudflare, which draws the page each front door
#: gives it in a short head, and a `#` on api.github.com (:data:`_REFUSED_LINES`).
_ESCAPES_AT_THE_BOUND = [
    ("/github", "/repos/acme/docs-site%00", "github 414", "github 431"),
    ("/github", "/repos/acme/docs-site%0A", "github 414", "github 431"),
    ("/slack", "/api/api.test%00", "slack", "slack"),
    ("/slack", "/api/api.test%0A", "slack", "slack"),
    ("", "/drive/v3/files%00", "google", "google"),
    ("", "/drive/v3/files%0A", "google", "google"),
    ("/atlassian", "/rest/api/3/myself%00", "jira 414", "jira 400"),
    ("/atlassian", "/rest/api/3/myself%0A", "jira 414", "jira 494"),
    *[
        (mount, path + escape, "cloudflare 414", header)
        for mount, path in (
            ("/notion", "/v1/users"),
            ("/hubspot", "/crm/v3/objects/contacts"),
            ("/linear", "/graphql"),
            ("/fireflies", "/graphql"),
        )
        for escape, header in (("%00", "cloudflare bad request"), ("%0A", "cloudflare 400"))
    ],
    ("/s3", "/%00", "s3", "s3"),
    ("/s3", "/%0A", "s3", "s3"),
    ("/msgraph", "/v1.0/me%00", "graph 414", "graph 400"),
    ("/msgraph", "/v1.0/me%0A", "graph 414", "graph 400"),
    *[
        (mount, path + byte + "x", line, header)
        for mount, path, _, _, line, header in _BOUNDS
        if path in _MEASURED_PAST_THE_BOUND
        for byte in ("%80", '"', "{", "|", "\\", "<", "#")
        if (mount, byte) != ("/github", "#")
    ],
]

#: Ended request lines with no `?`, before a header past the bound, and real's answer: the root of
#: Slack's host, and on Notion a `%2` the end of the target cuts short, the bound's page where the
#: same `%2` before a `?` draws Cloudflare's.
_NO_QUERY = [
    ("/slack", "", "slack"),
    ("/notion", "/v1/x%2", "cloudflare 400"),
]

#: How a head that ends after a long header meets the bound: the prefix, the path, whether the bytes
#: counted are the header line's, the most of them real read, and its answer to one byte more; on a
#: path no vendor owns, with no bound, a head of 262,144 bytes and ``None``, one byte more being
#: read as well.
_ENDED = [
    ("/slack", "/api/api.test", False, 61_440, "slack"),
    ("", "/drive/v3/files", False, 65_536, "google"),
    ("/s3", "/", False, 16_384, "s3"),
    ("/msgraph", "/v1.0/me", False, 40_959, "graph 400"),
    ("/linear", "/graphql", True, 131_071, "cloudflare 400"),
    ("", "/_meta/nope", False, 262_144, None),
]


def _unseen(mount: str, path: str) -> int:
    """The bytes of ``mount`` real never receives: with no ``path`` after it, real gets `/`
    there."""
    return len(mount) - 1 if mount and not path else len(mount)


def _connect(base_url: str) -> socket.socket:
    url = urllib.parse.urlsplit(base_url)
    return socket.create_connection((url.hostname, url.port), timeout=10)


def _until_closed(c: socket.socket) -> tuple[str, dict[str, str], bytes]:
    """The answer on ``c`` up to the close that follows it: its status line, its headers and its
    body."""
    got = b""
    while chunk := c.recv(65536):
        got += chunk
    head, _, body = got.partition(b"\r\n\r\n")
    status_line, *lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status_line, headers, body


def _as_real(answer: tuple[str, dict[str, str], bytes]) -> tuple[str, str | None, int, str]:
    status_line, headers, body = answer
    assert headers["content-length"] == str(len(body))
    assert headers["connection"] == "close"
    if page_id := re.search(rb"Request ID: (\S+)", body):
        assert headers["x-amz-cf-id"] == page_id[1].decode()
        assert headers["x-cache"] == "Error from cloudfront"
        assert {"via", "x-amz-cf-pop"} <= headers.keys()
    body = re.sub(rb"Request ID: [^\n]*", b"Request ID: ", body)
    return status_line, headers.get("content-type"), len(body), hashlib.sha256(body).hexdigest()


def _status(base_url: str, head: bytes) -> int:
    with _connect(base_url) as c:
        c.sendall(head)
        return int(c.makefile("rb").readline().split()[1])


_S3_PARSE_400 = (
    400,
    "Bad Request",
    None,
    "application/xml",
    True,
    None,
    True,
    r"[1-9A-F][0-9A-F]{0,15}",
    '<?xml version="1.0" encoding="UTF-8"?><Error><Code>BadRequest</Code>'
    "<Message>An error occurred when parsing the HTTP request.</Message>"
    "<RequestId>{request_id}</RequestId><HostId>{host_id}</HostId></Error>",
)
_S3_EMPTY_400 = (400, "Bad Request", None, None, False, "0", False, r"[1-9A-F][0-9A-F]{0,15}", "")
_S3_307 = (
    307,
    "Temporary Redirect",
    "https://aws.amazon.com/s3/",
    None,
    False,
    "0",
    True,
    r"[0-9A-HJKMNP-TV-Z]{16}",
    "",
)


_S3_TAIL = b"Host: x\r\nUser-Agent: backlot-test\r\nConnection: close\r\n\r\n"
_S3_GET = b"GET /s3/?_=probe HTTP/1.1\r\n" + _S3_TAIL
_S3_CLOSE = b"GET /s3/?_=probe HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
_S3_REAL_GET = (
    b"GET /s3/?_=1234567890 HTTP/1.1\r\nHost: s3.us-east-1.amazonaws.com\r\n"
    b"Connection: close\r\n\r\n"
)

#: Heads on S3 with bare LFs (``backlot.protocol``).
_S3_BARE_LF_HEADS = {
    "lf-head": b"GET /s3/?_=probe HTTP/1.1\nHost: x\nConnection: close\n\n",
    "crlf-line-lf-headers": b"GET /s3/?_=probe HTTP/1.1\r\nHost: x\nConnection: close\n\n",
    "lf-line-crlf-headers": b"GET /s3/?_=probe HTTP/1.1\nHost: x\r\nConnection: close\r\n\r\n",
    "crlf-head-lf-end": b"GET /s3/?_=probe HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\n",
    "double-space-lf": b"GET  /s3/?_=probe HTTP/1.1\nHost: x\nConnection: close\n\n",
}

#: Lines ahead of :data:`_S3_CLOSE` that draw S3's parse 400, and those that draw its empty 400
#: (``backlot.head_bounds.s3_leading_line``).
_S3_PARSE_AHEAD = {
    "space": b" \r\n",
    "space-lf": b" \n",
    "two-spaces": b"  \r\n",
    "space-tab-one-line": b" \t\r\n",
    "x": b"x\r\n",
    "blank-space": b"\r\n \r\n",
    "space-blank": b" \r\n\r\n",
    "space-tab": b" \r\n\t\r\n",
    "blank-tab": b"\r\n\t\r\n",
    "blank-vt": b"\r\n\x0b\r\n",
    "space-vt": b" \r\n\x0b\r\n",
    "x-tab": b"x\r\n\t\r\n",
    "get-only": b"GET\r\n",
    "tilde-line": b"~\r\n",
    "space-x-line": b" x\r\n",
    "x-lf-cr-lf": b"x\n\r\n",
    "high-after-x": b"x\r\n\xe9\r\n",
    "blank-then-quote": b'\r\n"\r\n',
    "x-then-quote": b'x\r\n"\r\n',
    "x-then-soh": b"x\r\n\x01\r\n",
}
_S3_EMPTY_AHEAD = {
    "tab": b"\t\r\n",
    "cr": b"\r\r\n",
    "tab-lf": b"\t\n",
    "vt": b"\x0b\r\n",
    "ff": b"\x0c\r\n",
    "two-crs": b"\r\r\r\n",
    "tab-space": b"\t\r\n \r\n",
    "tab-blank": b"\t\r\n\r\n",
    "blank-cr": b"\r\n\r\r\n",
    "cr-space": b"\r\r\n \r\n",
    "space-cr": b" \r\n\r\r\n",
    "x-cr": b"x\r\n\r\r\n",
    "space-mid-cr": b" \r\r\n",
    "x-mid-cr": b"x\ry\r\n",
    "vt-space": b"\x0b\r\n \r\n",
    "nul-line": b"\x00\r\n",
    "soh-line": b"\x01\r\n",
    "del-line": b"\x7f\r\n",
    "high-line": b"\xe9\r\n",
    "quote-line": b'"\r\n',
    "at-line": b"@\r\n",
    "paren-line": b"(\r\n",
    "us-line": b"\x1f\r\n",
    "x-nul": b"x\x00\r\n",
    "x-then-y-nul": b"x\r\ny\x00\r\n",
    "x-then-nul": b"x\r\n\x00\r\n",
    "blank-then-nul": b"\r\n\x00\r\n",
    "x-soh": b"x\x01\r\n",
}


@pytest.mark.parametrize(
    "leading, head, expected",
    [
        (b"", _S3_GET, _S3_307),
        (b"\r\n", _S3_GET, _S3_PARSE_400),
        (b"\n", _S3_GET, _S3_PARSE_400),
        (b"\r\n\r\n", _S3_GET, _S3_PARSE_400),
        (b"\n\n", _S3_GET, _S3_PARSE_400),
        (b"\r\n\n", _S3_GET, _S3_PARSE_400),
        (b"\n\r\n", _S3_GET, _S3_PARSE_400),
        (b"\r\n" * 3, _S3_GET, _S3_PARSE_400),
        (b"\r\n" * 5, _S3_GET, _S3_PARSE_400),
        (b"\r\n" * 20, _S3_GET, _S3_PARSE_400),
        (b"\r\n", b"GET /s3/?_=probe HTTP/1.0\r\n" + _S3_TAIL, _S3_PARSE_400),
        (
            b"\r\n",
            b"GET /s3/?_=probe HTTP/1.1\nHost: x\nUser-Agent: backlot-test\nConnection: close\n\n",
            _S3_PARSE_400,
        ),
        (b"\r\n", b"HEAD /s3/?_=probe HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"PUT /s3/?_=probe HTTP/1.1\r\nContent-Length: 0\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"POST /s3/?_=probe HTTP/1.1\r\nContent-Length: 0\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"DELETE /s3/?_=probe HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"OPTIONS /s3/?_=probe HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"FOOBAR /s3/?_=probe HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"GET /s3/ HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"GET /s3/backlot-nope HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"GET /s3/backlot-nope/k HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (b"\r\n", b"GET /s3/backlot-nope?list-type=2 HTTP/1.1\r\n" + _S3_TAIL, _S3_PARSE_400),
        (
            b"\r\n",
            b"GET /s3/?_=probe HTTP/1.1\r\nAuthorization: AWS4-HMAC-SHA256 "
            b"Credential=AKIAIOSFODNN7EXAMPLE/20261126/us-east-1/s3/aws4_request, "
            b"SignedHeaders=host, Signature=00\r\nx-amz-date: 20261126T000000Z\r\n" + _S3_TAIL,
            _S3_PARSE_400,
        ),
        (
            b"\r\n",
            b"GET /s3/?_=probe HTTP/1.1\r\nHost: x\r\nUser-Agent: backlot-test\r\n\r\n",
            _S3_PARSE_400,
        ),
        *[(b"", head, _S3_307) for head in _S3_BARE_LF_HEADS.values()],
        *[(leading, _S3_CLOSE, _S3_PARSE_400) for leading in _S3_PARSE_AHEAD.values()],
        *[(leading, _S3_CLOSE, _S3_EMPTY_400) for leading in _S3_EMPTY_AHEAD.values()],
    ],
    ids=[
        "clean",
        "crlf",
        "lf",
        "two-crlfs",
        "two-lfs",
        "crlf-lf",
        "lf-crlf",
        "three-crlfs",
        "five-crlfs",
        "twenty-crlfs",
        "http-1.0",
        "bare-lf",
        "head",
        "put",
        "post",
        "delete",
        "options",
        "foobar",
        "no-query",
        "bucket",
        "key",
        "bucket-list",
        "signed",
        "no-connection-close",
        *_S3_BARE_LF_HEADS,
        *_S3_PARSE_AHEAD,
        *_S3_EMPTY_AHEAD,
    ],
)
def test_s3_refuses_a_line_ahead_of_the_request_line(live_server, leading, head, expected):
    base_url, _ = live_server
    # The requests measured in head_bounds.s3_leading_line, and the heads of bare LFs.
    with _connect(base_url) as c:
        c.sendall(leading + head)
        with http.client.HTTPResponse(c) as response:
            response.begin()
            status, reason, location, media_type, chunked, length, host, id_pattern, body = expected
            host_id = response.getheader("x-amz-id-2")
            assert (
                response.status,
                response.reason,
                response.getheader("Location"),
                response.getheader("Content-Type"),
                response.chunked,
                response.getheader("Content-Length"),
                host_id is not None,
            ) == (status, reason, location, media_type, chunked, length, host)
            request_id = response.getheader("x-amz-request-id")
            assert request_id and re.fullmatch(id_pattern, request_id)
            assert response.read() == body.format(request_id=request_id, host_id=host_id).encode()


def _short_id(value: object) -> str | None:
    """A path of more than 200 characters named by its first 40 and its length."""
    if isinstance(value, str) and len(value) > 200:
        return f"{value[:40]}...{len(value)}"
    return None


#: A CRLF ahead of the request line, before a header past the bound: the prefix, the path, and
#: whether its two bytes count against the bound (``backlot.head_bounds`` has the measurement),
#: ``None`` where the bound is a line's, which counts the request line alone.
_BLANK_AHEAD = [
    ("/github", "/repos/acme/docs-site", True),
    ("/slack", "/api/api.test", False),
    ("", "/drive/v3/files", False),
    ("/s3", "/", True),
    ("/msgraph", "/v1.0/me", True),
    ("/atlassian", "/rest/api/3/myself", None),
    ("/notion", "/v1/users", None),
]
_IN_HEADERS = {(mount, path): header for mount, path, *_, header in _BOUNDS}

#: Empty lines ahead of a request line Slack refuses, its LF on each side of the edge of the bound's
#: piece (``backlot.head_bounds.Bound.refused``): what comes ahead, the number of `a` in the line's
#: `pad`, and real's answer.
_REFUSED_BEHIND_A_BLANK = [
    ("\r\n", 49_108, "slack 400"),
    ("\r\n", 49_109, "slack"),
    ("\n", 49_109, "slack 400"),
    ("\n", 49_110, "slack"),
    ("\r\n" * 2_048, 45_014, "slack 400"),
    ("\r\n" * 2_048, 45_015, "slack"),
    ("\r\n" * 2_100, 61_294, "slack 400"),
    ("\r\n" * 2_100, 61_295, "slack"),
]

#: Two and three spaces after the method of a request line before a header that reaches the bound:
#: the prefix, the path, the spaces and real's answer. The bound counts each space: on
#: api.github.com and slack.com, 2026-11-05 (UTC), with two or three of them, as with one, a head
#: one byte short of the bound waited for more and the byte that reached it was answered 431 and the
#: connection closed.
_SPACES_AT_THE_BOUND = [
    ("/github", "/rate_limit", 2, "github 431"),
    ("/github", "/rate_limit", 3, "github 431"),
    ("/slack", "/api/api.test", 2, "slack"),
    ("/slack", "/api/api.test", 3, "slack"),
]

#: Each case of the test below: the part the bound is reached in, what comes ahead of the request
#: line and whether the bound counts it, the spaces after the method, the row's prefix and path,
#: what follows the path in the request line, the bound and whether it is a line's, and real's
#: answer. A row of :data:`_NO_QUERY`, :data:`_BLANK_AHEAD`, :data:`_REFUSED_BEHIND_A_BLANK` or
#: :data:`_SPACES_AT_THE_BOUND` is a case in a header only, the first's and the last's lines ending
#: at the path.
_CASES = (
    [
        (part, "", None, 1, mount, path, "?x=", bound, per_line, line if part == "line" else header)
        for mount, path, bound, per_line, line, header in _BOUNDS
        + [
            (m, p, *_BOUND_OF[m], line, header)
            for m, p, line, header in _REFUSED_LINES + _ESCAPES_AT_THE_BOUND
        ]
        for part in ("line", "header")
    ]
    + [("header", "", None, 1, m, p, "", *_BOUND_OF[m], header) for m, p, header in _NO_QUERY]
    + [
        ("header", "\r\n", counts, 1, m, p, "?x=", *_BOUND_OF[m], _IN_HEADERS[m, p])
        for m, p, counts in _BLANK_AHEAD
    ]
    + [
        ("header", lead, False, 1, "/slack", f"/api/api.test?q=\x01x&pad={'a' * pad}", "?x=")
        + (*_BOUND_OF["/slack"], real)
        for lead, pad, real in _REFUSED_BEHIND_A_BLANK
    ]
    + [
        ("header", "", None, spaces, m, p, "", *_BOUND_OF[m], real)
        for m, p, spaces, real in _SPACES_AT_THE_BOUND
    ]
)


@pytest.mark.parametrize(
    "part, lead, counts, spaces, mount, path, query, bound, per_line, real", _CASES, ids=_short_id
)
def test_a_head_that_reaches_its_front_doors_bound_is_answered_as_real_answered_it(
    live_server, part, lead, counts, spaces, mount, path, query, bound, per_line, real
):
    """One byte short of the bound the head waits for more; the byte that reaches it is answered and
    the connection closed. The first read ends inside the path, before it names a vendor, and the
    second where the line's first bytes have named it, so the rest of the line comes after."""
    base_url, _ = live_server
    line = f"GET{' ' * spaces}{mount}{path}{query}"
    ahead = len(lead) if counts else 0
    if part == "line":
        head = line + "a" * (bound + _unseen(mount, path) - len(line))
    else:
        start = f"{line}{'1' if query else ''} HTTP/1.1\r\nHost: x\r\nX-A: "
        counted = len("X-A: ") if per_line else len(start) - _unseen(mount, path) + ahead
        head = start + "a" * (bound - counted)
    head = lead + head
    named = len(lead) + head_bounds.NAMED_WITHIN
    in_path = len(lead) + len("GET") + spaces + 2
    with _connect(base_url) as c:
        for start, end, wait in ((0, in_path, 0.2), (in_path, named, 0.2), (named, -1, 0.5)):
            c.sendall(head[start:end].encode("latin-1"))
            assert not select.select([c], [], [], wait)[0]
        c.sendall(head[-1:].encode("latin-1"))
        answer = _until_closed(c)
    assert _as_real(answer) == _REAL[real]


@pytest.mark.parametrize("mount, path, per_line, read, refused", _ENDED)
def test_a_head_that_ends_is_read_to_the_bound_real_read_it_to(
    live_server, mount, path, per_line, read, refused
):
    """The longest head that ends real read draws the answer the same request draws with `x=1`, and
    one a byte longer real's refusal; on a path no vendor owns, both draw that answer."""
    base_url, _ = live_server

    def head(counted: int) -> bytes:
        start = f"GET {mount}{path}?x=1 HTTP/1.1\r\nHost: x\r\nX-A: "
        fixed = len("X-A: \r") if per_line else len(start) + len("\r\n\r\n") - _unseen(mount, path)
        return (start + "a" * (counted - fixed) + "\r\n\r\n").encode()

    short = f"GET {mount}{path}?x=1 HTTP/1.1\r\nHost: x\r\n\r\n".encode()
    assert _status(base_url, head(read)) == _status(base_url, short)
    if refused is None:
        assert _status(base_url, head(read + 1)) == _status(base_url, short)
        return
    with _connect(base_url) as c:
        c.sendall(head(read + 1))
        answer = _until_closed(c)
    assert _as_real(answer) == _REAL[refused]


#: The prefix, the path and the target length at which each front door answers 414 to a request
#: line that ends past its bound, measured 2026-12-29 (UTC) with raw HTTP/1.1 on a TLS socket, no
#: credential, a cache-buster in the query and the whole head in one write (#2158).
_LINES_ENDING_PAST_THE_BOUND = [
    ("/atlassian", "/rest/api/3/myself", 33_000),
    ("/github", "/user", 69_552),
    ("/msgraph", "/v1.0/me", 41_960),
    ("/notion", "/v1/users/me", 132_072),
]


@pytest.mark.parametrize("mount, path, length", _LINES_ENDING_PAST_THE_BOUND)
def test_a_line_that_ends_past_its_bound_is_answered_as_the_bound_answers_it(
    live_server, mount, path, length
):
    """A request line whose LF comes in the piece that takes the line to its bound has ended, and
    the bound's page is its answer. Read as a line that has not, its own ` HTTP/1.1` and CR are part
    of the target, and the line's 400 came where real answered the bound's 414 (#2158). The line cut
    at its bound is the same request without the version and CR that the complete one carries, so
    the two draw the same page."""
    base_url, _ = live_server
    target = f"{mount}{path}?x=".ljust(4 + len(mount) + length, "a")
    with _connect(base_url) as c:
        c.sendall(f"GET {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        whole = _as_real(_until_closed(c))
    with _connect(base_url) as c:
        c.sendall(f"GET {target}".encode())
        cut = _as_real(_until_closed(c))
    assert whole == cut


def test_the_request_line_of_a_path_no_vendor_owns_is_not_kept():
    """Once its first bytes name no vendor, a request line is not kept for a bound to read: a read
    of 1 MiB after them leaves the line as they were."""
    head = protocol._Head()
    start = b"GET /_meta/openapi" + b"a" * 100
    assert head.read(start) is None
    assert head.read(b"a" * 2**20) is None
    assert bytes(head.request_line) == start


def _connection(reads: list[bytes]) -> tuple[list[str], list[list[str]], bool]:
    """``reads`` handed to ``backlot.protocol.Protocol`` in this process, a ``data_received`` call
    each and the app's tasks run as far as they go after each, in front of an app that answers each
    request it is handed with an empty 200: each request the app was handed (its method, path, body
    length and whether its target as sent is on the scope), the answers written after each read
    (a status line, or the :data:`_REAL` entry the answer is), and whether the connection closed."""
    seen = []

    async def app(scope, receive, send):
        body = b""
        while (message := await receive())["type"] == "http.request":
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        sent = request_target.SENT in scope
        seen.append(f"{scope['method']} {scope['path']} {len(body)} {sent}")
        headers = [(b"content-length", b"0")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b""})

    answers = []
    with in_process(app) as (served, transport, loop):
        for read in reads:
            before = len(transport.written)
            served.data_received(read)
            for _ in range(100):
                loop.run_until_complete(asyncio.sleep(0))
            written = transport.written[before:]
            starts = [m.start() for m in re.finditer(rb"HTTP/1\.(?:0|1) \d{3}", written)]
            answers.append(
                [_named(written[a:b]) for a, b in zip(starts, [*starts[1:], len(written)])]
            )
    return seen, answers, transport.closed


def _named(answer: bytes) -> str:
    """The :data:`_REAL` entry ``answer`` is, or its status line, which names one carrying a request
    id, as no bound answer here does."""
    head, _, body = answer.partition(b"\r\n\r\n")
    status_line, *lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    if "connection" in headers and not {"transfer-encoding", "x-amz-request-id"} & headers.keys():
        shape = _as_real((status_line, headers, body))
        return next((name for name, real in _REAL.items() if real == shape), status_line)
    return status_line


def _s3(counted: int, ended: bool = True, method: str = "GET") -> bytes:
    """A head on S3 of which real gets ``counted`` bytes, its `X-A` header padded to that, ended
    with its CRLF and the empty line or not."""
    start = f"{method} /s3/b/k HTTP/1.1\r\nHost: x\r\nX-A: "
    end = "\r\n\r\n" if ended else ""
    return (start + "a" * (counted + len("/s3") - len(start) - len(end)) + end).encode()


_GITHUB = b"GET /github/repos/acme/docs-site HTTP/1.1\r\nHost: x\r\n\r\n"
_GITHUB_LINE = b"GET /github/repos/acme/docs-site?x=" + b"a" * 68_552
_GITHUB_HEADER = b"GET /github/repos/acme/docs-site HTTP/1.1\r\nHost: x\r\nX-A: " + b"a" * 70_000
_CHUNKED = (
    b"POST /s3/b/k HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
    b"6\r\na\r\n\r\nb\r\n0\r\n\r\n"
)
_LENGTH = b"POST /s3/b/k HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\n\r\n\r\nx"
_GITHUB_CLOSE = b"GET /github/repos/acme/docs-site HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
_GITHUB_REFUSED = b"GET /github/repos/acme/docs-site HTTP/1.1\r\nHost: x\r\nBad Header\r\n\r\n"
_MARKDOWN_LENGTH = (
    b"POST /github/markdown HTTP/1.1\r\nHost: x\r\nContent-Length: 12\r\nX-A: chunked\r\n\r\n"
    b'{"text":"x"}'
)
_GRAPH_CHUNKED = (
    b"POST /msgraph/v1.0/me/sendMail HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: gzip, chunked\r\n\r\n"
    b'c\r\n{"text":"x"}\r\n0\r\n\r\n'
)
_GRAPH_HEADER = b"GET /msgraph/v1.0/me HTTP/1.1\r\nHost: x\r\nX-A: " + b"a" * 45_000 + b"\r\n\r\n"
_SLACK = b"GET /slack/api/api.test HTTP/1.1\r\nHost: x\r\n"
_RAW = b"GET /github/repos/acme/docs-site?q=\x01 HTTP/1.1\r\nHost: x\r\n\r\n"
_SLACK_HEADER = b"X-A: " + b"a" * 62_000 + b"\r\n\r\n"
_MARKDOWN_CHUNKED = (
    b"POST /github/markdown HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\nX-B: b\r\n\r\n"
    b'c\r\n{"text":"x"}\r\n0\r\n\r\n'
)

#: A name for a connection, its reads, and what the app is handed, the answers written after each
#: read and whether the connection closes. Each request after the first starts in a read of its own
#: or in the read the one before it ends in, after a head or after a body framed by its length or
#: chunked, and its head ends within its bound, reaches it in the line or in a header, or holds a
#: raw byte in its target, which the scope then carries as sent; a head that reaches its bound is
#: answered after each answer ahead of it. A first request a CRLF leads, its line in one read or in
#: two, has its raw byte carried as sent: api.github.com and Slack answered such a request as they
#: answer one with no CRLF (2026-11-02). Of the bodies, one of each framing holds a CRLF CRLF, one
#: framed by its length has a header reading `chunked`, one chunked has a header after its
#: `Transfer-Encoding`, and one is framed by `gzip, chunked`, which Graph read as chunked on
#: 2026-11-02. A header line of one byte, or one a CR leads, does not end a head: Slack answered a
#: header past the bound behind either at its bound on 2026-11-02. Nothing after a request that
#: closes the connection or one the parser refuses is answered, as on api.github.com (2026-11-02).
#: A head whose earlier read held 0x01 in a header value is answered at its bound once a header
#: after it passes the bound, as slack.com, api.linear.app and S3 answered it (2026-11-03).
#: A CRLF ahead of a second head on S3, a service-root GET, draws its parse 400 and closes the
#: connection, in the read that holds the head or in one before it
#: (``backlot.head_bounds.s3_leading_line``). A line of a space ahead draws S3's answer to it in
#: the read that holds the request line, the head ending there or in a read after it, and a line of
#: a CR, which the parser reads past, in a read of its own before that read; lines of a space ahead
#: count against S3's bound (``backlot.head_bounds``).
_CONNECTIONS = [
    (
        "s3 heads in reads of their own",
        [_s3(10_000), _s3(10_000, ended=False), b"\r\n\r\n", _s3(16_384, ended=False)],
        ["GET /s3/b/k 0 False"] * 2,
        [["HTTP/1.1 200 OK"], [], ["HTTP/1.1 200 OK"], ["s3"]],
        True,
    ),
    (
        "s3 two heads in one read",
        [_s3(10_000) + _s3(10_000)],
        ["GET /s3/b/k 0 False"] * 2,
        [["HTTP/1.1 200 OK"] * 2],
        False,
    ),
    (
        "s3 a head at the bound starting in the read before",
        [_s3(10_000) + _s3(16_384)[:30], _s3(16_384)[30:]],
        ["GET /s3/b/k 0 False"] * 2,
        [["HTTP/1.1 200 OK"], ["HTTP/1.1 200 OK"]],
        False,
    ),
    (
        "s3 a head past the bound starting in the read before",
        [_s3(100) + _s3(20_000)[:30], _s3(20_000)[30:]],
        ["GET /s3/b/k 0 False"],
        [["HTTP/1.1 200 OK"], ["s3"]],
        True,
    ),
    (
        "s3 a head past the bound in the same read",
        [_s3(100) + _s3(20_000)],
        ["GET /s3/b/k 0 False"],
        [["HTTP/1.1 200 OK", "s3"]],
        True,
    ),
    (
        "s3 a head past the bound in the same read, not ended",
        [_s3(100) + _s3(20_000, ended=False)],
        ["GET /s3/b/k 0 False"],
        [["HTTP/1.1 200 OK", "s3"]],
        True,
    ),
    (
        "s3 a head past the bound behind two",
        [_s3(100) + _s3(100) + _s3(20_000, ended=False)],
        ["GET /s3/b/k 0 False"] * 2,
        [["HTTP/1.1 200 OK"] * 2 + ["s3"]],
        True,
    ),
    (
        "s3 a head past the bound after a body by its length",
        [_LENGTH + _s3(20_000, ended=False)],
        ["POST /s3/b/k 5 False"],
        [["HTTP/1.1 200 OK", "s3"]],
        True,
    ),
    (
        "s3 a head past the bound after a chunked body",
        [_CHUNKED + _s3(20_000, ended=False)],
        ["POST /s3/b/k 6 False"],
        [["HTTP/1.1 200 OK", "s3"]],
        True,
    ),
    (
        "s3 a head past the bound after a chunked body's last byte",
        [_CHUNKED[:-1], _CHUNKED[-1:] + _s3(20_000, ended=False)],
        ["POST /s3/b/k 6 False"],
        [[], ["HTTP/1.1 200 OK", "s3"]],
        True,
    ),
    (
        "s3 a CRLF ahead of the second head in the same read",
        [_s3(100) + b"\r\n" + _S3_GET],
        ["GET /s3/b/k 0 False"],
        [["HTTP/1.1 200 OK", "HTTP/1.1 400 Bad Request"]],
        True,
    ),
    (
        "s3 a CRLF ahead of the second head in a read of its own",
        [_s3(100), b"\r\n", _S3_GET],
        ["GET /s3/b/k 0 False"],
        [["HTTP/1.1 200 OK"], [], ["HTTP/1.1 400 Bad Request"]],
        True,
    ),
    (
        "s3 a line of a space ahead, the head ending in a read after its request line",
        [b" \r\nGET /s3/?_=probe HTTP/1.1\r\nHost: x\r\n", b"Connection: close\r\n\r\n"],
        [],
        [[], ["HTTP/1.1 400 Bad Request"]],
        True,
    ),
    (
        "s3 a line of a CR in a read of its own",
        [b"\r\r\n", _S3_CLOSE],
        [],
        [[], ["HTTP/1.1 400 Bad Request"]],
        True,
    ),
    (
        "s3 a line of a space ahead of the second head in the same read",
        [b"GET /s3/?_=probe HTTP/1.1\r\nHost: x\r\n\r\n \r\n" + _S3_CLOSE],
        ["GET /s3/ 0 False"],
        [["HTTP/1.1 200 OK", "HTTP/1.1 400 Bad Request"]],
        True,
    ),
    *[
        (
            f"s3 {lines:,} lines of a space ahead of a service-root GET",
            [b" \r\n" * lines + _S3_REAL_GET],
            [],
            [[answer]],
            True,
        )
        for lines, answer in [(5_000, "HTTP/1.1 400 Bad Request"), (5_440, "s3")]
    ],
    (
        "github a line past the bound in the same read",
        [_GITHUB + _GITHUB_LINE],
        ["GET /github/repos/acme/docs-site 0 False"],
        [["HTTP/1.1 200 OK", "github 414"]],
        True,
    ),
    (
        "github a header past the bound starting in the read before",
        [_GITHUB + _GITHUB_HEADER[:30], _GITHUB_HEADER[30:] + b"\r\n\r\n"],
        ["GET /github/repos/acme/docs-site 0 False"],
        [["HTTP/1.1 200 OK"], ["github 431"]],
        True,
    ),
    (
        "github a header past the bound behind a request that closes the connection",
        [_GITHUB_CLOSE + _GITHUB_HEADER + b"\r\n\r\n"],
        ["GET /github/repos/acme/docs-site 0 False"],
        [["HTTP/1.1 200 OK"]],
        True,
    ),
    (
        "github a request behind one the parser refuses in the same read",
        [_GITHUB_REFUSED + _GITHUB],
        [],
        [["HTTP/1.1 400 Bad Request"]],
        True,
    ),
    (
        "github a header past the bound after a body by its length, a header reading chunked",
        [_MARKDOWN_LENGTH + _GITHUB_HEADER + b"\r\n\r\n"],
        ["POST /github/markdown 12 False"],
        [["HTTP/1.1 200 OK", "github 431"]],
        True,
    ),
    (
        "github a header past the bound after a chunked body, a header after its coding",
        [_MARKDOWN_CHUNKED + _GITHUB_HEADER + b"\r\n\r\n"],
        ["POST /github/markdown 12 False"],
        [["HTTP/1.1 200 OK", "github 431"]],
        True,
    ),
    (
        "graph a header past the bound after a chunked body framed by gzip, chunked",
        [_GRAPH_CHUNKED + _GRAPH_HEADER],
        ["POST /msgraph/v1.0/me/sendMail 12 False"],
        [["HTTP/1.1 200 OK", "graph 400"]],
        True,
    ),
    (
        "slack a header past the bound behind a header line of one byte",
        [_SLACK + b"x\n" + _SLACK_HEADER],
        [],
        [["slack"]],
        True,
    ),
    (
        "slack a header past the bound behind a header line a CR leads",
        [_SLACK + b"\rx\r\n" + _SLACK_HEADER],
        [],
        [["slack"]],
        True,
    ),
    *[
        (
            f"{door} a header past the bound after a control byte in an earlier read",
            [start + b"X-A: a\x01b\r\n", b"X-B: " + b"a" * size],
            [],
            [[], [answer]],
            True,
        )
        for door, start, size, answer in [
            ("slack", _SLACK, 62_000, "slack"),
            ("linear", b"GET /linear/graphql HTTP/1.1\r\nHost: x\r\n", 140_000, "cloudflare 400"),
            ("s3", b"GET /s3/b/k HTTP/1.1\r\nHost: x\r\n", 20_000, "s3"),
        ]
    ],
    (
        "github a raw byte in the target in the same read",
        [_GITHUB + _RAW],
        [
            "GET /github/repos/acme/docs-site 0 False",
            "GET /github/repos/acme/docs-site 0 True",
        ],
        [["HTTP/1.1 200 OK"] * 2],
        False,
    ),
    (
        "github a raw byte in the target behind a CRLF",
        [b"\r\n" + _RAW],
        ["GET /github/repos/acme/docs-site 0 True"],
        [["HTTP/1.1 200 OK"]],
        False,
    ),
    (
        "github a raw byte in the target behind a CRLF, the line in two reads",
        [b"\r\n" + _RAW[:40], _RAW[40:]],
        ["GET /github/repos/acme/docs-site 0 True"],
        [[], ["HTTP/1.1 200 OK"]],
        False,
    ),
]


def test_each_request_on_a_connection_is_counted_from_its_own_start():
    got = {label: _connection(reads) for label, reads, *_ in _CONNECTIONS}
    assert got == {label: tuple(expected) for label, _, *expected in _CONNECTIONS}


#: A body longer than the bound after a head that ends, on Graph, whose bound refuses a head at its
#: end, and on Notion, behind a line bound: the prefix, the path and the body's length, as
#: ``backlot.head_bounds`` has them measured.
_BODIES = [
    ("/msgraph", "/v1.0/me", 50_000),
    ("/notion", "/v1/search", 140_000),
]


@pytest.mark.parametrize("mount, path, size", _BODIES)
def test_a_body_after_the_head_is_not_counted(live_server, mount, path, size):
    """The long body is answered as the ten-byte one, by status line and `Content-Type`; the CR and
    the LF that end the head come in two reads, the body with the LF."""
    base_url, _ = live_server

    def answer(length: int) -> tuple[bytes, bytes | None]:
        head = (
            f"POST {mount}{path} HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\n\r"
        )
        with _connect(base_url) as c:
            c.sendall(head.encode())
            assert not select.select([c], [], [], 0.2)[0]
            c.sendall(b"\n" + b"a" * length)
            reader = c.makefile("rb")
            status_line = reader.readline()
            while (line := reader.readline()) not in (b"\r\n", b""):
                if line.lower().startswith(b"content-type:"):
                    return status_line, line
            return status_line, None

    assert answer(size) == answer(10)


@pytest.fixture(scope="module")
def recording_server():
    """``backlot.protocol.Protocol`` served in this process in front of an app that keeps the path
    of each request it is handed and answers 200."""
    seen: list[str] = []

    async def app(scope, receive, send):
        if scope["type"] == "http":
            seen.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})

    config = uvicorn.Config(app, port=0, http=protocol.Protocol, lifespan="off", log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", seen
    server.should_exit = True
    thread.join()


def test_a_head_answered_at_its_bound_never_reaches_the_app(recording_server):
    """A head that ends at Graph's bound is refused in the read that ends it, and the app runs only
    the request sent after it."""
    base_url, seen = recording_server
    seen.clear()
    start = "GET /msgraph/v1.0/me HTTP/1.1\r\nHost: x\r\nX-A: "
    head = start + "a" * (40_960 + len("/msgraph") - len(start) - len("\r\n\r\n")) + "\r\n\r\n"
    with _connect(base_url) as c:
        c.sendall(head.encode())
        answer = _until_closed(c)
    assert _as_real(answer) == _REAL["graph 400"]
    assert _status(base_url, b"GET /msgraph/v1.0/me HTTP/1.1\r\nHost: x\r\n\r\n") == 200
    assert seen == ["/msgraph/v1.0/me"]
