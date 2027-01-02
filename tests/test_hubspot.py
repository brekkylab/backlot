"""HubSpot's CRM v3 surface: object listings, reads, search, batch and associations.

One file per router, so a source's shape assertions live in one place whether they go over HTTP
or call the response builder directly.
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import datetime
from urllib.parse import quote

import pytest

from backlot import store
from tests._helpers import (
    CLOUDFLARE_BLOCK_HEADERS,
    cloudflare_blocked,
    corpus_client,
    crawl_hubspot,
    db_count,
    epoch_of,
    outcome,
    sent_as,
    served_id,
    tiny_corpus,
)

HUBSPOT_OBJECT_TYPES = ("companies", "contacts", "notes")


def _body(r):
    """``r``'s JSON body less the `correlationId` an error body carries, once it is checked to be
    the answer's `x-hubspot-correlation-id`; where it goes in the body is
    ``test_hubspot_names_every_answer_by_a_correlation_id``'s."""
    body = r.json()
    if isinstance(body, dict) and body.get("status") == "error":
        assert body.pop("correlationId") == r.headers["x-hubspot-correlation-id"]
    return body


def _batch_body(r):
    """A batch/read answer's body less its timestamps, after checking its keys and timestamps are as
    ``backlot.routers.hubspot.batch_read`` gives them."""
    body = r.json()
    keys = ["completedAt", "status", "startedAt", "results"]
    if r.status_code == 207:
        keys += ["errors", "numErrors"]
    assert list(body) == keys
    started, completed = body.pop("startedAt"), body.pop("completedAt")
    for stamp in (started, completed):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", stamp)
    assert datetime.fromisoformat(started) <= datetime.fromisoformat(completed)
    return body


def test_admin_hubspot_crawls_all(client, admin_h, ro_conn):
    # The two views partition the corpus: archived records are excluded from the default listing and
    # are the only rows the archived one returns. Together they must account for every stored row.
    live, archived = [], []
    for otype in HUBSPOT_OBJECT_TYPES:
        live += crawl_hubspot(client, admin_h, otype)
        archived += crawl_hubspot(client, admin_h, otype, archived=True)
    assert len(live) + len(archived) == db_count(ro_conn, "hubspot")
    assert [r["properties"]["name"] for r in archived] == ["Defunct Labs"]
    assert all(r["archived"] is False for r in live)
    assert all(r["archived"] is True for r in archived)


_ARCHIVED_VALUES = [
    (None, False),
    ("true", True),
    ("TRUE", True),
    ("True", True),
    ("1", False),
    ("yes", False),
    ("abc", False),
    ("", False),
    (" true", False),
    ("true ", False),
    ("\ttrue", False),
    ("true\t", False),
    ("\ntrue", False),
    ("true\n", False),
    ("\rtrue", False),
    ("true\r", False),
    ("\u00a0true", False),
    ("true\u00a0", False),
    (["true", "false"], True),
    (["true", ""], True),
    (["true", "abc"], True),
    (["TRUE", "false"], True),
    (["True", "false"], True),
    (["true", "false", "false"], True),
    (["false", "true"], False),
    (["", "true"], False),
    (["yes", "true"], False),
    (["1", "true"], False),
    (["abc", "true"], False),
    ([" true", "true"], False),
    (["false", "TRUE"], False),
    (["false", "false", "true"], False),
]


def test_hubspot_archived_parameter_reads_its_first_value_and_only_true_as_true(client, admin_h):
    """`_flag`'s rule over companies, on the first value when `archived` repeats (a list row is
    sent as the key repeated in list order, and `None` sends no `archived`). The listing answers the
    one archived company when `_flag` reads that value as true, and otherwise the same page as a
    request without `archived`. Read by id, alone or through batch/read, that company is served
    when `_flag` reads the value as true and otherwise answered as a missing id is (see
    `_hidden_archived`); an active company is served whatever the value."""
    url = "/hubspot/crm/v3/objects/companies"
    (defunct,) = client.get(url, headers=admin_h, params={"archived": "true"}).json()["results"]
    unflagged = client.get(url, headers=admin_h).json()
    active = unflagged["results"][0]["id"]
    missing = "999999999999"
    gone = client.get(f"{url}/{missing}", headers=admin_h)
    gone_batch = client.post(
        f"{url}/batch/read", headers=admin_h, json={"inputs": [{"id": missing}]}
    )
    answered, expected = {}, {}
    for value, archived in _ARCHIVED_VALUES:
        params = {} if value is None else {"archived": value}
        r = client.get(url, headers=admin_h, params=params)
        page = r.json()
        reads, wanted = [], []
        for rid, served in ((defunct["id"], archived), (active, True)):
            got = client.get(f"{url}/{rid}", headers=admin_h, params=params)
            batch = client.post(
                f"{url}/batch/read", headers=admin_h, params=params, json={"inputs": [{"id": rid}]}
            )
            reads.append(
                (
                    got.status_code,
                    got.json()["id"]
                    if got.status_code == 200
                    else (got.headers["content-type"], got.content),
                    batch.status_code,
                    [x["id"] for x in batch.json()["results"]]
                    if batch.status_code == 200
                    else json.loads(json.dumps(_batch_body(batch)).replace(rid, missing)),
                )
            )
            wanted.append(
                (200, rid, 200, [rid])
                if served
                else (
                    404,
                    (gone.headers["content-type"], gone.content),
                    207,
                    _batch_body(gone_batch),
                )
            )
        answered[repr(value)] = (
            r.status_code,
            [x["properties"]["name"] for x in page["results"]],
            page == unflagged,
            reads,
        )
        expected[repr(value)] = (
            200,
            ["Defunct Labs"]
            if archived
            else [x["properties"]["name"] for x in unflagged["results"]],
            not archived,
            wanted,
        )
    assert answered == expected


_UNSUPPORTED_ARCHIVED_TYPES = [
    ("meetings", "0-47 (MEETING_EVENT)"),
    ("meeting", "0-47 (MEETING_EVENT)"),
    ("meeting_event", "0-47 (MEETING_EVENT)"),
    ("Meetings", "0-47 (MEETING_EVENT)"),
    ("MEETING", "0-47 (MEETING_EVENT)"),
    ("0-47", "0-47 (MEETING_EVENT)"),
    ("communications", "0-18 (COMMUNICATION)"),
    ("communication", "0-18 (COMMUNICATION)"),
    ("deal_splits", "0-72 (DEAL_SPLIT)"),
    ("deal_split", "0-72 (DEAL_SPLIT)"),
    ("quote_templates", "0-64 (QUOTE_TEMPLATE)"),
    ("quote_template", "0-64 (QUOTE_TEMPLATE)"),
]


def test_hubspot_archived_listing_refuses_unsupported_types(client, admin_h):
    answered = {}
    for object_type, _ in _UNSUPPORTED_ARCHIVED_TYPES:
        url = f"/hubspot/crm/v3/objects/{object_type}"
        r = client.get(url, headers=admin_h, params={"archived": "true"})
        answered[object_type] = (
            r.status_code,
            _body(r),
            client.get(url, headers=admin_h).status_code,
        )
    assert answered == {
        object_type: (
            400,
            {
                "status": "error",
                "message": (
                    "Paging through deleted objects is not yet supported for object type "
                    + type_label
                ),
                "category": "VALIDATION_ERROR",
            },
            200,
        )
        for object_type, type_label in _UNSUPPORTED_ARCHIVED_TYPES
    }


_MEETINGS_FLAGS = [
    ({"archived": "TRUE"}, True),
    ({"archived": "True"}, True),
    ({"archived": ["true", "false"]}, True),
    ({"archived": "true", "limit": "1"}, True),
    ({"archived": "true", "properties": "hs_meeting_title"}, True),
    ({"archived": "yes"}, False),
    ({"archived": "false"}, False),
    ({"archived": ["false", "true"]}, False),
]


def test_hubspot_meetings_refuses_or_lists_by_the_parsed_flag(client, admin_h):
    url = "/hubspot/crm/v3/objects/meetings"
    answers = {
        refused: client.get(url, headers=admin_h, params={"archived": "true"} if refused else None)
        for refused in (True, False)
    }
    answered = {}
    for params, _ in _MEETINGS_FLAGS:
        r = client.get(url, headers=admin_h, params=params)
        answered[str(params)] = (r.status_code, _body(r))
    assert answered == {
        str(params): (400 if refused else 200, _body(answers[refused]))
        for params, refused in _MEETINGS_FLAGS
    }


@pytest.mark.parametrize("headers", [None, "admin"])
def test_hubspot_archived_refusal_follows_authentication_and_cursor_validation(
    client, admin_h, headers
):
    url = "/hubspot/crm/v3/objects/meetings"
    h = admin_h if headers == "admin" else {}
    r = client.get(url, headers=h, params={"archived": "true", "after": "abc"})
    assert r.status_code == (400 if h else 401)
    if h:
        assert _body(r)["message"] == "Invalid paging token provided."
    else:
        assert _body(r) == _body(client.get(url, headers=h, params={"after": "abc"}))


def test_hubspot_archived_listing_pages_by_token_from_the_highest_id(tmp_path):
    contacts = [
        {
            "source_type": "hubspot",
            "object_type": "contacts",
            "record_id": rid,
            "title": rid,
            "content": "x",
            "author_email": "rep@acme.com",
            "visibility": "public",
            "archived": True,
        }
        # "99" sorts above "103" as text and below it as a number.
        for rid in ("101", "99", "103")
    ]

    def token(raw):
        return base64.b64encode(raw.encode()).decode()

    after_102 = token("102-0")
    assert after_102.endswith("=")
    values = {
        "padded": after_102,
        "percent": after_102.replace("=", "%3D"),
        "bare": after_102.rstrip("="),
        "above": token("500-1"),
        "zero": token("0-1"),
    }
    refused = ["101", "1", "0", "abc", ""] + [
        token(raw) for raw in ("1", "abc", "abc-1", "-5-1", "123-", "101-x", "101-1-2")
    ]
    with corpus_client(tmp_path, contacts) as (client, settings):
        url = "/hubspot/crm/v3/objects/contacts"
        h = {"Authorization": f"Bearer {settings.admin_token}"}

        def get(**params):
            return client.get(url, headers=h, params={"archived": "true", **params})

        walked, cursors, params = [], [], {"limit": 1}
        while True:
            body = get(**params).json()
            walked += [r["id"] for r in body["results"]]
            if "paging" not in body:
                break
            params["after"] = body["paging"]["next"]["after"]
            cursors.append(base64.b64decode(params["after"].replace("%3D", "=")).split(b"-")[0])
        assert walked == ["103", "101", "99"]
        assert cursors == [b"103", b"101"]

        served = {
            name: [r["id"] for r in get(after=v).json()["results"]] for name, v in values.items()
        }
        assert served == {
            "padded": ["101", "99"],
            "percent": ["101", "99"],
            "bare": ["101", "99"],
            "above": ["103", "101", "99"],
            "zero": [],
        }

        answers = {v: (get(after=v).status_code, get(after=v).json()) for v in refused}
        assert {v: (status, b["message"], b["context"]) for v, (status, b) in answers.items()} == {
            v: (400, "Invalid paging token provided.", {"after": [f"Optional[{v}]"]})
            for v in refused
        }
        live = client.get(url, headers=h, params={"after": token("101-1")})
        assert live.status_code == 400


def test_hubspot_list_cursor_pages_without_overlap(client, admin_h):
    """The cursor path itself: pages of two over the three non-archived companies, no repeats, no
    gaps, and the walk ends by `paging.next` disappearing rather than by a page coming back empty."""
    seen, pages, after = [], 0, None
    while True:
        params = {"limit": 2, **({"after": after} if after else {})}
        j = client.get("/hubspot/crm/v3/objects/companies", headers=admin_h, params=params).json()
        assert j["results"], "a page in the middle of a cursor walk must not be empty"
        seen += [r["id"] for r in j["results"]]
        pages += 1
        nxt = (j.get("paging") or {}).get("next")
        if not nxt:
            break
        after = nxt["after"]
    assert pages == 2  # the cursor branch was actually taken
    assert len(seen) == len(set(seen)) == 3  # every non-archived company exactly once


def test_hubspot_last_page_omits_paging_next(client, admin_h):
    """The termination contract, asserted directly: a page that exhausts the type must not carry
    paging.next. Getting this wrong makes the official SDK's fetch_all loop forever."""
    j = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 100}
    ).json()
    assert j["results"]
    assert "next" not in (j.get("paging") or {})


def test_hubspot_read_one_record(client, admin_h):
    listed = client.get(
        "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    acme = next(r for r in listed if r["properties"].get("name") == "Acme Health")
    r = client.get(f"/hubspot/crm/v3/objects/companies/{acme['id']}", headers=admin_h)
    assert r.status_code == 200
    got = r.json()
    assert got["id"] == acme["id"]
    assert got["properties"]["domain"] == "acme-health.com"
    # HubSpot ids are numeric strings, and createdAt/updatedAt are ISO 8601
    assert got["id"].isdigit()
    assert got["createdAt"].endswith("Z")

    contact = client.get("/hubspot/crm/v3/objects/contacts", headers=admin_h).json()["results"][0]
    email = contact["properties"]["email"]
    for prop in ("email", "hs_additional_emails"):
        response = client.get(
            f"/hubspot/crm/v3/objects/contacts/{email.upper()}",
            headers=admin_h,
            params={"idProperty": prop, "properties": "firstname"},
        )
        assert response.status_code == 200
        assert response.json()["id"] == contact["id"]
        assert response.json()["properties"]["email"] == email

    root = "/hubspot/crm/v3/objects/contacts/"
    for value, query in [
        (contact["id"], {"idProperty": "email"}),
        (email, {"idProperty": "EMAIL"}),
        (email, {"idProperty": ""}),
        (email, [("idProperty", "bogus"), ("idProperty", "email")]),
    ]:
        response = client.get(root + value, headers=admin_h, params=query)
        assert (response.status_code, response.content) == (404, _MISSING_RECORD_PAGE)
    for value in (email, "nobody@example.com", contact["id"]):
        response = client.get(
            root + value,
            headers=admin_h,
            params={"idProperty": "email", "archived": "true"},
        )
        assert response.status_code == 400
        assert response.json()["message"] == (
            "Cannot fetch deleted objects by unique property. "
            "More than one deleted object may have the same unique property"
        )
        assert response.json()["category"] == "VALIDATION_ERROR"
    response = client.get(
        root + email,
        headers=admin_h,
        params=[("idProperty", "email"), ("idProperty", "bogus")],
    )
    assert response.status_code == 200
    response = client.get(
        root + "nobody@example.com",
        headers=admin_h,
        params={"idProperty": "email", "associations": "bogus"},
    )
    assert response.status_code == 400
    assert response.json()["message"] == "Unable to infer object type from: bogus"


def test_hubspot_reads_a_contact_by_its_email_for_a_caller_who_may_read_it(tmp_path):
    """A contact one user may read is found by its address for that user and for the admin, in
    each spelling real matched, and is the missing-record page for another user and for the
    spellings real did not match."""
    stored = "S\u0131a@EX\u00c4MPLE.com"
    records = [
        {
            "source_type": "hubspot",
            "doc_id": "em-sealed",
            "object_type": "contacts",
            "title": "Sia",
            "content": "Readers only.",
            "author_email": "rep@acme.com",
            "readers": ["bo@acme.com"],
            "properties": {"email": stored},
        },
        {
            "source_type": "hubspot",
            "doc_id": "em-open",
            "object_type": "contacts",
            "title": "Mia",
            "content": "Public contact.",
            "author_email": "mia@acme.com",
            "visibility": "public",
            "properties": {"email": "mia@acme.com"},
        },
    ]
    with corpus_client(tmp_path, records) as (client, settings):
        users = {u["email"]: u["token"] for u in client.get("/_meta/users").json()["users"]}
        admin, bo, mia = (
            {"Authorization": f"Bearer {token}"}
            for token in (settings.admin_token, users["bo@acme.com"], users["mia@acme.com"])
        )

        def read(value, headers):
            return client.get(
                f"/hubspot/crm/v3/objects/contacts/{quote(value, safe='')}",
                headers=headers,
                params={"idProperty": "email"},
            )

        for value in (
            stored,
            "sia@ex\u00e4mple.com",
            "\t\u017fia@EX\u00c4MPLE.COM\n",
            "\u001fS\u0130A@ex\u00e4mple.com  ",
            "s\u0131a@ex\u00e4mple.com",
        ):
            for headers in (admin, bo):
                served = read(value, headers)
                assert (served.status_code, served.json()["properties"]["email"]) == (200, stored)
        for value, headers in (
            (stored, mia),
            ("\u00a0" + stored, admin),
            ("\u2003" + stored, admin),
        ):
            missing = read(value, headers)
            assert (missing.status_code, missing.content) == (404, _MISSING_RECORD_PAGE)


def test_hubspot_batch_read_contacts_by_id_property(tmp_path):
    """The contacts batch/read matches primary email and its uppercase spelling, not arbitrary
    properties or record ids supplied under a property, as ``backlot.routers.hubspot.batch_read``
    records. Two spellings of one address yield one result. The lookup is scoped to the caller."""
    email = "sia@example.com"
    missing = "missing@example.com"
    props = {"email": email, "firstname": "Sia", "lastname": "Smith", "company": "Acme"}
    records = [
        {
            "source_type": "hubspot",
            "doc_id": "batch-sealed",
            "object_type": "contacts",
            "title": "Sia",
            "content": "Readers only.",
            "author_email": "rep@acme.com",
            "readers": ["bo@acme.com"],
            "properties": props,
        },
        {
            "source_type": "hubspot",
            "doc_id": "batch-public",
            "object_type": "contacts",
            "title": "Mia",
            "content": "Public contact.",
            "author_email": "mia@acme.com",
            "visibility": "public",
            "properties": {"email": "mia@acme.com"},
        },
    ]
    with corpus_client(tmp_path, records) as (client, settings):
        users = {u["email"]: u["token"] for u in client.get("/_meta/users").json()["users"]}
        admin, bo, mia = (
            {"Authorization": f"Bearer {token}"}
            for token in (settings.admin_token, users["bo@acme.com"], users["mia@acme.com"])
        )
        root = "/hubspot/crm/v3/objects/contacts"
        listed = client.get(root, headers=admin).json()["results"]
        contact = next(row for row in listed if row["properties"]["email"] == email)
        opened = next(row for row in listed if row["properties"]["email"] == "mia@acme.com")
        rid = contact["id"]
        rows = [
            (admin, {}, [{"id": rid}], [contact], []),
            (admin, {"idProperty": "hs_object_id"}, [{"id": rid}], [contact], []),
            (admin, {"idProperty": "email"}, [{"id": email}], [contact], []),
            (admin, {"idProperty": "email"}, [{"id": email.upper()}], [contact], []),
            (admin, {"idProperty": "email"}, [email], [contact], []),
            (admin, {"idProperty": "email"}, [{"id": rid}], [], [rid]),
            (admin, {"idProperty": "hs_additional_emails"}, [email], [contact], []),
            (admin, {"idProperty": "hs_additional_emails"}, [missing], [], [missing]),
            (admin, {"idProperty": "hs_unique_creation_key"}, ["no-key"], [], ["no-key"]),
            (admin, {"idProperty": "firstname"}, ["Sia"], [], ["Sia"]),
            (admin, {"idProperty": "lastname"}, ["Smith"], [], ["Smith"]),
            (admin, {"idProperty": "company"}, ["Acme"], [], ["Acme"]),
            (admin, {"idProperty": "phone"}, ["123456789"], [], ["123456789"]),
            (admin, {"idProperty": "firstname"}, [rid], [], [rid]),
            (admin, {"idProperty": "Email"}, [email], [], [email]),
            (admin, {"idProperty": "EMAIL"}, [email], [], [email]),
            (admin, {"idProperty": "HS_OBJECT_ID"}, [rid], [], [rid]),
            (admin, {"idProperty": "bogus"}, [rid], [], [rid]),
            (admin, {"idProperty": ""}, [rid], [], [rid]),
            (admin, {"idProperty": 5}, [rid], [], [rid]),
            (bo, {"idProperty": "email"}, [email], [contact], []),
            (mia, {"idProperty": "email"}, [email], [], [email]),
            (mia, {"idProperty": "hs_additional_emails"}, [email], [], [email]),
            (admin, {"idProperty": "email"}, [email, missing], [contact], [missing]),
            (admin, {"idProperty": "email"}, [email, email.upper()], [contact], [email.upper()]),
            (admin, {"idProperty": "email"}, [email, " " + email], [contact], [" " + email]),
            (admin, {"idProperty": "email"}, [email, email], [contact], []),
            (bo, {"idProperty": "email"}, [email.upper(), email], [contact], [email]),
            (mia, {"idProperty": "email"}, [email, email.upper()], [], [email, email.upper()]),
            (admin, {"idProperty": "email"}, [email, "mia@acme.com"], [contact, opened], []),
            (mia, {"idProperty": "email"}, [email, "mia@acme.com"], [opened], [email]),
        ]
        answered, expected = [], []
        for headers, options, inputs, results, missed in rows:
            r = client.post(
                root + "/batch/read", headers=headers, json={"inputs": inputs, **options}
            )
            body = _batch_body(r)
            response = {"status": "COMPLETE", "results": results}
            if missed:
                response["errors"] = [
                    {
                        "status": "error",
                        "category": "OBJECT_NOT_FOUND",
                        "message": "Could not get some CONTACT objects, they may be deleted or "
                        "not exist. Check that ids are valid.",
                        "context": {"ids": missed},
                    }
                ]
                response["numErrors"] = 1
            answered.append((r.status_code, body))
            expected.append((207 if missed else 200, response))
        assert answered == expected


def _each_route(client, company: str, headers: dict) -> list:
    """One request to each HubSpot route: the listing, a record, search, batch/read and the
    record's associations."""
    return [
        client.get("/hubspot/crm/v3/objects/companies", headers=headers),
        client.get(f"/hubspot/crm/v3/objects/companies/{company}", headers=headers),
        client.post("/hubspot/crm/v3/objects/companies/search", headers=headers, json={}),
        client.post(
            "/hubspot/crm/v3/objects/companies/batch/read",
            headers=headers,
            json={"inputs": [{"id": company}]},
        ),
        client.get(
            f"/hubspot/crm/v4/objects/companies/{company}/associations/contacts", headers=headers
        ),
    ]


_BEARER_SPELLINGS = [
    ("Bearer {key}", 200),
    (" Bearer {key}", 200),
    ("Bearer {key} ", 200),
    ("Bearer {key}\t", 200),
    ("bearer {key}", 401),
    ("BEARER {key}", 401),
    ("Bearer  {key}", 401),
    ("Bearer\t{key}", 401),
    ("Bearer {key} x", 401),
    ("token {key}", 401),
    ("Basic Zm9vOmJhcg==", 401),
    ("{key}", 401),
]


def test_hubspot_reads_the_bearer_scheme_spelled_exactly(client, admin_h, tokens_yaml):
    """Each of the five routes serves what `_bearer_credential` in `backlot.routers.hubspot`
    records as served, and answers the other spellings with the INVALID_AUTHENTICATION 401."""
    company = client.get("/hubspot/crm/v3/objects/companies", headers=admin_h).json()["results"][0]
    answered, expected = {}, {}
    for authorization, status in _BEARER_SPELLINGS:
        headers = {"Authorization": authorization.format(key=tokens_yaml["admin_token"])}
        for r in _each_route(client, company["id"], headers):
            row = (authorization, r.request.method, r.request.url.path)
            answered[row] = (
                r.status_code,
                r.json()["category"] if r.status_code == 401 else None,
            )
            expected[row] = (status, "INVALID_AUTHENTICATION" if status == 401 else None)
    assert answered == expected


def test_hubspot_unknown_object_type_is_400(client, admin_h):
    """A typo'd object type must not read as "this type has no records" — that silently turns a
    client bug into an empty result. An object type the caller simply cannot see any rows of is a
    different case and still returns an empty page.

    Measured against api.hubapi.com on 2026-08-21 (a key that authenticates but holds no CRM
    scopes, so a recognized type answers 403 and only an unrecognized one gets this far): the
    status is 400, the envelope carries `status` and `message` and no `category`, and a malformed
    objectTypeId gets a message of its own."""
    r = client.get("/hubspot/crm/v3/objects/widgets", headers=admin_h)
    assert r.status_code == 400
    assert _body(r) == {"status": "error", "message": "Unable to infer object type from: widgets"}
    for r in (
        client.post("/hubspot/crm/v3/objects/widgets/search", headers=admin_h, json={}),
        client.post(
            "/hubspot/crm/v3/objects/widgets/batch/read", headers=admin_h, json={"inputs": []}
        ),
    ):
        assert r.status_code == 400
        assert r.json()["message"] == "Unable to infer object type from: widgets"
    r = client.get("/hubspot/crm/v3/objects/0-9999", headers=admin_h)
    assert r.status_code == 400
    assert r.json()["message"] == "Invalid object or event type id: 0-9999"
    # The other side of the same line: a standard type this corpus holds no records of is still a
    # type, so it answers an empty page. These four were asked of api.hubapi.com on 2026-08-24 and
    # answered 403 MISSING_SCOPES, the same as `deals` — resolved before the scope check — so a 400
    # here would deny a type the vendor recognizes. `appointments` is plural-only: its singular is
    # one of the four the API does NOT resolve.
    for known in ("invoices", "orders", "subscriptions", "leads", "appointments", "lead"):
        r = client.get(f"/hubspot/crm/v3/objects/{known}", headers=admin_h)
        assert r.status_code == 200, (known, r.json())
        assert r.json()["results"] == []
    r = client.get("/hubspot/crm/v3/objects/appointment", headers=admin_h)
    assert r.status_code == 400
    assert r.json()["message"] == "Unable to infer object type from: appointment"
    # `meeting_events` names nothing, though `meeting_event` names `meetings` (`_CANONICAL`).
    r = client.get("/hubspot/crm/v3/objects/meeting_events", headers=admin_h)
    assert r.status_code == 400
    assert r.json()["message"] == "Unable to infer object type from: meeting_events"


@pytest.mark.parametrize(
    "asked,ok",
    [
        ("0-2", True),  # companies, the type this corpus holds
        ("0-3", True),  # deals: a real type, so an empty page rather than an error
        ("0-6", False),  # no standard object holds it
        ("0-41", False),
        ("0-166", False),
        ("0-400", False),
        ("2-12345", False),  # a custom object's id, which no corpus of Backlot defines
    ],
)
def test_hubspot_an_object_type_id_is_a_spelling_of_its_type(client, admin_h, asked, ok):
    """`/crm/v3/objects/0-3` IS deals. Checked against api.hubapi.com on 2026-08-23 with a
    scope-less key: each of the thirteen published ids answers 403 MISSING_SCOPES exactly as its
    name does, while an id no standard object holds answers 400 `Invalid object or event type
    id`."""
    r = client.get(f"/hubspot/crm/v3/objects/{asked}", headers=admin_h, params={"limit": 100})
    assert (r.status_code == 200) is ok, r.json()
    if not ok:
        assert r.json()["message"] == f"Invalid object or event type id: {asked}"
        return
    named = "companies" if asked == "0-2" else "deals"
    assert [row["id"] for row in r.json()["results"]] == [
        row["id"]
        for row in client.get(
            f"/hubspot/crm/v3/objects/{named}", headers=admin_h, params={"limit": 100}
        ).json()["results"]
    ]


def test_hubspot_0_18_0_72_0_64_are_their_types(tmp_path):
    """The three pairings the comment above `_TYPE_IDS` records, over a corpus holding one quote
    template."""
    from tests._helpers import client_for

    records = [
        {
            "source_type": "hubspot",
            "doc_id": "hs-quote-template",
            "object_type": "quote_templates",
            "title": "Standard",
            "content": "Standard template.",
            "author_email": "rep@acme.com",
            "created": "2026-03-01T09:00:00Z",
            "properties": {"hs_name": "Standard"},
        },
    ]
    settings = tiny_corpus(tmp_path, records)
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        rid = served_id("hubspot", "hs-quote-template")
        for asked, named, label in (
            ("0-18", "communications", "0-18 (COMMUNICATION)"),
            ("0-72", "deal_splits", "0-72 (DEAL_SPLIT)"),
            ("0-64", "quote_templates", "0-64 (QUOTE_TEMPLATE)"),
        ):
            listed = c.get(f"/hubspot/crm/v3/objects/{asked}", headers=h)
            assert listed.status_code == 200, (asked, listed.json())
            by_name = c.get(f"/hubspot/crm/v3/objects/{named}", headers=h)
            assert listed.json()["results"] == by_name.json()["results"], asked
            searched = c.post(f"/hubspot/crm/v3/objects/{asked}/search", headers=h, json={})
            assert searched.status_code == 200, asked
            assert searched.json()["total"] == (1 if asked == "0-64" else 0), asked
            archived = c.get(
                f"/hubspot/crm/v3/objects/{asked}", headers=h, params={"archived": "true"}
            )
            assert archived.status_code == 400, asked
            assert archived.json()["message"] == (
                f"Paging through deleted objects is not yet supported for object type {label}"
            )
        assert c.get(f"/hubspot/crm/v3/objects/0-64/{rid}", headers=h).json()["id"] == rid
        read = c.post(
            "/hubspot/crm/v3/objects/0-64/batch/read", headers=h, json={"inputs": [{"id": rid}]}
        )
        assert read.status_code == 200
        assert [r["id"] for r in read.json()["results"]] == [rid]
        for to in ("contacts", "0-18"):
            linked = c.get(f"/hubspot/crm/v4/objects/0-64/{rid}/associations/{to}", headers=h)
            assert (linked.status_code, linked.json()) == (200, {"results": []}), to


_MEASURED_TYPE_IDS = [
    ("0-53", "invoices"),
    ("0-54", "marketing_events"),
    ("0-69", "subscriptions"),
    ("0-74", "goal_targets"),
    ("0-115", "users"),
    ("0-123", "orders"),
    ("0-136", "leads"),
    ("0-142", "carts"),
    ("0-145", "partner_clients"),
    ("0-162", "services"),
    ("0-410", "courses"),
    ("0-420", "listings"),
    ("0-421", "appointments"),
]


@pytest.fixture(scope="module")
def measured_types(tmp_path_factory):
    """One record of each type `_MEASURED_TYPE_IDS` names."""
    return tiny_corpus(
        tmp_path_factory.mktemp("measured_types"),
        [
            {
                "source_type": "hubspot",
                "doc_id": f"hs-{named}",
                "object_type": named,
                "title": named,
                "content": f"One of {named}.",
                "author_email": "rep@acme.com",
                "created": "2026-03-01T09:00:00Z",
            }
            for _, named in _MEASURED_TYPE_IDS
        ],
    )


@pytest.mark.parametrize("asked,named", _MEASURED_TYPE_IDS)
def test_hubspot_a_measured_type_id_is_its_type(measured_types, asked, named):
    """The thirteen pairings the comment above `_TYPE_IDS` records from real's 403s, over a corpus
    holding one record of each of the thirteen types, so an id read as any other type lists another
    type's record or nothing."""
    from tests._helpers import client_for

    settings = measured_types
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        by_id = c.get(f"/hubspot/crm/v3/objects/{asked}", headers=h)
        assert by_id.status_code == 200, by_id.json()
        assert [r["id"] for r in by_id.json()["results"]] == [served_id("hubspot", f"hs-{named}")]


def test_hubspot_one_type_stated_both_ways_is_one_type(tmp_path):
    """A portal has ONE `deals` type, so no HubSpot response can show a record under
    `/objects/deal/{id}` that `/objects/deal` never lists. Resolving to the first spelling that
    exists did exactly that to a corpus stating both: each list path served its own half while
    get-one and batch read accepted either."""
    from tests._helpers import client_for

    records = [
        {
            "source_type": "hubspot",
            "doc_id": "hs-singular",
            "object_type": "deal",
            "title": "Acme renewal",
            "content": "Renewal.",
            "author_email": "rep@acme.com",
            "created": "2026-03-01T09:00:00Z",
            "properties": {"dealname": "Acme renewal"},
        },
        {
            "source_type": "hubspot",
            "doc_id": "hs-plural",
            "object_type": "deals",
            "title": "Beta",
            "content": "Beta.",
            "author_email": "rep@acme.com",
            "created": "2026-03-02T09:00:00Z",
            "properties": {"dealname": "Beta"},
        },
    ]
    settings = tiny_corpus(tmp_path, records)
    # A second client over a different DB in this module, so the app is re-imported: the lifespan
    # writes its connection onto module-level state (see `client_for`).
    with client_for(settings, reload=True) as c:
        h = {"Authorization": f"Bearer {settings.admin_token}"}
        both = {served_id("hubspot", "hs-singular"), served_id("hubspot", "hs-plural")}
        for asked in ("deal", "deals"):
            listed = c.get(f"/hubspot/crm/v3/objects/{asked}", headers=h, params={"limit": 100})
            assert {r["id"] for r in listed.json()["results"]} == both, asked
            searched = c.post(f"/hubspot/crm/v3/objects/{asked}/search", headers=h, json={})
            assert searched.json()["total"] == 2, asked
            for rid in both:
                assert c.get(f"/hubspot/crm/v3/objects/{asked}/{rid}", headers=h).status_code == 200


_COMPANY_SPELLINGS = [
    "companies",
    "company",
    "Companies",
    "COMPANY",
    "companie\u017f",
    "compan\u0131es",
]


def test_hubspot_a_standard_type_answers_to_either_spelling(client, admin_h):
    """HubSpot resolves the path segment through its object-type registry, so `/objects/company`
    reaches the same records as `/objects/companies` — measured: both answer 403 MISSING_SCOPES on
    a scope-less key, where an unrecognized word answers 400. A corpus states one spelling or the
    other, and neither may hide its records from the vendor's own path. Either is read in upper
    case on each route, as `_canonical` records."""
    plural_ids = [
        r["id"]
        for r in client.get(
            "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"limit": 100}
        ).json()["results"]
    ]
    bodies = {"search": {"limit": 100}, "batch/read": {"inputs": [{"id": i} for i in plural_ids]}}
    answered, expected = {}, {}
    for asked in _COMPANY_SPELLINGS:
        listed = client.get(
            f"/hubspot/crm/v3/objects/{asked}", headers=admin_h, params={"limit": 100}
        ).json()["results"]
        # and a record of that type resolves under both spellings, while another type's does not
        got = client.get(f"/hubspot/crm/v3/objects/{asked}/{plural_ids[0]}", headers=admin_h)
        other = client.get(f"/hubspot/crm/v3/objects/tickets/{plural_ids[0]}", headers=admin_h)
        answered[asked] = [[r["id"] for r in listed], got.status_code, other.status_code]
        expected[asked] = [plural_ids, 200, 404]
        for route, body in bodies.items():
            spelt = client.post(
                f"/hubspot/crm/v3/objects/{asked}/{route}", headers=admin_h, json=body
            )
            plural = client.post(
                f"/hubspot/crm/v3/objects/companies/{route}", headers=admin_h, json=body
            )
            spelt_body = _batch_body(spelt) if route == "batch/read" else spelt.json()
            plural_body = _batch_body(plural) if route == "batch/read" else plural.json()
            answered[asked].append((spelt.status_code, plural.status_code, spelt_body))
            expected[asked].append((200, 200, plural_body))
    assert answered == expected


def test_hubspot_standard_type_with_no_records_is_an_empty_page(client, admin_h):
    """`deals` exists in every HubSpot portal whether or not any deal does, so an empty one is an
    empty listing — not an unknown type. The official LlamaIndex reader pages deals unconditionally,
    so 404-ing here would break it against any corpus that happens to have none."""
    r = client.get("/hubspot/crm/v3/objects/deals", headers=admin_h)
    assert r.status_code == 200
    assert r.json()["results"] == []
    assert "next" not in (r.json().get("paging") or {})


def test_hubspot_unresolvable_cursor_is_400(client, admin_h):
    """An `after` that names no record must fail, not silently restart from the first page — a
    client resuming with a stale cursor would otherwise re-read the whole type as if it were new."""
    r = client.get(
        "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"after": "0000000000"}
    )
    assert r.status_code == 400


def test_hubspot_missing_record_is_404(client, admin_h):
    answered, expected = [], []
    for path, sniff in [
        ("/crm/v3/objects/companies/999999999999", None),
        ("/crm/v3/objects/contacts/1", None),
        ("/crm/v3/owners/999999999", "nosniff"),
    ]:
        for accept in (None, "*/*", "application/json"):
            request = client.build_request("GET", "/hubspot" + path, headers=admin_h)
            if accept is None:
                del request.headers["Accept"]
            else:
                request.headers["Accept"] = accept
            r = client.send(request)
            answered.append(
                (
                    path,
                    accept,
                    r.status_code,
                    r.content,
                    r.headers.get("content-type"),
                    r.headers.get("cache-control"),
                    r.headers.get("x-content-type-options"),
                    r.headers.get("x-hubspot-notfound"),
                )
            )
            page = accept != "application/json"
            expected.append(
                (
                    path,
                    accept,
                    404,
                    _MISSING_RECORD_PAGE if page else b"",
                    _PAGE_TYPE if page else None,
                    "must-revalidate,no-cache,no-store",
                    sniff,
                    "true",
                )
            )
    assert answered == expected


_MISSING_RECORD_PAGE = (
    b"<html>\n<head>\n"
    b'<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>\n'
    b"<title>Error 404 Not Found</title>\n</head>\n"
    b"<body><h2>HTTP ERROR 404</h2>\n<p>Resource not found</p>\n</body>\n</html>\n"
)


def test_hubspot_unauth_is_401(client):
    assert client.get("/hubspot/crm/v3/objects/companies").status_code == 401


@pytest.mark.parametrize("authorization", [None, "Bearer nope"])
def test_hubspot_refuses_an_unserved_operation_for_its_credential(client, authorization):
    """An operation HubSpot publishes and no route here serves, sent with no key or one that names
    nothing, is the INVALID_AUTHENTICATION 401 a served route answers, ahead of an object type real
    can't resolve, as `refuse_an_unserved_operation` in `backlot.routers.hubspot` records, not
    FastAPI's 404 or 405."""
    headers = {"Authorization": authorization} if authorization else {}
    operations = (
        ("POST", "/hubspot/crm/v3/objects/contacts"),
        ("PATCH", "/hubspot/crm/v3/objects/contacts/abc123"),
        ("DELETE", "/hubspot/crm/v3/objects/contacts/abc123"),
        ("POST", "/hubspot/crm/v3/objects/contacts/batch/create"),
        ("DELETE", "/hubspot/crm/v4/objects/contacts/1/associations/companies/2"),
        ("POST", "/hubspot/crm/v4/associations/contacts/companies/batch/read"),
        ("POST", "/hubspot/crm/v4/associations/usage/high-usage-report/abc"),
        ("PATCH", "/hubspot/crm/v3/objects/zzz/1"),
        ("DELETE", "/hubspot/crm/v3/objects/2-999/1"),
        ("POST", "/hubspot/crm/v3/properties/contacts"),
        ("GET", "/hubspot/crm/v3/lists/1"),
        ("PUT", "/hubspot/crm/v3/lists/1/memberships/add"),
        ("GET", "/hubspot/account-info/v3/api-usage/daily/private-apps"),
    )
    answered = {}
    for method, path in operations:
        r = client.request(method, path, headers=headers, json={})
        answered[(method, path)] = (r.status_code, _body(r))
    refusal = {
        "status": "error",
        "message": "Authentication credentials not found. This API supports OAuth 2.0 authentication "
        "and you can find more details at "
        "https://developers.hubspot.com/docs/methods/auth/oauth-overview",
        "category": "INVALID_AUTHENTICATION",
    }
    assert answered == {operation: (401, refusal) for operation in operations}


_JSON = "application/json;charset=utf-8"
_PAGE_TYPE = "text/html;charset=iso-8859-1"
_ID = "x-hubspot-correlation-id"
_AUTH_FAILURE = "x-hubspot-auth-failure"
_NOT_FOUND = "x-hubspot-notfound"

# (method, path, credential, body, status, content type, x-hubspot headers), as `correlate`,
# `_unauthenticated`, `_record_id`, `_missing_record` and `put_a_correlation_id_on_hubspot_answers`
# record them.
_CORRELATED = [
    ("GET", "/crm/v3/objects/contacts?limit=1", "key", None, 200, _JSON, {_ID}),
    ("POST", "/crm/v3/objects/contacts/search", "key", {}, 200, _JSON, {_ID}),
    (
        "POST",
        "/crm/v3/objects/contacts/batch/read",
        "key",
        {"inputs": [{"id": "1"}]},
        207,
        _JSON,
        {_ID},
    ),
    ("GET", "/crm/v3/objects/contacts", None, None, 401, _JSON, {_ID, _AUTH_FAILURE}),
    (
        "GET",
        "/crm/v3/objects/contacts",
        "Bearer nope",
        None,
        401,
        _JSON,
        {_ID, _AUTH_FAILURE},
    ),
    (
        "GET",
        "/crm/v3/objects/contacts",
        "bearer",
        None,
        401,
        _JSON,
        {_ID, _AUTH_FAILURE},
    ),
    ("PATCH", "/crm/v3/objects/contacts/1", None, {}, 401, _JSON, {_ID, _AUTH_FAILURE}),
    ("GET", "/crm/v3/objects/contacts/abc", "key", None, 404, _JSON, {_ID, _NOT_FOUND}),
    ("GET", "/crm/v3/objects/contacts/-1", "key", None, 404, _JSON, {_ID, _NOT_FOUND}),
    (
        "GET",
        "/crm/v3/objects/contacts/nope%2Fx",
        "key",
        None,
        404,
        _JSON,
        {_ID, _NOT_FOUND},
    ),
    (
        "GET",
        "/crm/v4/objects/contacts/nope%2Fx/associations/companies",
        "key",
        None,
        404,
        _JSON,
        {_ID, _NOT_FOUND},
    ),
    (
        "GET",
        "/crm/v4/objects/contacts/abc/associations/companies",
        "key",
        None,
        404,
        _JSON,
        {_ID, _NOT_FOUND},
    ),
    ("GET", "/crm/v3/objects/contacts/1", "key", None, 404, _PAGE_TYPE, {_ID, _NOT_FOUND}),
    ("GET", "/crm/v3/objects/nosuch/1", "key", None, 400, _JSON, {_ID}),
    ("GET", "/crm/v3/objects/contacts?after=bogus", "key", None, 400, _JSON, {_ID}),
    ("PATCH", "/crm/v3/objects/contacts/1", "key", {}, 403, _JSON, {_ID}),
    ("PUT", "/crm/v3/objects/contacts/1", "key", None, 405, None, {_ID}),
    ("GET", "/crm/v3/nosuch", "key", None, 404, "application/json", set()),
    ("GET", "/CRM/v3/objects/contacts", "key", None, 404, "application/json", set()),
]


def test_hubspot_names_every_answer_by_a_correlation_id(client, admin_h):
    """Each row is an answer of real's: every one carries `x-hubspot-correlation-id` but the 404 its
    front gives a path no route serves, a JSON one comes under `application/json;charset=utf-8`, a
    401 carries `x-hubspot-auth-failure` and a 404 about a record id `x-hubspot-notfound`. An error
    body carries the id as `correlationId`, right after `message`; a 200's and a 207's carry none.
    That 404's body is `{"detail": "Not Found"}`, where real's front answers its own page. One
    request asked twice gets one id, and each is a version 7 UUID."""
    key = admin_h["Authorization"].removeprefix("Bearer ")
    credentials = {"key": f"Bearer {key}", "bearer": f"bearer {key}"}
    answered, expected, ids = {}, {}, {}
    for method, path, credential, body, status, content_type, headers in _CORRELATED:
        authorization = credentials.get(credential, credential)
        sent = {"Authorization": authorization} if authorization else {}
        r = client.request(method, f"/hubspot{path}", headers=sent, json=body)
        members = None
        if r.headers.get("content-type") == _JSON and r.status_code >= 400:
            members = list(r.json())[:3]
            assert r.json()["correlationId"] == r.headers[_ID], (method, path)
            assert r.headers["content-length"] == str(len(r.content)), (method, path)
        elif r.headers.get("content-type") == _JSON:
            assert "correlationId" not in r.json(), (method, path)
        named = {
            k
            for k in r.headers
            if k.startswith("x-hubspot") and not k.startswith("x-hubspot-ratelimit")
        }
        answered[(method, path, credential)] = (
            r.status_code,
            r.headers.get("content-type"),
            named,
            members,
        )
        error = content_type == _JSON and status >= 400
        expected[(method, path, credential)] = (
            status,
            content_type,
            headers,
            ["status", "message", "correlationId"] if error else None,
        )
        if _ID in r.headers:
            ids[(method, path, credential)] = r.headers[_ID]
    assert answered == expected
    for rid in ids.values():
        parsed = uuid.UUID(rid)
        assert (parsed.version, parsed.variant) == (7, uuid.RFC_4122)
    again = client.get("/hubspot/crm/v3/objects/contacts?limit=1", headers=admin_h)
    assert again.headers[_ID] == ids[("GET", "/crm/v3/objects/contacts?limit=1", "key")]
    assert len(set(ids.values())) == len({(m, p) for m, p, _ in ids})


_DAILY = ("x-hubspot-ratelimit-daily", "x-hubspot-ratelimit-daily-remaining")
_WINDOW = (
    "x-hubspot-ratelimit-max",
    "x-hubspot-ratelimit-remaining",
    "x-hubspot-ratelimit-interval-milliseconds",
    "x-hubspot-ratelimit-secondly",
    "x-hubspot-ratelimit-secondly-remaining",
)


def _limits(daily_remaining: int | None, remaining: int | None = None) -> dict[str, str]:
    """The `x-hubspot-ratelimit-*` headers of an answer whose day has ``daily_remaining`` left, and
    whose 10-second window ``remaining``, None for an answer that carries none of them."""
    headers = {} if daily_remaining is None else dict(zip(_DAILY, ("250000", str(daily_remaining))))
    if remaining is not None:
        values = ("100", str(remaining), "10000", "10", str(remaining // 10))
        headers |= dict(zip(_WINDOW, values))
    return headers


# (method, path, credential, Accept, body, status, the `x-hubspot-ratelimit-*` headers), sent in
# this order within one second, as `rate_limit_headers` and `RateLimitCounts` record them.
_RATE_LIMITED = [
    ("GET", "/crm/v3/objects/contacts?limit=1", "key", None, None, 200, _limits(249999, 99)),
    ("POST", "/crm/v3/objects/contacts/search", "key", None, {}, 200, _limits(249999)),
    ("GET", "/crm/v3/objects/contacts", None, None, None, 401, {}),
    ("GET", "/crm/v3/objects/contacts", "Bearer nope", None, None, 401, {}),
    ("OPTIONS", "/crm/v3/objects/contacts", "key", None, None, 401, {}),
    ("GET", "/crm/v3/nosuch", "key", None, None, 404, {}),
    ("PUT", "/crm/v3/objects/contacts/1", "key", None, None, 405, {}),
    ("GET", "/crm/v3/objects/contacts", "key", "text/html", None, 406, {}),
    ("GET", "/crm/v3/objects/contacts/1", "key", None, None, 404, _limits(249998, 98)),
    ("PATCH", "/crm/v3/objects/contacts/1", "key", None, {}, 403, _limits(249997, 97)),
    ("POST", "/crm/v3/objects/widgets/search", "key", None, {}, 400, _limits(249998)),
    (
        "POST",
        "/crm/v4/associations/contacts/companies/batch/create",
        "key",
        None,
        {"inputs": []},
        403,
        _limits(249997),
    ),
    (
        "GET",
        "/crm/v4/objects/contacts/abc/associations/companies",
        "key",
        None,
        None,
        404,
        _limits(249996, 96),
    ),
    (
        "POST",
        "/crm/v3/objects/contacts/batch/read",
        "key",
        None,
        {"inputs": [{"id": "1"}]},
        207,
        _limits(249995, 95),
    ),
    ("HEAD", "/crm/v3/objects/contacts?limit=1", "key", None, None, 200, _limits(249994, 94)),
]


def test_hubspot_reports_its_rate_limits_on_the_answers_real_reports_them_on(
    client, admin_h, monkeypatch
):
    """A keyed answer carries the two daily headers but a 401, a 405, a 406 and the front's 404, and
    the other five as well but under search and `/crm/v4/associations/`. Those two share a day of
    their own, and an answer with none of the headers counts against neither count."""
    from backlot.routers.hubspot import RateLimitCounts

    counts = RateLimitCounts(clock=lambda: 1_793_059_200.0)
    monkeypatch.setattr(client.app.state, "hubspot_rate_limits", counts, raising=False)
    key = admin_h["Authorization"]
    answered, expected = [], []
    for method, path, credential, accept, body, status, limits in _RATE_LIMITED:
        sent = {"Authorization": key if credential == "key" else credential} if credential else {}
        if accept:
            sent["Accept"] = accept
        r = client.request(method, f"/hubspot{path}", headers=sent, json=body)
        reported = {k: v for k, v in r.headers.items() if k.startswith("x-hubspot-ratelimit")}
        answered.append((method, path, credential, r.status_code, reported))
        expected.append((method, path, credential, status, limits))
    assert answered == expected


# The requests counted in `RateLimitCounts` (the second, the key, and the ``windowed`` its `count`
# takes), and the headers of the last.
_COUNTED = [
    pytest.param([(0.0, "a", True)], _limits(249999, 99), id="one"),
    pytest.param([(i * 0.3, "a", True) for i in range(5)], _limits(249995, 95), id="five in 1.5 s"),
    pytest.param(
        [(0.0, "a", True), (5.0, "a", True), (10.5, "a", True)],
        _limits(249997, 98),
        id="the first slides out",
    ),
    pytest.param(
        [(t, "a", True) for t in (0.0, 1.0, 2.0, 13.0)],
        _limits(249996, 99),
        id="11 seconds with none",
    ),
    pytest.param([(0.0, "a", True)] * 105, _limits(249895, 0), id="past the window"),
    pytest.param(
        [(0.0, "a", False), (0.0, "a", False)], _limits(249998), id="search or v4 associations"
    ),
    pytest.param(
        [(0.0, "a", False), (0.0, "a", True)],
        _limits(249999, 99),
        id="search leaves the other count",
    ),
    pytest.param([(0.0, "a", True), (0.0, "b", True)], _limits(249999, 99), id="another key"),
    pytest.param(
        [(86399.0, "a", True), (86401.0, "a", True)],
        _limits(249999, 98),
        id="the next day in UTC",
    ),
]


@pytest.mark.parametrize(("counted", "headers"), _COUNTED)
def test_hubspots_rate_limit_counts_slide_over_10_seconds_and_turn_over_with_the_day(
    counted, headers
):
    from backlot.routers.hubspot import RateLimitCounts

    now = [0.0]
    counts = RateLimitCounts(clock=lambda: 1_793_059_200.0 + now[0])
    for now[0], key, windowed in counted:
        last = counts.count(key, windowed)
    assert last == headers


def test_hubspots_daily_limit_is_a_setting(monkeypatch):
    from backlot.config import get_settings
    from backlot.routers.hubspot import RateLimitCounts

    monkeypatch.setattr(get_settings(), "hubspot_per_day", 500000)
    headers = RateLimitCounts(clock=lambda: 0.0).count("a", True)
    assert headers["x-hubspot-ratelimit-daily"] == "500000"
    assert headers["x-hubspot-ratelimit-daily-remaining"] == "499999"


_CONTACT_SCOPES = [
    "crm.schemas.contacts.write",
    "crm.objects.contacts.write",
    "crm.objects.contacts.sensitive.write.v2",
    "crm.objects.contacts.highly_sensitive.write.v2",
]


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize(
    ("object_type", "scopes"),
    [
        ("contacts", _CONTACT_SCOPES),
        ("contact", _CONTACT_SCOPES),
        ("CONTACTS", _CONTACT_SCOPES),
        ("0-1", _CONTACT_SCOPES),
        (
            "companies",
            [
                "crm.objects.companies.write",
                "crm.schemas.companies.write",
                "crm.objects.companies.highly_sensitive.write.v2",
                "crm.objects.companies.sensitive.write.v2",
            ],
        ),
        (
            "deals",
            [
                "crm.objects.deals.write",
                "crm.schemas.deals.write",
                "crm.objects.deals.sensitive.write.v2",
                "crm.objects.deals.highly_sensitive.write.v2",
            ],
        ),
        ("quotes", ["crm.schemas.quotes.write", "crm.objects.quotes.write", "cpq.quotes.write"]),
        (
            "orders",
            ["crm.schemas.orders.write", "crm.objects.orders.write", "crm.pipelines.orders.write"],
        ),
    ],
)
def test_hubspot_refuses_a_record_write_for_the_scopes_of_its_type(
    client, admin_h, method, object_type, scopes
):
    """`PATCH` and `DELETE` on a record, with a key that resolves, are the 403 MISSING_SCOPES naming
    the type's write scopes, as `_WRITE_SCOPES` in `backlot.routers.hubspot` records. `1` names no
    record: the scopes come before the record is looked up."""
    r = client.request(method, f"/hubspot/crm/v3/objects/{object_type}/1", headers=admin_h)
    assert r.status_code == 403
    assert list(r.json()) == ["status", "message", "correlationId", "errors", "links", "category"]
    assert _body(r) == {
        "status": "error",
        "message": "This app hasn't been granted all required scopes to make this call. "
        "Read more about required scopes here: https://developers.hubspot.com/scopes.",
        "errors": [
            {
                "message": "One or more of the following scopes are required.",
                "context": {"requiredGranularScopes": scopes},
            }
        ],
        "links": {"scopes": "https://developers.hubspot.com/scopes"},
        "category": "MISSING_SCOPES",
    }


@pytest.mark.parametrize("method", ["PATCH", "DELETE"])
@pytest.mark.parametrize(
    ("object_type", "status", "body"),
    [
        ("zzz", 400, {"status": "error", "message": "Unable to infer object type from: zzz"}),
        ("2-999", 400, {"status": "error", "message": "Invalid object or event type id: 2-999"}),
    ],
)
def test_hubspot_checks_a_record_writes_type_before_its_scopes(
    client, admin_h, method, object_type, status, body
):
    """With a key that resolves, a type real can't resolve is its 400 ahead of the scopes
    (`refuse_an_unserved_operation` in `backlot.routers.hubspot`)."""
    r = client.request(method, f"/hubspot/crm/v3/objects/{object_type}/1", headers=admin_h)
    assert (r.status_code, _body(r)) == (status, body)


_COMPANY_SCOPES = [
    "crm.objects.companies.write",
    "crm.schemas.companies.write",
    "crm.objects.companies.highly_sensitive.write.v2",
    "crm.objects.companies.sensitive.write.v2",
]
_QUOTE_SCOPES = ["crm.schemas.quotes.write", "crm.objects.quotes.write", "cpq.quotes.write"]
_ORDER_SCOPES = [
    "crm.schemas.orders.write",
    "crm.objects.orders.write",
    "crm.pipelines.orders.write",
]


def _scopes_refused(r) -> list[str]:
    assert (r.status_code, r.json()["category"]) == (403, "MISSING_SCOPES")
    return r.json()["errors"][0]["context"]["requiredGranularScopes"]


_INPUTS = {"inputs": []}


@pytest.mark.parametrize(
    ("method", "path", "body", "scopes"),
    [
        ("POST", "/crm/v3/objects/contacts", _INPUTS, _CONTACT_SCOPES),
        ("POST", "/crm/v3/objects/0-1", _INPUTS, _CONTACT_SCOPES),
        ("POST", "/crm/v3/objects/quotes", _INPUTS, _QUOTE_SCOPES),
        ("POST", "/crm/v3/objects/contacts/batch/archive", _INPUTS, _CONTACT_SCOPES),
        ("POST", "/crm/v3/objects/contacts/batch/create", _INPUTS, _CONTACT_SCOPES),
        ("POST", "/crm/v3/objects/companies/batch/update", _INPUTS, _COMPANY_SCOPES),
        ("POST", "/crm/v3/objects/contacts/batch/upsert", _INPUTS, _CONTACT_SCOPES),
        (
            "POST",
            "/crm/v3/objects/contacts/merge",
            {"primaryObjectId": "1", "objectIdToMerge": "2"},
            _CONTACT_SCOPES,
        ),
        ("DELETE", "/crm/v4/objects/contacts/1/associations/companies/2", _INPUTS, _CONTACT_SCOPES),
        ("PUT", "/crm/v4/objects/companies/1/associations/contacts/2", [], _COMPANY_SCOPES),
        ("PUT", "/crm/v4/objects/quotes/1/associations/default/tickets/2", _INPUTS, _QUOTE_SCOPES),
        (
            "POST",
            "/crm/v4/associations/contacts/companies/batch/create",
            _INPUTS,
            _CONTACT_SCOPES + _COMPANY_SCOPES,
        ),
        (
            "POST",
            "/crm/v4/associations/companies/contacts/batch/archive",
            _INPUTS,
            _CONTACT_SCOPES + _COMPANY_SCOPES,
        ),
        (
            "POST",
            "/crm/v4/associations/quotes/orders/batch/associate/default",
            _INPUTS,
            _ORDER_SCOPES + _QUOTE_SCOPES,
        ),
        (
            "POST",
            "/crm/v4/associations/CONTACTS/company/batch/labels/archive",
            _INPUTS,
            _CONTACT_SCOPES + _COMPANY_SCOPES,
        ),
        ("POST", "/crm/v4/associations/contacts/contacts/batch/create", _INPUTS, _CONTACT_SCOPES),
    ],
)
def test_hubspot_refuses_a_keyed_write_for_the_scopes_of_its_types(
    client, admin_h, method, path, body, scopes
):
    """With a key that resolves, each write with the body real answered it for is the 403
    MISSING_SCOPES. A v4 record association names its first type's scopes, and a v4 association
    batch write both types', in `_PAIR_ORDER`, as `refuse_an_unserved_operation` in
    `backlot.routers.hubspot` records."""
    r = client.request(method, f"/hubspot{path}", headers=admin_h, json=body)
    assert _scopes_refused(r) == scopes


_NULL_BODY = {
    "status": "error",
    "message": "validation error",
    "errors": ["The request body may not be null"],
}
_INTERNAL_ERROR = {"status": "error", "message": "internal error"}
_CONTACTS_REFUSED = {
    "status": "error",
    "message": "This app hasn't been granted all required scopes to make this call. "
    "Read more about required scopes here: https://developers.hubspot.com/scopes.",
    "errors": [
        {
            "message": "One or more of the following scopes are required.",
            "context": {"requiredGranularScopes": _CONTACT_SCOPES},
        }
    ],
    "links": {"scopes": "https://developers.hubspot.com/scopes"},
    "category": "MISSING_SCOPES",
}


@pytest.mark.parametrize(
    ("method", "path", "content_type", "content", "status", "body"),
    [
        ("POST", "/crm/v3/objects/contacts", None, "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/contacts", "", "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/contacts", "   ", "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/contacts", "\t", "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/deals/batch/upsert", None, "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/tickets", None, "", 400, _NULL_BODY),
        ("POST", "/crm/v3/objects/tickets/batch/archive", None, "", 400, _NULL_BODY),
        (
            "POST",
            "/crm/v4/associations/contacts/companies/batch/create",
            None,
            "",
            500,
            _INTERNAL_ERROR,
        ),
        (
            "POST",
            "/crm/v4/associations/contacts/companies/batch/create",
            "",
            "",
            500,
            _INTERNAL_ERROR,
        ),
        (
            "POST",
            "/crm/v4/associations/tickets/contacts/batch/archive",
            None,
            "",
            500,
            _INTERNAL_ERROR,
        ),
        ("POST", "/crm/v3/objects/contacts/merge", None, "", 403, _CONTACTS_REFUSED),
        (
            "PUT",
            "/crm/v4/objects/contacts/1/associations/companies/2",
            None,
            "",
            403,
            _CONTACTS_REFUSED,
        ),
        ("POST", "/crm/v3/objects/contacts", "application/json", "{", 403, _CONTACTS_REFUSED),
        ("POST", "/crm/v3/objects/contacts", "application/json", "", 403, _CONTACTS_REFUSED),
        ("POST", "/crm/v3/objects/contacts", None, "{}", 403, _CONTACTS_REFUSED),
    ],
)
def test_hubspot_answers_a_keyed_write_with_no_body_and_no_content_type(
    client, admin_h, method, path, content_type, content, status, body
):
    """Each row is what `refuse_an_unserved_operation` in `backlot.routers.hubspot` records."""
    headers = {**admin_h, **({} if content_type is None else {"Content-Type": content_type})}
    r = client.request(method, f"/hubspot{path}", headers=headers, content=content)
    assert (r.status_code, _body(r)) == (status, body)


@pytest.mark.parametrize(
    ("method", "path", "name"),
    [
        ("POST", "/crm/v3/objects/zzz", "zzz"),
        ("POST", "/crm/v3/objects/zzz/batch/create", "zzz"),
        ("POST", "/crm/v3/objects/zzz/merge", "zzz"),
        ("PUT", "/crm/v4/objects/contacts/1/associations/zzz/2", "zzz"),
        ("POST", "/crm/v4/associations/zzz/companies/batch/create", "zzz"),
        ("POST", "/crm/v4/associations/contacts/zzz/batch/create", "zzz"),
    ],
)
def test_hubspot_checks_a_keyed_writes_types_before_its_body_and_scopes(
    client, admin_h, method, path, name
):
    """A type real can't resolve, on either side of a v4 pair, is its 400 ahead of the body and the
    scopes (`refuse_an_unserved_operation` in `backlot.routers.hubspot`)."""
    r = client.request(method, f"/hubspot{path}", headers=admin_h)
    assert (r.status_code, _body(r)) == (
        400,
        {"status": "error", "message": f"Unable to infer object type from: {name}"},
    )


@pytest.mark.parametrize(
    ("user_id", "message"),
    [
        ("1", "This is not a valid userId (1) for your portal "),
        ("-2147483648", "This is not a valid userId (-2147483648) for your portal "),
        ("%2B1", "This is not a valid userId (1) for your portal "),
        ("01", "This is not a valid userId (1) for your portal "),
        ("%D9%A1", "This is not a valid userId (1) for your portal "),
        ("2147483648", "Unable to parse value for path parameter: userId"),
        ("1.0", "Unable to parse value for path parameter: userId"),
        ("abc", "Unable to parse value for path parameter: userId"),
        ("%201", "Unable to parse value for path parameter: userId"),
        ("%F0%9D%9F%8F", "Unable to parse value for path parameter: userId"),
        pytest.param(
            "1" * 5000, "Unable to parse value for path parameter: userId", id="5000-ones"
        ),
        pytest.param(
            "0" * 4400 + "7", "This is not a valid userId (7) for your portal ", id="4400-zeros-7"
        ),
    ],
)
def test_hubspot_refuses_a_high_usage_report_for_its_user_id(client, admin_h, user_id, message):
    """Each row is the `userId` 400 of `refuse_an_unserved_operation` in `backlot.routers.hubspot`,
    sent with a body that doesn't parse."""
    r = client.post(
        f"/hubspot/crm/v4/associations/usage/high-usage-report/{user_id}",
        headers={**admin_h, "Content-Type": "application/json"},
        content="{",
    )
    assert (r.status_code, _body(r)) == (400, {"status": "error", "message": message})


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("PATCH", "/hubspot/crm/v3/objects/tickets/1", 405),
        ("DELETE", "/hubspot/crm/v3/objects/tickets/1", 405),
        ("POST", "/hubspot/crm/v3/objects/tickets", 405),
        ("POST", "/hubspot/crm/v3/objects/tickets/merge", 405),
        ("POST", "/hubspot/crm/v3/objects/tickets/batch/create", 404),
        ("DELETE", "/hubspot/crm/v4/objects/tickets/2/associations/contacts/2", 404),
        ("POST", "/hubspot/crm/v4/associations/contacts/tickets/batch/create", 404),
        ("POST", "/hubspot/crm/v4/associations/contacts/companies/batch/read", 404),
    ],
)
def test_hubspot_leaves_the_other_keyed_operations_to_the_router(
    client, admin_h, method, path, status
):
    """Each row goes on to the router from `refuse_an_unserved_operation` in
    `backlot.routers.hubspot`: a type outside `_WRITE_SCOPES`, or the v4 `batch/read`."""
    assert client.request(method, path, headers=admin_h, json={"inputs": []}).status_code == status


def test_hubspot_answers_a_record_patch_that_does_not_parse_with_the_scopes(client, admin_h):
    """A `PATCH` body that doesn't parse is answered with the scopes' 403, as
    `refuse_an_unserved_operation` in `backlot.routers.hubspot` records."""
    headers = {**admin_h, "Content-Type": "application/json"}
    r = client.request("PATCH", "/hubspot/crm/v3/objects/contacts/1", headers=headers, content="{")
    assert (r.status_code, r.json()["category"]) == (403, "MISSING_SCOPES")


def test_hubspot_does_not_refuse_an_unpublished_path_for_its_credential(client):
    """Only what HubSpot publishes is refused for its credential: a path HubSpot does not publish
    is still a 404 with no key, as `refuse_an_unserved_operation` in `backlot.routers.hubspot`
    records."""
    assert client.get("/hubspot/crm/v3/nonexistent-xyz").status_code == 404


_METHOD_NOT_ALLOWED_PAGE = (
    b"<html>\n<head>\n"
    b'<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>\n'
    b"<title>Error 405 Method Not Allowed</title>\n</head>\n"
    b"<body><h2>HTTP ERROR 405</h2>\n<p>Reason:\n<pre>    Method Not Allowed</pre></p>\n"
    b"</body>\n</html>\n"
)

_NOT_ACCEPTABLE_PAGE = (
    b"<html>\n<head>\n"
    b'<meta http-equiv="Content-Type" content="text/html;charset=utf-8"/>\n'
    b"<title>Error 406 Not Acceptable</title>\n</head>\n"
    b"<body><h2>HTTP ERROR 406</h2>\n<p>Reason:\n<pre>    Not Acceptable</pre></p>\n"
    b"</body>\n</html>\n"
)


@pytest.mark.parametrize(
    "path",
    [
        "/crm/v3/objects/contacts",
        "/crm/v3/objects/contacts/{ava}",
        "/crm/v4/objects/contacts/{ava}/associations/companies",
        "/crm/v3/objects/contacts/1",
        "/crm/v3/objects/contacts/abc",
        "/crm/v3/objects/contacts/search",
        "/crm/v3/objects/contacts/batch/read",
    ],
)
@pytest.mark.parametrize("keyed", [True, False])
def test_hubspot_answers_head_as_the_get_without_its_body(client, admin_h, ava, path, keyed):
    """A `HEAD` is the `GET`'s status and headers with no body, declaring the length of the body
    the `GET` carries (``answer_head_as_the_get_without_its_body`` in `backlot.main`)."""
    url = "/hubspot" + path.format(ava=ava)
    headers = admin_h if keyed else {}
    got, head = client.get(url, headers=headers), client.head(url, headers=headers)
    assert head.status_code == got.status_code
    assert head.content == b""
    assert head.headers["content-type"] == got.headers["content-type"]
    assert head.headers["content-length"] == str(len(got.content))
    assert head.headers.get("allow") == got.headers.get("allow")


@pytest.mark.parametrize(
    "path",
    [
        "/crm/v3/objects/contacts",
        "/crm/v3/objects/contacts/{ava}",
        "/crm/v4/objects/contacts/{ava}/associations/companies",
        "/crm/v3/objects/contacts/search",
        "/crm/v3/objects/zzz",
    ],
)
@pytest.mark.parametrize(
    "headers",
    [
        "key",
        "none",
        {"Origin": "https://example.com", "Access-Control-Request-Method": "GET"},
    ],
)
def test_hubspot_refuses_options_for_its_own_credentials(client, admin_h, ava, path, headers):
    """`OPTIONS` is real's 401 naming the credentials its front door looks for, the key sent or not
    and as a CORS preflight, with no `Allow` and no CORS headers (`answer_ahead_of_the_routes` in
    `backlot.routers.hubspot`)."""
    sent = {"key": admin_h, "none": {}}.get(headers) if isinstance(headers, str) else headers
    r = client.options("/hubspot" + path.format(ava=ava), headers=sent)
    assert r.status_code == 401
    assert list(r.json()) == ["status", "message", "correlationId", "engagement"]
    assert r.headers["x-hubspot-auth-failure"] == "401 Unauthorized"
    assert r.json()["message"] == "Any of the listed authentication credentials are missing"
    assert list(r.json()["engagement"]) == ["service-to-service", "internal-cookie", "app-cookie"]
    assert not {"allow", "access-control-allow-origin", "access-control-allow-methods"} & set(
        r.headers
    )
    assert (r.headers.get("x-content-type-options") == "nosniff") is path.endswith("/search")


_SEARCH = "/crm/v3/objects/contacts/search"
_BATCH = "/crm/v3/objects/contacts/batch/read"
_LISTING = "/crm/v3/objects/contacts"
_RECORD = "/crm/v3/objects/contacts/1"
_V4 = "/crm/v4/objects/contacts/{ava}/associations/companies"
_MERGE = "/crm/v3/objects/contacts/merge"
_BATCH_CREATE = "/crm/v3/objects/contacts/batch/create"
_BATCH_UPSERT = "/crm/v3/objects/contacts/batch/upsert"
_PAIR = "/crm/v4/objects/contacts/1/associations/companies/2"
_DEFAULT_PAIR = "/crm/v4/objects/contacts/1/associations/default/companies/2"
_PAIRS_CREATE = "/crm/v4/associations/contacts/companies/batch/create"
_LABELS_ARCHIVE = "/crm/v4/associations/contacts/companies/batch/labels/archive"
_PAIRS_READ = "/crm/v4/associations/contacts/companies/batch/read"
_REPORT = "/crm/v4/associations/usage/high-usage-report/1"
_FORBIDDEN_ROWS = [
    # method, path, keyed, Accept (None sends none), status, Allow, page, `nosniff`, no-store
    ("GET", _SEARCH, True, None, 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, False, None, 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "application/json", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, False, "application/json", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/*", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "application/json, text/html", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "TEXT/HTML", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;level=1", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html; q=0", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "application/*", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;q=abc", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;q=inf", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;q=1d", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "text/html;q=NaN", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "text/html;q=-NaN", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "text/html;q=0x1p1024", 405, "POST,OPTIONS", True, True, True),
    ("GET", _SEARCH, True, "text/html;q=-0x1p1024", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;q=-0", 405, "POST,OPTIONS", False, True, True),
    (
        "GET",
        _SEARCH,
        True,
        "text/html, application/json;q=-1",
        405,
        "POST,OPTIONS",
        False,
        True,
        True,
    ),
    ("GET", _SEARCH, True, "text/html;Q=0.5", 405, "POST,OPTIONS", False, True, True),
    ("GET", _SEARCH, True, "text/html;q=0;q=0.5", 405, "POST,OPTIONS", True, True, True),
    ("GET", _BATCH, True, None, 405, "POST,OPTIONS", True, False, True),
    ("GET", _BATCH, True, "application/json", 405, "POST,OPTIONS", False, False, True),
    ("PUT", _SEARCH, True, None, 405, "POST,OPTIONS", False, True, False),
    ("DELETE", _SEARCH, False, None, 405, "POST,OPTIONS", False, True, False),
    ("PATCH", _BATCH, True, None, 405, "POST,OPTIONS", False, False, False),
    ("PUT", _RECORD, True, None, 405, "DELETE,GET,OPTIONS,PATCH", False, False, False),
    ("PUT", _RECORD, False, None, 405, "DELETE,GET,OPTIONS,PATCH", False, False, False),
    ("PUT", _RECORD, True, "text/html", 405, "DELETE,GET,OPTIONS,PATCH", False, False, False),
    ("POST", _RECORD, False, None, 405, "DELETE,GET,OPTIONS,PATCH", True, False, True),
    ("PUT", _LISTING, True, None, 405, "POST,GET,OPTIONS", False, False, False),
    ("DELETE", "/crm/v3/owners", True, None, 405, "GET,OPTIONS", False, True, False),
    ("DELETE", "/crm/v3/owners", True, "*/*", 405, "GET,OPTIONS", False, True, False),
    ("DELETE", "/crm/v3/owners", True, "application/json", 405, "GET,OPTIONS", False, True, False),
    ("DELETE", _LISTING, True, None, 405, "POST,GET,OPTIONS", False, False, False),
    ("PUT", _V4, True, None, 405, "GET,OPTIONS", False, False, False),
    ("GET", _MERGE, False, None, 405, "POST,OPTIONS", True, False, True),
    ("PATCH", _MERGE, True, None, 405, "POST,OPTIONS", False, False, False),
    ("DELETE", _MERGE, True, None, 405, "POST,OPTIONS", False, False, False),
    ("PUT", _MERGE, False, None, 405, "POST,OPTIONS", False, False, False),
    ("GET", _LISTING, True, "text/html", 406, None, True, False, True),
    ("GET", _LISTING, False, "text/html", 406, None, True, False, True),
    ("GET", _LISTING, True, "text/*", 406, None, True, False, True),
    ("GET", _LISTING, True, "text/html;q=0.5", 406, None, True, False, True),
    ("GET", _LISTING, True, "application/xml", 406, None, False, False, True),
    ("GET", _LISTING, True, "TEXT/HTML", 406, None, False, False, True),
    ("GET", _LISTING, True, "text/html;level=1", 406, None, False, False, True),
    ("GET", _LISTING, True, "application/hal+json", 406, None, False, False, True),
    ("GET", _RECORD, True, "text/html", 406, None, True, False, True),
    ("GET", _V4, True, "text/html", 406, None, True, False, True),
    ("POST", _SEARCH, True, "text/html", 406, None, True, True, True),
    ("POST", _SEARCH, True, "application/xml", 406, None, False, True, True),
    ("POST", _BATCH, True, "text/html", 406, None, True, False, True),
    ("PATCH", _RECORD, False, "text/html", 406, None, False, False, False),
    ("DELETE", _RECORD, True, "text/html", 406, None, False, False, False),
    ("POST", _MERGE, False, "text/html", 406, None, True, False, True),
    ("POST", _BATCH_CREATE, True, "text/html", 406, None, True, False, True),
    ("POST", _BATCH_CREATE, True, "application/xml", 406, None, False, False, True),
    ("POST", _BATCH_UPSERT, True, "text/html", 406, None, True, False, True),
    ("PUT", _PAIR, True, "text/html", 406, None, False, False, False),
    ("PUT", _PAIR, True, "application/xml", 406, None, False, False, False),
    ("PUT", _DEFAULT_PAIR, True, "text/html", 406, None, False, False, False),
    ("DELETE", _PAIR, True, "text/html", 406, None, False, False, False),
    ("POST", _PAIRS_CREATE, True, "text/html", 406, None, True, True, True),
    ("POST", _LABELS_ARCHIVE, True, "text/html", 406, None, True, True, True),
    ("POST", _PAIRS_READ, True, "text/html", 406, None, True, True, True),
    ("POST", _PAIRS_READ, True, "application/xml", 406, None, False, True, True),
    ("POST", _REPORT, True, "text/html", 406, None, True, True, True),
    ("POST", _BATCH_CREATE, False, "text/html", 406, None, True, False, True),
    ("POST", _BATCH_CREATE, False, "application/xml", 406, None, False, False, True),
    ("POST", _BATCH_UPSERT, False, "text/html", 406, None, True, False, True),
    ("PUT", _PAIR, False, "text/html", 406, None, False, False, False),
    ("PUT", _PAIR, False, "application/xml", 406, None, False, False, False),
    ("PUT", _DEFAULT_PAIR, False, "text/html", 406, None, False, False, False),
    ("DELETE", _PAIR, False, "text/html", 406, None, False, False, False),
    ("POST", _PAIRS_CREATE, False, "text/html", 406, None, True, True, True),
    ("POST", _LABELS_ARCHIVE, False, "text/html", 406, None, True, True, True),
    ("POST", _PAIRS_READ, False, "text/html", 406, None, True, True, True),
    ("POST", _PAIRS_READ, False, "application/xml", 406, None, False, True, True),
    ("POST", _REPORT, False, "text/html", 406, None, True, True, True),
    ("GET", "/account-info/v3/details", True, "text/html", 406, None, True, True, True),
    ("GET", "/account-info/v3/details", False, "application/xml", 406, None, False, True, True),
    ("GET", "/crm/v3/owners", True, "text/html", 406, None, True, True, True),
    ("GET", "/crm/v3/owners", False, "bogus", 406, None, False, True, True),
    ("GET", "/crm/v3/properties/contacts", True, "text/html", 406, None, True, True, True),
    ("GET", "/crm/v3/lists/1/memberships", True, "text/html", 406, None, True, True, True),
    ("GET", "/crm/v3/lists/1/memberships", False, "bogus", 406, None, False, True, True),
]


@pytest.mark.parametrize(
    "method, path, keyed, accept, status, allow, page, nosniff, no_store", _FORBIDDEN_ROWS
)
def test_hubspot_answers_a_method_or_accept_no_route_takes(
    client, admin_h, ava, method, path, keyed, accept, status, allow, page, nosniff, no_store
):
    """Each row is what `answer_ahead_of_the_routes` or `refuse_an_unserved_operation` in
    `backlot.routers.hubspot` measures."""
    body = b"{}" if method in ("POST", "PUT", "PATCH") else None
    request = client.build_request(
        method, "/hubspot" + path.format(ava=ava), headers=admin_h if keyed else {}, content=body
    )
    if accept is None:
        del request.headers["Accept"]
    else:
        request.headers["Accept"] = accept
    r = client.send(request)
    expected = {405: _METHOD_NOT_ALLOWED_PAGE, 406: _NOT_ACCEPTABLE_PAGE}[status] if page else b""
    assert (r.status_code, r.content) == (status, expected)
    assert r.headers.get("content-type") == (_PAGE_TYPE if page else None)
    assert r.headers.get("allow") == allow
    assert (r.headers.get("x-content-type-options") == "nosniff") is nosniff
    assert (r.headers.get("cache-control") == "must-revalidate,no-cache,no-store") is no_store


@pytest.mark.parametrize(
    "accept",
    [
        "application/json",
        "*/*",
        "text/html, */*;q=0.8",
        "Application/JSON",
        "APPLICATION/*",
        "application/json;q=0",
        "*/*;q=0",
        "",
    ],
)
def test_hubspot_serves_an_accept_that_admits_json(client, admin_h, accept):
    """An `Accept` that names JSON, `application/*` or any type, in any case and at any `q`, is
    served (`_admits_json` in `backlot.routers.hubspot`)."""
    r = client.get("/hubspot/crm/v3/objects/contacts", headers={**admin_h, "Accept": accept})
    assert r.status_code == 200


@pytest.mark.parametrize("method", ["OPTIONS", "GET"])
def test_hubspot_leaves_a_path_no_route_serves_to_the_router(client, admin_h, method):
    """`OPTIONS`, and an `Accept` of `text/html`, on a path no route serves are not the 401 and the
    406 of a served one: real's `GET` there is its 404, and its `OPTIONS` a 405 page from its front
    door, which this server does not answer."""
    r = client.request(
        method, "/hubspot/crm/v3/nonexistent-xyz", headers={**admin_h, "Accept": "text/html"}
    )
    assert r.status_code == 404


#: Real's 403 block page as ``cloudflare_blocked`` reads it, the same for each of the 34 answers
#: ``hubspot._BLOCK_PAGE`` was read from.
_BLOCK_PAGE_SHA256 = "65d57c8fa13d6703177fef36fb7b88e9ac8fcda0d0c97ff92a491840569515b8"


# Each `X-Probe` value sent to api.hubapi.com on 2026-10-30 (UTC) with no credential on the
# listing, and whether Cloudflare blocked it; where it did not, the route's 401 answered.
_HEADER_VALUES = [
    (b"a\xc2\x80b", False),
    (b"a\xc2\xa0b", False),
    (b"a\xc3\xa9b", False),
    (b"a\xe2\x82\xacb", False),
    (b"a\xf0\x9f\x98\x80b", False),
    (b"a\xef\xbb\xbfb", False),
    (b"a\xef\xbf\xbfb", False),
    (b"a\xed\x9f\xbfb", False),
    (b"a\xf4\x8f\xbf\xbfb", False),
    (b"a\xc3\xa9\xc3\xa9b", False),
    (b"a\xc3\xa9", False),
    (b"a\xed\xa0\x80b", True),
    (b"a\xc0\x80b", True),
    (b"a\xc1\xbfb", True),
    (b"a\xe0\x80\x80b", True),
    (b"a\xf4\x90\x80\x80b", True),
    (b"a\xf5\x80\x80\x80b", True),
    (b"a\xf8\x88\x80\x80\x80b", True),
    (b"a\xc3b", True),
    (b"a\xe2\x82b", True),
    (b"a\xc3", True),
    (b"a\x80b", True),
    (b"a\xbfb", True),
    (b"a\xfeb", True),
    (b"a\xffb", True),
    (b"a\xc3\xa9\x80b", True),
    (b"\xa0", True),
]


def test_hubspot_answers_a_header_value_that_is_not_utf_8_with_cloudflares_block(client):
    def answered(value):
        r = sent_as(client, "GET", f"/hubspot{_LISTING}", [("X-Probe", value.decode("latin-1"))])
        return cloudflare_blocked(r) if r.status_code == 403 else r.status_code

    got = {value: outcome(answered, value) for value, _ in _HEADER_VALUES}
    assert got == {
        value: (403, CLOUDFLARE_BLOCK_HEADERS, _BLOCK_PAGE_SHA256) if blocked else 401
        for value, blocked in _HEADER_VALUES
    }


_HIGH = ("X-Probe", "a\x80b")
_TWICE = [("Authorization", "Bearer x")] * 2

# Requests carrying a value Cloudflare blocks, beside what real answered on api.hubapi.com on
# 2026-10-30 (UTC): its block, or `without` where an answer of Cloudflare's own came ahead of the
# block, which here is the answer to the same request with the byte 0x80 left out.
_BLOCK_ROWS = [
    ("json", "GET", _LISTING, [_HIGH, ("Accept", "application/json")], None, "block"),
    ("html", "GET", _LISTING, [_HIGH, ("Accept", "text/html")], None, "block"),
    ("HEAD", "HEAD", _LISTING, [_HIGH], None, "block"),
    ("POST", "POST", _LISTING, [_HIGH, ("Content-Type", "application/json")], b"{}", "block"),
    ("OPTIONS", "OPTIONS", _LISTING, [_HIGH], None, "block"),
    ("root", "GET", "/", [_HIGH], None, "block"),
    ("token", "POST", "/oauth/v1/token", [_HIGH], b"", "block"),
    ("no route", "GET", "/nosuch", [_HIGH], None, "block"),
    ("Bearer", "GET", _LISTING, [("Authorization", "Bearer a\x80b")], None, "block"),
    ("Authorization twice", "GET", _LISTING, [*_TWICE, _HIGH], None, "without"),
    ("TRACE", "TRACE", _LISTING, [_HIGH], None, "without"),
    ("CONNECT", "CONNECT", _LISTING, [_HIGH], None, "without"),
    ("PURGE", "PURGE", _LISTING, [_HIGH], None, "without"),
]


def test_hubspot_answers_cloudflares_block_after_cloudflares_own_answers(client):
    def answered(method, path, sent, plain, body, answer):
        r = sent_as(client, method, f"/hubspot{path}", sent, content=body)
        if answer == "without":
            return r.status_code, r.content
        without = sent_as(client, method, f"/hubspot{path}", plain, content=body)
        if method == "HEAD":
            return r.status_code, r.headers["content-length"], without.status_code != 403
        return (*cloudflare_blocked(r), without.status_code != 403)

    got, expected = {}, {}
    for row, method, path, sent, body, answer in _BLOCK_ROWS:
        plain = [(name, value.replace("\x80", "")) for name, value in sent]
        got[row] = outcome(answered, method, path, sent, plain, body, answer)
        if answer == "without":
            without = sent_as(client, method, f"/hubspot{path}", plain, content=body)
            expected[row] = (without.status_code, without.content)
        elif method == "HEAD":
            get = sent_as(client, "GET", f"/hubspot{path}", sent)
            expected[row] = (403, get.headers["content-length"], True)
        else:
            expected[row] = (403, CLOUDFLARE_BLOCK_HEADERS, _BLOCK_PAGE_SHA256, True)
    assert got == expected


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/crm/v3/objects/contacts", None),
        ("GET", "/crm/v3/objects/contacts/{ava}", None),
        ("GET", "/crm/v4/objects/contacts/{ava}/associations/companies", None),
        ("POST", "/crm/v3/objects/contacts/search", {}),
        ("POST", "/crm/v3/objects/contacts/batch/read", {"inputs": [{"id": "{ava}"}]}),
    ],
)
def test_hubspot_serves_a_trailing_slash_as_the_path_without_it(
    client, admin_h, ava, method, path, body
):
    """Trailing slashes are served as the path without them, not redirected
    (``serve_a_slashed_hubspot_path_as_the_path_without_it`` in `backlot.main`)."""
    url = "/hubspot" + path.format(ava=ava)
    sent = json.loads(json.dumps(body).replace("{ava}", ava)) if body is not None else None
    bare = client.request(method, url, headers=admin_h, json=sent)
    assert bare.status_code == 200
    for slashes in ("/", "//", "///"):
        slashed = client.request(
            method, url + slashes, headers=admin_h, json=sent, follow_redirects=False
        )
        if path.endswith("/batch/read"):
            assert (slashed.status_code, _batch_body(slashed)) == (200, _batch_body(bare)), slashes
        else:
            assert (slashed.status_code, slashed.content) == (200, bare.content), slashes


def test_hubspot_acl_hides_restricted_record(client, tokens_yaml, admin_h):
    """`hs-co-secret` is readable only by hana; another user's crawl must not contain it, and a
    direct-by-id read must enforce the same grant -- not just the listing -- since get_object now
    resolves served_id and the ACL in one query (store.hubspot_by_id) rather than a
    resolve-then-refetch, and a collapse that dropped the ACL half would only show up here."""
    users = {u["email"]: u["token"] for u in tokens_yaml["users"]}
    ava_h = {"Authorization": f"Bearer {users['ava@acme.com']}"}
    hana_h = {"Authorization": f"Bearer {users['hana@acme.com']}"}

    def names(h):
        return {r["properties"].get("name") for r in crawl_hubspot(client, h, "companies")}

    assert "Stealth Health Co" not in names(ava_h)
    assert "Stealth Health Co" in names(hana_h)

    secret = next(
        r
        for r in crawl_hubspot(client, admin_h, "companies")
        if r["properties"].get("name") == "Stealth Health Co"
    )
    for record in (secret["id"], "0" + secret["id"]):
        url = f"/hubspot/crm/v3/objects/companies/{record}"
        hidden = client.get(url, headers=ava_h)
        assert (hidden.status_code, hidden.content) == (404, _MISSING_RECORD_PAGE), record
        assert client.get(url, headers=hana_h).status_code == 200, record


def test_hubspot_associations_v4(client, admin_h):
    listed = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    ava = next(r for r in listed if r["properties"].get("firstname") == "Ava")
    j = client.get(
        f"/hubspot/crm/v4/objects/contacts/{ava['id']}/associations/companies", headers=admin_h
    ).json()
    assert len(j["results"]) == 1
    assoc = j["results"][0]
    # a NUMBER, as real v4 sends it — the v3 `id` beside it is a string, and the official python
    # client models this one as an int
    assert isinstance(assoc["toObjectId"], int)
    assert assoc["associationTypes"][0]["category"] == "HUBSPOT_DEFINED"
    assert assoc["associationTypes"][0]["label"] == "Primary"


@pytest.fixture
def ava(client, admin_h):
    """The contact Ava's id. She is associated with one company."""
    listed = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    return next(r for r in listed if r["properties"].get("firstname") == "Ava")["id"]


def _assoc(record, to="companies", source="contacts"):
    return f"/crm/v4/objects/{source}/{record}/associations/{to}"


def _cannot_infer(name):
    return {"status": "error", "message": f"Unable to infer object type from: {name}"}


def _no_property(name):
    return {
        "status": "error",
        "message": f"No property named '{name}' exists.",
        "context": {"name": [name]},
        "category": "OBJECT_NOT_FOUND",
        "subCategory": "Properties.PROPERTY_NOT_FOUND",
    }


_EMPTY = {"results": []}


def _not_looked_up(record, why):
    """Real's 404 for an id it won't look up: `why` is "numeric" or "positive"."""
    message = {
        "numeric": "Object not found.  objectId are usually numeric.",
        "positive": "Object not found. objectId is usually positive.",
    }[why]
    return {
        "status": "error",
        "message": message,
        "context": {"id": [record]},
        "category": "OBJECT_NOT_FOUND",
    }


_OBJECT_TYPE_ROWS = [
    ("/crm/v3/objects/nosuch/{ava}", 400, _cannot_infer("nosuch")),
    ("/crm/v3/objects/tas\u212as", 400, _cannot_infer("tas\u212as")),
    ("/crm/v3/objects/\u0660-\u0669\u0669", 400, _cannot_infer("\u0660-\u0669\u0669")),
    (_assoc("{ava}", to="company"), 200, _assoc("{ava}")),
    (_assoc("{ava}", to="0-2"), 200, _assoc("{ava}")),
    (_assoc("{ava}", to="COMPANIES", source="Contacts"), 200, _assoc("{ava}")),
    (_assoc("{ava}", to="nosuch"), 400, _cannot_infer("nosuch")),
    (_assoc("{ava}", source="nosuch"), 400, _cannot_infer("nosuch")),
    (_assoc("{ava}", to="nosuchtwo", source="nosuchone"), 400, _cannot_infer("nosuchone")),
    (_assoc("1"), 200, _EMPTY),
    (_assoc("9223372036854775807"), 200, _EMPTY),
    (_assoc("0" * 25 + "1"), 200, _EMPTY),
    (_assoc("{ava}", source="deals"), 200, _EMPTY),
    (_assoc("0{ava}"), 200, _assoc("{ava}")),
    (_assoc("abc"), 404, _not_looked_up("abc", "numeric")),
    (_assoc("1.0"), 404, _not_looked_up("1.0", "numeric")),
    (_assoc("+1"), 404, _not_looked_up("+1", "numeric")),
    (_assoc("\u0661"), 404, _not_looked_up("\u0661", "numeric")),
    (_assoc("0"), 404, _not_looked_up("0", "positive")),
    (_assoc("-1"), 404, _not_looked_up("-1", "positive")),
    (_assoc("9223372036854775808"), 404, _not_looked_up("9223372036854775808", "numeric")),
    (_assoc("abc") + "?after=bogus", 404, _not_looked_up("abc", "numeric")),
    ("/crm/v3/objects/contacts/0{ava}", 200, "/crm/v3/objects/contacts/{ava}"),
    ("/crm/v3/objects/contacts/abc", 404, _not_looked_up("abc", "numeric")),
    ("/crm/v3/objects/contacts/nope%2Fx", 404, _not_looked_up("nope/x", "numeric")),
    ("/crm/v3/objects/contacts/nope%2fx", 404, _not_looked_up("nope/x", "numeric")),
    ("/crm/v3/objects/contacts/nope%2Fx/", 404, _not_looked_up("nope/x", "numeric")),
    ("/crm/v3/objects/contacts/{ava}%2F", 404, _not_looked_up("{ava}/", "numeric")),
    ("/crm/v3/objects/contacts/{ava}%2F/", 404, _not_looked_up("{ava}/", "numeric")),
    ("/crm/v3/objects/contacts/%2F/", 404, _not_looked_up("/", "numeric")),
    ("/crm/v3/objects/contacts/nope/x", 404, {"detail": "Not Found"}),
    (
        "/crm/v4/objects/contacts/nope%2Fx/associations/companies",
        404,
        _not_looked_up("nope/x", "numeric"),
    ),
    (
        "/crm/v4/objects/contacts/nope%2Fx/associations/companies/",
        404,
        _not_looked_up("nope/x", "numeric"),
    ),
    ("/crm/v3/objects/contacts/1.0", 404, _not_looked_up("1.0", "numeric")),
    ("/crm/v3/objects/contacts/+1", 404, _not_looked_up("+1", "numeric")),
    ("/crm/v3/objects/contacts/\u0661", 404, _not_looked_up("\u0661", "numeric")),
    (
        "/crm/v3/objects/contacts/99999999999999999999999",
        404,
        _not_looked_up("99999999999999999999999", "numeric"),
    ),
    (
        "/crm/v3/objects/contacts/9223372036854775808",
        404,
        _not_looked_up("9223372036854775808", "numeric"),
    ),
    ("/crm/v3/objects/contacts/0", 404, _not_looked_up("0", "positive")),
    ("/crm/v3/objects/contacts/-1", 404, _not_looked_up("-1", "positive")),
    ("/crm/v3/objects/contacts/00", 404, _not_looked_up("00", "positive")),
    ("/crm/v3/objects/contacts/-00", 404, _not_looked_up("-00", "positive")),
    (
        "/crm/v3/objects/contacts/-9223372036854775808",
        404,
        _not_looked_up("-9223372036854775808", "positive"),
    ),
    (
        "/crm/v3/objects/contacts/-9223372036854775809",
        404,
        _not_looked_up("-9223372036854775809", "numeric"),
    ),
    # longer than `int` converts (4300 digits): the 23-digit row's answer, not a server error
    ("/crm/v3/objects/contacts/" + "9" * 5000, 404, _not_looked_up("9" * 5000, "numeric")),
    ("/crm/v3/objects/nosuch/abc", 400, _cannot_infer("nosuch")),
    ("/crm/v3/objects/contacts/1", 404, _MISSING_RECORD_PAGE),
    ("/crm/v3/objects/contacts/9223372036854775807", 404, _MISSING_RECORD_PAGE),
    ("/crm/v3/objects/deals/{ava}", 404, _MISSING_RECORD_PAGE),
    (_assoc("1") + "?after=bogus", 400, _assoc("{ava}") + "?after=bogus"),
    (_assoc("{ava}", source="deals") + "?after=bogus", 400, _assoc("{ava}") + "?after=bogus"),
]


def test_hubspot_object_types_resolve_as_real_resolves_them(client, admin_h, ava):
    """Each row is one that `_canonical`, `_TYPE_ID`, `_record_id`, `get_object` and
    `list_associations` record as measured. Where `want` is a path, the row answers what that path
    does, here and on real: the target under its plural, for another spelling of it; Ava's own
    associations, for a bad `after`, since the cursor is refused before a missing or mismatched
    record is an empty page; and Ava herself, or her associations, for her id with a leading zero.
    Where `want` is bytes, it is the HTML page, under real's Latin-1 content type. A JSON answer's
    members come in real's order."""
    answered, expected = {}, {}
    for path, status, want in _OBJECT_TYPE_ROWS:
        r = client.get("/hubspot" + path.format(ava=ava), headers=admin_h)
        if isinstance(want, bytes):
            answered[path] = (r.status_code, r.headers["content-type"], r.content)
            expected[path] = (status, "text/html;charset=iso-8859-1", want)
            continue
        if isinstance(want, str):
            control = _body(client.get("/hubspot" + want.format(ava=ava), headers=admin_h))
            answered[path] = (r.status_code, list(_body(r).items()), control != _EMPTY)
            expected[path] = (status, list(control.items()), True)
        else:
            want = json.loads(json.dumps(want).replace("{ava}", ava))
            answered[path] = (r.status_code, list(_body(r).items()))
            expected[path] = (status, list(want.items()))
    assert answered == expected


def test_hubspot_search_filter_groups(client, admin_h):
    """filterGroups combine as OR, filters within a group as AND — over arbitrary properties."""
    body = {
        "filterGroups": [
            {
                "filters": [
                    {"propertyName": "industry", "operator": "EQ", "value": "healthcare"},
                    {"propertyName": "lifecyclestage", "operator": "EQ", "value": "evaluation"},
                ]
            }
        ]
    }
    j = client.post("/hubspot/crm/v3/objects/companies/search", headers=admin_h, json=body).json()
    assert [r["properties"]["name"] for r in j["results"]] == ["Acme Health"]
    assert j["total"] == 1
    # AND within a group: contradicting the second filter drops the row
    body["filterGroups"][0]["filters"][1]["value"] = "qualified"
    assert (
        client.post("/hubspot/crm/v3/objects/companies/search", headers=admin_h, json=body).json()[
            "results"
        ]
        == []
    )
    # OR across groups: two single-filter groups match two different rows
    body = {
        "filterGroups": [
            {
                "filters": [
                    {"propertyName": "lifecyclestage", "operator": "EQ", "value": "evaluation"}
                ]
            },
            {
                "filters": [
                    {"propertyName": "lifecyclestage", "operator": "EQ", "value": "qualified"}
                ]
            },
        ]
    }
    j = client.post("/hubspot/crm/v3/objects/companies/search", headers=admin_h, json=body).json()
    assert {r["properties"]["name"] for r in j["results"]} == {"Acme Health", "Stealth Health Co"}


def test_hubspot_search_total_counts_all_matches_not_the_page(client, admin_h):
    """`total` is how many records matched, independent of how many fit on this page — so a
    one-record page over two matches still reports 2, and carries a cursor for the rest."""
    body = {
        "limit": 1,
        "filterGroups": [{"filters": [{"propertyName": "name", "operator": "HAS_PROPERTY"}]}],
    }
    totals, after, pages = [], None, 0
    while True:
        j = client.post(
            "/hubspot/crm/v3/objects/companies/search",
            headers=admin_h,
            json={**body, **({"after": after} if after else {})},
        ).json()
        totals.append(j["total"])
        pages += 1
        nxt = (j.get("paging") or {}).get("next")
        if not nxt:
            break
        after = nxt["after"]
    # three non-archived companies carry a `name`; `total` must stay 3 on EVERY page rather than
    # shrinking to the number of matches left after the cursor
    assert pages == 3
    assert totals == [3, 3, 3]


def test_hubspot_search_has_property_and_contains_token(client, admin_h):
    j = client.post(
        "/hubspot/crm/v3/objects/companies/search",
        headers=admin_h,
        json={
            "filterGroups": [{"filters": [{"propertyName": "domain", "operator": "HAS_PROPERTY"}]}]
        },
    ).json()
    assert {r["properties"]["name"] for r in j["results"]} == {"Acme Health", "Borealis Clinics"}
    j = client.post(
        "/hubspot/crm/v3/objects/companies/search",
        headers=admin_h,
        json={
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "name", "operator": "CONTAINS_TOKEN", "value": "Health"}
                    ]
                }
            ]
        },
    ).json()
    assert {r["properties"]["name"] for r in j["results"]} == {"Acme Health", "Stealth Health Co"}


def _hs_search_names(client, headers, **body):
    j = client.post("/hubspot/crm/v3/objects/companies/search", headers=headers, json=body).json()
    return {r["properties"].get("name") for r in j["results"]}


def _hs_filter(client, headers, **f):
    return _hs_search_names(client, headers, filterGroups=[{"filters": [f]}])


def test_hubspot_search_every_operator(client, admin_h):
    """All 13 operators the official client validates. `employees` is numeric-looking and `founded`
    is an ISO date, so the comparison operators are exercised on both value shapes. Only
    non-archived records participate — search excludes the archived view, as the real API does."""
    f = lambda **kw: _hs_filter(client, admin_h, **kw)  # noqa: E731
    assert f(propertyName="name", operator="EQ", value="Acme Health") == {"Acme Health"}
    # The negative operators include a record without the property: Stealth Health Co has no
    # `domain`, so each of the three below finds it as well.
    assert f(propertyName="domain", operator="NEQ", value="acme-health.com") == {
        "Borealis Clinics",
        "Stealth Health Co",
    }
    assert f(propertyName="employees", operator="LT", value="200") == {"Acme Health"}
    assert f(propertyName="employees", operator="LTE", value="150") == {"Acme Health"}
    assert f(propertyName="employees", operator="GT", value="200") == {"Borealis Clinics"}
    assert f(propertyName="employees", operator="GTE", value="400") == {"Borealis Clinics"}
    assert f(propertyName="employees", operator="BETWEEN", value="100", highValue="200") == {
        "Acme Health"
    }
    # BETWEEN must fall back to string comparison the way LT/GT do, or an ISO-8601 range silently
    # matches nothing while `GT` on the same property works.
    assert f(
        propertyName="founded", operator="BETWEEN", value="2014-01-01", highValue="2014-12-31"
    ) == {"Borealis Clinics"}
    assert f(
        propertyName="lifecyclestage", operator="IN", values=["evaluation", "procurement"]
    ) == {"Acme Health", "Borealis Clinics"}
    assert f(propertyName="domain", operator="NOT_IN", values=["acme-health.com"]) == {
        "Borealis Clinics",
        "Stealth Health Co",
    }
    assert f(propertyName="domain", operator="HAS_PROPERTY") == {"Acme Health", "Borealis Clinics"}
    assert f(propertyName="domain", operator="NOT_HAS_PROPERTY") == {"Stealth Health Co"}
    assert f(propertyName="name", operator="CONTAINS_TOKEN", value="Clinics") == {
        "Borealis Clinics"
    }
    assert f(propertyName="domain", operator="NOT_CONTAINS_TOKEN", value="borealis") == {
        "Acme Health",
        "Stealth Health Co",
    }


def test_hubspot_search_string_filters_ignore_value_case(client, admin_h):
    """A string property's value is compared in any case and an enumeration's exactly, as
    `_match_one` records."""
    f = lambda **kw: _hs_filter(client, admin_h, **kw)  # noqa: E731
    others = {"Borealis Clinics", "Stealth Health Co"}

    assert f(propertyName="name", operator="EQ", value="acme health") == {"Acme Health"}
    assert f(propertyName="name", operator="EQ", value="ACME HEALTH") == {"Acme Health"}
    assert f(propertyName="name", operator="NEQ", value="ACME HEALTH") == others
    assert f(propertyName="name", operator="IN", values=["acme health"]) == {"Acme Health"}
    assert f(propertyName="name", operator="NOT_IN", values=["ACME HEALTH"]) == others


def test_hubspot_search_folds_a_string_value_as_real_does(tmp_path):
    """Each row is what `_hubspot_fold` takes a ``firstname EQ`` value to, as the total over a
    ``Maria``, a ``Mar\u00eda``, a ``Bob`` and a ``Cara``. An enumeration stays exact."""
    from tests._helpers import client_for

    records = [
        {
            "source_type": "hubspot",
            "doc_id": doc_id,
            "object_type": "contacts",
            "title": first,
            "properties": {"firstname": first, "lifecyclestage": stage},
        }
        for doc_id, first, stage in (
            ("hs-maria", "Maria", "lead"),
            ("hs-accent", "Mar\u00eda", "lead"),
            ("hs-bob", "Bob", "customer"),
            ("hs-cara", "Cara", "customer"),
        )
    ]
    settings = tiny_corpus(tmp_path, records)
    with client_for(settings, reload=True) as client:
        headers = {"Authorization": f"Bearer {settings.admin_token}"}

        def total(prop, op, **value):
            body = {
                "filterGroups": [{"filters": [{"propertyName": prop, "operator": op, **value}]}]
            }
            return client.post(
                "/hubspot/crm/v3/objects/contacts/search", headers=headers, json=body
            ).json()["total"]

        for value, want in (
            ("Maria", 2),
            ("maria", 2),
            ("MAR\u00cdA", 2),
            ("m\u00e1ria", 2),
            ("M\u00c4RIA", 2),
            ("Mar\u00efa", 2),
            ("maria\u0301", 2),
            ("MAR\u0130A", 2),
            ("mar\u0131a", 2),
            ("ma\u0280ia", 2),
            ("\uff2d\uff21\uff32\uff29\uff21", 2),
            ("M\u0250ria", 2),
            ("M\u0259ria", 2),
            ("\u026faria", 2),
            ("Mar\u0197a", 2),
            ("M\u00aaria", 2),
            ("Mar\u2170a", 2),
            ("\u2133aria", 2),
            ("B\u00d8B", 1),
            ("b\u1d0fb", 1),
            ("\u0180ob", 1),
            ("\u0299ob", 1),
            ("b\u0254b", 1),
            ("b\u00bab", 1),
            ("bo\u0308b", 1),
            ("\u1d04ara", 1),
            ("\u023cara", 1),
            ("M\u0251ria", 0),
            ("Mar\u0269a", 0),
            ("b\u1d11b", 0),
            ("MAR\u0399A", 0),
            ("b\u043eb", 0),
            ("b\u0302ob", 0),
            ("bob\u0308", 0),
            ("MARIA ", 0),
            (" maria", 0),
            ("mar ia", 0),
        ):
            assert total("firstname", "EQ", value=value) == want, ascii(value)
        assert total("firstname", "IN", values=["m\u00e1ria"]) == 2
        assert total("firstname", "NEQ", value="M\u00c1RIA") == 2
        assert total("lifecyclestage", "EQ", value="lead") == 2
        assert total("lifecyclestage", "EQ", value="LEAD") == 0
        assert total("lifecyclestage", "EQ", value="l\u00e9ad") == 0


@pytest.mark.parametrize(
    "object_type, prop, stored",
    [
        ("contacts", "lifecyclestage", "lead"),
        ("deals", "dealstage", "closedwon"),
        ("deals", "pipeline", "default"),
        ("companies", "industry", "COMPUTER_SOFTWARE"),
    ],
)
def test_hubspot_search_compares_an_enumeration_value_exactly(tmp_path, object_type, prop, stored):
    """Each enumeration `_match_one` compares exactly is matched only as stored, under each of the
    four operators."""
    from tests._helpers import client_for

    record = {"source_type": "hubspot", "doc_id": "hs-enum", "object_type": object_type}
    s = tiny_corpus(tmp_path, [{**record, "title": "r", "properties": {prop: stored}}])
    other = stored.swapcase()
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}

        def total(op, **value):
            body = {
                "filterGroups": [{"filters": [{"propertyName": prop, "operator": op, **value}]}]
            }
            return c.post(
                f"/hubspot/crm/v3/objects/{object_type}/search", headers=h, json=body
            ).json()["total"]

        assert (total("EQ", value=stored), total("EQ", value=other)) == (1, 0)
        assert (total("IN", values=[stored]), total("IN", values=[other])) == (1, 0)
        assert (total("NEQ", value=stored), total("NEQ", value=other)) == (0, 1)
        assert (total("NOT_IN", values=[stored]), total("NOT_IN", values=[other])) == (0, 1)


def test_hubspot_serves_a_number_a_boolean_or_a_list_property_as_its_text(tmp_path):
    """Each object read serves the text `_served_property` describes, for the whole record and for a
    projection of one number."""
    from tests._helpers import client_for

    typed = {
        "name": "Typed",
        "numberofemployees": 420,
        "annualrevenue": 1.5,
        "ratio": 1.0,
        "offset": -0.0,
        "is_public": False,
        "hs_is_target_account": True,
        "tags": ["machine_learning", "ai_agents"],
        "scores": [1, 2.5, True],
        "code": "420",
        "flag_text": "true",
        "closedate": None,
        "nested": [["a"], "b"],
        "address": {"city": "Lyon"},
    }
    served = {
        "name": "Typed",
        "numberofemployees": "420",
        "annualrevenue": "1.5",
        "ratio": "1.0",
        "offset": "-0.0",
        "is_public": "false",
        "hs_is_target_account": "true",
        "tags": "machine_learning;ai_agents",
        "scores": "1;2.5;true",
        "code": "420",
        "flag_text": "true",
        "closedate": None,
        "nested": [["a"], "b"],
        "address": {"city": "Lyon"},
    }
    record = {
        "source_type": "hubspot",
        "doc_id": "hs-typed",
        "object_type": "companies",
        "title": "Typed",
        "properties": typed,
    }
    s = tiny_corpus(tmp_path, [record])
    base = "/hubspot/crm/v3/objects/companies"
    with client_for(s, reload=True) as c:
        h = {"Authorization": f"Bearer {s.admin_token}"}
        rid = c.get(base, headers=h).json()["results"][0]["id"]
        answered = {}
        # each projection as the query string carries it and as the body does
        for keep, query, body in [
            ("all", {}, {}),
            ("one", {"properties": "numberofemployees"}, {"properties": ["numberofemployees"]}),
        ]:
            for route, r in [
                ("list", c.get(base, headers=h, params=query)),
                ("by id", c.get(f"{base}/{rid}", headers=h, params=query)),
                ("search", c.post(f"{base}/search", headers=h, json=body)),
                (
                    "batch/read",
                    c.post(f"{base}/batch/read", headers=h, json={"inputs": [{"id": rid}], **body}),
                ),
            ]:
                got = r.json()
                answered[keep, route] = (
                    r.status_code,
                    got.get("results", [got])[0].get("properties"),
                )
    expected = {"all": served, "one": {"numberofemployees": "420"}}
    assert answered == {
        (keep, route): (200, properties)
        for keep, properties in expected.items()
        for route in ("list", "by id", "search", "batch/read")
    }


_WILDCARD_ROWS = [
    ("name", "Clin*", {"Borealis Clinics"}),
    ("name", "*lini*", {"Borealis Clinics"}),
    ("name", "*nics", {"Borealis Clinics"}),
    ("name", "Clinics*", {"Borealis Clinics"}),
    ("name", "Cl*cs", {"Borealis Clinics"}),
    ("name", "Heal*", {"Acme Health", "Stealth Health Co"}),
    ("name", "* Clinics", {"Borealis Clinics"}),
    ("name", "Clin", set()),
    ("name", "Clin*x", set()),
    ("name", "?linics", set()),
    # `*` alone asks only for a token, and Stealth Health Co has no `domain`
    ("domain", "*", {"Acme Health", "Borealis Clinics"}),
]


def test_hubspot_contains_token_reads_star_as_a_wildcard(client, admin_h):
    """The wildcard rule `_NEEDLE_RE`'s comment records; `NOT_CONTAINS_TOKEN` finds none of what
    `CONTAINS_TOKEN` finds."""
    answered = {}
    for prop, value, want in _WILDCARD_ROWS:
        found = _hs_filter(
            client, admin_h, propertyName=prop, operator="CONTAINS_TOKEN", value=value
        )
        others = _hs_filter(
            client, admin_h, propertyName=prop, operator="NOT_CONTAINS_TOKEN", value=value
        )
        answered[(prop, value)] = (found, want & others)
    assert answered == {(prop, value): (want, set()) for prop, value, want in _WILDCARD_ROWS}


def test_hubspot_wildcard_needle_with_many_stars_stays_fast():
    # the needle comes from the request, so many `*` against one long token must not backtrack
    from backlot.routers import hubspot as hs

    f = {"operator": "CONTAINS_TOKEN", "value": "a*a*a*a*a*a*a*a*b"}
    assert hs._match_one("a" * 20000, f) is False
    assert hs._match_one("a" * 20000 + "b", f) is True


def _json_refusal(column: int, text: str, line: int = 1) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON on line {line}, column {column}: {text}",
        "category": "VALIDATION_ERROR",
    }


def _not_a_list(kind: str, token: str) -> str:
    return f"Cannot deserialize value of type <>` from {kind} value (token `JsonToken.{token}`)"


def _no_creator(arg: str, shown: str) -> str:
    return (
        "Cannot construct instance of  (although at least one Creator exists): "
        f"no {arg}-argument constructor/factory method to deserialize from {shown}"
    )


def _unreadable_field(field: str, value: str = "") -> dict:
    return {
        "status": "error",
        "message": f'Invalid input JSON: unable to deserialize field "{field}". Invalid value: {value}',
        "category": "VALIDATION_ERROR",
    }


def _too_many_sorts(count: int) -> dict:
    return {
        "status": "error",
        "message": f"too many sorts (count: {count}, max allowed: 1)",
        "category": "VALIDATION_ERROR",
    }


def _too_many_in_values(column: int, count: int = 101) -> dict:
    return _json_refusal(column, f"too many IN list values (count: {count}, max allowed: 100)")


def _sort_field_refusal() -> dict:
    return {
        "status": "error",
        "message": (
            "Invalid input JSON: Cannot build SortField, "
            "some of required attributes are not set [propertyName]"
        ),
    }


def _sort_direction_refusal(direction: str) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON: No enum constant .{direction}",
        "category": "VALIDATION_ERROR",
    }


def _mismatched(kind: str, token: str) -> str:
    return f"Cannot deserialize value of type  from {kind} value (token `JsonToken.{token}`)"


def _past_int_refusal(column: int, digits: str) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON on line 1, column {column}: Numeric value ({digits}) out of "
        "range of int (-2147483648 - 2147483647)",
    }


_ARRAY = "Cannot deserialize value of type  from Array value (token `JsonToken.START_ARRAY`)"
_OBJECT = "Cannot deserialize value of type  from Object value (token `JsonToken.START_OBJECT`)"


def _not_an_int(kind: str, token: str) -> str:
    return f"Cannot deserialize value of type `int` from {kind} value (token `JsonToken.{token}`)"


def _limit_refusal(message: str, n: str, category: str = "VALIDATION_ERROR") -> dict:
    return {"status": "error", "message": message, "context": {"limit": [n]}, "category": category}


def _limit_range(n: int) -> dict:
    return _limit_refusal(f"limit must be in range [0..200] (actual value: {n})", str(n))


def _past_the_results(n: int) -> dict:
    message = (
        "This endpoint is limited to 10000 total results for any given query. "
        "Try adding filters or updating your query to return fewer results."
    )
    context = {"after": [str(n)]}
    return {"status": "error", "message": message, "context": context, "category": "API_LIMIT"}


def _several_refusals(*refusals: dict) -> dict:
    return {
        "status": "error",
        "message": "Error validating request.",
        "errors": [{k: r[k] for k in ("message", "context") if k in r} for r in refusals],
        "category": "VALIDATION_ERROR",
    }


def _enum_refusal(line: int, column: int) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON on line {line}, column {column}: Enum type must be one of: "
        "[IN, NOT_HAS_PROPERTY, LT, EQ, GT, NOT_IN, GTE, CONTAINS_TOKEN, HAS_PROPERTY, LTE, "
        "NOT_CONTAINS_TOKEN, BETWEEN, NEQ]",
        "category": "VALIDATION_ERROR",
    }


def _empty_operator_refusal(group: int, position: int) -> dict:
    return {
        "status": "error",
        "message": "Invalid input JSON: unable to deserialize field "
        f'"filterGroups[{group}].filters[{position}].operator". Invalid value: ',
        "category": "VALIDATION_ERROR",
    }


def _jobtitle(*groups, compact=True, **top) -> str:
    """A search body on `jobtitle`, one group per argument, each a list of `(operator, value)`."""
    body = {
        "filterGroups": [
            {"filters": [{"propertyName": "jobtitle", "operator": o, "value": v} for o, v in g]}
            for g in groups
        ],
        **top,
    }
    return json.dumps(body, separators=(",", ":")) if compact else json.dumps(body)


def _value_first(value: str, *, ensure_ascii: bool) -> str:
    f = {"propertyName": "jobtitle", "value": value, "operator": "neq"}
    return json.dumps(
        {"filterGroups": [{"filters": [f]}]}, separators=(",", ":"), ensure_ascii=ensure_ascii
    )


def _op(id, raw, want, object_type="contacts", authed=True):
    return pytest.param(raw, want, object_type, authed, id=id)


def _served_as(control: str, *, empty: bool = False) -> tuple:
    """A 200 serving the page of `control`, a body naming the operator the row reads as, which is
    empty on this corpus when `empty` is true."""
    return ("served as", control, empty)


_NEQ = _jobtitle([("NEQ", "Salesperson")])
# One filter on `email` with its operator left to the row.
_WITH_OPERATOR = '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": %s}]}]}'
_OPERATOR_FIELD = "filterGroups[0].filters[0].operator"


# fmt: off
_OPERATOR_ROWS = [
    _op("compact", _jobtitle([("neq", "Salesperson")]), _enum_refusal(1, 68)),
    _op("default-separators", _jobtitle([("neq", "Salesperson")], compact=False), _enum_refusal(1, 73)),
    _op("indent", json.dumps(json.loads(_jobtitle([("neq", "Salesperson")])), indent=2), _enum_refusal(7, 23)),
    _op("crlf", json.dumps(json.loads(_jobtitle([("neq", "Salesperson")])), indent=2).replace("\n", "\r\n"), _enum_refusal(7, 23)),
    _op("lone-cr", '{\r"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS"}]}]}', _enum_refusal(2, 63), object_type="companies"),
    _op("byte-order-mark", '\ufeff{"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS"}]}]}', _enum_refusal(1, 67), object_type="companies"),
    # a UTF-16 body is read in its own encoding, and its byte-order mark takes no column
    _op("utf-16", '{"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS"}]}]}'.encode("utf-16-le"), _enum_refusal(1, 64), object_type="companies"),
    _op("utf-16-byte-order-mark", '{"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS"}]}]}'.encode("utf-16"), _enum_refusal(1, 64), object_type="companies"),
    _op("tab-indent", json.dumps(json.loads(_jobtitle([("neq", "Salesperson")])), indent="\t"), _enum_refusal(7, 18)),
    _op("two-byte-chars-before", _value_first("ééé", ensure_ascii=False), _enum_refusal(1, 85)),
    _op("escaped-chars-before", _value_first("ééé", ensure_ascii=True), _enum_refusal(1, 97)),
    _op("four-byte-char-before", _value_first(chr(0x1F600), ensure_ascii=False), _enum_refusal(1, 83)),
    _op("mixed-case", _jobtitle([("Eq", "x")]), _enum_refusal(1, 68)),
    _op("unknown-name", _jobtitle([("BOGUS", "x")]), _enum_refusal(1, 68)),
    _op("non-ascii-name", json.dumps(json.loads(_jobtitle([("NÉQ", "x")])), separators=(",", ":"), ensure_ascii=False), _enum_refusal(1, 68)),
    _op("no-break-space-before", _jobtitle([(chr(0xA0) + "EQ", "Salesperson")]), _enum_refusal(1, 68)),
    _op("em-space-after", _jobtitle([("EQ" + chr(0x2003), "Salesperson")]), _enum_refusal(1, 68)),
    _op("index-13", _jobtitle([("13", "Salesperson")]), _enum_refusal(1, 68)),
    _op("index-01", _jobtitle([("01", "Salesperson")]), _enum_refusal(1, 68)),
    _op("index-plus-1", _jobtitle([("+1", "Salesperson")]), _enum_refusal(1, 68)),
    _op("empty", _jobtitle([("", "x")]), _empty_operator_refusal(0, 0)),
    _op("blank", _jobtitle([("  ", "Salesperson")]), _empty_operator_refusal(0, 0)),
    _op("empty-second", _jobtitle([("EQ", "Salesperson"), ("", "Salesperson")]), _empty_operator_refusal(0, 1)),
    _op("second-filter", _jobtitle([("EQ", "x"), ("neq", "x")]), _enum_refusal(1, 124)),
    _op("second-group", _jobtitle([("EQ", "x")], [("neq", "x")]), _enum_refusal(1, 138)),
    _op("first-of-two-unknown", _jobtitle([("bogus", "x"), ("neq", "x")]), _enum_refusal(1, 68)),
    _op("first-of-two-groups", _jobtitle([("bogus", "x")], [("neq", "x")]), _enum_refusal(1, 68)),
    _op("empty-in-second-group", _jobtitle([("EQ", "x")], [("", "x")]), _empty_operator_refusal(1, 0)),
    _op("empty-before-unknown", _jobtitle([("", "Salesperson"), ("neq", "Salesperson")]), _empty_operator_refusal(0, 0)),
    _op("unknown-before-empty", _jobtitle([("neq", "Salesperson"), ("", "Salesperson")]), _enum_refusal(1, 68)),
    _op("repeated-operator-key", '{"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"EQ","operator":"neq","value":"Salesperson"}]}]}', _enum_refusal(1, 84)),
    _op("repeated-operator-key-first-unreadable", '{"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"neq","operator":"EQ","value":"Salesperson"}]}]}', _enum_refusal(1, 68)),
    _op("repeated-operator-array-first", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": [], "operator": "EQ", "value": "x"}]}]}', _json_refusal(70, _ARRAY)),
    _op("repeated-filtergroups-key-first-unreadable", '{"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"neq","value":"x"}]}],"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"EQ","value":"x"}]}]}', _enum_refusal(1, 68)),
    _op("repeated-filtergroups-key", '{"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"EQ","value":"x"}]}],"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":"neq","value":"x"}]}]}', _enum_refusal(1, 155)),
    _op("after-an-integer-operator", '{"filterGroups":[{"filters":[{"propertyName":"jobtitle","operator":5,"value":"x"},{"propertyName":"jobtitle","operator":"neq","value":"x"}]}]}', _enum_refusal(1, 121)),
    _op("before-a-cursor-naming-no-record", _jobtitle([("neq", "x")], after="10000"), _enum_refusal(1, 68)),
    _op("after-an-unknown-type", _jobtitle([("neq", "Salesperson")]), {"status": "error", "message": "Unable to infer object type from: nosuchtype"}, object_type="nosuchtype"),
    _op("after-the-credential", _jobtitle([("neq", "Salesperson")]), 401, authed=False),
    _op("space-before", _jobtitle([(" NEQ", "Salesperson")]), _served_as(_NEQ)),
    _op("tab-before", _jobtitle([("\tNEQ", "Salesperson")]), _served_as(_NEQ)),
    _op("u0001-before", _jobtitle([(chr(1) + "NEQ", "Salesperson")]), _served_as(_NEQ)),
    _op("space-after", _jobtitle([("NEQ ", "Salesperson")]), _served_as(_NEQ)),
    _op("index-0", _jobtitle([("0", "Salesperson")]), _served_as(_jobtitle([("EQ", "Salesperson")]), empty=True)),
    _op("index-12", _jobtitle([("12", "Salesperson")]), _served_as(_jobtitle([("NOT_CONTAINS_TOKEN", "Salesperson")]))),
    _op("index-1-after-a-space", _jobtitle([(" 1", "Salesperson")]), _served_as(_NEQ)),
    _op("operator-integer-9", _WITH_OPERATOR % "9", _served_as(_WITH_OPERATOR % '"HAS_PROPERTY"')),
    _op("operator-integer-10", _WITH_OPERATOR % "10", _served_as(_WITH_OPERATOR % '"NOT_HAS_PROPERTY"', empty=True)),
    _op("operator-string-9", _WITH_OPERATOR % '"9"', _served_as(_WITH_OPERATOR % '"HAS_PROPERTY"')),
    _op("operator-negative-zero", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": -0, "value": "ava@acme-health.com"}]}]}', _served_as('{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": "ava@acme-health.com"}]}]}')),
    # an integer outside 0 to 12, a float, a boolean, an array or an object as the operator
    _op("operator-13", _WITH_OPERATOR % "13", _unreadable_field(_OPERATOR_FIELD, "13")),
    _op("operator-minus-1", _WITH_OPERATOR % "-1", _unreadable_field(_OPERATOR_FIELD, "-1")),
    _op("operator-int-min", _WITH_OPERATOR % "-2147483648", _unreadable_field(_OPERATOR_FIELD, "-2147483648")),
    _op("operator-int-max", _WITH_OPERATOR % "2147483647", _unreadable_field(_OPERATOR_FIELD, "2147483647")),
    _op("operator-past-int", _WITH_OPERATOR % "2147483648", _past_int_refusal(80, "2147483648")),
    _op("operator-past-int-negative", _WITH_OPERATOR % "-2147483649", _past_int_refusal(81, "-2147483649")),
    _op("operator-past-long", _WITH_OPERATOR % "99999999999999999999", _past_int_refusal(90, "99999999999999999999")),
    _op("operator-float", _WITH_OPERATOR % "1.5", _json_refusal(70, _mismatched("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _op("operator-float-6.0", _WITH_OPERATOR % "6.0", _json_refusal(70, _mismatched("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _op("operator-exponent", _WITH_OPERATOR % "1e1", _json_refusal(70, _mismatched("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _op("operator-true", _WITH_OPERATOR % "true", _json_refusal(70, _mismatched("Boolean", "VALUE_TRUE"))),
    _op("operator-false", _WITH_OPERATOR % "false", _json_refusal(70, _mismatched("Boolean", "VALUE_FALSE"))),
    _op("operator-empty-array", _WITH_OPERATOR % "[]", _json_refusal(70, _ARRAY)),
    _op("operator-array", _WITH_OPERATOR % '["EQ"]', _json_refusal(70, _ARRAY)),
    _op("operator-object", _WITH_OPERATOR % "{}", _json_refusal(70, _OBJECT)),
    # an operator beside a second value real cannot read
    _op("operator-float-then-propertyName-array", '{"filterGroups": [{"filters": [{"operator": 1.5, "propertyName": []}]}]}', _json_refusal(45, _mismatched("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _op("propertyName-array-then-operator-float", '{"filterGroups": [{"filters": [{"propertyName": [], "operator": 1.5}]}]}', _json_refusal(49, _ARRAY)),
    _op("operator-13-then-query-array", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": 13}]}], "query": ["x"]}', _unreadable_field(_OPERATOR_FIELD, "13")),
    _op("query-array-then-operator-13", '{"query": ["x"], "filterGroups": [{"filters": [{"propertyName": "email", "operator": 13}]}]}', _json_refusal(11, _ARRAY)),
    _op("operator-13-then-null-filter", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": 13}, null]}]}', _unreadable_field(_OPERATOR_FIELD, "13")),
    _op("null-filter-then-operator-13", '{"filterGroups": [{"filters": [null, {"propertyName": "email", "operator": 13}]}]}', _unreadable_field("filterGroups[0].filters[1].operator", "13")),
]
# fmt: on


def test_hubspot_search_reads_a_filter_operator_as_real_does(client, admin_h):
    """`_refuse_an_operator`'s rule, and `_unreadable_member`'s for an operator that is not a
    string, one body per row: the status and message real answered for each operator it could not
    read, and for each it trims (`_TRIM`) or reads as an index (`_OPERATORS_BY_INDEX`), the page of
    a body naming the operator it reads as, and whether that page is empty on this corpus."""
    answered, expected = {}, {}
    for row in _OPERATOR_ROWS:
        raw, want, object_type, authed = row.values
        headers = {"Content-Type": "application/json", **(admin_h if authed else {})}
        url = f"/hubspot/crm/v3/objects/{object_type}/search"
        content = raw if isinstance(raw, bytes) else raw.encode()
        r = client.post(url, headers=headers, content=content)
        if isinstance(want, dict):
            answered[row.id], expected[row.id] = (r.status_code, _body(r)), (400, want)
        elif isinstance(want, tuple):
            _, body, empty = want
            control = client.post(url, headers=headers, content=body.encode()).json()["results"]
            answered[row.id], expected[row.id] = (
                (r.status_code, r.json()["results"], control == []),
                (200, control, empty),
            )
        else:
            answered[row.id], expected[row.id] = r.status_code, want
    assert answered == expected


def test_hubspot_search_prefilter_cannot_change_results(client, admin_h, monkeypatch):
    """The SQL pre-filter is a pure optimisation: it may only skip rows Python would have rejected
    anyway. Every query is run twice — once with the pushdown, once with it disabled — and the
    results and totals must be identical, so a pre-filter that is not a *necessary* condition fails
    here rather than silently dropping matches."""
    from backlot.routers import hubspot as hs

    bodies = [
        {
            "filterGroups": [
                {"filters": [{"propertyName": "industry", "operator": "EQ", "value": "healthcare"}]}
            ]
        },
        {"filterGroups": [{"filters": [{"propertyName": "domain", "operator": "HAS_PROPERTY"}]}]},
        {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "name", "operator": "CONTAINS_TOKEN", "value": "Health"}
                    ]
                }
            ]
        },
        {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "lifecyclestage",
                            "operator": "IN",
                            "values": ["evaluation", "procurement"],
                        }
                    ]
                }
            ]
        },
        # IN on `domain`, which Stealth Health Co lacks: the pushdown drops that record, so Python
        # has to as well
        {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "domain",
                            "operator": "IN",
                            "values": ["acme-health.com", "borealis.example"],
                        }
                    ]
                }
            ]
        },
        # a group whose filters mix a pushable and a non-pushable operator
        {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "name", "operator": "HAS_PROPERTY"},
                        {"propertyName": "employees", "operator": "GT", "value": "100"},
                    ]
                }
            ]
        },
        # OR across groups: no single filter is necessary, so nothing may be pushed down
        {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "industry", "operator": "EQ", "value": "healthcare"}
                    ]
                },
                {
                    "filters": [
                        {"propertyName": "lifecyclestage", "operator": "EQ", "value": "qualified"}
                    ]
                },
            ]
        },
        # a wildcard needle: the pieces around `*` are still substrings of what it matches
        {
            "filterGroups": [
                {
                    "filters": [
                        {"propertyName": "name", "operator": "CONTAINS_TOKEN", "value": "*lin*"}
                    ]
                }
            ]
        },
        {"query": "acme"},
    ]

    def run(body):
        j = client.post(
            "/hubspot/crm/v3/objects/companies/search", headers=admin_h, json={**body, "limit": 100}
        ).json()
        return j["total"], [r["id"] for r in j["results"]]

    with_pushdown = [run(b) for b in bodies]
    monkeypatch.setattr(hs, "_sql_prefilter", lambda body: None)
    without = [run(b) for b in bodies]
    assert with_pushdown == without


def test_hubspot_search_sorts(client, admin_h, tmp_path):
    """`sorts` is advertised, so it has to order the whole match set — not just whatever landed on
    the page. Numeric properties sort numerically, which string ordering would get wrong."""

    def names(direction):
        j = client.post(
            "/hubspot/crm/v3/objects/companies/search",
            headers=admin_h,
            json={
                "filterGroups": [
                    {"filters": [{"propertyName": "employees", "operator": "HAS_PROPERTY"}]}
                ],
                "sorts": [{"propertyName": "employees", "direction": direction}],
            },
        ).json()
        return [r["properties"]["name"] for r in j["results"]]

    assert names("ASCENDING") == ["Acme Health", "Borealis Clinics"]  # 150 then 400
    assert names("DESCENDING") == ["Borealis Clinics", "Acme Health"]
    assert [names(d) for d in (5, None, 0, 1, True, 1.5, [], {})] == [
        ["Acme Health", "Borealis Clinics"]
    ] * 8

    from tests._helpers import corpus_client

    contacts = [
        ("maria", "Johnson", "Brisbane"),
        ("brian", "Halligan", "Cambridge"),
        ("ava", "Chen", None),
        ("bob", "iyer", "austin"),
        ("cara", "diaz", "denver"),
    ]
    records = [
        {
            "source_type": "hubspot",
            "object_type": "contacts",
            "doc_id": name,
            "title": lastname,
            "content": lastname,
            "properties": {
                "email": f"{name}@example.com",
                "lastname": lastname,
                **({"city": city} if city else {}),
            },
        }
        for name, lastname, city in contacts
    ]
    email_order = ["ava", "bob", "brian", "cara", "maria"]
    lastname_order = ["ava", "cara", "brian", "bob", "maria"]
    city_order = ["ava", "bob", "maria", "brian", "cara"]
    cases = [
        (["email"], email_order),
        (["-email"], email_order[::-1]),
        (["lastname"], lastname_order),
        (["-lastname"], lastname_order[::-1]),
        ([{"propertyName": "lastname"}], lastname_order),
        ([{"propertyName": "lastname", "direction": "DESCENDING"}], lastname_order[::-1]),
        (["city"], city_order),
        (["-city"], city_order[::-1]),
        (["email", {"propertyName": "email"}], email_order),
        (["-email", {"propertyName": "email", "direction": "DESCENDING"}], email_order[::-1]),
    ]
    with corpus_client(tmp_path, records) as (contacts_client, settings):
        url = "/hubspot/crm/v3/objects/contacts/search"
        headers = {"Authorization": f"Bearer {settings.admin_token}"}
        served = []
        for sorts, _ in cases:
            r = contacts_client.post(url, headers=headers, json={"sorts": sorts})
            served.append(
                (r.status_code, [c["properties"]["email"] for c in r.json().get("results", [])])
            )
    assert served == [(200, [f"{name}@example.com" for name in order]) for _, order in cases]


def test_hubspot_search_with_no_sort_answers_oldest_createdate_first(tmp_path):
    from tests._helpers import client_for

    records = [
        {
            "source_type": "hubspot",
            "doc_id": doc_id,
            "object_type": "contacts",
            "title": email,
            "properties": {"email": email},
            "created": created,
        }
        for doc_id, email, created in (
            ("hs-c-maria", "emailmaria@hubspot.com", "2026-09-30T09:42:39.215Z"),
            ("hs-c-ava", "ava@example.com", "2026-09-30T09:47:03.441Z"),
            ("hs-c-bh", "bh@hubspot.com", "2026-09-30T09:42:39.729Z"),
            ("hs-c-bob", "bob@example.com", "2026-09-30T09:47:44.340Z"),
            ("hs-c-cara", "cara@example.org", "2026-09-30T09:48:26.603Z"),
        )
    ]
    settings = tiny_corpus(tmp_path, records)
    with client_for(settings, reload=True) as client:
        headers = {"Authorization": f"Bearer {settings.admin_token}"}

        def search(body):
            return client.post(
                "/hubspot/crm/v3/objects/contacts/search", headers=headers, json=body
            ).json()

        def emails(body):
            return [r["properties"]["email"] for r in search(body)["results"]]

        def crawl(body):
            out, after = [], None
            while True:
                page = search({**body, "limit": 2, **({"after": after} if after else {})})
                out += [r["properties"]["email"] for r in page["results"]]
                after = (page.get("paging") or {}).get("next", {}).get("after")
                if after is None:
                    return out

        oldest_first = [
            "emailmaria@hubspot.com",
            "bh@hubspot.com",
            "ava@example.com",
            "bob@example.com",
            "cara@example.org",
        ]
        # No record states `updated`, so each serves its `created` as `updatedAt` too.
        expected_times = {r["properties"]["email"]: (r["created"], r["created"]) for r in records}
        assert {
            r["properties"]["email"]: (r["createdAt"], r["updatedAt"])
            for r in search({})["results"]
        } == expected_times
        no_sort = ({}, {"sorts": []}, {"sorts": None})
        assert [emails(body) for body in no_sort] == [oldest_first] * 3
        assert [crawl(body) for body in no_sort] == [oldest_first] * 3
        # The ids do not ascend in createdate order, so the order above is not id order.
        ids = [int(r["id"]) for r in search({})["results"]]
        assert ids != sorted(ids)
        # A sort still decides the order.
        assert emails({"sorts": [{"propertyName": "email"}]}) == sorted(oldest_first)


def test_hubspot_a_record_serves_its_created_and_updated_to_the_millisecond(tmp_path):
    from tests._helpers import client_for

    # Corpus times no measurement of real's covers, among them times before the epoch, an `updated`
    # of 0 and an `updated` earlier than `created`.
    before_epoch = "1969-12-31T23:59:59.750Z"
    epoch = "1970-01-01T00:00:00.000Z"
    update_cases = (
        ({"created": -0.25}, (before_epoch, before_epoch)),
        ({"created": -0.25, "updated": 0}, (before_epoch, epoch)),
        (
            {"created": 1.215, "updated": 1.9},
            ("1970-01-01T00:00:01.215Z", "1970-01-01T00:00:01.900Z"),
        ),
        (
            {"created": 1.9, "updated": 1.215},
            ("1970-01-01T00:00:01.900Z", "1970-01-01T00:00:01.215Z"),
        ),
        ({"created": 1, "updated": 1}, ("1970-01-01T00:00:01.000Z",) * 2),
    )
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "hubspot",
                "object_type": "contacts",
                "doc_id": f"update-{i}",
                "record_id": str(i + 1),
                **times,
            }
            for i, (times, _expected) in enumerate(update_cases)
        ],
    )
    with client_for(settings, reload=True) as client:
        observed = []
        for i, (_times, expected) in enumerate(update_cases):
            response = client.get(
                f"/hubspot/crm/v3/objects/contacts/{i + 1}",
                headers={"Authorization": f"Bearer {settings.admin_token}"},
            )
            body = response.json()
            observed.append((response.status_code, (body["createdAt"], body["updatedAt"])))
        assert observed == [(200, expected) for _times, expected in update_cases]


_COMPANIES = "/hubspot/crm/v3/objects/companies"
_MEETINGS = "/hubspot/crm/v3/objects/meetings"
_CONTACTS = "/hubspot/crm/v3/objects/contacts"
_AVAS_COMPANIES = "/hubspot/crm/v4/objects/contacts/{ava}/associations/companies"
_UNPARSEABLE_LIMIT = {
    "status": "error",
    "message": "Unable to parse value for query parameter: limit",
}
_BELOW_ONE = "Limit must be greater than or equal to 1."
_PAST_100 = "You can only request at most 100 objects in one request."
_PAST_500 = "Limit must be between 0 and 500."
_PAST_50_WITH_HISTORY = (
    "You can only request at most 50 objects in one request for properties with history."
)


def _lq(id, path, query, want):
    return pytest.param(path, query, want, id=id)


# A `limit` real refuses, with the body it answered, or one it serves, with (a query answering the
# same page, is that page narrower than the one with no `limit`).
# fmt: off
_LIMIT_QUERY_ROWS = [
    _lq("listing-0", _COMPANIES, "limit=0", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-minus-0", _COMPANIES, "limit=-0", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-000", _COMPANIES, "limit=000", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-plus-0", _COMPANIES, "limit=%2B0", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-minus-1", _COMPANIES, "limit=-1", _limit_refusal(_BELOW_ONE, "-1")),
    _lq("listing-minus-arabic-indic-5", _COMPANIES, "limit=-%D9%A5", _limit_refusal(_BELOW_ONE, "-5")),
    _lq("listing-101", _COMPANIES, "limit=101", _limit_refusal(_PAST_100, "101")),
    _lq("listing-0101", _COMPANIES, "limit=0101", _limit_refusal(_PAST_100, "101")),
    _lq("listing-plus-101", _COMPANIES, "limit=%2B101", _limit_refusal(_PAST_100, "101")),
    _lq("listing-fullwidth-101", _COMPANIES, "limit=%EF%BC%91%EF%BC%90%EF%BC%91", _limit_refusal(_PAST_100, "101")),
    _lq("listing-int-max", _COMPANIES, "limit=2147483647", _limit_refusal(_PAST_100, "2147483647")),
    _lq("listing-past-int", _COMPANIES, "limit=2147483648", _UNPARSEABLE_LIMIT),
    _lq("listing-below-int", _COMPANIES, "limit=-2147483649", _UNPARSEABLE_LIMIT),
    _lq("listing-past-pythons-int-digits", _COMPANIES, "limit=" + "9" * 4301, _UNPARSEABLE_LIMIT),
    _lq("listing-abc", _COMPANIES, "limit=abc", _UNPARSEABLE_LIMIT),
    _lq("listing-1.5", _COMPANIES, "limit=1.5", _UNPARSEABLE_LIMIT),
    _lq("listing-exponent", _COMPANIES, "limit=1e2", _UNPARSEABLE_LIMIT),
    _lq("listing-leading-space", _COMPANIES, "limit=%205", _UNPARSEABLE_LIMIT),
    _lq("listing-trailing-space", _COMPANIES, "limit=5%20", _UNPARSEABLE_LIMIT),
    _lq("listing-leading-tab", _COMPANIES, "limit=%095", _UNPARSEABLE_LIMIT),
    _lq("listing-unencoded-plus", _COMPANIES, "limit=+5", _UNPARSEABLE_LIMIT),
    _lq("listing-sign", _COMPANIES, "limit=%2B", _UNPARSEABLE_LIMIT),
    _lq("listing-no-break-space", _COMPANIES, "limit=%C2%A0", _UNPARSEABLE_LIMIT),
    _lq("listing-abc-then-2", _COMPANIES, "limit=abc&limit=2", _UNPARSEABLE_LIMIT),
    _lq("listing-0-then-2", _COMPANIES, "limit=0&limit=2", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-51-with-history", _CONTACTS, "limit=51&propertiesWithHistory=nosuch", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-100-with-history", _CONTACTS, "limit=100&propertiesWithHistory=email", _limit_refusal(_PAST_50_WITH_HISTORY, "100")),
    _lq("listing-101-with-history", _CONTACTS, "limit=101&propertiesWithHistory=email", _limit_refusal(_PAST_50_WITH_HISTORY, "101")),
    _lq("listing-0-with-history", _CONTACTS, "limit=0&propertiesWithHistory=email", _limit_refusal(_BELOW_ONE, "0")),
    _lq("listing-51-with-empty-then-email-history", _CONTACTS, "limit=51&propertiesWithHistory=&propertiesWithHistory=email", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-51-with-x01-history", _CONTACTS, "limit=51&propertiesWithHistory=%01", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-51-with-next-line-history", _CONTACTS, "limit=51&propertiesWithHistory=%C2%85", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-51-with-no-break-space-history", _CONTACTS, "limit=51&propertiesWithHistory=%C2%A0", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-50-with-history", _CONTACTS, "limit=50&propertiesWithHistory=email", ("", False)),
    _lq("listing-51-with-empty-history", _CONTACTS, "limit=51&propertiesWithHistory=", ("", False)),
    _lq("listing-51-with-space-history", _CONTACTS, "limit=51&propertiesWithHistory=%20", ("", False)),
    _lq("listing-51-with-commas-history", _CONTACTS, "limit=51&propertiesWithHistory=%2C%20%2C", ("", False)),
    _lq("listing-51-with-ideographic-space-history", _CONTACTS, "limit=51&propertiesWithHistory=%E3%80%80", ("", False)),
    _lq("archived-meetings-0", _MEETINGS, "archived=true&limit=0", _limit_refusal(_BELOW_ONE, "0")),
    _lq("archived-meetings-abc", _MEETINGS, "archived=true&limit=abc", _UNPARSEABLE_LIMIT),
    _lq("archived-meetings-51-with-history", _MEETINGS, "archived=true&limit=51&propertiesWithHistory=hs_meeting_title", _limit_refusal(_PAST_50_WITH_HISTORY, "51")),
    _lq("listing-plus-1", _COMPANIES, "limit=%2B1", ("limit=1", True)),
    _lq("listing-01", _COMPANIES, "limit=01", ("limit=1", True)),
    _lq("listing-fullwidth-1", _COMPANIES, "limit=%EF%BC%91", ("limit=1", True)),
    _lq("listing-arabic-indic-1", _COMPANIES, "limit=%D9%A1", ("limit=1", True)),
    _lq("listing-2-then-abc", _COMPANIES, "limit=2&limit=abc", ("limit=2", True)),
    _lq("listing-100", _COMPANIES, "limit=100", ("", False)),
    _lq("listing-empty", _COMPANIES, "limit=", ("", False)),
    _lq("listing-space", _COMPANIES, "limit=%20", ("", False)),
    _lq("listing-tab", _COMPANIES, "limit=%09", ("", False)),
    _lq("listing-newline", _COMPANIES, "limit=%0A", ("", False)),
    _lq("listing-empty-then-1", _COMPANIES, "limit=&limit=1", ("", False)),
    _lq("associations-501", _AVAS_COMPANIES, "limit=501", _limit_refusal(_PAST_500, "501", "API_LIMIT")),
    _lq("associations-0501", _AVAS_COMPANIES, "limit=0501", _limit_refusal(_PAST_500, "501", "API_LIMIT")),
    _lq("associations-plus-501", _AVAS_COMPANIES, "limit=%2B501", _limit_refusal(_PAST_500, "501", "API_LIMIT")),
    _lq("associations-fullwidth-501", _AVAS_COMPANIES, "limit=%EF%BC%95%EF%BC%90%EF%BC%91", _limit_refusal(_PAST_500, "501", "API_LIMIT")),
    _lq("associations-minus-1", _AVAS_COMPANIES, "limit=-1", _limit_refusal(_PAST_500, "-1", "API_LIMIT")),
    _lq("associations-minus-0001", _AVAS_COMPANIES, "limit=-0001", _limit_refusal(_PAST_500, "-1", "API_LIMIT")),
    _lq("associations-501-then-2", _AVAS_COMPANIES, "limit=501&limit=2", _limit_refusal(_PAST_500, "501", "API_LIMIT")),
    _lq("associations-past-int", _AVAS_COMPANIES, "limit=2147483648", _UNPARSEABLE_LIMIT),
    _lq("associations-past-pythons-int-digits", _AVAS_COMPANIES, "limit=" + "9" * 4301, _UNPARSEABLE_LIMIT),
    _lq("associations-abc", _AVAS_COMPANIES, "limit=abc", _UNPARSEABLE_LIMIT),
    _lq("associations-minus", _AVAS_COMPANIES, "limit=-", _UNPARSEABLE_LIMIT),
    _lq("associations-minus-0", _AVAS_COMPANIES, "limit=-0", ("limit=0", True)),
    _lq("associations-minus-00", _AVAS_COMPANIES, "limit=-00", ("limit=0", True)),
    _lq("associations-plus-5", _AVAS_COMPANIES, "limit=%2B5", ("limit=5", False)),
    _lq("associations-empty", _AVAS_COMPANIES, "limit=", ("", False)),
    _lq("associations-tab", _AVAS_COMPANIES, "limit=%09", ("", False)),
    _lq("associations-2-then-501", _AVAS_COMPANIES, "limit=2&limit=501", ("limit=2", False)),
]
# fmt: on


def test_hubspot_listings_read_a_limit_as_real_does(client, admin_h, ava):
    answered, expected = {}, {}
    for row in _LIMIT_QUERY_ROWS:
        path, query, want = row.values
        url = path.format(ava=ava)
        r = client.get(f"{url}?{query}", headers=admin_h)
        if isinstance(want, dict):
            answered[row.id], expected[row.id] = (r.status_code, _body(r)), (400, want)
        else:
            control = client.get(f"{url}?{want[0]}", headers=admin_h).json()
            unlimited = client.get(url, headers=admin_h).json()
            answered[row.id] = (r.status_code, r.json(), control != unlimited)
            expected[row.id] = (200, control, want[1])
    assert answered == expected


def test_hubspot_search_is_acl_scoped(client, tokens_yaml):
    """Search must filter by the caller like every other read — not only the plain listing."""
    users = {u["email"]: u["token"] for u in tokens_yaml["users"]}
    body = {"filterGroups": [{"filters": [{"propertyName": "name", "operator": "HAS_PROPERTY"}]}]}
    ava = {"Authorization": f"Bearer {users['ava@acme.com']}"}
    hana = {"Authorization": f"Bearer {users['hana@acme.com']}"}
    assert "Stealth Health Co" not in _hs_search_names(client, ava, **body)
    assert "Stealth Health Co" in _hs_search_names(client, hana, **body)


def test_hubspot_associations_page_past_the_first_page(client, admin_h):
    """Associations need the same cursor contract as listings: at `limit=1` over a company with two
    associated records, both must be reachable and the walk must terminate."""
    listed = client.get(
        "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    acme = next(r for r in listed if r["properties"].get("name") == "Acme Health")
    url = f"/hubspot/crm/v4/objects/companies/{acme['id']}/associations/notes"
    # the SAMPLE company has one note; add the contact link to get two association rows overall
    seen, after, pages = [], None, 0
    while True:
        params = {"limit": 1, **({"after": after} if after else {})}
        j = client.get(url, headers=admin_h, params=params).json()
        seen += [r["toObjectId"] for r in j["results"]]
        pages += 1
        nxt = (j.get("paging") or {}).get("next")
        if not nxt:
            break
        after = nxt["after"]
        assert pages < 10, "association paging did not terminate"
    assert len(seen) == len(set(seen)) >= 1
    # a cursor naming no record must fail rather than silently restart
    assert client.get(url, headers=admin_h, params={"after": "0000000000"}).status_code == 400


def test_hubspot_batch_read_partial_is_207(client, admin_h):
    """batch_read's envelope and the type its missing-id error names, measured and inferred as
    ``backlot.routers.hubspot.batch_read`` says."""
    company = client.get("/hubspot/crm/v3/objects/companies", headers=admin_h).json()["results"][0]
    contact = client.get("/hubspot/crm/v3/objects/contacts", headers=admin_h).json()["results"][0]
    cid, rid = company["id"], contact["id"]
    rows = [
        ("companies", "COMPANY", [cid, "111111111111"], [company], ["111111111111"]),
        ("contacts", "CONTACT", [rid, "1"], [contact], ["1"]),
        ("contacts", "CONTACT", ["1", "2"], [], ["1", "2"]),
        ("contacts", "CONTACT", _ONE_TO_100, [], _ONE_TO_100),
        ("contacts", "CONTACT", ["abc"], [], ["abc"]),
        ("contacts", "CONTACT", ["2", "1", "2", "1"], [], ["2", "1"]),
        ("contacts", "CONTACT", [rid, "2", rid, "1", "2"], [contact], ["2", "1"]),
        ("deals", "DEAL", [rid, "1"], [], [rid, "1"]),
    ]
    rows += [
        (spelling, name, ["1", "2", "1"], [], ["1", "2"])
        for spelling, name in [
            ("contact", "CONTACT"),
            ("0-1", "CONTACT"),
            ("COMPANY", "COMPANY"),
            ("0-2", "COMPANY"),
            ("deal", "DEAL"),
            ("0-3", "DEAL"),
            ("notes", "NOTE"),
            ("line_items", "LINE_ITEM"),
            ("taxes", "TAX"),
            ("meetings", "MEETING_EVENT"),
            ("meeting", "MEETING_EVENT"),
            ("meeting_event", "MEETING_EVENT"),
            ("0-47", "MEETING_EVENT"),
            ("appointments", "APPOINTMENT"),
            ("courses", "COURSE"),
            ("listings", "LISTING"),
            ("payments", "PAYMENT"),
            ("postal_mail", "POSTAL_MAIL"),
        ]
    ]
    answered, expected = [], []
    for object_type, name, ids, results, missing in rows:
        r = client.post(
            f"/hubspot/crm/v3/objects/{object_type}/batch/read",
            headers=admin_h,
            json={"inputs": [{"id": value} for value in ids]},
        )
        answered.append((r.status_code, _batch_body(r)))
        expected.append(
            (
                207,
                {
                    "status": "COMPLETE",
                    "results": results,
                    "errors": [
                        {
                            "status": "error",
                            "category": "OBJECT_NOT_FOUND",
                            "message": f"Could not get some {name} objects, they may be deleted or "
                            "not exist. Check that ids are valid.",
                            "context": {"ids": missing},
                        }
                    ],
                    "numErrors": 1,
                },
            )
        )
    assert answered == expected


_ONE_TO_100 = [str(i) for i in range(1, 101)]
_PAST_100_IDS = (
    "The maximum number of inputs supported in a batch is 100. "
    "Please reduce the number of items and try again"
)
_PAST_50_HISTORIES = (
    "The maximum number of inputs supported in a batch request for property histories is 50. "
    "Please reduce the number of items and try again"
)


def _id_objects(n: int) -> list[dict]:
    return [{"id": str(i)} for i in range(1, n + 1)]


# What each batch/read is sent beside `inputs`, and the message that refuses it, or None where it
# is read.
_BATCH_CAP_ROWS = [
    ("101-objects", _id_objects(101), {}, _PAST_100_IDS),
    ("101-strings", [*_ONE_TO_100, "101"], {}, _PAST_100_IDS),
    ("an-integer-101", [*_ONE_TO_100, {"id": 101}], {}, _PAST_100_IDS),
    ("space-1", [*_ONE_TO_100, " 1"], {}, _PAST_100_IDS),
    ("zero-1", [*_ONE_TO_100, "01"], {}, _PAST_100_IDS),
    ("5.0", [*_ONE_TO_100, {"id": 5.0}], {}, _PAST_100_IDS),
    ("true", [*_ONE_TO_100, {"id": True}], {}, _PAST_100_IDS),
    ("100-objects", _id_objects(100), {}, None),
    ("one-id-101-times", [{"id": "1"}] * 101, {}, None),
    ("100-ids-twice", _ONE_TO_100 * 2, {}, None),
    ("an-integer-5-beside-5", [*_ONE_TO_100, {"id": 5}], {}, None),
    ("51-with-history", _id_objects(51), {"propertiesWithHistory": ["nosuch"]}, _PAST_50_HISTORIES),
    (
        "101-with-history",
        _id_objects(101),
        {"propertiesWithHistory": ["email"]},
        _PAST_50_HISTORIES,
    ),
    ("50-with-history", _id_objects(50), {"propertiesWithHistory": ["email"]}, None),
    (
        "50-ids-in-51-inputs-with-history",
        [*_id_objects(50), {"id": "1"}],
        {"propertiesWithHistory": ["email"]},
        None,
    ),
    (
        "51-with-empty-name-history",
        _id_objects(51),
        {"propertiesWithHistory": [""]},
        _PAST_50_HISTORIES,
    ),
    ("51-with-empty-history", _id_objects(51), {"propertiesWithHistory": []}, None),
    ("51-without-history", _id_objects(51), {}, None),
]


def test_hubspot_batch_read_refuses_more_ids_than_it_takes(client, admin_h):
    """Each row is how `_HUBSPOT_BATCH_MAX` counts its inputs, or `_HISTORY_MAX` caps them."""
    answered, expected = {}, {}
    for name, inputs, history, refusal in _BATCH_CAP_ROWS:
        r = client.post(
            "/hubspot/crm/v3/objects/contacts/batch/read",
            headers=admin_h,
            json={"inputs": inputs, **history},
        )
        if refusal is not None:
            answered[name] = (r.status_code, _body(r))
            expected[name] = (
                400,
                {"status": "error", "message": refusal, "category": "VALIDATION_ERROR"},
            )
            continue
        body = _batch_body(r) if r.status_code == 207 else r.json()
        contexts = [error["context"] for error in body.get("errors", [])]
        answered[name] = (r.status_code, body.get("numErrors"), contexts)
        ids = [str(item["id"]) if isinstance(item, dict) else item for item in inputs]
        expected[name] = (207, 1, [{"ids": list(dict.fromkeys(ids))}])
    assert answered == expected


def test_hubspot_batch_read(client, admin_h):
    listed = client.get(
        "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    ids = [r["id"] for r in listed]
    projected = [r | {"properties": {"name": r["properties"]["name"]}} for r in listed]
    rows = [
        ([{"id": i} for i in ids], projected),
        ([{"id": ids[0]}] * 101, projected[:1]),
        ([ids[0], {"id": ids[0]}, ids[0]], projected[:1]),
        ([], []),
    ]
    answered, expected = [], []
    for inputs, results in rows:
        r = client.post(
            "/hubspot/crm/v3/objects/companies/batch/read",
            headers=admin_h,
            json={"inputs": inputs, "properties": ["name"]},
        )
        answered.append((r.status_code, _batch_body(r)))
        expected.append((200, {"status": "COMPLETE", "results": results}))
    assert answered == expected


def test_hubspot_batch_read_custom_type_names(tmp_path):
    """A custom type's missing-id error names its corpus spelling in upper case, as
    ``backlot.routers.hubspot.batch_read`` infers it."""
    from tests._helpers import client_for

    rows = [("Widgets", "WIDGETS"), ("2-12345", "2-12345")]
    settings = tiny_corpus(
        tmp_path,
        [
            {
                "source_type": "hubspot",
                "doc_id": name,
                "object_type": name,
                "title": name,
                "content": "Custom object.",
            }
            for name, _ in rows
        ],
    )
    answered, expected = [], []
    with client_for(settings) as client:
        for name, label in rows:
            rid = served_id("hubspot", name)
            r = client.post(
                f"/hubspot/crm/v3/objects/{name}/batch/read",
                headers={"Authorization": f"Bearer {settings.admin_token}"},
                json={"inputs": [rid, "1", rid, "1"]},
            )
            body = _batch_body(r)
            answered.append(
                (
                    r.status_code,
                    [item["id"] for item in body["results"]],
                    body["errors"],
                    body["numErrors"],
                )
            )
            expected.append(
                (
                    207,
                    [rid],
                    [
                        {
                            "status": "error",
                            "category": "OBJECT_NOT_FOUND",
                            "message": f"Could not get some {label} objects, they may be deleted or "
                            "not exist. Check that ids are valid.",
                            "context": {"ids": ["1"]},
                        }
                    ],
                    1,
                )
            )
    assert answered == expected


def _br(id, raw, want, object_type="companies", authed=True):
    return pytest.param(raw, want, object_type, authed, id=id)


_ONE = '{"inputs":[{"id":"1"}],'


def _no_id(column: int) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON on line 1, column {column}. "
        "Some required fields were not set: [id]",
        "category": "VALIDATION_ERROR",
    }


# fmt: off
_BATCH_BODY_ROWS = [
    _br("inputs-string", '{"inputs":"x"}', _json_refusal(11, _not_a_list("String", "VALUE_STRING"))),
    _br("inputs-blank-string", '{"inputs":" "}', _json_refusal(11, _not_a_list("String", "VALUE_STRING"))),
    _br("inputs-string-after-a-lone-cr", '{\r"inputs":"x"}', _json_refusal(10, _not_a_list("String", "VALUE_STRING"), line=2)),
    _br("inputs-string-after-crlf", '{\r\n"inputs":"x"}', _json_refusal(10, _not_a_list("String", "VALUE_STRING"), line=2)),
    _br("inputs-string-after-a-byte-order-mark", '\ufeff{"inputs":"x"}', _json_refusal(14, _not_a_list("String", "VALUE_STRING"))),
    _br("inputs-object", '{"inputs":{"id":"1"}}', _json_refusal(11, _not_a_list("Object", "START_OBJECT"))),
    _br("inputs-integer", '{"inputs":5}', _json_refusal(11, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _br("inputs-float", '{"inputs":1.5}', _json_refusal(11, _not_a_list("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _br("inputs-true", '{"inputs":true}', _json_refusal(11, _not_a_list("Boolean", "VALUE_TRUE"))),
    _br("inputs-false", '{"inputs":false}', _json_refusal(11, _not_a_list("Boolean", "VALUE_FALSE"))),
    _br("int-element", '{"inputs":[7]}', _json_refusal(12, _no_creator("int/Int", "Number value (7)"))),
    _br("int-element-minus-2^31", '{"inputs":[-2147483648]}', _json_refusal(12, _no_creator("int/Int", "Number value (-2147483648)"))),
    _br("int-element-2^31", '{"inputs":[2147483648]}', _json_refusal(12, _no_creator("long/Long", "Number value (2147483648)"))),
    _br("int-element-minus-2^63", '{"inputs":[-9223372036854775808]}', _json_refusal(12, _no_creator("long/Long", "Number value (-9223372036854775808)"))),
    _br("int-element-2^63", '{"inputs":[9223372036854775808]}', _json_refusal(12, _no_creator("BigInteger", "Number value (9223372036854775808)"))),
    _br("float-element", '{"inputs":[1.5]}', _json_refusal(12, _no_creator("double/Double", "Number value (1.5)"))),
    _br("float-element-1e7", '{"inputs":[1e7]}', _json_refusal(12, _no_creator("double/Double", "Number value (1.0E7)"))),
    _br("float-element-mantissa", '{"inputs":[123456789.125]}', _json_refusal(12, _no_creator("double/Double", "Number value (1.23456789125E8)"))),
    _br("float-element-1e-3", '{"inputs":[0.001]}', _json_refusal(12, _no_creator("double/Double", "Number value (0.001)"))),
    _br("float-element-1e-4", '{"inputs":[1e-4]}', _json_refusal(12, _no_creator("double/Double", "Number value (1.0E-4)"))),
    _br("float-element-1e400", '{"inputs":[1e400]}', _json_refusal(12, _no_creator("double/Double", "Number value (Infinity)"))),
    _br("float-element-minus-1e400", '{"inputs":[-1e400]}', _json_refusal(12, _no_creator("double/Double", "Number value (-Infinity)"))),
    _br("float-element-minus-zero", '{"inputs":[-0.0]}', _json_refusal(12, _no_creator("double/Double", "Number value (-0.0)"))),
    _br("boolean-element", '{"inputs":[true]}', _json_refusal(12, _no_creator("boolean/Boolean", "boolean value (true)"))),
    _br("array-element", '{"inputs":[["1"]]}', _json_refusal(12, _ARRAY)),
    _br("int-after-a-string", '{"inputs":["1",7]}', _json_refusal(16, _no_creator("int/Int", "Number value (7)"))),
    _br("int-after-an-object", '{"inputs":[{"id":"1"},7]}', _json_refusal(23, _no_creator("int/Int", "Number value (7)"))),
    _br("null-id", '{"inputs":[{"id":null}]}', _no_id(22)),
    _br("null-id-spaced", '{"inputs":[{"id":null }]}', _no_id(23)),
    _br("missing-id", '{"inputs":[{}]}', _no_id(13)),
    _br("null-id-in-the-second-input", '{"inputs":[{"id":"1"},{"id":null}]}', _no_id(33)),
    _br("object-id", '{"inputs":[{"id":{}}]}', _json_refusal(18, _OBJECT)),
    _br("empty-array-id", '{"inputs":[{"id":[]}]}', _json_refusal(18, _ARRAY)),
    _br("array-id", '{"inputs":[{"id":["1"]}]}', _json_refusal(18, _ARRAY)),
    _br("missing-id-before-an-int", '{"inputs":[{},7]}', _no_id(13)),
    _br("int-before-a-missing-id", '{"inputs":[7,{}]}', _json_refusal(12, _no_creator("int/Int", "Number value (7)"))),
    _br("object-id-before-a-null-id", '{"inputs":[{"id":{}},{"id":null}]}', _json_refusal(18, _OBJECT)),
    _br("null-element", '{"inputs":[null]}', {"status": "error", "message": "Input IDs must be non-null."}),
    _br("int-after-null", '{"inputs":[null,7]}', _json_refusal(17, _no_creator("int/Int", "Number value (7)"))),
    _br("properties-after-null", '{"inputs":[null],"properties":"x"}', _json_refusal(31, _no_creator("String", "String value ('x')"))),
    _br("properties-string", _ONE + '"properties":"name"}', _json_refusal(37, _no_creator("String", "String value ('name')"))),
    _br("properties-padded", _ONE + '"properties":" name\\t"}', _json_refusal(37, _no_creator("String", "String value ('name')"))),
    _br("properties-commas", _ONE + '"properties":"name,domain"}', _json_refusal(37, _no_creator("String", "String value ('name,domain')"))),
    _br("properties-no-break-space", _ONE + '"properties":"\\u00a0"}', _json_refusal(37, _no_creator("String", "String value (' ')"))),
    _br("properties-empty", _ONE + '"properties":""}', _unreadable_field("properties")),
    _br("properties-blank", _ONE + '"properties":' + json.dumps(" \t\n\x01") + "}", _unreadable_field("properties")),
    _br("properties-integer", _ONE + '"properties":5}', _json_refusal(37, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _br("properties-object", _ONE + '"properties":{}}', _json_refusal(37, _not_a_list("Object", "START_OBJECT"))),
    _br("properties-false", _ONE + '"properties":false}', _json_refusal(37, _not_a_list("Boolean", "VALUE_FALSE"))),
    _br("properties-null-element", _ONE + '"properties":[null]}', _json_refusal(43, "properties element")),
    _br("properties-null-element-then-spaces", _ONE + '"properties":[null]}   ', _json_refusal(43, "properties element")),
    _br("properties-null-between-strings", _ONE + '"properties":["email",null,"firstname"]}', _json_refusal(63, "properties element")),
    _br("properties-object-element", _ONE + '"properties":[{}]}', _json_refusal(38, _OBJECT)),
    _br("properties-array-element", _ONE + '"properties":[[]]}', _json_refusal(38, _ARRAY)),
    _br("properties-null-before-an-object", _ONE + '"properties":[null,{}]}', _json_refusal(43, _OBJECT)),
    _br("with-history-null-element", _ONE + '"propertiesWithHistory":[null]}', _json_refusal(54, "propertiesWithHistory element")),
    _br("with-history-object-element", _ONE + '"propertiesWithHistory":[{}]}', _json_refusal(49, _OBJECT)),
    _br("with-history-array-element", _ONE + '"propertiesWithHistory":[[]]}', _json_refusal(49, _ARRAY)),
    _br("null-elements-with-history-first", _ONE + '"propertiesWithHistory":[null],"properties":[null]}', _json_refusal(74, "properties element")),
    _br("null-property-after-a-null-input", '{"inputs":[null],"properties":[null]}', _json_refusal(37, "properties element")),
    _br("null-history-before-a-null-input", '{"propertiesWithHistory":[null],"inputs":[null]}', _json_refusal(48, "propertiesWithHistory element")),
    _br("null-property-before-a-string-inputs", '{"properties":[null],"inputs":"x"}', _json_refusal(31, _not_a_list("String", "VALUE_STRING"))),
    _br("null-id-before-a-null-property", '{"inputs":[{"id":null}],"properties":[null]}', _no_id(22)),
    _br("with-history-string", _ONE + '"propertiesWithHistory":"name"}', _json_refusal(48, _no_creator("String", "String value ('name')"))),
    _br("with-history-empty", _ONE + '"propertiesWithHistory":""}', _unreadable_field("propertiesWithHistory")),
    _br("with-history-float", _ONE + '"propertiesWithHistory":1.5}', _json_refusal(48, _not_a_list("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _br("properties-before-inputs", '{"properties":"name","inputs":"x"}', _json_refusal(15, _no_creator("String", "String value ('name')"))),
    _br("integer-properties-before-inputs", '{"properties":5,"inputs":"x"}', _json_refusal(15, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _br("inputs-before-properties", '{"inputs":1.5,"properties":"x"}', _json_refusal(11, _not_a_list("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _br("with-history-before-properties", _ONE + '"propertiesWithHistory":"a","properties":"b"}', _json_refusal(48, _no_creator("String", "String value ('a')"))),
    _br("after-an-unknown-member", '{"bogus":1,"inputs":"x"}', _json_refusal(21, _not_a_list("String", "VALUE_STRING"))),
    _br("after-an-unknown-type", '{"inputs":"x"}', {"status": "error", "message": "Unable to infer object type from: nosuchtype"}, object_type="nosuchtype"),
    _br("after-the-credential", '{"inputs":"x"}', 401, authed=False),
    _br("null-inputs", '{"inputs":null}', 200),
    _br("absent-inputs", '{}', 200),
    _br("idProperty-array", '{"inputs":[{"id":"1"}],"idProperty":[]}', _json_refusal(37, _ARRAY), object_type="contacts"),
    _br("idProperty-object", '{"inputs":[{"id":"1"}],"idProperty":{}}', _json_refusal(37, _OBJECT), object_type="contacts"),
    _br("null-properties", _ONE + '"properties":null}', 207),
    _br("number-in-properties", _ONE + '"properties":[5]}', 207),
    _br("boolean-in-properties", _ONE + '"properties":[true]}', 207),
    _br("number-in-with-history", _ONE + '"propertiesWithHistory":[5]}', 207),
    _br("boolean-in-with-history", _ONE + '"propertiesWithHistory":[true]}', 207),
]
# fmt: on


def test_hubspot_batch_read_refuses_a_body_real_cannot_read(client, admin_h):
    """`_refuse_a_batch_read_shape`'s rule, one body per row: the status and body real answered,
    including which member it names when two are wrong, and the status for a null member, or a
    number or boolean in either properties list, which real reads (a 207 here because no company
    has id `1`)."""
    answered, expected = {}, {}
    for row in _BATCH_BODY_ROWS:
        raw, want, object_type, authed = row.values
        headers = {"Content-Type": "application/json", **(admin_h if authed else {})}
        url = f"/hubspot/crm/v3/objects/{object_type}/batch/read"
        r = client.post(url, headers=headers, content=raw.encode())
        if isinstance(want, dict):
            answered[row.id], expected[row.id] = (r.status_code, _body(r)), (400, want)
        else:
            answered[row.id], expected[row.id] = r.status_code, want
            if want in (200, 207):
                _batch_body(r)
    assert answered == expected


_MISSING_ID_SPELLINGS = [
    ("true", "true"),
    ("false", "false"),
    ("1e3", "1e3"),
    ("1E3", "1E3"),
    ("1e7", "1e7"),
    ("1.0", "1.0"),
    ("-1", "-1"),
    ("-0.0", "-0.0"),
    ("99999999999999999999", "99999999999999999999"),
    ('"missing-id"', "missing-id"),
    (r'"missing\u002did"', "missing-id"),
    (r'"missing\"\\id"', 'missing"\\id'),
    # control characters, a literal backslash-u and a backslash beside a control character: the
    # 207's bytes carry each genuine escape in upper-case hex and leave the rest as written
    (r'"\u000bmissing"', "\x0bmissing"),
    (r'"\\u000bmissing"', "\\u000bmissing"),
    (r'"\\\u000bmissing"', "\\\x0bmissing"),
]


def test_hubspot_batch_read_names_a_missing_id_as_the_body_spells_it(client, admin_h):
    """batch_read's grouped context.ids with _batch_read_id's numeric and decoded spellings."""
    rows = [([raw_id], [echoed]) for raw_id, echoed in _MISSING_ID_SPELLINGS]
    rows += [
        (
            [raw_id for raw_id, _ in _MISSING_ID_SPELLINGS] * 2,
            list(dict.fromkeys(echoed for _, echoed in _MISSING_ID_SPELLINGS)),
        ),
        (
            ["1", '"1"', r'"\u0031"', '"01"', '" 1"', "1.0", "1e0", "1E0", "true", '"true"'],
            ["1", "01", " 1", "1.0", "1e0", "1E0", "true"],
        ),
    ]
    answered, expected = [], []
    for raw_ids, echoed in rows:
        r = client.post(
            "/hubspot/crm/v3/objects/contacts/batch/read",
            headers={**admin_h, "Content-Type": "application/json"},
            content=(
                '{"inputs":[' + ",".join('{"id":' + raw_id + "}" for raw_id in raw_ids) + "]}"
            ).encode(),
        )
        j = r.json()
        errors = j.get("errors") or [{}]
        answered.append(
            (
                r.status_code,
                (j.get("status"), j.get("results"), j.get("numErrors"), len(errors)),
                errors[0].get("category"),
                errors[0].get("context"),
            )
        )
        expected.append((207, ("COMPLETE", [], 1, 1), "OBJECT_NOT_FOUND", {"ids": echoed}))
        # the rows naming a control character, a literal backslash-u or a backslash beside one:
        # a genuine escape takes upper-case hex, the rest keep the spelling written for them
        for decoded, written, never in (
            ("\x0bmissing", b'"\\u000Bmissing"', b'"\\u000bmissing"'),
            ("\\u000bmissing", b'"\\\\u000bmissing"', b'"\\\\u000Bmissing"'),
            ("\\\x0bmissing", b'"\\\\\\u000Bmissing"', b'"\\\\\\u000bmissing"'),
        ):
            if decoded in echoed:
                assert written in r.content, decoded
                assert never not in r.content, decoded
    assert answered == expected


_FOUND_ID_SPELLINGS = [
    ("integer", None, None),
    ("escaped-string", None, None),
    ("escaped-string", "properties", "5"),
    ("escaped-string", "properties", "true"),
    ("escaped-string", "propertiesWithHistory", "5"),
    ("escaped-string", "propertiesWithHistory", "true"),
    ("duplicates", None, None),
]


def test_hubspot_batch_read_finds_a_record_by_an_integer_or_an_escaped_id(client, admin_h):
    """A record's id sent as a JSON integer, or as a string of `\\u` escapes, finds the record
    as real's does, the escaped one also beside a `5` or a `true` in either properties list."""
    listed = client.get("/hubspot/crm/v3/objects/contacts", headers=admin_h).json()["results"]
    rid = listed[0]["id"]
    assert rid.isascii() and rid.isdigit()
    answered = {}
    for spelling, field, literal in _FOUND_ID_SPELLINGS:
        raw_id = (
            rid if spelling == "integer" else '"' + "".join(f"\\u{ord(c):04x}" for c in rid) + '"'
        )
        raw = '{"inputs":[{"id":' + raw_id + "}]"
        if spelling == "duplicates":
            raw = '{"inputs":["' + rid + '",{"id":' + rid + '},{"id":' + raw_id + "}]"
        if field is not None:
            raw += ',"' + field + '":[' + literal + "]"
        raw += "}"
        r = client.post(
            "/hubspot/crm/v3/objects/contacts/batch/read",
            headers={**admin_h, "Content-Type": "application/json"},
            content=raw.encode(),
        )
        answered[(spelling, field, literal)] = (
            r.status_code,
            [record["id"] for record in r.json().get("results", [])],
        )
    assert answered == {row: (200, [rid]) for row in _FOUND_ID_SPELLINGS}


def _token_refusal(column: int, token: str, line: int = 1) -> dict:
    return {
        "status": "error",
        "message": f"Invalid input JSON on line {line}, column {column}: Non-standard token "
        f"'{token}': enable `JsonReadFeature.ALLOW_NON_NUMERIC_NUMBERS` to allow",
    }


def _nt(id, route, raw, want, object_type="companies", authed=True):
    return pytest.param(route, raw, want, object_type, authed, id=id)


_A_FILTER = '{"filterGroups":[{"filters":[{"propertyName":"name","operator":"EQ","value":%s}]}]}'
_AN_OPERATOR = '"filterGroups":[{"filters":[{"propertyName":"name","operator":%s,"value":"x"}]}]'


def _in_filter(count: int, operator: str = "IN") -> dict:
    """A filter on `email` whose values are `"v0"` up to `"v<count - 1>"`."""
    return {
        "propertyName": "email",
        "operator": operator,
        "values": [f"v{i}" for i in range(count)],
    }


# A `filterGroups` member of one `IN` filter of 101 values, spaced as `json.dumps` spaces it.
_GROUP_OF_101 = json.dumps({"filterGroups": [{"filters": [_in_filter(101)]}]})[1:-1]

# fmt: off
_TOKEN_ROWS = [
    _nt("inputs", "batch/read", '{"inputs":NaN}', _token_refusal(14, "NaN")),
    _nt("an-input", "batch/read", '{"inputs":[NaN]}', _token_refusal(15, "NaN")),
    _nt("an-input-infinity", "batch/read", '{"inputs":[Infinity]}', _token_refusal(20, "Infinity")),
    _nt("an-input-minus-infinity", "batch/read", '{"inputs":[-Infinity]}', _token_refusal(21, "-Infinity")),
    _nt("properties", "batch/read", _ONE + '"properties":NaN}', _token_refusal(40, "NaN")),
    _nt("an-id-in-an-input", "batch/read", '{"inputs":[{"id":NaN}]}', _token_refusal(21, "NaN")),
    _nt("an-unknown-member", "batch/read", '{"bogus":NaN}', _token_refusal(13, "NaN")),
    _nt("limit", "search", '{"limit":NaN}', _token_refusal(13, "NaN")),
    _nt("limit-infinity", "search", '{"limit":Infinity}', _token_refusal(18, "Infinity")),
    _nt("after", "search", '{"after":NaN}', _token_refusal(13, "NaN")),
    _nt("a-filter-value", "search", _A_FILTER % "NaN", _token_refusal(80, "NaN")),
    _nt("filter-groups", "search", '{"filterGroups":NaN}', _token_refusal(20, "NaN")),
    _nt("filters", "search", '{"filterGroups":[{"filters":NaN}]}', _token_refusal(32, "NaN")),
    _nt("contacts", "search", '{"limit":NaN}', _token_refusal(13, "NaN"), object_type="contacts"),
    _nt("a-bare-token", "search", "NaN", _token_refusal(4, "NaN")),
    _nt("a-bare-minus-infinity", "batch/read", "-Infinity", _token_refusal(10, "-Infinity")),
    # the position, counted as `_token_at` counts one
    _nt("lf", "search", '{\n"limit":NaN}', _token_refusal(12, "NaN", line=2)),
    _nt("crlf", "search", '{\r\n"limit":NaN}', _token_refusal(12, "NaN", line=2)),
    _nt("lone-cr", "search", '{\r"limit":NaN}', _token_refusal(12, "NaN", line=2)),
    _nt("double-cr", "search", '{\r\r"limit":NaN}', _token_refusal(12, "NaN", line=3)),
    _nt("byte-order-mark", "search", b'\xef\xbb\xbf{"limit":NaN}', _token_refusal(16, "NaN")),
    _nt("tab", "search", '{\t"limit":NaN}', _token_refusal(14, "NaN")),
    _nt("two-byte-char-before", "search", '{"query":"é","limit":NaN}', _token_refusal(26, "NaN")),
    _nt("three-and-four-byte-chars-before", "search", '{"query":"' + chr(0x20AC) + chr(0x1F600) + '","limit":NaN}', _token_refusal(31, "NaN")),
    _nt("escaped-char-before", "search", '{"query":"\\u00e9","limit":NaN}', _token_refusal(30, "NaN")),
    _nt("spelled-in-a-string-before", "search", '{"query":"a\\"NaN","limit":NaN}', _token_refusal(30, "NaN")),
    _nt("repeated-key", "search", '{"limit":5,"limit":NaN}', _token_refusal(23, "NaN")),
    # UTF-16, and a byte that does not decode behind the token: the text ahead of it is scanned
    _nt("utf-16", "search", '{"limit":NaN}'.encode("utf-16-be"), _token_refusal(13, "NaN")),
    _nt("a-byte-that-does-not-decode-behind", "search", b'{"limit":NaN,"query":"\xff"}', _token_refusal(13, "NaN")),
    _nt("a-byte-order-mark-and-a-byte-that-does-not-decode", "batch/read", b'\xef\xbb\xbf{\n"inputs":[NaN,"\xff"]}', _token_refusal(14, "NaN", line=2)),
    # the token and a value real refuses for its type: whichever starts first is named
    _nt("inputs-ahead", "batch/read", '{"inputs":"x","properties":NaN}', _json_refusal(11, _not_a_list("String", "VALUE_STRING"))),
    _nt("inputs-behind", "batch/read", '{"properties":NaN,"inputs":"x"}', _token_refusal(18, "NaN")),
    _nt("an-input-ahead", "batch/read", '{"inputs":[5,NaN]}', _json_refusal(12, _no_creator("int/Int", "Number value (5)"))),
    _nt("an-input-behind", "batch/read", '{"inputs":[NaN,5]}', _token_refusal(15, "NaN")),
    _nt("an-array-input-around-it", "batch/read", '{"inputs":[[NaN]]}', _json_refusal(12, _ARRAY)),
    _nt("properties-ahead", "batch/read", '{"properties":"x","inputs":[NaN]}', _json_refusal(15, _no_creator("String", "String value ('x')"))),
    _nt("blank-properties-ahead", "batch/read", '{"properties":" ","inputs":[NaN]}', _unreadable_field("properties")),
    _nt("blank-properties-behind", "batch/read", '{"inputs":[NaN],"properties":" "}', _token_refusal(15, "NaN")),
    _nt("a-null-input-ahead", "batch/read", '{"inputs":[null],"properties":NaN}', _token_refusal(34, "NaN")),
    _nt("a-null-input-and-an-unknown-member", "batch/read", '{"inputs":[null],"bogus":NaN}', _token_refusal(29, "NaN")),
    _nt("a-null-input-and-an-id", "batch/read", '{"inputs":[null,{"id":NaN}]}', _token_refusal(26, "NaN")),
    _nt("a-null-id-ahead", "batch/read", '{"inputs":[{"id":null}],"x":NaN}', _no_id(22)),
    _nt("a-null-id-behind", "batch/read", '{"x":NaN,"inputs":[{"id":null}]}', _token_refusal(9, "NaN")),
    _nt("the-token-before-a-null-ids-input-closes", "batch/read", '{"inputs":[{"id":null,"x":NaN}]}', _token_refusal(30, "NaN")),
    _nt("an-object-id-ahead", "batch/read", '{"inputs":[{"id":{}}],"x":NaN}', _json_refusal(18, _OBJECT)),
    _nt("an-object-id-behind", "batch/read", '{"x":NaN,"inputs":[{"id":{}}]}', _token_refusal(9, "NaN")),
    _nt("an-object-id-around-it", "batch/read", '{"inputs":[{"id":{"a":NaN}}]}', _json_refusal(18, _OBJECT)),
    _nt("an-object-element-behind", "batch/read", '{"x":NaN,"inputs":[{"id":"1"}],"properties":[{}]}', _token_refusal(9, "NaN")),
    _nt("a-null-element-ahead", "batch/read", '{"inputs":[{"id":"1"}],"properties":[null],"x":NaN}', _token_refusal(51, "NaN")),
    _nt("a-missing-id-ahead", "batch/read", '{"inputs":[{}],"x":NaN}', _no_id(13)),
    _nt("a-missing-id-behind", "batch/read", '{"x":NaN,"inputs":[{}]}', _token_refusal(9, "NaN")),
    _nt("operator-ahead", "search", "{" + _AN_OPERATOR % '"BOGUS"' + ',"limit":NaN}', _enum_refusal(1, 64)),
    _nt("operator-behind", "search", '{"limit":NaN,' + _AN_OPERATOR % '"BOGUS"' + "}", _token_refusal(13, "NaN")),
    _nt("operator-ahead-in-its-filter", "search", '{"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS","value":NaN}]}]}', _enum_refusal(1, 64)),
    _nt("operator-behind-in-its-filter", "search", '{"filterGroups":[{"filters":[{"propertyName":"name","value":NaN,"operator":"BOGUS"}]}]}', _token_refusal(64, "NaN")),
    _nt("operator-ahead-of-filters", "search", '{"filterGroups":[{"filters":[{"propertyName":"name","operator":"BOGUS"}]},{"filters":Infinity}]}', _enum_refusal(1, 64)),
    _nt("blank-operator-ahead", "search", "{" + _AN_OPERATOR % '" "' + ',"limit":NaN}', _empty_operator_refusal(0, 0)),
    _nt("blank-operator-behind", "search", '{"limit":NaN,' + _AN_OPERATOR % '" "' + "}", _token_refusal(13, "NaN")),
    _nt("limit-true-ahead", "search", '{"limit":true,"query":NaN}', _json_refusal(10, _not_an_int("Boolean", "VALUE_TRUE"))),
    _nt("limit-true-behind", "search", '{"query":NaN,"limit":true}', _token_refusal(13, "NaN")),
    _nt("a-limit-array-around-it", "search", '{"limit":[NaN]}', _json_refusal(10, _not_an_int("Array", "START_ARRAY"))),
    _nt("limit-string-ahead", "search", '{"limit":"abc","x":NaN}', _unreadable_field("limit", "abc")),
    _nt("limit-string-behind", "search", '{"x":NaN,"limit":"abc"}', _token_refusal(9, "NaN")),
    _nt("limit-past-int-ahead", "search", '{"limit":2147483648,"x":NaN}', _past_int_refusal(20, "2147483648")),
    _nt("limit-201-ahead", "search", '{"limit":201,"x":NaN}', _token_refusal(21, "NaN")),
    _nt("filterGroups-string-then-nan", "search", '{"filterGroups": "x", "query": NaN}', _json_refusal(18, _not_a_list("String", "VALUE_STRING")), object_type="contacts"),
    _nt("nan-then-filterGroups-string", "search", '{"query": NaN, "filterGroups": "x"}', _token_refusal(14, "NaN"), object_type="contacts"),
    _nt("blank-string-group-then-nan", "search", '{"filterGroups": [" "], "query": NaN}', _unreadable_field("filterGroups[0]"), object_type="contacts"),
    _nt("operator-13-then-nan", "search", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": 13}]}], "x": NaN}', _unreadable_field(_OPERATOR_FIELD, "13"), object_type="contacts"),
    _nt("values-101-then-nan", "search", "{" + _GROUP_OF_101 + ', "limit": NaN}', _too_many_in_values(784), object_type="contacts"),
    _nt("nan-then-values-101", "search", '{"limit": NaN, ' + _GROUP_OF_101 + "}", _token_refusal(14, "NaN"), object_type="contacts"),
    # a null element and the token, named where `_refuse_a_search_shape` says
    _nt("null-group-then-nan", "search", '{"filterGroups": [null], "query": NaN}', _token_refusal(38, "NaN"), object_type="contacts"),
    _nt("null-filter-then-nan", "search", '{"filterGroups": [{"filters": [null]}], "query": NaN}', _json_refusal(37, "filters element"), object_type="contacts"),
    _nt("null-filter-then-nan-in-its-group", "search", '{"filterGroups": [{"filters": [null], "x": NaN}]}', _token_refusal(47, "NaN"), object_type="contacts"),
    # a sort object and the token, named where `_refuse_a_search_shape` says
    _nt("nan-sort-property", "search", '{"sorts": [{"propertyName": NaN}]}', _token_refusal(32, "NaN"), object_type="contacts"),
    _nt("nan-in-a-sort-object", "search", '{"sorts": [{"x": NaN}]}', _token_refusal(21, "NaN"), object_type="contacts"),
    _nt("sort-direction-then-nan-in-its-object", "search", '{"sorts": [{"direction": "DESC", "x": NaN}]}', _token_refusal(42, "NaN"), object_type="contacts"),
    _nt("nan-then-sort-direction-in-its-object", "search", '{"sorts": [{"x": NaN, "direction": "DESC"}]}', _token_refusal(21, "NaN"), object_type="contacts"),
    _nt("empty-sort-object-then-nan", "search", '{"sorts": [{}, NaN]}', _sort_field_refusal(), object_type="contacts"),
    _nt("empty-sort-object-then-nan-query", "search", '{"sorts": [{}], "query": NaN}', _sort_field_refusal(), object_type="contacts"),
    _nt("null-sort-then-nan", "search", '{"sorts": [null], "query": NaN}', _token_refusal(31, "NaN"), object_type="contacts"),
    # after the type and the credential
    _nt("after-an-unknown-type", "search", '{"limit":NaN}', {"status": "error", "message": "Unable to infer object type from: nosuchtype"}, object_type="nosuchtype"),
    _nt("after-the-credential", "batch/read", '{"inputs":[NaN]}', 401, authed=False),
    # inside a string the three spellings are text
    _nt("an-id", "batch/read", '{"inputs":["NaN"]}', 207),
    _nt("an-id-in-an-object", "batch/read", '{"inputs":[{"id":"-Infinity"}]}', 207),
    _nt("a-query", "search", '{"query":"Infinity"}', 200),
    _nt("a-filter-value-with-quotes", "search", _A_FILTER % '"a \\"NaN\\" b"', 200),
    _nt("after-an-empty-string", "search", '{"query":"","bogus":"NaN"}', 200),
]
# fmt: on


def test_hubspot_refuses_a_non_standard_number_token(client, admin_h):
    """`_non_standard_number`'s rule, one body per row: the status and body real answered,
    including which value it names when the body also holds one `_refuse_a_batch_read_shape`,
    `_refuse_a_search_shape`, `_refuse_an_operator` or `_refuse_too_many_in_values` refuses, and
    the status for the three spellings inside a string, which real reads as text (a 207 for
    batch/read because no company has those ids)."""
    answered, expected = {}, {}
    for row in _TOKEN_ROWS:
        route, raw, want, object_type, authed = row.values
        headers = {"Content-Type": "application/json", **(admin_h if authed else {})}
        url = f"/hubspot/crm/v3/objects/{object_type}/{route}"
        content = raw if isinstance(raw, bytes) else raw.encode()
        r = client.post(url, headers=headers, content=content)
        if isinstance(want, dict):
            answered[row.id], expected[row.id] = (r.status_code, _body(r)), (400, want)
        else:
            answered[row.id], expected[row.id] = r.status_code, want
    assert answered == expected


def _sb(id, raw, want):
    return pytest.param(raw, want, id=id)


_A_GOOD_FILTER = (
    '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": "x"}'
)
_A_BOGUS_OPERATOR = '{"filters": [{"propertyName": "email", "operator": "BOGUS"}]}'
# One filter with one member left to the row.
_WITH_PROPERTY_NAME = (
    '{"filterGroups": [{"filters": [{"propertyName": %s, "operator": "HAS_PROPERTY"}]}]}'
)
_WITH_VALUE = (
    '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": %s}]}]}'
)
_WITH_HIGH_VALUE = (
    '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "BETWEEN", "value": "a", '
    '"highValue": %s}]}]}'
)
_WITH_VALUES = (
    '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "IN", "values": %s}]}]}'
)


def _in_values(count: int, *extra: str) -> str:
    """`_WITH_VALUES` holding the values of `_in_filter(count)` and then the JSON texts `extra`,
    spaced as `json.dumps` spaces them."""
    values = [json.dumps(f"v{i}") for i in range(count)] + list(extra)
    return _WITH_VALUES % f"[{', '.join(values)}]"


_EQ_X = {"propertyName": "email", "operator": "EQ", "value": "x"}
_EQ_AVA = {"propertyName": "email", "operator": "EQ", "value": "ava@acme-health.com"}

# fmt: off
_SEARCH_BODY_ROWS = [
    _sb("filterGroups-string", '{"filterGroups": "x"}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    _sb("filterGroups-object", '{"filterGroups": {}}', _json_refusal(18, _not_a_list("Object", "START_OBJECT"))),
    _sb("filterGroups-integer", '{"filterGroups": 5}', _json_refusal(18, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("filterGroups-float", '{"filterGroups": 1.5}', _json_refusal(18, _not_a_list("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _sb("filterGroups-true", '{"filterGroups": true}', _json_refusal(18, _not_a_list("Boolean", "VALUE_TRUE"))),
    _sb("string-group", '{"filterGroups": ["x"]}', _json_refusal(19, _no_creator("String", "String value ('x')"))),
    _sb("padded-string-group", '{"filterGroups": [" x "]}', _json_refusal(19, _no_creator("String", "String value ('x')"))),
    _sb("lone-surrogate-string-group", '{"filterGroups": ["\\ud800"]}', _json_refusal(19, _no_creator("String", "String value ('\ud800')"))),
    _sb("blank-string-group", '{"filterGroups": [" "]}', _unreadable_field("filterGroups[0]")),
    _sb("integer-group", '{"filterGroups": [5]}', _json_refusal(19, _no_creator("int/Int", "Number value (5)"))),
    _sb("true-group", '{"filterGroups": [true]}', _json_refusal(19, _no_creator("boolean/Boolean", "boolean value (true)"))),
    _sb("float-group", '{"filterGroups": [1.5]}', _json_refusal(19, _no_creator("double/Double", "Number value (1.5)"))),
    _sb("array-group", '{"filterGroups": [[]]}', _json_refusal(19, _ARRAY)),
    _sb("null-group", '{"filterGroups": [null]}', _json_refusal(24, "filterGroups element")),
    _sb("filters-string", '{"filterGroups": [{"filters": "x"}]}', _json_refusal(31, _not_a_list("String", "VALUE_STRING"))),
    _sb("filters-object", '{"filterGroups": [{"filters": {}}]}', _json_refusal(31, _not_a_list("Object", "START_OBJECT"))),
    _sb("filters-integer", '{"filterGroups": [{"filters": 5}]}', _json_refusal(31, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("string-filter", '{"filterGroups": [{"filters": ["x"]}]}', _json_refusal(32, _no_creator("String", "String value ('x')"))),
    _sb("padded-string-filter", '{"filterGroups": [{"filters": [" x "]}]}', _json_refusal(32, _no_creator("String", "String value ('x')"))),
    _sb("blank-string-filter", '{"filterGroups": [{"filters": [" "]}]}', _unreadable_field("filterGroups[0].filters[0]")),
    _sb("integer-filter", '{"filterGroups": [{"filters": [5]}]}', _json_refusal(32, _no_creator("int/Int", "Number value (5)"))),
    _sb("array-filter", '{"filterGroups": [{"filters": [[]]}]}', _json_refusal(32, _ARRAY)),
    _sb("null-filter", '{"filterGroups": [{"filters": [null]}]}', _json_refusal(37, "filters element")),
    _sb("query-array", '{"query": ["x"]}', _json_refusal(11, _ARRAY)),
    _sb("query-object", '{"query": {}}', _json_refusal(11, _OBJECT)),
    # bodies with a second value real cannot read
    _sb("query-array-then-filterGroups-string", '{"query": ["x"], "filterGroups": "x"}', _json_refusal(11, _ARRAY)),
    _sb("filterGroups-string-then-query-array", '{"filterGroups": "x", "query": ["x"]}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    # a key repeated, read at each occurrence; a null element named only in its key's last list
    _sb("repeated-filterGroups-first-unreadable", '{"filterGroups": "x", "filterGroups": []}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    _sb("repeated-filterGroups-last-unreadable", '{"filterGroups": [], "filterGroups": "x"}', _json_refusal(38, _not_a_list("String", "VALUE_STRING"))),
    _sb("repeated-query-first-unreadable", '{"query": ["x"], "query": "y"}', _json_refusal(11, _ARRAY)),
    _sb("repeated-query-last-unreadable", '{"query": "y", "query": ["x"]}', _json_refusal(25, _ARRAY)),
    _sb("repeated-limit-first-unreadable", '{"limit": "abc", "limit": 5}', _unreadable_field("limit", "abc")),
    _sb("repeated-limit-last-unreadable", '{"limit": 5, "limit": "abc"}', _unreadable_field("limit", "abc")),
    _sb("repeated-filterGroups-both-read", '{"filterGroups": [], "filterGroups": []}', ("{}", False)),
    _sb("repeated-filters-first-unreadable", '{"filterGroups": [{"filters": "x", "filters": []}]}', _json_refusal(31, _not_a_list("String", "VALUE_STRING"))),
    _sb("repeated-value-array-first", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": [], "value": "x"}]}]}', _json_refusal(85, _ARRAY)),
    _sb("repeated-values-integer-first", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "IN", "values": 5, "values": ["x"]}]}]}', _json_refusal(86, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("repeated-filterGroups-null-group-first", '{"filterGroups": [null], "filterGroups": []}', ("{}", False)),
    _sb("repeated-filters-null-filter-first", '{"filterGroups": [{"filters": [null], "filters": []}]}', ("{}", False)),
    _sb("repeated-filterGroups-null-filter-first", '{"filterGroups": [{"filters": [null]}], "filterGroups": [{"filters": []}]}', _json_refusal(37, "filters element")),
    _sb("repeated-filterGroups-null-group-then-null", '{"filterGroups": [null], "filterGroups": null}', ("{}", False)),
    _sb("repeated-filters-null-filter-then-null", '{"filterGroups": [{"filters": [null], "filters": null}]}', ("{}", False)),
    _sb("repeated-sorts-integer-first", '{"sorts": 5, "sorts": []}', _json_refusal(11, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("repeated-sorts-integer-last", '{"sorts": [], "sorts": 5}', _json_refusal(24, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("repeated-sorts-integer-element-first", '{"sorts": [5], "sorts": []}', _json_refusal(12, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("repeated-sorts-bad-direction-first", '{"sorts": [{"propertyName": "email", "direction": "x"}], "sorts": []}', _sort_direction_refusal("x")),
    _sb("repeated-sorts-bad-direction-last", '{"sorts": [], "sorts": [{"propertyName": "email", "direction": "x"}]}', _sort_direction_refusal("x")),
    _sb("repeated-sorts-no-property-first", '{"sorts": [{"direction": "ASCENDING"}], "sorts": ["email"]}', _sort_field_refusal()),
    _sb("repeated-sorts-null-sort-first", '{"sorts": [null], "sorts": []}', ('{"sorts": []}', False)),
    _sb("repeated-sorts-null-sort-last", '{"sorts": [], "sorts": [null]}', _json_refusal(30, "sorts element")),
    _sb("repeated-sorts-null-sort-then-null", '{"sorts": [null], "sorts": null}', ("{}", False)),
    _sb("repeated-sorts-null-sort-then-string", '{"sorts": [null], "sorts": ["email"]}', ('{"sorts": ["email"]}', True)),
    _sb("null-sort-then-repeated-filterGroups-null-group-first", '{"sorts": [null], "filterGroups": [null], "filterGroups": []}', _json_refusal(61, "sorts element")),
    _sb("null-group-then-repeated-sorts-null-sort-first", '{"filterGroups": [null], "sorts": [null], "sorts": []}', _json_refusal(54, "filterGroups element")),
    _sb("repeated-filterGroups-null-group-first-then-null-sort", '{"filterGroups": [null], "filterGroups": [], "sorts": [null]}', _json_refusal(61, "sorts element")),
    _sb("repeated-direction-bad-first", '{"sorts": [{"propertyName": "email", "direction": "x", "direction": "ASCENDING"}]}', ('{"sorts": [{"propertyName": "email", "direction": "ASCENDING"}]}', True)),
    _sb("repeated-direction-bad-last", '{"sorts": [{"propertyName": "email", "direction": "ASCENDING", "direction": "x"}]}', _sort_direction_refusal("x")),
    _sb("null-group-then-query", '{"filterGroups": [null], "query": "x"}', _json_refusal(38, "filterGroups element")),
    _sb("null-filter-then-other-member", '{"filterGroups": [{"filters": [null], "x": []}]}', _json_refusal(46, "filters element")),
    _sb("bad-operator-then-string-group", '{"filterGroups": [' + _A_BOGUS_OPERATOR + ', "x"]}', _enum_refusal(1, 70)),
    _sb("string-group-then-bad-operator", '{"filterGroups": ["x", ' + _A_BOGUS_OPERATOR + ']}', _json_refusal(19, _no_creator("String", "String value ('x')"))),
    _sb("filter-then-string-filter", _A_GOOD_FILTER + ', "y"]}]}', _json_refusal(91, _no_creator("String", "String value ('y')"))),
    _sb("group-then-integer-group", _A_GOOD_FILTER + ']}, 5]}', _json_refusal(93, _no_creator("int/Int", "Number value (5)"))),
    _sb("after-then-filterGroups-string", '{"after": "10000", "filterGroups": "x"}', _json_refusal(36, _not_a_list("String", "VALUE_STRING"))),
    _sb("after-then-query-array", '{"after": "10000", "query": ["x"]}', _json_refusal(29, _ARRAY)),
    _sb("blank-string-group-then-bad-operator", '{"filterGroups": [" ", ' + _A_BOGUS_OPERATOR + ']}', _unreadable_field("filterGroups[0]")),
    # a list real reads, ahead of the value it cannot
    _sb("properties-then-filterGroups-string", '{"properties": ["email"], "filterGroups": "x"}', _json_refusal(43, _not_a_list("String", "VALUE_STRING"))),
    _sb("sorts-string-then-filterGroups-string", '{"sorts": ["email"], "filterGroups": "x"}', _json_refusal(38, _not_a_list("String", "VALUE_STRING"))),
    _sb("two-sorts-then-filterGroups-string", '{"sorts": ["email", "lastname"], "filterGroups": "x"}', _json_refusal(50, _not_a_list("String", "VALUE_STRING"))),
    # sorts real refuses: not a list, an unreadable element, no propertyName, or a bad direction
    _sb("sorts-string", '{"sorts": "email"}', _json_refusal(11, _not_a_list("String", "VALUE_STRING"))),
    _sb("sorts-integer", '{"sorts": [5]}', _json_refusal(12, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("sorts-boolean", '{"sorts": [true]}', _json_refusal(12, _mismatched("Boolean", "VALUE_TRUE"))),
    _sb("sorts-array", '{"sorts": [[]]}', _json_refusal(12, _ARRAY)),
    _sb("sorts-null", '{"sorts": [null]}', _json_refusal(17, "sorts element")),
    _sb("sorts-null-null", '{"sorts": [null, null]}', _json_refusal(23, "sorts element")),
    _sb("sorts-null-then-string", '{"sorts": [null, "email"]}', _json_refusal(26, "sorts element")),
    _sb("sorts-two-integers", '{"sorts": [5, 6]}', _json_refusal(12, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("sorts-integer-then-strings", '{"sorts": [5, "email", "lastname"]}', _json_refusal(12, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("sorts-strings-then-integer", '{"sorts": ["email", "lastname", 5]}', _json_refusal(33, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("sorts-empty-object", '{"sorts": [{}]}', _sort_field_refusal()),
    _sb("sorts-two-empty-objects", '{"sorts": [{}, {}]}', _sort_field_refusal()),
    _sb("sorts-object-integer-property", '{"sorts": [{"propertyName": 5}]}', _sort_field_refusal()),
    _sb("sorts-direction-descending", '{"sorts": [{"propertyName": "email", "direction": "descending"}]}', _sort_direction_refusal("descending")),
    _sb("sorts-direction-desc", '{"sorts": [{"propertyName": "email", "direction": "DESC"}]}', _sort_direction_refusal("DESC")),
    _sb("sorts-direction-desc-no-property", '{"sorts": [{"direction": "DESC"}]}', _sort_direction_refusal("DESC")),
    _sb("sorts-direction-up", '{"sorts": [{"propertyName": "email", "direction": "UP"}]}', _sort_direction_refusal("UP")),
    _sb("sorts-direction-empty", '{"sorts": [{"propertyName": "email", "direction": ""}]}', _sort_direction_refusal("")),
    _sb("sorts-direction-leading-space", '{"sorts": [{"propertyName": "email", "direction": " DESCENDING"}]}', _sort_direction_refusal(" DESCENDING")),
    _sb("sorts-direction-lone-surrogate", '{"sorts": [{"propertyName": "email", "direction": "\\ud800"}]}', _sort_direction_refusal("\ud800")),
    _sb("sorts-object-array-property", '{"sorts": [{"propertyName": []}]}', _sort_field_refusal()),
    _sb("sorts-object-null-property", '{"sorts": [{"propertyName": null}]}', _sort_field_refusal()),
    _sb("sorts-object-integer-property-then-direction-desc", '{"sorts": [{"propertyName": 5, "direction": "DESC"}]}', _sort_direction_refusal("DESC")),
    _sb("sorts-strings-then-empty-object", '{"sorts": ["email", "lastname", {}]}', _sort_field_refusal()),
    # ordering of sorts against other body refusals
    _sb("sorts-integer-then-filterGroups-string", '{"sorts": [5], "filterGroups": "x"}', _json_refusal(12, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("filterGroups-string-then-sorts-integer", '{"filterGroups": "x", "sorts": [5]}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    _sb("sorts-empty-object-then-filterGroups-string", '{"sorts": [{}], "filterGroups": "x"}', _sort_field_refusal()),
    _sb("filterGroups-string-then-sorts-empty-object", '{"filterGroups": "x", "sorts": [{}]}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    _sb("sorts-direction-desc-then-filterGroups-string", '{"sorts": [{"direction": "DESC"}], "filterGroups": "x"}', _sort_direction_refusal("DESC")),
    _sb("filterGroups-string-then-sorts-direction-desc", '{"filterGroups": "x", "sorts": [{"direction": "DESC"}]}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    # more than one sort, counted once per property and direction
    _sb("two-sorts", '{"sorts": ["email", "-email"]}', _too_many_sorts(2)),
    _sb("two-sorts-repeated", '{"sorts": ["lastname", "lastname", "lastname", "email", "email"]}', _too_many_sorts(2)),
    _sb("three-sorts", '{"sorts": ["email", "lastname", "firstname"]}', _too_many_sorts(3)),
    _sb("two-sorts-then-after", '{"sorts": ["email", "lastname"], "after": "10000"}', _too_many_sorts(2)),
    _sb("limit-201-and-after-10000", '{"after": "10000", "limit": 201}', _limit_range(201)),
    _sb("after-10001", '{"after": "10001"}', _past_the_results(10001)),
    # several refusals of one body
    _sb("two-sorts-and-limit-1000", '{"sorts": ["email", "lastname"], "limit": 1000}', _several_refusals(_limit_range(1000), _too_many_sorts(2))),
    _sb("after-10001-and-two-sorts", '{"after": "10001", "sorts": ["email", "lastname"]}', _several_refusals(_past_the_results(10001), _too_many_sorts(2))),
    _sb("after-10001-and-limit-201", '{"after": "10001", "limit": 201}', _several_refusals(_limit_range(201), _past_the_results(10001))),
    _sb("after-10001-limit-201-and-two-sorts", '{"after": "10001", "limit": 201, "sorts": ["email", "lastname"]}', _several_refusals(_limit_range(201), _past_the_results(10001), _too_many_sorts(2))),
    # bodies with a null element, named where `_refuse_a_search_shape` says
    _sb("null-group-then-string-group", '{"filterGroups": [null, "x"]}', _json_refusal(25, _no_creator("String", "String value ('x')"))),
    _sb("null-group-then-query-array", '{"filterGroups": [null], "query": ["x"]}', _json_refusal(35, _ARRAY)),
    _sb("null-filter-then-string-group", '{"filterGroups": [{"filters": [null]}, "x"]}', _json_refusal(37, "filters element")),
    _sb("null-filter-then-query-array", '{"filterGroups": [{"filters": [null]}], "query": ["x"]}', _json_refusal(37, "filters element")),
    _sb("null-filter-then-null-group", '{"filterGroups": [{"filters": [null]}, null]}', _json_refusal(37, "filters element")),
    _sb("null-group-then-null-filter", '{"filterGroups": [null, {"filters": [null]}]}', _json_refusal(43, "filters element")),
    _sb("null-group-then-bad-operator", '{"filterGroups": [null, ' + _A_BOGUS_OPERATOR + ']}', _enum_refusal(1, 76)),
    _sb("null-filter-then-bad-operator", '{"filterGroups": [{"filters": [null, {"propertyName": "email", "operator": "BOGUS"}]}]}', _enum_refusal(1, 76)),
    _sb("null-sort-then-integer-sort", '{"sorts": [null, 5]}', _json_refusal(18, _mismatched("Integer", "VALUE_NUMBER_INT"))),
    _sb("null-sort-then-empty-object", '{"sorts": [null, {}]}', _sort_field_refusal()),
    _sb("null-sort-then-query-array", '{"sorts": [null], "query": ["x"]}', _json_refusal(28, _ARRAY)),
    _sb("null-sort-then-filterGroups-string", '{"sorts": [null], "filterGroups": "x"}', _json_refusal(35, _not_a_list("String", "VALUE_STRING"))),
    _sb("null-sort-then-null-filter", '{"sorts": [null], "filterGroups": [{"filters": [null]}]}', _json_refusal(54, "filters element")),
    _sb("null-sort-then-null-group", '{"sorts": [null], "filterGroups": [null]}', _json_refusal(41, "filterGroups element")),
    _sb("null-group-then-null-sort", '{"filterGroups": [null], "sorts": [null]}', _json_refusal(41, "filterGroups element")),
    # filter members
    _sb("propertyName-empty-array", _WITH_PROPERTY_NAME % "[]", _json_refusal(49, _ARRAY)),
    _sb("propertyName-array", _WITH_PROPERTY_NAME % '["email"]', _json_refusal(49, _ARRAY)),
    _sb("propertyName-object", _WITH_PROPERTY_NAME % "{}", _json_refusal(49, _OBJECT)),
    _sb("value-empty-array", _WITH_VALUE % "[]", _json_refusal(85, _ARRAY)),
    _sb("value-array", _WITH_VALUE % '["x"]', _json_refusal(85, _ARRAY)),
    _sb("value-object", _WITH_VALUE % "{}", _json_refusal(85, _OBJECT)),
    _sb("highValue-empty-array", _WITH_HIGH_VALUE % "[]", _json_refusal(108, _ARRAY)),
    _sb("highValue-object", _WITH_HIGH_VALUE % "{}", _json_refusal(108, _OBJECT)),
    _sb("values-string", _WITH_VALUES % '"x"', _json_refusal(86, _no_creator("String", "String value ('x')"))),
    _sb("values-padded-string", _WITH_VALUES % '" x "', _json_refusal(86, _no_creator("String", "String value ('x')"))),
    _sb("values-blank-string", _WITH_VALUES % '" "', _unreadable_field("filterGroups[0].filters[0].values")),
    _sb("values-empty-string", _WITH_VALUES % '""', _unreadable_field("filterGroups[0].filters[0].values")),
    _sb("values-object", _WITH_VALUES % "{}", _json_refusal(86, _not_a_list("Object", "START_OBJECT"))),
    _sb("values-integer", _WITH_VALUES % "5", _json_refusal(86, _not_a_list("Integer", "VALUE_NUMBER_INT"))),
    _sb("values-float", _WITH_VALUES % "1.5", _json_refusal(86, _not_a_list("Floating-point", "VALUE_NUMBER_FLOAT"))),
    _sb("values-true", _WITH_VALUES % "true", _json_refusal(86, _not_a_list("Boolean", "VALUE_TRUE"))),
    _sb("values-array-element", _WITH_VALUES % "[[]]", _json_refusal(87, _ARRAY)),
    _sb("values-object-element", _WITH_VALUES % "[{}]", _json_refusal(87, _OBJECT)),
    _sb("values-string-then-array-element", _WITH_VALUES % '["x", ["y"]]', _json_refusal(92, _ARRAY)),
    # an `IN` or `NOT_IN` of more than 100 distinct values, named at its filter's closing brace
    _sb("values-101", _in_values(101), _too_many_in_values(784)),
    _sb("values-994", _in_values(994), _too_many_in_values(7928, 994)),
    _sb("not-in-values-101", json.dumps({"filterGroups": [{"filters": [_in_filter(101, "NOT_IN")]}]}), _too_many_in_values(788)),
    _sb("values-101-and-a-repeat", _in_values(101, '"v0"'), _too_many_in_values(790)),
    _sb("values-100-and-another-case", _in_values(100, '"V0"'), _too_many_in_values(782)),
    _sb("values-100-and-a-space-before", _in_values(100, '" v0"'), _too_many_in_values(783)),
    _sb("values-100-and-empty", _in_values(100, '""'), _too_many_in_values(780)),
    _sb("values-100-and-null", _in_values(100, "null"), _too_many_in_values(782)),
    _sb("values-100-and-true", _in_values(100, "true"), _too_many_in_values(782)),
    _sb("values-99-and-null-as-text-and-null", _in_values(99, '"null"', "null"), _too_many_in_values(783)),
    _sb("values-99-and-1-as-text-and-1.0", _in_values(99, '"1"', "1.0"), _too_many_in_values(779)),
    _sb("values-99-and-10-as-text-and-1e1", _in_values(99, '"10"', "1e1"), _too_many_in_values(780)),
    _sb("texts-1-to-100-and-101", _WITH_VALUES % json.dumps([str(i) for i in range(1, 101)] + [101]), _too_many_in_values(683)),
    _sb("values-101-in-second-group", json.dumps({"filterGroups": [{"filters": [_EQ_X]}, {"filters": [_EQ_X, _in_filter(101)]}]}), _too_many_in_values(917)),
    _sb("values-101-then-values-102", json.dumps({"filterGroups": [{"filters": [_in_filter(101), _in_filter(102)]}]}), _too_many_in_values(784)),
    _sb("values-101-then-bad-operator", json.dumps({"filterGroups": [{"filters": [_in_filter(101), {**_EQ_X, "operator": "XX"}]}]}), _too_many_in_values(784)),
    _sb("bad-operator-then-values-101", json.dumps({"filterGroups": [{"filters": [{**_EQ_X, "operator": "XX"}, _in_filter(101)]}]}), _enum_refusal(1, 70)),
    _sb("values-101-then-query-array", "{" + _GROUP_OF_101 + ', "query": ["x"]}', _too_many_in_values(784)),
    _sb("query-array-then-values-101", '{"query": ["x"], ' + _GROUP_OF_101 + "}", _json_refusal(11, _ARRAY)),
    _sb("limit-201-then-values-101", '{"limit": 201, ' + _GROUP_OF_101 + "}", _too_many_in_values(798)),
    _sb("values-101-then-limit-201", "{" + _GROUP_OF_101 + ', "limit": 201}', _too_many_in_values(784)),
    _sb("after-then-values-101", '{"after": "10000", ' + _GROUP_OF_101 + "}", _too_many_in_values(802)),
    _sb("two-sorts-then-values-101", '{"sorts": ["email", "lastname"], ' + _GROUP_OF_101 + "}", _too_many_in_values(816)),
    _sb("repeated-values-1-then-101", _WITH_VALUES % ('["x"], "values": ' + json.dumps(_in_filter(101)["values"])), _too_many_in_values(801)),
    # bodies with a second member or value real cannot read
    _sb("value-array-then-bad-operator", '{"filterGroups": [{"filters": [{"propertyName": "email", "value": [], "operator": "BOGUS"}]}]}', _json_refusal(67, _ARRAY)),
    _sb("bad-operator-then-value-array", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "BOGUS", "value": []}]}]}', _enum_refusal(1, 70)),
    # a `limit` real cannot read as a Java `int`, or reads outside [0..200]
    _sb("limit-true", '{"limit": true}', _json_refusal(11, _not_an_int("Boolean", "VALUE_TRUE"))),
    _sb("limit-true-on-line-2", '{\n  "limit": true\n}', _json_refusal(12, _not_an_int("Boolean", "VALUE_TRUE"), line=2)),
    _sb("limit-array", '{"limit":[]}', _json_refusal(10, _not_an_int("Array", "START_ARRAY"))),
    _sb("limit-object", '{"limit": {"a": 1}}', _json_refusal(11, _not_an_int("Object", "START_OBJECT"))),
    _sb("limit-string", '{"limit": "abc"}', _unreadable_field("limit", "abc")),
    _sb("limit-padded-string", '{"limit": " abc "}', _unreadable_field("limit", "abc")),
    _sb("limit-string-float", '{"limit": "1.5"}', _unreadable_field("limit", "1.5")),
    _sb("limit-string-exponent", '{"limit": "1e2"}', _unreadable_field("limit", "1e2")),
    _sb("limit-string-sign", '{"limit": "+"}', _unreadable_field("limit", "+")),
    _sb("limit-string-past-int", '{"limit": "2147483648"}', _unreadable_field("limit", "2147483648")),
    _sb("limit-past-int", '{"limit": 2147483648}', _past_int_refusal(21, "2147483648")),
    _sb("limit-below-int", '{"limit": -2147483649}', _past_int_refusal(22, "-2147483649")),
    _sb("limit-exponent-past-int", '{"limit": 1e10}', _past_int_refusal(15, "1e10")),
    _sb("limit-float-past-int", '{"limit": 2147483648.5}', _past_int_refusal(23, "2147483648.5")),
    _sb("limit-201", '{"limit": 201}', _limit_range(201)),
    _sb("limit-minus-1", '{"limit": -1}', _limit_range(-1)),
    _sb("limit-string-201", '{"limit": "201"}', _limit_range(201)),
    _sb("limit-string-0201", '{"limit": "0201"}', _limit_range(201)),
    _sb("limit-float-201.0", '{"limit": 201.0}', _limit_range(201)),
    _sb("limit-float-300.5", '{"limit": 300.5}', _limit_range(300)),
    _sb("limit-float-minus-1.5", '{"limit": -1.5}', _limit_range(-1)),
    _sb("limit-string-then-query-array", '{"limit": "abc", "query": ["x"]}', _unreadable_field("limit", "abc")),
    _sb("query-array-then-limit-string", '{"query": ["x"], "limit": "abc"}', _json_refusal(11, _ARRAY)),
    _sb("limit-true-then-query-array", '{"limit": true, "query": ["x"]}', _json_refusal(11, _not_an_int("Boolean", "VALUE_TRUE"))),
    _sb("query-array-then-limit-true", '{"query": ["x"], "limit": true}', _json_refusal(11, _ARRAY)),
    _sb("limit-past-int-then-query-array", '{"limit": 2147483648, "query": ["x"]}', _past_int_refusal(21, "2147483648")),
    _sb("filterGroups-string-then-limit-string", '{"filterGroups": "x", "limit": "abc"}', _json_refusal(18, _not_a_list("String", "VALUE_STRING"))),
    _sb("limit-201-then-filterGroups-string", '{"limit": 201, "filterGroups": "x"}', _json_refusal(32, _not_a_list("String", "VALUE_STRING"))),
    _sb("limit-201-then-query-array", '{"limit": 201, "query": ["x"]}', _json_refusal(25, _ARRAY)),
    _sb("limit-float-then-query-array", '{"limit": 1.5, "query": ["x"]}', _json_refusal(25, _ARRAY)),
    # bodies real reads: (body answering the same page, is that page narrower than `{}`'s)
    _sb("query-integer", '{"query": 5}', ('{"query": "5"}', True)),
    _sb("query-float", '{"query": 1.5}', ('{"query": "1.5"}', True)),
    _sb("query-true", '{"query": true}', ('{"query": "true"}', True)),
    _sb("query-zero", '{"query": 0}', ('{"query": "0"}', True)),
    _sb("query-false", '{"query": false}', ('{"query": "false"}', True)),
    _sb("query-float-1.50", '{"query": 1.50}', ('{"query": "1.50"}', True)),
    _sb("filterGroups-null", '{"filterGroups": null}', ("{}", False)),
    _sb("filterGroups-empty", '{"filterGroups": []}', ("{}", False)),
    _sb("query-null", '{"query": null}', ("{}", False)),
    _sb("group-without-filters", '{"filterGroups": [{}]}', ("{}", False)),
    _sb("filters-null", '{"filterGroups": [{"filters": null}]}', ("{}", False)),
    # real refuses a number `propertyName` with the 400 it gives its text, a property the portal
    # does not have, which this router does not send
    _sb("propertyName-integer", _WITH_PROPERTY_NAME % "5", (_WITH_PROPERTY_NAME % '"5"', True)),
    _sb("propertyName-float", _WITH_PROPERTY_NAME % "1.5", (_WITH_PROPERTY_NAME % '"1.5"', True)),
    _sb("value-integer", _WITH_VALUE % "5", (_WITH_VALUE % '"5"', True)),
    _sb("value-float", _WITH_VALUE % "1.5", (_WITH_VALUE % '"1.5"', True)),
    _sb("value-true", _WITH_VALUE % "true", (_WITH_VALUE % '"true"', True)),
    _sb("highValue-integer", _WITH_HIGH_VALUE % "5", (_WITH_HIGH_VALUE % '"5"', True)),
    _sb("highValue-true", _WITH_HIGH_VALUE % "true", (_WITH_HIGH_VALUE % '"true"', False)),
    _sb("values-integer-element", _WITH_VALUES % "[5]", (_WITH_VALUES % '["5"]', True)),
    _sb("values-float-element", _WITH_VALUES % "[1.5]", (_WITH_VALUES % '["1.5"]', True)),
    _sb("values-true-element", _WITH_VALUES % "[true]", (_WITH_VALUES % '["true"]', True)),
    _sb("values-float-element-1.50", '{"filterGroups": [{"filters": [{"propertyName": "firstname", "operator": "IN", "values": [1.50]}]}]}', ('{"filterGroups": [{"filters": [{"propertyName": "firstname", "operator": "IN", "values": ["1.50"]}]}]}', True)),
    # at most 100 distinct values, each counted by the text `_scalars_as_text` reads it as
    _sb("values-100", _in_values(100), (_in_values(1), True)),
    _sb("values-100-and-a-repeat", _in_values(100, '"v0"'), (_in_values(1), True)),
    _sb("values-100-and-an-escaped-repeat", _in_values(100, '"\\u00760"'), (_in_values(1), True)),
    _sb("not-in-values-100", json.dumps({"filterGroups": [{"filters": [_in_filter(100, "NOT_IN")]}]}), ("{}", False)),
    _sb("texts-1-to-100-and-1", _WITH_VALUES % json.dumps([str(i) for i in range(1, 101)] + [1]), (_WITH_VALUES % '["1"]', True)),
    _sb("values-99-and-true-as-text-and-true", _in_values(99, '"true"', "true"), (_in_values(1), True)),
    _sb("values-99-and-1.0-as-text-and-1.0", _in_values(99, '"1.0"', "1.0"), (_in_values(1), True)),
    _sb("values-99-and-1e1-as-text-and-1e1", _in_values(99, '"1e1"', "1e1"), (_in_values(1), True)),
    _sb("values-994-copies", _WITH_VALUES % json.dumps(["ava@acme-health.com"] * 994), (_WITH_VALUES % '["ava@acme-health.com"]', True)),
    _sb("filters-993", json.dumps({"filterGroups": [{"filters": [_EQ_AVA] * 993}]}), (json.dumps({"filterGroups": [{"filters": [_EQ_AVA]}]}), True)),
    _sb("repeated-values-101-then-1", _WITH_VALUES % (json.dumps(_in_filter(101)["values"]) + ', "values": ["x"]'), (_WITH_VALUES % '["x"]', True)),
    _sb("values-null", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "HAS_PROPERTY", "values": null}]}]}', (_WITH_PROPERTY_NAME % '"email"', False)),
    _sb("member-not-read", '{"filterGroups": [{"filters": [{"propertyName": "email", "operator": "HAS_PROPERTY", "x": []}]}]}', (_WITH_PROPERTY_NAME % '"email"', False)),
    _sb("limit-null", '{"limit": null}', ('{"limit": 0}', True)),
    _sb("limit-empty-string", '{"limit": ""}', ('{"limit": 0}', True)),
    _sb("limit-blank-string", '{"limit": "  "}', ('{"limit": 0}', True)),
    _sb("limit-string-null", '{"limit": "null"}', ('{"limit": 0}', True)),
    _sb("limit-string-minus-0", '{"limit": "-0"}', ('{"limit": 0}', True)),
    _sb("limit-float-minus-0.5", '{"limit": -0.5}', ('{"limit": 0}', True)),
    _sb("limit-float-1.5", '{"limit": 1.5}', ('{"limit": 1}', True)),
    _sb("limit-string-1", '{"limit": "1"}', ('{"limit": 1}', True)),
    _sb("limit-padded-string-1", '{"limit": " 1 "}', ('{"limit": 1}', True)),
    _sb("limit-tab-string-1", '{"limit": "\\t1"}', ('{"limit": 1}', True)),
    _sb("limit-plus-string-1", '{"limit": "+1"}', ('{"limit": 1}', True)),
    _sb("limit-zero-padded-string-1", '{"limit": "01"}', ('{"limit": 1}', True)),
    _sb("limit-arabic-indic-string-1", '{"limit": "\\u0661"}', ('{"limit": 1}', True)),
    _sb("limit-fullwidth-string-1", '{"limit": "\\uff11"}', ('{"limit": 1}', True)),
    _sb("limit-string-5", '{"limit": "5"}', ('{"limit": 5}', False)),
]
# fmt: on

# The contacts `_SEARCH_BODY_ROWS` are answered over. Bo's texts hold `1.5`, `1.50` and `true`, so
# `1.50` read as `1.5`, or `true` and `false` read as each other, answers another page.
_SEARCH_BODY_CONTACTS = [
    {
        "source_type": "hubspot",
        "doc_id": "hs-c-ava",
        "object_type": "contacts",
        "title": "Ava Stone",
        "content": "VP Platform.",
        "properties": {"email": "ava@acme-health.com"},
    },
    {
        "source_type": "hubspot",
        "doc_id": "hs-c-bo",
        "object_type": "contacts",
        "title": "Bo Lin",
        "content": "Rated 1.5, opted in: true.",
        "properties": {"email": "bo@lin.example", "firstname": "1.50"},
    },
]


def test_hubspot_search_refuses_a_body_real_cannot_read(tmp_path):
    """One body per row: for a body real refuses, the status and body it answered, including which
    value it names when a second cannot be read (`_refuse_a_search_shape`) or a filter names more
    than 100 distinct values (`_refuse_too_many_in_values`); for a body it reads, a body that
    answers the same page, such as one with a number or boolean as its text (`_scalars_as_text`),
    and whether that page is narrower than `{}`'s."""
    from tests._helpers import client_for

    s = tiny_corpus(tmp_path, _SEARCH_BODY_CONTACTS)
    headers = {"Authorization": f"Bearer {s.admin_token}", "Content-Type": "application/json"}
    url = "/hubspot/crm/v3/objects/contacts/search"
    answered, expected = {}, {}
    with client_for(s) as client:
        everything = client.post(url, headers=headers, content=b"{}").json()["results"]
        for row in _SEARCH_BODY_ROWS:
            raw, want = row.values
            r = client.post(url, headers=headers, content=raw.encode())
            if isinstance(want, dict):
                answered[row.id], expected[row.id] = (r.status_code, _body(r)), (400, want)
            else:
                page = client.post(url, headers=headers, content=want[0].encode()).json()
                control = page["results"]
                answered[row.id] = (r.status_code, r.json()["results"], control != everything)
                expected[row.id] = (200, control, want[1])
    assert answered == expected


@pytest.mark.parametrize(
    "inputs, caller, status",
    [
        (["{a}"], None, 200),
        (["{a}", {"id": "{b}"}], None, 200),
        (["111111111111"], None, 207),
        ([" {a} "], None, 207),
        ([""], None, 207),
        (["{secret}"], "ava@acme.com", 207),
        (["{secret}"], "hana@acme.com", 200),
    ],
    ids=[
        "alone",
        "beside-an-object",
        "missing",
        "padded",
        "empty",
        "a-record-the-caller-cannot-read",
        "a-record-the-caller-can-read",
    ],
)
def test_hubspot_batch_read_reads_a_bare_id_string_as_that_id(
    client, admin_h, tokens_yaml, inputs, caller, status
):
    """`batch_read`'s reading of a bare string in `inputs`: each row's answer, status and body,
    against the answer to the same ids sent as objects by the same caller (the admin where
    `caller` is None). `{secret}` is the company only hana may read, so ava's bare string gets
    the not-found error a missing id gets and hana's gets the record."""
    listed = client.get(
        "/hubspot/crm/v3/objects/companies", headers=admin_h, params={"limit": 2}
    ).json()["results"]
    secret = next(
        r["id"]
        for r in crawl_hubspot(client, admin_h, "companies")
        if r["properties"].get("name") == "Stealth Health Co"
    )
    ids = {"a": listed[0]["id"], "b": listed[1]["id"], "secret": secret}
    users = {u["email"]: u["token"] for u in tokens_yaml["users"]}
    headers = {"Authorization": f"Bearer {users[caller]}"} if caller else admin_h
    bare = [
        x.format(**ids) if isinstance(x, str) else {"id": x["id"].format(**ids)} for x in inputs
    ]
    url = "/hubspot/crm/v3/objects/companies/batch/read"
    r = client.post(url, headers=headers, json={"inputs": bare})
    as_objects = [{"id": x} if isinstance(x, str) else x for x in bare]
    control = client.post(url, headers=headers, json={"inputs": as_objects})
    assert control.status_code == status
    assert (r.status_code, _batch_body(r)) == (status, _batch_body(control))


# --- HubSpot ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def hubspot_conn(tmp_path_factory):
    """A read-only connection to two companies, one archived, and a contact associated with the
    live one."""
    s = tiny_corpus(
        tmp_path_factory.mktemp("hubspot_conn"),
        [
            {
                "source_type": "hubspot",
                "doc_id": "hf-co",
                "object_type": "companies",
                "title": "Acme Health",
                "content": "Mid-market provider.",
                "author_email": "rep@acme.com",
                "visibility": "public",
                "created": "2026-01-05T00:00:00Z",
                "updated": "2026-03-10T00:00:00Z",
                "properties": {"name": "Acme Health", "domain": "acme-health.com"},
            },
            {
                "source_type": "hubspot",
                "doc_id": "hf-ct",
                "object_type": "contacts",
                "title": "Ava",
                "content": "VP Platform.",
                "author_email": "rep@acme.com",
                "visibility": "public",
                "properties": {"firstname": "Ava"},
                "associations": [{"to": "hf-co", "label": "Primary"}],
            },
            {
                "source_type": "hubspot",
                "doc_id": "hf-arch",
                "object_type": "companies",
                "title": "Defunct",
                "content": "Churned.",
                "author_email": "rep@acme.com",
                "visibility": "public",
                "archived": True,
                "properties": {"name": "Defunct"},
            },
        ],
    )
    conn = store.connect_ro(s.db_path)
    yield conn
    conn.close()


def test_hubspot_record_shape(hubspot_conn):
    from backlot.routers.hubspot import _record

    conn = hubspot_conn
    row = store.get_document(conn, "hubspot", served_id("hubspot", "hf-co"))
    obj = _record(row)
    # a CRM record is {id, properties, createdAt, updatedAt, archived} — ids are numeric strings and
    # the timestamps are ISO 8601 with milliseconds, as the vendor emits them. `id` must be the
    # row's own STORED served_id, not a re-hash of a seed: hubspot's id space is probed on a
    # collision, so a re-hash can disagree with the value this row was actually assigned --
    # equality with `synth.hubspot_record_id(row["doc_id"])` only holds here because this fixture
    # has no collision, which is exactly why that comparison is the wrong one to assert.
    assert obj["id"] == row["id"]
    assert obj["id"].isdigit()
    assert obj["properties"]["domain"] == "acme-health.com"
    assert obj["createdAt"] == "2026-01-05T00:00:00.000Z"
    assert obj["updatedAt"] == "2026-03-10T00:00:00.000Z"
    assert obj["archived"] is False
    assert (
        _record(store.get_document(conn, "hubspot", served_id("hubspot", "hf-arch")))["archived"]
        is True
    )


def test_hubspot_properties_projection(hubspot_conn):
    from backlot.routers.hubspot import _record

    conn = hubspot_conn
    row = store.get_document(conn, "hubspot", served_id("hubspot", "hf-co"))
    assert set(_record(row, ["name"])["properties"]) == {"name"}
    assert set(_record(row)["properties"]) == {"name", "domain"}  # no projection -> all


def test_hubspot_association_shape(hubspot_conn):
    conn = hubspot_conn
    rows = store.hubspot_associations(conn, served_id("hubspot", "hf-ct"), "companies")
    assert [r["to_id"] for r in rows] == [served_id("hubspot", "hf-co")]
    # the v4 payload is {toObjectId, associationTypes:[{category, typeId, label}]} -- toObjectId
    # reads the target's own STORED served_id (joined in by store.hubspot_associations), not a
    # re-hash of its doc_id: hubspot's id space is probed on a collision, so a re-hash can
    # disagree with the value the target row was actually assigned.
    assert (
        rows[0]["to_id"] == store.get_document(conn, "hubspot", served_id("hubspot", "hf-co"))["id"]
    )
    assert rows[0]["assoc_category"] == "HUBSPOT_DEFINED"
    assert rows[0]["label"] == "Primary"
    # the reverse direction exists and carries its own type id, as real HubSpot does
    back = store.hubspot_associations(conn, served_id("hubspot", "hf-co"), "contacts")
    assert [r["to_id"] for r in back] == [served_id("hubspot", "hf-ct")]
    assert back[0]["assoc_type_id"] != rows[0]["assoc_type_id"]


def test_hubspot_reads_carry_the_associations_member_when_asked(client, admin_h):
    """A record read and a listing read asked for `associations` carry the member the measurements
    `_association_member` records: one key per asked type the record has a link of, `results`
    holding `{id, type}` with the id a string and the type named `<from>_to_<to>`, a second
    `_unlabeled` entry for the same link on the contact-company pair in both directions, and no
    member at all on a record with no link to the asked types. The note's link answers one entry,
    as contact-deal did, as `_ASSOCIATION_TWIN_PAIRS` records."""
    contacts = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    linked = next(
        x
        for x in contacts
        if client.get(
            f"/hubspot/crm/v4/objects/contacts/{x['id']}/associations/companies", headers=admin_h
        ).json()["results"]
    )
    (company,) = client.get(
        f"/hubspot/crm/v4/objects/contacts/{linked['id']}/associations/companies",
        headers=admin_h,
    ).json()["results"]
    acme = str(company["toObjectId"])
    (note,) = client.get(
        f"/hubspot/crm/v4/objects/companies/{acme}/associations/notes", headers=admin_h
    ).json()["results"]

    # The record read, the reproduction's first request.
    by_id = client.get(
        f"/hubspot/crm/v3/objects/contacts/{linked['id']}",
        headers=admin_h,
        params={"associations": "companies"},
    ).json()
    assert by_id["associations"] == {
        "companies": {
            "results": [
                {"id": acme, "type": "contact_to_company"},
                {"id": acme, "type": "contact_to_company_unlabeled"},
            ]
        }
    }

    # The contacts listing carries the same member on the linked record; the corpus's one other
    # unlinked contact would carry none, as real's unlinked records did.
    listing = client.get(
        "/hubspot/crm/v3/objects/contacts",
        headers=admin_h,
        params={"associations": "companies", "limit": 100},
    ).json()["results"]
    assert [r.get("associations") for r in listing] == [by_id["associations"]]

    # The companies listing: Acme carries one key per asked type it links to — the reverse
    # direction with its `_unlabeled` twin, and the note's link as one entry — while Borealis,
    # linked to nothing, carries no member.
    companies = client.get(
        "/hubspot/crm/v3/objects/companies",
        headers=admin_h,
        params={"associations": "contacts,notes", "limit": 100},
    ).json()["results"]
    by_name = {r["properties"].get("name"): r for r in companies}
    assert by_name["Acme Health"]["associations"] == {
        "contacts": {
            "results": [
                {"id": linked["id"], "type": "company_to_contact"},
                {"id": linked["id"], "type": "company_to_contact_unlabeled"},
            ]
        },
        "notes": {"results": [{"id": str(note["toObjectId"]), "type": "company_to_note"}]},
    }
    assert "associations" not in by_name["Borealis Clinics"]


def test_hubspot_associations_parameter_answers_under_the_canonical_key(client, admin_h):
    """The member's key is the asked type's canonical name, by the measurements
    `_asked_associations` records: `company`, `0-2` and `COMPANIES` each answered under the key
    `companies` as `companies` does, a repeated parameter and a trailing comma (`companies,`) as
    well, and a type the record has no link of adds no key. The keys of the member did not
    follow the order asked; a client reads them by name, so the order is not asserted."""
    contacts = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 100}
    ).json()["results"]
    (contact,) = contacts
    # The member the plain spelling serves, read once; every other spelling answers it exactly.
    plain = client.get(
        f"/hubspot/crm/v3/objects/contacts/{contact['id']}",
        headers=admin_h,
        params={"associations": "companies"},
    ).json()["associations"]
    assert plain == {
        "companies": {
            "results": [
                {"id": plain["companies"]["results"][0]["id"], "type": "contact_to_company"},
                {
                    "id": plain["companies"]["results"][0]["id"],
                    "type": "contact_to_company_unlabeled",
                },
            ]
        }
    }
    asked = plain["companies"]["results"][0]["id"]
    for spelling in (
        "company",
        "0-2",
        "COMPANIES",
        "companies,",
        "deals,companies",  # a type with no link adds no key
    ):
        body = client.get(
            f"/hubspot/crm/v3/objects/contacts/{contact['id']}",
            headers=admin_h,
            params={"associations": spelling},
        ).json()
        assert body["associations"] == {
            "companies": {
                "results": [
                    {"id": asked, "type": "contact_to_company"},
                    {"id": asked, "type": "contact_to_company_unlabeled"},
                ]
            }
        }, spelling
    # A repeated parameter answers as one ask does.
    body = client.get(
        f"/hubspot/crm/v3/objects/contacts/{contact['id']}",
        headers=admin_h,
        params=[("associations", "companies"), ("associations", "companies")],
    ).json()
    assert body["associations"] == plain


def test_hubspot_associations_member_serves_only_links_the_caller_may_follow(tmp_path):
    """The member is target-side ACL-scoped, as the v4 associations read is: a link whose target
    the caller cannot see is left out of the member rather than naming a record the same token's
    own listing would refuse. Proved for an admin, who follows both links, and for the contact's
    author, who cannot see the readers-only company: her member names exactly the targets her
    v4 read serves, twins included once each."""
    records = [
        {
            "source_type": "hubspot",
            "doc_id": "acl-co",
            "object_type": "companies",
            "title": "Visible Co",
            "content": "Public company.",
            "author_email": "rep@acme.com",
            "visibility": "public",
            "properties": {"name": "Visible Co"},
        },
        {
            "source_type": "hubspot",
            "doc_id": "acl-secret",
            "object_type": "companies",
            "title": "Sealed Co",
            "content": "Readers only.",
            "author_email": "rep@acme.com",
            "readers": ["bo@acme.com"],
            "properties": {"name": "Sealed Co"},
        },
        {
            "source_type": "hubspot",
            "doc_id": "acl-ct",
            "object_type": "contacts",
            "title": "Mia",
            "content": "The contact itself is public.",
            "author_email": "mia@acme.com",
            "visibility": "public",
            "properties": {"firstname": "Mia"},
            "associations": [{"to": "acl-co"}, {"to": "acl-secret"}],
        },
    ]
    with corpus_client(tmp_path, records) as (client, settings):
        admin = {"Authorization": f"Bearer {settings.admin_token}"}
        users = client.get("/_meta/users").json()["users"]
        mia = {
            "Authorization": f"Bearer {next(u['token'] for u in users if u['email'] == 'mia@acme.com')}"
        }
        (contact,) = client.get(
            "/hubspot/crm/v3/objects/contacts", headers=admin, params={"limit": 100}
        ).json()["results"]
        rid = contact["id"]

        both = client.get(
            f"/hubspot/crm/v3/objects/contacts/{rid}",
            headers=admin,
            params={"associations": "companies"},
        ).json()["associations"]
        # Both targets by target id, then their `_unlabeled` twins in the same order.
        first, second = sorted(served_id("hubspot", d) for d in ("acl-co", "acl-secret"))
        assert both == {
            "companies": {
                "results": [
                    {"id": first, "type": "contact_to_company"},
                    {"id": second, "type": "contact_to_company"},
                    {"id": first, "type": "contact_to_company_unlabeled"},
                    {"id": second, "type": "contact_to_company_unlabeled"},
                ]
            }
        }

        mine = client.get(
            f"/hubspot/crm/v3/objects/contacts/{rid}",
            headers=mia,
            params={"associations": "companies"},
        ).json()["associations"]
        v4 = client.get(
            f"/hubspot/crm/v4/objects/contacts/{rid}/associations/companies", headers=mia
        ).json()["results"]
        # Exactly the targets the same token's v4 read serves: the sealed company is out.
        assert {e["id"] for e in mine["companies"]["results"]} == {str(r["toObjectId"]) for r in v4}
        assert all(
            e["id"] != served_id("hubspot", "acl-secret") for e in mine["companies"]["results"]
        )


def test_hubspot_associations_member_names_tickets_and_meetings_as_real_does(tmp_path):
    """The shared corpus holds no ticket and no meeting, so this one links a company to two
    contacts, a ticket and a meeting, and reads the member from the company, the ticket, the meeting
    and a contact."""

    def record(doc_id, object_type, *targets):
        return {
            "source_type": "hubspot",
            "doc_id": doc_id,
            "object_type": object_type,
            "title": doc_id,
            "content": doc_id,
            "author_email": "rep@acme.com",
            "visibility": "public",
            "properties": {},
            "associations": [{"to": t} for t in targets],
        }

    records = [
        record("nm-co", "companies"),
        record("nm-c1", "contacts", "nm-co"),
        record("nm-c2", "contacts", "nm-co"),
        record("nm-t", "tickets", "nm-co"),
        record("nm-m", "meetings", "nm-c1", "nm-co"),
    ]
    co, c1, t, m = (served_id("hubspot", d) for d in ("nm-co", "nm-c1", "nm-t", "nm-m"))
    low, high = sorted(served_id("hubspot", d) for d in ("nm-c1", "nm-c2"))
    rows = [
        (
            "companies",
            co,
            "contacts,tickets,meetings",
            {
                "contacts": {
                    "results": [
                        {"id": low, "type": "company_to_contact"},
                        {"id": high, "type": "company_to_contact"},
                        {"id": low, "type": "company_to_contact_unlabeled"},
                        {"id": high, "type": "company_to_contact_unlabeled"},
                    ]
                },
                "tickets": {
                    "results": [
                        {"id": t, "type": "company_to_ticket"},
                        {"id": t, "type": "company_to_ticket_unlabeled"},
                    ]
                },
                "meetings": {"results": [{"id": m, "type": "company_to_meeting_event"}]},
            },
        ),
        (
            "tickets",
            t,
            "companies",
            {
                "companies": {
                    "results": [
                        {"id": co, "type": "ticket_to_company"},
                        {"id": co, "type": "ticket_to_company_unlabeled"},
                    ]
                }
            },
        ),
        (
            "meetings",
            m,
            "contacts,companies",
            {
                "contacts": {"results": [{"id": c1, "type": "meeting_event_to_contact"}]},
                "companies": {"results": [{"id": co, "type": "meeting_event_to_company"}]},
            },
        ),
        (
            "contacts",
            c1,
            "meetings",
            {"meetings": {"results": [{"id": m, "type": "contact_to_meeting_event"}]}},
        ),
    ]
    with corpus_client(tmp_path, records) as (client, settings):
        admin = {"Authorization": f"Bearer {settings.admin_token}"}
        got = [
            client.get(
                f"/hubspot/crm/v3/objects/{object_type}/{rid}",
                headers=admin,
                params={"associations": asked},
            ).json()["associations"]
            for object_type, rid, asked, _ in rows
        ]
    assert got == [want for *_, want in rows]


def test_hubspot_route_reads_the_stored_served_id_under_a_collision(tmp_path, monkeypatch):
    """Route-level companion to the store-layer collision tests: `_record`'s `id`, `_page`'s
    `after` cursor, and `list_associations`' `toObjectId` all have to read the row's own stored
    `id`, not fall back to a live re-hash of a seed. Reverting all three to
    `synth.hubspot_record_id(...)` leaves the FULL suite green -- every other route test's fixture
    happens to have no collision, so the re-hash and the stored column agree by coincidence. Forced
    here the same way the store tests force one: the seed collapsed
    to a constant, so every record but the first import order is walked away from the raw hash.
    """
    from backlot import store
    from tests._helpers import client_for

    monkeypatch.setitem(store.ID_SEED, "hubspot", (lambda seed: "1000000000", None))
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
        for i in range(3)
    ]
    docs.append(
        {
            "source_type": "hubspot",
            "doc_id": "hn0",
            "object_type": "notes",
            "title": "",
            "content": "x",
            "author_email": "a@acme.com",
            "associations": [{"to": "h0"}],
        }
    )
    s = tiny_corpus(tmp_path, docs)
    monkeypatch.undo()

    with client_for(s) as client:
        h = {"Authorization": f"Bearer {s.admin_token}"}

        # _page's `after`: walk companies one at a time, so every page but the last carries a
        # cursor that has to resolve back to the NEXT company, not loop or skip.
        ids, after, pages = [], None, 0
        while True:
            params = {"limit": 1, **({"after": after} if after else {})}
            page = client.get("/hubspot/crm/v3/objects/companies", headers=h, params=params).json()
            ids += [r["id"] for r in page["results"]]
            pages += 1
            assert pages < 10, "collision-forced pagination did not terminate"
            nxt = (page.get("paging") or {}).get("next")
            if not nxt:
                break
            after = nxt["after"]
        assert len(ids) == len(set(ids)) == 3  # every id distinct despite the forced collision

        # _record's `id`: each listed id must round-trip through a direct GET to ITS OWN record,
        # not some other record that happens to share the raw (un-probed) hash.
        for i in ids:
            got = client.get(f"/hubspot/crm/v3/objects/companies/{i}", headers=h).json()
            assert got["id"] == i

        # list_associations' `toObjectId`: must be h0's own served id (ids[0], since the listing
        # is doc_id-ordered and "h0" sorts first) -- not a re-hash of "h0" that a collision walk
        # may have moved h0 away from.
        note_id = client.get(
            "/hubspot/crm/v3/objects/notes", headers=h, params={"limit": 10}
        ).json()["results"][0]["id"]
        assoc = client.get(
            f"/hubspot/crm/v4/objects/notes/{note_id}/associations/companies", headers=h
        ).json()
        assert str(assoc["results"][0]["toObjectId"]) == ids[0]


def test_hubspot_page_omits_paging_next_on_last_page(hubspot_conn):
    """The termination contract at the builder level: `paging.next` appears only when a further page
    exists, because the official client's fetch_all stops on its absence."""
    from backlot.routers.hubspot import _page

    conn = hubspot_conn
    rows = store.list_hubspot_objects(conn, "companies", limit=3)  # 1 non-archived company
    assert "paging" not in _page(rows, 10, None)
    assert _page(rows, 1, None)["results"]  # a full page still yields rows


def test_hubspot_associations_param_validation(client, admin_h):
    """Each row is a request and real's status and message for it, as `_validate_associations`
    records them."""
    contact_id = client.get(
        "/hubspot/crm/v3/objects/contacts", headers=admin_h, params={"limit": 1}
    ).json()["results"][0]["id"]
    cases = [
        # refused
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "nosuch"},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": ""},
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "companies,nosuch"},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            "/hubspot/crm/v3/objects/contacts",
            {"associations": "nosuch", "limit": 5},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            "/hubspot/crm/v3/objects/contacts",
            {"associations": "", "limit": 5},
            400,
            "Given empty object or event type id",
        ),
        (
            "/hubspot/crm/v3/objects/companies",
            {"associations": "nosuch", "limit": 5},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": " "},
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "\u2003"},
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "\x1f"},
            400,
            "Unable to infer object type from: \x1f",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": ",companies"},
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "companies, "},
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            [("associations", ""), ("associations", "companies")],
            400,
            "Given empty object or event type id",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": " companies"},
            400,
            "Unable to infer object type from:  companies",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "2-99,nosuch"},
            400,
            "Invalid object or event type id: 2-99",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "\u0660-\u0669\u0669"},
            400,
            "Unable to infer object type from: \u0660-\u0669\u0669",
        ),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "0-2147483648"},
            400,
            "Unable to infer object type from: 0-2147483648",
        ),
        # against the route's other refusals
        (
            "/hubspot/crm/v3/objects/contacts/999999999",
            {"associations": "nosuch"},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            "/hubspot/crm/v3/objects/contacts",
            {"associations": "nosuch", "limit": "abc"},
            400,
            "Unable to parse value for query parameter: limit",
        ),
        (
            "/hubspot/crm/v3/objects/contacts",
            {"associations": "nosuch", "limit": 500},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            "/hubspot/crm/v3/objects/contacts",
            {"associations": "nosuch", "after": "bogus"},
            400,
            "Unable to infer object type from: nosuch",
        ),
        (
            "/hubspot/crm/v3/objects/contacts/abc",
            {"associations": "nosuch"},
            400,
            "Unable to infer object type from: nosuch",
        ),
        # served
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "companies"},
            200,
            None,
        ),
        ("/hubspot/crm/v3/objects/contacts", {"associations": "companies", "limit": 5}, 200, None),
        (f"/hubspot/crm/v3/objects/contacts/{contact_id}", {"associations": "0-99"}, 200, None),
        ("/hubspot/crm/v3/objects/contacts", {"associations": "0-99", "limit": 5}, 200, None),
        (
            f"/hubspot/crm/v3/objects/contacts/{contact_id}",
            {"associations": "companies,"},
            200,
            None,
        ),
        ("/hubspot/crm/v3/objects/contacts", {"associations": "companies,", "limit": 5}, 200, None),
        (f"/hubspot/crm/v3/objects/contacts/{contact_id}", {"associations": ","}, 200, None),
        (f"/hubspot/crm/v3/objects/contacts/{contact_id}", {"associations": "contacts"}, 200, None),
        (f"/hubspot/crm/v3/objects/contacts/{contact_id}", {}, 200, None),
        ("/hubspot/crm/v3/objects/contacts", {"limit": 5}, 200, None),
    ]
    got = []
    for path, params, _, _ in cases:
        r = client.get(path, headers=admin_h, params=params)
        msg = r.json().get("message") if r.status_code == 400 else None
        got.append((path, params, r.status_code, msg))
    assert got == cases


def test_hubspot_query_matches_searchable_words_and_last_prefix(tmp_path):
    """Contact and company queries read as `_query_hits` records them; other types keep the
    substring test of the title and content."""
    from tests._helpers import client_for

    records = [
        {
            "source_type": "hubspot",
            "doc_id": "iris",
            "object_type": "contacts",
            "title": "Iris Bramble",
            "content": "Unsearchable prose",
            "properties": {
                "firstname": "Iris",
                "lastname": "Bramble",
                "email": "iris.bramble@northwind.example",
                "lifecyclestage": "lead",
                "city": "Oslo",
            },
        },
        {
            "source_type": "hubspot",
            "doc_id": "other",
            "object_type": "contacts",
            "title": "Other Person",
            "properties": {"firstname": "Other", "lastname": "Person"},
        },
        {
            "source_type": "hubspot",
            "doc_id": "mae",
            "object_type": "contacts",
            "title": "Mae Lowe",
            "properties": {
                "firstname": "Mae",
                "lastname": "Lowe (Sample Contact)",
                "email": "ml@sample.example",
            },
        },
        {
            "source_type": "hubspot",
            "doc_id": "pro",
            "object_type": "deals",
            "title": "Pro plan",
            "content": "Renewal",
            "properties": {"dealname": "Pro plan"},
        },
        {
            "source_type": "hubspot",
            "doc_id": "northwind",
            "object_type": "companies",
            "title": "Northwind Analytics",
            "properties": {"name": "Northwind Analytics", "domain": "northwind.example"},
        },
    ]
    corpus = tiny_corpus(tmp_path, records)
    rows = [
        ("contacts", "Iri", 1),
        ("contacts", "IRI", 1),
        ("contacts", "ris", 0),
        ("contacts", "Iris Bra", 1),
        ("contacts", "Bramble Iri", 1),
        ("contacts", "Iri Bra", 0),
        ("contacts", "Iris  Bra", 1),
        ("contacts", "Iris Person", 0),
        ("contacts", "Iris zzqq", 0),
        ("contacts", "iris.bramble@northwind.example", 1),
        ("contacts", "IRIS.BRAMBLE@NORTHWIND.EXAMPLE", 1),
        ("contacts", "iris.bramble@", 1),
        ("contacts", "iris.bramble@nor", 1),
        ("contacts", "iri@nor", 0),
        ("contacts", "iris.nor", 1),
        ("contacts", "northwind.iris", 1),
        ("contacts", "northwind example", 1),
        ("contacts", "northwind.example", 1),
        ("contacts", "example", 2),
        ("contacts", "lead", 0),
        ("contacts", "Oslo", 0),
        ("contacts", "Unsearchable", 0),
        # The words of one chunk share a property.
        ("contacts", "Mae-Lowe", 0),
        ("contacts", "Mae,Lowe", 0),
        ("contacts", "Mae Lowe", 1),
        ("contacts", "Lowe-Sample", 1),
        ("contacts", "Contact-Lowe", 1),
        ("contacts", "Lowe-Sam", 1),
        ("contacts", "Low-Sample", 0),
        ("contacts", "Mae Lowe-Sample", 1),
        ("contacts", "Sample Contact-Mae", 0),
        ("contacts", "Sample", 1),
        ("contacts", "Sample Contact", 1),
        ("contacts", "(Sample Contact)", 1),
        # Characters that are not words: stripped from the ends, cutting inside a chunk.
        ("contacts", "Iris!", 1),
        ("contacts", "(Iris", 1),
        ("contacts", "Iri*", 1),
        ("contacts", "Iris_", 1),
        ("contacts", "Iris ♥", 1),
        ("contacts", "Iris²", 1),
        ("contacts", "Iris①", 1),
        ("contacts", "Iris ().", 1),
        ("contacts", "(Iris) Bra", 1),
        ("contacts", "Iris.", 1),
        ("contacts", ".", 0),
        ("contacts", "@", 0),
        ("contacts", "\x1f", 0),
        # Letters and numerals of other scripts are words.
        ("contacts", "Irisй", 0),
        ("contacts", "Irisあ", 0),
        ("contacts", "Iris١", 0),
        ("contacts", "Irisⅰ", 0),
        # Folding: accents, fullwidth forms, letters Lucene folds, a mark that stays.
        ("contacts", "ÍRIS", 1),
        ("contacts", "ıris", 1),
        ("contacts", "İris", 1),
        ("contacts", "ＩＲＩＳ", 1),
        ("contacts", "I\u0301ris", 1),
        ("contacts", "Iris\u0301", 1),
        ("contacts", "\u0301Iris", 1),
        ("contacts", "Ir\u0332is", 0),
        ("contacts", "Brämble", 1),
        ("contacts", "Ƀramble", 1),
        ("contacts", "Iris Brämble", 1),
        # Characters that cut a chunk, and characters that make a query blank without cutting one.
        ("contacts", "Mae\tLow", 1),
        ("contacts", "Mae\nLow", 1),
        ("contacts", "Mae\r\nLow", 1),
        ("contacts", "Mae\xa0Low", 1),
        ("contacts", "Mae\u2000Low", 1),
        ("contacts", "Mae\u2003Low", 1),
        ("contacts", "Mae\u200aLow", 1),
        ("contacts", "Mae\u202fLow", 1),
        ("contacts", "Mae\u205fLow", 1),
        ("contacts", "Mae\u3000Low", 1),
        ("contacts", "Mae\x0bLow", 0),
        ("contacts", "Mae\x0cLow", 0),
        ("contacts", "Mae\x85Low", 0),
        ("contacts", "Mae\u1680Low", 0),
        ("contacts", "Mae\u2028Low", 0),
        ("contacts", "Mae\u200bLow", 0),
        ("contacts", "\x0bMae", 1),
        ("contacts", "\x85Mae", 1),
        ("contacts", "\u2028Mae", 1),
        ("contacts", "", 3),
        ("contacts", "\t", 3),
        ("contacts", "\x0b", 3),
        ("contacts", "\x0c", 3),
        ("contacts", "\x85", 3),
        ("contacts", "\xa0", 3),
        ("contacts", "\u1680", 3),
        ("contacts", "\u2003", 3),
        ("contacts", "\u2028", 3),
        ("contacts", "\u2029", 3),
        ("contacts", "\u3000", 3),
        ("contacts", " \t \u3000", 3),
        ("companies", "North", 1),
        ("companies", "wind", 0),
        ("companies", "Northwind Ana", 1),
        ("companies", "Analytics Nor", 1),
        ("companies", "Northwind zzqq", 0),
        ("companies", "Northwind-Analytics", 1),
        ("companies", "Analytics-Northwind", 1),
        ("companies", "Northwind-Analyt", 1),
        ("companies", "Northwin-Analytics", 0),
        ("companies", "Analytics-Example", 0),
        ("companies", "Northwind.Example", 1),
        ("companies", "Nørthwind", 1),
        ("companies", "example", 1),
        ("companies", "exam", 1),
        ("deals", "o pl", 1),
        ("deals", "Pro  plan", 0),
    ]
    actual, expected = [], []
    with client_for(corpus, reload=True) as client:
        headers = {"Authorization": f"Bearer {corpus.admin_token}"}
        for object_type, query, total in rows:
            response = client.post(
                f"/hubspot/crm/v3/objects/{object_type}/search",
                headers=headers,
                json={"query": query},
            )
            body = response.json()
            actual.append(
                (object_type, query, response.status_code, body["total"], len(body["results"]))
            )
            expected.append((object_type, query, 200, total, total))
    assert actual == expected


# The reads `backlot.routers.hubspot` serves from HubSpot's Account Info, Owners, Properties and
# Lists documents.
_ACCOUNT_AND_LIST_READS = [
    ("GET", "/hubspot/account-info/v3/details", None),
    ("GET", "/hubspot/crm/v3/owners", None),
    ("GET", "/hubspot/crm/v3/properties/contacts", None),
    ("GET", "/hubspot/crm/v3/properties/contacts/firstname", None),
    ("POST", "/hubspot/crm/v3/lists/search", {}),
    ("GET", "/hubspot/crm/v3/lists/1/memberships", None),
]


@pytest.mark.parametrize("authorization", [None, "Bearer nope", "bearer"])
def test_hubspot_refuses_the_account_owner_property_and_list_reads_without_a_key(
    client, admin_h, authorization
):
    """Each is the INVALID_AUTHENTICATION 401 the object reads answer, for no key, a key that names
    nothing and a scheme spelled as HubSpot does not take it."""
    if authorization == "bearer":
        authorization = "bearer " + admin_h["Authorization"].removeprefix("Bearer ")
    headers = {"Authorization": authorization} if authorization else {}
    answered = {}
    for method, path, body in _ACCOUNT_AND_LIST_READS:
        r = client.request(method, path, headers=headers, json=body)
        answered[path] = (r.status_code, _body(r)["category"], r.headers.get(_AUTH_FAILURE))
    refused = (401, "INVALID_AUTHENTICATION", "401 Unauthorized")
    assert answered == {path: refused for _, path, _ in _ACCOUNT_AND_LIST_READS}


def test_hubspot_puts_nosniff_on_the_account_owner_property_and_membership_answers(client, admin_h):
    """`nosniff` on each read `_NOSNIFF_READS` in `backlot.routers.hubspot` names, with the key and
    without it, and on the properties' 400, where the objects listing has no such header."""
    members = _lists_by_name(client, admin_h)[("0-1", "Key accounts")]
    paths = [
        "/hubspot/account-info/v3/details",
        "/hubspot/crm/v3/owners",
        "/hubspot/crm/v3/properties/contacts",
        f"/hubspot/crm/v3/lists/{members}/memberships",
    ]
    for path in paths:
        for headers, status in ((admin_h, 200), ({}, 401)):
            r = client.get(path, headers=headers)
            got = (r.status_code, r.headers.get("x-content-type-options"))
            assert got == (status, "nosniff"), path
    r = client.get(
        "/hubspot/crm/v3/properties/contacts",
        headers=admin_h,
        params={"dataSensitivity": "bogus"},
    )
    assert (r.status_code, r.headers.get("x-content-type-options")) == (400, "nosniff")
    r = client.get("/hubspot/crm/v3/objects/contacts", headers=admin_h)
    assert r.headers.get("x-content-type-options") is None


def test_hubspot_serves_the_accounts_details(client, admin_h):
    """Every member the document requires, in the order of its schema, for the one portal every key
    reads."""
    r = client.get("/hubspot/account-info/v3/details", headers=admin_h)
    body = r.json()
    assert (r.status_code, r.headers["content-type"]) == (200, _JSON)
    assert isinstance(body.pop("portalId"), int)
    assert body == {
        "accountType": "STANDARD",
        "timeZone": "UTC",
        "companyCurrency": "USD",
        "additionalCurrencies": [],
        "utcOffset": "+00:00",
        "utcOffsetMilliseconds": 0,
        "uiDomain": "app.hubspot.com",
        "dataHostingLocation": "na1",
    }


def _owner_ids(r) -> list[tuple[str, str]]:
    return [(o["id"], o["email"]) for o in r.json()["results"]]


def test_hubspot_lists_the_portals_owners(client, admin_h, tokens_yaml):
    """An owner is an author of CRM records, listed to every key in id order. `limit` pages them
    and `after` resumes past an id the read issued, `email` keeps one address in any case and an
    empty one none, and `archived=true` lists none. A `limit` outside 1 to 500 and an `after` the
    read did not issue are 400s."""
    users = {u["email"]: u["token"] for u in tokens_yaml["users"]}
    ava_h = {"Authorization": f"Bearer {users['ava@acme.com']}"}
    everyone = client.get("/hubspot/crm/v3/owners", headers=admin_h)
    owners = _owner_ids(everyone)
    assert sorted(email for _, email in owners) == ["hana@acme.com", "rep@acme.com"]
    assert [int(oid) for oid, _ in owners] == sorted(int(oid) for oid, _ in owners)
    first = everyone.json()["results"][0]
    assert list(first) == [
        "id",
        "email",
        "type",
        "firstName",
        "lastName",
        "userId",
        "userIdIncludingInactive",
        "createdAt",
        "updatedAt",
        "archived",
    ]
    assert (first["type"], first["archived"]) == ("PERSON", False)
    assert first["userId"] == first["userIdIncludingInactive"]

    root = "/hubspot/crm/v3/owners/"
    for suffix, headers in [
        (first["id"], admin_h),
        ("+0" + first["id"] + "/", ava_h),
        (first["id"] + "?idProperty=ID&idProperty=bogus", ava_h),
        (str(first["userId"]) + "?idProperty=USERID", admin_h),
        (first["id"] + "?idProperty=%C4%B1d", admin_h),
        (first["id"] + "?idProperty=%C4%B0D", ava_h),
        (str(first["userId"]) + "?idProperty=u%C5%BFerId", admin_h),
    ]:
        response = client.get(root + suffix, headers=headers, follow_redirects=False)
        assert response.status_code == 200
        assert response.json() == first
    missing = client.get(root + "0", headers=admin_h)
    assert missing.status_code == 404
    assert missing.headers["x-hubspot-notfound"] == "true"
    archived = client.get(root + first["id"] + "?archived=TRUE&archived=false", headers=ava_h)
    assert (archived.status_code, archived.content) == (404, missing.content)
    for suffix, message in [
        ("abc?idProperty=bogus", "Unable to parse value for path parameter: ownerId"),
        ("2147483648", "Unable to parse value for path parameter: ownerId"),
        ("1?idProperty=email", "Invalid enum constant 'email' for class IdProperty"),
        ("1?idProperty=%20id", "Invalid enum constant ' id' for class IdProperty"),
        ("1?idProperty=user_id", "Invalid enum constant 'user_id' for class IdProperty"),
    ]:
        response = client.get(root + suffix, headers=admin_h)
        assert response.status_code == 400
        assert response.json() == {
            "status": "error",
            "message": message,
            "correlationId": response.headers["x-hubspot-correlation-id"],
        }
    assert client.get(root + first["id"]).status_code == 401

    rows = [
        ({}, ava_h, 200, owners, None),
        ({"limit": 1}, admin_h, 200, owners[:1], owners[0][0]),
        ({"limit": 1, "after": owners[0][0]}, admin_h, 200, owners[1:], None),
        (
            {"email": "REP@acme.com"},
            admin_h,
            200,
            [o for o in owners if o[1] == "rep@acme.com"],
            None,
        ),
        ({"email": ""}, admin_h, 200, [], None),
        ({"archived": "true"}, admin_h, 200, [], None),
        ({"limit": 0}, admin_h, 400, "Limit must be positive.", {"limit": ["0"]}),
        ({"limit": -1}, admin_h, 400, "Limit must be positive.", {"limit": ["-1"]}),
        ({"limit": 501}, admin_h, 400, "Maximum limit is 500", {"limit": ["501"]}),
    ]
    last = owners[-1][0]
    for after in ("abc", "1", "", last, "9" * 4301):
        rows.append(
            (
                {"after": after},
                admin_h,
                400,
                "Invalid paging token provided.",
                {"after": [f"Optional[{after}]"]},
            )
        )
    answered, expected = [], []
    for params, headers, status, listed, after in rows:
        r = client.get("/hubspot/crm/v3/owners", headers=headers, params=params)
        if r.status_code == 200:
            nxt = r.json().get("paging", {}).get("next", {}).get("after")
            answered.append((params, r.status_code, _owner_ids(r), nxt))
        else:
            body = _body(r)
            answered.append((params, r.status_code, body["message"], body.get("context")))
        expected.append((params, status, listed, after))
    assert answered == expected


def test_hubspot_an_owner_is_the_id_its_records_state(tmp_path):
    """The smallest all-digit `hubspot_owner_id` an author's records state is that owner's id, so a
    record names its owner, and the name the corpus gives the author is split at its first space.
    An author whose records state none gets an id of nine digits."""
    records = [
        {
            "source_type": "hubspot",
            "doc_id": f"hs-own-{i}",
            "object_type": "contacts",
            "title": title,
            "content": title,
            "author_email": email,
            "author_name": name,
            "visibility": "public",
            "properties": props,
            "created": f"2026-03-0{i}T09:00:00Z",
        }
        for i, (title, email, name, props) in enumerate(
            [
                ("Ava", "dana@acme.com", "Dana Whitfield", {"hubspot_owner_id": "4242"}),
                ("Ben", "dana@acme.com", "Dana Whitfield", {}),
                ("Cy", "tom@acme.com", "Tom van Alvarez", {"firstname": "Cy"}),
                ("Di", "dana@acme.com", "Dana Whitfield", {"hubspot_owner_id": ""}),
                ("Ed", "dana@acme.com", "Dana Whitfield", {"hubspot_owner_id": "10000"}),
                ("Fay", "fay@acme.com", "Fay Ng", {"hubspot_owner_id": "0077"}),
            ],
            start=1,
        )
    ]
    with corpus_client(tmp_path, records) as (owner_client, settings):
        admin = {"Authorization": f"Bearer {settings.admin_token}"}
        owners = owner_client.get("/hubspot/crm/v3/owners", headers=admin).json()["results"]
        read = [
            owner_client.get(f"/hubspot/crm/v3/owners/{n}", headers=admin) for n in ("77", "0077")
        ]
    named = {o["email"]: (o["id"], o["firstName"], o["lastName"]) for o in owners}
    assert named["dana@acme.com"] == ("4242", "Dana", "Whitfield")
    assert named["fay@acme.com"] == ("0077", "Fay", "Ng")
    assert [(r.status_code, r.json()["email"]) for r in read] == [(200, "fay@acme.com")] * 2
    tom_id, *tom_name = named["tom@acme.com"]
    assert tom_name == ["Tom", "van Alvarez"]
    assert re.fullmatch(r"[1-9][0-9]{8}", tom_id)


def _properties(r) -> list[tuple[str, str, str]]:
    return [(p["name"], p["type"], p["fieldType"]) for p in r.json()["results"]]


def test_hubspot_lists_the_properties_a_types_records_hold(client, admin_h):
    """One definition per property the type's records hold, archived records' among them, by name,
    each a custom property labelled by its name, in real's members and order. `properties` names
    the members each definition keeps, each name trimmed of U+0000 to U+0020, `archived=true` and a
    sensitive `dataSensitivity` list none, and a `dataSensitivity` outside its enum is a 400. A
    repeated `dataSensitivity` is read from its first value, one of white space alone as none, and
    one Java's `equalsIgnoreCase` matches is read as that enum value."""
    url = "/hubspot/crm/v3/properties/companies"
    r = client.get(url, headers=admin_h)
    typed = _properties(r)
    assert typed == [
        ("domain", "string", "text"),
        ("employees", "string", "text"),
        ("founded", "date", "date"),
        ("industry", "string", "text"),
        ("lifecyclestage", "string", "text"),
        ("name", "string", "text"),
    ]
    domain = r.json()["results"][0]
    for stamp in (domain.pop("createdAt"), domain.pop("updatedAt")):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", stamp)
    for user in (domain.pop("createdUserId"), domain.pop("updatedUserId")):
        assert re.fullmatch(r"[1-9][0-9]*", user)
    custom = {
        "name": "domain",
        "label": "domain",
        "type": "string",
        "fieldType": "text",
        "description": "",
        "groupName": "companyinformation",
        "options": [],
        "displayOrder": -1,
        "calculated": False,
        "externalOptions": False,
        "archived": False,
        "hasUniqueValue": False,
        "hidden": False,
        "modificationMetadata": {
            "archivable": True,
            "readOnlyDefinition": False,
            "readOnlyValue": False,
        },
        "formField": True,
        "dataSensitivity": "non_sensitive",
    }
    assert list(domain.items()) == list(custom.items())
    assert client.get(url, headers=admin_h, params={"properties": ""}).json() == r.json()
    names = [name for name, _, _ in typed]
    whole = r.json()["results"]
    contacts = client.get("/hubspot/crm/v3/properties/contacts", headers=admin_h).json()["results"]
    rows = [
        ("companies", {"properties": "name,label"}, 200, [{"name": n, "label": n} for n in names]),
        ("company", {"properties": "name"}, 200, [{"name": n} for n in names]),
        (
            "companies",
            [("properties", "name"), ("properties", "type")],
            200,
            [{"name": n, "type": t} for n, t, _ in typed],
        ),
        ("companies", {"properties": "domain,industry"}, 200, [{}] * len(names)),
        ("companies", {"archived": "true"}, 200, []),
        ("companies", {"dataSensitivity": "SENSITIVE"}, 200, []),
        (
            "companies",
            {"dataSensitivity": "bogus"},
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'bogus' for class DataSensitivity",
            },
        ),
        (
            "companies",
            [("dataSensitivity", "sensitive"), ("dataSensitivity", "non_sensitive")],
            200,
            [],
        ),
        (
            "companies",
            [("dataSensitivity", "non_sensitive"), ("dataSensitivity", "sensitive")],
            200,
            whole,
        ),
        ("companies", [("dataSensitivity", ""), ("dataSensitivity", "bogus")], 200, whole),
        (
            "companies",
            [("dataSensitivity", "non_sensitive"), ("dataSensitivity", "bogus")],
            200,
            whole,
        ),
        ("companies", [("dataSensitivity", "sensitive"), ("dataSensitivity", "bogus")], 200, []),
        ("companies", {"dataSensitivity": "SeNsItIvE"}, 200, []),
        ("contacts", {"dataSensitivity": "\u017fensitive"}, 200, []),
        ("contacts", {"dataSensitivity": "sens\u0131t\u0131ve"}, 200, []),
        ("contacts", {"dataSensitivity": "SENS\u0130T\u0130VE"}, 200, []),
        ("contacts", {"dataSensitivity": "non_\u017fen\u017fitive"}, 200, contacts),
        (
            "contacts",
            {"dataSensitivity": "bogus"},
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'bogus' for class DataSensitivity",
            },
        ),
        (
            "companies",
            [("dataSensitivity", "bogus"), ("dataSensitivity", "non_sensitive")],
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'bogus' for class DataSensitivity",
            },
        ),
        (
            "companies",
            [("dataSensitivity", "BaD1"), ("dataSensitivity", "bad2")],
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'BaD1' for class DataSensitivity",
            },
        ),
        *[
            ("companies", {"dataSensitivity": blank}, 200, whole)
            for blank in ("", " ", "\t", " \t ", "\x85", "\xa0", "\u2003", "\u202f", "\u3000")
        ],
        *[
            (
                "companies",
                {"dataSensitivity": sent},
                400,
                {
                    "status": "error",
                    "message": f"Invalid enum constant '{sent}' for class DataSensitivity",
                },
            )
            for sent in (
                " non_sensitive",
                "non_sensitive ",
                " sensitive",
                "\u200b",
                "\x1f",
                "\x07",
                "\x00",
            )
        ],
        *[
            ("companies", {"properties": sent}, 200, [{"name": n} for n in names])
            for sent in ("name ", " name", "name\t", "name\n", "name\x0b", "\x1fname", "\x00name")
        ],
        (
            "companies",
            {"properties": "name, type"},
            200,
            [{"name": n, "type": t} for n, t, _ in typed],
        ),
        (
            "companies",
            [("properties", ",name,, ,\x00"), ("properties", "\x1ftype ,")],
            200,
            [{"name": n, "type": t} for n, t, _ in typed],
        ),
        *[("companies", {"properties": sent}, 200, whole) for sent in (" ", ",")],
        ("companies", [("properties", " ,\t"), ("properties", "\x00,\x1f")], 200, whole),
        *[
            ("companies", {"properties": sent}, 200, [{}] * len(names))
            for sent in ("name\xa0", "\xa0", "name\u2003", "na me", "NAME", " ,bogus")
        ],
        ("deals", {}, 200, []),
        ("widgets", {}, 400, _cannot_infer("widgets")),
    ]
    answered, expected = [], []
    for object_type, params, status, served in rows:
        r = client.get(f"/hubspot/crm/v3/properties/{object_type}", headers=admin_h, params=params)
        got = r.json()["results"] if r.status_code == 200 else _body(r)
        answered.append((object_type, params, r.status_code, got))
        expected.append((object_type, params, status, served))
    assert answered == expected


def test_hubspot_serves_one_property_definition_by_its_name(client, admin_h):
    """One definition, the list's entry for that name, matched in any letter case and served under
    the spelling sent. `properties` narrows its members as it narrows the list's, `archived=true`
    and a sensitive `dataSensitivity` are the 404 that names it, a `dataSensitivity` outside its
    enum is the list's 400, a repeated or blank one reads as it does on the list, one Java's
    `equalsIgnoreCase` matches reads as that enum value, and `groups` keeps the 404 a path no
    route serves gets. Both reads refuse an `Accept` that takes no JSON ahead of the credential."""
    contacts = client.get("/hubspot/crm/v3/properties/contacts", headers=admin_h).json()
    firstname = next(d for d in contacts["results"] if d["name"] == "firstname")
    companies = client.get("/hubspot/crm/v3/properties/companies", headers=admin_h).json()
    name = next(d for d in companies["results"] if d["name"] == "name")
    rows = [
        ("contacts/firstname", {}, 200, firstname),
        ("contacts/FIRSTNAME", {}, 200, firstname),
        ("contact/firstname", {}, 200, firstname),
        ("contacts/firstname/", {}, 200, firstname),
        ("companies/name", {}, 200, name),
        ("companies/firstname", {}, 404, _no_property("firstname")),
        ("contacts/bogus", {}, 404, _no_property("bogus")),
        ("contacts/Bogus", {}, 404, _no_property("Bogus")),
        ("contacts/%20firstname", {}, 404, _no_property(" firstname")),
        ("bogus/firstname", {}, 400, _cannot_infer("bogus")),
        (
            "contacts/firstname",
            {"properties": "name,type"},
            200,
            {"name": "firstname", "type": firstname["type"]},
        ),
        ("contacts/firstname", {"properties": "bogus"}, 200, {}),
        ("contacts/firstname", {"properties": ""}, 200, firstname),
        ("contacts/firstname", {"properties": "name "}, 200, {"name": "firstname"}),
        ("contacts/firstname", {"properties": "\x1fname"}, 200, {"name": "firstname"}),
        (
            "contacts/firstname",
            {"properties": "name, type"},
            200,
            {"name": "firstname", "type": firstname["type"]},
        ),
        ("contacts/firstname", {"properties": " "}, 200, firstname),
        ("contacts/firstname", {"properties": ","}, 200, firstname),
        ("contacts/firstname", {"properties": "name\xa0"}, 200, {}),
        ("contacts/firstname", {"archived": "true"}, 404, _no_property("firstname")),
        ("contacts/firstname", {"archived": "TRUE"}, 404, _no_property("firstname")),
        ("contacts/firstname", {"archived": "bogus"}, 200, firstname),
        ("contacts/firstname", {"dataSensitivity": "sensitive"}, 404, _no_property("firstname")),
        (
            "contacts/firstname",
            {"dataSensitivity": "\u017fensitive"},
            404,
            _no_property("firstname"),
        ),
        (
            "contacts/firstname",
            {"dataSensitivity": "sens\u0131t\u0131ve"},
            404,
            _no_property("firstname"),
        ),
        (
            "contacts/firstname",
            {"dataSensitivity": "SENS\u0130T\u0130VE"},
            404,
            _no_property("firstname"),
        ),
        ("contacts/firstname", {"dataSensitivity": "non_\u017fen\u017fitive"}, 200, firstname),
        (
            "contacts/firstname",
            {"dataSensitivity": "highly_sensitive"},
            404,
            _no_property("firstname"),
        ),
        ("contacts/firstname", {"dataSensitivity": "NON_SENSITIVE"}, 200, firstname),
        ("contacts/firstname", {"dataSensitivity": ""}, 200, firstname),
        ("contacts/firstname", {"dataSensitivity": " "}, 200, firstname),
        ("contacts/firstname", {"dataSensitivity": "\xa0"}, 200, firstname),
        (
            "contacts/firstname",
            [("dataSensitivity", "sensitive"), ("dataSensitivity", "non_sensitive")],
            404,
            _no_property("firstname"),
        ),
        (
            "contacts/firstname",
            [("dataSensitivity", "non_sensitive"), ("dataSensitivity", "sensitive")],
            200,
            firstname,
        ),
        (
            "contacts/firstname",
            [("dataSensitivity", ""), ("dataSensitivity", "bogus")],
            200,
            firstname,
        ),
        (
            "contacts/firstname",
            {"dataSensitivity": "bogus"},
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'bogus' for class DataSensitivity",
            },
        ),
        (
            "contacts/firstname",
            [("dataSensitivity", "bogus"), ("dataSensitivity", "non_sensitive")],
            400,
            {
                "status": "error",
                "message": "Invalid enum constant 'bogus' for class DataSensitivity",
            },
        ),
        (
            "contacts/firstname",
            {"dataSensitivity": " non_sensitive"},
            400,
            {
                "status": "error",
                "message": "Invalid enum constant ' non_sensitive' for class DataSensitivity",
            },
        ),
        (
            "contacts/firstname",
            {"dataSensitivity": "\u200b"},
            400,
            {
                "status": "error",
                "message": "Invalid enum constant '\u200b' for class DataSensitivity",
            },
        ),
        ("contacts/groups", {}, 404, {"detail": "Not Found"}),
        ("contacts/GROUPS", {}, 404, _no_property("GROUPS")),
    ]
    answered, expected = [], []
    for path, params, status, served in rows:
        r = client.get(f"/hubspot/crm/v3/properties/{path}", headers=admin_h, params=params)
        got = r.json() if status == 200 else _body(r)
        answered.append((path, params, r.status_code, got))
        expected.append((path, params, status, served))
    assert answered == expected
    for path in ("contacts", "contacts/firstname"):
        r = client.get(f"/hubspot/crm/v3/properties/{path}", headers={"Accept": "text/html"})
        assert r.status_code == 406, path


@pytest.mark.parametrize(
    ("who", "status"),
    [
        ("admin", 200),
        ("hana@acme.com", 200),
        ("rep@acme.com", 404),
    ],
)
def test_hubspot_one_property_reads_only_what_the_keys_records_hold(tmp_path, who, status):
    """A property held only by a record the key cannot read is a 404 to it, and the same definition
    to every key that reads that record. Of two names that differ only in case, the one spelt as
    sent is served."""
    records = [
        {
            "source_type": "hubspot",
            "doc_id": "hs-one-open",
            "object_type": "companies",
            "title": "Open Co",
            "content": "Open Co",
            "author_email": "rep@acme.com",
            "visibility": "public",
            "properties": {"name": "Open Co"},
            "created": "2026-03-01T09:00:00Z",
        },
        {
            "source_type": "hubspot",
            "doc_id": "hs-one-closed",
            "object_type": "companies",
            "title": "Closed Co",
            "content": "Closed Co",
            "author_email": "hana@acme.com",
            "readers": ["hana@acme.com"],
            "properties": {"name": "Closed Co", "nda_terms": "five years", "NDA_Terms": "none"},
            "created": "2026-03-02T09:00:00Z",
        },
    ]
    with corpus_client(tmp_path, records) as (acl_client, settings):
        users = {u["email"]: u["token"] for u in acl_client.get("/_meta/users").json()["users"]}
        token = settings.admin_token if who == "admin" else users[who]
        headers = {"Authorization": f"Bearer {token}"}
        for name in ("nda_terms", "NDA_Terms"):
            r = acl_client.get(f"/hubspot/crm/v3/properties/companies/{name}", headers=headers)
            assert r.status_code == status
            if status == 200:
                assert (r.json()["name"], r.json()["groupName"]) == (name, "companyinformation")
            else:
                assert _body(r) == _no_property(name)
                assert r.headers[_NOT_FOUND] == "true"


def test_hubspot_a_propertys_type_is_read_off_its_values(tmp_path):
    """A property whose values are each a boolean is a `bool`, each a number a `number`, any a list
    an `enumeration` whose options are the strings, numbers and booleans held, each an ISO date or
    time a `date` or `datetime`, and anything else a `string`."""
    held = [
        {"opted_in": True, "score": 3, "tags": ["a", "b"], "met": "2026-03-01", "seen": "x"},
        {"opted_in": False, "score": 4.5, "tags": "c", "met": "2026-03-02T10:00:00Z", "seen": 1},
        {"tags": ["d", None]},
        {"tags": [{"value": "e"}]},
    ]
    records = [
        {
            "source_type": "hubspot",
            "doc_id": f"hs-prop-{i}",
            "object_type": "contacts",
            "title": f"Contact {i}",
            "content": f"Contact {i}",
            "author_email": "rep@acme.com",
            "visibility": "public",
            "properties": props,
            "created": f"2026-03-0{i}T09:00:00Z",
        }
        for i, props in enumerate(held, start=1)
    ]
    with corpus_client(tmp_path, records) as (prop_client, settings):
        admin = {"Authorization": f"Bearer {settings.admin_token}"}
        r = prop_client.get("/hubspot/crm/v3/properties/contacts", headers=admin)
    assert _properties(r) == [
        ("met", "datetime", "date"),
        ("opted_in", "bool", "booleancheckbox"),
        ("score", "number", "number"),
        ("seen", "string", "text"),
        ("tags", "enumeration", "checkbox"),
    ]
    tags = r.json()["results"][-1]["options"]
    assert [(o["label"], o["value"], o["displayOrder"]) for o in tags] == [
        ("a", "a", 0),
        ("b", "b", 1),
        ("c", "c", 2),
        ("d", "d", 3),
    ]


def _list_names(r) -> list[tuple[str, str, str]]:
    return [
        (entry["objectTypeId"], entry["name"], entry["additionalProperties"]["hs_list_size"])
        for entry in r.json()["lists"]
    ]


def _lists_by_name(client, headers) -> dict[tuple[str, str], str]:
    r = client.post("/hubspot/crm/v3/lists/search", headers=headers, json={})
    return {(e["objectTypeId"], e["name"]): e["listId"] for e in r.json()["lists"]}


def test_hubspot_searches_lists_by_name_type_and_processing_type(client, admin_h):
    """A corpus list is a MANUAL list of one object type, so `Key accounts` on contacts and on
    companies are two lists. `query` matches part of a name in any case, `count` and `offset` page,
    the `offset` answered is where the next page starts, and a `count` past 500 or a negative
    `offset` is a 400."""
    every = client.post("/hubspot/crm/v3/lists/search", headers=admin_h, json={})
    lists = sorted(_list_names(every))
    assert lists == [
        ("0-1", "Key accounts", "1"),
        ("0-2", "Key accounts", "3"),
        ("0-2", "Under NDA", "1"),
    ]
    ids = [entry["listId"] for entry in every.json()["lists"]]
    assert ids == sorted(ids, key=int)
    nda = next(e for e in every.json()["lists"] if e["name"] == "Under NDA")
    added = nda["additionalProperties"].pop("hs_last_record_added_at")
    assert added == str(epoch_of("2026-03-06T09:00:00Z") * 1000)
    assert {k: v for k, v in nda.items() if k != "listId"} == {
        "additionalProperties": {"hs_list_size": "1"},
        "createdAt": "2026-03-06T09:00:00.000Z",
        "listVersion": 1,
        "name": "Under NDA",
        "objectTypeId": "0-2",
        "processingStatus": "COMPLETE",
        "processingType": "MANUAL",
        "updatedAt": "2026-03-06T09:00:00.000Z",
    }
    ordered = _list_names(every)
    rows = [
        ({"query": "KEY"}, 200, [e for e in ordered if e[1] == "Key accounts"], False, 2, 2),
        ({"objectTypeId": "0-1"}, 200, [e for e in ordered if e[0] == "0-1"], False, 1, 1),
        ({"processingTypes": ["DYNAMIC"]}, 200, [], False, 0, 0),
        ({"processingTypes": ["MANUAL", "SNAPSHOT"], "count": 1}, 200, ordered[:1], True, 1, 3),
        ({"count": 1, "offset": 1}, 200, ordered[1:2], True, 2, 3),
        ({"offset": 3}, 200, [], False, 3, 3),
        ({"listIds": [nda["listId"]]}, 200, [("0-2", "Under NDA", "1")], False, 1, 1),
        ({"count": 501}, 400, None, None, None, None),
        ({"offset": -1}, 400, None, None, None, None),
        ({"count": "5"}, 400, None, None, None, None),
    ]
    answered, expected = [], []
    for body, status, names, more, offset, total in rows:
        r = client.post("/hubspot/crm/v3/lists/search", headers=admin_h, json=body)
        if r.status_code == 200:
            j = r.json()
            assert list(j) == ["hasMore", "lists", "offset", "total"]
            answered.append((body, 200, _list_names(r), j["hasMore"], j["offset"], j["total"]))
        else:
            answered.append((body, r.status_code, None, None, None, None))
        expected.append((body, status, names, more, offset, total))
    assert answered == expected


def test_hubspot_pages_a_lists_memberships(client, admin_h):
    """Members come by record id as a number, ascending past `after` and descending below `before`,
    each with its record's creation time, and `total` counts them all. A `limit` outside 1 to 250
    or a cursor that is not an id up to SQLite's largest integer is a 400, and a list no one has is
    a 404."""
    key_accounts = _lists_by_name(client, admin_h)[("0-2", "Key accounts")]
    url = f"/hubspot/crm/v3/lists/{key_accounts}/memberships"
    members = sorted(
        (served_id("hubspot", seed) for seed in ("hs-co-acme", "hs-co-secret", "hs-co-borealis")),
        key=int,
    )
    whole = client.get(url, headers=admin_h).json()
    assert [m["recordId"] for m in whole["results"]] == members
    acme = next(m for m in whole["results"] if m["recordId"] == served_id("hubspot", "hs-co-acme"))
    assert acme == {"recordId": acme["recordId"], "membershipTimestamp": "2026-03-01T09:00:00.000Z"}
    low, mid, high = members
    rows = [
        ({}, 200, members, None, 3),
        ({"limit": 2}, 200, [low, mid], {"next": {"after": mid, "link": f"?after={mid}"}}, 3),
        (
            {"limit": 2, "after": mid},
            200,
            [high],
            {"prev": {"before": high, "link": f"?before={high}"}},
            3,
        ),
        (
            {"limit": 1, "before": high},
            200,
            [mid],
            {
                "next": {"after": mid, "link": f"?after={mid}"},
                "prev": {"before": mid, "link": f"?before={mid}"},
            },
            3,
        ),
        ({"after": str(2**63 - 1)}, 200, [], None, 3),
        ({"limit": 0}, 400, None, None, None),
        ({"limit": 251}, 400, None, None, None),
        ({"after": "abc"}, 400, None, None, None),
        ({"before": "1.5"}, 400, None, None, None),
        ({"after": str(2**63)}, 400, None, None, None),
        ({"before": str(2**63)}, 400, None, None, None),
        ({"after": "9" * 4301}, 400, None, None, None),
    ]
    answered, expected = [], []
    for params, status, ids, paging, total in rows:
        r = client.get(url, headers=admin_h, params=params)
        if r.status_code == 200:
            j = r.json()
            got = [m["recordId"] for m in j["results"]]
            answered.append((params, 200, got, j.get("paging"), j["total"]))
        else:
            answered.append((params, r.status_code, None, None, None))
        expected.append((params, status, ids, paging, total))
    assert answered == expected
    taken = set(_lists_by_name(client, admin_h).values())
    missing = next(str(n) for n in range(1, 1_000_000) if str(n) not in taken)
    r = client.get(f"/hubspot/crm/v3/lists/{missing}/memberships", headers=admin_h)
    assert (r.status_code, _body(r)["category"]) == (404, "OBJECT_NOT_FOUND")


@pytest.mark.parametrize(
    ("who", "sizes", "members"),
    [
        (
            "admin",
            {("0-1", "Key accounts"): "1", ("0-2", "Key accounts"): "3", ("0-2", "Under NDA"): "1"},
            ["hs-co-acme", "hs-co-secret", "hs-co-borealis"],
        ),
        (
            "hana@acme.com",
            {("0-1", "Key accounts"): "1", ("0-2", "Key accounts"): "3", ("0-2", "Under NDA"): "1"},
            ["hs-co-acme", "hs-co-secret", "hs-co-borealis"],
        ),
        (
            "ava@acme.com",
            {("0-1", "Key accounts"): "1", ("0-2", "Key accounts"): "2"},
            ["hs-co-acme", "hs-co-borealis"],
        ),
    ],
)
def test_hubspot_a_list_shows_a_key_only_the_members_it_may_read(
    client, admin_h, tokens_yaml, who, sizes, members
):
    """`Stealth Health Co` is readable by hana alone. Another key's search leaves out `Under NDA`,
    whose one member it is, and counts `Key accounts` without it, and that key's memberships leave
    it out and answer `Under NDA` as a list that does not exist. The list ids stay the admin's."""
    users = {u["email"]: u["token"] for u in tokens_yaml["users"]}
    headers = admin_h if who == "admin" else {"Authorization": f"Bearer {users[who]}"}
    ids = _lists_by_name(client, admin_h)
    r = client.post("/hubspot/crm/v3/lists/search", headers=headers, json={})
    assert {(t, n): size for t, n, size in _list_names(r)} == sizes
    assert _lists_by_name(client, headers) == {key: ids[key] for key in sizes}
    url = f"/hubspot/crm/v3/lists/{ids[('0-2', 'Key accounts')]}/memberships"
    listed = client.get(url, headers=headers).json()
    assert [m["recordId"] for m in listed["results"]] == sorted(
        (served_id("hubspot", seed) for seed in members), key=int
    )
    assert listed["total"] == len(members)
    nda = client.get(
        f"/hubspot/crm/v3/lists/{ids[('0-2', 'Under NDA')]}/memberships", headers=headers
    )
    assert nda.status_code == (200 if ("0-2", "Under NDA") in sizes else 404)


@pytest.mark.parametrize(
    ("who", "names"),
    [
        ("admin", ["name", "nda_terms"]),
        ("hana@acme.com", ["name", "nda_terms"]),
        ("rep@acme.com", ["name"]),
    ],
)
def test_hubspot_a_property_shows_a_key_only_what_its_records_hold(tmp_path, who, names):
    """A property held only by a record the key cannot read is not listed to it, and neither is a
    value it holds, where every key reads every owner."""
    records = [
        {
            "source_type": "hubspot",
            "doc_id": "hs-acl-open",
            "object_type": "companies",
            "title": "Open Co",
            "content": "Open Co",
            "author_email": "rep@acme.com",
            "visibility": "public",
            "properties": {"name": "Open Co"},
            "created": "2026-03-01T09:00:00Z",
        },
        {
            "source_type": "hubspot",
            "doc_id": "hs-acl-closed",
            "object_type": "companies",
            "title": "Closed Co",
            "content": "Closed Co",
            "author_email": "hana@acme.com",
            "readers": ["hana@acme.com"],
            "properties": {"name": "Closed Co", "nda_terms": "five years"},
            "created": "2026-03-02T09:00:00Z",
        },
    ]
    with corpus_client(tmp_path, records) as (acl_client, settings):
        users = {u["email"]: u["token"] for u in acl_client.get("/_meta/users").json()["users"]}
        token = settings.admin_token if who == "admin" else users[who]
        headers = {"Authorization": f"Bearer {token}"}
        listed = acl_client.get("/hubspot/crm/v3/properties/companies", headers=headers).json()
        owners = acl_client.get("/hubspot/crm/v3/owners", headers=headers).json()["results"]
    assert [p["name"] for p in listed["results"]] == names
    assert sorted(o["email"] for o in owners) == ["hana@acme.com", "rep@acme.com"]
