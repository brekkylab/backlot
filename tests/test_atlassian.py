"""Atlassian: Jira issues/JQL and Confluence content/CQL — one router, one file.

One file per router, so a source's shape assertions live in one place whether they go over HTTP
or call the response builder directly.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx
import pytest
import yaml
from starlette.requests import Request

from backlot import store, synth
from backlot.errors import atlassian as errors_atlassian
from backlot.routers import atlassian as routers_atlassian
from tests._helpers import (
    bare_request,
    client_for,
    corpus_client,
    crawl_confluence,
    crawl_jira,
    db_count,
    sent_as,
    served_id,
    tiny_corpus,
    tok,
)


def _failures(check, rows, *fixtures) -> dict[str, str]:
    """Each of ``rows`` that ``check`` fails on beside ``fixtures``, named by its place and its
    ``pytest.param`` id or its values, with the assertion: empty when every row holds."""
    failures = {}
    for index, row in enumerate(rows):
        values = getattr(row, "values", row)
        try:
            check(*fixtures, *values)
        except AssertionError as error:
            failures[f"{index}: {getattr(row, 'id', None) or repr(values)[:200]}"] = str(error)
    return failures


def test_admin_jira_crawls_all(client, admin_h, ro_conn):
    assert len(crawl_jira(client, admin_h)) == db_count(ro_conn, "jira")


def test_admin_confluence_crawls_all(client, admin_h, ro_conn):
    assert len(crawl_confluence(client, admin_h)) == db_count(ro_conn, "confluence")


def _basic(raw: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(raw.encode()).decode()}


FAILED_PAIR = _basic("nobody@example.com:wrongtoken")

# Measured against ecosystem.atlassian.net (a site with public projects) and a site with none on
# 2026-09-04, with `nobody@example.com:wrongtoken`, with an empty password, with a value that is not
# base64, with an unknown scheme, and with no Authorization header at all. Every shape below
# answered the same on both sites.
UNRESOLVABLE = [
    pytest.param(FAILED_PAIR, id="failed-pair"),
    pytest.param({}, id="no-credential"),
    pytest.param({"Authorization": "Bogus xyz"}, id="unknown-scheme"),
]


@pytest.mark.parametrize("headers", UNRESOLVABLE)
def test_jira_processes_a_credential_it_cannot_resolve_as_anonymous(client, admin_h, headers):
    """Real Jira does not refuse an unresolvable credential on these routes — it drops the caller
    to anonymous and answers the request. `project/search` is 200 with the projects an anonymous
    caller may see, a bounded `search/jql` is 200 with that query's anonymous view, and an issue
    is Jira's own 404. No document in a Backlot corpus is granted to a principal outside the org,
    so anonymous reaches none of them and each listing comes back empty. `serverInfo` is 200 with
    the signed-in body less `serverTime`, on v2 and v3 (see `jira_server_info`)."""
    projects = client.get("/atlassian/rest/api/3/project/search", headers=headers)
    assert projects.status_code == 200 and projects.json()["values"] == []
    found = client.get(
        "/atlassian/rest/api/3/search/jql", headers=headers, params={"jql": "project = payments"}
    )
    assert found.status_code == 200 and found.json()["issues"] == []
    issue = client.get("/atlassian/rest/api/3/issue/ABC-1", headers=headers)
    assert issue.status_code == 404
    # Jira's own envelope, two members and no more (`errors.atlassian.http_body`)
    assert issue.json() == {
        "errorMessages": ["Issue does not exist or you do not have permission to see it."],
        "errors": {},
    }
    for ver in ("2", "3"):
        info = client.get(f"/atlassian/rest/api/{ver}/serverInfo", headers=headers)
        signed = client.get(f"/atlassian/rest/api/{ver}/serverInfo", headers=admin_h).json()
        assert info.status_code == 200
        assert list(info.json().items()) == [(k, v) for k, v in signed.items() if k != "serverTime"]
    # `issueLinkType` lists none and finds none by id, measured with each of the three on `/2` and
    # `/3` (see `jira_link_types` and `jira_link_type`)
    for ver in ("2", "3"):
        listed = client.get(f"/atlassian/rest/api/{ver}/issueLinkType", headers=headers)
        assert (listed.status_code, listed.json()) == (200, {"issueLinkTypes": []})
        one = client.get(f"/atlassian/rest/api/{ver}/issueLinkType/10003", headers=headers)
        assert (one.status_code, one.json()) == (
            404,
            {
                "errorMessages": [
                    "No issue link type with id '10003' found or you do not have permission to "
                    "view it."
                ],
                "errors": {},
            },
        )


def test_jira_serves_its_field_metadata_to_an_anonymous_caller(client):
    """`field` answers 200 to a failed pair on the real sites: it is not behind the credential."""
    assert client.get("/atlassian/rest/api/3/field", headers=FAILED_PAIR).status_code == 200


#: The 29 system fields a Jira Cloud site lists beside the first 15 entries of `_JIRA_FIELDS`, by
#: id: the `name`, `navigable` and `searchable` real answered, and the `schema` without its `system`
#: member (the id), or `None` where real's entry has no `schema`. The comment above them in
#: `_JIRA_FIELDS` records the measurement.
_MEASURED_OTHER_SYSTEM_FIELDS = {
    "aggregateprogress": ("Σ Progress", True, False, {"type": "progress"}),
    "aggregatetimeestimate": ("Σ Remaining Estimate", True, False, {"type": "number"}),
    "aggregatetimeoriginalestimate": ("Σ Original Estimate", True, False, {"type": "number"}),
    "aggregatetimespent": ("Σ Time Spent", True, False, {"type": "number"}),
    "attachment": ("Attachment", False, True, {"type": "array", "items": "attachment"}),
    "components": ("Components", True, True, {"type": "array", "items": "component"}),
    "creator": ("Creator", True, True, {"type": "user"}),
    "duedate": ("Due date", True, True, {"type": "date"}),
    "environment": ("Environment", True, True, {"type": "string"}),
    "fixVersions": ("Fix versions", True, True, {"type": "array", "items": "version"}),
    "issuekey": ("Key", True, False, None),
    "issuerestriction": ("Restrict to", False, True, {"type": "issuerestriction"}),
    "lastViewed": ("Last Viewed", True, False, {"type": "datetime"}),
    "progress": ("Progress", True, False, {"type": "progress"}),
    "resolution": ("Resolution", True, True, {"type": "resolution"}),
    "resolutiondate": ("Resolved", True, True, {"type": "datetime"}),
    "security": ("Security Level", True, True, {"type": "securitylevel"}),
    "statusCategory": ("Status category", True, True, {"type": "statusCategory"}),
    "statuscategorychangedate": ("Status category changed", True, True, {"type": "datetime"}),
    "thumbnail": ("Images", True, False, None),
    "timeestimate": ("Remaining Estimate", True, False, {"type": "number"}),
    "timeoriginalestimate": ("Original estimate", True, False, {"type": "number"}),
    "timespent": ("Time Spent", True, False, {"type": "number"}),
    "timetracking": ("Time tracking", False, True, {"type": "timetracking"}),
    "versions": ("Affects versions", True, True, {"type": "array", "items": "version"}),
    "votes": ("Votes", True, False, {"type": "votes"}),
    "watches": ("Watchers", True, False, {"type": "watches"}),
    "worklog": ("Log Work", False, True, {"type": "array", "items": "worklog"}),
    "workratio": ("Work Ratio", True, True, {"type": "number"}),
}


#: The pair `_JIRA_FIELD_JQL` holds for each of the 44 system fields, by id, as real answered it.
_MEASURED_FIELD_JQL = {
    "summary": (True, ["summary"]),
    "description": (True, ["description"]),
    "status": (False, ["status"]),
    "issuetype": (True, ["issuetype", "type", "worktype"]),
    "priority": (True, ["priority"]),
    "labels": (True, ["labels"]),
    "assignee": (True, ["assignee"]),
    "reporter": (True, ["reporter"]),
    "created": (False, ["created", "createdDate"]),
    "updated": (False, ["updated", "updatedDate"]),
    "project": (False, ["project", "spaceJira"]),
    "comment": (True, ["comment"]),
    "issuelinks": (True, ["issueLink", "workItemLink"]),
    "parent": (True, ["parent"]),
    "subtasks": (False, ["subtasks"]),
    "aggregateprogress": (False, []),
    "aggregatetimeestimate": (False, []),
    "aggregatetimeoriginalestimate": (False, []),
    "aggregatetimespent": (False, []),
    "attachment": (True, ["attachments"]),
    "components": (True, ["component"]),
    "creator": (False, ["creator"]),
    "duedate": (True, ["due", "duedate"]),
    "environment": (True, ["environment"]),
    "fixVersions": (True, ["fixVersion"]),
    "issuekey": (False, ["id", "issue", "issuekey", "key", "workItem", "workItemKey"]),
    "issuerestriction": (True, []),
    "lastViewed": (False, ["lastViewed"]),
    "progress": (False, ["progress"]),
    "resolution": (True, ["resolution"]),
    "resolutiondate": (False, ["resolutiondate", "resolved"]),
    "security": (True, ["level"]),
    "statusCategory": (False, ["statusCategory"]),
    "statuscategorychangedate": (False, ["statusCategoryChangedDate"]),
    "thumbnail": (False, []),
    "timeestimate": (False, ["remainingEstimate", "timeestimate"]),
    "timeoriginalestimate": (False, ["originalEstimate", "timeoriginalestimate"]),
    "timespent": (False, ["timespent"]),
    "timetracking": (True, []),
    "versions": (True, ["affectedVersion"]),
    "votes": (False, ["votes"]),
    "watches": (False, ["watchers"]),
    "worklog": (True, []),
    "workratio": (False, ["workratio"]),
}

#: The `parent` and `subtasks` entries real answered, member for member. The comment above
#: `_JIRA_FIELD_JQL` records the measurement.
_MEASURED_PARENT_AND_SUBTASKS = {
    "parent": {
        "id": "parent",
        "key": "parent",
        "name": "Parent",
        "custom": False,
        "orderable": True,
        "navigable": True,
        "searchable": True,
        "clauseNames": ["parent"],
    },
    "subtasks": {
        "id": "subtasks",
        "key": "subtasks",
        "name": "Sub-tasks",
        "custom": False,
        "orderable": False,
        "navigable": True,
        "searchable": False,
        "clauseNames": ["subtasks"],
        "schema": {"type": "array", "items": "issuelinks", "system": "subtasks"},
    },
}


def test_jira_field_lists_the_measured_system_fields(client, admin_h):
    """`field` lists 44 system fields under 44 distinct ids on `/2` and `/3`, each carrying its pair
    of `_MEASURED_FIELD_JQL`, among them the entries of `_MEASURED_OTHER_SYSTEM_FIELDS` and
    `_MEASURED_PARENT_AND_SUBTASKS`, member for member."""
    expected = {
        field_id: {
            "id": field_id,
            "key": field_id,
            "name": name,
            "custom": False,
            "orderable": _MEASURED_FIELD_JQL[field_id][0],
            "navigable": navigable,
            "searchable": searchable,
            "clauseNames": _MEASURED_FIELD_JQL[field_id][1],
            **({} if schema is None else {"schema": {**schema, "system": field_id}}),
        }
        for field_id, (name, navigable, searchable, schema) in _MEASURED_OTHER_SYSTEM_FIELDS.items()
    } | _MEASURED_PARENT_AND_SUBTASKS
    rows = ["/atlassian/rest/api/3/field", "/atlassian/rest/api/2/field"]
    answers = []
    for path in rows:
        fields = client.get(path, headers=admin_h).json()
        system = [f for f in fields if not f["custom"]]
        answers.append(
            (
                len(system),
                len({f["id"] for f in system}),
                {f["id"]: (f["orderable"], f["clauseNames"]) for f in system},
                {f["id"]: f for f in system if f["id"] in expected},
            )
        )
    assert answers == [(44, 44, _MEASURED_FIELD_JQL, expected)] * len(rows)


@pytest.mark.parametrize("host", [None, "jira.example.test"])
def test_jira_link_types_match_measured_metadata(client, admin_h, host):
    """The default four types and self links measured beside `jira_link_types`, members in real's
    order, under the mount asked for, for a caller whose credential resolves, and one type by its
    id with the 404 and the 400 `jira_link_type` names."""
    headers = {**admin_h, "Host": host} if host else admin_h
    site = f"http://{host or 'testserver'}"

    def linked(version, i, n, a, b):
        link = f"{site}/rest/api/{version}/issueLinkType/{i}"
        return {"id": i, "name": n, "inward": a, "outward": b, "self": link}

    types = [
        ("10000", "Blocks", "is blocked by", "blocks"),
        ("10001", "Cloners", "is cloned by", "clones"),
        ("10002", "Duplicate", "is duplicated by", "duplicates"),
        ("10003", "Relates", "relates to", "relates to"),
    ]

    def refused(message):
        return {"errorMessages": [message], "errors": {}}

    def missing(i):
        return refused(
            f"No issue link type with id '{i}' found or you do not have permission to view it."
        )

    def invalid(i):
        return refused(f"Invalid issue link type id '{i}' specified.")

    rows = [
        ("3", 200, {"issueLinkTypes": [linked("3", *t) for t in types]}),
        ("2", 200, {"issueLinkTypes": [linked("2", *t) for t in types]}),
        ("3/10003", 200, linked("3", *types[3])),
        ("3/99999", 404, missing("99999")),
        ("3/abc", 400, invalid("abc")),
        # `/2`, and ids as `jira_link_type` reads them
        ("2/10003", 200, linked("2", *types[3])),
        ("2/010003", 200, linked("2", *types[3])),
        ("3/+10003", 200, linked("3", *types[3])),
        ("3/\uff11\uff10\uff10\uff10\uff13", 200, linked("3", *types[3])),
        ("3/-1", 404, missing("-1")),
        ("3/+99999", 404, missing("+99999")),
        ("3/1_0003", 400, invalid("1_0003")),
        ("3/9223372036854775808", 400, invalid("9223372036854775808")),
    ]

    def ordered(body):
        return json.loads(json.dumps(body), object_pairs_hook=tuple)

    answered = {}
    for tail, *_ in rows:
        version, _, type_id = tail.partition("/")
        path = f"/atlassian/rest/api/{version}/issueLinkType" + (f"/{type_id}" if type_id else "")
        r = client.get(path, headers=headers)
        answered[tail] = (r.status_code, r.headers["content-type"], ordered(r.json()))
    assert answered == {
        tail: (status, errors_atlassian.JIRA_JSON_MEDIA_TYPE, ordered(body))
        for tail, status, body in rows
    }


def test_atlassian_lists_only_the_containers_the_caller_can_open(tmp_path):
    """The anonymous listing is empty because a project is listed when the caller can see an issue
    in it, and that rule is not anonymous-only: a scoped caller who can open nothing in a project
    does not get it either. Backlot grants per document, so the projects have to be read off the
    issues — listing every one of them to everybody was how an empty anonymous listing could not
    be told from a full one. A Confluence space is the same container under another vendor's name,
    so one corpus carries the split in both."""
    corpus = [
        {
            "source_type": "jira",
            "doc_id": "j-open",
            "project": "payments",
            "title": "Gateway 502s",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "jira",
            "doc_id": "j-shut",
            "project": "secrets",
            "title": "Rotation",
            "content": "Body.",
            "author_email": "bob@acme.com",
            "visibility": "private",
        },
        {
            "source_type": "confluence",
            "doc_id": "c-open",
            "space": "engineering",
            "title": "Runbook",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "confluence",
            "doc_id": "c-shut",
            "space": "secrets",
            "title": "Key rotation",
            "content": "Body.",
            "author_email": "bob@acme.com",
            "visibility": "private",
        },
    ]
    settings = tiny_corpus(tmp_path, corpus)
    with client_for(settings, reload=True) as c:
        import yaml

        from backlot import synth

        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        tokens = {u["email"]: u["token"] for u in written["users"]}
        tokens["admin"] = written["admin_token"]

        def keys(headers):
            listing = c.get("/atlassian/rest/api/3/project/search", headers=headers).json()
            return sorted(p["name"] for p in listing["values"])

        def spaces(headers):
            listing = c.get("/atlassian/wiki/rest/api/space", headers=headers).json()
            return sorted(s["name"] for s in listing["results"])

        assert keys({"Authorization": f"Bearer {tokens['admin']}"}) == ["payments", "secrets"]
        assert keys({"Authorization": f"Bearer {tokens['bob@acme.com']}"}) == [
            "payments",
            "secrets",
        ]
        assert keys({"Authorization": f"Bearer {tokens['ava@acme.com']}"}) == ["payments"]
        assert keys({}) == []

        assert spaces({"Authorization": f"Bearer {tokens['admin']}"}) == ["engineering", "secrets"]
        assert spaces({"Authorization": f"Bearer {tokens['bob@acme.com']}"}) == [
            "engineering",
            "secrets",
        ]
        assert spaces({"Authorization": f"Bearer {tokens['ava@acme.com']}"}) == ["engineering"]
        # No anonymous row: `_confluence_caller` refuses before a space is resolved.

        # The space ava reaches no page in is absent on the space read with the roster asked for and
        # without it, as an unopenable project is on `project/{key}/role`. Bob, who authored the page
        # in it, reads both, under the spellings `_space_container_for_key` resolves: the
        # synthesized key and the name, each in upper or lower case. The key with `ſ` for its `S` is
        # no spelling of it, and both callers get the 404.
        shut = synth.confluence_space_key("secrets")
        ava = {"Authorization": f"Bearer {tokens['ava@acme.com']}"}
        bob = {"Authorization": f"Bearer {tokens['bob@acme.com']}"}
        for spelling, bob_reads in (
            (shut, True),
            (shut.lower(), True),
            ("secrets", True),
            ("SECRETS", True),
            (shut.replace("S", "ſ"), False),
        ):
            for path in (
                f"/wiki/rest/api/space/{spelling}",
                f"/wiki/rest/api/space/{spelling}?expand=permissions",
            ):
                refused = c.get(f"/atlassian{path}", headers=ava)
                assert refused.status_code == 404, path
                assert refused.json() == {
                    "statusCode": 404,
                    "message": (
                        "org.springframework.web.server.ResponseStatusException: "
                        f'404 NOT_FOUND "No space found with key : {spelling}"'
                    ),
                }
                read = c.get(f"/atlassian{path}", headers=bob)
                assert read.status_code == (200 if bob_reads else 404), path
        # ... and the roster she is refused names bob against that space.
        space = c.get(
            f"/atlassian/wiki/rest/api/space/{shut}?expand=permissions", headers=bob
        ).json()
        readers = space["permissions"][0]["subjects"]["user"]["results"]
        assert [u["email"] for u in readers] == ["bob@acme.com"]

        # A write at a served route's path looks its key up as the caller sees it: ava's `DELETE` on
        # the issue she cannot open is its 404, on the one she can the 405 Backlot answers a write
        # real would run, and the admin's the 405 on both; a project role's write looks the project
        # up the same way, by its key or its id, and then refuses her the 401 for not administering
        # it (``backlot.routers.atlassian._published_answer``), as the role's read does.
        admin = {"Authorization": f"Bearer {tokens['admin']}"}
        projects = {name: synth.jira_project_key(name) for name in ("payments", "secrets")}
        ids = {name: synth.github_user_id(name) for name in ("payments", "secrets")}
        found = c.get(
            "/atlassian/rest/api/3/search/jql",
            params={"jql": f"project in ({', '.join(projects.values())})", "fields": "summary"},
            headers=admin,
        ).json()["issues"]
        issues = {i["fields"]["summary"]: i["key"] for i in found}
        for method, path, ava_status, admin_status in (
            ("DELETE", f"issue/{issues['Gateway 502s']}", 405, 405),
            ("DELETE", f"issue/{issues['Rotation']}", 404, 405),
            ("DELETE", f"project/{projects['payments']}/role/10002", 401, 405),
            ("DELETE", f"project/{projects['secrets']}/role/10002", 404, 405),
            ("DELETE", f"project/{ids['payments']}/role/10002", 401, 405),
            ("DELETE", f"project/{ids['secrets']}/role/10002", 404, 405),
            ("GET", f"project/{ids['payments']}/role/10002", 401, 200),
            ("GET", f"project/{ids['secrets']}/role/10002", 404, 200),
        ):
            for headers, status in ((ava, ava_status), (admin, admin_status)):
                r = c.request(method, f"/atlassian/rest/api/3/{path}", headers=headers)
                assert r.status_code == status, (method, path, r.text)


@pytest.mark.parametrize(
    "who, insight, issue_types",
    [
        (
            "admin",
            {"totalIssueCount": 2, "lastIssueUpdateTime": "2026-02-03T09:00:00.000+0000"},
            ["Bug", "Task"],
        ),
        (
            "bob@acme.com",
            {"totalIssueCount": 2, "lastIssueUpdateTime": "2026-02-03T09:00:00.000+0000"},
            ["Bug", "Task"],
        ),
        (
            "ava@acme.com",
            {"totalIssueCount": 1, "lastIssueUpdateTime": "2026-02-01T09:00:00.000+0000"},
            ["Task"],
        ),
    ],
)
def test_jira_project_search_expansions_read_only_the_issues_the_caller_can_see(
    tmp_path, who, insight, issue_types
):
    """`project/search` lists a project to a caller who can see one of its issues while others stay
    hidden, so `insight` and `issueTypes` count and type only the issues that caller can open: ava,
    who cannot open bob's private Bug, is told neither that it exists nor when it changed."""
    corpus = [
        {
            "source_type": "jira",
            "doc_id": "j-open",
            "project": "payments",
            "title": "Gateway 502s",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "issuetype": "Task",
            "updated": "2026-02-01T09:00:00Z",
        },
        {
            "source_type": "jira",
            "doc_id": "j-shut",
            "project": "payments",
            "title": "Key leak",
            "content": "Body.",
            "author_email": "bob@acme.com",
            "visibility": "private",
            "issuetype": "Bug",
            "updated": "2026-02-03T09:00:00Z",
        },
    ]
    settings = tiny_corpus(tmp_path, corpus)
    written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    tokens = {u["email"]: u["token"] for u in written["users"]} | {"admin": written["admin_token"]}
    with client_for(settings, reload=True) as c:
        r = c.get(
            "/atlassian/rest/api/3/project/search",
            params={"expand": "insight,issueTypes"},
            headers={"Authorization": f"Bearer {tokens[who]}"},
        )
    [project] = r.json()["values"]
    assert project["name"] == "payments"
    assert project["insight"] == insight
    assert [t["name"] for t in project["issueTypes"]] == issue_types


@pytest.mark.parametrize(
    "order_by, refused",
    [
        ("bogus", "bogus"),
        ("key,name", "key,name"),
        ("-bogus", "bogus"),
        ("--key", "-key"),
        ("\t-bogus ", "bogus"),
        ("-", ""),
        (" ", ""),
        ("\xa0key", "\xa0key"),
        ("-\xa0key", "\xa0key"),
        ("i\xdfueCount", "i\xdfueCount"),
        ("key", None),
        ("-key", None),
        ("+name", None),
        ("KEY", None),
        (" key", None),
        ("\x01key", None),
        ("- \tkey", None),
        ("\u0131ssueCount", None),
        ("\u0130ssueCount", None),
        ("i\u017fsueCount", None),
        ("", None),
    ],
)
def test_jira_project_search_refuses_an_order_by_naming_no_field(
    client, admin_h, order_by, refused
):
    """`project/search` refuses an `orderBy` naming no field it sorts by, with the body
    `_jira_project_order` records, and answers the listing for each spelling it reads as a field
    and for an empty value."""
    listing = client.get("/atlassian/rest/api/3/project/search", headers=admin_h)
    r = client.get(
        "/atlassian/rest/api/3/project/search",
        params={"orderBy": order_by},
        headers=admin_h,
    )
    if refused is None:
        assert r.status_code == 200, r.text
        # the links carry the query as sent (`_project_search_link`), so they are left out
        unlinked = ("self", "nextPage")
        assert {k: v for k, v in r.json().items() if k not in unlinked} == {
            k: v for k, v in listing.json().items() if k not in unlinked
        }
        return
    assert r.status_code == 400, r.text
    assert r.json() == {
        "errorMessages": [
            "The field to order by should be one of [name, key, owner, category, issueCount, "
            "lastIssueUpdatedTime, archivedDate, deletedDate]. Instead, it was: "
            f"{refused}."
        ],
        "errors": {},
    }


def test_jira_issue_and_search_expand_names_schema(tmp_path):
    """GET issue and GET/POST search/jql serve `expand=names` and `expand=schema` as
    `_jira_expand_tokens` reads them, and include `expand` on each issue."""
    issue_record = {
        "source_type": "jira",
        "project": "scrum",
        "content": "Body",
        "author_email": "a@x.com",
        "visibility": "public",
    }
    settings = tiny_corpus(
        tmp_path,
        [
            {**issue_record, "doc_id": "issue-scrum-1", "title": "First issue"},
            {
                **issue_record,
                "doc_id": "issue-scrum-2",
                "title": "Child issue",
                "parent": "issue-scrum-1",
            },
        ],
    )
    with client_for(settings, reload=True) as client:
        admin_h = {"Authorization": f"Bearer {settings.admin_token}"}
        key = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={"jql": "project = SCRUM", "maxResults": 1, "fields": "summary"},
            headers=admin_h,
        ).json()["issues"][0]["key"]

        expected_expand = (
            "renderedFields,names,schema,operations,editmeta,changelog,versionedRepresentations"
        )

        issue = client.get(f"/atlassian/rest/api/3/issue/{key}", headers=admin_h).json()
        assert issue["expand"] == expected_expand
        assert "names" not in issue
        assert "schema" not in issue

        expanded = client.get(
            f"/atlassian/rest/api/3/issue/{key}",
            params={"expand": "names,schema"},
            headers=admin_h,
        ).json()
        assert expanded["expand"] == expected_expand
        assert expanded["names"]["issuetype"] == "Issue Type"
        assert expanded["schema"]["issuetype"] == {"type": "issuetype", "system": "issuetype"}
        assert list(expanded)[-3:] == ["names", "schema", "fields"]

        for padded, names in ((" names", {}), ("\tnames", {}), ("names ", expanded["names"])):
            resp = client.get(
                f"/atlassian/rest/api/3/issue/{key}",
                params={"expand": padded},
                headers=admin_h,
            ).json()
            assert resp["names"] == names
        spaced = client.get(
            f"/atlassian/rest/api/3/issue/{key}",
            params={"expand": "names, schema"},
            headers=admin_h,
        ).json()
        assert spaced["names"] == expanded["names"]
        assert spaced["schema"] == {}

        for ignored in ("NAMES", "bogus"):
            resp = client.get(
                f"/atlassian/rest/api/3/issue/{key}",
                params={"expand": ignored},
                headers=admin_h,
            ).json()
            assert "names" not in resp
            assert "schema" not in resp

        page_names = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={
                "jql": "project = SCRUM",
                "maxResults": 1,
                "expand": "names",
                "fields": "summary",
            },
            headers=admin_h,
        ).json()
        assert page_names["names"]["summary"] == "Summary"
        assert "schema" not in page_names
        assert page_names["issues"][0]["expand"] == expected_expand

        page_padded = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={
                "jql": "project = SCRUM",
                "maxResults": 1,
                "expand": " names",
                "fields": "summary",
            },
            headers=admin_h,
        ).json()
        assert page_padded["names"] == page_names["names"]

        empty = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={"jql": 'project = SCRUM AND summary ~ "zzqq"', "expand": "names,schema"},
            headers=admin_h,
        )
        assert empty.status_code == 200
        assert list(empty.json()) == ["issues", "isLast"]

        page_schema = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={
                "jql": "project = SCRUM",
                "maxResults": 1,
                "expand": "schema",
                "fields": "summary",
            },
            headers=admin_h,
        ).json()
        assert page_schema["schema"]["summary"] == {"type": "string", "system": "summary"}
        assert "names" not in page_schema

        page_changelog = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={"jql": "project = SCRUM", "maxResults": 1, "expand": "changelog"},
            headers=admin_h,
        ).json()
        assert "names" not in page_changelog
        assert "schema" not in page_changelog

        post_names = client.post(
            "/atlassian/rest/api/3/search/jql",
            json={
                "jql": "project = SCRUM",
                "maxResults": 1,
                "expand": "names",
                "fields": ["summary"],
            },
            headers=admin_h,
        ).json()
        assert post_names["names"]["summary"] == "Summary"

        child = next(
            i["key"]
            for i in client.get(
                "/atlassian/rest/api/3/search/jql",
                params={"jql": "project = SCRUM", "fields": "summary"},
                headers=admin_h,
            ).json()["issues"]
            if i["fields"]["summary"] == "Child issue"
        )
        subtask = client.get(
            f"/atlassian/rest/api/3/issue/{child}",
            params={"expand": "names,schema"},
            headers=admin_h,
        )
        assert subtask.status_code == 200
        assert subtask.json()["names"]["parent"] == "Parent"
        assert "parent" not in subtask.json()["schema"]


def test_jira_search_and_issue_read_fields_as_real_does(client, admin_h):
    """`search/jql` and `issue/{key}` read the `fields` parameter as Jira Cloud does (the
    measurement is recorded at `_jira_apply_fields`): a search with no `fields` serves the id
    alone, a name serves that field only, `*all` every field — the same fields the issue read
    serves — `*navigable` every field the field list marks navigable, and `-name` drops a
    name, from the navigable fields on a search and from every field on the issue read; a
    name that matches nothing leaves the issue with no `fields` member at all.
    """
    key = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project = payments", "maxResults": 1, "fields": "summary"},
    ).json()["issues"][0]["key"]
    search_url = "/atlassian/rest/api/3/search/jql"
    issue_url = f"/atlassian/rest/api/3/issue/{key}"

    def search(params):
        r = client.get(
            search_url,
            headers=admin_h,
            params={"jql": "project = payments", "maxResults": 1, **params},
        )
        assert r.status_code == 200, r.text
        return r.json()["issues"][0]

    def issue(params):
        r = client.get(issue_url, headers=admin_h, params=params)
        assert r.status_code == 200, r.text
        return r.json()

    # the issue without `fields` serves every field; the counts below are relative to that
    full = issue({})["fields"]

    # a search with no `fields` serves the id alone, and an empty value is the same
    for params in ({}, {"fields": ""}):
        assert sorted(search(params)) == ["id"]
    # a name serves that field only, with the issue's other members alongside
    named = search({"fields": "summary"})
    assert sorted(named) == ["expand", "fields", "id", "key", "self"]
    assert list(named["fields"]) == ["summary"]
    for params in (
        {"fields": "summary,status"},
        {"fields": "summary, status"},
        {"fields": ["summary", "status"]},
    ):
        assert sorted(search(params)["fields"]) == ["status", "summary"]
    # a name that matches nothing leaves no `fields` member: `nope`, a name in the wrong case,
    # and `key`/`id`, which are members of the issue, not fields of it
    for params in ({"fields": "nope"}, {"fields": "SUMMARY"}, {"fields": "key"}, {"fields": "id"}):
        found = search(params)
        assert sorted(found) == ["expand", "id", "key", "self"]
    # `*all` serves every field the issue read serves, `*navigable` every one but the four
    # the field list marks not navigable and this server carries
    assert search({"fields": "*all"})["fields"] == full
    navigable = search({"fields": "*navigable"})["fields"]
    assert len(navigable) == len(full) - 4
    assert not ({"attachment", "comment", "timetracking", "worklog"} & set(navigable))
    assert "summary" in navigable
    # a search asked for a name serves that field alone, including the ones the issue read
    # builds only once `fields` is sent (see `_jira_issue`)
    for name in (
        "comment",
        "worklog",
        "issuelinks",
        "subtasks",
        "statusCategory",
        "progress",
        "environment",
    ):
        assert sorted(search({"fields": name})["fields"]) == [name]
    # an exclusion alone drops from the navigable fields on a search, not from every field,
    # and an exclusion beside a name that matches nothing leaves no `fields` member
    dropped = search({"fields": "-description"})["fields"]
    assert len(dropped) == len(navigable) - 1 and "description" not in dropped
    assert not ({"attachment", "comment", "timetracking", "worklog"} & set(dropped))
    assert sorted(search({"fields": "nope,-description"})) == ["expand", "id", "key", "self"]
    # the page's `names` map covers the fields the page serves, which here are none
    names = client.get(
        search_url,
        headers=admin_h,
        params={"jql": "project = payments", "maxResults": 1, "expand": "names"},
    ).json()
    assert names["names"] == {}

    assert sorted(issue({})) == ["expand", "fields", "id", "key", "self"]
    assert issue({"fields": ""})["fields"] == full
    assert sorted(issue({"fields": "summary,status"})["fields"]) == ["status", "summary"]
    for params in ({"fields": "summary, status"}, {"fields": ["summary", "status"]}):
        assert sorted(issue(params)["fields"]) == ["status", "summary"]
    for params in (
        {"fields": "nope"},
        {"fields": "SUMMARY"},
        {"fields": "key"},
        {"fields": "nope,-description"},
    ):
        assert "fields" not in issue(params)
    assert issue({"fields": "*all"})["fields"] == full
    dropped = issue({"fields": "-description"})["fields"]
    assert len(dropped) == len(full) - 1 and "description" not in dropped
    navigable = issue({"fields": "*navigable"})["fields"]
    assert len(navigable) == len(full) - 4
    assert not ({"attachment", "comment", "timetracking", "worklog"} & set(navigable))
    kept = issue({"fields": "*all,-comment"})["fields"]
    assert len(kept) == len(full) - 1 and "comment" not in kept

    # the POST form reads `fields` from the body the same way, as a list of names
    def search_post(fields):
        r = client.post(
            search_url,
            headers=admin_h,
            json={"jql": "project = payments", "maxResults": 1, "fields": fields},
        )
        assert r.status_code == 200, r.text
        return r.json()["issues"][0]

    assert sorted(search_post(["summary"])["fields"]) == ["summary"]
    assert sorted(search_post(["summary", "status"])["fields"]) == ["status", "summary"]
    assert sorted(search_post([])) == ["id"]
    assert "fields" not in search_post([1])


def test_jira_project_search_filters_by_query_keys_type_and_category(tmp_path):
    """`project/search` applies `query`, `keys`, `typeKey` and `categoryId`, so a value that
    matches no project is an empty page (`_jira_project_kept`), and adds the members `expand`
    names."""
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "jira",
                "doc_id": f"issue-{n}",
                "project": name,
                "title": name,
                "content": "Issue",
                "author_email": "a@x.com",
                "visibility": "public",
                **extra,
            }
            for n, (name, extra) in enumerate(
                [
                    ("scrum", {"issuetype": "Story", "updated": "2026-03-02T10:00:00Z"}),
                    ("scrum", {"issuetype": "Bug", "updated": "2026-03-04T08:30:00Z"}),
                    ("scrum", {"issuetype": "Story", "updated": "2026-03-03T10:00:00Z"}),
                    # no type and no `updated`: a Task updated an hour after it was created
                    ("orders", {"created": "2026-01-05T00:00:00Z"}),
                ]
            )
        ],
    )
    with client_for(settings, reload=True) as client:
        admin_h = {"Authorization": f"Bearer {settings.admin_token}"}
        listing = client.get("/atlassian/rest/api/3/project/search", headers=admin_h)
        assert listing.status_code == 200, listing.text
        projects = listing.json()["values"]
        assert len(projects) == 2
        for project in projects:  # the members `jira_project_search` records, in real's order
            assert list(project) == [
                "expand",
                "self",
                "id",
                "key",
                "name",
                "avatarUrls",
                "projectTypeKey",
                "simplified",
                "style",
                "isPrivate",
                "properties",
            ]
            assert project["expand"] == (
                "description,lead,issueTypes,url,projectKeys,permissions,insight"
            )
            assert project["properties"] == {}
            assert project["self"] == f"http://testserver/rest/api/3/project/{project['id']}"
        one, other = projects[0], projects[1]

        def keys_of(params):
            response = client.get(
                "/atlassian/rest/api/3/project/search", params=params, headers=admin_h
            )
            assert response.status_code == 200, response.text
            body = response.json()
            found = [project["key"] for project in body["values"]]
            assert body["total"] == len(found)
            return found

        all_keys = [project["key"] for project in projects]
        assert keys_of({}) == all_keys
        assert keys_of({"query": "zzqq"}) == []
        assert keys_of({"query": one["name"][:3].lower()}) == [one["key"]]
        assert keys_of({"query": one["name"][:3].upper()}) == [one["key"]]
        fragment = next(
            one["key"][i : i + 4]
            for i in range(len(one["key"]) - 3)
            if one["key"][i : i + 4].lower() not in one["name"].lower()
            and one["key"][i : i + 4].lower() not in other["name"].lower()
            and one["key"][i : i + 4].lower() not in other["key"].lower()
        )
        assert keys_of({"query": fragment}) == [one["key"]]
        name_only = next(
            one["name"][i : i + 3]
            for i in range(len(one["name"]) - 2)
            if one["name"][i : i + 3].lower() not in one["key"].lower()
            and one["name"][i : i + 3].lower() not in other["name"].lower()
            and one["name"][i : i + 3].lower() not in other["key"].lower()
        )
        assert keys_of({"query": name_only}) == [one["key"]]
        assert keys_of({"keys": one["key"]}) == [one["key"]]
        assert keys_of({"keys": one["key"].lower()}) == []
        assert keys_of({"keys": "NOPE"}) == []
        assert keys_of([("keys", one["key"]), ("keys", other["key"])]) == all_keys
        assert keys_of({"typeKey": "software"}) == all_keys
        assert keys_of({"typeKey": "bogus"}) == []
        assert keys_of({"categoryId": "99"}) == []
        with_s = next(project for project in projects if "s" in project["name"].lower())
        assert keys_of({"query": with_s["name"].replace("s", "\u017f")}) == []
        assert keys_of({"keys": ""}) == all_keys
        assert keys_of([("keys", ""), ("keys", "")]) == []
        assert keys_of({"typeKey": "Software"}) == all_keys
        assert keys_of({"typeKey": " software"}) == all_keys
        assert keys_of({"typeKey": "\u3000software\x85"}) == all_keys
        assert keys_of({"typeKey": "\x1fsoftware"}) == []
        assert keys_of({"typeKey": "business,software"}) == all_keys
        assert keys_of([("typeKey", "software"), ("typeKey", "business")]) == all_keys
        assert keys_of([("typeKey", "business"), ("typeKey", "software")]) == all_keys
        assert keys_of({"typeKey": "business"}) == []
        assert keys_of({"typeKey": ","}) == all_keys
        assert keys_of({"categoryId": " "}) == all_keys
        assert keys_of({"categoryId": "-1"}) == []

        # `expand`: each value adds the member of its name where real lists it, but `lead` and
        # `url`, which add nothing; the issue types are those the project's issues serve, by name.
        assert [project["name"] for project in projects] == ["orders", "scrum"]
        served = client.get(
            "/atlassian/rest/api/3/search/jql",
            params={"jql": "project in (orders, scrum)", "fields": "issuetype"},
            headers=admin_h,
        ).json()["issues"]
        types = {
            issue["fields"]["issuetype"]["name"]: issue["fields"]["issuetype"] for issue in served
        }
        assert sorted(types) == ["Bug", "Story", "Task"]
        expanded = {
            one["key"]: {
                "description": "",
                "issueTypes": [types["Task"]],
                "projectKeys": [one["key"]],
                "permissions": {"canEdit": False},
                "insight": {
                    "totalIssueCount": 1,
                    "lastIssueUpdateTime": "2026-01-05T01:00:00.000+0000",
                },
            },
            other["key"]: {
                "description": "",
                "issueTypes": [types["Bug"], types["Story"]],
                "projectKeys": [other["key"]],
                "permissions": {"canEdit": False},
                "insight": {
                    "totalIssueCount": 3,
                    "lastIssueUpdateTime": "2026-03-04T08:30:00.000+0000",
                },
            },
        }
        order = [
            "expand",
            "self",
            "id",
            "key",
            "description",
            "issueTypes",
            "name",
            "avatarUrls",
            "projectKeys",
            "projectTypeKey",
            "simplified",
            "style",
            "isPrivate",
            "permissions",
            "properties",
            "insight",
        ]
        plain = list(projects[0])
        every = "description,lead,issueTypes,url,projectKeys,permissions,insight"
        rows = [
            ({"expand": "description"}, {"description"}),
            ({"expand": "issueTypes"}, {"issueTypes"}),
            ({"expand": "projectKeys"}, {"projectKeys"}),
            ({"expand": "permissions"}, {"permissions"}),
            ({"expand": "insight"}, {"insight"}),
            (
                {"expand": every},
                {"description", "issueTypes", "projectKeys", "permissions", "insight"},
            ),
            ({"expand": "lead"}, set()),
            ({"expand": "url"}, set()),
            ({"expand": "lead,projectKeys"}, {"projectKeys"}),
            ([("expand", "lead"), ("expand", "insight")], {"insight"}),
            ({"expand": " insight"}, {"insight"}),
            ({"expand": "LEAD"}, set()),
            ({"expand": "bogus"}, set()),
            ({"expand": "issueTypes.statuses"}, set()),
        ]
        answered = []
        for params, _ in rows:
            response = client.get(
                "/atlassian/rest/api/3/project/search", params=params, headers=admin_h
            )
            answered.append(
                [
                    (list(p), {m: v for m, v in p.items() if m not in plain})
                    for p in response.json()["values"]
                ]
            )
        assert answered == [
            [
                (
                    [m for m in order if m in plain or m in added],
                    {m: expanded[p["key"]][m] for m in order if m in added},
                )
                for p in projects
            ]
            for _, added in rows
        ]


@pytest.fixture(scope="module")
def two_projects(tmp_path_factory):
    """Two Jira projects of one issue each, built once for every page of the listing."""
    return tiny_corpus(
        tmp_path_factory.mktemp("two_projects"),
        [
            {
                "source_type": "jira",
                "doc_id": f"issue-{i}",
                "project": name,
                "key": f"{name.upper()}-1",
                "title": name,
                "content": "Issue",
                "author_email": "a@x.com",
                "visibility": "public",
            }
            for i, name in enumerate(("payments", "orders"))
        ],
    )


@pytest.mark.parametrize(
    "query, start, limit",
    [
        ({}, 0, 50),
        ({"startAt": "1"}, 1, 50),
        ({"startAt": "1", "maxResults": "1"}, 1, 1),
        ({"startAt": "-1"}, 0, 50),
        ({"startAt": "99999999999"}, 99999999999, 50),
        ({"maxResults": "0"}, 0, 1),
        ({"maxResults": "-1"}, 0, 1),
        ({"maxResults": "1"}, 0, 1),
        ({"maxResults": " 1"}, 0, 1),
        ({"maxResults": "101"}, 0, 100),
        ({"maxResults": "5000"}, 0, 100),
        ({"startAt": "0x1"}, 1, 50),
        ({"startAt": "#1", "maxResults": "0X1"}, 1, 1),
        ({"maxResults": "-0x2"}, 0, 1),
        ({"maxResults": "0x7fffffff"}, 0, 100),
        ({"startAt": "0x80000000"}, 2147483648, 50),
        ({"startAt": "0x7fffffffffffffff"}, 9223372036854775807, 50),
    ],
)
def test_jira_project_search_pages(two_projects, query, start, limit):
    """The project pagination measurement recorded in `jira_project_search` governs each page."""
    settings = two_projects
    with client_for(settings, reload=True) as client:
        admin_h = {"Authorization": f"Bearer {settings.admin_token}"}
        url = "/atlassian/rest/api/3/project/search"
        full = client.get(url, headers=admin_h).json()["values"]
        assert len(full) > 1
        response = client.get(url, params=query, headers=admin_h)
        assert response.status_code == 200, response.text
        page = full[start : start + limit]
        body = response.json()
        last = start + len(page) >= len(full)
        assert list(body) == ["self", *([] if last else ["nextPage"]), *_PAGE_MEMBERS]
        assert {k: body[k] for k in _PAGE_MEMBERS} == {
            "values": page,
            "startAt": start,
            "maxResults": limit,
            "total": len(full),
            "isLast": last,
        }
        assert body["self"].endswith(f"/project/search?maxResults={limit}&startAt={start}")
        if not last:
            assert body["nextPage"].endswith(f"?maxResults={limit}&startAt={start + limit}")


_PAGE_MEMBERS = ["maxResults", "startAt", "total", "isLast", "values"]


@pytest.mark.parametrize(
    "query, link",
    [
        ("maxResults=1&bogus=a%2Bb", "bogus=a%2Bb&maxResults=1&startAt=0"),
        ("maxResults=1&bogus=a+b", "bogus=a+b&maxResults=1&startAt=0"),
        ("maxResults=1&b%6Fgus=x", "b%6Fgus=x&maxResults=1&startAt=0"),
        ("maxResults=1&bogus", "bogus=&maxResults=1&startAt=0"),
        ("maxResults=1&bogus=1&bogus=2", "bogus=1&bogus=2&maxResults=1&startAt=0"),
        ("maxResults=1&Zeta=1&alpha=2", "Zeta=1&maxResults=1&alpha=2&startAt=0"),
        ("maxResults=1&keys=A&keys=B", "keys=A&keys=B&maxResults=1&startAt=0"),
        ("maxResults=1&=x", "maxResults=1&x=&startAt=0"),
        ("maxResults=1&startAt=0&startAt=5", "maxResults=1&startAt=0"),
        ("startAt=%2B1&maxResults=1", "maxResults=1&startAt=1"),
        # fifteen names spread over thirty-two buckets, twelve over sixteen
        (
            "maxResults=1&qmokc=1&qscln=1&qmlde=1&qklik=1&qatpo=1&qazyu=1&qzuet=1&quimu=1&qkiux=1&qdktb=1&qolft=1&qqlew=1&qbwqu=1",
            "qmokc=1&qazyu=1&qdktb=1&quimu=1&qatpo=1&qzuet=1&qbwqu=1&qscln=1&qolft=1&qqlew=1&maxResults=1&qkiux=1&qmlde=1&qklik=1&startAt=0",
        ),
        (
            "maxResults=1&qmokc=1&qscln=1&qmlde=1&qklik=1&qatpo=1&qazyu=1&qzuet=1&quimu=1&qkiux=1&qdktb=1",
            "qmokc=1&qazyu=1&qdktb=1&quimu=1&qatpo=1&maxResults=1&qkiux=1&qmlde=1&qzuet=1&qscln=1&qklik=1&startAt=0",
        ),
    ],
)
def test_jira_project_search_links_itself_with_what_it_was_sent(client, admin_h, query, link):
    """Each row is the query real's `self` carried for the same query, in the order
    `_project_search_link` gives."""
    r = client.get(f"/atlassian/rest/api/3/project/search?{query}", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json()["self"].split("?", 1)[1] == link


_CONVERSION_ROWS = [
    ([("startAt", "abc")], "startAt", "abc"),
    ([("startAt", "1.5")], "startAt", "1.5"),
    ([("maxResults", "abc")], "maxResults", "abc"),
    ([("startAt", "abc"), ("orderBy", "bogus")], "startAt", "abc"),
    ([("orderBy", "bogus"), ("startAt", "abc")], "startAt", "abc"),
    ([("maxResults", "abc"), ("orderBy", "bogus")], "maxResults", "abc"),
    ([("orderBy", "bogus"), ("maxResults", "abc")], "maxResults", "abc"),
    ([("startAt", "abc"), ("maxResults", "xyz")], "startAt", "abc"),
    ([("maxResults", "xyz"), ("startAt", "abc")], "startAt", "abc"),
    ([("categoryId", "abc")], "categoryId", "abc"),
    ([("categoryId", "1.5")], "categoryId", "1.5"),
    ([("orderBy", "bogus"), ("categoryId", "abc")], "categoryId", "abc"),
    ([("categoryId", "abc"), ("startAt", "x")], "startAt", "x"),
    ([("categoryId", "abc"), ("maxResults", "x")], "maxResults", "x"),
    ([("startAt", "+0x2")], "startAt", "+0x2"),
    ([("startAt", "0x8000000000000000")], "startAt", "0x8000000000000000"),
    ([("maxResults", "0x80000000")], "maxResults", "0x80000000"),
    ([("maxResults", "0xZ")], "maxResults", "0xZ"),
    ([("categoryId", "0x8000000000000000")], "categoryId", "0x8000000000000000"),
    ([("categoryId", "#")], "categoryId", "#"),
    ([("nullsLast", "abc")], "nullsLast", "abc"),
    ([("nullsLast", "2")], "nullsLast", "2"),
    ([("nullsLast", " abc ")], "nullsLast", " abc "),
    ([("nullsLast", " ")], "nullsLast", " "),
    ([("nullsLast", "\xa0true")], "nullsLast", "\xa0true"),
    ([("nullsLast", "abc"), ("orderBy", "bogus")], "nullsLast", "abc"),
    ([("nullsLast", "abc"), ("startAt", "x")], "startAt", "x"),
    ([("nullsLast", "abc"), ("maxResults", "x")], "maxResults", "x"),
    ([("maxResults", "x"), ("nullsLast", "abc")], "maxResults", "x"),
    ([("nullsLast", "abc"), ("categoryId", "x")], "categoryId", "x"),
    ([("categoryId", "x"), ("nullsLast", "abc")], "categoryId", "x"),
    ([("nullsLast", "true")], None, None),
    ([("nullsLast", "false")], None, None),
    ([("nullsLast", "")], None, None),
    ([("nullsLast", "TRUE")], None, None),
    ([("nullsLast", "yes")], None, None),
    ([("nullsLast", "on")], None, None),
    ([("nullsLast", "no")], None, None),
    ([("nullsLast", "0")], None, None),
    ([("nullsLast", "\x01true")], None, None),
    ([("nullsLast", "ye\u017f")], None, None),
    ([("nullsLast", "true"), ("nullsLast", "abc")], None, None),
    # `action` and `status` naming none of their values, alone and beside the other refusals
    ([("status", "LIVE")], "status", "LIVE"),
    ([("status", " bogus")], "status", " bogus"),
    ([("status", "\xa0live")], "status", "\xa0live"),
    ([("status", "live,bogus")], "status", "live,bogus"),
    ([("status", "bogus,")], "status", "bogus,"),
    ([("status", "live"), ("status", "bogus")], "status", None),
    ([("status", "live,archived"), ("status", "live")], "status", None),
    ([("status", ""), ("status", "bogus")], "status", None),
    ([("action", "VIEW")], "action", "VIEW"),
    ([("action", " bogus")], "action", " bogus"),
    ([("action", "browse,view")], "action", "browse,view"),
    ([("action", "bogus"), ("action", "browse")], "action", None),
    ([("action", " "), ("action", "bogus")], "action", None),
    ([("status", "bogus"), ("startAt", "x")], "startAt", "x"),
    ([("categoryId", "x"), ("status", "bogus")], "categoryId", "x"),
    ([("maxResults", "x"), ("action", "bogus")], "maxResults", "x"),
    ([("status", "bogus"), ("action", "bogus")], "action", "bogus"),
    ([("action", "bogus"), ("status", "bogus")], "action", "bogus"),
    ([("status", "bogus"), ("orderBy", "bogus")], "status", "bogus"),
    ([("action", "bogus"), ("orderBy", "bogus")], "action", "bogus"),
    ([("status", "live,"), ("action", "bogus")], "action", "bogus"),
    ([("status", "live,"), ("categoryId", "x")], "categoryId", "x"),
    ([("nullsLast", "x"), ("action", "bogus")], "action", "bogus"),
    ([("action", "bogus"), ("nullsLast", "x")], "action", "bogus"),
    ([("nullsLast", "x"), ("status", "bogus")], "status", "bogus"),
    ([("status", "bogus"), ("nullsLast", "x")], "status", "bogus"),
    ([("status", "live,"), ("nullsLast", "x")], "nullsLast", "x"),
]


def _conversion(client, admin_h, query, name, value):
    """The measured 400 for a value that does not convert, ahead of any `orderBy` refusal, or the
    listing where ``name`` is None; a ``value`` of None with a ``name`` stands for a Java array's
    `toString`."""
    response = client.get("/atlassian/rest/api/3/project/search", params=query, headers=admin_h)
    if name is None:
        assert response.status_code == 200, response.text
        listing = client.get("/atlassian/rest/api/3/project/search", headers=admin_h).json()
        # the links carry the query as sent (`_project_search_link`), so they are left out
        unlinked = ("self", "nextPage")
        assert {k: v for k, v in response.json().items() if k not in unlinked} == {
            k: v for k, v in listing.items() if k not in unlinked
        }
        return
    assert response.status_code == 400, response.text
    assert response.headers["content-type"] == "application/problem+json;charset=UTF-8"
    body = response.json()
    detail = body.pop("detail")
    if value is None:
        assert re.fullmatch(
            rf"Failed to convert '{name}' with value: '\[Ljava\.lang\.String;@[0-9a-f]+'", detail
        ), detail
    else:
        assert detail == f"Failed to convert '{name}' with value: '{value}'"
    assert body == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "instance": "/rest/api/3/project/search",
    }


def test_jira_project_search_conversion_precedes_order(client, admin_h):
    assert _failures(_conversion, _CONVERSION_ROWS, client, admin_h) == {}


def test_jira_project_search_reads_status_and_action(client, admin_h):
    """The `total` `project/search` lists for each `status` and `action` that converts, and its
    answer to a `status` member the trim leaves empty (`_jira_project_statuses`)."""
    url = "/atlassian/rest/api/3/project/search"
    every = client.get(url, headers=admin_h).json()["total"]
    assert every > 0
    failed = (500, "application/json;charset=UTF-8", {"status-code": 500, "stack-trace": ""})
    order_refused = (
        400,
        "application/json;charset=UTF-8",
        {
            "errorMessages": [
                "The field to order by should be one of [name, key, owner, category, issueCount, "
                "lastIssueUpdatedTime, archivedDate, deletedDate]. Instead, it was: bogus."
            ],
            "errors": {},
        },
    )
    rows = [
        ([("status", "live")], every),
        ([("status", "archived")], 0),
        ([("status", "deleted")], 0),
        ([("status", "archived,deleted")], 0),
        ([("status", "live,archived")], every),
        ([("status", "live, archived")], every),
        ([("status", "\x01live")], every),
        ([("status", "live\x1f")], every),
        ([("status", "live"), ("status", " archived")], every),
        ([("status", "")], every),
        ([("action", "view")], every),
        ([("action", "browse")], every),
        ([("action", "create")], every),
        ([("action", "\x01browse")], every),
        ([("action", " ")], every),
        ([("action", "")], every),
        ([("action", "browse"), ("action", "bogus")], every),
        ([("action", ""), ("action", "bogus")], every),
        ([("status", "live,")], failed),
        ([("status", ",live")], failed),
        ([("status", " ")], failed),
        ([("status", ",")], failed),
        ([("status", ""), ("status", "live")], failed),
        ([("status", "live"), ("status", " ")], failed),
        ([("status", "live,"), ("orderBy", "name")], failed),
        ([("status", "live,"), ("query", "zzqq")], failed),
        ([("status", "live,"), ("startAt", "5")], failed),
        ([("nullsLast", "true"), ("status", "live,")], failed),
        ([("status", "live,"), ("orderBy", "bogus")], order_refused),
        ([("status", " "), ("orderBy", "bogus")], order_refused),
    ]
    answers = []
    for query, _ in rows:
        r = client.get(url, params=query, headers=admin_h)
        if r.status_code == 200:
            answers.append(r.json()["total"])
        else:
            answers.append((r.status_code, r.headers["content-type"], r.json()))
    assert answers == [want for _, want in rows]


_ROLE_SEGMENTS = [
    pytest.param(synth.jira_project_key("payments"), "key", True, id="corpus-key"),
    pytest.param(str(synth.github_user_id("payments")), "id", True, id="corpus-id"),
    pytest.param("NOSUCHKEY", "key", False, id="no-such-key"),
    pytest.param("1", "id", False, id="one-digit"),
    pytest.param("999999999999999999", "id", False, id="eighteen-digits"),
    pytest.param("1000000000000000000", "key", False, id="nineteen-digits"),
    pytest.param("0", "key", False, id="zero"),
    pytest.param("007", "key", False, id="leading-zero"),
    pytest.param("1２", "key", False, id="full-width-digit"),
    pytest.param(synth.jira_project_key("payments").lower(), "key", False, id="key-lower"),
    pytest.param(
        synth.jira_project_key("payments").capitalize(), "key", False, id="key-capitalised"
    ),
    pytest.param("payments", "key", False, id="project-name"),
    pytest.param("PAYMENTS", "key", False, id="project-name-upper"),
]


# every segment with no credential and as the admin; the other credentials that resolve to no
# caller with the corpus's own project, by its key and by its id, the two segments whose answer
# anonymity decides
_ROLE_CASES = [
    pytest.param(headers.values[0], *segment.values, id=f"{segment.id}-{headers.id}")
    for headers in (*UNRESOLVABLE, pytest.param("admin", id="admin"))
    for segment in _ROLE_SEGMENTS
    if headers.id in ("no-credential", "admin") or segment.values[2]
]
assert "no-credential" in {headers.id for headers in UNRESOLVABLE}
assert sum(segment.values[2] for segment in _ROLE_SEGMENTS) == 2


@pytest.mark.parametrize("headers,segment,kind,found", _ROLE_CASES)
def test_jira_role_routes_find_a_project_by_its_key_as_written_or_its_id(
    client, admin_h, headers, segment, kind, found
):
    """A role read is the one Jira route that keeps refusing an anonymous caller, and which of the
    two refusals it gives is decided by the project: on the site where the key names a project
    anonymous can see it is 401, and on the site where it names nothing it is 404. Anonymous sees no
    Backlot project, so it is always the 404 here — the corpus's own project, by its key or its id,
    gets the answer a segment naming nothing would. The admin is the control: it reads the role by
    the project's key and its id, and gets the same 404 for every other segment. The 404 calls the
    segment an id or a key by the rule `_require_project` records."""
    if headers == "admin":
        headers = admin_h
    else:
        found = False
    paths = (f"/rest/api/3/project/{segment}/role", f"/rest/api/3/project/{segment}/role/10002")
    answered = {}
    for path in paths:
        r = client.get(f"/atlassian{path}", headers=headers)
        answered[path] = (r.status_code, None if r.status_code == 200 else r.json())
    refusal = {
        "errorMessages": [f"No project could be found with {kind} '{segment}'."],
        "errors": {},
    }
    assert answered == dict.fromkeys(paths, (200, None) if found else (404, refusal))


IE11 = "Mozilla/5.0 (Windows NT 6.1; Trident/7.0; rv:11.0) like Gecko"


@pytest.mark.parametrize(
    "user_agent, redirected",
    [
        (IE11, True),
        ("Trident/7.0; rv:11.0", True),
        # no version is checked
        *(
            (ua, True)
            for ua in ("Trident/6.0; rv:11.0", "Trident/77.77; rv:11.0", "Trident/7.0; rv:1.1")
        ),
        # a substring: what stands around it does not matter
        *(
            (ua, True)
            for ua in (
                "Trident/7.0; rv:11.0x",
                "xTrident/7.0; rv:11.0",
                "Trident/7.0; rv:11.0, curl/8",
            )
        ),
        # each version is digits, a dot, digits, and exactly `; ` stands between them
        *(
            (ua, False)
            for ua in (
                *("Trident/7.0", "rv:11.0", "rv:11.0 Trident/7.0;", "Trident/7; rv:11.0"),
                *("Trident/7.0.1; rv:11.0", "Trident/7.0; rv:11", "Trident/7.0; Rv:11.0"),
                *("Trident/7.0;rv:11.0", "Trident/7.0;  rv:11.0", "Trident/7.0; foo; rv:11.0"),
                *("trident/7.0; rv:11.0", "TRIDENT/7.0; rv:11.0"),
            )
        ),
        # real IE11 on a touch device, IE10, Firefox and curl
        ("Mozilla/5.0 (Windows NT 10.0; Trident/7.0; Touch; rv:11.0) like Gecko", False),
        ("Mozilla/5.0 (compatible; MSIE 10.0; Windows NT 6.1; Trident/6.0)", False),
        ("Mozilla/5.0 (Windows NT 6.1; rv:11.0) Gecko/20100101 Firefox/11.0", False),
        ("curl/8", False),
    ],
)
def test_jira_redirects_internet_explorer_11_by_its_user_agent(client, user_agent, redirected):
    """Rows drawn from the 70 `User-Agent` values measured on a Jira Cloud site, each as
    ``errors.atlassian.is_unsupported_browser`` decides it."""
    r = client.get(
        "/atlassian/rest/api/3/serverInfo",
        headers={"User-Agent": user_agent},
        follow_redirects=False,
    )
    assert r.status_code == (302 if redirected else 200), user_agent


def test_jira_redirects_internet_explorer_11_ahead_of_what_it_answers(client, admin_h):
    """Jira answers IE11 with a 302 to its unsupported-browser page in place of what each row
    would get, a `HEAD` included, with a credential that works and with none, and on a path whose
    slashes are doubled (``main.redirect_an_unsupported_browser_off_jira`` lists the answers)."""
    ua = {"User-Agent": IE11}
    unsortable = {"Accept": "application/json;Q=abc, text/plain"}
    requests = [
        ("GET", "/rest/api/3/serverInfo?cb=1", {}),
        ("GET", "/rest/api/3/project/search", admin_h),
        ("GET", "/rest/api/2/serverInfo", {"Accept": "application/xml"}),
        ("POST", "/rest/api/3/search/jql", {**admin_h, "Content-Type": "text/plain"}),
        ("GET", "/rest/agile/1.0/board", admin_h),
        ("GET", "/rest/nope/thing", {}),
        ("OPTIONS", "/rest/api/3/serverInfo", {}),
        ("HEAD", "/rest/api/3/serverInfo", {}),
        ("GET", "/rest/api/3/serverInfo", unsortable),
        ("OPTIONS", "/rest/api/3/serverInfo", unsortable),
        ("GET", "//rest/api/3/serverInfo", {}),
    ]
    for method, path, headers in requests:
        r = client.request(
            method, f"/atlassian{path}", headers={**headers, **ua}, follow_redirects=False
        )
        assert r.status_code == 302, (method, path)
        assert r.headers["location"] == "http://testserver/unsupported-browser.jsp", path
        assert r.content == b"", path
        if method != "HEAD":
            assert r.headers["content-length"] == "0", path
        assert "content-type" not in r.headers, path
        assert r.headers["timing-allow-origin"] == "*" and "x-arequestid" in r.headers, path
        assert r.headers["x-content-type-options"] == "nosniff", path
        for absent in ("cache-control", "x-aaccountid", "x-ratelimit-limit"):
            assert absent not in r.headers, (path, absent)


def test_jira_reads_only_the_first_user_agent_and_redirects_nothing_but_jira(client, admin_h):
    """Two `User-Agent` headers: only the first decides, so IE11 then curl redirects and curl then
    IE11 is served, as are the two halves sent apart. Confluence answers IE11 as any client, as does
    `//atlassian/…`, a path of Backlot's own (``errors.atlassian.owns``), and the Connect-token 403
    stands ahead of the redirect (``main.redirect_an_unsupported_browser_off_jira``)."""
    url = "/atlassian/rest/api/3/serverInfo"

    def status(*agents, extra=()):
        headers = [*(("User-Agent", a) for a in agents), *extra]
        return client.get(url, headers=headers, follow_redirects=False).status_code

    assert status(IE11, "curl/8") == 302
    assert status("curl/8", IE11) == 200
    assert status("Trident/7.0;", "rv:11.0") == 200
    assert status(IE11, extra=[("Authorization", "Bearer garbage")]) == 403
    wiki = client.get("/atlassian/wiki/rest/api/space", headers={**admin_h, "User-Agent": IE11})
    assert wiki.status_code == 200
    # sent as a whole URL: httpx takes the `atlassian` of `//atlassian/…` for a host
    doubled = {}
    for agent in (IE11, "curl/8"):
        r = client.get(
            f"http://testserver/{url}", headers={"User-Agent": agent}, follow_redirects=False
        )
        doubled[agent] = (r.status_code, r.content)
    assert doubled == dict.fromkeys((IE11, "curl/8"), (404, b'{"detail":"Not Found"}'))


def test_jira_refuses_a_bearer_it_cannot_read_as_a_connect_token(client):
    """A bearer is not the Basic pair: Jira does not go anonymous for one it cannot resolve, it
    refuses with 403 and a body that is neither API's envelope. A Backlot token is an opaque
    string with no dots, which is the shape that draws this — measured with `usr-…` itself, and
    with `bogustoken123` and `a.b.c`, on both sites on 2026-09-04."""
    r = client.get(
        "/atlassian/rest/api/3/project/search", headers={"Authorization": "Bearer usr-nope"}
    )
    assert r.status_code == 403
    # The whole body, not a subset: this one route answers with a single `error` key, where a Jira
    # refusal in its own envelope (``errors.atlassian._jira_envelope``) carries `errorMessages` and
    # `errors`. Byte for byte, spelled as ``backlot.main.refuse_a_bearer_jira_cannot_read`` says
    # real spells it.
    assert r.content == b'{"error": "Failed to parse Connect Session Auth Token"}'
    # No Seraph header either — that one reports a failed Basic username, and this is not one.
    assert "x-seraph-loginreason" not in r.headers
    # The gateway's own headers and none of Jira's (``backlot.routers.atlassian._gateway_headers``).
    assert r.headers["atl-traceid"] == r.headers["atl-request-id"].replace("-", "")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-xss-protection"] == "1; mode=block"
    for absent in (
        "x-arequestid",
        "cache-control",
        "timing-allow-origin",
        "x-aaccountid",
        "x-ratelimit-limit",
    ):
        assert absent not in r.headers, absent
    # And it is refused ahead of the route: serverInfo needs no credential and still answers 403,
    # which is why the check is not in the caller helper. The tokens are spellings
    # ``backlot.auth.atlassian_bearer_token`` reads.
    for token in (
        *("usr-nope", "a\tb", "a,b", "a.b", "\tusr-nope", "\t\tusr-nope"),
        *("\x85a", "\xa0a", "\x85", "\xa0", "\xa0\xa0"),
    ):
        info = sent_as(
            client, "GET", "/atlassian/rest/api/3/serverInfo", {"Authorization": f"Bearer {token}"}
        )
        assert info.status_code == 403 and info.json() == {
            "error": errors_atlassian.CONNECT_TOKEN_UNREADABLE
        }, token


def test_jira_answers_a_jwt_shaped_bearer_with_the_403_too(client):
    """The one disclosed divergence, pinned so it cannot drift into an accident. A bearer shaped
    like a complete signed JWS is READ by the real gateway and then rejected — `401 text/html`
    "Client must be authenticated to access this resource." on both sites — where every incomplete
    shape draws the 403. Backlot issues no JWT-shaped token, and reproducing Atlassian Connect's
    accept boundary would mean inventing the space between the shapes measured, so this answers the
    403. If `auth.atlassian_bearer_unreadable` ever grows a shape check, this is what says so."""
    jws = "eyJhbGciOiJIUzI1NiJ9.eyJpc3MiOiJ4In0.c2ln"
    r = client.get(
        "/atlassian/rest/api/3/project/search", headers={"Authorization": f"Bearer {jws}"}
    )
    assert r.status_code == 403
    assert r.json() == {"error": errors_atlassian.CONNECT_TOKEN_UNREADABLE}
    # Confluence answers a JWT-shaped bearer with its own 403, which real does too.
    conf = client.get("/atlassian/wiki/rest/api/space", headers={"Authorization": f"Bearer {jws}"})
    assert conf.status_code == 403
    assert conf.json()["message"] == errors_atlassian.CONFLUENCE_FORBIDDEN


def test_jira_refuses_a_bearer_it_cannot_read_on_rest_and_a_run_of_slashes(client):
    refused = (403, {"error": errors_atlassian.CONNECT_TOKEN_UNREADABLE})
    no_endpoint = (
        404,
        {
            "type": "about:blank",
            "title": "Not Found",
            "status": 404,
            "detail": "No endpoint GET /rest.",
            "instance": "/rest",
        },
    )
    not_found = (404, {"detail": "Not Found"})
    expected = {
        # a run of slashes under the mount, which the gateway reads as one
        # (``backlot.main.refuse_a_bearer_jira_cannot_read``), and the same paths with no credential
        # as the control
        ("/atlassian//rest/api/3/serverInfo", "Bearer garbage"): refused,
        ("/atlassian///rest/api/3/serverInfo", "Bearer garbage"): refused,
        ("/atlassian//rest/api/3/serverInfo", None): (200, None),
        ("/atlassian///rest/api/3/serverInfo", None): (200, None),
        # `/rest` itself, after one slash and after a run of them, with a bearer and with none
        ("/atlassian/rest", "Bearer garbage"): refused,
        ("/atlassian//rest", "Bearer garbage"): refused,
        ("/atlassian///rest", "Bearer garbage"): refused,
        ("/atlassian/rest", None): no_endpoint,
        ("/atlassian//rest", None): no_endpoint,
        ("/atlassian///rest", None): no_endpoint,
        # the mount doubled, a path of Backlot's own (``errors.atlassian.owns``) with a bearer as
        # with none, sent as a whole URL: httpx takes the `atlassian` of `//atlassian/…` for a host
        ("http://testserver//atlassian/rest/api/3/serverInfo", "Bearer garbage"): not_found,
        ("http://testserver//atlassian/rest/api/3/serverInfo", None): not_found,
    }
    answered = {}
    for url, authorization in expected:
        r = client.get(url, headers={"Authorization": authorization} if authorization else {})
        answered[url, authorization] = (r.status_code, None if r.status_code == 200 else r.json())
    assert answered == expected


def test_jira_refuses_a_bearer_it_cannot_read_outside_rest_too(client):
    """Each request in the table is refused with an unreadable bearer and answered as itself
    with none, and a `GET` on each path after it is answered with the bearer exactly as with
    none."""
    refused = (403, errors_atlassian.connect_token_answer(None)[1])
    expected = {
        ("GET", "/atlassian/", "bearer"): refused,
        ("GET", "/atlassian/", None): (302, None),
        ("GET", "/atlassian/browse", "bearer"): refused,
        ("GET", "/atlassian/browse", None): (200, None),
        ("GET", "/atlassian/jira", "bearer"): refused,
        ("GET", "/atlassian/jira", None): (404, None),
        ("GET", "/atlassian/foo", "bearer"): refused,
        ("GET", "/atlassian/foo", None): (404, None),
        ("GET", "/atlassian/res", "bearer"): refused,
        ("GET", "/atlassian/res", None): (404, None),
        ("GET", "/atlassian/xrest", "bearer"): refused,
        ("GET", "/atlassian/xrest", None): (404, None),
        ("GET", "/atlassian/restx", "bearer"): refused,
        ("GET", "/atlassian/restx", None): (404, None),
        ("GET", "/atlassian/Rest", "bearer"): refused,
        ("GET", "/atlassian/Rest", None): (404, None),
        ("GET", "/atlassian/ex/jira/x", "bearer"): refused,
        ("GET", "/atlassian/ex/jira/x", None): (404, None),
        ("GET", "/atlassian/browse%2F", "bearer"): refused,
        ("GET", "/atlassian/browse%2F", None): (200, None),
        ("HEAD", "/atlassian/browse/", "bearer"): (403, b""),
        ("HEAD", "/atlassian/browse/", None): (200, None),
        ("POST", "/atlassian/browse/", "bearer"): refused,
        ("POST", "/atlassian/browse/", None): (200, None),
        ("PUT", "/atlassian/browse/", "bearer"): refused,
        ("PUT", "/atlassian/browse/", None): (200, None),
        ("DELETE", "/atlassian/browse/", "bearer"): refused,
        ("DELETE", "/atlassian/browse/", None): (200, None),
    }
    answered = {}
    for method, url, authorization in expected:
        headers = {"Authorization": "Bearer usr-nope"} if authorization else {}
        r = client.request(method, url, headers=headers, follow_redirects=False)
        answered[method, url, authorization] = (
            r.status_code,
            r.content if r.status_code == 403 else None,
        )
    assert answered == expected
    for path in (
        "/browse/",
        "/browse/x",
        "/Browse/",
        "/brows%65/x",
        "/wiki",
        "/wiki/",
        "/wiki/nope",
        "/wikix",
        "/Wiki/nope",
        "/wiki%2Fnope",
    ):
        url = f"/atlassian{path}"
        with_bearer = client.get(
            url, headers={"Authorization": "Bearer usr-nope"}, follow_redirects=False
        )
        without = client.get(url, follow_redirects=False)
        assert (with_bearer.status_code, with_bearer.content) == (
            without.status_code,
            without.content,
        ), path


_SCHEMES = [
    "bearer usr-nope",
    "BEARER usr-nope",
    "token usr-nope",
    "OAuth usr-nope",
    "Bearer  usr-nope",
    "Bearer\tusr-nope",
    "Bearer",
    # a space in the token, which the gateway does not read past
    "Bearer a b",
    "Bearer \t usr-nope",
    "Bearer a  b",
    "Bearer a b c",
    # the header's ends, as ``backlot.auth.atlassian_bearer_token`` trims them
    "Bearer \t",
    "\x85Bearer usr-nope",
    "\xa0Bearer usr-nope",
]


def test_jira_reads_an_unrecognised_scheme_as_no_credential(client):
    """The 403 above is for a credential the site READ. A spelling it does not read is not a
    credential at all, and the request is the anonymous one — which is how each spelling was told
    apart on the real sites in the first place (403 = read, 200 = not read)."""
    path = "/atlassian/rest/api/3/project/search"
    answers = {h: sent_as(client, "GET", path, {"Authorization": h}) for h in _SCHEMES}
    answers = {h: (r.status_code, r.json()["values"]) for h, r in answers.items()}
    assert answers == dict.fromkeys(_SCHEMES, (200, []))


def test_atlassian_still_authenticates_the_bearer_spelling_it_does_read(client, tokens_yaml):
    """The strict parser must not cost the working credential: `Bearer <token>` is what
    mcp-atlassian sends for an admin, and both APIs answer it."""
    h = {"Authorization": f"Bearer {tokens_yaml['admin_token']}"}
    assert client.get("/atlassian/rest/api/3/project/search", headers=h).json()["values"]
    assert client.get("/atlassian/wiki/rest/api/space", headers=h).status_code == 200


def test_confluence_refuses_an_unreadable_bearer_with_its_own_403_not_jiras(client):
    """Confluence answers a bearer it cannot resolve with the same 403 envelope it gives a failed
    pair — the refusal is keyed on the credential failing, not on which scheme carried it. Jira's
    single-key Connect body does not appear on this side. Measured on both sites, for an opaque
    token and for a JWT-shaped one."""
    r = client.get("/atlassian/wiki/rest/api/space", headers={"Authorization": "Bearer usr-nope"})
    assert r.status_code == 403
    assert r.json()["message"] == errors_atlassian.CONFLUENCE_FORBIDDEN


@pytest.mark.parametrize("headers", UNRESOLVABLE)
def test_confluence_refuses_an_unresolvable_credential_with_its_own_403(client, headers):
    """Confluence does not process an anonymous caller the way Jira does: it rejects the request
    outright, with a 403 in its own envelope, whether the credential failed or was never sent. The
    body is real's to the byte, two members; `search` gives the other anonymous 403, in its own
    words (``backlot.routers.atlassian._confluence_caller``)."""
    forbidden, not_permitted = (
        errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,
        errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,
    )
    for path, body in (
        ("/wiki/rest/api/space", forbidden),
        ("/wiki/rest/api/space/ENG", forbidden),
        ("/wiki/rest/api/content/1", forbidden),
        ("/wiki/rest/api/content/1/label", forbidden),
        ("/wiki/rest/api/content/1/child/attachment?limit=abc", forbidden),
        ("/wiki/rest/api/search?cql=type%3Dpage", not_permitted),
    ):
        r = client.get(f"/atlassian{path}", headers=headers)
        assert r.status_code == 403, path
        assert r.headers["content-type"] == "application/json", path
        assert r.content == body, path


@pytest.mark.parametrize(
    "raw",
    ["nobody@example.com:", ":wrongtoken", ":", "nobody@example.com", "nobody@example.com:a:b"],
)
def test_confluence_answers_401_to_a_basic_credential_it_cannot_parse(client, raw):
    """Confluence's 403 is for a credential it read and rejected. A Basic value that is not one
    non-empty user and one non-empty password separated by a single colon is not one it can read,
    and that is Tomcat's 401 page carrying the site's own OAuth realm — measured on both sites
    for each shape below, and for a value that is not base64 at all."""
    r = client.get("/atlassian/wiki/rest/api/space", headers=_basic(raw))
    assert r.status_code == 401
    assert r.headers["content-type"] == errors_atlassian.TOMCAT_MEDIA_TYPE
    assert r.headers["content-language"] == "en"
    # The literal title, not ``tomcat_page``'s output alone: comparing the body against the same
    # template the router emits passes whatever that template says, and its title is the measured
    # part — the page real answers with.
    assert "<title>HTTP Status 401 – Unauthorized</title>" in r.text
    assert r.text == errors_atlassian.tomcat_page(401)
    assert r.headers["www-authenticate"] == 'OAuth realm="http%3A%2F%2Ftestserver%2Fwiki"'


def test_jira_reports_a_failed_credential_in_the_seraph_header(client):
    """Jira answers a failed credential anonymously but still says one was presented, on every
    response including the 200s. The header is keyed on the username: a value carrying a non-empty
    user before its first colon gets it, and one without a colon, or with an empty user, does not
    — neither does a request that sent no credential at all."""
    answers = {}
    for path in ("/rest/api/3/project/search", "/rest/nope", "/rest", "//rest", "///rest"):
        r = client.get(f"/atlassian{path}", headers=FAILED_PAIR)
        answers[path] = (r.status_code, r.headers.get("x-seraph-loginreason"))
    assert answers == {
        "/rest/api/3/project/search": (200, "AUTHENTICATED_FAILED"),
        "/rest/nope": (404, "AUTHENTICATED_FAILED"),
        "/rest": (404, "AUTHENTICATED_FAILED"),
        "//rest": (404, "AUTHENTICATED_FAILED"),
        "///rest": (404, "AUTHENTICATED_FAILED"),
    }
    for headers in ({}, _basic(":wrongtoken"), _basic("nobody@example.com")):
        answer = client.get("/atlassian/rest/api/3/project/search", headers=headers)
        assert "x-seraph-loginreason" not in answer.headers
    # Confluence carries no Seraph header on any of its answers.
    refused = client.get("/atlassian/wiki/rest/api/space", headers=FAILED_PAIR)
    assert "x-seraph-loginreason" not in refused.headers
    # The site's web pages carry the header too, `/wikix` among them rather than Confluence's.
    # Each row is a path and whether the failed pair was sent, with the status, media type and
    # header real answered on Jira Cloud on 2026-11-19 (UTC).
    page, seraph = "text/html;charset=utf-8", "AUTHENTICATED_FAILED"
    pages = {
        ("/atlassian/restx", True): (404, page, seraph),
        ("/atlassian/foo", True): (404, page, seraph),
        ("/atlassian/ex/jira/x", True): (404, page, seraph),
        ("/atlassian/Rest", True): (404, page, seraph),
        ("/atlassian/wikix", True): (404, page, seraph),
        ("/atlassian/browse", True): (200, "text/html;charset=UTF-8", seraph),
        ("/atlassian/", True): (302, None, seraph),
        ("/atlassian/rest/nope", True): (404, "application/problem+json;charset=UTF-8", seraph),
        ("/atlassian/wiki/nope", True): (302, None, None),
        ("/atlassian/foo", False): (404, page, None),
        ("/atlassian/restx", False): (404, page, None),
    }
    answered = {}
    for path, failed in pages:
        r = client.get(path, headers=FAILED_PAIR if failed else {}, follow_redirects=False)
        answered[path, failed] = (
            r.status_code,
            r.headers.get("content-type"),
            r.headers.get("x-seraph-loginreason"),
        )
    assert answered == pages


def test_atlassian_error_keeps_the_atlassian_error_envelope(client):
    """Atlassian clients parse the error body as Atlassian Cloud's envelope (Confluence's
    raise_for_status reads ``response.json()["message"]``), so an error there is not FastAPI's
    ``{"detail": ...}`` — see backlot.errors.atlassian. Confluence's 403 carries the two members
    ``errors.atlassian.CONFLUENCE_FORBIDDEN_BODY`` records and no more."""
    r = client.get("/atlassian/wiki/rest/api/space")
    assert r.status_code == 403
    body = r.json()
    # Once against the vendor's own wording rather than against the constant, for the reason given
    # in test_confluence_answers_401_to_a_basic_credential_it_cannot_parse; the other sites compare
    # the constant, which pins that the router reaches for the right one.
    assert body["message"] == (
        "com.atlassian.confluence.mvc.rest.common.exception.StacklessResponseStatusException: "
        '403 FORBIDDEN "Request rejected because caller cannot access Confluence"'
    )
    assert sorted(body) == ["message", "statusCode"]
    assert body["statusCode"] == 403


def test_jira_serverinfo_answers_reals_fifteen_members_on_v2_and_v3(client, admin_h):
    # the `jira` PyPI client (used by llama-index's JiraReader) probes serverInfo under
    # /rest/api/2 on connect, so v2 serves the v3 handler's answer; the members are the ones
    # `jira_server_info` records.
    v2 = client.get("/atlassian/rest/api/2/serverInfo", headers=admin_h).json()
    v3 = client.get("/atlassian/rest/api/3/serverInfo", headers=admin_h).json()
    assert list(v2.items()) == list(v3.items())
    assert list(v3) == [
        "baseUrl",
        "displayUrl",
        "displayUrlServicedeskHelpCenter",
        "displayUrlCSMHelpSeeker",
        "displayUrlConfluence",
        "version",
        "versionNumbers",
        "deploymentType",
        "buildNumber",
        "buildDate",
        "serverTime",
        "scmInfo",
        "serverTitle",
        "defaultLocale",
        "serverTimeZone",
    ]
    site = v3["baseUrl"]
    synthesized = {k: v3.pop(k) for k in ("buildDate", "serverTime", "scmInfo")}
    assert v3 == {
        "baseUrl": site,
        "displayUrl": site,
        "displayUrlServicedeskHelpCenter": site,
        "displayUrlCSMHelpSeeker": site,
        "displayUrlConfluence": site,
        "version": "1001.0.0-SNAPSHOT",
        "versionNumbers": [1001, 0, 0],
        "deploymentType": "Cloud",
        "buildNumber": 100294,
        "serverTitle": "Jira",
        "defaultLocale": {"locale": "en_US"},
        "serverTimeZone": "Etc/UTC",
    }
    assert re.fullmatch(r"[0-9a-f]{40}", synthesized["scmInfo"])
    built = synthesized["buildDate"]
    stamp = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d{4}"
    assert re.fullmatch(stamp, built)
    assert re.fullmatch(stamp, synthesized["serverTime"])
    served = datetime.strptime(synthesized["serverTime"], "%Y-%m-%dT%H:%M:%S.%f%z")
    assert datetime.strptime(built, "%Y-%m-%dT%H:%M:%S.%f%z") < served


def test_jira_search_filtered_by_project(client, admin_h):
    from backlot import synth

    # literal project name (a legitimate JQL project= token) narrows to that project's issues
    by_name = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project = payments", "fields": "summary,project"},
    ).json()
    titles = {i["fields"]["summary"] for i in by_name["issues"]}
    assert titles == {
        "SEV2: checkout latency spike",
        "Write postmortem for the SEV2",
        "Personal task: rotate my API keys",
    }

    # the synthesized (hash-suffixed) project key resolves to the same project
    synth_key = synth.jira_project_key("payments")
    by_key = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": f"project = {synth_key}", "fields": "summary,project"},
    ).json()
    assert {i["fields"]["summary"] for i in by_key["issues"]} == titles

    # "payments" carries no provided key in the SAMPLE corpus, so its served issue-key prefix IS
    # the synthesized one above -- the served spelling resolves...
    served_key = by_key["issues"][0]["key"]
    assert served_key.startswith(synth_key + "-")
    report = client.get(
        f"/atlassian/rest/api/3/issue/{served_key}", headers=admin_h, params={"fields": "project"}
    )
    assert report.status_code == 200, report.text
    # ...but the literal container NAME as an issue-key prefix does not, even though it resolves
    # perfectly well as a JQL project TOKEN just above: `_jira_container_for_key`'s three-way
    # tolerance (provided prefix / synthesized key / literal name) is a deliberate affordance for
    # the project token, where real Jira's own pickers accept any of the three. Reusing it for
    # ISSUE-KEY resolution would give every project two extra namespaces to answer at. Real Jira
    # 404s
    # `/issue/payments-7` (the container's bare name, not its key) exactly like this.
    suffix = served_key.rsplit("-", 1)[1]
    aliased = client.get(f"/atlassian/rest/api/3/issue/payments-{suffix}", headers=admin_h)
    assert aliased.status_code == 404

    # an issue's `fields.project`, from `issue/{key}` and from `search/jql` alike, lists `self`
    # first and ends it in the project's `id`
    project = report.json()["fields"]["project"]
    assert project["self"] == f"http://testserver/rest/api/3/project/{project['id']}"
    expected_fields = ["self", "id", "key", "name", "projectTypeKey", "simplified", "avatarUrls"]
    assert list(project) == expected_fields
    assert [list(issue["fields"]["project"].items()) for issue in by_key["issues"]] == [
        list(project.items())
    ] * len(by_key["issues"])

    # an unresolvable project is strict: zero results, not the unfiltered corpus
    bogus = client.get(
        "/atlassian/rest/api/3/search/jql", headers=admin_h, params={"jql": "project = BOGUS_NOPE"}
    ).json()
    assert bogus["issues"] == [] and bogus["isLast"] is True

    # a jql with no project clause at all -> unfiltered (same three issues here, since payments
    # is the only Jira project in the SAMPLE corpus -- the earlier assertions are what prove
    # filtering, not this equality). It still has to RESTRICT, or real refuses it: an empty jql,
    # and an `ORDER BY` alone, are both the unbounded refusal -- see
    # test_jira_search_reads_a_jql_as_real_does.
    unfiltered = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project is not EMPTY", "fields": "summary,project"},
    ).json()
    assert {i["fields"]["summary"] for i in unfiltered["issues"]} == titles


def test_jira_search_orders_the_match_set_before_paging(tmp_path):
    """Each row appends a clause to 'project = PAY' and lists the keys in page order.
    See store._jira_order_by for the measurements of statuses, aliases, and tie order.
    """
    corpus = [
        {
            "source_type": "jira",
            "key": f"PAY-{number}",
            "project": "pay",
            "title": title,
            "content": "Relevant payment work",
            "author_email": "owner@example.com",
            "assignee": "owner@example.com",
            "status": status,
            "created": f"2026-02-{created:02}T00:00:00Z",
            "updated": f"2026-03-{updated:02}T00:00:00Z",
        }
        for number, title, status, created, updated in (
            (1, "Payment 1", "To Do", 2, 3),
            (2, "Payment 2", "To Do", 3, 1),
            (10, "payment 10", "In Progress", 1, 2),
        )
    ]
    rows = [
        ("", [2, 1, 10]),
        (" ORDER BY created", [2, 1, 10]),
        (" order by created asc", [10, 1, 2]),
        (' ORDER BY "updated" ASC', [2, 10, 1]),
        (" ORDER BY key ASC", [1, 2, 10]),
        (" ORDER BY key DESC", [10, 2, 1]),
        (" ORDER BY issueKey ASC", [1, 2, 10]),
        (" ORDER BY workItemKey DESC", [10, 2, 1]),
        (" ORDER BY createdDate ASC", [10, 1, 2]),
        (" ORDER BY updatedDate ASC", [2, 10, 1]),
        (" ORDER BY status ASC, key DESC", [2, 1, 10]),
        (" ORDER BY status ASC", [2, 1, 10]),
        (" ORDER BY status DESC", [10, 2, 1]),
        (" ORDER BY status", [10, 2, 1]),
        (" ORDER BY summary ASC", [1, 10, 2]),
        (" ORDER BY summary DESC", [2, 10, 1]),
        (" ORDER BY summary", [1, 10, 2]),
        (" ORDER BY nosuch", [2, 1, 10]),
        (" AND summary ~ Payment ORDER BY key DESC", [10, 2, 1]),
        (" AND assignee is not EMPTY ORDER BY key ASC", [1, 2, 10]),
        (" AND key != PAY-1 ORDER BY key DESC", [10, 2]),
        (" AND summary ~ Payment AND issuekey in (PAY-1, PAY-10) ORDER BY key DESC", [10, 1]),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        headers = {"Authorization": f"Bearer {token}"}
        answers = {}
        for suffix, _ in rows:
            params = {"jql": f"project = PAY{suffix}", "maxResults": 1, "fields": "summary"}
            pages = []
            for _ in corpus:
                response = client.get(
                    "/atlassian/rest/api/3/search/jql", headers=headers, params=params
                )
                page = response.json()
                pages.append(
                    (response.status_code, [issue["key"] for issue in page.get("issues", [])])
                )
                if page.get("isLast") or "nextPageToken" not in page:
                    break
                params["nextPageToken"] = page["nextPageToken"]
            answers[suffix] = (pages, page.get("isLast"))
    expected = {
        suffix: ([(200, [f"PAY-{number}"]) for number in keys], True) for suffix, keys in rows
    }
    assert answers == expected


def test_jira_search_filters_on_assignee_key_status_type_and_label_clauses(tmp_path):
    """Each row is a clause after `project = pay AND` and the summaries of the issues it keeps; what
    each clause was measured to keep is at `_person_from_jql`, `_key_from_jql`, `_name_from_jql`,
    `_labels_from_jql` and `_members_from_jql`. Ann created two issues and bo one; cy reported
    bo's, and the other two name no reporter, so they are served with their creator. Ann's issue is
    `High`, bo's `Highest`, and the third states no priority, so it is served as `Medium`. Ann's
    issue has no resolution, the component export and the fix version V1; bo's is `Won't Do` with
    export and ingest and no fix version; the third is `Done` with no component and V2. In a row,
    `{ann_key}`, `{bo_key}`, `{ann_id}` and `{bo_id}` are the served keys and ids of ann's and bo's
    issues, `{ann_key_lower}` is ann's key in lower case and `{ann_key_zero}` the same key with a
    zero before its number, `{todo_id}`, `{task_id}` and `{high_id}` are the ids of the status, the
    type and the priority ann's issue serves, `{done_id}`, `{export_id}` and `{v2_id}` the ids
    served for `Done`, export and V2, and `{ann}` is ann's account id."""
    corpus = [
        {
            "source_type": "jira",
            "doc_id": doc_id,
            "project": "pay",
            "title": title,
            "content": "c",
            "author_email": assignee or "ann.lee@x.com",
            "status": status,
            "issuetype": issuetype,
            "labels": {"j1": ["v2", "security"], "j3": ["status"]}.get(doc_id, []),
            "components": {"j1": ["export"], "j2": ["export", "ingest"]}.get(doc_id, []),
            "fix_versions": {"j1": ["V1"], "j3": ["V2"]}.get(doc_id, []),
            **({"resolution": {"j2": "Won't Do", "j3": "Done"}[doc_id]} if doc_id != "j1" else {}),
            **({"assignee": assignee} if assignee else {}),
            **({"priority": priority} if priority else {}),
            **({"reporter": "cy.ray@x.com"} if doc_id == "j2" else {}),
            **({"content": "the creator is null"} if doc_id == "j1" else {}),
        }
        for doc_id, title, assignee, status, issuetype, priority in (
            ("j1", "ann's", "ann.lee@x.com", "To Do", "Task", "High"),
            ("j2", "bo's", "bo.kim@x.com", "In Progress", "Bug", "Highest"),
            ("j3", "nobody's", None, "Done", "Task", None),
        )
    ]
    ann = synth.atlassian_account_id("ann.lee@x.com")
    bo = synth.atlassian_account_id("bo.kim@x.com")
    cy = synth.atlassian_account_id("cy.ray@x.com")
    rows = [
        (f"assignee = {ann}", ["ann's"]),
        (f'assignee = "{ann}"', ["ann's"]),
        (f"assignee = {ann.upper()}", []),
        ('assignee = "ANN.LEE@x.com"', ["ann's"]),
        ('assignee = "Ann Lee"', ["ann's"]),
        ('assignee = "ann lee"', ["ann's"]),
        ("assignee = nosuchuser", []),
        (f"assignee in ({ann}, {bo})", ["ann's", "bo's"]),
        ('assignee in ("Ann Lee", nosuchuser)', ["ann's"]),
        (f"assignee != {ann}", ["bo's"]),
        (f"assignee not in ({ann})", ["bo's"]),
        ("assignee is EMPTY", ["nobody's"]),
        ("assignee is not EMPTY", ["ann's", "bo's"]),
        ("assignee = EMPTY", ["nobody's"]),
        ("assignee = null", ["nobody's"]),
        ("assignee in (EMPTY)", ["nobody's"]),
        ('assignee = "EMPTY"', []),
        ("assignee in (currentUser())", ["bo's"]),
        ("assignee in (EMPTY, currentUser())", ["bo's", "nobody's"]),
        ("(assignee is EMPTY OR assignee is not EMPTY)", ["ann's", "bo's", "nobody's"]),
        (f"assignee = {ann} AND summary ~ ann", ["ann's"]),
        ("assignee = currentUser()", ["bo's"]),
        (f"reporter = {cy}", ["bo's"]),
        (f'reporter = "{cy}"', ["bo's"]),
        (f"reporter = {cy.upper()}", []),
        (f"reporter = {ann}", ["ann's", "nobody's"]),
        (f"reporter = {bo}", []),
        ('reporter = "CY.RAY@x.com"', ["bo's"]),
        ('reporter = "Cy Ray"', ["bo's"]),
        ('reporter = "cy ray"', ["bo's"]),
        ('reporter = "Cy"', []),
        ("reporter = nosuchuser", []),
        (f"reporter in ({cy}, {ann})", ["ann's", "bo's", "nobody's"]),
        ('reporter in ("Cy Ray", nosuchuser)', ["bo's"]),
        (f"reporter != {ann}", ["bo's"]),
        (f"reporter != {cy}", ["ann's", "nobody's"]),
        (f"reporter not in ({cy})", ["ann's", "nobody's"]),
        ("reporter != nobody", ["ann's", "bo's", "nobody's"]),
        ("reporter = nobody", []),
        ("reporter is EMPTY", []),
        ("reporter = EMPTY", []),
        ("reporter in (EMPTY)", []),
        ("reporter is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("reporter = currentUser()", []),
        ("reporter != currentUser()", ["ann's", "bo's", "nobody's"]),
        ("reporter in (currentUser(), nosuchuser)", []),
        (f"reporter = {cy} AND creator = {bo}", ["bo's"]),
        (f"reporter = {cy} AND creator = {ann}", []),
        (f"(reporter = {cy} OR reporter != {cy})", ["ann's", "bo's", "nobody's"]),
        ('"reporter" = "Cy Ray"', ["bo's"]),
        (f"creator = {bo}", ["bo's"]),
        (f'creator = "{bo}"', ["bo's"]),
        (f"creator = {bo.upper()}", []),
        (f"creator = {ann}", ["ann's", "nobody's"]),
        (f"creator = {cy}", []),
        ('creator = "BO.KIM@x.com"', ["bo's"]),
        ('creator = "Bo Kim"', ["bo's"]),
        ('creator = "bo kim"', ["bo's"]),
        ('creator = "Bo"', []),
        ("creator = nosuchuser", []),
        (f"creator in ({bo}, {ann})", ["ann's", "bo's", "nobody's"]),
        ('creator in ("Bo Kim", nosuchuser)', ["bo's"]),
        (f"creator != {ann}", ["bo's"]),
        (f"creator not in ({bo})", ["ann's", "nobody's"]),
        ("creator != nobody", ["ann's", "bo's", "nobody's"]),
        ("creator = nobody", []),
        ("creator is EMPTY", []),
        ("creator = EMPTY", []),
        ("creator is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("creator = currentUser()", ["bo's"]),
        ("creator in (currentUser())", ["bo's"]),
        ("creator != currentUser()", ["ann's", "nobody's"]),
        ("creator not in (currentUser())", ["ann's", "nobody's"]),
        ('"creator" = "Bo Kim"', ["bo's"]),
        (f"reporter != {ann} AND reporter != {cy}", []),
        ("creator is not EMPTY AND creator = currentUser()", ["bo's"]),
        (f"assignee is not EMPTY AND assignee = {ann}", ["ann's"]),
        # a clause beside a `NOT` is not read, and the words `text ~` searches for are no clause
        ("NOT (reporter = nobody)", ["ann's", "bo's", "nobody's"]),
        ("NOT creator = nobody", ["ann's", "bo's", "nobody's"]),
        ('text ~ "creator is null"', ["ann's"]),
        ("key = {ann_key}", ["ann's"]),
        ("key = {ann_key_lower}", ["ann's"]),
        ("issuekey = {ann_key}", ["ann's"]),
        ('key = "{ann_key}"', ["ann's"]),
        ("id = {ann_id}", ["ann's"]),
        ('id = "{ann_id}"', ["ann's"]),
        ("key = {ann_key_zero}", []),
        ("id = 0{ann_id}", []),
        ("key in ({ann_key}, {bo_key})", ["ann's", "bo's"]),
        ("key in ({ann_key_lower}, {bo_key})", ["ann's", "bo's"]),
        ("id in ({ann_id}, {bo_id})", ["ann's", "bo's"]),
        ("issuekey in ({ann_key}, {bo_key})", ["ann's", "bo's"]),
        ("key = PAY-99999", []),
        ("key = NOPE-1", []),
        ("key != {ann_key}", ["bo's", "nobody's"]),
        ("key != {ann_key_lower}", ["bo's", "nobody's"]),
        ("issuekey != {ann_key}", ["bo's", "nobody's"]),
        ("id != {ann_id}", ["bo's", "nobody's"]),
        ("key is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("key not in (NOPE-1)", ["ann's", "bo's", "nobody's"]),
        ("key not in ({ann_key})", ["bo's", "nobody's"]),
        ("key in ({ann_key}, {bo_key}) AND key != {bo_key}", ["ann's"]),
        ("key = {bo_key} AND assignee = {ann}", []),
        ("(key = {ann_key} OR key != {ann_key})", ["ann's", "bo's", "nobody's"]),
        ("key != {ann_key} ORDER BY key", ["bo's", "nobody's"]),
        ("key = {ann_key} AND key = {bo_key}", []),
        ("key = {ann_key} && key != {ann_key}", []),
        ("(key = {ann_key} || key != {ann_key})", ["ann's", "bo's", "nobody's"]),
        ("NOT (key = NOPE-1)", ["ann's", "bo's", "nobody's"]),
        ("!(key = NOPE-1)", ["ann's", "bo's", "nobody's"]),
        ('summary ~ "key = NOPE-1"', []),
        ('status = "To Do"', ["ann's"]),
        ('status = "to do"', ["ann's"]),
        ('status = "In Progress"', ["bo's"]),
        ("status = Done", ["nobody's"]),
        ('status in ("To Do", "In Progress")', ["ann's", "bo's"]),
        ('status != "To Do"', ["bo's", "nobody's"]),
        ('status = "No Such Status"', []),
        ("issuetype = Task", ["ann's", "nobody's"]),
        ("issuetype = Nope", []),
        ('status = "To Do" AND issuetype = Task', ["ann's"]),
        ("status = Done AND assignee is not EMPTY", []),
        ('status not in ("No Such Status")', ["ann's", "bo's", "nobody's"]),
        ('status not in ("To Do")', ["bo's", "nobody's"]),
        ("issuetype not in (Task)", ["bo's"]),
        ("type = Task", ["ann's", "nobody's"]),
        ("type != Task", ["bo's"]),
        ("workType = Task", ["ann's", "nobody's"]),
        ("WORKTYPE = task", ["ann's", "nobody's"]),
        ("worktype != Task", ["bo's"]),
        ('"workType" = Task', ["ann's", "nobody's"]),
        ("workType in (Task, Bug)", ["ann's", "bo's", "nobody's"]),
        ("workType not in (Task, Bug)", []),
        ("workType = Nope", []),
        ("workType = null", []),
        ("workType is EMPTY", []),
        ("workType is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ('status = "To Do" AND workType = Task', ["ann's"]),
        ("workType = Task AND type = Bug", []),
        ("workType = Task ORDER BY workType", ["ann's", "nobody's"]),
        ("workType = Task ORDER BY workType DESC", ["ann's", "nobody's"]),
        ('STATUS = "TO DO"', ["ann's"]),
        ('issuetype = "Tas\u212a"', ["ann's", "nobody's"]),
        ('status = "In Progre\u017fs"', []),
        ('status = " To Do"', []),
        ("status = {todo_id}", ["ann's"]),
        ('status = "{todo_id}"', ["ann's"]),
        ("issuetype = {task_id}", ["ann's", "nobody's"]),
        ("status = EMPTY", []),
        ("issuetype = null", []),
        ("status is EMPTY", []),
        ('status in ("To Do", EMPTY)', ["ann's"]),
        ("status != EMPTY", ["ann's", "bo's", "nobody's"]),
        ("status is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("status in (EMPTY)", []),
        ('status = "EMPTY"', []),
        ("issuetype is EMPTY", []),
        ("status != null", ["ann's", "bo's", "nobody's"]),
        ("status not in (EMPTY)", ["ann's", "bo's", "nobody's"]),
        ("status = 99999", []),
        ("status != {todo_id}", ["bo's", "nobody's"]),
        ("status not in ({todo_id})", ["bo's", "nobody's"]),
        ('status in ({todo_id}, "In Progress")', ["ann's", "bo's"]),
        ("type = {task_id}", ["ann's", "nobody's"]),
        ("type in (Bug, Nope)", ["bo's"]),
        ("type not in (Task)", ["bo's"]),
        ('status not in ("To Do") AND type = Task', ["nobody's"]),
        ("(status = Done OR status != Done)", ["ann's", "bo's", "nobody's"]),
        ('NOT (status = "No Such Status")', ["ann's", "bo's", "nobody's"]),
        ('"status" = "To Do"', ["ann's"]),
        ('"Status" = "In Progress"', ["bo's"]),
        ("'status' = \"In Progress\"", ["bo's"]),
        ('"status" != "To Do"', ["bo's", "nobody's"]),
        ('"issuetype" = Bug', ["bo's"]),
        ('"type" = Bug', ["bo's"]),
        ('"key" = {ann_key}', ["ann's"]),
        ('"issuekey" in ({ann_key}, {bo_key})', ["ann's", "bo's"]),
        ('"summary" ~ nobody', ["nobody's"]),
        ('"text" ~ nobody', ["nobody's"]),
        ('"assignee" is EMPTY', ["nobody's"]),
        ('"assignee" is not EMPTY', ["ann's", "bo's"]),
        ('("status" = Done OR "status" != Done)', ["ann's", "bo's", "nobody's"]),
        ('NOT ("status" = "No Such Status")', ["ann's", "bo's", "nobody's"]),
        ("priority = High", ["ann's"]),
        ("priority = high", ["ann's"]),
        ("priority = {high_id}", ["ann's"]),
        ('priority = "{high_id}"', ["ann's"]),
        ("priority = Medium", ["nobody's"]),
        ("priority in (High, Nope)", ["ann's"]),
        ("priority in (High, Highest)", ["ann's", "bo's"]),
        ("priority != Medium", ["ann's", "bo's"]),
        ("priority not in (High, Medium)", ["bo's"]),
        ("priority = Nope", []),
        ("priority is EMPTY", []),
        ("priority = EMPTY", []),
        ("priority != Nope", ["ann's", "bo's", "nobody's"]),
        ("priority is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("priority != EMPTY", ["ann's", "bo's", "nobody's"]),
        ("statusCategory = Done", ["nobody's"]),
        ("statusCategory = done", ["nobody's"]),
        ("statusCategory = Complete", ["nobody's"]),
        ("statusCategory = 3", ["nobody's"]),
        ("statusCategory in (Done, Nope)", ["nobody's"]),
        ('statusCategory = "In Progress"', ["bo's"]),
        ("statusCategory = indeterminate", ["bo's"]),
        ("statusCategory = 4", ["bo's"]),
        ("statusCategory = new", ["ann's"]),
        ("statusCategory = 2", ["ann's"]),
        ('statusCategory in ("To Do", Done)', ["ann's", "nobody's"]),
        ("statusCategory != Done", ["ann's", "bo's"]),
        ("statusCategory not in (Done)", ["ann's", "bo's"]),
        ("statusCategory = Nope", []),
        ("statusCategory is EMPTY", []),
        ("statusCategory = EMPTY", []),
        ("statusCategory != Nope", ["ann's", "bo's", "nobody's"]),
        ("statusCategory is not EMPTY", ["ann's", "bo's", "nobody's"]),
        ("statusCategory != EMPTY", ["ann's", "bo's", "nobody's"]),
        ("labels = V2", ["ann's"]),
        ('labels = "v2"', ["ann's"]),
        ("labels = v", []),
        ("labels in (v2, nosuch)", ["ann's"]),
        ("labels != v2", ["nobody's"]),
        ("labels not in (v2, status)", []),
        ("labels is EMPTY", ["bo's"]),
        ("labels is not EMPTY", ["ann's", "nobody's"]),
        ("labels = EMPTY", ["bo's"]),
        ("labels = null", ["bo's"]),
        ("labels = NULL", ["bo's"]),
        ("labels in (EMPTY)", ["bo's"]),
        ("labels in (nosuch, EMPTY)", ["bo's"]),
        ('labels = "EMPTY"', []),
        ("labels != EMPTY", ["ann's", "nobody's"]),
        ("labels = v2 AND labels = security", ["ann's"]),
        ("labels = v2 AND labels = status", []),
        ('labels = "status" AND "status" = Done', ["nobody's"]),
        ("resolution = Done", ["nobody's"]),
        ("resolution = done", ["nobody's"]),
        ("resolution = {done_id}", ["nobody's"]),
        ("resolution in (Done, Nope)", ["nobody's"]),
        ('resolution in (Done, "Won\'t Do")', ["bo's", "nobody's"]),
        ("resolution = Unresolved", ["ann's"]),
        ('resolution = "unresolved"', ["ann's"]),
        ("resolution is EMPTY", ["ann's"]),
        ("resolution = EMPTY", ["ann's"]),
        ("resolution in (Unresolved, Done)", ["ann's", "nobody's"]),
        ("resolution != Done", ["bo's"]),
        ("resolution not in (Done)", ["bo's"]),
        ("resolution not in (Unresolved, Done)", ["bo's"]),
        ("resolution != Unresolved", ["bo's", "nobody's"]),
        ("resolution is not EMPTY", ["bo's", "nobody's"]),
        ("resolution != Nope", ["bo's", "nobody's"]),
        ("resolution = Nope", []),
        ("component = export", ["ann's", "bo's"]),
        ("component = EXPORT", ["ann's", "bo's"]),
        ("component = {export_id}", ["ann's", "bo's"]),
        ("component in (ingest, Nope)", ["bo's"]),
        ("components = ingest", ["bo's"]),
        ("component in (ingest, EMPTY)", ["bo's", "nobody's"]),
        ("component is EMPTY", ["nobody's"]),
        ("component = EMPTY", ["nobody's"]),
        ("component != ingest", ["ann's"]),
        ("component not in (ingest)", ["ann's"]),
        ("component != Nope", ["ann's", "bo's"]),
        ("component is not EMPTY", ["ann's", "bo's"]),
        ("component = Nope", []),
        ('fixVersion = "V1"', ["ann's"]),
        ('fixVersion = "v1"', ["ann's"]),
        ('fixVersions = "V1"', ["ann's"]),
        ("fixVersion = {v2_id}", ["nobody's"]),
        ('fixVersion in ("V1", EMPTY)', ["ann's", "bo's"]),
        ("fixVersion is EMPTY", ["bo's"]),
        ('fixVersion != "V1"', ["nobody's"]),
        ('fixVersion not in ("V1", "V2")', []),
        ("fixVersion != nope", ["ann's", "nobody's"]),
        ("fixVersion is not EMPTY", ["ann's", "nobody's"]),
        ("fixVersion = nope", []),
        ("resolution = Done AND component is EMPTY", ["nobody's"]),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        tokens = {u["email"]: u["token"] for u in written["users"]}

        def titles(clause, token, **params):
            r = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "jql": f"project = pay AND {clause}",
                    "maxResults": 50,
                    "fields": "summary,status,issuetype,priority,resolution,components,fixVersions",
                    **params,
                },
            )
            assert r.status_code == 200, r.text
            return sorted(i["fields"]["summary"] for i in r.json()["issues"]), r.json()

        admin = written["admin_token"]
        served = {
            i["fields"]["summary"]: i
            for i in titles("(assignee is EMPTY OR assignee is not EMPTY)", admin)[1]["issues"]
        }
        names = {
            "ann": ann,
            "ann_key": served["ann's"]["key"],
            "ann_key_lower": served["ann's"]["key"].lower(),
            "ann_key_zero": served["ann's"]["key"].replace("-", "-0"),
            "ann_id": served["ann's"]["id"],
            "bo_key": served["bo's"]["key"],
            "bo_id": served["bo's"]["id"],
            "todo_id": served["ann's"]["fields"]["status"]["id"],
            "task_id": served["ann's"]["fields"]["issuetype"]["id"],
            "high_id": served["ann's"]["fields"]["priority"]["id"],
            "done_id": served["nobody's"]["fields"]["resolution"]["id"],
            "export_id": served["ann's"]["fields"]["components"][0]["id"],
            "v2_id": served["nobody's"]["fields"]["fixVersions"][0]["id"],
        }
        answers = {
            clause: titles(
                clause.format(**names),
                tokens["bo.kim@x.com"] if "currentUser" in clause else admin,
            )[0]
            for clause, _ in rows
        }
        assert answers == {clause: want for clause, want in rows}

        # the page is cut from what the clause keeps, so `isLast` and `nextPageToken` agree with it
        first, page = titles("assignee is not EMPTY", admin, maxResults=1)
        assert len(first) == 1 and page["isLast"] is False and page["nextPageToken"]
        token = page["nextPageToken"]
        second, page = titles("assignee is not EMPTY", admin, maxResults=1, nextPageToken=token)
        assert sorted(first + second) == ["ann's", "bo's"] and page["isLast"] is True
        key_clause = "key != {ann_key}".format(**names)
        first, page = titles(key_clause, admin, maxResults=1)
        assert len(first) == 1 and page["isLast"] is False and page["nextPageToken"]
        token = page["nextPageToken"]
        second, page = titles(key_clause, admin, maxResults=1, nextPageToken=token)
        assert sorted(first + second) == ["bo's", "nobody's"] and page["isLast"] is True


def test_jira_search_ranks_priorities_in_comparisons(tmp_path):
    """Each row is a comparison after `project = pay AND` and the summaries of the issues it keeps;
    the measurement and the rule the rows follow are at `_priority_rank_from_jql`. An issue's
    summary is the priority its record states, or `none` for the one that states none and is served
    as `Medium`, so each of the five ranked priorities is in the corpus, `High` once more spelt
    `high`, beside `Urgent`, which is none of them. In a row, `{medium_id}` and `{high_id}` are the
    ids of the priorities `Medium` and `high` serve."""
    corpus = [
        {
            "source_type": "jira",
            "doc_id": f"p{n}",
            "project": "pay",
            "title": priority or "none",
            "content": "c",
            "author_email": "ann.lee@x.com",
            "status": "To Do",
            "issuetype": "Task",
            **({"priority": priority} if priority else {}),
        }
        for n, priority in enumerate(
            ("Highest", "High", "high", "Medium", None, "Low", "Lowest", "Urgent")
        )
    ]
    rows = [
        ("priority > Medium", ["High", "Highest", "high"]),
        ("priority > {medium_id}", ["High", "Highest", "high"]),
        ("priority >= Medium", ["High", "Highest", "Medium", "high", "none"]),
        ("priority < Medium", ["Low", "Lowest"]),
        ("priority <= Medium", ["Low", "Lowest", "Medium", "none"]),
        ("priority > High", ["Highest"]),
        ("priority < Low", ["Lowest"]),
        ("priority >= {high_id}", ["High", "Highest", "high"]),
        ("priority < Highest AND priority > Medium", ["High", "high"]),
        ("priority = Urgent", ["Urgent"]),
        ("priority > Nope", []),
        ("priority ~ High", []),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        admin = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]

        def summaries(clause):
            r = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {admin}"},
                params={
                    "jql": f"project = pay AND {clause}",
                    "maxResults": 50,
                    "fields": "summary,priority",
                },
            )
            assert r.status_code == 200, r.text
            return {i["fields"]["summary"]: i["fields"]["priority"] for i in r.json()["issues"]}

        served = summaries("priority is not EMPTY")
        ids = {"medium_id": served["Medium"]["id"], "high_id": served["high"]["id"]}
        answers = {clause: sorted(summaries(clause.format(**ids))) for clause, _ in rows}
        assert answers == {clause: want for clause, want in rows}


def test_jira_search_filters_on_the_assignee_history_clauses(tmp_path, monkeypatch):
    """Each row is a clause after `project = pay AND` and the summaries of the issues it keeps in
    the order of `ORDER BY summary`, as bo, with `{bo}` bo's account id; what each was measured to
    keep is at `_assignee_history_from_jql`. `was bo's` and `never's` copy the two kinds of issue
    the measurement's six come to: an assignee that became bo and went back to nobody, and no
    assignee at all. The others are states the measurement did not have: `by id's` has that history
    written as account ids with no names, `reassigned` has a move from ann to bo, `created bo's`
    and `created ann's` were assigned when they were made and have no changelog, `ann then bo's`
    went from nobody to ann to bo in two changes, `other id's` has ann's account id beside bo's
    name, `unknown's` has an assignee named Unknown, `status only's` changes only its status (and
    has an entry with no items), `wrapped's` keeps its changelog as an object with `histories` and
    `junk's` as entries that are not changes, and `carol's` went from nobody to `{carol}`, Carol
    Day, an account no other row of the corpus names."""

    def history(*changes, field="assignee"):
        return [
            {
                "id": str(n),
                "created": f"2026-11-28T07:49:{30 + n}.222+0000",
                "items": [{"field": field, **change}],
            }
            for n, change in enumerate(changes, 1)
        ]

    bo = synth.atlassian_account_id("bo.kim@x.com")
    ann = synth.atlassian_account_id("ann.lee@x.com")
    carol = synth.atlassian_account_id("carol.day@x.com")
    no_one = {"from": None, "fromString": None}
    issue = {
        "source_type": "jira",
        "project": "pay",
        "content": "c",
        "author_email": "bo.kim@x.com",
        "issuetype": "Task",
        "status": "To Do",
        "created": "2026-11-28T07:40:00Z",
    }
    # title: its changelog, its assignee and its status
    issues = {
        "was bo's": (
            history(
                {**no_one, "toString": "Bo Kim"},
                {"fromString": "Bo Kim", "to": None, "toString": None},
            ),
            None,
            "To Do",
        ),
        "never's": (None, None, "To Do"),
        "by id's": (history({**no_one, "to": bo}, {"from": bo, "to": None}), None, "To Do"),
        "reassigned": (history({"from": ann, "to": bo}), "bo.kim@x.com", "To Do"),
        "created bo's": (None, "bo.kim@x.com", "Done"),
        "created ann's": (None, "ann.lee@x.com", "To Do"),
        "ann then bo's": (
            history(
                {**no_one, "to": ann, "toString": "Ann Lee"},
                {"from": ann, "fromString": "Ann Lee", "to": bo, "toString": "Bo Kim"},
            ),
            "bo.kim@x.com",
            "To Do",
        ),
        "other id's": (
            history({**no_one, "to": ann, "toString": "Bo Kim"}),
            "ann.lee@x.com",
            "To Do",
        ),
        "carol's": (history({**no_one, "to": carol, "toString": "Carol Day"}), None, "To Do"),
        "unknown's": (history({**no_one, "toString": "Unknown"}), None, "To Do"),
        "status only's": (
            [
                *history({"fromString": "To Do", "toString": "Done"}, field="status"),
                {"id": "9", "created": "2026-11-28T07:50:00.000+0000"},
            ],
            None,
            "To Do",
        ),
        "wrapped's": ({"histories": history({**no_one, "toString": "Bo Kim"})}, None, "To Do"),
        "junk's": (
            [
                None,
                {"items": None},
                {"items": [None, "assignee"]},
                *history({"fromString": 7, "toString": ["Bo Kim"]}),
            ],
            None,
            "To Do",
        ),
    }
    corpus = [
        {
            **issue,
            "doc_id": f"j{n}",
            "title": title,
            "status": status,
            **({"changelog": log} if log else {}),
            **({"assignee": assignee} if assignee else {}),
        }
        for n, (title, (log, assignee, status)) in enumerate(issues.items(), 1)
    ]

    def order(*titles):
        return sorted(titles, key=str.lower)

    everyone = order(*issues)
    was_bo = order(
        "by id's", "ann then bo's", "created bo's", "reassigned", "was bo's", "wrapped's"
    )
    was_empty = order(
        "by id's", "ann then bo's", "carol's", "other id's", "unknown's", "was bo's", "wrapped's"
    )
    never_bo = order(*set(everyone) - set(was_bo))
    changed = order(
        "by id's",
        "ann then bo's",
        "carol's",
        "other id's",
        "reassigned",
        "unknown's",
        "was bo's",
        "wrapped's",
    )
    rows = [
        # the clause as written: bo is assigned `created bo's`, `reassigned` and `ann then bo's`
        ("assignee = currentUser()", order("ann then bo's", "created bo's", "reassigned")),
        # the WAS family reads the changelog and the assignee an issue holds now
        ("assignee was currentUser()", was_bo),
        ("assignee was in (currentUser())", was_bo),
        ("assignee was EMPTY", was_empty),
        ("assignee was in (EMPTY)", was_empty),
        ("assignee was not currentUser()", never_bo),
        ("assignee was not in (currentUser())", never_bo),
        ("assignee was not in (currentUser(), currentUser())", never_bo),
        # each value of a list hits an issue the other does not, in either order
        ("assignee was in (currentUser(), EMPTY)", order(*set(was_bo) | set(was_empty))),
        ("assignee was in (EMPTY, currentUser())", order(*set(was_bo) | set(was_empty))),
        ("assignee was in (currentUser(), currentUser())", was_bo),
        # CHANGED reads the transitions alone, and from and to are the two sides of one change
        ("assignee changed", changed),
        ("assignee changed from currentUser()", ["by id's", "was bo's"]),
        ("assignee changed to EMPTY", ["by id's", "was bo's"]),
        ("assignee changed from EMPTY", was_empty),
        (
            "assignee changed to currentUser()",
            order("by id's", "ann then bo's", "reassigned", "was bo's", "wrapped's"),
        ),
        ("assignee changed from EMPTY to currentUser()", ["by id's", "was bo's", "wrapped's"]),
        # the keywords in any case, the field quoted, and tabs and newlines between the tokens
        ("ASSIGNEE WAS currentUser ( )", was_bo),
        ("assignee\tWAS\nIN\t(currentuser(),\nempty)", order(*set(was_bo) | set(was_empty))),
        ('"assignee" changed', changed),
        ("assignee changed ORDER BY summary DESC", changed[::-1]),
        # each clause narrows the answer, with the other filters
        ("assignee was currentUser() AND assignee was EMPTY", order(*set(was_bo) & set(was_empty))),
        ("assignee = currentUser() AND assignee was EMPTY", ["ann then bo's"]),
        ("status = Done AND assignee was currentUser()", ["created bo's"]),
        ("status = Done AND assignee was not currentUser()", []),
        ("(assignee was currentUser() AND status = Done)", ["created bo's"]),
        # left unread, so every issue stays: an `OR` or a `NOT`, a time or an author
        ("(assignee was currentUser() OR assignee was EMPTY)", everyone),
        ("NOT assignee was currentUser()", everyone),
        ("assignee was currentUser() by nosuchuser", everyone),
        ("assignee was in (currentUser()) by nosuchuser", everyone),
        ('assignee was currentUser() after "2026-11-29"', everyone),
        ('assignee was currentUser() before "2026-11-27"', everyone),
        ('assignee was currentUser() on "2026-11-27"', everyone),
        ('assignee was currentUser() during ("2026-11-27", "2026-11-28")', everyone),
        ("assignee changed by nosuchuser", everyone),
        # a name nobody in the corpus has keeps no issue (measured: `was nosuchuser` and
        # `changed from nosuchuser` answered none, with no warning), alone or as a whole list
        ("assignee was nosuchuser", []),
        ("assignee changed from nosuchuser", []),
        ('assignee was "no such user"', []),
        ("assignee was in (nosuchuser)", []),
        ("assignee was in (nosuchuser, other)", []),
        ("assignee changed to nosuchuser", []),
        ("assignee changed from nosuchuser to other", []),
        ("assignee changed from EMPTY to nosuchuser", []),
        ('assignee was "EMPTY"', []),
        ('assignee changed from "empty"', []),
        # a name or an account id a user has is not measured, so it is left unread
        ('assignee was "bo kim"', everyone),
        ('assignee was "Ann Lee"', everyone),
        ("assignee was {bo}", everyone),
        ('assignee was "bo.kim@x.com"', everyone),
        ('assignee was "BO.KIM@X.COM"', everyone),
        ("assignee was in ({bo})", everyone),
        ('assignee was in ("bo kim", "ann lee")', everyone),
        ('assignee was in ("bo kim", nosuchuser)', everyone),
        ("assignee changed to {bo}", everyone),
        ('assignee changed to "Bo Kim"', everyone),
        ('assignee changed from "ann lee"', everyone),
        ("assignee changed from {bo} to nosuchuser", everyone),
        # and so is one that only a change to an assignee has
        ('assignee was "carol day"', everyone),
        ("assignee was {carol}", everyone),
        ("assignee changed to {carol}", everyone),
        # a list that mixes names with other values, and a name under `was not`
        ("assignee was in (currentUser(), nosuchuser)", everyone),
        ("assignee was in (nosuchuser, EMPTY)", everyone),
        ("assignee was not nosuchuser", everyone),
        ("assignee was not in (nosuchuser)", everyone),
        ("assignee was not in (currentUser(), nosuchuser)", everyone),
        ('assignee was "currentUser"()', everyone),
        ("assignee was nosuchuser by other", everyone),
        # a function other than currentUser(), `null`, and `EMPTY` under `was not`
        ("assignee was currentLogin()", everyone),
        ("assignee was currentUser(x)", everyone),
        ("assignee changed from currentLogin()", everyone),
        ("assignee was null", everyone),
        ("assignee changed to null", everyone),
        ("assignee was not EMPTY", everyone),
        ("assignee was not in (currentUser(), EMPTY)", everyone),
        # a clause that is not read whole: both sides in the other order, a side twice, a `from`
        # after `was`, and a value or a list that is a group
        ("assignee changed to currentUser() from EMPTY", everyone),
        ("assignee changed from EMPTY from currentUser()", everyone),
        ("assignee changed to EMPTY to currentUser()", everyone),
        ("assignee changed from EMPTY to currentUser() to EMPTY", everyone),
        ("assignee was currentUser() from EMPTY", everyone),
        ("assignee was currentUser() to EMPTY", everyone),
        ("assignee was (currentUser())", everyone),
        ("assignee was in ((currentUser()))", everyone),
        ("assignee was in (EMPTY, (currentUser()))", everyone),
        ("assignee changed from (currentUser())", everyone),
        # a clause inside the values of another is no clause of the query
        ('affectedVersion = "x OR assignee was currentUser()"', everyone),
        ('affectedVersion = "x) AND assignee was currentUser()"', everyone),
        ("affectedVersion = f(assignee was currentUser())", everyone),
        ("affectedVersion = f(x, assignee changed to EMPTY)", everyone),
        ("affectedVersion in (assignee, x) AND assignee was currentUser()", was_bo),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        tokens = {u["email"]: u["token"] for u in written["users"]}
        warned = {}

        def search(clause, token, **params):
            order_by = "" if "ORDER BY" in clause else " ORDER BY summary"
            r = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {token}"},
                params={
                    "jql": f"project = pay AND {clause}{order_by}",
                    "fields": "summary",
                    **params,
                },
            )
            assert r.status_code == 200, r.text
            warned[clause] = r.json().get("warningMessages")
            return [i["fields"]["summary"] for i in r.json()["issues"]], r.json()

        answers = {
            clause: search(clause.format(bo=bo, carol=carol), tokens["bo.kim@x.com"])[0]
            for clause, _ in rows
        }
        assert answers == {clause: want for clause, want in rows}
        # Jira's unknown-user warning is not written for these
        assert not any(warned.values())
        # the admin token is no one's account, so `currentUser()` names nobody there
        admin = written["admin_token"]
        assert search("assignee was currentUser()", admin)[0] == []
        assert search("assignee was not currentUser()", admin)[0] == everyone
        # the page is cut from what the clause keeps: a hit after a candidate it drops comes in
        # the page it is, and the last page is the last
        pages, token = [], None
        while True:
            titles, page = search(
                "assignee was currentUser()",
                tokens["bo.kim@x.com"],
                maxResults=4,
                **({"nextPageToken": token} if token else {}),
            )
            pages.append((titles, page["isLast"]))
            token = page.get("nextPageToken")
            if page["isLast"]:
                break
        assert pages == [(was_bo[:4], False), (was_bo[4:], True)]
        # the users the corpus has are read once, and only for a clause that names one
        looked_up = []
        known_users = routers_atlassian._jira_known_users
        monkeypatch.setattr(
            routers_atlassian,
            "_jira_known_users",
            lambda *a: looked_up.append(a) or known_users(*a),
        )
        for clause in ("status = Done", 'assignee = "bo.kim@x.com"', "assignee was currentUser()"):
            search(clause, tokens["bo.kim@x.com"])
        assert looked_up == []
        search("assignee was nosuchuser AND assignee changed to other", tokens["bo.kim@x.com"])
        assert len(looked_up) == 1


def test_jira_search_filters_on_created_and_updated_clauses(tmp_path):
    """Each row is a clause after `project = pay AND` and the summaries of the issues it keeps;
    what real was measured to keep is at `_date_from_jql` and `_jql_moment`. `recent` was created
    ten days and updated two hours before the test ran."""
    now = int(time.time())
    corpus = [
        {
            "source_type": "jira",
            "doc_id": title,
            "project": "pay",
            "title": title,
            "content": "c",
            "author_email": "ann.lee@x.com",
            "created": created,
            "updated": updated,
        }
        for title, created, updated in (
            ("september", "2026-09-03T10:00:00Z", "2026-09-04T10:00:00Z"),
            ("november", "2026-11-16T07:00:00Z", "2026-11-20T07:00:00Z"),
            ("recent", now - 10 * 86400, now - 7200),
        )
    ]
    every = ["november", "recent", "september"]
    rows = [
        ('created >= "2026-03-01"', every),
        ('"created" >= "2026-11-01"', ["november", "recent"]),
        ("'updated' < \"2026-11-01\"", ["september"]),
        ('"UPDATED" >= "2026-11-18"', ["november", "recent"]),
        ('created < "2026-02-01"', []),
        ('created >= "2026-11-01"', ["november", "recent"]),
        ('created < "2026-11-01"', ["september"]),
        ('created > "2026-09-03" AND created < "2026-11-16"', ["september"]),
        ('created = "2026-11-16"', []),
        ('created = "2026-11-16 07:00"', ["november"]),
        ('created <= "2026/11/16 07:00"', ["november", "september"]),
        ('created > "2026/11/16"', ["november", "recent"]),
        ('created >= "2026-1-5"', every),
        ('created < "2026-1-5"', []),
        ('created = "2026-11-16 7:00"', ["november"]),
        ('created >= "2026-11-16 07:00:30"', ["november", "recent"]),
        ('created >= "2026-11-16 24:00"', ["recent"]),
        ('created >= "2026-02-30"', every),
        ('created < "2026-02-30"', []),
        ('created >= "0000-01-01"', []),
        ('created < "0000-01-01"', []),
        ('updated >= "2026-11-18"', ["november", "recent"]),
        ('updated >= "2999-01-01"', []),
        ('createdDate < "2026-11-01"', ["september"]),
        ('updatedDate < "2026-11-01"', ["september"]),
        ("created >= -2w", ["recent"]),
        ("created >= -11d", ["recent"]),
        ("created >= -11D", ["recent"]),
        ('created >= "-1w 4d"', ["recent"]),
        ('created <= "-1w 4d"', ["november", "september"]),
        ('created >= "-1d"', []),
        ("created < -1d", every),
        ("updated >= -3h", ["recent"]),
        ("updated >= -60m", []),
        ("updated >= -60M", []),
        ("created >= 1790812800000", ["november", "recent"]),
        ("created < 1790812800000", ["september"]),
        ("updated >= 1790812800000", ["november", "recent"]),
        ("created >= 01790812800000", ["november", "recent"]),
        ("created = 1794812400000", ["november"]),
        ("created = 1794812400001", []),
        ("created >= 1794812400001", ["recent"]),
        ("created >= 1790812800", every),
        ("created >= 0", every),
        ("created >= -2880", every),
        ("created < 0", []),
        ("created >= 1790812800000.5", []),
        ("created < 1790812800000.5", []),
        ('created >= "-15000"', ["recent"]),
        ('created < "-15000"', ["november", "september"]),
        ('created >= "-1440"', []),
        ('created >= "1"', []),
        ('created < "1"', every),
        ('created >= "1790812800000"', []),
        ('created < "1790812800000"', every),
        ("created >= 9223372036854775807", []),
        ("created < 9223372036854775807", every),
        ("created >= 9223372036854775808", []),
        ("created < 9223372036854775808", []),
        ("created >= " + "9" * 400, []),
        ("created < -" + "9" * 400, []),
        ('created >= "76861433640456"', []),
        ('created >= "76861433640457"', every),
        ('created >= "9223372036854775807"', every),
        ('created < "9223372036854775807"', []),
        ('created >= "' + "9" * 400 + '"', every),
        ('created < "-' + "9" * 400 + '"', []),
        ('created >= "-1w4d"', []),
        ('created >= "-1w -4d"', []),
        ("created >= -1y", []),
        ("created < -1y", []),
        ("created >= nope", []),
        ('created >= "2026-13-45"', []),
        ('created < "2026-11-16 25:00"', []),
        ('created < "2026-11-16 11:60"', []),
        ('created >= "2026-11-16T07:00"', []),
        ('created >= "16/Nov/26"', []),
        ('created < "2026-11-01" AND summary ~ september', ["september"]),
        ('created < "2026-11-01" AND summary ~ november', []),
        ('(created < "2026-02-01" OR updated < "2026-02-01")', every),
        ('NOT created < "2026-02-01"', every),
        ('summary ~ "created < 2026"', []),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        admin = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]

        def search(clause, **params):
            r = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {admin}"},
                params={
                    "jql": f"project = pay AND {clause}",
                    "maxResults": 50,
                    "fields": "summary",
                    **params,
                },
            )
            assert r.status_code == 200, r.text
            return sorted(i["fields"]["summary"] for i in r.json()["issues"]), r.json()

        answers = {clause: search(clause)[0] for clause, _ in rows}
        assert answers == {clause: want for clause, want in rows}

        # the page is cut from what the clause keeps
        clause = 'created >= "2026-11-01"'
        first, page = search(clause, maxResults=1)
        assert len(first) == 1 and page["isLast"] is False
        second, page = search(clause, maxResults=1, nextPageToken=page["nextPageToken"])
        assert sorted(first + second) == ["november", "recent"] and page["isLast"] is True


def test_jira_search_reads_a_project_clause_whose_field_is_quoted_or_in_capitals(tmp_path):
    """Each row is a whole `jql` and the summaries of the issues it keeps; real reads the field
    name in quotes or in capitals as bare, as `_jql_field` records. What each operator and a
    project's id keep is at `_project_from_jql`."""
    pay_id, ops_id = synth.github_user_id("pay"), synth.github_user_id("ops")
    corpus = [
        {
            "source_type": "jira",
            "doc_id": title,
            "project": project,
            "title": title,
            "content": "c",
            "author_email": "ann.lee@x.com",
        }
        for project, title in (("pay", "in pay"), ("ops", "in ops"), ("misc", "in misc"))
    ]
    rows = [
        ("project = pay", ["in pay"]),
        ('"project" = pay', ["in pay"]),
        ("'project' = pay", ["in pay"]),
        ('"PROJECT" = "pay"', ["in pay"]),
        ("PROJECT = pay", ["in pay"]),
        ('"project" = ops', ["in ops"]),
        ('"project" = nosuch', []),
        ('"project" = pay AND "summary" ~ ops', []),
        ("project = PAY", ["in pay"]),
        ("project = pay OR project = nosuch", ["in pay"]),
        ("project in (pay)", ["in pay"]),
        ('project IN ("PAY", nosuch)', ["in pay"]),
        ("project in (nosuch)", []),
        ("project in (pay, ops)", ["in ops", "in pay"]),
        ("project in (pay, ops) AND summary ~ ops", ["in ops"]),
        ("project != pay", ["in misc", "in ops"]),
        ("project != nosuch", ["in misc", "in ops", "in pay"]),
        ("project != pay AND project != ops", ["in misc"]),
        ("project not in (pay)", ["in misc", "in ops"]),
        ("project NOT IN (nosuch)", ["in misc", "in ops", "in pay"]),
        ("project not in (pay, ops)", ["in misc"]),
        (f"project = {pay_id}", ["in pay"]),
        (f'project = "{pay_id}"', ["in pay"]),
        (f"project in ({ops_id}, nosuch)", ["in ops"]),
        (f"project != {pay_id}", ["in misc", "in ops"]),
        ("project = 99999", []),
        ("project = pay AND (labels = a OR labels = b)", ["in pay"]),
        ("project is not EMPTY", ["in misc", "in ops", "in pay"]),
        ('summary ~ "project != pay"', []),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        admin = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        answers = {}
        for jql, _ in rows:
            r = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {admin}"},
                params={"jql": jql, "maxResults": 50, "fields": "summary"},
            )
            assert r.status_code == 200, r.text
            answers[jql] = sorted(i["fields"]["summary"] for i in r.json()["issues"])
        assert answers == {jql: want for jql, want in rows}

        # Two projects of the three are kept from the whole match set before the page is cut, so
        # pages of one issue hold one each and the last carries no `nextPageToken`.
        pages, token = [], None
        for _ in range(3):
            params = {"jql": "project in (pay, ops)", "maxResults": 1, "fields": "summary"}
            if token:
                params["nextPageToken"] = token
            page = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {admin}"},
                params=params,
            ).json()
            pages.append([i["fields"]["summary"] for i in page["issues"]])
            token = page.get("nextPageToken")
            if token is None:
                break
        assert sorted(pages) == [["in ops"], ["in pay"]] and token is None


def _service(status, exception, message):
    data = {"authorized": True, "valid": True, "errors": [], "successful": True}
    return status, {
        "statusCode": status,
        "data": data,
        "message": f"{_SERVICE}.{exception}: {message}",
    }


_SERVICE = "com.atlassian.confluence.api.service.exceptions"
_NOT_IMPLEMENTED = "unchecked.NotImplementedServiceException"


def _no_space(key):
    return _service(404, "api.NotFoundException", f"No space with key : {key}")


def _no_type(name):
    return _service(501, _NOT_IMPLEMENTED, f"Cannot find custom content type : {name}")


def _number_format(rest):
    return f'java.lang.NumberFormatException: For input string: "{rest}"'


def _bare(status, message):
    return status, {"statusCode": status, "message": message}


_START = _service(
    400,
    "api.BadRequestException",
    "Start of this size is no longer supported. If you need to fetch this amount of content, "
    "please use either the search endpoint or get the content by a space at a time.",
)
_NEGATIVE_LIMIT = _bare(400, "java.lang.IllegalArgumentException: limit cannot be less than zero")
_NEGATIVE_START = _bare(400, "java.lang.IllegalArgumentException: start cannot be less than zero")
_COMMENTS = _service(501, _NOT_IMPLEMENTED, "Cannot fetch comments with ContentFinder")
_FOLDERS = _service(501, _NOT_IMPLEMENTED, "Cannot fetch folders with ContentFinder")
_ATTACHMENT = _bare(
    500,
    'java.lang.NullPointerException: Cannot invoke "com.atlassian.confluence.api.model.content.id.'
    'ContentId.asLong()" because "containerId" is null',
)


def _not_custom(name):
    return _bare(
        400, f"java.lang.IllegalArgumentException: Type is not a custom content type : {name}"
    )


def _not_a_number(part):
    return _bare(400, _number_format(part))


def _orderby(part, value):
    return _service(400, "api.BadRequestException", f"Unsupported orderBy {part}: {value}")


_ORDERBY_ID = _bare(400, "java.lang.IllegalArgumentException: Unknown order by field: ID")
_ORDERBY_CUSTOM = _bare(
    400, "java.lang.IllegalArgumentException: orderBy is not supported for custom content"
)
_TRASHED = _service(
    403, "api.PermissionException", "User not permitted to read trashed or deleted content."
)


# The rows `_CONTENT_TYPES` records, each a request real answered with the site's space key where
# this has `handbook` and a page's title where it has `{title}`. "listed" is the page listing,
# "empty" a page with no results.
# fmt: off
_CONTENT_SPACE_AND_TYPE = [
    ([("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("spaceKey", "NOPE1"), ("spaceKey", "NOPE2")], _no_space("NOPE1,NOPE2")),
    ([("spaceKey", "handbook"), ("spaceKey", "handbook")], _no_space("handbook,handbook")),
    ([("spaceKey", "handbook,NOPE")], _no_space("handbook,NOPE")),
    ([("spaceKey", ""), ("spaceKey", "handbook")], _no_space(",handbook")),
    ([("spaceKey", " ")], _no_space(" ")),
    ([("spaceKey", "")], "listed"),
    ([("spaceKey", "NOPE"), ("limit", "-1")], _no_space("NOPE")),
    ([("spaceKey", "NOPE"), ("start", "-1")], _no_space("NOPE")),
    ([("spaceKey", "NOPE"), ("start", "100001")], _START),
    ([("spaceKey", "NOPE"), ("limit", "-1"), ("start", "100001")], _START),
    ([("spaceKey", "handbook"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("type", "bogus")], _no_type("bogus")),
    ([("type", "Page")], _no_type("Page")),
    ([("type", "COMMENT")], _no_type("COMMENT")),
    ([("type", " ")], _no_type(" ")),
    ([("type", "page"), ("type", "bogus")], _no_type("page,bogus")),
    ([("type", "page"), ("type", "page")], _no_type("page,page")),
    ([("type", ""), ("type", "page")], _no_type(",page")),
    ([("type", "")], "listed"),
    ([("type", "page")], "listed"),
    ([("type", "blogpost")], "empty"),
    ([("type", "bogus"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("type", "bogus"), ("start", "-1")], _NEGATIVE_START),
    ([("type", "bogus"), ("start", "100001")], _no_type("bogus")),
    ([("spaceKey", "NOPE"), ("type", "bogus")], _no_space("NOPE")),
    ([("type", "bogus"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("spaceKey", "NOPE"), ("type", "bogus"), ("start", "100001")], _no_space("NOPE")),
    ([("spaceKey", "handbook"), ("type", "bogus")], "empty"),
    ([("spaceKey", "handbook"), ("type", "bogus"), ("start", "100001")], "empty"),
    ([("spaceKey", "handbook"), ("type", "bogus"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("spaceKey", "handbook"), ("type", "bogus"), ("start", "-1")], _NEGATIVE_START),
    ([("title", "{title}"), ("type", "bogus")], "empty"),
    ([("title", "zzqq"), ("type", "bogus")], "empty"),
    ([("title", ""), ("type", "bogus")], _no_type("bogus")),
    ([("title", "{title}"), ("type", "bogus"), ("start", "100001")], "empty"),
    ([("title", "{title}"), ("type", "bogus"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("title", "zzqq"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("type", "page"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("type", "page"), ("start", "100001")], _START),
    ([("type", "blogpost"), ("start", "100001")], _START),
    ([("title", "{title}"), ("type", "page")], "listed"),
    ([("title", "{title}"), ("type", "blogpost")], "empty"),
    ([("type", "comment")], _COMMENTS),
    ([("type", "comment"), ("limit", "-1")], _COMMENTS),
    ([("type", "comment"), ("start", "-1")], _COMMENTS),
    ([("type", "comment"), ("start", "100001")], _START),
    ([("spaceKey", "NOPE"), ("type", "comment")], _no_space("NOPE")),
    ([("spaceKey", "handbook"), ("type", "comment")], _COMMENTS),
    ([("title", "{title}"), ("type", "comment")], _COMMENTS),
    ([("type", "folder")], _FOLDERS),
    ([("type", "folder"), ("limit", "-1")], _FOLDERS),
    ([("spaceKey", "NOPE"), ("type", "folder"), ("start", "100001")], _START),
    ([("type", "whiteboard")], _not_custom("whiteboard")),
    ([("type", "database")], _not_custom("database")),
    ([("type", "embed")], _not_custom("embed")),
    ([("type", "whiteboard"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("type", "whiteboard"), ("start", "-1")], _NEGATIVE_START),
    ([("type", "whiteboard"), ("start", "100001")], _START),
    ([("spaceKey", "NOPE"), ("type", "whiteboard")], _no_space("NOPE")),
    ([("spaceKey", "handbook"), ("type", "whiteboard")], _not_custom("whiteboard")),
    ([("title", "{title}"), ("type", "whiteboard")], _not_custom("whiteboard")),
    ([("type", "attachment")], _ATTACHMENT),
    ([("type", "attachment"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("type", "attachment"), ("start", "100001")], _START),
    ([("spaceKey", "NOPE"), ("type", "attachment")], _no_space("NOPE")),
    ([("spaceKey", "handbook"), ("type", "attachment")], _ATTACHMENT),
    ([("title", "{title}"), ("type", "attachment")], _ATTACHMENT),
    ([("postingDay", "nope"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("postingDay", "2026"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("postingDay", "nope"), ("start", "100001")], _START),
    ([("postingDay", "nope"), ("type", "page"), ("start", "100001")], _START),
    ([("postingDay", "nope"), ("type", "bogus"), ("start", "100001")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "page")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "bogus")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "bogus"), ("title", "x")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("title", "x")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "comment")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "folder")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "whiteboard")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("type", "attachment")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("limit", "-1")], _not_a_number("nope")),
    ([("postingDay", "nope"), ("postingDay", "2026-01-01")], _not_a_number("nope,2026")),
    ([("postingDay", "2026-01-01"), ("postingDay", "nope")], _not_a_number("01,nope")),
    ([("postingDay", "2026-01-01"), ("postingDay", "2026-01-01")], _not_a_number("01,2026")),
    # `orderby`, alone and repeated
    *[
        ([("orderby", value)], _orderby("field", value))
        for value in (
            "bogus", "created", "lastmodified", "modified", "version", "name", "type", "status",
            "space", "creator", "history", "history.lastUpdated", "history.createddate",
            "History.createdDate", "history.createdDate.x", "TITLE", "ID", "Id", "title:asc",
            "-title", "title\tasc", "title,id", "id,title", "title,title", " ", "ID asc",
            "TITLE asc", "bogus asc",
        )
    ],
    *[
        ([("orderby", value)], _orderby("direction", value))
        for value in (
            "title DESC", "title ASC", "history.createdDate DESC", "history.createdDate foo",
            "bogus DESC", "id foo", "title asc desc", "title asc,history.createdDate", "title asc ",
            "title  asc", " title", "  ",
        )
    ],
    *[([("orderby", value)], _ORDERBY_ID) for value in ("id", "id asc", "id desc")],
    *[
        ([("orderby", value)], "listed")
        for value in (
            "title", "title asc", "title desc", "history.createdDate", "history.createdDate asc",
            "history.createdDate desc", "title ", "",
        )
    ],
    ([("orderby", "title"), ("orderby", "bogus")], _orderby("field", "title,bogus")),
    ([("orderby", "bogus"), ("orderby", "title")], _orderby("field", "bogus,title")),
    ([("orderby", "title"), ("orderby", "title")], _orderby("field", "title,title")),
    ([("orderby", "id"), ("orderby", "title")], _orderby("field", "id,title")),
    ([("orderby", "title"), ("orderby", "")], _orderby("field", "title,")),
    ([("orderby", ""), ("orderby", "title")], _orderby("field", ",title")),
    # `orderby` beside the listing's other refusals, in the order `_refuse_content_orderby` gives
    ([("orderby", "bogus"), ("start", "100001")], _START),
    ([("orderby", "title DESC"), ("start", "100001")], _START),
    ([("orderby", "bogus"), ("type", "bogus"), ("start", "100001")], _orderby("field", "bogus")),
    *[
        ([("orderby", value), *query], _orderby(part, value))
        for part, value in (("field", "bogus"), ("direction", "title DESC"))
        for query in (
            [("spaceKey", "NOPE")], [("postingDay", "nope")], [("type", "comment")],
            [("limit", "-1")], [("type", "whiteboard")], [("type", "attachment")],
            [("type", "bogus")], [("type", "bogus"), ("spaceKey", "handbook")],
            [("type", "bogus"), ("title", "x")], [("spaceKey", "handbook")], [("title", "x")],
            [("limit", "0")], [("expand", "bogus")],
        )
    ],
    ([("orderby", "id"), ("start", "100001")], _START),
    ([("orderby", "id"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    ([("orderby", "id"), ("postingDay", "nope")], _not_a_number("nope")),
    ([("orderby", "id"), ("limit", "-1")], _NEGATIVE_LIMIT),
    ([("orderby", "id"), ("type", "bogus"), ("start", "100001")], _no_type("bogus")),
    *[
        ([("orderby", value), *query], want)
        for value in ("title", "title ", "id", "history.createdDate desc", "")
        for query, want in (
            ([("type", "whiteboard")], _not_custom("whiteboard")),
            ([("type", "comment")], _COMMENTS),
            ([("type", "attachment")], _ATTACHMENT),
            ([("type", "bogus")], _no_type("bogus")),
        )
    ],
    *[
        ([("orderby", value), ("type", "bogus"), query], _ORDERBY_CUSTOM)
        for value in ("title", "title ", "id", "history.createdDate desc")
        for query in (("spaceKey", "handbook"), ("title", "x"))
    ],
    ([("orderby", "title"), ("type", "bogus"), ("spaceKey", "NOPE")], _no_space("NOPE")),
    *[
        ([("orderby", "title"), ("type", "bogus"), query, ("start", "100001")], _ORDERBY_CUSTOM)
        for query in (("spaceKey", "handbook"), ("title", "x"))
    ],
    ([("orderby", ""), ("type", "bogus"), ("spaceKey", "handbook")], "empty"),
    ([("orderby", ""), ("type", "bogus"), ("title", "x")], "empty"),
    *[
        ([("orderby", value), ("type", "blogpost")], "empty")
        for value in ("title", "title ", "history.createdDate desc", "")
    ],
    *[
        ([("orderby", "id"), *query], _ORDERBY_ID)
        for query in (
            [("type", "blogpost")], [("spaceKey", "handbook")], [("title", "x")], [("limit", "0")],
            [("expand", "bogus")],
        )
    ],
    *[
        ([("orderby", value), ("type", "bogus"), ("spaceKey", "handbook"), query], want)
        for value in ("title", "id")
        for query, want in (
            (("postingDay", "nope"), _not_a_number("nope")),
            (("limit", "-1"), _NEGATIVE_LIMIT),
        )
    ],
    ([("orderby", "title"), ("type", "whiteboard"), ("spaceKey", "handbook")], _not_custom("whiteboard")),
    *[
        ([("orderby", value), ("type", "attachment"), ("spaceKey", "handbook")], _ATTACHMENT)
        for value in ("title", "id")
    ],
    # `status`, alone and beside a space
    *[
        ([("status", value)], want)
        for value, want in (
            ("current", "listed"), ("", "listed"), ("any", "listed"), ("current,trashed", "listed"),
            ("trashed,current", "listed"), ("current ", "listed"), (" current", "listed"),
            ("\tcurrent", "listed"), ("\u00a0current", "empty"),
            ("trashed", "empty"), ("archived", "empty"), ("draft", "empty"),
            ("historical", "empty"), ("bogus", "empty"), ("CURRENT", "empty"),
            ("trashed,archived", "empty"),
        )
    ],
    ([("status", "current"), ("status", "trashed")], "listed"),
    ([("status", "trashed"), ("status", "current")], "listed"),
    *[
        ([("spaceKey", "handbook"), ("status", value)], want)
        for value, want in (
            ("current", "listed"), ("any", "listed"), ("current,trashed", "listed"),
            ("any,trashed", "listed"), ("archived", "empty"), ("draft", "empty"),
            ("historical", "empty"), ("bogus", "empty"), ("TRASHED", "empty"),
            ("trashed,archived", "empty"), ("archived,trashed", "empty"),
            ("trashed,draft", "empty"), ("trashed", _TRASHED), (" trashed", _TRASHED),
            ("trashed,trashed", _TRASHED), ("\ttrashed", _TRASHED), ("\u00a0trashed", "empty"),
        )
    ],
    ([("spaceKey", "handbook"), ("status", "trashed"), ("status", "trashed")], _TRASHED),
    # `status=trashed` beside a space, and the listing's other refusals
    ([("spaceKey", "NOSUCHKEY1820"), ("status", "trashed")], _no_space("NOSUCHKEY1820")),
    *[
        ([("spaceKey", "handbook"), ("status", "trashed"), query], want)
        for query, want in (
            (("start", "100001"), _START), (("orderby", "bogus"), _orderby("field", "bogus")),
            (("postingDay", "bogus"), _not_a_number("bogus")),
        )
    ],
    *[
        ([("spaceKey", "handbook"), ("status", "trashed"), *query], _TRASHED)
        for query in (
            [("limit", "-1")], [("start", "-1")], [("type", "comment")], [("type", "whiteboard")],
            [("type", "bogus")], [("orderby", "id")], [("type", "bogus"), ("orderby", "title")],
        )
    ],
]
# fmt: on


def _space_and_type(client, admin_h, query, want):
    """The rows `_CONTENT_SPACE_AND_TYPE` records, one request each, compared with real's status
    and body; a listing row checks the page listing's own fields instead."""
    query = [(k, v.format(title="Engineering Handbook")) for k, v in query]
    r = client.get("/atlassian/wiki/rest/api/content", headers=admin_h, params=query)
    if want == "listed":
        assert r.status_code == 200, r.text
        assert {x["type"] for x in r.json()["results"]} == {"page"}
    elif want == "empty":
        assert r.status_code == 200, r.text
        assert (r.json()["results"], r.json()["size"]) == ([], 0)
    else:
        assert (r.status_code, r.json()) == want


def test_confluence_content_answers_a_space_key_and_a_type_as_real_does(client, admin_h):
    assert _failures(_space_and_type, _CONTENT_SPACE_AND_TYPE, client, admin_h) == {}


@pytest.mark.parametrize(
    "caller, space, want, written",
    [
        ("admin", "handbook", ["Engineering Handbook", "On-call Runbook"], "handbook"),
        ("admin", "{handbook}", ["Engineering Handbook", "On-call Runbook"], "{handbook}"),
        ("admin", "people-ops", ["Compensation Bands 2026"], "people-ops"),
        ("admin", "{people-ops}", ["Compensation Bands 2026"], "{people-ops}"),
        ("admin", "{handbook lower}", ["Engineering Handbook", "On-call Runbook"], "{handbook}"),
        ("admin", "HANDBOOK", ["Engineering Handbook", "On-call Runbook"], "handbook"),
        ("admin", "people-opſ", 404, "people-opſ"),
        ("admin", "", ["Compensation Bands 2026", "Engineering Handbook", "On-call Runbook"], ""),
        ("ava@acme.com", "handbook", ["Engineering Handbook", "On-call Runbook"], "handbook"),
        ("ava@acme.com", "people-ops", 404, "people-ops"),
        ("ava@acme.com", "{people-ops}", 404, "{people-ops}"),
        ("ava@acme.com", "{people-ops lower}", 404, "{people-ops lower}"),
        ("ava@acme.com", "PEOPLE-OPS", 404, "PEOPLE-OPS"),
        ("hana@acme.com", "{people-ops lower}", ["Compensation Bands 2026"], "{people-ops}"),
        ("hana@acme.com", "PEOPLE-OPS", ["Compensation Bands 2026"], "people-ops"),
    ],
)
def test_confluence_content_filtered_by_space_key(
    client, admin_h, tokens, caller, space, want, written
):
    """A space key narrows the listing to that space under both spellings `_space_container_for_key`
    resolves, the name and `{the synthesized key}`, each in upper or lower case (`people-opſ` is no
    spelling of `people-ops`), and an empty one narrows nothing. ava reaches no page in
    `people-ops`, so to her its key is the 404 a key naming nothing gets (`_content_space`), in
    upper or lower case, where hana, who does, gets its page. ``written`` is the value the CQL
    search writes back in ``cqlQuery`` for `space.key` with the same value and caller
    (`_cql_space_key_spelling`)."""
    from backlot import synth

    keys = {n: synth.confluence_space_key(n) for n in ("handbook", "people-ops")}
    spell = {**keys, **{f"{n} lower": k.lower() for n, k in keys.items()}}
    key = space.format(**spell)
    h = admin_h if caller == "admin" else {"Authorization": f"Bearer {tokens[caller]}"}
    r = client.get("/atlassian/wiki/rest/api/content", headers=h, params={"spaceKey": key})
    if want == 404:
        assert (r.status_code, r.json()) == _no_space(key)
    else:
        assert sorted(x["title"] for x in r.json()["results"]) == want
    cql = {"cql": f'space.key = "{key}"'}
    found = client.get("/atlassian/wiki/rest/api/search", headers=h, params=cql)
    assert found.json()["cqlQuery"] == f"space.key = '{written.format(**spell)}'"


def test_confluence_space_names_that_differ_only_in_case_stay_two_spaces(tmp_path):
    """A corpus may name two spaces `Ops` and `ops`. An exact spelling is resolved before a folded
    one (`_space_container_for_key`), so each name answers its own space on the three readers of a
    key, as each synthesized key sent in lower case does, and a name no other space shares answers
    in another case too."""
    from backlot import synth

    corpus = [
        {
            "source_type": "confluence",
            "doc_id": doc_id,
            "space": space,
            "title": title,
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
        }
        for doc_id, space, title in (
            ("o-up", "Ops", "Upper"),
            ("o-low", "ops", "Lower"),
            ("l", "Ledger", "Books"),
        )
    ]
    settings = tiny_corpus(tmp_path, corpus)
    wiki = "/atlassian/wiki/rest/api"
    with client_for(settings, reload=True) as c:
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        admin = {"Authorization": f"Bearer {token}"}
        for sent, name, title in (
            ("Ops", "Ops", "Upper"),
            ("ops", "ops", "Lower"),
            (synth.confluence_space_key("Ops").lower(), "Ops", "Upper"),
            (synth.confluence_space_key("ops").lower(), "ops", "Lower"),
            ("lEDGER", "Ledger", "Books"),
        ):
            space = c.get(f"{wiki}/space/{sent}", headers=admin).json()
            assert (space["name"], space["key"]) == (name, synth.confluence_space_key(name)), sent
            for url, params in (
                (f"{wiki}/content", {"spaceKey": sent}),
                (f"{wiki}/search", {"cql": f"space={sent}"}),
            ):
                titles = [
                    x["title"] for x in c.get(url, headers=admin, params=params).json()["results"]
                ]
                assert titles == [title], (url, sent)


def test_confluence_content_filtered_by_title(client, admin_h, tokens):
    """The rule the comment in `confluence_content_list` records, over the caller's own pages."""
    url = "/atlassian/wiki/rest/api/content"

    def titles(headers, **params):
        body = client.get(url, headers=headers, params=params).json()
        assert body["size"] == len(body["results"])
        return [r["title"] for r in body["results"]]

    for sent in ("On-call Runbook", "on-call runbook", "ON-CALL RUNBOOK"):
        assert titles(admin_h, title=sent, spaceKey="handbook") == ["On-call Runbook"], sent
        assert titles(admin_h, title=sent) == ["On-call Runbook"], sent
    for sent in ("zzqq-no-such-page", "On-call", " On-call Runbook", "On-call Runbook ", " "):
        assert titles(admin_h, title=sent, spaceKey="handbook") == [], sent
        assert titles(admin_h, title=sent) == [], sent
    assert titles(admin_h, title=["On-call Runbook", "zzqq-nope"]) == []
    assert titles(admin_h, title=["zzqq-nope", "On-call Runbook"]) == []
    assert len(titles(admin_h, title="")) > 1
    # the total behind `_links.next` counts the matching pages, not the space's
    one = client.get(url, headers=admin_h, params={"title": "On-call Runbook", "limit": 1}).json()
    assert one["size"] == 1 and "next" not in one["_links"]
    assert "next" in client.get(url, headers=admin_h, params={"limit": 1}).json()["_links"]
    # the title of a page the caller cannot see matches nothing for that caller
    comp = "Compensation Bands 2026"
    assert titles({"Authorization": f"Bearer {tokens['hana@acme.com']}"}, title=comp) == [comp]
    assert titles({"Authorization": f"Bearer {tokens['ava@acme.com']}"}, title=comp) == []


def test_atlassian_comment_ids_are_numeric_on_the_wire(tmp_path):
    """The stored id composes the parent's key with the comment's position (`PAY-7::c1`) — this is
    Backlot's own bookkeeping. Real Jira and Confluence report numeric strings, and both the `self`
    link and Confluence's `focusedCommentId` carry the value, so the internal scheme leaked into
    three places a client reads."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "jira",
                "doc_id": "j-c",
                "project": "payments",
                "title": "T",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
                "key": "PAY-7",
                "comments": [{"content": "hi", "author_email": "b@x.com"}],
            },
            {
                "source_type": "confluence",
                "doc_id": "cf-c",
                "space": "handbook",
                "title": "P",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
                "comments": [{"content": "hi", "author_email": "b@x.com"}],
            },
        ],
    )
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        (jc,) = c.get("/atlassian/rest/api/3/issue/PAY-7/comment", headers=h).json()["comments"]
        assert jc["id"].isdigit() and jc["self"].endswith(f"/comment/{jc['id']}")
        page = served_id("confluence", "cf-c")
        (cc,) = c.get(f"/atlassian/wiki/rest/api/content/{page}/child/comment", headers=h).json()[
            "results"
        ]
        assert cc["id"].isdigit()
        assert cc["_links"]["webui"].endswith(f"focusedCommentId={cc['id']}")
        space = synth.confluence_space_key("handbook")
        prefix = c.get(f"/atlassian/wiki/rest/api/space/{space}", headers=h).json()["ari"]
        prefix = prefix.partition(":space/")[0]
        ari = f"{prefix}:comment/{cc['id']}"
        assert list(cc) == [
            "id",
            "type",
            "ari",
            "base64EncodedAri",
            "status",
            "title",
            "body",
            "version",
            "extensions",
            "_links",
        ]
        assert cc["ari"] == ari
        assert base64.b64decode(cc["base64EncodedAri"]).decode() == ari


def test_confluence_dates_an_epoch_zero_page_on_both_routes(tmp_path):
    """1970-01-01T00:00:00Z stores as 0, and both routes that date a page must serve it.

    The CQL result read a `key` column off a confluence row — jira's spelling — which raised
    IndexError and 500ed the whole search whenever a page had no timestamps to short-circuit on.
    One helper now dates a page for both, so the body and the search hit cannot disagree."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "doc_id": "cf-zero",
                "space": "handbook",
                "title": "Epoch",
                "content": "a page dated at the epoch",
                "author_email": "a@x.com",
                "visibility": "public",
                "created": 0,
            }
        ],
    )
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        hit = c.get("/atlassian/wiki/rest/api/search", headers=h, params={"cql": 'text~"epoch"'})
        assert hit.status_code == 200
        (result,) = hit.json()["results"]
        assert result["lastModified"].startswith("1970-01-01T00:00:00")
        page = c.get(
            f"/atlassian/wiki/rest/api/content/{served_id('confluence', 'cf-zero')}",
            headers=h,
            params={"expand": "history"},
        ).json()
        assert page["history"]["createdDate"].startswith("1970-01-01T00:00:00")


def test_confluence_cql_search_excerpt_reaches_360_characters_in_the_mode_named(tmp_path):
    body_56 = "s" * 56
    body_253 = "a" * 253
    body_360 = "b" * 360
    # An `&` before both cuts, so a mode that escapes writes it as an entity after cutting.
    body_500 = "c" * 40 + "&" + "c" * 459
    qa_title = 'Q&A: "it\'s done"'
    qa_text = "Keep p99 < 200 ms & retries > 0."
    stored = {
        "Short page": body_56,
        "Mid-length page": body_253,
        "Exact-limit page": body_360,
        "Long page": body_500,
        qa_title: qa_text,
    }
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "doc_id": f"cf-{i}",
                "space": "handbook",
                "title": title,
                "content": text,
                "author_email": "a@x.com",
                "visibility": "public",
            }
            for i, (title, text) in enumerate(stored.items())
        ],
    )
    highlight_unescaped = {t: (t, text[:360]) for t, text in stored.items()}
    indexed_unescaped = {t: (t, text[:50]) for t, text in stored.items()}
    qa_escaped = "Keep p99 &lt; 200 ms &amp; retries &gt; 0."
    highlight = {
        **highlight_unescaped,
        "Long page": ("Long page", "c" * 40 + "&amp;" + "c" * 319),
        qa_title: ("Q&amp;A: &quot;it&#39;s done&quot;", qa_escaped),
    }
    assert len(highlight["Long page"][1]) == 364
    indexed = {
        **indexed_unescaped,
        "Long page": ("Long page", "c" * 40 + "&amp;" + "c" * 9),
        qa_title: (qa_title, qa_escaped),
    }
    empty = {t: (t, "") for t in stored}
    table = [
        ([], highlight),
        (["highlight"], highlight),
        (["highlight_unescaped"], highlight_unescaped),
        (["indexed"], indexed),
        (["indexed_unescaped"], indexed_unescaped),
        (["none"], empty),
        (["bogus"], empty),
        (["HIGHLIGHT"], empty),
        ([""], empty),
        (["highlight,none"], empty),
        (["indexed", "none"], indexed),
        (["none", "highlight"], empty),
    ]
    got = []
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        for excerpts, _ in table:
            params = [("cql", "type=page"), ("limit", "50"), *(("excerpt", e) for e in excerpts)]
            res = c.get("/atlassian/wiki/rest/api/search", headers=h, params=params)
            # Keyed by `content.title`, which is as stored in every mode.
            got.append(
                {r["content"]["title"]: (r["title"], r["excerpt"]) for r in res.json()["results"]}
            )
    assert got == [expected for _, expected in table]


def test_confluence_cql_search_filtered_by_space(client, admin_h):
    # "software" appears only in cf-handbook's body (SAMPLE), so this term narrows to one hit
    # when the space clause matches, and correctly to zero when it points elsewhere/unresolvable
    # (proving the space filter — not the text term — is what drives the 0, in the negative cases).
    narrowed = client.get(
        "/atlassian/wiki/rest/api/search",
        headers=admin_h,
        params={"cql": 'text~"software" and space=handbook'},
    ).json()
    assert {r["title"] for r in narrowed["results"]} == {"Engineering Handbook"}
    assert narrowed["totalSize"] == 1

    other_space = client.get(
        "/atlassian/wiki/rest/api/search",
        headers=admin_h,
        params={"cql": 'text~"software" and space="people-ops"'},
    ).json()
    assert other_space["results"] == [] and other_space["totalSize"] == 0

    bogus = client.get(
        "/atlassian/wiki/rest/api/search",
        headers=admin_h,
        params={"cql": 'text~"software" and space=BOGUS_NOPE'},
    ).json()
    assert bogus["results"] == [] and bogus["totalSize"] == 0


def test_confluence_cql_search_result_carries_the_members_real_serves(client, admin_h):
    """Pins a page row's members in the order real wrote them, the page's `archivedResultCount`
    after `searchDuration`, and the row's `content._links` with and without an `expand` under
    `content.`; `confluence_cql_search` and `_confluence_page` record the measurement."""
    search = "/atlassian/wiki/rest/api/search"
    body = client.get(search, headers=admin_h, params={"cql": "type=page", "limit": 1}).json()
    assert list(body) == [
        "results",
        "start",
        "limit",
        "size",
        "totalSize",
        "cqlQuery",
        "searchDuration",
        "archivedResultCount",
        "_links",
    ]
    assert body["archivedResultCount"] == 0
    (row,) = body["results"]
    assert list(row) == [
        "content",
        "title",
        "excerpt",
        "url",
        "resultGlobalContainer",
        "breadcrumbs",
        "entityType",
        "iconCssClass",
        "lastModified",
        "friendlyLastModified",
        "score",
    ]
    assert row["breadcrumbs"] == []
    assert row["score"] == 0.0
    assert row["iconCssClass"] == "aui-icon content-type-page"
    assert (row["lastModified"], row["friendlyLastModified"]) == (
        "2025-06-01T09:00:00.000Z",
        "Jun 01, 2025",
    )
    key = row["content"]["_expandable"]["space"].rsplit("/", 1)[1]
    assert row["resultGlobalContainer"] == {"title": "handbook", "displayUrl": f"/spaces/{key}"}
    assert list(row["content"]["_links"]) == ["webui", "self", "tinyui"]
    for expand in ("content.space", "content.unknown"):
        (expanded,) = client.get(
            search, headers=admin_h, params={"cql": "type=page", "limit": 1, "expand": expand}
        ).json()["results"]
        assert "editui" in expanded["content"]["_links"], expand


def test_confluence_cql_search_filtered_by_each_structured_clause(tmp_path):
    """Pins what :func:`backlot.routers.atlassian.confluence_cql_search` answers an `id`, `ancestor`
    or `parent` clause, alone and beside `type`, `space`, a `~` term and each other, each of those
    five and `label` negated, `space.key`, clauses joined by `or`, grouped and negated as a group,
    `created`, `lastmodified` and `title` clauses, and `siteSearch ~`.

    Not SAMPLE: its one child sits directly under its parent, so an `ancestor` clause would select
    the same rows as `parent`, and a `~` term that misses a chain's middle could not be sent."""
    from backlot import synth

    page = {
        "source_type": "confluence",
        "space": "eng",
        "content": "Body.",
        "author_email": "ava@acme.com",
        "visibility": "public",
    }
    settings = tiny_corpus(
        tmp_path,
        [
            {
                **page,
                "doc_id": "q-gp",
                "title": "Guide",
                "created": "2024-05-12T02:56:26Z",
                "updated": "2024-05-12T02:56:26Z",
            },
            {
                **page,
                "doc_id": "q-c",
                "title": "Child",
                "parent": "q-gp",
                "labels": ["pager"],
                "created": "2024-03-06T01:34:10Z",
                "updated": "2024-03-06T01:34:10Z",
            },
            {
                **page,
                "doc_id": "q-gc",
                "title": "Grand",
                "parent": "q-c",
                "content": "Deep.",
                "labels": ["oncall"],
                "created": "2024-06-15T23:23:54Z",
                "updated": "2024-06-15T23:23:54Z",
            },
            {
                **page,
                "doc_id": "q-o",
                "title": "Other",
                "space": "ops",
                "created": "2024-07-24T22:28:22Z",
                "updated": "2024-07-24T22:28:22Z",
            },
            {
                **page,
                "doc_id": "q-b",
                "title": "Post",
                "space": "ops",
                "subtype": "blogpost",
                "created": "2024-05-12T04:26:12Z",
                "updated": "2024-05-12T04:26:12Z",
            },
        ],
    )
    eng = synth.confluence_space_key("eng")
    three = "id in ({Guide},{Child},{Grand})"
    rows = [
        # cql, each title standing for its served id, and the titles real answered over the chain
        # of three pages :func:`confluence_cql_search`'s docstring records.
        ("id={Child}", {"Child"}),
        ('id="{Child}"', {"Child"}),
        ("id in ({Child},{Grand})", {"Child", "Grand"}),
        ("ID={Child}", {"Child"}),
        ("Id in ({Child})", {"Child"}),
        ("type=page and id={Child}", {"Child"}),
        (f"space={eng} and id={{Child}}", {"Child"}),
        ("ancestor={Guide}", {"Child", "Grand"}),
        ("ancestor in ({Guide})", {"Child", "Grand"}),
        ("ancestor={Child}", {"Grand"}),
        ("ancestor={Grand}", set()),
        ("ancestor in ({Guide},{Child})", {"Child", "Grand"}),
        ("parent={Guide}", {"Child"}),
        ("parent={Child}", {"Grand"}),
        ("parent={Grand}", set()),
        ("type=page and ancestor={Guide}", {"Child", "Grand"}),
        ('text ~ "Deep" and ancestor={Guide}', {"Grand"}),
        ('text ~ "Deep" and parent={Guide}', set()),
        ("ancestor={Guide} and parent={Guide}", {"Child"}),
        ("ancestor={Guide} and id in ({Grand},{Child})", {"Child", "Grand"}),
        ("id in ({Child}) and ancestor={Guide}", {"Child"}),
        ("id={Grand} and parent={Child}", {"Grand"}),
        ("id in ({Child},{Grand}) and parent={Guide}", {"Child"}),
        ("id={Child} and id in ({Grand})", set()),
        ("id={Child} and id in ({Child},{Grand})", {"Child"}),
        ("ancestor={Guide} and ancestor in ({Child})", {"Grand"}),
        ("id={Guide} and ancestor={Guide}", set()),
        ("id=999999999", set()),
        ("ancestor=999999999", set()),
        ("parent=999999999", set()),
        # each of those and `label` negated, `three` naming the chain, its grandchild labelled
        # `oncall` and its child `pager`
        (three + " and id != {Child}", {"Guide", "Grand"}),
        (three + " and id not in ({Child})", {"Guide", "Grand"}),
        (three + " and not id={Child}", {"Guide", "Grand"}),
        (three + " and not id in ({Child})", {"Guide", "Grand"}),
        (three + " and not (id = {Child})", {"Guide", "Grand"}),
        (three + " and not (id in ({Child}))", {"Guide", "Grand"}),
        (three + " AND NOT id = {Child}", {"Guide", "Grand"}),
        (three + " and id != {Child} and id != {Grand}", {"Guide"}),
        (three + " and not id={Child} and not id={Grand}", {"Guide"}),
        (three + " and id not in ({Child}) and id not in ({Grand})", {"Guide"}),
        (three + " and ancestor != {Guide}", {"Guide"}),
        (three + " and ancestor not in ({Guide})", {"Guide"}),
        (three + " and not ancestor={Guide}", {"Guide"}),
        (three + " and not ancestor in ({Guide})", {"Guide"}),
        (three + " and parent != {Guide}", {"Guide", "Grand"}),
        (three + " and not parent={Guide}", {"Guide", "Grand"}),
        (three + " and type != page", set()),
        (three + " and type not in (page)", set()),
        (three + " and not type=page", set()),
        (three + " and not type in (page)", set()),
        (three + " and TYPE != page", set()),
        (three + f' and space != "{eng}"', set()),
        (three + f' and space not in ("{eng}")', set()),
        (three + f' and not space="{eng}"', set()),
        (three + f' and not space in ("{eng}")', set()),
        (three + ' and space != "NOSUCHKEY"', {"Guide", "Child", "Grand"}),
        (three + ' and label != "oncall"', {"Guide", "Child"}),
        (three + ' and label not in ("oncall")', {"Guide", "Child"}),
        (three + ' and not label="oncall"', {"Guide", "Child"}),
        (three + ' and not label in ("oncall")', {"Guide", "Child"}),
        (three + ' and not (label = "oncall")', {"Guide", "Child"}),
        (three + ' and label != "oncall" and label != "pager"', {"Guide"}),
        (three + ' and not label="oncall" and not label="pager"', {"Guide"}),
        ("ancestor={Guide} and id != {Child}", {"Grand"}),
        ("ancestor={Guide} and not id={Child}", {"Grand"}),
        # a negated clause alone: real answered every row on the site the clause does not name
        ("id != {Child}", {"Guide", "Grand", "Other", "Post"}),
        ("type != blogpost", {"Guide", "Child", "Grand", "Other"}),
        (f'space != "{eng}"', {"Other", "Post"}),
        ('space != "NOSUCHKEY"', {"Guide", "Child", "Grand", "Other", "Post"}),
        ("parent != {Guide}", {"Guide", "Grand", "Other", "Post"}),
        ("ancestor != {Guide}", {"Guide", "Other", "Post"}),
        ('label != "oncall"', {"Guide", "Child", "Other", "Post"}),
        # a negated `~` clause, `or`, `and` before `or`, and a `not` on a group or on a negated
        # clause, Grand alone carrying `Deep` in its body
        (three + ' and text !~ "Deep"', {"Guide", "Child"}),
        (three + ' and not text ~ "Deep"', {"Guide", "Child"}),
        ('text !~ "Deep"', {"Guide", "Child", "Other", "Post"}),
        (three + ' and text ~ "Deep"', {"Grand"}),
        (three + ' and title !~ "Grand"', {"Guide", "Child"}),
        (three + ' and not title ~ "Grand"', {"Guide", "Child"}),
        ("id={Guide} or id={Child}", {"Guide", "Child"}),
        (three + " and (id={Guide} or id={Child})", {"Guide", "Child"}),
        (three + ' and (ancestor={Guide} or label="oncall")', {"Child", "Grand"}),
        ("id={Guide} or id={Child} and type=blogpost", {"Guide"}),
        ("(id={Guide} or id={Child}) and type=blogpost", set()),
        (three + " and not (id={Child} or id={Grand})", {"Guide"}),
        (three + " and not (id={Child} and type=page)", {"Guide", "Grand"}),
        (three + " and not id != {Child}", {"Child"}),
        (three + " and not ancestor != {Guide}", {"Child", "Grand"}),
        # `space.key`, and `not in (...)`
        (three + f' and space.key = "{eng}"', {"Guide", "Child", "Grand"}),
        (three + f' and space.key in ("{eng}", NOSUCHKEY)', {"Guide", "Child", "Grand"}),
        (three + " and space.key = NOSUCHKEY", set()),
        (three + " and space.key in (NOSUCHKEY, NOPEKEY)", set()),
        (three + f' and space.key = "{eng[0]}\\"{eng[1:]}"', {"Guide", "Child", "Grand"}),
        (three + f" and space.key = '{eng[0]}\"{eng[1:]}'", {"Guide", "Child", "Grand"}),
        (three + f' and space.key = "{eng[0]}\\{eng[1:]}"', set()),
        (three + f' and space.key = "{eng[0]}\\"\\"{eng[1:]}"', set()),
        (three + f' and space = "{eng[0]}\\"{eng[1:]}"', {"Guide", "Child", "Grand"}),
        (three + f" and space = '{eng[0]}\"{eng[1:]}'", {"Guide", "Child", "Grand"}),
        (three + f' and space = "{eng}\\""', {"Guide", "Child", "Grand"}),
        (three + f' and space = "{eng[0]}\\"\\"{eng[1:]}"', set()),
        (three + f' and space = "{eng[0]}\\{eng[1:]}"', set()),
        (three + ' and type = "pa\\"ge"', {"Guide", "Child", "Grand"}),
        (three + ' and text ~ "De\\"ep"', {"Grand"}),
        (three + ' and text ~ "De\\ep"', {"Grand"}),
        (three + ' and text ~ "De\\\\ep"', set()),
        (three + ' and title ~ "Gu\\"ide"', {"Guide"}),
        (three + ' and title ~ "Gu\\ide"', {"Guide"}),
        (three + ' and title ~ "Gu\\\\ide"', set()),
        # `label` was not measured, as no content there carried one: these pin how `_cql_unquote`
        # reads its value
        (three + ' and label = "pag\\"er"', {"Child"}),
        (three + ' and label = "pag\\er"', set()),
        (three + " and id not in ({Guide})", {"Child", "Grand"}),
        (three + " and (id={Guide} or id not in ({Guide},{Child}))", {"Guide", "Grand"}),
        # beside a field this route now reads, the admin's `currentUser()` matching nothing
        (three + " and lastmodified > 2020-01-01", {"Guide", "Child", "Grand"}),
        (three + ' and created >= "2020-01-01"', {"Guide", "Child", "Grand"}),
        (three + " and creator = currentUser()", set()),
        # a function value on a field this route reads names no row here: real answered
        # none for each of the single-value calls, and `recentlyViewedContent` expands to
        # no ids, since the server keeps no recently viewed content
        ("label = currentUser()", set()),
        ('label = now("-1d")', set()),
        ("space.key = currentUser()", set()),
        ("space.key = now()", set()),
        ("ancestor = currentContent()", set()),
        ("parent = currentContent()", set()),
        ("id in recentlyViewedContent(5)", set()),
        ("type=page and id in recentlyViewedContent(5)", set()),
        (three + " and id in recentlyViewedContent(5)", set()),
        ("id in ({Guide}, recentlyViewedContent(5))", {"Guide"}),
        ("id in ({Guide}, recentlyViewedContent(5, 6))", {"Guide"}),
        (three + " and not lastmodified > 2999-01-01", {"Guide", "Child", "Grand"}),
        ('id={Guide} or id={Child} and created >= now("-4w")', {"Guide"}),
        (three + ' and (created >= now("-4w") or id={Guide})', {"Guide"}),
        (three + ' and not (id={Guide} or created >= now("-4w"))', {"Child", "Grand"}),
        # `created` and `lastmodified` on their seconds, a bare date its whole UTC day
        (three + ' and created = "2024-05-12"', {"Guide"}),
        (three + ' and created = "2024/05/12"', {"Guide"}),
        (three + ' and created >= "2024/05/12"', {"Guide", "Grand"}),
        (three + ' and created > "2024-06-01"', {"Grand"}),
        (three + ' and created < "2024-06-01"', {"Guide", "Child"}),
        (three + ' and created <= "2024-03-06"', {"Child"}),
        (three + ' and created >= "2024-06-15"', {"Grand"}),
        (three + ' and created > "2024-06-15 12:00"', {"Grand"}),
        (three + ' and created > "2024-06-15 23:59"', set()),
        (three + ' and created = "2024-06-15 23:23:54"', {"Grand"}),
        (three + ' and created != "2024-05-12"', {"Child", "Grand"}),
        (three + " and lastmodified > 2999-01-01", set()),
        (three + " and not lastmodified > 2020-01-01", set()),
        # relative dates, each boundary after the chain's 2024 dates or ten years back
        (three + ' and created > now("-1d")', set()),
        (three + ' and created > now("-1y")', set()),
        (three + ' and created > now("-10y")', {"Guide", "Child", "Grand"}),
        (three + " and created > startOfYear()", set()),
        (three + ' and created > startOfYear("-10y")', {"Guide", "Child", "Grand"}),
        (three + ' and created > startOfMonth("-60d")', set()),
        (three + ' and created > startOfMonth("-2M")', set()),
        (three + ' and created > startOfDay("-50d")', set()),
        (three + " and created > startOfDay()", set()),
        (three + ' and created > startOfWeek("-7w")', set()),
        (three + ' and created > endOfMonth("-1M")', set()),
        (three + ' and created > endOfMonth("-120M")', {"Guide", "Child", "Grand"}),
        (three + " and created > endOfDay()", set()),
        (three + " and created < endOfDay()", {"Guide", "Child", "Grand"}),
        (three + " and created < endOfWeek()", {"Guide", "Child", "Grand"}),
        (three + " and created < endOfYear()", {"Guide", "Child", "Grand"}),
        (three + ' and created > endOfDay("-10y")', {"Guide", "Child", "Grand"}),
        # relative dates real ran: spaces or a tab around one, a non-ASCII digit, a sign, a number
        # of minutes about 4,083 years ahead, dates before year 1, searched with the year of their
        # era as `_cql_searched_instant` in `backlot.routers.atlassian` records, and 9999-12-30
        (three + ' and created < now("1d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now(" 1d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("1d ")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("\t1d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("\u0665d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("+1d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("100000d")', {"Guide", "Child", "Grand"}),
        (three + ' and created > now("2147483647m")', set()),
        (three + ' and created > now("-800000d")', {"Guide", "Child", "Grand"}),
        (three + ' and created < now("-800000d")', set()),
        (three + ' and created > now("-1500000d")', set()),
        (three + ' and created < now("-1500000d")', {"Guide", "Child", "Grand"}),
        (three + ' and created > now("-3000000d")', set()),
        (three + ' and created >= now("-3000000d")', set()),
        (three + ' and created < now("-3000000d")', {"Guide", "Child", "Grand"}),
        (three + ' and created <= now("-3000000d")', {"Guide", "Child", "Grand"}),
        (three + ' and created = now("-3000000d")', set()),
        (three + f' and created > now("{_days_from_today(-9999, 10, 17)}d")', set()),
        (
            three + f' and created < now("{_days_from_today(-9999, 10, 17)}d")',
            {"Guide", "Child", "Grand"},
        ),
        (
            three + f' and created < now("{_days_from_today(9999, 12, 30)}d")',
            {"Guide", "Child", "Grand"},
        ),
        # `title` under `=` and `in (...)`: the whole title, case aside
        (three + ' and title = "Guide"', {"Guide"}),
        (three + ' and title != "Guide"', {"Child", "Grand"}),
        (three + ' and title in ("Guide", "Grand")', {"Guide", "Grand"}),
        (three + ' and title not in ("Guide")', {"Child", "Grand"}),
        (three + ' and title = "guide"', {"Guide"}),
        (three + ' and title = "My first space"', set()),
    ]
    with client_for(settings, reload=True) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        h = {"Authorization": f"Bearer {written['admin_token']}"}
        content = c.get("/atlassian/wiki/rest/api/content", headers=h).json()["results"]
        ids = {r["title"]: r["id"] for r in content}
        guide = str(ids["Guide"])
        half = len(guide) // 2
        first, second = guide[:half], guide[half:]
        rows += [
            (f'id = "{first}\\"{second}"', {"Guide"}),
            (f"id = '{first}\"{second}'", {"Guide"}),
            (f'id = "{guide}\\""', {"Guide"}),
            (f'id in ("{first}\\"{second}")', {"Guide"}),
            (f'ancestor = "{first}\\"{second}"', {"Child", "Grand"}),
            (f'parent = "{first}\\"{second}"', {"Child"}),
        ]
        answered = {}
        for template, _ in rows:
            cql = template.format(**ids)
            r = c.get("/atlassian/wiki/rest/api/search", headers=h, params={"cql": cql}).json()
            answered[template] = ({x["title"] for x in r["results"]}, r["totalSize"])
        cql = {"cql": 'siteSearch ~ "Deep"'}
        site = c.get("/atlassian/wiki/rest/api/search", headers=h, params=cql).json()
    assert answered == {template: (want, len(want)) for template, want in rows}
    # read as `text ~` is, which over this chain is not real's answer: see `_CQL_READABLE`
    assert {x["title"] for x in site["results"]} == {"Grand"}


def test_confluence_cql_search_takes_about_as_long_over_negated_matches(tmp_path):
    """The search's time over a `text ~` value holding `not id=1` 4000 times, against the same
    value holding `nix id=1`: the clause readers read the matches inside the value as they read
    clauses, and a `not` rides on each one in the first. Both pay a `~` search over a value of the
    same length, and that search's time grows faster than the length, so the negated value is held
    to three times the other's time at one size; the two measured within a tenth of each other
    (2026-11-07, Python 3.14, macOS). Each time is the least of three, the two values taken in
    turn."""
    settings = tiny_corpus(tmp_path, [])
    with client_for(settings) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        h = {"Authorization": f"Bearer {written['admin_token']}"}
        url = "/atlassian/wiki/rest/api/search"
        times = {"not": [], "nix": []}
        answers = {}
        for _ in range(3):
            for word in times:
                cql = 'type=page and text ~ "' + f"{word} id=1 " * 4000 + '"'
                t0 = time.perf_counter()
                r = c.get(url, headers=h, params={"cql": cql})
                times[word].append(time.perf_counter() - t0)
                answers[word] = (r.status_code, r.json()["totalSize"])
    assert answers == {"not": (200, 0), "nix": (200, 0)}
    assert min(times["not"]) < 3 * min(times["nix"])


def test_confluence_cql_search_reads_creator_and_contributor(tmp_path):
    """Pins what :func:`backlot.routers.atlassian.confluence_cql_search` answers a `creator` or
    `contributor` clause: the author's account id as the content reads serve it, and
    `currentUser()` the caller's own, where the admin's matches nothing because the admin token
    carries no email. A new function because no existing test sends the search as a user: the
    structured-clause test above sends it as the admin alone."""
    page = {
        "source_type": "confluence",
        "space": "eng",
        "content": "Body.",
        "visibility": "public",
    }
    settings = tiny_corpus(
        tmp_path,
        [
            {
                **page,
                "doc_id": "q-gp",
                "title": "Guide",
                "author_email": "ava@acme.com",
                "created": "2024-05-12T02:56:26Z",
                "updated": "2024-05-12T02:56:26Z",
            },
            {
                **page,
                "doc_id": "q-c",
                "title": "Child",
                "parent": "q-gp",
                "author_email": "mia@acme.com",
                "created": "2024-03-06T01:34:10Z",
                "updated": "2024-03-06T01:34:10Z",
            },
            {
                **page,
                "doc_id": "q-gc",
                "title": "Grand",
                "parent": "q-c",
                "author_email": "ava@acme.com",
                "created": "2024-06-15T23:23:54Z",
                "updated": "2024-06-15T23:23:54Z",
            },
            {
                **page,
                "doc_id": "q-o",
                "title": "Other",
                "space": "ops",
                "author_email": "priya@acme.com",
                "created": "2024-07-24T22:28:22Z",
                "updated": "2024-07-24T22:28:22Z",
            },
            {
                **page,
                "doc_id": "q-b",
                "title": "Post",
                "space": "ops",
                "subtype": "blogpost",
                "author_email": "ava@acme.com",
                "created": "2024-05-12T04:26:12Z",
                "updated": "2024-05-12T04:26:12Z",
            },
        ],
    )
    rows = [
        ("ava@acme.com", "creator = currentUser()", {"Guide", "Grand", "Post"}),
        ("ava@acme.com", "contributor = currentUser()", {"Guide", "Grand", "Post"}),
        ("ava@acme.com", 'creator = "{mia}"', {"Child"}),
        ("ava@acme.com", 'creator = "{ava}"', {"Guide", "Grand", "Post"}),
        ("ava@acme.com", 'creator = "nobody"', set()),
        ("ava@acme.com", 'creator in ("{ava}", "{mia}")', {"Guide", "Child", "Grand", "Post"}),
        ("ava@acme.com", 'creator != "{ava}"', {"Child", "Other"}),
        ("ava@acme.com", 'creator not in ("{ava}")', {"Child", "Other"}),
        ("ava@acme.com", "type=page and creator = currentUser()", {"Guide", "Grand"}),
        ("ava@acme.com", 'contributor = "{mia}"', {"Child"}),
        ("ava@acme.com", 'contributor != "{ava}"', {"Child", "Other"}),
        ("ava@acme.com", "type=page and not creator = currentUser()", {"Child", "Other"}),
        ("ava@acme.com", 'creator = "{ava}" and title = "Guide"', {"Guide"}),
        ("ava@acme.com", 'creator = currentUser() and title = "Guide"', {"Guide"}),
        ("mia@acme.com", "creator = currentUser()", {"Child"}),
        ("priya@acme.com", "creator = currentUser()", {"Other"}),
        ("admin", "creator = currentUser()", set()),
        ("admin", 'creator = "{ava}"', {"Guide", "Grand", "Post"}),
    ]
    with client_for(settings, reload=True) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        headers = {
            "admin": {"Authorization": f"Bearer {written['admin_token']}"},
            "ava@acme.com": {"Authorization": f"Bearer {tok(written, 'ava@acme.com')}"},
            "mia@acme.com": {"Authorization": f"Bearer {tok(written, 'mia@acme.com')}"},
            "priya@acme.com": {"Authorization": f"Bearer {tok(written, 'priya@acme.com')}"},
        }
        listed = c.get("/atlassian/wiki/rest/api/content", headers=headers["admin"]).json()
        ids = {r["title"]: r["id"] for r in listed["results"]}
        accounts = {}
        for name, title in (("ava", "Guide"), ("mia", "Child")):
            read = c.get(
                f"/atlassian/wiki/rest/api/content/{ids[title]}",
                headers=headers["admin"],
                params={"expand": "history"},
            ).json()
            accounts[name] = read["history"]["createdBy"]["accountId"]
        answered = {}
        for caller, template, _ in rows:
            cql = template.format(**accounts)
            r = c.get(
                "/atlassian/wiki/rest/api/search", headers=headers[caller], params={"cql": cql}
            ).json()
            answered[(caller, template)] = ({x["title"] for x in r["results"]}, r["totalSize"])
        refused = c.get(
            "/atlassian/wiki/rest/api/search",
            headers=headers["ava@acme.com"],
            params={"cql": "filesize = currentUser()"},
        ).json()["message"]
    assert answered == {(caller, cql): (want, len(want)) for caller, cql, want in rows}
    # the refusal of a value names the caller's account as `currentUser()` reads it
    assert refused == _CQL_PREFIX + _CQL_FILESIZE + accounts["ava"]


def test_confluence_cql_search_reads_its_rows_once_in_a_needed_terms_order(tmp_path, monkeypatch):
    """The rows :func:`backlot.routers.atlassian.confluence_cql_search` reads for each query, as
    the comment above its evaluator gives them, and their order. Each page says `alpha` and `beta`
    a different number of times, so the two terms rank the four pages in opposite orders, and
    neither is the order they are listed in."""
    page = {
        "source_type": "confluence",
        "space": "eng",
        "author_email": "ava@acme.com",
        "visibility": "public",
    }
    words = {n: " ".join(["alpha"] * n + ["beta"] * (5 - n)) for n in (2, 4, 1, 3)}
    settings = tiny_corpus(
        tmp_path,
        [
            {**page, "doc_id": f"rank-{n}", "title": f"P{n}", "content": text}
            for n, text in words.items()
        ],
    )
    rows = [
        # cql, the titles in the order served, and how many times the corpus is listed and a
        # term searched
        ('text ~ "alpha"', ["P4", "P3", "P2", "P1"], 0, 1),
        ('text ~ "beta"', ["P1", "P2", "P3", "P4"], 0, 1),
        ('text ~ "alpha" and text ~ "beta"', ["P4", "P3", "P2", "P1"], 0, 2),
        ('type = page and text ~ "beta"', ["P1", "P2", "P3", "P4"], 0, 1),
        ('text ~ "alpha" or type = page', ["P4", "P1", "P2", "P3"], 1, 1),
        ("type = page", ["P4", "P1", "P2", "P3"], 1, 0),
    ]
    reads = []

    def spying(name):
        read = getattr(store, name)

        def spy(*args, **kwargs):
            reads.append(name)
            return read(*args, **kwargs)

        return spy

    with client_for(settings, reload=True) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        h = {"Authorization": f"Bearer {written['admin_token']}"}
        for name in ("list_documents", "search_documents"):
            monkeypatch.setattr(store, name, spying(name))
        answered = {}
        for cql, *_ in rows:
            reads.clear()
            r = c.get("/atlassian/wiki/rest/api/search", headers=h, params={"cql": cql}).json()
            titles = [x["title"] for x in r["results"]]
            answered[cql] = (titles, reads.count("list_documents"), reads.count("search_documents"))
    assert answered == {cql: tuple(answer) for cql, *answer in rows}


_CQL_REQUIRED = {
    "statusCode": 400,
    "data": {"authorized": True, "valid": True, "errors": [], "successful": True},
    "message": (
        "com.atlassian.confluence.api.service.exceptions.api.BadRequestException: "
        "cql query parameter is required"
    ),
}
_LIMIT_BELOW_ZERO = {
    "statusCode": 400,
    "message": "java.lang.IllegalArgumentException: limit cannot be less than zero",
}


_NO_FIRST_CQL = [
    ("", 400, _CQL_REQUIRED),
    ("cql=", 400, _CQL_REQUIRED),
    ("cql", 400, _CQL_REQUIRED),
    ("CQL=type%3Dpage", 400, _CQL_REQUIRED),
    ("cql=&cql=type%3Dpage", 400, _CQL_REQUIRED),
    ("cql=type%3Dpage&cql=", 200, None),
    ("limit=-1", 400, _CQL_REQUIRED),
    ("cql=type%3Dpage&limit=-1", 400, _LIMIT_BELOW_ZERO),
    ("cql=%20&limit=-1", 400, _LIMIT_BELOW_ZERO),
    ("cql=&limit=abc", 404, None),
    ("cql=&start=abc", 404, None),
]


def _no_first_cql(client, admin_h, query, status, body):
    """The requests :func:`backlot.errors.atlassian.cql_required` records, beside the 404 that comes
    ahead of it and the requests that pass it on to the negative refusal or to the search."""
    r = client.get(f"/atlassian/wiki/rest/api/search?{query}", headers=admin_h)
    assert r.status_code == status, r.text
    if body is not None:
        assert r.json() == body


def test_confluence_cql_search_refuses_a_request_with_no_first_cql(client, admin_h):
    assert _failures(_no_first_cql, _NO_FIRST_CQL, client, admin_h) == {}


def test_confluence_cql_search_refuses_malformed_context(client, admin_h):
    """A row's `cqlcontext` is refused with :func:`backlot.errors.atlassian.cql_context_not_parsed`,
    naming the first value sent, or served the matching results; the last three
    rows place the refusal among the route's other 400s."""
    url = "/atlassian/wiki/rest/api/search"
    page = [("cql", "type=page"), ("limit", "1")]
    baseline = client.get(url, headers=admin_h, params=page).json()
    served = (baseline["totalSize"], [row["content"]["id"] for row in baseline["results"]])
    exception = "com.atlassian.confluence.api.service.exceptions.api.BadRequestException: "
    refused = exception + "Could not parse Search Context from cql context param "
    invalid = (
        "nope",
        '{"a":',
        "[]",
        "1",
        '""',
        "true",
        " ",
        '{"a":NaN}',
        '{"a":Infinity}',
        "{'a':1}",
        '{"a":' + "1" * 1001 + "}",
        '{"a":' + "1" * 4301 + "}",
        '{"a":1.' + "1" * 999 + "e1}",
        '{"a":' + "[" * 1000 + "]" * 1000 + "}",
        '{"spaceKey":{}}',
        '{"spaceKey":["x"]}',
        '{"contentId":"abc"}',
        '{"contentId":" 1"}',
        '{"contentId":"9223372036854775808"}',
        '{"contentId":9223372036854775808}',
        '{"contentId":1.0}',
        '{"contentId":true}',
        '{"contentStatuses":"current"}',
        '{"contentStatuses":[1]}',
        # real answers these two with a null-pointer 500
        "null",
        '{"contentStatuses":[null]}',
    )
    valid = (
        "{}",
        '{"a":1}',
        '{"spaceKey":1}',
        '{"spaceKey":"MFS"}',
        '{"spaceKey":"ZZNOPE"}',
        "",
        " {} ",
        '{"a":1} x',
        '{"a":1}{"b":2}',
        '{"a":-' + "1" * 1000 + "}",
        '{"a":1.' + "1" * 998 + "e1}",
        '{"a":' + "[" * 500 + "]" * 500 + "}",
        '{"spaceKey":null}',
        '{"spaceKey":true}',
        '{"contentId":"+1"}',
        '{"contentId":"\u0665"}',
        '{"contentId":"0123"}',
        '{"contentId":-9223372036854775808}',
        '{"contentId":null}',
        '{"contentStatuses":["current"]}',
        '{"contentStatuses":["Current"]}',
        '{"contentStatuses":["CURRENT"]}',
        '{"contentStatuses":["trashed"]}',
        '{"contentStatuses":["nope"]}',
        '{"contentStatuses":["current","draft"]}',
        '{"contentStatuses":["nope","draft"]}',
        '{"contentStatuses":[]}',
        '{"contentStatuses":null}',
    )
    # The status cases measured in confluence_cql_search, beside the parsing cases above.
    empty = (
        '{"contentStatuses":["draft"]}',
        '{"contentStatuses":["archived"]}',
        '{"contentStatuses":["draft","archived"]}',
        '{"contentStatuses":["DRAFT"]}',
        '{"contentStatuses":["Draft"]}',
        '{"contentStatuses":["ARCHIVED"]}',
        '{"contentStatuses":["draft","draft"]}',
        '{"contentStatuses":["archived","draft"]}',
    )
    rows = [
        *(([*page, ("cqlcontext", value)], 200, (0, [])) for value in empty),
        *(([*page, ("cqlcontext", value)], 400, refused + value) for value in invalid),
        *(([*page, ("cqlcontext", value)], 200, served) for value in valid),
        ([*page, ("cqlcontext", ""), ("cqlcontext", "nope")], 200, served),
        ([*page, ("cqlcontext", "nope"), ("cqlcontext", "{}")], 400, refused + "nope"),
        (
            [("limit", "1"), ("cqlcontext", "nope")],
            400,
            exception + "cql query parameter is required",
        ),
        ([("cql", "type=page"), ("limit", "-1"), ("cqlcontext", "nope")], 400, refused + "nope"),
        ([("cql", "type=page and"), ("limit", "1"), ("cqlcontext", "nope")], 400, refused + "nope"),
    ]
    got = []
    for query, _, _ in rows:
        r = client.get(url, headers=admin_h, params=query)
        body = r.json()
        answer = (
            body.get("message")
            if r.status_code != 200
            else (body["totalSize"], [row["content"]["id"] for row in body["results"]])
        )
        got.append((query, r.status_code, answer))
    assert got == rows
    assert routers_atlassian._cql_context('{"a":' + "[" * 10**6 + "]" * 10**6 + "}") is None


def test_confluence_cql_search_reads_its_content_type_as_jaxrs_does(client, admin_h):
    """Pins the search's `Content-Type` refusal (``_refuse_the_search_media_type`` and
    ``_CONFLUENCE_JAXRS_GETS`` in ``backlot.routers.atlassian``), with no credential and with one,
    against `Accept` and on a `HEAD`."""
    url = "/atlassian/wiki/rest/api/search?cql=type%3Dpage"
    for credential in ({}, admin_h):
        r = client.get(url, headers={**credential, "Content-Type": "text/plain"})
        assert r.status_code == 415 and r.content == b"", r.text
        assert r.headers.get("content-type") is None
        r = client.get(url, headers={**credential, "Content-Type": "foo"})
        assert r.status_code == 400, r.text
        assert r.content == errors_atlassian.tomcat_page(400).encode()
        assert r.headers["content-type"] == errors_atlassian.TOMCAT_MEDIA_TYPE
    # ahead of the operation's own 400 for a `cql` that names nothing, and on a `HEAD`
    r = client.get(
        "/atlassian/wiki/rest/api/search", headers={**admin_h, "Content-Type": "text/plain"}
    )
    assert r.status_code == 415, r.text
    r = client.head(url, headers={"Content-Type": "text/plain"})
    assert r.status_code == 415, r.text
    r = client.get(url, headers={**admin_h, "Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    twice = [*admin_h.items(), ("Content-Type", _JSON_TYPE), ("Content-Type", _JSON_TYPE)]
    r = sent_as(client, "GET", url, twice)
    assert r.status_code == 400 and r.content == errors_atlassian.tomcat_page(400).encode()
    # ahead of the 406, and the 415 behind the 400 for an `Accept` Jersey cannot parse
    for accept, ctype, status, ctype_out in [
        ("application/xml", "text/plain", 415, None),
        ("application/xml", "foo", 400, errors_atlassian.TOMCAT_MEDIA_TYPE),
        ("application/json;q=2", "foo", 400, errors_atlassian.TOMCAT_MEDIA_TYPE),
        ("application/json;q=2", "text/plain", 400, "text/plain"),
        ("application/xml", "application/json", 406, None),
    ]:
        r = client.get(url, headers={**admin_h, "Accept": accept, "Content-Type": ctype})
        assert (r.status_code, r.headers.get("content-type")) == (status, ctype_out), r.text
    # where a Spring GET answers either type as it answers none
    for ctype in ("text/plain", "foo"):
        r = client.get("/atlassian/wiki/rest/api/content/1", headers={"Content-Type": ctype})
        assert r.status_code == 403, r.text


def test_confluence_cql_search_with_no_tilde_selects_by_its_clauses(tmp_path):
    """Pins what :func:`backlot.routers.atlassian.confluence_cql_search` says a CQL with no `~`
    clause answers, for the admin and for a caller one page is hidden from, and which value of a
    repeated `cql` is searched.

    Not SAMPLE: it holds pages alone, so a `type` clause would select the same rows as no clause."""
    from backlot import synth

    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "doc_id": "q-guide",
                "space": "eng",
                "title": "Guide",
                "content": "Body.",
                "author_email": "ava@acme.com",
                "visibility": "public",
                "labels": ["runbook"],
            },
            {
                "source_type": "confluence",
                "doc_id": "q-post",
                "space": "eng",
                "subtype": "blogpost",
                "title": "Post",
                "content": "Body.",
                "author_email": "ava@acme.com",
                "visibility": "public",
            },
            {
                "source_type": "confluence",
                "doc_id": "q-shut",
                "space": "ops",
                "title": "Shut",
                "content": "Body.",
                "author_email": "bob@acme.com",
                "visibility": "private",
            },
        ],
    )
    eng, ops = synth.confluence_space_key("eng"), synth.confluence_space_key("ops")
    rows = [
        # cql, the titles the admin is served, the titles ava is served. A list goes out as a
        # repeated `cql`, read from its first value as `cql_required` records.
        ("type=page", {"Guide", "Shut"}, {"Guide"}),
        ("type=blogpost", {"Post"}, {"Post"}),
        (f"space={eng}", {"Guide", "Post"}, {"Guide", "Post"}),
        (f"space={eng} and type=page", {"Guide"}, {"Guide"}),
        (f"space={eng.lower()}", {"Guide", "Post"}, {"Guide", "Post"}),
        (f'space="{ops.lower()}"', {"Shut"}, set()),
        ("space=OPS", {"Shut"}, set()),
        ("label=runbook", {"Guide"}, {"Guide"}),
        ("space=NOPE", set(), set()),
        ('title="Guide"', {"Guide"}, {"Guide"}),  # `title` under `=` is read: the whole title
        ("type != blogpost", {"Guide", "Shut"}, {"Guide"}),
        (f'space != "{eng}"', {"Shut"}, set()),
        (["type=page", f"space={eng}"], {"Guide", "Shut"}, {"Guide"}),
        ("(" * 1000 + "type=page" + ")" * 1000, {"Guide", "Shut"}, {"Guide"}),
        ("(type=page and " * 350 + "type=page" + ")" * 350, {"Guide", "Shut"}, {"Guide"}),
        ("(id=1 or " * 500 + "type=page" + ")" * 500, {"Guide", "Shut"}, {"Guide"}),
        ("type=page" + " and not (id=1" * 380 + ")" * 380, {"Guide", "Shut"}, {"Guide"}),
        ("type=page" + " or id=1" * 800, {"Guide", "Shut"}, {"Guide"}),
    ]
    with client_for(settings, reload=True) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        tokens = {u["email"]: u["token"] for u in written["users"]}
        callers = {
            "admin": {"Authorization": f"Bearer {written['admin_token']}"},
            "ava": {"Authorization": f"Bearer {tokens['ava@acme.com']}"},
        }
        for cql, admin, ava in rows:
            for who, want in (("admin", admin), ("ava", ava)):
                r = c.get(
                    "/atlassian/wiki/rest/api/search", headers=callers[who], params={"cql": cql}
                ).json()
                assert {x["title"] for x in r["results"]} == want, (cql, who)
                assert r["totalSize"] == len(want), (cql, who)


def test_confluence_storage_roundtrip(client, admin_h, ro_conn):
    doc = ro_conn.execute("SELECT * FROM confluence_pages LIMIT 1").fetchone()
    cid = doc["id"]
    page = client.get(
        f"/atlassian/wiki/rest/api/content/{cid}",
        headers=admin_h,
        params={"expand": "body.storage"},
    ).json()
    xhtml = page["body"]["storage"]["value"]
    # invert _storage: join paragraphs on \n\n, drop the wrapping tags, unescape
    from html import unescape

    text = xhtml.replace("</p><p>", "\n\n")
    text = re.sub(r"</?p>", "", text)
    assert unescape(text).strip() == doc["content"].strip()


_ENTITY_TEXT = "'\"\u00e9\u2014\u0160\u0161\u00a0\u2603\u2329&<>"
_ENTITY_STORAGE = "'&quot;&eacute;&mdash;\u0160\u0161&nbsp;\u2603&lang;&amp;&lt;&gt;"
_ENTITY_RENDERED = "'&quot;\u00e9\u2014\u0160\u0161\u00a0\u2603\u2329&amp;&lt;&gt;"
_LAYOUT = '<div class="contentLayout2"><div class="columnLayout single">{}</div></div>'


@pytest.mark.parametrize(
    "route, representation, value",
    [
        ("", "storage", f"<p>{_ENTITY_STORAGE}</p>"),
        ("", "view", _LAYOUT.format(f'<p class="auto-cursor-target">{_ENTITY_RENDERED}</p>')),
        ("", "export_view", _LAYOUT.format(f"<p>{_ENTITY_RENDERED}</p>")),
        ("/child/comment", "storage", f"<p>{_ENTITY_STORAGE}</p>"),
        (
            "/child/comment",
            "view",
            _LAYOUT.format(f'<p class="auto-cursor-target">{_ENTITY_RENDERED}</p>'),
        ),
    ],
)
def test_confluence_a_body_is_written_with_each_representations_entities(
    tmp_path, route, representation, value
):
    """A page's body and its comment's, holding characters
    `backlot.routers.atlassian._CONFLUENCE_STORAGE_ENTITIES` records real writing."""
    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "doc_id": "entities",
                "space": "eng",
                "title": "P",
                "content": _ENTITY_TEXT,
                "author_email": "a@x.com",
                "visibility": "public",
                "comments": [{"content": _ENTITY_TEXT, "author_email": "b@x.com"}],
            }
        ],
    )
    page = served_id("confluence", "entities")
    with client_for(s, reload=True) as c:
        r = c.get(
            f"/atlassian/wiki/rest/api/content/{page}{route}",
            headers={"Authorization": f"Bearer {s.admin_token}"},
            params={"expand": f"body.{representation}"},
        )
    assert r.status_code == 200, r.text
    body = r.json()["results"][0]["body"] if route else r.json()["body"]
    assert body[representation]["value"] == value


def test_atlassian_errors_use_atlassian_envelope(client, admin_h):
    # atlassian-python-api's Confluence client does response.json()["message"] on any error, so
    # Backlot must shape /atlassian errors like Cloud does, not {"detail"}: each product's own two
    # members (`errors.atlassian.http_body`).
    r = client.get("/atlassian/wiki/rest/api/content/999999")  # unauthenticated -> 403
    assert r.status_code == 403
    assert sorted(r.json()) == ["message", "statusCode"] and r.json()["statusCode"] == 403
    r2 = client.get(
        "/atlassian/wiki/rest/api/content/abc", headers=admin_h
    )  # an id `ContentId` cannot read -> Spring's 400
    assert r2.status_code == 400 and sorted(r2.json()) == ["message", "statusCode"]
    # non-atlassian paths keep FastAPI's default {"detail"} envelope
    r3 = client.get("/no-such-route")
    assert r3.status_code == 404 and "detail" in r3.json() and "message" not in r3.json()


def _malformed_escape(client, admin_h, path, authorization, status, body):
    headers = {} if authorization is None else admin_h
    r = client.get(f"/atlassian{path}", headers=headers)
    assert r.status_code == status, r.text[:200]
    if body is not None:
        assert r.headers["content-type"] == "application/json"
        assert r.json() == body


def test_confluence_listings_refuse_a_query_holding_a_broken_escape(client, admin_h):
    """Each row as Confluence Cloud answered it, `999999999` naming no content and an
    ``authorization`` of None sending no credential."""
    key = client.get("/atlassian/wiki/rest/api/space?limit=1", headers=admin_h).json()["results"][
        0
    ]["key"]

    def broken(path, index, site=""):
        message = f"java.lang.IllegalArgumentException: Malformed escape pair at index {index}: "
        return path, "admin", *_bare(400, message + site + path)

    content = "/wiki/rest/api/content"
    missing = f"{content}/999999999"
    abc = _bare(
        400,
        "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: "
        "Failed to convert value of type 'java.lang.String' to required type 'int'; "
        'nested exception is java.lang.NumberFormatException: For input string: "abc"',
    )
    rows = [
        # the broken shapes, in a value and in a parameter's name
        broken("/wiki/rest/api/space?x=%zz", 23),
        broken("/wiki/rest/api/space?x=%", 23),
        broken("/wiki/rest/api/space?x=%2", 23),
        broken("/wiki/rest/api/space?%zz=1", 21),
        broken("/wiki/rest/api/space?%u005c=1", 21),
        # each paged listing, `child/attachment` naming the site
        broken(f"{content}?limit=1&x=%zz", 33),
        broken(f"{missing}/child/page?x=%zz", 46),
        broken(f"{missing}/child/comment?x=%zz", 49),
        broken(f"{missing}/child/attachment?x=%zz", 69, site="http://testserver"),
        broken(f"{missing}/label?x=%zz", 41),
        # ahead of a negative or zero page, a page past Java's `int`, a type, a `postingDay` that
        # does not read, an `orderby` and a missing key or id
        broken("/wiki/rest/api/space?limit=-1&x=%zz", 32),
        broken("/wiki/rest/api/space?spaceKey=NOSUCHZZ&x=%zz", 41),
        broken(f"{content}?start=-1&x=%zz", 34),
        broken(f"{content}?type=comment&x=%zz", 38),
        broken(f"{content}?type=nope&x=%zz", 35),
        broken(f"{content}?type=attachment&x=%zz", 41),
        broken(f"{content}?spaceKey=NOSUCHZZ&x=%zz", 43),
        broken(f"{content}?postingDay=nope&x=%zz", 41),
        broken(f"{content}?x=%zz&postingDay=nope", 25),
        broken(f"{content}?orderby=bogus&x=%zz", 39),
        broken(f"{content}?x=%zz&orderby=bogus", 25),
        broken(f"{content}?orderby=id&x=%zz", 36),
        broken(f"{missing}/child/page?limit=-1&x=%zz", 55),
        broken(f"{missing}/child/comment?limit=-1&x=%zz", 58),
        broken(
            f"{missing}/child/attachment?start=2147482648&limit=1001&x=%zz",
            97,
            site="http://testserver",
        ),
        broken(f"{missing}/label?limit=0&x=%zz", 49),
        # behind the conversion, the bound on `start`, the label prefix, `space`'s `status` and
        # blank `label`, and the anonymous 403
        ("/wiki/rest/api/space?limit=abc&x=%zz", "admin", *abc),
        ("/wiki/rest/api/space?limit=abc&status=bogus&x=%zz", "admin", *abc),
        (f"{missing}/child/attachment?limit=abc&x=%zz", "admin", *abc),
        (f"{content}?start=100001&x=%zz", "admin", *_START),
        (
            f"{missing}/label?prefix=bogus&x=%zz",
            "admin",
            *_service(400, "api.BadRequestException", "Could not convert label prefixes :[bogus]"),
        ),
        ("/wiki/rest/api/space?status=bogus&x=%zz", "admin", *_unrecognized_status("bogus")),
        ("/wiki/rest/api/space?label=,&x=%zz", "admin", *_BLANK_LABEL),
        ("/wiki/rest/api/space?x=%zz&label=,", "admin", *_BLANK_LABEL),
        (
            "/wiki/rest/api/space?x=%zz",
            None,
            *_bare(
                403,
                "com.atlassian.confluence.mvc.rest.common.exception."
                "StacklessResponseStatusException: 403 FORBIDDEN "
                '"Request rejected because caller cannot access Confluence"',
            ),
        ),
        # a whole escape, and a route that pages nothing
        ("/wiki/rest/api/space?x=%20ab", "admin", 200, None),
        (f"/wiki/rest/api/space/{key}?x=%zz", "admin", 200, None),
    ]
    assert _failures(_malformed_escape, rows, client, admin_h) == {}


def test_confluence_content_refuses_a_malformed_posting_day(client, admin_h):
    """Confluence Cloud's answers, as `_refuse_a_malformed_posting_day` records them, but for the
    rows under the last comment: real answered those a 500, which is not copied."""

    def joda(message):
        return _bare(400, f"org.joda.time.IllegalFieldValueException: {message}")

    years = "must be in the range [-292275055,292278994]"
    # fmt: off
    rows = [
        # the first of the first three parts that does not read as an `int`
        ("nope", _not_a_number("nope")),
        ("nope-13-45", _not_a_number("nope")),
        ("2026-13-xx", _not_a_number("xx")),
        ("2026-13-45x", _not_a_number("45x")),
        ("2026-01-01T00:00", _not_a_number("01T00:00")),
        (" 2026-01-01", _not_a_number(" 2026")),
        ("2026-01-01 ", _not_a_number("01 ")),
        ("2026--01", _not_a_number("")),
        ("-2026-01-01", _not_a_number("")),
        ("3000000000-01-01", _not_a_number("3000000000")),
        ("99999999999999999999-01-01", _not_a_number("99999999999999999999")),
        ("2026-2147483648-01", _not_a_number("2147483648")),
        ("2026-01-2147483648", _not_a_number("2147483648")),
        # a year, a month or a day out of range
        ("300000000-13-45", joda(f"Value 300000000 for year {years}")),
        ("300000000-01-01", joda(f"Value 300000000 for year {years}")),
        ("2147483647-01-01", joda(f"Value 2147483647 for year {years}")),
        ("292278995-01-01", joda(f"Value 292278995 for year {years}")),
        ("2026-13-45", joda("Value 13 for monthOfYear must be in the range [1,12]")),
        ("2026-00-01", joda("Value 0 for monthOfYear must be in the range [1,12]")),
        ("2026-01-45", joda("Value 45 for dayOfMonth must be in the range [1,31]: year: 2026 month: 1")),
        ("2026-01-00", joda("Value 0 for dayOfMonth must be in the range [1,31]: year: 2026 month: 1")),
        ("2026-02-30", joda("Value 30 for dayOfMonth must be in the range [1,28]: year: 2026 month: 2")),
        ("2025-02-29", joda("Value 29 for dayOfMonth must be in the range [1,28]: year: 2025 month: 2")),
        ("1900-02-29", joda("Value 29 for dayOfMonth must be in the range [1,28]: year: 1900 month: 2")),
        ("2026-04-31", joda("Value 31 for dayOfMonth must be in the range [1,30]: year: 2026 month: 4")),
        # a day
        ("", (200, None)),
        ("2026-01-01", (200, None)),
        ("2026-1-1", (200, None)),
        ("2026-09-03", (200, None)),
        ("2026-12-01", (200, None)),
        ("2026-12-31", (200, None)),
        ("2024-02-29", (200, None)),
        ("2000-02-29", (200, None)),
        ("0-02-29", (200, None)),
        ("0-01-01", (200, None)),
        ("+2026-01-01", (200, None)),
        ("2026-+1-01", (200, None)),
        ("\u0662\u0660\u0662\u0666-01-01", (200, None)),
        ("2026-\u0660\u0661-01", (200, None)),
        ("2026-01-01-x", (200, None)),
        ("2026-01-01-", (200, None)),
        # real's 500s
        ("20260101", (200, None)),
        ("2026", (200, None)),
        ("2026-1", (200, None)),
        ("2026-13", (200, None)),
        ("2026-13-", (200, None)),
        ("-", (200, None)),
        ("--", (200, None)),
        ("292278993-01-01", (200, None)),
        ("292278994-01-01", (200, None)),
    ]
    # fmt: on
    got, want = {}, {}
    for value, answer in rows:
        for extra in ({}, {"type": "blogpost"}):
            r = client.get(
                "/atlassian/wiki/rest/api/content",
                params={"postingDay": value, **extra},
                headers=admin_h,
            )
            key = (value, extra.get("type"))
            got[key] = (r.status_code, r.json() if r.status_code != 200 else None)
            want[key] = answer
    assert got == want


def test_confluence_content_lists_the_pages_created_on_a_posting_day_by_title(tmp_path):
    corpus = [
        {
            "source_type": "confluence",
            "doc_id": doc_id,
            "space": "Ops",
            "title": title,
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "created": created,
        }
        for doc_id, title, created in (
            ("a", "Runbook", "2026-09-03T05:42:10Z"),
            ("b", "Agenda", "2026-09-03T05:42:46Z"),
            ("c", "Minutes", "2026-09-03T05:42:37Z"),
            ("d", "Backlog", "2026-09-04T05:42:10Z"),
        )
    ]
    rows = [
        ({"postingDay": "2026-09-03"}, ["Agenda", "Minutes", "Runbook"], set()),
        ({"postingDay": "2026-09-03", "limit": 2}, ["Agenda", "Minutes"], {"next"}),
        ({"postingDay": "2026-09-03", "limit": 2, "start": 2}, ["Runbook"], {"prev"}),
        (
            {"postingDay": "2026-09-03", "orderby": "history.createdDate"},
            ["Runbook", "Minutes", "Agenda"],
            set(),
        ),
        (
            {"postingDay": "2026-09-03", "orderby": "history.createdDate desc"},
            ["Agenda", "Minutes", "Runbook"],
            set(),
        ),
        (
            {"postingDay": "2026-09-03", "orderby": "title desc"},
            ["Runbook", "Minutes", "Agenda"],
            set(),
        ),
        (
            {"postingDay": "2026-09-03", "orderby": "history.createdDate", "limit": 2},
            ["Runbook", "Minutes"],
            {"next"},
        ),
        (
            {"postingDay": "2026-09-03", "orderby": "history.createdDate", "limit": 2, "start": 2},
            ["Agenda"],
            {"prev"},
        ),
        ({"postingDay": "2026-09-04"}, ["Backlog"], set()),
        ({"postingDay": "2026-09-05"}, [], set()),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        headers = {"Authorization": f"Bearer {token}"}
        got = {}
        for params, _, _ in rows:
            body = client.get(
                "/atlassian/wiki/rest/api/content", headers=headers, params=params
            ).json()
            got[tuple(params.items())] = (
                [page["title"] for page in body["results"]],
                {"next", "prev"} & set(body["_links"]),
            )
    assert got == {tuple(params.items()): (titles, links) for params, titles, links in rows}


def test_confluence_content_list_orders_by_orderby(client, admin_h):
    """`orderby` sorts the listing before pagination: `title` by title and `history.createdDate`
    by creation time, ascending unless the value ends with ` desc`, each `desc` the reverse of
    its ascending order. The title order pinned here is code-point order, which does not
    reproduce locale-specific collation (see
    :func:`backlot.routers.atlassian._sort_content_rows`)."""
    rows = [
        (
            {"orderby": "title"},
            ["Compensation Bands 2026", "Engineering Handbook", "On-call Runbook"],
            set(),
        ),
        (
            {"orderby": "title desc"},
            ["On-call Runbook", "Engineering Handbook", "Compensation Bands 2026"],
            set(),
        ),
        (
            {"orderby": "history.createdDate"},
            ["Engineering Handbook", "On-call Runbook", "Compensation Bands 2026"],
            set(),
        ),
        (
            {"orderby": "history.createdDate desc"},
            ["Compensation Bands 2026", "On-call Runbook", "Engineering Handbook"],
            set(),
        ),
        (
            {"orderby": "history.createdDate", "limit": 2},
            ["Engineering Handbook", "On-call Runbook"],
            {"next"},
        ),
        (
            {"orderby": "history.createdDate", "limit": 2, "start": 2},
            ["Compensation Bands 2026"],
            {"prev"},
        ),
        (
            {"orderby": "title desc", "limit": 2, "start": 2},
            ["Compensation Bands 2026"],
            {"prev"},
        ),
    ]
    got = {}
    for params, _, _ in rows:
        body = client.get("/atlassian/wiki/rest/api/content", headers=admin_h, params=params).json()
        got[tuple(params.items())] = (
            [page["title"] for page in body["results"]],
            {"next", "prev"} & set(body["_links"]),
        )
    assert got == {tuple(params.items()): (titles, links) for params, titles, links in rows}


def test_confluence_content_list_reverses_equal_titles_under_desc_and_pages_the_sorted_listing(
    tmp_path,
):
    """A listing sorted by `orderby` pages as slices of one order, and `title desc` reverses pages
    that share a title (see :func:`backlot.routers.atlassian._sort_content_rows`)."""
    corpus = [
        {
            "source_type": "confluence",
            "doc_id": doc_id,
            "space": space,
            "title": title,
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
            "created": created,
        }
        for doc_id, space, title, created in (
            ("a", "One", "Overview", "2026-09-03T05:42:10Z"),
            ("b", "Two", "Overview", "2026-09-15T06:11:52Z"),
            ("c", "One", "Notes", "2026-09-03T05:42:20Z"),
            ("d", "Two", "Notes", "2026-09-03T05:42:30Z"),
            ("e", "One", "Zeta", "2026-09-03T05:42:40Z"),
        )
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        headers = {"Authorization": f"Bearer {token}"}

        def listing(**params):
            body = client.get(
                "/atlassian/wiki/rest/api/content",
                headers=headers,
                params={"expand": "space", "limit": 50, **params},
            ).json()
            return [(page["title"], page["space"]["key"]) for page in body["results"]]

        by_id = listing()
        ascending = listing(orderby="title")
        descending = listing(orderby="title desc")
        windows = {
            (orderby, start): listing(orderby=orderby, limit=2, start=start)
            for orderby in ("title", "title desc")
            for start in range(len(by_id))
        }
    assert len({title for title, _ in ascending}) < len(ascending)
    assert ascending == sorted(by_id, key=lambda row: row[0])
    assert descending == ascending[::-1]
    assert windows == {
        (orderby, start): full[start : start + 2]
        for orderby, full in (("title", ascending), ("title desc", descending))
        for start in range(len(by_id))
    }


def test_confluence_spaces_are_paged_not_served_whole(client, admin_h, tokens):
    """Measured against a live Confluence Cloud site on 2026-09-17: `space` reads `limit`/`start`
    and answers a page, with `_links.next`/`.prev` shaped like
    :func:`backlot.pagination.confluence_page_links`."""
    unpaged = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()
    names = [s["name"] for s in unpaged["results"]]
    assert names == [
        "handbook",
        "people-ops",
    ]  # the order every slice below relies on (see confluence_spaces's own comment on why)
    assert unpaged["start"] == 0 and unpaged["limit"] == 25 and unpaged["size"] == 2
    assert unpaged["_links"] == {
        "base": "http://testserver/wiki",
        "context": "/wiki",
        "self": "http://testserver/wiki/rest/api/space",
    }  # a full page: no next, no prev. `self` carries no query string for a request that sends
    # none of `limit`/`start`/`expand`/`spaceKey` — the only parameters this route reads.

    # `_site` echoes the caller's own Host, not a fixed org name — proved here since this route's
    # `base`/`self` are the only place that claim goes untested.
    via_alias = client.get(
        "/atlassian/wiki/rest/api/space", headers={**admin_h, "Host": "example.test"}
    ).json()
    assert via_alias["_links"]["base"] == "http://example.test/wiki"
    assert via_alias["_links"]["self"] == "http://example.test/wiki/rest/api/space"

    first = client.get("/atlassian/wiki/rest/api/space?limit=1", headers=admin_h).json()
    assert [s["name"] for s in first["results"]] == ["handbook"]
    assert (first["start"], first["limit"], first["size"]) == (0, 1, 1)
    assert first["_links"]["next"] == "/rest/api/space?next=true&limit=1&start=1"
    assert "prev" not in first["_links"]

    second = client.get("/atlassian/wiki/rest/api/space?start=1", headers=admin_h).json()
    assert [s["name"] for s in second["results"]] == ["people-ops"]
    assert (second["start"], second["limit"], second["size"]) == (1, 25, 1)
    assert second["_links"]["prev"] == "/rest/api/space?prev=true&limit=1&start=0"
    assert "next" not in second["_links"]

    # expand rides into next/prev/self too — see confluence_page_links for the ordering.
    expanded_first = client.get(
        "/atlassian/wiki/rest/api/space?limit=1&expand=description", headers=admin_h
    ).json()
    # a bare `description` carries no value (see `_space_description`'s own docstring) — its
    # `_expandable` moving under the per-space entry is enough to prove `expand` reached `_space`.
    assert expanded_first["results"][0]["description"] == {"_expandable": {"view": "", "plain": ""}}
    assert (
        expanded_first["_links"]["next"]
        == "/rest/api/space?next=true&expand=description&limit=1&start=1"
    )
    assert (
        expanded_first["_links"]["self"]
        == "http://testserver/wiki/rest/api/space?expand=description"
    )

    expanded_second = client.get(
        "/atlassian/wiki/rest/api/space?start=1&limit=1&expand=description", headers=admin_h
    ).json()
    assert (
        expanded_second["_links"]["prev"]
        == "/rest/api/space?expand=description&prev=true&limit=1&start=0"
    )

    # a negative value is refused the same way `content` refuses it, through the shared
    # `_refuse_negative_page_params`, proved once here rather than the whole matrix again.
    negative = client.get("/atlassian/wiki/rest/api/space?limit=-1", headers=admin_h)
    assert negative.status_code == 400
    assert (
        negative.json()["message"]
        == "java.lang.IllegalArgumentException: limit cannot be less than zero"
    )

    # ACL-scoped: `total` (and so where `next`/`prev` land) is the caller's own reachable set, not
    # the corpus's. ava reaches only "handbook", so her one-row page carries neither link.
    ava_h = {"Authorization": f"Bearer {tokens['ava@acme.com']}"}
    scoped = client.get("/atlassian/wiki/rest/api/space?limit=1", headers=ava_h).json()
    assert [s["name"] for s in scoped["results"]] == ["handbook"]
    assert "next" not in scoped["_links"] and "prev" not in scoped["_links"]


# The keys of the bundled corpus's two spaces, which a row below names as `{hb}` and `{po}`
_SPACE_KEYS = {
    "hb": synth.confluence_space_key("handbook"),
    "po": synth.confluence_space_key("people-ops"),
    "po_lower": synth.confluence_space_key("people-ops").lower(),
}


def _unrecognized_status(value):
    message = f"Could not fetch spaces with unrecognized status {value}"
    return _service(400, "api.BadRequestException", message)


_BLANK_LABEL = _bare(400, "java.lang.IllegalArgumentException: Label name cannot be blank")


def _bad_favourite(value):
    return _bare(
        400,
        "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: Failed to"
        " convert value of type 'java.lang.String' to required type 'java.lang.Boolean'; nested"
        f" exception is java.lang.IllegalArgumentException: Invalid boolean value [{value}]",
    )


# What `space?spaceKey=`, `space?type=`, `space?status=`, `space?label=` and `space?favourite=` list
# over the bundled corpus: query, caller, expected names or refusal, and whether the result has a
# `next`. Backlot serves no labelled or favourite spaces; ava reaches `handbook` alone, and both
# spaces are `global` and `current`.
# fmt: off
_SPACE_FILTER_ROWS = [
    ([("spaceKey", "{po}")], "admin", ["people-ops"], False),
    ([("spaceKey", "{po_lower}")], "admin", ["people-ops"], False),
    ([("spaceKey", "NOSUCH")], "admin", [], False),
    ([("spaceKey", "{po}"), ("spaceKey", "{hb}")], "admin", ["handbook", "people-ops"], False),
    ([("spaceKey", "{po}"), ("spaceKey", "{po}")], "admin", ["people-ops"], False),
    ([("spaceKey", "{po},NOSUCH")], "admin", ["people-ops"], False),
    ([("spaceKey", "{po},{hb}")], "admin", ["handbook", "people-ops"], False),
    ([("spaceKey", " {po}\t")], "admin", ["people-ops"], False),
    ([("spaceKey", "\u00a0{po}")], "admin", [], False),
    ([("spaceKey", "NOSUCH"), ("spaceKey", " {po}")], "admin", [], False),
    ([("spaceKey", "NOSUCH"), ("spaceKey", "{po},{hb}")], "admin", [], False),
    ([("spaceKey", "{po}"), ("spaceKey", "")], "admin", ["people-ops"], False),
    ([("spaceKey", "")], "admin", ["handbook", "people-ops"], False),
    ([("spaceKey", " ")], "admin", [], False),
    ([("spaceKey", ",")], "admin", [], False),
    ([("spaceKey", "{hb}"), ("limit", "1")], "admin", ["handbook"], False),
    ([("spaceKey", "{po},{hb}"), ("limit", "1")], "admin", ["handbook"], True),
    ([("spaceKey", "{po}")], "ava", [], False),
    ([("spaceKey", "{po},{hb}"), ("limit", "1")], "ava", ["handbook"], False),
    ([("type", "global")], "admin", ["handbook", "people-ops"], False),
    ([("type", "GLOBAL")], "admin", ["handbook", "people-ops"], False),
    ([("type", "")], "admin", ["handbook", "people-ops"], False),
    ([("label", "nope")], "admin", [], False),
    ([("label", "teams,nope")], "admin", [], False),
    ([("label", "")], "admin", ["handbook", "people-ops"], False),
    ([("label", "\u00a0")], "admin", [], False),
    ([("label", "\u2003")], "admin", [], False),
    ([("label", ":teams")], "admin", [], False),
    ([("label", "a:b:teams")], "admin", [], False),
    ([("label", "global: teams")], "admin", [], False),
    ([("label", ",")], "admin", _BLANK_LABEL, False),
    ([("label", ",,")], "admin", _BLANK_LABEL, False),
    ([("label", ",teams")], "admin", _BLANK_LABEL, False),
    ([("label", "teams,")], "admin", _BLANK_LABEL, False),
    ([("label", " ")], "admin", _BLANK_LABEL, False),
    ([("label", "\t")], "admin", _BLANK_LABEL, False),
    ([("label", ":")], "admin", _BLANK_LABEL, False),
    ([("label", "global:")], "admin", _BLANK_LABEL, False),
    ([("label", "team:")], "admin", _BLANK_LABEL, False),
    ([("label", "teams:")], "admin", _BLANK_LABEL, False),
    ([("label", ""), ("label", "")], "admin", _BLANK_LABEL, False),
    ([("label", ""), ("label", "teams")], "admin", _BLANK_LABEL, False),
    ([("label", "nope"), ("label", "")], "admin", _BLANK_LABEL, False),
    ([("label", ","), ("status", "bogus")], "admin", _unrecognized_status("bogus"), False),
    ([("label", "nope"), ("status", "bogus")], "admin", _unrecognized_status("bogus"), False),
    ([("label", ","), ("limit", "-1")], "admin", _BLANK_LABEL, False),
    ([("label", ","), ("start", "-1")], "admin", _BLANK_LABEL, False),
    ([("label", ","), ("spaceKey", "NOPE")], "admin", _BLANK_LABEL, False),
    ([("label", ","), ("type", "bogus")], "admin", _BLANK_LABEL, False),
    ([("label", "nope"), ("limit", "-1")], "admin", _NEGATIVE_LIMIT, False),
    ([("type", " global")], "admin", [], False),
    ([("type", "personal")], "admin", [], False),
    ([("type", "bogus")], "admin", [], False),
    ([("type", "global"), ("type", "global")], "admin", [], False),
    ([("type", ""), ("type", "global")], "admin", [], False),
    ([("status", "current")], "admin", ["handbook", "people-ops"], False),
    ([("status", "CURRENT")], "admin", ["handbook", "people-ops"], False),
    ([("status", "")], "admin", ["handbook", "people-ops"], False),
    ([("status", "archived")], "admin", [], False),
    ([("status", "ARCHIVED")], "admin", [], False),
    ([("status", "bogus")], "admin", _unrecognized_status("bogus"), False),
    ([("status", "BOGUS")], "admin", _unrecognized_status("BOGUS"), False),
    ([("status", " current")], "admin", _unrecognized_status(" current"), False),
    ([("status", "arch\u0131ved")], "admin", _unrecognized_status("arch\u0131ved"), False),
    ([("status", "current,archived")], "admin", _unrecognized_status("current,archived"), False),
    ([("status", "current"), ("status", "current")], "admin", _unrecognized_status("current,current"), False),
    ([("status", ""), ("status", "archived")], "admin", _unrecognized_status(",archived"), False),
    ([("status", ""), ("status", "")], "admin", _unrecognized_status(","), False),
    ([("status", "bogus"), ("start", "-1")], "admin", _unrecognized_status("bogus"), False),
    ([("status", "current"), ("limit", "1")], "admin", ["handbook"], True),
    ([("status", "current"), ("limit", "1")], "ava", ["handbook"], False),
    ([("favourite", "true")], "admin", [], False),
    ([("favourite", "TRUE")], "admin", [], False),
    ([("favourite", "yes")], "admin", [], False),
    ([("favourite", " 1 ")], "admin", [], False),
    ([("favourite", "false")], "admin", ["handbook", "people-ops"], False),
    ([("favourite", "off")], "admin", ["handbook", "people-ops"], False),
    ([("favourite", " ")], "admin", ["handbook", "people-ops"], False),
    ([("favourite", ""), ("favourite", "true")], "admin", ["handbook", "people-ops"], False),
    ([("favourite", "true"), ("favourite", "abc")], "admin", [], False),
    ([("favourite", "abc")], "admin", _bad_favourite("abc"), False),
    ([("favourite", " abc")], "admin", _bad_favourite(" abc"), False),
    ([("favourite", "abc"), ("favourite", "true")], "admin", _bad_favourite("abc,true"), False),
    ([("favourite", "abc"), ("limit", "abc")], "admin", _bad_favourite("abc"), False),
]
# fmt: on


@pytest.mark.parametrize("params, caller, names, has_next", _SPACE_FILTER_ROWS)
def test_confluence_space_listing_lists_the_spaces_space_key_type_status_and_label(
    client, admin_h, tokens, params, caller, names, has_next
):
    """Over the bundled corpus, for an admin and for ava, the scoped token the narrowing must not
    widen; the measurement behind each row is in :func:`backlot.routers.atlassian._space_keys` and
    :func:`backlot.routers.atlassian.confluence_spaces`."""
    headers = (
        admin_h if caller == "admin" else {"Authorization": f"Bearer {tokens['ava@acme.com']}"}
    )
    sent = [(name, value.format(**_SPACE_KEYS)) for name, value in params]
    r = client.get("/atlassian/wiki/rest/api/space", params=sent, headers=headers)
    if isinstance(names, tuple):
        assert (r.status_code, r.json()) == names
        return
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["name"] for s in body["results"]] == names
    assert (body["start"], body["size"]) == (0, len(names))
    assert ("next" in body["_links"]) is has_next


def test_confluence_listings_declare_the_parameters_they_read(client):
    """The parameters each listing reads, in the served spec and in its generated MCP tools."""
    from backlot.openapi import build_mcp_spec

    full = client.app.openapi()
    rows = [
        (
            "/atlassian/wiki/rest/api/space",
            {"expand", "spaceKey", "type", "status", "label", "favourite", "limit", "start"},
        ),
        (
            "/atlassian/wiki/rest/api/content",
            {"expand", "spaceKey", "type", "title", "postingDay", "limit", "start", "orderby"},
        ),
        (
            "/atlassian/wiki/rest/api/content/{content_id}/child/page",
            {"content_id", "expand", "parentVersion", "limit", "start"},
        ),
        (
            "/atlassian/wiki/rest/api/content/{content_id}/child/comment",
            {"content_id", "location", "parentVersion", "limit", "start"},
        ),
    ]
    declared, expected = {}, {}
    for scope, spec in (("OpenAPI", full), ("MCP", build_mcp_spec(full, "atlassian"))):
        for path, want in rows:
            declared[scope, path] = {p["name"] for p in spec["paths"][path]["get"]["parameters"]}
            expected[scope, path] = want
    assert declared == expected


def test_confluence_single_space_get(client, admin_h):
    spaces = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"]
    assert spaces
    key = spaces[0]["key"]
    r = client.get(f"/atlassian/wiki/rest/api/space/{key}", headers=admin_h)
    assert r.status_code == 200 and r.json()["key"] == key and r.json()["name"] == spaces[0]["name"]
    # the reader roster is the admin's to read, under the expansion real answers it with
    perm = client.get(f"/atlassian/wiki/rest/api/space/{key}?expand=permissions", headers=admin_h)
    assert perm.status_code == 200
    assert perm.json()["permissions"][0]["operation"] == {
        "operation": "read",
        "targetType": "space",
    }
    # No space has these keys, and each is refused naming it as `errors_atlassian.space_not_found`
    # records, with the expansion and without it.
    for sent, named in (
        ("NOSUCH", "NOSUCH"),
        ("nosuch?expand=permissions", "nosuch"),
        ("%20NOSUCH", " NOSUCH"),
        ("NO%3FSUCH", "NO?SUCH"),
    ):
        absent = client.get(f"/atlassian/wiki/rest/api/space/{sent}", headers=admin_h)
        assert absent.status_code == 404, sent
        assert absent.json() == {
            "statusCode": 404,
            "message": (
                "org.springframework.web.server.ResponseStatusException: "
                f'404 NOT_FOUND "No space found with key : {named}"'
            ),
        }, sent


def test_confluence_writes_a_character_past_the_bmp_as_surrogate_escapes(tmp_path):
    """Pins the bytes of Confluence's answers on the raw body, since ``.json()`` decodes both
    writings to one string."""
    e1, e2 = "\U0001f600", "\U0001d7d3"
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": f"eng{e1}",
        "title": f"probe {e1}{e2} é",
        "content": f"body {e1}{e2}",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "labels": [f"probe{e1}"],
        "comments": [
            {
                "content": f"comment {e1}{e2}",
                "author_email": "ava@acme.com",
                "created_ts": "2026-10-02T09:00:00Z",
            }
        ],
        "created": "2026-10-01T09:00:00Z",
    }
    child = {**page, "doc_id": "c", "parent": "p", "title": f"child {e1}{e2}", "comments": []}
    settings = tiny_corpus(tmp_path, [page, child])
    with client_for(settings) as client:
        admin_h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        rows = client.get(f"{api}/content?expand=space", headers=admin_h).json()["results"]
        ids = {r["title"]: r["id"] for r in rows}
        pid, cid, key = ids[page["title"]], ids[child["title"]], rows[0]["space"]["key"]
        emoji = "%F0%9F%98%80"  # U+1F600
        title = rb"probe \uD83D\uDE00\uD835\uDFD3 " + "é".encode()
        child_title = rb"child \uD83D\uDE00\uD835\uDFD3"
        space_name = rb'"name":"eng\uD83D\uDE00"'
        for path, status, written in (
            (f"{api}/space/{emoji}", 404, rb'No space found with key : \uD83D\uDE00\""'),
            (f"{api}/content?spaceKey={emoji}", 404, rb"No space with key : \uD83D\uDE00"),
            (f"{api}/content?limit={emoji}", 400, rb"For input string: \"\uD83D\uDE00\""),
            (f"{api}/content/{pid}/label?prefix={emoji}", 400, rb"label prefixes :[\uD83D\uDE00]"),
            (
                f"{api}/content?type={emoji}",
                501,
                rb"Cannot find custom content type : \uD83D\uDE00",
            ),
            (f"{api}/content/%F0%9D%9F%93/child/page", 400, rb"for value [\uD835\uDFD3]"),
            (f"{api}/search?cql=title~%22{emoji}x%22&limit=1", 200, rb'\"\uD83D\uDE00x\""'),
            (f"{api}/search?cql=label%3D%22{emoji}x%22", 200, rb'\"\uD83D\uDE00x\""'),
            (f"{api}/search?cql=title~%22probe%22", 200, title),
            (f"{api}/content/{pid}", 200, title),
            (f"{api}/content/{pid}?expand=body.storage", 200, rb"body \uD83D\uDE00\uD835\uDFD3"),
            (f"{api}/content/{cid}", 200, child_title),
            (f"{api}/content?spaceKey={key}", 200, title),
            (f"{api}/content?title={quote(page['title'])}&spaceKey={key}", 200, title),
            (f"{api}/content/{pid}/child/page", 200, child_title),
            (
                f"{api}/content/{pid}/child/comment?expand=body.storage",
                200,
                rb"comment \uD83D\uDE00\uD835\uDFD3",
            ),
            (f"{api}/content/{pid}/label", 200, rb'"name":"probe\uD83D\uDE00"'),
            (f"{api}/space/{key}", 200, space_name),
            (f"{api}/space", 200, space_name),
            (f"{api}/content/{pid}?expand=space", 200, space_name),
            (f"/atlassian//wiki/rest/api/content/{pid}", 200, title),
        ):
            answer = client.get(path, headers=admin_h)
            assert answer.status_code == status, path
            assert written in answer.content, path
            # and never the character's own UTF-8 bytes
            assert e1.encode() not in answer.content, path
            assert e2.encode() not in answer.content, path
            assert answer.headers["content-length"] == str(len(answer.content)), path
            head = client.head(path, headers=admin_h)
            if "content-length" in head.headers:
                assert head.headers["content-length"] == str(len(answer.content)), path
        assert client.get(f"{api}/content/{pid}", headers=admin_h).json()["title"] == page["title"]
        # A character inside the plane is written as its UTF-8 bytes, unescaped.
        inside = client.get(f"{api}/space/%C3%A9", headers=admin_h)
        assert inside.status_code == 404
        assert "é".encode() in inside.content


def test_confluence_writes_a_control_character_escape_in_upper_case_hex(client, admin_h):
    """Pins the bytes of a Confluence refusal naming a control character in a space key sent
    to `GET /atlassian/wiki/rest/api/content?spaceKey=<value>` (404, the key echoed): real
    writes the `\\u` escape's hex in upper case, where a literal backslash-u in the key and a
    two-character escape keep the spelling `json.dumps` gives them, and U+007F stays its raw
    byte."""
    api = "/atlassian/wiki/rest/api"
    rows = (
        # (path as sent, bytes named, bytes never written)
        (f"{api}/content?spaceKey=%0B", rb'key : \u000B"', rb"\u000b"),
        (f"{api}/content?spaceKey=%0E", rb'key : \u000E"', rb"\u000e"),
        (f"{api}/content?spaceKey=%0F", rb'key : \u000F"', rb"\u000f"),
        (f"{api}/content?spaceKey=%1A", rb'key : \u001A"', rb"\u001a"),
        (f"{api}/content?spaceKey=%1B", rb'key : \u001B"', rb"\u001b"),
        (f"{api}/content?spaceKey=%1C", rb'key : \u001C"', rb"\u001c"),
        (f"{api}/content?spaceKey=%1D", rb'key : \u001D"', rb"\u001d"),
        (f"{api}/content?spaceKey=%1E", rb'key : \u001E"', rb"\u001e"),
        (f"{api}/content?spaceKey=%1F", rb'key : \u001F"', rb"\u001f"),
        (f"{api}/content?spaceKey=%0B%0C", rb'key : \u000B\f"', rb"\u000b"),
        (f"{api}/content?spaceKey=%5Cu000b", rb"key : \\u000b", rb"\\u000B"),
        (f"{api}/content?spaceKey=%5C%0B", rb"key : \\\u000B", rb"\\\u000b"),
        (f"{api}/content?spaceKey=%09", rb'key : \t"', rb"\u0009"),
        (f"{api}/content?spaceKey=%7F", b'key : \x7f"', rb"\u007f"),
    )
    for path, written, never in rows:
        answer = client.get(path, headers=admin_h)
        assert answer.status_code == 404, path
        assert written in answer.content, path
        assert never not in answer.content, path
        assert answer.headers["content-length"] == str(len(answer.content)), path


# --- OpenAPI enrichment: atlassian (jira + confluence) ------------------------------------


def test_atlassian_issue_has_typed_response_schema(client):
    op = client.get("/openapi.json").json()["paths"]["/atlassian/rest/api/3/issue/{key}"]["get"]
    assert op["responses"]["200"]["content"]["application/json"]["schema"] != {}


def test_atlassian_serverinfo_has_typed_response_schema(client):
    # serverInfo is a new alias (jira PyPI client probes it on connect); enrich it like its siblings.
    for ver in ("2", "3"):
        op = client.get("/openapi.json").json()["paths"][f"/atlassian/rest/api/{ver}/serverInfo"][
            "get"
        ]
        schema = op["responses"]["200"]["content"]["application/json"]["schema"]
        assert schema != {}
        assert "$ref" in schema or schema.get("type") in ("object", "array")


def test_atlassian_responses_unchanged_by_enrichment(client, admin_h):
    search = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project is not EMPTY", "fields": "summary"},
    ).json()
    assert "issues" in search and "isLast" in search and search["issues"]
    key = search["issues"][0]["key"]
    issue = client.get(f"/atlassian/rest/api/3/issue/{key}", headers=admin_h).json()
    for k in ("id", "key", "self", "fields"):
        assert k in issue, f"jira issue missing {k} (fidelity regression)"
    assert "summary" in issue["fields"] and "status" in issue["fields"]
    cl = client.get(
        "/atlassian/wiki/rest/api/content", params={"expand": "body.storage"}, headers=admin_h
    ).json()
    assert "results" in cl and cl["results"]
    cid = cl["results"][0]["id"]
    page = client.get(
        f"/atlassian/wiki/rest/api/content/{cid}",
        params={"expand": "body.storage"},
        headers=admin_h,
    ).json()
    assert "body" in page and "storage" in page["body"]  # expand survives


def test_confluence_content_expands_exactly_what_expand_names(tmp_path):
    """`content/{id}` expands what `confluence_content_get` and `_confluence_page` say real
    expands for each `expand`, and the rows of `content`, `content/{id}/child/page` and the CQL
    search carry none of the four unasked; a search row carries `childTypes`, `macroRenderedOutput`
    and `restrictions` right after `title`, each empty, unless its `expand` names anything under
    `content.`."""
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "probe",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    # The child carries one label more than `metadata.labels` serves.
    labels = [f"l{n:03d}" for n in range(201)]
    child = {**page, "doc_id": "c", "parent": "p", "title": "probe child", "labels": labels}
    settings = tiny_corpus(tmp_path, [page, child])
    four = ("space", "history", "version", "body")
    # Real's ten `body` representations, in real's order (see `_confluence_page`).
    ten = [
        "editor",
        "atlas_doc_format",
        "view",
        "export_view",
        "styled_view",
        "markdown",
        "dynamic",
        "storage",
        "editor2",
        "anonymous_export_view",
    ]
    nine_storage = [name for name in ten if name != "storage"]
    nine_export_view = [name for name in ten if name != "export_view"]
    nine_view = [name for name in ten if name != "view"]
    nine_adf = [name for name in ten if name != "atlas_doc_format"]
    # Each row: (expand, served properties, body members, the four names still listed under
    # `_expandable`, `body._expandable` or None when no body is served).
    rows = (
        (None, ["space", "history", "version"], [], ["body"], None),
        ("", ["space", "history", "version"], [], ["body"], None),
        (
            "body.storage",
            ["body"],
            ["_expandable", "storage"],
            ["history", "space", "version"],
            nine_storage,
        ),
        ("space", ["space"], [], ["body", "history", "version"], None),
        ("version", ["version"], [], ["body", "history", "space"], None),
        ("bogus", [], [], ["body", "history", "space", "version"], None),
        ("body", ["body"], ["_expandable"], ["history", "space", "version"], ten),
        (
            "body.storage,space",
            ["space", "body"],
            ["_expandable", "storage"],
            ["history", "version"],
            nine_storage,
        ),
        (
            "body.export_view.value",
            ["body"],
            ["_expandable", "export_view"],
            ["history", "space", "version"],
            nine_export_view,
        ),
        (
            "body.view",
            ["body"],
            ["_expandable", "view"],
            ["history", "space", "version"],
            nine_view,
        ),
        (
            "body.atlas_doc_format",
            ["body"],
            ["_expandable", "atlas_doc_format"],
            ["history", "space", "version"],
            nine_adf,
        ),
        ("history.lastUpdated", ["history"], [], ["body", "space", "version"], None),
        ("version.by", ["version"], [], ["body", "history", "space"], None),
        ("body.bogus", ["body"], ["_expandable"], ["history", "space", "version"], ten),
        (" space", [], [], ["body", "history", "space", "version"], None),
    )
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        pid = served_id("confluence", "p")
        got = []
        for expand, _served, _members, _expandable, _body_expandable in rows:
            query = {} if expand is None else {"expand": expand}
            j = c.get(f"{api}/content/{pid}", headers=h, params=query).json()
            # No row names `metadata` or `ancestors`, so neither is served and both stay listed.
            assert [k for k in ("metadata", "ancestors") if k in j] == [], expand
            assert {"metadata", "ancestors"} <= set(j["_expandable"]), expand
            got.append(
                (
                    [k for k in four if k in j],
                    sorted(j.get("body", {})),
                    sorted(k for k in four if k in j["_expandable"]),
                    list(j["body"]["_expandable"]) if "_expandable" in j.get("body", {}) else None,
                )
            )
        assert got == [
            (served, members, expandable, body_expandable)
            for _x, served, members, expandable, body_expandable in rows
        ]
        for path in ("/content", f"/content/{pid}/child/page", "/search?cql=title~probe"):
            row = c.get(api + path, headers=h).json()["results"][0]
            row = row.get("content", row)
            assert [k for k in four if k in row] == [], path
        # The request the llama-index reader sends, on the listing route.
        listed = c.get(
            api + "/content", headers=h, params={"expand": "body.export_view.value"}
        ).json()["results"]
        listing = next(r for r in listed if str(r.get("id")) == str(pid))
        listing = listing.get("content", listing)
        assert "export_view" in listing["body"]
        assert list(listing["body"]["_expandable"]) == nine_export_view
        # Unexpanded, `space` is listed under `_expandable` with the link `container` carries.
        versioned = c.get(f"{api}/content/{pid}", headers=h, params={"expand": "version"}).json()
        assert versioned["_expandable"]["space"] == versioned["_expandable"]["container"]
        # The `atlas_doc_format` value is the ADF document as a JSON string.
        adf = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "body.atlas_doc_format"}
        ).json()["body"]["atlas_doc_format"]
        assert json.loads(adf["value"])["type"] == "doc"
        # A served `ancestors` leaves `_expandable`, as the four do.
        cid = served_id("confluence", "c")
        child_j = c.get(f"{api}/content/{cid}", headers=h, params={"expand": "ancestors"}).json()
        assert [a["title"] for a in child_j["ancestors"]] == ["probe"]
        assert "ancestors" not in child_j["_expandable"]
        # Each ancestor carries real's members in real's order, its `_expandable` the one its own
        # read gives with nothing expanded, and real's five `_links`, `editui` equal to `edituiv2`.
        (ancestor,) = child_j["ancestors"]
        assert list(ancestor) == [
            "id",
            "type",
            "ari",
            "base64EncodedAri",
            "status",
            "title",
            "macroRenderedOutput",
            "extensions",
            "_expandable",
            "_links",
        ]
        own = c.get(f"{api}/content/{pid}", headers=h, params={"expand": "bogus"}).json()
        assert ancestor["ari"] == own["ari"]
        assert (ancestor["macroRenderedOutput"], ancestor["extensions"]) == ({}, {})
        assert list(ancestor["_expandable"].items()) == list(own["_expandable"].items())
        edit = f"/spaces/{own['_expandable']['space'].rpartition('/')[2]}/pages/edit-v2/{pid}"
        assert list(ancestor["_links"].items()) == [
            ("self", own["_links"]["self"]),
            ("tinyui", own["_links"]["tinyui"]),
            ("editui", edit),
            ("webui", own["_links"]["webui"]),
            ("edituiv2", edit),
        ]
        # `_expandable`'s names, links and order: the bare read's twelve, a listing row's fifteen
        # in the order real gives thirteen or more, and a search row's set, with `extensions` and
        # empty `container`, `children` and `descendants`.
        bare = c.get(f"{api}/content/{pid}", headers=h).json()
        assert list(bare["_expandable"]) == [
            "childTypes",
            "container",
            "schedulePublishInfo",
            "metadata",
            "operations",
            "schedulePublishDate",
            "children",
            "restrictions",
            "ancestors",
            "body",
            "draftVersion",
            "descendants",
        ]
        assert bare["_expandable"]["children"] == f"/rest/api/content/{pid}/child"
        assert bare["_expandable"]["restrictions"] == (
            f"/rest/api/content/{pid}/restriction/byOperation"
        )
        assert bare["_expandable"]["descendants"] == f"/rest/api/content/{pid}/descendant"
        listed = c.get(api + "/content", headers=h).json()["results"]
        listed_row = next(r for r in listed if str(r.get("id")) == str(pid))
        assert list(listed_row["_expandable"]) == [
            "container",
            "metadata",
            "restrictions",
            "history",
            "body",
            "version",
            "descendants",
            "space",
            "childTypes",
            "schedulePublishInfo",
            "operations",
            "schedulePublishDate",
            "children",
            "ancestors",
            "draftVersion",
        ]
        # Twelve left after an `expand` keep the bare read's order, and thirteen take the listing
        # row's.
        twelve = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "body,metadata,ancestors"}
        ).json()
        assert list(twelve["_expandable"]) == [
            "childTypes",
            "container",
            "schedulePublishInfo",
            "operations",
            "schedulePublishDate",
            "children",
            "restrictions",
            "history",
            "version",
            "draftVersion",
            "descendants",
            "space",
        ]
        thirteen = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "body,metadata"}
        ).json()
        assert list(thirteen["_expandable"]) == [
            "container",
            "restrictions",
            "history",
            "version",
            "descendants",
            "space",
            "childTypes",
            "schedulePublishInfo",
            "operations",
            "schedulePublishDate",
            "children",
            "ancestors",
            "draftVersion",
        ]
        # (`expand`, the properties served after `title`, the names left under `_expandable`), less
        # the members this server does not serve on a content read (`macroRenderedOutput` and
        # `extensions`).
        expansions = [
            (
                "container",
                ["container"],
                [
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "childTypes",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "children",
                ["children"],
                [
                    "container",
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "childTypes",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "metadata.labels",
                ["metadata"],
                [
                    "container",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "childTypes",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "children,container,space",
                ["space", "children", "container"],
                [
                    "childTypes",
                    "schedulePublishInfo",
                    "metadata",
                    "operations",
                    "schedulePublishDate",
                    "restrictions",
                    "history",
                    "ancestors",
                    "body",
                    "version",
                    "draftVersion",
                    "descendants",
                ],
            ),
            (
                "version,space,metadata,history,container,children,body.storage,ancestors",
                [
                    "space",
                    "history",
                    "version",
                    "ancestors",
                    "children",
                    "container",
                    "body",
                    "metadata",
                ],
                [
                    "childTypes",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "restrictions",
                    "draftVersion",
                    "descendants",
                ],
            ),
            (
                "body,metadata,descendants",
                ["descendants", "body", "metadata"],
                [
                    "childTypes",
                    "container",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "restrictions",
                    "history",
                    "ancestors",
                    "version",
                    "draftVersion",
                    "space",
                ],
            ),
            (
                "childTypes",
                ["childTypes"],
                [
                    "container",
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "childTypes.page",
                ["childTypes"],
                [
                    "container",
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "childTypes.all",
                ["childTypes"],
                [
                    "container",
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "operations",
                ["operations"],
                [
                    "container",
                    "metadata",
                    "restrictions",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "childTypes",
                    "schedulePublishInfo",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
            (
                "restrictions.read.restrictions.user",
                ["restrictions"],
                [
                    "container",
                    "metadata",
                    "history",
                    "body",
                    "version",
                    "descendants",
                    "space",
                    "childTypes",
                    "schedulePublishInfo",
                    "operations",
                    "schedulePublishDate",
                    "children",
                    "ancestors",
                    "draftVersion",
                ],
            ),
        ]
        reads = [
            c.get(f"{api}/content/{pid}", headers=h, params={"expand": expand}).json()
            for expand, _members, _names in expansions
        ]
        first = ["id", "type", "ari", "base64EncodedAri", "status", "title"]
        assert [(list(j), list(j["_expandable"])) for j in reads] == [
            ([*first, *members, "_expandable", "_links"], names)
            for _expand, members, names in expansions
        ]
        # What `childTypes`, `operations` and `restrictions` hold: the page has a child page and
        # no comment, and its `read` restrictions are what `restriction/byOperation` serves.
        kinds = (
            "database",
            "folder",
            "attachment",
            "slide",
            "comment",
            "embed",
            "page",
            "whiteboard",
        )
        assert reads[-5]["childTypes"] == {"_expandable": dict.fromkeys(["all", *kinds], "")}
        assert list(reads[-4]["childTypes"]) == ["page", "_expandable"]
        assert list(reads[-4]["childTypes"]["_expandable"]) == [
            "all",
            *(k for k in kinds if k != "page"),
        ]
        child_types, operations, restrictions = (
            j[m] for j, (_e, [m], _n) in zip(reads[-3:], expansions[-3:], strict=True)
        )
        by_operation = c.get(
            f"{api}/content/{pid}/restriction/byOperation",
            headers=h,
            params={"expand": "read.restrictions.user"},
        ).json()
        assert [
            list(child_types.items()),
            [(o["operation"], o["targetType"]) for o in operations],
            list(restrictions.items()),
        ] == [
            [
                (
                    kind,
                    {
                        "value": kind == "page",
                        "_links": {
                            "self": f"http://testserver/wiki/rest/api/content/{pid}/child/{kind}"
                        },
                    },
                )
                for kind in kinds
            ],
            [
                ("read", "page"),
                ("update", "page"),
                ("clear_permissions", "page"),
                ("view_analytics", "page"),
                ("set_reaction", "page"),
                ("view_reaction", "page"),
                ("create_public_link", "page"),
                ("create", "database"),
                ("create", "folder"),
                ("create", "attachment"),
                ("create", "slide"),
                ("create", "comment"),
                ("create", "page"),
                ("create", "embed"),
                ("create", "whiteboard"),
            ],
            [
                ("read", by_operation["read"]),
                ("_expandable", {"update": ""}),
                (
                    "_links",
                    {
                        "self": f"http://testserver/wiki/rest/api/content/{pid}"
                        "/restriction/byOperation"
                    },
                ),
            ],
        ]
        assert list(by_operation["read"]["restrictions"]) == ["user", "_expandable"]
        # What `container`, `children` and `metadata` hold.
        both = reads[3]
        assert both["container"] == both["space"]
        assert list(both["children"]["_expandable"].items()) == [
            (kind, f"/rest/api/content/{pid}/child/{kind}")
            for kind in (
                "database",
                "folder",
                "attachment",
                "slide",
                "comment",
                "page",
                "embed",
                "whiteboard",
            )
        ]
        assert both["children"]["_links"] == {
            "self": f"http://testserver/wiki/rest/api/content/{pid}/child"
        }
        eleven = [
            "lastEditedTime",
            "currentuser",
            "comments",
            "createdBySpaceBlueprint",
            "isActiveLiveEditSession",
            "sourceTemplateEntityId",
            "simple",
            "properties",
            "frontend",
            "labels",
            "likes",
        ]
        metadata = c.get(f"{api}/content/{pid}", headers=h, params={"expand": "metadata"}).json()
        assert list(metadata["metadata"]) == ["_expandable"]
        assert list(metadata["metadata"]["_expandable"].items()) == [(n, "") for n in eleven]
        labelled = reads[2]["metadata"]
        assert list(labelled) == ["labels", "_expandable"]
        assert list(labelled["_expandable"]) == [n for n in eleven if n != "labels"]
        assert list(labelled["labels"].items()) == [
            ("results", []),
            ("start", 0),
            ("limit", 200),
            ("size", 0),
            (
                "_links",
                {
                    "next": f"/rest/api/content/{pid}/label?next=true&limit=200&start=200",
                    "self": f"http://testserver/wiki/rest/api/content/{pid}/label",
                },
            ),
        ]
        assert list(labelled["labels"]["_links"]) == ["next", "self"]
        # A page with more labels than `limit` holds serves the first 200, and its `next` lists
        # the rest.
        child_labels = c.get(
            f"{api}/content/{cid}", headers=h, params={"expand": "metadata.labels"}
        ).json()["metadata"]["labels"]
        rest = c.get("/atlassian/wiki" + child_labels["_links"]["next"], headers=h).json()[
            "results"
        ]
        assert [
            [label["name"] for label in child_labels["results"]],
            child_labels["size"],
            [label["name"] for label in rest],
        ] == [labels[:200], 200, labels[200:]]
        hit = c.get(api + "/search", headers=h, params={"cql": f"id={pid}"}).json()["results"][0][
            "content"
        ]
        assert list(hit["_expandable"]) == [
            "container",
            "metadata",
            "extensions",
            "operations",
            "children",
            "history",
            "ancestors",
            "body",
            "version",
            "descendants",
            "space",
        ]
        assert hit["_expandable"]["container"] == ""
        assert hit["_expandable"]["children"] == ""
        assert hit["_expandable"]["descendants"] == ""
        assert hit["_expandable"]["history"] == f"/rest/api/content/{pid}/history"
        assert hit["_expandable"]["space"] == bare["_expandable"]["container"]
        # The members of the bare read, of one expanding `space,version`, of a `type=page` listing
        # row and of a search row, in the order `_confluence_page` serves them.
        spaced = c.get(f"{api}/content/{pid}", headers=h, params={"expand": "space,version"}).json()
        paged = c.get(api + "/content", headers=h, params={"type": "page"}).json()["results"]
        paged_row = next(r for r in paged if str(r["id"]) == str(pid))
        prefix = c.get(f"{api}/space/ENG", headers=h).json()["ari"].partition(":space/")[0]
        children = c.get(f"{api}/content/{pid}/child/page", headers=h).json()["results"]
        for content in (bare, spaced, paged_row, *children):
            assert content["ari"] == f"{prefix}:page/{content['id']}"
            assert base64.b64decode(content["base64EncodedAri"]).decode() == (
                f"{prefix}:content/{content['id']}"
            )
        last = ["_expandable", "_links"]
        searched = ["childTypes", "macroRenderedOutput", "restrictions"]
        aris = ["ari", "base64EncodedAri"]
        assert [list(bare), list(spaced), list(paged_row), list(hit)] == [
            ["id", "type", *aris, "status", "title", "space", "history", "version", *last],
            ["id", "type", *aris, "status", "title", "space", "version", *last],
            ["id", "type", *aris, "status", "title", *last],
            ["id", "type", "status", "title", *searched, *last],
        ]
        assert hit["childTypes"] == hit["macroRenderedOutput"] == hit["restrictions"] == {}
        # (search `expand`, the content read's `expand` it stands for in `confluence_cql_search`,
        # the members after `title`).
        rows = [
            ("content.space", "space", ["space", "macroRenderedOutput"]),
            ("content.version", "version", ["version", "macroRenderedOutput"]),
            ("content.history", "history", ["history", "macroRenderedOutput"]),
            ("content.ancestors", "ancestors", ["ancestors", "macroRenderedOutput"]),
            ("content.container", "container", ["container", "macroRenderedOutput"]),
            ("content.children", "children", ["children", "macroRenderedOutput"]),
            ("content.metadata", "metadata", ["macroRenderedOutput", "metadata"]),
            ("content.metadata.labels", "metadata.labels", ["macroRenderedOutput", "metadata"]),
            ("content.body", "body", ["macroRenderedOutput", "body"]),
            ("content.body.storage", "body.storage", ["macroRenderedOutput", "body"]),
            (
                "content.body.storage.embeddedContent",
                "body.storage.embeddedContent",
                ["macroRenderedOutput", "body"],
            ),
            (
                "content.metadata,content.body.storage",
                "metadata,body.storage",
                ["macroRenderedOutput", "body", "metadata"],
            ),
            (
                "content.space,content.version",
                "space,version",
                ["space", "version", "macroRenderedOutput"],
            ),
            (
                "content.body.storage,content.space",
                "body.storage,space",
                ["space", "macroRenderedOutput", "body"],
            ),
            ("content.space,body.storage", "space", ["space", "macroRenderedOutput"]),
            ("content.unknown", "unknown", ["macroRenderedOutput"]),
            ("content.space ", "space ", ["macroRenderedOutput"]),
        ]
        answered, expected = [], []
        for expansion, read, members in rows:
            expanded = c.get(
                api + "/search", headers=h, params={"cql": f"id={pid}", "expand": expansion}
            ).json()["results"][0]["content"]
            direct = c.get(f"{api}/content/{pid}", headers=h, params={"expand": read}).json()
            answered.append(
                (
                    expansion,
                    list(expanded),
                    list(expanded["_expandable"].items()),
                    {m: expanded[m] for m in [*aris, *members]},
                )
            )
            expected.append(
                (
                    expansion,
                    ["id", "type", *aris, "status", "title", *members, *last],
                    list(direct["_expandable"].items()),
                    {
                        **{m: direct[m] for m in aris},
                        "macroRenderedOutput": {},
                        **{m: direct[m] for m in members if m != "macroRenderedOutput"},
                    },
                )
            )
        assert answered == expected
        # A term outside `content.`, and `content.` naming nothing, leaves the bare search row.
        bare_rows = [" content.space", "content", "content.", "body.storage", ""]
        assert [
            list(
                c.get(api + "/search", headers=h, params={"cql": f"id={pid}", "expand": expansion})
                .json()["results"][0]["content"]
                .items()
            )
            for expansion in bare_rows
        ] == [list(hit.items())] * len(bare_rows)
        # The members each served body representation carries.
        storage = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "body.storage"}
        ).json()["body"]["storage"]
        assert list(storage) == ["value", "representation", "embeddedContent", "_expandable"]
        assert storage["embeddedContent"] == []
        assert storage["_expandable"] == {"content": f"/rest/api/content/{pid}"}
        empty_name = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "body.storage."}
        ).json()["body"]["storage"]
        assert empty_name == storage
        for name in (
            "view",
            "export_view",
            "atlas_doc_format",
            "storage.value",
            "storage.representation",
            "storage.content",
            "storage.x",
            "storage.Value",
            "storage.value.x",
            "storage.value ",
            "storage.value,body.storage",
            "storage,body.storage.value",
        ):
            key = name.split(",", 1)[0].partition(".")[0]
            rep = c.get(
                f"{api}/content/{pid}", headers=h, params={"expand": f"body.{name}"}
            ).json()["body"][key]
            if key == "storage":
                assert rep["value"] == storage["value"]
                assert rep["representation"] == "storage"
            assert list(rep) == ["value", "representation", "_expandable"], name
            assert rep["_expandable"] == {
                "webresource": "",
                "embeddedContent": "",
                "mediaToken": "",
                "content": f"/rest/api/content/{pid}",
            }, name


def _page_tree():
    """A page with a comment and two children, one of them private to its author and one with a
    comment and a child of its own, and a page with none."""

    def page(doc_id, title, parent=None, author="ava@acme.com", visibility="public", comments=()):
        record = {
            "source_type": "confluence",
            "doc_id": doc_id,
            "space": "eng",
            "title": title,
            "content": "body",
            "author_email": author,
            "visibility": visibility,
            "created": "2026-10-01T09:00:00Z",
            "comments": [{"content": text, "author_email": author} for text in comments],
        }
        return record if parent is None else {**record, "parent": parent}

    return [
        page("p", "parent", comments=["on the parent"]),
        page("c1", "child one", parent="p", comments=["on child one"]),
        page("c2", "child two", parent="p", author="bob@acme.com", visibility="private"),
        page("g", "grandchild", parent="c1"),
        page("lone", "no children"),
    ]


def test_confluence_children_page_and_descendants_page_list_the_pages_below(tmp_path):
    """`children` and `descendants` serve their member, and `children.page` and `descendants.page`
    add a `page` listing to it, each result the row `child/page` serves (see `_confluence_page`)."""
    records = _page_tree()
    records[0]["version_number"] = 2
    settings = tiny_corpus(tmp_path, records)
    pid, lone = served_id("confluence", "p"), served_id("confluence", "lone")
    c1, g = served_id("confluence", "c1"), served_id("confluence", "g")
    # Each row: (page, query, the members served after `title`, `children`'s and `descendants`'
    # members, each `page`'s `limit` and `size`, the two names still under `_expandable`).
    rows = (
        (pid, {"expand": "children"}, ["children"], {"children": ["_expandable", "_links"]}, {}),
        (
            pid,
            {"expand": "descendants"},
            ["descendants"],
            {"descendants": ["_expandable", "_links"]},
            {},
        ),
        (
            pid,
            {"expand": "children.page"},
            ["children"],
            {"children": ["page", "_expandable", "_links"]},
            {"children": (25, 2)},
        ),
        (
            pid,
            {"expand": "children.page", "limit": "1"},
            ["children"],
            {"children": ["page", "_expandable", "_links"]},
            {"children": (25, 2)},
        ),
        (
            pid,
            {"expand": "descendants.page"},
            ["descendants"],
            {"descendants": ["page", "_expandable", "_links"]},
            {"descendants": (25, 3)},
        ),
        (
            pid,
            {"expand": "descendants.page,children.page"},
            ["children", "descendants"],
            {
                "children": ["page", "_expandable", "_links"],
                "descendants": ["page", "_expandable", "_links"],
            },
            {"children": (25, 2), "descendants": (25, 3)},
        ),
        (
            lone,
            {"expand": "children.page,descendants.page"},
            ["children", "descendants"],
            {
                "children": ["page", "_expandable", "_links"],
                "descendants": ["page", "_expandable", "_links"],
            },
            {"children": (25, 0), "descendants": (25, 0)},
        ),
    )
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        got = []
        for cid, query, _served, _members, _pages in rows:
            j = c.get(f"{api}/content/{cid}", headers=h, params=query).json()
            named = ("children", "descendants")
            got.append(
                (
                    list(j)[list(j).index("title") + 1 : list(j).index("_expandable")],
                    {k: list(j[k]) for k in named if k in j},
                    {
                        k: (j[k]["page"]["limit"], j[k]["page"]["size"])
                        for k in named
                        if "page" in j.get(k, {})
                    },
                    sorted(k for k in named if k in j["_expandable"]),
                )
            )
        assert got == [
            (
                served,
                members,
                pages,
                sorted(k for k in ("children", "descendants") if k not in served),
            )
            for _cid, _query, served, members, pages in rows
        ]

        both = c.get(
            f"{api}/content/{pid}", headers=h, params={"expand": "children.page,descendants.page"}
        ).json()
        # The parentVersion cases measured in _confluence_children_at_current_version.
        pages = []
        for query in (
            "",
            "?parentVersion=",
            "?parentVersion=0",
            "?parentVersion=2",
            "?parentVersion=1",
        ):
            r = c.get(f"{api}/content/{pid}/child/page{query}", headers=h)
            pages.append((r.status_code, r.json()["size"], r.json()["results"]))
        listed = pages[0][2]
        assert pages == [(200, 2, listed)] * 4 + [(200, 0, [])]
        below = c.get(f"{api}/content/{c1}/child/page", headers=h).json()["results"]
        # The children are the rows `child/page` lists, and the descendants those, then the level
        # below them.
        assert both["children"]["page"]["results"] == listed
        assert both["descendants"]["page"]["results"] == listed + below
        assert [r["id"] for r in below] == [str(g)]
        assert [list(both[k]["page"]) for k in ("children", "descendants")] == [
            ["results", "start", "limit", "size", "_links"]
        ] * 2
        assert both["children"]["page"]["start"] == both["descendants"]["page"]["start"] == 0
        assert both["children"]["page"]["_links"] == {
            "self": f"http://testserver/wiki/rest/api/content/{pid}/child/page"
        }
        assert both["descendants"]["page"]["_links"] == {
            "self": f"http://testserver/wiki/rest/api/content/{pid}/descendant/page"
        }
        assert both["descendants"]["_links"] == {
            "self": f"http://testserver/wiki/rest/api/content/{pid}/descendant"
        }
        # A served `page` leaves the member's `_expandable`; the other seven child types stay.
        seven = ["database", "folder", "attachment", "slide", "comment", "embed", "whiteboard"]
        assert list(both["children"]["_expandable"].items()) == [
            (kind, f"/rest/api/content/{pid}/child/{kind}") for kind in seven
        ]
        assert list(both["descendants"]["_expandable"].items()) == [
            (kind, f"/rest/api/content/{pid}/descendant/{kind}") for kind in seven
        ]
        # What a term names after `page.` expands each result, as `child/page` expands its rows.
        nested = c.get(
            f"{api}/content/{pid}",
            headers=h,
            params={
                "expand": "children.page.history,children.page.children.page,descendants.page.version"
            },
        ).json()
        child_rows = c.get(
            f"{api}/content/{pid}/child/page", headers=h, params={"expand": "history,children.page"}
        ).json()["results"]
        version_rows = [
            row
            for parent in (pid, c1)
            for row in c.get(
                f"{api}/content/{parent}/child/page", headers=h, params={"expand": "version"}
            ).json()["results"]
        ]
        assert nested["children"]["page"]["results"] == child_rows
        assert nested["descendants"]["page"]["results"] == version_rows

        not_found = "com.atlassian.confluence.api.service.exceptions.api.NotFoundException: "
        version_conversion = (
            "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: "
            "Failed to convert value of type 'java.lang.String' to required type "
            "'java.lang.Integer'; nested exception is java.lang.NumberFormatException: "
        )
        refusal_rows = (
            *(
                (
                    pid,
                    f"parentVersion={version}",
                    404,
                    f"{not_found}No parent content with id : ContentId{{id={pid}}}"
                    f" and version : {version}",
                )
                for version in (-1, 3)
            ),
            *(
                (
                    pid,
                    f"parentVersion={value}",
                    400,
                    f'{version_conversion}For input string: "{value}"',
                )
                for value in ("abc", "1.0", "2147483648")
            ),
            (
                pid,
                "limit=abc&parentVersion=abc",
                400,
                version_conversion + 'For input string: "abc"',
            ),
            (
                pid,
                "parentVersion=abc&start=abc",
                400,
                version_conversion + 'For input string: "abc"',
            ),
            (
                pid,
                "parentVersion=3&limit=-1",
                400,
                "java.lang.IllegalArgumentException: limit cannot be less than zero",
            ),
            (
                pid,
                "parentVersion=3&start=-1",
                400,
                "java.lang.IllegalArgumentException: start cannot be less than zero",
            ),
            (
                pid,
                "parentVersion=3&start=2147483647&limit=1",
                404,
                f"{not_found}No parent content with id : ContentId{{id={pid}}} and version : 3",
            ),
            (
                pid,
                "parentVersion=1&start=2147483647&limit=1",
                400,
                "java.lang.IllegalArgumentException: limit cannot be less than zero",
            ),
            (999999999, "parentVersion=abc", 400, version_conversion + 'For input string: "abc"'),
            (
                999999999,
                "parentVersion=1",
                404,
                not_found
                + "No parent or not permitted to view content with id : ContentId{id=999999999}",
            ),
        )
        refused = []
        for kind in ("page", "comment"):
            for doc, query, _status, _message in refusal_rows:
                r = c.get(f"{api}/content/{doc}/child/{kind}?{query}", headers=h)
                refused.append((r.status_code, r.json()))
        readable = {"authorized": True, "valid": True, "errors": [], "successful": True}
        assert (
            refused
            == [
                (
                    status,
                    {
                        "statusCode": status,
                        "message": message,
                        **({"data": readable} if status == 404 else {}),
                    },
                )
                for _, _, status, message in refusal_rows
            ]
            * 2
        )


def test_confluence_children_and_descendants_list_attachments_and_comments(tmp_path):
    """`children.attachment`, `children.comment`, `descendants.attachment`, and
    `descendants.comment` add their listing in place of their name under `_expandable`, with each
    comment listing holding only the page's own comments."""
    records = _page_tree()
    records[0]["version_number"] = 2
    settings = tiny_corpus(tmp_path, records)
    pid, c1 = served_id("confluence", "p"), served_id("confluence", "c1")
    six = ["database", "folder", "slide", "page", "embed", "whiteboard"]
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        media = c.get(
            f"{api}/content/{pid}",
            headers=h,
            params={
                "expand": "children.attachment,children.comment,descendants.attachment,descendants.comment"
            },
        ).json()
        # The location and parentVersion cases measured in confluence_comments.
        rows = (
            (pid, "", 1),
            (c1, "", 1),
            (pid, "?location=", 1),
            (pid, "?location=footer", 1),
            (pid, "?location=%20footer", 1),
            (pid, "?location=footer,bogus", 1),
            (pid, "?location=inline&location=footer", 1),
            (pid, "?location=inline&location=bogus,footer", 0),
            (pid, "?location=bogus&location=%20footer", 0),
            (pid, "?location=%20", 0),
            (pid, "?location=inline", 0),
            (pid, "?location=FOOTER", 0),
            (pid, "?location=bogus", 0),
            (pid, "?parentVersion=", 1),
            (pid, "?parentVersion=0", 1),
            (pid, "?parentVersion=2", 1),
            (pid, "?parentVersion=1", 0),
            (pid, "?parentVersion=2&location=inline", 0),
        )
        comments = []
        for doc, query, _size in rows:
            r = c.get(f"{api}/content/{doc}/child/comment{query}", headers=h)
            comments.append((r.status_code, r.json()["size"], r.json()["results"]))
        own, under_c1 = comments[0][2], comments[1][2]
        assert comments == [
            (200, size, (own if doc == pid else under_c1) if size else []) for doc, _, size in rows
        ]
        # Each member's comment listing is the page's own comment: the one on `c1` is in neither.
        for member_name, route in (("children", "child"), ("descendants", "descendant")):
            assert list(media[member_name]) == [
                "attachment",
                "comment",
                "_expandable",
                "_links",
            ]
            assert list(media[member_name]["_expandable"].items()) == [
                (kind, f"/rest/api/content/{pid}/{route}/{kind}") for kind in six
            ]
            for kind, results, size in (("attachment", [], 0), ("comment", own, 1)):
                assert media[member_name][kind] == {
                    "results": results,
                    "start": 0,
                    "limit": 25,
                    "size": size,
                    "_links": {
                        "self": f"http://testserver/wiki/rest/api/content/{pid}/{route}/{kind}"
                    },
                }

        for term, member_name, route, kind in (
            ("children.attachment", "children", "child", "attachment"),
            ("children.comment", "children", "child", "comment"),
            ("descendants.attachment", "descendants", "descendant", "attachment"),
            ("descendants.comment", "descendants", "descendant", "comment"),
        ):
            single = c.get(f"{api}/content/{pid}", headers=h, params={"expand": term}).json()
            assert list(single[member_name]) == [kind, "_expandable", "_links"]
            assert kind not in single[member_name]["_expandable"]
            other = "comment" if kind == "attachment" else "attachment"
            assert (
                single[member_name]["_expandable"][other]
                == f"/rest/api/content/{pid}/{route}/{other}"
            )


@pytest.mark.parametrize(
    "who, children, descendants",
    [
        ("admin", ["child one", "child two"], ["child one", "child two", "grandchild"]),
        ("bob@acme.com", ["child one", "child two"], ["child one", "child two", "grandchild"]),
        ("ava@acme.com", ["child one"], ["child one", "grandchild"]),
    ],
)
def test_confluence_children_page_and_descendants_page_list_only_visible_pages(
    tmp_path, who, children, descendants
):
    """The pages `children.page` and `descendants.page` list are the ones the caller may read: a
    private child is listed for the admin token and its author, and not for another user."""
    settings = tiny_corpus(tmp_path, _page_tree())
    written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    tokens = {u["email"]: u["token"] for u in written["users"]}
    tokens["admin"] = written["admin_token"]
    with client_for(settings, reload=True) as c:
        j = c.get(
            f"/atlassian/wiki/rest/api/content/{served_id('confluence', 'p')}",
            headers={"Authorization": f"Bearer {tokens[who]}"},
            params={"expand": "children.page,descendants.page"},
        ).json()
    titles = {
        k: sorted(r["title"] for r in j[k]["page"]["results"]) for k in ("children", "descendants")
    }
    assert titles == {"children": children, "descendants": descendants}
    assert [j[k]["page"]["size"] for k in ("children", "descendants")] == [
        len(children),
        len(descendants),
    ]


def test_confluence_body_representation_members_named_by_expand(tmp_path):
    """A term naming one of a body representation's three members serves that member in place
    of its `_expandable` name, on each of the four representations this server renders:
    `embeddedContent` is `[]` after `representation`, `webresource` stands between `value`
    and `representation`, and `mediaToken` stands first with its seven members (the
    measurement `_confluence_media_token` records)."""
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "probe",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    settings = tiny_corpus(tmp_path, [page, {**page, "doc_id": "q", "title": "other"}])
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        pid = served_id("confluence", "p")
        content_link = f"/rest/api/content/{pid}"
        webresource = {
            "superbatch": {"_expandable": {"uris": "", "metatags": "", "tags": ""}},
            "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
        }

        def read(rep_name, expand):
            return c.get(f"{api}/content/{pid}", headers=h, params={"expand": expand}).json()[
                "body"
            ][rep_name]

        for rep_name in ("storage", "view", "export_view", "atlas_doc_format"):
            embedded = read(rep_name, f"body.{rep_name}.embeddedContent")
            assert list(embedded) == [
                "value",
                "representation",
                "embeddedContent",
                "_expandable",
            ]
            assert embedded["embeddedContent"] == []
            assert embedded["_expandable"] == {
                "webresource": "",
                "mediaToken": "",
                "content": content_link,
            }
            # A name under the member names the member.
            assert read(rep_name, f"body.{rep_name}.embeddedContent.x") == embedded

            web = read(rep_name, f"body.{rep_name}.webresource")
            assert list(web) == ["value", "webresource", "representation", "_expandable"]
            assert web["webresource"] == webresource
            assert web["_expandable"] == {
                "embeddedContent": "",
                "mediaToken": "",
                "content": content_link,
            }

            media = read(rep_name, f"body.{rep_name}.mediaToken")
            assert list(media) == ["mediaToken", "value", "representation", "_expandable"]
            assert media["_expandable"] == {
                "webresource": "",
                "embeddedContent": "",
                "content": content_link,
            }
            token = media["mediaToken"]
            assert list(token) == [
                "contentId",
                "token",
                "fileIds",
                "collectionIds",
                "expiryDateTime",
                "clientId",
                "descriptors",
            ]
            assert token["contentId"] == str(pid)
            assert token["fileIds"] == [] and token["descriptors"] == []
            assert token["collectionIds"] == [f"contentId-{pid}"]
            segments = token["token"].split(".")
            assert len(segments) == 3
            header = json.loads(base64.urlsafe_b64decode(segments[0] + "=="))
            assert header == {"alg": "HS256"}
        media = read("storage", "body.storage.mediaToken.token")
        assert list(media) == ["mediaToken", "value", "representation", "_expandable"]
        # All three named together leave `content` alone under `_expandable`.
        storage = read(
            "storage",
            "body.storage.embeddedContent,body.storage.webresource,body.storage.mediaToken",
        )
        assert list(storage) == [
            "mediaToken",
            "value",
            "webresource",
            "representation",
            "embeddedContent",
            "_expandable",
        ]
        assert storage["_expandable"] == {"content": content_link}
        # The token's payload claims, and a `clientId` that is the same on another page.
        token = storage["mediaToken"]
        claims = token["token"].split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))
        assert list(payload) == [
            "iss",
            "access",
            "exp",
            "nbf",
            "aaId",
            "https://id.atlassian.com/appAccredited",
            "authType",
            "https://atlassian.com/authProfile",
        ]
        assert payload["iss"] == token["clientId"]
        assert payload["access"] == {f"urn:filestore:collection:contentId-{pid}": ["read"]}
        assert payload["exp"] - payload["nbf"] == 48 * 60
        other = c.get(
            f"{api}/content/{served_id('confluence', 'q')}",
            headers=h,
            params={"expand": "body.storage.mediaToken"},
        ).json()["body"]["storage"]["mediaToken"]
        assert other["clientId"] == token["clientId"]


def test_confluence_webresource_names_under_the_member_are_expanded_inside_it(tmp_path):
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "probe",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    settings = tiny_corpus(tmp_path, [page])
    empty_uris = {"_expandable": {"all": "", "css": "", "js": ""}}
    empty_tags = {"_expandable": {"all": "", "css": "", "data": "", "js": ""}}
    empty_superbatch = {"_expandable": {"uris": "", "metatags": "", "tags": ""}}
    empty_wr = {
        "superbatch": empty_superbatch,
        "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
    }
    metatags = "<meta name='ajs-context-path' content='/wiki'>"
    W = "body.storage.webresource"
    rows = (
        (
            f"{W}.uris",
            {
                "uris": empty_uris,
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.tags",
            {
                "tags": empty_tags,
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.keys",
            {
                "keys": [],
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.contexts",
            {
                "contexts": [],
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "tags": ""},
            },
        ),
        (
            f"{W}.contexts,{W}.keys,{W}.tags,{W}.uris",
            {
                "keys": [],
                "contexts": [],
                "uris": empty_uris,
                "tags": empty_tags,
                "superbatch": empty_superbatch,
            },
        ),
        (
            f"{W}.uris,{W}.tags,{W}.keys,{W}.contexts",
            {
                "keys": [],
                "contexts": [],
                "uris": empty_uris,
                "tags": empty_tags,
                "superbatch": empty_superbatch,
            },
        ),
        (
            f"{W}.superbatch.uris",
            {
                "superbatch": {"uris": empty_uris, "_expandable": {"metatags": "", "tags": ""}},
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.tags",
            {
                "superbatch": {"tags": empty_tags, "_expandable": {"uris": "", "metatags": ""}},
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.metatags",
            {
                "superbatch": {"metatags": metatags, "_expandable": {"uris": "", "tags": ""}},
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.tags,{W}.superbatch.metatags,{W}.superbatch.uris",
            {
                "superbatch": {"uris": empty_uris, "tags": empty_tags, "metatags": metatags},
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.uris.all",
            {
                "uris": {"all": [], "_expandable": {"css": "", "js": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.uris.css",
            {
                "uris": empty_uris,
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.uris.js",
            {
                "uris": empty_uris,
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.uris.all,{W}.uris.css",
            {
                "uris": {"all": [], "_expandable": {"css": "", "js": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.tags.all",
            {
                "tags": {"all": "", "_expandable": {"css": "", "data": "", "js": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.tags.css",
            {
                "tags": {"css": "", "_expandable": {"all": "", "data": "", "js": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.tags.data",
            {
                "tags": {"data": "", "_expandable": {"all": "", "css": "", "js": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.tags.js",
            {
                "tags": {"js": "", "_expandable": {"all": "", "css": "", "data": ""}},
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.tags.all,{W}.tags.css,{W}.tags.data,{W}.tags.js",
            {
                "tags": {"all": "", "data": "", "css": "", "js": ""},
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "contexts": ""},
            },
        ),
        (
            f"{W}.superbatch.uris.all",
            {
                "superbatch": {
                    "uris": {"all": [], "_expandable": {"css": "", "js": ""}},
                    "_expandable": {"metatags": "", "tags": ""},
                },
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.uris.css",
            {
                "superbatch": {
                    "uris": {"css": [], "_expandable": {"all": "", "js": ""}},
                    "_expandable": {"metatags": "", "tags": ""},
                },
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.uris.js",
            {
                "superbatch": {
                    "uris": {"js": [], "_expandable": {"all": "", "css": ""}},
                    "_expandable": {"metatags": "", "tags": ""},
                },
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.tags.data",
            {
                "superbatch": {
                    "tags": {"data": "", "_expandable": {"all": "", "css": "", "js": ""}},
                    "_expandable": {"uris": "", "metatags": ""},
                },
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
        (f"{W}.metatags", empty_wr),
        (f"{W}.superbatch", empty_wr),
        (f"{W}.x", empty_wr),
        (f"{W}.Uris", empty_wr),
        (f"{W}.superbatch.x", empty_wr),
        (f"{W}..uris", empty_wr),
        (f"{W}.superbatch..uris", empty_wr),
        (
            f"{W}.uris.x",
            {
                "uris": empty_uris,
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.uris..all",
            {
                "uris": empty_uris,
                "superbatch": empty_superbatch,
                "_expandable": {"keys": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.keys.x",
            {
                "keys": [],
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "contexts": "", "tags": ""},
            },
        ),
        (
            f"{W}.contexts.x",
            {
                "contexts": [],
                "superbatch": empty_superbatch,
                "_expandable": {"uris": "", "keys": "", "tags": ""},
            },
        ),
        (
            f"{W}.superbatch.metatags.x",
            {
                "superbatch": {"metatags": metatags, "_expandable": {"uris": "", "tags": ""}},
                "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
            },
        ),
    )
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        pid = served_id("confluence", "p")

        def shape(value):
            if isinstance(value, dict):
                return [(key, shape(item)) for key, item in value.items()]
            return value

        got = []
        for expand, _expected in rows:
            web = c.get(f"{api}/content/{pid}", headers=h, params={"expand": expand}).json()[
                "body"
            ]["storage"]["webresource"]
            got.append(web)
        assert [shape(web) for web in got] == [shape(expected) for _expand, expected in rows]
        # The other three representations this server renders serve the same values.
        other = []
        expected_other = []
        for rep_name in ("view", "export_view", "atlas_doc_format"):
            for suffix, expected in (
                (
                    "uris",
                    {
                        "uris": empty_uris,
                        "superbatch": empty_superbatch,
                        "_expandable": {"keys": "", "contexts": "", "tags": ""},
                    },
                ),
                (
                    "keys",
                    {
                        "keys": [],
                        "superbatch": empty_superbatch,
                        "_expandable": {"uris": "", "contexts": "", "tags": ""},
                    },
                ),
                (
                    "superbatch.metatags",
                    {
                        "superbatch": {
                            "metatags": metatags,
                            "_expandable": {"uris": "", "tags": ""},
                        },
                        "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
                    },
                ),
                (
                    "superbatch.uris.all",
                    {
                        "superbatch": {
                            "uris": {"all": [], "_expandable": {"css": "", "js": ""}},
                            "_expandable": {"metatags": "", "tags": ""},
                        },
                        "_expandable": {"uris": "", "keys": "", "contexts": "", "tags": ""},
                    },
                ),
            ):
                expand = f"body.{rep_name}.webresource.{suffix}"
                web = c.get(f"{api}/content/{pid}", headers=h, params={"expand": expand}).json()[
                    "body"
                ][rep_name]["webresource"]
                other.append((rep_name, suffix, web))
                expected_other.append((rep_name, suffix, expected))
        assert [(rep, suffix, shape(web)) for rep, suffix, web in other] == [
            (rep, suffix, shape(expected)) for rep, suffix, expected in expected_other
        ]


# --- Jira ------------------------------------------------------------------------


def test_jira_issue_key_asserts_rather_than_re_derive_a_null_key():
    """`_issue_key` must not fall back to re-deriving a key from a NULL one: a PROBED row (one whose
    served value came from a walk, not a pure hash) would advertise a key nobody stored, unreachable
    at its own url. An assertion is strictly better: every jira row gets a key at import
    (`resolve_jira_keys` raises rather than leave one NULL), so reaching here with one is a bug
    upstream, and failing loudly
    beats silently serving the wrong key."""
    from backlot.routers.atlassian import _issue_key

    with pytest.raises(AssertionError, match="no key"):
        _issue_key(bare_request(), {"key": None, "project": "x"})


def _jira_row(conn, title: str):
    """The jira row a fixture record with this title became.

    A jira key is assigned across the whole corpus, so unlike a hashed id it cannot be
    computed from the record's own identifier — which does not survive the import anyway. The row
    is found by something the fixture can still see, as any other client would have to."""
    return conn.execute("SELECT * FROM jira_issues WHERE title = ?", (title,)).fetchone()


def test_jira_status_category_and_fields(tmp_path):
    from backlot.routers.atlassian import _jira_issue

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "jira",
                "doc_id": "j1",
                "project": "pay",
                "title": "T",
                "content": "c",
                "status": "In Progress",
                "assignee": "a@x.com",
                "reporter": "b@x.com",
                "resolution": "Done",
                "resolutiondate": "2026-03-01T00:00:00Z",
                "duedate": "2026-04-01",
                "fix_versions": ["1.2.0"],
            },
            {
                "source_type": "jira",
                "doc_id": "j2",
                "project": "pay",
                "title": "D",
                "content": "c",
                "status": "Done",
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    f = _jira_issue(conn, bare_request(), _jira_row(conn, "T"))["fields"]
    # the real 3-category model: "In Progress" -> indeterminate (not the old hardcoded "new")
    assert f["status"]["statusCategory"]["key"] == "indeterminate"
    assert f["assignee"]["emailAddress"] == "a@x.com"
    assert f["reporter"]["emailAddress"] == "b@x.com"
    # `reporter` is optional, as it is in Jira -- "not required by default, and users can leave it
    # empty" -- and an issue stating none reports its author, which is what makes the field
    # optional rather than missing.
    d = _jira_issue(conn, bare_request(), _jira_row(conn, "D"))["fields"]
    assert d["reporter"]["emailAddress"] == "ava@acme.com"
    assert f["resolution"]["name"] == "Done" and f["resolutiondate"].startswith("2026-03-01")
    assert f["statuscategorychangedate"] == f["resolutiondate"]
    assert d["statuscategorychangedate"] == d["created"]
    assert f["duedate"] == "2026-04-01" and f["fixVersions"][0]["name"] == "1.2.0"
    # richer actor object
    assert "avatarUrls" in f["assignee"] and f["assignee"]["accountType"] == "atlassian"
    # scaffolds present so probing clients get [] / null, not KeyError
    assert f["attachment"] == [] and f["votes"]["votes"] == 0

    done = _jira_issue(conn, bare_request(), _jira_row(conn, "D"))["fields"]
    assert done["status"]["statusCategory"]["key"] == "done"
    assert done["assignee"] is None  # unassigned by default


# --- Confluence ------------------------------------------------------------------


def test_confluence_body_and_version(tmp_path):
    from backlot.routers.atlassian import _confluence_page

    s = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "confluence",
                "doc_id": "c1",
                "space": "hb",
                "title": "P",
                "content": "para one\n\npara two",
                "author_email": "a@x.com",
                "created": "2026-01-01T00:00:00Z",
                "updated": "2026-02-01T00:00:00Z",
                "version_message": "edited",
                "minor_edit": True,
                "labels": ["eng"],
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    row = store.get_document(conn, "confluence", served_id("confluence", "c1"))
    page = _confluence_page(
        conn,
        bare_request(),
        row,
        "body.storage,body.view,body.export_view,version,metadata.labels,history",
    )
    # storage (XHTML source) and view (rendered) must differ
    assert page["body"]["storage"]["value"] != page["body"]["view"]["value"]
    # export_view (rendered, used by llama-index's ConfluenceReader) carries the same content
    # as view but without editor-only attributes (e.g. no `auto-cursor-target` class)
    assert page["body"]["export_view"]["representation"] == "export_view"
    assert "para one" in page["body"]["export_view"]["value"]
    assert "auto-cursor-target" not in page["body"]["export_view"]["value"]
    # version reflects the update + BYO message/minorEdit; history carries creation
    assert page["version"]["number"] == 2 and page["version"]["message"] == "edited"
    assert page["version"]["minorEdit"] is True
    # and the four members real serves beside them
    cid = page["id"]
    assert page["version"]["friendlyWhen"] == "Feb 01, 2026"
    assert page["version"]["contentTypeModified"] is False
    assert page["version"]["_expandable"] == {
        "collaborators": "",
        "content": f"/rest/api/content/{cid}",
    }
    assert page["version"]["_links"]["self"].endswith(f"/wiki/rest/api/content/{cid}/version/2")
    assert page["history"]["createdDate"].startswith("2026-01-01")
    # labels reachable via expand=metadata.labels on the content object
    assert page["metadata"]["labels"]["results"][0]["name"] == "eng"


def _members(node: dict) -> str:
    """An answer's member names in order, nested down to each restriction list."""
    return " ".join(
        f"{k}{{{_members(v)}}}"
        if isinstance(v, dict) and k not in ("user", "group", "_links")
        else k
        for k, v in node.items()
    )


_BOTH_LISTS = "restrictions{user group} _expandable{content} _links"
_NO_LISTS = "_expandable{restrictions content} _links"


@pytest.fixture(scope="module")
def private_page(tmp_path_factory):
    """One private Confluence page under a parent of its own, built once for every `expand` row."""
    return tiny_corpus(
        tmp_path_factory.mktemp("private_page"),
        [
            {
                "source_type": "confluence",
                "doc_id": "c1",
                "space": "hb",
                "title": "Parent",
                "content": "x",
                "author_email": "a@x.com",
                "visibility": "private",
            },
            {
                "source_type": "confluence",
                "doc_id": "c2",
                "parent": "c1",
                "space": "hb",
                "title": "P",
                "content": "x",
                "author_email": "a@x.com",
                "visibility": "private",
            },
        ],
    )


_RESTRICTION_EXPAND_ROWS = [
    ("", f"read{{operation {_BOTH_LISTS}}} update{{operation {_BOTH_LISTS}}} _links"),
    ("expand=", f"read{{operation {_BOTH_LISTS}}} update{{operation {_BOTH_LISTS}}} _links"),
    (
        "expand=read.content",
        "read{content operation _expandable{restrictions} _links} _expandable{update} _links",
    ),
    (
        "expand=read.content,update",
        "read{content operation _expandable{restrictions} _links}"
        f" update{{operation {_NO_LISTS}}} _links",
    ),
    (
        "expand=update.content",
        "update{content operation _expandable{restrictions} _links} _expandable{read} _links",
    ),
    (
        "expand=read.content,update.content",
        "read{content operation _expandable{restrictions} _links}"
        " update{content operation _expandable{restrictions} _links} _links",
    ),
    (
        "expand=update.content,read",
        f"read{{operation {_NO_LISTS}}}"
        " update{content operation _expandable{restrictions} _links} _links",
    ),
    (
        "expand=read.content,read.restrictions.user",
        "read{content operation restrictions{user _expandable{group}} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.restrictions.user,read.content",
        "read{content operation restrictions{user _expandable{group}} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.content,read.restrictions",
        "read{content operation restrictions{_expandable{user group}} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.content.bogus",
        "read{content operation _expandable{restrictions} _links} _expandable{update} _links",
    ),
    (
        "expand=read.content.",
        "read{content operation _expandable{restrictions} _links} _expandable{update} _links",
    ),
    (
        "expand=read.content,",
        "read{content operation _expandable{restrictions} _links} _expandable{update} _links",
    ),
    ("expand=read.Content", f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links"),
    (
        "expand=read.restrictions.content",
        "read{operation restrictions{_expandable{user group}} _expandable{content} _links}"
        " _expandable{update} _links",
    ),
    ("expand=content", "_expandable{read update} _links"),
    ("expand=READ.content", "_expandable{read update} _links"),
    ("expand=read", f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links"),
    ("expand=update", f"update{{operation {_NO_LISTS}}} _expandable{{read}} _links"),
    (
        "expand=update,read",
        f"read{{operation {_NO_LISTS}}} update{{operation {_NO_LISTS}}} _links",
    ),
    (
        "expand=update&expand=read",
        f"read{{operation {_NO_LISTS}}} update{{operation {_NO_LISTS}}} _links",
    ),
    ("expand=&expand=read", f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links"),
    ("expand=,read,,", f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links"),
    ("expand=read.bogus", f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links"),
    (
        "expand=read..restrictions",
        f"read{{operation {_NO_LISTS}}} _expandable{{update}} _links",
    ),
    (
        "expand=read.restrictions.user",
        "read{operation restrictions{user _expandable{group}} _expandable{content} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.restrictions.user.bogus",
        "read{operation restrictions{user _expandable{group}} _expandable{content} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=update.restrictions.group",
        "update{operation restrictions{group _expandable{user}} _expandable{content} _links}"
        " _expandable{read} _links",
    ),
    (
        "expand=read.restrictions",
        "read{operation restrictions{_expandable{user group}} _expandable{content} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.restrictions.USER",
        "read{operation restrictions{_expandable{user group}} _expandable{content} _links}"
        " _expandable{update} _links",
    ),
    (
        "expand=read.restrictions.group,read.restrictions.user",
        f"read{{operation {_BOTH_LISTS}}} _expandable{{update}} _links",
    ),
    (
        "expand=read.restrictions.user,update",
        "read{operation restrictions{user _expandable{group}} _expandable{content} _links}"
        f" update{{operation {_NO_LISTS}}} _links",
    ),
    ("expand=bogus", "_expandable{read update} _links"),
    ("expand=READ", "_expandable{read update} _links"),
    ("expand=%20read", "_expandable{read update} _links"),
    ("expand=.read", "_expandable{read update} _links"),
    ("expand=%20", "_expandable{read update} _links"),
]


def test_confluence_restrictions_answer_what_expand_names_in_real_shape(private_page):
    """Each row is real's answer to the same query, member names and order, as measured where
    `_restriction_expansions` and the comment in `_restriction_operations` say. Every operation
    served links to itself, and the answer ends with real's links."""
    import asyncio
    import types

    from backlot.acl import Acl
    from backlot.routers.atlassian import _site, confluence_restrictions

    s = private_page
    conn = store.connect_ro(s.db_path)
    cid = served_id("confluence", "c2")
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            conn=conn,
            acl=Acl.load(s.tokens_path, s.admin_token, s.org_name),
        )
    )
    scope = {
        "type": "http",
        "scheme": "http",
        "server": ("m", 80),
        "path": "/",
        "query_string": b"",
        "app": app,
        "headers": [(b"authorization", f"Bearer {s.admin_token}".encode())],
    }
    actual, expected = [], []
    for query, members in _RESTRICTION_EXPAND_ROWS:
        scope["query_string"] = query.encode()
        request = Request(scope)
        result = asyncio.run(confluence_restrictions(str(cid), request))
        path = f"{_site(request)}/wiki/rest/api/content/{cid}/restriction/byOperation"
        assert result["_links"] == {
            "self": path,
            "base": f"{_site(request)}/wiki",
            "context": "/wiki",
        }
        for op in ("read", "update"):
            if op in result:
                assert result[op]["_links"] == {"self": f"{path}/{op}"}
                if "user" in result[op].get("restrictions", {}):
                    assert result[op]["restrictions"]["user"]["results"]
                if "content" in result[op]:
                    content = result[op]["content"]
                    assert list(content) == [
                        "id",
                        "type",
                        "ari",
                        "base64EncodedAri",
                        "status",
                        "title",
                        "macroRenderedOutput",
                        "extensions",
                        "_expandable",
                        "_links",
                    ]
                    assert content["id"] == str(cid)
                    assert content["title"] == "P"
                    assert list(content["_expandable"]) == [
                        "container",
                        "metadata",
                        "restrictions",
                        "history",
                        "body",
                        "version",
                        "descendants",
                        "space",
                        "childTypes",
                        "schedulePublishInfo",
                        "operations",
                        "schedulePublishDate",
                        "children",
                        "ancestors",
                        "draftVersion",
                    ]
                    result[op]["content"] = None  # the row names the page without descending
        actual.append((query, _members(result)))
        expected.append((query, members))
    assert actual == expected


def test_confluence_refuses_content_expanded_again_inside_its_restrictions(tmp_path):
    """An `expand` item naming `content` after a page's `restrictions` is real's 400, and the items
    beside it that real serves are served, as `_expands_content_in_restrictions` records them."""
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "probe",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    child = {**page, "doc_id": "c", "title": "child", "parent": "p"}
    settings = tiny_corpus(tmp_path, [page, child])
    refused = _bare(400, "java.lang.IllegalArgumentException: Cannot recursively expand : content")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        pid, cid = served_id("confluence", "p"), served_id("confluence", "c")
        content = f"{api}/content/{pid}"
        child_content = f"{api}/content/{cid}"
        by_operation = f"{content}/restriction/byOperation"
        child_by_operation = f"{child_content}/restriction/byOperation"
        rows = {
            f"{by_operation}?expand=read.content.restrictions.read.content": 400,
            f"{by_operation}?expand=read.content.restrictions.read.content.space": 400,
            f"{by_operation}?expand=read.content.restrictions.update.content": 400,
            f"{by_operation}?expand=update.content.restrictions.read.content": 400,
            f"{by_operation}?expand=update,read.content.restrictions.read.content": 400,
            f"{by_operation}?expand=read.content.restrictions.content": 400,
            f"{by_operation}?expand=read.content.restrictions.read.restrictions.content": 400,
            f"{by_operation}?expand=read.content.restrictions.read": 200,
            f"{by_operation}?expand=read.content.restrictions.update": 200,
            f"{by_operation}?expand=read.content.restrictions.read.restrictions.user": 200,
            f"{by_operation}?expand=read.content.restrictions.read.CONTENT": 200,
            f"{by_operation}?expand=read.content.content": 200,
            f"{by_operation}?expand=read.restrictions.content": 200,
            f"{content}?expand=restrictions.read.content": 400,
            f"{content}?expand=space,restrictions.read.content.space": 400,
            f"{content}?expand=space&expand=restrictions.read.content": 400,
            f"{content}?expand=restrictions.content": 400,
            f"{content}?expand=restrictions.bogus.content": 400,
            f"{content}?expand=restrictions.a.b.c.d.content": 400,
            f"{content}?expand=restrictions.contents": 200,
            f"{content}?expand=%20restrictions.read.content": 200,
            f"{content}?expand=restrictions.read.restrictions.user": 200,
            f"{content}?expand=restrictions.read": 200,
            # nested-page expansions naming restrictions.*.content (Confluence Cloud, 2026-12-15)
            f"{content}?expand=ancestors.restrictions.read.content": 200,
            f"{by_operation}?expand=read.content.ancestors.restrictions.read.content": 200,
            f"{content}?expand=version.content.restrictions.read.content": 400,
            f"{content}?expand=history.lastUpdated.content.restrictions.read.content": 400,
            f"{content}?expand=space.homepage.restrictions.read.content": 400,
            f"{child_content}?expand=ancestors.restrictions.read.content": 400,
            f"{child_content}?expand=ancestors.restrictions.read": 200,
            f"{child_content}?expand=version.content.restrictions.read": 200,
            f"{child_content}?expand=version.content.restrictions.read.content": 400,
            f"{child_content}?expand=history.lastUpdated.content.restrictions.read.content": 400,
            f"{child_content}?expand=space.homepage.restrictions.read.content": 400,
            f"{child_by_operation}?expand=read.content.ancestors.restrictions.read.content": 400,
            f"{child_by_operation}?expand=read.content.version.content.restrictions.read.content": 400,
            f"{child_by_operation}?expand=read.content.history.lastUpdated.content.restrictions.read.content": 400,
            f"{child_by_operation}?expand=read.content.space.homepage.restrictions.read.content": 400,
            f"{content}/child/page?expand=ancestors.restrictions.read.content": 400,
            f"{content}/child/page?expand=version.content.restrictions.read.content": 400,
            f"{api}/content?expand=ancestors.restrictions.read.content": 400,
            f"{api}/search?cql=title=child&expand=content.ancestors.restrictions.read.content": 400,
            # an id naming no page is its 404 first
            f"{api}/content/1/restriction/byOperation?expand=read.content.restrictions.content": 404,
            f"{api}/content/1?expand=restrictions.read.content": 404,
            # an answer that lists pages is refused for a page it holds, and served holding none
            f"{content}?expand=children.page.restrictions.read.content": 400,
            f"{api}/content/{cid}?expand=children.page.restrictions.read.content": 200,
            f"{api}/content?expand=restrictions.read.content": 400,
            f"{content}/child/page?expand=restrictions.read.content": 400,
            f"{api}/content/{cid}/child/page?expand=restrictions.read.content": 200,
            f"{api}/search?cql=type=page&expand=content.restrictions.read.content": 400,
            f"{api}/search?cql=title=zzq&expand=content.restrictions.read.content": 200,
        }
        got = {}
        for url in rows:
            r = c.get(url, headers=h)
            got[url] = (r.status_code, r.json() if r.status_code == 400 else None)
        assert got == {
            url: refused if status == 400 else (status, None) for url, status in rows.items()
        }


def test_confluence_ancestors_carry_the_member_an_expand_item_names_past_them(tmp_path):
    """What an item names past `ancestors.` is served as the ancestor's own read expands it, and
    one naming `ancestors` again is real's 400, on each answer that serves a page's `ancestors`."""
    home = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "home",
        "content": "body",
        "author_email": "ava@acme.com",
        "visibility": "public",
        "created": "2026-10-01T09:00:00Z",
    }
    child = {**home, "doc_id": "c", "title": "child", "parent": "p"}
    settings = tiny_corpus(tmp_path, [home, child])
    after_title = (
        "space",
        "history",
        "version",
        "operations",
        "children",
        "childTypes",
        "descendants",
        "container",
    )
    names = (*after_title, "body", "metadata", "restrictions")
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        api = "/atlassian/wiki/rest/api"
        pid, cid = served_id("confluence", "p"), served_id("confluence", "c")

        def get(url):
            r = c.get(f"{api}/{url}", headers=h)
            return r.status_code, r.json()

        bare = get(f"content/{cid}?expand=ancestors")[1]["ancestors"][0]

        def ancestor_with(*items):
            own = get(f"content/{pid}?expand={','.join(items)}")[1]
            named = {item.partition(".")[0] for item in items}
            out = {k: bare[k] for k in list(bare)[: list(bare).index("macroRenderedOutput")]}
            out.update({n: own[n] for n in after_title if n in named})
            out["macroRenderedOutput"] = {}
            out.update({n: own[n] for n in ("body", "metadata") if n in named})
            out["extensions"] = {}
            out.update({n: own[n] for n in ("restrictions",) if n in named})
            out["_expandable"] = own["_expandable"]
            out["_links"] = bare["_links"]
            return out

        def without(name):
            listed = {k: v for k, v in bare["_expandable"].items() if k != name}
            return {**bare, "_expandable": listed}

        rows = {name: ancestor_with(name) for name in names}
        rows["all"] = ancestor_with(*names)
        for item in (
            "version.by",
            "version.Ancestors",
            "body.storage",
            "history.lastUpdated",
            "space.homepage",
            "children.page",
            "metadata.labels",
            "restrictions.read",
        ):
            rows[item] = ancestor_with(item)
        for name in ("schedulePublishInfo", "schedulePublishDate", "draftVersion"):
            rows[name] = without(name)
        rows["draftVersion.bogus"] = without("draftVersion")
        rows["bogus"] = bare
        got, want = {}, {}
        for name, ancestor in rows.items():
            named = names if name == "all" else (name,)
            expand = ",".join(f"ancestors.{n}" for n in named)
            served = get(f"content/{cid}?expand={expand}")[1]["ancestors"][0]
            # compared with their order, which `==` on two dicts leaves out
            got[name] = json.dumps(served)
            want[name] = json.dumps(ancestor)
        assert got == want

        versioned = ancestor_with("version")
        search = "search?cql=title=child&expand=content."
        by_operation = f"content/{cid}/restriction/byOperation?expand=read.content."
        answers = {
            "content/{}?expand=".format(cid): lambda j: j,
            "content?title=child&expand=": lambda j: j["results"][0],
            f"content/{pid}/child/page?expand=": lambda j: j["results"][0],
            search: lambda j: j["results"][0]["content"],
            by_operation: lambda j: j["read"]["content"],
        }
        refused = _bare(
            400, "java.lang.IllegalArgumentException: Cannot recursively expand : ancestors"
        )
        got, want = {}, {}
        for url, page_of in answers.items():
            status, j = get(f"{url}ancestors.version")
            got[url] = (status, page_of(j)["ancestors"], get(f"{url}ancestors.ancestors"))
            want[url] = (200, [versioned], refused)
        for url in (
            f"content/{pid}?expand=ancestors.ancestors",
            f"content/{pid}/restriction/byOperation?expand=read.content.ancestors.ancestors",
            f"content/{cid}?expand=space,ancestors.ancestors",
            f"content/{cid}?expand=restrictions.read.content,ancestors.ancestors",
            f"content/{cid}?expand=ancestors.ancestors.version",
            f"content/{pid}?expand=ancestors.version.ancestors",
            f"content/{cid}?expand=ancestors.bogus.ancestors",
        ):
            got[url], want[url] = get(url), refused
        assert got == want


@pytest.mark.parametrize("caller, sees", [("admin", True), ("ava@acme.com", False)])
def test_confluence_an_ancestor_the_caller_cannot_read_is_not_expanded(tmp_path, caller, sees):
    shut = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "shut",
        "content": "for bob alone",
        "author_email": "bob@acme.com",
        "visibility": "private",
    }
    child = {
        **shut,
        "doc_id": "c",
        "title": "child",
        "parent": "p",
        "author_email": "ava@acme.com",
        "visibility": "public",
    }
    settings = tiny_corpus(tmp_path, [shut, child])
    with client_for(settings, reload=True) as c:
        written = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
        tokens = {u["email"]: u["token"] for u in written["users"]}
        token = written["admin_token"] if caller == "admin" else tokens[caller]
        r = c.get(
            f"/atlassian/wiki/rest/api/content/{served_id('confluence', 'c')}",
            headers={"Authorization": f"Bearer {token}"},
            params={"expand": "ancestors.body,ancestors.history,ancestors.restrictions"},
        )
        assert r.status_code == 200
        (ancestor,) = r.json()["ancestors"]
        named = {"body", "history", "restrictions"}
        assert named & ancestor.keys() == (named if sees else set())
        assert named & ancestor["_expandable"].keys() == (set() if sees else named)


def test_confluence_restrictions_serve_the_members_an_item_names_past_content(private_page):
    """Each row is a page under `read` with the members its items name, as the comment in
    `_restriction_operations` records them, and the loop after the rows holds a page's
    `restrictions` to the answer the same items get on their own."""
    import asyncio
    import types

    from starlette.requests import Request

    from backlot.acl import Acl
    from backlot.routers.atlassian import confluence_restrictions

    s = private_page
    conn = store.connect_ro(s.db_path)
    cid = served_id("confluence", "c2")
    parent = served_id("confluence", "c1")
    app = types.SimpleNamespace(
        state=types.SimpleNamespace(
            conn=conn,
            acl=Acl.load(s.tokens_path, s.admin_token, s.org_name),
        )
    )
    scope = {
        "type": "http",
        "scheme": "http",
        "server": ("m", 80),
        "path": "/",
        "query_string": b"",
        "app": app,
        "headers": [(b"authorization", f"Bearer {s.admin_token}".encode())],
    }
    bare = ["id", "type", "ari", "base64EncodedAri", "status", "title"]
    tail = ["_expandable", "_links"]
    rows = [
        ("read.content.space", [*bare, "space", "macroRenderedOutput", "extensions", *tail]),
        ("read.content.history", [*bare, "history", "macroRenderedOutput", "extensions", *tail]),
        ("read.content.version", [*bare, "version", "macroRenderedOutput", "extensions", *tail]),
        (
            "read.content.ancestors",
            [*bare, "ancestors", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.body.storage",
            [*bare, "macroRenderedOutput", "body", "extensions", *tail],
        ),
        (
            "read.content.restrictions",
            [*bare, "macroRenderedOutput", "extensions", "restrictions", *tail],
        ),
        (
            "read.content.operations",
            [*bare, "operations", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.children",
            [*bare, "children", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.childTypes",
            [*bare, "childTypes", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.descendants",
            [*bare, "descendants", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.container",
            [*bare, "container", "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "read.content.metadata",
            [*bare, "macroRenderedOutput", "metadata", "extensions", *tail],
        ),
        ("read.content.bogus", [*bare, "macroRenderedOutput", "extensions", *tail]),
        (
            "expand=read.content,read.restrictions.space,read.bogus.body.storage",
            [*bare, "macroRenderedOutput", "extensions", *tail],
        ),
        (
            "expand=read.content.restrictions,read.content.metadata,read.content.body.storage,"
            "read.content.container,read.content.descendants,read.content.childTypes,"
            "read.content.children,read.content.operations,read.content.ancestors,"
            "read.content.version,read.content.history,read.content.space",
            [
                *bare,
                "space",
                "history",
                "version",
                "ancestors",
                "operations",
                "children",
                "childTypes",
                "descendants",
                "container",
                "macroRenderedOutput",
                "body",
                "metadata",
                "extensions",
                "restrictions",
                *tail,
            ],
        ),
    ]
    named = (
        "space",
        "history",
        "version",
        "ancestors",
        "operations",
        "children",
        "childTypes",
        "descendants",
        "container",
        "body",
        "metadata",
        "restrictions",
    )
    for query, members in rows:
        scope["query_string"] = (
            query if query.startswith("expand=") else f"expand={query}"
        ).encode()
        request = Request(scope)
        result = asyncio.run(confluence_restrictions(str(cid), request))
        content = result["read"]["content"]
        assert list(content) == members, query
        served = [m for m in named if m in content]
        assert served == [m for m in named if m in members], query
        assert [m for m in served if m in content["_expandable"]] == [], query
        assert len(content["_expandable"]) == 15 - len(served), query
        for space in [content[m] for m in ("space", "container") if m in content]:
            assert list(space) == [
                "id",
                "ari",
                "key",
                "alias",
                "name",
                "type",
                "status",
                "_expandable",
                "_links",
            ], query
            assert space["name"] == "hb"
        if "history" in content:
            assert list(content["history"]) == [
                "latest",
                "createdBy",
                "createdDate",
                "_expandable",
                "_links",
            ], query
        if "version" in content:
            assert list(content["version"]) == [
                "by",
                "when",
                "friendlyWhen",
                "message",
                "number",
                "minorEdit",
                "contentTypeModified",
                "_expandable",
                "_links",
            ], query
        if "ancestors" in content:
            assert [a["title"] for a in content["ancestors"]] == ["Parent"], query
            assert content["ancestors"][0]["id"] == str(parent), query
        if "operations" in content:
            assert len(content["operations"]) == 15, query
            assert content["operations"][0] == {"operation": "read", "targetType": "page"}, query
        if "childTypes" in content:
            assert list(content["childTypes"]) == ["_expandable"], query
            assert list(content["childTypes"]["_expandable"])[:2] == ["all", "database"], query
        if "body" in content:
            assert list(content["body"]) == ["storage", "_expandable"], query
            assert content["body"]["storage"]["representation"] == "storage", query
        if "restrictions" in content:
            assert list(content["restrictions"]) == ["_expandable", "_links"], query
            assert content["restrictions"]["_expandable"] == {"read": "", "update": ""}, query
    for tail in ("read", "update", "read.restrictions.user", "update.restrictions"):
        scope["query_string"] = f"expand=read.content.restrictions.{tail}".encode()
        restrictions = asyncio.run(confluence_restrictions(str(cid), Request(scope)))["read"][
            "content"
        ]["restrictions"]
        scope["query_string"] = f"expand={tail}".encode()
        answer = asyncio.run(confluence_restrictions(str(cid), Request(scope)))
        assert restrictions == {**answer, "_links": {"self": answer["_links"]["self"]}}, tail


_HANDBOOK = served_id("confluence", "cf-handbook")
# `_HANDBOOK` in Arabic-Indic digits, each the UTF-8 escapes of its digit in upper case
_HANDBOOK_ARABIC = quote("".join(chr(0x0660 + int(digit)) for digit in str(_HANDBOOK)))
_SPELT_IDS = {
    "h": _HANDBOOK,
    "o": served_id("confluence", "cf-oncall"),
    "h_ar": _HANDBOOK_ARABIC,
    "h_ar_lower": _HANDBOOK_ARABIC.lower(),
}

# (the id as sent, the route after it, the id in `self`, and the id in `prev`, or under
# `restriction/byOperation` in the `read` operation's own link), with `{h}`, `{o}`, `{h_ar}` and
# `{h_ar_lower}` read from `_SPELT_IDS`: real's answers, by the rules `_linked_id` and the comment
# in `confluence_restrictions` record
_ID_SPELLING_ROWS = [
    ("{h}", "child/page", "{h}", "{h}"),
    ("0{h}", "child/page", "0{h}", "0{h}"),
    ("%2B{h}", "child/page", "+{h}", "+{h}"),
    ("%30{h}", "child/page", "0{h}", "0{h}"),
    ("{h_ar_lower}", "child/page", "{h_ar}", "{h_ar}"),
    ("att0{h}", "child/page", "att0{h}", "att0{h}"),
    ("att%2B{h}", "child/page", "att+{h}", "att+{h}"),
    ("%2b{o}", "child/comment", "+{o}", "+{o}"),
    ("att0{h}", "child/attachment", "att0{h}", "att0{h}"),
    ("{h_ar}", "label", "{h_ar}", "{h_ar}"),
    ("0{o}", "label", "0{o}", "0{o}"),
    ("att0{h}", "restriction/byOperation", "att{h}", "{h}"),
    ("att%2B{h}", "restriction/byOperation", "att{h}", "{h}"),
    ("%2B{h}", "restriction/byOperation", "{h}", "{h}"),
    ("{h_ar_lower}", "restriction/byOperation", "{h}", "{h}"),
]


def test_confluence_a_listing_names_the_content_id_as_measured(client, admin_h):
    api = "/atlassian/wiki/rest/api/content"
    site = "http://testserver/wiki/rest/api/content"
    served, expected = [], []
    for sent, route, own, linked in _ID_SPELLING_ROWS:
        sent, own, linked = (spelt.format(**_SPELT_IDS) for spelt in (sent, own, linked))
        r = client.get(f"{api}/{sent}/{route}?limit=1&start=1", headers=admin_h)
        body = r.json()
        if route == "restriction/byOperation":
            served.append((r.status_code, body["_links"]["self"], body["read"]["_links"]["self"]))
            expected.append((200, f"{site}/{own}/{route}", f"{site}/{linked}/{route}/read"))
        else:
            served.append((r.status_code, body["_links"]["self"], body["_links"]["prev"]))
            prev = f"/rest/api/content/{linked}/{route}?prev=true&limit=1&start=0"
            expected.append((200, f"{site}/{own}/{route}", prev))
    assert served == expected


@pytest.mark.parametrize("spelt", ["{}", "0{}", "att{}"])
@pytest.mark.parametrize("route", ["child/page", "child/attachment", "restriction/byOperation"])
def test_confluence_a_page_an_outsider_cannot_read_is_a_made_up_id(
    client, admin_h, tokens, route, spelt
):
    """A page the caller cannot read answers what a made-up id answers, status and body byte for
    byte but for the id each 404 names, which is the number the caller sent, so neither a
    listing's 200 nor `restriction/byOperation`'s reader roster tells an outsider the page is
    there, whichever of these spellings names it. The admin's 200 on the same URL is the
    control."""
    cid = served_id("confluence", "cf-comp")  # people-only
    path = f"/atlassian/wiki/rest/api/content/{spelt.format(cid)}/{route}"
    served = client.get(path, headers=admin_h)
    assert served.status_code == 200, served.text

    h = {"Authorization": f"Bearer {tokens['ava@acme.com']}"}  # engineering; cannot see cf-comp
    hidden = client.get(path, headers=h)
    made_up = client.get(
        f"/atlassian/wiki/rest/api/content/{spelt.format(999999999)}/{route}", headers=h
    )
    assert hidden.status_code == made_up.status_code == 404
    assert str(cid).encode() in hidden.content
    assert hidden.content.replace(str(cid).encode(), b"999999999") == made_up.content


# --- Confluence content/{id}: the id as `ContentId` reads it, and the 404 of one naming nothing --

#: Spring's 400 for an id `ContentId` cannot read, up to the value it names.
_CONTENT_ID_400_HEAD = (
    "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: Failed to "
    "convert value of type 'java.lang.String' to required type "
    "'com.atlassian.confluence.api.model.content.id.ContentId'; nested exception is "
    "org.springframework.core.convert.ConversionFailedException: Failed to convert from type "
    "[java.lang.String] to type [@org.springframework.web.bind.annotation.PathVariable "
    "com.atlassian.confluence.api.model.content.id.ContentId] for value "
)
_CANNOT_PARSE = (
    "com.atlassian.confluence.api.service.exceptions.api.BadRequestException: "
    "Can't parse as a ContentId"
)


@pytest.mark.parametrize(
    "sent, read",
    [
        # sent on `child/page`, and the id real named in its 404
        ("05", 5),
        ("+5", 5),
        ("%2B5", 5),
        ("0000000000000000000000000005", 5),
        ("-0", 0),
        ("%D9%A5", 5),
        ("%EF%BC%95", 5),
        ("9223372036854775807", 2**63 - 1),
        ("-9223372036854775808", -(2**63)),
        ("att5", 5),
        ("att05", 5),
        ("att+5", 5),
        ("att-5", -5),
        ("att%D9%A5", 5),
        # or the value its 400 named, and how the message ended
        ("abc", ("abc", _CANNOT_PARSE)),
        ("1.5", ("1.5", _CANNOT_PARSE)),
        ("1e3", ("1e3", _CANNOT_PARSE)),
        ("0x10", ("0x10", _CANNOT_PARSE)),
        ("1_0", ("1_0", _CANNOT_PARSE)),
        ("5.", ("5.", _CANNOT_PARSE)),
        (".5", (".5", _CANNOT_PARSE)),
        ("+", ("+", _CANNOT_PARSE)),
        ("-", ("-", _CANNOT_PARSE)),
        ("--5", ("--5", _CANNOT_PARSE)),
        ("+-5", ("+-5", _CANNOT_PARSE)),
        ("%20", (" ", _CANNOT_PARSE)),
        ("%205", (" 5", _CANNOT_PARSE)),
        ("5%09", ("5" + chr(9), _CANNOT_PARSE)),
        ("%F0%9D%9F%93", (chr(0x1D7D3), _CANNOT_PARSE)),
        ("9223372036854775808", ("9223372036854775808", _CANNOT_PARSE)),
        ("-9223372036854775809", ("-9223372036854775809", _CANNOT_PARSE)),
        ("99999999999999999999", ("99999999999999999999", _CANNOT_PARSE)),
        ("search", ("search", _CANNOT_PARSE)),
        ("ATT999999999", ("ATT999999999", _CANNOT_PARSE)),
        ("Att5", ("Att5", _CANNOT_PARSE)),
        ("xatt5", ("xatt5", _CANNOT_PARSE)),
        ("att", ("att", _number_format(""))),
        ("attabc", ("attabc", _number_format("abc"))),
        ("att%205", ("att 5", _number_format(" 5"))),
        (
            "att9223372036854775808",
            ("att9223372036854775808", _number_format("9223372036854775808")),
        ),
    ],
)
def test_confluence_reads_a_content_id_as_contentid_does(client, admin_h, sent, read):
    """``read`` is the id real named in its 404, or the value its 400 named and the end of that
    400's message."""
    r = client.get(f"/atlassian/wiki/rest/api/content/{sent}/child/page", headers=admin_h)
    if isinstance(read, int):
        assert r.status_code == 404, r.text
        assert r.json()["message"].endswith(f" : ContentId{{id={read}}}")
    else:
        value, cause = read
        assert r.status_code == 400, r.text
        message = f"{_CONTENT_ID_400_HEAD}[{value}]; nested exception is {cause}"
        assert r.json() == {"statusCode": 400, "message": message}


@pytest.mark.parametrize("route", ["", "/label", "/child/comment", "/restriction/byOperation"])
@pytest.mark.parametrize("sent", ["abc", "attabc"])
def test_confluence_reads_the_content_id_alike_on_every_route(client, admin_h, sent, route):
    """The same 400 for the same id on each route under `content/{id}`, `child/page`'s being the
    control."""
    api = "/atlassian/wiki/rest/api/content"
    r = client.get(f"{api}/{sent}{route}", headers=admin_h)
    assert r.status_code == 400, r.text
    assert r.content == client.get(f"{api}/{sent}/child/page", headers=admin_h).content


_SERVED_PAGE = "{page}"


@pytest.mark.parametrize(
    "path, sentence, data, length",
    [
        # under `content/`; the sentence after `NotFoundException: `; which `data`; real's bytes
        ("999999999", "No content found with id : 999999999", "refused", 287),
        ("999999999/label", "No content found with id : 999999999", "refused", 287),
        (
            "999999999/child/page",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "999999999/child/comment",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "999999999/child/attachment",
            "No content found with id: ContentId{id=999999999}",
            "readable",
            221,
        ),
        (
            "999999999/restriction/byOperation",
            "No content with id <ContentId{id=999999999}> can be found",
            "refused",
            329,
        ),
        # an attachment's id
        ("att999999999", "null", "attachment", 178),
        ("att999999999/label", "null", "attachment", 178),
        (f"att{_SERVED_PAGE}", "null", "attachment", 178),
        (f"att{_SERVED_PAGE}/label", "null", "attachment", 178),
        (
            "att999999999/child/page",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "att999999999/child/attachment",
            "No content found with id: ContentId{id=999999999}",
            "readable",
            221,
        ),
        (
            "att999999999/restriction/byOperation",
            "No content with id <ContentId{id=999999999}> can be found",
            "refused",
            329,
        ),
        # what `label` refuses only after its lookup, which an id naming nothing never reaches
        ("999999999/label?limit=-1", "No content found with id : 999999999", "refused", 287),
        ("999999999/label?limit=0", "No content found with id : 999999999", "refused", 287),
        ("999999999/label?start=-1", "No content found with id : 999999999", "refused", 287),
        (f"att{_SERVED_PAGE}/label?limit=-1", "null", "attachment", 178),
        (f"att{_SERVED_PAGE}/label?limit=0", "null", "attachment", 178),
        # a page ending past Java's `int` (`_refuse_a_start_past_java_int`)
        (
            "999999999/child/page?start=2147483647",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "999999999/child/comment?start=2147483647&limit=1",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        # with nothing wrong but the id, each listing looks it up
        (
            "999999999/child/page?limit=0",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "999999999/child/comment?limit=0",
            "No parent or not permitted to view content with id : ContentId{id=999999999}",
            "readable",
            248,
        ),
        (
            "999999999/child/attachment?limit=0",
            "No content found with id: ContentId{id=999999999}",
            "readable",
            221,
        ),
    ],
)
def test_confluence_answers_an_id_naming_nothing_with_reals_404(
    client, admin_h, path, sentence, data, length
):
    """Each row is real's 404 to the request named, in its three members in its order."""
    page = served_id("confluence", "cf-comp")
    r = client.get(f"/atlassian/wiki/rest/api/content/{path.format(page=page)}", headers=admin_h)
    shape = {
        "readable": {"authorized": True, "valid": True, "errors": [], "successful": True},
        "refused": {
            "authorized": False,
            "valid": False,
            "errors": [{"message": {"translation": sentence, "args": []}}],
            "successful": False,
        },
        "attachment": {"authorized": False, "valid": True, "errors": [], "successful": False},
    }[data]
    want = {
        "statusCode": 404,
        "data": shape,
        "message": f"com.atlassian.confluence.api.service.exceptions.api.NotFoundException: {sentence}",
    }
    assert r.status_code == 404, r.text
    assert r.content == json.dumps(want, separators=(",", ":")).encode()
    assert len(r.content) == length


@pytest.mark.parametrize(
    "path", ["abc", "abc/child/page", "att5/child/page", "abc/label?limit=abc"]
)
def test_confluence_reads_the_content_id_after_the_credential(client, path):
    """With no `Authorization`, real's 403 comes ahead of the id's 400 and the parameter's."""
    r = client.get(f"/atlassian/wiki/rest/api/content/{path}")
    assert r.status_code == 403, r.text
    assert "caller cannot access Confluence" in r.json()["message"]


def test_confluence_content_get_reads_status_and_version_as_real_does(tmp_path):
    """`content/{id}` answers each `status` and `version` with real's status and body: the values
    measured on pages at version 1, on an id naming no page and on one `ContentId` cannot read,
    and on a page at version 3, which no reading had, the versions around its own."""
    page = {
        "source_type": "confluence",
        "doc_id": "p",
        "space": "eng",
        "title": "probe",
        "content": "body",
        "visibility": "public",
    }
    third = {**page, "doc_id": "t", "title": "probe at 3", "version_number": 3}
    settings = tiny_corpus(tmp_path, [page, third])
    pid, tid, none = served_id("confluence", "p"), served_id("confluence", "t"), 999999999

    def missing(cid):
        sentence = f"No content found with id : {cid}"
        return 404, {
            "statusCode": 404,
            "data": {
                "authorized": False,
                "valid": False,
                "errors": [{"message": {"translation": sentence, "args": []}}],
                "successful": False,
            },
            "message": f"com.atlassian.confluence.api.service.exceptions.api.NotFoundException: {sentence}",
        }

    def refused(statuses):
        sentence = f"No content found with id : {pid} and status [{statuses}]"
        return _service(404, "api.NotFoundException", sentence)

    def by_version(status):
        message = (
            "Only historical content can be fetched by version "
            f"('status={status}' cannot be used with 'version' parameter)"
        )
        return _service(400, "api.BadRequestException", message)

    historical = _service(
        400,
        "api.BadRequestException",
        "Cannot fetch historical content without specifying a version",
    )

    def unconverted(value, given="java.lang.String"):
        return _bare(
            400,
            "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: "
            f"Failed to convert value of type '{given}' to required type "
            "'java.lang.Integer'; nested exception is java.lang.NumberFormatException: "
            f'For input string: "{value}"',
        )

    unparsed = _bare(400, f"{_CONTENT_ID_400_HEAD}[abc]; nested exception is {_CANNOT_PARSE}")

    # fmt: off
    rows = [
        (pid, "", 200),
        # `status` alone
        (pid, "status=", 200),
        (pid, "status=current", 200),
        (pid, "status=any", 200),
        (pid, "status=%20current", 200),
        (pid, "status=%09current", 200),
        (pid, "status=current,trashed", 200),
        (pid, "status=trashed,current", 200),
        (pid, "status=current&status=trashed", 200),
        (pid, "status=trashed&status=current", 200),
        (pid, "status=any,bogus", 200),
        (pid, "status=draft,any", 200),
        (pid, "status=draft", missing(pid)),
        (pid, "status=draft,draft", missing(pid)),
        (pid, "status=trashed", refused("trashed")),
        (pid, "status=bogus", refused("bogus")),
        (pid, "status=CURRENT", refused("CURRENT")),
        (pid, "status=archived", refused("archived")),
        (pid, "status=deleted", refused("deleted")),
        (pid, "status=HISTORICAL", refused("HISTORICAL")),
        (pid, "status=%C2%A0current", refused("\u00a0current")),
        (pid, "status=%20bogus", refused("bogus")),
        (pid, "status=%20bogus,%20trashed%20", refused("bogus, trashed")),
        (pid, "status=bogus&status=trashed", refused("bogus, trashed")),
        (pid, "status=trashed,draft", refused("draft, trashed")),
        (pid, "status=draft,bogus", refused("bogus, draft")),
        (pid, "status=trashed,xyz", refused("xyz, trashed")),
        (pid, "status=CURRENT,bogus", refused("bogus, CURRENT")),
        (pid, "status=zz,aa", refused("zz, aa")),
        (pid, "status=aa,zz", refused("aa, zz")),
        (pid, "status=bogus,bogus", refused("bogus")),
        (pid, "status=bogus,current&status=trashed", refused("bogus,current, trashed")),
        (pid, "status=%20current&status=bogus", refused("bogus,  current")),
        (pid, "status=%20trashed&status=%20bogus", refused(" trashed,  bogus")),
        (pid, "status=historical", historical),
        (pid, "status=%20historical", historical),
        (pid, "status=historical,current", historical),
        (pid, "status=bogus,historical", historical),
        (pid, "status=historical&status=current", historical),
        # real answered these with a 500, a `NullPointerException` on the empty member
        (pid, "status=,", 200),
        (pid, "status=current,", 200),
        (pid, "status=%20", 200),
        (pid, "status=current&status=", 200),
        (pid, "status=bogus,", refused("bogus")),
        # `version` alone
        (pid, "version=", 200),
        (pid, "version=%20", 200),
        (pid, "version=0", 200),
        (pid, "version=1", 200),
        (pid, "version=-1", 200),
        (pid, "version=%2B1", 200),
        (pid, "version=0x1", 200),
        (pid, "version=%D9%A1", 200),
        (pid, "version=1&version=2", 200),
        (pid, "version=1&version=abc", 200),
        (pid, "version=2", missing(pid)),
        (pid, "version=3", missing(pid)),
        (pid, "version=999", missing(pid)),
        (pid, "version=2147483647", missing(pid)),
        (pid, "version=2&version=1", missing(pid)),
        (pid, "version=abc", unconverted("abc")),
        (pid, "version=1.0", unconverted("1.0")),
        (pid, "version=2147483648", unconverted("2147483648")),
        (pid, "version=%C2%A0", unconverted("\u00a0")),
        (pid, "version=abc&version=1", unconverted("abc,1", "java.lang.String[]")),
        # both
        (pid, "status=current&version=1", 200),
        (pid, "status=trashed&version=1", 200),
        (pid, "status=archived,trashed&version=1", 200),
        (pid, "status=historical&version=1", 200),
        (pid, "status=any&version=0", 200),
        (pid, "status=current&version=2", missing(pid)),
        (pid, "status=current,trashed&version=2", missing(pid)),
        (pid, "status=historical&version=2", missing(pid)),
        (pid, "status=draft&version=0", missing(pid)),
        (pid, "status=trashed&version=0", refused("trashed")),
        (pid, "status=bogus&version=", refused("bogus")),
        (pid, "status=historical&version=0", historical),
        (pid, "status=historical&version=", historical),
        (pid, "status=historical&version=abc", unconverted("abc")),
        (pid, "status=bogus&version=1", by_version("bogus")),
        (pid, "status=bogus&version=999", by_version("bogus")),
        (pid, "status=draft&version=1", by_version("draft")),
        (pid, "status=any&version=1", by_version("draft")),
        (pid, "status=CURRENT&version=1", by_version("CURRENT")),
        (pid, "status=deleted&version=1", by_version("deleted")),
        (pid, "status=current,bogus&version=1", by_version("bogus")),
        (pid, "status=zz,aa&version=1", by_version("zz")),
        (pid, "status=xyz,nope&version=1", by_version("nope")),
        (pid, "status=any,xyz&version=1", by_version("draft")),
        (pid, "status=any,bogus&version=1", by_version("bogus")),
        (pid, "status=draft,current&version=1", by_version("draft")),
        # an id naming no page
        (none, "status=bogus", missing(none)),
        (none, "status=historical&version=1", missing(none)),
        (none, "status=historical", historical),
        (none, "status=bogus&version=1", by_version("bogus")),
        (none, "version=abc", unconverted("abc")),
        # an id `ContentId` cannot read
        ("abc", "version=abc", unparsed),
        ("abc", "status=bogus", unparsed),
        # a page at version 3
        (tid, "version=2", 200),
        (tid, "version=3", 200),
        (tid, "version=4", missing(tid)),
    ]
    # fmt: on
    with client_for(settings, reload=True) as c:
        headers = {"Authorization": f"Bearer {settings.admin_token}"}
        answers = []
        for cid, query, _ in rows:
            r = c.get(f"/atlassian/wiki/rest/api/content/{cid}?{query}", headers=headers)
            answers.append((cid, query, 200 if r.status_code == 200 else (r.status_code, r.json())))
        paths = c.app.openapi()["paths"]
    assert answers == rows
    declared = paths["/atlassian/wiki/rest/api/content/{content_id}"]["get"]["parameters"]
    assert {p["name"] for p in declared if p["in"] == "query"} == {"expand", "status", "version"}


# --- Jira: a page of comments is a page -------------------------------------------------------
#
# Measured against Jira Cloud on an issue with no comments, which settles every one of these:
# parameter validation runs before the issue is resolved. The dates differ and say which instance
# state each claim reflects — 2026-09-09 for the defaults, the clamps, the caps and `created` /
# `+created` / `-created` against `bogus`; 2026-09-10 for the rest of the `orderBy` grammar (one
# leading sigil, whitespace ignored, field case-insensitive), for the empty value being refused
# rather than read as absent, and for the 400 arriving before the 404.
#
# What `-created` does to a non-empty list comes from Atlassian's document rather than from a
# call, and the no-`orderBy` case from neither — see that test's own docstring.

# The corpus lists these OUT of chronological order on purpose: `comment 1` is the newest and
# `comment 7` the oldest. A fixture whose array order matches its clock cannot tell a real sort
# from `store.doc_comments`' `ORDER BY seq`, so every ascending assertion below would pass against
# an implementation that ignores `orderBy` altogether.
_COMMENTS = [
    {"content": f"comment {i}", "author_email": "b@x.com", "created_ts": 1770000000 + (8 - i) * 60}
    for i in range(1, 8)
]


@pytest.fixture(scope="module")
def paged(tmp_path_factory):
    """One issue with seven comments, served."""
    settings = tiny_corpus(
        tmp_path_factory.mktemp("paged"),
        [
            {
                "source_type": "jira",
                "doc_id": "j-page",
                "project": "payments",
                "title": "T",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
                "key": "PAY-7",
                "comments": _COMMENTS,
            }
        ],
    )
    with client_for(settings, reload=True) as client:
        tok = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        yield client, {"Authorization": f"Bearer {tok}"}


def _page(paged, **params):
    client, h = paged
    r = client.get("/atlassian/rest/api/3/issue/PAY-7/comment", headers=h, params=params)
    return r, r.json()


#: Rows for ``jira_get_issue``'s boolean parameters, each as Jira Cloud answered it: the issue path,
#: the query, whether the admin's credential goes with it, and the parameter the 400 names with the
#: value it names as sent, or ``None`` for the value where the parameter repeats and the 400 names
#: the array. A row without one is served.
_ISSUE_GET_ROWS = [
    ("/rest/api/3/issue/PAY-7", "", True, None),
    # the first value, Java's trim off it, matched in any case
    ("/rest/api/3/issue/PAY-7", "updateHistory=true", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=yes", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=1", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=0", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=on", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=off", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=TRUE", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=no", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=%20true", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=%01true", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=ye%C5%BF", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=true&updateHistory=abc", True, None),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=true", True, None),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=1", True, None),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=yes", True, None),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=on", True, None),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=false", True, None),
    ("/rest/api/3/issue/PAY-7", "failFast=true", True, None),
    ("/rest/api/2/issue/PAY-7", "updateHistory=true", True, None),
    ("/rest/api/3/issue/PAY-7", "updateHistory=abc", True, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=t", True, ("updateHistory", "t")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=%20", True, ("updateHistory", " ")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=%C2%A0true", True, ("updateHistory", "\xa0true")),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=abc", True, ("fieldsByKeys", "abc")),
    ("/rest/api/3/issue/PAY-7", "failFast=abc", True, ("failFast", "abc")),
    (
        "/rest/api/3/issue/PAY-7",
        "updateHistory=abc&updateHistory=true",
        True,
        ("updateHistory", None),
    ),
    ("/rest/api/3/issue/PAY-7", "updateHistory=&updateHistory=true", True, ("updateHistory", None)),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=&fieldsByKeys=yes", True, ("fieldsByKeys", None)),
    # a lone empty value
    ("/rest/api/3/issue/PAY-7", "updateHistory=", True, ("updateHistory", "")),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=", True, ("fieldsByKeys", "")),
    ("/rest/api/3/issue/PAY-7", "failFast=", True, ("failFast", "")),
    # two at once, and one beside another parameter
    (
        "/rest/api/3/issue/PAY-7",
        "updateHistory=abc&fieldsByKeys=abc",
        True,
        ("fieldsByKeys", "abc"),
    ),
    (
        "/rest/api/3/issue/PAY-7",
        "fieldsByKeys=abc&updateHistory=abc",
        True,
        ("fieldsByKeys", "abc"),
    ),
    ("/rest/api/3/issue/PAY-7", "failFast=abc&updateHistory=abc", True, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-7", "failFast=abc&fieldsByKeys=abc", True, ("fieldsByKeys", "abc")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=abc&expand=bogus", True, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=abc&fields=bogus", True, ("updateHistory", "abc")),
    # v2 as v3
    ("/rest/api/2/issue/PAY-7", "updateHistory=abc", True, ("updateHistory", "abc")),
    ("/rest/api/2/issue/PAY-7", "fieldsByKeys=abc", True, ("fieldsByKeys", "abc")),
    ("/rest/api/2/issue/PAY-7", "failFast=abc", True, ("failFast", "abc")),
    ("/rest/api/2/issue/PAY-7", "updateHistory=", True, ("updateHistory", "")),
    ("/rest/api/2/issue/PAY-7", "fieldsByKeys=", True, ("fieldsByKeys", "")),
    (
        "/rest/api/2/issue/PAY-7",
        "updateHistory=abc&fieldsByKeys=abc",
        True,
        ("fieldsByKeys", "abc"),
    ),
    # ahead of the lookup: an issue that does not exist, and no credential
    ("/rest/api/3/issue/PAY-99999", "updateHistory=abc", True, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-99999", "fieldsByKeys=abc", True, ("fieldsByKeys", "abc")),
    ("/rest/api/3/issue/PAY-99999", "failFast=abc", True, ("failFast", "abc")),
    ("/rest/api/3/issue/PAY-99999", "updateHistory=", True, ("updateHistory", "")),
    ("/rest/api/3/issue/PAY-99999", "fieldsByKeys=", True, ("fieldsByKeys", "")),
    ("/rest/api/2/issue/PAY-99999", "updateHistory=abc", True, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-7", "updateHistory=abc", False, ("updateHistory", "abc")),
    ("/rest/api/3/issue/PAY-7", "fieldsByKeys=", False, ("fieldsByKeys", "")),
    ("/rest/api/3/issue/PAY-99999", "updateHistory=abc", False, ("updateHistory", "abc")),
    ("/rest/api/2/issue/PAY-99999", "failFast=", False, ("failFast", "")),
]


def _issue_get(client, admin_h, path, query, signed, named):
    url = f"/atlassian{path}?{query}" if query else f"/atlassian{path}"
    r = client.get(url, headers=admin_h if signed else {})
    if named is None:
        assert r.status_code == 200, r.text
        assert r.json()["key"] == "PAY-7"
        return
    param, shown = named
    assert r.status_code == 400, r.text
    assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
    body = r.json()
    detail = body.pop("detail")
    if shown is None:
        assert re.fullmatch(
            rf"Failed to convert '{param}' with value: '\[Ljava\.lang\.String;@[0-9a-f]+'", detail
        ), detail
    else:
        assert detail == f"Failed to convert '{param}' with value: '{shown}'"
    assert body == {"type": "about:blank", "title": "Bad Request", "status": 400, "instance": path}


def test_jira_get_issue_converts_its_boolean_parameters_ahead_of_the_lookup(paged):
    client, headers = paged
    assert _failures(_issue_get, _ISSUE_GET_ROWS, client, headers) == {}


@pytest.mark.parametrize("version", ["2", "3"])
def test_jira_get_issue_serves_the_progress_time_tracking_and_status_category_fields(
    paged, version
):
    """The fields `_jira_issue` adds to a task with no time logged, as its comment records them."""
    client, headers = paged
    r = client.get(f"/atlassian/rest/api/{version}/issue/PAY-7", headers=headers)
    assert r.status_code == 200, r.text
    fields = r.json()["fields"]
    empty = {"progress": 0, "total": 0}
    assert {k: fields[k] for k in ("progress", "aggregateprogress", "workratio", "worklog")} == {
        "progress": empty,
        "aggregateprogress": empty,
        "workratio": -1,
        "worklog": {"startAt": 0, "maxResults": 20, "total": 0, "worklogs": []},
    }
    for name in (
        "timespent",
        "timeestimate",
        "timeoriginalestimate",
        "aggregatetimespent",
        "aggregatetimeestimate",
        "aggregatetimeoriginalestimate",
        "environment",
        "security",
    ):
        assert name in fields and fields[name] is None, name
    assert fields["statusCategory"] == fields["status"]["statusCategory"]
    assert fields["statuscategorychangedate"] == fields["created"]


def _bodies(d):
    return [c["body"]["content"][0]["content"][0]["text"] for c in d["comments"]]


def test_jira_comments_page_on_start_at_and_max_results(paged):
    """The endpoint declares both, and the envelope has always claimed to be a page. Serving the
    whole collection labelled `startAt: 0` hands a client asking for page two the contents of page
    one, with nothing in the response to say so."""
    r, d = _page(paged, startAt=3, maxResults=2)
    assert r.status_code == 200
    assert (d["startAt"], d["maxResults"], d["total"]) == (3, 2, 7)
    assert _bodies(d) == ["comment 4", "comment 5"]


def test_jira_comments_default_to_the_first_hundred(paged):
    """Measured: with no parameters real Jira echoes `maxResults: 100`, not the size of the
    collection."""
    _r, d = _page(paged)
    assert (d["startAt"], d["maxResults"], d["total"]) == (0, 100, 7)
    assert len(d["comments"]) == 7


@pytest.mark.parametrize(
    "params,want",
    [
        # measured: a negative offset floors at 0, one past the end is echoed back unchanged
        ({"startAt": -1}, (0, 100, 7)),
        ({"startAt": 100}, (100, 100, 7)),
        # measured: maxResults floors UP to 1 -- 0 and -1 both answer 1, not 0
        ({"maxResults": 0}, (0, 1, 7)),
        ({"maxResults": -1}, (0, 1, 7)),
        # measured: capped at 100, which is the documented default AND the maximum
        ({"maxResults": 100000}, (0, 100, 7)),
    ],
)
def test_jira_comment_paging_clamps_the_way_the_real_api_does(paged, params, want):
    _r, d = _page(paged, **params)
    assert (d["startAt"], d["maxResults"], d["total"]) == want


def test_jira_comments_past_the_end_are_an_empty_page_not_an_error(paged):
    _r, d = _page(paged, startAt=100)
    assert d["comments"] == []


@pytest.mark.parametrize(
    "order,want",
    [
        # `comment 7` is the OLDEST in this corpus and `comment 1` the newest, so an ascending
        # sort has to reorder the rows rather than pass them through.
        ("created", ["comment 7", "comment 6"]),
        ("+created", ["comment 7", "comment 6"]),
        ("-created", ["comment 1", "comment 2"]),
    ],
)
def test_jira_comments_order_by_created(paged, order, want):
    _r, d = _page(paged, orderBy=order, maxResults=2)
    assert _bodies(d) == want


def test_jira_comments_without_order_by_keep_the_order_the_corpus_states(paged):
    """What real Jira returns with no `orderBy` is NOT measured: the site available for measuring
    had no issue carrying a comment, and creating one is a write to a live instance. So the corpus
    keeps whatever order it stated, rather than this inventing a default sort.

    The fixture lists its comments newest-first, so a default sort would be visible here."""
    _r, d = _page(paged, maxResults=3)
    assert _bodies(d) == ["comment 1", "comment 2", "comment 3"]


_ORDER_BY_TAKEN = [
    # Atlassian's own document writes the ascending form as `+created`, and a literal `+` in a
    # query string decodes to a space. Real Jira answers 200 to every one of these.
    ("orderBy=+created", ["comment 7", "comment 6"]),
    ("orderBy=%2Bcreated", ["comment 7", "comment 6"]),
    ("orderBy=%20created", ["comment 7", "comment 6"]),
    ("orderBy=created%20", ["comment 7", "comment 6"]),
    ("orderBy=Created", ["comment 7", "comment 6"]),
    ("orderBy=CREATED", ["comment 7", "comment 6"]),
    ("orderBy=-Created", ["comment 1", "comment 2"]),
    ("orderBy=-%20created", ["comment 1", "comment 2"]),
    # `_jira_order_desc` reads the rest, as real did.
    ("orderBy=%01created", ["comment 7", "comment 6"]),
    ("orderBy=created%01", ["comment 7", "comment 6"]),
    ("orderBy=%01-created", ["comment 1", "comment 2"]),
    ("orderBy=%0Bcreated", ["comment 7", "comment 6"]),
    ("orderBy=-%0Bcreated", ["comment 1", "comment 2"]),
    ("orderBy=-%0D%0Acreated", ["comment 1", "comment 2"]),
    ("orderBy=created%C2%85", ["comment 7", "comment 6"]),
]


def _order_by_taken(paged, query, want):
    """Sent as a RAW query string, not through `params=`, which would percent-encode the `+` and
    never exercise the spelling Atlassian's document actually writes.

    Measured against Jira Cloud: one leading `+` or `-` is the direction sigil, whitespace around
    it is ignored, and the field is matched case-insensitively."""
    client, h = paged
    d = client.get(f"/atlassian/rest/api/3/issue/PAY-7/comment?{query}&maxResults=2", headers=h)
    assert d.status_code == 200, d.text
    assert _bodies(d.json()) == want


def test_jira_order_by_takes_the_spellings_the_real_api_takes(paged):
    assert _failures(_order_by_taken, _ORDER_BY_TAKEN, paged) == {}


@pytest.mark.parametrize(
    "query, named",
    [
        ("orderBy=--created", "-created"),
        ("orderBy=%2B-created", "-created"),
        ("orderBy=", ""),
        ("orderBy=%C2%A0created", "\xa0created"),
        ("orderBy=%E2%80%83created", " created"),
        ("orderBy=-%01created", "\x01created"),
        ("orderBy=-%1Fcreated", "\x1fcreated"),
        ("orderBy=-%C2%A0created", "\xa0created"),
        ("orderBy=-%C2%85created", "-\x85created"),
        ("orderBy=-cre%0Aated", "-cre\nated"),
        ("orderBy=created%20%C2%85", "created "),
        ("orderBy=created%C2%85%C2%85", "created\x85\x85"),
    ],
)
def test_jira_refuses_the_spellings_the_real_api_refuses(paged, query, named):
    """Each row names the field real's 400 named, as `_jira_order_desc` reads the value; the
    sentence around it is Backlot's own."""
    client, h = paged
    r = client.get(f"/atlassian/rest/api/3/issue/PAY-7/comment?{query}", headers=h)
    assert r.status_code == 400, r.text
    assert r.json()["errorMessages"][0].endswith(f"Instead: {named}")


def test_jira_validates_order_by_before_resolving_the_issue(paged):
    """Measured: `GET /issue/NOPE-1/comment?orderBy=bogus` is 400 on real Jira while the same key
    without the parameter is 404, so the parameter is validated first.

    It leaks nothing: the 400 is identical whether the key exists, is hidden, or was never a key,
    so it separates none of the three."""
    client, h = paged
    assert client.get("/atlassian/rest/api/3/issue/NOPE-1/comment", headers=h).status_code == 404
    r = client.get("/atlassian/rest/api/3/issue/NOPE-1/comment?orderBy=bogus", headers=h)
    assert r.status_code == 400


def test_jira_sorts_the_whole_collection_before_slicing_it(paged):
    """A sort applied to the page instead of the collection passes every case that leaves `startAt`
    at 0, so the two are only told apart off the first page."""
    _r, d = _page(paged, orderBy="-created", startAt=2, maxResults=2)
    assert _bodies(d) == ["comment 3", "comment 4"]


def test_jira_orders_comments_sharing_a_timestamp_by_seq(tmp_path):
    """The tie-break the router promises. Two comments written in the same second come back in
    `seq` order ascending and reversed descending, rather than in whatever order the rows arrive
    in twice."""
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "jira",
                "doc_id": "j-tie",
                "project": "payments",
                "title": "T",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
                "key": "PAY-9",
                "comments": [
                    {"content": "same A", "author_email": "b@x.com", "created_ts": 1770000000},
                    {"content": "same B", "author_email": "b@x.com", "created_ts": 1770000000},
                ],
            }
        ],
    )
    with client_for(settings, reload=True) as client:
        tok = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        h = {"Authorization": f"Bearer {tok}"}
        url = "/atlassian/rest/api/3/issue/PAY-9/comment"
        asc = client.get(url, headers=h, params={"orderBy": "created"}).json()
        desc = client.get(url, headers=h, params={"orderBy": "-created"}).json()
        assert _bodies(asc) == ["same A", "same B"]
        assert _bodies(desc) == ["same B", "same A"]


@pytest.mark.parametrize("order", ["bogus", "updated", "-updated"])
def test_jira_refuses_an_order_by_field_that_is_not_created(paged, order):
    """Measured: real Jira answers 400 for any field but `created`. Accepting one silently would
    serve corpus order to a client that asked for something else, with nothing in the response
    saying the sort was dropped -- and would pass here while failing against Jira.

    Only the status and the envelope are reproduced. Jira's own message is localised to the
    account's language, so its wording is not portable."""
    r, d = _page(paged, orderBy=order)
    assert r.status_code == 400
    assert sorted(d) == ["errorMessages", "errors"] and d["errors"] == {}
    # The message names the field AFTER the direction sigil is stripped, which is what real Jira
    # echoes: `--created` there reports `-created`, not what was sent.
    assert d["errorMessages"][0].endswith(f"Instead: {order.lstrip('-+')}")
    assert "[created]" in d["errorMessages"][0]


def test_jira_comment_paging_is_declared_so_a_client_can_discover_it(paged):
    client, _h = paged
    op = client.app.openapi()["paths"]["/atlassian/rest/api/3/issue/{key}/comment"]["get"]
    declared = {p["name"] for p in op["parameters"]}
    assert {"startAt", "maxResults", "orderBy"} <= declared
    # `expand` is deliberately absent: real Jira takes one, Backlot does not honour it, and `qp`
    # is for parameters Backlot honours. `backlot diff --source jira` is where that gap is read.
    assert "expand" not in declared


# --- a project role's id: a `long` path variable, read before the project ---------------------

_MISSING_ID = "Required path variable 'id' is not present."
_NOT_ADMIN = b'{"errorMessages":["You cannot edit the configuration of this project."],"errors":{}}'
_NO_SUCH_ROLE = b'{"errorMessages":[],"errors":{}}'


def _unconverted(role_id: str) -> str:
    return f"Failed to convert 'id' with value: '{unquote(role_id)}'"


@pytest.mark.parametrize(
    "method,role_id,caller,body,status,answer",
    [
        # what a `long` path variable reads (``backlot.routers.atlassian._java_long``): the project
        # lookup comes next, the 404 a caller who sees no project gets
        *(
            ("GET", role_id, "none", None, 404, None)
            for role_id in (
                "-1",
                "+1",
                "01",
                "%201",
                "1%20",
                "%E2%80%83%201",
                "0x1",
                "0x01",
                "-0x1",
                "0X1",
                "-%231",
                "%D9%A3",
                "%EF%BC%91",
                "0x%EF%BC%91",
                "0x%EF%BC%A1",
                "9223372036854775807",
                "-9223372036854775808",
                "0x7fffffffffffffff",
                "-0x8000000000000000",
                "0" * 4400 + "1",
            )
        ),
        # what it does not, the 400 naming the value
        *(
            ("GET", role_id, "none", None, 400, _unconverted(role_id))
            for role_id in (
                "abc",
                "1.5",
                "1.0",
                "1e3",
                "1_0",
                "+",
                "-",
                "--1",
                "+-1",
                "+0x1",
                "+%231",
                "0x",
                "0x-1",
                "0x1g",
                "00x1",
                "%C2%A01",
                "1%C2%A0",
                "%F0%9D%9F%8F",
                "99999999999999999999",
                "9223372036854775808",
                "-9223372036854775809",
                "0x8000000000000000",
                "0x%C4%B0",
            )
        ),
        # whitespace alone, which leaves the variable missing
        ("GET", "%20", "none", None, 400, _MISSING_ID),
        ("GET", "%E2%80%83", "none", None, 400, _MISSING_ID),
        # a caller who sees the project gets the same 400, the project's one role for its id
        # however it is spelled, and the 404 for any other id read
        ("GET", "abc", "admin", None, 400, _unconverted("abc")),
        ("GET", "10002", "admin", None, 200, 10002),
        ("GET", "0x2712", "admin", None, 200, 10002),
        ("GET", "-0x1", "admin", None, 404, _NO_SUCH_ROLE),
        ("GET", "1%E2%80%831", "admin", None, 404, _NO_SUCH_ROLE),
        # the writes read it behind their 415 and ahead of the project
        ("DELETE", "abc", "none", None, 400, _unconverted("abc")),
        ("DELETE", "%20", "none", None, 400, _MISSING_ID),
        ("POST", "abc", "none", "{}", 400, _unconverted("abc")),
        ("PUT", "abc", "none", "{}", 400, _unconverted("abc")),
        ("POST", "abc", "admin", "{}", 400, _unconverted("abc")),
        ("PUT", "abc", "none", None, 415, "Content-Type 'null' is not supported."),
        ("DELETE", "-0x1", "none", None, 404, None),
        # a caller who sees the project and does not administer it: the same 400s, then the 401
        # whatever role the id names, on the reads and the writes alike
        ("GET", "abc", "ava", None, 400, _unconverted("abc")),
        ("GET", "%20", "ava", None, 400, _MISSING_ID),
        ("POST", "abc", "ava", "{}", 400, _unconverted("abc")),
        ("GET", "10002", "ava", None, 401, _NOT_ADMIN),
        ("GET", "-1", "ava", None, 401, _NOT_ADMIN),
        ("GET", "99999", "ava", None, 401, _NOT_ADMIN),
        ("POST", "99999", "ava", "{}", 401, _NOT_ADMIN),
        ("PUT", "99999", "ava", "{}", 401, _NOT_ADMIN),
        ("DELETE", "99999", "ava", None, 401, _NOT_ADMIN),
        # an `Accept` that admits no JSON is the 406, ahead of the id's 400 and of the 401
        ("GET", "10002", "ava-html", None, 406, None),
        ("GET", "abc", "ava-html", None, 406, None),
    ],
)
def test_jira_reads_a_role_id_as_a_long_before_the_project(
    client, admin_h, tokens, method, role_id, caller, body, status, answer
):
    """Each row as ``backlot.routers.atlassian._role_id`` reads the id, which real answered the same
    with and without a credential; the project is one the anonymous caller cannot see and the admin
    and ava can, ava does not administer it (``errors.atlassian.not_a_project_admin``), and an id
    the project has no role for is ``errors.atlassian.no_such_role``."""
    key = synth.jira_project_key("payments")
    headers = {
        "admin": dict(admin_h),
        "ava": {"Authorization": f"Bearer {tokens['ava@acme.com']}"},
        "ava-html": {"Authorization": f"Bearer {tokens['ava@acme.com']}", "Accept": "text/html"},
        "none": {},
    }[caller]
    if body is not None:
        headers["Content-Type"] = "application/json"
    r = client.request(
        method, f"/atlassian/rest/api/3/project/{key}/role/{role_id}", headers=headers, content=body
    )
    assert r.status_code == status, r.text
    if status in (400, 415):
        assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
        assert r.json()["detail"] == answer
        if "%" not in role_id:
            assert r.json()["instance"] == f"/rest/api/3/project/{key}/role/{role_id}"
    elif status == 200:
        assert r.json()["id"] == answer
    elif status == 406:
        assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
    elif answer is not None:
        assert r.headers["content-type"] == "application/json;charset=UTF-8"
        assert r.content == answer
        realm = 'OAuth realm="http%3A%2F%2Ftestserver"' if status == 401 else None
        assert r.headers.get("www-authenticate") == realm
    else:
        assert r.json()["errorMessages"] == [f"No project could be found with key '{key}'."]


def test_jira_role_declares_its_id_as_the_integer_the_document_does(client):
    """The route reads the id as text so that it can answer real's 400s itself; the schema keeps
    the integer Jira's document declares."""
    op = client.app.openapi()["paths"]["/atlassian/rest/api/3/project/{key}/role/{role_id}"]["get"]
    (role_id,) = [p for p in op["parameters"] if p["name"] == "role_id"]
    assert role_id["schema"]["type"] == "integer"


def test_jira_role_list_links_the_role_its_read_answers(client, admin_h):
    """The list names one role and links it by the project's id
    (``backlot.routers.atlassian._jira_project_id``) and the role id
    (``backlot.routers.atlassian._JIRA_ROLE``) the role read answers 200 for, in the shape
    ``backlot.routers.atlassian.jira_project_role`` gives and with the project group's members as
    its actors. The read by the project's key answers the same body, its `self` the link by id. An
    id no project has is the project's 404. A function of its own because it follows a link the
    list emits."""
    key = synth.jira_project_key("payments")
    projects = client.get("/atlassian/rest/api/3/project/search", headers=admin_h).json()
    (project_id,) = [p["id"] for p in projects["values"] if p["key"] == key]
    listed = client.get(f"/atlassian/rest/api/3/project/{key}/role", headers=admin_h).json()
    assert list(listed) == ["Users"]
    path = urlsplit(listed["Users"]).path
    assert path == f"/rest/api/3/project/{project_id}/role/10002"
    role = client.get(f"/atlassian{path}", headers=admin_h).json()
    assert list(role) == ["self", "name", "id", "description", "actors", "scope"]
    assert role["self"] == listed["Users"]
    assert (role["id"], role["name"]) == (10002, "Users")
    assert role["description"]
    assert role["scope"] == {"type": "PROJECT", "project": {"id": project_id}}
    actors = role["actors"]
    assert [actor["id"] for actor in actors] == list(range(10000, 10000 + len(actors)))
    assert len(actors) > 1
    assert {actor["type"] for actor in actors} == {"atlassian-user-role-actor"}
    by_key = client.get(f"/atlassian/rest/api/3/project/{key}/role/10002", headers=admin_h).json()
    assert by_key["self"] == listed["Users"]
    assert by_key == role
    other = str(int(project_id) + 1)
    r = client.get(f"/atlassian/rest/api/3/project/{other}/role", headers=admin_h)
    assert (r.status_code, r.json()["errorMessages"]) == (
        404,
        [f"No project could be found with id '{other}'."],
    )


# --- how a query parameter is READ: conversion, range, repetition -------------------------

# The two products refuse a type-conversion failure in DIFFERENT envelopes, as measured at
# ``errors.atlassian.integer_conversion_failure``: Jira answers RFC 7807 on
# `application/problem+json`, Confluence its own two members
# (``errors.atlassian._confluence_envelope``) carrying a raw Java exception string on a bare
# `application/json`.


# the path a refusal echoes, as `_echoed_path` gives it: each value with no trailing slash, and
# each spelling of the key with one too
_INTEGER_REFUSALS = [
    (*row, slash)
    for row in [
        ("maxResults", "abc", "PAY-7"),
        ("maxResults", "\x0babc", "PAY-7"),
        ("startAt", "abc", "PAY-7"),
        ("maxResults", "1.5", "PAY-7"),
        # where Python's own int() reads 10
        ("maxResults", "1_0", "PAY-7"),
        # a hex spelling just past each parameter's own width
        ("maxResults", "0x80000000", "PAY-7"),
        ("maxResults", "-0x80000001", "PAY-7"),
        ("startAt", "0x8000000000000000", "PAY-7"),
        # what `parseNumber` refuses: a `+` ahead of a prefix, a prefix with nothing or a sign or a
        # non-hex digit after it, a prefix past a leading zero, U+0085 (Python's whitespace and not
        # Java's), a non-breaking space after the prefix, and a digit past U+FFFF
        *[
            ("maxResults", value, "PAY-7")
            for value in (
                "+0x2",
                "+#2",
                "0x",
                "#",
                "-0x",
                "-#",
                "0x-2",
                "0x+2",
                "#-2",
                "-0x-2",
                "0xZ",
                "-0xZ",
                "#Z",
                "0x2Z",
                "0x1_0",
                "00x2",
                "x2",
                "\x852",
                "2\x85",
                "0x\xa02",
                "\U0001d7d0",
            )
        ],
        # the width is per PARAMETER: `maxResults` is a Java int, `startAt` a Java long, and each
        # is refused just past its own boundary and answered 200 just inside it (below)
        ("maxResults", "2147483648", "PAY-7"),
        ("maxResults", "-2147483649", "PAY-7"),
        ("maxResults", "9223372036854775807", "PAY-7"),
        ("startAt", "9223372036854775808", "PAY-7"),
        ("startAt", "-9223372036854775809", "PAY-7"),
        # escapes in the key ``errors.atlassian.echoed_spelling`` keeps as sent
        ("maxResults", "abc", "A%20B"),
        ("maxResults", "abc", "A%3FB"),
        ("maxResults", "abc", "A%23B"),
    ]
    for slash in ("", "/")
    if not slash or row[:2] == ("maxResults", "abc")
]
assert sum(slash == "/" for *_, slash in _INTEGER_REFUSALS) == 4


@pytest.mark.parametrize("param,value,key,slash", _INTEGER_REFUSALS)
def test_jira_refuses_an_integer_parameter_it_cannot_convert(paged, param, value, key, slash):
    client, h = paged
    r = client.get(
        f"/atlassian/rest/api/3/issue/{key}/comment{slash}?{param}={quote(value, safe='')}",
        headers=h,
    )
    assert r.status_code == 400, r.text
    assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
    assert r.json() == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "detail": f"Failed to convert '{param}' with value: '{value}'",
        "instance": f"/rest/api/3/issue/{key}/comment{slash}",
    }
    if "\x0b" in value:
        # the row holding a control character, whose `\\u` escape real writes in upper-case hex
        assert rb"'\u000Babc'" in r.content
        assert rb"\u000b" not in r.content


@pytest.mark.parametrize(
    "query,want",
    [
        # an EMPTY value is not a conversion failure on either product -- it reads as absent
        ("maxResults=", (0, 100)),
        # a leading `+` and surrounding whitespace are both accepted
        ("maxResults=%2B3", (0, 3)),
        ("maxResults=%203%20", (0, 3)),
        # internal whitespace is REMOVED, not just trimmed -- `3 4` is thirty-four
        ("maxResults=3%204", (0, 34)),
        # Unicode digits, not ASCII's: U+0663 is ARABIC-INDIC DIGIT THREE
        ("maxResults=%D9%A3", (0, 3)),
        # whitespace and nothing else reads as absent HERE -- Confluence refuses the same value,
        # see test_confluence_refuses_a_whitespace_only_value_where_jira_reads_it_as_absent
        ("maxResults=%20", (0, 100)),
        ("maxResults=%09", (0, 100)),
        # just inside each parameter's own width
        ("maxResults=2147483647", (0, 100)),
        ("startAt=9223372036854775807", (9223372036854775807, 100)),
        ("startAt=-9223372036854775808", (0, 100)),
        # Spring's `parseNumber`: `0x`, `0X` or `#` after an optional `-` is hex, and a leading
        # zero is still decimal
        ("maxResults=0x2", (0, 2)),
        ("maxResults=0X2", (0, 2)),
        ("maxResults=%232", (0, 2)),
        ("maxResults=-0x2", (0, 1)),
        ("startAt=-0x2", (0, 100)),
        ("startAt=0xA", (10, 100)),
        ("maxResults=010", (0, 10)),
        ("startAt=" + "0" * 5000 + "2", (2, 100)),
        # a hex digit is `Character.digit`'s: U+0662 and the full-width U+FF41
        ("maxResults=0x%D9%A2", (0, 2)),
        ("maxResults=0x%EF%BD%81", (0, 10)),
        # whitespace is removed before the prefix is read, wherever it sits
        ("maxResults=%200x2%20", (0, 2)),
        ("maxResults=0x%202", (0, 2)),
        ("maxResults=0x%E2%80%832", (0, 2)),
        # the hex boundaries of each parameter's own width
        ("maxResults=0x7fffffff", (0, 100)),
        ("maxResults=-0x80000000", (0, 1)),
        ("startAt=0x80000000", (2147483648, 100)),
        ("startAt=0x7fffffffffffffff", (9223372036854775807, 100)),
    ],
)
def test_jira_takes_the_integer_spellings_the_real_api_takes(paged, query, want):
    client, h = paged
    r = client.get(f"/atlassian/rest/api/3/issue/PAY-7/comment?{query}", headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["startAt"], d["maxResults"]) == want


@pytest.mark.parametrize(
    "query,want",
    [
        # an integer takes the FIRST value and ignores the rest -- not the last, which is what
        # Starlette's `QueryParams.get` returns
        ("startAt=3&startAt=5", (3, 100)),
        ("startAt=5&startAt=abc", (5, 100)),
        ("maxResults=1&maxResults=2", (0, 1)),
        ("startAt=&startAt=5", (0, 100)),
        ("maxResults=0x2&maxResults=3", (0, 2)),
        ("maxResults=3&maxResults=0x2", (0, 3)),
    ],
)
def test_jira_reads_the_first_of_a_repeated_integer_parameter(paged, query, want):
    client, h = paged
    r = client.get(f"/atlassian/rest/api/3/issue/PAY-7/comment?{query}", headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    assert (d["startAt"], d["maxResults"]) == want


def test_jira_reports_the_whole_array_when_the_first_repeated_value_will_not_convert(paged):
    """Measured: `?startAt=abc&startAt=5` is refused and the value real names is the ARRAY, as a
    Java `toString` — `'[Ljava.lang.String;@5edeadf5'`. The trailing identity hash differs per
    request, so the shape is reproduced and the hash is not a promise."""
    client, h = paged
    r = client.get("/atlassian/rest/api/3/issue/PAY-7/comment?startAt=abc&startAt=5", headers=h)
    assert r.status_code == 400, r.text
    assert re.fullmatch(
        r"Failed to convert 'startAt' with value: '\[Ljava\.lang\.String;@[0-9a-f]+'",
        r.json()["detail"],
    ), r.json()["detail"]


@pytest.mark.parametrize(
    "query", ["orderBy=bogus&orderBy=created", "orderBy=created&orderBy=bogus"]
)
def test_jira_comma_joins_a_repeated_string_parameter_before_validating_it(paged, query):
    """Measured: a repeated STRING parameter is joined with a comma and validated as one string, so
    `bogus,created` is refused in BOTH orders — where reading the last value alone answers 200 to
    whichever ordering puts the valid spelling second."""
    client, h = paged
    r = client.get(f"/atlassian/rest/api/3/issue/PAY-7/comment?{query}", headers=h)
    assert r.status_code == 400, r.text
    assert "bogus" in r.json()["errorMessages"][0]


@pytest.mark.parametrize("slash", ["", "/"])
@pytest.mark.parametrize(
    "param,value",
    [("maxResults", "abc"), ("fieldsByKeys", "x"), ("failFast", "x"), ("reconcileIssues", "a")],
)
def test_jira_search_refuses_a_parameter_it_cannot_convert(client, admin_h, slash, param, value):
    r = client.get(f"/atlassian/rest/api/3/search/jql{slash}?{param}={value}", headers=admin_h)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == f"Failed to convert '{param}' with value: '{value}'"
    assert r.json()["instance"] == f"/rest/api/3/search/jql{slash}"


_ANY_PROJECT = "jql=project%20is%20not%20EMPTY"
_BOUNDED = f"{_ANY_PROJECT}&maxResults=1"
_RECONCILE_TOO_MANY = {
    "errorMessages": ["The max number of issues to reconcile is 50."],
    "errors": {},
}


def _ids(n: int) -> str:
    """``n`` distinct `reconcileIssues` values, as a query string."""
    return "&".join(f"reconcileIssues={10000 + i}" for i in range(n))


_SEARCH_GET_ROWS = [
    # fieldsByKeys: the first value, Java's trim off it, matched in any case
    (f"{_BOUNDED}&fieldsByKeys=true", None),
    (f"{_BOUNDED}&fieldsByKeys=TRUE", None),
    (f"{_BOUNDED}&fieldsByKeys=False", None),
    (f"{_BOUNDED}&fieldsByKeys=yes", None),
    (f"{_BOUNDED}&fieldsByKeys=ON", None),
    (f"{_BOUNDED}&fieldsByKeys=no", None),
    (f"{_BOUNDED}&fieldsByKeys=off", None),
    (f"{_BOUNDED}&fieldsByKeys=1", None),
    (f"{_BOUNDED}&fieldsByKeys=0", None),
    (f"{_BOUNDED}&fieldsByKeys=", None),
    (f"{_BOUNDED}&fieldsByKeys=%20true", None),
    (f"{_BOUNDED}&fieldsByKeys=true%20", None),
    (f"{_BOUNDED}&fieldsByKeys=%01true", None),
    (f"{_BOUNDED}&fieldsByKeys=true%1F", None),
    (f"{_BOUNDED}&fieldsByKeys=ye%C5%BF", None),
    (f"{_BOUNDED}&fieldsByKeys=yes&fieldsByKeys=x", None),
    (f"{_BOUNDED}&fieldsByKeys=yes&fieldsByKeys=%20", None),
    (f"{_BOUNDED}&fieldsByKeys=x", ("fieldsByKeys", "x")),
    (f"{_BOUNDED}&fieldsByKeys=null", ("fieldsByKeys", "null")),
    (f"{_BOUNDED}&fieldsByKeys=2", ("fieldsByKeys", "2")),
    (f"{_BOUNDED}&fieldsByKeys=y", ("fieldsByKeys", "y")),
    (f"{_BOUNDED}&fieldsByKeys=n", ("fieldsByKeys", "n")),
    (f"{_BOUNDED}&fieldsByKeys=%20", ("fieldsByKeys", " ")),
    (f"{_BOUNDED}&fieldsByKeys=%01", ("fieldsByKeys", "\x01")),
    (f"{_BOUNDED}&fieldsByKeys=tr%20ue", ("fieldsByKeys", "tr ue")),
    (f"{_BOUNDED}&fieldsByKeys=%C2%A0true", ("fieldsByKeys", "\xa0true")),
    (f"{_BOUNDED}&fieldsByKeys=%C2%85true", ("fieldsByKeys", "\x85true")),
    (f"{_BOUNDED}&fieldsByKeys=%E2%80%80true", ("fieldsByKeys", "\u2000true")),
    (f"{_BOUNDED}&fieldsByKeys=o%EF%AC%80", ("fieldsByKeys", "o\ufb00")),
    (f"{_BOUNDED}&fieldsByKeys=x&fieldsByKeys=yes", ("fieldsByKeys", None)),
    (f"{_BOUNDED}&fieldsByKeys=&fieldsByKeys=yes", ("fieldsByKeys", None)),
    # failFast: read by the same rule
    (f"{_BOUNDED}&failFast=TRUE", None),
    (f"{_BOUNDED}&failFast=", None),
    (f"{_BOUNDED}&failFast=%00true", None),
    (f"{_BOUNDED}&failFast=ye%C5%BF", None),
    (f"{_BOUNDED}&failFast=yes&failFast=x", None),
    (f"{_BOUNDED}&failFast=x", ("failFast", "x")),
    (f"{_BOUNDED}&failFast=null", ("failFast", "null")),
    (f"{_BOUNDED}&failFast=2", ("failFast", "2")),
    (f"{_BOUNDED}&failFast=%20", ("failFast", " ")),
    (f"{_BOUNDED}&failFast=%C2%A0true", ("failFast", "\xa0true")),
    (f"{_BOUNDED}&failFast=o%EF%AC%80", ("failFast", "o\ufb00")),
    (f"{_BOUNDED}&failFast=x&failFast=yes", ("failFast", None)),
    (f"{_BOUNDED}&failFast=&failFast=yes", ("failFast", None)),
    # reconcileIssues: every value, the blank ones passed over
    (f"{_BOUNDED}&reconcileIssues=1", None),
    (f"{_BOUNDED}&reconcileIssues=-1", None),
    (f"{_BOUNDED}&reconcileIssues=%2B1", None),
    (f"{_BOUNDED}&reconcileIssues=%201", None),
    (f"{_BOUNDED}&reconcileIssues=1%20", None),
    (f"{_BOUNDED}&reconcileIssues=1%202", None),
    (f"{_BOUNDED}&reconcileIssues=%D9%A1", None),
    (f"{_BOUNDED}&reconcileIssues=9223372036854775807", None),
    (f"{_BOUNDED}&reconcileIssues=-9223372036854775808", None),
    (f"{_BOUNDED}&reconcileIssues=0x10", None),
    (f"{_BOUNDED}&reconcileIssues=0X1F", None),
    (f"{_BOUNDED}&reconcileIssues=%2310", None),
    (f"{_BOUNDED}&reconcileIssues=-0x10", None),
    (f"{_BOUNDED}&reconcileIssues=-%2310", None),
    (f"{_BOUNDED}&reconcileIssues=010", None),
    (f"{_BOUNDED}&reconcileIssues=0x%202", None),
    (f"{_BOUNDED}&reconcileIssues=0x7fffffffffffffff", None),
    (f"{_BOUNDED}&reconcileIssues=-0x8000000000000000", None),
    (f"{_BOUNDED}&reconcileIssues=" + "0" * 5000 + "1", None),
    (f"{_BOUNDED}&reconcileIssues=", None),
    (f"{_BOUNDED}&reconcileIssues=%20", None),
    (f"{_BOUNDED}&reconcileIssues=1&reconcileIssues=2", None),
    (f"{_BOUNDED}&reconcileIssues=&reconcileIssues=1", None),
    (f"{_BOUNDED}&reconcileIssues=%20&reconcileIssues=1", None),
    (f"{_BOUNDED}&reconcileIssues=a", ("reconcileIssues", "a")),
    (f"{_BOUNDED}&reconcileIssues=1.5", ("reconcileIssues", "1.5")),
    (f"{_BOUNDED}&reconcileIssues=1%2C2", ("reconcileIssues", "1,2")),
    (f"{_BOUNDED}&reconcileIssues=1_0", ("reconcileIssues", "1_0")),
    (f"{_BOUNDED}&reconcileIssues=%C2%A01", ("reconcileIssues", "\xa01")),
    (f"{_BOUNDED}&reconcileIssues=%011", ("reconcileIssues", "\x011")),
    (f"{_BOUNDED}&reconcileIssues=%2B0x2", ("reconcileIssues", "+0x2")),
    (f"{_BOUNDED}&reconcileIssues=0x", ("reconcileIssues", "0x")),
    (f"{_BOUNDED}&reconcileIssues=-0x", ("reconcileIssues", "-0x")),
    (f"{_BOUNDED}&reconcileIssues=0x-2", ("reconcileIssues", "0x-2")),
    (f"{_BOUNDED}&reconcileIssues=0xZ", ("reconcileIssues", "0xZ")),
    (f"{_BOUNDED}&reconcileIssues=%C2%852", ("reconcileIssues", "\x852")),
    (f"{_BOUNDED}&reconcileIssues=0x%C2%A02", ("reconcileIssues", "0x\xa02")),
    (f"{_BOUNDED}&reconcileIssues=%F0%9D%9F%90", ("reconcileIssues", "\U0001d7d0")),
    (
        f"{_BOUNDED}&reconcileIssues=0x8000000000000000",
        ("reconcileIssues", "0x8000000000000000"),
    ),
    (f"{_BOUNDED}&reconcileIssues=0xZ&reconcileIssues=3", ("reconcileIssues", None)),
    # maxResults: an int, read by the same rule, and then held to its range
    (f"{_ANY_PROJECT}&maxResults=0x2", None),
    (f"{_ANY_PROJECT}&maxResults=%232", None),
    (f"{_ANY_PROJECT}&maxResults=0x%EF%BD%81", None),
    (f"{_ANY_PROJECT}&maxResults=-0x2", errors_atlassian.max_results_out_of_range().body),
    (f"{_ANY_PROJECT}&maxResults=0x7fffffff", errors_atlassian.max_results_out_of_range().body),
    (f"{_ANY_PROJECT}&maxResults=0x80000000", ("maxResults", "0x80000000")),
    (f"{_ANY_PROJECT}&maxResults=-0x80000001", ("maxResults", "-0x80000001")),
    (f"{_ANY_PROJECT}&maxResults=%2B0x2", ("maxResults", "+0x2")),
    (f"{_ANY_PROJECT}&maxResults=0x%C2%A02", ("maxResults", "0x\xa02")),
    (
        f"{_BOUNDED}&reconcileIssues=9223372036854775808",
        ("reconcileIssues", "9223372036854775808"),
    ),
    (
        f"{_BOUNDED}&reconcileIssues=-9223372036854775809",
        ("reconcileIssues", "-9223372036854775809"),
    ),
    (f"{_BOUNDED}&reconcileIssues=1&reconcileIssues=a", ("reconcileIssues", None)),
    (f"{_BOUNDED}&reconcileIssues=a&reconcileIssues=1", ("reconcileIssues", None)),
    (
        f"{_BOUNDED}&reconcileIssues=1&reconcileIssues=9223372036854775808",
        ("reconcileIssues", None),
    ),
    # two refusals at once: the one real names
    (f"{_ANY_PROJECT}&maxResults=abc&fieldsByKeys=x", ("maxResults", "abc")),
    (f"{_ANY_PROJECT}&fieldsByKeys=x&maxResults=abc", ("maxResults", "abc")),
    (f"{_ANY_PROJECT}&reconcileIssues=a&maxResults=abc", ("maxResults", "abc")),
    (f"{_BOUNDED}&reconcileIssues=a&fieldsByKeys=x", ("fieldsByKeys", "x")),
    (f"{_ANY_PROJECT}&fieldsByKeys=x&nextPageToken=bogus", ("fieldsByKeys", "x")),
    (f"{_ANY_PROJECT}&reconcileIssues=a&maxResults=0", ("reconcileIssues", "a")),
    (f"{_ANY_PROJECT}&maxResults=abc&failFast=x", ("maxResults", "abc")),
    (f"{_ANY_PROJECT}&failFast=x&maxResults=abc", ("maxResults", "abc")),
    (f"{_BOUNDED}&failFast=x&fieldsByKeys=x", ("fieldsByKeys", "x")),
    (f"{_BOUNDED}&failFast=x&reconcileIssues=a", ("failFast", "x")),
    (f"{_BOUNDED}&reconcileIssues=a&failFast=x", ("failFast", "x")),
    (f"{_ANY_PROJECT}&failFast=x&nextPageToken=bogus", ("failFast", "x")),
    (f"{_ANY_PROJECT}&failFast=x&maxResults=0", ("failFast", "x")),
    ("failFast=x", ("failFast", "x")),
    # the cap: more than 50 values, a blank one counted, after the conversions and the page
    # token and before the range and the unbounded JQL
    (f"{_BOUNDED}&{_ids(50)}", None),
    (f"{_BOUNDED}&{_ids(49)}&reconcileIssues=", None),
    (f"{_BOUNDED}&{_ids(51)}", _RECONCILE_TOO_MANY),
    (f"{_BOUNDED}&" + "&".join(["reconcileIssues=1"] * 51), _RECONCILE_TOO_MANY),
    (f"{_BOUNDED}&{_ids(50)}&reconcileIssues=", _RECONCILE_TOO_MANY),
    (f"{_BOUNDED}&{_ids(50)}&reconcileIssues=%20", _RECONCILE_TOO_MANY),
    (f"{_BOUNDED}&{_ids(50)}&reconcileIssues=a", ("reconcileIssues", None)),
    (f"{_BOUNDED}&fieldsByKeys=x&{_ids(51)}", ("fieldsByKeys", "x")),
    (f"{_BOUNDED}&failFast=x&{_ids(51)}", ("failFast", "x")),
    (f"{_BOUNDED}&failFast=yes&{_ids(51)}", _RECONCILE_TOO_MANY),
    (f"{_ANY_PROJECT}&maxResults=abc&{_ids(51)}", ("maxResults", "abc")),
    (f"{_ANY_PROJECT}&nextPageToken=bogus&{_ids(51)}", errors_atlassian.bad_page_token().body),
    (f"{_ANY_PROJECT}&maxResults=0&{_ids(51)}", _RECONCILE_TOO_MANY),
    (_ids(51), _RECONCILE_TOO_MANY),
]


def _search_get(client, admin_h, query, named):
    """Real's answers to the GET form, for the rules `_bool_param` and `_jira_long_list_param`
    describe and the cap on `reconcileIssues`: ``named`` is the parameter a 400 names and the value
    it names as sent, or ``None`` where the parameter repeats and the 400 names the array (see
    `test_jira_reports_the_whole_array_when_the_first_repeated_value_will_not_convert`), or the
    whole body of a 400 that names no parameter. A row without one is served."""
    r = client.get(f"/atlassian/rest/api/3/search/jql?{query}", headers=admin_h)
    if named is None:
        assert r.status_code == 200, r.text
        return
    if isinstance(named, dict):
        assert (r.status_code, r.json()) == (400, named), r.text
        assert r.headers["content-type"] == "application/json;charset=UTF-8"
        return
    param, shown = named
    assert r.status_code == 400, r.text
    assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
    body = r.json()
    detail = body.pop("detail")
    if shown is None:
        assert re.fullmatch(
            rf"Failed to convert '{param}' with value: '\[Ljava\.lang\.String;@[0-9a-f]+'", detail
        ), detail
    else:
        assert detail == f"Failed to convert '{param}' with value: '{shown}'"
    assert body == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "instance": "/rest/api/3/search/jql",
    }


def test_jira_search_get_reads_fields_by_keys_fail_fast_and_reconcile_issues(client, admin_h):
    assert _failures(_search_get, _SEARCH_GET_ROWS, client, admin_h) == {}


@pytest.mark.parametrize("param", ["limit", "start"])
def test_confluence_refuses_an_integer_parameter_it_cannot_convert(client, admin_h, param):
    """Confluence's own envelope, not Jira's: two keys, a bare `application/json`, and the raw
    Java exception string real puts in `message`."""
    r = client.get(f"/atlassian/wiki/rest/api/content?{param}=abc", headers=admin_h)
    assert r.status_code == 400, r.text
    assert r.headers["content-type"] == "application/json"
    assert r.json() == {
        "statusCode": 400,
        "message": (
            "org.springframework.web.method.annotation.MethodArgumentTypeMismatchException: "
            "Failed to convert value of type 'java.lang.String' to required type 'int'; "
            'nested exception is java.lang.NumberFormatException: For input string: "abc"'
        ),
    }


def test_jira_json_carries_the_charset_real_sends_and_confluence_does_not(client, admin_h):
    """Measured on a live Atlassian Cloud site, 2026-09-15 and 2026-09-18: Jira answers
    `application/json;charset=UTF-8` on its 200s, a 404 under either mount and a plain 400, and the
    bare `application/json` on the one 403 this server answers, the gateway's for a bearer it cannot
    read. Confluence answers the bare type on every JSON body measured, whose statuses and dates
    ``errors.atlassian.json_media_type`` lists. The RFC 7807 refusals keep
    `application/problem+json`, which the middleware never touches. The spelling is pinned here
    rather than read from the constant, so a reformat into GitHub's
    `application/json; charset=utf-8` is caught in the file a reader of the Jira rule opens."""
    jira, bare = "application/json;charset=UTF-8", "application/json"
    assert errors_atlassian.JIRA_JSON_MEDIA_TYPE == jira
    unreadable = {"Authorization": "Bearer usr-nope"}
    cells = [
        ("/atlassian/rest/api/3/serverInfo", admin_h, 200, jira),
        ("/atlassian/rest/api/2/serverInfo", {}, 200, jira),
        ("/atlassian/rest/api/3/project/search", admin_h, 200, jira),
        ("/atlassian/rest/api/3/issue/NOPE-999999", admin_h, 404, jira),
        ("/atlassian/rest/api/2/issue/NOPE-999999", admin_h, 404, jira),
        ("/atlassian/rest/api/3/issue/PAY-7/comment?orderBy=bogus", admin_h, 400, jira),
        (
            "/atlassian/rest/api/3/search/jql?maxResults=abc",
            admin_h,
            400,
            errors_atlassian.PROBLEM_JSON,
        ),
        ("/atlassian/rest/api/3/serverInfo", unreadable, 403, bare),
        ("/atlassian/rest/api/3/project/search", unreadable, 403, bare),
        ("/atlassian/wiki/rest/api/space", admin_h, 200, bare),
        ("/atlassian/wiki/rest/api/search?cql=type=page", admin_h, 200, bare),
        ("/atlassian/wiki/rest/api/space/NOPESUCHSPACE", admin_h, 404, bare),
        ("/atlassian/wiki/rest/api/content/999999999", admin_h, 404, bare),
        ("/atlassian/wiki/rest/api/space", {}, 403, bare),
    ]
    for path, headers, status, ctype in cells:
        r = client.get(path, headers=headers)
        assert (r.status_code, r.headers["content-type"]) == (status, ctype), path
    # the OpenAPI document still keys the JSON body as `application/json`, as real's own spec does:
    # the charset is on the wire, not in the contract `backlot diff` compares
    op = client.get("/openapi.json").json()["paths"]["/atlassian/rest/api/3/serverInfo"]["get"]
    assert list(op["responses"]["200"]["content"]) == ["application/json"]


def test_confluence_names_the_comma_join_when_a_repeated_value_will_not_convert(client, admin_h):
    """Where Jira renders the array as a Java `toString`, Confluence renders it as the comma-join
    and reports the array's own type."""
    r = client.get("/atlassian/wiki/rest/api/content?limit=abc&limit=2", headers=admin_h)
    assert r.status_code == 400, r.text
    assert "'java.lang.String[]'" in r.json()["message"]
    assert 'For input string: "abc,2"' in r.json()["message"]


def test_confluence_refuses_a_negative_limit_where_jira_clamps_one(client, admin_h):
    """The products disagree and both are measured: Jira answers 200 with `startAt: 0` for
    `?startAt=-5`, Confluence refuses. Unclamped, `-1` reaches SQLite, which reads a negative
    `LIMIT` as NO limit — so the answer was the whole collection, the opposite of the ask."""
    r = client.get("/atlassian/wiki/rest/api/content?limit=-1", headers=admin_h)
    assert r.status_code == 400, r.text
    assert r.json() == {
        "statusCode": 400,
        "message": "java.lang.IllegalArgumentException: limit cannot be less than zero",
    }


# The bounds and the envelope every paged Confluence listing answers, measured 2026-09-22 against a
# live Cloud site whose `content` listing holds 9 items, `space` 3, and one page 2 children.

_CAPS = [
    ("content", None, 1001, 1000),
    ("content", None, 2147483647, 1000),
    ("space", None, 1001, 1000),
    ("space", None, 5000, 1000),
    ("child/comment", "comment", 1001, 1000),
    ("label", "label", 1001, 200),
    ("child/page", "child", 1001, 1001),
    ("child/attachment", "attachment", 1001, 1001),
]


@pytest.mark.parametrize("route, kind, sent, want", _CAPS, ids=[f"{r[0]}-{r[2]}" for r in _CAPS])
def test_confluence_caps_limit_where_real_caps_it(client, admin_h, route, kind, sent, want):
    """Each cap :func:`backlot.routers.atlassian._confluence_page_params` records, on its own
    route. A value above the cap is answered with the cap, not refused."""
    if kind is None:
        path = f"/atlassian/wiki/rest/api/{route}"
    else:
        cid = client.get("/atlassian/wiki/rest/api/content?limit=1", headers=admin_h).json()[
            "results"
        ][0]["id"]
        path = f"/atlassian/wiki/rest/api/content/{cid}/{route}"
    r = client.get(f"{path}?limit={sent}", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json()["limit"] == want


_DEFAULTS = [
    ("content", 25),
    ("space", 25),
    ("child/page", 25),
    ("child/comment", 25),
    ("child/attachment", 50),
    ("label", 200),
]


@pytest.mark.parametrize("route, want", _DEFAULTS)
def test_confluence_each_listing_answers_its_own_default_limit(client, admin_h, route, want):
    """Measured: the `limit` each listing answers when none is sent."""
    api = "/atlassian/wiki/rest/api"
    if route in ("content", "space"):
        path = f"{api}/{route}"
    else:
        cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
        path = f"{api}/content/{cid}/{route}"
    assert client.get(path, headers=admin_h).json()["limit"] == want


def test_confluence_content_refuses_a_start_above_the_bound_where_space_serves_one(client, admin_h):
    """Measured: `content?start=100001` is a 400 carrying the `data` object Confluence's service
    layer adds, `start=100000` a 200 with an empty page, and `space?start=100001` a 200 — the bound
    is `content`'s alone."""
    api = "/atlassian/wiki/rest/api"
    ok = client.get(f"{api}/content?start=100000&limit=1", headers=admin_h)
    assert ok.status_code == 200 and ok.json()["size"] == 0
    refused = client.get(f"{api}/content?start=100001&limit=1", headers=admin_h)
    assert refused.status_code == 400
    body = refused.json()
    assert sorted(body) == ["data", "message", "statusCode"]
    assert body["data"] == {"authorized": True, "valid": True, "errors": [], "successful": True}
    assert "Start of this size is no longer supported" in body["message"]
    assert client.get(f"{api}/space?start=100001", headers=admin_h).status_code == 200


_PAGED = ["content", "space", "child/page", "child/comment", "child/attachment", "label"]


@pytest.mark.parametrize("route", _PAGED)
def test_confluence_every_paged_listing_answers_base_context_and_self(client, admin_h, route):
    """Measured: all three ride every page, `context` is `/wiki`, and `self` is the request's URL
    with `limit`, `start` and the markers removed and every other parameter kept."""
    api = "/atlassian/wiki/rest/api"
    if route in ("content", "space"):
        path = f"{api}/{route}"
    else:
        cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
        path = f"{api}/content/{cid}/{route}"
    links = client.get(f"{path}?limit=1&start=0&bogus=x", headers=admin_h).json()["_links"]
    assert links["context"] == "/wiki"
    assert links["base"].endswith("/wiki")
    assert links["self"].endswith(path.replace("/atlassian", "") + "?bogus=x"), links["self"]


@pytest.mark.parametrize(
    "route, zero_refused",
    [
        ("content", None),
        ("child/page", None),
        ("child/comment", None),
        ("label", "java.lang.IllegalArgumentException: null"),
    ],
)
def test_confluence_listings_read_limit_and_start(client, admin_h, route, zero_refused):
    """Measured: each reads both, so `?limit=0` is an empty page whose `next` names the page it is
    on, or on `label` the 400 of :func:`backlot.errors.atlassian.zero_limit_not_allowed`; `?start=1`
    carries a `prev`; and a `start` past the collection answers a `prev` and no `next`."""
    api = "/atlassian/wiki/rest/api"
    path = f"{api}/content"
    if route != "content":
        holder = None
        for page in client.get(f"{api}/content?limit=100", headers=admin_h).json()["results"]:
            if client.get(f"{api}/content/{page['id']}/{route}", headers=admin_h).json()["size"]:
                holder = page["id"]
                break
        assert holder, f"the bundled corpus holds no {route} row to page"
        path = f"{api}/content/{holder}/{route}"
    zero = client.get(f"{path}?limit=0", headers=admin_h)
    if zero_refused:
        assert zero.status_code == 400
        assert zero.json() == {"statusCode": 400, "message": zero_refused}
    else:
        assert zero.status_code == 200, zero.text
        assert zero.json()["limit"] == 0 and zero.json()["size"] == 0
        assert zero.json()["_links"]["next"].endswith("next=true&limit=0&start=0")
    second = client.get(f"{path}?limit=1&start=1", headers=admin_h)
    assert second.status_code == 200, second.text
    assert second.json()["start"] == 1 and second.json()["limit"] == 1
    assert second.json()["_links"]["prev"].endswith("prev=true&limit=1&start=0")
    past = client.get(f"{path}?limit=1&start=99999", headers=admin_h).json()["_links"]
    assert "next" not in past and "prev" in past


# (the request after `/wiki/rest/api`, the page link it answers, that link, the `self` after
# `/wiki/rest/api`), with `{hb}` and `{po}` read from `_SPACE_KEYS`; a row whose page answers no
# page link has `None` for both
_CARRIED_ROWS = [
    (
        "/content?limit=1&bogus=x",
        "next",
        "/rest/api/content?next=true&limit=1&start=1&bogus=x",
        "/content?bogus=x",
    ),
    (
        "/space?spaceKey={po}&start=1",
        "prev",
        "/rest/api/space?spaceKey={po}&prev=true&limit=1&start=0",
        "/space?spaceKey={po}",
    ),
    (
        "/space?expand=description&spaceKey={po},{hb}&limit=1",
        "next",
        "/rest/api/space?spaceKey={po},{hb}&next=true&expand=description&limit=1&start=1",
        "/space?spaceKey={po},{hb}&expand=description",
    ),
    (
        "/space?spaceKey={po}&spaceKey={hb}&expand=description&limit=1&start=1",
        "prev",
        "/rest/api/space?spaceKey={po}&spaceKey={hb}&expand=description&prev=true&limit=1&start=0",
        "/space?spaceKey={po}&spaceKey={hb}&expand=description",
    ),
    (
        "/content?expand=version,space&limit=1",
        "next",
        "/rest/api/content?next=true&expand=version,space&limit=1&start=1",
        "/content?expand=version,space",
    ),
    (
        "/content?expand=version%2cspace&limit=1",
        "next",
        "/rest/api/content?next=true&expand=version%2cspace&limit=1&start=1",
        "/content?expand=version%2cspace",
    ),
    (
        "/space?expand=version%2Cspace&limit=1&start=1",
        "prev",
        "/rest/api/space?expand=version%2Cspace&prev=true&limit=1&start=0",
        "/space?expand=version%2Cspace",
    ),
    (
        "/content?limit=1&bogus=a+b,%7E~;&flag&&=x",
        "next",
        "/rest/api/content?next=true&limit=1&start=1&bogus=a+b,%7E~;&flag=",
        "/content?bogus=a+b,%7E~;&flag=",
    ),
    (
        "/space?l%69mit=1",
        "next",
        "/rest/api/space?next=true&limit=1&start=1&l%69mit=1",
        "/space?l%69mit=1",
    ),
    (
        "/space?limit=1&next=true&start=1",
        "prev",
        "/rest/api/space?prev=true&limit=1&start=0",
        "/space",
    ),
    (
        "/space?limit=1&start=1&prev=x",
        "prev",
        "/rest/api/space?prev=true&limit=1&start=0",
        "/space",
    ),
    (
        "/content?%65xpand=version,space&limit=1",
        "next",
        "/rest/api/content?next=true&limit=1&start=1&%65xpand=version,space",
        "/content?%65xpand=version,space",
    ),
    (
        "/content?limit=1&bogus=a=b",
        "next",
        "/rest/api/content?next=true&limit=1&start=1&bogus=a=b",
        "/content?bogus=a=b",
    ),
    (
        "/content?type=page&expand=history&spaceKey={po}&limit=0",
        "next",
        "/rest/api/content?spaceKey={po}&next=true&expand=history&limit=0&start=0&type=page",
        "/content?spaceKey={po}&expand=history&type=page",
    ),
    (
        "/content?orderby=title&postingDay=2026-01-01&type=page&expand=history&spaceKey={po}"
        "&limit=1&start=1",
        "prev",
        "/rest/api/content?spaceKey={po}&expand=history&prev=true&postingDay=2026-01-01&limit=1"
        "&start=0&orderby=title&type=page",
        "/content?spaceKey={po}&expand=history&postingDay=2026-01-01&orderby=title&type=page",
    ),
    (
        "/content?type=page&orderby=title&limit=0",
        "next",
        "/rest/api/content?next=true&limit=0&start=0&orderby=title&type=page",
        "/content?orderby=title&type=page",
    ),
    (
        "/content?status=current&limit=0",
        "next",
        "/rest/api/content?next=true&limit=0&start=0&status=current",
        "/content?status=current",
    ),
    (
        "/content?status=current&orderby=title&type=page&limit=1",
        "next",
        "/rest/api/content?next=true&limit=1&start=1&orderby=title&type=page&status=current",
        "/content?orderby=title&type=page&status=current",
    ),
    (
        "/content?spaceKey={po}&expand=history&orderby=title&type=page&status=current&limit=1"
        "&start=1",
        "prev",
        "/rest/api/content?spaceKey={po}&expand=history&prev=true&limit=1&start=0&orderby=title"
        "&type=page&status=current",
        "/content?spaceKey={po}&expand=history&orderby=title&type=page&status=current",
    ),
    (
        "/content?status=current&type=page&orderby=title&postingDay=2026-12-01&expand=history"
        "&spaceKey={po}&limit=1",
        None,
        None,
        "/content?spaceKey={po}&expand=history&postingDay=2026-12-01&orderby=title&type=page"
        "&status=current",
    ),
    (
        "/content?title=zzqq1820&type=page&orderby=title&status=current",
        None,
        None,
        "/content?orderby=title&title=zzqq1820&type=page&status=current",
    ),
    (
        "/content?title=Engineering%20Handbook&type=page&orderby=title&status=current&limit=0",
        "next",
        "/rest/api/content?next=true&limit=0&start=0&orderby=title&title=Engineering%20Handbook"
        "&type=page&status=current",
        "/content?orderby=title&title=Engineering%20Handbook&type=page&status=current",
    ),
]


@pytest.mark.parametrize("request_path, which, link, self_path", _CARRIED_ROWS)
def test_confluence_a_carried_parameter_is_spelt_and_placed_as_measured(
    client, admin_h, request_path, which, link, self_path
):
    """Each row's links as :func:`backlot.routers.atlassian._confluence_carried` spells and places
    their parameters."""
    api = "/atlassian/wiki/rest/api"
    links = client.get(api + request_path.format(**_SPACE_KEYS), headers=admin_h).json()["_links"]
    if which is None:
        assert "next" not in links and "prev" not in links
    else:
        assert links[which] == link.format(**_SPACE_KEYS)
    assert links["self"] == "http://testserver/wiki/rest/api" + self_path.format(**_SPACE_KEYS)


def test_confluence_label_serves_one_of_two_labels_and_a_next(client, admin_h):
    """`label` is the one listing the bundled corpus holds two rows for, so it is where a page
    smaller than the collection can be read: one row, and a `next` to the second."""
    api = "/atlassian/wiki/rest/api"
    holder = next(
        page["id"]
        for page in client.get(f"{api}/content?limit=100", headers=admin_h).json()["results"]
        if client.get(f"{api}/content/{page['id']}/label", headers=admin_h).json()["size"] > 1
    )
    page = client.get(f"{api}/content/{holder}/label?limit=1&start=0", headers=admin_h).json()
    assert page["size"] == 1 and page["limit"] == 1
    assert page["_links"]["next"].endswith("next=true&limit=1&start=1")


@pytest.mark.parametrize(
    "query, refused",
    [
        *[(f"prefix={p}", None) for p in ("global", "my", "team", "system", "", "%20global")],
        *[(f"prefix={p}", None) for p in ("%09global", "global,my", "my,team,system,global")],
        ("prefix=bogus", ["bogus"]),
        ("prefix=GLOBAL", ["GLOBAL"]),
        ("prefix=%20bogus", ["bogus"]),
        ("prefix=%20", [""]),
        ("prefix=global,bogus", ["global", "bogus"]),
        ("prefix=global%20,%20bogus", ["global", "bogus"]),
        ("prefix=global,", ["global", ""]),
        ("prefix=global&prefix=bogus", ["global", "bogus"]),
        ("prefix=bogus&prefix=global", ["bogus", "global"]),
        ("prefix=&prefix=bogus", ["", "bogus"]),
        # where the refusal sits among the others, as the comment in `confluence_labels` records
        ("prefix=bogus&limit=0", ["bogus"]),
        ("prefix=bogus&limit=-1&start=-1", ["bogus"]),
        ("prefix=bogus&limit=abc", "limit=abc"),
        ("prefix=bogus&start=abc", "start=abc"),
    ],
)
def test_confluence_label_reads_its_prefix_as_real_does(client, admin_h, query, refused):
    """Real's answers to `content/{id}/label?prefix=…`, the rule `_refuse_a_label_prefix`
    records: ``refused`` is the elements the 400 names, ``None`` a 200, or a query whose answer this
    one is."""
    api = "/atlassian/wiki/rest/api"
    cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
    r = client.get(f"{api}/content/{cid}/label?{query}", headers=admin_h)
    if refused is None:
        assert r.status_code == 200, r.text
    elif isinstance(refused, str):
        twin = client.get(f"{api}/content/{cid}/label?{refused}", headers=admin_h)
        assert (r.status_code, r.json()) == (400, twin.json())
    else:
        want = errors_atlassian.label_prefixes_not_converted(refused)
        assert (r.status_code, r.json()) == (400, want.body)


# (query, start, limit, prev) for a page holding no attachment, which every corpus page is
_ATTACHMENT_PAGES = [
    ("", 0, 50, None),
    ("limit=0", 0, 0, None),
    ("start=1", 1, 50, "prev=true&limit=1&start=0"),
    ("limit=0&start=1", 1, 0, "prev=true&limit=0&start=1"),
    ("start=100001", 100001, 50, "prev=true&limit=50&start=99951"),
]


@pytest.mark.parametrize("query, start, limit, prev", _ATTACHMENT_PAGES)
def test_confluence_child_attachment_is_the_empty_page_from_any_start(
    client, admin_h, query, start, limit, prev
):
    """Measured: no rows and no `next` at any `start` served, a `prev` from any `start` past 0, and
    no bound on `start` of the kind `content` has (where a page would end is what
    :func:`backlot.routers.atlassian._refuse_a_start_past_java_int` bounds)."""
    api = "/atlassian/wiki/rest/api"
    cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
    r = client.get(f"{api}/content/{cid}/child/attachment?{query}", headers=admin_h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["results"], body["size"], body["start"], body["limit"]) == ([], 0, start, limit)
    assert "next" not in body["_links"]
    if prev is None:
        assert "prev" not in body["_links"]
    else:
        assert body["_links"]["prev"].endswith(f"/child/attachment?{prev}")


@pytest.mark.parametrize("route", ["child/page", "child/comment", "child/attachment", "label"])
def test_confluence_child_listings_refuse_a_limit_they_cannot_convert(client, admin_h, route):
    """Measured: each answers Spring's two-key 400, the same body `content` gives."""
    api = "/atlassian/wiki/rest/api"
    cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
    r = client.get(f"{api}/content/{cid}/{route}?limit=abc", headers=admin_h)
    assert r.status_code == 400
    assert sorted(r.json()) == ["message", "statusCode"]
    assert "MethodArgumentTypeMismatchException" in r.json()["message"]


@pytest.fixture(scope="module")
def searchable(tmp_path_factory):
    """Four Confluence pages one CQL term matches, so a page of two leaves rows behind it: the
    bundled corpus matches two at most, where a page served ahead of the last one needs three."""
    settings = tiny_corpus(
        tmp_path_factory.mktemp("searchable"),
        [
            {
                "source_type": "confluence",
                "doc_id": f"cf-rollback-{n}",
                "space": "handbook",
                "title": f"Rollback {n}",
                "content": "rollback steps",
                "author_email": "a@x.com",
                "visibility": "public",
            }
            for n in range(4)
        ],
    )
    with client_for(settings, reload=True) as client:
        tok = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        yield client, {"Authorization": f"Bearer {tok}"}


_CQL = '/atlassian/wiki/rest/api/search?cql=text~"rollback"'


def _cursors(link: str) -> list[str]:
    return re.findall(r"cursor=([^&]*)", link)


def _named_row(token: str) -> str:
    """The content id a cursor names, read back out of its base64 payload."""
    payload = re.fullmatch(r"_t_(.+)_h_W10=", unquote(token)).group(1)
    return json.loads(base64.b64decode(payload))[0].strip()


def _token(
    row_id: str, *, real: bool = False, tab: bool = True, first: str = "{}", then: str = "[]"
) -> str:
    """A cursor naming ``row_id``, as this server spells one, or as real does, whose sort value goes
    on past the id; with ``tab=False``, the id alone, which names no row. ``first`` is the `_t_`
    part's text, `{}` standing for the list holding that value, and ``then`` the `_h_` part's."""
    value = ("\t" if tab else "") + row_id + (" mG3e:Saf>3LVt*JA@Ok1 cp" if real else "")
    t, h = (
        base64.b64encode(part.encode()).decode()
        for part in (first.format(json.dumps([value])), then)
    )
    return quote(f"_t_{t}_h_{h}", safe="")


_SCALE = "com.atlassian.confluence.api.service.exceptions.scale.SSStatusCodeException"
_REFUSED, _FAILED = (
    f"{_SCALE}: CQL was parsed but the search manager was unable to execute the search. Error "
    f"message: {_SCALE}: {failure}"
    for failure in (
        "There was an illegal request passed to XP-Search Aggregator API : HTTP/1.1 400 Bad Request",
        "There was an error returned from XP-Search Aggregator API: HTTP/1.1 500 Internal Server "
        "Error",
    )
)

_NEXT_PAST_INT = errors_atlassian.search_next_out_of_range().body
_ESCAPED_END_QUOTE = errors_atlassian.cql_escaped_end_quote('"a\\\\"').body
_NOT_PARSED_BODY = errors_atlassian.cql_not_parsed().body
_OPERATOR_BODY = errors_atlassian.cql_operator_not_supported(
    ">", "created", "<, <=, >, >=, =, !="
).body

# The CQL search's page over `searchable`'s four matches, by the rules `_cql_position`,
# `_cql_cursor`, `_cql_search_after`, `errors_atlassian.search_next_out_of_range` and the comment on
# `cursor` in `confluence_cql_search` record: the query after `_CQL`, where `{cN}` is a cursor this
# server spells naming match N, `{real1}` real's spelling of the one naming match 1 and `{bare1}`
# match 1's id with no tab in front, and the other `{…1}` are the cursor naming match 1 with the
# change the test's `tokens` spells out; then the matches served, or `(status, message)` for a
# refusal (the whole body where it carries more, `None` for none); then the match `next`'s cursor
# names, or `None` for no `next`.
# fmt: off
_CQL_PAGE_ROWS = [
    ("&limit=2", [0, 1], 1),
    ("&limit=0&start=3", [], 0),
    ("&limit=1&start=3", [0], 0),
    ("&limit=2&start=100001", [0, 1], 1),
    ("&limit=2&cursor={c1}", [2, 3], None),
    ("&limit=2&start=100001&cursor={c1}", [2, 3], None),
    ("&limit=2&cursor={real1}", [2, 3], None),
    ("&limit=2&cursor={bare1}", [0, 1], 1),
    ("&limit=1&cursor={c0}", [1], 1),
    ("&limit=0&cursor={c1}", [], 2),
    ("&limit=0&cursor={c2}", [], None),
    ("&limit=2&cursor={c3}", [], None),
    ("&limit=2&cursor=", [0, 1], 1),
    ("&limit=2&cursor", [0, 1], 1),
    ("&limit=2&cursor=&cursor={c1}", [0, 1], 1),
    ("&limit=2&cursor={c1}&cursor=", [2, 3], None),
    ("&limit=1&cursor={c1}&cursor={c2}", [2], 2),
    ("&limit=2&cursor=abc", (400, _REFUSED), None),
    ("%20and%20title%20~%20%22a%5C%5C%22&limit=2&cursor=abc", (400, _ESCAPED_END_QUOTE), None),
    ("%20and%20created%20%3E%20%22x%22&limit=2&cursor=abc", (400, _NOT_PARSED_BODY), None),
    ("%20and%20created%20%3E%2020260910&limit=2&cursor=abc", (400, _OPERATOR_BODY), None),
    ("&limit=2&cursor=_t_WyJcdDEiXQ%3D%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=WyJcdDEiXQ%3D%3D_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_WyJcdDEiXQ%3D%3D_h_abc", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_%21%21%21_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_aGVsbG8%3D_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_WyJcdDEiLCAiXHQyIl0%3D_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_W10%3D_h_W10%3D", (500, _FAILED), None),
    ("&limit=3&cursor=_t_W3t9XQ%3D%3D_h_W10%3D", (500, _FAILED), None),
    ("&limit=3&cursor=_t_W1siXHQxIl1d_h_W10%3D", (500, _FAILED), None),
    ("&limit=3&cursor=_t_WzNd_h_W10%3D", [0, 1, 2], 2),
    ("&limit=3&cursor=_t_W3RydWVd_h_W10%3D", [0, 1, 2], 2),
    ("&limit=3&cursor=_t_W251bGxd_h_W10%3D", [], None),
    ("&limit=2&cursor=_t_WyJcdH5-fiJd_h_W10%3D", [0, 1], 1),
    ("&limit=2&cursor={lead1}", [2, 3], None),
    ("&limit=2&cursor={trail1}", [2, 3], None),
    ("&limit=2&cursor={pair1}", [2, 3], None),
    ("&limit=2&cursor={null1}", (400, _REFUSED), None),
    ("&limit=2&cursor={list1}", (400, _REFUSED), None),
    ("&limit=2&cursor={bare_null1}", (400, _REFUSED), None),
    ("&limit=2&cursor={inf1}", (400, _REFUSED), None),
    ("&limit=2&cursor={dot1}", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_W05hTl0%3D_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_Wy1JbmZpbml0eV0%3D_h_W10%3D", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_bnVsbA%3D%3D_h_W10%3D", [0, 1], 1),
    ("&limit=0&cursor=_t_bnVsbA%3D%3D_h_W10%3D", [], 0),
    ("&limit=2&cursor=_t_bnVsbA%3D%3D_h_W251bGxd", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_W10%3D_h_W251bGxd", (400, _REFUSED), None),
    ("&limit=2&cursor=_t_W10geA%3D%3D_h_W10%3D", (500, _FAILED), None),
    ("&limit=1&start=2147483646", [0], 0),
    ("&limit=2&start=2147483646", (400, _NEXT_PAST_INT), None),
    ("&limit=0&start=2147483646", [], 0),
    ("&limit=0&start=2147483647", (400, _NEXT_PAST_INT), None),
    ("&limit=4&start=2147483647", [0, 1, 2, 3], None),
    ("&limit=1&start=2147483647&cursor={c2}", [3], None),
    ("&limit=1&start=2147483647&cursor={c1}", (400, _NEXT_PAST_INT), None),
    ("&limit=-1&cursor=abc", (400, 'java.lang.IllegalArgumentException: limit cannot be less than zero'), None),
    ("&limit=abc&cursor=abc", (404, None), None),
]
# fmt: on


@pytest.mark.parametrize("query, answer, next_names", _CQL_PAGE_ROWS)
def test_confluence_cql_pages_by_the_cursor_it_is_sent(searchable, query, answer, next_names):
    client, h = searchable
    matches = client.get(f"{_CQL}&limit=4", headers=h).json()["results"]
    ids = [r["content"]["id"] for r in matches]
    tokens = {f"c{n}": _token(row) for n, row in enumerate(ids)} | {
        "real1": _token(ids[1], real=True),
        "bare1": _token(ids[1], tab=False),
        "lead1": _token(ids[1], first=" {}"),
        "trail1": _token(ids[1], first="{} x"),
        "pair1": _token(ids[1], then="[1,2]"),
        "null1": _token(ids[1], then="[null]"),
        "list1": _token(ids[1], then="[[]]"),
        "bare_null1": _token(ids[1], then="null"),
        "inf1": _token(ids[1], then="[Infinity]"),
    }
    # a `.` among the first part's base64 characters
    tokens["dot1"] = tokens["c1"][:7] + "." + tokens["c1"][7:]
    r = client.get(_CQL + query.format(**tokens), headers=h)
    if isinstance(answer, tuple):
        status, message = answer
        assert r.status_code == status, r.text
        if message is None:
            assert (r.content, r.headers.get("content-type")) == (b"", None)
            return
        assert r.headers["content-type"] == "application/json"
        if isinstance(message, dict):
            assert r.json() == message
        else:
            assert r.json() == {"statusCode": status, "message": message}
        return
    page = r.json()
    assert [row["content"]["id"] for row in page["results"]] == [ids[n] for n in answer]
    sent = re.search(r"start=(\d+)", query)
    assert (page["totalSize"], page["start"]) == (4, int(sent[1]) if sent else 0)
    nxt = page["_links"].get("next")
    assert (ids.index(_named_row(_cursors(nxt)[0])) if nxt else None) == next_names
    assert "cursor=" not in page["_links"]["self"] and len(_cursors(nxt or "")) == bool(nxt)


def test_confluence_cql_cursor_nested_deeper_than_the_json_reader_recurses_is_the_400():
    """A cursor part of lists nested over a million deep is refused with the 400 a part holding no
    JSON value gets (:func:`backlot.routers.atlassian._cql_token_part`). Called directly: a token
    that deep runs past the longest URL httpx sends."""
    from backlot.routers.atlassian import _cql_search_after

    # `[3]`, then `[` and `]` three at a time in base64
    token = "_t_WzNd_h_" + "W1tb" * 333_334 + "XV1d" * 333_334
    with pytest.raises(errors_atlassian.AtlassianError) as refused:
        _cql_search_after(token)
    assert refused.value.body == errors_atlassian.search_cursor_refused().body


def test_confluence_cql_cursor_finds_out_no_page_the_caller_cannot_see(tmp_path):
    """A cursor is positioned among the caller's own matches, so one naming a page a scoped token
    cannot see answers as no cursor does, where the admin is served the rows after it. The pages
    say the term three times, twice and once, so the hidden one ranks between the two seen."""
    page = {"source_type": "confluence", "space": "handbook", "author_email": "ava@acme.com"}
    seen_pages = {"author_groups": ["engineering"], "visibility": "public"}
    records = [
        {**page, **seen_pages, "doc_id": "cf-rollout-3", "title": "Rollout three",
         "content": "rollout rollout rollout steps"},
        {**page, **seen_pages, "doc_id": "cf-rollout-1", "title": "Rollout one",
         "content": "rollout steps"},
        {**page, "doc_id": "cf-rollout-pay", "space": "people-ops", "title": "Rollout pay",
         "content": "rollout rollout steps", "author_email": "hana@acme.com",
         "author_groups": ["people"], "visibility": "group"},
    ]  # fmt: skip
    settings = tiny_corpus(tmp_path, records)
    users = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))
    with client_for(settings, reload=True) as client:
        admin_h = {"Authorization": f"Bearer {users['admin_token']}"}
        ava = next(u["token"] for u in users["users"] if u["email"] == "ava@acme.com")
        ava_h = {"Authorization": f"Bearer {ava}"}
        q = '/atlassian/wiki/rest/api/search?cql=text~"rollout"&limit=50'

        def served(headers: dict, cursor: str = "") -> list:
            sent = f"&cursor={_token(cursor)}" if cursor else ""
            return [
                r["content"]["id"] for r in client.get(q + sent, headers=headers).json()["results"]
            ]

        every, seen = served(admin_h), served(ava_h)
        hidden = next(row for row in every if row not in seen)
        assert len(seen) == 2 and every.index(hidden) == 1
        assert served(ava_h, hidden) == seen
        assert served(admin_h, hidden) == every[2:]


def test_confluence_cql_links_carry_one_cursor_and_prev_the_one_sent(searchable):
    """Measured 2026-09-23 following `next` three hops at `limit=0`, `1` and `2`: `next` carries
    the new cursor alone, `self` none, and `prev` leads with the one the request sent, at `start=0`
    too. With a cursor sent, `prev`'s own `limit` is the request's rather than the rows skipped.
    At `limit=1` each hop moves the cursor one match on, and at `limit=0` too, where no page serves
    a row."""
    client, h = searchable
    ids = [r["content"]["id"] for r in client.get(f"{_CQL}&limit=4", headers=h).json()["results"]]
    for limit in (0, 1):
        page = client.get(f"{_CQL}&limit={limit}", headers=h).json()
        nxt = page["_links"]["next"]
        assert re.match(rf"/rest/api/search\?next=true&cursor=[^&]+&limit={limit}&start=", nxt)
        assert "cursor=" not in page["_links"]["self"]
        named, served = [], []
        for _hop in range(3):
            sent = _cursors(page["_links"]["next"])
            assert len(sent) == 1, page["_links"]["next"]
            named.append(_named_row(sent[0]))
            page = client.get("/atlassian/wiki" + page["_links"]["next"], headers=h).json()
            served += [r["content"]["id"] for r in page["results"]]
            links = page["_links"]
            assert "cursor=" not in links["self"]
            assert links["prev"].startswith(f"/rest/api/search?cursor={sent[0]}&prev=true&")
        assert (named, served) == (ids[:3], ids[1:4] if limit else [])
    token = _cursors(client.get(f"{_CQL}&limit=1", headers=h).json()["_links"]["next"])[0]
    with_cursor = client.get(f"{_CQL}&cursor={token}&limit=3&start=1", headers=h).json()
    assert with_cursor["_links"]["prev"].startswith(
        f"/rest/api/search?cursor={token}&prev=true&limit=3&start=0&"
    )
    without = client.get(f"{_CQL}&limit=3&start=1", headers=h).json()
    assert without["_links"]["prev"].startswith("/rest/api/search?prev=true&limit=1&start=0&")


def test_confluence_reads_the_first_of_a_repeated_integer_parameter(client, admin_h):
    r = client.get("/atlassian/wiki/rest/api/content?limit=1&limit=25", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json()["limit"] == 1


@pytest.mark.parametrize(
    "query,want_limit",
    [
        ("limit=", 25),
        ("limit=%2B3", 3),
        ("limit=%203%20", 3),
        ("limit=3%204", 34),
        ("limit=%D9%A3", 3),
        # Java's `int` ceiling converts, and `content` then answers its own cap for it.
        ("limit=2147483647", 1000),
        ("limit=0x2", 2),
        ("limit=%232", 2),
        ("limit=010", 10),
        ("limit=0x%EF%BD%81", 10),
        ("limit=0x7fffffff", 1000),
        ("limit=0x2&limit=3", 2),
    ],
)
def test_confluence_takes_the_integer_spellings_the_real_api_takes(
    client, admin_h, query, want_limit
):
    """The conversion rules are shared with Jira, and were pinned only on Jira: giving both
    `_confluence_page_params` reads `width=JAVA_LONG` left this file green."""
    r = client.get(f"/atlassian/wiki/rest/api/content?{query}", headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.json()["limit"] == want_limit


@pytest.mark.parametrize(
    "value,reason",
    [
        ("1.5", 'For input string: "1.5"'),
        ("1_0", 'For input string: "1_0"'),
        ("2147483648", 'For input string: "2147483648"'),
        ("-2147483649", 'For input string: "-2147483649"'),
        ("9223372036854775807", 'For input string: "9223372036854775807"'),
        # past a hex prefix the exception is `Integer.decode`'s, naming what follows the prefix
        ("0x", 'For input string: "" under radix 16'),
        ("#", 'For input string: "" under radix 16'),
        ("-0x", 'For input string: "-" under radix 16'),
        ("0xZ", 'For input string: "Z" under radix 16'),
        ("-0xZ", 'For input string: "-Z" under radix 16'),
        ("0x1_0", 'For input string: "1_0" under radix 16'),
        ("0x\xa02", 'For input string: "\xa02" under radix 16'),
        ("0x80000000", 'For input string: "80000000" under radix 16'),
        ("-0x80000001", 'For input string: "-80000001" under radix 16'),
        ("0x-2", "Sign character in wrong position"),
        ("#-2", "Sign character in wrong position"),
        ("-0x-2", "Sign character in wrong position"),
        # and without a prefix `parseNumber` reads, the value as sent
        ("+0x2", 'For input string: "+0x2"'),
        ("00x2", 'For input string: "00x2"'),
        ("\x852", 'For input string: "\x852"'),
        ("\U0001d7d0", 'For input string: "\U0001d7d0"'),
    ],
)
def test_confluence_refuses_the_integer_values_the_real_api_refuses(client, admin_h, value, reason):
    """`limit` is a Java int on this route, where Jira's `startAt` is a long."""
    r = client.get(
        f"/atlassian/wiki/rest/api/content?limit={quote(value, safe='')}", headers=admin_h
    )
    assert r.status_code == 400, r.text
    assert r.json()["message"].endswith(
        f"nested exception is java.lang.NumberFormatException: {reason}"
    )


@pytest.mark.parametrize("path", ["/rest/api/3/issue/PAY-7/comment", "/wiki/rest/api/content"])
def test_atlassian_reads_javas_whitespace_set_not_pythons(client, admin_h, paged, path):
    """Measured: Java's `Character.isWhitespace` excludes the three non-breaking spaces, so a value
    holding one is a 400 on both products WHEREVER it sits, where U+2003, a newline and a tab are
    removed and the value converts.

    The spelling axis is not decoration. Python's `str.split()` calls all six whitespace, which read
    the non-breaking ones as thirty-four; and once they survive the cleaning, Python's own `int()`
    strips a LEADING or TRAILING one before converting (`int('\\xa03')` is 3), so only the interior
    spelling reached a refusal. Three characters by four placements catches both."""
    c, h = paged if path.startswith("/rest") else (client, admin_h)
    name = "maxResults" if path.startswith("/rest") else "limit"
    placements = ("3{s}4", "{s}3", "3{s}", "{s}3{s}")
    for nbsp in ("%C2%A0", "%E2%80%87", "%E2%80%AF"):
        for placement in placements:
            value = placement.format(s=nbsp)
            r = c.get(f"/atlassian{path}?{name}={value}", headers=h)
            assert r.status_code == 400, f"{value}: {r.text}"
    for space in ("%E2%80%83", "%0A", "%09"):
        for placement in placements:
            value = placement.format(s=space)
            ok = c.get(f"/atlassian{path}?{name}={value}", headers=h)
            assert ok.status_code == 200, f"{value}: {ok.text}"


def test_confluence_refuses_an_empty_first_value_only_when_the_parameter_repeats(client, admin_h):
    """Measured: `?limit=&limit=5` is a 400 naming `",5"` — the array with an empty element in
    front — where a lone `?limit=` is the default. Jira reads `?startAt=&startAt=5` as the default,
    so this is Confluence's alone."""
    r = client.get("/atlassian/wiki/rest/api/content?limit=&limit=5", headers=admin_h)
    assert r.status_code == 400, r.text
    assert 'For input string: ",5"' in r.json()["message"]


@pytest.mark.parametrize(
    "query,want",
    [
        # cleaning is per value and the join comes after -- stripping the join gives "abc ,2"
        ("limit=%20abc%20&limit=2", '"abc,2"'),
        ("limit=abc&limit=%202%20", '"abc,2"'),
        ("limit=%20&limit=2", '",2"'),
        # and a single value is whitespace REMOVAL, not a trim
        ("limit=a%20b", '"ab"'),
    ],
)
def test_confluence_names_each_value_cleaned_before_joining_them(client, admin_h, query, want):
    r = client.get(f"/atlassian/wiki/rest/api/content?{query}", headers=admin_h)
    assert r.status_code == 400, r.text
    assert f"For input string: {want}" in r.json()["message"]


@pytest.mark.parametrize(
    "query,name",
    [
        ("maxResults=abc", "maxResults"),
        ("startAt=abc", "startAt"),
        ("maxResults=abc&orderBy=bogus", "maxResults"),
        ("orderBy=bogus&maxResults=abc", "maxResults"),
        # `startAt` is named in either URL order: the handler signature's order, not the URL's
        ("startAt=abc&maxResults=xyz", "startAt"),
        ("maxResults=xyz&startAt=abc", "startAt"),
    ],
)
def test_jira_refuses_an_unconvertible_parameter_before_resolving_the_issue(paged, query, name):
    """Measured 2026-09-15: the binder outranks both the 404 and the `orderBy` check.
    `?maxResults=abc` on a key that does not exist is the conversion 400 where the same key alone
    is 404, and it wins over a bad `orderBy` in either query order."""
    client, h = paged
    for key in ("PAY-7", "NOPE-99999"):
        r = client.get(f"/atlassian/rest/api/3/issue/{key}/comment?{query}", headers=h)
        assert r.status_code == 400, f"{key}: {r.text}"
        assert (
            r.json()["detail"]
            == f"Failed to convert '{name}' with value: '{query.split(f'{name}=')[1].split('&')[0]}'"
        )
    # ... where the same key with no parameter at all is still the 404
    assert (
        client.get("/atlassian/rest/api/3/issue/NOPE-99999/comment", headers=h).status_code == 404
    )


# The CQL search's `limit` and `start`, each request as real answered it (`_cql_page_param`): the
# query, then the status and the answer — on a 200 the `limit` and `start` echoed, on a 400 the
# message, on a 404 nothing, since that one has no body and no `content-type`.
# fmt: off
_CQL_INT_ROWS = [
    ("cql=type%3Dpage&limit=abc", 404, None),
    ("cql=type%3Dpage&limit=1.5", 404, None),
    ("cql=type%3Dpage&limit=1_0", 404, None),
    ("cql=type%3Dpage&limit=2147483648", 404, None),
    ("cql=type%3Dpage&limit=-2147483649", 404, None),
    ("cql=type%3Dpage&limit=0x10", 404, None),
    ("cql=type%3Dpage&limit=1e3", 404, None),
    ("cql=type%3Dpage&limit=%205", 404, None),
    ("cql=type%3Dpage&limit=5%20", 404, None),
    ("cql=type%3Dpage&limit=%095%09", 404, None),
    ("cql=type%3Dpage&limit=5%0A", 404, None),
    ("cql=type%3Dpage&limit=%2B", 404, None),
    ("cql=type%3Dpage&limit=-", 404, None),
    ("cql=type%3Dpage&limit=%E2%81%B5", 404, None),
    ("cql=type%3Dpage&limit=%EF%BC%8B5", 404, None),
    ("cql=type%3Dpage&limit=%C2%A0", 404, None),
    ("cql=type%3Dpage&limit=%F0%9D%9F%93", 404, None),
    ("cql=type%3Dpage&limit=%F0%91%81%AB", 404, None),
    ("cql=type%3Dpage&start=%F0%9D%9F%93&limit=1", 404, None),
    ("cql=type%3Dpage&start=abc&limit=1", 404, None),
    ("cql=type%3Dpage&start=1_0&limit=1", 404, None),
    ("cql=type%3Dpage&start=2147483648&limit=1", 404, None),
    ("cql=type%3Dpage&start=%201&limit=1", 404, None),
    ("cql=type%3Dpage&start=%C2%A0&limit=1", 404, None),
    ("cql=type%3Dpage&start=%2B&limit=1", 404, None),
    ("cql=type%3Dpage&limit=abc&limit=5", 404, None),
    ("cql=type%3Dpage&limit=abc&start=-1", 404, None),
    ("cql=type%3Dpage&limit=-1&start=abc", 404, None),
    ("limit=abc", 404, None),
    ("cql=space%3DNOPE&limit=abc", 404, None),
    ("cql=type%3Dpage&limit=2147483647", 200, (2147483647, 0)),
    ("cql=type%3Dpage&limit=%2B5", 200, (5, 0)),
    ("cql=type%3Dpage&limit=05", 200, (5, 0)),
    ("cql=type%3Dpage&limit=0002", 200, (2, 0)),
    ("cql=type%3Dpage&limit=-0", 200, (0, 0)),
    ("cql=type%3Dpage&limit=0", 200, (0, 0)),
    ("cql=type%3Dpage&limit=%20", 200, (25, 0)),
    ("cql=type%3Dpage&limit=", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%09", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%0A", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%0D%0A", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%01", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%1F", 200, (25, 0)),
    ("cql=type%3Dpage&limit=%EF%BC%95", 200, (5, 0)),
    ("cql=type%3Dpage&limit=%D9%A5", 200, (5, 0)),
    ("cql=type%3Dpage&limit=%D9%A1%D9%A2", 200, (12, 0)),
    ("cql=type%3Dpage&limit=1%D9%A2", 200, (12, 0)),
    ("cql=type%3Dpage&limit=%E0%A5%A8", 200, (2, 0)),
    ("cql=type%3Dpage&start=%2B1&limit=1", 200, (1, 1)),
    ("cql=type%3Dpage&start=&limit=1", 200, (1, 0)),
    ("cql=type%3Dpage&start=%20&limit=1", 200, (1, 0)),
    ("cql=type%3Dpage&start=-0&limit=1", 200, (1, 0)),
    ("cql=type%3Dpage&start=%EF%BC%91&limit=1", 200, (1, 1)),
    ("cql=type%3Dpage&limit=5&limit=abc", 200, (5, 0)),
    ("cql=type%3Dpage&limit=&limit=5", 200, (25, 0)),
    ("cql=type%3Dpage&limit=5&limit=2", 200, (5, 0)),
    ("cql=type%3Dpage&start=1&start=2&limit=1", 200, (1, 1)),
    ("cql=type%3Dpage&limit=-1", 400, 'java.lang.IllegalArgumentException: limit cannot be less than zero'),
    ("cql=type%3Dpage&start=-1&limit=1", 400, 'java.lang.IllegalArgumentException: start cannot be less than zero'),
    ("cql=type%3Dpage&limit=-2147483648", 400, 'java.lang.IllegalArgumentException: limit cannot be less than zero'),
    ("cql=type%3Dpage&start=-2147483648&limit=1", 400, 'java.lang.IllegalArgumentException: start cannot be less than zero'),
]
# fmt: on


def _cql_int(client, admin_h, query, status, answer):
    r = client.get(f"/atlassian/wiki/rest/api/search?{query}", headers=admin_h)
    assert r.status_code == status, r.text
    if status == 404:
        assert (r.content, r.headers.get("content-type"), r.headers["content-length"]) == (
            b"",
            None,
            "0",
        )
    elif status == 400:
        assert r.json() == {"statusCode": 400, "message": answer}
    else:
        assert (r.json()["limit"], r.json()["start"]) == answer


def test_confluence_cql_search_reads_limit_and_start_as_jaxrs_does(client, admin_h):
    assert _failures(_cql_int, _CQL_INT_ROWS, client, admin_h) == {}


def test_confluence_refuses_a_whitespace_only_value_where_jira_reads_it_as_absent(client, admin_h):
    """The one case the two products part on. Jira answers 200 with the default; Confluence trims
    to the empty string and fails to convert that, naming `""`. A genuinely empty `?limit=` is the
    default on both, so it is the whitespace rather than the emptiness that separates them."""
    r = client.get("/atlassian/wiki/rest/api/content?limit=%20", headers=admin_h)
    assert r.status_code == 400, r.text
    assert 'For input string: ""' in r.json()["message"]
    assert client.get("/atlassian/wiki/rest/api/content?limit=", headers=admin_h).status_code == 200


def test_confluence_names_the_trimmed_value_where_jira_names_the_raw_one(client, admin_h, paged):
    """Measured on `?…=%20abc%20`: Jira's `detail` keeps the spaces, Confluence's `message` does
    not. The same value, rendered two ways by the product that refused it."""
    conf = client.get("/atlassian/wiki/rest/api/content?limit=%20abc%20", headers=admin_h)
    assert conf.status_code == 400, conf.text
    assert 'For input string: "abc"' in conf.json()["message"]

    jira_client, h = paged
    jira = jira_client.get(
        "/atlassian/rest/api/3/issue/PAY-7/comment?maxResults=%20abc%20", headers=h
    )
    assert jira.status_code == 400, jira.text
    assert jira.json()["detail"] == "Failed to convert 'maxResults' with value: ' abc '"


@pytest.mark.parametrize(
    "route,query,want",
    [
        # conversion comes first for BOTH parameters, so a bad `start` outranks a negative `limit`
        ("content", "limit=-1&start=abc", 'For input string: "abc"'),
        ("content", "limit=abc&start=-1", 'For input string: "abc"'),
        # and among two negatives it is `start` that gets named
        ("content", "limit=-1&start=-1", "start cannot be less than zero"),
        # `content`'s `start` bound comes after conversion, and ahead of both the negative and an
        # unknown `spaceKey`
        ("content", "limit=abc&start=100001", "MethodArgumentTypeMismatchException"),
        ("content", "limit=-1&start=100001", "Start of this size is no longer supported"),
        ("content", "spaceKey=NOPE&start=100001", "Start of this size is no longer supported"),
        # `label`'s zero-`limit` refusal comes after conversion and after the negative
        ("label", "limit=0&start=abc", 'For input string: "abc"'),
        ("label", "limit=0&start=-1", "start cannot be less than zero"),
        # on an id naming nothing, the three `child/*` listings refuse both parameters ahead of the
        # 404, and `label` its conversion and its `prefix`
        ("content/999999999/child/attachment", "limit=abc", 'For input string: "abc"'),
        ("content/999999999/child/attachment", "limit=-1", "limit cannot be less than zero"),
        (
            "content/999999999/child/attachment",
            "start=2147483647",
            "limit cannot be less than zero",
        ),
        *[
            (f"content/999999999/{route}", query, want)
            for route in ("child/page", "child/comment")
            for query, want in (
                ("limit=abc", 'For input string: "abc"'),
                ("start=abc", 'For input string: "abc"'),
                ("limit=-1", "limit cannot be less than zero"),
                ("start=-1", "start cannot be less than zero"),
                ("limit=0&start=-1", "start cannot be less than zero"),
            )
        ],
        ("content/999999999/label", "limit=abc", 'For input string: "abc"'),
        ("content/999999999/label", "start=abc", 'For input string: "abc"'),
        ("content/999999999/label", "prefix=bogus", "Could not convert label prefixes :[bogus]"),
        ("content/999999999/label", "limit=-1&prefix=bogus", "label prefixes :[bogus]"),
        ("content/999999999/label", "prefix=bogus&limit=0", "label prefixes :[bogus]"),
        ("content/999999999/label", "prefix=bogus&limit=abc", 'For input string: "abc"'),
        ("content/att999999999/child/page", "limit=-1", "limit cannot be less than zero"),
        # an id `ContentId` cannot read comes ahead of each of them
        ("content/abc/child/page", "limit=abc", "for value [abc]"),
        ("content/abc/child/page", "limit=-1", "for value [abc]"),
        ("content/abc/child/comment", "limit=-1", "for value [abc]"),
        ("content/abc/child/attachment", "limit=-1", "for value [abc]"),
        ("content/abc/child/attachment", "start=2147483647", "for value [abc]"),
        ("content/abc/label", "prefix=bogus", "for value [abc]"),
        ("content/99999999999999999999/label", "limit=abc", "for value [99999999999999999999]"),
        ("content/attabc/label", "limit=abc", "for value [attabc]"),
    ],
)
def test_confluence_refuses_the_parameter_real_names_when_both_are_wrong(
    client, admin_h, route, query, want
):
    api = "/atlassian/wiki/rest/api"
    if route == "label":
        cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
        route = f"content/{cid}/label"
    r = client.get(f"{api}/{route}?{query}", headers=admin_h)
    assert r.status_code == 400, r.text
    assert want in r.json()["message"]


def test_jira_search_on_post_does_not_read_the_query_string_at_all(client, admin_h):
    """Measured: the query string is not read on POST, so a malformed parameter there cannot
    refuse the request — the GET rules do not reach this method."""
    for body in ({"jql": "project = payments", "maxResults": 1}, {"jql": "project = payments"}):
        r = client.post(
            "/atlassian/rest/api/3/search/jql?maxResults=abc&startAt=abc",
            headers=admin_h,
            json=body,
        )
        assert r.status_code == 200, r.text


# --- search/jql: one parameter, two places, one of them per method ------------------------


def _search_post(client, headers, query="", **body):
    return client.post(f"/atlassian/rest/api/3/search/jql{query}", headers=headers, json=body)


def test_jira_search_post_takes_its_parameters_from_the_body_and_get_from_the_query(
    client, admin_h
):
    """Measured 2026-09-15 across the four placements."""
    page1 = _search_post(
        client, admin_h, jql="project = payments", maxResults=1, fields=["summary"]
    )
    assert page1.status_code == 200, page1.text
    token = page1.json()["nextPageToken"]
    first = page1.json()["issues"][0]["key"]

    # the body is read
    in_body = _search_post(
        client,
        admin_h,
        jql="project = payments",
        maxResults=1,
        nextPageToken=token,
        fields=["summary"],
    )
    assert in_body.json()["issues"][0]["key"] != first

    # the query string is not, on this method
    in_query = _search_post(
        client,
        admin_h,
        query=f"?nextPageToken={token}",
        jql="project = payments",
        maxResults=1,
        fields=["summary"],
    )
    assert in_query.json()["issues"][0]["key"] == first

    # ... and a body that is silent falls back to the default, not to the query string
    ignored = _search_post(client, admin_h, query="?maxResults=1", jql="project = payments")
    assert len(ignored.json()["issues"]) > 1

    # while the GET form reads exactly the parameters the POST form ignores
    got = client.get(
        f"/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&maxResults=1&nextPageToken={token}&fields=summary",
        headers=admin_h,
    )
    assert got.status_code == 200, got.text
    assert got.json()["issues"][0]["key"] == in_body.json()["issues"][0]["key"]


_UNBOUNDED_JQL = {
    "errorMessages": [
        "Unbounded JQL queries are not allowed here. Add a search restriction to the query."
    ],
    "errors": {},
}


def _jql_error(sentence):
    return {"errorMessages": [sentence], "errors": {}}


def _jql_written(sentence):
    """The parse error's body byte for byte as real wrote it, `sentence` its message as it
    stands between the quotes of the JSON string."""
    return b'{"errorMessages":["' + sentence + b'"],"errors":{}}'


# Method, API version, query string, body and what real answers on Jira Cloud, `None` for a page and
# the 400's body otherwise, as its bytes (`_jql_written`) where real wrote `\u` escapes in it, or a
# `(status, body)` pair where real answers another status. No `jql` where the method reads one (POST
# reads it from the body alone, so one in its query string is none) and a `jql` with nothing before
# its `ORDER BY` are the unbounded refusal; a `jql` the parser cannot read is the parse error, whose
# sentence names what the parser expected and, unless it reached the end of the query, the line and
# the character in UTF-16 units. Both refusals are on `application/json;charset=UTF-8`.
_JQL_ROWS = [
    ("get", 3, {"maxResults": 5}, None, _UNBOUNDED_JQL),
    ("post", 3, {"jql": "project = payments", "maxResults": 1}, {}, _UNBOUNDED_JQL),
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, _UNBOUNDED_JQL)
        for jql in (
            *("order by key", "ORDER BY created DESC", "Order By key", "order by nosuchfield"),
            *("order  by key", "order\tby key", "order\nby key", "order\rby key"),
            *("  order by key", "\r\norder by key", "order by\tkey"),
            "ORDER BY key ASC, created DESC",
        )
    ],
    *[
        ("get", 3, {"jql": jql, "maxResults": 1}, None, _UNBOUNDED_JQL)
        for jql in ("order by key", "ORDER BY created DESC", "order\tby key", "  order by key")
    ],
    ("post", 2, {}, {"jql": "order by key", "maxResults": 1}, _UNBOUNDED_JQL),
    # A number of 5000 digits is a value like any other (see `_jql_operand`).
    *[
        ("get", 3, {"jql": f"project = payments AND {clause} {'1' * 5000}"}, None, None)
        for clause in ("created >=", "labels =")
    ],
    *[
        row
        for jql, refused in (
            (
                "labels = select",
                _jql_error(
                    "Error in the JQL Query: 'select' is a reserved JQL word. You must surround "
                    "it in quotation marks to use it in a query. (line 1, character 10)"
                ),
            ),
            ("labels is not foo", None),
        )
        for row in (
            ("post", 3, {}, {"jql": jql, "maxResults": 1}, refused),
            ("get", 3, {"jql": jql, "maxResults": 1}, None, refused),
        )
    ],
    *[
        row
        for jql, refused in (
            *[
                (
                    jql,
                    _jql_error(
                        f"Error in JQL Query: The {name} operator does not support the use of the "
                        'by "zzq" predicate.'
                    ),
                )
                for jql, name in (
                    ("labels = zzq by zzq", "EQUALS"),
                    ("labels != zzq by zzq", "NOT_EQUALS"),
                    ("labels < zzq by zzq", "LESS_THAN"),
                    ("created > 2020-01-01 by zzq", "GREATER_THAN"),
                    ("created <= -1d by zzq", "LESS_THAN_EQUALS"),
                    ("labels >= zzq by zzq", "GREATER_THAN_EQUALS"),
                    ("summary ~ zzq by zzq", "LIKE"),
                    ("summary !~ zzq by zzq", "NOT_LIKE"),
                    ("labels in (zzq) by zzq", "IN"),
                    ("labels not in (zzq) by zzq", "NOT_IN"),
                    ("labels is empty by zzq", "IS"),
                    ("labels is not empty by zzq", "IS_NOT"),
                )
            ],
            *[
                (
                    jql,
                    _jql_error(
                        "Error in JQL Query: The EQUALS operator does not support the use of the "
                        f"{predicates} predicate."
                    ),
                )
                for jql, predicates in (
                    ("labels = zzq by 'zzq'", 'by "zzq"'),
                    ("labels = zzq by currentUser()", "by currentUser()"),
                    ("labels = zzq by membersOf(\"x\", 'y', z)", "by membersOf(x, y, z)"),
                    ("labels = zzq by 05", "by 5"),
                    ("labels = zzq by -0", "by 0"),
                    ("labels = zzq by 5.5", 'by "5.5"'),
                    ("labels = zzq by 99999999999999999999", 'by "99999999999999999999"'),
                    ("labels = zzq by (currentUser(), 5, empty)", "by (currentUser(), 5, EMPTY)"),
                    ("labels = zzq by ((a, b), c)", 'by (("a", "b"), "c")'),
                    ("labels = zzq by null", "by EMPTY"),
                    ('labels = zzq by "zz\\"q"', 'by "zz"q"'),
                    ("labels = zzq by z\\u0061q", 'by "zaq"'),
                    ("labels = zzq during (a, b)", 'during ("a", "b")'),
                    ("labels = zzq BY zzq AFTER zzq", 'by "zzq" after "zzq" '),
                    (
                        "labels = zzq by zzq after zzq before zzq",
                        'by "zzq" after "zzq" before "zzq" ',
                    ),
                    ("labels = zzq by zzq ,zzq", 'by "zzq"'),
                    ("labels = zzq by zzq)", 'by "zzq"'),
                    ("labels = zzq by zzq and labels != zzq by zzq", 'by "zzq"'),
                    ("labels = zzq by zzq order bykey", 'by "zzq"'),
                )
            ],
            (
                'labels = zzq by "\\uD83D\\uDE00"',
                _jql_written(
                    b"Error in JQL Query: The EQUALS operator does not support the use of the by "
                    b'\\"\\uD83D\\uDE00\\" predicate.'
                ),
            ),
            (
                'labels = zzq by "\\uD83D"',
                _jql_written(
                    b"Error in JQL Query: The EQUALS operator does not support the use of the by "
                    b'\\"\\uD83D\\" predicate.'
                ),
            ),
            *[
                (
                    jql,
                    _jql_error(
                        f"Error in the JQL Query: '{word}' is a reserved JQL word. You must "
                        "surround it in quotation marks to use it in a query. (line 1, "
                        f"character {character})"
                    ),
                )
                for jql, word, character in (
                    ("labels = sel\\u0065ct", "select", 10),
                    ("labels = sel\\u0045ct", "selEct", 10),
                    ("labels = \\u0061nd", "and", 10),
                    ("\\u006frder = zzq", "order", 1),
                    ("labels = zzq \\u0061nd labels = zzq", "and", 14),
                    ("labels = zzq order by key \\u0061sc", "asc", 27),
                    ("labels = zzq select", "select", 14),
                    ("(labels = zzq select)", "select", 15),
                    ("labels = by zzq select", "select", 17),
                    ("labels = zzq order by key select", "select", 27),
                    ("labels = zzq by zzq select", "select", 21),
                    ("labels = zzq by membersOf(select)", "select", 27),
                )
            ],
            (
                "labels = zzq by",
                _jql_error(
                    "Error in JQL Query: Expecting either a value, list or function before the end "
                    "of the query."
                ),
            ),
            (
                "labels = zzq by and labels = zzq",
                _jql_error(
                    "Error in JQL Query: Expecting either a value, list or function but got 'and'. "
                    "You must surround 'and' in quotation marks to use it as a value. (line 1, "
                    "character 17)"
                ),
            ),
            (
                "labels = zzq by zzq zzq",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'zzq'. "
                    "(line 1, character 21)"
                ),
            ),
            ("labels = \\u0074he", None),
            ("labels = \\u0064uring", None),
        )
        for row in (
            ("post", 3, {}, {"jql": jql, "maxResults": 1}, refused),
            ("get", 3, {"jql": jql, "maxResults": 1}, None, refused),
        )
    ],
    *[
        row
        for jql, refused in (
            (
                'labels = zzq "x"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                "labels = zzq 'x'",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x y"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq by zzq "x"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x'. "
                    "(line 1, character 21)"
                ),
            ),
            (
                'order by labels "x"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'x'. "
                    "(line 1, character 17)"
                ),
            ),
            (
                "order by labels 'x'",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'x'. "
                    "(line 1, character 17)"
                ),
            ),
            (
                'labels = zzq "x\\u0079"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'xy'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                "labels = zzq x\\u0079",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'xy'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "a\\"b"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'a\"b'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                "labels = zzq 'a\\'b'",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'a'b'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\\ty"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x\ty'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\\\\y"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x\\y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                "labels = zzq x\\ y",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq ""',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got ''. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\\ny"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\\ry"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\\r\\ny"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x  y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\ny"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "x\ry"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'x y'. "
                    "(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\\uD83D\\uDE00"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got "
                    b"'\\uD83D\\uDE00'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\U0001f600"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got "
                    b"'\\uD83D\\uDE00'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                "labels = zzq x\\uD83D\\uDE00",
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got "
                    b"'x\\uD83D\\uDE00'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\\uD83D"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got '\\uD83D'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\\uDE00"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got '\\uDE00'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\\uDE00\\uD83D"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got "
                    b"'\\uDE00\\uD83D'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'labels = zzq "\\uD83D\\uD83D\\uDE00"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'OR' or 'AND' but got "
                    b"'\\uD83D\\uD83D\\uDE00'. "
                    b"(line 1, character 14)"
                ),
            ),
            (
                'order by labels "x\\u0079"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'xy'. "
                    "(line 1, character 17)"
                ),
            ),
            (
                "order by labels x\\u0079",
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'xy'. "
                    "(line 1, character 17)"
                ),
            ),
            (
                'order by labels "x\\ry"',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'x y'. "
                    "(line 1, character 17)"
                ),
            ),
            (
                'order by labels "\\uD83D\\uDE00"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got "
                    b"'\\uD83D\\uDE00'. "
                    b"(line 1, character 17)"
                ),
            ),
            (
                'order by labels "\\uD83D"',
                _jql_written(
                    b"Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got '\\uD83D'. "
                    b"(line 1, character 17)"
                ),
            ),
            (
                'order by labels ""',
                _jql_error(
                    "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got ''. "
                    "(line 1, character 17)"
                ),
            ),
        )
        for row in (
            ("post", 3, {}, {"jql": jql, "maxResults": 1}, refused),
            ("get", 3, {"jql": jql, "maxResults": 1}, None, refused),
        )
    ],
    (
        "post",
        3,
        {},
        {"jql": "(" * 7200 + "labels = zzq" + ")" * 7200 + " order bykey", "maxResults": 1},
        _jql_error(
            "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 14420)"
        ),
    ),
    (
        "post",
        3,
        {},
        {"jql": "(" * 8000 + "labels = zzq" + ")" * 8000, "maxResults": 1},
        (
            500,
            {
                "message": "Handler dispatch failed: java.lang.StackOverflowError",
                "status-code": 500,
                "stack-trace": "",
            },
        ),
    ),
    ("post", 3, {}, {"jql": "project is not EMPTY order by key", "maxResults": 1}, None),
    ("post", 3, {}, {"jql": 'summary ~ "order by" order by key', "maxResults": 1}, None),
    ("get", 3, {"jql": "project is not EMPTY order by key", "maxResults": 1}, None, None),
    ("post", 2, {}, {"jql": "project is not EMPTY order by key", "maxResults": 1}, None),
    *[
        row
        for jql, sentence in (
            (
                "order by",
                "Error in the JQL Query: Expecting a field name at the end of the query.",
            ),
            (
                "order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 7)",
            ),
            (
                "orderby key",
                "Error in the JQL Query: Expecting operator but got 'key'. The valid operators "
                "are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
                "'IS NOT'. (line 1, character 9)",
            ),
            (
                "(order by key)",
                "Error in the JQL Query: Expecting a field name but got 'order'. You must "
                "surround 'order' in quotation marks to use it as a field name. "
                "(line 1, character 2)",
            ),
            (
                "order by key project is not EMPTY",
                "Error in the JQL Query: Expecting either 'ASC' or 'DESC' but got 'project'. "
                "(line 1, character 14)",
            ),
            (
                "ORDER BY key DESC NULLS FIRST",
                "Error in the JQL Query: Expecting ',' but got 'NULLS'. (line 1, character 19)",
            ),
        )
        for row in (
            ("post", 3, {}, {"jql": jql, "maxResults": 1}, _jql_error(sentence)),
            ("get", 3, {"jql": jql, "maxResults": 1}, None, _jql_error(sentence)),
        )
    ],
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, _jql_error(sentence))
        for jql, sentence in (
            (
                "order\xa0by key",
                "Error in the JQL Query: Expecting operator but got 'key'. The valid operators "
                "are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
                "'IS NOT'. (line 1, character 10)",
            ),
            (
                "order\u2003by key",
                "Error in the JQL Query: Expecting operator but got 'key'. The valid operators "
                "are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
                "'IS NOT'. (line 1, character 10)",
            ),
            (
                "order\x0bby key",
                "Error in the JQL Query: The character 'U+000B' on line 1 at position 6 must be "
                "escaped. Use the escape '\\u000b' instead. (line 1, character 6)",
            ),
            (
                "order\x0cby key",
                "Error in the JQL Query: The character 'U+000C' on line 1 at position 6 must be "
                "escaped. Use the escape '\\u000c' instead. (line 1, character 6)",
            ),
            (
                "order\x1cby key",
                "Error in the JQL Query: The character 'U+001C' on line 1 at position 6 must be "
                "escaped. Use the escape '\\u001c' instead. (line 1, character 6)",
            ),
            (
                "\xa0order by key",
                "Error in the JQL Query: Expecting operator but got 'by'. The valid operators "
                "are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
                "'IS NOT'. (line 1, character 8)",
            ),
            (
                "labels = zzq\xa0and labels = zzq",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'labels'. "
                "(line 1, character 18)",
            ),
            (
                "labels",
                "Error in the JQL Query: Expecting operator before the end of the query. The "
                "valid operators are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', "
                "'IS' and 'IS NOT'.",
            ),
            (
                "labels =",
                "Error in JQL Query: Expecting either a value, list or function before "
                "the end of the query.",
            ),
            (
                "labels is",
                "Error in JQL Query: Expecting either a value, list or function before "
                "the end of the query.",
            ),
            (
                "labels in ()",
                "Error in JQL Query: Expecting either a value, list or function but got ')'. You "
                "must surround ')' in quotation marks to use it as a value. "
                "(line 1, character 12)",
            ),
            (
                "labels <> zzq",
                "Error in JQL Query: Expecting either a value, list or function but got '>'. You "
                "must surround '>' in quotation marks to use it as a value. (line 1, character 9)",
            ),
            (
                "labels = and",
                "Error in JQL Query: Expecting either a value, list or function but got 'and'. "
                "You must surround 'and' in quotation marks to use it as a value. "
                "(line 1, character 10)",
            ),
            (
                "labels in (zzq labels)",
                "Error in the JQL Query: Expecting ',' or ')' but got 'labels'. "
                "(line 1, character 16)",
            ),
            (
                "labels = currentUser(",
                "Error in the JQL Query: Expecting ')' before the end of the query.",
            ),
            (
                "= zzq",
                "Error in the JQL Query: Expecting a field name but got '='. You must surround "
                "'=' in quotation marks to use it as a field name. (line 1, character 1)",
            ),
            (
                "labels = zzq and )",
                "Error in the JQL Query: Expecting a field name but got ')'. You must surround "
                "')' in quotation marks to use it as a field name. (line 1, character 18)",
            ),
            (
                "labels = zzq,",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got ','. "
                "(line 1, character 13)",
            ),
            (
                "(labels = zzq",
                "Error in the JQL Query: Expecting ')' before the end of the query.",
            ),
            (
                "(labels = zzq labels = zzq)",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'labels'. "
                "(line 1, character 15)",
            ),
            (
                "labels = zzq order",
                "Error in the JQL Query: Expecting 'by' before the end of the query.",
            ),
            (
                "labels = ava@acme.com",
                "Error in the JQL Query: The character '@' is a reserved JQL character. You must "
                "enclose it in a string or use the escape '\\u0040' instead. "
                "(line 1, character 13)",
            ),
            (
                "summary ~ win*",
                "Error in the JQL Query: The character '*' is a reserved JQL character. You must "
                "enclose it in a string or use the escape '\\u002a' instead. "
                "(line 1, character 14)",
            ),
            (
                'summary ~ "abc',
                "Error in the JQL Query: The quoted string 'abc' has not been completed. "
                "(line 1, character 11)",
            ),
            (
                "labels = zzq\norder bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 2, character 7)",
            ),
            (
                'summary ~ "\U0001f600" order bykey',
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 22)",
            ),
            (
                "labels in (zzq",
                "Error in the JQL Query: Expecting ')' before the end of the query.",
            ),
            (
                "labels in (zzq,",
                "Error in JQL Query: Expecting either a value, list or function before "
                "the end of the query.",
            ),
            (
                "status was",
                "Error in JQL Query: Expecting either a value, list or function before "
                "the end of the query.",
            ),
            (
                "status changed foo",
                "Error in JQL Query: The CHANGED operator does not support the use of values "
                'without predicates. You must prefix the "foo" value with a suitable predicate.',
            ),
            ("cf", "Error in the JQL Query: Expecting '[' before the end of the query."),
            (
                "cf = zzq",
                "Error in the JQL Query: Expecting '[' but got '='. (line 1, character 4)",
            ),
            (
                "cf[",
                "Error in the JQL Query: Expecting a custom field id (a positive number) before "
                "the end of the query.",
            ),
            (
                "cf[abc] is EMPTY",
                "Error in the JQL Query: Expecting a custom field id (a positive number) but got "
                "'abc'. (line 1, character 4)",
            ),
            (
                "cf[] is EMPTY",
                "Error in the JQL Query: Expecting a custom field id (a positive number) but got "
                "']'. (line 1, character 4)",
            ),
            ("cf[10016", "Error in the JQL Query: Expecting ']' before the end of the query."),
            (
                "cf[10016 is EMPTY",
                "Error in the JQL Query: Expecting ']' but got 'is'. (line 1, character 10)",
            ),
            (
                "labels = true",
                "Error in the JQL Query: 'true' is a reserved JQL word. You must surround it "
                "in quotation marks to use it in a query. (line 1, character 10)",
            ),
            (
                "select = zzq",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it "
                "in quotation marks to use it in a query. (line 1, character 1)",
            ),
            (
                "labels = a\\b",
                "Error in the JQL Query: '\\b' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                "labels = by",
                "Error in JQL Query: Expecting either a value, list or function before "
                "the end of the query.",
            ),
            (
                "labels = SELECT",
                "Error in the JQL Query: 'SELECT' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 10)",
            ),
            (
                "labels = True",
                "Error in the JQL Query: 'True' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 10)",
            ),
            (
                "SELECT = zzq",
                "Error in the JQL Query: 'SELECT' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 1)",
            ),
            (
                "labels in (zzq, select)",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 17)",
            ),
            (
                "labels in membersOf(select)",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 21)",
            ),
            (
                "labels = zzq order by select",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 23)",
            ),
            (
                "status was Open by select",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 20)",
            ),
            (
                "labels is not select",
                "Error in the JQL Query: 'select' is a reserved JQL word. You must surround it in "
                "quotation marks to use it in a query. (line 1, character 15)",
            ),
            (
                'labels = "a\\b"',
                "Error in the JQL Query: '\\b' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 12)",
            ),
            (
                "labels = 'a\\b'",
                "Error in the JQL Query: '\\b' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 12)",
            ),
            (
                "labels = a\\=b",
                "Error in the JQL Query: '\\=' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                "labels = a\\@b",
                "Error in the JQL Query: '\\@' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                "\\b = zzq",
                "Error in the JQL Query: '\\b' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 1)",
            ),
            (
                "labels = a\\u",
                "Error in the JQL Query: '\\u' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                "labels = a\\u12zz",
                "Error in the JQL Query: '\\u12z' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                'labels = "a\\u12"',
                "Error in the JQL Query: '\\u12\"' is an illegal JQL escape sequence. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 12)",
            ),
            (
                "labels = a\\",
                "Error in the JQL Query: The escape sequence has not been completed. The valid "
                "escape sequences are \\', \\\", \\t, \\n, \\r, \\\\, '\\ ' and \\uXXXX. "
                "(line 1, character 11)",
            ),
            (
                'labels = "a\\"',
                "Error in the JQL Query: The quoted string 'a\\\"' has not been completed. "
                "(line 1, character 10)",
            ),
            (
                "labels = = a\\b",
                "Error in JQL Query: Expecting either a value, list or function but got '='. You "
                "must surround '=' in quotation marks to use it as a value. "
                "(line 1, character 10)",
            ),
            (
                "labels = = a@b",
                "Error in JQL Query: Expecting either a value, list or function but got '='. You "
                "must surround '=' in quotation marks to use it as a value. "
                "(line 1, character 10)",
            ),
            (
                "labels zzq a\\b",
                "Error in the JQL Query: Expecting operator but got 'zzq'. The valid operators "
                "are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
                "'IS NOT'. (line 1, character 8)",
            ),
            (
                "labels = after",
                "Error in JQL Query: Expecting either a value, list or function before the end of "
                "the query.",
            ),
            (
                "labels = by zzq",
                "Error in JQL Query: Expecting either a value, list or function before the end of "
                "the query.",
            ),
            (
                "labels = by (zzq)",
                "Error in JQL Query: Expecting either a value, list or function before the end of "
                "the query.",
            ),
            (
                "labels is not by",
                "Error in JQL Query: Expecting either a value, list or function before the end of "
                "the query.",
            ),
            (
                "labels = by zzq)",
                "Error in JQL Query: Expecting either a value, list or function but got ')'. You "
                "must surround ')' in quotation marks to use it as a value. "
                "(line 1, character 16)",
            ),
            (
                "labels = by and labels = zzq",
                "Error in JQL Query: Expecting either a value, list or function but got 'and'. "
                "You must surround 'and' in quotation marks to use it as a value. "
                "(line 1, character 13)",
            ),
            (
                "labels = on order by key",
                "Error in JQL Query: Expecting either a value, list or function but got 'order'. "
                "You must surround 'order' in quotation marks to use it as a value. "
                "(line 1, character 13)",
            ),
            (
                "labels in (by)",
                "Error in JQL Query: Expecting either a value, list or function but got 'by'. You "
                "must surround 'by' in quotation marks to use it as a value. "
                "(line 1, character 12)",
            ),
            (
                "labels = cf",
                "Error in JQL Query: Expecting either a value, list or function but got 'cf'. You "
                "must surround 'cf' in quotation marks to use it as a value. "
                "(line 1, character 10)",
            ),
            (
                "labels = by zzq zzq",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'zzq'. "
                "(line 1, character 17)",
            ),
            (
                "status was by zzq Open",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got 'Open'. "
                "(line 1, character 19)",
            ),
            (
                "during = zzq",
                "Error in the JQL Query: Expecting a field name but got 'during'. You must "
                "surround 'during' in quotation marks to use it as a field name. "
                "(line 1, character 1)",
            ),
            (
                "labels is not foo)",
                "Error in the JQL Query: Expecting either 'OR' or 'AND' but got ')'. "
                "(line 1, character 18)",
            ),
            (
                "labels is not foo order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 25)",
            ),
        )
    ],
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, _jql_error(sentence))
        for jql, sentence in (
            (
                "(" * 100 + "labels = zzq" + ")" * 100 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 220)",
            ),
            (
                "(" * 101 + "labels = zzq" + ")" * 101 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 222)",
            ),
            (
                "(" * 1000 + "labels = zzq" + ")" * 1000 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 2020)",
            ),
            (
                "(" * 1001 + "labels = zzq" + ")" * 1001 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 2022)",
            ),
            (
                "(" * 6000 + "labels = zzq" + ")" * 6000 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 12020)",
            ),
            (
                "labels in " + "(" * 1001 + "zzq" + ")" * 1001 + " order bykey",
                "Error in the JQL Query: Expecting 'by' but got 'bykey'. (line 1, character 2023)",
            ),
        )
    ],
    # `_JQL_RESERVED_WORDS` as values and as fields, then the English words of the same vendor
    # list, which were served.
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, refused)
        for word in """
        abort access add alias alter any as audit avg begin between boolean break byte catch char
        character check checkpoint collate collation column commit connect continue count create
        current date decimal declare decrement default defaults define delete delimiter difference
        distinct divide do double drop else encoding end equals escape exclusive exec execute exists
        explain false fetch field file first float for function go goto grant greater group having
        identified if immediate increment index initial inner inout input insert int integer
        intersect intersection into isempty isnull join last left less like limit lock long max min
        minus mode modify modulo more multiply next noaudit notin nowait number object of option
        outer output power previous prior privileges public raise raw remainder rename resource
        return returns revoke right row rowid rownum rows select session set share size sqrt start
        strict string subtract sum synonym table then trans transaction trigger true uid union
        unique update user validate values view when whenever where while with
        """.split()
        for jql, refused in (
            (
                f"labels = {word}",
                _jql_error(
                    f"Error in the JQL Query: '{word}' is a reserved JQL word. You must surround "
                    "it in quotation marks to use it in a query. (line 1, character 10)"
                ),
            ),
            (
                f"{word} = zzq",
                _jql_error(
                    f"Error in the JQL Query: '{word}' is a reserved JQL word. You must surround "
                    "it in quotation marks to use it in a query. (line 1, character 1)"
                ),
            ),
        )
    ],
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, None)
        for word in (
            *("a", "an", "all", "are", "at", "be", "but", "it", "no", "such", "that", "the"),
            *("their", "there", "these", "they", "this", "will"),
        )
        for jql in (f"labels = {word}", f"{word} = zzq")
    ],
    *[
        ("post", 3, {}, {"jql": jql, "maxResults": 1}, None)
        for jql in (
            "labels = zzq && summary ~ zzq",
            "labels = zzq & summary ~ zzq",
            "labels = zzq || summary ~ zzq",
            "labels = zzq | summary ~ zzq",
            "!labels = zzq",
            "not not labels = zzq",
            "summary ~ caf\xe9",
            "labels = \uac00\ub098",
            "cf[10016] is EMPTY",
            "CF[10016] is EMPTY",
            "cf[ 10016 ] is EMPTY",
            "project is not EMPTY order by cf[10016]",
            "labels is foo",
            "labels in (zzq, (x))",
            'labels = "select"',
            "labels = 'true'",
            "labels is not bar",
            "labels is not null",
            'labels is not "foo"',
            "labels is not (EMPTY)",
            "labels is not currentUser()",
            "labels is not foo or labels = zzq",
            "labels is not foo order by key",
            "assignee is not foo",
            "labels = a\\ b",
            "labels = a\\'b",
            "labels = a\\\\b",
            "labels = \\u0061",
            'labels = "a\\ b"',
            "status was Open by zzq by zzq",
            "status was Open",
            "status was not in (Open)",
            "status was Open during (startOfDay(-7d), now())",
            "status changed from Open to Done",
            "status CHANGED",
            "labels not in (zzq)",
            "labels is not EMPTY",
            "assignee = currentUser()",
            "created > startOfDay(-1d)",
            "(" * 250 + "labels = zzq" + ")" * 250,
            "(" * 1000 + "labels = zzq" + ")" * 1000,
            "labels in " + "(" * 300 + "zzq" + ")" * 300,
            "not " * 1000 + "labels = zzq",
        )
    ],
    # A number is read as its digits, a field with no operator after it.
    (
        "post",
        3,
        {},
        {"jql": 1, "maxResults": 1},
        _jql_error(
            "Error in the JQL Query: Expecting operator before the end of the query. The valid "
            "operators are '=', '!=', '<', '>', '<=', '>=', '~', '!~', 'IN', 'NOT IN', 'IS' and "
            "'IS NOT'."
        ),
    ),
    # A repeated `jql` is read as the values joined with a comma.
    (
        "get",
        3,
        [("jql", "labels = zzq"), ("jql", "labels = zzq"), ("maxResults", 1)],
        None,
        _jql_error(
            "Error in the JQL Query: Expecting either 'OR' or 'AND' but got ','. "
            "(line 1, character 13)"
        ),
    ),
]


def _jql_search(client, admin_h, method, version, query, body, refused):
    r = client.request(
        method,
        f"/atlassian/rest/api/{version}/search/jql",
        headers=admin_h,
        params=query,
        json=body,
    )
    if refused is None:
        assert r.status_code == 200, r.text
    else:
        status, answer = refused if isinstance(refused, tuple) else (400, refused)
        assert (
            r.status_code,
            r.headers["content-type"],
            r.content if isinstance(answer, bytes) else r.json(),
        ) == (status, "application/json;charset=UTF-8", answer), r.text


def test_jira_search_reads_a_jql_as_real_does(client, admin_h):
    assert _failures(_jql_search, _JQL_ROWS, client, admin_h) == {}


def test_jira_search_reads_a_null_jql_as_one_that_was_not_sent(client, admin_h):
    """Measured 2026-09-16: `{"jql": null}` draws the same unbounded-JQL refusal as `{}`. Read
    through a bare `str()` it is the string "None", which restricts nothing and reaches the whole
    visible corpus — the answer this refusal exists to replace."""
    r = client.post(
        "/atlassian/rest/api/3/search/jql",
        headers={**admin_h, "Content-Type": "application/json"},
        content='{"jql": null}',
    )
    assert r.status_code == 400, r.text
    assert r.json()["errorMessages"] == [
        "Unbounded JQL queries are not allowed here. Add a search restriction to the query."
    ]


_MAX_RESULTS_RANGE_MESSAGE = "The maxResults parameter must be between 1 and 5,000."


@pytest.mark.parametrize("value", [0, -1, 5001])
def test_jira_search_refuses_a_max_results_outside_the_range_on_get(client, admin_h, value):
    """Measured 2026-09-18 against Jira Cloud: real refuses `maxResults` outside 1-5000 on both
    methods."""
    r = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project = payments", "maxResults": value},
    )
    assert r.status_code == 400, r.text
    assert r.json() == {"errorMessages": [_MAX_RESULTS_RANGE_MESSAGE], "errors": {}}


@pytest.mark.parametrize("value", [1, 5000])
def test_jira_search_serves_a_max_results_at_the_range_bounds_on_get(client, admin_h, value):
    r = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project = payments", "maxResults": value},
    )
    assert r.status_code == 200, r.text


def test_jira_search_max_results_range_loses_to_a_bad_page_token_on_get(client, admin_h):
    """Measured: the token is decoded first, so a request wrong on both counts gets the token's
    refusal rather than the range's."""
    r = client.get(
        "/atlassian/rest/api/3/search/jql",
        headers=admin_h,
        params={"jql": "project = payments", "maxResults": -1, "nextPageToken": "not-a-token"},
    )
    assert r.status_code == 400, r.text
    assert r.json()["errorMessages"] == ["The provided next page token is invalid or expired."]


def test_jira_search_max_results_range_wins_over_the_unbounded_jql_refusal_on_get(client, admin_h):
    """Measured: an out-of-range `maxResults` with no `jql` at all is the range refusal, not the
    unbounded one."""
    r = client.get("/atlassian/rest/api/3/search/jql", headers=admin_h, params={"maxResults": -1})
    assert r.status_code == 400, r.text
    assert r.json()["errorMessages"] == [_MAX_RESULTS_RANGE_MESSAGE]


@pytest.fixture(scope="module")
def one_payments_issue(tmp_path_factory):
    """One public issue in project `payments`."""
    return tiny_corpus(
        tmp_path_factory.mktemp("one_payments_issue"),
        [
            {
                "source_type": "jira",
                "doc_id": "j-default",
                "project": "payments",
                "title": "T",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
            }
        ],
    )


@pytest.mark.parametrize("query", ["", "maxResults=", "maxResults=%20"])
def test_jira_search_default_page_size_is_never_checked_against_the_range(
    one_payments_issue, monkeypatch, query
):
    """`default_page_size` is Backlot's own setting, not a value the vendor ever validated, so a
    deployment that misconfigures it outside 1-5000 must not turn a request that sent no
    `maxResults` at all into a refusal — real never checks its own default against that range.
    An empty or whitespace-only value is the same "not really sent" case on real (see
    `_int_param`), so it gets the same exemption."""
    monkeypatch.setenv("BACKLOT_DEFAULT_PAGE_SIZE", "0")
    s = one_payments_issue
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        get_r = c.get(
            f"/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&{query}", headers=h
        )
        assert get_r.status_code == 200, get_r.text
        post_r = c.post(
            "/atlassian/rest/api/3/search/jql", headers=h, json={"jql": "project = payments"}
        )
        assert post_r.status_code == 200, post_r.text


@pytest.mark.parametrize("value", [0, -1, 5001, "0", "-1", "5001", None, 2147483647, -2147483648])
def test_jira_search_refuses_a_max_results_outside_the_range_on_post(client, admin_h, value):
    """Measured 2026-09-18: the same range applies to the POST body, and a JSON `null` is not the
    parameter unsent the way it is for `jql` — Jackson reads a null int field as `0`, which fails
    this same check. Both ends of Java's `int` bind and reach it too; see
    `_jira_search_max_results`."""
    r = _search_post(client, admin_h, jql="project = payments", maxResults=value)
    assert r.status_code == 400, r.text
    assert r.json() == {"errorMessages": [_MAX_RESULTS_RANGE_MESSAGE], "errors": {}}


@pytest.mark.parametrize("value", [1, 5000, "1", "5000"])
def test_jira_search_serves_a_max_results_at_the_range_bounds_on_post(client, admin_h, value):
    r = _search_post(client, admin_h, jql="project = payments", maxResults=value)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("value,want_len", [("5", 3), (1.5, 1)])
def test_jira_search_post_coerces_a_max_results_the_vendor_coerces(
    client, admin_h, value, want_len
):
    """Measured: a digit string is read as the number it names — `"5"` serves the whole
    three-issue project here — and a float truncates towards zero, so `1.5` serves one issue,
    where a non-numeral string and a boolean are refused instead."""
    r = _search_post(client, admin_h, jql="project = payments", maxResults=value)
    assert r.status_code == 200, r.text
    assert len(r.json()["issues"]) == want_len


def _bean(members: str, jql: str | None = '"project = payments"') -> str:
    """A `search/jql` POST body: `jql` first unless ``jql`` is None, then ``members`` as written."""
    return "{" + ", ".join(m for m in (jql and f'"jql": {jql}', members) if m) + "}"


_BEAN_REFUSED = {"errorMessages": [errors_atlassian.BODY_NOT_AN_OBJECT]}
_RECONCILE_NULL = {
    "message": 'Cannot invoke "java.util.List.stream()" because "reconcileIssues" is null',
    "status-code": 500,
    "stack-trace": "",
}


def _properties_null(index: int) -> dict:
    return {"message": f"at index {index}", "status-code": 500, "stack-trace": ""}


# What real answers for a search body's bean members: a value of each of the five other than
# `fields` that Backlot does not act on, alone and beside a second refusal (the rules are
# `_jira_bean_boolean_ok`, `_jira_reconcile_issue_ok`, the cap on `reconcileIssues` and where
# `jira_search` raises the two 500s); then each member, `fields` too, at a value the bean takes; and
# bytes after a complete body. `None` is a 200.
_BEAN_MEMBER_ROWS = [
    *[(_bean(f'"expand": {v}'), None) for v in ('"bogus"', '""', "1", "1.5", "true", "null")],
    *[(_bean(f'"expand": {v}'), _BEAN_REFUSED) for v in ("[]", '["names"]', "[1]", "{}")],
    *[
        (_bean(f'"{member}": {v}'), None)
        for member in ("fieldsByKeys", "failFast")
        for v in (
            *("false", "null", "0", "2", "-1", "9223372036854775808"),
            *('"true"', '"True"', '"TRUE"', '"false"', '"False"', '"FALSE"', '" TRUE "'),
            *('""', '" "', '"null"'),
            json.dumps(chr(1) + "true"),
        )
    ],
    *[
        (_bean(f'"{member}": {v}'), _BEAN_REFUSED)
        for member in ("fieldsByKeys", "failFast")
        for v in (
            *('"yes"', '"x"', '"tRuE"', '"NULL"', '"1"', '"\\u00a0true"'),
            *("1.5", "1.0", "[]", "{}"),
        )
    ],
    *[
        (_bean(f'"properties": {v}'), None)
        for v in ("[1]", "[1.5]", "[true]", '[""]', "[]", "null")
    ],
    *[
        (_bean(f'"properties": {v}'), _BEAN_REFUSED)
        for v in ('"prop1"', '""', "1", "{}", "[[1]]", "[{}]", "[null, [1]]", "[{}, null]")
    ],
    *[
        (_bean(f'"properties": {v}'), _properties_null(i))
        for v, i in (("[null]", 0), ('["a", null]', 1), ('["a", "b", null, null]', 2))
    ],
    *[
        (_bean(f'"reconcileIssues": {v}'), None)
        for v in (
            *("[]", "[null]", "[1, null, 2]", "[-1]", "[-9223372036854775808]"),
            *("[1.5]", "[1e2]", "[9.2e18]", "[-9.2e18]"),
            *("[9223372036854775807.0]", "[-9223372036854775808.0]", '["%s1"]' % ("0" * 999)),
            *('["1"]', '[" 1"]', '["+1"]', '["01"]', '["\\u0661"]', '["\\u0665"]'),
            *('["9223372036854775807"]',),
            *('[""]', '[" "]', '["null"]', json.dumps([chr(1) + "1"])),
        )
    ],
    *[
        (_bean(f'"reconcileIssues": {v}'), _BEAN_REFUSED)
        for v in (
            *('["a"]', "[true]", "1", '"1"', "{}", "[[1]]", '[null, "a"]'),
            *("[9223372036854775808]", "[-9223372036854775809]", "[9.3e18]", "[-1e19]"),
            *('["1.5"]', '["1e2"]', '["0x10"]', '["1_000"]', '["\\u00a01"]'),
            *('["9223372036854775808"]', '["%s1"]' % ("0" * 1000), '["\\ud835\\udfd3"]'),
            *("[9223372036854777856.0]", "[-9223372036854777856.0]"),
        )
    ],
    (_bean('"reconcileIssues": null'), _RECONCILE_NULL),
    # The two 500s beside a second refusal.
    (_bean('"reconcileIssues": null', jql=None), errors_atlassian.unbounded_jql().body),
    (
        _bean('"reconcileIssues": null, "maxResults": 0'),
        errors_atlassian.max_results_out_of_range().body,
    ),
    (
        _bean('"maxResults": 0, "reconcileIssues": null'),
        errors_atlassian.max_results_out_of_range().body,
    ),
    (
        _bean('"reconcileIssues": null, "nextPageToken": "bogus"'),
        errors_atlassian.bad_page_token().body,
    ),
    (_bean('"reconcileIssues": null, "maxResults": "abc"'), _BEAN_REFUSED),
    (_bean('"maxResults": "abc", "reconcileIssues": null'), _BEAN_REFUSED),
    (_bean('"reconcileIssues": null, "bogus": 1'), _BEAN_REFUSED),
    (_bean('"reconcileIssues": null', jql='"project = ZZZNOPE999"'), _RECONCILE_NULL),
    (_bean('"properties": [null], "reconcileIssues": ["a"]'), _BEAN_REFUSED),
    (_bean('"reconcileIssues": ["a"], "properties": [null]'), _BEAN_REFUSED),
    (_bean('"properties": [null], "maxResults": "abc"'), _BEAN_REFUSED),
    (_bean('"maxResults": "abc", "properties": [null]'), _BEAN_REFUSED),
    (_bean('"properties": [null], "expand": []'), _BEAN_REFUSED),
    (_bean('"properties": [null], "bogus": 1'), _BEAN_REFUSED),
    *[
        (raw, _properties_null(0))
        for raw in (
            _bean('"properties": [null]', jql=None),
            _bean('"properties": [null], "maxResults": 0'),
            _bean('"properties": [null], "nextPageToken": "bogus"'),
            _bean('"properties": [null], "reconcileIssues": null'),
            _bean('"reconcileIssues": null, "properties": [null]'),
        )
    ],
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(50)]}'),
        None,
    ),
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}'),
        _RECONCILE_TOO_MANY,
    ),
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}', jql=None),
        _RECONCILE_TOO_MANY,
    ),
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}, "maxResults": 0'),
        _RECONCILE_TOO_MANY,
    ),
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}, "nextPageToken": "bogus"'),
        errors_atlassian.bad_page_token().body,
    ),
    # A null or an empty element counts toward the cap; a 500 and a binding refusal come first.
    *[
        (_bean('"reconcileIssues": ' + json.dumps(ids)), want)
        for ids, want in (
            ([10000 + i for i in range(50)] + [None], _RECONCILE_TOO_MANY),
            ([10000 + i for i in range(50)] + [""], _RECONCILE_TOO_MANY),
            ([None] * 50, None),
            ([None] * 51, _RECONCILE_TOO_MANY),
        )
    ],
    (
        _bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}, "properties": [null]'),
        _properties_null(0),
    ),
    (_bean(f'"reconcileIssues": {[10000 + i for i in range(51)]}, "failFast": "x"'), _BEAN_REFUSED),
    # Measured 2026-09-18: real's `SearchAndReconcileRequestBean` takes each member, `fields` too, so
    # the unknown-field refusal does not catch these though Backlot acts on none of them.
    *[
        (json.dumps({"jql": "project = payments", field: value}), None)
        for field, value in (
            ("fields", ["summary"]),
            ("fields", [1, None, True]),
            ("fieldsByKeys", True),
            ("failFast", True),
            ("expand", "names"),
            ("properties", ["prop1"]),
            ("reconcileIssues", [1, 2]),
        )
    ],
    # Measured: bytes after a complete body are answered 200, the vendor's parser reading the first
    # value and letting the rest go where a whole-input JSON read would refuse it.
    *[
        (json.dumps({"jql": "project = payments"}) + tail, None)
        for tail in (" trailing", " " + "[" * 1001)
    ],
]


def _bean_member(client, admin_h, raw, want):
    r = client.post(
        "/atlassian/rest/api/3/search/jql",
        headers={**admin_h, "Content-Type": "application/json"},
        content=raw,
    )
    if want is None:
        assert r.status_code == 200 and r.json()["issues"], r.text
    else:
        assert (r.status_code, r.json()) == (want.get("status-code", 400), want), r.text
        assert r.headers["content-type"] == "application/json;charset=UTF-8"


def test_jira_search_post_binds_the_members_it_does_not_act_on_as_real_binds_them(client, admin_h):
    assert _failures(_bean_member, _BEAN_MEMBER_ROWS, client, admin_h) == {}


def test_jira_search_advertises_both_its_methods_when_it_refuses_a_third(client, admin_h):
    """Measured: real answers `PUT` with `Allow: POST, GET`. The header is the measured table's
    (`errors.atlassian.jira_allow`), which is keyed by the path whatever route serves it."""
    for version in ("2", "3"):
        r = client.request("PUT", f"/atlassian/rest/api/{version}/search/jql", headers=admin_h)
        assert r.status_code == 405, r.text
        assert set(r.headers["allow"].replace(" ", "").split(",")) == {"GET", "POST"}


def test_jira_search_declares_each_placement_on_the_method_that_reads_it(client):
    """The served spec has to make the split discoverable, or a generated client keeps sending a
    POST cursor in the query string and never sees why it does not page."""
    paths = client.app.openapi()["paths"]["/atlassian/rest/api/3/search/jql"]
    assert {p["name"] for p in paths["get"]["parameters"]} == {
        "jql",
        "maxResults",
        "nextPageToken",
        "fields",
    }
    assert "requestBody" not in paths["get"]
    assert "parameters" not in paths["post"] or paths["post"]["parameters"] == []
    assert paths["post"]["requestBody"]["required"] is True


#: a `Content-Type` Spring cannot read, which the 415 names no type for
_UNREAD = object()


@pytest.mark.parametrize(
    "content_type,named,slash",
    [
        (None, "null", ""),
        (None, "null", "/"),
        ("text/plain", "text/plain", ""),
        ("TEXT/Plain;Charset=UTF-8", "text/plain;Charset=UTF-8", ""),
        ("foo", _UNREAD, ""),
        ("application/json;q=0x1p1024", _UNREAD, ""),
        # measured 2026-10-16
        ("application/json" + chr(0xA0), _UNREAD, ""),
        (chr(0x85) + "application/json", _UNREAD, ""),
        ("application/xml", "application/xml", ""),
        ("*/*", "*/*", ""),
    ],
)
def test_jira_search_post_refuses_a_media_type_it_does_not_read(
    client, admin_h, content_type, named, slash
):
    """The 415 ``routers.atlassian._refuse_a_search_media_type`` describes: the header decides
    before the bytes are looked at, so the JSON body sent with each of these is never reached. Names
    the type as Spring reads it, sends Accept, and carries none of the rate-limit headers."""
    headers = dict(admin_h)
    if content_type is not None:
        headers["Content-Type"] = content_type.encode("latin-1")
    request = client.build_request(
        "POST",
        f"/atlassian/rest/api/3/search/jql{slash}",
        headers=headers,
        content=json.dumps({"jql": "project = payments"}),
    )
    r = _send_as_latin1(client, request)
    assert r.status_code == 415, r.text
    assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
    assert r.headers["accept"] == "application/json"
    assert "x-aaccountid" in r.headers
    for name in ("ratelimit", "ratelimit-policy", "x-ratelimit-limit", "x-ratelimit-remaining"):
        assert name not in r.headers
    assert r.json() == {
        "type": "about:blank",
        "title": "Unsupported Media Type",
        "status": 415,
        "detail": (
            "Could not parse Content-Type."
            if named is _UNREAD
            else f"Content-Type '{named}' is not supported."
        ),
        "instance": f"/rest/api/3/search/jql{slash}",
    }


def test_jira_search_post_reads_the_media_type_the_way_real_matches_it(client, admin_h):
    """Case-insensitive, and a parameter Spring can read changes nothing: real reads all four."""
    statuses = {
        content_type: client.post(
            "/atlassian/rest/api/3/search/jql",
            headers={**admin_h, "Content-Type": content_type},
            content=json.dumps({"jql": "project = payments"}),
        ).status_code
        for content_type in (
            "application/json",
            "APPLICATION/JSON",
            "application/json; charset=utf-8",
            "application/json;q=0.5",
        )
    }
    assert statuses == dict.fromkeys(statuses, 200)


_NOT_AN_OBJECT = [
    # "no content" is about LENGTH, not emptiness after stripping
    ("", "No content to map to Object due to end of input"),
    ("null", "No content to map to Object due to end of input"),
    ("{", "There was an error parsing JSON. Check that your request body is valid."),
    ("[]", "Invalid request payload. Refer to the REST API documentation and try again."),
    # a body that parses to anything but an object, whatever that anything is
    ("5", "Invalid request payload. Refer to the REST API documentation and try again."),
    ('"x"', "Invalid request payload. Refer to the REST API documentation and try again."),
    ("true", "Invalid request payload. Refer to the REST API documentation and try again."),
    # whitespace alone is NOT the parse error a JSON reader would raise, and not "no content"
    ("   ", "Invalid request payload. Refer to the REST API documentation and try again."),
    # constants Python's reader takes and real's does not (see `_reject_json_constant`)
    *[
        (
            '{"jql": "project = payments", "maxResults": %s}' % value,
            errors_atlassian.BODY_UNPARSEABLE,
        )
        for value in ("NaN", "Infinity", "-Infinity")
    ],
    # `1e400` reads as an infinite float, past Java's `int` (see `_jira_search_max_results`).
    # Measured 2026-09-18: Jackson refuses a non-numeral string or a boolean with the body-wide
    # sentence, naming no parameter. A number past Java's `int` draws the same sentence, a fraction
    # past it included, up to the 1000 digits real still reads (see `_jira_json_number`).
    *[
        (
            '{"jql": "project = payments", "maxResults": %s}' % value,
            errors_atlassian.BODY_NOT_AN_OBJECT,
        )
        for value in (
            *("1e400", "-1e400", '"abc"', "true", "false", "2147483648", "-2147483649"),
            *("2147483647.5", "-2147483648.5", "1" * 1000, "-" + "1" * 1000),
        )
    ],
    # a `fields` that is not a list of scalars (see `jira_search`)
    *[
        (
            json.dumps({"jql": "project = payments", "fields": fields}),
            errors_atlassian.BODY_NOT_AN_OBJECT,
        )
        for fields in ([["id"]], [{}], {}, "id")
    ],
    # measured 2026-09-18: an undeclared member is refused, not ignored, and so is a `jql` or a
    # `nextPageToken` shaped as a list or an object, where a scalar one is coerced to a string and
    # reaches the (lenient) JQL parser or the token decoder (`bad_page_token`) instead
    *[
        (json.dumps({"jql": "project = payments", **member}), errors_atlassian.BODY_NOT_AN_OBJECT)
        for member in (
            {"startAt": 0},
            {"bogus": 1},
            {"jql": ["order by created"]},
            {"nextPageToken": ["abc"]},
            {"nextPageToken": {"a": 1}},
        )
    ],
    # JSON's whitespace is the four ASCII ones, so a non-breaking space in front is not skipped,
    # and bytes that are not UTF-8 are not repaired into U+FFFD and then parsed: bytes TRAILING a
    # complete value are ignored, the leading ones not so freely, each measured rather than taken
    # from a JSON reader's own defaults
    ("\xa0{}", "There was an error parsing JSON. Check that your request body is valid."),
    (
        b'{"jql": "project = payments\xff"}',
        "Invalid request payload. Refer to the REST API documentation and try again.",
    ),
    # nested past the recursion limit of Python 3.11's reader (999) and of 3.13's (100000),
    # so each row pins the answer on one side of a limit that moves with the Python
    *[
        pytest.param(
            '{"jql": "project = payments", "fields": %s"id"%s}' % ("[" * depth, "]" * depth),
            errors_atlassian.BODY_NOT_AN_OBJECT,
            id=f"fields-nested-{depth}",
        )
        for depth in (999, 100_000)
    ],
    # a number past 1000 digits inside a list or an object, whichever member holds it (see
    # `_jira_search_body`); as the body or a member's value it is
    # `test_jira_search_post_refuses_a_number_past_1000_digits_as_failed_read`
    *[
        pytest.param(raw, errors_atlassian.BODY_NOT_AN_OBJECT, id=name)
        for name, raw in [
            ("fields-list", '{"jql": "project = payments", "fields": [%s]}' % ("1" * 1001)),
            (
                "properties-list",
                '{"jql": "project = payments", "properties": [%s]}' % ("1" * 5000),
            ),
            (
                "reconcileIssues-nested",
                '{"jql": "project = payments", "reconcileIssues": [[%s]]}' % ("1" * 1001),
            ),
            (
                "expand-object",
                '{"jql": "project = payments", "expand": {"a": %s}}' % ("1" * 1001),
            ),
            ("body-list", "[%s]" % ("1" * 1001)),
        ]
    ],
]


def _not_an_object(client, admin_h, raw, message):
    """Three sentences, measured."""
    r = client.post(
        "/atlassian/rest/api/3/search/jql",
        headers={**admin_h, "Content-Type": "application/json"},
        content=raw,
    )
    assert r.status_code == 400, r.text
    assert r.json() == {"errorMessages": [message]}


def test_jira_search_post_refuses_a_body_it_cannot_turn_into_an_object(client, admin_h):
    assert _failures(_not_an_object, _NOT_AN_OBJECT, client, admin_h) == {}


_SEARCH_V3 = "/rest/api/3/search/jql"


_PAST_1000_DIGITS = [
    pytest.param(_SEARCH_V3, body, _SEARCH_V3, id=name)
    for name, body in [
        ("maxResults-1001", '{"jql": "x", "maxResults": %s}' % ("1" * 1001)),
        ("maxResults-negative-1001", '{"jql": "x", "maxResults": -%s}' % ("1" * 1001)),
        ("maxResults-4301", '{"jql": "x", "maxResults": %s}' % ("1" * 4301)),
        ("maxResults-5000", '{"jql": "x", "maxResults": %s}' % ("1" * 5000)),
        ("maxResults-1000-then-fraction", '{"jql": "x", "maxResults": %s.5}' % ("1" * 1000)),
        ("maxResults-exponent", '{"jql": "x", "maxResults": 1.%se1}' % ("1" * 999)),
        ("jql", '{"jql": %s}' % ("1" * 1001)),
        ("nextPageToken", '{"jql": "x", "nextPageToken": %s}' % ("1" * 1001)),
        ("expand", '{"jql": "x", "expand": %s}' % ("1" * 5000)),
        ("fieldsByKeys", '{"jql": "x", "fieldsByKeys": %s}' % ("1" * 1001)),
        ("properties", '{"jql": "x", "properties": %s}' % ("1" * 1001)),
        ("reconcileIssues", '{"jql": "x", "reconcileIssues": %s}' % ("1" * 1001)),
        ("fields", '{"jql": "x", "fields": %s}' % ("1" * 1001)),
        ("undeclared-member", '{"jql": "x", "bogus": %s}' % ("1" * 1001)),
        ("body-1001", "1" * 1001),
        ("body-5000", "1" * 5000),
    ]
] + [
    # the path a refusal echoes, as `_echoed_path` gives it
    pytest.param(path, '{"jql": %s}' % ("1" * 1001), echoed, id=path)
    for path, echoed in [
        ("/rest/api/3/search/jql/", "/rest/api/3/search/jql/"),
        ("/rest/api/3//search/jql", _SEARCH_V3),
        ("/rest/api/2/search/jql", "/rest/api/2/search/jql"),
    ]
]


def _past_1000_digits(client, admin_h, path, raw, echoed):
    """A number literal past 1000 digits, the fraction's and exponent's counted, is real's
    problem+json refusal as the body or as any member's value (see `_jira_search_body`); inside a
    list or an object it is a row of
    `test_jira_search_post_refuses_a_body_it_cannot_turn_into_an_object`."""
    r = client.post(
        f"/atlassian{path}",
        headers={**admin_h, "Content-Type": "application/json"},
        content=raw,
    )
    assert r.status_code == 400, r.text
    assert r.headers["content-type"] == "application/problem+json;charset=UTF-8"
    assert r.json() == {
        "type": "about:blank",
        "title": "Bad Request",
        "status": 400,
        "detail": "Failed to read request",
        "instance": echoed,
    }


def test_jira_search_post_refuses_a_number_past_1000_digits_as_failed_read(client, admin_h):
    assert _failures(_past_1000_digits, _PAST_1000_DIGITS, client, admin_h) == {}


def test_jira_search_post_with_no_body_at_all_is_the_media_type_refusal(client, admin_h):
    """No body at all is the media-type refusal: the query string
    `POST search/jql?jql=…&maxResults=1` carries is never reached, because the missing header
    refuses the request first."""
    r = client.post(
        "/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&maxResults=1", headers=admin_h
    )
    assert r.status_code == 415, r.text
    assert r.json()["detail"] == "Content-Type 'null' is not supported."


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("project", ["payments", "ZZZNOPE999"])
def test_jira_search_refuses_a_page_token_it_cannot_decode(client, admin_h, method, project):
    """Measured on both methods, identically, and unaffected by whether the JQL's project
    resolves: 2026-09-16, `project = ZZZNOPE999` (matching no project) with a bogus
    `nextPageToken` still draws the 400 on real, not the unresolved-project's empty page."""
    jql = f"project = {project}"
    if method == "get":
        r = client.get(
            f"/atlassian/rest/api/3/search/jql?jql={quote(jql)}&nextPageToken=BOGUS",
            headers=admin_h,
        )
    else:
        r = _search_post(client, admin_h, jql=jql, nextPageToken="BOGUS")
    assert r.status_code == 400, r.text
    assert r.json()["errors"] == {}
    assert r.json()["errorMessages"] == ["The provided next page token is invalid or expired."]


def test_jira_search_still_pages_on_a_token_it_issued(client, admin_h):
    """The refusal above must not catch the tokens Backlot hands out, on either method."""
    first = client.get(
        "/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&maxResults=1&fields=summary",
        headers=admin_h,
    ).json()
    assert (
        client.get(
            f"/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&maxResults=1"
            f"&nextPageToken={first['nextPageToken']}&fields=summary",
            headers=admin_h,
        ).json()["issues"][0]["key"]
        != first["issues"][0]["key"]
    )


# Method, JQL, whether real refuses a token minted by `project = payments` for it.
# The served rows carry another `maxResults` than the minting request, and one of them
# arrives by POST: the binding is on the JQL alone, not on the page size or the method.
# Without a token the last four JQLs draw another answer: a refusal, or no issues for the
# project no one has.
_PAGE_TOKEN_ROWS = [
    ("get", "project is not EMPTY", True),
    ("get", "project = payments ORDER BY created ASC", True),
    ("get", "project  =  payments", True),
    ("post", "project is not EMPTY", True),
    ("get", "project = payments", False),
    ("post", "project = payments", False),
    ("get", "", True),
    ("get", "ORDER BY created", True),
    ("get", "project = = payments", True),
    ("get", "project = ZZZNOPE999", True),
]


def _jql_page_token(client, admin_h, first, keys, method, jql, refused):
    token = first["nextPageToken"]
    if method == "get":
        r = client.get(
            "/atlassian/rest/api/3/search/jql",
            headers=admin_h,
            params={"jql": jql, "maxResults": 3, "nextPageToken": token, "fields": "summary"},
        )
    else:
        r = _search_post(
            client, admin_h, jql=jql, maxResults=3, nextPageToken=token, fields=["summary"]
        )
    if refused:
        assert r.status_code == 400, r.text
        assert r.json() == {
            "errorMessages": ["The provided next page token is invalid or expired."],
            "errors": {},
        }
    else:
        assert r.status_code == 200, r.text
        assert [i["key"] for i in r.json()["issues"]] == keys[1:]


def test_jira_search_binds_a_page_token_to_the_jql_that_minted_it(client, admin_h):
    """A token from the first page of `project = payments` is served with that `jql` alone, at
    the issues after the first; what real was measured to answer is at `jira_search`."""
    url = "/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&fields=summary"
    first = client.get(f"{url}&maxResults=1", headers=admin_h).json()
    keys = [i["key"] for i in client.get(f"{url}&maxResults=4", headers=admin_h).json()["issues"]]
    assert len(keys) == 3
    assert _failures(_jql_page_token, _PAGE_TOKEN_ROWS, client, admin_h, first, keys) == {}


# --- a wrong method: two products, two shapes (#233) ---------------------------------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/wiki/rest/api/space/{key}/permission"),
        ("put", "/wiki/rest/api/content"),
    ],
)
def test_confluence_refuses_a_wrong_method_with_springs_errors_list_and_no_allow(
    client, admin_h, method, path
):
    """Both requests measured on Confluence Cloud, 2026-09-16. The shape and what it costs a
    client are in ``errors.atlassian.method_not_allowed``; this holds it on the wire, including the
    title naming the method that arrived."""
    key = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"][0]["key"]
    r = getattr(client, method)(f"/atlassian{path}".format(key=key), headers=admin_h)
    assert r.status_code == 405, r.text
    assert r.headers["content-type"] == "application/json"
    assert "allow" not in r.headers
    assert r.json() == {
        "errors": [
            {
                "status": 405,
                "code": "METHOD_NOT_ALLOWED",
                "title": (
                    "org.springframework.web.HttpRequestMethodNotSupportedException: "
                    f"Request method '{method.upper()}' not supported"
                ),
            }
        ]
    }


_WRONG_METHODS = [
    (*row, slash)
    for row in [
        # the rows down to `project/search` measured on Jira Cloud, 2026-09-16, by sending a method
        # the vendor defines on no route of that path; real's ORDER varies per response, so only the
        # set is real's and the order below is ``errors.atlassian.jira_allow``'s
        ("post", "/rest/api/3/serverInfo", "GET"),
        ("put", "/rest/api/3/field", "GET, POST"),
        ("post", "/rest/api/3/issue/PAY-1", "GET, PUT, DELETE"),
        ("put", "/rest/api/3/issue/PAY-1/comment", "GET, POST"),
        ("put", "/rest/api/2/search/jql", "GET, POST"),
        # the row the vendor's own document disagrees with: it declares GET alone on
        # `project/search`
        ("post", "/rest/api/3/project/search", "GET, PUT, DELETE"),
        # measured on the day ``errors.atlassian._JIRA_ALLOW`` gives, the set Jira's own document
        # declares
        ("post", "/rest/api/3/issueLinkType/10003", "GET, PUT, DELETE"),
        # an escape in the path, echoed as ``errors.atlassian.echoed_spelling`` spells it
        ("post", "/rest/api/3/issue/A%20B", "GET, PUT, DELETE"),
        ("post", "/rest/api/3/issue/A%23B", "GET, PUT, DELETE"),
        ("post", "/rest/api/3/issue/A%3FB", "GET, PUT, DELETE"),
        # a path Jira's documents publish at and no route serves, `Allow` naming every method they
        # publish on a template it matches; ``errors.atlassian._JIRA_PUBLISHED_OPS`` and
        # ``routers.atlassian.unmatched_path`` record the measurements
        ("delete", "/rest/api/3/myself", "GET"),
        ("put", "/rest/api/3/myself", "GET"),
        ("post", "/rest/api/3/myself", "GET"),
        ("delete", "/rest/api/3/instance/license", "GET"),
        ("post", "/rest/api/3/instance/license", "GET"),
        ("delete", "/rest/api/2/invalid-jqls-access-log", "GET"),
        ("put", "/rest/api/2/invalid-jqls-access-log", "GET"),
        ("post", "/rest/api/3/dashboard/search", "DELETE, GET, PUT"),
        ("post", "/rest/api/3/filter/favourite", "DELETE, GET, PUT"),
        ("post", "/rest/api/3/issuetype/project", "DELETE, GET, PUT"),
        # the `/rest/api/2` spelling of an operation only the v3 document publishes, as its
        # `/rest/api/3` one (``errors.atlassian.JIRA_V2_SPELLINGS``)
        ("delete", "/rest/api/2/bulk/issues/watch", "POST"),
        ("delete", "/rest/api/3/bulk/issues/watch", "POST"),
        ("put", "/rest/api/2/bulk/issues/fields", "GET, POST"),
        ("put", "/rest/api/3/bulk/issues/fields", "GET, POST"),
        ("delete", "/rest/atlassian-connect/1/service-registry", "GET"),
        ("put", "/rest/atlassian-connect/1/app/module/dynamic", "DELETE, GET, POST"),
        ("put", "/rest/atlassian-connect/1/migration/x/y/task", "GET, POST"),
        ("post", "/rest/forge/1/app/properties", "GET"),
        ("get", "/rest/internal/api/latest/worklog/bulk", "POST"),
    ]
    # a trailing slash on the plain path and on each escape
    for slash in ("", "/")
    if not slash or row[1] == "/rest/api/3/serverInfo" or "%" in row[1]
]
assert sum(slash == "/" for *_, slash in _WRONG_METHODS) == 4


@pytest.mark.parametrize("method,path,allow,slash", _WRONG_METHODS)
def test_jira_refuses_a_wrong_method_as_rfc_7807_naming_the_methods_it_takes(
    client, admin_h, method, path, allow, slash
):
    r = getattr(client, method)(f"/atlassian{path}{slash}", headers=admin_h)
    assert r.status_code == 405, r.text
    assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
    assert r.headers["allow"] == allow
    assert r.json() == {
        "type": "about:blank",
        "title": "Method Not Allowed",
        "status": 405,
        "detail": f"Method '{method.upper()}' is not supported.",
        "instance": f"{path}{slash}",
    }


@pytest.mark.parametrize(
    "table",
    [errors_atlassian.jira_allow, errors_atlassian.jira_options_allow],
    ids=["405", "options"],
)
def test_every_jira_route_carries_a_measured_allow(client, table):
    """The `Allow` tables, the 405's and the OPTIONS', are keyed by route, so a route added later
    without a row would answer a 405 naming whatever methods Backlot happens to declare — which is
    Backlot's truth, not the vendor's — and an OPTIONS with no `Allow` at all. This is the reminder
    to measure one."""
    paths = [
        p for p in client.get("/openapi.json").json()["paths"] if p.startswith("/atlassian/rest")
    ]
    assert paths
    assert [p for p in paths if table(p) is None] == []


# --- the space reads (#234) -----------------------------------------------------------------


def test_confluence_space_reads_carry_the_identifiers_and_links_real_sends(client, admin_h):
    """Measured 2026-09-16 on a global space and two personal ones. The two reads agree on every
    field but `_links`: inside the listing a space carries `webui` and `self` alone, where the
    single read carries `context`, `collection` and `base` beside them."""
    from backlot import synth
    from backlot.config import get_settings

    listed = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"][0]
    key = listed["key"]
    single = client.get(f"/atlassian/wiki/rest/api/space/{key}", headers=admin_h).json()
    cloud = synth.atlassian_cloud_id(get_settings().org_name)

    for space in (listed, single):
        assert space["ari"] == f"ari:cloud:confluence:{cloud}:space/{space['id']}"
        assert space["alias"] == space["key"]
        assert space["status"] == "current"
        assert len(space["_expandable"]) == 13
        assert space["_expandable"]["permissions"] == ""
        assert space["_expandable"]["theme"] == f"/rest/api/space/{key}/theme"

    assert sorted(listed["_links"]) == ["self", "webui"]
    assert sorted(single["_links"]) == ["base", "collection", "context", "self", "webui"]
    assert single["_links"]["collection"] == "/rest/api/space"
    assert single["_links"]["webui"] == f"/spaces/{key}"


def test_confluence_blog_post_links_take_the_forms_real_sends(tmp_path):
    """A blog post's `editui`, `edituiv2` and `webui`, on the content read, a listing row and a
    search row; `_confluence_page` records the measurement."""
    from backlot import synth

    post = {
        "source_type": "confluence",
        "space": "eng",
        "subtype": "blogpost",
        "content": "Body.",
        "author_email": "ava@acme.com",
        "visibility": "public",
    }
    rows = [
        # title, created, what follows `/blog/` in `webui`
        ("Post", "2026-12-15T05:59:55Z", "2026/12/15/{id}/Post"),
        ("Q3: roadmap & plans", "2024-03-06T01:34:10Z", "2024/03/06/{id}/Q3+roadmap+plans"),
        ("  v1.2_rc-1 (draft)! ", "2024-05-12T23:59:59Z", "2024/05/12/{id}/v1.2_rc-1+draft"),
        ("Caf\u00e9\u2014menu + prices", "2025-01-01T00:00:00Z", "2025/01/01/{id}/Caf+menu+prices"),
        ("\uc124\uce58 \uc548\ub0b4", "2019-01-14T09:00:00Z", "2019/01/14/{id}"),
    ]
    settings = tiny_corpus(
        tmp_path,
        [
            {**post, "doc_id": f"b-{i}", "title": title, "created": created, "updated": created}
            for i, (title, created, _) in enumerate(rows)
        ],
    )
    key = synth.confluence_space_key("eng")
    answered, expected = [], []
    with client_for(settings, reload=True) as c:
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
        headers = {"Authorization": f"Bearer {token}"}
        api = "/atlassian/wiki/rest/api"
        listed = c.get(f"{api}/content", headers=headers, params={"type": "blogpost"}).json()
        by_title = {r["title"]: r for r in listed["results"]}
        for title, _, dated in rows:
            row = by_title[title]
            cid = row["id"]
            read = c.get(f"{api}/content/{cid}", headers=headers).json()["_links"]
            found = c.get(
                f"{api}/search",
                headers=headers,
                params={"cql": f"id={cid}", "expand": "content.space"},
            ).json()["results"][0]
            answered.append(
                (
                    [read[name] for name in ("editui", "edituiv2", "webui")],
                    [row["_links"][name] for name in ("editui", "webui")],
                    [found["content"]["_links"][n] for n in ("editui", "webui")],
                    found["url"],
                )
            )
            edit = f"/spaces/{key}/blog/edit-v2/{cid}"
            webui = f"/spaces/{key}/blog/" + dated.format(id=cid)
            expected.append(([edit, edit, webui], [edit, webui], [edit, webui], webui))
    assert answered == expected


def test_confluence_content_read_carries_the_links_and_history_real_sends(client, admin_h):
    """A content read's `_links`, and the `history` a read, a listing row and a search row serve,
    carry the members real sends in real's order; `_confluence_page` records the measurement."""
    cid = client.get("/atlassian/wiki/rest/api/content", headers=admin_h).json()["results"][0]["id"]

    def read(**params):
        return client.get(f"/atlassian/wiki/rest/api/content/{cid}", headers=admin_h, params=params)

    key = read(expand="space").json()["space"]["key"]

    links = read(expand="history.lastUpdated").json()["_links"]
    assert list(links) == [
        "editui",
        "webui",
        "edituiv2",
        "context",
        "self",
        "tinyui",
        "collection",
        "base",
    ]
    assert [
        links[name] for name in ("editui", "edituiv2", "context", "self", "collection", "base")
    ] == [
        f"/spaces/{key}/pages/edit-v2/{cid}",
        f"/spaces/{key}/pages/edit-v2/{cid}",
        "/wiki",
        f"http://testserver/wiki/rest/api/content/{cid}",
        "/rest/api/content",
        "http://testserver/wiki",
    ]

    listed = client.get(
        "/atlassian/wiki/rest/api/content", headers=admin_h, params={"expand": "history"}
    ).json()["results"][0]
    found = client.get(
        "/atlassian/wiki/rest/api/search",
        headers=admin_h,
        params={"cql": f"id={cid}", "expand": "content.history"},
    ).json()["results"][0]["content"]
    assert listed["id"] == found["id"] == cid
    edit = f"/spaces/{key}/pages/edit-v2/{cid}"
    assert [listed["_links"]["editui"], found["_links"]["editui"]] == [edit, edit]
    got = [
        (list(history), list(history["_expandable"].items()), history["_links"])
        for history in (
            read(expand="history").json()["history"],
            listed["history"],
            found["history"],
            read(expand="history.bogus").json()["history"],
            read(expand="history.lastUpdated").json()["history"],
            read(expand="history.previousVersion").json()["history"],
        )
    ]
    six = [
        ("lastUpdated", ""),
        ("previousVersion", ""),
        ("lastOwnedBy", ""),
        ("contributors", ""),
        ("nextVersion", ""),
        ("ownedBy", ""),
    ]
    members = ["latest", "createdBy", "createdDate", "_expandable", "_links"]
    to_history = {"self": f"http://testserver/wiki/rest/api/content/{cid}/history"}
    assert got == [
        (members, six, to_history),
        (members, six, to_history),
        (members, six, to_history),
        (members, six, to_history),
        (
            ["lastUpdated", *members],
            [
                ("previousVersion", ""),
                ("lastOwnedBy", ""),
                ("contributors", ""),
                ("nextVersion", ""),
                ("ownedBy", ""),
            ],
            to_history,
        ),
        (
            members,
            [
                ("lastUpdated", ""),
                ("lastOwnedBy", ""),
                ("contributors", ""),
                ("nextVersion", ""),
                ("ownedBy", ""),
            ],
            to_history,
        ),
    ]


def test_confluence_expands_permissions_with_one_entry_per_grant(tmp_path):
    """Real's unit is the grant, not the space — see ``_space_permissions`` for the counts behind
    that. A user grant is a single-user subject; a group or an org grant carries no `subjects` key
    at all, which is the shape real gives a principal it leaves collapsed. Its own corpus because
    the shared one carries no user grant on a Confluence space, so neither shape could be told from
    the other there."""
    corpus = [
        {
            "source_type": "confluence",
            "space": "open",
            "title": "Open",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "public",
        },
        {
            "source_type": "confluence",
            "space": "eng-only",
            "title": "Group",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "author_groups": ["engineering"],
            "visibility": "group",
        },
        {
            "source_type": "confluence",
            "space": "shared-private",
            "title": "Bob's",
            "content": "Body.",
            "author_email": "bob@acme.com",
            "visibility": "private",
        },
        {
            "source_type": "confluence",
            "space": "shared-private",
            "title": "Ava's",
            "content": "Body.",
            "author_email": "ava@acme.com",
            "visibility": "private",
        },
    ]
    settings = tiny_corpus(tmp_path, corpus)
    with client_for(settings, reload=True) as c:
        admin = {"Authorization": f"Bearer {settings.admin_token}"}
        spaces = c.get("/atlassian/wiki/rest/api/space?expand=permissions", headers=admin).json()
        by_name = {s["name"]: s["permissions"] for s in spaces["results"]}
        assert sorted(by_name) == ["eng-only", "open", "shared-private"]

        for name in ("open", "eng-only"):
            (entry,) = by_name[name]
            assert "subjects" not in entry, name
            assert entry["operation"] == {"operation": "read", "targetType": "space"}
            # an org grant is every MEMBER, not every visitor, and an anonymous caller is refused
            # before a space resolves — so neither flag is ever True here
            assert entry["anonymousAccess"] is False
            assert entry["unlicensedAccess"] is False

        # two user grants on one space are two entries, which is what makes the id a per-grant id
        private = by_name["shared-private"]
        assert len(private) == 2
        assert len({e["id"] for e in private}) == 2
        named = []
        for entry in private:
            users = entry["subjects"]["user"]
            assert users["size"] == len(users["results"]) == 1
            assert entry["subjects"]["_expandable"] == {"group": ""}
            named.append(users["results"][0]["email"])
        assert sorted(named) == ["ava@acme.com", "bob@acme.com"]

        ids = [e["id"] for perms in by_name.values() for e in perms]
        assert len(ids) == len(set(ids))

        # the subject is the object every Confluence read carries: measured 2026-09-17, real sends
        # the same thirteen keys for a roster subject, a page's `version.by` and its `createdBy`
        page = c.get(
            "/atlassian/wiki/rest/api/content?limit=1&expand=version,history", headers=admin
        ).json()["results"][0]
        subject = private[0]["subjects"]["user"]["results"][0]
        assert list(subject) == [
            "type",
            "accountId",
            "accountType",
            "email",
            "publicName",
            "profilePicture",
            "displayName",
            "isExternalCollaborator",
            "isGuest",
            "locale",
            "accountStatus",
            "_expandable",
            "_links",
        ]
        assert subject["accountStatus"] == "active"
        assert subject["isGuest"] is False and subject["isExternalCollaborator"] is False
        assert subject["_expandable"] == {"operations": "", "personalSpace": ""}
        assert subject["_links"]["self"] == (
            f"http://testserver/wiki/rest/api/user?accountId={subject['accountId']}"
        )
        for user in (page["version"]["by"], page["history"]["createdBy"]):
            assert list(user) == list(subject)


def test_confluence_both_space_reads_answer_the_same_roster(client, admin_h):
    """An expansion that is served leaves `_expandable`, which is how a client tells an expansion it
    got from one it asked for and did not, and the listing's entry is the single read's."""
    listed = client.get(
        "/atlassian/wiki/rest/api/space?expand=permissions", headers=admin_h
    ).json()["results"][0]
    single = client.get(
        f"/atlassian/wiki/rest/api/space/{listed['key']}?expand=permissions", headers=admin_h
    ).json()
    for space in (listed, single):
        assert space["permissions"]
        assert "permissions" not in space["_expandable"]
        assert len(space["_expandable"]) == 12
    assert single["permissions"] == listed["permissions"]


@pytest.mark.parametrize(
    "expand,description,permissions",
    [
        ("description", True, False),
        ("description.plain", True, False),
        ("description.view,permissions", True, True),
        ("permissions.bogus", False, True),
        ("descriptions", False, False),
        ("bogus", False, False),
        ("", False, False),
    ],
)
def test_confluence_expands_the_property_the_first_dotted_segment_names(
    client, admin_h, expand, description, permissions
):
    """Measured 2026-09-17 on `space/{key}`: the property is named by the FIRST dotted segment of
    each term, so `description.plain` and `permissions.bogus` both expand, and a term naming no
    property is ignored rather than refused — `expand=bogus` answers 200 with `_expandable` whole,
    as an absent `expand` does.

    Both reads take the expansion, so both are asserted: they share `_space`.
    """
    listed = client.get(f"/atlassian/wiki/rest/api/space?expand={expand}", headers=admin_h).json()[
        "results"
    ][0]
    single = client.get(
        f"/atlassian/wiki/rest/api/space/{listed['key']}?expand={expand}", headers=admin_h
    ).json()
    for space in (listed, single):
        assert ("description" in space) is description
        assert ("permissions" in space) is permissions
        assert ("description" in space["_expandable"]) is not description
        assert ("permissions" in space["_expandable"]) is not permissions


@pytest.mark.parametrize(
    "expand,served,expandable",
    [
        ("description", (), {"view": "", "plain": ""}),
        ("description.plain", ("plain",), {"view": ""}),
        ("description.view", ("view",), {"plain": ""}),
        ("description.plain,description.view", ("plain", "view"), None),
    ],
)
def test_confluence_description_carries_a_value_only_for_the_rendering_asked_for(
    client, admin_h, expand, served, expandable
):
    """Measured 2026-09-17 on `space/{key}`: the bare term carries no value at all, `.plain` and
    `.view` each carry one and leave the other in a nested `_expandable`, and asking for both leaves
    no `_expandable`. A client reading `description.plain.value` off the bare term gets nothing from
    real, so answering one there would be a body real does not send."""
    listed = client.get(f"/atlassian/wiki/rest/api/space?expand={expand}", headers=admin_h).json()[
        "results"
    ][0]
    single = client.get(
        f"/atlassian/wiki/rest/api/space/{listed['key']}?expand={expand}", headers=admin_h
    ).json()
    for space in (listed, single):
        got = space["description"]
        assert tuple(k for k in got if k != "_expandable") == served
        for rendering in served:
            assert got[rendering] == {
                "value": f"{space['name']} space",
                "representation": rendering,
                "embeddedContent": [],
            }
        assert got.get("_expandable") == expandable


def test_confluence_space_expand_homepage_serves_the_page_in_reals_order(client, admin_h):
    """Both space reads and `restriction/byOperation`'s nested space, as `_space`,
    `_space_expandable` and `_space_homepage` record real answering them."""
    bare_listed = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"][0]
    key = bare_listed["key"]
    bare_single = client.get(f"/atlassian/wiki/rest/api/space/{key}", headers=admin_h).json()
    assert list(bare_single["_expandable"]) == [
        "settings",
        "metadata",
        "identifiers",
        "roles",
        "icon",
        "typeSettings",
        "description",
        "history",
        "operations",
        "lookAndFeel",
        "permissions",
        "theme",
        "homepage",
    ]

    listed = client.get(
        f"/atlassian/wiki/rest/api/space?spaceKey={key}&expand=homepage", headers=admin_h
    ).json()["results"][0]
    single = client.get(
        f"/atlassian/wiki/rest/api/space/{key}?expand=homepage", headers=admin_h
    ).json()
    expected_expandable = [
        "settings",
        "metadata",
        "operations",
        "lookAndFeel",
        "identifiers",
        "permissions",
        "roles",
        "icon",
        "typeSettings",
        "description",
        "theme",
        "history",
    ]
    for space in (listed, single):
        assert list(space) == [
            "id",
            "ari",
            "key",
            "alias",
            "name",
            "homepage",
            "type",
            "status",
            "_expandable",
            "_links",
        ]
        assert list(space["_expandable"]) == expected_expandable
        home = space["homepage"]
        assert list(home) == [
            "id",
            "type",
            "ari",
            "base64EncodedAri",
            "status",
            "title",
            "macroRenderedOutput",
            "extensions",
            "_expandable",
            "_links",
        ]
        assert home["type"] == "page"
        assert list(home["_expandable"]) == [
            "container",
            "metadata",
            "restrictions",
            "history",
            "body",
            "version",
            "descendants",
            "space",
            "childTypes",
            "schedulePublishInfo",
            "operations",
            "schedulePublishDate",
            "children",
            "ancestors",
            "draftVersion",
        ]
        assert list(home["_links"]) == ["self", "tinyui", "editui", "webui", "edituiv2"]
        assert home["_links"]["webui"] == f"/spaces/{key}/overview"
        assert bare_single["_expandable"]["homepage"] == f"/rest/api/content/{home['id']}"
    assert single["homepage"] == listed["homepage"]

    # Sub-expansions under `homepage.` forward to the rendered page.
    with_body = client.get(
        f"/atlassian/wiki/rest/api/space/{key}?expand=homepage.body.storage", headers=admin_h
    ).json()
    assert "storage" in with_body["homepage"]["body"]
    assert "body" not in with_body["homepage"]["_expandable"]

    # `restriction/byOperation?expand=read.content.space.homepage` renders the page's space the
    # same way.
    cid = single["homepage"]["id"]
    restr = client.get(
        f"/atlassian/wiki/rest/api/content/{cid}/restriction/byOperation"
        "?expand=read.content.space.homepage",
        headers=admin_h,
    ).json()
    nested_space = restr["read"]["content"]["space"]
    assert list(nested_space) == [
        "id",
        "ari",
        "key",
        "alias",
        "name",
        "homepage",
        "type",
        "status",
        "_expandable",
        "_links",
    ]
    assert list(nested_space["_expandable"]) == expected_expandable
    assert nested_space["homepage"]["id"] == cid


# (`expand`, the member it adds or None, where it stands among a bare space's keys)
_SPACE_MEMBER_ROWS = [
    ("identifiers", "identifiers", "name"),
    ("icon", "icon", "type"),
    ("description", "description", "type"),
    ("homepage", "homepage", "type"),
    ("metadata", "metadata", "status"),
    ("metadata.labels", "metadata", "status"),
    ("metadata.labels.bogus", "metadata", "status"),
    ("metadata.bogus", "metadata", "status"),
    ("operations", "operations", "status"),
    ("permissions", "permissions", "status"),
    ("settings", "settings", "_expandable"),
    ("history", "history", "_expandable"),
    ("theme", None, None),
]


def test_confluence_space_expansions_add_their_member_and_leave_expandable(client, admin_h):
    """Each row is an `expand` of a space: the member it adds and the key it stands ahead of, and
    its name off `_expandable`, whose other names take real's second order. The single read, the
    listing and `restriction/byOperation`'s nested space agree. `_SPACE_KEYS`, `_space_expandable`
    and `_space_members` record the measurement."""
    from backlot import synth
    from backlot.config import get_settings

    wiki = "/atlassian/wiki/rest/api"

    def read(path, **params):
        r = client.get(f"{wiki}/{path}", params=params, headers=admin_h)
        assert r.status_code == 200, (path, params)
        return r.json()

    bare = read("space")["results"][0]
    key, space_id = bare["key"], bare["id"]
    home_id = bare["_expandable"]["homepage"].rsplit("/", 1)[1]
    left = [
        "settings",
        "metadata",
        "operations",
        "lookAndFeel",
        "identifiers",
        "permissions",
        "roles",
        "icon",
        "typeSettings",
        "description",
        "theme",
        "history",
        "homepage",
    ]
    for expand, member, ahead_of in _SPACE_MEMBER_ROWS:
        keys = list(bare)
        if member:
            keys.insert(keys.index(ahead_of), member)
        nested = read(
            f"content/{home_id}/restriction/byOperation", expand=f"read.content.space.{expand}"
        )
        for space in (
            read(f"space/{key}", expand=expand),
            read("space", spaceKey=key, expand=expand)["results"][0],
            nested["read"]["content"]["space"],
        ):
            assert list(space) == keys, expand
            assert list(space["_expandable"]) == [n for n in left if n != expand.split(".")[0]]

    # Nine together, and the values each member serves.
    nine = "icon,metadata.labels,history,settings,theme,lookAndFeel,operations,identifiers,roles"
    space = read(f"space/{key}", expand=nine)
    assert list(space) == [
        "id",
        "ari",
        "key",
        "alias",
        "identifiers",
        "name",
        "icon",
        "type",
        "metadata",
        "operations",
        "status",
        "settings",
        "history",
        "_expandable",
        "_links",
    ]
    # `lookAndFeel` and `roles` are not served, so they stay beside the four real leaves.
    assert list(space["_expandable"]) == [
        "lookAndFeel",
        "permissions",
        "roles",
        "typeSettings",
        "description",
        "homepage",
    ]
    cloud_id = synth.atlassian_cloud_id(get_settings().org_name)
    assert space["identifiers"] == {"spaceIdentifier": f"{cloud_id}_{space_id}"}
    assert list(space["icon"]) == ["path", "width", "height", "isDefault"]
    assert re.fullmatch(
        rf"/download/attachments/{space_id - 1}/{key}-default"
        r"\?version=1&modificationDate=\d+&cacheVersion=1&api=v2",
        space["icon"]["path"],
    )
    assert (space["icon"]["width"], space["icon"]["height"]) == (48, 48)
    assert space["icon"]["isDefault"] is False
    assert list(space["metadata"].items()) == [
        ("labels", {"results": [], "start": 0, "limit": 200, "size": 0}),
        ("_expandable", {"recentWatcherConnection": "", "recentCommenterConnection": ""}),
    ]
    for expand in ("metadata", "metadata.bogus"):
        assert read(f"space/{key}", expand=expand)["metadata"] == {
            "_expandable": {
                "recentWatcherConnection": "",
                "recentCommenterConnection": "",
                "labels": "",
            }
        }
    assert [(o["operation"], o["targetType"]) for o in space["operations"]] == [
        ("read", "space"),
        ("view_analytics", "space"),
        ("create", "page"),
        ("create", "blogpost"),
        ("create", "comment"),
        ("create", "attachment"),
    ]
    settings = space["settings"]
    assert settings["_links"]["self"].endswith(f"/wiki/rest/api/space/{key}/settings")
    assert list(settings.items())[:-1] == [
        ("routeOverrideEnabled", True),
        ("isPdfExportNoCodeStylingOptedIn", True),
        ("editor", {"page": "v2", "blogpost": "v2", "default": "v2"}),
        ("spaceKey", key),
    ]
    home = read(f"content/{home_id}", expand="history")["history"]
    assert list(space["history"].items()) == [
        ("createdBy", home["createdBy"]),
        ("createdDate", home["createdDate"]),
    ]


def test_confluence_refuses_the_permission_read_before_it_resolves_the_key(client, admin_h):
    """`GET space/NOSUCHSPACE/permission` is the same 405 as the key that names a space, measured
    2026-09-16 — the method is refused ahead of the lookup, so this route never reports whether a
    space exists. The space read itself still does, with its 404."""
    absent = client.get("/atlassian/wiki/rest/api/space/NOSUCHSPACE/permission", headers=admin_h)
    known = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"][0]
    present = client.get(
        f"/atlassian/wiki/rest/api/space/{known['key']}/permission", headers=admin_h
    )
    assert absent.status_code == present.status_code == 405
    assert absent.json() == present.json()
    assert "allow" not in absent.headers


# --- what answers before, and around, a route ------------------------------------------------


@pytest.fixture(scope="module")
def keys(client, admin_h) -> dict[str, str]:
    """One served key of each kind, so the sweeps below ask real routes about real resources."""
    from backlot import synth

    space = client.get("/atlassian/wiki/rest/api/space", headers=admin_h).json()["results"][0]
    content = client.get("/atlassian/wiki/rest/api/content", headers=admin_h).json()["results"][0]
    issue = crawl_jira(client, admin_h)[0]
    return {
        "space": space["key"],
        "content": str(content["id"]),
        "issue": issue,
        "project": synth.jira_project_key("payments"),
    }


def _routes(keys: dict[str, str]) -> list[str]:
    """Every Atlassian route, addressed at a resource the corpus serves."""
    k, c, i, p = keys["space"], keys["content"], keys["issue"], keys["project"]
    return [
        "/atlassian/rest/api/2/serverInfo",
        "/atlassian/rest/api/3/serverInfo",
        "/atlassian/rest/api/2/field",
        "/atlassian/rest/api/3/field",
        "/atlassian/rest/api/2/issueLinkType",
        "/atlassian/rest/api/3/issueLinkType",
        "/atlassian/rest/api/2/issueLinkType/10003",
        "/atlassian/rest/api/3/issueLinkType/10003",
        "/atlassian/rest/api/3/project/search",
        f"/atlassian/rest/api/3/project/{p}/role",
        f"/atlassian/rest/api/3/project/{p}/role/10002",
        f"/atlassian/rest/api/2/issue/{i}",
        f"/atlassian/rest/api/3/issue/{i}",
        f"/atlassian/rest/api/2/issue/{i}/comment",
        f"/atlassian/rest/api/3/issue/{i}/comment",
        "/atlassian/rest/api/2/search/jql?jql=&maxResults=1",
        "/atlassian/rest/api/3/search/jql?jql=&maxResults=1",
        "/atlassian/wiki/rest/api/space",
        f"/atlassian/wiki/rest/api/space/{k}",
        f"/atlassian/wiki/rest/api/space/{k}/permission",
        "/atlassian/wiki/rest/api/content",
        f"/atlassian/wiki/rest/api/content/{c}",
        f"/atlassian/wiki/rest/api/content/{c}/child/page",
        f"/atlassian/wiki/rest/api/content/{c}/child/comment",
        f"/atlassian/wiki/rest/api/content/{c}/child/attachment",
        f"/atlassian/wiki/rest/api/content/{c}/label",
        f"/atlassian/wiki/rest/api/content/{c}/restriction/byOperation",
        "/atlassian/wiki/rest/api/search?cql=type%3Dpage",
    ]


def test_atlassian_a_head_is_the_get_without_its_body(client, admin_h, keys):
    """Pins the rule the comment on ``backlot.main._HEAD_IS_THE_GET_WITHOUT_ITS_BODY`` records for
    both products, on each route, on the 404s it names and on a slashed spelling
    (``backlot.main.normalise_the_slashes_in_an_atlassian_path``).

    The length is where the two part, and which answers declare one is
    ``errors.atlassian.head_content_length``, measured there.

    The test client drops a `HEAD` body itself, so what the app sends is read at the ASGI layer.
    """
    from tests._helpers import TestClient

    sent = []

    async def recording(scope, receive, send):
        async def record(message):
            sent.append(message)
            await send(message)

        await client.app(scope, receive, record)

    rows = [
        *((path, admin_h) for path in _routes(keys)),
        # the 401 for a Basic value Confluence cannot read, on `search` as elsewhere
        # (``errors.atlassian.head_content_length``)
        ("/atlassian/wiki/rest/api/space", {"Authorization": "Basic !!!"}),
        ("/atlassian/wiki/rest/api/user/current", {"Authorization": "Basic !!!"}),
        ("/atlassian/wiki/rest/api/search?cql=type%3Dpage", {"Authorization": "Basic !!!"}),
        ("/atlassian/wiki/rest/api/space/NOPESUCH", admin_h),
        ("/atlassian/rest/api/3/issue/NOPE-1", admin_h),
        # slashed spellings, answered as the slash-free ones
        # (``backlot.main.normalise_the_slashes_in_an_atlassian_path``)
        ("/atlassian/wiki/rest/api/search/?cql=type%3Dpage", admin_h),
        ("/atlassian//wiki/rest/api/space", admin_h),
        ("/atlassian/rest/api/3/serverInfo/", admin_h),
        # the gateway's Connect-token 403 (``backlot.main.refuse_a_bearer_jira_cannot_read``)
        ("/atlassian/rest/api/3/serverInfo", {"Authorization": "Bearer nope"}),
        # and its 401, which declares its 53 bytes (``errors.atlassian.head_content_length``)
        ("/atlassian/rest/api/3/myself", {}),
    ]
    statuses = []
    for path, headers in rows:
        got = client.get(path, headers=headers)
        head = client.head(path, headers=headers)
        assert head.status_code == got.status_code, path
        assert head.headers["content-type"] == got.headers["content-type"], path
        search = path.startswith("/atlassian/wiki/rest/api/search")
        confluence_200 = "/wiki/" in path and got.status_code == 200 and not search
        if confluence_200 or got.status_code == 401:
            assert head.headers["content-length"] == str(len(got.content)), path
        else:
            assert "content-length" not in head.headers, path
        statuses.append(head.status_code)
        # No `with`: a second lifespan would overwrite the state `client` started.
        sent.clear()
        TestClient(recording).head(path, headers=headers)
        bodies = [m.get("body", b"") for m in sent if m["type"] == "http.response.body"]
        assert b"".join(bodies) == b"", path
    assert statuses[-7:] == [404, 404, 200, 200, 200, 403, 401]


_OPTIONS_ALLOW = [
    # the `Allow` ``errors.atlassian._JIRA_OPTIONS_ALLOW`` copies, route by route
    ("/atlassian/rest/api/3/serverInfo", "GET,HEAD,OPTIONS"),
    # its slashed spelling answers the route's own
    ("/atlassian/rest/api/3/serverInfo/", "GET,HEAD,OPTIONS"),
    ("/atlassian/rest/api/2/field", "POST,GET,HEAD,OPTIONS"),
    ("/atlassian/rest/api/3/issue/NOPE-1", "PUT,GET,HEAD,DELETE,OPTIONS"),
    ("/atlassian/rest/api/3/issue/NOPE-1/comment", "GET,HEAD,POST,OPTIONS"),
    ("/atlassian/rest/api/2/search/jql", "GET,HEAD,POST,OPTIONS"),
    ("/atlassian/rest/api/3/issueLinkType", "POST,GET,HEAD,OPTIONS"),
    ("/atlassian/rest/api/2/issueLinkType/10003", "PUT,GET,HEAD,DELETE,OPTIONS"),
    ("/atlassian/rest/api/3/project/NOPE/role", "GET,HEAD,OPTIONS"),
    ("/atlassian/rest/api/3/project/NOPE/role/10002", "DELETE,POST,PUT,GET,HEAD,OPTIONS"),
    # the row that parts from the 405 table (see ``errors.atlassian._JIRA_OPTIONS_ALLOW``)
    ("/atlassian/rest/api/3/project/search", "GET,HEAD,OPTIONS"),
]


def _options_allow(client, admin_h, path, allow):
    """Pins the Jira half of ``backlot.routers.atlassian._options_answer``: 200, an empty
    `text/html` body and `Accept-Patch`, and the vendor's `Allow` for the route."""
    r = client.request("OPTIONS", path, headers=admin_h)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == errors_atlassian.JIRA_OPTIONS_MEDIA_TYPE
    assert r.headers["allow"] == allow
    assert r.headers["accept-patch"] == ""
    assert r.content == b""


def test_jira_answers_an_options_with_the_vendors_methods(client, admin_h):
    assert _failures(_options_allow, _OPTIONS_ALLOW, client, admin_h) == {}


@pytest.mark.parametrize(
    "path,accept,status,media_type",
    [
        ("/atlassian/wiki/rest/api/space", "*/*", 404, "application/json"),
        ("/atlassian/wiki/rest/api/space/{space}", "*/*", 404, "application/json"),
        ("/atlassian/wiki/rest/api/content", "*/*", 404, "application/json"),
        ("/atlassian/wiki/rest/api/space/NOPESUCH", "*/*", 404, "application/json"),
        # what the other values draw (``errors.atlassian.confluence_options``)
        ("/atlassian/wiki/rest/api/space", None, 404, "application/json"),
        ("/atlassian/wiki/rest/api/space", "*", 404, "application/json"),
        ("/atlassian/wiki/rest/api/space", "application/hal+json", 404, "application/hal+json"),
        ("/atlassian/wiki/rest/api/space", "text/html", 403, errors_atlassian.TOMCAT_MEDIA_TYPE),
        (
            "/atlassian/wiki/rest/api/space",
            "application/xml",
            403,
            errors_atlassian.TOMCAT_MEDIA_TYPE,
        ),
        ("/atlassian/wiki/rest/api/content", "text/plain", 403, errors_atlassian.TOMCAT_MEDIA_TYPE),
        ("/atlassian/wiki/rest/api/space", "foo", 404, None),
        ("/atlassian/wiki/rest/api/space", "application/json,*.*;q=0.9", 404, None),
        ("/atlassian/wiki/rest/api/search", "*/*", 200, "application/xml"),
        ("/atlassian/wiki/rest/api/search", "application/xml", 200, "application/xml"),
        ("/atlassian/wiki/rest/api/search", None, 200, "application/vnd.sun.wadl+xml"),
        ("/atlassian/wiki/rest/api/search", "application/json", 204, None),
        ("/atlassian/wiki/rest/api/search", "text/html", 204, None),
    ],
)
def test_confluence_answers_an_options_by_route_and_accept(
    client, admin_h, keys, path, accept, status, media_type
):
    """Pins the Confluence half of ``backlot.routers.atlassian._options_answer``: on each route but
    `search` what ``errors.atlassian.confluence_options`` answers each `Accept`, and on `search`
    what ``backlot.routers.atlassian._search_options`` answers it, its three methods every time.
    The WADL is real's, with this server's origin in its two URLs."""
    request = client.build_request("OPTIONS", path.format(**keys), headers=admin_h)
    if accept is None:
        del request.headers["accept"]
    else:
        request.headers["accept"] = accept
    r = client.send(request)
    assert r.status_code == status, r.text
    if status == 403:
        assert r.headers["content-type"] == media_type
        assert r.text == errors_atlassian.tomcat_page(403) and len(r.content) == 431
        return
    if status == 404 and media_type is None:
        assert r.content == b"" and "content-type" not in r.headers
        assert r.headers["allow"] == "GET, HEAD, POST, PUT, DELETE, TRACE, OPTIONS, PATCH"
        return
    if status == 404:
        assert r.headers["content-type"] == media_type
        assert json.loads(r.content) == errors_atlassian.CONFLUENCE_OPTIONS_NOT_FOUND
        return
    assert r.headers["allow"] == errors_atlassian.CONFLUENCE_SEARCH_OPTIONS_ALLOW
    if status == 204:
        assert r.content == b"" and "content-type" not in r.headers
        return
    assert r.headers["content-type"] == media_type
    assert r.text.startswith('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><application')
    assert 'resources base="http://testserver/wiki/rest/api/"' in r.text
    assert len(r.content) == 3016 - 2 * 31 + 2 * len("http://testserver")


_NO_ENDPOINT_PATHS = [
    "/atlassian/rest/api/3/nopesuchroute",
    "/atlassian/rest/api/2/nopesuchroute",
    "/atlassian/rest/api/3/serverInfo/extra",
    "/atlassian/rest/api/3/issue/NOPE-1/nope",
    "/atlassian/rest/api/4/serverInfo",
    "/atlassian/rest/nope/thing",
]


@pytest.mark.parametrize(
    "method,path,echoed",
    [
        *[
            (method, path, path.removeprefix("/atlassian"))
            for path in _NO_ENDPOINT_PATHS
            for method in ("GET", "POST", "DELETE", "OPTIONS")
        ],
        # and `PUT` (a `PATCH` is the front door's, see `_ANSWERS`)
        ("PUT", "/atlassian/rest/api/3/nopesuchroute", "/rest/api/3/nopesuchroute"),
        # what a refusal echoes: no query string (``errors.atlassian.no_endpoint``), and the slashes
        # ``backlot.main.normalise_the_slashes_in_an_atlassian_path`` describes
        ("GET", "/atlassian/rest/api/3/nopesuchroute?a=1&b=2", "/rest/api/3/nopesuchroute"),
        ("GET", "/atlassian/rest/api/3/nopesuchroute/", "/rest/api/3/nopesuchroute/"),
        ("GET", "/atlassian/rest/api/3//nopesuchroute", "/rest/api/3/nopesuchroute"),
        # an escape ``errors.atlassian.echoed_spelling`` keeps: as sent, hex in upper case, one
        # layer only
        ("GET", "/atlassian/rest/api/3/nope%20x", "/rest/api/3/nope%20x"),
        ("GET", "/atlassian/rest/api/3/nope%3cx", "/rest/api/3/nope%3Cx"),
        ("GET", "/atlassian/rest/api/3/nope%2541", "/rest/api/3/nope%2541"),
        ("GET", "/atlassian/rest/api/3/nope%c3%a9", "/rest/api/3/nope%C3%A9"),
        ("GET", "/atlassian/rest/api/3/nope%3Fx", "/rest/api/3/nope%3Fx"),
        ("GET", "/atlassian/rest/api/3/nope%23x", "/rest/api/3/nope%23x"),
        ("GET", "/atlassian/rest/api/3/nope%09x", "/rest/api/3/nope%09x"),
        ("GET", "/atlassian/rest/api/3/nope%0Dx", "/rest/api/3/nope%0Dx"),
        ("GET", "/atlassian/rest/api/3/nope%0Ax", "/rest/api/3/nope%0Ax"),
        # beside the escaped brackets, which draw a page instead (the bracket test below)
        ("GET", "/atlassian/rest/api/3/nope%5Ex", "/rest/api/3/nope%5Ex"),
        # and ones it decodes
        ("GET", "/atlassian/rest/api/3/nope%2dx", "/rest/api/3/nope-x"),
        ("GET", "/atlassian/rest/api/3/nope%7ex", "/rest/api/3/nope~x"),
        ("GET", "/atlassian/rest/api/3/nope%21x", "/rest/api/3/nope!x"),
        ("GET", "/atlassian/rest/api/3/nope%41x", "/rest/api/3/nopeAx"),
        # an escape beside the slash rules above, and a decoded `%2F` among them
        ("GET", "/atlassian/rest/api/3//nope%20x/", "/rest/api/3/nope%20x/"),
        ("GET", "/atlassian/rest/api/3/nope%2F%2Fx", "/rest/api/3/nope/x"),
    ],
)
def test_jira_answers_a_path_it_mounts_nothing_at_as_rfc_7807(
    client, admin_h, method, path, echoed
):
    """Pins the body ``errors.atlassian.no_endpoint`` describes, on each path and method it
    names."""
    r = client.request(method, path, headers=admin_h)
    assert r.status_code == 404, r.text
    assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
    assert r.json() == {
        "type": "about:blank",
        "title": "Not Found",
        "status": 404,
        "detail": f"No endpoint {method} {echoed}.",
        "instance": echoed,
    }


#: The stub of Jira's `(null)` error page: its title and the one line real's reads.
_JIRA_NULL_PAGE = (
    "<!DOCTYPE html><html><head><title>(null)</title></head><body>"
    '<p>Encountered a "null - null" error while loading this page.</p></body></html>'
)


_BRACKET_ROWS = [
    (*row, accept)
    for row in [
        # the dead-link page, the one the site answers `/foo` with
        ("/rest/api/3/nope%5Bx", 404, "/foo"),
        ("/rest/api/3/nope%5Dx", 404, "/foo"),
        ("/rest/api/3/issue/A%5BB/comment?maxResults=abc", 400, _JIRA_NULL_PAGE),
        ("/rest/api/3/issue/A%5DB/comment?maxResults=abc", 400, _JIRA_NULL_PAGE),
        # in lower case, and bare
        ("/rest/api/3/nope%5bx", 404, "/foo"),
        ("/rest/api/3/nope[x", 404, "/foo"),
        ("/rest/api/3/issue/A[B/comment?maxResults=abc", 400, _JIRA_NULL_PAGE),
        # the issue's own 404 is not one of the two
        ("/rest/api/3/issue/A%5BB", 404, None),
        ("/rest/api/3/issue/A%5DB", 404, None),
    ]
    # `*/*` beside every row the dead-link page does not answer, and one it does
    for accept in ("application/json", "*/*")
    if accept == "application/json" or row[2] != "/foo" or row[0].endswith("%5Bx")
]
assert [row[2] for row in _BRACKET_ROWS if row[3] == "*/*"].count("/foo") == 1


@pytest.mark.parametrize("vendor_path,status,page,accept", _BRACKET_ROWS)
def test_jira_answers_a_bracket_with_a_page_of_its_web_app(
    client, admin_h, vendor_path, status, page, accept
):
    """Pins the two refusals ``errors.atlassian._JIRA_BRACKET`` names, under both `Accept` values
    measured."""
    r = client.get(f"/atlassian{vendor_path}", headers={**admin_h, "Accept": accept})
    assert r.status_code == status, r.text
    if page is None:
        assert r.headers["content-type"] == "application/json;charset=UTF-8"
        assert sorted(r.json()) == ["errorMessages", "errors"]
        return
    if page == "/foo":
        page = client.get("/atlassian/foo", headers=admin_h).text
    assert r.headers["content-type"] == "text/html;charset=utf-8"
    assert r.text == page


#: The paths of the operations the v3 document publishes and the v2 document does not.
_V3_ONLY_PATHS = (
    "agents/bulk/invoke/batch",
    "agents/bulk/invoke/uniform",
    "bulk/issues/delete",
    "bulk/issues/fields",
    "bulk/issues/move",
    "bulk/issues/transition",
    "bulk/issues/unwatch",
    "bulk/issues/watch",
    "bulk/queue/999999999",
)

_CREDENTIALS = {
    "none": {},
    "none-text-html": {"Accept": "text/html"},
    "failed-pair": FAILED_PAIR,
    "unknown-scheme": {"Authorization": "Bogus xyz"},
    "unreadable-bearer": {"Authorization": "Bearer nope"},
}


@pytest.mark.parametrize(
    "method,path,credential,status",
    [
        # an operation Jira publishes and no route here serves, which will not run anonymously
        ("GET", "/atlassian/rest/api/3/myself", "none", 401),
        ("GET", "/atlassian/rest/api/3/myself", "failed-pair", 401),
        ("GET", "/atlassian/rest/api/3/myself", "unknown-scheme", 401),
        ("DELETE", "/atlassian/rest/api/3/screens/999999999", "none", 401),
        ("GET", "/atlassian/rest/api/2/policies/project/NOPE/rules", "none", 401),
        # the controls: one that runs anonymously on real, where Backlot has no operation to run,
        # and the same refused path with a credential, both the baseline's gap; and a bearer it
        # cannot read on a GET, which is the Connect-token 403 before any of this
        ("GET", "/atlassian/rest/api/3/dashboard", "none", 404),
        ("GET", "/atlassian/rest/api/3/myself", "admin", 404),
        ("GET", "/atlassian/rest/api/2/policies/project/NOPE/rules", "admin", 404),
        ("GET", "/atlassian/rest/api/3/myself", "unreadable-bearer", 403),
        # ahead of that 401 and of `myself`'s `Accept` 406, though not of the Connect-token 403: a
        # method the documents do not publish on a path they do is the 405 (the measurement is
        # ``unmatched_path``'s docstring's), the published method itself staying the baseline's 404
        # gap above
        ("DELETE", "/atlassian/rest/api/3/myself", "none", 405),
        ("DELETE", "/atlassian/rest/api/3/myself", "failed-pair", 405),
        ("DELETE", "/atlassian/rest/api/3/myself", "unknown-scheme", 405),
        ("DELETE", "/atlassian/rest/api/3/myself", "none-text-html", 405),
        ("DELETE", "/atlassian/rest/api/3/myself", "unreadable-bearer", 403),
        ("POST", "/atlassian/rest/api/3/instance/license", "none", 405),
        ("PUT", "/atlassian/rest/api/2/invalid-jqls-access-log", "none", 405),
        # one only the v3 document publishes, which real answers under `/rest/api/2` as well
        *(
            ("GET", f"/atlassian/rest/api/{version}/{path}", "none", 401)
            for version in ("2", "3")
            for path in (
                "bulk/issues/fields?issueIdsOrKeys=NOPE-1",
                "bulk/issues/transition?issueIdsOrKeys=NOPE-1",
                "bulk/queue/999999999",
            )
        ),
        ("GET", "/atlassian/rest/api/2/bulk/queue/999999999", "admin", 404),
        ("GET", "/atlassian/rest/api/3/bulk/queue/999999999", "admin", 404),
        *(
            ("OPTIONS", f"/atlassian/rest/api/{version}/{path}", "none", 401)
            for version in ("2", "3")
            for path in _V3_ONLY_PATHS
        ),
        # an `OPTIONS` on a path Jira publishes something at, served here or not
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", "none", 401),
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", "failed-pair", 401),
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", "unknown-scheme", 401),
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", "unreadable-bearer", 401),
        ("OPTIONS", "/atlassian/rest/api/3/issue/NOPE-1", "none", 401),
        ("OPTIONS", "/atlassian/rest/api/3/dashboard", "none", 401),
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", "admin", 200),
        # and on a path it publishes nothing at, the URL's 404 whatever the credential, a decoded
        # newline, tab or `#` in a published path's spelling included
        ("OPTIONS", "/atlassian/rest/api/3/nopesuchroute", "none", 404),
        ("OPTIONS", "/atlassian/rest/api/3/nopesuchroute", "unreadable-bearer", 404),
        ("GET", "/atlassian/rest/api/3/myse%0Alf", "none", 404),
        ("GET", "/atlassian/rest/api/3/my%09self", "none", 404),
        ("GET", "/atlassian/rest/api/3/myself%23x", "none", 404),
    ],
)
def test_jira_refuses_what_it_will_not_run_for_a_caller_it_cannot_name(
    client, admin_h, method, path, credential, status
):
    """Pins the 401 the comment on ``errors.atlassian.JIRA_UNAUTHENTICATED`` describes, in the
    `text/html` it has for the test client's `Accept: */*`: on the operations
    ``backlot/data/jira_unserved.json`` refuses and on an `OPTIONS` wherever Jira publishes
    something, for each credential that comment names. Where Jira publishes nothing, the URL's 404
    answers first, and where it publishes only other methods, the 405 answers ahead of that 401."""
    headers = admin_h if credential == "admin" else _CREDENTIALS[credential]
    r = client.request(method, path, headers=headers)
    assert r.status_code == status, r.text
    if status == 404:
        # the URL's 404, naming the path as sent (``errors.atlassian.no_endpoint``)
        echoed = path.removeprefix("/atlassian")
        assert r.json()["detail"] == f"No endpoint {method} {echoed}."
        assert r.json()["instance"] == echoed
    if status == 405:
        # the 405 names what the documents publish at the path, GET alone on each above
        assert r.headers["allow"] == "GET"
        assert r.json()["detail"] == f"Method '{method}' is not supported."
    if status != 401:
        assert "www-authenticate" not in r.headers
        return
    assert r.content == b"Client must be authenticated to access this resource."
    assert r.headers["content-type"] == "text/html;charset=UTF-8"
    assert r.headers["www-authenticate"] == 'OAuth realm="http%3A%2F%2Ftestserver"'
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert r.headers["cache-control"] == "no-cache, no-store, no-transform"
    for name in ("x-arequestid", "atl-request-id", "timing-allow-origin", "x-xss-protection"):
        assert name in r.headers, name
    assert "x-aaccountid" not in r.headers
    if credential == "failed-pair":
        assert r.headers["x-seraph-loginreason"] == "AUTHENTICATED_FAILED"


_BANNER = "/atlassian/rest/api/3/announcementBanner"
_PLAN = "/atlassian/rest/api/3/plans/plan/1"
_UI = "/atlassian/rest/api/3/uiModifications/1"
_REMOVE_TEMPLATE = "/atlassian/rest/api/3/project-template/remove-template"
_SERVICE_REGISTRY = "/atlassian/rest/atlassian-connect/1/service-registry?serviceIds=1"
_COLUMNS = "/atlassian/rest/api/2/settings/columns"
_FILTER_COLUMNS = "/atlassian/rest/api/3/filter/999/columns"
_FIELD = "/atlassian/rest/api/3/field"
_ATTACHMENTS = "/atlassian/rest/api/3/issue/NOPE-999999/attachments"
_AVATAR = "/atlassian/rest/api/3/issuetype/999/avatar2"
_PREFERENCES = "/atlassian/rest/api/3/mypreferences"
_JSON_OR_TEXT = "application/json, text/plain"
_AGENTS = "/atlassian/rest/api/3/agents/bulk/invoke/batch"
_SESSIONS = "/atlassian/rest/api/3/agents/sessions/search"
_POLICIES = "/atlassian/rest/api/3/policies/project/NOPE/policies"
_JSON = "application/json"


#: Rows for the operation Jira serves at `policies/{id}` that neither of its documents publishes,
#: each (method, path, credential, `Content-Type`, body, status) and an `Accept` where one is sent,
#: as ``_JIRA_OUTSIDE_THE_DOCUMENT`` in ``backlot.routers.atlassian`` carries the measurement for.
_POLICY = "/atlassian/rest/api/{version}/policies/999999999"
_POLICY_ROWS = [
    *(
        (method, _POLICY.format(version=version), credential) + sent
        for version in ("2", "3")
        for method, credential, sent in (
            # a method real does not serve there is its 405, with a credential and without
            ("GET", "none", (None, None, 405)),
            ("GET", "admin", (None, None, 405)),
            ("GET", "pair", (None, None, 405)),
            ("HEAD", "none", (None, None, 405)),
            ("POST", "none", (_JSON, "{}", 405)),
            ("POST", "admin", (_JSON, "{}", 405)),
            # ...ahead of the 406 an `Accept` that admits no JSON draws from the two it serves,
            # whoever asks, which comes ahead of the 401, the gap and a type they do not take
            ("GET", "none", (None, None, 405, "text/html")),
            ("PUT", "none", (_JSON, "{}", 406, "text/html")),
            ("DELETE", "none", (None, None, 406, "application/xml")),
            ("PUT", "pair", (_JSON, "{}", 406, "text/html")),
            ("PUT", "admin", ("text/plain", "x", 406, "text/html")),
            ("DELETE", "admin", (None, None, 406, "text/html")),
            # with no credential it resolves, the two it serves and an `OPTIONS` are the 401,
            # whatever the type
            ("PUT", "none", (_JSON, "{}", 401)),
            ("PUT", "none", ("text/plain", "x", 401)),
            ("DELETE", "none", (None, None, 401)),
            ("PUT", "pair", (_JSON, "{}", 401)),
            ("OPTIONS", "none", (None, None, 401)),
            ("OPTIONS", "none", (None, None, 401, "application/xml")),
            # with one, a write is the gap, as on the published Policies writes, and the `OPTIONS`
            # real's 200
            ("PUT", "admin", (_JSON, "{}", 404)),
            ("DELETE", "admin", (None, None, 404)),
            ("OPTIONS", "admin", (None, None, 200)),
        )
    ),
    # the controls: the published write beside it, the gap for a credential, and a path below it
    # that real serves nothing at
    ("POST", "/atlassian/rest/api/3/policies/999999999/apply", "admin", _JSON, "{}", 404),
    *(
        ("GET", f"{_POLICY.format(version=version)}/nosuchthing", credential, None, None, 404)
        for version in ("2", "3")
        for credential in ("none", "admin")
    ),
]


def _policy_answer(
    client, admin_h, method, path, credential, content_type, body, status, accept=None
):
    headers = dict({"admin": admin_h, "pair": FAILED_PAIR}.get(credential, {}))
    if content_type is not None:
        headers["Content-Type"] = content_type
    if accept is not None:
        headers["Accept"] = accept
    r = client.request(method, path, headers=headers, content=body)
    assert r.status_code == status, r.text
    echoed = path.removeprefix("/atlassian")
    if status == 405:
        assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
        assert sorted(r.headers["allow"].split(", ")) == ["DELETE", "PUT"]
        if method == "HEAD":
            assert r.content == b""
        else:
            assert r.json()["detail"] == f"Method '{method}' is not supported."
            assert r.json()["instance"] == echoed
    elif status == 406:
        assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
        assert r.headers["accept"] == _JSON
        assert r.json()["detail"] == "Acceptable representations: [application/json]."
        assert r.json()["instance"] == echoed
    elif status == 401:
        assert r.content == b"Client must be authenticated to access this resource."
        assert r.headers["www-authenticate"] == 'OAuth realm="http%3A%2F%2Ftestserver"'
    elif status == 404:
        assert r.json()["detail"] == f"No endpoint {method} {echoed}."
    else:
        assert r.content == b""
        assert r.headers["allow"] == "DELETE,PUT,OPTIONS"
        assert r.headers["content-type"] == errors_atlassian.JIRA_OPTIONS_MEDIA_TYPE


def test_jira_answers_the_policy_writes_its_documents_do_not_publish(client, admin_h):
    """Pins what real answers at `policies/{id}` on both mounts, an operation no row of the
    baseline names, as :func:`backlot.routers.atlassian._jira_outside_the_document` gives it."""
    assert _failures(_policy_answer, _POLICY_ROWS, client, admin_h) == {}


@pytest.mark.parametrize(
    "method,path,credential,content_type,body,status,named,accept",
    [
        # an operation no route serves, which takes JSON and needs a body
        ("PUT", _BANNER, "none", None, None, 415, "null", _JSON),
        ("PUT", _BANNER, "none", "", "{}", 415, "null", _JSON),
        (
            "PUT",
            _BANNER,
            "none",
            "TEXT/Plain;Charset=UTF-8;X=Y",
            "x",
            415,
            "text/plain;Charset=UTF-8;X=Y",
            _JSON,
        ),
        ("PUT", _BANNER, "none", "application/*", "{}", 415, "application/*", _JSON),
        ("PUT", _BANNER, "none", "*", "{}", 415, "*/*", _JSON),
        ("PUT", _BANNER, "none", "application/json;charset=nope", "{}", 415, _UNREAD, _JSON),
        ("PUT", _BANNER, "none", "application/json;a=b c", "{}", 415, _UNREAD, _JSON),
        ("PUT", _BANNER, "none", "text/plain", "", 415, "text/plain", _JSON),
        ("PUT", f"{_BANNER}/", "none", "text/plain", "x", 415, "text/plain", _JSON),
        ("PUT", f"{_BANNER}/", "none", _JSON, "{}", 401, None, None),
        ("PUT", _BANNER, "none", _JSON, "{}", 401, None, None),
        ("PUT", _BANNER, "none", _JSON, "", 401, None, None),
        ("PUT", _BANNER, "none", "application/json;charset=latin1", "{}", 401, None, None),
        ("PUT", _BANNER, "none", 'application/json;charset="utf-8"', "{}", 401, None, None),
        ("PUT", _BANNER, "none", "application/json;x", "{}", 401, None, None),
        # a charset Java does not name is no charset, whatever its case, and one it names is read
        ("PUT", _BANNER, "none", "application/json;charset=u8", "{}", 415, _UNREAD, _JSON),
        ("PUT", _BANNER, "none", "application/json;Charset=u8", "{}", 415, _UNREAD, _JSON),
        ("PUT", _BANNER, "none", "application/json;charset=x-MacRoman", "{}", 401, None, None),
        # the same check on the bulk agent invocation, a POST
        ("POST", _AGENTS, "none", "text/plain", "x", 415, "text/plain", _JSON),
        ("POST", _AGENTS, "admin", "text/plain", "x", 415, "text/plain", _JSON),
        ("POST", _AGENTS, "none", None, None, 415, "null", _JSON),
        ("POST", _AGENTS, "none", _JSON, "{}", 401, None, None),
        ("POST", _AGENTS, "admin", _JSON, "{}", 404, None, None),
        # and on each write only the v3 document publishes, under `/rest/api/2` as under
        # `/rest/api/3`, where a path neither publishes is the URL's 404
        *(
            ("POST", f"/atlassian/rest/api/{version}/{path}", "none") + answer
            for version in ("2", "3")
            for path in _V3_ONLY_PATHS
            if not path.startswith("bulk/queue/")
            for answer in (
                (_JSON, "{}", 401, None, None),
                ("text/plain", "x", 415, "text/plain", _JSON),
            )
        ),
        ("POST", _AGENTS.replace("/3/", "/2/"), "admin", _JSON, "{}", 404, None, None),
        # the agent session search, which lets an absent body past and has no v2 spelling
        ("POST", _SESSIONS, "none", None, None, 401, None, None),
        ("POST", _SESSIONS, "none", _JSON, "{}", 401, None, None),
        ("POST", _SESSIONS, "none", "text/plain", "x", 415, "text/plain", _JSON),
        ("POST", _SESSIONS.replace("/3/", "/2/"), "none", _JSON, "{}", 404, None, None),
        *(
            ("POST", f"{api}/bulk/issues/nosuchthing", "none", _JSON, "{}", 404, None, None)
            for api in ("/atlassian/rest/api/2", "/atlassian/rest/api/3")
        ),
        (
            "POST",
            "/atlassian/rest/api/3/jql/parse",
            "admin",
            "application/json;q=0x1p1024",
            "{}",
            415,
            _UNREAD,
            _JSON,
        ),
        # an `OPTIONS` is not checked, and an unreadable bearer is refused before the check
        ("OPTIONS", _BANNER, "none", "text/plain", "x", 401, None, None),
        ("PUT", _BANNER, "unreadable-bearer", "text/plain", "x", 403, None, None),
        # one that takes JSON Patch, which refuses JSON whatever the credential
        ("PUT", _PLAN, "none", _JSON, "{}", 415, _JSON, "application/json-patch+json"),
        ("PUT", _PLAN, "admin", _JSON, "{}", 415, _JSON, "application/json-patch+json"),
        ("PUT", _PLAN, "failed-pair", _JSON, "{}", 415, _JSON, "application/json-patch+json"),
        ("PUT", _PLAN, "unknown-scheme", _JSON, "{}", 415, _JSON, "application/json-patch+json"),
        ("PUT", _PLAN, "none", "application/json-patch+json", "[]", 401, None, None),
        ("PUT", _PLAN, "none", "APPLICATION/JSON-PATCH+JSON; Charset=UTF-8", "[]", 401, None, None),
        ("PUT", _PLAN, "admin", "application/json-patch+json", "[]", 404, None, None),
        # one whose body is optional, which checks only a request that carries one
        ("PUT", _UI, "none", None, None, 401, None, None),
        ("PUT", _UI, "none", "", None, 401, None, None),
        ("PUT", _UI, "none", "text/plain", "", 401, None, None),
        ("PUT", _UI, "none", None, "{}", 415, "null", _JSON),
        ("PUT", _UI, "none", "text/plain", "x", 415, "text/plain", _JSON),
        # one documented with a body that checks nothing, and one documented with none
        ("POST", "/atlassian/rest/api/3/plans/plan", "none", "foo", "x", 401, None, None),
        (
            "DELETE",
            "/atlassian/rest/api/3/plans/plan/1/team/atlassian/2",
            "none",
            "foo",
            "x",
            401,
            None,
            None,
        ),
        # one documented with a JSON body that checks the type only behind the 401
        ("PUT", _POLICIES, "none", "text/plain", "x", 401, None, None),
        ("PUT", _POLICIES, "none", "foo", "x", 401, None, None),
        ("PUT", _POLICIES, "none", None, None, 401, None, None),
        # two the documents give no body that check for JSON all the same, a GET among them
        ("DELETE", _REMOVE_TEMPLATE, "none", None, None, 415, "null", _JSON),
        ("DELETE", _REMOVE_TEMPLATE, "none", _JSON, "{}", 401, None, None),
        ("GET", _SERVICE_REGISTRY, "none", None, None, 415, "null", _JSON),
        ("GET", _SERVICE_REGISTRY, "none", _JSON, None, 401, None, None),
        # one that takes `*/*`, which refuses only what does not parse, and one that takes two
        ("PUT", _COLUMNS, "none", None, None, 401, None, None),
        ("PUT", _COLUMNS, "none", "image/png", "x", 401, None, None),
        ("PUT", _COLUMNS, "none", "foo", "x", 415, _UNREAD, "multipart/form-data, */*"),
        (
            "PUT",
            _PREFERENCES,
            "none",
            "application/xml",
            "x",
            415,
            "application/xml",
            "application/json, text/plain",
        ),
        ("PUT", _PREFERENCES, "none", "text/plain", "x", 401, None, None),
        # the parameters kept (``errors.atlassian._spring_media_type``)
        *(
            ("PUT", _PREFERENCES, "none", content_type, "x", status, named, accept)
            for content_type, status, named, accept in (
                ("application/xml;x=1;X=2", 415, "application/xml;X=2", _JSON_OR_TEXT),
                ("application/xml;q=1;Q=2", 415, "application/xml;Q=2", _JSON_OR_TEXT),
                (
                    "application/xml;charset=bogus;Charset=utf-8",
                    415,
                    "application/xml;Charset=utf-8",
                )
                + (_JSON_OR_TEXT,),
                ("application/json;charset=nope;charset=utf-8", 401, None, None),
                ("application/json;Charset=nope;charset=utf-8", 401, None, None),
                ("application/json;charset=utf-8;Charset=nope", 415, _UNREAD, _JSON_OR_TEXT),
                ("application/json;q=2", 415, _UNREAD, _JSON_OR_TEXT),
                ("application/json\xa0", 415, _UNREAD, _JSON_OR_TEXT),
            )
        ),
        # one whose 415 adds a charset the request did not send, and keeps one it did
        # (`DOCUMENTED_OTHERWISE` in ``scripts/gen_jira_unserved.py``)
        ("PUT", _FILTER_COLUMNS, "none", "text/plain", "x", 415)
        + ("text/plain;charset=UTF-8", "application/json, application/yaml, application/*+json"),
        ("PUT", _FILTER_COLUMNS, "none", "text/plain;charset=ISO-8859-1", "x", 415)
        + (
            "text/plain;charset=ISO-8859-1",
            "application/json, application/yaml, application/*+json",
        ),
        # its body is optional, so one with none is not checked
        ("PUT", _FILTER_COLUMNS, "none", None, None, 404, None, None),
        # one that takes JSON alone, one multipart alone, and one `*/*`
        ("POST", _FIELD, "none", "text/plain", "x", 415, "text/plain", _JSON),
        ("POST", _FIELD, "none", _JSON, "{}", 405, None, None),
        ("POST", _ATTACHMENTS, "none", "text/plain", "x", 415, "text/plain", "multipart/form-data"),
        ("POST", _ATTACHMENTS, "none", "multipart/form-data; boundary=x", "--x--", 404, None, None),
        ("POST", _AVATAR, "none", "foo", "x", 415, _UNREAD, "*/*"),
        ("POST", _AVATAR, "none", "image/png", "x", 404, None, None),
    ],
)
def test_jira_checks_the_media_type_an_operation_takes_before_anything_else(
    client, admin_h, method, path, credential, content_type, body, status, named, accept
):
    """Pins the 415 ``errors.atlassian.refuse_a_media_type`` describes, on the operations
    ``backlot/data/jira_unserved.json`` says check one. Each row's control is the same URL
    answering past the check: the 401 a caller with no credential gets, the 404 an operation no
    route serves gives a caller whose credential resolves, or, on one real runs for this caller,
    what no route here answers it: the 405 of a method a route at the path does not take, or the
    404 of a path none serves."""
    headers = dict(admin_h if credential == "admin" else _CREDENTIALS[credential])
    if content_type is not None:
        headers["Content-Type"] = content_type.encode("latin-1")
    r = _send_as_latin1(client, client.build_request(method, path, headers=headers, content=body))
    assert r.status_code == status, r.text
    if status != 415:
        assert "accept" not in r.headers
        return
    assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
    assert r.headers["accept"] == accept
    assert r.json() == {
        "type": "about:blank",
        "title": "Unsupported Media Type",
        "status": 415,
        "detail": (
            "Could not parse Content-Type."
            if named is _UNREAD
            else f"Content-Type '{named}' is not supported."
        ),
        "instance": path.split("?")[0].removeprefix("/atlassian"),
    }


def test_jira_unserved_agrees_with_the_baseline_and_the_script(monkeypatch):
    """``backlot/data/jira_unserved.json`` sorts each `missing` operation of the Jira baseline
    into `refused` or `run` and holds nothing else, so one the file has lost, or one the baseline
    has gained or dropped since the file was written, fails here: the reminder to rerun
    ``scripts/gen_jira_unserved.py``. A route added for one of them is `implemented` in the baseline
    and the file would otherwise refuse a served operation's path for a method no route takes. Which
    list an operation belongs in is read off Jira's documents, which that script's `--check`
    compares on the schedule in `.github/workflows/fidelity.yml`. An entry's accept, produces and
    charset, which `ACCEPT_UNCHECKED`, `PRODUCES` and `DOCUMENTED_OTHERWISE` set whatever the
    documents say, are compared as well, so a name added to or dropped from one of those three
    without a rerun fails here too."""
    import runpy

    import backlot
    from backlot.fidelity.comparisons import baseline_path

    entries = json.loads(baseline_path("jira").read_text(encoding="utf-8"))["operations"]
    unserved = [e["operation"] for e in entries if e["status"] == "missing"]
    table = Path(backlot.__file__).resolve().parent / "data" / "jira_unserved.json"
    content = json.loads(table.read_text(encoding="utf-8"))
    assert sorted([*content["refused"], *content["run"]]) == sorted(unserved)
    # And the script reads the same operations off the baseline: given documents publishing each
    # with no `security`, it refuses every one of them.
    published: dict = {"paths": {}}
    for operation in unserved:
        method, path = operation.split(" ", 1)
        published["paths"].setdefault(path, {})[method.lower()] = {}
    monkeypatch.setattr("backlot.fidelity.fetch.fetch_json", lambda url, **kw: published)
    script = runpy.run_path(str(table.parents[2] / "scripts" / "gen_jira_unserved.py"))
    built = script["build"]()["refused"]
    assert sorted(built) == sorted(unserved)
    held = {**content["refused"], **content["run"]}
    for field in ("accept", "produces", "charset"):
        written = {op: entry[field] for op, entry in built.items() if field in entry}
        assert written == {op: entry[field] for op, entry in held.items() if field in entry}, field
    # One the documents stop publishing is a stale baseline row, not one published with no
    # `security`: the script stops rather than write it back under `refused`.
    method, path = unserved[0].split(" ", 1)
    del published["paths"][path][method.lower()]
    with pytest.raises(SystemExit, match=re.escape(repr([unserved[0]]))):
        script["build"]()


_UNCLAIMED_SEGMENTS = [
    ("/atlassian/wiki/rest/api/nopesuchroute?a=1", "application/json", "json", "?a=1"),
    ("/atlassian/wiki/rest/api/nopesuchroute?a=1", "*/*", "xml", "?a=1"),
    ("/atlassian/wiki/rest/api/nopesuchroute?a=1", "application/xml", "xml", "?a=1"),
    (
        "/atlassian/wiki/rest/api/nopesuchroute?a=1",
        "application/xml;q=0.5;x=1, application/json",
        "json",
        "?a=1",
    ),
    ("/atlassian/wiki/rest/api/nopesuchroute?a=1", None, "xml", "?a=1"),
    # a trailing slash is kept and an interior run collapsed, as in Jira's `detail`
    ("/atlassian/wiki/rest/api/nopesuchroute/", "application/json", "json", "nopesuchroute/"),
    (
        "/atlassian/wiki/rest/api//nopesuchroute",
        "application/json",
        "json",
        "/api/nopesuchroute",
    ),
    # what ``errors.atlassian.jaxrs_not_found`` escapes in the XML; the JSON escapes neither
    ("/atlassian/wiki/rest/api/nope&x'quote", None, "xml", "nope&amp;x'quote"),
    ("/atlassian/wiki/rest/api/nope&x'quote", "application/json", "json", "nope&x'quote"),
    # the name is read whatever its case
    ("/atlassian/wiki/rest/api/nopesuchroute", "APPLICATION/JSON", "json", "nopesuchroute"),
    # by `q`, `q=0` among them, then the more specific, then the first listed, XML before JSON
    *(
        ("/atlassian/wiki/rest/api/nopesuchroute", accept, shape, "nopesuchroute")
        for accept, shape in (
            ("application/json;q=0", "json"),
            ("application/xml;q=0, application/json", "json"),
            ("application/json;q=0.5, application/xml", "xml"),
            ("application/xml, application/json", "xml"),
            ("APPLICATION/XML, application/json", "xml"),
            ("application/*, application/json", "json"),
            ("application/*", "xml"),
            ("text/xml, application/json", "json"),
            ("foo, application/json", "json"),
            ("application/jsonx", "xml"),
            ("application/json-patch+json", "xml"),
            ("application/*, application/json;q=0.5", "xml"),
            ("*/*, application/json;q=0.5", "xml"),
            ("*/json", "xml"),
            # a `Q` Spring would fail to copy, where Jersey reads the last `q`
            ("application/json;q=0.5;Q=2;q=0.5", "json"),
            ("*/*;q=0.5;Q=2;q=0.5", "xml"),
        )
    ),
    # the escapes ``errors.atlassian.echoed_spelling`` keeps and decodes, in `null for uri:`,
    # by Confluence's own set
    ("/atlassian/wiki/rest/api/nope%20x", "application/json", "json", "nope%20x"),
    ("/atlassian/wiki/rest/api/nope%21x", "application/json", "json", "nope%21x"),
    ("/atlassian/wiki/rest/api/nope%3cx", "application/json", "json", "nope%3cx"),
    ("/atlassian/wiki/rest/api/nope%3Fx", "application/json", "json", "nope%3Fx"),
    ("/atlassian/wiki/rest/api/nope%23x", "application/json", "json", "nope%23x"),
    ("/atlassian/wiki/rest/api/nope%2Dx", "application/json", "json", "nope-x"),
    ("/atlassian/wiki/rest/api/nope%0Ax", "application/json", "json", "nope%0Ax"),
    ("/atlassian/wiki/rest/api/nope%0Ax", "*/*", "xml", "nope%0Ax"),
    # an escaped `?` beside a real query: the query is the one sent, after the path's escape
    ("/atlassian/wiki/rest/api/nope%3Fx?_=1", "application/json", "json", "nope%3Fx?_=1"),
    # a `%` two hex digits do not follow in the query, as ``errors.atlassian.echoed_query`` spells
    # it, and two escapes it keeps
    *(
        (f"/atlassian/wiki/rest/api/nope?{query}", "application/json", "json", f"nope?{echoed}")
        for query, echoed in (
            ("b=%x", "b=%25x"),
            ("b=%zz", "b=%25zz"),
            ("b=%4x", "b=%254x"),
            ("b=%", "b=%25"),
            ("b=%4", "b=%254"),
            ("b=%%41", "b=%25%41"),
            ("%x=1", "%25x=1"),
            ("b=%2fx", "b=%2fx"),
            ("b=%e9x", "b=%e9x"),
        )
    ),
]


def _unclaimed_segment(client, admin_h, path, accept, shape, echoed):
    """Pins the JAX-RS 404 the comment on ``errors.atlassian.JAXRS_XML_MEDIA_TYPE`` describes,
    `Accept` by `Accept`."""
    headers = admin_h if accept is None else {**admin_h, "Accept": accept}
    r = client.get(path, headers=headers)
    assert r.status_code == 404, r.text
    assert r.headers["cache-control"] == "no-transform"
    if shape == "json":
        assert r.headers["content-type"] == errors_atlassian.JAXRS_JSON_MEDIA_TYPE
        assert r.json()["status-code"] == 404
        assert r.json()["message"].startswith("null for uri: http")
        assert r.json()["message"].endswith(echoed)
    else:
        assert r.headers["content-type"] == errors_atlassian.JAXRS_XML_MEDIA_TYPE
        assert r.text.startswith('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><status>')
        assert "<status-code>404</status-code>" in r.text
        assert f"{echoed}</message>" in r.text


def test_confluence_answers_an_unclaimed_segment_in_the_shape_accept_asks_for(client, admin_h):
    assert _failures(_unclaimed_segment, _UNCLAIMED_SEGMENTS, client, admin_h) == {}


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def _spelled(client, method):
    """A client whose requests reach the app under ``method`` as spelled, which the test client's
    transport would upper-case. No `with`: a second lifespan would overwrite the state `client`
    started."""
    from tests._helpers import TestClient

    async def app(scope, receive, send):
        await client.app({**scope, "method": method}, receive, send)

    return TestClient(app)


_ANSWERS = [
    # (label, method, path, and for a method refused in front of the application its status and
    # which layer refused it: the CDN, which adds nothing to its 405 and its 400 and the edge's two
    # headers to its 403, or the gateway, which adds its two ids beside those)
    ("jira 200", "GET", "/atlassian/rest/api/3/serverInfo", None),
    ("jira 404", "GET", "/atlassian/rest/api/3/nopesuchroute", None),
    ("jira 405", "POST", "/atlassian/rest/api/3/serverInfo", None),
    ("jira options", "OPTIONS", "/atlassian/rest/api/3/serverInfo", None),
    ("confluence 200", "GET", "/atlassian/wiki/rest/api/space", None),
    ("confluence 404", "GET", "/atlassian/wiki/rest/api/space/NOPESUCH", None),
    ("confluence options", "OPTIONS", "/atlassian/wiki/rest/api/space", None),
    ("jira trace", "TRACE", "/atlassian/rest/api/3/serverInfo", (405, "cdn")),
    ("jira trace, unserved", "TRACE", "/atlassian/rest/api/3/nopesuchroute", (405, "cdn")),
    ("confluence trace", "TRACE", "/atlassian/wiki/rest/api/space", (405, "cdn")),
    ("jira connect", "CONNECT", "/atlassian/rest/api/3/serverInfo", (405, "cdn")),
    (
        "confluence connect, unserved",
        "CONNECT",
        "/atlassian/wiki/rest/api/nopesuchroute",
        (405, "cdn"),
    ),
    ("jira propfind", "PROPFIND", "/atlassian/rest/api/3/serverInfo", (403, "cdn edge")),
    ("jira link, unserved", "LINK", "/atlassian/rest/api/3/nopesuchroute", (403, "cdn edge")),
    ("confluence search", "SEARCH", "/atlassian/wiki/rest/api/space", (403, "cdn edge")),
    ("jira hyphen", "M-SEARCH", "/atlassian/rest/api/3/serverInfo", (403, "cdn edge")),
    ("confluence underscore", "FOO_BAR", "/atlassian/wiki/rest/api/space", (403, "cdn edge")),
    ("confluence nine letters", "ABCDEFGHI", "/atlassian/wiki/rest/api/space", (403, "cdn edge")),
    ("jira ten letters", "ABCDEFGHIJ", "/atlassian/rest/api/3/serverInfo", (400, "cdn")),
    ("confluence ten, registered", "MKACTIVITY", "/atlassian/wiki/rest/api/space", (400, "cdn")),
    ("jira lower case", "get", "/atlassian/rest/api/3/serverInfo", (400, "cdn")),
    (
        "confluence mixed case, unserved",
        "Get",
        "/atlassian/wiki/rest/api/nopesuchroute",
        (400, "cdn"),
    ),
    ("jira digit, unserved", "FOO1", "/atlassian/rest/api/3/nopesuchroute", (400, "cdn")),
    ("confluence full stop", "G.T", "/atlassian/wiki/rest/api/space", (400, "cdn")),
    ("jira patch", "PATCH", "/atlassian/rest/api/3/serverInfo", (400, "gateway")),
    ("jira patch, unserved", "PATCH", "/atlassian/rest/api/3/nopesuchroute", (400, "gateway")),
    ("confluence patch", "PATCH", "/atlassian/wiki/rest/api/space", (405, "gateway")),
    (
        "confluence patch, unserved",
        "PATCH",
        "/atlassian/wiki/rest/api/nopesuchroute",
        (405, "gateway"),
    ),
]


def test_atlassian_headers_ride_every_answer_but_the_front_doors(client, admin_h):
    """Pins the headers ``backlot.routers.atlassian.vendor_headers`` puts on every answer the
    application gives: the ids ``backlot.routers.atlassian.request_ids`` derives,
    ``backlot.routers.atlassian._EDGE``, and Jira's `timing-allow-origin` or Confluence's
    millisecond clock.

    Real mints a new value per response; this one is derived from the request, the divergence
    ``backlot.routers.atlassian.request_ids`` states and this pins — a corpus served twice answers
    the same id, and two different requests do not share one.

    A method the CDN (`server: CloudFront`) or the gateway behind it (`server: AtlassianEdge`)
    refuses before the application gets that layer's status and headers and no `Allow`, measured
    at ``errors.atlassian.SERVED_METHODS``; each such row names the layer. Those methods are left
    off the catch-all's methods for that reason, and their rows hold that what answers one here
    advertises nothing: Starlette would otherwise name the methods the catch-all takes.
    """
    answers = {}
    for label, method, path, refused in _ANSWERS:
        r = _spelled(client, method).request("GET", path, headers=admin_h)
        if refused is not None:
            status, layer = refused
            assert r.status_code == status, (label, r.text)
            assert "allow" not in r.headers, label
            for name in ("atl-request-id", "atl-traceid"):
                assert (name in r.headers) == (layer == "gateway"), (label, name)
            for name in ("x-content-type-options", "x-xss-protection"):
                assert (name in r.headers) == (layer != "cdn"), (label, name)
            for absent in (
                "x-arequestid",
                "cache-control",
                "timing-allow-origin",
                "x-ratelimit-limit",
                "deprecation",
                "x-confluence-request-time",
            ):
                assert absent not in r.headers, (label, absent)
            continue
        answers[label] = r
        request_id = r.headers["atl-request-id"]
        assert _UUID.fullmatch(request_id), (label, request_id)
        assert r.headers["atl-traceid"] == request_id.replace("-", ""), label
        assert r.headers["x-content-type-options"] == "nosniff", label
        assert r.headers["x-xss-protection"] == "1; mode=block", label
        if label.startswith("jira"):
            assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-arequestid"]), label
            assert r.headers["timing-allow-origin"] == "*", label
            assert "x-confluence-request-time" not in r.headers, label
        else:
            assert "x-arequestid" not in r.headers, label
            assert "timing-allow-origin" not in r.headers, label
            assert re.fullmatch(r"\d{13}", r.headers["x-confluence-request-time"]), label
    again = client.get("/atlassian/rest/api/3/serverInfo", headers=admin_h)
    assert again.headers["atl-request-id"] == answers["jira 200"].headers["atl-request-id"]
    assert (
        answers["jira 200"].headers["atl-request-id"]
        != answers["jira 404"].headers["atl-request-id"]
    )


@pytest.fixture
def frozen_burst(client):
    """The burst windows on a clock that does not move, so counting is the only thing that does."""
    from backlot.routers.atlassian import JiraBurstWindows

    app = client.app
    before = getattr(app.state, "jira_burst_windows", None)
    app.state.jira_burst_windows = JiraBurstWindows(clock=lambda: 1_000.0)
    yield
    app.state.jira_burst_windows = before


_UNMETERED = 1000000000000
_JQL = "/atlassian/rest/api/3/search/jql"


@pytest.mark.parametrize(
    "method,path,policy,limit",
    [
        ("GET", "/atlassian/rest/api/3/serverInfo", 100, 350),
        ("GET", "/atlassian/rest/api/3/project/search", 100, 350),
        ("GET", "/atlassian/rest/api/3/issue/NOPE-1", 150, 400),
        ("GET", "/atlassian/rest/api/3/project/ENG/role/10002", 200, 500),
        ("POST", _JQL, 100, 200),
        ("HEAD", "/atlassian/rest/api/3/serverInfo", _UNMETERED, _UNMETERED),
        ("HEAD", "/atlassian/rest/api/3/issue/NOPE-1", _UNMETERED, _UNMETERED),
        ("OPTIONS", "/atlassian/rest/api/3/serverInfo", _UNMETERED, _UNMETERED),
        ("OPTIONS", "/atlassian/rest/api/3/issue/NOPE-1", _UNMETERED, _UNMETERED),
    ],
)
def test_jira_reports_the_burst_quota_of_the_route(
    client, admin_h, frozen_burst, method, path, policy, limit
):
    """Real's quota is per method and route (``backlot.routers.atlassian._JIRA_BURST_BUCKETS``,
    where the measurement is), and `remaining` counts down inside the window the policy names."""
    body = {"jql": "project = ENG"} if method == "POST" else None
    first = client.request(method, path, headers=admin_h, json=body)
    assert first.headers["x-ratelimit-limit"] == str(limit)
    assert first.headers["x-ratelimit-remaining"] == str(limit - 1)
    assert first.headers["ratelimit"] == f'"jira-burst-based";r={limit - 1};t=1'
    assert first.headers["ratelimit-policy"] == f'"jira-burst-based";q={policy};w=1'
    again = client.request(method, path, headers=admin_h, json=body)
    assert again.headers["x-ratelimit-remaining"] == str(limit - 2)


@pytest.mark.parametrize(
    "before,last,remaining",
    [
        # a window is one method on one route template
        # (``backlot.routers.atlassian.JiraBurstWindows``)
        pytest.param(
            ("GET", "/rest/api/3/serverInfo"), ("GET", "/rest/api/3/field"), 349, id="two-routes"
        ),
        pytest.param(
            ("GET", "/rest/api/3/serverInfo"),
            ("GET", "/rest/api/2/serverInfo"),
            348,
            id="two-mounts",
        ),
        pytest.param(
            ("GET", "/rest/api/3/issue/NOPE-1"),
            ("GET", "/rest/api/3/issue/NOPE-2"),
            398,
            id="two-keys",
        ),
        pytest.param(
            ("GET", "/rest/api/3/search/jql"),
            ("POST", "/rest/api/3/search/jql"),
            199,
            id="two-methods",
        ),
        pytest.param(
            ("HEAD", "/rest/api/3/serverInfo"),
            ("GET", "/rest/api/3/serverInfo"),
            349,
            id="head-then-get",
        ),
        pytest.param(
            ("OPTIONS", "/rest/api/3/serverInfo"),
            ("GET", "/rest/api/3/serverInfo"),
            349,
            id="options-then-get",
        ),
        pytest.param(
            ("HEAD", "/rest/api/3/serverInfo"),
            ("HEAD", "/rest/api/2/serverInfo"),
            _UNMETERED - 2,
            id="head-two-mounts",
        ),
        pytest.param(
            ("HEAD", "/rest/api/3/serverInfo"),
            ("OPTIONS", "/rest/api/3/serverInfo"),
            _UNMETERED - 1,
            id="head-then-options",
        ),
    ],
)
def test_jira_counts_a_burst_per_method_and_route(
    client, admin_h, frozen_burst, before, last, remaining
):
    """What one request leaves of the next one's window: ``remaining`` is what ``last`` reads after
    ``before``, both sent with one credential in the same second."""
    for method, path in (before, last):
        body = {"jql": "project = ENG"} if method == "POST" else None
        r = client.request(method, f"/atlassian{path}", headers=admin_h, json=body)
    assert r.headers["x-ratelimit-remaining"] == str(remaining)


@pytest.mark.parametrize(
    "credential,method,path,status,quota",
    [
        *[
            pytest.param(
                p.values[0], "GET", "/atlassian/rest/api/3/serverInfo", 200, False, id=p.id
            )
            for p in UNRESOLVABLE
        ],
        # where no route answers, the caller is named and nothing is counted
        # (``backlot.routers.atlassian.vendor_headers``)
        pytest.param(
            "admin",
            "GET",
            "/atlassian/rest/api/3/nopesuchroute",
            404,
            False,
            id="admin-no-endpoint",
        ),
        pytest.param(
            "admin", "HEAD", "/atlassian/rest/api/3/nopesuchroute", 404, False, id="admin-head-404"
        ),
        pytest.param(
            "admin",
            "OPTIONS",
            "/atlassian/rest/api/3/nopesuchroute",
            404,
            False,
            id="admin-options-404",
        ),
        pytest.param(
            "admin", "POST", "/atlassian/rest/api/3/serverInfo", 405, False, id="admin-405"
        ),
        pytest.param(
            "admin", "DELETE", "/atlassian/rest/api/3/serverInfo", 405, False, id="admin-delete-405"
        ),
        pytest.param("admin", "PUT", _PLAN, 415, False, id="admin-unserved-415"),
        pytest.param({}, "PUT", _PLAN, 415, False, id="anonymous-unserved-415"),
        pytest.param(
            "admin", "HEAD", "/atlassian/rest/api/3/serverInfo", 200, True, id="admin-head"
        ),
        pytest.param("user", "GET", "/atlassian/rest/api/3/serverInfo", 200, True, id="user"),
    ],
)
def test_jira_names_the_caller_and_counts_its_quota_once_a_credential_resolves(
    client, admin_h, tokens, credential, method, path, status, quota
):
    """Pins what ``backlot.routers.atlassian.vendor_headers`` puts on a Jira answer by caller: the
    two ids, `x-arequestid` and `cache-control` for everyone, and for a credential that resolves the
    account id the corpus serves that user under (``synth.atlassian_account_id``), with the quota
    four where a route answered. The admin token, which has no address, gets the one seeded from
    `"unknown"`."""
    from backlot import synth

    if credential == "admin":
        headers, account = admin_h, synth.atlassian_account_id("unknown")
    elif credential == "user":
        email, token = sorted(tokens.items())[0]
        headers = {"Authorization": f"Bearer {token}"}
        account = synth.atlassian_account_id(email)
    else:
        headers, account = credential, None
    r = client.request(method, path, headers=headers)
    assert r.status_code == status
    assert r.headers["atl-request-id"] and r.headers["x-arequestid"]
    assert r.headers["cache-control"] == "no-cache, no-store, no-transform"
    assert r.headers.get("x-aaccountid") == account
    for name in ("ratelimit", "ratelimit-policy", "x-ratelimit-limit", "x-ratelimit-remaining"):
        assert (name in r.headers) == quota, name


@pytest.mark.parametrize(
    "method,path,anonymous,carries",
    [
        ("GET", "/atlassian/wiki/rest/api/space", False, True),
        ("GET", "/atlassian/wiki/rest/api/space/{space}", False, True),
        ("GET", "/atlassian/wiki/rest/api/content", False, True),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/child/page", False, True),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/label", False, True),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/child/attachment", False, True),
        ("GET", "/atlassian/wiki/rest/api/content/999999999/child/attachment", False, True),
        ("GET", "/atlassian/wiki/rest/api/space/NOPESUCH", False, True),
        ("HEAD", "/atlassian/wiki/rest/api/space", False, True),
        ("GET", "/atlassian/wiki/rest/api/search?cql=type%3Dpage", False, False),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/restriction/byOperation", False, False),
        ("GET", "/atlassian/wiki/rest/api/space/{space}/permission", False, False),
        # the 403 an anonymous request gets never reached the service that stamps them
        ("GET", "/atlassian/wiki/rest/api/space", True, False),
        # an `OPTIONS` is answered around the route, and a path no route serves by the catch-all
        ("OPTIONS", "/atlassian/wiki/rest/api/space", False, False),
        ("OPTIONS", "/atlassian/wiki/rest/api/space/{space}", False, False),
        ("GET", "/atlassian/wiki/rest/api/nopesuchroute", False, False),
        ("GET", "/atlassian/wiki/rest/api/space/{space}/nope", False, False),
        ("GET", "/atlassian/wiki/nope", False, False),
    ],
)
def test_confluence_says_its_v1_rest_api_is_deprecated(
    client, admin_h, keys, method, path, anonymous, carries
):
    """Pins where the comment on ``backlot.routers.atlassian.CONFLUENCE_DEPRECATION`` says the three
    headers ride and where it says they do not, the ids and the clock riding on both."""
    r = client.request(method, path.format(**keys), headers={} if anonymous else admin_h)
    if anonymous:
        assert r.status_code == 403
    assert r.headers["atl-request-id"] and r.headers["x-confluence-request-time"]
    if carries:
        assert r.headers["deprecation"] == "Wed, 1 Mar 2023 00:00:00 GMT"
        assert r.headers["warning"].startswith('299 - "Deprecated API')
        assert 'rel="deprecation"' in r.headers["link"]
    else:
        assert "deprecation" not in r.headers and "warning" not in r.headers
        assert 'rel="deprecation"' not in r.headers.get("link", "")


@pytest.mark.parametrize(
    "path",
    [
        "/atlassian/rest/api/3/serverInfo/",
        "/atlassian/rest/api/3/serverInfo//",
        "/atlassian/rest/api/3//serverInfo",
        "/atlassian/rest/api/2/field/",
        "/atlassian/wiki/rest/api/space/",
        "/atlassian/wiki/rest/api/content/",
    ],
)
def test_atlassian_serves_a_path_the_gateway_normalises(client, admin_h, path):
    """Pins the routing ``backlot.main.normalise_the_slashes_in_an_atlassian_path`` describes: each
    spelling answers what the canonical one answers."""
    canonical = re.sub("/{2,}", "/", path).rstrip("/")
    served = client.get(path, headers=admin_h, follow_redirects=False)
    assert served.status_code == 200, served.text
    assert served.json() == client.get(canonical, headers=admin_h).json()


@pytest.mark.parametrize(
    "method,path,anonymous,refusal",
    [
        ("GET", "/atlassian/wiki/rest/api/user/current", True, "forbidden"),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/restriction", True, "forbidden"),
        ("DELETE", "/atlassian/wiki/rest/api/content/{content}/label/nope", True, "forbidden"),
        # served on real, published in no document
        ("GET", "/atlassian/wiki/rest/api/content/{content}/history", True, "forbidden"),
        ("GET", "/atlassian/wiki/rest/api/space/{space}/content", True, "forbidden"),
        ("GET", "/atlassian/wiki/rest/api/audit", True, "not-permitted"),
        ("GET", "/atlassian/wiki/rest/api/template/blueprint", True, "not-permitted"),
        (
            "GET",
            "/atlassian/wiki/rest/atlassian-connect/1/app/module/dynamic",
            True,
            "not-permitted",
        ),
        # the controls: one real runs with no credential at all, and a caller whose credential
        # resolves (``backlot.routers.atlassian._confluence_refusal``)
        ("POST", "/atlassian/wiki/rest/api/contentbody/convert/async/bulk/tasks", True, None),
        ("GET", "/atlassian/wiki/rest/api/user/current", False, None),
        ("GET", "/atlassian/wiki/rest/api/content/{content}/history", False, None),
    ],
)
def test_confluence_refuses_an_operation_it_publishes_to_a_caller_it_cannot_name(
    client, admin_h, keys, method, path, anonymous, refusal
):
    """Pins the anonymous refusals ``backlot.routers.atlassian._confluence_refusal`` gives:
    ``errors.atlassian.CONFLUENCE_FORBIDDEN_BODY``, or on the services
    ``backlot.routers.atlassian._CONFLUENCE_NOT_PERMITTED`` names
    ``errors.atlassian.CONFLUENCE_NOT_PERMITTED_BODY`` with the headers its comment names."""
    r = client.request(method, path.format(**keys), headers={} if anonymous else admin_h)
    if refusal is None:
        assert r.status_code == 404, r.text
        return
    assert r.status_code == 403
    assert r.headers["content-type"] == "application/json"
    if refusal == "forbidden":
        assert r.content == errors_atlassian.CONFLUENCE_FORBIDDEN_BODY
        assert len(r.content) == 190
        assert "expires" not in r.headers
        return
    assert (
        r.content == b'{"message":"Current user not permitted to use Confluence","statusCode":403}'
    )
    if path.endswith("/app/module/dynamic"):
        assert "expires" not in r.headers and "cache-control" not in r.headers
    else:
        assert r.headers["cache-control"] == "no-cache, no-store, must-revalidate"
        assert r.headers["expires"] == "Thu, 01 Jan 1970 00:00:00 GMT"


_PROBLEM = errors_atlassian.PROBLEM_JSON
_JAXRS_XML = errors_atlassian.JAXRS_XML_MEDIA_TYPE
_PAGE = errors_atlassian.HTML_MEDIA_TYPE
_JIRA_PAGE = errors_atlassian.JIRA_SITE_HTML_MEDIA_TYPE


@pytest.mark.parametrize(
    "path,anonymous,status,media_type,location,cache",
    [
        ("/atlassian/rest", False, 404, _PROBLEM, None, "no-cache, no-store, no-transform"),
        (
            "/atlassian/rest/nope/thing",
            False,
            404,
            _PROBLEM,
            None,
            "no-cache, no-store, no-transform",
        ),
        ("/atlassian/wiki/rest/api/nopesuchroute", False, 404, _JAXRS_XML, None, "no-transform"),
        ("/atlassian/wiki/rest/nope", False, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/nope", True, 404, _PAGE, None, None),
        # below a resource the API serves, the product's page rather than the API's 404
        ("/atlassian/wiki/rest/api/space/{space}/nope", False, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/space/NOPESUCH/deeper", False, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/content/{content}/nope", False, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/content/{content}/nope", True, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/content/nope/deeper", False, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/user/nope", True, 404, _PAGE, None, None),
        ("/atlassian/wiki/rest/api/contentbody/nope/deeper", True, 404, _PAGE, None, None),
        # Jersey's below them and at a REST plugin mount, where a name no plugin has is the page
        ("/atlassian/wiki/rest/api/user/watch/nope", True, 404, _JAXRS_XML, None, "no-transform"),
        (
            "/atlassian/wiki/rest/api/content/archive/nope",
            True,
            404,
            _JAXRS_XML,
            None,
            "no-transform",
        ),
        ("/atlassian/wiki/rest/applinks/2.0/x", True, 404, _JAXRS_XML, None, "no-transform"),
        ("/atlassian/wiki/rest/nope/1/x", True, 404, _PAGE, None, None),
        # the Confluence web app sends a caller with no credential to log in
        ("/atlassian/wiki/nope", False, 404, _PAGE, None, None),
        (
            "/atlassian/wiki/nope",
            True,
            302,
            None,
            "{site}/login?application=confluence&dest-url=%2Fwiki%2Fnope",
            None,
        ),
        # an escape in the path, and an escaped `?` beside a query (``unmatched_path``)
        (
            "/atlassian/wiki/nope%20x",
            True,
            302,
            None,
            "{site}/login?application=confluence&dest-url=%2Fwiki%2Fnope%2520x",
            None,
        ),
        (
            "/atlassian/wiki/nope%3Fx?a=1",
            True,
            302,
            None,
            "{site}/login?application=confluence&dest-url=%2Fwiki%2Fnope%253Fx%3Fa%3D1",
            None,
        ),
        # Jira's own not-found page, its charset in lower case
        ("/atlassian/foo", False, 404, _JIRA_PAGE, None, None),
        ("/atlassian/foo", True, 404, _JIRA_PAGE, None, None),
        ("/atlassian/restx/api/3/serverInfo", False, 404, _JIRA_PAGE, None, None),
        ("/atlassian/ex/jira/nope/rest/api/3/issue/NOPE-1", False, 404, _JIRA_PAGE, None, None),
        # the Jira web app
        (
            "/atlassian/browse",
            True,
            200,
            "text/html;charset=UTF-8",
            None,
            "no-cache, no-store, must-revalidate",
        ),
        (
            "/atlassian/browse/",
            True,
            200,
            "text/html",
            None,
            "no-store, max-age=0, stale-if-error=0",
        ),
        (
            "/atlassian/browse/",
            False,
            200,
            "text/html",
            None,
            "no-store, max-age=0, stale-if-error=0",
        ),
        (
            "/atlassian/browse/NOPE-1",
            True,
            200,
            "text/html",
            None,
            "no-store, max-age=0, stale-if-error=0",
        ),
        (
            "/atlassian/browse/NOPE-1",
            False,
            200,
            "text/html; charset=utf-8",
            None,
            "no-store, max-age=0, stale-if-error=0",
        ),
        # an encoded backslash in the key included, which is Tomcat's 400 under Jira's API
        # (``errors.atlassian.front_door``) and not here
        (
            "/atlassian/browse/A%5C1",
            True,
            200,
            "text/html",
            None,
            "no-store, max-age=0, stale-if-error=0",
        ),
        # The mount itself keeps its slash, since stripped it would be a path no route matches and
        # Starlette's slash redirect would send the client back to the spelling it asked for; it
        # is the site's root, which redirects.
        (
            "/atlassian/",
            True,
            302,
            None,
            "{site}/login.jsp?os_destination=http%3A%2F%2Ftestserver%2F",
            None,
        ),
        ("/atlassian/", False, 302, None, "{site}/jira/for-you", None),
        # Backlot's own paths that only start like the mount: FastAPI's 404 and none of the
        # products' headers, where a prefix test without the boundary would answer them as Jira.
        ("/atlassianx", False, 404, "backlot", None, None),
        ("/atlassianx/rest/api/3/serverInfo", False, 404, "backlot", None, None),
    ],
)
def test_atlassian_answers_by_which_mount_the_path_is_under(
    client, admin_h, keys, path, anonymous, status, media_type, location, cache
):
    """Pins the answer each mount gives: Jira's RFC 7807 under ``errors.atlassian.JIRA_REST``, the
    JAX-RS 404 under Confluence's API mount and at a REST plugin mount, a product's page where
    ``backlot.routers.atlassian._confluence_serves_html`` says real answers one, the Confluence web
    app's login redirect for a caller with no credential, and outside both mounts what
    ``backlot.routers.atlassian._site_surface`` answers. The pages are stubs with real's status and
    media type, and the caching is what ``backlot.routers.atlassian.vendor_headers`` and
    ``backlot.routers.atlassian._confluence_not_found`` say. So the mount decides the shape, not
    `is_confluence` alone."""
    r = client.get(
        path.format(**keys), headers={} if anonymous else admin_h, follow_redirects=False
    )
    assert r.status_code == status, r.text
    if media_type == "backlot":
        assert r.json() == {"detail": "Not Found"}
        assert "atl-request-id" not in r.headers
        return
    assert "atl-request-id" in r.headers
    assert r.headers.get("cache-control") == cache
    # the web app's static shell is served without Jira's request id
    assert ("x-arequestid" in r.headers) == (
        not path.startswith(("/atlassian/wiki", "/atlassian/browse/"))
    )
    if location is not None:
        assert r.headers["location"] == location.format(site="http://testserver")
        assert r.content == b"" and "content-type" not in r.headers
        return
    assert r.headers["content-type"] == media_type
    if status == 404 and media_type in (_PAGE, _JIRA_PAGE):
        assert r.text == errors_atlassian.HTML_NOT_FOUND


@pytest.mark.parametrize("version", [2, 3])
def test_jira_numeric_ids_resolve_exactly_and_preserve_acl(client, admin_h, tokens, version):
    """An issue's numeric id, and its key in lower or mixed case or with its number zero-padded,
    read as its key does, for the admin and each scoped token; the id with a leading zero is a 404
    (see store.jira_by_numeric_id), and so is the key with a 5,000-digit number, longer than `str`
    writes an `int` by default.
    """
    issues = client.get(
        "/atlassian/rest/api/3/search/jql?jql=project+%3D+payments&maxResults=50&fields=summary",
        headers=admin_h,
    ).json()["issues"]
    assert issues
    for issue in issues:
        path = f"/atlassian/rest/api/{version}/issue/"
        key, numeric = issue["key"], issue["id"]
        for suffix in ["", "/comment"]:
            by_key = client.get(path + key + suffix, headers=admin_h)
            by_id = client.get(path + numeric + suffix, headers=admin_h)
            assert by_id.status_code == by_key.status_code == 200
            assert by_id.json() == by_key.json()
            for spelling in (key.lower(), key.capitalize(), key.replace("-", "-0")):
                respelled = client.get(path + spelling + suffix, headers=admin_h)
                assert (respelled.status_code, respelled.json()) == (200, by_key.json())
            assert client.get(path + "0" + numeric + suffix, headers=admin_h).status_code == 404
            long_number = key.replace("-", "-" + "9" * 5000)
            assert client.get(path + long_number + suffix, headers=admin_h).status_code == 404
            for token in tokens.values():
                h = {"Authorization": "Bearer " + token}
                keyed = client.get(path + key + suffix, headers=h)
                numbered = client.get(path + numeric + suffix, headers=h)
                assert numbered.status_code == keyed.status_code
                assert numbered.json() == keyed.json()
                for spelling in (key.lower(), key.replace("-", "-0")):
                    respelled = client.get(path + spelling + suffix, headers=h)
                    assert respelled.status_code == keyed.status_code
                    assert respelled.json() == keyed.json()


_FOUND, _MISSING = ("SCRUM-7", "scrum-7", "Scrum-7"), ("SCRUM-999", "scrum-999")
_LONG_S = "\N{LATIN SMALL LETTER LONG S}crum-7"
_FULLWIDTH = "".join(chr(ord(letter) + 0xFEE0) for letter in "SCRUM") + "-7"
_SEVENS = (
    "SCRUM-07",
    "SCRUM-007",
    "SCRUM-+7",
    "SCRUM-\N{ARABIC-INDIC DIGIT SEVEN}",
    "SCRUM-\N{FULLWIDTH DIGIT SEVEN}",
)
_NOT_SEVENS = (
    "SCRUM--7",
    "SCRUM-7x",
    "SCRUM-9223372036854775807",
    "SCRUM-9223372036854775808",
    "SCRUM-\N{MATHEMATICAL BOLD DIGIT SEVEN}",
)
_WRITES = (("PUT", "", {"fields": {"zzqqnofield": "x"}}), ("POST", "/comment", {}))
#: Requests measured on Jira Cloud (see `_resolve_jira_key` and `_normalize_jira_key_number`), each
#: with the status and `key` it gets from a corpus whose one issue is `SCRUM-7`. A write that finds
#: the issue is the 405 a route here that takes only `GET` gives, where real went on to refuse the
#: body.
_JIRA_KEY_SPELLING_ROWS = [
    *(("GET", v, k, "", None, 200, "SCRUM-7") for v in "23" for k in (*_FOUND, "sCRUM-7")),
    *(("GET", v, k, "/comment", None, 200, None) for v in "23" for k in _FOUND),
    ("GET", "3", _LONG_S, "", None, 200, "SCRUM-7"),
    ("GET", "3", _LONG_S, "/comment", None, 200, None),
    ("GET", "3", _FULLWIDTH, "", None, 404, None),
    *(("GET", "3", k, "", None, 404, None) for k in _MISSING),
    *((m, v, k, tail, body, 405, None) for v in "23" for m, tail, body in _WRITES for k in _FOUND),
    *(
        (m, v, k, tail, body, 404, None)
        for v in "23"
        for m, tail, body in _WRITES
        for k in _MISSING
    ),
    *((m, "3", _LONG_S, tail, body, 405, None) for m, tail, body in _WRITES),
    *(("GET", "3", k, "", None, 200, "SCRUM-7") for k in _SEVENS),
    ("GET", "2", "SCRUM-07", "", None, 200, "SCRUM-7"),
    ("GET", "3", "SCRUM-07", "/comment", None, 200, None),
    *(("GET", "3", k, "", None, 404, None) for k in _NOT_SEVENS),
    *((m, "3", "SCRUM-07", tail, body, 405, None) for m, tail, body in _WRITES),
]


def test_jira_finds_an_issue_by_its_key_spelt_as_real_reads_it(tmp_path):
    """A corpus of its own, since no key in SAMPLE holds an `S` for `ſ` (U+017F) to stand for."""
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "jira",
                "doc_id": "j-scrum",
                "project": "scrum",
                "key": "SCRUM-7",
                "title": "T",
                "content": "c",
                "author_email": "a@x.com",
                "visibility": "public",
            }
        ],
    )
    got = {}
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        for method, version, key, tail, body, _, _ in _JIRA_KEY_SPELLING_ROWS:
            path = f"/atlassian/rest/api/{version}/issue/{quote(key)}{tail}"
            r = c.request(method, path, headers=h, json=body)
            got[method, version, key, tail] = (r.status_code, r.json().get("key"))
    assert len(got) == len(_JIRA_KEY_SPELLING_ROWS)
    assert got == {row[:4]: row[5:] for row in _JIRA_KEY_SPELLING_ROWS}


def test_jira_issue_ids_that_hash_alike_each_read_back_their_own_issue(tmp_path):
    """PAY-1425 and PAY-2172 share a numeric seed; each served id must read its own issue, and the
    subtask and parent entries that point at them carry those ids, under both API versions."""
    keys = ("PAY-1425", "PAY-2172")
    corpus = [
        {
            "source_type": "jira",
            "doc_id": key,
            "key": key,
            "project": "payments",
            "title": key,
            "content": "Body.",
            "author_email": "ava@acme.com",
            "created": "2026-01-01T00:00:00Z",
            "issuetype": "Task",
            "status": "To Do",
            **({"parent": "PAY-1425"} if key == "PAY-2172" else {}),
        }
        for key in keys
    ]
    settings = tiny_corpus(tmp_path, corpus)
    admin = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {admin}"}
        for version in (2, 3):
            path = f"/atlassian/rest/api/{version}/issue/"
            ids = {}
            for key in keys:
                by_key = c.get(path + key, headers=h)
                assert by_key.status_code == 200
                ids[key] = by_key.json()["id"]
                by_id = c.get(path + ids[key], headers=h)
                assert by_id.status_code == 200 and by_id.json()["key"] == key
                assert by_id.json() == by_key.json()
                assert (
                    c.get(path + ids[key] + "/comment", headers=h).json()
                    == c.get(path + key + "/comment", headers=h).json()
                )
            assert len(set(ids.values())) == len(keys)
            parent = c.get(path + ids["PAY-1425"], headers=h).json()["fields"]
            assert [s["id"] for s in parent["subtasks"]] == [ids["PAY-2172"]]
            assert parent["subtasks"][0]["self"].endswith("/issue/" + ids["PAY-2172"])
            child = c.get(path + ids["PAY-2172"], headers=h).json()["fields"]
            assert child["parent"]["id"] == ids["PAY-1425"]


_SEARCH = "/atlassian/wiki/rest/api/search?cql=type%3Dpage"


@pytest.mark.parametrize(
    "method,path,credential,status,cached",
    [
        ("GET", _SEARCH + "&limit=1", "admin", 200, True),
        ("HEAD", _SEARCH + "&limit=1", "admin", 200, True),
        ("GET", _SEARCH + "&limit=-1", "admin", 400, True),
        ("GET", _SEARCH + "&limit=abc", "admin", 404, True),
        ("HEAD", _SEARCH + "&start=abc", "admin", 404, True),
        ("GET", _SEARCH + "&limit=2&cursor=abc", "admin", 400, True),
        ("GET", _SEARCH + "&limit=1", None, 403, True),
        ("HEAD", _SEARCH + "&limit=1", None, 403, True),
        ("GET", _SEARCH + "&limit=1", "Basic !!!", 401, False),
        ("HEAD", _SEARCH + "&limit=1", "Basic !!!", 401, False),
        ("POST", _SEARCH + "&limit=1", "admin", 405, False),
        ("OPTIONS", _SEARCH + "&limit=1", "admin", 200, False),
        ("GET", "/atlassian/wiki/rest/api/content?limit=1", "admin", 200, False),
    ],
)
def test_confluence_search_carries_the_cache_pair_where_real_does(
    client, admin_h, method, path, credential, status, cached
):
    """Pins where ``backlot.routers.atlassian.vendor_headers`` puts the search's `cache-control`
    and `expires`, each row's status and headers as Confluence Cloud answered it."""
    headers = {"admin": admin_h, None: {}}.get(credential, {"Authorization": credential})
    r = client.request(method, path, headers=headers)
    assert r.status_code == status, r.text
    if cached:
        assert r.headers["cache-control"] == "no-cache, no-store, must-revalidate"
        assert r.headers["expires"] == "Thu, 01 Jan 1970 00:00:00 GMT"
    else:
        assert "cache-control" not in r.headers and "expires" not in r.headers


# --- the front door's own refusals: a page before either product ----------------------------

#: The pages the layers in front of both products send (``errors.atlassian`` dates each), each as
#: its length in bytes and the SHA-256 of its text with the `Request ID:` line read as
#: `Request ID: <id>`: the one line two of CloudFront's answers differ by, a value seeded from the
#: method and path here and random on real.
_CLOUDFRONT_405 = (915, "367a52dd1b2cf9f4508bbc97dd06390705cba5cf43446e0b57bae8e36aeabd2c")
_CLOUDFRONT_METHOD_403 = (1053, "5dd68faa0cbf2eb7f73764c74991458af12c48974ee1abbe35e55303c9e76207")
_CLOUDFRONT_400 = (915, "73a1d9f5d62fcebdc292a776e609c11154344817ddfa6d4d1fa2b753bdc6f8b6")
_CLOUDFRONT_BLOCKED = (919, "9d105cf52ff43a5280d20ee1f0fdfac202ef44d9d70b25857d2a7b6ad3a59e45")
_NGINX_400 = (150, "487ad0d2cf075f4328a1adf57ef428759ad4e2c873a8ebd2ad9653990829c9cf")
_OPENRESTY_405 = (154, "4a327e30d348f9975e50913c72d1bdb067f31f726722326c17c6af8d7f04b3a6")
_OPENRESTY_404 = (150, "ee1a27178227546d3dcc49e611a6d72e4f1c30080ee4493ae4085b58a49e28e6")
_TOMCAT_400 = (435, "141d0eee920f04eae74509434b49e8c473014166b90ec31e6f03596a782bf89f")
_EDGE_400 = (126, "8266721d920027d1f639bfc978f9293bd845ffd458017961400c519328e2c328")
_EDGE_PAGE = "text/html"
_TOMCAT_PAGE = "text/html;charset=utf-8"


_FRONT_DOOR_ROWS = [
    # the CDN: `TRACE` is its 405, a method spelled as the 403's rule spells one its 403, any
    # other its 400, and a `%00` or a broken escape its 400 ahead of the method and the firewall
    ("TRACE", "/rest/api/3/serverInfo", 405, _CLOUDFRONT_405, _EDGE_PAGE),
    ("PROPFIND", "/rest/api/3/serverInfo", 403, _CLOUDFRONT_METHOD_403, _EDGE_PAGE),
    ("MKACTIVITY", "/rest/api/3/serverInfo", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%00", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("TRACE", "/rest/api/3/nope%00", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("PATCH", "/rest/api/3/nope%00", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%zz", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo%2", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space/%", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%%41", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%u005c", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("TRACE", "/rest/api/3/nope%zz", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("PROPFIND", "/rest/api/3/nope%zz", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<script>%zz", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    # its firewall (`errors.atlassian.waf_blocks`): a tag, and a step up a directory
    ("GET", "/rest/api/3/nope<script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope%3Cscript%3E", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space/A<script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%253Cscript%253E", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope&lt;script&gt;", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope</script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<svg>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<svgx>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<xslt>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<!doctypex>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope<!ENTITY>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope..%2F..%2Fetc%2Fpasswd", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope..%5Cy", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope/..;/x", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope/..%3B/x", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope/..;;;;/x", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope/..;%3B/x", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo?x=..%2Fy", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo?x=..%5C", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo?x=..%5C&y=1", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo?x=..%5C%5Cy", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/rest/api/3/serverInfo?x=..%5C%2Fy", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    # the method's refusal before the firewall's, the firewall's before the gateway's `PATCH`
    ("PROPFIND", "/rest/api/3/nope<script>", 403, _CLOUDFRONT_METHOD_403, _EDGE_PAGE),
    ("PATCH", "/rest/api/3/nope<script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    # the gateway's `PATCH`, which picks the product with each run of slashes read as one and
    # comes before Tomcat
    ("PATCH", "/rest/api/3/serverInfo", 400, _NGINX_400, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/api/space", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("PATCH", "/wiki", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("PATCH", "//wiki/rest/api/space", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/api/space/NO%2FSUCH", 405, _OPENRESTY_405, _EDGE_PAGE),
    # the gateway's page under `/wiki/rest/mywork` and the layers around it
    # (``errors.atlassian.OPENRESTY_NOT_FOUND``)
    *[
        (method, "/wiki/rest/mywork/latest/x", 404, _OPENRESTY_404, _EDGE_PAGE)
        for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS")
    ],
    *[
        ("GET", path, 404, _OPENRESTY_404, _EDGE_PAGE)
        for path in (
            *("/wiki/rest/mywork", "/wiki/rest/myworkx", "/wiki/rest/mywork%2Fx"),
            *("/wiki/rest/my%77ork/x", "/wiki//rest/mywork/x", "/wiki/rest//mywork/x"),
            *("/wiki/rest/mywork/a%2Fb", "/wiki/rest/mywork/a%5Cb", "/wiki/rest/mywork/["),
        )
    ],
    ("GET", "/wiki/rest/mywork/nope%00", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/mywork/<script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/wiki/rest/mywork/a;b", 400, _EDGE_400, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/mywork/latest/x", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("GET", "/wiki/rest/mywor", 404, None, "text/html;charset=UTF-8"),
    ("GET", "/wiki/rest/MYWORK/latest/x", 404, None, "text/html;charset=UTF-8"),
    # Confluence's Tomcat: an encoded slash or backslash anywhere under `/wiki/` but `spaces/`
    ("GET", "/wiki/rest/api/space/NO%2FSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("POST", "/wiki/rest/api/space/NO%2FSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/wiki/rest/api/space/NO%2fSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/wiki/rest/api/space/NO%5CSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "//wiki/rest/api/space/NO%2FSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/wiki/rest/api/nope%2Fthing", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/wiki/rest/api/space%2F", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/wiki/display/A%2FB", 400, _TOMCAT_400, _TOMCAT_PAGE),
    # and on Jira's API an encoded backslash, at a path no route matches and at served ones
    ("GET", "/rest/api/3/nope%5Cx", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/rest/api/3/issue/A%5CB", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/rest/api/3/issue/A%5CB/comment?maxResults=abc", 400, _TOMCAT_400, _TOMCAT_PAGE),
    # and on Jira, on its API and off it, an escape that does not decode to UTF-8, on each method
    # Tomcat answers and beside a backslash
    *[
        ("GET", f"/rest/api/3/issue/nope{escape}x", 400, _TOMCAT_400, _TOMCAT_PAGE)
        for escape in ("%80", "%e9", "%C3", "%C0%80", "%E2%82", "%ED%A0%80", "%F4%90%80%80")
    ],
    ("GET", "/rest/api/3/serverInfo%80", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/rest/agile/1.0/nope%80x", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/nope%80x", 400, _TOMCAT_400, _TOMCAT_PAGE),
    *[
        (method, "/rest/api/3/issue/nope%80x", 400, _TOMCAT_400, _TOMCAT_PAGE)
        for method in ("HEAD", "OPTIONS", "POST", "PUT", "DELETE")
    ],
    ("GET", "/rest/api/3/issue/nope%5C%80x", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("GET", "/rest/api/3/issue/nope%80%5Cx", 400, _TOMCAT_400, _TOMCAT_PAGE),
    # and on Confluence a `[` or a `]` in the path, at a route's path and at paths no route
    # serves, and in a query value eight of the eleven characters it refuses there, the other
    # three being ``tests.test_request_target._PRINTABLE``'s, which the test client escapes; a
    # broken escape in the query beside one, and a `\` in the path, which reads as a `/`
    *[
        ("GET", path, 400, _TOMCAT_400, _TOMCAT_PAGE)
        for path in (
            *("/wiki/rest/api/nope[x", "/wiki/rest/api/nope]x", "/wiki/rest/api/space[x"),
            *("/wiki/api/v2/nope[x", "/wiki/nope[x", "/wiki/spaces[x", "/wiki/home[x"),
            *(f"/wiki/rest/api/nope?b={c}x" for c in "[\\]^`{|}"),
            *("/wiki/rest/api/space?b=[x", "/wiki/rest/api/search?cql=type%3Dpage&b=[x"),
            *("/wiki/rest/api/content?b=[x", "/wiki/api/v2/pages?b=[x", "/wiki/nope?b=[x"),
            *("/wiki/x/abc?b=[x", "/wiki/display/X?b=[x", "/wiki/people?b=[x"),
            *("/wiki/spaces?b=[x", "/wiki/rest/api/space?b=[x&c=%x"),
            *("/wiki/rest/api/space?c=%x&b=[x", "/wiki/rest/api/nope[y\\x"),
            "/wiki/rest/api/space%2Fx[x",
        )
    ],
    # the edge's 400 for a `;`, bare or escaped in either case, wherever it stands, a `..;` the
    # firewall lets through included (the shape `Accept` picks is
    # `test_atlassian_edge_refuses_a_semicolon_in_the_shape_accept_picks`)
    ("GET", "/rest/api/3/nope%3Bx", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope%3bx", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope;x%3By", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/A%3BB", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/A;B", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/A%3BB/comment?maxResults=abc", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope%3Bx", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space/NO;SUCH", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space/NO%3BSUCH", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/content/1;2", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nopeA..;/x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/nope/..;a/x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/browse/A-1;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/x;y", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/x;y", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/spaces/X;y", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api;x", 400, _EDGE_400, _EDGE_PAGE),
    ("PATCH", "/rest/api/3/issue/A;B", 400, _EDGE_400, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/api/space;x", 400, _EDGE_400, _EDGE_PAGE),
    # and where it stands among the other layers' refusals (``errors.atlassian.front_door``)
    ("GET", "/rest/api/3/nope%00;x", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("PROPFIND", "/rest/api/3/nope;x", 403, _CLOUDFRONT_METHOD_403, _EDGE_PAGE),
    ("GET", "/rest/api/3/..;/nope;x", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space/A%2FB;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/A%5CB;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/nope%80x;y", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/rest/api/3/issue/nope%00%80x", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("PROPFIND", "/rest/api/3/issue/nope%80x", 403, _CLOUDFRONT_METHOD_403, _EDGE_PAGE),
    ("TRACE", "/rest/api/3/issue/nope%80x", 405, _CLOUDFRONT_405, _EDGE_PAGE),
    ("PATCH", "/rest/api/3/issue/nope%80x", 400, _NGINX_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope[y%zzx", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope%zzy[x", 400, _CLOUDFRONT_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope[y;x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/nope;y[x", 400, _EDGE_400, _EDGE_PAGE),
    ("GET", "/wiki/rest/api/space;x?b=[x&", 400, _EDGE_400, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/api/nope[x", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("PATCH", "/wiki/rest/api/space?b=[x", 405, _OPENRESTY_405, _EDGE_PAGE),
    ("PROPFIND", "/wiki/nope[x", 403, _CLOUDFRONT_METHOD_403, _EDGE_PAGE),
    # a `HEAD` is the page's status and length with no body
    ("HEAD", "/rest/api/3/nope<script>", 403, _CLOUDFRONT_BLOCKED, _EDGE_PAGE),
    ("HEAD", "/wiki/rest/api/space/NO%2FSUCH", 400, _TOMCAT_400, _TOMCAT_PAGE),
    ("HEAD", "/rest/api/3/nope;x", 400, _EDGE_400, _EDGE_PAGE),
    ("HEAD", "/wiki/rest/api/space?b=[x", 400, _TOMCAT_400, _TOMCAT_PAGE),
    # what none of them refuses reaches the product: a tag the firewall does not name, a
    # closing tag but `script`'s, a name short of `!doctype`, a tag in the query, a `..\` there
    # that neither a `\` nor a `/` nor the end of the value follows, a `;` there, a step in a
    # parameter's name, a broken escape in the query, Jira's decoded slash, the web app's
    # `spaces/` in any case, Jira's query holding a `[`, and the web app's pages holding one in
    # the query, and under `spaces/` in the path too
    ("GET", "/rest/api/3/serverInfo?b=[x", 200, None, errors_atlassian.JIRA_JSON_MEDIA_TYPE),
    *[
        ("GET", path, 404, None, "text/html;charset=UTF-8")
        for path in (
            *("/wiki?b=[x", "/wiki/?b=[x", "/wiki/home?b=[x", "/wiki/HOME?b=[x"),
            *("/wiki/home/?b=[x", "/wiki/search?b=[x", "/wiki/Search?b=[x"),
            *("/wiki/spaces/X?b=[x", "/wiki/SPACES/X?b=[x"),
            *("/wiki/spaces/X[x", "/wiki/SPACES/X[x", "//wiki/spaces/X[x"),
        )
    ],
    ("GET", "/rest/api/3/nope<img>", 404, None, errors_atlassian.PROBLEM_JSON),
    ("GET", "/rest/api/3/nope</style>", 404, None, errors_atlassian.PROBLEM_JSON),
    ("GET", "/rest/api/3/nope<!doctyp>", 404, None, errors_atlassian.PROBLEM_JSON),
    ("GET", "/rest/api/3/nope<!ELEMENT>", 404, None, errors_atlassian.PROBLEM_JSON),
    (
        "GET",
        "/rest/api/3/serverInfo?q=<script>",
        200,
        None,
        errors_atlassian.JIRA_JSON_MEDIA_TYPE,
    ),
    (
        "GET",
        "/rest/api/3/serverInfo?x=..%5Cy",
        200,
        None,
        errors_atlassian.JIRA_JSON_MEDIA_TYPE,
    ),
    ("GET", "/rest/api/3/serverInfo?x=..%3B", 200, None, errors_atlassian.JIRA_JSON_MEDIA_TYPE),
    (
        "GET",
        "/rest/api/3/serverInfo?x=..%5C.",
        200,
        None,
        errors_atlassian.JIRA_JSON_MEDIA_TYPE,
    ),
    ("GET", "/rest/api/3/serverInfo?..%2F=1", 200, None, errors_atlassian.JIRA_JSON_MEDIA_TYPE),
    ("GET", "/rest/api/3/serverInfo?x=%zz", 200, None, errors_atlassian.JIRA_JSON_MEDIA_TYPE),
    ("GET", "/rest/api/3/issue/A%2FB", 404, None, errors_atlassian.PROBLEM_JSON),
    # an escape that decodes to UTF-8, and on Confluence one that does not
    ("GET", "/rest/api/3/issue/nope%C3%A9x", 404, None, errors_atlassian.JIRA_JSON_MEDIA_TYPE),
    ("GET", "/rest/api/3/serverInfo%C3%A9", 404, None, errors_atlassian.PROBLEM_JSON),
    ("GET", "/wiki/rest/api/space/nope%80x", 404, None, "application/json"),
    # the web app answers `spaces/` itself (real's single-page app at 200, which is not copied)
    ("GET", "/wiki/spaces/NO%2FSUCH", 404, None, "text/html;charset=UTF-8"),
    ("GET", "/wiki/SPACES/NO%2FSUCH", 404, None, "text/html;charset=UTF-8"),
]


def _front_door(client, admin_h, method, vendor_path, status, page, media_type):
    """Each refusal is the page real sent, held here as its length and digest, with the headers its
    layer carries (``errors.atlassian.FrontDoor``). The edge's `;` page is the stub
    ``errors.atlassian._EDGE_PAGE_400`` describes. Which layer gives a refusal and in what order is
    ``errors.atlassian.front_door``'s, which carries the measurement. The rows with no page reach
    the product. The credential does not change which layer answers, so an admin request is enough
    to show a served route does not reach its handler."""
    path, _, query = vendor_path.partition("?")
    answer = errors_atlassian.front_door(method, f"/atlassian{path}", query)
    r = _spelled(client, method).request("GET", f"/atlassian{vendor_path}", headers=admin_h)
    assert r.status_code == status, r.text
    assert r.headers["content-type"] == media_type
    if page is None:
        assert answer is None
        return
    length, digest = page
    assert "allow" not in r.headers
    assert ("content-language" in r.headers) == (media_type == _TOMCAT_PAGE)
    # the gateway's two ids, which the edge's 400 carries too where no `;` is bare
    ids = page in (_NGINX_400, _OPENRESTY_405, _OPENRESTY_404, _TOMCAT_400) or (
        page == _EDGE_400 and ";" not in vendor_path
    )
    for name in ("atl-request-id", "atl-traceid"):
        assert (name in r.headers) == ids, name
    for name in ("x-content-type-options", "x-xss-protection"):
        assert (name in r.headers) == (page not in (_CLOUDFRONT_405, _CLOUDFRONT_400)), name
    assert r.headers.get("access-control-allow-origin") == ("*" if page == _EDGE_400 else None)
    if method == "HEAD":
        assert r.content == b"" and r.headers["content-length"] == str(length)
        return
    assert len(r.content) == length
    assert re.search(r"Request ID: [A-Za-z0-9_-]{54}==\n", r.text) or "Request ID" not in r.text
    normalised = re.sub(r"Request ID: \S+", "Request ID: <id>", r.text)
    assert hashlib.sha256(normalised.encode()).hexdigest() == digest


def test_atlassian_front_door_answers_before_either_product(client, admin_h):
    assert _failures(_front_door, _FRONT_DOOR_ROWS, client, admin_h) == {}


_EDGE_JSON = b'{"message":"","status":400}\n'
_EDGE_STUB = (
    b'<!DOCTYPE html><html><head><meta name="details" content="lua_response">'
    b"<title>400</title></head><body><p>400</p></body></html>"
)


_SEMICOLON_ROWS = [
    (*row, vendor_path)
    for vendor_path in (
        "/rest/api/3/issue/A;B",
        "/rest/api/3/nope%3Bx",
        "/wiki/rest/api/space/NO;SUCH",
    )
    for row in [
        ("application/json", "application/json", _EDGE_JSON),
        ("application/json, text/html", "application/json", _EDGE_JSON),
        ("text/html, application/json", "application/json", _EDGE_JSON),
        ("application/json;q=0, text/html", "application/json", _EDGE_JSON),
        ("APPLICATION/JSON", "text/html", _EDGE_STUB),
        ("application/*, application/xml", "text/html", _EDGE_STUB),
        ("text/html", "text/html", _EDGE_STUB),
        ("*/*", "text/html", _EDGE_STUB),
    ]
    # every `Accept` on the issue's path, and each shape on the other two
    if vendor_path.endswith("A;B") or row[0] in ("application/json", "APPLICATION/JSON")
]
assert len(_SEMICOLON_ROWS) == 8 + 2 * 2


@pytest.mark.parametrize("accept,media_type,body,vendor_path", _SEMICOLON_ROWS)
def test_atlassian_edge_refuses_a_semicolon_in_the_shape_accept_picks(
    client, admin_h, vendor_path, accept, media_type, body
):
    """The edge's 400 for a `;` (``errors.atlassian.front_door``), in the shape `Accept` picks, with
    no charset on either product."""
    r = client.get(f"/atlassian{vendor_path}", headers={**admin_h, "Accept": accept})
    assert r.status_code == 400
    assert r.headers["content-type"] == media_type
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.content == body


@pytest.mark.parametrize(
    "method,path",
    [
        ("TRACE", "/github/user"),
        ("PROPFIND", "/notion/v1/users"),
        ("GET", "/slack/api/auth.test%00"),
        ("PATCH", "/s3/"),
    ],
)
def test_atlassian_front_door_answers_under_atlassian_alone(client, admin_h, method, path):
    """A request another vendor's mount takes that the front door would refuse under `/atlassian`
    gets no page of CloudFront's or the gateway's: the middleware
    (``backlot.main.answer_at_the_atlassian_front_door``) passes any path it does not own."""
    r = _spelled(client, method).request("GET", path, headers=admin_h)
    for layer in ("CloudFront", "nginx", "openresty"):
        assert layer not in r.text, (layer, r.status_code)


# --- a write on a served path: the operation's own answer, not a 405 -------------------------


@pytest.mark.parametrize(
    "method,vendor_path,body,status",
    [
        # an issue write is the issue's 404, and with no body the 415 the operation's media-type
        # check gives first; a route here takes only GET, so the method reaches `unmatched_path`
        ("DELETE", "/rest/api/3/issue/NOPE-999999", "{}", 404),
        ("DELETE", "/rest/api/2/issue/NOPE-999999", "{}", 404),
        ("PUT", "/rest/api/3/issue/NOPE-999999", "{}", 404),
        ("PUT", "/rest/api/3/issue/NOPE-999999", None, 415),
        ("POST", "/rest/api/3/issue/NOPE-999999/comment", "{}", 404),
        ("POST", "/rest/api/3/issue/NOPE-999999/comment", None, 415),
        # a project role write at a key that names nothing is the project's 404
        ("POST", "/rest/api/3/project/NOPESUCHZZ/role/999", "{}", 404),
        ("PUT", "/rest/api/3/project/NOPESUCHZZ/role/999", None, 415),
        ("PUT", "/rest/api/3/project/NOPESUCHZZ/role/999", "{}", 404),
        ("DELETE", "/rest/api/3/project/NOPESUCHZZ/role/999", None, 404),
        # `issue/archive`'s own write, which real runs (a 400) and Backlot does not
        ("PUT", "/rest/api/3/issue/archive", "{}", 405),
    ],
)
def test_jira_runs_a_write_on_a_served_path_where_a_route_takes_only_get(
    client, method, vendor_path, body, status
):
    """The same path's `GET` is served (the `test_admin_*` crawls exercise it); the write differs
    only by method and reaches the operation real reaches (``_JIRA_ISSUE_WRITES``,
    ``_JIRA_ROLE_WRITES`` and ``_jira_operation`` in ``backlot.routers.atlassian`` carry the
    measurement). A method no operation is published for is the 405
    ``errors.atlassian.method_not_allowed`` answers, which
    `test_jira_refuses_a_wrong_method_as_rfc_7807_naming_the_methods_it_takes` pins. No
    credential."""
    kwargs = {"content": body, "headers": {"Content-Type": "application/json"}} if body else {}
    r = client.request(method, f"/atlassian{vendor_path}", **kwargs)
    assert r.status_code == status, r.text
    if status == 415:
        assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
        assert r.json()["detail"] == "Content-Type 'null' is not supported."
    elif status == 405:
        assert r.headers["content-type"] == errors_atlassian.PROBLEM_JSON
        assert r.json()["detail"] == f"Method '{method}' is not supported."
    else:
        assert sorted(r.json()) == ["errorMessages", "errors"]  # `errors.atlassian.http_body`


_SPRING_415 = "org.springframework.web.HttpMediaTypeNotSupportedException: "
_OUT_OF_RANGE = 'Invalid quality value "{}": should be between 0.0 and 1.0'
_JSON_TYPE = "application/json"


_OPERATION_REFUSALS = [
    # a Spring write that checks its `Content-Type` first: its 415, naming the type as read,
    # then the caller's refusal for the type it takes
    ("POST", "/wiki/rest/api/content/abc123/child/attachment", None, None, 415, "''"),
    ("POST", "/wiki/rest/api/content/abc123/child/attachment", None, "", 415, "''"),
    *(
        (method, f"/wiki/rest/api/{path}", None, "text/plain", 415, "'text/plain'")
        for method, path in (
            ("POST", "content/abc123/child/attachment"),
            ("PUT", "content/abc123/state"),
            ("PUT", "space/abc123/theme"),
            ("POST", "space/abc123/permission"),
        )
    ),
    ("POST", "/wiki/rest/api/content/abc123/child/attachment", None, "APPLICATION/JSON", 415)
    + ("'application/json'",),
    (
        "POST",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "TEXT/Plain;Charset=UTF-8;X=Y",
        415,
        "'text/plain;Charset=UTF-8;X=Y'",
    ),
    ("POST", "/wiki/rest/api/content/abc123/child/attachment", None, "foo", 415)
    + ("Invalid mime type \"foo\": does not contain '/'",),
    # a type Spring's parser cannot read, named for its reason
    # (``errors.atlassian._invalid_mime_type``), and `*` and `text/plain;a`, which it reads
    *(
        ("POST", "/wiki/rest/api/space/abc123/permission", None, ctype, 415, reason)
        for ctype, reason in (
            (
                "text/plain;charset=nope",
                "Invalid mime type \"text/plain;charset=nope\": unsupported charset 'nope'",
            ),
            (
                "text/",
                "Invalid mime type \"text/\": does not contain subtype after '/'",
            ),
            (
                "a/b c",
                'Invalid mime type "a/b c": Invalid token character \' \' in token "b c"',
            ),
            (";x", "Invalid mime type \";x\": 'mimeType' must not be empty"),
            (" ;x", "Invalid mime type \";x\": 'mimeType' must not be empty"),
            (
                "text/plain\xa0",
                'Invalid mime type "text/plain\xa0": '
                "Invalid token character '\xa0' in token \"plain\xa0\"",
            ),
            (
                "text/plain;charset=nope\xa0",
                'Invalid mime type "text/plain;charset=nope\xa0": nope\xa0',
            ),
            (
                "*/json",
                'Invalid mime type "*/json": '
                "wildcard type is legal only in '*/*' (all mime types)",
            ),
            ("*", "'*/*'"),
            ("/plain", "Invalid mime type \"/plain\": 'type' must not be empty"),
            (
                "text//plain",
                'Invalid mime type "text//plain": Invalid token character \'/\' in token "/plain"',
            ),
            (
                "text/plain;=x",
                "Invalid mime type \"text/plain;=x\": 'parameter' must not be empty",
            ),
            ("text/plain;a=", "Invalid mime type \"text/plain;a=\": 'value' must not be empty"),
            (
                "text/plain;a b=c;charset=nope",
                'Invalid mime type "text/plain;a b=c;charset=nope": '
                "Invalid token character ' ' in token \"a b\"",
            ),
            (
                "text/plain;a=b c",
                'Invalid mime type "text/plain;a=b c": Invalid token character \' \' in token "b c"',
            ),
            (
                'text/plain;a="b',
                'Invalid mime type "text/plain;a="b": Invalid token character \'"\' in token ""b"',
            ),
            ("text/plain;charset=a b", 'Invalid mime type "text/plain;charset=a b": a b'),
            (
                "t x/p y",
                'Invalid mime type "t x/p y": Invalid token character \' \' in token "t x"',
            ),
            (
                "text/pl ain;charset=nope",
                'Invalid mime type "text/pl ain;charset=nope": '
                "Invalid token character ' ' in token \"pl ain\"",
            ),
            (
                "text/plain;=",
                "Invalid mime type \"text/plain;=\": 'parameter' must not be empty",
            ),
            ("text/plain;a", "'text/plain'"),
            (
                "text/plain; charset = nope ",
                "Invalid mime type \"text/plain; charset = nope\": unsupported charset 'nope'",
            ),
        )
    ),
    # the charset Tomcat reads first (``errors.atlassian.refuse_a_confluence_charset``)
    *(
        ("POST", "/wiki/rest/api/space/abc123/permission", None, ctype, status, body)
        for ctype, status, body in (
            ("text/plain;charset=", 500, b""),
            ("application/json;charset=", 500, b""),
            ("application/json; charset=", 500, b""),
            ("text/plain;Charset=", 500, b""),
            ("text/plain;charset", 500, b""),
            ('text/plain;charset=""', 500, b""),
            ("text/plain;charset=utf-8;charset=", 500, b""),
            ("application/json;charset=utf-8;Charset=", 500, b""),
            ("text/plain;charset=_x", 500, b""),
            ('text/plain;charset="a b"', 500, b""),
            ("text/plain; charset =", 500, b""),
            ('text/plain;charset;a="b', 500, b""),
            ("application/json;charset=;charset=utf-8", 403, None),
            ("text/plain;charset=;charset=utf-8", 415, "'text/plain;charset=utf-8'"),
            (
                "text/plain;charset=;x=y",
                415,
                "Invalid mime type \"text/plain;charset=;x=y\": 'value' must not be empty",
            ),
            (
                "text/plain;charset= ;x=y",
                415,
                "Invalid mime type \"text/plain;charset= ;x=y\": 'value' must not be empty",
            ),
            ("foo;charset=", 415, "Invalid mime type \"foo;charset=\": does not contain '/'"),
            (";charset=", 415, "Invalid mime type \";charset=\": 'mimeType' must not be empty"),
            (
                "text/plain;a b=c;charset=",
                415,
                'Invalid mime type "text/plain;a b=c;charset=": '
                "Invalid token character ' ' in token \"a b\"",
            ),
            (
                "text/plain;charset=_x;a b=c",
                415,
                'Invalid mime type "text/plain;charset=_x;a b=c": _x',
            ),
            (
                'text/plain;charset="nope"',
                415,
                'Invalid mime type "text/plain;charset="nope"": unsupported charset \'nope\'',
            ),
        )
    ),
    # the parameters kept (``errors.atlassian._spring_media_type``)
    *(
        ("POST", "/wiki/rest/api/content/abc123/child/attachment", None, ctype, 415, named)
        for ctype, named in (
            ("application/json;charset=nope;charset=utf-8", "'application/json;charset=utf-8'"),
            ("application/json;Charset=nope;charset=utf-8", "'application/json;charset=utf-8'"),
            ("application/json;charset=utf-8;Charset=nope", "'application/json;Charset=nope'"),
            ("application/xml;x=1;X=2", "'application/xml;X=2'"),
            ("application/xml;Q=2", "'application/xml;Q=2'"),
            ("application/xml;q=2;Q=0.5", "'application/xml;Q=0.5'"),
            ("application/xml;q=1d", "'application/xml;q=1d'"),
            ("application/xml;q=-0", "'application/xml;q=-0'"),
        )
    ),
    # a `q` Spring cannot read, the one thing wrong with the type: why, in Spring's words and
    # Java's (``errors.atlassian._spring_quality_reason``)
    *(
        ("POST", "/wiki/rest/api/space/abc123/permission", None, ctype, 415)
        + (f'Invalid media type "{ctype}": {reason}',)
        for ctype, reason in (
            ("application/json;q=2", _OUT_OF_RANGE.format("2")),
            ('application/xml;q="2"', _OUT_OF_RANGE.format("2")),
            ('application/xml;q=" 2"', _OUT_OF_RANGE.format(" 2")),
            ("application/xml;q=NaN", _OUT_OF_RANGE.format("NaN")),
            ("application/xml;q=0x1.8p0", _OUT_OF_RANGE.format("0x1.8p0")),
            ("text/plain;q=0x1p1024", _OUT_OF_RANGE.format("0x1p1024")),
            ("application/xml;Q=0.5;q=2", _OUT_OF_RANGE.format("2")),
            ("application/xml;Charset=bogus;q=2", _OUT_OF_RANGE.format("2")),
            ("application/xml;charset=ISO_8859-1:1987;q=2", _OUT_OF_RANGE.format("2")),
            ("application/xml;q=abc", 'For input string: "abc"'),
            ('application/xml;q="abc "', 'For input string: "abc"'),
            ("application/xml;q=-", 'For input string: "-"'),
            ("application/xml;q=0x1.8", 'For input string: "0x1.8"'),
            ("application/xml;q=1.2e3.4", 'For input string: "1.2e3.4"'),
            ("application/xml;q=1.2.3", "multiple points"),
            ("application/xml;q=.5.5", "multiple points"),
            ("application/xml;q=-..", "multiple points"),
            ('application/xml;q=""', "empty String"),
        )
    ),
    (
        "POST",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "multipart/form-data;boundary=x;q=2",
        415,
        'Invalid media type "multipart/form-data;boundary=x;q=2": ' + _OUT_OF_RANGE.format("2"),
    ),
    # a charset Java does not name, in the case Spring checks, and one named in another case
    (
        "POST",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "multipart/form-data; boundary=x; charset=u8",
        415,
        'Invalid mime type "multipart/form-data; boundary=x; charset=u8": '
        "unsupported charset 'u8'",
    ),
    (
        "POST",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "multipart/form-data; boundary=x; Charset=bogus",
        403,
        errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,
    ),
    (
        "POST",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "multipart/form-data; boundary=x",
        403,
        errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,
    ),
    ("POST", "/wiki/rest/api/content/abc123/child/attachment/1/data", None, _JSON_TYPE, 415)
    + ("'application/json'",),
    ("PUT", "/wiki/rest/api/content/abc123/state", None, None, 415, "''"),
    ("PUT", "/wiki/rest/api/content/abc123/state", None, _JSON_TYPE, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/space/abc123/permission", None, _JSON_TYPE, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    # Tomcat's 401 for a Basic value it cannot read comes before the 415
    ("POST", "/wiki/rest/api/content/abc123/child/attachment", "Basic !!!", _JSON_TYPE, 401)
    + (errors_atlassian.tomcat_page(401).encode(),),
    # a Spring write that checks nothing first refuses the caller with or without a body
    ("DELETE", "/wiki/rest/api/space/abc123", None, None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content/abc123/label", None, _JSON_TYPE, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    # a JAX-RS write: Tomcat's page for a type it cannot read, an empty 415 for one other than
    # JSON (but `settings/lookandfeel`'s), and the not-permitted refusal for JSON or none
    ("POST", "/wiki/rest/api/content/archive", None, _JSON_TYPE, 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/content/archive", None, "text/plain", 415, b""),
    ("POST", "/wiki/rest/api/template", None, "application/xml", 415, b""),
    ("POST", "/wiki/rest/api/content/archive", None, "foo", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    # Jersey's own reading of a type: a wildcard JSON matches is JSON, a charset is not looked
    # up and an empty parameter is skipped, and a parameter with no name, no `=`, an empty value
    # or space beside the `=` is unreadable
    ("POST", "/wiki/rest/api/template", None, "*/*", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "application/*", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "*/json", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "application/json;charset=nope", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, 'application/json; ;x="a;b"', 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "text/*", 415, b""),
    ("POST", "/wiki/rest/api/template", None, "application/*+json", 415, b""),
    ("POST", "/wiki/rest/api/template", None, "application/json;;", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, 'application/json;x="a\\"b"', 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "a@b/json", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;=x", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;x", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;x=", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;charset =utf-8", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;charset= utf-8", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("DELETE", "/wiki/rest/api/user/watch/space/NOPESUCHZZ", None, "", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, 'application/json;x="a', 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json/x", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "a/b c", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;x?y", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json;x=1 ;y=2", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("POST", "/wiki/rest/api/template", None, "application/json;x=1 ;y", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    # the value's ends, as ``backlot.errors.atlassian.jersey_media_type`` trims them
    ("POST", "/wiki/rest/api/template", None, "application/json\xa0", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "\x85application/json", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/template", None, "application/json\t", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    # the two that ran: a type Jersey cannot read is its 400 too, JSON reaches the operation,
    # which real runs and Backlot does not serve
    ("POST", "/wiki/rest/api/contentbody/convert/async/1", None, "application/json;x", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/contentbody/convert/async/1", None, _JSON_TYPE, 404, None),
    ("POST", "/wiki/rest/api/contentbody/convert/async/bulk/tasks", None, "text/plain", 415, b""),
    ("PUT", "/wiki/rest/api/settings/lookandfeel", None, "text/plain", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("PUT", "/wiki/rest/api/settings/lookandfeel", None, "foo", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("DELETE", "/wiki/rest/api/relation/1/from/user/a/to/content/2", None, None, 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    # each operation the four lists in ``backlot.routers.atlassian`` name, with no credential:
    # the nineteen GETs and the JAX-RS writes but the two that run, the not-permitted 403, the
    # Spring writes that check a type, the 415 for `text/plain`, and the GETs real serves
    # outside the document, the Stackless 403
    *(
        ("GET", f"/wiki/rest/{path}", None, None, 403)
        + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,)
        for path in (
            "api/audit",
            "api/audit/export",
            "api/audit/retention",
            "api/audit/since",
            "api/content-states",
            "api/longtask",
            "api/longtask/1",
            "api/relation/1/from/1/1/to/1",
            "api/relation/1/from/1/1/to/1/1",
            "api/relation/1/to/1/1/from/1",
            "api/search/user",
            "api/settings/lookandfeel",
            "api/template/blueprint",
            "api/template/page",
            "api/template/1",
            "api/user/watch/content/1",
            "api/user/watch/label/1",
            "api/user/watch/space/1",
            "atlassian-connect/1/app/module/dynamic",
        )
    ),
    # the same GETs reading a `Content-Type` (``_CONFLUENCE_JAXRS_GETS``)
    *(
        ("GET", f"/wiki/rest/{path}", None, "text/plain", 415, b"")
        for path in (
            "api/audit",
            "api/audit/export",
            "api/audit/retention",
            "api/audit/since",
            "api/content-states",
            "api/longtask",
            "api/longtask/1",
            "api/relation/1/from/1/1/to/1",
            "api/relation/1/from/1/1/to/1/1",
            "api/relation/1/to/1/1/from/1",
            "api/search/user",
            "api/template/blueprint",
            "api/template/page",
            "api/template/1",
            "api/user/watch/content/1",
            "api/user/watch/label/1",
            "api/user/watch/space/1",
            "atlassian-connect/1/app/module/dynamic",
        )
    ),
    ("GET", "/wiki/rest/api/settings/lookandfeel", None, "text/plain", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("GET", "/wiki/rest/api/audit", None, "application/*+json", 415, b""),
    ("GET", "/wiki/rest/api/audit", None, "application/json;charset=_x", 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("GET", "/wiki/rest/api/audit", None, "foo", 400, errors_atlassian.tomcat_page(400).encode()),
    ("GET", "/wiki/rest/api/audit", None, "application/json;x=", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("GET", "/wiki/rest/api/settings/lookandfeel", None, "foo", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    # a path no service serves: the header Jersey cannot read is the 400 page ahead of
    # its 404, and a type it can read leaves that 404 alone
    ("GET", "/wiki/rest/api/nosuch", None, "foo", 400, errors_atlassian.tomcat_page(400).encode()),
    ("GET", "/wiki/rest/api/nosuch", None, "", 400, errors_atlassian.tomcat_page(400).encode()),
    ("GET", "/wiki/rest/api/nosuch", None, "text/plain", 404, None),
    # the two `contentbody/convert` reads, which ``_CONFLUENCE_JAXRS_GETS`` names as well
    ("GET", "/wiki/rest/api/contentbody/convert/async/1", None, "text/plain", 415, b""),
    ("GET", "/wiki/rest/api/contentbody/convert/async/bulk/tasks", None, "application/xml")
    + (415, b""),
    ("GET", "/wiki/rest/api/contentbody/convert/async/1", None, "foo", 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    # the header sent twice (``_jaxrs_media_refusal``), and a Spring GET and write as controls
    *(
        ("GET" if path else "POST", path or "/wiki/rest/api/template", None, twice, 400)
        + (errors_atlassian.tomcat_page(400).encode(),)
        for path, twice in (
            ("", (_JSON_TYPE, _JSON_TYPE)),
            ("/wiki/rest/api/audit", (_JSON_TYPE, "text/plain")),
            ("/wiki/rest/api/settings/lookandfeel", ("text/plain", "text/plain")),
            ("/wiki/rest/api/nosuch", (_JSON_TYPE, _JSON_TYPE)),
        )
    ),
    ("GET", "/wiki/rest/api/content/1", None, (_JSON_TYPE, "text/plain"), 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    # a blank value beside one is left out, and blank ones alone read as an empty value
    ("GET", "/wiki/rest/api/audit", None, ("", _JSON_TYPE), 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("GET", "/wiki/rest/api/audit", None, (_JSON_TYPE, " "), 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("GET", "/wiki/rest/api/audit", None, ("\t", "text/plain"), 415, b""),
    ("GET", "/wiki/rest/api/audit", None, ("", _JSON_TYPE, _JSON_TYPE), 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("GET", "/wiki/rest/api/audit", None, ("", "", _JSON_TYPE), 403)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY,),
    ("GET", "/wiki/rest/api/nosuch", None, ("", ""), 400)
    + (errors_atlassian.tomcat_page(400).encode(),),
    ("POST", "/wiki/rest/api/content", None, (_JSON_TYPE, "text/plain"), 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    *(
        (method, path, None, None, 403, errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY)
        for method, path in (
            ("POST", "/wiki/rest/api/audit"),
            ("PUT", "/wiki/rest/api/audit/retention"),
            ("POST", "/wiki/rest/api/content/archive"),
            ("POST", "/wiki/rest/api/content/blueprint/instance/1"),
            ("PUT", "/wiki/rest/api/content/blueprint/instance/1"),
            ("PUT", "/wiki/rest/api/relation/1/from/1/1/to/1/1"),
            ("DELETE", "/wiki/rest/api/relation/1/from/1/1/to/1/1"),
            ("PUT", "/wiki/rest/api/settings/lookandfeel"),
            ("POST", "/wiki/rest/api/settings/lookandfeel/custom"),
            ("DELETE", "/wiki/rest/api/settings/lookandfeel/custom"),
            ("POST", "/wiki/rest/api/template"),
            ("PUT", "/wiki/rest/api/template"),
            ("DELETE", "/wiki/rest/api/template/1"),
            ("POST", "/wiki/rest/api/user/watch/content/1"),
            ("DELETE", "/wiki/rest/api/user/watch/content/1"),
            ("POST", "/wiki/rest/api/user/watch/label/1"),
            ("DELETE", "/wiki/rest/api/user/watch/label/1"),
            ("POST", "/wiki/rest/api/user/watch/space/1"),
            ("DELETE", "/wiki/rest/api/user/watch/space/1"),
            ("POST", "/wiki/rest/atlassian-connect/1/app/module/dynamic"),
            ("DELETE", "/wiki/rest/atlassian-connect/1/app/module/dynamic"),
        )
    ),
    *(
        (method, path, None, "text/plain", 415, "'text/plain'")
        for method, path in (
            ("POST", "/wiki/rest/api/content/1/child/attachment"),
            ("PUT", "/wiki/rest/api/content/1/child/attachment"),
            ("POST", "/wiki/rest/api/content/1/child/attachment/1/data"),
            ("POST", "/wiki/rest/api/content/1/pagehierarchy/copy"),
            ("POST", "/wiki/rest/api/content/1/permission/check"),
            ("POST", "/wiki/rest/api/content/1/restriction"),
            ("PUT", "/wiki/rest/api/content/1/restriction"),
            ("PUT", "/wiki/rest/api/content/1/state"),
            ("POST", "/wiki/rest/api/content/1/version"),
            ("POST", "/wiki/rest/api/group"),
            ("POST", "/wiki/rest/api/group/userByGroupId"),
            ("POST", "/wiki/rest/api/space/1/permission"),
            ("POST", "/wiki/rest/api/space/1/permission/custom-content"),
            ("PUT", "/wiki/rest/api/space/1/theme"),
            ("POST", "/wiki/rest/api/user/1/property/1"),
            ("PUT", "/wiki/rest/api/user/1/property/1"),
        )
    ),
    *(
        ("GET", f"/wiki/rest/api/{path}", None, None, 403)
        + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,)
        for path in (
            "content/1/child",
            "content/1/history",
            "content/1/property",
            "content/1/version",
            "space/ENG/content",
            "space/ENG/property",
        )
    ),
    # an `OPTIONS` asks for no operation and is refused by none of these
    ("OPTIONS", "/wiki/rest/api/content/1/label", None, None, 404, None),
]


def _operation_refusal(client, method, vendor_path, authorization, ctype, status, body):
    """With no credential real refuses each operation these rows name, published or served outside
    the document, before it runs, in the order and shape ``_published_answer``,
    ``_CONFLUENCE_CONSUMES``, ``_CONFLUENCE_JAXRS_WRITES``, ``_CONFLUENCE_NOT_PERMITTED_GETS`` and
    ``_CONFLUENCE_OUTSIDE_THE_DOCUMENT`` in ``backlot.routers.atlassian`` carry the measurement for.
    A 415's ``body`` is the reason Spring gives; the 401's is Tomcat's page, as real's is. An
    `OPTIONS` at a published write's path is the 404 real answers it, not a refusal, and
    `/wiki/rest/api/nosuch`, at which no operation is, the 404 or the 400 page
    ``_confluence_not_found`` gives. A ``ctype`` of two values sends the header twice."""
    ctypes = () if ctype is None else (ctype,) if isinstance(ctype, str) else ctype
    headers = [("Content-Type", value) for value in ctypes]
    if authorization is not None:
        headers.append(("Authorization", authorization))
    r = sent_as(
        client, method, f"/atlassian{vendor_path}", headers, content=b"x" if ctype else None
    )
    assert r.status_code == status, r.text
    if isinstance(body, str):
        reason = body if body.startswith("Invalid") else f"Content type {body} not supported"
        assert r.json() == {
            "errors": [
                {"status": 415, "code": "UNSUPPORTED_MEDIA_TYPE", "title": _SPRING_415 + reason}
            ]
        }
    elif body is not None:
        assert r.content == body
        assert r.headers.get("content-type") == (
            None
            if body == b""
            else errors_atlassian.TOMCAT_MEDIA_TYPE
            if status in (400, 401)
            else _JSON_TYPE
        )


def test_confluence_answers_an_operation_before_it_runs(client):
    assert _failures(_operation_refusal, _OPERATION_REFUSALS, client) == {}


_UPLOAD = "/wiki/rest/api/content/abc123/child/attachment"
_ATTACHMENT_WRITES = (("POST", _UPLOAD), ("PUT", _UPLOAD), ("POST", f"{_UPLOAD}/att1/data"))
_PARSER_500 = (
    b'{"errors":[{"status":500,"code":"INTERNAL_SERVER_ERROR","title":"Internal Server Error"}]}'
)
_UNNAMED_UPLOAD = "/wiki/rest/api/content/999999999/child/attachment"
#: A part named `file` with a `filename`, and that part with its lines ended in LF alone, with no
#: delimiter after it, and with its first header running into the closing delimiter
_FILE_PART = (
    b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n'
    b"Content-Type: text/plain\r\n\r\nhello\r\n--x--\r\n"
)
_LF_PART = _FILE_PART.replace(b"\r\n", b"\n")
_UNCLOSED_PART = _FILE_PART.removesuffix(b"--x--\r\n")
_UNENDED_PART = _FILE_PART.replace(b"Content-Type: text/plain\r\n\r\nhello\r\n", b"")

#: Rows for ``errors.atlassian.refuse_a_multipart_it_cannot_read``, each (method, path,
#: `Authorization`, `Content-Type`, `Accept`, status, `content-type`) as real answered it with the
#: body `x`, or with the body an eighth value names; a ninth is the reason Spring gives a 415, and
#: ``"admin"`` is the admin's token.
_MULTIPART_IT_CANNOT_READ = [
    # The comma-separated boundary measured in ``errors.atlassian._multipart_boundary``:
    # the parser finds it, then Spring refuses the media type.
    *(
        (method, _UNNAMED_UPLOAD, caller, f"multipart/form-data,boundary={boundary}", "*/*")
        + (415, "application/json", _FILE_PART)
        + (
            f'Invalid mime type "multipart/form-data,boundary={boundary}": '
            f"Invalid token character ',' in token \"form-data,boundary={boundary}\"",
        )
        for method, caller, boundary in (
            ("PUT", None, "x"),
            ("POST", None, "x"),
            ("PUT", "admin", "x"),
            ("POST", "admin", "x"),
            ("PUT", None, "y"),
        )
    ),
    # and a comma inside the quotes around a boundary is part of it
    *(
        (method, _UNNAMED_UPLOAD, None, 'multipart/form-data; boundary="x,y"', "*/*", status)
        + ("application/json", body.replace(b"--x", b"--x,y"))
        for method in ("PUT", "POST")
        for status, body in ((403, _FILE_PART), (500, _LF_PART))
    ),
    *(
        (method, path, caller, ctype, None, 500, "application/json")
        for method, path in _ATTACHMENT_WRITES
        for caller in (None, "admin")
        for ctype in (
            "multipart/form-data",
            "multipart/form-data;charset=x-MacRoman",
            "MULTIPART/FORM-DATA",
            "multipart/mixed",
            "multipart/",
            "multipart/form-data; boundary=",
            'multipart/form-data; boundary=""',
            "multipart/form-data;charset=nope",
            "multipart/form-data;q=2",
        )
    ),
    *(
        (method, path, None, "multipart/form-data", accept, 500, media_type)
        for method, path in _ATTACHMENT_WRITES
        for accept, media_type in (
            ("text/html", None),
            ("application/problem+json", "application/problem+json"),
        )
    ),
    *(
        ("POST", _UPLOAD, None, "multipart/form-data", accept, 500, media_type)
        for accept, media_type in (
            ("text/plain", None),
            ("text/*", None),
            ("nope", None),
            ("application/hal+json", "application/hal+json"),
            ("*/*", "application/json"),
            ("text/html, application/json", "application/json"),
        )
    ),
    *(
        ("POST", _UPLOAD, None, ctype, None, status, "application/json")
        for ctype, status in (
            ("multipart/form-data; boundary=x", 403),
            ("multipart/form-data; BOUNDARY=x", 403),
            ('multipart/form-data; boundary=" "', 403),
            ("multipart/form-data; boundary=;boundary=x", 403),
            ('multipart/form-data; a"=;boundary=x', 415),
            ("multipart/form-data; boundary=x;charset=nope", 415),
            ("multipart/mixed; boundary=x", 415),
            ("multipartx/form-data", 415),
            ("multipart/form-data; boundary=x;boundary=", 500),
            ("multipart/form-data;boundary", 500),
            ("multipart/form-data; xboundary=x", 500),
        )
    ),
    # Tomcat's 401 for a Basic value it cannot read and the empty 500 for a charset Java cannot
    # name come first
    ("POST", _UPLOAD, "Basic !!!", "multipart/form-data", None, 401, "text/html;charset=utf-8"),
    ("POST", _UPLOAD, None, "multipart/form-data;charset=", None, 500, None),
    # a body that does not split at its boundary
    *(
        (method, _UNNAMED_UPLOAD, caller, "multipart/form-data; boundary=x", None, 500)
        + ("application/json", body)
        for method, caller, body in (
            ("PUT", "admin", _LF_PART),
            ("PUT", "admin", _UNCLOSED_PART),
            ("POST", "admin", _LF_PART),
            ("PUT", None, _LF_PART),
            ("POST", None, _LF_PART),
            ("PUT", None, _UNCLOSED_PART),
            ("PUT", "admin", _UNENDED_PART),
        )
    ),
    *(
        ("PUT", _UNNAMED_UPLOAD, "admin", ctype, accept, 500, media_type, _LF_PART)
        for ctype, accept, media_type in (
            ("multipart/form-data; boundary=x", "text/html", None),
            ("multipart/mixed; boundary=x", None, "application/json"),
            ("multipart/form-data; boundary=x;charset=nope", None, "application/json"),
        )
    ),
    ("PUT", _UNNAMED_UPLOAD, "Basic !!!", "multipart/form-data; boundary=x", None, 401)
    + ("text/html;charset=utf-8", _LF_PART),
]


def _multipart_it_cannot_read(
    client,
    admin_h,
    method,
    vendor_path,
    authorization,
    ctype,
    accept,
    status,
    media_type,
    body=b"x",
    reason=None,
):
    headers = [("Content-Type", ctype)]
    if authorization is not None:
        token = admin_h["Authorization"] if authorization == "admin" else authorization
        headers.append(("Authorization", token))
    if accept is not None:
        headers.append(("Accept", accept))
    r = sent_as(client, method, f"/atlassian{vendor_path}", headers, content=body)
    assert (r.status_code, r.headers.get("content-type")) == (status, media_type), r.text[:200]
    if status == 500:
        assert r.content == (_PARSER_500 if media_type else b"")
    elif reason is not None:
        assert r.json() == {
            "errors": [
                {"status": 415, "code": "UNSUPPORTED_MEDIA_TYPE", "title": _SPRING_415 + reason}
            ]
        }


def test_confluence_fails_a_multipart_upload_it_cannot_read(client, admin_h):
    assert _failures(_multipart_it_cannot_read, _MULTIPART_IT_CANNOT_READ, client, admin_h) == {}


#: Rows for ``errors.atlassian.refuse_a_credentialled_attachment_write``, each (method, path,
#: `Authorization`, a header it names, body, status, answer) as real answered it with the
#: `Content-Type` `multipart/form-data; boundary=x`, the answer its JSON body or, for Tomcat's 406
#: page, its `content-type`; ``"admin"`` is the admin's token. Where real ran the operation (its 404
#: for the id), the answer is the one this server gives that operation, which it does not serve.
_XSRF_403 = {
    "statusCode": 403,
    "message": (
        "com.atlassian.confluence.mvc.rest.common.exception.StacklessResponseStatusException: "
        '403 FORBIDDEN "XSRF check failed"'
    ),
}
_MISSING_FILE_PART_500 = {
    "statusCode": 500,
    "message": (
        "org.springframework.web.multipart.support.MissingServletRequestPartException: "
        "Required request part 'file' is not present"
    ),
}
_CALLER_403 = {"statusCode": 403, "message": errors_atlassian.CONFLUENCE_FORBIDDEN}
_POST_405 = {
    "errors": [
        {
            "status": 405,
            "code": "METHOD_NOT_ALLOWED",
            "title": (
                "org.springframework.web.HttpRequestMethodNotSupportedException: "
                "Request method 'POST' not supported"
            ),
        }
    ]
}
_PUT_405 = {
    "errors": [
        {
            "status": 405,
            "code": "METHOD_NOT_ALLOWED",
            "title": (
                "org.springframework.web.HttpRequestMethodNotSupportedException: "
                "Request method 'PUT' not supported"
            ),
        }
    ]
}
_UNNAMED_DATA = f"{_UNNAMED_UPLOAD}/att999999999/data"
_NOCHECK = ("X-Atlassian-Token", "nocheck")
#: A part named `file` with no `filename`, a `file` part whose content is 1,100 `message/rfc822`
#: headers, and the `file` part after a preamble and a CRLF and after one with nothing between
_NAME_ONLY_PART = _FILE_PART.replace(b'; filename="a.txt"', b"")
_NESTED_PART = (
    _FILE_PART.replace(b'"a.txt"', b'"a.eml"')
    .replace(b"text/plain", b"message/rfc822")
    .replace(b"hello", b"Content-Type: message/rfc822\r\n\r\n" * 1100 + b"x")
)
_PREAMBLED_PARTS = (b"preamble\r\n" + _FILE_PART, b"preamble" + _FILE_PART)
_ATTACHMENT_WRITE_WITH_BOUNDARY = [
    ("POST", _UNNAMED_UPLOAD, "admin", None, b"x", 403, _XSRF_403),
    ("PUT", _UNNAMED_UPLOAD, "admin", None, b"x", 500, _MISSING_FILE_PART_500),
    ("POST", _UNNAMED_DATA, "admin", None, b"x", 403, _XSRF_403),
    ("POST", _UNNAMED_UPLOAD, None, None, b"x", 403, _CALLER_403),
    ("PUT", _UNNAMED_UPLOAD, None, None, b"x", 403, _CALLER_403),
    ("POST", _UNNAMED_DATA, None, None, b"x", 403, _CALLER_403),
    ("POST", _UNNAMED_UPLOAD, "admin", _NOCHECK, b"x", 500, _MISSING_FILE_PART_500),
    ("POST", _UNNAMED_DATA, "admin", _NOCHECK, b"x", 500, _MISSING_FILE_PART_500),
    ("PUT", _UNNAMED_UPLOAD, "admin", _NOCHECK, b"x", 500, _MISSING_FILE_PART_500),
    *(
        ("POST", _UNNAMED_UPLOAD, "admin", ("X-Atlassian-Token", token), b"x", status, answer)
        for token, status, answer in (
            ("NOCHECK", 500, _MISSING_FILE_PART_500),
            ("no-check", 500, _MISSING_FILE_PART_500),
            ("x", 403, _XSRF_403),
            ("", 403, _XSRF_403),
        )
    ),
    ("POST", _UNNAMED_UPLOAD, "admin", None, _FILE_PART, 403, _XSRF_403),
    ("POST", _UNNAMED_UPLOAD, "admin", _NOCHECK, _FILE_PART, 405, _POST_405),
    ("PUT", _UNNAMED_UPLOAD, "admin", None, _FILE_PART, 405, _PUT_405),
    ("PUT", _UNNAMED_UPLOAD, "admin", None, _NESTED_PART, 405, _PUT_405),
    *(("PUT", _UNNAMED_UPLOAD, "admin", None, body, 405, _PUT_405) for body in _PREAMBLED_PARTS),
    ("PUT", _UNNAMED_UPLOAD, "admin", None, _NAME_ONLY_PART, 500, _MISSING_FILE_PART_500),
    # `Accept` comes first
    *(
        (method, _UNNAMED_UPLOAD, "admin", ("Accept", "text/html"), b"x", 406)
        + ("text/html;charset=utf-8",)
        for method in ("POST", "PUT")
    ),
]


def _attachment_write_with_boundary(
    client, admin_h, method, vendor_path, authorization, header, body, status, answer
):
    headers = [("Content-Type", "multipart/form-data; boundary=x")]
    if authorization is not None:
        token = admin_h["Authorization"] if authorization == "admin" else authorization
        headers.append(("Authorization", token))
    if header is not None:
        headers.append(header)
    r = sent_as(client, method, f"/atlassian{vendor_path}", headers, content=body)
    assert r.status_code == status, r.text[:200]
    if isinstance(answer, str):
        assert r.headers.get("content-type") == answer
    else:
        assert r.headers.get("content-type") == "application/json"
        assert r.json() == answer


def test_confluence_refuses_a_credentialled_attachment_write_with_a_boundary(client, admin_h):
    assert (
        _failures(_attachment_write_with_boundary, _ATTACHMENT_WRITE_WITH_BOUNDARY, client, admin_h)
        == {}
    )


_EMPTY_CHARSET = "text/plain;charset="

#: The status each kind of path answers a `Content-Type` whose charset Java cannot name
#: (``errors.atlassian.refuse_a_confluence_charset``) with: the empty 500 wherever Confluence's
#: Spring application answers (``atlassian.refuse_a_spring_confluence_charset``), whichever the
#: method and with a credential or without one, and real's own answer where it does not fail the
#: request. A ``ctype`` of two values sends the header twice, and ``"admin"`` is the admin's token.
_SPRING_CHARSET = [
    # a path a route serves, under its method, `HEAD`, `OPTIONS` and one it does not take
    ("GET", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/space", _EMPTY_CHARSET, "admin", 500),
    ("HEAD", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 500),
    ("OPTIONS", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 500),
    ("DELETE", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 500),
    ("POST", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/space/ENG", _EMPTY_CHARSET, None, 500),
    ("PUT", "/wiki/rest/api/space/ENG", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/content", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/content", _EMPTY_CHARSET, "admin", 500),
    ("POST", "/wiki/rest/api/content/1/label", _EMPTY_CHARSET, None, 500),
    # a path an operation is published at and no route serves
    ("GET", "/wiki/rest/api/user/current", _EMPTY_CHARSET, None, 500),
    ("OPTIONS", "/wiki/rest/api/user/current", _EMPTY_CHARSET, None, 500),
    ("DELETE", "/wiki/rest/api/user/current", _EMPTY_CHARSET, None, 500),
    # the product's page
    ("GET", "/wiki/rest/api/space/ENG/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/user/nope", _EMPTY_CHARSET, None, 500),
    ("OPTIONS", "/wiki/rest/api/group/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/label/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/contentbody/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/api/content/blueprint/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect/", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect/1", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect/2/x", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect/nope", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/atlassian-connect/1.0/x", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/applinks/1/x", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/nope/1/x", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/rest/applin%E2%84%AAs/1.0/x", _EMPTY_CHARSET, None, 500),
    # below those resources, the prefixes Jersey answers
    ("GET", "/wiki/rest/api/user/watch/nope", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/user/watchx/nope", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/content/archive/nope", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/content/blueprint/instance/1/nope", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/contentbody/convert/nope/x", _EMPTY_CHARSET, None, 400),
    # the v2 API
    ("GET", "/wiki/api/v2/spaces", _EMPTY_CHARSET, None, 500),
    ("POST", "/wiki/api/v2/spaces", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/api/v2/pages", _EMPTY_CHARSET, None, 500),
    ("POST", "/wiki/api/v2/pages", _EMPTY_CHARSET, None, 500),
    ("GET", "/wiki/api/v2/spaces", _EMPTY_CHARSET, "admin", 500),
    ("GET", "/wiki/api/v2/nope", _EMPTY_CHARSET, None, 500),
    ("PUT", "/wiki/api/v2/pages/1", _EMPTY_CHARSET, None, 500),
    ("OPTIONS", "/wiki/api/v2/spaces", _EMPTY_CHARSET, None, 500),
    # plugin mounts under `/wiki/rest/`
    ("GET", "/wiki/rest/atlassian-connect/1/nope", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/atlassian-connect/latest/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/prototype/1/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/applinks/1.0/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/applinks/2.0/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/plugins/1.0/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/Prototype/LATEST/x", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/atlassian-connect/1/", _EMPTY_CHARSET, None, 400),
    # `/wiki/rest/mywork` is the gateway's (``errors.atlassian.front_door``), ahead of the 500 and
    # of Tomcat's 401
    *(
        (method, "/wiki/rest/mywork/latest/x", _EMPTY_CHARSET, None, 404)
        for method in ("GET", "POST", "PUT", "DELETE", "OPTIONS")
    ),
    ("GET", "/wiki/rest/mywork/latest/x", _EMPTY_CHARSET, "admin", 404),
    ("GET", "/wiki/rest/mywork/latest/x", _EMPTY_CHARSET, "Basic !!!", 404),
    ("POST", "/wiki/rest/mywork/latest/x", _EMPTY_CHARSET, "Basic !!!", 404),
    ("GET", "/wiki/rest/myworkx", _EMPTY_CHARSET, None, 404),
    # the header twice: a blank value left out, the others read joined
    ("GET", "/wiki/rest/api/space", (_EMPTY_CHARSET, ""), None, 500),
    ("GET", "/wiki/rest/api/space", ("\t", _EMPTY_CHARSET), None, 500),
    ("GET", "/wiki/rest/api/space", ('text/plain;charset="utf-8', '"'), None, 500),
    ("GET", "/wiki/rest/api/space", (_EMPTY_CHARSET, "text/plain"), None, 403),
    ("GET", "/wiki/rest/api/space", ("\xa0", _EMPTY_CHARSET), None, 403),
    # where real does not fail the request
    ("GET", "/wiki/rest/api/space", _EMPTY_CHARSET, "Basic !!!", 401),
    ("POST", "/wiki/rest/api/space/abc123/permission", _EMPTY_CHARSET, "Basic !!!", 401),
    # a Basic value Tomcat cannot read is its 401 page where no operation answers
    ("OPTIONS", "/wiki/rest/api/space", _EMPTY_CHARSET, "Basic !!!", 401),
    ("DELETE", "/wiki/rest/api/space", _EMPTY_CHARSET, "Basic !!!", 401),
    ("OPTIONS", "/wiki/rest/api/user/current", _EMPTY_CHARSET, "Basic !!!", 401),
    ("DELETE", "/wiki/rest/api/user/current", _EMPTY_CHARSET, "Basic !!!", 401),
    ("GET", "/wiki/rest/api/space/ZZNOPE/nope", _EMPTY_CHARSET, "Basic !!!", 401),
    ("GET", "/wiki/rest/api", _EMPTY_CHARSET, "Basic !!!", 401),
    ("GET", "/wiki/rest/api/nosuch", _EMPTY_CHARSET, "Basic !!!", 401),
    ("GET", "/wiki/api/v2/spaces", _EMPTY_CHARSET, "Basic !!!", 401),
    ("GET", "/wiki/rest/api/nosuch", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/", _EMPTY_CHARSET, None, 400),
    ("OPTIONS", "/wiki/rest/api/audit", _EMPTY_CHARSET, None, 400),
    ("POST", "/wiki/rest/api/content/archive", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/rest/api/longtask", _EMPTY_CHARSET, None, 400),
    ("GET", "/wiki/nope", _EMPTY_CHARSET, None, 302),
    ("GET", "/wiki/rest/api/search?cql=type%3Dpage", "application/json;charset=_x", None, 403),
    ("PATCH", "/wiki/rest/api/space", _EMPTY_CHARSET, None, 405),
    ("GET", "/rest/api/3/serverInfo", _EMPTY_CHARSET, None, 200),
]


def _spring_charset(client, admin_h, method, vendor_path, ctype, authorization, status):
    ctypes = (ctype,) if isinstance(ctype, str) else ctype
    headers = [("Content-Type", value) for value in ctypes]
    if authorization is not None:
        token = admin_h["Authorization"] if authorization == "admin" else authorization
        headers.append(("Authorization", token))
    body = b"x" if method in ("POST", "PUT") else None
    r = sent_as(client, method, f"/atlassian{vendor_path}", headers, content=body)
    assert r.status_code == status, r.text[:200]
    if status == 500:
        assert (r.content, r.headers.get("content-type")) == (b"", None)
    elif status == 400:
        assert (r.text, r.headers.get("content-type")) == (
            errors_atlassian.tomcat_page(400),
            errors_atlassian.TOMCAT_MEDIA_TYPE,
        )


def test_confluence_fails_a_charset_java_cannot_name_where_spring_answers(client, admin_h):
    assert _failures(_spring_charset, _SPRING_CHARSET, client, admin_h) == {}
    # Two of the table's requests sent outside the mount, where `/wiki` is a path of Backlot's own:
    # FastAPI's 404, where under the mount they are Tomcat's 401 and the empty 500.
    outside = {}
    for path, credential in (("/wiki/rest/api/nosuch", "Basic !!!"), ("/wiki/api/v2/nope", None)):
        headers = [("Content-Type", _EMPTY_CHARSET)]
        if credential is not None:
            headers.append(("Authorization", credential))
        r = sent_as(client, "GET", path, headers)
        outside[path] = (r.status_code, r.content)
    assert outside == {
        "/wiki/rest/api/nosuch": (404, b'{"detail":"Not Found"}'),
        "/wiki/api/v2/nope": (404, b'{"detail":"Not Found"}'),
    }


#: A `POST` or a `PUT` whose `Content-Type` is a multipart type naming no boundary, at a path
#: Confluence's Spring application answers (``atlassian.refuse_a_spring_confluence_multipart``), and
#: the requests beside it that get past it. ``"admin"`` is the admin's token; ``"v1"`` and ``"v2"``
#: are the 500's JSON body in each API's shape under `application/json`, or, in a pair, under the
#: type the pair names, a string the reason of a 415, bytes the exact body, and None the status
#: alone. Each row is as real answered it, the admin's token sent as a non-administrator's Basic
#: credential.
_MULTIPART_NO_BOUNDARY = [
    # writes each API publishes, with a credential or without one
    ("POST", "/wiki/rest/api/space/ZZQ/permission", None, "multipart/form-data", None, 500, "v1"),
    (
        "POST",
        "/wiki/rest/api/space/ZZQ/permission",
        "admin",
        "multipart/form-data",
        None,
        500,
        "v1",
    ),
    (
        "POST",
        "/wiki/rest/api/content/999999999/version",
        None,
        "multipart/form-data",
        None,
        500,
        "v1",
    ),
    (
        "POST",
        "/wiki/rest/api/content/999999999/version",
        "admin",
        "multipart/form-data",
        None,
        500,
        "v1",
    ),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", "admin", "multipart/form-data", None, 500, "v1"),
    ("PUT", "/wiki/rest/api/content/999999999", None, "multipart/form-data", None, 500, "v1"),
    (
        "POST",
        "/wiki/rest/api/content/999999999/property",
        None,
        "multipart/form-data",
        None,
        500,
        "v1",
    ),
    ("POST", "/wiki/api/v2/pages", None, "multipart/form-data", None, 500, "v2"),
    ("POST", "/wiki/api/v2/pages", "admin", "multipart/form-data", None, 500, "v2"),
    ("PUT", "/wiki/api/v2/pages/999999999", None, "multipart/form-data", None, 500, "v2"),
    # a method the path does not take, a path no operation names, and the product's page
    ("PUT", "/wiki/rest/api/content", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content/999999999", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/rest/api/space/ZZQ/nope", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/rest/nope", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/rest/api", None, "multipart/form-data", None, 500, "v1"),
    ("POST", "/wiki/api/v2/nosuch", None, "multipart/form-data", None, 500, "v2"),
    # any multipart type in any case, and a boundary that is empty or has no value
    ("POST", "/wiki/rest/api/content", None, "MULTIPART/FORM-DATA", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, "multipart/mixed", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, "multipart/", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data; charset=utf-8", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data; boundary=", None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, 'multipart/form-data; boundary=""', None, 500, "v1"),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data;boundary", None, 500, "v1"),
    # `Accept` choosing the 500's type, or leaving it empty
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data", "*/*", 500, "v1"),
    (
        "POST",
        "/wiki/rest/api/content",
        None,
        "multipart/form-data",
        "application/problem+json",
        500,
        ("v1", "application/problem+json"),
    ),
    (
        "POST",
        "/wiki/api/v2/pages",
        None,
        "multipart/form-data",
        "application/problem+json",
        500,
        ("v2", "application/problem+json"),
    ),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data", "text/html", 500, b""),
    ("POST", "/wiki/rest/api/content", "admin", "multipart/form-data", "text/html", 500, b""),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data", "application/xml", 500, b""),
    (
        "POST",
        "/wiki/rest/api/space/ZZQ/permission",
        None,
        "multipart/form-data",
        "text/html",
        500,
        b"",
    ),
    (
        "POST",
        "/wiki/rest/api/content/999999999/version",
        None,
        "multipart/form-data",
        "text/html",
        500,
        b"",
    ),
    ("POST", "/wiki/api/v2/pages", None, "multipart/form-data", "text/html", 500, b""),
    # the charset's 500 and Tomcat's 401 come first
    (
        "POST",
        "/wiki/rest/api/space/ZZQ/permission",
        None,
        "multipart/form-data; charset=",
        None,
        500,
        b"",
    ),
    ("POST", "/wiki/rest/api/content", "Basic !!!", "multipart/form-data", None, 401)
    + (errors_atlassian.tomcat_page(401).encode(),),
    ("POST", "/wiki/api/v2/pages", "Basic !!!", "multipart/form-data", None, 401)
    + (errors_atlassian.tomcat_page(401).encode(),),
    # a boundary gets past it
    (
        "POST",
        "/wiki/rest/api/space/ZZQ/permission",
        None,
        "multipart/form-data; boundary=x",
        None,
        415,
        "'multipart/form-data;boundary=x'",
    ),
    (
        "POST",
        "/wiki/rest/api/content/999999999/version",
        None,
        "multipart/form-data; boundary=x",
        None,
        415,
        "'multipart/form-data;boundary=x'",
    ),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data; boundary=x", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data; Boundary=x", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content", None, 'multipart/form-data; boundary="x"', None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data; boundary= x", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content", None, "multipart/form-data,boundary=x", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    # a type that is no multipart type
    ("POST", "/wiki/rest/api/content", None, "multipart", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("POST", "/wiki/rest/api/content", None, "multipartx/form-data", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    # Jersey's path, and a `GET` or a `DELETE`, draw no 500
    ("POST", "/wiki/rest/api/search", None, "multipart/form-data", None, 405, b""),
    ("GET", "/wiki/rest/api/space", None, "multipart/form-data", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    (
        "GET",
        "/wiki/rest/api/content/abc123/child/attachment",
        None,
        "multipart/form-data",
        None,
        403,
    )
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
    ("DELETE", "/wiki/rest/api/content/999999999", None, "multipart/form-data", None, 403)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,),
]


def _multipart_no_boundary(
    client, admin_h, method, vendor_path, authorization, ctype, accept, status, body
):
    headers = [("Content-Type", ctype)]
    if accept is not None:
        headers.append(("Accept", accept))
    if authorization is not None:
        token = admin_h["Authorization"] if authorization == "admin" else authorization
        headers.append(("Authorization", token))
    content = b"x" if method in ("POST", "PUT", "DELETE") else None
    r = sent_as(
        client, method, f"/atlassian{vendor_path}", headers, content=content, bare=accept is None
    )
    assert r.status_code == status, r.text[:200]
    if body in ("v1", "v2") or isinstance(body, tuple):
        shape, media_type = body if isinstance(body, tuple) else (body, _JSON_TYPE)
        member: dict = {
            "status": 500,
            "code": "INTERNAL_SERVER_ERROR",
            "title": "Internal Server Error",
        }
        if shape == "v2":
            member["detail"] = None
        assert r.headers.get("content-type") == media_type
        assert r.json() == {"errors": [member]}
    elif isinstance(body, str):
        assert r.json() == {
            "errors": [
                {
                    "status": 415,
                    "code": "UNSUPPORTED_MEDIA_TYPE",
                    "title": _SPRING_415 + f"Content type {body} not supported",
                }
            ]
        }
    elif body is not None:
        assert r.content == body
        assert r.headers.get("content-type") == (
            None
            if body == b""
            else errors_atlassian.TOMCAT_MEDIA_TYPE
            if status in (400, 401)
            else _JSON_TYPE
        )


def test_confluence_fails_a_multipart_write_with_no_boundary(client, admin_h):
    assert _failures(_multipart_no_boundary, _MULTIPART_NO_BOUNDARY, client, admin_h) == {}


def _plugins_mount(
    client, admin_h, method, vendor_path, authorization, status, media, body, sent=None, allow=None
):
    headers = {**({} if authorization is None else admin_h), **(sent or {})}
    content = b"{}" if method in ("POST", "PUT") else None
    r = client.request(method, f"/atlassian{vendor_path}", headers=headers, content=content)
    assert r.status_code == status, r.text[:200]
    assert r.headers.get("content-type") == media
    if body is not None:
        assert r.content == body
    assert r.headers.get("allow") == allow


_FOO_ACCEPT = {"Accept": "foo"}
_JSON_ACCEPT = {"Accept": "application/json"}
_INSTALLED_ACCEPT = {"Accept": "application/vnd.atl.plugins.installed+json"}
_PLUGIN_ACCEPT = {"Accept": errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE}
_Q2_ACCEPT = {"Accept": "application/json;q=2"}
_JSON_BODY = {"Content-Type": "application/json"}

#: The answers ``backlot.routers.atlassian._confluence_plugins_answer`` gives at the plugins mount,
#: with the admin's token (``"admin"``) and with no credential. The two rows after the mount's own
#: answers pin what stands around it: a version that is no mount is the product's page, and two
#: segments below a mount is JAX-RS's 404.
_PLUGINS_MOUNT = [
    ("GET", "/wiki/rest/plugins/latest/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/plugins/1.0/x", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/plugins/1.0/x-key", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/plugins/1.0/x", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/plugins/latest/x", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/plugins/1.0/x-KEY", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/plugins/1.0/x/", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/plugins/1.0/x-key", "admin", 404)
    + (errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE, b""),
    ("GET", "/wiki/rest/plugins/1.0/-key", "admin", 404)
    + (errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE, b""),
    ("GET", "/wiki/rest/plugins/1.0/x-key/", "admin", 404)
    + (errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE, b""),
    ("GET", "/wiki/rest/plugins/1/x", None, 404, errors_atlassian.HTML_MEDIA_TYPE)
    + (errors_atlassian.HTML_NOT_FOUND.encode(),),
    ("GET", "/wiki/rest/plugins/1.0/nope/deeper", "admin", 404, "application/xml", None),
    # an `Accept` Jersey refuses, and one it cannot parse, ahead of each answer above
    ("GET", "/wiki/rest/plugins/1.0/x", None, 406, None, b"", _FOO_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x", "admin", 406, None, b"", _FOO_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x-key", None, 406, None, b"", _FOO_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x-key", "admin", 406, None, b"", _FOO_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x", None, 400, "text/plain", b"", _Q2_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x", "admin", 400, "text/plain", b"", _Q2_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/", "admin", 400, "text/plain", b"", _Q2_ACCEPT),
    # the one type each path produces, where `application/json` is neither
    ("GET", "/wiki/rest/plugins/1.0/x", None, 406, None, b"", _JSON_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x-key", "admin", 406, None, b"", _JSON_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/", None, 406, None, b"", _JSON_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/", "admin", 406, None, b"", _JSON_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED, _PLUGIN_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/x", None, 406, None, b"", _INSTALLED_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED, _INSTALLED_ACCEPT),
    ("GET", "/wiki/rest/plugins/1.0/", None, 406, None, b"", _PLUGIN_ACCEPT),
    # a `HEAD` at the mount itself with a credential is refused, where the `GET` beside it is left
    # to JAX-RS's 404 here; below the mount and with no credential it answers what the `GET` does
    ("HEAD", "/wiki/rest/plugins/1.0/", "admin", 403)
    + (errors_atlassian.PLUGINS_ERROR_MEDIA_TYPE, b""),
    ("HEAD", "/wiki/rest/plugins/latest/", "admin", 403)
    + (errors_atlassian.PLUGINS_ERROR_MEDIA_TYPE, b""),
    ("GET", "/wiki/rest/plugins/1.0/", "admin", 404, "application/xml", None),
    ("HEAD", "/wiki/rest/plugins/1.0/", "admin", 406, None, b"", _JSON_ACCEPT),
    ("HEAD", "/wiki/rest/plugins/1.0/", "admin", 400, "text/plain", b"", _Q2_ACCEPT),
    ("HEAD", "/wiki/rest/plugins/1.0/x", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, b""),
    ("HEAD", "/wiki/rest/plugins/1.0/x-key", "admin", 404)
    + (errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE, b""),
    ("HEAD", "/wiki/rest/plugins/1.0/", None, 403, "application/json", b""),
    # writes with no credential
    ("POST", "/wiki/rest/plugins/1.0/x", None, 405, None, b"", _JSON_BODY)
    + ("HEAD,DELETE,GET,OPTIONS,PUT",),
    ("PUT", "/wiki/rest/plugins/1.0/x-key", None, 415, None, b"", _JSON_BODY),
    ("DELETE", "/wiki/rest/plugins/1.0/x-key", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    # the mount spelt in another case: the spellings real answered as the plugins API, and the
    # ones it answered with JAX-RS's 404
    ("GET", "/wiki/rest/PLUGINS/1.0/x", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/Plugins/1.0/x", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/PLUGINS/1.0/x", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/Plugins/1.0/x", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/PLUGINS/1.0/x-key", "admin", 404)
    + (errors_atlassian.PLUGINS_PLUGIN_MEDIA_TYPE, b""),
    ("GET", "/wiki/rest/PLUGINS/latest/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/plugins/LATEST/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/PLUGINS/latest/", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/Plugins/latest/", "admin", 400)
    + (errors_atlassian.PLUGINS_TASK_ERROR_MEDIA_TYPE, errors_atlassian.PLUGINS_TASK_ERROR),
    ("GET", "/wiki/rest/PLUGINS/LATEST/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/pLuGiNs/1.0/", None, 403, "application/json")
    + (errors_atlassian.PLUGINS_NOT_PERMITTED,),
    ("GET", "/wiki/rest/PLUGINS/latest/x", None, 404, "application/xml", None),
    ("GET", "/wiki/rest/PLUGINS/latest/x", "admin", 404, "application/xml", None),
    ("GET", "/wiki/rest/plugins/LATEST/x", None, 404, "application/xml", None),
    ("GET", "/wiki/rest/plugins/LATEST/x", "admin", 404, "application/xml", None),
    ("GET", "/wiki/rest/PLUGINS/latest/x-key", "admin", 404, "application/xml", None),
    ("GET", "/wiki/rest/Plugins/latest/x", "admin", 404, "application/xml", None),
    ("GET", "/wiki/rest/PLUGINS/1.0", None, 404, errors_atlassian.HTML_MEDIA_TYPE)
    + (errors_atlassian.HTML_NOT_FOUND.encode(),),
]


def test_confluence_plugins_mount_answers_as_real_does(client, admin_h):
    assert _failures(_plugins_mount, _PLUGINS_MOUNT, client, admin_h) == {}


@pytest.mark.parametrize(
    "path, ctypes, accept, status, body",
    [
        # a path whose answer is the page reads no `Content-Type`
        ("/wiki/rest/api/space/ENG/nope", ("foo",), None, 404, errors_atlassian.HTML_NOT_FOUND),
        ("/wiki/rest/api/space/ENG/nope", (_JSON_TYPE, _JSON_TYPE), None, 404)
        + (errors_atlassian.HTML_NOT_FOUND,),
        # elsewhere the 400 page comes ahead of the empty 500 for an `Accept` Jersey cannot parse
        ("/wiki/rest/api/nosuch", ("foo",), "application/json;q=2", 400)
        + (errors_atlassian.tomcat_page(400),),
        ("/wiki/rest/api/nosuch", (_JSON_TYPE, _JSON_TYPE), "application/json;q=2", 400)
        + (errors_atlassian.tomcat_page(400),),
        ("/wiki/rest/api/nosuch", ("text/plain",), "application/json;q=2", 500, ""),
    ],
)
def test_confluence_unserved_path_reads_its_content_type_where_real_does(
    client, path, ctypes, accept, status, body
):
    """Pins where ``_confluence_not_found`` reads a `Content-Type` among its other answers."""
    headers = [("Content-Type", value) for value in ctypes]
    if accept is not None:
        headers.append(("Accept", accept))
    r = sent_as(client, "GET", f"/atlassian{path}", headers)
    assert (r.status_code, r.text) == (status, body)


# --- what `Accept` asks for: the 406, and the shapes a refusal takes from it --------------------

_HTML = "text/html"
_JSON = "application/json"
_PROBLEM = errors_atlassian.PROBLEM_JSON
_JIRA_JSON = errors_atlassian.JIRA_JSON_MEDIA_TYPE
_TOMCAT = errors_atlassian.TOMCAT_MEDIA_TYPE
_UNREAD_BESIDE_JSON = "application/json,*.*;q=0.9"
_BROWSER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
_INFO = "/atlassian/rest/api/3/serverInfo"
_SEARCH = "/atlassian/rest/api/3/search/jql"
_ISSUE_NOPE = "/atlassian/rest/api/3/issue/NOPE-1"
_ISSUE_BRACKET = "/atlassian/rest/api/3/issue/A%5BB"
_SPACES = "/atlassian/wiki/rest/api/space"
_ATTACH = "/atlassian/wiki/rest/api/content/1/child/attachment"
_LABEL = "/atlassian/wiki/rest/api/space/NOPESUCH/label"
_CQL = "/atlassian/wiki/rest/api/search?cql=type%3Dpage"
_LICENSE = "/atlassian/rest/api/3/license/approximateLicenseCount"
#: Tomcat's page by status (``errors.atlassian.tomcat_page``): as long as real's was, and the title
#: real's carried in its `<title>` and its `<h1>`.
_TOMCAT_PAGES = {
    400: (435, "HTTP Status 400 – Bad Request"),
    401: (437, "HTTP Status 401 – Unauthorized"),
    403: (431, "HTTP Status 403 – Forbidden"),
    405: (449, "HTTP Status 405 – Method Not Allowed"),
    406: (441, "HTTP Status 406 – Not Acceptable"),
    415: (457, "HTTP Status 415 – Unsupported Media Type"),
}
_PRESENT = ...

_EMPTY_HTML = errors_atlassian.HTML_MEDIA_TYPE
_COLUMNS_PRODUCE = (
    "application/json;charset=UTF-8, application/json, application/*+json, application/yaml, "
    "application/xml, text/xml, application/*+xml"
)


#: Jira's 500 page as real sent it, its length and the SHA-256 of its text with the log reference
#: and the trace id read as `<log>` and `<trace>` (``errors.atlassian.jira_oops_page``).
_JIRA_OOPS = (1703, "8f3cc6f7eac5d1b3d98f513cfc5094be6465a48d66717d8b409787c6c7a8d114")
_Q2 = "application/json;Q=2"
#: Two members, one with a `q` Spring cannot read as it sorts them
_SORT_FAILS = "application/json;Q=abc, text/plain"
#: Headers of more than 31 members, where Java's `List.sort` merges runs (``backlot.java_timsort``):
#: two that Confluence's Spring services sort without reading their `Q=abc`, one whose comparisons
#: break the sort's contract, one whose `Q=abc` they read, and one with no `Q` whose comparisons
#: break the contract because `application/*+json` sorts as a wildcard subtype, each picked by
#: running Spring's own sort in a JVM
_SORTED_33 = ", ".join(
    (
        "application/xml;q=0.9",
        "application/json",
        "application/xml;q=0",
        "application/xml;q=0",
        "text/plain;q=0.9",
        "application/json;q=0",
        "text/*",
        "application/json;q=0.5",
        "text/*;q=0.1",
        "application/xml;q=0",
        "image/png;q=0.1",
        "*/*;q=0.5",
        "application/xml;q=0.5",
        "*/*;q=0",
        "application/xml;q=0",
        "application/*;q=0.9",
        "text/*;q=0.9",
        "application/*;q=0.1",
        "text/*;q=1",
        "*/*",
        "image/png;q=0",
        "*/*;q=0.9",
        "application/xml;q=0",
        "application/*;Q=abc",
        "text/plain;q=0.1",
        "text/*;q=0.5",
        "*/*;q=0",
        "application/xml;q=0.9",
        "text/plain;q=1",
        "text/*;q=0.9",
        "text/html",
        "application/xml;q=1",
        "application/json;q=0.9",
    )
)
_SORTED_34 = ", ".join(
    (
        "text/*;q=0.9",
        "text/html;q=0",
        "application/*;q=0.1",
        "text/*;q=1",
        "image/png;q=0.9",
        "application/json;q=0.1",
        "*/*;q=0.1",
        "application/xml;q=0.1",
        "text/*;q=1",
        "text/*;q=0.5",
        "application/xml;q=0.9",
        "application/xml;q=0",
        "text/plain;q=1",
        "application/*;q=1",
        "text/plain;q=0",
        "image/png;q=0.9",
        "text/html;q=0.1",
        "application/xml;q=0",
        "image/png;q=0.9",
        "text/html;q=1",
        "*/*;q=0.5",
        "application/json;q=0.5",
        "*/*",
        "application/xml",
        "*/*;q=0.9",
        "text/html;q=0.1",
        "image/png;q=0.1",
        "application/*;q=1",
        "image/png;q=0.5",
        "text/plain;q=0.9",
        "application/*;q=0.5",
        "application/xml;q=0.5",
        "application/*;Q=abc",
        "image/png;q=1",
    )
)
_BREAKS_THE_SORT_33 = ", ".join(
    (
        "application/xml;q=0.5",
        "text/plain",
        "image/png;q=0.9",
        "text/*;q=0",
        "application/xml;q=1",
        "text/plain;q=0",
        "application/json;q=0.1",
        "text/plain;q=0.1",
        "text/html;q=1",
        "text/*;q=0",
        "application/json;q=0",
        "image/png;q=1",
        "image/png;q=0",
        "image/png;q=1",
        "application/json;q=0.9",
        "application/json;q=0.1",
        "application/json;q=0.9",
        "*/*;Q=abc",
        "application/json;q=0",
        "text/plain;q=1",
        "application/*;q=1",
        "text/*;q=0.1",
        "text/plain;q=0",
        "text/*;q=0",
        "image/png;q=0",
        "application/*;q=1",
        "application/*;q=0.1",
        "application/*",
        "application/json",
        "application/xml;q=0.1",
        "text/*",
        "text/*;q=0.5",
        "text/plain;q=1",
    )
)
_READS_THE_Q_33 = ", ".join(
    (
        "application/*;q=0.9",
        "application/json;Q=abc",
        "*/*;q=1",
        "text/*;q=0",
        "image/png;q=0",
        "text/plain;q=0.9",
        "text/plain;q=0.9",
        "text/*;q=1",
        "image/png;q=1",
        "text/*;q=0.1",
        "text/html;q=1",
        "image/png;q=0.9",
        "*/*;q=0",
        "*/*;q=1",
        "application/json;q=0.5",
        "text/html;q=0.9",
        "application/xml",
        "text/*;q=0.1",
        "application/xml;q=1",
        "text/html;q=0.1",
        "application/xml;q=0.5",
        "text/plain",
        "text/*;q=0.1",
        "application/json;q=0.9",
        "application/*;q=0.1",
        "text/*;q=0.9",
        "application/*;q=0.9",
        "text/plain;q=0.1",
        "application/json;q=0.1",
        "*/*;q=0",
        "application/*;q=0.1",
        "application/json;q=0.5",
        "application/*;q=0.5",
    )
)
_WILD_SUFFIX_32 = ", ".join(
    (
        "text/plain;q=0",
        "application/json",
        "application/xml;q=0.5",
        "text/plain;q=0.9",
        "application/json;q=0.5",
        "application/json",
        "application/*+json",
        "text/plain;q=0",
        "application/*+json",
        "application/xml;q=0.9",
        "application/*+json",
        "application/*+json",
        "application/json;q=0.9",
        "application/*;q=0",
        "text/plain",
        "application/json;q=0",
        "application/*+json;q=0.5",
        "application/*+json;q=0.5",
        "application/xml",
        "application/*+json;q=0",
        "application/xml",
        "*/*;q=0.9",
        "application/json",
        "application/*+json;q=0.5",
        "text/plain;q=0",
        "text/plain",
        "application/json;q=0",
        "text/plain",
        "application/*;q=0",
        "text/plain;q=0",
        "application/*+json",
        "text/plain",
    )
)


def _MEMBERS(count: int) -> str:
    """An `Accept` of ``count`` members, the last `application/json`."""
    return ", ".join([*(f"a/b{i}" for i in range(count - 1)), "application/json"])


_OOPS_MEDIA = "text/html;charset=utf-8"
_LABELS = "/atlassian/wiki/rest/api/content/{content}/label"


def _send_as_latin1(client, request):
    """``request``, built by the TestClient with its default headers, sent with each header value's
    bytes as they are, which :func:`tests._helpers.sent_as` says why the TestClient does not."""
    if all(value.isascii() for value in request.headers.values()):
        return client.send(request)

    async def send():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport) as raw:
            again = raw.build_request(
                request.method,
                str(request.url),
                headers=request.headers.raw,
                content=request.read(),
            )
            return await raw.send(again)

    return asyncio.run(send())


def _out_of_bounds(code: int) -> bytes:
    """The 500 a Confluence JAX-RS service answers an `Accept` it fails on, naming the ``code`` of
    the character it fails on."""
    message = f"java.lang.ArrayIndexOutOfBoundsException: Index {code} out of bounds for length 128"
    return f'{{"statusCode":500,"message":"{message}"}}'.encode()


_ACCEPT_ROWS = [
    # (method, path, credential, Accept, (content-type, body) sent, status, content-type answered,
    # body: bytes, a shape below, or None to leave it unread, and headers: a value, `_PRESENT`, or
    # None for absent)
    #
    # -- Jira: a served route, the 406 and the values that pass it
    (
        "GET",
        _INFO,
        "none",
        _HTML,
        None,
        406,
        _PROBLEM,
        b'{"type":"about:blank","title":"Not Acceptable","status":406,"detail":"Acceptable '
        b'representations: [application/json].","instance":"/rest/api/3/serverInfo"}',
        {"accept": "application/json", "x-ratelimit-limit": None},
    ),
    ("GET", _INFO, "none", _JSON, None, 200, _JIRA_JSON, None, {"accept": None}),
    ("GET", _INFO, "none", "TEXT/HTML", None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", "text/xml", None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", "application/problem+json", None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", "text/*", None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", "image/*", None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", "application/*", None, 200, _JIRA_JSON, None, {}),
    ("GET", "/atlassian/rest/api/2/serverInfo", "none", _HTML, None, 406, _PROBLEM, "problem", {}),
    ("GET", _INFO, "none", None, None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "*", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "*/*;q=0", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "application/*+json", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "application/json;q=0, text/html", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", _BROWSER, None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", _UNREAD_BESIDE_JSON, None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", 'application/json;q="0.5"', None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "application/json;q=0.5f", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "application/json;q=0.5;q=2", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=u8", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=undefined", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;Charset=bogus", None, 406, _EMPTY_HTML, b"", {}),
    # `foo` and `*.*`: the 406 with no body and its `Accept` kept
    (
        "GET",
        _INFO,
        "none",
        "foo",
        None,
        406,
        errors_atlassian.HTML_MEDIA_TYPE,
        b"",
        {"accept": "application/json"},
    ),
    ("GET", _INFO, "none", "*.*", None, 406, errors_atlassian.HTML_MEDIA_TYPE, b"", {}),
    # a caller whose credential resolves gets its account id and no quota on the 406
    ("GET", _INFO, "admin", _HTML, None, 406, _PROBLEM, "problem")
    + ({"x-aaccountid": _PRESENT, "x-ratelimit-limit": None},),
    ("GET", _INFO, "admin", _JSON, None, 200, _JIRA_JSON, None, {"x-ratelimit-limit": _PRESENT}),
    ("HEAD", _INFO, "none", _HTML, None, 406, _PROBLEM, b"", {"content-length": None}),
    # -- Jira: what comes before the 406, and what comes after it
    ("GET", _INFO, "unreadable-bearer", _HTML, None, 403, _JSON, None, {}),
    ("DELETE", _INFO, "none", _HTML, None, 405, _PROBLEM, None, {"allow": "GET"}),
    ("DELETE", _INFO, "none", "foo", None, 405, errors_atlassian.HTML_MEDIA_TYPE, b"", {}),
    ("POST", _SEARCH, "admin", _HTML, ("text/plain", b"x"), 415, _PROBLEM, None, {}),
    (
        "POST",
        _SEARCH,
        "admin",
        "foo",
        ("text/plain", b"x"),
        415,
        "text/html;charset=UTF-8",
        b"",
        {},
    ),
    ("POST", _SEARCH, "admin", _HTML, (_JSON, b""), 406, _PROBLEM, "problem", {}),
    ("POST", _SEARCH, "admin", _JSON, (_JSON, b""), 400, _JIRA_JSON, None, {}),
    ("GET", _ISSUE_NOPE, "admin", _HTML, None, 406, _PROBLEM, "problem", {}),
    ("GET", _ISSUE_NOPE, "admin", _JSON, None, 404, _JIRA_JSON, None, {}),
    ("GET", "/atlassian/rest/api/3/issue/NOPE-1/comment?startAt=x", "none", _HTML, None, 406)
    + (_PROBLEM, None, {}),
    ("GET", "/atlassian/rest/api/3/issue/NOPE-1/comment?startAt=x", "none", _JSON, None, 400)
    + (_PROBLEM, None, {}),
    ("GET", "/atlassian/rest/api/3/nopesuchroute", "none", _HTML, None, 404, _PROBLEM, None, {}),
    ("GET", "/atlassian/rest/api/3/nopesuchroute", "none", "foo", None, 404)
    + (errors_atlassian.HTML_MEDIA_TYPE, b"", {}),
    # -- Jira: a bracket in the path turns the 405, the 415 and the 406 into Tomcat's pages, under
    # an `Accept` that empties the RFC 7807 one too (``errors.atlassian._JIRA_BRACKET``)
    ("POST", _ISSUE_NOPE, "none", _JSON, None, 405, _PROBLEM, None)
    + ({"allow": "GET, PUT, DELETE", "content-language": None},),
    ("POST", _ISSUE_BRACKET, "none", _JSON, None, 405, _TOMCAT, "page")
    + ({"allow": "GET, PUT, DELETE", "content-language": "en"},),
    ("POST", _ISSUE_BRACKET, "none", "foo", None, 405, _TOMCAT, "page", {}),
    ("POST", _ISSUE_BRACKET, "none", None, None, 405, _TOMCAT, "page", {}),
    ("DELETE", f"{_ISSUE_BRACKET}/comment", "admin", "*/*", None, 405, _TOMCAT, "page")
    + ({"allow": "GET, POST"},),
    ("POST", f"{_ISSUE_NOPE}/comment", "none", _JSON, ("text/plain", b"x"), 415, _PROBLEM, None)
    + ({"accept": "application/json", "content-language": None},),
    ("POST", f"{_ISSUE_BRACKET}/comment", "none", _JSON, ("text/plain", b"x"), 415, _TOMCAT)
    + ("page", {"accept": "application/json", "content-language": "en"}),
    ("POST", f"{_ISSUE_BRACKET}/comment", "none", "foo", ("text/plain", b"x"), 415, _TOMCAT)
    + ("page", {}),
    ("POST", f"{_ISSUE_BRACKET}/comment", "none", _JSON, (_JSON, b"{}"), 404, _JIRA_JSON, None, {}),
    ("GET", _ISSUE_BRACKET, "none", _HTML, None, 406, _TOMCAT, "page")
    + ({"accept": "application/json", "content-language": "en"},),
    ("GET", _ISSUE_BRACKET, "none", "foo", None, 406, _TOMCAT, "page", {}),
    # the key spelled with `]`, in lower case and bare, and under `/rest/api/2`
    ("POST", "/atlassian/rest/api/3/issue/A%5DB", "none", _JSON, None, 405, _TOMCAT, "page", {}),
    ("POST", "/atlassian/rest/api/3/issue/A%5bB", "none", _JSON, None, 405, _TOMCAT, "page", {}),
    ("POST", "/atlassian/rest/api/3/issue/A[B", "none", _JSON, None, 405, _TOMCAT, "page", {}),
    ("GET", "/atlassian/rest/api/3/issue/A]B", "none", _HTML, None, 406, _TOMCAT, "page", {}),
    ("POST", "/atlassian/rest/api/2/issue/A%5BB", "none", _JSON, None, 405, _TOMCAT, "page", {}),
    # -- Jira: a published operation with no route of its own (``_published_answer``)
    ("GET", "/atlassian/rest/api/3/myself", "none", _HTML, None, 406, _PROBLEM, "problem")
    + ({"www-authenticate": None},),
    ("GET", "/atlassian/rest/api/3/myself", "none", _JSON, None, 401)
    + ("application/json;charset=UTF-8", None, {"www-authenticate": _PRESENT}),
    ("PUT", _ISSUE_NOPE, "none", _HTML, (_JSON, b"{}"), 406, _PROBLEM, "problem", {}),
    ("PUT", _ISSUE_NOPE, "none", _JSON, (_JSON, b"{}"), 404, _JIRA_JSON, None, {}),
    ("PUT", _ISSUE_NOPE, "none", _HTML, None, 415, _PROBLEM, None, {"accept": "application/json"}),
    ("POST", "/atlassian/rest/api/3/issue", "none", _HTML, ("text/plain", b"x"), 415, _PROBLEM)
    + (None, {}),
    ("POST", "/atlassian/rest/api/3/issue", "none", _HTML, None, 406, _PROBLEM, "problem", {}),
    ("GET", "/atlassian/rest/api/3/mypreferences", "none", "text/plain", None, 401)
    + ("text/plain;charset=UTF-8", None, {}),
    ("GET", "/atlassian/rest/api/3/mypreferences", "none", _HTML, None, 406, _PROBLEM)
    + ("problem, text/plain", {"accept": "application/json, text/plain"}),
    ("GET", "/atlassian/rest/api/2/mypreferences", "none", _HTML, None, 406, _PROBLEM)
    + ("problem, text/plain", {}),
    ("GET", "/atlassian/rest/api/3/license/approximateLicenseCount", "none", _HTML, None, 401)
    + ("text/html;charset=UTF-8", None, {}),
    ("GET", "/atlassian/rest/api/3/invalid-jqls-access-log", "none", _HTML, None, 401)
    + ("text/html;charset=UTF-8", None, {"www-authenticate": _PRESENT}),
    ("GET", "/atlassian/rest/api/2/invalid-jqls-access-log", "none", _HTML, None, 401)
    + ("text/html;charset=UTF-8", None, {"www-authenticate": _PRESENT}),
    ("OPTIONS", _INFO, "none", _HTML, None, 401, "text/html;charset=UTF-8", None, {}),
    # -- Confluence: a Spring route's 406 in each of its shapes, and the values that pass it
    ("GET", _SPACES, "none", _HTML, None, 406, _TOMCAT, "page", {"content-language": "en"}),
    ("GET", _SPACES, "none", "application/problem+json", None, 406)
    + ("application/problem+json", "errors", {}),
    ("GET", _SPACES, "none", "application/hal+json", None, 406)
    + ("application/hal+json", "errors", {}),
    ("GET", _SPACES, "none", "foo", None, 406, None, b"", {}),
    ("GET", _SPACES, "none", _UNREAD_BESIDE_JSON, None, 406, None, b"", {}),
    ("GET", _SPACES, "none", "application/*+json", None, 403, _JSON, None, {}),
    ("GET", _SPACES, "none", None, None, 403, _JSON, None, {}),
    # Tomcat's 401 page for a Basic value it cannot read is answered on a served route too, under
    # any `Accept`, ahead of the route's checks — the permission read's 405 included
    ("GET", _SPACES, "unparseable-basic", _HTML, None, 401, _TOMCAT, "page")
    + (
        {
            "deprecation": None,
            "warning": None,
            "content-language": "en",
            "www-authenticate": 'OAuth realm="http%3A%2F%2Ftestserver%2Fwiki"',
        },
    ),
    ("GET", f"{_SPACES}/{{space}}/permission", "unparseable-basic", _HTML, None, 401, _TOMCAT)
    + ("page", {"content-language": "en", "www-authenticate": _PRESENT}),
    # -- Confluence: a Basic value Tomcat cannot read is its 401 page where no operation answers,
    # under any `Accept`, and the gateway's `PATCH` 405 comes ahead of it
    (
        "GET",
        "/atlassian/wiki/rest/api/nosuch",
        "unparseable-basic",
        _HTML,
        None,
        401,
        _TOMCAT,
        "page",
    )
    + (
        {
            "content-language": "en",
            "www-authenticate": 'OAuth realm="http%3A%2F%2Ftestserver%2Fwiki"',
        },
    ),
    ("OPTIONS", _SPACES, "unparseable-basic", _HTML, None, 401, _TOMCAT, "page")
    + ({"content-language": "en", "www-authenticate": _PRESENT},),
    ("OPTIONS", _SPACES, "unparseable-basic", _JSON, None, 401, _TOMCAT, "page")
    + ({"content-language": "en", "www-authenticate": _PRESENT},),
    ("GET", "/atlassian/wiki/api/v2/spaces", "unparseable-basic", None, None, 401, _TOMCAT)
    + ("page", {"content-language": "en", "www-authenticate": _PRESENT}),
    ("PATCH", "/atlassian/wiki/rest/api/nosuch", "unparseable-basic", None, None, 405)
    + ("text/html", None, {"www-authenticate": None}),
    ("GET", f"{_SPACES}?limit=x", "admin", _HTML, None, 406, _TOMCAT, "page", {}),
    ("GET", f"{_SPACES}?limit=x", "admin", _JSON, None, 400, _JSON, None, {}),
    ("GET", f"{_LABELS}?prefix=bogus", "admin", _HTML, None, 406, _TOMCAT, "page", {}),
    ("GET", f"{_LABELS}?prefix=bogus", "admin", _JSON, None, 400, _JSON, None, {}),
    ("GET", f"{_SPACES}/NOPESUCH", "admin", _HTML, None, 406, _TOMCAT, "page")
    + ({"deprecation": None},),
    *(
        ("GET", _SPACES, "admin", accept, None, 200, _JSON, None, {})
        for accept in (
            'application/json;q="0.5"',
            "application/json;q=2;q=0.5",
            "application/json;Charset=bogus",
            "application/json;charset=UTF-8;Charset=bogus",
        )
    ),
    *(
        ("GET", _SPACES, "admin", accept, None, 406, None, b"", {})
        for accept in (
            "application/json;q=0.5;q=2",
            "application/json;charset=bogus;Charset=UTF-8",
            "application/json;charset=u8",
            "application/json;charset=undefined",
        )
    ),
    ("GET", f"{_SPACES}/NOPESUCH", "admin", _JSON, None, 404, _JSON, None)
    + ({"deprecation": _PRESENT},),
    ("HEAD", _SPACES, "none", _HTML, None, 406, _TOMCAT, b"", {"content-length": "441"}),
    # -- Confluence: a JAX-RS service's 406, and the ones the catch-all answers
    ("GET", _CQL, "none", _HTML, None, 406, None, b"", {"expires": None}),
    ("GET", _CQL, "none", _UNREAD_BESIDE_JSON, None, 403, _JSON, None, {"expires": _PRESENT}),
    ("GET", "/atlassian/wiki/rest/api/audit", "none", _HTML, None, 406, None, b"", {}),
    ("GET", "/atlassian/wiki/rest/api/audit", "none", _JSON, None, 403, _JSON, None, {}),
    ("GET", "/atlassian/wiki/rest/api/contentbody/convert/async/1", "none", _HTML, None, 406)
    + (None, b"", {}),
    ("GET", "/atlassian/wiki/rest/api/content/1/history", "none", _HTML, None, 406, _TOMCAT)
    + ("page", {}),
    ("PUT", "/atlassian/wiki/rest/api/content/1", "none", _HTML, (_JSON, b"{}"), 406, _TOMCAT)
    + ("page", {}),
    ("PUT", "/atlassian/wiki/rest/api/content/1", "none", _JSON, (_JSON, b"{}"), 403, _JSON)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, {}),
    ("POST", "/atlassian/wiki/rest/api/content", "none", _JSON, ("text/plain", b"x"), 403, _JSON)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, {}),
    ("DELETE", "/atlassian/wiki/rest/api/content/1", "none", _JSON, None, 403, _JSON)
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, {}),
    # the one operation whose anonymous refusal takes the shape `Accept` asks for in its place
    ("GET", _LABEL, "none", _HTML, None, 403, _TOMCAT, "page", {}),
    (
        "GET",
        _LABEL,
        "none",
        _JSON,
        None,
        403,
        _JSON,
        errors_atlassian.CONFLUENCE_FORBIDDEN_BODY,
        {},
    ),
    ("GET", _LABEL, "none", "application/problem+json", None, 403, "application/problem+json")
    + (errors_atlassian.CONFLUENCE_FORBIDDEN_BODY, {}),
    ("GET", _LABEL, "none", "foo", None, 403, None, b"", {}),
    # -- Confluence: a 405 and a 415 in the shape `Accept` asks for
    ("DELETE", _SPACES, "none", _HTML, None, 405, _TOMCAT, "page", {"allow": "GET, POST"}),
    ("DELETE", _SPACES, "none", _JSON, None, 405, _JSON, None, {"allow": None}),
    ("DELETE", _SPACES, "none", "application/problem+json", None, 405)
    + ("application/problem+json", None, {"allow": None}),
    ("DELETE", _SPACES, "none", "foo", None, 405, None, b"", {"allow": None}),
    ("GET", f"{_SPACES}/{{space}}/permission", "admin", _HTML, None, 405, _TOMCAT, "page")
    + ({"allow": "POST"},),
    # each route's `Allow` on the page (``errors.atlassian._CONFLUENCE_ALLOW``)
    ("POST", f"{_SPACES}/{{space}}", "none", _HTML, None, 405, _TOMCAT, "page")
    + ({"allow": "PUT, DELETE, GET"},),
    ("DELETE", "/atlassian/wiki/rest/api/content", "none", _HTML, None, 405, _TOMCAT, "page")
    + ({"allow": "GET, POST"},),
    ("POST", "/atlassian/wiki/rest/api/content/1", "none", _HTML, None, 405, _TOMCAT, "page")
    + ({"allow": "DELETE, GET, PUT"},),
    ("PUT", "/atlassian/wiki/rest/api/content/1/child/page", "none", _HTML, None, 405, _TOMCAT)
    + ("page", {"allow": "GET"}),
    ("PUT", "/atlassian/wiki/rest/api/content/1/child/comment", "none", _HTML, None, 405, _TOMCAT)
    + ("page", {"allow": "GET"}),
    ("DELETE", _ATTACH, "none", _HTML, None, 405, _TOMCAT, "page", {"allow": "GET, POST, PUT"}),
    ("PUT", "/atlassian/wiki/rest/api/content/1/label", "none", _HTML, None, 405, _TOMCAT, "page")
    + ({"allow": "GET, POST, DELETE"},),
    ("POST", "/atlassian/wiki/rest/api/content/1/restriction/byOperation", "none", _HTML, None)
    + (405, _TOMCAT, "page", {"allow": "GET"}),
    ("POST", _ATTACH, "none", _HTML, ("text/plain", b"x"), 415, _TOMCAT, "page")
    + ({"accept": "multipart/form-data"},),
    ("POST", _ATTACH, "none", _JSON, ("text/plain", b"x"), 415, _JSON, None, {"accept": None}),
    ("POST", _ATTACH, "none", "application/hal+json", ("text/plain", b"x"), 415)
    + ("application/hal+json", None, {"accept": None}),
    ("POST", _ATTACH, "none", "foo", ("text/plain", b"x"), 415, None, b"", {"accept": None}),
    # `search`'s own 405, which no Accept changes
    ("POST", "/atlassian/wiki/rest/api/search", "none", _JSON, None, 405, None, b"")
    + ({"allow": "HEAD,GET,OPTIONS"},),
    ("POST", "/atlassian/wiki/rest/api/search", "none", _HTML, None, 405, None, b"")
    + ({"allow": "HEAD,GET,OPTIONS"},),
    # -- a member Jira or a Spring service cannot read (``errors.atlassian.accepts``)
    ("GET", _INFO, "none", "foo, application/json", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "foo, application/json;Q=2", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json, foo", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json,*.*", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "*/json", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;q=2", None, 406, _EMPTY_HTML, b"", {}),
    *(
        ("GET", _INFO, "admin", accept, None, 406, _EMPTY_HTML, b"", {})
        for accept in (
            "application/json;q=0x1p1024",
            "text/csv;q=0x1p1024",
            "application/json, text/plain;q=0x1p1024",
        )
    ),
    ("GET", _INFO, "none", "application/json;q=1e0", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "application/json;q=\"0.5'", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;q=10.51", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=bogus", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=base64", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json,,", None, 200, _JIRA_JSON, None, {}),
    ("GET", "/atlassian/rest/api/3/issue/{issue[key]}", "admin", "application/json;q=2", None, 406)
    + (_EMPTY_HTML, b"", {}),
    (
        "GET",
        "/atlassian/rest/api/3/issue/{issue[key]}",
        "admin",
        _JSON,
        None,
        200,
        _JIRA_JSON,
        None,
        {},
    ),
    ("GET", "/atlassian/rest/api/3/myself", "none", "application/json;charset=base64", None, 406)
    + (_EMPTY_HTML, b"", {}),
    ("GET", _SPACES, "none", "foo, application/json", None, 406, None, b"", {}),
    ("GET", _INFO, "none", "\xa0application/json", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;x@y=1", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;=1", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json,*.*;q=0.9\xa0", None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=utf-8;Charset=bogus", None, 406)
    + (_EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", "application/json;charset=ISO_8859-1:1987", None, 406, _EMPTY_HTML, b"")
    + ({},),
    ("GET", _SPACES, "none", "application/json;q=2", None, 406, None, b"", {}),
    ("GET", _SPACES, "admin", "\xa0application/json", None, 406, None, b"", {}),
    ("GET", _SPACES, "admin", "application/json;x@y=1", None, 406, None, b"", {}),
    ("GET", _SPACES, "admin", "application/json;=1", None, 406, None, b"", {}),
    ("GET", _SPACES, "admin", "application/json;x=a@b", None, 406, None, b"", {}),
    ("GET", _SPACES, "admin", "text/plain;charset=ISO_8859-1:1987, application/json", None, 200)
    + (_JSON, None, {}),
    ("GET", _SPACES, "admin", "application/json;charset=bogus;Charset=utf-8", None, 406, None, b"")
    + ({},),
    ("GET", _SPACES, "admin", 'text/plain;q="abc";Q=0.5, application/json', None, 200, _JSON, None)
    + ({},),
    ("GET", _SPACES, "none", "*/json", None, 406, None, b"", {}),
    ("GET", _SPACES, "none", "application/json,,", None, 403, _JSON, None, {}),
    (
        "GET",
        "/atlassian/wiki/rest/api/content/{content}",
        "admin",
        "application/json;charset=utf-7",
        None,
        406,
        None,
        b"",
        {},
    ),
    ("GET", "/atlassian/wiki/rest/api/content/{content}", "admin", _JSON, None, 200, _JSON, None)
    + ({},),
    # -- Confluence's JAX-RS services read it their own way (``errors.atlassian._jaxrs_accept``)
    ("GET", _CQL, "admin", "application/*+json", None, 406, None, b"", {}),
    ("GET", _CQL, "admin", "*/json", None, 200, _JSON, None, {}),
    # no `Accept` and an empty one admit JSON there as anywhere
    ("GET", _CQL, "admin", None, None, 200, _JSON, None, {}),
    ("GET", _CQL, "admin", "", None, 200, _JSON, None, {}),
    ("GET", _CQL, "none", "", None, 403, _JSON, None, {}),
    ("GET", _CQL, "none", "*/*+json", None, 403, _JSON, None, {}),
    ("GET", _CQL, "none", "foo, application/json", None, 403, _JSON, None, {}),
    ("GET", _CQL, "none", "foo, *.*", None, 406, None, b"", {}),
    ("GET", _CQL, "admin", 'application/json;x="a,b", text/plain', None, 200, _JSON, None, {}),
    ("GET", _CQL, "admin", 'application/json;x="\xa0"', None, 200, _JSON, None, {}),
    # a character past ASCII outside a quoted string (``errors.atlassian.jaxrs_out_of_bounds``),
    # the code of the one Jersey fails on
    *(
        (method, path, credential, accept, sent, 500, _JSON, _out_of_bounds(code), {})
        for method, path, credential, accept, sent, code in (
            ("GET", _CQL, "admin", "\xa0application/json", None, 160),
            ("GET", _CQL, "none", "\xa0application/json", None, 160),
            ("GET", _CQL, "admin", "application/json;foo\xa0", None, 160),
            ("GET", _CQL, "admin", "foo, \xa0", None, 160),
            ("GET", _CQL, "admin", "\x80application/json", None, 128),
            ("GET", _CQL, "admin", "application/json, \x85\xa0", None, 133),
            ("GET", _CQL, "admin", "foo;\xa0", None, 160),
            ("GET", _CQL, "admin", "*\xa0", None, 160),
            ("GET", _CQL, "admin", "\xa0*", None, 160),
            ("GET", _CQL, "admin", "*;\xa0", None, 160),
            ("GET", _CQL, "admin", "\xa0, application/json", None, 160),
            ("GET", _CQL, "admin", 'application/json;x="\xa0", \x85', None, 133),
            ("GET", _CQL, "admin", 'application/json;x="\\"\xa0", \x85', None, 133),
            ("GET", _CQL, "admin", 'application/json;x="a"\xa0', None, 160),
            (
                "OPTIONS",
                "/atlassian/wiki/rest/api/search",
                "admin",
                "\xa0application/json",
                None,
                160,
            ),
            ("GET", "/atlassian/wiki/rest/api/audit", "none", "\xa0application/json", None, 160),
            ("POST", "/atlassian/wiki/rest/api/template", "none", "\xa0application/json")
            + (("text/plain", b"x"), 160),
        )
    ),
    *(
        ("GET", _CQL, "admin", accept, None, 400, "text/plain", b"", {})
        for accept in (
            "application/json;foo, \xa0",
            "application/json;q=2, \xa0",
            "ap@p\xa0lication/json",
            "ap@p\xa0, \xa0",
            "foo@\xa0",
            "foo;@\xa0",
            "application/json, ,\xa0",
            'application/json;x="\xa0", application/json;foo',
            'application/json;x="\\"\xa0", application/json;foo',
        )
    ),
    ("GET", _CQL, "admin", 'application/json;x="a\\",b", text/plain', None, 200, _JSON, None, {}),
    ("GET", f"{_SPACES}/MFS/nope", "none", "\xa0application/json", None, 404)
    + (errors_atlassian.HTML_MEDIA_TYPE, errors_atlassian.HTML_NOT_FOUND.encode(), {}),
    ("GET", "/atlassian/wiki/rest/api/nopesuchroute", "none", "\xa0application/json", None, 500)
    + (None, b"", {"cache-control": None}),
    ("GET", "/atlassian/wiki/rest/api/nopesuchroute", "none", None, None, 404, "application/xml")
    + (None, {}),
    # Jersey under a header it cannot parse: the 404's 500, and a write's 400 ahead of its 415
    # (``backlot.routers.atlassian._confluence_not_found``, ``_published_answer``)
    *(
        ("GET", "/atlassian/wiki/rest/api/nopesuchroute", "none", accept, None, 500, None, b"")
        + ({"cache-control": None},)
        for accept in (
            "application/json;q=2",
            "application/json,,text/html",
            "application/json;foo",
        )
    ),
    ("GET", "/atlassian/wiki/rest/api/nope/deeper", "admin", "application/json;q=2", None, 500)
    + (None, b"", {}),
    ("POST", "/atlassian/wiki/rest/api/template", "none", "application/json;q=2")
    + (("text/plain", b"x"), 400, "text/plain", b"", {}),
    ("POST", "/atlassian/wiki/rest/api/content/archive", "none", "application/json;q=2")
    + (("text/plain", b"x"), 400, "text/plain", b"", {}),
    ("POST", "/atlassian/wiki/rest/api/template", "none", "application/json;q=2", ("foo", b"x"))
    + (400, _TOMCAT, "page", {}),
    # an operation that answers in other types than JSON (``_CONFLUENCE_PRODUCES``)
    ("GET", "/atlassian/wiki/rest/api/audit/export", "none", _JSON, None, 406, None, b"", {}),
    ("GET", "/atlassian/wiki/rest/api/audit/export", "none", "application/octet-stream", None)
    + (406, None, b"", {}),
    *(
        ("GET", "/atlassian/wiki/rest/api/audit/export", "none", accept, None, 403, _JSON)
        + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY, {})
        for accept in ("application/zip", "text/csv", "*/*")
    ),
    ("GET", _CQL, "admin", "application/json;charset=utf-7", None, 200, _JSON, None, {}),
    ("GET", _CQL, "none", "application/json,", None, 403, _JSON, None, {}),
    ("GET", _CQL, "none", "*;q=0.5", None, 403, _JSON, None, {}),
    ("GET", _CQL, "none", "application/json;q=.5", None, 403, _JSON, None, {}),
    (
        "GET",
        _CQL,
        "none",
        "application/json,,",
        None,
        400,
        "text/plain",
        b"",
    )
    + ({"expires": None},),
    (
        "GET",
        _CQL,
        "admin",
        ",application/json",
        None,
        400,
        "text/plain",
        b"",
    )
    + ({"cache-control": None},),
    *(
        ("GET", path, credential, accept, None, 400, "text/plain", b"", {"content-length": "0"})
        for path in (
            _CQL,
            "/atlassian/wiki/rest/api/audit",
            "/atlassian/wiki/rest/api/settings/lookandfeel",
            "/atlassian/wiki/rest/api/longtask",
        )
        for credential in ("admin", "none")
        for accept in ("application/json;q=2", "application/json; q", "/")
    ),
    *(
        ("GET", _CQL, "admin", accept, None, 400, "text/plain", b"", {})
        for accept in (
            "application/json;foo",
            "application/json;q= 0.5",
            "application/json;q=0.5;q=2",
            "application/json;Q=2",
            "application/json;q=1.0000",
            "application/json;q=1.5",
            "application/json;q=1.01",
            "application/json;q=0.5f",
            "foo;x, application/json",
        )
    ),
    *(
        ("GET", _CQL, "admin", accept, None, 200, _JSON, None, {})
        for accept in (
            'application/json;q="0.5"',
            "application/json;q=2;q=0.5",
            "application/json; q=0.5",
        )
    ),
    ("DELETE", "/atlassian/wiki/rest/api/template/1", "none", '"0.5"', None, 400, "text/plain")
    + (b"", {}),
    ("HEAD", _CQL, "none", _HTML, None, 406, None, b"", {"content-length": None}),
    (
        "GET",
        "/atlassian/wiki/rest/api/audit",
        "none",
        "application/*+json",
        None,
        406,
        None,
        b"",
        {},
    ),
    ("GET", "/atlassian/wiki/rest/api/audit", "none", "*/json", None, 403, _JSON, None, {}),
    # a JAX-RS write: its 415 before the 406, its 406 with no body, and the refusal past both
    ("POST", "/atlassian/wiki/rest/api/template", "none", _HTML, ("text/plain", b"x"), 415, None)
    + (b"", {}),
    (
        "POST",
        "/atlassian/wiki/rest/api/template",
        "none",
        _HTML,
        (_JSON, b"{}"),
        406,
        None,
        b"",
        {},
    ),
    ("POST", "/atlassian/wiki/rest/api/template", "none", _JSON, (_JSON, b"{}"), 403, _JSON)
    + (errors_atlassian.CONFLUENCE_NOT_PERMITTED_BODY, {}),
    # `space/{key}/label`'s writes answer as its GET does
    ("POST", _LABEL, "none", _HTML, (_JSON, b"{}"), 403, _TOMCAT, "page", {}),
    ("DELETE", _LABEL, "none", _HTML, None, 403, _TOMCAT, "page", {}),
    # -- a Jira write that checks no `Accept` (its entry's ``accept``), beside one that does
    ("DELETE", "/atlassian/rest/api/3/projectCategory/1", "none", _HTML, None, 401, _EMPTY_HTML)
    + (None, {}),
    ("PUT", "/atlassian/rest/api/3/plans/plan/1", "none", _HTML)
    + (("application/json-patch+json", b"{}"), 401, _EMPTY_HTML, None, {}),
    (
        "DELETE",
        "/atlassian/rest/api/3/screens/1",
        "none",
        _HTML,
        None,
        406,
        _PROBLEM,
        "problem",
        {},
    ),
    # a write whose 406 names more than JSON (its entry's ``produces``)
    ("PUT", "/atlassian/rest/api/3/mypreferences", "none", _HTML, (_JSON, b"{}"), 406, _PROBLEM)
    + ("problem, text/plain", {"accept": "application/json, text/plain"}),
    ("DELETE", "/atlassian/rest/api/3/filter/1/columns", "none", _HTML, None, 406, _PROBLEM, None)
    + ({"accept": _COLUMNS_PRODUCE},),
    ("DELETE", "/atlassian/rest/api/2/filter/1/columns", "none", _HTML, None, 406, _PROBLEM, None)
    + ({"accept": _COLUMNS_PRODUCE},),
    # -- a `q` named in another case that Spring cannot read
    # (``backlot.routers.atlassian.spring_write_failure``), on Jira
    *(
        ("GET", path, credential, accept, None, 500, _OOPS_MEDIA, "oops", {})
        for path, credential, accept in (
            (_INFO, "none", _Q2),
            (_INFO, "none", "application/json;Q=abc"),
            (_INFO, "none", "*/*;Q=2"),
            (_INFO, "none", "application/*;Q=2"),
            (_INFO, "none", "application/*+json;Q=2"),
            (_INFO, "none", "application/json;q=0.5;Q=2"),
            (_INFO, "admin", "application/json;q=0.5;Q=2;q=0.5"),
            ("/atlassian/rest/api/3/issue/{issue[key]}/comment?orderBy=bogus", "admin", _Q2),
            ("/atlassian/rest/api/3/search/jql?jql=project%3D{project}", "admin", _Q2),
        )
    ),
    ("GET", "/atlassian/rest/api/3/myself", "none", _Q2, None, 500, _OOPS_MEDIA, "oops")
    + ({"www-authenticate": _PRESENT},),
    ("GET", "/atlassian/rest/api/3/myself", "none", "application/json;q=0.5;Q=2;q=0.5", None)
    + (500, _OOPS_MEDIA, "oops", {"www-authenticate": _PRESENT}),
    ("HEAD", _INFO, "none", _Q2, None, 500, _OOPS_MEDIA, b"", {"content-length": "1703"}),
    ("OPTIONS", _INFO, "none", _Q2, None, 500, _OOPS_MEDIA, b"")
    + ({"allow": "GET, HEAD, POST, PUT, DELETE, OPTIONS, TRACE", "www-authenticate": _PRESENT},),
    ("GET", _INFO, "none", "application/json;Q=0.5;q=0.5", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "text/html;Q=2, application/json", None, 200, _JIRA_JSON, None, {}),
    ("GET", _INFO, "none", "text/json;Q=2, application/json", None, 200, _JIRA_JSON, None, {}),
    ("OPTIONS", _INFO, "admin", _Q2, None, 200, errors_atlassian.JIRA_OPTIONS_MEDIA_TYPE, b"")
    + ({"allow": "GET,HEAD,OPTIONS"},),
    # and not on another source's path
    ("GET", "/health", "none", _Q2, None, 200, _JSON, None, {}),
    ("GET", _ISSUE_NOPE, "none", _Q2, None, 404, _JIRA_JSON, None, {}),
    ("GET", _SEARCH, "admin", _Q2, None, 400, _JIRA_JSON, None, {}),
    ("POST", _INFO, "none", _Q2, None, 405, _PROBLEM, None, {}),
    # and on Confluence
    ("GET", _SPACES, "admin", _Q2, None, 400, None, b"", {"content-length": "0"}),
    ("HEAD", _SPACES, "admin", _Q2, None, 400, None, b"", {"content-length": None}),
    ("GET", "/atlassian/wiki/rest/api/content/{content}", "admin", _Q2, None, 400, None, b"", {}),
    ("GET", _SPACES, "none", _Q2, None, 403, _TOMCAT, "page", {}),
    ("GET", f"{_SPACES}?limit=abc", "admin", _Q2, None, 400, _TOMCAT, "page", {}),
    ("GET", f"{_SPACES}?limit=-1", "admin", _Q2, None, 400, None, b"", {}),
    ("GET", "/atlassian/wiki/rest/api/content?type=bogus", "admin", _Q2, None, 501, None, b"", {}),
    ("DELETE", _SPACES, "admin", _Q2, None, 405, _TOMCAT, "page", {"allow": "GET, POST"}),
    ("POST", _ATTACH, "admin", _Q2, ("text/plain", b"x"), 415, _TOMCAT, "page")
    + ({"accept": "multipart/form-data"},),
    ("POST", _ATTACH, "none", _Q2, ("multipart/form-data; boundary=x", b"x"), 403, _TOMCAT)
    + ("page", {"accept": None}),
    ("PUT", "/atlassian/wiki/rest/api/content/1/state", "none", _Q2, ("text/plain", b"x"), 415)
    + (_TOMCAT, "page", {"accept": "application/json"}),
    ("GET", _SPACES, "admin", "application/json;Q=2;Charset=bogus", None, 400, None, b"", {}),
    ("GET", _SPACES, "admin", "application/json;q=0.5;Q=2;q=0.5", None, 400, None, b"", {}),
    ("OPTIONS", _SPACES, "admin", _Q2, None, 403, _TOMCAT, "page", {}),
    ("GET", f"{_SPACES}/NOPESUCH", "admin", _Q2, None, 404, errors_atlassian.HTML_MEDIA_TYPE)
    + (errors_atlassian.HTML_NOT_FOUND.encode(), {}),
    ("GET", "/atlassian/wiki/rest/api/nopesuchroute", "admin", _Q2, None, 500, None, b"", {}),
    # a run of slashes is one before the product is picked (``backlot.main._spring_failure``)
    ("GET", "/atlassian//wiki/rest/api/space", "admin", _Q2, None, 400, None, b"", {}),
    ("GET", "/atlassian//wiki/rest/api/content", "admin", _Q2, None, 400, None, b"", {}),
    ("OPTIONS", "/atlassian//wiki/rest/api/space", "admin", _Q2, None, 403, _TOMCAT, "page", {}),
    ("GET", "/atlassian//wiki/rest/api/space", "admin", _SORTED_33, None, 400, None, b"", {}),
    # Jersey writes its own 404, an `OPTIONS` of it too, under a `Q` Spring would fail to copy
    (
        "OPTIONS",
        "/atlassian/wiki/rest/api/nopesuchroute",
        "admin",
        "application/json;q=0.5;Q=2;q=0.5",
    )
    + (None, 404, errors_atlassian.JAXRS_JSON_MEDIA_TYPE, None, {}),
    ("OPTIONS", "/atlassian/wiki/rest/api/nopesuchroute", "admin", _Q2, None, 500, None, b"", {}),
    # the product's page, which Spring does not write either
    *(
        (
            method,
            f"{_SPACES}/{{space}}/nope",
            "admin",
            accept,
            None,
            404,
            errors_atlassian.HTML_MEDIA_TYPE,
        )
        + (errors_atlassian.HTML_NOT_FOUND.encode(), {})
        for method in ("GET", "OPTIONS")
        for accept in (_Q2, "application/json;q=0.5;Q=2;q=0.5")
    ),
    # the service layer's own 404, and a JSON member that copies its `q` beside one Spring skips
    ("GET", "/atlassian/wiki/rest/api/content/999999999", "admin", _Q2, None, 404, None, b"", {}),
    ("GET", _SPACES, "admin", "application/xml;Q=2, application/json", None, 200, _JSON, None, {}),
    # a `charset` Spring finds no quotes around, the one at its start being unmatched
    ("GET", _SPACES, "admin", 'application/json;charset="utf-8x', None, 406, None, b"", {}),
    # a credential that resolves gets what an unserved path gets on `space/{key}/label`, where
    # real runs it; the 403 in `Accept`'s shape is the anonymous caller's alone
    (
        "GET",
        f"{_SPACES}/{{space}}/label",
        "admin",
        None,
        None,
        404,
        errors_atlassian.HTML_MEDIA_TYPE,
    )
    + (errors_atlassian.HTML_NOT_FOUND.encode(), {}),
    # Confluence answers a bearer it cannot read with its own 403, stamped as its answers are
    ("GET", _SPACES, "unreadable-bearer", None, None, 403, _JSON, None)
    + ({"x-confluence-request-time": _PRESENT},),
    ("GET", _SPACES, "admin", "text/html;Q=2", None, 406, _TOMCAT, "page", {}),
    ("HEAD", f"{_SPACES}/NOPESUCH", "admin", _Q2, None, 404, errors_atlassian.HTML_MEDIA_TYPE, b"")
    + ({"content-length": None},),
    ("OPTIONS", _CQL, "admin", _Q2, None, 400, "text/plain", b"", {}),
    ("GET", _SPACES, "unparseable-basic", _Q2, None, 401, _TOMCAT, "page")
    + ({"content-language": "en", "www-authenticate": _PRESENT},),
    ("OPTIONS", _SPACES, "unparseable-basic", _Q2, None, 401, _TOMCAT, "page")
    + ({"content-language": "en", "www-authenticate": _PRESENT},),
    ("OPTIONS", "/atlassian/wiki/rest/api/nope<script>", "admin", _Q2, None, 403, "text/html", None)
    + ({"content-length": "919"},),
    ("GET", _CQL, "admin", 'application/json;x="a;b"', None, 200, _JSON, None, {}),
    # -- an `Accept` Spring fails to sort (``errors.atlassian.spring_cannot_sort``,
    # ``backlot.routers.atlassian.spring_sort_failure``)
    *(
        (
            method,
            path,
            credential,
            accept,
            sent,
            500,
            _OOPS_MEDIA,
            "oops",
            {"www-authenticate": None},
        )
        for method, path, credential, accept, sent in (
            ("GET", _INFO, "none", _SORT_FAILS, None),
            ("GET", _INFO, "none", "text/plain;Q=abc, application/json", None),
            ("GET", _INFO, "none", "text/plain;Q=abc, text/html;q=0.5", None),
            ("GET", _INFO, "none", "*;Q=abc, application/json", None),
            ("GET", _INFO, "none", "application/json, application/json;Q=abc", None),
            ("GET", _INFO, "none", 'application/json;Q="abc", text/plain', None),
            ("GET", "/atlassian/rest/api/3/myself", "none", _SORT_FAILS, None),
            ("GET", "/atlassian/rest/api/3/myself", "admin", _SORT_FAILS, None),
            ("GET", "/atlassian/rest/api/3/nopesuchroute", "none", _SORT_FAILS, None),
            ("GET", _ISSUE_NOPE, "none", _SORT_FAILS, None),
            ("POST", _INFO, "none", _SORT_FAILS, None),
            ("PUT", "/atlassian/rest/api/3/announcementBanner", "none", _SORT_FAILS)
            + (("text/plain", b"x"),),
            ("GET", _LICENSE, "none", _SORT_FAILS, None),
        )
    ),
    ("HEAD", _INFO, "none", _SORT_FAILS, None, 500, _OOPS_MEDIA, b"", {"content-length": "1703"}),
    *(
        ("OPTIONS", _INFO, credential, accept, None, 500, _OOPS_MEDIA, b"")
        + ({"allow": "GET, HEAD, POST, PUT, DELETE, OPTIONS, TRACE", "www-authenticate": None},)
        for credential, accept in (
            ("none", _SORT_FAILS),
            ("admin", _SORT_FAILS),
            ("unreadable-bearer", _SORT_FAILS),
            ("none", "*;Q=abc, application/json"),
            ("none", "text/plain, text/html, application/json;Q=abc"),
        )
    ),
    # a header Spring sorts: a lone member, `NaN`, a hexadecimal `q`
    ("GET", "/atlassian/rest/api/3/myself", "none", "application/json;Q=abc", None, 500)
    + (_OOPS_MEDIA, "oops", {"www-authenticate": _PRESENT}),
    ("GET", "/atlassian/rest/api/3/myself", "none", "application/json;Q=abc,", None, 500)
    + (_OOPS_MEDIA, "oops", {"www-authenticate": _PRESENT}),
    ("OPTIONS", _INFO, "none", "application/json;Q=NaN, text/plain", None, 500, _OOPS_MEDIA, b"")
    + ({"www-authenticate": _PRESENT},),
    ("OPTIONS", _INFO, "none", "application/json;Q=0x1p-1, text/plain", None, 401)
    + ("text/plain;charset=UTF-8", errors_atlassian.JIRA_UNAUTHENTICATED.encode(), {}),
    ("OPTIONS", _INFO, "none", "application/json;Q=0X1p-1, text/plain", None, 401)
    + ("text/plain;charset=UTF-8", errors_atlassian.JIRA_UNAUTHENTICATED.encode(), {}),
    ("GET", _INFO, "none", "foo, application/json;Q=abc, text/plain", None, 406, _EMPTY_HTML, b"")
    + ({},),
    ("GET", _INFO, "none", "application/json;q=-1", None, 406, _EMPTY_HTML, b"", {}),
    # the member limit (``errors.atlassian._accept``)
    ("GET", _INFO, "none", _MEMBERS(51), None, 406, _EMPTY_HTML, b"", {}),
    ("GET", _INFO, "none", _MEMBERS(50), None, 200, _JIRA_JSON, None, {}),
    ("OPTIONS", _INFO, "none", _MEMBERS(51), None, 401, _EMPTY_HTML, b"")
    + ({"allow": "GET, HEAD, POST, PUT, DELETE, OPTIONS, TRACE, PATCH"},),
    ("GET", _SPACES, "admin", _MEMBERS(51), None, 200, _JSON, None, {}),
    # and on Confluence, by its own sort (``errors.atlassian.spring_cannot_sort``)
    *(
        (method, path, credential, accept, None, 500, None, b"", {})
        for method, path, credential, accept in (
            ("GET", _SPACES, "admin", _SORT_FAILS),
            ("GET", _SPACES, "none", _SORT_FAILS),
            ("GET", _SPACES, "admin", "text/plain;Q=abc, application/json"),
            ("GET", _SPACES, "admin", "*/*;Q=abc, */*"),
            ("GET", _SPACES, "admin", "a/b, text/plain;Q=abc, application/json"),
            ("GET", f"{_SPACES}/NOPESUCH", "admin", _SORT_FAILS),
            ("DELETE", _SPACES, "admin", _SORT_FAILS),
            ("OPTIONS", _SPACES, "admin", _SORT_FAILS),
            ("GET", "/atlassian/wiki/rest/api/nopesuchroute", "none", _SORT_FAILS),
        )
    ),
    # but not where the gateway answers first (``errors.atlassian.front_door``)
    ("GET", "/atlassian/wiki/rest/mywork/latest/x", "none", _SORT_FAILS, None, 404, "text/html")
    + (errors_atlassian.OPENRESTY_NOT_FOUND.encode(), {"x-confluence-request-time": None}),
    ("GET", f"{_SPACES}?limit=abc", "admin", _SORT_FAILS, None, 500, None, b"", {}),
    # three and four members, where which pairs Java's sort compares decides it
    *(
        ("GET", _SPACES, "admin", accept, None, 500, None, b"", {})
        for accept in (
            "application/json, application/json, application/json;Q=abc",
            "application/json;Q=abc, */*, application/json",
            "text/plain;Q=abc, application/*+json",
        )
    ),
    *(
        ("GET", _SPACES, "admin", accept, None, 400, None, b"", {})
        for accept in (
            "*;Q=abc, application/json",
            "application/json, */*;Q=abc",
            "application/json;Q=abc, application/*",
            "*/*;Q=abc, text/*",
            "application/json, */*;Q=abc, application/json",
            "application/json, text/plain, application/json, application/*;Q=abc",
            "application/*;Q=abc, application/json;q=0.5, application/json, text/plain",
            "application/json, application/*;Q=abc, application/json;q=0.5, text/plain",
        )
    ),
    # the comparisons ``errors.atlassian._sorted_alike`` makes, and past 31 members the sort
    # ``backlot.java_timsort`` runs
    *(
        ("GET", _SPACES, "admin", accept, None, status, None, b"", {})
        for accept, status in (
            ("text/plain;Q=abc, text/*;Q=-0, application/json;q=0", 500),
            ("application/*;Q=abc, application/json, text/plain;Q=NaN", 400),
            ("application/json;Q=abc, application/*, text/plain;Q=NaN", 500),
            ("text/plain, application/json;Q=NaN, application/*;Q=abc", 500),
            (
                "application/json;x=1, application/json;x=1;x=2, application/*;Q=abc, text/html;Q=2",
                500,
            ),
            (
                "application/json;x=1, application/json;x=1;X=2, application/*;Q=abc, text/html;Q=2",
                500,
            ),
            (_SORTED_33, 400),
            (_SORTED_34, 400),
            (_BREAKS_THE_SORT_33, 500),
            (_READS_THE_Q_33, 500),
            (_WILD_SUFFIX_32, 500),
            ("text/*;Q=abc, text/html;Q=-2, application/json;Q=-1", 400),
            ("application/json;Q=-2, text/plain;Q=-1, text/*;Q=abc", 500),
            ("application/json;Q=-1, text/*;Q=-2, text/html;Q=abc", 500),
        )
    ),
    ("GET", "/atlassian/wiki/rest/api/audit", "none", _SORT_FAILS, None, 400, "text/plain")
    + (b"", {}),
    ("GET", _SPACES, "unparseable-basic", _SORT_FAILS, None, 401, _TOMCAT, "page")
    + ({"content-language": "en", "www-authenticate": _PRESENT},),
]

_ACCEPT_CREDENTIALS = {
    "none": {},
    "unreadable-bearer": {"Authorization": "Bearer nope"},
    "unparseable-basic": {"Authorization": "Basic !!!"},
}


def _accept_body(shape, status: int, vendor_path: str) -> bytes:
    """The body a row of :data:`_ACCEPT_ROWS` names by its shape."""
    if shape == "page":
        return errors_atlassian.tomcat_page(status).encode()
    if shape == "errors":
        return json.dumps(
            {
                "errors": [
                    {
                        "status": 406,
                        "code": "NOT_ACCEPTABLE",
                        "title": errors_atlassian.CONFLUENCE_NOT_ACCEPTABLE,
                    }
                ]
            },
            separators=(",", ":"),
        ).encode()
    named = "application/json" + (", text/plain" if shape == "problem, text/plain" else "")
    return json.dumps(
        {
            "type": "about:blank",
            "title": "Not Acceptable",
            "status": 406,
            "detail": f"Acceptable representations: [{named}].",
            "instance": vendor_path,
        },
        separators=(",", ":"),
    ).encode()


#: Jira's 401 under each `Accept` (``errors.atlassian.jira_unauthenticated``), on
#: `OPTIONS serverInfo` and, for the `GET` rows, `GET myself` with no credential: (method, Accept,
#: status, content-type, the body as ``_LINE``, ``_UTF16_LINE`` or none, headers beside the realm).
_LINE = errors_atlassian.JIRA_UNAUTHENTICATED.encode()
_UTF16_LINE = b"\xfe\xff" + errors_atlassian.JIRA_UNAUTHENTICATED.encode("utf-16-be")
_UTF32_LINE = errors_atlassian.JIRA_UNAUTHENTICATED.encode("utf-32-be")
_UNREAD_ALLOW = {"allow": "GET, HEAD, POST, PUT, DELETE, OPTIONS, TRACE, PATCH"}
_JIRA_401 = [
    ("OPTIONS", None, 401, "text/plain;charset=UTF-8", _LINE, {"x-frame-options": None}),
    ("OPTIONS", "", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "*", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "*;q=0.5", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "*, application/json", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json, *", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/plain, *", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "*/*", 401, "text/html;charset=UTF-8", _LINE, {"x-frame-options": "SAMEORIGIN"}),
    ("OPTIONS", "*/*;q=0", 401, "text/html;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json, */*;q=0.1", 401, "text/html;charset=UTF-8", _LINE, {}),
    ("OPTIONS", _BROWSER, 401, "text/html;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/html", 401, "text/html;charset=UTF-8", _LINE, {"x-frame-options": _PRESENT}),
    ("OPTIONS", "TEXT/HTML", 401, "text/html;charset=UTF-8", _LINE, {}),
    ("OPTIONS", _JSON, 401, "application/json;charset=UTF-8", _LINE, {"x-frame-options": None}),
    ("OPTIONS", "APPLICATION/JSON", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/*", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;q=0", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;q=1e0", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json,", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;charset=utf-8", 401, "application/json;charset=utf-8", _LINE, {}),
    ("OPTIONS", 'application/json;charset="utf-8"', 401, "application/json;charset=utf-8", _LINE)
    + ({},),
    ("OPTIONS", "application/json;charset=ISO-8859-1", 401)
    + ("application/json;charset=ISO-8859-1", _LINE, {}),
    ("OPTIONS", "application/json, text/plain", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/plain, application/json", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;q=0.5, text/plain", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json, image/*", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", _UNREAD_BESIDE_JSON, 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/plain", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/*", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/xml", 401, "text/xml;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/xml", 401, "application/xml;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/hal+json", 401, "application/hal+json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "foo/bar", 401, "foo/bar;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "image/png", 401, "image/png;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/plain;charset=utf-16", 401, "text/plain;charset=utf-16", _UTF16_LINE, {}),
    ("OPTIONS", "application/json;charset=utf16", 401, "application/json;charset=utf16")
    + (_UTF16_LINE, {}),
    ("OPTIONS", "application/json;charset=utf-32", 401, "application/json;charset=utf-32")
    + (_UTF32_LINE, {}),
    ("OPTIONS", "application/json;charset=x-MacRoman", 401)
    + ("application/json;charset=x-MacRoman", _LINE, {}),
    ("OPTIONS", "application/*+json;charset=utf-16", 401, "application/json;charset=UTF-8", _LINE)
    + ({},),
    ("OPTIONS", "application/*+json;q=0.5, text/plain", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;level=1", 401, "application/json;level=1;charset=UTF-8", _LINE)
    + ({},),
    ("OPTIONS", "text/plain;x=y", 401, "text/plain;x=y;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;q=0.5", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", 'application/json;q="0.5"', 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json;q=2;q=0.5", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/htm, application/json", 401, "text/htm;charset=UTF-8", _LINE, {}),
    ("OPTIONS", 'application/json;x="a;b"', 401, 'application/json;x="a;b";charset=UTF-8', _LINE)
    + ({},),
    ("OPTIONS", "text/plain;x=0.1, application/json;q=0.5", 401, "text/plain;x=0.1;charset=UTF-8")
    + (_LINE, {}),
    ("OPTIONS", "application/json;charset=UnicodeBig", 401, "application/json;charset=UnicodeBig")
    + (_UTF16_LINE, {}),
    # a `q` named in another case, in the type
    *(
        ("OPTIONS", accept, 401, media_type, _UTF16_LINE if "utf-16" in accept else _LINE, {})
        for accept, media_type in (
            ("application/json;Q=0.5", "application/json;Q=0.5;charset=UTF-8"),
            ("application/json;level=1;Q=0.5", "application/json;level=1;Q=0.5;charset=UTF-8"),
            ("application/hal+json;Q=0.5", "application/hal+json;Q=0.5;charset=UTF-8"),
            ("application/json;q=0.5;Q=0.5", "application/json;Q=0.5;charset=UTF-8"),
            ("application/json;charset=utf-16;Q=0.5", "application/json;q=0.5;charset=utf-16"),
            ("text/plain;Q=0.5;x=y", "text/plain;q=0.5;x=y;charset=UTF-8"),
            ("application/xml;Q=0.5", "application/xml;q=0.5;charset=UTF-8"),
            ("application/json;charset=utf-8;level=1", "application/json;level=1;charset=utf-8"),
            ("application/json;level=1;q=0.5", "application/json;level=1;charset=UTF-8"),
        )
    ),
    ("OPTIONS", "text/plain;q=0.1;q=1, application/json", 401, "text/plain;charset=UTF-8", _LINE)
    + ({},),
    # the parameters kept, and members split outside quotes (``errors.atlassian._accept``)
    *(
        ("GET", accept, 401, media_type, _LINE, {})
        for accept, media_type in (
            ("application/json;q=Infinity;Q=0.5", "application/json;Q=0.5;charset=UTF-8"),
            ('text/plain;q="abc";Q=0.5, application/json', "application/json;charset=UTF-8"),
            ('application/json;x="a,b", text/plain', 'application/json;x="a,b";charset=UTF-8'),
            (
                'application/json;x="a\\",b", text/plain',
                'application/json;x="a\\",b";charset=UTF-8',
            ),
            ("application/json;Charset=bogus;charset=utf-8", "application/json;charset=utf-8"),
            ("application/json;charset=bogus;Charset=utf-8", "application/json;charset=utf-8"),
            (
                'application/json;charset="ISO_8859-1:1987"',
                "application/json;charset=ISO_8859-1:1987",
            ),
        )
    ),
    ("OPTIONS", "text/plain;q=1;q=0.1, application/json", 401, "application/json;charset=UTF-8")
    + (_LINE, {}),
    # `text/html` first found past the header's start is the page's type, ahead of the `q` order
    ("OPTIONS", "application/json, text/html", 401, "text/html;charset=UTF-8", _LINE)
    + ({"x-frame-options": "SAMEORIGIN"},),
    ("OPTIONS", "application/json, text/html;charset=utf-16", 401, "text/html;charset=UTF-8")
    + (_LINE, {}),
    ("OPTIONS", "image/*, text/html", 401, "text/html;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "text/html;q=0.1, application/json, text/html", 401)
    + ("application/json;charset=UTF-8", _LINE, {"x-frame-options": None}),
    ("OPTIONS", "application/json,TEXT/HTML", 401, "application/json;charset=UTF-8", _LINE, {}),
    ("OPTIONS", "application/json, foo, text/html", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    (
        "OPTIONS",
        "image/*",
        500,
        "text/html;charset=utf-8",
        b"",
        {"allow": "GET, HEAD, POST, PUT, DELETE, OPTIONS, TRACE"},
    ),
    ("OPTIONS", "audio/*", 500, "text/html;charset=utf-8", b"", {}),
    # a member Jira cannot read
    ("OPTIONS", "foo", 401, _EMPTY_HTML, b"", {**_UNREAD_ALLOW, "x-frame-options": None}),
    ("OPTIONS", "*.*", 401, _EMPTY_HTML, b"", {}),
    ("OPTIONS", "*/json", 401, _EMPTY_HTML, b"", {}),
    ("OPTIONS", "foo, application/json", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json, foo", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json,*.*", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;q=2", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;q=0x1p1024", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "text/html;q=abc, application/json", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;charset=bogus", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;charset=base64", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;charset=rot13", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;charset=u8", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json;Charset=bogus", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "\xa0application/json", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    ("OPTIONS", "application/json,*.*;q=0.9\xa0", 401, _EMPTY_HTML, b"", _UNREAD_ALLOW),
    # a GET whose `Accept` admits JSON passes the 406 and reaches the same choice
    ("GET", "text/plain, application/json", 401, "text/plain;charset=UTF-8", _LINE, {}),
    ("GET", "application/json, */*;q=0.1", 401, "text/html;charset=UTF-8", _LINE, {}),
    ("GET", "application/json, text/html", 401, "text/html;charset=UTF-8", _LINE, {}),
]
#: The gateway's Connect-token 403 under each `Accept` (``errors.atlassian.connect_token_answer``),
#: the headers and the route-independence being
#: :func:`test_jira_refuses_a_bearer_it_cannot_read_as_a_connect_token`'s.
_CONNECT_XML = b"<error>Failed to parse Connect Session Auth Token</error>"
_CONNECT_JSON = b'{"error": "Failed to parse Connect Session Auth Token"}'
_CONNECT = [
    (None, False),
    ("application/xml", True),
    ("APPLICATION/XML", True),
    ("application/xml;q=0", True),
    (_BROWSER, True),
    ("text/xml", False),
    ("application/json, application/xml", False),
    (_HTML, False),
    ("foo", False),
    # each found anywhere in the header, JSON over XML wherever the two stand
    ("xapplication/xml", True),
    ("APPLICATION/XMLX", True),
    ("text/html;x=application/xml", True),
    ("*/*, application/xml", True),
    ("\x85application/xml", True),
    ("application/xml\xa0", True),
    ("application/xml, application/json", False),
    ("application/xml, xapplication/jsonx", False),
    ("application/json;x=application/xml", False),
    ("Application/Json, application/xml", False),
    ("application/xhtml+xml", False),
    ("application/x-xml", False),
]
_ACCEPT_ROWS += [
    *(
        (
            method,
            _INFO if method == "OPTIONS" else "/atlassian/rest/api/3/myself",
            "none",
            accept,
            None,
            status,
            media_type,
            body,
            {"www-authenticate": 'OAuth realm="http%3A%2F%2Ftestserver"', **headers},
        )
        for method, accept, status, media_type, body, headers in _JIRA_401
    ),
    *(
        (
            "GET",
            _INFO,
            "unreadable-bearer",
            accept,
            None,
            403,
            "application/xml" if xml else _JSON,
            _CONNECT_XML if xml else _CONNECT_JSON,
            {},
        )
        for accept, xml in _CONNECT
    ),
    # the gateway's Connect-token 403 comes before Spring sorts `Accept`
    ("GET", _INFO, "unreadable-bearer", _SORT_FAILS, None, 403, _JSON, _CONNECT_JSON, {}),
    # the same choice on `_LICENSE` by GET and HEAD (``errors.atlassian.jira_unauthenticated``)
    ("GET", _LICENSE, "none", "foo", None, 401, _EMPTY_HTML, b"")
    + ({"allow": None, "www-authenticate": _PRESENT},),
    ("HEAD", _LICENSE, "none", "*.*", None, 401, _EMPTY_HTML, b"", {"allow": None}),
    # a `Q=2` beside a member Jira cannot read fails nothing there either
    ("GET", _LICENSE, "none", "foo, application/json;Q=2", None, 401, _EMPTY_HTML, b"", {}),
    ("GET", _LICENSE, "none", "image/*", None, 500, _OOPS_MEDIA, "oops")
    + ({"allow": None, "www-authenticate": _PRESENT},),
]


def _accept_answer(
    client, admin_h, keys, method, path, credential, accept, sent, status, media_type, body, headers
):
    """Pins the 406 (``errors.atlassian.not_acceptable``) where each product answers it, the
    refusals that come before it and after it
    (``backlot.routers.atlassian._checked_before_the_route`` and
    ``backlot.routers.atlassian._published_answer``), and the shape a refusal takes from
    `Accept` (``errors.atlassian.rendered``, ``errors.atlassian.confluence_refusal``)."""
    path = path.format(**keys)
    sent_headers = dict(admin_h if credential == "admin" else _ACCEPT_CREDENTIALS[credential])
    if accept is not None:
        sent_headers["accept"] = accept.encode("latin-1")
    request = client.build_request(
        method, path, headers=sent_headers, content=None if sent is None else sent[1]
    )
    if accept is None:
        del request.headers["accept"]
    if sent is not None:
        request.headers["content-type"] = sent[0]
    r = _send_as_latin1(client, request)
    assert r.status_code == status, r.text
    assert r.headers.get("content-type") == media_type
    if body == "oops":
        trace = r.headers["atl-traceid"]
        assert f"TraceId: <strong>{trace}</strong>" in r.text
        page = re.sub(
            r"Log reference: <strong>[0-9a-f-]{36}</strong>",
            "Log reference: <strong><log></strong>",
            r.text,
        )
        page = page.replace(f"<strong>{trace}</strong>", "<strong><trace></strong>")
        assert (len(r.content), hashlib.sha256(page.encode()).hexdigest()) == _JIRA_OOPS
        body = None
    if isinstance(body, str):
        body = _accept_body(body, status, path.split("?")[0][len("/atlassian") :])
        if status in _TOMCAT_PAGES and media_type == _TOMCAT:
            length, title = _TOMCAT_PAGES[status]
            assert len(body) == length
            head = f'<!doctype html><html lang="en"><head><title>{title}</title>'
            assert body.startswith(head.encode())
            assert body.endswith(f"<body><h1>{title}</h1></body></html>".encode())
    if body is not None:
        assert r.content == body
    for name, value in headers.items():
        if value is None:
            assert name not in r.headers, name
        elif value is _PRESENT:
            assert name in r.headers, name
        else:
            assert r.headers[name] == value, name


def test_atlassian_answers_an_accept_where_and_as_real_does(client, admin_h, keys):
    assert _failures(_accept_answer, _ACCEPT_ROWS, client, admin_h, keys) == {}


def _accept_unchecked() -> list[str]:
    """The operations whose entry says ``"accept": "unchecked"``."""
    return sorted(
        op
        for group in ("refused", "run")
        for op, entry in routers_atlassian._JIRA_UNSERVED[group].items()
        if entry.get("accept") == "unchecked"
    )


def test_jira_operations_that_answer_an_accept_with_no_406(client):
    """Pins each entry `ACCEPT_UNCHECKED` in ``scripts/gen_jira_unserved.py`` marks: none gives a
    caller with no credential the 406 for `Accept: text/html`, with a body of a type it takes. The
    refused ones answer their 401 under that type; the avatar views, which real runs, get what any
    operation real runs gets here."""
    refused = routers_atlassian._JIRA_UNSERVED["refused"]
    answers = {}
    for operation in _accept_unchecked():
        entry = routers_atlassian._JIRA_ENTRIES[operation]
        method, template = operation.split(" ", 1)
        headers = {"Accept": _HTML}
        content = None
        if entry.get("consumes") and entry.get("body") != "optional":
            headers["Content-Type"], content = entry["consumes"][0], b"{}"
        r = client.request(
            method, f"/atlassian{template.replace('{}', '1')}", headers=headers, content=content
        )
        answers[operation] = (
            (r.status_code, r.headers["content-type"]) if operation in refused else r.status_code
        )
    assert [op for op, answer in answers.items() if answer == 406] == []
    refusals = {op: answer for op, answer in answers.items() if op in refused}
    assert refusals == dict.fromkeys(refusals, (401, "text/html;charset=UTF-8"))


_CQL_PREFIX = "com.atlassian.confluence.api.service.exceptions.api.BadRequestException: "
_CQL_FAILED_PREFIX = "com.atlassian.confluence.api.service.exceptions.ecosystem.ServiceException: "
_CQL_DATE_FAILED = "IllegalArgumentException executing cql : "
_CQL_EMPTY_DATE = "java.lang.StringIndexOutOfBoundsException: Index 0 out of bounds for length 0"
_CQL_NOT_PARSED = "Could not parse cql : "
_CQL_CURRENT_SPACE = (
    "Unable to execute function 'currentSpace', the required contexts were not present : space"
)
_CQL_NO_SINGLE_VALUE = (
    "Unable to execute function 'recentlyViewedContent', "
    "expecting a function that returns a single value"
)


def _cql_reserved(word):
    """The message real answers a reserved word where a value goes with."""
    return (
        f"'{word}' is a reserved keyword.  You must surround '{word}' in quotation marks to use it."
    )


def _cql_unsupported_type(value):
    """The message real answers a `type` value outside the types it lists with."""
    return (
        f"Unsupported value for type, got : {value}, expected one of : [space, user, page, "
        "blogpost, comment, attachment, database, whiteboard, slide, embed, folder, "
        "com.atlassian.confluence.extra.team-calendars:calendar-content-type, "
        "com.atlassian.confluence.extra.team-calendars:space-calendars-view-content-type]"
    )


_CQL_CONTENT_ID = "Can't parse as a ContentId"
_CQL_FILESIZE = "field filesize requires a value between 0 and 9223372036854775807 instead got "
_CQL_USER_OPERATOR = (
    "Operator is not supported for field 'user'. Supported operators are : =, !=, IN, NOT IN"
)


def _days_from_today(year, month, day):
    """How many days from today, in UTC, ``(year, month, day)`` falls, for a year past 9999 or
    before 1 as well."""
    cycles, year = divmod(year - 1, 400)
    today = datetime.now(timezone.utc).date()
    return (datetime(year + 1, month, day).date() - today).days + cycles * 146_097


# What real answered each `cql` with on Confluence Cloud, as `_CQL_TOKEN`, `_cql_written_back`
# and `_cql_refusal` in `backlot.routers.atlassian` record it: the `cqlQuery` of a 200, or the
# message of a 400 after `_CQL_PREFIX`, or of a 500 after `_CQL_FAILED_PREFIX` unless it names a
# `java.lang` exception.
_CQL_PARSE_ROWS = [
    *[
        (cql, 200, written)
        for cql, written in [
            ("type=page", "type = page"),
            (
                'type=page and creator = "5b16419b694e5112009efb54"',
                'type = page and creator = "5b16419b694e5112009efb54"',
            ),
            ("type=page and label = 12.5", "type = page and label = 12.5"),
            ("type=page and label = 1.2", "type = page and label = 1.2"),
            ("type=page and label = 5.", "type = page and label = 5."),
            ("type=page and label = .5", "type = page and label = .5"),
            (
                "type=page and label = 5. and type = page",
                "type = page and label = 5. and type = page",
            ),
            (
                "type=page and label = 5.and type = page",
                "type = page and label = 5. and type = page",
            ),
            ("type=page  and  space=handbook", "type = page and space = handbook"),
            ("TYPE=page", "TYPE = page"),
            ("type=page AND space=handbook", "type = page AND space = handbook"),
            ("type in (page,blogpost)", "type in ( page , blogpost )"),
            ("type NOT IN (page,blogpost)", "type NOT IN ( page , blogpost )"),
            ("type=page and (space=A or space=B)", "type = page and ( space = A or space = B )"),
            ("((type=page))", "( ( type = page ) )"),
            ("(" * 1000 + "type=page" + ")" * 1000, "( " * 1000 + "type = page" + " )" * 1000),
            (
                "(type=page and " * 350 + "type=page" + ")" * 350,
                "( type = page and " * 350 + "type = page" + " )" * 350,
            ),
            (
                "(id=1 or " * 500 + "type=page" + ")" * 500,
                "( id = 1 or " * 500 + "type = page" + " )" * 500,
            ),
            (
                "type=page" + " and not (id=1" * 380 + ")" * 380,
                "type = page" + " and not ( id = 1" * 380 + " )" * 380,
            ),
            ("type=page" + " or id=1" * 800, "type = page" + " or id = 1" * 800),
            ("type!=page", "type != page"),
            ("title!~x", "title !~ x"),
            ("text~probe", "text ~ probe"),
            ('title~"a b"', 'title ~ "a b"'),
            ("title='x'", "title = 'x'"),
            ('title~"a\\"b"', 'title ~ "a\\"b"'),
            ("title~'a\\'b'", "title ~ 'a\\'b'"),
            ('title~"日本"', 'title ~ "日本"'),
            ("space.key=handbook", "space.key = 'handbook'"),
            ('space.key="handbook"', "space.key = 'handbook'"),
            ("SPACE.KEY=handbook", "SPACE.KEY = 'handbook'"),
            ('space.key != "handbook"', "space.key != 'handbook'"),
            ('space.key in ("handbook", handbook)', "space.key in ( 'handbook' , 'handbook' )"),
            ('space.key="HANDBOOK"', "space.key = 'handbook'"),
            ('space.key="han\\"dbook"', "space.key = 'handbook'"),
            ('space.key="a\\"b"', "space.key = 'ab'"),
            ("space.key='han\"dbook'", "space.key = 'handbook'"),
            ('space.key="a\\"b\\"c"', "space.key = 'a\"b\"c'"),
            ('space.key="a\\"b\\"c\\"d"', "space.key = 'a\"b\"cd'"),
            ('space.key="han\\"\\"dbook"', "space.key = 'han\"\"dbook'"),
            ('space.key="han\\dbook"', "space.key = 'han\\dbook'"),
            ('space.key="poe6f613"', "space.key = 'POE6F613'"),
            ('space.key != "HANDBOOK"', "space.key != 'handbook'"),
            (
                'space.key in ("HANDBOOK", "a\\"b")',
                "space.key in ( 'handbook' , 'ab' )",
            ),
            ('space = "han\\"dbook"', 'space = "han\\"dbook"'),
            ("space = 'han\"dbook'", "space = 'han\"dbook'"),
            ('space = "handbook\\""', 'space = "handbook\\""'),
            ('space = "han\\"\\"dbook"', 'space = "han\\"\\"dbook"'),
            ('space = "han\\dbook"', 'space = "han\\dbook"'),
            ('space = "handbook"', 'space = "handbook"'),
            ('type = "pa\\"ge"', 'type = "pa\\"ge"'),
            ("id = 05", "id = 05"),
            ("id = 0", "id = 0"),
            ('id = "5"', 'id = "5"'),
            ("id = att5", "id = att5"),
            ('id = "att5"', 'id = "att5"'),
            ("id in (1, att5)", "id in ( 1 , att5 )"),
            ("id != currentContent()", "id != currentContent ( )"),
            ("filesize = 05", "filesize = 05"),
            ("filesize = currentContent()", "filesize = currentContent ( )"),
            ("space ~ currentContent()", "space ~ currentContent ( )"),
            ('label = ""', 'label = ""'),
            ("user = x", "user = x"),
            ("user != x", "user != x"),
            ("user in (x)", "user in ( x )"),
            ('title~"a\\b"', 'title ~ "a\\b"'),
            ("title~'a\"b'", "title ~ 'a\"b'"),
            ('created>now("-1d")', 'created > now ( "-1d" )'),
            ("created>startOfDay()", "created > startOfDay ( )"),
            ("created >= 2026-01-01 and type=page", "created >= 2026-01-01 and type = page"),
            ('created>"2026-09-10 12:00"', 'created > "2026-09-10 12:00"'),
            ("creator=currentUser()", "creator = currentUser ( )"),
            ('creator="ava@acme.com"', 'creator = "ava@acme.com"'),
            ("id in (1,2)", "id in ( 1 , 2 )"),
            ("label = currentUser()", "label = currentUser ( )"),
            ("creator = currentUser()", "creator = currentUser ( )"),
            ("ancestor = currentContent()", "ancestor = currentContent ( )"),
            ("parent = currentContent()", "parent = currentContent ( )"),
            ("mention = currentUser()", "mention = currentUser ( )"),
            ("macro = toc", "macro = toc"),
            ("created > now()", "created > now ( )"),
            ('label = now("-1d")', 'label = now ( "-1d" )'),
            ("label = currentSpace", "label = currentSpace"),
            ("label = currentUser", "label = currentUser"),
            ("space.key = currentUser()", "space.key = currentUser()"),
            ("space.key = now()", "space.key = now()"),
            ('space.key = now("-1d")', 'space.key = now("-1d")'),
            (
                "space.key = currentUser() and type=page",
                "space.key = currentUser() and type = page",
            ),
            ("space.key in (currentUser())", "space.key in ( currentUser() )"),
            ("space.key in (x, currentUser())", "space.key in ( 'x' , currentUser() )"),
            ("id in recentlyViewedContent(5)", "id in recentlyViewedContent ( 5 )"),
            ("id in recentlyViewedContent(50)", "id in recentlyViewedContent ( 50 )"),
            ("id in recentlyViewedContent(5, 6)", "id in recentlyViewedContent ( 5 , 6 )"),
            ("id in recentlyViewedContent(5,6)", "id in recentlyViewedContent ( 5 , 6 )"),
            (
                'id in recentlyViewedContent("5", 6)',
                'id in recentlyViewedContent ( "5" , 6 )',
            ),
            (
                "id not in recentlyViewedContent(5, 6)",
                "id not in recentlyViewedContent ( 5 , 6 )",
            ),
            (
                "id in recentlyViewedContent(5, 6) and type = page",
                "id in recentlyViewedContent ( 5 , 6 ) and type = page",
            ),
            (
                "type in (recentlyViewedContent(5, 1))",
                "type in ( recentlyViewedContent ( 5 , 1 ) )",
            ),
            (
                'id in recentlyViewedContent(5, "+1")',
                'id in recentlyViewedContent ( 5 , "+1" )',
            ),
            (
                'id in recentlyViewedContent(5, "٥")',
                'id in recentlyViewedContent ( 5 , "٥" )',
            ),
            ("created > endOfDay()", "created > endOfDay ( )"),
            ("created < endOfWeek()", "created < endOfWeek ( )"),
            ("created < endOfYear()", "created < endOfYear ( )"),
            ('created < endOfDay("-1d")', 'created < endOfDay ( "-1d" )'),
            ("type = page order by title", "type = page order by title"),
            (
                "id in (1, recentlyViewedContent(5))",
                "id in ( 1 , recentlyViewedContent ( 5 ) )",
            ),
            ("id not in recentlyViewedContent(5)", "id not in recentlyViewedContent ( 5 )"),
            ("space.key in recentlyViewedContent(5)", "space.key in recentlyViewedContent(5)"),
            ('space.key in recentlyViewedContent("5")', 'space.key in recentlyViewedContent("5")'),
            (
                "space.key not in recentlyViewedContent(5)",
                "space.key not in recentlyViewedContent(5)",
            ),
            ("label != currentUser()", "label != currentUser ( )"),
            ("label=a.b", "label = a.b"),
            ('label = "select"', 'label = "select"'),
            ("label = 'select'", "label = 'select'"),
            ("label=x order by created desc", "label = x order by created desc"),
            (
                "type=page ORDER BY title asc, created desc",
                "type = page ORDER BY title asc , created desc",
            ),
            ("type=page and not space=A", "type = page and not space = A"),
            ("type=page\tand\nspace=A", "type = page and space = A"),
            ("title ~ probe*", "title ~ probe"),
            ("title ~ *probe", "title ~ probe"),
            *[(f"title~a{c}", "title ~ a") for c in "#$%&*+;?@^`{|}"],
        ]
    ],
    *[
        (cql, 400, message)
        for cql, message in [
            ('"', _CQL_NOT_PARSED),
            ("   ", _CQL_NOT_PARSED),
            ('space.key = "E\'NG"', _CQL_NOT_PARSED),
            ("space.key = 'K\\'EY'", _CQL_NOT_PARSED),
            ('space.key in ("a\'b", handbook)', _CQL_NOT_PARSED),
            ('space.key = "a\'b" order by created', _CQL_NOT_PARSED),
            ('space.key = "a\'b" b', "Unrecognised clause at : b"),
            ('(space.key = "a\'b"', "Missing closing parenthesis near field (()"),
            (
                'space.key in ("a\'b"',
                "Expecting a value for operator 'in' after field 'space.key' but got '('",
            ),
            (
                'space.key = "a\'b" and title~',
                "Expecting a value for operator '~' after field 'title'",
            ),
            ('title ~ "a\\\\"', 'Escaped end quote in phrase query near : "a\\\\"'),
            ('label = "a\\\\"', 'Escaped end quote in phrase query near : "a\\\\"'),
            ('space = "a\\\\"', 'Escaped end quote in phrase query near : "a\\\\"'),
            ("space.key = 'a\\\\'", "Escaped end quote in phrase query near : 'a\\\\'"),
            (
                'space.key in ("a\\\\", handbook)',
                'Escaped end quote in phrase query near : "a\\\\"',
            ),
            ('space.key = "\\\\"', 'Escaped end quote in phrase query near : "\\\\"'),
            ('space.key = "a\\\\\\\\"', 'Escaped end quote in phrase query near : "a\\\\\\\\"'),
            ('title ~ "a\\"', 'Escaped end quote in phrase query near : "a\\"'),
            ("title ~ 'a\\'", "Escaped end quote in phrase query near : 'a\\'"),
            ('title ~ "a\\\\\\"', 'Escaped end quote in phrase query near : "a\\\\\\"'),
            ('space.key = "a\\"', 'Escaped end quote in phrase query near : "a\\"'),
            ('label in ("a\\", b)', 'Escaped end quote in phrase query near : "a\\"'),
            ('label in ("a\\", "b")', _CQL_NOT_PARSED),
            ('title ~ "a\\" and title ~ "c"', _CQL_NOT_PARSED),
            ('title ~ "a\\" and type = page', 'Escaped end quote in phrase query near : "a\\"'),
            ('title ~ "a\\" and type =', "Expecting a value for operator '=' after field 'type'"),
            ('title ~ "a\\\\" and type =', "Expecting a value for operator '=' after field 'type'"),
            ('title ~ "a\\\\" and type in ()', _CQL_NOT_PARSED),
            ('title ~ "a\\\\" and (type = page', "Missing closing parenthesis near field (()"),
            ("\U0001f600", _CQL_NOT_PARSED),
            ("type=page and", _CQL_NOT_PARSED),
            ("type=page or", _CQL_NOT_PARSED),
            ("type=page)", _CQL_NOT_PARSED),
            ("(" * 1000 + "type=page" + ")" * 1001, _CQL_NOT_PARSED),
            ("(" * 1000 + "type=page and" + ")" * 1000, _CQL_NOT_PARSED),
            ("order by created", _CQL_NOT_PARSED),
            ("not type=page", _CQL_NOT_PARSED),
            ("type=page OR NOT type=blogpost", _CQL_NOT_PARSED),
            ("type=page and (not space=A)", _CQL_NOT_PARSED),
            ("type in ()", _CQL_NOT_PARSED),
            ("type in (page,)", _CQL_NOT_PARSED),
            ("label in (a b)", _CQL_NOT_PARSED),
            ("type=page order by", _CQL_NOT_PARSED),
            ("type=page order by created b", _CQL_NOT_PARSED),
            ("type = page order by bogus", _CQL_NOT_PARSED),
            ("label = select order by bogus", _CQL_NOT_PARSED),
            ("bogus = x order by bogus", _CQL_NOT_PARSED),
            ("type = recentlyViewedContent(5) order by bogus", _CQL_NOT_PARSED),
            *[
                (f"type = page order by {field}", _CQL_NOT_PARSED)
                for field in (
                    "ancestor",
                    "container",
                    "content.property",
                    "hasdecision",
                    "isverified",
                    "label",
                    "macro",
                    "parent",
                    "sitesearch",
                    "space.key",
                    "space.title",
                    "space.type",
                    "text",
                )
            ],
            ("type = page order by Label", _CQL_NOT_PARSED),
            ("type = page order by title, label desc", _CQL_NOT_PARSED),
            ("bogus = x order by label", _CQL_NOT_PARSED),
            ("type=page b and type=page", _CQL_NOT_PARSED),
            ("type=page and label = 5b16", "Unrecognised clause at : b16"),
            ("type=page and title = 5b16", "Unrecognised clause at : b16"),
            (
                "type=page and creator = 5b16419b694e5112009efb54",
                "Unrecognised clause at : b16419b694e5112009efb54",
            ),
            ("type=page and label = 5b16 and type = page", _CQL_NOT_PARSED),
            ("type=page and label = 55b16", "Unrecognised clause at : b16"),
            ("type=page and label = 5_a", "Unrecognised clause at : _a"),
            ("type=page and label = 12_a", "Unrecognised clause at : _a"),
            ("type=page and label = 5.a", "Unrecognised clause at : a"),
            ("type=page and label = 12.5a", "Unrecognised clause at : a"),
            ("type=page and label = 1.2.3", _CQL_NOT_PARSED),
            ("type=page and label = 5..a", _CQL_NOT_PARSED),
            ("type=page and label = 5.a and type = page", _CQL_NOT_PARSED),
            (
                "type=page and title ~ 10.5",
                "Expecting a value for operator '~' after field 'title' but got '10.5'",
            ),
            (
                "type=page and title ~ 2026.1",
                "Expecting a value for operator '~' after field 'title' but got '2026.1'",
            ),
            (
                "type=page and title ~ 5.",
                "Expecting a value for operator '~' after field 'title' but got '5.'",
            ),
            (
                "type=page and title ~ .5",
                "Expecting a value for operator '~' after field 'title' but got '.5'",
            ),
            (
                "type=page and title ~ 10",
                "Expecting a value for operator '~' after field 'title' but got '10'",
            ),
            (
                "type=page and title !~ 10",
                "Expecting a value for operator '!~' after field 'title' but got '10'",
            ),
            (
                "type=page and title !~ 10.5",
                "Expecting a value for operator '!~' after field 'title' but got '10.5'",
            ),
            ("type=page 5", _CQL_NOT_PARSED),
            ("id = -1", _CQL_NOT_PARSED),
            ("created > -1d", _CQL_NOT_PARSED),
            ('created > "20260910"', _CQL_NOT_PARSED),
            ('created > "2026-13-45"', _CQL_NOT_PARSED),
            ('created > "2026-09-10T12:00"', _CQL_NOT_PARSED),
            (
                "created > 20260910",
                "Operator '>' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "created > 2026.1",
                "Operator '>' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                'type=page and created in ("2026-09-15")',
                "Operator 'in' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                'type=page and created not in ("2026-09-15")',
                "Operator 'notin' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                'type=page and lastmodified in ("2026-09-15")',
                "Operator 'in' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                'type=page and created in ("x")',
                "Operator 'in' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            ('type=page and created in ("2026-09-15") and created > "x"', _CQL_NOT_PARSED),
            ('type=page and created > 20260910 and created > "x"', _CQL_NOT_PARSED),
            (
                'type=page and created > 20260910 and created in ("2026-09-15")',
                "Operator '>' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                'created > startOfMonth("-1")',
                "Invalid relative date : -1",
            ),
            ("created > startOfMonth(-1M)", _CQL_NOT_PARSED),
            ("created > startOfMonth(-1)", _CQL_NOT_PARSED),
            ("type = startOfDay(1)", "Invalid relative date : 1"),
            ("type = now(1)", "Invalid relative date : 1"),
            ("type = endOfMonth(1)", "Invalid relative date : 1"),
            ("label = startOfMonth(1)", "Invalid relative date : 1"),
            ("created > now(1)", "Invalid relative date : 1"),
            ("type = now(1.5)", "Invalid relative date : 1.5"),
            ("created > startOfDay(1.5)", "Invalid relative date : 1.5"),
            ("type = now(0)", "Invalid relative date : 0"),
            ("type = now(.5)", "Invalid relative date : .5"),
            ("type = now(1.0)", "Invalid relative date : 1.0"),
            ("type = now(01.5)", "Invalid relative date : 01.5"),
            ("type = now(99999999999)", "Invalid relative date : 99999999999"),
            ("type = now(9223372036854775807)", "Invalid relative date : 9223372036854775807"),
            ("type = now(1, 2)", _CQL_NOT_PARSED),
            ("created > now(1) and id=abc", "Invalid relative date : 1"),
            ("id=abc and created > now(1)", _CQL_CONTENT_ID),
            (
                "created > now(1) and type =",
                "Expecting a value for operator '=' after field 'type'",
            ),
            ('created > startOfMonth("1w", "2d")', _CQL_NOT_PARSED),
            (
                'created > startOfMonth("now()")',
                "Invalid relative date : now()",
            ),
            ('lastmodified > "x"', _CQL_NOT_PARSED),
            ('created > "2026-09-10 25:00"', _CQL_NOT_PARSED),
            ("title~a..b", _CQL_NOT_PARSED),
            ("title~a.", _CQL_NOT_PARSED),
            ("created>\u0662\u0660\u0662\u0666-01-01", _CQL_NOT_PARSED),
            *[(f"title~a{c}b", _CQL_NOT_PARSED) for c in "!\"'(),-/:<=>[\\]~"],
            *[
                (f"title~a{c}b", "Unrecognised clause at : b")
                for c in "#$%&*+;?@^`{|}\x01\x7f" + "é\u0663\U0001f600"
            ],
            ("title~a b c", "Unrecognised clause at : bc"),
            ('title~a "b"', 'Unrecognised clause at : "b"'),
            ("title ~ 'it''s'", "Unrecognised clause at : 's'"),
            ("type in (page) b", "Unrecognised clause at : b"),
            ("(" * 1000 + "type=page" + ")" * 1000 + " page", "Unrecognised clause at : page"),
            ("type=", "Expecting a value for operator '=' after field 'type'"),
            ("title~", "Expecting a value for operator '~' after field 'title'"),
            ("text~*", "Expecting a value for operator '~' after field 'text'"),
            ("title~é", "Expecting a value for operator '~' after field 'title'"),
            ("title~\u0663", "Expecting a value for operator '~' after field 'title'"),
            ("title~\uff11", "Expecting a value for operator '~' after field 'title'"),
            ("type==page", "Expecting a value for operator '=' after field 'type' but got '='"),
            ("space=~abc", "Expecting a value for operator '=' after field 'space' but got '~'"),
            ("label=.a", "Expecting a value for operator '=' after field 'label' but got '.'"),
            ("label=-x", "Expecting a value for operator '=' after field 'label' but got '-'"),
            (
                "type in page",
                "Expecting a value for operator 'in' after field 'type' but got 'page'",
            ),
            (
                "type not in page",
                "Expecting a value for operator 'notin' after field 'type' but got 'page'",
            ),
            (
                "type NOT IN (page",
                "Expecting a value for operator 'NOTIN' after field 'type' but got '('",
            ),
            ("(type=page", "Missing closing parenthesis near field (()"),
            ("(" * 1000 + "type=page", "Missing closing parenthesis near field (()"),
            (
                "type=page and " + "(" * 1000 + "type=page",
                "Missing closing parenthesis near field (()",
            ),
            ("(type = page and type =", "Missing closing parenthesis near field (()"),
            ("(type = and type = page", "Missing closing parenthesis near field (()"),
            ("(type = page) and (type =", "Missing closing parenthesis near field (()"),
            ("(type = page and title ~", "Missing closing parenthesis near field (()"),
            ("(type = page type", "Missing closing parenthesis near field (()"),
            ("(type = page b", "Missing closing parenthesis near field (()"),
            ("(type = page) and (type = page", "Missing closing parenthesis near field (()"),
            ("type = page and (", "Missing closing parenthesis near field (()"),
            ("type = page or (", "Missing closing parenthesis near field (()"),
            ("(type = page or", "Missing closing parenthesis near field (()"),
            ("(type = page and not", "Missing closing parenthesis near field (()"),
            ("(bogus = x and", "Missing closing parenthesis near field (()"),
            ("bogus = x and (type = page or", "No field exists with the name: 'bogus'"),
            ("bogus = x and (", "No field exists with the name: 'bogus'"),
            ("label = select and (", _cql_reserved("select")),
            (
                "type = recentlyViewedContent(5) and (",
                _CQL_NO_SINGLE_VALUE,
            ),
            (
                "type = recentlyViewedContent(5) or (",
                _CQL_NO_SINGLE_VALUE,
            ),
            (
                "((type = page) and type = page) and (type = page",
                "Missing closing parenthesis near field (()",
            ),
            ("(type = page and (type =", "Missing closing parenthesis near field (()"),
            ("(type in", "Missing closing parenthesis near field (()"),
            ("(type not in", "Missing closing parenthesis near field (()"),
            ("(type in (page", "Missing closing parenthesis near field (()"),
            ("(type in (", "Missing closing parenthesis near field (()"),
            ("(type in (page,", "Missing closing parenthesis near field (()"),
            (
                "type = )",
                "Expecting a value for operator '=' after field 'type' but got ')'",
            ),
            ("(type = )", "Expecting a value for operator '=' after field 'type'"),
            ("((type = ))", "Expecting a value for operator '=' after field 'type'"),
            (
                "(type= ) and type=page",
                "Expecting a value for operator '=' after field 'type'",
            ),
            ("(type in )", "Expecting a value for operator 'in' after field 'type'"),
            ("(title ~ )", "Expecting a value for operator '~' after field 'title'"),
            (
                "(type = page) and type = )",
                "Expecting a value for operator '=' after field 'type' but got ')'",
            ),
            ("created>foo()", "Unable to find query function 'foo()'"),
            ("label = foo()", "Unable to find query function 'foo()'"),
            ("label = Foo()", "Unable to find query function 'Foo()'"),
            ("space.key = foo()", "Unable to find query function 'foo()'"),
            ("creator = foo()", "Unable to find query function 'foo()'"),
            ("label = foo(x)", "Unable to find query function 'foo(x)'"),
            ("label = foo(x, y)", "Unable to find query function 'foo(x,y)'"),
            ('label = foo("a b")', "Unable to find query function 'foo(\"a b\")'"),
            ("label = foo(select)", "Unable to find query function 'foo(select)'"),
            ("label = foo(-1)", _CQL_NOT_PARSED),
            ("type = and label = foo(-1)", _CQL_NOT_PARSED),
            ("type = and created > startOfMonth(-1)", _CQL_NOT_PARSED),
            ("space = currentSpace()", _CQL_CURRENT_SPACE),
            ("label = currentSpace()", _CQL_CURRENT_SPACE),
            ("space.key = currentSpace()", _CQL_CURRENT_SPACE),
            ("space.key in (currentSpace())", _CQL_CURRENT_SPACE),
            ("space.key in (x, currentSpace())", _CQL_CURRENT_SPACE),
            ('created > now("x")', "Invalid relative date : x"),
            ('label = now("x")', "Invalid relative date : x"),
            ('created > startOfDay("x")', "Invalid relative date : x"),
            ('created > endOfDay("x")', "Invalid relative date : x"),
            ('type = endOfDay("x")', "Invalid relative date : x"),
            ('created > now("a\'b")', "Invalid relative date : a'b"),
            ('space.key = now("a\'b")', "Invalid relative date : a'b"),
            ('created > now("1")', "Invalid relative date : 1"),
            ('created > now("+1")', "Invalid relative date : +1"),
            ('created > startOfDay("1")', "Invalid relative date : 1"),
            ('label = now("1")', "Invalid relative date : 1"),
            ('created > now("x1")', "Invalid relative date : x1"),
            ('created > now("1dd")', "Invalid relative date : 1dd"),
            ('created > now("1 d")', "Invalid relative date : 1 d"),
            ('created > now("2147483648d")', "Invalid relative date : 2147483648d"),
            ('created > now("9999999999d")', "Invalid relative date : 9999999999d"),
            ('created > now("3000000d")', _REFUSED),
            ('created > now("2147483647d")', _REFUSED),
            ('created > now("-2147483648d")', _REFUSED),
            ('created > now("2147483647h")', _REFUSED),
            ('created > now("2147483647w")', _REFUSED),
            ('created > now("2147483647M")', _REFUSED),
            ('created > now("292276967y")', _REFUSED),
            ('created > now("-292277080y")', _REFUSED),
            (f'created > now("{_days_from_today(10000, 1, 2)}d")', _REFUSED),
            (f'created > now("{_days_from_today(-9999, 10, 14)}d")', _REFUSED),
            ('created > now("\u20031d")', "Invalid relative date : \u20031d"),
            ('created > now("3000000d") and id = abc', _CQL_CONTENT_ID),
            ('id = abc and created > now("1x")', _CQL_CONTENT_ID),
            ('id = abc and created > now("")', _CQL_CONTENT_ID),
            ('id = abc and created > now("300000000y")', _CQL_CONTENT_ID),
            ('id = abc and created > now("2147483647y")', _CQL_CONTENT_ID),
            ('created > now("-1d", "x")', _CQL_NOT_PARSED),
            ("id in recentlyViewedContent()", _CQL_NOT_PARSED),
            ('label = currentUser("x")', _CQL_NOT_PARSED),
            ('id in recentlyViewedContent("x")', _CQL_NOT_PARSED),
            ("id in recentlyViewedContent(x)", "Invalid size limit : x"),
            ("id in recentlyViewedContent(1.5)", "Invalid size limit : 1.5"),
            ("id in recentlyViewedContent(5, x)", "Invalid offset : x"),
            ("id in recentlyViewedContent(5, 1.5)", "Invalid offset : 1.5"),
            ('id in recentlyViewedContent(5, " 6")', "Invalid offset :  6"),
            ("id in recentlyViewedContent(5, 2147483648)", "Invalid offset : 2147483648"),
            ('id in recentlyViewedContent(5, "-2147483649")', "Invalid offset : -2147483649"),
            ("id in recentlyViewedContent(5, 6, 7)", _CQL_NOT_PARSED),
            ("id in recentlyViewedContent(-1)", _CQL_NOT_PARSED),
            ("id in recentlyViewedContent(-1.5)", _CQL_NOT_PARSED),
            ("id in recentlyViewedContent(a.b)", "Invalid size limit : a.b"),
            ("id in recentlyViewedContent(x, 6)", "Invalid size limit : x"),
            ("id in recentlyViewedContent(5.)", "Invalid size limit : 5."),
            ("id in recentlyViewedContent(.5)", "Invalid size limit : .5"),
            (
                "type = and id in recentlyViewedContent(x)",
                "Expecting a value for operator '=' after field 'type'",
            ),
            (
                "id in recentlyViewedContent(x) and type =",
                "Expecting a value for operator '=' after field 'type'",
            ),
            (
                "id in recentlyViewedContent(x) and space = currentSpace()",
                "Invalid size limit : x",
            ),
            (
                "space = currentSpace() and id in recentlyViewedContent(x)",
                _CQL_CURRENT_SPACE,
            ),
            (
                'id in recentlyViewedContent(x) and created > now("x")',
                "Invalid size limit : x",
            ),
            (
                'created > now("x") and id in recentlyViewedContent(x)',
                "Invalid relative date : x",
            ),
            ("(label = foo()", _CQL_NOT_PARSED),
            ("(space = currentSpace()", _CQL_NOT_PARSED),
            ('(created > now("x")', _CQL_NOT_PARSED),
            ("(id in recentlyViewedContent()", _CQL_NOT_PARSED),
            ("((type = page)", _CQL_NOT_PARSED),
            ("((type = page) and type = page", _CQL_NOT_PARSED),
            ("(type = page and (type = page)", _CQL_NOT_PARSED),
            ("(type = page) and ((type = page)", _CQL_NOT_PARSED),
            ("((type = page) and type =", _CQL_NOT_PARSED),
            ("((type = and type = page)", _CQL_NOT_PARSED),
            ("((type = page) and (type =", _CQL_NOT_PARSED),
            ("(type in (page)", _CQL_NOT_PARSED),
            ("(type = page and type in (page)", _CQL_NOT_PARSED),
            ('(created > now("-1d")', _CQL_NOT_PARSED),
            ("(id in recentlyViewedContent(5)", _CQL_NOT_PARSED),
            ("(id in recentlyViewedContent(x)", _CQL_NOT_PARSED),
            ("(label = foo(x)", _CQL_NOT_PARSED),
            ('id in now("-1d")', _CQL_NOT_PARSED),
            ("label in currentUser()", _CQL_NOT_PARSED),
            ("id in currentContent()", _CQL_NOT_PARSED),
            ("id in currentSpace()", _CQL_NOT_PARSED),
            ("id in foo()", _CQL_NOT_PARSED),
            ("id in recentlyviewedcontent(5)", _CQL_NOT_PARSED),
            ("id in RECENTLYVIEWEDCONTENT(5)", _CQL_NOT_PARSED),
            ('space.key in now("-1d")', _CQL_NOT_PARSED),
            ("space.key in currentUser()", _CQL_NOT_PARSED),
            ("label = foo() and (type = page", "Unable to find query function 'foo()'"),
            ("label = foo() and type =", "Unable to find query function 'foo()'"),
            ("type = and label = foo()", "Expecting a value for operator '=' after field 'type'"),
            ('type = and created > now("-1d", "x")', _CQL_NOT_PARSED),
            ("type = and id in recentlyViewedContent()", _CQL_NOT_PARSED),
            ('type = and id in now("-1d")', _CQL_NOT_PARSED),
            ('foo = x and id in now("-1d")', _CQL_NOT_PARSED),
            ('id in now("-1d") and type =', _CQL_NOT_PARSED),
            (
                "space = currentSpace() or type =",
                "Expecting a value for operator '=' after field 'type'",
            ),
            ('space = currentSpace() or created > now("x")', _CQL_CURRENT_SPACE),
            ('created > now("x") or space = currentSpace()', "Invalid relative date : x"),
            (
                "space = currentSpace() and (type = page",
                "Missing closing parenthesis near field (()",
            ),
            ('label = foo() and title ~ "a\\"', "Unable to find query function 'foo()'"),
            ('title ~ "a\\" and label = foo()', "Unable to find query function 'foo()'"),
            ('space = currentSpace() and title ~ "a\\"', _CQL_CURRENT_SPACE),
            (
                'title ~ "a\\" and space = currentSpace()',
                'Escaped end quote in phrase query near : "a\\"',
            ),
            ('created > now("x") and title ~ "a\\"', "Invalid relative date : x"),
        ]
    ],
    # The refusals of `_cql_value_fault` in `backlot.routers.atlassian`, then a clause the search
    # service refuses (`_CQL_SEARCH_REFUSES`), answered with `_REFUSED`. The rows of two clauses pin
    # the order the refusals are answered in.
    *[
        (cql, 400, message)
        for cql, message in [
            *[
                (f"type {op} {value}", _cql_unsupported_type(named))
                for op in ("=", "!=")
                for value, named in [
                    ("x", "x"),
                    ('"x"', "x"),
                    ("1", "1"),
                    ('"2026-01-01"', "2026-01-01"),
                    ('""', ""),
                ]
            ],
            *[
                (f"type {op} ({value})", _cql_unsupported_type(named))
                for op in ("in", "not in")
                for value, named in [
                    ("x", "x"),
                    ('"x"', "x"),
                    ("1", "1"),
                    ('"2026-01-01"', "2026-01-01"),
                ]
            ],
            ("Type = Page", _cql_unsupported_type("Page")),
            ('type = "Page"', _cql_unsupported_type("Page")),
            ("type = 1.5", _cql_unsupported_type("1.5")),
            ("type in (page, Page, Blogpost)", _cql_unsupported_type("Page")),
            ("type in (Page, blogpost)", _cql_unsupported_type("Page")),
            ("type = currentContent()", _cql_unsupported_type("0")),
            ("type in (currentContent())", _cql_unsupported_type("0")),
            ('type = "pa\\ge"', _cql_unsupported_type("pa\\ge")),
            ('type = "pa\\"\\"ge"', _cql_unsupported_type('pa""ge')),
            *[
                (f"{field} {op} {value}", _CQL_CONTENT_ID)
                for field in ("ancestor", "container", "content", "id", "parent")
                for op in ("=", "!=")
                for value in ("x", '"x"', '"2026-01-01"', 'now("-1d")', "currentUser()")
            ],
            *[
                (f"{field} {op} ({value})", _CQL_CONTENT_ID)
                for field in ("ancestor", "container", "content", "id")
                for op in ("in", "not in")
                for value in ("x", '"x"', '"2026-01-01"', "currentUser()")
            ],
            ("id = 9223372036854775808", _CQL_CONTENT_ID),
            *[
                (f'{field} = "2294{escaped}69"', _CQL_CONTENT_ID)
                for field in ("id", "ancestor", "parent")
                for escaped in ('\\"\\"', "\\")
            ],
            ("filesize = 1.5", _CQL_FILESIZE + "1.5"),
            ("filesize = .5", _CQL_FILESIZE + ".5"),
            ("filesize = 9223372036854775808", _CQL_FILESIZE + "9223372036854775808"),
            *[
                (f"user {op} {value}", _CQL_USER_OPERATOR)
                for op in ("~", "!~")
                for value in ("x", '"x"', '"2026-01-01"', '""', 'now("-1d")', "currentUser()")
            ],
            ("USER ~ x", _CQL_USER_OPERATOR),
            *[
                (f'{field} != ""', _REFUSED)
                for field in (
                    "approvalStatus",
                    "embeddedProduct",
                    "fileExtension",
                    "generatedby",
                    "jsdCategoryId",
                    "jsdFeaturedInCategoryId",
                    "label",
                    "mediaType.description",
                    "pageStatus",
                    "publicLinkStatus",
                    "space.category",
                    "subtype",
                    "title",
                )
            ],
            *[
                (f'{field} = ""', _REFUSED)
                for field in ("jsdCategoryId", "jsdFeaturedInCategoryId")
            ],
            ('title = ""', _REFUSED),
            ("mediaType.description != 2026-01-01", _REFUSED),
            *[
                (f"{field} {op} {value}", _REFUSED)
                for field in ("mediaType.description", "space", "space.title")
                for op in ("~", "!~")
                for value in ('now("-1d")', "currentUser()")
            ],
            *[
                (f"siteSearch !~ {value}", _REFUSED)
                for value in ("x", '"x"', '"2026-01-01"', '""', 'now("-1d")', "currentUser()")
            ],
            (
                "type=Page and foo=bar",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, "
                "favourite, fileExtension",
            ),
            ('id=abc and created > now("x")', _CQL_CONTENT_ID),
            ('created > now("x") and id=abc', "Invalid relative date : x"),
            ("type=Page and id=abc", _cql_unsupported_type("Page")),
            ("id=abc and type=Page", _CQL_CONTENT_ID),
            ('title = "" and type=Page', _cql_unsupported_type("Page")),
            ('type=Page and title = ""', _cql_unsupported_type("Page")),
            ("user ~ x and type = Page", _CQL_USER_OPERATOR),
            ("type = Page and user ~ x", _cql_unsupported_type("Page")),
            ("id = abc and filesize = currentUser()", _CQL_CONTENT_ID),
            ("type = Page and id = 2026-01-01", _cql_unsupported_type("Page")),
            ('title = "" and created > now("x")', "Invalid relative date : x"),
            ('created > now("x") and title = ""', "Invalid relative date : x"),
            ("siteSearch !~ x and id = abc", _CQL_CONTENT_ID),
            ("id = 1.5 and type = page", _CQL_CONTENT_ID),
            ('id = abc and title ~ "a\\"', _CQL_CONTENT_ID),
            ('title ~ "a\\" and id = abc', 'Escaped end quote in phrase query near : "a\\"'),
            ('type = Page and title ~ "a\\"', _cql_unsupported_type("Page")),
            ('title = "" or title ~ x', _REFUSED),
        ]
    ],
    # A clause real refuses for its field, its operator or the shape of its value, as
    # `_cql_refusal` in `backlot.routers.atlassian` records it: an unknown field with up to
    # five suggestions in the order real offers them, a field with no operator, an operator the
    # field does not list, a value no shape reads, and a bare number or date after `~` or `!~`.
    # The multi-clause rows pin the order `_cql_refusal` answers them in.
    *[
        (cql, 400, message)
        for cql, message in [
            (
                "foo=bar",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo = x",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            ("x", "No field exists with the name: 'x'"),
            ("C", "No field exists with the name: 'C'"),
            ("Foo=bar", "No field exists with the name: 'Foo'"),
            (
                "c = x",
                "No field exists with the name: 'c' Did you mean one of : created, content, creator, container, contributor",
            ),
            (
                "cre = x",
                "No field exists with the name: 'cre' Did you mean one of : created, creator, creator.fullname, creator.accountid, content",
            ),
            (
                "craetor = x",
                "No field exists with the name: 'craetor' Did you mean one of : created, creator, creator.fullname, creator.accountid, content",
            ),
            (
                "cREA = x",
                "No field exists with the name: 'cREA' Did you mean one of : created, content, creator, container, contributor",
            ),
            (
                "contianer = x",
                "No field exists with the name: 'contianer' Did you mean one of : content, container, contributor, content.property, contributor.fullname",
            ),
            (
                "commentsbyuserq = x",
                "No field exists with the name: 'commentsbyuserq' Did you mean one of : commentsByUser, commentsByUser.fullname, commentsByUser.accountid, content, container",
            ),
            (
                "s = x",
                "No field exists with the name: 's' Did you mean one of : space, subtype, space.key, siteSearch, space.type",
            ),
            (
                "sitesearc = x",
                "No field exists with the name: 'sitesearc' Did you mean one of : siteSearch, space, subtype, space.key, space.type",
            ),
            (
                "lastmod = x",
                "No field exists with the name: 'lastmod' Did you mean one of : lastmodified, lastModifier, lastModifier.fullname, lastModifier.accountid, label",
            ),
            (
                "mentio = x",
                "No field exists with the name: 'mentio' Did you mean one of : mention, mention.fullname, mention.accountid, mediaType.description, macro",
            ),
            (
                "ti = x",
                "No field exists with the name: 'ti' Did you mean one of : title, type, text",
            ),
            (
                "title",
                "Expecting operator for field 'title', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "type",
                "Expecting operator for field 'type', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type page",
                "Expecting operator for field 'type', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type=page and title",
                "Expecting operator for field 'title', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                'text ~ "the" and title ~ "type=blogpost" and title',
                "Expecting operator for field 'title', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                'text ~ "the" and text ~ "id=7681443" and title',
                "Expecting operator for field 'title', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "created",
                "Expecting operator for field 'created', supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "content.property",
                "Expecting operator for field 'content.property', supported operators are : ",
            ),
            ("currentUser()", _CQL_NOT_PARSED),
            ("title is null", _CQL_NOT_PARSED),
            (
                "ancestor ~ x",
                "Operator '~' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus ~ x",
                "Operator '~' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator ~ x",
                "Operator '~' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.fullname = 1",
                "Operator '=' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname in (x)",
                "Operator 'in' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname not in (x)",
                "Operator 'notin' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "content.property in (x)",
                "Operator 'in' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "created ~ x",
                "Operator '~' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "created in (2026-01-01)",
                "Operator 'in' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastmodified in (2026-01-01)",
                "Operator 'in' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "embeddedProduct > 1",
                "Operator '>' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite ~ x",
                "Operator '~' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "filesize ~ x",
                "Operator '~' is not supported for field 'filesize'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "filesize in (1)",
                "Operator 'in' is not supported for field 'filesize'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "hasDecision ~ x",
                "Operator '~' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId ~ x",
                "Operator '~' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label > 1",
                "Operator '>' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro > 1",
                "Operator '>' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mediaType.description > 1",
                "Operator '>' is not supported for field 'mediaType.description'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "parent ~ x",
                "Operator '~' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "siteSearch in (x)",
                "Operator 'in' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "space > 1",
                "Operator '>' is not supported for field 'space'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "space.title > 1",
                "Operator '>' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "text in (x)",
                "Operator 'in' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text not in (x)",
                "Operator 'notin' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "title > 1",
                "Operator '>' is not supported for field 'title'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "type ~ x",
                "Operator '~' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                'type > "2026-01-01"',
                "Operator '>' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type > 1",
                "Operator '>' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user > 1",
                "Operator '>' is not supported for field 'user'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            ("type > x", _CQL_NOT_PARSED),
            ('type > "x"', _CQL_NOT_PARSED),
            ('type > ""', _CQL_NOT_PARSED),
            ("label > page", _CQL_NOT_PARSED),
            ("ancestor > x", _CQL_NOT_PARSED),
            ("text > x", _CQL_NOT_PARSED),
            ("user > x", _CQL_NOT_PARSED),
            ("space > x", _CQL_NOT_PARSED),
            ('title > "Guide"', _CQL_NOT_PARSED),
            ("creator.fullname = x", _CQL_NOT_PARSED),
            ('creator.fullname = "x"', _CQL_NOT_PARSED),
            ('creator.fullname = ""', _CQL_NOT_PARSED),
            ("text = x", _CQL_NOT_PARSED),
            ('text = ""', _CQL_NOT_PARSED),
            ("siteSearch = x", _CQL_NOT_PARSED),
            ("space.title = x", _CQL_NOT_PARSED),
            ("content.property = x", _CQL_NOT_PARSED),
            ("created = x", _CQL_NOT_PARSED),
            ('created = "x"', _CQL_NOT_PARSED),
            ('created = ""', _CQL_NOT_PARSED),
            ("filesize = x", _CQL_NOT_PARSED),
            ('filesize = "x"', _CQL_NOT_PARSED),
            ('filesize = ""', _CQL_NOT_PARSED),
            ('created > "x"', _CQL_NOT_PARSED),
            ('created > "2026-02-30"', _CQL_NOT_PARSED),
            ('created > "10/09/2026"', _CQL_NOT_PARSED),
            (
                "user ~ 1",
                "Expecting a value for operator '~' after field 'user' but got '1'",
            ),
            (
                "user ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'user' but got '2026-01-01'",
            ),
            (
                "title ~ 1",
                "Expecting a value for operator '~' after field 'title' but got '1'",
            ),
            (
                "type ~ 1",
                "Expecting a value for operator '~' after field 'type' but got '1'",
            ),
            (
                "label ~ 1",
                "Expecting a value for operator '~' after field 'label' but got '1'",
            ),
            (
                "space ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'space' but got '2026-01-01'",
            ),
            (
                "id !~ 1",
                "Expecting a value for operator '!~' after field 'id' but got '1'",
            ),
            (
                "text !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'text' but got '2026-01-01'",
            ),
            (
                "created ~ 1",
                "Expecting a value for operator '~' after field 'created' but got '1'",
            ),
            (
                "type=page and foo=bar",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo=bar and type=page",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "(foo=bar)",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "type=page and not foo=bar",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "type=page or foo=bar",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "a = x",
                "No field exists with the name: 'a' Did you mean one of : ancestor, approvalStatus",
            ),
            (
                "ponies = x",
                "No field exists with the name: 'ponies' Did you mean one of : parent, pageStatus, publicLinkStatus",
            ),
            ("Cre = x", "No field exists with the name: 'Cre'"),
            ("S = x", "No field exists with the name: 'S'"),
            ("T = x", "No field exists with the name: 'T'"),
            (
                "ancestor",
                "Expecting operator for field 'ancestor', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus",
                "Expecting operator for field 'approvalStatus', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content",
                "Expecting operator for field 'content', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator",
                "Expecting operator for field 'creator', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container",
                "Expecting operator for field 'container', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor",
                "Expecting operator for field 'contributor', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser",
                "Expecting operator for field 'commentsByUser', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.fullname",
                "Expecting operator for field 'creator.fullname', supported operators are : ~, !~",
            ),
            (
                "creator.accountid",
                "Expecting operator for field 'creator.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.fullname",
                "Expecting operator for field 'contributor.fullname', supported operators are : ~, !~",
            ),
            (
                "contributor.accountid",
                "Expecting operator for field 'contributor.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.fullname",
                "Expecting operator for field 'commentsByUser.fullname', supported operators are : ~, !~",
            ),
            (
                "commentsByUser.accountid",
                "Expecting operator for field 'commentsByUser.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct",
                "Expecting operator for field 'embeddedProduct', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite",
                "Expecting operator for field 'favorite', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "filesize",
                "Expecting operator for field 'filesize', supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "favourite",
                "Expecting operator for field 'favourite', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension",
                "Expecting operator for field 'fileExtension', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby",
                "Expecting operator for field 'generatedby', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision",
                "Expecting operator for field 'hasDecision', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id",
                "Expecting operator for field 'id', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified",
                "Expecting operator for field 'isVerified', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId",
                "Expecting operator for field 'jsdCategoryId', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId",
                "Expecting operator for field 'jsdFeaturedInCategoryId', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label",
                "Expecting operator for field 'label', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastmodified",
                "Expecting operator for field 'lastmodified', supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastModifier",
                "Expecting operator for field 'lastModifier', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.fullname",
                "Expecting operator for field 'lastModifier.fullname', supported operators are : ~, !~",
            ),
            (
                "lastModifier.accountid",
                "Expecting operator for field 'lastModifier.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro",
                "Expecting operator for field 'macro', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention",
                "Expecting operator for field 'mention', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.fullname",
                "Expecting operator for field 'mention.fullname', supported operators are : ~, !~",
            ),
            (
                "mention.accountid",
                "Expecting operator for field 'mention.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mediaType.description",
                "Expecting operator for field 'mediaType.description', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "owner",
                "Expecting operator for field 'owner', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.fullname",
                "Expecting operator for field 'owner.fullname', supported operators are : ~, !~",
            ),
            (
                "owner.accountid",
                "Expecting operator for field 'owner.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent",
                "Expecting operator for field 'parent', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus",
                "Expecting operator for field 'pageStatus', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus",
                "Expecting operator for field 'publicLinkStatus', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space",
                "Expecting operator for field 'space', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "subtype",
                "Expecting operator for field 'subtype', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key",
                "Expecting operator for field 'space.key', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "siteSearch",
                "Expecting operator for field 'siteSearch', supported operators are : ~, !~",
            ),
            (
                "space.type",
                "Expecting operator for field 'space.type', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.title",
                "Expecting operator for field 'space.title', supported operators are : ~, !~",
            ),
            (
                "space.category",
                "Expecting operator for field 'space.category', supported operators are : =, !=, IN, NOT IN",
            ),
            ("text", "Expecting operator for field 'text', supported operators are : ~, !~"),
            (
                "user",
                "Expecting operator for field 'user', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "user.fullname",
                "Expecting operator for field 'user.fullname', supported operators are : ~, !~",
            ),
            (
                "user.accountid",
                "Expecting operator for field 'user.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher",
                "Expecting operator for field 'watcher', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.fullname",
                "Expecting operator for field 'watcher.fullname', supported operators are : ~, !~",
            ),
            (
                "watcher.accountid",
                "Expecting operator for field 'watcher.accountid', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "ancestor !~ x",
                "Operator '!~' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "ancestor > 1",
                "Operator '>' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "ancestor >= 1",
                "Operator '>=' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "ancestor < 1",
                "Operator '<' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "ancestor <= 1",
                "Operator '<=' is not supported for field 'ancestor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus !~ x",
                "Operator '!~' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus > 1",
                "Operator '>' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus >= 1",
                "Operator '>=' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus < 1",
                "Operator '<' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "approvalStatus <= 1",
                "Operator '<=' is not supported for field 'approvalStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "created !~ x",
                "Operator '!~' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "created in (x)",
                "Operator 'in' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "created not in (x)",
                "Operator 'notin' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "content ~ x",
                "Operator '~' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content !~ x",
                "Operator '!~' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content > 1",
                "Operator '>' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content >= 1",
                "Operator '>=' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content < 1",
                "Operator '<' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "content <= 1",
                "Operator '<=' is not supported for field 'content'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator !~ x",
                "Operator '!~' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator > 1",
                "Operator '>' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator >= 1",
                "Operator '>=' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator < 1",
                "Operator '<' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator <= 1",
                "Operator '<=' is not supported for field 'creator'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container ~ x",
                "Operator '~' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container !~ x",
                "Operator '!~' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container > 1",
                "Operator '>' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container >= 1",
                "Operator '>=' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container < 1",
                "Operator '<' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "container <= 1",
                "Operator '<=' is not supported for field 'container'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor ~ x",
                "Operator '~' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor !~ x",
                "Operator '!~' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor > 1",
                "Operator '>' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor >= 1",
                "Operator '>=' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor < 1",
                "Operator '<' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor <= 1",
                "Operator '<=' is not supported for field 'contributor'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser ~ x",
                "Operator '~' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser !~ x",
                "Operator '!~' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser > 1",
                "Operator '>' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser >= 1",
                "Operator '>=' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser < 1",
                "Operator '<' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser <= 1",
                "Operator '<=' is not supported for field 'commentsByUser'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.fullname != 1",
                "Operator '!=' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname > 1",
                "Operator '>' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname >= 1",
                "Operator '>=' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname < 1",
                "Operator '<' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname <= 1",
                "Operator '<=' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "creator.fullname not in (x)",
                "Operator 'notin' is not supported for field 'creator.fullname'. Supported operators are : ~, !~",
            ),
            (
                "content.property = 1",
                "Operator '=' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property != 1",
                "Operator '!=' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property ~ x",
                "Operator '~' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property !~ x",
                "Operator '!~' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property > 1",
                "Operator '>' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property >= 1",
                "Operator '>=' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property < 1",
                "Operator '<' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property <= 1",
                "Operator '<=' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "content.property not in (x)",
                "Operator 'notin' is not supported for field 'content.property'. Supported operators are : ",
            ),
            (
                "creator.accountid ~ x",
                "Operator '~' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.accountid !~ x",
                "Operator '!~' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.accountid > 1",
                "Operator '>' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.accountid >= 1",
                "Operator '>=' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.accountid < 1",
                "Operator '<' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "creator.accountid <= 1",
                "Operator '<=' is not supported for field 'creator.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.fullname = 1",
                "Operator '=' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname != 1",
                "Operator '!=' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname > 1",
                "Operator '>' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname >= 1",
                "Operator '>=' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname < 1",
                "Operator '<' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname <= 1",
                "Operator '<=' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname in (x)",
                "Operator 'in' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.fullname not in (x)",
                "Operator 'notin' is not supported for field 'contributor.fullname'. Supported operators are : ~, !~",
            ),
            (
                "contributor.accountid ~ x",
                "Operator '~' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.accountid !~ x",
                "Operator '!~' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.accountid > 1",
                "Operator '>' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.accountid >= 1",
                "Operator '>=' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.accountid < 1",
                "Operator '<' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "contributor.accountid <= 1",
                "Operator '<=' is not supported for field 'contributor.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.fullname = 1",
                "Operator '=' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname != 1",
                "Operator '!=' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname > 1",
                "Operator '>' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname >= 1",
                "Operator '>=' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname < 1",
                "Operator '<' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname <= 1",
                "Operator '<=' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname in (x)",
                "Operator 'in' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.fullname not in (x)",
                "Operator 'notin' is not supported for field 'commentsByUser.fullname'. Supported operators are : ~, !~",
            ),
            (
                "commentsByUser.accountid ~ x",
                "Operator '~' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.accountid !~ x",
                "Operator '!~' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.accountid > 1",
                "Operator '>' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.accountid >= 1",
                "Operator '>=' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.accountid < 1",
                "Operator '<' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "commentsByUser.accountid <= 1",
                "Operator '<=' is not supported for field 'commentsByUser.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct ~ x",
                "Operator '~' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct !~ x",
                "Operator '!~' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct >= 1",
                "Operator '>=' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct < 1",
                "Operator '<' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "embeddedProduct <= 1",
                "Operator '<=' is not supported for field 'embeddedProduct'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite !~ x",
                "Operator '!~' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite > 1",
                "Operator '>' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite >= 1",
                "Operator '>=' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite < 1",
                "Operator '<' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favorite <= 1",
                "Operator '<=' is not supported for field 'favorite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "filesize !~ x",
                "Operator '!~' is not supported for field 'filesize'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "filesize in (x)",
                "Operator 'in' is not supported for field 'filesize'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "filesize not in (x)",
                "Operator 'notin' is not supported for field 'filesize'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "favourite ~ x",
                "Operator '~' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favourite !~ x",
                "Operator '!~' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favourite > 1",
                "Operator '>' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favourite >= 1",
                "Operator '>=' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favourite < 1",
                "Operator '<' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "favourite <= 1",
                "Operator '<=' is not supported for field 'favourite'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension ~ x",
                "Operator '~' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension !~ x",
                "Operator '!~' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension > 1",
                "Operator '>' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension >= 1",
                "Operator '>=' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension < 1",
                "Operator '<' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "fileExtension <= 1",
                "Operator '<=' is not supported for field 'fileExtension'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby ~ x",
                "Operator '~' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby !~ x",
                "Operator '!~' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby > 1",
                "Operator '>' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby >= 1",
                "Operator '>=' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby < 1",
                "Operator '<' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "generatedby <= 1",
                "Operator '<=' is not supported for field 'generatedby'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision !~ x",
                "Operator '!~' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision > 1",
                "Operator '>' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision >= 1",
                "Operator '>=' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision < 1",
                "Operator '<' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "hasDecision <= 1",
                "Operator '<=' is not supported for field 'hasDecision'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id ~ x",
                "Operator '~' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id !~ x",
                "Operator '!~' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id > 1",
                "Operator '>' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id >= 1",
                "Operator '>=' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id < 1",
                "Operator '<' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "id <= 1",
                "Operator '<=' is not supported for field 'id'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified ~ x",
                "Operator '~' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified !~ x",
                "Operator '!~' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified > 1",
                "Operator '>' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified >= 1",
                "Operator '>=' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified < 1",
                "Operator '<' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "isVerified <= 1",
                "Operator '<=' is not supported for field 'isVerified'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId !~ x",
                "Operator '!~' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId > 1",
                "Operator '>' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId >= 1",
                "Operator '>=' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId < 1",
                "Operator '<' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdCategoryId <= 1",
                "Operator '<=' is not supported for field 'jsdCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId ~ x",
                "Operator '~' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId !~ x",
                "Operator '!~' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId > 1",
                "Operator '>' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId >= 1",
                "Operator '>=' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId < 1",
                "Operator '<' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "jsdFeaturedInCategoryId <= 1",
                "Operator '<=' is not supported for field 'jsdFeaturedInCategoryId'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label ~ x",
                "Operator '~' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label !~ x",
                "Operator '!~' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label >= 1",
                "Operator '>=' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label < 1",
                "Operator '<' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "label <= 1",
                "Operator '<=' is not supported for field 'label'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastmodified ~ x",
                "Operator '~' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastmodified !~ x",
                "Operator '!~' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastmodified in (x)",
                "Operator 'in' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastmodified not in (x)",
                "Operator 'notin' is not supported for field 'lastmodified'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "lastModifier ~ x",
                "Operator '~' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier !~ x",
                "Operator '!~' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier > 1",
                "Operator '>' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier >= 1",
                "Operator '>=' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier < 1",
                "Operator '<' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier <= 1",
                "Operator '<=' is not supported for field 'lastModifier'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.fullname = 1",
                "Operator '=' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname != 1",
                "Operator '!=' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname > 1",
                "Operator '>' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname >= 1",
                "Operator '>=' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname < 1",
                "Operator '<' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname <= 1",
                "Operator '<=' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname in (x)",
                "Operator 'in' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.fullname not in (x)",
                "Operator 'notin' is not supported for field 'lastModifier.fullname'. Supported operators are : ~, !~",
            ),
            (
                "lastModifier.accountid ~ x",
                "Operator '~' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.accountid !~ x",
                "Operator '!~' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.accountid > 1",
                "Operator '>' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.accountid >= 1",
                "Operator '>=' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.accountid < 1",
                "Operator '<' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "lastModifier.accountid <= 1",
                "Operator '<=' is not supported for field 'lastModifier.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro ~ x",
                "Operator '~' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro !~ x",
                "Operator '!~' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro >= 1",
                "Operator '>=' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro < 1",
                "Operator '<' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "macro <= 1",
                "Operator '<=' is not supported for field 'macro'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention ~ x",
                "Operator '~' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention !~ x",
                "Operator '!~' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention > 1",
                "Operator '>' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention >= 1",
                "Operator '>=' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention < 1",
                "Operator '<' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention <= 1",
                "Operator '<=' is not supported for field 'mention'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.fullname = 1",
                "Operator '=' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname != 1",
                "Operator '!=' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname > 1",
                "Operator '>' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname >= 1",
                "Operator '>=' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname < 1",
                "Operator '<' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname <= 1",
                "Operator '<=' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname in (x)",
                "Operator 'in' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.fullname not in (x)",
                "Operator 'notin' is not supported for field 'mention.fullname'. Supported operators are : ~, !~",
            ),
            (
                "mention.accountid ~ x",
                "Operator '~' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.accountid !~ x",
                "Operator '!~' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.accountid > 1",
                "Operator '>' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.accountid >= 1",
                "Operator '>=' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.accountid < 1",
                "Operator '<' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mention.accountid <= 1",
                "Operator '<=' is not supported for field 'mention.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "mediaType.description >= 1",
                "Operator '>=' is not supported for field 'mediaType.description'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "mediaType.description < 1",
                "Operator '<' is not supported for field 'mediaType.description'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "mediaType.description <= 1",
                "Operator '<=' is not supported for field 'mediaType.description'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "owner ~ x",
                "Operator '~' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner !~ x",
                "Operator '!~' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner > 1",
                "Operator '>' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner >= 1",
                "Operator '>=' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner < 1",
                "Operator '<' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner <= 1",
                "Operator '<=' is not supported for field 'owner'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.fullname = 1",
                "Operator '=' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname != 1",
                "Operator '!=' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname > 1",
                "Operator '>' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname >= 1",
                "Operator '>=' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname < 1",
                "Operator '<' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname <= 1",
                "Operator '<=' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname in (x)",
                "Operator 'in' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.fullname not in (x)",
                "Operator 'notin' is not supported for field 'owner.fullname'. Supported operators are : ~, !~",
            ),
            (
                "owner.accountid ~ x",
                "Operator '~' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.accountid !~ x",
                "Operator '!~' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.accountid > 1",
                "Operator '>' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.accountid >= 1",
                "Operator '>=' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.accountid < 1",
                "Operator '<' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "owner.accountid <= 1",
                "Operator '<=' is not supported for field 'owner.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent !~ x",
                "Operator '!~' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent > 1",
                "Operator '>' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent >= 1",
                "Operator '>=' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent < 1",
                "Operator '<' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "parent <= 1",
                "Operator '<=' is not supported for field 'parent'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus ~ x",
                "Operator '~' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus !~ x",
                "Operator '!~' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus > 1",
                "Operator '>' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus >= 1",
                "Operator '>=' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus < 1",
                "Operator '<' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "pageStatus <= 1",
                "Operator '<=' is not supported for field 'pageStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus ~ x",
                "Operator '~' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus !~ x",
                "Operator '!~' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus > 1",
                "Operator '>' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus >= 1",
                "Operator '>=' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus < 1",
                "Operator '<' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "publicLinkStatus <= 1",
                "Operator '<=' is not supported for field 'publicLinkStatus'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space >= 1",
                "Operator '>=' is not supported for field 'space'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "space < 1",
                "Operator '<' is not supported for field 'space'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "space <= 1",
                "Operator '<=' is not supported for field 'space'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "subtype ~ x",
                "Operator '~' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "subtype !~ x",
                "Operator '!~' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "subtype > 1",
                "Operator '>' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "subtype >= 1",
                "Operator '>=' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "subtype < 1",
                "Operator '<' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "subtype <= 1",
                "Operator '<=' is not supported for field 'subtype'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key ~ x",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key !~ x",
                "Operator '!~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key > 1",
                "Operator '>' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key >= 1",
                "Operator '>=' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key < 1",
                "Operator '<' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key <= 1",
                "Operator '<=' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "siteSearch = 1",
                "Operator '=' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch != 1",
                "Operator '!=' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch > 1",
                "Operator '>' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch >= 1",
                "Operator '>=' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch < 1",
                "Operator '<' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch <= 1",
                "Operator '<=' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "siteSearch not in (x)",
                "Operator 'notin' is not supported for field 'siteSearch'. Supported operators are : ~, !~",
            ),
            (
                "space.type ~ x",
                "Operator '~' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.type !~ x",
                "Operator '!~' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.type > 1",
                "Operator '>' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.type >= 1",
                "Operator '>=' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.type < 1",
                "Operator '<' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.type <= 1",
                "Operator '<=' is not supported for field 'space.type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.title = 1",
                "Operator '=' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title != 1",
                "Operator '!=' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title >= 1",
                "Operator '>=' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title < 1",
                "Operator '<' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title <= 1",
                "Operator '<=' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title in (x)",
                "Operator 'in' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.title not in (x)",
                "Operator 'notin' is not supported for field 'space.title'. Supported operators are : ~, !~",
            ),
            (
                "space.category ~ x",
                "Operator '~' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.category !~ x",
                "Operator '!~' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.category > 1",
                "Operator '>' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.category >= 1",
                "Operator '>=' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.category < 1",
                "Operator '<' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.category <= 1",
                "Operator '<=' is not supported for field 'space.category'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type !~ x",
                "Operator '!~' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type >= 1",
                "Operator '>=' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type < 1",
                "Operator '<' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type <= 1",
                "Operator '<=' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "text = 1",
                "Operator '=' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text != 1",
                "Operator '!=' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text > 1",
                "Operator '>' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text >= 1",
                "Operator '>=' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text < 1",
                "Operator '<' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "text <= 1",
                "Operator '<=' is not supported for field 'text'. Supported operators are : ~, !~",
            ),
            (
                "title >= 1",
                "Operator '>=' is not supported for field 'title'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "title < 1",
                "Operator '<' is not supported for field 'title'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "title <= 1",
                "Operator '<=' is not supported for field 'title'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "user >= 1",
                "Operator '>=' is not supported for field 'user'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "user < 1",
                "Operator '<' is not supported for field 'user'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "user <= 1",
                "Operator '<=' is not supported for field 'user'. Supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "user.fullname = 1",
                "Operator '=' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname != 1",
                "Operator '!=' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname > 1",
                "Operator '>' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname >= 1",
                "Operator '>=' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname < 1",
                "Operator '<' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname <= 1",
                "Operator '<=' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname in (x)",
                "Operator 'in' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.fullname not in (x)",
                "Operator 'notin' is not supported for field 'user.fullname'. Supported operators are : ~, !~",
            ),
            (
                "user.accountid ~ x",
                "Operator '~' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user.accountid !~ x",
                "Operator '!~' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user.accountid > 1",
                "Operator '>' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user.accountid >= 1",
                "Operator '>=' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user.accountid < 1",
                "Operator '<' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user.accountid <= 1",
                "Operator '<=' is not supported for field 'user.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher ~ x",
                "Operator '~' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher !~ x",
                "Operator '!~' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher > 1",
                "Operator '>' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher >= 1",
                "Operator '>=' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher < 1",
                "Operator '<' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher <= 1",
                "Operator '<=' is not supported for field 'watcher'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.fullname = 1",
                "Operator '=' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname != 1",
                "Operator '!=' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname > 1",
                "Operator '>' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname >= 1",
                "Operator '>=' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname < 1",
                "Operator '<' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname <= 1",
                "Operator '<=' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.fullname in (x)",
                "Operator 'in' is not supported for field 'watcher.fullname'. Supported operators are : ~, !~",
            ),
            (
                "watcher.accountid ~ x",
                "Operator '~' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.accountid !~ x",
                "Operator '!~' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.accountid > 1",
                "Operator '>' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.accountid >= 1",
                "Operator '>=' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.accountid < 1",
                "Operator '<' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "watcher.accountid <= 1",
                "Operator '<=' is not supported for field 'watcher.accountid'. Supported operators are : =, !=, IN, NOT IN",
            ),
            ('ancestor > "x"', _CQL_NOT_PARSED),
            ('ancestor > ""', _CQL_NOT_PARSED),
            ("approvalStatus > x", _CQL_NOT_PARSED),
            ('approvalStatus > "x"', _CQL_NOT_PARSED),
            ('approvalStatus > ""', _CQL_NOT_PARSED),
            ("commentsByUser > x", _CQL_NOT_PARSED),
            ('commentsByUser > "x"', _CQL_NOT_PARSED),
            ('commentsByUser > ""', _CQL_NOT_PARSED),
            ("commentsByUser.fullname > x", _CQL_NOT_PARSED),
            ('commentsByUser.fullname > "x"', _CQL_NOT_PARSED),
            ('commentsByUser.fullname > ""', _CQL_NOT_PARSED),
            ("commentsByUser.fullname = x", _CQL_NOT_PARSED),
            ('commentsByUser.fullname = "x"', _CQL_NOT_PARSED),
            ('commentsByUser.fullname = ""', _CQL_NOT_PARSED),
            ("commentsByUser.fullname != x", _CQL_NOT_PARSED),
            ("content.property > x", _CQL_NOT_PARSED),
            ('content.property > "x"', _CQL_NOT_PARSED),
            ('content.property > ""', _CQL_NOT_PARSED),
            ('content.property = "x"', _CQL_NOT_PARSED),
            ('content.property = ""', _CQL_NOT_PARSED),
            ("content.property != x", _CQL_NOT_PARSED),
            ("created > x", _CQL_NOT_PARSED),
            ('created > ""', _CQL_NOT_PARSED),
            ("created != x", _CQL_NOT_PARSED),
            ("embeddedProduct > x", _CQL_NOT_PARSED),
            ('embeddedProduct > "x"', _CQL_NOT_PARSED),
            ('embeddedProduct > ""', _CQL_NOT_PARSED),
            ("favorite > x", _CQL_NOT_PARSED),
            ('favorite > "x"', _CQL_NOT_PARSED),
            ('favorite > ""', _CQL_NOT_PARSED),
            ("filesize > x", _CQL_NOT_PARSED),
            ('filesize > "x"', _CQL_NOT_PARSED),
            ('filesize > ""', _CQL_NOT_PARSED),
            ("filesize != x", _CQL_NOT_PARSED),
            ("hasDecision > x", _CQL_NOT_PARSED),
            ('hasDecision > "x"', _CQL_NOT_PARSED),
            ('hasDecision > ""', _CQL_NOT_PARSED),
            ("jsdCategoryId > x", _CQL_NOT_PARSED),
            ('jsdCategoryId > "x"', _CQL_NOT_PARSED),
            ('jsdCategoryId > ""', _CQL_NOT_PARSED),
            ("label > x", _CQL_NOT_PARSED),
            ('label > "x"', _CQL_NOT_PARSED),
            ('label > ""', _CQL_NOT_PARSED),
            ("macro > x", _CQL_NOT_PARSED),
            ('macro > "x"', _CQL_NOT_PARSED),
            ('macro > ""', _CQL_NOT_PARSED),
            ("mediaType.description > x", _CQL_NOT_PARSED),
            ('mediaType.description > "x"', _CQL_NOT_PARSED),
            ('mediaType.description > ""', _CQL_NOT_PARSED),
            ("parent > x", _CQL_NOT_PARSED),
            ('parent > "x"', _CQL_NOT_PARSED),
            ('parent > ""', _CQL_NOT_PARSED),
            ("siteSearch > x", _CQL_NOT_PARSED),
            ('siteSearch > "x"', _CQL_NOT_PARSED),
            ('siteSearch > ""', _CQL_NOT_PARSED),
            ('siteSearch = "x"', _CQL_NOT_PARSED),
            ('siteSearch = ""', _CQL_NOT_PARSED),
            ("siteSearch != x", _CQL_NOT_PARSED),
            ('space > "x"', _CQL_NOT_PARSED),
            ('space > ""', _CQL_NOT_PARSED),
            ("space.title > x", _CQL_NOT_PARSED),
            ('space.title > "x"', _CQL_NOT_PARSED),
            ('space.title > ""', _CQL_NOT_PARSED),
            ('space.title = "x"', _CQL_NOT_PARSED),
            ('space.title = ""', _CQL_NOT_PARSED),
            ("space.title != x", _CQL_NOT_PARSED),
            ('text > "x"', _CQL_NOT_PARSED),
            ('text > ""', _CQL_NOT_PARSED),
            ('text = "x"', _CQL_NOT_PARSED),
            ("text != x", _CQL_NOT_PARSED),
            ("title > x", _CQL_NOT_PARSED),
            ('title > "x"', _CQL_NOT_PARSED),
            ('title > ""', _CQL_NOT_PARSED),
            ('user > "x"', _CQL_NOT_PARSED),
            ('user > ""', _CQL_NOT_PARSED),
            (
                "ancestor ~ 1",
                "Expecting a value for operator '~' after field 'ancestor' but got '1'",
            ),
            (
                "ancestor ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'ancestor' but got '2026-01-01'",
            ),
            (
                "ancestor !~ 1",
                "Expecting a value for operator '!~' after field 'ancestor' but got '1'",
            ),
            (
                "ancestor !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'ancestor' but got '2026-01-01'",
            ),
            (
                "approvalStatus ~ 1",
                "Expecting a value for operator '~' after field 'approvalStatus' but got '1'",
            ),
            (
                "approvalStatus ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'approvalStatus' but got '2026-01-01'",
            ),
            (
                "approvalStatus !~ 1",
                "Expecting a value for operator '!~' after field 'approvalStatus' but got '1'",
            ),
            (
                "approvalStatus !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'approvalStatus' but got '2026-01-01'",
            ),
            (
                "commentsByUser ~ 1",
                "Expecting a value for operator '~' after field 'commentsByUser' but got '1'",
            ),
            (
                "commentsByUser ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'commentsByUser' but got '2026-01-01'",
            ),
            (
                "commentsByUser !~ 1",
                "Expecting a value for operator '!~' after field 'commentsByUser' but got '1'",
            ),
            (
                "commentsByUser !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'commentsByUser' but got '2026-01-01'",
            ),
            (
                "commentsByUser.fullname ~ 1",
                "Expecting a value for operator '~' after field 'commentsByUser.fullname' but got '1'",
            ),
            (
                "commentsByUser.fullname ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'commentsByUser.fullname' but got '2026-01-01'",
            ),
            (
                "commentsByUser.fullname !~ 1",
                "Expecting a value for operator '!~' after field 'commentsByUser.fullname' but got '1'",
            ),
            (
                "commentsByUser.fullname !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'commentsByUser.fullname' but got '2026-01-01'",
            ),
            (
                "content.property ~ 1",
                "Expecting a value for operator '~' after field 'content.property' but got '1'",
            ),
            (
                "content.property ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'content.property' but got '2026-01-01'",
            ),
            (
                "content.property !~ 1",
                "Expecting a value for operator '!~' after field 'content.property' but got '1'",
            ),
            (
                "content.property !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'content.property' but got '2026-01-01'",
            ),
            (
                "created ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'created' but got '2026-01-01'",
            ),
            (
                "created !~ 1",
                "Expecting a value for operator '!~' after field 'created' but got '1'",
            ),
            (
                "created !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'created' but got '2026-01-01'",
            ),
            (
                "embeddedProduct ~ 1",
                "Expecting a value for operator '~' after field 'embeddedProduct' but got '1'",
            ),
            (
                "embeddedProduct ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'embeddedProduct' but got '2026-01-01'",
            ),
            (
                "embeddedProduct !~ 1",
                "Expecting a value for operator '!~' after field 'embeddedProduct' but got '1'",
            ),
            (
                "embeddedProduct !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'embeddedProduct' but got '2026-01-01'",
            ),
            (
                "favorite ~ 1",
                "Expecting a value for operator '~' after field 'favorite' but got '1'",
            ),
            (
                "favorite ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'favorite' but got '2026-01-01'",
            ),
            (
                "favorite !~ 1",
                "Expecting a value for operator '!~' after field 'favorite' but got '1'",
            ),
            (
                "favorite !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'favorite' but got '2026-01-01'",
            ),
            (
                "filesize ~ 1",
                "Expecting a value for operator '~' after field 'filesize' but got '1'",
            ),
            (
                "filesize ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'filesize' but got '2026-01-01'",
            ),
            (
                "filesize !~ 1",
                "Expecting a value for operator '!~' after field 'filesize' but got '1'",
            ),
            (
                "filesize !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'filesize' but got '2026-01-01'",
            ),
            (
                "hasDecision ~ 1",
                "Expecting a value for operator '~' after field 'hasDecision' but got '1'",
            ),
            (
                "hasDecision ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'hasDecision' but got '2026-01-01'",
            ),
            (
                "hasDecision !~ 1",
                "Expecting a value for operator '!~' after field 'hasDecision' but got '1'",
            ),
            (
                "hasDecision !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'hasDecision' but got '2026-01-01'",
            ),
            (
                "jsdCategoryId ~ 1",
                "Expecting a value for operator '~' after field 'jsdCategoryId' but got '1'",
            ),
            (
                "jsdCategoryId ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'jsdCategoryId' but got '2026-01-01'",
            ),
            (
                "jsdCategoryId !~ 1",
                "Expecting a value for operator '!~' after field 'jsdCategoryId' but got '1'",
            ),
            (
                "jsdCategoryId !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'jsdCategoryId' but got '2026-01-01'",
            ),
            (
                "label ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'label' but got '2026-01-01'",
            ),
            ("label !~ 1", "Expecting a value for operator '!~' after field 'label' but got '1'"),
            (
                "label !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'label' but got '2026-01-01'",
            ),
            ("macro ~ 1", "Expecting a value for operator '~' after field 'macro' but got '1'"),
            (
                "macro ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'macro' but got '2026-01-01'",
            ),
            ("macro !~ 1", "Expecting a value for operator '!~' after field 'macro' but got '1'"),
            (
                "macro !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'macro' but got '2026-01-01'",
            ),
            (
                "mediaType.description ~ 1",
                "Expecting a value for operator '~' after field 'mediaType.description' but got '1'",
            ),
            (
                "mediaType.description ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'mediaType.description' but got '2026-01-01'",
            ),
            (
                "mediaType.description !~ 1",
                "Expecting a value for operator '!~' after field 'mediaType.description' but got '1'",
            ),
            (
                "mediaType.description !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'mediaType.description' but got '2026-01-01'",
            ),
            ("parent ~ 1", "Expecting a value for operator '~' after field 'parent' but got '1'"),
            (
                "parent ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'parent' but got '2026-01-01'",
            ),
            ("parent !~ 1", "Expecting a value for operator '!~' after field 'parent' but got '1'"),
            (
                "parent !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'parent' but got '2026-01-01'",
            ),
            (
                "siteSearch ~ 1",
                "Expecting a value for operator '~' after field 'siteSearch' but got '1'",
            ),
            (
                "siteSearch ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'siteSearch' but got '2026-01-01'",
            ),
            (
                "siteSearch !~ 1",
                "Expecting a value for operator '!~' after field 'siteSearch' but got '1'",
            ),
            (
                "siteSearch !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'siteSearch' but got '2026-01-01'",
            ),
            ("space ~ 1", "Expecting a value for operator '~' after field 'space' but got '1'"),
            ("space !~ 1", "Expecting a value for operator '!~' after field 'space' but got '1'"),
            (
                "space !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'space' but got '2026-01-01'",
            ),
            (
                "space.title ~ 1",
                "Expecting a value for operator '~' after field 'space.title' but got '1'",
            ),
            (
                "space.title ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'space.title' but got '2026-01-01'",
            ),
            (
                "space.title !~ 1",
                "Expecting a value for operator '!~' after field 'space.title' but got '1'",
            ),
            (
                "space.title !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'space.title' but got '2026-01-01'",
            ),
            ("text ~ 1", "Expecting a value for operator '~' after field 'text' but got '1'"),
            (
                "text ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'text' but got '2026-01-01'",
            ),
            ("text !~ 1", "Expecting a value for operator '!~' after field 'text' but got '1'"),
            (
                "title ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'title' but got '2026-01-01'",
            ),
            ("title !~ 1", "Expecting a value for operator '!~' after field 'title' but got '1'"),
            (
                "title !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'title' but got '2026-01-01'",
            ),
            (
                "type ~ 2026-01-01",
                "Expecting a value for operator '~' after field 'type' but got '2026-01-01'",
            ),
            ("type !~ 1", "Expecting a value for operator '!~' after field 'type' but got '1'"),
            (
                "type !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'type' but got '2026-01-01'",
            ),
            ("user !~ 1", "Expecting a value for operator '!~' after field 'user' but got '1'"),
            (
                "user !~ 2026-01-01",
                "Expecting a value for operator '!~' after field 'user' but got '2026-01-01'",
            ),
            ("label > 1 and text = x", _CQL_NOT_PARSED),
            (
                "type > 1 and user ~ 1",
                "Operator '>' is not supported for field 'type'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "user ~ 1 and type > 1",
                "Expecting a value for operator '~' after field 'user' but got '1'",
            ),
            (
                "foo = x and space.key ~ x",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "space.key ~ x and foo = x",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "created > 20260910 and foo = x",
                "Operator '>' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            (
                "title ~ 1 and foo = x",
                "Expecting a value for operator '~' after field 'title' but got '1'",
            ),
            (
                "space.key ~ x and title ~ 1",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "title and foo = x",
                "Expecting operator for field 'title', supported operators are : ~, !~, =, !=, IN, NOT IN",
            ),
            (
                "space.key ~ x and title",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "space.key ~ x and type = page type",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "foo ~ 1",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo =",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo = bar()",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo = and type = page",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "foo = select",
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "space.key ~ select",
                "'select' is a reserved keyword.  You must surround 'select' in quotation marks to use it.",
            ),
            (
                'label = select and space.key = "a\'b"',
                "'select' is a reserved keyword.  You must surround 'select' in quotation marks to use it.",
            ),
            (
                'foo = x and space.key = "a\'b"',
                "No field exists with the name: 'foo' Did you mean one of : favorite, filesize, favourite, fileExtension",
            ),
            (
                "created > 20260910 and (type = page",
                "Operator '>' is not supported for field 'created'. Supported operators are : <, <=, >, >=, =, !=",
            ),
            ("(foo = x", "Missing closing parenthesis near field (()"),
            ("(title", "Missing closing parenthesis near field (()"),
            ('foo = x and created > "x"', _CQL_NOT_PARSED),
            ('title and created > "x"', _CQL_NOT_PARSED),
            ('title ~ 1 and created > "x"', _CQL_NOT_PARSED),
            ("created > 20260910 and created > 2026-02-30", _CQL_NOT_PARSED),
            ("created > 20260910 and created = 2026-02-30", _CQL_NOT_PARSED),
            ("foo = x and type = -1", _CQL_NOT_PARSED),
            ("foo = x and text = x", _CQL_NOT_PARSED),
            ("type page and foo = x", _CQL_NOT_PARSED),
            ("title and", _CQL_NOT_PARSED),
            ("filesize > 2026-02-30", _CQL_NOT_PARSED),
            ("type > 2026-02-30", _CQL_NOT_PARSED),
            ("filesize = 2026-02-30", _CQL_NOT_PARSED),
            ("text = 2026-02-30", _CQL_NOT_PARSED),
            (
                "title ~ 2026-02-30",
                "Expecting a value for operator '~' after field 'title' but got '2026-02-30'",
            ),
            ('filesize > "２０２６-01-01"', _CQL_NOT_PARSED),
            ('created > 20260910 and created > "２０２６-01-01"', _CQL_NOT_PARSED),
        ]
    ],
    # A `recentlyViewedContent` straight after an operator, which `_cql_refusal` in
    # `backlot.routers.atlassian` records as no single value before its arguments are read. The
    # multi-clause rows pin the order it is answered in among the other faults.
    *[
        (cql, 400, message)
        for cql, message in [
            ("type = recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("type != recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("title ~ recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("created > recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent()", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5, 6)", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(zz)", _CQL_NO_SINGLE_VALUE),
            ('type = recentlyViewedContent("x")', _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(select)", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and bogus = x", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and type = foo()", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and type = order", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and (type = page", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and type =", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and type", _CQL_NO_SINGLE_VALUE),
            ("type = recentlyViewedContent(5) and type = page page", _CQL_NO_SINGLE_VALUE),
            ("type = bogus and type = recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("type = currentSpace() and type = recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ("type = currentUser() and type = recentlyViewedContent(5)", _CQL_NO_SINGLE_VALUE),
            ('created > now("x") and type = recentlyViewedContent(5)', _CQL_NO_SINGLE_VALUE),
            ('title ~ "a\\\\" and type = recentlyViewedContent(5)', _CQL_NO_SINGLE_VALUE),
            (
                "id in recentlyViewedContent(zz) and type = recentlyViewedContent(5)",
                _CQL_NO_SINGLE_VALUE,
            ),
            (
                "bogus = x and type = recentlyViewedContent(5)",
                "No field exists with the name: 'bogus'",
            ),
            (
                "type = foo() and type = recentlyViewedContent(5)",
                "Unable to find query function 'foo()'",
            ),
            ("type = select and type = recentlyViewedContent(5)", _cql_reserved("select")),
            (
                "space.key ~ x and type = recentlyViewedContent(5)",
                "Operator '~' is not supported for field 'space.key'. Supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "type and type = recentlyViewedContent(5)",
                "Expecting operator for field 'type', supported operators are : =, !=, IN, NOT IN",
            ),
            (
                "title ~ 10 and type = recentlyViewedContent(5)",
                "Expecting a value for operator '~' after field 'title' but got '10'",
            ),
            ("type = recentlyViewedContent(-1)", _CQL_NOT_PARSED),
            ("type = recentlyViewedContent(5) and id in recentlyViewedContent()", _CQL_NOT_PARSED),
            ("type = recentlyViewedContent(5) and created > 2026-02-30", _CQL_NOT_PARSED),
            ("type = recentlyViewedContent(5) and type = page)", _CQL_NOT_PARSED),
            (
                "type = recentlyviewedcontent(5)",
                "Unable to find query function 'recentlyviewedcontent(5)'",
            ),
        ]
    ],
    # A reserved word where a value goes, as `cql_reserved_keyword` and `_cql_refusal` record
    # it: every one of the 43 as `label = <word>`, the word in the case it was sent, a reserved word
    # before each token that changes how `_cql_refusal` reads it, a reserved word as a field or left
    # after a whole query, a reserved word as a function's argument, and a reserved word before and
    # after another fault.
    *[
        (cql, 400, message)
        for cql, message in [
            *[
                (f"label = {word}", _cql_reserved(word))
                for word in (
                    "after",
                    "and",
                    "as",
                    "asc",
                    "avg",
                    "before",
                    "begin",
                    "by",
                    "commit",
                    "contains",
                    "count",
                    "desc",
                    "distinct",
                    "else",
                    "empty",
                    "end",
                    "explain",
                    "from",
                    "having",
                    "if",
                    "in",
                    "inner",
                    "insert",
                    "into",
                    "is",
                    "isnull",
                    "left",
                    "like",
                    "limit",
                    "max",
                    "min",
                    "not",
                    "null",
                    "or",
                    "order",
                    "outer",
                    "right",
                    "select",
                    "sum",
                    "then",
                    "update",
                    "was",
                    "where",
                )
            ],
            ("label = Select", _cql_reserved("Select")),
            ("label = SELECT", _cql_reserved("SELECT")),
            ("label = select and type = page", _cql_reserved("select")),
            ("label in (select)", _cql_reserved("select")),
            ("label in (x, empty)", _cql_reserved("empty")),
            ("label != select", _cql_reserved("select")),
            ("title ~ select", _cql_reserved("select")),
            ("space.key = select", _cql_reserved("select")),
            ("(label = select)", _cql_reserved("select")),
            ("label = x and label = select", _cql_reserved("select")),
            ("label = select order by created", _cql_reserved("select")),
            ("label = x order by select", _CQL_NOT_PARSED),
            ("label = select)", _CQL_NOT_PARSED),
            ("label = and x", _cql_reserved("and")),
            ("label = and type", _cql_reserved("and")),
            ('label = and "x"', _cql_reserved("and")),
            (
                "label = and type = page",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and (type = page)",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and type =",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and not type = page",
                "Expecting a value for operator '=' after field 'label'",
            ),
            ("label = select type in (page)", _CQL_NOT_PARSED),
            ("label = and and type", _cql_reserved("and")),
            ("label = select and type", _cql_reserved("select")),
            ("label = and and", _CQL_NOT_PARSED),
            ("label = select and", _CQL_NOT_PARSED),
            ("label = and not not type = page", _CQL_NOT_PARSED),
            ("label = and " + "not " * 1100 + "type = page", _CQL_NOT_PARSED),
            ("label = or not type = page", _CQL_NOT_PARSED),
            ("label = and count = page", _CQL_NOT_PARSED),
            ("select = page", _CQL_NOT_PARSED),
            ("type = page and count = page", _CQL_NOT_PARSED),
            ("type = page count", _CQL_NOT_PARSED),
            (
                'label = and title ~ "x"',
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                'label = and created > now("-1d")',
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = or type = page",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and type in (page)",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = or type in (page)",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and type not in (page)",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "label = and type in",
                "Expecting a value for operator '=' after field 'label'",
            ),
            (
                "type= and type=page",
                "Expecting a value for operator '=' after field 'type'",
            ),
            (
                "type= or type=page",
                "Expecting a value for operator '=' after field 'type'",
            ),
            ("type= and", _cql_reserved("and")),
            ("label = not type = page", _CQL_NOT_PARSED),
            ("label = in type = page", _CQL_NOT_PARSED),
            ("label = order type = page", _CQL_NOT_PARSED),
            ("label = by type = page", _CQL_NOT_PARSED),
            ("label = asc type = page", _CQL_NOT_PARSED),
            ("label = desc type = page", _CQL_NOT_PARSED),
            ("label = select type = page", _CQL_NOT_PARSED),
            (
                "label = order by created",
                "Expecting a value for operator '=' after field 'label'",
            ),
            ("created > now(select)", _cql_reserved("select")),
            ("created > now(before)", _cql_reserved("before")),
            ("created > now(and)", _cql_reserved("and")),
            ("id in recentlyViewedContent(select)", _cql_reserved("select")),
            ("label = currentUser(select)", _CQL_NOT_PARSED),
            ("label = select()", _CQL_NOT_PARSED),
            ("label = before()", _CQL_NOT_PARSED),
            ('label = select("x")', _CQL_NOT_PARSED),
            ("id in select()", _CQL_NOT_PARSED),
            ("(label = select()", _CQL_NOT_PARSED),
            ("space = currentSpace() and label = select()", _CQL_NOT_PARSED),
            ("label = select and space = currentSpace()", _cql_reserved("select")),
            ("space = currentSpace() and label = select", _cql_reserved("select")),
            ("label = select and label = foo()", _cql_reserved("select")),
            ("label = foo() and label = select", "Unable to find query function 'foo()'"),
            ('label = select and title ~ "a\\"', _cql_reserved("select")),
            ('title ~ "a\\" and label = select', _cql_reserved("select")),
            (
                "type = and created > now(select)",
                "Expecting a value for operator '=' after field 'type'",
            ),
            ("created > now(not)", _cql_reserved("not")),
            ("created > now(in)", _cql_reserved("in")),
            ("created > now(order)", _cql_reserved("order")),
            ("created > now(empty)", _cql_reserved("empty")),
            ('created > now(select, "-1d")', _CQL_NOT_PARSED),
            ("created > now(select) and label = foo()", _cql_reserved("select")),
            ("label = foo() and created > now(select)", "Unable to find query function 'foo()'"),
            ("created > now(select) and type =", _cql_reserved("select")),
            ("created > now(select) type", _cql_reserved("select")),
            ("created > now(select) and", _CQL_NOT_PARSED),
            ("created > now(select) and type = -1", _CQL_NOT_PARSED),
            ("(created > now(select)", _CQL_NOT_PARSED),
            ("label = before and created > now(select)", _cql_reserved("before")),
            ("label = select and label = foo() and type =", _cql_reserved("select")),
            ('label = select and created > now("-1d") and type =', _cql_reserved("select")),
            ('label = select and created > now("-1d") type in (page)', _CQL_NOT_PARSED),
            ("label = select and type =", _cql_reserved("select")),
            ("label = select and title ~", _cql_reserved("select")),
            ("label = select and type in", _cql_reserved("select")),
            ("label = select and type in (page", _cql_reserved("select")),
            ("label = select and type = )", _cql_reserved("select")),
            ("label = select and type = -1", _CQL_NOT_PARSED),
            ("label = x and label = select and type = and type = page", _cql_reserved("select")),
            ("(label = select", "Missing closing parenthesis near field (()"),
            ("(label = select and type = page", "Missing closing parenthesis near field (()"),
            ("(label = select and (type = page", "Missing closing parenthesis near field (()"),
            ("label = select and (type = page", _cql_reserved("select")),
            ("label = select and (type =", _cql_reserved("select")),
            ("(label = select) and (type = page", _cql_reserved("select")),
            ("(label = select) and type =", _cql_reserved("select")),
            ("(" * 1000 + "label=select" + ")" * 1000 + " and type=", _cql_reserved("select")),
            ("(label = select) type", _cql_reserved("select")),
        ]
    ],
    # A relative date real cannot apply: a unit, its last character, none of the six it takes,
    # years that take the year past a Java `int` or past the years real's dates hold, and one
    # empty once trimmed, each answered where it stands in the CQL, as `_cql_function_cannot_run`
    # and `_cql_apply_offset` in `backlot.routers.atlassian` record them.
    *[
        (cql, 500, message)
        for cql, message in [
            ('created > now("12")', _CQL_DATE_FAILED),
            ('created > now("1x")', _CQL_DATE_FAILED),
            ('created > now("+1x")', _CQL_DATE_FAILED),
            ('created > now("-1x")', _CQL_DATE_FAILED),
            ('created > now("1D")', _CQL_DATE_FAILED),
            ('created > now("1s")', _CQL_DATE_FAILED),
            ('created > now("1.")', _CQL_DATE_FAILED),
            ("created > now(12)", _CQL_DATE_FAILED),
            ("created > startOfDay(01)", _CQL_DATE_FAILED),
            ("label = endOfMonth(1.)", _CQL_DATE_FAILED),
            ("type = now(1.)", _CQL_DATE_FAILED),
            ("type = now(00)", _CQL_DATE_FAILED),
            ("type = now(2147483648)", _CQL_DATE_FAILED),
            ("type = now(9999999999)", _CQL_DATE_FAILED),
            ('type = now("10")', _CQL_DATE_FAILED),
            ('created > now("1x") and id = abc', _CQL_DATE_FAILED),
            ('created > now("292276968y")', _CQL_DATE_FAILED),
            ('created > now("-292277081y")', _CQL_DATE_FAILED),
            ('created > now("300000000y")', _CQL_DATE_FAILED),
            ('created > now("-2147483648y")', _CQL_DATE_FAILED),
            ('created > now("")', _CQL_EMPTY_DATE),
            ('created > now(" ")', _CQL_EMPTY_DATE),
            ('created > now("") and id = abc', _CQL_EMPTY_DATE),
            *[
                (
                    cql,
                    "java.lang.ArithmeticException: The calculation caused an overflow: "
                    f"{datetime.now(timezone.utc).year} + 2147483647",
                )
                for cql in (
                    'created > now("2147483647y")',
                    'created > now("2147483647y") and id = abc',
                )
            ],
        ]
    ],
]


def test_confluence_cql_search_reads_the_query_as_real_does(client, admin_h):
    """The rows `_CQL_PARSE_ROWS` records, each in JSON, and each refusal with the `data` object of
    a service refusal but `_REFUSED`, the search service's, and a `java.lang` exception's 500, which
    carry none."""

    def answer(status, written):
        media = "application/json"
        if status == 200:
            return (200, media, written)
        if written == _REFUSED or written.startswith("java.lang."):
            return (status, media, {"statusCode": status, "message": written})
        prefix = _CQL_PREFIX if status == 400 else _CQL_FAILED_PREFIX
        refused = {"authorized": True, "valid": True, "errors": [], "successful": True}
        return (status, media, {"statusCode": status, "data": refused, "message": prefix + written})

    answered = {}
    for cql, _, _ in _CQL_PARSE_ROWS:
        r = client.get("/atlassian/wiki/rest/api/search", headers=admin_h, params={"cql": cql})
        kind = r.headers["content-type"]
        body = r.json() if kind == "application/json" else r.text
        answered[cql] = (r.status_code, kind, body["cqlQuery"] if r.status_code == 200 else body)
    assert len(answered) == len(_CQL_PARSE_ROWS)
    assert answered == {cql: answer(status, written) for cql, status, written in _CQL_PARSE_ROWS}


def test_confluence_cql_value_refusals_name_a_function_at_a_moment():
    """The value a `type` or `filesize` refusal names for a function value
    (:func:`backlot.routers.atlassian._cql_named_value`) for a caller and a moment. Called
    directly: the route names the moment it answers at. A date function is named in the site's
    time zone, Asia/Seoul on the site measured, and `endOfMonth()` is the next month's first
    minute, as are `endOfDay()`, `endOfWeek()` and `endOfYear()` the next day's, the next Monday's
    and the next year's, as :func:`backlot.routers.atlassian._cql_named_value` records."""
    from backlot.routers.atlassian import _cql_cannot_run, _cql_tokens

    account = "5b0123456789abcdef012345"
    rows = [
        ("type = currentUser()", _CQL_PREFIX + _cql_unsupported_type(account)),
        ('type = now("-1d")', _CQL_PREFIX + _cql_unsupported_type("2026-11-24 01:15")),
        ("type = startOfDay()", _CQL_PREFIX + _cql_unsupported_type("2026-11-25 00:00")),
        ("type = endOfMonth()", _CQL_PREFIX + _cql_unsupported_type("2026-12-01 00:00")),
        ("type = endOfDay()", _CQL_PREFIX + _cql_unsupported_type("2026-11-26 00:00")),
        ("type = endOfWeek()", _CQL_PREFIX + _cql_unsupported_type("2026-11-30 00:00")),
        ("type = endOfYear()", _CQL_PREFIX + _cql_unsupported_type("2027-01-01 00:00")),
        ('type = endOfDay("-1d")', _CQL_PREFIX + _cql_unsupported_type("2026-11-25 00:00")),
        ("filesize = currentUser()", _CQL_PREFIX + _CQL_FILESIZE + account),
        ('filesize > now("-1d")', _CQL_PREFIX + _CQL_FILESIZE + "2026-11-24 01:15"),
        ("filesize = startOfDay()", _CQL_PREFIX + _CQL_FILESIZE + "2026-11-25 00:00"),
        # a function that cannot run answers for itself, not for the value it would be
        ("type = currentSpace()", _CQL_PREFIX + _CQL_CURRENT_SPACE),
        # a moment the search would refuse, named past year 9999 and before year 1
        ('type = now("3000000d")', _CQL_PREFIX + _cql_unsupported_type("10240-08-15 01:15")),
        ('type = now("-3000000d")', _CQL_PREFIX + _cql_unsupported_type("-6187-03-07 01:15")),
        (
            'created > now("2147483647y")',
            "java.lang.ArithmeticException: The calculation caused an overflow: 2026 + 2147483647",
        ),
    ]
    now = datetime(2026, 11, 24, 16, 15, tzinfo=timezone.utc)
    answered = {
        cql: _cql_cannot_run(_cql_tokens(cql), account, now).body["message"] for cql, _ in rows
    }
    assert answered == dict(rows)


def test_confluence_child_listings_refuse_a_page_ending_past_java_int(client, admin_h):
    """What real answered each row, a 200 as the `limit` it echoes and a refusal as its body
    (:func:`backlot.routers.atlassian._refuse_a_start_past_java_int`). `label` and `space` are
    listings that refusal is not on."""
    api = "/atlassian/wiki/rest/api"
    cid = client.get(f"{api}/content?limit=1", headers=admin_h).json()["results"][0]["id"]
    rows = [
        ("content/{id}/child/comment?start=2147483622", (200, 25)),
        ("content/{id}/child/comment?start=2147483623", _NEGATIVE_LIMIT),
        ("content/{id}/child/comment?start=2147483637&limit=10", (200, 10)),
        ("content/{id}/child/comment?start=2147483638&limit=10", _NEGATIVE_LIMIT),
        ("content/{id}/child/comment?start=2147483547&limit=100", (200, 100)),
        ("content/{id}/child/comment?start=2147483548&limit=100", _NEGATIVE_LIMIT),
        ("content/{id}/child/comment?start=2147483646&limit=1", (200, 1)),
        ("content/{id}/child/comment?start=2147483647&limit=1", _NEGATIVE_LIMIT),
        ("content/{id}/child/comment?start=2147483647&limit=0", (200, 0)),
        ("content/{id}/child/comment?start=2147482647&limit=2147483647", (200, 1000)),
        ("content/{id}/child/comment?start=2147482648&limit=1001", _NEGATIVE_LIMIT),
        ("content/{id}/child/page?start=2147483622", (200, 25)),
        ("content/{id}/child/page?start=2147483623", _NEGATIVE_LIMIT),
        ("content/{id}/child/page?start=2147483647", _NEGATIVE_LIMIT),
        ("content/{id}/child/page?start=1&limit=2147483647", (200, 2147483647)),
        ("content/{id}/child/page?start=2147482647&limit=2147483647", (200, 2147483647)),
        ("content/{id}/child/page?start=2147482648&limit=1001", _NEGATIVE_LIMIT),
        ("content/{id}/child/attachment?start=2147483597", (200, 50)),
        ("content/{id}/child/attachment?start=2147483598", _NEGATIVE_LIMIT),
        ("content/{id}/child/attachment?start=2147483647", _NEGATIVE_LIMIT),
        ("content/{id}/child/attachment?start=2147482647&limit=2147483647", (200, 2147483647)),
        ("content/{id}/child/attachment?start=2147482648&limit=1001", _NEGATIVE_LIMIT),
        ("content/{id}/label?start=2147483447&limit=201", (200, 200)),
        ("space?start=2147483647", (200, 25)),
    ]
    answered = {}
    for path, _ in rows:
        r = client.get(f"{api}/{path.format(id=cid)}", headers=admin_h)
        answered[path] = (r.status_code, r.json()["limit"] if r.status_code == 200 else r.json())
    assert len(answered) == len(rows)
    assert answered == dict(rows)


def test_confluence_reads_conversion_tasks_that_do_not_exist(client, admin_h):
    """Pins ``backlot.routers.atlassian.confluence_conversion_task``,
    ``backlot.routers.atlassian.confluence_conversion_tasks`` and the 405
    ``errors.atlassian.method_not_allowed`` answers on their paths, row by row."""
    callers = {"none": {}, "rejected": FAILED_PAIR, "admin": admin_h}
    json_type = "application/json"
    realm = 'OAuth realm="http%3A%2F%2Ftestserver%2Fwiki"'
    allow = "HEAD,POST,GET,OPTIONS"
    pattern = (
        rb'{"statusCode":400,"data":{"authorized":true,"valid":true,"errors":[],"successful":true},'
        rb'"message":"com.atlassian.confluence.api.service.exceptions.api.BadRequestException: '
        rb'ID must match pattern: ^[\\w-:]*_-{0,1}\\w*_{0,1}\\w*$"}'
    )
    unauthenticated = (
        rb'{"statusCode":401,"data":{"authorized":false,"valid":true,"errors":[],'
        rb'"successful":false},"message":"com.atlassian.confluence.api.service.exceptions.'
        rb"AuthenticationRequiredException: User must be authenticated to get non anonymous "
        rb'conversion job."}'
    )
    forbidden = (
        rb'{"statusCode":403,"data":{"authorized":true,"valid":true,"errors":[],"successful":true},'
        rb'"message":"com.atlassian.confluence.api.service.exceptions.api.PermissionException: '
        rb'null"}'
    )

    def tasks(*ids):
        task = (
            '{{"webresource":null,"embeddedContent":[],"content":null,"mediaToken":null,'
            '"renderTaskId":"{}","status":"FAILED","error":"ID is invalid or nonexistent"}}'
        )
        return ("[" + ",".join(task.format(task_id) for task_id in ids) + "]").encode()

    rows = [
        (("GET", "1", "none"), (400, json_type, pattern, None, None)),
        (("GET", "1", "admin"), (400, json_type, pattern, None, None)),
        (("GET", "abc", "none"), (400, json_type, pattern, None, None)),
        (("GET", "bulk", "none"), (400, json_type, pattern, None, None)),
        (("GET", "abc_%C3%A9", "none"), (400, json_type, pattern, None, None)),
        (("GET", "abc_1%0A", "none"), (400, json_type, pattern, None, None)),
        (("GET", "abc_1", "none"), (401, json_type, unauthenticated, realm, None)),
        (("GET", "abc_1/", "none"), (401, json_type, unauthenticated, realm, None)),
        (("GET", "a:b-c_1", "none"), (401, json_type, unauthenticated, realm, None)),
        (("GET", "abc_1", "rejected"), (401, json_type, unauthenticated, realm, None)),
        (("HEAD", "abc_1", "none"), (401, json_type, b"", realm, None)),
        (("GET", "abc_1", "admin"), (403, json_type, forbidden, None, None)),
        (("GET", "bulk/tasks", "none"), (200, json_type, b"[]", None, None)),
        (("GET", "bulk/tasks/", "none"), (200, json_type, b"[]", None, None)),
        (
            ("GET", "bulk/tasks?ids=b_2&ids=a_1", "none"),
            (200, json_type, tasks("b_2", "a_1"), None, None),
        ),
        (
            ("GET", "bulk/tasks?ids=abc_1&ids=abc_1", "none"),
            (200, json_type, tasks("abc_1", "abc_1"), None, None),
        ),
        (("GET", "bulk/tasks?ids=a,b", "none"), (200, json_type, tasks("a,b"), None, None)),
        (("GET", "bulk/tasks?ids=", "none"), (200, json_type, tasks(""), None, None)),
        (("GET", "bulk/tasks?ids", "none"), (200, json_type, tasks(""), None, None)),
        (("GET", "bulk/tasks?ids=abc_1", "rejected"), (200, json_type, tasks("abc_1"), None, None)),
        (("GET", "bulk/tasks?ids=abc_1", "admin"), (200, json_type, tasks("abc_1"), None, None)),
        (("PUT", "bulk/tasks", "none"), (405, None, b"", None, allow)),
        (("DELETE", "bulk/tasks", "admin"), (405, None, b"", None, allow)),
        (("DELETE", "abc_1", "none"), (405, None, b"", None, allow)),
        (("PUT", "abc_1", "admin"), (405, None, b"", None, allow)),
    ]
    answered = {}
    for method, path, caller in (key for key, _ in rows):
        r = client.request(
            method,
            f"/atlassian/wiki/rest/api/contentbody/convert/async/{path}",
            headers=callers[caller],
        )
        answered[method, path, caller] = (
            r.status_code,
            r.headers.get("content-type"),
            r.content,
            r.headers.get("www-authenticate"),
            r.headers.get("allow"),
        )
    assert len(answered) == len(rows)
    assert answered == dict(rows)


def test_jira_search_orders_by_priority_people_type_dates_and_status_category(tmp_path):
    """Each row appends a clause to 'project = PAY' and lists the issues in page order, which is 6
    to 1 without one. What each field was measured to sort by is at store._jira_order_by. Project
    CAT has an issue in each status `_STATUS_CATEGORY` names and in one it does not, and sorts by
    the category each is served with."""
    from backlot.routers.atlassian import _STATUS_CATEGORY

    # fmt: off
    issues = (
        {"priority": "Low", "assignee": "ann.lee@example.com", "author_email": "cy@example.com",
         "issuetype": "Task", "duedate": "2026-04-10", "status": "Done"},
        {"priority": "Highest", "author_email": "bo.kim@example.com", "reporter": "dee@example.com",
         "issuetype": "bug", "resolutiondate": "2026-03-05T00:00:00Z", "status": "In Review"},
        {"assignee": "ann_b@example.com", "author_email": "bo_a@example.com", "issuetype": "Story",
         "duedate": "2026-04-01", "resolutiondate": "2026-03-01T00:00:00Z", "status": "To Do"},
        {"priority": "Urgent", "assignee": "bo@example.com", "author_email": "cy@example.com",
         "issuetype": "Bug", "status": "Closed"},
        {"priority": "Lowest", "assignee": "ann.lee@example.com", "author_email": "ann@example.com",
         "issuetype": "Task", "duedate": "2026-04-10", "status": "Triage"},
        {"priority": "", "author_email": "bo.kim@example.com", "issuetype": "Epic",
         "resolutiondate": "2026-03-05T00:00:00Z", "status": "In Progress"},
    )
    # fmt: on
    base = {"source_type": "jira", "content": "Relevant payment work", "issuetype": "Task"}
    corpus = [
        {**base, "key": f"{project}-{n}", "project": project.lower(), "title": f"{project} {n}"}
        | {"created": f"2026-02-{n:02}T00:00:00Z", "author_email": "cy@example.com", **issue}
        for project, records in (
            ("PAY", issues),
            ("CAT", [{"status": status} for status in (*_STATUS_CATEGORY, "Triage")]),
        )
        for n, issue in enumerate(records, 1)
    ]
    rows = [
        ("", [6, 5, 4, 3, 2, 1]),
        (" ORDER BY priority", [2, 6, 3, 1, 5, 4]),
        (" ORDER BY priority DESC", [2, 6, 3, 1, 5, 4]),
        (" ORDER BY priority ASC", [4, 5, 1, 6, 3, 2]),
        (" ORDER BY assignee", [3, 5, 1, 4, 6, 2]),
        (" ORDER BY assignee DESC", [6, 2, 4, 5, 1, 3]),
        (" ORDER BY reporter", [5, 3, 6, 4, 1, 2]),
        (" ORDER BY reporter DESC", [2, 4, 1, 6, 3, 5]),
        (" ORDER BY creator", [4, 1, 6, 2, 3, 5]),
        (" ORDER BY creator ASC", [5, 3, 6, 2, 4, 1]),
        (" ORDER BY issuetype", [5, 1, 3, 6, 4, 2]),
        (" ORDER BY type ASC", [4, 2, 6, 3, 5, 1]),
        (" ORDER BY workType ASC", [4, 2, 6, 3, 5, 1]),
        (" AND workType in (Task, Bug) ORDER BY workType ASC", [4, 2, 5, 1]),
        (" AND workType in (Task, Bug) ORDER BY workType DESC", [5, 1, 4, 2]),
        (" ORDER BY duedate", [6, 4, 2, 5, 1, 3]),
        (" ORDER BY duedate ASC", [3, 5, 1, 6, 4, 2]),
        (" ORDER BY due DESC", [6, 4, 2, 5, 1, 3]),
        (" ORDER BY resolved ASC", [3, 6, 2, 5, 4, 1]),
        (" ORDER BY resolutiondate", [5, 4, 1, 6, 2, 3]),
        (" ORDER BY statusCategory", [5, 3, 6, 2, 4, 1]),
        (" ORDER BY statusCategory DESC", [4, 1, 6, 2, 5, 3]),
        (" ORDER BY assignee, priority DESC", [3, 1, 5, 4, 2, 6]),
    ]
    with corpus_client(tmp_path, corpus) as (client, settings):
        token = yaml.safe_load(settings.tokens_path.read_text(encoding="utf-8"))["admin_token"]

        def search(jql):
            response = client.get(
                "/atlassian/rest/api/3/search/jql",
                headers={"Authorization": f"Bearer {token}"},
                params={"jql": jql, "maxResults": 50, "fields": "status"},
            )
            return response.json()["issues"]

        answers = {
            suffix: [i["key"] for i in search(f"project = PAY{suffix}")] for suffix, _ in rows
        }
        served = [
            issue["fields"]["status"]["statusCategory"]["name"]
            for issue in search("project = CAT ORDER BY statusCategory")
        ]
    assert answers == {suffix: [f"PAY-{n}" for n in keys] for suffix, keys in rows}
    assert len(served) == len(_STATUS_CATEGORY) + 1
    assert served == sorted(served, key=("To Do", "In Progress", "Done").index)
