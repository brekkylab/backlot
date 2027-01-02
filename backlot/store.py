"""Read-only SQLite access layer.

One table per service, with that service's own columns and its own grouping-unit table
(``slack_channels``, ``github_repos``, …) — never one crammed ``documents`` table, so a column
one service needs never lands on another's rows. The principal / group-membership relationship
tables are shared, keyed by names that ARE globally unique. ACL grants are not: each source has
its own ``<source>_acl`` table (see ``ACL_TABLE``), because a served id is unique only *within* a
source — a shared table keyed on one let two documents in different sources that happened to share
an id merge their grants.

**A row is identified by the id the API serves it under, and by nothing else**. The dataset's
own identifier scheme does not survive the import: a corpus's ``doc_id`` seeds a synthesized value
and is then discarded, so there is no ``doc_id`` column anywhere and no map from one. Each table's
PRIMARY KEY is that served id — see :data:`ID_COLUMNS`, which also names it, since the column is
spelled the way its vendor spells it (``number``, ``key``, ``ts``, otherwise ``id``).

Every doc table carries ``author_email`` and ``content`` after its identifier and its grouping
column, plus ``title`` on the ten sources whose documents have one (see ``TITLELESS``), which is
what keeps listing / ACL / pagination uniform via the ``GROUPING`` registry. Every listing takes
``visible_ids``: ``None`` = admin, otherwise results are filtered to docs whose ACL grants intersect
it. JSON columns are TEXT — read with :func:`jcol`.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from backlot import synth

# source_type -> its dedicated table
SOURCE_TABLE = {
    "slack": "slack_messages",
    "msteams": "msteams_messages",
    "gmail": "gmail_messages",
    "google_drive": "gdrive_files",
    "github": "github_items",
    "jira": "jira_issues",
    "confluence": "confluence_pages",
    "notion": "notion_pages",
    "s3": "s3_objects",
    "hubspot": "hubspot_objects",
    "linear": "linear_issues",
    "fireflies": "fireflies_transcripts",
}


def table(source_type: str) -> str:
    try:
        return SOURCE_TABLE[source_type]
    except KeyError:
        raise ValueError(f"unknown source_type {source_type!r}")


# source_type -> its child-rows table. For most services those child rows ARE comments; for
# Fireflies they are the transcript's sentences, which are not comments but are exactly "the
# child rows of a doc in this source" — so they reuse this slot rather than adding a parallel
# mechanism. Every table here therefore shares the child-row column contract
# (id, <parent's id column>, seq, author_email, body, created_ts, reactions) that
# :func:`doc_comments` reads, and adds its own columns beside it (see fireflies_sentences).
# The parent reference is named after the parent's OWN id column (`jira_comments.key`,
# `github_comments.number`), not a uniform `doc_id`: a child row points at a served id, and
# spelling it the way the parent's table spells it is what keeps the two from drifting into
# separate namespaces.
COMMENT_TABLE = {
    "jira": "jira_comments",
    "confluence": "confluence_comments",
    "github": "github_comments",
    "notion": "notion_comments",
    "linear": "linear_comments",
    "fireflies": "fireflies_sentences",
}


def comment_table(source_type: str) -> str | None:
    return COMMENT_TABLE.get(source_type)


# source_type -> the columns in its child-rows table that point at the parent, positionally
# matching :data:`ID_COLUMNS`. The parent's OWN column name is reused, so a child row and the row
# it hangs off are named the same way — except where that bare name would collide with the child's
# own `id`, in which case it is qualified by the parent's noun (`page_id`, `issue_id`). Explicit
# rather than derived, because that qualification is a judgement about readability that a rule
# cannot make on its own.
COMMENT_PARENT = {
    "jira": ("key",),
    "confluence": ("page_id",),
    "github": ("repo", "number"),
    "notion": ("page_id",),
    "linear": ("issue_id",),
    "fireflies": ("transcript_id",),
}


def comment_parent_columns(source_type: str) -> tuple[str, ...]:
    return COMMENT_PARENT[source_type]


# Each source's ACL. Per source, not one shared table, because a served id is per-source too (see
# test_two_sources_may_share_an_id): keyed corpus-wide, two documents that merely share an id
# shared their grants and the union was enforced. Each table keys on its source's own
# :data:`ID_COLUMNS`, so a grant and the row it governs are named the same way.
ACL_TABLE = {src: f"{src}_acl" for src in SOURCE_TABLE}


def acl_table(source_type: str) -> str:
    try:
        return ACL_TABLE[source_type]
    except KeyError:
        raise ValueError(f"unknown source_type {source_type!r}")


# source_type -> (grouping table, grouping column) — the service's own name for its
# grouping unit (Slack channel, Gmail mailbox, Drive folder, GitHub repo, Jira project,
# Confluence space) instead of a vague generic "container".
GROUPING = {
    "slack": ("slack_channels", "channel"),
    # Teams groups messages by channel too, and spells the container the same word Slack does —
    # but the tables are separate like every other pair, because a served id is per source.
    "msteams": ("msteams_channels", "channel"),
    "gmail": ("gmail_mailboxes", "mailbox"),
    "google_drive": ("gdrive_folders", "folder"),
    "github": ("github_repos", "repo"),
    "jira": ("jira_projects", "project"),
    "confluence": ("confluence_spaces", "space"),
    "notion": ("notion_teamspaces", "teamspace"),
    "s3": ("s3_buckets", "bucket"),
    # HubSpot has no channel/space/repo equivalent — its API is polymorphic over `{objectType}`
    # (contacts, companies, deals, …) and supports custom objects, so the object type *is* the
    # grouping unit and the thing an ACL group hangs off.
    "hubspot": ("hubspot_object_types", "object_type"),
    # Linear's own container is the team: `data.team.issues` is how both the API and the
    # official clients reach issues, and an issue's identifier prefix (ENG-123) is the team key.
    "linear": ("linear_teams", "team"),
    # Fireflies groups transcripts by `channel` — its own grouping concept, and one of the
    # documented `transcripts(channel_id:)` filters — so container->group needs no per-source code.
    "fireflies": ("fireflies_channels", "channel"),
}


def grouping_table(source_type: str) -> str:
    return GROUPING[source_type][0]


def grouping_col(source_type: str) -> str:
    return GROUPING[source_type][1]


def mailbox_for(conn, email: str) -> str:
    """The value the corpus spelled this address's Gmail mailbox as.

    A mailbox is the one container a client never names: every other source takes its container
    from the request path, while ``users/me/messages`` derives it from the caller's own address.
    A corpus is free to state that mailbox as the address, as its local part, or as a slug of
    either, so the address is resolved against the mailboxes the corpus DID state instead of
    assuming one spelling. Falls back to the underscore slug — the spelling a name-derived
    mailbox takes — so an address the corpus holds no mailbox for still scopes to nothing.
    """
    local = email.split("@")[0].lower()
    candidates = [
        email.lower(),
        re.sub(r"[^a-z0-9]+", "_", local).strip("_"),
        re.sub(r"[^a-z0-9]+", "-", local).strip("-"),
        local,
    ]
    stated = {
        row[0].lower(): row[0]
        for row in conn.execute(
            f"SELECT mailbox FROM gmail_mailboxes WHERE lower(mailbox) IN "
            f"({','.join('?' * len(candidates))})",
            candidates,
        )
    }
    return next((stated[c] for c in candidates if c in stated), candidates[1])


# source_type -> the column(s) a row is ADDRESSED by after import: its PRIMARY KEY, the key its
# `<source>_acl` table and its FTS index carry, and what every cross-row reference points at.
# There is no `doc_id` beside them — the dataset's own identifier seeds the value and is then
# discarded, so this registry is the whole answer to "what identifies a row".
#
# Each column is spelled the way its VENDOR spells it rather than forced to a uniform `id`: a real
# GitHub issue carries both an `id` and a `number` and its API addresses it by the number, a Jira
# issue by its `key`, a Slack message by its `ts`. Serving `id` for any of those would be a field
# the vendor's own client never asks for.
#
# A PAIR is the vendor's own uniqueness rule, not caution: a GitHub number is unique within its
# repo, a Slack ts within its channel, an S3 key within its bucket — the same key in two buckets is
# ordinary S3. A Jira key is unique across a whole site, so it stands alone. Every value is a tuple
# regardless, so `_acl_clause`, the ACL tables, the FTS indexes and `get_document` are n-ary
# uniformly and no source needs a special case.
ID_COLUMNS = {
    "slack": ("channel", "ts"),
    # Graph says outright that a chatMessage id "is unique within a chat/channel/reply-to-message,
    # but might be duplicated in other chats/channels" — so the channel is part of the key, exactly
    # as it is for a Slack ts.
    "msteams": ("channel", "id"),
    "gmail": ("id",),
    "google_drive": ("id",),
    "github": ("repo", "number"),
    "jira": ("key",),
    "confluence": ("id",),
    "notion": ("id",),
    "s3": ("bucket", "key"),
    "hubspot": ("id",),
    "linear": ("id",),
    "fireflies": ("id",),
}


# source_type -> the columns a listing is ORDERED by, where that is not the key itself. Only
# slack differs, and it has to: its `ts` is TEXT (`"<seconds>.<fraction>"`, the spelling Slack's
# own API uses), so ordering by it compares digit by digit — `"9.5"` after `"10.5"`. Ordering by
# the integer second first restores chronology, with the ts breaking ties so the order stays
# total and an offset page still cannot skip or repeat a row.
# `msteams` is here for the same reason slack is: its `id` is epoch milliseconds stored as TEXT
# (the spelling Graph serves), so ordering by it alone compares digit by digit.
ORDER_COLUMNS = {"slack": ("created_ts", "ts"), "msteams": ("created_ts", "id")}


def order_columns(source_type: str) -> tuple[str, ...]:
    """The columns a listing of this source is ordered by."""
    return ORDER_COLUMNS.get(source_type) or id_columns(source_type)


# Sources whose writes are served. A source outside this set has no overlay tables and its read
# path is byte-identical to a build without writes, which is what lets a new write surface ship
# without re-validating every other vendor. Adding one is this entry, its PATCHABLE columns, and
# its endpoints.
WRITABLE = frozenset({"slack", "google_drive"})

# Per source, the columns a served write may overwrite. Everything else is immutable once written:
# a patch to an identifier column would move a row out from under its own ACL grant, since a grant
# names its document by exactly `ID_COLUMNS`.
PATCHABLE = {
    # `thread_ts` is here because a reply promotes its parent: the corpus marks a root by storing
    # the root's own ts there (`thread_ts == ts`), and a standalone message carries NULL, so the
    # first reply has to stamp the message it answers. Not an identifier column — a slack document
    # is keyed (channel, ts) — so patching it moves nothing out from under its ACL grant.
    # `subtype` is here because a deleted thread root becomes a `tombstone` rather than
    # disappearing (`chat_delete`), which is a change to the message real keeps serving.
    "slack": frozenset({"content", "reactions", "edited", "thread_ts", "subtype"}),
    # A Sheets write changes a file's cells, which live in `gdrive_sheets` (see SATELLITES), and a
    # Docs write its document, in `gdrive_doc_bodies`; these two follow from them. `content` is the
    # first sheet's CSV or the document's text, which `files.export` and fullText search read:
    # measured 2026-10-26, both reflect a `values.update` on real Drive. `updated_ts` is
    # `modifiedTime`, which real moves to the write's own time.
    "google_drive": frozenset({"content", "updated_ts"}),
}

# Per source, the corpus tables that hold PARTS of a document rather than documents, each with the
# columns that name the document it belongs to. The overlay mirrors each one, and a document the
# overlay holds parts for in a table reads that table's from the overlay alone (`parts_for`): a
# spreadsheet's sheets are written together, so a read never mixes a written sheet with a corpus
# one, whatever the write did to which sheets there are.
SATELLITES = {
    "google_drive": {
        "gdrive_sheets": ("file_id",),
        "gdrive_spreadsheets": ("file_id",),
        "gdrive_doc_bodies": ("file_id",),
    }
}


def id_columns(source_type: str) -> tuple[str, ...]:
    """The full key a row of this source is addressed by — its PRIMARY KEY, in key order."""
    try:
        return ID_COLUMNS[source_type]
    except KeyError:
        raise ValueError(f"unknown source_type {source_type!r}")


def id_column(source_type: str) -> str:
    """Just the row-distinguishing column, without the container that scopes it — ``number`` for
    github, ``ts`` for slack, and the whole key for the sources whose id needs no container."""
    return id_columns(source_type)[-1]


# The SQL type each identifier column is declared with, for the tables that REFER to a document
# rather than hold it (the ACL tables, generated below). Affinity is not cosmetic here: store an
# integer github number under a TEXT-affinity column and SQLite writes '7', after which
# `_acl.number = github_items.number` compares '7' against 7 and matches nothing — an ACL that
# silently grants no one. Only the two non-text ids need an entry; everything else is TEXT.
# `INT` rather than `INTEGER` for confluence, for the rowid-alias reason its own table explains.
_ID_COLUMN_TYPES = {("github", "number"): "INTEGER", ("confluence", "id"): "INT"}


def id_column_type(source_type: str, column: str) -> str:
    return _ID_COLUMN_TYPES.get((source_type, column), "TEXT")


# source_type -> (seed function, uniqueness scope), for the sources whose served id is a pure
# 1-arity function of the incoming record's dataset id. The value is ASSIGNED at import (see
# backlot.importer.byo) rather than hashed at serve time: a hash into any fixed range collides by
# the birthday bound, and last-writer-wins leaves one document unreachable at its own id. The
# uniform `(dataset_id) -> candidate` shape is what lets one assignment method probe every source.
#
# `scope` is the columns the assignment probe must hold fixed for the served value to be
# unambiguous in BACKLOT'S OWN lookup — not necessarily the vendor's own uniqueness rule. It is
# `None` when Backlot resolves the id with no container (a flat column/index lookup), or the
# source's own GROUPING column when Backlot's own lookup is already scoped to one container (a
# GitHub number is looked up within its repo). gmail and hubspot are
# real-world per-container ids (per-mailbox; per-object-type, which is why every HubSpot route
# carries `{objectType}`) that Backlot nonetheless resolves flat (`routers.google`/`routers.hubspot`
# look an id up with no container, hubspot only checking `object_type` afterwards) — `None` there
# is the safe over-constraint Backlot's own lookup needs, not a claim about the vendor.
#
# Absent here, and deliberately: `jira`, whose key is COMPOSED from its project's prefix rather
# than seeded 1-arity; `slack`, whose ts is a function of the row's `created_ts` and its thread
# root as well as its dataset id; and `s3`, whose (bucket, key) the corpus states outright and
# nothing synthesizes. Each gets its own assignment pass instead of widening this tuple to fit it.
ID_SEED = {
    "confluence": (synth.confluence_id, None),
    "gmail": (synth.gmail_message_id, None),
    "notion": (synth.notion_id, None),
    "hubspot": (synth.hubspot_record_id, None),
    # Linear's hashed uuid, kept distinct from `identifier` (already stored, and which must keep
    # winning — see GROUPING's linear comment) — this column is the OTHER spelling `issue(id:)`
    # accepts.
    "linear": (synth.linear_id, None),
    "github": (synth.github_number, grouping_col("github")),
    # Drive's own file id -- unprobed, like gmail/notion/linear; see
    # synth.gdrive_file_id's docstring for the digest-bytes reasoning and idx_gdrive_id's
    # schema comment for the collision argument and the folder-id disjointness.
    "google_drive": (synth.gdrive_file_id, None),
    # A transcript's own ULID. A BYO record may still provide one (its `transcript_id`), which
    # wins the way a provided github number does; the seed fills every row that gives none.
    "fireflies": (synth.fireflies_id, None),
}


def id_seed(source_type: str) -> Callable[[str], object]:
    return ID_SEED[source_type][0]


def id_seed_scope(source_type: str) -> str | None:
    return ID_SEED[source_type][1]


SCHEMA = """
-- ── per-service document tables (core cols first, then service-specific) ──
-- `ts` IS Slack's message id, and it is STORED rather than derived per request. Deriving it from
-- `(created_ts, thread-root key)` collides outright: every message of a thread hashes the same root
-- key into the same micro-fraction, so two replies in one second share a ts and one is reachable
-- only at the other's. Assigned once at import and probed within its channel, it cannot.
--
-- Storing it is also what lets `thread_ts` below hold the root's own `ts` (Slack's own name for
-- that field), so a reply reports its thread by reading one stored value instead of two
-- derivations having to agree.
-- A root carries its own ts here (Slack does too, so `thread_ts == ts` marks the root); a
-- standalone message carries NULL.
CREATE TABLE IF NOT EXISTS slack_messages (
    channel TEXT NOT NULL, ts TEXT NOT NULL, author_email TEXT NOT NULL,
    content TEXT NOT NULL,
    thread_ts TEXT, thread_seq INTEGER NOT NULL DEFAULT 0, subtype TEXT,
    reactions TEXT, files TEXT, edited TEXT, created_ts INTEGER NOT NULL, participants TEXT,
    PRIMARY KEY (channel, ts)
);
-- No `idx_slack_channel`: the PRIMARY KEY's own implicit index leads with `channel`, so a
-- per-channel scan already seeks. It was dropped rather than kept as a narrower duplicate.
DROP INDEX IF EXISTS idx_slack_channel;
-- A thread is read within its channel, so the thread index carries it — `thread_id` alone was
-- enough only while a doc_id was corpus-wide unique.
CREATE INDEX IF NOT EXISTS idx_slack_thread ON slack_messages(channel, thread_ts, thread_seq);
-- conversations.replies resolves a ts by (channel, created_ts); the composite index turns that from
-- a per-channel row scan (~340k rows in a big channel) into a direct lookup.
CREATE INDEX IF NOT EXISTS idx_slack_channel_ts ON slack_messages(channel, created_ts);
-- conversations.members pages a channel's distinct speakers; without this the DISTINCT
-- is a per-channel row scan (768k rows in the biggest channel) on every request.
CREATE INDEX IF NOT EXISTS idx_slack_channel_author ON slack_messages(channel, author_email);

-- `id` IS a Graph channel message's id, and it is STORED for the reason slack's `ts` is: the
-- value has to be unique within its channel and a per-request derivation cannot see the other
-- messages it must avoid. Graph's own spelling is epoch MILLIseconds as a decimal string
-- (`"1616965872395"`), quoted from the vendor's channel-list-messages example, so a second holds a
-- thousand messages -- assigned once at import and probed within the channel (see
-- `_Loader._message_id` in backlot.importer.byo).
--
-- `reply_to_id` is Graph's own `replyToId`: NULL on a root, the ROOT's id on a reply. That is the
-- vendor's model rather than slack's `thread_ts` (which a root carries for itself), so a top-level
-- listing is `reply_to_id IS NULL` -- the same question `channel-list-messages` answers by
-- returning "the list of messages (without the replies)". `thread_seq` orders the replies below a
-- root and is 0 on the root, so the two agree by construction.
--
-- `subject` is the chatMessage field of that name, null where the corpus states none;
-- `content_type` is the `body.contentType` ("text" or "html") the corpus wrote its content as.
CREATE TABLE IF NOT EXISTS msteams_messages (
    channel TEXT NOT NULL, id TEXT NOT NULL, author_email TEXT NOT NULL,
    content TEXT NOT NULL,
    reply_to_id TEXT, thread_seq INTEGER NOT NULL DEFAULT 0,
    subject TEXT, message_type TEXT, content_type TEXT, importance TEXT,
    reactions TEXT, attachments TEXT, mentions TEXT,
    last_edited_ts INTEGER, created_ts INTEGER NOT NULL,
    PRIMARY KEY (channel, id)
);
-- No `idx_msteams_channel`: the PRIMARY KEY leads with `channel`, so a per-channel scan seeks.
-- A thread is read within its channel, so the reply index carries it. It ends on `created_ts`
-- rather than `thread_seq` because it answers two questions, not one: a root's replies in order,
-- and the LAST of them -- which is what orders the channel listing (Graph sorts it "by the last
-- modified date of the entire reply chain"), one index seek per root instead of a scan. The two
-- orderings cannot disagree: the importer refuses a reply whose second is not after the message
-- before it (see byo._thread_seconds), so `created_ts` and `thread_seq` rise together.
CREATE INDEX IF NOT EXISTS idx_msteams_thread
    ON msteams_messages(channel, reply_to_id, created_ts);
-- Lets the import-time membership check seek a private channel's speakers rather than scan the
-- channel.
CREATE INDEX IF NOT EXISTS idx_msteams_channel_author
    ON msteams_messages(channel, author_email);

-- `id` is the id the API reports, assigned at import (see backlot.importer.byo) rather than hashed
-- at serve time, so a get-by-id is a PRIMARY KEY lookup. Unlike confluence it is the raw seed,
-- never probed: `synth.gmail_message_id` draws from
-- 2**63, so a collision is vanishingly unlikely, and as the PRIMARY KEY one fails the import
-- loudly rather than silently replacing the earlier message.
--
-- `thread_id` is the thread's served id, not a dataset identifier: `synth.gmail_message_id` over
-- the record's `thread`, else its doc_id, computed at import. It is the `id` of the message whose
-- dataset id is that key (by default, the root); with no such message, it is an id no message
-- holds.
CREATE TABLE IF NOT EXISTS gmail_messages (
    id TEXT PRIMARY KEY, mailbox TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    thread_id TEXT, thread_seq INTEGER NOT NULL DEFAULT 0,
    label_ids TEXT, to_addr TEXT, cc TEXT, bcc TEXT, reply_to TEXT,
    message_id TEXT, in_reply_to TEXT, refs TEXT, attachments TEXT, created_ts INTEGER NOT NULL,
    body_html TEXT, owner_display TEXT
);
CREATE INDEX IF NOT EXISTS idx_gmail_mailbox ON gmail_messages(mailbox);
CREATE INDEX IF NOT EXISTS idx_gmail_author ON gmail_messages(author_email);
-- date-scoped listing (ls /gmail/<label>/<date>) filters by a created_ts range; the index turns
-- that from a full-table scan into a range seek.
CREATE INDEX IF NOT EXISTS idx_gmail_created_ts ON gmail_messages(created_ts);
CREATE INDEX IF NOT EXISTS idx_gmail_thread ON gmail_messages(thread_id, thread_seq);
-- Superseded by the PRIMARY KEY, which IS this column now. Dropped EXPLICITLY: `CREATE INDEX IF
-- NOT EXISTS` matches on NAME, so it would never be removed from an already-built DB otherwise.
DROP INDEX IF EXISTS idx_gmail_served;

-- `id` is what `files.get`/`.export`/`.permissions` resolve and every listing/`_drive_facts`
-- emits: assigned at import (see backlot.importer.byo), never the corpus's own
-- identifier served straight through -- Drive was the one document source with no served-id column
-- at all, so a client kept seeing the dataset's own identifier scheme instead of an opaque
-- Drive-shaped id. No probe, like gmail/notion/linear: `synth.gdrive_file_id` draws from a 192-bit
-- digest (see its own docstring), so a collision is vanishingly unlikely, and the PRIMARY KEY
-- turns one into a loud import failure instead of a silent shadow. A SEPARATE id space from the
-- folder id `synth.drive_folder_id` computes at serve time (every folder id starts "0A", every one
-- of these starts "1"), so the two can never collide.
CREATE TABLE IF NOT EXISTS gdrive_files (
    id TEXT PRIMARY KEY, folder TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    subtype TEXT, mime_type TEXT, parents TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER,
    -- title_fold is `drive_name_fold(title)`, so a `name contains` lookup can be a LIKE over
    -- exactly the text the evaluator compares. A DB built before the column has no row without
    -- it, it has no column at all: `missing_schema` names it at startup.
    trashed INTEGER, owner_display TEXT, title_fold TEXT
);
CREATE INDEX IF NOT EXISTS idx_gdrive_folder ON gdrive_files(folder);
DROP INDEX IF EXISTS idx_gdrive_served;

-- One row per sheet of a spreadsheet that STATES a real grid; a document whose cells are its
-- stored text has no rows here at all, and that absence is how the two are told apart.
--
-- A separate table rather than a JSON column on gdrive_files because every Drive listing reads
-- `SELECT * FROM gdrive_files` -- a grid column there would drag a JSON blob into every listing,
-- every files.get and every search hit, none of which serve a cell. One row per SHEET, with the
-- grid as JSON inside it, is the granularity every read wants: a whole sheet or a slice of one,
-- never a cell on its own.
--
-- `sheet_id` is what the Sheets API emits, assigned at import (see backlot.importer.byo) rather
-- than derived from the index at serve time. Measured on a real workbook: the sheet created with
-- the spreadsheet is 0 and every sheet added afterwards carries a large pseudo-random integer
-- (562149769, 1609058389, ...), so `sheet_id == sheet_index` is never a safe assumption. UNIQUE
-- per file because it is what a client addresses a sheet by -- two sharing one would leave the
-- loser unreachable -- and a collision here is a loud import failure instead of a silent shadow.
--
-- A cell in `grid` is a JSON scalar as a corpus states it, or after a served write the object
-- `gsheets.Cell` describes, so the type a corpus stated survives the round trip and
-- `valueRenderOption` has something to distinguish.
--
-- `properties` is the sheet's `SheetProperties` past its id, title and index -- its grid size,
-- `hidden`, `tabColor` and the rest -- as JSON, and NULL for a sheet a corpus stated, whose size
-- is then `gsheets.Sheet.rows`/`cols`. A served write states it, so a sheet keeps the size
-- a write gave it rather than one derived from how far its cells reach.
CREATE TABLE IF NOT EXISTS gdrive_sheets (
    file_id TEXT NOT NULL, sheet_index INTEGER NOT NULL,
    sheet_id INTEGER NOT NULL, title TEXT NOT NULL, grid TEXT NOT NULL, properties TEXT,
    PRIMARY KEY (file_id, sheet_index)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_gdrive_sheets_id ON gdrive_sheets(file_id, sheet_id);

-- A spreadsheet's own `SpreadsheetProperties` past its title (which is the Drive file's name):
-- `locale`, `timeZone`, `autoRecalc`, as JSON. No row is the defaults a new workbook has, which is
-- every spreadsheet a corpus states; a workbook created through the API states its own.
CREATE TABLE IF NOT EXISTS gdrive_spreadsheets (
    file_id TEXT PRIMARY KEY, properties TEXT NOT NULL
);

-- A document's stored tabs, each with its body, header, footer and footnotes (`backlot.gdocs`),
-- and how many `documents.batchUpdate` calls it has taken, which its `revisionId` is drawn from:
-- none for a corpus's. A written one also keeps the Drive `size` and `version` it serves from then
-- on (`gdrive_doc_written`).
CREATE TABLE IF NOT EXISTS gdrive_doc_bodies (
    file_id TEXT PRIMARY KEY, document TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER, version INTEGER
);

-- `path` names the file THIS row is (only kind='file' rows have one). `changed_paths` is the other
-- direction: a JSON list of the paths a PULL touched, so a corpus can state which files a pull
-- changed instead of leaving the router to pick deterministically. See backlot.routers.github's
-- changeset note. Comments stay OUTSIDE the parens: SQLite persists the statement verbatim, and a
-- trailing in-body comment makes a later `ALTER TABLE ... DROP COLUMN` fail to re-parse it.
-- The number the API reports, assigned at import (see backlot.importer.byo) rather than derived
-- at serve time: `synth.github_number`'s 90,000-value-per-repo space collides by the birthday
-- bound long before a real repo runs out of issues/PRs, and resolving a collision by MOVING the
-- loser to a fresh number leaves a number free to change whenever `--append` changes the set --
-- renumbering a link a client had already saved. A stored PRIMARY KEY cannot move.
--
-- Keyed on (repo, number) because a GitHub number is unique only within its repo (see
-- store.ID_COLUMNS). Uniqueness is enforced by the assignment itself -- resolve_github_numbers'
-- two-phase pass, where corpus-provided numbers claim their spelling first, corpus-wide, before
-- anything probes -- so a genuine collision essentially never reaches the key; if one did, the
-- deferred pass's own UPDATE raises IntegrityError there.
--
-- EVERY row carries a number, including `kind='file'`. A file's identity in the GitHub API is
-- (repo, path), not a number, and its number is never served: `github_by_number`'s caller, the
-- issue search and every listing already exclude `kind='file'` (see routers.github). But this
-- table holds two resources with different natural keys, and only one of them can be the PRIMARY
-- KEY -- so files draw a number from the same per-repo space rather than keeping the NULL that
-- left them unaddressable once `doc_id` was gone. Provided numbers on file rows are still
-- ignored, so a corpus's real issue numbers keep winning the claim.
CREATE TABLE IF NOT EXISTS github_items (
    repo TEXT NOT NULL, number INTEGER NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    kind TEXT, state TEXT, labels TEXT, assignees TEXT,
    merged_at TEXT, head_ref TEXT, base_ref TEXT, head_repo TEXT, reviews TEXT, reactions TEXT,
    created_ts INTEGER NOT NULL, updated_ts INTEGER,
    closed_ts INTEGER, closed_by TEXT, merged_by TEXT, milestone TEXT, requested_reviewers TEXT,
    owner_display TEXT, path TEXT, changed_paths TEXT, ref TEXT,
    PRIMARY KEY (repo, number)
);
-- No `idx_github_repo`: the PRIMARY KEY leads with `repo`, so a per-repo scan already seeks.
DROP INDEX IF EXISTS idx_github_repo;
-- A file is addressed by (repo, path) even though it is keyed by (repo, number) — this is the
-- index that lookup rides, and it is what makes the number a purely internal handle for a file.
CREATE INDEX IF NOT EXISTS idx_github_repo_path ON github_items(repo, path);
-- Several rows MAY state one (repo, path): they are that file's snapshots, and each is a document
-- in its own right with its own ACL. What must be unique is (repo, path, snapshot) — otherwise two
-- documents are the same file at the same moment and no order makes one of them the served one.
--
-- COALESCE, not a plain (repo, path, ref): SQLite treats NULLs in a UNIQUE index as DISTINCT, so a
-- three-column index over a nullable `ref` enforces nothing for exactly the rows that omit it —
-- which is every row in a corpus that does not use refs. `created_ts` is the fallback because it is
-- NOT NULL on every row and is stable across re-imports (the importer fills it from the corpus, or
-- from synth.epoch of the dataset id), so it makes the key total without asking a corpus for a
-- field it may have no use for. The cost is that with `ref` omitted a file's identity is
-- time-dependent: re-importing the same content under a NEW `created` adds a snapshot rather than
-- replacing one, which is the same "no update path" the stated ids already have.
CREATE UNIQUE INDEX IF NOT EXISTS idx_github_file_snapshot
    ON github_items(repo, path, COALESCE(ref, created_ts)) WHERE kind = 'file';
-- Superseded: the assignment pass reads (repo, number, kind), which the PRIMARY KEY's own index
-- covers apart from `kind`. Dropped EXPLICITLY, since `IF NOT EXISTS` matches only on name.
DROP INDEX IF EXISTS idx_github_doc_number;
DROP INDEX IF EXISTS idx_github_served;

-- The key the API reports, whole, and the row's PRIMARY KEY. Assigned at import (see
-- backlot.importer.byo's resolve_jira_keys) rather than composed at serve time from a stored
-- suffix plus the project's prefix: that round trip is what let routers.atlassian's
-- `_jira_container_for_key` -- whose three-way tolerance is a deliberate affordance for the JQL
-- project TOKEN -- leak into the ISSUE-KEY namespace, `payments-7` resolving. `WHERE key = ?` has
-- no seam for it to enter.
--
-- The key is GLOBAL, not per project -- a real Jira key is unique across a site. That also closes
-- a residual a per-project index could not: a project with no provided keys is never registered
-- in `jira_prefix_holders`, so its SYNTHESIZED prefix could equal another project's provided one
-- (or another keyless project's own), and two documents in different projects would then serve the
-- identical key while a (project, suffix) index stayed perfectly satisfied. Now that is an import
-- error, which is what it always should have been.
--
-- `parent_id` holds the PARENT'S KEY, the same value this table is keyed on -- a subtask points at
-- a served id, never at a dataset identifier. It keeps the generic name because
-- :func:`children` reads it uniformly across jira, confluence and notion.
-- numeric_id is assigned after keys settle at import: NULL only in that transaction.
-- TEXT keeps leading zeroes distinct at lookup; UNIQUE prevents two issues sharing an id.
CREATE TABLE IF NOT EXISTS jira_issues (
    key TEXT PRIMARY KEY, project TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    status TEXT, issuetype TEXT, priority TEXT, labels TEXT, components TEXT,
    issuelinks TEXT, parent_id TEXT, changelog TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER,
    assignee_email TEXT, reporter_email TEXT, resolution TEXT, resolution_ts INTEGER,
    duedate TEXT, fix_versions TEXT, owner_display TEXT, numeric_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_jira_project ON jira_issues(project);
CREATE INDEX IF NOT EXISTS idx_jira_parent ON jira_issues(parent_id);
-- Both superseded by the PRIMARY KEY. Dropped EXPLICITLY: `IF NOT EXISTS` matches on NAME, so
-- neither would ever be removed from an already-built DB.
DROP INDEX IF EXISTS idx_jira_doc_key;
DROP INDEX IF EXISTS idx_jira_served;

-- `id` is what the API reports, assigned at import (see backlot.importer.byo) rather than hashed
-- at serve time: a hash into `synth.confluence_id`'s 9,000,000 values collides by the birthday
-- bound, and a collision resolved last-writer-wins makes a page unreachable by its own id.
-- Uniqueness is enforced by the assignment itself --
-- _assign_confluence_id's in-run memo plus seed_tracker_ids' cross-run preload, both probed
-- against every id already taken -- so a genuine collision essentially never reaches the PRIMARY
-- KEY; if one did, the insert raises there rather than resolving silently.
-- `parent_id` holds the parent page's `id`, the same served value.
--
-- `INT`, not `INTEGER`, and that spelling is load-bearing: a column declared exactly `INTEGER`
-- and made the PRIMARY KEY becomes an alias for the rowid, and SQLite then AUTO-ASSIGNS a value
-- when one is inserted as NULL -- silently inventing an id for a page whose assignment pass
-- failed to give it one, which is precisely the quiet-shadow failure this whole change exists to
-- remove. `INT` has identical integer affinity (`typeof()` still reports "integer") but is not a
-- rowid alias, so a NULL raises NOT NULL instead.
CREATE TABLE IF NOT EXISTS confluence_pages (
    id INT NOT NULL, space TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    subtype TEXT, parent_id INT, labels TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER,
    version_number INTEGER, version_message TEXT, minor_edit INTEGER,
    owner_display TEXT,
    PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_confluence_space ON confluence_pages(space);
CREATE INDEX IF NOT EXISTS idx_confluence_parent ON confluence_pages(parent_id);
DROP INDEX IF EXISTS idx_confluence_served;

-- ── per-service comment tables (only services whose API exposes comments) ──
-- The parent reference is the ISSUE'S KEY -- the served id its own table is keyed on -- and it is
-- spelled the way that table spells it. A child row points at a served id; naming the column
-- after the parent's own is what keeps a comment and its issue in one namespace rather than two.
CREATE TABLE IF NOT EXISTS jira_comments (
    id TEXT PRIMARY KEY, key TEXT NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT
);
CREATE INDEX IF NOT EXISTS idx_jira_comments_doc ON jira_comments(key);

CREATE TABLE IF NOT EXISTS confluence_comments (
    id TEXT PRIMARY KEY, page_id INT NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT
);
CREATE INDEX IF NOT EXISTS idx_confluence_comments_doc ON confluence_comments(page_id);

-- Two resources real GitHub keeps apart, discriminated by `path`: a row WITH one is a
-- line-anchored review comment (/pulls/{n}/comments), one without is a conversation comment
-- (/issues/{n}/comments). `line` may be NULL for a file-level review comment, as on real GitHub;
-- `diff_hunk` is optional and derived from the file's snapshot when the corpus omits it.
-- `id` is the id the API reports, assigned at import (see backlot.importer.byo) rather than hashed
-- at serve time: a comment's own `url` resolves through it, and a hash into any fixed range
-- collides by the birthday bound long before a real corpus runs out of comments — two comments
-- sharing one id means one comment's url returns the other's body.
--
-- ONE column, not the corpus's own comment identifier plus a served one. The pair existed so
-- the assignment could key its memo on the value the corpus wrote; that value is an INPUT — it
-- seeds `synth.github_comment_id` and is then discarded — so keeping a column for it stored the
-- dataset's identifier scheme for no one to read. Uniqueness is enforced by the assignment itself
-- (_assign_github_comment_id's in-run taken-set, probed against every id already taken), so a
-- genuine collision essentially never reaches the PRIMARY KEY; if one did, the insert raises there
-- rather than resolving silently.
CREATE TABLE IF NOT EXISTS github_comments (
    id INT NOT NULL, repo TEXT NOT NULL, number INTEGER NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT,
    path TEXT, line INTEGER, diff_hunk TEXT,
    PRIMARY KEY (id)
);
CREATE INDEX IF NOT EXISTS idx_github_comments_doc ON github_comments(repo, number, seq);
DROP INDEX IF EXISTS idx_github_comments_served;

CREATE TABLE IF NOT EXISTS notion_comments (
    id TEXT PRIMARY KEY, page_id TEXT NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT
);
CREATE INDEX IF NOT EXISTS idx_notion_comments_doc ON notion_comments(page_id);

-- ── Notion: pages + databases share one table (subtype), rows are pages parented to a database ──
-- `id` is the page/database id (synth.notion_id) the API reports, assigned at import (see
-- backlot.importer.byo) rather than derived by hashing at serve time. `data_source_id` is the
-- 2025-09-03 API's data-source (query target) id for a DATABASE (synth.notion_data_source_id) --
-- real Notion has no such id for a page, so it is populated only when subtype='database' and
-- stays NULL elsewhere, which a UNIQUE index treats as no claim rather than a collision (SQLite
-- allows any number of NULLs under UNIQUE). Neither is probed the way confluence's is: both draw
-- from synth._uuid_from's full digest space, not a bounded range, so a collision is vanishingly
-- unlikely -- and one raises on the PRIMARY KEY (or on idx_notion_ds) rather than silently
-- replacing the row that held the value.
-- `parent_id` holds the parent page's or database's `id`, the same served value.
CREATE TABLE IF NOT EXISTS notion_pages (
    id TEXT PRIMARY KEY, teamspace TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    subtype TEXT, parent_id TEXT, properties TEXT, icon TEXT, cover TEXT,
    created_ts INTEGER NOT NULL, updated_ts INTEGER,
    data_source_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_notion_teamspace ON notion_pages(teamspace);
CREATE INDEX IF NOT EXISTS idx_notion_parent ON notion_pages(parent_id);
DROP INDEX IF EXISTS idx_notion_served;
CREATE UNIQUE INDEX IF NOT EXISTS idx_notion_ds ON notion_pages(data_source_id);
DROP INDEX IF EXISTS idx_notion_served_ds;

-- ── S3: objects live in buckets (flat key namespace); no comments ──
-- (bucket, key) IS an object's address in S3, so it is the PRIMARY KEY. It was already the
-- only way in — `s3_by_bucket_key` is the one reader — but as a plain index nothing stopped two
-- rows from sharing an address, and which of them a caller got then depended on that caller's own
-- ACL grants (see s3_by_bucket_key's docstring for how far that went). A duplicate address is now
-- an import error. The pair is required rather than cautious: the same key in two buckets is
-- ordinary S3, so `key` alone could never have been unique.
CREATE TABLE IF NOT EXISTS s3_objects (
    bucket TEXT NOT NULL, key TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    subtype TEXT, content_type TEXT, size INTEGER,
    created_ts INTEGER NOT NULL, updated_ts INTEGER,
    PRIMARY KEY (bucket, key)
);
-- Both superseded by the PRIMARY KEY, whose implicit index IS (bucket, key) — the prefix range
-- scan and the per-bucket seek both ride it. Dropped EXPLICITLY, since `IF NOT EXISTS` matches
-- only on name.
DROP INDEX IF EXISTS idx_s3_bucket;
DROP INDEX IF EXISTS idx_s3_key;

-- ── HubSpot: ONE polymorphic table, because the CRM API is polymorphic ──
-- `{objectType}` is a path variable and custom object types exist, so a table per type would make
-- each new type a migration and break table()'s one-table-per-source contract. Typed properties live
-- in a JSON column because a search filter may name any property (-> json_extract).
-- `id` is what the API reports, assigned at import (see backlot.importer.byo) rather than hashed
-- at serve time: `synth.hubspot_record_id`'s space is 9,000,000,000 values -- wide enough to look
-- safe, but a corpus this project actually generates (500k documents) still collides ~16 times by
-- the birthday bound, and a collision resolved last-writer-wins makes a record unreachable at its
-- own id. Uniqueness is enforced by the assignment itself --
-- _assign_hubspot_id's in-run memo plus seed_tracker_ids' cross-run preload, both probed against
-- every id already taken, the same shape confluence's follows -- so a genuine collision
-- essentially never reaches the PRIMARY KEY; if one did, the insert raises there.
CREATE TABLE IF NOT EXISTS hubspot_objects (
    id TEXT PRIMARY KEY, object_type TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    properties TEXT, archived INTEGER, created_ts INTEGER NOT NULL, updated_ts INTEGER,
    owner_display TEXT
);
-- (object_type, id), not object_type alone: every read is "one type, ordered by id", so carrying
-- the ordering column makes a page a range seek instead of a temp-b-tree re-sort.
CREATE INDEX IF NOT EXISTS idx_hubspot_type_doc ON hubspot_objects(object_type, id);
DROP INDEX IF EXISTS idx_hubspot_served;

-- Associations are bidirectional in real HubSpot, with a distinct type id per direction, so a row
-- is stored per direction and a lookup stays a plain (from_id, to_type) index match. Both ends
-- name a record by its SERVED id, which is also what the v4 payload's `toObjectId` reports —
-- so that field is read straight off this row rather than re-derived from anything.
CREATE TABLE IF NOT EXISTS hubspot_associations (
    from_id TEXT NOT NULL, from_type TEXT NOT NULL,
    to_id TEXT NOT NULL, to_type TEXT NOT NULL,
    assoc_category TEXT, assoc_type_id INTEGER NOT NULL, label TEXT,
    PRIMARY KEY (from_id, to_id, assoc_type_id)
);
CREATE INDEX IF NOT EXISTS idx_hubspot_assoc_from ON hubspot_associations(from_id, to_type);

-- A static list is its object type and the name the corpus gives it; its served id is assigned by
-- `routers.hubspot`. `record_id` is the member's served id, as an association names its target.
CREATE TABLE IF NOT EXISTS hubspot_list_members (
    object_type TEXT NOT NULL, list_name TEXT NOT NULL, record_id TEXT NOT NULL,
    PRIMARY KEY (object_type, list_name, record_id)
);

-- ── Linear: issues + their comments. Columns keep LINEAR's vocabulary, not Jira's (`state` not
-- status, `estimate` not story points, `branch_name`), so the payload cannot drift toward the wrong
-- vendor's model. `priority` is Linear's own 0-4 integer (0 none, 1 urgent … 4 low), not the corpus's
-- "P1"; `priorityLabel` is derived from it at serve time.
CREATE TABLE IF NOT EXISTS linear_issues (
    id TEXT PRIMARY KEY, team TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    identifier TEXT, state TEXT, priority INTEGER, estimate INTEGER, labels TEXT,
    project TEXT, cycle TEXT, branch_name TEXT, due_date TEXT,
    created_ts INTEGER NOT NULL, updated_ts INTEGER,
    archived_ts INTEGER, auto_archived_ts INTEGER, auto_closed_ts INTEGER,
    canceled_ts INTEGER, completed_ts INTEGER, started_ts INTEGER,
    assignee_email TEXT, assignee_display TEXT, owner_display TEXT,
    -- The parent's identifier as the corpus wrote it, plus the issue `id` it RESOLVED to at import.
    -- Both, because identifiers are NOT required to be unique (measured: one key is the identifier
    -- of 107 issues), so a serve-time join on `identifier` would invent edges. Resolving once —
    -- first match by `id`, the rule linear_issue_by_identifier applies — makes Issue.parent and
    -- Issue.children exact inverses.
    parent_key TEXT, parent_id TEXT,
    -- Release name as the corpus writes it (`runtime-1.19`); served as `Issue.releases`.
    release TEXT
);
-- (team, id): the Relay connection pages one team ordered by id, so carrying the ordering
-- column makes a page a range seek rather than a re-sort of the whole team.
CREATE INDEX IF NOT EXISTS idx_linear_team_doc ON linear_issues(team, id);
-- The ORDER BY is always TOTAL (sort key + id), so an index on the sort key alone does not
-- satisfy it — SQLite falls back to a temp b-tree over the whole table for every page. These carry
-- the tiebreak, so the ORDER BY is read straight off the index.
CREATE INDEX IF NOT EXISTS idx_linear_created_doc ON linear_issues(created_ts, id);
CREATE INDEX IF NOT EXISTS idx_linear_team_created ON linear_issues(team, created_ts, id);
-- `orderBy: updatedAt` sorts on the same COALESCE the field is served with, so the index has to
-- be on the expression, not the bare column.
CREATE INDEX IF NOT EXISTS idx_linear_updated_doc
    ON linear_issues(COALESCE(updated_ts, created_ts), id);
-- Superseded by idx_linear_created_doc (which has it as a prefix). Dropped EXPLICITLY: `CREATE INDEX
-- IF NOT EXISTS` matches on NAME, so it would never replace this on an already-built DB.
DROP INDEX IF EXISTS idx_linear_created_ts;
CREATE INDEX IF NOT EXISTS idx_linear_state ON linear_issues(state);
-- The by-id roots probe "can this caller see any issue carrying X" (linear_entity_has_visible), so
-- these are indexed to seek rather than scan until the first readable row. Labels get no index (JSON
-- column; json_each cannot be indexed) — only a MISS pays a full scan, and a miss is exactly the
-- enumeration attempt.
CREATE INDEX IF NOT EXISTS idx_linear_project ON linear_issues(project);
CREATE INDEX IF NOT EXISTS idx_linear_assignee ON linear_issues(assignee_email);
CREATE INDEX IF NOT EXISTS idx_linear_author ON linear_issues(author_email);
-- A cycle is visible with its team, so no probe seeks by cycle.
DROP INDEX IF EXISTS idx_linear_cycle;
-- `Issue.children` is "every issue whose parent_id is me" — an indexed equality, not a join
-- on the non-unique identifier text.
CREATE INDEX IF NOT EXISTS idx_linear_parent_doc ON linear_issues(parent_id);
CREATE INDEX IF NOT EXISTS idx_linear_release ON linear_issues(release);
-- `issue(id: "ENG-123")` resolves an identifier straight to its row; identifiers are NOT unique
-- (5,055 of them repeat in one real corpus), so this is a lookup index, never a unique constraint.
CREATE INDEX IF NOT EXISTS idx_linear_identifier ON linear_issues(identifier);
-- COVERING index for the importer's parent-resolution pass (backlot.importer.byo, `parent_key` ->
-- `parent_id`), which reads (id, identifier) for every issue that provides one. Without it each
-- wide row is fetched from a scattered page and the scan dominates that pass; as an index-only
-- scan it is negligible.
CREATE INDEX IF NOT EXISTS idx_linear_doc_ident ON linear_issues(id, identifier);
-- `id` is the UUID the API reports (`synth.linear_id`), assigned at import (see
-- backlot.importer.byo) rather than hashed at serve time, so a get-by-id is a PRIMARY KEY lookup.
-- Kept distinct from `identifier` on purpose:
-- identifiers are NOT unique (see idx_linear_identifier above), so they stay a lookup index, never
-- a candidate for this column or this constraint (see ID_SEED's comment on why `identifier` is
-- excluded). No probe, like gmail's: `synth.linear_id` draws from `_uuid_from`'s full digest
-- space, not a bounded range, so a collision is vanishingly unlikely -- and one raises on the
-- PRIMARY KEY rather than silently replacing the issue already holding that value.
DROP INDEX IF EXISTS idx_linear_served;

CREATE TABLE IF NOT EXISTS linear_comments (
    id TEXT PRIMARY KEY, issue_id TEXT NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT
);
CREATE INDEX IF NOT EXISTS idx_linear_comments_doc ON linear_comments(issue_id, seq);
-- `Query.comments` pages the whole corpus ordered by time; without this the ORDER BY
-- re-sorts every comment in a temp b-tree on every page (165k of them at the scale measured).
CREATE INDEX IF NOT EXISTS idx_linear_comments_ts ON linear_comments(created_ts, id);

-- Linear's IssueRelation, `type` in (blocks | duplicate | related). ONE row per relation, not per
-- direction: Issue.relations and Issue.inverseRelations are the two ends of the same row.
-- `to_id` is resolved at import, so a dangling key never becomes a relation. Both ends name an
-- issue by its served `id`.
CREATE TABLE IF NOT EXISTS linear_relations (
    id TEXT PRIMARY KEY, from_id TEXT NOT NULL, to_id TEXT NOT NULL,
    type TEXT NOT NULL, created_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_linear_rel_from ON linear_relations(from_id);
CREATE INDEX IF NOT EXISTS idx_linear_rel_to ON linear_relations(to_id);

-- Linear's model for any external link on an issue (a corpus's `links` and `attachments` alike).
-- `title` is non-null in Linear, so a bare URL gets one derived from its last path segment.
CREATE TABLE IF NOT EXISTS linear_attachments (
    id TEXT PRIMARY KEY, issue_id TEXT NOT NULL, seq INTEGER NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, subtitle TEXT, source_type TEXT,
    created_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_linear_attach_doc ON linear_attachments(issue_id, seq);

-- One root document per meeting plus its ordered sentences below. `content` is the sentences
-- concatenated (synth.fireflies_transcript_text) so search and any RAG consumer see one document; it
-- is an EXACT inverse of fireflies_sentences, not a second copy that can drift. `author_email` is the
-- HOST (the API's `host_email`); `organizer_email` is separate because the real API exposes both and
-- they legitimately differ, and is NULL when they coincide.
-- `id` is the API-facing transcript id: `synth.fireflies_id` seeded on the incoming record's own
-- identifier when the corpus is silent, but a BYO record may still provide its own value
-- (its schema-declared `transcript_id`) -- `transcript(id:)` looks a meeting up by it, so a
-- duplicate (whichever source it came from) would leave one transcript unreachable at its own id.
-- As the PRIMARY KEY it fails the import loudly instead, and it cannot be NULL: nothing else on
-- the row identifies a transcript.
-- The corpus's own meeting id is kept as `calendar_id`, where a real transcript carries it.
CREATE TABLE IF NOT EXISTS fireflies_transcripts (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, author_email TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL,
    calendar_id TEXT, calendar_type TEXT,
    organizer_email TEXT, duration REAL,
    created_ts INTEGER NOT NULL,
    -- JSON: the API's nested objects, stored whole because that is the shape served.
    summary TEXT, analytics TEXT, participants TEXT, meeting_attendees TEXT,
    audio_url TEXT, video_url TEXT, transcript_url TEXT, meeting_link TEXT,
    owner_display TEXT
);
CREATE INDEX IF NOT EXISTS idx_fireflies_channel ON fireflies_transcripts(channel);
-- `transcripts(fromDate:/toDate:)` is a date range and the default order is newest-first, so the
-- ordering column carries its `id` tiebreak (same lesson as idx_linear_created_doc).
CREATE INDEX IF NOT EXISTS idx_fireflies_created_doc
    ON fireflies_transcripts(created_ts, id);
CREATE INDEX IF NOT EXISTS idx_fireflies_channel_created
    ON fireflies_transcripts(channel, created_ts, id);
-- Superseded by the PRIMARY KEY, which IS the transcript id now.
DROP INDEX IF EXISTS idx_fireflies_transcript_id;
-- `transcripts(host_email:)` / `organizers:` filter on these directly.
CREATE INDEX IF NOT EXISTS idx_fireflies_host ON fireflies_transcripts(author_email);

-- The transcript's sentences. Carries the shared child-row contract that doc_comments reads, so it
-- fits the COMMENT_TABLE slot, plus the per-sentence fields the API serves. `body` IS the sentence
-- text; `author_email` is the speaker resolved to an identity, NULL for an anonymous label
-- ("Speaker 3") which both the corpus and the real API leave unattributed.
CREATE TABLE IF NOT EXISTS fireflies_sentences (
    id TEXT PRIMARY KEY, transcript_id TEXT NOT NULL, seq INTEGER NOT NULL,
    author_email TEXT, body TEXT NOT NULL, created_ts INTEGER NOT NULL, reactions TEXT,
    speaker_name TEXT, speaker_id INTEGER, start_time REAL, end_time REAL
);
CREATE INDEX IF NOT EXISTS idx_fireflies_sentences_doc ON fireflies_sentences(transcript_id, seq);

-- ── shared relationship tables (keyed by names — ACL grants live in the per-source tables
-- ── appended below instead, since a served id is unique only within a source) ──
-- ── per-service grouping tables (name of the grouping unit + its owning ACL group) ──
CREATE TABLE IF NOT EXISTS slack_channels    (channel TEXT PRIMARY KEY, group_id TEXT);
CREATE TABLE IF NOT EXISTS msteams_channels  (channel TEXT PRIMARY KEY, group_id TEXT);
CREATE TABLE IF NOT EXISTS gmail_mailboxes   (mailbox TEXT PRIMARY KEY, group_id TEXT);
CREATE TABLE IF NOT EXISTS gdrive_folders    (folder  TEXT PRIMARY KEY, group_id TEXT);
-- `default_branch`, `branches` and `tags` are the repo's own refs, stated by a
-- `subtype: "repo"` record. Container-level facts on the container's own row, for the same reason
-- `jira_projects.key` and `linear_teams.served_key` are: one row per repo, and no document owns
-- them. NULL is "the corpus did not say", which is not the same as an empty list — an unstated
-- branch set is inferred from the repo's pulls, a stated empty one is a repo with no branches.
CREATE TABLE IF NOT EXISTS github_repos (
    repo TEXT PRIMARY KEY, group_id TEXT,
    default_branch TEXT, branches TEXT, tags TEXT
);
-- `key` is the project's own key (`PAY`) -- the prefix every one of its issue keys carries, which
-- real Jira guarantees IS the project's key. A container-level fact, one row per project, so it
-- belongs on the container's own row for the same reason `linear_teams.served_key` does.
CREATE TABLE IF NOT EXISTS jira_projects (
    project TEXT PRIMARY KEY, key TEXT, group_id TEXT, served_id INTEGER NOT NULL UNIQUE
);
-- A project key is unique across a Jira site, the same rule idx_jira_served enforces for the full
-- issue key. Two projects claiming one prefix is an import error, not a last-writer-wins race.
CREATE UNIQUE INDEX IF NOT EXISTS idx_jira_projects_key ON jira_projects(key);
CREATE TABLE IF NOT EXISTS confluence_spaces (
    space TEXT PRIMARY KEY, group_id TEXT, served_id INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS notion_teamspaces (teamspace TEXT PRIMARY KEY, group_id TEXT);
CREATE TABLE IF NOT EXISTS s3_buckets        (bucket  TEXT PRIMARY KEY, group_id TEXT);
CREATE TABLE IF NOT EXISTS hubspot_object_types (object_type TEXT PRIMARY KEY, group_id TEXT);
-- `served_id` (`synth.linear_team_id`, a UUID) and `served_key` (`synth.linear_team_key`, "ENG")
-- are the OTHER two spellings real `team(id:)` accepts, alongside this table's own primary key
-- (the raw container name -- a Backlot affordance, see resolve_team's docstring). Both are written
-- unconditionally at import (backlot.importer.byo's write_containers). `served_key` carries NO
-- unique index:
-- `linear_team_key` is not injective -- two containers can reduce to one key -- so a lookup
-- breaks the tie by team NAME order instead (see linear_team_by_served_key).
CREATE TABLE IF NOT EXISTS linear_teams (
    team TEXT PRIMARY KEY, group_id TEXT, served_id TEXT, served_key TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_linear_teams_served ON linear_teams(served_id);
CREATE INDEX IF NOT EXISTS idx_linear_teams_served_key ON linear_teams(served_key);
CREATE TABLE IF NOT EXISTS fireflies_channels (channel TEXT PRIMARY KEY, group_id TEXT);

-- Linear's by-id roots (`project(id:)`, `workflowState(id:)`, `issueLabel(id:)`, `cycle(id:)`,
-- `user(id:)`, `release(id:)`) resolve an entity that has no table of its own: it exists only as a
-- column VALUE on some issue. `@linear/sdk` reaches them lazily (`await issue.state` fires a fresh
-- `workflowState(id:)`) and the ids are one-way hashes of a name, so serving one means reversing
-- the hash. This table holds that reversal, written once at import (backlot.importer.byo's
-- `write_linear_entities`) rather than rebuilt per boot.
--
-- ONE table, not six, because these are not six kinds of thing: each row is a distinct value of one
-- issue column, and they share a shape and a single access pattern (`kind` + id -> the value). The
-- code already dispatched on `kind` before the table existed -- see `_LINEAR_ENTITY_PREDICATES` and
-- `linear_entity_has_visible`, which decide VISIBILITY by the same key. Six near-identical DDL
-- blocks would be six places to drift apart, the argument the `<source>_acl` tables' generated DDL
-- already makes.
--
-- `team` is set only for the two entities Linear scopes to one (a workflow state and a cycle);
-- `display` only for a user, whose value is the (email, display name) pair the resolver serves.
-- Which columns make up a kind's value is declared in :data:`LINEAR_ENTITY_VALUE`, so the reader
-- returns exactly the shape the resolver expects rather than a row for it to unpack.
CREATE TABLE IF NOT EXISTS linear_entities (
    kind TEXT NOT NULL, served_id TEXT NOT NULL, team TEXT, name TEXT, display TEXT,
    PRIMARY KEY (kind, served_id)
);

CREATE TABLE IF NOT EXISTS principals (
    id TEXT PRIMARY KEY, type TEXT NOT NULL, display_name TEXT, email TEXT
);

-- Fireflies' own per-user id (`synth.fireflies_user_id`, a one-way hash of the address) needs a
-- row to live on, but `principals` also holds org/group rows the id is meaningless for (only
-- `type = 'user'` rows have a Fireflies account -- see list_users), and vendor concerns stay off
-- the deliberately central roster. A dedicated table sidesteps both:
-- every row here IS a user, written unconditionally (backlot.importer.byo), so there is no NULL
-- branch and no column that stays empty for every non-user principal.
CREATE TABLE IF NOT EXISTS fireflies_users (
    email TEXT PRIMARY KEY REFERENCES principals(id), served_id TEXT NOT NULL
);
-- `synth.fireflies_user_id` is a ULID, 80 of whose bits vary -- the raw seed is stored as-is and a
-- collision (vanishingly unlikely at any real scale) fails the import loudly through this index
-- rather than resolving silently.
CREATE UNIQUE INDEX IF NOT EXISTS idx_fireflies_user_served ON fireflies_users(served_id);

CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL, user_id TEXT NOT NULL, PRIMARY KEY (group_id, user_id)
);

-- A roster entry's `deactivated: true` (backlot.importer.byo.load_roster — see its docstring for
-- the vendor shape this drives), so it lives beside `fireflies_users` rather than widening the
-- central `principals` row every other vendor reads. A derived roster (no `--roster`) never
-- inserts here: there is no `deactivated:` key to read.
CREATE TABLE IF NOT EXISTS slack_deactivated_users (
    email TEXT PRIMARY KEY REFERENCES principals(id)
);

-- Build-time facts that cannot be recomputed from the rows. `source_documents` is the count of
-- documents the corpus OFFERED, which differs from COUNT(*) because faithful parsing promotes
-- structure inside a document to first-class rows (one Slack transcript -> many messages).
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# One ACL table per source, appended rather than written out eleven times: they differ only in the
# name and in which columns identify the document, and a hand-written block per source is eleven
# places for them to drift apart.
#
# A grant names its document by that source's OWN served id (:data:`ID_COLUMNS`) -- the same
# columns, in the same order, that the document table is keyed on -- so an ACL row and the row it
# governs can never be addressed two different ways. For the three sources whose id is a pair that
# means a two-column grant, which is why the DDL is generated from the registry rather than
# assuming one `doc_id` column.
SCHEMA += "".join(
    f"\nCREATE TABLE IF NOT EXISTS {t} (\n"
    + "".join(f"    {c} {id_column_type(src, c)} NOT NULL,\n" for c in ID_COLUMNS[src])
    + "    principal_type TEXT NOT NULL,\n"
    "    principal_id TEXT NOT NULL REFERENCES principals(id),\n"
    f"    PRIMARY KEY ({', '.join(ID_COLUMNS[src])}, principal_type, principal_id)\n"
    ");\n"
    f"CREATE INDEX IF NOT EXISTS idx_{t}_pid ON {t}(principal_id);\n"
    for src, t in ACL_TABLE.items()
)


_SCHEMA_CONSTRAINTS = frozenset({"PRIMARY", "UNIQUE", "FOREIGN", "CHECK", "CONSTRAINT"})


def schema_columns() -> dict[str, list[str]]:
    """Every table :data:`SCHEMA` declares, with its columns in declaration order — read off the
    DDL text, so this build's expectation and the DDL cannot drift apart."""
    # Comments first: a `--` line inside a body may hold parentheses or commas.
    text = "\n".join(line.split("--", 1)[0] for line in SCHEMA.splitlines())
    out: dict[str, list[str]] = {}
    for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\(", text):
        name, depth, start = m.group(1), 1, m.end()
        entries, seg = [], start
        for i in range(start, len(text)):
            ch = text[i]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    entries.append(text[seg:i])
                    break
            elif ch == "," and depth == 1:
                entries.append(text[seg:i])
                seg = i + 1
        columns = []
        for entry in entries:
            words = entry.split()
            if words and words[0].upper() not in _SCHEMA_CONSTRAINTS:
                columns.append(words[0])
        out.setdefault(name, columns)
    return out


def missing_schema(conn: sqlite3.Connection) -> list[str]:
    """Tables and columns this build's :data:`SCHEMA` declares that the open DB does not have --
    a table by its name, a column as ``table.column``.

    A DB is built by ``backlot import`` and served READ-ONLY, so the ``CREATE TABLE IF NOT
    EXISTS`` above never runs against one that predates a table, and never adds a column to a
    table it already finds. Without this the first read that touches the new table or column
    raises a bare ``OperationalError`` per request; the server calls it once at startup instead
    and says which and what to do. There is no migration here on purpose -- a corpus is
    re-imported, not upgraded in place -- so naming the gap IS the remedy."""
    have = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    gaps = []
    for table, columns in schema_columns().items():
        if table not in have:
            gaps.append(table)
            continue
        present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        gaps.extend(f"{table}.{c}" for c in columns if c not in present)
    return gaps


def connect_rw(path: Path, *, busy_ms: int = 60_000) -> sqlite3.Connection:
    path = Path(path)  # accept a str path too
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # Wait for a lock rather than erroring, so an in-place rebuild (build_fts) against a DB the
    # live server is reading rides through the reader's lock instead of a spurious "locked".
    if busy_ms:
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    # The whole script as one transaction. Outside one, each of its statements, over a hundred on a
    # fresh file, commits by itself, and a commit waits for the disk to make its writes durable: a
    # 4 KiB write and fsync, 60 tries on each of ten windows-latest runners, 2026-11-06, took 3.9 to
    # 7.5 ms at the median on the temp disk, where `serve()` imports its corpus, and 0.2 to 0.6 ms
    # on the workspace disk.
    conn.executescript(f"BEGIN;\n{SCHEMA}\nCOMMIT;")
    return conn


def write_meta(conn: sqlite3.Connection, key: str, value) -> None:
    """Persist a build-time fact. Values are stored as TEXT; the caller casts on read.

    Commits the entire pending transaction on the connection, not just the meta row.
    Matches the contract of build_fts and fts_add_docs, which also commit.
    """
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))
    conn.commit()


def read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """A build-time fact, or None when this import did not write that key."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def connect_ro(
    path: Path, *, mmap_mb: int = 0, cache_mb: int = 0, temp_memory: bool = False, busy_ms: int = 0
) -> sqlite3.Connection:
    """Open a read-only connection. The tuning knobs default to off, so tests and small corpora are
    unaffected; the serving path passes config values to keep the big DB warm.

    ``mmap_mb`` memory-maps the DB (the main lever against cold reads; set >= DB size to map it
    fully), ``cache_mb`` sizes SQLite's page cache, ``temp_memory`` keeps sorts in RAM (helps FTS
    ``ORDER BY rank``), and ``busy_ms`` waits for a lock instead of erroring — so a read rides
    through an out-of-band writer's commit (an in-place ``build_fts``) rather than 500ing.
    """
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if busy_ms:
        conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    if cache_mb:
        conn.execute(f"PRAGMA cache_size=-{cache_mb * 1024}")  # negative => KiB, not pages
    if temp_memory:
        conn.execute("PRAGMA temp_store=MEMORY")
    if mmap_mb:
        conn.execute(f"PRAGMA mmap_size={mmap_mb * 1024 * 1024}")
    return conn


def jcol(row: sqlite3.Row, key: str, default=None):
    """Parse a JSON-valued column; returns ``default`` (or []) if empty/invalid."""
    default = [] if default is None else default
    if key not in row.keys() or not row[key]:
        return default
    try:
        return json.loads(row[key])
    except (ValueError, TypeError):
        return default


# --- ACL-aware document queries -------------------------------------------------


def _like_escape(needle: str | None) -> str:
    """Neutralize LIKE wildcards in a user-supplied needle so they match literally. Use with
    ``LIKE ? ESCAPE '\\'``; without it a search for ``100%`` matches everything."""
    return (needle or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _acl_clause(
    source_type: str,
    tbl: str | None = None,
    visible_ids: set[str] | None = None,
    cols: tuple[str, ...] | None = None,
) -> tuple[str, list]:
    """``cols`` names the columns in the CALLER'S table that hold the document whose ACL decides
    visibility. It defaults to the source's own :func:`id_columns` — the row is normally its own
    subject — and is passed explicitly only when the subject is a different row, as for a HubSpot
    association, where it is the *target* (``to_id``), since the target is the record whose
    existence the response would reveal. It is positional against ``ID_COLUMNS``, so the n-th
    column here is matched to the n-th column of the ACL table.

    ``source_type`` selects the ACL table. Per source because a served id is per source: one table
    keyed corpus-wide let two documents that merely share an id share their grants.

    ``tbl`` is the SQL name the caller's query knows the doc table by. It defaults to
    ``table(source_type)`` — most callers query that table under its own name and would
    otherwise restate it. Pass it explicitly only for a SQL alias (``"i"``, ``"a"``, ``"b"``,
    ``"t"``, ``"s"`` — see linear_relation_by_id for why the subquery avoids colliding with one)
    or for a genuinely different real table, e.g. ``hubspot_associations``. A real table name
    (one of :data:`SOURCE_TABLE`'s values) that does NOT match ``table(source_type)`` is always a
    mistake — a valid-but-wrong pairing like ``("slack", "gmail_messages")`` would otherwise scope
    silently to the wrong source instead of failing, so that combination raises."""
    # Resolved before the `visible_ids is None` early return, so an unknown source_type fails loudly
    # on an admin call too, rather than lying dormant until a scoped caller happens to hit it.
    acl_tbl = acl_table(source_type)
    key = id_columns(source_type)
    if cols is None:
        cols = key
    elif len(cols) != len(key):
        raise ValueError(
            f"_acl_clause: {source_type!r} is identified by {len(key)} column(s) {key} but "
            f"{len(cols)} given ({cols}) — the two are matched positionally"
        )
    if tbl is None:
        tbl = table(source_type)
    elif tbl in SOURCE_TABLE.values():
        real_table = table(source_type)
        # Raised, not asserted: `python -O` drops an assert, and the two guards in this function
        # protect the same thing — an ACL clause scoped to the wrong source or the wrong columns.
        if tbl != real_table:
            raise ValueError(
                f"_acl_clause: tbl {tbl!r} is a real table but doesn't match source_type "
                f"{source_type!r}'s own table {real_table!r} — this would scope the ACL check to "
                f"the wrong source"
            )
    if visible_ids is None:
        return "", []
    ids = list(visible_ids)
    if not ids:
        return " AND 0", []
    marks = ",".join("?" for _ in ids)
    # The subquery's own alias must not collide with a caller's outer alias — the Linear relation
    # readers pass "a"/"b" as `tbl` (see linear_relation_by_id), and a shared name there would
    # shadow the outer table, turning `_acl.id = {tbl}.{col}` into a tautological
    # self-comparison that admits any row with ANY grant in this table.
    on = " AND ".join(f"_acl.{a} = {tbl}.{b}" for a, b in zip(key, cols))
    return (
        f" AND EXISTS (SELECT 1 FROM {acl_tbl} _acl WHERE {on} AND _acl.principal_id IN ({marks}))",
        ids,
    )


def merged_source(
    conn, source_type: str, alias: str | None = None, *, corpus_only: bool = False
) -> str:
    """What a query over this source's documents should read FROM.

    For a source outside :data:`WRITABLE`, with no overlay attached, or with nothing yet written
    to it, this is the table name and every reader is character-for-character what it was before
    writes existed -- the emptiness is probed rather than assumed, by
    :func:`_overlay_holds_anything`. Otherwise it is the corpus and the overlay unioned,
    tombstoned documents subtracted and patches applied, **aliased to the corpus table's own
    name**.

    The alias is not cosmetic: :func:`_acl_clause` emits ``_acl.<col> = <table>.<col>``,
    hard-referencing whatever name the caller gave it, so the alias is what lets thirteen readers
    keep their ACL clause verbatim and makes the substitution one token per query. ``alias``
    overrides it for the one caller that already knows the table by a short name — the FTS join in
    :func:`search_documents`, which passes ``"t"`` and an ``_acl_clause`` scoped to the same.

    One function rather than an inlined union per reader, and keyed on ``source_type`` rather than
    written for Slack: the tombstone and patch correlations are over :func:`id_columns`, which is
    already the registry saying how a document of any source is addressed, and ``SCHEMA`` already
    generates the eleven ACL tables from it rather than writing eleven blocks that drift. Every
    caller pastes the fragment in; none restates the rule.

    Columns are projected explicitly. ``SELECT *`` over a ``UNION ALL`` is correct only while both
    sides agree on column ORDER, and when that stops being true the failure is a value in the
    wrong column rather than an error.

    ``corpus_only`` drops the overlay half of the union, keeping the tombstone filter and the
    patch projection. For the FTS join, where the union is not only wasted but expensive: a query
    over the CORPUS index can only ever match a corpus row, and joining a ``UNION ALL`` subquery
    costs SQLite the primary-key lookup it would otherwise use — measured at +43% on an 800k-row
    channel of the 11 GB corpus, against +2% for the ACL view and +6% for the re-index filter.
    Overlay hits reach that path through :func:`_overlay_hits` instead.

    Drive's readers pay more for the union once a write has landed. Measured 2026-10-27 on a
    100,000-file Drive corpus, median of five, before and after one Sheets write: `files.list`
    100 to 229 ms, `name contains` 21 to 112 ms, `fullText contains` 141 to 237 ms and `about` 55
    to 79 ms; four other reads moved by 1.2x or less.
    """
    from backlot import overlay  # local: overlay imports store

    tbl = table(source_type)
    alias = alias or tbl
    if source_type not in WRITABLE or not overlay.is_attached(conn):
        return tbl if alias == tbl else f"{tbl} {alias}"
    names = overlay.table_names(source_type)
    if not _overlay_holds_anything(conn, names):
        return tbl if alias == tbl else f"{tbl} {alias}"
    patchable = PATCHABLE.get(source_type, frozenset())
    on = " AND ".join(f"x.{c} = m.{c}" for c in id_columns(source_type))
    cols = []
    for c in (r[1] for r in conn.execute(f"PRAGMA main.table_info({tbl})")):
        if c in patchable:
            # A correlated subquery rather than a LEFT JOIN: the patch table is keyed
            # (…id…, field), so a join needs one per patchable column, and three joins multiply
            # rows for a document patched in two of them.
            cols.append(
                f"COALESCE((SELECT value FROM ov.{names['patch']} x "
                f"WHERE {on} AND x.field = '{c}'), m.{c}) AS {c}"
            )
        else:
            cols.append(f"m.{c} AS {c}")
    projection = ", ".join(cols)
    alive = f"NOT EXISTS (SELECT 1 FROM ov.{names['tombstone']} x WHERE {on})"
    # `_written` says which side a row came from, which a reader cannot otherwise tell: the two
    # sides carry the same columns by design. `_message` reads it to decide whether to mint a
    # `client_msg_id`, which a client mints and this API therefore does not. It is absent from
    # the bare-table shape above, where every row is the corpus's, so a reader asks for it by
    # name rather than assuming it.
    corpus = f"SELECT {projection}, 0 AS _written FROM main.{tbl} m WHERE {alive}"
    if corpus_only:
        return f"({corpus}) AS {alias}"
    return (
        f"({corpus} UNION ALL SELECT {projection}, 1 AS _written FROM ov.{tbl} m WHERE {alive})"
        f" AS {alias}"
    )


# --- writes: the overlay -----------------------------------------------------------------
#
# Inserting a document, granting it what its container grants, subtracting it at read time and
# indexing it are the same four operations for every source, so they are written once and keyed on
# `source_type`. Minting an identifier is not: slack probes a free `ts` fraction within a
# channel-second, gmail draws a 63-bit integer, github defers a number -- `importer.byo` already
# carries one of these per source. So these take an ALREADY-MINTED key and the minting stays where
# the vendor knowledge is (see `slack_next_ts`).


def _require_writable(source_type: str) -> None:
    """A write to a source outside :data:`WRITABLE` fails here, naming the registry, rather than
    three frames down as an opaque ``no such table: ov.gmail_messages``."""
    if source_type not in WRITABLE:
        raise ValueError(
            f"{source_type!r} is not writable — add it to store.WRITABLE and give it "
            f"PATCHABLE columns before serving writes for it"
        )


def _require_patchable(source_type: str, field: str) -> None:
    """A column outside :data:`PATCHABLE` is refused. An identifier column is never in it: a patch
    to one would move the row out from under its own ACL grant."""
    if field not in PATCHABLE.get(source_type, frozenset()):
        raise ValueError(
            f"{source_type}.{field} is not patchable — see store.PATCHABLE. An identifier column "
            f"is never patchable: it would move the row out from under its own ACL grant"
        )


def insert_document(
    conn, source_type: str, values: dict, *, grants: list | None = None, parts: dict | None = None
) -> None:
    """Write one document to the overlay, grant it what its container grants, and index it.

    ``values`` maps column name to value, and its identifier columns must already be minted.
    ``grants`` replaces the container's with exactly these ``(principal_type, principal_id)``
    pairs, for a document that belongs to no container that shares it: a Drive file created at the
    root is its owner's alone. ``parts`` is written as :func:`replace_parts` writes it, in the same
    commit.

    The grants copied are the container's own distinct set — the org for a public Slack channel,
    the grantee list for a private one — so a written document is exactly as visible as the
    container it landed in. Without them it is visible to nobody: a grant names its document by
    :func:`id_columns`, so a row with no ACL rows fails every ``_acl_clause``.

    The copy reads the corpus's grants directly, which is what the ACL view reads too, so the
    two agree by reading the same rows. Revocation is what would part them, and nothing records
    one yet.
    """
    from backlot import overlay

    _require_writable(source_type)
    tbl = table(source_type)
    names = overlay.table_names(source_type)
    key = id_columns(source_type)
    container = grouping_col(source_type)
    cols = list(values)
    # Checked against the table rather than trusted: these are interpolated into the INSERT, and
    # this is a generic primitive on a write path. Today's callers pass literals; the guard costs
    # one pragma and stops that from being the only thing keeping it safe.
    known = {r[1] for r in conn.execute(f"PRAGMA main.table_info({tbl})")}
    if unknown := set(cols) - known:
        raise ValueError(f"{source_type}: no such column(s) {sorted(unknown)} on {tbl}")
    key_cols = ", ".join(key)
    overlay.ensure_acl_view(conn, source_type)
    with overlay.LOCK:
        conn.execute(
            f"INSERT INTO ov.{tbl} ({', '.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
            [values[c] for c in cols],
        )
        if grants is None:
            conn.execute(
                f"INSERT INTO ov.{names['acl']} ({key_cols}, principal_type, principal_id) "
                f"SELECT {', '.join('?' for _ in key)}, principal_type, principal_id FROM ("
                f"  SELECT DISTINCT principal_type, principal_id FROM main.{names['acl']} "
                f"  WHERE {container} = ?"
                f"  UNION SELECT DISTINCT principal_type, principal_id FROM ov.{names['acl']} "
                f"  WHERE {container} = ?"
                f")",
                [*(values[c] for c in key), values[container], values[container]],
            )
        else:
            conn.executemany(
                f"INSERT INTO ov.{names['acl']} ({key_cols}, principal_type, principal_id) "
                f"VALUES ({', '.join('?' for _ in key)}, ?, ?)",
                [(*(values[c] for c in key), ptype, pid) for ptype, pid in grants],
            )
        if parts:
            _replace_parts_locked(conn, source_type, tuple(values[c] for c in key), parts)
        _fts_index_overlay(conn, source_type, tuple(values[c] for c in key), values)
        conn.commit()


def edit_document(conn, source_type: str, key: tuple, field: str, edit, visible_ids=None):
    """Read one column, transform it, and write it back with the overlay lock held throughout.

    `patch_document` alone is not enough for a field a caller MODIFIES rather than replaces. A
    reaction is read, one user added to it, and written back, and `/_meta/overlay/reset` runs on
    the threadpool (it is a plain `def` where every Slack handler is `async def`), so a reset can
    land between those three steps over the single shared connection.

    ``edit`` takes the current row and returns the new column value, or raises to abort. Returns
    the row it read, or None if the document is gone.
    """
    from backlot import overlay

    _require_writable(source_type)
    _require_patchable(source_type, field)
    with overlay.LOCK:
        row = document_by_key(conn, source_type, key, visible_ids)
        if row is None:
            return None
        _patch_locked(conn, source_type, key, field, edit(row))
        conn.commit()
        return row


def patch_document(conn, source_type: str, key: tuple, field: str, value) -> None:
    """Overwrite one column of a document that may live in either database.

    For a field the caller REPLACES. A field it modifies in place needs :func:`edit_document`, so
    the read and the write are one critical section.
    """
    from backlot import overlay

    _require_writable(source_type)
    _require_patchable(source_type, field)
    with overlay.LOCK:
        _patch_locked(conn, source_type, key, field, value)
        conn.commit()


def _patch_locked(conn, source_type: str, key: tuple, field: str, value) -> None:
    """The body of a patch, with :data:`overlay.LOCK` already held and the commit left to the
    caller — so a read-modify-write can hold the lock across all three steps.

    ``field`` is checked by the two callers before they take the lock.
    """
    from backlot import overlay

    names = overlay.table_names(source_type)
    cols = id_columns(source_type)
    conn.execute(
        f"INSERT OR REPLACE INTO ov.{names['patch']} ({', '.join(cols)}, field, value) "
        f"VALUES ({','.join('?' for _ in cols)},?,?)",
        [*key, field, value],
    )
    if field in _fts_text_columns(source_type):
        # Re-index from the MERGED row, not from `value` alone: an index entry carries every text
        # column, and a source with both a title and a body would otherwise lose the one this
        # patch did not touch.
        row = conn.execute(
            f"SELECT * FROM {merged_source(conn, source_type)} "
            f"WHERE {' AND '.join(f'{c} = ?' for c in cols)}",
            list(key),
        ).fetchone()
        if row is not None:
            _fts_index_overlay(conn, source_type, key, dict(row))


def tombstone_document(conn, source_type: str, key: tuple) -> None:
    """Subtract a document from every read. A corpus row cannot be deleted, so it is subtracted."""
    from backlot import overlay

    _require_writable(source_type)
    names = overlay.table_names(source_type)
    cols = id_columns(source_type)
    where = " AND ".join(f"{c} = ?" for c in cols)
    overlay.ensure_acl_view(conn, source_type)
    with overlay.LOCK:
        conn.execute(
            f"INSERT OR IGNORE INTO ov.{names['tombstone']} ({', '.join(cols)}) "
            f"VALUES ({','.join('?' for _ in cols)})",
            list(key),
        )
        conn.execute(f"DELETE FROM ov.{names['fts']} WHERE {where}", list(key))
        conn.commit()


def parts_for(conn, source_type: str, table: str, key: tuple, *, order_by: str) -> list:
    """One document's rows in a :data:`SATELLITES` table: the overlay's when it holds any for that
    document, the corpus's otherwise. Never both -- a write replaces a document's parts whole."""
    from backlot import overlay

    where = " AND ".join(f"{c} = ?" for c in SATELLITES[source_type][table])
    if source_type in WRITABLE and overlay.is_attached(conn):
        rows = conn.execute(
            f"SELECT * FROM ov.{table} WHERE {where} ORDER BY {order_by}", list(key)
        ).fetchall()
        if rows:
            return rows
    return conn.execute(
        f"SELECT * FROM main.{table} WHERE {where} ORDER BY {order_by}", list(key)
    ).fetchall()


def replace_parts(conn, source_type: str, key: tuple, parts: dict, patches: dict) -> None:
    """Set a document's rows in each of its :data:`SATELLITES` tables ``parts`` names to exactly
    the rows given, and overwrite the document's ``patches`` columns, in one commit under one lock.

    One commit because they describe one state: a spreadsheet's `content` is derived from its first
    sheet, so a reader that saw the new cells beside the old `content` would get two answers for
    one file from Sheets and from Drive's export. Each row omits the columns that name the
    document; ``key`` supplies them, in :data:`SATELLITES` order. An empty list leaves the table
    holding none for it in the overlay, which reads as the corpus's (`parts_for`).
    """
    from backlot import overlay

    _require_writable(source_type)
    for field in patches:
        _require_patchable(source_type, field)
    with overlay.LOCK:
        _replace_parts_locked(conn, source_type, key, parts)
        for field, value in patches.items():
            _patch_locked(conn, source_type, key, field, value)
        conn.commit()


def _replace_parts_locked(conn, source_type: str, key: tuple, parts: dict) -> None:
    """The body of :func:`replace_parts` and of an insert that carries parts, lock held and commit
    left to the caller."""
    for table, rows in parts.items():
        ref = SATELLITES[source_type][table]
        known = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        for row in rows:
            if unknown := set(row) - known:
                raise ValueError(f"{source_type}: no such column(s) {sorted(unknown)} on {table}")
        where = " AND ".join(f"{c} = ?" for c in ref)
        conn.execute(f"DELETE FROM ov.{table} WHERE {where}", list(key))
        for row in rows:
            values = {**dict(zip(ref, key)), **row}
            conn.execute(
                f"INSERT INTO ov.{table} ({', '.join(values)}) "
                f"VALUES ({','.join('?' for _ in values)})",
                list(values.values()),
            )


def document_by_key(conn, source_type: str, key: tuple, visible_ids=None) -> sqlite3.Row | None:
    """One document by its identifier, from whichever side holds it, or None if it is tombstoned
    or not visible to this caller."""
    cols = id_columns(source_type)
    where = " AND ".join(f"{c} = ?" for c in cols)
    sql = f"SELECT * FROM {merged_source(conn, source_type)} WHERE {where}"
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    return conn.execute(sql + clause, [*key, *cparams]).fetchone()


def blank_index(conn, source_type: str, key: tuple) -> None:
    """Index this document as empty text, so no query matches it while it is still served.

    Not the same as dropping its overlay index entry: `_corpus_not_reindexed` excludes a corpus
    row the overlay has re-indexed, so dropping the entry would put the corpus's own text back in
    the index. An empty entry keeps the exclusion and matches nothing — which is what real
    answers for a deleted thread root, for the placeholder's words and for the message's own.
    """
    from backlot import overlay

    _require_writable(source_type)
    with overlay.LOCK:
        _fts_index_overlay(
            conn, source_type, key, dict.fromkeys(_fts_text_columns(source_type), "")
        )
        conn.commit()


def _fts_index_overlay(conn, source_type: str, key: tuple, values: dict) -> None:
    """Delete-then-insert one document in the overlay index — an upsert, the same shape
    :func:`fts_add_docs` uses for an append import. Caller holds ``overlay.LOCK`` and commits."""
    from backlot import overlay

    names = overlay.table_names(source_type)
    cols = id_columns(source_type)
    text = _fts_text_columns(source_type)
    where = " AND ".join(f"{c} = ?" for c in cols)
    conn.execute(f"DELETE FROM ov.{names['fts']} WHERE {where}", list(key))
    conn.execute(
        f"INSERT INTO ov.{names['fts']} ({', '.join(cols)}, {', '.join(text)}) "
        f"VALUES ({','.join('?' for _ in cols)},{','.join('?' for _ in text)})",
        [*key, *(values.get(c) or "" for c in text)],
    )


def slack_next_thread_seq(conn, channel: str, thread_ts: str) -> int:
    """The position a new reply takes in a thread — one past the last one.

    Read through the merged source, so a reply posted through the API counts and a deleted one
    does not. A root carries `thread_seq = 0`, so the first reply is 1.
    """
    row = conn.execute(
        f"SELECT MAX(thread_seq) FROM {merged_source(conn, 'slack')} "
        f"WHERE channel = ? AND thread_ts = ?",
        (channel, thread_ts),
    ).fetchone()
    return (row[0] or 0) + 1


def slack_next_ts(conn, channel: str, epoch_sec: int) -> str:
    """A free ``ts`` for a new Slack message in this channel: at this second, or at the first one
    after it with a fraction left, and above every ts the channel already holds in that second.

    Real orders two messages posted in one second by their fraction: eight posts in a row came
    back strictly increasing, three of them inside one second and three inside the next (measured
    against slack.com, 2026-10-21). An imported message takes its fraction from a hash
    (``byo._Loader._slack_ts``), which is fine for a corpus whose order its timestamps already
    state, but a posted message read back out of post order is a conversation replayed wrong. So
    the first post of a second keeps the hashed fraction and each one after it takes the next
    free fraction above the highest there. Once the last fraction of a second is taken, a post
    goes to the next second by the same rule, and the row's ``created_ts`` is that second.

    The fractions are read off the PHYSICAL rows, not off `merged_source`, which subtracts
    tombstones: a deleted message's row is still in `ov.slack_messages` holding its primary key,
    so a merged read reports its ts free and the insert fails on it. Post, delete, post inside
    one second is an ordinary sequence.

    Slack's own, not a generic minter: what a served id looks like is a fact about a vendor, and
    the sources that already synthesize one do it several different ways.
    """
    from backlot import overlay

    sql = "SELECT ts FROM main.slack_messages WHERE channel = ? AND ts LIKE ?"
    sides = 1
    if overlay.is_attached(conn):
        sql += " UNION ALL SELECT ts FROM ov.slack_messages WHERE channel = ? AND ts LIKE ?"
        sides = 2
    for second in itertools.count(int(epoch_sec)):
        rows = conn.execute(sql, [channel, f"{second}.%"] * sides)
        taken = [int(row["ts"].split(".")[1]) for row in rows]
        if not taken:
            return synth.slack_fmt_ts(second, f"post:{channel}:{second}")
        if max(taken) + 1 < synth.SLACK_TS_FRACTIONS:
            return f"{second}.{max(taken) + 1:06d}"


def merged_sides(conn, source_type: str) -> list[tuple[str, str]]:
    """Each side of what :func:`merged_source` unions, as ``(FROM expression, extra WHERE)``.

    For a reader that wants `ORDER BY … LIMIT`: a compound subquery cannot use either side's
    index, so ordering over the union scans the channel where asking each side separately is a
    seek — 158 ms against 3 ms on a 200,000-message channel. The caller asks each side and keeps
    the better row.

    The FROM is aliased to the corpus table's own name, as `merged_source`'s is, so
    `_acl_clause` reads the same identifier. Patches are NOT applied: this is for the identifier
    and ordering columns, which :data:`PATCHABLE` does not cover for any source.
    """
    from backlot import overlay

    tbl = table(source_type)
    if source_type not in WRITABLE or not overlay.is_attached(conn):
        return [(f"main.{tbl} {tbl}", "")]
    names = overlay.table_names(source_type)
    on = " AND ".join(f"x.{c} = {tbl}.{c}" for c in id_columns(source_type))
    alive = f" AND NOT EXISTS (SELECT 1 FROM ov.{names['tombstone']} x WHERE {on})"
    sides = [(f"main.{tbl} {tbl}", alive)]
    if _overlay_holds_anything(conn, names):
        sides.append((f"ov.{tbl} {tbl}", alive))
    return sides


def _overlay_holds_anything(conn, names: dict[str, str]) -> bool:
    """Whether the overlay holds a written row, a patch or a tombstone for this source.

    Until it does, every reader gets the bare table back and runs character-for-character the
    query it ran before writes existed. The union is not free on a corpus of any size: with the
    overlay attached and empty, `slack_latest_ts` over a 200,000-message channel took 202 ms
    against 1.4 ms on the table, because a compound subquery carrying two correlated lookups per
    row is not something the (channel, ts) index can answer.

    Three `LIMIT 1` probes, which stop at the first page of each table.
    """
    return any(
        conn.execute(f"SELECT 1 FROM ov.{names[kind]} LIMIT 1").fetchone() is not None
        for kind in ("doc", "patch", "tombstone")
    )


def _acl_join(source_type: str, acl_alias: str, doc_alias: str) -> str:
    """The ON clause tying a source's ACL table to its doc table — every identifier column, since
    a grant names its document by exactly the key the document is stored under."""
    return " AND ".join(f"{doc_alias}.{c} = {acl_alias}.{c}" for c in id_columns(source_type))


def _order_by(source_type: str, alias: str = "", *, desc: bool = False) -> str:
    """The source's ordering columns as an ORDER BY term — the stable total order every offset
    page needs. A PAIR has to name both parts, or the order is not total within a container."""
    p = f"{alias}." if alias else ""
    d = " DESC" if desc else ""
    return ", ".join(f"{p}{c}{d}" for c in order_columns(source_type))


def _scope(
    sql: str,
    params: list,
    gcol: str,
    container: str | None,
    author_email: str | None,
    not_author_email: str | None = None,
) -> str:
    if container is not None:
        sql += f" AND {gcol} = ?"
        params.append(container)
    if author_email is not None:
        sql += " AND author_email = ?"
        params.append(author_email)
    # The complement of an author filter — Drive's `sharedWithMe` partitions the visible set on
    # "owned by the caller" vs not, and pushing the negative half down keeps a Shared-with-me
    # listing from materializing the whole corpus to filter it in Python.
    if not_author_email is not None:
        sql += " AND author_email <> ?"
        params.append(not_author_email)
    return sql


#: A Drive file's last-modified second as ``backlot.routers.google._drive_modified`` reads it, for
#: an ORDER BY: its own, else an hour after its creation.
DRIVE_MODIFIED = "COALESCE(updated_ts, created_ts + 3600)"


def _jira_order_by(fields: list[tuple[str, str | None]], alias: str = "") -> str:
    """A total order over the fields supported by Jira issue search."""
    prefix = f"{alias}." if alias else ""
    key = f"{prefix}key"
    separator = f"instr({key}, '-')"
    created = f"{prefix}created_ts"
    # Jira Cloud's issue search put To Do first for status ASC and In Progress first for status
    # DESC or without a direction (2026-11-28 and 2026-12-01). The corpus has no site status
    # order, so any other name takes the rank after In Progress and sorts by its lowercased name.
    status = f"lower({prefix}status)"
    priority = f"lower(COALESCE(NULLIF({prefix}priority, ''), 'Medium'))"

    def _display(email: str) -> str:
        name = f"substr({email}, 1, instr({email} || '@', '@') - 1)"
        return f"lower(replace(replace({name}, '.', ' '), '_', ' '))"

    columns = {
        "created": (created,),
        "updated": (f"COALESCE({prefix}updated_ts, {created} + 3600)",),
        "key": (
            f"substr({key}, 1, {separator} - 1)",
            f"CAST(substr({key}, {separator} + 1) AS INTEGER)",
        ),
        "status": (
            f"CASE {status} WHEN 'to do' THEN 0 WHEN 'in progress' THEN 1 ELSE 2 END",
            status,
        ),
        # Jira Cloud's issue search sorted the summaries `alpha`, `Payment 10`, `Payment 2`,
        # `payment 3` and `Zeta` in that order for `summary ASC` and without a direction, and in the
        # reverse order for `summary DESC`; two equal summaries came newest first in all three
        # (2026-12-02).
        "summary": (f"lower({prefix}title)",),
        # Jira Cloud's issue search (2026-12-15): `priority` puts the highest priority first
        # with no direction and for DESC, and the lowest first for ASC. An issue with no priority is
        # served as Medium. The corpus has no site priority order, so a priority outside the five
        # ranks below them, by name.
        "priority": (
            f"CASE {priority} WHEN 'highest' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2"
            " WHEN 'low' THEN 1 WHEN 'lowest' THEN 0 ELSE -1 END",
            priority,
        ),
        # `assignee`, `reporter` and `creator` sort by display name, which
        # routers.atlassian._jira_actor makes from the email's part before the `@`. An issue
        # with no assignee or no date comes last for ASC and first for DESC.
        "assignee": (f"{prefix}assignee_email IS NULL", _display(f"{prefix}assignee_email")),
        "reporter": (_display(f"COALESCE({prefix}reporter_email, {prefix}author_email)"),),
        "creator": (_display(f"{prefix}author_email"),),
        "issuetype": (f"lower({prefix}issuetype)",),
        "duedate": (f"{prefix}duedate IS NULL", f"{prefix}duedate"),
        "resolved": (f"{prefix}resolution_ts IS NULL", f"{prefix}resolution_ts"),
        # To Do, In Progress, Done for ASC: the categories routers.atlassian._STATUS_CATEGORY
        # gives, where a status it does not name is To Do.
        "statuscategory": (
            f"CASE lower(trim({prefix}status))"
            " WHEN 'in progress' THEN 1 WHEN 'in review' THEN 1 WHEN 'in development' THEN 1"
            " WHEN 'blocked' THEN 1 WHEN 'done' THEN 2 WHEN 'closed' THEN 2"
            " WHEN 'resolved' THEN 2 WHEN 'complete' THEN 2 ELSE 0 END",
        ),
    }
    # These aliases sorted as their mapped fields in Jira Cloud issue search on 2026-12-01.
    # On that site, issue IDs rose with the issue keys.
    aliases = {
        "createddate": "created",
        "updateddate": "updated",
        "issuekey": "key",
        "issue": "key",
        "id": "key",
        "workitemkey": "key",
        "workitem": "key",
        # And these as theirs on 2026-12-15, and `workType` on 2026-12-16.
        "type": "issuetype",
        "worktype": "issuetype",
        "due": "duedate",
        "resolutiondate": "resolved",
    }
    ascending = ("key", "summary", "assignee", "reporter", "statuscategory")
    terms = []
    for field, direction in fields:
        field = aliases.get(field, field)
        if field in columns:
            asc = direction == "asc" or (direction is None and field in ascending)
            terms.extend(f"{column} {'ASC' if asc else 'DESC'}" for column in columns[field])
    # Jira Cloud GET /rest/api/3/search/jql used created DESC without a recognized sort field
    # (2026-11-28). On 2026-12-01, issues tied on status kept that order under both directions.
    return ", ".join([*terms, f"{created} DESC", key])


def list_documents(
    conn,
    source_type,
    container=None,
    visible_ids=None,
    limit=100,
    offset=0,
    author_email=None,
    state=None,
    not_author_email=None,
    title=None,
    subtype=None,
    trash=True,
    newest_first=False,
    jira_order=None,
    not_kind=None,
    notion_edited_desc: bool | None = None,
) -> list[sqlite3.Row]:
    # state: only valid for source_type="github" — it's the only items table with a `state`
    # column; passing it for any other source_type raises sqlite3.OperationalError. Likewise trash
    # other than True: `_drive_trash` reads a column only gdrive_files has. newest_first orders
    # gdrive_files rows by DRIVE_MODIFIED, newest first, ties by id. title matches the whole title,
    # ignoring ASCII case. subtype is Confluence's content type, where a row with none is a page.
    # not_kind: only valid for source_type="github" — the `kind` column, so that a file row never
    # takes a place under `limit`; `limit=-1` reads every row that remains.
    tbl = merged_source(conn, source_type)
    sql = f"SELECT * FROM {tbl} WHERE 1=1"
    params: list = []
    sql = _scope(sql, params, grouping_col(source_type), container, author_email, not_author_email)
    if state is not None:
        sql += " AND COALESCE(state, 'open') = ?"
        params.append(state)
    if not_kind is not None:
        sql += " AND kind IS NOT ?"
        params.append(not_kind)
    sql = _drive_trash(sql, params, trash)
    if title is not None:
        sql += " AND title = ? COLLATE NOCASE"
        params.append(title)
    if subtype is not None:
        sql += " AND COALESCE(subtype, 'page') = ?"
        params.append(subtype)
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    if jira_order is not None:
        order = _jira_order_by(jira_order)
    elif notion_edited_desc is not None:
        # Match the last_edited_time the Notion page and data source serve (updated or
        # created). Order before LIMIT and break ties by id so the next cursor stays stable.
        direction = "DESC" if notion_edited_desc else "ASC"
        order = f"COALESCE(NULLIF(updated_ts, 0), created_ts) {direction}, id"
    else:
        order = f"{DRIVE_MODIFIED} DESC, id" if newest_first else _order_by(source_type)
    sql += clause + f" ORDER BY {order} LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


# The highest code point a Python string can hold, and so the one `key_successor` has nothing to
# increment past. A key or a query parameter can contain it: `chr(0x10FFFF)` survives UTF-8 and
# SQLite TEXT intact.
_LAST_CODE_POINT = "\U0010ffff"
# The surrogate block. A Python string can hold one but UTF-8 cannot encode it, so sqlite3 refuses
# to bind it and a bound that lands here raises `UnicodeEncodeError` rather than filtering a range.
# The one character whose step lands in it is U+D7FF, and stepping over the block to U+E000 keeps
# the bound exact for it: a key that sorts between the two would have to spell a surrogate, which
# no key stored as UTF-8 does.
_SURROGATES = range(0xD800, 0xE000)


def key_successor(s: str) -> str | None:
    """The smallest string greater than every string with prefix ``s``, so an S3 prefix becomes the
    half-open range ``key >= s AND key < key_successor(s)``. The listing router also uses it to skip
    a whole CommonPrefixes group in one bound.

    Normally this increments the last character. Two ranges of code point have no usable character
    one step up, and both are reachable from the wire, where ``?prefix=``, ``?delimiter=`` and
    ``?marker=`` take whatever a client sends. A step into the surrogate block goes over it
    instead. A trailing run of the last code point has nothing above it at all, so the run comes
    off and the character before it is incremented — the result is still greater than every
    string starting with ``s``, since they all share the smaller prefix. A string that is nothing
    but that code point has no successor, and ``None`` says so: every string with that prefix
    sorts at the very end, which a caller reads as "no upper bound" or "nothing follows"
    depending on which side it is bounding. Undefined for an empty string; callers guard that
    case."""
    core = s.rstrip(_LAST_CODE_POINT)
    if not core:
        return None
    nxt = ord(core[-1]) + 1
    return core[:-1] + chr(_SURROGATES.stop if nxt in _SURROGATES else nxt)


def list_s3_objects(
    conn, bucket, *, prefix="", start_after=None, start_at=None, visible_ids=None, limit=1000
) -> list[sqlite3.Row]:
    """One page of ListObjectsV2: prefix filter, keyset pagination and ACL scoping, all in SQL.

    The prefix is a half-open byte range (``key >= prefix AND key < key_successor(prefix)``), NOT a
    ``LIKE prefix||'%'``: SQLite only turns a LIKE's leading literal into an index range when
    ``case_sensitive_like`` is ON, which this repo must not set (``list_drive_by_name`` needs the
    default case-insensitive LIKE). The byte range hits ``idx_s3_key(bucket, key)`` for both the
    WHERE and the ORDER BY, and is byte-exact like real S3.

    A prefix whose successor does not exist (see ``key_successor``) takes the lower bound alone,
    which is the same range: every key at or above it starts with it.

    ``start_after`` (exclusive) and ``start_at`` (inclusive — the router uses it to resume past a
    whole rolled-up CommonPrefixes group) are independent bounds."""
    sql = "SELECT * FROM s3_objects WHERE bucket = ?"
    params: list = [bucket]
    if prefix:
        sql += " AND key >= ?"
        params.append(prefix)
        ceiling = key_successor(prefix)
        if ceiling is not None:
            sql += " AND key < ?"
            params.append(ceiling)
    if start_after:
        sql += " AND key > ?"
        params.append(start_after)
    if start_at:
        sql += " AND key >= ?"
        params.append(start_at)
    clause, cparams = _acl_clause("s3", visible_ids=visible_ids)
    sql += clause + " ORDER BY key ASC LIMIT ?"
    params += cparams + [limit]
    return conn.execute(sql, params).fetchall()


def s3_by_bucket_key(conn, bucket, key, visible_ids=None) -> sqlite3.Row | None:
    """One object by the (bucket, key) address real S3 itself keys on — which is also this table's
    PRIMARY KEY, so this is a point lookup on it. There is nothing to synthesize and no entry in
    `ID_SEED` for s3: the corpus states the address outright.

    Unique by CONSTRAINT, which matters: two rows sharing an address would be resolved by the ACL
    clause in the same query, so which object a caller got would depend on that caller's own
    grants. A duplicate address is an import error instead."""
    clause, cp = _acl_clause("s3", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM s3_objects WHERE bucket = ? AND key = ?{clause}", [bucket, key, *cp]
    ).fetchone()


def hubspot_by_id(conn, record_id, visible_ids=None, *, columns="*") -> sqlite3.Row | None:
    """One CRM record by the id the API reports — this table's PRIMARY KEY, so the lookup cannot be
    ambiguous.

    Unlike confluence's/notion's/gmail's, HubSpot's id is PROBED against a collision
    (``synth.hubspot_record_id``'s 9,000,000,000-value space still collides at the corpus sizes this
    project generates) -- which is why a plain equality lookup is correct here: the probe
    (``_assign_hubspot_id``) is what makes the id unique, and this reader trusts it.

    ``columns`` narrows the projection: a caller resolving an ``after`` cursor only needs to know
    the record exists, and pulling ``content`` (a note's whole body, the widest column on this
    table) for every paged listing/association request would dwarf the lookup it is resolving on
    the way to a query that is separately ACL-scoped anyway."""
    clause, cp = _acl_clause("hubspot", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT {columns} FROM hubspot_objects WHERE id = ?{clause}", [record_id, *cp]
    ).fetchone()


def list_hubspot_objects(
    conn,
    object_type,
    *,
    after_id=None,
    visible_ids=None,
    limit=100,
    archived=False,
    columns="*",
    prefilter=None,
) -> list[sqlite3.Row]:
    """One page of a CRM object type, keyset-paginated by ``id``.

    ``after_id`` is the record id the router reads out of HubSpot's ``after`` cursor, so the bound
    is a keyset rather than an OFFSET. ``archived`` splits the two views the API exposes: the
    archived one runs from the highest id down (api.hubapi.com, contacts, 2026-12-15), with ids
    compared as numbers, so ``after_id`` need not name a record.

    ``object_type`` may be several spellings of ONE type — HubSpot answers a standard object under
    its singular as well as its plural, and a corpus states whichever it likes, so the listing
    covers every spelling rather than the one the caller happened to type.

    ``prefilter`` is a ``(sql_fragment, params)`` the caller has established as a *necessary*
    condition, so pushing it down can only remove rows that would have been rejected anyway.
    ``columns`` narrows the projection: search walks the whole object type to report an honest
    ``total``, and ``content`` (a note's body) dominates that scan if it is read needlessly."""
    types = [object_type] if isinstance(object_type, str) else list(object_type)
    sql = (
        f"SELECT {columns} FROM hubspot_objects WHERE object_type IN ({','.join('?' * len(types))})"
    )
    params: list = list(types)
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    sql += " AND archived IS NOT NULL" if archived else " AND archived IS NULL"
    if after_id is not None:
        sql += (
            " AND CAST(id AS INTEGER) < CAST(? AS INTEGER)"
            if archived
            else " AND CAST(id AS INTEGER) > CAST(? AS INTEGER)"
        )
        params.append(after_id)
    clause, cparams = _acl_clause("hubspot", visible_ids=visible_ids)
    order = "CAST(id AS INTEGER) DESC" if archived else "CAST(id AS INTEGER), id"
    sql += clause + f" ORDER BY {order} LIMIT ?"
    params += cparams + [limit]
    return conn.execute(sql, params).fetchall()


# --- Linear: issues, their comments, and the identifier lookup ---------------------
# Linear pages a Relay connection, and Backlot's `after` is the same opaque offset cursor every
# other source's page token is (see backlot/pagination.py), so these take an offset. The ORDER BY is
# always total — the sort column plus `id` as the tiebreak — because an offset page over a
# non-total order can silently repeat or skip a row between pages.

# GraphQL `orderBy` value -> the column it sorts on.
#
# Linear's pagination docs state "By default results are ordered by createdAt field", and its
# `PaginationOrderBy` enum carries a FIELD ONLY — no direction — so the server fixes the direction
# and a client that wants the other one uses the richer `sort:` input instead. The direction is
# newest first, measured against api.linear.app on 2026-10-05 over eight issues whose `updatedAt`
# order differs from their `createdAt` order: `issues` and `Team.issues` with no `orderBy` and with
# `orderBy: createdAt` came in descending `createdAt`, and with `orderBy: updatedAt` in descending
# `updatedAt`. So did `Issue.children`, over a parent's three children whose two orders differ,
# and `users`, over the workspace's three (2026-10-04 and 2026-10-18), where `children(first: 1)`
# was the newest child and `children(last: 1)` the oldest. `id` breaks ties into a total order,
# which offset paging requires.
LINEAR_DEFAULT_ORDER_BY = "createdAt"

# `Issue.updatedAt` is non-null in Linear; an issue with no recorded edit reports its creation
# time, and this is the expression the field is served with. Every comparison and sort over the
# field reads the SAME expression, so a client crawling "newest first until older than X" sees a
# monotonic sequence, and `updatedAt: {eq: <the value it just read>}` finds the issue. A raw
# `updated_ts` in the filter left an issue with a NULL column out of `eq`/`gte`/`lt` and -- once
# `neq` compared the field directly -- out of `neq` too, where Linear's non-null field can never
# drop a row. The index in the DDL is on this expression.
LINEAR_UPDATED_EXPR = "COALESCE(updated_ts, created_ts)"
LINEAR_ORDER_COLUMNS = {"createdAt": "created_ts", "updatedAt": LINEAR_UPDATED_EXPR}


# `IssueSortInput` key -> the column it sorts on.
# `Issue.priority` is served as 0 when the column is NULL (Linear's own "no priority", and the
# field is non-null there), so every comparison and sort over it has to see the same 0 -- a raw
# `priority` put an unset issue outside `priority: {eq: 0}` and after every other row in a sort.
LINEAR_PRIORITY_EXPR = "COALESCE(priority, 0)"

# `Issue.number` is `synth.linear_issue_number` of the identifier, its trailing run of digits (0
# when there is none). The same reading in SQL, so `IssueFilter.number` compares what is served.
LINEAR_NUMBER_EXPR = (
    "CAST(substr(rtrim(identifier), length(rtrim(rtrim(identifier), '0123456789')) + 1) AS INTEGER)"
)

LINEAR_SORT_COLUMNS = {
    "title": "title",
    "priority": LINEAR_PRIORITY_EXPR,
    "estimate": "estimate",
    "createdAt": "created_ts",
    "updatedAt": LINEAR_UPDATED_EXPR,
}


def _linear_order(order_by: str | None, sort=None) -> str:
    """The ORDER BY, always TOTAL (sort keys + ``id``) — an offset page over a non-total order
    can silently repeat or skip a row between pages. ``sort`` (Linear's ``IssueSortInput``) decides
    the order when it names a key in ``LINEAR_SORT_COLUMNS``; the resolver refuses it beside
    ``orderBy``, as the real API does (``_reject_sort_with_order_by`` in
    ``backlot.graphql.linear_resolvers``)."""
    terms = []
    for entry in sort or []:
        for key, opts in (entry or {}).items():
            col = LINEAR_SORT_COLUMNS.get(key)
            if col is None:
                continue
            direction = "DESC" if (opts or {}).get("order") == "Descending" else "ASC"
            nulls = (opts or {}).get("nulls")
            tail = f" NULLS {'FIRST' if nulls == 'first' else 'LAST'}" if nulls else ""
            terms.append(f"{col} {direction}{tail}")
    if terms:
        return ", ".join(terms) + ", id"
    # An ABSENT orderBy is not "unordered": Linear documents createdAt as the default, so falling
    # through to raw insertion order (`id`) would answer `issues(first: 10)` with an arbitrary ten
    # rather than the ten created last, newest first (see `LINEAR_DEFAULT_ORDER_BY`).
    col = LINEAR_ORDER_COLUMNS[order_by or LINEAR_DEFAULT_ORDER_BY]
    return f"{col} DESC, id"


def _linear_archived(archived: bool) -> str:
    """Linear EXCLUDES archived issues unless `includeArchived: true` is asked for. Accepting the
    argument and never applying it served archived issues to every caller who explicitly asked
    not to see them."""
    return "" if archived else " AND archived_ts IS NULL"


def list_linear_issues(
    conn,
    team=None,
    *,
    visible_ids=None,
    limit=50,
    offset=0,
    order_by=None,
    prefilter=None,
    sort=None,
    archived=False,
) -> list[sqlite3.Row]:
    """One page of Linear issues, optionally scoped to a team. ``prefilter`` is a necessary
    condition pushed into SQL, so an ``issues(filter:)`` query is an indexed scan rather than a
    full materialize-then-filter in Python."""
    sql = "SELECT * FROM linear_issues WHERE 1=1"
    params: list = []
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    sql += _linear_archived(archived)
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    sql += clause + f" ORDER BY {_linear_order(order_by, sort)} LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


def count_linear_issues(
    conn, team=None, *, visible_ids=None, prefilter=None, archived=False
) -> int:
    """Total matching issues — what ``pageInfo.hasNextPage`` is decided against."""
    sql = "SELECT COUNT(*) FROM linear_issues WHERE 1=1"
    params: list = []
    if team is not None:
        sql += " AND team = ?"
        params.append(team)
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    sql += _linear_archived(archived)
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    return conn.execute(sql + clause, params + cparams).fetchone()[0]


def linear_by_id(conn, issue_id, visible_ids=None) -> sqlite3.Row | None:
    """One issue by the UUID the API reports (``synth.linear_id``), distinct from ``identifier``
    (see ``linear_issue_by_identifier``) -- this table's PRIMARY KEY, so a point lookup."""
    clause, cp = _acl_clause("linear", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM linear_issues WHERE id = ?{clause}", [issue_id, *cp]
    ).fetchone()


def linear_issue_by_identifier(conn, identifier, visible_ids=None) -> sqlite3.Row | None:
    """Resolve a human identifier (``ENG-123``) to its issue. Identifiers are not unique (5,055
    repeat in one real corpus), so this deliberately returns the first by ``id`` rather than pretending
    the lookup is unambiguous — the UUID form of ``issue(id:)`` is the exact one.

    Case-insensitive on the team KEY, the way Linear's is: ``bre-1`` resolved to ``BRE-1`` there
    (measured 2026-09-03). The key is the only half of a Linear identifier that carries letters --
    the suffix is a number -- so it is the half that is folded. The corpus schema leaves the suffix
    opaque (``ENG-1a`` is a legal identifier here), so the suffix is compared as written and a
    spelling that differs only there (``ENG-1A``) names a different string. Three indexed equality
    probes -- as written, key upper-cased, the whole value upper-cased -- rather than a
    ``COLLATE NOCASE`` that would put the identifier index aside on every lookup."""
    sql = "SELECT * FROM linear_issues WHERE identifier = ?"
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    text = str(identifier)
    key, sep, suffix = text.partition("-")
    for candidate in dict.fromkeys((text, f"{key.upper()}{sep}{suffix}", text.upper())):
        row = conn.execute(sql + clause + " ORDER BY id LIMIT 1", [candidate] + cparams).fetchone()
        if row is not None:
            return row
    return None


def list_linear_comments(
    conn, *, issue_id=None, visible_ids=None, limit=50, offset=0, prefilter=None
) -> list[sqlite3.Row]:
    """Comments on one issue, or across the corpus when ``issue_id`` is None (``Query.comments``).

    A comment row carries no ACL grant of its own; visibility is the parent issue's, so the ACL
    is applied to ``linear_issues`` through a join rather than to the comment table. An admin read
    (``visible_ids`` None) skips the join. ``Comment.url``'s identifier and title come from scalar
    subqueries, which SQLite evaluates only for the rows a page returns, where a join runs for every
    row OFFSET skips."""
    join = "" if visible_ids is None else " JOIN linear_issues i ON i.id = c.issue_id"
    sql = (
        "SELECT c.*,"
        " (SELECT identifier FROM linear_issues WHERE id = c.issue_id) AS issue_identifier,"
        " (SELECT title FROM linear_issues WHERE id = c.issue_id) AS issue_title"
        f" FROM linear_comments c{join} WHERE 1=1"
    )
    params: list = []
    if issue_id is not None:
        sql += " AND c.issue_id = ?"
        params.append(issue_id)
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    clause, cparams = _acl_clause("linear", "i", visible_ids)
    sql += clause + " ORDER BY c.created_ts, c.id LIMIT ? OFFSET ?"
    return conn.execute(sql, params + cparams + [limit, offset]).fetchall()


def count_linear_comments(conn, *, issue_id=None, visible_ids=None, prefilter=None) -> int:
    join = "" if visible_ids is None else " JOIN linear_issues i ON i.id = c.issue_id"
    sql = f"SELECT COUNT(*) FROM linear_comments c{join} WHERE 1=1"
    params: list = []
    if issue_id is not None:
        sql += " AND c.issue_id = ?"
        params.append(issue_id)
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    clause, cparams = _acl_clause("linear", "i", visible_ids)
    return conn.execute(sql + clause, params + cparams).fetchone()[0]


def linear_children(
    conn, parent_id, *, visible_ids=None, limit=50, offset=0, prefilter=None, order_by=None
) -> list[sqlite3.Row]:
    """Sub-issues of an issue — every row whose resolved ``parent_id`` is this one.

    An indexed equality on an issue id, NOT a join on ``identifier``: identifiers repeat, so a
    join would attach one issue's children to every issue sharing its key. Resolved once at import,
    which is what makes this the exact inverse of ``Issue.parent``.

    In the order :func:`_linear_order` gives ``issues``, as :data:`LINEAR_DEFAULT_ORDER_BY`
    records."""
    sql = "SELECT * FROM linear_issues WHERE parent_id = ?"
    params: list = [parent_id]
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    sql += clause + f" ORDER BY {_linear_order(order_by)} LIMIT ? OFFSET ?"
    return conn.execute(sql, params + cparams + [limit, offset]).fetchall()


def linear_relations(
    conn, issue_id, *, inverse=False, visible_ids=None, limit=50, offset=0
) -> list[sqlite3.Row]:
    """One page of an issue's relations: ``Issue.relations`` (rows it declared) or, with
    ``inverse``, ``Issue.inverseRelations`` (rows pointing at it) — two ends of one stored row.

    ACL-scoped on the OTHER end: a relation whose counterpart the caller cannot read is omitted
    entirely, since surfacing its id would disclose that issue."""
    mine, other = ("to_id", "from_id") if inverse else ("from_id", "to_id")
    clause, cparams = _acl_clause("linear", "i", visible_ids)
    sql = (
        f"SELECT r.* FROM linear_relations r JOIN linear_issues i ON i.id = r.{other} "
        f"WHERE r.{mine} = ?{clause} ORDER BY r.created_ts, r.id LIMIT ? OFFSET ?"
    )
    return conn.execute(sql, [issue_id, *cparams, limit, offset]).fetchall()


def linear_attachments(
    conn, issue_id, *, visible_ids=None, limit=50, offset=0, prefilter=None
) -> list[sqlite3.Row]:
    """An issue's attachments. Visibility is the parent issue's — an attachment carries no grant
    of its own — so the ACL is applied through a join, as it is for comments. No ``url`` argument:
    an earlier version took one and called it Linear's own, but Linear's ``Issue.attachments``
    accepts no such argument (measured against api.linear.app 2026-09-03); a url match is an
    ``AttachmentFilter`` predicate, evaluated by the resolver."""
    join = "" if visible_ids is None else " JOIN linear_issues i ON i.id = a.issue_id"
    sql = f"SELECT a.* FROM linear_attachments a{join} WHERE a.issue_id = ?"
    params: list = [issue_id]
    if prefilter:
        frag, fparams = prefilter
        sql += f" AND {frag}"
        params += fparams
    clause, cparams = _acl_clause("linear", "i", visible_ids)
    sql += clause + " ORDER BY a.seq LIMIT ? OFFSET ?"
    return conn.execute(sql, params + cparams + [limit, offset]).fetchall()


def linear_attachment_by_id(conn, served_id, visible_ids=None) -> sqlite3.Row | None:
    """Resolve a SERVED attachment uuid back to its row, scoped on the parent issue's ACL.

    An attachment is only ever reached through its issue, so the id is matched by re-deriving it
    over visible rows — one on a hidden issue is simply not found."""
    from backlot import synth

    join = "" if visible_ids is None else " JOIN linear_issues i ON i.id = a.issue_id"
    clause, cparams = _acl_clause("linear", "i", visible_ids)
    rows = conn.execute(f"SELECT a.* FROM linear_attachments a{join} WHERE 1=1{clause}", cparams)
    for row in rows:
        if synth.linear_attachment_id(row["id"]) == served_id:
            return row
    return None


def linear_relation_by_id(conn, served_id, visible_ids=None) -> sqlite3.Row | None:
    """Same for a relation, scoped on BOTH ends: a relation is only visible to a caller who can
    read the issues at each side of it."""
    from backlot import synth

    if visible_ids is None:
        rows = conn.execute("SELECT * FROM linear_relations")
    else:
        clause_a, pa = _acl_clause("linear", "a", visible_ids)
        clause_b, pb = _acl_clause("linear", "b", visible_ids)
        rows = conn.execute(
            f"SELECT r.* FROM linear_relations r "
            f"JOIN linear_issues a ON a.id = r.from_id "
            f"JOIN linear_issues b ON b.id = r.to_id WHERE 1=1{clause_a}{clause_b}",
            [*pa, *pb],
        )
    for row in rows:
        if synth.linear_relation_id(row["id"]) == served_id:
            return row
    return None


def linear_distinct_values(conn) -> dict[str, list]:
    """The distinct entity names Linear's by-id roots have to resolve back to.

    ``@linear/sdk`` resolves relations lazily (``await issue.state`` fires a fresh
    ``workflowState(id:)``) and those uuids are one-way hashes of a name, so each entity needs a row
    to resolve through. Each entry is a DISTINCT over one column. Users come back as
    ``(email, display_name)`` so a user reached by id is named like one reached inline on an
    issue.
    """

    def col(name):
        return [
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT {name} FROM linear_issues WHERE {name} IS NOT NULL AND {name} != ''"
            )
        ]

    def per_team(name, default=None):
        # Workflow states and cycles are per-team entities in Linear, so they are keyed on the
        # (team, name) pair the id was derived from.
        #
        # `default` matters: the resolver SYNTHESIZES a state name for a row that has none
        # (`_state` falls back to "Todo", since Linear declares the relation non-null). That id
        # is served, so it must be resolvable — filtering NULLs out here left `workflowState(id:)`
        # answering "Entity not found" for an id the API had just handed the caller, even as
        # admin. The rule is: index exactly what is served.
        expr = f"COALESCE({name}, ?)" if default is not None else name
        params = [default] if default is not None else []
        where = "" if default is not None else f" WHERE {name} IS NOT NULL AND {name} != ''"
        return [
            tuple(r)
            for r in conn.execute(f"SELECT DISTINCT team, {expr} FROM linear_issues{where}", params)
        ]

    people: dict[str, str | None] = {}
    for email_col, name_col in (
        ("author_email", "owner_display"),
        ("assignee_email", "assignee_display"),
    ):
        for email, display in conn.execute(
            f"SELECT DISTINCT {email_col}, {name_col} FROM linear_issues "
            f"WHERE {email_col} IS NOT NULL AND {email_col} != ''"
        ):
            # Keep the first NON-EMPTY display name: a person can appear as an author with no
            # recorded name and as an assignee with one, and the named form must win whichever
            # order the two passes see them in.
            people[email] = display or people.get(email)
    return {
        "states": per_team("state", default=LINEAR_DEFAULT_STATE),
        "projects": col("project"),
        "cycles": per_team("cycle"),
        "labels": [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT value FROM linear_issues, json_each(COALESCE(labels, '[]'))"
            )
        ],
        "releases": col("release"),
        "users": sorted(people.items()),
    }


def linear_team_has_visible(conn, team, visible_ids=None) -> bool:
    """Whether the caller can see ANY issue in a team — a ``LIMIT 1`` existence check that stops
    at the first visible row, so deciding which teams to surface costs a few cheap probes instead
    of an ACL-filtered ``GROUP BY`` over every issue in the corpus. Same shape as
    :func:`drive_folder_has_visible`."""
    clause, params = _acl_clause("linear", visible_ids=visible_ids)
    return (
        conn.execute(
            f"SELECT 1 FROM linear_issues WHERE team = ?{clause} LIMIT 1", [team, *params]
        ).fetchone()
        is not None
    )


# `Issue.state` is non-null in Linear, so a row with no recorded state is served this name (see
# linear_resolvers._state). It lives here because the entity table and the visibility probe must
# agree with the resolver on it, or an id the API served becomes unresolvable.
LINEAR_DEFAULT_STATE = "Todo"


# The by-id roots (`project(id:)`, `workflowState(id:)`, …) resolve an entity that has no table
# of its own: it exists only as a column value on some issue. So "can the caller see it" means
# "can the caller see any issue carrying it", and each kind names the predicate that asks.
# Keyed exactly as `linear_entities` keys its rows.
#
# A workflow state and a cycle belong to their team, and `Team.states` / `Team.cycles` list every
# one of a team's to whoever sees the team, so either is visible with its team rather than with
# an issue carrying it.
_LINEAR_ENTITY_PREDICATES = {
    "project": lambda v: ("project = ?", [v]),
    "cycle": lambda v: ("team = ?", [v[0]]),  # v = (team, name)
    "state": lambda v: ("team = ?", [v[0]]),  # v = (team, name)
    # A person is reachable as either end of an issue.
    "user": lambda v: ("(author_email = ? OR assignee_email = ?)", [v[0], v[0]]),  # v = (email, _)
    "label": lambda v: (
        "EXISTS (SELECT 1 FROM json_each(COALESCE(labels, '[]')) WHERE value = ?)",
        [v],
    ),
    "release": lambda v: ("release = ?", [v]),
}


# kind -> the `linear_entities` columns that make up its value, in the order the resolver wants
# them. A one-column kind resolves to a bare value, a two-column kind to a tuple -- which is
# exactly what `_LINEAR_ENTITY_PREDICATES` below takes, so a value read out of the table can be
# handed straight to the visibility check.
LINEAR_ENTITY_VALUE = {
    "project": ("name",),
    "cycle": ("team", "name"),
    "state": ("team", "name"),
    "user": ("name", "display"),  # (email, display name)
    "label": ("name",),
    "release": ("name",),
}


def linear_entity_by_id(conn, kind: str, served_id):
    """The project / state / label / cycle / user / release a served id names, or None.

    A PRIMARY KEY lookup on `linear_entities`, written at import. Returns the value in the shape
    the resolver serves it in (see :data:`LINEAR_ENTITY_VALUE`): a bare name for the corpus-wide entities, a
    ``(team, name)`` pair for the two Linear scopes to a team, ``(email, display)`` for a user.

    No ``visible_ids``: whether the CALLER may see the entity is a different question, answered by
    :func:`linear_entity_has_visible` against the issues carrying it — an entity has no ACL of its
    own, so folding the two together would have to decide visibility from a row that holds no
    grant.
    """
    cols = LINEAR_ENTITY_VALUE.get(kind)
    if cols is None:
        raise ValueError(f"unknown linear entity kind {kind!r}")
    row = conn.execute(
        f"SELECT {', '.join(cols)} FROM linear_entities WHERE kind = ? AND served_id = ?",
        (kind, str(served_id)),
    ).fetchone()
    if row is None:
        return None
    return tuple(row) if len(cols) > 1 else row[0]


def linear_entity_has_visible(conn, kind: str, value, visible_ids=None) -> bool:
    """Whether the caller can see ANY issue carrying this project / person / label, or any issue of
    this state's or cycle's team.

    Without it the by-id roots are an existence oracle: `linear_entities` is an unfiltered DISTINCT
    over every issue, so a caller denied an issue could still resolve that issue's project, label
    and assignee. A ``LIMIT 1`` probe, so it stops at the first visible row."""
    build = _LINEAR_ENTITY_PREDICATES.get(kind)
    if build is None:
        raise ValueError(f"unknown linear entity kind {kind!r}")
    frag, params = build(value)
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    return (
        conn.execute(
            f"SELECT 1 FROM linear_issues WHERE {frag}{clause} LIMIT 1", [*params, *cparams]
        ).fetchone()
        is not None
    )


def linear_team_issue_counts(conn, visible_ids=None) -> dict[str, int]:
    """team -> visible issue count, in one grouped scan — ``Team.issueCount`` for a whole page of
    teams without a COUNT(*) per team. An archived issue is left out, as the default `issues`
    listing leaves it out (:func:`_linear_archived`): on api.linear.app a team's `issueCount` was 8
    beside 8 listed issues and 9 under `includeArchived: true` (2026-10-09), and went from 9 to 8
    when one of its issues was archived (2026-10-21)."""
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    rows = conn.execute(
        f"SELECT team, COUNT(*) FROM linear_issues WHERE 1=1{_linear_archived(False)}{clause} "
        "GROUP BY team",
        cparams,
    )
    return {r[0]: r[1] for r in rows}


def linear_team_entity_names(conn, kind: str, team) -> list[str]:
    """The names of one team's workflow states or cycles in the corpus, read off
    ``linear_entities``, which keys both on the team. Unscoped: a team's states and cycles are
    visible with the team (see :data:`_LINEAR_ENTITY_PREDICATES`)."""
    if kind not in ("state", "cycle"):
        raise ValueError(f"not a team-scoped linear entity kind: {kind!r}")
    return [
        r[0]
        for r in conn.execute(
            "SELECT name FROM linear_entities WHERE kind = ? AND team = ? ORDER BY name",
            (kind, team),
        )
    ]


def linear_team_projects(conn, team, visible_ids=None) -> list[str]:
    """The projects the caller can see an issue of this team in. A Linear project belongs to the
    teams whose issues it holds, and is visible as `project(id:)` sees it: with an issue."""
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT project FROM linear_issues "
            f"WHERE team = ? AND project IS NOT NULL AND project != ''{clause}",
            [team, *cparams],
        )
    ]


def linear_visible_labels(conn, visible_ids=None) -> list[str]:
    """Every label the caller can see an issue carrying. Labels are workspace-wide, so this is
    the same list for every team."""
    if visible_ids is None:
        return [r[0] for r in conn.execute("SELECT name FROM linear_entities WHERE kind = 'label'")]
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    return [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT value FROM linear_issues, json_each(COALESCE(labels, '[]'))"
            f" WHERE 1=1{clause}",
            cparams,
        )
    ]


# A team key starts with a letter, and the number has no leading zero: `KEY-019` and `019` named
# no issue on api.linear.app on 2026-10-22. The key and the number are ASCII, as real reads them:
# `KEY-19` followed by U+0663 (an Arabic-Indic three) named KEY-19 on 2026-10-25, where `\d` would
# read it as a digit.
_LINEAR_SEARCH_KEY = r"[A-Za-z][A-Za-z0-9]*"
_LINEAR_SEARCH_NUM = r"[1-9][0-9]*"
# The identifier with its hyphen or one space at the start of the term, and then the term's end or
# a character outside A-Z, a-z and 0-9.
_LINEAR_SEARCH_OPENING = re.compile(
    rf"({_LINEAR_SEARCH_KEY})[- ]({_LINEAR_SEARCH_NUM})(?![A-Za-z0-9])"
)
# The identifier with no separator, the number being the trailing digits, so `KEY19` is key `KEY`
# and number `19` rather than key `KEY1` and number `9`.
_LINEAR_SEARCH_JOINED = re.compile(rf"([A-Za-z][A-Za-z0-9]*?)({_LINEAR_SEARCH_NUM})")
# What a term with a key loses from each end: what JavaScript's `String.prototype.trim` takes. On
# 2026-10-25 api.linear.app read `KEY19` after a tab, U+00A0, U+2028, U+3000 or U+FEFF as KEY-19,
# and after U+001C, U+001F, U+0085, U+180E or U+200B as no issue; `str.strip()` takes U+001C to
# U+001F and U+0085 and leaves U+FEFF.
_LINEAR_SEARCH_TRIMMED = "\t\n\x0b\x0c\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(
    map(chr, range(0x2000, 0x200B))
)
# The number alone, with at most one space and that on one side.
_LINEAR_SEARCH_BARE = re.compile(rf" ?({_LINEAR_SEARCH_NUM})|({_LINEAR_SEARCH_NUM}) ")
# Two numbers or more and spaces, nothing else: each number names its issue. Measured on
# api.linear.app on 2026-10-25 and 2026-11-06: `19 2` answered KEY-2 and KEY-19 at score 1 ahead of
# the word matches, `19 19` and `21 21` their one issue once, and `19   2`, `  19 2`, `19 2  ` and
# ` 19  2 ` as `19 2` did, where `19 probe`, `19,2`, `2 019`, and `19 2` with a tab or a U+00A0 for
# the space, were read as words.
_LINEAR_SEARCH_NUMBERS = re.compile(rf" *{_LINEAR_SEARCH_NUM}(?: +{_LINEAR_SEARCH_NUM})+ *")
# The marks that part two words a term joins into two words read on their own, measured on
# api.linear.app on 2026-11-06 and 2026-11-07: `,`, `.`, `;`, `/`, `:`, `_` and `-` each parted two
# words of letters and two numbers (`your,tools` and `19,2`, and the same with each mark in the
# comma's place). An identifier spells its number with a `-` after its key's letters, so a `-` parts
# only between two ASCII letters or two digits here.
_LINEAR_SEARCH_PARTED = re.compile(r"[,.;/:_]+|(?<=[A-Za-z])-(?=[A-Za-z])|(?<=[0-9])-(?=[0-9])")


def _linear_search_identifier(term: str) -> tuple[str | None, str] | None:
    """The issue a ``searchIssues`` term names, as ``(key, number)`` with ``key`` None for a number
    alone, or None when it names none.

    Measured on api.linear.app on 2026-10-22 and 2026-10-25, over one team's issues. For a term with
    a key, what :data:`_LINEAR_SEARCH_TRIMMED` holds goes from either end (`   KEY-19`, `KEY 19  `,
    a tab or a no-break space before `KEY19`), and so does one pair of `"` or of `'` around the
    whole of it (`"KEY-19"`, `'KEY-19'`, `"KEY19"`), where one quote alone, two pairs, brackets or
    backticks around it named no issue. `KEY-N` or `KEY N` names that issue when the term ends there
    or goes on with a character outside A-Z, a-z and 0-9: `KEY-19.`, `KEY-19;`, `KEY-19!`,
    `KEY-19-`, `KEY-19_`, `KEY-19é`, `KEY 19,`, `KEY-19 probe` and `KEY-19.probe` named KEY-19, and
    `KEY-19x`, `KEY 19x`, `KEY  19` and `KEY<TAB>19` none. `KEYN` names it only as the whole term
    (`KEY19.` and `KEY19 probe` named none). The number alone names it with at most one space, on
    one side: `19`, ` 19` and `19 ` named KEY-19, and ` 19 `, `  19`, `19.`, `"19"` and `19` after a
    tab none."""
    text = term.strip(_LINEAR_SEARCH_TRIMMED)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    named = _LINEAR_SEARCH_OPENING.match(text) or _LINEAR_SEARCH_JOINED.fullmatch(text)
    if named:
        return named.group(1), named.group(2)
    bare = _LINEAR_SEARCH_BARE.fullmatch(term)
    if bare:
        return None, bare.group(1) or bare.group(2)
    return None


def _linear_search_words(term: str) -> str:
    """The text whose words ``searchIssues`` matches: ``term``, with what follows an identifier at
    its start parted from it by a space, so punctuation does not join them into one word.
    Measured on api.linear.app on 2026-10-25 and 2026-11-06: `KEY-19.probe` and `KEY-19,probe`,
    and `KEY-2` followed by `-`, `_`, `;`, `/` or `:` and `probe`, answered the issue at score 1
    and then the issues `probe` matches, as `KEY-2 probe` did. `"KEY-2.probe"` in quotes answered
    KEY-2 alone, so the quotes `_linear_search_identifier` takes off stay on here."""
    text = term.strip(_LINEAR_SEARCH_TRIMMED)
    named = _LINEAR_SEARCH_OPENING.match(text)
    if named is None:
        return term
    return f"{text[: named.end()]} {text[named.end() :]}"


def _linear_identifier_ids(conn, key: str | None, number: str) -> list[str]:
    """Ids whose identifier ends in ``-number``, and whose key is ``key`` when one is given.

    A bare number is every issue the later ACL and ``team`` clauses still allow. The workspace
    measured on 2026-10-22 had one team, so which team a bare number belongs to is unmeasured;
    dropping one of two visible issues numbered the same would be the guess that hides a match
    the caller can already see. ``teamId`` still narrows them, through the clause the search
    applies after this."""
    sql = (
        "SELECT id FROM linear_issues "
        "WHERE instr(identifier, '-') > 0 "
        "AND substr(identifier, instr(identifier, '-') + 1) = ?"
    )
    params: list = [number]
    if key is not None:
        sql += " AND lower(substr(identifier, 1, instr(identifier, '-') - 1)) = lower(?)"
        params.append(key)
    return [row[0] for row in conn.execute(sql, params)]


def search_linear_issues(
    conn,
    term: str,
    *,
    visible_ids=None,
    team=None,
    prefilter=None,
    include_comments=True,
    archived=False,
    order_by=None,
) -> tuple[list[tuple[str, float]], int]:
    """``searchIssues``: every matching issue as ``(id, score)`` in the order served, and the count
    ``totalCount`` reports.

    An issue matches when the term names its identifier (see :func:`_linear_search_identifier`,
    and :data:`_LINEAR_SEARCH_NUMBERS` for a run of numbers), when a word of the text
    :func:`_linear_search_words` gives starts a word of its title or description, read through
    the porter-stemmed index (measured 2026-10-22: `prob`, `pro` and `chil` matched where
    `robe` did not), each word a mark in :data:`_LINEAR_SEARCH_PARTED` joins to its neighbour
    read on its own, or, with ``include_comments``, when one of its comments contains a word.
    That count leaves ``prefilter`` out, as api.linear.app's did on 2026-10-22: a `filter`
    narrowed the nodes and left `totalCount` at the unfiltered total.

    ``score`` is 1 for an issue the term names, as real's was, and ``|bm25| / (1 + |bm25|)`` for an
    index match, so it falls between 0 and 1 and orders as the rank does; a comment-only match
    scores 0. Real's own word scores are not reproducible."""
    text = _linear_search_words(term)
    # `\w` without `_`, which parts two words as the other marks in `_LINEAR_SEARCH_PARTED` do.
    words = re.findall(r"[^\W_]+", text.lower())
    # Each kind of match is collected on its own and the candidates are scoped afterwards: an FTS
    # MATCH joined into a scan of the issues is re-run per issue.
    ranks: dict[str, float | None] = {}
    # A term in one pair of quotes is read as one word, as `_linear_search_words` records of an
    # identifier in quotes, so the marks in it part nothing.
    stripped = text.strip(_LINEAR_SEARCH_TRIMMED)
    quoted = len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in "\"'"
    phrases = [
        part.replace('"', '""')
        for chunk in text.lower().split()
        for part in ([chunk] if quoted else _LINEAR_SEARCH_PARTED.split(chunk))
        if re.search(r"\w", part)
    ]
    if phrases and _has_fts(conn, "linear"):
        match = " OR ".join(f'"{w}"*' for w in phrases)
        for row in conn.execute(
            "SELECT id, rank FROM linear_fts WHERE linear_fts MATCH ?", [match]
        ):
            ranks[row[0]] = row[1]
    elif words:
        found = " OR ".join("instr(lower(title || ' ' || content), ?) > 0" for _ in words)
        for row in conn.execute(f"SELECT id FROM linear_issues WHERE {found}", words):
            ranks[row[0]] = None
    if include_comments and words:
        found = " OR ".join("instr(lower(body), ?) > 0" for _ in words)
        for row in conn.execute(
            f"SELECT DISTINCT issue_id FROM linear_comments WHERE {found}", words
        ):
            ranks.setdefault(row[0], None)
    named = _linear_search_identifier(term)
    exact = set(_linear_identifier_ids(conn, *named)) if named is not None else set()
    if named is None and _LINEAR_SEARCH_NUMBERS.fullmatch(term):
        for number in term.split():
            exact.update(_linear_identifier_ids(conn, None, number))
    for issue_id in exact:
        ranks.setdefault(issue_id, None)
    where = " WHERE id IN (SELECT value FROM json_each(?))"
    params: list = [json.dumps(list(ranks))]
    if team is not None:
        where += " AND team = ?"
        params.append(team)
    where += _linear_archived(archived)
    clause, cparams = _acl_clause("linear", visible_ids=visible_ids)
    where += clause
    params += cparams
    total = conn.execute(f"SELECT COUNT(*) FROM linear_issues{where}", params).fetchone()[0]
    if prefilter:
        frag, fparams = prefilter
        where += f" AND {frag}"
        params += fparams
    sort = LINEAR_ORDER_COLUMNS[order_by] if order_by else "created_ts"
    rows = conn.execute(
        f"SELECT id, {sort} AS at, {LINEAR_UPDATED_EXPR} AS updated FROM linear_issues{where}",
        params,
    ).fetchall()
    # Newest first and then by id, as `_linear_order` sorts; without `order_by`, relevance first.
    rows.sort(key=lambda r: r["id"])
    rows.sort(key=lambda r: r["at"], reverse=True)
    if not order_by:
        # The issues the term names come first, the last updated first. Measured on api.linear.app
        # on 2026-11-06 over ten runs of numbers: `19 2` and `2 19` both answered KEY-2 ahead of
        # KEY-19, `22 3` KEY-22 ahead of KEY-3 and `1 22` KEY-1 ahead of KEY-22, whatever the
        # issues' numbers, creation or `sortOrder`.
        rows.sort(
            key=lambda r: (
                (0, -r["updated"]) if r["id"] in exact else (1, 0),
                ranks[r["id"]] is None,
                ranks[r["id"]] or 0,
            )
        )
    out = []
    for row in rows:
        rank = ranks[row["id"]]
        if row["id"] in exact:
            score = 1.0
        elif rank is not None:
            score = abs(rank) / (1 + abs(rank))
        else:
            score = 0.0
        out.append((row["id"], score))
    return out, total


def hubspot_associations(
    conn, from_id, to_type, *, after_to_id=None, visible_ids=None, limit=500
) -> list[sqlite3.Row]:
    """One page of associations from a CRM record to records of ``to_type``, ACL-scoped on the
    target. Keyset-paginated by ``to_id`` for the same reason the listings are: the API's cursor is
    the last record id the caller saw, and a record past the first page must stay reachable.

    No join to ``hubspot_objects``: ``to_id`` IS the served id the v4 payload's ``toObjectId``
    reports, so it is read straight off this row. Recomputing it from a hash would not do —
    hubspot's id is PROBED, so the raw hash can disagree with what the target resolves at.

    ``to_type`` may be several spellings of one type, as for ``list_hubspot_objects``: the corpus
    states the target's type in whichever spelling it likes."""
    types = [to_type] if isinstance(to_type, str) else list(to_type)
    sql = (
        "SELECT * FROM hubspot_associations WHERE from_id = ? "
        f"AND to_type IN ({','.join('?' * len(types))})"
    )
    params: list = [from_id, *types]
    if after_to_id is not None:
        sql += " AND CAST(to_id AS INTEGER) > CAST(? AS INTEGER)"
        params.append(after_to_id)
    clause, cparams = _acl_clause("hubspot", "hubspot_associations", visible_ids, cols=("to_id",))
    sql += clause + " ORDER BY CAST(to_id AS INTEGER), to_id LIMIT ?"
    params += cparams + [limit]
    return conn.execute(sql, params).fetchall()


def hubspot_owner_rows(conn) -> list[sqlite3.Row]:
    """One row per author of a CRM record: the name the corpus gave them, the distinct
    `hubspot_owner_id` values made of digits alone that their records state, comma-separated, and
    the earliest and latest of their records' times. Unscoped by ACL, since HubSpot's owners are
    the portal's users and every key reads them."""
    return conn.execute(
        "SELECT author_email, MAX(owner_display) AS owner_display, "
        "GROUP_CONCAT(DISTINCT CASE WHEN sid <> '' AND sid NOT GLOB '*[^0-9]*' THEN sid END) "
        "AS stated_ids, MIN(created_ts) AS created_ts, "
        "MAX(COALESCE(updated_ts, created_ts)) AS updated_ts FROM ("
        "SELECT *, CAST(json_extract(properties, '$.hubspot_owner_id') AS TEXT) AS sid "
        "FROM hubspot_objects) GROUP BY author_email ORDER BY author_email"
    ).fetchall()


def hubspot_property_rows(conn, object_type, visible_ids=None) -> sqlite3.Cursor:
    """The stored properties, times and author of every record of ``object_type`` the caller may
    read, archived ones included, in id order. ``object_type`` may be several spellings of one
    type."""
    types = [object_type] if isinstance(object_type, str) else list(object_type)
    clause, cparams = _acl_clause("hubspot", visible_ids=visible_ids)
    return conn.execute(
        "SELECT properties, created_ts, updated_ts, author_email FROM hubspot_objects "
        f"WHERE object_type IN ({','.join('?' * len(types))}) AND properties IS NOT NULL"
        f"{clause} ORDER BY id",
        [*types, *cparams],
    )


def hubspot_lists(conn, visible_ids=None) -> list[sqlite3.Row]:
    """Each static list with a live member the caller may read, by the object type and name the
    corpus wrote: how many such members it has, and the earliest and latest of their creation
    times."""
    clause, cparams = _acl_clause("hubspot", "m", visible_ids, cols=("record_id",))
    return conn.execute(
        "SELECT m.object_type, m.list_name, COUNT(*) AS size, MIN(o.created_ts) AS first_ts, "
        "MAX(o.created_ts) AS last_ts FROM hubspot_list_members m "
        "JOIN hubspot_objects o ON o.id = m.record_id "
        f"WHERE o.archived IS NULL{clause} GROUP BY m.object_type, m.list_name",
        cparams,
    ).fetchall()


def hubspot_list_members(
    conn, object_type, list_name, *, after=None, before=None, visible_ids=None, limit=100
) -> list[sqlite3.Row]:
    """One page of a static list's live members the caller may read, ordered by record id as a
    number: ascending past ``after``, or descending below ``before`` when only that is given."""
    types = [object_type] if isinstance(object_type, str) else list(object_type)
    sql = (
        "SELECT m.record_id, o.created_ts FROM hubspot_list_members m "
        "JOIN hubspot_objects o ON o.id = m.record_id "
        f"WHERE m.object_type IN ({','.join('?' * len(types))}) AND m.list_name = ? "
        "AND o.archived IS NULL"
    )
    params: list = [*types, list_name]
    descending = after is None and before is not None
    if after is not None:
        sql += " AND CAST(m.record_id AS INTEGER) > ?"
        params.append(after)
    elif before is not None:
        sql += " AND CAST(m.record_id AS INTEGER) < ?"
        params.append(before)
    clause, cparams = _acl_clause("hubspot", "m", visible_ids, cols=("record_id",))
    sql += clause + f" ORDER BY CAST(m.record_id AS INTEGER) {'DESC' if descending else 'ASC'}"
    sql += " LIMIT ?"
    params += cparams + [limit]
    return conn.execute(sql, params).fetchall()


def list_drive_folder(
    conn, folder, visible_ids=None, limit=100, offset=0, trash=False
) -> list[sqlite3.Row]:
    """The files directly in a Drive folder, with the trashed ones ``trash`` keeps (see
    `_drive_trash`), newest first by :data:`DRIVE_MODIFIED`, ties by id — SQL-scoped +
    SQL-paginated, so listing a big folder costs one page of rows per request, not a full-corpus
    scan on every page."""
    params: list = [folder]
    sql = _drive_trash(
        f"SELECT * FROM {merged_source(conn, 'google_drive')} WHERE folder = ?", params, trash
    )
    clause, cparams = _acl_clause("google_drive", visible_ids=visible_ids)
    sql += clause + f" ORDER BY {DRIVE_MODIFIED} DESC, id LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


def drive_name_fold(title: str) -> str:
    """A Drive file name as ``name contains`` compares it — measured 2026-09-14 against real Drive.

    Real folds case across the alphabet (``contains 'élan'`` and ``'ÉLAN'`` both find ``Élan
    Vital``) and compatibility forms (``'finance'`` finds ``ﬁnance deck``, ``'istanbul'`` finds
    ``İstanbul``), but not ``ß`` (``'strasse'`` does NOT find ``Straße Plan``) and not accents
    (``'elan'`` does not find ``Élan``). NFKC then ``lower()`` is that rule, with the one seam
    ``lower()`` leaves: a dotted capital I lowers to ``i`` plus a combining dot, which real reads
    as ``i``. ``str.casefold`` is not this rule — it folds ``ß`` to ``ss`` and keeps the dot.

    Stored on the row at import (``gdrive_files.title_fold``) and applied to the needle at query
    time, so the SQL candidate set and the Python evaluator compare the same text.
    """
    return unicodedata.normalize("NFKC", title).lower().replace("i\u0307", "i")


def list_drive_by_name(
    conn,
    name,
    container=None,
    visible_ids=None,
    limit=100_000,
    offset=0,
    *,
    exact=False,
    trash=False,
) -> list[sqlite3.Row]:
    """Drive files whose title matches ``name``, optionally within a folder, less the trashed ones
    `_drive_trash` drops for ``trash`` — the SQL path for a name lookup, which otherwise listed the
    WHOLE corpus (~25k rows, ~1.6s) to compare in Python. ``exact`` is Drive's ``name = 'X'``;
    without it, ``name contains 'X'``.

    Each is the comparison real Drive makes, measured 2026-09-14, so the rows this returns are the
    rows the evaluator accepts — not a superset it narrows. ``name =`` folds case for ASCII letters
    only (``'ÉLAN VITAL'`` finds ``Élan Vital``, ``'élan vital'`` and ``'strasse plan'`` do not),
    which is exactly SQLite's LIKE with no wildcards. ``name contains`` folds more, so it compares
    :func:`drive_name_fold` of the needle against the ``title_fold`` the importer stored. LIKE
    wildcards in the needle are escaped so they stay literal."""
    if exact:
        needle = _like_escape(name)
        # SQLite LIKE is case-insensitive for ASCII and exact elsewhere — real's `name =` rule;
        # no lower() wrapper, which would force a per-row scan.
        sql = f"SELECT * FROM {merged_source(conn, 'google_drive')} WHERE title LIKE ? ESCAPE '\\'"
        params: list = [needle]
    else:
        needle = _like_escape(drive_name_fold(name))
        sql = f"SELECT * FROM {merged_source(conn, 'google_drive')} WHERE title_fold LIKE ? ESCAPE '\\'"
        params = [f"%{needle}%"]
    sql = _drive_trash(sql, params, trash)
    if container is not None:
        sql += " AND folder = ?"
        params.append(container)
    clause, cparams = _acl_clause("google_drive", visible_ids=visible_ids)
    sql += clause + " LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


def count_drive_folder(conn, folder, visible_ids=None, trash=False) -> int:
    """How many files `list_drive_folder` lists for the same arguments."""
    params: list = [folder]
    sql = _drive_trash(
        f"SELECT COUNT(*) FROM {merged_source(conn, 'google_drive')} WHERE folder = ?",
        params,
        trash,
    )
    clause, cparams = _acl_clause("google_drive", visible_ids=visible_ids)
    sql += clause
    params += cparams
    return conn.execute(sql, params).fetchone()[0]


def drive_folder_has_visible(conn, folder, visible_ids=None) -> bool:
    """Whether the caller can see any file in a folder — a ``LIMIT 1`` existence check (stops at
    the first visible file), so deciding which folders to surface is a couple of cheap probes."""
    clause, params = _acl_clause("google_drive", visible_ids=visible_ids)
    sql = f"SELECT 1 FROM {merged_source(conn, 'google_drive')} WHERE folder = ?{clause} LIMIT 1"
    return conn.execute(sql, [folder, *params]).fetchone() is not None


def _drive_trash(sql: str, params: list, trash) -> str:
    """``sql`` keeping the trashed Drive files ``trash`` names: each of them when it is True, none
    when it is False or empty, and when it is an address the ones whose ``author_email`` is that
    address, ASCII letters folded as SQLite's ``lower()`` folds them. At most one bound value
    whatever the corpus holds, so a listing never runs into SQLite's limit on bound variables."""
    if trash is True:
        return sql
    if not trash:
        return sql + " AND COALESCE(trashed, 0) = 0"
    params.append(trash)
    return sql + " AND (COALESCE(trashed, 0) = 0 OR lower(COALESCE(author_email, '')) = lower(?))"


# Real Drive never reports a native Docs-editors file (a Doc, Sheet or Slide deck) under 1024 bytes:
# measured 2026-10-26 against Drive v3 across 80 native files, the smallest `size` was 1024 and an
# empty spreadsheet reported 1024 too. A blank Doc is the exception: measured 2026-10-29, a Doc
# `documents.create` made reported a `size` and `quotaBytesUsed` of 1, 2 and 20 seconds on.
DRIVE_NATIVE_MIN_BYTES = 1024
DRIVE_BLANK_DOC_BYTES = 1
# The subtypes that floor applies to, and the subtype a Drive row stored without one is served as.
DRIVE_NATIVE_SUBTYPES = ("document", "spreadsheet", "presentation")
DRIVE_DEFAULT_SUBTYPE = "document"


def drive_file_bytes(subtype: str | None, content: str | None) -> int:
    """The ``size`` and ``quotaBytesUsed`` a non-folder Drive file serves: its UTF-8 byte length,
    floored at :data:`DRIVE_NATIVE_MIN_BYTES` for a native file other than a blank Doc, which is
    :data:`DRIVE_BLANK_DOC_BYTES`. :func:`drive_usage_bytes` sums the same in SQL."""
    nbytes = len((content or "").encode("utf-8"))
    subtype = subtype or DRIVE_DEFAULT_SUBTYPE
    if subtype == "document" and not nbytes:
        return DRIVE_BLANK_DOC_BYTES
    if subtype in DRIVE_NATIVE_SUBTYPES:
        return max(nbytes, DRIVE_NATIVE_MIN_BYTES)
    return nbytes


def drive_usage_bytes(conn, visible_ids=None) -> tuple[int, int]:
    """``(bytes stored, bytes in the trash)`` over the Drive files this caller can see — what
    ``about.get`` serves as ``storageQuota``. One query, so the quota costs a single scan.

    ``length(CAST(content AS BLOB))`` is deliberate: SQLite's ``length()`` on a TEXT column counts
    CHARACTERS, while the ``size`` every file resource carries is ``len(content.encode("utf-8"))``.
    Without the cast a corpus holding any non-ASCII text reports a quota smaller than the sum of
    the sizes the same caller reads out of ``files.list`` — a divergence no client could explain.

    A native file counts what its ``size`` carries (:func:`drive_file_bytes`), so the quota stays
    the sum of the sizes ``files.list`` serves."""
    from backlot import overlay

    raw = "COALESCE(length(CAST(content AS BLOB)), 0)"
    subtype = f"COALESCE(NULLIF(subtype, ''), '{DRIVE_DEFAULT_SUBTYPE}')"
    native = ", ".join(f"'{s}'" for s in DRIVE_NATIVE_SUBTYPES)
    # a written document's own `size` (`gdrive_doc_written`), which only a write stores
    written, join = "", ""
    if overlay.is_attached(conn):
        written = "WHEN _written.bytes IS NOT NULL THEN _written.bytes "
        join = " LEFT JOIN ov.gdrive_doc_bodies AS _written ON _written.file_id = gdrive_files.id"
    nbytes = (
        f"(CASE {written}WHEN {subtype} = 'document' AND {raw} = 0 THEN {DRIVE_BLANK_DOC_BYTES} "
        f"WHEN {subtype} IN ({native}) THEN MAX({raw}, {DRIVE_NATIVE_MIN_BYTES}) ELSE {raw} END)"
    )
    sql = (
        f"SELECT COALESCE(SUM({nbytes}), 0), "
        f"COALESCE(SUM(CASE WHEN COALESCE(trashed, 0) = 1 THEN {nbytes} ELSE 0 END), 0) "
        f"FROM {merged_source(conn, 'google_drive')}{join} WHERE 1=1"
    )
    clause, params = _acl_clause("google_drive", visible_ids=visible_ids)
    total, trashed = conn.execute(sql + clause, params).fetchone()
    return int(total), int(trashed)


def gdrive_by_id(conn, file_id, visible_ids=None) -> sqlite3.Row | None:
    """One Drive file by the id `files.get` / `.export` / `.permissions` resolve --
    the model is gmail_by_id/notion_by_id: this table's PRIMARY KEY, assigned at import and read
    straight through the ACL clause."""
    clause, cp = _acl_clause("google_drive", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM {merged_source(conn, 'google_drive')} WHERE id = ?{clause}",
        [file_id, *cp],
    ).fetchone()


def gdrive_created_ids(conn, file_id: str | None = None) -> set[str]:
    """The ids of the files created during this server's lifetime, of ``file_id`` alone when it
    is given. An overlay row alone does not say so: a write to a corpus file copies it there, so
    every corpus id is left out."""
    from backlot import overlay

    if not overlay.is_attached(conn):
        return set()
    where, args = (" AND f.id = ?", [file_id]) if file_id is not None else ("", [])
    return {
        r[0]
        for r in conn.execute(
            "SELECT f.id FROM ov.gdrive_files f "
            "WHERE NOT EXISTS (SELECT 1 FROM main.gdrive_files m WHERE m.id = f.id)" + where,
            args,
        )
    }


def gdrive_sheets_for(conn, file_id: str) -> list[sqlite3.Row]:
    """A spreadsheet's sheets in index order, or an empty list when it states no grid.

    No ACL clause: every caller has already resolved the file through :func:`gdrive_by_id`, which
    enforces visibility, and a sheet is not separately grantable -- reading one is reading the file
    it belongs to."""
    return parts_for(conn, "google_drive", "gdrive_sheets", (file_id,), order_by="sheet_index")


def gdrive_replace_sheets(conn, file_id: str, rows) -> None:
    """Set a file's sheets to exactly ``rows`` -- ``(sheet_index, sheet_id, title, grid)`` each.

    DELETE then INSERT, because the file's own row upserts: an ``--append`` re-importing a document
    leaves the gdrive_files row updated in place, so adding to the sheets would double a workbook
    that kept its sheets and would keep serving one that lost a sheet. Replacing wholesale makes a
    re-import idempotent, which is the same guarantee the row-level upsert gives."""
    conn.execute("DELETE FROM gdrive_sheets WHERE file_id = ?", [file_id])
    conn.executemany(
        "INSERT INTO gdrive_sheets (file_id, sheet_index, sheet_id, title, grid) "
        "VALUES (?, ?, ?, ?, ?)",
        [(file_id, *r) for r in rows],
    )


def gdrive_doc_for(conn, file_id: str) -> dict | None:
    """A document as `backlot.gdocs` stores it, or None when it states no structure. No ACL
    clause, for the reason :func:`gdrive_sheets_for` gives."""
    rows = parts_for(conn, "google_drive", "gdrive_doc_bodies", (file_id,), order_by="file_id")
    return json.loads(rows[0]["document"]) if rows else None


def gdrive_doc_revision(conn, file_id: str) -> int:
    """How many `documents.batchUpdate` calls a document has taken: 0 until its first."""
    rows = parts_for(conn, "google_drive", "gdrive_doc_bodies", (file_id,), order_by="file_id")
    return rows[0]["revision"] if rows else 0


def gdrive_doc_written(conn, file_id: str) -> tuple[int, int] | None:
    """The Drive ``size`` and ``version`` a document serves once `documents.batchUpdate` has
    written it, or None before its first write."""
    rows = parts_for(conn, "google_drive", "gdrive_doc_bodies", (file_id,), order_by="file_id")
    if not rows or rows[0]["bytes"] is None:
        return None
    return rows[0]["bytes"], rows[0]["version"]


def gdrive_replace_doc(conn, file_id: str, document: dict | None) -> None:
    """Set a file's stored document to ``document``, or to none, so a re-import that stops stating
    its structure stops serving it."""
    conn.execute("DELETE FROM gdrive_doc_bodies WHERE file_id = ?", [file_id])
    if document is not None:
        conn.execute(
            "INSERT INTO gdrive_doc_bodies (file_id, document) VALUES (?, ?)",
            [file_id, json.dumps(document, ensure_ascii=False)],
        )


# A Gmail thread is listed once, under its root. ``thread_id`` holds the ROOT'S OWN served id (see
# the google router's ``_gmail_ids``), so a root is the row that is its own thread — or states no
# thread at all, which a lone message does.
_GMAIL_ROOT = " AND (thread_id IS NULL OR thread_id = id)"


def has_visible_document(conn, source_type, container=None, visible_ids=None) -> bool:
    """Whether the caller can read at least one document in ``container``.

    The yes/no form of :func:`count_documents`, for callers that only need existence: no ORDER BY
    and ``LIMIT 1``, so SQLite stops at the first row the ACL admits instead of walking the whole
    container to total it. A Jira project listing asks this once per project, where counting each
    one in full grows with issues-per-project for an answer that never uses the number.

    ``visible_ids`` keeps :func:`_acl_clause`'s three states, the empty set included: an anonymous
    caller reaches nothing, so every container answers False rather than True.
    """
    tbl = merged_source(conn, source_type)
    sql = f"SELECT 1 FROM {tbl} WHERE 1=1"
    params: list = []
    sql = _scope(sql, params, grouping_col(source_type), container, None, None)
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    sql += clause + " LIMIT 1"
    return conn.execute(sql, params + cparams).fetchone() is not None


def count_documents(
    conn,
    source_type,
    container=None,
    visible_ids=None,
    author_email=None,
    state=None,
    roots_only=False,
    title=None,
    subtype=None,
    trash=True,
) -> int:
    # state: only valid for source_type="github" — it's the only items table with a `state`
    # column; passing it for any other source_type raises sqlite3.OperationalError. trash is
    # list_documents', and roots_only counts gmail THREADS rather than messages. It has to track
    # list_documents': a count that includes rows the listing drops makes nextPageToken lie.
    tbl = merged_source(conn, source_type)
    sql = f"SELECT COUNT(*) FROM {tbl} WHERE 1=1"
    params: list = []
    sql = _scope(sql, params, grouping_col(source_type), container, author_email)
    if state is not None:
        sql += " AND COALESCE(state, 'open') = ?"
        params.append(state)
    sql = _drive_trash(sql, params, trash)
    if roots_only:
        sql += _GMAIL_ROOT
    if title is not None:
        sql += " AND title = ? COLLATE NOCASE"
        params.append(title)
    if subtype is not None:
        sql += " AND COALESCE(subtype, 'page') = ?"
        params.append(subtype)
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    sql += clause
    params += cparams
    return conn.execute(sql, params).fetchone()[0]


def get_document(conn, source_type, *ident, visible_ids=None) -> sqlite3.Row | None:
    """One document by the id it is served under. ``ident`` is positional against the source's
    :func:`id_columns`, so it is one value for the nine sources keyed on a single column and two
    for slack (channel, ts), s3 (bucket, key) and github (repo, number). A wrong arity raises
    rather than silently matching on a prefix of the key, which would return an arbitrary row of
    the right container."""
    key = id_columns(source_type)
    if len(ident) != len(key):
        raise ValueError(
            f"get_document: {source_type!r} is identified by {key}, so it takes "
            f"{len(key)} value(s), not {len(ident)}"
        )
    tbl = merged_source(conn, source_type)
    sql = f"SELECT * FROM {tbl} WHERE " + " AND ".join(f"{c} = ?" for c in key)
    params: list = list(ident)
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    sql += clause
    params += cparams
    return conn.execute(sql, params).fetchone()


# --- fireflies ------------------------------------------------------------------
# Fireflies pages with `limit`/`skip` (offset-based, capped at 50 by the API) rather than a Relay
# connection, so these take a plain limit/offset and there is no cursor to keep stable.

# The API's `scope` decides WHICH text a `keyword` is matched against. `content` is the
# transcript's sentences concatenated, so "sentences" is a match on content and needs no join.
_FF_SCOPE_COLS = {"title": ("title",), "sentences": ("content",), "all": ("title", "content")}


def fireflies_scope_columns(scope: str | None) -> tuple[str, ...] | None:
    """The columns a `scope` searches: its entry in ``_FF_SCOPE_COLS`` as spelled, the ``"all"``
    entry when it is left out (None), or None when it has no entry."""
    if scope is None:
        return _FF_SCOPE_COLS["all"]
    return _FF_SCOPE_COLS.get(scope)


def _fireflies_where(
    *,
    channel=None,
    host_email=None,
    organizers=None,
    participants=None,
    title=None,
    from_ts=None,
    to_ts=None,
    keyword=None,
    scope=None,
    visible_ids=None,
) -> tuple[str, list]:
    sql = " WHERE 1=1"
    params: list = []
    if channel is not None:
        sql += " AND channel = ?"
        params.append(channel)
    # `host_email` and `organizers` match an address as written, not case-folded. Measured against
    # api.fireflies.ai on 2026-10-10 over a workspace whose owner organized both of its meetings,
    # which serve `host_email: null`: the owner's address as served found both under `host_email`
    # and `organizer_email`, and none came back with all of it, its local part, its domain or only
    # its first letter upper-cased, while `participant_email` folds case. That workspace's organizer
    # and participant addresses are all lower-case, so these requests cannot tell an exact match
    # from one that folds the stored side alone.
    if host_email:
        sql += " AND author_email = ?"
        params.append(host_email)
    if organizers:
        # `organizer_email` is null when the organizer IS the host, which is the common case, so
        # the filter has to consider both — otherwise organizing a meeting you also hosted would
        # not match your own address.
        marks = ", ".join("?" for _ in organizers)
        sql += f" AND COALESCE(organizer_email, author_email) IN ({marks})"
        params += list(organizers)
    for email in participants or []:
        # `participants` is a JSON array column; json_each is the exact membership test (a LIKE on
        # the serialized text would match an address that is merely a substring of another).
        sql += (
            " AND EXISTS (SELECT 1 FROM json_each(fireflies_transcripts.participants) "
            "WHERE lower(json_each.value) = ?)"
        )
        params.append(email.lower())
    if title:
        # `transcripts(title:)` matches a case-insensitive SUBSTRING, which the live API
        # demonstrates: "tes" and "TEST" both return the meeting titled "test". Distinct from
        # `keyword`, which `scope` can point at sentences.
        #
        # LIKE and nothing around it, the same expression list_gdrive_files_by_name documents:
        # SQLite folds ASCII case here and SQLite's own `lower()` folds no more, so wrapping both
        # sides in it is a measured no-op. A cased non-ASCII letter therefore matches
        # case-sensitively; the SDL says so rather than leaving a client to find out. Folding it
        # too would mean a Python callback per row, which is 40% on the content scan `keyword`
        # runs, for one title in the 10,173-transcript bench corpus — and that one matches either
        # way.
        sql += " AND title LIKE ? ESCAPE '\\'"
        params.append(f"%{_like_escape(title)}%")
    if from_ts is not None:
        sql += " AND created_ts >= ?"
        params.append(from_ts)
    if to_ts is not None:
        sql += " AND created_ts <= ?"
        params.append(to_ts)
    if keyword:
        cols = fireflies_scope_columns(scope) or ("title", "content")
        sql += " AND (" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")"
        params += [f"%{_like_escape(keyword)}%" for _ in cols]
    clause, cparams = _acl_clause("fireflies", visible_ids=visible_ids)
    return sql + clause, params + cparams


def list_fireflies_transcripts(
    conn,
    *,
    channel=None,
    host_email=None,
    organizers=None,
    participants=None,
    title=None,
    from_ts=None,
    to_ts=None,
    keyword=None,
    scope=None,
    visible_ids=None,
    limit=50,
    offset=0,
) -> list[sqlite3.Row]:
    """One page of transcripts, newest first — the order the real API returns them in.

    The ORDER BY carries its ``id`` tiebreak so it is TOTAL, and the tiebreak runs DESC WITH the
    sort key rather than against it: either direction is valid for an arbitrary tiebreak, but a
    uniform one is a backwards index scan while a mixed one is a temp b-tree over the whole table.
    """
    where, params = _fireflies_where(
        channel=channel,
        host_email=host_email,
        organizers=organizers,
        participants=participants,
        title=title,
        from_ts=from_ts,
        to_ts=to_ts,
        keyword=keyword,
        scope=scope,
        visible_ids=visible_ids,
    )
    return conn.execute(
        f"SELECT * FROM fireflies_transcripts{where} ORDER BY created_ts DESC, id DESC "
        f"LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()


def count_fireflies_transcripts(conn, **kw) -> int:
    where, params = _fireflies_where(**kw)
    return conn.execute(f"SELECT COUNT(*) FROM fireflies_transcripts{where}", params).fetchone()[0]


def fireflies_transcript_by_id(conn, transcript_id, visible_ids=None) -> sqlite3.Row | None:
    """Resolve the API-facing transcript id to its row. Unlike Linear's identifier this IS
    unique — it is this table's PRIMARY KEY — so there is no first-match ambiguity."""
    sql = "SELECT * FROM fireflies_transcripts WHERE id = ?"
    clause, cparams = _acl_clause("fireflies", visible_ids=visible_ids)
    return conn.execute(sql + clause, [transcript_id] + cparams).fetchone()


def fireflies_channel_exists(conn, channel_id, visible_ids=None) -> bool:
    """Whether channel ``channel_id`` holds a transcript ``visible_ids`` lets the caller read."""
    clause, cparams = _acl_clause("fireflies", visible_ids=visible_ids)
    sql = "SELECT 1 FROM fireflies_transcripts WHERE channel = ?"
    return conn.execute(sql + clause + " LIMIT 1", [channel_id] + cparams).fetchone() is not None


def fireflies_speakers(conn, transcript_ids) -> dict[str, list[sqlite3.Row]]:
    """The numbered speakers of each transcript, as ``{transcript_id: [row, ...]}`` in number
    order — each row carrying ``speaker_id`` and ``speaker_name``.

    Fireflies numbers speakers WITHIN a meeting and reports that number on both `Sentence` and
    `AnalyticsSpeaker`, so the roster comes from the rows that already state it rather than from a
    position in the analytics JSON, which carries no number of its own.

    One entry per NUMBER, which is what Fireflies assigns: two runs diarization gave no label are
    two speakers, and keying the roster on the name instead would collapse them into one and leave
    `Sentence.speaker_id` naming a speaker the roster does not list. Where one number does carry
    several labels, the first the transcript uses is served — with exactly one ``min()`` aggregate,
    SQLite takes the bare ``speaker_name`` from the row that minimum came from.

    Batched over a page of ids: `Transcript.speakers` and `analytics.speakers` are resolved per
    transcript, so a per-transcript read is one statement per row of the page and two when both
    fields are selected. Every requested id gets an entry, so a transcript whose sentences carry no
    number reads as an empty roster rather than as a missing key.
    """
    ids = list(transcript_ids)
    out: dict[str, list[sqlite3.Row]] = {t: [] for t in ids}
    if not ids:
        return out
    marks = ", ".join("?" for _ in ids)
    # Seeks each transcript over idx_fireflies_sentences_doc rather than scanning the table.
    rows = conn.execute(
        "SELECT transcript_id, speaker_id, speaker_name, MIN(seq) AS first_seq "
        f"FROM fireflies_sentences WHERE transcript_id IN ({marks}) AND speaker_id IS NOT NULL "
        "GROUP BY transcript_id, speaker_id ORDER BY transcript_id, speaker_id",
        ids,
    )
    for r in rows:
        out[r["transcript_id"]].append(r)
    return out


def fireflies_channel_members(conn, channel, visible_ids=None) -> list[sqlite3.Row]:
    """A channel's roster: everyone who took part in a meeting in it the caller may read.

    Membership is the per-channel signal the corpus actually carries — the same choice
    slack_channel_member_emails documents. Answering with the channel's ACL group instead would
    give every channel sharing a group the same members, which the real API cannot produce.

    ACL'd from a different position than that function, though: a Slack channel's membership is
    org-visible by construction, while a fireflies transcript is granted per document and
    `transcripts` honours that. An aggregate over the channel's meetings therefore needs the same
    clause, or the roster names the participants of meetings the caller was denied — and, by
    carrying an address no visible meeting mentions, states that such a meeting exists."""
    sql = (
        "SELECT DISTINCT je.value AS email, p.display_name AS display_name "
        "FROM fireflies_transcripts t, json_each(t.participants) je "
        "LEFT JOIN principals p ON lower(p.email) = lower(je.value) "
        "WHERE t.channel = ?"
    )
    clause, cparams = _acl_clause("fireflies", "t", visible_ids=visible_ids)
    return conn.execute(sql + clause + " ORDER BY je.value", [channel] + cparams).fetchall()


def fireflies_sentences(conn, transcript_id) -> list[sqlite3.Row]:
    """A transcript's sentences in order. No ACL clause: the caller has already been cleared for
    the parent transcript, and a sentence is not independently addressable."""
    return conn.execute(
        "SELECT * FROM fireflies_sentences WHERE transcript_id = ? ORDER BY seq", (transcript_id,)
    ).fetchall()


# --- full-text search (FTS5) ----------------------------------------------------
# A single FTS5 index over every source's title+content, so search is fast even on the
# millions-of-rows augmented corpus (a LIKE scan would be a full-table scan). Built by the
# importers via build_fts(); search falls back to LIKE if the index/FTS5 isn't present.


def _fts5_ok(conn) -> bool:
    # A savepoint, rolled back rather than dropped: the probe table is not committed, and a
    # transaction the caller holds open stays open.
    conn.execute("SAVEPOINT fts_probe")
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x)")
        return True
    except sqlite3.OperationalError as e:
        # `no such module: fts5` is SQLite's answer for a module it was not built with (the text a
        # made-up module name gets on SQLite 3.50.4, 2026-11-09), and the one error that means the
        # LIKE fallback; any other is raised. A file that cannot grow answers the probe with
        # `fts5: error creating shadow table _fts_probe_data: database or disk is full` (same
        # SQLite): the FTS5 wrapper around SQLITE_FULL.
        if str(e) == "no such module: fts5":
            return False
        raise
    finally:
        # An error SQLite answers by rolling the whole transaction back, an interrupt for one,
        # takes the savepoint with it, leaving nothing to roll back to or release.
        if conn.in_transaction:
            conn.execute("ROLLBACK TO fts_probe")
            conn.execute("RELEASE fts_probe")


def _has_fts(conn, source_type: str) -> bool:
    """Whether THIS source's FTS index exists. Per-source rather than corpus-wide: one missing
    index now falls only its own source back to the LIKE path, instead of every source."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (_fts_table(source_type),),
        ).fetchone()
        is not None
    )


# Each source's terms live in their OWN FTS index. The split exists for one substantive reason:
# bm25's IDF is computed over whatever table the term is in, so a shared index makes how a term
# ranks INSIDE one source depend on how often it appears in the others. Per-source indexes make
# each vendor's ranking a function of that vendor's corpus alone, which is what the real products
# do — measured, a two-term query reorders (see the commit that added `jira_fts`).
#
# It was deliberately NOT justified by scan cost. The shared `docs_fts` this replaced carried an
# INDEXED `src` tag, so a scoped search already intersected posting lists rather than ranking
# every source and post-filtering; that had been solved when the tag was added.
FTS_TABLE = {src: f"{src}_fts" for src in SOURCE_TABLE}


def _fts_table(source_type: str) -> str:
    """The FTS table a source's terms live in. Raises for an unknown source rather than defaulting,
    the same way ``table()`` does — a silent default here would search the wrong corpus."""
    try:
        return FTS_TABLE[source_type]
    except KeyError:
        raise ValueError(f"unknown source_type {source_type!r}")


# Sources with no `title` column. The FTS index keeps a `title` column for every source so its shape
# and the queries over it stay uniform; for these it is fed a constant.
# A Teams message has a `subject`, null where the corpus states none, and a corpus is not asked for
# a title it has no use for — so the column is a nullable service field, not the shared `title`,
# and this source indexes `content` alone the way slack does.
TITLELESS = frozenset({"slack", "msteams"})


def title_expr(source_type: str, alias: str = "") -> str:
    """SQL for a source's title, `''` where the table has no such column — for the LIKE fallback,
    whose one statement covers every source."""
    if source_type in TITLELESS:
        return "''"
    return f"{alias}.title" if alias else "title"


def _fts_text_columns(source_type: str) -> tuple[str, ...]:
    """The text columns a source's index holds — `content`, and `title` where the table has one."""
    return ("content",) if source_type in TITLELESS else ("title", "content")


def build_fts(conn) -> bool:
    """(Re)build every source's FTS index. No-op (False) without FTS5 — search then uses the LIKE
    fallback.

    One index per source, each holding only that source's rows: no `src` tag column, because there
    is nothing else in the table to tell apart and the tag's own token would contribute to every
    doc's length and bm25 score for no purpose."""
    if not _fts5_ok(conn):
        return False
    # porter stemming (over unicode61) so a search matches morphological variants the way real
    # Slack/Gmail search do — "deletion" finds "deletions", "embedding" finds "embeddings".
    #
    # Commit per source rather than once at the end: on an in-place rebuild of a large DB this
    # keeps each writer lock window to one source's index, so a concurrent reader (the live
    # server, with a busy_timeout) rides through instead of blocking on a single multi-GB commit.
    for src, tbl in SOURCE_TABLE.items():
        fts = _fts_table(src)
        # The index carries the source's OWN identifier columns, so the join back to the doc
        # table is on the same key that table is now stored under. They are UNINDEXED: FTS5 must
        # not tokenize an id, but it DOES preserve the value's type, so an integer github number
        # comes back an integer and matches its INTEGER column rather than the string '7'.
        key = ", ".join(id_columns(src))
        decl = ", ".join(f"{c} UNINDEXED" for c in id_columns(src))
        cols = ", ".join(_fts_text_columns(src))
        if not conn.in_transaction:  # the DROP, the CREATE and the INSERT as one commit, not three
            conn.execute("BEGIN")
        conn.execute(f"DROP TABLE IF EXISTS {fts}")
        conn.execute(
            f"CREATE VIRTUAL TABLE {fts} USING fts5({decl}, {cols}, tokenize='porter unicode61')"
        )
        conn.execute(f"INSERT INTO {fts}({key}, {cols}) SELECT {key}, {cols} FROM {tbl}")
        conn.commit()
    return True


def fts_add_docs(conn, source_type: str, doc_keys: list) -> int:
    """Incrementally (re)index specific docs in this source's FTS index — delete-then-insert per
    document so it is idempotent (an upsert). Used by append imports so a small add doesn't trigger
    a full rebuild. No-op (returns 0) if that index isn't present or ``doc_keys`` is empty.

    Each entry is one document's key, positional against :func:`id_columns`: a bare value for the
    nine single-column sources, a tuple for slack / s3 / github. The match is a row-value
    ``IN (VALUES ...)``, which is one lookup per document at either arity."""
    if not doc_keys or not _has_fts(conn, source_type):
        return 0
    tbl, fts = table(source_type), _fts_table(source_type)
    cols = id_columns(source_type)
    key = ", ".join(cols)
    n = 0
    # Chunked to stay under SQLite's variable limit — which counts VALUES, not rows, so the chunk
    # shrinks with the arity of the key rather than staying at a flat 900.
    per_chunk = max(1, 900 // len(cols))
    rows = [k if isinstance(k, tuple) else (k,) for k in doc_keys]
    for i in range(0, len(rows), per_chunk):
        chunk = rows[i : i + per_chunk]
        values = ",".join("(" + ",".join("?" for _ in cols) + ")" for _ in chunk)
        flat = [v for row in chunk for v in row]
        conn.execute(f"DELETE FROM {fts} WHERE ({key}) IN (VALUES {values})", flat)
        text_cols = ", ".join(_fts_text_columns(source_type))
        conn.execute(
            f"INSERT INTO {fts}({key}, {text_cols}) "
            f"SELECT {key}, {text_cols} FROM {tbl} WHERE ({key}) IN (VALUES {values})",
            flat,
        )
        n += len(chunk)
    conn.commit()
    return n


def _fts_join(source_type: str, alias: str) -> str:
    """The ON clause tying a source's FTS index back to its doc table — every identifier column,
    since the index carries the same key the table is stored under."""
    fts = _fts_table(source_type)
    return " AND ".join(f"{alias}.{c} = {fts}.{c}" for c in id_columns(source_type))


def _fts_match(query: str, phrase: bool = False) -> str:
    """A safe FTS5 MATCH string: alnum tokens, each quoted and ANDed. ``phrase=True`` requires the
    tokens ADJACENT, for grep-style callers whose pattern is a literal — an AND would bury the exact
    match under docs that merely contain all the words scattered.

    Takes no source: each source has its own index, so the caller picks the table (`_fts_table`) and
    there is nothing left for the match string to exclude."""
    toks = re.findall(r"\w+", (query or "").lower())
    if not toks:
        return ""
    return (
        ('"' + " ".join(toks) + '"')
        if (phrase and len(toks) > 1)
        else " AND ".join(f'"{t}"' for t in toks)
    )


def _fts_relevance_order(source_type: str, query, tbl: str = "t") -> tuple[str, list]:
    """Relevance ordering for an FTS query — bm25 rank, behind a literal-substring tier when the
    query joins word characters with punctuation.

    Boost docs containing the query as a literal substring, but ONLY for such a query (upload.csv,
    DOCS-210, a/b): that's exactly when the tokenizer splits one literal into pieces and the exact
    match sinks under coincidental "upload csv"/"upload-csv" hits. This surfaces it first whether
    the client quoted the query (mirage's grep push-down) or not (the MCP slack/gmail search sends
    bare terms). Plain multi-word queries ("the meeting") gain nothing from it and would pay a full
    instr scan over tens of thousands of matches, so the punctuation test gates them out. instr
    runs only over the already-matched rows, so it is cheap.

    Shared by :func:`search_documents` and :func:`search_repo_files`: the tier is a property of
    FTS5 tokenization, not of either caller's endpoint, so both orders have to agree on it.
    """
    fts = _fts_table(source_type)
    lit = (query or "").strip()
    if lit and re.search(r"\w[^\w\s]\w", lit):
        return (
            f"(instr(lower({tbl}.content), lower(?)) > 0 "
            f"OR instr(lower({title_expr(source_type, tbl)}), lower(?)) > 0) DESC, {fts}.rank",
            [lit, lit],
        )
    return f"{fts}.rank", []


# FTS5's bm25 constants. Restated here because the Python scorer has to agree with the SQLite
# implementation digit for digit; a difference shows up as a ranking that is subtly, untestably
# wrong rather than as an error. Verified against sqlite 3.49.1 -- see
# `test_python_bm25_agrees_with_sqlite_on_a_corpus_row`.
_BM25_K1 = 1.2
_BM25_B = 0.75
# fts5_aux.c clamps a non-positive IDF to this rather than letting a term present in nearly every
# document score zero or negative. It is also why an overlay index scores everything at ~-1e-06:
# in a near-empty index every term is in every document, so every IDF clamps.
_BM25_MIN_IDF = 1e-6


def _vocab(conn, schema: str, fts: str, kind: str) -> str:
    """An fts5vocab view over one index, created once per connection and reused.

    `row` gives per-term document counts and total occurrences; `instance` gives one row per token
    occurrence, which is how a document's length and a term's frequency in it are counted without
    reimplementing the tokenizer in Python.
    """
    name = f"vocab_{schema}_{fts}_{kind}"
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS temp.{name} USING fts5vocab({schema}, {fts}, '{kind}')"
    )
    return f"temp.{name}"


def _fts_query_terms(conn, source_type: str, query: str) -> list[str]:
    """The query's terms as the index's own tokenizer stems them.

    Tokenized by an FTS5 table declared with the same tokenizer rather than by a regex here: the
    index stores `deploi`, not `deploy`, so a Python split would look up terms the vocabulary does
    not contain and score every one of them zero.

    `temp` is per CONNECTION and the serving connection is shared, so the drop/create/insert/read
    sequence below is four statements something else on that connection can land between — the
    `/_meta/overlay*` handlers, which run on the threadpool where every Slack handler is
    `async def`. The lock is the overlay's, which is what those two take.
    """
    from backlot import overlay

    with overlay.LOCK:
        conn.execute("DROP TABLE IF EXISTS temp.bm25_q")
        conn.execute("CREATE VIRTUAL TABLE temp.bm25_q USING fts5(t, tokenize='porter unicode61')")
        conn.execute("INSERT INTO temp.bm25_q VALUES (?)", (query,))
        vocab = _vocab(conn, "temp", "bm25_q", "row")
        conn.execute(f"DROP TABLE IF EXISTS {vocab}")
        conn.execute(f"CREATE VIRTUAL TABLE {vocab} USING fts5vocab(temp, bm25_q, 'row')")
        # With MULTIPLICITY, not the distinct set. fts5 sums bm25 per PHRASE, so a query that says
        # a term twice scores it twice — measured: `"the the"` scores exactly double `"the"`, and a
        # de-duplicated term list came back at half of what `bm25()` returns.
        return [
            t for term, cnt in conn.execute(f"SELECT term, cnt FROM {vocab}") for t in [term] * cnt
        ]


def _corpus_bm25(
    conn,
    source_type: str,
    query: str,
    rowid: int,
    *,
    schema: str = "ov",
    terms=None,
    stats=None,
    phrase: bool = False,
) -> float:
    """bm25 for one row of ``schema``'s index, computed from the CORPUS index's statistics.

    Necessary because bm25's IDF is a property of the index a term is in — the argument
    :func:`build_fts` already makes for giving each source its own index. An overlay holding a
    handful of rows gives every term in it an IDF of zero, which fts5 clamps to
    :data:`_BM25_MIN_IDF`, so `bm25()` there returns about -1e-06 where the corpus index returns
    -2.70 for identical text. Lower is better-ranked, so an overlay hit would sort behind every
    corpus hit however well it matched.

    Document length and term frequency come from ``schema``'s own instance vocabulary, so the
    tokenizer that indexed the row is the one that counts it. Only N, n and the average document
    length come from the corpus — which is exactly the substitution this function exists to make.

    ``terms`` is the already-tokenised query and ``stats`` the corpus's own counts, so a caller
    scoring many rows for one query pays :func:`_fts_query_terms` and :func:`_corpus_stats` once
    rather than per row.

    Returns a negative number, matching fts5's sign convention. With ``schema="main"`` it
    reproduces `bm25()` exactly, which is how it is tested.
    """
    fts = _fts_table(source_type)
    ov_fts = fts if schema == "main" else f"{source_type}_fts_ov"
    inst = _vocab(conn, schema, ov_fts, "instance")
    terms = _fts_query_terms(conn, source_type, query) if terms is None else terms
    stats = _corpus_stats(conn, source_type, terms) if stats is None else stats

    if not stats.n_rows:
        return 0.0
    doclen = conn.execute(f"SELECT COUNT(*) FROM {inst} WHERE doc = ?", (rowid,)).fetchone()[0]

    if phrase:
        # One unit, matched once: fts5 scores a phrase as a single term, and how many times it
        # repeats in the document is not something the instance vocabulary can say. A row only
        # reaches here because the index matched it, so the occurrence it matched is the one
        # counted.
        (term,) = stats.n_docs
        return -_bm25_term(1, stats.n_docs[term], stats.n_rows, doclen, stats.avgdl)

    score = 0.0
    for term in terms:
        freq = conn.execute(
            f"SELECT COUNT(*) FROM {inst} WHERE doc = ? AND term = ?", (rowid, term)
        ).fetchone()[0]
        if not freq:
            continue
        score += _bm25_term(freq, stats.n_docs.get(term, 0), stats.n_rows, doclen, stats.avgdl)
    return -score


def _bm25_term(freq: int, n_docs: int, n_rows: int, doclen: int, avgdl: float) -> float:
    """One term's bm25 contribution, by the formula fts5 uses — the IDF clamped the way it
    clamps a term common enough to make it non-positive."""
    idf = math.log((n_rows - n_docs + 0.5) / (n_docs + 0.5))
    if idf <= 0.0:
        idf = _BM25_MIN_IDF
    denom = freq + _BM25_K1 * (1 - _BM25_B + _BM25_B * doclen / avgdl)
    return idf * (freq * (_BM25_K1 + 1)) / denom


class _CorpusStats(NamedTuple):
    n_rows: int
    avgdl: float
    n_docs: dict[str, int]


def _corpus_stats(conn, source_type: str, terms, *, phrase: str | None = None) -> _CorpusStats:
    """N, the average document length and each term's document count, off the CORPUS index.

    Read once per query rather than once per scored row: they are properties of a database opened
    `mode=ro`, and reading them per row is what a search pays for every overlay hit. On a
    201,000-message corpus `COUNT(*)` over the index and `SUM(cnt)` over its vocabulary are about
    55 ms and 66 ms each, so a search matching 50 written rows spent over two seconds recounting
    one unchanging number.
    """
    fts = _fts_table(source_type)
    stats_row = _vocab(conn, "main", fts, "row")
    n_rows, avgdl = _corpus_size(conn, source_type)
    if not n_rows:
        return _CorpusStats(0, 1.0, {})
    if phrase is not None:
        # fts5 scores a quoted query as ONE unit, so its document frequency is the number of
        # documents the PHRASE is in, which the per-token vocabulary cannot give. Summing the
        # tokens' own IDFs instead scores a phrase far too low, because a phrase is rarer than
        # any word in it: on a 201,000-message corpus `"gateway latency"` summed the two terms
        # to 0.47 where the phrase's own IDF is 3.68.
        #
        # It does NOT reproduce fts5's own number, which for the same phrase implies a document
        # count of about 1,273 against the 4,961 documents that actually contain it -- neither
        # the phrase's nor either term's. So `bm25()` answers -5.05 for a corpus row where this
        # answers -3.68, and a posted copy of a corpus message still sorts behind it on a quoted
        # query. The agreement this function is tested for is for term queries.
        hit = conn.execute(
            f"SELECT COUNT(*) FROM main.{fts} WHERE {fts} MATCH ?", (phrase,)
        ).fetchone()
        return _CorpusStats(n_rows, avgdl, {phrase: hit[0] if hit else 0})
    counts = {}
    for term in terms:
        hit = conn.execute(f"SELECT doc FROM {stats_row} WHERE term = ?", (term,)).fetchone()
        counts[term] = hit[0] if hit else 0
    return _CorpusStats(n_rows, avgdl, counts)


#: ``(rows, average document length)`` per corpus file and source. Keyed on the file's path, size
#: and mtime rather than on the connection: `sqlite3.Connection` has no `__dict__` to hang state
#: on, and `id()` is reused by CPython once an object is collected. A corpus opened `mode=ro`
#: cannot change under a running server, and an `--append` that changes one moves both the size
#: and the mtime, so a stale entry cannot be read.
_CORPUS_SIZE: dict[tuple, tuple[int, float]] = {}


def _corpus_size(conn, source_type: str) -> tuple[int, float]:
    """How many documents the corpus index holds, and their average length in tokens.

    Both are full passes — on a 201,000-message corpus, about 55 ms and 66 ms — and both are the
    same answer for every row of every query against that file, so they are read once per corpus
    rather than once per query.
    """
    fts = _fts_table(source_type)
    key: tuple = (source_type,)
    for _, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            stat = Path(path).stat() if path else None
            key = (source_type, path, stat.st_size, stat.st_mtime_ns) if stat else (source_type,)
            break
    if key in _CORPUS_SIZE:
        return _CORPUS_SIZE[key]
    n_rows = conn.execute(f"SELECT COUNT(*) FROM main.{fts}").fetchone()[0]
    if not n_rows:
        return 0, 1.0
    total = conn.execute(f"SELECT SUM(cnt) FROM {_vocab(conn, 'main', fts, 'row')}").fetchone()[0]
    out = (n_rows, ((total or 0) / n_rows) or 1.0)
    if len(key) > 1:  # an in-memory corpus has no file to key on, so it is not cached
        _CORPUS_SIZE[key] = out
    return out


def _overlay_hits(conn, source_type, query, visible_ids, *, container, phrase):
    """``(row, score)`` for every overlay document matching this query.

    FTS5 does the MATCHING — phrases, prefixes, NEAR, the porter tokenizer — so none of
    :func:`_fts_match`'s query semantics are reimplemented. Its own bm25 is discarded for
    :func:`_corpus_bm25`, which puts both sides on one scale.

    Empty for a source outside :data:`WRITABLE` or with no overlay attached — a source that takes
    no writes has no overlay index to query, and searching it must cost nothing it did not cost
    before.
    """
    matched = _overlay_matches(
        conn, source_type, query, visible_ids, container=container, phrase=phrase
    )
    if not matched:
        return []
    terms = _fts_query_terms(conn, source_type, query)
    match = _fts_match(query, phrase=phrase)
    stats = _corpus_stats(conn, source_type, terms, phrase=match if phrase else None)
    return [
        (
            row,
            _corpus_bm25(conn, source_type, query, rowid, terms=terms, stats=stats, phrase=phrase),
        )
        for row, rowid in matched
    ]


def _overlay_matches(conn, source_type, query, visible_ids, *, container, phrase) -> list:
    """The overlay documents this query matches, each with the index rowid that scores it.

    One statement of the match, because a search asks it twice: once for the page it serves and
    once for the total it reports. Two spellings of one condition is a page and a total that
    disagree.

    The index is asked FIRST and its keys then fetch the documents, rather than joining the index
    to :func:`merged_source`. A compound subquery is not something SQLite can seek into, so the
    join made it scan both sides of the union and build an automatic index over the result: on a
    201,000-message corpus the count took 300 ms where the index lookup itself takes none. The
    index holds only what the overlay wrote or re-indexed, so the keys are few whatever the
    corpus's size.
    """
    from backlot import overlay

    if source_type not in WRITABLE or not overlay.is_attached(conn):
        return []
    m = _fts_match(query, phrase=phrase)
    if not m:
        return []
    names, key = overlay.table_names(source_type), id_columns(source_type)
    hits = {
        tuple(row[c] for c in key): row["rowid"]
        for row in conn.execute(
            f"SELECT f.rowid AS rowid, {', '.join(f'f.{c} AS {c}' for c in key)} "
            f"FROM ov.{names['fts']} f WHERE f.{names['fts']} MATCH ?",
            (m,),
        )
    }
    if not hits:
        return []
    # The keys go in a temp table, not into one `OR` term per hit: an OR chain is an expression
    # tree as deep as the hit count, and SQLite refuses one deeper than 1,000, so a search
    # matching 990 written rows answered `Expression tree is too large`. A temp table does not
    # grow the expression at all, so the ceiling is the overlay's own size.
    #
    # It is read as a row-value `IN`, not as a JOIN. `EXPLAIN QUERY PLAN` puts `SCAN m` on both
    # arms of the union for the JOIN and a primary-key `SEARCH m` on both for the `IN`: driving
    # from the temp table costs a read of every corpus row. On a 201,000-message corpus, with
    # the search matching one written row, the page and its total took 37.1 ms as a JOIN and
    # 1.0 ms as an `IN`; at 2,000 matching rows, 506 ms and 453 ms.
    with overlay.LOCK:
        conn.execute("DROP TABLE IF EXISTS temp.overlay_hits")
        conn.execute(
            f"CREATE TEMP TABLE overlay_hits ({', '.join(f'{c} TEXT' for c in key)}, "
            f"PRIMARY KEY ({', '.join(key)}))"
        )
        conn.executemany(
            f"INSERT OR IGNORE INTO temp.overlay_hits ({', '.join(key)}) "
            f"VALUES ({','.join('?' for _ in key)})",
            list(hits),
        )
        params: list = []
        cont_sql = ""
        if container is not None:
            cont_sql = f" AND o.{grouping_col(source_type)} = ?"
            params.append(container)
        clause, cparams = _acl_clause(source_type, "o", visible_ids)
        cols = ", ".join(f"o.{c}" for c in key)
        rows = conn.execute(
            f"SELECT o.* FROM ({merged_source(conn, source_type)}) o "
            f"WHERE ({cols}) IN (SELECT {', '.join(key)} FROM temp.overlay_hits)"
            f"{cont_sql}{clause}",
            [*params, *cparams],
        ).fetchall()
        conn.execute("DROP TABLE IF EXISTS temp.overlay_hits")
    return [(r, hits[tuple(r[c] for c in key)]) for r in rows]


def _overlay_hit_count(conn, source_type, query, visible_ids, *, container, phrase) -> int:
    """How many overlay documents match, for the caller that reports a total.

    The same matches the page is built from, counted rather than scored: a total reads no score,
    so none of the per-row :func:`_corpus_bm25` work is done for it.
    """
    return len(
        _overlay_matches(conn, source_type, query, visible_ids, container=container, phrase=phrase)
    )


def _corpus_not_reindexed(conn, source_type: str, alias: str) -> str:
    """SQL excluding documents the overlay has re-indexed from a corpus FTS query.

    `patch_document` writes a patched row into the overlay index, and a CORPUS row's entry stays
    in `main.<fts>` — nothing can delete it. Without this the same document is found by both
    branches, which puts it twice in one page, twice in the total, and keeps it matching the text
    it no longer says.

    Empty for a source that is not writable or has no overlay, so those queries are unchanged.
    """
    from backlot import overlay

    if source_type not in WRITABLE or not overlay.is_attached(conn):
        return ""
    names = overlay.table_names(source_type)
    on = " AND ".join(f"_ovi.{c} = {alias}.{c}" for c in id_columns(source_type))
    return f" AND NOT EXISTS (SELECT 1 FROM ov.{names['fts']} _ovi WHERE {on})"


def _literal_tier(source_type: str, query):
    """The Python twin of :func:`_fts_relevance_order`'s leading sort key: 0 for a row containing
    the query as a literal substring, 1 otherwise, and 0 for every row when the query is not the
    punctuated kind that tier applies to.

    Two implementations of one rule is a thing to avoid, but the merge cannot use the SQL one: it
    orders rows from two databases in Python. The rule is small and its condition is stated once,
    here and in `_fts_relevance_order`, which is why both name the other.
    """
    lit = (query or "").strip().lower()
    if not lit or not re.search(r"\w[^\w\s]\w", lit):
        return lambda row: 0
    cols = _fts_text_columns(source_type)

    def tier(row) -> int:
        return 0 if any(lit in str(row[c] or "").lower() for c in cols) else 1

    return tier


def _without(row: sqlite3.Row, *drop: str) -> sqlite3.Row:
    """A row without the internal scoring columns the merge needs.

    `search_documents` has always returned rows shaped like the document table, and its callers
    index them by column name; leaking `_rank` into that would be a shape change nobody asked for.
    Returns a plain mapping-compatible object rather than a `sqlite3.Row`, which cannot be built
    outside the driver -- every caller reads it by key, which both support.
    """
    return {k: row[k] for k in row.keys() if k not in drop}


def _title_word_prefix_tokens(query: str) -> list[str]:
    """The query's words, lowercased. Empty when it holds no word characters."""
    return re.findall(r"\w+", (query or "").lower())


def _title_has_word_prefixes(title: str, tokens: list[str]) -> bool:
    """Whether every token is a prefix of some word of ``title``.

    Measured against api.notion.com ``POST /v1/search`` on 2026-11-28: body-only words returned no
    results; capitalised Latin title-word prefixes, a two-letter Korean title-word prefix, and whole
    Latin words in lower and upper case matched the title. Five queries of fragments that do not
    begin one Latin title word did not match, and fragments from the middle of other Latin title
    words and of Korean title words did, so a fragment that does not begin a title word is not
    settled; this does not match one.

    The porter index stems the title (``Running`` is stored as ``run``), so a prefix query there
    is a different match; this reads the title text.
    """
    if not tokens:
        return False
    words = re.findall(r"\w+", (title or "").lower())
    return all(any(word.startswith(token) for word in words) for token in tokens)


def search_documents(
    conn,
    query,
    source_type,
    visible_ids=None,
    limit=25,
    offset=0,
    container=None,
    phrase=False,
    order_by=None,
    jira_order=None,
    column=None,
) -> list:
    """Keyword search over title + content within one source (FTS5-ranked; LIKE fallback), optionally
    scoped to one grouping unit. ``phrase=True`` matches the tokens adjacently and ranks a literal
    substring hit above a coincidental one. ``order_by``: ``None`` = relevance (bm25, Slack's
    ``sort=score``), ``"recency"``/``"recency_asc"`` = the doc's own timestamp
    (``sort=timestamp``).

    A ``limit`` of ``None`` returns every match past ``offset``. ``column`` limits the search of a
    read-only source to its ``title`` or its ``content``.

    Rows come back from the FTS path as plain mappings rather than ``sqlite3.Row``: the query
    carries an internal rank column that :func:`_without` strips, and a ``Row`` cannot be rebuilt
    outside the driver. Every caller reads them by column name, which both support."""
    tbl = table(source_type)
    end = None if limit is None else limit + offset
    cap = -1 if limit is None else limit  # SQLite reads a negative LIMIT as no limit
    cont_sql, cont_p = "", []
    if container is not None:
        cont_sql, cont_p = f" AND {{a}}.{grouping_col(source_type)} = ?", [container]
    if _has_fts(conn, source_type):
        m = _fts_match(query, phrase=phrase)
        if not m:
            return []
        if column is not None:
            m = f"{column} : ({m})"
        clause, cparams = _acl_clause(source_type, "t", visible_ids)
        fts = _fts_table(source_type)
        on = _fts_join(source_type, "t")
        # A recency order wins outright: sort=timestamp asks for the doc's own clock, and the
        # literal-substring tier _fts_relevance_order applies would reorder by relevance under it.
        if jira_order is not None:
            order_sql, order_p = _jira_order_by(jira_order, "t"), []
        elif order_by in ("recency", "recency_asc"):
            # Slack sort=timestamp: order matches by the message's own ts, not relevance. NULL
            # created_ts (a synthesized ts) sorts last on desc / first on asc — an acceptable edge.
            direction = "ASC" if order_by == "recency_asc" else "DESC"
            order_sql, order_p = f"t.created_ts {direction}, {fts}.rank", []
        else:
            order_sql, order_p = _fts_relevance_order(source_type, query, "t")
        # The merged source, not the bare table: a tombstoned document has to leave search the
        # way it leaves history, and a patched one has to be found by its new text. The index
        # still carries the corpus row either way -- `main.slack_fts` cannot be written -- so
        # subtracting it here is the only place that can happen.
        # corpus_only: this join is against the CORPUS index, which cannot match an overlay row.
        src = merged_source(conn, source_type, alias="t", corpus_only=True)
        fresh = _corpus_not_reindexed(conn, source_type, "t")
        params = [m, *cont_p, *cparams, *order_p]
        hits = _overlay_hits(
            conn, source_type, query, visible_ids, container=container, phrase=phrase
        )

        def _select(extra: str) -> str:
            return (
                f"SELECT t.*{extra} FROM {fts} JOIN {src} ON {on} "
                f"WHERE {fts} MATCH ?{cont_sql.format(a='t')}{clause}{fresh} "
                f"ORDER BY {order_sql} LIMIT ? OFFSET ?"
            )

        if not hits:
            # The rank is only wanted to merge against, so with nothing to merge the query is
            # the one every source ran before writes existed -- no extra column, and no dict
            # copy per row to strip it again. Confluence asks for every match at once and has
            # no overlay at all.
            return conn.execute(_select(""), [*params, cap, offset]).fetchall()
        sql = _select(f", {fts}.rank AS _rank")
        # Both sides on one scale. Corpus rows keep the rank SQLite computed -- re-scoring them
        # would be a second implementation of a ranking that was already right -- and each overlay
        # row carries the score `_corpus_bm25` gave it against the same statistics.
        corpus = conn.execute(sql, [*params, -1 if end is None else end, 0]).fetchall()
        merged = [(r["_rank"], r) for r in corpus] + [(score, r) for r, score in hits]
        if order_by in ("recency", "recency_asc"):
            order = order_columns(source_type)
            merged.sort(
                key=lambda pair: tuple(pair[1][c] or 0 for c in order),
                reverse=(order_by != "recency_asc"),
            )
        else:
            # The literal-substring tier `_fts_relevance_order` applies has to survive the merge.
            # It exists so an exact `upload.csv` does not sink under coincidental "upload csv"
            # hits, and sorting on bm25 alone would silently drop it the moment anything is
            # written — a page that reorders itself because an unrelated message was posted.
            tier = _literal_tier(source_type, query)
            merged.sort(key=lambda pair: (tier(pair[1]), pair[0]))
        return [_without(r, "_rank", "_ov_rowid") for _, r in merged[offset:end]]
    # The LIKE fallback, for a corpus imported without FTS5. It reads the merged source too:
    # without that a build with no index would serve a deleted message, an unpatched body and none
    # of what was posted -- a silent hole rather than a slower path.
    like = f"%{query}%"
    ttl = title_expr(source_type)
    src = merged_source(conn, source_type)
    predicates = {"title": f"{ttl} LIKE ?", "content": "content LIKE ?"}
    where = " OR ".join(predicates.values()) if column is None else predicates[column]
    params: list = [*[like] * (2 if column is None else 1), *cont_p]
    sql = f"SELECT * FROM {src} WHERE ({where}){cont_sql.format(a=tbl)}"
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    if jira_order is not None:
        sql += clause + f" ORDER BY {_jira_order_by(jira_order)} LIMIT ? OFFSET ?"
        params += cparams + [cap, offset]
    else:
        sql += (
            clause + f" ORDER BY (CASE WHEN {ttl} LIKE ? THEN 0 ELSE 1 END), "
            f"{_order_by(source_type)} LIMIT ? OFFSET ?"
        )
        params += cparams + [like, cap, offset]
    return conn.execute(sql, params).fetchall()


def count_search(conn, query, source_type, visible_ids=None, container=None, phrase=False) -> int:
    """Count every ACL-filtered match for a search.
    ``phrase`` must match the corresponding ``search_documents`` call so the reported total is
    consistent with the rows returned (an AND-count would overstate a phrase search)."""
    tbl = table(source_type)
    cont_sql, cont_p = "", []
    if container is not None:
        cont_sql, cont_p = f" AND {{a}}.{grouping_col(source_type)} = ?", [container]
    if _has_fts(conn, source_type):
        m = _fts_match(query, phrase=phrase)
        if not m:
            return 0
        clause, cparams = _acl_clause(source_type, "t", visible_ids)
        fts = _fts_table(source_type)
        on = _fts_join(source_type, "t")
        # The merged source, for the reason the search query itself uses it: a tombstoned document
        # must not be counted. It drops out of this join on its own, so nothing is subtracted —
        # only the overlay's own matches are added.
        src = merged_source(conn, source_type, alias="t", corpus_only=True)
        fresh = _corpus_not_reindexed(conn, source_type, "t")
        sql = (
            f"SELECT COUNT(*) FROM {fts} JOIN {src} "
            f"ON {on} WHERE {fts} MATCH ?"
            f"{cont_sql.format(a='t')}{clause}{fresh}"
        )
        total = conn.execute(sql, [m, *cont_p, *cparams]).fetchone()[0]
        # A total the pages contradict is worse than no total: search.messages reports it verbatim
        # as `total` and derives its page count from it. `_overlay_match` is what keeps the two
        # agreeing, since the page and this count ask it the same question.
        written = _overlay_hit_count(
            conn, source_type, query, visible_ids, container=container, phrase=phrase
        )
        return total + written
    like = f"%{query}%"
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    sql = (
        f"SELECT COUNT(*) FROM {merged_source(conn, source_type)} WHERE "
        f"({title_expr(source_type)} LIKE ? OR content LIKE ?)"
        f"{cont_sql.format(a=tbl)}{clause}"
    )
    return conn.execute(sql, [like, like, *cont_p, *cparams]).fetchone()[0]


def children(
    conn, source_type, parent_id, visible_ids=None, limit=1000, offset=0
) -> list[sqlite3.Row]:
    """Child documents (jira subtasks / confluence child pages) of a parent doc."""
    tbl = table(source_type)
    sql = f"SELECT * FROM {tbl} WHERE parent_id = ?"
    params: list = [parent_id]
    clause, cparams = _acl_clause(source_type, visible_ids=visible_ids)
    sql += clause + f" ORDER BY {_order_by(source_type)} LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


# --- slack threading ------------------------------------------------------------


def conversation_created_bounds(conn, source_type, channel) -> sqlite3.Row:
    """Cheap aggregate for a channel's creation time (see routers.slack._channel_created): the
    earliest explicit ``created_ts``, the row count, and how many rows carry a ``created_ts``.
    A single indexed aggregate — no per-row transfer — so it stays fast on huge channels."""
    return conn.execute(
        "SELECT MIN(created_ts) AS min_ts, COUNT(*) AS total, COUNT(created_ts) AS have "
        f"FROM {table(source_type)} WHERE {grouping_col(source_type)} = ?",
        (channel,),
    ).fetchone()


def slack_created_bounds(conn, channel) -> sqlite3.Row:
    return conversation_created_bounds(conn, "slack", channel)


def list_slack_top_level(
    conn,
    channel,
    visible_ids=None,
    limit=100,
    *,
    after=None,
    before=None,
    newest_first=False,
) -> list[sqlite3.Row]:
    """Top-level (thread-root/standalone) messages in a channel, and the replies also sent to it
    (`thread_broadcast`), each at its own ts, oldest first unless ``newest_first``: measured
    against slack.com on 2026-10-30, history listed a broadcast between its root and a later
    post, on `limit=1` pages too, and a deleted one not at all, with no placeholder and its root
    one reply fewer. ``after`` and ``before`` bound them by ts for conversations.history, each
    ``(microseconds, inclusive)``. ``created_ts`` narrows each bound to the second, widened by 1s,
    so a day window is an indexed range rather than the whole channel."""
    sql = f"SELECT * FROM {merged_source(conn, 'slack')} WHERE channel = ? AND (thread_seq = 0 OR subtype = 'thread_broadcast')"
    params: list = [channel]
    us = (
        "(CAST(substr(ts, 1, instr(ts, '.') - 1) AS INTEGER) * 1000000"
        " + CAST(substr(ts, instr(ts, '.') + 1) AS INTEGER))"
    )
    if after is not None:
        sql += f" AND created_ts >= ? AND {us} {'>=' if after[1] else '>'} ?"
        params += [after[0] // 1_000_000 - 1, after[0]]
    if before is not None:
        sql += f" AND created_ts <= ? AND {us} {'<=' if before[1] else '<'} ?"
        params += [before[0] // 1_000_000 + 1, before[0]]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause + f" ORDER BY {_order_by('slack', desc=newest_first)} LIMIT ?"
    params += cparams + [limit]
    return conn.execute(sql, params).fetchall()


def list_slack_channel_messages(conn, channel, visible_ids=None) -> list[sqlite3.Row]:
    """Every visible message in a channel (roots AND replies). Used by conversations.replies to
    resolve a ts that may belong to a reply (e.g. a search hit landed on one), since ts is
    synthesized and can't be queried directly."""
    sql = f"SELECT * FROM {merged_source(conn, 'slack')} WHERE channel = ?"
    params: list = [channel]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause + " ORDER BY thread_ts, thread_seq"
    params += cparams
    return conn.execute(sql, params).fetchall()


def list_gmail_in_range(
    conn,
    mailbox,
    ts_lo,
    ts_hi,
    visible_ids=None,
    limit=None,
    offset=0,
    roots_only=False,
    *,
    label_refs=False,
) -> list[sqlite3.Row]:
    """Gmail messages whose ``created_ts`` is in ``[ts_lo, ts_hi)`` (either bound may be None for
    open-ended), newest first, and all of them without a ``limit``. The SQL date filter for a
    date-scoped listing (``ls /gmail/<label>/<date>``): without it the endpoint materialized the
    WHOLE mailbox (~100k rows) and filtered in Python. gmail ``created_ts`` is fully populated, so
    this covers every message.

    ``roots_only`` narrows it to one row per thread. For a label filter each message can
    contribute a label, but the listings need only ids and the first 200 characters of a
    thread's snippet. ``label_refs`` leaves the bodies and attachments in the database."""
    columns = "id, thread_id, label_ids, substr(content, 1, 200) AS content" if label_refs else "*"
    sql = f"SELECT {columns} FROM gmail_messages WHERE 1=1"
    params: list = []
    if roots_only:
        sql += _GMAIL_ROOT
    if ts_lo is not None:
        sql += " AND created_ts >= ?"
        params.append(ts_lo)
    if ts_hi is not None:
        sql += " AND created_ts < ?"
        params.append(ts_hi)
    if mailbox is not None:
        sql += " AND mailbox = ?"
        params.append(mailbox)
    clause, cparams = _acl_clause("gmail", visible_ids=visible_ids)
    # created_ts DESC = newest-first (real Gmail's messages.list order); `id` breaks ties into a
    # stable TOTAL order so keyset-free offset pagination can't dupe/skip rows across pages.
    sql += clause + " ORDER BY created_ts DESC, id LIMIT ? OFFSET ?"
    params += cparams + [-1 if limit is None else limit, offset]
    return conn.execute(sql, params).fetchall()


def slack_messages_at_created_ts(conn, channel, created_ts, visible_ids=None) -> list[sqlite3.Row]:
    """Visible channel messages at exactly this ``created_ts`` — the fast path for
    conversations.replies resolving a ts, whose integer part IS ``created_ts`` (see the router's
    ``_msg_ts``). Narrows to the handful of rows at that second instead of the whole channel. A row
    with a NULL ``created_ts`` misses this; the caller falls back to a full scan for those."""
    sql = f"SELECT * FROM {merged_source(conn, 'slack')} WHERE channel = ? AND created_ts = ?"
    params: list = [channel, created_ts]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause + " ORDER BY thread_ts, thread_seq"
    params += cparams
    return conn.execute(sql, params).fetchall()


def slack_reply_count(conn, channel, thread_ts, visible_ids=None) -> int:
    """Replies below a thread root. Scoped to the channel as well as the root's ts, because a ts
    is unique only within its channel (see store.ID_COLUMNS) — a bare `thread_ts = ?` would count
    another channel's thread too."""
    sql = (
        f"SELECT COUNT(*) FROM {merged_source(conn, 'slack')} "
        f"WHERE channel = ? AND thread_ts = ? AND thread_seq > 0"
    )
    params: list = [channel, thread_ts]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause
    params += cparams
    return conn.execute(sql, params).fetchone()[0]


def conversation_channels_for_principals(conn, source_type, principals) -> set[str]:
    """Channels with at least one doc granted to any of ``principals``. Reads the
    principal-indexed ACL table (idx_<source>_acl_pid) and nothing else, so it's cheap even at
    millions of rows — used to list a non-admin caller's visible channels.

    No join to the message table: a message of either conversation source is identified by
    (channel, <its id>), so the grant row carries the channel itself and the answer is a DISTINCT
    over the ACL table alone."""
    principals = list(principals)
    if not principals:
        return set()
    marks = ",".join("?" for _ in principals)
    gcol = grouping_col(source_type)
    rows = conn.execute(
        f"SELECT DISTINCT a.{gcol} FROM {acl_table(source_type)} a "
        f"WHERE a.principal_id IN ({marks})",
        principals,
    )
    return {r[0] for r in rows}


def slack_channels_for_principals(conn, principals) -> set[str]:
    return conversation_channels_for_principals(conn, "slack", principals)


def slack_latest_ts(conn, channel, visible_ids=None) -> str | None:
    """The ts of the newest message in a channel — what conversations.info reports as the caller's
    ``last_read``, Backlot modelling no unread state of its own.

    Ordered by ``created_ts`` rather than ``MAX(ts)`` for the reason slack_latest_reply_ts gives:
    ts is TEXT, so a max over it is lexicographic and picks the wrong row when a channel straddles
    a digit-count change in the epoch second.

    Asked of each side separately (:func:`merged_sides`) and the newer kept, because an
    `ORDER BY … LIMIT 1` over the union cannot use either side's index.
    """
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    best: tuple | None = None
    for src, alive in merged_sides(conn, "slack"):
        row = conn.execute(
            f"SELECT ts, created_ts FROM {src} WHERE channel = ?{alive}{clause} "
            "ORDER BY created_ts DESC, ts DESC LIMIT 1",
            [channel, *cparams],
        ).fetchone()
        if row is not None and (best is None or (row[1], row[0]) > best):
            best = (row[1], row[0])
    return best[1] if best else None


def slack_latest_reply_ts(conn, channel, thread_ts, visible_ids=None) -> str | None:
    """The ts of a thread's last reply — Slack's ``latest_reply``.

    The last reply's own stored ts, which costs one indexed lookup. Synthesizing it as "the root's
    base second plus the reply count" would report a ts no message need actually have.

    Ordered rather than ``MAX(ts)``: ts is TEXT, so a max over it is lexicographic and a thread
    whose replies straddle a digit-count change (second 9 to second 10) names the wrong reply."""
    sql = (
        f"SELECT ts FROM {merged_source(conn, 'slack')} "
        f"WHERE channel = ? AND thread_ts = ? AND thread_seq > 0"
    )
    params: list = [channel, thread_ts]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    row = conn.execute(
        sql + clause + " ORDER BY created_ts DESC, thread_seq DESC LIMIT 1", params + cparams
    ).fetchone()
    return row["ts"] if row else None


def slack_reply_authors(conn, channel, thread_ts, visible_ids=None) -> list[str]:
    """Distinct reply-author emails in a thread, in reply order (for reply_users)."""
    sql = (
        f"SELECT author_email FROM {merged_source(conn, 'slack')} "
        "WHERE channel = ? AND thread_ts = ? AND thread_seq > 0"
    )
    params: list = [channel, thread_ts]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause + " ORDER BY thread_seq"
    params += cparams
    seen: list[str] = []
    for r in conn.execute(sql, params):
        if r[0] and r[0] not in seen:
            seen.append(r[0])
    return seen


def slack_thread(conn, channel, thread_ts, visible_ids=None) -> list[sqlite3.Row]:
    """A thread's root and replies in order. Scoped to the channel: a ts identifies a message only
    within one (see store.ID_COLUMNS)."""
    sql = f"SELECT * FROM {merged_source(conn, 'slack')} WHERE channel = ? AND thread_ts = ?"
    params: list = [channel, thread_ts]
    clause, cparams = _acl_clause("slack", visible_ids=visible_ids)
    sql += clause + " ORDER BY thread_seq"
    params += cparams
    return conn.execute(sql, params).fetchall()


# --- Microsoft Teams (Graph) ----------------------------------------------------
# A thread is expressed the way Graph expresses it: `reply_to_id` is NULL on a root and holds the
# ROOT's id on a reply, so "the messages without the replies" — which is what
# `channel-list-messages` returns — is a NULL test rather than the `thread_seq = 0` slack uses.


def _msteams_modified(alias: str) -> str:
    """A message's last-modified time in epoch milliseconds, as SQL: its creation (the id), its last
    edit, and its newest reaction, each of which moves ``lastModifiedDateTime`` live. A reaction
    with no time of its own is the message's, which the id already counts."""
    return (
        f"MAX(CAST({alias}.id AS INTEGER), COALESCE({alias}.last_edited_ts * 1000, 0), "
        "COALESCE((SELECT MAX(CAST(json_extract(j.value, '$.createdDateTime') AS INTEGER)) * 1000 "
        f"FROM json_each(COALESCE({alias}.reactions, '[]')) j), 0))"
    )


# What a channel listing is ordered by: the newest last-modified time across the root and every
# reply. Measured: a new reply to the oldest root moved it to the top, while the root's own
# `lastModifiedDateTime` stayed where it was. The correlated MAX uses idx_msteams_thread.
_MSTEAMS_CHAIN_TS = (
    f"MAX({_msteams_modified('m')}, COALESCE((SELECT MAX({_msteams_modified('r')}) "
    "FROM msteams_messages r WHERE r.channel = m.channel AND r.reply_to_id = m.id), 0))"
)


def list_msteams_top_level(
    conn, channel, visible_ids=None, limit=100, offset=0
) -> list[sqlite3.Row]:
    """Root messages in a channel — what ``GET /channels/{id}/messages`` lists, newest chain first.

    The reply chain needs no ACL clause of its own: a reply inherits its root's grants (they are
    one thread, granted together at import), so a caller who can see the root can see every reply
    whose time this orders by.
    """
    sql = f"SELECT m.* FROM {table('msteams')} m WHERE m.channel = ? AND m.reply_to_id IS NULL"
    params: list = [channel]
    clause, cparams = _acl_clause("msteams", "m", visible_ids)
    sql += clause + f" ORDER BY {_MSTEAMS_CHAIN_TS} DESC, m.id DESC LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


def count_msteams_top_level(conn, channel, visible_ids=None) -> int:
    sql = f"SELECT COUNT(*) FROM {table('msteams')} WHERE channel = ? AND reply_to_id IS NULL"
    params: list = [channel]
    clause, cparams = _acl_clause("msteams", visible_ids=visible_ids)
    return conn.execute(sql + clause, params + cparams).fetchone()[0]


def msteams_by_id(conn, channel, message_id, visible_ids=None) -> sqlite3.Row | None:
    """One message by its (channel, id), a root or a reply alike; each route decides which of the
    two it serves."""
    sql = f"SELECT * FROM {table('msteams')} WHERE channel = ? AND id = ?"
    params: list = [channel, message_id]
    clause, cparams = _acl_clause("msteams", visible_ids=visible_ids)
    return conn.execute(sql + clause, params + cparams).fetchone()


def list_msteams_replies(
    conn, channel, root_id, visible_ids=None, limit=1000, offset=0
) -> list[sqlite3.Row]:
    """A root's replies, newest first — the order ``chatmessage-list-replies`` returns them in
    (its own example lists Reply3, Reply2, Reply1). Scoped to the channel because a message id is
    unique only within one."""
    sql = f"SELECT * FROM {table('msteams')} WHERE channel = ? AND reply_to_id = ?"
    params: list = [channel, root_id]
    clause, cparams = _acl_clause("msteams", visible_ids=visible_ids)
    sql += clause + " ORDER BY created_ts DESC, thread_seq DESC LIMIT ? OFFSET ?"
    params += cparams + [limit, offset]
    return conn.execute(sql, params).fetchall()


def count_msteams_replies(conn, channel, root_id, visible_ids=None) -> int:
    sql = f"SELECT COUNT(*) FROM {table('msteams')} WHERE channel = ? AND reply_to_id = ?"
    params: list = [channel, root_id]
    clause, cparams = _acl_clause("msteams", visible_ids=visible_ids)
    return conn.execute(sql + clause, params + cparams).fetchone()[0]


def gmail_thread(conn, thread_id, visible_ids=None) -> list[sqlite3.Row]:
    """All messages in a Gmail thread (root + replies), ordered, ACL-filtered."""
    sql = "SELECT * FROM gmail_messages WHERE thread_id = ?"
    params: list = [thread_id]
    clause, cparams = _acl_clause("gmail", visible_ids=visible_ids)
    sql += clause + " ORDER BY thread_seq"
    params += cparams
    return conn.execute(sql, params).fetchall()


def gmail_drafts(conn, mailbox, visible_ids=None, *, include_spam_trash=True) -> list[sqlite3.Row]:
    """Visible draft references in mailbox order. Only drafts.get needs a message body."""
    sql = (
        "SELECT id, thread_id FROM gmail_messages "
        "WHERE EXISTS (SELECT 1 FROM json_each(label_ids) WHERE value = 'DRAFT')"
    )
    params = []
    if not include_spam_trash:
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM json_each(label_ids) WHERE value IN ('SPAM', 'TRASH'))"
        )
    if mailbox is not None:
        sql += " AND mailbox = ?"
        params.append(mailbox)
    clause, cp = _acl_clause("gmail", visible_ids=visible_ids)
    return conn.execute(sql + clause + " ORDER BY created_ts DESC, id", params + cp).fetchall()


def gmail_rows_with_attachments(conn, visible_ids=None) -> list[sqlite3.Row]:
    """Every Gmail message the caller can see that holds at least one attachment."""
    sql = "SELECT * FROM gmail_messages WHERE COALESCE(attachments, '') NOT IN ('', '[]')"
    clause, cp = _acl_clause("gmail", visible_ids=visible_ids)
    return conn.execute(sql + clause, cp).fetchall()


def gmail_by_id(conn, message_id, visible_ids=None) -> sqlite3.Row | None:
    """One message by the id the API reports. The stored key is unpadded lowercase hex; callers
    pass the id as the client spelled it, so both the case and any leading zeros are normalized
    here rather than at each call site — real Gmail parses the id as an integer, so `0abc` and
    `abc` are the same message there and must be here."""
    clause, cp = _acl_clause("gmail", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM gmail_messages WHERE id = ?{clause}", [gmail_id_spelling(message_id), *cp]
    ).fetchone()


def gmail_id_spelling(message_id) -> str:
    """A gmail id as it is STORED, from any spelling a client may send it in. Non-hex is handed
    back untouched: rejecting it is the router's job (a 400, ahead of any lookup)."""
    try:
        return f"{int(str(message_id), 16):x}"
    except ValueError:
        return str(message_id).lower()


def github_issue_search(conn, query, groups, fields, visible_ids, repo=None) -> list[sqlite3.Row]:
    """Each group must fit in one selected field. Different groups can use different fields.
    ``query`` is the text the groups were read from, and only orders the rows.

    The shared GitHub index also serves file search and has no comments column. Keep two
    temporary ones per connection: the issues, and the line comments, a row each. Whether the
    caller can read a line comment's file is settled when the rows are read, so one build
    answers every caller.
    """
    clause, params = _acl_clause("github", "t", visible_ids)
    if repo is not None:
        clause += " AND t.repo = ?"
        params.append(repo)
    # GitHub GET /search/issues on 2026-12-22 found pulls by words unique to line
    # comments or review bodies with in:comments or no in:, not with in:title,body.
    # Resolve the path as for the listing's comment count, even for an admin.
    file_acl, grants = _acl_clause("github", "f", visible_ids)
    comments = (
        "(SELECT group_concat(body, ' ') FROM ("
        "SELECT c.body FROM github_comments c WHERE c.repo = t.repo AND c.number = t.number "
        "AND (c.path IS NULL OR EXISTS (SELECT 1 FROM github_items f WHERE f.repo = c.repo "
        f"AND f.kind = 'file' AND f.path = c.path{file_acl})) "
        "UNION ALL SELECT json_extract(value, '$.body') FROM json_each(t.reviews)))"
    )
    issues = "FROM github_items t WHERE t.kind IS NOT 'file'"
    if not _has_fts(conn, "github"):
        columns = {"title": "t.title", "body": "t.content", "comments": comments}
        for group in groups:
            choices = []
            for field in fields:
                like = f"{columns[field]} LIKE ? ESCAPE '\\'"
                choices.append(" AND ".join(like for _ in group))
                for word in group:
                    if field == "comments":
                        params.extend(grants)
                    params.append(f"%{_like_escape(word)}%")
            clause += " AND (" + " OR ".join(choices) + ")"
        # A title holding the whole text first, as :func:`search_documents` orders its fallback.
        order = f"t.title LIKE ? ESCAPE '\\' DESC, {_order_by('github', 't')}"
        params.append(f"%{_like_escape(query)}%")
        return conn.execute(
            f"SELECT t.* {issues}{clause} ORDER BY {order} LIMIT 10000", params
        ).fetchall()

    from backlot import overlay

    # Only fixed column names and quoted word tokens reach MATCH. A column filter on
    # each conjunction keeps a joined term together without requiring adjacency.
    clauses = []
    for group in groups:
        words = " AND ".join(f'"{word}"' for word in group)
        if len(group) == 1:
            clauses.append("{" + " ".join(fields) + "}: " + words)
        else:
            clauses.append("(" + " OR ".join(f"{field}:({words})" for field in fields) + ")")
    with overlay.LOCK:
        if not conn.execute("SELECT 1 FROM sqlite_temp_master WHERE name='issue_text'").fetchone():
            conn.execute("SAVEPOINT issue_index")
            try:
                conn.execute(
                    "CREATE VIRTUAL TABLE temp.issue_text USING fts5("
                    "title, body, comments, content='', tokenize='porter unicode61')"
                )
                conn.execute(
                    "INSERT INTO temp.issue_text(rowid, title, body, comments) "
                    "SELECT t.rowid, t.title, t.content, (SELECT group_concat(body, ' ') FROM ("
                    "SELECT c.body FROM github_comments c WHERE c.repo = t.repo "
                    "AND c.number = t.number AND c.path IS NULL UNION ALL "
                    f"SELECT json_extract(value, '$.body') FROM json_each(t.reviews))) {issues}"
                )
                conn.execute(
                    "CREATE VIRTUAL TABLE temp.line_text USING fts5("
                    "body, content='', tokenize='porter unicode61')"
                )
                conn.execute(
                    "INSERT INTO temp.line_text(rowid, body) "
                    "SELECT rowid, body FROM github_comments WHERE path IS NOT NULL"
                )
            except sqlite3.Error:
                if conn.in_transaction:
                    conn.execute("ROLLBACK TO issue_index")
                raise
            finally:
                if conn.in_transaction:
                    conn.execute("RELEASE issue_index")

    hits = "SELECT rowid AS id, rank AS score FROM temp.issue_text WHERE issue_text MATCH ?"
    matches = [" AND ".join(clauses)]
    if "comments" in fields:
        # The issues a line comment completes the match of. They have no rank, and come last.
        indexed = "t.rowid IN (SELECT rowid FROM temp.issue_text WHERE issue_text MATCH ?)"
        commented = (
            f"({indexed} OR (t.repo, t.number) IN (SELECT c.repo, c.number FROM temp.line_text "
            "JOIN github_comments c ON c.rowid = line_text.rowid WHERE line_text MATCH ? "
            "AND (c.repo, c.path) IN (SELECT f.repo, f.path FROM github_items f "
            f"WHERE f.kind = 'file'{file_acl})))"
        )
        hits += " UNION ALL SELECT t.rowid, NULL FROM github_items t WHERE " + " AND ".join(
            f"({indexed} OR {' AND '.join(commented for _ in group)})" for group in groups
        )
        for group, match in zip(groups, clauses):
            matches.append(match)
            for word in group:
                matches += [f'comments: "{word}"', f'"{word}"', *grants]
    rows = conn.execute(
        f"SELECT t.* FROM (SELECT id, min(score) AS score FROM ({hits}) GROUP BY id) m "
        f"JOIN github_items t ON t.rowid = m.id WHERE t.kind IS NOT 'file'{clause} "
        "ORDER BY m.score IS NULL, m.score, t.repo, t.number LIMIT 10000",
        [*matches, *params],
    ).fetchall()
    # An issue whose title or body spells `DOCS-210` ahead of one that only holds both words, as
    # :func:`_fts_relevance_order` puts it for the other searches.
    return sorted(rows, key=_literal_tier("github", query))


def github_by_number(conn, repo, number, visible_ids=None) -> sqlite3.Row | None:
    """One issue/PR by the number the API reports, scoped to its repo — github's own uniqueness
    rule (see store.ID_COLUMNS for github). A PRIMARY KEY lookup: the number is assigned at import
    (see :mod:`backlot.importer.byo`'s ``resolve_github_numbers``), so it
    cannot be ambiguous.

    A `kind='file'` row DOES carry a number now — the table holds two resources and only one key
    can be primary (see the schema) — so this CAN return a file row, and the caller must reject
    one. `routers.github._issue_row` is where that happens; a file is addressed by (repo, path)
    and its number is never served."""
    # Real answers a number outside 64 bits with the 404 an unknown number gets (api.github.com,
    # 2026-10-10). SQLite holds no such number, and sqlite3 raises OverflowError binding one.
    if not -(2**63) <= number < 2**63:
        return None
    clause, cp = _acl_clause("github", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM github_items WHERE repo = ? AND number = ?{clause}",
        [repo, number, *cp],
    ).fetchone()


def github_pull_refs(conn, repo, visible_ids=None) -> list[sqlite3.Row]:
    """The refs every pull in `repo` names, with what the caller needs to tell a live branch from a
    deleted one — `state` and `merged_at` — and the `number` its synthesized shas are seeded from.

    `kind='pull_request'` only: a `file` row shares this table and carries neither ref, and an
    issue is not a pull. ACL-scoped like any other read, so the branch listing built from this is
    the branch listing for THIS caller.
    """
    clause, cp = _acl_clause("github", visible_ids=visible_ids)
    return conn.execute(
        "SELECT repo, number, COALESCE(state, 'open') AS state, merged_at,"
        " head_ref, base_ref, head_repo"
        f" FROM github_items WHERE repo = ? AND kind = 'pull_request'{clause}",
        [repo, *cp],
    ).fetchall()


# The branch a repo has when its record states no `default_branch` — a fact about the column
# below, and read by both the router that serves it and the importer that checks against it, so
# the two cannot drift into disagreeing about what an unstated default means.
GITHUB_DEFAULT_BRANCH = "main"


def github_repo_meta(conn, repo) -> sqlite3.Row | None:
    """The repo's own row — its stated `default_branch`, `branches` and `tags`, any of which may
    be NULL for a corpus that stated none.

    Not ACL-scoped, and it does not need to be: a `subtype: "repo"` record carries no document and
    no grant, so this row reveals nothing a caller could not already see. Whether the repo exists
    FOR a caller is `routers.github._repo_visible`, which this does not change — but note what that
    predicate already says: a SCOPED caller needs a visible document, and the admin needs only the
    container row. A repo record creates that row without a document, which no record could do
    before, so a repo stated with nothing in it is served to the admin and 404s for everyone else.
    """
    return conn.execute("SELECT * FROM github_repos WHERE repo = ?", [repo]).fetchone()


def github_file_refs(conn, repo, visible_ids=None) -> list[str]:
    """The refs a corpus NAMED on this repo's file snapshots (see :func:`_file_head_clause`).

    These are refs without being branches — a corpus states one to identify a snapshot, not to
    claim the repo has a branch by that name — so they are addressable on `?ref=` and absent from
    the branch listing.
    """
    clause, cp = _acl_clause("github", visible_ids=visible_ids)
    rows = conn.execute(
        "SELECT DISTINCT ref FROM github_items"
        f" WHERE repo = ? AND kind = 'file' AND ref IS NOT NULL{clause}",
        [repo, *cp],
    ).fetchall()
    return [r[0] for r in rows]


def jira_by_key(conn, key, visible_ids=None) -> sqlite3.Row | None:
    """One issue by the key the API reports, whole. A unique-indexed column lookup — the key is
    composed at import (see importer.byo's ``resolve_jira_keys``) and stored, so serving it needs
    neither the project's prefix nor a suffix to recombine.

    The comparison is exact: stored keys are uppercase, as the schema enforces, and the router
    upper-cases a request's key (routers.atlassian's `_resolve_jira_key`).
    """
    clause, cp = _acl_clause("jira", visible_ids=visible_ids)
    return conn.execute(f"SELECT * FROM jira_issues WHERE key = ?{clause}", [key, *cp]).fetchone()


def jira_by_numeric_id(conn, issue_id: str, visible_ids=None) -> sqlite3.Row | None:
    """One issue by its reported numeric id, matched as spelled. Measured on Jira Cloud
    (2026-10-04): `issue/{id}` and `issue/{id}/comment` answer on v2 and v3 what the key answers,
    and the id with `0` or `00` in front is a 404. The importer assigns unique ids, and TEXT
    comparison preserves exact spelling.
    """
    clause, cp = _acl_clause("jira", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM jira_issues WHERE numeric_id = ?{clause}", [issue_id, *cp]
    ).fetchone()


def _file_head_clause(visible_ids=None, tbl: str = "t") -> tuple[str, list]:
    """SQL restricting `tbl` to the HEAD of its `(repo, path)` — no snapshot the caller can also
    see is newer.

    A github file is ADDRESSED by `(repo, path)` but STORED one row per snapshot (see the
    `idx_github_file_snapshot` comment), so every read of a file has to choose one. HEAD is the
    newest `created_ts`, and `ref` breaks a tie.

    `ref` and not `number`: two snapshots may share an instant, which is precisely when the schema
    tells an author to state a `ref`, and `number` is an internal handle probed from a hash of the
    dataset id. Tie-breaking on it made the served content a property of a doc_id — renaming a
    document flipped which snapshot the repo answered with — so stating a `ref` bought identity and
    left serving undefined. Ordering on `ref` gives that advice something to settle. The snapshot
    index makes `(created_ts, ref)` total for a path: they cannot both be equal.

    Resolved among the rows the CALLER can see, not corpus-wide. A snapshot hidden from them is
    not the file they are served — otherwise a path whose newest snapshot is restricted answers
    404 for a caller who can read an older one, which reveals that a newer one exists.

    """
    inner, ip = _acl_clause("github", tbl="x", visible_ids=visible_ids)
    return (
        f" AND NOT EXISTS (SELECT 1 FROM github_items x WHERE x.repo = {tbl}.repo"
        f" AND x.path = {tbl}.path AND x.kind = 'file'{inner}"
        f" AND (x.created_ts > {tbl}.created_ts"
        # COALESCE so a stated ref still orders against an unstated one rather than dropping out of
        # the comparison, as any NULL operand would.
        f" OR (x.created_ts = {tbl}.created_ts"
        f" AND COALESCE(x.ref, '') > COALESCE({tbl}.ref, ''))))",
        ip,
    )


def list_repo_files(conn, repo, visible_ids=None, limit=10_000, offset=0) -> list[sqlite3.Row]:
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    head, hp = _file_head_clause(visible_ids)
    sql = (
        "SELECT t.* FROM github_items t WHERE t.repo = ? AND t.kind = 'file'"
        + clause
        + head
        + " ORDER BY t.path LIMIT ? OFFSET ?"
    )
    return conn.execute(sql, [repo, *cp, *hp, limit, offset]).fetchall()


def list_repo_file_paths(conn, repo, visible_ids=None, limit=10_000, offset=0) -> list[str]:
    """Just the paths :func:`list_repo_files` would return, in the same order.

    For a caller that only needs to CHOOSE among a repo's files rather than read them — github's
    pull-request changeset picks a few paths per pull — and would otherwise drag every file's
    content along to do it. On a 3000-file repo that is ~4 MB of content read per pull, and a
    ``/pulls`` page synthesizes a changeset per row.
    """
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    head, hp = _file_head_clause(visible_ids)
    sql = (
        "SELECT t.path FROM github_items t WHERE t.repo = ? AND t.kind = 'file'"
        + clause
        + head
        + " ORDER BY t.path LIMIT ? OFFSET ?"
    )
    return [r[0] for r in conn.execute(sql, [repo, *cp, *hp, limit, offset])]


def get_github_comment(conn, comment_id: int) -> sqlite3.Row | None:
    """One comment by the id the API reports, carrying `(repo, number)` so the caller can ACL-check
    the issue or pull it belongs to.

    A PRIMARY KEY lookup: the id is assigned at import (see :mod:`backlot.importer.byo`), so it
    cannot be ambiguous.
    """
    if not -(2**63) <= comment_id < 2**63:  # a miss, as in github_by_number
        return None
    return conn.execute(
        "SELECT id, repo, number, seq, author_email, body, created_ts, reactions, path, line, "
        "diff_hunk FROM github_comments WHERE id = ?",
        (comment_id,),
    ).fetchone()


def confluence_by_id(conn, page_id, visible_ids=None) -> sqlite3.Row | None:
    """One page by the id the API reports — a PRIMARY KEY lookup, so it cannot be ambiguous."""
    clause, cp = _acl_clause("confluence", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM confluence_pages WHERE id = ?{clause}", [page_id, *cp]
    ).fetchone()


def confluence_sibling_ids(conn, space: str, parent_id: int | None, visible_ids=None) -> list[int]:
    """Visible pages of one parent in creation order, including roots when the parent is null."""
    clause, params = _acl_clause("confluence", visible_ids=visible_ids)
    rows = conn.execute(
        "SELECT id FROM confluence_pages WHERE space = ? AND parent_id IS ? "
        "AND COALESCE(subtype, 'page') = 'page'"
        f"{clause} ORDER BY created_ts, id",
        [space, parent_id, *params],
    )
    return [row["id"] for row in rows]


def confluence_space_homepage(conn, space: str, visible_ids=None) -> sqlite3.Row | None:
    """The page Backlot serves as ``space``'s home page for a caller.

    A corpus names no home page for a space, so we pick deterministically among the pages in
    ``space`` the caller can see: a top-level one (``parent_id IS NULL``) first, breaking ties by
    ``created_ts`` then ``id``. Real served a ``page`` as the home page of each space measured, so
    a space whose caller can see no page has none here.
    """
    clause, cp = _acl_clause("confluence", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM confluence_pages WHERE space = ? AND COALESCE(subtype, 'page') = 'page'"
        f"{clause} ORDER BY CASE WHEN parent_id IS NULL THEN 0 ELSE 1 END, created_ts ASC, id ASC "
        "LIMIT 1",
        [space, *cp],
    ).fetchone()


def list_confluence_v2(
    conn,
    subtype: str,
    *,
    visible_ids=None,
    ids: set[int] | None = None,
    spaces: list[str] | None = None,
    title: str | None = None,
    root_only: bool = False,
    after_id: int | None = None,
    limit: int = 26,
) -> list[sqlite3.Row]:
    """Confluence pages or blogposts ordered by ascending ``id`` for the v2 listing endpoints."""
    sql = "SELECT * FROM confluence_pages WHERE COALESCE(subtype, 'page') = ?"
    params: list = [subtype]
    if ids is not None:
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        sql += f" AND id IN ({marks})"
        params.extend(sorted(ids))
    if spaces is not None:
        if not spaces:
            return []
        marks = ",".join("?" for _ in spaces)
        sql += f" AND space IN ({marks})"
        params.extend(spaces)
    if root_only:
        sql += " AND parent_id IS NULL"
    if after_id is not None:
        sql += " AND id > ?"
        params.append(after_id)
    clause, cp = _acl_clause("confluence", visible_ids=visible_ids)
    sql += f"{clause} ORDER BY id ASC"
    params.extend(cp)
    if title is None:
        sql += " LIMIT ?"
        params.append(limit)
        return conn.execute(sql, params).fetchall()
    target = title.lower()
    rows = [r for r in conn.execute(sql, params) if r["title"].lower() == target]
    return rows[:limit]


def notion_by_id(conn, page_id, visible_ids=None) -> sqlite3.Row | None:
    """One page or database by the id the API reports -- a dashed lowercase UUID. The caller
    canonicalizes a dashless or mixed-case spelling to that same form before calling (see
    routers.notion._norm); this is a plain equality lookup, not a case- or dash-insensitive one."""
    clause, cp = _acl_clause("notion", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM notion_pages WHERE id = ?{clause}", [page_id, *cp]
    ).fetchone()


def notion_by_data_source_id(conn, data_source_id, visible_ids=None) -> sqlite3.Row | None:
    """One DATABASE by its data source id -- the 2025-09-03 API's query target, a second and
    unrelated served-id space for the same row (see the schema comment on idx_notion_served_ds).
    Populated only for subtype='database' rows, so a page's NULL column never matches -- unlike
    notion_by_id (which spans both kinds), a match here already implies the right kind and
    the caller needs no subtype check of its own."""
    clause, cp = _acl_clause("notion", visible_ids=visible_ids)
    return conn.execute(
        f"SELECT * FROM notion_pages WHERE data_source_id = ?{clause}",
        [data_source_id, *cp],
    ).fetchone()


def github_comments(conn, repo, number, *, anchored: bool | None = None) -> list[sqlite3.Row]:
    """``github_comments`` rows for one document, carrying the review-comment columns.

    A github-specific reader because :func:`doc_comments` selects one fixed column list for six
    tables and so cannot carry ``path``/``line``/``diff_hunk``.

    ``anchored`` splits the two resources this one table holds and real GitHub keeps apart — see the
    table's own comment in ``SCHEMA``. ``True`` returns only line-anchored review comments, ``False``
    only conversation comments, ``None`` both.
    """
    where = {None: "", True: " AND path IS NOT NULL", False: " AND path IS NULL"}[anchored]
    return conn.execute(
        "SELECT id, repo, number, seq, author_email, body, created_ts, reactions, path, line, "
        "diff_hunk FROM github_comments WHERE repo = ? AND number = ?" + where + " ORDER BY seq",
        (repo, number),
    ).fetchall()


def github_comment_counts(conn, repo, visible_ids=None) -> dict[int, int]:
    """Document number -> how many comments this caller is served on it, conversation and review
    comments together, for every document of one repo.

    One GROUP BY rather than a :func:`github_comments` call per row: the issue and pull listings
    order a whole repository by this number when asked to (`sort=comments`, `sort=popularity`),
    and the count real orders by is the two kinds added, which is why ``anchored`` is not a
    parameter here (see ``routers.github._issue_sort_keys``).

    A review comment whose ``path`` names no file this caller can read is not counted, because it
    is not a comment they are served: ``routers.github._resolved_review_comments`` drops it from
    the list and from the pull's ``review_comments``. Counting it would order the listing by a
    number the caller is never shown (an ascending sort whose own counts descend) and put a
    row where a hidden file's comment placed it, which is the leak that resolution closed.
    """
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    return dict(
        conn.execute(
            "SELECT c.number, COUNT(*) FROM github_comments c WHERE c.repo = ?"
            " AND (c.path IS NULL OR EXISTS (SELECT 1 FROM github_items t WHERE t.repo = c.repo"
            " AND t.kind = 'file' AND t.path = c.path" + clause + ")) GROUP BY c.number",
            [repo, *cp],
        ).fetchall()
    )


def github_conversation_counts(conn, repo) -> dict[int, int]:
    """Document number -> its conversation comments, the number an issue serves as `comments`, for
    every document of one repo that has any."""
    return dict(
        conn.execute(
            "SELECT number, COUNT(*) FROM github_comments WHERE repo = ? AND path IS NULL"
            " GROUP BY number",
            (repo,),
        ).fetchall()
    )


def count_repo_files(conn, repo, visible_ids=None) -> int:
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    head, hp = _file_head_clause(visible_ids)
    return conn.execute(
        "SELECT COUNT(*) FROM github_items t WHERE t.repo = ? AND t.kind = 'file'" + clause + head,
        [repo, *cp, *hp],
    ).fetchone()[0]


def get_repo_file(conn, repo, path, visible_ids=None, ref=None) -> sqlite3.Row | None:
    """One file at `(repo, path)` — HEAD, or the snapshot `ref` names.

    `ref` matches the column a corpus states, and falls back to HEAD when no snapshot answers to
    it. The fallback is deliberate: a ref is also a git ref, and Backlot keeps no branch list, so
    `?ref=main` from a real client has to resolve to the current file rather than 404 (the
    no-history tolerance `routers.github.get_tree` documents). A ref a corpus DID name is knowable,
    so it wins.
    """
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    if ref is not None:
        named = conn.execute(
            "SELECT t.* FROM github_items t WHERE t.repo = ? AND t.kind = 'file' AND t.path = ?"
            " AND t.ref = ?" + clause,
            [repo, path, ref, *cp],
        ).fetchone()
        if named is not None:
            return named
    head, hp = _file_head_clause(visible_ids)
    return conn.execute(
        "SELECT t.* FROM github_items t WHERE t.repo = ? AND t.kind = 'file' AND t.path = ?"
        + clause
        + head,
        [repo, path, *cp, *hp],
    ).fetchone()


def search_repo_files(
    conn, query=None, visible_ids=None, repo=None, path_like=None, limit=-1, offset=0
) -> Iterator[sqlite3.Row]:
    """HEAD-snapshot `kind='file'` rows — corpus-wide or in one repo, narrowed by an FTS match over
    title+content (`query`) and by paths containing every string in `path_like`.

    Neither existing read answers this and neither should be bent into it: :func:`search_documents`
    spans every kind and every snapshot, and :func:`list_repo_files` is one repo with no text
    filter. Code search is files only, HEAD only, across repos.

    `path_like` is a substring test rather than a second FTS clause because `path` is not in the
    index (see :func:`_fts_text_columns`), and because a caller matching a path is matching a
    fragment of one, not a stemmed word. It ANDs with `query` where both are given.

    Ordered by relevance under `query` (see :func:`_fts_relevance_order`) and by `(repo, path)`
    without one, so a listing is stable and a search leads with its best hit. The rows come as a
    cursor, every match unless `limit` bounds them.
    """
    clause, cp = _acl_clause("github", tbl="t", visible_ids=visible_ids)
    head, hp = _file_head_clause(visible_ids)
    narrow, np = "", []
    if repo is not None:
        narrow, np = " AND t.repo = ?", [repo]
    for frag in path_like or ():
        # ESCAPE, because a path fragment is a LITERAL: `_` is common in filenames and is also
        # LIKE's single-character wildcard, so `mod_7` would otherwise answer with `mod-7` too.
        narrow += " AND lower(t.path) LIKE ? ESCAPE '\\'"
        np.append(f"%{_like_escape(frag.lower())}%")
    if query is not None and _has_fts(conn, "github"):
        m = _fts_match(query)
        if not m:
            return iter(())
        fts = _fts_table("github")
        order_sql, order_p = _fts_relevance_order("github", query, "t")
        sql = (
            f"SELECT t.* FROM {fts} JOIN github_items t ON {_fts_join('github', 't')}"
            f" WHERE {fts} MATCH ? AND t.kind = 'file'{narrow}{clause}{head}"
            f" ORDER BY {order_sql} LIMIT ? OFFSET ?"
        )
        return conn.execute(sql, [m, *np, *cp, *hp, *order_p, limit, offset])
    text, tp = "", []
    if query is not None:  # no FTS5: the same LIKE fallback search_documents uses
        # Escaped like the path fragment above, and for the same reason: a wildcard the CALLER
        # typed is text they are searching for. Without it `100%` matches every file in the repo.
        needle = f"%{_like_escape(query)}%"
        text, tp = (
            " AND (t.title LIKE ? ESCAPE '\\' OR t.content LIKE ? ESCAPE '\\')",
            [needle, needle],
        )
    sql = (
        "SELECT t.* FROM github_items t WHERE t.kind = 'file'"
        + text
        + narrow
        + clause
        + head
        + " ORDER BY t.repo, t.path LIMIT ? OFFSET ?"
    )
    return conn.execute(sql, [*tp, *np, *cp, *hp, limit, offset])


def iter_repo_file_snapshots(conn, repo, visible_ids=None) -> Iterator[sqlite3.Row]:
    """EVERY file row in the repo, superseded snapshots included — the one read that does not
    collapse to HEAD.

    For content-addressed lookup: a blob sha is `sha1(content)`, so each snapshot has its own and
    stays fetchable after a newer one supersedes it. SQLite cannot compute the digest, so the
    caller has to scan candidates, and scanning :func:`list_repo_files` would 404 every blob but
    HEAD's.

    A cursor rather than a list, and uncapped where its siblings take a `limit`. Both follow from
    what the caller does: it compares a digest and stops at the first match, so streaming means the
    common fetch reads a few rows instead of materialising a repo's every file (`SELECT *` here is
    content included — the ~4 MB `list_repo_file_paths` exists to avoid). A cap would instead make
    a blob past it a false 404, which is the bug this replaced.
    """
    clause, cp = _acl_clause("github", visible_ids=visible_ids)
    return conn.execute(
        "SELECT * FROM github_items WHERE repo = ? AND kind = 'file'" + clause + " ORDER BY path",
        [repo, *cp],
    )


# --- grouping units (channels/mailboxes/folders/repos/projects/spaces) & principals ---


def atlassian_container_id(conn, source_type: str, name: str) -> int:
    """The numeric id assigned at import, including any adjustment for a shared seed."""
    table, column = GROUPING[source_type]
    return conn.execute(f"SELECT served_id FROM {table} WHERE {column} = ?", (name,)).fetchone()[0]


def atlassian_container_by_id(conn, source_type: str, value: str) -> str | None:
    """Look up an exact numeric id, without SQLite equating e.g. '01' to '1'."""
    table, column = GROUPING[source_type]
    row = conn.execute(
        f"SELECT {column}, served_id FROM {table} WHERE served_id = ?", (value,)
    ).fetchone()
    return row[0] if row and str(row[1]) == value else None


def jira_project_key(conn, project: str) -> str | None:
    """The key a jira project is served under (`PAY`) — its own stored column, not a prefix
    reversed at boot out of the issues. One row per project, so this is a PK lookup."""
    row = conn.execute("SELECT key FROM jira_projects WHERE project = ?", (project,)).fetchone()
    return row["key"] if row else None


def jira_project_by_key(conn, key: str) -> str | None:
    """The project a key names, the reverse of :func:`jira_project_key`. Case-insensitive, because
    this answers the JQL project TOKEN (`project = pay`), which real Jira's pickers accept in any
    case. Issue keys must not resolve through this (see routers.atlassian's `_resolve_jira_key`)."""
    row = conn.execute(
        "SELECT project FROM jira_projects WHERE UPPER(key) = ?", (key.upper(),)
    ).fetchone()
    return row["project"] if row else None


def list_containers(conn, source_type) -> list[sqlite3.Row]:
    """List a service's grouping units as rows with `name` + `group_id` (uniform API)."""
    gtable, gcol = grouping_table(source_type), grouping_col(source_type)
    return conn.execute(f"SELECT {gcol} AS name, group_id FROM {gtable} ORDER BY {gcol}").fetchall()


def get_container(conn, source_type, name) -> sqlite3.Row | None:
    gtable, gcol = grouping_table(source_type), grouping_col(source_type)
    return conn.execute(
        f"SELECT {gcol} AS name, group_id FROM {gtable} WHERE {gcol} = ?", (name,)
    ).fetchone()


def container_spelling(conn, source_type, name) -> str | None:
    """The corpus's spelling of a container named in any case, or None for one it does not hold.

    Only the GitHub router resolves a container this way, because only GitHub is measured to:
    `/repos/PSF/Requests` answers 200 with `name: requests` (2026-09-03). A Slack channel or a
    Drive folder would each need their own measurement, which is why this is separate from
    :func:`get_container` the way :func:`jira_project_by_key` is separate from exact key lookup.

    An EXACT match wins, and is tried first so the common request stays on the column's index.
    With no exact match and more than one candidate there is nothing to prefer, so this reports
    None — real cannot present that case, a BYO corpus can. What None MEANS is each caller's own:
    the path dependency leaves the name as the request spelt it, so ``_require_repo`` 404s it,
    while an unresolved `repo:` qualifier is read by each search route for itself.

    ``NOCASE`` folds ASCII, which is the whole of a GitHub repository name.
    """
    if get_container(conn, source_type, name) is not None:
        return name
    gtable, gcol = grouping_table(source_type), grouping_col(source_type)
    rows = conn.execute(
        f"SELECT {gcol} AS name FROM {gtable} WHERE {gcol} = ? COLLATE NOCASE ORDER BY {gcol}",
        (name,),
    ).fetchall()
    return rows[0]["name"] if len(rows) == 1 else None


def linear_team_by_served_id(conn, served_id) -> str | None:
    """Resolve a team UUID (`synth.linear_team_id`) to its container name. Unique-indexed, so a
    plain column lookup."""
    row = conn.execute("SELECT team FROM linear_teams WHERE served_id = ?", (served_id,)).fetchone()
    return row["team"] if row else None


def linear_team_keys(conn) -> dict[str, str]:
    """team -> the key its issues' identifiers are prefixed with, for every linear team.

    One scan of a table with one row per team, so callers that need the key of more than one team
    (the ``teams`` filter, the compiled issue filter, a page of issues each selecting
    ``team { key }``) read it once instead of per row. A team's key is
    :func:`synth.linear_team_key` of its name UNLESS its own issues spell a different prefix out,
    in which case the importer stored that -- which is exactly why this reads the column rather
    than deriving."""
    return {
        r["team"]: r["served_key"]
        for r in conn.execute("SELECT team, served_key FROM linear_teams")
    }


def linear_team_by_served_key(conn, served_key) -> str | None:
    """Resolve a team KEY (`synth.linear_team_key`, e.g. "ENG") to its container name.

    The key is NOT injective -- two containers can reduce to the same one -- so `served_key`
    carries no UNIQUE index. A key the corpus SPELLED OUT wins the tie: it is a fact about that
    team, where a colliding one is only the shape another team's name happens to shorten to, and
    `team(id: "ENG")` answering with the latter left the team the corpus called ENG unreachable at
    its own key. Told apart by re-deriving: a served key that is not its team's derived key is one
    the importer was told (see `byo._Loader._claim_linear_prefix`). Among equals the tie goes to
    team NAME order, keeping the first team a key is seen on -- change either half of that without
    the other and a key silently resolves to a different team."""
    rows = conn.execute(
        "SELECT team FROM linear_teams WHERE served_key = ? ORDER BY team", (str(served_key),)
    ).fetchall()
    if not rows:
        return None
    for row in rows:
        if synth.linear_team_key(row["team"]) != str(served_key):
            return row["team"]
    return rows[0]["team"]


def list_users(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, display_name, email FROM principals WHERE type = 'user' ORDER BY id"
    ).fetchall()


def get_user(conn, email) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, display_name, email FROM principals WHERE type = 'user' AND id = ?", (email,)
    ).fetchone()


def fireflies_user_by_served_id(conn, served_id) -> str | None:
    """Reverse a served Fireflies `user_id` (`synth.fireflies_user_id`) to the address it hashes.
    Unique-indexed column lookup."""
    row = conn.execute(
        "SELECT email FROM fireflies_users WHERE served_id = ?", (served_id,)
    ).fetchone()
    return row["email"] if row else None


def user_group_ids(conn, email) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT group_id FROM group_members WHERE user_id = ?", (email,)
        ).fetchall()
    ]


def group_members(conn, group_id) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT p.id, p.display_name, p.email FROM group_members gm "
        "JOIN principals p ON p.id = gm.user_id WHERE gm.group_id = ? ORDER BY p.id",
        (group_id,),
    ).fetchall()


# --- channel membership, for the sources whose documents are conversations -------
#
# A private channel's members are the people granted it, for Slack and Teams alike, and a speaker
# outside them is refused at import for both; that SQL is written once and parameterized by
# source. A PUBLIC channel's members differ by vendor: Slack's are its speakers (below), while a
# standard Teams channel's are the whole team, which `routers.msteams` answers from the directory.
# Both are keyed `(channel, <message id>)` with the channel FIRST (see ID_COLUMNS), which is what
# lets a grant row name its container without joining the document table; a source whose grouping
# column is not part of its key has no membership in this sense and must not be passed here.
#
# The `slack_*` wrappers below are the names the Slack router and the importer call.


def _conversation_active_author(source_type: str, qualifier: str = "") -> str:
    """Slack's deactivated roster is source-specific, not a Teams membership signal."""
    if source_type == "slack":
        return f"{qualifier}author_email NOT IN (SELECT email FROM slack_deactivated_users)"
    return "1"


def conversation_members_by_grant(conn, source_type, channel) -> list[str] | None:
    """The user principals who may read a private channel — its membership — in email order.
    ``None`` for a public channel, which has no such list.

    A private channel and a public one derive membership from different facts, because Slack and
    Teams both show them differently. A private channel is listed to its members ONLY, so being
    able to read one IS being in it: the grants ARE the membership, and a group grant is expanded
    to the people in it because the membership a client walks is a list of people. A public channel
    is shown to everyone in the org, so its org grant says nothing about who is in it — see
    :func:`conversation_member_emails` for what answers there.

    An empty list is a private channel nobody may read (``"readers": []``, a grant to a group with
    no members, or every grantee deactivated): it has no membership rather than a membership of
    everyone.
    """
    if container_has_public(conn, source_type, channel):
        return None
    members: set[str] = set()
    for ptype, pid in conn.execute(
        f"SELECT DISTINCT principal_type, principal_id FROM {acl_table(source_type)} "
        f"WHERE {grouping_col(source_type)} = ?",
        (channel,),
    ):
        if ptype == "user":
            members.add(pid)
        elif ptype == "group":
            members.update(r["id"] for r in group_members(conn, pid))
    # Slack drops a deactivated member from every channel and keeps what they wrote: "People
    # aren't notified when their accounts are deactivated, nor are their messages or files
    # deleted. They'll be removed from all channels ..." (Slack, "Deactivate a member's account"). The live workspace measured 2026-09-17 is consistent with that rather
    # than evidence for it: none of its 9 deactivated members appears in any of the 8 readable
    # channels' conversations.members, but none of them has spoken in one either (10 visible
    # messages in all, no channel reporting has_more), and absence is equally what real answers
    # for somebody who was never in the channel. Private channels are outside that token's scopes
    # as well (types=private_channel answers missing_scope without groups:read), so no live
    # observation reaches this path at all.
    deactivated = (
        {r[0] for r in conn.execute("SELECT email FROM slack_deactivated_users")}
        if source_type == "slack"
        else set()
    )
    return sorted(members - deactivated)


def conversation_member_emails(conn, source_type, channel, limit=100, offset=0) -> list[str]:
    """One page of a channel's members, in email order.

    A private channel's members are the people who may read it
    (:func:`conversation_members_by_grant`). A public Slack channel's are the people who have spoken
    in it — everyone in the org may read a public channel, and Slack lists public channels to people
    who are not in them, so readership cannot be the membership there. Speaking is the only other
    per-channel signal a corpus carries, and answering with the whole roster instead would give
    every public channel the same members, which real Slack cannot produce. (A standard Teams
    channel's members ARE the whole team; the Teams router does not ask this.)

    The public path is index-only on the source's (channel, author_email) index, so a page costs a
    seek rather than a scan of the channel; the private path pages a set small enough to hold (a
    channel's grantees).
    """
    members = conversation_members_by_grant(conn, source_type, channel)
    if members is not None:
        return members[offset : offset + limit]
    return [
        r[0]
        for r in conn.execute(
            f"SELECT DISTINCT author_email FROM {table(source_type)} "
            f"WHERE {grouping_col(source_type)} = ? "
            f"AND {_conversation_active_author(source_type)} ORDER BY author_email LIMIT ? OFFSET ?",
            (channel, limit, offset),
        )
    ]


def conversation_membership_violations(conn, source_type) -> list[tuple[str, str]]:
    """``(channel, email)`` for every speaker who cannot read the private channel they spoke in.

    Speaking in a channel means being in it, and a member of a private channel can read it — so a
    speaker outside that channel's grantees is two facts that cannot both hold: the same person
    posted in the channel and is refused it by the router (Slack's `channel_not_found`, Teams'
    403). The corpus has no way to say "left the channel", which is the one state the real APIs
    reach this from, so within this model it is a corpus that cannot be true.

    An explicit ``out`` records that state directly, so a speaker removed from a channel is not
    reported as a violation.

    Only PRIVATE channels can produce it — a public channel's org grant covers every principal —
    and only speakers who are principals: a display-only speaker has no identity to authenticate
    with, so there is nobody for the two answers to disagree about.
    """
    tbl, gcol = table(source_type), grouping_col(source_type)
    out: list[tuple[str, str]] = []
    for row in list_containers(conn, source_type):
        channel = row["name"]
        # `None` is a public channel, whose org grant admits every principal, and an empty list is
        # a channel nobody may read — neither has a membership a speaker can fall outside of.
        allowed = conversation_members_by_grant(conn, source_type, channel)
        if not allowed:
            continue
        for (email,) in conn.execute(
            f"SELECT DISTINCT m.author_email FROM {tbl} m "
            "JOIN principals p ON p.id = m.author_email AND p.type = 'user' "
            f"WHERE m.{gcol} = ? AND {_conversation_active_author(source_type, 'm.')} "
            "ORDER BY m.author_email",
            (channel,),
        ):
            if email not in allowed:
                out.append((channel, email))
    return out


def conversation_has_author(conn, source_type, channel, email) -> bool:
    """Whether ``email`` has spoken in a channel — which is being a member of a PUBLIC one, the
    same set :func:`conversation_member_emails` pages there, asked about one person. Slack deactivation
    is excluded here for the same reason it is there: a channel's membership and one person's
    place in it are one fact, and the two cannot be allowed to disagree. Index-only on
    the (channel, author_email) index with equality on both columns, so it is a seek rather than the DISTINCT
    scan that counting the members is."""
    return (
        conn.execute(
            f"SELECT 1 FROM {table(source_type)} "
            f"WHERE {grouping_col(source_type)} = ? AND author_email = ? "
            f"AND {_conversation_active_author(source_type)} LIMIT 1",
            (channel, email),
        ).fetchone()
        is not None
    )


def conversation_member_counts(conn, source_type) -> dict[str, int]:
    """Every channel's member count in one pass, paid once at startup instead of per request.
    conversations.list shapes every channel in the page and a member count is a DISTINCT over that
    channel's messages, so a page costs that work however it is spread: measured 2026-09-17 on a
    5.6M-message corpus of 36 channels (the biggest 19,543 distinct authors), this pass is 6.6s and
    the same counts taken one channel at a time are 6.6s. Both stay index-only on
    idx_slack_channel_author, with the deactivated set entering the plan as USING INDEX
    sqlite_autoindex_slack_deactivated_users_1 FOR IN-OPERATOR.


    Counted from whatever membership that channel has, so a reported count and walking
    :func:`conversation_member_emails` cannot disagree — the speakers for a public channel, the
    grantees for a private one. Every channel is keyed, including one with no messages at all,
    which the GROUP BY alone cannot reach.
    """
    gcol = grouping_col(source_type)
    counts = {
        r[0]: r[1]
        for r in conn.execute(
            f"SELECT {gcol}, COUNT(DISTINCT author_email) FROM {table(source_type)} "
            f"WHERE {_conversation_active_author(source_type)} GROUP BY {gcol}"
        )
    }
    return {
        channel: (len(members) if members is not None else counts.get(channel, 0))
        for channel, members in (
            (row["name"], conversation_members_by_grant(conn, source_type, row["name"]))
            for row in list_containers(conn, source_type)
        )
    }


def count_conversation_members(conn, source_type, channel) -> int:
    """One channel's member count — :func:`conversation_member_counts` for a single channel, for
    the window before that cache is warm."""
    members = conversation_members_by_grant(conn, source_type, channel)
    if members is not None:
        return len(members)
    return conn.execute(
        f"SELECT COUNT(DISTINCT author_email) FROM {table(source_type)} "
        f"WHERE {grouping_col(source_type)} = ? AND {_conversation_active_author(source_type)}",
        (channel,),
    ).fetchone()[0]


def slack_private_channel_members(conn, channel) -> list[str] | None:
    return conversation_members_by_grant(conn, "slack", channel)


def slack_channel_member_emails(conn, channel, limit=100, offset=0) -> list[str]:
    return conversation_member_emails(conn, "slack", channel, limit=limit, offset=offset)


def slack_membership_violations(conn) -> list[tuple[str, str]]:
    return conversation_membership_violations(conn, "slack")


def slack_channel_has_author(conn, channel, email) -> bool:
    return conversation_has_author(conn, "slack", channel, email)


def slack_channel_member_counts(conn) -> dict[str, int]:
    return conversation_member_counts(conn, "slack")


def count_slack_channel_members(conn, channel) -> int:
    return count_conversation_members(conn, "slack", channel)


def all_user_emails(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT id FROM principals WHERE type = 'user' ORDER BY id")]


def github_named_emails(conn, visible_ids: set[str] | None = None) -> list[str]:
    """Every address the GitHub rows a caller can see name as a user: their authors, assignees,
    requested reviewers, reviewers (``reviewer@x`` for a review with none, as
    :func:`backlot.routers.github.pull_reviews` serves it), closers and mergers, and their
    comments' authors. Not all are principals: an assignee is not registered as one."""
    clause, params = _acl_clause("github", visible_ids=visible_ids)
    rows = conn.execute(
        "WITH seen AS (SELECT repo, number, author_email, closed_by, merged_by, assignees, "
        f"requested_reviewers, reviews FROM {table('github')} WHERE 1=1{clause}) "
        "SELECT author_email FROM seen "
        "UNION SELECT closed_by FROM seen UNION SELECT merged_by FROM seen "
        "UNION SELECT value FROM seen, json_each(COALESCE(assignees, '[]')) "
        "UNION SELECT value FROM seen, json_each(COALESCE(requested_reviewers, '[]')) "
        "UNION SELECT COALESCE(json_extract(value, '$.author_email'), 'reviewer@x') "
        "FROM seen, json_each(COALESCE(reviews, '[]')) "
        "UNION SELECT c.author_email FROM github_comments c JOIN seen USING (repo, number)",
        params,
    )
    # the corpus schema lets a review's author be a number
    return [r[0] for r in rows if r[0] and isinstance(r[0], str)]


def slack_is_deactivated(conn, email) -> bool:
    """Whether a roster entry named ``email`` with ``deactivated: true`` — see
    ``backlot.routers.slack._user_obj`` for the vendor shape this drives."""
    return (
        conn.execute("SELECT 1 FROM slack_deactivated_users WHERE email = ?", (email,)).fetchone()
        is not None
    )


def distinct_conversation_author_emails(conn, source_type) -> list[str]:
    """Every author on a message of this source — the display-only speakers/bots (deploybot@…)
    that aren't org principals but still need to resolve by their served user id. Scanned once and
    cached by the caller (a full-table DISTINCT)."""
    return [r[0] for r in conn.execute(f"SELECT DISTINCT author_email FROM {table(source_type)}")]


def distinct_slack_author_emails(conn) -> list[str]:
    return distinct_conversation_author_emails(conn, "slack")


# --- ACL grants (container/doc scoped) ------------------------------------------


def container_grants(conn, source_type, container) -> list[sqlite3.Row]:
    tbl, gcol = table(source_type), grouping_col(source_type)
    return conn.execute(
        f"SELECT DISTINCT a.principal_type, a.principal_id FROM {acl_table(source_type)} a "
        f"JOIN {tbl} d ON {_acl_join(source_type, 'a', 'd')} WHERE d.{gcol} = ?",
        (container,),
    ).fetchall()


def container_has_public(conn, source_type, container) -> bool:
    tbl, gcol = table(source_type), grouping_col(source_type)
    return (
        conn.execute(
            f"SELECT 1 FROM {acl_table(source_type)} a JOIN {tbl} d "
            f"ON {_acl_join(source_type, 'a', 'd')} "
            f"WHERE d.{gcol} = ? AND a.principal_type = 'org' LIMIT 1",
            (container,),
        ).fetchone()
        is not None
    )


def doc_grants(conn, source_type, *ident) -> list[sqlite3.Row]:
    """Every grant on one document. ``ident`` is positional against :func:`id_columns`, the same
    contract :func:`get_document` follows."""
    key = id_columns(source_type)
    if len(ident) != len(key):
        raise ValueError(
            f"doc_grants: {source_type!r} is identified by {key}, so it takes "
            f"{len(key)} value(s), not {len(ident)}"
        )
    where = " AND ".join(f"{c} = ?" for c in key)
    return conn.execute(
        f"SELECT principal_type, principal_id FROM {acl_table(source_type)} WHERE {where} "
        "ORDER BY principal_type, principal_id",
        ident,
    ).fetchall()


def gdrive_shared(conn, file_ids: list) -> set:
    """The subset of ``file_ids`` some grant shares with anyone besides the owner: a grant to the
    file's own author is not sharing. Measured 2026-10-26, a spreadsheet created through the API,
    whose one permission is its owner's, is `shared: false`."""
    out: set = set()
    acl = acl_table("google_drive")
    for i in range(0, len(file_ids), 900):
        chunk = list(file_ids[i : i + 900])
        marks = ",".join("?" for _ in chunk)
        out.update(
            r[0]
            for r in conn.execute(
                f"SELECT DISTINCT a.id FROM {acl} a "
                f"JOIN {merged_source(conn, 'google_drive')} ON gdrive_files.id = a.id "
                f"WHERE a.id IN ({marks}) AND NOT (a.principal_type = 'user' "
                f"AND lower(a.principal_id) = lower(gdrive_files.author_email))",
                chunk,
            )
        )
    return out


def gdrive_grants(conn, file_ids: list) -> dict[str, list[tuple[str, str]]]:
    """Each of ``file_ids``' grants as ``(principal_type, principal_id)`` pairs — what
    :func:`doc_grants` answers for one file, for many in one query per chunk."""
    out: dict[str, list[tuple[str, str]]] = {}
    acl = acl_table("google_drive")
    for i in range(0, len(file_ids), 900):
        chunk = list(file_ids[i : i + 900])
        marks = ",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT id, principal_type, principal_id FROM {acl} WHERE id IN ({marks}) "
            "ORDER BY principal_type, principal_id",
            chunk,
        ):
            out.setdefault(r[0], []).append((r[1], r[2]))
    return out


def docs_with_grants(conn, source_type, doc_keys: list) -> set:
    """The subset of ``doc_keys`` that have at least one ACL grant — one query (chunked to stay
    under SQLite's variable limit) instead of a per-doc ``doc_grants`` call when building a list.

    Each entry is one document's key, positional against :func:`id_columns`: a bare value for a
    single-column source, a tuple for slack / s3 / github. The returned set is spelled the same
    way the input was, so a caller can test membership with the value it passed in."""
    cols = id_columns(source_type)
    key = ", ".join(cols)
    rows = [k if isinstance(k, tuple) else (k,) for k in doc_keys]
    # The variable limit counts VALUES, not rows, so the chunk shrinks with the key's arity.
    per_chunk = max(1, 900 // len(cols))
    out: set = set()
    for i in range(0, len(rows), per_chunk):
        chunk = rows[i : i + per_chunk]
        values = ",".join("(" + ",".join("?" for _ in cols) + ")" for _ in chunk)
        flat = [v for row in chunk for v in row]
        found = conn.execute(
            f"SELECT DISTINCT {key} FROM {acl_table(source_type)} "
            f"WHERE ({key}) IN (VALUES {values})",
            flat,
        ).fetchall()
        out.update(tuple(r) if len(cols) > 1 else r[0] for r in found)
    return out


def _expand_grants(conn, grants) -> set[str] | None:
    emails: set[str] = set()
    for g in grants:
        ptype, pid = g["principal_type"], g["principal_id"]
        if ptype == "org":
            return None
        if ptype == "group":
            emails.update(m["email"] for m in group_members(conn, pid))
        elif ptype == "user":
            emails.add(pid)
    return emails


def container_member_emails(conn, source_type, container) -> set[str] | None:
    return _expand_grants(conn, container_grants(conn, source_type, container))


def doc_member_emails(conn, source_type, *ident) -> set[str] | None:
    return _expand_grants(conn, doc_grants(conn, source_type, *ident))


# --- comments -------------------------------------------------------------------


def doc_comments(conn, source_type, *ident) -> list[sqlite3.Row]:
    """A document's child rows in order. ``ident`` is positional against :func:`id_columns` — the
    parent is named by its served id, and the comment table's own columns for it come from
    :data:`COMMENT_PARENT`."""
    tbl = COMMENT_TABLE.get(source_type)
    if tbl is None:
        return []
    cols = comment_parent_columns(source_type)
    if len(ident) != len(cols):
        raise ValueError(
            f"doc_comments: {source_type!r} comments hang off {cols}, so this takes "
            f"{len(cols)} value(s), not {len(ident)}"
        )
    where = " AND ".join(f"{c} = ?" for c in cols)
    return conn.execute(
        f"SELECT id, seq, author_email, body, created_ts, reactions FROM {tbl} "
        f"WHERE {where} ORDER BY seq",
        ident,
    ).fetchall()
