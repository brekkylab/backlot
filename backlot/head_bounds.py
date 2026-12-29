"""Where each vendor's front door stops reading a request head that has not ended, and what it
answers there. :mod:`backlot.protocol` reads each head against the :class:`Bound` that :func:`bound`
gives for the path its request line names.

A front door bounds either the whole head, every byte of it that has arrived, or each line of it,
the bytes before the line's LF with the CR among them (:attr:`Bound.per_line`). Once that many have
arrived it answers and closes the connection, with a page that turns on whether the bound was
reached in the request line or in the headers, or with its refusal of a request line it refuses
ahead of the bound (:meth:`Bound.refused`). A head whose last byte, the LF that ends it, is the
bound's last gets past a head bound unless :attr:`Bound.refuses_its_end`; a line bound counts no LF,
so a line holding that many bytes is refused whether its LF follows or not. A bound answer is the
front door's status line, `Content-Type` and body, with `Content-Length` and `Connection: close`,
and none of the front door's other headers (`Server`, `Date`, `Via`, `Cache-Control`,
`Referrer-Policy` and the request ids), but on Jira Cloud, whose pages carry CloudFront's four
(``backlot.errors.atlassian.cloudfront_headers``). The S3 leading-line refusals below carry a
request id, and the parse 400 the extended id and a chunked body.

Bytes are counted as the client sent them but for the prefix a path starts with here and real never
receives (``backlot.request_target.front_door``): the head real gets is that much shorter. Where the
path is the prefix alone, real gets `/` in its place, and that byte is counted (Slack's `/`,
measured on 2026-11-01). The rest of the head is counted as sent, `Host` and all, and so are the
empty lines ahead of the request line, which httptools skips, but on Slack and Google
(:attr:`Bound.counts_blank`), and on S3 the other lines ahead of it: on 2026-11-28 a GET of 84
bytes behind 5,000 lines of a space, 15,084 bytes in all, drew the parse 400, and behind 5,440,
16,404 bytes, the bound's 400. With a CRLF there, measured on 2026-11-02 as the bounds below were, a
request line and headers two bytes short of the bound were refused on GitHub, Graph and S3 and three
short waited; on Slack and Google, and on Jira Cloud and Notion, whose bound is a line's, a byte
short waited and the bound's length was refused. A path no vendor owns has no bound.

Measured on 2026-10-29 with each request written to a TLS socket by hand and cache-busted: each sent
exactly N bytes and then waited for an answer (six seconds, four on api.github.com, which closes a
head it has had no byte of for about five), and N was bisected for a request line with no LF
(`GET <path>?_=<r>&x=aaa…`) and for a header with none (`X-A: aaa…` after a complete request line,
`Host`, `User-Agent` and `Connection`). A 1,000-byte header line before `X-A` moved the bound of
Jira Cloud and of the four behind Cloudflare by 1,000, which makes theirs line bounds. The same
requests with their LF and the end of the head, bisected the same day, showed how five of the bounds
take a head that ends: on Slack, Google and S3 one of the bound's length is read and one byte longer
is refused, on Graph one of the bound's length is refused, and on Cloudflare a request line of
131,071 bytes before its LF is read and one of 131,072 refused, and a header line the same on Linear
and Fireflies. GitHub's and Jira Cloud's ended heads met a lower bound first; GitHub's bound is
taken to read one as Slack's does. A body after a head that ended, 50,000 bytes on Graph and 140,000
on Notion, drew the status line and `Content-Type` a body of ten bytes drew.
"""

from __future__ import annotations

import dataclasses
import re
import urllib.parse

from backlot import errors, request_target
from backlot.routers import s3

#: How much of the request line :func:`bound` is given, unless the line ends sooner: the longest
#: method httptools reads (`UNSUBSCRIBE`), a space and the longest prefix a vendor is named by
#: (``backlot.request_target.front_door``) fit in it.
NAMED_WITHIN = 64

#: The most bytes one TLS record holds, and so the size of the pieces a head written at once
#: reaches a front door in.
PIECE = 16_384


@dataclasses.dataclass(frozen=True)
class Bound:
    """One front door's bound on a head and its two answers."""

    #: The bytes the front door reads, of the head or of a line, before it answers.
    limit: int
    #: Whether :attr:`limit` bounds each line rather than the whole head.
    per_line: bool
    #: Whether a head of :attr:`limit` bytes is refused where its last byte ends it.
    refuses_its_end: bool
    #: The answer to a request line that reaches the bound.
    in_line: bytes
    #: The answer to a header that reaches it.
    in_headers: bytes
    #: Whether :attr:`limit` counts the CRLFs and LFs a client sends before a request line.
    counts_blank: bool = True
    #: The bytes of the request line real never receives (the module docstring says which).
    mount: int = 0
    #: The front door, as ``backlot.request_target.front_door`` names it.
    door: str = ""

    def answer(
        self, size: int, blank: int, line: int, in_request_line: bool, ended: bool
    ) -> bytes | None:
        """The answer to a head of which ``size`` bytes have arrived, ``blank`` of them in empty
        lines ahead of the request line and ``line`` in the line they end in and before its LF,
        ``ended`` where the last is the LF that ends the head; or ``None`` while it is within the
        bound."""
        if self.per_line:
            read = line - self.mount if in_request_line else line
        elif ended and not self.refuses_its_end:
            return None
        else:
            read = size - self.mount - (0 if self.counts_blank else blank)
        if read < self.limit:
            return None
        return self.in_line if in_request_line else self.in_headers

    def refused(self, line: bytes, ended: bool, blank: int) -> bytes | None:
        """``backlot.request_target.refused_in_the_line``'s answer to ``line`` at this bound, as
        :func:`written` sends it, ``ended`` where its LF came and ``blank`` as :meth:`answer` takes
        it. ``ahead`` is read off the pieces a head written at once is cut into, from the first byte
        written, the empty lines' included, and a bound that does not count those lines is reached
        that many bytes later: on Slack, with a CRLF, an LF, or 4,096 or 4,200 bytes of CRLFs ahead
        of the line, its LF at the last byte of the piece before the bound's drew the line's 400 and
        at the first byte of the bound's piece the bound's 431 (2026-11-02, twice each). A line
        bound, longer than a :data:`PIECE`, is reached in a piece after the one holding the LF of
        the line before. Only a head written at once is read so: real reads the pieces a client
        wrote, and on Slack, with the LF at byte 49,153, a head written in writes of 1,000 or 4,000
        bytes drew the line's 400 where one written at once drew the bound's 431 (2026-11-02, twice
        each)."""
        reached = self.limit - 1 + (0 if self.counts_blank else blank)
        ahead = ended and (
            self.per_line or (blank + len(line) - self.mount) // PIECE < reached // PIECE
        )
        refused = request_target.refused_in_the_line(self.door, line, ended, ahead)
        return None if refused is None else written(*refused)


def written(
    status_line: str,
    media_type: str | None,
    body: bytes,
    headers: dict[str, str] | None = None,
    *,
    chunked: bool = False,
) -> bytes:
    """``body`` as a front door sends it here, with ``headers`` after `Content-Type`.
    The framing header is `Transfer-Encoding: chunked` when ``chunked`` is set and
    `Content-Length` otherwise."""
    head = f"{status_line}\r\n"
    if media_type is not None:
        head += f"Content-Type: {media_type}\r\n"
    for name, value in (headers or {}).items():
        head += f"{name}: {value}\r\n"
    if chunked:
        head += "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        chunk = f"{len(body):x}\r\n".encode() + body + b"\r\n" if body else b""
        return head.encode() + chunk + b"0\r\n\r\n"
    return f"{head}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body


def s3_leading_line(line: bytes, empty: bool = False) -> bytes:
    """Amazon S3's parse 400 to a head with lines ahead of its request line, ``line``, which seeds
    its ids, or where ``empty`` its empty 400, which carries the parse 400's request id alone.
    Measured anonymously on s3.us-east-1.amazonaws.com (UTC). On 2026-11-26 a CRLF or an LF, each
    pair of them and three, five and twenty CRLFs ahead of a service-root GET drew the parse 400,
    and one CRLF drew it ahead of each of the other requests sent, among them HTTP/1.0, lines
    ended by a bare LF, `HEAD` (with the body), `PUT`, `POST`, `DELETE`, `OPTIONS`, `FOOBAR`, a
    missing bucket, a key in it and a signed request, and ahead of the second request on a
    connection. On 2026-11-28, ahead of a service-root GET, a line of a space, two spaces, a space
    and a tab, `x`, `~` or `GET` drew it too, and the empty 400 came where the first line's bytes
    before its first space held a byte that is not a token character (a tab, a CR, 0x00, 0x01,
    0x0B, 0x0C, 0x1F, 0x7F, 0xE9, `"`, `@` or `(`) or a line ahead held 0x00 or a CR no LF
    followed; a tab, 0x01, 0x0B, 0xE9 or `"` leading a later line drew the parse 400. Real answered
    once the head had ended and closed the connection. ``tests/test_head_bounds.py`` holds the
    requests."""
    method, _, rest = line.rstrip(b"\r").partition(b" ")
    path, _, query = rest.rpartition(b" ")[0].partition(b"?")
    request_id, host_id = s3.request_ids(
        method.decode("latin-1"),
        (path.removeprefix(b"/s3") or b"/").decode("latin-1"),
        query.decode("latin-1"),
    )
    request_id = errors.s3.parse_request_id(request_id)
    if empty:
        return written("HTTP/1.1 400 Bad Request", None, b"", {"x-amz-request-id": request_id})
    body = (
        '<?xml version="1.0" encoding="UTF-8"?><Error><Code>BadRequest</Code>'
        "<Message>An error occurred when parsing the HTTP request.</Message>"
        f"<RequestId>{request_id}</RequestId><HostId>{host_id}</HostId></Error>"
    ).encode()
    return written(
        "HTTP/1.1 400 Bad Request",
        "application/xml",
        body,
        {"x-amz-request-id": request_id, "x-amz-id-2": host_id},
        chunked=True,
    )


#: GitHub's two pages, `text/html` with no charset.
GITHUB_PAGE_414 = (
    b"<html><body><h1>414 URI Too Long</h1>\n"
    b"The URI provided was too long for the server to process.\n</body></html>\n"
)
GITHUB_PAGE_431 = (
    b"<html><body><h1>431 Request Header Fields Too Large</h1>\n"
    b"Request Header Fields Too Large.\n</body></html>\n"
)

#: Google's page, the same on www, gmail, docs, sheets and slides.googleapis.com.
GOOGLE_PAGE_413 = request_target.google_page(
    413,
    "Request Entity Too Large",
    b"Your client issued a request that was too large.\n <script>\n  (function() { var c=function"
    b'(a,d,b){a=a+"=deleted; path="+d;b!=null&&(a+="; domain="+b);document.cookie=a+"; expires=Thu,'
    b' 01 Jan 1970 00:00:00 GMT"};var g=function(a){var d=e,b=location.hostname;c(d,a,null);'
    b'c(d,a,b);for(var f=0;;){f=b.indexOf(".",f+1);if(f<0)break;c(d,a,b.substring(f+1))}};var h;'
    b"if(unescape(encodeURI(document.cookie)).length>4E3){for(var k=document.cookie.split"
    b'(";"),l=[],m=0;m<k.length;m++){var n=k[m].match(/^\\s*([^=]+)/);n&&l.push(n[1])}for(var p=0;'
    b'p<l.length;p++){var q=void 0,e=l[p];g("/");for(var r=location.pathname,t=0;;){t=r.indexOf'
    b'("/",t+1);if(t<0)break;q=r.substring(0,t);g(q);g(q+"/")}r.charAt(r.length-1)!="/"&&(g(r),'
    b'g(r+"/"))}h=!0}else h=!1;\nh&&setTimeout(function(){if(history.replaceState){var a=location'
    b'.href;history.replaceState(null,"","/");location.replace(a)}},1E3); })();\n\n</script>\n'
    b" <ins>That\xe2\x80\x99s all we know.</ins>\n",
)

#: Cloudflare's two pages, for the `cloudflare` door of ``backlot.request_target.front_door``,
#: `text/html` with no charset.
CLOUDFLARE_PAGE_414 = (
    b"<html>\r\n<head><title>414 Request-URI Too Large</title></head>\r\n<body>\r\n"
    b"<center><h1>414 Request-URI Too Large</h1></center>\r\n<hr><center>cloudflare</center>\r\n"
    b"</body>\r\n</html>\r\n"
)
CLOUDFLARE_PAGE_HEADER = (
    b"<html>\r\n<head><title>400 Request Header Or Cookie Too Large</title></head>\r\n<body>\r\n"
    b"<center><h1>400 Bad Request</h1></center>\r\n"
    b"<center>Request Header Or Cookie Too Large</center>\r\n"
    b"<hr><center>cloudflare</center>\r\n</body>\r\n</html>\r\n"
)

#: Graph's pages' `Content-Type`.
GRAPH_TYPE = "text/html; charset=us-ascii"
_SLACK_431 = written(
    "HTTP/1.1 431 Request Header Fields Too Large", "text/plain", b"Request Header Fields Too Large"
)
_GOOGLE_413 = written(
    "HTTP/1.0 413 Request Entity Too Large", "text/html; charset=UTF-8", GOOGLE_PAGE_413
)
_S3_400 = written("HTTP/1.1 400 Bad Request", None, b"")

#: Each front door's bound but Jira Cloud's (:func:`bound`).
_BOUNDS = {
    "github": Bound(
        68_552,
        per_line=False,
        refuses_its_end=False,
        in_line=written("HTTP/1.1 414 URI Too Long", "text/html", GITHUB_PAGE_414),
        in_headers=written(
            "HTTP/1.1 431 Request Header Fields Too Large", "text/html", GITHUB_PAGE_431
        ),
    ),
    "slack": Bound(
        61_440,
        per_line=False,
        refuses_its_end=False,
        in_line=_SLACK_431,
        in_headers=_SLACK_431,
        counts_blank=False,
    ),
    "google": Bound(
        65_536,
        per_line=False,
        refuses_its_end=False,
        in_line=_GOOGLE_413,
        in_headers=_GOOGLE_413,
        counts_blank=False,
    ),
    "cloudflare": Bound(
        131_072,
        per_line=True,
        refuses_its_end=False,
        in_line=written("HTTP/1.1 414 Request-URI Too Large", "text/html", CLOUDFLARE_PAGE_414),
        in_headers=written("HTTP/1.1 400 Bad Request", "text/html", CLOUDFLARE_PAGE_HEADER),
    ),
    "s3": Bound(
        16_384,
        per_line=False,
        refuses_its_end=False,
        in_line=_S3_400,
        in_headers=_S3_400,
    ),
    "graph": Bound(
        40_960,
        per_line=False,
        refuses_its_end=True,
        in_line=written(
            "HTTP/1.1 414 Request-URI Too Long",
            GRAPH_TYPE,
            request_target.graph_page(
                414, "Request URL Too Long", "Request URL Too Long", "The request URL is too long."
            ),
        ),
        in_headers=written(
            "HTTP/1.1 400 Bad Request",
            GRAPH_TYPE,
            request_target.graph_page(
                400,
                "Bad Request",
                "Bad Request - Request Too Long",
                "The size of the request headers is too long.",
            ),
        ),
    ),
}


def bound(start: bytes) -> Bound | None:
    """The bound on a head whose request line starts ``start``, read off the path in it as the
    vendor reads it (``backlot.request_target.backslashes_read``), or ``None`` where no vendor owns
    the path. Jira Cloud's is built here, its page naming the request."""
    method, _, target = start.partition(b" ")
    sent = re.split(rb"[? ]", target.lstrip(b" "), maxsplit=1)[0]
    path = sent.decode("latin-1")
    unquoted = urllib.parse.unquote(request_target.backslashes_read(sent).decode("latin-1"))
    named = request_target.front_door(unquoted)
    if named is None:
        return None
    door, prefix = named
    mount = len(prefix) - 1 if prefix and unquoted == prefix else len(prefix)
    if door == "atlassian":
        line, headers = (
            written(
                status_line,
                "text/html",
                errors.atlassian.cdn_page(status, method.decode("latin-1"), path).encode(),
                errors.atlassian.cloudfront_headers(status, method.decode("latin-1"), path),
            )
            for status, status_line in (
                (414, "HTTP/1.1 414 Request-URI Too Large"),
                (494, "HTTP/1.1 494 "),
            )
        )
        return Bound(32_768, True, False, line, headers, mount=mount, door=door)
    return dataclasses.replace(_BOUNDS[door], mount=mount, door=door)
