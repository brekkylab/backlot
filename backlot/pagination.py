"""Per-scheme pagination helpers.

Each vendor exposes a different native pagination contract. All of them reduce to an
integer offset over a stably-ordered result set; these helpers translate between that
offset and the vendor's token/header representation.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Annotated
from urllib.parse import quote, quote_plus

from fastapi import Query
from pydantic import BeforeValidator

# --- opaque offset cursor (Slack next_cursor, Gmail/Drive pageToken, Jira token) ---


def _bind_digest(bind: str) -> str:
    """The short digest a query-bound cursor carries: the first 16 hex characters of the
    query's SHA-256, enough that two queries do not collide by accident and short enough
    that the token stays one opaque string."""
    return hashlib.sha256(bind.encode()).hexdigest()[:16]


def encode_cursor(offset: int, *, bind: str | None = None) -> str:
    """The offset as an opaque token, bound to ``bind`` when one is given: a token minted
    for one query is refused for another (see :func:`decode_cursor_or_none`). With no
    binding the token is exactly the ``o:<offset>`` string it always was, so the other
    vendors' cursors do not change shape."""
    if bind is None:
        return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode()
    return base64.urlsafe_b64encode(f"o:{offset}:{_bind_digest(bind)}".encode()).decode()


def decode_cursor(token: str | None) -> int:
    """The offset a page token names, or 0 for anything that does not decode — for the sources
    whose API restarts the crawl rather than reporting a bad cursor. Slack does report one, hence
    :func:`decode_cursor_or_none`; the decoding itself is shared."""
    offset = decode_cursor_or_none(token)
    return 0 if offset is None else offset


def decode_cursor_or_none(token: str | None, *, bind: str | None = None) -> int | None:
    """Like ``decode_cursor``, but ``None`` for a token that does not decode. Slack answers
    ``invalid_cursor``; silently restarting at page 0 makes a client with a corrupted cursor loop
    on the first page instead of failing.

    With ``bind`` given, the token must also carry that query's digest: a token minted for
    one query is ``None`` for another, even one that differs only in whitespace or in an
    added `ORDER BY`. Jira's `search/jql` binds its tokens to the JQL that minted them
    (measured on Jira Cloud 2026-11-28, see ``routers.atlassian.jira_search``); the other
    vendors' tokens carry no binding and decode exactly as before."""
    if not token:
        return 0
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    if not raw.startswith("o:"):
        return None
    parts = raw[2:].split(":")
    if bind is None:
        # A bound token is still a cursor: its offset answers without a binding, and a
        # second part that is not a digest (16 hex characters) is not a bound token at
        # all, so `o:3:xyz` stays undecodable as before.
        if len(parts) == 1:
            offset = parts[0]
        elif (
            len(parts) == 2
            and len(parts[1]) == 16
            and all(c in "0123456789abcdef" for c in parts[1])
        ):
            offset = parts[0]
        else:
            return None
    else:
        if len(parts) != 2 or parts[1] != _bind_digest(bind):
            return None
        offset = parts[0]
    try:
        return max(0, int(offset))
    except ValueError:
        return None


def next_cursor(offset: int, page_len: int, total: int) -> str:
    """Slack-style next_cursor: empty string when there are no more results."""
    nxt = offset + page_len
    return encode_cursor(nxt) if nxt < total else ""


def next_page_token(
    offset: int, page_len: int, total: int, *, bind: str | None = None
) -> str | None:
    """Google/Jira-style token: omitted (None) when exhausted. ``bind`` is passed through
    to :func:`encode_cursor`, so a bound token is minted for the query that asked for it."""
    nxt = offset + page_len
    return encode_cursor(nxt, bind=bind) if nxt < total else None


# --- GraphQL sources ------------------------------------------------------------
# The two GraphQL vendors disagree on pagination shape — Linear pages a Relay connection
# (``first``/``after`` -> ``{nodes, pageInfo}``) while Fireflies is plain offset paging
# (``limit``/``skip``) — so only the parts that genuinely coincide live here: the opaque
# cursor above (Linear's ``after`` is an offset cursor like every other source's token) and
# the page-size clamp below. The response shapes stay in each vendor's resolvers.


def clamp_limit(limit: int | None, default: int, maximum: int) -> int:
    """Page size with the vendor's default and hard cap applied (Fireflies caps at 50)."""
    n = limit if limit and limit > 0 else default
    return min(n, maximum)


# --- GitHub: page/per_page + RFC5988 Link header --------------------------------


def _absorb_page(v):
    """A page parameter's value, or ``None`` for one that will not parse.

    Real GitHub refuses no value on its listings and on every search but code search: `per_page=0`,
    `per_page=abc`, `page=0`, `page=-1` and `page=abc` are each a 200 with the defaults applied, and
    a `per_page` over the cap is a 200 at the cap (measured against a public repository's issue
    listing; the same five values are a 200 on `/repos/{o}/{r}/tags`, `/user/repos`,
    `/search/issues`, `/search/repositories`, `/search/users`, `/search/commits`, `/search/labels`
    and `/search/topics`, 2026-09-06). Refusing them would hand a paginator computing an edge value a
    hard error where production absorbs it. The tenth measured surface, `/search/code`, is the
    one that refuses, and it refuses before this validator's answer matters: see
    :func:`github_code_search_query_refusal`, which that route asks first.

    A `BeforeValidator` rather than a `str` annotation: the parameter stays an integer in the
    OpenAPI schema, which is what real's own spec declares, so the tolerance is in the runtime
    where real has it and not in the contract where real does not.
    """
    if v is None or isinstance(v, int):
        return v
    if isinstance(v, str):
        # Leading zeros are dropped before the parse, not by it: Python refuses to convert a
        # string of more than 4300 digits at all, and real reads `0000…05` as 5 however many zeros.
        v = v.lstrip("0") or "0"
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


#: A GitHub `page`/`per_page` query parameter. Declared per route as `page: PageParam = None`.
#: Only the GitHub surface uses it — the other vendors' answers to an unparseable page value are
#: not measured, and a helper that spread this tolerance to them would be asserting they share it.
PageParam = Annotated[int | None, BeforeValidator(_absorb_page), Query()]

#: How deep a GitHub search pages: real serves the first 1000 results of a search and refuses a
#: page past them with a 422 (measured 2026-09-06 on `/search/issues`, `/search/code` and
#: `/search/repositories`), whatever the total. Where exactly the refusal falls differs by route,
#: see :func:`github_search_depth_refused`; this is the number both share, and what caps a `last`
#: link, see :func:`github_search_last_page`. The one name for it, so a test that lowers it lowers
#: the 422 and the `Link` together.
GITHUB_SEARCH_RESULT_CAP = 1000


def github_search_last_page(per_page: int) -> int:
    """The deepest page a search's `last` link names, ``ceil(1000 / per_page)``.

    Measured on api.github.com on 2026-09-06: an issue search of 2.8 million results links last=10
    at `per_page=100`, 34 at 30 and 143 at 7, and a code search of 294 million the same three plus
    1000 at `per_page=1`. Whether that page is one the route serves is the route's own rule (see
    :func:`github_search_depth_refused`): it is for the issue search, and for code search at 30 or
    7 a page it is the page the route refuses.
    """
    return -(-GITHUB_SEARCH_RESULT_CAP // per_page)


def github_search_depth_refused(page: int, per_page: int, *, code: bool) -> bool:
    """Whether real refuses this page of a search as past the first 1000 results.

    The two search backends draw the line differently (measured 2026-09-06 on an issue search of
    2,813,432 results and a code search of 294,649,856, and on an 846- and a 44-result search).
    `/search/issues` refuses the page that STARTS past 1000, ``(page - 1) * per_page >= 1000``: at
    30 a page, page 34 (results 991 to 1020) is served in full and page 35 refused; at 7 a page,
    143 (995 to 1001) is served and 144 refused; at 100 a page, 10 is served and 11 refused, and the
    846-result search refuses page 11 just the same after serving page 10 empty.
    `/search/repositories` answers as the issue search does. `/search/code` refuses the page that
    would REACH past 1000, ``page * per_page > 1000``: page 33 at 30 is served and 34 refused, 142
    at 7 served and 143 refused, 1000 at 1 served and 1001 refused. Both take the size the route
    APPLIES, so a `per_page` over the cap is measured at the cap. The total never enters.
    """
    if code:
        return page * per_page > GITHUB_SEARCH_RESULT_CAP
    return (page - 1) * per_page >= GITHUB_SEARCH_RESULT_CAP


#: The largest `page` / `per_page` value real's code search parses: it deserializes both into an
#: unsigned 32-bit integer, so 4294967295 is a 200 and 4294967296 the "number too large" refusal.
GITHUB_CODE_SEARCH_PAGE_MAX = 4_294_967_295


_ASCII_DIGITS = frozenset("0123456789")


def github_code_search_query_refusal(query_params) -> str | None:
    """The body of the 400 real's `/search/code` answers for a query string it cannot deserialize,
    or ``None`` when it would deserialize it: a `page` / `per_page` that is not an unsigned 32-bit
    integer, `q`, `page` or `per_page` given twice, or no `q` at all.

    A missing `q` is the 53-byte line ``Failed to deserialize query string: missing field `q` ``,
    measured against api.github.com on 2026-11-21 from 19:53 to 20:02 UTC. It is reported after the
    parse of `page` / `per_page` and a duplicate field, which still come first in query-string
    order, so `per_page=abc` with no `q` is the invalid-digit line and not this one.

    Of the ten GitHub surfaces measured (see :func:`_absorb_page`) code search is the one that
    refuses a page value, and it refuses in a shape no other GitHub error has: status 400,
    `content-type: text/plain; charset=utf-8`, no JSON envelope, and a body that is a Rust
    deserializer's own message (measured against api.github.com on 2026-09-06 and 2026-09-07 with
    `q=repo:psf/requests+def`). The number is parsed as Rust parses a `u32` from a string, an
    optional single `+` and then one or more ASCII digits:

    * a value that is not that, `abc`, `-1`, `1.5`, `5abc`, `1e2`, ` 5` (which is how an unencoded
      `+5` arrives), a `+` on its own, `++5`, and the Arabic-Indic `١` or fullwidth `１` that
      Python's ``int`` would read as 1, is `Failed to deserialize query string: per_page: invalid
      digit found in string`, while an encoded `%2B5` is a 200 served at 5 and `page=%2B2` is
      page 2;
    * an empty value is `… per_page: cannot parse integer from empty string`;
    * a value over 4294967295 is `… per_page: number too large to fit in target type`, however
      long it is (5000 digits are that line, not a length refusal), and 4294967295 itself is a
      200; leading zeros do not count towards the size, so 5000 zeros are a 200 as `0` is;
    * the parameter given twice is `… duplicate field `per_page``, reported at the second
      occurrence, so `per_page=5&per_page=abc` is the duplicate and `per_page=abc&per_page=5` the
      invalid digit; `q` given twice is `duplicate field `q`` the same way, a blank `q=&q=`
      included, where `sort` given twice changes nothing;
    * `page` answers the same lines with `page:` in place of `per_page:`.

    The first failure in query-string order is the one reported (`page=abc&per_page=abc` names
    `page`, the reverse names `per_page`, `q=a&per_page=abc&q=b` names `per_page`), it comes before
    `q` is looked at (a blank `q` beside `per_page=abc` is this 400, not the 422), and it is only the
    deserialization: `0` and `01` are a 200, as is `per_page=101` (served at the cap), and
    `sort=abc`, `order=abc` or an unknown parameter beside a good page value change nothing. The
    other nine surfaces absorb these values, which is what :func:`_absorb_page` is for; that
    validator still runs on this route and its answer is unused when this function refuses, so the
    parameter stays an integer in the OpenAPI slice, as real's spec declares it, on this route as on
    the others.
    """
    seen: set[str] = set()
    for key, value in query_params.multi_items():
        if key not in ("q", "page", "per_page"):
            continue
        if key in seen:
            return f"Failed to deserialize query string: duplicate field `{key}`"
        seen.add(key)
        if key == "q":
            continue
        if value == "":
            return (
                f"Failed to deserialize query string: {key}: cannot parse integer from empty string"
            )
        digits = value[1:] if value.startswith("+") else value
        if not digits or any(c not in _ASCII_DIGITS for c in digits):
            return f"Failed to deserialize query string: {key}: invalid digit found in string"
        # Compared without the leading zeros, and by length first: Python will not convert a
        # string of more than 4300 digits, and real's answer to one is this line, not a 500.
        digits = digits.lstrip("0")
        if len(digits) > len(str(GITHUB_CODE_SEARCH_PAGE_MAX)) or int(digits or "0") > (
            GITHUB_CODE_SEARCH_PAGE_MAX
        ):
            return (
                f"Failed to deserialize query string: {key}: number too large to fit in target type"
            )
    if "q" not in seen:
        return "Failed to deserialize query string: missing field `q`"
    return None


def clamp_page(
    page: int | None, per_page: int | None, default: int, maximum: int
) -> tuple[int, int]:
    p = page if page and page > 0 else 1
    pp = per_page if per_page and per_page > 0 else default
    pp = min(pp, maximum)
    return p, pp


def _page_url(url_no_query: str, params: dict, *, quote_via=quote_plus) -> str:
    """One page url in a `Link` header, `<…>`-wrapped with its query form-encoded.

    A space is `+` and everything else outside the unreserved set is percent-encoded, as real
    writes it whichever way the request spelt the space: measured on api.github.com on 2026-10-13,
    `search/issues?q=repo:psf/requests%20is:issue` links `q=repo%3Apsf%2Frequests+is%3Aissue`, and
    `issues?labels=Needs%20Info` links `labels=Needs+Info`. ``quote_via`` lets
    :func:`github_code_search_link_header` write the space otherwise.
    """
    q = "&".join(f"{k}={quote_via(str(v), safe='')}" for k, v in params.items())
    return f"<{url_no_query}?{q}>"


def github_link_header(
    url_no_query: str,
    params: dict,
    page: int,
    per_page: int,
    total: int,
    *,
    per_page_param: str | None = None,
    max_page: int | None = None,
) -> str | None:
    """Build a Link header with rel=next/prev/first/last. ``params`` are extra query args.

    ``max_page`` is the deepest page the route will serve, for a search: `last` never names a page
    past it, and the page it names is the end of the listing for `next` too. Measured on
    api.github.com on 2026-09-06 on an issue search of 2.8 million results: `per_page=100` links
    last=10, `per_page=30` last=34 and `per_page=7` last=143, which is ``ceil(1000 / per_page)``
    each time, and on that page the header carries `prev, first` alone, as on any last page. A
    listing has no such depth and passes nothing.

    ``per_page_param`` is the page size the CALLER sent, verbatim, or ``None`` when it sent none.
    A size the handler defaulted is left out of the urls, the rule a listing's filters already
    follow, and one the caller sent goes back in the caller's own spelling rather than as the size
    the handler ended up applying. Both measured on api.github.com on 2026-09-04 against
    `psf/requests/tags` and its 161 tags: no query links `?page=2` and `?page=6` with no `per_page`
    anywhere, `?per_page=abc` links `per_page=abc` with `last` page 6 (it applied 30), and
    `?per_page=500` links `per_page=500` with `last` page 2 (it applied 100). `page` is not like
    this — every link recomputes it and real recomputes it too, answering `?page=abc` with `page=2`.

    `/search/issues` pages by these rules too. `/search/code` and the cursor-paged issue listing do
    not: see :func:`github_code_search_link_header` and :func:`github_cursor_link_header`.

    Returns ``None`` for a single page, which is what real sends there: no header at all, rather
    than one whose every rel points back at the page the caller is already holding. That holds
    however far past a one-page listing the caller asks.

    A page PAST the last one is the caller's way out of a listing it overshot, so ``prev`` names the
    last page that HOLDS rows rather than the page before the one asked for, and ``last`` comes back
    to say where the rows end. Measured on api.github.com on 2026-09-04: pages 7 and 99 of a
    six-page collaborator listing both answer prev=6, last=6, first=1, and a search whose 30 results
    end on page 3 answers prev=3, last=3, first=1 for page 9. On the last page that holds rows there
    is no ``last`` — a client already there needs no pointer to it.

    The rels come in one fixed order whichever of them a page has — prev, next, last, first — which
    is the order real emits across all four of those pages.

    Values are encoded as :func:`_page_url` writes them, because a param value is arbitrary text —
    a search `q` carries spaces and colons — and a URI cannot hold them raw. A client that follows
    the link has to arrive at the query it was paging, not at a truncated one.
    """
    last_page = max(1, (total + per_page - 1) // per_page)
    if max_page is not None:
        last_page = min(last_page, max_page)
    if last_page <= 1:
        return None

    size = {} if per_page_param is None else {"per_page": per_page_param}

    def link(p: int) -> str:
        return _page_url(url_no_query, {**params, **size, "page": p})

    # `last_page >= 2` here, so one of the two page tests always holds and `parts` is never empty
    parts = []
    if page > 1:
        parts.append(f'{link(min(page - 1, last_page))}; rel="prev"')
    if page < last_page:
        parts.append(f'{link(page + 1)}; rel="next"')
    if page != last_page:  # short of the end, or past it
        parts.append(f'{link(last_page)}; rel="last"')
    if page > 1:
        parts.append(f'{link(1)}; rel="first"')
    return ", ".join(parts)


def github_cursor_offset(page: int, per_page: int, after: str | None, before: str | None) -> int:
    """Where a cursor-paged window starts: the cursor's offset, or the page's own when none came.

    A cursor OVERRIDES ``page`` rather than adding to it — measured on api.github.com on 2026-09-04,
    `/repos/psf/requests/issues?per_page=2&page=50` carrying page 1's `after` answers the rows
    `page=2` answers, where `page=50` alone answers a different window. ``before`` names the window
    that ENDS where the cursor points, which is how real's own `prev` walks back a page.
    """
    if after is not None:
        return decode_cursor(after)
    if before is not None:
        return max(0, decode_cursor(before) - per_page)
    return (page - 1) * per_page


def github_code_search_link_header(
    url_no_query: str, params: dict, page: int, per_page: int, total: int
) -> str | None:
    """Build a Link header for `/search/code`, which pages by none of the listings' rules.

    Measured at five positions on api.github.com on 2026-09-04, `repo:psf/requests def` at
    `per_page=5` (45 hits, nine pages), and again on `repo:kubernetes/kubernetes extension:md
    kubelet`:

    * `first` and `last` are on EVERY page — page 1 answers `next, first, last` and page 9, the last
      that holds rows, answers `prev, first, last`, where a listing sends neither rel there.
    * `prev` is the page before the one ASKED for even past the end: page 99 answers prev=98, where
      a listing clamps it to the last page that holds rows.
    * the rels come in the order next, prev, first, last.
    * the size written is the one APPLIED, whether or not the caller named one and whatever they
      spelt: no `per_page` in the query links `per_page=30`, `?per_page=500` on 1,808 hits links
      `per_page=100` (its cap) and `?per_page=0` links `per_page=30`, where a listing omits an
      unsent size and echoes a sent one verbatim. This cell it shares with the cursor listing.
    * a space in `q` is percent-encoded in every rel, whichever way the request spelt it: on
      2026-10-13 `?q=repo:psf/requests+def+language:python` linked
      `q=repo%3Apsf%2Frequests%20def%20language%3Apython`.
    * the query is written `q`, then `page`, then `per_page`, on every rel and whatever order the
      request sent them in: on 2026-10-14 each of the six orders of `q=repo:psf/requests+def`,
      `per_page=5` and `page=2` linked next as `q=repo%3Apsf%2Frequests%20def&page=3&per_page=5`,
      with prev, first and last differing only in the page number.

    `/search/issues` shares none of that and pages by :func:`github_link_header`. A result set that
    fits one page carries no header, which is the one rule all three surfaces share.

    `last` stops at the search depth, ``ceil(1000 / per_page)``: on 294 million hits `per_page=100`
    links last=10, `per_page=30` last=34, `per_page=7` last=143 and `per_page=1` last=1000
    (measured 2026-09-06). That is one page further than the route serves at `per_page=30` and
    `per_page=7`, where page 34 and page 143 are the 422 (see ``search_code`` for the route's own
    boundary, ``page * per_page > 1000``): real's `last`, and so this one, names a page real refuses.
    Page 33 at `per_page=30` links next=34 for the same reason.
    """
    last_page = min(max(1, (total + per_page - 1) // per_page), github_search_last_page(per_page))
    if last_page <= 1:
        return None

    def link(p: int) -> str:
        return _page_url(url_no_query, {**params, "page": p, "per_page": per_page}, quote_via=quote)

    parts = []
    if page < last_page:
        parts.append(f'{link(page + 1)}; rel="next"')
    if page > 1:
        parts.append(f'{link(page - 1)}; rel="prev"')
    parts.append(f'{link(1)}; rel="first"')
    parts.append(f'{link(last_page)}; rel="last"')
    return ", ".join(parts)


def github_cursor_link_header(
    url_no_query: str,
    params: dict,
    page: int | None,
    per_page: int,
    total: int,
    offset: int,
) -> str | None:
    """Build a Link header for a listing real pages by CURSOR rather than by offset.

    `/repos/{owner}/{repo}/issues` is one; every other GitHub listing takes
    :func:`github_link_header`. Measured on api.github.com on 2026-09-04 against a repository with
    12 open issues at `per_page=5`: `next` and `prev` are the only rels — no `last`, no `first`,
    ever — page 1 answers `next` alone, page 2 `next, prev` in that order, page 3 `prev` alone, and
    pages 4 and 99 no header at all, as do those 12 rows at `per_page=100`.

    ``page`` is the number the caller ASSERTED, or ``None`` when it asserted none — real writes a
    page number only where the caller claimed a page of 2 or more, and drops `page` from both urls
    entirely otherwise. Measured the same day on `?per_page=2`: `?after=C`, `?page=1&after=C` and
    `?page=0&after=C` all answer `next` and `prev` with no `page` in either url, where
    `?page=2&after=C` answers next=3/prev=1 and `?page=50&after=C` next=51/prev=49. So the number
    is carried rather than computed, and the alternative to carrying one is writing none.

    The size is written whether or not the caller sent one, and as the size APPLIED rather than as
    the caller spelt it: `?per_page=abc` links `per_page=30` here, where `/tags` links `per_page=abc`
    (both measured). The cursor is what names the window (see :func:`github_cursor_offset`).
    """
    if offset >= total:  # a window past the rows carries no header at all, not even `prev`
        return None

    def link(step: int, **cursor) -> str:
        q = {**params, "per_page": per_page}
        if page is not None:
            q["page"] = page + step
        return _page_url(url_no_query, {**q, **cursor})

    parts = []
    if offset + per_page < total:
        parts.append(f'{link(1, after=encode_cursor(offset + per_page))}; rel="next"')
    if offset > 0:
        parts.append(f'{link(-1, before=encode_cursor(offset))}; rel="prev"')
    return ", ".join(parts) if parts else None


# --- Confluence: start/limit + relative _links.next -----------------------------


def confluence_page_links(
    path: str,
    start: int,
    limit: int,
    size: int,
    total: int,
    before: str = "",
    after: str = "",
    cursor: str | None = None,
    sent_cursor: str | None = None,
    reached: int | None = None,
    head: str = "",
) -> dict:
    """The `next` and `prev` every paged Confluence listing answers, literal for literal.

    Measured against a live Confluence Cloud site on 2026-09-17 and again on 2026-09-22, on
    `space`, `content`, the CQL `search` and the three listings under `content/{id}`. What they
    share:

    - each link carries its own marker, `next=true` or `prev=true`, which nothing else names;
    - `next` is answered whenever the rows served have not reached `total`, not "the page came back
      full", so a three-space site answers `?limit=3` no `next` and `?limit=2` a `start=2`. On
      every listing but the CQL search the rows are counted from `start`: an empty page advances
      nothing, so `?limit=0` answers a `next` linking to the page it is on, and a `start` past
      `total` answers none. The CQL search's page is not positioned by `start`
      (:func:`backlot.routers.atlassian._cql_position`); it passes ``reached``, the number of
      matches up to the end of its page, a page that served none counting as reaching one match on
      (measured 2026-10-04), and its `next` carries the cursor
      :func:`backlot.routers.atlassian._cql_cursor` picks;
    - `prev` walks back by `limit` clamped at zero, and its own `limit` is the number of rows
      actually skipped, so `?start=1` at the default 25 answers `limit=1&start=0`, and
      `?limit=5&start=2` answers `limit=2&start=0` on all six (measured 2026-09-23);
    - `next` is built before `prev`, because real emits `_links` alphabetically and a caller
      reading key order sees `next` first.

    ``head``, ``before`` and ``after`` are the request's other parameters, split where
    :func:`backlot.routers.atlassian._confluence_carried` says real puts them. ``head`` leads
    `next` and `prev`, ahead of the marker; the CQL search, whose `prev` leads with
    ``sent_cursor``, passes none.

    ``cursor`` and ``sent_cursor`` are the CQL search's. ``cursor`` rides `next` alone, between the
    marker and `limit`. ``sent_cursor`` is the one the request brought, and it changes `prev`,
    measured 2026-09-23: `prev` leads with it, ahead of `expand` and the marker, is answered at
    `start=0` as well, and its own `limit` is the request's rather than the rows skipped, so
    `?cursor=…&limit=5&start=2` answers `prev` of `cursor=…&prev=true&limit=5&start=0`.
    """
    links = {}
    lead = (f"cursor={cursor}&" if cursor else "") + before
    tail = f"&{after}" if after else ""
    nxt = start + size
    if (nxt if reached is None else reached) < total:
        links["next"] = f"{path}?{head}next=true&{lead}limit={limit}&start={nxt}{tail}"
    if sent_cursor:
        links["prev"] = (
            f"{path}?cursor={sent_cursor}&{before}prev=true&limit={limit}"
            f"&start={max(0, start - limit)}{tail}"
        )
    elif start > 0:
        prev_start = max(0, start - limit)
        links["prev"] = (
            f"{path}?{head}{before}prev=true&limit={start - prev_start}&start={prev_start}{tail}"
        )
    return links
