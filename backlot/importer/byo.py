"""Load a Bring-Your-Own (BYO) corpus from JSONL into Backlot DB.

Serve *any* document set through every vendor API Backlot speaks.
Each line is one document:

    {
      "source_type": "confluence",        # required: one of the served source types
                                          #   (slack|msteams|gmail|google_drive|github|jira|
                                          #    confluence|notion|s3|hubspot|linear|fireflies)
      "title": "Onboarding guide",         # required (slack/msteams have none; a hubspot note has none)
      "content": "Full text...",            # required
      "doc_id": "my-123",                  # optional (default: dsid_<sha256(src+title+content)>)
      "space": "handbook",                 # required: the grouping unit, named per service --
                                             #   "channel", gmail "mailbox", google_drive "folder",
                                             #   msteams "channel", github "repo", jira "project",
                                             #   confluence "space",
                                             #   notion "teamspace", s3 "bucket", hubspot
                                             #   "object_type", linear "team" (default: source_type)
      "group": "people",                   # optional ACL group owning that unit (default: slug(unit))
      "author_email": "ava@acme.com",      # required author/sender/owner (fireflies: host_email)
      "author_groups": ["people","eng"],   # optional groups the author belongs to
      "visibility": "public",              # optional: public|group|private (default: public)
      "readers": ["ava@acme.com","eng"],    # optional explicit reader principals (overrides visibility)
      "subtype": "page",                    # optional: drive document|spreadsheet|presentation;
                                             #   github issue|pull_request; confluence page|blogpost
      "parent": "doc-id-of-parent",         # optional: hierarchy (confluence child page, jira subtask)
      "labels": ["eng","runbook"],          # optional facets
      "issuelinks": [...],                  # optional per-source structured extras, each a
                                             #   declared field of the source that has it
      "comments": [                         # optional: comments on this doc; each states its own
        {"content": "LGTM", "author_email": "rev@acme.com",   # author and its own second
         "created_ts": "2026-03-01T10:00:00Z"}
      ],
      "created": "2026-03-01T09:00:00Z",    # required creation time (epoch seconds or ISO 8601)
      "updated": 1740900000,                # modified time; required on drive and notion
      "author_name": "Ava Chen",            # optional display name -> the owner's served name
      "replies": [                          # slack/msteams: full replies (Slack reactions shown)
        {"content": "on it", "author_email": "bob@acme.com",  # a reaction names who made it,
         "created": "2026-03-01T09:00:01Z",                   #   by address; the count is derived
         "reactions": [{"name": "eyes", "users": ["ava@acme.com"]}]}
      ],
      "messages": [                         # gmail only: the thread's later messages
        {"content": "On it.", "author_email": "ava@acme.com", "message_id": "<b@acme>",
         "created": "2026-03-01T10:00:00Z"}
      ]
    }

Child rows are per-source, because a document's child means something different in each API:
slack/msteams `replies` are threaded replies, gmail `messages` are further RFC822 messages each with its
own sender and Message-ID, fireflies `sentences` are utterances with a speaker and timing, and
`comments` are a comment API's rows. The record is always the root (seq 0), each child takes the
next sequence number, and children inherit the root's container and ACL.

ACL per doc: `readers` win (an address is a user, anything else a group); else `private` -> author
only, `group` -> the container's group, default -> org-wide. Group membership is the union of each
author's `author_groups` and the group of every container they authored in. Pass ``--roster`` to
state the principals instead of deriving them from the records (:func:`load_roster`), which is how
a converted corpus carries a roster it already knows.

Every record is validated against its per-service JSON Schema first, so a bad corpus never
half-loads; ``--dry-run`` reports problems without touching the DB.

Usage:  backlot import path/to/corpus.jsonl [--append | --dry-run] [--roster r.yaml]
        (or run this module directly: ``python -m backlot.importer.byo`` takes the same flags)
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import yaml

from backlot import gdocs, gsheets, store, synth
from backlot.config import Settings, get_settings, infer_org
from backlot.validation import record_errors


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# The sources whose served id is PROBED, mapped to the record field a corpus states one in.
#
# All four defer their assignment to the end of the load, for one reason: a provided value must
# claim its spelling ahead of every synthesized one, corpus-wide. A record arriving early cannot
# know what a later one will provide, so streaming the probe would let a keyless row take the value
# a later record asks for outright -- failing on the primary key, with a message about a constraint
# rather than about the corpus.
#
# The field is named the way the VENDOR names that id, qualified when the vendor calls it plain
# `id` so it cannot be read as the corpus's own `doc_id` -- the same rule fireflies' own
# `transcript_id` follows.


# source_type -> whether a record of it STATES the identity it is served at, outside the four
# DEFERRED_ID sources (whose stated ids are claimed corpus-wide by their own pass). fireflies
# states one only when the record carries `transcript_id`; an s3 object always does, since
# (bucket, key) IS the object's address and both fields are required.
#
# The distinction is what an --append can be refused on. A synthesized id is a pure function of
# the dataset id, so a re-imported record lands on the value it had and updates its own row; a
# STATED one landing on a value an earlier import already holds is ambiguous between that and a
# second document claiming an id it does not own -- and writing it would replace a document and
# hand its readers to this one.
def _states_own_id(src: str, rec: dict) -> bool:
    if src == "s3":
        return True
    if src == "fireflies":
        return bool(rec.get("transcript_id"))
    return False


DEFERRED_ID = {
    "github": "number",
    "jira": "key",
    "confluence": "content_id",
    "hubspot": "record_id",
}

# The sources whose documents are channel messages, and whose `replies` are further messages of
# the same shape rather than a comment API's rows. They share the id-assignment pass below and the
# thread handling in the record loop; everything a client SEES of them stays in their own router.
THREADED_REPLIES = ("slack", "msteams")

# source_type -> (id formatter, how many distinct ids one channel-second holds). A Slack ts is
# `<second>.<microsecond>`; Backlot's synthetic Teams id encodes milliseconds. This local
# convention does not constrain real Graph ids. See `_Loader._message_id`.
_MESSAGE_ID = {
    "slack": (synth.slack_fmt_ts, synth.SLACK_TS_FRACTIONS),
    "msteams": (synth.msteams_fmt_id, synth.MSTEAMS_ID_FRACTIONS),
}

# The separator between a child row's parent key and its position. `_settle` recomposes the id in
# SQL when the parent moves, so this literal is the one definition both sides read -- pinned by
# test_byo_a_comment_id_follows_its_parents_settled_key.
_CHILD_SEP = "::c"


def _child_id(parent_key, seq: int) -> str:
    """A child row's own id: its parent's SERVED key plus its position in the thread."""
    return f"{parent_key}{_CHILD_SEP}{seq}"


# Distinguishes "no claim on this value" from "claimed by a row whose dataset id is unknown"
# (one carried over from an earlier run, where there is no dataset id left to record). A plain
# `.get()` default of None would conflate the two and let a re-import silently re-claim.
_UNCLAIMED = object()


def _doc_id(rec: dict) -> str:
    if rec.get("doc_id"):
        return str(rec["doc_id"])
    seed = rec["source_type"] + rec.get("title", "") + rec["content"]
    # A gridded spreadsheet's `content` is its FIRST sheet alone (see the derivation in
    # `_Loader.add`), so the rest of the workbook has to enter the seed as well. Without it two
    # records agreeing on a title and a first sheet -- a Summary tab shared across workbooks is
    # ordinary -- resolve to one id, and the row-level upsert leaves only the later one.
    if rec.get("sheets") is not None:
        seed += _j(rec["sheets"])
    # Likewise a structured document's `content` is its lines alone, without their styles, icons
    # and page breaks or the tab and segment each stands in.
    for key in ("paragraphs", "header", "footer", "tabs"):
        if rec.get(key) is not None:
            seed += _j(rec[key])
    return "dsid_" + hashlib.sha256(seed.encode()).hexdigest()[:32]


def _user_token(email: str) -> str:
    return "usr-" + hashlib.sha256(("tok:" + email).encode()).hexdigest()[:20]


def _display_name(email: str) -> str:
    return email.split("@")[0].replace(".", " ").replace("_", " ").title()


def _j(v):
    return json.dumps(v, sort_keys=True) if isinstance(v, (list, dict)) else v


def _principal(pid: str) -> tuple[str, str]:
    """A `readers` entry -> ``(principal_type, id)``.

    The shorthand is unchanged — an address is a user, anything else a group — but a `user:` /
    `group:` / `org:` prefix states the type outright. Needed because the shorthand cannot name the
    ORG principal at all, so without a prefix a document that is org-readable *and* names its
    owners has no spelling: `readers` would replace the org grant rather than add to it."""
    for t in ("user", "group", "org"):
        if pid.startswith(t + ":"):
            return t, pid[len(t) + 1 :]
    return ("user", pid) if "@" in pid else ("group", pid)


def _speakers(rec: dict, src: str, author: str) -> list[str]:
    """Everyone who speaks in a document: its author, and for a threaded post its repliers too.

    A reply is a message by someone who is in the channel, so the people who post in a private
    channel are among those who may read it. Ordered and deduplicated, the author first, because it
    becomes a grant list and the order is what a reader sees."""
    people = [author]
    if src in THREADED_REPLIES:
        people += [r.get("author_email") for r in rec.get("replies") or []]
    return [e for e in dict.fromkeys(people) if e]


def _linear_prefix(identifier) -> str:
    """The team key a linear identifier carries: everything before its FIRST hyphen.

    Not the last, which is where a jira key splits. A real Linear team key holds no hyphen (it is a
    short run of alphanumerics), so the first one is the only correct place to cut -- and the bench's
    own corpus is what proves it matters rather than a hypothetical: 43 of its 35,308 linear
    documents state a slug-shaped `key` (`ENG-453210-kms-hsm-deployment-lifecycle-telemetry-orbiter`),
    which `importer.erb`'s `_byo_linear` passes through verbatim as the identifier. Cut at the LAST
    hyphen, each of those renamed `engineering` to a 50-character pseudo-key, stamped every keyless
    issue in the team under it, and then refused any sibling stating a real `ENG-…` for disagreeing
    with the team's own key. Cut at the first, all 43 claim `ENG` and the corpus loads unchanged.
    """
    return str(identifier).split("-", 1)[0]


def _time_given(v) -> bool:
    """Whether the corpus wrote a time in this field at all, as opposed to leaving it
    out. Told apart from an unreadable one, which ``_epoch`` also answers None for: a
    field the author filled in with something this importer cannot read is a typo to
    report, not a default to take."""
    return v is not None and v != ""


def _seconds(n):
    """A number as unix seconds, or None if it is not a second Backlot can serve.

    Two ways a number gets here without being a time. ``inf`` and ``nan`` have no
    integer form at all — `json.loads` accepts both as bare literals, so a corpus can
    hand them over and `int()` raises rather than returning anything. And a finite
    second outside `datetime`'s year 1..9999 cannot be rendered: the servers date a row
    through `synth.utc_datetime`, so milliseconds written where seconds belong
    imports clean and then raises at SERVE time, well after the import said it worked.
    Asked of the same function the servers use rather than against a hardcoded bound."""
    try:
        sec = int(n)
    except (ValueError, OverflowError):  # nan, inf
        return None
    try:
        synth.utc_datetime(sec)
    except OverflowError:
        return None
    return sec


def _epoch_field(v, where, field):
    """A corpus-supplied time, refusing a value that is filled in but unreadable.

    Used wherever an absent time gets a default in its place — a hash of the doc_id, the
    previous message's second, the root's clock plus an hour. Taking that default for a
    typo means the record loads with a time nobody wrote and no way to tell it apart from
    one that was left blank on purpose, which is the whole reason a reply's clock refuses.

    An empty string is unreadable HERE, though ``_time_given`` calls it unwritten: a field whose
    key the schema requires cannot be left blank by writing nothing into it, and the row it would
    build has no second at all. Absence is still absence — an optional time simply left out, or
    written as ``null``, stores NULL as it always did."""
    sec = _epoch(v)
    if sec is None and v is not None:
        raise SystemExit(
            f"{where}: {field} is not a time this importer can read "
            f"(got {v!r}; write epoch seconds or ISO 8601)"
        )
    return sec


def _optional_epoch_field(v, where, field):
    """None when ``_time_given`` calls ``v`` unwritten (left out, or written as ``""``), so the
    store holds NULL; otherwise ``_epoch_field``'s second, which refuses a value this importer
    cannot read rather than store it as the field left out."""
    return _epoch_field(v, where, field) if _time_given(v) else None


def _hubspot_time(v, where, field):
    """A HubSpot time as numeric seconds, keeping whole milliseconds.

    ``_epoch_field`` decides whether ``v`` is a time at all and drops its fraction of a second;
    this keeps the milliseconds. A digit below the millisecond is floored toward the earlier time
    for ISO and numeric input alike, so the floored second is checked against the year range
    again: ``-62135596800.0001`` truncates to year 1's first second and floors to the one before.
    """
    second = _epoch_field(v, where, field)
    if second is None:
        return None
    from datetime import datetime, timedelta, timezone
    from decimal import ROUND_FLOOR, Decimal

    written = None
    if not isinstance(v, (int, float)):
        try:
            written = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
        except ValueError:
            pass
    if written is None:
        millis = int((Decimal(str(v)) * 1000).to_integral_value(rounding=ROUND_FLOOR))
    else:
        if written.tzinfo is None:
            written = written.replace(tzinfo=timezone.utc)
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        millis = (written - epoch) // timedelta(milliseconds=1)
    try:
        synth.utc_datetime(millis // 1000)
    except OverflowError:
        raise SystemExit(
            f"{where}: {field} is not a time this importer can read "
            f"(got {v!r}; write epoch seconds or ISO 8601)"
        ) from None
    return millis // 1000 if millis % 1000 == 0 else millis / 1000


def _epoch(v):
    """Parse a BYO time (epoch seconds int/float, or ISO 8601 string) -> unix seconds.

    None for a value this cannot read, which ``_epoch_field`` refuses."""
    if not _time_given(v):
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return _seconds(v)
    from datetime import datetime, timedelta, timezone

    s = str(v).strip().replace("Z", "+00:00")
    try:
        written = datetime.fromisoformat(s)
    except ValueError:
        pass
    else:
        # Read as UTC, as the ERB importer reads one; `timestamp()` reads a naive time in the
        # importing machine's zone through the platform's C library: on 2026-10-13
        # `1969-12-31T00:00:00` came out as -118800 on a macOS set to UTC+9 and raised OSError
        # [Errno 22] on Windows 11 (Python 3.14.0), and -86400 with `+00:00` on both.
        if written.tzinfo is None:
            written = written.replace(tzinfo=timezone.utc)
        # Count in integers: timestamp() rounds the last microsecond of year 9999 into
        # year 10000. Truncate toward zero before the same range check as numeric inputs.
        elapsed = written - datetime(1970, 1, 1, tzinfo=timezone.utc)
        whole, part = divmod(elapsed, timedelta(seconds=1))
        return _seconds(whole + 1 if whole < 0 and part else whole)
    # Epoch seconds written as a string — `"1770746760"`, or the `<sec>.<frac>` a Slack
    # ts takes, which is the form an `edited.ts` next door is already in. ISO is tried
    # first, so an 8-digit basic-format date stays a date rather than becoming a second.
    try:
        return _seconds(float(s))
    except ValueError:
        return None


def _thread_seconds(where, root_sec, replies):
    """Every reply's second, checked against the message before it before any row is written.

    Backlot requires strictly increasing seconds within imported threads. Teams shares this
    importer constraint with Slack; it is not a Microsoft limit on reply timing or id formats.
    """
    out = []
    prev = root_sec
    for i, rep in enumerate(replies or [], start=1):
        sec = _epoch_field(rep["created"], f"{where}: reply {i}", "created")
        if sec <= prev:
            raise SystemExit(
                f"{where}: reply {i}: created must be after the message before it "
                f"(got {rep['created']!r}, the previous message is at {prev})"
            )
        prev = sec
        out.append(sec)
    return out


def _check_edited(where, edited, created_sec, author):
    """An `edited` block checked against its OWN message, before any row is written.

    Two rules the schema cannot state, because each reads a second field of the same record:

    `edited.user` is the message's own author. `chat.update` is the only Web API method that
    gives a message an `edited` block, and it answers anyone else `cant_update_message`: "Only
    messages posted by the authenticated user are able to be updated using this method." A human
    editing in the client is the other path that sets one — the same page notes "The (edited)
    label renders only on messages edited by humans" — and Slack's own message-event example
    carries the rule in its values either way: `user` and `edited.user` are both `U123ABC456`.

    `edited.ts` names a LATER SECOND than `created`. The served `ts` takes its six-digit fraction
    from a hash of the message (`synth.slack_fmt_ts`), so a corpus author writing `edited.ts` has
    no way to tell whether a fraction inside the message's own second lands before or after it;
    only a later second is ordered after the message from outside.
    """
    if not edited:
        return
    # `author` is never absent here: `author_email` is required on a root and on a reply, and
    # `format: email` refuses `""`.
    if edited["user"] != author:
        raise SystemExit(
            f"{where}: edited.user must be this message's own author "
            f"(got {edited['user']!r}, authored by {author!r}) — real Slack only lets the "
            f"author edit, and answers anyone else cant_update_message"
        )
    ts = edited["ts"]
    if _epoch_field(ts, where, "edited.ts") <= created_sec:
        raise SystemExit(
            f"{where}: edited.ts must name a later second than this message's own created "
            f"(got {ts!r}, created at {created_sec})"
        )


def _msteams_reactions(reactions):
    """A Teams record's reactions with each own time parsed to epoch seconds.

    Times are parsed at IMPORT for every other field on the record, and a reaction's is no
    different: leaving the corpus's spelling in the stored JSON would make the router read it per
    request, which is both slower and a second place that has to agree about what a time looks
    like. The address stays as written — the router resolves it to Graph's identity set, the same
    way it resolves `author_email`.
    """
    if not reactions:
        return reactions
    out = []
    for i, r in enumerate(reactions, start=1):
        r = dict(r)
        if _time_given(r.get("createdDateTime")):
            r["createdDateTime"] = _epoch_field(
                r["createdDateTime"], f"reaction {i}", "createdDateTime"
            )
        else:
            r.pop("createdDateTime", None)
        out.append(r)
    return out


def _service_columns(
    src,
    ex,
    subtype,
    parent_id,
    seed,
    thread_id,
    seq,
    org_domain,
    created=None,
    updated=None,
    owner_display=None,
    *,
    where,
) -> dict:
    """Map generic BYO fields to the target service table's own columns.

    ``seed`` is the incoming record's own dataset identifier. It is an INPUT: several sources
    derive a served id from it here, and it is never itself stored. ``parent_id`` and
    ``thread_id`` arrive already RESOLVED to the target's served id — the caller does that, because
    resolving a jira parent needs keys that are only assigned once the whole corpus has been seen.

    ``created``/``updated`` are pre-parsed epoch seconds (or None); slack/gmail carry only
    ``created_ts``. ``where`` names the record in the refusal of an optional time this cannot read
    (``_optional_epoch_field``).

    ``owner_display`` is the owner's name AS THE CORPUS WROTE IT, which the caller reads from
    whichever field the service names it in (``author_name``, gmail's ``mailbox_owner``, fireflies'
    ``host_name``). Stored rather than derived from the address, because an accented or initialled
    name ("Tomás Rré", "Aisha K. Patel") does not survive the round trip through
    ``<slug>@<domain>``. slack/msteams/notion/s3 have no such column — those APIs carry the sender's
    display name on the message itself (Graph's ``from.user.displayName``), which the principal
    roster already answers, or expose no owner name at all."""
    if src == "msteams":
        # `reply_to_id` is deliberately absent here: it is the thread ROOT's own id, and that value
        # is only known once the root has been inserted and probed, so the caller sets it.
        return {
            "thread_seq": seq,
            "subject": ex.get("subject"),
            # Graph's own defaults, so a corpus that states neither still serves the shape every
            # real response carries rather than two nulls no chatMessage has.
            "message_type": ex.get("message_type") or "message",
            "content_type": ex.get("content_type") or "text",
            "importance": ex.get("importance") or "normal",
            "reactions": _j(_msteams_reactions(ex.get("reactions"))),
            "attachments": _j(ex.get("attachments")),
            "mentions": _j(ex.get("mentions")),
            "last_edited_ts": _epoch_field(ex.get("edited"), f"msteams message {seed!r}", "edited"),
            "created_ts": created,
        }
    if src == "slack":
        # `thread_ts` is deliberately absent here: it is the thread ROOT's `ts`, and that value is
        # only known once the root has been inserted and its ts probed, so the caller sets it.
        return {
            "thread_seq": seq,
            "subtype": subtype or ex.get("subtype"),
            "reactions": _j(ex.get("reactions")),
            "files": _j(ex.get("files")),
            "edited": _j(ex.get("edited")),
            "created_ts": created,
            # Who spoke in this conversation. Slack-only and root-only: it is the thread's
            # cast, not a per-message field, so a reply leaves it NULL.
            "participants": _j(ex.get("participants")),
        }
    if src == "gmail":
        # `thread` names the thread this message belongs to (default: the message's own id), so
        # every message of a multi-message thread shares one thread_id while carrying its own
        # position in `thread_seq`. It holds the thread's served id (see `gmail_messages` in
        # `store.SCHEMA`), computed by the caller — a gmail id is a pure hash, so that needs no
        # lookup.
        return {
            "thread_id": thread_id or synth.gmail_message_id(seed),
            "thread_seq": seq,
            "label_ids": _j(ex.get("label_ids")),
            "to_addr": ex.get("to"),
            "cc": ex.get("cc"),
            "bcc": ex.get("bcc"),
            "reply_to": ex.get("reply_to"),
            "message_id": ex.get("message_id"),
            "in_reply_to": ex.get("in_reply_to"),
            "refs": _j(ex.get("references")),
            "attachments": _j(ex.get("attachments")),
            "created_ts": created,
            "body_html": ex.get("html"),
            "owner_display": owner_display,
        }
    if src == "google_drive":
        return {
            "subtype": subtype,
            "mime_type": ex.get("mime_type"),
            "parents": _j(ex.get("parents")),
            "created_ts": created,
            "updated_ts": updated,
            "trashed": (1 if ex.get("trashed") else None),
            "owner_display": owner_display,
        }
    if src == "github":
        return {
            "kind": subtype or "issue",
            "path": ex.get("path"),
            "ref": ex.get("ref"),
            "number": ex.get("number"),
            "state": ex.get("state"),
            "labels": _j(ex.get("labels")),
            "assignees": _j(ex.get("assignees")),
            "merged_at": ex.get("merged_at"),
            "head_ref": ex.get("head"),
            "base_ref": ex.get("base"),
            "head_repo": ex.get("head_repo"),
            "reviews": _j(ex.get("reviews")),
            "reactions": _j(ex.get("reactions")),
            "created_ts": created,
            "updated_ts": updated,
            "closed_ts": _optional_epoch_field(ex.get("closed_at"), where, "closed_at"),
            "closed_by": ex.get("closed_by"),
            "merged_by": ex.get("merged_by"),
            "milestone": ex.get("milestone"),
            "requested_reviewers": _j(ex.get("requested_reviewers")),
            "changed_paths": _j(ex.get("changed_paths")),
            "owner_display": owner_display,
        }
    if src == "jira":
        return {
            "status": ex.get("status"),
            "issuetype": ex.get("issuetype"),
            "priority": ex.get("priority"),
            "labels": _j(ex.get("labels")),
            "components": _j(ex.get("components")),
            "issuelinks": _j(ex.get("issuelinks")),
            "parent_id": parent_id,
            "changelog": _j(ex.get("changelog")),
            "created_ts": created,
            "updated_ts": updated,
            "assignee_email": ex.get("assignee"),
            "reporter_email": ex.get("reporter"),
            "resolution": ex.get("resolution"),
            "resolution_ts": _optional_epoch_field(
                ex.get("resolutiondate"), where, "resolutiondate"
            ),
            "duedate": ex.get("duedate"),
            "fix_versions": _j(ex.get("fix_versions")),
            "key": ex.get("key"),
            "owner_display": owner_display,
        }
    if src == "confluence":
        return {
            # The id the corpus asked for, or None for the deferred pass to fill -- the same
            # provided-or-NULL shape github's `number` and jira's `key` use.
            "id": ex.get("content_id"),
            "subtype": subtype or "page",
            "parent_id": parent_id,
            "labels": _j(ex.get("labels")),
            "created_ts": created,
            "updated_ts": updated,
            "version_number": ex.get("version_number"),
            "version_message": ex.get("version_message"),
            "minor_edit": (1 if ex.get("minor_edit") else None),
            "owner_display": owner_display,
        }
    if src == "notion":
        return {
            "subtype": subtype or "page",
            "parent_id": parent_id,
            "properties": _j(ex.get("properties")),
            "icon": ex.get("icon"),
            "cover": ex.get("cover"),
            "created_ts": created,
            "updated_ts": updated,
        }
    if src == "s3":
        return {
            "key": ex.get("key"),
            "subtype": subtype or "STANDARD",
            "content_type": ex.get("content_type") or "text/plain",
            "size": ex.get("size"),
            "created_ts": created,
            "updated_ts": updated,
        }
    if src == "hubspot":
        # The object type is the grouping column, so it is set by the caller like every other
        # container. HubSpot's typed fields stay in one JSON column because search filters may
        # name any property (see backlot/schemas/hubspot.schema.json).
        return {
            "id": ex.get("record_id"),
            "properties": _j(ex.get("properties")),
            "archived": (1 if ex.get("archived") else None),
            "created_ts": created,
            "updated_ts": updated,
            "owner_display": owner_display,
        }
    if src == "linear":
        # Keys are Linear's own (camelCase `branchName`/`dueDate`, `state` not status), so a
        # corpus written against the Linear API needs no renaming. `identifier` and `branchName`
        # are both derivable, so an omitted one is synthesized at serve time rather than stored.
        return {
            "identifier": ex.get("identifier"),
            "state": ex.get("state"),
            "priority": synth.linear_priority(ex.get("priority")),
            "estimate": ex.get("estimate"),
            "labels": _j(ex.get("labels")),
            "project": ex.get("project"),
            "cycle": ex.get("cycle"),
            "branch_name": ex.get("branchName"),
            "due_date": ex.get("dueDate"),
            "created_ts": created,
            "updated_ts": updated,
            "archived_ts": _optional_epoch_field(ex.get("archivedAt"), where, "archivedAt"),
            "auto_archived_ts": _optional_epoch_field(
                ex.get("autoArchivedAt"), where, "autoArchivedAt"
            ),
            "auto_closed_ts": _optional_epoch_field(ex.get("autoClosedAt"), where, "autoClosedAt"),
            "canceled_ts": _optional_epoch_field(ex.get("canceledAt"), where, "canceledAt"),
            "completed_ts": _optional_epoch_field(ex.get("completedAt"), where, "completedAt"),
            "started_ts": _optional_epoch_field(ex.get("startedAt"), where, "startedAt"),
            "assignee_email": ex.get("assignee"),
            "assignee_display": ex.get("assigneeName"),
            "owner_display": owner_display,
            # `parent` is the generic hierarchy field; for Linear it holds the parent's
            # human identifier (ENG-123), not a doc_id, because that is how Linear itself names
            # a parent.
            "parent_key": parent_id,
            "release": ex.get("release"),
        }
    if src == "fireflies":
        # Keys are the Fireflies API's own, so a corpus written against it needs no renaming.
        # `id` and the three media/web URLs are derived from the record's own dataset id when
        # omitted. A corpus may still provide `transcript_id`, which wins — it is a claim on one
        # spelling, the same way a github `number` is, and the PRIMARY KEY turns a clash between
        # two records into a loud import failure.
        # Read through the registry rather than calling `synth.fireflies_id` here: ID_SEED is
        # where "how is this source's id derived" is answered for every other source, and a second
        # path to the same function is a place for the two to drift.
        tid = ex.get("transcript_id") or store.id_seed("fireflies")(seed)
        return {
            "id": tid,
            "calendar_id": ex.get("calendar_id"),
            "calendar_type": ex.get("calendar_type") or "google_calendar",
            "organizer_email": ex.get("organizer_email"),
            "duration": _ff_minutes(ex.get("duration")),
            "created_ts": created,
            "summary": _j(ex.get("summary")),
            "analytics": _j(ex.get("analytics")),
            "participants": _j(ex.get("participants")),
            "meeting_attendees": _j(ex.get("meeting_attendees")),
            "audio_url": ex.get("audio_url") or synth.fireflies_media_url(tid, "audio"),
            "video_url": ex.get("video_url") or synth.fireflies_media_url(tid, "video"),
            "transcript_url": (ex.get("transcript_url") or synth.fireflies_transcript_url(tid)),
            "meeting_link": ex.get("meeting_link") or synth.fireflies_meeting_link(seed),
            # `host_name` is where a Fireflies record names its owner; the caller resolves
            # which field that is per service, so this branch just takes the value.
            "owner_display": owner_display,
        }
    return {}


def _ff_minutes(value) -> float | None:
    """A Fireflies `duration` in MINUTES, which is the unit the API uses."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _emails(rec: dict):
    """Yield every email in a record (author, readers, child-row authors).

    Drives org inference, so an alias missing here makes a corpus using only that alias fall back to
    the DEFAULT org — which then mis-grants every public doc, since those go to the org principal.
    """
    for key in ("author_email", "host_email"):
        v = rec.get(key)
        if isinstance(v, str) and "@" in v:
            yield v
    for r in rec.get("readers") or []:
        if isinstance(r, str) and "@" in r:
            yield r
    # Every child-row array: `messages[]` is gmail's, and a thread's later messages carry senders
    # the root does not — for a converted mail corpus that is most of the addresses in it.
    for child in (
        (rec.get("comments") or [])
        + (rec.get("sentences") or [])
        + (rec.get("messages") or [])
        + (rec.get("replies") or [])
    ):
        cv = child.get("author_email") if isinstance(child, dict) else None
        if isinstance(cv, str) and "@" in cv:
            yield cv


def _infer_org(records, settings: Settings) -> tuple[str, str]:
    """Derive (org_name, org_domain) from the corpus's dominant author email domain."""
    return infer_org((e for rec in records for e in _emails(rec)), settings)


def corpus_records(source) -> Iterator[tuple[int, str]]:
    """``(lineno, line)`` over a plain JSONL file, a ``.jsonl.gz``, or a sharded artifact directory.

    A directory is read through its ``manifest.json`` shard by shard, because the point of sharding
    is a corpus too large to hold at once. Line numbers run across the whole artifact, so an error
    message still names one place.

    Split on ``\\n`` ALONE (``newline="\\n"``), for the reason ``jsonl_lines`` documents: U+2028 and
    the vertical tab are ordinary characters inside a JSON string, and universal newlines would tear
    a valid record in half.
    """
    source = Path(source)
    if source.is_dir():
        mf = source / "manifest.json"
        if not mf.exists():
            raise SystemExit(
                f"{mf} not found — pass a JSONL file, a .jsonl.gz, or a sharded artifact directory"
            )
        manifest = json.loads(mf.read_text(encoding="utf-8"))
        # The artifact is downloaded, which makes its manifest untrusted input: a shard path has to
        # stay inside the directory it came with.
        paths = []
        for src in sorted(manifest["sources"]):
            for s in manifest["sources"][src]["shards"]:
                p = (source / s["path"]).resolve()
                if not p.is_relative_to(source.resolve()):
                    raise SystemExit(f"manifest names a shard outside {source}: {s['path']}")
                paths.append(p)
    else:
        paths = [source]
    n = 0
    for p in paths:
        opener = gzip.open if p.suffix == ".gz" else open
        with opener(p, "rt", encoding="utf-8", newline="\n") as fh:
            for line in fh:
                n += 1
                yield n, line.rstrip("\n")


def verify_manifest(source) -> list[str]:
    """Problems found checking a sharded artifact against its manifest ([] == intact).

    Size and digest, per shard: a truncated or swapped download has to fail before it half-loads a
    database, which is the same reason ``--dry-run`` exists for a hand-written corpus.
    """
    source = Path(source)
    mf = source / "manifest.json"
    if not mf.exists():
        return [f"{mf} not found"]
    manifest = json.loads(mf.read_text(encoding="utf-8"))
    problems = []
    for src in sorted(manifest.get("sources", {})):
        for shard in manifest["sources"][src]["shards"]:
            p = source / shard["path"]
            if not p.exists():
                problems.append(f"{shard['path']}: missing")
                continue
            if p.stat().st_size != shard["bytes"]:
                problems.append(
                    f"{shard['path']}: {p.stat().st_size} byte(s), manifest says {shard['bytes']}"
                )
                continue
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != shard["sha256"]:
                problems.append(f"{shard['path']}: sha256 mismatch")
    # The roster is checked too, and not as an afterthought: it is the closed principal set, so it
    # decides who holds a token and what they can see. Importing a directory picks it up on its own,
    # which is exactly why its digest cannot go unverified.
    r = manifest.get("roster")
    if r:
        rp = source / r["path"]
        if not rp.exists():
            problems.append(f"{r['path']}: missing")
        elif rp.stat().st_size != r["bytes"]:
            problems.append(f"{r['path']}: {rp.stat().st_size} byte(s), manifest says {r['bytes']}")
        elif hashlib.sha256(rp.read_bytes()).hexdigest() != r["sha256"]:
            problems.append(f"{r['path']}: sha256 mismatch")
    return problems


def _verify_or_die(corpus: Path) -> None:
    """Refuse a sharded artifact that does not match its manifest.

    Shared by ``--dry-run`` and the path that writes a database, because a corpus worth validating
    before a rehearsal is worth validating before the real thing.
    """
    if not corpus.is_dir():
        return
    broken = verify_manifest(corpus)
    if broken:
        print(f"INVALID: {len(broken)} shard problem(s) in {corpus}", file=sys.stderr)
        for b in broken:
            print(f"  {b}", file=sys.stderr)
        raise SystemExit(1)


def load_roster(path) -> dict:
    """Read a roster sidecar — the CLOSED set of principals a corpus's emails refer to.

    By default the roster is derived from the corpus: every ``author_email`` becomes a user with a
    token and a display name guessed from the address. That is right for a hand-written corpus and
    wrong for a converted one, where the people are already known and only some of them are real
    accounts. A roster file states them instead::

        org: redwood                      # optional (default: inferred from the corpus)
        org_domain: redwoodinference.com  # optional
        departments:                      # authenticating users -> a bearer token each
          Engineering:
            - {name: Ava Chen, email: ava.chen@redwoodinference.com}
            - {name: Bo Ryu, email: bo.ryu@redwoodinference.com,
               groups: [proj-checkout-rework, res-emea-support]}
            - {name: Cy Ito, email: cy.ito@redwoodinference.com, deactivated: true}
        contacts:                         # principals with NO token (display-only)
          - {name: Zoe Newperson, email: zoe.newperson@redwoodinference.com, group: engineering}

    ``departments`` is exactly the shape of an ``employee_directory.yaml``, so a dataset that
    already ships one works as a roster verbatim; a department name becomes its group id via
    ``slugify``.
    ``contacts`` are people a corpus names who are not accounts — they own and read documents but
    cannot authenticate, the distinction ``tokens.yaml`` draws.

    An entry's ``deactivated: true`` is Slack's own offboarded-member state — the person keeps
    their token in ``tokens.yaml`` (real answers a deactivated member's own calls with
    ``account_inactive`` rather than dropping the credential), but ``users.list``/``.info`` answer
    them ``deleted: true`` and ``conversations.members`` drops them. No other vendor Backlot
    serves has this concept, so it is read here and acted on only in ``backlot.routers.slack``
    and ``backlot.store``.

    A person may belong to more than one group — a squad, a compliance register, a region-scoped
    grant — which one department slot cannot say. An entry's ``groups`` list adds those memberships
    on top of the department (or ``group``) one; it never replaces it, so a directory that only
    knows departments and a roster that also states squads produce the same department rows.

    With a roster, `principals`, `group_members` and `tokens.yaml` come from it ALONE: a record's
    `author_email` / `readers` become references into it, and an address absent from it (a Slack
    handle, an outside sender) stays a plain address instead of becoming an account with a token.
    """
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}

    def _slugs(raw) -> list[str]:
        """One roster field — ``group:`` or ``groups:`` — in any shape, as group ids.

        The two fields differ only in which membership they NAME, never in how they are
        written, so one reader serves both and neither shape can be a slip. A sequence is
        each of its entries; anything else is a single group, so a scalar (a string, or a
        bare ``2024`` that YAML hands over as an int) is one group rather than a character
        sequence or a ``TypeError``. Slugified once here, so no caller does it twice."""
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        return [s for s in (slugify(str(g)) for g in items if g) if s]

    def _primary(raw) -> str | None:
        # The membership an entry's own `group:` names. A list means its first entry; the rest
        # are not dropped, `_groups` reads the whole field again as extra memberships.
        return next(iter(_slugs(raw)), None)

    def _deactivated(entry: dict) -> bool:
        """An entry's ``deactivated:`` — a boolean or nothing, where the readers around it take
        any shape at all.

        Their tolerance widens what a field accepts; here it would invert what one says. ``bool()``
        reads the string ``"false"`` as True, and ``"no"`` too, so a quoted value would deactivate
        the person it states is active. YAML spells the value both ways unquoted already, which
        leaves nothing for a string to express."""
        raw = entry.get("deactivated")
        if raw is None or isinstance(raw, bool):
            return bool(raw)
        raise SystemExit(
            f"roster entry {entry.get('email')!r}: `deactivated: {raw!r}` is not a boolean. "
            "Write `deactivated: true`, or leave the key out."
        )

    def _groups(entry: dict, primary: str | None) -> list[str]:
        # The primary membership first — a department entry's is its department, a contact's is
        # its own `group:` — then everything either field names. dict.fromkeys keeps first
        # occurrence, so a group repeated across the two fields never doubles a row, and a
        # `group:` on a department entry is read rather than silently dropped.
        listed = _slugs(entry.get("group")) + _slugs(entry.get("groups"))
        return list(dict.fromkeys(([primary] if primary else []) + listed))

    users: dict[str, dict] = {}

    def _merge(
        email: str,
        name: str,
        groups: list[str],
        token: bool,
        *,
        stated: bool,
        deactivated: bool = False,
    ) -> None:
        # A person may appear more than once — two departments, or a department entry plus a
        # contact carrying extra register memberships. Membership is the UNION: replacing the
        # entry drops the earlier groups, and a `readers: [group:...]` clause then wrongly denies
        # the person it names. A contact never upgrades an account, but it never demotes one.
        # `deactivated` unions the same way — once any entry for a person states it, they stay
        # deactivated regardless of order.
        #
        # Names do not union, so first-seen-wins is wrong for them: `name` always has a
        # fallback — one derived from the address — and so never looks absent. An entry that
        # states "Tomás Rré" lost to an earlier entry that stated nothing, and the corpus
        # served "Tomas Rre". A stated name wins over a derived one, whichever is seen first;
        # between two stated names the first still wins, as for groups.
        cur = users.get(email)
        if cur is None:
            users[email] = {
                "name": name,
                "groups": groups,
                "token": token,
                "_stated": stated,
                "deactivated": deactivated,
            }
            return
        # No empty-string filter here: both operands came from `_groups`, which drops them
        # already. Inside `_groups` the filter is load-bearing — it catches a name whose slug
        # collapses to "" — and repeating it here only suggested it could still happen.
        cur["groups"] = list(dict.fromkeys(cur["groups"] + groups))
        cur["token"] = cur["token"] or token
        cur["deactivated"] = cur["deactivated"] or deactivated
        if stated and not cur["_stated"]:
            cur["name"] = name
            cur["_stated"] = True

    for dept, people in (data.get("departments") or {}).items():
        for p in people or []:
            _merge(
                p["email"],
                p.get("name") or _display_name(p["email"]),
                _groups(p, slugify(dept) or None),
                True,
                stated=bool(p.get("name")),
                deactivated=_deactivated(p),
            )
    for p in data.get("contacts") or []:
        _merge(
            p["email"],
            p.get("name") or _display_name(p["email"]),
            _groups(p, _primary(p.get("group"))),
            False,
            stated=bool(p.get("name")),
            deactivated=_deactivated(p),
        )
    for u in users.values():
        u.pop("_stated", None)
    return {"org": data.get("org"), "org_domain": data.get("org_domain"), "users": users}


# --- github: a pull's changeset and its review comments -------------------------------------
#
# Two halves, and they fail differently.
#
# The SHAPE — which subtype may carry the field at all — is a hard error, because an issue has no
# changeset endpoint and no review-comment endpoint, so either field on one is data Backlot would
# store and never serve. Stated here rather than as a schema `if`/`then`: expressed that way, both
# rules report as `'subtype' is a required property` at the record root, which names neither the
# field that put the rule in force nor what is unservable about the pairing, and leaves the author
# to find the `if` in the schema. Written in Python the message can say all three.
#
# The REFERENT — whether a declared path names a file the repo actually has — is reported and
# loaded anyway (see `_unresolved_changed_paths`).


# Everything a `subtype: "repo"` record may carry. `group` is the container's owning ACL group,
# which every record names the same way and which this one is the natural place to name.
_REPO_RECORD_KEYS = frozenset(
    {"source_type", "subtype", "repo", "group", "default_branch", "branches", "tags"}
)


def _github_pairing_errors(rec: dict) -> list[str]:
    """Pull-only fields on a record that is not a pull, and a review comment with no anchor.

    Returned rather than raised, so the one rule serves both the load (which refuses) and
    ``--dry-run`` (which reports) — a corpus must never pass the check that exists to spare the
    author a failed import and then fail the import. ``where`` is prefixed by the caller.
    """
    subtype = rec.get("subtype")
    is_pull = subtype == "pull_request"
    msgs = []
    for field in ("default_branch", "branches", "tags"):
        if rec.get(field) is not None and subtype != "repo":
            msgs.append(f"{field} is for subtype='repo' only (this is {subtype or 'issue'!r})")
    if subtype == "repo":
        # A repo record states the repo and stops: it registers its container and returns, so a
        # document field on one is not even stored, let alone served. Refused rather than dropped
        # for the reason `ref` on a non-file is (a few lines down) — an author who wrote a title or
        # an ACL here was describing a document they never got. `group` stays: the container's
        # owning group is a fact about the repo, and every record states it the same way.
        extra = sorted(set(rec) - _REPO_RECORD_KEYS)
        if extra:
            msgs.append(
                f"a subtype='repo' record states the repo and nothing else; drop {', '.join(extra)}"
            )
    if rec.get("ref") is not None and subtype != "file":
        # `ref` says WHICH SNAPSHOT of a path this row is, so it means nothing off a file. Every
        # reader of the column is scoped to kind='file', so an unchecked one would be stored and
        # serve nothing -- the same silent no-op `changed_paths` is checked for below.
        msgs.append(f"ref is for subtype='file' only (this is {subtype or 'issue'!r})")
    if rec.get("head_repo") is not None and not is_pull:
        msgs.append(
            f"head_repo is for subtype='pull_request' only (this is {subtype or 'issue'!r})"
        )
    if rec.get("changed_paths") is not None:
        if not is_pull:
            msgs.append(
                f"changed_paths is for subtype='pull_request' only (this is {subtype or 'issue'!r})"
            )
        if not isinstance(rec["changed_paths"], list) or not all(
            isinstance(p, str) for p in rec["changed_paths"]
        ):
            msgs.append("changed_paths must be a list of path strings")
    for c in rec.get("comments") or []:
        # github's line-anchored REVIEW comments are discriminated by `path` (see store.SCHEMA).
        if not isinstance(c, dict) or not any(k in c for k in ("path", "line", "diff_hunk")):
            continue
        if not c.get("path"):
            msgs.append(
                "a review comment needs 'path' — it is what marks the comment as line-anchored; "
                "line/diff_hunk alone would be served by neither endpoint"
            )
        if not is_pull:
            msgs.append(
                f"a review comment is for subtype='pull_request' only (this is "
                f"{subtype or 'issue'!r})"
            )
    return msgs


# --- google_drive: what a stated grid may and may not sit beside -----------------------------
#
# The single-field half of the contract is in the schema: `content` is required when `sheets` is
# absent, expressed as an `if`/`then` so jsonschema reports it as the same missing-property error
# it always did (which `tests._helpers.complete` reads to fill a record). What is HERE is the
# cross-field half, for the reason recorded above `_github_pairing_errors`: written as a schema
# conditional, "sheets means no content" and "sheets means subtype spreadsheet" both report as a
# missing property at the record root, naming neither the field that put the rule in force nor
# what is wrong with the pairing.
#
# The two sheet-level rules are measured against the real API: it rejects a duplicate title
# case-insensitively, and caps a title at 100 characters. Its own messages for both come back
# localised to the account, so only the refusal is reproduced, not the vendor's wording.


def _sheets_pairing_errors(rec: dict) -> list[str]:
    """What a `google_drive` record's `sheets` may not sit beside, and what its sheets may not say.

    Returned rather than raised, so the one rule serves both the load and ``--dry-run`` — a corpus
    must never pass the check that exists to spare the author a failed import and then fail the
    import. ``where`` is prefixed by the caller."""
    sheets = rec.get("sheets")
    if not isinstance(sheets, list):
        # Absent, or a type the schema has already reported. `--dry-run` calls this beside
        # `record_errors` to REPORT rather than fail, so iterating a non-list here would end the
        # run in a traceback on the one path whose job is not to.
        return []
    msgs = []
    if rec.get("content") is not None:
        msgs.append(
            "'sheets' and 'content' state the same document two ways; drop 'content' — it is "
            "derived from the first sheet at import, so Drive's CSV export and the Sheets API "
            "cannot disagree about what a cell holds"
        )
    subtype = rec.get("subtype") or "document"
    if subtype != "spreadsheet":
        msgs.append(f"'sheets' needs subtype 'spreadsheet' (this is {subtype!r})")
    # `json.loads` accepts `Infinity`, `NaN` and an overflowing `1e400`, and jsonschema's `number`
    # takes all three -- so without this a corpus states a cell RFC 8259 has no literal for, the
    # response carries a bare `Infinity`, and `JSON.parse` on the client fails on the body.
    for i, sheet in enumerate(sheets):
        if not isinstance(sheet, dict):
            continue
        for r, row in enumerate(sheet.get("grid") or []):
            if not isinstance(row, list):
                continue
            for c, cell in enumerate(row):
                if isinstance(cell, float) and not math.isfinite(cell):
                    msgs.append(
                        f"sheets[{i}].grid[{r}][{c}]: {cell} is not a number JSON can carry "
                        "(RFC 8259 has no Infinity or NaN literal)"
                    )
    seen: list[tuple[int, str]] = []
    for i, sheet in enumerate(sheets):
        if not isinstance(sheet, dict):
            continue
        title = _sheet_title(sheet, i)
        prior = next((j for j, t in seen if gsheets.same_title(t, title)), None)
        seen.append((i, title))
        if prior is not None:
            msgs.append(
                f"sheets[{i}]: duplicate sheet title {title!r} (sheets[{prior}] has it too, and "
                "the real API compares them case-insensitively)"
            )
    return msgs


def _paragraphs_pairing_errors(rec: dict) -> list[str]:
    """What a `google_drive` record's `paragraphs`, `header`, `footer` and `tabs` may not sit
    beside, and what a paragraph, run or tab may not say, returned for the reason
    :func:`_sheets_pairing_errors` gives."""
    stated = [k for k in ("paragraphs", "tabs") if rec.get(k) is not None]
    msgs = []
    if not stated:
        return [
            f"'{k}' needs 'paragraphs' to be the document's body"
            for k in ("header", "footer")
            if rec.get(k) is not None
        ]
    if len(stated) == 2:
        msgs.append("state the document as 'paragraphs' or as 'tabs', not both")
    if rec.get("tabs") is not None:
        msgs += [
            f"'{k}' belongs to a tab once the document states 'tabs'"
            for k in ("header", "footer")
            if rec.get(k) is not None
        ]
    if rec.get("content") is not None:
        msgs.append(
            f"'{stated[0]}' and 'content' state the same document two ways; drop 'content' — it "
            "is derived at import from the document's text, one line per paragraph"
        )
    subtype = rec.get("subtype") or "document"
    if subtype != "document":
        msgs.append(f"'{stated[0]}' needs subtype 'document' (this is {subtype!r})")
    tabs = rec.get("tabs")
    if not isinstance(tabs, list):
        tabs = [{k: rec[k] for k in ("paragraphs", "header", "footer") if k in rec}]
        where = ""
    else:
        where = "tabs"
    titles: dict[str, str] = {}
    for path, tab in _stated_tabs(tabs, where):
        if not isinstance(tab, dict):
            continue
        prefix = f"{path}." if path else ""
        if path.count(".tabs") > 2:
            msgs.append(f"{path}: real nests tabs three levels deep at most")
        title = tab.get("title")
        if isinstance(title, str):
            if gdocs.utf16_len(title) > 50:
                msgs.append(f"{prefix}title: longer than the 50 UTF-16 code units real takes")
            if title in titles:
                msgs.append(
                    f"{prefix}title: {titles[title]} has it too, and real takes a title once"
                )
            titles.setdefault(title, path)
        icon = tab.get("icon")
        if isinstance(icon, str) and not gdocs.is_icon(icon):
            msgs.append(f"{prefix}icon: not one emoji real takes as a tab's icon")
        for kind in ("paragraphs", "header", "footer"):
            msgs += _paragraph_errors(tab.get(kind), f"{prefix}{kind}", kind == "paragraphs")
    return msgs


def _stated_tabs(tabs: list, path: str):
    """Each stated tab with where it is in the record, depth first."""
    for i, tab in enumerate(tabs):
        here = f"{path}[{i}]" if path else ""
        yield here, tab
        if isinstance(tab, dict) and isinstance(tab.get("tabs"), list):
            yield from _stated_tabs(tab["tabs"], f"{here}.tabs")


def _paragraph_errors(
    paragraphs, path: str, body: bool, note: bool = False, cell: bool = False
) -> list[str]:
    """What a stated body, header, footer, footnote or cell's paragraphs may not say. Only a body
    holds a footnote or a page break, a cell of one a footnote alone, and a footnote no table: real
    refuses `createFootnote` and `insertPageBreak` anywhere else, `insertPageBreak` in a table and
    `insertTable` in a footnote."""
    if not isinstance(paragraphs, list):
        return []
    msgs = []
    for i, para in enumerate(paragraphs):
        if not isinstance(para, dict):
            continue
        at = f"{path}[{i}]"
        if "table" in para:
            msgs += _table_errors(para, at, body, note)
            continue
        if ("text" in para) == ("runs" in para):
            msgs.append(f"{at}: state its text as one of 'text' or 'runs'")
        runs = [r for r in para.get("runs") or [] if isinstance(r, dict)]
        for j, run in enumerate(runs):
            kinds = [k for k in ("text", "footnote", "pageBreak") if k in run]
            if len(kinds) != 1:
                msgs.append(
                    f"{at}.runs[{j}]: state exactly one of 'text', 'footnote' and 'pageBreak'"
                )
            if ("footnote" in run or "pageBreak" in run) and not body:
                msgs.append(
                    f"{at}.runs[{j}]: a footnote or a page break stands in a body alone, as real's "
                    "`createFootnote` and `insertPageBreak` refuse one in a header, footer or footnote"
                )
            if "pageBreak" in run and body and cell:
                msgs.append(
                    f"{at}.runs[{j}]: a page break stands outside a table, as real's "
                    "`insertPageBreak` refuses one in a table"
                )
            if "footnote" in run and body:
                msgs += _paragraph_errors(
                    run["footnote"], f"{at}.runs[{j}].footnote", False, note=True
                )
        texts = [para.get("text")] + [r.get("text") for r in runs]
        if any(isinstance(t, str) and "\n" in t for t in texts):
            msgs.append(
                f"{at}: a newline ends a paragraph, so a paragraph's text holds none; "
                "state the next line as the next paragraph"
            )
        if any(isinstance(t, str) and gdocs.STRIPPED.search(t) for t in texts):
            msgs.append(
                f"{at}: holds a character real strips from a document's text "
                "(U+0000-U+0008, U+000C-U+001F or U+E000-U+F8FF)"
            )
        if any(isinstance(t, str) and gdocs.UNWRITABLE.search(t) for t in texts):
            msgs.append(f"{at}: {_UNWRITABLE}")
    return msgs


def _table_errors(para: dict, at: str, body: bool, note: bool) -> list[str]:
    """What a stated table may not say: anything beside it, a row of another width than the first,
    a place in a footnote, and what its cells' paragraphs may not."""
    msgs = []
    if len(para) > 1:
        msgs.append(f"{at}: a table is stated alone, with no 'text', 'runs', 'style' or 'list'")
    if note:
        msgs.append(f"{at}: a footnote holds no table, as real's `insertTable` refuses one there")
    rows = para["table"] if isinstance(para["table"], list) else []
    widths = {len(row) for row in rows if isinstance(row, list)}
    if len(widths) > 1:
        msgs.append(f"{at}.table: state every row with the same number of cells")
    for r, row in enumerate(rows):
        for c, cell in enumerate(row if isinstance(row, list) else []):
            msgs += _paragraph_errors(cell, f"{at}.table[{r}][{c}]", body, cell=True)
    return msgs


_UNWRITABLE = "holds a character insertText refuses (U+FDD0-U+FDEF), which no document holds"


def _document_content_errors(rec: dict) -> list[str]:
    """What a `document`'s `content` may not hold: the characters no write puts in a Doc."""
    content = rec.get("content")
    if (rec.get("subtype") or "document") != "document" or not isinstance(content, str):
        return []
    return [f"content: {_UNWRITABLE}"] if gdocs.UNWRITABLE.search(content) else []


def _sheet_title(sheet: dict, i: int) -> str:
    """A sheet's title, defaulted by position when the corpus states none.

    ``Sheet<n>`` is the real API's own English-locale default for a sheet at that position. Shared
    with the duplicate check above rather than defaulted only where rows are built: a name nobody
    typed still OCCUPIES that name, so a corpus whose first sheet is unnamed and whose second
    spells out `Sheet1` has two sheets with one title -- and lookup answers with the first, leaving
    the other unreachable."""
    title = sheet.get("title")
    return title if isinstance(title, str) and title else f"Sheet{i + 1}"


def _sheet_rows(file_id: str, sheets: list[dict]) -> list[tuple]:
    """``(sheet_index, sheet_id, title, grid_json)`` per sheet, ready for
    :func:`store.gdrive_replace_sheets`.

    Index 0 takes `sheetId` 0 and every later sheet draws one, which is what the real API does (see
    `synth.sheet_id`) and which leaves a prose-backed spreadsheet's served id unchanged. An id
    already taken by a sibling re-draws with a salt: `gdrive_sheets` is UNIQUE on (file, sheet_id)
    because two sheets sharing one leaves the loser unaddressable."""
    taken: set[int] = set()
    out = []
    for i, sheet in enumerate(sheets):
        title = _sheet_title(sheet, i)
        sid = 0
        if i:
            salt = ""
            while (sid := synth.sheet_id(file_id, title, salt)) in taken:
                salt += "!"
        taken.add(sid)
        out.append((i, sid, title, _j(gsheets.normalise_grid(sheet["grid"]))))
    return out


def _open_pull_base(rec: dict) -> str | None:
    """The base branch an OPEN pull needs to exist, or None for anything that is not one.

    An unstated `base` is the repo's default branch, which a stated listing always holds (see
    `routers.github._branch_rows`), so there is nothing to check for it.
    """
    if rec.get("subtype") != "pull_request" or rec.get("merged_at"):
        return None
    if (rec.get("state") or "open") != "open":
        return None
    return rec.get("base") or None


def _unlisted_open_bases(declared, listed) -> list[tuple[str, str, str]]:
    """``(where, repo, base)`` for every open pull whose base a STATED branch listing omits.

    ``declared`` is one ``(where, repo, base)`` per open pull; ``listed(repo)`` answers the branch
    names that repo's record stated, or None where it stated none. One rule for both callers, so a
    load and a ``--dry-run`` cannot disagree — they differ only in where the listing comes from (a
    load can also see one an earlier ``--append`` stored; a dry run has the corpus and nothing
    else).

    A repo that states no listing has no rule to break: its branches are inferred from its pulls,
    and every pull's base is in them by construction.
    """
    out = []
    for where, repo, base in declared:
        names = listed(repo)
        if names is not None and base not in names:
            out.append((where, repo, base))
    return out


def _unlisted_base_message(repo: str, base: str) -> str:
    """The refusal for one offending pull, without the `where` its caller prefixes.

    Real cannot be in this state: deleting a branch with an open pull on it closes that pull ("If
    the branch is associated with at least one open pull request, deleting the branch closes the
    pull requests." — docs.github.com, *Creating and deleting branches within your repository*), so
    a stated listing that omits an open pull's base describes a repo that cannot exist. Served, it
    is exactly the contradiction the branch listing was rebuilt to remove: the pull advertises a
    base that `/branches/{base}` 404s.

    Refused rather than reported, unlike an unresolved `changed_paths`: a corpus is often a SLICE
    of a repo and may legitimately stop short of a file, but a repo record is the whole statement
    of that repo's branches — there is no slice of it.
    """
    return (
        f'base {base!r} is not a branch the `subtype: "repo"` record for {repo!r} lists, '
        f"and an open pull's base must exist"
    )


def _unresolved_changed_paths(declared, resolves) -> list[tuple[str, str]]:
    """``(where, path)`` for every declared path that names no ``file`` document, in corpus order.

    ``declared`` is one ``(where, repo, paths)`` per pull; ``resolves(repo, path)`` answers whether
    that repo has such a file. One rule for both callers, so what a load reports and what
    ``--dry-run`` reports cannot drift — they differ only in what they can see (a load asks the DB,
    and so finds files from an earlier ``--append``; ``--dry-run`` has the corpus and nothing else).

    Matching is exact on ``(repo, path)`` and ignores ACL, which is what the router does per caller.
    Deliberately so at serve time: a path the corpus named but this caller may not read must behave
    exactly like a typo, or the response reveals which paths exist. Import is not per-caller, so a
    path that resolves for NO caller is the one case it can call out.

    Reported, never refused. A corpus is routinely a SLICE of a repo — the same property that leaves
    a linear `parent` pointing outside it (see `_Loader.resolve_cross_references`) — so refusing
    would make a pull that states the files it really touched unimportable whenever the slice
    stopped short of one of them. And the referent may not have arrived yet: under ``--append`` the
    file document can land in a later shard, or already sit in a DB no ``--dry-run`` can see. So the
    record loads as written and the router drops the path from the changeset, as it drops one the
    caller cannot read.
    """
    out = []
    for where, repo, paths in declared:
        out.extend((where, p) for p in dict.fromkeys(paths) if not resolves(repo, p))
    return out


def _changed_path_count(n: int) -> str:
    return f"{n} path reference{'' if n == 1 else 's'} with no matching `file` document"


def _github_path_refs(where: str, repo: str, rec: dict) -> list[tuple[str, str, list[str]]]:
    """The file paths one github record names: a pull's `changed_paths`, and the anchor of every
    review comment on it.

    Both reach the same report, because both fail the same way. A review comment whose path names
    no file document is served NOWHERE — dropped from `/pulls/{n}/comments` and 404 at
    `/pulls/comments/{id}`, deliberately, so the response cannot reveal which paths exist — and
    unlike a changeset entry it left no trace at import, so the comment simply vanished."""
    refs = []
    if rec.get("changed_paths"):
        refs.append((where, repo, list(rec["changed_paths"])))
    anchors = [
        c["path"]
        for c in rec.get("comments") or []
        if isinstance(c, dict) and c.get("path") and any(k in c for k in ("line", "diff_hunk"))
    ]
    if anchors:
        refs.append((f"{where} (review comment)", repo, anchors))
    return refs


class _Loader:
    """Inserts BYO records into an open DB, accumulating the corpus-level state the principal, ACL
    and cross-reference passes need afterwards.

    A class rather than one long loop because a whole corpus and a single document (the unit a
    converting importer feeds in) have to go through ONE implementation or they drift.
    Cross-record work — a
    HubSpot association's target, a Linear parent's identifier — is deferred to
    :meth:`resolve_cross_references`, since the target may arrive on a later record.
    """

    def _assign_github_number(self, doc_id: str, repo: str, taken: dict[str, set[int]]) -> int:
        """A served number for a github row with no corpus-provided one, unique within `repo`
        among the numbers `taken` already holds for it (github's own uniqueness rule — see
        store.ID_SEED's `scope` for github).

        Called only from :meth:`resolve_github_numbers`'s second pass, never from `add`: which
        numbers are already taken in this repo depends on the WHOLE corpus, including rows that
        may not have been loaded yet, so this cannot run while records are still streaming in (see
        that method's docstring).

        Same probe shape as `_assign_confluence_id`/`_assign_hubspot_id`: seeded from the incoming
        record's own id so the same corpus produces the same number, re-seeded a few times to
        spread out, THEN walked
        unconditionally — re-seeding alone only terminates if the hash actually varies with the
        salt, and an unbounded re-seed loop hangs the importer. The walk is BOUNDED: past
        `synth.GITHUB_NUMBER_RANGE` steps every number `synth.github_number` can produce has been
        visited, so `repo` has more non-file rows than the space holds, and returning one anyway
        would break the PRIMARY KEY (repo, number) instead of failing where the problem actually
        is. Reads the range off `synth` rather than a private
        copy of the literal, so raising `synth.github_number`'s own modulus can never silently
        leave this walk still wrapping at the old, smaller one.
        """
        bucket = taken.setdefault(repo, set())
        seed = store.id_seed("github")
        n = int(seed(doc_id))
        for salt in range(1, 9):
            if n not in bucket:
                break
            n = int(seed(f"{doc_id}\x00{salt}"))
        for _ in range(synth.GITHUB_NUMBER_RANGE):
            if n not in bucket:
                return n
            n = n % synth.GITHUB_NUMBER_RANGE + 1
        raise SystemExit(
            f"github: repo {repo!r} has exhausted its {synth.GITHUB_NUMBER_RANGE}-number range; "
            f"no served number is free for {doc_id!r}"
        )

    def _assign_jira_number(self, doc_id: str, project: str, taken: dict[str, set[int]]) -> int:
        """A served key SUFFIX for a jira issue with no corpus-provided key, unique within
        `project` among the suffixes `taken` already holds for it.

        Called only from :meth:`resolve_jira_keys`'s second pass, never from `add`: which
        suffixes are already taken in this project depends on the WHOLE corpus, including rows
        that may not have been loaded yet, so this cannot run while records are still streaming in
        (see that method's docstring).

        Same probe shape as `_assign_github_number`: seeded from the incoming record's own id so
        the same corpus produces the same suffix, re-seeded a few times to spread out, THEN walked
        unconditionally — re-seeding alone only terminates if the hash actually varies with the
        salt, and an unbounded re-seed loop hung the importer once already. The walk is BOUNDED:
        past `synth.JIRA_KEY_NUMBER_RANGE` steps every suffix `synth.jira_key_number` can produce
        has been visited, so `project` has more issues than the space holds, and returning one
        anyway would break the PRIMARY KEY instead of failing where the problem actually is.
        """
        bucket = taken.setdefault(project, set())
        # Seeded from synth directly rather than through store.ID_SEED: jira's served value is
        # the whole KEY, composed from its project's prefix, so it is not a 1-arity seed over the
        # record's own id and has no registry entry (see store.ID_SEED's own comment). Only the
        # SUFFIX is probed here; resolve_jira_keys joins the prefix on.
        seed = synth.jira_key_number
        n = int(seed(doc_id))
        for salt in range(1, 9):
            if n not in bucket:
                break
            n = int(seed(f"{doc_id}\x00{salt}"))
        for _ in range(synth.JIRA_KEY_NUMBER_RANGE):
            if n not in bucket:
                return n
            n = n % synth.JIRA_KEY_NUMBER_RANGE + 1
        raise SystemExit(
            f"jira: project {project!r} has exhausted its {synth.JIRA_KEY_NUMBER_RANGE}-number "
            f"range; no served key is free for {doc_id!r}"
        )

    def _assign_github_comment_id(self, stored_id: str) -> int:
        """The `id` this comment will be served as: unique, 10 digits like real GitHub's, and stable.

        Seeded from the stored id so the same corpus always produces the same ids, then probed with
        a salt until free — a plain hash collides by the birthday bound long before a corpus runs
        out of comments, and a shared id means one comment's `url` returns another's body. A comment
        already in the DB keeps the id it has, so a re-import does not renumber it.

        Same probe shape as `_assign_github_number`/`_assign_jira_number`: re-seed a
        few times to spread out, THEN walk — but the walk is BOUNDED. Past
        `synth.GITHUB_COMMENT_ID_RANGE` steps every id `synth.github_comment_id` can produce has
        been visited, so this corpus has more comments than the space holds, and an unbounded walk
        would spin forever instead of failing where the problem actually is.

        `stored_id` is the SEED — the corpus's own comment id, or one composed from the parent's —
        and is used and discarded. The memo keyed on it lives only for this run.
        """
        if stored_id in self._gh_comment_ids:
            return self._gh_comment_ids[stored_id]
        served = synth.github_comment_id(stored_id)
        # Re-seed a few times, then walk. Re-seeding keeps ids spread out, but it only terminates
        # if the hash actually varies with the salt — walking is what makes termination
        # unconditional, and it cannot spin as long as the range has a free value.
        for salt in range(1, 9):
            if served not in self._gh_ids_taken:
                break
            served = synth.github_comment_id(f"{stored_id}\x00{salt}")
        for _ in range(synth.GITHUB_COMMENT_ID_RANGE):
            if served not in self._gh_ids_taken:
                self._gh_comment_ids[stored_id] = served
                self._gh_ids_taken.add(served)
                return served
            served = (
                synth.GITHUB_COMMENT_ID_MIN
                + (served - synth.GITHUB_COMMENT_ID_MIN + 1) % synth.GITHUB_COMMENT_ID_RANGE
            )
        raise SystemExit(
            f"github: comment ids have exhausted their {synth.GITHUB_COMMENT_ID_RANGE}-value "
            f"range; no served id is free for {stored_id!r}"
        )

    def _assign_confluence_id(self, seed: str, taken: set) -> int:
        """The `id` this page will be served as: unique, matching real Confluence's numeric content
        ids, and stable.

        Seeded from the incoming record's own id so the same corpus always produces the same ids,
        then probed against `taken` until free — a plain hash collides by the birthday bound long
        before a corpus runs out of pages, and a shared id leaves one of the two colliding pages
        unreachable at its own id.

        Called only from :meth:`resolve_probed_ids`, never from `add`: which ids are already taken
        depends on the WHOLE corpus, including the ids a later record may state outright, so this
        cannot run while records are still streaming in.

        Re-seed a few times to spread out, THEN walk — the walk is what makes termination
        unconditional, and it is BOUNDED: past `synth.CONFLUENCE_ID_RANGE` steps every id
        `synth.confluence_id` can produce has been visited, so this corpus has more pages than the
        space holds, and an unbounded walk would spin forever instead of failing where the problem
        actually is.
        """
        seed_fn = store.id_seed("confluence")
        served = seed_fn(seed)
        for salt in range(1, 9):
            if served not in taken:
                break
            served = seed_fn(f"{seed}\x00{salt}")
        for _ in range(synth.CONFLUENCE_ID_RANGE):
            if served not in taken:
                return served
            served = (
                synth.CONFLUENCE_ID_MIN
                + (served - synth.CONFLUENCE_ID_MIN + 1) % synth.CONFLUENCE_ID_RANGE
            )
        raise SystemExit(
            f"confluence: page ids have exhausted their {synth.CONFLUENCE_ID_RANGE}-value range; "
            f"no served id is free for {seed!r}"
        )

    def _assign_hubspot_id(self, seed: str, taken: set) -> str:
        """The `id` this record will be served as: unique, a numeric string matching real HubSpot's,
        and stable. Follows confluence's probe, not gmail's/notion's bare-seed shape:
        `synth.hubspot_record_id`'s 9,000,000,000 values still collide ~16 times at the
        500k-document scale this project generates, and a collision made a record unreachable at
        its own id.

        `taken` holds INTEGERS while the column stores a numeric STRING -- the probe's arithmetic is
        integer, and comparing '1000000000' against 1000000000 would never match. The conversion
        lives here so there is one place for it.
        """
        seed_fn = store.id_seed("hubspot")
        served = int(seed_fn(seed))
        for salt in range(1, 9):
            if served not in taken:
                break
            served = int(seed_fn(f"{seed}\x00{salt}"))
        for _ in range(synth.HUBSPOT_ID_RANGE):
            if served not in taken:
                return str(served)
            served = (
                synth.HUBSPOT_ID_MIN + (served - synth.HUBSPOT_ID_MIN + 1) % synth.HUBSPOT_ID_RANGE
            )
        raise SystemExit(
            f"hubspot: record ids have exhausted their {synth.HUBSPOT_ID_RANGE}-value range; "
            f"no served id is free for {seed!r}"
        )

    def _next_provisional(self, src: str):
        """A placeholder key for a row whose real one is only knowable once the whole corpus has
        been read. Unique by a per-run counter, and drawn from a space no real key can occupy:
        NEGATIVE for a github number (real ones start at 1), `-unassigned-` for a jira key (a real
        one starts with an uppercase project prefix).

        That disjointness is what removed the two-sweep write this replaced. While the value lived
        in a nullable column beside the row's identity, a provider's claim on N could be written
        before the row sitting on N had moved off it, colliding transiently under the unique index
        and aborting an `--append`. A final key can never collide with a provisional one, so the
        intermediate state has nowhere to go wrong.
        """
        self._provisional += 1
        # Typed to the column: an integer key takes a negative number (every real one is
        # positive), a text key a `-unassigned-` string (every real one starts with an uppercase
        # prefix or a digit).
        if store.id_column_type(src, store.id_column(src)) in ("INT", "INTEGER"):
            return -self._provisional
        return f"-unassigned-{self._provisional}"

    @staticmethod
    def _is_provisional(value) -> bool:
        """Whether a stored key is still a placeholder awaiting its deferred assignment."""
        if isinstance(value, int):
            return value < 0
        return str(value).startswith("-unassigned-")

    def _require_provided_id(self, src: str, where: str) -> None:
        """Refuse a record with no id of its own when appending to a source that already holds
        rows.

        A probed key is assigned by walking to the first free value, so re-importing a row draws a
        FRESH one and the row lands a second time. Nothing is left to recognise it by — the
        dataset's identifier is exactly what this change removed — so a re-import would duplicate
        in silence, which is the failure mode the whole change exists to end. Making the corpus
        state the identity turns it back into something checkable: the claim check above then sees
        the value is already taken and says so.

        Only on an append: a fresh import has nothing to be confused with. Every PROBED source is
        covered -- github, jira, confluence and hubspot -- because each has a field to state an
        identity in (see DEFERRED_ID).
        """
        if src in self._appending:
            label = DEFERRED_ID[src]
            raise SystemExit(
                f"{where}: {src} records must carry `{label}` when appending to a corpus that "
                f"already has {src} documents — without one this row cannot be told apart from a "
                f"row already imported, and would be added a second time. Stating one is how an "
                f"--append names a NEW document; there is no update path, so an id an earlier "
                f"import already answers at is refused too, and changing a document that is "
                f"already in means re-importing from scratch. (a fresh import needs no {label}.)"
            )

    # How a prefix refusal is worded, per source: what the container is called, the field the corpus
    # stated it in, and that field's plural.
    _PREFIX_NOUNS = {
        "jira": ("project", "key", "keys"),
        "linear": ("team", "identifier", "identifiers"),
    }

    def _claim_prefix(self, src: str, provided, container: str, where: str) -> None:
        """A provided id's prefix is its CONTAINER's key, held 1:1 in both directions as both real
        services are: a project/team has one key, and a key names one project/team.

        Distinct from the full-id claim: PAY-1 and PAY-2 are different keys, but in different
        projects they still fight over which project *is* PAY. And for linear it is the whole
        reason a provided identifier is worth reading at all -- an identifier is DERIVED from its
        team's key there, so `identifier: "ENG-7"` beside `team { key: "PP" }` is the issue object
        contradicting itself. Claiming the prefix here is what puts the team on ENG instead, on
        every surface that serves a key.

        Jira and linear keep separate maps: they are separate namespaces, and a refusal names the
        one it came from."""
        kind, label, plural = self._PREFIX_NOUNS[src]
        prefixes, holders = (
            (self.jira_prefixes, self.jira_prefix_holders)
            if src == "jira"
            else (self.linear_prefixes, self.linear_prefix_holders)
        )
        # Where the prefix ends differs by service: see `_linear_prefix`. Jira keeps the last-hyphen
        # cut it has always used -- `importer.erb`'s jira mapping drops the bench's `key` rather than
        # passing it through, so no slug has ever reached this claim from that side.
        prefix = _linear_prefix(provided) if src == "linear" else str(provided).rsplit("-", 1)[0]
        holder = holders.get(prefix)
        if holder is not None and holder != container:
            raise SystemExit(
                f"{where}: {label} {provided!r} carries {kind} key {prefix!r}, "
                f"which {kind} {holder!r} already holds"
            )
        held = prefixes.get(container)
        if held is not None and held != prefix:
            raise SystemExit(
                f"{where}: {label} {provided!r} would name {kind} {container!r} "
                f"{prefix!r}, but its {plural} already name it {held!r}"
            )
        holders[prefix] = container
        prefixes[container] = prefix

    def _existing_file_number(self, repo: str, path, ref, created_ts):
        """The number this SNAPSHOT of a github file already holds in this repo, or None if the
        repo does not hold it yet.

        A file is addressed by (repo, path) -- its number exists only so the row is addressable
        under the primary key -- so this is the lookup that recognises a re-imported file, in
        place of the stated id the other github rows are recognised by. It matches on the
        snapshot, `(repo, path, COALESCE(ref, created_ts))`, and not on the path alone: several
        rows may stand for one path (see store's `idx_github_file_snapshot`), and keying on the
        path made the SECOND of them adopt the first's number, which the corpus-wide identity
        check then refused as two documents sharing one served id.

        `COALESCE`, not `ref = ?`: a NULL never compares equal in SQL, so a row that omits `ref`
        would match nothing and every re-import of it would draw a fresh number and land twice.
        """
        if not path:
            return None
        row = self.conn.execute(
            "SELECT number FROM github_items WHERE repo = ? AND path = ? AND kind = 'file'"
            " AND COALESCE(ref, created_ts) = ?",
            (repo, path, ref if ref is not None else created_ts),
        ).fetchone()
        return row["number"] if row else None

    def _assign_linear_identifier(self, seed: str, team_key: str) -> str:
        """The `identifier` (`ENG-42`) this issue is served and looked up by, unique within its
        team. Same probe shape as `_assign_confluence_id`: seeded from the record's own id so the
        same corpus produces the same identifier, then walked until free.

        BOUNDED by the size of the space it walks (`synth.LINEAR_ISSUE_NUMBER_RANGE`): past that
        many steps the team holds more keyless issues than numbers, and returning one anyway would
        put two issues on one identifier -- exactly what the walk exists to prevent."""
        taken = self._linear_identifiers.setdefault(team_key, set())
        number = synth.linear_issue_number(synth.linear_identifier(seed, team_key))
        for _ in range(synth.LINEAR_ISSUE_NUMBER_RANGE):
            candidate = f"{team_key}-{number}"
            if candidate not in taken:
                taken.add(candidate)
                return candidate
            number = 1 + number % synth.LINEAR_ISSUE_NUMBER_RANGE
        raise SystemExit(
            f"linear: team {team_key} has exhausted its "
            f"{synth.LINEAR_ISSUE_NUMBER_RANGE}-value identifier range; no identifier is free "
            f"for {seed!r}"
        )

    def _message_id(self, src: str, channel: str, seed: str, created_ts, author_email, body):
        """The id a conversation message is served and addressed by, assigned once at import.

        Assigned here and probed within the channel, because a value derived per request from
        `(created_ts, thread-root key)` collides for two replies in one second: both hash the same
        root key into the same sub-second part, and one of them is reachable only at the other's.
        Teams shares the identity and append checks, with its own format and a smaller,
        exhaustively probed sub-second space.

        No deferred pass, unlike github's number: nothing in a corpus ever provides one of these
        ids, so there is no provided-beats-synthesized race to settle -- only collisions, which an
        in-run probe settles the moment they happen. The whole-second part stays the row's
        `created_ts`, which is what `store.slack_messages_at_created_ts` resolves a ts by; only the
        sub-second part moves.
        """
        fmt, fractions = _MESSAGE_ID[src]
        base = int(created_ts) if created_ts is not None else synth.epoch(seed)
        taken = self._msg_ids_taken.setdefault((src, channel), set())
        preloaded = self._msg_ids_preloaded.get((src, channel), frozenset())
        # Keyed on the message's OWN seed: a reply keyed on its thread root would share that key
        # with every other reply in the same second. A reply still sorts after its root because its
        # `created_ts` is the root's plus its position, which is where thread order comes from.
        candidate = fmt(base, seed)
        start = int(candidate) % fractions if src == "msteams" else None
        for salt in range(1, fractions + 1):
            if candidate not in taken:
                taken.add(candidate)
                return candidate
            # Taken by a row that PREDATES this run, in the same channel and second, by the same
            # author, saying the same thing: that is this message coming back, not a collision.
            # Reusing its id is what makes an --append of an already-imported corpus leave one
            # row -- the probe otherwise walked to a free fraction and imported a duplicate no
            # corpus could opt out of, since nothing in either record states an id. Only against
            # PRELOADED values: two such records in ONE run are two documents, and stay two.
            if candidate in preloaded and self._is_same_message(
                src, channel, candidate, author_email, body
            ):
                return candidate
            # Teams has only 1000 slots, and salted rehashing can revisit an occupied one and report
            # exhaustion with a slot still free, so it walks each slot once from the hashed start.
            # Slack's million keep the salted rehash.
            candidate = (
                str(base * 1000 + (start + salt) % fractions)
                if start is not None
                else fmt(base, f"{seed}\x00{salt}")
            )
        raise SystemExit(
            f"{src}: channel {channel!r} has more messages in second {base} than the "
            f"{fractions} sub-second values an id can hold; no id is free for {seed!r}"
        )

    def _slack_ts(self, channel: str, seed: str, created_ts, author_email=None, body=None):
        return self._message_id("slack", channel, seed, created_ts, author_email, body)

    def _is_same_message(self, src: str, channel: str, mid: str, author_email, body) -> bool:
        """Whether the message already stored at this id is the one now being imported.

        Author and text, because neither record states an id: the channel and the second are
        already fixed by the id itself, so those two are what is left to compare, and two messages
        agreeing on all four are indistinguishable to any client of Backlot."""
        gcol, idcol = store.grouping_col(src), store.id_column(src)
        row = self.conn.execute(
            f"SELECT author_email, content FROM {store.table(src)} "
            f"WHERE {gcol} = ? AND {idcol} = ?",
            (channel, mid),
        ).fetchone()
        return row is not None and row["author_email"] == author_email and row["content"] == body

    def __init__(self, conn, org: str, org_domain: str, *, closed: bool = False):
        self.conn = conn
        self.org = org
        self.org_domain = org_domain
        # With a roster the principal set is CLOSED: a record's emails reference it rather than
        # declaring new people (see load_roster).
        self.closed = closed
        # Skipped only for records this repo generated itself — see load_records.
        self.containers = {}  # (source_type, name) -> group_id
        self.repo_meta = {}  # repo -> the refs a `subtype: "repo"` record stated
        self.gh_open_bases = []  # (where, repo, base) per open pull, for the check below
        self.users = {}  # email -> display name
        self.groups = set()
        self.memberships = set()  # (group_id, email)
        # Accumulated against the record's DATASET id and resolved through `self.keys` when they
        # are flushed, which happens after the deferred passes have settled every probed key (see
        # load_records). So a grant is never written under a provisional key and never needs
        # rewriting -- the deferred pass moves the document, and the grant simply reads the
        # settled value later.
        self.grants = []  # (source_type, dataset id, principal_type, principal_id)
        self.counts = {}
        self.seen = set()  # (source_type, dataset id)
        # dataset id -> the SERVED key the row was written under, for rows written THIS RUN.
        # Values are tuples, positional against store.id_columns. For github and jira the value
        # starts out PROVISIONAL and is rewritten in place by the deferred pass; for every other
        # source it is final the moment the row lands.
        #
        # In memory, and gone when the load returns: the dataset's identifiers must not outlive
        # the import, which is not the same as forbidding a map while it runs. `seen`,
        # `tracker_ids`, `_confluence_ids` and `_hubspot_ids` are all already this shape.
        self.keys = {}  # (source_type, dataset id) -> tuple(served key), LAST writer wins
        # Two records may share a dataset id. For a pure-hash source they resolve to one key and
        # the upsert leaves the later one, as before; for a PROBED one they take different keys and
        # both rows survive -- so `keys`, which a cross-reference resolves through and which can
        # only name one target, is not enough to find every row still holding a provisional key.
        # These two carry the per-ROW facts instead.
        self._pending = {}  # source_type -> [(provisional key tuple, dataset id)]
        # (source_type, key tuple) -> the dataset id that landed on it, for THIS run. The upsert
        # below is keyed on the served id, so two records whose ids COLLIDE would otherwise merge
        # silently -- one document overwriting another. Two records sharing a DATASET id resolving
        # to one row is the supported case and still upserts; two DIFFERENT ones landing on one id
        # is a collision and raises.
        self._claimed = {}
        self._final = {}  # (source_type, provisional key tuple) -> settled key tuple
        # Provisional keys are handed out from a per-run counter, in a space no real key can
        # occupy: negative for a github number (real ones start at 1), `-unassigned-` for a jira key
        # (a real one starts with an uppercase prefix). So a row can land under the NOT NULL primary
        # key before the claim order is known, and a final value can never collide with a
        # provisional one still in place.
        self._provisional = 0
        # (source_type, channel) -> the message ids already issued in it. Both conversation
        # sources key a message within its channel (see store.ID_COLUMNS), so the probe is scoped
        # the same way. Preloaded by seed_tracker_ids so an append cannot hand a new message an id
        # an existing one already answers at.
        self._msg_ids_taken = {}
        # The subset of the above that a PREVIOUS run wrote, which is the only place a re-imported
        # message can be recognised: a repeat within this run is a second document (see the
        # `repeat` comment in `insert`), but a candidate already held before the run started may
        # be this very message coming back. See `_message_id`.
        self._msg_ids_preloaded = {}
        # source_type -> the keys rows written by an EARLIER import already answer at, for the
        # sources a record can state its identity to (see `_states_own_id`). Preloaded by
        # seed_tracker_ids; `_written` is this run's own, so a record repeated within one corpus
        # still upserts rather than colliding with itself.
        self._preexisting = {}
        self._written = set()
        # team key -> the identifiers already issued in it, so a synthesized one is probed rather
        # than hashed into a 9,000-value space and left to collide. Preloaded by seed_tracker_ids.
        self._linear_identifiers = {}
        # The provisional keys of `kind='file'` github rows, so resolve_github_numbers can assign
        # them AFTER every issue and pull — see its phase 2.
        self._github_file_keys = set()
        # jira only, and only until the deferred passes have run: a subtask names its parent by the
        # identifier the corpus gave it, and the KEY that resolves to is not assigned until every
        # record has been seen. `_jira_projects` is the same story for the project a row belongs
        # to, which the assignment probe needs and the provisional key cannot carry.
        # source_type -> {dataset id -> the PARENT's dataset id}. A parent is named by the
        # target's own identifier, and for a deferred source the key that resolves to is not
        # assigned until every record has been seen -- so it is recorded here and written by
        # resolve_parents.
        self._parent_seeds = {}
        self._jira_projects = {}  # dataset id -> project container
        # github comment ids are ASSIGNED rather than hashed at serve time, because a comment's own
        # `url` resolves through one and a hash into any fixed range collides by the birthday bound
        # (~4% at 27k comments) — two comments sharing an id means one comment's url returns the
        # other's body. Seeded from the stored id so it stays stable, probed so it stays unique.
        # Populated by seed_tracker_ids, for the same reason the provided ids there are.
        # In-run only: the seed is the comment's own dataset id, and two mentions of it in one run
        # must resolve to one comment. Across runs there is nothing left to memo -- the served id
        # IS the stored id now, so `_gh_ids_taken` (preloaded) is the whole cross-run fact.
        self._gh_comment_ids = {}  # seed -> served id, for comments assigned THIS run
        self._gh_ids_taken = set()
        # confluence page ids are ASSIGNED rather than hashed at serve time, for the same reason:
        # a hash into synth.confluence_id's 9,000,000 values collides by the birthday bound, and a
        # shared id leaves one page unreachable at its own id. Seeded from the record's own id so
        # it stays stable, probed so it stays unique.
        self._confluence_ids = {}  # seed -> served id, for pages assigned THIS run
        self._confluence_ids_taken = set()
        # hubspot record ids are ASSIGNED rather than hashed at serve time, following confluence's
        # shape rather than gmail's/notion's: synth.hubspot_record_id's 9,000,000,000-value space
        # still collides by the birthday bound at the corpus sizes this project generates
        # (measured: ~16 collisions at 500k documents), and a shared id leaves one record
        # unreachable at its own id. Seeded from the record's own id so it stays stable, probed so
        # it stays unique.
        self._hubspot_ids = {}  # seed -> served id, for records assigned THIS run
        self._hubspot_ids_taken = set()
        # github numbers and jira key suffixes are ASSIGNED like confluence's/hubspot's, but unlike
        # either the assignment cannot happen per-record while the corpus streams: a provided
        # `number`/`key` must claim its spelling ahead of every synthesized one, corpus-wide, and a
        # record arriving early cannot know what a LATER record will provide (see
        # resolve_github_numbers / resolve_jira_keys, which run once every record has been loaded).
        # Keeping a re-imported row on the number it already served is handled at the front instead:
        # an --append must STATE the number/key (see `_require_provided_id`).
        self.fts_ids = {}
        # True once seed_tracker_ids has seen rows already in the DB — i.e. this is an --append
        # onto a corpus that already has documents, which is where a probed source's identity has
        # to be provided rather than synthesized.
        self._appending = set()  # source_types that already have rows
        # HubSpot associations are resolved after the whole corpus is read: a link may name a target
        # that appears on a later line, and an omitted `to_type` is filled in from the target's own
        # object type. dataset id -> object_type, plus the declared links.
        self.hs_types = {}
        self.hs_links = []  # (from dataset id, from_type, declaration)
        self.hs_lists = []  # (member dataset id, object_type, list name)
        # Linear relations name a target by its dataset id and are resolved after the whole corpus
        # is read, since a target may appear on a later line.
        self.lin_links = []
        # Tracker ids the corpus stated, so a second record claiming one is refused. Two records
        # sharing a github number or jira key leaves one of them unreachable at the only id it
        # advertises. The loader is the one place that sees every row, so it is the only place the
        # claim can be checked at all.
        self.tracker_ids = {}  # (source_type, container, id) -> dataset id that claimed it
        # A jira key's prefix is its PROJECT's key, and real Jira holds that 1:1 in both
        # directions: a project has one key, a key names one project. The index can only
        # pick one side of a tie with setdefault — two projects providing `PAY-` keys left
        # `project = PAY` JQL and the role endpoint silently serving only the first, and a
        # project providing `PAY-1` beside `BILL-2` served issue keys whose prefix was not
        # their project's key. Both are corpus shapes only the loader can see and refuse.
        self.jira_prefixes = {}  # container -> prefix
        self.jira_prefix_holders = {}  # prefix -> container
        # A pull's declared changeset, resolved after the whole corpus is read: the `file` document
        # a path names may be on a later line, or in a shard already loaded.
        self.gh_changesets = []  # (where, repo, paths)
        # Linear's teams, held to the same 1:1 as jira's projects above: real Linear keeps team
        # keys workspace-unique because an identifier is DERIVED from its team's key, so a team
        # answering at two prefixes (or two teams answering at one) is a shape only the loader can
        # see. Separate maps rather than jira's: the two are different namespaces, and a refusal
        # has to name teams rather than projects.
        #
        # A container is here only once something SETTLES its key -- a provided identifier this
        # run, or the `served_key` a previous run stored (see seed_tracker_ids). A team with a
        # purely derived key is deliberately absent, so `.get(name) or synth.linear_team_key(name)`
        # is the one reading of "this team's key" everywhere.
        self.linear_prefixes = {}  # container -> prefix
        self.linear_prefix_holders = {}  # prefix -> container
        # The identifiers this run MATERIALIZED: dataset id -> (container, the prefix it was
        # stamped under, the value written). A container whose provided prefix only shows up half
        # way down the file has its keyless rows re-stamped from this once every record has been
        # seen -- see restamp_linear_identifiers.
        self._linear_stamped = {}
        # The identifiers this run's corpus STATED. A materialized value has to give one of these
        # up: a keyless row stamped before the record that states its spelling arrived took it
        # first, and the corpus's own issue then answered "Entity not found" at the id its
        # documents cite. Which of the two moves is not a tie -- what the corpus wrote is the id it
        # asked for, and what Backlot derived is a hash it can re-derive elsewhere.
        self._linear_provided = set()

    def seed_tracker_ids(self) -> None:
        """Re-read the ids already in the DB, so a claim holds ACROSS runs too.

        A fresh ``_Loader`` per :func:`load_records` sees only the shard it is loading. Without
        this, two shards appended in separate runs could each state ``PAY-7`` and neither would be
        told, leaving one row advertising an id that fetches somebody else. ``--append`` is the
        route straight into that.

        Every stored id is a claim, and reading them is the whole cross-run story: the id a row
        serves IS its primary key. What a claim cannot do is recognise a row — it says "this value
        is taken", never "taken by the document you are about to re-import". That is why an append
        has to state a probed source's identity outright — see
        `_require_provided_id`.

        The jira prefix maps are seeded from the same rows: a later shard bringing `BILL-` keys
        into a project that already answers at `PAY`, or claiming `PAY` for a second project, is
        the same 1:1 violation whether the earlier keys arrived this run or a previous one.
        """
        # Which sources already hold documents. An append into a NON-EMPTY probed source is where
        # a synthesized identity becomes indistinguishable from a re-imported one.
        for src, tbl in store.SOURCE_TABLE.items():
            if self.conn.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone():
                self._appending.add(src)
        # A comment's id is assigned rather than provided, but the claim is the same: an id already
        # issued must not be issued again by a later shard.
        for (cid,) in self.conn.execute("SELECT id FROM github_comments"):
            self._gh_ids_taken.add(cid)
        # Same claim, for confluence pages and hubspot records: an id already issued (this run or a
        # previous one) must not be handed to a second row.
        for (cid,) in self.conn.execute("SELECT id FROM confluence_pages"):
            self._confluence_ids_taken.add(cid)
        for (rid,) in self.conn.execute("SELECT id FROM hubspot_objects"):
            self._hubspot_ids_taken.add(int(rid))
        # Same claim, per channel, for the conversation sources' message ids -- and remembered
        # separately as PRE-EXISTING, which is what lets `_message_id` tell a re-imported message
        # from a new one.
        for src in THREADED_REPLIES:
            gcol, idcol = store.grouping_col(src), store.id_column(src)
            for channel, mid in self.conn.execute(
                f"SELECT {gcol}, {idcol} FROM {store.table(src)}"
            ):
                self._msg_ids_taken.setdefault((src, channel), set()).add(mid)
                self._msg_ids_preloaded.setdefault((src, channel), set()).add(mid)
        # The keys an earlier import already answers at, for the sources a record states its own
        # identity to -- the claim the four DEFERRED_ID sources get from `tracker_ids` above, for
        # the two that assign no id of their own.
        for src in ("s3", "fireflies"):
            cols = ", ".join(store.id_columns(src))
            self._preexisting[src] = {
                tuple(r) for r in self.conn.execute(f"SELECT {cols} FROM {store.table(src)}")
            }
        # Same claim, per team key, for synthesized linear identifiers. Bucketed by the
        # identifier's OWN prefix rather than by its team's derived key: a team served under a
        # corpus-provided prefix holds identifiers the derived key never names, and filing those
        # under the derivation left the probe walking a set that did not contain them -- handing a
        # new issue a spelling an existing one already answers at. The prefix IS the bucket
        # `_assign_linear_identifier` probes, which is also why two teams that reduce to one key
        # correctly share one.
        for (identifier,) in self.conn.execute(
            "SELECT identifier FROM linear_issues WHERE identifier IS NOT NULL"
        ):
            self._linear_identifiers.setdefault(_linear_prefix(identifier), set()).add(identifier)
        # Every row carries a key, stated or derived, and for a claim the difference is immaterial:
        # both mean the value is taken. The `dataset id` side of `tracker_ids` is unknowable for a
        # row from an earlier run, so it is recorded as None; the check that reads it only needs to
        # know the claim belongs to a DIFFERENT document than the one now claiming it.
        # All four probed sources, not just github and jira: without confluence's and hubspot's
        # here, a record stating an id an existing row already held went straight through the
        # upsert's `DO UPDATE` and REPLACED that row -- silently losing a document at the id it
        # was reachable by.
        for src in DEFERRED_ID:
            col = store.id_column(src)
            # `scope` is the container a claim is unique within -- a github number is per repo, and
            # nothing else is (see store.ID_COLUMNS), so the rest claim corpus-wide.
            scoped = len(store.id_columns(src)) > 1
            for row in self.conn.execute(
                f"SELECT {col} AS v, {store.grouping_col(src)} AS c FROM {store.table(src)}"
            ):
                if self._is_provisional(row["v"]):
                    continue  # unreachable mid-import, but never claim a placeholder
                scope = str(row["c"]) if scoped else ""
                self.tracker_ids[(src, scope, str(row["v"]))] = None
                if src == "jira":
                    prefix = str(row["v"]).rsplit("-", 1)[0]
                    self.jira_prefixes[str(row["c"])] = prefix
                    self.jira_prefix_holders[prefix] = str(row["c"])
        # Linear teams: the key a team answers at is settled by its FIRST import and read back
        # from `linear_teams.served_key`, not re-derived from the identifiers. That column is
        # exactly what the previous run decided (`write_containers` writes it), where an identifier
        # cannot say whether its prefix was the corpus's or Backlot's -- both spellings share the
        # one column, and the value a probe walked away from its derived spelling is recomputable
        # from neither.
        #
        # `linear_prefixes` is seeded for every team, DERIVED keys included, and that is what makes
        # an --append's rows agree with the ones already stored: a team whose first import wrote
        # only keyless issues answers at `PP-…`, and without the seed a later shard providing
        # `ENG-3` would rename the team to ENG and leave every stored row carrying a prefix that is
        # no longer its key. Seeded, that shard is refused instead.
        #
        # `linear_prefix_holders` takes only the keys a corpus SPELLED OUT. Two containers are
        # allowed to derive one key (see `synth.linear_team_key`), so holding a derived key against
        # the workspace would refuse a provided prefix that a fresh import of the same corpus
        # accepts — the append and the fresh load would disagree about the same file.
        for team, served_key in self.conn.execute(
            f"SELECT {store.grouping_col('linear')} AS team, served_key FROM linear_teams"
        ):
            team, served_key = str(team), str(served_key)
            self.linear_prefixes[team] = served_key
            if served_key != synth.linear_team_key(team):
                self.linear_prefix_holders[served_key] = team

    def add(self, rec: dict, where: str = "record") -> None:
        """Insert one BYO record's row(s). ``where`` names the record in an error message.

        The accumulators are aliased into locals below and only ever mutated in place, so the
        body stays the straight-line per-record mapping it reads as.
        """
        conn, org, org_domain = self.conn, self.org, self.org_domain
        closed, containers = self.closed, self.containers
        users, groups, memberships = self.users, self.groups, self.memberships
        grants, counts, seen = self.grants, self.counts, self.seen
        fts_ids, hs_types, hs_links = self.fts_ids, self.hs_types, self.hs_links
        lin_links = self.lin_links
        # Schema pre-validation: source_type/content/title, enums, comment/reply shapes,
        # and unknown-key rejection all come from backlot/schemas/ (see backlot.validation).
        errors = record_errors(rec)
        if errors:
            raise SystemExit(f"{where}: " + "; ".join(errors))
        src = rec["source_type"]
        # Beyond the schema: these are pairings no schema states well (see
        # _github_pairing_errors), and a record an importer in this repo generated is no likelier to
        # get a pull-only field onto an issue correctly than a hand-written one.
        if src == "github" and (bad := _github_pairing_errors(rec)):
            raise SystemExit(f"{where}: " + "; ".join(bad))
        if src == "google_drive" and (
            bad := _sheets_pairing_errors(rec)
            + _paragraphs_pairing_errors(rec)
            + _document_content_errors(rec)
        ):
            raise SystemExit(f"{where}: " + "; ".join(bad))
        gcol = store.grouping_col(src)
        container = str(rec[gcol])  # channel / mailbox / folder / repo / project / space
        # An explicit `"group": null` means the container owns NO ACL group — which is a real
        # state, not a missing value: a Gmail mailbox has no group scope (a thread is private to
        # its participants), so inferring one from the mailbox name would invent a grantable
        # principal. Only an ABSENT `group` falls back to the container slug.
        group = rec["group"] if "group" in rec else (slugify(container) or src)
        group = str(group) if group is not None else None
        containers[(src, container)] = group
        if group:
            groups.add(group)

        # A `subtype: "repo"` record is a statement ABOUT the repo, not a document in it: no
        # author, no body, no grant, and no `doc_id` to hash out of a body it does not have. It
        # writes the container's own row in `write_containers`, with every other container, and
        # stops here. Its `group` is read like any record's, so a corpus can name the repo's owning
        # group without also having to state a document in it.
        if src == "github" and rec.get("subtype") == "repo":
            self.repo_meta[container] = {
                "default_branch": rec.get("default_branch"),
                "branches": rec.get("branches"),
                "tags": rec.get("tags"),
            }
            return

        # Slack messages have no title, and a hubspot note has no name -- the one source whose
        # title is optional (see its schema).
        title = rec.get("title") or ""

        # Fireflies: `content` is DEFINED as the sentence concatenation, so the two can never be
        # allowed to disagree. A record that supplies `sentences` has its content derived from
        # them; one that supplies only `content` has its sentences parsed back out of it, so a BYO
        # author can write a plain "Speaker: text" transcript and still get per-sentence rows.
        # Either way the round-trip holds. This runs before `_doc_id`, which hashes the content —
        # so the id covers the transcript either way.
        sentences = None
        if src == "fireflies":
            given = rec.get("sentences")
            if given:
                sentences = [
                    {
                        "speaker_name": s.get("speaker_name") or s.get("speaker"),
                        "text": s.get("text") or s.get("content") or "",
                        "start_time": s.get("start_time"),
                        "end_time": s.get("end_time"),
                        "speaker_id": s.get("speaker_id"),
                        "author_email": s.get("author_email"),
                    }
                    for s in given
                ]
            else:
                # `synth.parse_transcript_text` and not an importer's own parser: it is the declared
                # inverse of the `fireflies_transcript_text` two lines below, so the pair that
                # defines `content` is one module's fixed point rather than two modules agreeing by
                # convention. A record format documents the forms it accepts; salvaging some other
                # dataset's transcript layout is that importer's job, not this loader's.
                sentences = synth.parse_transcript_text(rec.get("content") or "")
            ff_minutes = _ff_minutes(rec.get("duration"))
            synth.fireflies_fill_times(sentences, (ff_minutes * 60) if ff_minutes else None)
            ordinals: dict[str, int] = {}
            for s in sentences:
                ordinals.setdefault(s["speaker_name"] or "", len(ordinals))
                if s.get("speaker_id") is None:
                    s["speaker_id"] = ordinals[s["speaker_name"] or ""]
            rec = {**rec, "content": synth.fireflies_transcript_text(sentences)}

        # google_drive: a stated grid IS the document, so `content` is DERIVED from the first sheet
        # rather than supplied. `files.export?mimeType=text/csv` serves `content` verbatim, so this
        # is what stops Drive and the Sheets API describing one document two ways -- and it leaves
        # FTS text to index for a spreadsheet that states no prose. Like fireflies above, it runs
        # before `_doc_id` so the derived content is what gets hashed; the REST of the workbook
        # reaches the id separately, because `_doc_id` folds `sheets` in when a record states one.
        # Content alone would cover the first sheet and nothing else.
        drive_sheets = None
        if src == "google_drive" and rec.get("sheets") is not None:
            drive_sheets = rec["sheets"]
            rec = {
                **rec,
                "content": gsheets.to_csv(gsheets.normalise_grid(drive_sheets[0]["grid"])),
            }
        # And stated paragraphs or tabs are the document, its `content` their text, for the same
        # reason.
        drive_document = None
        if src == "google_drive" and (rec.get("paragraphs") or rec.get("tabs")) is not None:
            drive_document = rec
            rec = {**rec, "content": gdocs.record_text(rec)}

        doc_id = _doc_id(rec)
        # Recorded, not deduplicated: `seen` answers "is this document in the corpus" for the
        # cross-reference resolution further down. Two records sharing a (source, doc_id) are both
        # written, and the row-level upsert (`ON CONFLICT(<served key>) DO UPDATE`, below) leaves the
        # later one — which is what a direct import of the same documents produces. One real corpus
        # has four such pairs (three across sources, one within jira); skipping the repeat instead
        # would keep the earlier document and diverge.
        seen.add((src, doc_id))

        def register(email: str | None, name: str | None = None) -> None:
            # With a closed roster the principal set is the sidecar's, so a record's emails are
            # references to it rather than declarations of new people (see `load_roster`).
            if email and not closed:
                users.setdefault(email, name or _display_name(email))
                if group:
                    memberships.add((group, email))

        # `host_email` is Fireflies' own name for the doc's author, accepted so a corpus written
        # against the API needs no renaming (the generic `author_email` still works).
        author = rec.get("author_email") or (rec.get("host_email") if src == "fireflies" else None)
        register(author, rec.get("author_name") or rec.get("host_name"))
        if src == "fireflies":
            # A transcript's `user` is its organizer, a principal as its host is.
            register(rec.get("organizer_email"))
        for g in rec.get("author_groups", []):
            if not closed:
                groups.add(g)
                if author:
                    memberships.add((g, author))

        # grant tuples (principal_type, principal_id), shared by the whole thread
        readers = rec.get("readers")
        vis = rec.get("visibility")
        # `is not None`, not truthiness: an explicit `"readers": []` means NOBODY may read this
        # document — admin-only — which is a state a corpus otherwise could not express at all, and
        # the honest reading of an empty list of readers. Falling through to the public default
        # instead would make the most restrictive spelling produce the least restrictive result.
        if readers is not None:
            grant_types = []
            for pid in readers:
                ptype, pval = _principal(pid)
                grant_types.append((ptype, pval))
                if closed:
                    continue
                if ptype == "user":
                    users.setdefault(pval, _display_name(pval))
                elif ptype == "group":
                    groups.add(pval)
        elif vis == "private" and author:
            # Private TO THE PEOPLE IN IT. For a Slack thread that is every speaker and not just
            # whoever opened it: replying in a channel is being in it, so granting the root author
            # alone would put the repliers in `conversations.members` holding no key to the room.
            grant_types = [("user", e) for e in _speakers(rec, src, author)]
        elif vis == "group" and group:
            grant_types = [("group", group)]
        else:
            grant_types = [("org", org)]

        # Every per-source field is read from the top level, and each name below is one the schema
        # declares -- so an unknown key is a validation error rather than a value read and dropped.
        extras: dict = {}
        for k in (
            "labels",
            "reactions",
            "files",
            "edited",
            "to",
            "cc",
            "bcc",
            "reply_to",
            "message_id",
            "in_reply_to",
            "references",
            "attachments",
            "mime_type",
            "parents",
            "trashed",
            "state",
            "assignees",
            "merged_at",
            "head",
            "base",
            "head_repo",
            "reviews",
            "status",
            "issuetype",
            "priority",
            "components",
            "issuelinks",
            "label_ids",
            "thread",
            "html",
            "closed_at",
            "closed_by",
            "merged_by",
            "milestone",
            "requested_reviewers",
            "changed_paths",
            "number",
            "ref",
            "content_id",
            "record_id",
            "transcript_id",
            "changelog",
            "resolution",
            "resolutiondate",
            "duedate",
            "fix_versions",
            "assignee",
            "reporter",
            "minor_edit",
            "version_message",
            "version_number",
            "properties",
            "icon",
            "cover",
            "key",
            "content_type",
            "size",
            "path",
            "archived",
            # slack participants — the per-service people-and-scope field
            "participants",
            # Microsoft Teams (Graph's own field names for a chatMessage). `content_type` is
            # already listed above for s3, and each source's schema says what its own means.
            "subject",
            "message_type",
            "importance",
            "mentions",
            # Linear (its own field names: `state` not status, camelCase timestamps)
            "identifier",
            "estimate",
            "project",
            "cycle",
            "branchName",
            "dueDate",
            "assigneeName",
            "archivedAt",
            "autoArchivedAt",
            "autoClosedAt",
            "canceledAt",
            "completedAt",
            "startedAt",
            "release",
            "relations",
            "attachments",
            # Fireflies (its own field names, as the GraphQL API returns them)
            "host_email",
            "organizer_email",
            "duration",
            "summary",
            "analytics",
            "participants",
            "meeting_attendees",
            "audio_url",
            "video_url",
            "transcript_url",
            "meeting_link",
            "calendar_id",
            "calendar_type",
        ):
            if k in rec:
                extras[k] = rec[k]
        subtype = rec.get("subtype")
        parent_id = rec.get("parent")
        if src == "hubspot":
            created = _hubspot_time(rec["created"], where, "created")
            updated = _hubspot_time(rec.get("updated"), where, "updated")
        else:
            created = _epoch_field(rec["created"], where, "created")
            updated = _epoch_field(rec.get("updated"), where, "updated")
        if src == "slack":
            _check_edited(where, rec.get("edited"), created, author)

        replies = rec.get("replies") if src in THREADED_REPLIES else None
        # The ROOT's own id, which is what a reply stores as its thread reference — and it is not
        # known until the root has been inserted and probed, so `insert` fills it from here rather
        # than taking it as an argument. Slack's `thread_ts` is the root's ts and a root carries its
        # OWN (so `thread_ts == ts` marks a root); Graph's `replyToId` is NULL on a root, which is
        # why `insert` writes each source's column rather than sharing one.
        thread_root_id = None
        # Resolved before the root row is written: a thread's seconds are checked against each
        # other, so a reply out of order is refused before half of it has landed.
        reply_seconds = _thread_seconds(where, created, replies)
        # gmail's own child-row array. `replies` stays Slack-only (a Slack reply is a *reply*,
        # with reactions and files); a Gmail thread is a sequence of full RFC822 messages, each
        # with its own sender, recipients and Message-ID, so it gets an array that reads like one
        # — the same per-source choice `sentences` makes for a Fireflies transcript.
        messages = rec.get("messages") if src == "gmail" else None
        # The thread every message of this record belongs to: the record's own `thread` when it
        # names one, else its doc_id — the SAME expression `_service_columns` applies to the root,
        # so a record that opens a thread under an explicit id keeps its messages in it rather than
        # splitting them into a second thread named after the root's doc_id.
        # A gmail id is a pure hash of the seed, so the thread's SERVED id is computable here
        # without waiting for the root row to land.
        gmail_thread = (
            synth.gmail_message_id(rec.get("thread") or doc_id) if src == "gmail" else None
        )
        # The owner's display name as the corpus wrote it, under each service's own name for it:
        # gmail's owner is the MAILBOX's owner (often not the sender of any one message in the
        # thread) and fireflies' is the meeting HOST, where every other source's is the author's.
        owner_display = {
            "gmail": rec.get("mailbox_owner"),
            "fireflies": rec.get("host_name") or rec.get("author_name"),
        }.get(src, rec.get("author_name"))

        if src == "fireflies":
            # Needs the doc_id (analytics is seeded from it), so it can only run here — the
            # sentences themselves were built before `_doc_id`, above.
            secs = (_ff_minutes(rec.get("duration")) or 0) * 60 or None
            extras["analytics"] = extras.get("analytics") or synth.fireflies_analytics(
                doc_id, synth.fireflies_speaker_stats(sentences), secs
            )
            extras["participants"] = extras.get("participants") or [
                e for e in dict.fromkeys(s.get("author_email") for s in sentences) if e
            ]

        def insert(
            did,
            email,
            ttl,
            body,
            seq=0,
            sub=None,
            par=None,
            ex=None,
            cts=None,
            uts=None,
            odisp=None,
        ):
            # A parent is named by the target's dataset id; what gets STORED is the target's
            # served id. notion resolves right here — its id is a pure hash of the seed,
            # so it is the same answer whether the parent has been loaded yet or not. A DEFERRED
            # source cannot: its key is only assigned once the whole corpus has been seen, so the
            # reference is recorded and written by `resolve_parents`. linear's `parent_key` is an
            # IDENTIFIER, not an id, and is left exactly as the corpus wrote it.
            if par is not None and src in ("confluence", "jira"):
                self._parent_seeds.setdefault(src, {})[did] = par
                par = None
            elif par is not None and src == "notion":
                # Resolved inline, unlike confluence's and jira's: a notion id is a pure hash of
                # the dataset id, so it is the same answer whether the parent is in this corpus or
                # was loaded by an earlier run. The reference is still RECORDED, because a hash
                # answers for a parent that does not exist just as readily as for one that does —
                # and notion was the one hierarchy source that stored such a parent without a word,
                # serving a `parent` UUID that 404s. `resolve_parents` checks it.
                self._parent_seeds.setdefault(src, {})[did] = par
                par = synth.notion_id(par)
            cols = _service_columns(
                src,
                ex or {},
                sub,
                par,
                did,
                gmail_thread,
                seq,
                org_domain,
                cts,
                uts,
                odisp,
                where=where,
            )
            cols.update(author_email=email, content=body)
            if src not in store.TITLELESS:
                cols["title"] = ttl
            if src == "google_drive":
                cols["title_fold"] = store.drive_name_fold(ttl or "")
            if src == "s3" and cols.get("size") is None:
                cols["size"] = len((body or "").encode("utf-8"))
            cols[gcol] = container
            # ---- the row's own identity -------------------------------------------------
            # Every source's key is assigned HERE, from the incoming record's dataset id as a
            # seed, and the seed is then discarded. What differs per source is only how the
            # candidate is turned into a value that is unique:
            #
            #   pure       gmail, google_drive, notion, linear, fireflies -- the seed IS the id.
            #              Their spaces are wide enough (a full digest, or 2**63) that a collision
            #              is vanishingly unlikely, and the PRIMARY KEY turns one into a loud
            #              import failure rather than a silent shadow.
            #   probed     confluence, hubspot -- their spaces are narrow enough to collide by the
            #              birthday bound at the sizes this project generates, so an in-run memo
            #              plus the preloaded taken-set walks to the first free value.
            #   deferred   github, jira -- a PROVIDED value must claim its spelling ahead of every
            #              synthesized one, corpus-wide, and a record arriving early cannot know
            #              what a later one will provide. They land under a provisional key and
            #              resolve_github_numbers / resolve_jira_keys settle them at the end.
            #   stated     s3 -- the corpus gives (bucket, key) outright; nothing is synthesized.
            #   own pass   slack -- see `_slack_ts`. Not deferred: no corpus ever provides a ts, so
            #              there is no claim to lose a race to, only collisions to probe.
            # The key this dataset id already resolved to in this run, for the sources whose
            # identity is SYNTHESIZED: two records sharing a `doc_id` are one document, and were
            # one row until a probed source started handing the second a fresh id. The
            # sources whose id is a pure hash of the dataset id never needed this -- they land on
            # the same value twice by construction -- and the ones the corpus STATES must not have
            # it, since there the record, not the dataset id, says which document this is.
            repeat = self.keys.get((src, did))
            if src == "linear" and cols.get("identifier"):
                # A provided identifier is a claim on its team's KEY, not just on its own spelling:
                # real Linear derives an identifier from its team's key, so one issue spelling out
                # `ENG-7` is the corpus saying this team is ENG -- and its keyless siblings, its
                # `team { key }`, `team(id: "ENG")` and every filter on a team key all have to
                # agree with it. Refused here when they cannot (see `_claim_prefix`).
                self._claim_prefix("linear", cols["identifier"], container, where)
                # A repeat that now STATES its identifier is no longer a materialized row: the
                # upsert below writes the corpus's spelling over the stamped one, so leaving it
                # listed would have the re-stamp pass move an identifier the corpus wrote.
                self._linear_stamped.pop(did, None)
                # Taken, so a keyless sibling's probe never lands on it. Identifiers are not
                # required to be unique corpus-wide (5,055 repeat in one real corpus), so a
                # provided one that repeats another provided one is left alone; what this stops is
                # a SYNTHESIZED value shadowing a spelling the corpus wrote, which would leave the
                # corpus's own issue unreachable at the id its documents cite.
                self._linear_identifiers.setdefault(_linear_prefix(cols["identifier"]), set()).add(
                    str(cols["identifier"])
                )
                self._linear_provided.add(str(cols["identifier"]))
            elif src == "linear":
                # MATERIALIZE the identifier the server would otherwise synthesize per request.
                # An id that is served has to be resolvable, and every lookup reads a stored
                # column — so a serve-time-only identifier came back "Entity not found" from
                # `issue(id: "ENG-749")` even though the API had just handed the caller that exact
                # string.
                #
                # Probed, not hashed: `synth.linear_identifier` numbers within 9,000 values per
                # team, which collides by the birthday bound at ~110 keyless issues in one team —
                # and two issues sharing `ENG-2686` leaves one of them unreachable at the only
                # human-facing id it advertises, since `issue(id:)` answers the first. The same
                # probe shape as confluence's and hubspot's, and for the same reason.
                #
                # Under the team's key so far, which is PROVISIONAL: a provided identifier further
                # down the file, or in a later shard of the same load, moves the team onto a prefix
                # this row has not seen yet. `restamp_linear_identifiers` settles the container at
                # the end of the load, where every one of its rows is visible; the value written
                # here is what a container that never needs settling keeps, so the common case pays
                # no second pass.
                key = self.linear_prefixes.get(container) or synth.linear_team_key(container)
                cols["identifier"] = self._assign_linear_identifier(did, key)
                self._linear_stamped[did] = (container, key, cols["identifier"])
            if src in ("gmail", "google_drive", "notion", "linear"):
                cols["id"] = store.id_seed(src)(did)
            elif src in THREADED_REPLIES:
                idcol = store.id_column(src)
                cols[idcol] = (
                    repeat[-1]
                    if repeat is not None
                    else self._message_id(src, container, did, cols.get("created_ts"), email, body)
                )
                if src == "slack":
                    # A reply takes the root's ts (set by the caller once the root landed); a root
                    # with replies takes its own; a standalone message has no thread at all.
                    cols["thread_ts"] = (
                        thread_root_id if seq else (cols[idcol] if replies else None)
                    )
                else:
                    # Graph's `replyToId`: the root's id on a reply, NULL on a root — including a
                    # root that HAS replies, which is the difference from slack's `thread_ts`.
                    cols["reply_to_id"] = thread_root_id if seq else None
                    # Compare with the served creation milliseconds, including the synthetic
                    # fraction. A whole-second edit must not precede the message it edits.
                    edited = cols["last_edited_ts"]
                    if edited is not None and edited * 1000 < int(cols[idcol]):
                        raise SystemExit(
                            f"{where}: message {did!r}: `edited` must not precede "
                            "this message's createdDateTime"
                        )
            elif src == "fireflies":
                pass  # `_service_columns` already set `id`, honouring a provided transcript_id
            elif src == "s3":
                pass  # `_service_columns` already set `key`; `bucket` is the container below
            if src == "notion":
                # A SECOND, unrelated synthesized id for the same row -- the 2025-09-03 API's data
                # source (query target) for a database. Only for a database: real Notion has no
                # data source for a page, and NULL is no claim under the unique index rather than
                # a collision.
                #
                # Written unconditionally (the ternary, not a bare `if`): `names = list(cols)`
                # below feeds the upsert's `DO UPDATE SET col=excluded.col` list, which only clears
                # a column that is IN it. If an earlier import made this row a database and a later
                # one demotes it to a page, an `if`-only assignment would leave `cols` without the
                # key, DO UPDATE would never mention it, and the stale data-source id would keep
                # resolving -- serving a page as a data source, since get_data_source relies on a
                # match here implying subtype='database' (see store.notion_by_data_source_id).
                cols["data_source_id"] = (
                    synth.notion_data_source_id(did) if cols.get("subtype") == "database" else None
                )
            if src == "github" and cols.get("kind") == "file":
                # The schema says a file row's number is ignored, and that stays true: a file is
                # addressed by (repo, path), never by a number. It still needs one to be
                # addressable at all now that (repo, number) is the primary key, so it takes a
                # PROVISIONAL like any keyless row and the deferred pass probes it a real one --
                # after every provided issue/PR number has claimed its spelling, so a file can
                # never take a number a real issue asked for.
                #
                # A file already in the DB keeps the number it holds. That is what makes a file
                # row appendable at all: its identity is (repo, path), which the record states in
                # full, so an --append needs no `number` from the corpus -- and a corpus sharded
                # so a pull's files arrive after the pull (which this importer's own changeset
                # report tells authors to do) was otherwise unloadable past the first shard.
                # Keyed on the SNAPSHOT: `ref` when the corpus states one, else this row's own
                # clock. Two rows at one path are that file's history, and each keeps its own
                # number.
                cols["number"] = self._existing_file_number(
                    container, cols.get("path"), cols.get("ref"), created
                )
                file_row = True
            else:
                file_row = False
            if src == "jira":
                self._jira_projects[did] = container
            provisional = False
            # The key this dataset id already resolved to in this run, for the sources whose
            # identity is SYNTHESIZED: two records sharing a `doc_id` are one document, and were
            # one row until a probed source started handing the second a fresh id. The
            # sources whose id is a pure hash of the dataset id never needed this -- they land on
            # the same value twice by construction -- and the ones the corpus STATES must not have
            # it, since there the record, not the dataset id, says which document this is.
            if file_row:
                # No claim and no `_require_provided_id`: a file states its identity in full as
                # (repo, path), and its number was read off the row that path already occupies
                # (or is about to be probed). Running the stated-id claim over it would refuse a
                # re-imported file for holding its own number.
                if cols["number"] is None:
                    cols["number"] = self._next_provisional("github")
                    provisional = True
            elif src in DEFERRED_ID:
                col = store.id_column(src)
                provided = cols.get(col)
                # A provided id is a claim on one spelling, and two records cannot hold the same
                # one: whichever the key gave it to, the other would be unreachable at the only id
                # it advertises. A github number is per repository, a jira key per instance.
                if provided is not None:
                    scope = container if src == "github" else ""
                    claim = (src, scope, str(provided))
                    # Only a DIFFERENT document violates the claim. Two records may share a dataset
                    # id — both are written and the row-level upsert leaves the later one, which is
                    # what a direct import of the same documents produces. A claim carried over
                    # from an earlier run has no dataset id recorded (None), and is a violation for
                    # exactly the same reason: it belongs to a document this one is not.
                    claimed = self.tracker_ids.get(claim, _UNCLAIMED)
                    if claimed is not _UNCLAIMED and claimed != did:
                        label = DEFERRED_ID[src]
                        raise SystemExit(
                            f"{where}: {label} {provided!r} is already claimed by "
                            + (f"{claimed!r}" if claimed is not None else "a previous import")
                            + (f" in repo {scope!r}" if scope else "")
                        )
                    self.tracker_ids[claim] = did
                    if src == "jira":
                        self._claim_prefix("jira", provided, container, where)
                elif repeat is not None:
                    cols[col] = repeat[-1]  # the same document, named twice
                else:
                    self._require_provided_id(src, where)
                    cols[col] = self._next_provisional(src)
                    provisional = True
            # ---- end identity -------------------------------------------------------------
            key = tuple(cols[c] for c in store.id_columns(src))
            claimed_by = self._claimed.get((src, key))
            if claimed_by is not None and claimed_by != did:
                if file_row:
                    # A file's own message, because the generic one's advice cannot be followed
                    # here: `number` is ignored for a file row, so handing this row a different one
                    # changes nothing, and the number in `key` is an internal provisional that
                    # names nothing the author wrote. What separates two rows at one path is the
                    # snapshot they stand for.
                    # A stated `ref` WINS over `created` in the snapshot key, so telling an author
                    # with two same-`ref` rows to change a `created` sends them back to this same
                    # error. The remedy has to name the field that actually decides.
                    fix = (
                        "give one of them a different `ref`  (`ref` is what identifies the "
                        "snapshot once stated, so changing `created` alone will not separate them)"
                        if cols.get("ref")
                        else "give one of them its own `created`, or state a `ref` on each"
                    )
                    raise SystemExit(
                        f"{where}: this file row is (repo, path) = "
                        f"({container!r}, {cols.get('path')!r}) at the same snapshot as "
                        f"{claimed_by!r} in this corpus. Several rows MAY state one path -- they "
                        f"are that file's history -- but two of them cannot stand for the same "
                        f"moment, since neither would be the one the file is served at. A file's "
                        f"`number` is ignored, so a different number will not separate them: "
                        f"{fix}."
                    )
                raise SystemExit(
                    f"{where}: this row resolves to {store.id_columns(src)} = {key}, which "
                    f"{claimed_by!r} in this corpus already resolves to. Two documents cannot "
                    "share the one id the API serves them at -- one would be unreachable at it. "
                    "Give one of them a different id, or (if they are the same document) the "
                    "same one."
                )
            if (
                _states_own_id(src, rec)
                and key in self._preexisting.get(src, ())
                and (src, key) not in self._written
            ):
                raise SystemExit(
                    f"{where}: this row states {store.id_columns(src)} = {key}, which a document "
                    "from an EARLIER import already answers at. Whether this record is that "
                    "document coming back or a different one claiming its id cannot be told "
                    "apart from here, and writing it would replace that document and hand its "
                    "readers this one. Re-import the corpus from scratch, or give this record an "
                    "id no imported document holds."
                )
            self._claimed[(src, key)] = did
            self._written.add((src, key))
            names = list(cols)
            # An upsert keyed explicitly on the table's PRIMARY KEY — the id it serves — not a
            # blanket `INSERT OR REPLACE`: two records that resolve to the same key still leave the
            # later one (DO UPDATE), which is what a direct import of the same documents produces
            # (see the `seen.add` comment above) — but a conflict on any OTHER unique index (notion's
            # data_source_id) raises IntegrityError instead of SQLite's REPLACE algorithm silently
            # deleting the row already holding that value. `names` always includes every column
            # `_service_columns` + the additions above set for this src, so DO UPDATE overwrites
            # every one of them, same as OR REPLACE did.
            key_cols = store.id_columns(src)
            update_cols = [n for n in names if n not in key_cols]
            conn.execute(
                f"INSERT INTO {store.table(src)} ({', '.join(names)}) "
                f"VALUES ({', '.join('?' for _ in names)}) "
                f"ON CONFLICT({', '.join(key_cols)}) DO UPDATE SET "
                + ", ".join(f"{n}=excluded.{n}" for n in update_cols),
                [cols[n] for n in names],
            )
            # `keys` answers "what did the record called `did` resolve to", which is what a
            # cross-reference needs and which can only have one answer. `_pending` is per ROW, so
            # the deferred pass reaches every row even when two records shared a dataset id.
            #
            # Two records sharing a dataset id are ONE document, and the sources whose identity is
            # synthesized enforce that by reusing the first row's key (`repeat`, above) — so they
            # arrive here twice with the same value, which is fine. Where the corpus STATES the id
            # the record decides, and two records can leave two rows under one dataset id. Nothing
            # then says which of them the id means: `resolve` below reads this dict for a linear
            # parent, a hubspot association or a slack reply's target, and would bind to whichever
            # row was written last. Refused rather than resolved arbitrarily.
            prior = self.keys.get((src, did))
            if prior is not None and prior != key:
                raise SystemExit(
                    f"{where}: this record and an earlier one both call themselves "
                    f"{did!r}, but they resolve to different rows -- "
                    f"{store.id_columns(src)} = {prior} and {key}. Two records sharing a dataset "
                    "id are the same document, and a link that names it could only mean one of "
                    "these. Give them different dataset ids, or (if they are the same document) "
                    "the same served id."
                )
            self.keys[(src, did)] = key
            if provisional:
                self._pending.setdefault(src, []).append((key, did))
                if src == "github" and file_row:
                    self._github_file_keys.add(key)
            # Grants and FTS entries name the ROW by the key it landed under -- provisional or
            # not -- and `_settled` translates it when they are flushed, after the deferred passes.
            # Recording the dataset id instead would give two rows that shared one the same grants.
            fts_ids.setdefault(src, []).append(key)
            counts[src] = counts.get(src, 0) + 1
            for pt, pid in grant_types:
                grants.append((src, key, pt, pid))

        insert(
            doc_id,
            author,
            title,
            rec["content"],
            0,
            subtype,
            parent_id,
            extras,
            created,
            updated,
            owner_display,
        )
        if src == "google_drive":
            # After `insert`, because the sheets are keyed on the file id it assigned. REPLACE and
            # not append: the file's own row upserts, so an `--append` re-importing a workbook that
            # lost a sheet must stop serving it (see `store.gdrive_replace_sheets`).
            #
            # Runs for EVERY drive record, not only one that states a grid. A record that stops
            # stating one has to stop serving one: left behind, the stale sheets would have
            # `spreadsheets.get` answer with cells the re-derived `content` -- and so
            # `files.export` -- no longer holds, which is the one document described two ways that
            # a derived `content` exists to rule out.
            file_id = self.keys[(src, doc_id)][0]
            rows = _sheet_rows(file_id, drive_sheets) if drive_sheets is not None else []
            store.gdrive_replace_sheets(conn, file_id, rows)
            document = None
            if drive_document is not None:
                document = gdocs.from_record(file_id, drive_document)
            store.gdrive_replace_doc(conn, file_id, document)

        if src in THREADED_REPLIES:
            # The root has landed, so its id is settled — every reply below points at it. Both
            # sources are keyed (channel, <message id>), so the id is the second element.
            thread_root_id = self.keys[(src, doc_id)][1]

        if src == "linear":
            issue_id = self.keys[(src, doc_id)][0]
            for j, att in enumerate(rec.get("attachments") or [], start=1):
                url = att.get("url") if isinstance(att, dict) else str(att)
                if not url:
                    continue
                title = (
                    (att.get("title") if isinstance(att, dict) else None)
                    or url.rstrip("/").rsplit("/", 1)[-1]
                    or url
                )
                conn.execute(
                    "INSERT OR REPLACE INTO linear_attachments(id, issue_id, seq, title, url, "
                    "subtitle, source_type, created_ts) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        f"{issue_id}::a{j}",
                        issue_id,
                        j,
                        title,
                        url,
                        (att.get("subtitle") if isinstance(att, dict) else None),
                        (att.get("sourceType") if isinstance(att, dict) else None),
                        created,
                    ),
                )
            for a in rec.get("relations") or []:
                # Both ends are still DATASET ids here; resolve_cross_references translates them
                # once every record has been seen, since a target may arrive on a later line.
                lin_links.append((doc_id, a, created))

        if src == "hubspot":
            hs_types[doc_id] = container
            for a in rec.get("associations") or []:
                hs_links.append((doc_id, container, a))
            for name in rec.get("lists") or []:
                self.hs_lists.append((doc_id, container, name))

        transcript_id = self.keys[(src, doc_id)][0] if src == "fireflies" else None
        for j, s in enumerate(sentences or [], start=1):
            register(s.get("author_email"), s.get("speaker_name"))
            conn.execute(
                "INSERT OR REPLACE INTO fireflies_sentences(id, transcript_id, seq, author_email, "
                "body, created_ts, reactions, speaker_name, speaker_id, start_time, end_time) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                # A sentence sits on the MEETING's clock plus its own offset, so ordering by time
                # never shuffles a transcript (same reasoning as a comment's created + j above).
                (
                    f"{transcript_id}::s{j}",
                    transcript_id,
                    j,
                    s.get("author_email"),
                    s["text"],
                    int(created + (s.get("start_time") or 0)),
                    None,
                    s.get("speaker_name") or None,
                    s.get("speaker_id"),
                    s.get("start_time"),
                    s.get("end_time"),
                ),
            )

        # Every file path this record names — its changeset and its review-comment anchors — kept
        # for the cross-reference pass, which is the first point that can tell whether each names a
        # `file` document. The pull-only shape rules were checked at the top of this method (see
        # _github_pairing_errors).
        if src == "github":
            self.gh_changesets.extend(_github_path_refs(where, container, rec))
            if (base := _open_pull_base(rec)) is not None:
                self.gh_open_bases.append((where, container, base))

        # comments on the document — only jira/confluence/github expose them (the conversation
        # sources use `replies`)
        rec_comments = rec.get("comments") or []
        ctable = store.comment_table(src)
        if rec_comments and ctable is None:
            raise SystemExit(f"{where}: comments are not supported for source_type {src!r}")
        # The parent's SERVED key, positional against store.comment_parent_columns — for github
        # that is (repo, number), and the number may still be PROVISIONAL here: the deferred pass
        # rewrites the comment rows alongside the documents they hang off.
        parent_key = self.keys[(src, doc_id)] if rec_comments else None
        for j, c in enumerate(rec_comments, start=1):
            body = c.get("body") or c.get("content")
            register(c.get("author_email"), c.get("author_name"))
            c_ts = _epoch_field(c["created_ts"], f"{where}: comment {j}", "created_ts")
            # The corpus's own comment id is a SEED, never stored. For github it seeds the
            # id the API reports, assigned here and probed for uniqueness — a comment's `url`
            # resolves through it, so two comments sharing one means one comment's url returns the
            # other's body. For the other five it seeds a handle those APIs derive their comment id
            # from at serve time; it is composed from the PARENT'S SERVED id, so no part of the
            # dataset's identifier scheme survives in it either.
            seed_cid = c.get("id") or f"{doc_id}::c{j}"
            _cid = (
                self._assign_github_comment_id(seed_cid)
                if src == "github"
                else _child_id(parent_key[-1], j)
            )
            pcols = store.comment_parent_columns(src)
            conn.execute(
                f"INSERT OR REPLACE INTO {ctable}"
                f"(id, {', '.join(pcols)}, seq, author_email, body, created_ts, reactions) "
                f"VALUES ({', '.join('?' for _ in range(len(pcols) + 6))})",
                (
                    _cid,
                    *parent_key,
                    j,
                    c.get("author_email"),
                    body,
                    c_ts,
                    _j(c.get("reactions")),
                ),
            )
            # github's line-anchored REVIEW comments live in the same table, discriminated by
            # `path` (see store.SCHEMA). A second statement rather than widening the shared INSERT
            # above, which serves six tables that have no such columns. `path` is present and this
            # is a pull: _github_pairing_errors settled both before any row was written.
            if src == "github" and any(k in c for k in ("path", "line", "diff_hunk")):
                conn.execute(
                    "UPDATE github_comments SET path = ?, line = ?, diff_hunk = ? WHERE id = ?",
                    (c["path"], c.get("line"), c.get("diff_hunk"), _cid),
                )

        for i, rep in enumerate(replies or [], start=1):
            rep_author = rep["author_email"]
            register(rep_author, rep.get("author_name"))
            rep_id = rep.get("doc_id") or (
                "dsid_"
                + hashlib.sha256((doc_id + str(i) + rep["content"]).encode()).hexdigest()[:32]
            )
            seen.add((src, rep_id))
            # A reply is a full message — every per-message field its source declares carries
            # through (slack's reactions/files/subtype/edited, Graph's reactions/attachments/
            # mentions/importance). Its second was resolved with the rest of the thread's in
            # `_thread_seconds`, which is where the ordering rule and its refusals live.
            rep_cts = reply_seconds[i - 1]
            if src == "slack":
                _check_edited(f"{where}: reply {i}", rep.get("edited"), rep_cts, rep_author)
            insert(
                rep_id,
                rep_author,
                rep.get("title") or "",
                rep["content"],
                i,
                sub=rep.get("subtype"),
                ex=rep,
                cts=rep_cts,
            )

        # A gmail thread's later messages. Each is a full message in its own right — sender,
        # To/Cc, Message-ID, body — sharing the root's thread_id and ACL and carrying its position
        # in `thread_seq`, which is what `users.messages.list` / `users.threads.get` page over.
        for i, msg in enumerate(messages or [], start=1):
            # A message states its own sender, and no fallback to the ROOT's author stands behind
            # it: a thread's messages have different senders by definition, so attributing one to
            # whoever opened the thread would invent a sender.
            m_author = msg.get("author_email")
            register(m_author, msg.get("author_name"))
            msg_id = msg.get("doc_id") or f"{doc_id}::m{i}"
            seen.add((src, msg_id))
            insert(
                msg_id,
                m_author,
                msg.get("title") or title,
                msg["content"],
                i,
                # `thread` is forced to the ROOT's thread: a child must never open a thread of
                # its own, or `users.threads.get` would return a one-message thread.
                ex={**msg, "thread": gmail_thread},
                cts=_epoch_field(msg["created"], f"{where}: message {i}", "created"),
            )

        # Children are written under sequence ids (`::c{j}`, `::s{j}`, `thread_seq`), so a version
        # of a document with FEWER of them overwrote 1..n and left the old tail in place: a
        # transcript re-imported with one sentence served one sentence of content beside three
        # stored ones, breaking this importer's own rule that a transcript's content IS its
        # sentences. Trimmed rather than deleted-and-rewritten, so a child still in place under a
        # provisional parent key is left for `_settle` to move.
        self._trim_children(
            src,
            doc_id,
            # fireflies' child table IS `fireflies_sentences` (see store.COMMENT_TABLE) — a
            # transcript has sentences where the other five have comments.
            len(sentences or []) if src == "fireflies" else len(rec_comments),
            len(replies or []) + len(messages or []),
        )

    def _trim_children(self, src: str, doc_id: str, children: int, thread: int):
        """Drop the children of this document that a PREVIOUS version of it left behind.

        Everything past the count this version wrote, in both shapes a child takes: a row in the
        source's child table, and — for gmail and the conversation sources, whose thread members
        are full documents — a row in the source table itself, which takes its ACL grants and its
        FTS entry with it."""
        key = self.keys.get((src, doc_id))
        if key is None:
            return
        conn = self.conn
        ctable = store.comment_table(src)
        if ctable is not None:
            pcols = " AND ".join(f"{c} = ?" for c in store.comment_parent_columns(src))
            conn.execute(f"DELETE FROM {ctable} WHERE {pcols} AND seq > ?", (*key, children))
        if src in ("gmail", *THREADED_REPLIES) and thread:
            # The column that names this row's thread, per source: gmail's `thread_id` holds the
            # root's id and is corpus-wide unique, while both conversation sources scope theirs to
            # the channel. slack's `thread_ts` is on the root too, so `> 0` on thread_seq is what
            # spares it; msteams' `reply_to_id` is only ever on a reply.
            tcol = {"gmail": "thread_id", "slack": "thread_ts", "msteams": "reply_to_id"}[src]
            tval = key[0] if src == "gmail" else key[-1]
            scope = "" if src == "gmail" else " AND channel = ?"
            args = (tval,) if src == "gmail" else (tval, key[0])
            stale = [
                tuple(r)
                for r in conn.execute(
                    f"SELECT {', '.join(store.id_columns(src))} FROM {store.table(src)} "
                    f"WHERE {tcol} = ?{scope} AND thread_seq > ?",
                    (*args, thread),
                )
            ]
            if stale:
                where_key = " AND ".join(f"{c} = ?" for c in store.id_columns(src))
                for k in stale:
                    conn.execute(f"DELETE FROM {store.table(src)} WHERE {where_key}", k)
                    conn.execute(f"DELETE FROM {store.acl_table(src)} WHERE {where_key}", k)
                store.fts_add_docs(conn, src, stale)  # delete-then-reinsert: the row is gone

    def _linear_team_key(self, container: str) -> str:
        """The key this team's identifiers are prefixed with: the one its own corpus spelled out
        (this run or a stored earlier one), else the derivation from its name."""
        return self.linear_prefixes.get(container) or synth.linear_team_key(container)

    def restamp_linear_identifiers(self) -> None:
        """Re-stamp the identifiers this run materialized under the key their team ENDED UP with.

        A keyless issue is stamped the moment its record lands, and the team's key is only what the
        corpus has spelled out SO FAR at that point: a provided `PP-3` further down the file moves
        the team onto PP and leaves every row stamped before it under the name-derived `ENG`, so one
        team serves two prefixes at once. This pass runs once every record has been read, which is
        the first moment a container's key is a fact rather than a guess.

        Every materialized row of an affected container is reassigned, not only the ones carrying
        the superseded prefix, and in dataset-id order rather than arrival order. Stamping in the
        record loop can only use the prefix known so far, so the two halves of a container would
        otherwise be numbered under different rules and the identifier a keyless row ends up with
        would depend on which side of the provided line it sat on. Reassigned over the whole
        container at once, it is a function of the row set alone.

        The pass also settles the other way a stamp can go wrong, which needs no re-keying at all:
        a keyless row can be stamped with a spelling a LATER record states outright, and the probe
        that placed it had no way to know. The stamped row gives it up here, so the issue the corpus
        wrote `ENG-8774` for is the one `issue(id: "ENG-8774")` answers with.

        A PROVIDED identifier is the corpus's own spelling and never moves. Neither does anything an
        earlier run wrote: `seed_tracker_ids` reads that run's decision back off
        `linear_teams.served_key`, so a team whose stored rows are `ENG-…` is already on ENG before
        this run's first record, and an identifier that disagrees with it is refused rather than
        re-stamped (see `_claim_prefix`)."""
        stale = {
            container
            for container, key, _ in self._linear_stamped.values()
            if key != self._linear_team_key(container)
        }
        # Two reasons a stamped identifier moves. Its team's key changed, in which case the
        # container's WHOLE set is reassigned (see above); or the corpus itself states that exact
        # spelling somewhere, in which case only this row moves and the provided one stays put.
        movable = sorted(
            (did, container, key, identifier)
            for did, (container, key, identifier) in self._linear_stamped.items()
            if container in stale or identifier in self._linear_provided
        )
        if not movable:
            return  # every container was stamped under the key it ended up with, and none clashed
        # Freed FIRST, all of them, so a row can take a spelling another moving row is vacating:
        # numbers are per prefix and a container's whole set moves at once, so without this the
        # probe would walk around values nothing will hold by the time the pass returns. A spelling
        # the corpus PROVIDED is not freed — that is the row that keeps it, and the walk has to see
        # it as taken.
        for _, _, key, identifier in movable:
            if identifier not in self._linear_provided:
                self._linear_identifiers.get(key, set()).discard(identifier)
        for did, container, _, _ in movable:
            key = self._linear_team_key(container)
            identifier = self._assign_linear_identifier(did, key)
            self._linear_stamped[did] = (container, key, identifier)
            # By the row's own primary key, taken from `keys` rather than re-derived: it is what
            # the row actually landed under, including for two records that shared a dataset id.
            written = self.keys.get(("linear", did))
            if written is None:
                continue  # the row was never written
            self.conn.execute(
                f"UPDATE {store.table('linear')} SET identifier = ? "
                f"WHERE {store.id_column('linear')} = ?",
                (identifier, written[-1]),
            )

    def write_containers(self) -> None:
        """The per-service grouping rows (``slack_channels``, ``linear_teams``, ``gdrive_folders``,
        …). Deferred to the end of a load rather than written per record: a container's owning
        group is whatever its records agreed on, and the last one wins.

        Linear also gets ``served_id``/``served_key`` here, unconditionally for every row: the
        other two spellings ``team(id:)`` accepts alongside this table's own primary key (the raw
        name). No probe: like gmail/notion's own served ids the raw seed is stored as-is, since a
        collision is not a realistic concern at this digest width (see the schema comment on
        ``idx_linear_teams_served``).

        It must still fail LOUDLY if one happens, which is why the upsert below is keyed explicitly
        on ``team`` rather than being a blanket ``INSERT OR REPLACE`` -- that would resolve a
        ``served_id`` collision by silently deleting the other team's row. ``served_key`` needs no
        such guard; it is not unique to begin with (see ``linear_team_by_served_key``).

        ``served_key`` is the team's SETTLED key, not the derivation: a team whose issues spell a
        prefix out is served under that prefix everywhere, and this column is where every serving
        surface reads it from (``store.linear_team_keys``). It is also what the next
        ``--append`` seeds its prefix maps from, which is the only record of what this run decided
        -- an identifier cannot say whether its prefix was the corpus's or Backlot's."""
        # Jira Cloud project/search and Confluence Cloud v2 spaces (2026-12-28)
        # list distinct numeric ids within each service. Keep ids already issued
        # on earlier imports, even when only some of those names occur again.
        atlassian_ids = {}
        for source in ("jira", "confluence"):
            table, column = store.GROUPING[source]
            ids = dict(self.conn.execute(f"SELECT {column}, served_id FROM {table}"))
            taken = set(ids.values())
            for src, name in self.containers:
                if src != source or name in ids:
                    continue
                candidate = synth.github_user_id(name)
                while candidate in taken:
                    candidate += 1
                ids[name] = candidate
                taken.add(candidate)
            atlassian_ids[source] = ids

        for (src, name), group_id in self.containers.items():
            gtable, gcol = store.GROUPING[src]
            if src == "linear":
                self.conn.execute(
                    f"INSERT INTO {gtable}({gcol}, group_id, served_id, served_key) "
                    f"VALUES (?,?,?,?) ON CONFLICT({gcol}) DO UPDATE SET "
                    "group_id=excluded.group_id, served_id=excluded.served_id, "
                    "served_key=excluded.served_key",
                    (name, group_id, synth.linear_team_id(name), self._linear_team_key(name)),
                )
            elif src == "github":
                # The repo's own refs, from the `subtype: "repo"` record if the corpus wrote one.
                # `_j(None)` stays NULL, which is what tells "the corpus did not say" (infer the
                # branches from the pulls) apart from a stated empty list (a repo with none).
                #
                # COALESCE on each, so an `--append` whose shard says nothing about the refs keeps
                # what an earlier one stated. Every container the shard TOUCHED is upserted here,
                # and a shard carrying one issue for a repo touches it while saying nothing about
                # its refs — writing this load's NULL would turn a stated listing back into an
                # inferred one, silently. A record that wants the stated set gone says so with
                # `"branches": []`, which stores `"[]"` rather than NULL. `group_id` keeps its
                # last-write rule: an appended record always states a group, or its slug.
                meta = self.repo_meta.get(name, {})
                self.conn.execute(
                    f"INSERT INTO {gtable}({gcol}, group_id, default_branch, branches, tags) "
                    f"VALUES (?,?,?,?,?) ON CONFLICT({gcol}) DO UPDATE SET "
                    "group_id=excluded.group_id, "
                    "default_branch=COALESCE(excluded.default_branch, default_branch), "
                    "branches=COALESCE(excluded.branches, branches), "
                    "tags=COALESCE(excluded.tags, tags)",
                    (
                        name,
                        group_id,
                        meta.get("default_branch"),
                        _j(meta.get("branches")),
                        _j(meta.get("tags")),
                    ),
                )
            elif src == "jira":
                # The project's own key -- the prefix its issue keys carry. `resolve_jira_keys`
                # ran before this (see load_records' ordering) and recorded the prefix it actually
                # used in `jira_prefixes`, including for a project with no provided key at all, so
                # what lands here is always what the corpus is really served under. Upserted on
                # the PK, not `INSERT OR REPLACE`: this table now carries a non-PK UNIQUE index
                # (idx_jira_projects_key) that OR REPLACE would resolve by deleting the other
                # project's row.
                self.conn.execute(
                    f"INSERT INTO {gtable}({gcol}, key, group_id, served_id) VALUES (?,?,?,?) "
                    f"ON CONFLICT({gcol}) DO UPDATE SET key=excluded.key, group_id=excluded.group_id",
                    (
                        name,
                        self.jira_prefixes.get(name) or synth.jira_project_key(name),
                        group_id,
                        atlassian_ids[src][name],
                    ),
                )
            elif src == "confluence":
                self.conn.execute(
                    f"INSERT INTO {gtable}({gcol}, group_id, served_id) VALUES (?,?,?) "
                    f"ON CONFLICT({gcol}) DO UPDATE SET group_id=excluded.group_id",
                    (name, group_id, atlassian_ids[src][name]),
                )
            else:
                self.conn.execute(
                    f"INSERT OR REPLACE INTO {gtable}({gcol}, group_id) VALUES (?,?)",
                    (name, group_id),
                )

    def resolve_cross_references(self) -> None:
        """Resolve the links whose target may only have arrived on a later record.

        Every target is named by the DATASET id the corpus wrote, and what gets stored is the
        target's SERVED id — so each of these is a lookup through `self.keys`, the run's own
        record of what it wrote each document under.

        A target loaded by an EARLIER run cannot be resolved and is refused: the dataset's
        identifiers do not outlive the import, so there is nothing left to match one against.
        Referencing across imports is deliberately not supported, and the error says so rather than
        writing a link that would silently resolve to nothing.
        """
        conn, counts = self.conn, self.counts
        hs_types, hs_links, lin_links = self.hs_types, self.hs_links, self.lin_links

        def resolve(src: str, seed, what: str, whose: str):
            key = self.keys.get((src, seed))
            if key is None:
                raise SystemExit(
                    f"{src} {what} {whose} -> {seed!r}: target not found in this corpus. A link "
                    "names its target by the identifier the corpus gave it, and that identifier "
                    "does not outlive the import — so a target loaded by an EARLIER run can no "
                    "longer be resolved. Load the target and the record that links to it together."
                )
            return key

        # HubSpot associations: one declaration becomes two rows, because real HubSpot exposes a link
        # from both records (with a distinct type id per direction) and a corpus author should not have
        # to write it twice.
        for from_doc, from_type, a in hs_links:
            to_doc = a["to"]
            # The target's EXISTENCE is resolved from what this run wrote, regardless of whether
            # `to_type` was stated explicitly -- an explicit `to_type` names what KIND the target
            # is (the schema's own words: "default: the target record's own object_type"), not a
            # license to link to a record that was never written. Accepting one would write an
            # association `store.hubspot_associations` then returns zero rows for, forever.
            to_key = resolve("hubspot", to_doc, "association", from_doc)
            from_key = resolve("hubspot", from_doc, "association", from_doc)
            to_type = a.get("to_type") or hs_types[to_doc]
            category = a.get("category") or "HUBSPOT_DEFINED"
            label = a.get("label")
            # An explicit type_id applies only to the direction the author declared; the reverse gets
            # its own synthesized id, since the two directions never share one in real HubSpot.
            for f_id, f_type, t_id, t_type, tid in (
                (from_key[0], from_type, to_key[0], to_type, a.get("type_id")),
                (to_key[0], to_type, from_key[0], from_type, None),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO hubspot_associations(from_id, from_type, to_id, "
                    "to_type, assoc_category, assoc_type_id, label) VALUES (?,?,?,?,?,?,?)",
                    (
                        f_id,
                        f_type,
                        t_id,
                        t_type,
                        category,
                        tid or synth.hubspot_assoc_type_id(f_type, t_type),
                        label,
                    ),
                )

        # A list member is named by its served id, which a probed record has only once every
        # record is written.
        for member_doc, object_type, name in self.hs_lists:
            conn.execute(
                "INSERT OR IGNORE INTO hubspot_list_members(object_type, list_name, record_id) "
                "VALUES (?,?,?)",
                (object_type, name, resolve("hubspot", member_doc, "list", member_doc)[0]),
            )

        # Linear parents: `parent` names the target by IDENTIFIER, so it can only be resolved once
        # every issue is loaded. `Issue.children` reads `parent_id`, so without this a corpus would
        # serve `parent` but an empty `children`, and the two directions would disagree.
        if counts.get("linear"):
            key_to_id: dict[str, str] = {}
            for issue_id, ident in conn.execute(
                "SELECT id, identifier FROM linear_issues WHERE identifier IS NOT NULL ORDER BY id"
            ):
                key_to_id.setdefault(ident, issue_id)
            dangling = 0
            for issue_id, pkey in conn.execute(
                "SELECT id, parent_key FROM linear_issues WHERE parent_key IS NOT NULL"
            ).fetchall():
                target = key_to_id.get(pkey)
                if target is None:
                    # A parent names an IDENTIFIER, not a document id, and an identifier that is not
                    # in this corpus is a normal property of a real dataset rather than a corpus
                    # error: a slice of an issue tracker references issues outside it (24.8% of one
                    # real corpus's parent references do). So keep `parent_key` — it is what the
                    # corpus said — and leave `parent_id` NULL, which is exactly what
                    # `Issue.parent` serving null means. `relations` stay strict by contrast: those
                    # name a record outright, so a miss is a typo.
                    dangling += 1
                    continue
                if target != issue_id:
                    conn.execute(
                        "UPDATE linear_issues SET parent_id = ? WHERE id = ?", (target, issue_id)
                    )
            if dangling:
                print(
                    f"  linear: {dangling} parent reference(s) match no issue in this corpus; "
                    f"kept as `parent` with no resolved parent issue",
                    file=sys.stderr,
                )

        # Linear relations: resolve declared targets now that every issue id is known. A target
        # that does not exist is an error rather than a dangling relation, matching hubspot's rule.
        for from_doc, a, created_ts in lin_links:
            to_doc = a["to"]
            from_key = resolve("linear", from_doc, "relation", from_doc)
            to_key = resolve("linear", to_doc, "relation", from_doc)
            conn.execute(
                "INSERT OR REPLACE INTO linear_relations(id, from_id, to_id, type, created_ts)"
                " VALUES (?,?,?,?,?)",
                (
                    a.get("id") or f"{from_key[0]}::r{to_key[0]}",
                    from_key[0],
                    to_key[0],
                    a.get("type") or "related",
                    created_ts,
                ),
            )

        # An open pull's base, against the branch listing its repo states. Read from this run's
        # records first and the stored row second, so an `--append` whose shard carries the pull
        # is checked against the listing an earlier shard stated. Runs before `write_containers`,
        # which is what makes the stored row the EARLIER statement rather than this one.
        if self.gh_open_bases:

            def _listed(repo: str) -> set[str] | None:
                # The default branch is listed even when `branches` omits it (see
                # `routers.github._branch_rows`), so it belongs to the listing — and it has to be
                # read from WHEREVER that listing came from. Read from this run's records while
                # the listing came from the stored row, it fell back to the default's own default
                # and refused a base that the same corpus loaded whole accepts.
                meta = self.repo_meta.get(repo, {})
                stated, row = meta.get("branches"), None
                if stated is None:
                    row = store.github_repo_meta(conn, repo)
                    if row is None or row["branches"] is None:
                        return None
                    stated = json.loads(row["branches"])
                default = meta.get("default_branch") or (row and row["default_branch"])
                return {b["name"] for b in stated} | {default or store.GITHUB_DEFAULT_BRANCH}

            unlisted = _unlisted_open_bases(self.gh_open_bases, _listed)
            if unlisted:
                raise SystemExit(
                    "; ".join(
                        f"{where}: {_unlisted_base_message(repo, base)}"
                        for where, repo, base in unlisted
                    )
                )

        # A pull's declared changeset, against the `file` documents that now exist. Asked of the DB
        # rather than of this run's records, so a path whose file arrived in an earlier `--append`
        # resolves; memoized because a path repeats across the pulls that touched it.
        if self.gh_changesets:
            known: dict[tuple[str, str], bool] = {}

            def _resolves(repo: str, path: str) -> bool:
                if (repo, path) not in known:
                    known[(repo, path)] = (
                        store.get_repo_file(conn, repo, path) is not None
                    )  # ACL-free: see _unresolved_changed_paths
                return known[(repo, path)]

            unresolved = _unresolved_changed_paths(self.gh_changesets, _resolves)
            if unresolved:
                # A count, not the list: a load prints a summary and one line per path would bury
                # it. `--dry-run` names each one, which is where an author goes to fix a corpus.
                print(
                    f"  github: {_changed_path_count(len(unresolved))} in this corpus or the "
                    f"existing DB; each is dropped from the changeset or review comment that "
                    f"names it (`--dry-run` names them)",
                    file=sys.stderr,
                )

    def _settle(self, src: str, final: list) -> None:
        """Move rows in a deferred source from their provisional key to the settled one.

        ``final`` is a list of ``(provisional key tuple, new value)``, one entry per ROW — not per
        dataset id, because two records may share one and, in a probed source, both survive as
        separate rows. Three things move together, and they have to: the document row, every child
        row hanging off it, and the record of what that row is called (``keys``, which a
        cross-reference resolves through, and ``_final``, which the ACL grants and FTS ids are
        translated by when they are flushed).

        No two-sweep dance: a provisional key and a final one can never collide (see
        `_next_provisional`), so a row can be written onto its new value while another row is
        still sitting on its old one.
        """
        col = store.id_column(src)
        tbl = store.table(src)
        ctable = store.comment_table(src)
        # The comment table names the parent by its own spelling of that column, which for the two
        # deferred sources happens to match, but is read from the registry rather than assumed.
        ccols = store.comment_parent_columns(src) if ctable else ()
        where = " AND ".join(f"{c} = ?" for c in store.id_columns(src))
        cwhere = " AND ".join(f"{c} = ?" for c in ccols)
        # A child row's OWN id is composed from its parent's key (see `_child_id`), so it has to
        # move WITH the parent: a comment written while its parent still held a provisional key
        # would otherwise keep `-unassigned-3::c1` as the id the API serves it under. Recomposed in
        # SQL from the row's own `seq` so one statement covers every comment on the parent.
        # github's is exempt: its comment id is an assigned integer that does not mention its
        # parent at all (see `_assign_github_comment_id`).
        recompose = ctable and src != "github"
        for key, value in final:
            if key[-1] == value:
                continue
            scope, settled = key[:-1], (*key[:-1], value)
            self.conn.execute(f"UPDATE {tbl} SET {col} = ? WHERE {where}", (value, *scope, key[-1]))
            if ctable:
                cset = f"{ccols[-1]} = ?" + (
                    f", id = ? || '{_CHILD_SEP}' || seq" if recompose else ""
                )
                cparams = [value, value] if recompose else [value]
                self.conn.execute(
                    f"UPDATE {ctable} SET {cset} WHERE {cwhere}",
                    (*cparams, *scope, key[-1]),
                )
            self._final[(src, key)] = settled
        # `keys` is last-writer-wins per dataset id, so it is repointed by looking up what the
        # value it currently holds became -- never by replaying the list, which would leave it on
        # whichever row happened to come last in `final` rather than last in the corpus.
        for (ksrc, did), key in list(self.keys.items()):
            if ksrc == src and (src, key) in self._final:
                self.keys[(ksrc, did)] = self._final[(src, key)]

    def _settled(self, src: str, key: tuple) -> tuple:
        """The key a row ended up under, given the one it was written with."""
        return self._final.get((src, key), key)

    def resolve_github_numbers(self) -> None:
        """Assign a real `number` to every github row that landed under a provisional one, in two
        phases — corpus-provided numbers claim their spelling FIRST, corpus-wide, and only
        THEN does every remaining row probe.

        This cannot happen inside `add`'s per-record insert, which is why it is here rather than
        there: which numbers a repo's rows without one may take depends on which numbers the
        REST of the repo's rows — including ones not yet loaded — claim outright. A row processed
        early has no way to know that a later record in the same corpus will provide the exact
        number it is about to probe into; running the probe while streaming would let that early
        row win a race a real GitHub numbering scheme never lets it enter.

        Assignment runs in DATASET-ID order, which is what keeps the result independent of the
        order records happened to stream in — the property the old `ORDER BY doc_id` gave, kept
        without storing the value it ordered by.

        `kind='file'` rows are assigned here too, and last is not a place they land by accident:
        every provided issue/PR number has already claimed its spelling in phase 1, so a file can
        only ever take a number no real issue asked for. Its number is never served — a file is
        addressed by (repo, path) — it exists so the row is addressable under the primary key at
        all (see the schema).

        A provided row ALSO answering at its own synthesized spelling, as an alias, is not done on
        purpose: one row holds ONE number, and a provided issue answering at a second, unrequested
        number is not something real GitHub does either — `/issues/<not-this-issue's>` 404s there.
        Closing that gap is the point of the stored key, not a side effect of it.
        """
        if not self.counts.get("github"):
            return
        # Phase 1: every REAL number in the table claims its spelling before anything probes —
        # this run's provided ones, and any a previous run settled. Provisional numbers are
        # negative, so they are exactly the rows still to be assigned.
        taken: dict[str, set[int]] = {}
        for repo, number in self.conn.execute(
            "SELECT repo, number FROM github_items WHERE number >= 0"
        ):
            taken.setdefault(repo, set()).add(int(number))
        # Phase 2: everything else, ISSUES AND PULLS FIRST and only then files, each group in
        # dataset-id order — which is what keeps the result independent of the order records
        # happened to stream in. The provisional key breaks a tie between two records that shared a
        # dataset id, so the order is still total.
        #
        # Files last is what keeps a file's number from displacing an issue's. Provided numbers
        # claimed their spelling in phase 1, but a KEYLESS issue probes here — and sorting the two
        # groups together let a file whose dataset id happened to sort earlier take the number that
        # issue's own seed produces, silently renumbering a real issue to make room for a value no
        # route ever serves.
        final: list = []
        pending = self._pending.get("github", [])
        for key, did in sorted(pending, key=lambda e: (e[0] in self._github_file_keys, e[1], e[0])):
            repo = key[0]
            bucket = taken.setdefault(repo, set())
            candidate = self._assign_github_number(did, repo, taken)
            bucket.add(candidate)
            final.append((key, candidate))
        self._settle("github", final)

    def resolve_jira_keys(self) -> None:
        """Assign a real `key` to every jira row that landed under a provisional one, in the same
        two phases `resolve_github_numbers` uses and for the same reason: a corpus-provided key
        must claim its spelling ahead of every composed one, corpus-wide, and a record arriving
        early cannot know what a later one will provide.

        The whole key is composed here, prefix included, which is only possible at this point:
        the prefix is the PROJECT's key, and which spelling a project answers at is not settled
        until every provided key in the corpus has been seen. Composing it during the stream would
        have written the synthesized prefix onto a project whose later records provide `PAY-7`,
        leaving one project serving two spellings at once.
        """
        if not self.counts.get("jira"):
            return
        # Phase 1: every settled key claims its suffix. A provisional key has no `-N` suffix to
        # read, so those are skipped by the same test that identifies them.
        taken: dict[str, set[int]] = {}
        for project, key in self.conn.execute("SELECT project, key FROM jira_issues"):
            if str(key).startswith("-unassigned-"):
                continue
            taken.setdefault(project, set()).add(int(str(key).rsplit("-", 1)[-1]))
        final: list = []
        for key, did in sorted(self._pending.get("jira", []), key=lambda e: (e[1], e[0])):
            project = self._jira_projects[did]
            bucket = taken.setdefault(project, set())
            candidate = self._assign_jira_number(did, project, taken)
            bucket.add(candidate)
            prefix = self.jira_prefixes.get(project) or synth.jira_project_key(project)
            # Record it: a composed key names its project exactly as a provided one does, and
            # `write_containers` stores this on the project's own row.
            self.jira_prefixes.setdefault(project, prefix)
            final.append((key, f"{prefix}-{candidate}"))
        self._settle("jira", final)
        self.resolve_jira_numeric_ids()

    def resolve_jira_numeric_ids(self) -> None:
        """Assign each settled issue key a unique numeric id, retaining earlier imports' ids.

        PAY-1425 and PAY-2172 hash alike; a shared id would read back the wrong issue. New rows
        have NULL ids only during this transaction. Key order makes a fresh import independent
        of record order, while stored claims keep earlier ids stable across appends.
        """
        taken = {
            int(value)
            for (value,) in self.conn.execute(
                "SELECT numeric_id FROM jira_issues WHERE numeric_id IS NOT NULL"
            )
        }
        for (key,) in self.conn.execute(
            "SELECT key FROM jira_issues WHERE numeric_id IS NULL ORDER BY key"
        ).fetchall():
            candidate = synth.jira_numeric_id(key)
            for _ in range(synth.JIRA_NUMERIC_ID_RANGE):
                if candidate not in taken:
                    break
                candidate = (
                    synth.JIRA_NUMERIC_ID_MIN
                    + (candidate - synth.JIRA_NUMERIC_ID_MIN + 1) % synth.JIRA_NUMERIC_ID_RANGE
                )
            else:
                raise SystemExit("jira: numeric issue ids have exhausted their available range")
            self.conn.execute(
                "UPDATE jira_issues SET numeric_id = ? WHERE key = ?", (str(candidate), key)
            )
            taken.add(candidate)

    def write_linear_entities(self) -> None:
        """Store the ids Linear's by-id roots reverse: project, workflow state, label, cycle, user
        and release.

        Each is a DISTINCT value of one `linear_issues` column, hashed to a uuid the SDK asks for
        lazily (`await issue.state` fires a fresh `workflowState(id:)`). The six scans run once
        here, and the app serves them from `linear_entities`.

        Rebuilt whole rather than appended to: the source is a DISTINCT over the live table, so
        after an `--append` the correct contents are a function of every issue now present, not of
        the ones this run happened to add. A row deleted here and re-inserted with the same id is
        the same row -- these ids are pure hashes of a NAME (never probed), so nothing a client
        holds can move.
        """
        if not self.counts.get("linear"):
            return
        distinct = store.linear_distinct_values(self.conn)
        rows: list[tuple] = []
        # (kind, the id function, the rows it applies to) -- `team` and `display` are set only for
        # the kinds whose value has one, matching store.LINEAR_ENTITY_VALUE.
        for email, display in distinct["users"]:
            rows.append(("user", synth.linear_user_id(email), None, email, display))
        for team, name in distinct["states"]:
            rows.append(("state", synth.linear_state_id(name, team), team, name, None))
        for team, name in distinct["cycles"]:
            rows.append(("cycle", synth.linear_cycle_id(name, team), team, name, None))
        for name in distinct["projects"]:
            rows.append(("project", synth.linear_project_id(name), None, name, None))
        for name in distinct["labels"]:
            rows.append(("label", synth.linear_label_id(name), None, name, None))
        for name in distinct["releases"]:
            rows.append(("release", synth.linear_release_id(name), None, name, None))
        self.conn.execute("DELETE FROM linear_entities")
        # `OR REPLACE` on the (kind, served_id) primary key: two DIFFERENT names can hash to one id
        # only by a digest collision, which is vanishingly unlikely -- but the entities are drawn
        # from free-text corpus values, so the import must not abort on one. The loser is simply
        # unreachable by id, exactly as it was when this lived in a dict and `[id] = value` kept the
        # last writer.
        self.conn.executemany(
            "INSERT OR REPLACE INTO linear_entities(kind, served_id, team, name, display) "
            "VALUES (?,?,?,?,?)",
            rows,
        )

    def resolve_probed_ids(self, src: str) -> None:
        """Settle every confluence page / hubspot record that landed under a provisional id.

        The same two phases `resolve_github_numbers` runs, without the two things that make github's
        and jira's own passes special: there is no container to scope the probe to, and nothing to
        compose the value out of. Phase 1 is implicit -- every REAL value in the column is already a
        claim, whether this run's corpus stated it or a previous run assigned it -- and phase 2
        probes the rest in DATASET-ID order, which is what keeps the result independent of the order
        records happened to stream in.
        """
        if not self.counts.get(src):
            return
        col, tbl = store.id_column(src), store.table(src)
        assign = {
            "confluence": self._assign_confluence_id,
            "hubspot": self._assign_hubspot_id,
        }[src]
        # hubspot's probe works in integers (see _assign_hubspot_id); confluence's column already
        # is one.
        cast = int if src == "hubspot" else (lambda v: v)
        taken = {
            cast(v)
            for (v,) in self.conn.execute(f"SELECT {col} FROM {tbl}")
            if not self._is_provisional(v)
        }
        final: list = []
        for key, did in sorted(self._pending.get(src, []), key=lambda e: (e[1], e[0])):
            value = assign(did, taken)
            taken.add(cast(value))
            final.append((key, value))
        self._settle(src, final)

    def resolve_parents(self) -> None:
        """Point every subtask / child page at its parent's settled key.

        Runs after the deferred assignment passes rather than inside
        `resolve_cross_references`, and that ordering is the whole reason it is a separate pass: a
        parent is named by the identifier the corpus gave it, and for a deferred source the key that
        identifier resolves to does not exist until the assignment above has run.

        A parent loaded by an EARLIER run cannot be resolved and is refused -- the identifier
        naming it did not outlive that import, and writing the link anyway would leave `children`
        silently empty for a page that serves a `parent`.
        """
        self._refuse_a_page_below_itself(self._parent_seeds.get("confluence", {}))
        for src, parents in self._parent_seeds.items():
            col, tbl = store.id_column(src), store.table(src)
            for did, parent_seed in parents.items():
                key = self.keys.get((src, did))
                if key is None:
                    continue  # the row was never written
                if src == "notion":
                    # Already linked (see `insert`); what is left is whether the page it points at
                    # is really there — in this corpus or in the DB an --append is adding to.
                    if store.notion_by_id(self.conn, synth.notion_id(parent_seed)) is None:
                        raise SystemExit(
                            f"notion {key[-1]}: parent {parent_seed!r} names no imported page. The "
                            "page would serve a `parent` id that nothing resolves, and its "
                            "`children` would never list it. Load the parent, or drop the field."
                        )
                    continue
                target = self.keys.get((src, parent_seed))
                if target is None:
                    raise SystemExit(
                        f"{src} {key[-1]}: parent {parent_seed!r} was not imported in this run. A "
                        "parent is named by the identifier the corpus gave it, and that identifier "
                        "does not outlive the import -- so a parent loaded by an EARLIER run can "
                        "no longer be resolved. Load the parent and its child together."
                    )
                self.conn.execute(
                    f"UPDATE {tbl} SET parent_id = ? WHERE {col} = ?", (target[-1], key[-1])
                )

    @staticmethod
    def _refuse_a_page_below_itself(parents: dict[str, str]) -> None:
        """Refuse a Confluence page whose parent is the page itself or a page below it.

        ``parents`` is each page's parent, both by dataset id. On 2026-12-28 Confluence Cloud
        answered 400 to the page itself, `Can not set page as its own parent.`, and to a page one,
        two or three below it, `Cannot move the content here as it creates a parent-child loop.`
        """
        clear: set[str] = set()
        for did in parents:
            chain: set[str] = set()
            while did in parents and did not in clear:
                if did in chain:
                    raise SystemExit(
                        f"confluence {did!r}: parent {parents[did]!r} is the page itself or a page "
                        "below it, and Confluence refuses both. Drop the parent, or name a page "
                        "that is not below this one."
                    )
                chain.add(did)
                did = parents[did]
            clear |= chain


def _check_id_map_destination(path: Path) -> None:
    """Fail on a destination the manifest cannot be written to, BEFORE the load starts.

    A typo in an output path should cost nothing, not a full import — and the write itself happens
    after the load commits (see :func:`load_records`), where raising would leave a corpus loaded and
    the command dead. So the path is opened for append here, which reports the directory or the
    permission that a later write would have hit.

    Opening for append is also the only way to learn that an EXISTING file cannot be written, which
    probing the parent directory would miss. The cost is that it creates the file when there was
    none, so a load that fails afterwards would leave a 0-byte manifest behind — the empty file the
    ``--dry-run`` refusal exists to prevent. Hence the unlink: one this call created is removed
    again, and the real write in :func:`load_records` creates it. A file that was already there is
    left alone, stale contents and all, because it is not this function's to delete.
    """
    existed = path.exists()
    try:
        with path.open("a", encoding="utf-8"):
            pass
    except OSError as e:
        raise SystemExit(f"--id-map {path}: {e.strerror}")
    if not existed:
        path.unlink(missing_ok=True)


def _id_map_manifest(loader, conn) -> str:
    """Build the ``--id-map`` manifest: what this run served each dataset id under.

    A dataset id is a seed, never stored, so once the import ends nothing in the DB can say which
    record produced which row. Corpus-side tooling that checks documents by id (an ACL audit, a
    pass that rewrites prose to cite served ids) needs that join, and this file carries it.

    ``documents`` comes from ``loader.keys``, the run's own record of what it wrote each document
    under, settled through the deferred passes — never re-derived, so it cannot disagree with the
    row. It covers THIS run only: an ``--append`` emits the appended documents, and a sharded
    corpus concatenates one manifest per shard. ``containers`` is the current DB state instead
    (container ids are pure functions of their names, identical across runs): read back from the
    tables where the import stored them (linear, jira), or spelled by the same ``synth`` call the
    router serves them with (slack, drive, confluence). Space/project NUMERIC ids are serve-time
    spellings of the routers and are deliberately absent.
    """
    documents: dict[str, dict] = {}
    for (src, did), written in sorted(loader.keys.items()):
        key = loader._settled(src, written)
        documents.setdefault(src, {})[did] = dict(zip(store.id_columns(src), key))
    containers: dict[str, dict] = {}
    for team, sid, skey in conn.execute("SELECT team, served_id, served_key FROM linear_teams"):
        containers.setdefault("linear", {})[team] = {"id": sid, "key": skey}
    for project, key in conn.execute("SELECT project, key FROM jira_projects"):
        containers.setdefault("jira", {})[project] = {"key": key}
    for (channel,) in conn.execute("SELECT channel FROM slack_channels"):
        containers.setdefault("slack", {})[channel] = {"id": synth.slack_channel_id(channel)}
    for (channel,) in conn.execute("SELECT channel FROM msteams_channels"):
        containers.setdefault("msteams", {})[channel] = {"id": synth.msteams_channel_id(channel)}
    for (folder,) in conn.execute("SELECT folder FROM gdrive_folders"):
        containers.setdefault("google_drive", {})[folder] = {"id": synth.drive_folder_id(folder)}
    for (space,) in conn.execute("SELECT space FROM confluence_spaces"):
        containers.setdefault("confluence", {})[space] = {"key": synth.confluence_space_key(space)}
    return (
        json.dumps(
            {"format": "backlot-id-map/1", "documents": documents, "containers": containers},
            ensure_ascii=False,
            indent=1,
            sort_keys=True,
        )
        + "\n"
    )


def load(
    path: Path,
    settings: Settings | None = None,
    reset: bool = True,
    roster: Path | None = None,
    id_map: Path | None = None,
) -> dict:
    """Load a BYO-JSONL corpus — a file, a ``.jsonl.gz``, or a sharded directory — into the DB."""

    def _from_file():
        for lineno, line in corpus_records(path):
            line = line.strip()
            if not line:
                continue
            try:
                yield lineno, json.loads(line)
            except json.JSONDecodeError as e:
                raise SystemExit(f"line {lineno}: invalid JSON: {e}")

    return load_records(_from_file, settings, reset, roster, id_map=id_map)


def load_records(
    records_factory,
    settings: Settings | None = None,
    reset: bool = True,
    roster: Path | None = None,
    id_map: Path | None = None,
) -> dict:
    """Load already-parsed BYO records into the DB, leaving the previous one in place if it fails.

    A fresh (non-append) load replaces a corpus. Deleting the old DB up front would leave a typo on
    line 40,000 with no corpus at all — an empty schema-only DB beside a tokens.yaml describing the
    one that is gone — so the old file is MOVED aside and moved back if anything raises, a rename
    rather than a copy. An --append is already all-or-nothing (one commit for the whole import).
    """
    settings = settings or get_settings()
    if id_map is not None:
        _check_id_map_destination(Path(id_map))
    salvage = None
    if reset and settings.db_path.exists():
        salvage = settings.db_path.with_name(settings.db_path.name + ".replaced")
        salvage.unlink(missing_ok=True)
        settings.db_path.rename(salvage)
    try:
        result, manifest = _load_records(
            records_factory, settings, reset, roster, id_map is not None
        )
    except BaseException:
        if salvage is not None:
            settings.db_path.unlink(missing_ok=True)
            salvage.rename(settings.db_path)
        raise
    if salvage is not None:
        salvage.unlink(missing_ok=True)
    # OUTSIDE the salvage-protected region on purpose. The manifest is written after the load is
    # committed and its tokens.yaml is on disk, so a destination that fails at the last moment
    # cannot roll the DB back to a corpus the tokens no longer describe — and cannot throw away a
    # completed import over an output path. Under --append there is no salvage to restore at all,
    # so a raise in there left the rows in place and the command dead, and a re-run appended twice.
    if manifest is not None:
        Path(id_map).write_text(manifest, encoding="utf-8")
    return result


def _load_records(
    records_factory,
    settings: Settings,
    reset: bool,
    roster: Path | None,
    want_id_map: bool = False,
) -> tuple[dict, str | None]:
    """Runs :func:`_load_records_into` on a connection it closes however the load ends;
    :func:`load_records` is this plus the replace-safely dance.

    The close on a raise comes before `load_records` unlinks the half-built DB to put the previous
    one back: an unclosed connection lives as long as the traceback of the exception that left it,
    and unlinking ``db.sqlite`` with a connection to it still open raised PermissionError
    [WinError 32] on Windows 11 (2026-10-13, Python 3.14.0)."""
    conn = store.connect_rw(settings.db_path)
    try:
        return _load_records_into(conn, records_factory, settings, reset, roster, want_id_map)
    finally:
        conn.close()


def _load_records_into(
    conn,
    records_factory,
    settings: Settings,
    reset: bool,
    roster: Path | None,
    want_id_map: bool,
) -> tuple[dict, str | None]:
    """The load on ``conn``, which :func:`_load_records` opens and closes.

    ``records_factory`` returns a FRESH iterator of ``(where, record)`` pairs and may be called
    twice — the org has to be inferred from every author's address before the first grant is
    written, so a corpus is re-read rather than held in memory. ``where`` names the record in an
    error message. Every record is validated against its schema, whichever importer produced it: a
    generator in this repo is no likelier to satisfy the contract than a hand-written corpus, and a
    bug there should name the record rather than surface as a constraint violation three layers
    down.
    """

    # infer the org from the corpus (dominant email domain) before building any grants,
    # since public docs are granted to the org principal — see _infer_org. Read in its own pass,
    # keeping only the emails: a sharded corpus is streamed rather than held in memory.
    def _scanned():
        """Just what `_emails` reads, one record at a time.

        `infer_org` consumes the addresses exactly once (backlot/config.py), so nothing needs to be held:
        yielding keeps the memory constant where a list would build one dict per document plus one
        per child row — millions of them on a large corpus, in a pass whose whole point is to stream.
        """
        for _no, _rec in records_factory():
            yield {
                **{k: _rec[k] for k in ("author_email", "host_email", "readers") if k in _rec},
                **{
                    c: [
                        {"author_email": r.get("author_email")}
                        for r in (_rec.get(c) or [])
                        if isinstance(r, dict)
                    ]
                    for c in ("comments", "sentences", "messages", "replies")
                    if c in _rec
                },
            }

    roster_data = load_roster(roster) if roster else None
    closed = roster_data is not None
    # A roster states the org rather than leaving it to be guessed from the dominant author domain
    # — which a converted corpus can get wrong, since its documents also carry outside senders and
    # display-only handles. When it states BOTH, the inference pass is pure cost: every value it
    # would produce is about to be overwritten. Skipping it also halves the passes an in-memory
    # caller makes over a corpus it generates on the fly.
    stated = bool(roster_data and roster_data.get("org") and roster_data.get("org_domain"))
    if stated:
        org_name, org_domain = roster_data["org"], roster_data["org_domain"]
    else:
        org_name, org_domain = _infer_org(_scanned(), settings)
        if closed:
            org_name = roster_data.get("org") or org_name
            org_domain = roster_data.get("org_domain") or org_domain
    if not reset:
        row = conn.execute("SELECT id FROM principals WHERE type='org' LIMIT 1").fetchone()
        if row:
            org_name = row[0]
    org = org_name

    loader = _Loader(conn, org, org_domain, closed=closed)
    if not reset:
        loader.seed_tracker_ids()
    source_docs = 0
    for lineno, rec in records_factory():
        source_docs += 1
        loader.add(rec, f"line {lineno}")
    # First, and before `resolve_cross_references` in particular: a linear team's key is settled by
    # the identifiers its own issues provided, and the rows stamped under a superseded prefix are
    # re-numbered here (see restamp_linear_identifiers). A linear `parent` names its target by
    # IDENTIFIER and is resolved against the stored column, so re-stamping after that resolution
    # would leave those links pointing at spellings no row answers to any more.
    loader.restamp_linear_identifiers()
    # Order matters. The two deferred passes settle every provisional key FIRST, so that
    # everything downstream — the jira parent links, the cross-reference targets, the ACL grants
    # and the FTS ids, all of which name a document by the dataset id it came in under — resolves
    # through `loader.keys` after it holds final values rather than provisional ones.
    loader.resolve_github_numbers()
    loader.resolve_jira_keys()
    loader.resolve_probed_ids("confluence")
    loader.resolve_probed_ids("hubspot")
    loader.resolve_parents()
    loader.resolve_cross_references()
    # After the linear rows are final: its contents are a DISTINCT over them.
    loader.write_linear_entities()
    users, groups = loader.users, loader.groups
    memberships, grants = loader.memberships, loader.grants
    counts, fts_ids = loader.counts, loader.fts_ids

    if closed:
        # The roster IS the principal set: users, the groups they belong to, and the memberships
        # between them. Nothing the records referenced adds to it.
        users = {e: u["name"] for e, u in roster_data["users"].items()}
        groups = {g for u in roster_data["users"].values() for g in u["groups"]}
        memberships = {(g, e) for e, u in roster_data["users"].items() for g in u["groups"]}

    # principals: org, groups, users
    conn.execute("INSERT OR REPLACE INTO principals VALUES (?,?,?,?)", (org, "org", org, None))
    for g in groups:
        conn.execute("INSERT OR REPLACE INTO principals VALUES (?,?,?,?)", (g, "group", g, None))
    for email, name in users.items():
        conn.execute(
            "INSERT OR REPLACE INTO principals VALUES (?,?,?,?)", (email, "user", name, email)
        )
    # Every USER principal, unconditionally -- no org/group row ever reaches this loop, so there
    # is no NULL case to get wrong (see the schema comment on fireflies_users). Keyed
    # explicitly on `email` (this table's PRIMARY KEY), not a blanket `INSERT OR REPLACE`: a
    # `served_id` collision between two DIFFERENT emails must raise through the unique index
    # rather than have `OR REPLACE` silently delete the other email's row out from under it (the
    # same hazard the doc tables' own upsert avoids -- see `insert`'s comment on it).
    for email in users:
        conn.execute(
            "INSERT INTO fireflies_users(email, served_id) VALUES (?,?) "
            "ON CONFLICT(email) DO UPDATE SET served_id=excluded.served_id",
            (email, synth.fireflies_user_id(email)),
        )
    # The roster is authoritative for `deactivated` on every load, not just the first: a person a
    # later roster stops marking deactivated is un-deactivated here, the same way `closed` above
    # treats the whole principal set as replaced by what the roster currently states.
    if closed:
        for email, u in roster_data["users"].items():
            if u["deactivated"]:
                conn.execute("INSERT OR IGNORE INTO slack_deactivated_users VALUES (?)", (email,))
            else:
                conn.execute("DELETE FROM slack_deactivated_users WHERE email = ?", (email,))
    loader.write_containers()
    for g, email in memberships:
        conn.execute("INSERT OR REPLACE INTO group_members VALUES (?,?)", (g, email))
    # A grant names its document by the SERVED id, in the same columns the document table is
    # keyed on (see store.ACL_TABLE) — resolved here, once every deferred key has settled, rather
    # than written during the stream under a value that was still provisional.
    #
    # A row's grants REPLACE whatever it had, rather than adding to them: a document rewritten by
    # a later record (two records sharing a dataset id, or a re-import landing on the same
    # synthesized id) serves the later record's content, so serving the earlier record's readers
    # beside it would let a reader the corpus dropped keep reading a document it no longer names.
    # Append-only grants could widen a reader set and never narrow it, and nothing in a corpus
    # could take a reader back.
    # Clear EVERY written row, including an explicit empty reader list, which contributes
    # no entries to `grants`. The FTS worklist already records those same served row keys.
    for source_type, written_keys in fts_ids.items():
        where = " AND ".join(f"{c} = ?" for c in store.id_columns(source_type))
        keys = {loader._settled(source_type, key) for key in written_keys}
        conn.executemany(f"DELETE FROM {store.acl_table(source_type)} WHERE {where}", keys)
    for source_type, written_key, ptype, pid in grants:
        key = loader._settled(source_type, written_key)
        conn.execute(
            f"INSERT OR IGNORE INTO {store.acl_table(source_type)} "
            f"VALUES ({', '.join('?' for _ in range(len(key) + 2))})",
            (*key, ptype, pid),
        )

    # Asked of the DB rather than of each record, and BEFORE the commit that would make it a
    # corpus: the answer needs every grant, every group's membership and (under --append) the rows
    # an earlier load wrote, none of which one record can see. Raising here rolls the whole import
    # back — the load is a single transaction.
    for conv in THREADED_REPLIES:
        violations = store.conversation_membership_violations(conn, conv)
        if not violations:
            continue
        shown = "; ".join(f"{email} in #{channel}" for channel, email in violations[:10])
        rest = len(violations) - 10
        raise SystemExit(
            f"these people speak in a private {conv} channel they cannot read: "
            + shown
            + (f" (and {rest} more)" if rest > 0 else "")
            + ". Posting in a channel is being in it, yet each of them is refused the channel "
            "they posted in. "
            "Name them in that channel's `readers`, or let `visibility: private` name them by "
            "writing them as the thread's speakers."
        )
    conn.commit()
    if reset:
        store.build_fts(conn)  # full-text index for search (search.messages / confluence CQL)
    else:
        for s, ids in fts_ids.items():
            # Same resolution as the grants above: these were accumulated as dataset ids and are
            # translated to served keys now that the deferred passes have settled them.
            store.fts_add_docs(conn, s, [loader._settled(s, k) for k in ids])

    # Every principal is a document owner/reader; only some are ACCOUNTS. Without a roster the two
    # sets coincide (a corpus's authors are its users); with one, `contacts` are principals with no
    # token, so they show as owners and grantees but never authenticate.
    tokened = (
        users
        if not closed
        else {e: u["name"] for e, u in roster_data["users"].items() if u["token"]}
    )
    users_rows = {e: {"email": e, "name": n, "token": _user_token(e)} for e, n in tokened.items()}
    token_org, token_domain = org_name, org_domain
    token_admin = settings.admin_token
    if not reset and settings.tokens_path.exists():
        prev = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8")) or {}
        token_org = prev.get("org", token_org)
        token_domain = prev.get("org_domain", token_domain)
        token_admin = prev.get("admin_token", settings.admin_token)
        merged = {u["email"]: u for u in prev.get("users", [])}
        for e, row in users_rows.items():
            merged.setdefault(e, row)
        users_rows = merged
    tokens = {
        "org": token_org,
        "org_domain": token_domain,
        "admin_token": token_admin,
        "users": [users_rows[k] for k in sorted(users_rows)],
    }
    settings.tokens_path.write_text(yaml.safe_dump(tokens, sort_keys=False), encoding="utf-8")
    from backlot import oauth

    oauth.generate(settings, org=org_name)

    # `source_documents` is what the corpus OFFERED, not COUNT(*) of the rows it produced: faithful
    # parsing promotes structure (a slack thread's replies, a gmail thread's later messages) into
    # extra rows within the SAME source document, so the count is one per `records_factory()` item,
    # taken from the load pass above rather than the earlier org-inference pass (which would double
    # it — see the docstring). On append the prior value already reflects earlier loads.
    prior = 0 if reset else int(store.read_meta(conn, "source_documents") or 0)
    store.write_meta(conn, "source_documents", prior + source_docs)
    # Built while the loader and the connection are still alive; WRITTEN by `load_records`, once
    # the load can no longer be rolled back.
    manifest = _id_map_manifest(loader, conn) if want_id_map else None
    return {
        "counts": counts,
        "users": len(users),
        "groups": len(groups),
        "org": org_name,
        "org_domain": org_domain,
        "total": sum(counts.values()),
    }, manifest


def run(
    corpus: Path,
    *,
    append: bool = False,
    dry_run: bool = False,
    roster: Path | None = None,
    id_map: Path | None = None,
) -> int:
    """Load ``corpus`` into Backlot DB (or, with ``dry_run``, only validate it).

    Takes keyword arguments rather than an argv list: the command line that reaches this lives in
    ``backlot.cli``, which is where every flag and its help text is declared. Nothing here parses
    arguments, so there is no second place for a default to drift.
    """
    corpus = Path(corpus)

    if dry_run and id_map is not None:
        # The map records ids an import ASSIGNED; a validation pass assigns none, so an empty or
        # stale file would be worse than the refusal. A command line never gets this far -- `cli`
        # rejects the pair as the parameter conflict it is, with usage and an exit 2 -- so this is
        # the guard for a caller that reaches `run` directly.
        raise SystemExit("--id-map records the ids an import assigns; --dry-run assigns none")

    if dry_run:
        # A sharded artifact is checked against its manifest first: a truncated download is a
        # different failure from a bad record, and saying so is cheaper than a schema error.
        _verify_or_die(corpus)
        problems, n = [], 0
        # Enough to resolve a declared changeset afterwards: which paths each repo has, and which
        # pull declared what. Paths only — a record's content is never held, so this stays flat in a
        # pass whose whole point is to stream a corpus too large to load.
        gh_files: dict[str, set[str]] = {}
        gh_changesets: list[tuple[str, str, list[str]]] = []
        gh_listed: dict[str, set[str]] = {}
        gh_open_bases: list[tuple[str, str, str]] = []
        for lineno, line in corpus_records(corpus):
            line = line.strip()
            if not line:
                continue
            n += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as e:
                problems.append((lineno, f"invalid JSON: {e}"))
                continue
            errs = record_errors(rec)
            if isinstance(rec, dict) and rec.get("source_type") == "google_drive":
                errs += (
                    _sheets_pairing_errors(rec)
                    + _paragraphs_pairing_errors(rec)
                    + _document_content_errors(rec)
                )
            if isinstance(rec, dict) and rec.get("source_type") == "github":
                errs += _github_pairing_errors(rec)
                # Only from a record that is otherwise sound: its own `path` may be the thing that
                # is wrong, and an unresolved reference to it would then blame the pull for a typo
                # one line up.
                if not errs:
                    repo = str(rec.get("repo") or "github")  # as _Loader.add derives it
                    if rec.get("subtype") == "file" and rec.get("path"):
                        gh_files.setdefault(repo, set()).add(rec["path"])
                    elif rec.get("subtype") == "repo":
                        if rec.get("branches") is not None:
                            gh_listed[repo] = {b["name"] for b in rec["branches"]} | {
                                rec.get("default_branch") or store.GITHUB_DEFAULT_BRANCH
                            }
                    else:
                        gh_changesets.extend(_github_path_refs(f"line {lineno}", repo, rec))
                        if (base := _open_pull_base(rec)) is not None:
                            gh_open_bases.append((lineno, repo, base))
            problems.extend((lineno, m) for m in errs)
        # Cross-record, so it can only be decided once the whole corpus has been read — which is
        # why it lands in `problems` here rather than beside the per-record errors above.
        problems.extend(
            (lineno, _unlisted_base_message(repo, base))
            for lineno, repo, base in _unlisted_open_bases(gh_open_bases, gh_listed.get)
        )
        unresolved = _unresolved_changed_paths(
            gh_changesets, lambda repo, path: path in gh_files.get(repo, ())
        )
        if unresolved:
            # Reported, and the exit code left alone: a slice of a repo is a legitimate corpus, so
            # this cannot gate one (see _unresolved_changed_paths). Named one per line, because
            # finding the typo is the whole point of the report.
            print(
                f"NOTE: {_changed_path_count(len(unresolved))} in {corpus}; each is dropped "
                f"from the changeset or review comment that names it",
                file=sys.stderr,
            )
            for where, path in unresolved:
                print(f"  {where}: {path}", file=sys.stderr)
        if not problems:
            print(f"OK: {n} record(s) valid.")
            return 0
        print(f"INVALID: {len(problems)} problem(s) in {corpus}", file=sys.stderr)
        for lineno, msg in problems:
            print(f"  line {lineno}: {msg}", file=sys.stderr)
        return 1

    # The same check `--dry-run` makes, on the path that actually writes a database. A shard that is
    # short but validly terminated — what a resumed or re-uploaded download looks like — otherwise
    # loads as a quietly incomplete corpus and reports success. Measured at 0.67 s of sha256 over a
    # 1.0 GB artifact, in front of an import that writes 14 GB.
    _verify_or_die(corpus)

    settings = get_settings()
    # A sharded artifact ships its own roster beside the manifest, so importing one takes the
    # directory and nothing else; `--roster` still wins when it is given.
    if roster is None and corpus.is_dir() and (corpus / "roster.yaml").exists():
        roster = corpus / "roster.yaml"
        print(f"using the artifact's own roster: {roster}", file=sys.stderr)
    res = load(corpus, settings, reset=not append, roster=roster, id_map=id_map)
    print(f"Loaded {res['total']} document(s) into {settings.db_path}")
    if id_map is not None:
        print(f"Id map written to {id_map}")
    for src, n in sorted(res["counts"].items()):
        print(f"  {src:14s} {n}")
    print(f"Principals: {res['users']} user(s), {res['groups']} group(s)")
    print(f"Tokens written to {settings.tokens_path}")
    return 0


if __name__ == "__main__":
    # `python -m backlot.importer.byo <flags>` is `backlot import <flags>`, re-entered through the
    # CLI so the flags are parsed by the one parser that declares them. Kept because CONTRIBUTING
    # documents this spelling and it is what a source checkout without the console script has.
    from backlot.cli import BYO, module_main

    raise SystemExit(module_main(BYO, sys.argv[1:]))
