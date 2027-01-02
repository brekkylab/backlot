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


def test_hubspot_search_reads_a_records_id_and_times(tmp_path):
    """The two ways a client reads on from where it stopped, the records past an id and those
    modified since a time, and the other filters and sorts on what a record holds outside its stored
    properties. `_searched` in `backlot.routers.hubspot` says what was measured."""
    from tests._helpers import client_for, tiny_corpus

    march = [f"2026-03-0{day}T09:00:00Z" for day in range(1, 7)]
    records = [
        {
            "source_type": "hubspot",
            "object_type": kind,
            "record_id": record_id,
            "content": record_id,
            "author_email": "rep@example.com",
            "visibility": "public",
            "properties": {"lastname": kind, **stated},
            "created": created,
            **({"updated": updated} if updated else {}),
        }
        for kind, record_id, created, updated, stated in (
            ("contacts", "3001", march[2], march[3], {}),
            ("contacts", "1001", march[0], march[5], {}),
            ("contacts", "20001", "2004-05-04T00:12:00.535Z", None, {}),
            ("companies", "7001", march[0], march[0], {"createdate": "soon"}),
            ("deals", "4001", march[0], march[4], {"createdate": None}),
            ("deals", "4002", march[1], march[1], {"createdate": "2020-01-01"}),
            ("deals", "4003", march[2], march[2], {"createdate": "1583020800000"}),
            ("notes", "5001", march[0], march[4], {}),
        )
    ]
    fourth, sixth = "1772582400000", "1772755200000"  # midnight UTC, 2026-03-04 and 2026-03-06
    everyone = ["20001", "1001", "3001"]  # oldest first, as a search with no sort answers

    def only(name, operator, **values):
        return {
            "filterGroups": [{"filters": [{"propertyName": name, "operator": operator, **values}]}]
        }

    past_1001 = only("hs_object_id", "GT", value="1001") | {"sorts": ["hs_object_id"]}
    first_to_third = {"value": "2026-03-01T09:00:00", "highValue": "2026-03-03T09:00:00"}
    before_fourth = only("createdate", "LT", value=fourth) | {"sorts": ["createdate"]}
    rows = [
        ("contacts", only("hs_object_id", "EQ", value="3001"), ["3001"]),
        ("contacts", only("hs_object_id", "IN", values=["3001", "1001"]), ["1001", "3001"]),
        ("contacts", past_1001, ["3001", "20001"]),
        ("contacts", only("createdate", "GT", value="2000-01-01T00:00:00Z"), everyone),
        ("contacts", only("createdate", "LT", value="2026-03-01T08:30:00-01:00"), everyone[:2]),
        ("contacts", only("createdate", "BETWEEN", **first_to_third), ["1001", "3001"]),
        ("contacts", only("createdate", "EQ", value="1083629520535"), ["20001"]),
        ("contacts", only("createdate", "IN", values=["2026-03-01T10:00:00+01:00"]), ["1001"]),
        ("contacts", only("lastmodifieddate", "HAS_PROPERTY"), everyone),
        ("contacts", only("lastmodifieddate", "NOT_HAS_PROPERTY"), []),
        ("contacts", only("lastmodifieddate", "GTE", value=fourth), ["1001", "3001"]),
        ("contacts", only("hs_lastmodifieddate", "HAS_PROPERTY"), []),
        ("contacts", {"sorts": ["-createdate"]}, ["3001", "1001", "20001"]),
        ("contacts", {"sorts": ["-lastmodifieddate"]}, ["1001", "3001", "20001"]),
        # a stated value that is no time is compared as the text it is
        ("companies", only("createdate", "EQ", value="never"), []),
        ("companies", only("createdate", "IN", values=["never", "Soon"]), ["7001"]),
        ("deals", only("hs_lastmodifieddate", "BETWEEN", value=fourth, highValue=sixth), ["4001"]),
        ("deals", before_fourth, ["4002", "4003", "4001"]),
        ("notes", only("hs_createdate", "LT", value=fourth), ["5001"]),
        ("notes", only("createdate", "HAS_PROPERTY"), []),
    ]
    settings = tiny_corpus(tmp_path, records)
    answered = []
    with client_for(settings) as client:
        headers = {"Authorization": f"Bearer {settings.admin_token}"}
        for kind, body, _ in rows:
            url = f"/hubspot/crm/v3/objects/{kind}/search"
            r = client.post(url, headers=headers, json=body).json()
            assert r["total"] == len(r["results"])
            answered.append((kind, body, [x["id"] for x in r["results"]]))
    assert answered == rows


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
