"""Tests for the SQLite store layer (`backlot.store`).

The store is shared by every router, search, and the importers, so it gets its own file rather
than being verified incidentally through a load/route test. Registry wiring is checked across
every source; generic reads run against the shared SAMPLE corpus (the `db` fixture); connection
tuning uses hand-built / SAMPLE DBs.

ACL-filtered reads live in test_acl.py (the ACL is the subject there) and FTS search in
test_search.py (search is its own sub-domain); this file covers the plain store surface.

The corpus connection is read-only and stays that way. Writes go to the attached overlay, and the
merge that reads corpus and overlay as one is `store.merged_source`; the overlay module itself is
covered by test_overlay.py.
"""

import json
import re
import sqlite3

import pytest

from backlot import overlay, store, synth
from backlot.acl import Caller
from tests._helpers import complete

ALL_SOURCES = [
    "slack",
    "msteams",
    "gmail",
    "google_drive",
    "github",
    "jira",
    "confluence",
    "notion",
    "s3",
    "hubspot",
    "linear",
    "fireflies",
]


# --- registry wiring ------------------------------------------------------------


def test_registry_covers_every_source():
    assert set(store.SOURCE_TABLE) == set(ALL_SOURCES)
    for src in ALL_SOURCES:
        assert store.table(src)  # source -> table resolves
        assert store.grouping_table(src)  # source -> grouping table resolves
        assert store.grouping_col(src)  # source -> grouping column resolves
        assert store.id_columns(src)  # source -> the columns it is ADDRESSED by resolves


def test_id_columns_use_each_vendors_own_name():
    """The column holding a row's identity is spelled the way its VENDOR spells it, not forced to a
    uniform `id`: a real GitHub issue carries both an `id` and a `number` and the API addresses it
    by the number, a Jira issue by its `key`, a Slack message by its `ts`. Renaming any of those to
    `id` would serve a field the vendor's own client never asks for.

    Three are PAIRS, and that is the vendor's own rule rather than an over-constraint: an S3 key is
    unique only within its bucket (the same key in two buckets is ordinary), a Slack ts only within
    its channel, a GitHub number only within its repo. A Jira key, by contrast, is unique across a
    whole site, so it stands alone. Every entry is a tuple so the ACL tables, the FTS indexes and
    `get_document` stay n-ary uniformly instead of carrying a special case for the pairs."""
    assert store.id_columns("github") == ("repo", "number")
    assert store.id_columns("jira") == ("key",)
    assert store.id_columns("slack") == ("channel", "ts")
    assert store.id_columns("s3") == ("bucket", "key")
    # Everything else serves an opaque id and calls it `id`.
    for src in ("gmail", "google_drive", "confluence", "notion", "hubspot", "linear", "fireflies"):
        assert store.id_columns(src) == ("id",), src
    # The row-distinguishing column on its own — the last of the pair, and the whole key for the
    # nine sources whose id needs no container to be unambiguous.
    assert store.id_column("github") == "number"
    assert store.id_column("slack") == "ts"
    assert store.id_column("gmail") == "id"


def _pk_columns(conn, tbl: str) -> list[str]:
    """A table's PRIMARY KEY, in key order (`PRAGMA table_info`'s `pk` is a 1-based position)."""
    cols = list(conn.execute(f"PRAGMA table_info({tbl})"))
    return [c["name"] for c in sorted((c for c in cols if c["pk"]), key=lambda c: c["pk"])]


@pytest.mark.parametrize(
    "record, read",
    [
        pytest.param(
            {"source_type": "confluence", "space": "wiki", "title": "Page 0"},
            lambda conn, key, ids: store.confluence_by_id(conn, *key, visible_ids=ids),
            id="confluence_by_id",
        ),
        pytest.param(
            {
                "source_type": "hubspot",
                "object_type": "companies",
                "title": "Page 0",
                "properties": {"name": "Page 0"},
            },
            lambda conn, key, ids: store.hubspot_by_id(conn, *key, visible_ids=ids),
            id="hubspot_by_id",
        ),
        pytest.param(
            {"source_type": "github", "repo": "core", "title": "Page 0"},
            lambda conn, key, ids: store.github_by_number(conn, *key, visible_ids=ids),
            id="github_by_number",
        ),
        pytest.param(
            {"source_type": "jira", "project": "payments", "title": "Page 0"},
            lambda conn, key, ids: store.jira_by_key(conn, *key, visible_ids=ids),
            id="jira_by_key",
        ),
    ],
)
def test_a_by_id_accessor_applies_the_acl(tmp_path, record, read):
    """A regression `notion_by_id` shipped without, and every accessor since has had to guard
    against: a non-empty ``visible_ids`` that grants nothing must come back None, not the unscoped
    row -- otherwise the ACL clause can be deleted from an accessor invisibly.

    A non-empty set, so `_acl_clause` takes its EXISTS branch rather than the empty-set "AND 0"
    short-circuit."""
    from tests._helpers import tiny_corpus

    src = record["source_type"]
    s = tiny_corpus(
        tmp_path, [{**record, "doc_id": "d0", "content": "x", "author_email": "a@acme.com"}]
    )
    conn = store.connect_ro(s.db_path)
    cols = store.id_columns(src)
    key = tuple(conn.execute(f"SELECT {', '.join(cols)} FROM {store.table(src)}").fetchone())
    assert read(conn, key, None)["title"] == "Page 0"
    assert read(conn, key, {"nobody"}) is None
    conn.close()


@pytest.mark.parametrize(
    "source, container_field, seed_fn, table, read, collider",
    [
        pytest.param(
            "gmail",
            "mailbox",
            "gmail_message_id",
            "gmail_messages",
            lambda conn, v: store.gmail_by_id(conn, v),
            "00000000deadbeef",
            id="gmail",
        ),
        pytest.param(
            "google_drive",
            "folder",
            "gdrive_file_id",
            "gdrive_files",
            lambda conn, v: store.gdrive_by_id(conn, v),
            "1" + "a" * 32,
            id="google_drive",
        ),
    ],
)
def test_an_unprobed_served_id_is_stored_and_a_collision_is_loud(
    tmp_path, monkeypatch, source, container_field, seed_fn, table, read, collider
):
    """gmail's space is 2**63 and Drive's a 192-bit digest, so neither probes: the seed is stored
    as-is, which is what lets `_gmail_ids` derive `threadId` by re-hashing the root's key rather
    than reading the root's row.

    The second half forces the collision that design accepts as the tradeoff: a duplicate id MUST
    fail the import loudly, not resolve through the shared write path's upsert -- which as
    `INSERT OR REPLACE` resolved a conflict on ANY unique index by deleting the row already holding
    the value, so a document vanished with no error.

    `monkeypatch.setitem` on `store.ID_SEED`, not `setattr` on the synth function: the registry
    captured the function object at `backlot.store` import time, so patching the module attribute
    afterward cannot reach it (see the confluence test above for the same defect)."""
    from tests._helpers import build_corpus

    docs = [
        {
            "source_type": source,
            container_field: "eng",
            "doc_id": f"d{i}",
            "title": f"Doc {i}",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for i in range(5)
    ]
    s = build_corpus(tmp_path / "ok", docs)
    conn = store.connect_ro(s.db_path)
    rows = conn.execute(f"SELECT id, title FROM {table}").fetchall()
    assert len(rows) == 5
    # the stored key IS the seed of the corpus's own id for that record
    assert {r["id"] for r in rows} == {getattr(synth, seed_fn)(f"d{i}") for i in range(5)}
    for r in rows:
        assert read(conn, r["id"])["title"] == r["title"]
    conn.close()

    monkeypatch.setitem(store.ID_SEED, source, (lambda key: collider, None))
    with pytest.raises(SystemExit, match="already resolves to"):
        build_corpus(tmp_path / "collide", docs)


def test_no_table_stores_the_datasets_own_identifier(tmp_path):
    """The rule, at the schema level: the dataset's identifier scheme must not outlive the import.
    A `dsid_…` (or a corpus-authored `doc_id`) is an INPUT — it seeds a synthesized id and
    is then discarded — so after import a row is addressed by the id the API serves, and by nothing
    else.

    Renaming `doc_id` to `id` would keep the dataset's scheme, only spelled differently, so the
    check is textual as well as structural: a column named `doc_id` anywhere is the defect."""
    conn = store.connect_rw(tmp_path / "ids.sqlite")
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        # Sanity: the schema really was created, or every assertion below is vacuous.
        assert set(store.SOURCE_TABLE.values()) <= set(tables)

        assert [
            t
            for t in tables
            if any(c["name"] == "doc_id" for c in conn.execute(f"PRAGMA table_info({t})"))
        ] == []

        for src, tbl in store.SOURCE_TABLE.items():
            # Keyed on exactly the id it serves...
            assert _pk_columns(conn, tbl) == list(store.id_columns(src)), src
            # ...and that id comes FIRST. Today's columns sit in the order they were appended in;
            # a table rewritten from scratch leads with its identifier, then its container.
            idc = list(store.id_columns(src))
            declared = [c["name"] for c in conn.execute(f"PRAGMA table_info({tbl})")]
            assert declared[: len(idc)] == idc, src
            # ...then the container — unless the container IS part of the identifier, as it is for
            # the three sources whose id is only unique within one (slack, s3, github).
            assert store.grouping_col(src) in declared[: len(idc) + 1], src

        for src, tbl in store.ACL_TABLE.items():
            # A grant names the document by the same served id, so an ACL row and the row it
            # governs cannot be keyed on two different identifier schemes.
            idc = list(store.id_columns(src))
            assert _pk_columns(conn, tbl)[: len(idc)] == idc, src
    finally:
        conn.close()


def test_unknown_source_type_raises():
    with pytest.raises(ValueError):
        store.table("nope")


def test_unknown_source_type_raises_from_acl_table():
    # Matches store.table(): a bare KeyError here would be a worse error for a caller than the
    # message ValueError gives, and _acl_clause relies on this to fail loudly for an unknown
    # source even on an admin (visible_ids=None) call.
    with pytest.raises(ValueError, match="nope"):
        store.acl_table("nope")


def test_grouping_cols_per_source():
    assert store.grouping_col("slack") == "channel"
    assert store.grouping_col("gmail") == "mailbox"
    assert store.grouping_col("google_drive") == "folder"
    assert store.grouping_col("github") == "repo"
    assert store.grouping_col("jira") == "project"
    assert store.grouping_col("confluence") == "space"
    assert store.grouping_col("notion") == "teamspace"
    assert store.grouping_col("s3") == "bucket"
    # HubSpot has no channel/space concept; the API is polymorphic over `{objectType}`, so the
    # object type is the grouping unit (see backlot/store.py GROUPING).
    assert store.grouping_col("hubspot") == "object_type"
    assert store.grouping_col("linear") == "team"
    # Fireflies groups meetings into channels, its own concept and a documented filter.
    assert store.grouping_col("fireflies") == "channel"


@pytest.mark.parametrize(
    "stated",
    ["ava.chen@acme.com", "ava_chen", "ava-chen", "ava.chen"],
)
def test_a_mailbox_resolves_from_the_address_however_the_corpus_spelled_it(tmp_path, stated):
    """The one container a client never names. Every other source takes its container from the
    request path; `users/me/messages` has only the caller's address, so each spelling a corpus
    uses for a mailbox -- the address, its local part, a slug of either -- has to lead back to it,
    or the owner's own listing comes back empty."""
    conn = store.connect_rw(tmp_path / "m.sqlite")
    conn.execute("INSERT INTO gmail_mailboxes (mailbox, group_id) VALUES (?, NULL)", (stated,))
    assert store.mailbox_for(conn, "ava.chen@acme.com") == stated
    # A mailbox the corpus never stated keeps the name-derived spelling, so it scopes to nothing.
    assert store.mailbox_for(conn, "no.one@acme.com") == "no_one"
    conn.close()


def test_comment_tables_only_where_supported():
    # jira/confluence/github/notion expose comments; slack/gmail/drive/s3 do not
    assert store.comment_table("jira") == "jira_comments"
    assert store.comment_table("confluence") == "confluence_comments"
    assert store.comment_table("github") == "github_comments"
    assert store.comment_table("notion") == "notion_comments"
    assert store.comment_table("linear") == "linear_comments"
    # Fireflies' child rows are SENTENCES, not comments; the slot is "the child rows of a doc in
    # this source", so it is reused rather than duplicated (see backlot/store.py COMMENT_TABLE).
    assert store.comment_table("fireflies") == "fireflies_sentences"
    # HubSpot models notes/emails/meetings as their own object types, not as comments on a record.
    for src in ("slack", "gmail", "google_drive", "s3", "hubspot"):
        assert store.comment_table(src) is None


def test_acl_table_registry_covers_every_source(tmp_path):
    """Each source owns its ACL, so the registry must be total over SOURCE_TABLE — a source
    missing here would silently fall back to no scoping at all."""
    assert set(store.ACL_TABLE) == set(store.SOURCE_TABLE)
    assert store.acl_table("github") == "github_acl"
    conn = store.connect_rw(tmp_path / "s.sqlite")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(store.ACL_TABLE.values()) <= names
    conn.close()


def test_id_seed_registry_covers_every_source_whose_id_is_a_1_arity_hash():
    """`ID_SEED` holds the sources whose served id is a pure function of ONE value — the incoming
    record's own dataset identifier — so a single assignment method can seed and probe all of them.
    It is deliberately NOT total over `SOURCE_TABLE`; four sources cannot honour that contract and
    get their own assignment pass instead:

    - `jira`'s key is COMPOSED from its project's prefix, so its seed is (project, dataset id).
    - `slack`'s ts and `msteams`' message id are functions of the row's `created_ts` and of what
      the channel has already issued in that second, not of the dataset id alone.
    - `s3`'s (bucket, key) is stated outright by the corpus; nothing synthesizes it at all.

    Widening the tuple to fit those would make every other source pay for their shape — the same
    call `fireflies_users` and `linear_teams` made when they were converted."""
    assert set(store.ID_SEED) == set(store.SOURCE_TABLE) - {"jira", "slack", "msteams", "s3"}
    # Confluence's own entry -- seed function, then the columns its probe holds fixed (none:
    # confluence resolves an id corpus-wide). The column the seed FILLS is not in this registry:
    # it is the table's primary key, which `id_columns` already names.
    assert store.ID_SEED["confluence"] == (synth.confluence_id, None)
    assert store.id_seed("confluence") is synth.confluence_id
    # github is the one entry with a scope: a number is unique only within its repo.
    assert store.id_seed_scope("github") == "repo"
    assert store.id_seed_scope("gmail") is None


def test_no_blanket_replace_writes_a_table_with_a_non_pk_unique_index(tmp_path):
    """`INSERT OR REPLACE` has no scoped conflict target: on ANY unique-index violation, not only the
    PRIMARY KEY, it resolves the conflict by silently DELETING the other row. So for a table whose
    PRIMARY KEY is a business key (a doc_id, a team, an email) but which ALSO carries an unrelated
    unique-indexed served id, a served-id collision destroys the other row instead of failing the
    import — the failure this whole scheme exists to remove.

    A `grep 'INSERT OR REPLACE INTO <table>'` cannot catch this. Every shared write path here names
    its target through an f-string variable (`{store.table(src)}`, `{ctable}`, `{gtable}`), so a
    search for a literal table name never matches them whether the bug is present or not. This
    checks each path on its own terms:

    - The doc tables (`SOURCE_TABLE`) and comment tables (`COMMENT_TABLE`) are structurally safe:
      `insert` upserts on `ON CONFLICT(<the served key>) DO UPDATE`, and the comment insert excludes
      `served_id` from its column list. Not re-verified here.
    - `write_containers`' `else` branch runs one blanket `INSERT OR REPLACE` for every `GROUPING`
      table it does not special-case (currently only `linear`). A grouping table that gains a non-PK
      unique index without joining that set is caught here at the SCHEMA level.
    - A table with its own one-off write (currently just `fireflies_users`) is the one case a
      literal-name grep is reliable for, since such a write has no reason to interpolate its name.

    Whether `linear`'s and `fireflies_users`' own writes are CORRECT is a different question, left to
    the `pytest.raises(sqlite3.IntegrityError)` blocks in
    `test_linear_team_served_ids_are_stored_and_resolve` and
    `test_fireflies_users_is_the_workspace_roster_not_every_named_person`. This guard's job is to
    catch a table that fell through every mechanism the schema trusts."""
    from pathlib import Path

    conn = store.connect_rw(tmp_path / "schema-only.sqlite")
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    guarded = set()
    for t in tables:
        for idx in conn.execute(f"PRAGMA index_list({t})"):
            # (seq, name, unique, origin, partial) -- `origin='pk'` is the PRIMARY KEY's own
            # implicit unique constraint, which INSERT OR REPLACE is fine to fold into an upsert;
            # any OTHER unique index is the hazard this guard is for.
            if idx[2] == 1 and idx[3] != "pk":
                guarded.add(t)
    conn.close()
    # Sanity: the guard must find at least these two, or the PRAGMA-based detection above is
    # broken and every assertion below is vacuous.
    assert {"linear_teams", "fireflies_users"} <= guarded

    # `write_containers`: every grouping table except its declared special cases must have NO
    # non-PK unique index, or its generic `else` branch's blanket OR REPLACE reaches it.
    # `jira` joined `linear` here when jira_projects gained its own `key` column and its UNIQUE
    # index -- this guard is what flagged that the generic branch
    # would have reached it, and it now has its own scoped upsert in write_containers.
    write_containers_special_cases = {"linear", "jira"}
    for src, (gtable, _gcol) in store.GROUPING.items():
        if src in write_containers_special_cases:
            continue
        assert gtable not in guarded, (
            f"{gtable} (source {src!r}) has a non-PK unique index but write_containers' generic "
            "`else` branch still writes it with a blanket INSERT OR REPLACE -- give it its own "
            "scoped upsert (the way linear_teams' has one) and add it to the special-case set "
            "above before this lands"
        )

    # What's left, once the two uniform doc/comment write paths and the grouping-table path
    # above are accounted for, is a table with its own bespoke write -- safe to name-match on,
    # since a one-off write has no reason to hide its target behind a variable.
    generic_tables = set(store.SOURCE_TABLE.values()) | set(store.COMMENT_TABLE.values())
    grouping_tables = {g for g, _ in store.GROUPING.values()}
    standalone_guarded = guarded - generic_tables - grouping_tables
    assert "fireflies_users" in standalone_guarded  # sanity: the guard reaches this table at all

    backlot_src = "\n".join(
        p.read_text(encoding="utf-8") for p in Path(store.__file__).resolve().parent.rglob("*.py")
    )
    for t in sorted(standalone_guarded):
        assert f"INSERT OR REPLACE INTO {t}" not in backlot_src, (
            f"{t} has a non-PK unique index and its own bespoke write, but that write is a "
            "blanket INSERT OR REPLACE -- a served-id collision between two different rows "
            "would silently delete one instead of raising; use "
            "INSERT ... ON CONFLICT(<primary key>) DO UPDATE instead"
        )


def test_acl_clause_rejects_a_wrong_but_valid_table_pairing():
    """`_acl_clause`'s `tbl` defaults to the source's own table, but a caller may still pass one
    explicitly. When it does, a REAL table (one of SOURCE_TABLE's values) that isn't THIS
    source's table must raise rather than silently scoping to the wrong source: passing
    ("slack", "gmail_messages") is wrong in exactly the way that leaves a scoped Gmail listing
    silently reading Slack's ACL grants instead of Gmail's, with no observable failure short of
    the wrong rows coming back.

    A raise, not an assert: `python -O` drops an assert, and this guard has no observable failure
    to fall back on."""
    with pytest.raises(ValueError):
        store._acl_clause("slack", "gmail_messages", {"p1"})
    # An alias (not a real table name) must not trip the check — the Linear relation readers
    # legitimately pass "i"/"a"/"b" as `tbl`.
    store._acl_clause("slack", "i", {"p1"})
    # tbl=None (the default) resolves to the source's own table and must not raise.
    store._acl_clause("slack", visible_ids={"p1"})


# --- generic reads over the SAMPLE corpus ---------------------------------------


def test_get_document(db, keys):
    doc = store.get_document(db, "confluence", *keys["cf-handbook"])
    assert doc["title"] == "Engineering Handbook"
    assert store.get_document(db, "confluence", 1) is None


def test_list_documents_container_scope(db, keys):
    got = {(r["key"],) for r in store.list_documents(db, "jira", container="payments", limit=100)}
    assert {keys["jira-sev2"], keys["jira-sub1"], keys["jira-private"]} <= got
    assert store.list_documents(db, "jira", container="no-such-project", limit=100) == []


def test_list_documents_author_scope(db):
    rows = store.list_documents(db, "confluence", author_email="ava@acme.com", limit=100)
    assert rows and all(r["author_email"] == "ava@acme.com" for r in rows)


def test_count_documents(db):
    assert store.count_documents(db, "jira", container="payments") >= 3
    assert store.count_documents(db, "confluence") >= 3
    assert store.count_documents(db, "jira", container="no-such-project") == 0


def test_has_visible_document_answers_existence_under_the_acl(db, acl):
    """The yes/no `count_documents` is asked for when a caller only needs to know whether a
    container holds anything they may read. It has to agree with the count on all three ACL
    states, including the empty principal set — an anonymous caller reaches nothing, and a helper
    that read an empty set as "unscoped" would report every container as reachable."""
    from backlot.acl import Caller

    scoped = acl.visible_ids(db, Caller(email="ava@acme.com", is_admin=False))
    for container in ("payments", "no-such-project"):
        for ids in (None, scoped, set()):
            expected = store.count_documents(db, "jira", container, ids) > 0
            assert store.has_visible_document(db, "jira", container, ids) is expected, (
                container,
                ids,
            )
    assert store.has_visible_document(db, "jira", "payments", None) is True
    assert store.has_visible_document(db, "jira", "payments", set()) is False


def test_list_documents_state_filter(db, keys):
    # gateway repo: gh-issue-1 is open (state NULL/"open"), gh-pr-1 is closed
    def listed(**kw):
        return {
            (r["repo"], r["number"])
            for r in store.list_documents(db, "github", container="gateway", limit=100, **kw)
        }

    issue, pull = keys["gh-issue-1"], keys["gh-pr-1"]
    assert issue in listed(state="open") and pull not in listed(state="open")
    assert pull in listed(state="closed") and issue not in listed(state="closed")
    # state=None (default) applies no filter -> both present
    assert {issue, pull} <= listed()


def test_count_documents_state_filter(db):
    assert store.count_documents(db, "github", container="gateway", state="open") == 1
    assert store.count_documents(db, "github", container="gateway", state="closed") == 1
    assert store.count_documents(db, "github", container="gateway") >= 2


def test_children(db, keys):
    # jira-sub1 is a subtask of jira-sev2; cf-oncall is a child page of cf-handbook
    assert keys["jira-sub1"] in {
        (r["key"],) for r in store.children(db, "jira", *keys["jira-sev2"])
    }
    assert keys["cf-oncall"] in {
        (r["id"],) for r in store.children(db, "confluence", *keys["cf-handbook"])
    }


def test_doc_comments(db, keys):
    cmts = store.doc_comments(db, "confluence", *keys["cf-oncall"])
    assert len(cmts) == 1 and "rate-limiter" in cmts[0]["body"]
    # a source with no comment table returns [] rather than erroring
    assert store.doc_comments(db, "slack", "whatever") == []


def test_containers(db):
    names = {c["name"] for c in store.list_containers(db, "confluence")}
    assert {"handbook", "people-ops"} <= names
    assert store.get_container(db, "confluence", "handbook")["group_id"] == "engineering"
    assert store.get_container(db, "confluence", "no-such") is None
    # S3 buckets are the grouping unit; both eng-artifacts objects share the engineering group
    assert store.get_container(db, "s3", "eng-artifacts")["group_id"] == "engineering"


def test_users(db):
    emails = set(store.all_user_emails(db))
    assert "ava@acme.com" in emails
    assert store.get_user(db, "ava@acme.com") is not None
    assert store.get_user(db, "nobody@acme.com") is None
    # `fireflies_users` is written at import, one row per user principal -- a unique-indexed lookup.
    assert store.fireflies_user_by_served_id(db, synth.fireflies_user_id("ava@acme.com")) == (
        "ava@acme.com"
    )
    assert store.fireflies_user_by_served_id(db, "not-a-real-served-id") is None
    # The table can drift from `principals`, which a map rebuilt from it per boot could not: every
    # `type='user'` principal must have EXACTLY one `fireflies_users` row, or `user(id:)` either
    # serves a fabricated user for an orphan row, or nulls out an id `users` just listed.
    user_principals = {r["id"] for r in db.execute("SELECT id FROM principals WHERE type = 'user'")}
    ff_users = {r[0] for r in db.execute("SELECT email FROM fireflies_users")}
    assert user_principals == ff_users


def test_jcol_parses_json_columns(db, keys):
    issue = store.get_document(db, "github", *keys["gh-issue-1"])
    assert store.jcol(issue, "labels") == ["bug", "gateway"]  # JSON-valued TEXT column
    assert store.jcol(issue, "no_such_col", default=["x"]) == ["x"]


# --- S3: SQL-pushed prefix / keyset pagination / ACL scoping --------------------


def _s3_mini_db(tmp_path):
    """A hand-built DB with two buckets and a handful of objects — enough to exercise
    prefix/keyset/ACL without going through the full BYO importer."""
    conn = store.connect_rw(tmp_path / "s3.sqlite")
    rows = [
        # (doc_id, bucket, key)
        ("d1", "b", "logs/2026/01/a.json"),
        ("d2", "b", "logs/2026/01/b.json"),
        ("d3", "b", "logs/2026/02/a.json"),
        ("d4", "b", "notes/readme.md"),
        ("d5", "other", "logs/2026/01/a.json"),  # same key, different bucket
    ]
    for _label, bucket, key in rows:
        conn.execute(
            "INSERT INTO s3_objects(bucket, key, author_email, title, content, created_ts) "
            "VALUES (?,?,?,?,?,1)",
            (bucket, key, "a@x.com", key, "body"),
        )
    # One object is ACL-restricted to group 'eng'; everything else is unrestricted (no s3_acl row
    # -> _acl_clause's EXISTS check only bites rows it has an entry for). An s3 grant names its
    # object by (bucket, key), the same pair the table is keyed on.
    conn.execute("INSERT INTO s3_acl VALUES ('b','logs/2026/01/b.json','group','eng')")
    conn.commit()
    return conn


def test_list_s3_objects_prefix_and_order(tmp_path):
    conn = _s3_mini_db(tmp_path)
    rows = store.list_s3_objects(conn, "b", prefix="logs/2026/01/")
    assert [r["key"] for r in rows] == ["logs/2026/01/a.json", "logs/2026/01/b.json"]
    # a bucket-only listing stays sorted and scoped to that bucket (d5 in "other" excluded)
    rows = store.list_s3_objects(conn, "b")
    assert [r["key"] for r in rows] == [
        "logs/2026/01/a.json",
        "logs/2026/01/b.json",
        "logs/2026/02/a.json",
        "notes/readme.md",
    ]


def test_list_s3_objects_prefix_no_like_wildcard_semantics(tmp_path):
    conn = _s3_mini_db(tmp_path)
    # the prefix filter is a byte range, not a LIKE pattern: '_'/'%' are ordinary bytes, not
    # wildcards, so a prefix containing them just fails to match (no escaping needed or done)
    assert store.list_s3_objects(conn, "b", prefix="logs_2026") == []
    assert store.list_s3_objects(conn, "b", prefix="logs%") == []


def test_key_successor_carries_past_the_last_code_point_instead_of_raising():
    """`chr(ord(c) + 1)` has nothing to return for the last code point, and both the prefix and the
    delimiter a client sends reach this — `?prefix=a\U0010ffff` was a 500 on the wire.

    The trailing run comes off and the character before it is incremented, which is still greater
    than every string starting with the argument. A string that is only that code point has no
    successor and says so with None."""
    assert store.key_successor("logs/") == "logs0"  # '/' + 1
    assert store.key_successor("a\U0010ffff") == "b"
    assert store.key_successor("a\U0010ffff\U0010ffff") == "b"
    assert store.key_successor("ab\U0010ffff") == "ac"
    assert store.key_successor("\U0010ffff") is None
    assert store.key_successor("\U0010ffff\U0010ffff") is None
    # Still an upper bound: every string with the prefix sorts below what comes back.
    for prefix, probe in (
        ("a\U0010ffff", "a\U0010ffff\U0010ffff"),
        ("ab\U0010ffff", "ab\U0010ffffz"),
    ):
        assert probe > prefix and probe < store.key_successor(prefix)


def test_key_successor_steps_over_the_surrogate_block_instead_of_into_it():
    """U+D7FF is one step below the surrogate block, which UTF-8 cannot encode and sqlite3 cannot
    bind, so the step goes over it to U+E000.

    That is still exact: a key sorting between the two would have to spell a surrogate, and a key
    stored as UTF-8 cannot. `tests/test_s3.py` holds the same bound reaching SQL over the wire."""
    assert store.key_successor("a\ud7ff") == "a\ue000"
    assert store.key_successor("\ud7ff") == "\ue000"
    assert store.key_successor("\ud7ff\U0010ffff") == "\ue000"
    for prefix in ("a\ud7ff", "\ud7ff"):
        assert prefix < prefix + "z" < store.key_successor(prefix)


def test_the_edge_bounds_key_successor_returns_reach_sql(tmp_path):
    """Whatever `key_successor` hands back has to work as a bound. The one that steps over the
    surrogate block is bindable as UTF-8 where U+D800 is not, and a prefix with no successor takes
    the lower bound alone — the same range, since every key at or above it starts with it."""
    conn = _s3_mini_db(tmp_path)
    for prefix in ("a\ud7ff", "\ud7ff", "\U0010ffff", "a\U0010ffff"):
        assert store.list_s3_objects(conn, "b", prefix=prefix) == []
    assert store.list_s3_objects(conn, "b", prefix="logs/") != []


def test_list_s3_objects_prefix_uses_index_range_not_like(tmp_path):
    """Fix 1 (perf): the prefix filter must compile to an explicit key range on idx_s3_key —
    NOT a LIKE scan — since SQLite only range-optimizes a LIKE under case_sensitive_like=ON,
    which this repo must not set (list_drive_by_name needs the default case-insensitive LIKE)."""
    conn = _s3_mini_db(tmp_path)
    prefix = "logs/2026/01/"
    succ = store.key_successor(prefix)
    plan = conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM s3_objects WHERE bucket = ? AND key >= ? AND key < ? "
        "ORDER BY key ASC",
        ("b", prefix, succ),
    ).fetchall()
    detail = " | ".join(row[-1] for row in plan)
    # The PRIMARY KEY's own index IS (bucket, key) now, so the range seek rides it
    # directly rather than a separate idx_s3_key.
    assert "USING INDEX sqlite_autoindex_s3_objects_1" in detail
    assert "LIKE" not in detail.upper()
    flat = detail.replace(" ", "")
    assert "key>" in flat and "key<" in flat


def test_list_s3_objects_prefix_case_sensitive(tmp_path):
    """Fix 2 (correctness): a direct consequence of the byte-range prefix filter (BINARY
    collation) — prefix matching is case-SENSITIVE, matching real S3's byte-exact semantics.
    Objects live only under the lowercase "logs/" prefix; an uppercase "LOGS/" prefix query must
    not match them (a case-insensitive LIKE would wrongly match)."""
    conn = store.connect_rw(tmp_path / "s3_case.sqlite")
    for key in ("logs/a.json", "logs/b.json"):
        conn.execute(
            "INSERT INTO s3_objects(bucket, key, author_email, title, content, created_ts) "
            "VALUES (?,?,?,?,?,1)",
            ("b", key, "a@x.com", key, "body"),
        )
    conn.commit()
    assert [r["key"] for r in store.list_s3_objects(conn, "b", prefix="LOGS/")] == []
    assert [r["key"] for r in store.list_s3_objects(conn, "b", prefix="logs/")] == [
        "logs/a.json",
        "logs/b.json",
    ]


def test_list_s3_objects_keyset_pagination(tmp_path):
    conn = _s3_mini_db(tmp_path)
    page1 = store.list_s3_objects(conn, "b", limit=2)
    assert [r["key"] for r in page1] == ["logs/2026/01/a.json", "logs/2026/01/b.json"]
    page2 = store.list_s3_objects(conn, "b", start_after=page1[-1]["key"], limit=2)
    assert [r["key"] for r in page2] == ["logs/2026/02/a.json", "notes/readme.md"]
    # keyset pagination never re-returns the boundary key, and pages don't overlap
    assert not {r["key"] for r in page1} & {r["key"] for r in page2}


def test_list_s3_objects_acl_scoped(tmp_path):
    conn = _s3_mini_db(tmp_path)
    all_keys = {r["key"] for r in store.list_s3_objects(conn, "b", prefix="logs/2026/01/")}
    assert all_keys == {"logs/2026/01/a.json", "logs/2026/01/b.json"}
    scoped_keys = {
        r["key"]
        for r in store.list_s3_objects(conn, "b", prefix="logs/2026/01/", visible_ids={"eng"})
    }
    assert scoped_keys == {"logs/2026/01/b.json"}  # only d2, granted to group 'eng'
    none_visible = store.list_s3_objects(conn, "b", prefix="logs/2026/01/", visible_ids={"nobody"})
    assert none_visible == []


def test_s3_by_bucket_key(tmp_path):
    conn = _s3_mini_db(tmp_path)
    assert store.s3_by_bucket_key(conn, "b", "logs/2026/01/a.json")["key"] == "logs/2026/01/a.json"
    # the trap: key alone is not unique -- the same key in a different bucket is a different row
    assert store.s3_by_bucket_key(conn, "other", "logs/2026/01/a.json")["bucket"] == "other"
    assert store.s3_by_bucket_key(conn, "b", "nope") is None
    # d2 ("logs/2026/01/b.json") is ACL-restricted to group 'eng'; a non-empty visible_ids
    # granting nothing must still 404 it (runs _acl_clause's EXISTS branch, not its AND 0
    # short-circuit), while the granted group finds it.
    assert store.s3_by_bucket_key(conn, "b", "logs/2026/01/b.json", visible_ids={"nobody"}) is None
    found = store.s3_by_bucket_key(conn, "b", "logs/2026/01/b.json", visible_ids={"eng"})
    assert found["key"] == "logs/2026/01/b.json"


# --- Drive: storage usage -------------------------------------------------------


def _drive_usage_db(tmp_path, rows=None):
    """A hand-built Drive corpus whose byte count differs from its character count — the ASCII
    SAMPLE cannot tell the two apart, and that difference is the whole point of the helper."""
    conn = store.connect_rw(tmp_path / "gdrive.sqlite")
    rows = rows or [
        # (doc_id, content, subtype, trashed, group) — "안녕" is 2 characters but 6 UTF-8 bytes. A
        # binary subtype, since a native file's size floor would hide these byte counts.
        ("g1", "abc", "pdf", 0, "acme"),  # 3 bytes
        ("g2", "안녕", "pdf", 0, "eng"),  # 6 bytes
        ("g3", "trash", "pdf", 1, "acme"),  # 5 bytes, in the trash
    ]
    for doc_id, content, subtype, trashed, group in rows:
        conn.execute(
            "INSERT INTO gdrive_files(id, folder, author_email, title, content, subtype, "
            "created_ts, trashed) VALUES (?,?,?,?,?,?,1,?)",
            # `id` is the primary key; nothing here reads it back, so the fixture's own
            # label serves as one rather than the real synth.gdrive_file_id — this DB is
            # hand-built to bypass the importer.
            (doc_id, "f", "a@x.com", doc_id, content, subtype, trashed),
        )
        # Every doc gets a grant, as the importers write one: a `visible_ids` filter passes only
        # rows that HAVE a matching google_drive_acl row, so a doc with no grant is invisible to
        # any scoped caller.
        conn.execute("INSERT INTO google_drive_acl VALUES (?,?,?)", (doc_id, "group", group))
    conn.commit()
    return conn


def test_drive_usage_bytes_counts_utf8_bytes_not_characters(tmp_path):
    """``about.get``'s storageQuota has to agree with the ``size`` files.list serves, which is
    ``len(content.encode("utf-8"))``. SQLite's ``length()`` on a TEXT column counts CHARACTERS, so
    a non-ASCII doc would under-report unless the sum casts to BLOB first."""
    conn = _drive_usage_db(tmp_path)
    total, trashed = store.drive_usage_bytes(conn)
    assert total == 3 + 6 + 5  # not 3 + 2 + 5, which is what length(content) would give
    assert trashed == 5


def test_drive_usage_bytes_is_acl_scoped(tmp_path):
    """Usage is per-caller: a token that cannot read a file must not be told its size, or the
    quota number would leak the weight of a corpus the caller has no access to."""
    conn = _drive_usage_db(tmp_path)
    assert store.drive_usage_bytes(conn, visible_ids={"acme", "eng"}) == (3 + 6 + 5, 5)
    assert store.drive_usage_bytes(conn, visible_ids={"acme"}) == (3 + 5, 5)  # g2 invisible
    assert store.drive_usage_bytes(conn, visible_ids={"eng"}) == (6, 0)  # g2 only, untrashed
    assert store.drive_usage_bytes(conn, visible_ids=set()) == (0, 0)  # sees nothing


def test_drive_usage_bytes_floors_each_native_file_at_one_kibibyte(tmp_path):
    """A native file's `size` is never under 1024, so the quota is the sum of those sizes: a Doc, a
    Sheet and a Slide deck count 1024 each (a missing subtype is a Doc), a native file above the
    floor counts its bytes, and a binary file, whose floor is not measured, counts its length. A
    trashed native file counts toward the trash at the same floor."""
    conn = _drive_usage_db(
        tmp_path,
        [
            ("n1", "abc", "document", 0, "acme"),  # 3 bytes -> 1024
            ("n2", "a,b", "spreadsheet", 0, "acme"),  # 3 bytes -> 1024
            ("n3", "one", "presentation", 0, "acme"),  # 3 bytes -> 1024
            ("n4", "tiny", None, 0, "acme"),  # no subtype is a Doc -> 1024
            ("n5", "x" * 1500, "document", 0, "acme"),  # above the floor -> 1500
            ("n6", "gone", "document", 1, "acme"),  # trashed -> 1024 in both totals
            ("b1", "%PDF-1.7", "pdf", 0, "acme"),  # binary -> 8
        ],
    )
    assert store.drive_usage_bytes(conn) == (1024 * 5 + 1500 + 8, 1024)


# --- Drive: a spreadsheet's stored grid ------------------------------------------


def _gdrive_sheets_db(tmp_path):
    """One spreadsheet with two sheets, inserted out of index order so the accessor's ORDER BY is
    the thing under test rather than insertion order."""
    conn = store.connect_rw(tmp_path / "sheets.sqlite")
    conn.execute(
        "INSERT INTO gdrive_files (id, folder, author_email, title, content, created_ts) "
        "VALUES ('1abc', 'sales', 'a@x.com', 'Q3 pipeline', 'Region,Deals', 1)"
    )
    for idx, sid, title in ((1, 562149769, "Raw"), (0, 0, "Summary")):
        conn.execute(
            "INSERT INTO gdrive_sheets (file_id, sheet_index, sheet_id, title, grid) "
            "VALUES (?, ?, ?, ?, ?)",
            ("1abc", idx, sid, title, json.dumps([["Region", "Deals"], ["EMEA", 12]])),
        )
    conn.commit()
    return conn


def test_gdrive_sheets_for_returns_sheets_in_index_order(tmp_path):
    """`spreadsheets.get` emits sheets by `index`, so the store hands them back in it. A file with
    no stated grid has no rows here at all -- that is how the prose path is recognised."""
    conn = _gdrive_sheets_db(tmp_path)
    rows = store.gdrive_sheets_for(conn, "1abc")
    assert [(r["sheet_index"], r["sheet_id"], r["title"]) for r in rows] == [
        (0, 0, "Summary"),
        (1, 562149769, "Raw"),
    ]
    assert json.loads(rows[0]["grid"]) == [["Region", "Deals"], ["EMEA", 12]]
    assert store.gdrive_sheets_for(conn, "1nope") == []


def test_gdrive_replace_sheets_is_idempotent(tmp_path):
    """An `--append` that re-imports a document upserts its `gdrive_files` row, so its sheets have
    to be replaced wholesale rather than added to -- otherwise a workbook that lost a sheet keeps
    serving it, and one that kept the same sheets doubles them."""
    conn = _gdrive_sheets_db(tmp_path)
    store.gdrive_replace_sheets(conn, "1abc", [(0, 0, "Only", "[[1]]")])
    rows = store.gdrive_sheets_for(conn, "1abc")
    assert [(r["sheet_index"], r["title"]) for r in rows] == [(0, "Only")]


def test_gdrive_sheets_rejects_two_sheets_sharing_an_id_in_one_file(tmp_path):
    """`sheetId` is what a client addresses a sheet by, so two in one workbook holding the same one
    leaves one of them unreachable. The unique index turns that into a loud import failure."""
    conn = _gdrive_sheets_db(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO gdrive_sheets (file_id, sheet_index, sheet_id, title, grid) "
            "VALUES ('1abc', 2, 562149769, 'Clash', '[]')"
        )


# --- HubSpot: polymorphic objects + associations --------------------------------


def _hubspot_mini_db(tmp_path):
    """A hand-built CRM: two contacts, one company, one deal, plus associations — enough to
    exercise object-type scoping and association lookup without the BYO importer."""
    conn = store.connect_rw(tmp_path / "hs.sqlite")
    rows = [
        # (doc_id, object_type, title, properties)
        ("c1", "contacts", "Ava Stone", '{"firstname": "Ava", "lastname": "Stone"}'),
        ("c2", "contacts", "Bob Reyes", '{"firstname": "Bob", "lastname": "Reyes"}'),
        ("co1", "companies", "Acme Health", '{"name": "Acme Health"}'),
        ("d1", "deals", "Acme renewal", '{"dealname": "Acme renewal", "amount": "50000"}'),
    ]
    for record_id, object_type, title, properties in rows:
        conn.execute(
            "INSERT INTO hubspot_objects(id, object_type, author_email, title, content, "
            "properties, created_ts) VALUES (?,?,?,?,?,?,1)",
            # `id` is the primary key; the fixture's own label serves as one rather than the
            # real synth.hubspot_record_id, since this DB is hand-built to bypass the importer.
            (record_id, object_type, "owner@x.com", title, title, properties),
        )
    # Both contacts belong to the company; the deal is associated with the company too.
    # Real HubSpot associations are bidirectional with a distinct type id per direction, so a row
    # is stored per direction and a lookup is a plain (from_id, to_type) match.
    for from_doc, from_type, to_doc, to_type in [
        ("c1", "contacts", "co1", "companies"),
        ("c2", "contacts", "co1", "companies"),
        ("d1", "deals", "co1", "companies"),
        ("co1", "companies", "c1", "contacts"),
        ("co1", "companies", "c2", "contacts"),
        ("co1", "companies", "d1", "deals"),
    ]:
        conn.execute(
            "INSERT INTO hubspot_associations(from_id, from_type, to_id, to_type, "
            "assoc_category, assoc_type_id, label) VALUES (?,?,?,?,'HUBSPOT_DEFINED',1,NULL)",
            (from_doc, from_type, to_doc, to_type),
        )
    # Every doc carries an ACL grant, as the importers write them: org-wide for most, and c2
    # restricted to group 'sales'.
    for doc_id, ptype, pid in [
        ("c1", "group", "everyone"),
        ("c2", "group", "sales"),
        ("co1", "group", "everyone"),
        ("d1", "group", "everyone"),
    ]:
        conn.execute("INSERT INTO hubspot_acl VALUES (?,?,?)", (doc_id, ptype, pid))
    conn.commit()
    return conn


def test_list_hubspot_objects_scoped_by_object_type(tmp_path):
    conn = _hubspot_mini_db(tmp_path)
    # the object type is the grouping unit, so the generic container scope selects by it
    assert [r["id"] for r in store.list_documents(conn, "hubspot", container="contacts")] == [
        "c1",
        "c2",
    ]
    assert [r["id"] for r in store.list_documents(conn, "hubspot", container="deals")] == ["d1"]


def test_hubspot_associations_from_a_record(tmp_path):
    conn = _hubspot_mini_db(tmp_path)
    rows = store.hubspot_associations(conn, "c1", "companies")
    assert [r["to_id"] for r in rows] == ["co1"]
    assert rows[0]["assoc_category"] == "HUBSPOT_DEFINED"
    assert rows[0]["assoc_type_id"] == 1


def test_hubspot_associations_filtered_to_the_target_type(tmp_path):
    conn = _hubspot_mini_db(tmp_path)
    # c1 has no association to deals, only to companies
    assert store.hubspot_associations(conn, "c1", "deals") == []


def test_hubspot_associations_acl_scoped_on_the_target(tmp_path):
    """An association must not leak a record the caller cannot read — the ACL applies to the
    *target*, since that is the record whose existence the response reveals."""
    conn = _hubspot_mini_db(tmp_path)
    # admin (visible_ids=None) sees both contacts of the company
    assert [r["to_id"] for r in store.hubspot_associations(conn, "co1", "contacts")] == [
        "c1",
        "c2",
    ]
    # a caller with only 'everyone' cannot read c2, so that association is not revealed
    rows = store.hubspot_associations(conn, "co1", "contacts", visible_ids={"everyone"})
    assert [r["to_id"] for r in rows] == ["c1"]
    # a caller in 'sales' reads c2 but not c1
    rows = store.hubspot_associations(conn, "co1", "contacts", visible_ids={"sales"})
    assert [r["to_id"] for r in rows] == ["c2"]


# --- connection tuning ----------------------------------------------------------


def test_connect_rw_busy_timeout(tmp_path):
    c = store.connect_rw(tmp_path / "rw.sqlite", busy_ms=12345)
    try:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 12345
    finally:
        c.close()


def test_connect_rw_fresh_db_still_works(tmp_path, monkeypatch):
    """The schema runs inside one transaction, the one the comment in `connect_rw` asks for."""
    statements: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    conn = store.connect_rw(tmp_path / "fresh.sqlite")
    try:
        assert not conn.in_transaction
        assert _outside_a_transaction(statements) == []
        cols = {r[1] for r in conn.execute("PRAGMA table_info(github_items)")}
        assert {"path", "changed_paths"} <= cols
        ccols = {r[1] for r in conn.execute("PRAGMA table_info(github_comments)")}
        assert {"path", "line", "diff_hunk"} <= ccols
    finally:
        conn.close()


def test_github_comments_splits_review_from_conversation(tmp_path):
    """github_comments holds two resources real GitHub keeps apart, discriminated by `path`: a row
    WITH one is a line-anchored review comment (/pulls/{n}/comments), one without is a conversation
    comment (/issues/{n}/comments). Serving either from an unsplit read duplicates it under a
    resource that means something else.

    A github-specific reader because the shared doc_comments SELECT is one column list for six
    tables and cannot carry github-only columns."""
    conn = store.connect_rw(tmp_path / "c.sqlite")
    rows = [
        ("c1", 1, "looks good overall", None, None),
        ("c2", 2, "this branch is dead", "src/a.py", 12),
        ("c3", 3, "and here too", "src/a.py", 40),
    ]
    for cid, seq, body, path, line in rows:
        conn.execute(
            "INSERT INTO github_comments(id,repo,number,seq,author_email,body,created_ts,"
            "path,line) VALUES(?,'gw',1,?,'a@x',?,1,?,?)",
            (cid, seq, body, path, line),
        )
    conn.commit()
    assert [c["id"] for c in store.github_comments(conn, "gw", 1)] == ["c1", "c2", "c3"]
    assert [c["id"] for c in store.github_comments(conn, "gw", 1, anchored=False)] == ["c1"]
    anchored = store.github_comments(conn, "gw", 1, anchored=True)
    assert [c["id"] for c in anchored] == ["c2", "c3"]
    assert (anchored[0]["path"], anchored[0]["line"]) == ("src/a.py", 12)


def test_confluence_served_ids_are_unique_even_when_the_seed_collides(tmp_path, monkeypatch):
    """`synth.confluence_id` draws from 9,000,000 values, so a large space collides by the birthday
    bound — ~222 in a 60,000-page corpus, and a collision leaves one page unreachable by its own
    id. Forced here by collapsing the seed.

    Patches `store.ID_SEED` directly, NOT `synth.confluence_id` (`monkeypatch.setattr(byo.synth,
    "confluence_id", ...)`, the original shape of this test): `store.id_seed("confluence")`
    — what `_assign_confluence_id` actually calls — returns the tuple element `ID_SEED` captured
    when `backlot.store` was first imported, a bound reference to the function object, not a live
    attribute lookup. Patching the module attribute afterward cannot reach it — verified: it left
    every page with a distinct, real hash, so the collision below never actually happened and the
    assertions passed for the wrong reason. `monkeypatch.setitem` replaces the tuple the accessor
    actually reads.
    """
    from backlot.importer import byo
    from tests._helpers import build_corpus

    monkeypatch.setitem(store.ID_SEED, "confluence", (lambda doc_id: 7, None))
    s = build_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "space": "wiki",
                "doc_id": f"p{i}",
                "title": f"Page {i}",
                "content": "x",
                "author_email": "a@acme.com",
            }
            for i in range(5)
        ],
    )
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    served = [r["id"] for r in conn.execute("SELECT id FROM confluence_pages")]
    assert len(served) == 5 and len(set(served)) == 5 and all(served)
    # The collapsed seed actually landed: p0 (the first page processed, before anything is taken)
    # is served exactly 7, the forced value -- not some real hash. If this drifts back to a real
    # hash, the patch has gone inert again, silently, the same way it did before.
    assert store.confluence_by_id(conn, 7)["title"] == "Page 0"
    for sid in served:
        assert store.confluence_by_id(conn, sid)["id"] == sid
    conn.close()

    # A re-import is REFUSED. confluence and hubspot are probed like github and jira, so a
    # re-imported row that stated no identity would be recomputed, land on a different id and
    # duplicate in silence -- an append that omits `content_id` / `record_id` is refused instead,
    # the same rule the other two probed sources follow.
    with pytest.raises(SystemExit, match="must carry"):
        byo.load(s.data_dir / "_corpus.jsonl", s, reset=False)
    conn = store.connect_ro(s.db_path)
    assert sorted(r["id"] for r in conn.execute("SELECT id FROM confluence_pages")) == sorted(
        served
    ), "the refused append left every id exactly as the first import assigned it"
    conn.close()


def test_notion_served_ids_are_stored_and_resolve(tmp_path, monkeypatch):
    """Notion has TWO synthesized id spaces per row: `served_id` (synth.notion_id), every
    row, like gmail unprobed since synth._uuid_from draws from the full digest space; and
    `served_data_source_id` (synth.notion_data_source_id), the 2025-09-03 API's data source id for
    a DATABASE row only -- real Notion has no data source for a page, so a page's column stays
    NULL rather than colliding with anything.

    `served_data_source_id` is assigned directly from `synth.notion_data_source_id` in
    importer.byo, not through `store.ID_SEED` (that registry stays one column per source, see
    its own comment) -- so forcing ITS collision needs `monkeypatch.setattr(synth, ...)`, the
    opposite of `served_id`'s: `store.ID_SEED`'s tuple captures the seed function object at
    `backlot.store` import time (see the confluence/gmail tests above), so `served_id`'s collision
    needs `monkeypatch.setitem` on the registry, while `synth.notion_data_source_id` is looked up
    live off the module at call time in importer.byo (`from backlot import ... synth`), so patching
    the module attribute reaches it just fine there.

    Also covers: a database demoted to a non-database on a later import of the SAME doc_id (two records sharing one doc_id are both written, the later
    one winning -- see importer.byo's `seen.add` comment) must clear the stale
    served_data_source_id, not leave the earlier import's value in place for a row that is now a
    page."""
    from tests._helpers import build_corpus

    docs = [
        {
            "source_type": "notion",
            "teamspace": "eng",
            "doc_id": "p0",
            "title": "Page 0",
            "content": "x",
            "author_email": "a@acme.com",
        },
        {
            "source_type": "notion",
            "teamspace": "eng",
            "doc_id": "db0",
            "subtype": "database",
            "title": "DB 0",
            "content": "x",
            "author_email": "a@acme.com",
        },
        {
            "source_type": "notion",
            "teamspace": "eng",
            "doc_id": "db1",
            "subtype": "database",
            "title": "DB 1",
            "content": "x",
            "author_email": "a@acme.com",
        },
    ]
    s = build_corpus(tmp_path / "ok", docs)
    conn = store.connect_ro(s.db_path)
    rows = {r["id"]: r for r in conn.execute("SELECT id, title, data_source_id FROM notion_pages")}
    page, database = synth.notion_id("p0"), synth.notion_id("db0")
    assert set(rows) >= {page, database}
    assert rows[database]["data_source_id"] == synth.notion_data_source_id("db0")
    # a page never gets a data source id -- real Notion has no query target for a page.
    assert rows[page]["data_source_id"] is None
    assert store.notion_by_id(conn, page)["title"] == rows[page]["title"]
    assert (
        store.notion_by_data_source_id(conn, synth.notion_data_source_id("db0"))["id"] == database
    )
    # the two id spaces don't alias each other -- a page's own id must not also resolve as SOME
    # row's data source id (the reader must query data_source_id, not id).
    assert store.notion_by_data_source_id(conn, page) is None
    # notion_by_data_source_id must apply visible_ids like notion_by_id does -- a
    # principal with no grant on db0 gets no row, not the unscoped one. A non-empty set, so
    # _acl_clause takes its EXISTS branch rather than the empty-set "AND 0" short-circuit.
    assert (
        store.notion_by_data_source_id(
            conn, synth.notion_data_source_id("db0"), visible_ids={"nobody"}
        )
        is None
    )
    conn.close()

    # Regression: a doc_id imported once as a database, then again (later in the same corpus) as
    # a non-database, must not keep answering to its old data-source id -- that would serve a page
    # as a data source (get_data_source relies on a served_data_source_id match implying
    # subtype='database'; see the comment on the importer's notion block).
    flip_docs = [
        {
            "source_type": "notion",
            "teamspace": "eng",
            "doc_id": "flip",
            "subtype": "database",
            "title": "Was a DB",
            "content": "x",
            "author_email": "a@acme.com",
        },
        {
            "source_type": "notion",
            "teamspace": "eng",
            "doc_id": "flip",
            "title": "Now a page",
            "content": "x",
            "author_email": "a@acme.com",
        },
    ]
    s = build_corpus(tmp_path / "flip", flip_docs)
    conn = store.connect_ro(s.db_path)
    row = conn.execute(
        "SELECT subtype, data_source_id FROM notion_pages WHERE title = 'Now a page'"
    ).fetchone()
    assert row["subtype"] != "database"
    assert row["data_source_id"] is None
    assert store.notion_by_data_source_id(conn, synth.notion_data_source_id("flip")) is None
    conn.close()

    monkeypatch.setitem(store.ID_SEED, "notion", (lambda seed: "0" * 32, None))
    with pytest.raises(SystemExit, match="already resolves to"):
        build_corpus(tmp_path / "collide-served-id", docs)
    monkeypatch.undo()

    monkeypatch.setattr(synth, "notion_data_source_id", lambda doc_id: "1" * 32)
    with pytest.raises(sqlite3.IntegrityError):
        build_corpus(tmp_path / "collide-data-source-id", docs)


def test_hubspot_served_ids_probe_on_a_collision_and_stay_stable_across_a_reimport(
    tmp_path, monkeypatch
):
    """`synth.hubspot_record_id` draws from 9,000,000,000 values -- wide enough to look safe, but
    unlike gmail's 2**63 and notion's UUID space it is STILL not wide enough to skip a probe:
    measured over synthetic corpora it collides ~16 times at 500k documents. So hubspot follows
    CONFLUENCE's probe-and-walk, not gmail's/notion's bare-seed shape.

    Forced here by collapsing the seed to a CONSTANT -- and the assertion is the OPPOSITE of
    gmail's forced-collision test: gmail's must ABORT the import (no probe -- a duplicate is a
    loud UNIQUE-index failure), while hubspot's must still produce N DISTINCT served_ids, each
    resolving to its own record, because the probe is what absorbs the collision instead of
    surfacing it.

    Patches `store.ID_SEED` directly, NOT `synth.hubspot_record_id`: `store.served_id_seed
    ("hubspot")` -- what `_assign_hubspot_id` actually calls -- returns the tuple element
    `ID_SEED` captured when `backlot.store` was first imported, a bound reference to the
    function object, not a live attribute lookup. `monkeypatch.setattr(synth, ...)` cannot reach
    it (see the confluence/gmail/notion tests above for the same defect); `monkeypatch.setitem`
    replaces the tuple the accessor actually reads.
    """
    from backlot.importer import byo
    from tests._helpers import build_corpus

    monkeypatch.setitem(store.ID_SEED, "hubspot", (lambda doc_id: "1000000000", None))
    docs = [
        {
            "source_type": "hubspot",
            "doc_id": f"h{i}",
            "object_type": "companies",
            "title": f"Co {i}",
            "content": "x",
            "author_email": "a@acme.com",
            "properties": {"name": f"Co {i}"},
        }
        for i in range(5)
    ]
    s = build_corpus(tmp_path, docs)
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    served = [r["id"] for r in conn.execute("SELECT id FROM hubspot_objects")]
    assert len(served) == 5 and len(set(served)) == 5 and all(served)
    # The collapsed seed actually landed: h0 (the first record processed, before anything is
    # taken) is served exactly the forced value -- not some real hash. If this drifts back to a
    # real hash, the patch has gone inert again, silently, the same way it did before.
    assert store.hubspot_by_id(conn, "1000000000")["title"] == "Co 0"
    for sid in served:
        row = store.hubspot_by_id(conn, sid)
        assert row is not None and row["id"] == sid
    conn.close()

    # A re-import is REFUSED. confluence and hubspot are probed like github and jira, so a
    # re-imported row that stated no identity would be recomputed, land on a different id and
    # duplicate in silence -- an append that omits `content_id` / `record_id` is refused instead,
    # the same rule the other two probed sources follow.
    with pytest.raises(SystemExit, match="must carry"):
        byo.load(s.data_dir / "_corpus.jsonl", s, reset=False)
    conn = store.connect_ro(s.db_path)
    assert sorted(r["id"] for r in conn.execute("SELECT id FROM hubspot_objects")) == sorted(
        served
    ), "the refused append left every id exactly as the first import assigned it"
    conn.close()


def test_hubspot_associations_carry_the_targets_own_served_id_through_a_collision(
    tmp_path, monkeypatch
):
    """`hubspot_associations` joins to `hubspot_objects` for the target's OWN stored `served_id`
    (as `to_served_id`) rather than leaving the v4 payload to recompute
    `synth.hubspot_record_id(to_doc_id)` the way gmail's `threadId` re-hashes a root row (see
    `routers.google._gmail_ids`). That shortcut is safe for gmail because its seed is never probed
    -- hash and stored column always agree -- but hubspot's IS probed: a collision walk can
    move a record to an id different from its raw hash, and the association payload must report
    the one the target's own row actually resolves at.

    Forced the same way the served-id collision test above does: the seed collapsed to a
    constant, so of the two companies below, whichever is assigned second gets walked away from
    the forced value -- and `to_served_id` must track whichever one that turns out to be, not the
    raw hash.
    """
    from tests._helpers import tiny_corpus

    monkeypatch.setitem(store.ID_SEED, "hubspot", (lambda doc_id: "1000000000", None))
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "hubspot",
                "doc_id": "co0",
                "object_type": "companies",
                "title": "Co 0",
                "content": "x",
                "author_email": "a@acme.com",
                "properties": {"name": "Co 0"},
            },
            {
                "source_type": "hubspot",
                "doc_id": "co1",
                "object_type": "companies",
                "title": "Co 1",
                "content": "x",
                "author_email": "a@acme.com",
                "properties": {"name": "Co 1"},
                "associations": [{"to": "co0", "label": "Sibling"}],
            },
        ],
    )
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    actual = {r["title"]: r["id"] for r in conn.execute("SELECT id, title FROM hubspot_objects")}
    # The collision was actually forced (both start from "1000000000") AND resolved to two
    # distinct values -- otherwise the join below would trivially "match" against a value neither
    # side actually had to walk away from.
    assert len(set(actual.values())) == 2
    rows = store.hubspot_associations(conn, actual["Co 1"], "companies")
    assert rows[0]["to_id"] == actual["Co 0"]
    back = store.hubspot_associations(conn, actual["Co 0"], "companies")
    assert back[0]["to_id"] == actual["Co 1"]


def test_github_numbers_probe_on_a_collision_and_stay_stable_across_a_reimport(
    tmp_path, monkeypatch
):
    """github's served number, like hubspot's/confluence's, is PROBED against a collision, not
    stored as the bare hash: `synth.github_number`'s space is only 1..90,000 PER REPO -- the
    tightest of the probed sources (see store.ID_SEED's `scope`) -- so a real corpus collides far
    short of the birthday bound. Forced here by collapsing the seed to a constant, the same
    shape as the hubspot test above.

    Also covers, in one corpus, the two things specific to github among the probed sources:
    - `kind='file'` rows are excluded from the number space entirely, not merely probed around --
      their number stays NULL, and several coexist under the UNIQUE (repo, number)
      index alongside the 5 resolved issue numbers IN THE SAME REPO, which this import succeeding
      at all already proves (SQLite exempts NULL from a UNIQUE constraint).
    - Stability across a re-import: unlike confluence's/hubspot's assignment (computed inline per
      record, memoized on the `_Loader` as it goes), github's is a DEFERRED pass
      (`resolve_github_numbers`) run once every record has loaded, and it is THAT method's own
      `_github_numbers` memo -- populated by `seed_tracker_ids` before this run's insert can reset
      the column to NULL -- that a replay actually depends on to reproduce the same numbers, not
      the corpus alone.

    Patches `store.ID_SEED` directly, NOT `synth.github_number`: `store.served_id_seed
    ("github")` -- what `_assign_github_number` actually calls -- returns the tuple element
    `ID_SEED` captured when `backlot.store` was first imported, a bound reference to the
    function object, not a live attribute lookup (see the confluence/gmail/notion/hubspot tests
    above for the same defect with `monkeypatch.setattr`).
    """
    from backlot.importer import byo
    from tests._helpers import build_corpus

    monkeypatch.setitem(store.ID_SEED, "github", (lambda seed: 7, "repo"))
    docs = [
        {
            "source_type": "github",
            "doc_id": f"g{i}",
            "repo": "core",
            "title": f"Issue {i}",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for i in range(5)
    ] + [
        {
            "source_type": "github",
            "doc_id": f"g-file-{i}",
            "repo": "core",
            "subtype": "file",
            "path": f"src/f{i}.py",
            "title": f"f{i}.py",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for i in range(3)
    ]
    s = build_corpus(tmp_path, docs)
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    issues = {
        r["title"]: r["number"]
        for r in conn.execute("SELECT title, number FROM github_items WHERE kind != 'file'")
    }
    files = [
        r["number"] for r in conn.execute("SELECT number FROM github_items WHERE kind = 'file'")
    ]
    # The collapsed seed actually landed -- g0, the first row processed (before anything is
    # taken), is served exactly the forced value, not some real hash -- AND resolved to 5
    # DISTINCT numbers, otherwise the collision below never actually happened and the rest of
    # this test passed for the wrong reason.
    assert issues["Issue 0"] == 7
    assert len(issues) == 5 and len(set(issues.values())) == 5
    for title, n in issues.items():
        assert store.github_by_number(conn, "core", n)["title"] == title
    # Every file carries a number too, since (repo, number) is the primary key -- assigned AFTER
    # every issue, so none of them took a number an issue wanted.
    assert len(files) == 3 and all(n is not None for n in files)
    assert not set(files) & set(issues.values())
    conn.close()

    # A re-import is REFUSED, and github is the source where that can be enforced: a
    # record may state its own `number`, so an append that omits one is refused rather than
    # adding the row a second time under a freshly probed number. Contrast the confluence and
    # hubspot versions of this check, whose records have no such field and therefore duplicate.
    with pytest.raises(SystemExit, match="must carry `number`"):
        byo.load(s.data_dir / "_corpus.jsonl", s, reset=False)
    conn = store.connect_ro(s.db_path)
    replay = {
        r["title"]: r["number"]
        for r in conn.execute("SELECT title, number FROM github_items WHERE kind != 'file'")
    }
    assert replay == issues, "the refused append left every number as it was"
    conn.close()


def test_github_serves_one_number_column(tmp_path, monkeypatch):
    """`number` holds the number the API serves, whether the corpus wrote it or the import assigned
    it. There is no second column.

    The two were separate so "provided" could mean exactly `number IS NOT NULL` — a distinction the
    old boot-time resolver needed on every start. Assignment moved to import time, where provenance
    comes from the incoming record rather than from a column, so at the moment the deferred pass
    runs "provided" means precisely "already non-NULL" and the second column has nothing left to
    say. See `docs/superpowers/plans/2026-08-14-identifier-consolidation.md`.

    The seed is collapsed onto the number a sibling PROVIDED, so the probe has to move the keyless
    row off it — proving the provided value wins its spelling and both kinds share one column.
    """
    from tests._helpers import build_corpus

    cols = {
        r[1]
        for r in store.connect_rw(tmp_path / "s.sqlite").execute("PRAGMA table_info(github_items)")
    }
    assert "number" in cols and "served_number" not in cols and "doc_id" not in cols
    assert store.id_column("github") == "number"

    monkeypatch.setitem(store.ID_SEED, "github", (lambda seed: 7, "repo"))
    s = build_corpus(
        tmp_path / "c",
        [
            {
                "source_type": "github",
                "doc_id": "g-provided",
                "repo": "core",
                "number": 7,
                "title": "provided",
                "content": "x",
                "author_email": "a@acme.com",
            },
            {
                "source_type": "github",
                "doc_id": "g-derived",
                "repo": "core",
                "title": "derived",
                "content": "x",
                "author_email": "a@acme.com",
            },
        ],
    )
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    got = {r["title"]: r["number"] for r in conn.execute("SELECT title, number FROM github_items")}
    assert got["provided"] == 7, "the corpus's number is served verbatim"
    assert got["derived"] != 7, "the keyless row must move off the taken spelling"
    for title, num in got.items():
        assert store.github_by_number(conn, "core", num)["title"] == title
    conn.close()


def test_github_by_number_is_scoped_to_its_repo(tmp_path, monkeypatch):
    """(final review, I-2) The SAME number in two different repos is the NORMAL case here, not an
    exotic one -- GitHub numbers restart per repo, and `(repo, number)` is the whole UNIQUE
    index's scope (see store.ID_SEED's `scope` for github, and idx_github_served).
    `github_by_number`'s `WHERE repo = ? AND {col} = ?` is therefore the ONLY thing that
    keeps two same-numbered issues in different repos from resolving to each other -- there is no
    other predicate backing it up. jira's byte-identical predicate already has this sibling
    (`test_jira_by_served_number_is_scoped_to_its_project`); github never got its own.

    Forces the collision directly via a collapsed seed (`monkeypatch.setitem`, not
    `monkeypatch.setattr` -- see the collision test above for why), rather than hoping two
    independent hashes coincide."""
    from tests._helpers import build_corpus

    monkeypatch.setitem(store.ID_SEED, "github", (lambda seed: 7, "repo"))
    s = build_corpus(
        tmp_path,
        [
            {
                "source_type": "github",
                "doc_id": "a0",
                "repo": "alpha",
                "title": "gh-a in alpha",
                "content": "x",
                "author_email": "a@acme.com",
            },
            {
                "source_type": "github",
                "doc_id": "b0",
                "repo": "bravo",
                "title": "gh-b in bravo",
                "content": "x",
                "author_email": "a@acme.com",
            },
        ],
    )
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    served = {
        (r["repo"], r["title"]): r["number"]
        for r in conn.execute("SELECT repo, title, number FROM github_items")
    }
    # Sanity: the collision was actually forced -- both rows share the same number, in DIFFERENT
    # repos, otherwise the assertions below would pass even with the scope missing entirely.
    assert served[("alpha", "gh-a in alpha")] == served[("bravo", "gh-b in bravo")] == 7
    assert store.github_by_number(conn, "alpha", 7)["title"] == "gh-a in alpha"
    assert store.github_by_number(conn, "bravo", 7)["title"] == "gh-b in bravo"
    conn.close()


def test_jira_served_numbers_probe_on_a_collision_and_stay_stable_across_a_reimport(
    tmp_path, monkeypatch
):
    """jira's served suffix, like github's served number, is PROBED against a collision, not
    stored as the bare hash: `synth.jira_key_number`'s space is only 1..9,000 PER PROJECT (see
    store.ID_SEED's `scope`), so a real project collides far short of the birthday bound. Forced here by collapsing the seed to a constant, the same shape as the github test
    above (no `kind='file'` exclusion to also cover -- jira has no file-shaped row).

    Also covers stability across a re-import: like github's assignment (and unlike confluence's/
    hubspot's inline probe), jira's is a DEFERRED pass (`resolve_jira_numbers`) run once every
    record has loaded, and it is THAT method's own `_jira_numbers` memo -- populated by
    `seed_tracker_ids` before this run's insert can reset the column to NULL -- that a replay
    actually depends on to reproduce the same suffixes, not the corpus alone.

    Patches `store.ID_SEED` directly, NOT `synth.jira_key_number`: `store.served_id_seed
    ("jira")` -- what `_assign_jira_number` actually calls -- returns the tuple element
    `ID_SEED` captured when `backlot.store` was first imported, a bound reference to the
    function object, not a live attribute lookup (see the github/hubspot/confluence tests above
    for the same defect with `monkeypatch.setattr`).
    """
    from backlot.importer import byo
    from tests._helpers import build_corpus

    # `synth.jira_key_number` directly, NOT `monkeypatch.setitem(store.ID_SEED, "jira", ...)`:
    # jira is not in that registry -- its served value is the composed KEY -- so a setitem patch
    # is silently INERT, since `_assign_jira_number` reads the synth attribute at call time. The
    # assertion below pins a specific value so a dead patch cannot go unnoticed.
    monkeypatch.setattr(synth, "jira_key_number", lambda doc_id: 7)
    docs = [
        {
            "source_type": "jira",
            "doc_id": f"j{i}",
            "project": "payments",
            "title": f"Issue {i}",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for i in range(5)
    ]
    s = build_corpus(tmp_path, docs)
    monkeypatch.undo()
    conn = store.connect_ro(s.db_path)
    issues = {r["title"]: r["key"] for r in conn.execute("SELECT title, key FROM jira_issues")}
    # The collapsed seed actually landed -- j0, the first row processed (before anything is
    # taken), is served exactly the forced value, not some real hash -- AND resolved to 5 DISTINCT
    # suffixes, otherwise the collision below never actually happened and the rest of this test
    # passed for the wrong reason.
    assert issues["Issue 0"].endswith("-7")
    assert len(issues) == 5 and len(set(issues.values())) == 5
    for title, key in issues.items():
        assert store.jira_by_key(conn, key)["title"] == title
    conn.close()

    # A re-import is REFUSED. A probed id is a function of the whole corpus, and with the
    # dataset's own identifier gone there is nothing left to recognise a re-stated row by, so it
    # would be ADDED a second time at a second id rather than keeping the one a client may already
    # hold a url for. The import fails instead of duplicating in silence.
    with pytest.raises(SystemExit):
        byo.load(s.data_dir / "_corpus.jsonl", s, reset=False)
    conn = store.connect_ro(s.db_path)
    replay = {r["title"]: r["key"] for r in conn.execute("SELECT title, key FROM jira_issues")}
    assert replay == issues
    conn.close()


def test_jira_serves_one_key_column(tmp_path, monkeypatch):
    """`key` holds the whole key the API serves, whether the corpus wrote it or the import composed
    it. There is no separate suffix column.

    Storing only the numeric suffix meant the key had to be taken apart to look one up and put back
    together to serve it, and that round trip is what let `_jira_container_for_key`'s three-way
    tolerance — correct for the JQL project TOKEN — leak into the ISSUE-KEY namespace, as
    `payments-7` resolving. Storing the key whole makes the lookup `WHERE key = ?` and removes the
    round trip that caused it.

    The UNIQUE is global, matching real Jira where a key is unique site-wide. That also closes the
    residual where two projects synthesizing the same prefix could serve the same key while a
    per-project uniqueness rule was perfectly satisfied.
    """
    from tests._helpers import build_corpus

    cols = {
        r[1]
        for r in store.connect_rw(tmp_path / "s.sqlite").execute("PRAGMA table_info(jira_issues)")
    }
    assert "key" in cols and "served_number" not in cols
    assert "jira" not in store.ID_SEED, (
        "jira's served value is composed from its project's prefix, so it cannot be a 1-arity "
        "seed over doc_id — it gets its own reader instead (as fireflies_users/linear_teams do)"
    )

    s = build_corpus(
        tmp_path / "c",
        [
            {
                "source_type": "jira",
                "doc_id": "j-provided",
                "project": "payments",
                "key": "PAY-7",
                "title": "provided",
                "content": "x",
                "author_email": "a@acme.com",
            },
            {
                "source_type": "jira",
                "doc_id": "j-derived",
                "project": "payments",
                "title": "derived",
                "content": "x",
                "author_email": "a@acme.com",
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    got = {r["title"]: r["key"] for r in conn.execute("SELECT title, key FROM jira_issues")}
    assert got["provided"] == "PAY-7", "the corpus's key is served verbatim"
    # the keyless sibling composes from the SAME prefix its provided sibling established
    assert got["derived"].startswith("PAY-") and got["derived"] != "PAY-7"
    for title, key in got.items():
        assert store.jira_by_key(conn, key)["title"] == title
    conn.close()


def test_jira_keys_are_unique_across_projects(tmp_path, monkeypatch):
    """A key is unique across a whole Jira site, so nothing scopes this lookup to a project — and
    that is the point: `WHERE key = ?` cannot resolve two issues to each other the way a
    project-scoped suffix lookup could.

    Storing the whole key makes the question different rather than smaller. A suffix is still
    unique only within a project, but a KEY is unique site-wide -- which is what real Jira
    guarantees -- so two projects that would serve the identical key is an IMPORT ERROR now, not a
    state the reader has to be careful around. That also closes the residual the per-project index
    could not: a keyless project's synthesized prefix colliding with another project's, leaving two
    documents serving one key while a (project, suffix) index was perfectly satisfied.

    Forced with a collapsed suffix seed AND a collapsed project prefix, so both projects compose
    the very same key.
    """
    from backlot import synth
    from tests._helpers import build_corpus

    monkeypatch.setattr(synth, "jira_key_number", lambda doc_id: 7)
    monkeypatch.setattr(synth, "jira_project_key", lambda container: "SAME")
    docs = [
        {
            "source_type": "jira",
            "doc_id": "pay0",
            "project": "payments",
            "title": "Payments issue",
            "content": "x",
            "author_email": "a@acme.com",
        },
        {
            "source_type": "jira",
            "doc_id": "dev0",
            "project": "devtools",
            "title": "Devtools issue",
            "content": "x",
            "author_email": "a@acme.com",
        },
    ]
    with pytest.raises(sqlite3.IntegrityError):
        build_corpus(tmp_path, docs)


def test_connect_ro_tuning(sample_settings):
    # tuned connection applies the pragmas; a plain one keeps sqlite defaults (tests unaffected)
    c = store.connect_ro(sample_settings.db_path, mmap_mb=64, cache_mb=16, temp_memory=True)
    try:
        assert c.execute("PRAGMA cache_size").fetchone()[0] == -16 * 1024
        assert c.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        assert c.execute("PRAGMA mmap_size").fetchone()[0] > 0
    finally:
        c.close()
    d = store.connect_ro(sample_settings.db_path)
    try:
        assert d.execute("PRAGMA mmap_size").fetchone()[0] == 0
    finally:
        d.close()


def _outside_a_transaction(statements: list[str]) -> list[str]:
    """The statements of a trace that ran outside any transaction or savepoint, other than reads
    and pragmas: each of those was a transaction, and a durable write, of its own."""
    loose = []
    depth = 0
    for text in statements:
        words = re.sub(r"(--[^\n]*\n?)+", "", text).strip().rstrip(";").split()
        if not words:
            continue
        head = words[0].upper()
        if head in ("BEGIN", "SAVEPOINT"):
            depth += 1
        elif head in ("COMMIT", "END") or (head == "ROLLBACK" and len(words) == 1):
            depth = 0
        elif head == "RELEASE":
            depth -= 1
        elif head == "ROLLBACK":
            pass  # ROLLBACK TO a savepoint keeps the transaction open
        elif depth == 0 and head not in ("SELECT", "PRAGMA"):
            loose.append(" ".join(words))
    return loose


def test_build_fts_builds_each_source_in_one_transaction(tmp_path):
    """Each source's DROP, CREATE and INSERT run inside one transaction, and the FTS5 probe
    `build_fts` starts with leaves no table behind."""
    conn = store.connect_rw(tmp_path / "fresh.sqlite")
    try:
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        assert store.build_fts(conn)
        assert not conn.in_transaction
        assert _outside_a_transaction(statements) == []
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name = '_fts_probe'"
        ).fetchall()
    finally:
        conn.close()


class _WithoutFts5:
    """A connection whose `CREATE VIRTUAL TABLE` raises `no such module: fts5`, the answer of a
    SQLite built without FTS5; the SQLite this suite runs on has FTS5 and never gives it."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, *args):
        if sql.startswith("CREATE VIRTUAL TABLE"):
            raise sqlite3.OperationalError("no such module: fts5")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def _interrupting_the_probe(conn):
    """The progress handler interrupts whichever statement the trace callback last saw start, when
    that is the probe's CREATE. SQLite answers an interrupted statement by rolling the whole
    transaction back, the probe's savepoint with it."""
    creating = [False]
    conn.set_trace_callback(lambda sql: creating.append(sql.startswith("CREATE VIRTUAL")))
    conn.set_progress_handler(lambda: creating[-1], 1)
    return conn


def _unable_to_grow(conn):
    """A file held at its page count: a write that needs a new page answers SQLITE_FULL."""
    conn.execute(f"PRAGMA max_page_count={conn.execute('PRAGMA page_count').fetchone()[0]}")
    return conn


# (name, also the database file's stem; what turns a fresh connection into the one `build_fts`
# gets; what `build_fts` answers: the SQLite result code of the error it raises, or the value it
# returns)
_FTS5_PROBE_ROWS = [
    ("interrupted", _interrupting_the_probe, ("raised", "SQLITE_INTERRUPT")),
    ("full", _unable_to_grow, ("raised", "SQLITE_FULL")),
    ("no-fts5", _WithoutFts5, ("returned", False)),
]


def test_build_fts_tells_a_missing_fts5_module_from_a_failed_write(tmp_path):
    """`_fts5_ok`'s rule, one connection per row: `build_fts` returns False on the one error that
    means a SQLite without FTS5, raises the error its probe meets otherwise, and leaves no
    transaction open either way."""
    answered, expected = {}, {}
    for name, prepare, want in _FTS5_PROBE_ROWS:
        conn = store.connect_rw(tmp_path / f"{name}.sqlite")
        try:
            try:
                got = ("returned", store.build_fts(prepare(conn)))
            except sqlite3.OperationalError as e:
                got = ("raised", e.sqlite_errorname)
            answered[name], expected[name] = (got, conn.in_transaction), (want, False)
        finally:
            conn.close()
    assert answered == expected


# --- incremental FTS indexing --------------------------------------------------


def _mini_db(tmp_path):
    conn = store.connect_rw(tmp_path / "m.sqlite")
    # `id` is the primary key; no test here reads it back, so a literal serves rather than
    # synth.notion_id, since this DB bypasses the importer on purpose.
    conn.execute(
        "INSERT INTO notion_pages(id,teamspace,author_email,title,content,created_ts) "
        "VALUES('n1','eng','a@x.com','Alpha runbook','deploy alpha service',1)"
    )
    conn.commit()
    store.build_fts(conn)
    return conn


def test_fts_add_docs_indexes_new_without_dropping_old(tmp_path):
    conn = _mini_db(tmp_path)
    # a new page inserted AFTER the initial build is not searchable until indexed
    conn.execute(
        "INSERT INTO notion_pages(id,teamspace,author_email,title,content,created_ts) "
        "VALUES('n2','eng','a@x.com','Beta guide','rotate beta credentials',2)"
    )
    conn.commit()
    assert store.search_documents(conn, "beta", "notion") == []  # not yet indexed
    n = store.fts_add_docs(conn, "notion", ["n2"])
    assert n == 1
    got = {r["id"] for r in store.search_documents(conn, "beta", "notion")}
    assert "n2" in got
    # the original doc is still searchable (index not clobbered)
    assert {r["id"] for r in store.search_documents(conn, "alpha", "notion")} == {"n1"}


def test_fts_add_docs_is_idempotent(tmp_path):
    conn = _mini_db(tmp_path)
    store.fts_add_docs(conn, "notion", ["n1"])  # re-index existing doc
    assert len(store.search_documents(conn, "alpha", "notion")) == 1  # no duplicate row


@pytest.mark.parametrize("source_type", ["notion", "slack"])
def test_fts_add_docs_reindexes_multiple_chunks(tmp_path, source_type):
    conn = store.connect_rw(tmp_path / "chunks.sqlite")
    try:
        assert store.build_fts(conn)
        # Cross the chunk boundary for both a single-column and a composite document key.
        count = 900 // len(store.id_columns(source_type)) + 1
        if source_type == "notion":
            keys = [f"page-{i}" for i in range(count)]
            conn.executemany(
                "INSERT INTO notion_pages(id,teamspace,author_email,title,content,created_ts) "
                "VALUES(?,'eng','a@x.com','Chunk guide','chunkmarker',1)",
                [(key,) for key in keys],
            )
        else:
            keys = [("eng", str(i)) for i in range(count)]
            conn.executemany(
                "INSERT INTO slack_messages(channel,ts,author_email,content,created_ts) "
                "VALUES(?,?,'a@x.com','chunkmarker',1)",
                keys,
            )
        conn.commit()
        assert store.search_documents(conn, "chunkmarker", source_type) == []
        assert store.fts_add_docs(conn, source_type, keys) == count
        columns = store.id_columns(source_type)
        found = store.search_documents(conn, "chunkmarker", source_type, limit=count + 1)
        assert {tuple(row[col] for col in columns) for row in found} == {
            key if isinstance(key, tuple) else (key,) for key in keys
        }
        # Re-index updated content through both chunks: stale terms disappear without duplicates.
        conn.execute(f"UPDATE {store.table(source_type)} SET content='replacementmarker'")
        conn.commit()
        assert store.fts_add_docs(conn, source_type, keys) == count
        assert store.search_documents(conn, "chunkmarker", source_type) == []
        assert (
            len(store.search_documents(conn, "replacementmarker", source_type, limit=count + 1))
            == count
        )
    finally:
        conn.close()


def test_fts_add_docs_noop_without_index(tmp_path):
    conn = store.connect_rw(tmp_path / "n.sqlite")  # no build_fts called
    assert store.fts_add_docs(conn, "notion", ["x"]) == 0


def test_head_between_snapshots_sharing_an_instant_is_broken_by_ref(tmp_path):
    """When two snapshots share a `created_ts`, the one served is decided by `ref` — the field the
    author writes — and not by `number`.

    `number` is an internal handle probed from a hash of the dataset id, so tie-breaking on it made
    the served content a property of a doc_id: renaming a document flipped which snapshot the repo
    answered with. The schema tells an author to state a `ref` when two snapshots share an instant,
    so `ref` has to be the thing that settles it, or that advice buys identity and leaves serving
    undefined.

    The numbers here are ordered AGAINST the refs, so a tie-break on `number` picks 'pr-1'.
    """
    conn = store.connect_rw(tmp_path / "g.sqlite")
    for number, ref, content in ((9, "pr-1", "one"), (2, "pr-2", "two")):
        conn.execute(
            "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts,"
            "ref) VALUES(?,'svc','a@x','r.py',?,'file','src/r.py',5,?)",
            (number, content, ref),
        )
    conn.commit()
    assert store.get_repo_file(conn, "svc", "src/r.py")["content"] == "two"
    # both remain addressable, and the path is still one entry
    assert store.get_repo_file(conn, "svc", "src/r.py", ref="pr-1")["content"] == "one"
    assert store.list_repo_file_paths(conn, "svc") == ["src/r.py"]
    conn.close()


def test_repo_files_listing_and_kind_isolation(tmp_path):
    conn = store.connect_rw(tmp_path / "g.sqlite")
    # two files + one issue in the same repo
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts) "
        "VALUES(1,'svc','a@x','a.py','print(1)','file','src/a.py',1)"
    )
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts) "
        "VALUES(2,'svc','a@x','b.py','print(2)','file','src/b.py',1)"
    )
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,created_ts) "
        "VALUES(3,'svc','a@x','a bug','...', 'issue',1)"
    )
    # a SECOND snapshot of src/b.py, taken later: a file's history, not a second file
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts) "
        "VALUES(4,'svc','a@x','b.py','print(22)','file','src/b.py',9)"
    )
    conn.commit()
    files = store.list_repo_files(conn, "svc")
    # one row per path: a tree that names src/b.py twice is not a tree
    assert [f["path"] for f in files] == ["src/a.py", "src/b.py"]  # only files, sorted, no issue
    assert store.count_repo_files(conn, "svc") == 2
    # the listing carries HEAD's content, not whichever snapshot the scan reached first
    assert [f["content"] for f in files] == ["print(1)", "print(22)"]
    got = store.get_repo_file(conn, "svc", "src/b.py")
    assert got["content"] == "print(22)"  # newest by created_ts
    assert store.get_repo_file(conn, "svc", "nope.py") is None


def test_search_repo_files_matches_head_only_and_relative_to_the_caller(tmp_path):
    """The read behind `/search/code`: files only, and the HEAD of each (repo, path) as THAT caller
    sees it.

    The caller-relative part is the one a corpus-wide resolution would silently get wrong. A path
    whose newest snapshot is restricted still has an older readable one, and that older row is the
    file those callers are served everywhere else (see the listing test above) — so a string in it
    has to be findable, while the restricted snapshot's own text stays invisible to them.
    """
    conn = store.connect_rw(tmp_path / "g.sqlite")
    files = [
        (1, "svc", "src/a.py", "alpha old", 1, "everyone"),
        (2, "svc", "src/a.py", "alpha new", 9, "people"),  # newer, and restricted
        (3, "svc", "src/b.py", "beta only", 1, "everyone"),
        (4, "zed", "src/a.py", "alpha elsewhere", 1, "everyone"),
    ]
    for number, repo, path, content, ts, principal in files:
        conn.execute(
            "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts)"
            " VALUES(?,?,'a@x',?,?,'file',?,?)",
            (number, repo, path.rsplit("/", 1)[-1], content, path, ts),
        )
        conn.execute(
            "INSERT INTO github_acl(repo, number, principal_id, principal_type) "
            "VALUES(?,?,?,'group')",
            (repo, number, principal),
        )
    # an ISSUE whose body holds the same word: code search must never reach it
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,created_ts) "
        "VALUES(9,'svc','a@x','alpha bug','alpha issue','issue',1)"
    )
    conn.commit()

    def found(query=None, ids=None, **kw):
        return [(r["repo"], r["content"]) for r in store.search_repo_files(conn, query, ids, **kw)]

    # No index yet: this is the LIKE fallback, where a wildcard in the QUERY has to stay literal
    # for the same reason one in a path fragment does -- unescaped, `%` answers with everything.
    assert found("alpha") == [("svc", "alpha new"), ("zed", "alpha elsewhere")]
    assert found("%") == []

    store.build_fts(conn)

    # corpus-wide: svc/src/a.py answers with its NEWEST snapshot, and the issue never appears
    assert sorted(found("alpha")) == [("svc", "alpha new"), ("zed", "alpha elsewhere")]
    # 'everyone' cannot see snapshot 2, so snapshot 1 is that caller's HEAD and its text is findable
    assert sorted(found("alpha", {"everyone"})) == [
        ("svc", "alpha old"),
        ("zed", "alpha elsewhere"),
    ]
    # ...and the restricted snapshot's own text is not
    assert found("new", {"everyone"}) == []
    assert found("new", {"everyone", "people"}) == [("svc", "alpha new")]

    # the narrowings the endpoint pushes down
    assert found("alpha", {"everyone"}, repo="svc") == [("svc", "alpha old")]
    assert found(None, {"everyone"}, path_like=["src/b"]) == [("svc", "beta only")]
    # no query at all is the whole visible HEAD set, ordered by (repo, path)
    assert found(None, {"everyone"}) == [
        ("svc", "alpha old"),
        ("svc", "beta only"),
        ("zed", "alpha elsewhere"),
    ]


def test_list_repo_file_paths_agrees_with_the_full_listing(tmp_path):
    """The paths-only listing must select exactly what list_repo_files does — same repo, same
    kind='file' filter, same order, same ACL scoping. It exists because a caller that only needs to
    CHOOSE among a repo's files (github's pull changeset) would otherwise pull every file's content
    to do it, which on a 3000-file repo is a ~1.4 MB read per pull."""
    conn = store.connect_rw(tmp_path / "g.sqlite")
    rows = [
        (1, "src/b.py", "everyone"),
        (2, "src/a.py", "everyone"),
        (3, "s.py", "people"),
    ]
    for number, path, principal in rows:
        conn.execute(
            "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts)"
            " VALUES(?,'svc','a@x',?,'body','file',?,1)",
            (number, path.rsplit("/", 1)[-1], path),
        )
        # a github grant names its document by (repo, number) — see store.ID_COLUMNS
        conn.execute(
            "INSERT INTO github_acl(repo, number, principal_id, principal_type) "
            "VALUES('svc',?,?,'group')",
            (number, principal),
        )
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,created_ts) "
        "VALUES(4,'svc','a@x','a bug','...','issue',1)"
    )
    conn.commit()
    assert store.list_repo_file_paths(conn, "svc") == [
        f["path"] for f in store.list_repo_files(conn, "svc")
    ]
    for ids in (None, {"everyone"}, {"everyone", "people"}, set()):
        assert store.list_repo_file_paths(conn, "svc", ids) == [
            f["path"] for f in store.list_repo_files(conn, "svc", ids)
        ]
    assert store.list_repo_file_paths(conn, "svc", {"everyone"}) == ["src/a.py", "src/b.py"]

    # A NEWER snapshot of src/a.py that only 'people' may read. HEAD is resolved among the rows the
    # CALLER can see, so an 'everyone' caller is still served the older snapshot as the file. The
    # alternative -- resolving HEAD corpus-wide, then ACL-filtering -- answers 404 for a path they
    # hold a readable snapshot of, which tells them a newer one exists.
    conn.execute(
        "INSERT INTO github_items(number,repo,author_email,title,content,kind,path,created_ts)"
        " VALUES(5,'svc','a@x','a.py','secret','file','src/a.py',9)"
    )
    conn.execute(
        "INSERT INTO github_acl(repo, number, principal_id, principal_type) "
        "VALUES('svc',5,'people','group')"
    )
    conn.commit()
    assert store.get_repo_file(conn, "svc", "src/a.py", {"everyone"})["content"] == "body"
    assert store.get_repo_file(conn, "svc", "src/a.py", {"people"})["content"] == "secret"
    # and it is still ONE entry in either caller's listing
    assert store.list_repo_file_paths(conn, "svc", {"everyone"}) == ["src/a.py", "src/b.py"]
    assert store.count_repo_files(conn, "svc", {"everyone", "people"}) == 3


def test_hubspot_listing_is_an_index_range_seek(tmp_path):
    """Every read of hubspot_objects is "one object type, ordered by doc_id" — keyset paging and the
    search scan both. With only object_type indexed, ORDER BY falls to a temp b-tree that re-sorts
    every matching row on each page, so paging a large type costs O(rows) per page instead of
    O(log rows + page). Measured on 69k notes that was ~1s per search page; the composite index made
    it ~1ms. Same guard as test_list_s3_objects_prefix_uses_index_range_not_like."""
    conn = _hubspot_mini_db(tmp_path)
    plan = " ".join(
        r[-1]
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM hubspot_objects WHERE object_type = ? AND id > ? "
            "ORDER BY id LIMIT 10",
            ("contacts", "c0"),
        )
    )
    assert "idx_hubspot_type_doc" in plan
    assert "TEMP B-TREE" not in plan.upper(), f"ORDER BY is being sorted, not seeked: {plan}"


# --- Linear -----------------------------------------------------------------------
# Linear's store surface is its own set of functions (a Relay connection needs a total as well
# as a page, and comments are ACL-scoped through their parent issue), so it gets its own block.


def test_linear_list_and_count_agree(db, keys):
    rows = store.list_linear_issues(db, limit=100)
    assert store.count_linear_issues(db) == len(rows) == 5
    assert {r["id"] for r in rows} == {
        keys["lin-rl"][0],
        keys["lin-batch"][0],
        keys["lin-des"][0],
        keys["lin-secret"][0],
        keys["lin-blackops"][0],
    }


def test_linear_list_scopes_to_a_team(db, keys):
    rows = store.list_linear_issues(db, "design", limit=100)
    assert [r["id"] for r in rows] == [keys["lin-des"][0]]
    assert store.count_linear_issues(db, "design") == 1


def test_linear_default_order_is_createdAt_descending(db):
    """Linear serves the default `createdAt` ordering newest-first."""
    default = [r["id"] for r in store.list_linear_issues(db, "engineering", limit=100)]
    explicit = [
        r["id"]
        for r in store.list_linear_issues(db, "engineering", limit=100, order_by="createdAt")
    ]
    assert default == explicit
    stamps = [r["created_ts"] for r in store.list_linear_issues(db, "engineering", limit=100)]
    assert stamps == sorted(stamps, reverse=True)


def test_linear_default_order_is_stable_across_pages(db):
    """An offset page over a non-total order can repeat or skip a row; walking one row at a time
    must therefore visit each issue exactly once."""
    seen = []
    for offset in range(store.count_linear_issues(db)):
        page = store.list_linear_issues(db, limit=1, offset=offset)
        seen.append(page[0]["id"])
    assert len(seen) == len(set(seen)) == 5


def test_linear_identifier_lookup(db, keys):
    assert store.linear_issue_by_identifier(db, "ENG-101")["id"] == keys["lin-rl"][0]
    assert store.linear_issue_by_identifier(db, "NOPE-1") is None


def test_linear_served_ids_are_stored_and_resolve(tmp_path, monkeypatch):
    """`served_id` is the UUID half of `issue(id:)`, distinct from `identifier` -- the OTHER
    half, which stays a plain lookup index because it is not unique (see the schema comment on
    idx_linear_doc_ident / idx_linear_identifier). Like gmail's, no probe: synth.linear_id draws
    from `_uuid_from`'s full digest space, so the seed is stored as-is, and a forced collision
    must fail the import loudly rather than resolve through the shared upsert.

    `monkeypatch.setitem` on `store.ID_SEED`, not `monkeypatch.setattr(synth, ...)` -- the
    registry captures the seed function object at `backlot.store` import time, so patching the
    module attribute afterward cannot reach it (see the confluence/gmail tests above)."""
    from tests._helpers import build_corpus

    docs = [
        {
            "source_type": "linear",
            "team": "engineering",
            "doc_id": f"i{i}",
            "title": f"Issue {i}",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for i in range(3)
    ]
    s = build_corpus(tmp_path / "ok", docs)
    conn = store.connect_ro(s.db_path)
    rows = conn.execute("SELECT id, title FROM linear_issues").fetchall()
    assert len(rows) == 3
    assert {r["id"] for r in rows} == {synth.linear_id(f"i{i}") for i in range(3)}
    for r in rows:
        assert store.linear_by_id(conn, r["id"])["title"] == r["title"]
    # A non-empty, non-matching visible_ids must still exclude the row -- proving _acl_clause
    # takes its EXISTS branch here rather than the empty-set "AND 0" short-circuit (which every
    # one of these public rows would otherwise pass regardless of who's asking).
    served = rows[0]["id"]
    assert store.linear_by_id(conn, served, visible_ids={"nobody"}) is None
    assert store.linear_by_id(conn, served, visible_ids=None) is not None  # admin bypass
    conn.close()

    monkeypatch.setitem(store.ID_SEED, "linear", (lambda doc_id: "dup-uuid", None))
    with pytest.raises(SystemExit, match="already resolves to"):
        build_corpus(tmp_path / "collide", docs)


def test_linear_prefilter_is_pushed_into_sql(db, keys):
    flt = ("state = ?", ["Done"])
    assert store.count_linear_issues(db, prefilter=flt) == 1
    assert store.list_linear_issues(db, prefilter=flt)[0]["id"] == keys["lin-batch"][0]


def test_linear_comments_scoped_to_one_issue(db, keys):
    rows = store.list_linear_comments(db, issue_id=keys["lin-rl"][0])
    assert [r["body"] for r in rows] == ["Reproduced with a burst test.", "Fix is in review."]
    assert store.count_linear_comments(db, issue_id=keys["lin-rl"][0]) == 2


def test_linear_comments_across_the_corpus(db):
    assert store.count_linear_comments(db) == 3


def test_linear_team_issue_counts(db):
    assert store.linear_team_issue_counts(db) == {"engineering": 3, "design": 1, "blackops": 1}


@pytest.mark.parametrize(
    "order",
    [("night-shift", "north-star"), ("north-star", "night-shift")],
    ids=["insertion-agrees-with-name-order", "insertion-disagrees-with-name-order"],
)
def test_linear_team_served_ids_are_stored_and_resolve(tmp_path, monkeypatch, order):
    """`served_id` (the team UUID) and `served_key` (its short key, e.g. "ENG") are the OTHER two
    spellings `team(id:)` accepts, alongside the container's own raw name -- already a plain
    primary-key lookup (`get_container`). Both are written at import.

    `synth.linear_team_key` is NOT injective: "night-shift" and "north-star" both reduce to "NS".
    `served_key` therefore carries no UNIQUE index, and the tie must break by team NAME order --
    the same order `store.list_containers` returns -- so the key resolves to one fixed team.

    Parametrized over BOTH insertion orders on purpose: with a fixed insertion order the two
    happen to coincide (rowid order already matches name order), so a query with no `ORDER BY`
    at all would still pass by accident. Reversing insertion order breaks that coincidence and
    would have caught it."""
    from tests._helpers import build_corpus

    assert synth.linear_team_key("night-shift") == synth.linear_team_key("north-star") == "NS"
    docs = [
        {
            "source_type": "linear",
            "team": t,
            "doc_id": f"{t}-1",
            "title": "x",
            "content": "x",
            "author_email": "a@acme.com",
        }
        for t in order
    ]
    s = build_corpus(tmp_path / "-".join(order), docs)
    conn = store.connect_ro(s.db_path)
    rows = {
        r["team"]: r for r in conn.execute("SELECT team, served_id, served_key FROM linear_teams")
    }
    assert rows["night-shift"]["served_id"] == synth.linear_team_id("night-shift")
    assert rows["north-star"]["served_id"] == synth.linear_team_id("north-star")
    assert rows["night-shift"]["served_key"] == rows["north-star"]["served_key"] == "NS"

    assert store.linear_team_by_served_id(conn, rows["night-shift"]["served_id"]) == "night-shift"
    assert store.linear_team_by_served_id(conn, rows["north-star"]["served_id"]) == "north-star"
    # The collision: both reduce to "NS", and the FIRST by name ("night-shift" < "north-star")
    # must keep winning, REGARDLESS of which one was inserted first.
    assert store.linear_team_by_served_key(conn, "NS") == "night-shift"
    assert store.linear_team_by_served_key(conn, "nope") is None
    conn.close()

    # No probe: `synth.linear_team_id` draws from `_uuid_from`'s full digest space, so the
    # raw seed is stored as-is -- a forced collision must fail the import loudly through
    # `idx_linear_teams_served`, not silently let one team's row overwrite the other's.
    monkeypatch.setattr(synth, "linear_team_id", lambda name: "dup-team-uuid")
    with pytest.raises(sqlite3.IntegrityError):
        build_corpus(tmp_path / ("collide-" + "-".join(order)), docs)


def test_linear_distinct_values_feed_the_entity_table(db):
    d = store.linear_distinct_values(db)
    assert ("engineering", "In Progress") in d["states"]
    assert "runtime-stability" in d["projects"]
    assert ("engineering", "2025-W08") in d["cycles"]
    assert {"bug", "gateway", "latency", "tokens"} <= set(d["labels"])
    assert ("bob@acme.com", "Bob Stone") in d["users"]


def test_linear_entity_by_id_resolves_every_kind_from_the_stored_table(db):
    """None of these six DISTINCT values has a document row to be stored on -- a Linear project or
    label exists only as a column value on some issue. `linear_entities` gives them one, written at
    import.

    Every kind is asserted, and each in the SHAPE its resolver serves: a bare name for the three
    corpus-wide entities, `(team, name)` for the two Linear scopes to a team, `(email, display)` for
    a person. Getting a shape wrong is not a type error anywhere -- the resolver would just unpack a
    tuple into the wrong fields -- so the shape is the assertion.
    """
    cases = {
        "project": ("runtime-stability", synth.linear_project_id("runtime-stability")),
        "label": ("gateway", synth.linear_label_id("gateway")),
        "state": (
            ("engineering", "In Progress"),
            synth.linear_state_id("In Progress", "engineering"),
        ),
        "cycle": (("engineering", "2025-W08"), synth.linear_cycle_id("2025-W08", "engineering")),
        "user": (("bob@acme.com", "Bob Stone"), synth.linear_user_id("bob@acme.com")),
    }
    assert set(cases) <= set(store.LINEAR_ENTITY_VALUE)
    for kind, (want, served) in cases.items():
        assert store.linear_entity_by_id(db, kind, served) == want, kind
    # An id no row holds is absent, not an error -- the by-id root turns that into "not found".
    assert store.linear_entity_by_id(db, "project", "00000000-0000-0000-0000-000000000000") is None
    # An unknown KIND is a programming error and raises, the way store.table() does for a source.
    with pytest.raises(ValueError, match="nope"):
        store.linear_entity_by_id(db, "nope", "x")


def test_linear_entities_are_rebuilt_whole_so_an_append_is_resolvable(tmp_path):
    """The table's contents are a DISTINCT over the live issues, so after an `--append` the right
    answer is a function of every issue now present -- not of the ones that run happened to add.
    Rebuilding whole is what makes a project introduced by an appended issue resolvable, and what
    keeps one that no issue carries any more from lingering.

    Safe to rebuild because these ids are pure hashes of a NAME and never probed: a row deleted and
    re-inserted comes back with the same id, so no id a client holds can move.
    """
    from backlot.config import Settings
    from backlot.importer.byo import load

    def issue(doc_id, project):
        return complete(
            source_type="linear",
            team="engineering",
            doc_id=doc_id,
            title=doc_id,
            content="c",
            author_email="a@acme.com",
            project=project,
        )

    settings = Settings(data_dir=tmp_path)
    first = tmp_path / "a.jsonl"
    first.write_text(json.dumps(issue("l1", "alpha")) + "\n", encoding="utf-8")
    load(first, settings, reset=True)
    second = tmp_path / "b.jsonl"
    second.write_text(json.dumps(issue("l2", "beta")) + "\n", encoding="utf-8")
    load(second, settings, reset=False)

    conn = store.connect_ro(settings.db_path)
    try:
        # Both the original project and the appended one resolve.
        assert (
            store.linear_entity_by_id(conn, "project", synth.linear_project_id("alpha")) == "alpha"
        )
        assert store.linear_entity_by_id(conn, "project", synth.linear_project_id("beta")) == "beta"
        assert (
            conn.execute("SELECT COUNT(*) FROM linear_entities WHERE kind = 'project'").fetchone()[
                0
            ]
            == 2
        )
    finally:
        conn.close()

    # The other half, and the one only a REBUILD gives: an entity no issue carries any more has to
    # STOP resolving. Re-stating `l1` under a different project is how that arises -- linear's id is
    # a pure hash of the seed, so a re-import upserts the issue in place (unlike a probed source,
    # which refuses one) and nothing is left carrying `alpha`. Appending to the table instead of
    # rebuilding it would leave `alpha` answering for an entity that exists nowhere.
    third = tmp_path / "c.jsonl"
    third.write_text(json.dumps(issue("l1", "gamma")) + "\n", encoding="utf-8")
    load(third, settings, reset=False)
    conn = store.connect_ro(settings.db_path)
    try:
        assert (
            store.linear_entity_by_id(conn, "project", synth.linear_project_id("gamma")) == "gamma"
        )
        assert (
            store.linear_entity_by_id(conn, "project", synth.linear_project_id("alpha")) is None
        ), (
            "a project no issue carries any more still resolves -- the table was appended to, "
            "not rebuilt"
        )
    finally:
        conn.close()


def test_linear_comment_table_is_registered(db):
    assert store.comment_table("linear") == "linear_comments"


def test_linear_relation_by_id_scopes_the_from_end_too(tmp_path):
    """The docstring claims a relation is "scoped on BOTH ends". A relation whose `to` issue is
    granted to the caller but whose `from` issue is NOT must still be hidden — this pins the alias
    collision where `_acl_clause`'s inner alias shadowed the caller's outer "a"/"b" alias and
    turned the from-end predicate into a tautology (`a.id = a.id`), which admitted a
    relation off an unreadable issue to any caller holding ANY grant at all in `linear_acl`."""
    from backlot import synth

    conn = store.connect_rw(tmp_path / "rel.sqlite")
    for issue_id in ("i1", "i2"):
        conn.execute(
            # `id` is the primary key; a literal serves rather than synth.linear_id, since this DB
            # bypasses the importer on purpose.
            "INSERT INTO linear_issues(id, team, author_email, title, content, created_ts) "
            "VALUES (?,'eng','a@x.com','issue','body',1)",
            (issue_id,),
        )
    conn.execute(
        "INSERT INTO linear_relations(id, from_id, to_id, type, created_ts) "
        "VALUES ('r1','i1','i2','blocks',1)"
    )
    # Only i2 (the `to` end) is granted; i1 (the `from` end) carries no grant at all.
    conn.execute("INSERT INTO linear_acl VALUES ('i2','group','bob')")
    conn.commit()
    served = synth.linear_relation_id("r1")
    assert store.linear_relation_by_id(conn, served, {"bob"}) is None
    assert store.linear_relation_by_id(conn, served, None) is not None  # admin bypass still works
    # Granting i1 too makes it visible — proving the hiding above was the ACL, not a broken query.
    conn.execute("INSERT INTO linear_acl VALUES ('i1','group','bob')")
    conn.commit()
    assert store.linear_relation_by_id(conn, served, {"bob"}) is not None


# --- fireflies ------------------------------------------------------------------
# Sentences occupy the per-source child-rows slot, so the registry assertion above already
# covers the table wiring; these cover the reads the GraphQL resolvers are built on.


def test_fireflies_child_rows_use_the_shared_comment_slot(db, keys):
    # Not comments, but the same "child rows of a doc" mapping — and therefore the same column
    # contract, which is what makes doc_comments work against it unchanged.
    assert store.comment_table("fireflies") == "fireflies_sentences"
    rows = store.doc_comments(db, "fireflies", keys["ff-discovery"][0])
    assert [r["seq"] for r in rows] == [1, 2, 3, 4]
    assert rows[0]["body"].startswith("Thanks for joining")


def test_fireflies_scope_columns_are_the_api_vocabulary():
    assert store.fireflies_scope_columns("title") == ("title",)
    assert store.fireflies_scope_columns("sentences") == ("content",)
    assert store.fireflies_scope_columns("all") == ("title", "content")
    assert store.fireflies_scope_columns(None) == ("title", "content")  # default when absent
    assert store.fireflies_scope_columns("ALL") is None
    assert store.fireflies_scope_columns("TITLE") is None
    assert store.fireflies_scope_columns("") is None
    assert store.fireflies_scope_columns("body") is None  # not an API value


def test_fireflies_transcripts_are_newest_first(db, keys):
    rows = store.list_fireflies_transcripts(db, limit=50)
    tss = [r["created_ts"] for r in rows]
    assert tss == sorted(tss, reverse=True)
    assert {r["id"] for r in rows} == {
        keys["ff-discovery"][0],
        keys["ff-allhands"][0],
        keys["ff-secret"][0],
    }


def test_fireflies_limit_and_skip_walk_the_corpus_without_gaps(db):
    everything = [r["id"] for r in store.list_fireflies_transcripts(db, limit=50)]
    walked = []
    for skip in range(0, len(everything)):
        page = store.list_fireflies_transcripts(db, limit=1, offset=skip)
        walked += [r["id"] for r in page]
    assert walked == everything
    # past the end is an empty page, not an error
    assert store.list_fireflies_transcripts(db, limit=5, offset=999) == []


def test_fireflies_keyword_honours_every_scope(db, keys):
    # "selects" appears only in a SENTENCE of ff-allhands, never in any title.
    assert [
        r["id"] for r in store.list_fireflies_transcripts(db, keyword="selects", scope="sentences")
    ] == [keys["ff-allhands"][0]]
    assert store.list_fireflies_transcripts(db, keyword="selects", scope="title") == []
    assert [
        r["id"] for r in store.list_fireflies_transcripts(db, keyword="selects", scope="all")
    ] == [keys["ff-allhands"][0]]
    # "all-hands" appears only in a TITLE.
    assert [
        r["id"] for r in store.list_fireflies_transcripts(db, keyword="all-hands", scope="title")
    ] == [keys["ff-allhands"][0]]
    assert store.list_fireflies_transcripts(db, keyword="all-hands", scope="sentences") == []


def test_fireflies_keyword_wildcards_stay_literal(db):
    # A LIKE metacharacter in the needle must not turn into a match-everything pattern.
    assert store.list_fireflies_transcripts(db, keyword="%") == []
    assert store.list_fireflies_transcripts(db, keyword="_atency") == []
    assert [r["id"] for r in store.list_fireflies_transcripts(db, keyword="latency")]


def test_fireflies_filters_narrow_by_channel_host_and_date(db, keys):
    assert [r["id"] for r in store.list_fireflies_transcripts(db, channel="all-hands")] == [
        keys["ff-allhands"][0]
    ]
    assert [r["id"] for r in store.list_fireflies_transcripts(db, host_email="ava@acme.com")] == [
        keys["ff-discovery"][0]
    ]
    assert store.list_fireflies_transcripts(db, host_email="AVA@acme.com") == []
    ts = store.list_fireflies_transcripts(db, channel="sales-calls")[0]["created_ts"]
    assert [r["id"] for r in store.list_fireflies_transcripts(db, to_ts=ts)] == [
        keys["ff-discovery"][0]
    ]
    assert keys["ff-discovery"][0] not in [
        r["id"] for r in store.list_fireflies_transcripts(db, from_ts=ts + 1)
    ]


def test_fireflies_organizer_filter_falls_back_to_the_host(db, keys):
    # organizer_email is NULL when the organizer IS the host, so filtering by the host's address
    # must still match — otherwise organizing your own meeting would not find it.
    assert (
        db.execute(
            "SELECT organizer_email FROM fireflies_transcripts WHERE id = ?",
            (keys["ff-discovery"][0],),
        ).fetchone()[0]
        is None
    )
    assert [r["id"] for r in store.list_fireflies_transcripts(db, organizers=["ava@acme.com"])] == [
        keys["ff-discovery"][0]
    ]


def test_fireflies_participant_filter_is_exact_membership(db, keys):
    assert [
        r["id"] for r in store.list_fireflies_transcripts(db, participants=["ava@acme.com"])
    ] == [keys["ff-discovery"][0]]
    # a substring of a stored address must NOT match (json_each, not a LIKE on the JSON text)
    assert store.list_fireflies_transcripts(db, participants=["ava@acme.co"]) == []


def test_fireflies_transcript_by_id_is_unambiguous(db):
    row = store.list_fireflies_transcripts(db, limit=1)[0]
    assert store.fireflies_transcript_by_id(db, row["id"])["id"] == row["id"]
    assert store.fireflies_transcript_by_id(db, "deadbeefdeadbeefdeadbeef") is None
    # unique by CONSTRAINT now -- it is the table's primary key, not merely unique by
    # construction the way a value derived from a corpus identifier was.
    n, distinct = db.execute(
        "SELECT COUNT(*), COUNT(DISTINCT id) FROM fireflies_transcripts"
    ).fetchone()
    assert n == distinct


def test_fireflies_sentences_come_back_in_spoken_order(db, keys):
    rows = store.fireflies_sentences(db, keys["ff-discovery"][0])
    assert [r["seq"] for r in rows] == [1, 2, 3, 4]
    assert [r["start_time"] for r in rows] == sorted(r["start_time"] for r in rows)
    # every window is forward-going and contiguous with the next
    for a, b in zip(rows, rows[1:]):
        assert a["start_time"] < a["end_time"] <= b["start_time"]


def test_fireflies_speakers_are_keyed_on_the_number_not_the_name(tmp_path):
    """Fireflies numbers speakers WITHIN a meeting, so the roster is one entry per NUMBER. Keyed on
    the name instead, two runs diarization never labelled collapse into one entry and
    `Sentence.speaker_id` ends up naming a speaker the roster does not list.

    Its own corpus, and one that states the numbers itself: the BYO loader assigns one ordinal per
    NAME, so two unlabelled speakers exist only where the record distinguishes them."""
    from tests._helpers import tiny_corpus

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "fireflies",
                "doc_id": "ff-diarized",
                "channel": "sales-calls",
                "title": "Crosstalk",
                "host_email": "ava@acme.com",
                "visibility": "public",
                "sentences": [
                    {"speaker_name": None, "speaker_id": 0, "start_time": 0, "text": "(crosstalk)"},
                    {"speaker_name": None, "speaker_id": 1, "start_time": 5, "text": "(inaudible)"},
                    {"speaker_name": "Ava", "speaker_id": 2, "start_time": 10, "text": "Morning."},
                    {"speaker_name": "Ava Chen", "speaker_id": 2, "start_time": 15, "text": "So."},
                ],
            },
            {
                "source_type": "fireflies",
                "doc_id": "ff-plain",
                "channel": "sales-calls",
                "title": "Plain",
                "host_email": "ava@acme.com",
                "visibility": "public",
                "content": "[00:00] Ava: just the one speaker.",
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    by_title = {r["title"]: r["id"] for r in store.list_fireflies_transcripts(conn, limit=50)}
    rosters = store.fireflies_speakers(conn, by_title.values())
    # every number the sentences carry, in number order, the unlabelled ones included -- and the
    # number that carries two labels is served under the first the transcript uses
    assert [(r["speaker_id"], r["speaker_name"]) for r in rosters[by_title["Crosstalk"]]] == [
        (0, None),
        (1, None),
        (2, "Ava"),
    ]
    # batched over the page: one entry per id ASKED for, so a caller can index the result
    assert set(rosters) == set(by_title.values())
    assert [r["speaker_name"] for r in rosters[by_title["Plain"]]] == ["Ava"]
    assert store.fireflies_speakers(conn, []) == {}
    assert store.fireflies_speakers(conn, ["deadbeefdeadbeefdeadbeef"]) == {
        "deadbeefdeadbeefdeadbeef": []
    }
    conn.close()


def test_fireflies_counts_agree_with_the_pages(db):
    for kw, scope in [
        (None, None),
        ("latency", "all"),
        ("selects", "sentences"),
        ("all-hands", "title"),
    ]:
        total = store.count_fireflies_transcripts(db, keyword=kw, scope=scope)
        assert total == len(store.list_fireflies_transcripts(db, keyword=kw, scope=scope, limit=50))


# --- meta table (build-time facts) -----------------------------------------------


def test_meta_round_trips(tmp_path):
    conn = store.connect_rw(tmp_path / "meta.sqlite")
    store.write_meta(conn, "source_documents", 531248)
    assert store.read_meta(conn, "source_documents") == "531248"
    conn.close()


def test_meta_absent_key_is_none(tmp_path):
    conn = store.connect_rw(tmp_path / "meta.sqlite")
    assert store.read_meta(conn, "never_written") is None
    conn.close()


def test_meta_overwrites(tmp_path):
    conn = store.connect_rw(tmp_path / "meta.sqlite")
    store.write_meta(conn, "source_documents", 1)
    store.write_meta(conn, "source_documents", 2)
    assert store.read_meta(conn, "source_documents") == "2"
    conn.close()


def test_write_meta_commits_the_entire_transaction(tmp_path):
    """write_meta commits the entire pending transaction, not just its own row.

    This test verifies the contract documented in the docstring: when called from the importers
    (Task 4), a write_meta call flushes any unrelated pending inserts."""
    path = tmp_path / "committed.sqlite"
    conn = store.connect_rw(path)
    # Insert unrelated data without committing. `id` is the primary key; a literal serves rather
    # than synth.notion_id, since this DB bypasses the importer on purpose.
    conn.execute(
        "INSERT INTO notion_pages(id,teamspace,author_email,title,content,created_ts) "
        "VALUES('n1','eng','a@x.com','Test','content',1)"
    )
    # write_meta commits the entire pending transaction
    store.write_meta(conn, "test_key", "test_value")
    conn.close()
    # From a separate connection, verify both the unrelated row and the meta row are visible
    check_conn = store.connect_ro(path)
    assert (
        check_conn.execute("SELECT COUNT(*) FROM notion_pages WHERE id = 'n1'").fetchone()[0] == 1
    )
    assert store.read_meta(check_conn, "test_key") == "test_value"
    check_conn.close()


def test_missing_schema_names_what_an_older_db_lacks(tmp_path):
    """A DB is built by `backlot import` and served READ-ONLY, so `CREATE TABLE IF NOT EXISTS`
    never runs against one that predates a table and never adds a column to a table it finds —
    every read touching either would raise a bare OperationalError. The server asks this once at
    startup and names the gap instead, a column as `table.column`."""
    conn = store.connect_rw(tmp_path / "old.sqlite")
    assert store.missing_schema(conn) == []
    conn.execute("ALTER TABLE gdrive_files DROP COLUMN title_fold")
    conn.commit()
    assert store.missing_schema(conn) == ["gdrive_files.title_fold"]
    conn.execute("DROP TABLE gdrive_sheets")
    conn.commit()
    assert store.missing_schema(conn) == ["gdrive_files.title_fold", "gdrive_sheets"]


def test_schema_columns_reads_every_table_off_the_ddl():
    """The column list is read off `SCHEMA`'s text, so it names what `connect_rw` creates —
    checked against a fresh DB table by table."""
    conn = store.connect_rw(":memory:")
    declared = store.schema_columns()
    assert len(declared) == store.SCHEMA.count("CREATE TABLE IF NOT EXISTS")
    for table, columns in declared.items():
        created = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        assert columns == created, table


def test_jira_numeric_ids_are_order_independent_and_preserved_across_append(tmp_path):
    """A numeric seed collision is settled once; append and re-import retain issued ids."""
    from backlot.importer import byo
    from tests._helpers import build_corpus

    def record(key):
        return complete(
            source_type="jira",
            doc_id=key,
            key=key,
            project="payments",
            title=key,
            content="Body.",
            author_email="ava@acme.com",
        )

    records = [record(key) for key in ("PAY-1425", "PAY-2172")]
    a = build_corpus(tmp_path / "a", records)
    b = build_corpus(tmp_path / "b", list(reversed(records)))

    def ids(settings):
        with store.connect_ro(settings.db_path) as conn:
            return dict(conn.execute("SELECT key, numeric_id FROM jira_issues"))

    assert ids(a) == ids(b)
    assert len(set(ids(a).values())) == 2 and None not in ids(a).values()
    shard = build_corpus(tmp_path / "shard", records[:1])
    before = ids(shard)
    byo.load_records(lambda: enumerate(records[1:], 1), shard, reset=False)
    after = ids(shard)
    assert after["PAY-1425"] == before["PAY-1425"]
    assert len(set(after.values())) == 2
    with pytest.raises(SystemExit, match="already claimed"):
        byo.load_records(lambda: enumerate(records, 1), shard, reset=False)
    assert ids(shard) == after


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_slacks_deactivated_roster_removes_no_teams_member(tmp_path, visibility):
    """The channel-membership SQL is shared by both conversation sources, and Slack's deactivated
    roster is Slack's: a person on it still speaks in, and belongs to, a Teams channel."""
    from tests._helpers import build_corpus

    email = "ava@acme.com"
    settings = build_corpus(
        tmp_path,
        [
            {
                "source_type": source,
                "channel": "shared-name",
                "author_email": email,
                "visibility": visibility,
            }
            for source in ("slack", "msteams")
        ],
    )
    conn = store.connect_rw(settings.db_path)
    try:
        conn.execute("INSERT INTO slack_deactivated_users(email) VALUES (?)", (email,))
        for source, expected in (("slack", []), ("msteams", [email])):
            assert store.conversation_member_emails(conn, source, "shared-name") == expected
            assert store.count_conversation_members(conn, source, "shared-name") == len(expected)
            assert store.conversation_member_counts(conn, source)["shared-name"] == len(expected)
            assert store.conversation_has_author(conn, source, "shared-name", email) == bool(
                expected
            )
            assert store.conversation_membership_violations(conn, source) == []
    finally:
        conn.close()


# --- the mutation overlay's merge -----------------------------------------------------------
#
# `merged_source` is the one place corpus and overlay are joined. Everything below is about that
# fragment being correct, because fifteen readers depend on it, none of them restates it, and
# every source that takes writes later will depend on the same one.


@pytest.fixture
def ov_db(sample_settings):
    """A read-only corpus connection with an empty overlay attached."""
    conn = store.connect_ro(sample_settings.db_path)
    overlay.attach(conn, overlay.name_for(object()))
    yield conn
    conn.close()


def _post(conn, channel, ts, author, content, created_ts):
    conn.execute(
        "INSERT INTO ov.slack_messages (channel, ts, author_email, content, created_ts) "
        "VALUES (?,?,?,?,?)",
        (channel, ts, author, content, created_ts),
    )
    for ptype, pid in conn.execute(
        "SELECT DISTINCT principal_type, principal_id FROM main.slack_acl WHERE channel = ?",
        (channel,),
    ).fetchall():
        conn.execute(
            "INSERT INTO ov.slack_acl (channel, ts, principal_type, principal_id) VALUES (?,?,?,?)",
            (channel, ts, ptype, pid),
        )
    conn.commit()


def test_merged_source_is_the_bare_table_for_a_source_that_takes_no_writes(ov_db):
    # The property that lets this ship without re-validating ten other vendors: a non-writable
    # source's SQL is character-for-character what it was before the overlay existed.
    for src in store.SOURCE_TABLE:
        if src in store.WRITABLE:
            continue
        assert store.merged_source(ov_db, src) == store.table(src)


def test_merged_source_is_the_bare_table_with_no_overlay_attached(db):
    assert store.merged_source(db, "slack") == "slack_messages"


def test_merged_source_is_the_bare_table_until_something_is_written(ov_db):
    # An attached overlay is not a written one, and the union is not free: `merged_source`
    # records what it costs. Until a row, a patch or a tombstone exists, every reader gets the
    # query it ran before writes existed.
    assert store.merged_source(ov_db, "slack") == "slack_messages"
    _post(ov_db, "incidents", "4000000000.000009", "ava@acme.com", "now there is one", 4000000000)
    # `_acl_clause` emits `_acl.channel = slack_messages.channel`, hard-referencing the table
    # name. If the alias ever stops matching, every merged read silently loses its ACL join.
    assert store.merged_source(ov_db, "slack").rstrip().endswith("AS slack_messages")


def test_overlay_message_appears_in_history(ov_db):
    before = len(store.list_slack_top_level(ov_db, "incidents", None, limit=100))
    _post(ov_db, "incidents", "4000000000.000001", "ava@acme.com", "posted now", 4000000000)
    rows = store.list_slack_top_level(ov_db, "incidents", None, limit=100)
    assert len(rows) == before + 1
    assert "posted now" in [r["content"] for r in rows]


def test_a_tombstoned_corpus_message_leaves_history(ov_db):
    row = store.list_slack_top_level(ov_db, "incidents", None, limit=1)[0]
    before = len(store.list_slack_top_level(ov_db, "incidents", None, limit=100))
    ov_db.execute("INSERT INTO ov.slack_tombstone VALUES (?,?)", (row["channel"], row["ts"]))
    ov_db.commit()
    rows = store.list_slack_top_level(ov_db, "incidents", None, limit=100)
    assert len(rows) == before - 1
    assert row["ts"] not in [r["ts"] for r in rows]


def test_a_patch_overrides_a_corpus_column(ov_db):
    row = store.list_slack_top_level(ov_db, "incidents", None, limit=1)[0]
    ov_db.execute(
        "INSERT INTO ov.slack_patch VALUES (?,?,?,?)",
        (row["channel"], row["ts"], "content", "edited text"),
    )
    ov_db.commit()
    got = [
        r
        for r in store.list_slack_top_level(ov_db, "incidents", None, limit=100)
        if r["ts"] == row["ts"]
    ][0]
    assert got["content"] == "edited text"


def test_a_merged_row_keeps_the_corpus_column_order(ov_db):
    # The merge selects columns explicitly rather than `SELECT *` over a UNION ALL, whose
    # correctness depends on both sides agreeing on column ORDER — a silent wrong-column bug
    # rather than an error. This asserts the projection did not reorder anything.
    _post(ov_db, "incidents", "4000000000.000009", "ava@acme.com", "ordered", 4000000000)
    corpus_cols = [r[1] for r in ov_db.execute("PRAGMA main.table_info(slack_messages)")]
    row = store.list_slack_top_level(ov_db, "incidents", None, limit=100)[0]
    # `_written` is the merge's own column, appended after the corpus's; the order under test is
    # the corpus's own.
    assert list(row.keys()) == [*corpus_cols, "_written"]


def test_paging_across_the_boundary_neither_repeats_nor_drops(ov_db):
    # An overlay row sorts after every corpus row (its created_ts is now), so a page boundary
    # drawn anywhere must still see each row exactly once. Each page reads one row past two and
    # bounds the next page just past it, as `conversations.history` walks back.
    _post(ov_db, "incidents", "4000000000.000002", "ava@acme.com", "boundary a", 4000000000)
    _post(ov_db, "incidents", "4000000000.000003", "ava@acme.com", "boundary b", 4000000001)
    every = store.list_slack_top_level(ov_db, "incidents", None, limit=100, newest_first=True)
    seen, before = [], None
    while True:
        page = store.list_slack_top_level(
            ov_db, "incidents", None, limit=3, before=before, newest_first=True
        )
        seen += [(r["channel"], r["ts"]) for r in page[:2]]
        if len(page) < 3:
            break
        seconds, micros = page[2]["ts"].split(".")
        before = (int(seconds) * 1_000_000 + int(micros) + 1, False)
    assert seen == [(r["channel"], r["ts"]) for r in every]


def test_an_overlay_message_is_acl_scoped_like_any_other(ov_db, acl):
    # The overlay grants what the channel grants, so a caller who cannot read the channel cannot
    # read what was posted into it.
    _post(
        ov_db,
        "people-confidential",
        "4000000000.000004",
        "hana@acme.com",
        "secret add",
        4000000000,
    )
    outsider = acl.visible_ids(ov_db, Caller(email="bob@acme.com", is_admin=False))
    rows = store.list_slack_top_level(ov_db, "people-confidential", outsider, limit=100)
    assert "secret add" not in [r["content"] for r in rows]


def test_a_written_document_gets_its_container_grants(ov_db):
    # `slack_acl` is keyed (channel, ts) — a grant is per DOCUMENT — so a row written without
    # grants is visible to nobody, including its own author. Generic: the container column comes
    # from `grouping_col`, which is `channel` for slack and `mailbox`/`repo`/`project` elsewhere.
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "grants copied",
            "created_ts": 4000000000,
        },
    )
    channel_grants = {
        tuple(r)
        for r in ov_db.execute(
            "SELECT DISTINCT principal_type, principal_id FROM main.slack_acl WHERE channel = ?",
            ("incidents",),
        )
    }
    written_grants = {
        tuple(r)
        for r in ov_db.execute(
            "SELECT principal_type, principal_id FROM ov.slack_acl WHERE channel = ? AND ts = ?",
            ("incidents", ts),
        )
    }
    assert written_grants == channel_grants and written_grants


def test_next_ts_does_not_collide_within_a_channel_second(ov_db):
    a = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": a,
            "author_email": "ava@acme.com",
            "content": "first",
            "created_ts": 4000000000,
        },
    )
    b = store.slack_next_ts(ov_db, "incidents", 4000000000)
    assert a != b
    assert a.split(".")[0] == b.split(".")[0] == "4000000000"
    assert len(a.split(".")[1]) == 6


def test_next_ts_leaves_a_second_only_after_its_last_fraction(ov_db):
    _post(ov_db, "incidents", "4000000000.999998", "ava@acme.com", "one", 4000000000)
    last = store.slack_next_ts(ov_db, "incidents", 4000000000)
    assert last == "4000000000.999999"
    _post(ov_db, "incidents", last, "ava@acme.com", "two", 4000000000)
    assert store.slack_next_ts(ov_db, "incidents", 4000000000).split(".")[0] == "4000000001"


def test_document_by_key_finds_both_sides_and_honours_the_tombstone(ov_db):
    corpus = store.list_slack_top_level(ov_db, "incidents", None, limit=1)[0]
    key = (corpus["channel"], corpus["ts"])
    assert store.document_by_key(ov_db, "slack", key) is not None
    store.tombstone_document(ov_db, "slack", key)
    assert store.document_by_key(ov_db, "slack", key) is None


def test_patching_an_unpatchable_column_is_refused(ov_db):
    # A patch to an identifier column would move a row out from under its own ACL grant, since a
    # grant names its document by exactly ID_COLUMNS.
    corpus = store.list_slack_top_level(ov_db, "incidents", None, limit=1)[0]
    with pytest.raises(ValueError, match="not patchable"):
        store.patch_document(
            ov_db, "slack", (corpus["channel"], corpus["ts"]), "channel", "elsewhere"
        )


def test_writing_to_a_non_writable_source_is_refused(ov_db):
    # A source outside WRITABLE has no overlay tables at all, so this must fail loudly rather
    # than raise an opaque "no such table" from three frames down.
    with pytest.raises(ValueError, match="not writable"):
        store.insert_document(ov_db, "gmail", {"id": "x", "mailbox": "m"})


@pytest.mark.parametrize("terms", ["deploy", "gateway", "from the gateway", "the", "the the"])
def test_python_bm25_agrees_with_sqlite_on_corpus_rows(ov_db, terms):
    # The scorer is only worth anything if it reproduces SQLite's number on rows SQLite scored.
    # A fixture asserting hand-picked constants would pass while being wrong.
    #
    # Pointed at `main`, `_corpus_bm25` is scoring a row of the same index it draws its statistics
    # from, so it must equal `bm25()` exactly. Pointed at `ov` it does the one thing that differs:
    # the row comes from the overlay, the statistics still from the corpus.
    #
    # "the the" is there because fts5 sums bm25 per PHRASE, so a repeated term counts twice; a
    # scorer that de-duplicates the query into a set would diverge only here. The CLAMP is not
    # reachable in this corpus — it needs a term in at least half the index's rows, and the
    # sample's commonest is in two of five — so it has a corpus of its own below.
    rows = ov_db.execute(
        "SELECT slack_fts.rowid AS rid, bm25(slack_fts) AS r FROM slack_fts "
        "WHERE slack_fts MATCH ? LIMIT 5",
        (terms,),
    ).fetchall()
    if not rows:
        pytest.skip(f"the sample corpus has no slack message matching {terms!r}")
    for row in rows:
        mine = store._corpus_bm25(ov_db, "slack", terms, row["rid"], schema="main")
        assert mine == pytest.approx(row["r"], rel=1e-9), f"{terms!r} rowid={row['rid']}"


def test_python_bm25_agrees_with_sqlite_where_the_idf_clamp_fires(tmp_path):
    # A term in at least half the rows drives the IDF non-positive, and fts5 clamps it rather
    # than letting a score go the wrong way. The sample corpus cannot reach that — its commonest
    # term is in two rows of five — so a parametrize over it passes against a scorer with no
    # clamp at all.
    from tests._helpers import build_corpus

    settings = build_corpus(
        tmp_path,
        [
            {
                "source_type": "slack",
                "channel": "clamp",
                "author_email": "ava@acme.com",
                "visibility": "public",
                "content": f"common word number {i}",
            }
            for i in range(4)
        ],
    )
    conn = store.connect_ro(settings.db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT slack_fts.rowid AS rid, bm25(slack_fts) AS r FROM slack_fts "
        "WHERE slack_fts MATCH ?",
        ("common",),
    ).fetchall()
    assert len(rows) == 4, "the term has to be in every row for the clamp to fire"
    vocab = store._vocab(conn, "main", "slack_fts", "row")
    n_docs = conn.execute(f"SELECT doc FROM {vocab} WHERE term = ?", ("common",)).fetchone()[0]
    n_rows = conn.execute("SELECT COUNT(*) FROM main.slack_fts").fetchone()[0]
    assert 2 * n_docs >= n_rows, (n_docs, n_rows)
    for row in rows:
        mine = store._corpus_bm25(conn, "slack", "common", row["rid"], schema="main")
        assert mine == pytest.approx(row["r"], rel=1e-9), row["rid"]
    conn.close()


def test_a_phrase_is_scored_as_one_unit_not_as_its_tokens(ov_db):
    # `_corpus_stats` records what the phrase path does: the document frequency is the phrase's,
    # read off the corpus index, not the sum of its tokens' IDFs. Turning the branch off leaves
    # a score built from terms that are each far commoner than the phrase.
    terms = store._fts_query_terms(ov_db, "slack", "from the gateway")
    match = store._fts_match("from the gateway", phrase=True)
    as_phrase = store._corpus_stats(ov_db, "slack", terms, phrase=match)
    as_terms = store._corpus_stats(ov_db, "slack", terms)
    assert list(as_phrase.n_docs) == [match]
    assert set(as_terms.n_docs) == set(terms)
    row = ov_db.execute(
        "SELECT slack_fts.rowid AS rid FROM slack_fts WHERE slack_fts MATCH ? LIMIT 1", (match,)
    ).fetchone()
    assert row is not None, "the sample corpus has no row holding the phrase"
    phrased = store._corpus_bm25(
        ov_db,
        "slack",
        "from the gateway",
        row["rid"],
        schema="main",
        terms=terms,
        stats=as_phrase,
        phrase=True,
    )
    summed = store._corpus_bm25(
        ov_db,
        "slack",
        "from the gateway",
        row["rid"],
        schema="main",
        terms=terms,
        stats=as_terms,
    )
    assert phrased != summed
    # And it is ONE term's score with the phrase's own document count, not a sum over however
    # many tokens the phrase has.
    inst = store._vocab(ov_db, "main", "slack_fts", "instance")
    doclen = ov_db.execute(f"SELECT COUNT(*) FROM {inst} WHERE doc = ?", (row["rid"],)).fetchone()[
        0
    ]
    assert phrased == pytest.approx(
        -store._bm25_term(1, as_phrase.n_docs[match], as_phrase.n_rows, doclen, as_phrase.avgdl),
        rel=1e-9,
    )
    # An UNQUOTED multi-term query is scored by its terms, so `_overlay_hits` reads the phrase
    # statistics only when the caller asked for a phrase. Passing the match through
    # unconditionally scores `from the gateway` as though it were quoted, and the suite stayed
    # green: an overlay row is what reaches that line.
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": "4000000000.000001",
            "author_email": "ava@acme.com",
            "content": "a note from the gateway",
            "created_ts": 4000000000,
        },
    )
    ((_row, scored),) = store._overlay_hits(
        ov_db, "slack", "from the gateway", None, container=None, phrase=False
    )
    ((_same, written),) = store._overlay_matches(
        ov_db, "slack", "from the gateway", None, container=None, phrase=False
    )
    assert scored == pytest.approx(
        store._corpus_bm25(
            ov_db, "slack", "from the gateway", written, terms=terms, stats=as_terms
        ),
        rel=1e-9,
    )


def test_the_corpus_size_cache_is_keyed_on_the_corpus_file(tmp_path):
    # Two corpora in one process must not share one `(rows, average length)`: the key carries
    # the file's path, size and mtime, and dropping any of that answers the second corpus with
    # the first's numbers.
    from tests._helpers import build_corpus

    sizes = []
    for n in (2, 9):
        settings = build_corpus(
            tmp_path / f"c{n}",
            [
                {
                    "source_type": "slack",
                    "channel": "sized",
                    "author_email": "ava@acme.com",
                    "visibility": "public",
                    "content": f"word {i}",
                }
                for i in range(n)
            ],
        )
        conn = store.connect_ro(settings.db_path)
        sizes.append(store._corpus_size(conn, "slack"))
        conn.close()
    assert sizes[0][0] == 2 and sizes[1][0] == 9, sizes


def test_a_posted_message_is_findable_by_search(ov_db):
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "zarquon telemetry rollout",
            "created_ts": 4000000000,
        },
    )
    hits = store.search_documents(ov_db, "zarquon", "slack", None, limit=10)
    assert ts in [h["ts"] for h in hits]


def test_a_posted_message_can_outrank_a_corpus_hit(ov_db):
    # The whole point of scoring on the corpus's scale. With the overlay index's own bm25 an
    # overlay row sorts last however well it matches (measured: -1e-06 against -2.70).
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "gateway gateway gateway",
            "created_ts": 4000000000,
        },
    )
    hits = store.search_documents(ov_db, "gateway", "slack", None, limit=10)
    assert hits and hits[0]["ts"] == ts


def test_a_tombstoned_message_leaves_search(ov_db):
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "zarquon telemetry rollout",
            "created_ts": 4000000000,
        },
    )
    store.tombstone_document(ov_db, "slack", ("incidents", ts))
    assert store.search_documents(ov_db, "zarquon", "slack", None, limit=10) == []


def test_count_search_agrees_with_what_search_pages(ov_db):
    # A total the pages contradict is worse than no total: search.messages reports it verbatim.
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "zarquon telemetry rollout",
            "created_ts": 4000000000,
        },
    )
    total = store.count_search(ov_db, "zarquon", "slack", None)
    assert total == len(store.search_documents(ov_db, "zarquon", "slack", None, limit=1000))


@pytest.mark.parametrize("indexed", [True, False])
def test_search_with_no_limit_returns_every_match(ov_db, monkeypatch, indexed):
    for n in range(30):
        row = {"channel": "incidents", "ts": f"4000000000.{n:06d}", "created_ts": 4000000000}
        row |= {"author_email": "ava@acme.com", "content": "gateway " * (n + 1)}
        store.insert_document(ov_db, "slack", row)
    if not indexed:
        monkeypatch.setattr(store, "_has_fts", lambda conn, source: False)

    def found(**page):
        hits = store.search_documents(ov_db, "gateway", "slack", **page)
        return [(h["channel"], h["ts"]) for h in hits]

    every = found(limit=1000)
    assert len(every) == store.count_search(ov_db, "gateway", "slack") > 30
    assert store.count_search(ov_db, "gateway", "slack", cap=30) == 30
    assert store.count_search(ov_db, "gateway", "slack", cap=None) == len(every)
    assert found(limit=None) == every
    assert found(limit=None, offset=28) == every[28:]


def test_next_ts_does_not_reuse_a_tombstoned_ts(ov_db):
    # The physical row is still in the overlay, so handing its ts out again fails the primary key.
    ts = store.slack_next_ts(ov_db, "incidents", 4000000000)
    store.insert_document(
        ov_db,
        "slack",
        {
            "channel": "incidents",
            "ts": ts,
            "author_email": "ava@acme.com",
            "content": "doomed",
            "created_ts": 4000000000,
        },
    )
    store.tombstone_document(ov_db, "slack", ("incidents", ts))
    assert store.slack_next_ts(ov_db, "incidents", 4000000000) != ts


def test_a_patched_corpus_row_is_not_counted_twice_by_search(ov_db):
    row = store.list_slack_top_level(ov_db, "incidents", None, limit=1)[0]
    store.patch_document(
        ov_db, "slack", (row["channel"], row["ts"]), "content", "zarquon replaced the body"
    )
    hits = store.search_documents(ov_db, "zarquon", "slack", None, limit=50)
    assert [h["ts"] for h in hits].count(row["ts"]) == 1
    assert store.count_search(ov_db, "zarquon", "slack", None) == len(hits)
