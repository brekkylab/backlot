"""Deterministic synthesis of structural metadata.

A corpus may carry no more than ``{doc_id, source_type, title, content}``. Every
structural field a real API returns (ids, timestamps, users, keys, ...) is derived
here from ``sha256(seed)`` so responses are stable and self-consistent across calls
and across paginated fetches.

All functions are pure and depend only on their arguments.
"""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timedelta, timezone

BASE_EPOCH = 1_672_531_200  # 2023-01-01T00:00:00Z
TIME_RANGE = 63_072_000  # ~2 years


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


# Crockford's base32, the alphabet a ULID is written in: I and L are dropped because they read as a
# 1, O as a 0, and U so a typed id cannot spell a word with it.
_CROCKFORD32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def _ulid(seed: str) -> str:
    """A ULID, 26 characters of Crockford's base32: a 48-bit millisecond time, then 80 bits of
    ``seed``'s digest.

    Fireflies serves ULIDs (measured 2026-10-27: 26 characters, this alphabet, upper case). The
    time is zero, which a client decodes as 1970-01-01T00:00:00Z: a measured id's time sits
    *before* its own meeting by an amount that varies (1 day 22 hours on one transcript, 4 hours
    24 minutes on another), so there is no rule to reproduce, and zero keeps the id a function of
    ``seed`` alone.
    """
    value = int(_digest(seed)[:20], 16)
    return "".join(_CROCKFORD32[(value >> shift) & 31] for shift in range(125, -1, -5))


def hnum(seed: str, start: int = 0, length: int = 8, salt: str = "") -> int:
    """A stable non-negative integer derived from a hex slice of the digest."""
    h = _digest(salt + seed) if salt else _digest(seed)
    start %= 64
    return int(h[start : start + length] or h[:length], 16)


def cloudflare_ray_id(seed: str) -> str:
    """A stable 16-character lower-case hex id for a synthesized Cloudflare response."""
    return _digest("cloudflare-ray:" + seed)[:16]


def pick(seed: str, seq, salt: str = ""):
    """Deterministically choose one element of ``seq`` for this doc."""
    seq = list(seq)
    if not seq:
        return None
    return seq[hnum(seed, salt=salt) % len(seq)]


# --- timestamps -----------------------------------------------------------------


def epoch(seed: str, base: int = BASE_EPOCH, span: int = TIME_RANGE) -> int:
    """Stable unix-second timestamp within [base, base+span)."""
    return base + (hnum(seed, 0, 8) % span)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def utc_datetime(ts: float) -> datetime:
    """``ts`` unix seconds as an aware UTC datetime.

    ``datetime.fromtimestamp`` asks the platform's C library, and on Windows that raised OSError
    [Errno 22] for -86400 and for -2208988800 while it rendered -1 (Windows 11, Python 3.14.0,
    2026-10-13); the epoch plus a ``timedelta`` rendered all three there, as it does on Linux and
    macOS. Outside ``datetime``'s years 1 to 9999 it raises OverflowError."""
    return _EPOCH + timedelta(seconds=ts)


def rfc3339(ts: int) -> str:
    """e.g. 2024-04-05T17:00:00Z (Drive / GitHub / Confluence)."""
    return utc_datetime(ts).strftime("%Y-%m-%dT%H:%M:%SZ")


def rfc3339_millis(ts: int) -> str:
    """e.g. 2024-04-05T17:00:00.000Z (Confluence version.when)."""
    return utc_datetime(ts).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def rfc3339_minute(ts: int) -> str:
    """e.g. 2024-04-05T17:00:00.000Z for a moment at 17:00:51 (Notion page/block/data source/comment).

    Measured against api.notion.com on 2026-10-20: a page, a row, their blocks and a data source
    answer the minute, with zero seconds and milliseconds, whatever second the corpus stores. A
    comment answers its minute in `created_time` and `last_edited_time` alike: one posted at
    18:23:52 on 2026-10-28 was listed at 18:23:00.000Z under 2022-06-28, 2025-09-03 and
    2026-03-11."""
    return utc_datetime(int(ts) // 60 * 60).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def rfc3339_offset_millis(ts: int) -> str:
    """e.g. 2024-04-05T17:00:51.000+00:00 (Notion database under 2025-09-03 and later).

    Measured against api.notion.com on 2026-10-20: a database under the data sources model keeps
    its seconds and milliseconds and spells the offset as ``+00:00`` in place of ``Z``. The
    corpus stores seconds only, so the milliseconds are ``.000``."""
    return utc_datetime(ts).strftime("%Y-%m-%dT%H:%M:%S.000+00:00")


def jira_datetime(ts: int) -> str:
    """e.g. 2024-04-05T17:00:00.000+0000 (Jira)."""
    return utc_datetime(ts).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def rfc2822(ts: int) -> str:
    """e.g. Fri, 05 Apr 2024 17:00:00 +0000 (Gmail Date header)."""
    return utc_datetime(ts).strftime("%a, %d %b %Y %H:%M:%S +0000")


# --- per-vendor identifiers -----------------------------------------------------


def slack_channel_id(channel_name: str) -> str:
    """Stable ``C…`` id keyed on the channel name (shared by all docs in it)."""
    h = _digest("chan:" + channel_name)
    return "C" + h[:10].upper()


_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"

# Slack's own inline markup, in the order it has to be tried: a run inside backticks is code and
# nothing inside it is re-read as bold/italic.
_SLACK_INLINE = (
    ("code", re.compile(r"`([^`\n]+)`")),
    ("bold", re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)")),
    ("italic", re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")),
    ("strike", re.compile(r"(?<!\w)~([^~\n]+)~(?!\w)")),
)
_BULLET = re.compile(r"^\s*[-*\u2022]\s+(.*)$")
_FENCE = re.compile(r"```(.*?)```", re.S)


def slack_block_id(seed: str) -> str:
    """The 5-character ``block_id`` on a rich_text block. Measured shape: base64 alphabet (a `+`
    was observed), so it is drawn from that rather than from hex."""
    n = hnum(seed, salt="blkid", length=16)
    out = []
    for _ in range(5):
        out.append(_B64[n % 64])
        n //= 64
    return "".join(out)


def _slack_inline(text: str) -> list[dict]:
    """One rich_text_section's elements. A styled run is its OWN text element and the whitespace
    between two of them is another with no style — which is what the live API returns, rather than
    one element carrying the markup characters."""
    if not text:
        return []
    for style, pat in _SLACK_INLINE:
        m = pat.search(text)
        if m:
            out = []
            out += _slack_inline(text[: m.start()])
            out.append({"type": "text", "text": m.group(1), "style": {style: True}})
            out += _slack_inline(text[m.end() :])
            return out
    return [{"type": "text", "text": text}]


def _slack_section(text: str) -> dict:
    return {"type": "rich_text_section", "elements": _slack_inline(text)}


def _slack_prose_elements(text: str) -> list[dict]:
    """Split prose into list blocks and sections. Consecutive bullet lines become ONE
    rich_text_list, which is how Slack stores them; everything else stays a section."""
    out: list[dict] = []
    run: list[str] = []
    plain: list[str] = []

    def flush_plain():
        if plain:
            body = "\n".join(plain).strip("\n")
            if body.strip():
                out.append(_slack_section(body))
            plain.clear()

    def flush_run():
        if run:
            out.append(
                {
                    "type": "rich_text_list",
                    "style": "bullet",
                    "indent": 0,
                    "border": 0,
                    "elements": [_slack_section(item) for item in run],
                }
            )
            run.clear()

    for line in text.split("\n"):
        m = _BULLET.match(line)
        if m:
            flush_plain()
            run.append(m.group(1))
        else:
            flush_run()
            plain.append(line)
    flush_run()
    flush_plain()
    return out


def slack_blocks(text: str, seed: str) -> list[dict] | None:
    """A message's ``blocks``: the one rich_text block Slack builds from what was typed.

    Derived rather than stored, because ``text`` keeps the original markup in a real response too —
    the block is a second rendering of the same string, not a different message. Four shapes are
    produced, each measured against the live API:

    * a fenced run -> ``rich_text_preformatted`` (with ``border``, which the live payload carries)
    * consecutive bullet lines -> ``rich_text_list``
    * `code` / *bold* / _italic_ / ~strike~ -> one text element per run, carrying ``style``
    * anything else -> a plain ``rich_text_section``

    Slack's own ``<@U…>`` / ``<#C…>`` / ``<http…|label>`` encodings are NOT parsed into mention,
    channel and link elements: no corpus writes them (measured at 0% across the ERB slack corpus),
    so that branch would be code that never runs. Emoji are left inside their text run for the same
    reason the encodings are — the element shape was never observed.

    Returns None for a message with no text, which has no block to build.
    """
    if not text or not text.strip():
        return None
    elements: list[dict] = []
    pos = 0
    for m in _FENCE.finditer(text):
        elements += _slack_prose_elements(text[pos : m.start()])
        body = m.group(1).strip("\n")
        elements.append(
            {
                "type": "rich_text_preformatted",
                "elements": [{"type": "text", "text": body}],
                "border": 0,
            }
        )
        pos = m.end()
    elements += _slack_prose_elements(text[pos:])
    if not elements:
        return None
    return [{"type": "rich_text", "block_id": slack_block_id(seed), "elements": elements}]


def slack_client_msg_id(seed: str) -> str:
    """Slack's ``client_msg_id``: a v4 UUID, not an opaque token.

    Measured — every live value is 36 characters in canonical 8-4-4-4-12 form with the version
    nibble and variant bits of a v4 (`c0524382-348d-4a0e-824a-a58e96ed76c3`), which is what the
    posting client generates. A 16-hex token passed anything that only reads the field, and failed
    anything that validates it as a UUID."""
    return _uuid_from("slack-cmid:" + seed)


def slack_user_id(email: str) -> str:
    h = _digest("user:" + email)
    return "U" + h[:10].upper()


# How many distinct messages one channel-second can hold — the six-digit fraction of a Slack ts.
# Named because the importer's probe walks exactly this many steps before giving up (see
# byo._Loader._slack_ts) rather than looping forever on a second it can never place a message in.
SLACK_TS_FRACTIONS = 1_000_000


def slack_fmt_ts(epoch_sec: int, key: str) -> str:
    """Format a Slack ts ``<epoch>.<6 digits>`` for a given second, with the
    micro-fraction keyed on ``key`` so every message in a thread shares it."""
    micro = hnum(key, 12, 6) % SLACK_TS_FRACTIONS
    return f"{int(epoch_sec)}.{micro:06d}"


def msteams_channel_id(channel_name: str) -> str:
    """A Graph channel id, ``19:<32 hex>@thread.tacv2``.

    The shape is quoted from the vendor's own examples — ``channel-list`` returns
    ``19:561fbdbbfca848a484f0a6f00ce9dbbd@thread.tacv2``. Nothing parses it (Microsoft says to
    treat it as opaque), but a client percent-encodes it into a URL, so the two reserved
    characters real ids carry have to be there.
    """
    return "19:" + _digest("msteams-chan:" + channel_name)[:32] + "@thread.tacv2"


def msteams_team_id(org: str) -> str:
    """The one team's id: a GUID, which is the Entra group id Graph addresses a team by."""
    return _uuid_from("msteams-team:" + org)


def msteams_tenant_id(org: str) -> str:
    """The Entra tenant id a channel and a message webUrl both carry."""
    return _uuid_from("msteams-tenant:" + org)


def msteams_user_id(email: str) -> str:
    """An Entra user object id — what ``from.user.id``, ``/users/{id}`` and a member's
    ``userId`` all carry."""
    return _uuid_from("msteams-user:" + email)


def msteams_member_id(tenant_id: str, channel_id: str, user_id: str) -> str:
    """A channel membership id: base64 of ``0##2##<tenantId>##<channelId>##<userId>``.

    Every member id read off graph.microsoft.com on 2026-10-20, of a standard channel and a private
    one alike, decoded to exactly that. Microsoft documents the value as opaque, so this is not a
    contract a client may rely on — it is what makes Backlot's ids indistinguishable from real ones
    for the clients that log or diff them.
    """
    return base64.b64encode(f"0##2##{tenant_id}##{channel_id}##{user_id}".encode()).decode()


def msteams_attachment_id(message_id: str, position: int) -> str:
    """A file attachment's id, a GUID as live ones are, for a corpus that states none."""
    return _uuid_from(f"msteams-attachment:{message_id}:{position}")


# Capacity of Backlot's synthetic channel-second id space, not a Microsoft throughput limit.
# Millisecond-shaped ids resemble Graph examples, but Microsoft declares ids opaque strings.
# The importer's collision probe walks exactly this many steps.
MSTEAMS_ID_FRACTIONS = 1000


def msteams_fmt_id(epoch_sec: int, key: str) -> str:
    """A Graph channel-message id for a given second: epoch milliseconds as a decimal string, with
    the millisecond keyed on ``key``."""
    milli = hnum(key, 12, 6) % MSTEAMS_ID_FRACTIONS
    return str(int(epoch_sec) * 1000 + milli)


def gmail_id(seed: str, salt: str = "msg") -> str:
    """An opaque 16-hex token, used for attachment ids — the value is never parsed, so it
    deliberately spans the full 64-bit range. A *message* id is parsed by Gmail and must not; use
    ``gmail_message_id``. Slack's ``client_msg_id`` was minted here once and is not: it is a v4
    UUID (see ``slack_client_msg_id``)."""
    return hnum(seed, salt=salt, length=16).__format__("016x")


# Gmail parses a message id as a signed 64-bit integer, so 2**63 is the ceiling. Measured against
# the live API: `7fffffffffffffff` resolves (404, a real id shape) while `8000000000000000` and
# `ffffffffffffffff` are refused with 400 "Invalid id value". Unmasked, half of any digest-derived
# id lands above the line — measured, 278,278 of one corpus's 556,238 messages.
GMAIL_ID_MAX = 2**63


def gmail_message_id(key: str) -> str:
    """The served id for a Gmail message or thread: lowercase hex below ``GMAIL_ID_MAX``, up to 16
    digits with no zeros in front.

    Threads share this space, as they do in real Gmail: a message's id is this function over its
    dataset id, and its thread's is this function over the thread's key (see ``gmail_messages`` in
    ``store.SCHEMA``).

    Unpadded, unlike the opaque ``gmail_id`` above: real Gmail renders the id as an integer, so an
    id whose top nibble is zero is 15 digits there."""
    return f"{hnum(key, salt='msg', length=16) % GMAIL_ID_MAX:x}"


def gmail_draft_id(message_id: str) -> str:
    """A stable draft id from its message id. Gmail drafts.list, 2026-12-15, returned
    ``r`` or ``r-`` and 19 decimal digits. Use the positive form."""
    return f"r{10**18 + hnum(message_id, salt='draft', length=16) % (9 * 10**18)}"


def drive_folder_id(container: str) -> str:
    """A folder's served id: ``0A`` plus 17 base64url characters — the shape and length of a real
    Drive top-level (shared-drive) id, which is what Backlot's folders are: containers hanging
    directly under the root with nothing above them.

    Base64url rather than the hex slice this used to be, for the reason ``gdrive_file_id`` gives:
    hex spans 16 of the 64 symbols a real id draws on, so it reads noticeably unlike one. The
    ``0A`` prefix stays, and stays load-bearing — see ``gdrive_file_id`` on why the two id spaces
    must not meet."""
    digest = hashlib.sha256(("folder:" + container).encode("utf-8")).digest()
    return "0A" + base64.urlsafe_b64encode(digest)[:17].decode("ascii")


def drive_root_id(email: str) -> str:
    """The id of a user's My Drive root: ``0A`` plus 17 base64url characters, as a real root's is
    (measured 2026-10-26), seeded apart from every folder's so a folder named after an address
    cannot land on it."""
    digest = hashlib.sha256(("root:" + email.lower()).encode("utf-8")).digest()
    return "0A" + base64.urlsafe_b64encode(digest)[:17].decode("ascii")


def google_user_id(email: str) -> str:
    """A Google account's numeric id, 21 digits from ``1``: the shape of the `ouid` real puts on
    every `spreadsheetUrl` (measured 2026-10-26)."""
    return str(10**20 + hnum("google-user:" + email.lower(), length=32) % (9 * 10**19))


def gdrive_file_id(seed: str) -> str:
    """A Drive file's served id: 33 characters, base64url alphabet
    (``[A-Za-z0-9_-]``), starting with ``1`` — the shape of a modern real Drive file id.
    Stored as ``gdrive_files.id`` (see ``store.gdrive_by_id``), not hashed at serve time.

    Derived from the RAW DIGEST BYTES, unlike ``drive_folder_id``'s hex slice: hex spans only 16
    of the 64 available symbols, so it reads noticeably unlike a real id. 24 digest bytes
    base64url-encode to exactly 32 characters with no padding (24 * 8 / 6 = 32 evenly), so
    ``"1"`` plus that is 33 characters — matching a real file id's length exactly.

    A separate id space from ``drive_folder_id``: every folder id starts ``0A``, every file id
    starts ``1``, so the two can never collide even though a folder id is also a valid
    ``files.get`` argument on real Drive (see ``routers.google._drive_folder_name_by_id``)."""
    digest = hashlib.sha256(("gdrive-file:" + seed).encode("utf-8")).digest()
    return "1" + base64.urlsafe_b64encode(digest[:24]).decode("ascii")


def sheet_id(file_id: str, title: str, salt: str = "") -> int:
    """A sheet's served ``sheetId``, in ``1 .. 2**31 - 1``.

    Measured on a real workbook: the sheet created with the spreadsheet is 0, and every sheet added
    afterwards carries a large pseudo-random integer (562149769, 1609058389, 1630047375) rather
    than its index. So the importer pins index 0 to 0 and every later sheet draws here, and nothing
    downstream may assume ``sheetId == index``.

    ZERO IS NEVER DRAWN: it belongs to index 0, and a later sheet landing on it would give one
    workbook two sheets under the id a client addresses them by. ``salt`` is what a collision
    within one workbook re-draws with.

    Seeded on the file id AND the title, separated by a NUL: without a separator, a workbook with
    sheets ``ab``/``c`` and one with ``a``/``bc`` would draw the same pair of ids."""
    return 1 + hnum(f"{file_id}\x00{title}", salt="sheet-id:" + salt) % (2**31 - 1)


# The size of the per-repo space a github issue/PR number is drawn from (1..GITHUB_NUMBER_RANGE).
# Exported (not a private literal inside github_number) so importer.byo's probe walk and
# exhaustion check -- both bounded to "every number this function can produce" -- read this SAME
# constant rather than an uncoupled copy: bumping it here immediately widens both without a
# second edit to find and keep in sync.
GITHUB_NUMBER_RANGE = 90_000


def github_number(seed: str) -> int:
    return hnum(seed, 0, 8) % GITHUB_NUMBER_RANGE + 1


GITHUB_COMMENT_ID_MIN = 1_000_000_000
GITHUB_COMMENT_ID_RANGE = 9_000_000_000


def github_comment_id(comment_id: str) -> int:
    """The SEED for a comment's own id — 10 digits, as real GitHub's are.

    Only a seed: the id served is assigned at import and probed for uniqueness from here (see
    ``backlot.importer.byo``). A hash alone cannot be relied on, because a comment's `url` resolves
    through its id and any fixed range collides by the birthday bound long before a corpus runs out
    of comments. Wide anyway, so the probe almost never has to run.
    """
    return GITHUB_COMMENT_ID_MIN + hnum(comment_id, 0, 12) % GITHUB_COMMENT_ID_RANGE


JIRA_NUMERIC_ID_MIN = 10_000
JIRA_NUMERIC_ID_RANGE = 900_000


def jira_numeric_id(seed: str) -> int:
    """A numeric hash seed; the Jira importer probes it before publishing an issue id."""
    return JIRA_NUMERIC_ID_MIN + hnum(seed, 8, 8) % JIRA_NUMERIC_ID_RANGE


# The size of the per-project space `jira_key_number` draws from (1..JIRA_KEY_NUMBER_RANGE). A
# project with more issues than this has run out of that space, which is a corpus-scale problem
# and not something a silent duplicate should paper over — see importer.byo's
# `_assign_jira_number`. Exported (not a private literal inside `jira_key_number`) for the same
# reason `GITHUB_NUMBER_RANGE` is: the importer's probe walk and exhaustion check both read this
# SAME constant rather than an uncoupled copy.
JIRA_KEY_NUMBER_RANGE = 9_000


def jira_key_number(seed: str) -> int:
    """The numeric suffix of `jira_key(seed, project_key)`, split out so the two cannot drift.

    A key's PREFIX is a fact about the container (its project), not this row, and a corpus's own key
    always wins (see importer.byo). The SUFFIX is a fact about the row alone, so it is what a served
    id is assigned and probed on within one project (see store.ID_SEED): the prefix
    is under-constrained (two containers may share one — a corpus-provided prefix is checked 1:1
    against its project in importer.byo, but `jira_project_key`'s OWN digest can still collide
    with an unrelated project's provided one at ~1/16.7M odds; see its own docstring), so a probe
    scoped by project must never include it.
    """
    return hnum(seed, 16, 6) % JIRA_KEY_NUMBER_RANGE + 1


def jira_key(seed: str, project_key: str) -> str:
    return f"{project_key}-{jira_key_number(seed)}"


HUBSPOT_ID_MIN = 1_000_000_000
HUBSPOT_ID_RANGE = 9_000_000_000


def hubspot_record_id(seed: str) -> str:
    """The SEED for a record's own id -- a numeric string (e.g. "5790939450"), as real HubSpot's
    are -- see ``backlot.importer.byo._Loader._assign_hubspot_id`` for the assignment that actually
    resolves it to a served, unique value.

    Only a seed, unlike confluence_id's neighbours gmail/notion: this space is 9,000,000,000
    values, wide enough to look safe, but measured at a corpus this project actually generates
    (500k documents) it still collides ~16 times by the birthday bound -- so it gets confluence's
    probe, not gmail's/notion's bare-seed shape."""
    return str(HUBSPOT_ID_MIN + hnum(seed, 0, 10) % HUBSPOT_ID_RANGE)


# HubSpot's own standard association type ids, by ordered type pair
# (api.hubapi.com, 2026-09-30; see backlot.routers.hubspot.list_associations). A pair outside these
# has no measured standard id and falls back to a direction-sensitive hash.
HUBSPOT_ASSOC_TYPE_IDS = {
    ("contacts", "companies"): 1,
    ("companies", "contacts"): 2,
    ("deals", "companies"): 5,
    ("companies", "deals"): 6,
    ("tickets", "companies"): 26,
    ("companies", "tickets"): 25,
    ("contacts", "deals"): 4,
    ("deals", "contacts"): 3,
    ("contacts", "tickets"): 15,
    ("tickets", "contacts"): 16,
    ("contacts", "notes"): 201,
    ("notes", "contacts"): 202,
    ("companies", "notes"): 189,
    ("notes", "companies"): 190,
    ("deals", "notes"): 213,
    ("notes", "deals"): 214,
    ("contacts", "tasks"): 203,
    ("tasks", "contacts"): 204,
}


def hubspot_assoc_type_id(from_type: str, to_type: str) -> int:
    """Association type id for one direction of a type pair. Real HubSpot uses well-known ids per
    direction (contact->company is 1, company->contact is 2); these measured standard ids are served
    directly, and only an unmeasured pair falls back to a direction-sensitive hash."""
    known = HUBSPOT_ASSOC_TYPE_IDS.get((from_type, to_type))
    if known is not None:
        return known
    return hnum(f"{from_type}>{to_type}", 0, 6) % 900 + 1


CONFLUENCE_ID_MIN = 100_000
CONFLUENCE_ID_RANGE = 9_000_000


def confluence_id(seed: str) -> int:
    """The SEED for a page's own id — see ``backlot.importer.byo._Loader._assign_confluence_id``
    for the assignment that actually resolves it to a served, unique value."""
    return CONFLUENCE_ID_MIN + hnum(seed, 24, 8) % CONFLUENCE_ID_RANGE


def atlassian_account_id(email: str) -> str:
    return "5b" + _digest("acct:" + email)[:22]


def atlassian_cloud_id(org: str) -> str:
    """The tenant id every Confluence ``ari`` carries, as the UUID real spells it.

    Real's is the site's own cloud id, which `/_edge/tenant_info` answers and a corpus has no
    equivalent of, so it is seeded from the org name like every other synthetic id here. Stable
    across a run and across runs on the same org, because an ``ari`` is an address clients store.

    Through :func:`_uuid_from` because real's is a v4 UUID, which a raw digest slice is not.
    """
    return _uuid_from("cloudid:" + org)


def confluence_media_client_id(org: str) -> str:
    """The `clientId` of a body representation's `mediaToken` member, and its token's `iss`.

    Real's was one v4 UUID on two pages read by one account (Confluence Cloud, 2026-11-17), and
    nothing in a corpus derives it, so it is seeded from the org name, as
    :func:`atlassian_cloud_id` is.
    """
    return _uuid_from("confluence-media-client:" + org)


def github_login(email: str) -> str:
    return email.split("@", 1)[0].replace(".", "-")


def github_user_id(email: str) -> int:
    return 1000 + int(_digest("ghid:" + email)[:6], 16) % 9_000_000


def node_id(kind: str, num) -> str:
    """A GitHub-style base64 GraphQL global node id, e.g. ``MDU6SXNzdWUx``.
    Deterministic and opaque — enough for a v4-id-keyed connector to have *a* stable id."""
    return base64.b64encode(f"012:{kind}{num}".encode()).decode().rstrip("=")


def github_avatar(user_id: int) -> str:
    return f"https://avatars.githubusercontent.com/u/{user_id}?v=4"


def avatar_urls(account_id: str) -> dict:
    """Atlassian-style avatarUrls map (four square sizes)."""
    base = f"https://avatar.example.com/{account_id}"
    return {f"{s}x{s}": f"{base}?size={s}" for s in (48, 24, 16, 32)}


def _key(container: str, fallback: str) -> str:
    """A realistic project/space key: word initials, but always >= 2 chars.

    Multi-word containers use initials (``customer-support`` -> ``CS``); single-word ones
    take the first letters (``payments`` -> ``PAY``), since real Jira/Confluence keys — and
    strict clients like mcp-atlassian — reject single-character keys.
    """
    words = [w for w in re.split(r"[^a-z0-9]+", container.lower()) if w]
    initials = "".join(w[0] for w in words).upper()
    if len(initials) >= 2:
        return initials
    if words:
        return words[0][:3].upper()
    return fallback


# Real Jira Cloud's cap on a project key. `CreateProjectDetails.key` states the whole rule: "Project
# keys must be unique and start with an uppercase letter followed by one or more uppercase
# alphanumeric characters. The maximum length is 10 characters." -- which is the pattern
# `jira.schema.json` enforces on a corpus-provided key, so a key this module DERIVES has to satisfy
# it too or Backlot serves one it would refuse as input.
JIRA_PROJECT_KEY_MAX = 10


def jira_project_key(container: str) -> str:
    """A project key meant to be unique per container: the readable word-initials prefix (see
    :func:`_key`) plus a short hash of the full name, so two SYNTHESIZED keys practically never
    collide with each other (the router's reverse key->project lookup + the derived issue keys
    stay unambiguous). Deterministic, and a shape real Jira can issue: uppercase letter start,
    uppercase alphanumeric, at most :data:`JIRA_PROJECT_KEY_MAX` characters.

    The readable half is what gives, because the digest is what keeps keys distinct: it is trimmed
    to whatever the cap leaves after the 6-hex suffix, and leading digits are dropped so the key
    starts with a letter (`3d-printing` reduced to `3P`, which no Jira accepts). A container whose
    initials are ALL digits keeps the `PROJ` fallback rather than starting with the digest.

    Only an already-invalid key moves. A key that satisfies the real rule is at most 10 characters
    and letter-led, so its readable half is at most 4 and starts with a letter -- both the trim and
    the strip are then no-ops and the key is byte-identical.

    NOT guaranteed unique against a corpus-PROVIDED prefix, though: a project with no provided
    keys of its own is never checked against `importer.byo`'s 1:1 prefix<->project enforcement
    (that only runs for prefixes a corpus actually writes), so this digest could in principle
    equal another project's provided prefix — or, symmetrically, another KEYLESS project's own
    digest, at the identical ~1/16.7M order (6 hex digits). See the residual documented on
    `store.py`'s `idx_jira_served` schema comment and `importer.byo`'s `resolve_jira_numbers`."""
    digest = _digest(container)[:6].upper()
    readable = _key(container, "PROJ").lstrip("0123456789")[: JIRA_PROJECT_KEY_MAX - len(digest)]
    return (readable or "PROJ") + digest


def confluence_space_key(container: str) -> str:
    """A space key that is unique per container: the readable word-initials prefix (see
    :func:`_key`) plus a short hash of the full name. Initials alone collide — e.g.
    ``eng-serving-runtime`` and ``eng-sre/runbooks`` both reduce to ``ESR`` — which made distinct
    spaces share a key and the router's reverse lookup ambiguous. The 6-hex suffix disambiguates
    (deterministically, so keys stay stable across imports)."""
    return _key(container, "SPACE") + _digest(container)[:6].upper()


# --- Notion --------------------------------------------------------------------
# Notion ids are dashed UUIDs; every page/block/database/data-source/user id is a
# deterministic UUID derived from a namespaced seed. Content is materialized into the
# Notion block tree by notion_blocks() and losslessly recovered by notion_blocks_to_text().


def _uuid_from(seed: str) -> str:
    """A stable UUID for a seed, in RFC-4122 VERSION 4 form.

    The version nibble and the variant bits are forced rather than taken from the digest, because
    real Notion and Linear ids are v4 and a strict validator says so: `zod`'s `.uuid()` and
    `class-validator`'s `IsUUID(4)` reject anything else, and a raw digest slice satisfies them
    about 1 time in 70. Everything else is digest, so an id stays a pure function of its seed."""
    h = _digest(seed)
    variant = f"{(int(h[16:18], 16) & 0x3F) | 0x80:02x}"
    return f"{h[0:8]}-{h[8:12]}-4{h[13:16]}-{variant}{h[18:20]}-{h[20:32]}"


def notion_id(seed: str) -> str:
    """Stable dashed-UUID page/database id keyed on the seed, stored as `notion_pages.id`
    (see store.notion_by_id)."""
    return _uuid_from("notion:" + seed)


def notion_block_id(seed: str, seq: int) -> str:
    return _uuid_from(f"notion-block:{seed}:{seq}")


def notion_user_id(email: str) -> str:
    return _uuid_from("notion-user:" + email)


def notion_data_source_id(db_doc_id: str) -> str:
    """The (single) data source id for a database — the 2025-09-03 model's query target."""
    return _uuid_from("notion-ds:" + db_doc_id)


def notion_rich_text(text: str) -> list[dict]:
    """A single-run Notion rich_text array carrying ``text`` verbatim as its plain_text."""
    return [
        {
            "type": "text",
            "text": {"content": text, "link": None},
            "annotations": {
                "bold": False,
                "italic": False,
                "strikethrough": False,
                "underline": False,
                "code": False,
                "color": "default",
            },
            "plain_text": text,
            "href": None,
        }
    ]


# Line prefix each block type carries, so notion_blocks_to_text inverts notion_blocks exactly.
_NOTION_PREFIX = {
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
    "bulleted_list_item": "- ",
    "numbered_list_item": "1. ",
    "paragraph": "",
}


def notion_blocks(seed: str, content: str) -> list[dict]:
    """Parse ``content`` into Notion block objects, one per line.

    Recognizes ``#``/``##``/``###`` headings, ``-``/``*`` bullets, ``N.`` numbered items;
    everything else (incl. blank lines) is a paragraph. Round-trips verbatim for the heading/
    bullet/paragraph forms via :func:`notion_blocks_to_text` (numbered items normalize to ``1. ``,
    as Notion itself does not store the ordinal)."""
    blocks: list[dict] = []
    for i, line in enumerate(content.split("\n")):
        btype, payload = "paragraph", line
        if line.startswith("### "):
            btype, payload = "heading_3", line[4:]
        elif line.startswith("## "):
            btype, payload = "heading_2", line[3:]
        elif line.startswith("# "):
            btype, payload = "heading_1", line[2:]
        elif line[:2] in ("- ", "* "):
            btype, payload = "bulleted_list_item", line[2:]
        elif re.match(r"^\d+\. ", line):
            btype, payload = "numbered_list_item", re.sub(r"^\d+\. ", "", line)
        blocks.append(
            {
                "object": "block",
                "id": notion_block_id(seed, i),
                "type": btype,
                "has_children": False,
                "archived": False,
                "in_trash": False,
                btype: {"rich_text": notion_rich_text(payload), "color": "default"},
            }
        )
    return blocks


def notion_blocks_to_text(blocks: list[dict]) -> str:
    """Recover the flat text from a block list (inverse of :func:`notion_blocks`)."""
    out = []
    for b in blocks:
        t = b["type"]
        text = "".join(rt["plain_text"] for rt in b[t].get("rich_text", []))
        out.append(_NOTION_PREFIX.get(t, "") + text)
    return "\n".join(out)


# --- Linear ----------------------------------------------------------------------
# Linear ids are dashed UUIDs (issues, teams, users, workflow states, labels, projects,
# cycles), so every one is a deterministic UUID derived from a namespaced seed — the same
# construction Notion uses above. Human-facing values (the team key, the issue identifier,
# the suggested branch name) follow Linear's own derivation rules instead.


def linear_id(seed: str) -> str:
    """Stable dashed-UUID issue id (reversible via the app index)."""
    return _uuid_from("linear:" + seed)


def linear_team_id(container: str) -> str:
    return _uuid_from("linear-team:" + container)


def linear_user_id(email: str) -> str:
    return _uuid_from("linear-user:" + email)


def linear_team_membership_id(team: str, user_id: str) -> str:
    return _uuid_from(f"linear-team-membership:{team}:{user_id}")


def linear_state_id(name: str, team: str = "") -> str:
    """Workflow states are per-TEAM in Linear — ENG's "Done" and DES's "Done" are different
    objects with different ids — so the team is part of the seed."""
    return _uuid_from(f"linear-state:{team}:{name or ''}")


def linear_label_id(name: str) -> str:
    return _uuid_from("linear-label:" + (name or ""))


def linear_project_id(name: str) -> str:
    return _uuid_from("linear-project:" + (name or ""))


def linear_project_status_id(status_type: str) -> str:
    """Project statuses are workspace-wide in Linear, one per type, so the type is the whole seed."""
    return _uuid_from("linear-project-status:" + status_type)


def linear_cycle_id(name: str, team: str = "") -> str:
    """Cycles belong to a team, like workflow states."""
    return _uuid_from(f"linear-cycle:{team}:{name or ''}")


def atlassian_comment_id(comment_row_id: str) -> str:
    """The numeric id Jira and Confluence report a comment under.

    Wrapped at serve time, exactly as ``notion_id`` and ``linear_comment_id`` wrap their stored
    child ids: the stored id composes the PARENT's key with the comment's position (`PAY-7::c1`),
    which is Backlot's own bookkeeping and not a shape either API emits — real ids there are
    numeric strings, so a client that parses or pattern-matches one rejected it."""
    return str(hnum("atlassian-comment:" + str(comment_row_id), 0, 8) % 9_000_000_000 + 10_000)


def linear_comment_id(comment_row_id: str) -> str:
    return _uuid_from("linear-comment:" + comment_row_id)


def linear_attachment_id(attachment_row_id: str) -> str:
    return _uuid_from("linear-attachment:" + attachment_row_id)


def linear_relation_id(relation_row_id: str) -> str:
    return _uuid_from("linear-relation:" + relation_row_id)


def linear_release_id(name: str) -> str:
    return _uuid_from("linear-release:" + (name or ""))


def linear_release_pipeline_id(name: str) -> str:
    """The pipeline a release belongs to. Linear declares ``Release.pipeline`` non-null, and the
    corpus names a release and nothing above it, so the pipeline is keyed off the release name --
    one per release, stable, and never presented as more than an id."""
    return _uuid_from("linear-release-pipeline:" + (name or ""))


def linear_release_stage_id(name: str) -> str:
    """The stage a release is in; same reasoning as :func:`linear_release_pipeline_id`."""
    return _uuid_from("linear-release-stage:" + (name or ""))


def linear_team_key(container: str) -> str:
    """A team's short key — the prefix its issue identifiers carry (``ENG-123``).

    NO hash suffix, unlike :func:`jira_project_key` / :func:`confluence_space_key`: the readable
    form reproduces the corpus's own prefixes exactly (``engineering`` -> ``ENG``,
    ``product-management`` -> ``PM``), so a served identifier matches the key written in the issue
    text and in every source that cites it. Two containers CAN collide on one key — a lookup
    breaks that tie by team name order (see :func:`backlot.store.linear_team_by_served_key`), and
    the team UUID always addresses one exactly.

    The DERIVATION, not the last word: a team whose own issues spell a different prefix out is
    served under that prefix instead, and the importer stores it as the team's ``served_key`` (see
    ``byo._Loader._claim_linear_prefix``). Read a served key from ``linear_teams``, not from here,
    anywhere a corpus-provided one can reach."""
    return _key(container, "TEAM")


# How many issue numbers a Linear team's synthesized identifiers draw from. Named rather than
# inlined, because the importer's probe walks exactly this many steps before giving up (see
# byo._Loader._assign_linear_identifier) — raising the range here must raise the walk with it.
LINEAR_ISSUE_NUMBER_RANGE = 9000


def linear_identifier(seed: str, team_key: str) -> str:
    """A synthesized ``TEAM-123`` identifier, for a corpus that carries no issue key of its own."""
    return f"{team_key}-{hnum(seed, 16, 6) % LINEAR_ISSUE_NUMBER_RANGE + 1}"


def linear_issue_number(identifier: str) -> int:
    """``Issue.number`` — the numeric half of the identifier, which is exactly how Linear
    defines it ("the issue's unique number, scoped to the issue's team")."""
    m = re.search(r"(\d+)\s*$", identifier or "")
    return int(m.group(1)) if m else 0


# Linear's priority scale, and the label it shows for each level.
LINEAR_PRIORITY_LABELS = {0: "No priority", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}


def linear_priority_label(priority) -> str:
    return LINEAR_PRIORITY_LABELS.get(priority if isinstance(priority, int) else 0, "No priority")


# The spellings a corpus may use for a priority, mapped onto the scale above. `P0`-`P3` is included
# because it is what issue trackers outside Linear write, and the BYO schema accepts it.
_LINEAR_PRIORITY_VALUES = {
    "p0": 1,
    "p1": 2,
    "p2": 3,
    "p3": 4,
    "urgent": 1,
    "high": 2,
    "medium": 3,
    "low": 4,
    "none": 0,
    "no priority": 0,
}


def linear_priority(value) -> int | None:
    """Normalize a corpus's priority onto Linear's 0-4 scale.

    Unrecognized text becomes 0 ("No priority"), which is what Linear itself stores for an unset
    priority; a missing value stays None. Lives here, beside the labels it is the inverse of, so
    both importers normalize identically without either depending on the other.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if 0 <= int(value) <= 4 else 0
    s = str(value).strip().lower()
    if s.isdigit() and 0 <= int(s) <= 4:
        return int(s)
    return _LINEAR_PRIORITY_VALUES.get(s, 0)


# Which of Linear's state *categories* a state name belongs to. Linear groups every workflow
# state into one of these six, and clients branch on the category rather than the name.
_LINEAR_STATE_TYPES = (
    ("triage", ("triage",)),
    ("canceled", ("cancel", "won't do", "wont do", "duplicate", "declined")),
    ("completed", ("done", "complete", "shipped", "closed", "resolved", "merged")),
    ("started", ("progress", "started", "review", "doing", "testing", "qa", "blocked")),
    ("backlog", ("backlog", "icebox", "someday")),
)


# The workflow states every new Linear team is created with, as (name, type, color, position):
# api.linear.app answered these six for a workspace's first team and for a team created on
# 2026-10-22, before either had an issue in most of them.
LINEAR_DEFAULT_STATES = (
    ("Backlog", "backlog", "#bec2c8", 0.0),
    ("Todo", "unstarted", "#e2e2e2", 1.0),
    ("In Progress", "started", "#f2c94c", 2.0),
    ("Done", "completed", "#5e6ad2", 3.0),
    ("Canceled", "canceled", "#95a2b3", 4.0),
    ("Duplicate", "duplicate", "#95a2b3", 5.0),
)
_LINEAR_DEFAULT_STATE_TYPES = {name: t for name, t, _, _ in LINEAR_DEFAULT_STATES}


def linear_state_type(name: str) -> str:
    """Map a workflow-state name onto Linear's category. A default state's name is its measured
    type; any other name is read for a keyword, and unknown names fall to ``unstarted``, which is
    Linear's own bucket for "created but not begun" (Todo / Planned)."""
    if name in _LINEAR_DEFAULT_STATE_TYPES:
        return _LINEAR_DEFAULT_STATE_TYPES[name]
    n = (name or "").strip().lower()
    for state_type, needles in _LINEAR_STATE_TYPES:
        if any(needle in n for needle in needles):
            return state_type
    return "unstarted"


_LINEAR_STATE_COLORS = {
    "triage": "#f2994a",
    "backlog": "#bec2c8",
    "unstarted": "#e2e2e2",
    "started": "#f2c94c",
    "completed": "#5e6ad2",
    "canceled": "#95a2b3",
    "duplicate": "#95a2b3",
}


def linear_state_color(name: str) -> str:
    return _LINEAR_STATE_COLORS[linear_state_type(name)]


def linear_state_positions(names) -> dict[str, float]:
    """A team's state name -> ``position``, over the defaults and every other name given.

    A default keeps its measured position. Any other name sits after the default of its type, the
    names of one type spread evenly before the next whole position in name order; a triage state
    has no default to follow, so it sits before ``Backlog``."""
    out = {name: position for name, _, _, position in LINEAR_DEFAULT_STATES}
    anchors = {t: position for _, t, _, position in LINEAR_DEFAULT_STATES} | {"triage": -1.0}
    by_type: dict[str, list[str]] = {}
    for name in sorted(set(names) - set(out)):
        by_type.setdefault(linear_state_type(name), []).append(name)
    for state_type, group in by_type.items():
        for i, name in enumerate(group, start=1):
            out[name] = anchors[state_type] + i / (len(group) + 1)
    return out


def linear_branch_name(identifier: str, title: str, user_email: str | None = None) -> str:
    """Linear's suggested git branch: ``<user>/<identifier>-<slugified title>``, lowercased and
    truncated the way the product does. The user segment is the local part of `user_email` without
    its dots and underscores; with no address the segment is omitted."""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (title or "").lower())).strip("-")[:40]
    slug = slug.rstrip("-")
    stem = "-".join(p for p in ((identifier or "").lower(), slug) if p)
    user = (user_email or "").split("@", 1)[0].replace(".", "").replace("_", "")
    return f"{user}/{stem}" if user else stem


def linear_url(identifier: str, title: str, org: str = "org") -> str:
    """The issue's web URL. Real Linear is ``https://linear.app/<workspace>/issue/<ID>/<slug>``."""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (title or "").lower())).strip("-")[:60]
    return f"https://linear.app/{org}/issue/{identifier}/{slug}".rstrip("/")


# --- Fireflies ------------------------------------------------------------------
# A corpus may carry a transcript as ONE flat text blob with speaker-labeled, timestamped lines
# rather than as structured per-sentence records, in which case the importer parses it (each
# importer keeps its own parser, with the rest of its conversation parsing) and the text below is the
# EXACT inverse: `content` is DEFINED as fireflies_transcript_text(sentences), so full-text search
# and any RAG consumer read the meeting as one document while the sentence rows stay the single
# source of truth. Verified round-trip-exact over all 10,173 transcripts of a real corpus.


# A speaker label: 1-4 name-ish words, optionally bracketed ("[Maya]"), with a trailing "(Role)" or
# ", Role" stripped off ("Ari (Redwood AE)"). A line whose prefix is not this shape is continuation
# text, which is what keeps a sentence containing a colon from minting a speaker.
_SPEAKER = r"[A-Za-z@][\w.'’\-]*(?: +[A-Za-z0-9][\w.'’\-]*){0,3}"
_CLOCK = r"\d{1,2}:\d{2}(?::\d{2})?"
# An optional leading timestamp in the forms transcripts conventionally use — "[00:12] ", "(00:12) ",
# "00:12 - " — then the speaker, then the colon.
_TRANSCRIPT_LINE = re.compile(
    rf"^\s*(?:(?:\[(?P<b>{_CLOCK})\]|\((?P<p>{_CLOCK})\)|(?P<r>{_CLOCK}))\s*(?:[-–—]\s*)?)?"
    rf"(?:\[(?P<name>{_SPEAKER})\]|(?P<name2>{_SPEAKER}))(?: *[(,][^)]*\)?)?:[ \t]*(?P<text>.*)$"
)


def _clock_secs(clock: str) -> float:
    p = [int(x) for x in clock.split(":")]
    return float(p[0] * 60 + p[1] if len(p) == 2 else p[0] * 3600 + p[1] * 60 + p[2])


def parse_transcript_text(text: str) -> list[dict]:
    """A ``Speaker: text`` transcript body -> ``[{speaker_name, text, start_time}]``.

    The inverse of :func:`fireflies_transcript_text`, and defined as such: `content` is DEFINED as
    the concatenation of the sentences, so whichever of the two a corpus supplies, the pair has to
    agree. A line that names no speaker continues the sentence above it (and a body that opens with
    one becomes an unattributed sentence rather than being dropped, or re-deriving the text would
    lose it). A leading clock, if present, becomes ``start_time``.

    Only the conventions the record format documents are recognized. An importer whose source
    dataset writes transcripts some other way parses them itself — see
    ``backlot.importer.erb.parse_fireflies_transcript``, which adds that dataset's own line formats
    and its auto-notes preamble, neither of which belongs in a shared inverse.
    """
    if not (text or "").strip():
        return []
    out: list[dict] = []
    for line in text.split("\n"):
        m = _TRANSCRIPT_LINE.match(line)
        # A `scheme://` is not a speaker: the label pattern happily matches "see https" in
        # "see https://example.com", which would split a sentence at a URL and mint a speaker
        # nobody said. The text after a real speaker's colon never opens with a slash pair.
        if m and m.group("text").startswith("//"):
            m = None
        if m:
            clock = m.group("b") or m.group("p") or m.group("r")
            out.append(
                {
                    "speaker_name": (m.group("name") or m.group("name2")).strip(),
                    "text": m.group("text"),
                    "start_time": _clock_secs(clock) if clock else None,
                }
            )
        elif out:
            out[-1]["text"] += "\n" + line
        else:
            out.append({"speaker_name": None, "text": line, "start_time": None})
    for s in out:
        s["text"] = s["text"].rstrip()
    return out


def fireflies_transcript_text(sentences) -> str:
    """The stored ``content`` for a transcript: its sentences, one per line, ``Speaker: text``.

    Inverse of an importer's transcript parser — re-parsing this text yields
    the same sentences, so the pair is a fixed point (the ``notion_blocks`` /
    ``notion_blocks_to_text`` relationship, same problem, same solution).

    A sentence with an unknown speaker renders bare — the real API leaves ``speaker_name`` null when
    diarization produced no label, and an empty ``": "`` prefix must not become part of the text.
    """
    out = []
    for s in sentences:
        speaker = (s.get("speaker_name") if isinstance(s, dict) else s[0]) or ""
        text = (s.get("text") if isinstance(s, dict) else s[1]) or ""
        out.append(f"{speaker}: {text}" if speaker else text)
    return "\n".join(out)


# ~150 words/minute is ordinary conversational speech; used only to give a sentence an end_time
# when the transcript's own timestamps don't bound it (the last line of a meeting, or the 0.09%
# of real sentences measured to carry no timestamp at all).
_WORDS_PER_SEC = 2.5


# A transcript that opens later than this clearly isn't counting elapsed time from zero — it is
# stamped with the wall clock ("[10:03:12] Ben Carter: …" for a meeting that started at 10:02).
_WALL_CLOCK_FLOOR = 600.0
# With no declared duration to check against, a reading this far past the previous one is a
# garbled hour field, not a real gap (the corpus's transcription noise is deliberate).
_MAX_PLAUSIBLE_GAP = 1800.0


def _fireflies_normalize_readings(sentences, duration_secs: float | None) -> None:
    """Make one transcript's raw timestamp readings a coherent elapsed-time sequence, in place.

    Two things in the corpus break a naive reading, both of which ``agents.md`` sets up: some
    transcripts stamp the WALL CLOCK rather than elapsed offsets, and some carry a garbled hour
    field on a late line ("57:00:12" in a 62-minute meeting). So the readings are rebased onto the
    transcript's own start when they plainly don't begin near zero, and any reading that then lands
    implausibly far ahead is discarded — dropped to ``None``, which makes it inherit the running
    clock rather than tear a 50-hour hole in the meeting.
    """
    readings = [s["start_time"] for s in sentences if s.get("start_time") is not None]
    if not readings:
        return
    base = min(readings)
    if base >= _WALL_CLOCK_FLOOR:  # wall-clock transcript -> rebase onto its own first reading
        for s in sentences:
            if s.get("start_time") is not None:
                s["start_time"] = float(s["start_time"]) - base
    ceiling = float(duration_secs) * 2 if duration_secs else None
    prev = 0.0
    for s in sentences:
        t = s.get("start_time")
        if t is None:
            continue
        t = float(t)
        limit = ceiling if ceiling is not None else prev + _MAX_PLAUSIBLE_GAP
        if t < 0 or t > limit:
            s["start_time"] = None
        else:
            prev = max(prev, t)


def fireflies_fill_times(sentences, duration_secs: float | None = None) -> None:
    """Fill each sentence's ``start_time``/``end_time`` in place (seconds).

    The transcript timestamps only the START of a line, and only PERIODICALLY (every 15-60s), so
    consecutive sentences routinely share one clock reading and the last has no end at all. The real
    API serves a contiguous non-overlapping timeline, so each run sharing a reading is spread evenly
    up to the next distinct one — every real timestamp stays the anchor of its run, and no two
    sentences claim the same instant. The final window is a speaking-rate estimate clamped to the
    meeting's duration; a sentence with no reading inherits the running clock.
    """
    if not sentences:
        return
    _fireflies_normalize_readings(sentences, duration_secs)
    clock = 0.0
    for s in sentences:
        if s.get("start_time") is None:
            s["start_time"] = clock
        else:
            s["start_time"] = float(s["start_time"])
        clock = max(clock, s["start_time"])
    n = len(sentences)
    i = 0
    while i < n:
        start = sentences[i]["start_time"]
        j = i + 1
        while j < n and sentences[j]["start_time"] <= start:
            j += 1  # the run of sentences anchored at this same reading
        if j < n:
            window_end = sentences[j]["start_time"]
        else:
            spoken = sum(len((s.get("text") or "").split()) for s in sentences[i:j])
            window_end = start + max(1.0, spoken / _WORDS_PER_SEC)
            if duration_secs and float(duration_secs) > start:
                window_end = min(window_end, float(duration_secs))
        step = (window_end - start) / (j - i)
        for k, s in enumerate(sentences[i:j]):
            s["start_time"] = start + step * k
            s["end_time"] = start + step * (k + 1)
        i = j


def fireflies_id(seed: str) -> str:
    """A transcript's API-facing id: the ULID Fireflies serves, 26 Crockford base32 characters.

    Synthesized rather than reused from a corpus's own meeting id, which is not required to be
    unique — ``transcript(id:)`` looks a meeting up by this one (see the store schema). Its time is
    zero; see ``_ulid`` for why.
    """
    return _ulid("fireflies:" + seed)


def fireflies_user_id(email: str) -> str:
    """A workspace user's id: a ULID, like a transcript's, keyed on the address so it is stable and
    reversible through the app's startup index."""
    return _ulid("fireflies-user:" + (email or ""))


# No `fireflies_speaker_id` here on purpose: Fireflies numbers speakers WITHIN one meeting, so an
# ordinal assigned by first appearance (which both importers do) is the whole definition. A hash of
# the name would be stable but would not be an ordinal, and nothing needs one.


def fireflies_transcript_url(transcript_id: str) -> str:
    """The meeting's page in the Fireflies web app — what the API returns as `transcript_url`."""
    return f"https://app.fireflies.ai/view/{transcript_id}"


def fireflies_media_url(transcript_id: str, kind: str) -> str:
    """The `audio_url` / `video_url` the API serves. Backlot serves the URLs, not the media."""
    ext = "mp4" if kind == "video" else "mp3"
    return f"https://cdn.fireflies.ai/{kind}/{transcript_id}.{ext}"


def fireflies_meeting_link(seed: str) -> str:
    """The conferencing link the meeting was recorded from. Google Meet's code shape (xxx-xxxx-xxx)
    since `calendar_type` is google_calendar for a meeting the corpus does not say otherwise about."""
    d = _digest("fireflies-meet:" + seed)
    letters = "abcdefghijklmnopqrstuvwxyz"
    code = "".join(letters[int(d[i : i + 2], 16) % 26] for i in range(0, 20, 2))
    return f"https://meet.google.com/{code[:3]}-{code[3:7]}-{code[7:10]}"


def fireflies_speaker_stats(sentences) -> list[dict]:
    """Per-speaker talk time and word counts, computed from the sentences themselves — the only
    part of `analytics` a transcript actually supports (sentiment is not derivable, see
    :func:`fireflies_analytics`, which consumes this). Shared by both importers."""
    agg: dict[str, dict] = {}
    for s in sentences:
        name = s.get("speaker_name") or None
        a = agg.setdefault(
            name or "",
            {
                "name": name,
                "duration_secs": 0.0,
                "word_count": 0,
                "monologues_count": 0,
                "longest_monologue": 0.0,
            },
        )
        span = max(0.0, float(s.get("end_time") or 0) - float(s.get("start_time") or 0))
        a["duration_secs"] += span
        a["word_count"] += len((s.get("text") or "").split())
        a["monologues_count"] += 1
        a["longest_monologue"] = max(a["longest_monologue"], span)
    for a in agg.values():
        a["duration_secs"] = round(a["duration_secs"], 2)
        a["longest_monologue"] = round(a["longest_monologue"], 2)
    return list(agg.values())


# Fireflies' own sentiment buckets and the analytics envelope shape. Out of scope to COMPUTE
# (the issue is explicit: analytics is served from stored or synthesized values, never derived
# from the text), so a transcript with no stored analytics gets a deterministic, self-consistent
# one: the three sentiment shares sum to 100 and the per-speaker durations sum to the meeting.
def fireflies_analytics(
    seed: str, speakers: list[dict] | None = None, duration_secs: float | None = None
) -> dict:
    """The `analytics` object: sentiments, per-speaker talk time, and categories.

    ``duration_pct`` is each speaker's share of the TALK TIME, not of the meeting's declared
    length. In real Fireflies the two are near-identical (a transcript covers its whole meeting)
    and the shares sum to ~100. A corpus transcript often does not span its declared duration —
    real transcripts' timestamps stop early on most meetings — so dividing by the declared length
    would emit a set of shares summing to 4%, which reads as a bug in every consumer that charts
    it. Sharing out the talk time keeps the field's meaning and its arithmetic.
    """
    pos = 20 + hnum(seed, salt="ff-pos") % 51  # 20-70
    neg = hnum(seed, salt="ff-neg") % max(1, 101 - pos - 10)
    neutral = 100 - pos - neg
    total = float(sum(s.get("duration_secs") or 0.0 for s in speakers or []))
    spk = []
    for s in speakers or []:
        share = s.get("duration_secs")
        spk.append(
            {
                "name": s.get("name"),
                "duration": round(float(share), 2) if share is not None else None,
                "word_count": s.get("word_count"),
                "longest_monologue": s.get("longest_monologue"),
                "monologues_count": s.get("monologues_count"),
                "filler_words": s.get("filler_words"),
                "questions": s.get("questions"),
                "duration_pct": (
                    round(float(share) / total * 100, 2) if share is not None and total else None
                ),
            }
        )
    return {
        "sentiments": {"positive_pct": pos, "neutral_pct": neutral, "negative_pct": neg},
        "speakers": spk,
        "categories": {"questions": None, "date_times": None, "metrics": None, "tasks": None},
    }


# --- S3 -------------------------------------------------------------------------
# Credentials are derived deterministically from a caller's bearer token so the verifying
# router (backlot.auth.resolve_sigv4) and the signing clients (examples/tests) agree on the
# access-key/secret pair without any stored keypair. ETag is the real single-part MD5.

_B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"  # RFC 4648 base32 alphabet (AK is [A-Z2-7])
_SK_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


def _base_n(hex_digest: str, alphabet: str, length: int) -> str:
    n = int(hex_digest, 16)
    base = len(alphabet)
    out = []
    for _ in range(length):
        n, rem = divmod(n, base)
        out.append(alphabet[rem])
    return "".join(out)


def s3_access_key_id(token: str) -> str:
    """A stable ``AKIA``-prefixed 20-char access key id for a bearer token."""
    body = _base_n(_digest("s3-ak:" + token), _B32, 16)
    return "AKIA" + body


def s3_secret_access_key(token: str) -> str:
    """A stable 40-char secret access key for a bearer token."""
    d = _digest("s3-sk:" + token) + _digest("s3-sk2:" + token)
    return _base_n(d, _SK_ALPHABET, 40)


def s3_etag(seed: str, content: str) -> str:
    """The quoted MD5 hex ETag S3 returns for a single-part object (MD5 of the body)."""
    return '"' + hashlib.md5(content.encode("utf-8")).hexdigest() + '"'


def s3_iso(ts: int) -> str:
    """S3 ListObjectsV2 LastModified, e.g. 2024-04-05T17:00:00.000Z."""
    return rfc3339_millis(ts)


def s3_http_date(ts: int) -> str:
    """The Last-Modified response header, RFC 1123: Fri, 05 Apr 2024 17:00:00 GMT."""
    return utc_datetime(ts).strftime("%a, %d %b %Y %H:%M:%S GMT")
