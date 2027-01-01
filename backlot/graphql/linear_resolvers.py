"""Bind ``linear.graphql`` to :mod:`backlot.store`.

Resolvers return plain dicts and let graphql-core's default resolver pick the selected keys off
them, so an unasked-for field costs nothing to build. Only the ones taking arguments and hitting
the DB are bound explicitly.

- **Nulls are honest.** The SDL declares everything ``@linear/sdk`` selects, which is more than a
  document corpus can back; anything unbacked resolves to ``null`` / ``[]`` / a documented default
  rather than an invented value.
- **ACL comes from the context**: ``info.context["visible_ids"]`` is threaded into every store
  call, so a resolver never makes an access decision of its own.
- **Cursors are the repo's opaque offset cursor** (``backlot.pagination``) — Linear's are opaque too.
"""

from __future__ import annotations

import re
import unicodedata

from graphql import GraphQLError

from backlot import pagination, store, synth
from backlot.graphql import node_utf8
from backlot.graphql.linear_filters import (
    CURSOR_UUID,
    SCALARS,
    TEAM_UUID,
    UUID_SHAPE,
    argument_validation_error,
    as_served_id,
    compile_comment_filter,
    compile_issue_filter,
    id_validation_error,
    matches_boolean,
    user_flags,
)

# Linear's own page defaults: 50 per page, hard-capped at 250.
PAGE_DEFAULT = 50
PAGE_MAX = 250


def _ctx(info):
    return info.context


def _team_keys(info) -> dict[str, str]:
    """team -> its served key, read once per request (the shape ``_team_counts`` uses).

    Read from ``linear_teams``, never derived: a team whose own issues spell a prefix out is served
    under that prefix, and deriving from the name unconditionally served `identifier: "ENG-7"`
    under `team { key: "PP" }` — the object contradicting itself, since real Linear derives an
    identifier FROM its team's key."""
    ctx = _ctx(info)
    keys = ctx.get("_team_keys")
    if keys is None:
        keys = store.linear_team_keys(ctx["conn"])
        ctx["_team_keys"] = keys
    return keys


def _team_key(container: str, info) -> str:
    """One team's served key. Falls back to the derivation for a container with no row of its own
    in ``linear_teams`` — nothing an import produces, but a resolver must not raise on it."""
    return _team_keys(info).get(container) or synth.linear_team_key(container)


def _org(info) -> str:
    """The workspace slug, which is what a Linear URL is keyed on."""
    return _ctx(info).get("org") or "org"


def _org_domain(info) -> str:
    return _ctx(info).get("org_domain") or "example.com"


# --- pagination -------------------------------------------------------------------


def _reject_sort_with_order_by(sort, order_by) -> None:
    """Linear refuses ``sort`` beside ``orderBy`` on ``issues`` and ``users``: a 200 with
    ``data: null`` and ``Cannot use both sort and orderBy options`` (code ``INPUT_ERROR``),
    measured on api.linear.app 2026-10-04. Sending the argument is what counts, so ``sort: []``
    is refused and an explicit ``null`` is absent. The arguments are validated before the pair:
    ``first`` with ``last`` and a malformed filter id each answered ``Argument Validation Error``
    beside it, so :func:`_issue_arguments` and :func:`_user_arguments` call this after
    ``_slice``, and ``_issue_arguments`` after compiling the filter too."""
    if sort is not None and order_by is not None:
        raise GraphQLError(
            "Cannot use both sort and orderBy options",
            extensions={
                "type": "invalid input",
                "code": "INPUT_ERROR",
                "statusCode": 400,
                "userError": True,
            },
        )


def _slice(first, after, last, before) -> tuple[int | None, int]:
    """Relay ``first``/``after`` (forward) or ``last``/``before`` (backward) -> ``(offset, limit)``,
    once :func:`_refuse_page_arguments` has let them through.

    ``offset is None`` means "count back from the END of the result set" — the caller resolves it
    with :func:`_from_end` once it knows the total. That case is ``last:`` with no ``before:``,
    and it is why this returns an OPTIONAL offset rather than an int: an absent ``before`` read as
    offset 0 would serve the first n rows to a client asking for the last n."""
    _refuse_page_arguments(first, after, last, before)
    if last is not None:
        if before is None:
            return None, last  # resolved against the total by _from_end
        end = max(0, pagination.decode_cursor(before) - 1)
        return max(0, end - last), min(last, end)
    return pagination.decode_cursor(after), PAGE_DEFAULT if first is None else first


def _refuse_page_arguments(first, after, last, before) -> None:
    """Raise Linear's refusal of a connection's page arguments, if any.

    Measured on api.linear.app on 2026-09-30 and 2026-10-21, on `issues`, and on `teams` and `users`
    for the page size: a page size outside 1 to 250, a cursor that is not one, a cursor without its
    own direction's page size and an argument beside one of the other direction are each a 200 with
    `Argument Validation Error` and `data: null`. Its `validationErrors` hold an entry per refused
    argument, in the order `before`, `after`, `first`, `last` (2027-01-01), and
    `userPresentableMessage` is the first constraint with a full stop. Real's `target` also holds
    the `sort`, `orderBy` and `includeArchived` sent, and a page argument sent as null, which this
    one leaves out.

    A UUID (:data:`CURSOR_UUID`) is a cursor to that validation, since real's cursors are node ids,
    and one that is no node of the listing was `cursor not found` (2026-10-03). Backlot's cursors
    are positions, so every UUID is that here."""
    sent = {
        name: value
        for name, value in (("before", before), ("after", after), ("first", first), ("last", last))
        if value is not None
    }
    errors = []
    for name, size, others in (
        ("before", "last", ("after", "first")),
        ("after", "first", ("before", "last")),
        ("first", None, ("before", "last")),
        ("last", None, ("after", "first")),
    ):
        if name not in sent:
            continue
        value, constraints = sent[name], {}
        if size is not None and (
            not value
            or (
                pagination.decode_cursor_or_none(value) is None and not CURSOR_UUID.fullmatch(value)
            )
        ):
            constraints["customValidation"] = f"{name} is not a valid pagination cursor identifier"
        if any(other in sent for other in others):
            constraints["CannotUseWith"] = f"{name} cannot be used with {', '.join(others)}."
        if size is not None and size not in sent:
            constraints["CannotUseWithoutAny"] = (
                f"{name} cannot be used without at least one of {size}."
            )
        if size is None and value < 1:
            constraints["min"] = f"{name} must not be less than 1"
        elif size is None and value > PAGE_MAX:
            constraints["max"] = f"{name} must not be greater than {PAGE_MAX}"
        if constraints:
            errors.append(
                {
                    "target": sent,
                    "value": value,
                    "property": name,
                    "children": [],
                    "constraints": constraints,
                }
            )
    if errors:
        message = next(iter(errors[0]["constraints"].values()))
        raise argument_validation_error(errors, presentable=message.removesuffix(".") + ".")
    for cursor in (after, before):
        if cursor is not None and pagination.decode_cursor_or_none(cursor) is None:
            raise GraphQLError(
                "cursor not found",
                extensions={
                    "type": "invalid input",
                    "code": "INPUT_ERROR",
                    "statusCode": 400,
                    "userError": True,
                    "userPresentableMessage": f"Could not find cursor '{cursor}'.",
                },
            )


def _page_arguments(_info, *, first=None, after=None, last=None, before=None, **_ignored):
    """The page :func:`_slice` reads from a connection's arguments."""
    return _slice(first, after, last, before)


def _from_end(offset: int | None, limit: int, total: int) -> int:
    """Resolve a from-the-end slice now that the total is known."""
    return max(0, total - limit) if offset is None else offset


def _connection(nodes: list, offset: int, has_next: bool, *, backward: bool = False) -> dict:
    """A Relay connection page whose cursors name the first and the last node it serves, as real's
    do: real's are node ids, these a node's one-based position, which ``after`` reads as the offset
    the next page starts at and ``before`` as the node the page ends just before. Measured on
    api.linear.app on 2026-10-05 and 2026-10-21: `after:` a `first: 3` page's `startCursor` serves
    from its second node on, and `before:` a `last: 3` page's `endCursor` the three nodes before it.

    ``backward`` is whether the page was asked for with ``last``. A backward page is served last
    node first, as real does on each connection measured: `issues`, `Team.issues`, `users` and
    `Issue.children` on 2026-10-05, and on 2026-10-21 `comments`, `Issue.comments`, `Issue.labels`,
    `Issue.attachments`, `Issue.relations` and `Issue.inverseRelations`, over issues made to hold
    three of each.

    The flag for the direction a page was not asked in is `false`, whatever lies that way: on
    2026-10-21 `first: 1` after a cursor answered `hasPreviousPage: false` and `last: 1` before one
    `hasNextPage: false`, with nodes on both sides of the page, on `issues`, `Team.issues`, `users`,
    `issueLabels`, `workflowStates`, `projectStatuses`, `Issue.children`, `comments`,
    `Issue.comments`, `Issue.labels`, `Issue.attachments`, `Issue.relations` and
    `Issue.inverseRelations`.

    `teams` takes both unmeasured, since the measuring workspace held one team, and `Issue.releases`
    holds one node at most.

    ``has_next`` comes from a limit+1 probe, NOT from a COUNT of the whole result set. The
    connection types this schema serves expose no ``totalCount`` — `@linear/sdk`'s fragments do
    not select one — so a COUNT would be a full scan run only to derive a boolean, and at scale
    corpus that doubled the cost of every filtered query.
    """
    end = offset + len(nodes)
    start_cursor, end_cursor = offset + 1, end
    if backward:
        nodes = nodes[::-1]
        start_cursor, end_cursor = end_cursor, start_cursor
    return {
        "nodes": nodes,
        "pageInfo": {
            "hasNextPage": has_next and not backward,
            "hasPreviousPage": backward and offset > 0,
            "startCursor": pagination.encode_cursor(start_cursor) if nodes else None,
            "endCursor": pagination.encode_cursor(end_cursor) if nodes else None,
        },
    }


def _list_page(nodes: list, first, after, last, before) -> dict:
    """A connection page sliced out of a list already in hand."""
    offset, limit = _slice(first, after, last, before)
    offset = _from_end(offset, limit, len(nodes))
    return _connection(
        nodes[offset : offset + limit],
        offset,
        offset + limit < len(nodes),
        backward=last is not None,
    )


def _newest_first(keys: list, created) -> list:
    """``keys`` in the order a Linear connection serves with no ``orderBy``: newest ``createdAt``
    first, a tie broken by the higher id. api.linear.app answered `Team.states`, `Team.labels` and
    `Team.members` so on 2026-10-22, the six states of a team created in one instant in descending
    id order. ``created`` maps a key to its ``(createdAt, id)``."""
    return sorted(keys, key=created, reverse=True)


def _page(rows: list, limit: int) -> tuple[list, bool]:
    """Split a limit+1 fetch into (page, has_next). Reading one row past the page is what makes
    ``hasNextPage`` free — the extra row is discarded, never served."""
    return (rows[:limit], True) if len(rows) > limit else (rows, False)


# --- in-memory filters ----------------------------------------------------------------
# `teams`, `users` and `Issue.labels` are served from small in-memory collections (three teams, a
# principal list, an issue's own JSON labels), so their filters are evaluated here rather than
# compiled to SQL the way `IssueFilter` is. They are evaluated AT ALL because the alternative —
# accepting a declared `filter:` and ignoring it — answers a narrowing query with the FULL set,
# which is the silent-wrong-answer this schema promises not to give.


def _fold_accents(text: str) -> str:
    """``containsIgnoreCaseAndAccent``'s normalisation: case folded, combining marks stripped, so
    "Réunion" contains "reunion"."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _match_string(value, spec: dict | None, *, absent_matches_nothing: bool = False) -> bool:
    """A string comparator against one Python value. Covers the operators the SQL comparator in
    backlot/graphql/linear_filters.py renders, plus the negated / case-insensitive / accent-
    insensitive ones ``SourceTypeComparator`` declares — that comparator is only ever evaluated
    here, over an issue's own attachments, so it is declared in full.

    A ``None`` value follows what api.linear.app answered on 2026-09-03 for an attachment with no
    subtitle: ``null: true`` selects it, ``nin`` keeps it, and every other operator — ``eq`` (even
    ``eq: ""``), ``neq``, ``neqIgnoreCase``, ``notContains`` — drops it. The same field rule the SQL
    comparator applies to a null number or date. ``absent_matches_nothing`` is the stricter rule
    Linear applied to an attachment's ``sourceType`` when no source is recorded: ``neq``, ``nin``,
    ``notContains`` and ``eq: ""`` all answered nothing, ``nin`` included."""
    if not spec:
        return True
    known = (
        "null",
        "eq",
        "neq",
        "in",
        "nin",
        "contains",
        "containsIgnoreCase",
        "containsIgnoreCaseAndAccent",
        "notContains",
        "notContainsIgnoreCase",
        "startsWith",
        "startsWithIgnoreCase",
        "notStartsWith",
        "endsWith",
        "notEndsWith",
        "eqIgnoreCase",
        "neqIgnoreCase",
    )
    for op, raw in spec.items():
        if raw is None:
            continue
        if op not in known:
            raise GraphQLError(f"unsupported comparator {op!r}")
        if op == "null":
            if (value is None) != bool(raw):
                return False
            continue
        if value is None:
            if absent_matches_nothing or op != "nin":
                return False
            continue
        v = str(value)
        needle = str(raw)
        if op == "eq" and v != raw:
            return False
        if op == "neq" and v == raw:
            return False
        if op == "in" and v not in raw:
            return False
        if op == "nin" and v in raw:
            return False
        if op == "contains" and needle not in v:
            return False
        if op == "containsIgnoreCase" and needle.lower() not in v.lower():
            return False
        if op == "containsIgnoreCaseAndAccent" and _fold_accents(needle) not in _fold_accents(v):
            return False
        if op == "notContains" and needle in v:
            return False
        if op == "notContainsIgnoreCase" and needle.lower() in v.lower():
            return False
        if op == "startsWith" and not v.startswith(needle):
            return False
        if op == "startsWithIgnoreCase" and not v.lower().startswith(needle.lower()):
            return False
        if op == "notStartsWith" and v.startswith(needle):
            return False
        if op == "endsWith" and not v.endswith(needle):
            return False
        if op == "notEndsWith" and v.endswith(needle):
            return False
        if op == "eqIgnoreCase" and v.lower() != needle.lower():
            return False
        if op == "neqIgnoreCase" and v.lower() == needle.lower():
            return False
    return True


def _match_fields(spec: dict | None, fields: dict, strict: frozenset[str] = frozenset()) -> bool:
    """A filter object whose keys map to already-computed values, plus ``and`` / ``or``. ``strict``
    names the keys whose absent value matches nothing (see ``_match_string``).

    This is the evaluator behind ``users(filter:)``, ``teams(filter:)`` and an issue's
    ``labels`` / ``attachments`` / ``releases`` connections, and it reads ``and`` / ``or`` the way
    ``linear_filters._issue_parts`` compiles them, because api.linear.app reads them the same on
    every one of these routes (measured 2026-09-07 on ``users``, ``teams``, ``issue.labels`` over
    ``[Bug, Feature]`` and ``issue.attachments`` over two throwaway attachments; ``releases`` is
    not measured and follows by sharing the code). The keys of one ``or`` branch are alternatives:
    ``users(filter: {or: [{name: {eq: A}, email: {eq: B}}]})`` answered A and B's user where the same
    object outside an ``or`` and under ``and`` answered none, and ``issue.labels(filter: {or:
    [{name: {eq: "Feature"}, and: [{name: {eq: "Improvement"}}]}]})`` answered ``Feature`` where
    the same object under ``and`` answered none. A branch with nothing in it (``{}``, ``{and: []}``,
    ``{name: null}``) is dropped: ``{or: [{}, {email: {eq: B}}]}`` and ``{or: [{and: []}, {email:
    {eq: B}}]}`` each answered B alone. A branch whose key constrains nothing (``{name: {}}``, or
    an ``and`` / ``or`` whose every branch is dropped) makes the whole ``or`` constrain nothing:
    ``{or: [{name: {}}, {email: {eq: B}}]}``, ``{or: [{name: {}, email: {eq: B}}]}`` and ``{or: [{or:
    [{}]}, {email: {eq: B}}]}`` each answered every user, and ``{or: [{name: {eq: "Feature"}, and:
    [{}]}]}`` every label; while a key beside the ``or`` still applies (``{or: [{name: {eq: A},
    email: {eq: B}}], email: {eq: B}}`` answered B) and under ``and`` such a branch is dropped
    (``{and: [{name: {}}, {email: {eq: B}}]}`` answered B). ``{or: []}``, ``{or: [{}]}``, ``{and:
    []}`` and ``{and: [{}]}`` each constrain nothing. Before 2026-09-07 the branches of an ``or``
    were evaluated as conjunctions here while the SQL path already split them, so one
    ``IssueLabelFilter`` had two answers on this router (#143)."""
    _, matches, _ = _match_parts(spec, fields, strict)
    return matches


def _match_parts(
    spec: dict | None, fields: dict, strict: frozenset[str]
) -> tuple[bool, bool, bool]:
    """``(constrains, matches, vacuous)`` for one filter object, the boolean twin of
    ``linear_filters._issue_parts``'s ``(fragment, params, vacuous)``: ``constrains`` is whether any
    key said something (the non-empty fragment), ``matches`` the conjunction of what the keys that
    did said, ``vacuous`` whether a key constrained nothing, which inside an ``or`` makes the whole
    ``or`` constrain nothing (see ``_match_fields``)."""
    constrains = False
    matches = True
    vacuous = False
    for key, sub in (spec or {}).items():
        if sub is None:
            continue
        if key in ("and", "or"):
            branches = sub
            if key == "or":
                # a branch with n keys is n branches, and one with none is dropped, as in
                # `_issue_parts`
                branches = [{k: v} for branch in sub for k, v in (branch or {}).items()]
            subs = [_match_parts(x, fields, strict) for x in branches]
            if key == "or" and any(v for _, _, v in subs):
                vacuous = True
                continue
            kept = [m for c, m, _ in subs if c]
            if not kept:
                vacuous = vacuous or bool(sub)
                continue
            constrains = True
            matches = matches and (all(kept) if key == "and" else any(kept))
        elif key in fields and isinstance(fields[key], bool) and sub:
            constrains = True
            matches = matches and matches_boolean(fields[key], sub)
        elif key in fields:
            if not sub or all(v is None for v in sub.values()):
                vacuous = True  # the comparator `_match_string` reads as no condition
                continue
            constrains = True
            matches = matches and _match_string(
                fields[key], sub, absent_matches_nothing=key in strict
            )
        else:
            raise GraphQLError(f"unsupported filter field {key!r}")
    return constrains, matches, vacuous


def _match_team(container: str, spec, info) -> bool:
    return _match_fields(
        spec,
        {
            "name": container,
            "key": _team_key(container, info),
            "id": synth.linear_team_id(container),
        },
    )


def _match_user(row, spec, caller_email) -> bool:
    email = row["email"]
    return _match_fields(
        spec,
        {
            **user_flags(bool(caller_email and email == caller_email)),
            "email": email,
            "name": row["display_name"],
            "displayName": (email or "").split("@", 1)[0],
            "id": synth.linear_user_id(email),
        },
    )


def _match_label(node: dict, spec) -> bool:
    return _match_fields(spec, {"name": node["name"]})


def _match_attachment(node: dict, spec) -> bool:
    # `sourceType` is filtered on what the corpus recorded, not on the served value: Linear serves
    # "unknown" for an attachment with no source and yet no `sourceType` predicate matches it,
    # `nin` included (measured 2026-09-03), so the raw column is what the comparator sees.
    return _match_fields(
        spec,
        {
            "id": node["id"],
            "title": node["title"],
            "url": node["url"],
            "subtitle": node["subtitle"],
            "sourceType": node["_source_type"],
        },
        strict=frozenset({"sourceType"}),
    )


def _match_release(node: dict, spec) -> bool:
    # `id` and `name` only: Linear's `ReleaseFilter` has no `slugId` (measured 2026-09-03), so one
    # was declared and evaluated here that no client written against Linear could send.
    return _match_fields(spec, {"id": node["id"], "name": node["name"]})


# --- shared shapes ------------------------------------------------------------------


def _ts(value) -> str | None:
    return synth.rfc3339(value) if value is not None else None


def _user(email: str | None, display: str | None, info) -> dict | None:
    """A ``User``. Linear requires 21 of its fields to be non-null, so each gets a value derived
    from the identity rather than left absent. ``isMe`` is genuinely computed — it is the one
    field whose answer depends on who is asking."""
    if not email and not display:
        return None
    email = email or ""
    name = display or (email.split("@", 1)[0].replace(".", " ").title() if email else "Unknown")
    initials = "".join(p[0].upper() for p in name.split()[:2]) or "?"
    handle = email.split("@", 1)[0] if email else name.lower().replace(" ", "")
    caller = _ctx(info).get("caller_email")
    return {
        "id": synth.linear_user_id(email or name),
        "name": name,
        "displayName": handle,
        "email": email,
        "initials": initials,
        "url": f"https://linear.app/{_org(info)}/profiles/{handle}",
        **user_flags(bool(caller and email == caller)),
        "isAssignable": True,
        "guest": False,
        "isMentionable": True,
        # api.linear.app declared `forCurrentUser` `Boolean! = false`, "Whether to require an active
        # webhook for sessions started by the current user", a condition added to the answer, and
        # answered `false` for each of a workspace's three users with it absent, `false` and `true`
        # on 2026-10-21 (UTC).
        "supportsAgentSessions": False,
        "canAccessAnyPublicTeam": True,
        "avatarBackgroundColor": "#5e6ad2",
        "inviteHash": synth.hnum(email or name, 0, 12).__format__("012x"),
        "createdAt": synth.rfc3339(synth.epoch(email or name)),
        "updatedAt": synth.rfc3339(synth.epoch(email or name)),
        "description": None,
        "avatarUrl": None,
        "statusUntilAt": None,
        "statusEmoji": None,
        "lastSeen": None,
        "timezone": "Etc/UTC",
        "disableReason": None,
        "statusLabel": None,
        "archivedAt": None,
        "gitHubUserId": None,
        "title": None,
        "calendarHash": None,
    }


def _state_positions(team: str, info) -> dict[str, float]:
    """A team's states -- Linear's six defaults and every other name its issues are in -- each with
    its ``position``, read once per team per request."""
    ctx = _ctx(info)
    cache = ctx.setdefault("_state_positions", {})
    if team not in cache:
        names = store.linear_team_entity_names(ctx["conn"], "state", team)
        cache[team] = synth.linear_state_positions(names)
    return cache[team]


def _state(name: str, team: str, info) -> dict:
    """A ``WorkflowState``. States are per-team in Linear, so both the id and the back-reference
    carry the team. A state takes its team's ``createdAt``: a new team's six defaults answered the
    team's own creation instant (measured 2026-10-22), and no state can predate its team."""
    created = _team_created(team)
    return {
        "id": synth.linear_state_id(name, team),
        "name": name,
        "type": synth.linear_state_type(name),
        "color": synth.linear_state_color(name),
        "position": _state_positions(team, info).get(name, 0.0),
        "description": None,
        "createdAt": created,
        "updatedAt": created,
        "archivedAt": None,
        "inheritedFrom": None,
        "team": _team(team, info),
    }


def _project(name: str | None, info) -> dict | None:
    """A ``Project``. The corpus knows a project only by name, so the 27 non-null fields the SDK's
    fragment demands take neutral values — empty history arrays, zero progress/scope — rather than
    invented burndown data. `state` is Linear's project state string; "started" is the only claim
    Backlot can make about a project it sees issues in."""
    if not name:
        return None
    slug = synth.hnum(name, 0, 8).__format__("08x")
    created = synth.rfc3339(synth.epoch("linear-project:" + name))
    return {
        "id": synth.linear_project_id(name),
        "name": name,
        "slugId": slug,
        "url": f"https://linear.app/{_org(info)}/project/{slug}",
        "description": "",
        "content": None,
        "color": "#5e6ad2",
        "icon": None,
        "state": "started",
        "status": _project_status(),
        # `Int!` in Linear (a real project answers `priority: 0`, measured 2026-09-03), not the
        # `Float!` the SDK's TypeScript `number` once suggested.
        "priority": 0,
        "priorityLabel": "No priority",
        "resourceCount": 0,
        "progress": 0.0,
        "scope": 0.0,
        "sortOrder": 0.0,
        "prioritySortOrder": 0.0,
        "labelIds": [],
        "issueCountHistory": [],
        "completedIssueCountHistory": [],
        "scopeHistory": [],
        "completedScopeHistory": [],
        "inProgressScopeHistory": [],
        # `FrequencyResolutionType!`, whose members are `daily` and `weekly`. "week" -- served
        # while the field was a bare String -- is not one of them, and would have been a
        # serialization error the moment the enum was declared. `weekly` is what a freshly created
        # project answers (measured 2026-09-03 with `projectCreate`, alongside `health: null`,
        # `priority: 0`, `startDateResolution: null`, `updateRemindersDay: null`).
        "frequencyResolution": "weekly",
        "slackIssueComments": False,
        "slackNewIssue": False,
        "slackIssueStatuses": False,
        "createdAt": created,
        "updatedAt": created,
        "trashed": None,
        "archivedAt": None,
        "autoArchivedAt": None,
        "canceledAt": None,
        "completedAt": None,
        "startedAt": None,
        "healthUpdatedAt": None,
        "health": None,
        "targetDate": None,
        "startDate": None,
        "targetDateResolution": None,
        "startDateResolution": None,
        "updateRemindersDay": None,
        "updateRemindersHour": None,
        "updateReminderFrequency": None,
        "updateReminderFrequencyInWeeks": None,
        "projectUpdateRemindersPausedUntilAt": None,
        "slackChannelId": None,
        "microsoftTeamsChannelId": None,
        "integrationsSettings": None,
        "documentContent": None,
        "syncedWith": None,
        "convertedFromIssue": None,
        "lastAppliedTemplate": None,
        "lastUpdate": None,
        "creator": None,
        "lead": None,
        "favorite": None,
    }


def _project_status() -> dict:
    """The workspace's ``started`` project status, the one a project in ``state: "started"`` is in.
    Name, color and position are the values `projectStatuses` answered for it on 2026-10-22."""
    created = synth.rfc3339(synth.epoch("linear-project-status:started"))
    return {
        "id": synth.linear_project_status_id("started"),
        "createdAt": created,
        "updatedAt": created,
        "archivedAt": None,
        "name": "In Progress",
        "color": "#F2C94C",
        "description": None,
        "position": 2.0,
        "type": "started",
        "indefinite": False,
        "team": None,
        "teamId": None,
        "inheritedFrom": None,
    }


def _cycle(name: str | None, team: str, info) -> dict | None:
    """A ``Cycle``. ``startsAt``/``endsAt`` are non-null in Linear, and the corpus's cycle names
    are sprint labels ("2025-W08", "Cycle 41") with no dates attached, so the window is derived
    deterministically from the name — stable across calls, and never presented as measured."""
    if not name:
        return None
    if not team:
        team = ""
    start = synth.epoch("linear-cycle:" + name)
    created = synth.rfc3339(start)
    return {
        "id": synth.linear_cycle_id(name, team),
        "name": name,
        "number": float(synth.linear_issue_number(name) or synth.hnum(name, 0, 4) % 200),
        "startsAt": created,
        "endsAt": synth.rfc3339(start + 14 * 86400),
        "createdAt": created,
        "updatedAt": created,
        "progress": 0.0,
        "issueCountHistory": [],
        "completedIssueCountHistory": [],
        "scopeHistory": [],
        "completedScopeHistory": [],
        "inProgressScopeHistory": [],
        "isActive": False,
        "isFuture": False,
        "isPast": False,
        "isPrevious": False,
        "isNext": False,
        "description": None,
        "completedAt": None,
        "autoArchivedAt": None,
        "archivedAt": None,
        "inheritedFrom": None,
        "team": _team(team, info),
    }


def _labels(row) -> list[str]:
    return [str(x) for x in store.jcol(row, "labels") if str(x).strip()]


def _label(name: str, ts: str) -> dict:
    return {
        "id": synth.linear_label_id(name),
        "name": name,
        "color": "#bec2c8",
        "isGroup": False,
        "groupType": None,
        "createdAt": ts,
        "updatedAt": ts,
        "description": None,
        "archivedAt": None,
        "lastAppliedAt": None,
        "inheritedFrom": None,
        "parent": None,
        "team": None,
        "creator": None,
        "retiredBy": None,
    }


def _label_nodes(row) -> list[dict]:
    ts = synth.rfc3339(row["created_ts"])
    return [_label(name, ts) for name in _labels(row)]


def _attachment(row, info) -> dict:
    ts = synth.rfc3339(row["created_ts"])
    return {
        "id": synth.linear_attachment_id(row["id"]),
        "title": row["title"],
        "url": row["url"],
        "subtitle": row["subtitle"],
        # "unknown", not null, when the corpus records no source: what Linear served for an
        # attachment created with a bare url and title (measured 2026-09-03).
        "sourceType": row["source_type"] or "unknown",
        "_source_type": row["source_type"],  # not a schema field: what `sourceType` filters on
        "metadata": {},
        "source": None,
        "bodyData": None,
        "groupBySource": False,
        "createdAt": ts,
        "updatedAt": ts,
        "archivedAt": None,
        "creator": None,
        "externalUserCreator": None,
        "originalIssue": None,
        "_issue_id": row["issue_id"],
    }


def _relation(row, info) -> dict:
    ts = synth.rfc3339(row["created_ts"])
    return {
        "id": synth.linear_relation_id(row["id"]),
        "type": row["type"],
        "createdAt": ts,
        "updatedAt": ts,
        "archivedAt": None,
        "_from": row["from_id"],
        "_to": row["to_id"],
    }


def _release(name: str | None, info) -> dict | None:
    """A ``Release``. The corpus knows a release only by name, so the fields Linear declares
    non-null take neutral values — empty progress, zero issueCount — rather than invented
    burndown data, exactly as ``_project`` does.

    ``stage`` and ``pipeline`` are NON-null in Linear (`ReleaseStage!` / `ReleasePipeline!`): every
    release belongs to exactly one of each, so a null there is not "no such data" but a shape the
    real API never produces, and under the non-null declaration it would void the whole
    ``release`` result. Each is an id-only stub keyed off the release name — the one thing the
    corpus knows — so the two ids are stable across calls and distinct per release."""
    if not name:
        return None
    slug = synth.hnum("linear-release:" + name, 0, 8).__format__("08x")
    created = synth.rfc3339(synth.epoch("linear-release:" + name))
    return {
        "id": synth.linear_release_id(name),
        "name": name,
        "slugId": slug,
        "url": f"https://linear.app/{_org(info)}/release/{slug}",
        "issueCount": 0,  # `Int!` in Linear
        "currentProgress": {},
        "progressHistory": {},
        "createdAt": created,
        "updatedAt": created,
        "description": None,
        "version": None,
        "commitSha": None,
        "trashed": None,
        "startDate": None,
        "targetDate": None,
        "startedAt": None,
        "completedAt": None,
        "canceledAt": None,
        "autoArchivedAt": None,
        "archivedAt": None,
        "releaseNotes": [],
        "stage": {"id": synth.linear_release_stage_id(name)},
        "pipeline": {"id": synth.linear_release_pipeline_id(name)},
        "creator": None,
    }


def _team_counts(info) -> dict[str, int]:
    """team -> visible issue count, computed at most once per request. ``Team.issueCount`` is
    non-null, so it cannot be left absent; a per-request cache means a page of 50 issues that all
    select ``team { issueCount }`` costs one grouped scan, not fifty COUNT(*)s."""
    ctx = _ctx(info)
    counts = ctx.get("_team_counts")
    if counts is None:
        counts = store.linear_team_issue_counts(ctx["conn"], visible_ids=ctx["visible_ids"])
        ctx["_team_counts"] = counts
    return counts


def resolve_team_issue_count(team, info) -> int:
    return _team_counts(info).get(team["_container"], 0)


def _team_created(container: str) -> str:
    return synth.rfc3339(synth.epoch("linear-team:" + container))


def _team(container: str, info) -> dict:
    """A ``Team``. 43 of its fields are non-null in the SDK's fragment, and so is ``__typename``;
    the ones Backlot cannot know take Linear's own product defaults (cycles off, 2-week duration,
    estimate scale ``notUsed``) rather than zero values that would read as configured."""
    key = _team_key(container, info)
    created = _team_created(container)
    return {
        "id": synth.linear_team_id(container),
        "key": key,
        "name": container,
        "displayName": container,
        "createdAt": created,
        "updatedAt": created,
        "timezone": "Etc/UTC",
        # `TeamVisibility!`: public | restricted | private. Nothing in a corpus marks a team
        # restricted, and `private: False` below says the same thing.
        "visibility": "public",
        "private": False,
        "inviteHash": synth.hnum("linear-team:" + container, 0, 12).__format__("012x"),
        "cycleDuration": 2,
        "cycleCooldownTime": 0,
        "cycleStartDay": 1.0,
        "cycleIssueAutoAssignCompleted": False,
        "cycleIssueAutoAssignStarted": False,
        "cycleLockToActive": False,
        "upcomingCycleCount": 0.0,
        "cycleCalenderUrl": f"https://linear.app/{_org(info)}/team/{key}/cycles.ics",
        "autoArchivePeriod": 6.0,
        "autoClosePeriod": None,
        "autoCloseStateId": None,
        "securitySettings": {},
        "issueEstimationType": "notUsed",
        "defaultIssueEstimate": 0.0,
        "issueEstimationExtended": False,
        "issueEstimationAllowZero": False,
        "inheritIssueEstimation": True,
        "inheritWorkflowStatuses": False,
        "setIssueSortOrderOnStateChange": "first",
        "issueSortOrderDefaultToBottom": False,
        "issueOrderingNoPriorityFirst": False,
        "requirePriorityToLeaveTriage": False,
        "triageEnabled": False,
        "initiativesEnabled": False,
        "groupIssueHistory": True,
        "ledInitiativeCount": 0,  # `Int!` in Linear, like `issueCount`
        "aiDiscussionSummariesEnabled": False,
        "aiThreadSummariesEnabled": False,
        "slackIssueComments": False,
        "slackNewIssue": False,
        "slackIssueStatuses": False,
        "scimManaged": False,
        "scimGroupName": None,
        "icon": None,
        "color": None,
        "description": None,
        "archivedAt": None,
        "retiredAt": None,
        "allMembersCanJoin": None,
        "autoCloseChildIssues": None,
        "autoCloseParentIssues": None,
        "defaultTemplateForMembersId": None,
        "defaultTemplateForNonMembersId": None,
        # A real team answered both `[]` to `@linear/sdk` 104.2.0's `teams()` (api.linear.app,
        # 2026-12-10), and no corpus states a pinned resource or a resource section.
        "pinnedResources": [],
        "resourceSections": [],
        "_container": container,  # not a schema field: how Team.issues knows what to query
    }


def _issue(row, info) -> dict:
    """One ``linear_issues`` row as an ``Issue``.

    The stubs are deliberate and listed in the SDL header: reactions, SLA timestamps, board /
    sort orders, bot actors and shared access are declared because `@linear/sdk`'s fragment
    selects them, and resolve empty because a document corpus has nothing behind them."""
    # Asserted, not re-derived: every issue carries an identifier by the time it is served (the
    # importer assigns one — see byo's linear branch), and deriving one here would seed
    # `synth.linear_identifier` on the served uuid where the importer seeded it on the dataset id,
    # so the fallback answered a DIFFERENT identifier than the row is reachable by.
    identifier = row["identifier"]
    assert identifier, f"linear: issue {row['id']!r} reached the serializer with no identifier"
    title = row["title"] or ""
    created = row["created_ts"]
    # updatedAt is non-null in Linear; an issue with no recorded edit reports its creation time,
    # which is what Linear itself shows for a never-edited issue.
    updated = row["updated_ts"] if row["updated_ts"] is not None else created
    return {
        "id": row["id"],
        "identifier": identifier,
        "number": float(synth.linear_issue_number(identifier)),
        "title": title,
        # `content` is the doc's full retrieval text (a converted corpus concatenates description +
        # comments + whatever else its content_field_names names), which is exactly what an
        # issue's markdown description is.
        "description": row["content"],
        "url": synth.linear_url(identifier, title, _org(info)),
        # Measured 2026-10-09: an unassigned issue's branch prefix is the caller's email
        # local part.
        "branchName": row["branch_name"]
        or synth.linear_branch_name(
            identifier, title, row["assignee_email"] or _ctx(info).get("caller_email")
        ),
        "priority": float(row["priority"] if row["priority"] is not None else 0),
        "priorityLabel": synth.linear_priority_label(row["priority"]),
        "estimate": float(row["estimate"]) if row["estimate"] is not None else None,
        "dueDate": row["due_date"],
        "createdAt": synth.rfc3339(created),
        "updatedAt": synth.rfc3339(updated),
        "archivedAt": _ts(row["archived_ts"]),
        "autoArchivedAt": _ts(row["auto_archived_ts"]),
        "autoClosedAt": _ts(row["auto_closed_ts"]),
        "canceledAt": _ts(row["canceled_ts"]),
        "completedAt": _ts(row["completed_ts"]),
        "startedAt": _ts(row["started_ts"]),
        "labelIds": [synth.linear_label_id(n) for n in _labels(row)],
        "state": _state(row["state"], row["team"], info),
        "team": _team(row["team"], info),
        "project": _project(row["project"], info),
        "cycle": _cycle(row["cycle"], row["team"], info),
        "creator": _user(row["author_email"], row["owner_display"], info),
        "assignee": _user(row["assignee_email"], row["assignee_display"], info),
        # --- declared by the SDK's fragment, no corpus data behind them -------------
        "trashed": None,
        "reactionData": {},
        "reactions": [],
        "integrationSourceType": None,
        "previousIdentifiers": [],
        "customerTicketCount": 0,  # `Int!` in Linear (a real issue answers 0, measured 2026-09-03)
        "inheritsSharedAccess": False,
        "boardOrder": 0.0,
        "sortOrder": 0.0,
        "prioritySortOrder": 0.0,
        "subIssueSortOrder": None,
        "startedTriageAt": None,
        "triagedAt": None,
        "addedToCycleAt": None,
        "addedToProjectAt": None,
        "addedToTeamAt": None,
        "snoozedUntilAt": None,
        "slaStartedAt": None,
        "slaBreachesAt": None,
        "slaHighRiskAt": None,
        "slaMediumRiskAt": None,
        "slaType": None,
        # `IssueSharedAccess!` -- non-null in Linear's own schema, and `@linear/sdk` builds
        # `new IssueSharedAccess(...)` unconditionally, so a null here is a TypeError inside the
        # client rather than an empty field. The values are also simply true — nothing in a
        # document corpus is shared with an external viewer — so the honest answer and the working
        # one coincide. A real issue answers exactly this object (measured 2026-09-03).
        "sharedAccess": {
            "isShared": False,
            "sharedWithCount": 0,  # `Int!`
            "sharedWithUsers": [],
            "viewerHasOnlySharedAccess": False,
            "disallowedIssueFields": [],
        },
        "delegate": None,
        "botActor": None,
        "sourceComment": None,
        "syncedWith": None,
        "externalUserCreator": None,
        "asksExternalUserRequester": None,
        "asksRequester": None,
        "lastAppliedTemplate": None,
        "projectMilestone": None,
        "recurringIssueTemplate": None,
        "snoozedBy": None,
        "favorite": None,
        "_row": row,  # not a schema field: how Issue.comments / Issue.labels reach the row
    }


def _comment(row, info) -> dict:
    ts = synth.rfc3339(row["created_ts"])
    comment_id = synth.linear_comment_id(row["id"])
    # Real answers the comment's ISSUE url with the id's first eight characters as
    # the fragment (measured against api.linear.app on 2026-10-22, through `comment(id:)`,
    # the `comments` root and `issue.comments`, all three the same):
    # linear.app/<org>/issue/<ID>/<slug>#comment-<8>
    url = (
        synth.linear_url(row["issue_identifier"], row["issue_title"], _org(info))
        + "#comment-"
        + comment_id[:8]
    )
    return {
        "id": comment_id,
        "body": row["body"],
        "createdAt": ts,
        "updatedAt": ts,
        "url": url,
        "reactionData": {},
        "reactions": [],
        "user": _user(row["author_email"], None, info),
        "issueId": row["issue_id"],
        "quotedText": None,
        "archivedAt": None,
        "editedAt": None,
        "resolvedAt": None,
        "resolvingCommentId": None,
        "documentContentId": None,
        "initiativeId": None,
        "initiativeUpdateId": None,
        "parentId": None,
        "projectId": None,
        "projectUpdateId": None,
        "agentSession": None,
        "botActor": None,
        # Null because the corpus does not record what a comment came through. On real, null beside a
        # `user` says the user wrote it directly in Linear (api.linear.app, introspection and the
        # `comments` root, 2026-12-24).
        "sourceActor": None,
        "resolvingComment": None,
        "documentContent": None,
        "syncedWith": None,
        "externalThread": None,
        "externalUser": None,
        "initiative": None,
        "initiativeUpdate": None,
        "issue": None,
        "parent": None,
        "project": None,
        "projectUpdate": None,
        "resolvingUser": None,
        "onBehalfOf": None,
    }


# --- Query roots ---------------------------------------------------------------------


# Linear's own identifier shape: a key in either case and a numeric suffix. Measured 2026-09-03:
# `BRE-1`, `bre-1` and `B2E-1` are looked up, `BRE-x`, `BRE-`, `BRE1` and `not-a-uuid` are refused.
_LINEAR_IDENTIFIER_SHAPE = re.compile(r"^[A-Za-z0-9]+-\d+$")


def _resolve_one_issue_id(conn, value: str, op: str, raw) -> str:
    """Translate one filter value -- a served UUID or a human identifier -- to an issue id. ``op``
    and ``raw`` are the operator it came under and that operator's whole operand. A miss
    returns the sentinel ``"\\x00none"``, which matches no row, so the filter narrows to nothing
    rather than being silently dropped (see ``_resolve_issue_ids``).

    Unscoped by ACL on purpose: this is a translation step,
    not the visibility decision. ``_issue_page``'s own store calls (``list_linear_issues`` /
    ``count_linear_issues``) apply ``visible_ids`` to the real query, so a value that resolves to
    an issue the caller cannot see still gets filtered out there -- translating it here to
    anything other than its real id would just make an invisible-issue filter behave
    differently from every other predicate instead of consistently answering empty.

    A MISS of neither shape is Linear's `Argument Validation Error` (code `INVALID_INPUT`, a 200
    with `errors`) rather than the sentinel: that is what `{eq: "not-a-uuid"}` and the nil UUID
    answer there (a UUID counts only with an RFC 4122 variant, see ``linear_filters.UUID_SHAPE``),
    where a well-shaped unknown (`ZZZ-404`, a variant-8 UUID) is an empty page. The lookup comes first because the corpus
    schema lets an identifier's suffix be any text, so an identifier Backlot actually serves
    (`ENG-abc`) is found before the shape is judged, and only a value that names nothing is held to
    Linear's rule."""
    row = store.linear_by_id(conn, as_served_id(value))
    if row is None:
        row = store.linear_issue_by_identifier(conn, value)
    if row is not None:
        return row["id"]
    if not (UUID_SHAPE.match(value) or _LINEAR_IDENTIFIER_SHAPE.match(value)):
        raise id_validation_error(("id",), op, raw)
    return "\x00none"


def _resolve_issue_ids(info, flt):
    """Rewrite an ``IssueFilter``'s ``id`` comparator from Linear UUIDs (or human identifiers)
    to issue ids. An id is the row's own primary key, so each value costs a lookup. See
    ``_resolve_one_issue_id`` for the per-value resolution and its sentinel."""
    if not isinstance(flt, dict):
        return flt
    conn = _ctx(info)["conn"]
    out = {}
    for k, v in flt.items():
        if k == "id" and isinstance(v, dict):
            # A null list operand on the id comparator is a condition every row passes, as on any
            # string or list operator (see `_Comparator.render`): on api.linear.app, `in: null`
            # served every issue on 2026-12-07 and `nin: null` on 2026-12-08. It passes through
            # for the comparator to render; every other operand resolves to an id.
            out[k] = {
                op: (
                    [_resolve_one_issue_id(conn, str(x), op, val) for x in val]
                    if isinstance(val, list)
                    else None
                    if val is None and op in ("in", "nin")
                    else _resolve_one_issue_id(conn, str(val), op, val)
                )
                for op, val in v.items()
            }
        elif k in ("and", "or") and isinstance(v, list):
            out[k] = [_resolve_issue_ids(info, s) for s in v]
        else:
            out[k] = v
    return out


def _compile_issue_filter(info, spec):
    return compile_issue_filter(
        _ctx(info)["conn"],
        _resolve_issue_ids(info, spec),
        _team_keys(info),
        _ctx(info).get("caller_email"),
    )


def _issue_arguments(
    info,
    *,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    sort=None,
    **_ignored,
):
    """``(page, prefilter)`` of an issue connection: :func:`_slice`'s page and the compiled
    filter."""
    page = _slice(first, after, last, before)
    prefilter = _compile_issue_filter(info, filter)
    _reject_sort_with_order_by(sort, orderBy)
    return page, prefilter


def _issue_page(
    info,
    *,
    team=None,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    sort=None,
    includeArchived=False,
    **_ignored,
) -> dict:
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    (offset, limit), prefilter = _issue_arguments(
        info,
        first=first,
        after=after,
        last=last,
        before=before,
        filter=filter,
        orderBy=orderBy,
        sort=sort,
    )
    if offset is None:
        # `last:` with no `before:` is the only shape that needs a total, so the COUNT is paid
        # here and not on every page.
        offset = _from_end(
            None,
            limit,
            store.count_linear_issues(
                conn, team, visible_ids=visible, prefilter=prefilter, archived=includeArchived
            ),
        )
    rows = store.list_linear_issues(
        conn,
        team,
        visible_ids=visible,
        limit=limit + 1,
        offset=offset,
        order_by=orderBy,
        prefilter=prefilter,
        sort=sort,
        archived=includeArchived,
    )
    rows, has_next = _page(rows, limit)
    return _connection([_issue(r, info) for r in rows], offset, has_next, backward=last is not None)


def resolve_issues(_root, info, **kwargs) -> dict:
    return _issue_page(info, **kwargs)


# A user's issues, measured on api.linear.app's `User` on 2026-12-15 in a workspace of three users,
# one of whom created its four issues, none of them assigned: `createdIssueCount` answered 4 and
# `createdIssues` the four, paged, ordered and filtered as `issues` is, and `assignedIssues` an
# empty connection; each other user answered 0 and two empty connections.
def _user_issue_filter(user, relation: str, filter=None) -> dict:
    own = {relation: {"email": {"eq": user["email"]}}}
    return {"and": [filter, own]} if filter else own


def resolve_user_assigned_issues(user, info, filter=None, **kwargs) -> dict:
    return _issue_page(info, filter=_user_issue_filter(user, "assignee", filter), **kwargs)


def resolve_user_created_issues(user, info, filter=None, **kwargs) -> dict:
    return _issue_page(info, filter=_user_issue_filter(user, "creator", filter), **kwargs)


def resolve_user_created_issue_count(user, info) -> int:
    """What ``createdIssues`` pages through with no argument, counted once per user per request."""
    ctx = _ctx(info)
    counts = ctx.setdefault("_created_issue_counts", {})
    email = user["email"]
    if email not in counts:
        prefilter = compile_issue_filter(
            ctx["conn"], _user_issue_filter(user, "creator"), _team_keys(info)
        )
        counts[email] = store.count_linear_issues(
            ctx["conn"], visible_ids=ctx["visible_ids"], prefilter=prefilter
        )
    return counts[email]


def _search_arguments(
    info,
    *,
    term,
    teamId=None,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    **_ignored,
):
    """The compiled filter of ``searchIssues``, or the refusal of its arguments."""
    if not term:
        raise argument_validation_error()
    if teamId is not None and not TEAM_UUID.fullmatch(teamId):
        raise argument_validation_error()
    _slice(first, after, last, before)
    return _compile_issue_filter(info, filter)


def resolve_search_issues(
    _root,
    info,
    term,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    includeArchived=False,
    includeComments=None,
    teamId=None,
    **_ignored,
) -> dict:
    """``searchIssues``. api.linear.app answered `Argument Validation Error` for an empty ``term``
    and for a ``teamId`` that is not a UUID (a team key included), an empty page for an unknown
    UUID, and with ``includeComments`` absent matched a word found only in a comment, as with
    ``true``, where ``false`` did not (measured 2026-10-22). ``orderBy`` replaces the relevance
    order with the newest first. A term holding a lone surrogate is
    :func:`_search_backend_failed`, checked after :func:`_search_arguments`."""
    ctx = _ctx(info)
    conn = ctx["conn"]
    prefilter = _search_arguments(
        info,
        term=term,
        teamId=teamId,
        first=first,
        after=after,
        last=last,
        before=before,
        filter=filter,
    )
    team = None
    if teamId is not None:
        team = store.linear_team_by_served_id(conn, teamId.lower()) or "\x00none"
    if node_utf8.holds_a_lone_surrogate(term):
        raise _search_backend_failed()
    hits, total = store.search_linear_issues(
        conn,
        term,
        visible_ids=ctx["visible_ids"],
        team=team,
        prefilter=prefilter,
        include_comments=includeComments is not False,
        archived=includeArchived,
        order_by=orderBy,
    )
    page = _list_page(hits, first, after, last, before)
    page["nodes"] = [
        {
            **_issue(store.linear_by_id(conn, issue_id), info),
            "metadata": {"context": {}, "score": score},
        }
        for issue_id, score in page["nodes"]
    ]
    # What every search measured answered, `databaseVersion` aside: that is the workspace's own
    # sync counter, which a corpus does not have.
    page["archivePayload"] = {
        "archive": "[]",
        "totalCount": 0.0,
        "databaseVersion": 0.0,
        "includesDependencies": [],
    }
    page["totalCount"] = float(total)
    return page


def resolve_documents(_root, info, first=None, after=None, last=None, before=None, **_ignored):
    """Always empty: a corpus carries no Linear documents. A workspace without any answered this
    page, its cursors null (measured 2026-10-22)."""
    return _list_page([], first, after, last, before)


def _search_backend_failed() -> GraphQLError:
    """Linear's error for a ``searchIssues`` term holding a lone surrogate. On 2026-10-27 (UTC)
    api.linear.app answered ``a\\ud800b`` and ``a\\udc00b`` so, and ``a\\ufffdb`` with a page of
    issues; beside such a term, a ``teamId`` or filter ``id`` that is not a UUID, a ``first`` of 0,
    ``first`` with ``last`` and an ``after`` that is no cursor were each
    `Argument Validation Error`."""
    return GraphQLError(
        "Failed to query search backend",
        extensions={
            "type": "internal error",
            "code": "EXTERNAL_SERVICE_ERROR",
            "statusCode": 500,
            "userError": False,
        },
    )


def _not_found(entity: str) -> GraphQLError:
    """Linear's error for a by-id root given an id it holds no ``entity`` for, as api.linear.app
    answered each of ``issue``, ``team``, ``user``, ``workflowState``, ``project``, ``issueLabel``,
    ``cycle``, ``release``, ``issueRelation`` and ``teamMembership`` with an unknown UUID and with
    ``nope`` on 2026-10-25 (UTC). ``attachment`` answered in words of its own (``_ATTACHMENT``)."""
    return _input_error(f"Entity not found: {entity}", f"Could not find referenced {entity}.")


def _input_error(message: str, presentable: str) -> GraphQLError:
    return GraphQLError(
        message,
        extensions={
            "type": "invalid input",
            "code": "INPUT_ERROR",
            "statusCode": 400,
            "userError": True,
            "userPresentableMessage": presentable,
        },
    )


def resolve_issue(_root, info, id):
    """``issue(id:)`` takes a UUID or a human identifier, as the real API does. Linear declares
    this non-null, so a miss is an error rather than a null — the same thing the real API does
    ("Entity not found")."""
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    row = store.linear_by_id(conn, as_served_id(str(id)), visible_ids=visible)
    if row is None:
        row = store.linear_issue_by_identifier(conn, str(id), visible_ids=visible)
    if row is None:
        raise _not_found("Issue")
    return _issue(row, info)


# An identifier in a branch name, as `resolve_issue_vcs_branch_search` reads one. The classes are
# spelled out because `\b` and `\d` count letters and digits past ASCII.
_BRANCH_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+-[1-9][0-9]*(?![A-Za-z0-9]|[.][0-9])")


def resolve_issue_vcs_branch_search(_root, info, branchName):
    """The first identifier in ``branchName`` that names an issue answers with that issue, and one
    that names none is passed over; with none left the answer is null. An identifier is a team's
    key in either case, a hyphen and a number with no leading zero. An ASCII letter or digit right
    before the key or right after the number makes it something else, and so does a ``.`` and a
    digit after the number. The words of an issue's own ``branchName`` without its identifier
    answer null (api.linear.app, 2026-12-15).

    Each identifier is looked up as ``issue(id:)`` looks one up, so an issue the caller may not
    read is passed over like one that is not there."""
    ctx = _ctx(info)
    for match in _BRANCH_IDENTIFIER.finditer(branchName):
        row = store.linear_issue_by_identifier(
            ctx["conn"], match.group(), visible_ids=ctx["visible_ids"]
        )
        if row is not None:
            return _issue(row, info)
    return None


def resolve_team(_root, info, id):
    """``team(id:)`` takes a team UUID, its key (``ENG``), or -- a Backlot-only affordance, not a
    real spelling, kept because it costs nothing (see the schema comment on ``linear_teams``) --
    the container's own raw name. Tried in that FIXED order: served UUID, then served key, then
    raw name.

    The UUID leg is unique-indexed, so a match there can never be ambiguous, and it is checked
    first so nothing else can shadow it (pinned by
    test_linear_team_uuid_wins_a_raw_name_collision). A key two containers reduce to breaks ITS OWN
    tie by team-name order (see ``store.linear_team_by_served_key``).

    KEY BEFORE RAW NAME is a fixed priority, not an accident of iteration order: when one team's
    key spells identically to a DIFFERENT team's raw name, the real Linear spelling has to win,
    because the raw name is a Backlot-only affordance
    (test_linear_team_key_precedes_the_raw_name_affordance pins it).

    Scoped the same way ``teams`` is: a team the caller can see no issue in is not a team they can
    see. Without this the two roots contradict each other — ``teams`` would omit the team while
    ``team(id: "BLA")`` confirmed its existence and name."""
    ctx = _ctx(info)
    conn = ctx["conn"]
    sid = str(id)
    container = store.linear_team_by_served_id(conn, as_served_id(sid))
    if container is None:
        container = store.linear_team_by_served_key(conn, sid)
    if container is None:
        row = store.get_container(conn, "linear", sid)
        container = row["name"] if row else None
    if (
        container is not None
        and ctx["visible_ids"] is not None
        and not store.linear_team_has_visible(conn, container, ctx["visible_ids"])
    ):
        container = None
    if container is None:
        raise _not_found("Team")
    return _team(container, info)


def _visible_teams(info) -> list[str]:
    """The teams the caller can see, read once per request.

    A team the caller can see no issue in is not a team they can see — same rule the Slack router
    applies to channels, and it keeps `teams` consistent with what `team.issues` returns. An EXISTS
    probe per team, NOT the grouped count: `issueCount` is a bound field that only runs when
    selected, and computing every team's total just to test visibility cost 22ms of ACL-filtered
    scan of a large corpus for a question `LIMIT 1` answers."""
    ctx = _ctx(info)
    names = ctx.get("_visible_teams")
    if names is None:
        names = [
            r["name"]
            for r in store.list_containers(ctx["conn"], "linear")
            if ctx["visible_ids"] is None
            or store.linear_team_has_visible(ctx["conn"], r["name"], ctx["visible_ids"])
        ]
        ctx["_visible_teams"] = names
    return names


def resolve_teams(
    _root, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    offset, limit = _slice(first, after, last, before)
    names = [n for n in _visible_teams(info) if _match_team(n, filter, info)]
    offset = _from_end(offset, limit, len(names))
    page = names[offset : offset + limit]
    return _connection(
        [_team(n, info) for n in page],
        offset,
        offset + limit < len(names),
        backward=last is not None,
    )


def resolve_comments(
    _root, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    offset, limit = _slice(first, after, last, before)
    prefilter = compile_comment_filter(conn, filter)
    if offset is None:
        offset = _from_end(
            None,
            limit,
            store.count_linear_comments(conn, visible_ids=visible, prefilter=prefilter),
        )
    rows = store.list_linear_comments(
        conn, visible_ids=visible, limit=limit + 1, offset=offset, prefilter=prefilter
    )
    rows, has_next = _page(rows, limit)
    return _connection(
        [_comment(r, info) for r in rows], offset, has_next, backward=last is not None
    )


def _ordered_users(users: list[dict], order_by) -> list[dict]:
    """``users`` in the order ``issues`` takes, as ``store.LINEAR_DEFAULT_ORDER_BY`` records, over
    the timestamps :func:`_user` serves, since it derives them from the address rather than a
    stored column."""
    users.sort(key=lambda user: user[order_by or store.LINEAR_DEFAULT_ORDER_BY], reverse=True)
    return users


def _sorted_users(users: list[dict], sort) -> list[dict]:
    """``users(sort:)`` — Linear's ``UserSortInput``, of which Backlot declares ``name``
    (``UserNameSort``: ``order`` and ``nulls``, the latter defaulting to ``last`` exactly as the
    vendor's input does). Evaluated, not accepted-and-ignored: an ignored sort answers a client
    asking for Z→A with A→Z, which is a wrong result rather than an error. Sorts the SERVED
    ``name`` — the value the client reads back — which ``_user`` always derives, so ``nulls`` is
    accepted and has nothing to place. The keys are applied last-to-first over a stable sort, so
    the first entry is the primary key. Codepoint order, which is the order Linear answered for
    ``["Linear", "nuri", "김해준"]`` (measured 2026-09-03)."""
    for entry in reversed(sort or []):
        for key, opts in (entry or {}).items():
            if key != "name":
                raise GraphQLError(f"unsupported user sort key {key!r}")
            users.sort(key=lambda u: u["name"], reverse=(opts or {}).get("order") == "Descending")
    return users


def resolve_users(
    _root,
    info,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    sort=None,
    **_ignored,
) -> dict:
    rows = store.list_users(_ctx(info)["conn"])
    return _user_page(rows, info, first, after, last, before, filter, orderBy, sort)


def _user_arguments(
    _info, *, first=None, after=None, last=None, before=None, orderBy=None, sort=None, **_ignored
) -> None:
    """Raise the refusal of a user connection's page and order arguments, if any."""
    _slice(first, after, last, before)
    _reject_sort_with_order_by(sort, orderBy)


def _user_page(rows, info, first, after, last, before, filter, order_by, sort) -> dict:
    """A ``UserConnection`` page over principal rows: ``users`` and ``Team.members`` take the same
    arguments and read them the same way."""
    _user_arguments(
        info, first=first, after=after, last=last, before=before, orderBy=order_by, sort=sort
    )
    users = [
        _user(r["email"], r["display_name"], info)
        for r in rows
        if _match_user(r, filter, _ctx(info).get("caller_email"))
    ]
    users = _sorted_users(users, sort) if sort else _ordered_users(users, order_by)
    return _list_page(users, first, after, last, before)


# --- by-id roots for the SDK's lazy relation accessors ------------------------------------
# `await issue.state` does NOT read the state off the issue the SDK already has — it fires
# `workflowState(id:)`. Each id is a one-way hash of a name, so each root reads `linear_entities`.
# All five are declared non-null in Linear, so a miss is an "Entity not found" error, matching the
# real API.
#
# THE TABLE IS NOT ACL-SCOPED, so the lookup alone is not enough. It is an unfiltered DISTINCT
# over every issue, and these entities have no table of their own — a project, cycle, workflow
# state, label or assignee exists only as a COLUMN VALUE on some issue. Resolving one without a
# visibility check would hand a caller field values off a row they are denied: the name of a
# project that appears on one hidden issue, or the identity of its assignee (who may not even
# appear in the `users` directory that caller sees). Worse, the ids are pure functions of the
# name in an open-source repo, so they are computable offline and the roots become an ENUMERABLE
# oracle, not merely a confirmable one.
#
# So each root probes visibility the way `teams` already does, and a miss raises the SAME
# "Entity not found" as a genuinely absent id — hidden and absent stay indistinguishable.
# This costs the honest caller nothing: `@linear/sdk`'s lazy accessors only fire these for
# entities hanging off an issue it just successfully read, so the probe always finds that issue.


def _by_id(info, kind: str, id_value, entity: str, *, unstored=None):
    """The entity a by-id root names, or a GraphQL "not found" error.

    Two questions, deliberately separate. `linear_entity_by_id` answers "does the corpus hold this
    id" from `linear_entities`. `linear_entity_has_visible` then answers "may THIS caller see it",
    which no lookup can fold in: an entity is a distinct column value with no ACL of its own, so
    visibility is whether an issue carrying it is readable, or for a state or cycle, an issue of its
    team (see ``store._LINEAR_ENTITY_PREDICATES``).

    A hit the caller cannot see answers exactly as a miss does. Without that, the by-id roots are an
    existence oracle: the id is a one-way hash of a name, so anyone can compute it offline, and a
    distinguishable error would confirm the project/label/person exists.

    ``unstored`` names the entities Backlot serves without a row: given the id, it returns the
    value or None.
    """
    ctx = _ctx(info)
    found = store.linear_entity_by_id(ctx["conn"], kind, id_value)
    if found is None and unstored is not None:
        found = unstored(id_value)
    if found is not None and not store.linear_entity_has_visible(
        ctx["conn"], kind, found, visible_ids=ctx["visible_ids"]
    ):
        found = None  # exists in the corpus, but not for this caller — answer as if absent
    if found is None:
        raise _not_found(entity)
    return found


def resolve_user(_root, info, id) -> dict:
    email, display = _by_id(info, "user", as_served_id(str(id)), "User")
    return _user(email, display, info)


def _default_state(info, id_value) -> tuple[str, str] | None:
    """The ``(team, name)`` of the default state an id names, for a team no issue puts in it."""
    for team in _team_groups(info):
        for name, *_ in synth.LINEAR_DEFAULT_STATES:
            if synth.linear_state_id(name, team) == str(id_value):
                return team, name
    return None


def resolve_workflow_state(_root, info, id) -> dict:
    team, name = _by_id(
        info,
        "state",
        as_served_id(str(id)),
        "WorkflowState",
        unstored=lambda v: _default_state(info, v),
    )
    return _state(name, team, info)


def resolve_project(_root, info, id) -> dict:
    return _project(_by_id(info, "project", id, "Project"), info)


def resolve_cycle(_root, info, id) -> dict:
    team, name = _by_id(info, "cycle", id, "Cycle")
    return _cycle(name, team, info)


def resolve_issue_label(_root, info, id) -> dict:
    name = _by_id(info, "label", id, "IssueLabel")
    return _label(name, _label_created(name))


def resolve_release(_root, info, id) -> dict:
    return _release(_by_id(info, "release", id, "Release"), info)


# What api.linear.app answered `attachment(id:)` with for an unknown UUID and for `nope` on
# 2026-10-25 (UTC): its message and presentable text speak of a url either way.
_ATTACHMENT = (
    "Entity not found: Attachment: could not find by url.",
    "Could not find referenced attachment with this url.",
)


def resolve_attachment(_root, info, id) -> dict:
    """Attachments live in their own table, so this resolves by row id and scopes on the parent
    issue rather than through the name-keyed entities the other roots use."""
    ctx = _ctx(info)
    row = store.linear_attachment_by_id(ctx["conn"], str(id), visible_ids=ctx["visible_ids"])
    if row is None:
        raise _input_error(*_ATTACHMENT)
    return _attachment(row, info)


def resolve_issue_relation(_root, info, id) -> dict:
    ctx = _ctx(info)
    row = store.linear_relation_by_id(ctx["conn"], str(id), visible_ids=ctx["visible_ids"])
    if row is None:
        raise _not_found("IssueRelation")
    return _relation(row, info)


def resolve_viewer(_root, info) -> dict:
    """The authenticated identity. The admin/service token is not a person in the corpus, so it
    reports as an app user — true, and it keeps the non-null contract."""
    ctx = _ctx(info)
    email = ctx.get("caller_email")
    if not email:
        who = _user("service@" + _org_domain(info), "Service Account", info)
        who["app"] = True
        who["admin"] = True
        return who
    row = store.get_user(ctx["conn"], email)
    return _user(email, row["display_name"] if row else None, info)


# --- team membership ---------------------------------------------------------------------
# A team's members are the people in its ACL group: the group its issues are granted to, which a
# roster's department or `groups:` entry fills. Measured against api.linear.app on 2026-10-20 and
# 2026-10-22: a member is answered a `TeamMembership` with `owner: false`, `archivedAt: null` and
# `createdAt == updatedAt`, and the same membership by id from `teamMembership(id:)`, another
# member's included; a team the viewer is not in answers `viewerMembership: null`,
# `viewerCanJoin: true`, `viewerCanLeave: false` and lists neither the viewer in `members` nor its
# old membership by id ("Entity not found: TeamMembership", a message that carries no id). Being
# assigned one of a team's issues made the assignee no member of it. `Team.memberships`,
# `User.teamMemberships` and `Query.teamMemberships` listed the same memberships newest first, and
# an app user in no team answered empty `teamMemberships` and `teams`.

# The shape of a UUID, any version. `Team.membership(userId:)` answered null for an unknown one and
# "Internal server error" for anything else (measured 2026-10-22).
_ANY_UUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _team_groups(info) -> dict[str, str | None]:
    """team -> the ACL group that owns it, read once per request."""
    ctx = _ctx(info)
    groups = ctx.get("_team_groups")
    if groups is None:
        groups = {r["name"]: r["group_id"] for r in store.list_containers(ctx["conn"], "linear")}
        ctx["_team_groups"] = groups
    return groups


def _team_member_rows(container: str, info) -> list:
    """The principal rows of a team's members, read once per team per request."""
    ctx = _ctx(info)
    cache = ctx.setdefault("_team_member_rows", {})
    if container not in cache:
        group = _team_groups(info).get(container)
        cache[container] = store.group_members(ctx["conn"], group) if group else []
    return cache[container]


def _user_teams(email: str | None, info) -> list[str]:
    """The teams the caller sees that ``email`` is a member of, in the order ``teams`` lists
    them."""
    if not email:
        return []
    ctx = _ctx(info)
    cache = ctx.setdefault("_user_teams", {})
    if email not in cache:
        mine = set(store.user_group_ids(ctx["conn"], email))
        groups = _team_groups(info)
        cache[email] = [t for t in _visible_teams(info) if groups.get(t) in mine]
    return cache[email]


def _member_teams(info) -> list[str]:
    """The caller's teams. The admin token is no person, so it is in none."""
    return _user_teams(_ctx(info).get("caller_email"), info)


def _membership(container: str, user: dict, info) -> dict:
    """``user``'s ``TeamMembership`` in one team.

    A membership cannot predate its team or its user, so it is created at the later of the two, the
    earliest it can be: one member's was created with both in the same instant, another's 64 seconds
    after its user. Linear describes ``sortOrder`` as "The sort order of this team in the user's
    personal team list", so a team's is its position in the user's list of teams; the two
    memberships measured answered 41 and 0."""
    team = _team(container, info)
    created = max(team["createdAt"], user["createdAt"])
    return {
        "id": synth.linear_team_membership_id(container, user["id"]),
        "createdAt": created,
        "updatedAt": created,
        "archivedAt": None,
        "owner": False,
        "sortOrder": float(_user_teams(user["email"], info).index(container)),
        "user": user,
        "team": team,
    }


def _team_memberships(container: str, info) -> list[dict]:
    rows = _team_member_rows(container, info)
    return [_membership(container, _user(r["email"], r["display_name"], info), info) for r in rows]


def _memberships_page(memberships: list[dict], first, after, last, before) -> dict:
    nodes = _newest_first(memberships, lambda m: (m["createdAt"], m["id"]))
    return _list_page(nodes, first, after, last, before)


def resolve_team_viewer_membership(team, info) -> dict | None:
    if team["_container"] not in _member_teams(info):
        return None
    return _membership(team["_container"], resolve_viewer(None, info), info)


def resolve_team_viewer_can_join(team, info) -> bool:
    """``true`` for a team the viewer is not in, as a public team answered an admin who had left it
    (measured 2026-10-22); every served team is public."""
    return team["_container"] not in _member_teams(info)


def resolve_team_viewer_can_leave(team, info) -> bool:
    """Linear's own description: false when "leaving would leave the viewer without an active
    team". A member of one team answered false, a member of two true for each, and a non-member
    false (measured 2026-10-22)."""
    teams = _member_teams(info)
    return team["_container"] in teams and len(teams) > 1


def resolve_team_membership(_root, info, id) -> dict:
    """Anyone's membership in a team the caller sees. Each candidate's id is hashed before any
    membership is built, so a lookup costs one hash per member."""
    for container in _visible_teams(info):
        for row in _team_member_rows(container, info):
            user_id = synth.linear_user_id(row["email"])
            if synth.linear_team_membership_id(container, user_id) == str(id).lower():
                user = _user(row["email"], row["display_name"], info)
                return _membership(container, user, info)
    raise _not_found("TeamMembership")


def resolve_team_membership_of(team, info, userId) -> dict | None:
    """``Team.membership(userId:)``: null for someone who is not a member."""
    if not _ANY_UUID.match(str(userId)):
        raise GraphQLError(
            "Internal server error",
            extensions={
                "code": "INTERNAL_SERVER_ERROR",
                "type": "internal error",
                "userError": False,
            },
        )
    container = team["_container"]
    for row in _team_member_rows(container, info):
        if synth.linear_user_id(row["email"]) == str(userId).lower():
            return _membership(container, _user(row["email"], row["display_name"], info), info)
    return None


def resolve_team_memberships(
    team, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    return _memberships_page(
        _team_memberships(team["_container"], info), first, after, last, before
    )


def resolve_team_memberships_root(
    _root, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    """``Query.teamMemberships``: every membership in the teams the caller sees."""
    memberships = [m for t in _visible_teams(info) for m in _team_memberships(t, info)]
    return _memberships_page(memberships, first, after, last, before)


def resolve_user_team_memberships(
    user, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    memberships = [_membership(t, user, info) for t in _user_teams(user["email"], info)]
    return _memberships_page(memberships, first, after, last, before)


def resolve_user_teams(
    user, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    """A user's teams, in the order ``teams`` lists them."""
    teams = [t for t in _user_teams(user["email"], info) if _match_team(t, filter, info)]
    return _list_page([_team(t, info) for t in teams], first, after, last, before)


def resolve_team_members(
    team,
    info,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    sort=None,
    **_ignored,
) -> dict:
    rows = _team_member_rows(team["_container"], info)
    return _user_page(rows, info, first, after, last, before, filter, orderBy, sort)


# --- a team's states, labels, projects and cycles -------------------------------------------


def resolve_team_states(
    team, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    container = team["_container"]
    nodes = [_state(name, container, info) for name in _state_positions(container, info)]
    nodes = [n for n in nodes if _match_fields(filter, {"name": n["name"], "type": n["type"]})]
    nodes = _newest_first(nodes, lambda n: (n["createdAt"], n["id"]))
    return _list_page(nodes, first, after, last, before)


def _label_created(name: str) -> str:
    return synth.rfc3339(synth.epoch("linear-label:" + name))


def resolve_team_labels(
    _team, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    ctx = _ctx(info)
    names = [
        n
        for n in store.linear_visible_labels(ctx["conn"], visible_ids=ctx["visible_ids"])
        if _match_label({"name": n}, filter)
    ]
    names = _newest_first(names, lambda n: (_label_created(n), synth.linear_label_id(n)))
    page = _list_page(names, first, after, last, before)
    page["nodes"] = [_label(n, _label_created(n)) for n in page["nodes"]]
    return page


def resolve_team_projects(
    team, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    ctx = _ctx(info)
    names = store.linear_team_projects(
        ctx["conn"], team["_container"], visible_ids=ctx["visible_ids"]
    )
    names = _newest_first(
        names, lambda n: (synth.epoch("linear-project:" + n), synth.linear_project_id(n))
    )
    page = _list_page(names, first, after, last, before)
    page["nodes"] = [_project(n, info) for n in page["nodes"]]
    return page


def _team_cycle_names(container: str, info) -> list[str]:
    ctx = _ctx(info)
    cache = ctx.setdefault("_team_cycle_names", {})
    if container not in cache:
        cache[container] = store.linear_team_entity_names(ctx["conn"], "cycle", container)
    return cache[container]


def resolve_team_cycles_enabled(team, info) -> bool:
    """Whether the team has cycles: a real team answered `cyclesEnabled: true` beside the cycles
    turning them on created, and `false` beside none once they were off (measured 2026-10-22)."""
    return bool(_team_cycle_names(team["_container"], info))


def resolve_team_cycles(
    team, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    container = team["_container"]
    names = _team_cycle_names(container, info)
    names = _newest_first(
        names,
        lambda n: (synth.epoch("linear-cycle:" + n), synth.linear_cycle_id(n, container)),
    )
    page = _list_page(names, first, after, last, before)
    page["nodes"] = [_cycle(n, container, info) for n in page["nodes"]]
    return page


# --- relation fields that take arguments ------------------------------------------------


def resolve_team_issues(team, info, **kwargs) -> dict:
    return _issue_page(info, team=team["_container"], **kwargs)


def resolve_issue_comments(
    issue, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    offset, limit = _slice(first, after, last, before)
    issue_id = issue["_row"]["id"]
    prefilter = compile_comment_filter(conn, filter)
    if offset is None:
        offset = _from_end(
            None,
            limit,
            store.count_linear_comments(
                conn, issue_id=issue_id, visible_ids=visible, prefilter=prefilter
            ),
        )
    rows = store.list_linear_comments(
        conn,
        issue_id=issue_id,
        visible_ids=visible,
        limit=limit + 1,
        offset=offset,
        prefilter=prefilter,
    )
    rows, has_next = _page(rows, limit)
    return _connection(
        [_comment(r, info) for r in rows], offset, has_next, backward=last is not None
    )


def resolve_issue_parent(issue, info):
    """``Issue.parent`` — read off the ``parent_id`` resolved at import, ACL-scoped, so a
    parent the caller cannot read is null rather than a way to confirm it exists.

    Reads the SAME column ``Issue.children`` does, which is the entire point of resolving the key
    once at import: the two directions are exact inverses because they consult one value, not
    because two independent lookups happen to agree. A primary-key lookup, not an identifier one:
    `@linear/sdk`'s Issue fragment selects ``parent { id }`` on every node, so a page would
    otherwise do one indexed-identifier search per row. Bound rather than precomputed in
    :func:`_issue`, so a page pays nothing unless ``parent`` is selected."""
    parent_id = issue["_row"]["parent_id"]
    if not parent_id:
        return None
    ctx = _ctx(info)
    row = store.get_document(ctx["conn"], "linear", parent_id, visible_ids=ctx["visible_ids"])
    return _issue(row, info) if row is not None else None


def resolve_issue_children(
    issue,
    info,
    first=None,
    after=None,
    last=None,
    before=None,
    filter=None,
    orderBy=None,
    **_ignored,
) -> dict:
    """``Issue.children`` — the exact inverse of ``Issue.parent``, read off the ``parent_id``
    resolved at import. Not a join on ``identifier``: keys repeat, so that would attach one
    issue's children to every issue sharing its key. Newest first by ``orderBy``, as
    ``store.linear_children`` records."""
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    offset, limit = _slice(first, after, last, before)
    issue_id = issue["_row"]["id"]
    prefilter = _compile_issue_filter(info, filter)
    if offset is None:
        offset = _from_end(
            None,
            limit,
            len(
                store.linear_children(
                    conn,
                    issue_id,
                    visible_ids=visible,
                    limit=PAGE_MAX,
                    prefilter=prefilter,
                    order_by=orderBy,
                )
            ),
        )
    rows = store.linear_children(
        conn,
        issue_id,
        visible_ids=visible,
        limit=limit + 1,
        offset=offset,
        prefilter=prefilter,
        order_by=orderBy,
    )
    rows, has_next = _page(rows, limit)
    return _connection([_issue(r, info) for r in rows], offset, has_next, backward=last is not None)


def _relations_page(issue, info, *, inverse, first, after, last, before) -> dict:
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    offset, limit = _slice(first, after, last, before)
    issue_id = issue["_row"]["id"]
    if offset is None:
        offset = _from_end(
            None,
            limit,
            len(
                store.linear_relations(
                    conn, issue_id, inverse=inverse, visible_ids=visible, limit=PAGE_MAX
                )
            ),
        )
    rows = store.linear_relations(
        conn, issue_id, inverse=inverse, visible_ids=visible, limit=limit + 1, offset=offset
    )
    rows, has_next = _page(rows, limit)
    return _connection(
        [_relation(r, info) for r in rows],
        offset,
        has_next,
        backward=last is not None,
    )


def resolve_issue_relations(
    issue, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    return _relations_page(
        issue, info, inverse=False, first=first, after=after, last=last, before=before
    )


def resolve_issue_inverse_relations(
    issue, info, first=None, after=None, last=None, before=None, **_ignored
) -> dict:
    return _relations_page(
        issue, info, inverse=True, first=first, after=after, last=last, before=before
    )


def resolve_relation_issue(relation, info) -> dict:
    return _issue_by_id(info, relation["_from"])


def resolve_relation_related_issue(relation, info) -> dict:
    return _issue_by_id(info, relation["_to"])


def _issue_by_id(info, issue_id):
    """Both ends of a relation are declared non-null, and `linear_relations` already ACL-filtered
    on the far end — so this only re-reads the row, and a miss means the ACL changed under us."""
    ctx = _ctx(info)
    row = store.get_document(ctx["conn"], "linear", issue_id, visible_ids=ctx["visible_ids"])
    if row is None:
        raise _not_found("Issue")
    return _issue(row, info)


def resolve_issue_attachments(
    issue, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    """No ``url`` argument: Linear's ``Issue.attachments`` takes none (measured 2026-09-03 — the
    real API answers `Unknown argument "url" on field "Issue.attachments"`). A client narrows by
    url through ``filter: {url: {eq: …}}``, which ``_match_attachment`` evaluates."""
    ctx = _ctx(info)
    conn, visible = ctx["conn"], ctx["visible_ids"]
    offset, limit = _slice(first, after, last, before)
    issue_id = issue["_row"]["id"]
    nodes = [
        _attachment(r, info)
        for r in store.linear_attachments(conn, issue_id, visible_ids=visible, limit=PAGE_MAX)
    ]
    nodes = [n for n in nodes if _match_attachment(n, filter)]
    offset = _from_end(offset, limit, len(nodes))
    return _connection(
        nodes[offset : offset + limit],
        offset,
        offset + limit < len(nodes),
        backward=last is not None,
    )


def resolve_attachment_issue(attachment, info) -> dict:
    return _issue_by_id(info, attachment["_issue_id"])


def resolve_issue_releases(
    issue, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    """An issue names at most one release in the corpus, but Linear models it as a connection."""
    offset, limit = _slice(first, after, last, before)
    rel = _release(issue["_row"]["release"], info)
    nodes = [n for n in ([rel] if rel else []) if _match_release(n, filter)]
    offset = _from_end(offset, limit, len(nodes))
    return _connection(
        nodes[offset : offset + limit],
        offset,
        offset + limit < len(nodes),
        backward=last is not None,
    )


def resolve_issue_labels(
    issue, info, first=None, after=None, last=None, before=None, filter=None, **_ignored
) -> dict:
    """Labels are a JSON column on the issue, so the whole set is already in hand; the page is a
    slice of it rather than another query."""
    offset, limit = _slice(first, after, last, before)
    nodes = [n for n in _label_nodes(issue["_row"]) if _match_label(n, filter)]
    offset = _from_end(offset, limit, len(nodes))
    return _connection(
        nodes[offset : offset + limit],
        offset,
        offset + limit < len(nodes),
        backward=last is not None,
    )


RESOLVERS = {
    "Query": {
        "issue": resolve_issue,
        "issueVcsBranchSearch": resolve_issue_vcs_branch_search,
        "issues": resolve_issues,
        "team": resolve_team,
        "teams": resolve_teams,
        "comments": resolve_comments,
        "users": resolve_users,
        "searchIssues": resolve_search_issues,
        "documents": resolve_documents,
        "viewer": resolve_viewer,
        "user": resolve_user,
        "workflowState": resolve_workflow_state,
        "project": resolve_project,
        "issueLabel": resolve_issue_label,
        "cycle": resolve_cycle,
        "release": resolve_release,
        "attachment": resolve_attachment,
        "issueRelation": resolve_issue_relation,
        "teamMembership": resolve_team_membership,
        "teamMemberships": resolve_team_memberships_root,
    },
    "Team": {
        "issues": resolve_team_issues,
        "issueCount": resolve_team_issue_count,
        "viewerMembership": resolve_team_viewer_membership,
        "viewerCanJoin": resolve_team_viewer_can_join,
        "cyclesEnabled": resolve_team_cycles_enabled,
        "viewerCanLeave": resolve_team_viewer_can_leave,
        "members": resolve_team_members,
        "membership": resolve_team_membership_of,
        "memberships": resolve_team_memberships,
        "states": resolve_team_states,
        "labels": resolve_team_labels,
        "projects": resolve_team_projects,
        "cycles": resolve_team_cycles,
    },
    "Issue": {
        "comments": resolve_issue_comments,
        "labels": resolve_issue_labels,
        "parent": resolve_issue_parent,
        "children": resolve_issue_children,
        "relations": resolve_issue_relations,
        "inverseRelations": resolve_issue_inverse_relations,
        "attachments": resolve_issue_attachments,
        "releases": resolve_issue_releases,
    },
    "User": {
        "assignedIssues": resolve_user_assigned_issues,
        "createdIssues": resolve_user_created_issues,
        "createdIssueCount": resolve_user_created_issue_count,
        "teamMemberships": resolve_user_team_memberships,
        "teams": resolve_user_teams,
    },
    "IssueRelation": {
        "issue": resolve_relation_issue,
        "relatedIssue": resolve_relation_related_issue,
    },
    "Attachment": {"issue": resolve_attachment_issue},
}
# A search result is an issue with `metadata` beside it, so it resolves its relations as one.
RESOLVERS["IssueSearchResult"] = RESOLVERS["Issue"]


# Linear's other root types: its introspection named a mutation and a subscription type on
# 2026-10-25 (UTC), and Backlot serves no field of either.
ROOTS = ("Mutation", "Subscription")

# The root fields whose arguments Linear refuses before it looks anything up, which the engine
# checks ahead of the run. api.linear.app answered `first` with `last` at a later `issues`,
# `teams`, `comments`, `users`, `documents` and `teamMemberships`, `sort` beside `orderBy` at a
# later `issues` and `users`, a filter id that is not a UUID at a later `issues` and
# `searchIssues`, and an empty `term` and a `teamId` that is not a UUID at a later `searchIssues`,
# ahead of an earlier `issue` or `team` it does not hold, on 2026-11-06 (UTC).
CHECKS = {
    "issues": _issue_arguments,
    "searchIssues": _search_arguments,
    "users": _user_arguments,
    "comments": _page_arguments,
    "teams": _page_arguments,
    "documents": _page_arguments,
    "teamMemberships": _page_arguments,
}


def build_engine():
    """The Linear engine, over the SDL beside this module. ``SCALARS`` binds Linear's date-operand
    grammar onto ``DateTimeOrDuration`` / ``TimelessDateOrDuration``, so a malformed filter value is
    a validation error (a 400) exactly where the real API makes it one."""
    from backlot.graphql import engine

    return engine.from_sdl(__file__, "linear", RESOLVERS, SCALARS, ROOTS, CHECKS)


__all__ = ["RESOLVERS", "build_engine", "PAGE_DEFAULT", "PAGE_MAX"]
