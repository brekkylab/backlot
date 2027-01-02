import re
from urllib.parse import quote

import pytest

from backlot import pagination as pg


def _pages(header: str) -> dict[str, int]:
    """A GitHub `Link` header's rel -> page number map (RFC5988 `<url>; rel="name"`)."""
    return {
        rel: int(page) for page, rel in re.findall(r"[?&]page=(\d+)[^>]*>; rel=\"(\w+)\"", header)
    }


def _link_rel_names(header: str) -> list[str]:
    """Its rels in the order sent, whether or not their urls carry a page number."""
    return re.findall(r'rel="(\w+)"', header)


def test_cursor_roundtrip():
    assert pg.decode_cursor(pg.encode_cursor(0)) == 0
    assert pg.decode_cursor(pg.encode_cursor(250)) == 250
    assert pg.decode_cursor(None) == 0
    assert pg.decode_cursor("garbage") == 0


def test_decode_cursor_is_the_or_none_variant_with_a_zero_floor():
    """The two differ only in what an undecodable token means — 0 for callers that restart the
    crawl, None for Slack, which answers `invalid_cursor` instead. Same decoding either way."""
    import base64

    for tok in (
        None,
        "",
        "garbage",
        base64.urlsafe_b64encode(b"x:1").decode(),
        base64.urlsafe_b64encode(b"o:nope").decode(),
        pg.encode_cursor(0),
        pg.encode_cursor(7),
        pg.encode_cursor(250),
    ):
        strict = pg.decode_cursor_or_none(tok)
        assert pg.decode_cursor(tok) == (0 if strict is None else strict), tok


def test_cursor_bound_to_a_query():
    """A token minted with a ``bind`` decodes with that ``bind`` and not with another, one with
    its spaces doubled among them, nor without one; one minted without a ``bind`` decodes without
    one and not with one. A lone surrogate in a ``bind`` is read as any other character."""
    token = pg.encode_cursor(7, bind="project = payments")
    assert pg.decode_cursor_or_none(token, bind="project = payments") == 7
    assert pg.decode_cursor_or_none(token, bind="project is not EMPTY") is None
    assert pg.decode_cursor_or_none(token, bind="project  =  payments") is None
    assert pg.decode_cursor_or_none(token) is None
    assert pg.decode_cursor_or_none(pg.encode_cursor(7)) == 7
    assert pg.decode_cursor_or_none(pg.encode_cursor(7), bind="project = payments") is None
    lone = "labels = " + chr(0xD800)
    assert pg.decode_cursor_or_none(pg.encode_cursor(7, bind=lone), bind=lone) == 7


def test_next_cursor_terminates():
    # 25 items, page of 10
    assert pg.next_cursor(0, 10, 25) != ""
    assert pg.next_cursor(10, 10, 25) != ""
    assert pg.next_cursor(20, 5, 25) == ""  # 20+5 == 25 -> done


def test_next_page_token_none_when_done():
    assert pg.next_page_token(0, 10, 25) is not None
    assert pg.next_page_token(20, 5, 25) is None


def test_cursor_walk_visits_every_item_once():
    total, page = 23, 10
    seen, offset, guard = [], 0, 0
    while True:
        guard += 1
        assert guard < 100
        page_len = min(page, total - offset)
        seen.extend(range(offset, offset + page_len))
        tok = pg.next_cursor(offset, page_len, total)
        if not tok:
            break
        offset = pg.decode_cursor(tok)
    assert seen == list(range(total))


def test_clamp_limit_falls_back_to_the_default():
    assert pg.clamp_limit(None, 10, 50) == 10
    assert pg.clamp_limit(0, 10, 50) == 10
    assert pg.clamp_limit(-5, 10, 50) == 10


def test_clamp_limit_caps_at_the_maximum():
    assert pg.clamp_limit(500, 10, 50) == 50
    assert pg.clamp_limit(25, 10, 50) == 25


def test_github_link_header():
    h = pg.github_link_header("http://x/repos/o/r/issues", {"state": "all"}, 1, 10, 25)
    assert 'rel="next"' in h and 'rel="last"' in h
    assert "page=2" in h and "page=3" in h
    # the rels come in one fixed order whichever of them a page has: prev, next, last, first.
    # Measured on api.github.com on 2026-09-04 across four pages of one collaborator listing —
    # page 1 answers `next, last`, a middle page all four in that order, the last page `prev,
    # first`, and a page past the end `prev, last, first`.
    assert list(_pages(h)) == ["next", "last"]
    assert list(_pages(pg.github_link_header("http://x", {}, 2, 10, 25))) == [
        "prev",
        "next",
        "last",
        "first",
    ]
    # the last page that HOLDS rows: no `next`, and no `last` either — a client already there does
    # not need to be told where the end is
    assert _pages(pg.github_link_header("http://x", {}, 3, 10, 25)) == {"prev": 2, "first": 1}
    assert pg.github_link_header("http://x", {}, 1, 10, 5) is None  # single page

    # PAST the end, `prev` backs up to the last page that holds rows rather than to the page before
    # the one asked for, and `last` comes back to say where the rows end. Measured the same day:
    # pages 7 and 99 of that six-page listing both answer prev=6, last=6, first=1, and a search
    # whose 30 results end on page 3 answers prev=3, last=3, first=1 for page 9 — both surfaces
    # page through this helper. A client that overshot has to be able to reach the data again.
    assert list(_pages(pg.github_link_header("http://x", {}, 99, 10, 25)).items()) == [
        ("prev", 3),
        ("last", 3),
        ("first", 1),
    ]
    # ...and a listing that never had a second page stays header-less however far past it you ask
    assert pg.github_link_header("http://x", {}, 99, 10, 5) is None

    # A page size the CALLER did not send is not written into the urls, the rule that already
    # governs a listing's filters. Real: `psf/requests/tags` with no query links `?page=2` and
    # `?page=6` — six pages of 161 tags at real's own default of 30, no `per_page` anywhere — where
    # `?per_page=1` links `per_page=1&page=2` (measured 2026-09-04).
    unsent = pg.github_link_header("http://x", {}, 1, 10, 25)
    assert _pages(unsent) == {"next": 2, "last": 3}
    assert "per_page" not in unsent

    # ...and one the caller DID send goes back in the caller's own spelling rather than as the size
    # the handler applied, which is why an unparseable one survives the round trip
    spelled = pg.github_link_header("http://x", {}, 1, 10, 25, per_page_param="abc")
    assert "per_page=abc" in spelled and _pages(spelled) == {"next": 2, "last": 3}


def test_github_cursor_link_header_pages_a_listing_real_pages_by_cursor():
    """Real cursor-pages `/repos/{o}/{r}/issues` where it offset-pages every other listing: the
    header carries `next`/`prev` alone — never `last` or `first` — each url pairing the caller's
    page ± 1 with an opaque cursor, and a window past the rows carries no header at all.

    Measured on api.github.com on 2026-09-04 against a repository with 12 open issues, `per_page=5`:
    page 1 answers `next` with an `after` cursor, page 2 `next, prev` in that order, page 3 — the
    last that holds rows — `prev` alone with a `before` cursor, and pages 4 and 99 nothing at all.
    The same 12 rows at `per_page=100` also answer nothing. Following page 1's `after` lands on
    exactly the rows `page=2` answers and page 3's `before` on the same window, so a cursor names
    where a window STARTS and `before` names the window ending where this one begins.
    """

    def h(page, offset, total=12, per_page=5):
        return pg.github_cursor_link_header(
            "http://x", {"state": "open"}, page, per_page, total, offset
        )

    assert list(_pages(h(1, 0))) == ["next"]
    assert list(_pages(h(2, 5)).items()) == [("next", 3), ("prev", 1)]
    assert _pages(h(3, 10)) == {"prev": 2}
    assert h(4, 15) is None and h(99, 490) is None  # past the rows
    assert h(1, 0, per_page=100) is None  # one page holds every row
    assert h(1, 0, total=0) is None  # ...as does none at all

    # the cursor names the window the url lands on; the page number beside it is only the caller's
    # own ± 1, which real echoes even when the cursor contradicts it (`?page=50&after=<page 1's>`
    # answers page 2's rows and links page 51)
    assert f"after={quote(pg.encode_cursor(5), safe='')}" in h(1, 0)
    assert f"before={quote(pg.encode_cursor(10), safe='')}" in h(3, 10)
    assert _pages(h(50, 5)) == {"next": 51, "prev": 49}

    # `page=None` writes no page at all: the alternative to a number is the absence of one, never
    # the `page=0` a caller at page 1 with a cursor would otherwise be handed
    cursored = h(None, 3)
    assert set(_link_rel_names(cursored)) == {"next", "prev"}
    assert "page=" not in cursored.replace("per_page=", "")

    # this one WRITES the page size whether or not the caller sent it, where an offset listing
    # omits an unsent one: `/repos/psf/requests/issues?page=2` links `…&per_page=30` while
    # `/tags` with no query links no size at all (both measured the same day)
    assert "per_page=5" in h(1, 0)


def test_github_code_search_link_header_keeps_first_and_last_on_every_page():
    """The five positions :func:`pagination.github_code_search_link_header` was measured at, and
    the query every rel writes at page 5."""

    def h(page, total=45, per_page=5):
        return pg.github_code_search_link_header("http://x", {"q": "def"}, page, per_page, total)

    assert list(_pages(h(1)).items()) == [("next", 2), ("first", 1), ("last", 9)]
    assert list(_pages(h(5)).items()) == [("next", 6), ("prev", 4), ("first", 1), ("last", 9)]
    assert re.findall(r"\?([^>]*)>", h(5)) == [
        "q=def&page=6&per_page=5",
        "q=def&page=4&per_page=5",
        "q=def&page=1&per_page=5",
        "q=def&page=9&per_page=5",
    ]
    assert list(_pages(h(9)).items()) == [("prev", 8), ("first", 1), ("last", 9)]
    assert list(_pages(h(99)).items()) == [("prev", 98), ("first", 1), ("last", 9)]
    assert h(1, per_page=100) is None

    # the size written is the one applied — this builder takes no spelling from the caller, which
    # is the cell `/search/issues` differs on
    assert "per_page=30" in h(1, per_page=30)


def test_github_cursor_offset_prefers_the_cursor_over_the_page():
    """A cursor OVERRIDES `page` rather than adding to it. Measured the same day: `?per_page=2` at
    `page=50` with page 1's `after` cursor answers the two rows `page=2` answers, where `page=50`
    alone answers a different window — so the cursor decides and `page` is carried along.
    """
    assert pg.github_cursor_offset(50, 2, pg.encode_cursor(2), None) == 2
    assert pg.github_cursor_offset(3, 5, None, None) == 10  # neither cursor: the page's own offset
    # `before` names the window that ENDS at the offset it carries, and clamps at the start
    assert pg.github_cursor_offset(9, 5, None, pg.encode_cursor(10)) == 5
    assert pg.github_cursor_offset(9, 5, None, pg.encode_cursor(2)) == 0
    # a cursor that does not decode restarts at the first window, `decode_cursor`'s own tolerance
    assert pg.github_cursor_offset(4, 5, "garbage", None) == 0


@pytest.mark.parametrize(
    ("link", "value"),
    [
        (
            lambda: pg.github_link_header(
                "http://x/search/issues", {"q": "repo:core in:path a b"}, 1, 2, 10
            ),
            "q=repo%3Acore+in%3Apath+a+b",
        ),
        (
            lambda: pg.github_cursor_link_header(
                "http://x/repos/o/r/issues", {"labels": "Question/Not a bug,C++"}, None, 2, 10, 0
            ),
            "labels=Question%2FNot+a+bug%2CC%2B%2B",
        ),
        (
            lambda: pg.github_code_search_link_header(
                "http://x/search/code", {"q": "repo:core in:path a b"}, 1, 2, 10
            ),
            "q=repo%3Acore%20in%3Apath%20a%20b",
        ),
    ],
    ids=["search-issues", "cursor-listing", "search-code"],
)
def test_github_link_headers_encode_their_param_values(link, value):
    """One row per builder, each spelling a value as :func:`pagination._page_url` records."""
    h = link()
    assert value in h
    assert " " not in h[h.index("<") : h.index(">")]


def test_confluence_page_links():
    """See :func:`pg.confluence_page_links` for the measurement behind each case."""
    path = "/rest/api/space"
    # page one: no `prev`, `next` walks forward by the requested `limit`
    assert pg.confluence_page_links(path, 0, 1, 1, 3) == {
        "next": f"{path}?next=true&limit=1&start=1"
    }
    assert pg.confluence_page_links(path, 1, 25, 2, 3) == {
        "prev": f"{path}?prev=true&limit=1&start=0"
    }
    # a full page in the middle carries both — pins insertion order, since `==` on the dict alone
    # would not catch a reversion (see confluence_page_links for why `next` leads).
    both = pg.confluence_page_links(path, 2, 2, 1, 5)
    assert both == {
        "prev": f"{path}?prev=true&limit=2&start=0",
        "next": f"{path}?next=true&limit=2&start=3",
    }
    assert list(both) == ["next", "prev"]
    # `?limit=0`: an empty page, but `next` still answers — real does not special-case `size == 0`
    assert pg.confluence_page_links(path, 0, 0, 0, 3) == {
        "next": f"{path}?next=true&limit=0&start=0"
    }
    # past the end: no rows left to serve, so no `next`, and `prev` walks back a full page
    assert pg.confluence_page_links(path, 100, 25, 0, 3) == {
        "prev": f"{path}?prev=true&limit=25&start=75"
    }
    # `expand` rides both links, behind `next=true` and ahead of `prev=true`
    expanded = pg.confluence_page_links(path, 1, 1, 1, 3, {"expand": ["description"]})
    assert expanded == {
        "next": f"{path}?next=true&expand=description&limit=1&start=2",
        "prev": f"{path}?expand=description&prev=true&limit=1&start=0",
    }
    # the CQL search's cursors: the new one rides `next`, the sent one leads `prev` ahead of
    # `expand`, and with one sent `prev` answers at `start=0` and keeps the request's `limit`
    search = "/rest/api/search"
    assert pg.confluence_page_links(
        search, 0, 0, 0, 4, {"expand": ["space"]}, cursor="NEW", sent_cursor="SENT"
    ) == {
        "next": f"{search}?next=true&cursor=NEW&expand=space&limit=0&start=0",
        "prev": f"{search}?cursor=SENT&expand=space&prev=true&limit=0&start=0",
    }
    assert pg.confluence_page_links(search, 2, 5, 2, 4, sent_cursor="SENT") == {
        "prev": f"{search}?cursor=SENT&prev=true&limit=5&start=0"
    }


# --- Linear: Relay connections ----------------------------------------------------
# Linear pages a Relay connection (`first`/`after` -> `{nodes, pageInfo}`) rather than the
# offset/token schemes above. The cursor underneath is this module's opaque offset cursor, so
# what is Linear-specific is the slice arithmetic and the pageInfo flags.

from backlot.graphql.linear_resolvers import (  # noqa: E402
    PAGE_DEFAULT,
    _connection,
    _from_end,
    _page,
    _slice,
)


def test_linear_forward_slice_defaults_to_linears_page_size():
    assert _slice(None, None, None, None) == (0, PAGE_DEFAULT)


def test_linear_after_cursor_becomes_the_offset():
    assert _slice(10, pg.encode_cursor(30), None, None) == (30, 10)


def test_linear_backward_slice_ends_just_before_the_cursor():
    # Cursor 20 names the twentieth node (offset 19); take the five nodes preceding it.
    assert _slice(None, None, 5, pg.encode_cursor(20)) == (14, 5)


def test_linear_backward_slice_clamps_at_the_start():
    """Asking for more rows than exist before the cursor must not produce a negative offset or
    re-read rows at or past the cursor."""
    assert _slice(None, None, 10, pg.encode_cursor(3)) == (0, 2)


def test_linear_last_without_before_defers_to_the_total():
    """`last:` with no `before:` means "the final n rows", which cannot be known without the
    total — so the slice defers rather than guessing. Guessing offset 0 (what an earlier version
    did) served the FIRST n rows to every client asking for the last n."""
    offset, limit = _slice(None, None, 5, None)
    assert offset is None and limit == 5
    assert _from_end(None, 5, total=21) == 16  # the last 5 of 21
    assert _from_end(None, 5, total=3) == 0  # fewer rows than asked for
    assert _from_end(7, 5, total=21) == 7  # an explicit offset is left alone


def test_linear_page_info_flags_the_middle_of_a_result_set():
    """A page in the middle flags the direction it was asked in, and answers `false` for the
    other one, as the docstring of `_connection` measures."""
    page = _connection([{"id": 1}, {"id": 2}], offset=2, has_next=True)
    assert page["pageInfo"]["hasNextPage"] is True
    assert page["pageInfo"]["hasPreviousPage"] is False
    assert pg.decode_cursor(page["pageInfo"]["startCursor"]) == 3
    # The last node is position four; after that node starts at offset four.
    assert pg.decode_cursor(page["pageInfo"]["endCursor"]) == 4
    back = _connection([{"id": 1}, {"id": 2}], offset=2, has_next=True, backward=True)
    assert back["pageInfo"]["hasNextPage"] is False
    assert back["pageInfo"]["hasPreviousPage"] is True


def test_linear_page_info_terminates_on_the_last_page():
    page = _connection([{"id": 9}], offset=9, has_next=False)
    assert page["pageInfo"]["hasNextPage"] is False
    assert page["pageInfo"]["hasPreviousPage"] is False
    back = _connection([{"id": 9}], offset=9, has_next=False, backward=True)
    assert back["pageInfo"]["hasNextPage"] is False
    assert back["pageInfo"]["hasPreviousPage"] is True


def test_linear_limit_plus_one_probe_decides_has_next():
    """`hasNextPage` comes from reading ONE row past the page, not from a COUNT — the schema has
    no `totalCount`, so a count would be a full scan computed only to derive a boolean."""
    assert _page([1, 2, 3], 2) == ([1, 2], True)  # the extra row is dropped, never served
    assert _page([1, 2], 2) == ([1, 2], False)
    assert _page([], 2) == ([], False)


def test_linear_empty_page_has_no_cursors():
    page = _connection([], offset=0, has_next=False)
    assert page["pageInfo"] == {
        "hasNextPage": False,
        "hasPreviousPage": False,
        "startCursor": None,
        "endCursor": None,
    }


# --- fireflies: offset pagination, not a Relay connection ------------------------
# Fireflies pages with `limit`/`skip` and documents `limit` as "max 50". It CLAMPS rather than
# erroring, so these pin the clamp and the offset walk (the cursor helpers above do not apply).


def test_fireflies_limit_clamps_at_fifty():
    from backlot.graphql.fireflies_resolvers import PAGE_DEFAULT, PAGE_MAX, clamp_limit

    assert PAGE_MAX == 50
    assert clamp_limit(1) == 1
    assert clamp_limit(50) == 50
    assert clamp_limit(51) == 50  # clamped, not rejected
    assert clamp_limit(10_000) == 50
    assert clamp_limit(None) == PAGE_DEFAULT
    # a value that cannot be a page size falls back to the default rather than returning nothing
    for bad in (0, -1, "abc", 2.5):
        assert clamp_limit(bad) in (PAGE_DEFAULT, 2)


def test_fireflies_skip_is_never_negative():
    from backlot.graphql.fireflies_resolvers import clamp_skip

    assert clamp_skip(0) == 0
    assert clamp_skip(7) == 7
    assert clamp_skip(-5) == 0  # a negative offset would be a SQL error
    assert clamp_skip(None) == 0
    assert clamp_skip("nope") == 0


def test_fireflies_datetime_bounds_ignore_numbers_and_parse_iso_strings():
    from backlot.graphql.fireflies_resolvers import to_epoch_seconds

    assert to_epoch_seconds("2026-04-02T15:00:00Z") == 1775142000
    assert to_epoch_seconds("2026-04-02T15:00:00+00:00") == 1775142000
    assert to_epoch_seconds(1775142000) is None  # seconds
    assert to_epoch_seconds(1775142000000) is None  # milliseconds
    assert to_epoch_seconds("0000") == -62167219200
    assert to_epoch_seconds("0001") == -62135596800
    assert to_epoch_seconds("1970") == 0
    assert to_epoch_seconds("1775142000") == 1775142000
    assert to_epoch_seconds(None) is None
    assert to_epoch_seconds("not a date") is None


def test_fireflies_offset_walk_visits_every_transcript_once(db):
    from backlot import store

    total = store.count_fireflies_transcripts(db)
    seen = []
    skip = 0
    while True:
        page = store.list_fireflies_transcripts(db, limit=2, offset=skip)
        if not page:
            break
        seen += [r["id"] for r in page]
        skip += 2
    assert len(seen) == total == len(set(seen))


def test_hubspot_search_after_is_an_offset(client, admin_h):
    """A HubSpot search's `after` is how many matches come before the page, where a listing's is an
    id. `_unreadable_int`, `_search_int` and `search_objects` in `backlot.routers.hubspot` say what
    was measured."""
    url = "/hubspot/crm/v3/objects/companies/search"
    every = [r["id"] for r in client.post(url, headers=admin_h, json={}).json()["results"]]
    assert len(every) == 3
    unread = 'Invalid input JSON: unable to deserialize field "after". Invalid value: '
    unread_at = "Invalid input JSON on line 1, column "
    not_an_int = (
        "Cannot deserialize value of type `int` from Array value (token `JsonToken.START_ARRAY`)"
    )
    past_int = "Numeric value (2147483648) out of range of int (-2147483648 - 2147483647)"
    problem = "There was a problem with the request."
    past_cap = (
        "This endpoint is limited to 10000 total results for any given query. "
        "Try adding filters or updating your query to return fewer results."
    )
    rows = [
        ({"limit": 1}, every[:1], {"next": {"after": "1"}}),
        ({"limit": 1, "after": "0"}, every[:1], {"next": {"after": "1"}}),
        ({"limit": 1, "after": "1"}, every[1:2], {"next": {"after": "2"}}),
        ({"limit": 1, "after": 1}, every[1:2], {"next": {"after": "2"}}),
        ({"limit": 1, "after": "2"}, every[2:], None),
        ({"limit": 2, "after": "1"}, every[1:], None),
        ({"after": "3"}, [], None),
        ({"after": "9990"}, [], None),
        ({"limit": 0, "after": "10000"}, [], None),
        ({"limit": 0}, [], {"next": {"after": "0"}}),
        ({"limit": 0, "after": "2"}, [], {"next": {"after": "2"}}),
        ({"after": "bogus"}, unread + "bogus", "VALIDATION_ERROR"),
        ({"after": "9991"}, problem, None),
        ({"limit": 0, "after": "10001"}, past_cap, "API_LIMIT"),
        ({"after": "-1"}, problem, None),
        ({"after": []}, unread_at + "10: " + not_an_int, "VALIDATION_ERROR"),
        ({"after": 2147483648}, unread_at + "20: " + past_int, None),
        ({"sorts": ["name", "domain"], "after": "abc"}, unread + "abc", "VALIDATION_ERROR"),
    ]
    answered = []
    for body, _, _ in rows:
        r = client.post(url, headers=admin_h, json=body)
        j = r.json()
        if r.status_code == 200:
            assert j["total"] == 3
            answered.append((body, [x["id"] for x in j["results"]], j.get("paging")))
        else:
            assert r.status_code == 400
            answered.append((body, j["message"], j.get("category")))
    assert answered == rows


def test_hubspot_search_refuses_an_incomplete_filter(client, admin_h):
    """A filter without a member its operator needs, or with a `value` where it takes none, is
    refused at its closing brace (`_incomplete_filter` in `backlot.routers.hubspot`), and an empty
    `values` with no column. A filter with what its operator needs is served."""
    one = '{"filterGroups":[{"filters":[{%s}]}]}'
    email = one % '"propertyName":"email","operator":%s'
    by_index = '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": %d}]}]}'
    at = "Invalid input JSON on line 1, column "
    unset = "Some required fields were not set: "
    array = "Cannot deserialize value of type  from Array value (token `JsonToken.START_ARRAY`)"
    token = "Non-standard token 'NaN': enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow"
    takes_a_value = [(0, "EQ"), (1, "NEQ"), (2, "LT"), (3, "LTE"), (4, "GT"), (5, "GTE")]
    takes_a_value += [(11, "CONTAINS_TOKEN"), (12, "NOT_CONTAINS_TOKEN")]
    rows = [
        (one % '"propertyName":"email","value":"x"', f"{at}65. {unset}[operator]"),
        (one % '"operator":"EQ","value":"x"', f"{at}58. {unset}[propertyName]"),
        (email % 'null,"value":"x"', f"{at}81. {unset}[operator]"),
        (one % '"propertyName":null,"operator":"EQ","value":"x"', f"{at}78. {unset}[propertyName]"),
        (email % '"EQ"', f"{at}69: operator EQ requires a value"),
        (email % '"EQ","values":["x"]', f"{at}84: operator EQ requires a value"),
        (email % '"EQ","value":null', f"{at}82: operator EQ requires a value"),
        (email % '"IN","value":"ava@acme-health"', f"{at}95: operator IN requires values"),
        (email % '"IN","values":[]', "filters are invalid"),
        (email % '"BETWEEN","value":"aaaaaa"', f"{at}91: operator BETWEEN requires a highValue"),
        (
            email % '"HAS_PROPERTY","value":"true"',
            f"{at}94: operator HAS_PROPERTY requires no value",
        ),
        (by_index % 6, f"{at}71: Error validating request."),
        (by_index % 7, f"{at}71: operator IN requires values"),
        (by_index % 8, f"{at}71: operator NOT_IN requires values"),
        *(
            (by_index % i, f"{at}{71 if i < 10 else 72}: operator {name} requires a value")
            for i, name in takes_a_value
        ),
        # not measured: the first refusal in body order is the one named, as for 101 `values`
        (email % '"EQ"},{"operator":"BOGUS"', f"{at}69: operator EQ requires a value"),
        ((email % '"EQ"')[:-1] + ',"filterGroups":[]}', f"{at}69: operator EQ requires a value"),
        (email % '"IN","value":[]', f"{at}78: {array}"),
        (email % '"EQ","x":NaN', f"{at}77: {token}"),
        # not measured: members
        (one % "", f"{at}31. {unset}[propertyName, operator]"),
        (email % '"BETWEEN","highValue":"x"', f"{at}90: operator BETWEEN requires a value"),
        (
            email % '"NOT_HAS_PROPERTY","value":"x"',
            f"{at}95: operator NOT_HAS_PROPERTY requires no value",
        ),
        (email % '"HAS_PROPERTY","value":""', f"{at}90: operator HAS_PROPERTY requires no value"),
        (email % '"IN","values":null', f"{at}83: operator IN requires values"),
        (
            email % '"BETWEEN","value":"a","highValue":null',
            f"{at}103: operator BETWEEN requires a highValue",
        ),
        (email % '"NOT_IN","values":[]', "filters are invalid"),
        # served
        *((email % f'"{name}","value":"x"', None) for _, name in takes_a_value),
        (email % '"IN","values":["x"]', None),
        (email % '"NOT_IN","values":["x"]', None),
        (email % '"BETWEEN","value":"a","highValue":"x"', None),
        (email % '"HAS_PROPERTY"', None),
        (email % '"HAS_PROPERTY","values":null', None),
        (email % '"NOT_HAS_PROPERTY"', None),
    ]
    answered = []
    for body, _ in rows:
        r = client.post("/hubspot/crm/v3/objects/contacts/search", headers=admin_h, content=body)
        j = r.json()
        assert r.status_code == (400 if "message" in j else 200)
        # only the token's 400 has no category
        assert ("category" in j) == ("message" in j and token not in j["message"])
        answered.append((body, j.get("message")))
    assert answered == rows
